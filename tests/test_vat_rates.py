"""The gate must respect the VAT rate the document prints, and must refuse when it cannot.

The gate used to multiply every net by 17% (BiH). The owner's corpus contains German export invoices that print
`MwSt 0%`, and the gate refused them for being exactly what they say. These cases pin the new rule:

- a printed rate is used as printed (0%, 17%, 19%, 20%, comma decimals, labelled or percent-marked);
- a printed 0% requires VAT 0 and total == net, and fails when VAT was extracted as a positive number;
- a printed 19% with a 17% VAT line fails - the gate never picks the rate that happens to pass;
- no printed rate keeps the old 17% behaviour, byte for byte in the problem message;
- two different rates beside the totals are not guessed at: the invoice is unverified with a named reason.

No model, no network, no PDFs: each case is a dict plus the text the reader would hand to the gate.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import invoice_extract  # noqa: E402

# A totals block as OCR returns it from the German export invoice (Comprag, "TOTAL NET AMOUNT VAT % ...").
GERMAN_ZERO = (
    "TOTAL NET AMOUNT VAT % VAT AMOUNT CURRENCY TOTAL AMOUNT\n"
    "NETTO BETRAG MwSt % MWST BETRAG WAHRUNG ENDBETRAG\n"
    "1.665,30 EUR 0 % 0,00 EUR 1.665,30 EUR"
)


def invoice(**overrides) -> dict:
    """A totals-only invoice: the shape the batch path hands to the gate for a document without parsed rows."""
    data = {
        "supplier": "MOCK DOBAVLJAC DOO",
        "invoice_no": "VAT-001",
        "date": "2026-10-20",
        "currency": "BAM",
        "items": [],
        "net_total": 50.00, "vat": 8.50, "total": 58.50,
    }
    data.update(overrides)
    data.setdefault("raw_text", "")
    return data


class PrintedRateTests(unittest.TestCase):
    def setUp(self) -> None:
        # The supplier check needs master data; it is not what these cases are about, and CI has no suppliers.json.
        patcher = patch.object(invoice_extract, "known_suppliers", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def gate(self, **overrides) -> tuple[dict, list[str]]:
        return invoice_extract.gate(invoice(**overrides))

    # -- the printed rate is used as printed --------------------------------------------------------------

    def test_printed_17_percent_passes(self) -> None:
        data, problems = self.gate(raw_text="Iznos bez PDV 50,00\nPDV 17% 8,50\nUkupno 58,50")
        self.assertEqual(problems, [])
        self.assertEqual(data["vat_rate_source"], "printed")
        self.assertAlmostEqual(data["vat_rate"], 0.17)

    def test_printed_zero_percent_export_invoice_passes(self) -> None:
        data, problems = self.gate(net_total=1665.30, vat=0.00, total=1665.30, raw_text=GERMAN_ZERO)
        self.assertEqual(problems, [])
        self.assertEqual(data["vat_rate_source"], "printed")
        self.assertEqual(data["vat_rate"], 0.0)

    def test_printed_19_percent_passes(self) -> None:
        data, problems = self.gate(net_total=1000.00, vat=190.00, total=1190.00,
                                   raw_text="Netto 1.000,00\nMwSt 19% 190,00\nGesamt 1.190,00")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.19)

    def test_printed_20_percent_passes(self) -> None:
        data, problems = self.gate(net_total=100.00, vat=20.00, total=120.00,
                                   raw_text="Net 100,00 VAT 20% 20,00 Total 120,00")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.20)

    def test_comma_decimal_in_the_rate(self) -> None:
        data, problems = self.gate(raw_text="PDV 17,00 % iznos 8,50\nUkupno 58,50")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.17)

    def test_mwst_label_is_recognised(self) -> None:
        data, problems = self.gate(net_total=200.00, vat=38.00, total=238.00,
                                   raw_text="Netto 200,00\nMwSt 19 % 38,00\nEndbetrag 238,00")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.19)

    def test_ust_label_with_spaced_zero_recognised(self) -> None:
        data, problems = self.gate(net_total=500.00, vat=0.00, total=500.00,
                                   raw_text="Netto 500,00\nUSt. 0 % 0,00\nGesamt 500,00")
        self.assertEqual(problems, [])
        self.assertEqual(data["vat_rate"], 0.0)

    def test_rate_without_percent_sign_is_recognised(self) -> None:
        data, problems = self.gate(net_total=100.00, vat=19.00, total=119.00,
                                   raw_text="Netto 100,00\nPDV stopa 19\nUkupno 119,00")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.19)

    def test_extracted_rate_field_is_used_on_the_vision_path(self) -> None:
        # The vision path has no text layer: the reader returns the printed rate as a field (19 = percent).
        data, problems = self.gate(net_total=100.00, vat=19.00, total=119.00, vat_rate=19)
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.19)

    # -- a printed rate that does not match the numbers fails closed ---------------------------------------

    def test_zero_percent_with_positive_vat_fails(self) -> None:
        data, problems = self.gate(net_total=100.00, vat=2.00, total=102.00,
                                   raw_text="Netto 100,00\nMwSt 0 % 2,00\nGesamt 102,00")
        self.assertEqual(data["vat_rate"], 0.0)
        self.assertIn("vat: printed rate 0% but vat is 2.00", problems)

    def test_nineteen_percent_printed_with_seventeen_percent_vat_fails(self) -> None:
        # The old gate would have *passed* this one by multiplying by 17%; the printed rate must win, and the
        # gate must not fall back to the rate that happens to fit.
        _data, problems = self.gate(net_total=840.00, vat=142.80, total=982.80,
                                    raw_text="Netto 840,00\nMwSt 19% 159,60\nGesamt 999,60")
        self.assertTrue(any(p.startswith("vat 142.80 != 19% of 840.00") for p in problems), problems)
        self.assertFalse(any("17%" in p for p in problems), problems)

    def test_zero_percent_total_must_equal_net(self) -> None:
        _data, problems = self.gate(net_total=100.00, vat=0.00, total=105.00,
                                    raw_text="Netto 100,00\nMwSt 0 % 0,00\nGesamt 105,00")
        self.assertIn("total 105.00 != net 100.00 at printed rate 0%", problems)

    def test_zero_percent_with_blank_vat_is_filled_with_zero(self) -> None:
        data, problems = self.gate(net_total=1665.30, vat=None, total=1665.30, raw_text=GERMAN_ZERO)
        self.assertEqual(problems, [])
        self.assertEqual(data["vat"], 0.0)
        self.assertTrue(data.get("computed_totals"))

    # -- no printed rate: the old 17% behaviour is untouched ----------------------------------------------

    def test_no_rate_keeps_the_17_percent_default(self) -> None:
        data, problems = self.gate()
        self.assertEqual(problems, [])
        self.assertEqual(data["vat_rate_source"], "default")
        self.assertAlmostEqual(data["vat_rate"], 0.17)

    def test_no_rate_still_refuses_a_19_percent_vat_line(self) -> None:
        data, problems = self.gate(net_total=100.00, vat=19.00, total=119.00)
        self.assertIn("vat 19.00 != 17% of 100.00 (17.00)", problems)
        self.assertEqual(data["vat_rate_source"], "default")

    def test_money_amount_after_the_pdv_label_is_not_a_rate(self) -> None:
        # "PDV 2.800,00" is an amount; reading its leading 2 as a 2% rate would refuse a correct invoice.
        data, problems = self.gate(net_total=2800.00, vat=476.00, total=3276.00,
                                   raw_text="Iznos bez PDV 2.800,00\nPDV 2.800,00\nUkupno 3.276,00")
        self.assertEqual(problems, [])
        self.assertEqual(data["vat_rate_source"], "default")

    # -- several rates in one document --------------------------------------------------------------------

    def test_rate_beside_the_totals_wins_over_an_item_line_rate(self) -> None:
        # The 7% sits in an item line, far from the totals; the totals line prints 19%. The totals rate wins.
        filler = "Stavka bez brojeva u medjuprostoru. " * 7
        text = ("POS 1 Servis i odrzavanje PDV 7%\n" + filler +
                "\nNetto 100,00 MwSt 19% 19,00\nGesamt 119,00")
        data, problems = self.gate(net_total=100.00, vat=19.00, total=119.00, raw_text=text)
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.19)

    def test_two_rates_beside_the_totals_are_not_guessed(self) -> None:
        data, problems = self.gate(net_total=100.00, vat=19.00, total=119.00,
                                   raw_text="Netto 100,00 MwSt 7% 7,00\nMwSt 19% 19,00 Netto 100,00\nGesamt 119,00")
        self.assertTrue(any("more than one printed rate beside the totals" in p for p in problems), problems)
        self.assertEqual(data["vat_rate_source"], "ambiguous")
        self.assertNotIn("vat_rate", data)          # no 17% (or any other) rate was written onto the document

    def test_two_rates_without_a_totals_context_are_not_guessed(self) -> None:
        # Nothing on either rate's line says "totals": the gate cannot tell which one the invoice total uses.
        data, problems = self.gate(net_total=100.00, vat=19.00, total=119.00,
                                   raw_text="POS 1 PDV 7%\nPOS 2 MwSt 19%\nSum lines only")
        self.assertTrue(any("more than one printed rate in the document" in p for p in problems), problems)
        self.assertEqual(data["vat_rate_source"], "ambiguous")

    # -- rounding and discount lines ----------------------------------------------------------------------

    def test_three_decimals_on_the_printed_amounts(self) -> None:
        data, problems = self.gate(net_total=982.830, vat=167.080, total=1149.910,
                                   raw_text="Osnovica 982.830\nPDV 17,00 % 167.080\nUkupno 1.149.910")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.17)

    def test_discount_line_does_not_change_the_rate(self) -> None:
        items = [
            {"code": "A10", "name": "Roba", "qty": 10, "unit_price": 12.00, "line_total": 120.00},
            {"code": "RAB", "name": "Rabat", "qty": 1, "unit_price": -20.00, "line_total": -20.00},
        ]
        data, problems = self.gate(items=items, net_total=100.00, vat=17.00, total=117.00,
                                   raw_text="Rabat -10,00 %\nPDV 17% 17,00\nUkupno 117,00")
        self.assertEqual(problems, [])
        self.assertAlmostEqual(data["vat_rate"], 0.17)


class GateVerdictTests(unittest.TestCase):
    """The same cases through `record`, because the verdict - not the problem list - is what the product ships."""

    def setUp(self) -> None:
        patcher = patch.object(invoice_extract, "known_suppliers", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_zero_percent_export_is_verified(self) -> None:
        out = invoice_extract.record(b"img", invoice(net_total=1665.30, vat=0.00, total=1665.30,
                                                     raw_text=GERMAN_ZERO), [], "test")
        self.assertEqual(out["verdict"], "verified")
        self.assertEqual(out["problems"], [])

    def test_zero_percent_with_vat_is_unverified(self) -> None:
        out = invoice_extract.record(b"img", invoice(net_total=100.00, vat=2.00, total=102.00,
                                                     raw_text="MwSt 0 % 2,00"), [], "test")
        self.assertEqual(out["verdict"], "unverified")
        self.assertIn("vat: printed rate 0% but vat is 2.00", out["problems"])

    def test_nineteen_percent_with_seventeen_percent_vat_is_unverified(self) -> None:
        out = invoice_extract.record(b"img", invoice(net_total=840.00, vat=142.80, total=982.80,
                                                     raw_text="MwSt 19 % 159,60"), [], "test")
        self.assertEqual(out["verdict"], "unverified")


class SchemaTests(unittest.TestCase):
    def test_vision_schema_asks_for_the_printed_rate(self) -> None:
        self.assertIn('"vat_rate"', invoice_extract.SCHEMA_PROMPT)

    def test_rate_helpers_are_pinned(self) -> None:
        self.assertEqual(invoice_extract._pct(invoice_extract.Decimal("0.17")), "17")
        self.assertEqual(invoice_extract._pct(invoice_extract.Decimal("0.075")), "7.5")
        self.assertEqual(invoice_extract._pct(invoice_extract.Decimal("0")), "0")
        self.assertEqual(invoice_extract._rate_fraction("31"), None)
        self.assertEqual(invoice_extract._rate_fraction("0,00"), invoice_extract.Decimal("0.0000"))


if __name__ == "__main__":
    unittest.main()

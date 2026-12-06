"""The label set and the zero-rate rule a real scanned page needs (2026-12-06).

A random 50-file sample from the live mailbox verified 0 of 50 before these changes. The engine was
never the problem: the totals were cropped away, the labels were not in the list, and a 0% document
was read as a 17% invoice with a missing line. Each of those is pinned down here so a future edit
cannot quietly bring the old behaviour back.
"""
import unittest

import invoice_extract
import pdf_columns
import totals_ocr


def _labels(patterns):
    return [pattern for _role, pattern in patterns]


class Labels(unittest.TestCase):
    def test_za_naplatu_is_a_total(self):
        """These documents print 'Za naplatu 1.400,70', never 'Ukupno'."""
        self.assertTrue(pdf_columns.TOTAL_LABEL.search("Za naplatu 1.400,70"))
        self.assertTrue(pdf_columns.TOTAL_LABEL.search("UKUPNO ZA NAPLATU: 1.400,70"))

    def test_totals_ocr_reads_za_naplatu(self):
        patterns = " ".join(_labels(totals_ocr.LABEL_PATTERNS))
        self.assertIn("naplatu", patterns)

    def test_osnovica_is_already_net(self):
        """It was in the list before; this fails if someone trims the list down to 'neto'."""
        self.assertTrue(pdf_columns.NET_LABEL.search("Osnovica: 1.400,70"))


class ZeroRate(unittest.TestCase):
    def _data(self, vat, rate_elsewhere=False):
        data = {
            "supplier": "GAMA TRADE d.o.o.",
            "invoice_no": "01-2024",
            "date": "2024-01-29",
            "net_total": 1400.70,
            "vat": vat,
            "total": 1400.70,
            "currency": "EUR",
            "items": [],
        }
        if rate_elsewhere:
            # Two rates printed away from the totals block; _printed_rate refuses to pick one, which is the
            # shape of the 14 refusals in the 50-scan sample.
            data["vat_rate_source"] = None
            data["raw_text"] = "Rabat 25%\nPopust 30%\nOsnovica: 1.400,70\nZa naplatu 1.400,70"
        return data

    def test_zero_vat_with_total_equal_net_is_zero_rate(self):
        data, _problems = invoice_extract.gate(self._data(0.00))
        self.assertEqual(data["vat_rate_source"], "derived-zero")

    def test_zero_vat_survives_a_rate_printed_elsewhere(self):
        """An offer prints 'Rabat 25%' somewhere; that must not turn a 0% document into a refusal."""
        data, problems = invoice_extract.gate(self._data(0.00, rate_elsewhere=True))
        self.assertEqual(data["vat_rate_source"], "derived-zero")
        self.assertEqual([p for p in problems if p.startswith("vat: more than one")], [])

    def test_non_zero_vat_is_not_silently_zeroed(self):
        """A misread VAT line stays a refusal: total == net with VAT 3.00 is inconsistent, not 0%."""
        data, problems = invoice_extract.gate(self._data(3.00))
        self.assertNotEqual(data.get("vat_rate_source"), "derived-zero")
        self.assertTrue(any("do not add up" in p or "vat" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()

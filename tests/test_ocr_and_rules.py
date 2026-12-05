"""Offline intake and supplier rules: the two paths that make this usable without an API key.

The tests use the repository's own synthetic invoices, so they run anywhere Tesseract is installed and skip with a
reason where it is not — the document says so in RESULTS, so a silent pass would be wrong.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import shutil
import unittest

import ocr_adapter
import supplier_rules

ROOT = pathlib.Path(__file__).resolve().parents[1]
IMAGE = ROOT / "case-study" / "realistic" / "images" / "faktura-01-valid.png"
TRUTH = ROOT / "case-study" / "realistic" / "ground_truth.json"


def have_tesseract() -> bool:
    return bool(shutil.which("tesseract"))


class Ocr(unittest.TestCase):
    def test_the_parser_reads_the_fields_the_gate_needs(self):
        text = ("GAMA TRADE d.o.o. FAKTURA / RAČUN\nBroj: GAMA-1\nDatum: 05.11.2026\n"
                "Valuta: BAM\nC-5520 Compressor 5 1.531,48 7.657,40\n"
                "Neto: 7.657,40 BAM\nPDV 17%: 1.301,76 BAM\nUKUPNO: 8.959,16 BAM\n")
        parsed = ocr_adapter.parse(text)
        self.assertEqual(parsed["invoice_no"], "GAMA-1")
        self.assertEqual(parsed["date"], "2026-11-05")
        self.assertEqual(parsed["currency"], "BAM")
        self.assertEqual(parsed["net_total"], 7657.4)
        self.assertEqual(parsed["vat"], 1301.76)
        self.assertEqual(parsed["total"], 8959.16)
        self.assertEqual(parsed["items"][0]["line_total"], 7657.4)

    def test_unreadable_totals_are_null_not_zero(self):
        parsed = ocr_adapter.parse("FAKTURA\nBroj: X\n")
        self.assertIsNone(parsed["net_total"])
        self.assertIsNone(parsed["total"])

    def test_the_date_is_read_past_the_word_between_label_and_value(self):
        """DATE_LABEL_V1: "Datum izdavanja: 13.02.2024" is the invoice date; the old pattern only allowed "Datum: ".

        Without this the GAMA invoice (auto010) carried no date, and a rule file with `max_age_days` answered
        E_DATE_MISSING on a page that printed three dates.
        """
        self.assertEqual(ocr_adapter.parse("Datum izdavanja:   13.02.2024\n")["date"], "2024-02-13")
        self.assertEqual(ocr_adapter.parse("Datum isporuke: 02.12.2022\n")["date"], "2022-12-02")
        self.assertEqual(ocr_adapter.parse("Datum valute: 31.01.2026\n")["date"], "2026-01-31")
        # and it still refuses to read a date the page did not print on the same line
        self.assertIsNone(ocr_adapter.parse("Datum:\n\n")["date"])

    @unittest.skipUnless(have_tesseract(), "tesseract is not installed")
    def test_the_real_scan_reads_the_same_totals_the_case_study_recorded(self):
        parsed, _ = ocr_adapter.extract(IMAGE)
        truth = json.loads(TRUTH.read_text(encoding="utf-8"))
        expected = truth[0]["data"]           # the file is a list of cases, the first is the matched scan
        self.assertEqual(round(parsed["total"], 2), round(float(expected["total"]), 2))
        self.assertEqual(parsed["invoice_no"], expected["invoice_no"])


class Rules(unittest.TestCase):
    def invoice(self, **over):
        base = {"supplier": "GAMA TRADE", "invoice_no": "G-1", "date": "2026-11-05", "currency": "BAM",
                "total": 1000.0}
        base.update(over)
        return base

    def codes(self, invoice, rules, today=datetime.date(2026, 11, 30)):
        return {item["code"] for item in supplier_rules.check(invoice, rules, today=today)}

    def test_a_clean_invoice_has_no_violation(self):
        self.assertEqual(self.codes(self.invoice(), {"allowed_currencies": ["BAM"], "max_total": 5000}), set())

    def test_a_foreign_currency_is_refused(self):
        self.assertIn("E_CURRENCY_NOT_ALLOWED",
                      self.codes(self.invoice(currency="USD"), {"allowed_currencies": ["BAM"]}))

    def test_an_old_invoice_is_refused_and_a_missing_date_too(self):
        rules = {"max_age_days": 30}
        self.assertIn("E_DATE_TOO_OLD", self.codes(self.invoice(date="2026-01-01"), rules))
        self.assertIn("E_DATE_MISSING", self.codes(self.invoice(date=None), rules))

    def test_a_total_over_the_limit_is_refused(self):
        self.assertIn("E_TOTAL_OVER_LIMIT", self.codes(self.invoice(total=9000), {"max_total": 5000}))

    def test_verified_requires_arithmetic_and_every_rule(self):
        verdict, problems = supplier_rules.verdict(self.invoice(), [], {"max_total": 5000})
        self.assertEqual((verdict, problems), ("verified", []))
        verdict, problems = supplier_rules.verdict(self.invoice(), ["item 1: line_total != expect"], {})
        self.assertEqual(verdict, "unverified")
        verdict, _ = supplier_rules.verdict(self.invoice(total=9000), [], {"max_total": 5000})
        self.assertEqual(verdict, "unverified")


if __name__ == "__main__":
    unittest.main()

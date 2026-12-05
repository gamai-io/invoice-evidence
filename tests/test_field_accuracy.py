"""Field accuracy must not award points for a field the paper does not state."""
import json
import tempfile
import unittest
from pathlib import Path

from tools import field_accuracy


def truth_row(**kw):
    base = {"file": "a.pdf", "supplier": "", "invoice_no": "", "date": "", "net": "", "vat": "",
            "total": "", "currency": "", "doc_type": ""}
    base.update(kw)
    return base


class Normalisation(unittest.TestCase):
    def test_supplier_ignores_case_diacritics_and_punctuation(self):
        self.assertTrue(field_accuracy.same("supplier", "Žabljak d.o.o.", "ZABLJAK DOO"))

    def test_amounts_accept_both_decimal_styles(self):
        self.assertTrue(field_accuracy.same("total", "1.234,56", "1234.56"))
        self.assertTrue(field_accuracy.same("total", "1,234.56", "1234.56"))

    def test_different_amounts_fail(self):
        self.assertFalse(field_accuracy.same("total", "117.00", "117.01"))

    def test_date_must_be_identical(self):
        self.assertFalse(field_accuracy.same("date", "2021-09-15", "2021-09-16"))

    def test_zero_amount_matches_zero(self):
        # 0.00 is a printed amount on a 0% export invoice, not a missing value
        self.assertTrue(field_accuracy.same("vat", "0.00", 0.0))
        self.assertTrue(field_accuracy.same("vat", "0.00", 0))

    def test_empty_value_never_matches(self):
        self.assertFalse(field_accuracy.same("total", "10.00", ""))


class Compare(unittest.TestCase):
    def test_empty_truth_field_is_skipped_not_counted(self):
        result = field_accuracy.compare({"a.pdf": truth_row(total="10.00")},
                                        {"a.pdf": {"total": "10.00"}})
        self.assertEqual(result["fields"]["total"]["compared"], 1)
        self.assertEqual(result["fields"]["supplier"]["compared"], 0)

    def test_missing_pipeline_value_is_a_miss(self):
        result = field_accuracy.compare({"a.pdf": truth_row(invoice_no="82211")},
                                        {"a.pdf": {"invoice_no": ""}})
        self.assertEqual(result["fields"]["invoice_no"]["matched"], 0)
        self.assertEqual(result["totals"]["accuracy"], 0.0)

    def test_missing_file_is_reported(self):
        result = field_accuracy.compare({"a.pdf": truth_row(total="1.00")}, {})
        self.assertEqual(result["totals"]["missing_files"], ["a.pdf"])

    def test_accuracy_is_over_compared_fields(self):
        truth = {"a.pdf": truth_row(supplier="X", total="10.00")}
        batch = {"a.pdf": {"supplier": "X", "total": "11.00"}}
        self.assertEqual(field_accuracy.compare(truth, batch)["totals"]["accuracy"], 50.0)


class Cli(unittest.TestCase):
    def test_exit_code_follows_the_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            truth = Path(tmp) / "t.csv"
            truth.write_text("file,supplier,invoice_no,date,net,vat,total,currency,doc_type\n"
                             "a.pdf,X,,,,10.00,,,\n", encoding="utf-8")
            batch = Path(tmp) / "b.jsonl"
            batch.write_text(json.dumps({"file": "a.pdf", "verdict": "verified",
                                         "data": {"supplier": "X", "total": 10.0}}) + "\n", encoding="utf-8")
            self.assertEqual(field_accuracy.main(["--truth", str(truth), "--batch", str(batch)]), 0)
            self.assertEqual(field_accuracy.main(["--truth", str(truth), "--batch", str(batch), "--min", "101"]), 1)


if __name__ == "__main__":
    unittest.main()

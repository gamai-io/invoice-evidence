"""Deterministic checks: IBAN mod-97 and duplicate detection, plus the gate wiring.

No model, no network: the values are the ones a bookkeeper would check by hand, and the gate cases reuse the same
valid invoice shape as `test_flows`.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import checks  # noqa: E402
import evidence  # noqa: E402
import export  # noqa: E402
import invoice_extract  # noqa: E402

VALID_BA = "BA391290079401028494"
VALID_DE = "DE89370400440532013000"

INVOICE = {
    "supplier": "MOCK DOBAVLJAC DOO",
    "invoice_no": "MOCK-001",
    "date": "2026-10-20",
    "currency": "BAM",
    "items": [{"code": "R600", "name": "Rukavice 600mm", "qty": 4,
               "unit_price": 12.50, "line_total": 50.00}],
    "net_total": 50.00, "vat": 8.50, "total": 58.50,
}


def invoice(**overrides) -> dict:
    data = json.loads(json.dumps(INVOICE))
    data.update(overrides)
    return data


class IbanTests(unittest.TestCase):
    def test_ba_iban_passes(self) -> None:
        state, detail = checks.iban_ok("IBAN: " + VALID_BA)
        self.assertIs(state, True, detail)
        self.assertEqual(checks.mod97(VALID_BA), 1)

    def test_de_iban_passes(self) -> None:
        state, detail = checks.iban_ok(VALID_DE)
        self.assertIs(state, True, detail)

    def test_bad_checksum_fails(self) -> None:
        state, detail = checks.iban_ok(VALID_BA[:-1] + "5")
        self.assertIs(state, False, detail)
        self.assertIn("mod-97", detail)

    def test_iban_printed_in_groups_of_four(self) -> None:
        state, detail = checks.iban_ok("Žiro račun:  BA39 1290 0794 0102 8494  (UniCredit)")
        self.assertIs(state, True, detail)
        self.assertIn(VALID_BA, detail)

    def test_no_iban_is_not_an_error(self) -> None:
        for text in ("", None, "Faktura bez ijednog računa, ukupno 58,50 KM"):
            state, _detail = checks.iban_ok(text)
            self.assertIsNone(state)

    def test_lowercase_iban_passes(self) -> None:
        state, detail = checks.iban_ok(VALID_BA.lower())
        self.assertIs(state, True, detail)

    def test_hyphenated_iban_from_a_real_bih_invoice_passes(self) -> None:
        # att02_Faktura-82211_303_.pdf prints "Devizni IBAN: BA39-338-300-489-030-138-5".
        state, detail = checks.iban_ok("Devizni IBAN: BA39-338-300-489-030-138-5")
        self.assertIs(state, True, detail)
        self.assertIn("BA393383004890301385", detail)


class DuplicateTests(unittest.TestCase):
    def test_duplicate_by_invoice_number(self) -> None:
        records = [
            {"supplier": "Žabljak DOO", "invoice_no": "214/26"},
            {"supplier": "Žabljak DOO", "invoice_no": "214/26"},
        ]
        groups = checks.find_duplicates(records)
        self.assertEqual(len(groups), 1)
        self.assertEqual(list(groups.values()), [[0, 1]])

    def test_duplicate_by_sha256_when_number_is_missing(self) -> None:
        records = [
            {"supplier": "A", "invoice_no": None, "sha256": "ab" * 32},
            {"supplier": "A", "invoice_no": "", "sha256": "ab" * 32},
        ]
        groups = checks.find_duplicates(records)
        self.assertEqual(list(groups.values()), [[0, 1]])

    def test_three_identical_are_one_group(self) -> None:
        records = [{"supplier": "ŠPD", "invoice_no": "77"}] * 3
        groups = checks.find_duplicates(records)
        self.assertEqual(list(groups.values()), [[0, 1, 2]])

    def test_same_number_different_supplier_is_not_duplicate(self) -> None:
        records = [
            {"supplier": "Dobavljač A", "invoice_no": "100"},
            {"supplier": "Dobavljač B", "invoice_no": "100"},
        ]
        self.assertEqual(checks.find_duplicates(records), {})

    def test_diacritics_are_normalised(self) -> None:
        records = [
            {"supplier": "Žabljak DOO", "invoice_no": "5"},
            {"supplier": "Zabljak d.o.o.", "invoice_no": "5"},
        ]
        self.assertEqual(list(checks.find_duplicates(records).values()), [[0, 1]])

    def test_empty_records_are_skipped(self) -> None:
        self.assertEqual(checks.find_duplicates([]), {})
        self.assertEqual(checks.find_duplicates([{}, {"supplier": None, "invoice_no": None}]), {})

    def test_single_record_is_not_a_duplicate(self) -> None:
        self.assertEqual(checks.find_duplicates([{"supplier": "A", "invoice_no": "1"}]), {})


class GateIbanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = evidence.DB
        evidence.DB = Path(self.tmp.name) / "evidence.sqlite3"

    def tearDown(self) -> None:
        evidence.DB = self.old
        self.tmp.cleanup()

    def test_bad_iban_makes_the_invoice_unverified(self) -> None:
        data, problems = invoice_extract.gate(
            invoice(raw_text="Poziv na broj... IBAN " + VALID_BA[:-1] + "5"))
        self.assertIs(data["iban_ok"], False)
        self.assertTrue(any("mod-97" in p for p in problems), problems)

    def test_bad_iban_through_record_is_unverified(self) -> None:
        out = invoice_extract.record(b"img", invoice(iban="BA39 1290 0794 0102 8495"), [], "test")
        self.assertEqual(out["verdict"], "unverified")

    def test_good_iban_leaves_the_verdict_alone(self) -> None:
        data, problems = invoice_extract.gate(invoice(iban=VALID_DE))
        self.assertIs(data["iban_ok"], True)
        self.assertEqual(problems, [])
        out = invoice_extract.record(b"img", invoice(iban=VALID_DE), [], "test")
        self.assertEqual(out["verdict"], "verified")

    def test_missing_iban_is_none_without_a_problem(self) -> None:
        data, problems = invoice_extract.gate(invoice())
        self.assertIsNone(data["iban_ok"])
        self.assertFalse(any("iban" in p.lower() for p in problems), problems)

    def test_vision_schema_asks_for_the_iban(self) -> None:
        # the API path reaches the check through the extracted field, so the prompt must request it.
        self.assertIn('"iban"', invoice_extract.SCHEMA_PROMPT)

    def test_vision_payload_with_a_bad_iban_is_unverified(self) -> None:
        from unittest.mock import patch
        content = json.dumps(invoice(iban="BA39 1290 0794 0102 8495"))
        vision = {"via": "mock", "model": "mock", "raw": {"choices": [{"message": {"content": content}}]}}
        with patch("meta_adapter.vision", return_value=vision):
            out = invoice_extract.extract(b"img")
        self.assertIs(out["iban_ok"], False)
        self.assertEqual(out["verdict"], "unverified")


class ExportDuplicateTests(unittest.TestCase):
    def test_second_and_later_get_duplicate_of_and_problem(self) -> None:
        items = [
            {"id": 7, "supplier": "A", "invoice_no": "9", "duplicate_of": "", "problems": ""},
            {"id": 8, "supplier": "A", "invoice_no": "9", "duplicate_of": "", "problems": "net_total"},
            {"id": 9, "supplier": "A", "invoice_no": "9", "duplicate_of": "", "problems": ""},
        ]
        export.annotate_duplicates(items)
        self.assertEqual(items[0]["duplicate_of"], "")
        self.assertEqual(items[1]["duplicate_of"], "7")
        self.assertEqual(items[2]["duplicate_of"], "7")
        self.assertIn("duplicate", items[1]["problems"].split("; "))
        self.assertIn("net_total", items[1]["problems"].split("; "))
        self.assertEqual(items[0]["problems"], "")

    def test_csv_has_the_duplicate_columns(self) -> None:
        self.assertIn("duplicate_of", export.CSV_FIELDS)
        self.assertIn("problems", export.CSV_FIELDS)
        self.assertIn("invoice_no", export.CSV_FIELDS)

    def test_rows_read_supplier_and_number_from_the_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = evidence.DB
            evidence.DB = Path(tmp) / "evidence.sqlite3"
            try:
                evidence.add("invoice",
                             b"bytes",
                             {"extracted": {"supplier": "A DOO", "invoice_no": "42"},
                              "problems": ["vat 8.00 != 17% of 50.00"], "rule_problems": []},
                             "unverified")
                row = export.rows(str(evidence.DB))[0]
            finally:
                evidence.DB = old
        self.assertEqual(row["supplier"], "A DOO")
        self.assertEqual(row["invoice_no"], "42")
        self.assertEqual(row["problems"], "vat 8.00 != 17% of 50.00")
        self.assertEqual(row["duplicate_of"], "")


if __name__ == "__main__":
    unittest.main()

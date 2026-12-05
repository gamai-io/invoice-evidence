"""HISTORY_V1: an invoice already paid last month must be recognised on the next batch.

The in-batch duplicate check only sees the folder it is given. The accounting mistake is the same invoice in two
different months, so the second batch has to look in the evidence store. These tests use a mocked reader (the
bytes never need to be a real PDF): what is under test is the lookup, the marking and the payload, not the parser.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import batch_extract

import evidence

FIELDS = {
    "supplier": "Žabljak doo",
    "invoice_no": "214/26",
    "date": "2026-11-12",
    "currency": "BAM",
    "net_total": 840.0,
    "vat": 142.8,
    "total": 982.8,
}


def fields(**overrides):
    merged = dict(FIELDS)
    merged.update(overrides)
    return merged


class BatchHistory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self._old_db = evidence.DB
        evidence.DB = self.root / "db" / "evidence.sqlite3"

    def tearDown(self) -> None:
        evidence.DB = self._old_db
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------------------------------------------

    def write(self, folder: str, name: str, content: bytes | None = None) -> pathlib.Path:
        target = self.root / folder
        target.mkdir(parents=True, exist_ok=True)
        path = target / name
        path.write_bytes(content if content is not None else ("%PDF-1.4\n" + name).encode("utf-8"))
        return path

    def run_on(self, folder: str, out: str, store: bool, **field_overrides) -> dict:
        """One batch pass. The reader is mocked per file name so no real PDF is needed."""
        mapping = {"supplier": FIELDS["supplier"], "invoice_no": FIELDS["invoice_no"],
                   "date": FIELDS["date"], "currency": FIELDS["currency"],
                   "net_total": FIELDS["net_total"], "vat": FIELDS["vat"], "total": FIELDS["total"]}
        mapping.update(field_overrides)

        def fake_extract(path, lang="bos", direction="auto"):
            return (dict(mapping), "", "mock")

        with mock.patch.object(batch_extract.ocr_adapter, "extract_any", side_effect=fake_extract):
            return batch_extract.run([str(self.root / folder)],
                                     out_dir=self.root / out, store=store)

    def jsonl(self, out: str) -> list[dict]:
        text = (self.root / out / "out.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    # -- the same file in two separate runs ---------------------------------------------------------------

    def test_same_file_in_two_runs_is_duplicate_of_the_first(self) -> None:
        self.write("maj", "maj.pdf", b"%PDF-1.4\nsame invoice")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsame invoice")
        self.run_on("maj", "out-maj", store=True)
        summary = self.run_on("juni", "out-juni", store=True)
        row = self.jsonl("out-juni")[0]
        self.assertEqual(row["duplicate_of"], "maj.pdf")
        self.assertIn("duplicate", row["problems"])
        self.assertEqual(summary["duplicates_previous_runs"], 1)

    def test_same_number_different_bytes_is_still_duplicate(self) -> None:
        self.write("maj", "maj.pdf", b"%PDF-1.4\nfirst scan")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsecond scan, cleaner")
        self.run_on("maj", "out-maj", store=True)
        summary = self.run_on("juni", "out-juni", store=True)
        row = self.jsonl("out-juni")[0]
        self.assertEqual(row["duplicate_of"], "maj.pdf")
        self.assertIn("duplicate", row["problems"])
        self.assertEqual(summary["duplicates_previous_runs"], 1)

    def test_different_supplier_same_number_is_not_duplicate(self) -> None:
        self.write("maj", "maj.pdf")
        self.write("juni", "juni.pdf")
        self.run_on("maj", "out-maj", store=True)
        summary = self.run_on("juni", "out-juni", store=True, supplier="Druga firma doo")
        row = self.jsonl("out-juni")[0]
        self.assertEqual(row.get("duplicate_of") or "", "")
        self.assertNotIn("duplicate", row["problems"])
        self.assertEqual(summary["duplicates_previous_runs"], 0)

    def test_diacritics_are_ignored_when_matching_supplier(self) -> None:
        self.write("maj", "maj.pdf")
        self.write("juni", "juni.pdf")
        self.run_on("maj", "out-maj", store=True, supplier="Žabljak doo")
        summary = self.run_on("juni", "out-juni", store=True, supplier="Zabljak DOO")
        row = self.jsonl("out-juni")[0]
        self.assertEqual(row["duplicate_of"], "maj.pdf")
        self.assertEqual(summary["duplicates_previous_runs"], 1)

    def test_different_number_is_not_duplicate(self) -> None:
        self.write("maj", "maj.pdf")
        self.write("juni", "juni.pdf")
        self.run_on("maj", "out-maj", store=True)
        summary = self.run_on("juni", "out-juni", store=True, invoice_no="215/26")
        self.assertEqual(self.jsonl("out-juni")[0].get("duplicate_of") or "", "")
        self.assertEqual(summary["duplicates_previous_runs"], 0)

    # -- without --store ----------------------------------------------------------------------------------

    def test_without_store_the_database_is_never_touched(self) -> None:
        self.write("maj", "maj.pdf")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsame invoice")
        with mock.patch.object(evidence, "find_by_sha", side_effect=AssertionError("DB read without --store")), \
             mock.patch.object(evidence, "find_by_key", side_effect=AssertionError("DB read without --store")):
            self.run_on("maj", "out-maj", store=False)
            summary = self.run_on("juni", "out-juni", store=False)
        self.assertFalse(evidence.DB.exists())
        self.assertEqual(self.jsonl("out-juni")[0].get("duplicate_of") or "", "")
        self.assertEqual(summary["duplicates_previous_runs"], 0)

    def test_without_store_the_duplicates_counter_is_zero_even_for_a_repeat(self) -> None:
        self.write("maj", "maj.pdf", b"%PDF-1.4\nsame invoice")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsame invoice")
        self.run_on("maj", "out-maj", store=False)
        summary = self.run_on("juni", "out-juni", store=False)
        self.assertFalse(evidence.DB.exists())
        self.assertEqual(summary["duplicates_previous_runs"], 0)

    # -- chain and payload ----------------------------------------------------------------------------------

    def test_chain_stays_valid_after_both_writes(self) -> None:
        self.write("maj", "maj.pdf", b"%PDF-1.4\nsame invoice")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsame invoice")
        self.run_on("maj", "out-maj", store=True)
        self.run_on("juni", "out-juni", store=True)
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_payload_carries_duplicate_of_and_the_file_name(self) -> None:
        self.write("maj", "maj.pdf", b"%PDF-1.4\nsame invoice")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsame invoice")
        self.run_on("maj", "out-maj", store=True)
        self.run_on("juni", "out-juni", store=True)
        rows = evidence.find_by_sha(
            batch_extract.hashlib.sha256(b"%PDF-1.4\nsame invoice").hexdigest())
        self.assertEqual(len(rows), 2)
        second = rows[1]
        self.assertEqual(second["payload"].get("file"), "juni.pdf")
        self.assertEqual(second["payload"].get("duplicate_of"), "maj.pdf")
        self.assertIn("duplicate", second["payload"].get("problems") or [])

    def test_verify_page_shows_the_duplicate_problem(self) -> None:
        self.write("maj", "maj.pdf", b"%PDF-1.4\nsame invoice")
        self.write("juni", "juni.pdf", b"%PDF-1.4\nsame invoice")
        self.run_on("maj", "out-maj", store=True)
        self.run_on("juni", "out-juni", store=True)
        token = self.jsonl("out-juni")[0]["token"]
        import app
        model = app._verify_model(token)
        self.assertEqual(model["status"], "verified")       # the gate still passed; the duplicate is a problem
        self.assertIn("duplicate", model["problems"])

    # -- summary and in-batch interaction ------------------------------------------------------------------

    def test_summary_counts_files_and_previous_run_duplicates(self) -> None:
        self.write("juni", "a.pdf", b"%PDF-1.4\ninvoice A")
        self.write("juni", "b.pdf", b"%PDF-1.4\ninvoice B")
        self.run_on("juni", "out-first", store=True)
        self.write("juli", "c.pdf", b"%PDF-1.4\ninvoice A")
        self.write("juli", "d.pdf", b"%PDF-1.4\ninvoice B")
        summary = self.run_on("juli", "out-second", store=True)
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["duplicates_previous_runs"], 2)

    def test_in_batch_duplicates_do_not_count_as_previous_runs(self) -> None:
        self.write("juni", "a.pdf", b"%PDF-1.4\nsame invoice")
        self.write("juni", "b.pdf", b"%PDF-1.4\nsame invoice")
        summary = self.run_on("juni", "out", store=True)
        rows = self.jsonl("out")
        self.assertEqual(summary["duplicates_previous_runs"], 0)
        duplicate = next(r for r in rows if r["file"] == "b.pdf")
        self.assertEqual(duplicate["duplicate_of"], "a.pdf")
        self.assertIn("duplicate", duplicate["problems"])
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_second_run_of_a_two_file_folder_marks_both(self) -> None:
        self.write("maj", "a.pdf", b"%PDF-1.4\ninvoice A")
        self.write("juni", "a.pdf", b"%PDF-1.4\ninvoice A")
        self.run_on("maj", "out-maj", store=True)
        summary = self.run_on("juni", "out-juni", store=True)
        self.assertEqual(summary["duplicates_previous_runs"], 1)

    # -- evidence lookups directly ------------------------------------------------------------------------

    def test_find_by_key_normalises_like_checks_and_orders_by_id(self) -> None:
        first = evidence.add("invoice", b"one", {"extracted": {"supplier": "Žabljak doo",
                                                               "invoice_no": "214/26"}, "file": "maj.pdf"},
                             "verified")
        evidence.add("invoice", b"two", {"extracted": {"supplier": "Druga firma",
                                                       "invoice_no": "214/26"}, "file": "x.pdf"}, "verified")
        found = evidence.find_by_key("Zabljak DOO", "214/26")
        self.assertEqual([row["id"] for row in found], [first["id"]])
        self.assertEqual(found[0]["file"], "maj.pdf")

    def test_find_by_key_falls_back_to_evidence_id_without_a_file_field(self) -> None:
        row = evidence.add("invoice", b"flat", {"supplier": "Firma", "invoice_no": "77"}, "verified")
        found = evidence.find_by_key("Firma", "77")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["file"], f"evidence#{row['id']}")

    def test_find_by_key_without_a_number_matches_nothing(self) -> None:
        evidence.add("invoice", b"x", {"supplier": "Firma", "invoice_no": ""}, "verified")
        self.assertEqual(evidence.find_by_key("Firma", ""), [])
        self.assertEqual(evidence.find_by_key("Firma", None), [])

    def test_find_by_sha_returns_every_store_of_the_same_bytes(self) -> None:
        digest = evidence.sha256_bytes(b"same bytes")
        first = evidence.add("invoice", b"same bytes", {"file": "a.pdf"}, "verified")
        evidence.add("invoice", b"other", {"file": "b.pdf"}, "verified")
        second = evidence.add("invoice", b"same bytes", {"file": "c.pdf"}, "verified")
        rows = evidence.find_by_sha(digest.upper())
        self.assertEqual([row["id"] for row in rows], [first["id"], second["id"]])
        self.assertEqual(evidence.find_by_sha(""), [])


if __name__ == "__main__":
    unittest.main()

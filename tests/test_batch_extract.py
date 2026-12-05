"""Batch mode: a folder in, a CSV the bookkeeper can use plus a summary an auditor can re-check.

The PDFs are built here, in tmp, with reportlab: a line-item invoice (read through the document's own text layer),
the same invoice with a wrong total, and an unreadable file. Nothing large is copied and no network model is used -
`extract_any` and the gate decide, exactly as in the product.
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import batch_extract

HAVE_REPORTLAB = (importlib.util.find_spec("reportlab") is not None
                  and shutil.which("pdftotext") is not None)  # the extractor shells out to poppler


def make_invoice(path: pathlib.Path, total: str = "8.959,16") -> pathlib.Path:
    """The layout that reaches the text-layer parser: labels and their amounts sit two rows apart, so the column
    reader finds no totals and `extract_any` falls through to `parse`, which does read the item line."""
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    c.drawString(60, 800, "MOCK DOBAVLJAC DOO FAKTURA / RACUN")
    c.drawString(60, 780, "Broj: MOCK-77")
    c.drawString(60, 760, "Datum: 12.11.2026")
    c.drawString(60, 740, "Valuta: BAM")
    c.drawString(60, 700, "C-5520 Compressor 5 1.531,48 7.657,40")
    rows = (("Neto:", "7.657,40"), ("PDV 17%:", "1.301,76"), ("UKUPNO:", total))
    for index, (label, amount) in enumerate(rows):
        top = 640 - index * 60
        c.drawString(60, top, label)
        c.drawString(60, top - 20, "..... opis .....")
        c.drawRightString(520, top - 40, amount)
    c.showPage()
    c.save()
    return path


def read_csv(out_dir: pathlib.Path) -> list[dict]:
    with (out_dir / "out.csv").open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


class BatchOutput(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.files = self.root / "in"
        self.files.mkdir()
        self.out = self.root / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_on(self, *paths: pathlib.Path) -> dict:
        return batch_extract.run([str(p) for p in paths], out_dir=self.out)

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_csv_has_a_row_per_line_item(self) -> None:
        make_invoice(self.files / "invoice.pdf")
        self.run_on(self.files)
        rows = read_csv(self.out)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["line_desc"], "C-5520 Compressor")
        self.assertAlmostEqual(float(row["qty"]), 5.0)
        self.assertAlmostEqual(float(row["unit_price"]), 1531.48)
        self.assertAlmostEqual(float(row["line_total"]), 7657.4)
        self.assertEqual(row["verdict"], "verified")
        self.assertEqual(row["problems"], "")

    def test_csv_header_is_the_documented_one(self) -> None:
        self.run_on(self.files)                   # an empty folder still writes the header
        with (self.out / "out.csv").open(encoding="utf-8") as handle:
            header = next(csv.reader(handle))
        self.assertEqual(header, batch_extract.COLUMNS)
        for name in ("line_desc", "qty", "unit_price", "line_total", "verdict", "problems"):
            self.assertIn(name, header)

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_unverified_invoice_carries_problems(self) -> None:
        make_invoice(self.files / "wrong.pdf", total="9.959,16")
        summary = self.run_on(self.files)
        self.assertEqual(summary["unverified"], 1)
        row = read_csv(self.out)[0]
        self.assertEqual(row["verdict"], "unverified")
        self.assertIn("total", row["problems"])

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_a_document_without_items_is_one_header_row(self) -> None:
        make_invoice(self.files / "invoice.pdf")
        fields = {"supplier": "MOCK DOBAVLJAC DOO", "invoice_no": "M-1", "date": "2026-11-12",
                  "currency": "BAM", "items": [], "net_total": 840.0, "vat": 142.8, "total": 982.8}
        with mock.patch.object(batch_extract.ocr_adapter, "extract_any",
                               return_value=(fields, "", "pdf-columns")):
            summary = self.run_on(self.files)
        rows = read_csv(self.out)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["line_desc"], "")
        self.assertEqual(rows[0]["invoice_no"], "M-1")
        self.assertAlmostEqual(float(rows[0]["total"]), 982.8)
        self.assertEqual(rows[0]["verdict"], "verified")
        self.assertEqual(summary["verified"], 1)

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_summary_sha256_matches_hashlib(self) -> None:
        first = make_invoice(self.files / "invoice.pdf")
        second = make_invoice(self.files / "wrong.pdf", total="9.959,16")
        summary = self.run_on(self.files)
        for path in (first, second):
            self.assertEqual(summary["sha256"][path.name],
                             hashlib.sha256(path.read_bytes()).hexdigest())

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_jsonl_has_one_object_per_file(self) -> None:
        make_invoice(self.files / "invoice.pdf")
        make_invoice(self.files / "wrong.pdf", total="9.959,16")
        self.run_on(self.files)
        lines = (self.out / "out.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        entries = [json.loads(line) for line in lines]
        self.assertEqual({e["file"] for e in entries}, {"invoice.pdf", "wrong.pdf"})
        self.assertEqual({e["verdict"] for e in entries}, {"verified", "unverified"})

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_exit_zero_when_at_least_one_verifies(self) -> None:
        make_invoice(self.files / "invoice.pdf")
        summary = self.run_on(self.files)
        self.assertEqual(batch_extract.exit_code(summary), 0)

    @unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
    def test_exit_two_when_nothing_verifies(self) -> None:
        make_invoice(self.files / "wrong.pdf", total="9.959,16")
        summary = self.run_on(self.files)
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(batch_extract.exit_code(summary), 2)

    def test_exit_one_when_a_file_cannot_be_read(self) -> None:
        (self.files / "broken.pdf").write_bytes(b"%PDF-1.4\nthis is not a pdf body\n")
        summary = self.run_on(self.files)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(batch_extract.exit_code(summary), 1)
        row = read_csv(self.out)[0]
        self.assertEqual(row["verdict"], "error")
        self.assertTrue(row["problems"])

    def test_empty_folder_is_clean_output_and_exits_one(self) -> None:
        summary = self.run_on(self.files)
        self.assertEqual(summary["files"], 0)
        self.assertEqual(batch_extract.exit_code(summary), 1)
        with (self.out / "out.csv").open(encoding="utf-8") as handle:
            self.assertEqual(next(csv.reader(handle)), batch_extract.COLUMNS)
        self.assertEqual(read_csv(self.out), [])
        self.assertEqual((self.out / "out.jsonl").read_text(encoding="utf-8"), "")
        saved = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["files"], 0)
        self.assertEqual(saved["sha256"], {})


class BatchRobustness(unittest.TestCase):
    """OUTPUT_ENCODING_V1 / LOCK_V1: odd file names and a busy store must not cost the run its results."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.files = self.root / "in"
        self.files.mkdir()
        self.out = self.root / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_file_name_that_is_not_utf8_does_not_lose_the_run(self) -> None:
        good = self.files / "bad.pdf"
        good.write_bytes(b"%PDF-1.4\n% not really a pdf")
        # a name POSIX hands back as lone surrogates: os.rename with bytes creates it
        os.rename(str(good), str(good).encode().replace(b"bad", b"\xff"))
        summary = batch_extract.run([str(self.files)], out_dir=str(self.out))
        self.assertEqual(summary["files"], 1)
        for name in ("out.csv", "out.jsonl", "summary.json"):
            self.assertTrue((self.out / name).exists(), f"{name} must be written")
        entries = [json.loads(line) for line in
                   (self.out / "out.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        self.assertIn(".pdf", entries[0]["file"])
        self.assertNotIn("\udcff", entries[0]["file"])
        saved = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["files"], 1)
        self.assertEqual(len(read_csv(self.out)), 1)

    def test_a_locked_database_is_reported_not_raised(self) -> None:
        import evidence

        old_db, old_timeout = evidence.DB, evidence.BUSY_TIMEOUT_MS
        evidence.DB = self.root / "db" / "evidence.sqlite3"
        evidence.BUSY_TIMEOUT_MS = 250          # keep the test fast; the product default is 10 s
        holder = None
        try:
            evidence.add("invoice", b"seed", {"n": 0}, "verified")     # create schema + WAL
            (self.files / "locked.pdf").write_bytes(b"%PDF-1.4\n% fake")
            holder = sqlite3.connect(evidence.DB, isolation_level=None)
            holder.execute("BEGIN EXCLUSIVE")
            fields = {"supplier": "MOCK DOO", "invoice_no": "L-1", "date": "2026-12-05", "currency": "BAM",
                      "items": [], "net_total": 100.0, "vat": 17.0, "total": 117.0}
            with mock.patch.object(batch_extract.ocr_adapter, "extract_any",
                                   return_value=(fields, "", "mock")):
                summary = batch_extract.run([str(self.files)], out_dir=str(self.out), store=True)
        finally:
            if holder is not None:
                holder.execute("ROLLBACK")
                holder.close()
            evidence.DB, evidence.BUSY_TIMEOUT_MS = old_db, old_timeout
        # the run finished and wrote its three files; the lock is a named problem, not a traceback
        self.assertEqual(summary["files"], 1)
        for name in ("out.csv", "out.jsonl", "summary.json"):
            self.assertTrue((self.out / name).exists(), f"{name} must be written despite the lock")
        entries = [json.loads(line) for line in
                   (self.out / "out.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertIn("evidence: database is locked by another process", entries[0]["problems"])


if __name__ == "__main__":
    unittest.main()


class BatchEvidenceStore(unittest.TestCase):
    """--store must leave a verifiable trail, and no trail at all when it is off."""

    def _one_pdf(self, tmp):
        import shutil
        corpus = pathlib.Path("/root/work/invoices_real")
        try:
            readable = corpus.is_dir()
        except OSError:  # a runner without access to /root gets a permission error, not a False
            readable = False
        if not readable:
            self.skipTest("real corpus is not on this host")
        src = sorted(corpus.glob("*.pdf"))[:1]
        if not src:
            self.skipTest("real corpus is empty on this host")
        dst = pathlib.Path(tmp) / src[0].name
        shutil.copy(src[0], dst)
        return dst

    def test_store_writes_a_token_and_a_valid_chain(self):
        import evidence
        with tempfile.TemporaryDirectory() as tmp:
            old_db = evidence.DB
            evidence.DB = pathlib.Path(tmp) / "db" / "evidence.sqlite3"
            try:
                pdf = self._one_pdf(tmp)
                summary = batch_extract.run([pdf], out_dir=pathlib.Path(tmp) / "out", store=True)
                rows = [json.loads(line) for line in
                        (pathlib.Path(tmp) / "out" / "out.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(summary["files"], 1)
                self.assertTrue(rows[0].get("token"))
                self.assertTrue(rows[0].get("evidence_id"))
                self.assertEqual(evidence.verify_chain(), (True, None))
            finally:
                evidence.DB = old_db

    def test_without_store_the_database_is_untouched(self):
        import evidence
        with tempfile.TemporaryDirectory() as tmp:
            old_db = evidence.DB
            evidence.DB = pathlib.Path(tmp) / "db" / "evidence.sqlite3"
            try:
                pdf = self._one_pdf(tmp)
                batch_extract.run([pdf], out_dir=pathlib.Path(tmp) / "out")
                self.assertFalse(evidence.DB.exists())
            finally:
                evidence.DB = old_db


class PrintedVatRate(unittest.TestCase):
    """The CSV must show the rate that was printed, not the BiH default."""

    def test_zero_rate_is_written_as_zero(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"supplier": "X", "invoice_no": "1", "net_total": "100.00", "vat": "0.00",
                          "total": "100.00", "vat_rate": 0.0, "currency": "EUR"}}
        row = batch_extract.csv_rows(entry)[0]
        self.assertEqual(row["vat_rate"], "0.00")
        self.assertEqual(row["net"], "100")

    def test_missing_rate_falls_back_to_the_bih_default(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"supplier": "X", "invoice_no": "1", "net_total": "100.00", "vat": "17.00",
                          "total": "117.00"}}
        row = batch_extract.csv_rows(entry)[0]
        self.assertEqual(row["vat_rate"], "0.17")


class IbanColumns(unittest.TestCase):
    """The gate decides iban_ok, but the bookkeeper also wants the number that was checked."""

    def test_iban_from_printed_text_is_exported(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"supplier": "X", "invoice_no": "1", "net_total": "10", "vat": "1.7",
                          "total": "11.7", "raw_text": "Uplata na IBAN BA39 3383 0048 9030 1385",
                          "iban_ok": True}}
        row = batch_extract.csv_rows(entry)[0]
        self.assertEqual(row["iban"], "BA393383004890301385")
        self.assertEqual(row["iban_ok"], "ok")

    def test_failed_iban_is_marked(self):
        entry = {"file": "a.pdf", "verdict": "unverified",
                 "data": {"supplier": "X", "raw_text": "IBAN BA39 3383 0048 9030 1386", "iban_ok": False}}
        row = batch_extract.csv_rows(entry)[0]
        self.assertEqual(row["iban_ok"], "failed")

    def test_no_iban_leaves_both_cells_empty(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"supplier": "X", "net_total": "10", "vat": "1.7", "total": "11.7", "raw_text": "nema"}}
        row = batch_extract.csv_rows(entry)[0]
        self.assertEqual(row["iban"], "")
        self.assertEqual(row["iban_ok"], "")


class VatRateSource(unittest.TestCase):
    """The export must say whether the rate was printed or assumed."""

    def test_printed_rate_is_named(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"supplier": "X", "net_total": "100", "vat": "0", "total": "100",
                          "vat_rate": 0.0, "vat_rate_source": "printed"}}
        self.assertEqual(batch_extract.csv_rows(entry)[0]["vat_rate_source"], "printed")

    def test_default_rate_is_named(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"supplier": "X", "net_total": "100", "vat": "17", "total": "117",
                          "vat_rate": 0.17, "vat_rate_source": "default"}}
        self.assertEqual(batch_extract.csv_rows(entry)[0]["vat_rate_source"], "default")


class OcrTimeout(unittest.TestCase):
    """A busy host is not a broken document."""

    def test_timeout_becomes_unverified_with_a_reason(self):
        import subprocess
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            pdf = pathlib.Path(tmp) / "a.pdf"
            pdf.write_bytes(b"%PDF-1.4 dummy")
            with mock.patch.object(batch_extract.ocr_adapter, "extract_any",
                                   side_effect=subprocess.TimeoutExpired(cmd="tesseract", timeout=120)):
                entry = batch_extract.process_file(pdf)
        self.assertEqual(entry["verdict"], "unverified")
        self.assertEqual(entry["source"], "timeout")
        self.assertTrue(any("timed out" in p for p in entry["problems"]))


class BookableFlag(unittest.TestCase):
    """Verified is arithmetic; bookable is "may be posted". A proforma is not."""

    def _row(self, **data):
        entry = {"file": "a.pdf", "verdict": "verified", "data": data}
        return batch_extract.csv_rows(entry)[0]

    def test_invoice_is_bookable(self):
        self.assertEqual(self._row(doc_type="invoice", net_total="10", vat="0", total="10")["bookable"], "yes")

    def test_offer_is_not_bookable(self):
        self.assertEqual(self._row(doc_type="offer", net_total="10", vat="0", total="10")["bookable"], "no")

    def test_duplicate_is_not_bookable(self):
        entry = {"file": "a.pdf", "verdict": "verified", "duplicate_of": "b.pdf",
                 "data": {"doc_type": "invoice", "net_total": "10", "vat": "0", "total": "10"}}
        self.assertEqual(batch_extract.csv_rows(entry)[0]["bookable"], "no")

    def test_unverified_is_not_bookable(self):
        entry = {"file": "a.pdf", "verdict": "unverified",
                 "data": {"doc_type": "invoice", "net_total": "10", "vat": "0", "total": "10"}}
        self.assertEqual(batch_extract.csv_rows(entry)[0]["bookable"], "no")


class ProformaNotBookable(unittest.TestCase):
    def test_proforma_is_not_bookable(self):
        entry = {"file": "a.pdf", "verdict": "verified",
                 "data": {"doc_type": "proforma", "net_total": "100", "vat": "17", "total": "117"}}
        self.assertEqual(batch_extract.csv_rows(entry)[0]["bookable"], "no")

"""The pilot's folder watch: only new files are read, a restart continues, a half-copied file waits.

The rules here are about the folder, not about reading a PDF: the reader is injected, so these tests need neither
poppler nor tesseract and run on any runner. One integration test at the end uses the real fixture and skips when
the rasteriser is not installed.
"""
import hashlib
import json
import os
import pathlib
import shutil
import tempfile
import time
import unittest

import watch

FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "small_invoice.pdf"


def fake_process(path, rules=None, lang="bos", direction="auto"):
    """Stands in for `batch_extract.process_file`: a verified, bookable invoice with no line items."""
    raw = pathlib.Path(path).read_bytes()
    if path.name.startswith("nije"):
        return {"file": path.name, "path": str(path), "verdict": "error", "sha256": "",
                "problems": ["cannot read: not a pdf"], "rule_problems": [], "source": "error"}
    data = {"doc_type": "invoice", "supplier": "Dobavljač d.o.o.", "invoice_no": "17/2026",
            "date": "2026-01-15", "currency": "BAM", "net_total": 100.0, "vat": 17.0, "total": 117.0,
            "vat_rate": 0.17, "vat_rate_source": "printed", "iban_ok": None}
    return {"file": path.name, "path": str(path), "verdict": "verified", "problems": [], "rule_problems": [],
            "sha256": hashlib.sha256(raw).hexdigest(), "data": data, "source": "pdf-text",
            "items_parsed": [], "items_reconcile": False, "no_totals": False}


class WatchFolder(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="watch-test-"))
        self.inbox = self.tmp / "in"
        self.out = self.tmp / "out"
        self.inbox.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def drop(self, name="faktura.pdf", age=120, body=None):
        target = self.inbox / name
        if body is None:
            shutil.copy(FIXTURE, target)
        else:
            target.write_bytes(body)
        when = time.time() - age
        os.utime(target, (when, when))
        return target

    def rows(self):
        path = self.out / watch.CSV_NAME
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def entries(self):
        path = self.out / watch.JSONL_NAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def run_once(self, **kwargs):
        kwargs.setdefault("store", False)
        kwargs.setdefault("process", fake_process)
        return watch.scan_once(self.inbox, self.out, min_age=0, **kwargs)


class FirstPass(WatchFolder):
    def test_one_document_one_row_and_one_state_entry(self):
        self.drop()
        summary = self.run_once()
        self.assertEqual((summary["new"], summary["verified"], summary["rows"]), (1, 1, 1))
        self.assertEqual(len(self.rows()), 2)                       # header + one row
        self.assertEqual(len(self.entries()), 1)
        state = json.loads((self.out / watch.STATE_NAME).read_text(encoding="utf-8"))
        self.assertIn("faktura.pdf", state["processed"])
        self.assertEqual(state["processed"]["faktura.pdf"]["verdict"], "verified")

    def test_the_second_pass_reads_nothing(self):
        self.drop()
        self.run_once()
        summary = self.run_once()
        self.assertEqual((summary["seen"], summary["new"], summary["rows"]), (1, 0, 0))
        self.assertEqual(len(self.rows()), 2)

    def test_a_changed_file_is_read_again(self):
        target = self.drop()
        self.run_once()
        later = time.time() - 30                                    # different mtime, still in the past
        os.utime(target, (later, later))
        summary = self.run_once()
        self.assertEqual(summary["new"], 1)
        self.assertEqual(len(self.rows()), 3)

    def test_the_header_is_written_once_across_passes(self):
        self.drop("a.pdf")
        self.run_once()
        self.drop("b.pdf")
        self.run_once()
        lines = self.rows()
        self.assertEqual(len(lines), 3)
        self.assertEqual(sum(1 for line in lines if line.startswith("file,")), 1)


class Safety(WatchFolder):
    def test_a_file_still_being_written_waits(self):
        self.drop(age=0)
        summary = watch.scan_once(self.inbox, self.out, min_age=60, store=False, process=fake_process)
        self.assertEqual((summary["new"], summary["waiting"]), (0, 1))
        self.assertEqual(self.rows(), [])

    def test_a_corrupt_state_file_is_moved_aside_not_swallowed(self):
        self.drop()
        self.run_once()
        (self.out / watch.STATE_NAME).write_text("{not json", encoding="utf-8")
        summary = self.run_once()
        self.assertEqual(summary["new"], 1)                          # read again, on purpose
        corrupt = list(self.out.glob(watch.STATE_NAME + ".corrupt-*"))
        self.assertEqual(len(corrupt), 1)
        self.assertEqual(corrupt[0].read_text(encoding="utf-8"), "{not json")

    def test_the_state_is_replaced_not_patched(self):
        self.drop()
        self.run_once()
        self.assertFalse((self.out / (watch.STATE_NAME + ".tmp")).exists())

    def test_a_non_ascii_name_is_kept(self):
        self.drop(name="Faktura-ŠĐČĆŽ-2026.pdf")
        summary = self.run_once()
        self.assertEqual(summary["new"], 1)
        state = (self.out / watch.STATE_NAME).read_text(encoding="utf-8")
        self.assertIn("Faktura-ŠĐČĆŽ-2026.pdf", state)

    def test_a_broken_file_is_an_error_not_a_crash(self):
        self.drop(name="nije-faktura.pdf", body=b"not a pdf at all")
        summary = self.run_once()
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(watch.exit_code(summary), 1)

    def test_a_subfolder_is_ignored(self):
        (self.inbox / "arhiva").mkdir()
        self.drop()
        summary = self.run_once()
        self.assertEqual(summary["seen"], 1)


class ExitCodes(unittest.TestCase):
    def test_verified_is_zero(self):
        self.assertEqual(watch.exit_code({"errors": 0, "new": 1, "verified": 1}), 0)

    def test_nothing_verified_is_two(self):
        self.assertEqual(watch.exit_code({"errors": 0, "new": 1, "verified": 0}), 2)

    def test_nothing_to_do_is_zero(self):
        self.assertEqual(watch.exit_code({"errors": 0, "new": 0, "verified": 0}), 0)


class StatusAndStore(WatchFolder):
    def test_status_counts_by_verdict(self):
        self.drop()
        self.run_once()
        info = watch.status(self.out)
        self.assertEqual(info["documents"], 1)
        self.assertEqual(info["by_verdict"], {"verified": 1})

    def test_store_writes_a_token_and_a_valid_chain(self):
        import evidence

        old_db, old_archive = evidence.DB, os.environ.get("FLOOR_ARCHIVE_DIR")
        evidence.DB = self.tmp / "db" / "evidence.sqlite3"
        os.environ["FLOOR_ARCHIVE_DIR"] = str(self.tmp / "blobs")
        try:
            self.drop()
            summary = self.run_once(store=True)
            self.assertEqual(summary["verified"], 1)
            entry = self.entries()[0]
            self.assertTrue(entry.get("token"))
            self.assertEqual(evidence.verify_chain(), (True, None))
        finally:
            evidence.DB = old_db
            if old_archive is None:
                os.environ.pop("FLOOR_ARCHIVE_DIR", None)
            else:
                os.environ["FLOOR_ARCHIVE_DIR"] = old_archive

    def test_the_same_invoice_under_a_second_name_is_a_duplicate(self):
        import evidence

        old_db, old_archive = evidence.DB, os.environ.get("FLOOR_ARCHIVE_DIR")
        evidence.DB = self.tmp / "db" / "evidence.sqlite3"
        os.environ["FLOOR_ARCHIVE_DIR"] = str(self.tmp / "blobs")
        try:
            first = self.drop("original.pdf")
            self.run_once(store=True)
            shutil.copy(first, self.inbox / "kopija.pdf")
            later = time.time() - 60
            os.utime(self.inbox / "kopija.pdf", (later, later))
            self.run_once(store=True)
            last = self.entries()[-1]
            self.assertEqual(last.get("duplicate_of"), "original.pdf")
            self.assertIn("duplicate", last.get("problems") or [])
        finally:
            evidence.DB = old_db
            if old_archive is None:
                os.environ.pop("FLOOR_ARCHIVE_DIR", None)
            else:
                os.environ["FLOOR_ARCHIVE_DIR"] = old_archive


class CommandLine(WatchFolder):
    def test_once_from_the_command_line(self):
        self.drop()
        original = watch.batch_extract.process_file
        watch.batch_extract.process_file = fake_process
        try:
            code = watch.main([str(self.inbox), "--out", str(self.out), "--once", "--no-store", "--min-age", "0"])
        finally:
            watch.batch_extract.process_file = original
        self.assertEqual(code, 0)
        self.assertEqual(len(self.rows()), 2)

    def test_status_prints_json(self):
        self.drop()
        self.run_once()
        self.assertEqual(watch.main(["--out", str(self.out), "--status"]), 0)

    def test_a_missing_folder_is_not_a_failure_for_cron(self):
        code = watch.main([str(self.tmp / "nema"), "--out", str(self.out), "--once", "--no-store"])
        self.assertEqual(code, 0)


class Integration(WatchFolder):
    """With the real reader, on a real PDF — only where poppler is installed (CI's plain test job is not)."""

    def test_a_real_invoice_is_read_and_stored(self):
        if not (shutil.which("pdftotext") and shutil.which("tesseract")):
            self.skipTest("poppler/tesseract are not installed on this runner")
        import evidence

        old_db, old_archive = evidence.DB, os.environ.get("FLOOR_ARCHIVE_DIR")
        evidence.DB = self.tmp / "db" / "evidence.sqlite3"
        os.environ["FLOOR_ARCHIVE_DIR"] = str(self.tmp / "blobs")
        try:
            self.drop()
            summary = watch.scan_once(self.inbox, self.out, min_age=0, store=True)
            self.assertEqual(summary["verified"], 1)
            self.assertTrue(self.entries()[0].get("token"))
            self.assertEqual(evidence.verify_chain(), (True, None))
        finally:
            evidence.DB = old_db
            if old_archive is None:
                os.environ.pop("FLOOR_ARCHIVE_DIR", None)
            else:
                os.environ["FLOOR_ARCHIVE_DIR"] = old_archive


if __name__ == "__main__":
    unittest.main()

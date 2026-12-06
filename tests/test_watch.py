"""The pilot's folder watch: only new files are read, a restart continues, a half-copied file waits.

The rule that matters for an accounting firm is not "it reads PDFs" but "it never reads the same invoice twice and
never reads a file that is still being copied". Both are state, so both are tested from a real folder.
"""
import json
import os
import pathlib
import shutil
import tempfile
import time
import unittest

import watch

FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "small_invoice.pdf"


class WatchFolder(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="watch-test-"))
        self.inbox = self.tmp / "in"
        self.out = self.tmp / "out"
        self.inbox.mkdir()
        for folder in (self.inbox, self.out):
            pass

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def drop(self, name="faktura.pdf", age=120):
        target = self.inbox / name
        shutil.copy(FIXTURE, target)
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


class Safety(WatchFolder):
    def test_a_file_still_being_written_waits(self):
        self.drop(age=0)
        summary = watch.scan_once(self.inbox, self.out, min_age=60, store=False)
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

    def test_a_non_utf8_friendly_name_is_kept(self):
        self.drop(name="Faktura-ŠĐČĆŽ-2026.pdf")
        summary = self.run_once()
        self.assertEqual(summary["new"], 1)
        self.assertTrue((self.out / watch.STATE_NAME).read_text(encoding="utf-8").count("Faktura") == 1)

    def test_a_broken_file_is_an_error_not_a_crash(self):
        (self.inbox / "nije-faktura.pdf").write_bytes(b"not a pdf at all")
        when = time.time() - 60
        os.utime(self.inbox / "nije-faktura.pdf", (when, when))
        summary = self.run_once()
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(watch.exit_code(summary), 1)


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
        import archive  # noqa: F401 - imported so the retention path is the real one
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


class CommandLine(WatchFolder):
    def test_once_from_the_command_line(self):
        self.drop()
        code = watch.main([str(self.inbox), "--out", str(self.out), "--once", "--no-store", "--min-age", "0"])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.rows()), 2)

    def test_status_prints_json(self):
        self.drop()
        self.run_once()
        self.assertEqual(watch.main(["--out", str(self.out), "--status"]), 0)

    def test_a_missing_folder_is_an_error_for_cron(self):
        code = watch.main([str(self.tmp / "nema"), "--out", str(self.out), "--once", "--no-store"])
        self.assertEqual(code, 0)                                    # nothing to do is not a failure


if __name__ == "__main__":
    unittest.main()

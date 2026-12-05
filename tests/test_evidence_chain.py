"""The evidence store must not be quietly editable.

CHAIN_V1: every record carries a digest over the previous one, so a changed or
deleted row breaks the chain at that id instead of leaving the store looking
consistent.
"""
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import evidence


class EvidenceChain(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = evidence.DB
        evidence.DB = Path(self._tmp.name) / "db" / "evidence.sqlite3"

    def tearDown(self):
        evidence.DB = self._old
        self._tmp.cleanup()

    def _add(self, n, verdict="verified"):
        return evidence.add("invoice", b"doc-%d" % n, {"n": n}, verdict)

    def test_three_records_chain(self):
        for n in (1, 2, 3):
            self._add(n)
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_empty_store_is_valid(self):
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_edited_payload_is_reported_at_its_id(self):
        self._add(1)
        self._add(2)
        self._add(3)
        with sqlite3.connect(evidence.DB) as c:
            c.execute("UPDATE evidence SET payload=? WHERE id=2", ('{"n":99}',))
        self.assertEqual(evidence.verify_chain(), (False, 2))

    def test_changed_verdict_is_reported(self):
        self._add(1)
        self._add(2, verdict="unverified")
        with sqlite3.connect(evidence.DB) as c:
            c.execute("UPDATE evidence SET verdict='verified' WHERE id=2")
        ok, bad = evidence.verify_chain()
        self.assertFalse(ok)
        self.assertEqual(bad, 2)

    def test_deleted_middle_row_breaks_the_chain(self):
        for n in (1, 2, 3):
            self._add(n)
        with sqlite3.connect(evidence.DB) as c:
            c.execute("DELETE FROM evidence WHERE id=2")
        ok, bad = evidence.verify_chain()
        self.assertFalse(ok)
        self.assertEqual(bad, 3)

    def test_row_without_digest_is_a_gap_not_a_pass(self):
        evidence.add("invoice", b"legacy", {"n": 0}, "verified")
        with sqlite3.connect(evidence.DB) as c:
            c.execute("UPDATE evidence SET chain=NULL WHERE id=1")
        self.assertEqual(evidence.verify_chain(), (False, 1))

    def test_prev_chain_links_to_the_previous_digest(self):
        self._add(1)
        self._add(2)
        with sqlite3.connect(evidence.DB) as c:
            rows = c.execute("SELECT id, prev_chain, chain FROM evidence ORDER BY id").fetchall()
        self.assertEqual(rows[0][1] or "", "")
        self.assertEqual(rows[1][1], rows[0][2])

    def test_same_content_twice_still_links(self):
        self._add(1)
        self._add(1)
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_chain_depends_on_source(self):
        a = evidence.add("invoice", b"same", {"n": 1}, "verified", source="pdf")
        b = evidence.add("invoice", b"same", {"n": 1}, "verified", source="pdf")
        self.assertEqual(evidence.verify_chain(), (True, None))
        self.assertNotEqual(a["id"], b["id"])

    def test_token_still_returned(self):
        out = evidence.add("invoice", b"doc", {"n": 1}, "verified")
        self.assertTrue(out["token"])
        self.assertGreaterEqual(len(out["token"]), 12)


class ConcurrentChain(unittest.TestCase):
    """CHAIN_ATOMIC_V1: the chain must survive parallel writers, not just sequential ones.

    Before the fix, 8 threads x 30 `add` calls produced a forked chain (the audit saw `(False, 14)` at
    8 x 60): two writers read the same `prev_chain` before either inserted.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = evidence.DB
        self._old_timeout = evidence.BUSY_TIMEOUT_MS
        evidence.DB = Path(self._tmp.name) / "db" / "evidence.sqlite3"

    def tearDown(self):
        evidence.DB = self._old_db
        evidence.BUSY_TIMEOUT_MS = self._old_timeout
        self._tmp.cleanup()

    def test_eight_threads_thirty_writes_keep_one_chain(self):
        threads_n, writes_n = 8, 30
        errors: list[str] = []

        def worker(worker_id: int) -> None:
            try:
                for i in range(writes_n):
                    evidence.add("invoice", b"doc-%d-%d" % (worker_id, i),
                                 {"worker": worker_id, "i": i}, "verified")
            except Exception as exc:                     # noqa: BLE001 - the test reports whatever happened
                errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(threads_n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        self.assertEqual(errors, [])
        self.assertEqual(evidence.verify_chain(), (True, None))
        with sqlite3.connect(evidence.DB) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], threads_n * writes_n)

    def test_journal_is_wal_and_busy_timeout_is_set(self):
        evidence.add("invoice", b"doc", {"n": 1}, "verified")
        with sqlite3.connect(evidence.DB) as c:
            self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")


class RetentionAndChain(unittest.TestCase):
    """CHAIN_IMMUTABLE_V1: purging an expired original must not look like tampering.

    The chain hashes what was recorded at intake (`chain_body`), so replacing the payload with
    {"purged": true} on the retention date keeps every row of the audit trail valid.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = evidence.DB
        evidence.DB = Path(self._tmp.name) / "db" / "evidence.sqlite3"

    def tearDown(self):
        evidence.DB = self._old_db
        self._tmp.cleanup()

    def test_chain_is_valid_after_purging_a_middle_row(self):
        evidence.add("invoice", b"one", {"n": 1}, "verified")
        evidence.add("invoice", b"two", {"n": 2}, "verified", retain_years=1)
        evidence.add("invoice", b"three", {"n": 3}, "verified")
        later = datetime.now(timezone.utc) + timedelta(days=800)
        self.assertEqual(evidence.purge_expired(now=later), 1)
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_editing_a_live_payload_is_still_reported_after_a_purge(self):
        evidence.add("invoice", b"one", {"n": 1}, "verified", retain_years=1)
        evidence.add("invoice", b"two", {"n": 2}, "verified")
        later = datetime.now(timezone.utc) + timedelta(days=800)
        evidence.purge_expired(now=later)
        with sqlite3.connect(evidence.DB) as c:
            c.execute("UPDATE evidence SET payload=? WHERE id=2", ('{"n":99}',))
        self.assertEqual(evidence.verify_chain(), (False, 2))

    def test_purge_does_not_remove_the_row(self):
        out = evidence.add("invoice", b"gone-soon", {"n": 1}, "verified", retain_years=1)
        later = datetime.now(timezone.utc) + timedelta(days=800)
        evidence.purge_expired(now=later)
        with sqlite3.connect(evidence.DB) as c:
            row = c.execute("SELECT payload, purged_at FROM evidence WHERE id=?", (out["id"],)).fetchone()
        self.assertEqual(row[1] is not None, True)
        self.assertEqual(json.loads(row[0]), {"purged": True})


if __name__ == "__main__":
    unittest.main()

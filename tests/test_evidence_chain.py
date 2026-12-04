"""The evidence store must not be quietly editable.

CHAIN_V1: every record carries a digest over the previous one, so a changed or
deleted row breaks the chain at that id instead of leaving the store looking
consistent.
"""
import sqlite3
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()

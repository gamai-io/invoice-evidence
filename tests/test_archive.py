"""RETENTION_V1: the store must keep the original document, not only its hash, and destroy it on time.

Zakon o računovodstvu FBiH 15/21 čl. 48/49 keeps bookkeeping records for 10 years; a SHA-256 proves "same file",
it cannot give the file back. These tests pin the archive (dedupe, permissions, path traversal) and the evidence
side (expiry, migration, purge that keeps the chain valid).
"""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import archive
import evidence


class StoreCase(unittest.TestCase):
    """A throw-away evidence database and archive directory per test, with the env restored afterwards."""

    ENV_KEYS = ("FLOOR_ARCHIVE_DIR", "FLOOR_RETENTION_YEARS", "FLOOR_ARCHIVE")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_db = evidence.DB
        evidence.DB = self.root / "db" / "evidence.sqlite3"
        self._old_env = {key: os.environ.get(key) for key in self.ENV_KEYS}
        os.environ["FLOOR_ARCHIVE_DIR"] = str(self.root / "blobs")
        for key in self.ENV_KEYS[1:]:
            os.environ.pop(key, None)

    def tearDown(self):
        evidence.DB = self._old_db
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    @property
    def base(self) -> Path:
        return Path(os.environ["FLOOR_ARCHIVE_DIR"])

    def blob_files(self) -> list[Path]:
        return [p for p in self.base.rglob("*") if p.is_file()]

    def add(self, data=b"doc", payload=None, verdict="verified", **kwargs):
        return evidence.add("invoice", data, payload if payload is not None else {"n": 1}, verdict, **kwargs)


# --------------------------------------------------------------------------------------------- archive


class ArchiveStore(StoreCase):
    def test_same_bytes_twice_is_one_blob(self):
        sha1 = archive.put(b"same invoice")
        sha2 = archive.put(b"same invoice")
        self.assertEqual(sha1, sha2)
        self.assertEqual(len(self.blob_files()), 1)

    def test_different_bytes_are_two_blobs(self):
        self.assertNotEqual(archive.put(b"one"), archive.put(b"two"))
        self.assertEqual(len(self.blob_files()), 2)

    def test_file_is_0600_and_shard_dir_is_0700(self):
        sha = archive.put(b"secret invoice")
        path = self.base / sha[:2] / sha
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)

    def test_get_returns_bytes_and_unknown_is_none(self):
        sha = archive.put(b"bytes")
        self.assertEqual(archive.get(sha), b"bytes")
        self.assertIsNone(archive.get("0" * 64))
        self.assertTrue(archive.exists(sha))
        self.assertFalse(archive.exists("0" * 64))

    def test_purge_removes_the_file_and_is_idempotent(self):
        sha = archive.put(b"to destroy")
        self.assertTrue(archive.purge(sha))
        self.assertIsNone(archive.get(sha))
        self.assertFalse(archive.exists(sha))
        self.assertFalse(archive.purge(sha))

    def test_path_traversal_is_refused(self):
        self.assertIsNone(archive.get("../../etc/passwd"))
        self.assertFalse(archive.exists("../../etc/passwd"))
        self.assertFalse(archive.purge("../../etc/passwd"))

    def test_env_changes_the_directory(self):
        original = self.base
        first = archive.put(b"a")
        other = self.root / "elsewhere"
        os.environ["FLOOR_ARCHIVE_DIR"] = str(other)
        second = archive.put(b"b")
        self.assertNotEqual(first, second)
        self.assertTrue((other / second[:2] / second).is_file())
        self.assertFalse((original / second[:2] / second).exists())
        self.assertTrue((original / first[:2] / first).is_file())


# -------------------------------------------------------------------------------------------- evidence


class EvidenceArchive(StoreCase):
    def test_add_archives_the_original_bytes(self):
        out = self.add(data=b"original-pdf-bytes")
        sha = evidence.sha256_bytes(b"original-pdf-bytes")
        self.assertTrue(out["archived"])
        self.assertTrue(archive.exists(sha))
        self.assertEqual(archive.get(sha), b"original-pdf-bytes")

    def test_same_file_twice_is_one_blob_two_rows(self):
        sha = evidence.sha256_bytes(b"duplicate")
        a = self.add(data=b"duplicate")
        b = self.add(data=b"duplicate")
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(len(self.blob_files()), 1)
        self.assertTrue(archive.exists(sha))

    def test_default_retention_is_ten_years(self):
        out = self.add()
        expires = datetime.fromisoformat(out["expires_at"])
        self.assertEqual(expires.year, datetime.now(timezone.utc).year + 10)
        row = evidence.get(out["id"], out["token"])
        self.assertEqual(row["expires_at"], out["expires_at"])

    def test_env_retention_years(self):
        os.environ["FLOOR_RETENTION_YEARS"] = "3"
        out = self.add()
        self.assertEqual(datetime.fromisoformat(out["expires_at"]).year,
                         datetime.now(timezone.utc).year + 3)

    def test_explicit_retain_years_wins(self):
        out = self.add(retain_years=5)
        self.assertEqual(datetime.fromisoformat(out["expires_at"]).year,
                         datetime.now(timezone.utc).year + 5)

    def test_retain_years_zero_means_no_expiry(self):
        out = self.add(retain_years=0)
        self.assertIsNone(out["expires_at"])
        self.assertEqual(evidence.list_expired(datetime(2100, 1, 1, tzinfo=timezone.utc)), [])
        self.assertEqual(evidence.purge_expired(datetime(2100, 1, 1, tzinfo=timezone.utc)), 0)
        self.assertEqual(len(self.blob_files()), 1)

    def test_archive_can_be_disabled(self):
        os.environ["FLOOR_ARCHIVE"] = "0"
        out = self.add(data=b"not archived")
        self.assertFalse(out["archived"])
        self.assertEqual(self.blob_files(), [])

    def test_old_database_gains_the_columns_and_still_verifies(self):
        db = evidence.DB
        db.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"n": 7}, sort_keys=True, separators=(",", ":"))
        digest = evidence.sha256_bytes(b"legacy")
        token = "legacytoken123"
        chain = evidence.sha256_bytes(f"|invoice|{digest}||{payload}|verified|{token}".encode())
        with sqlite3.connect(db) as c:
            c.execute(
                "CREATE TABLE evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT DEFAULT CURRENT_TIMESTAMP,"
                " kind TEXT NOT NULL, sha256 TEXT NOT NULL, source TEXT, payload TEXT, verdict TEXT NOT NULL,"
                " token TEXT, prev_chain TEXT, chain TEXT)"
            )
            c.execute(
                "INSERT INTO evidence(kind, sha256, source, payload, verdict, token, prev_chain, chain)"
                " VALUES (?,?,?,?,?,?,?,?)",
                ("invoice", digest, "", payload, "verified", token, "", chain),
            )
        # Touching the store migrates it in place.
        with sqlite3.connect(db) as c:
            self.assertNotIn("expires_at", {r[1] for r in c.execute("PRAGMA table_info(evidence)")})
        out = self.add()
        self.assertIsNotNone(out["id"])
        with sqlite3.connect(db) as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(evidence)")}
        self.assertTrue({"expires_at", "purged_at", "chain_body"} <= cols)
        self.assertEqual(evidence.verify_chain(), (True, None))

    def test_dry_run_deletes_nothing(self):
        out = self.add(retain_years=1)
        sha = evidence.sha256_bytes(b"doc")
        later = datetime.now(timezone.utc) + timedelta(days=800)
        self.assertEqual(evidence.purge_expired(now=later, dry_run=True), 1)
        self.assertTrue(archive.exists(sha))
        row = evidence.get(out["id"], out["token"])
        self.assertIsNone(row["purged_at"])
        self.assertEqual(row["payload"], {"n": 1})

    def test_purge_removes_blob_keeps_row_and_chain(self):
        outs = [self.add(data=b"doc-%d" % n, retain_years=1, payload={"n": n}) for n in (1, 2, 3)]
        later = datetime.now(timezone.utc) + timedelta(days=800)
        self.assertEqual(evidence.purge_expired(now=later), 3)
        self.assertEqual(self.blob_files(), [])
        with sqlite3.connect(evidence.DB) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 3)
        self.assertEqual(evidence.verify_chain(), (True, None))
        row = evidence.get(outs[1]["id"], outs[1]["token"])
        self.assertEqual(row["payload"], {"purged": True})
        self.assertIsNotNone(row["purged_at"])
        self.assertFalse(row["archived"])
        by_token = evidence.get_by_token(outs[1]["token"])
        self.assertEqual(by_token["payload"], {"purged": True})
        # get() still resolves the row; only the bytes are gone.
        self.assertIsNone(archive.get(row["sha256"]))

    def test_purge_keeps_a_blob_another_live_row_still_needs(self):
        same = b"same bytes, two retention dates"
        short_lived = self.add(data=same, retain_years=1, payload={"which": "short"})
        forever = self.add(data=same, retain_years=0, payload={"which": "forever"})
        later = datetime.now(timezone.utc) + timedelta(days=800)
        self.assertEqual(evidence.purge_expired(now=later), 1)
        sha = evidence.sha256_bytes(same)
        self.assertTrue(archive.exists(sha))
        self.assertIsNotNone(evidence.get(short_lived["id"], short_lived["token"])["purged_at"])
        self.assertIsNone(evidence.get(forever["id"], forever["token"])["purged_at"])
        self.assertTrue(evidence.get(forever["id"], forever["token"])["archived"])

    def test_not_yet_due_rows_are_untouched(self):
        out = self.add()                                  # default 10 years
        self.assertEqual(evidence.purge_expired(now=datetime.now(timezone.utc)), 0)
        self.assertTrue(archive.exists(evidence.sha256_bytes(b"doc")))
        self.assertIsNone(evidence.get(out["id"], out["token"])["purged_at"])

    def test_purge_only_touches_the_due_row(self):
        due = self.add(data=b"old", retain_years=1)
        live = self.add(data=b"new", retain_years=10)
        later = datetime.now(timezone.utc) + timedelta(days=800)
        self.assertEqual(evidence.purge_expired(now=later), 1)
        self.assertTrue(archive.exists(evidence.sha256_bytes(b"new")))
        self.assertFalse(archive.exists(evidence.sha256_bytes(b"old")))
        self.assertIsNone(evidence.get(live["id"], live["token"])["purged_at"])
        self.assertIsNotNone(evidence.get(due["id"], due["token"])["purged_at"])
        self.assertEqual(evidence.verify_chain(), (True, None))


if __name__ == "__main__":
    unittest.main()

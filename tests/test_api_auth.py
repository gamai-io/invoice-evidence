"""The API is closed by default: auth, rate limit, token expiry and no-store headers.

These tests pin the security contract added in 0.8.3:

* with no key configured, /api/* fails closed with 503 (never an open API);
* with a key, a missing or wrong key is 401 and both `X-API-Key` and `Authorization: Bearer` work;
* /health stays public;
* /api/* is rate limited per IP with 429 + Retry-After;
* /verify does not print the token, never caches the response and returns 410 once the token expires.

No test touches the network: the FastAPI test client is in-process and the evidence store is a
temporary SQLite file.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import app as app_module
import config
import evidence

TOKEN = "AbCdEfGhIjKlMnOp"
KEY_ENV = ("FLOOR_API_KEY", "GAMA_API_KEY", "FLOOR_TOKEN_DAYS", "FLOOR_RATE_LIMIT")


class ApiTestBase(unittest.TestCase):
    """Temporary evidence DB, a clean environment and a reset rate limiter for every test."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = evidence.DB
        evidence.DB = Path(self.tmp.name) / "evidence.sqlite3"
        self._env = {name: os.environ.get(name) for name in KEY_ENV}
        for name in KEY_ENV:
            os.environ.pop(name, None)
        config.reset_rate_limits()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        config.reset_rate_limits()
        evidence.DB = self.old_db
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.tmp.cleanup()

    def _png_upload(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        return {"file": ("x.png", png, "image/png")}


class AuthRequired(ApiTestBase):
    def test_health_stays_public_without_a_key(self) -> None:
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

    def test_api_without_a_configured_key_is_503_not_open(self) -> None:
        for path, kwargs in (
            ("/api/invoice", {"files": self._png_upload()}),
            ("/api/inspect", {"files": self._png_upload()}),
            ("/api/evidence/1", {}),
        ):
            with self.subTest(path=path):
                r = self.client.post(path, **kwargs) if kwargs else self.client.get(path)
                self.assertEqual(r.status_code, 503)
                self.assertIn("FLOOR_API_KEY", r.json()["detail"])

    def test_wrong_key_is_401(self) -> None:
        os.environ["FLOOR_API_KEY"] = "right-key"
        r = self.client.get("/api/evidence/1", headers={"X-API-Key": "wrong-key"})
        self.assertEqual(r.status_code, 401)
        self.assertIn("Bearer", r.headers.get("www-authenticate", ""))
        r = self.client.post("/api/invoice", headers={"X-API-Key": "wrong-key"},
                             files=self._png_upload())
        self.assertEqual(r.status_code, 401)

    def test_missing_key_when_one_is_configured_is_401(self) -> None:
        os.environ["FLOOR_API_KEY"] = "right-key"
        self.assertEqual(self.client.get("/api/evidence/1").status_code, 401)

    def test_correct_x_api_key_passes_auth(self) -> None:
        os.environ["FLOOR_API_KEY"] = "right-key"
        r = self.client.get("/api/evidence/999?k=nope", headers={"X-API-Key": "right-key"})
        # 404 is evidence's answer, which means the request got past auth (401/503 would not).
        self.assertEqual(r.status_code, 404)

    def test_bearer_token_passes_auth(self) -> None:
        os.environ["FLOOR_API_KEY"] = "right-key"
        r = self.client.get("/api/evidence/999", headers={"Authorization": "Bearer right-key"})
        self.assertEqual(r.status_code, 404)

    def test_gama_api_key_is_accepted_as_an_alternative(self) -> None:
        os.environ["GAMA_API_KEY"] = "lab-key"
        r = self.client.get("/api/evidence/999", headers={"X-API-Key": "lab-key"})
        self.assertEqual(r.status_code, 404)

    def test_blank_key_counts_as_not_configured(self) -> None:
        os.environ["FLOOR_API_KEY"] = "   "
        self.assertEqual(self.client.get("/api/evidence/1").status_code, 503)


class RateLimit(ApiTestBase):
    def test_api_is_limited_per_ip_with_retry_after(self) -> None:
        os.environ["FLOOR_API_KEY"] = "right-key"
        os.environ["FLOOR_RATE_LIMIT"] = "2"
        config.reset_rate_limits()
        headers = {"X-API-Key": "right-key"}
        self.assertEqual(self.client.get("/api/evidence/1", headers=headers).status_code, 404)
        self.assertEqual(self.client.get("/api/evidence/2", headers=headers).status_code, 404)
        r = self.client.get("/api/evidence/3", headers=headers)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["error"], "rate_limited")
        self.assertGreater(int(r.headers["retry-after"]), 0)

    def test_health_is_not_rate_limited(self) -> None:
        os.environ["FLOOR_RATE_LIMIT"] = "1"
        config.reset_rate_limits()
        for _ in range(5):
            self.assertEqual(self.client.get("/health").status_code, 200)

    def test_zero_disables_the_limiter(self) -> None:
        os.environ["FLOOR_API_KEY"] = "right-key"
        os.environ["FLOOR_RATE_LIMIT"] = "0"
        config.reset_rate_limits()
        headers = {"X-API-Key": "right-key"}
        for _ in range(40):
            self.assertEqual(self.client.get("/api/evidence/1", headers=headers).status_code, 404)


class VerifyHardening(ApiTestBase):
    def _add(self) -> dict:
        return evidence.add("invoice", b"scan-bytes", {"extracted": {
            "supplier": "MOCK DOO", "invoice_no": "M-1", "date": "2026-10-20",
            "currency": "BAM", "net_total": 50.0, "vat": 8.5, "total": 58.5,
        }}, "verified", source="mock")

    def test_full_token_is_not_printed_and_footer_is_masked(self) -> None:
        rec = self._add()
        r = self.client.get("/verify", params={"id": rec["token"]})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(rec["token"], r.text)
        self.assertIn("…" + rec["token"][-4:], r.text)
        self.assertIn("MOCK DOO", r.text)  # the record itself is still shown

    def test_json_does_not_return_the_token(self) -> None:
        rec = self._add()
        r = self.client.get(f"/verify/{rec['token']}.json")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(rec["token"], r.text)
        self.assertNotIn("token", r.json())
        self.assertIn("expires_at", r.json())

    def test_verify_sends_no_store_and_nosniff(self) -> None:
        rec = self._add()
        for url in ("/verify", f"/verify/{rec['token']}.json"):
            with self.subTest(url=url):
                r = self.client.get(url, params={"id": rec["token"]} if url == "/verify" else None)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers["cache-control"], "no-store")
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
                self.assertEqual(r.headers["referrer-policy"], "no-referrer")

    def test_expired_token_is_410_html_and_hides_the_record(self) -> None:
        expired = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        row = {"id": 7, "created": "2025-01-01 00:00:00", "expires_at": expired,
               "payload": {"extracted": {"supplier": "LEAK DOO"}}, "verdict": "verified",
               "sha256": "a" * 64, "kind": "invoice", "source": ""}
        with mock.patch.object(app_module.evidence, "get_by_token", return_value=row):
            r = self.client.get("/verify", params={"id": TOKEN})
        self.assertEqual(r.status_code, 410)
        self.assertIn("istekao", r.text)
        self.assertNotIn("LEAK DOO", r.text)
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_expired_token_json_is_410_with_explanation(self) -> None:
        expired = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        row = {"id": 7, "created": "2025-01-01 00:00:00", "expires_at": expired,
               "payload": {}, "verdict": "verified", "sha256": "a" * 64,
               "kind": "invoice", "source": ""}
        with mock.patch.object(app_module.evidence, "get_by_token", return_value=row):
            r = self.client.get(f"/verify/{TOKEN}.json")
        self.assertEqual(r.status_code, 410)
        body = r.json()
        self.assertEqual(body["status"], "expired")
        self.assertIn("expired", body["detail"])
        self.assertEqual(body["expires_at"], expired)

    def test_future_expiry_still_serves_the_record(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat().replace("+00:00", "Z")
        row = {"id": 8, "created": "2026-01-01 00:00:00", "expires_at": future,
               "payload": {"extracted": {"supplier": "BUDUCNOST DOO", "net_total": 1.0}},
               "verdict": "verified", "sha256": "b" * 64, "kind": "invoice", "source": ""}
        with mock.patch.object(app_module.evidence, "get_by_token", return_value=row):
            r = self.client.get(f"/verify/{TOKEN}.json")
            page = self.client.get("/verify", params={"id": TOKEN})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["expires_at"], future)
        self.assertEqual(page.status_code, 200)
        self.assertIn("BUDUCNOST DOO", page.text)

    def test_unreadable_expiry_fails_closed(self) -> None:
        row = {"id": 9, "created": "2026-01-01 00:00:00", "expires_at": "not-a-date",
               "payload": {}, "verdict": "verified", "sha256": "c" * 64,
               "kind": "invoice", "source": ""}
        with mock.patch.object(app_module.evidence, "get_by_token", return_value=row):
            r = self.client.get(f"/verify/{TOKEN}.json")
        self.assertEqual(r.status_code, 410)

    def test_token_lifetime_default_and_override(self) -> None:
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        default = config.parse_expiry(config.token_expiry_at(now))
        self.assertEqual(default, now + timedelta(days=config.DEFAULT_TOKEN_DAYS))
        os.environ["FLOOR_TOKEN_DAYS"] = "30"
        short = config.parse_expiry(config.token_expiry_at(now))
        self.assertEqual(short, now + timedelta(days=30))

    def test_bad_token_days_falls_back_to_default(self) -> None:
        os.environ["FLOOR_TOKEN_DAYS"] = "not-a-number"
        self.assertEqual(config.token_days(), config.DEFAULT_TOKEN_DAYS)
        os.environ["FLOOR_TOKEN_DAYS"] = "-5"
        self.assertEqual(config.token_days(), config.DEFAULT_TOKEN_DAYS)


class TokenCreation(ApiTestBase):
    def test_new_record_token_expires_in_365_days_not_in_ten_years(self) -> None:
        # The record's retention date (`expires_at`) is ~10 years; the token marker is ~365 days.
        with mock.patch.dict(os.environ, {"FLOOR_ARCHIVE": "0"}):
            rec = config.add_evidence("invoice", b"bytes", {"extracted": {"supplier": "X"}},
                                      "verified")
        row = evidence.get_by_token(rec["token"])
        marker = row["payload"][config.TOKEN_EXPIRY_FIELD]
        remaining = config.parse_expiry(marker) - datetime.now(timezone.utc)
        self.assertIn(remaining.days, (364, 365))
        self.assertLess(remaining.days, 366)

    def test_configured_token_days_is_used_at_creation(self) -> None:
        os.environ["FLOOR_TOKEN_DAYS"] = "7"
        with mock.patch.dict(os.environ, {"FLOOR_ARCHIVE": "0"}):
            rec = config.add_evidence("invoice", b"bytes", {"extracted": {}}, "verified")
        marker = evidence.get_by_token(rec["token"])["payload"][config.TOKEN_EXPIRY_FIELD]
        remaining = config.parse_expiry(marker) - datetime.now(timezone.utc)
        self.assertIn(remaining.days, (6, 7))


class DatabasePermissions(ApiTestBase):
    def test_world_readable_database_is_reported(self) -> None:
        db = evidence.DB
        db.write_bytes(b"")
        os.chmod(db, 0o644)
        warning = config.db_permissions_warning(db)
        self.assertIsNotNone(warning)
        self.assertIn("chmod 600", warning)

    def test_private_database_is_quiet(self) -> None:
        db = evidence.DB
        db.write_bytes(b"")
        os.chmod(db, 0o600)
        self.assertIsNone(config.db_permissions_warning(db))

    def test_missing_database_is_quiet(self) -> None:
        self.assertIsNone(config.db_permissions_warning(evidence.DB))

    def test_startup_logs_the_warning(self) -> None:
        db = evidence.DB
        db.write_bytes(b"")
        os.chmod(db, 0o644)
        with self.assertLogs("floor-copilot", level="WARNING") as captured, \
                TestClient(app_module.app):
            pass
        self.assertTrue(any("chmod 600" in line for line in captured.output))


if __name__ == "__main__":
    unittest.main()

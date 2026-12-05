"""The QR promise: every stored document can be checked at /verify?id=<token>.

These tests pin the public contract of the verification page and its JSON twin: what a scanner
sees for a good record, for a refused one, for an unknown token and for a malformed one. The
security tests are the point of the page - the supplier name and the problem list come from OCR
and from a model, so they are untrusted text rendered into HTML.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import app as app_module
import evidence

VALID_EXTRACTED = {
    "supplier": "MOCK DOBAVLJAC DOO",
    "invoice_no": "MOCK-001",
    "date": "2026-10-20",
    "currency": "BAM",
    "net_total": 50.00,
    "vat": 8.50,
    "total": 58.50,
}


def _payload(extracted: dict | None = None, problems: list | None = None,
             rule_problems: list | None = None, computed: dict | None = None) -> dict:
    return {
        "extracted": dict(VALID_EXTRACTED if extracted is None else extracted),
        "problems": list(problems or []),
        "rule_problems": list(rule_problems or []),
        "computed": dict(computed or {}),
    }


class VerifyPageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = evidence.DB
        evidence.DB = Path(self.tmp.name) / "evidence.sqlite3"
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        evidence.DB = self.old_db
        self.tmp.cleanup()

    def _add(self, verdict: str = "verified", image: bytes = b"img-bytes",
             payload: dict | None = None, source: str = "mock") -> dict:
        return evidence.add("invoice", image, payload or _payload(), verdict, source=source)

    # -- verified -----------------------------------------------------------------------------

    def test_verified_page_shows_big_status_and_record_fields(self) -> None:
        ev = self._add()
        r = self.client.get("/verify", params={"id": ev["token"]})
        self.assertEqual(r.status_code, 200)
        self.assertIn("VERIFIED", r.text)
        self.assertNotIn("UNVERIFIED", r.text)
        self.assertIn("MOCK DOBAVLJAC DOO", r.text)
        self.assertIn("MOCK-001", r.text)
        self.assertIn("2026-10-20", r.text)
        self.assertIn("58.50", r.text)
        self.assertIn("Ova stranica provjerava zapis, ne originalni papir.", r.text)

    def test_verified_json_has_the_documented_schema(self) -> None:
        ev = self._add(image=b"img-bytes")
        r = self.client.get(f"/verify/{ev['token']}.json")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        for field in ("status", "verdict", "sha256", "totals", "problems", "created"):
            self.assertIn(field, body)
        self.assertEqual(body["status"], "verified")
        self.assertEqual(body["verdict"], "verified")
        self.assertEqual(body["problems"], [])
        self.assertEqual(body["supplier"], "MOCK DOBAVLJAC DOO")
        self.assertIsInstance(body["created"], str)
        for field in ("net", "vat", "total"):
            self.assertAlmostEqual(body["totals"][field], VALID_EXTRACTED[f"{field}_total"]
                                   if field == "net" else VALID_EXTRACTED[field])

    def test_sha256_is_the_stored_hash_of_the_uploaded_file(self) -> None:
        ev = self._add(image=b"the exact scanned bytes")
        body = self.client.get(f"/verify/{ev['token']}.json").json()
        expected = evidence.sha256_bytes(b"the exact scanned bytes")
        self.assertEqual(body["sha256"], expected)
        self.assertRegex(body["sha256"], r"^[0-9a-f]{64}$")
        page = self.client.get("/verify", params={"id": ev["token"]})
        self.assertIn(expected, page.text)

    # -- unverified ---------------------------------------------------------------------------

    def test_unverified_page_lists_the_arithmetic_problems(self) -> None:
        ev = self._add(verdict="unverified",
                       payload=_payload(problems=["vat 8.00 != 17% of 50.00"]))
        r = self.client.get("/verify", params={"id": ev["token"]})
        self.assertEqual(r.status_code, 200)  # the record exists; its verdict is bad
        self.assertIn('<p class="big">UNVERIFIED</p>', r.text)
        self.assertNotIn('<p class="big">VERIFIED</p>', r.text)
        self.assertIn("vat 8.00 != 17% of 50.00", r.text)
        self.assertIn("Problemi (1)", r.text)

    def test_unverified_json_carries_rule_problems_with_their_codes(self) -> None:
        ev = self._add(verdict="unverified", payload=_payload(
            problems=["total 58.50 != 58.00"],
            rule_problems=[{"code": "E_TOTAL_OVER_LIMIT", "detail": "1200.00 > 1000.00"}]))
        body = self.client.get(f"/verify/{ev['token']}.json").json()
        self.assertEqual(body["status"], "unverified")
        self.assertEqual(body["problems"], ["total 58.50 != 58.00",
                                            "E_TOTAL_OVER_LIMIT: 1200.00 > 1000.00"])

    def test_computed_totals_are_labelled_on_the_page(self) -> None:
        ev = self._add(payload=_payload(computed={"net": "50.00", "vat": "8.50"}))
        page = self.client.get("/verify", params={"id": ev["token"]})
        self.assertIn("izračunate", page.text)
        self.assertTrue(self.client.get(f"/verify/{ev['token']}.json").json()["totals"]["computed"])

    # -- unknown / malformed ------------------------------------------------------------------

    def test_unknown_token_html_is_404_with_not_found(self) -> None:
        r = self.client.get("/verify", params={"id": "A" * 16})
        self.assertEqual(r.status_code, 404)
        self.assertIn("NOT FOUND", r.text)
        self.assertIn("ne originalni papir", r.text)

    def test_unknown_token_json_is_404_with_exact_body(self) -> None:
        r = self.client.get("/verify/doesNotExist_12345.json")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json(), {"status": "not_found"})

    def test_missing_token_is_400_not_500(self) -> None:
        r = self.client.get("/verify")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Nedostaje token", r.text)
        r = self.client.get("/verify", params={"id": "  "})
        self.assertEqual(r.status_code, 400)

    def test_invalid_tokens_are_400(self) -> None:
        bad = ["short", "x" * 65, "has space in it here", "dots.not.allowed.here",
               "../..%2Fetc%2Fpasswd", "abc!defghijklmnop"]
        for token in bad:
            with self.subTest(token=token):
                r = self.client.get("/verify", params={"id": token})
                self.assertEqual(r.status_code, 400, (token, r.status_code))
                self.assertIn("Token nije ispravnog oblika", r.text)

    def test_invalid_token_json_is_400_and_says_why(self) -> None:
        r = self.client.get("/verify/short.json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["status"], "invalid_token")

    def test_token_length_boundaries_are_honoured(self) -> None:
        self.assertEqual(self.client.get("/verify/abcdefghijklmnop.json").status_code, 404)
        self.assertEqual(self.client.get("/verify/" + "a" * 64 + ".json").status_code, 404)
        self.assertEqual(self.client.get("/verify/" + "a" * 15 + ".json").status_code, 400)

    def test_path_traversal_never_reads_a_file(self) -> None:
        for path in ("/verify/..%2F..%2Fetc%2Fpasswd.json", "/verify/../../etc/passwd.json"):
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertNotEqual(r.status_code, 200)
                self.assertNotIn("root:", r.text)

    # -- untrusted text -----------------------------------------------------------------------

    def test_xss_in_the_supplier_name_is_escaped_in_html(self) -> None:
        ev = self._add(payload=_payload(
            extracted=dict(VALID_EXTRACTED, supplier="<script>alert('xss')</script> DOO")))
        r = self.client.get("/verify", params={"id": ev["token"]})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<script", r.text.lower())
        self.assertIn("&lt;script&gt;", r.text)
        # JSON keeps the raw value: it is a data document with an application/json content type.
        self.assertEqual(self.client.get(f"/verify/{ev['token']}.json").json()["supplier"],
                         "<script>alert('xss')</script> DOO")

    def test_xss_in_a_problem_is_escaped_in_html(self) -> None:
        ev = self._add(verdict="unverified",
                       payload=_payload(problems=["<img src=x onerror=alert(1)>"]))
        r = self.client.get("/verify", params={"id": ev["token"]})
        self.assertNotIn("<img src=x", r.text)
        self.assertIn("&lt;img", r.text)

    def test_page_needs_no_javascript(self) -> None:
        """A phone camera browser may open this cold; the page must be pure server-rendered HTML."""
        ev = self._add()
        r = self.client.get("/verify", params={"id": ev["token"]})
        self.assertNotIn("<script", r.text.lower())
        self.assertIn("text/html", r.headers["content-type"])


if __name__ == "__main__":
    unittest.main()


class RecordDetails(unittest.TestCase):
    """The page names the document type and shows the IBAN the gate checked."""

    def test_json_carries_doc_type_and_iban(self):
        import os, tempfile, json
        os.environ["EVIDENCE_DB"] = tempfile.mktemp(suffix=".sqlite3")
        import importlib, evidence
        importlib.reload(evidence)
        from fastapi.testclient import TestClient
        import app
        rec = evidence.add("invoice", b"x", {"extracted": {"supplier": "X", "doc_type": "delivery_note",
                                                          "iban": "BA393383004890301385", "iban_ok": True}},
                           "unverified")
        payload = TestClient(app.app).get("/verify/%s.json" % rec["token"]).json()
        self.assertEqual(payload["doc_type"], "delivery_note")
        self.assertEqual(payload["iban"], "BA393383004890301385")
        self.assertTrue(payload["iban_ok"])


class UnverifiedZeros(unittest.TestCase):
    """0.00 next to UNVERIFIED reads as a real amount; it is not."""

    def test_zero_totals_are_not_printed_as_numbers(self):
        import os, tempfile
        os.environ["EVIDENCE_DB"] = tempfile.mktemp(suffix=".sqlite3")
        import importlib, evidence
        importlib.reload(evidence)
        from fastapi.testclient import TestClient
        import app
        rec = evidence.add("invoice", b"x", {"extracted": {"supplier": "X", "net_total": 0.0,
                                                          "vat": 0.0, "total": 0.0}}, "unverified")
        page = TestClient(app.app).get("/verify", params={"id": rec["token"]}).text
        self.assertIn("nije pročitano", page)
        self.assertNotIn("0.00", page)

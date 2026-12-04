"""RFC 3161 timestamps: request bytes, reply parsing, CMS verification, fail closed.

The synthetic replies are built here with a second, independent little DER writer (not the
one in `timestamp.py`), so a parser bug cannot be hidden by reusing the encoder that made
the input. Signature tests use the real FreeTSA reply captured 2026-12-04 plus FreeTSA's
public root certificate (tests/fixtures/freetsa_cacert.crt); the original query is rebuilt
from the reply's messageImprint and nonce, which is exactly what it carried. Nothing in
this file talks to a TSA; the "offline" case uses a closed port.
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import stamp

import timestamp

FIXTURES = ROOT / "tests" / "fixtures"
FREETSA_REPLY = FIXTURES / "freetsa_2026-12-04.tsr"
FREETSA_CA = FIXTURES / "freetsa_cacert.crt"
OPENSSL = shutil.which("openssl")
NO_OPENSSL = "openssl not installed - cannot verify the CMS signature"

SHA256_OID_DER = bytes.fromhex("0609608648016503040201")
SIGNED_DATA_OID = "1.2.840.113549.1.7.2"
TST_INFO_OID = "1.2.840.113549.1.9.16.1.4"


# --- independent DER writer for fixtures ---------------------------------------------


def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _len(len(content)) + content


def seq(*parts: bytes) -> bytes:
    return tlv(0x30, b"".join(parts))


def aset(*parts: bytes) -> bytes:
    return tlv(0x31, b"".join(parts))


def integer(n: int) -> bytes:
    raw = n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return tlv(0x02, raw)


def oid(dotted: str) -> bytes:
    arcs = [int(p) for p in dotted.split(".")]
    body = bytearray([40 * arcs[0] + arcs[1]])
    for arc in arcs[2:]:
        chunk = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunk.append(0x80 | (arc & 0x7F))
            arc >>= 7
        body.extend(reversed(chunk))
    return tlv(0x06, bytes(body))


def octet(data: bytes) -> bytes:
    return tlv(0x04, data)


def gtime(text: str) -> bytes:
    return tlv(0x18, text.encode("ascii"))


def imprint(digest: bytes) -> bytes:
    return seq(seq(oid(timestamp.OID_SHA256), tlv(0x05, b"")), octet(digest))


def make_tst_info(digest: bytes, serial: int, gen_time: str, nonce: int | None = None) -> bytes:
    parts = [integer(1), oid("1.2.3.4.1"), imprint(digest), integer(serial), gtime(gen_time)]
    if nonce is not None:
        parts.append(integer(nonce))
    return seq(*parts)


def make_reply(digest: bytes, serial: int = 42, gen_time: str = "20261204193000Z",
               status: int = 0, with_certificates: bool = False,
               nonce: int | None = None) -> bytes:
    status_info = seq(integer(status), tlv(0x0C, b"status"))
    if status != 0:
        return seq(status_info)
    tst = make_tst_info(digest, serial, gen_time, nonce=nonce)
    encap = seq(oid(TST_INFO_OID), tlv(0xA0, octet(tst)))
    signed_parts = [integer(3), aset(), encap]
    if with_certificates:
        signed_parts.append(tlv(0xA0, b""))  # [0] IMPLICIT certificates, presence only
    signed_parts.append(aset())
    signed_data = seq(*signed_parts)
    content_info = seq(oid(SIGNED_DATA_OID), tlv(0xA0, signed_data))
    return seq(status_info, content_info)


class RequestEncoding(unittest.TestCase):
    def test_is_der_sequence_and_contains_sha256_oid(self):
        der, _nonce = timestamp.build_timestamp_request("ab" * 32)
        self.assertEqual(der[0], 0x30)
        self.assertIn(SHA256_OID_DER, der)
        parsed = timestamp.parse_der(der)
        self.assertEqual(parsed.children[0].integer(), 1)

    def test_has_certreq_true_and_matching_nonce(self):
        der, nonce = timestamp.build_timestamp_request("cd" * 32)
        self.assertIn(b"\x01\x01\xff", der)
        parsed = timestamp.parse_der(der)
        self.assertEqual(parsed.children[2].integer(), nonce)

    def test_rejects_non_sha256_digest(self):
        with self.assertRaises(ValueError):
            timestamp.build_timestamp_request("not-a-digest")


class ReplyParsing(unittest.TestCase):
    def test_synthetic_granted_reply(self):
        digest = bytes(range(32))
        reply = make_reply(digest, serial=987654321)
        parsed = timestamp.parse_reply(reply)
        self.assertTrue(parsed["ok"], parsed)
        self.assertEqual(parsed["gen_time"], "2026-12-04T19:30:00Z")
        self.assertEqual(parsed["serial"], "987654321")
        self.assertFalse(parsed["signature_checked"])

    def test_fractional_generalized_time(self):
        parsed = timestamp.parse_reply(make_reply(bytes(32), gen_time="20261204193000.123Z"))
        self.assertTrue(parsed["ok"], parsed)
        self.assertEqual(parsed["gen_time"], "2026-12-04T19:30:00.123Z")

    def test_denied_reply_is_not_ok(self):
        parsed = timestamp.parse_reply(make_reply(bytes(32), status=2))
        self.assertFalse(parsed["ok"])
        self.assertIn("rejection", parsed["reason"])

    def test_certificate_presence_is_reported_not_verified(self):
        parsed = timestamp.parse_reply(make_reply(bytes(32), with_certificates=True))
        self.assertTrue(parsed["ok"], parsed)
        self.assertTrue(parsed["certificate_present"])
        self.assertFalse(parsed["signature_checked"])

    def test_nonce_is_exposed(self):
        parsed = timestamp.parse_reply(make_reply(bytes(32), nonce=123456789))
        self.assertEqual(parsed["nonce"], "123456789")


class RealReplyFixture(unittest.TestCase):
    """A real FreeTSA reply captured 2026-12-04, parsed offline; OpenSSL reports the same values."""

    def setUp(self):
        self.reply = (ROOT / "tests" / "fixtures" / "freetsa_2026-12-04.tsr").read_bytes()
        self.digest = "11cab95854166a704c27f4b59bc524b6f0243c5655adf2022c13508a626294c6"

    def test_real_granted_reply_parses(self):
        parsed = timestamp.parse_reply(self.reply)
        self.assertTrue(parsed["ok"], parsed)
        self.assertEqual(parsed["status"], "granted")
        self.assertEqual(parsed["serial"], "185479356")          # OpenSSL: 0x0B0E30BC
        self.assertEqual(parsed["gen_time"], "2026-12-04T18:35:10Z")
        self.assertEqual(parsed["imprint_hex"], self.digest)
        self.assertTrue(parsed["certificate_present"])
        self.assertFalse(parsed["signature_checked"])

    def test_real_reply_binds_to_the_right_digest(self):
        result = timestamp.verify_reply(self.digest, base64.b64encode(self.reply).decode())
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["message_imprint_match"])
        self.assertFalse(timestamp.verify_reply("00" * 32, base64.b64encode(self.reply).decode())["ok"])


class VerifyReply(unittest.TestCase):
    def test_matching_digest(self):
        digest = bytes(range(32))
        reply_b64 = base64.b64encode(make_reply(digest)).decode()
        result = timestamp.verify_reply(digest.hex(), reply_b64)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["message_imprint_match"])
        self.assertFalse(result["signature_checked"])

    def test_wrong_digest(self):
        reply_b64 = base64.b64encode(make_reply(bytes(range(32)))).decode()
        result = timestamp.verify_reply(("ff" * 32), reply_b64)
        self.assertFalse(result["ok"])
        self.assertFalse(result["message_imprint_match"])

    def test_invalid_base64(self):
        result = timestamp.verify_reply("ab" * 32, "!!!not-base64!!!")
        self.assertFalse(result["ok"])
        self.assertIn("base64", result["reason"])

    def test_empty_reply(self):
        self.assertFalse(timestamp.verify_reply("ab" * 32, "")["ok"])

    def test_garbage_der(self):
        result = timestamp.verify_reply("ab" * 32, base64.b64encode(b"hello").decode())
        self.assertFalse(result["ok"])
        self.assertIn("parse", result["reason"])


class Offline(unittest.TestCase):
    def setUp(self):
        self._env = {key: os.environ.get(key) for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}
        for key in self._env:
            os.environ.pop(key, None)
        os.environ["no_proxy"] = "127.0.0.1"
        os.environ["NO_PROXY"] = "127.0.0.1"

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_no_url_is_fail_closed(self):
        result = timestamp.request_tsa("ab" * 32, url=None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "tsa unreachable")

    def test_closed_port_fails_fast_without_traceback(self):
        started = time.monotonic()
        result = timestamp.request_tsa("ab" * 32, url="http://127.0.0.1:9/")
        elapsed = time.monotonic() - started
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "tsa unreachable")
        self.assertLess(elapsed, 2.0)


class StampTool(unittest.TestCase):
    def test_offline_cli_writes_honest_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / "doc.pdf"
            source.write_bytes(b"%PDF-1.4 test")
            out = pathlib.Path(tmp) / "stamp.json"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "stamp.py"), "--file", str(source),
                 "--tsa-url", "http://127.0.0.1:9/", "--out", str(out), "--timeout", "2"],
                capture_output=True, text=True, timeout=20, check=False,
                env={**os.environ, "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"},
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(out.read_text(encoding="utf-8"))
            for key in ("ok", "gen_time", "serial", "digest", "reply_b64", "reason"):
                self.assertIn(key, payload)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["digest"], timestamp.sha256_hex(b"%PDF-1.4 test"))
            self.assertEqual(payload["reply_b64"], "")

    def test_missing_file_exits_1(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "stamp.py"), "--file", "/nonexistent/x.pdf",
             "--out", "/tmp/never.json"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 1)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _real_request_der(digest_hex: str | None = None, nonce: int | None = None) -> bytes:
    """The query that produced the fixture: same digest and nonce, rebuilt from the token."""
    parsed = timestamp.parse_reply(FREETSA_REPLY.read_bytes())
    digest_hex = digest_hex or parsed["imprint_hex"]
    if nonce is None:
        nonce = int(parsed["nonce"])
    der, _ = timestamp.build_timestamp_request(digest_hex, nonce=nonce)
    return der


class SignatureVerification(unittest.TestCase):
    def test_request_tsa_keeps_the_raw_request(self):
        result = timestamp.request_tsa("ab" * 32, url="http://127.0.0.1:9/", timeout=2)
        self.assertFalse(result["ok"])
        self.assertTrue(result["request_b64"], "the query must be kept even when the POST fails")
        self.assertEqual(base64.b64decode(result["request_b64"])[0], 0x30)

    def test_empty_inputs_fail_closed_without_raising(self):
        cases = [
            ("", "", "empty timestamp reply"),
            (_b64(FREETSA_REPLY.read_bytes()), "", "empty timestamp request"),
            ("!!!not-base64!!!", _b64(_real_request_der()), "base64"),
        ]
        for reply_b64, request_b64, expected in cases:
            with self.subTest(expected=expected):
                result = timestamp.verify_signature(reply_b64, request_b64)
                self.assertEqual(set(result), {"ok", "verified", "reason"})
                self.assertFalse(result["ok"])
                self.assertFalse(result["verified"])
                self.assertIn(expected, result["reason"])

    def test_synthetic_pair_is_not_verified_but_does_not_crash(self):
        digest = bytes(range(32))
        reply = _b64(make_reply(digest, with_certificates=True))
        request = _b64(timestamp.build_timestamp_request(digest.hex())[0])
        result = timestamp.verify_signature(reply, request)
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["reason"])

    def test_missing_openssl_is_named_exactly(self):
        with mock.patch.object(timestamp.shutil, "which", return_value=None):
            result = timestamp.verify_signature(
                _b64(FREETSA_REPLY.read_bytes()), _b64(_real_request_der()))
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["reason"], "openssl not installed")

    @unittest.skipUnless(OPENSSL, NO_OPENSSL)
    def test_real_freetsa_reply_verifies_with_its_ca(self):
        result = timestamp.verify_signature(
            _b64(FREETSA_REPLY.read_bytes()), _b64(_real_request_der()),
            ca_file=str(FREETSA_CA))
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["verified"])
        self.assertEqual(result["reason"], "")

    @unittest.skipUnless(OPENSSL, NO_OPENSSL)
    def test_real_reply_fails_against_the_wrong_trust_store(self):
        result = timestamp.verify_signature(
            _b64(FREETSA_REPLY.read_bytes()), _b64(_real_request_der()))
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertIn("FAILED", result["reason"])

    @unittest.skipUnless(OPENSSL, NO_OPENSSL)
    def test_nonexistent_ca_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / "no-such-ca.pem"
            result = timestamp.verify_signature(
                _b64(FREETSA_REPLY.read_bytes()), _b64(_real_request_der()),
                ca_file=str(missing))
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["reason"])

    @unittest.skipUnless(OPENSSL, NO_OPENSSL)
    def test_request_for_a_different_digest_does_not_verify(self):
        result = timestamp.verify_signature(
            _b64(FREETSA_REPLY.read_bytes()),
            _b64(_real_request_der(digest_hex="00" * 32, nonce=int(
                timestamp.parse_reply(FREETSA_REPLY.read_bytes())["nonce"]))),
            ca_file=str(FREETSA_CA))
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["reason"])


class StampVerify(unittest.TestCase):
    def test_stamp_file_marks_a_real_signature_verified(self):
        reply_b64 = _b64(FREETSA_REPLY.read_bytes())
        request_b64 = _b64(_real_request_der())
        fake_tsa = {
            "ok": True, "reason": "", "digest": timestamp.parse_reply(
                FREETSA_REPLY.read_bytes())["imprint_hex"],
            "reply_b64": reply_b64, "request_b64": request_b64, "gen_time": "2026-12-04T18:35:10Z",
            "serial": "185479356", "status": "granted", "certificate_present": True,
            "signature_checked": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / "doc.txt"
            source.write_bytes(b"sentinel")
            with mock.patch.object(timestamp, "request_tsa", return_value=fake_tsa):
                payload = stamp.stamp_file(source, verify=True, ca_file=str(FREETSA_CA))
        self.assertTrue(payload["ok"], payload)
        self.assertTrue(payload["verified"], payload)
        self.assertTrue(payload["signature_checked"])
        self.assertEqual(payload["verify_reason"], "")
        self.assertEqual(payload["request_b64"], request_b64)

    def test_stamp_file_without_verify_says_it_did_not_check(self):
        fake_tsa = {"ok": True, "reason": "", "digest": "ab" * 32, "reply_b64": "AA==",
                    "request_b64": "AA==", "gen_time": "t", "serial": "1", "status": "granted",
                    "certificate_present": True, "signature_checked": False}
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / "doc.txt"
            source.write_bytes(b"sentinel")
            with mock.patch.object(timestamp, "request_tsa", return_value=fake_tsa):
                payload = stamp.stamp_file(source)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["verified"])
        self.assertFalse(payload["signature_checked"])
        self.assertIn("no --verify", payload["verify_reason"])


class StampVerifyExitCodes(unittest.TestCase):
    def _payload(self, ok: bool, verified: bool) -> dict:
        return {"ok": ok, "gen_time": "2026-12-04T18:35:10Z", "serial": "1",
                "digest": "ab" * 32, "reply_b64": "AA==", "request_b64": "AA==",
                "reason": "" if ok else "tsa unreachable", "status": "granted" if ok else None,
                "signature_checked": ok, "verified": verified,
                "verify_reason": "" if verified else "Verification: FAILED",
                "certificate_present": True, "tsa_url": "x", "file": "x"}

    def _main(self, payload: dict) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / "doc.txt"
            source.write_bytes(b"sentinel")
            out = pathlib.Path(tmp) / "stamp.json"
            with mock.patch.object(stamp, "stamp_file", return_value=payload):
                return stamp.main(["--file", str(source), "--verify", "--out", str(out)])

    def test_exit_0_when_stamped_and_verified(self):
        self.assertEqual(self._main(self._payload(True, True)), 0)

    def test_exit_2_when_stamped_but_not_verified(self):
        self.assertEqual(self._main(self._payload(True, False)), 2)

    def test_exit_1_when_no_stamp(self):
        self.assertEqual(self._main(self._payload(False, False)), 1)


if __name__ == "__main__":
    unittest.main()

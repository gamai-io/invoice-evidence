"""Optional RFC 3161 timestamps, fail closed, standard library only.

What this module does, exactly:

* builds a minimal `TimeStampReq` (version 1, SHA-256 messageImprint, certReq true,
  random nonce) as DER, by hand - the `time` module has no TSA and this repo adds no
  dependency;
* POSTs it as `application/timestamp-query` to a TSA;
* parses the `TimeStampResp` far enough to report the PKI status, `genTime` and
  `serialNumber`, and keeps the whole reply (base64) as evidence;
* keeps the exact request bytes too (`request_b64`), because a CMS signature can only be
  checked against the query it answers;
* says nothing it cannot prove: `request_tsa` does **not** check the TSA signature, so its
  results carry `signature_checked: False` and `certificate_present` tells the caller
  whether a certificate was even in the reply. `verify_signature()` does the cryptographic
  check separately, by running `openssl ts -verify` (openssl is a system tool, not a Python
  dependency).

If the reply cannot be parsed the result is `{"ok": False, "reason": ...}`. There is no
path that turns a missing/denied/garbled reply into `ok: True`, and no path that turns a
failed `openssl ts -verify` into `verified: True`.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# --- fixed identifiers (DER, not ASCII) ---------------------------------------------

OID_SHA256 = "2.16.840.1.101.3.4.2.1"
OID_SHA256_DER = bytes.fromhex("0609608648016503040201")  # 06 09 60 86 48 01 65 03 04 02 01
OID_SIGNED_DATA = "1.2.840.113549.1.7.2"
OID_TST_INFO = "1.2.840.113549.1.9.16.1.4"

MAX_REPLY_BYTES = 1 << 20  # a TimeStampResp is a few KB; anything near 1 MiB is not a TSA reply
_TSA_TIMEOUT = 20


class DERError(ValueError):
    """Raised for bytes that are not a DER value this module can trust."""


# --- tiny DER encoder ---------------------------------------------------------------


def der_len(length: int) -> bytes:
    """DER length: short form below 128, otherwise 0x80|n plus n big-endian bytes."""
    if length < 0:
        raise ValueError("negative length")
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def der_tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + der_len(len(content)) + content


def der_seq(*parts: bytes) -> bytes:
    return der_tlv(0x30, b"".join(parts))


def der_set(*parts: bytes) -> bytes:
    return der_tlv(0x31, b"".join(parts))


def der_int(value: int) -> bytes:
    """Minimal positive INTEGER. A leading 0x00 keeps it positive when the top bit is set."""
    if value < 0:
        raise ValueError("INTEGER must be non-negative here")
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return der_tlv(0x02, raw)


def der_oid(dotted: str) -> bytes:
    arcs = [int(part) for part in dotted.split(".")]
    if len(arcs) < 2 or arcs[0] > 2 or arcs[1] >= 40:
        raise ValueError("not an OID")
    body = bytearray([40 * arcs[0] + arcs[1]])
    for arc in arcs[2:]:
        if arc < 0:
            raise ValueError("not an OID")
        chunk = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunk.append(0x80 | (arc & 0x7F))
            arc >>= 7
        body.extend(reversed(chunk))
    return der_tlv(0x06, bytes(body))


def der_octet(data: bytes) -> bytes:
    return der_tlv(0x04, data)


def der_bool(value: bool) -> bytes:
    return der_tlv(0x01, b"\xff" if value else b"\x00")


def der_generalized_time(text: str) -> bytes:
    return der_tlv(0x18, text.encode("ascii"))


def _algorithm_identifier(oid: str) -> bytes:
    # RSA/SHA-256 style parameters are NULL; TSAs accept and return this shape.
    return der_seq(der_oid(oid), der_tlv(0x05, b""))


def build_timestamp_request(digest_hex: str, nonce: int | None = None,
                            cert_req: bool = True) -> tuple[bytes, int]:
    """Minimal TimeStampReq as DER. Returns (der, nonce) so a caller can check the nonce later.

    TimeStampReq ::= SEQUENCE {
      version INTEGER { v1(1) },
      messageImprint SEQUENCE { hashAlgorithm AlgorithmIdentifier, hashedMessage OCTET STRING },
      nonce INTEGER,
      certReq BOOLEAN DEFAULT FALSE }
    """
    digest = _digest_bytes(digest_hex)
    if nonce is None:
        nonce = secrets.randbits(64) or 1
    if nonce < 0:
        raise ValueError("nonce must be positive")
    imprint = der_seq(_algorithm_identifier(OID_SHA256), der_octet(digest))
    body = der_int(1) + imprint + der_int(nonce)
    if cert_req:
        body += der_bool(True)
    return der_seq(body), nonce


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest_bytes(digest_hex: str) -> bytes:
    text = (digest_hex or "").strip()
    if text.lower().startswith("sha256:"):
        text = text.split(":", 1)[1]
    if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
        raise ValueError("digest_hex must be 64 hex characters (SHA-256)")
    return bytes.fromhex(text)


# --- tiny DER parser ----------------------------------------------------------------


@dataclass
class Node:
    tag: int
    value: bytes
    children: list[Node] = field(default_factory=list)

    @property
    def constructed(self) -> bool:
        return bool(self.tag & 0x20)

    def octets(self) -> bytes:
        """OCTET STRING content, joining the children of a BER constructed encoding."""
        if self.tag == 0x04:
            return self.value
        if self.tag == 0x24:
            return b"".join(child.octets() if child.tag in (0x04, 0x24) else child.value
                            for child in self.children)
        raise DERError(f"expected OCTET STRING, got tag 0x{self.tag:02x}")

    def oid(self) -> str:
        if self.tag != 0x06 or not self.value:
            raise DERError("expected OBJECT IDENTIFIER")
        first = self.value[0]
        arcs = [first // 40, first % 40]
        number = 0
        for byte in self.value[1:]:
            number = (number << 7) | (byte & 0x7F)
            if not byte & 0x80:
                arcs.append(number)
                number = 0
        return ".".join(str(arc) for arc in arcs)

    def integer(self) -> int:
        if self.tag != 0x02 or not self.value:
            raise DERError("expected INTEGER")
        return int.from_bytes(self.value, "big", signed=True)


def _parse_node(data: bytes, pos: int, depth: int = 0) -> tuple[Node, int]:
    if depth > 48:
        raise DERError("nesting too deep")
    if pos >= len(data):
        raise DERError("truncated tag")
    tag = data[pos]
    pos += 1
    if tag & 0x1F == 0x1F:
        raise DERError("high-tag-number form not supported")
    if pos >= len(data):
        raise DERError("truncated length")
    first = data[pos]
    pos += 1
    if first == 0x80:
        raise DERError("indefinite length is BER, not DER")
    if first & 0x80:
        width = first & 0x7F
        if width == 0 or width > 4 or pos + width > len(data):
            raise DERError("bad long-form length")
        length = int.from_bytes(data[pos:pos + width], "big")
        pos += width
    else:
        length = first
    if pos + length > len(data):
        raise DERError("truncated value")
    node = Node(tag=tag, value=data[pos:pos + length])
    pos += length
    if node.constructed:
        child_pos = 0
        while child_pos < len(node.value):
            child, child_pos = _parse_node(node.value, child_pos, depth + 1)
            node.children.append(child)
    return node, pos


def parse_der(data: bytes) -> Node:
    node, end = _parse_node(data, 0)
    if end != len(data):
        raise DERError("trailing bytes after DER value")
    return node


# --- reply parsing ------------------------------------------------------------------

_STATUS = {
    0: "granted",
    1: "granted_with_mods",
    2: "rejection",
    3: "waiting",
    4: "revocation_warning",
    5: "revocation_notification",
}


def _find_tst_info(root: Node) -> tuple[Node, bool]:
    """ContentInfo -> SignedData -> encapContentInfo -> eContent -> TSTInfo."""
    try:
        if root.tag != 0x30 or len(root.children) < 2:
            raise DERError("TimeStampResp has no token")
        content_info = root.children[1]
        if content_info.tag != 0x30 or len(content_info.children) < 2:
            raise DERError("token is not ContentInfo")
        if content_info.children[0].oid() != OID_SIGNED_DATA:
            raise DERError("token is not CMS SignedData")
        signed_data = content_info.children[1]
        if signed_data.tag != 0xA0 or not signed_data.children:
            raise DERError("SignedData is not [0] EXPLICIT")
        signed_data = signed_data.children[0]
        if signed_data.tag != 0x30:
            raise DERError("SignedData is not a SEQUENCE")

        certificate_present = any(child.tag == 0xA0 for child in signed_data.children)
        encap = None
        for child in signed_data.children:
            if (child.tag == 0x30 and len(child.children) >= 2
                    and child.children[0].tag == 0x06):
                try:
                    oid = child.children[0].oid()
                except DERError:
                    continue
                if oid == OID_TST_INFO:
                    encap = child
                    break
        if encap is None:
            raise DERError("no id-ct-TSTInfo encapsulated content")

        explicit = encap.children[1]
        if explicit.tag != 0xA0 or not explicit.children:
            raise DERError("eContent is not [0] EXPLICIT")
        payload = explicit.children[0]
        if payload.tag not in (0x04, 0x24):
            raise DERError("eContent is not an OCTET STRING")
        tst_info = parse_der(payload.octets())
        if tst_info.tag != 0x30:
            raise DERError("TSTInfo is not a SEQUENCE")
        return tst_info, certificate_present
    except DERError:
        raise
    except (IndexError, ValueError) as exc:
        raise DERError(f"bad token structure: {exc}") from exc


_GEN_TIME = re.compile(r"^(\d{14})(?:\.(\d+))?(Z|[+-]\d{4})$")


def _generalized_time_iso(raw: bytes) -> str:
    text = raw.decode("ascii")
    match = _GEN_TIME.match(text)
    if not match:
        return text  # keep exactly what the TSA printed instead of inventing a time
    stamp, fraction, zone = match.groups()
    iso = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}"
    if fraction:
        iso += "." + fraction
    if zone == "Z":
        iso += "Z"
    else:
        iso += f"{zone[0:3]}:{zone[3:5]}"
    return iso


def _parse_tst_info(tst_info: Node) -> dict[str, Any]:
    children = tst_info.children
    # TSTInfo: version, policy, messageImprint, serialNumber, genTime, then optionals.
    if len(children) < 5:
        raise DERError("TSTInfo is too short")
    if children[0].tag != 0x02 or children[1].tag != 0x06:
        raise DERError("TSTInfo version/policy not where the spec puts them")
    imprint = children[2]
    if imprint.tag != 0x30 or len(imprint.children) < 2:
        raise DERError("messageImprint is not a SEQUENCE")
    algorithm = imprint.children[0]
    if algorithm.tag != 0x30 or not algorithm.children:
        raise DERError("hashAlgorithm is not a SEQUENCE")
    hash_oid = algorithm.children[0].oid()
    digest = imprint.children[1].octets()
    serial = children[3].integer()
    if children[4].tag != 0x18:
        raise DERError("genTime is not GeneralizedTime")
    gen_time_raw = children[4].value.decode("ascii", "replace")
    out: dict[str, Any] = {
        "hash_algorithm": hash_oid,
        "imprint_hex": digest.hex(),
        "serial": str(serial),
        "gen_time": _generalized_time_iso(children[4].value),
        "gen_time_raw": gen_time_raw,
        "nonce": None,
    }
    # Optional tail: accuracy SEQUENCE, ordering BOOLEAN, nonce INTEGER, tsa [0], extensions [1].
    for child in children[5:]:
        if child.tag == 0x02:
            out["nonce"] = str(child.integer())
            break
    return out


def parse_reply(body: bytes) -> dict[str, Any]:
    """Parse a TimeStampResp. Raises DERError; never returns a partial 'ok'."""
    root = parse_der(body)
    if root.tag != 0x30 or not root.children:
        raise DERError("TimeStampResp is not a SEQUENCE")
    status_info = root.children[0]
    if status_info.tag != 0x30 or not status_info.children:
        raise DERError("PKIStatusInfo is not a SEQUENCE")
    status_code = status_info.children[0].integer()
    status = _STATUS.get(status_code, f"status_{status_code}")
    out: dict[str, Any] = {"status_code": status_code, "status": status}
    if status_code not in (0, 1):
        out["ok"] = False
        out["reason"] = f"tsa {status} (PKIStatus {status_code})"
        return out
    try:
        tst_info, certificate_present = _find_tst_info(root)
        out.update(_parse_tst_info(tst_info))
    except DERError as exc:
        out["ok"] = False
        out["reason"] = f"cannot parse timestamp token: {exc}"
        return out
    out.update({"ok": True, "reason": "", "certificate_present": certificate_present,
                # Nothing in this module verifies the CMS signature or the TSA certificate.
                "signature_checked": False})
    return out


def verify_reply(digest_hex: str, reply_b64: str) -> dict[str, Any]:
    """Check the reply is granted and its messageImprint is the digest we asked about.

    This is a binding check, not a signature check: `signature_checked` is always False,
    because no TSA certificate is validated here.
    """
    result: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "signature_checked": False,
        "certificate_present": False,
        "message_imprint_match": False,
    }
    try:
        digest = _digest_bytes(digest_hex)
    except ValueError as exc:
        result["reason"] = str(exc)
        return result
    if not reply_b64 or not isinstance(reply_b64, str):
        result["reason"] = "empty timestamp reply"
        return result
    try:
        body = base64.b64decode(reply_b64, validate=True)
    except (ValueError, TypeError) as exc:
        result["reason"] = f"timestamp reply is not valid base64: {exc}"
        return result
    if not body:
        result["reason"] = "empty timestamp reply"
        return result
    try:
        parsed = parse_reply(body)
    except DERError as exc:
        result["reason"] = f"cannot parse timestamp reply: {exc}"
        return result
    result.update({key: parsed.get(key) for key in
                   ("status", "status_code", "gen_time", "gen_time_raw", "serial",
                    "certificate_present", "signature_checked")})
    if not parsed.get("ok"):
        result["reason"] = parsed.get("reason") or "tsa did not grant the request"
        return result
    if parsed.get("hash_algorithm") != OID_SHA256:
        result["reason"] = f"unexpected hash algorithm {parsed.get('hash_algorithm')}"
        return result
    match = parsed.get("imprint_hex") == digest.hex()
    result["message_imprint_match"] = match
    if not match:
        result["reason"] = "messageImprint does not match the requested digest"
        return result
    result["ok"] = True
    return result


# --- network ------------------------------------------------------------------------


def _post(url: str, body: bytes, timeout: float) -> tuple[int, str, bytes]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("tsa url must be http(s)")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/timestamp-query",
            "Accept": "application/timestamp-reply",
            "User-Agent": "gama-floor-copilot-timestamp/1",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get("Content-Type", "")
        reply = response.read(MAX_REPLY_BYTES + 1)
        if len(reply) > MAX_REPLY_BYTES:
            raise ValueError("tsa reply is larger than 1 MiB")
        return response.status, content_type, reply


def request_tsa(digest_hex: str, url: str | None = None, timeout: float = _TSA_TIMEOUT) -> dict[str, Any]:
    """Ask a TSA to timestamp `digest_hex`; return evidence or a fail-closed reason.

    With no URL, or when the network refuses/errors/times out, the answer is
    `{"ok": False, "reason": "tsa unreachable"}` - never a guess.
    """
    base: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "digest": (digest_hex or "").strip(),
        "reply_b64": "",
        "request_b64": "",
        "gen_time": None,
        "serial": None,
        "status": None,
        "signature_checked": False,
        "certificate_present": False,
    }
    try:
        digest = _digest_bytes(digest_hex)
    except ValueError as exc:
        base["reason"] = str(exc)
        return base
    base["digest"] = digest.hex()

    if not url:
        base["reason"] = "tsa unreachable"
        return base
    if not url.lower().startswith(("http://", "https://")):
        base["reason"] = "tsa url must be http(s)"
        return base

    try:
        request_der, nonce = build_timestamp_request(base["digest"])
    except (ValueError, TypeError) as exc:  # defensive; digest was already validated
        base["reason"] = f"cannot build timestamp request: {exc}"
        return base
    # Kept even if the POST fails: `openssl ts -verify` needs the query, not just its digest.
    base["request_b64"] = base64.b64encode(request_der).decode("ascii")

    try:
        status_code, content_type, reply = _post(url, request_der, timeout)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        base["reason"] = "tsa unreachable"
        return base
    except ValueError as exc:
        base["reason"] = str(exc)
        return base

    base["reply_b64"] = base64.b64encode(reply).decode("ascii")
    base["http_status"] = status_code
    base["content_type"] = content_type
    if status_code != 200:
        base["reason"] = f"tsa returned HTTP {status_code}"
        return base
    if not reply:
        base["reason"] = "empty timestamp reply"
        return base

    try:
        parsed = parse_reply(reply)
    except DERError as exc:
        base["reason"] = f"cannot parse timestamp reply: {exc}"
        return base

    base.update({key: parsed.get(key) for key in
                 ("status", "status_code", "gen_time", "gen_time_raw", "serial", "nonce",
                  "certificate_present", "signature_checked")})
    if not parsed.get("ok"):
        base["reason"] = parsed.get("reason") or "tsa did not grant the request"
        return base
    if parsed.get("hash_algorithm") != OID_SHA256:
        base["reason"] = f"unexpected hash algorithm {parsed.get('hash_algorithm')}"
        return base
    if parsed.get("imprint_hex") != digest.hex():
        base["reason"] = "messageImprint does not match the requested digest"
        return base
    # When the TSA echoes the nonce it must be the one we sent; a mismatch is not our reply.
    if parsed.get("nonce") is not None and parsed["nonce"] != str(nonce):
        base["reason"] = "tsa nonce does not match the request"
        return base
    base["ok"] = True
    return base


# --- signature verification (system openssl) ----------------------------------------


def _b64_bytes(value: str, what: str) -> tuple[bytes | None, str]:
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        return None, f"{what} is not valid base64: {exc}"
    if not raw:
        return None, f"empty {what}"
    return raw, ""


def verify_signature(reply_b64: str, request_b64: str, ca_file: str | None = None,
                     timeout: float = 20) -> dict[str, Any]:
    """Verify the CMS signature of a TimeStampResp against the query it answers.

    Runs `openssl ts -verify -in reply.tsr -queryfile req.tsq` with either `-CAfile
    <ca_file>` or the system trust store (`-CApath /etc/ssl/certs`). The result is
    `{"ok": bool, "verified": bool, "reason": str}`; `verified` is True only when openssl
    prints `Verification: OK`. Missing openssl, unreadable inputs, a bad CA, an expired
    certificate or a request/reply mismatch all end as `ok: False`, never as success.
    """
    result: dict[str, Any] = {"ok": False, "verified": False, "reason": ""}
    if not reply_b64 or not isinstance(reply_b64, str):
        result["reason"] = "empty timestamp reply"
        return result
    if not request_b64 or not isinstance(request_b64, str):
        result["reason"] = "empty timestamp request"
        return result
    reply, error = _b64_bytes(reply_b64, "timestamp reply")
    if reply is None:
        result["reason"] = error
        return result
    request, error = _b64_bytes(request_b64, "timestamp request")
    if request is None:
        result["reason"] = error
        return result

    openssl = shutil.which("openssl")
    if not openssl:
        result["reason"] = "openssl not installed"
        return result

    try:
        with tempfile.TemporaryDirectory(prefix="gama-ts-verify-") as tmp:
            reply_path = Path(tmp) / "reply.tsr"
            request_path = Path(tmp) / "req.tsq"
            reply_path.write_bytes(reply)
            request_path.write_bytes(request)
            command = [openssl, "ts", "-verify",
                       "-in", str(reply_path), "-queryfile", str(request_path)]
            if ca_file:
                command += ["-CAfile", str(ca_file)]
            else:
                command += ["-CApath", "/etc/ssl/certs"]
            completed = subprocess.run(command, capture_output=True, text=True,
                                       timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        result["reason"] = "openssl ts -verify timed out"
        return result
    except FileNotFoundError:
        result["reason"] = "openssl not installed"
        return result
    except OSError as exc:
        result["reason"] = f"cannot run openssl: {exc}"
        return result

    output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    # The literal token openssl prints on success; nothing else counts as verified.
    if "Verification: OK" in lines:
        result.update({"ok": True, "verified": True, "reason": ""})
        return result
    # openssl ends with the verdict line ("Verification: FAILED"); prefer it over the
    # preceding diagnostic, which is the last line of stderr rather than of the check.
    verdict = [line for line in lines if line.startswith("Verification:")]
    result["reason"] = verdict[-1] if verdict else (lines[-1] if lines else (
        f"openssl ts -verify failed (exit {completed.returncode})"))
    return result

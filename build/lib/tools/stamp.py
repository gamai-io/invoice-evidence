#!/usr/bin/env python3
"""Stamp one file with an RFC 3161 timestamp and write the evidence as JSON.

    python3 tools/stamp.py --file samples/invoice.pdf --out out/stamp.json
    python3 tools/stamp.py --file samples/invoice.pdf --tsa-url https://freetsa.org/tsr
    python3 tools/stamp.py --file samples/invoice.pdf --verify --ca-file freetsa.pem

Without `--verify` the JSON reports `signature_checked: false`: the stamp binds the file's
SHA-256 and the TSA's genTime, but the CMS signature is not examined. With `--verify` the
exact request and reply bytes are handed to `openssl ts -verify` (system tool, no Python
dependency) and `verified`/`verify_reason` report what it said. `--ca-file` selects the
TSA trust anchor; without it openssl uses `-CApath /etc/ssl/certs`.

Exit codes with `--verify`: 0 the TSA granted a reply and openssl printed
`Verification: OK`; 2 a stamp was obtained but the signature was not verified; 1 no
stamp at all (denied, unreachable, unparseable, or the file could not be read).
Without `--verify`: 0 the TSA granted a reply bound to this file's SHA-256, 1 otherwise.
The JSON always has `{ok, gen_time, serial, digest, reply_b64, request_b64, reason,
verified, verify_reason}`; the raw request/reply are kept for independent verification.

Batch integration (the batch code is deliberately untouched): a stamp is evidence about
one file, so attach the JSON object to the matching `out.jsonl` row as `timestamp`:

    python3 tools/stamp.py --file invoices/a.pdf --out out/a.timestamp.json
    python3 - <<'PY'
    import json, pathlib
    stamp = json.loads(pathlib.Path("out/a.timestamp.json").read_text())
    rows = [json.loads(line) for line in pathlib.Path("out/batch/out.jsonl").read_text().splitlines() if line.strip()]
    for row in rows:
        if row.get("sha256") == stamp.get("digest"):
            row["timestamp"] = stamp
    pathlib.Path("out/batch/out.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows))
    PY

`timestamp.ok` is false when there is no stamp, so a reader cannot mistake an absent
timestamp for a granted one, and the verdict/CSV columns are not affected.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:                    # works from `python3 tools/stamp.py` and from tests
    sys.path.insert(0, str(ROOT))

import timestamp

DEFAULT_TSA = "https://freetsa.org/tsr"


def stamp_file(path: Path, tsa_url: str = DEFAULT_TSA, timeout: float = 20,
               verify: bool = False, ca_file: str | None = None) -> dict[str, Any]:
    """Read the file, hash it, ask the TSA; optionally verify the CMS signature."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return {"ok": False, "reason": f"cannot read: {exc}", "gen_time": None, "serial": None,
                "digest": "", "reply_b64": "", "request_b64": "", "file": str(path),
                "verified": False, "verify_reason": "cannot read file", "signature_checked": False}
    digest = timestamp.sha256_hex(data)
    result = timestamp.request_tsa(digest, url=tsa_url, timeout=timeout)
    reply_b64 = result.get("reply_b64") or ""
    request_b64 = result.get("request_b64") or ""
    verified = False
    verify_reason = "signature not checked (no --verify)"
    signature_checked = False
    if verify:
        if not result.get("ok"):
            verify_reason = "no timestamp to verify"
        elif not reply_b64 or not request_b64:
            verify_reason = "timestamp request or reply missing; cannot verify"
        else:
            check = timestamp.verify_signature(reply_b64, request_b64,
                                               ca_file=ca_file, timeout=timeout)
            verified = bool(check.get("verified"))
            verify_reason = check.get("reason") or ("" if verified else "signature not verified")
            signature_checked = True
    # Fixed contract, whatever request_tsa returned: a caller can rely on these keys.
    out = {
        "ok": bool(result.get("ok")),
        "gen_time": result.get("gen_time"),
        "serial": result.get("serial"),
        "digest": result.get("digest") or digest,
        "reply_b64": reply_b64,
        "request_b64": request_b64,
        "reason": result.get("reason") or ("" if result.get("ok") else "no timestamp"),
        "status": result.get("status"),
        "signature_checked": signature_checked,
        "verified": verified,
        "verify_reason": verify_reason,
        "certificate_present": bool(result.get("certificate_present")),
        "tsa_url": tsa_url,
        "file": str(path),
    }
    return out


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        temp_name = handle.name
    Path(temp_name).replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RFC 3161 timestamp of one file (fail closed)")
    parser.add_argument("--file", required=True, help="file whose SHA-256 is timestamped")
    parser.add_argument("--tsa-url", default=DEFAULT_TSA, help=f"TSA endpoint (default {DEFAULT_TSA})")
    parser.add_argument("--out", default="out/timestamp.json", help="JSON evidence output path")
    parser.add_argument("--timeout", type=float, default=20, help="network/openssl timeout in seconds")
    parser.add_argument("--verify", action="store_true",
                        help="check the CMS signature with `openssl ts -verify`")
    parser.add_argument("--ca-file", default=None,
                        help="TSA CA bundle for --verify (default: openssl -CApath /etc/ssl/certs)")
    args = parser.parse_args(argv)

    source = Path(args.file)
    if not source.is_file():
        print(f"cannot read: {source}", file=sys.stderr)
        return 1
    payload = stamp_file(source, tsa_url=args.tsa_url, timeout=args.timeout,
                         verify=args.verify, ca_file=args.ca_file)
    write_json(Path(args.out), payload)
    if payload["ok"] and not args.verify:
        print(f"ok serial={payload['serial']} gen_time={payload['gen_time']} -> {args.out}")
        return 0
    if payload["ok"] and payload["verified"]:
        print(f"ok verified serial={payload['serial']} gen_time={payload['gen_time']} -> {args.out}")
        return 0
    if payload["ok"]:
        print(f"timestamp obtained but signature not verified: {payload['verify_reason']} "
              f"-> {args.out}", file=sys.stderr)
        return 2
    print(f"no timestamp: {payload['reason']} -> {args.out}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

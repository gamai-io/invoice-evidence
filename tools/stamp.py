#!/usr/bin/env python3
"""Stamp one file with an RFC 3161 timestamp and write the evidence as JSON.

    python3 tools/stamp.py --file samples/invoice.pdf --out out/stamp.json
    python3 tools/stamp.py --file samples/invoice.pdf --tsa-url https://freetsa.org/tsr

Exit codes: 0 the TSA granted a reply bound to this file's SHA-256, 2 no timestamp
(denied, unreachable, unparseable - `ok: false` and `reason` say which), 1 the file
could not be read. The JSON always has `{ok, gen_time, serial, digest, reply_b64, reason}`;
`reply_b64` is the raw TimeStampResp, kept so it can be verified independently.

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


def stamp_file(path: Path, tsa_url: str = DEFAULT_TSA, timeout: float = 20) -> dict[str, Any]:
    """Read the file, hash it, ask the TSA; return the six promised fields plus diagnostics."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return {"ok": False, "reason": f"cannot read: {exc}", "gen_time": None, "serial": None,
                "digest": "", "reply_b64": "", "file": str(path)}
    digest = timestamp.sha256_hex(data)
    result = timestamp.request_tsa(digest, url=tsa_url, timeout=timeout)
    # Fixed contract, whatever request_tsa returned: a caller can rely on these keys.
    out = {
        "ok": bool(result.get("ok")),
        "gen_time": result.get("gen_time"),
        "serial": result.get("serial"),
        "digest": result.get("digest") or digest,
        "reply_b64": result.get("reply_b64") or "",
        "reason": result.get("reason") or ("" if result.get("ok") else "no timestamp"),
        "status": result.get("status"),
        "signature_checked": False,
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
    parser.add_argument("--timeout", type=float, default=20, help="network timeout in seconds")
    args = parser.parse_args(argv)

    source = Path(args.file)
    if not source.is_file():
        print(f"cannot read: {source}", file=sys.stderr)
        return 1
    payload = stamp_file(source, tsa_url=args.tsa_url, timeout=args.timeout)
    write_json(Path(args.out), payload)
    if payload["ok"]:
        print(f"ok serial={payload['serial']} gen_time={payload['gen_time']} -> {args.out}")
        return 0
    print(f"no timestamp: {payload['reason']} -> {args.out}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

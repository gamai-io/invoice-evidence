#!/usr/bin/env python3
"""The number that decides whether floor-copilot is a product: measured on real invoices.

The case study measured synthetic documents. This measures a folder a distributor actually hands over:

    python3 tools/measure_real.py --scans out/scans --truth out/truth.csv

`truth.csv` has one row per scan: file,supplier,invoice_no,total,should_verify (1/0). Everything else is computed.

Reported:
- **false verifications** — the gate said verified on an invoice the truth marks as wrong (must be 0);
- **false refusals per ten clean invoices** — work the bookkeeper did not need to do (the metric that matters on a
  clean set); refusals on invoices the truth marks as wrong are *correct catches* and are counted separately;
- **seconds per invoice**;
- every refusal with its code, so a systematic OCR failure is visible rather than averaged away.

Exit code 0 only when false verifications are 0 and exceptions are within the pilot's threshold.
"""
from __future__ import annotations

import argparse
import csv
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import invoice_extract  # noqa: E402


def load_truth(path: pathlib.Path) -> dict[str, dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return {row["file"]: row for row in csv.DictReader(handle)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scans", required=True)
    ap.add_argument("--truth", required=True)
    ap.add_argument("--rules", default="supplier_rules.json")
    ap.add_argument("--max-exceptions-per-10", type=float, default=2.0)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    import json
    rules = json.loads(pathlib.Path(args.rules).read_text(encoding="utf-8")) if pathlib.Path(args.rules).exists() else {}
    truth = load_truth(pathlib.Path(args.truth))
    scans = sorted(p for p in pathlib.Path(args.scans).iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".pdf"))
    if args.limit:
        scans = scans[:args.limit]
    if not scans:
        print("no scans in %s" % args.scans)
        return 2

    false_verifications = 0
    clean = 0
    false_refusals = 0
    caught = 0
    codes: dict[str, int] = {}
    started = time.monotonic()
    for scan in scans:
        expected = truth.get(scan.name, {})
        should_verify = str(expected.get("should_verify", "1")) == "1"
        out = invoice_extract.extract_ocr(str(scan), rules=rules)
        verdict = out.get("verdict")
        if verdict == "verified" and not should_verify:
            false_verifications += 1
            print("FALSE VERIFICATION:", scan.name, out.get("problems"), out.get("rule_problems"))
        if should_verify:
            clean += 1
            if verdict != "verified":
                false_refusals += 1
        elif verdict != "verified":
            caught += 1
        if verdict != "verified":
            for problem in out.get("rule_problems") or []:
                codes[problem["code"]] = codes.get(problem["code"], 0) + 1
            for problem in out.get("problems") or []:
                codes[problem.split(":")[0]] = codes.get(problem.split(":")[0], 0) + 1
    elapsed = time.monotonic() - started

    per_ten = 10 * false_refusals / clean if clean else 0.0
    print("\ninvoices: %d | clean: %d | planted defects caught: %d | false refusals: %d (%.1f per 10 clean) "
          "| false verifications: %d | %.1f s per invoice"
          % (len(scans), clean, caught, false_refusals, per_ten, false_verifications, elapsed / len(scans)))
    if codes:
        print("refusal codes:", ", ".join("%s=%d" % (k, v) for k, v in sorted(codes.items())))
    passed = false_verifications == 0 and per_ten <= args.max_exceptions_per_10
    print("PILOT CRITERION: %s (0 false verifications, <= %.1f false refusals per 10 clean invoices)"
          % ("pass" if passed else "fail", args.max_exceptions_per_10))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

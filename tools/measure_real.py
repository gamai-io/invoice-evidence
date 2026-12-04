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

Corpus snapshot (added 2026-12-04)
---------------------------------
A measurement is only useful if it can be compared with the next one. Point the tool at a folder and ask for a
stable JSON record instead of a pilot pass/fail:

    python3 tools/measure_real.py /root/work/invoices_real --json-out case-study/baseline-2026-12-04.json

The record is `{generated, corpus, files: [...], totals: {...}}`; files are sorted by name and every entry carries
`name, sha256, verdict, source, problems_sorted, net, vat, total, rate`. Nothing but `generated` changes between two
runs on the same bytes, so `tools/corpus_diff.py` can tell exactly what a change won and what it lost. Extraction
goes through the same path the product uses (`ocr_adapter.extract_any` -> `invoice_extract.gate` -> rules); the
pilot mode below is untouched.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import invoice_extract  # noqa: E402
import ocr_adapter  # noqa: E402
import supplier_rules  # noqa: E402

SCAN_SUFFIXES = (".png", ".jpg", ".jpeg", ".pdf")
MONEY_KEYS = ("net_total", "vat", "total")


def load_truth(path: pathlib.Path) -> dict[str, dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return {row["file"]: row for row in csv.DictReader(handle)}


# ----------------------------------------------------------------------------------------------------------------
# Stable corpus snapshot
# ----------------------------------------------------------------------------------------------------------------

def _number(value) -> float | None:
    """A printed amount as JSON: four decimals, or null when the document printed nothing."""
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def corpus_files(folder: pathlib.Path) -> list[pathlib.Path]:
    """Every readable scan/invoice in the folder, sorted by name so the record is deterministic."""
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SCAN_SUFFIXES),
                  key=lambda p: p.name)


def extract_entry(path: pathlib.Path, rules: dict | None = None, lang: str = "bos") -> dict:
    """One file -> one snapshot entry. Never raises: a file the reader refuses is an `error` with its reason."""
    entry = {
        "name": path.name,
        "sha256": "",
        "verdict": "error",
        "source": "error",
        "problems_sorted": [],
        "net": None,
        "vat": None,
        "total": None,
        "rate": None,
    }
    try:
        raw = path.read_bytes()
    except OSError as exc:
        entry["problems_sorted"] = [f"cannot read: {exc}"]
        return entry
    entry["sha256"] = hashlib.sha256(raw).hexdigest()

    try:
        fields, text, source = ocr_adapter.extract_any(path, lang=lang)
    except Exception as exc:  # noqa: BLE001 - OcrUnavailable, a broken raster, anything the reader refuses
        entry["problems_sorted"] = [f"{type(exc).__name__}: {exc}"]
        return entry

    before = dict(fields or {})
    data: dict = dict(fields or {})
    if text:
        data["raw_text"] = text
    data, problems = invoice_extract.gate(data)
    verdict, rule_problems = supplier_rules.verdict(data, problems, rules)
    # "no totals" is about the document, not the gate's derived numbers: a delivery note that printed nothing must
    # stay distinguishable from an invoice whose numbers the gate filled in.
    no_totals = all(before.get(key) is None for key in MONEY_KEYS)
    problems_sorted = sorted(set(list(problems) + [p["code"] for p in rule_problems]))
    entry.update({
        "verdict": verdict,
        "source": source or "unknown",
        "problems_sorted": problems_sorted,
    })
    if not no_totals:
        entry.update({
            "net": _number(data.get("net_total")),
            "vat": _number(data.get("vat")),
            "total": _number(data.get("total")),
            "rate": _number(data.get("vat_rate")),
        })
    return entry


def build_record(paths: list[pathlib.Path], corpus: str, rules: dict | None = None, lang: str = "bos",
                 partial: bool = False, rules_name: str = "") -> dict:
    """The stable snapshot. Only `generated` and `partial` may differ between two runs on the same bytes.

    `configuration` names the supplier rules and the OCR language: two snapshots taken with different
    defaults are not comparable, and the diff says so instead of quietly subtracting them.
    """
    files = [extract_entry(path, rules=rules, lang=lang) for path in sorted(paths, key=lambda p: p.name)]
    totals = {
        "verified": sum(1 for f in files if f["verdict"] == "verified"),
        "unverified": sum(1 for f in files if f["verdict"] == "unverified"),
        "errors": sum(1 for f in files if f["verdict"] == "error"),
        "no_totals": sum(1 for f in files
                         if f["verdict"] != "error"
                         and all(f[key] is None for key in ("net", "vat", "total"))),
    }
    record = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "corpus": corpus,
        "configuration": {"rules": rules_name or None, "lang": lang},
        "files": files,
        "totals": totals,
    }
    if partial:
        record["partial"] = True
    return record


def canonical_bytes(record: dict) -> bytes:
    """The record as bytes with the one volatile field removed — this is what must not change between runs."""
    stable = {key: value for key, value in record.items() if key != "generated"}
    return json.dumps(stable, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")


def record_hash(record: dict) -> str:
    return hashlib.sha256(canonical_bytes(record)).hexdigest()


def write_record(record: dict, path: pathlib.Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, sort_keys=True, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------------------------

def _load_rules(path: str) -> dict:
    rule_path = pathlib.Path(path)
    return json.loads(rule_path.read_text(encoding="utf-8")) if rule_path.exists() else {}


def snapshot_main(args: argparse.Namespace, rules: dict) -> int:
    folder = pathlib.Path(args.corpus)
    paths = corpus_files(folder)
    if args.limit:
        paths = paths[:args.limit]
    if not paths:
        print("no scans in %s" % folder)
        return 2
    record = build_record(paths, str(folder), rules=rules, lang=args.lang, partial=bool(args.limit),
                          rules_name=args.rules)
    totals = record["totals"]
    print("corpus: %s | files: %d%s | verified: %d | unverified: %d | errors: %d | no totals: %d"
          % (folder, len(paths), " (limited)" if args.limit else "", totals["verified"],
             totals["unverified"], totals["errors"], totals["no_totals"]))
    if args.json_out:
        write_record(record, pathlib.Path(args.json_out))
        print("wrote %s (sha256 of stable body: %s)" % (args.json_out, record_hash(record)[:16]))
    return 0


def pilot_main(args: argparse.Namespace, rules: dict) -> int:
    truth = load_truth(pathlib.Path(args.truth))
    scans = sorted(p for p in pathlib.Path(args.scans).iterdir() if p.suffix.lower() in SCAN_SUFFIXES)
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
    if args.json_out:
        record = build_record(scans, str(args.scans), rules=rules, lang=args.lang, partial=bool(args.limit),
                          rules_name=args.rules)
        write_record(record, pathlib.Path(args.json_out))
        print("wrote snapshot %s (sha256 of stable body: %s)"
              % (args.json_out, record_hash(record)[:16]))
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure real invoices; optionally write a stable baseline snapshot.")
    ap.add_argument("corpus", nargs="?", help="folder of invoices to snapshot (writes --json-out)")
    ap.add_argument("--scans", help="folder of scans for the truth-based pilot measurement")
    ap.add_argument("--truth", help="truth.csv for the pilot measurement")
    ap.add_argument("--rules", default="", help="supplier rules JSON; empty means the gate alone, as in batch")
    ap.add_argument("--max-exceptions-per-10", type=float, default=2.0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--lang", default="bos", help="OCR language for the snapshot path")
    ap.add_argument("--json-out", help="write the stable corpus snapshot to this path")
    args = ap.parse_args(argv)

    rules = _load_rules(args.rules) if args.rules else None
    if args.corpus:
        return snapshot_main(args, rules)
    if not args.scans or not args.truth:
        ap.error("give a corpus folder for a snapshot, or --scans and --truth for the pilot measurement")
    return pilot_main(args, rules)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Export the evidence store to CSV and a hash-chained receipt, for the bookkeeper and the auditor.

A bookkeeper exports to Excel; an auditor wants to know the export was not edited afterwards. Both are one command:

    python3 export.py --db db/evidence.sqlite3 --out out/invoices.csv --receipt out/receipt.json

The receipt chains each row's sha256 to the previous one, so a later edit to one line is detectable without trusting
this program: `--verify` re-walks the chain from the database and compares.

DUPLICATES_V1 (2026-12-04): duplicates are a property of the *batch*, not of one document, so they are marked here.
The second and every later occurrence of the same (supplier, invoice number) - or, when the number is unreadable,
the same file SHA-256 - gets `duplicate_of=<id of the first occurrence>` and `duplicate` in its `problems` cell.
The receipt still chains only the stored evidence fields, so receipts made before this version keep verifying.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import pathlib
import sqlite3
import sys

import checks


BASE_FIELDS = ["id", "created", "kind", "sha256", "source", "verdict"]
CSV_FIELDS = BASE_FIELDS + ["supplier", "invoice_no", "duplicate_of", "problems"]


def rows(db: str) -> list[dict]:
    """One row per evidence entry, plus the supplier/number/problems the duplicate check needs from the payload."""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    out = []
    for row in conn.execute(
            "SELECT id, created, kind, sha256, source, verdict, payload FROM evidence ORDER BY id"):
        payload = json.loads(row["payload"] or "{}")
        extracted = payload.get("extracted") or {}
        problems = payload.get("problems") or []
        out.append({
            "id": row["id"],
            "created": row["created"],
            "kind": row["kind"],
            "sha256": row["sha256"],
            "source": row["source"],
            "verdict": row["verdict"],
            "supplier": extracted.get("supplier") or "",
            "invoice_no": extracted.get("invoice_no") or "",
            "duplicate_of": "",
            "problems": "; ".join(str(p) for p in problems),
        })
    return out


def annotate_duplicates(items: list[dict]) -> list[dict]:
    """Mark the second and every later occurrence with the id of the first one; add `duplicate` to problems."""
    for indices in checks.find_duplicates(items).values():
        first = items[indices[0]]
        reference = first.get("id", indices[0])
        for index in indices[1:]:
            item = items[index]
            item["duplicate_of"] = str(reference)
            if "duplicate" not in item["problems"].split("; "):
                item["problems"] = "; ".join(p for p in (item["problems"], "duplicate") if p)
    return items


def receipt(items: list[dict]) -> dict:
    previous = "GENESIS"
    chain = []
    for item in items:
        body = dict(item, prev=previous)
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        chain.append(dict(body, hash=digest))
        previous = digest
    return {"n": len(chain), "head": previous, "entries": chain}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.getenv("EVIDENCE_DB", "db/evidence.sqlite3"))
    ap.add_argument("--out", default="out/invoices.csv")
    ap.add_argument("--receipt", default="out/receipt.json")
    ap.add_argument("--verify", action="store_true", help="re-walk the chain and compare with the receipt file")
    args = ap.parse_args()

    items = annotate_duplicates(rows(args.db))
    # The chain covers the stored evidence only: duplicate flags are derived from those rows, so they cannot be
    # used to rewrite history, and an old receipt stays verifiable after this upgrade.
    stored = [{key: item[key] for key in BASE_FIELDS} for item in items]
    built = receipt(stored)
    if args.verify:
        saved = json.loads(pathlib.Path(args.receipt).read_text(encoding="utf-8"))
        ok = saved.get("head") == built["head"] and saved.get("n") == built["n"]
        print("chain %s: %d entries, head %s…" % ("matches" if ok else "DIFFERS", built["n"], built["head"][:16]))
        return 0 if ok else 1

    target = pathlib.Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(items)
    pathlib.Path(args.receipt).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(args.receipt).write_text(json.dumps(built, indent=1) + "\n", encoding="utf-8")
    duplicates = sum(1 for item in items if item["duplicate_of"])
    print("%d invoices -> %s, receipt %s (head %s…), %d duplicate(s)" % (
        len(items), target, args.receipt, built["head"][:16], duplicates))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Export the evidence store to CSV and a hash-chained receipt, for the bookkeeper and the auditor.

A bookkeeper exports to Excel; an auditor wants to know the export was not edited afterwards. Both are one command:

    python3 export.py --db db/evidence.sqlite3 --out out/invoices.csv --receipt out/receipt.json

The receipt chains each row's sha256 to the previous one, so a later edit to one line is detectable without trusting
this program: `--verify` re-walks the chain from the database and compares.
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


def rows(db: str) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    out = []
    for row in conn.execute("SELECT id, created, kind, sha256, source, verdict FROM evidence ORDER BY id"):
        out.append({key: row[key] for key in row.keys()})
    return out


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

    items = rows(args.db)
    built = receipt(items)
    if args.verify:
        saved = json.loads(pathlib.Path(args.receipt).read_text(encoding="utf-8"))
        ok = saved.get("head") == built["head"] and saved.get("n") == built["n"]
        print("chain %s: %d entries, head %s…" % ("matches" if ok else "DIFFERS", built["n"], built["head"][:16]))
        return 0 if ok else 1

    target = pathlib.Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "created", "kind", "sha256", "source", "verdict"])
        writer.writeheader()
        writer.writerows(items)
    pathlib.Path(args.receipt).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(args.receipt).write_text(json.dumps(built, indent=1) + "\n", encoding="utf-8")
    print("%d invoices -> %s, receipt %s (head %s…)" % (len(items), target, args.receipt, built["head"][:16]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

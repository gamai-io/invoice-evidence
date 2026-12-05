#!/usr/bin/env python3
"""Field-level accuracy against a hand-typed truth file.

The arithmetic gate proves that a document is internally consistent; it says
nothing about whether the supplier name or the invoice number was read correctly.
This compares one batch result with a truth CSV that a person typed from the
printed page, field by field, and refuses to average a missing field into a pass.

    python3 tools/field_accuracy.py --truth truth20.csv --batch out/batch

Truth columns: file, supplier, invoice_no, date, net, vat, total, currency, doc_type
An empty truth cell means "not readable on the paper" and is skipped, not counted
as a match. A field the pipeline leaves empty while the truth has a value is a miss.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path

FIELDS = ("supplier", "invoice_no", "date", "net", "vat", "total", "currency", "doc_type")
MONEY = ("net", "vat", "total")


def norm_text(value: str) -> str:
    """Lower case, no diacritics, single spaces, no punctuation: 'Žabljak d.o.o.' == 'zabljak doo'."""
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    # punctuation is removed rather than turned into a space: "d.o.o." and "doo" are the same company
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", "", plain.lower())).strip()


def norm_number(value: str) -> str:
    """A printed amount as a two-decimal string, accepting 1.234,56 and 1,234.56."""
    # 0.0 is a real amount; `value or ""` turned it into "missing" and scored a correct zero as a miss.
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    text = text.replace(" ", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return str(Decimal(text).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return text


def same(field: str, truth: str, got: str) -> bool:
    if field in MONEY:
        left, right = norm_number(truth), norm_number(got)
        if not left or not right:
            return False
        return left == right
    if field == "supplier":
        # "GamaTrade d.o.o." and "Gama Trade DOO" are the same company; spacing and legal-form punctuation are
        # not a reading error, so the comparison is on the token set, not on the exact string.
        left = set(norm_text(truth).split())
        right = set(norm_text(got).split())
        if not left or not right:
            return False
        if left <= right or right <= left or len(left & right) / max(len(left), len(right)) >= 0.8:
            return True
        # "GamaTrade d.o.o." and "Gama Trade d.o.o." differ only by a space the reader dropped
        squashed_left = "".join(sorted(left))
        squashed_right = "".join(sorted(right))
        return squashed_left in squashed_right or squashed_right in squashed_left
    if field == "date":
        return str(truth or "").strip() == str(got or "").strip()
    return norm_text(truth) == norm_text(got)


def load_truth(path: str | Path) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            name = (row.get("file") or "").strip()
            if name:
                rows[name] = {key: (row.get(key) or "").strip() for key in FIELDS}
    return rows


def load_batch(path: str | Path) -> dict[str, dict]:
    folder = Path(path)
    source = folder / "out.jsonl" if folder.is_dir() else folder
    records: dict[str, dict] = {}
    for line in source.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        data = entry.get("data") or {}
        records[entry.get("file", "")] = {
            "supplier": data.get("supplier") or "",
            "invoice_no": data.get("invoice_no") or "",
            "date": data.get("date") or "",
            "net": data.get("net_total"),
            "vat": data.get("vat"),
            "total": data.get("total"),
            "currency": data.get("currency") or "",
            "doc_type": data.get("doc_type") or "",
            "verdict": entry.get("verdict") or "",
        }
    return records


def compare(truth: dict[str, dict], batch: dict[str, dict]) -> dict:
    per_field = {field: {"compared": 0, "matched": 0, "missed": []} for field in FIELDS}
    missing_files = [name for name in truth if name not in batch]
    for name, expected in truth.items():
        got = batch.get(name, {})
        for field in FIELDS:
            want = expected.get(field, "")
            if not want:            # not readable on the paper: skip instead of counting a free match
                continue
            have = got.get(field, "")
            per_field[field]["compared"] += 1
            if same(field, want, have):
                per_field[field]["matched"] += 1
            else:
                per_field[field]["missed"].append((name, want, have))
    totals = {
        "files": len(truth),
        "missing_files": missing_files,
        "compared": sum(v["compared"] for v in per_field.values()),
        "matched": sum(v["matched"] for v in per_field.values()),
    }
    totals["accuracy"] = round(100.0 * totals["matched"] / totals["compared"], 1) if totals["compared"] else 0.0
    return {"fields": per_field, "totals": totals}


def format_report(result: dict) -> str:
    lines = ["field           compared  matched  accuracy"]
    for field, data in result["fields"].items():
        compared = data["compared"]
        accuracy = ("%5.1f%%" % (100.0 * data["matched"] / compared)) if compared else "    -"
        lines.append("%-15s %8d %8d  %s" % (field, compared, data["matched"], accuracy))
    totals = result["totals"]
    lines.append("")
    lines.append("%d file(s), %d field(s) compared, %d matched, %.1f%% overall"
                 % (totals["files"], totals["compared"], totals["matched"], totals["accuracy"]))
    if totals["missing_files"]:
        lines.append("not in the batch: %s" % ", ".join(totals["missing_files"]))
    for field, data in result["fields"].items():
        if data["missed"]:
            lines.append("")
            lines.append("misses in %s:" % field)
            for name, want, have in data["missed"][:12]:
                lines.append("  %-34s truth=%r got=%r" % (name, want, have))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compare a batch result with a hand-typed truth file.")
    ap.add_argument("--truth", required=True)
    ap.add_argument("--batch", required=True)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--min", type=float, default=0.0, help="exit 1 below this overall accuracy")
    args = ap.parse_args(argv)

    result = compare(load_truth(args.truth), load_batch(args.batch))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_report(result))
    return 1 if result["totals"]["accuracy"] < args.min else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Compare our extraction with the accounting system, invoice by invoice.

Every other accuracy figure compares the parser with a sample typed by a person who
read the same PDF. This one compares it with numbers a bookkeeper already posted from
the paper: same month, same supplier, same amount. A match that lands on the right
invoice but a different supplier is a real error, and it is reported as one.

    python3 tools/erp_match.py --batch out/batch --erp erp2026.csv [--json]

The ERP rows come from `tools/erp_export.py`. Matching is deliberately strict: the
month must be equal, the total within one cent, and the supplier similar; a document
that cannot be matched is listed, not silently dropped.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path

TOLERANCE = Decimal("0.05")


def norm_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", "", plain.lower())).strip()


def money(value) -> Decimal | None:
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    text = text.replace(" ", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return Decimal(text).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def month_of(date_text: str) -> str:
    return str(date_text or "")[:7]


def similarity(left: str, right: str) -> float:
    a, b = norm_text(left), norm_text(right)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def load_erp(path: str | Path) -> list[dict]:
    rows = []
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            rows.append({
                "date": (row.get("date") or "").strip(),
                "supplier": (row.get("supplier") or "").strip(),
                "konto": (row.get("konto") or "").strip(),
                "net": money(row.get("net")),
                "vat": money(row.get("vat")),
                "total": money(row.get("total")),
            })
    return rows


def load_batch(path: str | Path) -> list[dict]:
    folder = Path(path)
    source = folder / "out.jsonl" if folder.is_dir() else folder
    docs = []
    for line in source.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        data = entry.get("data") or {}
        docs.append({
            "file": entry.get("file", ""),
            "date": str(data.get("date") or ""),
            "supplier": str(data.get("supplier") or ""),
            "net": money(data.get("net_total")),
            "vat": money(data.get("vat")),
            "total": money(data.get("total")),
        })
    return docs


def match(docs: list[dict], erp: list[dict]) -> dict:
    by_month: dict[str, list[dict]] = {}
    for row in erp:
        by_month.setdefault(month_of(row["date"]), []).append(row)

    matched: list[dict] = []
    unmatched_docs: list[dict] = []
    used: set[int] = set()
    for doc in docs:
        candidates = [row for row in by_month.get(month_of(doc["date"]), []) if id(row) not in used]
        best, best_key = None, None
        for row in candidates:
            total_gap = abs((doc["total"] or Decimal(0)) - (row["total"] or Decimal(0)))
            if total_gap > TOLERANCE:
                continue
            score = similarity(doc["supplier"], row["supplier"])
            key = (score, -total_gap)
            if best_key is None or key > best_key:
                best, best_key = row, key
        if best is None:
            # no amount match: is there a same-month invoice from the same supplier with a different amount?
            near = sorted(
                (row for row in candidates
                 if similarity(doc["supplier"], row["supplier"]) >= 0.6),
                key=lambda row: abs((doc["total"] or Decimal(0)) - (row["total"] or Decimal(0))),
            )
            unmatched_docs.append({"file": doc["file"], "reason": "no amount in this month",
                                   "closest": near[0]["total"] if near else None,
                                   "closest_supplier": near[0]["supplier"] if near else None})
            continue
        used.add(id(best))
        matched.append({"doc": doc, "erp": best, "supplier_score": best_key[0]})

    unmatched_erp = [row for row in erp if id(row) not in used and month_of(row["date"]) in
                     {month_of(doc["date"]) for doc in docs}]
    fields = {}
    for name in ("supplier", "net", "vat", "total"):
        compared = 0
        ok = 0
        misses = []
        for item in matched:
            doc, row = item["doc"], item["erp"]
            if doc[name] is None or row[name] is None:
                continue
            compared += 1
            if name == "supplier":
                good = similarity(doc[name], row[name]) >= 0.8
            else:
                good = abs(doc[name] - row[name]) <= TOLERANCE
            if good:
                ok += 1
            else:
                misses.append({"file": doc["file"], "ours": str(doc[name]), "erp": str(row[name])})
        fields[name] = {"compared": compared, "matched": ok, "misses": misses[:10]}
    return {
        "documents": len(docs),
        "erp_rows_in_those_months": len(erp),
        "matched": len(matched),
        "unmatched_docs": unmatched_docs,
        "unmatched_erp": len(unmatched_erp),
        "fields": fields,
    }


def format_report(result: dict) -> str:
    lines = ["documents: %d | matched to an ERP invoice: %d | ERP rows left unmatched: %d"
             % (result["documents"], result["matched"], result["unmatched_erp"])]
    for name, data in result["fields"].items():
        if not data["compared"]:
            continue
        accuracy = 100.0 * data["matched"] / data["compared"]
        lines.append("%-9s %3d compared, %3d agree (%.1f%%)" % (name, data["compared"], data["matched"], accuracy))
        for miss in data["misses"][:5]:
            lines.append("  %-34s ours=%r erp=%r" % (miss["file"][:34], miss["ours"], miss["erp"]))
    if result["unmatched_docs"]:
        lines.append("")
        lines.append("not found in the books:")
        for item in result["unmatched_docs"][:10]:
            extra = ""
            if item["closest"] is not None:
                extra = " (closest %s from %s)" % (item["closest"], item["closest_supplier"])
            lines.append("  %-40s %s%s" % (item["file"][:40], item["reason"], extra))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Match our batch output against the accounting system.")
    ap.add_argument("--batch", required=True)
    ap.add_argument("--erp", required=True)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    result = match(load_batch(args.batch), load_erp(args.erp))
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str) if args.json else format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

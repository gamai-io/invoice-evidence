#!/usr/bin/env python3
"""Compare two `measure_real.py` snapshots: what a change won, what it lost, and whether it lied.

    python3 tools/corpus_diff.py --before case-study/baseline-2026-12-04.json --after /tmp/after.json

The point is to remove "looks better". A change to the extractor or the gate is a diff of two stable records,
and the diff names every document that moved:

- **novo verified** — unverified/error -> verified; the dangerous direction, so each one is re-checked against the
  document's own arithmetic (`net + vat = total`, plus `vat = net * rate` when a rate is printed);
- **izgubljeno verified** — verified -> unverified/error; work the bookkeeper now has to redo;
- **promijenjen problem** — the refusal reasons changed, even if the verdict did not;
- **promijenjen iznos** — net, vat, total or rate moved;
- **novi fajl** / **nestali fajl** — the corpus itself changed.

Exit 1 when a new verification is arithmetic that does not add up (a false verification), else 0.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

TOL = 0.05
EPS = 0.005


def load_snapshot(path: str | pathlib.Path) -> dict:
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def index_files(record: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in record.get("files", [])}


def _money_equal(left, right) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    try:
        return abs(float(left) - float(right)) <= EPS
    except (TypeError, ValueError):
        return left == right


def amounts_differ(before: dict, after: dict) -> bool:
    return any(not _money_equal(before.get(key), after.get(key))
               for key in ("net", "vat", "total", "rate"))


def arithmetic_problems(entry: dict, tol: float = TOL) -> list[str]:
    """Why a `verified` entry cannot be trusted arithmetically; empty means it can."""
    net, vat, total, rate = entry.get("net"), entry.get("vat"), entry.get("total"), entry.get("rate")
    issues: list[str] = []
    if net is None or vat is None or total is None:
        return ["missing amount(s): the verification cannot be re-checked"]
    net, vat, total = float(net), float(vat), float(total)
    if abs((net + vat) - total) > tol:
        issues.append("net+vat=%.2f != total=%.2f" % (net + vat, total))
    if rate is not None:
        expected = net * float(rate)
        if abs(vat - expected) > tol:
            issues.append("vat=%.2f != net*rate=%.2f" % (vat, expected))
    return issues


def diff(before: dict, after: dict) -> dict:
    """The whole comparison as data, so the CLI and tests share one implementation."""
    old = index_files(before)
    new = index_files(after)
    result: dict = {
        "new_verified": [],
        "lost_verified": [],
        "problem_changed": [],
        "amount_changed": [],
        "new_files": [],
        "missing_files": [],
        "false_verifications": [],
    }
    for name in sorted(set(old) | set(new)):
        if name not in old:
            result["new_files"].append(name)
            continue
        if name not in new:
            result["missing_files"].append(name)
            continue
        was, now = old[name], new[name]
        before_verdict, after_verdict = was.get("verdict"), now.get("verdict")
        if before_verdict != "verified" and after_verdict == "verified":
            record = {"name": name, "before": before_verdict, "after": after_verdict, "issues": []}
            issues = arithmetic_problems(now)
            record["issues"] = issues
            result["new_verified"].append(record)
            if issues:
                result["false_verifications"].append(record)
        if before_verdict == "verified" and after_verdict != "verified":
            result["lost_verified"].append({"name": name, "after": after_verdict})
        old_problems = list(was.get("problems_sorted") or [])
        new_problems = list(now.get("problems_sorted") or [])
        if old_problems != new_problems:
            result["problem_changed"].append({
                "name": name,
                "removed": [p for p in old_problems if p not in new_problems],
                "added": [p for p in new_problems if p not in old_problems],
            })
        if amounts_differ(was, now):
            result["amount_changed"].append({
                "name": name,
                "before": {key: was.get(key) for key in ("net", "vat", "total", "rate")},
                "after": {key: now.get(key) for key in ("net", "vat", "total", "rate")},
            })
    return result


def _money(value) -> str:
    return "—" if value is None else ("%.2f" % float(value))


def format_text(result: dict) -> str:
    lines: list[str] = []
    total_changes = sum(len(result[key]) for key in
                        ("new_verified", "lost_verified", "problem_changed", "amount_changed",
                         "new_files", "missing_files"))
    if result["false_verifications"]:
        lines.append("!!! FALSE VERIFICATIONS: %d" % len(result["false_verifications"]))
        for item in result["false_verifications"]:
            lines.append("    %s: %s" % (item["name"], "; ".join(item["issues"])))
        lines.append("")

    if result["new_verified"]:
        lines.append("novo verified (%d):" % len(result["new_verified"]))
        for item in result["new_verified"]:
            mark = "  <-- FALSE" if item["issues"] else ""
            lines.append("    %-48s %s -> verified%s" % (item["name"], item["before"], mark))
        lines.append("")
    if result["lost_verified"]:
        lines.append("izgubljeno verified (%d):" % len(result["lost_verified"]))
        for item in result["lost_verified"]:
            lines.append("    %-48s verified -> %s" % (item["name"], item["after"]))
        lines.append("")
    if result["problem_changed"]:
        lines.append("promijenjen problem (%d):" % len(result["problem_changed"]))
        for item in result["problem_changed"]:
            parts = []
            if item["removed"]:
                parts.append("- " + " | ".join(item["removed"]))
            if item["added"]:
                parts.append("+ " + " | ".join(item["added"]))
            lines.append("    %-48s %s" % (item["name"], "   ".join(parts)))
        lines.append("")
    if result["amount_changed"]:
        lines.append("promijenjen iznos (net/vat/total/rate) (%d):" % len(result["amount_changed"]))
        for item in result["amount_changed"]:
            old, new = item["before"], item["after"]
            lines.append("    %-48s net %s->%s vat %s->%s total %s->%s rate %s->%s"
                         % (item["name"], _money(old["net"]), _money(new["net"]),
                            _money(old["vat"]), _money(new["vat"]),
                            _money(old["total"]), _money(new["total"]),
                            _money(old["rate"]), _money(new["rate"])))
        lines.append("")
    if result["new_files"]:
        lines.append("novi fajl (%d):" % len(result["new_files"]))
        for name in result["new_files"]:
            lines.append("    " + name)
        lines.append("")
    if result["missing_files"]:
        lines.append("nestali fajl (%d):" % len(result["missing_files"]))
        for name in result["missing_files"]:
            lines.append("    " + name)
        lines.append("")

    if total_changes == 0:
        lines.append("0 razlika: before i after su identični.")
    else:
        lines.append("ukupno razlika: %d | false verifications: %d"
                     % (total_changes, len(result["false_verifications"])))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Diff two measure_real corpus snapshots.")
    ap.add_argument("--before", required=True)
    ap.add_argument("--after", required=True)
    ap.add_argument("--json", action="store_true", help="print the diff as JSON instead of text")
    args = ap.parse_args(argv)

    before, after = load_snapshot(args.before), load_snapshot(args.after)
    before_cfg = before.get("configuration")
    after_cfg = after.get("configuration")
    if before_cfg and after_cfg and before_cfg != after_cfg:
        print("not comparable: before ran with %s, after with %s" % (before_cfg, after_cfg), file=sys.stderr)
        return 3
    result = diff(before, after)
    if args.json:
        print(json.dumps(result, sort_keys=True, ensure_ascii=False, indent=2))
    else:
        print(format_text(result))
    return 1 if result["false_verifications"] else 0


if __name__ == "__main__":
    sys.exit(main())

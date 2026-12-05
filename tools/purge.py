#!/usr/bin/env python3
"""Retention purge: destroy originals whose legal retention period is over.

    python3 tools/purge.py --dry-run     # list what would be destroyed, delete nothing
    python3 tools/purge.py --yes         # actually destroy the blobs

The evidence rows stay - only the archived bytes go, `purged_at` is stamped and the payload becomes
{"purged": true}. The chain still verifies, because it covers what was recorded at intake, not the payload
after a purge. `EVIDENCE_DB` and `FLOOR_ARCHIVE_DIR` select the store, exactly like the rest of the product.

Exit codes: 0 (nothing due, or done), 2 (neither --dry-run nor --yes), 1 (store error).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:                        # works from `python3 tools/purge.py` and from anywhere
    sys.path.insert(0, str(ROOT))

import archive
import evidence


def _mb(size: int) -> float:
    return size / (1024 * 1024)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Destroy archived documents whose retention period has ended.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="list what would be destroyed; delete nothing")
    group.add_argument("--yes", action="store_true", help="actually destroy the due blobs")
    args = parser.parse_args(argv)

    if not args.dry_run and not args.yes:
        print("Refusing to delete anything: pass --dry-run to preview or --yes to purge.", file=sys.stderr)
        return 2

    try:
        due = evidence.list_expired()
    except Exception as exc:                         # noqa: BLE001 - the CLI reports, it does not crash
        print(f"cannot read the evidence store: {exc}", file=sys.stderr)
        return 1

    total_bytes = 0
    for entry in due:
        size = archive.size(entry["sha256"])
        total_bytes += size
        print(f"id={entry['id']:<6d} sha={str(entry['sha256'])[:12]} expires={entry['expires_at']}"
              f" {_mb(size):.3f} MB")

    if args.dry_run:
        print(f"DRY RUN: {len(due)} dokumenata, {_mb(total_bytes):.3f} MB bi bilo obrisano.")
        return 0

    purged = evidence.purge_expired()
    ok, bad = evidence.verify_chain()
    state = "OK" if ok else f"BROKEN at id {bad}"
    print(f"PURGED: {purged} dokumenata, {_mb(total_bytes):.3f} MB; lanac: {state}.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Folder watch: a document lands, it is read and appended to one running CSV, and a restart continues.

The pilot puts the tool in front of an accounting firm that will not run a nightly batch by hand. Two ways to use
this, same code path:

    floorcopilot watch /srv/fakture/in --out /srv/fakture/out              # daemon, scans every 5 s
    floorcopilot watch /srv/fakture/in --out /srv/fakture/out --once       # from cron, every 10 min

The state file (`out/watch-state.json`) remembers each name with its size and mtime, so the same file is not read
twice and a restart does not start from an empty CSV. A file whose mtime is younger than `--min-age` seconds is
skipped, because a PDF still being copied is read as a truncated page and then reported as a broken document.

Nothing here reimplements the reader or the gate: each file goes through `batch_extract.process_file`, and the CSV
row through `batch_extract.csv_rows`, exactly as the batch run does. The only new thing is "which files are new".
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import batch_extract

SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png"}
STATE_NAME = "watch-state.json"
CSV_NAME = "inbox.csv"
JSONL_NAME = "inbox.jsonl"
DEFAULT_INTERVAL = 5.0
DEFAULT_MIN_AGE = 2.0
WRITE_FLUSH_EVERY = 1          # save the state after every file: a crash must not re-read a whole folder


def state_path(out_dir: str | Path) -> Path:
    return Path(out_dir) / STATE_NAME


def load_state(out_dir: str | Path) -> dict[str, Any]:
    """The processed map, or an empty one. A corrupt state file is moved aside, never silently overwritten."""
    path = state_path(out_dir)
    if not path.exists():
        return {"processed": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        aside = path.with_name("%s.corrupt-%d" % (path.name, int(time.time())))
        try:
            path.replace(aside)
        except OSError:
            pass
        print("watch: the state file could not be read and was moved to %s; every file will be read again" % aside,
              file=sys.stderr)
        return {"processed": {}}
    if not isinstance(state.get("processed"), dict):
        state["processed"] = {}
    return state


def save_state(out_dir: str | Path, state: dict[str, Any]) -> None:
    """Write through a temporary file, so a power cut leaves the old state rather than half a JSON document."""
    path = state_path(out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=1, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def candidates(folder: str | Path) -> list[Path]:
    """Documents in the folder, in a stable order. Subfolders are the firm's business, not ours."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUFFIXES)


def _append_rows(out_dir: Path, entry: dict[str, Any]) -> int:
    """Append the entry's CSV rows and its JSONL line. The header is written once, from the first row's keys."""
    import csv as _csv

    out_dir.mkdir(parents=True, exist_ok=True)
    rows = batch_extract.csv_rows(entry)
    csv_file = out_dir / CSV_NAME
    new_file = not csv_file.exists() or csv_file.stat().st_size == 0
    with open(csv_file, "a", encoding="utf-8", newline="") as handle:
        writer = _csv.DictWriter(handle, fieldnames=list(rows[0].keys()) if rows else [])
        if new_file and rows:
            writer.writeheader()
        writer.writerows(rows)
    with open(out_dir / JSONL_NAME, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    return len(rows)


def scan_once(folder: str | Path, out_dir: str | Path = "out", *, lang: str = "bos", direction: str = "auto",
              rules: dict | None = None, store: bool = False, min_age: float = DEFAULT_MIN_AGE,
              now: float | None = None, quiet: bool = False, process=None) -> dict[str, Any]:
    """One pass over the folder. Returns counts; never raises for a single bad document.

    `process` is the seam a test uses instead of the real reader; production passes nothing and gets
    `batch_extract.process_file`, so a test of the folder rules does not need poppler or tesseract installed.
    """
    folder, out_dir = Path(folder), Path(out_dir)
    state = load_state(out_dir)
    processed: dict[str, Any] = state["processed"]
    clock = time.time() if now is None else now
    read = process or batch_extract.process_file
    summary: dict[str, Any] = {"seen": 0, "new": 0, "verified": 0, "unverified": 0, "errors": 0,
                               "waiting": 0, "rows": 0, "files": []}
    for path in candidates(folder):
        summary["seen"] += 1
        try:
            stat = path.stat()
        except OSError:
            continue
        previous = processed.get(path.name)
        if previous and previous.get("size") == stat.st_size and previous.get("mtime_ns") == stat.st_mtime_ns:
            continue                       # unchanged since the last pass
        if clock - stat.st_mtime < min_age:
            summary["waiting"] += 1
            continue                       # still being written
        entry = read(path, rules=rules, lang=lang, direction=direction)
        if store:
            try:
                prior = batch_extract._previous_record(entry)
                if prior:
                    entry["duplicate_of"] = prior["file"]
                    entry["duplicate_previous_run"] = True
                    if "duplicate" not in entry["problems"]:
                        entry["problems"].append("duplicate")
                problem = batch_extract._store_evidence(entry)   # returns the database problem, not the token
                if problem:
                    entry["problems"].append(problem)
            except Exception as exc:  # noqa: BLE001 - a locked store must not stop the folder
                entry["problems"].append("evidence: %s" % exc)
        summary["rows"] += _append_rows(out_dir, entry)
        summary["new"] += 1
        verdict = entry.get("verdict")
        if verdict == "verified":
            summary["verified"] += 1
        elif verdict == "error":
            summary["errors"] += 1
        else:
            summary["unverified"] += 1
        summary["files"].append({"file": entry.get("file"), "verdict": verdict,
                                 "problems": (entry.get("problems") or [])[:2]})
        processed[path.name] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                                "sha256": entry.get("sha256"), "verdict": verdict}
        if summary["new"] % WRITE_FLUSH_EVERY == 0:
            save_state(out_dir, state)
        if not quiet:
            why = "; ".join((entry.get("problems") or [])[:1])
            print("%s: %s%s" % (path.name, verdict, (" - " + why) if why else ""), flush=True)
    save_state(out_dir, state)
    return summary


def status(out_dir: str | Path = "out") -> dict[str, Any]:
    """How much has been read so far, by verdict. For `--status` and for the phone call that asks."""
    state = load_state(out_dir)
    counts: dict[str, int] = {}
    for record in state["processed"].values():
        verdict = str(record.get("verdict") or "unknown")
        counts[verdict] = counts.get(verdict, 0) + 1
    return {"documents": len(state["processed"]), "by_verdict": counts,
            "csv": str(Path(out_dir) / CSV_NAME), "state": str(state_path(out_dir))}


def exit_code(summary: dict[str, Any]) -> int:
    if summary.get("errors"):
        return 1
    if summary.get("new") and not summary.get("verified"):
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="floorcopilot watch",
                                 description="Read documents as they land in a folder, into one running CSV.")
    ap.add_argument("folder", nargs="?", help="folder the firm drops documents into")
    ap.add_argument("--out", default="out", help="where inbox.csv, inbox.jsonl and the state file go")
    ap.add_argument("--once", action="store_true", help="one pass and exit (for cron)")
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="seconds between passes")
    ap.add_argument("--min-age", type=float, default=DEFAULT_MIN_AGE,
                    help="a file younger than this is skipped until it stops being written")
    ap.add_argument("--lang", default="bos")
    ap.add_argument("--direction", default="auto", choices=("auto", "incoming", "outgoing"))
    ap.add_argument("--rules", help="supplier_rules.json to apply")
    ap.add_argument("--no-store", action="store_true", help="do not write the evidence chain")
    ap.add_argument("--status", action="store_true", help="print what has been read so far and exit")
    args = ap.parse_args(argv)

    if args.status:
        info = status(args.out)
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    if not args.folder:
        ap.error("a folder is required unless --status is used")
    rules = None
    if args.rules:
        rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    store = not args.no_store
    kwargs = dict(lang=args.lang, direction=args.direction, rules=rules, store=store, min_age=args.min_age)

    if args.once:
        summary = scan_once(args.folder, args.out, **kwargs)
        print(json.dumps({k: v for k, v in summary.items() if k != "files"}, ensure_ascii=False))
        return exit_code(summary)

    print("watch: %s -> %s (every %ss, Ctrl-C to stop)" % (args.folder, args.out, args.interval), flush=True)
    try:
        while True:
            scan_once(args.folder, args.out, **kwargs)
            time.sleep(max(0.5, args.interval))
    except KeyboardInterrupt:
        print("watch: stopped", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

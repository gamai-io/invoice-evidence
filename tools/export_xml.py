#!/usr/bin/env python3
"""The XML export behind the "CSV / XML" promise: batch output in, `out.xml` out.

Two inputs, one command:

    python3 tools/export_xml.py out/batch                      # a batch folder -> out/batch/out.xml
    python3 tools/export_xml.py /root/work/invoices --out out/invoices.xml --pretty

A folder that already holds `out.jsonl` is read as-is. A folder of PDFs goes through the same reader the CSV
path uses - `batch_extract.run_batch` when that entry point exists, otherwise `batch_extract.run` (same contract:
a list of targets and an output folder) - so the XML can never be built from a different reading of the document.

No new dependency: the batch reader is imported, and xml.etree.ElementTree is in the standard library.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:                    # works from `python3 tools/export_xml.py` and from tests
    sys.path.insert(0, str(ROOT))

import xml_export


def read_jsonl(path: Path) -> list[dict]:
    """One JSON object per line, as written by `batch_extract.run`; a bad line names its own line number."""
    entries: list[dict] = []
    text = path.read_text(encoding="utf-8")
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
        if not isinstance(entry, dict):
            # a malformed record is a data problem in the file, not a wrong argument type
            raise ValueError(f"{path}:{number}: expected a JSON object, got {type(entry).__name__}")  # noqa: TRY004
        entries.append(entry)
    return entries


def batch_folder_of(source: Path) -> Path | None:
    """The folder whose `out.jsonl` is the batch result, or None when the source is something else."""
    if source.is_dir() and (source / "out.jsonl").is_file():
        return source
    if source.is_file() and source.suffix.lower() == ".jsonl":
        return source.parent
    return None


def run_batch_on(source: Path, out_dir: Path) -> dict[str, Any]:
    """Call the batch reader exactly as the CSV path does, preferring `run_batch` when it exists."""
    import batch_extract

    runner = getattr(batch_extract, "run_batch", None) or getattr(batch_extract, "run", None)
    if runner is None:
        raise SystemExit("tools/batch_extract.py exposes neither run_batch nor run")
    return runner([str(source)], out_dir=str(out_dir))


def collect(source: Path) -> tuple[list[dict], Path]:
    """Entries plus the folder they came from; a PDF folder is read through the batch reader first.

    The batch run goes to a temporary folder, so pointing this at a customer's invoice folder does not drop
    out.csv / out.jsonl beside their documents - the XML is the only file this tool writes there.
    """
    if not source.exists():
        raise SystemExit(f"not found: {source}")
    batch = batch_folder_of(source)
    if batch is not None:
        return read_jsonl(batch / "out.jsonl"), batch
    if source.is_file():
        raise SystemExit(f"not a folder or .jsonl file: {source}")
    with tempfile.TemporaryDirectory() as tmp:
        run_batch_on(source, Path(tmp))
        return read_jsonl(Path(tmp) / "out.jsonl"), source


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export batch-extracted invoices to XML.")
    ap.add_argument("source", help="a batch output folder (with out.jsonl), or a folder of PDFs")
    ap.add_argument("--out", help="output file (default: <batch folder>/out.xml)")
    ap.add_argument("--pretty", action="store_true", help="indent the XML for a human reader")
    ap.add_argument("--generated", help="pin the root `generated` timestamp (default: UTC now)")
    args = ap.parse_args(argv)

    source = Path(args.source)
    entries, base = collect(source)
    target = Path(args.out) if args.out else base / "out.xml"

    payload = xml_export.to_xml(entries, {"generated": args.generated}, pretty=args.pretty)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    verified = sum(1 for entry in entries if entry.get("verdict") == "verified")
    print(f"{len(entries)} invoices ({verified} verified, {len(entries) - verified} not) -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

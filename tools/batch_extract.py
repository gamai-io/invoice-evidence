#!/usr/bin/env python3
"""Batch mode: a folder of PDFs in, a CSV a bookkeeper can work in plus the machine-readable record.

The product already reads PDFs (`ocr_adapter.extract_any`: columns first, plain text second, OCR last) and the
gate already decides. What was missing was a way to point both at a folder: `extract_any` was called by nothing
and `/api/invoice` only went to the vision model. This tool is that missing caller - no new dependency, and the
gate is imported, not reimplemented.

    python3 tools/batch_extract.py /root/work/invoices_real --out out/batch

Writes `out/batch/out.csv`, `out/batch/out.jsonl`, `out/batch/summary.json` and exits
0 (at least one verified, no read errors), 1 (a file could not be read, or no input) or 2 (nothing verified).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:                    # works from `python3 tools/batch_extract.py` and from tests
    sys.path.insert(0, str(ROOT))

import checks
import invoice_extract
import ocr_adapter
import ocr_layout
import pdf_columns
import pdf_items
import supplier_rules

# One row per line item. `vat_rate` is 0.17 because the gate is the BiH 17% rule; it is a column so the bookkeeper
# sees the rate that was applied instead of having to trust a caption.
COLUMNS = [
    "file", "doc_type", "supplier", "invoice_no", "duplicate_of", "date", "currency", "iban", "iban_ok",
    "line_desc", "qty", "unit_price", "line_total",
    "net", "vat_rate", "vat_rate_source", "vat", "total", "verdict", "bookable", "problems",
]
VAT_RATE = 0.17
MONEY_KEYS = ("net_total", "vat", "total")


def _rate(value: Any) -> str:
    """A tax rate as two decimals, so 0% reads as 0.00 next to 0.17 instead of 0 next to 0.17."""
    if value is None or value == "":
        return ""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def _number(value: Any) -> str:
    """A printed amount as a cell: keep up to four decimals, drop the noise zero, never invent a value."""
    if value is None or value == "":
        return ""
    try:
        out = f"{float(value):.4f}".rstrip("0").rstrip(".")
        return out or "0"
    except (TypeError, ValueError):
        return str(value)


def collect(targets: Iterable[str | Path]) -> list[Path]:
    """Files from folders (PDFs only) and explicit file paths, in a stable order, without duplicates."""
    files: list[Path] = []
    for target in targets:
        path = Path(target)
        if path.is_dir():
            files.extend(sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"))
        elif path.is_file():
            files.append(path)
    seen: set[str] = set()
    unique: list[Path] = []
    for path in files:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _display_name(name: str) -> str:
    """A file name that can be written to a UTF-8 CSV without raising.

    POSIX returns a name that is not valid UTF-8 as lone surrogates (`os.fsdecode`); writing one to a UTF-8 file
    raises `UnicodeEncodeError: surrogates not allowed`. Before this the batch read every file and then died on
    the final write, leaving only a CSV header. `errors="replace"` gives a readable stand-in (`?`) for the bytes
    that cannot be printed; the file is still processed and its SHA-256 still identifies the document.
    """
    try:
        return str(name).encode("utf-8", "replace").decode("utf-8")
    except (UnicodeError, TypeError):
        return str(name)


def _db_problem(exc: BaseException) -> str:
    """A readable evidence-database problem for the CSV instead of a traceback that ends the run."""
    text = str(exc)
    if "locked" in text.lower() or "busy" in text.lower():
        return "evidence: database is locked by another process"
    return "evidence: %s" % text


def process_file(path: Path, rules: dict | None = None, lang: str = "bos", direction: str = "auto") -> dict:
    """One file through the existing path: extract_any -> gate -> verdict. No evidence row, no network."""
    entry: dict[str, Any] = {"file": _display_name(path.name), "path": str(path), "verdict": "error",
                             "problems": [], "rule_problems": [], "source": ""}
    try:
        raw = path.read_bytes()
    except OSError as exc:
        entry["problems"] = [f"cannot read: {exc}"]
        entry["sha256"] = ""
        return entry
    entry["sha256"] = hashlib.sha256(raw).hexdigest()

    try:
        fields, _text, source = ocr_adapter.extract_any(path, lang=lang, direction=direction)
    except subprocess.TimeoutExpired as exc:
        # A timeout is the machine being busy, not the document being broken. It goes to a human with the
        # reason, and the run keeps a separate count, instead of turning into an extraction error.
        entry["verdict"] = "unverified"
        entry["problems"] = [f"ocr: timed out after {getattr(exc, 'timeout', '?')}s - try again on a quieter host"]
        entry["source"] = "timeout"
        return entry
    except Exception as exc:  # noqa: BLE001 - OcrUnavailable, a broken raster, anything the reader refuses
        entry["problems"] = [f"{type(exc).__name__}: {exc}"][:1]
        entry["source"] = "error"
        return entry

    entry["source"] = source
    # a scan has no column rows; its OCR text is the only place the seller can be found
    if direction != "auto" and not (fields or {}).get("supplier") and _text:
        found = pdf_columns.supplier_from_text(_text, direction)
        if found:
            fields = dict(fields or {})
            fields["supplier"] = found
    # The gate derives missing totals and rewrites them; keep the document's own fields to tell "the parser found
    # no totals block" (a delivery note) apart from "the totals do not add up" (a broken invoice).
    before = dict(fields or {})
    data: dict = dict(fields or {})
    # The gate checks a printed IBAN against mod-97 and looks in raw_text when the model did not return an `iban`
    # field. Without this line the batch path silently skipped that check.
    if _text:
        data["raw_text"] = _text
    data, problems = invoice_extract.gate(data)
    verdict, rule_problems = supplier_rules.verdict(data, problems, rules)
    # PDF_ITEMS_V1 (2026-12-04): `extract_any` fills totals but no rows, so the CSV had four empty item cells for
    # every one of the 60 real PDFs. The rows come from a second, arithmetic-only reader; they are kept beside the
    # gate's data, never inside it, so the verdict stays exactly what the gate decided.
    parsed = {"items": [], "items_sum": 0.0, "items_reconcile": False, "items_confidence": "none"}
    existing = data.get("items") or []
    if existing:
        parsed = {"items": existing, "items_sum": round(sum(float(i.get("line_total") or 0) for i in existing), 2),
                  "items_reconcile": True, "items_confidence": "high"}
    else:
        parsed = pdf_items.extract(path, net_total=data.get("net_total"), text=_text or "")
        if not parsed.get("items") and str(entry.get("source") or "").startswith("ocr"):
            # a scan's flat OCR text has no columns; rebuild them from the word boxes and try once more
            layout = ocr_layout.layout_text(path)
            if layout.strip():
                parsed = pdf_items.extract(path, net_total=data.get("net_total"), text=layout)
    entry.update({
        "verdict": verdict,
        "problems": problems,
        "rule_problems": rule_problems,
        "no_totals": all(before.get(key) is None for key in MONEY_KEYS),
        "data": data,
        "items_parsed": parsed["items"],
        "items_sum": parsed["items_sum"],
        "items_reconcile": parsed["items_reconcile"],
        "items_confidence": parsed["items_confidence"],
    })
    return entry


def _header(data: dict) -> dict:
    return {
        "doc_type": data.get("doc_type") or "",
        "supplier": data.get("supplier") or "",
        "invoice_no": data.get("invoice_no") or "",
        "date": data.get("date") or "",
        "currency": data.get("currency") or "",
        # the gate decided iban_ok; the number itself comes from the text that reached it
        "iban": checks.find_iban(data.get("raw_text") or data.get("iban") or ""),
        "iban_ok": {True: "ok", False: "failed", None: ""}[data.get("iban_ok")],
        "net": _number(data.get("net_total")),
        # the printed rate wins: a 0% export must not be written as 17% just because BiH is the default
        "vat_rate": _rate(data.get("vat_rate") if data.get("vat_rate") is not None else VAT_RATE)
        if data.get("vat") is not None else "",
        "vat_rate_source": data.get("vat_rate_source") or "",
        "vat": _number(data.get("vat")),
        "total": _number(data.get("total")),
    }


def csv_rows(entry: dict) -> list[dict]:
    """One row per line item; one header-only row when the document carries no items or could not be read."""
    base = {key: "" for key in COLUMNS}
    base["file"] = entry["file"]
    base["duplicate_of"] = entry.get("duplicate_of", "")
    # BOOKABLE_V1: "verified" answers "does the arithmetic hold"; "bookable" answers "may this be posted".
    # A proforma or a delivery note can reconcile perfectly and must still not enter the books.
    data_for_type = entry.get("data") or {}
    bookable = (entry.get("verdict") == "verified"
                and (data_for_type.get("doc_type") or "") == "invoice"
                and not entry.get("duplicate_of"))
    base["bookable"] = "yes" if bookable else "no"
    if entry["verdict"] == "error":
        base["verdict"] = "error"
        base["problems"] = "; ".join(entry.get("problems") or [])
        return [base]

    data = entry.get("data") or {}
    base.update(_header(data))
    base["verdict"] = entry["verdict"]
    base["problems"] = "; ".join(entry.get("problems") or [])
    if entry.get("no_totals"):
        # gate fills 0.00 for a document that printed no totals block; 0.00 in a CSV is a lie a bookkeeper will
        # paste into a ledger, so the cells stay empty and the verdict says why.
        for key in ("net", "vat_rate", "vat", "total"):
            base[key] = ""
    # ITEMS_GATE_V1 (2026-12-04): rows are printed only when the document's own arithmetic accepted them. A row
    # that does not add up to the invoice net is a lead for a human, not a ledger entry, so the cells stay empty.
    items = entry.get("items_parsed") or []
    if not entry.get("items_reconcile"):
        items = []
    if not items:
        return [base]
    out = []
    for item in items:
        row = dict(base)
        row.update({
            "line_desc": " ".join(str(item.get(key) or "").strip() for key in ("code", "name")).strip(),
            "qty": _number(item.get("qty")),
            "unit_price": _number(item.get("unit_price")),
            "line_total": _number(item.get("line_total")),
        })
        out.append(row)
    return out


def exit_code(summary: dict) -> int:
    """0 = at least one verified and no read errors; 1 = read errors or no input; 2 = nothing verified."""
    if summary["errors"] or summary["files"] == 0:
        return 1
    if summary["verified"] == 0:
        return 2
    return 0


def _previous_record(entry: dict) -> dict | None:
    """The earliest stored record for the same document, or None. Called before this run writes anything.

    Identical bytes win over an equal number: the SHA-256 is exact, while (supplier, invoice_no) is a readable
    match that can survive a rescan. Both use the batch duplicate rules, so "the same invoice last month" is
    decided exactly like "the same invoice twice in this folder".
    """
    import evidence  # imported here: a batch run without --store never touches the database

    same_bytes = evidence.find_by_sha(entry.get("sha256"))
    if same_bytes:
        return same_bytes[0]
    data = entry.get("data") or {}
    same_number = evidence.find_by_key(data.get("supplier"), data.get("invoice_no"))
    return same_number[0] if same_number else None


def _mark_previous_run_duplicates(entries: list[dict]) -> None:
    """Flag documents already in the store, before this run writes its own rows.

    The snapshot is taken first on purpose: rows written by this run must not make the next file in the same
    folder look like a previous month. In-batch duplicates stay with `checks.find_duplicates`, so the two
    counters do not overlap.
    """
    for entry in entries:
        try:
            prior = _previous_record(entry)
        except sqlite3.OperationalError as exc:
            # a locked store must not cost the run its results; the row says why the lookup was skipped
            entry["problems"].append(_db_problem(exc))
            continue
        if prior is None:
            continue
        entry["duplicate_of"] = prior["file"]
        entry["duplicate_previous_run"] = True
        if "duplicate" not in entry["problems"]:
            entry["problems"].append("duplicate")


def _store_evidence(entry: dict) -> str | None:
    """Write an evidence row so the CSV row has a token the /verify page can open.

    Returns the database problem when the store was busy (the caller stops trying for the rest of the run, so
    one 10-second wait does not become ten minutes on a 60-file folder), else None.
    """
    import evidence  # imported here: a batch run without --store never touches the database

    data = entry.get("data") or {}
    payload = {
        # HISTORY_V1: the stored row names its file and, when this document is already in the store, the record it
        # matches, so /verify and the next run can both say "seen before" without guessing from an id alone.
        "file": entry.get("file") or Path(entry.get("path") or "").name,
        "duplicate_of": entry.get("duplicate_of") or "",
        "extracted": {
            "supplier": data.get("supplier") or "",
            "invoice_no": data.get("invoice_no") or "",
            "date": data.get("date") or "",
            "currency": data.get("currency") or "",
            "net_total": data.get("net_total"),
            "vat": data.get("vat"),
            "total": data.get("total"),
        },
        "problems": list(entry.get("problems") or []),
        "rule_problems": list(entry.get("rule_problems") or []),
        "computed": bool(data.get("_computed") or {}),
    }
    try:
        raw = Path(entry["path"]).read_bytes()
    except OSError as exc:
        entry["problems"].append(f"evidence: cannot re-read file ({exc})")
        return None
    try:
        import config  # TOKEN_EXPIRY_V1: same expiry as the API path, when the store supports it
        row = config.add_evidence("invoice", raw, payload, entry["verdict"],
                                  source=entry.get("source") or "")
    except sqlite3.OperationalError as exc:
        # LOCK_V1 (2026-12-05): the database is busy for longer than busy_timeout (another batch, a backup).
        # The document was read and will still reach the CSV; it just has no /verify token this run.
        problem = _db_problem(exc)
        return problem
    entry["evidence_id"] = row["id"]
    entry["token"] = row["token"]
    return None


def run(targets: Iterable[str | Path], out_dir: str | Path = "out", rules: dict | None = None,
        lang: str = "bos", store: bool = False, direction: str = "auto") -> dict:
    """Read every file, write out.csv / out.jsonl / summary.json, return the summary.

    With `store=True` every file also gets an evidence row and a token, which is what makes the QR in
    the monthly report resolvable; without it the run leaves no trace in the database.
    """
    started = time.time()
    files = collect(targets)
    entries = [process_file(path, rules=rules, lang=lang, direction=direction) for path in files]
    if store:
        try:
            _mark_previous_run_duplicates(entries)
        except sqlite3.OperationalError as exc:
            # last line of defence outside the per-file guards: a named problem, never a traceback
            problem = _db_problem(exc)
            for entry in entries:
                if problem not in entry["problems"]:
                    entry["problems"].append(problem)
        else:
            for index, entry in enumerate(entries):
                blocked = _store_evidence(entry)
                if blocked:
                    # the store is busy for longer than busy_timeout: name it on the rows that got no token too
                    for later in entries[index:]:
                        if blocked not in later["problems"]:
                            later["problems"].append(blocked)
                    break
    # DUPLICATES_V1: the same document twice in a folder is the bookkeeper's most common problem. The group key is
    # (supplier, invoice_no) and falls back to the file hash; the first occurrence stays clean, the rest are marked.
    # A record already matched against a previous run keeps that earlier name: both are true, and the older one is
    # the payment that matters.
    for _indices in checks.find_duplicates(entries).values():
        _first = _indices[0]
        for _index in _indices[1:]:
            if not entries[_index].get("duplicate_of"):
                entries[_index]["duplicate_of"] = entries[_first].get("file", "")
            if "duplicate" not in entries[_index]["problems"]:
                entries[_index]["problems"].append("duplicate")
    elapsed = round(time.time() - started, 2)
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)

    # OUTPUT_ENCODING_V1 (2026-12-05): a name that is not valid UTF-8 reaches us as a lone surrogate. The CSV is
    # opened with errors="backslashreplace" and the JSON files are written with ensure_ascii=True, so a single odd
    # name can no longer cost the run its out.jsonl and summary.json - both are valid JSON either way.
    with (target / "out.csv").open("w", newline="", encoding="utf-8", errors="backslashreplace") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for entry in entries:
            writer.writerows(csv_rows(entry))

    with (target / "out.jsonl").open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=True, sort_keys=True) + "\n")

    summary = {
        "files": len(entries),
        "verified": sum(1 for e in entries if e["verdict"] == "verified"),
        "unverified": sum(1 for e in entries if e["verdict"] == "unverified"),
        "no_totals": sum(1 for e in entries if e.get("no_totals")),
        "errors": sum(1 for e in entries if e["verdict"] == "error"),
        # PDF_ITEMS_V1: how many documents yielded rows at all, and how many of those rows add up to the net.
        "items_found": sum(1 for e in entries if e.get("items_parsed")),
        "items_reconciled": sum(1 for e in entries if e.get("items_reconcile")),
        "items_rows": sum(len(e.get("items_parsed") or []) for e in entries),
        # HISTORY_V1: documents already in the evidence store from an earlier batch (last week, last month).
        # Always present so a reader can compare runs; it is 0 when --store is off, because nothing was looked up.
        "duplicates_previous_runs": sum(1 for e in entries if e.get("duplicate_previous_run")),
        "elapsed_s": elapsed,
        "sha256": {e["file"]: e["sha256"] for e in entries},
    }
    (target / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=True) + "\n",
                                        encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Batch-read a folder of PDF invoices into CSV + JSONL + summary.")
    ap.add_argument("targets", nargs="+", help="a folder of PDFs, or explicit PDF paths")
    ap.add_argument("--out", default="out", help="output directory (default: out)")
    ap.add_argument("--rules", help="supplier rules JSON; omitted means the gate only, like the product default")
    ap.add_argument("--lang", default="bos", help="Tesseract language for the OCR fallback (default: bos)")
    ap.add_argument("--store", action="store_true", help="write an evidence row per file so each row has a /verify token")
    ap.add_argument("--pdf", action="store_true", help="also write the monthly HTML/PDF report into --out")
    ap.add_argument("--direction", choices=("auto", "incoming", "outgoing"), default="auto",
                    help="incoming: we are the buyer, so the supplier is the other party; outgoing: we are the seller")
    args = ap.parse_args(argv)

    rules = None
    if args.rules:
        rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    summary = run(args.targets, out_dir=args.out, rules=rules, lang=args.lang, store=args.store,
                  direction=args.direction)
    if args.pdf:
        # the runbook promised this flag; a batch that ends in one PDF is what a bookkeeper opens
        import report as report_mod

        entries = [json.loads(line) for line in
                   (Path(args.out) / "out.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        month = report_mod._suggest_month(entries) or ""
        page, _model = report_mod.render(entries, month, base="https://gamai.io")
        html_path = Path(args.out) / ("izvjestaj-%s.html" % (month or "svi"))
        html_path.write_text(page, encoding="utf-8")
        pdf_path = report_mod.to_pdf(entries, Path(args.out) / ("izvjestaj-%s.pdf" % (month or "svi")), month=month)
        print("izvjestaj: %s%s" % (html_path, " + %s" % pdf_path if pdf_path else " (PDF nije dostupan)"))
    code = exit_code(summary)
    print(f"{summary['files']} files: {summary['verified']} verified, {summary['unverified']} unverified, "
          f"{summary['no_totals']} without a totals block, {summary['errors']} errors, "
          f"{summary['duplicates_previous_runs']} already in the store, "
          f"{summary['items_found']} with items ({summary['items_reconciled']} reconciled), "
          f"{summary['elapsed_s']:.2f}s -> {args.out}/out.csv")
    return code


if __name__ == "__main__":
    sys.exit(main())

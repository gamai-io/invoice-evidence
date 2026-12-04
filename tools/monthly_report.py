#!/usr/bin/env python3
"""Monthly report CLI: batch output (out.jsonl) or a folder of PDFs in, one standalone HTML out, PDF optional.

This is the missing caller behind the site's "monthly PDF report for accounting" promise. It adds no reader and no
gate of its own: a folder of PDFs goes through `tools/batch_extract.py` exactly like the CSV export, and an
existing `out.jsonl` is read as-is. `reportlab` is installed by requirements.txt; if it is missing the HTML is still written and the CLI says
plainly that the PDF was skipped.

    python3 tools/monthly_report.py /tmp/btout/out.jsonl --month 2026-11
    python3 tools/monthly_report.py /root/work/invoices --month 2026-11 --pdf

Default output name is `izvjestaj-YYYY-MM.html` (and `.pdf` for `--pdf` without a value).
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "tools"):
    if str(entry) not in sys.path:               # works as a script and as an imported module
        sys.path.insert(0, str(entry))

import batch_extract

import report

MONTH_RE = report.MONTH_RE


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """One batch entry per line; a truncated last line is skipped rather than crashing the report."""
    entries: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            entries.append(value)
    return entries


def load_entries(source: str | Path, workdir: str | Path | None = None,
                 rules: dict | None = None, lang: str = "bos") -> list[dict[str, Any]]:
    """`out.jsonl`, `out.json`, or a folder of PDFs (through tools/batch_extract, same path as the CSV export)."""
    path = Path(source)
    if path.is_dir() and (path / "out.jsonl").is_file():
        # a batch output directory is the common case; reading it beats re-running the extractor over nothing
        return read_jsonl(path / "out.jsonl")
    if path.is_dir():
        out_dir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="monthly-report-"))
        batch_extract.run([path], out_dir=out_dir, rules=rules, lang=lang)
        return read_jsonl(out_dir / "out.jsonl")
    if not path.is_file():
        raise FileNotFoundError("nema ulaza: %s" % path)
    if path.suffix.lower() == ".jsonl":
        return read_jsonl(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("entries", "rows", "items"):
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
        return [payload]
    raise ValueError("ne prepoznajem JSON oblik: %s" % path)


def run(source: str | Path, month: str = "", out: str | Path = "", pdf: str | Path | None = None,
        meta: dict | None = None, workdir: str | Path | None = None,
        rules: dict | None = None, lang: str = "bos",
        base: str = report.DEFAULT_BASE) -> dict[str, Any]:
    """Build the HTML (and optionally the PDF); returns a small, printable result the CLI and tests can share.

    `base` is the public site the QR codes point at; the result reports how many codes were actually drawn
    (`qr`), so the CLI can print it instead of leaving the reader to count them.
    """
    entries = load_entries(source, workdir=workdir, rules=rules, lang=lang)
    month = month or (meta or {}).get("month") or report._suggest_month(entries)
    if not MONTH_RE.match(month):
        raise ValueError("--month mora biti YYYY-MM, dobio sam %r" % month)

    html_text, model = report.render(entries, month, meta, base=base)
    target = Path(out) if out else Path("izvjestaj-%s.html" % month)
    if target.is_dir():
        target = target / ("izvjestaj-%s.html" % month)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_text, encoding="utf-8")

    qr_policy = model["qr"]
    result: dict[str, Any] = {
        "entries": len(entries),
        "month": month,
        "html": str(target),
        "html_bytes": target.stat().st_size,
        "pdf": None,
        "pdf_skipped": None,
        "base": qr_policy.get("base", base),
        "qr": int(qr_policy.get("count") or 0),
        "qr_mode": qr_policy.get("mode"),
    }

    if pdf is not None:
        pdf_target = Path(pdf) if str(pdf) else target.with_suffix(".pdf")
        if not report.PDF_AVAILABLE:
            result["pdf_skipped"] = "reportlab nije instaliran; PDF preskočen, HTML je izvještaj."
        else:
            written = report.to_pdf(entries, pdf_target, month=month, meta=meta, base=base)
            if written is None:
                result["pdf_skipped"] = "reportlab nije dostupan; PDF preskočen, HTML je izvještaj."
            else:
                result["pdf"] = written
                result["pdf_bytes"] = Path(written).stat().st_size
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Mjesečni izvještaj (HTML, opciono PDF) iz batch izlaza ili foldera PDF-ova.")
    ap.add_argument("source", nargs="?", default="out/out.jsonl",
                    help="out.jsonl iz batch_extract, ili folder sa PDF-ovima (default: out/out.jsonl)")
    ap.add_argument("--month", default="", help="mjesec YYYY-MM (default: najnoviji datum u podacima)")
    ap.add_argument("--out", default="", help="HTML izlaz (default: izvjestaj-YYYY-MM.html)")
    ap.add_argument("--pdf", nargs="?", const="", default=None,
                    help="opciono: PDF izlaz (bez vrijednosti = isto ime sa .pdf); traži reportlab")
    ap.add_argument("--base", default=report.DEFAULT_BASE,
                    help="javni sajt na koji vodi QR u koloni Provjera (default: %(default)s)")
    ap.add_argument("--rules", help="supplier rules JSON za batch putanju")
    ap.add_argument("--lang", default="bos", help="Tesseract jezik za OCR fallback (default: bos)")
    args = ap.parse_args(argv)

    rules = None
    if args.rules:
        rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    try:
        result = run(args.source, month=args.month, out=args.out, pdf=args.pdf, rules=rules, lang=args.lang,
                     base=args.base)
    except (FileNotFoundError, ValueError) as exc:
        print("greška: %s" % exc, file=sys.stderr)
        return 1

    print("%d dokumenata → %s (%d B), mjesec %s"
          % (result["entries"], result["html"], result["html_bytes"], result["month"]))
    if result["qr_mode"] == "ok":
        print("QR: %d kod(ova) ubačeno (18 mm, %s)." % (result["qr"], result["base"]))
    elif result["qr_mode"] == "unavailable":
        print("QR: 0 — nijedan QR enkoder (segno/qrcode) nije instaliran; kolona Provjera kaže 'bez QR'.")
    elif result["qr_mode"] == "skipped":
        print("QR: 0 — izostavljeno zbog broja faktura (>%d)." % report.QR_MAX_ROWS)
    else:
        print("QR: 0 — nema faktura sa tokenom u ovom mjesecu.")
    if result["pdf_skipped"]:
        print("PDF: %s" % result["pdf_skipped"])
    elif result["pdf"]:
        print("PDF: %s (%d B)" % (result["pdf"], result["pdf_bytes"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

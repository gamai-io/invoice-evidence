#!/usr/bin/env python3
"""One command that proves the whole chain still works, end to end.

    python3 tools/selftest.py                 # 3 real PDFs if the corpus exists, else synthetic
    python3 tools/selftest.py --files 5

It runs the same path a pilot would: batch --store -> CSV -> XML -> monthly
report (HTML + PDF) -> /verify page for one token -> evidence chain. Every step
prints PASS or FAIL with the number it checked, and the exit code is non-zero if
any step fails. It writes only inside a temporary directory and a temporary
evidence database.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print("%-46s %s %s" % (name, "PASS" if ok else "FAIL", detail))
    return bool(ok)


def synthetic_pdfs(folder: Path, count: int) -> list[Path]:
    """Two-column invoices with a totals block, built only when the real corpus is absent."""
    try:
        from reportlab.pdfgen import canvas  # noqa: PLC0415 - optional at runtime
    except Exception:  # noqa: BLE001
        return []
    made = []
    for i in range(count):
        path = folder / ("synthetic-%02d.pdf" % i)
        c = canvas.Canvas(str(path))
        c.drawString(50, 800, "DOBAVLJAC DOO")
        c.drawString(50, 780, "Faktura br. %d" % (1000 + i))
        c.drawString(50, 760, "Datum: 15.09.2026")
        c.drawString(50, 720, "Opis")
        c.drawString(300, 720, "Kol")
        c.drawString(380, 720, "Cijena")
        c.drawString(470, 720, "Iznos")
        c.drawString(50, 700, "Artikal %d" % i)
        c.drawString(300, 700, "2")
        c.drawString(380, 700, "50,00")
        c.drawString(470, 700, "100,00")
        c.drawString(380, 640, "Neto:")
        c.drawString(470, 640, "100,00")
        c.drawString(380, 620, "PDV 17%:")
        c.drawString(470, 620, "17,00")
        c.drawString(380, 600, "Ukupno:")
        c.drawString(470, 600, "117,00")
        c.save()
        made.append(path)
    return made


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="End-to-end self-test of the invoice chain.")
    ap.add_argument("--files", type=int, default=3)
    ap.add_argument("--corpus", default="/root/work/invoices_real")
    args = ap.parse_args(argv)

    tmp = Path(tempfile.mkdtemp(prefix="floor-selftest-"))
    os.environ["EVIDENCE_DB"] = str(tmp / "evidence.sqlite3")

    import evidence  # noqa: PLC0415 - after the env var is set
    import invoice_extract  # noqa: F401,PLC0415 - imported for its side-effect free helpers
    import report  # noqa: PLC0415
    import xml_export  # noqa: PLC0415
    from tools import batch_extract, monthly_report  # noqa: PLC0415

    corpus = Path(args.corpus)
    sources: list[Path] = []
    try:
        if corpus.is_dir():
            sources = sorted(corpus.glob("*.pdf"))[:args.files]
    except OSError:
        sources = []
    mode = "real corpus"
    if not sources:
        mode = "synthetic"
        sources = synthetic_pdfs(tmp / "in", args.files)
        if not sources:
            print("FAIL: neither a real corpus nor reportlab is available", file=sys.stderr)
            return 2
    else:
        inbox = tmp / "in"
        inbox.mkdir()
        for src in sources:
            (inbox / src.name).write_bytes(src.read_bytes())
        sources = sorted(inbox.glob("*.pdf"))

    print("input: %d file(s), %s" % (len(sources), mode))
    out = tmp / "out"
    summary = batch_extract.run(sources, out_dir=out, store=True)
    check("batch wrote a CSV", (out / "out.csv").is_file())
    rows = list(csv.DictReader((out / "out.csv").open(encoding="utf-8")))
    check("CSV has one row per file", len({r["file"] for r in rows}) == len(sources),
          "%d rows" % len(rows))
    check("no extraction errors", summary["errors"] == 0, "errors=%d" % summary["errors"])

    entries = [json.loads(line) for line in (out / "out.jsonl").read_text(encoding="utf-8").splitlines()]
    tokens = [e["token"] for e in entries if e.get("token")]
    check("every file has a /verify token", len(tokens) == len(sources),
          "%d token(s)" % len(tokens))
    check("evidence chain is valid", evidence.verify_chain() == (True, None))

    xml_path = tmp / "out.xml"
    xml_path.write_bytes(xml_export.to_xml(entries, {"generated": "selftest"}, pretty=True))
    import xml.etree.ElementTree as ET  # noqa: PLC0415
    root = ET.parse(xml_path).getroot()
    check("XML parses and counts the invoices", root.get("count") == str(len(sources)),
          "count=%s" % root.get("count"))

    # The report is a monthly artefact: pick the month the documents are actually in, then count what it kept.
    month = report._suggest_month(entries) or ""
    page, model = report.render(entries, month)
    rows_in_month = len(model.get("rows") or [])
    check("HTML report has rows for %s" % (month or "?"), rows_in_month >= 1,
          "%d of %d document(s)" % (rows_in_month, len(entries)))
    check("HTML report has a QR per row", page.count("<svg") == rows_in_month,
          "%d svg" % page.count("<svg"))
    pdf_path = tmp / "report.pdf"
    written = report.to_pdf(entries, pdf_path, month="2026-09")
    if written and Path(written).exists():
        header = Path(written).read_bytes()[:8]
        check("PDF is a PDF", header.startswith(b"%PDF"), header.decode("latin-1"))
    else:
        check("PDF is a PDF", False, "to_pdf returned nothing")

    if tokens:
        from fastapi.testclient import TestClient  # noqa: PLC0415
        import app as appmod  # noqa: PLC0415
        client = TestClient(appmod.app)
        response = client.get("/verify", params={"id": tokens[0]})
        check("/verify answers 200", response.status_code == 200)
        payload = client.get("/verify/%s.json" % tokens[0]).json()
        check("/verify JSON carries the hash", payload.get("sha256") == entries[0]["sha256"],
              payload.get("status", ""))
    else:
        check("/verify answers 200", False, "no token")

    # Second pass over the same bytes: the store must recognise them, and the chain must survive both writes.
    again = batch_extract.run(sources, out_dir=tmp / "out2", store=True)
    check("repeat run is flagged as duplicate", again.get("duplicates_previous_runs") == len(sources),
          "duplicates=%s" % again.get("duplicates_previous_runs"))
    check("chain valid after two runs", evidence.verify_chain() == (True, None))

    failed = [name for name, ok, _ in RESULTS if not ok]
    print("\n%d checks, %d failed" % (len(RESULTS), len(failed)))
    if failed:
        print("failed: " + ", ".join(failed))
        return 1
    print("selftest: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

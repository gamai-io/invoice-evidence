"""Offline intake: Tesseract OCR plus a parser for the invoice layout, no LLM endpoint.

Why this exists: the client-side adapter (`meta_adapter.vision`) needs an API key and a network. A distributor's
bookkeeper should be able to hand over a scan and get a verdict with nothing but Tesseract on the machine — the
case study proved the gate works on OCR output (15/15 parsed, 0 false verifications), this is that path in the
product.

The parser is deliberately narrow: it reads the fields the gate needs (supplier, invoice number, date,
currency, item lines, totals) and returns `None` for anything it cannot read. It never guesses. `null` is the
honest answer, and the gate turns `null` into "unverified", not into zero.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

ITEM_RE = re.compile(r"^([A-Z0-9][A-Z0-9-]{1,15})\s+(.+?)\s+(\d+)\s+([\d.]+,\d{2})\s+([\d.]+,\d{2})\s*$")
INVOICE_RE = re.compile(r"Broj\s*:?\s*(\S+)", re.IGNORECASE)
DATE_RE = re.compile(r"Datum\s*:?\s*(\d{2}[./]\d{2}[./]\d{4})", re.IGNORECASE)
CURRENCY_RE = re.compile(r"\b(BAM|KM|EUR|USD|GBP|CHF)\b")
NUM = r"([\d.]+,\d{2})"


class OcrUnavailable(RuntimeError):
    """Tesseract is not installed: say so instead of returning an empty invoice."""


def bhs(value: str) -> float | None:
    """BHS/DE number: 1.234,56 -> 1234.56. Returns None for anything else."""
    text = str(value).strip().replace(" ", "")
    try:
        return float(Decimal(text.replace(".", "").replace(",", ".")))
    except Exception:
        return None


def _ocr(path: Path, lang: str = "bos") -> str:
    if not shutil.which("tesseract"):
        raise OcrUnavailable("tesseract is not installed")
    with tempfile.TemporaryDirectory() as tmp:
        done = subprocess.run(["tesseract", str(path), "stdout", "-l", lang, "--psm", "6"],
                              capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise OcrUnavailable("tesseract failed: %s" % (done.stderr or "")[:120])
    return done.stdout or ""


def _total(text: str, label: str) -> float | None:
    match = re.search(r"(?:" + label + r")\s*:?\s*" + NUM, text, re.IGNORECASE)
    return bhs(match.group(1)) if match else None


def parse(text: str) -> dict:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    supplier = None
    for line in lines:
        if "FAKTURA" in line:
            supplier = line.split("FAKTURA")[0].strip() or None
            break
    items = []
    for line in lines:
        match = ITEM_RE.match(line)
        if match:
            items.append({"code": match.group(1), "name": match.group(2).strip(),
                          "qty": int(match.group(3)), "unit_price": bhs(match.group(4)),
                          "line_total": bhs(match.group(5))})
    invoice = INVOICE_RE.search(text)
    date = DATE_RE.search(text)
    currency = CURRENCY_RE.search(text)
    iso_date = None
    if date:
        day, month, year = re.split(r"[./]", date.group(1))
        iso_date = "%s-%s-%s" % (year, month, day)
    return {
        "supplier": supplier,
        "invoice_no": invoice.group(1) if invoice else None,
        "date": iso_date,
        "currency": {"KM": "BAM"}.get(currency.group(1).upper(), currency.group(1).upper()) if currency else None,
        "items": items,
        "net_total": _total(text, "Neto|Osnovica|Net"),
        "vat": _total(text, r"PDV\s*(?:17\s*%)?|VAT"),
        "total": _total(text, "UKUPNO|Ukupno|Total"),
    }


def extract(image_path: str | Path, lang: str = "bos") -> tuple[dict, str]:
    """Return (invoice fields, OCR text). Raises OcrUnavailable when Tesseract is missing."""
    text = _ocr(Path(image_path), lang=lang)
    return parse(text), text

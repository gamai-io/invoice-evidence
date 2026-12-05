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

import contextlib
import re
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

ITEM_RE = re.compile(r"^([A-Z0-9][A-Z0-9-]{1,15})\s+(.+?)\s+(\d+)\s+([\d.]+,\d{2})\s+([\d.]+,\d{2})\s*$")
INVOICE_RE = re.compile(
    # INVOICE_NO_DIGIT_V1 (2026-12-04): the capture has to contain a digit. Without it, "Invoice Date" matched
    # before "Invoice No. / Rechnung Nr.: 079112" and a verified record carried the invoice number "Date".
    r"(?:Broj|Nr\.?|No\.?|Invoice)[\s:=.]*([A-Z0-9][A-Z0-9/.-]*\d[A-Z0-9/.-]*)", re.IGNORECASE)
# DATE_LABEL_V1 (2026-12-05): real invoices put a word between the label and the value ("Datum izdavanja: 13.02.2024",
# "Datum isporuke", "Rechnungsdatum"). The old pattern allowed only spaces, a colon and a dot, so the GAMA invoice
# (auto010) came back with no date at all and a rule file with `max_age_days` answered E_DATE_MISSING on a page that
# printed three dates. Up to 24 non-digits may now sit in between - enough for "izdavanja:" and "valute:", short
# enough that the pattern cannot run past the value it names into another field on the same line.
DATE_RE = re.compile(r"(?:Datum|Date)\b[^0-9\n]{0,24}(\d{2}[./]\d{2}[./]\d{4})", re.IGNORECASE)
# the currency is printed in different places: "Valuta: BAM", "Currency / Valuta računa: EUR", "1.234,56 KM"
CURRENCY_RE = re.compile(r"(?:Valuta|Currency)[^A-Za-z]{0,30}([A-Z]{3})|\b(BAM|KM|EUR|USD|GBP|CHF)\b")
NUM = r"(\d{1,3}(?:[.,]\d{3})*[.,]\d{2})"

# Labels as they appear on real supplier invoices (counted across 90 PDFs from the owner's mailbox, 2026-11-30):
#   net:    "IZNOS BEZ PDV" 101x, "Ukupan iznos bez PDV", "NETO CIJENA" 2x, "Osnovica"/"Tax base" 1x
#   vat:    "PDV" 134x (often with a rate), "VAT"
#   total:  "UKUPNO" 44x, "Ukupan iznos", "ZA UPLATU", "Ukupno sa PDV", "Total"
NET_LABELS = r"iznos\s+bez\s+pdv|ukupan\s+iznos\s+bez\s+pdv|neto\s+cijena|osnovica|tax\s+base|neto"
VAT_LABELS = r"pdv(?:\s*\d{1,2}\s*%)?|vat(?:\s*\d{1,2}\s*%)?|porez"
TOTAL_LABELS = r"ukupno\s+za\s+uplatu|ukupno\s+za\s+platiti|za\s+uplatu|za\s+platiti|ukupno\s+sa\s+pdv|ukupan\s+iznos|ukupno|total"


class OcrUnavailable(RuntimeError):
    """Tesseract is not installed: say so instead of returning an empty invoice."""


def bhs(value: str) -> float | None:
    """A printed amount in either convention: 1.234,56 (BHS/DE) or 1,234.56 or 840.00 (dot decimal).

    Real supplier invoices mix all three, and the first version of this function turned "840.00" into 84000 —
    which then failed the arithmetic gate on a correct document. Rules: the rightmost separator is the decimal one
    when both appear; a lone dot with exactly two digits after it is a decimal point; a lone dot with groups of
    three is a thousands separator.
    """
    text = str(value).strip().replace(" ", "").replace("\u00a0", "")
    if not text:
        return None
    negative = text.startswith("-")
    body = text[1:] if negative else text
    if "," in body and "." in body:
        if body.rfind(",") > body.rfind("."):
            body = body.replace(".", "").replace(",", ".")
        else:
            body = body.replace(",", "")
    elif body.count(",") == 1:
        body = body.replace(",", ".")
    elif "." in body:
        tail = body.rsplit(".", 1)[1]
        if re.fullmatch(r"\d{1,3}(\.\d{3})+", body):
            body = body.replace(".", "")
        elif len(tail) == 2:
            pass
        else:
            body = body.replace(".", "")
    try:
        out = float(Decimal(body))
    except Exception:
        return None
    return -out if negative else out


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
    """First amount after a label, allowing a colon, a currency word or a newline in between."""
    match = re.search(r"(?:" + label + r")[^0-9]{0,40}" + NUM, text, re.IGNORECASE)
    return bhs(match.group(1)) if match else None


# LETTERHEAD_SUPPLIER_V1 (2026-12-04): the supplier was only ever read from a line containing the word "FAKTURA",
# so a German or English export invoice ("Invoice No. / Rechnung Nr.") came back with no supplier at all and the
# supplier rule refused it even when every amount was read and added up. A company's legal form in its letterhead
# is what names it: "Comprag GmbH", "Gama Trade d.o.o.". Only the top of the page is searched (the letterhead sits
# above the customer block and the item table), and a line that names the document itself is skipped.
COMPANY_FORM = re.compile(
    r"\b(gmbh|mbh|ag|kg|ohg|e\.?\s?k\.?|gbr|ltd\.?|limited|llc|inc\.?|corp\.?|s\.?a\.?|b\.?v\.?|n\.?v\.?|"
    r"s\.?r\.?l\.?|sp\.?\s?z\s?o\.?o\.?|d\.?o\.?o\.?|d\.?d\.?|j\.?d\.?o\.?o\.?)\b", re.IGNORECASE)
NOT_THE_SUPPLIER = re.compile(
    r"faktura|invoice|rechnung|ra\u010dun|ponuda|otpremnica|predra\u010dun|iban|tel\.|fax|e-?mail|www\.|"
    r"seite|page|kunde|customer|lieferadresse|delivery", re.IGNORECASE)
LETTERHEAD_LINES = 20


def letterhead_supplier(text: str, lines: int = LETTERHEAD_LINES) -> str | None:
    """The company named in the letterhead, or None. Reads a printed name; never composes one."""
    for line in [row.strip() for row in (text or "").splitlines() if row.strip()][:lines]:
        if len(line) > 60 or line[:1].isdigit() or line.startswith(("-", "*", "|")):
            continue
        if NOT_THE_SUPPLIER.search(line):
            continue
        if COMPANY_FORM.search(line):
            return line
    return None


def parse(text: str) -> dict:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    supplier = None
    for line in lines:
        if "FAKTURA" in line:
            supplier = line.split("FAKTURA")[0].strip() or None
            break
    if supplier is None:
        supplier = letterhead_supplier(text)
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
    currency_code = None
    if currency:
        raw = (currency.group(1) or currency.group(2) or "").upper()
        currency_code = {"KM": "BAM"}.get(raw, raw)
    iso_date = None
    if date:
        day, month, year = re.split(r"[./]", date.group(1))
        iso_date = "%s-%s-%s" % (year, month, day)
    return {
        "supplier": supplier,
        "invoice_no": invoice.group(1) if invoice else None,
        "date": iso_date,
        "currency": currency_code,
        "items": items,
        "net_total": _total(text, NET_LABELS),
        "vat": _total(text, VAT_LABELS),
        "total": _total(text, TOTAL_LABELS),
    }


def pdf_text(path: str | Path) -> str:
    """The PDF's own text layer, if it has one. Free, exact, and the reason OCR is a fallback and not a default."""
    if not shutil.which("pdftotext"):
        return ""
    done = subprocess.run(["pdftotext", "-l", "1", str(path), "-"], capture_output=True, text=True,
                          timeout=120)
    return done.stdout if done.returncode == 0 else ""


def _has_totals(fields: dict) -> bool:
    return fields.get("total") is not None and (fields.get("net_total") is not None
                                                or fields.get("vat") is not None)


def _scan_fallback(path: Path, lang: str = "bos") -> tuple[tuple[dict, str, str] | None, str]:
    """The whole-document scanned path, or (None, why it was not used).

    Only for documents without a text layer: a born-digital page that merely lacks a totals block is a delivery
    note, and OCR cannot put a totals block on it — running Tesseract there costs seconds and changes nothing.
    """
    try:
        import pdf_scan
    except Exception as exc:                                   # noqa: BLE001 - a missing module is a named reason
        return None, "pdf_scan unavailable: %s" % exc
    try:
        if pdf_scan.has_text_layer(path):
            return None, "has-text-layer"
        fields, text, source, _detail = pdf_scan.extract(path, str(lang))
        if not fields and not (text or "").strip():
            # nothing rendered and nothing read: that is "could not read the file", not "read, no totals"
            pages = [p.get("error") for p in (_detail.get("per_page") or [])]
            return None, "scan read nothing (%s)" % (", ".join(x for x in pages if x) or "no page")
        return (fields, text, source), ""
    except Exception as exc:                                   # noqa: BLE001 - ScanUnavailable and anything lower
        return None, "%s: %s" % (type(exc).__name__, exc)


def extract_any(path: str | Path, lang: str = "bos", direction: str = "auto") -> tuple[dict, str, str]:
    """Columns first (exact), plain text second, first-page OCR third, whole-document scan OCR last.

    Returns (fields, text used, source). The scan path is last and additive: the three existing routes keep their
    order and their behaviour, and a document that already produced totals never reaches it.
    """
    source_path = Path(path)
    if source_path.suffix.lower() == ".pdf":
        try:
            import pdf_columns
            fields, source = pdf_columns.read_pdf(source_path, direction=direction)
        except Exception:
            fields, source = {}, "columns-failed"
        # COLUMNS_PARTIAL_V1 (2026-12-05): if the column reader found *any* printed total, the document has a
        # totals value and later paths must not replace it. Falling through to OCR because the triple was
        # incomplete let a page-2 "Ukupno 9999,00" be overwritten by totals computed from page-1 items.
        if any(fields.get(key) is not None for key in ("total", "net_total", "vat")):
            # COLUMNS_TEXT_V1 (2026-12-04): the column reader returns exact numbers but drops the page text, and
            # the gate now needs the rate the document prints ("MwSt 0%") to decide what the numbers mean. The
            # text was already what the fallback path reads; returning it costs one pdftotext call and is what
            # lets the gate see the printed rate on a born-digital invoice instead of assuming 17%.
            return fields, pdf_text(source_path), source
        text = pdf_text(source_path)
        parsed = parse(text)
        if parsed.get("total") is not None and (parsed.get("net_total") is not None
                                                or parsed.get("vat") is not None):
            return parsed, text, "pdf-text"
    if source_path.suffix.lower() == ".pdf":
        # rasterise the first page, then OCR: Tesseract cannot read a PDF directly
        first: tuple[dict, str] | None = None
        why = ""
        try:
            # TMP_CLEANUP_V1 (2026-12-05): the rendered PNG lives in a temp dir that is removed as soon as the
            # OCR of it is done. Before this, `rasterise` copied the page into `mkdtemp()` and nothing ever
            # deleted it: one leaked `page-1.png` per scanned file, 1125 dirs / 728 MB on the audit host.
            with rasterise_temp(source_path) as (image, why_):
                why = why_
                if image is not None and image.exists():
                    parsed, text = extract(image, lang=lang)
                    first = (parsed, text)
        except OcrUnavailable as exc:                          # keep the reason and try the last route
            why = str(exc)
        if first is not None and _has_totals(first[0]):
            return first[0], first[1], "ocr"
        # PDF_SCAN_V1 (2026-12-04): the single first page at 200 dpi was the whole scan story, so a four-page
        # scanned invoice whose totals block sat on page 2 was reported as unreadable, and a page Tesseract could
        # not read in `bos` was never retried in `hrv`/`eng`. The whole document now goes through `pdf_scan`.
        scanned, scan_why = _scan_fallback(source_path, lang)
        if scanned is not None:
            # the whole document was read with the same engine: it supersedes the first page, even when the page
            # happened to yield one more identity field from a different render
            return scanned
        if first is not None:
            return first[0], first[1], "ocr"
        raise OcrUnavailable(why or scan_why or "no rasteriser available")
    parsed, text = extract(source_path, lang=lang)
    return parsed, text, "ocr"


def extract(image_path: str | Path, lang: str = "bos") -> tuple[dict, str]:
    """Return (invoice fields, OCR text). Raises OcrUnavailable when Tesseract is missing."""
    text = _ocr(Path(image_path), lang=lang)
    return parse(text), text

# RASTER_FALLBACK_V1 (2026-12-03): one of thirty real PDFs produced no page with pdftoppm (encrypted, or a
# vector-only page with no embedded image), and the product refused the document with no way to tell why.
# Try the second poppler tool before giving up, and say which tool failed and with what.
RASTERISERS = (
    ("pdftoppm", ["pdftoppm", "-f", "1", "-l", "1", "-r", "{dpi}", "-png", "{src}", "{prefix}"]),
    ("pdftocairo", ["pdftocairo", "-f", "1", "-l", "1", "-r", "{dpi}", "-png", "-singlefile",
                    "{src}", "{prefix}"]),
)


def _render_first_page(source_path: Path, out_dir: Path, dpi: int = 200) -> tuple[Path | None, str]:
    """Render page 1 into `out_dir` with the first poppler front-end that works."""
    tried = []
    for name, argv in RASTERISERS:
        if not shutil.which(name):
            tried.append("%s not installed" % name)
            continue
        # a fresh subdirectory per attempt, so a half-written page from one tool cannot be mistaken for another's
        with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            prefix = Path(tmp) / "page"
            cmd = [part.format(dpi=dpi, src=str(source_path), prefix=str(prefix)) for part in argv]
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            pages = sorted(Path(tmp).glob("page*.png"))
            if pages and pages[0].stat().st_size > 0:
                keep = out_dir / pages[0].name
                shutil.copyfile(pages[0], keep)
                return keep, ""
            detail = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
            tried.append("%s produced no page%s" % (name, (": " + detail[0][:120]) if detail[0] else ""))
    return None, "; ".join(tried) or "no rasteriser available"


def rasterise(source_path: Path, dpi: int = 200) -> tuple[Path | None, str]:
    """First page of a PDF as PNG, or (None, reason). Tries both poppler front-ends.

    The PNG sits in a directory this call created; the caller owns it and must remove `image.parent` when done.
    Inside the product use `rasterise_temp()`, which does that in a `finally`. Kept as a plain function because
    tests and one-shot scripts want the path itself.
    """
    keep_dir = Path(tempfile.mkdtemp(prefix="gama-page-"))
    page, why = _render_first_page(source_path, keep_dir, dpi)
    if page is None:
        shutil.rmtree(keep_dir, ignore_errors=True)
        return None, why
    return page, ""


@contextlib.contextmanager
def rasterise_temp(source_path: Path, dpi: int = 200):
    """`rasterise` whose temp directory is deleted when the block exits - the leak-free form for extractors."""
    image, why = rasterise(source_path, dpi)
    try:
        yield image, why
    finally:
        if image is not None:
            shutil.rmtree(image.parent, ignore_errors=True)

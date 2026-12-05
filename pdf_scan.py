"""A scanned PDF: render each page, OCR it, and report exactly what was read — nothing more.

The text-layer paths (`pdf_columns`, `ocr_adapter.parse`) are exact and free, but a scan has no text layer at all:
`pdftotext` returns nothing, so those paths can only say "unreadable". This module is the last fallback in
`ocr_adapter.extract_any`: it checks that the document really is a scan, rasterises it page by page at 300 dpi,
reads it with Tesseract in Bosnian (then Croatian, then English), and hands the words to the same column parser
the born-digital path uses.

Two rules carried over from the rest of the product:

- **A page that was read is not a page that was understood.** If the OCR text carries no totals block, this module
  returns fields with `None` totals and the gate says `unverified`. It never fills a number it did not see.
- **A failure is named.** No rasteriser, no Tesseract, an encrypted page: `ScanUnavailable` with the reason, not an
  empty invoice.

    python3 pdf_scan.py invoice.pdf        # page/chars/language per page, then the fields and the verdict
"""
from __future__ import annotations

import csv
import io
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

# A page with less than this much non-whitespace text has no usable text layer: a cover page, a scan, or a PDF
# whose font has no mapping. 20 characters is far below the shortest real invoice line ("Ukupno 840,00" = 13),
# so the detector errs towards OCR rather than towards refusing a readable document.
MIN_CHARS_PER_PAGE = 20
DEFAULT_LANGS = ("bos", "hrv", "eng")
DEFAULT_DPI = 300
# An invoice is one to four pages. A 60-page scan is a catalogue; reading all of it costs minutes and cannot make
# the verdict better, so the cap is reported in `detail["truncated"]` instead of silently ignored.
DEFAULT_MAX_PAGES = int(os.getenv("PDF_SCAN_MAX_PAGES", "8"))
DEFAULT_DEADLINE_S = float(os.getenv("PDF_SCAN_DEADLINE_S", "240"))
# below this many seconds left, starting another page is a guaranteed timeout: record it as "deadline" instead
MIN_PAGE_BUDGET_S = 5.0
PSM = 6


class ScanUnavailable(RuntimeError):
    """The scan could not be rendered or OCR'd. Different fact from 'read, but no totals block'."""


# ---------------------------------------------------------------- detection

def page_count(path: str | Path) -> int:
    """Pages in the PDF, from pdfinfo. A file pdfinfo cannot parse is one page until rendering proves otherwise."""
    if not shutil.which("pdfinfo"):
        return 1
    try:
        done = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return 1
    for line in (done.stdout or "").splitlines():
        if line.startswith("Pages:"):
            try:
                return max(1, int(line.split()[1]))
            except (IndexError, ValueError):
                return 1
    return 1


def text_stats(path: str | Path) -> dict:
    """Characters of text layer in the whole document, and per page. Zero means 'scan'."""
    pages = page_count(path)
    chars = 0
    if shutil.which("pdftotext"):
        try:
            done = subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True, timeout=120)
            if done.returncode == 0:
                chars = len("".join((done.stdout or "").split()))
        except (OSError, subprocess.SubprocessError):
            chars = 0
    return {"pages": pages, "chars": chars, "chars_per_page": round(chars / pages, 1),
            "has_text_layer": chars / pages >= MIN_CHARS_PER_PAGE}


def has_text_layer(path: str | Path, min_chars_per_page: int = MIN_CHARS_PER_PAGE) -> bool:
    """True when pdftotext finds at least `min_chars_per_page` characters per page."""
    stats = text_stats(path)
    return stats["chars"] / stats["pages"] >= min_chars_per_page


# ---------------------------------------------------------------- OCR

def tsv_words(stdout: str) -> tuple[str, list[dict]]:
    """Tesseract `tsv` -> (page text rebuilt line by line, word boxes).

    One Tesseract pass gives both the plain text the regex parser wants and the boxes the column parser wants;
    running tesseract twice per page (text + tsv) doubled the cost on the real scans for no extra information.
    """
    lines: dict[tuple, list[dict]] = {}
    words: list[dict] = []
    # QUOTE_NONE: OCR text really contains a `"` (e.g. a G1" thread), and the default quotechar made the reader
    # swallow the following rows into one field - 4425 characters arrived as 95 "words" and every total vanished.
    for row in csv.DictReader(io.StringIO(stdout or ""), delimiter="\t", quoting=csv.QUOTE_NONE):
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            left, top = float(row.get("left") or 0), float(row.get("top") or 0)
            width, height = float(row.get("width") or 0), float(row.get("height") or 0)
        except ValueError:
            continue
        if width <= 0 or height <= 0:
            continue
        box = {"text": text, "x0": left, "x1": left + width, "y0": top, "y1": top + height}
        words.append(box)
        key = (row.get("page_num"), row.get("block_num"), row.get("par_num"), row.get("line_num"))
        lines.setdefault(key, []).append(box)
    text = "\n".join(" ".join(w["text"] for w in line) for line in lines.values())
    return text, words


def _run_tesseract(image: str | Path, lang: str, psm: int = PSM, timeout: float = 180,
                   dpi: int | None = None) -> tuple[str, list[dict]]:
    """One Tesseract pass. `dpi` is the resolution the image was rendered at.

    TESSERACT_DPI_V1 (2026-12-04): without it, Tesseract estimates the resolution from the page ("Estimating
    resolution as 452") and on a tight crop of a table that estimate made PSM 4/6 return no words at all, while
    the same crop with `--dpi 400` read every cell. The renderer always knows the dpi; say so.
    """
    cmd = ["tesseract", str(image), "stdout", "-l", lang, "--psm", str(psm)]
    if dpi:
        cmd += ["--dpi", str(int(dpi))]
    done = subprocess.run(cmd + ["tsv"], capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise ScanUnavailable("tesseract failed (%s): %s" % (lang, (done.stderr or "").strip()[:160]))
    return tsv_words(done.stdout or "")


def to_points(words: list[dict], dpi: int = DEFAULT_DPI) -> list[dict]:
    """Tesseract's pixel boxes -> PDF points, so `pdf_columns.parse_words` thresholds mean what they say.

    `parse_words` groups a row with a 3-point vertical tolerance and calls anything within 12 points "the line
    below". At 300 dpi a pixel is 0.24 pt, so unscaled boxes put the label and its amount 6.5 "points" apart and
    every totals block fell into two rows: the page was read, and still reported no totals. Dividing by dpi/72
    restores the geometry the column parser was written against.
    """
    factor = 72.0 / float(dpi or 72)
    return [{"text": w["text"], "x0": w["x0"] * factor, "x1": w["x1"] * factor,
             "y0": w["y0"] * factor, "y1": w["y1"] * factor} for w in words]


def ocr_image(image: str | Path, langs: tuple[str, ...] = DEFAULT_LANGS, psm: int = PSM,
              timeout: float = 180, deadline: float | None = None) -> dict:
    """OCR one page, trying each language until one produces readable text.

    Bosnian first because the corpus is Bosnian; Croatian is nearly the same script with a different training
    set and sometimes reads a badly photographed page better; English is the last resort for German/English
    supplier invoices. The page is only re-OCR'd when the previous language produced almost nothing.

    `deadline` is an absolute `time.monotonic()` value: each attempt gets only the budget that is left, so three
    languages cannot each spend the whole timeout on a page that Tesseract is already struggling with.
    """
    best: dict | None = None
    errors: list[str] = []
    for lang in langs:
        budget = timeout
        if deadline is not None:
            budget = min(timeout, deadline - time.monotonic())
        if budget <= 1.0:
            errors.append("%s: no time left" % lang)
            break
        try:
            text, words = _run_tesseract(image, lang, psm=psm, timeout=budget)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append("%s: %s" % (lang, exc))
            continue
        chars = len("".join(text.split()))
        if best is None or chars > best["chars"]:
            best = {"text": text, "words": words, "lang": lang, "chars": chars}
        if chars >= MIN_CHARS_PER_PAGE:
            return best
    if best is None:
        raise ScanUnavailable("tesseract read nothing: %s" % ("; ".join(errors) or "no language produced output"))
    return best


# ---------------------------------------------------------------- render

RASTERISERS = (
    ("pdftoppm", ["pdftoppm", "-f", "{page}", "-l", "{page}", "-r", "{dpi}", "-gray"]),
    ("pdftocairo", ["pdftocairo", "-f", "{page}", "-l", "{page}", "-r", "{dpi}", "-gray"]),
)


def render_page(source: str | Path, page: int, prefix: str | Path, dpi: int = DEFAULT_DPI,
                timeout: float = 180) -> Path | None:
    """One page as a grayscale image, or None. Gray is enough for Tesseract and a third smaller than colour."""
    base = Path(prefix)
    for name, argv in RASTERISERS:
        if not shutil.which(name):
            continue
        cmd = [part.format(page=page, dpi=dpi) for part in argv]
        cmd += [str(source), str(base)]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            continue
        # pdftoppm writes `prefix-<page>.pgm`; match the exact prefix so page1 does not pick up page10
        made = sorted(p for p in base.parent.glob(base.name + "-*")
                      if p.is_file() and p.stat().st_size > 0)
        if made:
            return made[0]
        if done.returncode != 0 and name == "pdftoppm":
            continue
    return None


# ---------------------------------------------------------------- the scan

def scan(path: str | Path, lang: str = "bos", langs: tuple[str, ...] | None = None, dpi: int = DEFAULT_DPI,
         max_pages: int | None = None, deadline_s: float = DEFAULT_DEADLINE_S,
         _render=render_page, _ocr=ocr_image) -> dict:
    """Render and OCR a scanned PDF, page by page, inside one deadline. Returns text, words and a per-page record.

    `_render` / `_ocr` are seams for the tests: they let a test feed a known page without a scanner.
    """
    source = Path(path)
    if not shutil.which("tesseract"):
        raise ScanUnavailable("tesseract is not installed")
    if not any(shutil.which(name) for name, _ in RASTERISERS):
        raise ScanUnavailable("no rasteriser: pdftoppm and pdftocairo are both missing")
    language_ladder = tuple(langs or ((lang,) + tuple(x for x in DEFAULT_LANGS if x != lang)))
    pages = page_count(source)
    limit = min(pages, max_pages if max_pages is not None else DEFAULT_MAX_PAGES)

    started = time.monotonic()
    texts: list[str] = []
    words_all: list[dict] = []
    per_page: list[dict] = []
    tmp_dir = tempfile.mkdtemp(prefix="gama-scan-")
    truncated = pages > limit
    try:
        for page in range(1, limit + 1):
            remaining = deadline_s - (time.monotonic() - started)
            if remaining <= MIN_PAGE_BUDGET_S:
                truncated = True
                per_page.append({"page": page, "chars": 0, "lang": None, "seconds": 0.0,
                                 "words": 0, "error": "deadline"})
                continue
            page_started = time.monotonic()
            image = _render(source, page, Path(tmp_dir) / ("page%04d" % page), dpi=dpi, timeout=remaining)
            if image is None:
                per_page.append({"page": page, "chars": 0, "lang": None,
                                 "seconds": round(time.monotonic() - page_started, 2),
                                 "words": 0, "error": "render-failed"})
                continue
            try:
                read = _ocr(image, langs=language_ladder, psm=PSM, timeout=remaining,
                            deadline=started + deadline_s)
            except (ScanUnavailable, subprocess.SubprocessError, OSError) as exc:
                # one unreadable page must not throw away the pages that were already read
                per_page.append({"page": page, "chars": 0, "lang": None,
                                 "seconds": round(time.monotonic() - page_started, 2),
                                 "words": 0, "error": "ocr-failed: %s" % str(exc)[:120]})
                continue
            text = read.get("text") or ""
            texts.append(text)
            page_words = to_points(read.get("words") or [], dpi)
            for word in page_words:
                words_all.append(dict(word, page=page))
            per_page.append({"page": page, "chars": len("".join(text.split())),
                             "lang": read.get("lang"), "words": len(page_words),
                             "seconds": round(time.monotonic() - page_started, 2), "error": ""})
    finally:
        # the rendered pages are large (a 300 dpi A4 page is ~1-3 MB); a batch of 60 must not fill /tmp
        shutil.rmtree(tmp_dir, ignore_errors=True)

    duration = round(time.monotonic() - started, 2)
    text = "\n".join(part for part in texts if part.strip())
    chars = len("".join(text.split()))
    return {
        "text": text,
        "chars": chars,
        "read": chars >= MIN_CHARS_PER_PAGE,
        "pages": pages,
        "pages_read": sum(1 for p in per_page if p["chars"] >= MIN_CHARS_PER_PAGE),
        "per_page": per_page,
        "words": words_all,
        "dpi": dpi,
        "langs": list(language_ladder),
        "duration_s": duration,
        "truncated": truncated,
        "tmp_dir": tmp_dir,
        "tmp_cleaned": not Path(tmp_dir).exists(),
    }


def layout_text(pdf_path: str | Path, **kwargs) -> str:
    """The scan as column-aligned text (one line per row), for the item parser.

    `extract_any` reads totals from the word boxes; the line items need the columns back as text. `ocr_layout`
    rebuilds them from the same Tesseract boxes. Scans previously reached `pdf_items` as one flat paragraph, where
    the quantity column sat one space from the description and the row could not prove `qty * price = amount`, so
    almost no scanned invoice produced an item. This is a separate entry point on purpose: `extract()` and
    `scan()` behave exactly as before, and a missing Tesseract is "" here, not an exception.

    LAYOUT_TEXT_V1 (2026-12-05).
    """
    try:
        import ocr_layout

        return ocr_layout.layout_text(pdf_path, **kwargs)
    except Exception:                                           # noqa: BLE001 - no layout is not a crash
        return ""


# ---------------------------------------------------------------- fields

# A German export invoice prints `331,50 €` and Tesseract glues the symbol to the amount. The column parser's money
# token is anchored (`^\d...$`), so one symbol cost four scanned invoices their totals block. Stripping it changes
# no digits: the number that is read is still the number the page shows.
CURRENCY_NOISE = re.compile(r"^[€$£¥]+|[€$£¥]+$")


def _strip_currency(word: dict) -> dict | None:
    text = CURRENCY_NOISE.sub("", word["text"])
    if not text:
        return None
    return dict(word, text=text)


def _has_value(fields: dict) -> bool:
    """True when at least one field was actually read. An all-None dict is 'read nothing', not a reading."""
    return any(value not in (None, "", [], {}) for value in (fields or {}).values())


def _pick(candidates: list[tuple[str, dict]]) -> tuple[dict, str]:
    """The most complete reading: a totals triple beats a lone total, which beats a page with no totals.

    Never merges two pages' numbers into one: a document whose totals are on page 2 and whose net is on page 1
    gets page 2's fields and `unverified` from the gate, not a synthetic triple.
    """
    best, source = {}, "ocr-empty"
    best_score = -1
    for origin, fields in candidates:
        if not _has_value(fields):
            continue
        score = 4 * (fields.get("total") is not None) + 2 * (fields.get("net_total") is not None) \
            + 1 * (fields.get("vat") is not None)
        if score > best_score:
            best, source, best_score = fields, origin, score
    return best, source


def _totals_hint(detail: dict) -> dict:
    """The words `pdf_scan` already read, grouped per page, in the shape `totals_ocr.read_totals` wants."""
    pages: dict[int, list[dict]] = {}
    for word in detail.get("words") or []:
        pages.setdefault(int(word.get("page") or 1), []).append(
            {k: word[k] for k in ("text", "x0", "x1", "y0", "y1")})
    return {"pages": pages}


def _totals_read(path: str | Path, detail: dict) -> dict | None:
    """Ask `totals_ocr` for the totals block, or None when it has nothing it trusts.

    Only called when the page-wide read found no total. The hint is the page-wide words, so this costs one render
    plus a handful of strip reads instead of a second full OCR.
    """
    try:
        import totals_ocr

        return totals_ocr.read_totals(path, hint=_totals_hint(detail))
    except Exception as exc:                                    # noqa: BLE001 - a named reason, never a crash
        detail["totals_ocr_error"] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
        return None


def extract(path: str | Path, lang: str = "bos", **kwargs) -> tuple[dict, str, str, dict]:
    """Fields for a scanned PDF: (fields, text, source, detail). Totals stay None when the page does not show them."""
    import pdf_columns

    detail = scan(path, lang=lang, **kwargs)
    candidates: list[tuple[str, dict]] = []
    by_page: dict[int, list[dict]] = {}
    for word in detail["words"]:
        clean = _strip_currency(word)
        if clean is not None:
            by_page.setdefault(word["page"], []).append(clean)
    for page in sorted(by_page):
        fields, _reason = pdf_columns.parse_words(by_page[page])
        candidates.append(("ocr-columns", fields))

    text_fields: dict = {}
    if detail["text"].strip():
        import ocr_adapter
        text_fields = ocr_adapter.parse(detail["text"])
        candidates.append(("ocr-text", text_fields))

    fields, via = _pick(candidates)
    if not fields:
        detail["reason"] = "ocr-empty" if not detail["chars"] else "no-totals"
        return {}, detail["text"], "ocr-scan", detail

    if fields.get("total") is None:
        # TOTALS_OCR_V1 (2026-12-04): the column parser reads the page but not a bordered totals table: its value
        # row arrives as `| 1665350€ | 06% {| 000e€——{_OEUR_{_— 1,66530€ —`, so eight German export invoices were
        # reported "read, no totals". Re-read just that row, under the labels that were already read, and use it
        # only when net and total were both printed there and the three numbers add up. Everything else stays
        # `unverified`, which is the honest verdict for a page whose totals block did not survive OCR.
        read = _totals_read(path, detail)
        if read is not None:
            detail["totals_ocr"] = {k: read.get(k) for k in ("net", "vat", "total", "rate", "currency",
                                                             "source", "confidence")}
            if read.get("confidence") == "high":
                fields["net_total"] = read["net"]
                fields["total"] = read["total"]
                if read.get("vat") is not None:
                    fields["vat"] = read["vat"]
                if read.get("rate") is not None:
                    fields["vat_rate"] = read["rate"]
                if read.get("currency") and not fields.get("currency"):
                    fields["currency"] = read["currency"]
                detail["via"] = "totals-ocr"
    if fields.get("total") is None:
        # Readable page, no totals block: keep what the page did show (supplier, number, date) and let the gate
        # say `unverified`. Filling net/vat/total here would be inventing the numbers the pilot must count.
        detail["reason"] = "no-totals"
    else:
        detail["reason"] = ""
    detail["via"] = detail.get("via") or via
    detail["totals_found"] = fields.get("total") is not None
    return fields, detail["text"], "ocr-scan", detail


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    from invoice_extract import gate

    stats = text_stats(args[0])
    print("pages:", stats["pages"], "| text chars:", stats["chars"],
          "| text layer:", stats["has_text_layer"])
    fields, text, source, detail = extract(args[0])
    for page in detail["per_page"]:
        print("  page %s: %s chars, lang=%s, %s words, %.2fs %s"
              % (page["page"], page["chars"], page["lang"], page["words"], page["seconds"], page["error"]))
    print("source:", source, "| duration: %.2fs" % detail["duration_s"], "| tmp cleaned:", detail["tmp_cleaned"])
    if not fields:
        print("reason:", detail.get("reason"))
        return 1
    _, problems = gate(dict(fields, items=fields.get("items") or []))
    print("fields:", {k: fields.get(k) for k in ("net_total", "vat", "total", "currency")})
    print("verified:", not problems, problems[:2])
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())

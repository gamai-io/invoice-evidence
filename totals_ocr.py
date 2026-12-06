"""Read the totals block on a scanned page — and only the totals block.

`pdf_scan` reads a scan page by page and hands the words to the column parser, which was written for born-digital
invoices. On the eight German export invoices in the owner's corpus it reads every line and still finds no totals:
the block is a bordered table, and Tesseract, given the whole page, turns its value row into
`| 1665350€ | 06% {| 000e€——{_OEUR_{_— 1,66530€ —`. Cropping that one row and re-reading it gives
`1.665,30 € | 0% | 0,00 € | EUR | 1.665,30 €`.

So this module does the one thing the page-wide pass cannot: find the totals *labels*, re-read the strip of paper
under them, and map every amount to the label it sits under. Three rules keep it from inventing:

- **A number is accepted only in a shape a number is printed in** (`1.665,30`, `1665.30`, `272.350,00`). A token
  whose separators were lost (`1665350`) is not a number this module can read, and is dropped rather than
  guessed — `1.665,30` and `1665350` differ by a factor of a thousand.
- **Nothing is reconstructed.** No `net = total - vat`, no `vat = net * 17%`, no default currency, no default
  rate. A field the page did not print stays `None`.
- **A reading has to add up to be trusted.** `net + vat == total` (and `net * rate == vat` when a rate is printed)
  decides `confidence`; two readings of the same row are compared and only the consistent one is kept.

    python3 totals_ocr.py invoice.pdf      # what it saw, what it chose, and why
"""
from __future__ import annotations

import os
import re
import statistics
import tempfile
import time
from pathlib import Path

# OMP_THREAD_LIMIT_V1 (2026-12-06): the same image took 84 s with the default thread pool and 3.3 s with one
# thread; Tesseract fights itself on a many-core host. One thread is both faster and predictable.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

# The bottom of the page carries the totals block: an invoice puts its table at the foot, above the bank details.
# CROP_BAND_V1 (2026-12-06): measured on 20 real scans, the totals block sits at 39-57 % of the page height,
# so a crop starting at 66 % contained nothing at all. The band starts at 28 % and a full-page retry follows.
BOTTOM_FRACTION = 0.28
# 400 dpi: at 300 the value row's commas closed up (`1.665,30` -> `166530`); 400 is where the German scans first
# came back clean.
DEFAULT_DPI = 400
# A strip is a little taller than one text line so a row is never clipped; the stride makes sure one strip is
# centred on the row even when the label line and the value line differ in height.
STRIP_HEIGHT = 2.6
STRIP_STRIDE = 0.45
STRIP_ROWS = 3.2
# The base pass only has to locate the labels, so it runs on a narrower copy: at 2200 px the 9-10 pt table text is
# still ~35 px tall (below that Tesseract stops reading the amounts) and the pass costs a fraction of the full
# 400 dpi page.
BASE_WIDTH = 2200
# The modes the label pass tries, in order: the one the scans were tuned on, then the two that read a bordered
# table when it does not.
BASE_PSMS = (6, 4, 11)
# The cap that keeps a pathological page from spending the batch's whole budget here. The scan falls back to
# "no totals", which is the honest answer for a page that will not read.
MAX_STRIPS = 20
DEFAULT_DEADLINE_S = 90.0
# A totals block sits on the last page, or on the page before the continuation (real case: Comprag 96353, whose
# totals are on page 1 of 2). Three pages covers both without turning a catalogue into a 60-page OCR job.
MAX_PAGES = 3

# One word, one column. A single word has to be the whole label ("Ukupan" alone is not a total, "BETRAG" names
# two columns), so multi-word labels are left to `PHRASE_PATTERNS` below.
# German export invoices print an English header row above the German one; both are matched.
LABEL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("net", r"netto\s+betrag|netto|net\s+amount|net\s+betrag|netto\s*summe|summe\s+netto|"
            r"ukupan\s+iznos\s+bez\s+pdv|iznos\s+bez\s+pdv|osnovica|neto\s+cijena|neto|"
            r"tax\s+base|subtotal|zwischensumme"),
    ("vat", r"mwst\s+betrag|mwst\.?\s*%|mwst|umsatzsteuer|ust\.?\s*%|ust\.?|vat\s+amount|vat\s*%|vat|"
            r"iznos\s+pdv|pdv|porez"),
    ("total", r"endbetrag|gesamtbetrag|gesamt|total\s+amount|brutto|"
              r"ukupno\s+za\s+uplatu|ukupno\s+za\s+platiti|ukupno\s+za\s+naplatu|za\s+uplatu|za\s+platiti|za\s+naplatu|"
              r"ukupno\s+sa\s+pdv|ukupan\s+iznos|ukupno|total|summe"),
    ("currency", r"wahrung|währung|currency|valuta"),
    ("rate", r"stopa|rate|%"),
)
COMPILED_LABELS = tuple((role, re.compile(pattern, re.IGNORECASE)) for role, pattern in LABEL_PATTERNS)
# Labels made of several words, which OCR hands over as separate words ("NET AMOUNT" arrives as "NET" + "AMOUNT").
# Phrases are matched whole and from the longest down, before single words: "Ukupan iznos bez PDV" is the net
# column, while "TOTAL NET AMOUNT" as a phrase matches no pattern and keeps its "TOTAL" as the total heading.
PHRASE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("net", r"net\s+amount|net\s+betrag|netto\s+betrag|netto\s+summe|ukupan\s+iznos\s+bez\s+pdv|"
            r"iznos\s+bez\s+pdv|neto\s+cijena|tax\s+base"),
    ("total", r"total\s+amount|total\s+net\s+amount|ukupno\s+za\s+uplatu|ukupno\s+za\s+platiti|"
              r"ukupno\s+sa\s+pdv|ukupan\s+iznos|za\s+naplatu|amount\s+due"),
    ("vat", r"vat\s+amount|mwst\s+betrag|iznos\s+pdv|vat\s+%|mwst\s+%"),
    ("currency", r"currenc|wahrung|währung|valuta"),
)
COMPILED_PHRASES = tuple((role, re.compile(pattern, re.IGNORECASE)) for role, pattern in PHRASE_PATTERNS)
# A word that carries a label but is too generic to point at a column on its own: "BETRAG" sits under both
# "NETTO" and "MWST" in the German table, and guessing which one costs a wrong net.
GENERIC = re.compile(r"^(betrag|amount|iznos|summe|wert|value|eur|€)$", re.IGNORECASE)

# `1.665,30` / `272.350,00` / `1,665.30` / `1665,30` / `1665.30`. Two decimals always; three only when a
# thousands group is printed too, so `1.665` (thousand or 1.665?) never enters as a number.
AMOUNT_RE = re.compile(r"^-?(?:\d{1,3}(?:[.,\s]\d{3})+[.,]\d{2,3}|\d+[.,]\d{2})$")
# `0%` / `17%` / `19,00 %` / `0.5%` — printed as a rate, so it is a rate and not an amount of VAT.
RATE_RE = re.compile(r"^-?\d{1,3}(?:[.,]\d{1,2})?%$")
ISO_CURRENCIES = {"EUR", "BAM", "KM", "USD", "GBP", "CHF", "RSD", "HRK"}
CURRENCY_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}
# OCR puts border characters around a cell: `| 1.665,30 € |`, `_—1.665,30€—`. They are page decoration, not
# digits, so they are stripped; no digit is ever removed.
NOISE = re.compile(r"[|_—–~=*:;()\[\]{}\"'`^‚‘’]")
TOL = 0.011
# Two strips read the same printed row at coordinates that differ by a few pixels; anything further apart is a
# different line, and its rate is not this line's rate.
ROW_TOLERANCE = 15.0


class TotalsUnavailable(RuntimeError):
    """The totals region could not be rendered or OCR'd. Different fact from 'read, but no totals printed'."""


# ---------------------------------------------------------------- reading one token

def clean_token(text: str) -> str:
    """Strip the table's border characters and stray spaces from one OCR word. Digits are never touched."""
    return NOISE.sub("", (text or "").replace("\u00a0", " ")).strip()


def amount_value(text: str) -> float | None:
    """A printed amount as a float, or None when the token is not printed in a shape this module can read.

    None is a real answer: `1665350` (the same amount with its separators lost) must not become 1665350.0 or
    1665.30. The caller drops it and the gate sees a missing field — honest — instead of a wrong number.
    """
    token = clean_token(text).rstrip("€$£").strip()
    if not AMOUNT_RE.match(token):
        return None
    body = token.lstrip("-")
    negative = token.startswith("-")
    if "," in body and "." in body:
        if body.rfind(",") > body.rfind("."):     # 1.665,30
            body = body.replace(".", "").replace(" ", "").replace(",", ".")
        else:                                      # 1,665.30
            body = body.replace(",", "").replace(" ", "")
    elif "," in body:
        body = body.replace(" ", "").replace(",", ".")
    else:
        body = body.replace(" ", "")
    try:
        value = float(body)
    except ValueError:
        return None
    return -value if negative else value


def rate_value(text: str) -> float | None:
    """`17%` -> 0.17. A rate is a fraction, the same shape the gate's `vat_rate` uses.

    Next to a percent sign OCR prints zero as the letter O (`O%`, `o%`) often enough that a 0 % export invoice
    would otherwise be read as "no rate printed" and refused. The substitution only applies to a token that is
    otherwise entirely digits and one separator and ends in `%`, so it can never turn an amount into a rate.
    """
    token = clean_token(text).replace(" ", "").strip(".,;:")
    if not RATE_RE.match(token):
        token = token.replace("O", "0").replace("o", "0")
        if not re.fullmatch(r"\d{1,3}(?:[.,]\d{1,2})?%", token):
            return None
    try:
        return round(float(token.rstrip("%").replace(",", ".")) / 100.0, 6)
    except ValueError:
        return None


def currency_value(text: str) -> str | None:
    """An ISO code the page actually printed, or the symbol it printed. `KM` is BAM, as everywhere else here."""
    token = clean_token(text).upper().rstrip(".")
    if token in ISO_CURRENCIES:
        return "BAM" if token == "KM" else token
    return CURRENCY_SYMBOLS.get(token)


def label_role(text: str) -> str | None:
    """Which column a word names, or None when it names no totals column.

    A single word has to match a label *whole*: "Ukupan" is the first word of "Ukupan iznos bez PDV" and is not
    by itself a total, and letting it through cost the Bosnian totals block its net column. Multi-word labels are
    matched as phrases (`_phrase_role`), which is where "Ukupan iznos bez PDV" and "NET AMOUNT" are read.
    """
    token = clean_token(text).strip(".:;,-")
    if not token or GENERIC.match(token):
        return None
    for role, pattern in COMPILED_LABELS:
        if pattern.fullmatch(token):
            return role
    return None


def _row_rate(row: dict) -> float | None:
    """The single rate printed on a row, or None when it printed none or more than one."""
    rates = {rate_value(word["text"]) for word in row["words"]}
    rates.discard(None)
    return rates.pop() if len(rates) == 1 else None


# ---------------------------------------------------------------- geometry

def _tolerance(words: list[dict]) -> float:
    """Row grouping tolerance: a fraction of the median word height, never below 3 px."""
    heights = [w["y1"] - w["y0"] for w in words]
    return max(3.0, 0.6 * (statistics.median(heights) if heights else 10.0))


def _rows(words: list[dict], tolerance: float) -> list[dict]:
    """Group words into text rows by vertical centre. One row = one line of the page, whatever OCR thought."""
    rows: list[dict] = []
    for word in sorted(words, key=lambda w: (w["y0"] + w["y1"]) / 2.0):
        centre = (word["y0"] + word["y1"]) / 2.0
        for row in rows:
            if abs(row["centre"] - centre) <= tolerance:
                row["words"].append(word)
                row["centre"] = statistics.median((w["y0"] + w["y1"]) / 2.0 for w in row["words"])
                break
        else:
            rows.append({"centre": centre, "words": [word]})
    for row in rows:
        row["words"].sort(key=lambda w: w["x0"])
        heights = [w["y1"] - w["y0"] for w in row["words"]]
        row["height"] = statistics.median(heights) if heights else 0.0
    return sorted(rows, key=lambda r: r["centre"])


def _columns(anchors: list[tuple[str, float]], width: float) -> list[tuple[str | None, float, float, float]]:
    """Turn label words into columns: (role, centre, left edge, right edge).

    Two header rows name the same column in two languages ("TOTAL AMOUNT" / "ENDBETRAG"), and OCR never puts them
    at exactly the same x. Anchors closer than 2 % of the page are therefore one column; the edges are the
    midpoints between neighbouring columns, which is how a printed table divides its cells. That is what makes a
    centred amount find its label even when the label word is short and sits left of centre.
    """
    role_priority = {"net": 0, "vat": 1, "total": 2, "currency": 3, "rate": 4}
    merged: list[list] = []
    for role, centre in sorted(anchors, key=lambda a: a[1]):
        if merged and centre - merged[-1][1] <= max(12.0, 0.02 * width):
            bucket = merged[-1]
            bucket[3].append(role)
            bucket[2].append(centre)
            bucket[1] = statistics.median(bucket[2])
        else:
            merged.append([None, centre, [centre], [role]])
    columns = []
    for _unused, centre, _centres, roles in merged:
        role = sorted(roles, key=lambda r: role_priority.get(r, 9))[0]
        columns.append([role, centre, 0.0, 0.0])
    for index, column in enumerate(columns):
        # inside the table the cells meet at the midpoint between two labels; the outer edges reach no further
        # than half a column, so a footer number far left of the table is not "the net amount"
        if index:
            left = (columns[index - 1][1] + column[1]) / 2.0
        else:
            gap = (columns[1][1] - column[1]) if len(columns) > 1 else 0.0
            left = column[1] - max(60.0, 0.5 * gap)
        if index + 1 < len(columns):
            right = (columns[index + 1][1] + column[1]) / 2.0
        else:
            gap = (column[1] - columns[index - 1][1]) if index else 0.0
            right = column[1] + max(120.0, 0.75 * gap)
        column[2], column[3] = left, right
    return [tuple(c) for c in columns]


def _assign(words: list[dict], anchors: list[tuple[str, float]], width: float = 3000.0) -> dict:
    """Map this row's values onto the columns named by `anchors` (role, x-centre), by x, never by guesswork.

    A value belongs to the column whose printed cell contains it. A value that falls outside the table, or a
    second different amount in a column that already has one, stays `None`: the page was read, the column was not.
    """
    found: dict = {"net": None, "vat": None, "total": None, "rate": None, "currency": None}
    columns = _columns(anchors, width or 3000.0)
    rates: list[float] = []
    moneys: list[tuple[float, float]] = []
    for word in words:
        text = clean_token(word["text"])
        if not text:
            continue
        centre = (word["x0"] + word["x1"]) / 2.0
        rate = rate_value(text)
        if rate is not None:
            rates.append(rate)
            continue
        code = currency_value(text)
        if code is not None:
            if found["currency"] is None and any(role == "currency" and left <= centre <= right
                                                 for role, _c, left, right in columns):
                found["currency"] = code
            continue
        value = amount_value(text)
        if value is not None:
            moneys.append((centre, value))
    if len(set(rates)) == 1:
        found["rate"] = rates[0]
    elif len(set(rates)) > 1:
        found["rate"] = None          # two different rates printed: no arithmetic can be asserted from them
    for centre, value in moneys:
        role = None
        for name, _c, left, right in columns:
            if left <= centre <= right:
                role = name
                break
        if role in (None, "rate", "currency"):
            continue
        if found[role] is None:
            found[role] = value
        elif found[role] != value:
            # two different amounts under one label: which one is the total is exactly the guess this module
            # refuses to make, so the field stays unread
            found[role] = None
    return found


# ---------------------------------------------------------------- the arithmetic that decides trust

def consistent(fields: dict) -> bool | None:
    """Do the printed numbers agree with each other? None when there is nothing to compare."""
    net, vat, total, rate = fields.get("net"), fields.get("vat"), fields.get("total"), fields.get("rate")
    if net is None or total is None:
        return None
    if vat is not None and abs(net + vat - total) > TOL:
        return False
    if rate is not None:
        if abs(rate) < 1e-9 and abs(net - total) > TOL:
            return False
        if rate > 0 and vat is not None and abs(net * rate - vat) > max(0.02, abs(vat) * 0.02):
            return False
    return True


def _rank(fields: dict) -> tuple:
    """Sort key: a consistent reading first, then one that names net and total, then completeness."""
    net, vat, total = (fields.get(k) for k in ("net", "vat", "total"))
    return (
        0 if consistent(fields) else 1,
        0 if (net is not None and total is not None) else 1,
        0 if vat is not None else 1,
        0 if fields.get("rate") is not None else 1,
        0 if fields.get("currency") is not None else 1,
    )


def anchored(roles: set) -> bool:
    """True when the page named both the net and the total column, which is what a totals block is.

    A row of amounts under a single "TOTAL NET AMT." heading (an item table's column, or a page-2 carry-forward
    "Übertrag") also produces a triple that happens to add up. It is not a totals block, and a number read from it
    is not the invoice's total, so it is not called anchored.
    """
    return {"net", "total"} <= set(roles or ())


def confidence(fields: dict, roles: set | None = None) -> str:
    """How much of the reading stands up: `none` whenever a net or a total is missing, whatever else was read."""
    if fields.get("net") is None or fields.get("total") is None:
        return "none"
    if not consistent(fields):
        return "low"
    return "high" if anchored(roles or set()) else "medium"


def accepted(fields: dict, roles: set) -> bool:
    """A reading a caller may act on: both columns named, and the numbers add up."""
    return anchored(roles) and consistent(fields) is True


# ---------------------------------------------------------------- render + OCR

def _render(pdf: str | Path, page: int, dpi: int):
    """One rendered page as a PIL image, or (None, why). Uses the repo's rasteriser ladder, not a new one."""
    import shutil

    import pdf_scan

    tmp = Path(tempfile.mkdtemp(prefix="gama-totals-"))
    try:
        path = pdf_scan.render_page(pdf, page, tmp / "p", dpi=dpi)
        if path is None:
            return None, "render-failed"
        from PIL import Image

        with Image.open(path) as image:
            return image.convert("L").copy(), ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ink_box(image, margin: float = 0.01):
    """The box the printed ink occupies, or None for a blank page.

    Tesseract's layout analysis gives up on a page that is 95 % margin (a synthetic table on a white A4 reads as
    zero words), and pays for every empty pixel on a real one. Trimming the margin before the label pass fixes
    both: the words come back and the pass gets cheaper.
    """
    inverted = image.point(lambda value: 255 - value)
    box = inverted.getbbox()
    if box is None:
        return None
    width, height = image.size
    pad = int(max(width, height) * margin)
    return (max(0, box[0] - pad), max(0, box[1] - pad),
            min(width, box[2] + pad), min(height, box[3] + pad))


def _ocr_words(image, lang: str, psm: int, timeout: float = 60.0,
               dpi: int | None = DEFAULT_DPI) -> tuple[str, list[dict]]:
    """OCR an in-memory image: text plus word boxes, one Tesseract pass, at the dpi it was rendered at."""
    import shutil

    import pdf_scan

    folder = Path(tempfile.mkdtemp(prefix="gama-strip-"))
    try:
        path = folder / "s.png"
        image.save(path)
        return pdf_scan._run_tesseract(path, lang, psm=psm, timeout=timeout, dpi=dpi)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def otsu(image):
    """Otsu threshold: ink and paper split by the page's own histogram.

    The implementation now lives in `preprocess.binarize` (one copy, used by both the strip scan and the optional
    preprocessing chain). Kept here as a name because the existing call sites and tests read `totals_ocr.otsu`.
    """
    from preprocess import binarize

    return binarize(image)


# ---------------------------------------------------------------- parsing a set of rows

def _phrase_role(text: str) -> str | None:
    """The role of a joined label phrase, or None.

    The phrase has to *be* the label, not merely contain it: `search` on "Net amount VAT %" finds "net amount"
    inside and would claim the VAT column for the net, which is how the English table lost its total.
    """
    phrase = " ".join(clean_token(text).split()).strip(".:;,-")
    for role, pattern in COMPILED_PHRASES:
        if pattern.fullmatch(phrase):
            return role
    return None


def _labels_in(rows: list[dict]) -> list[tuple[dict, list[tuple[str, float]]]]:
    """Rows that name totals columns, with their (role, x-centre) anchors.

    Phrases are read before single words and from the longest down: "Ukupan iznos bez PDV" is the net column, and
    reading its first two words as "Ukupan iznos" (total) instead cost the Bosnian table its net. A phrase that
    matched claims its words, so the bare "PDV" inside it does not also become a VAT column.
    """
    out = []
    for row in rows:
        words = row["words"]
        anchors: list[tuple[str, float]] = []
        claimed: set[int] = set()
        for size in (4, 3, 2):
            for index in range(len(words) - size + 1):
                span = range(index, index + size)
                if any(position in claimed for position in span):
                    continue
                role = _phrase_role(" ".join(words[position]["text"] for position in span))
                if role:
                    anchors.append((role, (words[index]["x0"] + words[index + size - 1]["x1"]) / 2.0))
                    claimed.update(span)
        for index, word in enumerate(words):
            if index in claimed:
                continue
            role = label_role(word["text"])
            if role:
                anchors.append((role, (word["x0"] + word["x1"]) / 2.0))
        if anchors:
            out.append((row, anchors))
    return out


def _candidates_from(rows: list[dict], width: float = 3000.0) -> list[tuple[dict, set, float]]:
    """One candidate per row that printed amounts, anchored by its own labels or by the labels above it."""
    out: list[tuple[dict, set, float]] = []
    labelled = _labels_in(rows)
    for row in rows:
        if not any(amount_value(word["text"]) is not None for word in row["words"]):
            continue
        anchors = [a for label_row, row_anchors in labelled if label_row is row for a in row_anchors]
        for label_row, row_anchors in labelled:
            if label_row is row:
                continue
            gap = row["centre"] - label_row["centre"]
            if 0 < gap <= 4.0 * max(row["height"], label_row["height"], 1.0):
                anchors = anchors + row_anchors
        if not anchors:
            continue                     # a row of numbers with no label anywhere is not a totals block
        fields = _assign(row["words"], anchors, width)
        if fields["net"] is None and fields["total"] is None:
            continue
        if fields["rate"] is None:
            # the rate is often printed in the label cell ("PDV 17%" over the amount), not beside the amount
            for label_row, _anchors in labelled:
                gap = row["centre"] - label_row["centre"]
                if 0 < gap <= 4.0 * max(row["height"], label_row["height"], 1.0):
                    rate = _row_rate(label_row)
                    if rate is not None:
                        fields["rate"] = rate
                        break
        out.append((fields, {role for role, _centre in anchors}, row["centre"]))
    return out


def _strip_rows(image, top: float, line_height: float, lanes: tuple[str, ...],
                deadline: float, trace: list, dpi: int | None = DEFAULT_DPI,
                psm: int = 7) -> list[list[dict]]:
    """Re-read thin horizontal strips under the label row; one word list per strip.

    This is the step the page-wide pass cannot do: a value row inside a bordered table is read correctly only
    when it arrives alone. Strips overlap, so one of them always lands on the row — and each strip is kept apart,
    because the same cell read by two strips gives `1.665,30` and `665.30`, and gluing those words into one row
    would look like two different totals in one column.
    """
    out: list[list[dict]] = []
    height = max(12, int(STRIP_HEIGHT * line_height))
    stride = max(6, int(STRIP_STRIDE * line_height))
    width = image.width
    margin = int(width * 0.01)
    start = max(0, int(top))
    bottom = min(image.height, start + int(STRIP_ROWS * max(line_height, 1)))
    used = 0
    for y in range(start, bottom, stride):
        if used >= MAX_STRIPS or time.monotonic() > deadline:
            trace.append("strip budget reached")
            break
        strip = image.crop((margin, y, width - margin, min(image.height, y + height)))
        best: list[dict] | None = None
        for lang in lanes:
            try:
                _text, strip_words = _ocr_words(strip, lang, psm=psm,
                                                timeout=max(5.0, deadline - time.monotonic()), dpi=dpi)
            except Exception:                          # noqa: BLE001 - one bad strip is not a failure
                continue
            if best is None or len(strip_words) > len(best):
                best = strip_words
        used += 1
        if not best:
            continue
        out.append([{"text": word["text"], "x0": word["x0"] + margin, "x1": word["x1"] + margin,
                     "y0": word["y0"] + y, "y1": word["y1"] + y} for word in best])
    trace.append("strips: %d" % used)
    return out


def _read_region(image, langs: tuple[str, ...], deadline: float, trace: list,
                 hint_words: list[dict] | None = None, base_image=None,
                 base_scale: float = 1.0, base_offset: tuple[float, float] = (0.0, 0.0),
                 dpi: int | None = DEFAULT_DPI,
                 force_strips: bool = False,
                 base_psms: tuple[int, ...] = BASE_PSMS,
                 second_strips: bool = False) -> tuple[list[tuple[dict, set, float]],
                                                       list[tuple[dict, set, float]],
                                                       list[tuple[dict, set, float]]]:
    """Everything this image can say about the totals block: its own rows first, then the strip scan.

    Returns `(base, strips)`: the readings from the label/page pass and the readings from the thin-strip pass kept
    apart. `consensus` compares the two, so it can never compare a reading with itself.

    `base_image` / `base_scale` let the label-finding pass run on a narrower copy of `image` while the strips are
    still cut from the full-resolution page: a label's position only has to be found, an amount has to be read.
    `force_strips` skips the early exit that normally saves the strip pass when the base pass already read a
    balanced block; consensus needs that second reading even when the first one looks complete.
    """
    base: list[tuple[dict, set, float]] = []
    strips: list[tuple[dict, set, float]] = []
    second: list[tuple[dict, set, float]] = []
    rows: list[dict] | None = None
    found_candidates: list[tuple[dict, set, float]] | None = None
    if hint_words:
        # the page was already read by `pdf_scan`: its words carry the label positions, so no second page-wide
        # OCR is needed here — only the strips that the page-wide pass read badly
        words = list(hint_words)
        trace.append("hint: %d words" % len(words))
    else:
        read = None
        base_crop = base_image if base_image is not None else image
        base_dpi = None if dpi is None else max(60, int(dpi / max(base_scale, 1e-6)))
        # PSM 6 is the mode the scans were tuned on, but it is not always the one that reads a table: on a clean
        # crop it can return only the label row while PSM 4 returns the labels *and* the amounts under them. The
        # modes are tried until one produces an amount under a label; the best attempt is kept if none does.
        for lang in langs:
            for psm in base_psms:
                try:
                    text, found = _ocr_words(base_crop, lang, psm=psm,
                                             timeout=max(5.0, deadline - time.monotonic()), dpi=base_dpi)
                except Exception as exc:                # noqa: BLE001 - try the next mode / language
                    trace.append("%s psm%d failed: %s" % (lang, psm, str(exc)[:60]))
                    continue
                scaled = [{**word, "x0": word["x0"] * base_scale + base_offset[0],
                           "x1": word["x1"] * base_scale + base_offset[0],
                           "y0": word["y0"] * base_scale + base_offset[1],
                           "y1": word["y1"] * base_scale + base_offset[1]} for word in found]
                attempt_rows = _rows(scaled, _tolerance(scaled))
                attempt = _candidates_from(attempt_rows, image.width)
                score = (sum(1 for f, _r, _y in attempt if f.get("total") is not None),
                         len(attempt), len("".join((text or "").split())))
                if read is None or score > read[0]:
                    read = (score, lang, psm, scaled, attempt_rows, attempt)
                if score[0]:
                    break
            if read is not None and read[0][0]:
                break
        if read is None:
            return base, strips, second
        _score, lang, _psm, words, rows, found_candidates = read
        trace.append("%s psm%d: %d words, %d candidates" % (lang, _psm, len(words), len(found_candidates)))
        base = list(found_candidates)
    if not words:
        return base, strips, second
    if rows is None:
        rows = _rows(words, _tolerance(words))
        trace.append("%d rows" % len(rows))
    if found_candidates is None:
        found_candidates = _candidates_from(rows, image.width)
        base = list(found_candidates)

    labelled = _labels_in(rows)
    if not labelled:
        return base, strips, second
    # the labels were read, the amounts next to them were not (or were read without the printed rate): re-read
    # the strip under each label row
    if not force_strips and any(accepted(f, roles) and f.get("rate") is not None for f, roles, _y in base):
        return base, strips, second
    anchors = [a for _row, row_anchors in labelled for a in row_anchors]
    for row, _row_anchors in labelled[:2]:
        line_height = max(8.0, row["height"])
        for psm, bucket in ((7, strips), (6, second)) if second_strips else ((7, strips),):
            for strip_words in _strip_rows(image, row["centre"] + 0.4 * line_height, line_height, ("eng",),
                                           deadline, trace, dpi, psm=psm):
                for strip_row in _rows(strip_words, max(6.0, 0.55 * line_height)):
                    if not any(amount_value(w["text"]) is not None for w in strip_row["words"]):
                        continue
                    fields = _assign(strip_row["words"], anchors, image.width)
                    if fields["net"] is None and fields["total"] is None:
                        continue
                    bucket.append((fields, {role for role, _centre in anchors}, strip_row["centre"]))
    return base, strips, second


def _key(fields: dict) -> tuple:
    """A candidate's identity for voting: the five numbers, nothing else."""
    return tuple(fields.get(name) for name in ("net", "vat", "total", "rate", "currency"))


def _choose(candidates: list[tuple[dict, set, float]]) -> tuple[dict, set, float] | None:
    """The reading to trust: the best-ranked one, and among equals the one most strips agreed on.

    Several strips read the same row; glueing their words together would look like two different totals in one
    column. Keeping them apart and voting means a single bad strip that happens to fall on a consistent triple
    cannot outvote the reading the other strips produced.
    """
    if not candidates:
        return None
    votes: dict[tuple, int] = {}
    for fields, _roles, _y in candidates:
        votes[_key(fields)] = votes.get(_key(fields), 0) + 1
    return min(candidates, key=lambda item: (0 if accepted(item[0], item[1]) else 1,
                                             _rank(item[0]), -votes[_key(item[0])],
                                             0 if anchored(item[1]) else 1))


def _settle(chosen: dict, candidates: list[tuple[dict, set, float]], y: float | None = None) -> dict:
    """Fill a field that one strip missed from what the other strips read of the same row.

    Strips overlap, so the rate cell of the German table is read as `0%` by some windows and destroyed by others.
    Only rows whose net and total are exactly the chosen ones are consulted, and the field is filled only when one
    value holds a strict majority — a tie means the cell was not read, and it stays `None`.
    """
    out = dict(chosen)
    same = [fields for fields, _roles, row_y in candidates
            if y is None or abs(row_y - y) <= ROW_TOLERANCE]
    for key in ("vat", "rate", "currency"):
        if out.get(key) is not None:
            continue
        votes: dict = {}
        for fields in same:
            value = fields.get(key)
            if value is not None:
                votes[value] = votes.get(value, 0) + 1
        if not votes:
            continue
        best, count = max(votes.items(), key=lambda item: item[1])
        if count > sum(votes.values()) - count:
            out[key] = best
    return out


def _brief(choice: tuple[dict, set, float] | None) -> dict | None:
    """The five numbers of one reading, for the trace — no geometry, no role set."""
    if choice is None:
        return None
    return {key: choice[0].get(key) for key in ("net", "vat", "total", "rate", "currency")}


def readings_agree(first: tuple[dict, set, float] | None,
                   second: tuple[dict, set, float] | None) -> bool:
    """Two independent readings of the totals row that print the same net and total.

    The rule is deliberately narrow: only the two numbers the invoice is about have to match. `vat` is often
    missing from one strip and present in the other, and a missing rate is not a disagreement about the money.
    A missing net or total is not agreement either — two blanks are not a reading.
    """
    if first is None or second is None:
        return False
    a, b = first[0], second[0]
    if any(a.get(key) is None or b.get(key) is None for key in ("net", "total")):
        return False
    return abs(a["net"] - b["net"]) <= 0.005 and abs(a["total"] - b["total"]) <= 0.005


def read_totals(pdf_path: str | Path, dpi: int = DEFAULT_DPI, langs: tuple[str, ...] = ("bos", "eng"),
                deadline_s: float = DEFAULT_DEADLINE_S, max_pages: int = MAX_PAGES,
                hint: dict | None = None, preprocess: bool = False, consensus: bool = False,
                _render=_render) -> dict:
    """Read the totals block of a scanned invoice.

    `hint` is what the caller already read from this document: `{"pages": {page: [word, ...]}}` where the words are
    word boxes in PDF points, the shape `pdf_scan` produces. With a hint the page-wide OCR is skipped and only the
    strips are read — the same result, several seconds cheaper.

    `preprocess` runs the page region through `preprocess.pipeline` (deskew, 3x3 median, LANCZOS 1.5x, Otsu) before
    any OCR. It is off by default: the flag costs time, and a caller that does not ask for it must see exactly the
    pixels the scanner produced.

    `consensus` reads the value row twice — once as PSM 7 thin strips (the mode the strip scan was built on), once
    as the same strips at PSM 6 — and only reports a value when both print the same `net` and `total`. A
    disagreement returns `confidence: none` and no numbers; it never picks whichever reading looks better. The
    strips share their geometry, so the two readings differ only in how Tesseract segments the same paper.

    Returns `{net, vat, total, rate, currency, source, confidence}`. Every field the page did not print is
    `None`; `confidence` is `none` whenever net or total is missing, so a caller can never mistake a partial read
    for a totals block.
    """
    import pdf_scan

    trace: list[str] = []
    started = time.monotonic()
    deadline = started + max(1.0, deadline_s)
    result = {"net": None, "vat": None, "total": None, "rate": None, "currency": None,
              "source": "", "confidence": "none"}
    path = Path(pdf_path)
    if not path.exists():
        return dict(result, source="missing-file", trace=trace, seconds=0.0)
    try:
        pages = pdf_scan.page_count(path)
    except Exception:                                       # noqa: BLE001 - unreadable PDF, no totals
        pages = 1
    pages_hint = (hint or {}).get("pages") or ({int(hint["page"]): hint.get("words") or []}
                                              if (hint or {}).get("page") else {})
    if pages_hint:
        order = sorted(pages_hint, reverse=True)[:max_pages]
    else:
        order = [pages] + [p for p in range(pages - 1, 0, -1)][:max_pages - 1]

    candidates: list[tuple[dict, set, float]] = []
    base_candidates: list[tuple[dict, set, float]] = []
    strip_candidates: list[tuple[dict, set, float]] = []
    second_candidates: list[tuple[dict, set, float]] = []
    chosen_source = ""
    for page in order:
        if time.monotonic() > deadline:
            trace.append("deadline before page %d" % page)
            break
        image, why = _render(path, page, dpi)
        if image is None:
            trace.append("page %d: %s" % (page, why))
            continue
        factor = dpi / 72.0
        regions = [("bottom", int(image.height * BOTTOM_FRACTION), image.height)]
        if not hint:
            regions.append(("page", 0, image.height))
        for name, top, bottom in regions:
            if time.monotonic() > deadline:
                break
            crop = image.crop((0, top, image.width, bottom))
            prep_scale = 1.0
            if preprocess:
                try:
                    from preprocess import pipeline

                    crop, prep_scale = pipeline(crop, factor=1.5)
                except Exception as exc:                     # noqa: BLE001 - preprocessing is an aid, not a gate
                    trace.append("page %d %s: preprocess failed: %s" % (page, name, str(exc)[:60]))
                    prep_scale = 1.0
                    crop = image.crop((0, top, image.width, bottom))
            hint_words = None
            if pages_hint.get(page):
                hint_words = []
                for word in pages_hint.get(page) or []:
                    y0 = word["y0"] * factor - top
                    if -5 <= y0 <= crop.height:
                        hint_words.append({"text": word["text"], "x0": word["x0"] * factor,
                                           "x1": word["x1"] * factor, "y0": y0,
                                           "y1": word["y1"] * factor - top})
                if prep_scale != 1.0:
                    hint_words = [{**word, "x0": word["x0"] * prep_scale, "x1": word["x1"] * prep_scale,
                                   "y0": word["y0"] * prep_scale, "y1": word["y1"] * prep_scale}
                                  for word in hint_words]
                trace.append("hint page %d: %d words in the %s" % (page, len(hint_words), name))
                if not hint_words:
                    continue
            scale = 1.0
            base_image = None
            offset = (0.0, 0.0)
            if not hint_words:
                box = ink_box(crop)
                if box is None:
                    trace.append("page %d %s: blank" % (page, name))
                    continue
                from PIL import Image

                base_image = crop.crop(box)
                offset = (float(box[0]), float(box[1]))
                if base_image.width > BASE_WIDTH:
                    scale = base_image.width / float(BASE_WIDTH)
                    base_image = base_image.resize((BASE_WIDTH, max(1, int(base_image.height / scale))),
                                                   Image.LANCZOS)
            found_base, found_strips, found_second = _read_region(
                crop, langs, deadline, trace, hint_words=hint_words,
                base_image=base_image, base_scale=scale, base_offset=offset,
                dpi=None if dpi is None else int(round(dpi * prep_scale)),
                force_strips=consensus, second_strips=consensus)
            found = found_base + found_strips
            base_candidates += found_base
            strip_candidates += found_strips
            second_candidates += found_second
            trace.append("page %d %s: %d base + %d psm7-strip + %d psm6-strip candidates"
                         % (page, name, len(found_base), len(found_strips), len(found_second)))
            candidates += found
            if found:
                chosen_source = chosen_source or "page %d %s" % (page, name)
            if any(accepted(f, roles) for f, roles, _y in found):
                break
        # a binary copy separates ink from a grey table line that the raw scan leaves joined
        if not preprocess and not any(accepted(f, roles) for f, roles, _y in candidates):
            try:
                binary = otsu(image.crop((0, int(image.height * BOTTOM_FRACTION), image.width, image.height)))
            except Exception:                                # noqa: BLE001 - no PIL: no binarisation
                binary = None
            if binary is not None:
                found_base, found_strips, found_second = _read_region(
                    binary, langs, deadline, trace, force_strips=consensus, second_strips=consensus)
                base_candidates += found_base
                strip_candidates += found_strips
                second_candidates += found_second
                found = found_base + found_strips
                if found:
                    candidates += found
                    chosen_source = chosen_source or "page %d bottom-otsu" % page
        if any(accepted(f, roles) for f, roles, _y in candidates):
            break

    if consensus:
        strip_reading = _choose(strip_candidates)
        second_reading = _choose(second_candidates)
        result["consensus"] = {"strip_psm7": _brief(strip_reading), "strip_psm6": _brief(second_reading)}
        trace.append("consensus: psm7=%r psm6=%r" % (result["consensus"]["strip_psm7"],
                                                     result["consensus"]["strip_psm6"]))
        if not readings_agree(strip_reading, second_reading):
            # two readings that disagree are not a reading. No "better one" is picked, no number is kept.
            trace.append("consensus: disagreement -> confidence none")
            result["source"] = "consensus-mismatch"
            result["trace"] = trace
            result["seconds"] = round(time.monotonic() - started, 2)
            return result
        trace.append("consensus: both readings print the same net and total")
        # report only a candidate that prints the pair both readings agreed on; a third strip row that happens
        # to add up must not replace the two-reading result
        agreed_net, agreed_total = strip_reading[0]["net"], strip_reading[0]["total"]
        candidates = [item for item in candidates
                      if item[0].get("net") is not None and item[0].get("total") is not None
                      and abs(item[0]["net"] - agreed_net) <= 0.005
                      and abs(item[0]["total"] - agreed_total) <= 0.005]

    chosen = _choose(candidates)
    if chosen is not None:
        best, roles, row_y = chosen
        if anchored(roles) and consistent(best):
            settled = _settle(best, candidates, row_y)
            # a settled rate that no longer balances the row is worse than a missing rate
            if consistent(settled):
                best = settled
        result.update({k: best[k] for k in ("net", "vat", "total", "rate", "currency")})
        result["confidence"] = confidence(best, roles)
        result["roles"] = sorted(roles)
        result["source"] = chosen_source or "strip"
    result["trace"] = trace
    result["seconds"] = round(time.monotonic() - started, 2)
    return result


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    out = read_totals(args[0])
    for line in out.get("trace") or []:
        print(" ", line)
    print("fields:", {k: out.get(k) for k in ("net", "vat", "total", "rate", "currency")})
    print("confidence:", out["confidence"], "| source:", out["source"], "| %.2fs" % out["seconds"])
    return 0 if out["confidence"] != "none" else 1


if __name__ == "__main__":
    raise SystemExit(main())

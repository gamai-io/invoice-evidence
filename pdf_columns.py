"""Column-aware reading of a PDF text layer: the label is on the left, its amount is on the same row, further right.

The plain text layer loses the columns: `PDV %` is followed on the next line by item rows, so the first number after
the label belongs to somebody else (measured on a real invoice: `2,80` instead of `142,80`). `pdftotext -bbox-layout`
gives every word a position, so a label can be paired with the number that sits on **its own row**, in the column to
its right.

    fields, source = read_pdf(path)     # source in {"pdf-columns", "pdf-text", "ocr"}

Rules, each one because a real invoice broke the simpler version:

- **every page is read**, not just the first: a totals block printed on page 2 used to be invisible, and the gate
  then summed page 1's items and called the result `verified` (ALL_PAGES_V1, 2026-12-05);
- a row is a set of words whose vertical centres overlap;
- a label row's amount is the first money-shaped word to its right on that row, or, if the label is alone, the
  money word with the smallest horizontal distance in the nearest row below within 12 points;
- when two money words compete, the one in the column whose x-range is shared by most numbers on the page wins
  (the amount column), not the leftmost;
- when several pages carry a totals block and the values **disagree**, that is not a choice to make: the document
  is reported as `conflicting-totals` and the gate must refuse it (never pick one page's numbers);
- three decimals (`982.830`) are read as thousands **only** when the same document also prints four-digit groups;
  otherwise the last separator is decimal.

BOUNDED_CANDIDATES_V1 (2026-12-05): the old identity search was O(net x vat x total) over every money word, so a
single huge page (1400 repeating labelled rows) spent 107 s in `parse_words` and a 30 KB file timed out a batch
worker. Candidate values are now de-duplicated and the total list is searched with `bisect`, which makes the same
page finish in well under a second without changing which triple wins.
"""
from __future__ import annotations

import company
import re
import subprocess
import xml.etree.ElementTree as ET
from bisect import bisect_left
from pathlib import Path

# MONEY_4DP_V1 (2026-12-04): Serbian/Bosnian ERP exports print unit prices and totals with four decimals
# ("165.0000", "28.0500"); the 2-3 decimal pattern rejected every such row, so eleven real invoices looked
# like they had no totals at all.
MONEY = re.compile(r"^-?\d{1,3}(?:[.,]\d{3})*[.,]\d{2,4}$|^-?\d+[.,]\d{2,4}$")
# Labels are not stable across suppliers: on one real invoice "Ukupno 840,00" is the *net* and "Za platiti
# 982,83" is the total; on another "Ukupno" is the total. So each row contributes candidates, and the arithmetic
# identity net + vat = total decides which candidate is which.
NET_LABEL = re.compile(r"iznos\s+bez\s+pdv|ukupan\s+iznos\s+bez\s+pdv|neto(?:\s+iznos)?|osnovica|tax\s+base|net\s+amount", re.I)
VAT_LABEL = re.compile(r"\bpdv\b(?!\s*broj)|\bvat\b|porez", re.I)
TOTAL_LABEL = re.compile(r"za\s+(uplatu|platiti|pla\u0107anje|naplatu)|sa\s+pdv|ukupno(?!\s*(bez|pdv))|total|amount\s+due", re.I)

# BOUNDED_CANDIDATES_V1: a real invoice names a handful of totals lines, but a pathological page can print the same
# label on every row. Beyond this many *distinct* values per list the arithmetic search is capped (keeping the last
# values, where a totals block sits) so one file cannot pin a CPU. The cap is far above any real document.
MAX_CANDIDATES = 1000

XHTML = "{http://www.w3.org/1999/xhtml}"


def _words(path: Path) -> list[dict]:
    """Every word on every page, with a 1-based `page` number.

    ALL_PAGES_V1 (2026-12-05): this used to pass `-f 1 -l 1`, so a totals block on page 2 did not exist for the
    reader. The gate then summed page 1's items and returned `verified` with numbers the paper never printed.
    """
    done = subprocess.run(["pdftotext", "-bbox-layout", str(path), "-"],
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0 or "<word" not in done.stdout:
        return []
    root = ET.fromstring(done.stdout)
    out: list[dict] = []

    def take(word: ET.Element, page: int) -> None:
        try:
            text = (word.text or "").strip()
            if text:
                out.append({"text": text,
                            "x0": float(word.get("xMin", 0)), "x1": float(word.get("xMax", 0)),
                            "y0": float(word.get("yMin", 0)), "y1": float(word.get("yMax", 0)),
                            "page": page})
        except (TypeError, ValueError):
            return

    pages = list(root.iter(XHTML + "page"))
    if pages:
        for number, page in enumerate(pages, 1):
            for word in page.iter(XHTML + "word"):
                take(word, number)
    else:                                   # a poppler build without <page> wrappers: one page is the honest reading
        for word in root.iter(XHTML + "word"):
            take(word, 1)
    return out


def _rows(words: list[dict], tolerance: float = 3.0) -> list[list[dict]]:
    """Group words into rows by vertical centre.

    Sorted grouping is O(n log n); the previous "scan every existing row for each word" was O(n x rows), which on a
    page with thousands of rows did more work than the arithmetic it fed.
    """
    rows: list[list[dict]] = []
    current: list[dict] = []
    centre0 = 0.0
    for word in sorted(words, key=lambda w: (w["y0"], w["x0"])):
        centre = (word["y0"] + word["y1"]) / 2
        if current and abs(centre - centre0) <= tolerance:
            current.append(word)
        else:
            if current:
                rows.append(current)
            current = [word]
            centre0 = centre
    if current:
        rows.append(current)
    for row in rows:
        row.sort(key=lambda w: w["x0"])
    return rows


def _money_column(rows: list[list[dict]]) -> tuple[float, float] | None:
    """The x-range where most money words start: the column amounts are printed in."""
    buckets: dict[int, int] = {}
    for row in rows:
        for word in row:
            if MONEY.match(word["text"]):
                buckets[int(word["x0"] // 10)] = buckets.get(int(word["x0"] // 10), 0) + 1
    if not buckets:
        return None
    best = max(buckets, key=lambda key: buckets[key])
    return best * 10, best * 10 + 60


def _decimals_policy(rows: list[list[dict]]) -> str:
    """'thousands' when the page groups digits in fours (1.234.567), else 'decimal' for the last separator."""
    for row in rows:
        for word in row:
            if re.fullmatch(r"\d{1,3}(?:[.,]\d{3}){2,}", word["text"]):
                return "thousands"
    return "decimal"


def _values(text: str, policy: str) -> list[float]:
    """Every plausible reading of one money token.

    A token with three decimals (`982.830`) is genuinely ambiguous: it is 982.83 with a stray digit, or 982,830
    written with a dot group separator. The page policy picks the likely one, but the caller also gets the other
    reading so the arithmetic identity (net + vat = total) can decide - that is the only evidence the document
    itself provides, and it is stronger than a layout heuristic.
    """
    primary = _value(text, policy)
    if primary is None:
        return []
    body = text.replace(" ", "")
    if "," in body and "." in body:
        return [primary]
    sep = "," if "," in body else ("." if "." in body else "")
    if not sep:
        return [primary]
    tail = body.rsplit(sep, 1)[1]
    if len(tail) != 3 or body.count(sep) != 1:
        return [primary]
    digits = body.replace(sep, "")
    alt = float(digits) if digits.isdigit() else None
    return [primary] if alt is None or abs(alt - primary) < 1e-9 else [primary, alt]


def _value(text: str, policy: str) -> float | None:
    """One printed amount -> float, for the conventions real invoices mix.

    The four-decimal case is the one that cost eleven documents: `503.3700` was read as 5033700 because a
    four-digit tail was neither "two decimals" nor "three digits of thousands", so the separator was simply
    dropped. A tail of 2-4 digits with a short integer part is a decimal tail.
    """
    body = str(text).strip().replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    if not body:
        return None
    negative = body.startswith("-")
    body = body.lstrip("+-")
    if "," in body and "." in body:
        if body.rfind(",") > body.rfind("."):
            body = body.replace(".", "").replace(",", ".")     # 1.234,56
        else:
            body = body.replace(",", "")                        # 1,234.56
    else:
        sep = "," if "," in body else ("." if "." in body else "")
        if sep:
            head, tail = body.rsplit(sep, 1)
            head_digits = head.replace(sep, "")
            if len(tail) == 3 and (head.count(sep) >= 1 or policy == "thousands"):
                body = body.replace(sep, "")                    # 1.234.567 or 1.234 (policy)
            elif len(tail) in (2, 3, 4) and head_digits.isdigit() and len(head_digits) <= 6:
                body = head_digits + "." + tail                 # 503.3700 -> 503.37, 2,961.0000 -> 2961.00
            else:
                body = body.replace(sep, "")
    try:
        value = float(body)
    except ValueError:
        return None
    return -value if negative else value


def _unique(values: list[float]) -> list[float]:
    """Drop repeated amounts while keeping the printed order.

    The cubic search used to walk the same `100.00` 2800 times on a page that printed it 1400 times. Arithmetic is
    unchanged: a value that appears twice is the same candidate as the value that appears once.
    """
    seen: set[float] = set()
    out: list[float] = []
    for value in values:
        key = round(value, 4)
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def _bound(values: list[float]) -> list[float]:
    """Keep the search bounded; the last values are where a totals block is printed."""
    return values if len(values) <= MAX_CANDIDATES else values[-MAX_CANDIDATES:]


def _closest_triple(net_c: list[float], vat_c: list[float], total_c: list[float],
                    tolerance: float = 0.11) -> tuple[float, float, float] | None:
    """The (net, vat, total) whose `net + vat` is closest to the printed total.

    BOUNDED_CANDIDATES_V1: de-duplicate, sort the totals and `bisect` the expected total instead of comparing every
    pair against every total. Same winner, O(net x vat x log(total)) instead of O(net x vat x total).
    """
    nets, vats, totals = _bound(_unique(net_c)), _bound(_unique(vat_c)), _bound(_unique(total_c))
    if not nets or not vats or not totals:
        return None
    ordered = sorted(totals)
    last = len(ordered) - 1
    best: tuple[float, float, float] | None = None
    best_error = tolerance
    for net in nets:
        for vat in vats:
            target = net + vat
            index = bisect_left(ordered, target)
            for position in (index - 1, index):
                if 0 <= position <= last:
                    error = abs(target - ordered[position])
                    if error < best_error:
                        best, best_error = (net, vat, ordered[position]), error
    return best


def _same_totals(left: dict, right: dict, tolerance: float = 0.005) -> bool:
    for key in ("net_total", "vat", "total"):
        a, b = left.get(key), right.get(key)
        if a is None or b is None:
            if a is not b:
                return False
        elif abs(a - b) > tolerance:
            return False
    return True


def _conflict_fields(readings: list[dict]) -> dict:
    """A gate input built only from printed values, chosen so the arithmetic cannot pass.

    No page's block is adopted: we take one printed net, one printed VAT and one printed total from the conflicting
    pages and pick the combination whose `net + vat` is *not* the total. The gate then refuses the document. The
    flag says why. Returning an empty dict instead would let the caller fall through to the page-1 text reader and
    verify one page while the other page contradicts it.
    """
    nets = _bound(_unique([f["net_total"] for f in readings if f.get("net_total") is not None]))
    vats = _bound(_unique([f["vat"] for f in readings if f.get("vat") is not None]))
    totals = _bound(_unique([f["total"] for f in readings if f.get("total") is not None]))
    for net in nets:
        for vat in vats:
            for total in totals:
                if abs((net + vat) - total) > 0.05:
                    return {"net_total": net, "vat": vat, "total": total, "totals_conflict": True}
    # only a lone total on several pages: there is no net/vat pair to contradict, so carry no numbers at all
    return {"totals_conflict": True}


IDENTITY_KEYS = ("supplier", "invoice_no", "date", "currency")


def _identity(pages: list[dict]) -> dict:
    """Fields that sit in the letterhead: the first page that prints one wins.

    A totals block on page 2 must not cost the invoice number from page 1. TOTALS come from the page that prints
    them; identity fields are merged across the pages in page order, which is what "read the whole document" means.
    """
    merged: dict = {"supplier": None, "invoice_no": None, "date": None, "currency": None, "items": []}
    for fields in pages:
        for key in IDENTITY_KEYS:
            if merged[key] is None and fields.get(key) not in (None, "", []):
                merged[key] = fields[key]
    return merged


def read_pdf(path: str | Path, direction: str = "auto") -> tuple[dict, str]:
    """Read every page; the totals block may be on any of them.

    When more than one page prints a totals block, identical blocks are the same reading (a continuation page that
    repeats the header). Blocks that **disagree** are not a choice: no page is adopted, and the returned numbers are
    a printed net/vat/total combination that cannot add up, tagged `totals_conflict`, so the gate refuses it.
    """
    path = Path(path)
    words = _words(path)
    if not words:
        return {}, "no-text-layer"
    by_page: dict[int, list[dict]] = {}
    for word in words:
        by_page.setdefault(int(word.get("page") or 1), []).append(word)
    if len(by_page) <= 1:
        return parse_words(words, direction)

    pages: list[dict] = []
    for page in sorted(by_page):
        fields, _reason = parse_words(by_page[page], direction)
        pages.append(fields)
    readings = [fields for fields in pages if fields.get("total") is not None]
    if not readings:
        # no page printed a totals block: the same `no-totals` the single-page reader returns, no invention
        return {}, "no-totals"

    def completeness(fields: dict) -> int:
        return sum(fields.get(key) is not None for key in ("net_total", "vat", "total"))

    top = max(completeness(fields) for fields in readings)
    best = [fields for fields in readings if completeness(fields) == top]
    for other in best[1:]:
        if not _same_totals(best[0], other):
            # CONFLICTING_TOTALS_V1: two pages say different things. Picking one would put a number on the
            # document that the other page contradicts; the caller must see an unverified document instead.
            merged = _identity(pages)
            merged.update(_conflict_fields(best))
            return merged, "conflicting-totals"
    merged = _identity(pages)
    merged.update({key: best[0].get(key) for key in ("net_total", "vat", "total")})
    return merged, "pdf-columns"


def parse_words(words: list[dict], direction: str = "auto") -> tuple[dict, str]:
    """The same logic as `read_pdf`, over one page of words that came from anywhere (text layer or OCR boxes)."""
    if not words:
        return {}, "no-text-layer"
    rows = _rows(words)
    policy = _decimals_policy(rows)
    column = _money_column(rows)
    net_c: list[float] = []
    vat_c: list[float] = []
    total_c: list[float] = []

    def amounts(row: list[dict]) -> list[float]:
        out: list[float] = []
        for word in row:
            if MONEY.match(word["text"]):
                out.extend(_values(word["text"], policy))
        return out

    for index, row in enumerate(rows):
        text = " ".join(word["text"] for word in row)
        values = amounts(row)
        if not values and index + 1 < len(rows):
            values = amounts(rows[index + 1])          # value printed on the line below the label
        if not values:
            continue
        # LABEL_PRECEDENCE_V1 (2026-12-04): the three label sets overlapped on real invoices - "Ukupan iznos
        # bez PDV" matched NET ("iznos bez pdv"), VAT ("pdv") and TOTAL ("ukupan iznos") at once, so the net row
        # polluted the vat and total candidate lists and the identity picked 60+60=60. One row is one kind of
        # line, decided in this order: net, then total ("sa PDV"), then VAT.
        low = text.lower()
        if NET_LABEL.search(text):
            net_c.extend(values)
        elif TOTAL_LABEL.search(text):
            total_c.extend(values)
        elif VAT_LABEL.search(text) and "stopa" not in low:
            vat_c.extend(values)

    labeled_net = list(net_c)                  # the net rows the page actually labelled, before widening
    # UKUPAN_IZNOS_NET_V1 (2026-12-03): some layouts print the net as "Ukupan iznos" and the total as "Ukupno",
    # so with no explicit net label the total candidates are also net candidates and the identity decides. It
    # only widens the search - a triple still has to satisfy net + vat = total.
    for _value_candidate in total_c:          # widen, do not replace: "Ukupno" may already be a net candidate
        if _value_candidate not in net_c:
            net_c.append(_value_candidate)
    # arithmetic identity: pick the triple whose net + vat equals the total
    if any(value > 0 for value in vat_c):
        vat_c = [value for value in vat_c if value > 0]   # a zero from an item row is not the VAT line
    best = _closest_triple(net_c, vat_c, total_c)
    found: dict[str, float] = {}
    if best:
        found = {"net_total": best[0], "vat": best[1], "total": best[2]}
    elif labeled_net and vat_c and total_c:
        # PRINTED_TRIPLE_V1 (2026-12-05): all three lines are printed but they do not add up (bad_p2: 2000 + 340
        # vs a printed 9999). The old code returned the lone total, the caller fell through to the OCR path, and
        # the gate summed the items and said `verified`. Hand the printed numbers to the gate and let it refuse.
        closest = _closest_triple(labeled_net, vat_c, total_c, tolerance=float("inf"))
        if closest:
            found = {"net_total": closest[0], "vat": closest[1], "total": closest[2],
                     "totals_inconsistent": True}
    elif total_c and vat_c:
        # DERIVE_TRIPLE_V1 (2026-12-04): the net label is often absent while the VAT and the total are printed.
        # Pick the VAT candidate for which (total - vat) is a positive net and vat is 17% of it; that is the same
        # identity the gate enforces, applied one step earlier so the document is not refused for a missing label.
        for total in total_c:
            for vat in vat_c:
                net = round(total - vat, 2)
                if net > 0 and abs(vat - net * 0.17) <= 0.05:
                    found = {"net_total": net, "vat": vat, "total": total, "net_derived": True}
                    break
            if found:
                break
        if not found:
            found = {"total": total_c[-1]}
    elif total_c:
        found = {"total": total_c[-1]}

    if not found:
        # NO_TOTALS_V1 (2026-12-04): a delivery note, a handwritten list or a page carrying several invoices has
        # a text layer and the word "PDV", but no totals block. Saying "no totals block" is a different fact from
        # "the parser failed", and the pilot's numbers must not mix the two.
        return {}, "no-totals"

    text_all = "\n".join(" ".join(word["text"] for word in row) for row in rows)
    # INVOICE_NO_V1 (2026-12-05): the label and its value must sit on the same row, and the value must contain a
    # digit. The old pattern searched the whole page and happily took the first word of the next line, which put
    # "Usora" and "74260" into the invoice-number column of twelve verified documents - and duplicates key on it.
    invoice_no = _invoice_no(rows)
    date = re.search(r"(?:Datum|Date)[^0-9]{0,10}(\d{2})[./](\d{2})[./](\d{4})", text_all, re.I)
    currency = re.search(r"(?:Valuta|Currency)[^A-Za-z]{0,30}([A-Z]{3})|\b(BAM|KM|EUR|USD|GBP|CHF)\b", text_all)
    code = None
    if currency:
        raw = (currency.group(1) or currency.group(2) or "").upper()
        code = {"KM": "BAM"}.get(raw, raw)
    supplier = _supplier(rows, direction)

    fields = {
        "supplier": supplier,
        "invoice_no": invoice_no,
        "date": "%s-%s-%s" % (date.group(3), date.group(2), date.group(1)) if date else None,
        "currency": code,
        "items": [],
        "net_total": found.get("net_total"),
        "vat": found.get("vat"),
        "total": found.get("total"),
    }
    return fields, "pdf-columns"


def _invoice_no(rows) -> str | None:
    """The invoice number as printed, or None when the page does not state one unambiguously.

    INVOICE_NO_V1 (2026-12-05): the label and its value must sit on the same row and the value must contain a
    digit. A generic "broj" is a column header in most item tables, so specific labels are tried first.
    INVOICE_NO_V2 (2026-12-05): a 12+ digit run with no separator is a barcode printed on every invoice of that
    supplier, not a document number; it is refused. Short values are preferred, then long values that carry a
    separator ("23/300999"), and two different answers still mean None - a wrong key hides a double payment.
    """
    value = r"((?=[A-Z0-9/.-]*\d)[A-Z0-9][A-Z0-9/.-]{3,23})"
    specific = re.compile(
        r"(?:Broj\s+(?:ra[cč]una|fakture)|Faktura\s*(?:br\.?|broj)|Ra[cč]un\s*(?:br\.?|broj)"
        r"|Invoice\s*(?:No\.?|Number|#)|Rechnungs?\s*(?:Nr\.?|Nummer))\s*[:#]?\s*" + value,
        re.I,
    )
    generic = re.compile(r"\b(?:Broj|Nr\.?|No\.?|Invoice)\s*[:#]\s*" + value, re.I)
    # Many local invoices print the number in the title, not behind a label: "RAČUN-OTPREMNICA 211-21".
    title = re.compile(
        r"\b(?:ra[cč]un(?:\s*-\s*otpremnica)?|faktura|predra[cč]un|otpremnica|invoice)\b[^\d]{0,12}" + value,
        re.I,
    )

    def _class(candidate: str) -> int:
        # "Račun od 12.05.2022" is a date, not a number
        if re.fullmatch(r"\d{1,2}[.]\d{1,2}[.]\d{2,4}", candidate):
            return 9
        if len(candidate) <= 11 and not re.fullmatch(r"\d{12,}", candidate):
            return 0                     # a short, ordinary number
        if re.search(r"[/-]", candidate):
            return 1                     # long but structured: 23/300999, 512-26
        return 9                         # a bare long digit run: barcode

    for pattern in (specific, title, generic):
        candidates: list[tuple[int, int, str]] = []
        for index, row in enumerate(rows):
            match = pattern.search(" ".join(word["text"] for word in row))
            if match:
                candidates.append((_class(match.group(1)), index, match.group(1)))
        usable = [(cls, index, text) for cls, index, text in candidates if cls < 9]
        if not usable:
            continue
        best_class = min(cls for cls, _index, _text in usable)
        values = {text for cls, _index, text in usable if cls == best_class}
        if len(values) == 1:
            return values.pop()
        if len(values) > 1:
            return None
    return None


SUPPLIER_LEGAL = re.compile(r"\b(doo|d\.?o\.?o\.?|dd|d\.?d\.?|obrt|j\.?d\.?o\.?o\.?|s\.?p\.?|d\.?n\.?o\.?o\.?|gmbh|ag|inc|llc|ltd)\b", re.I)
BUYER_LABEL = re.compile(r"\b(kupac|primaoc|naru[cč]ilac|za kupca|buyer|bill\s*to|customer)\b", re.I)
NOT_A_NAME = re.compile(r"\b(datum|rok\s*pla[cć]anja|pla[cć]anje|dospije[cć]e|valuta|iznos|ra[cč]un\s*br|telefon|fax|e-?mail|www|iban|žiro|ziro)\b", re.I)


def _supplier(rows, direction: str = "auto") -> str | None:
    """The seller's name, not the buyer's.

    SUPPLIER_V1 (2026-12-05): taking the first non-money word of the first row returned the city ("Žabljak") or a
    column header. The seller is a row that carries a legal form, is short enough to be a name, is not a label
    row ("Datum izdavanja ... Rok plaćanja") and is not behind a buyer label; the highest such row wins.
    """
    if direction in ("incoming", "outgoing"):
        directed = supplier_from_rows(rows, direction)
        if directed:
            return directed

    candidates: list[tuple[int, str]] = []
    for index, row in enumerate(rows):
        text = " ".join(word["text"] for word in row).strip()
        text = re.sub(r"\s{2,}", " ", text)
        if not (4 <= len(text) <= 70):
            continue
        if BUYER_LABEL.search(text) or NOT_A_NAME.search(text):
            continue
        if not SUPPLIER_LEGAL.search(text):
            continue
        candidates.append((index, text))
    if candidates:
        return min(candidates, key=lambda item: item[0])[1]
    return next((row[0]["text"] for row in rows if row and len(row[0]["text"]) > 3
                 and not MONEY.match(row[0]["text"])), None)


# ---------------------------------------------------------------------------------------------------------------
# DIRECTION_V1 (2026-12-05): on a purchase invoice the seller is the other party, on a sale it is us. Choosing
# between two equally prominent headers is only possible when the caller says which side we are on.

_NAME_LEGAL = re.compile(r"^(doo|d\.?o\.?o\.?|dd|d\.?d\.?|obrt|gmbh|ag|inc|llc|ltd|j\.?d\.?o\.?o\.?|s\.?p\.?)$", re.I)
_NAME_NOISE = re.compile(
    r"^(datum|rok|pla[cć]anje|valuta|iznos|kupac|primaoc|buyer|bill|to|ra[cč]un|broj|br\.?|tel\.?|fax|"
    r"e-?mail|www|iban|ziro|žiro|pdv|mb|jib|id|strana|page|konto|partner)$", re.I)


def _name_spans(tokens: list[str]) -> list[str]:
    """Names built around a legal form: up to five words before 'd.o.o.' that are not labels or numbers."""
    found: list[str] = []
    for index, token in enumerate(tokens):
        bare = token.strip(".,:;")
        if not _NAME_LEGAL.match(bare):
            continue
        span: list[str] = []
        for back in range(index - 1, max(-1, index - 6), -1):
            word = tokens[back].strip(".,:;")
            if not word or _NAME_NOISE.match(word) or re.search(r"^\d", word):
                break
            span.insert(0, word)
        if span and len(" ".join(span)) >= 3:
            found.append(" ".join(span) + " " + bare)
    return found


def _choose_name(spans: list[str], direction: str) -> tuple[str, str]:
    """(name, how) using the own-company list; how is own | other | none."""
    if direction == "outgoing":
        own = [name for name in spans if company.is_own(name)]
        return (own[0], "own") if own else ("", "none")
    if direction == "incoming":
        other = [name for name in spans if not company.is_own(name)]
        return (other[0], "other") if other else ("", "none")
    return ("", "auto")


def supplier_from_rows(rows, direction: str = "auto") -> str:
    spans: list[str] = []
    for row in rows:
        spans.extend(_name_spans([word["text"] for word in row]))
    chosen, how = _choose_name(spans, direction)
    return chosen if how in ("own", "other") else ""


def supplier_from_text(text: str, direction: str = "auto") -> str:
    """Same rule on ordinary text (a scan's OCR output), line by line."""
    spans: list[str] = []
    for line in str(text or "").splitlines():
        spans.extend(_name_spans(line.split()))
    chosen, how = _choose_name(spans, direction)
    return chosen if how in ("own", "other") else ""

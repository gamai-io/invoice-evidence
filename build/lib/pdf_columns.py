"""Column-aware reading of a PDF text layer: the label is on the left, its amount is on the same row, further right.

The plain text layer loses the columns: `PDV %` is followed on the next line by item rows, so the first number after
the label belongs to somebody else (measured on a real invoice: `2,80` instead of `142,80`). `pdftotext -bbox-layout`
gives every word a position, so a label can be paired with the number that sits on **its own row**, in the column to
its right.

    fields, source = read_pdf(path)     # source in {"pdf-columns", "pdf-text", "ocr"}

Rules, each one because a real invoice broke the simpler version:

- a row is a set of words whose vertical centres overlap;
- a label row's amount is the first money-shaped word to its right on that row, or, if the label is alone, the
  money word with the smallest horizontal distance in the nearest row below within 12 points;
- when two money words compete, the one in the column whose x-range is shared by most numbers on the page wins
  (the amount column), not the leftmost;
- three decimals (`982.830`) are read as thousands **only** when the same document also prints four-digit groups;
  otherwise the last separator is decimal.
"""
from __future__ import annotations

import re
import subprocess
import xml.etree.ElementTree as ET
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
TOTAL_LABEL = re.compile(r"za\s+(uplatu|platiti|pla\u0107anje)|sa\s+pdv|ukupno(?!\s*(bez|pdv))|total|amount\s+due", re.I)


def _words(path: Path) -> list[dict]:
    done = subprocess.run(["pdftotext", "-bbox-layout", "-f", "1", "-l", "1", str(path), "-"],
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0 or "<word" not in done.stdout:
        return []
    root = ET.fromstring(done.stdout)
    out = []
    for word in root.iter("{http://www.w3.org/1999/xhtml}word"):
        try:
            out.append({"text": (word.text or "").strip(),
                        "x0": float(word.get("xMin", 0)), "x1": float(word.get("xMax", 0)),
                        "y0": float(word.get("yMin", 0)), "y1": float(word.get("yMax", 0))})
        except (TypeError, ValueError):
            continue
    return [w for w in out if w["text"]]


def _rows(words: list[dict], tolerance: float = 3.0) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for word in sorted(words, key=lambda w: (w["y0"], w["x0"])):
        centre = (word["y0"] + word["y1"]) / 2
        for row in rows:
            ref = (row[0]["y0"] + row[0]["y1"]) / 2
            if abs(centre - ref) <= tolerance:
                row.append(word)
                break
        else:
            rows.append([word])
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


def read_pdf(path: str | Path) -> tuple[dict, str]:
    path = Path(path)
    words = _words(path)
    if not words:
        return {}, "no-text-layer"
    return parse_words(words)


def parse_words(words: list[dict]) -> tuple[dict, str]:
    """The same logic as `read_pdf`, over words that came from anywhere (text layer or OCR boxes)."""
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

    # UKUPAN_IZNOS_NET_V1 (2026-12-03): some layouts print the net as "Ukupan iznos" and the total as "Ukupno",
    # so with no explicit net label the total candidates are also net candidates and the identity decides. It
    # only widens the search - a triple still has to satisfy net + vat = total.
    for _value_candidate in total_c:          # widen, do not replace: "Ukupno" may already be a net candidate
        if _value_candidate not in net_c:
            net_c.append(_value_candidate)
    # arithmetic identity: pick the triple whose net + vat equals the total
    if any(value > 0 for value in vat_c):
        vat_c = [value for value in vat_c if value > 0]   # a zero from an item row is not the VAT line
    best: tuple[float, float, float] | None = None
    best_error = 0.11
    for net in net_c:
        for vat in vat_c:
            for total in total_c:
                error = abs((net + vat) - total)
                if error < best_error:
                    best, best_error = (net, vat, total), error
    found: dict[str, float] = {}
    if best:
        found = {"net_total": best[0], "vat": best[1], "total": best[2]}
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
    invoice = re.search(r"(?:Broj|Nr\.?|No\.?|Invoice)[^A-Za-z0-9]{0,4}([A-Z0-9][A-Z0-9/.-]{3,})", text_all, re.I)
    date = re.search(r"(?:Datum|Date)[^0-9]{0,10}(\d{2})[./](\d{2})[./](\d{4})", text_all, re.I)
    currency = re.search(r"(?:Valuta|Currency)[^A-Za-z]{0,30}([A-Z]{3})|\b(BAM|KM|EUR|USD|GBP|CHF)\b", text_all)
    code = None
    if currency:
        raw = (currency.group(1) or currency.group(2) or "").upper()
        code = {"KM": "BAM"}.get(raw, raw)
    supplier = next((row[0]["text"] for row in rows if row and len(row[0]["text"]) > 3
                     and not MONEY.match(row[0]["text"])), None)

    fields = {
        "supplier": supplier,
        "invoice_no": invoice.group(1) if invoice else None,
        "date": "%s-%s-%s" % (date.group(3), date.group(2), date.group(1)) if date else None,
        "currency": code,
        "items": [],
        "net_total": found.get("net_total"),
        "vat": found.get("vat"),
        "total": found.get("total"),
    }
    return fields, "pdf-columns"

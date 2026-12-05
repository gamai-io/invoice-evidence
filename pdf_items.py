"""Line items from a PDF's own text layer, with the document's arithmetic as the only judge.

`pdf_columns` reads the totals; it deliberately returns no items, so the batch CSV had one header row per invoice and
four empty item cells. This module adds the missing half, but only where the printed row proves itself:

    row = qty, unit price, line amount      and      qty * price == amount

The layout is taken from `pdftotext -layout`, because that is the cheapest exact view a digital invoice offers and it
keeps the columns. A row is accepted only when its trailing numeric block starts with a quantity and a price and
contains an amount that matches `qty * price` within `max(0.02, 1%)`. Discounts are accepted only when the discount
itself is printed and the three printed numbers agree (`qty * price - discount == amount`); a row that merely looks
discounted is refused. Currencies are read from `$`/`€`/`KM`/`USD`/`EUR` markers, and a document that prints two
different currencies in its item rows contributes nothing, because a mixed ledger cannot be summed.

Reconciliation is separate and conservative: `extract()` compares the sum of the accepted rows with the net the
gate already found on the document. If the sum is not within 1% of that net, `items_reconcile` is false and the
confidence drops; the rows are still returned so a human can look, but the batch writer will not put them in the CSV.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

# The money reader is shared with the totals parser - one definition of what a printed amount is.
from pdf_columns import MONEY, _value

# A token that is a number at all (quantity may be printed as "1", money as "1.00"). Dates are excluded because
# "15.09.2021" is also a run of digits with separators and must never be read as an amount.
NUMBER = re.compile(r"^-?\d+(?:[.,]\d+)*$")
PERCENT = re.compile(r"^\d{1,3}(?:[.,]\d{1,2})?$")
DATE = re.compile(r"^\d{1,2}[.,]\d{1,2}[.,]\d{2,4}$")

# CURRENCY_V1 (2026-12-04): the dollar receipt printed "$120.00" in every money column and the old reader saw a
# non-number, so an otherwise perfect row (1 x 120 = 120) produced nothing. Symbols and ISO codes are stripped from
# the token before the number is read; the code is only used to detect a document that mixes currencies.
CURRENCY_SYMBOLS = (("US$", "USD"), ("$", "USD"), ("€", "EUR"), ("£", "GBP"))
CURRENCY_CODES = {"KM": "BAM", "BAM": "BAM", "EUR": "EUR", "USD": "USD", "RSD": "RSD", "HRK": "HRK",
                  "KN": "HRK", "GBP": "GBP", "CHF": "CHF"}
_CODE_RX = re.compile(r"(KM|BAM|EUR|USD|RSD|HRK|KN|GBP|CHF)", re.IGNORECASE)

# What may sit inside the numeric tail besides numbers: currency labels, a percent sign.
TAIL_WORDS = {"KM", "BAM", "EUR", "KN", "USD", "RSD", "HRK", "GBP", "CHF", "%", "$", "€", "£", "US$"}

# Unit columns are letters and must not be mistaken for the start of the numeric block ("KOM 1,00 ...").
UNIT_WORDS = {"kom", "kos", "kg", "m", "mm", "l", "lit", "sat", "h", "m2", "m3", "pcs", "st"}

# Header words: a fallback description is not allowed to come from the table header or the totals block.
HEADER_WORDS = ("naziv", "količina", "kolicina", "cijena", "iznos", "pdv", "red", "broj", "šifra", "sifra",
                "opis", "jm", "jed", "rabat", "popust", "vrijednost", "stopa", "ukupno", "ukupan", "prodajna",
                "cassa", "sconto", "discount")

# A discount column may be spelled many ways. The header is only a hint: the printed numbers must still agree.
DISCOUNT_HINT = re.compile(r"(?i)\b(rabat|popust|diskont|discount|cassa|sconto|skonto)\b")

# A gross row is only read when the document itself says the amount column carries VAT. The 17% is the BiH rate the
# gate applies; a row is accepted only if the printed gross is qty*price*1.17 and the resulting net reconciles.
GROSS_HINT = re.compile(r"(?i)sa\s+pdv|s\s+pdv|uklju[cč]en\w*\s+pdv|incl\.?\s*vat|including\s+vat|\bbruto\b")
VAT_RATE = 1.17


def _text(pdf_path: str | Path) -> str:
    """All pages as layout text. Empty when there is no text layer or no poppler - never an exception."""
    if not shutil.which("pdftotext"):
        return ""
    try:
        done = subprocess.run(["pdftotext", "-layout", str(pdf_path), "-"], check=False, capture_output=True,
                              text=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _decimal_policy(text: str) -> str:
    """'thousands' when the document groups digits in fours ("1.234.567"), else last separator is decimal."""
    return "thousands" if re.search(r"\d{1,3}(?:[.,]\d{3}){2,}", text) else "decimal"


def _split_currency(token: str) -> tuple[str, str | None]:
    """('120,00', 'USD') for '$120.00' / '120,00 KM' / 'EUR 15'. Unknown marker -> (token, None)."""
    body = token.strip()
    currency: str | None = None
    for symbol, code in CURRENCY_SYMBOLS:
        if body.startswith(symbol):
            body, currency = body[len(symbol):], code
            break
        if body.endswith(symbol):
            body, currency = body[:-len(symbol)], code
            break
    if currency is None:
        prefix = _CODE_RX.match(body)
        if prefix and prefix.end() < len(body) and (body[prefix.end()].isdigit() or body[prefix.end()] in "-+"):
            currency, body = CURRENCY_CODES[prefix.group(1).upper()], body[prefix.end():]
        else:
            suffix = _CODE_RX.search(body)
            if suffix and suffix.start() > 0 and body[suffix.start() - 1].isdigit():
                currency, body = CURRENCY_CODES[suffix.group(1).upper()], body[:suffix.start()]
    return body.strip(), currency


def _currency_of(token: str) -> str | None:
    """The currency named by a token, either glued to the number or standing as its own column."""
    body, currency = _split_currency(token)
    if currency:
        return currency
    return CURRENCY_CODES.get(body.strip().upper()) or None


def _number(token: str, policy: str = "decimal") -> float | None:
    """One token -> float, or None when it is not a number (a unit, a date, a label)."""
    body, _ = _split_currency(token)
    body = body.strip().rstrip("%").strip()
    if not body or not NUMBER.match(body) or DATE.match(body):
        return None
    return _value(body, policy)


def _is_money(token: str) -> bool:
    body, _ = _split_currency(token)
    return bool(MONEY.match(body.strip().rstrip("%")))


def _tokenize(line: str) -> list[tuple[str, int, int]]:
    """(token, spaces before it, absolute start). The gap is layout evidence: a description's own trailing number
    is one space away from its word, the quantity column starts after a wide gap."""
    out: list[tuple[str, int, int]] = []
    previous_end = 0
    for match in re.finditer(r"\S+", line):
        out.append((match.group(0), match.start() - previous_end, match.start()))
        previous_end = match.end()
    return out


def _tail_index(tokens: list[tuple[str, int, int]]) -> int:
    """Index where the trailing run of numbers and currency words begins.

    This is the raw suffix: it says nothing about whether the first number is a column or a description word,
    which is what `_tail_split` decides. The two-line reader needs the suffix alone, to keep a row's printed text
    and put the rest of its cells after it.
    """
    cut = len(tokens)
    while cut > 0:
        token = tokens[cut - 1][0]
        if _number(token) is not None or token.strip().upper() in TAIL_WORDS:
            cut -= 1
        else:
            break
    return cut


def _tail_split(tokens: list[tuple[str, int, int]]) -> tuple[list[str], list[str], int]:
    """(leading text, trailing numeric block). The tail is the longest suffix of numbers/currency words.

    A numeric token glued by a single space to a non-unit word is part of the description ("Compressor 5"), not
    the quantity column; it is dropped from the front of the tail while another number follows, so the column that
    starts after the wide gap is the one that count.

    ROW_START_V1 (2026-12-05): on a scan, a row whose description wrapped prints as `1  1.542,45 €  1.542,45 €` —
    the quantity starts the line, so there is no word before it and the trim above ate it as "a description
    number". The first number of a line that has no leading text is a column, never a description word.
    """
    cut = _tail_index(tokens)
    while cut and cut < len(tokens) - 2:
        token, gap, _ = tokens[cut]
        previous = tokens[cut - 1][0].lower().strip(".")
        if _number(token) is not None and gap < 2 and previous not in UNIT_WORDS and _number(previous) is None:
            cut += 1                                     # description number, not a column
        else:
            break
    return [word for word, _, _ in tokens[:cut]], [word for word, _, _ in tokens[cut:]], cut


def _numeric_line(tokens: list[tuple[str, int, int]]) -> bool:
    """True when the line carries nothing but numbers and currency words.

    That is the second half of a row whose cells wrapped onto the next printed line (`32,50 €  195,00 €` under a
    line that ended with the quantity). Anything with a real word in it is text, and text is never glued to the
    row above by this reader.
    """
    return bool(tokens) and all(_number(token) is not None or token.strip().upper() in TAIL_WORDS
                                for token, _gap, _start in tokens)


def _clean_name(leading: list[str]) -> str:
    """Drop the row number, the article code and the trailing unit column from the text before the numbers.

    Conservative by design: when a token cannot be classified it stays in the description. A slightly noisy name is
    harmless; a wrong quantity or amount is not.
    """
    words = list(leading)
    while words and not re.search(r"[A-Za-zÀ-ž]", words[0]) and NUMBER.match(words[0].rstrip(".")):
        words.pop(0)                                     # "1" / "1." row number
    if len(words) > 1 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./-]{2,}", words[0]) and any(c.isdigit() for c in words[0]):
        words.pop(0)                                     # article code: 206994 / GH-40 / 24c828
    while words and words[-1].lower().strip(".") in UNIT_WORDS:
        words.pop()
    return " ".join(words).strip(" -|")


def _fallback_name(previous: list[str] | None) -> str:
    """The description when the item row itself carries none (some exports print it on the line above).

    NAME_ABOVE_V1 (2026-12-05): the line above an item is often its own print line - "7001 10110031
    SYSTEM-50-COMFORT" with the numbers on the next line. The old rule refused any line that started with a
    number, so six scanned rows reached the CSV with an empty description while their name sat one line up. The
    line is cleaned the same way `_clean_name` cleans a row (row number and article code dropped); what remains
    must still be text, not the table header and not a number.
    """
    if not previous:
        return ""
    line = _clean_name(previous)
    low = line.lower()
    if len(line) < 3 or not re.search(r"[A-Za-zÀ-ž]", line):
        return ""
    if _number(line.split()[0]) is not None or any(word in low for word in HEADER_WORDS):
        return ""
    return line


def _percent(token: str) -> float | None:
    """A discount-rate token read as a rate: "3,0" -> 3.0, "17%" -> 17.0, "0" -> 0.0. Money is not a rate."""
    body, _ = _split_currency(token)
    body = body.strip().rstrip("%").strip()
    if not PERCENT.match(body):
        return None
    return float(body.replace(",", "."))


def _discount_nets(base: float, numbers: list[tuple[int, float, float, bool, str]], hinted: bool) -> list[float]:
    """Nets that the row's own printed numbers prove, given `base = qty * price`.

    Three shapes, each requiring the discount itself to be printed - no rate is assumed from a caption alone:
      * a percent column before a money amount: `p% x base == discount`. The rate is read from its own token
        ("3,0" is 3 %, not the 30 a thousands reader would make of it) and must not itself be a money token;
      * a negative signed amount: `base - |amount|`;
      * under a printed discount header, an earlier discount column and a later net column that add up to `base`.
        Column order is the document's own, so the earlier of the two numbers is the discount.
    """
    tolerance = max(0.02, 0.01 * abs(base))
    nets: list[float] = []
    for position, value, absolute, is_money, token in numbers:
        rate = None if is_money else _percent(token)
        if rate is not None and 0 < rate <= 100:
            discount = base * rate / 100.0
            for later_position, _, later_absolute, later_is_money, _ in numbers:
                if later_position > position and later_is_money and later_absolute > 0 \
                        and abs(discount - later_absolute) <= max(0.02, 0.01 * abs(discount)):
                    nets.append(round(base - later_absolute, 2))
        if value < 0 and absolute > 0:                      # the discount is printed with a minus sign
            nets.append(round(base - absolute, 2))
    if hinted:
        for first in range(len(numbers)):
            for second in range(first + 1, len(numbers)):
                left, right = numbers[first][2], numbers[second][2]
                if left <= 0 or right <= 0 or abs(left - right) < 0.02:
                    continue
                if abs(base - left - right) <= tolerance:
                    nets.append(round(right, 2))
    return nets


def _item_from_line(tokens: list[tuple[str, int, int]], previous: list[str] | None,
                    policy: str = "decimal", discount_hint: bool = False,
                    gross: bool = False) -> dict | None:
    """One accepted line item, or None. Acceptance is the arithmetic identity, nothing else.

    `gross=True` is only used by the second-chance pass in `extract()`: the amount column is printed with VAT, so
    the row's own net is `qty * price` and is accepted only if the document's net later reconciles with it.
    """
    leading, tail, cut = _tail_split(tokens)
    desc_x = next((start for token, _, start in tokens[:cut] if re.search(r"[A-Za-zÀ-ž]", token)),
                  tokens[0][2] if tokens else 0)
    numbers: list[tuple[int, float, float, bool, str]] = []
    currencies = {code for code in (_currency_of(token) for token in tail) if code}
    for position, token in enumerate(tail):
        value = _number(token, policy)
        if value is not None:
            numbers.append((position, value, abs(value), _is_money(token), token))
    if len(numbers) < 3:
        return None

    qty = numbers[0][1]
    _, price, price_abs, price_is_money, _ = numbers[1]
    if not price_is_money or qty <= 0 or price_abs <= 0:
        return None
    price = price_abs
    base = qty * price
    tolerance = max(0.02, 0.01 * abs(base))
    amounts = [(value, absolute) for _, value, absolute, is_money, _ in numbers[2:] if is_money and absolute > 0]

    if gross:
        # The amount column includes VAT; the net the row proves is qty * price, and the printed gross must be
        # exactly base * 1.17 within 1%. A row that does not show that is not this shape and is refused.
        for value, absolute in amounts:
            if abs(base * VAT_RATE - absolute) <= max(0.02, 0.01 * absolute):
                return _row(leading, previous, qty, price, round(base, 2), currencies, desc_x)
        return None

    candidates: list[float] = [absolute for _, absolute in amounts if abs(base - absolute) <= tolerance]
    if not candidates:
        for net in _discount_nets(base, numbers[1:], discount_hint):
            for _, absolute in amounts:
                if abs(net - absolute) <= tolerance:
                    candidates.append(absolute)
                    break
    if not candidates:
        return None
    # Two different amounts that both answer the arithmetic mean the columns cannot be told apart here; refusing is
    # cheaper than picking the wrong one.
    if max(candidates) - min(candidates) > 0.02:
        return None
    return _row(leading, previous, qty, price, round(candidates[0], 2), currencies, desc_x)


def _row(leading: list[str], previous: list[str] | None, qty: float, price: float, total: float,
         currencies: set[str], desc_x: int) -> dict:
    return {
        "code": "",
        "name": _clean_name(leading) or _fallback_name(previous),
        "qty": round(qty, 4),
        "unit_price": round(price, 4),
        "line_total": total,
        "_currency": currencies.pop() if len(currencies) == 1 else None,
        "_mixed": len(currencies) > 1,
        "_desc_x": desc_x,
    }


def _is_continuation(tokens: list[tuple[str, int, int]], desc_x: int) -> bool:
    """A wrapped description line: prose in the same column as the row's description, no number, no header word."""
    if len(tokens) < 2 or abs(tokens[0][2] - desc_x) > 10:
        return False
    words = [token for token, _, _ in tokens]
    if any(re.search(r"\d", word) for word in words):
        return False
    line = " ".join(words)
    if not re.search(r"[A-Za-zÀ-ž]{2}", line) or len(words) > 12:
        return False
    low = line.lower()
    return not any(word in low for word in HEADER_WORDS) and "strana" not in low and "page" not in low


def _join_wrapped(above: list[tuple[str, int, int]],
                  below: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """A row printed on two lines: the text of `above`, then the numbers of both lines as one block.

    Some scanned tables wrap a row: the quantity ends the description line and the price and amount start the
    next one, or the amount alone moves down. The two halves are not two rows on the page - the arithmetic of the
    joined numbers is what proves they are one. The bridge gap is wide so the quantity is read as a column and
    never as the last word of the description.
    """
    cut = _tail_index(above)
    tail = [(word, gap, start) for word, gap, start in above[cut:]]
    below = [(word, gap, start) for word, gap, start in below]
    if below:
        below[0] = (below[0][0], max(3, below[0][1]), below[0][2])
    return list(above[:cut]) + tail + below


def _collect(body: str, policy: str, gross: bool = False) -> list[dict]:
    """Rows from the layout text, in document order, with wrapped descriptions joined to their own row.

    WRAPPED_ROW_V1 (2026-12-05): a scan's layout often prints one row on two lines. A line that proves no row on
    its own but ends in numbers is kept, and the next line is tried joined to it; the same arithmetic
    (`qty * price == amount`) still decides. Nothing is accepted because two lines were near each other - only
    because the joined numbers add up.
    """
    items: list[dict] = []
    previous: list[str] | None = None
    after_item = False
    hinted = False
    pending: list[tuple[str, int, int]] | None = None
    for line in body.splitlines():
        if DISCOUNT_HINT.search(line):
            hinted = True
        tokens = _tokenize(line)
        if not tokens:
            previous = None
            after_item = False
            pending = None
            continue
        if items and after_item and _is_continuation(tokens, items[-1]["_desc_x"]):
            extra = " ".join(word for word, _, _ in tokens)
            items[-1]["name"] = f"{items[-1]['name']} {extra}".strip()
            previous = None
            pending = None
            continue
        item = _item_from_line(tokens, previous, policy, discount_hint=hinted, gross=gross)
        if item is not None:
            items.append(item)
            previous = None
            after_item = True
            pending = None
            continue
        if pending is not None and _numeric_line(tokens):
            item = _item_from_line(_join_wrapped(pending, tokens), None, policy,
                                   discount_hint=hinted, gross=gross)
            if item is not None:
                items.append(item)
                previous = None
                after_item = True
                pending = None
                continue
        previous = [word for word, _, _ in tokens]
        after_item = False
        pending = tokens if any(_number(word) is not None for word, _gap, _start in tokens) else None
    return items


def _settle(items: list[dict]) -> list[dict]:
    """Drop the internal currency keys and refuse a document whose item rows mix currencies."""
    if any(item["_mixed"] for item in items):
        return []
    currencies = {item["_currency"] for item in items if item["_currency"]}
    if len(currencies) > 1:
        return []                                  # two ledgers in one file cannot be summed into one
    for item in items:
        item.pop("_currency", None)
        item.pop("_mixed", None)
        item.pop("_desc_x", None)
    return items


def extract_items(pdf_path: str | Path) -> list[dict]:
    """Rows that satisfy `qty * price ~= amount`, in document order. `[]` whenever the text cannot prove a row.

    Never invents: a scanned page, a delivery note (quantities but no prices), a discount row whose net the printed
    numbers do not prove, a mixed-currency document or an unreadable line all produce no item.
    """
    path = Path(pdf_path)
    body = _text(path)
    if not body.strip():
        return []
    return _settle(_collect(body, _decimal_policy(body)))


def reconcile(items: list[dict], net_total: float | None) -> tuple[bool, float]:
    """(sum of the rows is within 1% of the invoice net, sum). No net -> not reconciled."""
    total = round(sum(float(item["line_total"]) for item in items), 2)
    if not items or net_total is None:
        return False, total
    try:
        net = float(net_total)
    except (TypeError, ValueError):
        return False, total
    return abs(total - net) <= max(0.02, 0.01 * abs(net)), total


def items_from_text(body: str) -> list[dict]:
    """Rows from text that did not come from pdftotext -layout, e.g. the OCR of a scan.

    Same rules as `extract_items`; the caller is responsible for passing text that still has
    column alignment, because a flat OCR paragraph cannot prove qty * price = amount.
    """
    if not (body or "").strip():
        return []
    return _settle(_collect(body, _decimal_policy(body)))


def _layout_items(pdf_path: str | Path) -> list[dict]:
    """Rows from a scan's rebuilt column layout, or [] when the page cannot be read.

    The rebuild is a second OCR pass, so it is only asked for by `extract()` when the flat text's rows did not
    reconcile - never on the happy path. A missing Tesseract, a rasteriser error or an image that is not a PDF
    all mean "no second reading", not an exception.
    """
    try:
        import ocr_layout

        layout = ocr_layout.layout_text(pdf_path)
    except Exception:                                           # noqa: BLE001 - no layout is not a crash
        return []
    if not layout.strip():
        return []
    return _settle(_collect(layout, _decimal_policy(layout)))


def extract(pdf_path: str | Path, net_total: float | None = None, text: str = "") -> dict:
    """Rows plus the document-level judgement the batch writer needs.

    `items_reconcile` is true only when the rows add up to the net the gate read from the same document. When it is
    false the confidence drops to "low": the rows are a lead for a human, not a ledger entry.

    GROSS_NET_V1 (2026-12-04): some documents print only the amount *with* VAT in the item row and the net in the
    totals block (the OLX predracun: 1 x 50.43, amount 59.00, "Sveukupno bez PDV 50.43"). Those rows are read in a
    second pass only when the document says the column carries VAT, and they are kept only if they reconcile with
    the document's own net - so the net is evidence, never an assumption.

    LAYOUT_RECONCILE_V1 (2026-12-05): on a scan the caller can only hand over the flat OCR paragraph, and that
    paragraph sometimes proves two rows that do not add up (auto023: 6 x 10.40 + 1 x 0.28 = 62.68 against a net of
    1665.30). Because it returned *something*, the column layout was never rebuilt and the file stayed 21 rows
    short. When the rows from the flat text do not reconcile with the net, the page is rebuilt into columns and
    the layout's rows are kept only if they do reconcile. The net is still the judge; the second reading is never
    merged with the first.
    """
    path = Path(pdf_path)
    items = extract_items(path)
    from_flat_text = False
    fallback = (text or "").strip()
    if not items and fallback:
        # a scan has no text layer: the OCR text is the only layout there is
        items = items_from_text(fallback)
        from_flat_text = True
    if from_flat_text and net_total and not reconcile(items, net_total)[0]:
        laid_out = _layout_items(path)
        if laid_out and reconcile(laid_out, net_total)[0]:
            items = laid_out
    if not items and net_total:
        body = _text(path) or fallback
        if body.strip() and GROSS_HINT.search(body):
            gross_items = _settle(_collect(body, _decimal_policy(body), gross=True))
            if gross_items and reconcile(gross_items, net_total)[0]:
                items = gross_items
    reconciled, total = reconcile(items, net_total)
    if not items:
        confidence = "none"
    elif reconciled:
        confidence = "high"
    else:
        confidence = "low"
    return {
        "items": items,
        "items_sum": total,
        "items_reconcile": reconciled,
        "items_confidence": confidence,
    }

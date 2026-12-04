"""Line items from a PDF's own text layer, with the document's arithmetic as the only judge.

`pdf_columns` reads the totals; it deliberately returns no items, so the batch CSV had one header row per invoice and
four empty item cells. This module adds the missing half, but only where the printed row proves itself:

    row = qty, unit price, line amount      and      qty * price == amount

The layout is taken from `pdftotext -layout`, because that is the cheapest exact view a digital invoice offers and it
keeps the columns. A row is accepted only when its trailing numeric block starts with a quantity and a price and
contains an amount that matches `qty * price` within `max(0.02, 1%)`. Everything else - discounts, wrapped rows,
scanned pages, headers - contributes nothing. No arithmetic, no row.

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
DATE = re.compile(r"^\d{1,2}[.,]\d{1,2}[.,]\d{2,4}$")
# What may sit inside the numeric tail besides numbers: currency labels, a percent sign, and units glued to nothing.
TAIL_WORDS = {"KM", "BAM", "EUR", "KN", "%"}

# Unit columns are letters and must not be mistaken for the start of the numeric block ("KOM 1,00 ...").
UNIT_WORDS = {"kom", "kos", "kg", "m", "mm", "l", "lit", "sat", "h", "m2", "m3", "pcs", "st"}

# Header words: a fallback description is not allowed to come from the table header or the totals block.
HEADER_WORDS = ("naziv", "količina", "kolicina", "cijena", "iznos", "pdv", "red", "broj", "šifra", "sifra",
                "opis", "jm", "jed", "rabat", "vrijednost", "stopa", "ukupno", "ukupan", "prodajna")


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


def _number(token: str, policy: str = "decimal") -> float | None:
    """One token -> float, or None when it is not a number (a unit, a date, a label)."""
    body = token.strip().rstrip("%").strip()
    if not body or not NUMBER.match(body) or DATE.match(body):
        return None
    return _value(body, policy)


def _is_money(token: str) -> bool:
    return bool(MONEY.match(token.strip().rstrip("%")))


def _tokenize(line: str) -> list[tuple[str, int]]:
    """(token, spaces before it). The gap is layout evidence: a description's own trailing number is one space
    away from its word, the quantity column starts after a wide gap."""
    out: list[tuple[str, int]] = []
    previous_end = 0
    for match in re.finditer(r"\S+", line):
        out.append((match.group(0), match.start() - previous_end))
        previous_end = match.end()
    return out


def _tail_split(tokens: list[tuple[str, int]]) -> tuple[list[str], list[str]]:
    """(leading text, trailing numeric block). The tail is the longest suffix of numbers/currency words.

    A numeric token glued by a single space to a non-unit word is part of the description ("Compressor 5"), not
    the quantity column; it is dropped from the front of the tail while another number follows, so the column that
    starts after the wide gap is the one that count.
    """
    cut = len(tokens)
    while cut > 0:
        token = tokens[cut - 1][0]
        if _number(token) is not None or token.strip().upper() in TAIL_WORDS:
            cut -= 1
        else:
            break
    while cut < len(tokens) - 2:
        token, gap = tokens[cut]
        previous = tokens[cut - 1][0].lower().strip(".") if cut else ""
        if _number(token) is not None and gap < 2 and previous not in UNIT_WORDS and _number(previous) is None:
            cut += 1                                     # description number, not a column
        else:
            break
    return [word for word, _ in tokens[:cut]], [word for word, _ in tokens[cut:]]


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
    """The description when the item row itself carries none (some exports print it on the line above)."""
    if not previous:
        return ""
    line = " ".join(previous).strip()
    low = line.lower()
    if len(line) < 3 or not re.search(r"[A-Za-zÀ-ž]", line):
        return ""
    if _number(previous[0]) is not None or any(word in low for word in HEADER_WORDS):
        return ""
    return line


def _item_from_line(tokens: list[tuple[str, int]], previous: list[str] | None,
                    policy: str = "decimal") -> dict | None:
    """One accepted line item, or None. Acceptance is the arithmetic identity, nothing else."""
    leading, tail = _tail_split(tokens)
    numbers: list[tuple[int, float, bool]] = []
    for position, token in enumerate(tail):
        value = _number(token, policy)
        if value is not None:
            numbers.append((position, value, _is_money(token)))
    if len(numbers) < 3:
        return None

    _, qty, _ = numbers[0]
    _, price, price_is_money = numbers[1]
    if not price_is_money or qty <= 0 or price <= 0:
        return None

    expected = qty * price
    tolerance = max(0.02, 0.01 * abs(expected))
    matches: list[float] = []
    for _, amount, amount_is_money in numbers[2:]:
        if not amount_is_money or amount <= 0:
            continue
        if abs(expected - amount) <= tolerance:
            matches.append(round(amount, 2))
    if not matches:
        return None
    # Two different amounts that both answer qty * price mean the columns cannot be told apart here; refusing is
    # cheaper than picking the wrong one.
    if max(matches) - min(matches) > 0.02:
        return None

    name = _clean_name(leading) or _fallback_name(previous)
    return {
        "code": "",
        "name": name,
        "qty": round(qty, 4),
        "unit_price": round(price, 4),
        "line_total": matches[0],
    }


def extract_items(pdf_path: str | Path) -> list[dict]:
    """Rows that satisfy `qty * price ~= amount`, in document order. `[]` whenever the text cannot prove a row.

    Never invents: a scanned page, a delivery note (quantities but no prices), a discount row whose net is not
    `qty * price`, or an unreadable line all produce no item.
    """
    path = Path(pdf_path)
    body = _text(path)
    if not body.strip():
        return []

    items: list[dict] = []
    previous: list[str] | None = None
    policy = _decimal_policy(body)
    for line in body.splitlines():
        tokens = _tokenize(line)
        if not tokens:
            previous = None
            continue
        item = _item_from_line(tokens, previous, policy)
        if item is not None:
            items.append(item)
            previous = None
            continue
        previous = [word for word, _ in tokens]
    return items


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


def extract(pdf_path: str | Path, net_total: float | None = None) -> dict:
    """Rows plus the document-level judgement the batch writer needs.

    `items_reconcile` is true only when the rows add up to the net the gate read from the same document. When it is
    false the confidence drops to "low": the rows are a lead for a human, not a ledger entry.
    """
    items = extract_items(pdf_path)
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

"""Deterministic checks that need no model: IBAN mod-97 and duplicate detection.

Both checks are pure functions over data the product already has, so they can run on every document without
network, model or cost. A *missing* value is not a failure: `iban_ok("")` returns `None`, never `False`, because
"the document does not print an IBAN" is an absence of evidence, not a broken check.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

# ISO 13616: an IBAN is 15..34 alphanumeric characters, two letters, two check digits, then the BBAN.
IBAN_MIN, IBAN_MAX = 15, 34

# 2 letters + 2 digits + 11..30 alphanumerics, either as one token or printed in space- or hyphen-separated groups
# (real BiH invoices print `BA39-338-300-489-030-138-5` as often as groups of four).
_SEPARATOR = r"[ \u00a0\-\u2013]"
_CONTIGUOUS = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2}\d{2}[A-Za-z0-9]{11,30}(?![A-Za-z0-9])")
_SPACED = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2}\d{2}(?:" + _SEPARATOR + r"[A-Za-z0-9]{1,8}){1,10}"
                     r"(?![A-Za-z0-9])")


def _candidates(text: str) -> list[tuple[str, str]]:
    """Every IBAN-shaped token, as (as printed, normalised). Normalised = no spaces, upper case."""
    seen: set[str] = set()
    found: list[tuple[str, str]] = []
    for pattern in (_CONTIGUOUS, _SPACED):
        for match in pattern.finditer(text):
            printed = match.group(0)
            normalised = re.sub(r"[^A-Za-z0-9]", "", printed).upper()
            if normalised in seen or not IBAN_MIN <= len(normalised) <= IBAN_MAX:
                continue
            seen.add(normalised)
            found.append((printed, normalised))
    return found


def mod97(iban: str) -> int:
    """ISO 7064 MOD-97-10 remainder: move the first four characters to the end, A=10..Z=35, then `int % 97`."""
    normalised = re.sub(r"[^A-Za-z0-9]", "", str(iban)).upper()
    rearranged = normalised[4:] + normalised[:4]
    digits = "".join(str(int(char, 36)) if char.isalpha() else char for char in rearranged)
    return int(digits) % 97 if digits else 0


def iban_ok(text: Any) -> tuple[bool | None, str]:
    """Check the IBAN printed in `text`.

    Returns `(True, ...)` when a candidate passes mod-97, `(False, ...)` when a candidate is present and fails
    the checksum, and `(None, ...)` when no IBAN is printed at all (no data is not an error).
    """
    blob = str(text or "")
    candidates = _candidates(blob)
    if not candidates:
        return None, "no IBAN printed in the document"
    for _printed, normalised in candidates:
        if mod97(normalised) == 1:
            return True, "IBAN %s passes mod-97" % normalised
    _printed, normalised = candidates[0]
    return False, "IBAN %s fails mod-97 checksum" % normalised


def find_iban(text: Any) -> str:
    """The first printed IBAN that passes mod-97, normalised, or "" when there is none.

    Used by the exports: the gate reports `iban_ok`, but a bookkeeper also wants the number it checked.
    """
    blob = str(text or "")
    for _printed, normalised in _candidates(blob):
        if mod97(normalised) == 1:
            return normalised
    return ""


def _norm_text(value: Any) -> str:
    """Lower case, no diacritics, no punctuation: Žabljak and Zabljak are the same supplier."""
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    # "d.o.o." and "doo" are the same company: periods go before punctuation becomes a separator.
    plain = re.sub(r"[.\u2024]", "", plain.lower())
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain.lower()).split())


def _norm_invoice(value: Any) -> str:
    """Invoice numbers keep their punctuation - 214/26 and 214-26 may well be different documents."""
    return " ".join(str(value or "").split()).upper()


def find_duplicates(records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], list[int]]:
    """Group records that are the same document, returning key -> list of indices (first occurrence first).

    The key is (normalised supplier, invoice number) when the number is readable; otherwise the file's SHA-256,
    because two scans of one invoice may carry no number but always carry the same bytes. Records with neither a
    number nor a hash cannot be identified and are skipped rather than grouped together. Only groups of two or
    more are returned.
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for index, record in enumerate(records or []):
        invoice_no = _norm_invoice(record.get("invoice_no"))
        if invoice_no:
            key = (_norm_text(record.get("supplier")), invoice_no)
        else:
            digest = str(record.get("sha256") or "").strip().lower()
            if not digest:
                continue
            key = ("sha256", digest)
        groups.setdefault(key, []).append(index)
    return {key: indices for key, indices in groups.items() if len(indices) > 1}

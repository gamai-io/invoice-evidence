"""What kind of document is this?

A distributor's folder is not only invoices: delivery notes, card slips, offers and
statements arrive in the same batch. The gate can only judge arithmetic, so it needs
to know what it is looking at before it calls a missing VAT line a failure.

The rules are deliberately blunt and evidence-based: a keyword in the printed text or
a totals block, nothing inferred from file names. When nothing matches, the answer is
`unknown` — which is a fact, not a failure.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

# Order matters: a delivery note often prints "faktura" in its header ("prema fakturi br..."),
# so the more specific document wins when several keywords appear.
PATTERNS: tuple[tuple[str, str], ...] = (
    # A proforma is not an invoice and must never be posted: it is the offer that precedes the real document.
    ("proforma", r"\b(predra[cč]un|pfaktur\w*|proform\w*|pro-?forma)\w*"),
    ("delivery_note", r"\b(otpremnic|dostavnic|delivery\s*note|lieferschein|werschein|robni\s*list)\w*"),
    ("offer", r"\b(ponud|angebot|quotation|offer\s*(no|nr))\w*"),
    ("statement", r"\b(analiti[cč]ka\s*kartica|kartica\s*po\s*partneru|izvod|uplatnic|payment\s*slip|"
                  r"kontoauszug|statement\s*of\s*account|ledger)\w*"),
    ("receipt", r"\b(platna\s*kartica|kartica\s*(visa|mastercard)|card\s*(slip|receipt)|"
                r"potvrda\s*o\s*pla[cć]anju|kassenbon|quittung)\w*"),
    ("invoice", r"\b(faktur|ra[cč]un|invoice|rechnung)\w*"),
)

# A totals block is what makes a document billable, whatever its header says.
TOTALS_HINT = ("net_total", "vat", "total")


def _text(data: Mapping[str, Any]) -> str:
    for key in ("raw_text", "text", "ocr_text", "source_text"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def classify(data: Mapping[str, Any], text: str | None = None) -> dict:
    """Return {type, confidence, evidence}.

    confidence is "printed" when exactly one kind of keyword matched, "ambiguous" when
    several matched and the most specific won, and "none" when nothing matched.
    """
    blob = (text if text is not None else _text(data)) or ""
    lowered = blob.lower()
    hits: list[tuple[str, str]] = []
    for name, pattern in PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            hits.append((name, match.group(0)))
    has_totals = any(data.get(key) not in (None, "") for key in TOTALS_HINT)
    has_items = bool(data.get("items"))

    if not hits:
        return {"type": "unknown", "confidence": "none",
                "evidence": ["totals block"] if has_totals else []}

    kind, word = hits[0]
    evidence = ["keyword: %s" % word]
    if has_totals:
        evidence.append("totals block")
    elif kind == "invoice" and not has_items:
        # "faktura" with neither totals nor line items is usually a delivery note that references one;
        # with items the gate can compute the totals, and that is still an invoice.
        kind = "delivery_note"
        evidence.append("no totals block")
    confidence = "printed" if len(hits) == 1 else "ambiguous"
    return {"type": kind, "confidence": confidence, "evidence": evidence}


def has_totals(data: Mapping[str, Any]) -> bool:
    """True when the document printed at least one of net, VAT or total."""
    return any(data.get(key) not in (None, "") for key in TOTALS_HINT)


def is_billable(kind: str) -> bool:
    """Only an invoice is expected to reconcile net + VAT + total."""
    return kind == "invoice"

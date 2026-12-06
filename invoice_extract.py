"""Supplier invoice → structured JSON with arithmetic validation against the VAT rate the document prints.

The gate used to assume the Bosnian 17% on every invoice. An export invoice that prints 0% (German MwSt on an
export delivery) or a 19/20% foreign invoice was then refused for being exactly what it says it is. The printed
rate is now read from the document, and 17% remains only the fallback for documents that print no rate at all.
"""
from __future__ import annotations

import json
import os
import datetime
import re
from decimal import Decimal, ROUND_HALF_UP
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import meta_adapter
import config
import evidence
import checks
import doctype

VAT = Decimal("0.17")
Q = Decimal("0.01")
# PRINT_VAT_TOL: 0.05 is the tolerance the gate has always used (one cent of rounding at 17% on small amounts).
# A document that prints its rate gets the wider relative tolerance the arithmetic check asks for - see the
# `vat_tol` line in `gate`. The fallback path (no printed rate) keeps exactly the old 0.05, so nothing that passed
# before can start failing, and nothing that failed before can start passing for a different reason.
TOL = Decimal("0.05")

SCHEMA_PROMPT = """Extract this supplier invoice into JSON only:
{"supplier": str, "invoice_no": str, "date": "YYYY-MM-DD", "currency": "BAM|EUR|USD", "iban": str,
 "items": [{"code": str, "name": str, "qty": number, "unit_price": number, "line_total": number}],
 "net_total": number, "vat": number, "total": number, "vat_rate": number}
Rules: never invent values; if a field is unreadable use null. Numbers as decimals with a dot. The IBAN is the
account number printed on the invoice, as printed (spaces allowed); null when the document prints none. `vat_rate`
is the percentage printed on the document (17 for "PDV 17%", 0 for an export invoice with "MwSt 0%"); null when
the document prints no rate at all."""


NAME_THRESHOLD = 0.90

# IBAN_CHECK_V1 (2026-12-04): the gate looks for the IBAN in the first of these fields that carries text. `iban`
# is the extracted field itself; the rest are the document's text layer / OCR output, which the batch and OCR
# paths may pass through. No IBAN printed -> None, never a problem.
IBAN_TEXT_KEYS = ("iban", "raw_text", "text", "ocr_text", "source_text")


def _iban_text(data: dict[str, Any]) -> str:
    for key in IBAN_TEXT_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def suppliers_path() -> Path:
    return Path(os.getenv("SUPPLIERS_FILE", "suppliers.json"))


def known_suppliers() -> list[str]:
    """Supplier master data. Without it, a name cannot be verified - and we say so."""
    try:
        data = json.loads(suppliers_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("suppliers", [])
        return [str(x).strip() for x in data if str(x).strip()]
    except Exception:
        return []


def _norm(s: str) -> str:
    return " ".join((s or "").lower().replace("d.o.o.", "doo").replace("d.d.", "dd").split())



_DATE_LABEL = re.compile(
    r"(?:datum(?:\s+izdavanja)?|date(?:\s+(?:of\s+issue|paid))?|rechnungsdatum|invoice\s+date|paid\s+on)"
    r"[^0-9]{0,40}(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})",
    re.I,
)
_MONTHS = {name: number for number, name in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"), start=1)}
_DATE_WORDS = re.compile(
    r"(?:datum(?:\s+izdavanja)?|date(?:\s+(?:of\s+issue|paid))?|rechnungsdatum|invoice\s+date|paid\s+on)"
    r"[^A-Za-z]{0,10}([A-Z][a-z]+)\s+(\d{1,2}),?\s+(\d{4})",
    re.I,
)
_OD_RANGE = re.compile(r"\bod\s+(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})\s+do\b", re.I)


def _date_from_text(text: Any) -> str:
    """One labelled date as YYYY-MM-DD, or "" when the page prints none or several different ones."""
    blob = str(text or "")
    found = set()
    for match in _DATE_LABEL.finditer(blob):
        day, month, year = match.group(1), match.group(2), match.group(3)
        if len(year) == 2:
            year = "20" + year
        try:
            found.add(datetime.date(int(year), int(month), int(day)).isoformat())
        except ValueError:
            continue
    for match in _DATE_WORDS.finditer(blob):
        month = _MONTHS.get(match.group(1).lower())
        if month:
            try:
                found.add(datetime.date(int(match.group(3)), month, int(match.group(2))).isoformat())
            except ValueError:
                continue
    if not found:
        # "Od 21.01.2023 do 21.02.2023" is a validity range whose start is the issue date on a proforma
        match = _OD_RANGE.search(blob)
        if match:
            day, month, year = match.group(1), match.group(2), match.group(3)
            if len(year) == 2:
                year = "20" + year
            try:
                found.add(datetime.date(int(year), int(month), int(day)).isoformat())
            except ValueError:
                pass
    return found.pop() if len(found) == 1 else ""


def supplier_check(name: Any) -> dict[str, Any]:
    """Is this supplier in master data? Returns {'status': ok|unknown|unchecked, ...}."""
    suppliers = known_suppliers()
    if not suppliers:
        return {"status": "unchecked", "reason": "no suppliers.json - name not verified"}
    got = _norm(str(name or ""))
    if not got:
        return {"status": "unknown", "reason": "supplier field empty"}
    best, score = "", 0.0
    for s in suppliers:
        r = SequenceMatcher(None, got, _norm(s)).ratio()
        if r > score:
            best, score = s, r
    if score >= NAME_THRESHOLD:
        return {"status": "ok", "matched": best, "score": round(score, 3)}
    return {"status": "unknown", "best": best, "score": round(score, 3),
            "reason": f"supplier not in master data (best {best!r} at {score:.2f})"}


def _d(v: Any) -> Decimal | None:
    try:
        if v is None or v == "":
            return None
        return Decimal(str(v)).quantize(Q, rounding=ROUND_HALF_UP)
    except Exception:
        return None


def _parse_json(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].lstrip()
    try:
        return json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


# PRINTED_RATE_V1 (2026-12-04): the gate reads the VAT rate the document prints instead of imposing 17% on it.
# 17% stays the fallback for documents that print no rate (see `_printed_rate`).
RATE_TEXT_KEYS = ("raw_text", "text", "ocr_text", "source_text", "document_text", "invoice_text")
# A rate token: at most two digits before the separator, at most two after ("17", "17,00", "19.5", "0"). The
# lookarounds stop the regex from biting a piece out of a money amount: "PDV 2.800,00" must not read as "2%".
_RATE_TOKEN = r"(?<!\d)(\d{1,2}(?:[.,]\d{1,2})?)(?!\d)(?![.,]\d)"
# A labelled rate: the label is what makes a bare number a rate ("PDV 17", "MwSt 19", "USt. 0", "VAT 20%").
# The gap may not cross a newline: a column layout puts "PDV" on one line and the VAT *amount* on the next
# ("PDV\n26,00"), and reading that amount as a rate is exactly the false verification this gate must not make.
_RATE_LABEL_RE = re.compile(
    r"\b(?:pdv|vat|mwst|umsatzsteuer|ust|porez|tax)\b[ \t.:/,-]{0,4}"
    r"(?:stopa|rate|satz|tarif)?[ \t.:/,-]{0,4}" + _RATE_TOKEN,
    re.IGNORECASE,
)
# A rate with a percent sign needs no label ("0%", "17,00 %", "19.5%").
_RATE_PERCENT_RE = re.compile(r"(?<![\d.,-])" + _RATE_TOKEN + r"\s*%")
# A discount percentage ("Rabat 5%", "Skonto 2%") is not a VAT rate, however close to the totals it is printed.
DISCOUNT_RE = re.compile(r"rabat|rabatt|diskont|popust|sconto|discount|nachlass|skonto", re.IGNORECASE)
# A currency or a second number right after a rate-shaped token means the token is money, not a rate.
MONEY_AFTER_RE = re.compile(r"\s*(?:%|km\b|bam\b|eur\b|usd\b|gbp\b|chf\b|\u20ac)", re.IGNORECASE)
# A line carries a totals label when one of these *amount* words is on it; a rate on such a line is strong evidence.
# The bare word "PDV" is deliberately not an anchor: every labelled rate is next to its own label, so using it
# here would make every rate look like it belongs to the totals.
TOTALS_ANCHOR_RE = re.compile(
    r"iznos\s+bez\s+pdv|neto(?:\s+iznos)?|netto|net\s+amount|osnovica|tax\s+base|ukupno|ukupan\s+iznos|"
    r"za\s+uplat|za\s+platit|sa\s+pdv|total|gesamt|summe|endbetrag|amount\s+due|mwst\s+betrag|vat\s+amount|"
    r"pdv\s+iznos",
    re.IGNORECASE,
)
RATE_MAX_PERCENT = Decimal("30")


def _rate_fraction(token: str) -> Decimal | None:
    """'17', '17,00', '0.5' -> 0.17 / 0.17 / 0.005. Out of the plausible range -> None (never a guess)."""
    try:
        value = Decimal(token.replace(",", "."))
    except Exception:
        return None
    if value < 0 or value > RATE_MAX_PERCENT:
        return None
    return (value / 100).quantize(Decimal("0.0001"))


def _rate_shape_ok(token: str) -> bool:
    """An unmarked rate must look like a rate: a whole number, or whole/half tenths ('19', '19,00', '7,5').

    "PDV 14,96" is the VAT *amount* on a small invoice, not a rate; no tax authority prints 14.96%. The shape
    rule is what keeps an unmarked amount out of the rate slot without listing statutory rates.
    """
    body = token.replace(",", ".")
    if "." not in body:
        return True
    return body.split(".", 1)[1].rstrip("0") in ("", "5")


def _pct(rate: Decimal) -> str:
    """0.17 -> '17', 0.075 -> '7.5', 0 -> '0' (the way the document prints it)."""
    text = format((rate * 100).normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _discount_context(text: str, position: int) -> bool:
    """Is the number preceded by a discount word within a short look-back? Then it is not a VAT rate."""
    return bool(DISCOUNT_RE.search(text[max(0, position - 30):position]))


def _line_at(text: str, position: int) -> str:
    """The single line a position falls on (no newline crossing: a column layout puts different things there)."""
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position)
    return text[start:end if end >= 0 else len(text)]


def _rate_hits(text: str) -> list[tuple[Decimal, int, bool]]:
    """Rate-shaped numbers as (rate, position, strong).

    Strong evidence is a rate on the label's own line ("PDV 17%", "Iznos PDV (17%)") or a percent-marked number
    on a line that also prints a totals label. Weak evidence is a percent-marked number anywhere else - the
    German totals row ("1.665,30 EUR 0 % 0,00 ...") is weak, because the labels are on the line above it, while
    a per-line "Popust 0%" in an item table is also weak and must not compete with the invoice's 17%.
    """
    percent: dict[int, tuple[Decimal, bool]] = {}
    for match in _RATE_PERCENT_RE.finditer(text):
        rate = _rate_fraction(match.group(1))
        if rate is None or _discount_context(text, match.start(1)):
            continue
        strong = bool(TOTALS_ANCHOR_RE.search(_line_at(text, match.start(1))))
        percent[match.start(1)] = (rate, strong)
    labelled: dict[int, Decimal] = {}
    for match in _RATE_LABEL_RE.finditer(text):
        start, token = match.start(1), match.group(1)
        rate = _rate_fraction(token)
        if rate is None or start in percent or _discount_context(text, start):
            continue
        if not _rate_shape_ok(token) or MONEY_AFTER_RE.match(text[match.end(1):match.end(1) + 6]):
            continue
        labelled[start] = rate
    hits = dict(percent)
    # An unmarked number is weaker evidence than "17%" or "0%": a single "PDV 19" is a rate, while a column of
    # per-line amounts ("PDV 1,00", "PDV 2,00") is not. Only a document with exactly one distinct unmarked value
    # lets those tokens speak - and then they are strong (they sit on the label's own line).
    if len(set(labelled.values())) == 1:
        for position, rate in labelled.items():
            hits.setdefault(position, (rate, True))
    return [(rate, position, strong) for position, (rate, strong) in sorted(hits.items())]


def _rate_from_field(value: Any) -> Decimal | None:
    """A rate the extractor returned: 19 (percent) or 0.19 (fraction); a string may carry its percent sign."""
    if isinstance(value, str):
        token = re.search(r"(\d{1,3}(?:[.,]\d{1,2})?)", value)
        if not token:
            return None
        try:
            number = Decimal(token.group(1).replace(",", "."))
        except Exception:
            return None
        if "%" in value:
            if number < 0 or number > RATE_MAX_PERCENT:
                return None
            return (number / 100).quantize(Decimal("0.0001"))
        return _rate_from_field(number)
    try:
        number = Decimal(str(value))
    except Exception:
        return None
    if not number.is_finite() or number < 0:
        return None
    if number <= 1:                      # 0.19 == 19%, 0 == 0%
        return number.quantize(Decimal("0.0001"))
    if number <= RATE_MAX_PERCENT:
        return (number / 100).quantize(Decimal("0.0001"))
    return None


def _printed_rate(data: dict[str, Any]) -> tuple[Decimal | None, str | None]:
    """The VAT rate the document prints, as a fraction, or (None, None) when it prints none.

    The extractor's own field is read first (the vision path has no text layer). Otherwise the text layer / OCR
    output is searched for a labelled rate ("PDV 17", "MwSt 19", "USt. 0") or for a percent-marked number
    ("0%", "17,00 %"). A rate that sits beside the totals block wins over rates printed in item lines; two
    different rates beside the totals are not a choice the gate is allowed to make, so it refuses with a named
    reason instead of picking the one that happens to pass.
    """
    # A field this gate wrote itself (`vat_rate_source`) must not be read back as if the document printed it.
    if not data.get("vat_rate_source"):
        field = data.get("vat_rate")
        if field is not None and field != "":
            rate = _rate_from_field(field)
            if rate is not None:
                return rate, None
    text = ""
    for key in RATE_TEXT_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            text = value
            break
    if not text:
        return None, None
    hits = _rate_hits(text)
    if not hits:
        return None, None
    strong = {rate for rate, _position, is_strong in hits if is_strong}
    if len(strong) > 1:
        return None, ("vat: more than one printed rate beside the totals ("
                      + ", ".join(_pct(rate) + "%" for rate in sorted(strong))
                      + "); refusing to pick one")
    if strong:
        return strong.pop(), None
    document = {rate for rate, _position, _strong in hits}
    if len(document) == 1:
        return document.pop(), None
    return None, ("vat: more than one printed rate in the document ("
                  + ", ".join(_pct(rate) + "%" for rate in sorted(document))
                  + ") and none beside the totals; refusing to pick one")


def gate(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The arithmetic gate. One implementation, used by both intake paths."""
    problems: list[str] = []
    items = data.get("items") or []
    # DOCTYPE_V1 runs before the gate fills missing totals with zeros, otherwise "no totals block" is
    # indistinguishable from a document that printed 0.00.
    _kind = doctype.classify(data)
    _had_totals = doctype.has_totals(data)

    # DATE_FALLBACK_V1 (2026-12-05): a scan often yields the totals but not the date, and a missing date pushed
    # otherwise perfect invoices to "unverified". Only a labelled date is taken, and only when the page prints one
    # distinct value; anything else stays missing instead of being guessed.
    if not data.get("date"):
        _found = _date_from_text(_iban_text(data))
        if _found:
            data["date"] = _found
            data["date_source"] = "text"

    # PRINTED_RATE_V1 (2026-12-04): resolve the document's own rate before anything is derived from it. 17% is
    # the fallback for a document that prints no rate, not a rule imposed on a document that prints another one.
    printed_rate, rate_problem = _printed_rate(data)
    printed = printed_rate is not None
    rate = printed_rate if printed else VAT
    data["vat_rate_source"] = "printed" if printed else ("ambiguous" if rate_problem else "default")
    # DERIVED_ZERO_V1 (2026-12-06): a document with no printed rate, VAT 0.00 and total == net is a 0% document
    # (an offer or an export invoice), not a 17% invoice with a missing VAT line. The identity total == net is the
    # evidence; without it the 17% default still applies and the document is refused as before.
    if not printed:
        _n, _v, _t = _d(data.get("net_total")), _d(data.get("vat")), _d(data.get("total"))
        if _v == 0 and _n not in (None, Decimal("0.00")) and _t is not None and abs(_t - _n) <= TOL:
            rate = Decimal("0")
            data["vat_rate_source"] = "derived-zero"
            rate_problem = None      # a printed rate elsewhere on the page does not describe this totals block

    totals_only = False
    if not items:
        # Real supplier invoices often do not parse into line items. If net, VAT and total are all present, the
        # totals can still be checked against each other — a weaker check, labelled as such, instead of refusing
        # every document whose layout the parser does not know.
        net0, vat0, total0 = _d(data.get("net_total")), _d(data.get("vat")), _d(data.get("total"))
        # ZERO_RATE_TOTALS_V1: an export invoice may print only the total and the 0% line. At 0% the net is the
        # total by definition, so the totals block is complete even when the net label is not printed.
        zero_ok = printed and rate == 0 and total0 is not None and (vat0 is None or vat0 == 0)
        if net0 is None or vat0 is None or total0 is None:
            if zero_ok:
                totals_only = True
            else:
                problems.append("no items and incomplete totals")
        elif abs((net0 + vat0) - total0) > TOL:
            problems.append("no items and totals do not add up: %s + %s != %s" % (net0, vat0, total0))
        else:
            totals_only = True
    calc_net = Decimal("0.00")
    for i, it in enumerate(items, 1):
        qty = _d(it.get("qty"))
        up = _d(it.get("unit_price"))
        lt = _d(it.get("line_total"))
        if qty is None or up is None:
            problems.append(f"item {i}: missing qty/unit_price")
            continue
        expect = (qty * up).quantize(Q, rounding=ROUND_HALF_UP)
        if lt is None:
            problems.append(f"item {i}: missing line_total")
        elif lt != expect:
            problems.append(f"item {i}: line_total {lt} != {expect}")
        calc_net += lt if lt is not None else expect

    net = _d(data.get("net_total"))
    # TOTALS_ONLY_V1 (2026-12-03): with no line items there is nothing to sum, so comparing the printed net with
    # sum(lines) means comparing it with 0.00 and refusing every document that reached this point through the
    # totals-only path. That check only makes sense when items exist.
    if items and net is not None and net != calc_net:
        problems.append(f"net_total {net} != sum(lines) {calc_net}")
    # DERIVE_NET_V1 (2026-12-04): on real invoices the net label is often missing while the VAT and the total
    # are printed (22 of 60 in the owner's corpus reached here with vat/total but no net). The identity
    # net + vat = total gives the net, and the rate check then decides whether the document is consistent -
    # refusing it because "0.00 * 17% = 0.00" was refusing a readable invoice.
    vat = _d(data.get("vat"))
    total = _d(data.get("total"))
    if net is None and vat is not None and total is not None:
        derived = (total - vat).quantize(Q, rounding=ROUND_HALF_UP)
        if derived > 0:
            net = derived
            data["net_total"] = float(net)
            data["net_derived"] = True
    # ZERO_RATE_NET_V1: at a printed 0% the total is the net. This is an identity, not an estimate: there is no
    # VAT to subtract, so a document that prints only "total" and "MwSt 0%" is fully determined.
    if net is None and printed and rate == 0 and total is not None and (vat is None or vat == 0):
        net = total
        data["net_total"] = float(net)
        data["net_derived"] = True

    base = net if net is not None else calc_net
    computed_totals = False
    if rate_problem:
        # Two different rates beside the totals: no arithmetic can be asserted, and filling totals with the 17%
        # fallback would put an invented number on a document that prints something else.
        problems.append(rate_problem)
        data["_computed"] = {}
    else:
        vat_expect = (base * rate).quantize(Q, rounding=ROUND_HALF_UP)
        # PRINT_ROUNDING_V1: a document that prints 982.830 (three decimals) can never equal a 2-decimal
        # expectation exactly. The fallback path keeps the 0.05 it always had; a printed rate gets ±1% of the
        # expected VAT as well (the arithmetic check's own tolerance), still far below one wrong percentage point
        # at any plausible net.
        vat_tol = max(TOL, (vat_expect * Decimal("0.01")).quantize(Q)) if printed else TOL
        if vat is not None:
            if printed and rate == 0:
                if vat != 0:
                    problems.append(f"vat: printed rate 0% but vat is {vat}")
            elif abs(vat - vat_expect) > vat_tol:
                problems.append(f"vat {vat} != {_pct(rate)}% of {base} ({vat_expect})")
        # A printed 0% must balance against the printed VAT, while a positive rate balances against net + VAT.
        total_expect = (base + (vat if printed and vat is not None else vat_expect)).quantize(
            Q, rounding=ROUND_HALF_UP)
        if total is not None and abs(total - total_expect) > TOL:
            if printed and rate == 0:
                problems.append(f"total {total} != net {base} at printed rate 0%")
            else:
                problems.append(f"total {total} != {total_expect}")
        data["vat_rate"] = float(rate)
        if net is None:
            data["net_total"] = float(base)
            computed_totals = True
        if vat is None:
            data["vat"] = float(vat_expect)
            computed_totals = True
        if total is None:
            data["total"] = float(total_expect)
            computed_totals = True
        data["_computed"] = {"net": str(base), "vat": str(vat_expect), "total": str(total_expect),
                             "rate": str(rate)}
    if computed_totals:
        data["computed_totals"] = True

    # main added a master-data supplier check; the branch restructured the tail into record(). Keep both:
    # the check runs inside gate(), and the coverage/computed bookkeeping stays.
    name_state = supplier_check(data.get("supplier"))
    data["supplier_check"] = name_state
    if name_state["status"] == "unknown":
        problems.append(f"supplier: {name_state['reason']}")

    # IBAN_CHECK_V1: a printed IBAN that fails mod-97 is a hard problem (the document is transcribing an account
    # number wrong, or not printing a real one). A printed IBAN that passes leaves the verdict untouched; no IBAN
    # at all is "not checked", not "failed".
    iban_state, iban_detail = checks.iban_ok(_iban_text(data))
    data["iban_ok"] = iban_state
    if iban_state is False:
        problems.append(iban_detail)

    # ZERO_GUARD_V1 (2026-12-05): a document whose amounts are all 0.00 satisfies every equation there is.
    # A vision model that returns zeros, or a scan with no readable totals, would therefore "verify" while the
    # paper says 2,435.03 - measured with qwen2.5vl on auto024. An invoice without a positive total is refused.
    if _kind["type"] == "invoice":
        _net = data.get("net_total")
        _total = data.get("total")
        try:
            _net_f = float(_net) if _net is not None else None
            _total_f = float(_total) if _total is not None else None
        except (TypeError, ValueError):
            _net_f = _total_f = None
        # Only an exact zero: a credit note legitimately carries a negative total and must keep its own rules.
        if _total_f == 0 and (_net_f is None or _net_f == 0):
            problems.append("amount is zero: an invoice with a zero total cannot be verified")

    # DOCTYPE_V1: name what arrived. A delivery note is not a broken invoice, and saying so is the difference
    # between a bookkeeper trusting the refusal list and ignoring it.
    data["doc_type"] = _kind["type"]
    data["doc_type_confidence"] = _kind["confidence"]
    if _kind["type"] in ("delivery_note", "offer", "proforma", "statement", "receipt") and not _had_totals:
        problems.append("not an invoice (%s): no totals block expected" % _kind["type"])

    if totals_only:
        data["coverage"] = "totals-only"
    return data, problems


def record(image: bytes, data: dict[str, Any], problems: list[str], source: str,
           rules: dict | None = None) -> dict[str, Any]:
    """Gate, apply supplier rules, store evidence, return the public payload."""
    import supplier_rules
    data, problems = gate(data)
    computed = data.pop("_computed", {})
    verdict, rule_problems = supplier_rules.verdict(data, problems, rules)
    evidence_verdict = "verified" if (not problems and len(rule_problems) == 0) else "unverified"
    # TOKEN_EXPIRY_V1: the token is a credential on paper; it gets an expiry when the store supports it.
    ev = config.add_evidence("invoice", image, {"extracted": data, "problems": problems,
                                                "rule_problems": rule_problems, "computed": computed},
                             evidence_verdict, source=source)
    data["evidence_id"] = ev["id"]
    data["evidence_key"] = ev["token"]
    data["verdict"] = evidence_verdict
    data["problems"] = problems
    data["rule_problems"] = rule_problems
    return data


def extract(image: bytes, rules: dict | None = None) -> dict[str, Any]:
    res = meta_adapter.vision(image, SCHEMA_PROMPT, json_mode=True)
    try:
        text = res["raw"]["choices"][0]["message"]["content"]
        data = _parse_json(text)
    except Exception:
        data = {"error": "parse_failed", "raw": res.get("raw")}
    return record(image, data, [], res["via"], rules=rules)


def extract_ocr(path: str, rules: dict | None = None) -> dict[str, Any]:
    """Offline path: Tesseract reads the scan, the same gate and rules decide."""
    import ocr_adapter
    with open(path, "rb") as handle:
        raw = handle.read()
    data, text = ocr_adapter.extract(path)
    data["ocr_chars"] = len(text)
    return record(raw, data, [], "ocr", rules=rules)

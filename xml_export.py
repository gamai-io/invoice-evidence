"""XML export of a batch of invoices, for the accounting software that will not read CSV.

The site promised "CSV / XML"; only the CSV existed. This module is the XML twin of `tools/batch_extract.csv_rows`:
same fields, same honesty rules, no second reader and no second gate.

    import xml_export
    payload = xml_export.to_xml(entries, {"generated": "2026-12-04T18:00:00Z"})

Design rules, all taken from the CSV path so the two exports cannot disagree:

* Escaping is `xml.etree.ElementTree`'s job, never string concatenation.
* A number that the document did not print is **not** written at all. `0.00` in a ledger cell is worse than an
  empty cell, so a missing amount omits the attribute and a document without a totals block (`no_totals`) writes
  no `<totals>` element, exactly like the CSV leaves those four cells empty.
* Amounts are written with a dot and two decimals; the document's own value is rounded, never replaced.
* Anything that is not `verified` carries `verified="false"` and at least one `<problem>`; when the batch recorded
  no reason, the literal `unverified` is written so the element is never empty.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

# The gate (invoice_extract / batch_extract) works at the BiH 17% rate; the CSV carries it as a column so the
# bookkeeper sees the rate that was applied. XML states the same rate, and only when a VAT amount exists.
DEFAULT_VAT_RATE = Decimal("0.17")
CENT = Decimal("0.01")
XML_DECLARATION = b'<?xml version="1.0" encoding="utf-8"?>\n'
UNVERIFIED_PROBLEM = "unverified"


def _text(value: Any) -> str | None:
    """A string field, or None when the document did not provide one (so the element is skipped)."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _number(value: Any) -> str | None:
    """A printed amount as an attribute value: dot, two decimals. None when there is no usable number."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = Decimal(text.replace(" ", ""))
    except (decimal.InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return str(number.quantize(CENT, rounding=decimal.ROUND_HALF_UP))


def _pick(entry: Mapping[str, Any], data: Mapping[str, Any], key: str) -> Any:
    """Batch rows keep the fields under `data`; flat records (other producers) keep them at the top level."""
    value = data.get(key)
    if value is None or value == "":
        value = entry.get(key)
    return value


def _add_text(parent: ET.Element, tag: str, value: Any) -> None:
    text = _text(value)
    if text is not None:
        ET.SubElement(parent, tag).text = text


def _add_totals(invoice: ET.Element, entry: Mapping[str, Any], data: Mapping[str, Any]) -> None:
    """<totals net= vat= vat_rate= total=/> - only the attributes the document actually supports."""
    if entry.get("no_totals"):
        # The gate fills 0.00 for a document with no totals block; writing those zeros would be an invented amount.
        return
    attrs: dict[str, str] = {}
    net = _number(_pick(entry, data, "net_total"))
    vat = _number(_pick(entry, data, "vat"))
    total = _number(_pick(entry, data, "total"))
    rate = _number(_pick(entry, data, "vat_rate"))
    if rate is None and vat is not None:
        rate = str(DEFAULT_VAT_RATE.quantize(CENT, rounding=decimal.ROUND_HALF_UP))
    source = _text(data.get("vat_rate_source"))
    if source:
        attrs["vat_rate_source"] = source
    if net is not None:
        attrs["net"] = net
    if vat is not None:
        attrs["vat"] = vat
    if rate is not None:
        attrs["vat_rate"] = rate
    if total is not None:
        attrs["total"] = total
    if attrs:
        ET.SubElement(invoice, "totals", attrs)


def _add_items(invoice: ET.Element, entry: Mapping[str, Any]) -> int:
    """<items><item desc= qty= unit_price= line_total=/></items> when the batch parsed any rows."""
    items = entry.get("items_parsed")
    if items is None:
        items = entry.get("items_parse")     # the name used in the task description
    if not items:
        return 0
    attrs: dict[str, str] = {}
    if "items_reconcile" in entry and not entry.get("items_reconcile"):
        # The rows exist but do not add up to the net: a lead for a human, marked rather than silently dropped.
        attrs["reconciled"] = "false"
    holder = ET.SubElement(invoice, "items", attrs)
    written = 0
    for item in items:
        if not isinstance(item, Mapping):
            continue
        item_attrs: dict[str, str] = {}
        desc = _text(item.get("desc"))
        if desc is None:
            desc = _text(" ".join(str(item.get(key) or "").strip() for key in ("code", "name")))
        if desc is not None:
            item_attrs["desc"] = desc
        for attribute, key in (("qty", "qty"), ("unit_price", "unit_price"), ("line_total", "line_total")):
            number = _number(item.get(key))
            if number is not None:
                item_attrs[attribute] = number
        ET.SubElement(holder, "item", item_attrs)
        written += 1
    if not written:
        invoice.remove(holder)
    return written


def _add_problems(invoice: ET.Element, entry: Mapping[str, Any], verdict: str) -> None:
    """Every problem the batch recorded; an unverified document without a reason still gets one."""
    problems = [_text(problem) for problem in (entry.get("problems") or [])]
    problems = [problem for problem in problems if problem]
    if verdict != "verified" and not problems:
        problems = [UNVERIFIED_PROBLEM]
    if not problems:
        return
    holder = ET.SubElement(invoice, "problems")
    for problem in problems:
        ET.SubElement(holder, "problem").text = problem


def invoice_element(entry: Mapping[str, Any]) -> ET.Element:
    """One <invoice> element; the entry is a row from `batch_extract.run` (out.jsonl)."""
    if not isinstance(entry, Mapping):
        raise TypeError(f"entry must be a mapping, got {type(entry).__name__}")
    data = entry.get("data") or {}
    if not isinstance(data, Mapping):
        data = {}
    verdict = _text(entry.get("verdict")) or "error"
    attrs = {
        "file": _text(entry.get("file")) or "",
        "sha256": _text(entry.get("sha256")) or "",
        "verdict": verdict,
        "source": _text(entry.get("source")) or "",
    }
    if verdict != "verified":
        attrs["verified"] = "false"
    kind = _text(data.get("doc_type"))
    if kind:
        attrs["doc_type"] = kind
    # BOOKABLE_V1: verified says the arithmetic holds; bookable says it may be posted.
    bookable = (verdict == "verified" and kind == "invoice" and not _text(entry.get("duplicate_of")))
    attrs["bookable"] = "yes" if bookable else "no"
    invoice = ET.Element("invoice", attrs)
    _add_text(invoice, "supplier", _pick(entry, data, "supplier"))
    _add_text(invoice, "invoice_no", _pick(entry, data, "invoice_no"))
    _add_text(invoice, "date", _pick(entry, data, "date"))
    _add_text(invoice, "currency", _pick(entry, data, "currency"))
    iban = _text(data.get("iban")) or _first_iban(entry)
    if iban:
        invoice.set("iban", iban)
        state = data.get("iban_ok")
        if state is True:
            invoice.set("iban_ok", "ok")
        elif state is False:
            invoice.set("iban_ok", "failed")
    _add_totals(invoice, entry, data)
    _add_items(invoice, entry)
    _add_problems(invoice, entry, verdict)
    return invoice


def _generated(meta: Mapping[str, Any] | None) -> str:
    supplied = _text((meta or {}).get("generated"))
    if supplied:
        return supplied
    return _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_xml(entries: Iterable[Mapping[str, Any]], meta: Mapping[str, Any] | None = None,
           pretty: bool = False) -> bytes:
    """The whole export as UTF-8 bytes: declaration plus <invoices generated=... count=N>.

    `meta["generated"]` pins the timestamp (tests, reproducible exports); otherwise it is UTC now.
    `pretty=True` indents the tree (ET.indent) for a human opening the file in an editor.
    """
    rows = list(entries or [])
    root = ET.Element("invoices", {"generated": _generated(meta), "count": str(len(rows))})
    for entry in rows:
        root.append(invoice_element(entry))
    if pretty:
        ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    return XML_DECLARATION + body + b"\n"


def _first_iban(entry: Mapping[str, Any]) -> str:
    """The IBAN as the batch record carries it, or "" when that build did not export it."""
    value = entry.get("iban")
    return _text(value) if value else ""

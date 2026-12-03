"""Supplier rules: the deterministic checks a bookkeeper would apply after the arithmetic gate.

The arithmetic gate in `invoice_extract` answers "does this invoice add up". These rules answer the next four
questions, which are the ones that actually stop a bad payment:

- is the currency one this supplier is contracted in?
- is the invoice date inside the window accounting accepts?
- is the total above the amount a human must see?
- are the fields the gate needs actually present (supplier, invoice number, date)?

Every rule is optional and named: a rule file without a section behaves exactly as before, so adding this does not
change existing deployments. Refusals carry a code, because "unverified" alone tells a bookkeeper nothing.

    rules = json.loads(open("supplier_rules.json").read())
    problems = supplier_rules.check(invoice, rules)
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Any

Q = Decimal("0.01")


def _money(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value)).quantize(Q)
    except Exception:
        return None


def check(invoice: dict, rules: dict | None, today: datetime.date | None = None) -> list[dict]:
    """Return violations as [{"code", "detail"}]; empty list = no rule was broken."""
    rules = rules or {}
    out: list[dict] = []
    today = today or datetime.date.today()

    supplier = str(invoice.get("supplier") or "").strip()
    if rules.get("require_supplier") and not supplier:
        out.append({"code": "E_SUPPLIER_MISSING", "detail": "the supplier name was not read"})
    if rules.get("require_invoice_no") and not str(invoice.get("invoice_no") or "").strip():
        out.append({"code": "E_INVOICE_NO_MISSING", "detail": "the invoice number was not read"})

    allowed = rules.get("allowed_currencies")
    if isinstance(allowed, list) and allowed:
        currency = str(invoice.get("currency") or "").upper()
        if currency not in {str(item).upper() for item in allowed}:
            out.append({"code": "E_CURRENCY_NOT_ALLOWED", "detail": currency or "missing"})

    days = rules.get("max_age_days")
    date_text = str(invoice.get("date") or "").strip()
    if isinstance(days, (int, float)):
        if not date_text:
            out.append({"code": "E_DATE_MISSING", "detail": "the invoice date was not read"})
        else:
            try:
                invoice_date = datetime.date.fromisoformat(date_text)
            except ValueError:
                out.append({"code": "E_DATE_INVALID", "detail": date_text})
            else:
                age = (today - invoice_date).days
                if age > int(days):
                    out.append({"code": "E_DATE_TOO_OLD", "detail": "%d days, limit %d" % (age, int(days))})
                elif age < -int(rules.get("max_future_days", 0)):
                    out.append({"code": "E_DATE_IN_FUTURE", "detail": "%d days ahead" % -age})

    limit = _money(rules.get("max_total"))
    total = _money(invoice.get("total"))
    if limit is not None and total is not None and total > limit:
        out.append({"code": "E_TOTAL_OVER_LIMIT", "detail": "%.2f > %.2f" % (total, limit)})

    return out


def verdict(invoice: dict, arithmetic_problems: list[str], rules: dict | None,
            today: datetime.date | None = None) -> tuple[str, list[dict]]:
    """One place that decides: verified only when arithmetic passed and no rule fired."""
    rule_problems = check(invoice, rules, today=today)
    if arithmetic_problems or rule_problems:
        return "unverified", rule_problems
    return "verified", []

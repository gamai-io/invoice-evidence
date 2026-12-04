"""Monthly PDF/HTML report for the bookkeeper: one self-contained file per month.

The site promised a "monthly PDF report for accounting" and nothing produced it. This module builds the HTML that
the promise is actually about; the PDF is an optional rendering of the same data when `reportlab` happens to be
installed. `reportlab` is **not** a requirement: without it `to_pdf()` returns None and the CLI says so, because a
missing optional package must never turn a report run into a crash.

Design rules, taken from the CSV/XML exports so the three cannot disagree:

* Amounts come from the batch record as printed. A document without a totals block (`no_totals`) shows `-` and is
  **not** added to the sums; a filled-in `0.00` in a monthly total is worse than a missing cell.
* Every dynamic string goes through `html.escape`; the file is standalone, with inline CSS, no external font, no
  script and no remote image, so it opens on a bookkeeper's offline laptop and prints on A4.
* The evidence section reports what `evidence.verify_chain()` actually returned - `ispravan`, or the first broken
  id. It never prints "OK" without asking the store.
* Rows that have an evidence token link to `/verify?id=<token>`; rows without one show the SHA-256 only, and the
  footnote says so instead of pointing at a token that does not exist.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import html
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import evidence

try:  # optional: the HTML report works without it, the PDF does not
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    PDF_AVAILABLE = True
except Exception:  # noqa: BLE001 - any import problem means "no PDF", never a broken report
    PDF_AVAILABLE = False

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
VAT_RATE = 0.17
MONTHS_BS = ["januar", "februar", "mart", "april", "maj", "juni", "juli",
             "august", "septembar", "oktobar", "novembar", "decembar"]
MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})")
FOOTNOTE = ("Izvještaj ne zamjenjuje originalne dokumente; svaki red ima SHA-256 i /verify link.")


# ----------------------------------------------------------------------------------------------------------------
# small readers: batch rows keep fields under `data`, flat records keep them on top
# ----------------------------------------------------------------------------------------------------------------

def _data(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    data = entry.get("data")
    return data if isinstance(data, Mapping) else entry


def _field(entry: Mapping[str, Any], key: str) -> Any:
    data = _data(entry)
    value = data.get(key)
    if value is None or value == "":
        value = entry.get(key)
    return value


def _dec(value: Any) -> Decimal | None:
    """A printed amount as Decimal, or None when the document did not print one."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = Decimal(text.replace(" ", ""))
    except (decimal.InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _money(value: Decimal | None) -> str:
    """Two decimals, dot, never invented: None is a dash."""
    return "-" if value is None else str(value.quantize(CENT, rounding=decimal.ROUND_HALF_UP))


def _month_of(entry: Mapping[str, Any]) -> str:
    raw = str(_field(entry, "date") or "").strip()
    match = DATE_RE.match(raw)
    if match:
        return "-".join(match.groups())
    match = re.match(r"^\d{1,2}[.\-/](\d{1,2})[.\-/](\d{4})$", raw)  # 15.09.2021
    if match:
        return "%s-%02d" % (match.group(2), int(match.group(1)))
    return ""


def _suggest_month(entries: Iterable[Mapping[str, Any]]) -> str:
    months = sorted({m for m in (_month_of(e) for e in entries) if m})
    if months:
        return months[-1]
    return _dt.date.today().strftime("%Y-%m")


def _month_label(month: str) -> str:
    match = MONTH_RE.match(month or "")
    if not match or not 1 <= int(match.group(2)) <= 12:
        return month or "(bez mjeseca)"
    year, index = match.group(1), int(match.group(2))
    return "%s %s." % (MONTHS_BS[index - 1], year)


def _short(text: Any, limit: int = 70) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


# ----------------------------------------------------------------------------------------------------------------
# evidence store reads (never writes): chain state, last digest, token lookup by SHA-256
# ----------------------------------------------------------------------------------------------------------------

def _last_chain() -> dict[str, Any]:
    """The digest of the newest record, plus how many records exist. Failure is a fact, not a crash."""
    try:
        conn = sqlite3.connect(evidence.DB)
        try:
            row = conn.execute("SELECT chain, id FROM evidence ORDER BY id DESC LIMIT 1").fetchone()
            count = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a missing/unreadable store is reported as unknown
        return {"chain": None, "id": None, "count": 0}
    return {"chain": (row[0] if row else None), "id": (row[1] if row else None), "count": int(count or 0)}


def _tokens_by_sha() -> dict[str, str]:
    """SHA-256 -> newest public token, so a batch row that was stored can link to its /verify page."""
    try:
        conn = sqlite3.connect(evidence.DB)
        try:
            rows = conn.execute(
                "SELECT sha256, token FROM evidence WHERE token IS NOT NULL AND token != '' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return {}
    return {str(sha).lower(): str(token) for sha, token in rows if sha}


def _evidence_state(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """`meta["evidence"]` lets a caller pass a known state (tests, offline); otherwise ask the store."""
    override = (meta or {}).get("evidence")
    if isinstance(override, Mapping):
        return {
            "ok": override.get("ok"),
            "bad_id": override.get("bad_id"),
            "chain": override.get("chain"),
            "count": override.get("count", 0),
        }
    try:
        ok, bad_id = evidence.verify_chain()
    except Exception as exc:  # noqa: BLE001 - report what happened; do not claim a valid chain
        return {"ok": None, "bad_id": None, "chain": None, "count": 0, "error": _short(exc, 120)}
    last = _last_chain()
    status = {}
    try:
        status = evidence.chain_status()
    except Exception:  # noqa: BLE001 - the report stays honest with or without the detail
        status = {}
    return {"ok": bool(ok), "bad_id": bad_id, "chain": last["chain"], "count": last["count"],
            "legacy": status.get("legacy", 0), "legacy_ids": status.get("legacy_ids", []),
            "chained": status.get("chained", 0),
            "total": status.get("total", 0)}


# ----------------------------------------------------------------------------------------------------------------
# problem classification
# ----------------------------------------------------------------------------------------------------------------

def _problem_tags(entry: Mapping[str, Any]) -> list[str]:
    """Short labels for the "problemi" section: no totals / duplicate / iban / items / unreadable / other."""
    tags: list[str] = []
    problems = [str(p) for p in (entry.get("problems") or []) + (entry.get("rule_problems") or [])]
    if entry.get("no_totals"):
        tags.append("no totals")
    for problem in problems:
        low = problem.lower()
        if "iban" in low:
            tag = "iban"
        elif "duplicate" in low:
            tag = "duplicate"
        elif "total" in low:
            tag = "no totals"
        elif "item" in low:
            tag = "items"
        elif "read" in low or "cannot" in low or "error" in low:
            tag = "unreadable"
        else:
            tag = _short(problem, 40)
        if tag not in tags:
            tags.append(tag)
    if entry.get("duplicate_of") and "duplicate" not in tags:
        tags.append("duplicate")
    return tags


# ----------------------------------------------------------------------------------------------------------------
# the report model: computed once, rendered by HTML and (optionally) by reportlab
# ----------------------------------------------------------------------------------------------------------------

def _prepare(entries: Iterable[Mapping[str, Any]], month: str, meta: Mapping[str, Any] | None) -> dict[str, Any]:
    entries = list(entries or [])
    month = month or _suggest_month(entries)
    include_undated = bool((meta or {}).get("include_undated", True))
    tokens = _tokens_by_sha()

    selected = []
    for entry in entries:
        entry_month = _month_of(entry)
        if entry_month == month or (not entry_month and include_undated):
            selected.append(entry)

    rows: list[dict[str, Any]] = []
    counts = {"total": len(selected), "verified": 0, "unverified": 0, "error": 0, "duplicate": 0}
    totals: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "net": ZERO, "vat": ZERO, "total": ZERO}
    )
    problems: dict[str, list[str]] = defaultdict(list)

    for entry in selected:
        verdict = str(entry.get("verdict") or "unverified")
        verdict = verdict if verdict in ("verified", "unverified", "error") else "unverified"
        counts[verdict] += 1
        no_totals = bool(entry.get("no_totals"))
        currency = str(_field(entry, "currency") or "-").strip() or "-"
        net = None if no_totals else _dec(_field(entry, "net_total"))
        vat = None if no_totals else _dec(_field(entry, "vat"))
        total = None if no_totals else _dec(_field(entry, "total"))
        sha = str(entry.get("sha256") or "").strip().lower()
        token = str(entry.get("token") or "").strip() or tokens.get(sha, "")
        tags = _problem_tags(entry)
        if "duplicate" in tags:
            counts["duplicate"] += 1

        rows.append({
            "file": str(entry.get("file") or ""),
            "supplier": str(_field(entry, "supplier") or "-"),
            "invoice_no": str(_field(entry, "invoice_no") or "-"),
            "date": str(_field(entry, "date") or "-"),
            "currency": currency,
            "net": net,
            "vat": vat,
            "total": total,
            "verdict": verdict,
            "problems": tags,
            "sha256": sha,
            "token": token,
        })

        if verdict != "error" and not no_totals and "duplicate" not in tags:
            # A duplicate is the same document twice: counting its amount again would inflate the month's ledger.
            bucket = totals[currency]
            bucket["count"] += 1
            bucket["net"] += net or ZERO
            bucket["vat"] += vat or ZERO
            bucket["total"] += total or ZERO

        if tags:
            label = "%s / %s" % (str(_field(entry, "supplier") or entry.get("file") or "-"),
                                 str(_field(entry, "invoice_no") or "-"))
            detail = "; ".join(str(p) for p in (entry.get("problems") or []) + (entry.get("rule_problems") or []))
            for tag in tags:
                line = "%s: %s" % (label, _short(detail, 120)) if detail else label
                if line not in problems[tag]:
                    problems[tag].append(line)

    state = _evidence_state(meta)
    return {
        "month": month,
        "label": _month_label(month),
        "generated": str((meta or {}).get("generated")
                         or _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
        "title": str((meta or {}).get("title") or "Mjesečni izvještaj za knjigovodstvo"),
        "note": str((meta or {}).get("note") or ""),
        "rows": rows,
        "counts": counts,
        "totals": dict(totals),
        "problems": dict(problems),
        "evidence": state,
        "currency_note": str((meta or {}).get("currency_note")
                             or "PDV je obračunat po stopi od 17% (BiH) tamo gdje je dokument iskazuje. "
                                "Duplikati nisu uključeni u sume."),
    }


# ----------------------------------------------------------------------------------------------------------------
# HTML
# ----------------------------------------------------------------------------------------------------------------

CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; padding: 24px; background: #f5f5f4; color: #1c1917;
       font: 14px/1.45 -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
main { max-width: 1100px; margin: 0 auto; background: #fff; padding: 28px 32px 36px;
       border: 1px solid #e7e5e4; }
h1 { margin: 0 0 4px; font-size: 24px; letter-spacing: -0.01em; }
h2 { margin: 28px 0 10px; font-size: 16px; text-transform: uppercase; letter-spacing: 0.06em;
     color: #44403c; border-bottom: 2px solid #1c1917; padding-bottom: 4px; }
.sub { margin: 0; color: #57534e; }
.badge { display: inline-block; margin-right: 14px; }
.badge b { font-size: 18px; }
table { width: 100%; border-collapse: collapse; margin: 8px 0 4px; }
th, td { padding: 5px 7px; border-bottom: 1px solid #e7e5e4; text-align: left; vertical-align: top; }
th { background: #fafaf9; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; color: #57534e; }
td.num, th.num { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
td.sha { font-family: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace; font-size: 12px; }
td.sha a { color: #1d4ed8; text-decoration: none; }
.verdict { font-weight: 600; white-space: nowrap; }
.verdict.verified { color: #166534; }
.verdict.unverified { color: #92400e; }
.verdict.error { color: #b91c1c; }
.totals { width: auto; min-width: 55%; }
.totals th, .totals td { border-bottom: 1px solid #d6d3d1; }
.totals tr:last-child td { font-weight: 700; border-top: 2px solid #1c1917; border-bottom: none; }
.problems h3 { margin: 14px 0 4px; font-size: 14px; }
.problems ul { margin: 0 0 6px; padding-left: 20px; }
.evidence-ok { color: #166534; font-weight: 700; }
.evidence-bad { color: #b91c1c; font-weight: 700; }
.evidence-unknown { color: #92400e; font-weight: 700; }
code { font-family: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace; font-size: 12px;
       background: #f5f5f4; padding: 1px 4px; border-radius: 3px; overflow-wrap: anywhere; }
.muted { color: #78716c; font-size: 12px; }
.empty { padding: 18px; border: 1px dashed #d6d3d1; color: #57534e; background: #fafaf9; }
footer { margin-top: 30px; padding-top: 12px; border-top: 1px solid #e7e5e4; font-size: 12px; color: #57534e; }
@page { size: A4 portrait; margin: 14mm 12mm 16mm; }
@media print {
  body { background: #fff; color: #000; padding: 0; font-size: 9.5pt; }
  main { max-width: none; border: 0; padding: 0; }
  h1 { font-size: 17pt; }
  h2 { font-size: 11pt; margin: 14pt 0 5pt; border-bottom-color: #000; page-break-after: avoid; }
  a { color: #000; text-decoration: none; }
  table { font-size: 8.5pt; }
  thead { display: table-header-group; }
  tr { page-break-inside: avoid; }
  .empty { border-color: #999; background: #fff; }
  footer { page-break-inside: avoid; }
}
"""


def _sha_cell(row: Mapping[str, Any]) -> str:
    sha = str(row.get("sha256") or "")
    if not sha:
        return "-"
    short = html.escape(sha[:12])
    title = html.escape(sha)
    token = str(row.get("token") or "")
    if not token:
        return '<code title="%s">%s</code>' % (title, short)
    href = "/verify?id=" + html.escape(token, quote=True)
    return '<code title="%s"><a href="%s">%s</a></code>' % (title, href, short)


def _totals_html(totals: Mapping[str, Mapping[str, Any]], note: str) -> str:
    if not totals:
        return '<p class="muted">Nema iznosa za zbrajanje u ovom mjesecu.</p>'
    lines = [
        '<table class="totals">',
        (
            '<thead><tr><th>Valuta</th><th class="num">Faktura</th><th class="num">Neto</th>'
            '<th class="num">PDV</th><th class="num">Ukupno</th></tr></thead><tbody>'
        ),
    ]
    for currency in sorted(totals):
        bucket = totals[currency]
        lines.append(
            "<tr><td>%s</td><td class=\"num\">%d</td><td class=\"num\">%s</td>"
            "<td class=\"num\">%s</td><td class=\"num\">%s</td></tr>"
            % (html.escape(currency), bucket["count"], _money(bucket["net"]),
               _money(bucket["vat"]), _money(bucket["total"]))
        )
    lines.append("</tbody></table>")
    lines.append('<p class="muted">%s</p>' % html.escape(note))
    return "\n".join(lines)


def _problems_html(problems: Mapping[str, list[str]]) -> str:
    if not problems:
        return '<div class="empty">Nema prijavljenih problema u ovom mjesecu.</div>'
    order = ["no totals", "duplicate", "iban", "items", "unreadable"]
    keys = [key for key in order if key in problems] + sorted(k for k in problems if k not in order)
    blocks = ['<div class="problems">']
    for key in keys:
        entries = problems[key]
        blocks.append("<h3>%s <span class=\"muted\">(%d)</span></h3><ul>" % (html.escape(key), len(entries)))
        for line in entries:
            blocks.append("<li>%s</li>" % html.escape(line))
        blocks.append("</ul>")
    blocks.append("</div>")
    return "\n".join(blocks)


def _evidence_html(state: Mapping[str, Any]) -> str:
    ok = state.get("ok")
    if ok is True:
        head = '<p><span class="evidence-ok">Lanac dokaza: ispravan</span> ' \
               "(provjereno preko evidence.verify_chain()).</p>"
    elif ok is False:
        legacy = int(state.get("legacy") or 0)
        if legacy and str(state.get("bad_id")) in [str(x) for x in (state.get("legacy_ids") or [])]:
            head = ('<p><span class="evidence-unknown">Lanac dokaza: %d zapisa je prije CHAIN_V1</span> '
                    "i ne može se provjeriti; %d novijih zapisa je provjereno. "
                    "(Prvi neprovjerljiv: #%s.)</p>" % (legacy, int(state.get("chained") or 0),
                                                        html.escape(str(state.get("bad_id")))))
        else:
            head = ('<p><span class="evidence-bad">Lanac dokaza: PREKINUT</span> na zapisu #%s '
                    "(provjereno preko evidence.verify_chain()).</p>" % html.escape(str(state.get("bad_id"))))
    else:
        head = '<p><span class="evidence-unknown">Lanac dokaza: nije provjeren</span> %s</p>' % html.escape(
            state.get("error") or "skladište dokaza nije dostupno"
        )
    lines = [head]
    chain = state.get("chain")
    if chain:
        lines.append("<p>Zadnji chain digest: <code>%s</code></p>" % html.escape(str(chain)))
    else:
        lines.append('<p class="muted">Nema zapisanog chain digesta (prazno skladište ili zapisi prije CHAIN_V1).</p>')
    if state.get("count"):
        lines.append('<p class="muted">Zapisa u skladištu dokaza: %d.</p>' % int(state["count"]))
    return "\n".join(lines)


def _row_html(row: Mapping[str, Any]) -> str:
    problems = "; ".join(row.get("problems") or [])
    return (
        "<tr>"
        "<td>%s</td>"
        "<td>%s</td>"
        "<td>%s</td>"
        "<td class=\"num\">%s</td>"
        "<td class=\"num\">%s</td>"
        "<td class=\"num\">%s</td>"
        "<td><span class=\"verdict %s\">%s</span></td>"
        "<td>%s</td>"
        "<td class=\"sha\">%s</td>"
        "</tr>"
    ) % (
        html.escape(row["supplier"]),
        html.escape(row["invoice_no"]),
        html.escape(row["date"]),
        html.escape(_money(row["net"])),
        html.escape(_money(row["vat"])),
        html.escape(_money(row["total"])),
        html.escape(row["verdict"]),
        html.escape(row["verdict"]),
        html.escape(_short(problems, 70)) or "-",
        _sha_cell(row),
    )


def build(entries: Iterable[Mapping[str, Any]], month: str = "", meta: Mapping[str, Any] | None = None) -> str:
    """One standalone, print-friendly HTML report for `month` ("YYYY-MM"); undated rows are included by default.

    `meta` may carry `title`, `generated`, `note`, `currency_note`, `include_undated` and an `evidence` override
    ({"ok", "bad_id", "chain", "count"}) used when the caller already knows the chain state.
    """
    model = _prepare(entries, month, meta)
    counts = model["counts"]
    rows = model["rows"]

    counts_html = "".join(
        '<span class="badge">%s <b>%d</b></span>' % (html.escape(label), counts[key])
        for key, label in (
            ("total", "Faktura"),
            ("verified", "Provjereno"),
            ("unverified", "Neprovjereno"),
            ("error", "Greške"),
            ("duplicate", "Duplikati"),
        )
    )

    if rows:
        body = "\n".join(_row_html(row) for row in rows)
        invoices = (
            "<table id=\"invoices\">\n<thead><tr>"
            "<th>Dobavljač</th><th>Broj</th><th>Datum</th>"
            "<th class=\"num\">Neto</th><th class=\"num\">PDV</th><th class=\"num\">Total</th>"
            "<th>Verdict</th><th>Problemi</th><th>SHA-256</th>"
            "</tr></thead>\n<tbody>\n%s\n</tbody>\n</table>" % body
        )
    else:
        invoices = ('<div class="empty">Nema faktura za mjesec %s.</div>'
                    % html.escape(model["label"]))

    note = "<p class=\"sub\">%s</p>" % html.escape(model["note"]) if model["note"] else ""
    title = "%s – %s" % (model["title"], model["label"])

    return """<!DOCTYPE html>
<html lang="bs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%(title)s</title>
<style>%(css)s</style>
</head>
<body>
<main>
<header>
<h1>%(title)s</h1>
<p class="sub">Mjesec: <strong>%(label)s</strong> &middot; generisano %(generated)s</p>
%(note)s
</header>

<section id="summary">
<h2>Sažetak</h2>
<p>%(counts)s</p>
%(totals)s
</section>

<section id="invoices">
<h2>Fakture</h2>
%(invoices)s
</section>

<section id="problems">
<h2>Problemi</h2>
%(problems)s
</section>

<section id="evidence">
<h2>Dokazi</h2>
%(evidence)s
</section>

<footer>
<p>%(footnote)s</p>
<p class="muted">Link vodi na /verify?id=&lt;token&gt;; red bez evidence tokena prikazuje samo SHA-256.</p>
</footer>
</main>
</body>
</html>
""" % {
        "title": html.escape(title),
        "css": CSS,
        "label": html.escape(model["label"]),
        "generated": html.escape(model["generated"]),
        "note": note,
        "counts": counts_html,
        "totals": _totals_html(model["totals"], model["currency_note"]),
        "invoices": invoices,
        "problems": _problems_html(model["problems"]),
        "evidence": _evidence_html(model["evidence"]),
        "footnote": html.escape(FOOTNOTE),
    }


# ----------------------------------------------------------------------------------------------------------------
# optional PDF
# ----------------------------------------------------------------------------------------------------------------

class _HtmlReader:
    """Minimal stdlib HTML -> (title, invoice table rows) reader, used when `to_pdf` gets an HTML string."""

    def __init__(self) -> None:
        from html.parser import HTMLParser

        outer = self

        class Parser(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.title = ""
                self.in_title = False
                self.in_invoice_table = False
                self.in_cell = False
                self.cell: list[str] = []
                self.row: list[str] | None = None
                self.rows: list[list[str]] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag == "title":
                    self.in_title = True
                elif tag == "table" and dict(attrs).get("id") == "invoices":
                    self.in_invoice_table = True
                elif self.in_invoice_table and tag == "tr":
                    self.row = []
                elif self.in_invoice_table and tag in ("td", "th") and self.row is not None:
                    self.in_cell = True
                    self.cell = []

            def handle_endtag(self, tag: str) -> None:
                if tag == "title":
                    self.in_title = False
                elif tag == "table":
                    self.in_invoice_table = False
                elif self.in_invoice_table and tag in ("td", "th") and self.in_cell and self.row is not None:
                    self.row.append(" ".join("".join(self.cell).split()))
                    self.in_cell = False
                elif self.in_invoice_table and tag == "tr" and self.row is not None:
                    if self.row:
                        self.rows.append(self.row)
                    self.row = None

            def handle_data(self, data: str) -> None:
                if self.in_title:
                    self.title += data
                if self.in_cell:
                    self.cell.append(data)

        self._parser = Parser()
        outer.parser = self._parser

    def read(self, text: str) -> tuple[str, list[list[str]]]:
        self.parser.feed(text)
        return self.parser.title.strip(), self.parser.rows


def _pdf_font() -> str:
    """DejaVu when present (č/š/ž/đ), else Helvetica. Registering a missing font is silent, not a crash."""
    candidate = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    bold = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    try:
        if candidate.is_file():
            pdfmetrics.registerFont(TTFont("ReportDejaVu", str(candidate)))
            if bold.is_file():
                pdfmetrics.registerFont(TTFont("ReportDejaVu-Bold", str(bold)))
            return "ReportDejaVu"
    except Exception:  # noqa: BLE001 - a font that cannot be registered is exactly why Helvetica is the fallback
        return "Helvetica"
    return "Helvetica"


def to_pdf(html_or_entries: Any, path: str | Path, *, month: str = "",
           meta: Mapping[str, Any] | None = None) -> str | None:
    """Render the report as PDF with reportlab platypus; returns the written path, or None when unavailable.

    Accepts either the HTML string from `build()` (its invoice table and title are read back) or the entries list.
    A missing `reportlab` is a normal, reported outcome - the HTML report is the promised artefact, the PDF is a
    convenience.
    """
    if not PDF_AVAILABLE:
        return None

    styles = getSampleStyleSheet()
    font = _pdf_font()
    title_style = ParagraphStyle("ReportTitle", parent=styles["Title"], fontName=font, fontSize=15, leading=19)
    body_style = ParagraphStyle("ReportBody", parent=styles["BodyText"], fontName=font, fontSize=9, leading=12)
    cell_style = ParagraphStyle("ReportCell", parent=body_style, fontSize=7.5, leading=9)
    head_style = ParagraphStyle("ReportHead", parent=cell_style, fontName=font, fontSize=7.5,
                                textColor=colors.white)

    if isinstance(html_or_entries, str):
        title, raw_rows = _HtmlReader().read(html_or_entries)
        title = title or "Mjesečni izvještaj"
        story: list[Any] = [Paragraph(html.escape(title), title_style), Spacer(1, 6 * mm)]
        if raw_rows:
            header, body_rows = raw_rows[0], raw_rows[1:]
            table = Table([[Paragraph(html.escape(c), head_style) for c in header]]
                          + [[Paragraph(html.escape(c), cell_style) for c in row] for row in body_rows],
                          repeatRows=1)
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1c1917")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d6d3d1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.append(table)
        else:
            story.append(Paragraph(html.escape("Tabela faktura je prazna."), body_style))
    else:
        model = _prepare(html_or_entries, month, meta)
        story = [
            Paragraph(html.escape("%s – %s" % (model["title"], model["label"])), title_style),
            Spacer(1, 4 * mm),
            Paragraph(html.escape("Faktura: %(total)d · provjereno: %(verified)d · "
                                  "neprovjereno: %(unverified)d · greške: %(error)d" % model["counts"]),
                      body_style),
        ]
        for currency in sorted(model["totals"]):
            bucket = model["totals"][currency]
            story.append(Paragraph(html.escape(
                "%s: neto %s · PDV %s · ukupno %s (%d faktura)"
                % (currency, _money(bucket["net"]), _money(bucket["vat"]), _money(bucket["total"]),
                   bucket["count"])), body_style))
        story.append(Spacer(1, 5 * mm))
        data = [[Paragraph(html.escape(h), head_style) for h in
                 ("Dobavljač", "Broj", "Datum", "Neto", "PDV", "Total", "Verdict", "Problemi", "SHA-256")]]
        for row in model["rows"]:
            data.append([
                Paragraph(html.escape(row["supplier"]), cell_style),
                Paragraph(html.escape(row["invoice_no"]), cell_style),
                Paragraph(html.escape(row["date"]), cell_style),
                Paragraph(html.escape(_money(row["net"])), cell_style),
                Paragraph(html.escape(_money(row["vat"])), cell_style),
                Paragraph(html.escape(_money(row["total"])), cell_style),
                Paragraph(html.escape(row["verdict"]), cell_style),
                Paragraph(html.escape(_short("; ".join(row["problems"]), 45)) or "-", cell_style),
                Paragraph(html.escape(row["sha256"][:12]) or "-", cell_style),
            ])
        table = Table(data, repeatRows=1, colWidths=[38 * mm, 22 * mm, 18 * mm, 18 * mm, 16 * mm, 20 * mm,
                                                     20 * mm, 32 * mm, 22 * mm])
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1c1917")),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d6d3d1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ]))
        story.append(table)
        state = model["evidence"]
        story.append(Spacer(1, 4 * mm))
        if state.get("ok") is True:
            text = "Lanac dokaza: ispravan (evidence.verify_chain())."
        elif state.get("ok") is False:
            text = "Lanac dokaza: PREKINUT na zapisu #%s." % state.get("bad_id")
        else:
            text = "Lanac dokaza: nije provjeren."
        story.append(Paragraph(html.escape(text), body_style))
        story.append(Paragraph(html.escape(FOOTNOTE), body_style))

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(target), pagesize=A4,
        leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm, bottomMargin=12 * mm,
        title="Mjesečni izvještaj", author="GAMA Floor Copilot",
    )
    doc.build(story)
    return str(target)

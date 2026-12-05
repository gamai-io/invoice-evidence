"""gamAI Floor Copilot — minimal HTTP API + single page UI."""
from __future__ import annotations

from pathlib import Path
import hmac
import html
import logging
import os
import re

from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

import inspect_part
import invoice_extract
import evidence
import meta_adapter

# fastapi 0.162 turns on its own telemetry by default and calls opentelemetry's get_logger() with
# positional arguments that the installed opentelemetry-api no longer accepts; the health check then
# fails on an import path this app never uses. Telemetry stays off until the versions are pinned together.
app = FastAPI(title="gamAI Floor Copilot", telemetry={"logs": False})
WEB = Path(__file__).parent / "web"
MAX_UPLOAD = 10 * 1024 * 1024
# Only what the pipeline can actually read. A 10 MB blob of anything else reaches the vision model
# and comes back as a confusing model error instead of "this is not a document".
MAGIC = ((b"%PDF-", "PDF"), (b"\x89PNG\r\n\x1a\n", "PNG"), (b"\xff\xd8\xff", "JPEG"))
API_KEY = os.getenv("FLOOR_API_KEY", "").strip()
DEBUG = os.getenv("FLOOR_DEBUG", "") == "1"
log = logging.getLogger("floor-copilot")


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Optional bearer gate: enforced only when FLOOR_API_KEY is set."""
    if API_KEY and not hmac.compare_digest(x_api_key or "", API_KEY):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (WEB / "index.html").read_text(encoding="utf-8")


@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "meta_configured": meta_adapter.available(),
        "local_vision_model": meta_adapter.LOCAL_VISION_MODEL,
        "local_chat_model": meta_adapter.LOCAL_CHAT_MODEL,
    }


@app.get("/api/evidence/{item_id}")
def api_evidence(item_id: int, k: str = "") -> JSONResponse:
    row = evidence.get(item_id, k)
    if not row:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return JSONResponse(row)


async def _read(file: UploadFile) -> bytes:
    """Read in chunks and stop at the limit, so an oversized upload never lands in RAM whole."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD:
            raise ValueError("file too large (max 10 MB)")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise ValueError("empty file")
    if not any(data.startswith(sig) for sig, _ in MAGIC):
        raise ValueError("unsupported file type: send a PDF, PNG or JPEG")
    return data


@app.post("/api/invoice", dependencies=[Depends(require_api_key)])
async def api_invoice(file: UploadFile = File(...)) -> JSONResponse:
    try:
        data = await _read(file)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    try:
        return JSONResponse(invoice_extract.extract(data))
    except meta_adapter.VisionUnavailable as exc:
        # configuration, not an outage: 503 with the reason and the served models
        log.warning("vision unavailable: %s", exc)
        return JSONResponse({"ok": False, "error": "VisionUnavailable",
                             "detail": str(exc)[:300]}, status_code=503)
    except Exception as exc:  # model/network errors must fail closed
        log.exception("invoice extraction failed")
        body = {"ok": False, "error": type(exc).__name__}
        if DEBUG:
            body["detail"] = str(exc)[:300]
        return JSONResponse(body, status_code=502)


@app.post("/api/inspect", dependencies=[Depends(require_api_key)])
async def api_inspect(file: UploadFile = File(...)) -> JSONResponse:
    try:
        data = await _read(file)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    try:
        return JSONResponse(inspect_part.inspect(data))
    except Exception as exc:
        log.exception("part inspection failed")
        body = {"ok": False, "error": type(exc).__name__}
        if DEBUG:
            body["detail"] = str(exc)[:300]
        return JSONResponse(body, status_code=502)


# --- public verification page: the QR on the paper points here ---------------------------------
# The promise is "scan the document, the QR lands on /verify?id=...". This route reads exactly one
# evidence row by its token and renders it server-side, so the page works in any scanner browser
# without JavaScript. It is deliberately agnostic to how the record was produced: invoice, OCR or
# batch all store the same payload shape.

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
VERIFY_NOTE = "Ova stranica provjerava zapis, ne originalni papir."


def _as_number(value) -> float | None:
    """JSON totals stay numbers or null; text that is not a number never becomes a fake 0."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _money(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def _problem_text(item) -> str:
    """Rule refusals are dicts carrying a code; arithmetic problems are plain strings."""
    if isinstance(item, dict):
        code = str(item.get("code") or "").strip()
        detail = str(item.get("detail") or "").strip()
        if code and detail:
            return f"{code}: {detail}"
        return code or detail or "unspecified problem"
    return str(item)


def _verify_model(token: str) -> dict:
    """One SELECT by token -> the model both the HTML page and the JSON route render."""
    row = evidence.get_by_token(token)
    if row is None:
        return {
            "status": "not_found",
            "verdict": None,
            "sha256": None,
            "totals": {"net": None, "vat": None, "total": None, "currency": None,
                       "computed": False},
            "problems": [],
            "created": None,
            "id": None,
            "supplier": "",
            "invoice_no": "",
            "date": "",
            "kind": "",
            "source": "",
        }
    payload = row["payload"] if isinstance(row["payload"], dict) else {}
    # Records written by the extractor keep the fields under "extracted"; a record stored flat (or by an older
    # caller) still has the same keys at the top level, so fall back instead of showing dashes.
    extracted = payload.get("extracted") if isinstance(payload.get("extracted"), dict) else payload
    problems = [_problem_text(p) for p in (payload.get("problems") or [])]
    problems += [_problem_text(p) for p in (payload.get("rule_problems") or [])]
    verdict = row["verdict"]
    # Fail closed: only the literal 'verified' is verified; anything else is unverified.
    status = "verified" if verdict == "verified" else "unverified"
    return {
        "status": status,
        "verdict": verdict,
        "sha256": row["sha256"],
        "totals": {
            "net": _as_number(extracted.get("net_total")),
            "vat": _as_number(extracted.get("vat")),
            "total": _as_number(extracted.get("total")),
            "currency": str(extracted.get("currency") or "") or None,
            "computed": bool(payload.get("computed")),
        },
        "problems": problems,
        "created": row["created"],
        "id": row["id"],
        "supplier": str(extracted.get("supplier") or ""),
        "invoice_no": str(extracted.get("invoice_no") or ""),
        "date": str(extracted.get("date") or ""),
        "kind": row["kind"],
        "doc_type": str(extracted.get("doc_type") or ""),
        "iban": str(extracted.get("iban") or ""),
        "iban_ok": extracted.get("iban_ok"),
        "source": row["source"] or "",
    }


def _status_banner(model: dict) -> tuple[str, str, str]:
    if model["status"] == "verified":
        return ("VERIFIED", "ok", "Zapis je prošao aritmetičku provjeru i pravila dobavljača.")
    if model["status"] == "unverified":
        return ("UNVERIFIED", "bad", "Zapis postoji, ali provjera nije prošla — problemi su ispod.")
    return ("NOT FOUND", "unknown", "Nema zapisa sa ovim tokenom: dokument nije izdat ovdje ili je token pogrešan.")


def _render_page(*, status: str, css: str, summary: str,
                 fields: list[tuple[str, str]], problems: list[str], footer: str) -> str:
    rows = "".join(
        '<div class="row"><dt>{}</dt><dd{}>{}</dd></div>'.format(
            html.escape(str(label)),
            ' class="hash"' if label == "SHA-256" else "",
            html.escape(str(value)),
        )
        for label, value in fields
    )
    problems_html = ""
    if problems:
        items = "".join(f"<li>{html.escape(p)}</li>" for p in problems)
        problems_html = (f'<section class="problems"><h2>Problemi ({len(problems)})</h2>'
                         f"<ul>{items}</ul></section>")
    template = (WEB / "verify.html").read_text(encoding="utf-8")
    return (template
            .replace("{{STATUS_CLASS}}", css)
            .replace("{{STATUS}}", html.escape(status))
            .replace("{{SUMMARY}}", html.escape(summary))
            .replace("{{FIELDS}}", rows)
            .replace("{{PROBLEMS}}", problems_html)
            .replace("{{FOOTER}}", html.escape(footer)))


def _render_verify(model: dict, token: str) -> str:
    status, css, summary = _status_banner(model)
    if model["status"] == "not_found":
        fields = [("Token", token), ("SHA-256", "—"), ("Vrijeme zapisa (UTC)", "—")]
        footer = "Token nije pronađen u zapisima."
    else:
        currency = f" ({model['totals']['currency']})" if model["totals"]["currency"] else ""
        totals = model["totals"]
        all_zero = all(not totals[key] for key in ("net", "vat", "total"))
        # ZERO_DISPLAY_V1: an unverified record with 0/0/0 did not read zeros, it read nothing.
        # Printing 0.00 next to "UNVERIFIED" says the opposite of what happened.
        show = model["verdict"] == "verified" or not all_zero
        fields = [
            ("Dobavljač", model["supplier"] or "—"),
            ("Broj dokumenta", model["invoice_no"] or "—"),
            ("Datum dokumenta", model["date"] or "—"),
            (f"Neto{currency}", _money(totals["net"]) if show else "— (nije pročitano)"),
            (f"PDV{currency}", _money(totals["vat"]) if show else "—"),
            (f"Ukupno{currency}", _money(totals["total"]) if show else "—"),
            ("SHA-256", model["sha256"] or "—"),
            ("Vrijeme zapisa (UTC)", model["created"] or "—"),
            ("Dokument", model["doc_type"] or "—"),
            ("IBAN", (model["iban"] or "—") + ("" if model["iban_ok"] is None else
                                              (" (mod-97 ok)" if model["iban_ok"] else " (mod-97 FAILED)"))),
            ("Tip zapisa", model["kind"] or "—"),
            ("Izvor", model["source"] or "—"),
        ]
        if model["totals"]["computed"]:
            fields.append(("Napomena", "stavke koje dokument nije ispisao su izračunate"))
        footer = f"Zapis #{model['id']} · token {token}"
    return _render_page(status=status, css=css, summary=summary,
                        fields=fields, problems=model["problems"], footer=footer)


@app.get("/verify", response_class=HTMLResponse)
def verify_page(id: str = "") -> HTMLResponse:
    """The QR target: `/verify?id=<token>`, server-rendered, no JavaScript required."""
    token = (id or "").strip()
    if not token:
        page = _render_page(
            status="BAD REQUEST", css="unknown",
            summary="Nedostaje token. QR na dokumentu nosi link /verify?id=<token>.",
            fields=[("Zahtjev", "nema ?id= parametra")], problems=[],
            footer="Pošalji token iz QR koda, npr. /verify?id=AbCdEfGhIjKlMnOp.")
        return HTMLResponse(page, status_code=400)
    if not TOKEN_RE.fullmatch(token):
        page = _render_page(
            status="BAD REQUEST", css="unknown",
            summary="Token nije ispravnog oblika: 16–64 slova, cifre, crtica ili donja crta.",
            fields=[], problems=[], footer="Token nije provjeravan.")
        return HTMLResponse(page, status_code=400)
    model = _verify_model(token)
    page = _render_verify(model, token)
    return HTMLResponse(page, status_code=404 if model["status"] == "not_found" else 200)


@app.get("/verify/{token}.json")
def verify_json(token: str) -> JSONResponse:
    """Machine-readable twin of the page: same single SELECT, same numbers, stable field names."""
    token = (token or "").strip()
    if not TOKEN_RE.fullmatch(token):
        return JSONResponse(
            {"status": "invalid_token", "detail": "token must match ^[A-Za-z0-9_-]{16,64}$"},
            status_code=400,
        )
    model = _verify_model(token)
    if model["status"] == "not_found":
        return JSONResponse({"status": "not_found"}, status_code=404)
    return JSONResponse(model)

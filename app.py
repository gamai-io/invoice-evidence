"""gamAI Floor Copilot — minimal HTTP API + single page UI."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import hmac
import html
import logging
import os
import re

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

import inspect_part
import invoice_extract
import evidence
import meta_adapter
import config

DEBUG = os.getenv("FLOOR_DEBUG", "") == "1"
log = logging.getLogger("floor-copilot")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The evidence store is created by evidence.py; this process only reports a world-readable file
    # instead of silently serving plaintext tokens from a 0644 database.
    warning = config.db_permissions_warning(evidence.DB)
    if warning:
        log.warning("%s", warning)
    yield


# fastapi 0.162 turns on its own telemetry by default and calls opentelemetry's get_logger() with
# positional arguments that the installed opentelemetry-api no longer accepts; the health check then
# fails on an import path this app never uses. Telemetry stays off until the versions are pinned together.
app = FastAPI(title="gamAI Floor Copilot", telemetry={"logs": False}, lifespan=lifespan)
WEB = Path(__file__).parent / "web"
MAX_UPLOAD = 10 * 1024 * 1024
# Only what the pipeline can actually read. A 10 MB blob of anything else reaches the vision model
# and comes back as a confusing model error instead of "this is not a document".
MAGIC = ((b"%PDF-", "PDF"), (b"\x89PNG\r\n\x1a\n", "PNG"), (b"\xff\xd8\xff", "JPEG"))


def require_api_key(x_api_key: str | None = Header(default=None),
                    authorization: str | None = Header(default=None)) -> None:
    """Fail closed on /api/*: no configured key is a configuration error, not "open by default".

    Accepts `X-API-Key: <key>` or `Authorization: Bearer <key>`. A missing or wrong key is 401; a
    server with no key at all is 503, because the operator has to set one before traffic is served.
    """
    expected = config.api_key()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="API key is not configured: set FLOOR_API_KEY (or GAMA_API_KEY) before serving /api/*. "
                   "/health stays public.",
        )
    supplied = (x_api_key or "").strip()
    if not supplied and authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            supplied = value.strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="unauthorized",
                            headers={"WWW-Authenticate": "Bearer"})


@app.middleware("http")
async def guard(request: Request, call_next):
    """Per-IP limit on /api/* plus no-store/nosniff on the token-bearing /verify responses."""
    path = request.url.path
    if path.startswith("/api/"):
        client_ip = request.client.host if request.client else ""
        allowed, retry_after = config.check_rate(client_ip)
        if not allowed:
            log.warning("rate limit hit by %s on %s", client_ip or "unknown", path)
            return JSONResponse(
                {"ok": False, "error": "rate_limited",
                 "detail": f"too many requests; retry in {retry_after}s"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
    response = await call_next(request)
    if path == "/verify" or path.startswith("/verify/"):
        # The URL carries the access token: never keep it in a browser cache, proxy or Referer.
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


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


@app.get("/api/evidence/{item_id}", dependencies=[Depends(require_api_key)])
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


def _mask_token(token: str) -> str:
    """The last four characters only: enough to correlate paper and screen, useless as a credential."""
    return f"…{token[-4:]}" if token else "—"


def _row_value(row, key: str, default=None):
    """Read a field whether evidence.get_by_token returns a dict (now) or a row object (later)."""
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _expiry_text(value) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value
    parsed = config.parse_expiry(value)
    return parsed.isoformat().replace("+00:00", "Z") if parsed else str(value)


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
            "expires_at": None,
        }
    payload = _row_value(row, "payload")
    payload = payload if isinstance(payload, dict) else {}
    # The token's own lifetime is kept in the payload (TOKEN_EXPIRY_V1). `row["expires_at"]` is the
    # record's legal retention date, which is years away and must not be used as a token lifetime;
    # it is only the fallback for rows written before the marker existed.
    token_expiry = payload.get(config.TOKEN_EXPIRY_FIELD) or _row_value(row, config.TOKEN_EXPIRY_FIELD)
    effective_expiry = token_expiry or _row_value(row, "expires_at")
    expires_at = _expiry_text(effective_expiry)
    if config.is_expired(effective_expiry):
        # EXPIRY_V1: an expired token shows nothing. Returning the record "because it exists" would
        # make the expiry decorative.
        return {
            "status": "expired",
            "expires_at": expires_at,
            "created": _row_value(row, "created"),
            "id": _row_value(row, "id"),
        }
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
        "expires_at": expires_at or None,
    }


def _status_banner(model: dict) -> tuple[str, str, str]:
    if model["status"] == "verified":
        return ("VERIFIED", "ok", "Zapis je prošao aritmetičku provjeru i pravila dobavljača.")
    if model["status"] == "unverified":
        return ("UNVERIFIED", "bad", "Zapis postoji, ali provjera nije prošla — problemi su ispod.")
    if model["status"] == "expired":
        return ("EXPIRED", "unknown",
                "Token je istekao i zapis se više ne prikazuje. Zatražite novi link od izdavaoca.")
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
        fields = [("Token", _mask_token(token)), ("SHA-256", "—"), ("Vrijeme zapisa (UTC)", "—")]
        footer = "Token nije pronađen u zapisima."
    elif model["status"] == "expired":
        # Nothing from the record is printed: an expired link proves only that a record once existed.
        fields = [
            ("Token", _mask_token(token)),
            ("Važio do (UTC)", model["expires_at"] or "—"),
            ("Vrijeme zapisa (UTC)", model["created"] or "—"),
        ]
        footer = "Token je istekao; podaci iz zapisa se ne prikazuju."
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
        if model.get("expires_at"):
            fields.append(("Token važi do (UTC)", model["expires_at"]))
        # MASK_TOKEN_V1: the full token is a credential; the paper already carries it in the QR.
        footer = f"Zapis #{model['id']} · token {_mask_token(token)}"
    problems = model["problems"] if model["status"] not in ("expired", "not_found") else []
    return _render_page(status=status, css=css, summary=summary,
                        fields=fields, problems=problems, footer=footer)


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
    if model["status"] == "expired":
        return HTMLResponse(page, status_code=410)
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
    if model["status"] == "expired":
        return JSONResponse(
            {"status": "expired",
             "detail": "the access token has expired; the record is no longer served",
             "expires_at": model.get("expires_at")},
            status_code=410,
        )
    return JSONResponse(model)

"""Runtime configuration for the HTTP API: auth, token lifetime, rate limit, database permissions.

Values are read from the environment on every call instead of being cached at import. The service
starts either from uvicorn or from the test client, and both change the environment at different
times; an import-time snapshot is how "auth is on" quietly turns out to be false in production.

Environment:
    FLOOR_API_KEY / GAMA_API_KEY   required to serve /api/*; no key means 503, never an open API
    FLOOR_TOKEN_DAYS               token lifetime for new records (default 365)
    FLOOR_RATE_LIMIT               requests per minute per client IP on /api/* (default 30, 0 = off)
"""
from __future__ import annotations

import inspect as _inspect
import logging
import os
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("floor-copilot")

DEFAULT_TOKEN_DAYS = 365
DEFAULT_RATE_PER_MIN = 30
RATE_WINDOW_S = 60.0


# --- authentication ---------------------------------------------------------------------------

def api_key() -> str:
    """The configured API key, or '' when the operator has not set one.

    Both names are accepted because the deployment inherits either FLOOR_* (this product) or
    GAMA_* (the shared lab). A key that is only whitespace counts as not configured.
    """
    return (os.getenv("FLOOR_API_KEY") or os.getenv("GAMA_API_KEY") or "").strip()


# --- token lifetime ---------------------------------------------------------------------------

def token_days() -> int:
    """Lifetime of a new access token in days. Bad input falls back to the documented default."""
    raw = os.getenv("FLOOR_TOKEN_DAYS", "").strip()
    if not raw:
        return DEFAULT_TOKEN_DAYS
    try:
        days = int(raw)
    except ValueError:
        log.warning("FLOOR_TOKEN_DAYS=%r is not an integer; using %d days", raw, DEFAULT_TOKEN_DAYS)
        return DEFAULT_TOKEN_DAYS
    if days <= 0:
        log.warning("FLOOR_TOKEN_DAYS=%r must be positive; using %d days", raw, DEFAULT_TOKEN_DAYS)
        return DEFAULT_TOKEN_DAYS
    return days


def token_expiry_at(now: datetime | None = None) -> str:
    """ISO-8601 UTC expiry for a record created now, e.g. ``2027-12-05T22:00:00Z``."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    expiry = moment + timedelta(days=token_days())
    return expiry.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_expiry(value) -> datetime | None:
    """Parse a stored expiry into an aware UTC datetime, or None when it is empty/unreadable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def is_expired(value, now: datetime | None = None) -> bool:
    """True when the token's stored expiry has passed.

    Fail closed: a non-empty value that cannot be parsed is treated as expired, because a broken
    expiry must not become a token that never dies. An empty value (rows written before expiry
    existed) is not expired - there is simply nothing to compare.
    """
    if value is None or value == "":
        return False
    moment = parse_expiry(value)
    if moment is None:
        log.warning("evidence row has an unreadable expires_at=%r; treating it as expired", value)
        return True
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return moment <= current


TOKEN_EXPIRY_FIELD = "token_expires_at"


def add_evidence(kind: str, data: bytes, payload: dict, verdict: str, source: str = "") -> dict:
    """Store a record through `evidence.add` with the token's own expiry recorded.

    Two dates are easy to confuse and must stay separate:
    * `evidence.expires_at` is the *retention* date of the record (the law asks for 10 years);
    * this marker is how long the *access token* stays valid (default 365 days).

    The marker travels in the payload so it needs no schema change from evidence.py, which owns the
    table. If a future store does accept an `expires_at` keyword, it is passed as well.
    """
    import evidence

    body = dict(payload or {})
    body.setdefault(TOKEN_EXPIRY_FIELD, token_expiry_at())
    kwargs: dict = {"source": source}
    try:
        parameters = _inspect.signature(evidence.add).parameters
    except (TypeError, ValueError):  # builtins or a mock without signature
        parameters = {}
    if "expires_at" in parameters:
        kwargs["expires_at"] = body[TOKEN_EXPIRY_FIELD]
    return evidence.add(kind, data, body, verdict, **kwargs)


# --- rate limiting ----------------------------------------------------------------------------

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def rate_per_min() -> int:
    raw = os.getenv("FLOOR_RATE_LIMIT", "").strip()
    if not raw:
        return DEFAULT_RATE_PER_MIN
    try:
        limit = int(raw)
    except ValueError:
        log.warning("FLOOR_RATE_LIMIT=%r is not an integer; using %d", raw, DEFAULT_RATE_PER_MIN)
        return DEFAULT_RATE_PER_MIN
    return max(0, limit)


def check_rate(client_ip: str, now: float | None = None) -> tuple[bool, int]:
    """Sliding one-minute window per client IP.

    Returns ``(allowed, retry_after_seconds)``. The limiter is in-memory and per process: enough to
    stop a crawler or a loop from spending model calls, not a substitute for a proxy with a shared
    counter when several workers run behind one host.
    """
    limit = rate_per_min()
    if limit <= 0:
        return True, 0
    moment = time.monotonic() if now is None else now
    cutoff = moment - RATE_WINDOW_S
    key = client_ip or "unknown"
    with _hits_lock:
        hits = _hits.setdefault(key, [])
        hits[:] = [t for t in hits if t > cutoff]
        if len(hits) >= limit:
            retry_after = max(1, int(RATE_WINDOW_S - (moment - hits[0])) + 1)
            return False, retry_after
        hits.append(moment)
    return True, 0


def reset_rate_limits() -> None:
    """Drop all counters (used by tests and after a configuration change)."""
    with _hits_lock:
        _hits.clear()


# --- database permissions ---------------------------------------------------------------------

def db_permissions_warning(path: str | Path) -> str | None:
    """A warning when the evidence database is readable by group/other, else None.

    The store holds plaintext access tokens and invoice data. This only reports the mode; the file
    belongs to evidence.py and changing it from here would fight the module that creates it.
    """
    target = Path(path)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        return None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        return (
            f"evidence database {target} has mode {mode:04o}; it holds plaintext access tokens and "
            f"invoice data. Fix with: chmod 600 {target} && chmod 700 {target.parent}"
        )
    return None

"""Evidence store: every automated result must be verifiable."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# HISTORY_V1: the "same invoice, different month" lookup reuses the batch duplicate rules, so an invoice that is
# already in the store is found with exactly the same normalisation the in-batch check uses. Imported instead of
# copied: two normalisers would drift and one of them would start missing invoices.
import archive
import checks

DB = Path(os.getenv("EVIDENCE_DB", "db/evidence.sqlite3"))

# RETENTION_V1 (2026-12-05): Zakon o računovodstvu FBiH 15/21 čl. 48/49 keeps bookkeeping records 10 years.
# Before this the store kept only the SHA-256 and the extracted payload - enough to prove "seen", not enough to
# hand the original document to an inspector. `add()` now writes the bytes to `archive` and records when they may
# be destroyed. `retain_years=0` means "no automatic expiry" (a caller that manages retention itself).
DEFAULT_RETENTION_YEARS = 10
PURGED_PAYLOAD = {"purged": True}

# LOCK_V1 (2026-12-05): two bookkeepers can point a batch at the same `--store` database (or a backup/antivirus
# can hold a lock for a few seconds). Without a busy timeout the second writer dies with `database is locked`;
# WAL lets readers (`verify_chain`, `/verify`) keep reading while one writer commits.
BUSY_TIMEOUT_MS = 10000


def _conn() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None: transactions are explicit, so `add()` can hold BEGIN IMMEDIATE around
    # (read previous chain + insert) without sqlite3 opening an implicit one at the first SELECT.
    c = sqlite3.connect(DB, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    c.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    try:
        c.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        # a read-only or network filesystem keeps its journal mode; the busy timeout still applies
        pass
    c.execute(
        """CREATE TABLE IF NOT EXISTS evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created TEXT DEFAULT CURRENT_TIMESTAMP,
            kind TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            source TEXT,
            payload TEXT,
            verdict TEXT NOT NULL,
            token TEXT,
            prev_chain TEXT,
            chain TEXT,
            expires_at TEXT,
            purged_at TEXT,
            chain_body TEXT
        )"""
    )
    cols = {row[1] for row in c.execute("PRAGMA table_info(evidence)")}
    if "token" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN token TEXT")
    if "prev_chain" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN prev_chain TEXT")
    if "chain" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN chain TEXT")
    # RETENTION_V1 migration: an existing store gains the retention columns in place, no rebuild.
    if "expires_at" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN expires_at TEXT")
    if "purged_at" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN purged_at TEXT")
    # CHAIN_IMMUTABLE_V1 (2026-12-05): the chain has always hashed the *intake* payload text. Purging replaces
    # the payload with {"purged": true}, which would otherwise break `verify_chain` for that row and (through the
    # next row's prev_chain) for every row after it. `chain_body` keeps the text the chain was built on, so the
    # audit trail stays exactly what was recorded; `verify_chain` still recomputes the same hash, unchanged.
    if "chain_body" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN chain_body TEXT")
        # Backfill: old rows hashed `payload` (or "" when it was NULL), which is what chain_body now holds.
        c.execute("UPDATE evidence SET chain_body=COALESCE(payload, '') WHERE chain_body IS NULL")
    return c


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    """An ISO timestamp from the database or from `purge_expired(now=...)`; None when it is not one."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _retention_years(retain_years: int | None) -> int | None:
    """Explicit argument wins; None means the configured default; 0 means "keep forever, no automatic purge"."""
    if retain_years is None:
        raw = os.getenv("FLOOR_RETENTION_YEARS", str(DEFAULT_RETENTION_YEARS))
        try:
            retain_years = int(raw)
        except (TypeError, ValueError):
            retain_years = DEFAULT_RETENTION_YEARS
    try:
        years = int(retain_years)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"retain_years must be an integer, got {retain_years!r}") from exc
    if years < 0:
        raise ValueError(f"retain_years must be >= 0, got {years}")
    return years or None


def _expires_at(now: datetime, years: int | None) -> str | None:
    """`now` + `years`, ISO-8601 UTC. Feb 29 falls back to Feb 28 in a non-leap target year."""
    if not years:
        return None
    try:
        target = now.replace(year=now.year + years)
    except ValueError:
        target = now.replace(year=now.year + years, day=28)
    return target.isoformat()


def add(kind: str, data: bytes, payload: dict[str, Any], verdict: str,
        source: str = "", retain_years: int | None = None) -> dict[str, Any]:
    """Store evidence and return a public id plus an unguessable access token.

    `verdict` is 'verified' or 'unverified' (fail closed). The token prevents
    enumeration of other users' uploads through /api/evidence/{id}.

    RETENTION_V1: the original bytes are written to `archive` under their SHA-256, and `expires_at` records how
    long they must be kept. `retain_years=None` uses `FLOOR_RETENTION_YEARS` (default 10); `0` means no automatic
    expiry. If the archive is disabled (`FLOOR_ARCHIVE=0`) or fails, `add` fails closed rather than pretending
    the original was kept.
    """
    token = secrets.token_urlsafe(12)
    digest = sha256_bytes(data)
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    years = _retention_years(retain_years)
    expires_at = _expires_at(_now(), years)
    archived = False
    if archive.enabled():
        # Any OSError propagates: a legal archive that silently loses the file is worse than a failed intake.
        stored = archive.put(data)
        archived = stored == digest
        if not archived:                                 # pragma: no cover - only on a broken hash
            raise RuntimeError("archive digest does not match sha256")
    c = _conn()
    # CHAIN_V1: every record commits to the one before it, so deleting or editing a row in the middle
    # breaks the chain at that id instead of leaving the store looking consistent.
    # CHAIN_ATOMIC_V1 (2026-12-05): the previous digest is read and the new row written inside one
    # BEGIN IMMEDIATE transaction. Before this, two writers both read the same `prev_chain` and both appended
    # a row pointing at it - the chain forked and `verify_chain` reported the second row as tampered. Under
    # IMMEDIATE the second writer waits for the first commit (up to busy_timeout) and links to its digest.
    try:
        c.execute("BEGIN IMMEDIATE")
        prev = c.execute("SELECT chain FROM evidence ORDER BY id DESC LIMIT 1").fetchone()
        prev_chain = (prev[0] or "") if prev else ""
        chain = sha256_bytes(("|".join([prev_chain, kind, digest, source or "", body, verdict, token])).encode("utf-8"))
        cur = c.execute(
            "INSERT INTO evidence(kind, sha256, source, payload, verdict, token, prev_chain, chain,"
            " expires_at, chain_body) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kind, digest, source, body, verdict, token, prev_chain, chain, expires_at, body),
        )
        c.execute("COMMIT")
    except BaseException:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()
    return {"id": int(cur.lastrowid), "token": token, "archived": archived,
            "expires_at": expires_at}


def get_by_token(token: str) -> dict[str, Any] | None:
    """One lookup by the public token, which is what the QR on the paper points at.

    Same shape as `get()`, but keyed by token alone: the verifier does not know the row id,
    and a single SELECT keeps the public page from turning into an enumeration oracle.
    """
    if not token:
        return None
    c = _conn()
    row = c.execute(
        "SELECT id, created, kind, sha256, source, payload, verdict, token, expires_at, purged_at"
        " FROM evidence WHERE token=?",
        (token,),
    ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "created": row[1],
        "kind": row[2],
        "sha256": row[3],
        "source": row[4],
        "payload": json.loads(row[5]),
        "verdict": row[6],
        "expires_at": row[8],
        "purged_at": row[9],
        "archived": archive.exists(row[3]),
    }


def get(item_id: int, token: str = "") -> dict[str, Any] | None:
    c = _conn()
    row = c.execute(
        "SELECT id, created, kind, sha256, source, payload, verdict, token, expires_at, purged_at"
        " FROM evidence WHERE id=?",
        (item_id,),
    ).fetchone()
    if not row or not row[7] or not secrets.compare_digest(str(row[7]), str(token)):
        return None
    return {
        "id": row[0],
        "created": row[1],
        "kind": row[2],
        "sha256": row[3],
        "source": row[4],
        "payload": json.loads(row[5]),
        "verdict": row[6],
        "expires_at": row[8],
        "purged_at": row[9],
        "archived": archive.exists(row[3]),
    }


def verify_chain() -> tuple[bool, int | None]:
    """Recompute the chain and return (ok, first bad id).

    A row whose stored digest does not match its fields is reported at that id. Rows written before
    CHAIN_V1 have no digest; they are reported as the first gap rather than silently accepted.
    """
    c = _conn()
    rows = c.execute(
        "SELECT id, kind, sha256, source, payload, verdict, token, prev_chain, chain, chain_body, purged_at"
        " FROM evidence ORDER BY id"
    ).fetchall()
    prev = ""
    for row in rows:
        item_id, kind, digest, source, payload, verdict, token, prev_chain, chain, chain_body, purged_at = row
        if not chain:
            return False, int(item_id)
        # The chain always hashes what was recorded at intake (`chain_body`). Purging changes `payload` to
        # {"purged": true} and sets `purged_at`; the audit trail still describes the original record.
        body = chain_body if chain_body is not None else (payload or "")
        expected = sha256_bytes(("|".join([prev, kind, digest, source or "", body or "", verdict, token or ""])).encode("utf-8"))
        if chain != expected or (prev_chain or "") != prev:
            return False, int(item_id)
        # A live row whose payload no longer matches what the chain committed to is an edit, not a purge.
        if purged_at is None and (payload or "") != body:
            return False, int(item_id)
        prev = chain
    return True, None


def _public_row(row: tuple) -> dict[str, Any]:
    """One stored record as a dict, with the file name the payload carries (or `evidence#<id>` when it does not).

    Old rows were written before the payload kept a `file` field; they still identify the document by id, and a
    caller must never be handed `None` as "where this was seen before".
    """
    item_id, created, kind, digest, source, payload_text, verdict = row
    try:
        payload = json.loads(payload_text) if payload_text else {}
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "id": int(item_id),
        "created": created,
        "kind": kind,
        "sha256": digest,
        "source": source,
        "verdict": verdict,
        "payload": payload,
        "file": str(payload.get("file") or "") or f"evidence#{int(item_id)}",
    }


def _payload_fields(payload: dict[str, Any]) -> tuple[str, str]:
    """(supplier, invoice_no) from a stored payload, whether it is nested under `extracted` or flat."""
    extracted = payload.get("extracted")
    if not isinstance(extracted, dict):
        extracted = payload
    return str(extracted.get("supplier") or ""), str(extracted.get("invoice_no") or "")


def _matching_rows(where: str, params: tuple) -> list[dict[str, Any]]:
    c = _conn()
    rows = c.execute(
        "SELECT id, created, kind, sha256, source, payload, verdict FROM evidence "
        + (f"WHERE {where} " if where else "") + "ORDER BY id",
        params,
    ).fetchall()
    return [_public_row(row) for row in rows]


def find_by_key(supplier: Any, invoice_no: Any) -> list[dict[str, Any]]:
    """Earlier records with the same normalised (supplier, invoice number), oldest first.

    The key is built by `checks._norm_text` / `checks._norm_invoice` - the same functions `find_duplicates` uses,
    so "Žabljak" matches "Zabljak" and "214/26" does not match "214-26" exactly as in the in-batch check. A record
    with no readable number cannot be matched by key and is skipped, again like `find_duplicates`.
    """
    number = checks._norm_invoice(invoice_no)
    if not number:
        return []
    wanted_supplier = checks._norm_text(supplier)
    matches: list[dict[str, Any]] = []
    for record in _matching_rows("", ()):
        got_supplier, got_number = _payload_fields(record["payload"])
        if checks._norm_invoice(got_number) != number:
            continue
        if checks._norm_text(got_supplier) != wanted_supplier:
            continue
        matches.append(record)
    return matches


def find_by_sha(sha256: Any) -> list[dict[str, Any]]:
    """Earlier records with the same SHA-256, oldest first (identical bytes are the same document)."""
    digest = str(sha256 or "").strip().lower()
    if not digest:
        return []
    return _matching_rows("sha256=?", (digest,))


def chain_status() -> dict:
    """Verify the chain and separate "tampered" from "written before the chain existed".

    A store that has rows from before CHAIN_V1 always fails verify_chain() at the first of them; that is a
    known gap, not evidence of editing. Callers can now say which one they are looking at.
    """
    c = _conn()
    rows = c.execute("SELECT id, chain FROM evidence ORDER BY id").fetchall()
    legacy = [int(r[0]) for r in rows if not r[1]]
    ok, bad = verify_chain()
    return {
        "ok": ok,
        "first_bad": bad,
        "legacy": len(legacy),
        "legacy_ids": legacy[:10],
        "total": len(rows),
        "chained": len(rows) - len(legacy),
    }


def list_expired(now: Any = None) -> list[dict[str, Any]]:
    """Rows whose retention period has run out and that still hold their original (not purged yet).

    Shared by `purge_expired` and `tools/purge.py --dry-run`, so the preview and the real run can never
    disagree on what is due. A row with `expires_at` NULL (`retain_years=0`) never appears.
    """
    now_dt = _parse_dt(now) or _now()
    c = _conn()
    rows = c.execute(
        "SELECT id, sha256, expires_at, created FROM evidence"
        " WHERE purged_at IS NULL AND expires_at IS NOT NULL ORDER BY id"
    ).fetchall()
    due: list[dict[str, Any]] = []
    for item_id, digest, expires_at, created in rows:
        when = _parse_dt(expires_at)
        if when is not None and when <= now_dt:
            due.append({"id": int(item_id), "sha256": digest, "expires_at": expires_at, "created": created})
    return due


def purge_expired(now: Any = None, dry_run: bool = False) -> int:
    """Destroy originals whose retention period is over, without breaking the chain.

    A row is *not* deleted: deleting it would leave a gap and `verify_chain` would report every later row as
    tampered. Instead the blob is removed, `purged_at` is set and `payload` becomes {"purged": true}; the chain
    hash covers `chain_body`, so `verify_chain()` still returns (True, None).

    A blob is shared by every row with the same SHA-256, so it is deleted only when no live row still needs it:
    the same invoice stored twice with two different retention dates keeps its bytes until both are due.

    `dry_run=True` counts what would go and touches nothing. Returns the number of rows purged (or due, for a
    dry run).
    """
    due = list_expired(now)
    if dry_run:
        return len(due)
    now_dt = _parse_dt(now) or _now()
    stamp = now_dt.isoformat()
    count = 0
    c = _conn()
    for entry in due:
        item_id, digest = entry["id"], entry["sha256"]
        try:
            c.execute("BEGIN IMMEDIATE")
            fresh = c.execute(
                "SELECT purged_at, expires_at FROM evidence WHERE id=?", (item_id,)
            ).fetchone()
            when = _parse_dt(fresh[1]) if fresh else None
            if not fresh or fresh[0] or when is None or when > now_dt:
                c.execute("ROLLBACK")
                continue
            c.execute(
                "UPDATE evidence SET payload=?, purged_at=? WHERE id=?",
                (json.dumps(PURGED_PAYLOAD), stamp, item_id),
            )
            # Only when no other live row points at these bytes may the blob go.
            live = c.execute(
                "SELECT COUNT(*) FROM evidence WHERE sha256=? AND purged_at IS NULL", (digest,)
            ).fetchone()[0]
            c.execute("COMMIT")
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        if live == 0:
            archive.purge(digest)
        count += 1
    c.close()
    return count

"""Evidence store: every automated result must be verifiable."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Any

# HISTORY_V1: the "same invoice, different month" lookup reuses the batch duplicate rules, so an invoice that is
# already in the store is found with exactly the same normalisation the in-batch check uses. Imported instead of
# copied: two normalisers would drift and one of them would start missing invoices.
import checks

DB = Path(os.getenv("EVIDENCE_DB", "db/evidence.sqlite3"))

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
            chain TEXT
        )"""
    )
    cols = {row[1] for row in c.execute("PRAGMA table_info(evidence)")}
    if "token" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN token TEXT")
    if "prev_chain" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN prev_chain TEXT")
    if "chain" not in cols:
        c.execute("ALTER TABLE evidence ADD COLUMN chain TEXT")
    return c


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def add(kind: str, data: bytes, payload: dict[str, Any], verdict: str,
        source: str = "") -> dict[str, Any]:
    """Store evidence and return a public id plus an unguessable access token.

    `verdict` is 'verified' or 'unverified' (fail closed). The token prevents
    enumeration of other users' uploads through /api/evidence/{id}.
    """
    token = secrets.token_urlsafe(12)
    digest = sha256_bytes(data)
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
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
            "INSERT INTO evidence(kind, sha256, source, payload, verdict, token, prev_chain, chain)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (kind, digest, source, body, verdict, token, prev_chain, chain),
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
    return {"id": int(cur.lastrowid), "token": token}


def get_by_token(token: str) -> dict[str, Any] | None:
    """One lookup by the public token, which is what the QR on the paper points at.

    Same shape as `get()`, but keyed by token alone: the verifier does not know the row id,
    and a single SELECT keeps the public page from turning into an enumeration oracle.
    """
    if not token:
        return None
    c = _conn()
    row = c.execute(
        "SELECT id, created, kind, sha256, source, payload, verdict, token FROM evidence WHERE token=?",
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
    }


def get(item_id: int, token: str = "") -> dict[str, Any] | None:
    c = _conn()
    row = c.execute(
        "SELECT id, created, kind, sha256, source, payload, verdict, token FROM evidence WHERE id=?",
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
    }


def verify_chain() -> tuple[bool, int | None]:
    """Recompute the chain and return (ok, first bad id).

    A row whose stored digest does not match its fields is reported at that id. Rows written before
    CHAIN_V1 have no digest; they are reported as the first gap rather than silently accepted.
    """
    c = _conn()
    rows = c.execute(
        "SELECT id, kind, sha256, source, payload, verdict, token, prev_chain, chain FROM evidence ORDER BY id"
    ).fetchall()
    prev = ""
    for row in rows:
        item_id, kind, digest, source, payload, verdict, token, prev_chain, chain = row
        if not chain:
            return False, int(item_id)
        expected = sha256_bytes(("|".join([prev, kind, digest, source or "", payload or "", verdict, token or ""])).encode("utf-8"))
        if chain != expected or (prev_chain or "") != prev:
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

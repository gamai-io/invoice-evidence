"""Read invoices from a mailbox — attachments only, read-only, and never a reply.

The distributor's invoices arrive by email, not in a folder. This module polls one
IMAP folder, saves the allowed attachments to a directory the batch tool already
understands, and records which messages it has seen. It does not mark messages as
read, does not open links, does not send anything, and ignores the body.

Testing against a real mailbox is deliberately not part of this module: the tests
build messages in memory and pass a fake connection, so nothing here can send mail
or touch somebody's inbox by accident.
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import json
import re
import ssl
from dataclasses import dataclass, field
from email import policy
from pathlib import Path
from typing import Any, Callable, Iterable

ALLOWED_TYPES = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
}
MAX_ATTACHMENT = 10 * 1024 * 1024
STATE_VERSION = 1
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class Settings:
    host: str
    user: str
    password: str
    folder: str = "INBOX"
    port: int = 993
    use_ssl: bool = True
    allow_from: tuple[str, ...] = ()
    out_dir: Path = Path("inbox")
    state_path: Path = Path("inbox/state.json")
    timeout: int = 30
    extra: dict[str, Any] = field(default_factory=dict)


def _safe_name(name: str, fallback: str) -> str:
    cleaned = SAFE_NAME.sub("_", name or "").strip("._") or fallback
    return cleaned[:120]


def _allowed_sender(sender: str, allow_from: Iterable[str]) -> bool:
    allowed = [item.lower().strip() for item in allow_from if item and item.strip()]
    if not allowed:
        return True
    address = (sender or "").lower()
    return any(item in address for item in allowed)


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": STATE_VERSION, "seen": []}
    if not isinstance(data, dict) or not isinstance(data.get("seen"), list):
        return {"version": STATE_VERSION, "seen": []}
    return data


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def connect(settings: Settings) -> imaplib.IMAP4:
    """A real connection; tests pass their own object to `poll` instead."""
    if settings.use_ssl:
        return imaplib.IMAP4_SSL(settings.host, settings.port,
                                 ssl_context=ssl.create_default_context(), timeout=settings.timeout)
    return imaplib.IMAP4(settings.host, settings.port, timeout=settings.timeout)


def attachments(message: email.message.Message) -> list[tuple[str, str, bytes]]:
    """(filename, content_type, bytes) for the parts this tool can read. The body is skipped."""
    found: list[tuple[str, str, bytes]] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        content_type = (part.get_content_type() or "").lower()
        if content_type not in ALLOWED_TYPES:
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:  # noqa: BLE001 - a malformed part is skipped, not fatal
            continue
        if not payload:
            continue
        name = part.get_filename() or ""
        found.append((name, content_type, payload))
    return found


def poll(settings: Settings, connection: Callable[[], Any] | None = None,
         fetch_limit: int = 50) -> dict:
    """One pass over the folder. Returns counts and the files written.

    `connection` is a zero-argument callable returning an object with the imaplib
    interface; tests use a fake. Nothing is marked read (readonly select) and no
    message is ever answered.
    """
    state = _load_state(settings.state_path)
    seen: set[str] = set(state.get("seen") or [])
    settings.out_dir.mkdir(parents=True, exist_ok=True)
    written: list[dict] = []
    skipped: list[dict] = []
    messages = 0

    maker = connection or (lambda: connect(settings))
    client = maker()
    try:
        client.select(settings.folder, readonly=True)
        typ, data = client.uid("search", None, "UNSEEN")
        ids = (data[0].split() if data and data[0] else [])[:fetch_limit]
        for uid in ids:
            key = uid.decode() if isinstance(uid, bytes) else str(uid)
            if key in seen:
                continue
            typ, raw = client.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                skipped.append({"uid": key, "reason": "fetch failed"})
                continue
            messages += 1
            message = email.message_from_bytes(raw[0][1], policy=policy.default)
            sender = str(message.get("From") or "")
            if not _allowed_sender(sender, settings.allow_from):
                skipped.append({"uid": key, "reason": "sender not allowed"})
                continue
            for name, content_type, payload in attachments(message):
                if len(payload) > MAX_ATTACHMENT:
                    skipped.append({"uid": key, "name": name, "reason": "attachment too large"})
                    continue
                digest = hashlib.sha256(payload).hexdigest()
                target = settings.out_dir / ("%s%s" % (digest[:16], ALLOWED_TYPES[content_type]))
                if not target.exists():
                    target.write_bytes(payload)
                written.append({"uid": key, "sender": sender, "name": _safe_name(name, digest[:12]),
                                "path": str(target), "sha256": digest, "content_type": content_type})
            seen.add(key)
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001 - logout on a dead connection must not mask the result
            pass

    _save_state(settings.state_path, {"version": STATE_VERSION, "seen": sorted(seen)})
    return {"messages": messages, "written": written, "skipped": skipped,
            "out_dir": str(settings.out_dir)}

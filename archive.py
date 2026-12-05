"""Content-addressed store for the original documents an evidence row points at.

Zakon o računovodstvu FBiH 15/21 (čl. 48/49) requires the *original* document to be kept, not just its
SHA-256: a digest proves "this is the file", it cannot give the file back when an inspector asks for it.
This module keeps the bytes, named by their own digest, so:

  * the same file stored twice is one blob (idempotent), and
  * the evidence chain keeps working: `evidence.sha256` still names the file and `archive.get()` returns it.

Layout: ``<base>/<sha[:2]>/<sha>``. ``<base>`` is ``FLOOR_ARCHIVE_DIR`` when set, otherwise ``blobs`` next to the
evidence database (``db/evidence.sqlite3`` -> ``db/blobs``). Deriving it from the evidence database keeps a test
or a second bookkeeper's store next to *their* database instead of in the repository.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

DEFAULT_BASE = "db/blobs"

# A digest is 64 lowercase hex characters. Anything else is refused before it becomes a path: `get("../../etc")`
# must not read outside the store.
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _base() -> Path:
    """Where blobs live, resolved on every call so tests and env changes take effect immediately."""
    configured = os.getenv("FLOOR_ARCHIVE_DIR")
    if configured:
        return Path(configured)
    # Default is `db/blobs`: the evidence database is `db/evidence.sqlite3` unless EVIDENCE_DB says otherwise.
    try:
        import evidence

        return Path(evidence.DB).parent / "blobs"
    except Exception:                                    # noqa: BLE001 - import cycle fallback
        return Path(DEFAULT_BASE)


def _path(sha: str) -> Path | None:
    digest = str(sha or "").strip().lower()
    if not _SHA_RE.match(digest):
        return None
    return _base() / digest[:2] / digest


def enabled() -> bool:
    """`FLOOR_ARCHIVE=0` turns the store off (e.g. a throw-away demo); on by default."""
    return str(os.getenv("FLOOR_ARCHIVE", "1")).strip().lower() not in ("0", "false", "no", "off")


def _secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def put(data: bytes) -> str:
    """Store `data`, return its SHA-256. Same bytes twice -> one file.

    Written to a temporary file and renamed, so a crash never leaves a half blob under the real name, and a
    concurrent writer of the same bytes simply replaces an identical file.
    """
    raw = bytes(data)
    digest = hashlib.sha256(raw).hexdigest()
    target = _path(digest)
    if target is None:                                   # cannot happen for a hexdigest; keeps mypy calm
        raise ValueError("invalid digest")
    if target.exists():
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return digest
    _secure_dir(_base())
    _secure_dir(target.parent)
    tmp = target.parent / f".{digest}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return digest


def get(sha: str) -> bytes | None:
    """The original bytes, or None when they were never stored / were purged."""
    path = _path(sha)
    if path is None or not path.is_file():
        return None
    return path.read_bytes()


def exists(sha: str) -> bool:
    path = _path(sha)
    return bool(path and path.is_file())


def size(sha: str) -> int:
    """Blob size in bytes (0 when it is not stored), used by the purge report."""
    path = _path(sha)
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def purge(sha: str) -> bool:
    """Delete one blob. Returns True when a file was removed, False when it was already gone."""
    path = _path(sha)
    if path is None:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    # Remove the two-character shard when it became empty; the base directory stays.
    try:
        path.parent.rmdir()
    except OSError:
        pass
    return True

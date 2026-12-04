"""QR codes for a verification link, when a QR library happens to be installed.

The report and the invoice PDFs can carry a code that opens `/verify?id=<token>`.
Neither `qrcode` nor `segno` is a dependency of this project: a host without one
simply gets no code, and the caller says so instead of shipping a broken image.
"""
from __future__ import annotations

import io
from typing import Any


def _segno():
    try:
        import segno  # type: ignore
    except Exception:  # noqa: BLE001 - an optional encoder, not a capability we require
        return None
    return segno


def _qrcode():
    try:
        import qrcode  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    return qrcode


def available() -> bool:
    """True when some encoder can be imported."""
    return _segno() is not None or _qrcode() is not None


def svg(text: str, scale: int = 4) -> str | None:
    """A standalone SVG document, or None when no encoder is installed."""
    segno = _segno()
    if segno is not None:
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="svg", scale=scale, border=2)
        return buf.getvalue().decode("utf-8")
    qrcode = _qrcode()
    if qrcode is None:
        return None
    import qrcode.image.svg as svg_factory  # type: ignore

    img = qrcode.make(text, image_factory=svg_factory.SvgPathImage, box_size=scale, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def png(text: str, path: str, box_size: int = 6, border: int = 2) -> bool:
    """Write a PNG and return True, or return False when no encoder is installed."""
    segno = _segno()
    if segno is not None:
        segno.make(text, error="m").save(path, scale=box_size, border=border)
        return True
    qrcode = _qrcode()
    if qrcode is None:
        return False
    img = qrcode.make(text, box_size=box_size, border=border)
    img.save(path)
    return True


def verify_url(base: str, token: str) -> str:
    """The URL the code must open; kept in one place so the report and the page agree."""
    return "%s/verify?id=%s" % (base.rstrip("/"), token)


def info() -> dict[str, Any]:
    """What the caller can report to the user without guessing."""
    segno = _segno()
    qrcode = _qrcode()
    return {
        "available": segno is not None or qrcode is not None,
        "encoder": "segno" if segno is not None else ("qrcode" if qrcode is not None else None),
    }

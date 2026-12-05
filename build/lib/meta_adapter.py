"""Single adapter for Meta Model API (Muse vision/chat, SAM 3.1) with local fallback."""
from __future__ import annotations

import base64
import os
from typing import Any

import httpx

META_KEY = os.getenv("META_API_KEY", "")
META_BASE = os.getenv("META_BASE_URL", "https://api.meta.ai")
META_MUSE = os.getenv("META_MODEL_MUSE", "")
META_SAM = os.getenv("META_MODEL_SAM", "")

LOCAL_URL = os.getenv("LOCAL_VISION_URL", "http://127.0.0.1:11434/v1")
LOCAL_VISION_MODEL = os.getenv("LOCAL_VISION_MODEL", "qwen2.5vl:7b")
LOCAL_CHAT_URL = os.getenv("LOCAL_CHAT_URL", LOCAL_URL)
LOCAL_CHAT_MODEL = os.getenv("LOCAL_CHAT_MODEL", "qwen2.5:3b")
HTTP_TIMEOUT = float(os.getenv("VISION_TIMEOUT_S", "60"))
PREFLIGHT_TIMEOUT = float(os.getenv("VISION_PREFLIGHT_TIMEOUT_S", "3"))


class VisionUnavailable(RuntimeError):
    """The configured vision endpoint cannot serve this model: say so at once, do not hang."""


def available() -> bool:
    return bool(META_KEY and META_MUSE)


def preflight() -> dict:
    """Is the configured local vision model actually served? Costs one request, not 180 seconds.

    A wrong model name used to surface as a 502 after ~140 s of waiting, which looks like a broken
    product rather than a misconfiguration. The caller gets the list of served models instead.
    """
    if available():
        return {"ok": True, "via": "meta", "model": META_MUSE}
    url = LOCAL_URL.rstrip("/") + "/models"
    try:
        r = httpx.get(url, timeout=PREFLIGHT_TIMEOUT)
        r.raise_for_status()
        served = [str(m.get("id") or m.get("name") or "") for m in (r.json().get("data") or [])]
    except Exception as exc:  # noqa: BLE001 - any failure means "cannot serve"
        raise VisionUnavailable(
            "vision endpoint %s is not answering (%s); start it or set LOCAL_VISION_URL"
            % (url, type(exc).__name__)) from exc
    if served and LOCAL_VISION_MODEL not in served:
        raise VisionUnavailable(
            "model %r is not served at %s; served: %s. Set LOCAL_VISION_MODEL to one of them."
            % (LOCAL_VISION_MODEL, url, ", ".join(served[:6]) or "none"))
    return {"ok": True, "via": "local", "model": LOCAL_VISION_MODEL, "served": served}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def vision(image: bytes, prompt: str, *, json_mode: bool = False) -> dict[str, Any]:
    """Send an image + prompt to Muse vision (or local vision fallback)."""
    if available():
        body = {
            "model": META_MUSE,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{_b64(image)}"}},
                ],
            }],
            "temperature": 0,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        r = httpx.post(f"{META_BASE}/v1/chat/completions",
                       headers={"Authorization": f"Bearer {META_KEY}"},
                       json=body, timeout=120)
        r.raise_for_status()
        return {"via": "meta", "model": META_MUSE, "raw": r.json()}

    # local fallback (same contract, OpenAI-compatible vision endpoint)
    preflight()                      # fail in ~3 s instead of timing out in minutes
    body = {
        "model": LOCAL_VISION_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_b64(image)}"}},
            ],
        }],
        "temperature": 0,
        "stream": False,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    try:
        r = httpx.post(f"{LOCAL_URL}/chat/completions", json=body, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise VisionUnavailable("vision call to %s failed: %s"
                                % (LOCAL_URL, type(exc).__name__)) from exc
    return {"via": "local", "model": LOCAL_VISION_MODEL, "raw": r.json()}


def segment(image: bytes, prompt: str = "part") -> dict[str, Any]:
    """SAM 3.1 segmentation → masks/metadata (or local CV fallback)."""
    if available() and META_SAM:
        r = httpx.post(
            f"{META_BASE}/v1/segment",
            headers={"Authorization": f"Bearer {META_KEY}"},
            json={"model": META_SAM, "image": _b64(image), "prompt": prompt},
            timeout=120,
        )
        r.raise_for_status()
        return {"via": "meta", "model": META_SAM, "raw": r.json()}
    return {"via": "local", "model": "cv-fallback", "raw": {"masks": [], "note": "SAM unavailable"}}


def chat(messages: list[dict[str, str]], *, json_mode: bool = False) -> dict[str, Any]:
    if available():
        body = {"model": META_MUSE, "messages": messages, "temperature": 0}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        r = httpx.post(f"{META_BASE}/v1/chat/completions",
                       headers={"Authorization": f"Bearer {META_KEY}"},
                       json=body, timeout=120)
        r.raise_for_status()
        return {"via": "meta", "model": META_MUSE, "raw": r.json()}
    r = httpx.post(f"{LOCAL_CHAT_URL}/chat/completions",
                   json={"model": LOCAL_CHAT_MODEL, "messages": messages, "temperature": 0},
                   timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return {"via": "local", "model": LOCAL_CHAT_MODEL, "raw": r.json()}

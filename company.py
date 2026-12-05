"""Which side of the invoice are we on?

A purchase invoice prints our own company as prominently as the seller, and a sales
invoice prints us as the seller. Without knowing the direction a parser picks
whichever row comes first and calls the buyer the supplier.

`company.json` (or `FLOOR_OWN_NAMES`, comma separated) lists our own names and tax
ids. The direction then decides what the supplier field means:

    incoming  we are the buyer  -> the supplier is the other party
    outgoing  we are the seller -> the supplier is us
    auto      no list, or no match -> the old row heuristic
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path

_CACHE: tuple[tuple[str, ...], tuple[str, ...]] | None = None


def _norm(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "", plain.lower())


def load(path: str | Path | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    names: list[str] = []
    pibs: list[str] = []
    env = os.getenv("FLOOR_OWN_NAMES", "")
    names.extend(part for part in env.split(",") if part.strip())
    candidates = [Path(path)] if path else [Path("company.json"), Path(__file__).parent / "company.json"]
    for candidate in candidates:
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            names.extend(str(item) for item in (data.get("names") or []))
            pibs.extend(str(item) for item in (data.get("pib") or []))
        elif isinstance(data, list):
            names.extend(str(item) for item in data)
        break
    return (tuple(_norm(name) for name in names if _norm(name)),
            tuple(_norm(pib) for pib in pibs if _norm(pib)))


def is_own(text: str, path: str | Path | None = None) -> bool:
    global _CACHE
    if path is not None:
        names, pibs = load(path)
    else:
        if _CACHE is None:
            _CACHE = load()
        names, pibs = _CACHE
    if not names and not pibs:
        return False
    blob = _norm(text)
    return bool(blob) and (any(name in blob for name in names) or any(pib and pib in blob for pib in pibs))


def configured() -> bool:
    names, pibs = load()
    return bool(names or pibs)


def reset_cache() -> None:
    global _CACHE
    _CACHE = None

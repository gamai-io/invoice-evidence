"""A second engine for the totals block: RapidOCR on onnxruntime, measured against Tesseract.

Tesseract, given the German export table as a whole page, destroys the value row; `totals_ocr` works around that by
re-reading thin strips. RapidOCR (PP-OCR detection + recognition on onnxruntime, CPU only, no torch) segments the
page by text lines, and because the totals block is a bordered table its detector returns **one box per cell** —
`1.665,30` / `0%` / `0,00` / `EUR` / `1.665,30` arrive apart, with real x positions. That is why it is worth
measuring as a replacement.

What this module does is deliberately small: it changes the engine and nothing else.

- The crop, the page order, the deadline and the "bottom of the last page" rule are the same as `totals_ocr`.
- The words go into `totals_ocr._rows` / `_assign` / `consistent` / `confidence`: the same column mapping, the same
  "a number is accepted only in the shape it was printed" rule, the same refusal to reconstruct (`net = total -
  vat` does not exist here), the same `confidence: none` when net or total is missing.
- So a difference in the result is a difference in the OCR, not in the rules. That is what makes the 16-scan table
  in `out/rtbt_2026-12-04/fix-ocr-alt.md` a comparison of engines.

Two engine-specific adaptations, both narrow and both documented where they happen:

- RapidOCR's recogniser drops the spaces between words in a label (`NETTO BETRAG` arrives as `NETTOBETRAG`), so
  labels are also matched despaced, from the same vocabulary `totals_ocr` uses (`_LABELS_DESPACED`).
- A box that still contains a printed column separator (`|`) is split at that separator, with each piece's share
  of the box width; the pieces are then mapped by x exactly like any other word.

    /tmp/ocrvenv/bin/python ocr_alt.py invoice.pdf      # fields, trace, seconds
"""
from __future__ import annotations

import importlib.util
import os
import re
import time
from pathlib import Path

import totals_ocr

ENGINE = "rapidocr-onnxruntime"
# 300 dpi, not 400. RapidOCR's detector rescales its input so the *short* side is 736 px, so the text's effective
# size on the model's input is the same at 220 and at 400 dpi; a taller render only costs time (cost grows with the
# square of the dpi). At 300 dpi the bottom third of an A4 is 2409x1168 px and `1.665,30` comes back at 0.95
# confidence. The task's 300–400 dpi window is respected; 400 buys nothing on this detector.
DEFAULT_DPI = 300
# Same crop as `totals_ocr`: an invoice puts the totals block at the foot of the page.
BOTTOM_FRACTION = totals_ocr.BOTTOM_FRACTION
# Same budget: three pages covers "last page" and the Comprag 96353 case (totals on page 1 of 2).
MAX_PAGES = totals_ocr.MAX_PAGES
# RapidOCR runs one ONNX pass per region and Tesseract is faster on a *single* pass — but `totals_ocr` is not one
# pass: on a page where it finds labels it re-reads up to 20 thin strips in three PSM modes. Measured on this corpus
# under the same load: `ocr_alt` 11–13 s per scan where `totals_ocr.read_totals` took 133–142 s. The deadline here
# is only a cap for a pathological page.
DEFAULT_DEADLINE_S = 120.0
# A recognised box below this score is dropped before any parsing. Dropping costs a field (honest); keeping a
# 0.3-confidence `1.685,30` would risk a number that is not on the paper.
MIN_SCORE = 0.5
# onnxruntime defaults to one thread per core. On this machine (8 cores, other work running) that was slower than
# fewer threads: the same bottom-third crop took 44.7 s with the default and 30.0 s with two, and the boxes were
# identical. `OCR_ALT_THREADS=0` restores the library default.
THREADS = int(os.getenv("OCR_ALT_THREADS", "2"))


class EngineUnavailable(RuntimeError):
    """RapidOCR is not installed in the interpreter running this module."""


# ---------------------------------------------------------------- the engine

def available() -> bool:
    """Is the engine importable here? The measurement report must be able to say "no" without raising."""
    return importlib.util.find_spec("rapidocr_onnxruntime") is not None


_ENGINE = None


def engine():
    """The one loaded model pair. Loading costs ~5 s and ~200 MB; a batch must not pay it per file."""
    global _ENGINE
    if _ENGINE is None:
        if not available():
            raise EngineUnavailable("%s is not installed (see out/rtbt_2026-12-04/ocr-alt-install.md)" % ENGINE)
        from rapidocr_onnxruntime import RapidOCR

        kwargs = {}
        if THREADS > 0:
            kwargs = {"intra_op_num_threads": THREADS, "inter_op_num_threads": 1}
        _ENGINE = RapidOCR(**kwargs)
    return _ENGINE


# ---------------------------------------------------------------- engine output -> word boxes

def _split_on_bars(text: str) -> list[tuple[str, int, int]]:
    """Split one box's text at the printed column separators: `1.665,30 | 0%` -> two pieces with char offsets.

    Only `|` splits. A space does not: `1 665,30` and `1.665,30` are the same amount with a different separator
    and splitting on spaces would manufacture two numbers where the page printed one.
    """
    pieces: list[tuple[str, int, int]] = []
    start = 0
    for chunk in text.split("|"):
        if chunk.strip():
            offset = len(chunk) - len(chunk.lstrip())
            pieces.append((chunk.strip(), start + offset, start + len(chunk.rstrip())))
        start += len(chunk) + 1
    return pieces


def _box_words(box, text: str, score: float, min_score: float = MIN_SCORE) -> list[dict]:
    """One detected box as one or more word-shaped entries with pixel boxes.

    The x of a piece split out of a merged box is its share of the box by character count. That is an estimate of
    where the printed separator sat — never of a digit. A column is at least ~150 px wide in this render and the
    estimate is wrong by a few px, so it cannot move an amount into the neighbouring cell.
    """
    if score is not None and score < min_score:
        return []
    text = (text or "").strip()
    if not text:
        return []
    xs = [point[0] for point in box]
    ys = [point[1] for point in box]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    pieces = _split_on_bars(text)
    if len(pieces) <= 1:
        return [{"text": text, "x0": x0, "x1": x1, "y0": y0, "y1": y1, "score": score}]
    width = float(max(1, len(text)))
    span = float(max(1.0, x1 - x0))
    return [{"text": piece, "x0": x0 + span * start / width, "x1": x0 + span * end / width,
             "y0": y0, "y1": y1, "score": score}
            for piece, start, end in pieces]


def ocr_cells(image, min_score: float = MIN_SCORE) -> list[dict]:
    """OCR one PIL image into word boxes `{text, x0, x1, y0, y1, score}` — the shape `totals_ocr` parses."""
    import numpy as np

    result, _elapse = engine()(np.asarray(image.convert("RGB")))
    words: list[dict] = []
    for box, text, score in result or []:
        words.extend(_box_words(box, text, score, min_score))
    return words


# ---------------------------------------------------------------- labels, despaced

def _bare(text: str) -> str:
    """A label reduced to the letters and digits it consists of: `NETTO BETRAG` and `NETTOBETRAG` agree."""
    token = totals_ocr.clean_token(text).upper()
    token = (token.replace("Ä", "A").replace("Ö", "O").replace("Ü", "U").replace("ẞ", "SS").replace("ß", "SS"))
    return re.sub(r"[^A-Z0-9%]", "", token)


# The same vocabulary as `totals_ocr.LABEL_PATTERNS` / `PHRASE_PATTERNS`, written out as the words a page prints,
# because the recogniser hands them over glued. `TOTALNETAMOUNT` stays the total heading, exactly as
# `totals_ocr` documents for the spaced form: the phrase names no column and its "TOTAL" does.
_LABELS_DESPACED: dict[str, str] = {}
for _role, _labels in (
    ("net", ("netto betrag", "netto", "net amount", "net betrag", "netto summe", "summe netto", "net",
             "ukupan iznos bez pdv", "iznos bez pdv", "osnovica", "neto cijena", "neto", "tax base",
             "subtotal", "zwischensumme")),
    ("vat", ("mwst betrag", "mwst %", "mwst", "umsatzsteuer", "ust %", "ust", "vat amount", "vat %", "vat",
             "iznos pdv", "ukupan iznos pdv", "pdv", "porez")),
    ("total", ("endbetrag", "gesamtbetrag", "gesamt", "total amount", "total net amount", "brutto",
               "ukupno za uplatu", "ukupno za platiti", "za uplatu", "za platiti", "ukupno sa pdv",
               "ukupan iznos", "ukupan iznos sa pdv", "ukupno", "total", "summe", "amount due")),
    ("currency", ("wahrung", "currency", "valuta")),
    ("rate", ("stopa", "rate")),
):
    for _label in _labels:
        _LABELS_DESPACED[_bare(_label)] = _role
# A printed percent sign is part of the label, not decoration: it is what makes `MWST %` a rate heading.
for _key in tuple(_LABELS_DESPACED):
    if not _key.endswith("%"):
        _LABELS_DESPACED.setdefault(_key + "%", _LABELS_DESPACED[_key])

# The page prints the rate or the currency *inside* the label ("Ukupan iznos PDV (17%)", "Ukupan iznos sa PDV
# (KM)"), so a rate or a currency code may follow the label. Nothing else may: a cell that says "Ukupan iznos" and
# then a number is a reading, not a heading, and naming it would be the guess this module exists to refuse.
_LABEL_PREFIXES: tuple[tuple[str, str], ...] = (
    ("UKUPANIZNOSBEZPDV", "net"),
    ("UKUPANIZNOSPDV", "vat"),
    ("UKUPANIZNOSSAPDV", "total"),
    ("UKUPANIZNOS", "total"),
    ("IZNOSBEZPDV", "net"),
    ("IZNOSPDV", "vat"),
    ("UKUPNOSAPDV", "total"),
    ("UKUPNOZAUPLATU", "total"),
)
COMPILED_PREFIXES = tuple((re.compile(pattern + r"(?:\d{1,2}%)?(?:KM|EUR|BAM)?"), role)
                          for pattern, role in _LABEL_PREFIXES)


def label_role(text: str) -> str | None:
    """Which totals column a cell names, spaced or glued.

    `totals_ocr`'s own matching runs first (it knows the phrases and refuses the generic `BETRAG`); the despaced
    table is the fallback that exists only because this recogniser drops spaces.
    """
    role = totals_ocr.label_role(text) or totals_ocr._phrase_role(text)
    if role:
        return role
    bare = _bare(text)
    if bare in _LABELS_DESPACED:
        return _LABELS_DESPACED[bare]
    for pattern, prefix_role in COMPILED_PREFIXES:
        if pattern.fullmatch(bare):
            return prefix_role
    return None


def _anchors_in(rows: list[dict]) -> list[tuple[dict, list]]:
    """Rows that name totals columns, with their (role, x-centre) anchors — `totals_ocr._labels_in`, glued labels.

    Kept here rather than patched into `totals_ocr` so the Tesseract path cannot change behaviour because of this
    experiment.
    """
    out = []
    for row in rows:
        words = row["words"]
        anchors: list[tuple[str, float]] = []
        claimed: set[int] = set()
        for size in (4, 3, 2):
            for index in range(len(words) - size + 1):
                span = range(index, index + size)
                if any(position in claimed for position in span):
                    continue
                role = totals_ocr._phrase_role(" ".join(words[position]["text"] for position in span))
                if role:
                    anchors.append((role, (words[index]["x0"] + words[index + size - 1]["x1"]) / 2.0))
                    claimed.update(span)
        for index, word in enumerate(words):
            if index in claimed:
                continue
            role = label_role(word["text"])
            if role:
                anchors.append((role, (word["x0"] + word["x1"]) / 2.0))
        if anchors:
            out.append((row, anchors))
    return out


def candidates_from(rows: list[dict], width: float = 3000.0) -> list[tuple[dict, set, float]]:
    """One candidate per row that printed amounts, anchored by its own labels or by the labels above it.

    Same rules as `totals_ocr._candidates_from`, including the two that stop invention: a row of numbers with no
    label anywhere is not a totals block, and the rate is taken from the label cell (`MwSt %` over the amount) when
    the value row itself printed none.
    """
    out: list[tuple[dict, set, float]] = []
    labelled = _anchors_in(rows)
    for row in rows:
        if not any(totals_ocr.amount_value(word["text"]) is not None for word in row["words"]):
            continue
        anchors = [anchor for label_row, row_anchors in labelled if label_row is row for anchor in row_anchors]
        for label_row, row_anchors in labelled:
            if label_row is row:
                continue
            gap = row["centre"] - label_row["centre"]
            if 0 < gap <= 4.0 * max(row["height"], label_row["height"], 1.0):
                anchors = anchors + row_anchors
        if not anchors:
            continue
        fields = totals_ocr._assign(row["words"], anchors, width)
        if fields["net"] is None and fields["total"] is None:
            continue
        if fields["rate"] is None:
            for label_row, _anchors in labelled:
                gap = row["centre"] - label_row["centre"]
                if 0 < gap <= 4.0 * max(row["height"], label_row["height"], 1.0):
                    rate = totals_ocr._row_rate(label_row)
                    if rate is not None:
                        fields["rate"] = rate
                        break
        out.append((fields, {role for role, _centre in anchors}, row["centre"]))
    return out


# ---------------------------------------------------------------- the read

def _blank(image) -> bool:
    """Is there any ink? A blank crop is not OCR'd: the detector finds nothing and charges for it anyway."""
    return totals_ocr.ink_box(image) is None


def read_totals(pdf_path: str | Path, dpi: int = DEFAULT_DPI, max_pages: int = MAX_PAGES,
                deadline_s: float = DEFAULT_DEADLINE_S, full_page: bool = True,
                min_score: float = MIN_SCORE, hint: dict | None = None,
                _render=None, _cells=None) -> dict:
    """Read the totals block with RapidOCR. Same contract as `totals_ocr.read_totals`.

    `full_page` adds the whole-page pass the Tesseract path also has, for totals blocks that are not at the foot
    (GamaTrade 060-24 prints its totals at 48 % of the sheet). It runs on the last page only: one page-wide pass
    costs about five bottom crops.

    `hint` (the page-wide words `pdf_scan` already read) is accepted for signature compatibility and ignored: the
    Tesseract path uses it to skip a second page-wide OCR, while this engine costs the same per region whether or
    not it knows where the labels are, and its own cell boxes are better than the hinted ones.

    Returns `{net, vat, total, rate, currency, source, confidence, engine, trace, seconds}`. Every field the page
    did not print stays `None`; `confidence` is `none` whenever net or total is missing.
    """
    del hint

    import pdf_scan

    render = _render or totals_ocr._render
    cells = _cells or ocr_cells
    trace: list[str] = []
    started = time.monotonic()
    deadline = started + max(1.0, deadline_s)
    result = {"net": None, "vat": None, "total": None, "rate": None, "currency": None,
              "source": "", "confidence": "none", "engine": ENGINE}
    path = Path(pdf_path)
    if not path.exists():
        return dict(result, source="missing-file", trace=["missing file"], seconds=0.0)
    if not available():
        return dict(result, source="engine-unavailable", trace=["%s not installed" % ENGINE], seconds=0.0)
    try:
        pages = pdf_scan.page_count(path)
    except Exception:                                        # noqa: BLE001 - unreadable PDF, no totals
        pages = 1
    order = ([pages] + [p for p in range(pages - 1, 0, -1)])[:max(1, max_pages)]

    candidates: list[tuple[dict, set, float]] = []
    source = ""
    done = False
    for page in order:
        if done or time.monotonic() > deadline:
            if not done and time.monotonic() > deadline:
                trace.append("deadline before page %d" % page)
            break
        image, why = render(path, page, dpi)
        if image is None:
            trace.append("page %d: %s" % (page, why))
            continue
        for name, top, bottom in (("bottom", int(image.height * BOTTOM_FRACTION), image.height),
                                  ("page", 0, image.height)):
            # the page-wide pass runs once, on the page most likely to carry the block: a totals table can sit at
            # the middle of the sheet (GamaTrade 060-24 prints it at 48 % height), but reading every page whole
            # costs ten times what the bottom crop costs
            if name == "page" and (not full_page or page != order[0]):
                continue
            if time.monotonic() > deadline:
                trace.append("deadline in page %d %s" % (page, name))
                break
            crop = image.crop((0, top, image.width, bottom))
            if _blank(crop):
                trace.append("page %d %s: blank" % (page, name))
                continue
            words = cells(crop)
            trace.append("page %d %s: %d cells" % (page, name, len(words)))
            if not words:
                continue
            rows = totals_ocr._rows(words, totals_ocr._tolerance(words))
            found = candidates_from(rows, crop.width)
            trace.append("page %d %s: %d candidates" % (page, name, len(found)))
            candidates += found
            source = source or "page %d %s" % (page, name)
            if any(totals_ocr.accepted(fields, roles) for fields, roles, _y in found):
                done = True
                break

    chosen = totals_ocr._choose(candidates)
    if chosen is not None:
        best, roles, row_y = chosen
        if totals_ocr.anchored(roles) and totals_ocr.consistent(best):
            settled = totals_ocr._settle(best, candidates, row_y)
            if totals_ocr.consistent(settled):
                best = settled
        result.update({key: best[key] for key in ("net", "vat", "total", "rate", "currency")})
        result["confidence"] = totals_ocr.confidence(best, roles)
        result["roles"] = sorted(roles)
        result["source"] = source or "cells"
    result["trace"] = trace
    result["seconds"] = round(time.monotonic() - started, 2)
    return result


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    out = read_totals(args[0])
    for line in out.get("trace") or []:
        print(" ", line)
    print("fields:", {key: out.get(key) for key in ("net", "vat", "total", "rate", "currency")})
    print("confidence:", out["confidence"], "| source:", out["source"], "| %.2fs" % out["seconds"])
    return 0 if out["confidence"] != "none" else 1


if __name__ == "__main__":
    raise SystemExit(main())

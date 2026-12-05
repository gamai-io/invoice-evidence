"""Rebuild the columns of a scanned page: Tesseract's word boxes -> text that looks like `pdftotext -layout`.

A scan has no text layer, so `pdftotext -layout` gives nothing and the only text is Tesseract's flat reading. Flat
text loses the one thing the item parser needs: the wide gap that separates a description from the quantity, price
and amount columns. Without it every scanned invoice was read as prose, and `pdf_items` accepted almost no row.

Tesseract's `tsv` output says where every word sits. This module puts the page back together:

- words are grouped into rows by y-centre, with a tolerance of half the row's own height, so a tall heading and a
  short table line cannot swallow each other;
- inside a row the words are ordered by x, and the gap to the previous word is written as spaces, measured in
  estimated character widths of that row ("1 space" for a normal word gap, several for a column gap), so the
  columns line up the way `pdftotext -layout` lines them up;
- the result is plain text, one line per row, and feeds the same `pdf_items.items_from_text` the born-digital path
  uses. Nothing is guessed: a word Tesseract did not box is not in the output, and no number is copied or filled.

A page that cannot be rendered or read is a page with no text, not an exception: `layout_text` returns "" when
Tesseract or a rasteriser is missing, the same rule `pdf_scan` follows for the rest of the scan path.

    python3 ocr_layout.py invoice.pdf        # the rebuilt layout text
"""
from __future__ import annotations

import itertools
import shutil
import tempfile
from pathlib import Path

# A gap wider than this many character widths is written as this many spaces: a page margin or a stray mark must not
# push a line across the width of the file. 40 spaces is already four times the widest real column gap at 300 dpi.
MAX_SPACES = 40
# A one-word row this close (as a fraction of the taller height) to a real row is a word that fell between two
# lines: it belongs to that row, not to a line of its own between them. Separate printed lines overlap only at
# ratios above 0.5, so 0.6 cannot merge two lines that the page shows as different.
ABSORB_RATIO = 0.6
# Tesseract boxes vary by a pixel or two; a gap under half a character is a word gap, and every pair of words is
# separated by at least one space so the text can never glues two words into one token.
MIN_SPACE_RATIO = 0.5
# Tesseract reads the vertical rule of a ruled table as a dash standing in the text line (att01: a `—` 6 points wide
# and a full line high, between the price and the discount column). It is not a word on the page; left in the text it
# cut the numeric tail of the row in two, and a row whose tail starts at `0,00` can never prove `qty * price`.
# Only pure rule glyphs are dropped: `-` stays, because a printed minus and a row number are real content.
RULE_GLYPHS = frozenset("|_—–―¦‗")


def _centre(word: dict) -> float:
    return (float(word["y0"]) + float(word["y1"])) / 2.0


def _height(word: dict) -> float:
    return max(0.0, float(word["y1"]) - float(word["y0"]))


def _usable(word: dict) -> bool:
    """A box with text, a positive size, and at least one glyph that is not a table rule.

    Tesseract emits a few degenerate boxes and they carry no reading; the glyphs in `RULE_GLYPHS` are the strokes of
    a table, not characters of the page.
    """
    text = str(word.get("text") or "").strip()
    return bool(text) and any(char not in RULE_GLYPHS for char in text) and _height(word) > 0 \
        and float(word["x1"]) > float(word["x0"])


def group_rows(words: list[dict]) -> list[list[dict]]:
    """Word boxes -> rows, top to bottom, each row left to right.

    A word joins the closest row whose centre is within half of the taller of the two heights (the row's mean height
    and the word's own). That is the "half the row height" tolerance the layout needs: two real lines are at least
    one height apart and stay apart, while a word that sits a few pixels off its line still lands in it.

    A word that arrives before the row it belongs to (Tesseract lists boxes in reading order, which is not always
    y order) is merged afterwards: a row that ended up with a single word joins the nearest row within the same
    tolerance, so a stray word never becomes its own line between two real ones.
    """
    rows: list[dict] = []
    for word in sorted((w for w in words if _usable(w)), key=lambda w: (_centre(w), float(w["x0"]))):
        yc, height = _centre(word), _height(word)
        best: dict | None = None
        best_distance = None
        for row in rows:
            distance = abs(yc - row["yc"])
            tolerance = 0.5 * max(row["height"], height)
            if distance <= tolerance and (best_distance is None or distance < best_distance):
                best, best_distance = row, distance
        if best is None:
            rows.append({"words": [word], "yc": yc, "height": height})
            continue
        best["words"].append(word)
        count = len(best["words"])
        best["yc"] += (yc - best["yc"]) / count
        best["height"] += (height - best["height"]) / count

    _absorb_singletons(rows)
    rows.sort(key=lambda row: row["yc"])
    return [sorted(row["words"], key=lambda w: float(w["x0"])) for row in rows]


def _absorb_singletons(rows: list[dict]) -> None:
    """A one-word row next to a real row is that word falling between two lines: move it to the nearest one."""
    for row in list(rows):
        if len(row["words"]) != 1 or not any(other is row for other in rows):
            continue
        word = row["words"][0]
        yc, height = _centre(word), _height(word)
        nearest, nearest_distance = None, None
        for other in rows:
            if other is row:
                continue
            distance = abs(yc - other["yc"])
            if distance <= ABSORB_RATIO * max(other["height"], height) \
                    and (nearest_distance is None or distance < nearest_distance):
                nearest, nearest_distance = other, distance
        if nearest is not None:
            nearest["words"].append(word)
            rows.remove(row)


def _char_width(words: list[dict]) -> float:
    """Mean advance width of a character in this row, from the boxes themselves (no font is known for a scan)."""
    width = sum(float(w["x1"]) - float(w["x0"]) for w in words)
    chars = sum(len(str(w["text"]).strip()) for w in words)
    if chars <= 0 or width <= 0:
        return 1.0
    return width / chars


def _spaces(gap: float, unit: float) -> int:
    if gap <= 0:
        return 1                                  # overlapping boxes still hold two words
    count = round(gap / unit) if unit > 0 else 1
    return max(1, min(MAX_SPACES, count))


def row_text(words: list[dict]) -> str:
    """One row of boxes -> one line of text, with spaces standing in for the gaps between the columns.

    The page's left margin is not reproduced: the first word starts the line. The margin is a position on the page,
    not a column of the table, and dropping it keeps the description column at the same character index on every
    page - which is what `pdf_items` compares when it joins a wrapped description to its row.
    """
    if not words:
        return ""
    ordered = sorted(words, key=lambda w: float(w["x0"]))
    unit = _char_width(ordered)
    line = [str(ordered[0]["text"]).strip()]
    for previous, word in itertools.pairwise(ordered):
        line.append(" " * _spaces(float(word["x0"]) - float(previous["x1"]), unit))
        line.append(str(word["text"]).strip())
    return "".join(line).rstrip()


def layout_from_words(words: list[dict]) -> str:
    """Boxes (pixels or points, any scale) -> layout text, one line per row."""
    lines = [row_text(row) for row in group_rows(words)]
    return "\n".join(line for line in lines if line.strip())


def _page_text(image: str | Path, lang: str, langs: tuple[str, ...], dpi: int, psm: int,
               timeout: float) -> str:
    """One rendered page -> layout text, trying the languages in order until one produces words."""
    import pdf_scan

    ladder = tuple(dict.fromkeys((lang,) + tuple(langs)))
    best = ""
    for language in ladder:
        try:
            _text, words = pdf_scan._run_tesseract(image, language, psm=psm, timeout=timeout, dpi=dpi)
        except (pdf_scan.ScanUnavailable, OSError):
            continue                            # a missing `hrv` pack is not a failure of the page
        text = layout_from_words(words)
        if len("".join(text.split())) > len("".join(best.split())):
            best = text
        if len("".join(text.split())) >= pdf_scan.MIN_CHARS_PER_PAGE:
            return text
    return best


def layout_text(pdf_path: str | Path, dpi: int = 400, lang: str = "bos",
                langs: tuple[str, ...] = ("bos", "hrv", "eng"), max_pages: int | None = None,
                psm: int = 6, timeout: float = 180, _render=None, _ocr=None) -> str:
    """The scanned PDF as column-aligned text, one line per row. "" when it cannot be read, never an exception.

    `_render` and `_ocr` are the same seams `pdf_scan.scan` has: they let a test feed a known page without a
    scanner or a Tesseract install.

    LAYOUT_DPI_V1 (2026-12-05): 300 dpi read the German export invoices' item table well enough for most rows, but
    on one row the quantity `1` came back as the letter `a` (`a  81,35 €  81,35 €`), so that row proved no
    arithmetic, the rows summed 130,73 short of the printed net and the whole file stayed unreconciled. The same
    page at 400 dpi reads every cell. The totals pass already renders at 400 for the same reason; the layout pass
    now matches it. Cost on the corpus: ~1.3x per scanned page (8.4 s -> 10.5 s for a three-page invoice).
    """
    source = Path(pdf_path)
    try:
        import pdf_scan
    except ImportError:
        return ""
    render = _render or pdf_scan.render_page
    if _ocr is None and (not shutil.which("tesseract")
                         or not any(shutil.which(name) for name, _ in pdf_scan.RASTERISERS)):
        return ""
    limit = max_pages if max_pages is not None else pdf_scan.DEFAULT_MAX_PAGES
    try:
        pages = min(pdf_scan.page_count(source), limit)
    except (OSError, ValueError):
        return ""

    texts: list[str] = []
    tmp_dir = tempfile.mkdtemp(prefix="gama-layout-")
    try:
        for page in range(1, pages + 1):
            try:
                image = render(source, page, Path(tmp_dir) / ("page%04d" % page), dpi=dpi, timeout=timeout)
            except (OSError, ValueError):
                image = None
            if image is None:
                continue
            try:
                text = _ocr(image) if _ocr is not None \
                    else _page_text(image, lang=lang, langs=langs, dpi=dpi, psm=psm, timeout=timeout)
            except Exception:                                       # noqa: BLE001 - an unreadable page, not a crash
                continue
            if text and text.strip():
                texts.append(text)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return "\n".join(texts)


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    text = layout_text(args[0])
    if not text.strip():
        print("no text: tesseract or a rasteriser is missing, or the page could not be read")
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

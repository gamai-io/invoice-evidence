"""Read a scanned (image-only) invoice with the same rules as a PDF with a text layer.

`ocr_adapter.parse` matches the whole page as one string, so it loses the columns and cannot use the arithmetic
identity. Tesseract, however, will tell us where every word sits (`tsv`), which is exactly the input
`pdf_columns.parse_words` wants. This module bridges the two: rasterise the first page, OCR it to boxes, run the
column parser. Same gate, same identity, one code path for scanned and born-digital documents.

    python3 ocr_columns.py invoice.pdf        # prints the fields and the verdict
"""
from __future__ import annotations

import csv
import io
import pathlib
import subprocess
import sys
from typing import Any

import ocr_adapter
import pdf_columns


def word_boxes(image_path: str | pathlib.Path, lang: str = "bos") -> list[dict[str, Any]]:
    """Tesseract TSV -> the word list `parse_words` expects (same keys as pdftotext -bbox-layout)."""
    done = subprocess.run(["tesseract", str(image_path), "stdout", "-l", lang, "--psm", "6", "tsv"],
                          capture_output=True, text=True, timeout=180)
    if done.returncode != 0 or not done.stdout:
        return []
    words: list[dict[str, Any]] = []
    for row in csv.DictReader(io.StringIO(done.stdout), delimiter="\t"):
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            left, top = float(row.get("left") or 0), float(row.get("top") or 0)
            width, height = float(row.get("width") or 0), float(row.get("height") or 0)
        except ValueError:
            continue
        if width <= 0 or height <= 0:
            continue
        words.append({"text": text, "x0": left, "x1": left + width,
                      "y0": top, "y1": top + height})
    return words


def read_scanned(path: str | pathlib.Path, lang: str = "bos") -> tuple[dict, str]:
    """Fields and reason for an image-only PDF (or an image file)."""
    source = pathlib.Path(path)
    if source.suffix.lower() == ".pdf":
        image, why = ocr_adapter.rasterise(source)
        if image is None:
            return {}, "raster-failed: %s" % why
    else:
        image = source
    words = word_boxes(image, lang=lang)
    if not words:
        return {}, "ocr-empty"
    return pdf_columns.parse_words(words)


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    from invoice_extract import gate
    fields, reason = read_scanned(args[0])
    if not fields:
        print("reason:", reason)
        return 1
    _, problems = gate(dict(fields, items=fields.get("items") or []))
    print("fields:", {k: fields.get(k) for k in ("net_total", "vat", "total", "currency")})
    print("verified:", not problems, problems[:2])
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())

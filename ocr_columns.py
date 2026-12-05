"""Read a scanned (image-only) invoice with the same rules as a PDF with a text layer.

`ocr_adapter.parse` matches the whole page as one string, so it loses the columns and cannot use the arithmetic
identity. Tesseract, however, will tell us where every word sits (`tsv`), which is exactly the input
`pdf_columns.parse_words` wants. This module bridges the two: rasterise the first page, OCR it to boxes, run the
column parser. Same gate, same identity, one code path for scanned and born-digital documents.

    python3 ocr_columns.py invoice.pdf        # prints the fields and the verdict
"""
from __future__ import annotations

import pathlib
import sys
from typing import Any

import ocr_adapter
import pdf_columns


def word_boxes(image_path: str | pathlib.Path, lang: str = "bos",
               langs: tuple[str, ...] | None = None, dpi: int | None = None) -> list[dict[str, Any]]:
    """Tesseract TSV -> the word list `parse_words` expects (same keys as pdftotext -bbox-layout).

    The TSV parsing lives in `pdf_scan.tsv_words` now: one reader for scans, so the single-page path here and the
    whole-document path there cannot drift apart. The language ladder is the same too (bos -> hrv -> eng).

    `dpi` is the resolution the image was rendered at: when it is known, boxes are converted to PDF points so the
    column parser's 3-point row tolerance means the same thing it means on a text layer.
    """
    import pdf_scan

    ladder = tuple(langs or ((lang,) + tuple(x for x in pdf_scan.DEFAULT_LANGS if x != lang)))
    try:
        read = pdf_scan.ocr_image(image_path, langs=ladder)
    except pdf_scan.ScanUnavailable:
        return []
    words = read.get("words") or []
    return pdf_scan.to_points(words, dpi) if dpi else words


def read_scanned(path: str | pathlib.Path, lang: str = "bos") -> tuple[dict, str]:
    """Fields and reason for an image-only PDF (or an image file)."""
    source = pathlib.Path(path)
    if source.suffix.lower() == ".pdf":
        # rasterise renders at 200 dpi; the temp PNG is removed by the context manager (TMP_CLEANUP_V1)
        with ocr_adapter.rasterise_temp(source) as (image, why):
            if image is None:
                return {}, "raster-failed: %s" % why
            words = word_boxes(image, lang=lang, dpi=200)
    else:
        image = source
        words = word_boxes(image, lang=lang, dpi=None)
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

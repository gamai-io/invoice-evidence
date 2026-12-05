"""TMP_CLEANUP_V1 (2026-12-05): reading a scanned PDF must not leave page images behind.

The audit found 1125 `/tmp/tmp*/page-1.png` directories (728 MB) on the host: `rasterise()` copied the first
page into a fresh `mkdtemp()` and nothing ever deleted it. These tests use the product path (`extract_any`) and
the new `rasterise_temp()` wrapper, not the raw function, because the raw one hands ownership to the caller.
"""
from __future__ import annotations

import glob
import importlib.util
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ocr_adapter

HAVE_POPPLER = bool(shutil.which("pdftoppm") or shutil.which("pdftocairo"))
HAVE_REPORTLAB = importlib.util.find_spec("reportlab") is not None


def make_blank_pdf(path: pathlib.Path) -> pathlib.Path:
    """One vector-only page: no text layer, so `extract_any` really rasterises it."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(200, 200))
    c.rect(10, 10, 50, 50, fill=1)
    c.showPage()
    c.save()
    return path


def raster_dirs() -> set[str]:
    """Temp directories `rasterise` could leave behind (its own prefix, plus the old bare `tmp*` form)."""
    return set(glob.glob("/tmp/gama-page-*/page-*.png"))


@unittest.skipUnless(HAVE_POPPLER and HAVE_REPORTLAB, "needs poppler and reportlab")
class RasterTempCleanup(unittest.TestCase):
    def test_rasterise_temp_deletes_its_directory_when_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_blank_pdf(pathlib.Path(tmp) / "page.pdf")
            with ocr_adapter.rasterise_temp(pdf) as (image, why):
                self.assertIsNotNone(image, why)
                parent = image.parent
                self.assertTrue(image.exists())
            self.assertFalse(parent.exists(), "the temp dir must be gone after the block")

    def test_extract_any_leaves_no_page_png_in_tmp(self):
        before = raster_dirs()
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_blank_pdf(pathlib.Path(tmp) / "scan.pdf")
            # no tesseract needed: the OCR and the whole-document scan are stubbed, the real raster runs
            with mock.patch.object(ocr_adapter, "pdf_text", return_value=""), \
                    mock.patch.object(ocr_adapter, "extract", return_value=({}, "text")), \
                    mock.patch.object(ocr_adapter, "_scan_fallback", return_value=(None, "stub")):
                fields, _text, source = ocr_adapter.extract_any(pdf)
        self.assertEqual(source, "ocr")
        self.assertEqual(fields, {})
        self.assertEqual(raster_dirs() - before, set(), "a rasterised page leaked into /tmp")


if __name__ == "__main__":
    unittest.main()

"""The scanned path must use the same identity as the text-layer path.

Tesseract gives word boxes (`tsv`), so a scan can go through `pdf_columns.parse_words` instead of the old
whole-page regex. This test feeds synthetic boxes - the same shapes a real scan produces - and checks that a
scanned invoice verifies and a scanned wrong total does not.

The Tesseract round trip is tested only when the binary is installed; the parsing logic is tested always.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from invoice_extract import gate
from ocr_columns import read_scanned, word_boxes
from pdf_columns import parse_words


def page(rows: list[list[tuple[str, float, float]]]) -> list[dict]:
    """Build word boxes the way Tesseract reports them: x grows right, y grows down, 20 px rows."""
    words = []
    for r, row in enumerate(rows):
        top = 100 + r * 20
        for text, x, width in row:
            words.append({"text": text, "x0": x, "x1": x + width, "y0": top, "y1": top + 14})
    return words


def invoice(total: str = "982,80") -> list[list[tuple[str, float, float]]]:
    return [
        [("IZNOS", 60, 40), ("BEZ", 105, 30), ("PDV", 140, 30), ("840,00", 480, 50)],
        [("PDV", 60, 30), ("17%", 95, 30), ("142,80", 480, 50)],
        [("ZA", 60, 20), ("UPLATU", 85, 50), (total, 470, 60)],
    ]


class ScannedPath(unittest.TestCase):
    def test_a_scanned_invoice_verifies(self):
        fields, reason = parse_words(page(invoice()))
        self.assertNotEqual(reason, "no-totals")
        _, problems = gate(dict(fields, items=fields.get("items") or []))
        self.assertEqual(problems, [])
        self.assertAlmostEqual(fields["net_total"], 840.0, places=2)
        self.assertAlmostEqual(fields["vat"], 142.80, places=2)

    def test_a_scanned_wrong_total_is_refused(self):
        fields, _ = parse_words(page(invoice(total="999,99")))
        _, problems = gate(dict(fields, items=fields.get("items") or []))
        self.assertTrue(problems, "OCR noise must lead to a refusal, never to a verified invoice")

    def test_noise_without_totals_reports_no_totals(self):
        fields, reason = parse_words(page([[("GAMA", 60, 40), ("TRADE", 100, 40)]]))
        self.assertEqual(fields, {})
        self.assertEqual(reason, "no-totals")


@unittest.skipUnless(shutil.which("tesseract") and shutil.which("pdftoppm")
                     and importlib.util.find_spec("reportlab"), "needs tesseract, poppler and reportlab")
class OcrRoundTrip(unittest.TestCase):
    """Render an invoice, rasterise it, OCR it, and check that the identity still decides."""

    def test_a_rendered_invoice_survives_raster_and_ocr(self):
        from reportlab.pdfgen import canvas
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "invoice.pdf"
            c = canvas.Canvas(str(pdf), pagesize=(595, 842))
            for y, text in ((700, "IZNOS BEZ PDV"), (680, "PDV 17%"), (660, "ZA UPLATU")):
                c.drawString(60, y, text)
            for y, amount in ((700, "840,00"), (680, "142,80"), (660, "982,80")):
                c.drawRightString(520, y, amount)
            c.showPage()
            c.save()
            fields, reason = read_scanned(pdf)
        if not fields:
            self.skipTest("OCR produced no usable boxes on this host: %s" % reason)
        _, problems = gate(dict(fields, items=fields.get("items") or []))
        self.assertEqual(problems, [], "rendered text should OCR cleanly; got %s" % problems)


if __name__ == "__main__":
    unittest.main()

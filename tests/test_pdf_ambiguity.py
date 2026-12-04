"""A three-decimal total must be resolved by the document's own arithmetic, not by a layout guess.

Real supplier PDFs print `982.830` and the parser cannot know from the token alone whether that is 982.83 with a
noise digit or 982,830 with a dot group separator. The identity net + VAT = total is evidence the document
carries, so both readings are offered to the search that enforces it. This file pins that, plus the raster
fallback for a PDF that poppler's first tool cannot render.
"""
from __future__ import annotations

import pathlib
import tempfile
import shutil
import unittest

HAVE_REPORTLAB = shutil.which("pdftotext") is not None and shutil.which("python3") is not None and __import__("importlib.util", fromlist=["x"]).find_spec("reportlab") is not None

from pdf_columns import _values, read_pdf


class ThreeDecimalAmbiguity(unittest.TestCase):
    def test_both_readings_are_offered(self):
        values = _values("982.830", "decimal")
        self.assertIn(982.83, [round(v, 2) for v in values])
        self.assertIn(982830.0, values)

    def test_an_unambiguous_decimal_has_one_reading(self):
        self.assertEqual(_values("982.83", "decimal"), [982.83])

    def test_a_thousands_separator_has_one_reading(self):
        self.assertEqual(_values("1.234,56", "decimal"), [1234.56])

    def test_two_decimals_are_never_doubled(self):
        self.assertEqual(len(_values("840.00", "decimal")), 1)


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
class SyntheticPdf(unittest.TestCase):
    """A page laid out like the supplier invoices: label, amount on the same row, right-hand column."""

    def make_pdf(self, path: pathlib.Path, total_text: str) -> None:
        from reportlab.pdfgen import canvas
        c = canvas.Canvas(str(path), pagesize=(595, 842))
        rows = [
            ("Dobavljac: MOCK DOBAVLJAC DOO", 760),
            ("Broj: 22-3000-000340", 740),
            ("Datum: 12.11.2026", 720),
            ("IZNOS BEZ PDV", 690, "840,00"),
            ("PDV 17%", 670, "142,80"),
            ("ZA UPLATU", 650, total_text),
            ("Valuta: BAM", 620),
        ]
        for row in rows:
            if len(row) == 3:
                c.drawString(60, row[1], row[0])
                c.drawRightString(520, row[1], row[2])
            else:
                c.drawString(60, row[1], row[0])
        c.showPage()
        c.save()

    def test_the_identity_picks_the_right_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "invoice.pdf"
            self.make_pdf(path, "982.830")
            fields, reason = read_pdf(path)
            self.assertIn("net_total", fields, reason)
            self.assertAlmostEqual(fields["net_total"], 840.0, places=2)
            self.assertAlmostEqual(fields["vat"], 142.80, places=2)
            # 982.83 is the reading that satisfies 840.00 + 142.80 = total (0.03 of printed rounding)
            self.assertAlmostEqual(fields["total"], 982.83, places=2)

    def test_a_plain_two_decimal_total_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "invoice.pdf"
            self.make_pdf(path, "982,80")
            fields, reason = read_pdf(path)
            self.assertIn("total", fields, reason)
            self.assertAlmostEqual(fields["total"], 982.80, places=2)


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
class LabelsAndControls(unittest.TestCase):
    """Three layout facts from the real corpus, plus the control that must stay refused."""

    def make(self, path, rows):
        from reportlab.pdfgen import canvas
        c = canvas.Canvas(str(path), pagesize=(595, 842))
        c.drawString(60, 780, "Dobavljac: MOCK DOBAVLJAC DOO")
        c.drawString(60, 760, "Broj: 22-3000-000340")
        y = 720
        for label, amount in rows:
            c.drawString(60, y, label)
            c.drawRightString(520, y, amount)
            y -= 20
        c.drawString(60, y - 20, "Valuta: BAM")
        c.showPage()
        c.save()

    def verify(self, rows):
        from invoice_extract import gate
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "i.pdf"
            self.make(path, rows)
            fields, _ = read_pdf(path)
        _, problems = gate(dict(fields, items=fields.get("items") or []))
        return not problems, problems

    def test_a_vat_row_with_a_rate_is_read(self):
        ok, problems = self.verify([("IZNOS BEZ PDV", "840,00"), ("PDV 17%", "142,80"),
                                    ("ZA UPLATU", "982,80")])
        self.assertTrue(ok, problems)

    def test_ukupan_iznos_can_be_the_net(self):
        ok, problems = self.verify([("Ukupan iznos", "1000,00"), ("PDV 17%", "170,00"),
                                    ("Ukupno", "1170,00")])
        self.assertTrue(ok, problems)

    def test_totals_only_document_is_accepted(self):
        ok, problems = self.verify([("Osnovica", "500,00"), ("PDV 17%", "85,00"),
                                    ("Ukupno sa PDV", "585,00")])
        self.assertTrue(ok, problems)

    def test_a_wrong_total_is_still_refused(self):
        ok, _ = self.verify([("IZNOS BEZ PDV", "840,00"), ("PDV 17%", "142,80"),
                             ("ZA UPLATU", "999,99")])
        self.assertFalse(ok, "a document whose total does not add up must never verify")


class RasterFallback(unittest.TestCase):
    def test_a_file_poppler_cannot_render_reports_both_tools(self):
        from ocr_adapter import rasterise
        with tempfile.TemporaryDirectory() as tmp:
            bogus = pathlib.Path(tmp) / "not-really.pdf"
            bogus.write_bytes(b"%PDF-1.4\nthis is not a pdf body\n")
            image, why = rasterise(bogus)
        self.assertIsNone(image)
        self.assertIn("pdftoppm", why)
        self.assertIn("pdftocairo", why)


if __name__ == "__main__":
    unittest.main()

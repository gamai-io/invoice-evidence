"""The totals block on a scanned page: read it, or say nothing.

Every test here either proves a number came off the page in the shape the page printed it, or proves that a page
with no readable totals block returns `None` and `confidence: none` instead of a guess. The round trips
(reportlab -> PDF -> pdftoppm -> Tesseract) are skipped with a reason when the binaries are missing; the token,
column and voting logic is pure and runs everywhere.

    python3 -m pytest tests/test_totals_ocr.py -q
"""
from __future__ import annotations

import importlib.util
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import totals_ocr

HAVE_REPORTLAB = importlib.util.find_spec("reportlab") is not None
HAVE_RENDER = bool(shutil.which("pdftoppm"))
HAVE_OCR = False
if shutil.which("tesseract"):
    HAVE_OCR = "eng" in (subprocess.run(["tesseract", "--list-langs"], capture_output=True,
                                        text=True).stdout or "")
CAN_ROUND_TRIP = HAVE_REPORTLAB and HAVE_RENDER and HAVE_OCR


# ---------------------------------------------------------------- a printed totals table

GERMAN_HEADER = ("TOTAL NET AMOUNT", "VAT %", "VAT AMOUNT", "CURRENCY", "TOTAL AMOUNT")
GERMAN_LABELS = ("NETTO BETRAG", "MwSt %", "MWST BETRAG", "WAHRUNG", "ENDBETRAG")
ENGLISH_LABELS = ("Net amount", "VAT %", "VAT amount", "Currency", "Total amount")
BOSNIAN_LABELS = ("Ukupan iznos bez PDV", "PDV 17%", "Ukupno za uplatu")


def make_table_pdf(path: pathlib.Path, labels, values, header=None, y_top: float = 150,
                   page_height: float = 842, width: float = 595) -> pathlib.Path:
    """A4 page with a bordered totals table near the foot, the way the German export invoices print it."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(width, page_height))
    c.setFont("Helvetica", 9)
    c.drawString(40, page_height - 40, "Comprag GmbH")
    c.drawString(40, page_height - 55, "Invoice No. / Rechnung Nr.: 079112")
    c.drawString(40, page_height - 70, "Invoice Date / Rechnungsdat.: 21.10.2026")
    count = max(len(labels), len(values))
    left, right = 30.0, width - 30.0
    step = (right - left) / float(count)
    rows = ([header] if header else []) + [labels, values]
    row_height = 22.0
    y = y_top
    for row in rows:
        c.setLineWidth(0.8)
        c.rect(left, y - row_height, right - left, row_height)
        for index in range(count):
            x0 = left + index * step
            if index:
                c.line(x0, y - row_height, x0, y)
            text = row[index] if index < len(row) else ""
            if not text:
                continue
            c.setFont("Helvetica-Bold" if row is values else "Helvetica", 9)
            c.drawCentredString(x0 + step / 2.0, y - row_height + 7, text)
        y -= row_height
    c.showPage()
    c.save()
    return path


def as_scan(pdf: pathlib.Path, out_pdf: pathlib.Path) -> pathlib.Path:
    """The same page as an image-only PDF: no text layer, exactly what a scanner produces."""
    from reportlab.pdfgen import canvas

    with tempfile.TemporaryDirectory() as tmp:
        prefix = pathlib.Path(tmp) / "page"
        subprocess.run(["pdftoppm", "-f", "1", "-l", "1", "-r", "200", "-png", "-singlefile",
                        str(pdf), str(prefix)], check=True, capture_output=True)
        png = prefix.with_suffix(".png")
        c = canvas.Canvas(str(out_pdf), pagesize=(595, 842))
        c.drawImage(str(png), 0, 0, width=595, height=842)
        c.showPage()
        c.save()
    return out_pdf


def blank_image(width: int = 900, height: int = 400):
    from PIL import Image

    return Image.new("L", (width, height), 255)


# ---------------------------------------------------------------- one token at a time

class AmountTokens(unittest.TestCase):
    def test_german_amount(self):
        self.assertAlmostEqual(totals_ocr.amount_value("1.665,30"), 1665.30, places=2)

    def test_german_amount_with_thousands(self):
        self.assertAlmostEqual(totals_ocr.amount_value("272.350,00"), 272350.00, places=2)

    def test_english_amount(self):
        self.assertAlmostEqual(totals_ocr.amount_value("1,665.30"), 1665.30, places=2)

    def test_plain_amount(self):
        self.assertAlmostEqual(totals_ocr.amount_value("1665,30"), 1665.30, places=2)

    def test_border_characters_are_stripped_not_digits(self):
        self.assertAlmostEqual(totals_ocr.amount_value("|_—1.665,30€"), 1665.30, places=2)

    def test_separators_lost_is_not_a_number(self):
        # `1665350` is `1.665,30` with its separators destroyed. Reading it as 1665350.0 or as 1665.30 would
        # both be inventions; the only honest answer is "not read".
        self.assertIsNone(totals_ocr.amount_value("1665350"))
        self.assertIsNone(totals_ocr.amount_value("1665350€"))

    def test_three_digit_thousands_alone_is_ambiguous(self):
        self.assertIsNone(totals_ocr.amount_value("1.665"))

    def test_rates(self):
        self.assertAlmostEqual(totals_ocr.rate_value("0%"), 0.0)
        self.assertAlmostEqual(totals_ocr.rate_value("17%"), 0.17)
        self.assertAlmostEqual(totals_ocr.rate_value("19,00 %"), 0.19)
        # OCR prints zero as the letter O beside a percent sign
        self.assertAlmostEqual(totals_ocr.rate_value("O%"), 0.0)

    def test_an_amount_is_not_a_rate(self):
        self.assertIsNone(totals_ocr.rate_value("2.800,00"))

    def test_currencies(self):
        self.assertEqual(totals_ocr.currency_value("EUR"), "EUR")
        self.assertEqual(totals_ocr.currency_value("KM"), "BAM")
        self.assertEqual(totals_ocr.currency_value("€"), "EUR")
        self.assertIsNone(totals_ocr.currency_value("OEUR"))

    def test_labels(self):
        self.assertEqual(totals_ocr.label_role("NETTO"), "net")
        self.assertEqual(totals_ocr.label_role("Ukupan"), None)
        self.assertEqual(totals_ocr.label_role("Ukupno"), "total")
        self.assertEqual(totals_ocr.label_role("ENDBETRAG"), "total")
        self.assertEqual(totals_ocr.label_role("MwSt"), "vat")
        self.assertEqual(totals_ocr.label_role("PDV"), "vat")
        self.assertEqual(totals_ocr.label_role("WÄHRUNG"), "currency")
        # "BETRAG" sits under both net and VAT columns: it names a column only together with its neighbour
        self.assertIsNone(totals_ocr.label_role("BETRAG"))


# ---------------------------------------------------------------- columns and trust

class Columns(unittest.TestCase):
    def row(self, pairs):
        return [{"text": text, "x0": x - 20, "x1": x + 20, "y0": 0.0, "y1": 20.0} for text, x in pairs]

    def test_a_centred_amount_finds_the_column_above_it(self):
        anchors = [("net", 500.0), ("vat", 1117.0), ("total", 2685.0)]
        fields = totals_ocr._assign(self.row([("1.665,30", 600.0), ("0,00", 1600.0), ("1.665,30", 2662.0)]),
                                    anchors, 3212)
        self.assertEqual(fields["net"], 1665.30)
        self.assertEqual(fields["total"], 1665.30)
        self.assertEqual(fields["vat"], 0.0)

    def test_two_different_amounts_in_one_column_are_not_chosen_between(self):
        anchors = [("net", 500.0), ("total", 2685.0)]
        fields = totals_ocr._assign(self.row([("100,00", 500.0), ("200,00", 520.0), ("100,00", 2685.0)]),
                                    anchors, 3212)
        self.assertIsNone(fields["net"])

    def test_an_amount_outside_the_table_belongs_to_no_column(self):
        anchors = [("net", 700.0), ("vat", 1400.0), ("total", 2100.0)]
        fields = totals_ocr._assign(self.row([("9,99", 60.0)]), anchors, 3000)
        self.assertIsNone(fields["net"])


class Trust(unittest.TestCase):
    def test_consistent_totals(self):
        self.assertTrue(totals_ocr.consistent({"net": 1665.30, "vat": 0.0, "total": 1665.30, "rate": 0.0}))

    def test_totals_that_do_not_add_up(self):
        self.assertFalse(totals_ocr.consistent({"net": 100.0, "vat": 17.0, "total": 120.0, "rate": 0.17}))

    def test_zero_rate_with_a_different_total(self):
        self.assertFalse(totals_ocr.consistent({"net": 100.0, "vat": 0.0, "total": 105.0, "rate": 0.0}))

    def test_a_missing_total_is_never_a_reading(self):
        fields = {"net": 1665.30, "vat": 0.0, "total": None, "rate": 0.0}
        self.assertEqual(totals_ocr.confidence(fields, {"net", "vat", "total"}), "none")

    def test_a_single_total_heading_does_not_anchor_a_block(self):
        # an item table's "TOTAL NET AMT." column, or page 2's carry-forward "Übertrag": it adds up, and it is
        # still not the invoice's totals block
        fields = {"net": None, "vat": None, "total": 2435.03, "rate": None}
        self.assertFalse(totals_ocr.accepted(fields, {"total"}))
        fields = {"net": 2435.03, "vat": 0.0, "total": 2435.03, "rate": 0.0}
        self.assertFalse(totals_ocr.accepted(fields, {"total"}))
        self.assertTrue(totals_ocr.accepted(fields, {"net", "total"}))

    def test_the_reading_that_adds_up_wins(self):
        broken = ({"net": 1665.30, "vat": 0.0, "total": 1669.50, "rate": 0.0}, {"net", "total"}, 700.0)
        good = ({"net": 1665.30, "vat": 0.0, "total": 1665.30, "rate": 0.0}, {"net", "total"}, 700.0)
        chosen = totals_ocr._choose([broken, good, good])
        self.assertEqual(chosen[0]["total"], 1665.30)

    def test_no_candidate_that_adds_up_is_not_promoted(self):
        broken = ({"net": 100.0, "vat": 0.0, "total": 120.0, "rate": 0.0}, {"net", "total"}, 700.0)
        self.assertEqual(totals_ocr.confidence(broken[0], broken[1]), "low")
        self.assertEqual(totals_ocr._choose([broken]), broken)

    def test_settle_fills_one_field_from_the_same_row_only(self):
        chosen = {"net": 1665.30, "vat": 0.0, "total": 1665.30, "rate": None, "currency": None}
        candidates = [
            (dict(chosen), {"net", "total"}, 700.0),
            (dict(chosen, rate=0.0), {"net", "total"}, 702.0),
            (dict(chosen, rate=0.0), {"net", "total"}, 703.0),
            (dict(chosen, rate=0.19), {"net", "total"}, 1200.0),      # another row: must not be used
        ]
        settled = totals_ocr._settle(chosen, candidates, 700.0)
        self.assertEqual(settled["rate"], 0.0)

    def test_settle_refuses_a_tie(self):
        chosen = {"net": 100.0, "vat": 0.0, "total": 100.0, "rate": None, "currency": None}
        candidates = [(dict(chosen, rate=0.0), set(), 700.0), (dict(chosen, rate=0.19), set(), 704.0)]
        self.assertIsNone(totals_ocr._settle(chosen, candidates, 700.0)["rate"])

    def test_otsu_splits_ink_from_paper(self):
        from PIL import Image

        image = Image.new("L", (100, 20), 200)
        for x in range(10, 20):
            for y in range(5, 15):
                image.putpixel((x, y), 60)
        binary = totals_ocr.otsu(image)
        self.assertEqual(binary.getpixel((15, 10)), 0)
        self.assertEqual(binary.getpixel((80, 10)), 255)


# ---------------------------------------------------------------- an empty page, a page with numbers only

class NothingToRead(unittest.TestCase):
    def test_a_blank_page_returns_nothing_at_all(self):
        image = blank_image()
        out = totals_ocr.read_totals("blank.pdf", _render=lambda *a, **k: (image, ""))
        self.assertEqual(out["confidence"], "none")
        for key in ("net", "vat", "total", "rate", "currency"):
            self.assertIsNone(out[key])

    def test_a_missing_file_is_named(self):
        out = totals_ocr.read_totals("/nonexistent/nope.pdf", _render=lambda *a, **k: (blank_image(), ""))
        self.assertEqual(out["source"], "missing-file")
        self.assertEqual(out["confidence"], "none")

    @unittest.skipUnless(CAN_ROUND_TRIP, "needs reportlab, pdftoppm and tesseract")
    def test_numbers_without_labels_are_not_a_totals_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "nolabels.pdf",
                                 ("1.665,30 EUR", "0%", "0,00 EUR"), ("1.665,30", "", "1.665,30"))
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertEqual(out["confidence"], "none")
            self.assertIsNone(out["total"])

    @unittest.skipUnless(CAN_ROUND_TRIP, "needs reportlab, pdftoppm and tesseract")
    def test_a_totals_block_without_a_total_line_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "partial.pdf",
                                 ("NETTO BETRAG", "MWST BETRAG"), ("1.665,30", "0,00"))
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertEqual(out["confidence"], "none")
            self.assertIsNone(out["total"])


# ---------------------------------------------------------------- the real thing, end to end

@unittest.skipUnless(CAN_ROUND_TRIP, "needs reportlab, pdftoppm and tesseract")
class ReadingAPrintedTable(unittest.TestCase):
    def test_a_german_export_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "de.pdf", GERMAN_LABELS,
                                 ("1.665,30 €", "0%", "0,00 €", "EUR", "1.665,30 €"),
                                 header=GERMAN_HEADER)
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertEqual(out["confidence"], "high", out.get("trace"))
            self.assertAlmostEqual(out["net"], 1665.30, places=2)
            self.assertAlmostEqual(out["vat"], 0.0, places=2)
            self.assertAlmostEqual(out["total"], 1665.30, places=2)
            self.assertEqual(out["rate"], 0.0)
            self.assertEqual(out["currency"], "EUR")

    def test_a_big_german_amount(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "de2.pdf", GERMAN_LABELS,
                                 ("272.350,00 €", "0%", "0,00 €", "EUR", "272.350,00 €"),
                                 header=GERMAN_HEADER)
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertAlmostEqual(out["total"], 272350.00, places=2)
            self.assertEqual(out["confidence"], "high", out.get("trace"))

    def test_an_english_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "en.pdf", ENGLISH_LABELS,
                                 ("1,234.56", "20%", "246.91", "USD", "1,481.47"))
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertAlmostEqual(out["total"], 1481.47, places=2)
            self.assertAlmostEqual(out["vat"], 246.91, places=2)
            self.assertEqual(out["currency"], "USD")
            self.assertEqual(out["confidence"], "high", out.get("trace"))

    def test_a_bosnian_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "ba.pdf", BOSNIAN_LABELS,
                                 ("33.250,00", "5.652,50", "38.902,50"))
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertAlmostEqual(out["net"], 33250.00, places=2)
            self.assertAlmostEqual(out["vat"], 5652.50, places=2)
            self.assertAlmostEqual(out["total"], 38902.50, places=2)
            self.assertAlmostEqual(out["rate"], 0.17)
            self.assertEqual(out["confidence"], "high", out.get("trace"))

    def test_the_same_page_as_a_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            printed = make_table_pdf(pathlib.Path(tmp) / "de.pdf", GERMAN_LABELS,
                                     ("331,50 €", "0%", "0,00 €", "EUR", "331,50 €"),
                                     header=GERMAN_HEADER)
            scan = as_scan(printed, pathlib.Path(tmp) / "scan.pdf")
            out = totals_ocr.read_totals(scan, deadline_s=600)
            self.assertAlmostEqual(out["total"], 331.50, places=2)
            self.assertEqual(out["rate"], 0.0)
            self.assertEqual(out["confidence"], "high", out.get("trace"))

    def test_a_reading_that_does_not_add_up_is_not_high(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_table_pdf(pathlib.Path(tmp) / "bad.pdf", GERMAN_LABELS,
                                 ("1.665,30 €", "0%", "0,00 €", "EUR", "1.669,50 €"),
                                 header=GERMAN_HEADER)
            out = totals_ocr.read_totals(pdf, deadline_s=600)
            self.assertIn(out["confidence"], ("low", "none"))
            self.assertNotEqual(out["confidence"], "high")


class Performance(unittest.TestCase):
    """The strip scan has to be bounded: a page that will not read must not spend the batch's budget."""

    def test_strip_ocr_is_capped(self):
        calls = []

        def fake_ocr(image, lang, psm=7, timeout=60.0):
            calls.append(psm)
            return "1.665,30 0%", [{"text": "1.665,30", "x0": 10, "x1": 90, "y0": 5, "y1": 25}]

        tall = blank_image(1200, 4000)
        with mock.patch.object(totals_ocr, "_ocr_words", side_effect=fake_ocr):
            totals_ocr._strip_rows(tall, 10, 60.0, ("eng",), time.monotonic() + 60, [])
        self.assertLessEqual(len(calls), totals_ocr.MAX_STRIPS)

    def test_a_blank_page_is_cheap(self):
        started = time.monotonic()
        totals_ocr.read_totals("blank.pdf", _render=lambda *a, **k: (blank_image(), ""))
        self.assertLess(time.monotonic() - started, 5.0)


# ---------------------------------------------------------------- the integration with pdf_scan

class Integration(unittest.TestCase):
    """`pdf_scan.extract` may use a totals reading — only when it was read and it adds up."""

    def detail(self):
        return {"text": "Comprag GmbH\nInvoice No. / Rechnung Nr.: 079112\n", "chars": 50, "read": True,
                "pages": 1, "pages_read": 1, "per_page": [{"page": 1, "chars": 50, "lang": "bos",
                                                           "words": 3, "seconds": 0.1, "error": ""}],
                "words": [{"text": "Comprag", "x0": 40, "x1": 90, "y0": 780, "y1": 790, "page": 1}],
                "dpi": 300, "langs": ["bos"], "duration_s": 0.1, "truncated": False,
                "tmp_dir": "/tmp/x", "tmp_cleaned": True}

    def run_extract(self, read):
        import pdf_scan

        with mock.patch.object(pdf_scan, "scan", return_value=self.detail()), \
                mock.patch.object(pdf_scan, "_totals_read", return_value=read):
            return pdf_scan.extract("invoice.pdf")

    def test_a_high_confidence_reading_fills_the_fields(self):
        read = {"net": 1665.30, "vat": 0.0, "total": 1665.30, "rate": 0.0, "currency": "EUR",
                "source": "page 3 bottom", "confidence": "high"}
        fields, _text, _source, detail = self.run_extract(read)
        self.assertEqual(fields["total"], 1665.30)
        self.assertEqual(fields["net_total"], 1665.30)
        self.assertEqual(fields["vat"], 0.0)
        self.assertEqual(fields["vat_rate"], 0.0)
        self.assertEqual(detail["via"], "totals-ocr")

    def test_a_low_confidence_reading_is_kept_out_of_the_fields(self):
        read = {"net": 1665.30, "vat": 0.0, "total": 1669.50, "rate": 0.0, "currency": "EUR",
                "source": "x", "confidence": "low"}
        fields, _text, _source, detail = self.run_extract(read)
        self.assertIsNone(fields.get("total"))
        self.assertEqual(detail["reason"], "no-totals")
        self.assertEqual(detail["totals_ocr"]["confidence"], "low")

    def test_no_reading_leaves_the_fields_alone(self):
        fields, _text, _source, detail = self.run_extract(None)
        self.assertIsNone(fields.get("total"))
        self.assertFalse(detail["totals_found"])


if __name__ == "__main__":
    unittest.main()

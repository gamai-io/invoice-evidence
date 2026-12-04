"""The second engine: it must read the same totals block, or say nothing — never invent one.

The tests split in two, on purpose:

- **Pure** (no engine, no PDF): the label vocabulary the recogniser's glued words need (`NETTOBETRAG`), the
  row/column mapping, the refusal of a column with two different amounts, the refusal of a total with no net, and
  the voting between two contradictory readings. These run everywhere.
- **Engine** (skipped with a reason when RapidOCR is not installed in this interpreter, or when the corpus file is
  absent): one real German export scan, end to end.

    /tmp/ocrvenv/bin/python -m pytest tests/test_ocr_alt.py -q
    OCR_ALT_SLOW=1 /tmp/ocrvenv/bin/python -m pytest tests/test_ocr_alt.py -q   # + the real scan
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ocr_alt
import totals_ocr

HAVE_ENGINE = ocr_alt.available()
HAVE_PIL = importlib.util.find_spec("PIL") is not None
GERMAN_SCAN = pathlib.Path("/root/work/invoices_real/auto023_RE_079112.pdf")
SKIP_ENGINE = unittest.skipUnless(HAVE_ENGINE, "rapidocr-onnxruntime not installed (see ocr-alt-install.md)")
SKIP_PIL = unittest.skipUnless(HAVE_PIL, "PIL not installed")

GERMAN_HEADER = ("TOTAL NET AMOUNT", "VAT %", "VAT AMOUNT", "CURRENCY", "TOTAL AMOUNT")
GERMAN_LABELS = ("NETTOBETRAG", "MwSt%", "MWSTBETRAG", "WAHRUNG", "ENDBETRAG")
GERMAN_VALUES = ("1.665,30", "0%", "0,00", "EUR", "1.665,30")
CELL_CENTRES = (400.0, 800.0, 1200.0, 1600.0, 2000.0)


def cell(text: str, centre: float, top: float, width: float = 240.0, height: float = 30.0,
         score: float = 0.99) -> dict:
    """One detected cell, the shape `ocr_alt.ocr_cells` returns."""
    return {"text": text, "x0": centre - width / 2.0, "x1": centre + width / 2.0,
            "y0": top, "y1": top + height, "score": score}


def table(labels=GERMAN_LABELS, values=GERMAN_VALUES, top: float = 100.0) -> list[dict]:
    """A printed totals table as the detector hands it over: labels on one line, values on the next."""
    words = [cell(text, CELL_CENTRES[index], top) for index, text in enumerate(labels)]
    words += [cell(text, CELL_CENTRES[index], top + 40.0) for index, text in enumerate(values)]
    return words


def rows_of(words: list[dict]) -> list[dict]:
    return totals_ocr._rows(words, totals_ocr._tolerance(words))


class GluedLabels(unittest.TestCase):
    """The recogniser drops the space in `NETTO BETRAG`; the label must still be the net column."""

    def test_german_labels_without_spaces(self):
        self.assertEqual(ocr_alt.label_role("NETTOBETRAG"), "net")
        self.assertEqual(ocr_alt.label_role("MWSTBETRAG"), "vat")
        self.assertEqual(ocr_alt.label_role("ENDBETRAG"), "total")
        self.assertEqual(ocr_alt.label_role("WAHRUNG"), "currency")
        self.assertEqual(ocr_alt.label_role("TOTALAMOUNT"), "total")
        self.assertEqual(ocr_alt.label_role("VATAMOUNT"), "vat")

    def test_percent_sign_is_part_of_the_label(self):
        self.assertEqual(ocr_alt.label_role("MwSt%"), "vat")
        self.assertEqual(ocr_alt.label_role("VAT%"), "vat")

    def test_spaced_labels_are_left_to_totals_ocr(self):
        self.assertEqual(ocr_alt.label_role("Net amount"), "net")
        self.assertEqual(ocr_alt.label_role("Ukupan iznos bez PDV"), "net")
        self.assertEqual(ocr_alt.label_role("Total amount"), "total")

    def test_generic_words_name_no_column(self):
        # `BETRAG` sits under both NETTO and MWST: guessing which one costs a wrong net.
        for generic in ("BETRAG", "Betrag", "Amount", "iznos", "EUR", "€"):
            self.assertIsNone(ocr_alt.label_role(generic), generic)
        self.assertIsNone(ocr_alt.label_role("Ukupan"))
        self.assertIsNone(ocr_alt.label_role(""))

    def test_bosnian_labels_with_rate_and_currency_inside(self):
        # GamaTrade 060-24 prints `Ukupan iznos PDV (17%)`, and the recogniser glues it and keeps the parenthesis.
        self.assertEqual(ocr_alt.label_role("UkupaniznosbezPDV"), "net")
        self.assertEqual(ocr_alt.label_role("UkupaniznosPDV(17%)"), "vat")
        self.assertEqual(ocr_alt.label_role("UkupaniznossaPDV(KM)"), "total")

    def test_a_label_then_a_number_is_not_the_label(self):
        # A cell that says "Ukupan iznos 38.902,50" is a reading, not a heading, and naming it would be a guess.
        self.assertIsNone(ocr_alt.label_role("Ukupan iznos 38902,50"))
        self.assertIsNone(ocr_alt.label_role("Ukupaniznos38902,50"))


class BoxSplitting(unittest.TestCase):
    """A box that still contains a printed `|` is one cell per side of the bar, and only there."""

    def test_bars_split_the_box(self):
        box = [[10, 10], [410, 10], [410, 60], [10, 60]]
        pieces = ocr_alt._box_words(box, "| 1.665,30 € | 0% |", 0.95)
        self.assertEqual([piece["text"] for piece in pieces], ["1.665,30 €", "0%"])
        self.assertLess(pieces[0]["x1"], pieces[1]["x1"])
        self.assertAlmostEqual(totals_ocr.amount_value(pieces[0]["text"]), 1665.30, places=2)
        self.assertEqual(totals_ocr.rate_value(pieces[1]["text"]), 0.0)
        for piece in pieces:
            self.assertGreaterEqual(piece["x0"], 10)
            self.assertLessEqual(piece["x1"], 410)

    def test_a_space_does_not_split_a_number(self):
        # `1 665,30` is one amount with a space for a separator; splitting it would manufacture two numbers.
        box = [[0, 0], [200, 0], [200, 40], [0, 40]]
        pieces = ocr_alt._box_words(box, "1 665,30", 0.99)
        self.assertEqual(len(pieces), 1)
        self.assertEqual(pieces[0]["x0"], 0)
        self.assertEqual(pieces[0]["x1"], 200)

    def test_low_confidence_box_is_dropped(self):
        box = [[0, 0], [200, 0], [200, 40], [0, 40]]
        self.assertEqual(ocr_alt._box_words(box, "1.685,30", 0.2), [])
        self.assertEqual(ocr_alt._box_words(box, "", 0.99), [])


class ColumnMapping(unittest.TestCase):
    """Same rules as the Tesseract path, because it is the same `_assign` underneath."""

    def test_german_table_reads_every_field(self):
        rows = rows_of(table())
        found = ocr_alt.candidates_from(rows, 2400.0)
        self.assertEqual(len(found), 1)
        fields, roles, _y = found[0]
        self.assertAlmostEqual(fields["net"], 1665.30, places=2)
        self.assertAlmostEqual(fields["vat"], 0.0, places=2)
        self.assertAlmostEqual(fields["total"], 1665.30, places=2)
        self.assertEqual(fields["rate"], 0.0)
        self.assertEqual(fields["currency"], "EUR")
        self.assertTrue(totals_ocr.accepted(fields, roles))
        self.assertEqual(totals_ocr.confidence(fields, roles), "high")

    def test_two_header_rows_merge_into_one_column(self):
        words = [cell(text, CELL_CENTRES[index], 100.0) for index, text in enumerate(GERMAN_HEADER)]
        words += [cell(text, CELL_CENTRES[index] + 6.0, 132.0) for index, text in enumerate(GERMAN_LABELS)]
        words += [cell(text, CELL_CENTRES[index], 172.0) for index, text in enumerate(GERMAN_VALUES)]
        fields, roles, _y = ocr_alt.candidates_from(rows_of(words), 2400.0)[0]
        self.assertEqual(roles, {"net", "vat", "total", "currency"})
        self.assertAlmostEqual(fields["total"], 1665.30, places=2)

    def test_labels_without_values_are_not_a_totals_block(self):
        words = [cell(text, CELL_CENTRES[index], 100.0) for index, text in enumerate(GERMAN_LABELS)]
        self.assertEqual(ocr_alt.candidates_from(rows_of(words), 2400.0), [])

    def test_numbers_without_labels_are_not_a_totals_block(self):
        words = [cell(text, CELL_CENTRES[index], 100.0) for index, text in enumerate(GERMAN_VALUES)]
        self.assertEqual(ocr_alt.candidates_from(rows_of(words), 2400.0), [])

    def test_two_amounts_in_one_column_stay_unread(self):
        values = ("1.665,30", "0%", "0,00", "EUR", "1.665,30")
        words = table(values=values)
        words.append(cell("1.600,00", CELL_CENTRES[0], 140.0))       # a second amount under the net label
        found = ocr_alt.candidates_from(rows_of(words), 2400.0)
        self.assertTrue(found)
        self.assertFalse(any(totals_ocr.accepted(fields, roles) for fields, roles, _y in found))
        self.assertNotEqual(totals_ocr.confidence(found[0][0], found[0][1]), "high")

    def test_a_total_with_no_net_is_not_trusted(self):
        words = [cell("ENDBETRAG", CELL_CENTRES[4], 100.0), cell("1.665,30", CELL_CENTRES[4], 140.0)]
        found = ocr_alt.candidates_from(rows_of(words), 2400.0)
        self.assertEqual(len(found), 1)
        fields, roles, _y = found[0]
        self.assertAlmostEqual(fields["total"], 1665.30, places=2)
        self.assertIsNone(fields["net"])
        self.assertEqual(totals_ocr.confidence(fields, roles), "none")
        self.assertFalse(totals_ocr.accepted(fields, roles))

    def test_the_consistent_reading_wins_over_an_invented_one(self):
        bad = table(values=("1.665,30", "0%", "0,00", "EUR", "1.999,00"), top=100.0)
        good = table(values=("2.435,03", "0%", "0,00", "EUR", "2.435,03"), top=400.0)
        candidates = ocr_alt.candidates_from(rows_of(bad + good), 2400.0)
        chosen = totals_ocr._choose(candidates)
        self.assertIsNotNone(chosen)
        fields, roles, _y = chosen
        self.assertAlmostEqual(fields["total"], 2435.03, places=2)
        self.assertEqual(totals_ocr.confidence(fields, roles), "high")


@SKIP_PIL
class BlankPages(unittest.TestCase):
    def test_blank_crop_is_recognised_as_blank(self):
        from PIL import Image, ImageDraw

        self.assertTrue(ocr_alt._blank(Image.new("L", (600, 300), 255)))
        inked = Image.new("L", (600, 300), 255)
        ImageDraw.Draw(inked).rectangle((20, 20, 580, 40), fill=0)
        self.assertFalse(ocr_alt._blank(inked))


class ReadTotalsContract(unittest.TestCase):
    """The shape of the answer, and the two cases where it must be empty."""

    def test_missing_file(self):
        out = ocr_alt.read_totals("/nonexistent/nope.pdf")
        self.assertEqual(out["source"], "missing-file")
        self.assertEqual(out["confidence"], "none")
        self.assertIsNone(out["total"])
        self.assertEqual(out["engine"], ocr_alt.ENGINE)

    def test_engine_unavailable_is_named_not_hidden(self):
        with mock.patch.object(ocr_alt, "available", return_value=False):
            out = ocr_alt.read_totals(__file__)
        self.assertEqual(out["source"], "engine-unavailable")
        self.assertEqual(out["confidence"], "none")
        self.assertIn("not installed", out["trace"][0])

    @SKIP_PIL
    def test_blank_page_gives_none_without_calling_the_engine(self):
        from PIL import Image

        def render(_path, _page, _dpi):
            return Image.new("L", (2400, 3000), 255), ""

        def cells(_image):
            raise AssertionError("a blank crop must not be OCR'd")

        with mock.patch.object(ocr_alt, "available", return_value=True), \
                mock.patch("pdf_scan.page_count", return_value=2):
            out = ocr_alt.read_totals(__file__, _render=render, _cells=cells)
        self.assertEqual(out["confidence"], "none")
        self.assertIsNone(out["net"])
        self.assertIsNone(out["total"])
        self.assertTrue(any("blank" in line for line in out["trace"]))

    @SKIP_PIL
    def test_candidate_is_read_from_the_bottom_of_the_last_page(self):
        from PIL import Image, ImageDraw

        def render(_path, page, _dpi):
            image = Image.new("L", (2400, 3000), 255)
            ImageDraw.Draw(image).rectangle((0, 2950, 2400, 3000), fill=0)      # ink, so the crop is not "blank"
            return image, ""

        def cells(_image):
            return table(top=100.0)

        with mock.patch.object(ocr_alt, "available", return_value=True), \
                mock.patch("pdf_scan.page_count", return_value=3):
            out = ocr_alt.read_totals(__file__, _render=render, _cells=cells)
        self.assertEqual(out["confidence"], "high")
        self.assertAlmostEqual(out["net"], 1665.30, places=2)
        self.assertAlmostEqual(out["total"], 1665.30, places=2)
        self.assertEqual(out["rate"], 0.0)
        self.assertEqual(out["source"], "page 3 bottom")


@SKIP_ENGINE
@SKIP_PIL
class RealScan(unittest.TestCase):
    def test_german_export_scan_is_read(self):
        if not GERMAN_SCAN.exists():
            self.skipTest("corpus file %s is not on this machine" % GERMAN_SCAN)
        if os.getenv("OCR_ALT_SLOW") != "1":
            self.skipTest("costs ~40 s under load; set OCR_ALT_SLOW=1 to run it")
        out = ocr_alt.read_totals(GERMAN_SCAN, full_page=False)
        self.assertEqual(out["confidence"], "high")
        self.assertAlmostEqual(out["net"], 1665.30, places=2)
        self.assertAlmostEqual(out["vat"], 0.0, places=2)
        self.assertAlmostEqual(out["total"], 1665.30, places=2)
        self.assertEqual(out["currency"], "EUR")


if __name__ == "__main__":
    unittest.main()

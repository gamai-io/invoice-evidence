"""The scan laid out again: Tesseract boxes -> columns, without inventing a single row.

Everything here is pure geometry on synthetic boxes, so it runs without Tesseract, poppler or a scanner. The one
round trip that needs the real parser (`items_from_text`) uses the synthetic boxes too: the text is produced by
`ocr_layout`, then read by `pdf_items` exactly as a scanned invoice would be.

    python3 -m pytest tests/test_ocr_layout.py -q
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ocr_layout
import pdf_items
import pdf_scan


def box(text: str, x0: float, x1: float, y0: float = 100.0, y1: float = 112.0) -> dict:
    return {"text": text, "x0": x0, "x1": x1, "y0": y0, "y1": y1}


class Grouping(unittest.TestCase):
    def test_two_rows_of_different_heights_stay_two_rows(self):
        words = [box("NASLOV", 10, 110, 100, 120), box("Red", 10, 40, 136, 146), box("1", 300, 306, 136, 146)]
        rows = ocr_layout.group_rows(words)
        self.assertEqual([len(row) for row in rows], [1, 2])
        lines = ocr_layout.layout_from_words(words).splitlines()
        self.assertEqual(lines[0], "NASLOV")
        self.assertRegex(lines[1], r"^Red {2,}1$")

    def test_a_word_inside_half_the_row_height_joins_the_row(self):
        # row height 20, the second word is 7 px off the centre: half the row is 10, so it is the same line
        words = [box("A", 10, 20, 100, 120), box("B", 60, 70, 112, 122)]
        self.assertEqual(len(ocr_layout.group_rows(words)), 1)
        self.assertRegex(ocr_layout.layout_from_words(words), r"^A {2,}B$")

    def test_a_word_between_two_rows_lands_in_the_nearer_one_and_makes_no_third_line(self):
        words = [box("Gore", 10, 50, 100, 120),            # centre 110, height 20
                 box("izmedju", 200, 270, 118, 124),       # centre 121, height 6: 11 px below, own row first
                 box("Dole", 10, 45, 140, 150)]            # centre 145, height 10
        rows = ocr_layout.group_rows(words)
        self.assertEqual(len(rows), 2)
        self.assertIn("izmedju", [w["text"] for w in rows[0]])
        self.assertEqual([w["text"] for w in rows[1]], ["Dole"])

    def test_words_come_out_sorted_by_row_then_by_x(self):
        words = [box("treca", 300, 340), box("prva", 10, 45), box("druga", 60, 100, 100, 112),
                 box("donja", 10, 50, 140, 152)]
        lines = ocr_layout.layout_from_words(words).splitlines()
        self.assertEqual(lines[0].split(), ["prva", "druga", "treca"])
        self.assertEqual(lines[1], "donja")

    def test_a_table_rule_read_as_a_dash_is_dropped(self):
        # att01: Tesseract reads the vertical rule of the ruled table as a `—` between two columns
        words = [box("60,0000", 0, 56), box("—", 57, 63), box("0,00", 70, 94)]
        line = ocr_layout.layout_from_words(words)
        self.assertNotIn("—", line)
        self.assertEqual(line.split(), ["60,0000", "0,00"])

    def test_degenerate_boxes_are_dropped(self):
        words = [{"text": "  ", "x0": 1, "x1": 5, "y0": 1, "y1": 5},
                 {"text": "x", "x0": 5, "x1": 5, "y0": 1, "y1": 5},
                 box("ok", 10, 20)]
        self.assertEqual(ocr_layout.layout_from_words(words), "ok")


class Columns(unittest.TestCase):
    def test_three_columns_keep_the_gaps(self):
        words = [box("Naziv", 0, 60), box("Kol.", 300, 340), box("Cijena", 400, 455), box("Iznos", 500, 545)]
        line = ocr_layout.layout_from_words(words)
        self.assertEqual(line.split(), ["Naziv", "Kol.", "Cijena", "Iznos"])
        self.assertRegex(line, r"Naziv {3,}Kol\.")
        self.assertRegex(line, r"Kol\. {2,}Cijena")
        self.assertRegex(line, r"Cijena {2,}Iznos")

    def test_a_normal_word_gap_is_exactly_one_space(self):
        line = ocr_layout.layout_from_words([box("Crijevo", 0, 56), box("gumeno", 59, 95)])
        self.assertEqual(line, "Crijevo gumeno")

    def test_overlapping_boxes_still_get_one_space(self):
        line = ocr_layout.layout_from_words([box("A", 0, 12), box("B", 10, 22)])
        self.assertEqual(line, "A B")

    def test_a_huge_gap_is_capped(self):
        line = ocr_layout.layout_from_words([box("A", 0, 10), box("B", 9000, 9010)])
        self.assertLessEqual(max(len(run) for run in re.findall(r" +", line)), ocr_layout.MAX_SPACES)
        self.assertEqual(line.split(), ["A", "B"])


class Text(unittest.TestCase):
    def test_no_words_is_an_empty_string(self):
        self.assertEqual(ocr_layout.layout_from_words([]), "")
        self.assertEqual(ocr_layout.layout_from_words([box("", 0, 10)]), "")

    def test_missing_tesseract_returns_empty_without_raising(self):
        with mock.patch.object(ocr_layout.shutil, "which", return_value=None):
            self.assertEqual(ocr_layout.layout_text("/nonexistent.pdf"), "")

    def test_an_unrenderable_page_is_skipped(self):
        self.assertEqual(ocr_layout.layout_text("/x.pdf", _render=lambda *a, **k: None,
                                                _ocr=lambda image: self.fail("must not read")), "")

    def test_an_unreadable_page_is_skipped(self):
        def boom(image):
            raise RuntimeError("tesseract died")

        self.assertEqual(ocr_layout.layout_text("/x.pdf", _render=lambda *a, **k: "/tmp/page.pgm", _ocr=boom), "")

    def test_pages_are_joined_line_by_line(self):
        with mock.patch.object(pdf_scan, "page_count", return_value=2):
            text = ocr_layout.layout_text(
                "/x.pdf", _render=lambda source, page, prefix, **k: str(prefix),
                _ocr=lambda image: "druga strana" if str(image).endswith("page0002") else "prva strana")
        self.assertEqual(sorted(text.splitlines()), ["druga strana", "prva strana"])

    def test_pdf_scan_layout_text_delegates(self):
        with mock.patch.object(ocr_layout, "layout_text", return_value="red 1") as fake:
            self.assertEqual(pdf_scan.layout_text("/x.pdf", dpi=200), "red 1")
        self.assertEqual(fake.call_args.kwargs, {"dpi": 200})

    def test_pdf_scan_layout_text_never_raises(self):
        with mock.patch.object(ocr_layout, "layout_text", side_effect=RuntimeError("boom")):
            self.assertEqual(pdf_scan.layout_text("/x.pdf"), "")


class RoundTrip(unittest.TestCase):
    """The whole point: text rebuilt from boxes is readable by the item parser; flat text is not."""

    def _row(self):
        return [box("Crijevo", 0, 55), box("za", 60, 75), box("pjeskarenje", 80, 155),
                box("10", 300, 315), box("20,00", 400, 440), box("200,00", 500, 550)]

    def test_layout_text_gives_one_proven_item(self):
        body = ocr_layout.layout_from_words(self._row())
        items = pdf_items.items_from_text(body)
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["qty"], items[0]["unit_price"], items[0]["line_total"]), (10.0, 20.0, 200.0))
        self.assertEqual(items[0]["name"], "Crijevo za pjeskarenje")

    def test_flat_text_of_the_same_words_gives_nothing(self):
        flat = "Crijevo za pjeskarenje 10 20,00 200,00"
        self.assertEqual(pdf_items.items_from_text(flat), [])

    def test_a_wrong_amount_is_still_refused(self):
        words = [box("Crijevo", 0, 55), box("10", 300, 315), box("20,00", 400, 440), box("210,00", 500, 550)]
        self.assertEqual(pdf_items.items_from_text(ocr_layout.layout_from_words(words)), [])


if __name__ == "__main__":
    unittest.main()

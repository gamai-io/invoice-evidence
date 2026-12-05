"""Every page of the text layer must be read, and the identity search must stay bounded.

ALL_PAGES_V1 (2026-12-05): the reader used `pdftotext -f 1 -l 1`, so a totals block on page 2 did not exist for it.
The gate then summed page 1's line items, wrote `verified`, and the CSV showed one number while the paper showed
another (bad_p2.pdf: 2340 invented vs 9999 printed). These tests pin the page-2 case, the disagreeing-pages case,
the unchanged no-totals case, and the CPU bound that made a 30 KB file time out.

BOUNDED_CANDIDATES_V1: the old identity search was net x vat x total over every money word (107 s on one page with
1400 repeating labelled rows). The search is now de-duplicated and uses bisect; this file measures the bound.
"""
from __future__ import annotations

import importlib.util
import pathlib
import shutil
import tempfile
import time
import unittest

from invoice_extract import gate
from pdf_columns import parse_words, read_pdf

HAVE_REPORTLAB = shutil.which("pdftotext") is not None and importlib.util.find_spec("reportlab") is not None


def _pdf(path: pathlib.Path, pages: list[list[tuple]]) -> None:
    """Each page is a list of (label, amount) or (text,) rows drawn at 20-point spacing."""
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    for rows in pages:
        y = 780
        c.drawString(60, y, "Dobavljac: MOCK DOBAVLJAC DOO")
        y -= 20
        c.drawString(60, y, "Broj: 22-3000-000340")
        y -= 30
        for row in rows:
            c.drawString(60, y, row[0])
            if len(row) > 1:
                c.drawRightString(520, y, row[1])
            y -= 20
        c.showPage()
    c.save()


def _gate(fields: dict) -> tuple[bool, list[str]]:
    _, problems = gate(dict(fields))
    return not problems, problems


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab and poppler are test dependencies")
class TotalsOnPageTwo(unittest.TestCase):
    def test_page_two_totals_are_the_numbers_the_gate_gets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "two_pages.pdf"
            # page 1: items only (2 x 50 = 100); page 2: the real totals block, a different amount
            _pdf(path, [
                [("A-1", "2"), ("Laminat", ""), ("50,00", ""), ("100,00", "")],
                [("Iznos bez PDV", "2000,00"), ("PDV 17%", "340,00"), ("Ukupno", "2340,00")],
            ])
            fields, reason = read_pdf(path)
        self.assertEqual(reason, "pdf-columns")
        self.assertAlmostEqual(fields["net_total"], 2000.0, places=2)
        self.assertAlmostEqual(fields["vat"], 340.0, places=2)
        self.assertAlmostEqual(fields["total"], 2340.0, places=2)
        self.assertIn("3000", fields.get("invoice_no") or "", "the number from page 1 must survive a page-2 total")
        ok, problems = _gate(fields)
        self.assertTrue(ok, problems)

    def test_a_wrong_page_two_total_is_not_verified(self):
        # the exact audit file shape: page 2 prints 2000 + 340 but a total of 9999. The reader must hand those three
        # printed numbers to the gate; the gate must refuse. Nothing may be recomputed from page 1's items.
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "bad_p2.pdf"
            _pdf(path, [
                [("A-1", "2"), ("Laminat", ""), ("50,00", ""), ("100,00", "")],
                [("Iznos bez PDV", "2000,00"), ("PDV 17%", "340,00"), ("Ukupno", "9999,00")],
            ])
            fields, reason = read_pdf(path)
        self.assertEqual(reason, "pdf-columns")
        self.assertAlmostEqual(fields["total"], 9999.0, places=2)
        ok, problems = _gate(fields)
        self.assertFalse(ok, "a page-2 total that does not add up must never verify")
        self.assertTrue(any("do not add up" in p or "!=" in p for p in problems), problems)


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab and poppler are test dependencies")
class DisagreeingPages(unittest.TestCase):
    def test_two_pages_with_different_totals_are_unverified_not_a_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "conflict.pdf"
            _pdf(path, [
                [("Iznos bez PDV", "100,00"), ("PDV 17%", "17,00"), ("Ukupno", "117,00")],
                [("Iznos bez PDV", "200,00"), ("PDV 17%", "34,00"), ("Ukupno", "234,00")],
            ])
            fields, reason = read_pdf(path)
        self.assertEqual(reason, "conflicting-totals")
        self.assertTrue(fields.get("totals_conflict"))
        printed = {100.0, 200.0, 17.0, 34.0, 117.0, 234.0}
        for key in ("net_total", "vat", "total"):
            if fields.get(key) is not None:
                self.assertIn(round(fields[key], 2), printed, "only a number the document printed may appear")
        ok, problems = _gate(fields)
        self.assertFalse(ok, "two contradictory totals blocks cannot be verified")
        self.assertTrue(problems)

    def test_the_plain_text_fallback_cannot_verify_one_page_of_a_conflict(self):
        # the audit shape: page 1 alone adds up, page 2 says something else. The column reader must stay the source
        # so the gate sees the contradiction, instead of falling through to a page-1-only text read.
        from ocr_adapter import extract_any
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "conflict2.pdf"
            _pdf(path, [
                [("Osnovica", "100,00"), ("PDV 17%", "17,00"), ("Ukupno", "117,00")],
                [("Osnovica", "200,00"), ("PDV 17%", "34,00"), ("Ukupno", "234,00")],
            ])
            fields, _text, source = extract_any(path)
        self.assertEqual(source, "conflicting-totals")
        ok, problems = _gate(fields)
        self.assertFalse(ok, "a later page contradicts page 1; the document must not verify")
        self.assertTrue(problems)

    def test_a_continuation_page_with_the_same_totals_is_one_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "repeat.pdf"
            block = [("Iznos bez PDV", "100,00"), ("PDV 17%", "17,00"), ("Ukupno", "117,00")]
            _pdf(path, [block, block])
            fields, reason = read_pdf(path)
        self.assertEqual(reason, "pdf-columns")
        self.assertAlmostEqual(fields["total"], 117.0, places=2)
        ok, problems = _gate(fields)
        self.assertTrue(ok, problems)


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab and poppler are test dependencies")
class NoTotalsAnywhere(unittest.TestCase):
    def test_a_two_page_document_without_totals_stays_no_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "delivery.pdf"
            _pdf(path, [
                [("A-1", "2"), ("Laminat", ""), ("50,00", ""), ("100,00", "")],
                [("A-2", "1"), ("Lajsna", ""), ("20,00", ""), ("20,00", "")],
            ])
            fields, reason = read_pdf(path)
        self.assertEqual(reason, "no-totals")
        self.assertEqual(fields, {})
        ok, problems = _gate(fields)
        self.assertFalse(ok)
        self.assertTrue(problems)


def _labelled_page(rows: int) -> list[dict]:
    """`rows` repeating label+amount lines - the shape of the audit's 30 KB CPU bomb."""
    words: list[dict] = []
    y = 60.0
    for index in range(rows):
        for label, amount in (("Iznos bez PDV", "100,00"), ("PDV 17%", "17,00"), ("Ukupno", "117,00")):
            words.append({"text": label, "x0": 50, "x1": 140, "y0": y, "y1": y + 9, "page": 1})
            words.append({"text": amount, "x0": 480, "x1": 530, "y0": y, "y1": y + 9, "page": 1})
            y += 12.0
    return words


class BoundedSearch(unittest.TestCase):
    def test_a_page_of_repeating_labelled_rows_finishes_under_five_seconds(self):
        words = _labelled_page(1600)              # 9600 words, the size that used to take 107 s
        started = time.monotonic()
        fields, reason = parse_words(words)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, "identity search must be bounded; took {:.2f}s".format(elapsed))
        self.assertEqual(reason, "pdf-columns")
        self.assertAlmostEqual(fields["net_total"], 100.0, places=2)
        self.assertAlmostEqual(fields["vat"], 17.0, places=2)
        self.assertAlmostEqual(fields["total"], 117.0, places=2)

    def test_candidate_lists_do_not_grow_with_repeated_rows(self):
        small, _ = parse_words(_labelled_page(3))
        large, _ = parse_words(_labelled_page(600))
        for key in ("net_total", "vat", "total"):
            self.assertAlmostEqual(small[key], large[key], places=2)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("pdftotext"), "the column reader shells out to poppler")
class PartialTotalsOnALaterPage(unittest.TestCase):
    """A page-2 'Ukupno 9999,00' must not be overwritten by page-1 arithmetic."""

    def _pdf(self, path):
        from reportlab.pdfgen import canvas
        c = canvas.Canvas(str(path))
        c.drawString(50, 800, "FAKTURA 1")
        c.drawString(50, 780, "Dobavljac X")
        c.drawString(50, 740, "Artikal A")
        c.drawString(300, 740, "20")
        c.drawString(380, 740, "100,00")
        c.drawString(470, 740, "2000,00")
        c.drawString(380, 700, "PDV 17%:")
        c.drawString(470, 700, "340,00")
        c.showPage()
        c.drawString(50, 700, "Ukupno: 9999,00")
        c.save()

    def test_total_only_on_page_two_is_kept_and_refused(self):
        import tempfile
        from pathlib import Path
        import invoice_extract
        import ocr_adapter
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "onlytotal.pdf"
            self._pdf(path)
            fields, _text, source = ocr_adapter.extract_any(path)
            self.assertEqual(source, "pdf-columns")
            self.assertEqual(float(fields.get("total")), 9999.0)
            _data, problems = invoice_extract.gate(dict(fields))
            self.assertTrue(any("9999" in p for p in problems), problems)


class InvoiceNumberExtraction(unittest.TestCase):
    """The number must come from the label's own row and must contain a digit."""

    def rows(self, *lines):
        return [[{"text": token} for token in line.split()] for line in lines]

    def test_value_on_the_same_row(self):
        import pdf_columns
        self.assertEqual(pdf_columns._invoice_no(self.rows("Faktura br: 82211")), "82211")

    def test_next_row_word_is_not_stolen(self):
        import pdf_columns
        self.assertIsNone(pdf_columns._invoice_no(self.rows("Broj:", "Usora 74230")))

    def test_value_without_a_digit_is_refused(self):
        import pdf_columns
        self.assertIsNone(pdf_columns._invoice_no(self.rows("Broj: Usora")))

    def test_slash_and_dash_numbers_are_kept(self):
        import pdf_columns
        self.assertEqual(pdf_columns._invoice_no(self.rows("Invoice No: 23/300999")), "23/300999")

    def test_column_header_broj_is_not_a_label(self):
        import pdf_columns
        # "broj | naziv | EAN" is the item table header, and the next row carries a barcode
        self.assertIsNone(pdf_columns._invoice_no(self.rows("broj Naziv EAN", "1 Artikal 1405011120037396")))

    def test_long_digit_run_is_a_barcode_not_a_number(self):
        import pdf_columns
        self.assertIsNone(pdf_columns._invoice_no(self.rows("Broj racuna: 218981800001")))

    def test_number_printed_in_the_title(self):
        import pdf_columns
        self.assertEqual(pdf_columns._invoice_no(self.rows("RACUN-OTPREMNICA 211-21")), "211-21")
        self.assertEqual(pdf_columns._invoice_no(self.rows("FAKTURA 106/22")), "106/22")

    def test_a_date_after_the_document_word_is_not_a_number(self):
        import pdf_columns
        self.assertIsNone(pdf_columns._invoice_no(self.rows("Racun od 12.05.2022")))

    def test_two_different_numbers_mean_none(self):
        import pdf_columns
        self.assertIsNone(pdf_columns._invoice_no(self.rows("Faktura br: 82211", "Faktura br: 82212")))

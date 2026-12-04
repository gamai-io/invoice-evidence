"""The scanned path: detect the scan, render it, OCR it, and never fill a number the page did not show.

The round trips (reportlab -> PDF -> raster -> Tesseract) are skipped with a reason when the binaries are missing.
Everything else - detection, language fallback, deadline, tmp cleanup, "no totals means unverified" - is pure
logic and runs everywhere.

    python3 -m pytest tests/test_pdf_scan.py -q
"""
from __future__ import annotations

import importlib.util
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pdf_scan
from invoice_extract import gate

HAVE_REPORTLAB = importlib.util.find_spec("reportlab") is not None
HAVE_RENDER = bool(shutil.which("pdftoppm"))
HAVE_OCR = bool(shutil.which("tesseract")) and "bos" in (subprocess.run(
    ["tesseract", "--list-langs"], capture_output=True, text=True).stdout or "")


def make_text_pdf(path: pathlib.Path, rows: list[tuple[str, str]], pages: int = 1) -> pathlib.Path:
    """A born-digital invoice: labels on the left, amounts on the right, same row."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(595, 842))
    for page in range(pages):
        c.setFont("Helvetica", 18)
        c.drawString(50, 780, "FAKTURA / RACUN")
        y = 700
        for label, amount in rows:
            c.drawString(50, y, label)
            if amount:
                c.drawRightString(520, y, amount)
            y -= 40
        c.showPage()
    c.save()
    return path


def rasterise_to_image(pdf: pathlib.Path, prefix: pathlib.Path, dpi: int = 200) -> pathlib.Path:
    """One page as a PNG, the way a scanner would hand it over."""
    subprocess.run(["pdftoppm", "-f", "1", "-l", "1", "-r", str(dpi), "-png", "-singlefile",
                    str(pdf), str(prefix)], check=True, capture_output=True)
    return prefix.with_suffix(".png")


def make_scanned_pdf(source_pdf: pathlib.Path, out_pdf: pathlib.Path, pages: int = 1) -> pathlib.Path:
    """Wrap the rendered image in a PDF with no text layer at all - the real 'scan' the corpus contains."""
    from reportlab.pdfgen import canvas

    with tempfile.TemporaryDirectory() as tmp:
        png = rasterise_to_image(source_pdf, pathlib.Path(tmp) / "page")
        c = canvas.Canvas(str(out_pdf), pagesize=(595, 842))
        for _ in range(pages):
            c.drawImage(str(png), 0, 0, width=595, height=842)
            c.showPage()
        c.save()
    return out_pdf


INVOICE_ROWS = [
    ("IZNOS BEZ PDV", "840,00"),
    ("PDV 17%", "142,80"),
    ("ZA UPLATU", "982,80"),
]


def fake_ocr(text: str, words: list[dict] | None = None) -> tuple:
    """An OCR seam: the page is known, so the test does not depend on Tesseract."""
    def run(image, langs=pdf_scan.DEFAULT_LANGS, psm=6, timeout=180, deadline=None):
        return {"text": text, "words": words or [], "lang": "bos",
                "chars": len("".join(text.split()))}
    return run


@unittest.skipUnless(HAVE_REPORTLAB and HAVE_RENDER, "needs reportlab and pdftoppm to build a raster PDF")
class ScanDetection(unittest.TestCase):
    def test_a_text_pdf_is_not_a_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_text_pdf(pathlib.Path(tmp) / "digital.pdf", INVOICE_ROWS)
            stats = pdf_scan.text_stats(pdf)
            self.assertGreater(stats["chars_per_page"], 20)
            self.assertTrue(pdf_scan.has_text_layer(pdf))

    def test_an_image_only_pdf_is_a_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            digital = make_text_pdf(pathlib.Path(tmp) / "digital.pdf", INVOICE_ROWS)
            scan = make_scanned_pdf(digital, pathlib.Path(tmp) / "scan.pdf")
            stats = pdf_scan.text_stats(scan)
            self.assertEqual(stats["chars"], 0)
            self.assertFalse(pdf_scan.has_text_layer(scan))
            self.assertGreaterEqual(stats["pages"], 1)


class TsvReader(unittest.TestCase):
    """Regression: a `"` inside OCR text used to swallow every following TSV row."""

    HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"

    def row(self, line: int, word: int, text: str, left: int = 100) -> str:
        return "5\t1\t1\t1\t%d\t%d\t%d\t50\t40\t20\t95\t%s\n" % (line, word, left, text)

    def test_a_quote_in_a_word_does_not_swallow_rows(self):
        tsv = self.HEADER + self.row(1, 1, 'G1"') + self.row(1, 2, "valve") + self.row(2, 1, "Ukupno")
        text, words = pdf_scan.tsv_words(tsv)
        self.assertEqual(len(words), 3)
        self.assertIn("Ukupno", text)
        self.assertIn('G1"', text)

    def test_words_keep_their_boxes_and_lines(self):
        tsv = self.HEADER + self.row(1, 1, "IZNOS", left=60) + self.row(1, 2, "840,00", left=480)
        _text, words = pdf_scan.tsv_words(tsv)
        self.assertEqual([w["text"] for w in words], ["IZNOS", "840,00"])
        self.assertAlmostEqual(words[1]["x0"], 480.0)


class LanguageFallback(unittest.TestCase):
    def test_first_readable_language_wins_and_stops(self):
        calls: list[str] = []

        def fake(image, lang, psm=6, timeout=180):
            calls.append(lang)
            return ("", []) if lang == "bos" else ("UKUPNO ZA UPLATU 982,80", [{"text": "UKUPNO", "x0": 1, "x1": 2,
                                                                                "y0": 3, "y1": 4}])

        with mock.patch.object(pdf_scan, "_run_tesseract", side_effect=fake):
            read = pdf_scan.ocr_image("page.png", langs=("bos", "hrv", "eng"))
        self.assertEqual(read["lang"], "hrv")
        self.assertEqual(calls, ["bos", "hrv"], "the ladder must stop at the first readable language")

    def test_no_language_that_reads_anything_raises_with_the_reason(self):
        with mock.patch.object(pdf_scan, "_run_tesseract", side_effect=OSError("boom")):
            with self.assertRaises(pdf_scan.ScanUnavailable) as caught:
                pdf_scan.ocr_image("page.png", langs=("bos", "hrv"))
        self.assertIn("tesseract read nothing", str(caught.exception))


class MissingTool(unittest.TestCase):
    def test_missing_tesseract_is_a_named_failure_not_an_empty_invoice(self):
        with mock.patch.object(pdf_scan.shutil, "which", return_value=None):
            with self.assertRaises(pdf_scan.ScanUnavailable) as caught:
                pdf_scan.scan("whatever.pdf")
        self.assertIn("tesseract", str(caught.exception))


@unittest.skipUnless(HAVE_REPORTLAB and HAVE_RENDER, "needs reportlab and pdftoppm to build a raster PDF")
class ScanLifecycle(unittest.TestCase):
    """Deadline, cleanup and the no-invention rule, with a known page fed through the OCR seam."""

    def make_scan(self, tmp: str, pages: int = 1) -> pathlib.Path:
        digital = make_text_pdf(pathlib.Path(tmp) / "digital.pdf", INVOICE_ROWS, pages=pages)
        return make_scanned_pdf(digital, pathlib.Path(tmp) / "scan.pdf", pages=pages)

    def test_tmp_pages_are_cleaned_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            scan = self.make_scan(tmp)
            _fields, _text, _source, detail = pdf_scan.extract(scan, dpi=72, _ocr=fake_ocr("UKUPNO 982,80"))
            self.assertTrue(detail["tmp_cleaned"])
            self.assertFalse(pathlib.Path(detail["tmp_dir"]).exists())

    def test_the_deadline_stops_the_loop_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            scan = self.make_scan(tmp, pages=2)
            detail = pdf_scan.scan(scan, dpi=72, deadline_s=0.0, _ocr=fake_ocr("UKUPNO"))
            self.assertTrue(detail["truncated"])
            self.assertTrue(all(page["error"] == "deadline" for page in detail["per_page"]))
            self.assertLess(detail["duration_s"], 5.0)

    def test_a_failed_page_keeps_the_pages_already_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            scan = self.make_scan(tmp, pages=2)
            calls = {"n": 0}

            def sometimes(image, langs=pdf_scan.DEFAULT_LANGS, psm=6, timeout=180, deadline=None):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise pdf_scan.ScanUnavailable("boom")
                return {"text": "UKUPNO ZA UPLATU 982,80", "words": [], "lang": "bos", "chars": 22}

            detail = pdf_scan.scan(scan, dpi=72, _ocr=sometimes)
        self.assertEqual(detail["pages_read"], 1)
        self.assertEqual(detail["per_page"][1]["error"], "ocr-failed: boom")
        self.assertIn("UKUPNO", detail["text"])

    def test_ocr_text_without_totals_stays_unverified(self):
        # A customer card, a contract, a delivery note: read by OCR, no totals block. The gate must refuse, and
        # the fields must carry no numbers at all - a filled 0.00 would be a number nobody printed.
        with tempfile.TemporaryDirectory() as tmp:
            scan = self.make_scan(tmp)
            noise = "GAMA TRADE DOO\nAnaliticka kartica po partneru\nSALDO 122,85 0,00 122,85\n"
            fields, text, source, detail = pdf_scan.extract(scan, dpi=72, _ocr=fake_ocr(noise))
            self.assertEqual(source, "ocr-scan")
            self.assertIn("Analiticka", text)
            self.assertIsNone(fields.get("net_total"))
            self.assertIsNone(fields.get("vat"))
            self.assertIsNone(fields.get("total"))
            _, problems = gate(dict(fields, items=[]))
            self.assertTrue(problems, "no totals block must be unverified")
            self.assertEqual(detail["reason"], "no-totals", "text was read; the totals block was not there")

    def test_currency_symbols_do_not_hide_an_amount(self):
        from pdf_columns import parse_words

        def row(amount: str) -> list[dict]:
            return [
                {"text": "ZA", "x0": 60, "x1": 90, "y0": 100, "y1": 114},
                {"text": "UPLATU", "x0": 95, "x1": 160, "y0": 100, "y1": 114},
                {"text": amount, "x0": 480, "x1": 540, "y0": 100, "y1": 114},
            ]

        glued, _ = parse_words(row("331,50€"))
        self.assertEqual(glued, {}, "control: the anchored money token must reject a glued symbol")
        cleaned = [w for w in (pdf_scan._strip_currency(word) for word in row("331,50€")) if w]
        fields, _reason = parse_words(cleaned)
        self.assertAlmostEqual(fields.get("total"), 331.50, places=2)


@unittest.skipUnless(HAVE_REPORTLAB and HAVE_RENDER and HAVE_OCR,
                     "needs reportlab, poppler and the bos Tesseract model")
class ScanRoundTrip(unittest.TestCase):
    def test_a_rendered_scan_is_read_and_verified_by_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            digital = make_text_pdf(pathlib.Path(tmp) / "digital.pdf", INVOICE_ROWS)
            scan = make_scanned_pdf(digital, pathlib.Path(tmp) / "scan.pdf")
            fields, text, source, detail = pdf_scan.extract(scan, dpi=200)
        self.assertGreater(detail["chars"], 20, "OCR read nothing: %s" % detail["per_page"])
        self.assertEqual(source, "ocr-scan")
        self.assertIsNotNone(fields.get("total"), "the totals block was printed but not read")
        self.assertAlmostEqual(fields["total"], 982.80, places=2)
        self.assertAlmostEqual(fields["vat"], 142.80, places=2)
        _, problems = gate(dict(fields, items=fields.get("items") or []))
        self.assertEqual(problems, [], "the gate should accept a clean rendered invoice; got %s" % problems)

    def test_extract_any_reaches_the_scan_path_when_the_first_page_ocr_fails(self):
        import ocr_adapter

        with tempfile.TemporaryDirectory() as tmp:
            digital = make_text_pdf(pathlib.Path(tmp) / "digital.pdf", INVOICE_ROWS)
            scan = make_scanned_pdf(digital, pathlib.Path(tmp) / "scan.pdf")
            # the old route rasterises only page 1 through `rasterise`; simulate it failing so the last route runs
            with mock.patch.object(ocr_adapter, "rasterise", return_value=(None, "simulated failure")):
                fields, _text, source = ocr_adapter.extract_any(scan)
        self.assertEqual(source, "ocr-scan")
        self.assertIsNotNone(fields.get("total"))

    def test_the_scan_fallback_declines_a_pdf_that_has_text(self):
        import ocr_adapter

        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_text_pdf(pathlib.Path(tmp) / "note.pdf", [("OTPREMNICA", ""), ("Kolicina 5", "")])
            result, why = ocr_adapter._scan_fallback(pdf)
        self.assertIsNone(result)
        self.assertEqual(why, "has-text-layer")

    def test_extract_any_does_not_ocr_a_pdf_that_has_text(self):
        # A born-digital delivery note: text layer, no totals. OCR cannot add a totals block, so the scan path
        # must decline (and the source must not claim it read a scan).
        with tempfile.TemporaryDirectory() as tmp:
            pdf = make_text_pdf(pathlib.Path(tmp) / "note.pdf", [("OTPREMNICA", ""), ("Kolicina 5", "")])
            import ocr_adapter
            _fields, _text, source = ocr_adapter.extract_any(pdf)
        self.assertNotEqual(source, "ocr-scan")


if __name__ == "__main__":
    unittest.main()

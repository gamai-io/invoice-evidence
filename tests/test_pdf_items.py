"""Line items are accepted only when the printed row proves itself arithmetically.

Every PDF here is built in tmp with reportlab. The cases are the ones that matter for the batch CSV: a three-column
row, a row whose amount does not equal qty * price, a delivery note with quantities and no prices, a scanned page
with no text, several pages, and the document-level reconciliation against the net.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile
import shutil
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pdf_items

HAVE_REPORTLAB = (importlib.util.find_spec("reportlab") is not None
                  and shutil.which("pdftotext") is not None)  # the reader shells out to poppler

COLUMNS = ((60, "left"), (330, "right"), (400, "right"), (470, "right"))


def _pdf(path: pathlib.Path, pages: list[list[tuple]]) -> pathlib.Path:
    """`pages` is a list of pages; each page a list of (description, *numbers) rows in the four columns."""
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    for page in pages:
        top = 780
        for row in page:
            for (x, align), cell in zip(COLUMNS, row):
                text = str(cell)
                if align == "right":
                    c.drawRightString(x, top, text)
                else:
                    c.drawString(x, top, text)
            top -= 22
        c.showPage()
    c.save()
    return path


def _text_pdf(path: pathlib.Path, lines: list[str]) -> pathlib.Path:
    """A monospaced page so `pdftotext -layout` keeps the column positions the real exports have."""
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path), pagesize=(595, 842))
    c.setFont("Courier", 8)
    top = 780
    for line in lines:
        c.drawString(25, top, line)
        top -= 11
        if top < 40:
            c.showPage()
            c.setFont("Courier", 8)
            top = 780
    c.showPage()
    c.save()
    return path


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
class ExtractItems(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_three_column_rows_are_read(self):
        path = _pdf(self.dir / "three.pdf", [[
            ("Compressor 5", "2", "1.531,48", "3.062,96"),
            ("Hose 10m", "1", "120,00", "120,00"),
        ]])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["name"], "Compressor 5")
        self.assertEqual(items[0]["qty"], 2.0)
        self.assertAlmostEqual(items[0]["unit_price"], 1531.48, places=2)
        self.assertAlmostEqual(items[0]["line_total"], 3062.96, places=2)

    def test_row_that_fails_qty_times_price_is_refused(self):
        # 2 * 100 = 200, but the printed amount is 250: a discount column, a wrong total, or a wrapped row - the
        # parser does not know which, so it contributes nothing.
        path = _pdf(self.dir / "wrong.pdf", [[("Widget", "2", "100,00", "250,00")]])
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_a_price_without_an_amount_is_refused(self):
        # Delivery-note shape: quantities and a unit price, no line amount. Inventing qty*price would be a guess.
        path = _pdf(self.dir / "delivery.pdf", [[("Sadza GH-40", "2000.000", "", "")]])
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_empty_pdf_has_no_items(self):
        path = _pdf(self.dir / "empty.pdf", [[]])
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_scanned_page_invents_nothing(self):
        from reportlab.pdfgen import canvas
        path = self.dir / "scan.pdf"
        c = canvas.Canvas(str(path), pagesize=(595, 842))
        c.rect(40, 400, 500, 300, fill=1)               # a page that is an image, not text
        c.showPage()
        c.save()
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_multiple_pages_are_all_read(self):
        path = _pdf(self.dir / "pages.pdf", [
            [("First part", "1", "10,00", "10,00")],
            [("Second part", "3", "5,00", "15,00")],
        ])
        items = pdf_items.extract_items(path)
        self.assertEqual([item["name"] for item in items], ["First part", "Second part"])
        self.assertEqual(len(items), 2)

    def test_items_reconcile_with_the_net(self):
        path = _pdf(self.dir / "reconciles.pdf", [[
            ("A", "1", "20,00", "20,00"),
            ("B", "2", "5,00", "10,00"),
        ]])
        result = pdf_items.extract(path, net_total=30.0)
        self.assertTrue(result["items_reconcile"])
        self.assertEqual(result["items_confidence"], "high")
        self.assertAlmostEqual(result["items_sum"], 30.0, places=2)

    def test_items_that_miss_the_net_lose_confidence(self):
        path = _pdf(self.dir / "misses.pdf", [[("A", "1", "20,00", "20,00")]])
        result = pdf_items.extract(path, net_total=99.0)
        self.assertFalse(result["items_reconcile"])
        self.assertEqual(result["items_confidence"], "low")

    def test_no_net_means_no_reconciliation(self):
        path = _pdf(self.dir / "nonet.pdf", [[("A", "1", "20,00", "20,00")]])
        result = pdf_items.extract(path)                      # net not passed: cannot judge, so it does not judge
        self.assertFalse(result["items_reconcile"])
        self.assertEqual(result["items"], [{"code": "", "name": "A", "qty": 1.0,
                                            "unit_price": 20.0, "line_total": 20.0}])

    def test_integer_quantity_is_accepted(self):
        # Real predracun: "Bronze OLX shop   1   50.43   0%   59.00" has an integer qty and a gross amount that
        # is not qty * price, so it must stay empty; a plain "1" quantity with a matching amount must not.
        path = _pdf(self.dir / "integer.pdf", [[("Service", "1", "50,43", "50,43")]])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["qty"], 1.0)

    def test_gross_amount_row_is_refused(self):
        # The OLX predracun row: qty * price = 50.43 is the net, but the only printed amount is 59.00 (gross).
        path = _pdf(self.dir / "gross.pdf", [[("Bronze OLX shop", "1", "50,43", "59,00")]])
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_missing_file_returns_no_items(self):
        self.assertEqual(pdf_items.extract_items(self.dir / "nope.pdf"), [])


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab is a test-only dependency")
class DiscountsCurrencyAndWrappedRows(unittest.TestCase):
    """RABAT_CURRENCY_V1 (2026-12-04): the ten text-layer files that produced no row.

    Each case is a real document shape. A row is still accepted only when the document's own printed numbers prove
    it; when the proof is missing the row stays out, because a ledger line that was guessed is worse than none.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rabat_percent_column_is_applied(self):
        # gama10: 15 x 260,76 = 3.911,40; rabat 3,0 % = 117,35; net 3.794,18. Both printed numbers agree with the
        # base, so the row is proven - and the gross 4.439,20 must not be taken as the line total.
        path = _text_pdf(self.dir / "rabat.pdf", [
            "Red Naziv                    Jm   Kolicina   Cijena  Rabat %  Rabat iznos   Vrijednost bez PDV   PDV",
            "1   Aqualux tem. za metal    KOM     15,00    260,76      3,0       117,35              3794,18    645,01",
            "Ukupan iznos bez PDV 3.794,18",
        ])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["qty"], 15.0)
        self.assertAlmostEqual(items[0]["unit_price"], 260.76, places=2)
        self.assertAlmostEqual(items[0]["line_total"], 3794.18, places=2)
        self.assertTrue(pdf_items.extract(path, net_total=3794.18)["items_reconcile"])

    def test_signed_discount_row_is_accepted(self):
        path = _text_pdf(self.dir / "signed.pdf", ["Artikal                2    100,00     -20,00     180,00"])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["line_total"], 180.0, places=2)

    def test_discount_header_without_a_printed_discount_invents_nothing(self):
        # 2 x 100 = 200 and the amount is 180: the 20 is *not* printed anywhere, so the row is a wrong total, not a
        # proven discount. The header alone is not evidence.
        path = _text_pdf(self.dir / "header-only.pdf", [
            "Naziv                    Kolicina   Cijena   Rabat   Iznos",
            "Artikal                     2        100,00            180,00",
        ])
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_gross_row_is_read_only_when_it_reconciles_with_the_net(self):
        # OLX predracun: the only printed amount is 59,00 = 50,43 x 1,17 ("Iznos sa PDV-om"), the net 50,43 is
        # printed in the totals block. The strict pass keeps refusing it; the second pass accepts it only because
        # 1 x 50,43 is exactly the document's own net.
        path = _text_pdf(self.dir / "olx.pdf", [
            "Naziv usluge                    Kolicina   Cijena   Popust   Iznos sa PDV-om",
            "Bronze OLX shop                     1      50.43       0%            59.00",
            "Sveukupno bez PDV (KM):   50.43",
            "Iznos PDV (17%) (KM):      8.57",
            "Sveukupno sa PDV (17%):   59.00",
        ])
        self.assertEqual(pdf_items.extract_items(path), [])          # strict pass: 50,43 is not printed in the row
        result = pdf_items.extract(path, net_total=50.43)
        self.assertEqual(len(result["items"]), 1)
        self.assertAlmostEqual(result["items"][0]["line_total"], 50.43, places=2)
        self.assertTrue(result["items_reconcile"])

    def test_gross_row_that_does_not_reconcile_stays_out(self):
        path = _text_pdf(self.dir / "olx-wrong-net.pdf", [
            "Naziv usluge                    Kolicina   Cijena   Popust   Iznos sa PDV-om",
            "Bronze OLX shop                     1      50.43       0%            59.00",
            "Sveukupno bez PDV (KM):   40.00",
        ])
        result = pdf_items.extract(path, net_total=40.0)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["items_confidence"], "none")

    def test_dollar_rows_are_read(self):
        path = _text_pdf(self.dir / "usd.pdf", [
            "Description                                 Qty   Unit price      Amount",
            "Plugsky Scale                                 1     $120.00      $120.00",
            "Subtotal                                                   $120.00",
        ])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["unit_price"], 120.0, places=2)
        self.assertAlmostEqual(items[0]["line_total"], 120.0, places=2)

    def test_euro_suffix_is_read(self):
        path = _text_pdf(self.dir / "eur.pdf", ["Artikal                3     10,00 EUR     30,00 EUR"])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["line_total"], 30.0, places=2)

    def test_two_currencies_in_one_document_are_refused(self):
        # A ledger cannot add KM and dollars: the file contributes no rows at all, even though each row is
        # arithmetically correct on its own.
        path = _text_pdf(self.dir / "mixed.pdf", [
            "Artikal A              1    20,00 KM      20,00 KM",
            "Artikal B              1    $30.00        $30.00",
        ])
        self.assertEqual(pdf_items.extract_items(path), [])

    def test_three_decimal_amounts_are_read(self):
        path = _text_pdf(self.dir / "three-dec.pdf", ["Dio                    1     120,500      120,500"])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["line_total"], 120.5, places=2)

    def test_wrapped_description_is_joined_to_its_row(self):
        path = _text_pdf(self.dir / "wrapped.pdf", [
            "1   Crijevo za pjeskarenje 19x7        10    20,00     200,00",
            "    Abrazivno crijevo, rola od metala",
            "2   Dizna                              1     160,00    160,00",
        ])
        items = pdf_items.extract_items(path)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["name"], "Crijevo za pjeskarenje 19x7 Abrazivno crijevo, rola od metala")
        self.assertEqual(items[1]["name"], "Dizna")
        self.assertAlmostEqual(items[0]["line_total"], 200.0, places=2)

    def test_a_line_without_numbers_is_not_an_item(self):
        path = _text_pdf(self.dir / "prose.pdf", [
            "Dana 15.11.2023 u iznosu od 2100KM.",
            "Za masinu MARK X i servis u GAMA TRADE DOO Usora Zabljak bb",
        ])
        self.assertEqual(pdf_items.extract_items(path), [])


class ReconcileArithmetic(unittest.TestCase):
    def test_one_percent_tolerance(self):
        items = [{"line_total": 100.0}]
        self.assertTrue(pdf_items.reconcile(items, 100.9)[0])
        self.assertFalse(pdf_items.reconcile(items, 102.0)[0])

    def test_empty_rows_never_reconcile(self):
        self.assertFalse(pdf_items.reconcile([], 0.0)[0])


class LayoutSecondReading(unittest.TestCase):
    """LAYOUT_RECONCILE_V1: a scan's flat OCR text can prove rows that do not add up; the columns are the second
    reading, and the net decides which reading stands."""

    FLAT = "Artikal 1            1       10,00        10,00\n"

    def test_layout_rows_are_used_when_the_flat_rows_do_not_reconcile(self):
        laid = pdf_items.items_from_text("Artikal 1            5       20,00       100,00\n")
        with mock.patch.object(pdf_items, "_layout_items", return_value=laid) as second:
            out = pdf_items.extract("missing.pdf", net_total=100.0, text=self.FLAT)
        second.assert_called_once()
        self.assertTrue(out["items_reconcile"])
        self.assertAlmostEqual(out["items_sum"], 100.0, places=2)

    def test_layout_rows_that_do_not_reconcile_are_not_used(self):
        laid = pdf_items.items_from_text("Artikal 1            5       20,00        90,00\n")
        with mock.patch.object(pdf_items, "_layout_items", return_value=laid):
            out = pdf_items.extract("missing.pdf", net_total=100.0, text=self.FLAT)
        self.assertFalse(out["items_reconcile"])
        self.assertAlmostEqual(out["items_sum"], 10.0, places=2)

    def test_no_second_reading_when_the_flat_rows_already_reconcile(self):
        with mock.patch.object(pdf_items, "_layout_items") as second:
            out = pdf_items.extract("missing.pdf", net_total=10.0, text=self.FLAT)
        second.assert_not_called()
        self.assertTrue(out["items_reconcile"])


if __name__ == "__main__":
    unittest.main()


class ItemsFromText(unittest.TestCase):
    """A scan has no text layer; its OCR text is the only layout. Same rules, same refusal."""

    def test_column_text_yields_a_row(self):
        body = "Artikal 1            2       50,00        100,00\n"
        items = pdf_items.items_from_text(body)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["line_total"], 100.0, places=2)

    def test_flat_paragraph_invents_nothing(self):
        self.assertEqual(pdf_items.items_from_text("Ukupno za platiti 100,00 KM"), [])

    def test_empty_text_is_empty(self):
        self.assertEqual(pdf_items.items_from_text(""), [])
        self.assertEqual(pdf_items.items_from_text("   "), [])

    def test_rows_that_do_not_multiply_are_dropped(self):
        body = "Artikal 1            2       50,00        999,00\n"
        self.assertEqual(pdf_items.items_from_text(body), [])

    def test_row_that_starts_with_its_quantity_is_read(self):
        """ROW_START_V1: a scan prints the quantity at the start of the line, with no description before it."""
        body = "1       1.542,45 €     1.542,45 €\n"
        items = pdf_items.items_from_text(body)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["qty"], 1.0)
        self.assertAlmostEqual(items[0]["line_total"], 1542.45, places=2)

    def test_wrapped_cells_are_joined_only_when_they_multiply(self):
        """WRAPPED_ROW_V1: quantity ends the description line, price and amount start the next one."""
        body = ("72003     10130401  AFC Air Filter Cartridge                    6\n"
                "32,50 €      195,00 €\n")
        items = pdf_items.items_from_text(body)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["qty"], 6.0)
        self.assertAlmostEqual(items[0]["line_total"], 195.0, places=2)
        self.assertIn("AFC Air Filter Cartridge", items[0]["name"])

    def test_wrapped_amount_on_the_next_line(self):
        body = ("4004    10110929 CAF-2 Water separator for abrasive blasting G1\"     1     69,55 €\n"
                "69,55 €\n")
        items = pdf_items.items_from_text(body)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["line_total"], 69.55, places=2)

    def test_wrapped_cells_that_do_not_multiply_are_refused(self):
        body = ("4004    10110929  Water separator                                    1     69,55 €\n"
                "75,00 €\n")
        self.assertEqual(pdf_items.items_from_text(body), [])

    def test_name_comes_from_the_line_above_its_numbers(self):
        body = ("7001    10110031 SYSTEM-50-COMFORT\n"
                "1       1.542,45 €     1.542,45 €\n")
        items = pdf_items.items_from_text(body)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "SYSTEM-50-COMFORT")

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
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pdf_items

HAVE_REPORTLAB = importlib.util.find_spec("reportlab") is not None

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


class ReconcileArithmetic(unittest.TestCase):
    def test_one_percent_tolerance(self):
        items = [{"line_total": 100.0}]
        self.assertTrue(pdf_items.reconcile(items, 100.9)[0])
        self.assertFalse(pdf_items.reconcile(items, 102.0)[0])

    def test_empty_rows_never_reconcile(self):
        self.assertFalse(pdf_items.reconcile([], 0.0)[0])


if __name__ == "__main__":
    unittest.main()

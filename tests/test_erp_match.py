"""Matching against the books is strict on purpose: same month, same amount."""
import unittest
from decimal import Decimal

from tools import erp_match


def doc(file="a.pdf", date="2026-03-10", supplier="LEFTOR d.o.o.", total="100.00", net="100.00", vat="0.00"):
    return {"file": file, "date": date, "supplier": supplier,
            "net": Decimal(net), "vat": Decimal(vat), "total": Decimal(total)}


def erp(date="2026-03-10", supplier="LEFTOR d.o.o.", total="100.00", net="100.00", vat="0.00"):
    return {"date": date, "supplier": supplier, "konto": "1",
            "net": Decimal(net), "vat": Decimal(vat), "total": Decimal(total)}


class Matching(unittest.TestCase):
    def test_exact_match(self):
        result = erp_match.match([doc()], [erp()])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["fields"]["supplier"]["matched"], 1)

    def test_wrong_supplier_is_matched_but_reported(self):
        result = erp_match.match([doc(supplier="Gama Trade d.o.o.")], [erp()])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["fields"]["supplier"]["matched"], 0)
        self.assertEqual(len(result["fields"]["supplier"]["misses"]), 1)

    def test_amount_mismatch_is_not_matched(self):
        result = erp_match.match([doc(total="120.00")], [erp(total="100.00")])
        self.assertEqual(result["matched"], 0)
        self.assertTrue(result["unmatched_docs"])

    def test_different_month_is_not_matched(self):
        result = erp_match.match([doc(date="2026-04-02")], [erp(date="2026-03-10")])
        self.assertEqual(result["matched"], 0)

    def test_closest_supplier_is_named(self):
        result = erp_match.match([doc(total="999.00")], [erp(total="100.00")])
        self.assertEqual(result["unmatched_docs"][0]["closest"], Decimal("100.00"))

    def test_one_erp_row_used_once(self):
        result = erp_match.match([doc(file="a.pdf"), doc(file="b.pdf")], [erp()])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(len(result["unmatched_docs"]), 1)

    def test_money_parses_both_styles(self):
        self.assertEqual(erp_match.money("1.234,56"), Decimal("1234.56"))
        self.assertEqual(erp_match.money("1,234.56"), Decimal("1234.56"))
        self.assertIsNone(erp_match.money(""))


if __name__ == "__main__":
    unittest.main()

"""The batch is not only invoices; the classification must say so without guessing."""
import unittest

import doctype
import invoice_extract


class Classification(unittest.TestCase):
    def test_delivery_note_keyword(self):
        out = doctype.classify({"raw_text": "OTPREMNICA br. 12/2026"})
        self.assertEqual(out["type"], "delivery_note")

    def test_invoice_with_totals(self):
        out = doctype.classify({"raw_text": "FAKTURA br. 5", "total": "117.00"})
        self.assertEqual(out["type"], "invoice")
        self.assertIn("totals block", out["evidence"])

    def test_invoice_word_without_totals_becomes_delivery_note(self):
        out = doctype.classify({"raw_text": "Faktura br. 5"})
        self.assertEqual(out["type"], "delivery_note")
        self.assertIn("no totals block", out["evidence"])

    def test_invoice_without_totals_but_with_items_stays_invoice(self):
        out = doctype.classify({"raw_text": "FAKTURA 9", "items": [{"line_total": "10.00"}]})
        self.assertEqual(out["type"], "invoice")

    def test_offer(self):
        self.assertEqual(doctype.classify({"raw_text": "PONUDA 2026/14"})["type"], "offer")

    def test_card_slip(self):
        self.assertEqual(doctype.classify({"raw_text": "Kartica Visa, slip"})["type"], "receipt")

    def test_unknown(self):
        out = doctype.classify({"raw_text": "samo neki tekst"})
        self.assertEqual(out["type"], "unknown")
        self.assertEqual(out["confidence"], "none")

    def test_german_delivery_note(self):
        self.assertEqual(doctype.classify({"raw_text": "Lieferschein Nr. 7"})["type"], "delivery_note")

    def test_ambiguous_reports(self):
        out = doctype.classify({"raw_text": "FAKTURA i OTPREMNICA", "total": "10.00"})
        self.assertEqual(out["confidence"], "ambiguous")

    def test_has_totals(self):
        self.assertTrue(doctype.has_totals({"vat": "0.00"}))
        self.assertFalse(doctype.has_totals({}))


class GateNaming(unittest.TestCase):
    def test_delivery_note_is_named_in_the_problems(self):
        data, problems = invoice_extract.gate({"raw_text": "OTPREMNICA br. 3/2026", "supplier": "X"})
        self.assertEqual(data["doc_type"], "delivery_note")
        self.assertTrue(any("not an invoice" in p for p in problems), problems)

    def test_invoice_keeps_its_own_problems(self):
        data, problems = invoice_extract.gate({"raw_text": "FAKTURA 1", "supplier": "X",
                                               "net_total": "100.00", "vat": "17.00", "total": "117.00"})
        self.assertEqual(data["doc_type"], "invoice")
        self.assertFalse(any("not an invoice" in p for p in problems))


if __name__ == "__main__":
    unittest.main()


class AccountingPrintouts(unittest.TestCase):
    """A ledger printout is not an invoice and not a card slip."""

    def test_analiticka_kartica_is_a_statement(self):
        out = doctype.classify({"raw_text": "Analitička kartica po partneru i kontu\nPartner: 211676"})
        self.assertEqual(out["type"], "statement")

    def test_card_slip_is_still_a_receipt(self):
        self.assertEqual(doctype.classify({"raw_text": "Kartica Visa, slip"})["type"], "receipt")


class Proforma(unittest.TestCase):
    """A proforma precedes the invoice; posting it double-counts the purchase."""

    def test_predracun_is_a_proforma(self):
        self.assertEqual(doctype.classify({"raw_text": "PREDRACUN 121/22"})["type"], "proforma")

    def test_pfaktura_is_a_proforma(self):
        self.assertEqual(doctype.classify({"raw_text": "PFaktura 214"})["type"], "proforma")

    def test_english_proforma(self):
        self.assertEqual(doctype.classify({"raw_text": "Proforma Invoice 079112"})["type"], "proforma")

    def test_gate_names_it(self):
        data, problems = invoice_extract.gate({"raw_text": "PREDRACUN 121/22", "supplier": "X",
                                               "net_total": "100.00", "vat": "17.00", "total": "117.00"})
        self.assertEqual(data["doc_type"], "proforma")
        self.assertFalse(any("not an invoice" in p for p in problems))

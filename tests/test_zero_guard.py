"""A zero-total document satisfies every equation; it must not verify.

Measured with qwen2.5vl on auto024: the model returned 0/0/0 and the gate said
verified while the paper reads 2.435,03 EUR.
"""
import unittest

import invoice_extract


def gate(**data):
    base = {"raw_text": "EXPORT INVOICE 96353", "supplier": "Comprag", "invoice_no": "96353"}
    base.update(data)
    return invoice_extract.gate(base)


class ZeroTotal(unittest.TestCase):
    def test_all_zero_is_refused(self):
        _data, problems = gate(net_total=0.0, vat=0.0, total=0.0)
        self.assertTrue(any("zero" in p for p in problems), problems)

    def test_zero_total_with_net_is_refused(self):
        _data, problems = gate(net_total=0.0, vat=0.0, total=0.0)
        self.assertTrue(problems)

    def test_real_invoice_is_untouched(self):
        _data, problems = gate(net_total=2435.03, vat=0.0, total=2435.03)
        self.assertFalse(any("zero" in p for p in problems), problems)

    def test_credit_note_with_negative_total_is_allowed(self):
        _data, problems = gate(net_total=-100.0, vat=-17.0, total=-117.0)
        self.assertFalse(any("zero" in p for p in problems), problems)

    def test_delivery_note_is_not_judged_by_this_rule(self):
        _data, problems = gate(raw_text="OTPREMNICA 3/2026", net_total=0.0, vat=0.0, total=0.0)
        self.assertFalse(any("zero" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()

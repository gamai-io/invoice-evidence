"""Direction decides which of two equally printed parties is the supplier."""
import os
import tempfile
import unittest
from pathlib import Path

import company
import pdf_columns


def rows(*lines):
    return [[{"text": token} for token in line.split()] for line in lines]


class OwnCompany(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._path = Path(self._tmp.name) / "company.json"
        self._path.write_text('{"names": ["Gama Trade d.o.o.", "GAMATRADE"]}', encoding="utf-8")
        os.environ["FLOOR_OWN_NAMES"] = "Gama Trade d.o.o.,GAMATRADE"
        company.reset_cache()

    def tearDown(self):
        os.environ.pop("FLOOR_OWN_NAMES", None)
        self._tmp.cleanup()
        company.reset_cache()

    def test_own_name_is_recognised(self):
        self.assertTrue(company.is_own("Gama Trade d.o.o.", self._path))
        self.assertTrue(company.is_own("GAMATRADE DOO", self._path))

    def test_other_party_is_not_ours(self):
        self.assertFalse(company.is_own("LEFTOR d.o.o.", self._path))


class DirectionChoice(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._path = Path(self._tmp.name) / "company.json"
        self._path.write_text('{"names": ["Gama Trade d.o.o."]}', encoding="utf-8")
        os.environ["FLOOR_OWN_NAMES"] = "Gama Trade d.o.o."
        company.reset_cache()

    def tearDown(self):
        os.environ.pop("FLOOR_OWN_NAMES", None)
        self._tmp.cleanup()
        company.reset_cache()

    def _rows(self):
        return rows("Gama Trade d.o.o. Kupac:", "LEFTOR d.o.o. Datum: 12.05.2022")

    def test_incoming_takes_the_other_party(self):
        got = pdf_columns.supplier_from_rows(self._rows(), "incoming")
        self.assertIn("LEFTOR", got)

    def test_outgoing_takes_us(self):
        got = pdf_columns.supplier_from_rows(self._rows(), "outgoing")
        self.assertIn("Gama", got)

    def test_auto_does_not_guess(self):
        self.assertEqual(pdf_columns.supplier_from_rows(self._rows(), "auto"), "")

    def test_text_path_uses_the_same_rule(self):
        text = "Gama Trade d.o.o.\nLEFTOR d.o.o."
        self.assertIn("LEFTOR", pdf_columns.supplier_from_text(text, "incoming"))
        self.assertIn("Gama", pdf_columns.supplier_from_text(text, "outgoing"))


if __name__ == "__main__":
    unittest.main()

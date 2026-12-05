"""The XML export: escaping, amounts, absent data, verdict honesty, and the tool that writes out.xml.

No PDFs and no network: the entries here are the exact dicts `tools/batch_extract.py` writes to out.jsonl, so the
tests pin the contract between the two exports (CSV and XML) without a second reader.
"""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import export_xml

import xml_export


def entry(**over) -> dict:
    """One batch row with everything present; each test overrides only the field it is about."""
    base = {
        "file": "a.pdf",
        "sha256": "d" * 64,
        "verdict": "verified",
        "source": "pdf-columns",
        "problems": [],
        "rule_problems": [],
        "no_totals": False,
        "data": {
            "supplier": "GAMA DOO",
            "invoice_no": "77",
            "date": "2026-11-12",
            "currency": "BAM",
            "net_total": 60.0,
            "vat": 10.2,
            "total": 70.2,
        },
        "items_parsed": [{"code": "C-1", "name": "Compressor", "qty": 1.0,
                          "unit_price": 60.0, "line_total": 60.0}],
        "items_reconcile": True,
    }
    nested = over.pop("data", None)
    if nested is not None:
        base["data"].update(nested)
    base.update(over)
    return base


def parse(payload: bytes) -> ET.Element:
    return ET.fromstring(payload)


def normalised(element: ET.Element) -> tuple:
    """A parser-independent view of the tree: whitespace added by indenting is not data."""
    return (element.tag, sorted(element.attrib.items()), (element.text or "").strip(),
            [normalised(child) for child in element])


class XmlExport(unittest.TestCase):
    def test_declaration_root_and_count(self) -> None:
        payload = xml_export.to_xml([entry(), entry(file="b.pdf")], {"generated": "2026-12-04T18:00:00Z"})
        self.assertTrue(payload.startswith(b'<?xml version="1.0" encoding="utf-8"?>\n'))
        root = parse(payload)
        self.assertEqual(root.tag, "invoices")
        self.assertEqual(root.get("count"), "2")
        self.assertEqual(root.get("generated"), "2026-12-04T18:00:00Z")
        self.assertEqual([child.tag for child in root], ["invoice", "invoice"])
        self.assertEqual(payload.decode("utf-8"), payload.decode("utf-8"))   # valid UTF-8 in, valid out

    def test_escapes_supplier_with_markup_and_quotes(self) -> None:
        name = 'A & B <doo> "quoted" \'x\''
        payload = xml_export.to_xml([entry(data={"supplier": name})], {"generated": "x"})
        self.assertIn(b"&amp;", payload)
        self.assertIn(b"&lt;doo&gt;", payload)
        supplier = parse(payload).find("invoice/supplier")
        self.assertIsNotNone(supplier)
        self.assertEqual(supplier.text, name)          # round-trip proves the escaping is the parser's, not ours'

    def test_amounts_have_a_dot_and_two_decimals(self) -> None:
        payload = xml_export.to_xml([entry(data={"net_total": 60, "vat": 10.2, "total": 70.25})], {"generated": "x"})
        totals = parse(payload).find("invoice/totals")
        self.assertIsNotNone(totals)
        self.assertEqual(totals.get("net"), "60.00")
        self.assertEqual(totals.get("vat"), "10.20")
        self.assertEqual(totals.get("total"), "70.25")
        self.assertEqual(totals.get("vat_rate"), "0.17")  # the gate's BiH rate, as the CSV column states it
        item = parse(payload).find("invoice/items/item")
        self.assertEqual(item.get("qty"), "1.00")
        self.assertEqual(item.get("unit_price"), "60.00")
        self.assertEqual(item.get("line_total"), "60.00")

    def test_missing_fields_are_omitted_not_zeroed(self) -> None:
        payload = xml_export.to_xml([entry(data={"supplier": None, "date": "", "currency": None,
                                                 "net_total": None, "vat": None, "total": None,
                                                 "invoice_no": "5"})], {"generated": "x"})
        invoice = parse(payload).find("invoice")
        self.assertIsNone(invoice.find("supplier"))
        self.assertIsNone(invoice.find("date"))
        self.assertIsNone(invoice.find("currency"))
        self.assertIsNone(invoice.find("totals"))      # not one 0.00 attribute
        self.assertEqual(invoice.find("invoice_no").text, "5")

    def test_no_totals_document_writes_no_totals_element(self) -> None:
        # the gate fills 0.00 when a document printed no totals block; the export must not repeat that as fact
        payload = xml_export.to_xml([entry(no_totals=True,
                                           data={"net_total": 0.0, "vat": 0.0, "total": 0.0})], {"generated": "x"})
        self.assertIsNone(parse(payload).find("invoice/totals"))

    def test_unverified_without_a_reason_still_has_problems(self) -> None:
        payload = xml_export.to_xml([entry(verdict="unverified", problems=[])], {"generated": "x"})
        invoice = parse(payload).find("invoice")
        self.assertEqual(invoice.get("verified"), "false")
        problems = invoice.findall("problems/problem")
        self.assertEqual([p.text for p in problems], ["unverified"])

    def test_unverified_keeps_the_recorded_problems(self) -> None:
        payload = xml_export.to_xml([entry(verdict="unverified",
                                           problems=["total 9.959,16 != 8.959,16", "no items"])], {"generated": "x"})
        invoice = parse(payload).find("invoice")
        self.assertEqual([p.text for p in invoice.findall("problems/problem")],
                         ["total 9.959,16 != 8.959,16", "no items"])
        self.assertEqual(invoice.get("verified"), "false")

    def test_verified_has_no_verified_attribute(self) -> None:
        for verdict in ("verified", "error"):         # only "verified" is silent; errors are not verified
            invoice = parse(xml_export.to_xml([entry(verdict=verdict)], {"generated": "x"})).find("invoice")
            self.assertEqual(invoice.get("verified"), None if verdict == "verified" else "false")

    def test_zero_items_means_no_items_element(self) -> None:
        invoice = parse(xml_export.to_xml([entry(items_parsed=[])], {"generated": "x"})).find("invoice")
        self.assertIsNone(invoice.find("items"))
        self.assertEqual(invoice.get("verdict"), "verified")

    def test_three_items(self) -> None:
        rows = [{"code": "A", "name": "Prva", "qty": 2, "unit_price": 5.5, "line_total": 11},
                {"code": "B", "name": "Druga", "qty": 1, "unit_price": 20, "line_total": 20},
                {"code": "", "name": "Treća", "qty": 3, "unit_price": 1.25, "line_total": 3.75}]
        payload = xml_export.to_xml([entry(items_parsed=rows)], {"generated": "x"})
        items = parse(payload).findall("invoice/items/item")
        self.assertEqual(len(items), 3)
        self.assertEqual([i.get("desc") for i in items], ["A Prva", "B Druga", "Treća"])
        self.assertEqual([i.get("line_total") for i in items], ["11.00", "20.00", "3.75"])

    def test_unreconciled_items_are_marked_not_dropped(self) -> None:
        payload = xml_export.to_xml([entry(items_reconcile=False)], {"generated": "x"})
        holder = parse(payload).find("invoice/items")
        self.assertIsNotNone(holder)
        self.assertEqual(holder.get("reconciled"), "false")

    def test_round_trip_parses_with_the_standard_parser(self) -> None:
        payload = xml_export.to_xml([entry(), entry(file="b.pdf", verdict="unverified")], {"generated": "x"})
        root = ET.fromstring(payload)
        self.assertEqual([i.get("verdict") for i in root.findall("invoice")], ["verified", "unverified"])
        self.assertEqual(root.find("invoice/totals").get("net"), "60.00")
        self.assertEqual(root.find("invoice/invoice_no").text, "77")

    def test_utf8_diacritics_are_written_as_utf8(self) -> None:
        payload = xml_export.to_xml([entry(data={"supplier": "Žabljak", "currency": "BAM"})], {"generated": "x"})
        self.assertIn("Žabljak".encode(), payload)          # not a numeric character reference
        self.assertNotIn(b"&#381;", payload)
        self.assertEqual(parse(payload).find("invoice/supplier").text, "Žabljak")

    def test_empty_input_is_a_valid_empty_export(self) -> None:
        payload = xml_export.to_xml([], {"generated": "2026-12-04T00:00:00Z"})
        root = parse(payload)
        self.assertEqual(root.get("count"), "0")
        self.assertEqual(len(root), 0)
        self.assertEqual(root.get("generated"), "2026-12-04T00:00:00Z")

    def test_pretty_indents_without_changing_the_tree(self) -> None:
        rows = [entry()]
        plain = parse(xml_export.to_xml(rows, {"generated": "x"}))
        pretty_bytes = xml_export.to_xml(rows, {"generated": "x"}, pretty=True)
        self.assertIn(b"\n  <invoice", pretty_bytes)
        pretty = parse(pretty_bytes)
        self.assertEqual(normalised(plain), normalised(pretty))


class ToolExportXml(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.batch = self.root / "batch"
        self.batch.mkdir()
        rows = [entry(), entry(file="b.pdf", verdict="unverified", problems=["total mismatch"])]
        self.jsonl = self.batch / "out.jsonl"
        self.jsonl.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def call(self, *argv: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = export_xml.main(list(argv))
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_reads_out_jsonl_and_writes_out_xml_beside_it(self) -> None:
        message = self.call(str(self.batch), "--generated", "2026-12-04T18:00:00Z")
        target = self.batch / "out.xml"
        self.assertTrue(target.is_file())
        root = ET.parse(target).getroot()
        self.assertEqual(root.get("count"), "2")
        self.assertEqual(root.get("generated"), "2026-12-04T18:00:00Z")
        self.assertIn("2 invoices (1 verified, 1 not)", message)

    def test_out_and_pretty_flags(self) -> None:
        target = self.root / "nested" / "invoices.xml"
        self.call(str(self.jsonl), "--out", str(target), "--pretty")
        self.assertTrue(target.is_file())
        text = target.read_text(encoding="utf-8")
        self.assertIn("\n  <invoice", text)
        self.assertEqual(ET.parse(target).getroot().get("count"), "2")

    def test_missing_source_is_a_clear_error(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            export_xml.main([str(self.root / "nope")])
        self.assertIn("not found", str(caught.exception))

    def test_batch_folder_requires_out_jsonl(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        last = empty / "broken.pdf"
        last.write_bytes(b"%PDF-1.4\nnot really a pdf\n")
        # a PDF folder goes through the batch reader, which writes an error row instead of raising
        self.call(str(empty), "--out", str(self.root / "out.xml"))
        root = ET.parse(self.root / "out.xml").getroot()
        self.assertEqual(root.get("count"), "1")
        self.assertEqual(root.find("invoice").get("verdict"), "error")


if __name__ == "__main__":
    unittest.main()


class IbanAttribute(unittest.TestCase):
    def test_iban_is_an_attribute_when_present(self):
        import xml.etree.ElementTree as ET
        entries = [{"file": "a.pdf", "sha256": "x", "verdict": "verified",
                    "data": {"supplier": "X", "iban": "BA393383004890301385", "iban_ok": True,
                             "net_total": "10", "vat": "1.7", "total": "11.7"}}]
        root = ET.fromstring(xml_export.to_xml(entries, {"generated": "t"}))
        self.assertEqual(root[0].get("iban"), "BA393383004890301385")
        self.assertEqual(root[0].get("iban_ok"), "ok")

    def test_no_iban_means_no_attribute(self):
        import xml.etree.ElementTree as ET
        entries = [{"file": "a.pdf", "sha256": "x", "verdict": "verified",
                    "data": {"supplier": "X", "net_total": "10", "vat": "1.7", "total": "11.7"}}]
        root = ET.fromstring(xml_export.to_xml(entries, {"generated": "t"}))
        self.assertIsNone(root[0].get("iban"))


class VatRateSourceAttribute(unittest.TestCase):
    def test_totals_carry_where_the_rate_came_from(self):
        import xml.etree.ElementTree as ET
        entries = [{"file": "a.pdf", "sha256": "x", "verdict": "verified",
                    "data": {"supplier": "X", "net_total": "100", "vat": "0", "total": "100",
                             "vat_rate": 0.0, "vat_rate_source": "printed"}}]
        root = ET.fromstring(xml_export.to_xml(entries, {"generated": "t"}))
        totals = root[0].find("totals")
        self.assertEqual(totals.get("vat_rate_source"), "printed")


class BookableAttribute(unittest.TestCase):
    def test_offer_is_not_bookable(self):
        import xml.etree.ElementTree as ET
        entries = [{"file": "a.pdf", "sha256": "x", "verdict": "verified",
                    "data": {"doc_type": "offer", "net_total": "10", "vat": "0", "total": "10"}}]
        root = ET.fromstring(xml_export.to_xml(entries, {"generated": "t"}))
        self.assertEqual(root[0].get("bookable"), "no")

    def test_invoice_is_bookable(self):
        import xml.etree.ElementTree as ET
        entries = [{"file": "a.pdf", "sha256": "x", "verdict": "verified",
                    "data": {"doc_type": "invoice", "net_total": "10", "vat": "0", "total": "10"}}]
        root = ET.fromstring(xml_export.to_xml(entries, {"generated": "t"}))
        self.assertEqual(root[0].get("bookable"), "yes")

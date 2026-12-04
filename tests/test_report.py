"""The monthly report: the artefact behind the site's "monthly PDF report for accounting" promise.

No PDFs and no network. The entries here are the dicts `tools/batch_extract.py` writes to out.jsonl, so these tests
pin the contract between the report and the batch export (same amounts, same honesty about missing totals).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import monthly_report

import evidence
import report


def entry(**over) -> dict:
    """One batch row with everything present; `data` overrides are merged, not replaced."""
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
            "net_total": 100.0,
            "vat": 17.0,
            "total": 117.0,
        },
    }
    data = over.pop("data", {})
    base.update(over)
    base["data"] = dict(base["data"], **data)
    return base


class ReportBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self._old_db = evidence.DB
        evidence.DB = self.tmp / "evidence.sqlite3"

    def tearDown(self):
        evidence.DB = self._old_db
        self._tmp.cleanup()


class HtmlSections(ReportBase):
    def test_all_sections_are_present(self):
        page = report.build([entry()], "2026-11", {"generated": "2026-12-04T00:00:00Z"})
        for marker in ('id="summary"', 'id="invoices"', 'id="problems"', 'id="evidence"',
                       "<h1>", "Fakture", "Dokazi", "Problemi"):
            self.assertIn(marker, page)
        self.assertIn("novembar 2026.", page)
        self.assertIn("2026-12-04T00:00:00Z", page)

    def test_supplier_is_escaped_not_executed(self):
        page = report.build([entry(data={"supplier": "<script>alert(1)</script>"})], "2026-11")
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_utf8_diacritics_survive(self):
        page = report.build([entry(data={"supplier": "Žabljak d.o.o. Šipovo, Ćevapi"})], "2026-11")
        self.assertIn("Žabljak d.o.o. Šipovo, Ćevapi", page)
        self.assertIn('charset="utf-8"', page)
        page.encode("utf-8").decode("utf-8")  # round-trips, so the bytes a bookkeeper opens are the bytes written

    def test_print_css_is_a4_and_standalone(self):
        page = report.build([entry()], "2026-11")
        self.assertIn("@media print", page)
        self.assertIn("@page", page)
        self.assertIn("size: A4", page)
        self.assertIn("page-break-inside: avoid", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)


class Amounts(ReportBase):
    def test_totals_per_currency_have_two_decimals(self):
        entries = [
            entry(data={"net_total": 100.0, "vat": 17.0, "total": 117.0, "currency": "BAM"}),
            entry(data={"net_total": 200.5, "vat": 34.085, "total": 234.585, "currency": "BAM"}),
            entry(data={"net_total": 10.0, "vat": 1.7, "total": 11.7, "currency": "EUR"}),
        ]
        page = report.build(entries, "2026-11")
        self.assertIn("300.50", page)   # BAM net
        self.assertIn("51.09", page)    # 17.00 + 34.085 -> 34.085 rounds to 34.09 at the cell, sum keeps 34.085
        self.assertIn("351.59", page)   # 117.00 + 234.585
        self.assertIn("10.00", page)    # EUR net
        self.assertIn("11.70", page)

    def test_no_totals_document_is_not_summed(self):
        entries = [
            entry(data={"net_total": 100.0, "vat": 17.0, "total": 117.0}),
            entry(no_totals=True, file="b.pdf", data={"net_total": 0.0, "vat": 0.0, "total": 0.0}),
        ]
        page = report.build(entries, "2026-11")
        self.assertIn("117.00", page)
        self.assertNotIn("0.00 BAM", page)

    def test_duplicate_is_not_counted_twice_in_totals(self):
        entries = [
            entry(file="a.pdf", sha256="a" * 64),
            entry(file="b.pdf", sha256="a" * 64, duplicate_of="a.pdf", problems=["duplicate"]),
        ]
        page = report.build(entries, "2026-11")
        self.assertIn("100.00", page)          # net counted once
        self.assertNotIn("200.00", page)
        self.assertIn("Duplikati <b>1</b>", page)

    def test_empty_month_is_a_valid_report(self):
        page = report.build([], "2026-11")
        self.assertIn("Nema faktura za mjesec", page)
        self.assertIn("Nema iznosa za zbrajanje", page)
        self.assertIn("Faktura <b>0</b>", page)
        for marker in ('id="summary"', 'id="invoices"', 'id="problems"', 'id="evidence"'):
            self.assertIn(marker, page)

    def test_other_months_are_filtered_out(self):
        page = report.build([entry(data={"date": "2021-09-15"})], "2026-11")
        self.assertIn("Nema faktura za mjesec", page)

    def test_undated_rows_can_be_excluded(self):
        page = report.build([entry(data={"date": ""})], "2026-11")
        self.assertIn("GAMA DOO", page)
        page = report.build([entry(data={"date": ""})], "2026-11", {"include_undated": False})
        self.assertIn("Nema faktura za mjesec", page)


class EvidenceAndHash(ReportBase):
    def test_sha256_shows_first_12_characters(self):
        sha = "0123456789abcdef" + "f" * 48
        page = report.build([entry(sha256=sha)], "2026-11")
        self.assertIn(">0123456789ab</code>", page)
        self.assertNotIn(">0123456789abcdef", page)

    def test_verify_link_uses_the_evidence_token(self):
        page = report.build([entry(token="Tok-ABC_123")], "2026-11")
        self.assertIn('href="/verify?id=Tok-ABC_123"', page)

    def test_row_without_token_gets_no_fake_link(self):
        page = report.build([entry()], "2026-11")
        self.assertNotIn('<a href="/verify?id=', page)
        self.assertIn("/verify", page)  # the footnote still explains where the link points

    def test_verify_chain_result_and_last_digest_are_reported(self):
        evidence.add("invoice", b"doc-1", {"n": 1}, "verified")
        evidence.add("invoice", b"doc-2", {"n": 2}, "verified")
        ok, bad = evidence.verify_chain()
        self.assertEqual((ok, bad), (True, None))
        last = sqlite3.connect(evidence.DB).execute(
            "SELECT chain FROM evidence ORDER BY id DESC LIMIT 1").fetchone()[0]
        page = report.build([entry()], "2026-11")
        self.assertIn("Lanac dokaza: ispravan", page)
        self.assertIn(last[:16], page)

    def test_broken_chain_is_reported_at_its_id(self):
        evidence.add("invoice", b"doc-1", {"n": 1}, "verified")
        evidence.add("invoice", b"doc-2", {"n": 2}, "verified")
        with sqlite3.connect(evidence.DB) as conn:
            conn.execute("UPDATE evidence SET payload='{\"n\":99}' WHERE id=2")
        page = report.build([entry()], "2026-11")
        self.assertIn("PREKINUT", page)
        self.assertIn("#2", page)

    def test_chain_state_can_be_passed_in_meta(self):
        page = report.build([entry()], "2026-11",
                            {"evidence": {"ok": True, "chain": "deadbeef" * 8, "count": 7}})
        self.assertIn("Lanac dokaza: ispravan", page)
        self.assertIn("deadbeef", page)


class Problems(ReportBase):
    def test_problems_are_grouped_by_type(self):
        entries = [
            entry(no_totals=True, file="otpremnica.pdf",
                  data={"supplier": "Metalholand", "invoice_no": "106",
                        "net_total": 0.0, "vat": 0.0, "total": 0.0},
                  problems=["no items and incomplete totals"]),
            entry(file="duplikat.pdf", problems=["duplicate"], duplicate_of="a.pdf"),
        ]
        page = report.build(entries, "2026-11")
        self.assertIn("no totals <span class=\"muted\">(1)</span>", page)
        self.assertIn("duplicate <span class=\"muted\">(1)</span>", page)
        self.assertIn("Metalholand", page)
        self.assertNotIn("Nema prijavljenih problema", page)

    def test_iban_problem_is_its_own_group(self):
        page = report.build([entry(problems=["IBAN BA39... fails mod-97 checksum"])], "2026-11")
        self.assertIn("iban <span class=\"muted\">(1)</span>", page)

    def test_no_problems_says_so(self):
        page = report.build([entry()], "2026-11")
        self.assertIn("Nema prijavljenih problema", page)


class Pdf(ReportBase):
    def test_pdf_is_skipped_without_reportlab(self):
        target = self.tmp / "r.pdf"
        with mock.patch.object(report, "PDF_AVAILABLE", False):
            self.assertIsNone(report.to_pdf([entry()], target))
            result = monthly_report.run(self._jsonl([entry()]), month="2026-11",
                                        out=self.tmp / "r.html", pdf=target)
        self.assertFalse(target.exists())
        self.assertIn("reportlab", result["pdf_skipped"])
        self.assertTrue((self.tmp / "r.html").exists())

    def test_pdf_is_generated_when_reportlab_is_present(self):
        if not report.PDF_AVAILABLE:
            self.skipTest("reportlab nije instaliran")
        target = self.tmp / "r.pdf"
        written = report.to_pdf([entry()], target)
        self.assertEqual(written, str(target))
        self.assertTrue(target.read_bytes().startswith(b"%PDF"))

    def test_pdf_accepts_the_html_string(self):
        if not report.PDF_AVAILABLE:
            self.skipTest("reportlab nije instaliran")
        page = report.build([entry()], "2026-11")
        target = self.tmp / "from-html.pdf"
        self.assertIsNotNone(report.to_pdf(page, target))
        self.assertTrue(target.read_bytes().startswith(b"%PDF"))

    def _jsonl(self, entries):
        path = self.tmp / "out.jsonl"
        path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
        return path


class Cli(ReportBase):
    def _jsonl(self, entries):
        path = self.tmp / "out.jsonl"
        path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
        return path

    def test_run_writes_the_html_from_jsonl(self):
        source = self._jsonl([entry()])
        out = self.tmp / "izvjestaj-2026-11.html"
        result = monthly_report.run(source, month="2026-11", out=out)
        self.assertEqual(result["month"], "2026-11")
        self.assertEqual(result["entries"], 1)
        text = out.read_text(encoding="utf-8")
        self.assertIn("GAMA DOO", text)
        self.assertEqual(result["html_bytes"], out.stat().st_size)
        self.assertIsNone(result["pdf"])

    def test_default_output_name_is_month_scoped(self):
        source = self._jsonl([entry()])
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            result = monthly_report.run(source, month="2026-11")
            self.assertEqual(pathlib.Path(result["html"]).name, "izvjestaj-2026-11.html")
            self.assertTrue((self.tmp / "izvjestaj-2026-11.html").exists())
        finally:
            os.chdir(cwd)

    def test_month_is_derived_when_not_given(self):
        source = self._jsonl([entry(data={"date": "2026-11-12"})])
        result = monthly_report.run(source, out=self.tmp / "x.html")
        self.assertEqual(result["month"], "2026-11")

    def test_cli_returns_1_for_a_missing_input(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = monthly_report.main([str(self.tmp / "nope.jsonl")])
        self.assertEqual(code, 1)
        self.assertIn("nema ulaza", err.getvalue())


if __name__ == "__main__":
    unittest.main()

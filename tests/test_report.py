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
import qr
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

    def test_undated_rows_are_out_of_the_month_but_counted(self):
        # a document with no date does not belong to a month somebody picked; it is named, not silently added
        page = report.build([entry(data={"date": ""})], "2026-11")
        self.assertIn("Nema faktura za mjesec", page)
        self.assertIn("Bez datuma", page)
        self.assertIn("1", page)
        included = report.build([entry(data={"date": ""})], "2026-11", {"include_undated": True})
        self.assertIn("GAMA DOO", included)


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


class QrColumn(ReportBase):
    """The inline SVG in the "Provjera" column: present with a token, honest without one."""

    def test_qr_appears_for_a_row_with_a_token(self):
        if not report.qr.available():
            self.skipTest("nijedan QR enkoder nije instaliran")
        page = report.build([entry(token="Tok-ABC_123")], "2026-11")
        self.assertIn('<th class="qr">Provjera</th>', page)
        self.assertEqual(page.count("<svg"), 1)
        self.assertIn('width="18mm"', page)
        self.assertIn('height="18mm"', page)
        self.assertIn('class="qr"', page)
        self.assertIn("QR kodovi (1)", page)
        self.assertNotIn("<script", page.lower())

    def test_column_stays_without_encoder_and_says_why(self):
        with mock.patch.object(report.qr, "available", return_value=False):
            page = report.build([entry(token="Tok-ABC_123")], "2026-11")
        self.assertIn('<th class="qr">Provjera</th>', page)
        self.assertNotIn("<svg", page)
        self.assertIn("bez QR", page)
        self.assertIn("QR nije dostupan", page)
        self.assertIn("segno ili qrcode", page)

    def test_column_is_present_even_when_no_row_has_a_token(self):
        page = report.build([entry()], "2026-11")
        self.assertIn('<th class="qr">Provjera</th>', page)
        self.assertNotIn("<svg", page)
        self.assertNotIn("QR nije dostupan", page)   # nothing to explain: there was nothing to encode

    def test_more_than_40_invoices_skips_the_codes(self):
        if not qr.available():
            self.skipTest("nijedan QR enkoder nije instaliran")
        entries = [entry(file="f%d.pdf" % i, sha256=("%064x" % i), token="tok-%d" % i,
                         data={"invoice_no": str(i)}) for i in range(41)]
        page, model = report.render(entries, "2026-11")
        self.assertEqual(model["qr"]["mode"], "skipped")
        self.assertEqual(model["qr"]["count"], 0)
        self.assertNotIn("<svg", page)
        self.assertIn("QR izostavljen zbog broja faktura (41)", page)
        self.assertIn("bez QR", page)

    def test_exactly_40_invoices_still_get_codes(self):
        if not report.qr.available():
            self.skipTest("nijedan QR enkoder nije instaliran")
        entries = [entry(file="f%d.pdf" % i, sha256=("%064x" % i), token="tok-%d" % i,
                         data={"invoice_no": str(i)}) for i in range(40)]
        page, model = report.render(entries, "2026-11")
        self.assertEqual(model["qr"]["mode"], "ok")
        self.assertEqual(page.count("<svg"), 40)

    def test_base_is_used_in_the_encoded_url(self):
        if not report.qr.available():
            self.skipTest("nijedan QR enkoder nije instaliran")
        captured = []

        def fake_svg(text, scale=3):
            captured.append(text)
            return '<svg xmlns="http://www.w3.org/2000/svg" width="9.9mm" height="9.9mm"></svg>'

        with mock.patch.object(report.qr, "svg", fake_svg):
            page = report.build([entry(token="Tok-ABC_123")], "2026-11",
                                base="https://test.example/")
        self.assertEqual(captured, ["https://test.example/verify?id=Tok-ABC_123"])
        self.assertIn('<span class="qr" title="https://test.example/verify?id=Tok-ABC_123">', page)
        self.assertNotIn("https://test.example//verify", page)

    def test_verify_url_has_no_double_slash(self):
        self.assertEqual(report.qr.verify_url("https://gamai.io/", "t"), "https://gamai.io/verify?id=t")
        self.assertEqual(report.qr.verify_url("https://gamai.io///", "t"), "https://gamai.io/verify?id=t")
        self.assertEqual(report.qr.verify_url("https://gamai.io", "t"), "https://gamai.io/verify?id=t")

    def test_token_is_escaped_in_the_qr_cell_and_link(self):
        nasty = 'x"><script>alert(1)</script>'
        page = report.build([entry(token=nasty)], "2026-11")
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn('href="/verify?id=x&quot;&gt;&lt;script&gt;', page)

    def test_svg_is_scaled_and_has_no_script(self):
        if not report.qr.available():
            self.skipTest("nijedan QR enkoder nije instaliran")
        svg = report._qr_svg("https://gamai.io/verify?id=t")
        self.assertIsNotNone(svg)
        self.assertTrue(svg.lstrip().startswith("<?xml") or svg.lstrip().startswith("<svg"))
        self.assertIn('width="18mm"', svg)
        self.assertIn('height="18mm"', svg)
        self.assertIn("viewBox=", svg)
        self.assertNotIn("<script", svg.lower())

    def test_qr_svg_failure_falls_back_to_text(self):
        with mock.patch.object(report.qr, "svg", side_effect=RuntimeError("encoder broke")):
            page = report.build([entry(token="Tok-1")], "2026-11")
        self.assertIn("bez QR", page)
        self.assertNotIn("<svg", page)


class PdfQr(ReportBase):
    """The PDF variant: a PNG per invoice, written to a temp dir that must not survive the build."""

    def test_pdf_embeds_a_qr_image_for_a_token(self):
        if not report.PDF_AVAILABLE or not report.qr.available():
            self.skipTest("reportlab ili QR enkoder nije instaliran")
        target = self.tmp / "with-qr.pdf"
        written = report.to_pdf([entry(token="Tok-ABC_123")], target)
        self.assertEqual(written, str(target))
        data = target.read_bytes()
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertIn(b"/Subtype /Image", data)  # the QR is a real image object, not a caption

    def test_pdf_without_tokens_has_no_image(self):
        if not report.PDF_AVAILABLE:
            self.skipTest("reportlab nije instaliran")
        target = self.tmp / "plain.pdf"
        self.assertIsNotNone(report.to_pdf([entry()], target))
        self.assertNotIn(b"/Subtype /Image", target.read_bytes())

    def test_qr_temp_dir_is_removed(self):
        if not report.PDF_AVAILABLE or not report.qr.available():
            self.skipTest("reportlab ili QR enkoder nije instaliran")
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def fake_mkdtemp(*args, **kwargs):
            kwargs["dir"] = str(self.tmp)
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        with mock.patch.object(report.tempfile, "mkdtemp", fake_mkdtemp):
            written = report.to_pdf([entry(token="Tok-ABC_123")], self.tmp / "clean.pdf")
        self.assertIsNotNone(written)
        self.assertTrue(created, "PDF sa QR-om je morao napraviti privremeni direktorij")
        for path in created:
            self.assertFalse(pathlib.Path(path).exists(), "tmp QR direktorij nije obrisan")

    def test_pdf_accepts_base_for_the_qr(self):
        if not report.PDF_AVAILABLE or not report.qr.available():
            self.skipTest("reportlab ili QR enkoder nije instaliran")
        target = self.tmp / "base.pdf"
        captured = []

        def fake_png(text, path, box_size=6, border=2):
            captured.append(text)
            real_png(text, path, box_size=box_size, border=border)
            return True

        real_png = report.qr.png
        with mock.patch.object(report.qr, "png", fake_png):
            self.assertIsNotNone(report.to_pdf([entry(token="Tok-1")], target,
                                               base="https://qr.example"))
        self.assertEqual(captured, ["https://qr.example/verify?id=Tok-1"])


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

    def test_run_counts_the_qr_codes_it_embedded(self):
        source = self._jsonl([entry(token="Tok-1"),
                              entry(file="b.pdf", sha256="e" * 64, token="Tok-2")])
        result = monthly_report.run(source, month="2026-11", out=self.tmp / "q.html")
        if not report.qr.available():
            self.assertEqual(result["qr"], 0)
            self.assertEqual(result["qr_mode"], "unavailable")
            return
        self.assertEqual(result["qr"], 2)
        self.assertEqual(result["qr_mode"], "ok")
        self.assertEqual((self.tmp / "q.html").read_text(encoding="utf-8").count("<svg"), 2)

    def test_cli_reports_the_qr_count_and_honours_base(self):
        source = self._jsonl([entry(token="Tok-1")])
        captured = []

        def fake_svg(text, scale=3):
            captured.append(text)
            return '<svg xmlns="http://www.w3.org/2000/svg" width="9.9mm" height="9.9mm"></svg>'

        out = self.tmp / "cli.html"
        with mock.patch.object(report.qr, "svg", fake_svg), contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = monthly_report.main([str(source), "--month", "2026-11", "--out", str(out),
                                        "--base", "http://127.0.0.1:8000"])
        self.assertEqual(code, 0)
        if report.qr.available():
            self.assertIn("QR: 1 kod", stdout.getvalue())
            self.assertEqual(captured, ["http://127.0.0.1:8000/verify?id=Tok-1"])
        self.assertTrue(out.exists())


if __name__ == "__main__":
    unittest.main()


class BatchFolderInput(unittest.TestCase):
    """Pointing the CLI at a batch output directory must read it, not re-run the extractor over nothing."""

    def test_directory_with_out_jsonl_is_read_directly(self):
        import tempfile
        from tools import monthly_report
        with tempfile.TemporaryDirectory() as tmp:
            entry = {"file": "a.pdf", "sha256": "0" * 64, "verdict": "verified",
                     "data": {"supplier": "X", "invoice_no": "1", "date": "2021-09-15",
                              "net_total": "10.00", "vat": "1.70", "total": "11.70"}}
            (pathlib.Path(tmp) / "out.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")
            rows = monthly_report.load_entries(tmp)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["file"], "a.pdf")


class OnlyBookableIsSummed(unittest.TestCase):
    """A proforma and an unverified invoice stay visible but must not inflate the month."""

    def _entry(self, name, doc_type, verdict, total, **extra):
        entry = {"file": name, "sha256": (name * 8)[:64], "verdict": verdict,
                 "data": {"doc_type": doc_type, "supplier": "X", "invoice_no": name,
                          "date": "2021-09-10", "net_total": total, "vat": "0", "total": total,
                          "currency": "BAM"}}
        entry.update(extra)
        return entry

    def test_offer_and_unverified_are_not_summed(self):
        page, model = report.render([
            self._entry("a.pdf", "invoice", "verified", "100.00"),
            self._entry("b.pdf", "offer", "verified", "500.00"),
            self._entry("c.pdf", "invoice", "unverified", "300.00"),
        ], "2021-09")
        self.assertEqual(str(model["totals"]["BAM"]["total"]), "100.00")
        self.assertEqual(len(model["rows"]), 3)
        self.assertIn("Sume uključuju", page)

    def test_duplicate_is_not_summed(self):
        _page, model = report.render([
            self._entry("a.pdf", "invoice", "verified", "100.00"),
            self._entry("b.pdf", "invoice", "verified", "100.00", duplicate_of="a.pdf"),
        ], "2021-09")
        self.assertEqual(str(model["totals"]["BAM"]["total"]), "100.00")

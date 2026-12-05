"""The VLM totals reader: it transcribes, it never computes, and it never invents a field the page did not print.

Every test here runs without a network and without Ollama: the HTTP layer is injected (`_post`), so what is under
test is the parsing, the failure modes and the honesty of the returned dict, not the model's eyesight. The one
round trip (reportlab -> pdftoppm -> PNG) is skipped with a reason when the binaries are missing.

    python3 -m pytest tests/test_vision_totals.py -q
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import vision_totals

HAVE_PIL = importlib.util.find_spec("PIL") is not None
HAVE_REPORTLAB = importlib.util.find_spec("reportlab") is not None
HAVE_RENDER = bool(shutil.which("pdftoppm"))
CAN_ROUND_TRIP = HAVE_PIL and HAVE_REPORTLAB and HAVE_RENDER


def _reply(text: str) -> dict:
    """What Ollama's /api/generate returns for a non-streaming call."""
    return {"model": "qwen2.5vl:3b", "response": text, "done": True}


class NumberFormats(unittest.TestCase):
    """The three ways the corpus prints an amount, and the ones that are not amounts at all."""

    def test_german_thousands_and_decimal_comma(self):
        self.assertEqual(vision_totals.parse_number("2.435,03"), 2435.03)
        self.assertEqual(vision_totals.parse_number("1.234.567,89"), 1234567.89)
        self.assertEqual(vision_totals.parse_number("1665,30 €"), 1665.30)

    def test_english_thousands_and_decimal_point(self):
        self.assertEqual(vision_totals.parse_number("2,435.03"), 2435.03)
        self.assertEqual(vision_totals.parse_number("1,234,567.89"), 1234567.89)
        self.assertEqual(vision_totals.parse_number("1665.30 EUR"), 1665.30)

    def test_spaced_thousands(self):
        self.assertEqual(vision_totals.parse_number("1 234,56"), 1234.56)
        self.assertEqual(vision_totals.parse_number("1\u00a0234,56"), 1234.56)       # no-break space
        self.assertEqual(vision_totals.parse_number("1\u202f234,56"), 1234.56)       # narrow no-break space

    def test_single_separator_with_three_digits_is_thousands(self):
        # no money is printed with three decimals; "1.234" on a German invoice is one thousand two hundred
        self.assertEqual(vision_totals.parse_number("1.234"), 1234.0)
        self.assertEqual(vision_totals.parse_number("1,234"), 1234.0)
        self.assertEqual(vision_totals.parse_number("0,00"), 0.0)
        self.assertEqual(vision_totals.parse_number("33,250.00"), 33250.0)

    def test_not_a_number_is_none(self):
        for value in (None, "", " ", "n/a", "-", "EUR", "0 prema 17%", "--"):
            self.assertIsNone(vision_totals.parse_number(value), value)

    def test_negative_amount(self):
        self.assertEqual(vision_totals.parse_number("-122,85"), -122.85)
        self.assertEqual(vision_totals.parse_number("(122,85)"), -122.85)

    def test_rate_and_currency(self):
        self.assertEqual(vision_totals.parse_rate("17 %"), 17.0)
        self.assertEqual(vision_totals.parse_rate("MwSt. 0%"), 0.0)
        self.assertIsNone(vision_totals.parse_rate(""))
        self.assertEqual(vision_totals.parse_currency("KM"), "BAM")
        self.assertEqual(vision_totals.parse_currency("€"), "EUR")
        self.assertEqual(vision_totals.parse_currency("eur"), "EUR")
        self.assertIsNone(vision_totals.parse_currency(""))


class JsonShapes(unittest.TestCase):
    """A model that answers with fences or prose must not be mined for numbers."""

    def test_fenced_json(self):
        parsed = vision_totals._json_object('```json\n{"net": "1.000,00", "total": "1.170,00"}\n```')
        self.assertEqual(parsed["total"], "1.170,00")

    def test_json_after_chatter(self):
        parsed = vision_totals._json_object('Here is the block:\n{"total": "331,50"}\nDone.')
        self.assertEqual(parsed["total"], "331,50")

    def test_invalid_json_is_none(self):
        self.assertIsNone(vision_totals._json_object("the total is 2.435,03 euro"))
        self.assertIsNone(vision_totals._json_object(""))
        self.assertIsNone(vision_totals._json_object("[1, 2, 3]"))


class Arithmetic(unittest.TestCase):
    """The local check catches a model that invented one number; the gate still decides verification."""

    def test_consistent_triple(self):
        self.assertTrue(vision_totals.arithmetic_ok({"net": 33250.0, "vat": 5652.5, "total": 38902.5,
                                                     "rate": 17.0}))

    def test_broken_triple(self):
        self.assertFalse(vision_totals.arithmetic_ok({"net": 100.0, "vat": 17.0, "total": 118.0, "rate": 17.0}))

    def test_rate_that_does_not_match_the_vat(self):
        self.assertFalse(vision_totals.arithmetic_ok({"net": 2544.75, "vat": 1357.19, "total": 3901.94,
                                                      "rate": 17.0}))

    def test_zero_rate_export(self):
        self.assertTrue(vision_totals.arithmetic_ok({"net": 2435.03, "vat": 0.0, "total": 2435.03, "rate": 0.0}))

    def test_cannot_be_decided_without_two_of_three(self):
        self.assertIsNone(vision_totals.arithmetic_ok({"net": None, "vat": None, "total": 2435.03, "rate": None}))


class ReadFailures(unittest.TestCase):
    """Nothing here raises: a batch must survive a dead reader and say why."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="vlm_test_"))
        self.png = self.tmp / "page.png"
        self.png.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.pdf = self.tmp / "scan.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\n")
        patcher = mock.patch.object(vision_totals, "prepare_image", side_effect=lambda image, **kw: image)
        patcher.start()
        self.addCleanup(patcher.stop)
        render = mock.patch.object(vision_totals, "render_last_page", return_value=self.png)
        render.start()
        self.addCleanup(render.stop)

    def test_missing_file(self):
        result = vision_totals.read(self.tmp / "nope.pdf", _post=lambda *a: self.fail("no HTTP for a missing file"))
        self.assertFalse(result["ok"])
        self.assertIn("missing file", result["reason"])
        self.assertIsNone(result["total"])

    def test_ollama_unreachable(self):
        def boom(url, payload, timeout):
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

        result = vision_totals.read(self.pdf, _post=boom)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "ollama unreachable")
        self.assertIsNone(result["net"])

    def test_timeout(self):
        def slow(url, payload, timeout):
            raise TimeoutError("timed out")

        result = vision_totals.read(self.pdf, timeout=1.0, _post=slow)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "timeout")

    def test_timeout_wrapped_in_urlerror(self):
        def slow(url, payload, timeout):
            raise urllib.error.URLError(TimeoutError("timed out"))

        result = vision_totals.read(self.pdf, _post=slow)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "timeout")

    def test_invalid_json(self):
        result = vision_totals.read(self.pdf, _post=lambda *a: _reply("Net 1.234,56, VAT 17%, total 1.444,44"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "invalid json")
        self.assertIsNone(result["total"])

    def test_http_error_is_reported_not_raised(self):
        def refuse(url, payload, timeout):
            raise urllib.error.HTTPError(url, 500, "aborted", {}, None)

        result = vision_totals.read(self.pdf, _post=refuse)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "ollama http 500")

    def test_empty_response(self):
        result = vision_totals.read(self.pdf, _post=lambda *a: _reply(""))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "empty response")

    def test_no_page_rendered(self):
        with mock.patch.object(vision_totals, "render_last_page", return_value=None):
            result = vision_totals.read(self.pdf, _post=lambda *a: self.fail("must not ask without an image"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no page rendered")

    def test_fields_that_are_null_stay_null(self):
        # a 0% export invoice prints a net, a total and no VAT line at all
        body = json.dumps({"net": "2.435,03", "vat": None, "total": "2.435,03", "rate": "0%",
                           "currency": "EUR"})
        result = vision_totals.read(self.pdf, _post=lambda *a: _reply(body))
        self.assertTrue(result["ok"])
        self.assertEqual(result["net"], 2435.03)
        self.assertIsNone(result["vat"])
        self.assertEqual(result["total"], 2435.03)
        self.assertEqual(result["rate"], 0.0)
        self.assertEqual(result["currency"], "EUR")
        self.assertEqual(result["source"], "vlm")
        self.assertTrue(result["arithmetic_ok"])

    def test_it_does_not_invent(self):
        # "n/a" in a field and a total the page did not print must not become 0.00 or a computed number
        body = json.dumps({"net": "n/a", "vat": None, "total": "122,85", "rate": None, "currency": None})
        result = vision_totals.read(self.pdf, _post=lambda *a: _reply(body))
        self.assertTrue(result["ok"])
        self.assertIsNone(result["net"])
        self.assertIsNone(result["vat"])
        self.assertEqual(result["total"], 122.85)
        self.assertIsNone(result["arithmetic_ok"])     # cannot be decided, so it is not claimed

    def test_all_null_page_claims_nothing(self):
        body = json.dumps({key: None for key in ("net", "vat", "total", "rate", "currency")})
        result = vision_totals.read(self.pdf, _post=lambda *a: _reply(body))
        self.assertTrue(result["ok"])
        for key in ("net", "vat", "total", "rate", "currency"):
            self.assertIsNone(result[key], key)
        self.assertIsNone(result["arithmetic_ok"])

    def test_prompt_forbids_arithmetic_and_asks_for_json(self):
        seen = {}

        def capture(url, payload, timeout):
            seen.update(payload)
            return _reply(json.dumps({key: None for key in ("net", "vat", "total", "rate", "currency")}))

        vision_totals.read(self.pdf, model="qwen2.5vl:3b", _post=capture)
        self.assertEqual(seen["format"], "json")
        self.assertEqual(seen["model"], "qwen2.5vl:3b")
        self.assertEqual(seen["options"]["temperature"], 0)
        self.assertTrue(seen["images"] and isinstance(seen["images"][0], str))
        prompt = seen["prompt"].lower()
        for phrase in ("do not calculate", "null", "net", "vat", "total", "currency"):
            self.assertIn(phrase, prompt)


class Render(unittest.TestCase):
    """A blank page must not become an empty read that the model can fill with numbers."""

    @unittest.skipUnless(CAN_ROUND_TRIP, "needs reportlab, pillow and pdftoppm")
    def test_blank_page_renders_and_reads_null(self):
        from reportlab.pdfgen import canvas

        tmp = pathlib.Path(tempfile.mkdtemp(prefix="vlm_blank_"))
        pdf = tmp / "blank.pdf"
        page = canvas.Canvas(str(pdf), pagesize=(595, 842))
        page.showPage()
        page.save()
        with mock.patch.object(vision_totals, "render_last_page",
                               wraps=vision_totals.render_last_page) as render:
            result = vision_totals.read(pdf, _post=lambda *a: _reply(
                json.dumps({key: None for key in vision_totals._FIELDS})))
        self.assertTrue(result["ok"], result.get("reason"))
        self.assertTrue(render.called)
        self.assertIsNone(result["total"])
        self.assertIsNone(result["arithmetic_ok"])

    @unittest.skipUnless(HAVE_PIL, "needs pillow")
    def test_prepare_image_crops_the_bottom(self):
        from PIL import Image

        tmp = pathlib.Path(tempfile.mkdtemp(prefix="vlm_img_"))
        source = tmp / "page.png"
        Image.new("RGB", (1600, 2000), "white").save(source)
        prepared = vision_totals.prepare_image(source, crop=0.5, max_width=800, workdir=tmp)
        with Image.open(prepared) as image:
            self.assertEqual(image.width, 800)
            self.assertEqual(image.height, 500)      # half the page, then halved again in width


class GateFields(unittest.TestCase):
    """The wiring that keeps a model's rate from being mistaken for a printed one."""

    def test_rate_is_marked_as_a_model_reading(self):
        fields = vision_totals.gate_fields({"net": 1000.0, "vat": 0.0, "total": 1000.0, "rate": 0.0,
                                            "currency": "EUR"})
        self.assertEqual(fields["vat_rate_source"], "vlm")
        self.assertEqual(fields["total"], 1000.0)
        self.assertEqual(fields["currency"], "EUR")

    def test_missing_values_are_not_written(self):
        fields = vision_totals.gate_fields({"net": None, "vat": None, "total": 331.5, "rate": None,
                                            "currency": None})
        self.assertEqual(fields, {"total": 331.5})


if __name__ == "__main__":
    unittest.main()

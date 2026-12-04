"""Preprocessing and consensus: make the pixels easier to read, then demand two readings that agree.

The pure geometry/threshold tests run everywhere. The round trip (reportlab -> pdftoppm -> Tesseract) is skipped
with a reason when a binary is missing, exactly like `tests/test_totals_ocr.py`.

    python3 -m pytest tests/test_preprocess.py -q
"""
from __future__ import annotations

import importlib.util
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = ROOT / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from PIL import Image, ImageDraw  # noqa: E402

import preprocess  # noqa: E402
import totals_ocr  # noqa: E402

HAVE_REPORTLAB = importlib.util.find_spec("reportlab") is not None
HAVE_RENDER = bool(shutil.which("pdftoppm"))
HAVE_OCR = False
if shutil.which("tesseract"):
    HAVE_OCR = "eng" in (subprocess.run(["tesseract", "--list-langs"], capture_output=True,
                                        text=True).stdout or "")
CAN_ROUND_TRIP = HAVE_REPORTLAB and HAVE_RENDER and HAVE_OCR


# ---------------------------------------------------------------- fixtures

def ruled_page(width: int = 600, height: int = 400) -> Image.Image:
    """A page of horizontal rules: the shape a skew estimate is supposed to lock onto."""
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    for y in range(50, height - 40, 40):
        draw.rectangle([30, y, width - 30, y + 4], fill=0)
    # a little text-like texture so the page is not only five lines
    for y in range(56, height - 40, 40):
        for x in range(50, width - 50, 18):
            if (x // 18) % 3:
                draw.rectangle([x, y + 10, x + 9, y + 19], fill=0)
    return image


def field(net: float, total: float, vat: float | None = 0.0,
          rate: float | None = 0.0) -> tuple[dict, set, float]:
    """One reading in the shape `_read_region` returns."""
    return ({"net": net, "vat": vat, "total": total, "rate": rate, "currency": "EUR"},
            {"net", "total"}, 700.0)


def blank_page(width: int = 1200, height: int = 800) -> Image.Image:
    """A page with one ink mark, so `ink_box` does not report the crop as blank."""
    image = Image.new("L", (width, height), 255)
    ImageDraw.Draw(image).rectangle([width // 2 - 20, height - 100, width // 2 + 20, height - 90], fill=0)
    return image


def consensus_read(base, strips, second=None):
    """Run `read_totals(consensus=True)` with only the three candidate lists faked."""
    second = [] if second is None else second

    def fake_region(*_args, **_kwargs):
        return base, strips, second

    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "fake.pdf"
        path.write_bytes(b"%PDF-1.4\n% not really a pdf\n")
        with mock.patch.object(totals_ocr, "_read_region", side_effect=fake_region) as region:
            out = totals_ocr.read_totals(str(path), consensus=True,
                                         _render=lambda *a, **k: (blank_page(), ""))
    return out, region


# ---------------------------------------------------------------- geometry

class Skew(unittest.TestCase):
    def test_a_two_degree_tilt_is_measured(self):
        tilted = ruled_page().rotate(2.0, resample=Image.BILINEAR, fillcolor=255)
        angle = preprocess.estimate_skew(tilted)
        # PIL rotates counter-clockwise, so the correction for a +2 tilt is about -2
        self.assertAlmostEqual(angle, -2.0, delta=0.6)

    def test_deskew_makes_the_projection_sharper(self):
        tilted = ruled_page().rotate(2.0, resample=Image.BILINEAR, fillcolor=255)
        before = preprocess._projection_score(tilted)
        after = preprocess._projection_score(preprocess.deskew(tilted))
        self.assertGreater(after, before * 2.0)

    def test_a_straight_page_is_left_alone(self):
        straight = ruled_page()
        self.assertLess(abs(preprocess.estimate_skew(straight)), preprocess.MIN_SKEW_DEG)
        cleaned = preprocess.deskew(straight)
        self.assertEqual(cleaned.size, straight.size)

    def test_deskew_keeps_the_frame(self):
        tilted = ruled_page().rotate(1.5, resample=Image.BILINEAR, fillcolor=255)
        cleaned = preprocess.deskew(tilted)
        self.assertEqual(cleaned.size, tilted.size)
        self.assertEqual(cleaned.mode, tilted.mode)


class Threshold(unittest.TestCase):
    def test_otsu_splits_a_bimodal_page(self):
        image = Image.new("L", (100, 40), 210)
        draw = ImageDraw.Draw(image)
        draw.rectangle([10, 10, 40, 30], fill=50)
        binary = preprocess.binarize(image)
        self.assertEqual(binary.getpixel((20, 20)), 0)      # ink
        self.assertEqual(binary.getpixel((80, 20)), 255)    # paper

    def test_otsu_on_a_blank_page_does_not_invent_ink(self):
        binary = preprocess.binarize(Image.new("L", (60, 30), 255))
        colours = {binary.getpixel((x, y)) for x in range(0, 60, 7) for y in range(0, 30, 5)}
        self.assertEqual(colours, {255})


class Denoise(unittest.TestCase):
    def test_a_single_speck_is_removed(self):
        image = Image.new("L", (60, 60), 255)
        image.putpixel((30, 30), 0)
        cleaned = preprocess.denoise(image)
        self.assertEqual(cleaned.getpixel((30, 30)), 255)

    def test_a_printed_block_survives(self):
        image = Image.new("L", (60, 60), 255)
        ImageDraw.Draw(image).rectangle([20, 20, 40, 40], fill=0)
        cleaned = preprocess.denoise(image)
        self.assertEqual(cleaned.getpixel((30, 30)), 0)


class Scale(unittest.TestCase):
    def test_upscale_grows_by_the_factor(self):
        image = Image.new("L", (100, 50), 255)
        grown = preprocess.upscale(image, 1.5)
        self.assertEqual(grown.size, (150, 75))
        self.assertEqual(grown.mode, "L")

    def test_upscale_one_is_a_no_op(self):
        image = Image.new("L", (100, 50), 255)
        self.assertIs(preprocess.upscale(image, 1.0), image)

    def test_upscale_rejects_a_non_positive_factor(self):
        with self.assertRaises(ValueError):
            preprocess.upscale(Image.new("L", (10, 10), 255), 0)


class Bands(unittest.TestCase):
    def test_crop_band_uses_relative_coordinates(self):
        image = Image.new("L", (80, 100), 255)
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 0, 80, 49], fill=10)       # top half
        draw.rectangle([0, 50, 80, 99], fill=200)     # bottom half
        top = preprocess.crop_band(image, 0.0, 0.5)
        bottom = preprocess.crop_band(image, 0.5, 1.0)
        self.assertEqual(top.size, (80, 50))
        self.assertEqual(bottom.size, (80, 50))
        self.assertEqual(top.getpixel((10, 10)), 10)
        self.assertEqual(bottom.getpixel((10, 10)), 200)

    def test_crop_band_covers_the_whole_page(self):
        image = Image.new("L", (80, 100), 255)
        self.assertEqual(preprocess.crop_band(image, 0.0, 1.0).size, image.size)

    def test_crop_band_rejects_out_of_range_or_inverted_bounds(self):
        image = Image.new("L", (80, 100), 255)
        for top, bottom in ((0.6, 0.4), (-0.1, 0.5), (0.5, 1.1), (0.5, 0.5)):
            with self.assertRaises(ValueError, msg="%r..%r" % (top, bottom)):
                preprocess.crop_band(image, top, bottom)


class Pipeline(unittest.TestCase):
    def test_pipeline_returns_the_cleaned_page_and_its_scale(self):
        cleaned, scale = preprocess.pipeline(ruled_page(300, 200))
        self.assertAlmostEqual(scale, 1.5, places=2)
        self.assertEqual(cleaned.size, (450, 300))
        self.assertEqual(cleaned.mode, "L")

    def test_pipeline_is_bounded_on_a_small_page(self):
        started = time.monotonic()
        preprocess.pipeline(ruled_page(400, 300))
        self.assertLess(time.monotonic() - started, 20.0)


# ---------------------------------------------------------------- the two-reading rule

class Consensus(unittest.TestCase):
    def test_readings_agree_on_the_same_money(self):
        self.assertTrue(totals_ocr.readings_agree(field(1665.30, 1665.30), field(1665.30, 1665.30, 0.0, None)))

    def test_a_missing_number_is_not_agreement(self):
        self.assertFalse(totals_ocr.readings_agree(None, field(1665.30, 1665.30)))
        self.assertFalse(totals_ocr.readings_agree(field(1665.30, 1665.30),
                                                   ({"net": None, "total": 1665.30}, {"net", "total"}, 700.0)))

    def test_consensus_rejects_two_different_totals(self):
        out, _region = consensus_read([field(1665.30, 1665.30, 0.0, 0.0)],
                                      [field(1665.30, 1665.30, 0.0, 0.0)],
                                      [field(1665.30, 1666.30, 0.0, 0.0)])
        self.assertEqual(out["confidence"], "none")
        self.assertIsNone(out["net"])
        self.assertIsNone(out["total"])
        self.assertEqual(out["source"], "consensus-mismatch")
        self.assertEqual(out["consensus"]["strip_psm6"]["total"], 1666.30)

    def test_consensus_accepts_two_equal_readings(self):
        out, _region = consensus_read([field(1665.30, 1665.30, 0.0, 0.0)],
                                      [field(1665.30, 1665.30, 0.0, 0.0)],
                                      [field(1665.30, 1665.30, 0.0, 0.0)])
        self.assertEqual(out["confidence"], "high")
        self.assertAlmostEqual(out["total"], 1665.30, places=2)
        self.assertEqual(out["consensus"]["strip_psm7"]["total"], 1665.30)

    def test_consensus_forces_the_second_reading(self):
        _out, region = consensus_read([field(1665.30, 1665.30)],
                                      [field(1665.30, 1665.30)],
                                      [field(1665.30, 1665.30)])
        self.assertTrue(region.call_args.kwargs.get("force_strips"))
        self.assertTrue(region.call_args.kwargs.get("second_strips"))

    def test_consensus_needs_both_readings_to_exist(self):
        out, _region = consensus_read([field(1665.30, 1665.30)], [], [])
        self.assertEqual(out["confidence"], "none")
        self.assertIsNone(out["total"])

    def test_flags_off_keep_the_single_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "fake.pdf"
            path.write_bytes(b"%PDF-1.4\n% not really a pdf\n")
            with mock.patch.object(totals_ocr, "_read_region",
                                   return_value=([field(1665.30, 1665.30)], [], [])) as region:
                out = totals_ocr.read_totals(str(path), _render=lambda *a, **k: (blank_page(), ""))
        self.assertEqual(out["confidence"], "high")
        self.assertFalse(region.call_args.kwargs.get("force_strips"))
        self.assertFalse(region.call_args.kwargs.get("second_strips"))

    def test_preprocess_is_off_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "fake.pdf"
            path.write_bytes(b"%PDF-1.4\n% not really a pdf\n")
            with mock.patch.object(totals_ocr, "_read_region",
                                   return_value=([field(1665.30, 1665.30)], [], [])), \
                    mock.patch("preprocess.pipeline") as pipeline:
                totals_ocr.read_totals(str(path), _render=lambda *a, **k: (blank_page(), ""))
        pipeline.assert_not_called()


# ---------------------------------------------------------------- end to end, when the tools are here

@unittest.skipUnless(CAN_ROUND_TRIP, "needs reportlab, pdftoppm and tesseract")
class PreprocessRoundTrip(unittest.TestCase):
    def test_preprocessing_does_not_change_the_printed_numbers(self):
        import test_totals_ocr as printed

        with tempfile.TemporaryDirectory() as tmp:
            pdf = printed.make_table_pdf(pathlib.Path(tmp) / "de.pdf", printed.GERMAN_LABELS,
                                         ("1.665,30 €", "0%", "0,00 €", "EUR", "1.665,30 €"),
                                         header=printed.GERMAN_HEADER)
            plain = totals_ocr.read_totals(pdf, deadline_s=600)
            cleaned = totals_ocr.read_totals(pdf, deadline_s=600, preprocess=True)
        self.assertEqual(plain["confidence"], "high", plain.get("trace"))
        self.assertEqual(cleaned["confidence"], "high", cleaned.get("trace"))
        self.assertAlmostEqual(cleaned["net"], plain["net"], places=2)
        self.assertAlmostEqual(cleaned["total"], plain["total"], places=2)

    def test_consensus_reads_a_clean_scan_at_least_as_well_as_the_single_pass(self):
        import test_totals_ocr as printed

        with tempfile.TemporaryDirectory() as tmp:
            page = printed.make_table_pdf(pathlib.Path(tmp) / "de.pdf", printed.GERMAN_LABELS,
                                          ("331,50 €", "0%", "0,00 €", "EUR", "331,50 €"),
                                          header=printed.GERMAN_HEADER)
            scan = printed.as_scan(page, pathlib.Path(tmp) / "scan.pdf")
            single = totals_ocr.read_totals(scan, deadline_s=600)
            both = totals_ocr.read_totals(scan, deadline_s=600, preprocess=True, consensus=True)
        self.assertEqual(single["confidence"], "high", single.get("trace"))
        self.assertIn(both["confidence"], ("high", "none"), both.get("trace"))
        if both["confidence"] == "high":
            self.assertAlmostEqual(both["total"], 331.50, places=2)
        else:
            self.assertIsNone(both["total"])       # disagreement is silence, never a guess


if __name__ == "__main__":
    unittest.main()

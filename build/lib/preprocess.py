"""Clean up a scanned page before OCR: straighten it, take the speckle out, enlarge it, split ink from paper.

Tesseract reads a bordered totals table only when the row arrives clean and alone. The page-wide pass on the
owner's German export invoices turns `1.665,30 € | 0% | 0,00 € | EUR | 1.665,30 €` into
`| 1665350€ | 06% {| 000e€——{_OEUR_{_— 1,66530€ —`. Four cheap steps recover most of that gap without a new
package and without a vision model:

- `deskew` — a scan fed a fraction of a degree off makes every horizontal rule cross several pixel rows, so the
  projection profile of the ink is flat. Rotating the page by the angle that makes the profile sharpest puts the
  rules back on one row per line.
- `denoise` — a 3x3 median removes the scanner's salt-and-pepper without eating a 1-pixel comma.
- `upscale` — LANCZOS at 1.5x gives Tesseract's x-height model more pixels per glyph; the modules are interpolated,
  no shape is invented.
- `binarize` — Otsu's threshold splits ink from paper by the page's own histogram, so a grey table line no longer
  joins a digit.

Nothing here reads a number. The OCR still does that, and `totals_ocr` still refuses a token whose shape is not a
printed amount; preprocessing only makes the pixels easier to read, it never reconstructs a value.

PIL and numpy are already requirements; no new package is used.

    python3 preprocess.py scan.png out.png      # before/after for one page
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

# A tilt below this is smaller than one pixel over a text line at 400 dpi: correcting it costs a resample and buys
# nothing, so the page is left exactly as the scanner produced it.
MIN_SKEW_DEG = 0.3
# Scanner skew on a flatbed is a few degrees at most. A wider search would start locking onto the table's vertical
# rules instead of its text lines.
MAX_SKEW_DEG = 6.0
# Coarse search then a fine pass around the winner: 0.4 deg finds the basin, 0.08 deg settles it.
COARSE_STEP_DEG = 0.4
FINE_STEP_DEG = 0.08
# The skew estimate runs on a downscaled copy: the angle is a property of the whole page, not of a glyph, and a
# 1000 px page estimates it in a fraction of the time a 400 dpi A4 would.
SKEW_WIDTH = 1000
# Fraction of the page dropped from each side before scoring: rotation leaves the corners blank and those blank
# bands would otherwise dominate the projection profile.
SKEW_BORDER = 0.02


def _gray(image: Image.Image) -> Image.Image:
    """One channel, whatever the caller handed in."""
    return image if image.mode == "L" else image.convert("L")


def _lanczos():
    """Pillow moved the resampling constants; this works on both the old and the new module layout."""
    return getattr(getattr(Image, "Resampling", Image), "LANCZOS")


def upscale(image: Image.Image, factor: float = 1.5) -> Image.Image:
    """Enlarge by `factor` with LANCZOS. A factor of 1 (or less) returns the page untouched."""
    if factor is None or factor <= 0:
        raise ValueError("factor must be positive")
    if abs(factor - 1.0) < 1e-9:
        return image
    size = (max(1, int(round(image.width * factor))), max(1, int(round(image.height * factor))))
    return image.resize(size, _lanczos())


def denoise(image: Image.Image) -> Image.Image:
    """3x3 median: a lone dark pixel is noise, a printed comma is a run of pixels and survives."""
    return _gray(image).filter(ImageFilter.MedianFilter(3))


def binarize(image: Image.Image) -> Image.Image:
    """Otsu: the threshold the page's own histogram argues for. Ink becomes 0, paper 255."""
    gray = _gray(image)
    histogram = np.bincount(np.asarray(gray, dtype=np.uint8).ravel(), minlength=256).astype(np.float64)
    total = histogram.sum()
    if total <= 0:
        return gray
    levels = np.arange(256, dtype=np.float64)
    weight_back = np.cumsum(histogram)
    sum_back = np.cumsum(histogram * levels)
    sum_all = sum_back[-1]
    weight_front = total - weight_back
    denominator = weight_back * weight_front
    between = np.zeros(256, dtype=np.float64)
    valid = denominator > 0
    between[valid] = (sum_all * weight_back[valid] - sum_back[valid] * total) ** 2 / denominator[valid]
    threshold = int(np.argmax(between))
    return gray.point(lambda pixel: 255 if pixel > threshold else 0)


def crop_band(image: Image.Image, top: float, bottom: float) -> Image.Image:
    """A horizontal band addressed in relative coordinates (0.0 = page top, 1.0 = page bottom)."""
    if not (0.0 <= top < bottom <= 1.0):
        raise ValueError("need 0 <= top < bottom <= 1, got %r..%r" % (top, bottom))
    height = image.height
    y0 = min(height, max(0, int(round(height * top))))
    y1 = min(height, max(0, int(round(height * bottom))))
    return image.crop((0, y0, image.width, y1))


# ---------------------------------------------------------------- skew, by the projection profile

def _projection_score(image: Image.Image) -> float:
    """How strongly the ink rows alternate: a page whose rules sit on one row per line scores high.

    The row sums of a straight page are a comb — full rows at a rule, near-zero between. A tilted page smears
    every rule over several rows and the comb flattens. Summing the squared row-to-row differences measures that
    comb directly, normalised by the total ink so a darker page does not win merely by being darker.
    """
    ink = 255.0 - np.asarray(_gray(image), dtype=np.float32)
    rows = ink.sum(axis=1)
    if rows.size < 4:
        return 0.0
    margin = max(1, int(rows.size * SKEW_BORDER))
    rows = rows[margin:-margin] if rows.size > 2 * margin + 2 else rows
    ink_total = float(rows.sum())
    if ink_total <= 0:
        return 0.0
    steps = np.diff(rows)
    return float(np.dot(steps, steps) / ink_total)


def estimate_skew(image: Image.Image, max_angle: float = MAX_SKEW_DEG,
                  step: float = COARSE_STEP_DEG) -> float:
    """The rotation, in degrees, that straightens the page. `0.0` for a page already square.

    PIL's `rotate` is positive counter-clockwise; the returned value is meant to be passed straight back to it.
    A 2 deg counter-clockwise tilt therefore estimates about `-2.0`. The page is downscaled first — the angle is
    global, and a small copy makes the 30-ish trial rotations cheap.
    """
    gray = _gray(image)
    if gray.width > SKEW_WIDTH:
        gray = upscale(gray, SKEW_WIDTH / float(gray.width))
    if gray.width < 8 or gray.height < 8:
        return 0.0

    def score(angle: float) -> float:
        rotated = gray.rotate(angle, resample=Image.BILINEAR, expand=False, fillcolor=255)
        return _projection_score(rotated)

    coarse = np.arange(-max_angle, max_angle + step / 2.0, step)
    best_angle = max(coarse, key=score)
    best_score = score(best_angle)
    fine = np.arange(max(-max_angle, best_angle - step), min(max_angle, best_angle + step) + FINE_STEP_DEG / 2.0,
                     FINE_STEP_DEG)
    for angle in fine:
        candidate = score(float(angle))
        if candidate > best_score:
            best_angle, best_score = float(angle), candidate
    return float(best_angle)


def deskew(image: Image.Image, max_angle: float = MAX_SKEW_DEG) -> Image.Image:
    """Straighten the page when it is off by more than `MIN_SKEW_DEG`; return it as-is otherwise."""
    angle = estimate_skew(image, max_angle=max_angle)
    if abs(angle) < MIN_SKEW_DEG:
        return image
    return image.rotate(angle, resample=Image.BILINEAR, expand=False, fillcolor=255)


# ---------------------------------------------------------------- the scan pipeline

def pipeline(image: Image.Image, factor: float = 1.5, do_deskew: bool = True, do_denoise: bool = True,
             do_binarize: bool = True) -> tuple[Image.Image, float]:
    """deskew -> denoise -> upscale -> Otsu, in the order a scanner artifact needs them removed.

    Returns `(clean_image, scale)` where `scale` is how much larger the result is than the input, so a caller
    holding coordinates from the raw page can map them onto the cleaned copy. The deskew rotation keeps the
    frame (`expand=False`), so no offset has to be tracked beyond that scale.
    """
    out = _gray(image)
    out = deskew(out) if do_deskew else out
    out = denoise(out) if do_denoise else out
    out = upscale(out, factor)
    out = binarize(out) if do_binarize else out
    scale = out.width / float(image.width) if image.width else 1.0
    return out, scale


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2:
        print(__doc__)
        return 2
    source, target = Path(args[0]), Path(args[1])
    with Image.open(source) as raw:
        cleaned, scale = pipeline(raw.convert("L"))
    cleaned.save(target)
    print("%s -> %s  (scale %.2f)" % (source, target, scale))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

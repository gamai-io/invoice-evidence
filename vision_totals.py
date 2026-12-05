"""Read the totals block of a scanned invoice with a local vision model (Ollama), not with Tesseract.

Why this exists: `totals_ocr` reads a totals table by rebuilding rows from word boxes, which works when the scan
gives Tesseract clean words and fails when the block is a photo of a table. A vision model reads the picture, not
the boxes, so on the scans where the OCR path returns nothing it can still say what is printed.

The rule this module lives by: the model is allowed to *transcribe*, never to compute. The prompt asks for the
five numbers exactly as printed, `null` when a field is not printed, and forbids arithmetic. Whatever comes back
is only *readings*: the arithmetic gate (`invoice_extract.gate`) still has to check that net + VAT = total and
that the VAT matches the printed rate. A VLM that invents a plausible-looking triple is caught there, not here,
which is why `read()` also reports `arithmetic_ok` computed locally from the numbers it printed.

Ollama is local and free, so this is the cheapest path that needs no API key and no network. If Ollama is not
running, `read()` returns `{"ok": False, "reason": "ollama unreachable"}` instead of raising: an intake batch must
not die because an optional reader is down.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_MODEL = "qwen2.5vl:3b"
DEFAULT_URL = "http://127.0.0.1:11434/api/generate"
DEFAULT_DPI = 200
DEFAULT_TIMEOUT_S = 120.0
# CROPPED_INPUT_V1: the render is always a full 200 dpi page (that is the picture of record), but a small model on
# a CPU box cannot prefill a 1654x2339 page inside a human's patience: the vision encoder alone measured ~60 s for
# a 1000 px-wide crop on this host. Sending only the part of the page the totals live in keeps the digits at
# readable size and cuts the cost several times over. `crop` is the fraction of the page height kept, from the
# bottom: 0.6 = the bottom 60%. 1.0 sends the whole page.
DEFAULT_CROP = 1.0
DEFAULT_MAX_WIDTH = 1600
TOL = 0.02

# TRANSCRIBE_ONLY_V1: the prompt says three times that the job is copying, because a 3B model asked for a totals
# block will happily multiply the net by 17% and print the result as "total" - a number that looks right and is
# not on the paper. PROMPT_NO_EXAMPLES_V1 (2026-12-05): the first draft showed the separator formats with real
# amounts ("1.234,56 or 1,234.56") and the model returned 1.234,56 as the total of a customer ledger that has no
# totals block at all. A prompt must not contain a number the model can copy. German, Bosnian and English labels
# cover the corpus.
PROMPT = """You are reading a scanned invoice. Look at the totals block (the bottom rows with the amounts).

Copy the numbers EXACTLY as they are printed on the page. Do NOT calculate, do NOT add VAT, do NOT derive
anything. If a field is not printed on the page, write null for it.

Answer with this JSON object and nothing else:
{"net": "...", "vat": "...", "total": "...", "rate": "...", "currency": "..."}

- net     = amount before VAT / Netto / Iznos bez PDV / Osnovica / Tax base
- vat     = VAT amount / MwSt / PDV / porez (NOT the percentage)
- total   = amount to pay / Gesamtbetrag / Endbetrag / Ukupno / Za uplatu / Total
- rate    = VAT percentage as printed, e.g. "17%" or "0%" (NOT the VAT amount)
- currency= the currency printed, e.g. "BAM", "KM", "EUR", "€"

Keep the thousands and decimal separators exactly as they are printed: a German invoice may use dots for
thousands and a comma for decimals, an English one the other way round. Copy digit by digit.
If you cannot read a digit clearly, write null for that field instead of guessing.
If the page has no totals block at all (a customer ledger, a contract, a delivery note), write null in every
field. Never invent a number that is not printed on the page."""

_CURRENCY = {"KM": "BAM", "BAM": "BAM", "EUR": "EUR", "EURO": "EUR", "€": "EUR", "USD": "USD", "$": "USD",
             "GBP": "GBP", "£": "GBP", "CHF": "CHF", "HRK": "HRK", "KN": "HRK", "RSD": "RSD", "DIN": "RSD"}
_FIELDS = ("net", "vat", "total", "rate", "currency")


_TOKEN_DE = re.compile(r"^\d{1,3}(?:\.\d{3})*(?:,\d{1,3})?$|^\d+(?:,\d{1,3})?$")
_TOKEN_EN = re.compile(r"^\d{1,3}(?:,\d{3})*(?:\.\d{1,3})?$|^\d+(?:\.\d{1,3})?$")


def parse_number(text) -> float | None:
    """A printed amount as a float, or None.

    Handles the three shapes the corpus prints: German `1.234,56`, English `1,234.56` and spaced `1 234,56`
    (space, NBSP or narrow NBSP). `None` for anything that is not a number - "n/a", "", "-", "$" alone. A single
    separator with exactly three digits behind it is a thousands separator (`1.234` -> 1234.0), which is the only
    reading that makes sense for money; every other single separator is a decimal point.

    MALFORMED_SEPARATORS_V1 (2026-12-05): a token whose groups do not fit either convention is None, never a
    number. Measured reason: qwen2.5vl read `33,250.00` off a GAMA invoice as `33,250,00` - digits right,
    convention mixed - and the lenient parser turned it into 3.325.000,00, a hundred times the real total. A
    wrong number that looks plausible feeds the gate; refusing it cannot.
    """
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float, Decimal)):
        try:
            return float(text)
        except (TypeError, ValueError):
            return None
    raw = str(text).strip()
    if not raw:
        return None
    # One number per field. "0 prema 17%" and "1.234,56 / 2.345,00" carry two numbers: picking one of them is a
    # guess, and a guess is exactly what this module must not make.
    groups = re.findall(r"\d[\d.,'\u00a0\u202f ]*\d|\d", raw)
    if len(groups) > 1:
        return None
    negative = raw.startswith("-") or raw.endswith("-") or (raw.startswith("(") and raw.endswith(")"))
    # keep digits and separators only: "1.234,56 KM", "EUR 1665.30", "17 %" all survive
    cleaned = re.sub(r"[^0-9,.'\u00a0\u202f ]", "", raw)
    cleaned = cleaned.replace("\u00a0", "").replace("\u202f", "").replace("'", "").replace(" ", "")
    cleaned = cleaned.strip(".,' ")       # the period of "MwSt." and a dangling separator are not part of a number
    if not re.search(r"\d", cleaned):
        return None
    commas, dots = cleaned.count(","), cleaned.count(".")
    if commas and dots:
        # the last separator is the decimal one; the other must group in threes or the token is not money
        decimal_sep = "," if cleaned.rfind(",") > cleaned.rfind(".") else "."
        if not (_TOKEN_DE if decimal_sep == "," else _TOKEN_EN).match(cleaned):
            return None
        thousands_sep = "." if decimal_sep == "," else ","
        cleaned = cleaned.replace(thousands_sep, "").replace(decimal_sep, ".")
    elif commas or dots:
        sep = "," if commas else "."
        if not (_TOKEN_DE if sep == "," else _TOKEN_EN).match(cleaned):
            return None
        parts = cleaned.split(sep)
        if len(parts) > 2 or len(parts[-1]) == 3:
            # "1.234.567" and "1,234" are thousands groups, not decimals
            cleaned = cleaned.replace(sep, "")
        else:
            cleaned = cleaned.replace(sep, ".")
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    return float(-value if negative else value)


def parse_rate(text) -> float | None:
    """The VAT percentage as a float: `17 %` -> 17.0, `MwSt. 0%` -> 0.0, `0,17` -> 0.17, empty -> None."""
    value = parse_number(text)
    return value


def parse_currency(text) -> str | None:
    """The currency code the model read, normalised where the mapping is unambiguous (`KM` -> `BAM`)."""
    if text is None:
        return None
    if not isinstance(text, str):
        text = str(text)
    token = text.strip()
    if not token:
        return None
    for symbol, code in _CURRENCY.items():
        if symbol in token.upper():
            return code
    match = re.search(r"[A-Za-z]{2,4}", token)
    return match.group(0).upper() if match else None


def _json_object(text: str) -> dict | None:
    """The first JSON object inside `text`, tolerating ```json fences and chatter around it.

    Returns None when nothing parses: a model that answers prose must not be mined for numbers with a regex,
    because the first number in prose is as likely to be the page number as the total.
    """
    if not text:
        return None
    body = text.strip()
    body = re.sub(r"^```(?:json)?|```$", "", body, flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        parsed = json.loads(body)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        pass
    start = body.find("{")
    while start != -1:
        depth, in_string, escape = 0, False, False
        for index in range(start, len(body)):
            char = body[index]
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(body[start:index + 1])
                    except (ValueError, TypeError):
                        break
                    return parsed if isinstance(parsed, dict) else None
        start = body.find("{", start + 1)
    return None


def arithmetic_ok(fields: dict, tolerance: float = TOL) -> bool | None:
    """Does the triple balance on its own terms? None when it cannot be decided.

    This is a local check on what the model printed, not a verification: it catches a model that invented one of
    the three numbers, but it cannot catch a model that invented all three consistently. The totals are still
    cross-checked by `invoice_extract.gate` against the rate and the rules before anything is called verified.
    """
    net, vat, total = fields.get("net"), fields.get("vat"), fields.get("total")
    if total is None or (net is None and vat is None):
        return None
    if net is None:
        net = total - vat
    if vat is None:
        vat = total - net
    if abs((net + vat) - total) > tolerance:
        return False
    rate = fields.get("rate")
    if rate is not None and net:
        # printed rates are 0..30%; a model that returns "127" for a rate is not reading a rate
        if not 0 <= rate <= 100:
            return False
        if abs(vat - net * rate / 100.0) > max(tolerance, abs(vat) * 0.01):
            return False
    return True


def _page_count(pdf: Path) -> int:
    try:
        info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, timeout=30, check=False)
        for line in (info.stdout or "").splitlines():
            if line.startswith("Pages:"):
                return max(1, int(line.split()[1]))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 1


def render_last_page(pdf_path: str | Path, dpi: int = DEFAULT_DPI, workdir: str | Path | None = None) -> Path | None:
    """The last page of `pdf_path` as a PNG, or None when pdftoppm is missing or produced nothing.

    The last page is where a totals block lives; the first page of a multi-page scan is a letterhead. A blank
    result is None, not an empty image, so the caller cannot ask a model to read nothing and accept its answer.
    """
    if not shutil.which("pdftoppm"):
        return None
    path = Path(pdf_path)
    if not path.exists():
        return None
    target = Path(workdir or tempfile.mkdtemp(prefix="vlm_"))
    target.mkdir(parents=True, exist_ok=True)
    page = _page_count(path)
    stem = target / "page"
    try:
        subprocess.run(["pdftoppm", "-r", str(int(dpi)), "-png", "-f", str(page), "-l", str(page),
                        "-singlefile", str(path), str(stem)],
                       capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    png = stem.with_suffix(".png")
    return png if png.exists() and png.stat().st_size > 0 else None


def prepare_image(png_path: str | Path, crop: float = DEFAULT_CROP, max_width: int = DEFAULT_MAX_WIDTH,
                  workdir: str | Path | None = None) -> Path:
    """Crop the bottom `crop` of the page and shrink it to `max_width`, returning the PNG path to send.

    The crop exists for cost, not accuracy: on a CPU-only host the encoder is the bottleneck. With `crop=1.0` and
    a large `max_width` this is a no-op copy, so the same code path serves a GPU host.
    """
    from PIL import Image

    source = Image.open(png_path)
    width, height = source.size
    if 0 < crop < 1:
        source = source.crop((0, int(height * (1.0 - crop)), width, height))
    if max_width and source.width > max_width:
        source = source.resize((int(max_width), max(1, int(source.height * max_width / source.width))),
                               Image.LANCZOS)
    target = Path(workdir or tempfile.mkdtemp(prefix="vlm_")) / "send.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    source.save(target, "PNG")
    return target


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def ask(image_path: str | Path, model: str = DEFAULT_MODEL, url: str = DEFAULT_URL,
        timeout: float = DEFAULT_TIMEOUT_S, _post=_post_json) -> tuple[str, str]:
    """Send the PNG to Ollama and return `(response_text, error)`; exactly one of the two is non-empty."""
    encoded = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
    options = {"temperature": 0, "num_predict": 64, "top_p": 0.1}
    # NUM_THREAD_V1: Ollama defaults to a fraction of the cores for CPU inference; a whole batch of scans is
    # bound by the vision encoder, so the thread count is worth exposing. Unset = Ollama's own default.
    threads = os.environ.get("VLM_NUM_THREAD")
    if threads and threads.isdigit():
        options["num_thread"] = int(threads)
    payload = {"model": model, "prompt": PROMPT, "images": [encoded], "format": "json", "stream": False,
               "options": options}
    try:
        reply = _post(url, payload, timeout)
    except urllib.error.HTTPError as exc:
        return "", "ollama http %s" % exc.code
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if "timed out" in str(reason).lower() or "timeout" in str(reason).lower():
            return "", "timeout"
        return "", "ollama unreachable"
    except TimeoutError:
        return "", "timeout"
    except (ValueError, OSError) as exc:
        return "", "ollama unreachable: %s" % exc
    text = reply.get("response") if isinstance(reply, dict) else None
    if not isinstance(text, str) or not text.strip():
        return "", "empty response"
    return text, ""


def read(pdf_path: str | Path, model: str = DEFAULT_MODEL, dpi: int = DEFAULT_DPI,
         timeout: float = DEFAULT_TIMEOUT_S, url: str | None = None, crop: float = DEFAULT_CROP,
         max_width: int = DEFAULT_MAX_WIDTH, _post=_post_json) -> dict:
    """Read the totals block of a scanned invoice's last page with a local vision model.

    Returns `{ok, net, vat, total, rate, currency, source, model, raw, arithmetic_ok, seconds, reason}`. Same field
    names as `totals_ocr.read_totals` so a caller can swap one for the other; `source` is always "vlm" for a
    successful read so a batch can tell which reader produced the numbers.

    `ok` means "the reader ran and the model answered", not "the totals are verified" - verification stays with
    the arithmetic gate. Every field the page did not print is None, and a failed read returns `ok: False` with a
    reason instead of raising.

    `crop` and `max_width` only shape what is sent to the model; they never touch what the numbers mean.
    """
    started = time.monotonic()
    out = {"ok": False, "net": None, "vat": None, "total": None, "rate": None, "currency": None,
           "source": "vlm", "model": model, "raw": "", "arithmetic_ok": None, "seconds": 0.0, "reason": ""}
    path = Path(pdf_path)
    if not path.exists():
        return dict(out, reason="missing file", seconds=round(time.monotonic() - started, 2))
    deadline = started + max(1.0, timeout)
    image = render_last_page(path, dpi=dpi)
    if image is None:
        return dict(out, reason="no page rendered", seconds=round(time.monotonic() - started, 2))
    try:
        prepared = prepare_image(image, crop=crop, max_width=max_width, workdir=image.parent)
    except Exception:                                          # noqa: BLE001 - no PIL: no image to send
        return dict(out, reason="cannot read image", seconds=round(time.monotonic() - started, 2))
    text, error = ask(prepared, model=model, url=url or os.environ.get("OLLAMA_GENERATE_URL") or DEFAULT_URL,
                      timeout=max(1.0, deadline - time.monotonic()), _post=_post)
    if error:
        return dict(out, reason=error, seconds=round(time.monotonic() - started, 2))
    parsed = _json_object(text)
    if parsed is None:
        return dict(out, raw=text, reason="invalid json", seconds=round(time.monotonic() - started, 2))
    fields = {key: parse_number(parsed.get(key)) for key in ("net", "vat", "total", "rate")}
    fields["rate"] = parse_rate(parsed.get("rate"))
    fields["currency"] = parse_currency(parsed.get("currency"))
    out.update(fields)
    out["raw"] = text
    out["arithmetic_ok"] = arithmetic_ok(fields)
    out["ok"] = True
    out["seconds"] = round(time.monotonic() - started, 2)
    return out


def gate_fields(result: dict) -> dict:
    """A `read()` result shaped for `invoice_extract.gate()`, with the rate marked as read by a model.

    `vat_rate_source` matters: a gate that finds `vat_rate` set and no source treats the rate as one the page
    printed, and at a "printed" 0% the totals-only shortcut accepts `net == total` with no other evidence. A model
    that invents 1000.00 / 0.00 / 1000.00 / 0% would then be verified. Marking the rate `vlm` makes the gate
    ignore it and fall back to the 17% default, so a 0% document coming only from the model is refused rather
    than paid. That is the intended price of not trusting a model's arithmetic.
    """
    fields = {name: result.get(key) for key, name in
              (("net", "net_total"), ("vat", "vat"), ("total", "total"), ("currency", "currency"))
              if result.get(key) is not None}
    if result.get("rate") is not None:
        fields["vat_rate"] = result["rate"]
        fields["vat_rate_source"] = "vlm"
    return fields


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    result = read(args[0], model=args[1] if len(args) > 1 else DEFAULT_MODEL)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

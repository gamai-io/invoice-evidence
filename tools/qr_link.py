#!/usr/bin/env python3
"""Turn an evidence token into a QR code that opens the verification page.

    python3 tools/qr_link.py --token <token> --out kod.png
    python3 tools/qr_link.py --token <token> --format svg --out kod.svg

The base URL is the public site, not the host this runs on: a scan from a phone
has to reach the page, and 127.0.0.1 does not. No QR encoder is a dependency, so
on a host without one the tool says so and exits 2 instead of writing a blank file.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import qr


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="QR code for a /verify?id=<token> link.")
    ap.add_argument("--token", required=True, help="the evidence token from /api/invoice")
    ap.add_argument("--base", default="https://gamai.io", help="public base URL (default https://gamai.io)")
    ap.add_argument("--format", choices=("png", "svg"), default="png")
    ap.add_argument("--out", help="output path (default kod.png / kod.svg)")
    args = ap.parse_args(argv)

    url = qr.verify_url(args.base, args.token)
    print("link:", url)
    if not qr.available():
        print("no QR encoder installed (qrcode or segno): nothing written", file=sys.stderr)
        return 2

    out = Path(args.out or ("kod.png" if args.format == "png" else "kod.svg"))
    if args.format == "svg":
        document = qr.svg(url)
        if document is None:
            print("QR encoder failed to produce an SVG", file=sys.stderr)
            return 1
        out.write_text(document, encoding="utf-8")
    else:
        if not qr.png(url, str(out)):
            print("QR encoder failed to produce a PNG", file=sys.stderr)
            return 1
    print("wrote:", out, out.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

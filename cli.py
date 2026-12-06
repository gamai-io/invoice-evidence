"""One entry point for the parts a pilot actually uses.

    floorcopilot batch  folder/ --pdf --store
    floorcopilot report out/batch --pdf
    floorcopilot xml    out/batch
    floorcopilot qr     --token <token>
    floorcopilot mail   --host imap.example.com --user fakture@example.com
    floorcopilot stamp  --file invoice.pdf --verify
    floorcopilot accuracy --truth truth.csv --batch out/batch
    floorcopilot erp-match --batch out/batch --erp erp2026.csv
    floorcopilot watch  fakture-in/ --out fakture-out --once

Each subcommand is the same code the tools/ scripts run; this only gives them one
name to type and one `--help` to read. Nothing is reimplemented here.
"""
from __future__ import annotations

import argparse
import sys


def _batch(argv: list[str]) -> int:
    from tools import batch_extract

    return batch_extract.main(argv)


def _report(argv: list[str]) -> int:
    from tools import monthly_report

    return monthly_report.main(argv)


def _xml(argv: list[str]) -> int:
    from tools import export_xml

    return export_xml.main(argv)


def _qr(argv: list[str]) -> int:
    from tools import qr_link

    return qr_link.main(argv)


def _mail(argv: list[str]) -> int:
    from tools import mail_poll

    return mail_poll.main(argv)


def _erp_export(argv: list[str]) -> int:
    from tools import erp_export

    return erp_export.main(argv)


def _erp_match(argv: list[str]) -> int:
    from tools import erp_match

    return erp_match.main(argv)


def _accuracy(argv: list[str]) -> int:
    from tools import field_accuracy

    return field_accuracy.main(argv)


def _watch(argv: list[str]) -> int:
    import watch

    return watch.main(argv)


def _stamp(argv: list[str]) -> int:
    from tools import stamp

    return stamp.main(argv)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="floorcopilot",
        description="Evidence-gated invoice intake: read PDFs, prove the arithmetic, refuse the rest.",
    )
    ap.add_argument("--version", action="store_true", help="print the installed version and exit")
    sub = ap.add_subparsers(dest="command")

    for name, help_text in (
        ("batch", "read a folder of PDFs into out.csv / out.jsonl / summary.json"),
        ("report", "monthly HTML and PDF report for the bookkeeper"),
        ("xml", "export a batch result as XML"),
        ("qr", "QR code that opens the /verify page for one token"),
        ("mail", "read invoice attachments from one IMAP folder (read-only, never replies)"),
        ("stamp", "RFC 3161 timestamp for a file, optionally verified with openssl"),
        ("watch", "read documents as they land in a folder, into one running CSV"),
        ("accuracy", "compare a batch result with a hand-typed truth file, field by field"),
        ("erp-export", "export purchase/sales invoices from the accounting database to CSV"),
        ("erp-match", "match a batch result against that CSV, invoice by invoice"),
    ):
        parser = sub.add_parser(name, help=help_text)
        parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments for the subcommand")

    return ap


def _handlers() -> dict:
    return {
        "batch": _batch,
        "report": _report,
        "xml": _xml,
        "qr": _qr,
        "mail": _mail,
        "stamp": _stamp,
        "watch": _watch,
        "accuracy": _accuracy,
        "erp-export": _erp_export,
        "erp-match": _erp_match,
    }


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # HELP_PASSTHROUGH_V1 (2026-12-06): with REMAINDER the outer parser swallows `--help`, so
    # `floorcopilot watch --help` printed the top-level usage instead of the watch flags. A subcommand
    # asking for help gets its own help, and the exit code is argparse's 0.
    if len(argv) >= 2 and argv[0] in _handlers() and any(a in ("-h", "--help") for a in argv[1:]):
        try:
            return _handlers()[argv[0]](argv[1:])
        except SystemExit as exc:                      # argparse raises after printing the help
            return int(exc.code or 0)
    args = build_parser().parse_args(argv)
    if args.version:
        from importlib.metadata import version

        try:
            print(version("gamai-invoice-evidence"))
        except Exception:  # noqa: BLE001 - running from a source tree
            print("0.7.0")
        return 0
    if not args.command:
        build_parser().print_help()
        return 2
    rest = list(args.args or [])
    return _handlers()[args.command](rest)


if __name__ == "__main__":
    raise SystemExit(main())

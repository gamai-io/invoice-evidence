#!/usr/bin/env python3
"""Poll one IMAP folder for invoice attachments, then optionally run the batch.

    FLOOR_MAIL_PASSWORD=... floorcopilot mail --host imap.gmail.com --user fakture@firma.ba \
        --out inbox --state inbox/state.json --then-batch

The folder is opened read-only, the body is ignored, nothing is ever answered,
and every saved file is named after its SHA-256 so a repeated delivery cannot
produce two records. The password comes from the environment, never from the
command line, because argv is visible in `ps`.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mail_intake  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read invoice attachments from one IMAP folder.")
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--folder", default="INBOX")
    ap.add_argument("--port", type=int, default=993)
    ap.add_argument("--no-ssl", action="store_true", help="plain IMAP on 143; only for a local test server")
    ap.add_argument("--out", default="inbox", help="where attachments are written")
    ap.add_argument("--state", default="", help="processed-UID file (default <out>/state.json)")
    ap.add_argument("--allow-from", action="append", default=[], help="only accept senders containing this")
    ap.add_argument("--then-batch", action="store_true", help="run the batch tool over --out afterwards")
    ap.add_argument("--batch-out", default="out/mail", help="output directory for --then-batch")
    args = ap.parse_args(argv)

    password = os.getenv("FLOOR_MAIL_PASSWORD", "")
    if not password:
        print("FLOOR_MAIL_PASSWORD is not set; refusing to guess a password", file=sys.stderr)
        return 2

    out = Path(args.out)
    settings = mail_intake.Settings(
        host=args.host, user=args.user, password=password, folder=args.folder,
        port=args.port, use_ssl=not args.no_ssl, allow_from=tuple(args.allow_from),
        out_dir=out, state_path=Path(args.state) if args.state else out / "state.json",
    )
    result = mail_intake.poll(settings)
    print("messages: %d | saved: %d | skipped: %d"
          % (result["messages"], len(result["written"]), len(result["skipped"])))
    for item in result["written"]:
        print("  %s  %s  %s" % (item["sha256"][:12], item["sender"][:40], Path(item["path"]).name))
    for item in result["skipped"]:
        print("  skipped uid %s: %s" % (item.get("uid"), item.get("reason")))

    if args.then_batch and result["written"]:
        from tools import batch_extract  # noqa: PLC0415 - only needed with --then-batch

        return batch_extract.main([str(out), "--out", args.batch_out, "--pdf", "--store"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

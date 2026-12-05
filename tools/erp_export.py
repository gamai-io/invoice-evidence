#!/usr/bin/env python3
"""Export the accounting system's purchase invoices to a CSV the matcher can read.

The books already hold the numbers a bookkeeper trusts: the other party, date, net, VAT
and total per invoice. In this ERP the 211 accounts are customers (kupdob) and the 43
accounts are suppliers (DUBAVLJACI); both are joined so the name is never blank. This is the only truth in the building that did not come out of our
own parser, which is why it is worth comparing with.

    python3 tools/erp_export.py --from 2026-01-01 --to 2026-12-31 --out erp2026.csv

Amounts are `SUM(kol * fakcij)` from `kustavke`; VAT is the line's own rate when it is
numeric (17.00 in the 2026 books), otherwise 17% is used and the row says so.
"""
from __future__ import annotations

import argparse
import csv
import decimal
import os
import sys
from pathlib import Path

DEFAULT_ENV = "/etc/gama-harness.env"


def connection_settings(env_path: str = DEFAULT_ENV) -> dict:
    cfg = {"host": os.getenv("GAMA_SQL_TS_HOST", "100.106.202.123"),
           "user": os.getenv("GAMA_SQL_USER", "sa"),
           "password": os.getenv("GAMA_SQL_PASSWORD", ""),
           "db": os.getenv("GAMA_SQL_DB", "vp2026")}
    try:
        for line in Path(env_path).read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            for key, name in (("host", "GAMA_SQL_TS_HOST"), ("user", "GAMA_SQL_USER"),
                              ("password", "GAMA_SQL_PASSWORD"), ("db", "GAMA_SQL_DB")):
                if line.startswith(name + "="):
                    cfg[key] = line.split("=", 1)[1].strip()
    except OSError:
        pass
    return cfg


QUERY = """
SELECT k.idbroj,
       CONVERT(varchar(10), k.datfakt, 120) AS datum,
       LTRIM(RTRIM(k.konto)) AS konto,
       LTRIM(RTRIM(COALESCE(NULLIF(LTRIM(RTRIM(REPLACE(REPLACE(d.NAZIV, CHAR(13), ' '), CHAR(10), ' '))), ''), LTRIM(RTRIM(REPLACE(REPLACE(k2.naziv, CHAR(13), ' '), CHAR(10), ' '))), ''))) AS dobavljac,
       CAST(SUM(s.kol * s.fakcij) AS DECIMAL(18,2)) AS neto,
       MAX(CASE WHEN ISNUMERIC(LTRIM(RTRIM(s.porez))) = 1
                THEN CAST(LTRIM(RTRIM(s.porez)) AS DECIMAL(9,4)) ELSE NULL END) AS stopa
FROM kalk k
JOIN kustavke s ON s.idbroj = k.idbroj
LEFT JOIN DUBAVLJACI d ON LTRIM(RTRIM(d.KONTO)) = LTRIM(RTRIM(k.konto))
LEFT JOIN kupdob k2 ON LTRIM(RTRIM(k2.konto)) = LTRIM(RTRIM(k.konto))
WHERE k.datfakt >= %s AND k.datfakt < %s
GROUP BY k.idbroj, k.datfakt, k.konto, d.NAZIV, k2.naziv
HAVING SUM(s.kol * s.fakcij) > 0
ORDER BY k.datfakt, k.idbroj
"""


def export(connect, date_from: str, date_to: str) -> list[dict]:
    """Query rows and return dicts; `connect` is a zero-argument callable returning a DB connection."""
    connection = connect()
    try:
        cursor = connection.cursor()
        cursor.execute(QUERY, (date_from, date_to))
        out: list[dict] = []
        for _id, datum, konto, naziv, neto, stopa in cursor.fetchall():
            net = decimal.Decimal(str(neto or 0))
            rate = decimal.Decimal(str(stopa)) if stopa is not None else decimal.Decimal("17")
            vat = (net * rate / decimal.Decimal(100)).quantize(decimal.Decimal("0.01"))
            out.append({
                "date": str(datum)[:10],
                "supplier": naziv,
                "konto": konto,
                "net": str(net.quantize(decimal.Decimal("0.01"))),
                "vat": str(vat),
                "total": str((net + vat).quantize(decimal.Decimal("0.01"))),
                "rate": str(rate),
                "currency": "BAM",
            })
        return out
    finally:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 - a failed close must not lose the export
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export purchase invoices from the accounting database to CSV.")
    ap.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
    ap.add_argument("--to", dest="date_to", required=True, help="YYYY-MM-DD (exclusive)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--env", default=DEFAULT_ENV)
    args = ap.parse_args(argv)

    try:
        import pymssql  # noqa: PLC0415 - only the export needs the driver
    except Exception as exc:  # noqa: BLE001
        print("pymssql is not installed: %s" % exc, file=sys.stderr)
        return 2
    cfg = connection_settings(args.env)
    if not cfg["password"]:
        print("no database password in %s" % args.env, file=sys.stderr)
        return 2

    def connect():
        return pymssql.connect(server=cfg["host"], port=1433, user=cfg["user"], password=cfg["password"],
                               database=cfg["db"], timeout=90, login_timeout=20, tds_version="7.0", charset="utf8")

    data = export(connect, args.date_from, args.date_to)
    with Path(args.out).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["date", "supplier", "konto", "net", "vat", "total",
                                                   "rate", "currency"])
        writer.writeheader()
        writer.writerows(data)
    print("%d invoices -> %s" % (len(data), args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

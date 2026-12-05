# Changelog

## 0.7.0 — 2026-12-05

- **Installable package and one command.** `pip install 'gamai-floor-copilot[api]'` now puts `floorcopilot` on the
  PATH with `batch`, `report`, `xml`, `qr` and `stamp`; before this the tool only ran from a checkout, which meant
  nobody outside this machine could start a pilot. The container installs the same way and carries poppler and
  tesseract-bos, because an image without them refuses every scan.
- **A pilot runbook** (`docs/PILOT.md`): what to send, the exact command, how to read `verified` / `unverified` /
  `error`, and what "less than 60% solved means no subscription" looks like in the output.

## 0.6.2 — 2026-12-04

- **Scanned totals block** (`totals_ocr.py`, new): finds the totals *labels* on a scan, re-reads the strip of
  paper under them (400 dpi, PSM 6/4/11, Otsu fallback), and maps each amount to the column it sits under. A
  value is accepted only in a shape a number is printed in (`1.665,30`), never reconstructed, and is returned with
  `confidence: none` unless net and total were both printed and the three numbers add up.
- `pdf_scan.extract` calls it when the page-wide read found no total, and fills the fields only on `confidence:
  high`. `_run_tesseract` now passes `--dpi`, which is what makes PSM 4/6 read a tight crop of a table instead of
  returning no words.
- `ocr_adapter.parse` reads the supplier from the letterhead when the page has no "FAKTURA" line: a German export
  invoice printed "Comprag GmbH" and the supplier rule refused it with no supplier at all.
- On the 16 scan-only PDFs: 8 of 16 verified (the eight German 0 % export invoices, exact totals), 0 false
  verifications; 39 tests in `tests/test_totals_ocr.py`.

## 0.6.1 — 2026-12-04

- **Batch mode** (`tools/batch_extract.py`): a folder of PDFs (or explicit paths) through
  `ocr_adapter.extract_any()` and the unchanged gate, written as `out.csv` (one row per line item, empty money cells
  when the document printed no totals), `out.jsonl` and `summary.json` with per-file SHA-256. Exit codes 0/1/2.
- First caller of the offline PDF reader: `/api/invoice` still goes to the vision model, but the 35-of-60 real-PDF
  path (`pdf-columns` → `pdf-text` → `ocr`) is now reachable from a command instead of only from tests.
- 44 tests (10 new in `tests/test_batch_extract.py`).

## 0.6.0 — 2026-11-30

- **Offline intake** (`ocr_adapter.py`): Tesseract plus a narrow parser, so a scan can be verified with no API key
  and no network. Unreadable fields are `null`, never zero.
- **Supplier rules** (`supplier_rules.py`): currency whitelist, invoice-age window, total limit, required fields,
  with named refusal codes; optional per section, so nothing changes for a deployment without a rule file.
- **One gate**: the arithmetic code was extracted into `invoice_extract.gate()` and both intake paths use it — no
  second implementation to drift.
- **Export and receipt** (`export.py`): CSV for the bookkeeper plus a hash-chained receipt; `--verify` re-walks it.
- **Pilot measurement** (`tools/measure_real.py`): false verifications and false refusals per ten clean invoices,
  with refusal codes. On the synthetic set: 0 false verifications, 4/4 planted defects caught, 0 false refusals,
  3.0 s per invoice.
- 19 tests, Tesseract tests skip with a reason where it is absent.

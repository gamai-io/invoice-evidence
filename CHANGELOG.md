# Changelog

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

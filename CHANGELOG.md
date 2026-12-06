# Changelog

## 0.8.7 — 2026-12-06

- **A tag publishes with trusted publishing, and the release runs green either way.** PyPI now trusts this
  repository over OIDC (`release.yml`, environment `pypi`), so nothing long-lived sits in CI; a version that is
  already on PyPI is reported and skipped instead of failing on duplicate files. `docs/RELEASE.md` has the exact
  publisher fields, the tag command and the token fallback.

## 0.8.6 — 2026-12-06

- **`floorcopilot watch --help` shows the watch flags.** With `REMAINDER` on every subcommand the outer parser
  swallowed `--help` and printed the top-level usage, so the pilot runbook's own command looked undocumented.
  A subcommand asking for help now gets its own help (and `batch --help` is fixed by the same change).

## 0.8.5 — 2026-12-06

- **`floorcopilot watch <folder>`** for a firm that drops documents into a folder instead of running a batch:
  `--once` for cron, no flag for a 5-second loop, `--status` to ask how much has been read. It appends to
  `inbox.csv` / `inbox.jsonl` and keeps `watch-state.json` (name, size, mtime), so a restart continues and the same
  file is not read twice. A file still being copied waits (`--min-age`, 2 s), the state is replaced through a
  temporary file, and a corrupt state is moved aside instead of read as empty.
- **A second copy of an invoice is `duplicate`**, with `duplicate_of` naming the first file: the check is the stored
  SHA-256, so a renamed rescan is caught too. Verified on a real folder: five scans read once, a sixth pass reads
  nothing, and the renamed copy is flagged as a duplicate of the first.
- `docs/PILOT.md` now carries the systemd unit and the cron line; exit codes are 0 (read, at least one verified),
  1 (a file could not be read) and 2 (read, nothing verified).

## 0.8.4 — 2026-12-06

- **The scanner reads real pages.** A random 50-file sample from the live mailbox went from 0 to 23 verified. The
  totals crop started at 66 % of the page while the block sits at 39–57 %; it now starts at 28 % with a full-page
  retry. `Osnovica` and `Za naplatu` are read as net and gross, not only `Neto`/`Ukupno`.
- **A zero-VAT document is a zero-VAT document.** When the total equals the net and the VAT line is 0.00, the rate is
  0 % even if another rate is printed elsewhere on the page (offers, exports). Previously it was refused as a 17 %
  invoice with a missing VAT line.
- **Tesseract runs single-threaded.** `OMP_THREAD_LIMIT=1`: the same image took 84 s with the default pool and 3.3 s
  with one thread.
- Verified scans are still **not bookable on their own**: all 50 sampled scans are offers, and a scan never enters the
  books without a person confirming it.

## 0.8.3 — 2026-12-05

- **The API is closed by default.** With no `FLOOR_API_KEY` (or `GAMA_API_KEY`) configured, every
  `/api/*` route answers 503 with a clear message instead of serving an open API. With a key,
  `X-API-Key` and `Authorization: Bearer` are accepted; a missing or wrong key is 401. `/health` and
  `/verify` stay public.
- **Tokens expire.** New records carry `token_expires_at` in the payload (`FLOOR_TOKEN_DAYS`, default
  365); that is the access-token lifetime and is deliberately separate from `evidence.expires_at`,
  which is the legal retention date (~10 years) and would otherwise keep every token alive for a
  decade. `/verify` and its JSON twin return 410 Gone for an expired token and show nothing from the
  record. Rows written before the marker existed keep working and fall back to the record expiry.
- **The token is no longer printed.** The `/verify` footer shows `token …abcd`; the JSON response
  does not contain the token. The QR on the paper still carries it, as before.
- **No caching.** `/verify` and `/verify/{token}.json` send `Cache-Control: no-store`,
  `Pragma: no-cache`, `Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff`.
- **Per-IP rate limit** on `/api/*`: 30 requests/minute by default (`FLOOR_RATE_LIMIT`, 0 disables),
  429 with `Retry-After`.
- **Docker binds loopback.** The container serves `127.0.0.1:8017`; publishing it is an explicit
  override with TLS and a reverse proxy, documented in the Dockerfile and README.
- **World-readable evidence database is reported at startup** (`chmod 600` hint), without changing
  a file that `evidence.py` owns.

## 0.8.2 — 2026-12-05

- **The licence is MIT everywhere.** `pyproject.toml` said Apache-2.0 while `LICENSE` and the README said MIT; the
  metadata now agrees with the file, and the classifier is explicit.
- **The accuracy table says what it measures.** 82.4 % of 148 fields as shipped, 85.8 % only when the direction is
  known per document; the supplier column is 75 % as shipped and 100 % with `company.json` + `--direction`.
- **The scan number has a caveat.** Nine of sixteen scanned files verify, but eight of those are proformas; one is a
  real invoice. That is the honest state, not "scans work".

## 0.8.1 — 2026-12-05

- **The package is `gamai-invoice-evidence`**, matching the repository name. Nothing else changes: the command is
  still `floorcopilot`, the modules are the same, and the import names are unchanged. Renamed before the first
  PyPI release because after that the name is permanent.

## 0.8.0 — 2026-12-05

- **`bookable`** answers a different question than `verified`: may this row be posted? On the 60-document corpus 44
  rows reconcile but only 10 are bookable — the rest are proformas, delivery notes and duplicates that would
  double-count. The monthly report sums only bookable rows and says so, and `/verify` no longer prints `0.00` for a
  record that read nothing.
- **Direction**: `--direction incoming|outgoing` plus `company.json` separates the seller from the buyer. On the
  twenty hand-typed invoices the supplier field goes from 40 % to 100 %, and field accuracy from 76.4 % to 85.8 %.
- **A proforma is its own document type**, not an offer and not an invoice; `doc_type` accuracy 30 → 65 %.
- **Invoice numbers**: read from a label or from the title, barcodes and dates refused, two different numbers
  mean None. 35 → 82 %.
- **Dates**: 'Datum izdavanja' with the value in a column, 'Date paid August 19, 2026' and a proforma's
  'Od … do …' are read; 75 → 85 %.
- **Every page is read** (a totals block on page 2 used to verify with numbers computed from page 1), the
  identity search is bounded (107 s → 0.43 s on an 11k-word page), and the evidence chain is atomic under eight
  writers (WAL + BEGIN IMMEDIATE). Rasterising no longer leaks /tmp, odd file names no longer kill a run, and a
  foreign SQLite lock is reported instead of raised.
- **Mail intake** (`floorcopilot mail`): one IMAP folder, read-only, attachments only, SHA-256 names, never replies.
- **Field accuracy tooling** (`tools/field_accuracy.py`) and **ERP comparison** (`tools/erp_export.py`,
  `tools/erp_match.py`): our output against the accounting books, invoice by invoice.
- **A pilot runbook** and `--pdf` on the batch command the runbook promised.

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

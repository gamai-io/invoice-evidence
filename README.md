[![CI](https://github.com/gamai-io/invoice-evidence/actions/workflows/ci.yml/badge.svg)](https://github.com/gamai-io/invoice-evidence/actions/workflows/ci.yml)

> **Live app:** none yet — run it locally (see Quickstart below). The 404 tailscale/pages links were removed on 2026-11-19.

# Floor Copilot

**An evidence-gated intake copilot for small industrial distributors.**

Meta Global AI Developer Hackathon 2026 · Track: **Startup** · Theme: **Build for Your World**
Team: gamAI

## The problem

A small distributor types supplier invoices by hand: 5–7 minutes each, and a wrong
quantity or price propagates into stock and margin. A generic chatbot makes this worse,
because a confident wrong number is indistinguishable from a right one.

Floor Copilot takes a photo of the invoice, extracts line items, recomputes the
arithmetic with 17% VAT (`invoice_extract.py`), and **refuses to mark the result verified when the numbers do
not reconcile**. Every result carries a SHA-256 of the image and a stored evidence record.

## What works today (measured, not projected)

**Run locally:** `uvicorn app:app --host 127.0.0.1 --port 8017` (no public deployment)

Invoice photo → structured JSON → arithmetic gate → evidence record.

Real run on the included synthetic sample (`samples/faktura-mock.png`), local vision
model `qwen3-vl:8b` on an RTX 8000, **21.1 s** end to end:

```json
{
  "supplier": "MOC K DOBAVLJAC DOO",
  "invoice_no": "MOCK-001",
  "date": "2026-10-20",
  "items": [{"name": "Rukavice 600mm", "qty": 4, "unit_price": 12.5, "line_total": 50.0}],
  "net_total": 50.0, "vat": 8.5, "total": 58.5,
  "computed_totals": true,
  "evidence_id": 2,
  "verdict": "verified",
  "problems": []
}
```

Honest note: the supplier name was transcribed as `MOC K DOBAVLJAC DOO` (the print is
`MOCK DOBAVLJAC DOO`). The gate verifies arithmetic, not name transcription. Field-level
OCR confidence is the next step, not a claim we make now.

The 34 unit tests run without a model or network; the Tesseract-backed ones skip with a
named reason when the binary is absent:

```bash
python3 -m unittest discover -s tests -v   # 34 tests
```

They cover: the three-decimal total, a VAT row carrying its rate, a totals-only document, a control whose total does not add up, verified invoice, line-total mismatch → `unverified`, missing totals →
computed, fenced JSON, unparseable output → fail closed, inspection with/without masks,
the offline OCR adapter with supplier rules, and the intake preflight.

## Evidence gate

| Flow | Check | On failure |
|---|---|---|
| Invoice | each `qty × unit_price == line_total`; `net == Σ lines`; `vat == 17%`; `total == net + vat` | `unverified` + exact problem list |
| Missing totals | recompute from lines | fill fields, set `computed_totals: true` |
| Part inspection | segmentation masks present | `unverified`; never invent damage |

`/api/evidence/{id}?k=...` returns the stored record: image SHA-256, source (`meta`/`local`),
extracted payload, problems and verdict. The `k` token is returned by the extraction call;
without it the endpoint returns 404, so evidence IDs cannot be enumerated.

## Part inspection — partial

`/api/inspect` calls the Meta segmentation adapter when `META_API_KEY` and
`META_MODEL_SAM` are set. Without SAM it returns **`unverified` with 0 masks** rather
than a fabricated result. The local fallback does not pretend to segment. This is
deliberate: inspection is the flow where a false positive is expensive.

## Install

```bash
pip install 'gamai-invoice-evidence[api]'   # 0.8.6 on PyPI, MIT
floorcopilot --version
```

For a checkout instead of the package:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
cp .env.example .env          # LOCAL_VISION_URL points at Ollama/vLLM
FLOOR_API_KEY=$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))') \
  uvicorn app:app --host 127.0.0.1 --port 8017
```

Open `http://127.0.0.1:8017`, upload a photo, read the verdict and the evidence link.

Local vision (OpenAI-compatible endpoint):

```bash
LOCAL_VISION_URL=http://127.0.0.1:11434/v1
LOCAL_VISION_MODEL=qwen3-vl:8b     # or qwen2.5vl:7b
LOCAL_CHAT_MODEL=qwen2.5:3b
```

Meta adapter (ids and base URL are supplied at kickoff; defaults below are placeholders
until confirmed):

```bash
META_API_KEY=...
META_BASE_URL=https://api.meta.ai
META_MODEL_MUSE=...
META_MODEL_SAM=...
```

## Architecture

```
photo ─► FastAPI ─► meta_adapter.vision ─► invoice_extract
                         │                      │
                         │                      ├─ Decimal arithmetic + 17% VAT
                         │                      └─ evidence.add(hash, payload, verdict)
                         └─ Meta Muse / local qwen-vl
                                               │
                        GET /api/evidence/{id} ┘
```

## API

| endpoint | purpose |
|---|---|
| `GET /` | single-page UI |
| `GET /health` | adapter configuration (no secrets) |
| `POST /api/invoice` | multipart image → extraction + verdict |
| `POST /api/inspect` | multipart image → masks (SAM) or fail closed |
| `GET /api/evidence/{id}` | stored evidence record |

Upload cap is 10 MB. Model/network errors return 502, never a fake `verified`.

Every `/api/*` route requires an API key. Set `FLOOR_API_KEY` (or `GAMA_API_KEY`) before
starting the service and send `X-API-Key: <key>` or `Authorization: Bearer <key>`; without a
configured key the routes answer **503** instead of serving an open API. `/health` and
`/verify` stay public. `/api/*` is also limited to 30 requests per minute per IP
(`FLOOR_RATE_LIMIT`), returning 429 with `Retry-After`.

## Not implemented (so we do not claim it)

- Operator Q&A over stock/prices — designed, not built.
- PDF input — photos only.
- Field-level bounding boxes / OCR confidence.
- Multi-tenant storage.
- A shared/distributed rate limit: the limiter is in-memory, per process (fine for one worker,
  not for a fleet behind a load balancer).
- TLS: terminate it in a reverse proxy; the token in the `/verify` URL must not travel over plain
  HTTP outside localhost.
- Encrypted storage at rest and backup automation.

## Repo layout

```
app.py               FastAPI + upload endpoints
meta_adapter.py      Meta Muse/SAM client + local vision fallback
invoice_extract.py   schema, Decimal math, VAT, evidence
inspect_part.py      SAM masks → report (fail closed)
evidence.py          SQLite evidence store
web/index.html       single page UI
samples/             synthetic invoice and part images
tests/               evidence-gate tests (no model)
tools/batch_extract.py  folder of PDFs → CSV + JSONL + summary, through the offline reader
```


## Mail intake (2026-12-05)

Invoices arrive by email, so the tool can read them from one IMAP folder:

```bash
FLOOR_MAIL_PASSWORD=... floorcopilot mail --host imap.gmail.com --user fakture@firma.ba \
    --out inbox --allow-from dobavljac.ba --then-batch --batch-out out/mail
```

The folder is opened **read-only** (nothing is marked read), only PDF/PNG/JPEG attachments up to 10 MB are
saved, the message body is ignored, links are never opened, and **nothing is ever answered**. Saved files are
named after their SHA-256, so the same delivery twice cannot become two records, and the batch then sees one
folder. The password comes from the environment because `argv` is visible in `ps`.


## Measured field accuracy (2026-12-05)

`verified` proves the arithmetic, not the transcription. Twenty real invoices were typed by hand from the printed
page (independent of this code) and compared field by field with `tools/field_accuracy.py`:

| field | accuracy | note |
|---|---|---|
| total / net | 88 % | a missing totals block is not counted as a match |
| VAT | 94 % | 0 % on an export invoice is an amount, not a missing value |
| currency | 85 % | |
| date | 85 % | 'Datum izdavanja', 'Date paid August 19, 2026' and a proforma's 'Od … do …' are all read |
| invoice number | 82 % | read from a label or from the title ("RAČUN-OTPREMNICA 211-21") |
| supplier | 75 % | as shipped; 100 % with `company.json` and `--direction`; 40 % without the list, because a purchase invoice prints us as prominently as the seller |
| doc_type | 65 % | a proforma is its own type here; the remaining misses are the export invoices |

Overall **82.4 % of 148 fields as shipped**; 85.8 % when the direction is known per document (78.1 % incoming, 91.7 % outgoing). The higher figure needs a person to say which side each document is, which the tool cannot know on its own. Reproduce with `python3 tools/field_accuracy.py --truth <file> --batch <out>`; the
truth file is not shipped, because a sample typed from the parser's own output would prove nothing.


## Separating the seller from the buyer (2026-12-05)

A purchase invoice prints our own company as prominently as the supplier. Give the tool the list of your own
names and tell it which side it is reading:

```bash
echo '{"names": ["Gama Trade d.o.o.", "GAMATRADE"], "pib": ["4209066420001"]}' > company.json
floorcopilot batch ulaz/ --out izlaz --direction incoming --pdf --store
```

- `incoming` — we are the buyer; the supplier is the other party on the page.
- `outgoing` — we are the seller; the supplier is us.
- `auto` (default) — no list, no direction: the old row heuristic, and the weakest column (40 %).

The names can also come from `FLOOR_OWN_NAMES` (comma separated), so a pilot host needs no file in the working
directory. Measured on the twenty hand-typed invoices: with the direction known, the supplier field goes from
8/20 to 12/20 on the text-layer documents; without it, nothing improves and the code is not used.

## Watch mode (2026-12-06)

A firm that will not run a batch by hand drops documents into a folder:

```bash
floorcopilot watch ulaz/ --out izlaz --direction incoming --once    # cron, one pass
floorcopilot watch ulaz/ --out izlaz --direction incoming           # daemon, every 5 s
floorcopilot watch --out izlaz --status                             # what has been read so far
```

`inbox.csv` and `inbox.jsonl` are appended, never rewritten, and `watch-state.json` remembers each name with its
size and mtime, so the same file is not read twice and a restart continues. A file whose mtime is younger than
`--min-age` (2 s) waits until the copier has finished. The same invoice arriving under a second name is flagged
`duplicate` with `duplicate_of` naming the first file, because the check is the stored SHA-256, not the name.
Documents still go through `batch_extract.process_file`, so the CSV and the verdicts are the batch ones.

## Privacy

The public repo and samples contain no customer names, internal hosts, credentials or
proprietary data. Samples are synthetic. The app runs on your own network; when a local
vision endpoint is configured, invoice images do not leave it.

## License

MIT — see `LICENSE`.

## Production hardening

- `/api/*` requires `FLOOR_API_KEY` (or `GAMA_API_KEY`) and fails closed with 503 when no key is
  configured. Send `X-API-Key` or `Authorization: Bearer`. Wrong or missing keys get 401.
- `/api/*` allows 30 requests per minute per IP (`FLOOR_RATE_LIMIT`; `0` disables), 429 with
  `Retry-After` when exceeded.
- Docker binds `127.0.0.1:8017` inside the container. `-p 8017:8017` does not reach it; that is
  deliberate. To publish the API, override the command with `--host 0.0.0.0` **and** put TLS plus
  an authenticating reverse proxy in front, with `FLOOR_API_KEY` set and a volume for `/app/db`.
- Token links expire (`FLOOR_TOKEN_DAYS`, default 365). `/verify` returns 410 for an expired token
  and never prints the full token; the QR on the paper still carries it.
- `/verify` and its JSON twin send `Cache-Control: no-store`, `Pragma: no-cache`,
  `Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff`.
- At startup the app warns when `EVIDENCE_DB` is group/world-readable. It holds plaintext tokens:
  `chmod 600` the file and `chmod 700` its directory.
- Uploads are read in 1 MiB chunks and rejected as soon as they cross the 10 MiB limit,
  so an oversized body is never buffered whole before the check.
- Error responses return only the exception class. Set `FLOOR_DEBUG=1` to include a
  300-character detail while debugging; production should leave it unset.
- `/api/evidence/{id}` still requires the per-record token (`?k=`), so evidence IDs cannot
  be enumerated.

## Case study (synthetic gate benchmark)

[`case-study/RESULTS.md`](case-study/RESULTS.md) runs **100 synthetic OCR payloads** through the real arithmetic gate:

- 40/40 valid invoices verified
- 30/30 arithmetic errors marked unverified (**0 false verifications**)
- 10/10 missing totals recomputed
- 10/10 OCR-name mismatches marked unverified (supplier master-data check, threshold 0.90)
- 10/10 unparseable outputs unverified

This is a reproducible regression test, **not** a real-invoice field study. In the batch path (`tools/batch_extract.py`) the supplier check reports `unchecked` unless a
`suppliers.json` is supplied, so a real run says so instead of pretending the name was verified. Real invoices require anonymization and a separate OCR evaluation. Run: `python case-study/gate_benchmark.py`.

A second case study runs **real Tesseract OCR** on 15 GAMA-style synthetic invoices: [`case-study/realistic/RESULTS_TESSERACT.md`](case-study/realistic/RESULTS_TESSERACT.md) — 8/8 valid verified, 4/4 arithmetic errors caught, **0 false verifications**, 15/15 invoice numbers exact, 26/26 item lines exact. Still synthetic; real anonymized invoices are the next step.

## Real invoices (private pilot)

A private pilot was executed on real invoices. Source files, per-invoice results and aggregate metrics are **not published**. Only the methodology/reproducer is public. Synthetic case studies remain available.

## Offline intake, supplier rules, export (2026-11-30)

The pipeline no longer needs an API key to produce a verdict:

```bash
tesseract --version                              # the only external dependency on this path
python3 -c "import invoice_extract; \
  print(invoice_extract.extract_ocr('scan.png', rules=__import__('json').load(open('supplier_rules.json'))))"
python3 export.py --out out/invoices.csv --receipt out/receipt.json     # CSV for the bookkeeper
python3 export.py --verify --receipt out/receipt.json                    # chain intact?
python3 tools/measure_real.py --scans out/scans --truth out/truth.csv    # the pilot number
python3 tools/measure_pdf.py --dir out/pdfs --via auto                   # real PDFs: columns first, OCR last
```

- `ocr_adapter.py` — Tesseract plus a narrow parser for this layout; anything unreadable is `null`, never `0`.
- `supplier_rules.py` — currency whitelist, invoice-age window, total limit, required fields; each refusal carries a
  code (`E_CURRENCY_NOT_ALLOWED`, `E_DATE_TOO_OLD`, `E_TOTAL_OVER_LIMIT`, …). A rule file without a section behaves
  exactly as before.
- `export.py` — CSV plus a hash-chained receipt; `--verify` re-walks the chain.
- `tools/measure_real.py` — the number that decides the pilot: **false verifications** and **false refusals per ten
  clean invoices**, with every refusal code printed.

Measured today on the repository's own synthetic scans (11 clean, 4 planted defects): **0 false verifications, 4
defects caught, 0 false refusals, 3.0 s per invoice**. That is a regression check, not the pilot: the pilot needs
real scans.

## Real scans (2026-12-06)

The pilot input was a random sample of **50 scanned PDFs** taken from the `info@gamatrade.ba` mailbox (166 attachments
with no text layer, sampled with a fixed seed), not hand-picked files:

| | before | after |
|---|---:|---:|
| verified | **0/50** | **23/50** |
| no totals block | 50/50 | 0/50 |
| seconds per document | 19.7 | 14.3 |

The cause was not the engine — Tesseract read these pages fine. Three defects were ours: the crop started at 66 % of
the page while the totals sit at 39–57 %, the label list only knew `Neto`/`Ukupno` and these print
`Osnovica`/`Za naplatu`, and a document with VAT 0.00 and total equal to net was treated as a 17 % invoice missing a
line instead of a 0 % document. Tesseract also fought its own thread pool: 84 s for an image that takes 3.3 s with
`OMP_THREAD_LIMIT=1`.

**All 50 of that sample are offers, not invoices**, so this says the reader now handles a real scanned page; it does
not say a scanned invoice can be booked without a person. The remaining 27 refuse themselves with a stated reason
(14 print several VAT rates, the rest do not add up), which is the behaviour to want. The sample, the commands and the
per-defect evidence are in `docs/SCANS.md`; re-run with `python3 tools/batch_extract.py <folder> --out out/scan50`.

## Batch mode (2026-12-04, extended 2026-12-05)

A folder of PDFs in, one CSV a bookkeeper can open plus the record that backs it:

```bash
python3 tools/batch_extract.py /root/work/invoices_real --out out/batch --store
# 60 files: 44 verified, 16 unverified, 15 without a totals block, 0 errors,
#           45 with items (43 reconciled), 10 bookable, 260s
```

**`verified` is not `bookable`.** On this corpus 44 rows reconcile, but only 10 may be posted: the rest are
proformas, delivery notes and duplicates that would double-count if imported. `bookable` is the flag to read
before anything enters the books, and the monthly report sums only those rows.

Numbers move with the host: the same corpus produced 42 verified while three OCR runs shared the CPU, and a
tesseract timeout is now `unverified` with `ocr: timed out` rather than `error`, because a busy machine is not a
broken document. On a quiet 8-vCPU host the run takes 225 s; the extra minute over the text-only pass is the
layout rebuild that gives scanned invoices their line items.

Every file goes through the offline reader (`ocr_adapter.extract_any()`: the PDF's own text layer first, plain
text second, OCR of the page last, and a targeted totals pass for scans) and then the unchanged
`invoice_extract.gate`. No API key and no vision model are needed. The command writes:

- `out.csv` — one row per line item, so description, quantity, unit price and line total land where a bookkeeper
  works. A document with no line items still gets one header row; an unreadable file gets one row with
  `verdict=error`.
- `out.jsonl` — one object per file: the gate's full result, the source used, problems, SHA-256 and, with
  `--store`, the `/verify` token.
- `summary.json` — counts, elapsed seconds, the SHA-256 of every input and, with `--store`, how many files were
  already known from an earlier run.

Columns: `file, doc_type, supplier, invoice_no, duplicate_of, date, currency, iban, iban_ok` are the header;
`line_desc, qty, unit_price, line_total` the item; `net, vat_rate, vat_rate_source, vat, total` the money. The rate
is the one the document prints (`0.00`, `0.17`, `0.19`…); 17 % is used only when no rate is printed, and
`vat_rate_source` says which of the two happened. `verdict` is `verified`, `unverified` or `error`; `problems` is
the semicolon-joined reason. Money cells stay empty when the document printed no totals block — a delivery note is
not a zero-euro invoice.

`doc_type` names what arrived: `invoice`, `delivery_note`, `offer`, `statement`, `receipt` or `unknown`, decided
from printed keywords plus a totals block (line items rescue an invoice whose totals are computable). A ledger
printout is reported as `not an invoice (statement)`, not as a failed invoice.

Two ways to prove it still works:

```bash
python3 tools/selftest.py --files 3     # batch -> CSV -> XML -> HTML/PDF -> /verify -> chain, 13 checks
python3 tools/measure_real.py /root/work/invoices_real --json-out before.json
python3 tools/corpus_diff.py --before before.json --after after.json   # names every file that moved
```

Exit codes: `0` at least one verified and no read errors, `1` a file could not be read (or the folder was empty),
`2` nothing verified. The gate and the "if it does not add up it is unverified" rule are untouched.

[![CI](https://github.com/renatoschust-dot/floor-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/renatoschust-dot/floor-copilot/actions/workflows/ci.yml)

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

## Run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # point LOCAL_VISION_URL at Ollama/vLLM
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

## Not implemented (so we do not claim it)

- Operator Q&A over stock/prices — designed, not built.
- PDF input — photos only.
- Field-level bounding boxes / OCR confidence.
- Auth, multi-tenant storage, production rate limits.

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

## Privacy

The public repo and samples contain no customer names, internal hosts, credentials or
proprietary data. Samples are synthetic. The app runs on your own network; when a local
vision endpoint is configured, invoice images do not leave it.

## License

MIT — see `LICENSE`.

## Production hardening

- `/api/invoice` and `/api/inspect` accept an optional `X-API-Key` gate. Set
  `FLOOR_API_KEY` in the deployment to require it (the public demo can stay open only
  while it is intentionally unset).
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

## Batch mode (2026-12-04)

A folder of PDFs in, one CSV a bookkeeper can open plus the record that backs it:

```bash
python3 tools/batch_extract.py /root/work/invoices_real --out out/batch
# 60 files: 35 verified, 25 unverified, 24 without a totals block, 0 errors, 211.62s -> out/batch/out.csv
```

Every file goes through the offline reader that until now nothing called: `ocr_adapter.extract_any()` (the PDF's
own text layer first, plain text second, OCR of the first page last) and then the unchanged `invoice_extract.gate`.
No API key, no vision model, no new dependency. The command writes:

- `out.csv` — **one row per line item**, so description, quantity, unit price and line total leave the evidence
  payload and land where a bookkeeper works. An invoice whose layout yields no line items still gets one row with
  the header fields and the verdict; a document that cannot be read gets one row with `verdict=error`.
- `out.jsonl` — one JSON object per file: the gate's full result, the source used (`pdf-columns`, `pdf-text`,
  `ocr`, `no-totals`), problems and SHA-256.
- `summary.json` — file count, `verified`, `unverified`, `no_totals`, `errors`, elapsed seconds and the SHA-256 of
  every input file.

Columns: `file, supplier, invoice_no, date, currency` are the header; `line_desc, qty, unit_price, line_total` are
the item; `net, vat_rate, vat, total` are the money (17% is the only rate the gate applies, printed as `0.17`);
`verdict` is `verified`, `unverified` or `error`; `problems` is the semicolon-joined reason, so an `unverified` row
says why. When the document printed no totals block, the money cells stay empty rather than showing the gate's
derived `0.00` — a delivery note is not a zero-euro invoice.

Exit codes: `0` at least one verified and no read errors, `1` a file could not be read (or the folder was empty),
`2` nothing verified. The gate and the "if it does not add up it is unverified" rule are untouched.

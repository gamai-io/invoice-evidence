# Reading a real scanned page

This is the method behind the scan numbers in the README, so anyone can re-run them.

## The sample

The mailbox `info@gamatrade.ba` held 2.54 GB of mail on 2026-12-05. Attachments were walked with
`mailbox.mbox` (Thunderbird stores each IMAP folder as mbox), keeping only `application/pdf`,
`image/jpeg` and `image/png` between 40 KB and 12 MB:

```python
extracted = 200          # PDF/image attachments written to disk
no_text_layer = 166      # of those, pages where pdftotext returns under 40 characters
sample = 50              # random.sample(no_text_layer, 50) with seed 20261205
```

Nothing was hand-picked: the seed is fixed so the same 50 files come back.

## The run

```bash
python3 tools/batch_extract.py /path/to/sample --out out/scan50
# before 2026-12-06: 50 files: 0 verified, 50 unverified, 986.11s
# after  2026-12-06: 50 files: 23 verified, 27 unverified, 713.83s
```

Each run records `out.jsonl` (one row per document with `problems`), `out.csv` (one row per line
item) and `summary.json`. The evidence for the numbers above is those three files; they contain real
supplier and bank data, so they are not in this repository.

## Why it was 0 of 50

Three defects, each measured separately, none of them in the OCR engine:

| defect | evidence |
|---|---|
| crop started at 66 % of the page height; the totals block sits at 39–57 % | positions measured on all 20 files of the first sample: 20/20 outside the crop |
| label list knew `Neto`/`Ukupno`; the documents print `Osnovica`/`Za naplatu` | Tesseract read the block 20/20 at 300 dpi, the row matcher found nothing |
| a 0 % document (VAT 0.00, total = net) was read as a 17 % invoice missing a line | the arithmetic gate refused it with `vat 0.00 != 17 % of …` |
| Tesseract thread pool | same image: 84 s multi-thread, 3.3 s with `OMP_THREAD_LIMIT=1` |

`tests/test_scan_labels.py` pins the label set and the zero-rate rule; the crop band and the thread
limit are constants with the measurement written next to them in `totals_ocr.py`.

## What the number does not say

All 50 sampled files are **offers** (`doc_type = offer`) from the same supplier family. The result
says the reader now handles a real scanned page; it does not say a scanned invoice can be booked
without a person. A scan is read, shown, and left for confirmation; only a PDF with a text layer is
booked automatically.

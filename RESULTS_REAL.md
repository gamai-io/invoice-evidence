# Real invoices from the owner's mailbox — first pass, and it fails honestly

Data was collected read-only from the owner's own mailbox because the ERP host was offline
(`Connection refused` at the time). The collector is a local script, not shipped here:
it selects the mailbox in `readonly` mode (nothing is marked as read), keeps attachments ≥ 50 KB, and writes a
manifest so the owner can see exactly what was taken.

| | |
|---|---:|
| messages touched | 105 |
| attachments saved | 157 (90 PDF, 36 JPG, 31 PNG) |
| location | a private directory on the operator's machine (mode 700, not in this repository) |
| subjects with "racun" | 124 |

## Pilot on the PDFs that carry a text layer

Ground truth comes from the PDF's own text (`pdftotext`), which the OCR cannot see. The page is rasterised at
200 dpi and pushed through the product path (Tesseract → parser → arithmetic gate → supplier rules). Twelve PDFs
were tried; nine had a text layer and a readable total.

Round 2 (after the five fixes below) was run on 13 PDFs with a text layer and still verified **0**: the blockers
moved from "the parser knows one layout" to three concrete ones. The table below is the first pass.

| arm | verified | false verifications | false refusals | per 10 clean | s/invoice |
|---|---:|---:|---:|---:|---:|
| Tesseract + narrow parser | **0** | 0 | **9** | **10.0** | 4.5 |
| local vision model (qwen2.5vl:7b) | — | — | — | — | timed out at 180 s/page |

**Pilot criterion fails.** Every one of the nine was refused. The reasons are specific and correct for the gate as
written: `no items and incomplete totals` (8) — the parser finds the total but not net/VAT, because real supplier
layouts label them differently ("Ukupan iznos", "Za uplatu", supplier-specific wording); `E_CURRENCY_NOT_ALLOWED`
(8) — the currency token is not on the page in the form the regex expects.

## What the second pass fixed (2026-11-30, commit 22be6d5)

1. **`840.00` was read as 84000** — `bhs()` only knew the BHS comma convention. It now handles dot decimals, comma
   decimals, and a three-digit group separator, which the real invoices mix in one document.
2. **Labels from the real corpus**: `IZNOS BEZ PDV` (101 of 90 PDFs), `Ukupan iznos`, `Za platiti`, `PDV 17%`,
   `Osnovica`, `NETO CIJENA` — counted, not guessed.
3. **Currency as printed**: `Valuta računa: EUR` and a bare `KM` are both read now.
4. **The PDF's own text layer is used first** (`pdftotext`), with OCR as fallback — exact where the layer exists,
   and cheaper.
5. **The arithmetic gate accepts a totals-only document** when net + VAT equals the total (`coverage:
   totals-only`) instead of refusing every invoice without parsed line items.

## Round 3: the column parser (commit pending)

`pdf_columns.py` reads `pdftotext -bbox-layout`, groups words into rows, finds the amount column by where most money
words start, and pairs a label with the number **on its own row**. Where the plain text layer loses the columns, this
one does not:

| invoice | before | after |
|---|---|---|
| `1598_Gama_Ra_un_22-3000-000340` | `total 840` (net mistaken for total, VAT missed) | **net 840.00 + VAT 142.80 = 982.80**, which is the document's "Za platiti 982.83" (rounding) |

Because labels are not stable across suppliers ("Ukupno" is the net on one invoice and the total on another), the
parser collects candidates per label and then chooses the triple that satisfies **net + VAT = total** — an identity
the document itself must obey.

## Why it still fails on these files

| blocker | example |
|---|---|
| multi-column text layer: the label and its amount are on different lines, and the first number after the label belongs to another column | `PDV %` then item rows, so `vat` picked `2,80` from a line instead of `142,80` |
| three-decimal totals (`982.830`) are ambiguous with a thousands separator, and the OCR noise makes it worse | `Za platiti KM 982.830` |
| a few PDFs make `pdftoppm` produce no page (encrypted or vector-only), so the OCR fallback has nothing to read | one of the 30 tried |

**The corpus is also the wrong shape for a first pass.** A second sweep collected 115 more PDFs; of the 60 tried, 22
had a text layer and a readable total, and most of the rest are **delivery notes, contracts and GAMA's own outgoing
invoices** — documents that carry no VAT line at all, so the invoice gate refuses them by design. A pilot needs
incoming supplier invoices with a VAT line, and the mailbox has a mixed pile.

## What this means

1. **The synthetic case study number does not transfer.** 15/15 on GAMA-style documents, 0/9 verified on real
   supplier invoices. That is the difference between a layout the parser was written for and the layouts that exist.
2. **The totals-only gate path helped but was not enough.** When items are absent the gate now accepts a document
   whose net + VAT equals the total (labelled `coverage: totals-only`) instead of refusing it outright — but on
   these nine the parser cannot even find net and VAT, so the path does not trigger.
3. **The local vision model is not usable on this host.** 180 s/page timeout with `qwen2.5vl:7b`; a page through an
   API would work, at a cost per invoice, and needs an API path the product does not use yet.

## What the next iteration must do, in order

1. **Supplier templates**: the 90 PDFs now on disk are enough to build 5–8 layout templates (label positions and
   synonyms) and measure again. That is the cheapest path to a real number.
2. **Label synonyms in the parser**: `Iznos`, `Osnovica`, `Ukupan iznos`, `Za uplatu`, `PDV 17%`, plus the
   supplier's currency token as printed (`KM`, `BAM`, `EUR`).
3. Only then re-run this pilot and put a number in the one-pager. Until then the README's measurement stays marked
   as synthetic.

## Honesty notes

- The mailbox scan was read-only and local; no message was modified, moved or marked read.
- Amounts in `pdf_pilot.json` are rounded to whole units on purpose.
- Three of twelve PDFs had no text layer, so they have no ground truth and are excluded, not failed.

## Third pass: the three blockers, reproduced and fixed (2026-12-03)

The real PDFs stay private, so the fixes were measured on a synthetic corpus that reproduces each documented
blocker exactly (same labels, same column layout, same numbers). Six documents, including a control whose total
does not add up:

| case | before | after |
|---|---|---|
| label + amount on one row, two decimals | verified | verified |
| three-decimal total (`982.830`) | refused (982.83 != 982.80, exact comparison) | **verified** - the identity picks the reading |
| no net label: `Ukupan iznos` is the net, `Ukupno` the total | refused | **verified** |
| VAT row carrying the rate (`PDV 17%  142,80`) | never read at all (the `%` guard skipped the row) | **verified** |
| totals only, no line items (`Osnovica`/`PDV`/`Ukupno sa PDV`) | refused | **verified** |
| **control**: total that does not add up | refused | **refused** (unchanged) |

Five of six verify, and the one refusal is the control that must stay refused. The three fixes:

1. **Totals-only no longer compares the printed net with `sum(lines)` = 0.00.** That check ran even when there
   were no line items, so every document that reached the totals-only path was refused by a comparison against
   zero. It now runs only when items exist.
2. **Printed rounding is tolerated to 0.05** on VAT and total, the same tolerance the totals-only identity already
   used. A document printing three decimals can never equal a two-decimal expectation exactly; one cent of VAT
   at any plausible amount is far above this, so a wrong invoice still fails.
3. **`PDV 17%  142,80` is read.** The VAT rule skipped any row containing a percent sign - meant for a header
   (`PDV %`), which carries no money token anyway, so the guard only rejected real VAT lines.

Also in this pass: `rasterise()` tries `pdftocairo` when `pdftoppm` yields no page (the encrypted/vector-only
case) and reports both tools by name instead of a bare "produced no page"; a three-decimal token now yields both
readings and the arithmetic identity decides, instead of a layout heuristic committing to one.

**What this does not do:** it does not make the real-corpus number better. Those nine PDFs are not on this host,
and the fixes are measured on synthetic reproductions of their documented failures. The pilot criterion is still
unmet until the same run happens on the private corpus.

## Fourth pass — measured on the real corpus, not on a reproduction (2026-12-04)

The sixty real PDFs were run end to end on this host: `pdftotext -bbox-layout` → column parser → arithmetic gate.
No document was edited, and the numbers below are the ones the code produced.

| | count |
|---|---:|
| PDFs in the corpus | 60 |
| delivery notes / documents with no VAT line (out of scope by design) | 20 |
| invoices with a VAT line and a totals block | **35** |
| **verified** (net + VAT + total reconcile at 17 %) | **35 (all of them)** |
| documents with "PDV" in the text but no totals block (delivery notes, handwritten list, a page carrying several invoices) | 5, reported as `no-totals` |

Five fixes produced that number, each found by a real document:

1. **Label overlap.** "Ukupan iznos bez PDV" matched the net, VAT *and* total label sets at once, so the net row
   polluted the other two candidate lists and the identity picked `60 + 60 = 60`. A row is now one kind of line,
   decided in the order net → total ("sa PDV") → VAT. One invoice went from a wrong triple to the right one.
2. **Derived triple.** Many layouts print the VAT and the total but no net label. When the identity search finds
   no triple, the parser now tries `net = total - vat` and keeps the candidate where `vat ≈ 17 % × net`; the gate
   then applies the same identity again. This is what moved 20 → 26.
3. **Four-decimal amounts.** Serbian/Bosnian ERP exports print `165.0000` / `28.0500`; the money pattern accepted
   only two or three decimals, so eleven invoices looked like they had no totals. 26 → 31.
4. **Malformed thousands separators.** `2,500,00` (two commas) is now read as 2500.00.

**The fifth fix (same day):** a four-digit decimal tail was read by dropping the separator (`503.3700` became
5033700), and `2,961.0000` was read correctly only by accident of the branch order. `_value` now treats a tail of
2-4 digits with a short integer part as decimals. That moved 31 -> 35, and with the new `no-totals` reason the five
remaining files are correctly classified as not being invoices rather than as parser failures.

**What this number is and is not.** It is an internal-consistency result on the owner's own supplier invoices: the
gate confirms that the printed net, VAT and total add up. It is not a ground-truth transcription score - nobody
has typed these invoices by hand to compare field by field - and it is not a claim that the OCR path works, since
these documents have a text layer.

## Scanned documents (image-only PDFs) — measured, 2026-12-04

Sixteen of the sixty PDFs have no text layer. They were rasterised (`pdftoppm`, then `pdftocairo`) and read with
Tesseract 5.3.4 (`--psm 6 tsv`), whose word boxes now go through the **same** column parser and arithmetic identity
as born-digital invoices (`ocr_columns.py`).

| result | count |
|---|---:|
| scanned documents that are not invoices (delivery notes, a ledger card, a page at an angle) | 15 |
| scanned documents with a totals block | 1 |
| of those, verified | **0** — OCR misread the geometry and the gate refused it |

That **0 is the correct outcome, not a failure of the gate**: the only scanned invoice in the corpus came out with
scattered words and misread dates (`13,02.2024`, "Strana 2 od 1"), so no triple satisfied `net + vat = total`. A
gate that verified it would be worse than one that refuses. Improving it needs a better scan (straight, 300 dpi) or
a layout model, and neither is a parsing rule.

Time per page: **6.3 s** (rasterise + Tesseract + parse), measured over the sixteen.

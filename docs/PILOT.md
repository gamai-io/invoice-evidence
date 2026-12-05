# Pilot runbook — 50 invoices in, one folder out

Za onoga ko vodi pilot. Nijedan korak ne traži moju prisutnost.

## 0. Šta nam treba od firme

- 50 ulaznih faktura kao PDF (skenovi su dozvoljeni; PDF sa tekstualnim slojem daje bolji rezultat).
- Opciono: spisak dobavljača — bez njega se ime dobavljača ne provjerava i to piše u izlazu.
- **Ne treba:** pristup ERP-u, lozinke, podaci o kupcima. Fakture mogu ići bez imena klijenata.

## 1. Instalacija (jednom)

```bash
pip install 'gamai-invoice-evidence[api]'
# ili
docker build -t floor-copilot .
```

Na Linuxu trebaju `poppler-utils` (render PDF-a) i `tesseract-ocr` + `tesseract-ocr-bos` (OCR skenova):

```bash
sudo apt-get install -y poppler-utils tesseract-ocr tesseract-ocr-bos
```

## 2. Obrada foldera

```bash
# company.json: nasa imena, da se dobavljac ne zamijeni s nama
echo '{"names": ["Firma d.o.o."], "pib": ["4200000000000"]}' > company.json

floorcopilot batch /putanja/do/faktura --out out/pilot --pdf --store --direction incoming
```

`--direction incoming` znači da obrađujemo **ulazne** fakture (mi smo kupac), pa je dobavljač
uvijek druga strana na dokumentu. Bez toga alat pogađa i često uzme nas kao dobavljača.

- `--store` upisuje dokaz po fajlu (SHA-256 + token za `/verify`) — bez toga nema QR-a ni provjere.
- `--pdf` pravi i PDF izvještaj, ne samo HTML.
- Trajanje: ~3 s po PDF-u sa tekstom, 5–15 s po skenu na 8 vCPU.

Izlaz:

```
out/pilot/out.csv          # jedan red po stavci: dobavljač, broj, IBAN, stavke, neto/PDV/total, verdict, problemi
out/pilot/out.jsonl        # isti podaci + puni rezultat gate-a + SHA-256 + token
out/pilot/out.xml          # za uvoz
out/pilot/summary.json     # brojevi: verified/unverified/no_totals/errors, vrijeme, SHA-256 svakog ulaza
out/pilot/izvjestaj-YYYY-MM.html/.pdf
```

## 3. Kako se čita izlaz

| verdict | znači |
|---|---|
| `verified` | brojevi se slažu (neto + PDV = total) i nema drugih problema |
| `unverified` | **nije greška** — dokument je pročitan, ali nešto ne štima; `problems` kaže šta |
| `error` | fajl se nije mogao pročitati (npr. nije PDF/slika) |

Najčešći `problems`:

- `no items and incomplete totals` — nema totals bloka (otpremnica, kartica, ponuda)
- `not an invoice (statement)` — dokument nije faktura; to je tačan ishod
- `total X != Y` — aritmetika se ne slaže; **ne knjižiti bez provjere**
- `IBAN ... fails mod-97` — pogrešan račun
- `duplicate` — isti račun već postoji (isti dobavljač + broj ili isti fajl)
- `ocr: timed out` — mašina je bila zauzeta; ponoviti na mirnijoj

## 4. Provjera jednog dokumenta

```bash
floorcopilot report out/pilot --pdf      # izvještaj sa QR kodom po fakturi
floorcopilot qr --token <token> --out kod.png   # QR koji vodi na /verify?id=<token>
```

`/verify` stranica pokazuje: status, dobavljača, broj, datum, neto/PDV/total, SHA-256, tip dokumenta, IBAN i listu problema. Isti podaci kao JSON: `/verify/<token>.json`.

## 5. Šta vraćamo nakon pilota

1. `out.csv`, `out.xml`, `out/pilot/izvjestaj-*.pdf`
2. Kratak nalaz: koliko faktura stroj riješi sam, koliko traži čovjeka i zašto (po tipu problema)
3. Ako stroj riješi **manje od 60 %** faktura — to piše u nalazu i pretplatu ne preporučujemo.

## 6. Kako provjeriti da je izlaz vjerodostojan

```bash
python3 tools/selftest.py --files 3          # 13 provjera cijelog lanca
sha256sum out/pilot/out.csv                  # uporediti sa summary.json
```

Svaki red u CSV-u ima SHA-256 ulaznog fajla; ako se on promijeni, izlaz više ne važi.

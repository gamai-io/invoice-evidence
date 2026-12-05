# Arhiva originala (RETENTION_V1)

Zakon o računovodstvu FBiH ("Službene novine FBiH" 15/21) čl. 48/49 traži da se knjigovodstvene isprave čuvaju
**10 godina**. SHA-256 dokazuje da je fajl isti; ne može vratiti fajl inspektoru. Zato `evidence.add()` sada
upisuje **originalne bajtove** u content-addressed arhivu i pamti **rok čuvanja**.

## Kako radi

```
FLOOR_ARCHIVE_DIR   # gdje su blobi; default: <mapa evidence baze>/blobs (db/evidence.sqlite3 -> db/blobs)
FLOOR_RETENTION_YEARS  # default 10; 0 znači "bez automatskog roka"
FLOOR_ARCHIVE=0     # isključi arhivu (demo/test); add() tada vraća archived=False
```

- `archive.put(data) -> sha256` — idempotentno: isti sadržaj je **jedan** fajl. Putanja `blobs/<sha[:2]>/<sha>`,
  fajl `0600`, direktoriji `0700`. Upis ide preko tmp fajla + `os.replace`, pa prekid ne ostavlja pola bloba.
- `archive.get(sha)` / `exists(sha)` / `size(sha)` / `purge(sha)`.
- `evidence.add(..., retain_years=None)` — `None` = `FLOOR_RETENTION_YEARS`, `0` = nikad ne ističe, `n` = `n`
  godina. Vraća `{"id", "token", "archived", "expires_at"}`; potpis je unazad kompatibilan (novi parametar je
  opcioni). Ako arhiva ne može da upiše, `add()` **pada** (fail closed) — bolje nego lažno "sačuvano".
- `evidence.get()` / `get_by_token()` vraćaju i `expires_at`, `purged_at`, `archived`.

## Purge (brisanje poslije roka)

```
python3 tools/purge.py --dry-run      # lista: id, sha, expires, MB; ništa ne briše
python3 tools/purge.py --yes          # briše blobove, ispiše broj i MB, provjeri lanac
```

`evidence.purge_expired(now=None, dry_run=False)` **ne briše red** — brisanje reda bi napravilo rupu i
`verify_chain` bi prijavio svaki kasniji red kao izmijenjen. Umjesto toga:

1. obriše blob (samo ako ga nijedan živi red sa istim SHA više ne treba — isti fajl može imati dva različita roka),
2. upiše `purged_at`,
3. zamijeni `payload` sa `{"purged": true}`.

Lanac ostaje `(True, None)`: hash se računa nad `chain_body` — tekstom koji je upisan pri prijemu — pa purge
nikada ne mijenja ono na šta se lanac obavezno vezao. `chain_body` je nova kolona; stara baza se migrira
`ALTER TABLE`-om i kolona se popuni postojećim `payload`-om.

## Uključivanje u batch i app

Ne treba mijenjati pozivaoce — svi već prosljeđuju bajtove:

- `tools/batch_extract.py` (`_store_evidence`) — `raw = Path(...).read_bytes()`, pa `evidence.add("invoice", raw, payload, ...)`
  (kroz `config.add_evidence`, koji samo dodaje `token_expires_at` u payload); arhiva radi automatski, rok je
  default (ili `FLOOR_RETENTION_YEARS`).
- `invoice_extract.record()` — `evidence.add("invoice", image, ...)` (takođe kroz `config.add_evidence`), `image`
  su bajtovi fajla.
- `app.py` ne zove `add()` direktno; ide kroz `invoice_extract`.

Za drugi rok po dokumentu proslijediti `retain_years=` direktno u `evidence.add(...)`. (`config.add_evidence`
trenutno prosljeđuje samo `source`, pa bi za tok kroz config trebalo dodati prosljeđivanje — to nije dio arhive.)

## Provjera

```
python3 -m pytest tests/test_archive.py tests/test_evidence_chain.py -q
```

Testovi pokrivaju: dedupe (2 ista fajla = 1 blob), permisije 0600/0700, `expires_at` (default/env/explicit/0),
dry-run bez brisanja, purge (blob ode, red ostaje, lanac OK, `get` = `{"purged": true}`), migraciju stare baze,
promjenu `FLOOR_ARCHIVE_DIR`.

## Šta još fali za punu zakonsku arhivu

Ovo sada čuva original i rok i ostavlja revizorski trag brisanja, ali nije WORM: disk na kojem živi `blobs/` se
može mijenjati, nema obaveznog backupa/off-site kopije, nema šifrovanja u mirovanju i nema nezavisnog dnevnika
ko je i kada pokrenuo purge (samo `purged_at` u redu). Za inspektora treba još: periodična provjera integriteta
(`verify_chain` + `archive.get(sha) == sha`), backup sa retention lock-om i zapis o purge događajima van same baze.

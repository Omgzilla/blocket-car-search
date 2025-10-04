Scrape Blocket Cars to CSV using blocket_api
===========================================

Collect car listings from Blocket (bilar) via the community `blocket_api`, enrich with trim/feature detection, and export a Swedish, analysis‑ready CSV. Optional JSONL of raw listings for auditing.

Install
- Python 3.9+
- `pip install -r requirements.txt`

Quick Start
- Example: Volvo V60 from 2016+, ≤ 220k SEK, all pages
  - `python blocket_cars.py --make volvo --models V60 --year-min 2016 --price-max 220000 --all --outfile output/v60.csv`
- Multiple models
  - `python blocket_cars.py --make volvo --model V40 --model "V40 Cross Country" --all --outfile output/v40s.csv`
- Title pattern (e.g., Summum in title)
  - `python blocket_cars.py --make volvo --models V70 --pattern Summum --all --outfile output/v70_summum.csv`

CLI Options (most used)
- `--make <brand>`: make; maps to Swedish canonical (e.g., volvo → Volvo)
- `--model` (repeatable) and/or `--models` (repeatable): model names; keep spaces for variants like `"V40 Cross Country"`
- `--year-min|--year-max`: mapped to modelYear
- `--price-min|--price-max`: price range
- `--mileage-min|--mileage-max`: milage range
- `--fuel <diesel|bensin|el|hybrid>`: mapped to Swedish values
- `--gearbox <automat|manuell>`
- `--region <Swedish name>`: e.g., `Stockholm`, `Skåne`, `Västra Götaland`, `Göteborg`
- `--chassi <kombi|suv|sedan|halvkombi|coupé|cab|familjebuss|yrkesfordon>`
- `--seller-type` (repeat): `Företag`/`Privat` (English synonyms accepted)
- `--drivetrain` (repeat): `2WD|4WD|AWD|FWD|RWD`
- `--ownership-type` (repeat): `Köpa|Leasing|Privatleasing`
- `--pattern` (repeat): case‑insensitive substring to match in title
- `--all`: fetch all pages (auto‑reads total page count); includes an early‑exit if the first page has no matches with your model/region/pattern filters
- `--outfile <path>` and optional `--jsonl <path>`
- `--debug`: print the selected API function, accepted params, final mapping, and manual search URL

CSV Output (Swedish, fixed order; features last)
- märke, modell, år, pris, valuta, miltal, bränsle, växellåda, drivning, färg, hästkrafter
- trim.detected, region, kommun, titel, publicerad (YYYY‑MM‑DD), url
- säljare.typ (Företag/Privat), säljare.namn
- features.detected, then one column per feature (Swedish labels, 1/0)

Detection & Enrichment
- Trim detection: make‑aware (e.g., Volvo R‑Design, Inscription, Momentum) plus generic patterns
- Feature detection: Bluetooth, Keyless, parkeringssensorer, backkamera, ACC/klimat (1/2 zon), VOC, dragkrok, taklucka, vinterhjul, skinnklädsel, BLIS, mm. (expandable in code)
- Drivning: outputs `AWD` if found; otherwise `2WD`
- Färg: prefers structured fields when available; falls back to text; case/diacritic insensitive; left blank if unknown
- Hästkrafter: parsed from text (e.g., “150 hk”, “190hp”) when present

Notes on blocket_api compatibility
- The community library varies. The adapter auto‑detects an entrypoint (`motor_search`, etc.) and remaps parameters. If it picks the wrong one, override with:
  - `BLOCKET_API_FUNC=blocket_api.api.search_listings python blocket_cars.py --make volvo --models V60`
- Use `--debug` to inspect the final mapping and the manual search URL.

Tips
- Quote models with spaces: `--models "V40 Cross Country"`
- For multiple models: `--model V40 --model "V40 Cross Country"` or `--models "V40,V40 Cross Country"`
- If exploring new filters, combine `--pattern`, `--region`, and ranges to keep result sets small.

Customize
- Extend trim patterns: edit `TRIMS_BY_MAKE`/`GENERIC_TRIMS` in `blocket_cars.py`
- Extend features and Swedish labels: edit `FEATURES` and `FEATURE_LABEL_SV`

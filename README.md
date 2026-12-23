# core-geocoder

Offline Pan-India administrative geocoder for **CoRE Stack**, packaged as a standalone Python library designed for direct offline use or behind an API / MCP tool.

Maps structured Indian location tuples — `(state, district, block_or_tehsil, panchayat, village)` — or free-text fallback queries to canonical CoRE Stack administrative codes and guaranteed-interior WGS84 coordinates (`representative_point`), with zero external API dependencies.

## Dataset Provenance

| Administrative Level | Canonical Code System | Source Dataset |
|---|---|---|
| **State / District / Tehsil** | CoRE Stack SOI IDs (`StateSOI`, `DistrictSOI`, `TehsilSOI`) + cross-referenced LGD & Census 2011 codes | Survey of India (~2020 vintage: 39 state entries, 743 districts, 4,661 tehsils — includes Feb 2020 districts such as Gaurela-Pendra-Marwahi; predates Dec 2020+ districts) |
| **Gram Panchayats** | Official LGD Local Body Code (`panchayat_lgd_code`) | LGD Village–GP Mapping snapshot (`gp_mapping.01Apr2026.csv`, ~255k Gram Panchayats) |
| **Villages** | Census of India 2011 (`village_census_2011_code`) + Official LGD Village Code (`village_lgd_code`) | CoRE Stack Pan-India village polygons (`admin-boundary/output`) joined with LGD (`gp_mapping.01Apr2026.csv`) |

> **Known limitation (Post-2020 Districts):** Districts carved out after SOI ~2020 (e.g., Vijayanagara, Malerkotla, Tirupati, Kotputli-Behror, Mauganj) are not directly present in `DistrictSOI`. When an unrecognized district is supplied alongside a valid state, `core-geocoder` emits a `district_unresolved` warning and widens the search for tehsil/panchayat/village across the state. When exposed via MCP, the API description should instruct LLMs to map newly formed districts to their predecessor/parent district first.

## Installation

```bash
pip install core-geocoder
core-geocoder download   # downloads & SHA-256 verifies v2026.12 into ~/.cache/core-geocoder/
```

For local development or rebuilding the SQLite gazetteer from raw GIS layers:

```bash
pip install -e .                 # Runtime library (pure Python + rapidfuzz + stdlib sqlite3)
pip install -e ".[builder,dev]"  # Includes shapely (for index building), pytest, ruff
```

## Building the Pan-India Gazetteer

```bash
core-geocoder build \
  --seed-json /path/to/core-stack-backend/installation/seed/seed_data.json \
  --soi-geojson /path/to/admin-boundary/input/soi_tehsil.geojson \
  --villages-dir /path/to/admin-boundary/output \
  --lgd-csv /path/to/gp_mapping.01Apr2026.csv \
  --output-db data/gazetteer.sqlite
```

Set `CORE_GEOCODER_DB_PATH=/path/to/gazetteer.sqlite` in production (or pass `db_path=...` directly).

## Packaging & Downloading the Gazetteer Artifact

The SQLite database uses leftmost-prefix composite indexes and FTS5 (`unicode61` + `trigram`), indexing both Census 2011 and LGD village spelling variants (`alt_norm_name`, ~55k dual-spelling villages) so either spelling returns a `1.0` exact match.

| Artifact | Size | Notes |
|---|---|---|
| `gazetteer.sqlite` | ~275.5 MB | Read-only SQLite DB (725,779 villages, 255,151 GPs, 4,661 tehsils, 743 districts, 39 states, 3,601 aliases) |
| `gazetteer-v2026.12.sqlite.gz` | ~109.3 MB | Gzip-compressed release asset ready for GitHub Releases or Google Drive |
| `gazetteer-v2026.12.sqlite.gz.sha256` | 95 B | SHA-256 digest verified by `core-geocoder download` |
| `manifest.json` | ~1.5 KB | Build provenance, entity counts, join stats, and SHA-256 checksums |

Compress the built SQLite DB and generate a SHA-256 checksum file:

```bash
core-geocoder package --db data/gazetteer.sqlite
```

### Hosting Options

- **GitHub Releases (default):** Direct CDN URLs tied to release tags ([`v2026.12`](https://github.com/core-stack-org/core-geocoder/releases/tag/v2026.12)).
- **Google Drive (mirror):** [`gazetteer-v2026.12.sqlite.gz` on Google Drive](https://drive.google.com/file/d/1x9Q3ru-hq572ANKdohkmlQ4rPS-_Pr51/view?usp=sharing) (file ID: `1x9Q3ru-hq572ANKdohkmlQ4rPS-_Pr51`). The downloader handles Google Drive's large-file confirmation automatically and detects gzip via magic bytes.

Download and verify into `~/.cache/core-geocoder/gazetteer.sqlite`:

```bash
# Default (downloads & SHA-256 verifies v2026.12 from GitHub Releases):
core-geocoder download

# From the Google Drive mirror:
core-geocoder download \
  --gdrive-id 1x9Q3ru-hq572ANKdohkmlQ4rPS-_Pr51 \
  --sha256 de8099eea9533a3717e36c5dd87e76981cfc93f4d9abc2d2afd849ce77704eb3

# Or from an explicit HTTPS URL:
core-geocoder download \
  --url https://github.com/core-stack-org/core-geocoder/releases/download/v2026.12/gazetteer-v2026.12.sqlite.gz \
  --sha256 de8099eea9533a3717e36c5dd87e76981cfc93f4d9abc2d2afd849ce77704eb3
```

## Python Usage

```python
from core_geocoder import Geocoder

gc = Geocoder()  # resolves CORE_GEOCODER_DB_PATH or ./data/gazetteer.sqlite

# 1. Structured lookup (preferred for API & MCP calls)
result = gc.geocode(
    state="Andhra Pradesh",
    district="Anantapur",
    block_or_tehsil="Dharmavaram",
    village="Chigicherla",
)
print(result.to_dict())

# 2. Free-text fallback
result = gc.geocode(query="Chigicherla, Dharmavaram, Anantapur, Andhra Pradesh")

# 3. Batch lookup (up to 500 items per request with per-item error isolation)
batch = gc.geocode_batch([
    {"id": "row-1", "state": "Rajasthan", "district": "Bhilwara", "block_or_tehsil": "Mandalgarh", "village": "Barundani"},
    {"id": "row-2", "state": "UP", "district": "Prayagraj", "block_or_tehsil": "Phulpur"},
])
print(batch.to_dict())
```

## CLI Usage

```bash
core-geocoder stats
core-geocoder query --state "Andhra Pradesh" --district "Anantapur" --tehsil "Dharmavaram" --village "Chigicherla"
core-geocoder query -q "Chigicherla, Dharmavaram, Anantapur, Andhra Pradesh"
```

## Resolution Status Semantics

- `exact`: Unambiguous exact match across the requested granularity.
- `confident`: High-confidence unique match (fuzzy/alias matched with clear margin over #2).
- `ambiguous`: Multiple plausible candidates or close scores — **never silently selects one**; returns ranked `candidates` for the caller or LLM to disambiguate.
- `partial_match`: Target level (e.g., village) could not be resolved, so the finest matched parent level (panchayat/tehsil/district/state) is returned alongside explanatory `warnings`.
- `not_found`: No match above threshold at any level.

## Recommended `core-stack-backend` v2 API & MCP Description

Expose `GET /v2/geocode/` (single) and `POST /v2/geocode/` (batch, max 500 items) backed by a singleton `Geocoder()` instance. Use the following MCP/OpenAPI description:

> Resolve an Indian location into canonical CoRE Stack administrative codes — SOI State/District/Tehsil IDs (~2020 SOI boundaries), LGD Gram Panchayat codes (LGD 01 Apr 2026), and Census 2011 + LGD Village codes — along with a guaranteed-interior `(latitude, longitude)` point usable with `get_mwsid_by_latlon` and `get_waterbodies_by_latlon`.
>
> **How to call:** Parse the user's location into `state`, `district`, `block_or_tehsil`, `panchayat`, and `village`, filling as many fields as possible and omitting unknown fields.
>
> **Newly created districts:** State/District/Tehsil codes come from Survey of India ~2020 boundaries (743 districts). If the user specifies a district created after 2020 (e.g. Vijayanagara, Tirupati, Kotputli-Behror, Mauganj) or the response includes `district_unresolved`, identify its parent/predecessor district from ~2020 and retry (or omit `district` while providing `state` + `block_or_tehsil` + `village`).
>
> **Ambiguous results:** When `status` is `ambiguous`, do not guess — inspect the ranked `candidates` and ask the user to clarify or narrow by tehsil/panchayat.

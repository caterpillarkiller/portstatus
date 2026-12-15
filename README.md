# US Port Status Monitor

Interactive map of operating status for every port the U.S. Coast Guard
reports on, combining three independent signals:

| Signal | Source | Shown as |
| --- | --- | --- |
| **USCG port status**: Open / Open with restrictions / Closed / Unknown | [NAVCEN port status](https://www.navcen.uscg.gov/port-status), scraped hourly | dot fill colour |
| **USCG port condition**: WHISKEY / X-RAY / YANKEE / ZULU (hurricane or heavy weather) | same page, parsed from status/comments when stated | badge in popup |
| **Pilot suspension or restriction** | `data/pilot_status.json` (manual for now; see below) | purple ring |
| **Weather that commonly triggers pilot suspensions** (dense fog, gale, storm, hurricane…) | [NWS API](https://api.weather.gov) active marine alerts | blue halo |

Hollow dots are ports whose exact location hasn't been verified yet.

> Why pilots? Harbor pilots often suspend traffic for fog or wind without the
> Coast Guard changing anything on NAVCEN (e.g. Charleston, 5–6 Dec 2026).
> No US pilot association publishes a machine-readable feed, so the NWS layer
> flags *conditions that favour a suspension*, and confirmed suspensions are
> entered in `data/pilot_status.json`.

## How it runs

```
GitHub Actions (hourly, .github/workflows/update-ports.yml)
  └─ python update_ports.py
       1. scraper.py         NAVCEN zones + sub-port tables  → status, port_condition
       2. database.py        port_status.db (one row per status CHANGE)
       3. sources/nws_marine.py   active NWS marine alerts, matched to each port's marine zone
       4. sources/pilot_status.py data/pilot_status.json
       5. api/ports.geojson  ← what the map loads
  └─ commits api/ports.geojson, port_status.db, data/nws_marine_zones.json
GitHub Pages (.github/workflows/deploy.yml) redeploys after every successful update.
```

The browser (`index.html` + `app.js`) reloads `api/ports.geojson` every 10 minutes and
warns if USCG data is more than 3 hours old or the last NAVCEN check failed.

## Local setup

```bash
pip install -r requirements.txt
cp config.template.js config.js        # paste your Mapbox *public* token (pk.…)
python update_ports.py --test          # fake data → api/ports.test.geojson (real DB untouched)
python -m http.server 8000             # open http://localhost:8000/?data=test
```

Other commands:

```bash
python update_ports.py                 # full run (scrape NAVCEN + NWS + pilots)
python update_ports.py --geojson-only  # rebuild the map file without scraping NAVCEN
python update_ports.py --no-weather    # skip the NWS step
python -m unittest discover -s tests   # unit tests (no network)
python export_history.py --type summary|history|changes [--days N]
```

GitHub Pages needs one repository secret: `MAPBOX_TOKEN` (public `pk.` token,
ideally URL-restricted to your Pages domain in the Mapbox dashboard).

## Recording a pilot suspension

Add an object to `reports` in `data/pilot_status.json` (format and an example are
in the file and in `sources/pilot_status.py`), commit, and push. The push triggers
an update run. Rules:

- times **must** include a UTC offset (`2026-12-05T23:00:00-05:00`)
- `port: null` applies to every port in the zone
- set `end` when traffic resumes; an open-ended report is ignored after 24 h, so a
  forgotten entry can't leave a port shown as suspended

## Fixing port locations

All coordinates live in `data/port_coordinates.json`, keyed `"ZONE|PORT"`
(`source`: `manual`, `kml`, `nominatim` or `seed`). Ports missing from it are drawn
hollow near their zone centre.

```bash
python auto_geocode_ports.py --dry-run   # Nominatim; results sanity-checked against the zone
python auto_geocode_ports.py
python generate_fix_checklist.py         # manual_fix_checklist.txt with search hints
python export_to_kml.py                  # ports.kml → drag pins in Google Earth → Save Place As
python import_from_kml.py corrected.kml --dry-run   # only pins you moved are imported
python update_ports.py --geojson-only
```

`manual` and `kml` entries are never overwritten by the geocoder.

## Files

| Path | Purpose |
| --- | --- |
| `update_ports.py` | orchestrator + GeoJSON builder |
| `scraper.py` | NAVCEN scraper and status classifier (`classify()`) |
| `database.py` | SQLite schema, migrations, queries |
| `coordinates.py` | coordinate store, zone centres, plausibility checks |
| `sources/nws_marine.py` | NWS marine alerts; caches port→marine-zone lookups in `data/nws_marine_zones.json` |
| `sources/pilot_status.py` | loads/validates `data/pilot_status.json` |
| `index.html`, `app.js`, `style.css` | the map |
| `auto_geocode_ports.py`, `export_to_kml.py`, `import_from_kml.py`, `generate_fix_checklist.py` | coordinate tools |
| `export_history.py` | CSV exports |
| `diagnostic.html`, `test-config.html`, `validate_json.py` | local troubleshooting |
| `tests/` | unit tests |

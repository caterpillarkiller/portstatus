# Backend notes

The main [README](README.md) covers setup and the pipeline. This file only
documents the data model.

## Database (`port_status.db`, schema v3)

- `cotp_zones`: one row per COTP zone (`last_checked_at`, `last_parse_ok`)
- `sub_ports`: one row per port (`approx_location`, `last_checked_at`, `retired_at` when NAVCEN stops listing it)
- `status_history`: one row per **change** for each zone or port
  - `condition`: OPEN / RESTRICTED / CLOSED / UNKNOWN (rows before Dec 2026 hold the legacy
    NORMAL/WHISKEY/X-RAY/YANKEE/ZULU values; `database.normalise_legacy()` maps them on read)
  - `port_condition`: WHISKEY / X-RAY / YANKEE / ZULU, or NULL
  - `raw_status`, `comments`, `last_changed`: as published by NAVCEN
  - `recorded_at`: UTC, ISO-8601 (`…Z`) for new rows, `YYYY-MM-DD HH:MM:SS` for legacy rows

Migrations run automatically when `PortStatusDB` opens the file.

## GeoJSON (`api/ports.geojson`)

Top-level `metadata` holds `generated_at`, `navcen.{last_success,last_attempt,ok,error}`,
`nws.ok`, `pilot_reports_active` and `approx_locations`.

`sub_port` feature properties are `key`, `name`, `zone_name`, `status`, `port_condition`,
`raw_status`, `comments`, `last_changed`, `status_since`, `last_checked`, `approx_location`,
`pilot` (the active report or null), `pilot_last`, and `weather_alerts[]`.

`cotp_zone` feature properties are `name`, `status` (worst of its ports), `port_condition`,
`marsec_level`, `counts`, `pilot_suspended`, `weather_alerts` (labels) and `sub_ports[]` (a summary).

Status severity: CLOSED > RESTRICTED > OPEN. UNKNOWN only shows when nothing is known.

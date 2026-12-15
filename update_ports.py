"""
Main update script — orchestrates:
    1. Scrape NAVCEN (zones + sub-ports)                  -> USCG status
    2. Store changes in SQLite (port_status.db)
    3. Fetch NWS marine alerts (fog, gale, storm, ...)    -> weather risk
    4. Read data/pilot_status.json                        -> pilot suspensions
    5. Write api/ports.geojson for the map

Usage:
    python update_ports.py               # full run
    python update_ports.py --geojson-only  # rebuild GeoJSON from DB (+ NWS, pilots) without scraping
    python update_ports.py --no-weather  # skip the NWS step
    python update_ports.py --test        # fake data -> test_port_status.db + api/ports.test.geojson
                                         # (view with index.html?data=test)
"""

import json
import os
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional

import coordinates
from database import PortStatusDB, to_iso_utc, utc_now
from scraper import NAVCENScraper, worst_condition, worst_status

GEOJSON_PATH = os.path.join("api", "ports.geojson")


def _gh_annotation(level: str, msg: str) -> None:
    """Print a GitHub Actions annotation (shows on the run summary page) plus a plain log line."""
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level}::{msg}")
    print(msg)


# ---------------------------------------------------------------------------
# GeoJSON generator
# ---------------------------------------------------------------------------
def generate_geojson(db_path: Optional[str] = None, out_path: str = GEOJSON_PATH,
                     weather: bool = True, navcen_run: Optional[dict] = None) -> dict:
    """
    Two kinds of feature:
      • cotp_zone  – status = worst sub-port status; embeds a sub-port summary
      • sub_port   – that port's own USCG status, plus pilot status and NWS alerts
    """
    from sources import pilot_status

    with PortStatusDB(db_path) as db:
        zones = db.get_all_zones()
        subs = db.get_all_subports()

    port_keys = [coordinates.make_key(sp["zone_name"], sp["port_name"]) for sp in subs]

    # data/port_coordinates.json is the source of truth for positions; the DB
    # copy can lag behind corrections until the next successful scrape.
    approx_idx: Dict[str, int] = {}
    for sp in subs:
        known = coordinates.lookup(sp["zone_name"], sp["port_name"])
        if known:
            sp["latitude"], sp["longitude"], sp["approx_location"] = known["lat"], known["lon"], False
        else:
            i = approx_idx.get(sp["zone_name"], 0)
            approx_idx[sp["zone_name"]] = i + 1
            pos = coordinates.approximate_position(sp["zone_name"], i)
            sp["latitude"], sp["longitude"], sp["approx_location"] = pos["lat"], pos["lon"], True

    # --- NWS marine alerts (optional, never fatal) ---
    alerts: Dict[str, List[dict]] = {}
    nws_ok = None
    if weather:
        from sources import nws_marine
        ports_for_nws = [{"key": k, "lat": sp["latitude"], "lon": sp["longitude"],
                          "approx": bool(sp.get("approx_location"))}
                         for k, sp in zip(port_keys, subs)]
        res = nws_marine.alerts_for_ports(ports_for_nws)
        nws_ok = res is not None
        alerts = res or {}

    # --- pilot reports ---
    pilots, pilot_warnings = pilot_status.pilot_status_by_port(port_keys)
    for w in pilot_warnings:
        _gh_annotation("warning", w)

    subs_by_zone: Dict[int, List[dict]] = {}
    features = []

    for key, sp in zip(port_keys, subs):
        p = pilots.get(key, {})
        props = {
            "type": "sub_port",
            "key": key,
            "name": sp["port_name"],
            "zone_name": sp["zone_name"],
            "status": sp["status"],
            "port_condition": sp["port_condition"],
            "raw_status": sp.get("raw_status") or "",
            "comments": sp.get("comments") or "",
            "last_changed": sp.get("last_changed") or "",
            "status_since": to_iso_utc(sp.get("status_since")),
            # legacy rows have no last_checked_at; status_since is then the last scrape time
            "last_checked": to_iso_utc(sp.get("last_checked_at") or sp.get("status_since")),
            "approx_location": bool(sp.get("approx_location")),
            "pilot": p.get("active"),
            "pilot_last": p.get("last"),
            "weather_alerts": alerts.get(key, []),
        }
        subs_by_zone.setdefault(sp["zone_id"], []).append(props)
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [sp["longitude"], sp["latitude"]]},
            "properties": props,
        })

    zone_features = []
    for z in zones:
        sub_list = subs_by_zone.get(z["zone_id"], [])
        status = worst_status([s["status"] for s in sub_list]) if sub_list else "UNKNOWN"
        if not z.get("last_parse_ok", 1):
            status = "UNKNOWN" if not sub_list else status
        alert_labels = sorted({a["label"] for s in sub_list for a in s["weather_alerts"]})
        zone_features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [z["longitude"], z["latitude"]]},
            "properties": {
                "type": "cotp_zone",
                "name": z["zone_name"],
                "status": status,
                "port_condition": worst_condition([s["port_condition"] for s in sub_list]),
                "marsec_level": z.get("marsec_level") or "",
                "sector_info": z.get("sector_info") or "",
                "source_url": z.get("source_url") or "",
                "last_checked": to_iso_utc(z.get("last_checked_at") or z.get("status_since")),
                "counts": {s: sum(1 for x in sub_list if x["status"] == s)
                           for s in ("OPEN", "RESTRICTED", "CLOSED", "UNKNOWN")},
                "pilot_suspended": sum(1 for x in sub_list if x["pilot"]),
                "weather_alerts": alert_labels,
                "sub_ports": [{
                    "name": x["name"], "status": x["status"],
                    "port_condition": x["port_condition"], "comments": x["comments"],
                    "pilot": (x["pilot"] or {}).get("status"),
                    "alerts": [a["label"] for a in x["weather_alerts"]],
                } for x in sub_list],
            },
        })

    last_checks = [z.get("last_checked_at") for z in zones if z.get("last_checked_at")]
    if not last_checks:
        # Legacy DB (pre-v3) has no last_checked_at: fall back to the newest history row
        with PortStatusDB(db_path) as db:
            row = db.conn.execute("SELECT MAX(recorded_at) AS t FROM status_history").fetchone()
        if row and row["t"]:
            last_checks = [row["t"]]
    geojson = {
        "type": "FeatureCollection",
        "metadata": {
            "generated_at": utc_now(),
            "navcen": {
                "last_success": to_iso_utc(max(last_checks)) if last_checks else None,
                **(navcen_run or {}),
            },
            "nws": {"ok": nws_ok, "ports_with_alerts": len(alerts)},
            "pilot_reports_active": sum(1 for v in pilots.values() if v.get("active")),
            "approx_locations": sum(1 for sp in subs if sp.get("approx_location")),
        },
        "features": zone_features + features,
    }

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(geojson, f, indent=1, ensure_ascii=False)
    os.replace(tmp, out_path)

    print(f"✅ Wrote {out_path} — {len(zone_features)} zones, {len(features)} sub-ports, "
          f"{len(alerts)} port(s) with NWS alerts, "
          f"{geojson['metadata']['pilot_reports_active']} active pilot report(s)")
    return geojson


# ---------------------------------------------------------------------------
# store scraped zones
# ---------------------------------------------------------------------------
def store_zones(zones_data: List[dict], db_path: Optional[str] = None) -> int:
    changes = 0
    with PortStatusDB(db_path) as db:
        for zd in zones_data:
            zone_name = zd["zone_name"]
            center = coordinates.zone_center(zone_name)
            zone_id = db.upsert_zone(
                zone_name=zone_name, lat=center["lat"], lon=center["lon"],
                marsec_level=zd.get("marsec_level") or "",
                sector_info=zd.get("sector_info", ""),
                source_url=zd.get("source_url", ""),
                parse_ok=zd.get("parse_ok", True),
            )
            subs = zd["sub_ports"]
            if not subs:
                continue   # parse failure: keep last known sub-port data, zone flagged parse_ok=0

            db.record_zone_status(zone_id, worst_status([s["status"] for s in subs]),
                                  zd.get("marsec_level") or "",
                                  worst_condition([s.get("port_condition") for s in subs]))
            for sp in subs:
                subport_id = db.upsert_subport(zone_id, sp["name"], sp["latitude"], sp["longitude"],
                                               sp.get("approx_location", False))
                if db.record_subport_status(zone_id, subport_id, sp["status"],
                                            comments=sp.get("comments", ""),
                                            last_changed=sp.get("last_changed", ""),
                                            port_condition=sp.get("port_condition"),
                                            raw_status=sp.get("raw_status", "")):
                    changes += 1
            retired = db.retire_subports_not_in(zone_id, [s["name"] for s in subs])
            if retired:
                print(f"   ℹ️  {retired} port(s) no longer listed by NAVCEN in {zone_name} — removed from map")
    return changes


# ---------------------------------------------------------------------------
# main update flow
# ---------------------------------------------------------------------------
def update_ports(weather: bool = True) -> int:
    print("=" * 60)
    print(f"USCG Port Status Update — started {utc_now()}")
    print("=" * 60 + "\n")

    print("📡 Step 1: Scraping NAVCEN …")
    scraper = NAVCENScraper()
    zones_data = scraper.scrape_all_zones()
    run = {"last_attempt": utc_now(), "ok": bool(zones_data), "error": None if zones_data else scraper.last_error}

    if not zones_data:
        _gh_annotation("error", f"[SCRAPE FAILURE] No data from NAVCEN ({scraper.last_error}). "
                                f"Map will keep last known USCG statuses and flag them as stale.")
    else:
        print(f"✅ Scraped {len(zones_data)} zones\n")
        print("💾 Step 2: Updating database …")
        n = store_zones(zones_data)
        print(f"✅ Database updated — {n} status change(s) recorded\n")

    print("🗺️  Step 3: Building GeoJSON (with NWS alerts + pilot reports) …")
    generate_geojson(weather=weather, navcen_run=run)
    print(f"\n✅ Update complete: {utc_now()}")
    return 0


# ---------------------------------------------------------------------------
# quick smoke-test mode (never touches the real DB or GeoJSON)
# ---------------------------------------------------------------------------
TEST_DB = "test_port_status.db"
TEST_GEOJSON = os.path.join("api", "ports.test.geojson")


def test_update():
    from scraper import classify
    print("🧪 Running test update (fake data) …\n")
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)

    def sp(name, raw_status, comments, date, zone):
        st, cond = classify(raw_status, comments)
        c = coordinates.lookup(zone, name)
        approx = c is None
        c = c or coordinates.approximate_position(zone, 0)
        return {"name": name, "raw_status": raw_status, "status": st, "port_condition": cond,
                "comments": comments, "last_changed": date,
                "latitude": c["lat"], "longitude": c["lon"], "approx_location": approx}

    fake = [
        {"zone_name": "CHARLESTON", "marsec_level": "MARSEC 1", "sector_info": "SECTOR CHARLESTON (07-37090)",
         "source_url": "https://www.navcen.uscg.gov/port-status?zone=CHARLESTON", "sub_ports": [
            sp("CHARLESTON", "Open", "", "2026-12-01", "CHARLESTON"),
            sp("GEORGETOWN", "Open with Restrictions", "Draft restricted to 27 ft", "2026-12-02", "CHARLESTON"),
            sp("LITTLE RIVER", "Open", "", "2026-12-01", "CHARLESTON")]},
        {"zone_name": "HOUSTON-GALVESTON", "marsec_level": "MARSEC 1", "sector_info": "",
         "source_url": "https://www.navcen.uscg.gov/port-status?zone=HOUSTON-GALVESTON", "sub_ports": [
            sp("HOUSTON", "Open", "SEE MSIB 31-24", "2025-09-11", "HOUSTON-GALVESTON"),
            sp("FREEPORT", "Closed", "Port Condition ZULU", "2026-12-02", "HOUSTON-GALVESTON")]},
        {"zone_name": "SAVANNAH", "marsec_level": "MARSEC 1", "sector_info": "",
         "source_url": "https://www.navcen.uscg.gov/port-status?zone=SAVANNAH", "sub_ports": [
            sp("SAVANNAH", "Open", "OPEN NO RESTRICTIONS", "2026-12-01", "SAVANNAH")]},
    ]
    store_zones(fake, TEST_DB)
    generate_geojson(TEST_DB, TEST_GEOJSON, weather=False,
                     navcen_run={"last_attempt": utc_now(), "ok": True, "error": None})
    print("\n✅ Test update complete — open index.html?data=test")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--test" in args:
        test_update()
    elif "--geojson-only" in args:
        generate_geojson(weather="--no-weather" not in args)
    else:
        sys.exit(update_ports(weather="--no-weather" not in args))

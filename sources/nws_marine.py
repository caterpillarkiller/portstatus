"""
NWS marine alerts -> "conditions favour a pilot suspension" signal.

Pilots suspend traffic for fog, high wind and storms far more often than the
Coast Guard sets a port condition, and they don't publish it anywhere public.
The NWS does publish the weather that causes it. Example: the ~12 h Charleston
pilot suspension on 5–6 Dec 2026 lines up with Dense Fog Advisories for marine
zone AMZ340 (Charleston Harbor) from 00:17 to 13:00 EST on 6 Dec.

This module:
  1. Fetches all active alerts for US marine zones in ONE request
     (https://api.weather.gov/alerts/active?region_type=marine).
  2. Maps each port to its NWS marine zone(s) via /zones?point=lat,lon, cached
     in data/nws_marine_zones.json so each port is looked up once, ever.
     Wrong or missing mappings can be fixed by hand in that file.
  3. Returns, per "ZONE|PORT" key, the relevant active alerts.

These alerts are a RISK signal, never shown as "closed".
"""

import json
import os
import time
from typing import Dict, List, Optional

import requests

import coordinates

API = "https://api.weather.gov"
HEADERS = {
    # NWS asks for an identifying User-Agent; a project URL is sufficient.
    "User-Agent": "USCG-Port-Status-Monitor/2.0 (+https://github.com/caterpillarkiller/portstatus)",
    "Accept": "application/geo+json",
}
CACHE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "nws_marine_zones.json")

# Events that commonly cause pilots to suspend or restrict transits.
# value = short label shown on the map
RELEVANT_EVENTS = {
    "Dense Fog Advisory": "Dense fog",
    "Marine Dense Fog Advisory": "Dense fog",
    "Dense Smoke Advisory": "Dense smoke",
    "Gale Warning": "Gale",
    "Storm Warning": "Storm",
    "Hurricane Force Wind Warning": "Hurricane-force wind",
    "Special Marine Warning": "Special marine warning",
    "Hazardous Seas Warning": "Hazardous seas",
    "Tropical Storm Warning": "Tropical storm",
    "Hurricane Warning": "Hurricane",
    "Storm Surge Warning": "Storm surge",
    "Heavy Freezing Spray Warning": "Freezing spray",
    "Freezing Fog Advisory": "Freezing fog",
}

# Offsets (degrees) tried when a port's point is on land and has no marine zone.
_PROBE_OFFSETS = [(0, 0), (0, 0.05), (0, -0.05), (0.05, 0), (-0.05, 0),
                  (0, 0.12), (0, -0.12), (0.12, 0), (-0.12, 0)]
MAX_LOOKUPS_PER_RUN = 150        # keeps CI runs short; cache fills over a few runs


def _load_cache() -> Dict[str, dict]:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _save_cache(cache: Dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(cache.items())), f, indent=1)
        f.write("\n")


def _zones_at(session: requests.Session, lat: float, lon: float) -> List[str]:
    r = session.get(f"{API}/zones", params={"point": f"{lat:.4f},{lon:.4f}"}, timeout=20)
    if r.status_code != 200:
        return []
    out = []
    for f in r.json().get("features", []):
        p = f.get("properties", {})
        if p.get("type") in ("coastal", "offshore", "marine"):
            out.append(p["id"])
    return out


def _resolve_zone_ids(session, lat: float, lon: float) -> List[str]:
    for dlat, dlon in _PROBE_OFFSETS:
        ids = _zones_at(session, lat + dlat, lon + dlon)
        time.sleep(0.2)
        if ids:
            return ids
    return []


def update_zone_cache(ports: List[dict], session: Optional[requests.Session] = None) -> Dict[str, dict]:
    """
    ports: [{"key": "ZONE|PORT", "lat":..., "lon":..., "approx": bool}, ...]
    Looks up marine zones for ports not yet cached. Ports with only an
    approximate location are skipped (their zone would be a guess).
    """
    cache = _load_cache()
    session = session or requests.Session()
    session.headers.update(HEADERS)
    done = 0
    for p in ports:
        if p.get("approx"):
            continue
        entry = cache.get(p["key"])
        # Re-resolve if the port moved (coordinates corrected since last lookup)
        if entry and abs(entry.get("lat", 0) - p["lat"]) < 1e-4 and abs(entry.get("lon", 0) - p["lon"]) < 1e-4:
            continue
        if entry and entry.get("manual"):
            continue
        if done >= MAX_LOOKUPS_PER_RUN:
            break
        try:
            ids = _resolve_zone_ids(session, p["lat"], p["lon"])
        except requests.RequestException as e:
            print(f"   ⚠️  NWS zone lookup failed for {p['key']}: {e}")
            break
        cache[p["key"]] = {"lat": p["lat"], "lon": p["lon"], "zones": ids}
        done += 1
    if done:
        _save_cache(cache)
        print(f"   🗺️  Resolved NWS marine zones for {done} port(s)")
    return cache


def fetch_active_marine_alerts(session: Optional[requests.Session] = None) -> Optional[Dict[str, List[dict]]]:
    """Return {UGC zone id: [alert, ...]} for relevant events, or None if the API failed."""
    session = session or requests.Session()
    session.headers.update(HEADERS)
    try:
        r = session.get(f"{API}/alerts/active", params={"region_type": "marine"}, timeout=30)
        r.raise_for_status()
        features = r.json().get("features", [])
    except (requests.RequestException, ValueError) as e:
        print(f"   ⚠️  NWS alerts fetch failed: {e}")
        return None

    by_zone: Dict[str, List[dict]] = {}
    for f in features:
        p = f.get("properties", {})
        event = p.get("event", "")
        if event not in RELEVANT_EVENTS:
            continue
        alert = {
            "event": event,
            "label": RELEVANT_EVENTS[event],
            "headline": p.get("headline") or event,
            "onset": p.get("onset") or p.get("effective"),
            "ends": p.get("ends") or p.get("expires"),
            "url": p.get("@id") or p.get("id"),
        }
        for ugc in (p.get("geocode", {}) or {}).get("UGC", []):
            by_zone.setdefault(ugc, []).append(alert)
    return by_zone


def alerts_for_ports(ports: List[dict]) -> Optional[Dict[str, List[dict]]]:
    """Main entry point: {"ZONE|PORT": [alerts...]} for every port with ≥1 relevant alert."""
    session = requests.Session()
    session.headers.update(HEADERS)
    cache = update_zone_cache(ports, session)
    by_zone = fetch_active_marine_alerts(session)
    if by_zone is None:
        return None
    result: Dict[str, List[dict]] = {}
    for p in ports:
        zones = (cache.get(p["key"]) or {}).get("zones", [])
        seen, alerts = set(), []
        for z in zones:
            for a in by_zone.get(z, []):
                sig = (a["event"], a["ends"])
                if sig not in seen:
                    seen.add(sig)
                    # Human-readable NWS marine forecast page for the zone (the
                    # alert's own @id is raw JSON, not useful to map readers)
                    alerts.append(dict(a, zone=z, api_url=a["url"],
                                       url=f"https://forecast.weather.gov/shmrn.php?mz={z.lower()}"))
        if alerts:
            result[p["key"]] = alerts
    return result


if __name__ == "__main__":
    # Smoke test: Charleston Harbor
    key = coordinates.make_key("CHARLESTON", "CHARLESTON")
    c = coordinates.lookup("CHARLESTON", "CHARLESTON")
    print(alerts_for_ports([{"key": key, "lat": c["lat"], "lon": c["lon"]}]))
    print(_load_cache().get(key))

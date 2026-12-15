"""
Single source of truth for port coordinates.

All coordinates live in data/port_coordinates.json, keyed "ZONE|PORT" (both
upper-cased, exactly as NAVCEN lists them). Every tool reads and writes this
file through this module:

    scraper.py             -> lookup() when placing a sub-port on the map
    auto_geocode_ports.py  -> save() after geocoding
    import_from_kml.py     -> save() after Google Earth corrections
    export_to_kml.py / generate_fix_checklist.py -> load() / needs_fix()

Entry format:
    "CHARLESTON|GEORGETOWN": {"lat": 33.37, "lon": -79.29, "source": "manual"}

source is one of: manual, kml, nominatim.  "manual" and "kml" entries are
never overwritten by the geocoder.
"""

import json
import math
import os
from typing import Dict, Optional, Tuple

COORDS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "port_coordinates.json")

# Sources a human has verified. The geocoder must never overwrite these.
TRUSTED_SOURCES = {"manual", "kml"}

# ---------------------------------------------------------------------------
# COTP zone centre points (where the big zone dot sits at low zoom)
# ---------------------------------------------------------------------------
COTP_COORDINATES = {
    "CHARLESTON": {"lat": 32.7765, "lon": -79.9253},
    "MIAMI": {"lat": 25.7617, "lon": -80.1918},
    "HOUSTON-GALVESTON": {"lat": 29.7604, "lon": -95.2631},
    "LOS ANGELES-LONG BEACH": {"lat": 33.7405, "lon": -118.2437},
    "SEATTLE (PUGET SOUND)": {"lat": 47.6062, "lon": -122.3321},
    "NEW YORK": {"lat": 40.6892, "lon": -74.0445},
    "NEW ORLEANS": {"lat": 29.9511, "lon": -90.0715},
    "BOSTON": {"lat": 42.3601, "lon": -71.0589},
    "SAVANNAH": {"lat": 32.1368, "lon": -81.0901},
    "SAN FRANCISCO": {"lat": 37.7749, "lon": -122.4194},
    "SAN DIEGO": {"lat": 32.7157, "lon": -117.1611},
    "CORPUS CHRISTI": {"lat": 27.8006, "lon": -97.3964},
    "PORT ARTHUR AND LAKE CHARLES": {"lat": 29.9544, "lon": -93.9300},
    "MOBILE": {"lat": 30.6954, "lon": -88.0399},
    "JACKSONVILLE": {"lat": 30.3322, "lon": -81.6557},
    "HONOLULU": {"lat": 21.3099, "lon": -157.8581},
    "DELAWARE BAY": {"lat": 39.4593, "lon": -75.4145},
    "VIRGINIA": {"lat": 36.8468, "lon": -76.2951},
    "COLUMBIA RIVER": {"lat": 46.2084, "lon": -123.8312},
    "DETROIT": {"lat": 42.3314, "lon": -83.0458},
    "DULUTH": {"lat": 46.7867, "lon": -92.1005},
    "EASTERN GREAT LAKES": {"lat": 42.8864, "lon": -78.8784},
    "GUAM": {"lat": 13.4443, "lon": 144.7937},
    "HOUMA": {"lat": 29.5958, "lon": -90.7195},
    "KEY WEST": {"lat": 24.5551, "lon": -81.7800},
    "LAKE MICHIGAN": {"lat": 43.0389, "lon": -87.9065},
    "LONG ISLAND SOUND": {"lat": 41.0534, "lon": -73.5387},
    "LOWER MISSISSIPPI RIVER (MEMPHIS)": {"lat": 35.1495, "lon": -90.0490},
    "MARYLAND-NCR": {"lat": 38.9072, "lon": -77.0369},
    "NORTH CAROLINA": {"lat": 34.7293, "lon": -76.7266},
    "NORTHERN GREAT LAKES": {"lat": 46.4977, "lon": -84.3476},
    "NORTHERN NEW ENGLAND (PORTLAND, MAINE)": {"lat": 43.6591, "lon": -70.2568},
    "OHIO VALLEY": {"lat": 38.2527, "lon": -85.7585},
    "PITTSBURGH": {"lat": 40.4406, "lon": -79.9959},
    "PRINCE WILLIAM SOUND (VALDEZ)": {"lat": 61.1308, "lon": -146.3486},
    "SAN JUAN": {"lat": 18.4655, "lon": -66.1057},
    "SEAK - SOUTHEAST ALASKA (JUNEAU)": {"lat": 58.3019, "lon": -134.4197},
    "SOUTHEASTERN NEW ENGLAND (PROVIDENCE)": {"lat": 41.8240, "lon": -71.4128},
    "ST. PETERSBURG": {"lat": 27.7676, "lon": -82.6403},
    "UPPER MISSISSIPPI RIVER (ST. LOUIS)": {"lat": 38.6270, "lon": -90.1994},
    "WESTERN ALASKA (ANCHORAGE)": {"lat": 61.2181, "lon": -149.9003},
}

FALLBACK_CENTER = {"lat": 39.8283, "lon": -98.5795}   # geographic centre of the US

# Zones that cover long rivers, several Great Lakes, or a whole region of
# Alaska / the Pacific. Their ports can legitimately sit far from the centre.
WIDE_ZONES = {
    "UPPER MISSISSIPPI RIVER (ST. LOUIS)", "LOWER MISSISSIPPI RIVER (MEMPHIS)",
    "OHIO VALLEY", "PITTSBURGH", "WESTERN ALASKA (ANCHORAGE)",
    "SEAK - SOUTHEAST ALASKA (JUNEAU)", "PRINCE WILLIAM SOUND (VALDEZ)",
    "NORTHERN GREAT LAKES", "LAKE MICHIGAN", "DULUTH", "EASTERN GREAT LAKES",
    "DETROIT", "COLUMBIA RIVER", "GUAM", "HONOLULU", "SAN JUAN", "NEW ORLEANS",
    "HOUMA", "NORTHERN NEW ENGLAND (PORTLAND, MAINE)",
}
DEFAULT_MAX_KM = 350
WIDE_MAX_KM = 1500
# Zones whose territory is larger still (Aleutians, American Samoa, N. California coast)
ZONE_MAX_KM = {
    "WESTERN ALASKA (ANCHORAGE)": 3200,
    "HONOLULU": 4500,                  # includes Pago Pago, American Samoa
    "SAN FRANCISCO": 500,              # includes Humboldt Bay / Crescent City
}


def make_key(zone: str, port: str) -> str:
    return f"{zone.strip().upper()}|{port.strip().upper()}"


def zone_center(zone: str) -> Dict[str, float]:
    return COTP_COORDINATES.get(zone.strip().upper(), FALLBACK_CENTER)


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km (haversine)."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def plausible_for_zone(zone: str, lat: float, lon: float) -> Tuple[bool, float]:
    """
    Is (lat, lon) a believable location for a port in this COTP zone?
    Rejects (0,0) placeholders and geocoder hits in the wrong place,
    e.g. "TEXAS CITY" resolving to a town 500 km inland.
    Returns (ok, distance_km_from_zone_centre).
    """
    if lat == 0 and lon == 0:
        return False, float("inf")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return False, float("inf")
    c = zone_center(zone)
    d = distance_km(c["lat"], c["lon"], lat, lon)
    z = zone.strip().upper()
    limit = ZONE_MAX_KM.get(z, WIDE_MAX_KM if z in WIDE_ZONES else DEFAULT_MAX_KM)
    return d <= limit, d


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------
_cache: Optional[Dict[str, dict]] = None


def load(path: str = COORDS_PATH) -> Dict[str, dict]:
    global _cache
    if path == COORDS_PATH and _cache is not None:
        return _cache
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    if path == COORDS_PATH:
        _cache = data
    return data


def save(coords: Dict[str, dict], path: str = COORDS_PATH) -> None:
    global _cache
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(coords.items())), f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)          # atomic: never leaves a half-written file
    if path == COORDS_PATH:
        _cache = coords


def lookup(zone: str, port: str) -> Optional[Dict[str, float]]:
    """Return {"lat", "lon", "source"} for a sub-port, or None if unknown."""
    return load().get(make_key(zone, port))


def approximate_position(zone: str, index: int) -> Dict[str, float]:
    """
    Placeholder position for a port with no known coordinates: a small grid
    around the zone centre so the dots don't stack. The map draws these as
    hollow "approximate location" markers.
    """
    c = zone_center(zone)
    return {
        "lat": c["lat"] + 0.05 * ((index % 5) - 2),
        "lon": c["lon"] + 0.05 * ((index // 5) - 1),
    }

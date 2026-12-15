#!/usr/bin/env python3
"""
Automated Port Geocoding (OpenStreetMap Nominatim)

Finds coordinates for ports that don't have any yet and writes them to
data/port_coordinates.json (the file scraper.py actually reads).

Every result is sanity-checked against the port's COTP zone
(coordinates.plausible_for_zone) — e.g. "GEORGETOWN" in the Charleston zone
will not be accepted if Nominatim returns Georgetown, Texas.
Ports it can't place are left out (they show as hollow "approximate" dots);
no more (0, 0) placeholders.

Usage:
    python3 auto_geocode_ports.py --dry-run     # preview, write nothing
    python3 auto_geocode_ports.py               # geocode ports with no coordinates
    python3 auto_geocode_ports.py --refresh     # also re-geocode "nominatim"/"seed" entries
                                                # (manual/kml entries are never touched)
"""

import json
import random
import re
import sqlite3
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import coordinates

# Nominatim usage policy: max 1 request/second, identifying User-Agent.
DELAY_BETWEEN_REQUESTS = 1.5
DELAY_JITTER = 0.4
USER_AGENT = "USCG-Port-Status-Monitor/2.0 (+https://github.com/caterpillarkiller/portstatus)"
COUNTRY_CODES = "us,pr,gu,vi,as,mp"

# COTP zone -> state, used when the port name carries no state hint
ZONE_STATE = {
    "CHARLESTON": "SC", "MIAMI": "FL", "HOUSTON-GALVESTON": "TX", "LOS ANGELES-LONG BEACH": "CA",
    "SEATTLE (PUGET SOUND)": "WA", "NEW YORK": "NY", "NEW ORLEANS": "LA", "BOSTON": "MA",
    "SAVANNAH": "GA", "SAN FRANCISCO": "CA", "SAN DIEGO": "CA", "CORPUS CHRISTI": "TX",
    "PORT ARTHUR AND LAKE CHARLES": "TX", "MOBILE": "AL", "JACKSONVILLE": "FL", "HONOLULU": "HI",
    "DELAWARE BAY": "DE", "VIRGINIA": "VA", "COLUMBIA RIVER": "OR", "DETROIT": "MI", "DULUTH": "MN",
    "EASTERN GREAT LAKES": "NY", "GUAM": "GU", "HOUMA": "LA", "KEY WEST": "FL", "LAKE MICHIGAN": "WI",
    "LONG ISLAND SOUND": "CT", "LOWER MISSISSIPPI RIVER (MEMPHIS)": "TN", "MARYLAND-NCR": "MD",
    "NORTH CAROLINA": "NC", "NORTHERN GREAT LAKES": "MI", "NORTHERN NEW ENGLAND (PORTLAND, MAINE)": "ME",
    "OHIO VALLEY": "KY", "PITTSBURGH": "PA", "PRINCE WILLIAM SOUND (VALDEZ)": "AK", "SAN JUAN": "PR",
    "SEAK - SOUTHEAST ALASKA (JUNEAU)": "AK", "SOUTHEASTERN NEW ENGLAND (PROVIDENCE)": "RI",
    "ST. PETERSBURG": "FL", "UPPER MISSISSIPPI RIVER (ST. LOUIS)": "MO", "WESTERN ALASKA (ANCHORAGE)": "AK",
}

# State/territory mapping for better geocoding
STATE_TERRITORY_MAP = {
    'AL': 'Alabama', 'AK': 'Alaska', 'AZ': 'Arizona', 'AR': 'Arkansas',
    'CA': 'California', 'CO': 'Colorado', 'CT': 'Connecticut', 'DE': 'Delaware',
    'FL': 'Florida', 'GA': 'Georgia', 'HI': 'Hawaii', 'ID': 'Idaho',
    'IL': 'Illinois', 'IN': 'Indiana', 'IA': 'Iowa', 'KS': 'Kansas',
    'KY': 'Kentucky', 'LA': 'Louisiana', 'ME': 'Maine', 'MD': 'Maryland',
    'MA': 'Massachusetts', 'MI': 'Michigan', 'MN': 'Minnesota', 'MS': 'Mississippi',
    'MO': 'Missouri', 'MT': 'Montana', 'NE': 'Nebraska', 'NV': 'Nevada',
    'NH': 'New Hampshire', 'NJ': 'New Jersey', 'NM': 'New Mexico', 'NY': 'New York',
    'NC': 'North Carolina', 'ND': 'North Dakota', 'OH': 'Ohio', 'OK': 'Oklahoma',
    'OR': 'Oregon', 'PA': 'Pennsylvania', 'RI': 'Rhode Island', 'SC': 'South Carolina',
    'SD': 'South Dakota', 'TN': 'Tennessee', 'TX': 'Texas', 'UT': 'Utah',
    'VT': 'Vermont', 'VA': 'Virginia', 'WA': 'Washington', 'WV': 'West Virginia',
    'WI': 'Wisconsin', 'WY': 'Wyoming',
    'PR': 'Puerto Rico', 'VI': 'Virgin Islands', 'GU': 'Guam', 'AS': 'American Samoa'
}

# Common nautical abbreviations
NAUTICAL_ABBREVIATIONS = {
    'ICW': 'Intracoastal Waterway',
    'AICW': 'Atlantic Intracoastal Waterway',
    'GICW': 'Gulf Intracoastal Waterway',
    'COTP': 'Captain of the Port',
    'USCG': 'US Coast Guard',
}


def extract_state_from_port_name(port_name: str) -> Tuple[str, Optional[str]]:
    """
    Extract state/territory code from port name.
    Returns (cleaned_name, state_code)
    
    Examples:
        "CHICAGO, IL" -> ("CHICAGO", "IL")
        "PR, SAN JUAN" -> ("SAN JUAN", "PR")
        "MIAMI" -> ("MIAMI", None)
    """
    # Pattern 1: State at end like "CHICAGO, IL"
    match = re.search(r',\s*([A-Z]{2})$', port_name)
    if match:
        state_code = match.group(1)
        if state_code in STATE_TERRITORY_MAP:
            cleaned = port_name[:match.start()].strip()
            return (cleaned, state_code)
    
    # Pattern 2: State at start like "PR, SAN JUAN" or "VI, ST THOMAS"
    match = re.match(r'^([A-Z]{2}),\s*(.+)$', port_name)
    if match:
        state_code = match.group(1)
        if state_code in STATE_TERRITORY_MAP:
            cleaned = match.group(2).strip()
            return (cleaned, state_code)
    
    # Pattern 3: Check zone name for state hints
    # This would need zone_name passed in, handle separately
    
    return (port_name, None)


def clean_port_name(port_name: str, zone_name: str) -> Tuple[str, Optional[str]]:
    """
    Clean up port name and extract state for better geocoding results.
    Returns (cleaned_name, state_code)
    """
    # First extract any state codes
    name, state_code = extract_state_from_port_name(port_name)
    
    # If no state found in port name, try to infer from zone
    if not state_code:
        state_code = ZONE_STATE.get(zone_name.strip().upper())
    
    # Expand abbreviations
    for abbr, expansion in NAUTICAL_ABBREVIATIONS.items():
        # Match whole word only
        name = re.sub(r'\b' + abbr + r'\b', expansion, name)
    
    # Common replacements for better results
    replacements = {
        'ST CROIX': 'Saint Croix',
        'ST THOMAS': 'Saint Thomas',
        'ST JOHN': 'Saint John',
        'ST ': 'Saint ',
        'MT ': 'Mount ',
        'PT ': 'Point ',
        'FT ': 'Fort ',
    }
    
    for old, new in replacements.items():
        if name.startswith(old):
            name = new + name[len(old):]
        else:
            name = name.replace(' ' + old, ' ' + new)
    
    return (name.strip(), state_code)


def build_search_query(port_name: str, zone_name: str) -> list:
    """
    Build multiple search queries to try, in order of specificity.
    This helps us find the port even if the exact name doesn't match.
    """
    clean_name, state_code = clean_port_name(port_name, zone_name)
    
    queries = []
    state_name = STATE_TERRITORY_MAP.get(state_code, '') if state_code else ''
    
    # If we have a state, use it prominently
    if state_name:
        # Try 1: Port name with state
        if not clean_name.lower().startswith('port'):
            queries.append(f"Port of {clean_name}, {state_name}, United States")
        queries.append(f"{clean_name}, {state_name}, United States")
        
        # Try 2: With harbor
        if 'harbor' not in clean_name.lower() and 'harbour' not in clean_name.lower():
            queries.append(f"{clean_name} Harbor, {state_name}, United States")
        
        # Try 3: Just city and state (for ports named after cities)
        if '-' in clean_name:
            main_city = clean_name.split('-')[0].strip()
            queries.append(f"{main_city}, {state_name}, United States")
    else:
        # No state - use generic searches (less accurate)
        # Try 1: Port name with "Port" prefix
        if not clean_name.lower().startswith('port'):
            queries.append(f"Port of {clean_name}, United States")
        
        # Try 2: Exact name
        queries.append(f"{clean_name}, United States")
        
        # Try 3: Just the main city name (for ports like "HOUSTON-GALVESTON")
        if '-' in clean_name:
            main_city = clean_name.split('-')[0].strip()
            queries.append(f"Port of {main_city}, United States")
        
        # Try 4: Add "harbor" or "harbor entrance"
        if 'harbor' not in clean_name.lower():
            queries.append(f"{clean_name} Harbor, United States")
    
    return queries


def _sleep():
    time.sleep(DELAY_BETWEEN_REQUESTS + random.uniform(-DELAY_JITTER, DELAY_JITTER))


def geocode_candidates(query: str) -> List[Tuple[float, float, str]]:
    """Up to 5 Nominatim candidates for a query. Always rate-limited, success or not."""
    url = "https://nominatim.openstreetmap.org/search?" + urlencode(
        {"q": query, "format": "json", "limit": 5, "countrycodes": COUNTRY_CODES})
    try:
        resp = urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=15)
        data = json.loads(resp.read().decode())
        return [(float(d["lat"]), float(d["lon"]), d.get("display_name", "")) for d in data]
    except URLError as e:
        print(f"   ⚠️  Network error contacting Nominatim: {e}")
    except TimeoutError as e:
        print(f"   ⚠️  Nominatim request timed out: {e}")
    except (json.JSONDecodeError, KeyError, ValueError) as e:
        print(f"   ⚠️  Unexpected Nominatim response format: {e}")
    finally:
        _sleep()
    return []


def geocode_port(zone: str, name: str, log) -> Optional[Tuple[float, float, str]]:
    """First candidate, across all queries, that is plausible for the port's zone."""
    for query in build_search_query(name, zone):
        for lat, lon, label in geocode_candidates(query):
            ok, dist = coordinates.plausible_for_zone(zone, lat, lon)
            if ok:
                return lat, lon, f"{query} -> {label} ({dist:.0f} km from zone centre)"
            log.write(f"   rejected: {query} -> {label} ({dist:.0f} km from zone centre)\n")
    return None


def load_ports_from_db(db_path: str = "port_status.db") -> List[Tuple[str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("""SELECT z.zone_name, s.port_name FROM sub_ports s
                               JOIN cotp_zones z USING(zone_id) ORDER BY 1, 2""").fetchall()
    finally:
        conn.close()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Geocode ports into data/port_coordinates.json")
    parser.add_argument("--dry-run", action="store_true", help="Preview results without writing")
    parser.add_argument("--refresh", action="store_true",
                        help="Also re-geocode untrusted (nominatim/seed) entries")
    parser.add_argument("--limit", type=int, default=0, help="Stop after N ports (0 = no limit)")
    args = parser.parse_args()

    store = coordinates.load()
    todo = []
    for zone, name in load_ports_from_db():
        entry = store.get(coordinates.make_key(zone, name))
        if entry is None or (args.refresh and entry.get("source") not in coordinates.TRUSTED_SOURCES):
            todo.append((zone, name))
    if args.limit:
        todo = todo[:args.limit]
    print(f"🌍 {len(todo)} port(s) to geocode (≈{len(todo) * 4 * DELAY_BETWEEN_REQUESTS / 60:.0f} min worst case)")

    log_name = f"geocoding_log_{datetime.now():%Y%m%d_%H%M%S}.txt"
    found, failed = 0, []
    with open(log_name, "w", encoding="utf-8") as log:
        for i, (zone, name) in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {name} ({zone})")
            log.write(f"[{i}] {zone} | {name}\n")
            res = geocode_port(zone, name, log)
            if res:
                lat, lon, why = res
                print(f"   ✅ {lat:.4f}, {lon:.4f}")
                log.write(f"   accepted: {why}\n")
                if not args.dry_run:
                    store[coordinates.make_key(zone, name)] = {
                        "lat": round(lat, 6), "lon": round(lon, 6), "source": "nominatim"}
                    coordinates.save(store)     # save as we go: safe to interrupt
                found += 1
            else:
                print("   ❌ no plausible match")
                failed.append((zone, name))
        log.write(f"\nFound {found}, failed {len(failed)}\n")
        for zone, name in failed:
            log.write(f"   NEEDS MANUAL FIX: {zone} | {name}\n")

    print(f"\n✅ Found {found}/{len(todo)}  ❌ {len(failed)} need manual coordinates (see {log_name})")
    print("   Next: python3 generate_fix_checklist.py  or  python3 export_to_kml.py (Google Earth workflow)")


if __name__ == "__main__":
    main()

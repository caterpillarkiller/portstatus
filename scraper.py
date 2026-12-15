"""
Scraper for USCG NAVCEN port status data.
Fetches COTP zones AND their sub-port tables from https://www.navcen.uscg.gov/port-status

Hierarchy:
  COTP Zone (e.g. "CHARLESTON") -> sub-ports (e.g. "BEAUFORT", "GEORGETOWN", ...)

Each sub-port gets TWO separate fields (see classify()):
  status          OPEN | RESTRICTED | CLOSED | UNKNOWN   <- what the map colours by
  port_condition  WHISKEY | X-RAY | YANKEE | ZULU | None <- hurricane / heavy-weather
                                                           condition, only when NAVCEN states one
Coordinates come from data/port_coordinates.json (see coordinates.py).
"""

import re
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

import coordinates
from coordinates import COTP_COORDINATES  # noqa: F401  (re-exported for older imports)

# ---------------------------------------------------------------------------
# Status model
# ---------------------------------------------------------------------------
STATUS_SEVERITY = {"UNKNOWN": -1, "OPEN": 0, "RESTRICTED": 1, "CLOSED": 2}
CONDITION_SEVERITY = {None: 0, "WHISKEY": 1, "X-RAY": 2, "YANKEE": 3, "ZULU": 4}

# Phrases that mean "no restriction" and must NOT trigger RESTRICTED,
# e.g. Savannah's comment "OPEN NO RESTRICTIONS".
_NEGATED_RESTRICTION = re.compile(r"\b(NO|WITHOUT|NOT|NONE)\b[\s\-:]*(?:\w+\s+){0,2}RESTRICT", re.I)
_RESTRICTION = re.compile(r"RESTRICT", re.I)
_CLOSED = re.compile(r"\bCLOSED?\b|\bCLOSURE\b", re.I)
_SUSPENDED = re.compile(r"\bSUSPEND", re.I)
# Explicit port / heavy-weather condition names. Require "CONDITION"/"PORTCON"/"PHWC"
# context OR the bare word, but never match "WHISKEY" inside e.g. "PHWC WHISKEY RESET"
# without treating it as the condition (which it is: Port Heavy Weather Condition WHISKEY).
_CONDITION_WORDS = [("ZULU", "ZULU"), ("YANKEE", "YANKEE"), ("X-RAY", "X-RAY"),
                    ("XRAY", "X-RAY"), ("WHISKEY", "WHISKEY")]


def _has_restriction(text: str) -> bool:
    """True if text mentions restrictions in a non-negated way."""
    if not _RESTRICTION.search(text):
        return False
    stripped = _NEGATED_RESTRICTION.sub("", text)
    return bool(_RESTRICTION.search(stripped))


def extract_port_condition(text: str) -> Optional[str]:
    """Return the most severe hurricane/heavy-weather condition named in text, or None."""
    t = text.upper()
    found = None
    for word, code in _CONDITION_WORDS:
        if re.search(r"\b" + re.escape(word) + r"\b", t):
            if CONDITION_SEVERITY[code] > CONDITION_SEVERITY[found]:
                found = code
    return found


def classify(raw_status: str, comments: str = "") -> Tuple[str, Optional[str]]:
    """
    Map NAVCEN's Status + Comments columns to (status, port_condition).

        "Open"                                   -> ("OPEN", None)
        "Open" + "OPEN NO RESTRICTIONS"          -> ("OPEN", None)
        "Open with Restrictions"                 -> ("RESTRICTED", None)
        "Open" + "PHWC WHISKEY Reset"            -> ("RESTRICTED", "WHISKEY")
        "Closed - seasonal"                      -> ("CLOSED", None)
        "Closed" + "Port Condition ZULU"         -> ("CLOSED", "ZULU")
        ""                                       -> ("UNKNOWN", None)
    """
    s = (raw_status or "").strip()
    c = (comments or "").strip()
    both = f"{s} {c}"

    if not s and not c:
        return "UNKNOWN", None

    condition = extract_port_condition(both)

    # Status column wins when it is explicit
    s_up = s.upper()
    if _CLOSED.search(s_up) or _SUSPENDED.search(s_up):
        status = "CLOSED"
    elif _has_restriction(s_up):
        status = "RESTRICTED"
    elif s_up.startswith(("OPEN", "NORMAL")) or not s_up:
        status = "OPEN"
        # Comments can still reveal restrictions or a set condition
        if _has_restriction(c) or condition is not None:
            status = "RESTRICTED"
    else:
        # Unrecognised status text: be honest rather than guess "open"
        status = "RESTRICTED" if (_has_restriction(both) or condition) else "UNKNOWN"

    # Port condition ZULU means the port is closed to traffic
    if condition == "ZULU" and status != "CLOSED":
        status = "CLOSED"
    return status, condition


def worst_status(statuses: List[str]) -> str:
    """Most severe status in a list. UNKNOWN only wins if nothing else is known."""
    known = [s for s in statuses if s in STATUS_SEVERITY and s != "UNKNOWN"]
    if not known:
        return "UNKNOWN"
    return max(known, key=lambda s: STATUS_SEVERITY[s])


def worst_condition(conditions: List[Optional[str]]) -> Optional[str]:
    return max(conditions, key=lambda c: CONDITION_SEVERITY.get(c, 0), default=None)


def _normalise_marsec(text: str) -> Optional[str]:
    m = re.search(r"MARSEC[\s\-]*(?:LEVEL[\s\-]*)?([123])", text, re.I)
    return f"MARSEC {m.group(1)}" if m else None


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------
class NAVCENScraper:
    """Scraper for USCG NAVCEN port status — zones AND sub-ports."""

    BASE_URL = "https://www.navcen.uscg.gov/port-status"
    RATE_LIMIT_SECS = 1.0      # seconds between HTTP requests
    TIMEOUT_SECS = 20          # per-request timeout
    MAX_RETRIES = 3            # retry attempts on transient errors
    RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "USCG-Port-Status-Monitor/2.0 (+https://github.com/caterpillarkiller/portstatus)"
        })
        self.last_error: Optional[str] = None

    def _get(self, url: str, params: Optional[dict] = None) -> Optional[requests.Response]:
        """GET with retry + back-off. Records the last failure reason in self.last_error."""
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                resp = self.session.get(url, params=params, timeout=self.TIMEOUT_SECS)
                if resp.status_code in self.RETRYABLE_STATUS_CODES:
                    wait = 2 ** attempt
                    self.last_error = f"HTTP {resp.status_code}"
                    print(f"    ⚠️  HTTP {resp.status_code} — retry {attempt}/{self.MAX_RETRIES} in {wait}s")
                    time.sleep(wait)
                    continue
                if resp.status_code == 403:
                    # Not transient: the site is refusing automated requests. Don't hammer it.
                    self.last_error = "HTTP 403 Forbidden (NAVCEN is blocking this client)"
                    print(f"    ❌ {self.last_error}")
                    return None
                resp.raise_for_status()
                return resp
            except requests.exceptions.Timeout:
                self.last_error = "timeout"
                print(f"    ⚠️  Timeout — retry {attempt}/{self.MAX_RETRIES}")
                time.sleep(2 ** attempt)
            except requests.exceptions.RequestException as e:
                self.last_error = str(e)
                print(f"    ⚠️  {e} — retry {attempt}/{self.MAX_RETRIES}")
                time.sleep(2 ** attempt)
        return None

    def get_port_zones(self) -> List[Tuple[str, str]]:
        """
        Scrape the main page for zones. Returns [(display_name, zone_param), ...].
        zone_param is the exact ?zone= value from the link, which can differ from
        the link text.
        """
        resp = self._get(self.BASE_URL)
        if not resp:
            print("❌ Could not fetch main port-status page")
            return []

        soup = BeautifulSoup(resp.content, "html.parser")
        zones, seen = [], set()
        for link in soup.find_all("a", href=re.compile(r"port-status\?zone=")):
            name = link.get_text(strip=True)
            param = parse_qs(urlparse(link["href"]).query).get("zone", [name])[0]
            if name and param not in seen:
                seen.add(param)
                zones.append((name.upper(), param))
        print(f"✅ Found {len(zones)} COTP zones")
        return zones

    def scrape_zone(self, zone: str, zone_param: Optional[str] = None) -> Optional[Dict]:
        """
        Scrape one COTP zone page. Returns
        {
            "zone_name", "marsec_level", "sector_info", "source_url", "parse_ok",
            "sub_ports": [{"name", "raw_status", "status", "port_condition",
                           "comments", "last_changed", "latitude", "longitude",
                           "approx_location"}, ...]
        }
        or None if the page could not be fetched.
        """
        zone_param = zone_param or zone
        resp = self._get(self.BASE_URL, params={"zone": zone_param})
        if not resp:
            print(f"  ❌ Failed to fetch {zone}")
            return None
        source_url = resp.url

        soup = BeautifulSoup(resp.content, "html.parser")
        page_text = soup.get_text(" ")

        marsec_level = _normalise_marsec(page_text)

        sector_info = ""
        sector_match = re.search(r"SECTOR\s+[A-Z][\w .\-]+?\s*\(\d{2}-\d{5}\)", page_text)
        if sector_match:
            sector_info = " ".join(sector_match.group(0).split())

        sub_ports: List[Dict] = []
        approx_idx = 0
        table_found = False
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue
            header_text = rows[0].get_text().upper()
            if "PORT" not in header_text or "STATUS" not in header_text:
                continue
            table_found = True

            for row in rows[1:]:
                cols = row.find_all(["td", "th"])
                if len(cols) < 2:
                    continue
                raw_name = cols[0].get_text(" ", strip=True)
                raw_status = cols[1].get_text(" ", strip=True)
                raw_comments = cols[2].get_text(" ", strip=True) if len(cols) > 2 else ""
                raw_date = cols[3].get_text(" ", strip=True) if len(cols) > 3 else ""
                if not raw_name:
                    continue

                status, condition = classify(raw_status, raw_comments)

                known = coordinates.lookup(zone, raw_name)
                if known:
                    lat, lon, approx = known["lat"], known["lon"], False
                else:
                    pos = coordinates.approximate_position(zone, approx_idx)
                    approx_idx += 1
                    lat, lon, approx = pos["lat"], pos["lon"], True

                sub_ports.append({
                    "name": raw_name,
                    "raw_status": raw_status,
                    "status": status,
                    "port_condition": condition,
                    "comments": raw_comments,
                    "last_changed": raw_date,
                    "latitude": lat,
                    "longitude": lon,
                    "approx_location": approx,
                })
            break

        if not sub_ports:
            # Previously this invented a NORMAL/"open" port, which showed a
            # parsing failure as a green dot. Now it is explicitly UNKNOWN.
            print(f"    ⚠️  No sub-port table parsed for {zone} — marking zone UNKNOWN")

        if approx_idx:
            print(f"    ℹ️  {approx_idx} sub-port(s) in {zone} have no coordinates (approximate position used)")

        return {
            "zone_name": zone,
            "marsec_level": marsec_level,
            "sector_info": sector_info,
            "source_url": source_url,
            "parse_ok": table_found and bool(sub_ports),
            "sub_ports": sub_ports,
        }

    def scrape_all_zones(self) -> List[Dict]:
        """Scrape every COTP zone and its sub-ports."""
        zones = self.get_port_zones()
        if not zones:
            print("❌ No zones found — aborting")
            return []

        all_zones = []
        for i, (zone, param) in enumerate(zones, 1):
            print(f"[{i}/{len(zones)}] Scraping {zone}...")
            data = self.scrape_zone(zone, param)
            if data:
                all_zones.append(data)
                print(f"         ✅ {len(data['sub_ports'])} sub-port(s)")
            time.sleep(self.RATE_LIMIT_SECS)

        print(f"\n✅ Scraped {len(all_zones)}/{len(zones)} zones")
        return all_zones


if __name__ == "__main__":
    scraper = NAVCENScraper()
    print("=== Testing single zone: CHARLESTON ===\n")
    chs = scraper.scrape_zone("CHARLESTON")
    if chs:
        print(f"\nZone: {chs['zone_name']}  MARSEC: {chs['marsec_level']}")
        for sp in chs["sub_ports"]:
            print(f"  {sp['name']:25s} | {sp['status']:10s} | {sp['port_condition'] or '':8s} | {sp['comments'][:60]}")
    else:
        print(f"Fetch failed: {scraper.last_error}")

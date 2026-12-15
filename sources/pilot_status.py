"""
Pilot-association status (separate from the USCG port condition).

A port can be "USCG: OPEN" and "Pilots: SUSPENDED (fog)" at the same time.
No US pilot association publishes a machine-readable status feed, so reports
live in data/pilot_status.json. Today they're added by hand, e.g. after a call
to pilot dispatch or from a USCG VTS / GovDelivery email or a Moran "Port Alert".
Any future automated ingester (an email parser, AIS inference) should write
to the same file and format.

Report format (one object per event):
{
  "zone": "CHARLESTON",               # COTP zone, as on NAVCEN (required)
  "port": "CHARLESTON",               # sub-port name, or null for the whole zone
  "status": "SUSPENDED",              # SUSPENDED | RESTRICTED | OPEN
  "reason": "Dense fog",              # short, shown on the map
  "details": "Outbound first, then inbound when resumed",
  "start": "2026-12-05T23:00:00-05:00",   # ISO-8601 with offset (required)
  "end": null,                        # null while ongoing
  "source": "Charleston Branch Pilots dispatch (843) 577-6695",
  "source_url": "",
  "reported_by": "initials",
  "reported_at": "2026-12-05T23:30:00-05:00"
}

Safety rules (enforced here, so a forgotten entry can't mislead the map):
  • an ongoing report (end = null) older than STALE_AFTER_HOURS is dropped
  • ended reports are kept as history (last event shown in the popup)
"""

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import coordinates

FEED_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "data", "pilot_status.json")
STALE_AFTER_HOURS = 24
VALID_STATUSES = {"SUSPENDED", "RESTRICTED", "OPEN"}


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:          # refuse to guess a timezone
        return None
    return dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def load_reports(path: str = FEED_PATH) -> List[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as e:
        print(f"   ⚠️  {path} is not valid JSON ({e}) — pilot status skipped")
        return []
    return data.get("reports", []) if isinstance(data, dict) else []


def pilot_status_by_port(port_keys: List[str], now: Optional[datetime] = None,
                         path: str = FEED_PATH) -> Tuple[Dict[str, dict], List[str]]:
    """
    Returns ({ "ZONE|PORT": {"active": {...} | None, "last": {...} | None} }, warnings)
    for every port that has any report. Zone-wide reports (port = null) apply to
    every port in that zone.
    """
    now = now or datetime.now(timezone.utc)
    warnings: List[str] = []
    by_zone_ports: Dict[str, List[str]] = {}
    for k in port_keys:
        by_zone_ports.setdefault(k.split("|", 1)[0], []).append(k)

    out: Dict[str, dict] = {}
    for i, r in enumerate(load_reports(path)):
        zone = (r.get("zone") or "").strip().upper()
        status = (r.get("status") or "").strip().upper()
        start, end = _parse(r.get("start")), _parse(r.get("end"))
        if not zone or status not in VALID_STATUSES or not start:
            warnings.append(f"pilot report #{i} skipped: needs zone, status in {sorted(VALID_STATUSES)}, "
                            f"and a start time with a UTC offset")
            continue
        if r.get("end") and not end:
            warnings.append(f"pilot report #{i} skipped: end time needs a UTC offset")
            continue

        ongoing = start <= now and (end is None or now < end)
        if ongoing and end is None and now - start > timedelta(hours=STALE_AFTER_HOURS):
            warnings.append(f"pilot report #{i} ({zone}) has no end time and is over "
                            f"{STALE_AFTER_HOURS} h old — ignored. Add an end time.")
            continue
        if start > now:
            continue

        rec = {
            "status": status,
            "reason": r.get("reason") or "",
            "details": r.get("details") or "",
            "start": _iso(start),
            "end": _iso(end),
            "source": r.get("source") or "",
            "source_url": r.get("source_url") or "",
        }
        targets = ([coordinates.make_key(zone, r["port"])] if r.get("port")
                   else by_zone_ports.get(zone, []))
        for key in targets:
            slot = out.setdefault(key, {"active": None, "last": None})
            if ongoing and status != "OPEN":
                cur = slot["active"]
                if cur is None or rec["start"] > cur["start"]:
                    slot["active"] = rec
            elif not ongoing:
                cur = slot["last"]
                if cur is None or (rec["end"] or "") > (cur["end"] or ""):
                    slot["last"] = rec
    return out, warnings

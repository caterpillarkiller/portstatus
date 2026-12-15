"""
Export port status history to CSV.

    python export_history.py --type history [--days 30]   # every recorded status change
    python export_history.py --type summary               # current status of every port
    python export_history.py --type changes [--days 7]    # only rows where status changed

Note: since v3 the database records a row only when a port's status, condition,
comments or NAVCEN date change (not on every hourly scrape).
"""

import argparse
import csv
from datetime import datetime

from database import PortStatusDB, to_iso_utc

COLUMNS = {
    "history": ["recorded_at", "zone_name", "port_name", "status", "port_condition", "raw_status",
                "comments", "last_changed", "latitude", "longitude", "source_url"],
    "summary": ["zone_name", "port_name", "status", "port_condition", "raw_status", "comments",
                "last_changed", "status_since", "last_checked_at", "latitude", "longitude",
                "approx_location", "source_url"],
    "changes": ["change_time", "zone_name", "port_name", "old_status", "new_status"],
}


def _write(path, kind, rows):
    if not rows:
        print("❌ No data found")
        return
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS[kind], extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r = dict(r)
            for k in ("recorded_at", "status_since", "last_checked_at"):
                if k in r:
                    r[k] = to_iso_utc(r[k]) or ""
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in COLUMNS[kind]})
    print(f"✅ Exported {len(rows)} rows to {path}")


def main():
    ap = argparse.ArgumentParser(description="Export USCG port status history")
    ap.add_argument("--type", choices=list(COLUMNS), default="history")
    ap.add_argument("--output")
    ap.add_argument("--days", type=int, help="history: limit to last N days; changes: default 7")
    args = ap.parse_args()
    out = args.output or f"port_{args.type}_{datetime.now():%Y%m%d_%H%M%S}.csv"

    with PortStatusDB() as db:
        if args.type == "history":
            rows = db.get_all_history(days=args.days)
        elif args.type == "summary":
            rows = db.get_all_latest_statuses()
        else:
            rows = db.get_status_changes(days=args.days or 7)
    _write(out, args.type, rows)


if __name__ == "__main__":
    main()

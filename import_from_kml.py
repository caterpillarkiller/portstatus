#!/usr/bin/env python3
"""
Import corrected port coordinates from a KML file edited in Google Earth.

    python3 export_to_kml.py                      # ports.kml
    (drag pins in Google Earth, Save Place As -> corrected.kml)
    python3 import_from_kml.py corrected.kml --dry-run
    python3 import_from_kml.py corrected.kml

Only placemarks you actually MOVED (> MOVE_THRESHOLD_M from where they were
exported) are imported, so untouched placeholder pins are never mistaken for
verified locations. Imported entries get source "kml" in
data/port_coordinates.json and are never overwritten by the geocoder.

Port identity comes from the placemark's ExtendedData "key" (written by
export_to_kml.py). For older KML files without it, the parent folder name is
used as the zone.
"""

import argparse
import re
from xml.etree import ElementTree as ET

import coordinates

MOVE_THRESHOLD_M = 50
NS = "{http://www.opengis.net/kml/2.2}"


def _strip_ns(root):
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]


def parse_kml(path):
    """Yield dicts: key, zone, port, lat, lon, orig_lat, orig_lon (orig may be None)."""
    root = ET.parse(path).getroot()
    _strip_ns(root)
    parent_of = {c: p for p in root.iter() for c in p}

    for pm in root.iter("Placemark"):
        coord_el = pm.find(".//Point/coordinates")
        name_el = pm.find("name")
        if coord_el is None or not (coord_el.text or "").strip():
            continue
        parts = coord_el.text.strip().split(",")
        try:
            lon, lat = float(parts[0]), float(parts[1])
        except (IndexError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            print(f"   ⚠️  skipping {name_el.text if name_el is not None else '?'}: coordinates out of range")
            continue

        data = {d.get("name"): (d.findtext("value") or "") for d in pm.iter("Data")}
        name = re.sub(r"\s*⚠️.*$", "", (name_el.text or "") if name_el is not None else "").strip()
        zone = data.get("zone")
        if not zone:
            folder = parent_of.get(pm)
            fname = folder.findtext("name") if folder is not None else ""
            zone = re.sub(r"\s*\(\d+ ports?\).*$", "", fname or "").strip()
        port = data.get("port") or name
        if not zone or not port or zone.startswith("⚠️"):
            print(f"   ⚠️  skipping '{name}': can't tell which zone it belongs to (re-export with export_to_kml.py)")
            continue
        yield {
            "key": data.get("key") or coordinates.make_key(zone, port),
            "zone": zone, "port": port, "lat": lat, "lon": lon,
            "orig_lat": float(data["orig_lat"]) if data.get("orig_lat") else None,
            "orig_lon": float(data["orig_lon"]) if data.get("orig_lon") else None,
        }


def main():
    ap = argparse.ArgumentParser(description="Import corrected coordinates from a Google Earth KML")
    ap.add_argument("kml_file")
    ap.add_argument("--dry-run", action="store_true", help="Show what would change, write nothing")
    args = ap.parse_args()

    store = coordinates.load()
    changes, implausible = [], []
    for pm in parse_kml(args.kml_file):
        current = store.get(pm["key"])
        ref = ((pm["orig_lat"], pm["orig_lon"]) if pm["orig_lat"] is not None
               else ((current["lat"], current["lon"]) if current else None))
        if ref is not None and coordinates.distance_km(ref[0], ref[1], pm["lat"], pm["lon"]) * 1000 < MOVE_THRESHOLD_M:
            continue                                     # not moved
        ok, dist = coordinates.plausible_for_zone(pm["zone"], pm["lat"], pm["lon"])
        if not ok:
            implausible.append((pm, dist))
        moved_km = coordinates.distance_km(ref[0], ref[1], pm["lat"], pm["lon"]) if ref else None
        changes.append((pm, moved_km))

    if not changes:
        print("No moved placemarks found — nothing to import.")
        return
    print(f"{len(changes)} moved placemark(s):")
    for pm, moved in changes:
        print(f"   {pm['key']:60s} -> {pm['lat']:.5f}, {pm['lon']:.5f}"
              + (f"  (moved {moved:.1f} km)" if moved is not None else "  (new)"))
    for pm, dist in implausible:
        print(f"   ⚠️  {pm['key']} is {dist:.0f} km from its zone centre — double-check it (still imported)")

    if args.dry_run:
        print("\nDry run — nothing written. Re-run without --dry-run to save.")
        return
    for pm, _ in changes:
        store[pm["key"]] = {"lat": round(pm["lat"], 6), "lon": round(pm["lon"], 6), "source": "kml"}
    coordinates.save(store)
    print(f"\n✅ Saved {len(changes)} coordinate(s) to {coordinates.COORDS_PATH}")
    print("   Next: python3 update_ports.py --geojson-only   (then commit data/port_coordinates.json)")


if __name__ == "__main__":
    main()

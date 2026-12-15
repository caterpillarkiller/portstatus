#!/usr/bin/env python3
"""
Export ports to KML for Google Earth (coordinate-correction workflow).

  1. python3 export_to_kml.py                 -> ports.kml
  2. Open in Google Earth. Ports in the "⚠️ NEEDS COORDINATES" folder sit at
     placeholder positions near their zone centre. Drag each pin (and any
     wrongly placed one) to the right spot.
  3. Save: right-click the "USCG Port Status Monitor" document -> Save Place As -> .kml
  4. python3 import_from_kml.py corrected.kml --dry-run, then without --dry-run

Each placemark carries ExtendedData (key, zone, original lat/lon), so the
importer knows exactly which port it is and only imports pins you moved.
"""

import argparse
import json
from datetime import datetime
from xml.dom import minidom
from xml.etree.ElementTree import Element, SubElement, tostring

STYLES = {   # status -> (style id, icon)
    "OPEN": ("openStyle", "http://maps.google.com/mapfiles/kml/paddle/grn-circle.png"),
    "RESTRICTED": ("restrictedStyle", "http://maps.google.com/mapfiles/kml/paddle/ylw-circle.png"),
    "CLOSED": ("closedStyle", "http://maps.google.com/mapfiles/kml/paddle/red-circle.png"),
    "UNKNOWN": ("unknownStyle", "http://maps.google.com/mapfiles/kml/paddle/wht-circle.png"),
    "APPROX": ("approxStyle", "http://maps.google.com/mapfiles/kml/paddle/pink-stars.png"),
}


def load_sub_ports(path="api/ports.geojson"):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"❌ {path} not found — run python3 update_ports.py --geojson-only first")
        return None
    return [f for f in data["features"] if f["properties"].get("type") == "sub_port"]


def add_placemark(folder, feature):
    p = feature["properties"]
    lon, lat = feature["geometry"]["coordinates"]
    approx = p.get("approx_location", False)

    pm = SubElement(folder, "Placemark")
    SubElement(pm, "name").text = p["name"] + (" ⚠️ NEEDS COORDINATES" if approx else "")
    # Plain-text description (ElementTree escapes text, so no HTML/CDATA here)
    SubElement(pm, "description").text = (
        f"Zone: {p['zone_name']}\nStatus: {p.get('status', 'UNKNOWN')}\n"
        f"Coordinates: {lat:.6f}, {lon:.6f}\n"
        + ("PLACEHOLDER POSITION — drag this pin to the real port.\n" if approx else "")
        + (f"Comments: {p['comments']}" if p.get("comments") else ""))
    style = "APPROX" if approx else p.get("status", "UNKNOWN")
    SubElement(pm, "styleUrl").text = "#" + STYLES.get(style, STYLES["UNKNOWN"])[0]

    ext = SubElement(pm, "ExtendedData")
    for k, v in (("key", p.get("key") or f"{p['zone_name']}|{p['name']}".upper()),
                 ("zone", p["zone_name"]), ("port", p["name"]),
                 ("orig_lat", f"{lat:.6f}"), ("orig_lon", f"{lon:.6f}"),
                 ("approx", "1" if approx else "0")):
        d = SubElement(ext, "Data", name=k)
        SubElement(d, "value").text = v

    point = SubElement(pm, "Point")
    SubElement(point, "coordinates").text = f"{lon:.6f},{lat:.6f},0"


def export_to_kml(output_file="ports.kml"):
    subs = load_sub_ports()
    if subs is None:
        return False

    kml = Element("kml", xmlns="http://www.opengis.net/kml/2.2")
    doc = SubElement(kml, "Document")
    SubElement(doc, "name").text = "USCG Port Status Monitor"
    SubElement(doc, "description").text = f"Generated {datetime.now():%Y-%m-%d %H:%M}"
    for style_id, icon in STYLES.values():
        st = SubElement(doc, "Style", id=style_id)
        icon_style = SubElement(st, "IconStyle")
        SubElement(icon_style, "scale").text = "1.1"
        SubElement(SubElement(icon_style, "Icon"), "href").text = icon

    approx = [f for f in subs if f["properties"].get("approx_location")]
    if approx:
        folder = SubElement(doc, "Folder")
        SubElement(folder, "name").text = f"⚠️ NEEDS COORDINATES ({len(approx)} ports)"
        SubElement(folder, "open").text = "1"
        for f in sorted(approx, key=lambda f: (f["properties"]["zone_name"], f["properties"]["name"])):
            add_placemark(folder, f)

    by_zone = {}
    for f in subs:
        if not f["properties"].get("approx_location"):
            by_zone.setdefault(f["properties"]["zone_name"], []).append(f)
    for zone in sorted(by_zone):
        folder = SubElement(doc, "Folder")
        SubElement(folder, "name").text = f"{zone} ({len(by_zone[zone])} ports)"
        for f in sorted(by_zone[zone], key=lambda f: f["properties"]["name"]):
            add_placemark(folder, f)

    xml = minidom.parseString(tostring(kml, "utf-8")).toprettyxml(indent="  ")
    with open(output_file, "w", encoding="utf-8") as fh:
        fh.write(xml)

    print(f"✅ Exported {len(subs)} ports to {output_file} ({len(approx)} need coordinates)")
    print("   Drag pins to the right spot in Google Earth, save as KML, then run:")
    print(f"   python3 import_from_kml.py <saved>.kml --dry-run")
    return True


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Export ports to KML for Google Earth")
    ap.add_argument("--output", default="ports.kml")
    raise SystemExit(0 if export_to_kml(ap.parse_args().output) else 1)

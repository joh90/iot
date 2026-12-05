"""Build the /rain base map (Phase 11) from OpenStreetMap coastlines, once, on the PC.

    .venv/bin/python tools/make_basemap.py [--osm cached.json]

Writes iotbot/outside/assets/basemap_fill.png (land/sea) and basemap_lines.png (coastline and place
names, transparent), sized and placed exactly like the radar's island view (rainmap.MAP_W x MAP_H).
Data (c) OpenStreetMap contributors, ODbL; the caption credits it.

Land/sea: draw the coastline, then flood-fill the sea from points known to be water. OSM
coastlines are closed lines, so the fill stops at them.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from iotbot.outside import radar, rainmap  # noqa: E402

OVERPASS = ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter")
QUERY = '[out:json][timeout:90];way["natural"="coastline"](1.08,103.48,1.55,104.22);out geom;'
OUT = Path(__file__).resolve().parent.parent / "iotbot" / "outside" / "assets"
# Water seeds (lat, lon), open sea only: Singapore Strait, South China Sea, Malacca side. Both halves
# of the Johor Strait open to these, so they fill from them (a seed on land would flood the island)
SEA_SEEDS = [(1.205, 103.80), (1.24, 104.10), (1.30, 104.12), (1.20, 103.60), (1.25, 103.95)]
LAND_CHECKS = [(1.35, 103.82), (1.36, 103.99), (1.25, 103.83), (1.41, 103.96), (1.47, 103.76), (1.34, 103.70)]
PLACES = [("Tuas", 1.315, 103.645), ("Jurong", 1.338, 103.718), ("Woodlands", 1.437, 103.786),
          ("Yishun", 1.425, 103.838), ("Ang Mo Kio", 1.370, 103.849), ("Bukit Timah", 1.330, 103.790),
          ("City", 1.289, 103.851), ("Sentosa", 1.249, 103.830), ("Tampines", 1.352, 103.944),
          ("Changi", 1.357, 103.988), ("Pulau Ubin", 1.411, 103.958), ("Johor Bahru", 1.463, 103.758),
          ("Batam", 1.176, 104.030), ("Punggol", 1.404, 103.904)]


def xy(lat: float, lon: float) -> tuple[float, float]:
    x, y = radar.to_px(lat, lon)
    return (x - radar.ISLAND[0]) * rainmap.SCALE, (y - radar.ISLAND[1]) * rainmap.SCALE


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--osm", type=Path, help="cached Overpass JSON (fetched and saved if missing)")
    a = ap.parse_args()
    if a.osm and a.osm.exists():
        data = json.loads(a.osm.read_text())
    else:
        data = None
        for url in OVERPASS:
            try:
                r = httpx.post(url, data={"data": QUERY}, timeout=120,
                               headers={"User-Agent": "iotbot-basemap (home use)"})
                r.raise_for_status()
                data = r.json()
                break
            except (httpx.HTTPError, ValueError) as e:
                print(f"{url}: {e}")
        if data is None:
            sys.exit("no Overpass server answered")
        if a.osm:
            a.osm.write_text(json.dumps(data))
    ways = [[xy(p["lat"], p["lon"]) for p in w["geometry"]] for w in data["elements"] if w.get("geometry")]
    print(f"{len(ways)} coastline ways")
    w, h = rainmap.MAP_W, rainmap.MAP_H
    mask = Image.new("L", (w, h), 255)                     # 255 = land until filled
    d = ImageDraw.Draw(mask)
    for pts in ways:
        if len(pts) > 1:
            d.line(pts, fill=0, width=2 * rainmap.U)          # the flood barrier
    for lat, lon in SEA_SEEDS:
        x, y = (round(v) for v in xy(lat, lon))
        if 0 <= x < w and 0 <= y < h and mask.getpixel((x, y)) == 255:
            ImageDraw.floodfill(mask, (x, y), 128)
    fill = Image.new("RGB", (w, h), rainmap.LAND)
    sea = mask.point(lambda v: 255 if v == 128 else 0)
    fill.paste(rainmap.SEA, (0, 0, w, h), sea)
    for lat, lon in LAND_CHECKS:
        x, y = (round(v) for v in xy(lat, lon))
        if 0 <= x < w and 0 <= y < h and fill.getpixel((x, y)) != rainmap.LAND:
            sys.exit(f"land check {lat},{lon} came out as sea: a seed or a coastline gap floods the land")
    # Coastline drawn at 2x and shrunk: smooth (anti-aliased) edges, which ImageDraw lines lack
    ss = 2
    big = Image.new("RGBA", (w * ss, h * ss), (*rainmap.INK, 0))
    bd = ImageDraw.Draw(big)
    for pts in ways:
        if len(pts) > 1:
            bd.line([(x * ss, y * ss) for x, y in pts], fill=(*rainmap.INK, 255), width=ss * rainmap.U, joint="curve")
    lines = big.resize((w, h), Image.Resampling.LANCZOS)
    ld = ImageDraw.Draw(lines)
    font = rainmap._font(12 * rainmap.U)
    for name, lat, lon in PLACES:
        x, y = xy(lat, lon)
        if 0 <= x < w and 0 <= y < h:
            ld.text((x, y), name, font=font, fill=(*rainmap.INK, 255), anchor="mm", stroke_width=2 * rainmap.U,
                    stroke_fill=(*rainmap.WHITE, 255))
    ld.text((w - 6 * rainmap.U, h - 6 * rainmap.U), "(c) OpenStreetMap", font=rainmap._font(10 * rainmap.U),
            fill=(*rainmap.INK, 255), anchor="rs", stroke_width=2 * rainmap.U, stroke_fill=(*rainmap.WHITE, 255))
    OUT.mkdir(parents=True, exist_ok=True)
    fill.save(OUT / "basemap_fill.png", optimize=True)
    lines.save(OUT / "basemap_lines.png", optimize=True)
    land = sum(1 for p in fill.get_flattened_data() if p == rainmap.LAND) / (w * h)
    print(f"land share {land:.2f}; wrote {OUT}")


if __name__ == "__main__":
    main()

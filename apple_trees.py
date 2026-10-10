#!/usr/bin/env python3
"""
Extract coordinates of all Apple (Malus) trees from a TreePlotter Community
Engagement Map (cem.pg-cloud.com) customer site, e.g. /Rutgers.

How it works (reverse-engineered from the site's own network traffic):
  * Trees are served as Mapbox Vector Tiles (protobuf), layer name "trees":
        https://cem.pg-cloud.com/customers/<customer>/trees/{z}/{x}/{y}.pbf
    The source's maxzoom is 15, so z=15 gives the most precise coordinates.
  * Each feature is a Point with only coded properties:
        species_common (int code), dbh_exact, status, condition, photos
  * Species code -> name lookup is in:
        https://cem.pg-cloud.com/customers/<customer>/tree_map_config.json
    (fields[name == "species_common"].values[] = {value, alias}).
    "Apple" appears under several codes, so we match by name, not one code.
  * Tiles overlap (buffer), so the same tree can appear in neighbouring tiles;
    we de-duplicate on its exact position + attributes.

Usage:
  pip install requests mapbox-vector-tile
  python apple_trees.py --customer Rutgers --out apple_trees
  python apple_trees.py --customer Rutgers --exact-apple-only --alive-only

Offline test against tiles saved from a HAR file (files named z_x_y.pbf):
  python apple_trees.py --config tree_map_config.json --tile-dir tiles --zoom 12
"""
import argparse, csv, gzip, json, math, os, sys, time

import mapbox_vector_tile

BASE = "https://cem.pg-cloud.com"
LAYER = "trees"
EXTENT_DEFAULT = 4096
STATUS = {0: "Alive", 1: "Dead", 2: "Removed", 3: "Stump", 5: "Proposed Site - Medium"}


def tile_to_lonlat(z, x, y, px, py, extent):
    """px,py as returned by mapbox_vector_tile.decode (y already flipped: origin bottom-left)."""
    n = 2 ** z
    lon = (x + px / extent) / n * 360.0 - 180.0
    ty = y + (1 - py / extent)
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * ty / n))))
    return lon, lat


def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return x, y


def decode_tile(raw):
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return mapbox_vector_tile.decode(raw)


def load_config(args):
    if args.config:
        return json.load(open(args.config))
    import requests
    r = requests.get(f"{BASE}/customers/{args.customer}/tree_map_config.json", timeout=30)
    r.raise_for_status()
    return r.json()


def apple_codes(cfg, exact_only):
    field = next(f for f in cfg["fields"] if f["name"] == "species_common")
    codes = {}
    for v in field["values"]:
        name = (v.get("alias") or "").strip()
        low = name.lower()
        if (low == "apple") if exact_only else ("apple" in low):
            codes[v["value"]] = name
    return codes


def fetch_tiles(args, tiles):
    """Yield (z, x, y, raw_bytes) for tiles that exist."""
    if args.tile_dir:
        for (z, x, y) in tiles:
            p = os.path.join(args.tile_dir, f"{z}_{x}_{y}.pbf")
            if os.path.exists(p):
                yield z, x, y, open(p, "rb").read()
        return
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0"
    for (z, x, y) in tiles:
        url = f"{BASE}/customers/{args.customer}/trees/{z}/{x}/{y}.pbf"
        for attempt in range(3):
            try:
                r = s.get(url, timeout=30)
                break
            except requests.RequestException:
                time.sleep(1 + attempt)
        else:
            print(f"! failed {url}", file=sys.stderr)
            continue
        # Empty tiles come back as an HTML page (S3 SPA fallback) or 403/404.
        if r.status_code == 200 and "protobuf" in r.headers.get("content-type", ""):
            yield z, x, y, r.content
        time.sleep(args.delay)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--customer", default="Rutgers")
    ap.add_argument("--zoom", type=int, default=15, help="tile zoom (max 15 = most precise)")
    ap.add_argument("--bbox", type=float, nargs=4, metavar=("W", "S", "E", "N"),
                    default=[-74.50, 40.45, -74.40, 40.55],
                    help="lon/lat box to scan; widen it if the site covers more area")
    ap.add_argument("--exact-apple-only", action="store_true",
                    help='only species named exactly "Apple" (excludes crab/paradise apple)')
    ap.add_argument("--alive-only", action="store_true", help="drop Removed/Stump/Dead trees")
    ap.add_argument("--config", help="local tree_map_config.json (offline mode)")
    ap.add_argument("--tile-dir", help="folder of z_x_y.pbf files (offline mode)")
    ap.add_argument("--delay", type=float, default=0.1)
    ap.add_argument("--out", default="apple_trees")
    args = ap.parse_args()

    cfg = load_config(args)
    codes = apple_codes(cfg, args.exact_apple_only)
    print("Apple species codes:", codes)

    z = args.zoom
    w, s_, e, n = args.bbox
    x0, y1 = lonlat_to_tile(w, s_, z)
    x1, y0 = lonlat_to_tile(e, n, z)
    tiles = [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
    print(f"Scanning up to {len(tiles)} tiles at z{z}")

    seen, rows, total, ntiles = set(), [], 0, 0
    for z, x, y, raw in fetch_tiles(args, tiles):
        try:
            layer = decode_tile(raw)[LAYER]
        except Exception as ex:  # not a valid tile
            print(f"! bad tile {z}/{x}/{y}: {ex}", file=sys.stderr)
            continue
        ntiles += 1
        ext = layer.get("extent", EXTENT_DEFAULT)
        for ft in layer["features"]:
            total += 1
            p = ft["properties"]
            sp = p.get("species_common")
            if sp not in codes:
                continue
            px, py = ft["geometry"]["coordinates"]
            # Global integer grid position -> identical for the same tree in neighbouring tiles.
            gx, gy = x * ext + px, y * ext + (ext - py)
            key = (gx, gy, sp, p.get("dbh_exact"), p.get("status"), p.get("condition"))
            if key in seen:
                continue
            seen.add(key)
            if args.alive_only and p.get("status") != 0:
                continue
            lon, lat = tile_to_lonlat(z, x, y, px, py, ext)
            rows.append({
                "latitude": round(lat, 7), "longitude": round(lon, 7),
                "species_code": sp, "species": codes[sp],
                "dbh_in": p.get("dbh_exact"),
                "status": STATUS.get(p.get("status"), p.get("status")),
                "condition": p.get("condition"),
                "has_photos": bool(p.get("photos")),
            })

    rows.sort(key=lambda r: (r["latitude"], r["longitude"]))
    print(f"{ntiles} tiles read, {total} tree features scanned, {len(rows)} apple trees")

    with open(args.out + ".csv", "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["latitude", "longitude"])
        wr.writeheader(); wr.writerows(rows)
    geo = {"type": "FeatureCollection", "features": [
        {"type": "Feature",
         "geometry": {"type": "Point", "coordinates": [r["longitude"], r["latitude"]]},
         "properties": {k: v for k, v in r.items() if k not in ("latitude", "longitude")}}
        for r in rows]}
    json.dump(geo, open(args.out + ".geojson", "w"))
    print(f"Wrote {args.out}.csv and {args.out}.geojson")


if __name__ == "__main__":
    main()
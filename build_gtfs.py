import argparse
import ast
import csv
import json
import math
import os
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime, timedelta

CITIES_URL = "https://ru.busti.me/api/countries_with_places/"
DUMP_URL_TPL = "https://ru.busti.me/static/other/db/v8/{city_id}-{dump_ver}.json"
AVG_SPEED_KMH = 22.0

TTYPE_TO_GTFS = {
    0: 3,   # Bus
    1: 11,  # Trolleybus
    2: 0,   # Tram
    3: 3,   # Bus taxi
    4: 4,   # Ferry
    5: 3,   # Intercity bus
    6: 2,   # Rail
    7: 1,   # Subway
}

def clean_text(val):
    if val is None:
        return ""
    return " ".join(str(val).splitlines()).strip()

def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))

def add_seconds_to_gtfs_time(hhmm_str, offset_sec):
    parts = hhmm_str.strip().split(":")
    h, m = int(parts[0]), int(parts[1])
    total_sec = h * 3600 + m * 60 + int(offset_sec)
    return f"{total_sec // 3600:02d}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d}"

def fetch_json(url, retries=3, timeout=30):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "bustime-gtfs-exporter/1.0"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 * attempt)
    raise last_err

def main():
    parser = argparse.ArgumentParser(description="Export static Bustime dumps to GTFS.")
    parser.add_argument(
        "--country",
        default="ru",
        help="Country code from countries_with_places API (default: ru)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit number of cities (useful for testing)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output zip path (default: bustime_<country>_gtfs.zip)",
    )
    args = parser.parse_args()

    country_code = args.country.lower().strip()
    output_zip = args.output or f"bustime_{country_code}_gtfs.zip"

    print(f"Fetching city list for '{country_code}'...")
    all_data = fetch_json(CITIES_URL)
    country_block = all_data.get(country_code)
    if not country_block:
        available = ", ".join(sorted(all_data.keys()))
        raise SystemExit(f"Country '{country_code}' not found. Available: {available}")

    feed_lang = country_block.get("language") or country_code
    cities = [
        c for c in country_block.get("cities", [])
        if c.get("buses_count", 0) > 0 and c.get("stops_count", 0) > 0
    ]
    print(f"Found {len(cities)} cities with buses and stops in '{country_code}'.")
    if args.limit:
        cities = cities[:args.limit]
        print(f"Test mode: processing first {args.limit} cities.")

    today = datetime.now()
    start_date = today.strftime("%Y%m%d")
    end_date = (today + timedelta(days=90)).strftime("%Y%m%d")

    gtfs_files = [
        "agency.txt",
        "stops.txt",
        "routes.txt",
        "calendar.txt",
        "shapes.txt",
        "trips.txt",
        "stop_times.txt",
        "feed_info.txt",
    ]

    seen_masks = set()
    total_trips = 0
    ok_cities = 0
    failed_cities = []

    with tempfile.TemporaryDirectory() as tmpdir:
        handles = {
            name: open(os.path.join(tmpdir, name), "w", encoding="utf-8", newline="")
            for name in gtfs_files
        }
        writers = {
            name: csv.writer(f, lineterminator="\n") for name, f in handles.items()
        }

        try:
            writers["agency.txt"].writerow(["agency_id", "agency_name", "agency_url", "agency_timezone"])
            writers["stops.txt"].writerow(["stop_id", "stop_name", "stop_lat", "stop_lon"])
            writers["routes.txt"].writerow(["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"])
            writers["calendar.txt"].writerow(["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"])
            writers["shapes.txt"].writerow(["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"])
            writers["trips.txt"].writerow(["route_id", "service_id", "trip_id", "direction_id", "shape_id"])
            writers["stop_times.txt"].writerow(["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"])
            writers["feed_info.txt"].writerow(["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date", "feed_end_date", "feed_version"])
            writers["feed_info.txt"].writerow(["Bustime GTFS Export", "https://busti.me/", feed_lang, start_date, end_date, start_date])

            for idx_c, c in enumerate(cities, 1):
                cid = c["id"]
                dump_ver = c.get("dump_version", 0)
                tz = c.get("timezone") or "UTC"
                name = c.get("name", str(cid))
                url = DUMP_URL_TPL.format(city_id=cid, dump_ver=dump_ver)

                try:
                    data = fetch_json(url)
                except Exception as e:
                    print(f"[{idx_c}/{len(cities)}] {name} ({cid}): download failed ({e})")
                    failed_cities.append((cid, name, str(e)))
                    continue

                def col(sec, field):
                    return data[f"{sec}__meta"]["fields"].index(field)

                trips_raw = data.get("trip", [])
                if not trips_raw:
                    print(f"[{idx_c}/{len(cities)}] {name} ({cid}): no trips, skipped")
                    continue

                # Agency
                agency_ids = set()
                for pid, row in data.get("busprovider", {}).items():
                    a_id = f"{cid}_{pid}"
                    a_name = clean_text(row[col("busprovider", "name")]) or f"Provider {pid}"
                    a_url = clean_text(row[col("busprovider", "www")]) or "https://busti.me/"
                    if not a_url.startswith("http"):
                        a_url = "https://" + a_url
                    writers["agency.txt"].writerow([a_id, a_name, a_url, tz])
                    agency_ids.add(a_id)
                fallback_agency = f"{cid}_default"
                writers["agency.txt"].writerow([fallback_agency, f"Bustime {name}", "https://busti.me/", tz])

                # Stops
                stops_coords = {}
                for sid, row in data.get("nbusstop", {}).items():
                    s_name = clean_text(row[col("nbusstop", "name")]) or f"Stop {sid}"
                    lon = row[col("nbusstop", "point_x")]
                    lat = row[col("nbusstop", "point_y")]
                    if lat is None or lon is None:
                        continue
                    s_id = f"{cid}_{sid}"
                    stops_coords[int(sid)] = (float(lat), float(lon), s_id)
                    writers["stops.txt"].writerow([s_id, s_name, f"{float(lat):.6f}", f"{float(lon):.6f}"])

                # Route stops order + interpolated offsets
                route_stops = {}
                i_rb = col("route", "bus_id")
                i_rs = col("route", "busstop_id")
                i_rd = col("route", "direction")
                i_ro = col("route", "order")
                for _, row in data.get("route", {}).items():
                    bid, sid, direction, order = row[i_rb], row[i_rs], row[i_rd], row[i_ro]
                    if sid in stops_coords:
                        route_stops.setdefault((int(bid), int(direction)), []).append((int(order), int(sid)))

                route_offsets = {}
                for key, slist in route_stops.items():
                    slist.sort(key=lambda x: x[0])
                    ordered = [s for _, s in slist]
                    offsets = [0.0]
                    for i in range(1, len(ordered)):
                        lat1, lon1, _ = stops_coords[ordered[i - 1]]
                        lat2, lon2, _ = stops_coords[ordered[i]]
                        dt = (haversine_km(lat1, lon1, lat2, lon2) / AVG_SPEED_KMH) * 3600.0 + 15.0
                        offsets.append(offsets[-1] + max(dt, 30.0))
                    route_offsets[key] = (ordered, offsets)

                # Shapes
                valid_shapes = set()
                i_rl_line = col("routeline", "line")
                for rl_key, row in data.get("routeline", {}).items():
                    raw_line = row[i_rl_line]
                    if not raw_line:
                        continue
                    try:
                        pts = ast.literal_eval(raw_line)
                    except Exception:
                        continue
                    if len(pts) < 2:
                        continue
                    sh_id = f"{cid}_{rl_key}"
                    valid_shapes.add(sh_id)
                    for seq, (lon, lat) in enumerate(pts):
                        writers["shapes.txt"].writerow([sh_id, f"{float(lat):.6f}", f"{float(lon):.6f}", seq])

                # Routes
                valid_routes = set()
                i_bn = col("bus", "name")
                i_bt = col("bus", "ttype")
                i_bp = col("bus", "provider_id")
                i_bd = col("bus", "description")
                for bid, row in data.get("bus", {}).items():
                    a_id = f"{cid}_{row[i_bp]}" if row[i_bp] is not None else fallback_agency
                    if a_id not in agency_ids:
                        a_id = fallback_agency
                    short_name = clean_text(row[i_bn]) or str(bid)
                    long_name = clean_text(row[i_bd])
                    if long_name == short_name:
                        long_name = ""
                    r_id = f"{cid}_{bid}"
                    writers["routes.txt"].writerow([r_id, a_id, short_name, long_name, TTYPE_TO_GTFS.get(row[i_bt], 3)])
                    valid_routes.add(int(bid))

                # Trips & stop_times (deduplicated)
                city_trips = 0
                seen_city_trips = set()
                i_tb = col("trip", "bus_id")
                i_td = col("trip", "direction")
                i_tm = col("trip", "mask")
                i_tt = col("trip", "time")
                for t in trips_raw:
                    bid, direction = t[i_tb], t[i_td]
                    mask = str(t[i_tm] or "1111111")
                    start_time = str(t[i_tt] or "").strip()
                    if bid not in valid_routes or not start_time or ":" not in start_time:
                        continue
                    if len(mask) != 7 or any(ch not in "01" for ch in mask):
                        continue
                    key = (int(bid), int(direction))
                    if key not in route_offsets:
                        continue
                    ordered, offsets = route_offsets[key]
                    if len(ordered) < 2:
                        continue

                    dedup_key = (int(bid), int(direction), mask, start_time)
                    if dedup_key in seen_city_trips:
                        continue
                    seen_city_trips.add(dedup_key)

                    if mask not in seen_masks:
                        seen_masks.add(mask)
                        writers["calendar.txt"].writerow([mask, *list(mask), start_date, end_date])

                    trip_id = f"{cid}_{bid}_{direction}_{mask}_{start_time.replace(':', '')}_{city_trips}"
                    sh_id = f"{cid}_{bid}_{direction}"
                    if sh_id not in valid_shapes:
                        sh_id = ""
                    writers["trips.txt"].writerow([f"{cid}_{bid}", mask, trip_id, direction, sh_id])
                    for seq, (sid, off) in enumerate(zip(ordered, offsets)):
                        t_str = add_seconds_to_gtfs_time(start_time, off)
                        writers["stop_times.txt"].writerow([trip_id, t_str, t_str, stops_coords[sid][2], seq])
                    city_trips += 1
                    total_trips += 1

                if city_trips > 0:
                    ok_cities += 1
                print(f"[{idx_c}/{len(cities)}] {name} ({cid}): added {city_trips} trips")
                time.sleep(0.2)
        finally:
            for f in handles.values():
                f.close()

        print(f"Packing {output_zip}...")
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in gtfs_files:
                zf.write(os.path.join(tmpdir, name), arcname=name)

    print(f"\nDone! Saved to {output_zip}")
    print(f"Cities with schedules: {ok_cities}, total trips: {total_trips}")
    if failed_cities:
        print(f"Failed ({len(failed_cities)}): {[x[1] for x in failed_cities]}")

if __name__ == "__main__":
    main()

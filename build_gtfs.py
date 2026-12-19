import argparse
import ast
import csv
import json
import math
import os
import re
import tempfile
import time
import urllib.request
from urllib.parse import urlparse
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

FALLBACK_URL = "https://busti.me/"
LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
KNOWN_TLDS = {
    "ru", "su", "com", "org", "net", "info", "biz", "me", "io", "pro",
    "travel", "aero", "city", "site", "online", "tech", "store", "club",
    "xn--p1ai", "xn--80adxhks", "xn--80asehdb", "xn--80aswg", "xn--p1acf",
}

def clean_url(val):
    s = clean_text(val)
    if not s:
        return FALLBACK_URL
    if not s.startswith(("http://", "https://")):
        s = "https://" + s
    try:
        s.encode("ascii")
    except UnicodeEncodeError:
        return FALLBACK_URL
    if any(ch.isspace() for ch in s):
        return FALLBACK_URL
    try:
        parsed = urlparse(s)
    except ValueError:
        return FALLBACK_URL
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return FALLBACK_URL
    if "@" in parsed.netloc or "$" in parsed.netloc:
        return FALLBACK_URL
    host = parsed.hostname or ""
    if not host or "." not in host:
        return FALLBACK_URL
    labels = host.split(".")
    if any(not LABEL_RE.match(lbl) for lbl in labels):
        return FALLBACK_URL
    tld = labels[-1].lower()
    if tld not in KNOWN_TLDS and not (len(tld) == 2 and tld.isalpha()):
        return FALLBACK_URL
    return s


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

def sanitize_slug(name):
    return re.sub(r'[^a-zA-Z0-9_-]', '_', name.lower())

def process_city_group(country_code, tz_name, cities, output_zip, feed_lang):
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
            writers["feed_info.txt"].writerow([f"Bustime GTFS ({tz_name})", "https://busti.me/", feed_lang, start_date, end_date, start_date])

            for idx_c, c in enumerate(cities, 1):
                cid = c["id"]
                dump_ver = c.get("dump_version", 0)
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
                    continue

                # Agency
                agency_ids = set()
                for pid, row in data.get("busprovider", {}).items():
                    a_id = f"{cid}_{pid}"
                    a_name = clean_text(row[col("busprovider", "name")]) or f"Provider {pid}"
                    a_url = clean_url(row[col("busprovider", "www")])
                    writers["agency.txt"].writerow([a_id, a_name, a_url, tz_name])
                    agency_ids.add(a_id)
                fallback_agency = f"{cid}_default"
                writers["agency.txt"].writerow([fallback_agency, f"Bustime {clean_text(name)}", "https://busti.me/", tz_name])

                # Stops
                stops_coords = {}
                for sid, row in data.get("nbusstop", {}).items():
                    s_name = clean_text(row[col("nbusstop", "name")]) or f"Stop {sid}"
                    lon = row[col("nbusstop", "point_x")]
                    lat = row[col("nbusstop", "point_y")]
                    if lat is None or lon is None:
                        continue
                    if abs(float(lat)) < 0.1 and abs(float(lon)) < 0.1:
                        continue
                    s_id = f"{cid}_{sid}"
                    stops_coords[int(sid)] = (float(lat), float(lon), s_id)
                    writers["stops.txt"].writerow([s_id, s_name, f"{float(lat):.6f}", f"{float(lon):.6f}"])

                # Route stops order + offsets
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
                    valid_pts = [(lon, lat) for lon, lat in pts if not (abs(float(lat)) < 0.1 and abs(float(lon)) < 0.1)]
                    if len(valid_pts) < 2:
                        continue
                    for seq, (lon, lat) in enumerate(valid_pts):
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

                # Trips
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
                    if len(mask) != 7 or any(ch not in "01" for ch in mask) or mask == "0000000":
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

                    # skip routes which time goes beyond gtfsclean limits
                    try:
                        h_s, m_s = int(start_time.split(":")[0]), int(start_time.split(":")[1])
                        if h_s * 3600 + m_s * 60 + offsets[-1] >= 127 * 3600:
                            continue
                    except Exception:
                        continue

                    gtfs_dir = int(direction) if int(direction) in (0, 1) else 0

                    trip_id = f"{cid}_{bid}_{direction}_{mask}_{start_time.replace(':', '')}_{city_trips}"
                    sh_id = f"{cid}_{bid}_{direction}"
                    if sh_id not in valid_shapes:
                        sh_id = ""
                    writers["trips.txt"].writerow([f"{cid}_{bid}", mask, trip_id, gtfs_dir, sh_id])
                    for seq, (sid, off) in enumerate(zip(ordered, offsets)):
                        t_str = add_seconds_to_gtfs_time(start_time, off)
                        writers["stop_times.txt"].writerow([trip_id, t_str, t_str, stops_coords[sid][2], seq])
                    city_trips += 1
                    total_trips += 1

                if city_trips > 0:
                    ok_cities += 1
                time.sleep(0.05)
        finally:
            for f in handles.values():
                f.close()

        if total_trips > 0:
            print(f"[{tz_name}] Packing {output_zip} ({ok_cities} cities, {total_trips} trips)...")
            with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for name in gtfs_files:
                    zf.write(os.path.join(tmpdir, name), arcname=name)
            return output_zip
        else:
            print(f"[{tz_name}] No trips found, skipping zip generation.")
            return None

def main():
    parser = argparse.ArgumentParser(description="Export static Bustime dumps to GTFS.")
    parser.add_argument("--country", default="ru", help="Country code (default: ru)")
    parser.add_argument("--timezone", default=None, help="Filter to specific timezone (e.g. Europe/Moscow)")
    parser.add_argument("--group-by-tz", action="store_true", help="Generate one GTFS zip per timezone")
    args = parser.parse_args()

    country_code = args.country.lower().strip()
    all_data = fetch_json(CITIES_URL)
    country_block = all_data.get(country_code)
    if not country_block:
        raise SystemExit(f"Country '{country_code}' not found.")

    feed_lang = country_block.get("language") or country_code
    cities = [
        c for c in country_block.get("cities", [])
        if c.get("buses_count", 0) > 0 and c.get("stops_count", 0) > 0
    ]

    tz_groups = {}
    for c in cities:
        tz = c.get("timezone") or "UTC"
        tz_groups.setdefault(tz, []).append(c)

    print(f"Total cities in '{country_code}': {len(cities)} across {len(tz_groups)} timezones.")

    if args.timezone:
        if args.timezone not in tz_groups:
            raise SystemExit(f"Timezone {args.timezone} not found.")
        tz_slug = sanitize_slug(args.timezone.split('/')[-1])
        out_name = f"bustime_{country_code}_{tz_slug}_gtfs.zip"
        process_city_group(country_code, args.timezone, tz_groups[args.timezone], out_name, feed_lang)
    elif args.group_by_tz:
        for tz_name, group in sorted(tz_groups.items()):
            tz_slug = sanitize_slug(tz_name.split('/')[-1])
            out_name = f"bustime_{country_code}_{tz_slug}_gtfs.zip"
            process_city_group(country_code, tz_name, group, out_name, feed_lang)
    else:
        # Default single bundle if not grouped
        out_name = f"bustime_{country_code}_gtfs.zip"
        process_city_group(country_code, "Europe/Moscow", cities, out_name, feed_lang)

if __name__ == "__main__":
    main()

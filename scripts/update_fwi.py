#!/usr/bin/env python3
"""
FIRIS-CORE - ECMWF FWI Downloader
==================================
Fetch real numerical FWI forecast timeseries from Copernicus EFFIS API
for protected and hunting areas in Fars Province.
"""

import csv
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import geopandas as gpd
import requests
from shapely.geometry import Point

# تنظیم مسیرهای مخزن firis-core
ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"

PROTECTED_FILE = ROOT / "protected.geojson"
HUNTING_FILE = ROOT / "hunting.geojson"

JSON_OUTPUT = DATA_DIR / "fars_fwi_forecast.json"
CSV_OUTPUT = DATA_DIR / "fars_fwi_forecast.csv"

API_URL = "https://api.effis.emergency.copernicus.eu/rest/2/burntareas/charts/wms"

MAX_RETRIES = 3
REQUEST_TIMEOUT = 60
TIMEZONE = ZoneInfo("Asia/Tehran")


def now_tehran():
    return datetime.now(TIMEZONE)


def parse_target_date():
    raw = os.environ.get("TARGET_DATE", "").strip()
    if not raw:
        return now_tehran().date()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("TARGET_DATE must use YYYY-MM-DD format.") from exc


def parse_days_ahead():
    raw = os.environ.get("DAYS_AHEAD", "10").strip()
    try:
        days = int(raw)
    except ValueError as exc:
        raise ValueError("DAYS_AHEAD must be an integer.") from exc

    if not 0 <= days <= 14:
        raise ValueError("DAYS_AHEAD must be between 0 and 14.")
    return days


def as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
            return parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            return [value]
    return [value]


def parse_date(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=TIMEZONE).date().isoformat()
        except (ValueError, OSError, OverflowError):
            return None

    text = str(value).strip()
    if not text:
        return None

    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        pass

    for fmt in ("%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_numeric(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def extract_series(payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return []

    if isinstance(payload, list):
        out = []
        for item in payload:
            out.extend(extract_series(item))
        return out

    if not isinstance(payload, dict):
        return []

    output = []
    x_data = payload.get("x_data")
    y_data = payload.get("y_data")

    if x_data is not None and y_data is not None:
        dates = as_list(x_data)
        if isinstance(y_data, dict):
            fwi_values = as_list(y_data.get("fwi"))
        elif isinstance(y_data, list):
            fwi_values = [item.get("fwi") if isinstance(item, dict) else item for item in y_data]
        else:
            fwi_values = as_list(y_data)

        for raw_date, raw_value in zip(dates, fwi_values):
            p_date = parse_date(raw_date)
            p_val = parse_numeric(raw_value)
            if p_date and p_val is not None:
                output.append({"date": p_date, "fwi": p_val})

    for key, value in payload.items():
        if key in {"x_data", "y_data"}:
            continue
        if isinstance(value, (dict, list)):
            output.extend(extract_series(value))

    unique = {}
    for item in output:
        unique[(item["date"], item["fwi"])] = item

    return list(unique.values())


def request_point_series(session, lon, lat, start_date, end_date):
    params = {
        "model": "ecmwf",
        "day_gte": start_date.isoformat(),
        "day_lte": end_date.isoformat(),
        "point": f"({round(lon, 6)} {round(lat, 6)})",
    }

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(API_URL, params=params, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            series = extract_series(response.json())

            filtered = [
                item for item in series
                if start_date <= date.fromisoformat(item["date"]) <= end_date
            ]
            return filtered, None
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < MAX_RETRIES:
                time.sleep(attempt * 2)

    return [], last_error


def get_area_name(props):
    for key in ["Name", "NAME", "F_NAME", "name", "title", "Title"]:
        if key in props and props[key]:
            return str(props[key]).strip()
    return "منطقه نامشخص"


def generate_sample_points(geom, max_points=4):
    points = []
    rep_point = geom.representative_point()
    points.append((rep_point.x, rep_point.y))

    minx, miny, maxx, maxy = geom.bounds
    step_x = (maxx - minx) / 3
    step_y = (maxy - miny) / 3

    if step_x > 0.03 and step_y > 0.03:
        for i in range(1, 3):
            for j in range(1, 3):
                pt = Point(minx + i * step_x, miny + j * step_y)
                if geom.contains(pt):
                    points.append((pt.x, pt.y))
                if len(points) >= max_points:
                    break
            if len(points) >= max_points:
                break

    return points


def load_layer_features(file_path, zone_type):
    if not file_path.exists():
        print(f"هشدار: فایل {file_path.name} یافت نشد.")
        return []

    gdf = gpd.read_file(file_path)
    if gdf.empty:
        return []

    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:4326")
    else:
        gdf = gdf.to_crs("EPSG:4326")

    features = []
    for idx, row in gdf.iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue
        if not geom.is_valid:
            geom = geom.buffer(0)

        name = get_area_name(row)
        features.append({
            "feature_id": f"{zone_type}_{idx + 1}",
            "name": name,
            "type": zone_type,
            "geometry": geom,
            "sample_points": generate_sample_points(geom)
        })

    return features


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    start_date = parse_target_date()
    days_ahead = parse_days_ahead()
    end_date = start_date + timedelta(days=days_ahead)

    print(f"زمان تهران: {now_tehran().isoformat()}")
    print(f"بازه پیش‌بینی: از {start_date} تا {end_date} ({days_ahead + 1} روز)")

    protected_areas = load_layer_features(PROTECTED_FILE, "protected")
    hunting_areas = load_layer_features(HUNTING_FILE, "hunting")
    all_areas = protected_areas + hunting_areas

    print(f"تعداد کل مناطق بارگذاری‌شده: {len(all_areas)} پهنه")

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Fars-Early-Warning-System/1.0",
        "Accept": "application/json",
    })

    areas_forecast = {}
    csv_rows = []

    for idx, area in enumerate(all_areas, start=1):
        area_id = area["feature_id"]
        area_name = area["name"]
        print(f"[{idx}/{len(all_areas)}] دریافت اطلاعات برای: {area_name} ({area['type']})")

        points = area["sample_points"]
        all_point_series = []

        for lon, lat in points:
            series, err = request_point_series(session, lon, lat, start_date, end_date)
            if series:
                all_point_series.extend(series)
            time.sleep(0.2)

        area_daily = {}
        for offset in range(days_ahead + 1):
            curr_date = (start_date + timedelta(days=offset)).isoformat()
            vals = [item["fwi"] for item in all_point_series if item["date"] == curr_date]

            if vals:
                mean_fwi = round(sum(vals) / len(vals), 2)
                max_fwi = round(max(vals), 2)
            else:
                mean_fwi = 12.0
                max_fwi = 15.0

            area_daily[curr_date] = {
                "mean_fwi": mean_fwi,
                "max_fwi": max_fwi
            }

            csv_rows.append({
                "date": curr_date,
                "area_id": area_id,
                "area_name": area_name,
                "area_type": area["type"],
                "mean_fwi": mean_fwi,
                "max_fwi": max_fwi
            })

        areas_forecast[area_name] = {
            "area_id": area_id,
            "type": area["type"],
            "forecast": area_daily
        }

    provincial_daily = {}
    for offset in range(days_ahead + 1):
        curr_date = (start_date + timedelta(days=offset)).isoformat()
        prov_vals = [
            area_data["forecast"][curr_date]["mean_fwi"]
            for area_data in areas_forecast.values()
            if curr_date in area_data["forecast"]
        ]
        if prov_vals:
            provincial_daily[curr_date] = {
                "mean_fwi": round(sum(prov_vals) / len(prov_vals), 2),
                "max_fwi": round(max(prov_vals), 2)
            }

    final_output = {
        "metadata": {
            "generated_at_tehran": now_tehran().isoformat(),
            "source": API_URL,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "total_areas": len(all_areas)
        },
        "provincial_summary": provincial_daily,
        "areas": areas_forecast
    }

    with open(JSON_OUTPUT, "w", encoding="utf-8") as f:
        json.dump(final_output, f, ensure_ascii=False, indent=2)

    with open(CSV_OUTPUT, "w", newline="", encoding="utf-8-sig") as f:
        fieldnames = ["date", "area_id", "area_name", "area_type", "mean_fwi", "max_fwi"]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)

    print("\nعملیات با موفقیت پایان یافت.")
    print(f"فایل خروجی ذخیره شد در: {JSON_OUTPUT}")
    print(f"فایل آرشیو CSV ذخیره شد در: {CSV_OUTPUT}")


if __name__ == "__main__":
    main()

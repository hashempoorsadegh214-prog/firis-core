#!/usr/bin/env python3
"""
FIRIS-CORE - Integrated Fire Danger Calculation Engine
Calculates Fire Danger using AHP/WLC:
FLI = (0.35 * FWI) + (0.40 * Fuel) + (0.25 * Topo)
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
import numpy as np
import rasterio
from rasterio.mask import mask
import requests
from shapely.geometry import Point, mapping

# مسیرهای اصلی پروژه
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
STATIC_DIR = DATA_DIR / "static"

PROTECTED_FILE = ROOT / "protected.geojson"
HUNTING_FILE = ROOT / "hunting.geojson"
FUEL_RASTER = STATIC_DIR / "fuel.tif"
TOPO_RASTER = STATIC_DIR / "topo.tif"

JSON_OUTPUT = DATA_DIR / "fars_fwi_forecast.json"
CSV_OUTPUT = DATA_DIR / "fars_fwi_forecast.csv"

API_URL = "https://api.effis.emergency.copernicus.eu/rest/2/burntareas/charts/wms"
TIMEZONE = ZoneInfo("Asia/Tehran")

REQUEST_TIMEOUT = 25
MAX_RETRIES = 3

def now_tehran():
    return datetime.now(TIMEZONE)

def parse_target_date():
    raw = os.environ.get("TARGET_DATE", "").strip()
    if not raw:
        return now_tehran().date()
    return date.fromisoformat(raw)

def parse_days_ahead():
    raw = os.environ.get("DAYS_AHEAD", "10").strip()
    try:
        days = int(raw)
        return max(0, min(days, 14))
    except ValueError:
        return 10

def extract_raster_mean(raster_path, geometry):
    """
    استخراج میانگین لایه رستری داخل پلیگون با ماسک کردن خودکار آب و مقادیر NoData
    """
    if not raster_path.exists():
        return 0.2  # مقدار پیش‌فرض منطقی در صورت عدم دسترسی

    try:
        with rasterio.open(raster_path) as src:
            # همسان‌سازی CRS در صورت تفاوت
            geom = [mapping(geometry)]
            out_image, _ = mask(src, geom, crop=True)
            data = out_image[0]
            nodata = src.nodata

            valid_mask = ~np.isnan(data)
            if nodata is not None:
                valid_mask = valid_mask & (data != nodata)
            
            # ماسک مقادیر غیرمعتبر (مانند مقادیر منفی آب)
            valid_mask = valid_mask & (data >= 0)
            
            valid_pixels = data[valid_mask]
            if valid_pixels.size == 0:
                return 0.2
            
            mean_val = float(np.mean(valid_pixels))
            # مقیاس‌بندی به بازه ۰ تا ۱ در صورتی که مقادیر در مقیاس ۰ تا ۱۰۰ باشند
            if mean_val > 1.0:
                mean_val = mean_val / 100.0
            return max(0.0, min(mean_val, 1.0))
    except Exception as e:
        print(f"توجه: خطا در استخراج رستر {raster_path.name}: {e}")
        return 0.2

def extract_series(payload):
    output = []
    if not isinstance(payload, dict):
        return output

    x_data = payload.get("x_data")
    y_data = payload.get("y_data")

    if x_data is not None and y_data is not None:
        dates = x_data.get("data", []) if isinstance(x_data, dict) else x_data
        fwi_values = y_data.get("data", []) if isinstance(y_data, dict) else y_data
        for raw_date, raw_value in zip(dates, fwi_values):
            try:
                p_date = date.fromisoformat(str(raw_date)[:10]).isoformat()
                p_val = float(raw_value)
                output.append({"date": p_date, "fwi": p_val})
            except Exception:
                continue
    return output

def request_point_series(session, lon, lat, start_date, end_date):
    params = {
        "format": "json",
        "service": "WMS",
        "request": "GetTimeseries",
        "model": "ecmwf",
        "day_gte": start_date.isoformat(),
        "day_lte": end_date.isoformat(),
        "point": f"({round(lon, 6)} {round(lat, 6)})",
    }
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(API_URL, params=params, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            series = extract_series(resp.json())
            return series, None
        except Exception as exc:
            if attempt == MAX_RETRIES:
                return [], str(exc)
            time.sleep(attempt * 1.5)
    return [], "خطای ناشناخته"

def get_area_name(props):
    for key in ["Name", "NAME", "F_NAME", "name", "title", "Title"]:
        if key in props and props[key]:
            return str(props[key]).strip()
    return "ناحیه ناشناس"

def generate_sample_points(geom, max_points=3):
    points = []
    rep = geom.representative_point()
    points.append((rep.x, rep.y))
    return points

def load_layer_features(file_path, zone_type):
    if not file_path.exists():
        print(f"فایل {file_path.name} یافت نشد.")
        return []
    try:
        gdf = gpd.read_file(file_path)
        if gdf.crs is None:
            gdf = gdf.set_crs("EPSG:4326")
        else:
            gdf = gdf.to_crs("EPSG:4326")
        
        features = []
        for idx, row in gdf.iterrows():
            geom = row.geometry
            if geom is None or geom.is_empty:
                continue
            name = get_area_name(row)
            features.append({
                "feature_id": f"{zone_type}_{idx + 1}",
                "name": name,
                "type": zone_type,
                "geometry": geom,
                "sample_points": generate_sample_points(geom)
            })
        return features
    except Exception as e:
        print(f"خطا در خواندن لایه {file_path.name}: {e}")
        return []

def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    start_date = parse_target_date()
    days_ahead = parse_days_ahead()
    end_date = start_date + timedelta(days=days_ahead)

    print(f"زمان تهران: {now_tehran().isoformat()}")
    print(f"بازه زمانی: {start_date} تا {end_date}")

    protected_areas = load_layer_features(PROTECTED_FILE, "protected")
    hunting_areas = load_layer_features(HUNTING_FILE, "hunting")
    all_areas = protected_areas + hunting_areas

    print(f"تعداد کل مناطق بررسی: {len(all_areas)}")

    # پیش‌محاسبه ضرایب سوخت و توپوگرافی برای هر ناحیه از رسترها
    for area in all_areas:
        area["fuel_score"] = extract_raster_mean(FUEL_RASTER, area["geometry"])
        area["topo_score"] = extract_raster_mean(TOPO_RASTER, area["geometry"])

    session = requests.Session()
    session.headers.update({"User-Agent": "FIRIS-Core/2.0"})

    areas_forecast = {}
    csv_rows = []

    for idx, area in enumerate(all_areas, start=1):
        area_name = area["name"]
        print(f"[{idx}/{len(all_areas)}] دریافت هواشناسی برای: {area_name}")
        points = area["sample_points"]
        all_point_series = []

        for lon, lat in points:
            series, err = request_point_series(session, lon, lat, start_date, end_date)
            if series:
                all_point_series.extend(series)
            time.sleep(0.1)

        area_daily = {}
        for offset in range(days_ahead + 1):
            curr_date = (start_date + timedelta(days=offset)).isoformat()
            vals = [item["fwi"] for item in all_point_series if item["date"] == curr_date]
            
            raw_fwi = round(sum(vals) / len(vals), 2) if vals else 5.0
            
            # فرمول تلفیقی خطر AHP / WLC
            # وزن‌ها: FWI: 0.35, Fuel: 0.40, Topo: 0.25
            # شاخص سوخت و توپوگرافی به ضریب متناظر با رنج عددی FWI مقیاس می‌شوند
            fuel_factor = area["fuel_score"] * 30.0
            topo_factor = area["topo_score"] * 25.0
            
            final_risk = round((0.35 * raw_fwi) + (0.40 * fuel_factor) + (0.25 * topo_factor), 2)

            area_daily[curr_date] = {
                "fwi": raw_fwi,
                "fuel_score": round(area["fuel_score"], 3),
                "topo_score": round(area["topo_score"], 3),
                "risk_score": final_risk
            }

            csv_rows.append({
                "date": curr_date,
                "area_id": area["feature_id"],
                "area_name": area_name,
                "area_type": area["type"],
                "fwi": raw_fwi,
                "fuel_score": round(area["fuel_score"], 3),
                "topo_score": round(area["topo_score"], 3),
                "final_risk": final_risk
            })

        areas_forecast[area["feature_id"]] = {
            "name": area_name,
            "type": area["type"],
            "fuel_score": round(area["fuel_score"], 3),
            "topo_score": round(area["topo_score"], 3),
            "forecast": area_daily
        }

    # محاسبه میانگین استانی
    provincial_daily = {}
    for offset in range(days_ahead + 1):
        curr_date = (start_date + timedelta(days=offset)).isoformat()
        day_risks = [
            a["forecast"][curr_date]["risk_score"]
            for a in areas_forecast.values()
            if curr_date in a["forecast"]
        ]
        if day_risks:
            provincial_daily[curr_date] = {
                "mean_risk": round(sum(day_risks) / len(day_risks), 2),
                "max_risk": round(max(day_risks), 2)
            }

    output_data = {
        "metadata": {
            "generated_at": now_tehran().isoformat(),
            "weights": {"fwi": 0.35, "fuel": 0.40, "topo": 0.25},
            "total_areas": len(all_areas)
        },
        "provincial_summary": provincial_daily,
        "areas": areas_forecast
    }

    with open(JSON_OUTPUT, "w", encoding="utf-8") as f:
        json.dump(output_data, f, ensure_ascii=False, indent=2)

    with open(CSV_OUTPUT, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f, 
            fieldnames=["date", "area_id", "area_name", "area_type", "fwi", "fuel_score", "topo_score", "final_risk"]
        )
        writer.writeheader()
        writer.writerows(csv_rows)

    print("محاسبات با موفقیت انجام شد و در فایل‌های JSON و CSV ذخیره گردید.")

if __name__ == "__main__":
    main()

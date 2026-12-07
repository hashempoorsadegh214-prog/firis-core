#!/usr/bin/env python3
"""
FIRIS-CORE - Integrated Fire Danger Calculation Engine (Per-Polygon Zonal Stats)
Calculates Fire Danger using AHP/WLC:
FLI = (0.35 * FWI) + (0.40 * Fuel) + (0.25 * Topo)
"""

import csv
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.mask import mask
import requests
from shapely.geometry import mapping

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
        return max(0, min(int(raw), 14))
    except ValueError:
        return 10

def extract_raster_mean(raster_path, geometry):
    """استخراج میانگین رستر در محدوده پلیگون مشخص با حذف داده‌های نامعتبر"""
    if not raster_path.exists():
        return 0.2
    try:
        with rasterio.open(raster_path) as src:
            out_image, _ = mask(src, [mapping(geometry)], crop=True, nodata=np.nan)
            data = out_image[0]
            valid_pixels = data[~np.isnan(data) & (data >= 0)]
            if valid_pixels.size == 0:
                return 0.2
            mean_val = float(np.mean(valid_pixels))
            if mean_val > 1.0:
                mean_val = mean_val / 100.0
            return max(0.0, min(mean_val, 1.0))
    except Exception:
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
    for attempt in range(3):
        try:
            resp = session.get(API_URL, params=params, timeout=20)
            resp.raise_for_status()
            return extract_series(resp.json()), None
        except Exception as exc:
            if attempt == 2:
                return [], str(exc)
    return [], "خطا"

def get_area_name(props):
    for key in ["Name", "NAME", "F_NAME", "name", "title", "Title"]:
        if key in props and props[key]:
            return str(props[key]).strip()
    return "ناحیه ناشناس"

def load_layer_features(file_path, zone_type):
    if not file_path.exists():
        return []
    try:
        gdf = gpd.read_file(file_path).to_crs("EPSG:4326")
        features = []
        for idx, row in gdf.iterrows():
            geom = row.geometry
            if geom is None or geom.is_empty:
                continue
            rep = geom.representative_point()
            features.append({
                "feature_id": f"{zone_type}_{idx + 1}",
                "name": get_area_name(row),
                "type": zone_type,
                "geometry": geom,
                "lon": rep.x,
                "lat": rep.y
            })
        return features
    except Exception:
        return []

def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    start_date = parse_target_date()
    days_ahead = parse_days_ahead()
    end_date = start_date + timedelta(days=days_ahead)

    all_areas = load_layer_features(PROTECTED_FILE, "protected") + load_layer_features(HUNTING_FILE, "hunting")
    session = requests.Session()
    
    areas_forecast = {}
    csv_rows = []

    for idx, area in enumerate(all_areas, start=1):
        print(f"[{idx}/{len(all_areas)}] پردازش: {area['name']}")
        
        # استخراج مقادیر سوخت و توپوگرافی به تفکیک هر پلیگون
        fuel_score = extract_raster_mean(FUEL_RASTER, area["geometry"])
        topo_score = extract_raster_mean(TOPO_RASTER, area["geometry"])

        # دریافت داده‌های اقلیمی نقطه مرکزی هر منطقه
        series, _ = request_point_series(session, area["lon"], area["lat"], start_date, end_date)
        series_map = {item["date"]: item["fwi"] for item in series}

        area_daily = {}
        for offset in range(days_ahead + 1):
            curr_date = (start_date + timedelta(days=offset)).isoformat()
            raw_fwi = series_map.get(curr_date, 5.0)

            # محاسبه خطر ترکیبی با روش AHP / WLC
            fuel_factor = fuel_score * 30.0
            topo_factor = topo_score * 25.0
            final_risk = round((0.35 * raw_fwi) + (0.40 * fuel_factor) + (0.25 * topo_factor), 2)

            area_daily[curr_date] = {
                "fwi": raw_fwi,
                "fuel_score": round(fuel_score, 3),
                "topo_score": round(topo_score, 3),
                "risk_score": final_risk
            }

            csv_rows.append({
                "date": curr_date,
                "area_id": area["feature_id"],
                "area_name": area["name"],
                "area_type": area["type"],
                "fwi": raw_fwi,
                "fuel_score": round(fuel_score, 3),
                "topo_score": round(topo_score, 3),
                "final_risk": final_risk
            })

        areas_forecast[area["feature_id"]] = {
            "name": area["name"],
            "type": area["type"],
            "fuel_score": round(fuel_score, 3),
            "topo_score": round(topo_score, 3),
            "forecast": area_daily
        }

    # میانگین استانی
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

    print("تمام مناطق با موفقیت پردازش و ذخیره شدند.")

if __name__ == "__main__":
    main()

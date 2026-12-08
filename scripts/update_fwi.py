#!/usr/bin/env python3
"""
FIRIS-CORE
Per-polygon fire danger calculation.

JSON:
    Today and tomorrow only.

CSV:
    Exactly one row per area, for tomorrow.

AHP weights:
    FWI  = 0.35
    Fuel = 0.40
    Topo = 0.25

The existing component scaling is preserved:
    fuel_factor = fuel_score * 30.0
    topo_factor = topo_score * 25.0

Water exclusion depends on water pixels being NoData
in data/static/fuel.tif.
"""

import csv
import json
import math
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import geopandas as gpd
import numpy as np
import rasterio
import requests

from rasterio.enums import Resampling
from rasterio.features import geometry_mask, geometry_window
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_geom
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

API_URL = (
    "https://api.effis.emergency.copernicus.eu/"
    "rest/2/burntareas/charts/wms"
)

TIMEZONE = ZoneInfo("Asia/Tehran")

WEIGHTS = {
    "fwi": 0.35,
    "fuel": 0.40,
    "topo": 0.25,
}

CSV_FIELDS = [
    "date",
    "area_id",
    "area_name",
    "area_type",
    "fwi",
    "fuel_score",
    "topo_score",
    "final_risk",
    "وضعیت خطر",
]


def now_tehran():
    return datetime.now(TIMEZONE)


def parse_target_date():
    """
    Normally today in Tehran.

    TARGET_DATE, when explicitly supplied, is treated
    as the reference date for a historical/manual run.
    """
    raw = os.environ.get("TARGET_DATE", "").strip()

    if raw:
        return date.fromisoformat(raw)

    return now_tehran().date()


def rounded_or_none(value, digits=3):
    if value is None:
        return None

    return round(float(value), digits)


def get_risk_label(score):
    """
    Uses the thresholds from the current interface.
    Missing data must not be classified as low risk.
    """
    if score is None:
        return "داده ناموجود"

    value = float(score)

    if not math.isfinite(value):
        return "داده ناموجود"

    if value <= 25:
        return "کم"

    if value <= 50:
        return "متوسط"

    if value <= 75:
        return "زیاد"

    if value <= 90:
        return "خیلی زیاد"

    return "بحرانی"


def normalize_raster_mean(values):
    """
    Preserve the existing raster scaling convention:
    values above 1 are divided by 100.

    This assumes the raster is on a 0..1 or 0..100 scale.
    """
    mean_value = float(np.mean(values, dtype=np.float64))

    if mean_value > 1.0:
        mean_value /= 100.0

    return max(0.0, min(mean_value, 1.0))


def extract_area_scores(geometry):
    """
    Read fuel and topography on the same grid.

    - Reproject polygon from EPSG:4326 to fuel CRS.
    - Respect polygon boundaries and raster masks.
    - Exclude fuel NoData cells from BOTH components.
    - Use only cells valid in both rasters.
    - Return None instead of invented default scores.
    """
    if not FUEL_RASTER.exists():
        raise FileNotFoundError(
            f"فایل رستر سوخت پیدا نشد: {FUEL_RASTER}"
        )

    if not TOPO_RASTER.exists():
        raise FileNotFoundError(
            f"فایل رستر توپوگرافی پیدا نشد: {TOPO_RASTER}"
        )

    with (
        rasterio.open(FUEL_RASTER) as fuel_src,
        rasterio.open(TOPO_RASTER) as topo_src,
    ):
        if fuel_src.crs is None or topo_src.crs is None:
            raise ValueError("سیستم مختصات یکی از رسترها مشخص نیست.")

        polygon = transform_geom(
            "EPSG:4326",
            fuel_src.crs,
            mapping(geometry),
        )

        window = geometry_window(fuel_src, [polygon])
        window_transform = fuel_src.window_transform(window)

        fuel = fuel_src.read(
            1,
            window=window,
            masked=True,
        )

        inside_polygon = geometry_mask(
            [polygon],
            out_shape=fuel.shape,
            transform=window_transform,
            invert=True,
        )

        # Align topography with the exact fuel raster grid.
        with WarpedVRT(
            topo_src,
            crs=fuel_src.crs,
            transform=fuel_src.transform,
            width=fuel_src.width,
            height=fuel_src.height,
            resampling=Resampling.nearest,
            dtype="float32",
            nodata=float("nan"),
        ) as topo_vrt:
            topo = topo_vrt.read(
                1,
                window=window,
                masked=True,
            )

        fuel_data = np.asarray(fuel.data, dtype=np.float64)
        topo_data = np.asarray(topo.data, dtype=np.float64)

        valid = (
            inside_polygon
            & ~np.ma.getmaskarray(fuel)
            & ~np.ma.getmaskarray(topo)
            & np.isfinite(fuel_data)
            & np.isfinite(topo_data)
            & (fuel_data >= 0)
            & (topo_data >= 0)
        )

        valid_count = int(np.count_nonzero(valid))

        if valid_count == 0:
            return None, None, 0

        fuel_score = normalize_raster_mean(fuel_data[valid])
        topo_score = normalize_raster_mean(topo_data[valid])

        return fuel_score, topo_score, valid_count


def extract_series(payload):
    output = []

    if not isinstance(payload, dict):
        return output

    x_data = payload.get("x_data")
    y_data = payload.get("y_data")

    if x_data is None or y_data is None:
        return output

    dates = (
        x_data.get("data", [])
        if isinstance(x_data, dict)
        else x_data
    )

    values = (
        y_data.get("data", [])
        if isinstance(y_data, dict)
        else y_data
    )

    if not isinstance(dates, list) or not isinstance(values, list):
        return output

    for raw_date, raw_value in zip(dates, values):
        try:
            parsed_date = date.fromisoformat(
                str(raw_date)[:10]
            ).isoformat()

            parsed_value = float(raw_value)

            if not math.isfinite(parsed_value):
                continue

            if parsed_value < 0:
                continue

            output.append({
                "date": parsed_date,
                "fwi": parsed_value,
            })

        except (TypeError, ValueError):
            continue

    return output


def request_point_series(
    session,
    lon,
    lat,
    start_date,
    end_date,
):
    params = {
        "format": "json",
        "service": "WMS",
        "request": "GetTimeseries",
        "model": "ecmwf",
        "day_gte": start_date.isoformat(),
        "day_lte": end_date.isoformat(),
        "point": f"({lon:.6f} {lat:.6f})",
    }

    last_error = None

    for _ in range(3):
        try:
            response = session.get(
                API_URL,
                params=params,
                timeout=20,
            )
            response.raise_for_status()

            series = extract_series(response.json())

            if not series:
                last_error = "پاسخ سرویس فاقد سری زمانی معتبر است."
                continue

            return series, None

        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)

    return [], last_error or "دریافت داده ناموفق بود."


def get_area_name(props):
    keys = [
        "Name",
        "NAME",
        "F_NAME",
        "name",
        "title",
        "Title",
    ]

    for key in keys:
        value = props.get(key)

        if value is not None and str(value).strip():
            return str(value).strip()

    return "ناحیه ناشناس"


def load_layer_features(file_path, zone_type):
    if not file_path.exists():
        raise FileNotFoundError(
            f"فایل مناطق پیدا نشد: {file_path}"
        )

    gdf = gpd.read_file(file_path)

    if gdf.crs is None:
        raise ValueError(
            f"سیستم مختصات فایل مشخص نیست: {file_path}"
        )

    gdf = gdf.to_crs("EPSG:4326")

    features = []

    for number, (_, row) in enumerate(gdf.iterrows(), start=1):
        geometry = row.geometry

        if geometry is None or geometry.is_empty:
            continue

        if not geometry.is_valid:
            raise ValueError(
                f"هندسه نامعتبر: {file_path.name}، ردیف {number}"
            )

        point = geometry.representative_point()

        features.append({
            "feature_id": f"{zone_type}_{number}",
            "name": get_area_name(row),
            "type": zone_type,
            "geometry": geometry,
            "lon": float(point.x),
            "lat": float(point.y),
        })

    return features


def calculate_final_risk(raw_fwi, fuel_score, topo_score):
    if any(
        value is None
        for value in (raw_fwi, fuel_score, topo_score)
    ):
        return None

    # Existing component scaling is preserved.
    fuel_factor = fuel_score * 30.0
    topo_factor = topo_score * 25.0

    return round(
        WEIGHTS["fwi"] * raw_fwi
        + WEIGHTS["fuel"] * fuel_factor
        + WEIGHTS["topo"] * topo_factor,
        2,
    )


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    today = parse_target_date()
    tomorrow = today + timedelta(days=1)

    # Exactly two dates, regardless of DAYS_AHEAD.
    target_dates = [
        today.isoformat(),
        tomorrow.isoformat(),
    ]

    report_date = tomorrow.isoformat()

    all_areas = (
        load_layer_features(PROTECTED_FILE, "protected")
        + load_layer_features(HUNTING_FILE, "hunting")
    )

    if not all_areas:
        raise RuntimeError("هیچ منطقه معتبری برای پردازش پیدا نشد.")

    areas_forecast = {}
    csv_rows = []

    with requests.Session() as session:
        for index, area in enumerate(all_areas, start=1):
            print(
                f"[{index}/{len(all_areas)}] "
                f"پردازش: {area['name']}"
            )

            raster_error = None

            try:
                fuel_score, topo_score, valid_count = (
                    extract_area_scores(area["geometry"])
                )

            except Exception as exc:
                fuel_score = None
                topo_score = None
                valid_count = 0
                raster_error = str(exc)

                print(
                    f"  هشدار رستر: {area['name']}: "
                    f"{raster_error}"
                )

            series, api_error = request_point_series(
                session,
                area["lon"],
                area["lat"],
                today,
                tomorrow,
            )

            if api_error:
                print(
                    f"  هشدار FWI: {area['name']}: "
                    f"{api_error}"
                )

            series_map = {
                item["date"]: item["fwi"]
                for item in series
            }

            area_daily = {}

            for current_date in target_dates:
                # No fabricated FWI fallback.
                raw_fwi = series_map.get(current_date)

                final_risk = calculate_final_risk(
                    raw_fwi,
                    fuel_score,
                    topo_score,
                )

                area_daily[current_date] = {
                    "fwi": raw_fwi,
                    "fuel_score": rounded_or_none(fuel_score),
                    "topo_score": rounded_or_none(topo_score),
                    "risk_score": final_risk,
                    "risk_label": get_risk_label(final_risk),
                    "data_available": final_risk is not None,
                }

            areas_forecast[area["feature_id"]] = {
                "name": area["name"],
                "type": area["type"],
                "fuel_score": rounded_or_none(fuel_score),
                "topo_score": rounded_or_none(topo_score),
                "valid_pixel_count": valid_count,
                "api_error": api_error,
                "raster_error": raster_error,
                "forecast": area_daily,
            }

            # Exactly ONE CSV row per area: tomorrow.
            report = area_daily[report_date]

            csv_rows.append({
                "date": report_date,
                "area_id": area["feature_id"],
                "area_name": area["name"],
                "area_type": area["type"],
                "fwi": report["fwi"],
                "fuel_score": report["fuel_score"],
                "topo_score": report["topo_score"],
                "final_risk": report["risk_score"],
                "وضعیت خطر": report["risk_label"],
            })

    provincial_daily = {}

    for current_date in target_dates:
        day_risks = [
            item["forecast"][current_date]["risk_score"]
            for item in areas_forecast.values()
            if (
                item["forecast"][current_date]["risk_score"]
                is not None
            )
        ]

        provincial_daily[current_date] = {
            "mean_risk": (
                round(sum(day_risks) / len(day_risks), 2)
                if day_risks
                else None
            ),
            "max_risk": (
                round(max(day_risks), 2)
                if day_risks
                else None
            ),
            "valid_areas": len(day_risks),
            "total_areas": len(all_areas),
        }

    output_data = {
        "metadata": {
            "generated_at": now_tehran().isoformat(),
            "today": today.isoformat(),
            "tomorrow": tomorrow.isoformat(),
            "available_dates": target_dates,
            "csv_report_date": report_date,
            "weights": WEIGHTS,
            "component_scaling": {
                "fuel": 30.0,
                "topo": 25.0,
            },
            "total_areas": len(all_areas),
            "summary_method": "unweighted_mean_of_available_areas",
        },
        "provincial_summary": provincial_daily,
        "areas": areas_forecast,
    }

    # Check the requested output structure before writing.
    if len(csv_rows) != len(all_areas):
        raise RuntimeError("تعداد سطرهای گزارش با مناطق برابر نیست.")

    if len({row["area_id"] for row in csv_rows}) != len(csv_rows):
        raise RuntimeError("شناسه تکراری در گزارش وجود دارد.")

    with open(JSON_OUTPUT, "w", encoding="utf-8") as file:
        json.dump(
            output_data,
            file,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

    with open(
        CSV_OUTPUT,
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=CSV_FIELDS,
        )
        writer.writeheader()
        writer.writerows(csv_rows)

    missing_count = sum(
        row["final_risk"] is None
        for row in csv_rows
    )

    print(f"تاریخ مبنا: {today.isoformat()}")
    print(f"تاریخ گزارش فردا: {report_date}")
    print(f"تعداد مناطق: {len(all_areas)}")
    print(f"تعداد سطرهای CSV: {len(csv_rows)}")
    print(f"مناطق فاقد محاسبه معتبر برای فردا: {missing_count}")
    print(f"JSON: {JSON_OUTPUT}")
    print(f"CSV: {CSV_OUTPUT}")


if __name__ == "__main__":
    main()

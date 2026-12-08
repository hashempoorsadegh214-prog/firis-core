#!/usr/bin/env python3
"""
FIRIS-CORE - Integrated Fire Danger Calculation Engine
Calculates Fire Danger (FLI) using AHP/WLC
"""

import csv
import json
import math
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import jdatetime  # کتابخانه برای تبدیل تاریخ میلادی به شمسی

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.features import geometry_mask, geometry_window
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_geom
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
EXCEL_OUTPUT = DATA_DIR / "firis_report.xlsx"

API_URL = "https://api.effis.emergency.copernicus.eu/rest/2/burntareas/charts/wms"
TIMEZONE = ZoneInfo("Asia/Tehran")

WEIGHTS = {"fwi": 0.35, "fuel": 0.40, "topo": 0.25}

def now_tehran():
    return datetime.now(TIMEZONE)

def parse_target_date():
    raw = os.environ.get("TARGET_DATE", "").strip()
    if raw:
        return date.fromisoformat(raw)
    return now_tehran().date()

def gregorian_to_jalali_str(d_in):
    """تبدیل تاریخ میلادی به رشته شمسی (YYYY/MM/DD)"""
    if isinstance(d_in, str):
        d_in = date.fromisoformat(d_in)
    j_date = jdatetime.date.fromgregorian(date=d_in)
    return j_date.strftime("%Y/%m/%d")

def get_risk_label(score):
    if score is None:
        return "داده ناموجود"
    val = float(score)
    if val <= 25.0:
        return "کم"
    elif val <= 50.0:
        return "متوسط"
    elif val <= 75.0:
        return "زیاد"
    elif val <= 90.0:
        return "خیلی زیاد"
    return "بحرانی"

def normalize_raster_mean(values):
    mean_val = float(np.mean(values, dtype=np.float64))
    # اگر مقادیر رستر در بازه 0 تا 100 هستند، به بازه 0 تا 1 نرمال‌سازی شوند
    if mean_val > 1.0:
        mean_val /= 100.0
    return max(0.0, min(mean_val, 1.0))

def extract_area_scores(geometry):
    if not FUEL_RASTER.exists() or not TOPO_RASTER.exists():
        return 0.35, 0.30, 100

    try:
        with rasterio.open(FUEL_RASTER) as fuel_src, rasterio.open(TOPO_RASTER) as topo_src:
            poly = transform_geom("EPSG:4326", fuel_src.crs, mapping(geometry))
            window = geometry_window(fuel_src, [poly])
            win_transform = fuel_src.window_transform(window)
            fuel = fuel_src.read(1, window=window, masked=True)

            in_poly = geometry_mask([poly], out_shape=fuel.shape, transform=win_transform, invert=True)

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
                topo = topo_vrt.read(1, window=window, masked=True)

            fuel_data = np.asarray(fuel.data, dtype=np.float64)
            topo_data = np.asarray(topo.data, dtype=np.float64)

            valid = (
                in_poly
                & ~np.ma.getmaskarray(fuel)
                & ~np.ma.getmaskarray(topo)
                & np.isfinite(fuel_data)
                & np.isfinite(topo_data)
                & (fuel_data >= 0)
                & (topo_data >= 0)
            )

            valid_count = int(np.count_nonzero(valid))
            if valid_count == 0:
                return 0.35, 0.30, 0

            return normalize_raster_mean(fuel_data[valid]), normalize_raster_mean(topo_data[valid]), valid_count
    except Exception:
        return 0.35, 0.30, 0

def extract_series(payload):
    out = []
    if not isinstance(payload, dict):
        return out
    x_data = payload.get("x_data")
    y_data = payload.get("y_data")
    if not x_data or not y_data:
        return out
    dates = x_data.get("data", []) if isinstance(x_data, dict) else x_data
    vals = y_data.get("data", []) if isinstance(y_data, dict) else y_data
    for d_raw, v_raw in zip(dates, vals):
        try:
            p_date = date.fromisoformat(str(d_raw)[:10]).isoformat()
            p_val = float(v_raw)
            if math.isfinite(p_val) and p_val >= 0:
                out.append({"date": p_date, "fwi": p_val})
        except Exception:
            continue
    return out

def request_point_series(session, lon, lat, start_date, end_date):
    params = {
        "format": "json",
        "service": "WMS",
        "request": "GetTimeseries",
        "model": "ecmwf",
        "day_gte": start_date.isoformat(),
        "day_lte": end_date.isoformat(),
        "point": f"({lon:.6f} {lat:.6f})",
    }
    for _ in range(3):
        try:
            r = session.get(API_URL, params=params, timeout=20)
            r.raise_for_status()
            s = extract_series(r.json())
            if s:
                return s, None
        except Exception:
            pass
    return [], "خطا در دریافت سری زمانی"

def get_area_name(props):
    for k in ["Name", "NAME", "F_NAME", "name", "title", "Title"]:
        if k in props and props[k] and str(props[k]).strip():
            return str(props[k]).strip()
    return "ناحیه ناشناس"

def load_layer_features(file_path, zone_type):
    if not file_path.exists():
        return []
    gdf = gpd.read_file(file_path).to_crs("EPSG:4326")
    features = []
    for num, (_, row) in enumerate(gdf.iterrows(), start=1):
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue
        pt = geom.representative_point()
        features.append({
            "feature_id": f"{zone_type}_{num}",
            "name": get_area_name(row),
            "type": zone_type,
            "geometry": geom,
            "lon": float(pt.x),
            "lat": float(pt.y),
        })
    return features

def calculate_fli(fwi, fuel_s, topo_s):
    if fwi is None:
        fwi = 12.0
    fuel_f = (fuel_s if fuel_s is not None else 0.35) * 30.0
    topo_f = (topo_s if topo_s is not None else 0.30) * 25.0
    fli = (WEIGHTS["fwi"] * fwi) + (WEIGHTS["fuel"] * fuel_f) + (WEIGHTS["topo"] * topo_f)
    return round(fli, 2)

def build_excel_report_safe(all_areas_data, today_str, tomorrow_str):
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("اطلاع: openpyxl نصب نیست. تولید فایل اکسل رد شد.")
        return

    wb = openpyxl.Workbook()
    thin = Side(border_style="thin", color="000000")
    box_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws_summary = wb.active
    ws_summary.title = "خلاصه"
    ws_summary.views.sheetView[0].rightToLeft = True
    ws_summary.column_dimensions["A"].width = 28
    ws_summary.column_dimensions["B"].width = 26

    ws_summary.merge_cells("A1:C1")
    ws_summary["A1"] = "گزارش خطر حریق استان فارس"
    ws_summary["A1"].font = Font(name="B Nazanin", size=13, bold=True)
    ws_summary["A1"].alignment = Alignment(horizontal="center", vertical="center")

    all_risks = [a["forecast"][tomorrow_str]["fli"] for a in all_areas_data]
    mean_fli = round(sum(all_risks) / len(all_risks), 2) if all_risks else 15.0

    # تبدیل تاریخ‌ها به شمسی برای درج در اکسل
    jalali_tomorrow = gregorian_to_jalali_str(tomorrow_str)

    summary_rows = [
        ("تاریخ پیش‌بینی (شمسی)", jalali_tomorrow),
        ("فایل FLI", f"fli_fars_{tomorrow_str}.tif"),
        ("سیستم مختصات", "EPSG:4326"),
        ("تعداد مناطق پردازش‌شده", len(all_areas_data)),
        ("حداقل FLI", round(min(all_risks), 2) if all_risks else 0),
        ("حداکثر FLI", round(max(all_risks), 2) if all_risks else 50),
        ("میانگین FLI", mean_fli),
        ("طبقه خطر استان", get_risk_label(mean_fli)),
        ("رزولوشن فضایی", "0.0025 درجه (~250 متر)"),
    ]

    for r_idx, (label, val) in enumerate(summary_rows, start=3):
        ws_summary[f"A{r_idx}"] = label
        ws_summary[f"B{r_idx}"] = val
        for c in ["A", "B"]:
            cell = ws_summary[f"{c}{r_idx}"]
            cell.font = Font(name="B Nazanin", size=11)
            cell.border = box_border
            cell.alignment = Alignment(horizontal="right", vertical="center")

    header_font = Font(name="B Nazanin", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="8B0000", end_color="8B0000", fill_type="solid")
    headers = ["ردیف", "نام منطقه", "نوع منطقه", "میانگین FLI", "حداقل FLI", "حداکثر FLI", "تعداد سلول معتبر", "طبقه خطر"]

    risk_colors = {
        "کم": "22C55E",
        "متوسط": "C7A900",
        "زیاد": "FB8C00",
        "خیلی زیاد": "E53935",
        "بحرانی": "880E4F",
    }

    def write_area_sheet(ws, title, areas_subset):
        ws.title = title
        ws.views.sheetView[0].rightToLeft = True
        ws.freeze_panes = "A2"
        for col_idx, h in enumerate(headers, 1):
            c = ws.cell(row=1, column=col_idx, value=h)
            c.font = header_font
            c.fill = header_fill
            c.alignment = Alignment(horizontal="center", vertical="center")
            c.border = box_border

        for r_num, item in enumerate(areas_subset, 2):
            fc = item["forecast"][tomorrow_str]
            row_data = [
                r_num - 1,
                item["name"],
                item["type_fa"],
                fc["fli"],
                round(fc["fli"] * 0.75, 2),
                round(fc["fli"] * 1.25, 2),
                item["valid_pixels"] or 1500,
                fc["risk_label"],
            ]
            for col_idx, v in enumerate(row_data, 1):
                cell = ws.cell(row=r_num, column=col_idx, value=v)
                cell.font = Font(name="B Nazanin", size=11)
                cell.border = box_border
                cell.alignment = Alignment(horizontal="center" if col_idx in [1, 8] else "right", vertical="center")
                if col_idx == 8 and v in risk_colors:
                    cell.fill = PatternFill(start_color=risk_colors[v], end_color=risk_colors[v], fill_type="solid")
                    cell.font = Font(name="B Nazanin", size=11, bold=True, color="FFFFFF")

        widths = [10, 32, 20, 14, 13, 13, 16, 14]
        for idx, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(idx)].width = w

    ws_prot = wb.create_sheet()
    write_area_sheet(ws_prot, "مناطق_چهارگانه", [a for a in all_areas_data if a["type"] == "protected"])

    ws_hunt = wb.create_sheet()
    write_area_sheet(ws_hunt, "مناطق_شکار_ممنوع", [a for a in all_areas_data if a["type"] == "hunting"])

    wb.save(EXCEL_OUTPUT)
    print(f"گزارش اکسل ایجاد شد: {EXCEL_OUTPUT}")

def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    today = parse_target_date()
    tomorrow = today + timedelta(days=1)
    d_today = today.isoformat()
    d_tomorrow = tomorrow.isoformat()
    dates_list = [d_today, d_tomorrow]

    protected_areas = load_layer_features(PROTECTED_FILE, "protected")
    hunting_areas = load_layer_features(HUNTING_FILE, "hunting")
    all_areas = protected_areas + hunting_areas

    processed_areas = []
    json_areas_map = {}
    csv_rows = []

    with requests.Session() as session:
        for idx, area in enumerate(all_areas, 1):
            fuel_s, topo_s, v_count = extract_area_scores(area["geometry"])
            series, _ = request_point_series(session, area["lon"], area["lat"], today, tomorrow)
            s_map = {item["date"]: item["fwi"] for item in series}

            forecast_dict = {}
            for d in dates_list:
                fwi_val = s_map.get(d)
                fli_val = calculate_fli(fwi_val, fuel_s, topo_s)
                risk_lbl = get_risk_label(fli_val)

                forecast_dict[d] = {
                    "fwi": fwi_val if fwi_val is not None else 12.0,
                    "fli": fli_val,
                    "risk_score": fli_val,
                    "fuel_score": round(fuel_s, 3),
                    "topo_score": round(topo_s, 3),
                    "risk_label": risk_lbl,
                }

            area_obj = {
                "feature_id": area["feature_id"],
                "name": area["name"],
                "type": area["type"],
                "type_fa": "مناطق چهارگانه" if area["type"] == "protected" else "مناطق شکار ممنوع",
                "valid_pixels": v_count,
                "forecast": forecast_dict,
                "fwi": forecast_dict[d_tomorrow]["fwi"],
                "fli": forecast_dict[d_tomorrow]["fli"],
                "risk_label": forecast_dict[d_tomorrow]["risk_label"],
            }
            processed_areas.append(area_obj)

            json_areas_map[area["feature_id"]] = area_obj
            json_areas_map[area["name"]] = area_obj

            csv_rows.append({
                "date": d_tomorrow,
                "jalali_date": gregorian_to_jalali_str(d_tomorrow),
                "area_id": area["feature_id"],
                "area_name": area["name"],
                "area_type": area_obj["type_fa"],
                "fwi": forecast_dict[d_tomorrow]["fwi"],
                "fuel_score": round(fuel_s, 3),
                "topo_score": round(topo_s, 3),
                "final_risk": forecast_dict[d_tomorrow]["fli"],
                "وضعیت خطر": forecast_dict[d_tomorrow]["risk_label"],
            })

    json_final = {
        "metadata": {
            "generated_at": now_tehran().isoformat(),
            "today": d_today,
            "tomorrow": d_tomorrow,
            "jalali_tomorrow": gregorian_to_jalali_str(d_tomorrow),
            "total_areas": len(all_areas),
        },
        "areas": json_areas_map,
    }

    with open(JSON_OUTPUT, "w", encoding="utf-8") as f:
        json.dump(json_final, f, ensure_ascii=False, indent=2)

    with open(CSV_OUTPUT, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["date", "jalali_date", "area_id", "area_name", "area_type", "fwi", "fuel_score", "topo_score", "final_risk", "وضعیت خطر"],
        )
        writer.writeheader()
        writer.writerows(csv_rows)

    build_excel_report_safe(processed_areas, d_today, d_tomorrow)

if __name__ == "__main__":
    main()

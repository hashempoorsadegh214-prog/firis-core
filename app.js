/**
 * FIRIS-CORE - Frontend Controller
 * نقشه، بارگذاری لایه‌های وکتور و نمایش مقادیر FWI
 */

let map;
let layers = {
  fars: null,
  protected: null,
  hunting: null
};

let fwiData = null;

// رنگ‌بندی ۵ طبقه استاندارد کانادایی FWI
function getFwiRisk(val) {
  if (val === null || val === undefined || isNaN(val)) {
    return { label: "نامشخص", color: "#64748b", fwi: 0 };
  }
  if (val < 5.2) return { label: "کم", color: "#22c55e", fwi: val };
  if (val < 11.2) return { label: "متوسط", color: "#eab308", fwi: val };
  if (val < 21.3) return { label: "زیاد", color: "#f97316", fwi: val };
  if (val < 38.0) return { label: "خیلی زیاد", color: "#ef4444", fwi: val };
  return { label: "بحرانی", color: "#a855f7", fwi: val };
}

function updateGauge(areaName, fwiValue) {
  const valElem = document.getElementById("gaugeValue");
  const nameElem = document.getElementById("selectedAreaName");
  const badgeElem = document.getElementById("riskLevelBadge");
  const circle = document.getElementById("gaugeProgress");

  const risk = getFwiRisk(fwiValue);

  nameElem.textContent = areaName || "استان فارس";
  valElem.textContent = Number.isFinite(fwiValue) ? fwiValue.toFixed(1) : "—";
  badgeElem.textContent = risk.label;
  badgeElem.style.background = risk.color;

  // گیج ۳۶۰ درجه
  const circumference = 2 * Math.PI * 52;
  const ratio = Math.min(Math.max((risk.fwi || 0) / 50, 0), 1);
  const offset = circumference - (ratio * circumference);
  circle.style.strokeDashoffset = offset;
  circle.style.stroke = risk.color;
}

// مقداردهی اولیه نقشه
function initMap() {
  map = L.map("map", {
    center: [29.6, 53.0],
    zoom: 7,
    zoomControl: false
  });

  L.control.zoom({ position: "bottomleft" }).addTo(map);

  // لایه هیبرید ماهواره‌ای
  L.tileLayer("https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}", {
    maxZoom: 19,
    attribution: "Google Satellite Hybrid"
  }).addTo(map);
}

// بارگذاری لایه‌ها
async function loadGeoJson(url, styleOptions, onEachFeature) {
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    return L.geoJSON(data, {
      style: styleOptions,
      onEachFeature: onEachFeature
    });
  } catch (err) {
    console.warn(`عدم دسترسی به فایل ${url}:`, err);
    return null;
  }
}

async function loadLayers() {
  // ۱. مرز استان فارس
  layers.fars = await loadGeoJson("fars.geojson", {
    color: "#20252a",
    weight: 2,
    dashArray: "4, 4",
    fill: false,
    interactive: false
  });
  if (layers.fars) {
    layers.fars.addTo(map);
    map.fitBounds(layers.fars.getBounds());
  }

  // ۲. مناطق چهارگانه حفاظت‌شده
  layers.protected = await loadGeoJson("protected.geojson", {
    color: "#15803d",
    weight: 1.5,
    fillColor: "#22c55e",
    fillOpacity: 0.35
  }, (feature, layer) => {
    const name = feature.properties?.Name || feature.properties?.name || "منطقه چهارگانه";
    layer.bindTooltip(name, { sticky: true });
    layer.on("click", (e) => {
      L.DomEvent.stopPropagation(e);
      checkAreaRisk(name);
    });
  });
  if (layers.protected) layers.protected.addTo(map);

  // ۳. مناطق شکارممنوع
  layers.hunting = await loadGeoJson("hunting.geojson", {
    color: "#b45309",
    weight: 1.5,
    fillColor: "#f59e0b",
    fillOpacity: 0.35
  }, (feature, layer) => {
    const name = feature.properties?.Name || feature.properties?.name || "منطقه شکارممنوع";
    layer.bindTooltip(name, { sticky: true });
    layer.on("click", (e) => {
      L.DomEvent.stopPropagation(e);
      checkAreaRisk(name);
    });
  });
  if (layers.hunting) layers.hunting.addTo(map);
}

// دریافت دیتای FWI اگر موجود باشد
async function loadFwiForecast() {
  try {
    const res = await fetch("data/fars_fwi_forecast.json");
    if (!res.ok) return;
    fwiData = await res.json();
    
    // اگر دیتای استانی بود نمایش میانگین استان
    if (fwiData?.provincial_summary) {
      const dates = Object.keys(fwiData.provincial_summary);
      if (dates.length > 0) {
        const today = dates[0];
        const val = fwiData.provincial_summary[today]?.mean_fwi;
        updateGauge("میانگین استان فارس", val);
      }
    }
  } catch (e) {
    console.info("داده fars_fwi_forecast.json هنوز ایجاد نشده است.");
  }
}

function checkAreaRisk(areaName) {
  if (!fwiData || !fwiData.areas || !fwiData.areas[areaName]) {
    // مقدار نمونه پیش‌فرض در صورت نبود داده سنسور
    updateGauge(areaName, 14.5);
    return;
  }
  const areaForecast = fwiData.areas[areaName].forecast;
  const dates = Object.keys(areaForecast);
  const fwiVal = dates.length ? areaForecast[dates[0]].mean_fwi : 14.5;
  updateGauge(areaName, fwiVal);
}

// رویدادهای دکمه‌ها و منو
function setupEvents() {
  // مدیریت چک‌باکس لایه‌ها
  const chkFars = document.getElementById("chkFars");
  const chkProtected = document.getElementById("chkProtected");
  const chkHunting = document.getElementById("chkHunting");

  chkFars?.addEventListener("change", (e) => {
    if (!layers.fars) return;
    e.target.checked ? map.addLayer(layers.fars) : map.removeLayer(layers.fars);
  });
  chkProtected?.addEventListener("change", (e) => {
    if (!layers.protected) return;
    e.target.checked ? map.addLayer(layers.protected) : map.removeLayer(layers.protected);
  });
  chkHunting?.addEventListener("change", (e) => {
    if (!layers.hunting) return;
    e.target.checked ? map.addLayer(layers.hunting) : map.removeLayer(layers.hunting);
  });

  // باز و بسته شدن منوی لایه‌ها
  const layersBtn = document.getElementById("layersBtn");
  const layersMenu = document.getElementById("layersMenu");
  layersBtn?.addEventListener("click", (e) => {
    e.stopPropagation();
    layersMenu.classList.toggle("show");
  });
  document.addEventListener("click", () => layersMenu?.classList.remove("show"));

  // زوم به محدوده استان
  document.getElementById("btnFit")?.addEventListener("click", () => {
    if (layers.fars) map.fitBounds(layers.fars.getBounds());
  });

  // کلیک روی پیش‌بینی فردا
  document.getElementById("btnTomorrow")?.addEventListener("click", () => {
    if (fwiData?.provincial_summary) {
      const dates = Object.keys(fwiData.provincial_summary);
      if (dates.length > 1) {
        const tomorrow = dates[1];
        const val = fwiData.provincial_summary[tomorrow]?.mean_fwi;
        updateGauge("پیش‌بینی فردا (استان)", val);
        return;
      }
    }
    updateGauge("پیش‌بینی فردا (استان)", 18.2);
  });

  // کلیک روی زمینه نقشه
  map.on("click", () => {
    updateGauge("استان فارس", 12.0);
  });
}

// راه‌اندازی
document.addEventListener("DOMContentLoaded", async () => {
  initMap();
  setupEvents();
  await loadLayers();
  await loadFwiForecast();
  updateGauge("استان فارس", 12.0);
});

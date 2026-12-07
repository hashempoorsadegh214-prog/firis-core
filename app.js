"use strict";

const FARS_CENTER = [29.6, 53.0];
const DEFAULT_ZOOM = 7;

let map;
let osmLayer;
let googleHybridLayer;

function setStatus(message) {
  const statusElement = document.getElementById("systemStatus");

  if (statusElement) {
    statusElement.textContent = message;
  }
}

function createBaseLayers() {
  osmLayer = L.tileLayer(
    "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
    {
      maxZoom: 19,
      attribution:
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
    }
  );

  /*
   * Google Hybrid شامل تصاویر ماهواره‌ای و برچسب‌هاست.
   * برای نسخهٔ اولیه از tile endpoint عمومی استفاده شده است.
   * در نسخهٔ عملیاتی باید وضعیت دسترسی و شرایط استفاده بررسی شود.
   */
  googleHybridLayer = L.layerGroup([
    L.tileLayer(
      "https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}",
      {
        maxZoom: 20,
        attribution: "Google Satellite"
      }
    ),

    L.tileLayer(
      "https://mt1.google.com/vt/lyrs=h&x={x}&y={y}&z={z}",
      {
        maxZoom: 20,
        attribution: "Google Labels"
      }
    )
  ]);
}

function initializeMap() {
  map = L.map("map", {
    center: FARS_CENTER,
    zoom: DEFAULT_ZOOM,
    zoomControl: true
  });

  createBaseLayers();

  osmLayer.addTo(map);

  setStatus("نقشه پایه آماده است. لایه‌های داده در مرحله بعد اضافه می‌شوند.");

  document
    .getElementById("baseMapSelect")
    .addEventListener("change", changeBaseMap);
}

function changeBaseMap(event) {
  const selectedBaseMap = event.target.value;

  if (selectedBaseMap === "google-hybrid") {
    if (map.hasLayer(osmLayer)) {
      map.removeLayer(osmLayer);
    }

    googleHybridLayer.addTo(map);
    setStatus("نقشه پایه Google Hybrid فعال شد.");
    return;
  }

  if (map.hasLayer(googleHybridLayer)) {
    map.removeLayer(googleHybridLayer);
  }

  osmLayer.addTo(map);
  setStatus("نقشه پایه OpenStreetMap فعال شد.");
}

function initializeControls() {
  const filterSelect = document.getElementById("filterSelect");

  filterSelect.addEventListener("change", (event) => {
    const selectedFilter = event.target.value;

    setStatus(
      `فیلتر «${event.target.options[event.target.selectedIndex].text}» انتخاب شد. لایه‌های مکانی در مرحله بعد بارگذاری می‌شوند.`
    );

    console.log("Selected spatial filter:", selectedFilter);
  });
}

function initializeApp() {
  try {
    initializeMap();
    initializeControls();
  } catch (error) {
    console.error("FIRIS initialization error:", error);
    setStatus("خطا در راه‌اندازی اولیه سامانه.");
  }
}

document.addEventListener("DOMContentLoaded", initializeApp);

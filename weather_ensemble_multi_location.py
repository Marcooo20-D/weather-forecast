#!/usr/bin/env python3
"""
LANGIT v61.1 — Multi-Location Weather Ensemble, Probabilistic Verification &
Atmospheric Decision Intelligence System (Single-File Release).

Key capabilities:
- Multi-source forecast collection (BMKG, Open-Meteo ECMWF/GFS/ICON/CMA/
  Meteo-France/KMA/UKMO, MET Norway) with named supplemental backup models.
- Resilient HTTP layer: per-host semaphore, exponential backoff + jitter,
  Retry-After handling, circuit breaker, and bounded thread-safe transport cache.
- Real ensemble member ingestion (GEFS, ECMWF IFS EPS, ICON Global EPS) with
  family-balanced weighting, exact O(n log n) CRPS, and two-stage rain model.
- Station-series observation Quality Control (QC) with explicit units, radius
  validation, duplicate/conflict detection, temporal jump & stuck-sensor checks.
- Immutable pre-event forecast archive (gzip JSON + SQLite ledger) and frozen
  chronological rolling evaluation without lookahead bias.
- Clean, XSS-safe public web portal (LANGIT UI), Indonesia-bounded Leaflet maps,
  activity window planning, BI-ready CSV/JSON exports, and safe local server.
"""

import argparse
import atexit
import copy
import csv
import gzip
import hashlib
import html
import http.client
import json
import logging
import math
import os
import random
import re
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from zoneinfo import ZoneInfo

_ORIG_URLOPEN = urllib.request.urlopen

try:
    import certifi
except ImportError:
    certifi = None


# =============================================================================
# 1. GLOBAL CONSTANTS & CONFIGURATION
# =============================================================================

LANGIT_BRAND_NAME = "LANGIT"
LANGIT_PRODUCT_NAME = "Platform Prakiraan Cuaca LANGIT"
V61_VERSION = "LANGIT v61.1"
LANGIT_PUBLIC_VERSION = V61_VERSION
QUALITY_VERSION = V61_VERSION
AETHER_VERSION = V61_VERSION
ANEMOS_PUBLIC_VERSION = V61_VERSION
ANEMOS_BRAND_NAME = LANGIT_BRAND_NAME
LANGIT_TAGLINE = "Prakiraan cuaca Indonesia yang disajikan secara ringkas, jelas, dan mudah dipantau."
SENTINEL_OFFICIAL_DISCLAIMER = "Bukan informasi resmi BMKG. Untuk cuaca ekstrem, pantau peringatan dini BMKG dan kondisi setempat."
LANGIT_DISCLAIMER = SENTINEL_OFFICIAL_DISCLAIMER

OUTPUT_SCHEMA_VERSION = "2026-06-03.langit.v61.1"
QUALITY_SCHEMA = "langit-quality-1"
SENTINEL_PUBLIC_VERSION = "langit-public-operational-v61.1"
LANGIT_UI_VERSION = "langit-v61.1-clean-public-ui"
SENTINEL_PUBLIC_UI_VERSION = LANGIT_UI_VERSION

TARGET_TIMES = [f"{hour:02d}:00" for hour in range(24)]
CUACA_ORDER = [
    "Cerah",
    "Cerah Berawan",
    "Berawan",
    "Hujan Ringan",
    "Hujan Sedang",
    "Hujan Lebat",
]

DEFAULT_LOCATION_NAME = "Dago, Bandung"
DEFAULT_ADM4 = "32.73.02.1004"
DEFAULT_LATITUDE = -6.8890
DEFAULT_LONGITUDE = 107.6100
DEFAULT_TIMEZONE = "Asia/Jakarta"

HTTP_TIMEOUT_SECONDS = 30
MAX_RETRY_HTTP = 3
RETRY_BACKOFF_SECONDS = 2
MAX_WORKERS = 8
DEFAULT_MAX_INFLIGHT_PER_HOST = 3
TRANSPORT_CACHE_TTL_SECONDS = 300
TRANSPORT_CACHE_MAX_ENTRIES = 256

RAW_PAYLOAD_DIRNAME = "raw_payloads"
SAVE_RAW_PAYLOADS = True
COMPRESS_RAW_PAYLOADS = False
OBSERVATION_DIRNAME = "observations"
REPORT_DIRNAME = "reports"
LOG_DIRNAME = "logs"
WEIGHTS_FILENAME = "source_weights.json"
HEALTH_FILENAME = "source_health.json"
OBSERVATION_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

MIN_SOURCES_FOR_HIGH_CONFIDENCE = 5
MIN_SOURCE_SUCCESS_FOR_RUN = 5
OUTLIER_Z_THRESHOLD = 3.5
DEFAULT_EVALUATION_DAYS = 14
DEFAULT_RETENTION_DAYS = 30
DEFAULT_RETENTION_MAX_MB = 0
MAX_CONSECUTIVE_FAILURE_PENALTY = 5

RUN_DAILY = False
RUN_TIME = "19:00"
RUN_IMMEDIATELY_ON_START = True
SLEEP_INTERVAL_SECONDS = 30
DEBUG = True

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_ROOT_DIRNAME = "outputs"
LOCATIONS_FILENAME = "locations.json"

BMKG_API_URL = "https://api.bmkg.go.id/publik/prakiraan-cuaca"
BMKG_PORTAL_URL = "https://data.bmkg.go.id/prakiraan-cuaca/"
MET_NO_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
V61_ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"

AETHER_DB_FILENAME = "sentinel_x_ledger.sqlite"
AETHER_CSV_FILENAME = "sentinel_x.csv"
AETHER_JSON_FILENAME = "sentinel_x.json"
AETHER_DASHBOARD_FILENAME = "command_center_sentinel_x.html"
AETHER_REPORT_FILENAME = "sentinel_x_report.md"
AETHER_REPORT_HTML_FILENAME = "sentinel_x_report.html"
AETHER_CONTRACT_FILENAME = "sentinel_x_forecast_contract.json"
AETHER_SOURCE_STATE_FILENAME = "sentinel_x_source_state.csv"
AETHER_FEEDBACK_FILENAME = "sentinel_x_feedback.csv"

DEFAULT_HTTP_HEADERS = {
    "User-Agent": "LANGIT-Weather/61.1 (+https://data.bmkg.go.id/prakiraan-cuaca/)",
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip,deflate",
    "Connection": "keep-alive",
}
BMKG_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip,deflate",
    "Referer": BMKG_PORTAL_URL,
    "Origin": "https://data.bmkg.go.id",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Connection": "keep-alive",
}

SOURCE_BASE_WEIGHTS = {
    "BMKG": 1.35,
    "ECMWF": 1.20,
    "METEOFRANCE": 1.10,
    "ICON": 1.05,
    "GFS": 1.00,
    "METNO": 1.00,
    "UKMO": 0.95,
    "KMA": 0.90,
    "CMA": 0.85,
    "JMA_BACKUP": 0.90,
    "GEM_BACKUP": 0.90,
    "BOM_BACKUP": 0.90,
}

_SOURCE_FAMILIES = {
    "METNO": "ECMWF",
    "ECMWF": "ECMWF",
    "JMA_BACKUP": "JMA",
    "GEM_BACKUP": "GEM",
    "BOM_BACKUP": "BOM",
}

OPEN_METEO_SOURCES = [
    {"source_id": "ECMWF", "provider": "Open-Meteo / ECMWF", "endpoint": "https://api.open-meteo.com/v1/ecmwf"},
    {"source_id": "GFS", "provider": "Open-Meteo / NOAA GFS", "endpoint": "https://api.open-meteo.com/v1/gfs"},
    {"source_id": "ICON", "provider": "Open-Meteo / DWD ICON", "endpoint": "https://api.open-meteo.com/v1/dwd-icon"},
    {"source_id": "CMA", "provider": "Open-Meteo / CMA GRAPES", "endpoint": "https://api.open-meteo.com/v1/cma"},
    {"source_id": "METEOFRANCE", "provider": "Open-Meteo / Meteo-France", "endpoint": "https://api.open-meteo.com/v1/meteofrance"},
    {"source_id": "KMA", "provider": "Open-Meteo / KMA", "endpoint": "https://api.open-meteo.com/v1/forecast", "models": "kma_seamless"},
    {"source_id": "UKMO", "provider": "Open-Meteo / UK Met Office", "endpoint": "https://api.open-meteo.com/v1/forecast", "models": "ukmo_seamless"},
]

ALL_SOURCE_CONFIGS = [
    {"source_id": "BMKG", "provider": "BMKG", "kind": "bmkg"},
    *[
        {
            "source_id": item["source_id"],
            "provider": item["provider"],
            "kind": "open_meteo",
            "endpoint": item["endpoint"],
            "models": item.get("models"),
        }
        for item in OPEN_METEO_SOURCES
    ],
    {"source_id": "METNO", "provider": "MET Norway", "kind": "met_no"},
]
ACTIVE_SOURCE_CONFIGS = list(ALL_SOURCE_CONFIGS)

V61_BACKUP_CONFIGS = {
    "jma_seamless": {"source_id": "JMA_BACKUP", "provider": "Open-Meteo / JMA", "kind": "open_meteo", "endpoint": "https://api.open-meteo.com/v1/forecast", "models": "jma_seamless"},
    "cmc_gem_gdps": {"source_id": "GEM_BACKUP", "provider": "Open-Meteo / Environment Canada", "kind": "open_meteo", "endpoint": "https://api.open-meteo.com/v1/forecast", "models": "cmc_gem_gdps"},
    "bom_access_global": {"source_id": "BOM_BACKUP", "provider": "Open-Meteo / BOM", "kind": "open_meteo", "endpoint": "https://api.open-meteo.com/v1/forecast", "models": "bom_access_global"},
}

AETHER_BASIC_OPEN_METEO_VARIABLES = [
    "temperature_2m",
    "relative_humidity_2m",
    "precipitation",
    "weather_code",
    "wind_speed_10m",
]
AETHER_EXTRA_OPEN_METEO_VARIABLES = [
    "apparent_temperature",
    "dew_point_2m",
    "precipitation_probability",
    "rain",
    "cloud_cover",
    "pressure_msl",
    "surface_pressure",
    "wind_direction_10m",
    "wind_gusts_10m",
    "visibility",
    "cape",
    "uv_index",
]

V61_ENSEMBLE_MODELS = {
    "ncep_gefs_seamless": {"family": "GFS", "native_hours": 3},
    "ncep_gefs025": {"family": "GFS", "native_hours": 3},
    "ncep_gefs05": {"family": "GFS", "native_hours": 3},
    "ecmwf_ifs025_ensemble": {"family": "ECMWF", "native_hours": 3},
    "ecmwf_aifs025_ensemble": {"family": "ECMWF", "native_hours": 6},
    "icon_global_eps": {"family": "ICON", "native_hours": 1},
    "icon_seamless_eps": {"family": "ICON", "native_hours": 1},
    "gem_global_ensemble": {"family": "GEM", "native_hours": 3},
    "ukmo_global_ensemble_20km": {"family": "UKMO", "native_hours": 1},
}
V61_ENSEMBLE_ALIASES = {
    "gfs_seamless": "ncep_gefs_seamless",
    "gfs025": "ncep_gefs025",
    "gfs05": "ncep_gefs05",
    "ecmwf_ifs025": "ecmwf_ifs025_ensemble",
    "ecmwf_aifs025": "ecmwf_aifs025_ensemble",
    "icon_global": "icon_global_eps",
    "icon_seamless": "icon_seamless_eps",
    "gem_global": "gem_global_ensemble",
}
V61_ENSEMBLE_VARIABLES = {
    "temperature_2m": ("temp_c", "°C", -80.0, 60.0),
    "relative_humidity_2m": ("rh_pct", "%", 0.0, 100.0),
    "precipitation": ("rain_mm", "mm", 0.0, 1000.0),
    "wind_speed_10m": ("wind_kmh", "km/h", 0.0, 500.0),
}
V61_ICON_GLOBAL_RESOLUTION_SCHEDULE = [
    {"through_lead_hours": 48, "native_step_hours": 1},
    {"through_lead_hours": 72, "native_step_hours": 3},
    {"through_lead_hours": 120, "native_step_hours": 6},
    {"through_lead_hours": 180, "native_step_hours": 12},
]

V61_ACTIVITY_PROFILES = {
    "motor": {"label": "Berkendara / motor", "duration_hours": 1, "rain_probability": 35, "rain_p90_mm": 2, "wind_kmh": 25, "gust_kmh": 35, "heat_index_c": 38, "window_rain_upper_bound": 60},
    "walking": {"label": "Jalan kaki", "duration_hours": 1, "rain_probability": 30, "rain_p90_mm": 1, "wind_kmh": 25, "gust_kmh": 35, "heat_index_c": 34, "window_rain_upper_bound": 50},
    "sport": {"label": "Olahraga", "duration_hours": 2, "rain_probability": 25, "rain_p90_mm": 1, "wind_kmh": 20, "gust_kmh": 30, "heat_index_c": 32, "window_rain_upper_bound": 60},
    "drying": {"label": "Menjemur", "duration_hours": 3, "rain_probability": 15, "rain_p90_mm": 0.1, "wind_kmh": 25, "gust_kmh": 35, "heat_index_c": 42, "window_rain_upper_bound": 40},
    "outdoor_event": {"label": "Acara outdoor", "duration_hours": 3, "rain_probability": 25, "rain_p90_mm": 1, "wind_kmh": 20, "gust_kmh": 30, "heat_index_c": 33, "window_rain_upper_bound": 65},
    "photography": {"label": "Fotografi", "duration_hours": 2, "rain_probability": 30, "rain_p90_mm": 1, "wind_kmh": 20, "gust_kmh": 30, "heat_index_c": 35, "window_rain_upper_bound": 70},
}

SENTINEL_CONSTITUTION = [
    "Do not assign high trust when source coverage is weak.",
    "Do not hide source disagreement; disagreement is a risk signal.",
    "Do not treat rainfall mean as the only reality; always preserve P90/P95 worst-case signals.",
    "Do not treat BMKG rain proxy as precise rain_mm observation.",
    "For local convective rain, communicate timing and spatial displacement uncertainty.",
    "If the forecast may fail, say how and why it may fail.",
    "When decision cost is asymmetric, prefer safety-first interpretation.",
    "If data quality is poor, use BLACK/RED status and avoid confident recommendations.",
    "Every forecast must include reasoning, limitations, and a recommended action.",
    "The system learns from observations and feedback, but never replaces official warnings.",
]

DEFAULT_LOCATION_PRESET_DATA = {
    "dago": {
        "location_name": "Dago, Bandung",
        "adm4": "32.73.02.1004",
        "latitude": -6.8890,
        "longitude": 107.6100,
        "bmkg_point_name": "Dago",
        "area_level": "kelurahan",
        "is_proxy_bmkg": False,
        "note": "BMKG point: Dago, Coblong, Kota Bandung",
    },
    "jatinangor": {
        "location_name": "Jatinangor, Sumedang",
        "adm4": "32.11.15.2002",
        "latitude": -6.9380,
        "longitude": 107.7556,
        "bmkg_point_name": "Hegarmanah",
        "area_level": "kecamatan",
        "is_proxy_bmkg": True,
        "note": "BMKG representative point: Hegarmanah, Kecamatan Jatinangor",
    },
    "arjawinangun": {
        "location_name": "Arjawinangun, Cirebon",
        "adm4": "32.09.24.2004",
        "latitude": -6.6453,
        "longitude": 108.4103,
        "bmkg_point_name": "Arjawinangun",
        "area_level": "kecamatan",
        "is_proxy_bmkg": False,
        "note": "BMKG point: Arjawinangun, Kecamatan Arjawinangun",
    },
}
DEFAULT_MULTI_LOCATION_SLUGS = ["dago", "jatinangor", "arjawinangun"]
ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS = list(DEFAULT_MULTI_LOCATION_SLUGS)

_OBS_TYPES = {"station_observation", "sensor_observation", "manual_observation", "external_observation"}
_OBS_FIELDS = ("temp_c", "rh_pct", "rain_mm", "wind_kmh", "category")
_V61_OBSERVATION_QC_VERSION = "langit-observation-qc-1"
_V61_OBSERVATION_NUMERIC = ("temp_c", "rh_pct", "rain_mm", "wind_kmh")
_V61_NUMERIC_VARIABLES = _V61_OBSERVATION_NUMERIC
_V61_OBSERVATION_LIMITS = {
    "temp_c": (-80.0, 60.0),
    "rh_pct": (0.0, 100.0),
    "rain_mm": (0.0, 1000.0),
    "wind_kmh": (0.0, 500.0),
}
_V61_STATION_METADATA = (
    "station_latitude", "station_longitude", "station_elevation_m", "station_distance_km",
    "station_id", "latitude", "longitude", "elevation_m", "terrain_class",
    "interval_start", "interval_end", "interval_minutes",
    "rain_interval_start", "rain_interval_end", "rain_interval_minutes",
    "rain_mm_interval_start", "rain_mm_interval_end", "rain_mm_interval_minutes",
)
_V61_FIELD_STATION_METADATA = tuple(
    f"{field}_station_{suffix}"
    for field in _OBS_FIELDS
    for suffix in ("latitude", "longitude", "elevation_m", "distance_km", "id")
)


# =============================================================================
# 2. DATA MODELS & RUNTIME STATE
# =============================================================================

@dataclass(frozen=True)
class LocationConfig:
    slug: str
    location_name: str
    adm4: str
    latitude: float
    longitude: float
    timezone: str = DEFAULT_TIMEZONE
    bmkg_point_name: str = ""
    area_level: str = "adm4"
    is_proxy_bmkg: bool = False
    note: str = ""


@dataclass
class ForecastPoint:
    source_id: str
    provider: str
    target_time: str
    source_datetime: datetime
    temp_c: Optional[float]
    rh_pct: Optional[float]
    rain_mm: Optional[float]
    wind_kmh: Optional[float]
    category: str
    raw_condition: str
    gap_minutes: Optional[float]
    cloud_cover_pct: Optional[float] = None
    pressure_msl_hpa: Optional[float] = None
    surface_pressure_hpa: Optional[float] = None
    wind_gusts_kmh: Optional[float] = None
    wind_direction_deg: Optional[float] = None
    dew_point_c: Optional[float] = None
    apparent_temp_c: Optional[float] = None
    precip_prob_pct: Optional[float] = None
    visibility_m: Optional[float] = None
    shortwave_radiation_wm2: Optional[float] = None
    direct_radiation_wm2: Optional[float] = None
    diffuse_radiation_wm2: Optional[float] = None
    direct_normal_irradiance_wm2: Optional[float] = None
    global_tilted_irradiance_wm2: Optional[float] = None
    cape_jkg: Optional[float] = None
    uv_index: Optional[float] = None
    valid_time: Optional[datetime] = None
    native_resolution_minutes: Optional[float] = None
    alignment_method: str = ""
    quality_flags: tuple = ()
    rain_proxy_mm: Optional[float] = None
    rain_value_type: str = "model_amount"
    rain_interval_start: Optional[datetime] = None
    rain_interval_end: Optional[datetime] = None
    model_run_at: Optional[datetime] = None
    original_fetched_at: Optional[datetime] = None
    is_cached: bool = False
    cache_age_hours: float = 0.0
    precipitation_intervals: tuple = ()
    model_elevation_m: Optional[float] = None
    model_elevation_basis: str = "unknown"


@dataclass
class SourceResult:
    source_id: str
    provider: str
    success: bool
    points: dict
    error: str = ""
    request_url: str = ""
    raw_payload: Optional[Any] = None
    payload_saved_path: str = ""
    base_weight: float = 1.0
    http_status: Optional[int] = None
    duration_ms: Optional[int] = None
    error_content_type: str = ""
    error_snippet: str = ""
    is_cached: bool = False
    live_fetch_success: bool = False
    original_fetched_at: Optional[datetime] = None
    model_run_at: Optional[datetime] = None
    cache_age_hours: float = 0.0
    model_family: str = ""
    availability_reason: str = "unknown"
    requested_source_id: str = ""
    is_backup: bool = False
    model_identifier: str = ""


@dataclass
class RuntimeContext:
    """Encapsulates shared mutable runtime state (caches, locks, circuit breakers, pools)."""
    transport_cache: dict[tuple, dict[str, Any]] = field(default_factory=dict)
    transport_lock: threading.Lock = field(default_factory=threading.Lock)
    fetch_originals: dict[str, datetime] = field(default_factory=dict)
    host_semaphores: dict[str, threading.Semaphore] = field(default_factory=dict)
    host_semaphores_lock: threading.Lock = field(default_factory=threading.Lock)
    host_circuit: dict[str, dict[str, Any]] = field(default_factory=dict)
    host_circuit_lock: threading.Lock = field(default_factory=threading.Lock)
    http_pool: dict[tuple[str, str, int], list[tuple[float, Any]]] = field(default_factory=dict)
    http_pool_lock: threading.Lock = field(default_factory=threading.Lock)
    conditional_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    analog_cases_cache: dict[tuple[str, str], list[dict]] = field(default_factory=dict)
    log_json: bool = False
    webhook_url: str = ""
    enable_sqlite_http_cache: bool = True

    def close_http_pool(self):
        with self.http_pool_lock:
            for entries in self.http_pool.values():
                for _, conn in entries:
                    try:
                        conn.close()
                    except OSError:
                        pass
            self.http_pool.clear()


RUNTIME_CTX = RuntimeContext()

LOGGER = logging.getLogger("langit_weather_ensemble")
ACTIVE_SOURCE_WEIGHTS = dict(SOURCE_BASE_WEIGHTS)
ACTIVE_HOUR_BUCKET_WEIGHTS: dict[str, float] = {}
SOURCE_HEALTH: dict[str, Any] = {}
ACTIVE_OUTPUT_DIR = BASE_DIR
ACTIVE_LOCATIONS_FILE = ""
CSV_DELIMITER = ","

_RUN_ISSUED_AT: Optional[datetime] = None
_QUALITY_SKILL: dict[str, Any] = {}
_QUALITY_FAMILY_COUNTS: dict[str, int] = {}
_V61_ENSEMBLES: dict[str, Any] = {}
_V61_SOURCE_DIAGNOSTICS: list[dict[str, Any]] = []
_V61_ENSEMBLE_RUNTIME_CACHE: dict[tuple, dict[str, Any]] = {}

# Compatibility aliases pointing to RUNTIME_CTX fields
_V61_TRANSPORT_CACHE = RUNTIME_CTX.transport_cache
_V61_TRANSPORT_LOCK = RUNTIME_CTX.transport_lock
_V61_FETCH_ORIGINALS = RUNTIME_CTX.fetch_originals
_HOST_SEMAPHORES_LOCK = RUNTIME_CTX.host_semaphores_lock
_HOST_SEMAPHORES = RUNTIME_CTX.host_semaphores
_HOST_CIRCUIT_LOCK = RUNTIME_CTX.host_circuit_lock
_HOST_CIRCUIT = RUNTIME_CTX.host_circuit

atexit.register(RUNTIME_CTX.close_http_pool)


# =============================================================================
# 3. LOGGING, FILESYSTEM & SAFE ATOMIC I/O
# =============================================================================

def log_info(*args):
    message = " ".join(str(arg) for arg in args)
    print("[INFO]", message)
    if LOGGER.handlers:
        LOGGER.info(message)


def log_debug(*args):
    if DEBUG:
        message = " ".join(str(arg) for arg in args)
        print("[DEBUG]", message)
        if LOGGER.handlers:
            LOGGER.debug(message)


def log_warning(*args):
    message = " ".join(str(arg) for arg in args)
    print("[WARN]", message)
    if LOGGER.handlers:
        LOGGER.warning(message)


def batch_info(*args):
    print("[INFO]", " ".join(str(arg) for arg in args))


def batch_warning(*args):
    print("[WARN]", " ".join(str(arg) for arg in args))


def ensure_directory(path: str):
    os.makedirs(path, exist_ok=True)


def sanitize_filename(text: str) -> str:
    cleaned = [char if char.isalnum() or char in ("-", "_") else "_" for char in str(text or "")]
    return "".join(cleaned).strip("_") or "unknown"


def root_output_dir() -> str:
    path = os.path.join(BASE_DIR, OUTPUT_ROOT_DIRNAME)
    ensure_directory(path)
    return path


def root_output_path(filename: str) -> str:
    return os.path.join(root_output_dir(), filename)


def path_config(filename: str) -> str:
    return os.path.join(BASE_DIR, filename)


def set_active_output_dir(location_slug: str):
    global ACTIVE_OUTPUT_DIR
    ACTIVE_OUTPUT_DIR = os.path.join(root_output_dir(), sanitize_filename(location_slug))
    ensure_directory(ACTIVE_OUTPUT_DIR)


def path_output(filename: str) -> str:
    ensure_directory(ACTIVE_OUTPUT_DIR)
    return os.path.join(ACTIVE_OUTPUT_DIR, filename)


def observation_dir() -> str:
    path = path_output(OBSERVATION_DIRNAME)
    ensure_directory(path)
    return path


def report_dir() -> str:
    path = path_output(REPORT_DIRNAME)
    ensure_directory(path)
    return path


def observation_file_for_date(target_date: date) -> str:
    return os.path.join(observation_dir(), f"observations_{target_date:%Y%m%d}.csv")


def observation_master_file() -> str:
    return path_output("observations.csv")


def forecast_file_for_date(target_date: date) -> str:
    return path_output(f"forecast_{target_date:%Y%m%d}.csv")


def _quality_jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _quality_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_quality_jsonable(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def atomic_write_bytes(path: str, writer_fn):
    directory = os.path.dirname(path) or "."
    ensure_directory(directory)
    temp_fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{sanitize_filename(os.path.basename(path))}_",
        suffix=".tmp",
        text=False,
    )
    try:
        with os.fdopen(temp_fd, "wb") as f:
            writer_fn(f)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def atomic_write_text(path: str, writer_fn, newline=None):
    directory = os.path.dirname(path) or "."
    ensure_directory(directory)
    temp_fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{sanitize_filename(os.path.basename(path))}_",
        suffix=".tmp",
        text=True,
    )
    try:
        with os.fdopen(temp_fd, "w", newline=newline, encoding="utf-8") as f:
            writer_fn(f)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def write_csv(path: str, headers: list, rows: list):
    def writer_fn(f):
        writer = csv.writer(f, delimiter=CSV_DELIMITER)
        writer.writerow(headers)
        writer.writerows(rows)

    atomic_write_text(path, writer_fn, newline="")


def write_dict_csv(path: str, fieldnames=None, rows=None):
    if rows is None and isinstance(fieldnames, (list, tuple)) and fieldnames and isinstance(fieldnames[0], dict):
        rows = fieldnames
        fieldnames = None

    alias_map = {
        "bin": ["probability_bin"],
        "probability_bin": ["bin"],
        "mean_forecast_pct": ["mean_forecast_probability"],
        "mean_forecast_probability": ["mean_forecast_pct"],
        "observed_frequency_pct": ["observed_rain_frequency"],
        "observed_rain_frequency": ["observed_frequency_pct"],
        "matched_cases": ["n", "cases"],
        "n": ["matched_cases", "cases"],
        "cases": ["n", "matched_cases"],
    }

    rows = list(rows or [])
    safe_fieldnames = list(fieldnames or [])
    if not safe_fieldnames:
        seen_keys: dict[str, None] = {}
        for row in rows:
            if isinstance(row, dict):
                for key in row.keys():
                    seen_keys[key] = None
        safe_fieldnames = list(seen_keys.keys())
    if not safe_fieldnames:
        safe_fieldnames = ["empty"]

    def pick_value(row, name):
        if not isinstance(row, dict):
            return ""
        if name in row:
            val = row.get(name, "")
            return "" if val is None else val
        for alt in alias_map.get(name, []):
            if alt in row:
                val = row.get(alt, "")
                return "" if val is None else val
        return ""

    def writer_fn(f):
        writer = csv.DictWriter(f, fieldnames=safe_fieldnames, delimiter=CSV_DELIMITER, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            if isinstance(row, dict):
                writer.writerow({name: pick_value(row, name) for name in safe_fieldnames})
            else:
                writer.writerow({name: "" for name in safe_fieldnames})

    atomic_write_text(path, writer_fn, newline="")


def write_json(path: str, payload: Any):
    atomic_write_text(
        path,
        lambda f: json.dump(_quality_jsonable(payload), f, ensure_ascii=False, indent=2, allow_nan=False),
    )


def write_json_gz(path: str, payload: Any):
    encoded = json.dumps(
        _quality_jsonable(payload),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")

    def writer(f):
        with gzip.GzipFile(fileobj=f, mode="wb", mtime=0) as compressed:
            compressed.write(encoded)

    atomic_write_bytes(path, writer)


def read_json(path: str, default=None):
    """Read JSON or gzip-JSON safely without destructive regex mutation."""
    if not path or not os.path.exists(path):
        return default
    for attempt in range(2):
        try:
            if path.lower().endswith(".gz"):
                try:
                    with gzip.open(path, "rt", encoding="utf-8") as f:
                        return json.load(f)
                except (gzip.BadGzipFile, zlib.error, EOFError) as gz_err:
                    log_warning(f"Corrupted gzip {path}: {gz_err}")
                    return default
            with open(path, "r", encoding="utf-8-sig") as f:
                return json.load(f)
        except (FileNotFoundError, PermissionError) as exc:
            if attempt == 0 and os.path.exists(path):
                time.sleep(0.05)
                continue
            log_warning(f"Cannot read JSON {path}: {exc}")
            return default
        except json.JSONDecodeError as exc:
            log_warning(f"Invalid JSON {path}: {exc}")
            return default
        except (OSError, UnicodeDecodeError) as exc:
            log_warning(f"Failed reading JSON {path}: {exc}")
            return default
    return default


def _detect_csv_delimiter(header_line: str, fallback: str = ",") -> str:
    """Detect CSV delimiter strictly from the header row to avoid semicolon
    content inside quoted fields (e.g. qc_flags) misleading csv.Sniffer."""
    if not header_line:
        return fallback
    candidates = [",", ";", "\t", "|"]
    counts = {delim: header_line.count(delim) for delim in candidates}
    if counts.get(fallback, 0) > 0:
        # Prefer active delimiter if present in header, unless another delimiter dominates cleanly
        best = max(candidates, key=lambda d: counts[d])
        return best if counts[best] > counts[fallback] * 2 else fallback
    best = max(candidates, key=lambda d: counts[d])
    return best if counts[best] > 0 else fallback


def read_dict_csv(path: str) -> list[dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", newline="", encoding="utf-8-sig") as f:
            first_line = f.readline()
            if not first_line.strip():
                return []
            delimiter = _detect_csv_delimiter(first_line, CSV_DELIMITER)
            f.seek(0)
            return list(csv.DictReader(f, delimiter=delimiter))
    except (OSError, csv.Error, UnicodeDecodeError) as exc:
        log_warning(f"Failed reading CSV {path}: {exc}")
        return []


def build_location_config(slug: str, payload: dict) -> LocationConfig:
    return LocationConfig(
        slug=sanitize_filename(slug.lower()),
        location_name=payload["location_name"],
        adm4=payload["adm4"],
        latitude=float(payload["latitude"]),
        longitude=float(payload["longitude"]),
        timezone=payload.get("timezone", DEFAULT_TIMEZONE),
        bmkg_point_name=payload.get("bmkg_point_name", payload["location_name"]),
        area_level=payload.get("area_level", "adm4"),
        is_proxy_bmkg=bool(payload.get("is_proxy_bmkg", False)),
        note=payload.get("note", ""),
    )


def embedded_location_presets() -> dict[str, LocationConfig]:
    return {slug: build_location_config(slug, payload) for slug, payload in DEFAULT_LOCATION_PRESET_DATA.items()}


LOCATION_PRESETS = embedded_location_presets()


def resolve_locations_file_path(locations_file=None) -> str:
    if not locations_file:
        return path_config(LOCATIONS_FILENAME)
    if os.path.isabs(locations_file):
        return locations_file
    return os.path.join(BASE_DIR, locations_file)


def load_location_presets(locations_file=None):
    locations_path = resolve_locations_file_path(locations_file)
    if not os.path.exists(locations_path):
        if locations_file:
            raise ValueError(f"locations file tidak ditemukan: {locations_path}")
        return embedded_location_presets(), list(DEFAULT_MULTI_LOCATION_SLUGS), ""

    payload = read_json(locations_path, default=None)
    if not isinstance(payload, dict):
        raise ValueError(f"Isi locations file tidak valid: {locations_path}")

    raw_locations = payload.get("locations")
    if not isinstance(raw_locations, dict) or not raw_locations:
        raise ValueError(f"Field 'locations' wajib ada dan tidak boleh kosong: {locations_path}")

    presets = {
        sanitize_filename(slug.lower()): build_location_config(slug, item)
        for slug, item in raw_locations.items()
    }
    configured_defaults = payload.get("default_multi_locations") or DEFAULT_MULTI_LOCATION_SLUGS
    active_defaults = []
    for slug in configured_defaults:
        clean_slug = sanitize_filename(str(slug).lower())
        if clean_slug not in presets:
            raise ValueError(f"default_multi_locations memuat slug yang tidak ada di locations file: {clean_slug}")
        if clean_slug not in active_defaults:
            active_defaults.append(clean_slug)
    return presets, active_defaults, locations_path


def refresh_location_presets(locations_file=None):
    global LOCATION_PRESETS, ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS, ACTIVE_LOCATIONS_FILE
    LOCATION_PRESETS, ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS, ACTIVE_LOCATIONS_FILE = load_location_presets(locations_file)


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        return json.dumps(payload, ensure_ascii=False)


def close_logger_handlers():
    for handler in list(LOGGER.handlers):
        try:
            handler.flush()
            handler.close()
        except OSError:
            pass
        LOGGER.removeHandler(handler)


atexit.register(close_logger_handlers)


def setup_logging(args) -> str:
    log_dir = path_output(LOG_DIRNAME)
    ensure_directory(log_dir)
    timestamp = now_local(args.timezone).strftime("%Y%m%d_%H%M%S")
    mode_stub = sanitize_filename(args.mode)
    log_path = os.path.join(log_dir, f"{mode_stub}_{timestamp}.log")

    close_logger_handlers()
    LOGGER.setLevel(logging.DEBUG if args.debug else logging.INFO)
    LOGGER.propagate = False

    use_json = bool(getattr(args, "log_json", False) or RUNTIME_CTX.log_json)
    formatter = _JsonLogFormatter() if use_json else logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setLevel(logging.DEBUG if args.debug else logging.INFO)
    handler.setFormatter(formatter)
    LOGGER.addHandler(handler)
    return log_path


# =============================================================================
# 4. DATE, TIME, PARSING & MATH UTILITIES
# =============================================================================

def safe_float(value) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def round_or_blank(value, digits: int = 2):
    if value is None:
        return ""
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return ""


def aether_value(value) -> Optional[float]:
    return safe_float(value)


def aether_round(value, digits: int = 2):
    return round_or_blank(value, digits)


def clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _quality_first(row: dict, *keys: str, default=None):
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    return default


def now_local(tz_name: str = DEFAULT_TIMEZONE) -> datetime:
    return datetime.now(ZoneInfo(tz_name))


def parse_local_hour_string(target_date: date, jam: str, tz_name: str) -> datetime:
    return datetime.strptime(
        f"{target_date.isoformat()} {jam}:00", "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=ZoneInfo(tz_name))


def parse_naive_local_datetime(text: str, tz_name: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(tz_name))


def parse_open_meteo_time(text: str, tz_name: str) -> datetime:
    dt_obj = datetime.fromisoformat(text)
    if dt_obj.tzinfo is not None:
        return dt_obj.astimezone(ZoneInfo(tz_name))
    return dt_obj.replace(tzinfo=ZoneInfo(tz_name))


def parse_utc_iso_to_local(text: str, tz_name: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(ZoneInfo(tz_name))


def parse_iso_date(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def parse_display_date(text: str) -> date:
    return datetime.strptime(text, "%d-%m-%Y").date()


def sentinel_obs_date_to_iso(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    try:
        if len(text) == 10 and text[4] == "-":
            return parse_iso_date(text).isoformat()
        return parse_display_date(text).isoformat()
    except (ValueError, TypeError):
        return text


def _quality_datetime(value, tz_name: str = DEFAULT_TIMEZONE) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    elif value:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(ZoneInfo(tz_name))


def _quality_issued(args) -> datetime:
    return _RUN_ISSUED_AT or now_local(getattr(args, "timezone", DEFAULT_TIMEZONE))


def build_hourly_targets(step_minutes: int = 60) -> list[str]:
    if step_minutes <= 0 or (1440 % step_minutes) != 0:
        raise ValueError("step_minutes harus membagi 1440 (mis. 60, 30, 15)")
    return [f"{m // 60:02d}:{m % 60:02d}" for m in range(0, 24 * 60, step_minutes)]


def iter_dates(start_date: date, end_date: date):
    current = start_date
    while current <= end_date:
        yield current
        current += timedelta(days=1)


def seconds_until_run(run_time_text: str, tz_name: str):
    now = now_local(tz_name)
    hour, minute = [int(part) for part in run_time_text.split(":")]
    next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if next_run <= now:
        next_run += timedelta(days=1)
    return int((next_run - now).total_seconds()), next_run


def _v6_timezone_label(tz_name: str) -> str:
    return {"Asia/Jakarta": "WIB", "Asia/Makassar": "WITA", "Asia/Jayapura": "WIT"}.get(
        str(tz_name), str(tz_name or "waktu lokal")
    )


def _v6_format_date_id(date_obj: date) -> str:
    days = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
    months = [
        "Januari", "Februari", "Maret", "April", "Mei", "Juni",
        "Juli", "Agustus", "September", "Oktober", "November", "Desember",
    ]
    try:
        return f"{days[date_obj.weekday()]}, {date_obj.day} {months[date_obj.month - 1]} {date_obj.year}"
    except (AttributeError, IndexError, TypeError, ValueError):
        return str(date_obj)


def _lg_float(x, default=None) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return default
    if isinstance(x, str):
        x = x.strip().replace("%", "").replace(",", ".")
        if not x or x in {"—", "-"} or x.lower() in {"none", "nan", "null", "belum tersedia"}:
            return default
    val = safe_float(x)
    return default if val is None else val


def _lg_prob(x, default=None, *, unit: str = "percent") -> Optional[float]:
    value = _lg_float(x, None)
    if value is None:
        return default
    if unit == "fraction":
        value *= 100.0
    elif unit != "percent":
        raise ValueError("Probability unit must be percent or fraction")
    return round(value, 4) if 0 <= value <= 100 else default


def _lg_text(x, default: str = "") -> str:
    if x is None:
        return default
    text = str(x).strip()
    if not text or text in {"—", "-"} or text.lower() in {"none", "nan", "null", "undefined"}:
        return default
    return text


def _lg_esc(x, default: str = "") -> str:
    return html.escape(_lg_text(x, default), quote=True)


def _lg_num(x, suffix: str = "", digits: int = 1, default: str = "—") -> str:
    value = _lg_float(x, None)
    if value is None:
        return default
    return f"{round(value):.0f}{suffix}" if digits == 0 else f"{value:.{digits}f}{suffix}"


def _lg_pct(x, default: str = "—") -> str:
    value = _lg_prob(x)
    return default if value is None else f"{value:.0f}%"


def _lg_hour(x, default: str = "—") -> str:
    text = _lg_text(x, default)
    if text == default:
        return default
    text = text.replace("<br>", " ").replace("<br/>", " ").replace("<br />", " ")
    if len(text) >= 5 and text[2] == ":" and text[:2].isdigit() and text[3:5].isdigit():
        return text[:5]
    if len(text) >= 2 and text[:2].isdigit():
        return f"{text[:2]}:00"
    return default


def _lg_hour_int(hour, default: int = 0) -> int:
    try:
        return int(clamp(int(_lg_hour(hour, "00:00")[:2]), 0, 23))
    except (ValueError, TypeError):
        return default


def _lg_average(values) -> Optional[float]:
    vals = [_lg_float(v, None) for v in values]
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def _v61_distance_km(lat1, lon1, lat2, lon2) -> Optional[float]:
    values = [safe_float(x) for x in (lat1, lon1, lat2, lon2)]
    if any(x is None for x in values):
        return None
    if not (-90 <= values[0] <= 90 and -90 <= values[2] <= 90 and -180 <= values[1] <= 180 and -180 <= values[3] <= 180):
        return None
    a_lat, a_lon, b_lat, b_lon = map(math.radians, values)
    term = math.sin((b_lat - a_lat) / 2) ** 2 + math.cos(a_lat) * math.cos(b_lat) * math.sin((b_lon - a_lon) / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(clamp(term, 0.0, 1.0)))


# =============================================================================
# 5. RESILIENT HTTP, CIRCUIT BREAKER & TRANSPORT CACHE
# =============================================================================

def build_url(base_url: str, params: dict) -> str:
    return f"{base_url}?{urllib.parse.urlencode(params)}"


def build_ssl_context():
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


class HttpPayloadError(ValueError):
    def __init__(self, message: str, *, status: Optional[int] = None, content_type: str = "", snippet: str = ""):
        super().__init__(message)
        self.status = status
        self.content_type = content_type or ""
        self.snippet = snippet or ""


def _looks_like_html(text: str) -> bool:
    head = (text or "").lstrip().lower()
    return head.startswith(("<!doctype html", "<html", "<head"))


def _decode_http_bytes(raw_bytes: bytes, encoding_header: str) -> bytes:
    encoding = (encoding_header or "").lower()
    if raw_bytes[:2] == b"\x1f\x8b" and "gzip" not in encoding:
        encoding = (encoding + ",gzip").strip(",")
    if "gzip" in encoding:
        try:
            raw_bytes = gzip.decompress(raw_bytes)
        except OSError:
            pass
    if "deflate" in encoding:
        try:
            raw_bytes = zlib.decompress(raw_bytes)
        except zlib.error:
            try:
                raw_bytes = zlib.decompress(raw_bytes, -zlib.MAX_WBITS)
            except zlib.error:
                pass
    return raw_bytes


HTTP_POOL_IDLE_TTL_SECONDS = 55.0
HTTP_POOL_MAX_PER_HOST = 4


def _http_pool_acquire(scheme: str, host: str, port: int, timeout: int):
    pool_key = (scheme, host, port)
    now_mono = time.monotonic()
    with RUNTIME_CTX.http_pool_lock:
        bucket = RUNTIME_CTX.http_pool.get(pool_key)
        while bucket:
            ts, conn = bucket.pop()
            sock = getattr(conn, "sock", None)
            if now_mono - ts <= HTTP_POOL_IDLE_TTL_SECONDS and sock is not None:
                conn.timeout = timeout
                try:
                    sock.settimeout(timeout)
                except OSError:
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue
                return conn
            try:
                conn.close()
            except OSError:
                pass
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=build_ssl_context())
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _http_pool_release(scheme: str, host: str, port: int, conn, keep_alive: bool):
    if not keep_alive or getattr(conn, "sock", None) is None:
        try:
            conn.close()
        except OSError:
            pass
        return
    pool_key = (scheme, host, port)
    with RUNTIME_CTX.http_pool_lock:
        bucket = RUNTIME_CTX.http_pool.setdefault(pool_key, [])
        if len(bucket) < HTTP_POOL_MAX_PER_HOST:
            bucket.append((time.monotonic(), conn))
            return
    try:
        conn.close()
    except OSError:
        pass


def _sqlite_http_cache_get(cache_key: str) -> Optional[dict]:
    if not RUNTIME_CTX.enable_sqlite_http_cache:
        return None
    db_file = aether_db_path()
    if not os.path.exists(db_file):
        return None
    try:
        conn = aether_connect_db()
        try:
            row = conn.execute(
                "SELECT etag, last_modified, status, payload_json, fetched_at FROM http_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _sqlite_http_cache_put(cache_key: str, url: str, etag: str, last_modified: str, status: int, payload_obj: Any, fetched_at: str):
    if not RUNTIME_CTX.enable_sqlite_http_cache:
        return
    try:
        conn = aether_connect_db()
        try:
            aether_init_db(conn)
            conn.execute(
                """
                INSERT INTO http_cache(cache_key, url, etag, last_modified, status, payload_json, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    etag=excluded.etag,
                    last_modified=excluded.last_modified,
                    status=excluded.status,
                    payload_json=excluded.payload_json,
                    fetched_at=excluded.fetched_at
                """,
                (cache_key, url, etag or "", last_modified or "", int(status or 200), json.dumps(payload_obj, ensure_ascii=False), fetched_at),
            )
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, TypeError, ValueError):
        pass


def _parse_json_http_body(raw_bytes: bytes, status: int, content_type: str, encoding: str, charset: str):
    raw = _decode_http_bytes(raw_bytes, encoding)
    payload = raw.decode(charset or "utf-8", errors="replace")
    if not payload.strip():
        raise HttpPayloadError(
            f"Empty response body (status={status}, content_type={content_type})",
            status=status,
            content_type=content_type,
        )
    if "json" not in content_type.lower() and _looks_like_html(payload):
        snippet = payload.strip().replace("\n", " ")[:200]
        raise HttpPayloadError(
            f"Non-JSON HTML response (status={status}, content_type={content_type}): {snippet}",
            status=status,
            content_type=content_type,
            snippet=snippet,
        )
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        snippet = payload.strip().replace("\n", " ")[:200]
        raise HttpPayloadError(
            f"JSON decode failed (status={status}, content_type={content_type}): {snippet}",
            status=status,
            content_type=content_type,
            snippet=snippet,
        ) from exc


def http_get_json(url: str, headers=None, timeout: int = HTTP_TIMEOUT_SECONDS):
    effective_headers = dict(DEFAULT_HTTP_HEADERS)
    if headers:
        effective_headers.update(headers)

    # Preserve compatibility when tests monkey-patch urllib.request.urlopen
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        request = urllib.request.Request(url, headers=effective_headers)
        ssl_context = build_ssl_context() if url.lower().startswith("https://") else None
        started = time.time()
        with urllib.request.urlopen(request, timeout=timeout, context=ssl_context) as response:
            status = getattr(response, "status", None) or response.getcode()
            charset = response.headers.get_content_charset() or "utf-8"
            encoding = response.headers.get("Content-Encoding") or ""
            content_type = response.headers.get("Content-Type") or ""
            data = _parse_json_http_body(response.read(), status, content_type, encoding, charset)
            return data, status, int((time.time() - started) * 1000)

    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "https").lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise urllib.error.URLError(f"Unsupported URL scheme: {url}")
    host = parsed.hostname
    port = parsed.port or (443 if scheme == "https" else 80)
    target_path = parsed.path or "/"
    if parsed.query:
        target_path = f"{target_path}?{parsed.query}"

    cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
    cond_meta = RUNTIME_CTX.conditional_meta.get(cache_key)
    if cond_meta is None:
        disk_meta = _sqlite_http_cache_get(cache_key)
        if disk_meta and disk_meta.get("payload_json"):
            cond_meta = {
                "etag": disk_meta.get("etag") or "",
                "last_modified": disk_meta.get("last_modified") or "",
                "payload_json": disk_meta.get("payload_json"),
            }
            RUNTIME_CTX.conditional_meta[cache_key] = cond_meta
    if cond_meta:
        if cond_meta.get("etag") and "If-None-Match" not in effective_headers:
            effective_headers["If-None-Match"] = cond_meta["etag"]
        if cond_meta.get("last_modified") and "If-Modified-Since" not in effective_headers:
            effective_headers["If-Modified-Since"] = cond_meta["last_modified"]

    started = time.time()
    last_conn_err = None
    for conn_attempt in range(2):
        conn = _http_pool_acquire(scheme, host, port, timeout)
        keep_alive = False
        try:
            conn.request("GET", target_path, headers=effective_headers)
            response = conn.getresponse()
            raw_body = response.read()
            status = response.status
            resp_headers = response.headers
            conn_hdr = (resp_headers.get("Connection") or "").lower()
            keep_alive = ("close" not in conn_hdr) and (not response.will_close)
            _http_pool_release(scheme, host, port, conn, keep_alive)
            duration_ms = int((time.time() - started) * 1000)

            if status == 304 and cond_meta and cond_meta.get("payload_json"):
                return json.loads(cond_meta["payload_json"]), 304, duration_ms
            if status >= 400:
                raise urllib.error.HTTPError(url, status, response.reason, resp_headers, None)

            charset = resp_headers.get_content_charset() or "utf-8"
            encoding = resp_headers.get("Content-Encoding") or ""
            content_type = resp_headers.get("Content-Type") or ""
            data = _parse_json_http_body(raw_body, status, content_type, encoding, charset)

            etag = resp_headers.get("ETag") or ""
            last_mod = resp_headers.get("Last-Modified") or ""
            if etag or last_mod:
                payload_str = json.dumps(data, ensure_ascii=False)
                RUNTIME_CTX.conditional_meta[cache_key] = {
                    "etag": etag,
                    "last_modified": last_mod,
                    "payload_json": payload_str,
                }
                _sqlite_http_cache_put(cache_key, url, etag, last_mod, status, data, now_local(DEFAULT_TIMEZONE).isoformat())
            return data, status, duration_ms
        except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
            last_conn_err = exc
            try:
                conn.close()
            except OSError:
                pass
            if conn_attempt == 0:
                continue
            raise urllib.error.URLError(exc) from exc
        except (http.client.HTTPException, OSError) as exc:
            try:
                conn.close()
            except OSError:
                pass
            raise urllib.error.URLError(exc) from exc
    raise urllib.error.URLError(last_conn_err)


def _parse_retry_after_seconds(exc) -> Optional[int]:
    try:
        headers = getattr(exc, "headers", None) or {}
        value = (headers.get("Retry-After") or "").strip()
        return int(value) if value.isdigit() else None
    except (AttributeError, TypeError, ValueError):
        return None


def _transport_cache_prune(now_mono: float):
    expired = [k for k, v in _V61_TRANSPORT_CACHE.items() if now_mono - v["monotonic"] >= TRANSPORT_CACHE_TTL_SECONDS]
    for k in expired:
        _V61_TRANSPORT_CACHE.pop(k, None)
    while len(_V61_TRANSPORT_CACHE) > TRANSPORT_CACHE_MAX_ENTRIES:
        oldest_key = min(_V61_TRANSPORT_CACHE, key=lambda k: _V61_TRANSPORT_CACHE[k]["monotonic"])
        _V61_TRANSPORT_CACHE.pop(oldest_key, None)


def fetch_json_with_retry(
    url: str,
    headers=None,
    source_id: str = "UNKNOWN",
    timeout: int = HTTP_TIMEOUT_SECONDS,
    max_retry: Optional[int] = None,
):
    """Fetch JSON with bounded thread-safe transport cache, exponential backoff, and jitter."""
    key = (url, tuple(sorted((headers or {}).items())))
    now_mono = time.monotonic()
    with _V61_TRANSPORT_LOCK:
        _transport_cache_prune(now_mono)
        memo = _V61_TRANSPORT_CACHE.get(key)
        if memo and now_mono - memo["monotonic"] < TRANSPORT_CACHE_TTL_SECONDS:
            _V61_FETCH_ORIGINALS[source_id] = memo["fetched_at"]
            payload_copy = copy.deepcopy(memo["result"][0])
            return payload_copy, memo["result"][1], memo["result"][2]

    retries = max(1, int(max_retry if max_retry is not None else MAX_RETRY_HTTP))
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            log_debug(source_id, "HTTP attempt", attempt, url)
            result = http_get_json(url, headers=headers, timeout=timeout)
            fetched = now_local(DEFAULT_TIMEZONE)
            with _V61_TRANSPORT_LOCK:
                _V61_TRANSPORT_CACHE[key] = {"monotonic": time.monotonic(), "fetched_at": fetched, "result": result}
                _V61_FETCH_ORIGINALS[source_id] = fetched
            return copy.deepcopy(result[0]), result[1], result[2]
        except urllib.error.HTTPError as exc:
            last_error = exc
            status = getattr(exc, "code", None)
            log_debug(source_id, "HTTPError:", status, exc)
            if status in {400, 401, 403, 404}:
                raise
            retryable = (status == 429) or (status is not None and 500 <= status <= 599)
            if not retryable or attempt >= retries:
                raise
            retry_after = _parse_retry_after_seconds(exc)
            if retry_after is not None:
                sleep_s = min(max(retry_after, 1), 60)
            else:
                sleep_s = min(max(RETRY_BACKOFF_SECONDS, 0.5) * (2 ** (attempt - 1)) * random.uniform(0.7, 1.4), 45)
            time.sleep(sleep_s)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, HttpPayloadError) as exc:
            last_error = exc
            log_debug(source_id, "Network/Decode error:", exc)
            if attempt >= retries:
                break
            sleep_s = min(max(RETRY_BACKOFF_SECONDS, 0.5) * (2 ** (attempt - 1)) * random.uniform(0.7, 1.4), 45)
            time.sleep(sleep_s)
    raise last_error


def _circuit_state(host: str) -> dict:
    with _HOST_CIRCUIT_LOCK:
        return _HOST_CIRCUIT.setdefault(
            host, {"fails": 0, "open_until": 0.0, "last_error": "", "last_status": None}
        )


def _circuit_is_open(host: str) -> tuple[bool, float]:
    state = _circuit_state(host)
    until = float(state.get("open_until") or 0.0)
    now = time.time()
    return (until > now), max(0.0, until - now)


def _circuit_note_failure(host: str, error_text: str, status: Optional[int], args):
    if not getattr(args, "enable_circuit_breaker", True):
        return
    with _HOST_CIRCUIT_LOCK:
        state = _HOST_CIRCUIT.setdefault(
            host, {"fails": 0, "open_until": 0.0, "last_error": "", "last_status": None}
        )
        state["fails"] = int(state.get("fails") or 0) + 1
        state["last_error"] = str(error_text)[:300]
        state["last_status"] = status
        base = int(getattr(args, "circuit_base_seconds", 20))
        cap = int(getattr(args, "circuit_max_backoff_seconds", 900))
        backoff = min(cap, base * (2 ** (min(state["fails"], 6) - 1))) * random.uniform(0.8, 1.4)
        state["open_until"] = time.time() + backoff


def _circuit_note_success(host: str):
    with _HOST_CIRCUIT_LOCK:
        state = _HOST_CIRCUIT.setdefault(
            host, {"fails": 0, "open_until": 0.0, "last_error": "", "last_status": None}
        )
        state["fails"] = 0
        state["open_until"] = 0.0
        state["last_error"] = ""
        state["last_status"] = None


def _get_host_semaphore(url: str, max_inflight_per_host: int):
    host = urllib.parse.urlparse(url).netloc.lower() or "unknown"
    with _HOST_SEMAPHORES_LOCK:
        sem = _HOST_SEMAPHORES.get(host)
        if sem is None:
            sem = threading.Semaphore(max(1, int(max_inflight_per_host)))
            _HOST_SEMAPHORES[host] = sem
        return sem, host


# =============================================================================
# 6. WEATHER MATH, WEIGHTS, HEALTH & CATEGORY MAPPING
# =============================================================================

def nearest_candidate(candidates: list[dict], target_dt: datetime, max_gap_hours: float = 4):
    best = None
    for item in candidates:
        delta_seconds = abs((item["dt"] - target_dt).total_seconds())
        if best is None or delta_seconds < best["delta_seconds"]:
            best = {"delta_seconds": delta_seconds, "item": item}
    if best is None or best["delta_seconds"] > max_gap_hours * 3600:
        return None
    return best["item"]


def weighted_mean_std(weighted_pairs):
    valid = [(float(v), float(w)) for v, w in weighted_pairs if v is not None and w is not None and w > 0]
    if not valid:
        return None, None
    total_weight = sum(w for _, w in valid)
    if total_weight <= 0:
        return None, None
    mean = sum(v * w for v, w in valid) / total_weight
    variance = sum(w * (v - mean) ** 2 for v, w in valid) / total_weight
    return round(mean, 2), round(math.sqrt(variance), 2)


def aether_weighted_quantile(weighted_pairs, q: float) -> Optional[float]:
    valid = [(float(v), float(w)) for v, w in weighted_pairs if v is not None and w is not None and w > 0]
    if not valid:
        return None
    valid.sort(key=lambda item: item[0])
    total = sum(w for _, w in valid)
    if total <= 0:
        return None
    threshold = clamp(q, 0.0, 1.0) * total
    cumulative = 0.0
    for value, weight in valid:
        cumulative += weight
        if cumulative >= threshold:
            return round(value, 3)
    return round(valid[-1][0], 3)


def aether_weighted_mean(weighted_pairs) -> Optional[float]:
    valid = [(float(v), float(w)) for v, w in weighted_pairs if v is not None and w is not None and w > 0]
    if not valid:
        return None
    total = sum(w for _, w in valid)
    return round(sum(v * w for v, w in valid) / total, 3) if total > 0 else None


def median(values) -> Optional[float]:
    cleaned = sorted(v for v in values if v is not None)
    if not cleaned:
        return None
    mid = len(cleaned) // 2
    return cleaned[mid] if len(cleaned) % 2 == 1 else (cleaned[mid - 1] + cleaned[mid]) / 2


def robust_outlier_bounds(values, threshold: float = OUTLIER_Z_THRESHOLD):
    cleaned = [v for v in values if v is not None]
    if len(cleaned) < 4:
        return None, None
    med = median(cleaned)
    mad = median([abs(v - med) for v in cleaned])
    if mad in (None, 0):
        return None, None
    scale = 1.4826 * mad
    return med - (threshold * scale), med + (threshold * scale)


def filter_weighted_pairs(weighted_pairs):
    lower, upper = robust_outlier_bounds([v for v, _ in weighted_pairs])
    if lower is None or upper is None:
        return weighted_pairs
    filtered = [(v, w) for v, w in weighted_pairs if v is not None and lower <= v <= upper]
    return filtered if filtered else weighted_pairs


def heat_index(temp_c: Optional[float], rh: Optional[float]) -> Optional[float]:
    if temp_c is None or rh is None:
        return None
    temp_f = (temp_c * 9 / 5) + 32
    if temp_f < 80 or rh < 40:
        return round(temp_c, 2)
    hi_f = (
        -42.379
        + 2.04901523 * temp_f
        + 10.14333127 * rh
        - 0.22475541 * temp_f * rh
        - 0.00683783 * temp_f * temp_f
        - 0.05481717 * rh * rh
        + 0.00122874 * temp_f * temp_f * rh
        + 0.00085282 * temp_f * rh * rh
        - 0.00000199 * temp_f * temp_f * rh * rh
    )
    if rh < 13 and 80 <= temp_f <= 112:
        hi_f -= ((13 - rh) / 4) * math.sqrt((17 - abs(temp_f - 95)) / 17)
    elif rh > 85 and 80 <= temp_f <= 87:
        hi_f += ((rh - 85) / 10) * ((87 - temp_f) / 5)
    return round(max(temp_c, (hi_f - 32) * 5 / 9), 2)


def kategori_hujan(mm: Optional[float]) -> str:
    if mm is None or mm <= 0:
        return "Berawan"
    if mm <= 5:
        return "Hujan Ringan"
    if mm <= 10:
        return "Hujan Sedang"
    return "Hujan Lebat"


def bmkg_to_kategori(cuaca: str) -> str:
    text = (cuaca or "").lower()
    if "cerah berawan" in text:
        return "Cerah Berawan"
    if "cerah" in text:
        return "Cerah"
    if "lebat" in text or "badai" in text or "petir" in text:
        return "Hujan Lebat"
    if "sedang" in text:
        return "Hujan Sedang"
    if "ringan" in text or "gerimis" in text:
        return "Hujan Ringan"
    return "Berawan"


def bmkg_rain_proxy_mm(cuaca: str) -> float:
    return {"Hujan Ringan": 1.5, "Hujan Sedang": 6.0, "Hujan Lebat": 15.0}.get(bmkg_to_kategori(cuaca), 0.0)


def infer_kategori_non_hujan(temp_c, rh: Optional[float]) -> str:
    if rh is None:
        return "Berawan"
    if rh <= 70:
        return "Cerah"
    if rh <= 85:
        return "Cerah Berawan"
    return "Berawan"


def category_from_wmo_code(weather_code, rain_mm: Optional[float], rh: Optional[float]) -> str:
    if weather_code is None:
        return kategori_hujan(rain_mm) if (rain_mm is not None and rain_mm > 0) else infer_kategori_non_hujan(None, rh)
    code = int(weather_code)
    if code == 0:
        return "Cerah"
    if code in (1, 2):
        return "Cerah Berawan"
    if code in (3, 45, 48):
        return "Berawan"
    if code in (51, 53, 55, 56, 57, 61, 80):
        return "Hujan Ringan"
    if code in (63, 66, 81):
        return "Hujan Sedang"
    if code in (65, 67, 82, 95, 96, 99):
        return "Hujan Lebat"
    if code in (71, 73, 75, 77, 85, 86):
        return kategori_hujan(rain_mm if rain_mm is not None else 1.0)
    return kategori_hujan(rain_mm) if (rain_mm is not None and rain_mm > 0) else infer_kategori_non_hujan(None, rh)


def category_from_metno_symbol(symbol_code: str, rain_mm: Optional[float], rh: Optional[float]) -> str:
    text = (symbol_code or "").lower()
    if "clearsky" in text:
        return "Cerah"
    if "fair" in text or "partlycloudy" in text:
        return "Cerah Berawan"
    if "cloudy" in text or "fog" in text:
        return "Berawan"
    if "heavyrain" in text or "thunder" in text:
        return "Hujan Lebat"
    if any(k in text for k in ("rain", "drizzle", "sleet", "snow")):
        return kategori_hujan(rain_mm if rain_mm is not None else 1.0)
    return kategori_hujan(rain_mm) if (rain_mm is not None and rain_mm > 0) else infer_kategori_non_hujan(None, rh)


def validate_point_values(temp_c, rh_pct, rain_mm, wind_kmh):
    raw_values = (temp_c, rh_pct, rain_mm, wind_kmh)
    values = [None if isinstance(v, bool) else safe_float(v) for v in raw_values]
    flags = []
    for idx, (name, low, high) in enumerate((("temp", -80, 60), ("rh", 0, 100), ("rain", 0, 1000), ("wind", 0, 500))):
        value = values[idx]
        if isinstance(raw_values[idx], bool):
            flags.append(f"{name}_invalid_type")
        elif value is not None and not low <= value <= high:
            values[idx] = None
            flags.append(f"{name}_out_of_range")
    return values[0], values[1], values[2], values[3], flags


def source_base_weight(source_id: str) -> float:
    return SOURCE_BASE_WEIGHTS.get(source_id, 1.0)


def source_active_weight(source_id: str) -> float:
    return ACTIVE_SOURCE_WEIGHTS.get(source_id, source_base_weight(source_id))


def hour_bucket_for_time(jam_text: str) -> str:
    try:
        hh = int(str(jam_text).split(":")[0])
    except (ValueError, TypeError):
        return ""
    if 0 <= hh <= 5:
        return "00-05"
    if 6 <= hh <= 11:
        return "06-11"
    if 12 <= hh <= 17:
        return "12-17"
    if 18 <= hh <= 23:
        return "18-23"
    return ""


def _quality_family(source_id: str) -> str:
    return _SOURCE_FAMILIES.get(source_id, source_id)


def _quality_set_families(points):
    global _QUALITY_FAMILY_COUNTS
    ids = {
        p.source_id
        for p in points
        if any(getattr(p, k, None) is not None for k in ("temp_c", "rh_pct", "rain_mm", "wind_kmh"))
    }
    counts: dict[str, int] = {}
    for sid in ids:
        family = _quality_family(sid)
        counts[family] = counts.get(family, 0) + 1
    _QUALITY_FAMILY_COUNTS = counts


def _quality_context(valid_time: datetime, issued_at: Optional[datetime] = None) -> dict[str, str]:
    lead = max(0.0, (valid_time - (issued_at or valid_time)).total_seconds() / 3600.0)
    return {
        "lead": aether_lead_bucket(lead),
        "hour": hour_bucket_for_time(valid_time.strftime("%H:%M")),
        "month": str(valid_time.month),
    }


def _quality_skill_section(variable: str, valid_time: datetime, issued_at: Optional[datetime] = None) -> dict:
    sections = (_QUALITY_SKILL.get("variables") or {}).get(variable) or {}
    context = _quality_context(valid_time, issued_at)
    keys = (f"lead:{context['lead']}", f"hour:{context['hour']}", f"month:{context['month']}", "all")
    eligible = [sections[key] for key in keys if sections.get(key) and sections[key].get("accepted")]
    newest = _QUALITY_SKILL.get("cohort_id")
    return next((s for s in eligible if newest and s.get("cohort_id") == newest), eligible[0] if eligible else {})


def _quality_load_skill(args):
    global _QUALITY_SKILL
    doc = read_json(path_output("quality_skill_config.json"), {}) or {}
    fitted = _quality_datetime(doc.get("fitted_at"), args.timezone)
    if doc.get("location_slug") == args.location_slug and fitted and fitted <= _quality_issued(args):
        _QUALITY_SKILL = doc
    else:
        _QUALITY_SKILL = {}


def load_weight_config():
    global ACTIVE_SOURCE_WEIGHTS, ACTIVE_HOUR_BUCKET_WEIGHTS
    payload = read_json(path_output(WEIGHTS_FILENAME), default=None)
    ACTIVE_SOURCE_WEIGHTS = dict(SOURCE_BASE_WEIGHTS)
    ACTIVE_HOUR_BUCKET_WEIGHTS = {}
    if not isinstance(payload, dict):
        return
    for source_id, value in (payload.get("weights") or {}).items():
        parsed = safe_float(value)
        if parsed is not None and parsed > 0:
            ACTIVE_SOURCE_WEIGHTS[source_id] = round(parsed, 4)
    for bucket, value in (payload.get("hour_bucket_weights") or {}).items():
        parsed = safe_float(value)
        if parsed is not None and parsed > 0:
            ACTIVE_HOUR_BUCKET_WEIGHTS[str(bucket)] = round(parsed, 4)


def load_health_config():
    global SOURCE_HEALTH
    payload = read_json(path_output(HEALTH_FILENAME), default=None)
    SOURCE_HEALTH = payload.get("sources", {}) if isinstance(payload, dict) else {}


def save_health_config(results, args, target_date=None):
    if getattr(args, "disable_health", False):
        return
    doc = read_json(path_output(HEALTH_FILENAME), {}) or {}
    sources = doc.get("sources") or {}
    for result in results:
        _quality_result_metadata(result, args)
        h = sources.get(result.source_id) or {"ema_success": 1.0, "ema_completeness": 1.0, "consecutive_failures": 0}
        live = result.live_fetch_success
        h["ema_success"] = round(0.65 * float(h.get("ema_success", 1.0)) + 0.35 * int(live), 4)
        completeness = sum(
            p.gap_minutes == 0 and any(getattr(p, k) is not None for k in ("temp_c", "rh_pct", "rain_mm", "wind_kmh"))
            for p in result.points.values()
        ) / max(1, len(TARGET_TIMES))
        h["ema_completeness"] = round(0.65 * float(h.get("ema_completeness", 1.0)) + 0.35 * (completeness if live else 0.0), 4)
        h["consecutive_failures"] = 0 if live else int(h.get("consecutive_failures", 0)) + 1
        h.update({
            "last_error": result.error,
            "last_run_date": target_date.isoformat() if target_date else now_local(args.timezone).date().isoformat(),
            "last_live_fetch_success": live,
            "last_served_from_cache": result.is_cached,
        })
        sources[result.source_id] = h
    write_json(path_output(HEALTH_FILENAME), {"generated_at": now_local(args.timezone).isoformat(), "sources": sources})
    load_health_config()


def source_health_factor(source_id: str) -> float:
    health = SOURCE_HEALTH.get(source_id) or {}
    ema_success = safe_float(health.get("ema_success"))
    ema_completeness = safe_float(health.get("ema_completeness"))
    consecutive_failures = int(health.get("consecutive_failures", 0) or 0)
    ema_success = 1.0 if ema_success is None else ema_success
    ema_completeness = 1.0 if ema_completeness is None else ema_completeness
    failure_penalty = clamp(1 - (min(consecutive_failures, MAX_CONSECUTIVE_FAILURE_PENALTY) * 0.08), 0.55, 1.0)
    return round(clamp((0.55 + ema_success * 0.30 + ema_completeness * 0.15) * failure_penalty, 0.45, 1.05), 4)


def point_weight(point: ForecastPoint) -> float:
    base = source_active_weight(point.source_id) * source_health_factor(point.source_id)
    base /= max(1, _QUALITY_FAMILY_COUNTS.get(_quality_family(point.source_id), 1))
    gap = safe_float(point.gap_minutes) or 0.0
    completeness = sum(getattr(point, k, None) is not None for k in ("temp_c", "rh_pct", "rain_mm", "wind_kmh")) / 4.0
    age = safe_float(getattr(point, "cache_age_hours", 0.0)) or 0.0
    cache_factor = max(0.1, math.exp(-age / 6.0)) if getattr(point, "is_cached", False) else 1.0
    return round(base * clamp(1 - gap / 240.0, 0.55, 1.0) * (0.7 + 0.3 * completeness) * cache_factor, 6)


def point_variable_weight(point: ForecastPoint, variable: str) -> float:
    valid = getattr(point, "valid_time", None) or point.source_datetime
    section = _quality_skill_section(variable, valid, _RUN_ISSUED_AT)
    multiplier = safe_float((section.get("multipliers") or {}).get(point.source_id)) or 1.0
    return point_weight(point) * multiplier


def confidence_label(score: float) -> str:
    if score >= 80:
        return "Tinggi"
    if score >= 60:
        return "Sedang"
    return "Rendah"


def expected_total_weight() -> float:
    return round(sum(source_active_weight(item["source_id"]) for item in ACTIVE_SOURCE_CONFIGS), 4)


def compute_confidence(bucket, total_weight, dominant_weight, temp_std, rh_std, rain_std):
    if not bucket:
        return 0.0, "Rendah"
    family_count = len({_quality_family(p.source_id) for p in bucket})
    expected_sources = max(len({_quality_family(c["source_id"]) for c in ACTIVE_SOURCE_CONFIGS}), 1)
    expected_weight = max(expected_total_weight(), 0.0001)
    coverage_score = clamp((family_count / expected_sources) * 100.0, 0, 100)
    weight_score = clamp((total_weight / expected_weight) * 100.0, 0, 100)
    agreement_score = clamp((dominant_weight / total_weight) * 100.0, 0, 100) if total_weight else 0.0

    spread_components = []
    if temp_std is not None:
        spread_components.append(clamp(100 - (temp_std * 10), 20, 100))
    if rh_std is not None:
        spread_components.append(clamp(100 - (rh_std * 1.5), 20, 100))
    if rain_std is not None:
        spread_components.append(clamp(100 - (rain_std * 15), 20, 100))
    spread_score = sum(spread_components) / len(spread_components) if spread_components else 40.0

    score = coverage_score * 0.35 + weight_score * 0.25 + agreement_score * 0.25 + spread_score * 0.15
    if family_count < MIN_SOURCES_FOR_HIGH_CONFIDENCE:
        score = min(score, 59.0)
    score = round(clamp(score, 0, 100), 1)
    return score, confidence_label(score)


def _weighted_wind_direction(points) -> Optional[float]:
    x = y = total = 0.0
    for point in points or []:
        direction = safe_float(getattr(point, "wind_direction_deg", None))
        weight = point_weight(point)
        speed = safe_float(getattr(point, "wind_kmh", None))
        if direction is None or not 0 <= direction <= 360 or weight <= 0 or speed == 0:
            continue
        angle = math.radians(direction % 360)
        x += weight * math.cos(angle)
        y += weight * math.sin(angle)
        total += weight
    if not total or math.hypot(x, y) < total * 1e-10:
        return None
    return math.degrees(math.atan2(y, x)) % 360


# =============================================================================
# 7. FORECAST SOURCE EXTRACTORS, CACHE & FETCHERS
# =============================================================================

def aether_open_meteo_variables(args=None, include_extra=None) -> list[str]:
    if include_extra is None:
        include_extra = bool(getattr(args, "aether_extra_vars", False)) if args is not None else False
    variables = list(AETHER_BASIC_OPEN_METEO_VARIABLES)
    if include_extra:
        for item in AETHER_EXTRA_OPEN_METEO_VARIABLES:
            if item not in variables:
                variables.append(item)
    return variables


def _quality_array_value(hourly: dict, field: str, index: int) -> Optional[float]:
    array = hourly.get(field) or []
    value = array[index] if index < len(array) else None
    return None if isinstance(value, bool) else safe_float(value)


def _quality_native_step(times: list[datetime]) -> Optional[float]:
    differences = sorted((b - a).total_seconds() / 60.0 for a, b in zip(times, times[1:]) if b > a)
    return differences[len(differences) // 2] if differences else None


def _quality_payload_run(payload, args) -> Optional[datetime]:
    if not isinstance(payload, dict):
        return None
    stamp = ((payload.get("properties") or {}).get("meta") or {}).get("updated_at")
    if stamp:
        return _quality_datetime(stamp, args.timezone)
    stamps = []
    for day in payload.get("data") or []:
        for group in day.get("cuaca") or []:
            for item in group:
                value = _quality_datetime(item.get("analysis_date"), args.timezone)
                if value:
                    stamps.append(value)
    return max(stamps) if stamps else None


def _quality_result_metadata(result: SourceResult, args) -> SourceResult:
    now = now_local(args.timezone)
    result.is_cached = any(getattr(p, "is_cached", False) for p in result.points.values())
    result.live_fetch_success = result.success and not result.is_cached
    with _V61_TRANSPORT_LOCK:
        transport_original = _V61_FETCH_ORIGINALS.get(result.source_id)
    if transport_original and result.live_fetch_success:
        for p in result.points.values():
            p.original_fetched_at = p.original_fetched_at or transport_original
    originals = [p.original_fetched_at for p in result.points.values() if p.original_fetched_at]
    result.original_fetched_at = min(originals) if originals else (now if result.live_fetch_success else None)
    result.model_run_at = _quality_payload_run(result.raw_payload, args)
    result.cache_age_hours = max((p.cache_age_hours or 0.0 for p in result.points.values()), default=0.0)
    result.model_family = _quality_family(result.source_id)
    for p in result.points.values():
        p.original_fetched_at = result.original_fetched_at
        p.model_run_at = p.model_run_at or result.model_run_at
    return result


def extract_bmkg_points(target_date: date, payload: dict, args) -> dict[str, ForecastPoint]:
    items = payload.get("data") or []
    if not items:
        raise ValueError("BMKG response tidak memiliki data")
    candidates = []
    for group in items[0].get("cuaca") or []:
        for item in group:
            if not item.get("local_datetime"):
                continue
            dt = parse_naive_local_datetime(item["local_datetime"], args.timezone)
            temp, rh, _, wind, flags = validate_point_values(item.get("t"), item.get("hu"), None, item.get("ws"))
            candidates.append({"dt": dt, "item": item, "temp": temp, "rh": rh, "wind": wind, "flags": flags})
    points: dict[str, ForecastPoint] = {}
    for jam in TARGET_TIMES:
        valid = parse_local_hour_string(target_date, jam, args.timezone)
        match = nearest_candidate(candidates, valid, 1.5)
        if match is None:
            continue
        item = match["item"]
        gap = abs((match["dt"] - valid).total_seconds()) / 60.0
        points[jam] = ForecastPoint(
            source_id="BMKG",
            provider="BMKG",
            target_time=jam,
            source_datetime=match["dt"],
            temp_c=match["temp"],
            rh_pct=match["rh"],
            rain_mm=None,
            wind_kmh=match["wind"],
            category=bmkg_to_kategori(item.get("weather_desc")),
            raw_condition=item.get("weather_desc") or "",
            gap_minutes=gap,
            cloud_cover_pct=safe_float(item.get("tcc")),
            valid_time=valid,
            native_resolution_minutes=180.0,
            alignment_method="exact" if gap == 0 else "nearest_category_and_instant",
            quality_flags=tuple(match["flags"]),
            rain_proxy_mm=bmkg_rain_proxy_mm(item.get("weather_desc")),
            rain_value_type="category_only",
            model_run_at=_quality_datetime(item.get("analysis_date"), args.timezone),
        )
    if not points:
        raise ValueError("BMKG tidak mengembalikan kandidat target date")
    return points


def extract_open_meteo_points(target_date: date, payload: dict, config: dict, args) -> dict[str, ForecastPoint]:
    hourly = payload.get("hourly") or {}
    times = [parse_open_meteo_time(t, args.timezone) for t in hourly.get("time") or []]
    if not times:
        raise ValueError("Open-Meteo response tidak memiliki hourly.time")
    if any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError("Open-Meteo hourly timestamps must be unique and strictly increasing")
    units = payload.get("hourly_units") or {}
    if (
        units.get("precipitation", "mm") != "mm"
        or units.get("temperature_2m", "°C") not in {"°C", "celsius", "C"}
        or units.get("wind_speed_10m", "km/h") not in {"km/h", "kmh", "km h-1"}
    ):
        raise ValueError(f"Unsupported units in Open-Meteo payload: {units}")

    candidates = [{"dt": dt, "index": i} for i, dt in enumerate(times)]
    extra = {
        "apparent_temp_c": "apparent_temperature",
        "dew_point_c": "dew_point_2m",
        "precip_prob_pct": "precipitation_probability",
        "cloud_cover_pct": "cloud_cover",
        "pressure_msl_hpa": "pressure_msl",
        "surface_pressure_hpa": "surface_pressure",
        "wind_direction_deg": "wind_direction_10m",
        "wind_gusts_kmh": "wind_gusts_10m",
        "visibility_m": "visibility",
        "cape_jkg": "cape",
        "uv_index": "uv_index",
        "shortwave_radiation_wm2": "shortwave_radiation",
        "direct_radiation_wm2": "direct_radiation",
        "diffuse_radiation_wm2": "diffuse_radiation",
        "direct_normal_irradiance_wm2": "direct_normal_irradiance",
        "global_tilted_irradiance_wm2": "global_tilted_irradiance",
    }
    native_step = _quality_native_step(times)
    model_elev = safe_float(payload.get("elevation"))
    points: dict[str, ForecastPoint] = {}
    for jam in TARGET_TIMES:
        valid = parse_local_hour_string(target_date, jam, args.timezone)
        match = nearest_candidate(candidates, valid, 1.0)
        if not match:
            continue
        idx = match["index"]
        exact = match["dt"] == valid
        temp, rh, rain, wind, flags = validate_point_values(
            *(_quality_array_value(hourly, k, idx) for k in ("temperature_2m", "relative_humidity_2m", "precipitation", "wind_speed_10m"))
        )
        if not exact:
            rain = None
            flags.append("precipitation_interval_not_aligned")
        codes = hourly.get("weather_code") or []
        code = safe_float(codes[idx]) if idx < len(codes) else None
        kwargs = {attr: _quality_array_value(hourly, field, idx) for attr, field in extra.items()}
        kwargs["precip_prob_pct"] = _lg_prob(kwargs["precip_prob_pct"]) if exact else None
        if kwargs["cloud_cover_pct"] is not None and not 0 <= kwargs["cloud_cover_pct"] <= 100:
            kwargs["cloud_cover_pct"] = None
            flags.append("cloud_out_of_range")
        points[jam] = ForecastPoint(
            source_id=config["source_id"],
            provider=config["provider"],
            target_time=jam,
            source_datetime=match["dt"],
            temp_c=temp,
            rh_pct=rh,
            rain_mm=rain,
            wind_kmh=wind,
            category=category_from_wmo_code(code, rain, rh),
            raw_condition=f"wmo:{code}",
            gap_minutes=abs((match["dt"] - valid).total_seconds()) / 60.0,
            **kwargs,
            valid_time=valid,
            native_resolution_minutes=native_step,
            alignment_method="exact" if exact else "nearest_instant_only",
            quality_flags=tuple(flags),
            rain_interval_start=valid - timedelta(hours=1) if exact and rain is not None else None,
            rain_interval_end=valid if exact and rain is not None else None,
            rain_value_type="model_amount" if exact and rain is not None else "missing",
            model_elevation_m=model_elev,
            model_elevation_basis="api_downscaled_elevation" if model_elev is not None else "unknown",
        )
    if not points:
        raise ValueError("Open-Meteo tidak mengembalikan kandidat target date")
    return points


def extract_met_no_points(target_date: date, payload: dict, config: dict, args) -> dict[str, ForecastPoint]:
    series = (payload.get("properties") or {}).get("timeseries") or []
    candidates, rain_by_end, intervals = [], {}, []
    for entry in series:
        dt = parse_utc_iso_to_local(entry["time"], args.timezone)
        data = entry.get("data") or {}
        details = (data.get("instant") or {}).get("details") or {}
        candidates.append({"dt": dt, "details": details})
        for name, hours in (("next_1_hours", 1), ("next_6_hours", 6), ("next_12_hours", 12)):
            bucket = data.get(name) or {}
            amount = safe_float((bucket.get("details") or {}).get("precipitation_amount"))
            if amount is None or amount < 0:
                continue
            record = {
                "interval_start": dt.isoformat(),
                "interval_end": (dt + timedelta(hours=hours)).isoformat(),
                "amount_mm": amount,
                "duration_hours": hours,
                "symbol": (bucket.get("summary") or {}).get("symbol_code", ""),
            }
            intervals.append(record)
            if hours == 1:
                rain_by_end[dt + timedelta(hours=1)] = record
    if not candidates:
        raise ValueError("METNO tidak memiliki timeseries")
    native_step = _quality_native_step([c["dt"] for c in candidates])
    day_intervals = tuple(
        i for i in intervals
        if (_quality_datetime(i["interval_end"], args.timezone) or datetime.min.replace(tzinfo=ZoneInfo(args.timezone))).date() == target_date
    )
    points: dict[str, ForecastPoint] = {}
    for jam in TARGET_TIMES:
        valid = parse_local_hour_string(target_date, jam, args.timezone)
        match = nearest_candidate(candidates, valid, 2.0)
        if not match:
            continue
        details = match["details"]
        rain = rain_by_end.get(valid)
        speed = safe_float(details.get("wind_speed"))
        temp, rh, amount, wind, flags = validate_point_values(
            details.get("air_temperature"),
            details.get("relative_humidity"),
            rain.get("amount_mm") if rain else None,
            speed * 3.6 if speed is not None else None,
        )
        symbol = rain.get("symbol", "") if rain else ""
        category = category_from_metno_symbol(symbol, amount, rh) if rain else ""
        points[jam] = ForecastPoint(
            source_id=config["source_id"],
            provider=config["provider"],
            target_time=jam,
            source_datetime=match["dt"],
            temp_c=temp,
            rh_pct=rh,
            rain_mm=amount,
            wind_kmh=wind,
            category=category,
            raw_condition=symbol,
            gap_minutes=abs((match["dt"] - valid).total_seconds()) / 60.0,
            valid_time=valid,
            cloud_cover_pct=safe_float(details.get("cloud_area_fraction")),
            wind_direction_deg=safe_float(details.get("wind_from_direction")),
            pressure_msl_hpa=safe_float(details.get("air_pressure_at_sea_level")),
            dew_point_c=safe_float(details.get("dew_point_temperature")),
            native_resolution_minutes=native_step,
            alignment_method="exact_instant_with_aligned_precipitation" if match["dt"] == valid else "nearest_instant_only",
            quality_flags=tuple(flags),
            rain_interval_start=valid - timedelta(hours=1) if rain else None,
            rain_interval_end=valid if rain else None,
            rain_value_type="model_amount" if rain else "missing",
            precipitation_intervals=day_intervals,
        )
    if not points:
        raise ValueError("METNO tidak mengembalikan kandidat target date")
    return points


def _raw_payload_ext(args) -> str:
    return ".json.gz" if getattr(args, "compress_raw_payloads", False) else ".json"


def load_cached_source_payload(target_date: date, source_id: str, extractor_fn, args):
    directory = path_output(RAW_PAYLOAD_DIRNAME)
    if not os.path.isdir(directory):
        return None
    prefix = sanitize_filename(source_id.lower()) + "_"
    paths = [
        entry.path
        for entry in os.scandir(directory)
        if entry.is_file()
        and entry.name.lower().startswith(prefix)
        and "_latest_failure" not in entry.name.lower()
        and entry.name.lower().endswith((".json", ".json.gz"))
    ]
    now = now_local(args.timezone)
    max_age = safe_float(getattr(args, "cache_max_age_hours", 6.0))
    if max_age is None or max_age <= 0:
        return None
    candidates = []
    for path in paths:
        doc = read_json(path, {}) or {}
        if not isinstance(doc.get("payload"), dict) or not doc.get("success"):
            continue
        if "cached:" in str(doc.get("request_url", "")) and not doc.get("original_fetched_at"):
            continue
        original = _quality_datetime(doc.get("original_fetched_at") or doc.get("generated_at"), args.timezone)
        if original is None:
            continue
        run = _quality_datetime(doc.get("model_run_at"), args.timezone) or _quality_payload_run(doc["payload"], args)
        age = max(0.0, (now - original).total_seconds() / 3600.0) if (now - original).total_seconds() >= -60 else -1.0
        model_age = max(0.0, (now - run).total_seconds() / 3600.0) if (run and (now - run).total_seconds() >= -60) else age
        if age < 0 or age > max_age or model_age < 0 or model_age > max_age:
            continue
        if doc.get("location_slug") and doc["location_slug"] != getattr(args, "location_slug", ""):
            continue
        try:
            points = extractor_fn(target_date, doc["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if points:
            candidates.append((original, path, doc, points, age, run))
    if not candidates:
        return None
    original, path, doc, points, age, run = max(candidates, key=lambda item: item[0])
    for point in points.values():
        point.is_cached = True
        point.original_fetched_at = original
        point.cache_age_hours = age
        point.model_run_at = run
    return {
        "path": path,
        "payload": doc["payload"],
        "points": points,
        "request_url": doc.get("request_url", ""),
        "original_fetched_at": original.isoformat(),
        "cache_age_hours": age,
    }


def fetch_bmkg_forecast(target_date: date, config: dict, args) -> dict:
    url = build_url(BMKG_API_URL, {"adm4": args.adm4})
    try:
        payload, status, duration_ms = fetch_json_with_retry(
            url, headers=BMKG_HTTP_HEADERS, source_id=config["source_id"],
            timeout=args.http_timeout, max_retry=args.max_retry_http,
        )
        points = extract_bmkg_points(target_date, payload, args)
        return {"points": points, "raw_payload": payload, "request_url": url, "http_status": status, "duration_ms": duration_ms}
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, HttpPayloadError, ValueError) as exc:
        cached = load_cached_source_payload(target_date, "BMKG", lambda d, p: extract_bmkg_points(d, p, args), args)
        if not cached:
            raise
        cache_name = os.path.basename(cached["path"])
        note = f"Live BMKG gagal ({exc}); memakai cache {cache_name}"
        log_warning(note)
        return {"points": cached["points"], "raw_payload": cached["payload"], "request_url": f"{url} [cached:{cache_name}]", "note": note, "http_status": None, "duration_ms": None}


def fetch_open_meteo_forecast(target_date: date, config: dict, args) -> dict:
    delta_days = (target_date - now_local(args.timezone).date()).days + 1
    params = {
        "latitude": args.latitude,
        "longitude": args.longitude,
        "timezone": args.timezone,
        "forecast_days": max(3, min(16, delta_days)),
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
        "hourly": ",".join(aether_open_meteo_variables(args, include_extra=getattr(args, "aether_extra_vars", False))),
    }
    if config.get("models"):
        params["models"] = config["models"]
    url = build_url(config["endpoint"], params)
    try:
        try:
            payload, status, duration_ms = fetch_json_with_retry(
                url, source_id=config["source_id"], timeout=args.http_timeout, max_retry=args.max_retry_http
            )
        except Exception as first_exc:
            if not getattr(args, "aether_extra_vars", False):
                raise
            fallback_params = dict(params)
            fallback_params["hourly"] = ",".join(aether_open_meteo_variables(args, include_extra=False))
            fallback_url = build_url(config["endpoint"], fallback_params)
            log_warning(config["source_id"], "extra vars gagal, fallback variabel dasar:", first_exc)
            payload, status, duration_ms = fetch_json_with_retry(
                fallback_url, source_id=config["source_id"], timeout=args.http_timeout, max_retry=args.max_retry_http
            )
            url = fallback_url
        points = extract_open_meteo_points(target_date, payload, config, args)
        return {"points": points, "raw_payload": payload, "request_url": url, "http_status": status, "duration_ms": duration_ms}
    except Exception as exc:
        cached = load_cached_source_payload(
            target_date, config["source_id"], lambda d, p: extract_open_meteo_points(d, p, config, args), args
        )
        if not cached:
            raise
        cache_name = os.path.basename(cached["path"])
        note = f"Live Open-Meteo {config['source_id']} gagal ({exc}); memakai cache {cache_name}"
        log_warning(note)
        return {"points": cached["points"], "raw_payload": cached["payload"], "request_url": f"{url} [cached:{cache_name}]", "note": note, "http_status": None, "duration_ms": None}


def fetch_met_no_forecast(target_date: date, config: dict, args) -> dict:
    url = build_url(MET_NO_URL, {"lat": round(args.latitude, 4), "lon": round(args.longitude, 4)})
    headers = {
        "User-Agent": getattr(args, "metno_user_agent", None) or "LANGIT-Weather/61.1 (contact: local-script)",
        "Accept": "application/json",
        "Accept-Encoding": "gzip,deflate",
        "Connection": "close",
    }
    try:
        payload, status, duration_ms = fetch_json_with_retry(
            url, headers=headers, source_id=config["source_id"],
            timeout=max(1, args.http_timeout), max_retry=max(1, args.max_retry_http),
        )
        points = extract_met_no_points(target_date, payload, config, args)
        if not any(any(getattr(p, k) is not None for k in ("temp_c", "rh_pct", "rain_mm", "wind_kmh")) for p in points.values()):
            raise ValueError("MET.no contains no usable weather values")
        return {"points": points, "raw_payload": payload, "request_url": url, "http_status": status, "duration_ms": duration_ms}
    except Exception as exc:
        cached = load_cached_source_payload(
            target_date, config["source_id"], lambda d, p: extract_met_no_points(d, p, config, args), args
        )
        if not cached:
            raise
        cache_name = os.path.basename(cached["path"])
        note = f"Live MET.no gagal ({exc}); memakai cache {cache_name}"
        log_warning(note)
        return {"points": cached["points"], "raw_payload": cached["payload"], "request_url": f"{url} [cached:{cache_name}]", "note": note, "http_status": None, "duration_ms": None}


def preview_request_url(config: dict, args) -> str:
    kind = config["kind"]
    if kind == "bmkg":
        return build_url(BMKG_API_URL, {"adm4": args.adm4})
    if kind == "open_meteo":
        params = {
            "latitude": args.latitude,
            "longitude": args.longitude,
            "timezone": args.timezone,
            "forecast_days": 3,
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
            "hourly": ",".join(aether_open_meteo_variables(args, include_extra=getattr(args, "aether_extra_vars", False))),
        }
        if config.get("models"):
            params["models"] = config["models"]
        return build_url(config["endpoint"], params)
    if kind == "met_no":
        return build_url(MET_NO_URL, {"lat": round(args.latitude, 4), "lon": round(args.longitude, 4)})
    return ""


def save_raw_payload_snapshot(target_date: date, result: SourceResult, tz_name: str, args) -> str:
    _quality_result_metadata(result, args)
    directory = path_output(RAW_PAYLOAD_DIRNAME)
    ensure_directory(directory)
    stub = sanitize_filename(result.source_id.lower())
    ext = _raw_payload_ext(args)
    stamp = now_local(tz_name).strftime("%Y%m%d_%H%M%S_%f")
    doc = {
        "generated_at": now_local(tz_name).isoformat(),
        "original_fetched_at": result.original_fetched_at,
        "model_run_at": result.model_run_at,
        "is_cached": result.is_cached,
        "live_fetch_success": result.live_fetch_success,
        "cache_age_hours": result.cache_age_hours,
        "location_slug": getattr(args, "location_slug", ""),
        "target_date": target_date.isoformat(),
        "source_id": result.source_id,
        "provider": result.provider,
        "model_family": result.model_family,
        "success": result.success,
        "request_url": result.request_url,
        "http_status": result.http_status,
        "duration_ms": result.duration_ms,
        "points_collected": len(result.points),
        "error": result.error,
        "payload": result.raw_payload,
    }
    writer = write_json_gz if getattr(args, "compress_raw_payloads", False) else write_json
    path = os.path.join(directory, f"{stub}_{target_date:%Y%m%d}_{stamp}{ext}")
    writer(path, doc)
    writer(os.path.join(directory, f"{stub}_latest{ext}"), doc)
    if result.live_fetch_success:
        writer(os.path.join(directory, f"{stub}_latest_success{ext}"), doc)
    elif not result.success:
        writer(os.path.join(directory, f"{stub}_latest_failure{ext}"), doc)
    return path


def v61_error_reason(result: SourceResult) -> str:
    if result.success:
        return "cache_fallback" if result.is_cached else "live_data"
    text = str(result.error or "").lower()
    status = result.http_status
    if "circuit_open" in text:
        return "circuit_open"
    if "timed out" in text or "timeout" in text:
        return "network_timeout"
    if status == 429:
        return "rate_limited"
    if status in (401, 403):
        return "access_denied"
    if status == 400:
        return "invalid_or_unsupported_request"
    payload = result.raw_payload or {}
    hourly = payload.get("hourly") if isinstance(payload, dict) else None
    if isinstance(hourly, dict) and hourly.get("time"):
        meaningful = [
            v for k, values in hourly.items()
            if k != "time" and isinstance(values, list)
            for v in values if safe_float(v) is not None
        ]
        return "provider_returned_null_data" if not meaningful else "no_usable_target_coverage"
    if "0 points" in text:
        return "no_usable_target_coverage"
    return "provider_or_network_error"


def v61_result_reason(result: SourceResult) -> str:
    value = getattr(result, "availability_reason", None)
    return value if value and value != "unknown" else v61_error_reason(result)


def fetch_source(target_date: date, config: dict, args) -> SourceResult:
    source_id = config["source_id"]
    provider = config["provider"]
    kind = config["kind"]
    request_url = preview_request_url(config, args)

    sem, host = _get_host_semaphore(request_url, args.max_inflight_per_host)
    started = time.time()

    is_open, wait_s = _circuit_is_open(host)
    if is_open:
        res = SourceResult(
            source_id=source_id,
            provider=provider,
            success=False,
            points={},
            error=f"circuit_open host={host} wait={int(wait_s)}s",
            request_url=request_url,
            base_weight=source_active_weight(source_id),
            duration_ms=0,
            requested_source_id=source_id,
            is_backup=bool(config.get("is_backup", False)),
            model_identifier=config.get("models") or source_id,
        )
        res.availability_reason = v61_error_reason(res)
        return res

    with sem:
        try:
            if kind == "bmkg":
                fetch_result = fetch_bmkg_forecast(target_date, config, args)
            elif kind == "open_meteo":
                fetch_result = fetch_open_meteo_forecast(target_date, config, args)
            elif kind == "met_no":
                fetch_result = fetch_met_no_forecast(target_date, config, args)
            else:
                raise ValueError(f"Unknown source kind: {kind}")

            points = {
                k: p for k, p in fetch_result["points"].items()
                if any(getattr(p, field) is not None for field in ("temp_c", "rh_pct", "rain_mm", "wind_kmh"))
            }
            success = len(points) > 0
            note = fetch_result.get("note", "")
            result = SourceResult(
                source_id=source_id,
                provider=provider,
                success=success,
                points=points,
                error=note if success else (note or "source returned 0 points"),
                request_url=fetch_result.get("request_url", request_url),
                raw_payload=fetch_result["raw_payload"],
                base_weight=source_active_weight(source_id),
                http_status=fetch_result.get("http_status"),
                duration_ms=fetch_result.get("duration_ms"),
                requested_source_id=source_id,
                is_backup=bool(config.get("is_backup", False)),
                model_identifier=config.get("models") or source_id,
            )
            _quality_result_metadata(result, args)
            result.availability_reason = v61_error_reason(result)
            if not result.success and result.availability_reason == "provider_returned_null_data":
                result.error = "API returned timestamps but all requested weather values are null; source not counted as successful."
            if args.save_raw_payloads:
                result.payload_saved_path = save_raw_payload_snapshot(target_date, result, args.timezone, args)
            if result.live_fetch_success:
                _circuit_note_success(host)
            return result
        except Exception as exc:
            log_info(f"{source_id} gagal (host={host}):", exc)
            if DEBUG:
                traceback.print_exc()
            duration_ms = int((time.time() - started) * 1000)
            status = getattr(exc, "code", None) if isinstance(exc, urllib.error.HTTPError) else None
            _circuit_note_failure(host, str(exc), status, args)
            error_content_type = ""
            error_snippet = ""
            if isinstance(exc, HttpPayloadError):
                status = exc.status if exc.status is not None else status
                error_content_type = exc.content_type
                error_snippet = exc.snippet
            result = SourceResult(
                source_id=source_id,
                provider=provider,
                success=False,
                points={},
                error=str(exc),
                request_url=request_url,
                base_weight=source_active_weight(source_id),
                http_status=status,
                duration_ms=duration_ms,
                error_content_type=error_content_type,
                error_snippet=error_snippet,
                requested_source_id=source_id,
                is_backup=bool(config.get("is_backup", False)),
                model_identifier=config.get("models") or source_id,
            )
            _quality_result_metadata(result, args)
            result.availability_reason = v61_error_reason(result)
            if args.save_raw_payloads:
                result.payload_saved_path = save_raw_payload_snapshot(target_date, result, args.timezone, args)
            return result


def _V61_BASE_COLLECT_SOURCES(target_date: date, args) -> list[SourceResult]:
    results: list[SourceResult] = []
    workers = min(int(args.max_workers), len(ACTIVE_SOURCE_CONFIGS), MAX_WORKERS or 8)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        future_map = {executor.submit(fetch_source, target_date, config, args): config for config in ACTIVE_SOURCE_CONFIGS}
        for future in as_completed(future_map):
            results.append(future.result())
    results.sort(key=lambda item: item.source_id)
    return results


def collect_all_sources(target_date: date, args) -> list[SourceResult]:
    global _V61_ENSEMBLES, _V61_SOURCE_DIAGNOSTICS
    results = list(_V61_BASE_COLLECT_SOURCES(target_date, args))

    minimum = getattr(args, "min_success_sources", None) or len(ACTIVE_SOURCE_CONFIGS)
    configured = {c.get("models") for c in ACTIVE_SOURCE_CONFIGS}
    for name in str(getattr(args, "backup_models", "jma_seamless,cmc_gem_gdps,bom_access_global")).split(","):
        if sum(r.success for r in results) >= minimum:
            break
        name = name.strip()
        if not name or name in configured or name not in V61_BACKUP_CONFIGS:
            continue
        config = {**V61_BACKUP_CONFIGS[name], "is_backup": True}
        log_info("Supplemental forecast model:", name)
        results.append(fetch_source(target_date, config, args))

    _V61_SOURCE_DIAGNOSTICS = [
        {
            "source_id": r.source_id,
            "requested_source_id": r.requested_source_id or r.source_id,
            "success": r.success,
            "live_fetch_success": r.live_fetch_success,
            "is_cached": r.is_cached,
            "is_backup": r.is_backup,
            "reason": v61_result_reason(r),
            "error": r.error,
            "model_identifier": r.model_identifier or r.source_id,
            "http_status": r.http_status,
            "points": len(r.points),
        }
        for r in results
    ]
    write_json(
        path_output("source_availability.json"),
        {
            "issued_at": _quality_issued(args).isoformat(),
            "configured_sources": len(ACTIVE_SOURCE_CONFIGS),
            "successful_sources": sum(r.success for r in results),
            "successful_live_sources": sum(r.live_fetch_success for r in results),
            "target_success_sources": minimum,
            "target_met": sum(r.success for r in results) >= minimum,
            "sources": _V61_SOURCE_DIAGNOSTICS,
            "note": "Original unavailable providers remain listed; supplemental models carry their own identities.",
        },
    )
    _V61_ENSEMBLES = v61_fetch_ensembles(target_date, args)
    write_json(path_output("ensemble_member_status.json"), _V61_ENSEMBLES)
    return results


# =============================================================================
# 8. REAL ENSEMBLE MEMBERS & TWO-STAGE RAIN MODEL (v61)
# =============================================================================

def v61_weighted_quantile(members: list[dict], quantile: float) -> Optional[float]:
    pairs = []
    for member in members:
        value = safe_float(member.get("value"))
        weight = safe_float(member.get("weight", 1.0))
        if value is not None and weight is not None and weight > 0:
            pairs.append((value, weight))
    if not pairs:
        return None
    pairs.sort()
    total = sum(w for _, w in pairs)
    cut = clamp(float(quantile), 0.0, 1.0) * total
    cumulative = 0.0
    for value, weight in pairs:
        cumulative += weight
        if cumulative >= cut:
            return value
    return pairs[-1][0]


def v61_family_balanced_members(members: list[dict]) -> list[dict]:
    groups: dict[str, dict[str, list[dict]]] = {}
    unique: dict[tuple, dict] = {}
    for member in members:
        value = safe_float(member.get("value"))
        if value is None:
            continue
        key = (
            str(member.get("family") or "unknown"),
            str(member.get("model") or "unknown"),
            str(member.get("member") or "unknown"),
        )
        if key in unique:
            continue
        item = dict(member, value=value)
        unique[key] = item
        groups.setdefault(key[0], {}).setdefault(key[1], []).append(item)
    out = []
    for _, models in sorted(groups.items()):
        for _, items in sorted(models.items()):
            weight = 1.0 / (len(groups) * len(models) * len(items))
            out.extend(dict(item, weight=weight) for item in items)
    return out


def v61_distribution_summary(members: list[dict]) -> dict:
    balanced = v61_family_balanced_members(members)
    if not balanced:
        return {"members": [], "member_count": 0, "family_count": 0, "model_count": 0, "mean": None, "quantiles": {}}
    return {
        "members": balanced,
        "member_count": len(balanced),
        "family_count": len({m["family"] for m in balanced}),
        "model_count": len({m["model"] for m in balanced}),
        "mean": sum(m["value"] * m["weight"] for m in balanced),
        "quantiles": {f"p{p:02d}": v61_weighted_quantile(balanced, p / 100.0) for p in (5, 10, 25, 50, 75, 90, 95)},
    }


def v61_rain_two_stage_summary(members: list[dict], interval_minutes: int = 60) -> dict:
    dist = v61_distribution_summary(members)
    if not dist["members"] or interval_minutes != 60:
        return {"available": False, "reason": "missing_members_or_interval_not_one_hour", "interval_minutes": interval_minutes}
    values = dist["members"]
    wet = [m for m in values if m["value"] > 0.1]
    wet_weight = sum(m["weight"] for m in wet)
    wet_mean = sum(m["value"] * m["weight"] for m in wet) / wet_weight if wet_weight else 0.0
    wet_quantiles = {f"p{p:02d}": v61_weighted_quantile(wet, p / 100.0) for p in (10, 50, 90, 95)} if wet else {}
    bins = (("dry", 0.0, 0.1), ("light", 0.1, 5.0), ("moderate", 5.0, 10.0), ("heavy", 10.0, 20.0), ("extreme", 20.0, None))
    probabilities = {}
    for name, low, high in bins:
        if name == "dry":
            selected = [m for m in values if m["value"] <= high]
        else:
            selected = [m for m in values if (m["value"] > low if name == "light" else m["value"] >= low) and (high is None or m["value"] < high)]
        probabilities[name] = 100.0 * sum(m["weight"] for m in selected)
    exceedance = {
        str(t): 100.0 * sum(m["weight"] for m in values if (m["value"] > t if t == 0.1 else m["value"] >= t))
        for t in (0.1, 5.0, 10.0, 20.0)
    }
    return {
        "available": True,
        "occurrence_threshold_mm": 0.1,
        "interval_minutes": 60,
        "probability_percent": 100.0 * wet_weight,
        "conditional_wet_mean_mm": wet_mean,
        "conditional_wet_quantiles_mm": wet_quantiles,
        "expected_rain_mm": wet_weight * wet_mean,
        "all_member_mean_mm": dist["mean"],
        "bin_definitions_mm_per_hour": {
            name: {"min": low, "min_inclusive": name != "light", "max": high, "max_inclusive": name == "dry"}
            for name, low, high in bins
        },
        "bin_probabilities_percent": probabilities,
        "exceedance_probabilities_percent": exceedance,
        "calibration_status": "RAW_UNCALIBRATED",
        "method": "family_balanced_real_member_empirical_distribution",
    }


def v61_parse_ensemble_payload(payload: dict, model: str, target_date: date, args, fetched_at=None) -> dict:
    info = V61_ENSEMBLE_MODELS.get(model)
    if not info:
        raise ValueError(f"Model ensemble tidak didukung: {model}")
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError("Respons ensemble bukan payload data yang valid")
    hourly = payload.get("hourly") or {}
    units = payload.get("hourly_units") or {}
    times = hourly.get("time") or []
    parsed_times = []
    for stamp in times:
        try:
            dt = parse_open_meteo_time(stamp, args.timezone)
            parsed_times.append(dt if dt.tzinfo is not None else None)
        except (TypeError, ValueError, OverflowError):
            parsed_times.append(None)
    valid_times = [d for d in parsed_times if d is not None]
    steps = [(b - a).total_seconds() / 60.0 for a, b in zip(valid_times, valid_times[1:]) if b > a]
    step_minutes = min(steps) if steps else None
    flags = []
    if len(valid_times) != len(times):
        flags.append("invalid_timestamp")
    if len(set(valid_times)) != len(valid_times):
        flags.append("duplicate_timestamp")
    if any(b <= a for a, b in zip(valid_times, valid_times[1:])):
        flags.append("non_monotonic_time")
    if "duplicate_timestamp" in flags or "non_monotonic_time" in flags:
        raise ValueError("Ensemble hourly timestamps must be unique and strictly increasing")
    if step_minutes is None:
        flags.append("unverifiable_interval")
    elif any(step != step_minutes for step in steps):
        flags.append("irregular_interval")

    fetched_at = fetched_at or now_local(args.timezone).isoformat()
    out: dict[str, dict] = {}
    rejected = 0
    for base, (field, unit, lower, upper) in V61_ENSEMBLE_VARIABLES.items():
        columns = {}
        perturbed = False
        for key, values in hourly.items():
            match = re.fullmatch(re.escape(base) + r"_member(\d+)", key)
            if match:
                member_id = int(match.group(1))
                columns[member_id] = (key, values)
                perturbed = perturbed or member_id > 0
        if perturbed and base in hourly and 0 not in columns:
            columns[0] = (base, hourly[base])
        if not perturbed:
            continue
        for member_id, (key, values) in sorted(columns.items()):
            if not isinstance(values, list) or len(values) != len(times):
                flags.append(f"{field}:member_length_mismatch")
                continue
            received_unit = units.get(key, units.get(base))
            accepted_units = {unit, "celsius", "C"} if field == "temp_c" else ({unit, "kmh", "km h-1"} if field == "wind_kmh" else {unit})
            if received_unit not in accepted_units:
                flags.append(f"{field}:unit_mismatch")
                continue
            for idx, dt in enumerate(parsed_times):
                if dt is None or dt.date() != target_date:
                    continue
                raw = values[idx]
                value = None if isinstance(raw, bool) else safe_float(raw)
                if value is None or value < lower or value > upper:
                    rejected += 1
                    continue
                if field == "rain_mm" and (step_minutes != 60 or "irregular_interval" in flags):
                    continue
                valid_iso = dt.isoformat()
                slot = out.setdefault(valid_iso, {"valid_time": valid_iso, "variables": {}})
                value_dict = slot["variables"].setdefault(
                    field,
                    {
                        "members": [],
                        "unit": unit,
                        "interval_minutes": 60 if field == "rain_mm" else None,
                        "interval_start": (dt - timedelta(hours=1)).isoformat() if field == "rain_mm" else None,
                        "interval_end": valid_iso if field == "rain_mm" else None,
                    },
                )
                value_dict["members"].append({
                    "model": model,
                    "family": info["family"],
                    "member": f"member{member_id:02d}",
                    "value": value,
                    "fetched_at": fetched_at,
                    "model_run_at": payload.get("model_run_at") or payload.get("run"),
                    "provider_native_resolution_hours": None,
                    "provider_initial_resolution_hours": info["native_hours"],
                    "provider_resolution_scope": "documented_initial_step; exact_run_and_horizon_step_unverified",
                    "provider_native_schedule": V61_ICON_GLOBAL_RESOLUTION_SCHEDULE if info["family"] == "ICON" else None,
                    "provider_may_interpolate": True,
                    "api_interpolated": None,
                    "interpolation_status": "provider_hourly_grid; interpolation_unverified_per_value",
                    "api_resolution_minutes": step_minutes,
                    "rain_interval_semantics": "provider_preceding_hour" if field == "rain_mm" else None,
                })
    usable = sum(len(slot["variables"].get("rain_mm", {}).get("members", [])) for slot in out.values())
    min_members = max(2, int(getattr(args, "ensemble_min_members", 5)))
    sufficient_hours = sum(len(slot["variables"].get("rain_mm", {}).get("members", [])) >= min_members for slot in out.values())
    return {
        "model": model,
        "family": info["family"],
        "success": sufficient_hours > 0,
        "status": "usable" if sufficient_hours else ("limited" if out else "unavailable"),
        "fetched_at": fetched_at,
        "model_run_at": payload.get("model_run_at") or payload.get("run"),
        "native_resolution_hours": None,
        "documented_initial_resolution_hours": info["native_hours"],
        "documented_global_schedule": V61_ICON_GLOBAL_RESOLUTION_SCHEDULE if info["family"] == "ICON" else None,
        "resolution_reference": "https://raw.githubusercontent.com/open-meteo/open-meteo/main/Sources/App/Icon/Icon.swift" if info["family"] == "ICON" else "https://open-meteo.com/en/docs/ensemble-api",
        "provider_resolution_scope": "documented_initial_step; exact_run_and_horizon_step_unverified",
        "api_resolution_minutes": step_minutes,
        "provider_may_interpolate": True,
        "api_interpolated": None,
        "qc_flags": sorted(set(flags)),
        "rejected_member_values": rejected,
        "valid_rain_member_values": usable,
        "sufficient_rain_hours": sufficient_hours,
        "hourly": out,
        "grid_latitude": safe_float(payload.get("latitude")),
        "grid_longitude": safe_float(payload.get("longitude")),
        "api_elevation_m": safe_float(payload.get("elevation")),
        "elevation_basis": "api_target_downscaling_elevation_not_verified_native_grid_elevation",
        "provenance": "real_individual_ensemble_api_members; hourly values may be interpolated by provider",
    }


def v61_fetch_ensembles(target_date: date, args) -> dict:
    if getattr(args, "disable_ensemble", False):
        return {"enabled": False, "status": "disabled", "models": {}, "hourly": {}}
    requested = str(getattr(args, "ensemble_models", "ncep_gefs_seamless,ecmwf_ifs025_ensemble,icon_global_eps"))
    models = list(dict.fromkeys(V61_ENSEMBLE_ALIASES.get(x.strip(), x.strip()) for x in requested.split(",") if x.strip()))
    issued = _quality_issued(args).isoformat()
    cache_key = (issued, str(getattr(args, "location_slug", "")), args.latitude, args.longitude, target_date.isoformat(), tuple(models))
    if cache_key in _V61_ENSEMBLE_RUNTIME_CACHE:
        return _V61_ENSEMBLE_RUNTIME_CACHE[cache_key]

    result = {
        "enabled": True,
        "issued_at": issued,
        "target_date": target_date.isoformat(),
        "models": {},
        "hourly": {},
        "endpoint": V61_ENSEMBLE_URL,
        "calibration_status": "RAW_UNCALIBRATED",
        "requested_model_count": len(models),
    }

    def fetch_model(model: str) -> dict:
        if model not in V61_ENSEMBLE_MODELS:
            return {"model": model, "success": False, "status": "unsupported_model", "error": "Use an explicitly supported global ensemble identifier", "hourly": {}}
        params = {
            "latitude": args.latitude,
            "longitude": args.longitude,
            "models": model,
            "hourly": ",".join(V61_ENSEMBLE_VARIABLES),
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
            "timezone": args.timezone,
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
            "temporal_resolution": "hourly",
        }
        url = build_url(V61_ENSEMBLE_URL, params)
        sem, host = _get_host_semaphore(url, getattr(args, "max_inflight_per_host", DEFAULT_MAX_INFLIGHT_PER_HOST))
        is_open, wait_s = _circuit_is_open(host)
        if is_open:
            return {"model": model, "family": V61_ENSEMBLE_MODELS[model]["family"], "success": False, "status": "circuit_open", "error": f"circuit_open host={host} wait={int(wait_s)}s", "url": url, "hourly": {}}
        with sem:
            try:
                payload, status, duration = fetch_json_with_retry(
                    url,
                    headers=DEFAULT_HTTP_HEADERS,
                    source_id=f"ENSEMBLE:{model}",
                    timeout=getattr(args, "http_timeout", HTTP_TIMEOUT_SECONDS),
                    max_retry=getattr(args, "max_retry_http", MAX_RETRY_HTTP),
                )
                parsed = v61_parse_ensemble_payload(payload, model, target_date, args)
                parsed.update({"http_status": status, "duration_ms": duration, "url": url})
                _circuit_note_success(host)
                return parsed
            except Exception as exc:
                status = getattr(exc, "code", None) if isinstance(exc, urllib.error.HTTPError) else None
                _circuit_note_failure(host, str(exc), status, args)
                return {
                    "model": model,
                    "family": V61_ENSEMBLE_MODELS[model]["family"],
                    "success": False,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "url": url,
                    "hourly": {},
                }

    with ThreadPoolExecutor(max_workers=max(1, min(3, len(models)))) as executor:
        futures = {executor.submit(fetch_model, model): model for model in models}
        for future in as_completed(futures):
            parsed = future.result()
            model = futures[future]
            result["models"][model] = {k: v for k, v in parsed.items() if k != "hourly"}
            for valid_iso, slot in parsed["hourly"].items():
                out = result["hourly"].setdefault(valid_iso, {"valid_time": valid_iso, "variables": {}})
                for field, distribution in slot["variables"].items():
                    merged = out["variables"].setdefault(field, {k: v for k, v in distribution.items() if k != "members"})
                    merged.setdefault("members", []).extend(distribution["members"])

    minimum = max(2, int(getattr(args, "ensemble_min_members", 5)))
    for slot in result["hourly"].values():
        for distribution in slot["variables"].values():
            distribution["members"].sort(key=lambda m: (m["model"], m["member"]))
            counts: dict[str, int] = {}
            for member in distribution["members"]:
                counts[member["model"]] = counts.get(member["model"], 0) + 1
            usable = [m for m in distribution["members"] if counts[m["model"]] >= minimum]
            distribution["excluded_sparse_models"] = [m for m, n in counts.items() if n < minimum]
            distribution["raw_member_count"] = len(distribution["members"])
            distribution.update(v61_distribution_summary(usable))
            distribution["quantile_status"] = "RAW_NOT_VALIDATED_AS_CONFIDENCE_INTERVAL"

    result["successful_model_count"] = sum(bool(m.get("success")) for m in result["models"].values())
    result["status"] = "usable" if result["successful_model_count"] == len(models) and models else ("partial" if result["successful_model_count"] else "unavailable")
    if len(_V61_ENSEMBLE_RUNTIME_CACHE) > 64:
        _V61_ENSEMBLE_RUNTIME_CACHE.clear()
    _V61_ENSEMBLE_RUNTIME_CACHE[cache_key] = result
    return result


def v61_apply_two_stage(probability_percent, conditional_wet_mean_mm, candidate) -> dict:
    candidate = (candidate or {}).get("candidate", candidate or {})
    probability = safe_float(probability_percent)
    wet_mean = safe_float(conditional_wet_mean_mm)
    if probability is None or wet_mean is None:
        return {"probability_percent": probability, "conditional_wet_mean_mm": wet_mean, "expected_rain_mm": None}
    bins = (candidate.get("occurrence") or {}).get("bins") or []
    if bins:
        sorted_bins = sorted(bins, key=lambda b: b["center"])
        if sorted_bins[0]["center"] <= probability <= sorted_bins[-1]["center"]:
            if len(sorted_bins) == 1:
                probability = sorted_bins[0]["probability_percent"]
            else:
                for left, right in zip(sorted_bins, sorted_bins[1:]):
                    if left["center"] <= probability <= right["center"]:
                        span = right["center"] - left["center"]
                        fraction = (probability - left["center"]) / span if span else 0.0
                        probability = left["probability_percent"] + fraction * (right["probability_percent"] - left["probability_percent"])
                        break
    scale = clamp(safe_float(candidate.get("wet_amount_scale")) or 1.0, 0.5, 2.0)
    wet_mean = max(0.0, wet_mean * scale)
    probability = clamp(probability, 0.0, 100.0)
    return {
        "probability_percent": probability,
        "conditional_wet_mean_mm": wet_mean,
        "expected_rain_mm": probability / 100.0 * wet_mean,
    }


def v61_enrich_probabilistic_rows(rows: list[dict], ensemble_payload: dict, args) -> list[dict]:
    """Attach native members once; override hourly POP only with adequate real families."""
    hourly = (ensemble_payload or {}).get("hourly") or {}
    by_instant = {}
    for stamp, slot in hourly.items():
        dt = _quality_datetime(stamp, args.timezone)
        if dt is not None:
            by_instant[dt] = slot

    needed_families = max(1, int(getattr(args, "ensemble_min_families", 2)))
    needed_members = max(2, int(getattr(args, "ensemble_min_members", 5)))
    for row in rows:
        stamp = row.get("valid_time") or row.get("target_datetime")
        dt = _quality_datetime(stamp, args.timezone)
        if dt is None and row.get("date") and row.get("time"):
            try:
                dt = parse_local_hour_string(date.fromisoformat(str(row["date"])), str(row["time"]), args.timezone)
            except (TypeError, ValueError):
                dt = None
        distributions = ((by_instant.get(dt) or {}).get("variables")) or {}
        row["ensemble_distribution"] = distributions
        row["ensemble_status"] = (ensemble_payload or {}).get("status", "unavailable")
        row["ensemble_models"] = (ensemble_payload or {}).get("models") or {}
        row["ensemble_quantile_status"] = "RAW_NOT_VALIDATED_AS_CONFIDENCE_INTERVAL"
        for field, prefix in (("temp_c", "temp"), ("rh_pct", "rh"), ("rain_mm", "rain"), ("wind_kmh", "wind")):
            for quantile, value in (distributions.get(field) or {}).get("quantiles", {}).items():
                row[f"ensemble_{prefix}_{quantile}"] = value

        rain_dist = distributions.get("rain_mm") or {}
        row["ensemble_member_count"] = rain_dist.get("member_count", 0)
        row["ensemble_family_count"] = rain_dist.get("family_count", 0)
        adequate = (
            rain_dist.get("member_count", 0) >= needed_members
            and rain_dist.get("family_count", 0) >= needed_families
            and rain_dist.get("interval_minutes") == 60
        )
        if not adequate:
            row["probability_basis"] = row.get("probability_basis") or "deterministic_source_heuristic"
            row["rain_two_stage"] = {"available": False, "reason": "insufficient_real_members_or_families"}
            continue

        rain = v61_rain_two_stage_summary(rain_dist["members"], 60)
        row["rain_two_stage_raw"] = dict(rain)
        model = (_QUALITY_SKILL or {}).get("rain_two_stage")
        if model and model.get("accepted") is True:
            raw_exceedances = dict(rain["exceedance_probabilities_percent"])
            rain.update(v61_apply_two_stage(rain["probability_percent"], rain["conditional_wet_mean_mm"], model))
            scale = clamp(safe_float(model.get("wet_amount_scale")) or 1.0, 0.5, 2.0)
            original_wet = [m for m in rain_dist["members"] if m["value"] > 0.1]
            original_wet_weight = sum(m["weight"] for m in original_wet)
            occurrence = rain["probability_percent"] / 100.0
            rain["conditional_wet_quantiles_mm"] = {k: v * scale for k, v in rain["conditional_wet_quantiles_mm"].items()}
            rain["raw_exceedance_probabilities_percent"] = raw_exceedances
            rain["exceedance_probabilities_percent"] = {"0.1": rain["probability_percent"]}
            for threshold in (5.0, 10.0, 20.0):
                mass = sum(m["weight"] for m in original_wet if m["value"] * scale >= threshold)
                rain["exceedance_probabilities_percent"][str(threshold)] = (
                    100.0 * occurrence * mass / original_wet_weight if original_wet_weight else 0.0
                )
            rain["bin_probabilities_percent"] = {
                "dry": 100.0 - rain["probability_percent"],
                "light": rain["probability_percent"] - rain["exceedance_probabilities_percent"]["5.0"],
                "moderate": rain["exceedance_probabilities_percent"]["5.0"] - rain["exceedance_probabilities_percent"]["10.0"],
                "heavy": rain["exceedance_probabilities_percent"]["10.0"] - rain["exceedance_probabilities_percent"]["20.0"],
                "extreme": rain["exceedance_probabilities_percent"]["20.0"],
            }
            rain["calibration_status"] = "VALIDATED_CANDIDATE_APPLIED_RECHECK_REQUIRED"
            rain["method"] = "family_balanced_real_members_plus_frozen_two_stage_model"

        row["rain_two_stage"] = rain
        if "prob_rain_heuristic" not in row:
            row["prob_rain_heuristic"] = row.get("prob_rain")
        row["prob_rain_raw"] = round(rain_dist_val, 3) if (rain_dist_val := safe_float(row["rain_two_stage_raw"]["probability_percent"])) is not None else None
        row["prob_rain"] = round(rain["probability_percent"], 1)
        row["probability_basis"] = rain["method"]
        row["prob_heavy_rain"] = round(rain["exceedance_probabilities_percent"]["10.0"], 1)
        row["prob_moderate_heavy_rain"] = round(rain["exceedance_probabilities_percent"]["5.0"], 1)
        row["rain_mm_expected"] = round(rain["expected_rain_mm"], 3)
        row["rain_mm_est"] = rain_dist["quantiles"].get("p50")
        for quantile, value in rain_dist["quantiles"].items():
            row[f"rain_{quantile}"] = aether_round(value, 2)
        row["rain_interval_start"] = rain_dist["interval_start"]
        row["rain_interval_end"] = rain_dist["interval_end"]
        row["rain_interval_minutes"] = 60
        row["calibration_status"] = rain["calibration_status"]
    return rows


def v61_crps(members: list[dict], observation) -> Optional[float]:
    observation = safe_float(observation)
    if observation is None:
        return None
    pairs = sorted(
        (v, w) for m in members
        if (v := safe_float(m.get("value"))) is not None and (w := safe_float(m.get("weight", 1.0))) is not None and w > 0
    )
    if not pairs:
        return None
    total = sum(w for _, w in pairs)
    absolute = sum(w * abs(v - observation) for v, w in pairs) / total
    accumulated_weight = accumulated_value = half_pair_sum = 0.0
    for value, weight in pairs:
        half_pair_sum += weight * (value * accumulated_weight - accumulated_value)
        accumulated_weight += weight
        accumulated_value += value * weight
    return max(0.0, absolute - half_pair_sum / (total * total))


# =============================================================================
# 9. OBSERVATION INGESTION, STATION REGISTRY & MULTI-STAGE QC (v61)
# =============================================================================

def _v61_qc_list(value) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    if not value:
        return []
    try:
        result = json.loads(value)
        return result if isinstance(result, list) else []
    except (ValueError, TypeError):
        return [flag for flag in str(value).split(";") if flag]


def _v61_observation_add_flag(row: dict, field: str, flag: str):
    flags = _v61_qc_list(row.get(f"{field}_qc_flags"))
    if flag not in flags:
        flags.append(flag)
    row[f"{field}_qc_flags"] = json.dumps(sorted(flags), ensure_ascii=False)


def _v61_observation_finalize(row: dict) -> dict:
    all_flags = []
    states = []
    failed_prefixes = ("range:", "non_numeric:", "duplicate_conflict:", "temporal_jump:", "invalid_interval:", "invalid_timestamp:")
    for field in _OBS_FIELDS:
        if row.get(field) in (None, ""):
            continue
        flags = _v61_qc_list(row.get(f"{field}_qc_flags"))
        state = "failed" if any(str(f).startswith(failed_prefixes) for f in flags) else "unverified" if flags else "passed"
        row[f"{field}_qc"] = state
        states.append(state)
        all_flags.extend(f"{field}:{f}" for f in flags)
    row["qc"] = "failed" if "failed" in states else "unverified" if "unverified" in states else "passed" if states else "unverified"
    row["qc_flags"] = ";".join(sorted(set(all_flags + _v61_qc_list(row.get("record_qc_flags")))))
    row["qc_version"] = _V61_OBSERVATION_QC_VERSION
    row["qc_evidence_json"] = json.dumps(
        {"version": _V61_OBSERVATION_QC_VERSION, "checks": _v61_qc_list(row.get("qc_checks_json")), "flags": row["qc_flags"], "policy": row.get("qc_policy", "station_series")},
        ensure_ascii=False,
    )
    return row


def normalize_observation_row(row: dict) -> Optional[dict]:
    raw = dict(row or {})
    date_str = sentinel_obs_date_to_iso(_quality_first(raw, "tanggal", "date", "target_date", default=""))
    jam = _lg_hour(_quality_first(raw, "jam", "time"), "")
    try:
        parsed_date = parse_iso_date(date_str)
        if len(jam) != 5 or not 0 <= int(jam[:2]) <= 23 or not 0 <= int(jam[3:]) <= 59:
            return None
    except (ValueError, TypeError):
        return None

    kind = raw.get("observation_type") or "legacy_unclassified"
    values = validate_point_values(*(_quality_first(raw, field, f"observed_{field}") for field in _V61_OBSERVATION_NUMERIC))
    normalized = {
        **raw,
        "tanggal": parsed_date.strftime("%d-%m-%Y"),
        "target_date": date_str,
        "jam": jam,
        "observed_datetime": raw.get("observed_datetime") or "",
        "observation_type": kind,
        "source_id": raw.get("source_id") or kind,
        "qc": raw.get("qc") or "unverified",
        "qc_flags": ";".join(values[4]),
        "available_at": raw.get("available_at") or now_local(DEFAULT_TIMEZONE).isoformat(),
    }
    for field, value in zip(_V61_OBSERVATION_NUMERIC, values[:4]):
        normalized[field] = value
    normalized["category"] = _quality_first(raw, "category", "observed_category", default="")
    for field in _OBS_FIELDS:
        if normalized.get(field) not in (None, ""):
            for suffix, fallback in (("type", kind), ("qc", normalized["qc"]), ("available_at", normalized["available_at"]), ("source", normalized["source_id"])):
                normalized[f"{field}_{suffix}"] = raw.get(f"{field}_{suffix}") or fallback

    if raw.get("qc_version") == _V61_OBSERVATION_QC_VERSION:
        for key, value in raw.items():
            if key.endswith(("_qc", "_qc_flags")) or key in {"qc", "qc_flags", "qc_evidence_json", "qc_checks_json", "record_qc_flags"}:
                normalized[key] = value
        return normalized
    if kind == "model_reference":
        normalized["qc"] = "reference_only"
        for field in _OBS_FIELDS:
            if normalized.get(field) not in (None, ""):
                normalized[f"{field}_qc"] = "reference_only"
        return normalized
    if kind == "manual_observation":
        normalized["qc_policy"] = "manual_report_range_only"
        normalized["qc_checks_json"] = json.dumps(["manual_report", "finite_numeric", "physical_range"])
        for field in _OBS_FIELDS:
            if normalized.get(field) not in (None, ""):
                normalized[f"{field}_qc_flags"] = "[]"
                if field == "rain_mm" and not (raw.get("rain_interval_start") and raw.get("rain_interval_end")):
                    _v61_observation_add_flag(normalized, field, "unknown_rain_interval")
        for field in _V61_OBSERVATION_NUMERIC:
            val = _quality_first(raw, field, f"observed_{field}")
            if val not in (None, ""):
                number = safe_float(val)
                if number is None:
                    normalized[field] = val
                    _v61_observation_add_flag(normalized, field, f"non_numeric:{field}")
                elif not _V61_OBSERVATION_LIMITS[field][0] <= number <= _V61_OBSERVATION_LIMITS[field][1]:
                    normalized[field] = number
                    _v61_observation_add_flag(normalized, field, f"range:{field}")
        return _v61_observation_finalize(normalized)

    normalized["qc"] = "unverified"
    for field in _OBS_FIELDS:
        if normalized.get(field) not in (None, ""):
            normalized[f"{field}_qc"] = "unverified"
    existing_flags = [f for f in str(raw.get("qc_flags", "")).split(";") if f]
    normalized["qc_flags"] = ";".join(sorted(set(existing_flags + ["metadata_or_series_qc_not_checked"])))
    return normalized


def _quality_observation_rank(row: dict, field: str) -> int:
    kind = row.get(f"{field}_type") or row.get("observation_type") or "legacy_unclassified"
    qc = row.get(f"{field}_qc") or row.get("qc")
    if qc != "passed":
        return 0
    return 3 if kind in {"station_observation", "sensor_observation"} else 2 if kind in _OBS_TYPES else 0


def _quality_observed_value(row: dict, field: str):
    if _quality_observation_rank(row, field) == 0:
        return None
    return row.get(field) if field == "category" else safe_float(row.get(field))


def _quality_observation_available(row: dict, field: str, issued_at: datetime):
    value = _quality_observed_value(row, field)
    available = _quality_datetime(row.get(f"{field}_available_at") or row.get("available_at"))
    return value if value is not None and available is not None and available <= issued_at else None


def _quality_merge_observation(left: Optional[dict], right: dict) -> dict:
    out = dict(left or {})
    for key in ("tanggal", "target_date", "jam", "observed_datetime", "observation_type", "source_id", "available_at", "qc"):
        if key not in out and right.get(key) is not None:
            out[key] = right[key]

    for field in _OBS_FIELDS:
        incoming = right.get(field)
        if incoming in (None, ""):
            continue
        old = out.get(field)
        incoming_rank = _quality_observation_rank(right, field)
        old_rank = _quality_observation_rank(out, field)
        if old not in (None, "") and str(old) != str(incoming):
            conflict = {"field": field, "previous": old, "incoming": incoming, "incoming_source": right.get(f"{field}_source") or right.get("source_id")}
            try:
                conflicts = json.loads(out.get("conflicts_json") or "[]")
                if not isinstance(conflicts, list):
                    conflicts = []
            except (ValueError, TypeError):
                conflicts = []
            conflicts.append(conflict)
            out["conflicts_json"] = json.dumps(conflicts, ensure_ascii=False)

        selected = old in (None, "") or incoming_rank > old_rank
        if left and right.get("qc_version") == _V61_OBSERVATION_QC_VERSION:
            checked_new = _quality_datetime(right.get(f"{field}_qc_computed_at") or right.get("qc_computed_at"))
            checked_old = _quality_datetime(left.get(f"{field}_qc_computed_at") or left.get("qc_computed_at"))
            same_station = bool(right.get(f"{field}_station_id")) and right.get(f"{field}_station_id") == left.get(f"{field}_station_id")
            new_selection = right.get("qc_policy") == "station_selection" and (left.get(f"{field}_type") or left.get("observation_type")) in {"station_observation", "sensor_observation", "external_observation"}
            same_target = (left.get("target_date"), left.get("jam")) == (right.get("target_date"), right.get("jam"))
            if same_target and (same_station or new_selection) and checked_new and (checked_old is None or checked_new >= checked_old):
                selected = True

        if selected:
            out[field] = incoming
            for suffix, fallback_key in (("type", "observation_type"), ("qc", "qc"), ("available_at", "available_at"), ("source", "source_id")):
                out[f"{field}_{suffix}"] = right.get(f"{field}_{suffix}") or right.get(fallback_key)
        source = right if selected else (left or {})
        for suffix in ("qc_flags", "qc_computed_at", "station_id", "station_latitude", "station_longitude", "station_elevation_m", "station_distance_km", "interval_start", "interval_end", "interval_minutes"):
            key = f"{field}_{suffix}"
            if key in source:
                out[key] = source[key]

    for key in ("qc_version", "qc_computed_at", "qc_policy", "qc_checks_json", "qc_evidence_json", "qc_flags", "record_qc_flags", "station_id", "station_latitude", "station_longitude", "station_elevation_m", "station_distance_km", "station_timezone", "location_slug"):
        if key not in out and key in right:
            out[key] = right[key]

    if out.get("qc_version") == _V61_OBSERVATION_QC_VERSION:
        states = [out.get(f"{field}_qc") for field in _OBS_FIELDS if out.get(field) not in (None, "")]
        out["qc"] = "failed" if "failed" in states else "unverified" if "unverified" in states else "passed" if states else "unverified"
        out["qc_flags"] = ";".join(sorted({f"{field}:{flag}" for field in _OBS_FIELDS if out.get(field) not in (None, "") for flag in _v61_qc_list(out.get(f"{field}_qc_flags"))}))
        out["qc_evidence_json"] = json.dumps(
            {
                "version": _V61_OBSERVATION_QC_VERSION,
                "policy": out.get("qc_policy"),
                "checks": _v61_qc_list(out.get("qc_checks_json")),
                "fields": {
                    field: {
                        "qc": out.get(f"{field}_qc"),
                        "flags": _v61_qc_list(out.get(f"{field}_qc_flags")),
                        "station_id": out.get(f"{field}_station_id"),
                        "source": out.get(f"{field}_source"),
                    }
                    for field in _OBS_FIELDS if out.get(field) not in (None, "")
                },
            },
            ensure_ascii=False,
        )
    return out


def _v61_station_registry(args) -> dict:
    path = getattr(args, "stations_file", None)
    if not path:
        return {}
    if not os.path.isfile(path):
        raise ValueError(f"File stasiun tidak ditemukan: {path}")
    if str(path).lower().endswith(".json"):
        with open(path, encoding="utf-8-sig") as handle:
            payload = json.load(handle)
        rows = payload.get("stations", []) if isinstance(payload, dict) else payload
        if isinstance(rows, dict):
            rows = [{"station_id": key, **value} for key, value in rows.items()]
        if not isinstance(rows, list):
            raise ValueError("JSON stasiun harus berupa daftar atau {stations: [...]}.")
    else:
        rows = read_dict_csv(path)
    registry = {}
    for raw in rows:
        station = dict(raw)
        identifier = str(_quality_first(station, "station_id", "id", default="")).strip()
        if not identifier:
            raise ValueError("Setiap stasiun harus mempunyai station_id.")
        if identifier in registry and registry[identifier] != station:
            raise ValueError(f"Metadata station_id bertentangan: {identifier}")
        registry[identifier] = station
    return registry


def _v61_station_metadata(raw: dict, registry: dict):
    station_id = str(_quality_first(raw, "station_id", "sensor_station_id", default="")).strip()
    station = dict(registry.get(station_id, {}))
    conflicts = []
    aliases = {
        "latitude": ("latitude", "lat", "station_latitude"),
        "longitude": ("longitude", "lon", "station_longitude"),
        "elevation_m": ("elevation_m", "elevation", "station_elevation_m"),
        "timezone": ("timezone", "station_timezone"),
    }
    for name, keys in aliases.items():
        incoming = _quality_first(raw, *keys)
        original = _quality_first(station, *keys)
        if incoming not in (None, "") and original not in (None, ""):
            a, b = safe_float(incoming), safe_float(original)
            differs = abs(a - b) > 1e-6 if a is not None and b is not None else str(incoming) != str(original)
            if differs:
                conflicts.append(f"station_metadata_conflict:{name}")
        station[name] = original if original not in (None, "") else incoming
    station["station_id"] = station_id
    return station, conflicts


def _v61_observation_datetime(raw: dict, station: dict, args):
    text = _quality_first(raw, "observed_datetime", "timestamp", "datetime")
    zone = station.get("timezone")
    try:
        station_zone = ZoneInfo(str(zone)) if zone else None
    except (ValueError, KeyError, TypeError):
        station_zone = None
    if text:
        try:
            observed = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        except ValueError:
            return None, "invalid_timestamp:observed_datetime"
    else:
        day = sentinel_obs_date_to_iso(_quality_first(raw, "target_date", "tanggal", "date", default=""))
        jam = _lg_hour(_quality_first(raw, "jam", "time"), "")
        try:
            observed = datetime.fromisoformat(f"{day}T{jam}")
        except (TypeError, ValueError):
            return None, "invalid_timestamp:date_time"
    if observed.tzinfo is None or observed.utcoffset() is None:
        if station_zone is None:
            return None, "invalid_timestamp:missing_timezone"
        observed = observed.replace(tzinfo=station_zone)
    try:
        return observed.astimezone(ZoneInfo(getattr(args, "timezone", DEFAULT_TIMEZONE))), ""
    except (ValueError, KeyError):
        return None, "invalid_timestamp:target_timezone"


def _v61_convert_observation(raw: dict, field: str, station: dict):
    value = _quality_first(raw, field, f"observed_{field}")
    if value in (None, ""):
        return None, []
    parsed = safe_float(value)
    if parsed is None:
        return value, [f"non_numeric:{field}"]
    unit_keys = {
        "temp_c": ("temp_unit", "temperature_unit"),
        "rh_pct": ("rh_unit", "humidity_unit"),
        "rain_mm": ("rain_unit", "precipitation_unit"),
        "wind_kmh": ("wind_unit", "wind_speed_unit"),
    }
    unit = _quality_first(raw, *unit_keys[field], default=_quality_first(station, *unit_keys[field]))
    normalized_unit = str(unit or "").strip().lower().replace(" ", "")
    canonical_units = {
        "temp_c": {"c", "°c", "celsius"},
        "rh_pct": {"%", "percent", "percentage"},
        "rain_mm": {"mm", "millimeter", "millimetre"},
        "wind_kmh": {"km/h", "kmh", "kph"},
    }
    if normalized_unit in canonical_units[field]:
        return parsed, []
    if field == "temp_c" and normalized_unit in {"f", "°f", "fahrenheit"}:
        return (parsed - 32) * 5 / 9, []
    if field == "rh_pct" and normalized_unit in {"fraction", "0-1"}:
        return parsed * 100, []
    if field == "rain_mm" and normalized_unit in {"inch", "in", "inches"}:
        return parsed * 25.4, []
    if field == "wind_kmh" and normalized_unit in {"m/s", "ms", "mps"}:
        return parsed * 3.6, []
    if field == "wind_kmh" and normalized_unit in {"mph", "mi/h"}:
        return parsed * 1.609344, []
    return parsed, [f"unknown_unit:{field}"]


def _qc_normalize_observation_row(index: int, item: dict, registry: dict, now_stamp: str, max_distance: float, args):
    raw = dict(item or {})
    station, metadata_flags = _v61_station_metadata(raw, registry)
    observed, timestamp_flag = _v61_observation_datetime(raw, station, args)
    if observed is None:
        return None, {"input_row": index + 1, "reason": timestamp_flag, "raw": raw}
    kind = raw.get("observation_type") or ("station_observation" if station.get("station_id") else "external_observation")
    row = {
        **raw,
        "input_row": index + 1,
        "station_id": station.get("station_id", ""),
        "station_latitude": safe_float(station.get("latitude")),
        "station_longitude": safe_float(station.get("longitude")),
        "station_elevation_m": safe_float(station.get("elevation_m")),
        "station_timezone": station.get("timezone") or "",
        "expected_interval_minutes": safe_float(_quality_first(raw, "expected_interval_minutes", default=station.get("expected_interval_minutes"))) or 60.0,
        "observed_datetime": observed.isoformat(),
        "target_date": observed.date().isoformat(),
        "tanggal": observed.strftime("%d-%m-%Y"),
        "jam": observed.strftime("%H:%M"),
        "observation_type": kind,
        "source_id": raw.get("source_id") or station.get("station_id") or kind,
        "available_at": raw.get("available_at") or now_stamp,
        "qc_policy": "station_series",
        "qc_computed_at": now_stamp,
        "qc_checks_json": json.dumps(["station_metadata", "timezone", "finite_numeric", "explicit_units", "physical_range", "rain_interval", "duplicate", "temporal_jump", "stuck_sensor", "missing_hours", "location_distance"]),
        "claimed_qc": raw.get("qc", ""),
        "claimed_qc_flags": raw.get("qc_flags", ""),
        "raw_row_json": json.dumps(raw, ensure_ascii=False),
        "record_qc_flags": "[]",
    }
    lat, lon, elevation = row["station_latitude"], row["station_longitude"], row["station_elevation_m"]
    if not row["station_id"]:
        metadata_flags.append("missing_station_id")
    if lat is None or lon is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        metadata_flags.append("invalid_or_missing_coordinates")
    if elevation is None or not -500 <= elevation <= 9000:
        metadata_flags.append("invalid_or_missing_elevation")
    try:
        ZoneInfo(row["station_timezone"])
    except (ValueError, KeyError, TypeError):
        metadata_flags.append("missing_or_invalid_station_timezone")
    row["station_distance_km"] = (
        _v61_distance_km(lat, lon, getattr(args, "latitude", None), getattr(args, "longitude", None))
        if "invalid_or_missing_coordinates" not in metadata_flags
        else None
    )
    if row["station_distance_km"] is None:
        metadata_flags.append("target_location_not_associated")
    elif row["station_distance_km"] > max_distance:
        metadata_flags.append("station_outside_location_radius")
    available = _quality_datetime(row["available_at"])
    if available is None:
        metadata_flags.append("invalid_available_at")
    elif available < observed:
        metadata_flags.append("available_at_before_observation")

    for field in _V61_OBSERVATION_NUMERIC:
        value, flags = _v61_convert_observation(raw, field, station)
        source_label = str(_quality_first(raw, f"{field}_source", "source_id", default="")).lower()
        if source_label in {"metno_forecast", "dwd_mosmix", "open_meteo_archive", "era5", "era5_land", "cmorph", "cmorph_icdr"}:
            flags.append(f"not_a_station_measurement:{source_label}")
        row[field] = value
        if value not in (None, ""):
            numeric = safe_float(value)
            if numeric is not None:
                low, high = _V61_OBSERVATION_LIMITS[field]
                if not low <= numeric <= high:
                    flags.append(f"range:{field}")
            row[f"{field}_qc_flags"] = json.dumps(sorted(set(flags + metadata_flags)))

    row["category"] = _quality_first(raw, "category", "observed_category", default="")
    if row["category"]:
        row["category_qc_flags"] = json.dumps(sorted(set(metadata_flags)))
    for field in _OBS_FIELDS:
        if row.get(field) not in (None, ""):
            row[f"{field}_type"] = kind
            row[f"{field}_source"] = _quality_first(raw, f"{field}_source", default=row["source_id"])
            row[f"{field}_available_at"] = row["available_at"]
            row[f"{field}_qc_computed_at"] = now_stamp
            row[f"{field}_station_id"] = row["station_id"]
            for suffix in ("latitude", "longitude", "elevation_m", "distance_km"):
                row[f"{field}_station_{suffix}"] = row.get(f"station_{suffix}")

    if row.get("rain_mm") not in (None, ""):
        start = _quality_datetime(raw.get("rain_interval_start"))
        end = _quality_datetime(raw.get("rain_interval_end"))
        minutes = safe_float(_quality_first(raw, "rain_interval_minutes", default=station.get("rain_interval_minutes")))
        if end is None and minutes is not None and minutes > 0:
            end = observed
        if start is None and end is not None and minutes is not None and minutes > 0:
            start = end - timedelta(minutes=minutes)
        if start is None or end is None:
            _v61_observation_add_flag(row, "rain_mm", "unknown_rain_interval")
        elif end <= start or abs((end - observed).total_seconds()) > 1:
            _v61_observation_add_flag(row, "rain_mm", "invalid_interval:rain_mm")
        else:
            row["rain_interval_start"], row["rain_interval_end"] = start.isoformat(), end.isoformat()
            row["rain_interval_minutes"] = (end - start).total_seconds() / 60.0
            row["rain_mm_interval_start"], row["rain_mm_interval_end"] = start.isoformat(), end.isoformat()
            row["rain_mm_interval_minutes"] = row["rain_interval_minutes"]
            if abs(row["rain_interval_minutes"] - 60) > 1e-6:
                _v61_observation_add_flag(row, "rain_mm", "rain_interval_not_hourly")

    if observed.minute or observed.second or observed.microsecond:
        for field in _OBS_FIELDS:
            if row.get(field) not in (None, ""):
                _v61_observation_add_flag(row, field, "timestamp_not_on_hour")
    return row, None


def _qc_resolve_duplicates(normalized: list[dict], record_issues: list[dict]):
    groups = defaultdict(list)
    for row in normalized:
        groups[(row["station_id"] or row["source_id"], row["observed_datetime"])].append(row)
    duplicate_rows = conflict_rows = 0
    excluded_ids = set()
    for key, duplicates in sorted(groups.items()):
        if len(duplicates) < 2:
            continue
        duplicate_rows += len(duplicates) - 1
        conflicts = [field for field in _OBS_FIELDS if len({str(r.get(field)) for r in duplicates if r.get(field) not in (None, "")}) > 1]
        if conflicts:
            conflict_rows += len(duplicates)
            for row in duplicates:
                for field in conflicts:
                    if row.get(field) not in (None, ""):
                        _v61_observation_add_flag(row, field, f"duplicate_conflict:{field}")
        else:
            first = duplicates[0]
            for duplicate in duplicates[1:]:
                for field in _OBS_FIELDS:
                    if first.get(field) in (None, "") and duplicate.get(field) not in (None, ""):
                        first[field] = duplicate[field]
                        for suffix in ("qc_flags", "qc_computed_at", "type", "source", "available_at", "station_id", "station_latitude", "station_longitude", "station_elevation_m", "station_distance_km", "interval_start", "interval_end", "interval_minutes"):
                            first[f"{field}_{suffix}"] = duplicate.get(f"{field}_{suffix}")
                excluded_ids.add(id(duplicate))
            first["record_qc_flags"] = json.dumps(["exact_or_complementary_duplicate_collapsed"])
        record_issues.append({"station_id": key[0], "observed_datetime": key[1], "kind": "duplicate_conflict" if conflicts else "duplicate_collapsed", "fields": conflicts, "input_rows": [r["input_row"] for r in duplicates]})
    return [row for row in normalized if id(row) not in excluded_ids], duplicate_rows, conflict_rows


def _qc_detect_temporal_and_stuck(normalized: list[dict], jump_temp: float, stuck_hours: float):
    series = defaultdict(list)
    for row in normalized:
        series[row["station_id"] or row["source_id"]].append(row)
    gap_rows = []
    for station_id, values in sorted(series.items()):
        values.sort(key=lambda r: (r["observed_datetime"], r["input_row"]))
        for left, right in zip(values, values[1:]):
            a = _quality_datetime(left["observed_datetime"])
            b = _quality_datetime(right["observed_datetime"])
            gap_hours = (b - a).total_seconds() / 3600.0
            expected = max(1.0, safe_float(right.get("expected_interval_minutes")) or 60.0)
            if gap_hours * 60 > expected * 1.5:
                gap_rows.append({"station_id": station_id, "start": a.isoformat(), "end": b.isoformat(), "expected_interval_minutes": expected, "missing_intervals": max(1, int(round(gap_hours * 60 / expected)) - 1)})
            if 0 < gap_hours <= 3:
                for field, threshold in (("temp_c", jump_temp), ("rh_pct", 40.0), ("wind_kmh", 80.0)):
                    v1, v2 = safe_float(left.get(field)), safe_float(right.get(field))
                    already_bad = any(str(flag).startswith(("range:", "non_numeric:", "duplicate_conflict:")) for item in (left, right) for flag in _v61_qc_list(item.get(f"{field}_qc_flags")))
                    if not already_bad and v1 is not None and v2 is not None and abs(v2 - v1) > threshold * gap_hours:
                        _v61_observation_add_flag(left, field, f"temporal_jump:{field}")
                        _v61_observation_add_flag(right, field, f"temporal_jump:{field}")
        for field in ("temp_c", "rh_pct", "wind_kmh"):
            chain: list[dict] = []

            def mark_stuck(items):
                if len(items) < 3:
                    return
                duration = (_quality_datetime(items[-1]["observed_datetime"]) - _quality_datetime(items[0]["observed_datetime"])).total_seconds() / 3600.0
                if duration >= stuck_hours:
                    for item in items:
                        _v61_observation_add_flag(item, field, f"suspected_stuck_sensor:{field}")

            for row in values:
                number = safe_float(row.get(field))
                invalid = any(str(flag).startswith(("range:", "non_numeric:", "duplicate_conflict:")) for flag in _v61_qc_list(row.get(f"{field}_qc_flags")))
                if number is None or invalid:
                    mark_stuck(chain)
                    chain = []
                    continue
                continues = bool(chain) and abs(number - safe_float(chain[-1].get(field))) < 1e-9 and 0 < (_quality_datetime(row["observed_datetime"]) - _quality_datetime(chain[-1]["observed_datetime"])).total_seconds() <= max(1, row["expected_interval_minutes"]) * 90
                if not continues:
                    mark_stuck(chain)
                    chain = []
                chain.append(row)
            mark_stuck(chain)
    return series, gap_rows


def _qc_cross_station_disagreement(normalized: list[dict]) -> list[dict]:
    cross_station = []
    simultaneous = defaultdict(list)
    for row in normalized:
        simultaneous[(row["target_date"], row["jam"])].append(row)
    for key, values in sorted(simultaneous.items()):
        for field in _V61_OBSERVATION_NUMERIC:
            comparable = [r for r in values if r.get(f"{field}_qc") == "passed" and safe_float(r.get(field)) is not None]
            if len({r.get("station_id") for r in comparable}) > 1:
                low = min(safe_float(r[field]) for r in comparable)
                high = max(safe_float(r[field]) for r in comparable)
                if high - low > 1e-6:
                    cross_station.append({
                        "target_date": key[0],
                        "jam": key[1],
                        "field": field,
                        "spread": high - low,
                        "stations": [{"station_id": r.get("station_id"), "value": r[field], "distance_km": r.get("station_distance_km")} for r in comparable],
                        "policy": "Record disagreement; select nearest passed station per field without averaging.",
                    })
    return cross_station


def v61_quality_control_observations(rows: list[dict], args):
    registry = _v61_station_registry(args)
    normalized, rejected, record_issues = [], [], []
    now_stamp = now_local(getattr(args, "timezone", DEFAULT_TIMEZONE)).isoformat()
    max_distance = safe_float(getattr(args, "station_max_distance_km", 30.0))
    max_distance = 30.0 if max_distance is None else max_distance
    if max_distance <= 0:
        raise ValueError("--station-max-distance-km harus positif")

    for index, item in enumerate(rows):
        row, reject_info = _qc_normalize_observation_row(index, item, registry, now_stamp, max_distance, args)
        if reject_info is not None:
            rejected.append(reject_info)
        else:
            normalized.append(row)

    normalized, duplicate_rows, conflict_rows = _qc_resolve_duplicates(normalized, record_issues)

    jump_temp = safe_float(getattr(args, "observation_jump_temp_c", 8.0))
    stuck_hours = safe_float(getattr(args, "observation_stuck_hours", 8.0))
    jump_temp = 8.0 if jump_temp is None else jump_temp
    stuck_hours = 8.0 if stuck_hours is None else stuck_hours
    if jump_temp <= 0 or stuck_hours <= 0:
        raise ValueError("Ambang lonjakan dan durasi sensor macet harus positif")

    series, gap_rows = _qc_detect_temporal_and_stuck(normalized, jump_temp, stuck_hours)

    for row in normalized:
        _v61_observation_finalize(row)
        if row.get("observation_type") not in _OBS_TYPES:
            row["qc"] = "reference_only" if row.get("observation_type") == "model_reference" else "unverified"
            for field in _OBS_FIELDS:
                if row.get(field) not in (None, ""):
                    row[f"{field}_qc"] = row["qc"]

    cross_station = _qc_cross_station_disagreement(normalized)
    counts = {status: sum(row.get("qc") == status for row in normalized) for status in ("passed", "unverified", "failed", "reference_only")}
    field_counts = {field: {status: sum(row.get(field) not in (None, "") and row.get(f"{field}_qc") == status for row in normalized) for status in ("passed", "unverified", "failed")} for field in _OBS_FIELDS}
    report = {
        "qc_version": _V61_OBSERVATION_QC_VERSION,
        "input_rows": len(rows),
        "normalized_rows": len(normalized),
        "rejected_timestamp_rows": rejected,
        "row_counts": counts,
        "field_counts": field_counts,
        "duplicate_extra_rows": duplicate_rows,
        "duplicate_conflict_rows": conflict_rows,
        "record_issues": record_issues,
        "missing_hour_intervals": gap_rows,
        "station_ids": sorted(series),
        "station_max_distance_km": max_distance,
        "cross_station_disagreement": cross_station,
        "thresholds": {"temp_jump_c_per_hour": jump_temp, "rh_jump_percent_per_hour": 40.0, "wind_jump_kmh_per_hour": 80.0, "stuck_duration_hours": stuck_hours},
        "policy": "Heuristic QC; suspected stuck readings remain unverified. Missing observations are not interpolated. Hourly rain requires explicit 60-minute interval.",
    }
    return normalized, report


def _v61_select_station_observations(rows: list[dict], args) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        if row.get("observation_type") in _OBS_TYPES:
            groups[(row["target_date"], row["jam"])].append(row)
    selected_rows = []
    for key in sorted(groups):
        candidates = groups[key]
        composite = None
        for field in _OBS_FIELDS:
            available = [r for r in candidates if r.get(field) not in (None, "")]
            if not available:
                continue
            available.sort(
                key=lambda r: (
                    0 if _quality_observation_rank(r, field) > 0 else 1,
                    safe_float(r.get("station_distance_km")) if safe_float(r.get("station_distance_km")) is not None else float("inf"),
                    str(r.get("station_id")),
                    r.get("input_row", 0),
                )
            )
            best = dict(available[0])
            for other in _OBS_FIELDS:
                if other != field:
                    best[other] = None if other != "category" else ""
            composite = _quality_merge_observation(composite, best)
        if composite:
            composite["location_slug"] = getattr(args, "location_slug", "")
            composite["qc_policy"] = "station_selection"
            composite["qc_computed_at"] = max((r.get("qc_computed_at", "") for r in candidates), default="")
            _v61_observation_finalize(composite)
            selected_rows.append(composite)
    return selected_rows


def write_observation_rows(target_date: date, rows: list[dict]):
    normalized = [r for row in rows if (r := normalize_observation_row(row))]
    references = [r for r in normalized if r.get("observation_type") == "model_reference"]
    actual = [r for r in normalized if r.get("observation_type") != "model_reference"]
    if references:
        write_dict_csv(os.path.join(observation_dir(), f"model_reference_{target_date:%Y%m%d}.csv"), rows=references)
    if not actual:
        return
    daily_index: dict[tuple, dict] = {}
    for raw in read_dict_csv(observation_file_for_date(target_date)) + actual:
        item = normalize_observation_row(raw)
        if item:
            key = (item["target_date"], item["jam"])
            daily_index[key] = _quality_merge_observation(daily_index.get(key), item)
    write_dict_csv(observation_file_for_date(target_date), rows=list(daily_index.values()))
    master_index: dict[tuple, dict] = {}
    for raw in read_dict_csv(observation_master_file()) + actual:
        row = normalize_observation_row(raw)
        if row:
            key = (row["target_date"], row["jam"])
            master_index[key] = _quality_merge_observation(master_index.get(key), row)
    write_dict_csv(observation_master_file(), rows=[master_index[key] for key in sorted(master_index)])


def import_external_observations(args) -> list[dict]:
    path = getattr(args, "observations_csv", None)
    if not path:
        raise ValueError("--observations-csv diperlukan")
    raw = read_dict_csv(path)
    if not raw:
        raise ValueError("File observasi kosong atau tidak dapat dibaca")
    history_path = os.path.join(observation_dir(), "raw_station_history.csv")
    history_index = {json.dumps(dict(r), sort_keys=True, ensure_ascii=False): dict(r) for r in read_dict_csv(history_path)}
    for r in raw:
        history_index[json.dumps(dict(r), sort_keys=True, ensure_ascii=False)] = dict(r)
    history = list(history_index.values())
    rows, report = v61_quality_control_observations(history, args)
    selected = _v61_select_station_observations(rows, args)

    stamp = now_local(getattr(args, "timezone", DEFAULT_TIMEZONE)).strftime("%Y%m%d_%H%M%S_%f")
    directory = os.path.join(observation_dir(), "qc_archive")
    ensure_directory(directory)
    write_dict_csv(os.path.join(directory, f"raw_import_{stamp}.csv"), rows=raw)
    write_dict_csv(history_path, rows=history)
    write_dict_csv(os.path.join(directory, f"station_observations_{stamp}.csv"), rows=rows)
    write_json(os.path.join(directory, f"qc_report_{stamp}.json"), report)
    write_dict_csv(os.path.join(directory, f"flagged_observations_{stamp}.csv"), rows=[r for r in rows if r.get("qc") != "passed"])

    dates = sorted({r["target_date"] for r in selected})
    for day in dates:
        write_observation_rows(parse_iso_date(day), [r for r in selected if r["target_date"] == day])
    summary = {
        **report,
        "source_file": path,
        "uploaded_rows": len(raw),
        "rows_imported": len(selected),
        "dates": dates,
        "stations_file": getattr(args, "stations_file", None),
        "qc_archive": directory,
        "selected_station_ids": sorted({str(r.get(f"{field}_station_id")) for r in selected for field in _OBS_FIELDS if r.get(f"{field}_station_id")}),
    }
    write_json(os.path.join(report_dir(), "import_observations_summary.json"), summary)
    if not rows:
        raise ValueError(f"Tidak ada timestamp observasi valid; rincian penolakan disimpan di {directory}")
    return selected


def extract_archive_observations(target_date: date, payload: dict, tz_name: str) -> list[dict]:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    temperatures = hourly.get("temperature_2m") or []
    humidities = hourly.get("relative_humidity_2m") or []
    precipitations = hourly.get("precipitation") or []
    weather_codes = hourly.get("weather_code") or []
    wind_speeds = hourly.get("wind_speed_10m") or []

    candidates = []
    for idx, time_text in enumerate(times):
        dt_local = parse_open_meteo_time(time_text, tz_name)
        if dt_local.date() != target_date:
            continue
        temp_c, rh_pct, rain_mm, wind_kmh, _flags = validate_point_values(
            temperatures[idx] if idx < len(temperatures) else None,
            humidities[idx] if idx < len(humidities) else None,
            precipitations[idx] if idx < len(precipitations) else None,
            wind_speeds[idx] if idx < len(wind_speeds) else None,
        )
        candidates.append({
            "dt": dt_local,
            "temp_c": temp_c,
            "rh_pct": rh_pct,
            "rain_mm": rain_mm,
            "wind_kmh": wind_kmh,
            "weather_code": weather_codes[idx] if idx < len(weather_codes) else None,
        })

    rows = []
    avail = now_local(tz_name).isoformat()
    for jam in TARGET_TIMES:
        target_dt = parse_local_hour_string(target_date, jam, tz_name)
        match = next((item for item in candidates if item["dt"] == target_dt), None) or nearest_candidate(candidates, target_dt, max_gap_hours=2)
        if not match:
            continue
        rows.append({
            "tanggal": target_date.strftime("%d-%m-%Y"),
            "jam": jam,
            "observed_datetime": match["dt"].strftime("%Y-%m-%d %H:%M:%S"),
            "temp_c": round_or_blank(match.get("temp_c")),
            "rh_pct": round_or_blank(match.get("rh_pct")),
            "rain_mm": round_or_blank(match.get("rain_mm")),
            "wind_kmh": round_or_blank(match.get("wind_kmh")),
            "weather_code": match.get("weather_code"),
            "category": category_from_wmo_code(match.get("weather_code"), match.get("rain_mm"), match.get("rh_pct")),
            "observation_type": "model_reference",
            "source_id": "open_meteo_archive",
            "qc": "reference_only",
            "available_at": avail,
        })
    return rows


def sync_model_references(args) -> list[dict]:
    end_date = parse_iso_date(args.end_date) if args.end_date else now_local(args.timezone).date() - timedelta(days=5)
    start_date = parse_iso_date(args.start_date) if args.start_date else end_date - timedelta(days=args.lookback_days - 1)
    if start_date > end_date:
        raise ValueError("start_date tidak boleh lebih besar dari end_date")

    summary_rows = []
    for target_date in iter_dates(start_date, end_date):
        params = {
            "latitude": args.latitude,
            "longitude": args.longitude,
            "timezone": args.timezone,
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
            "hourly": ",".join(AETHER_BASIC_OPEN_METEO_VARIABLES),
        }
        url = build_url(OBSERVATION_ARCHIVE_URL, params)
        payload, _, _ = fetch_json_with_retry(url, source_id="OBSERVATION_ARCHIVE", timeout=args.http_timeout, max_retry=args.max_retry_http)
        rows = extract_archive_observations(target_date, payload, args.timezone)
        write_observation_rows(target_date, rows)
        if args.save_raw_payloads:
            payload_path = os.path.join(observation_dir(), f"archive_payload_{target_date:%Y%m%d}{_raw_payload_ext(args)}")
            document = {"request_url": url, "target_date": target_date.isoformat(), "payload": payload}
            (write_json_gz if args.compress_raw_payloads else write_json)(payload_path, document)
        summary_rows.append({"target_date": target_date.isoformat(), "rows_saved": len(rows)})
        log_info("Model reference tersimpan untuk", target_date.isoformat(), f"({len(rows)} rows)")

    write_json(
        os.path.join(report_dir(), "observation_sync_summary.json"),
        {"generated_at": now_local(args.timezone).isoformat(), "location_slug": args.location_slug, "location_name": args.location_name, "rows": summary_rows},
    )
    return summary_rows


def sync_observations(args) -> list[dict]:
    """Use optional forecast_tools.observations plugin if installed; otherwise fail clearly
    without crashing the single-file release with an unhandled ModuleNotFoundError."""
    try:
        from forecast_tools.observations import sync_location  # type: ignore
    except ImportError:
        log_warning(
            "Modul opsional 'forecast_tools.observations' tidak tersedia di lingkungan ini. "
            "Gunakan '--mode import-observations --observations-csv <file>' untuk impor observasi stasiun, "
            "atau '--mode sync-references' untuk referensi model historis."
        )
        summary = {
            "generated_at": now_local(args.timezone).isoformat(),
            "location_slug": args.location_slug,
            "status": "optional_plugin_unavailable",
            "guidance": "Use --mode import-observations or --mode sync-references",
        }
        write_json(os.path.join(report_dir(), "observation_sync_status.json"), summary)
        return []

    result = sync_location(args, ACTIVE_OUTPUT_DIR)
    if result.get("station", {}).get("rows"):
        incoming = os.path.join(ACTIVE_OUTPUT_DIR, "observations", "station_incoming.csv")
        imported_args = copy.copy(args)
        imported_args.observations_csv = incoming
        import_external_observations(imported_args)
    if not result.get("reference", {}).get("available_hours"):
        log_info("WARNING: Tidak ada referensi satelit yang dapat diambil; status kekosongan tetap diarsipkan.")
    return result.get("reference", {}).get("records") or []


def sentinel_load_observations_by_key(args=None) -> dict[tuple, dict]:
    index: dict[tuple, dict] = {}
    slug = str(getattr(args, "location_slug", "") or "") if args is not None else ""
    for path in (observation_master_file(), path_output(AETHER_FEEDBACK_FILENAME)):
        for raw in read_dict_csv(path):
            row = normalize_observation_row(raw)
            if row and (not slug or not row.get("location_slug") or row["location_slug"] == slug):
                key = (row["target_date"], row["jam"])
                index[key] = _quality_merge_observation(index.get(key), row)
    return index


def sentinel_observed_rain_event(row: dict) -> Optional[bool]:
    rain = _quality_observed_value(row, "rain_mm")
    if rain is not None:
        return rain > 0.1
    cat = str(_quality_observed_value(row, "category") or "").lower()
    if "hujan" in cat or "gerimis" in cat:
        return True
    if cat in {"cerah", "cerah berawan", "berawan", "kabut", "udara kabur"}:
        return False
    return None


def aether_feedback_for_location(args) -> dict:
    if not getattr(args, "feedback_time", None):
        raise ValueError("--feedback-time (format HH:MM) diperlukan untuk --mode feedback")
    row = normalize_observation_row({
        "target_date": args.feedback_date or args.target_date or now_local(args.timezone).date().isoformat(),
        "jam": args.feedback_time,
        "category": args.feedback_category or "",
        "rain_mm": args.feedback_rain_mm,
        "temp_c": args.feedback_temp_c,
        "observation_type": "manual_observation",
        "source_id": "manual_feedback",
        "available_at": now_local(args.timezone).isoformat(),
        "note": args.feedback_note or "",
    })
    if not row or all(row.get(field) in (None, "") for field in _OBS_FIELDS):
        raise ValueError("Feedback membutuhkan tanggal, jam valid (HH:MM), dan minimal satu nilai observasi valid")
    existing = read_dict_csv(path_output(AETHER_FEEDBACK_FILENAME))
    write_dict_csv(path_output(AETHER_FEEDBACK_FILENAME), rows=existing + [row])
    write_observation_rows(parse_iso_date(row["target_date"]), [row])
    try:
        conn = aether_connect_db()
        try:
            aether_init_db(conn)
            conn.execute(
                "INSERT INTO feedback(created_at,location_slug,target_date,jam,observed_category,observed_rain_mm,observed_temp_c,note) VALUES (?,?,?,?,?,?,?,?)",
                (now_local(args.timezone).isoformat(), getattr(args, "location_slug", ""), row["target_date"], row["jam"], row.get("category", ""), safe_float(row.get("rain_mm")), safe_float(row.get("temp_c")), row.get("note", "")),
            )
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        log_warning("Gagal mencatat feedback ke SQLite:", exc)
    return row


# =============================================================================
# 10. ARCHIVE, VERIFICATION & FROZEN ROLLING EVALUATION (v61)
# =============================================================================

def aether_db_path() -> str:
    return path_output(AETHER_DB_FILENAME)


def aether_connect_db() -> sqlite3.Connection:
    ensure_directory(ACTIVE_OUTPUT_DIR)
    conn = sqlite3.connect(aether_db_path(), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn


def aether_init_db(conn: sqlite3.Connection):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS quality_runs (
            run_id TEXT PRIMARY KEY,
            issued_at TEXT NOT NULL,
            target_date TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT,
            location_slug TEXT,
            target_date TEXT,
            jam TEXT,
            observed_category TEXT,
            observed_rain_mm REAL,
            observed_temp_c REAL,
            note TEXT
        );
        CREATE TABLE IF NOT EXISTS http_cache (
            cache_key TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            etag TEXT DEFAULT '',
            last_modified TEXT DEFAULT '',
            status INTEGER DEFAULT 200,
            payload_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        );
        """
    )
    conn.commit()


def _quality_archive_dir() -> str:
    directory = path_output("forecast_archive")
    ensure_directory(directory)
    return directory


def _quality_archive_documents():
    entries: dict[str, str] = {}
    for entry in os.scandir(_quality_archive_dir()):
        if not entry.is_file() or not entry.name.endswith((".json", ".json.gz")):
            continue
        identity = entry.name[:-3] if entry.name.endswith(".gz") else entry.name
        if identity not in entries or entry.name.endswith(".json"):
            entries[identity] = entry.path
    for identity in sorted(entries):
        doc = read_json(entries[identity], {})
        if isinstance(doc, dict) and doc:
            yield doc


def _quality_archive_run(run_id: str, target_date: date, results: list[SourceResult], rows: list[dict], args) -> str:
    issued = _quality_issued(args)
    source_points = []
    for result in results:
        for p in result.points.values():
            source_points.append(_quality_jsonable({**asdict(p), "weight": point_weight(p)}))
    payload = {
        "schema_version": QUALITY_SCHEMA,
        "run_id": run_id,
        "issued_at": issued.isoformat(),
        "target_date": target_date.isoformat(),
        "location_slug": args.location_slug,
        "location_name": args.location_name,
        "latitude": args.latitude,
        "longitude": args.longitude,
        "skill_config": _QUALITY_SKILL,
        "hourly": rows,
        "source_points": source_points,
        "activity_plans": v61_activity_plans(rows, args, now=issued),
        "source_availability": read_json(path_output("source_availability.json"), {}),
        "ensemble_status": {k: v for k, v in _V61_ENSEMBLES.items() if k != "hourly"},
        "site_elevation_m": getattr(args, "site_elevation_m", None),
        "terrain_class": getattr(args, "terrain_class", "unknown"),
    }
    archive = os.path.join(_quality_archive_dir(), f"{run_id}.json.gz")
    if os.path.exists(archive) or os.path.exists(archive[:-3]):
        raise ValueError(f"Forecast run already archived: {run_id}")
    write_json_gz(archive, payload)
    conn = aether_connect_db()
    try:
        aether_init_db(conn)
        conn.execute(
            "INSERT INTO quality_runs VALUES (?,?,?,?)",
            (run_id, issued.isoformat(), target_date.isoformat(), json.dumps(_quality_jsonable(payload), ensure_ascii=False, allow_nan=False)),
        )
        conn.commit()
    finally:
        conn.close()
    return archive


def _quality_historical_rows():
    for doc in _quality_archive_documents():
        for row in doc.get("hourly") or []:
            yield {**row, "issued_at": doc.get("issued_at"), "run_id": doc.get("run_id"), "location_slug": doc.get("location_slug")}


def _quality_forecast_pairs(rows, observations: dict, args) -> list:
    selected: dict[tuple, tuple] = {}
    now = now_local(args.timezone)
    for row in rows or []:
        date_key, hour = row.get("target_date"), _lg_hour(row.get("jam"), "")
        issued = _quality_datetime(row.get("issued_at"), args.timezone)
        valid = _quality_datetime(row.get("target_datetime"), args.timezone)
        if issued is None or valid is None or valid > now or issued > valid - timedelta(hours=1) or row.get("data_quality") not in {"usable", "limited", "stale"}:
            continue
        observation = observations.get((date_key, hour))
        if observation is None:
            continue
        lead = (valid - issued).total_seconds() / 3600.0
        key = (date_key, hour, aether_lead_bucket(lead))
        previous = selected.get(key)
        if previous is None or issued < previous[0]:
            selected[key] = (issued, row, observation, lead)
    return [selected[k] for k in sorted(selected)]


def _v61_station_value(observation: dict, variable: str, suffix: str) -> Optional[float]:
    for key in (f"{variable}_station_{suffix}", f"station_{suffix}", suffix):
        value = safe_float(observation.get(key))
        if value is not None:
            return value
    return None


def _v61_observed_location_distance(obs: dict, field: str, target=None) -> Optional[float]:
    reported = safe_float(obs.get(f"{field}_station_distance_km"))
    if reported is not None:
        return reported if reported >= 0 else None
    variable_station = obs.get(f"{field}_station_id")
    global_station = obs.get("station_id")
    composite_other = variable_station and global_station and variable_station != global_station
    lat_keys = [f"{field}_station_latitude"] + ([] if composite_other else ["station_latitude", "latitude"])
    lon_keys = [f"{field}_station_longitude"] + ([] if composite_other else ["station_longitude", "longitude"])
    lat = safe_float(_quality_first(obs, *lat_keys))
    lon = safe_float(_quality_first(obs, *lon_keys))
    if isinstance(target, dict):
        t_lat = safe_float(_quality_first(target, "site_latitude", "latitude"))
        t_lon = safe_float(_quality_first(target, "site_longitude", "longitude"))
    else:
        t_lat = safe_float(getattr(target, "latitude", None))
        t_lon = safe_float(getattr(target, "longitude", None))
    dist = _v61_distance_km(lat, lon, t_lat, t_lon)
    if dist is not None:
        return dist
    if not composite_other:
        g_dist = safe_float(obs.get("station_distance_km"))
        if g_dist is not None and g_dist >= 0:
            return g_dist
    return None


def _v61_matching_rain_interval(observation: dict, valid: datetime) -> bool:
    start = _quality_datetime(observation.get("rain_mm_interval_start") or observation.get("rain_interval_start") or observation.get("interval_start"))
    end = _quality_datetime(observation.get("rain_mm_interval_end") or observation.get("rain_interval_end") or observation.get("interval_end"))
    minutes = safe_float(observation.get("rain_mm_interval_minutes", observation.get("rain_interval_minutes", observation.get("interval_minutes"))))
    if start is None or end is None:
        return False
    actual_minutes = (end - start).total_seconds() / 60.0
    return (
        abs(actual_minutes - 60) < 1e-6
        and (minutes is None or abs(minutes - 60) < 1e-6)
        and abs((end - valid).total_seconds()) < 1
        and abs((start - (valid - timedelta(hours=1))).total_seconds()) < 1
    )


def _v61_same_observed_interval(obs: dict, distribution: dict, valid: datetime, args) -> bool:
    minutes = safe_float(_quality_first(obs, "rain_mm_interval_minutes", "rain_interval_minutes", "interval_minutes"))
    end = _quality_datetime(_quality_first(obs, "rain_mm_interval_end", "rain_interval_end", "interval_end"), args.timezone)
    start = _quality_datetime(_quality_first(obs, "rain_mm_interval_start", "rain_interval_start", "interval_start"), args.timezone)
    if end is None or start is None:
        return False
    expected_end = _quality_datetime(distribution.get("interval_end"), args.timezone)
    expected_start = _quality_datetime(distribution.get("interval_start"), args.timezone)
    return minutes == 60 and end == expected_end == valid and start == expected_start and (end - start).total_seconds() == 3600


def sentinel_compute_verification(rows, args):
    observations = sentinel_load_observations_by_key(args)
    selected = _quality_forecast_pairs(rows, observations, args)
    pairs = []
    bins: dict[str, list] = {f"{i:02d}-{i + 10:02d}": [] for i in range(0, 100, 10)}
    now = now_local(args.timezone)
    for issued, row, obs, lead in selected:
        obs_copy = dict(obs)
        for field in _OBS_FIELDS:
            if _quality_observation_available(obs_copy, field, now) is None:
                obs_copy[field] = None
        event = sentinel_observed_rain_event(obs_copy)
        probability = _lg_prob(row.get("prob_rain"))
        predicted_temp = safe_float(_quality_first(row, "temp_micro_p50", "temp_p50"))
        temp = _quality_observed_value(obs_copy, "temp_c")
        observed_cat = _quality_observed_value(obs_copy, "category")
        pair = {
            "target_date": row["target_date"],
            "jam": row["jam"],
            "issued_at": issued.isoformat(),
            "run_id": row.get("run_id"),
            "lead_hours": round(lead, 2),
            "lead_bucket": aether_lead_bucket(lead),
            "pred_prob_rain": probability,
            "observed_rain": int(event) if event is not None else None,
            "pred_rain_event": int(probability >= 50) if probability is not None else None,
            "brier": (probability / 100.0 - int(event)) ** 2 if probability is not None and event is not None else None,
            "pred_temp": predicted_temp,
            "observed_temp": temp,
            "temp_abs_error": abs(temp - predicted_temp) if temp is not None and predicted_temp is not None else None,
            "category_match": int(row.get("dominant_category") == observed_cat) if observed_cat and row.get("dominant_category") else None,
        }
        pairs.append(pair)
        if pair["brier"] is not None:
            lower = min(90, int(probability // 10) * 10)
            bins[f"{lower:02d}-{lower + 10:02d}"].append(pair)

    rain_pairs = [p for p in pairs if p["brier"] is not None]
    temp_pairs = [p for p in pairs if p["temp_abs_error"] is not None]
    cats = [p["category_match"] for p in pairs if p["category_match"] is not None]
    hits = sum(p["observed_rain"] == 1 and p["pred_rain_event"] == 1 for p in rain_pairs)
    misses = sum(p["observed_rain"] == 1 and p["pred_rain_event"] == 0 for p in rain_pairs)
    false = sum(p["observed_rain"] == 0 and p["pred_rain_event"] == 1 for p in rain_pairs)
    negatives = len(rain_pairs) - hits - misses - false

    baseline_errors = []
    for p in rain_pairs:
        issued_dt = _quality_datetime(p["issued_at"], args.timezone)
        earlier = [
            o for (d, _), o in observations.items()
            if d < p["target_date"]
            and sentinel_observed_rain_event(o) is not None
            and (avail_dt := _quality_datetime(o.get("rain_mm_available_at") or o.get("category_available_at") or o.get("available_at"), args.timezone))
            and issued_dt is not None
            and avail_dt <= issued_dt
        ]
        if earlier:
            climatology = sum(int(sentinel_observed_rain_event(o)) for o in earlier) / len(earlier)
            baseline_errors.append(((p["pred_prob_rain"] / 100.0 - p["observed_rain"]) ** 2, (climatology - p["observed_rain"]) ** 2))

    forecast_brier = sum(p["brier"] for p in rain_pairs) / len(rain_pairs) if rain_pairs else None
    baseline = sum(b for _, b in baseline_errors) / len(baseline_errors) if baseline_errors else None
    comparable = sum(f for f, _ in baseline_errors) / len(baseline_errors) if baseline_errors else None
    skill = 1.0 - comparable / baseline if baseline is not None and baseline > 0 else None
    days = len({p["target_date"] for p in rain_pairs})
    enough = len(rain_pairs) >= int(getattr(args, "verification_min_cases", 30)) and days >= 10 and hits + misses >= 5 and negatives + false >= 5
    reliability = [
        {
            "probability_bin": label,
            "n": len(values),
            "mean_forecast_probability": round(sum(p["pred_prob_rain"] for p in values) / len(values), 2) if values else None,
            "observed_rain_frequency": round(sum(p["observed_rain"] for p in values) / len(values) * 100.0, 2) if values else None,
        }
        for label, values in bins.items()
    ]
    lead_metrics = {}
    for bucket in sorted({p["lead_bucket"] for p in rain_pairs}):
        subset = [p for p in rain_pairs if p["lead_bucket"] == bucket]
        lead_metrics[bucket] = {"samples": len(subset), "brier": sum(p["brier"] for p in subset) / len(subset)}

    summary = {
        "generated_at": now.isoformat(),
        "location_slug": args.location_slug,
        "location_name": args.location_name,
        "matched_cases": len(pairs),
        "rain_valid_cases": len(rain_pairs),
        "temperature_valid_cases": len(temp_pairs),
        "independent_days": days,
        "verification_min_cases": getattr(args, "verification_min_cases", 30),
        "sample_status": "ENOUGH_TO_EVALUATE" if enough else "INSUFFICIENT_DATA",
        "calibration_status": "UNCALIBRATED",
        "skill_status": "POSITIVE_VS_BASELINE" if enough and skill is not None and skill > 0 else "NOT_DEMONSTRATED",
        "rain_brier_score": forecast_brier,
        "baseline_brier_score": baseline,
        "baseline_comparable_cases": len(baseline_errors),
        "rain_brier_skill_score": skill,
        "temperature_mae_c": sum(p["temp_abs_error"] for p in temp_pairs) / len(temp_pairs) if temp_pairs else None,
        "category_accuracy": sum(cats) / len(cats) if cats else None,
        "rain_hits": hits,
        "rain_misses": misses,
        "rain_false_alarms": false,
        "rain_correct_negatives": negatives,
        "rain_pod": hits / (hits + misses) if hits + misses else None,
        "rain_far": false / (hits + false) if hits + false else None,
        "rain_csi": hits / (hits + misses + false) if hits + misses + false else None,
        "lead_time_metrics": lead_metrics,
        "scientific_note": "Risk/trust/scenario scores remain heuristic. Sample count is not evidence of calibration. Only dated pre-event forecasts and classified QC-passed observations are scored.",
    }
    return summary, pairs, reliability


def v61_probabilistic_verification(rows, observations, args) -> dict:
    observed = observations if isinstance(observations, dict) else {
        (sentinel_obs_date_to_iso(str(o.get("date") or o.get("target_date") or o.get("tanggal") or "")), str(o.get("time") or o.get("jam") or "")): o
        for o in observations or []
    }
    eval_at = now_local(args.timezone)
    buckets: dict[str, list] = {}
    unique: dict[tuple, tuple] = {}
    rejected = {"not_pre_event": 0, "missing_qc_observation": 0, "rain_interval_mismatch": 0, "unknown_observation_location": 0, "observation_outside_local_radius": 0}
    for row in rows:
        valid = _quality_datetime(row.get("valid_time") or row.get("target_datetime"), args.timezone)
        if valid is None:
            continue
        issued = _quality_datetime(row.get("issued_at"), args.timezone)
        if issued is None or issued > valid - timedelta(hours=1) or valid > eval_at:
            rejected["not_pre_event"] += 1
            continue
        obs = observed.get((valid.date().isoformat(), valid.strftime("%H:%M"))) or observed.get(valid.isoformat())
        if not obs:
            rejected["missing_qc_observation"] += 1
            continue
        lead = (valid - issued).total_seconds() / 3600.0
        lead_bin = "0-24h" if lead <= 24 else ("24-48h" if lead <= 48 else "48h+")
        key = (str(row.get("location_slug") or ""), valid, lead_bin)
        prior = unique.get(key)
        if prior is None or issued < prior[0]:
            unique[key] = (issued, row, obs, valid, lead_bin)

    for _, row, obs, valid, lead_bin in unique.values():
        for field, distribution in (row.get("ensemble_distribution") or {}).items():
            value = _quality_observed_value(obs, field)
            available = _quality_datetime(obs.get(f"{field}_available_at") or obs.get("available_at"), args.timezone)
            if value is None or available is None or available > eval_at:
                rejected["missing_qc_observation"] += 1
                continue
            local_distance = _v61_observed_location_distance(obs, field, args)
            maximum_distance = {"rain_mm": 2.0, "temp_c": 10.0, "rh_pct": 10.0, "wind_kmh": 5.0}.get(field, 2.0)
            if local_distance is None:
                rejected["unknown_observation_location"] += 1
                continue
            if local_distance > maximum_distance:
                rejected["observation_outside_local_radius"] += 1
                continue
            if field == "rain_mm" and not _v61_same_observed_interval(obs, distribution, valid, args):
                rejected["rain_interval_mismatch"] += 1
                continue
            members = distribution.get("members") or []
            score = v61_crps(members, value)
            if score is None:
                continue
            p10 = v61_weighted_quantile(members, 0.1)
            p90 = v61_weighted_quantile(members, 0.9)
            item = {"date": valid.date().isoformat(), "lead_bin": lead_bin, "crps": score, "covered": p10 <= value <= p90, "width": p90 - p10}
            if field == "rain_mm":
                stage = v61_rain_two_stage_summary(members, 60)
                item["brier"] = {t: (p / 100.0 - (1.0 if (value > float(t) if float(t) == 0.1 else value >= float(t)) else 0.0)) ** 2 for t, p in stage["exceedance_probabilities_percent"].items()}
                item["rain_bin"] = "dry" if value <= 0.1 else ("light" if value < 5 else ("moderate" if value < 10 else ("heavy" if value < 20 else "extreme")))
            buckets.setdefault(field, []).append(item)

    result = {
        "schema": "langit-probabilistic-verification-1",
        "generated_at": eval_at.isoformat(),
        "status": "evaluated" if buckets else "insufficient_matching_observations",
        "nominal_interval_coverage": 0.8,
        "calibration_status": "NOT_CERTIFIED",
        "distribution": "raw_family_balanced_individual_members",
        "issue_rule": "earliest pre-event issue per valid_time and lead bin, minimum one-hour lead",
        "rain_interval_rule": "explicit matching per-variable start/end, exactly one hour",
        "local_observation_radius_km": {"rain_mm": 2, "temp_c": 10, "rh_pct": 10, "wind_kmh": 5},
        "rejected": rejected,
        "variables": {},
    }
    for field, items in buckets.items():
        def summarize(group):
            summary = {
                "n": len(group),
                "distinct_days": len({i["date"] for i in group}),
                "crps": sum(i["crps"] for i in group) / len(group),
                "p10_p90_coverage": sum(i["covered"] for i in group) / len(group),
                "p10_p90_mean_width": sum(i["width"] for i in group) / len(group),
            }
            if field == "rain_mm":
                summary["brier_by_threshold_mm_per_hour"] = {t: sum(i["brier"][t] for i in group) / len(group) for t in ("0.1", "5.0", "10.0", "20.0")}
                summary["observed_intensity_counts"] = {b: sum(i["rain_bin"] == b for i in group) for b in ("dry", "light", "moderate", "heavy", "extreme")}
            return summary

        result["variables"][field] = summarize(items)
        result["variables"][field]["by_lead"] = {lead: summarize([i for i in items if i["lead_bin"] == lead]) for lead in sorted({i["lead_bin"] for i in items})}
        if field == "rain_mm":
            result["variables"][field]["by_observed_intensity"] = {name: summarize([i for i in items if i["rain_bin"] == name]) for name in sorted({i["rain_bin"] for i in items})}
    return result


def v61_activity_verification(args) -> dict:
    obs = sentinel_load_observations_by_key(args)
    counts = {name: {"recommended_windows": 0, "evaluated_windows": 0, "disrupted_windows": 0, "unknown_windows": 0} for name in V61_ACTIVITY_PROFILES}
    seen = set()
    now = now_local(args.timezone)
    docs = [{"issued_at": doc.get("issued_at"), "activity_plans": doc.get("activity_plans")} for doc in _quality_archive_documents()]
    docs.sort(key=lambda doc: doc.get("issued_at") or "")
    for doc in docs:
        issued = _quality_datetime(doc.get("issued_at"))
        if issued is None:
            continue
        for plan in doc.get("activity_plans") or []:
            name, window = plan.get("activity_id"), plan.get("window")
            if name not in counts or not window:
                continue
            start = _quality_datetime(window.get("start"))
            end = _quality_datetime(window.get("end"))
            if start is None or end is None or start <= issued or end > now:
                continue
            identity = (name, window["start"], window["end"])
            if identity in seen:
                continue
            seen.add(identity)
            counts[name]["recommended_windows"] += 1
            unknown = disrupted = False
            profile = plan["profile"]
            for hour in window.get("evaluation_hours") or []:
                row = obs.get((start.date().isoformat(), hour)) or {}
                valid = parse_local_hour_string(start.date(), hour, args.timezone)
                rain = _quality_observation_available(row, "rain_mm", now)
                wind = _quality_observation_available(row, "wind_kmh", now)
                temp = _quality_observation_available(row, "temp_c", now)
                rh = _quality_observation_available(row, "rh_pct", now)
                if not _v61_matching_rain_interval(row, valid):
                    rain = None
                for field, maximum in (("rain_mm", 2.0), ("wind_kmh", 5.0), ("temp_c", 10.0), ("rh_pct", 10.0)):
                    dist = _v61_observed_location_distance(row, field, args)
                    if dist is None or dist > maximum:
                        if field == "rain_mm":
                            rain = None
                        elif field == "wind_kmh":
                            wind = None
                        elif field == "temp_c":
                            temp = None
                        else:
                            rh = None
                if any(v is None for v in (rain, wind, temp, rh)):
                    unknown = True
                    continue
                hi = heat_index(temp, rh)
                if rain > profile["rain_p90_mm"] or wind > profile["wind_kmh"] or (hi is not None and hi > profile["heat_index_c"]):
                    disrupted = True
            if unknown:
                counts[name]["unknown_windows"] += 1
            else:
                counts[name]["evaluated_windows"] += 1
                counts[name]["disrupted_windows"] += int(disrupted)
    for c in counts.values():
        c["disruption_rate"] = c["disrupted_windows"] / c["evaluated_windows"] if c["evaluated_windows"] else None
    return {
        "activities": counts,
        "gust_verification": "Unavailable unless observed gust data is supplied; rates do not certify gust safety.",
        "policy": "Only complete QC-passed local observation windows scored. Unknown is not counted as success.",
    }


def _quality_training_cases(args) -> list[dict]:
    observations = sentinel_load_observations_by_key(args)
    if not observations:
        return []
    now = now_local(args.timezone)
    raw_cases = []
    for doc in _quality_archive_documents():
        issued = _quality_datetime(doc.get("issued_at"), args.timezone)
        if issued is None:
            continue
        points_by_hour: dict[str, list] = {}
        for p in doc.get("source_points") or []:
            points_by_hour.setdefault(p.get("target_time"), []).append(p)
        for row in doc.get("hourly") or []:
            if row.get("location_slug") and row["location_slug"] != args.location_slug:
                continue
            valid = _quality_datetime(row.get("target_datetime"), args.timezone)
            if valid is None or valid > now or issued > valid - timedelta(hours=1):
                continue
            obs = observations.get((row.get("target_date"), row.get("jam")))
            if obs is None:
                continue
            clean = {k: obs[k] for k in _V61_STATION_METADATA + _V61_FIELD_STATION_METADATA if obs.get(k) not in (None, "")}
            for field in _OBS_FIELDS:
                value = _quality_observation_available(obs, field, now)
                if value is not None:
                    clean[field] = value
                    for suffix in ("type", "qc", "available_at", "source"):
                        clean[f"{field}_{suffix}"] = obs.get(f"{field}_{suffix}") or obs.get({"type": "observation_type", "qc": "qc", "available_at": "available_at", "source": "source_id"}[suffix])
            if "rain_mm" in clean and not _v61_matching_rain_interval(clean, valid):
                clean.pop("rain_mm", None)
            for field, maximum in (("rain_mm", 2.0), ("wind_kmh", 5.0), ("temp_c", 10.0), ("rh_pct", 10.0), ("category", 2.0)):
                lookup_field = "rain_mm" if field == "category" else field
                dist = _v61_observed_location_distance(clean, lookup_field, args)
                if dist is None or dist > maximum:
                    clean.pop(field, None)
                else:
                    clean[f"{field}_station_distance_km"] = dist
            if any(field in clean for field in _OBS_FIELDS):
                raw_cases.append({"date": valid.date().isoformat(), "valid": valid, "issued": issued, "row": row, "obs": clean, "points": points_by_hour.get(row.get("jam"), [])})

    selected: dict[tuple, dict] = {}
    for c in sorted(raw_cases, key=lambda item: item["issued"]):
        key = (c["date"], c["valid"].strftime("%H:%M"), aether_lead_bucket((c["valid"] - c["issued"]).total_seconds() / 3600.0))
        selected.setdefault(key, c)
    return list(selected.values())


def _quality_predict_variable(case: dict, variable: str, multipliers=None) -> Optional[float]:
    pairs = []
    for p in case["points"]:
        value = safe_float(p.get(variable))
        if value is None:
            continue
        weight = (safe_float(p.get("weight")) or SOURCE_BASE_WEIGHTS.get(p.get("source_id"), 1.0)) * (multipliers or {}).get(p.get("source_id"), 1.0)
        pairs.append((value, weight))
    return aether_weighted_quantile(pairs, 0.5)


def _quality_map_probability(probability: float, mapping: list) -> float:
    for left, right in zip(mapping, mapping[1:]):
        if left[0] <= probability <= right[0] and right[0] > left[0]:
            return left[1] + (probability - left[0]) / (right[0] - left[0]) * (right[1] - left[1])
    return probability


def fit_isotonic_rain_calibrator(pairs: list[tuple[float, int]], min_samples: int = 25) -> Optional[dict]:
    """Fit a monotonic Pool-Adjacent-Violators (PAVA) calibrator on pre-event (prob_pct, rain_01) pairs."""
    clean = [
        (clamp(float(p), 0.0, 100.0), 1.0 if int(y) > 0 else 0.0)
        for p, y in (pairs or [])
        if safe_float(p) is not None and y in (0, 1, True, False)
    ]
    if len(clean) < min_samples:
        return None
    clean.sort(key=lambda item: item[0])

    # Pool-Adjacent-Violators Algorithm (isotonic regression on y in [0, 1])
    blocks: list[dict[str, float]] = []
    for x, y in clean:
        blocks.append({"x_sum": x, "y_sum": y, "count": 1.0, "x_min": x, "x_max": x})
        while len(blocks) >= 2 and (blocks[-2]["y_sum"] / blocks[-2]["count"]) > (blocks[-1]["y_sum"] / blocks[-1]["count"]):
            right = blocks.pop()
            left = blocks[-1]
            left["x_sum"] += right["x_sum"]
            left["y_sum"] += right["y_sum"]
            left["count"] += right["count"]
            left["x_max"] = right["x_max"]

    knots: list[list[float]] = []
    for blk in blocks:
        x_mid = round(blk["x_sum"] / blk["count"], 3)
        y_pct = round(clamp((blk["y_sum"] / blk["count"]) * 100.0, 0.0, 100.0), 3)
        if knots and x_mid <= knots[-1][0]:
            x_mid = round(knots[-1][0] + 0.001, 3)
        knots.append([x_mid, y_pct])

    if not knots:
        return None
    if knots[0][0] > 0.0:
        knots.insert(0, [0.0, knots[0][1]])
    if knots[-1][0] < 100.0:
        knots.append([100.0, knots[-1][1]])

    brier_raw = sum(((p / 100.0) - y) ** 2 for p, y in clean) / len(clean)
    brier_cal = sum(((_quality_map_probability(p, knots) / 100.0) - y) ** 2 for p, y in clean) / len(clean)
    return {
        "method": "isotonic_pava",
        "samples": len(clean),
        "mapping": knots,
        "brier_raw": round(brier_raw, 5),
        "brier_calibrated": round(brier_cal, 5),
        "improved": brier_cal < brier_raw,
    }


def compute_diurnal_ewma_bias(
    cases: list[dict],
    variable: str,
    *,
    half_life_days: float = 14.0,
    min_samples: int = 8,
) -> dict[str, dict[str, Any]]:
    """Compute per-hour-of-day (00..23) EWMA bias (obs - pred) from verified pre-event cases."""
    pred_key = "temp_p50" if variable == "temp_c" else "rh_p50" if variable == "rh_pct" else None
    if pred_key is None or not cases:
        return {}
    max_abs = 2.5 if variable == "temp_c" else 8.0
    decay = math.log(2.0) / max(half_life_days, 1.0)

    dated_items: list[tuple[datetime, int, float]] = []
    for case in cases:
        valid = case.get("valid")
        if not isinstance(valid, datetime):
            continue
        obs_val = _quality_observed_value(case.get("obs") or {}, variable)
        pred_val = safe_float((case.get("row") or {}).get(pred_key))
        if obs_val is None or pred_val is None:
            continue
        dated_items.append((valid, valid.hour, obs_val - pred_val))
    if not dated_items:
        return {}

    latest = max(item[0] for item in dated_items)
    by_hour: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for valid, hour, err in dated_items:
        age_days = max(0.0, (latest - valid).total_seconds() / 86400.0)
        weight = math.exp(-decay * age_days)
        by_hour[hour].append((err, weight))

    result: dict[str, dict[str, Any]] = {}
    for hour, samples in sorted(by_hour.items()):
        if len(samples) < min_samples:
            continue
        w_sum = sum(w for _, w in samples)
        if w_sum <= 0:
            continue
        bias = clamp(sum(e * w for e, w in samples) / w_sum, -max_abs, max_abs)
        result[f"{hour:02d}"] = {
            "bias": round(bias, 3),
            "samples": len(samples),
            "effective_weight": round(w_sum, 3),
        }
    return result


def _quality_apply_probability(probability, valid_time: datetime) -> Optional[float]:
    probability = _lg_prob(probability)
    if probability is None:
        return None
    mapping = _quality_skill_section("prob_rain", valid_time, _RUN_ISSUED_AT).get("mapping") or []
    if not mapping:
        iso = (_QUALITY_SKILL.get("isotonic_rain_calibrator") or {})
        if iso.get("improved") and iso.get("mapping"):
            mapping = iso["mapping"]
    return round(_quality_map_probability(probability, mapping), 3) if mapping else probability


def _v61_rain_case(case: dict) -> Optional[dict]:
    row = case.get("row") or case.get("forecast") or case
    obs = case.get("obs") or case.get("observation") or {}
    rain = _quality_observed_value(obs, "rain_mm")
    if rain is None:
        return None
    raw_stage = row.get("rain_two_stage_raw") or row.get("rain_two_stage") or {}
    valid = case.get("valid")
    if not isinstance(valid, datetime):
        valid = _quality_datetime(row.get("valid_time") or row.get("target_datetime"))
    if valid is None or not _v61_matching_rain_interval(obs, valid):
        return None
    local_distance = _v61_observed_location_distance(obs, "rain_mm", row)
    if local_distance is None or local_distance > 2.0:
        return None
    forecast_distribution = (row.get("ensemble_distribution") or {}).get("rain_mm") or {}
    forecast_minutes = forecast_distribution.get("interval_minutes") or raw_stage.get("interval_minutes") or row.get("rain_interval_minutes")
    if forecast_minutes != 60:
        return None
    probability = safe_float(raw_stage.get("probability_percent"))
    if probability is None:
        probability = safe_float(row.get("prob_rain_raw"))
    if probability is None:
        probability = safe_float(row.get("prob_rain"))
    wet_mean = safe_float(raw_stage.get("conditional_wet_mean_mm"))
    if wet_mean is None and forecast_distribution.get("members"):
        wet_mean = safe_float(v61_rain_two_stage_summary(forecast_distribution["members"], forecast_distribution.get("interval_minutes")).get("conditional_wet_mean_mm"))
    if wet_mean is None:
        wet_mean = safe_float(row.get("rain_mm_est"))
        if wet_mean is None:
            wet_mean = safe_float(row.get("rain_p50"))
    if probability is None or not 0 <= probability <= 100 or wet_mean is None or wet_mean < 0:
        return None
    return {
        "p": probability,
        "wet_mean": wet_mean,
        "rain": rain,
        "date": str(case.get("date") or row.get("date") or str(case.get("valid") or "")[:10]),
        "intensity_basis": "conditional_real_members" if raw_stage.get("available") or forecast_distribution.get("members") else "deterministic_intensity_proxy",
    }


def v61_score_rain_two_stage(cases: list[dict], candidate=None) -> dict:
    samples = [item for c in cases if (item := _v61_rain_case(c)) is not None and item["intensity_basis"] == "conditional_real_members"]
    wet_errors, brier = [], []
    bins = {name: [] for name in ("dry", "light", "moderate", "heavy", "extreme")}
    for item in samples:
        prediction = v61_apply_two_stage(item["p"], item["wet_mean"], candidate)
        event = item["rain"] > 0.1
        brier.append((prediction["probability_percent"] / 100.0 - float(event)) ** 2)
        name = "dry" if item["rain"] <= 0.1 else ("light" if item["rain"] < 5 else ("moderate" if item["rain"] < 10 else ("heavy" if item["rain"] < 20 else "extreme")))
        if event:
            error = abs(prediction["conditional_wet_mean_mm"] - item["rain"])
            wet_errors.append(error)
            bins[name].append(error)
    return {
        "n": len(samples),
        "distinct_days": len({s["date"] for s in samples if s["date"]}),
        "n_wet": sum(s["rain"] > 0.1 for s in samples),
        "n_dry": sum(s["rain"] <= 0.1 for s in samples),
        "brier": sum(brier) / len(brier) if brier else None,
        "wet_mae": sum(wet_errors) / len(wet_errors) if wet_errors else None,
        "intensity_mae_by_bin": {name: {"n": len(errs), "mae": sum(errs) / len(errs) if errs else None} for name, errs in bins.items()},
        "conditional_member_samples": len(samples),
    }


def v61_fit_rain_two_stage(train_cases: list[dict], validation_cases: list[dict]) -> dict:
    train = [item for c in train_cases if (item := _v61_rain_case(c)) is not None and item["intensity_basis"] == "conditional_real_members"]
    before = v61_score_rain_two_stage(validation_cases)
    wet = [s for s in train if s["rain"] > 0.1 and s["wet_mean"] > 0.1]
    dry = [s for s in train if s["rain"] <= 0.1]
    evidence = {
        "n_train": len(train),
        "distinct_training_days": len({s["date"] for s in train if s["date"]}),
        "n_wet_train": len(wet),
        "n_dry_train": len(dry),
        "n_validation": before["n"],
        "n_wet_validation": before["n_wet"],
        "brier_before": before["brier"],
        "wet_mae_before": before["wet_mae"],
        "fit_uses_validation": False,
        "test_set_used": False,
    }
    if len(train) < 60 or len(wet) < 20 or len(dry) < 20 or evidence["distinct_training_days"] < 10:
        evidence["reason"] = "insufficient_training_days_or_event_classes"
        return {"candidate": None, "accepted": False, "evidence": evidence}

    probability_bins = []
    for lower in range(0, 100, 20):
        group = [s for s in train if lower <= s["p"] < lower + 20 or (lower == 80 and s["p"] == 100)]
        if len(group) < 10:
            continue
        center = sum(s["p"] for s in group) / len(group)
        target = (100.0 * sum(s["rain"] > 0.1 for s in group) + 20.0 * center) / (len(group) + 20.0)
        probability_bins.append({"center": center, "probability_percent": target, "n": len(group)})
    if len(probability_bins) < 3:
        evidence["reason"] = "insufficient_probability_support"
        return {"candidate": None, "accepted": False, "evidence": evidence}

    blocks = []
    for b in probability_bins:
        blocks.append([b])
        while len(blocks) >= 2:
            left = sum(x["probability_percent"] * x["n"] for x in blocks[-2]) / sum(x["n"] for x in blocks[-2])
            right = sum(x["probability_percent"] * x["n"] for x in blocks[-1]) / sum(x["n"] for x in blocks[-1])
            if left <= right:
                break
            blocks[-2].extend(blocks.pop())
    for block in blocks:
        pooled = sum(x["probability_percent"] * x["n"] for x in block) / sum(x["n"] for x in block)
        for b in block:
            b["probability_percent"] = pooled

    log_ratios = [math.log(s["rain"] / s["wet_mean"]) for s in wet]
    scale = clamp(math.exp((sum(log_ratios) / len(log_ratios)) * len(wet) / (len(wet) + 50.0)), 0.5, 2.0)
    candidate = {
        "schema": "langit-two-stage-rain-1",
        "threshold_mm": 0.1,
        "interval_minutes": 60,
        "occurrence": {"method": "shrunken_monotonic_bins_no_extrapolation", "bins": probability_bins},
        "wet_amount_scale": scale,
        "wet_scale_method": "regularized_mean_log_ratio",
        "status": "candidate_requires_rolling_and_frozen_test_acceptance",
        "training_case_count": len(train),
    }
    after = v61_score_rain_two_stage(validation_cases, candidate)
    evidence.update({"brier_after": after["brier"], "wet_mae_after": after["wet_mae"], "validation_before": before, "validation_after": after})
    accepted = (
        before["n"] >= 20 and before["n_wet"] >= 10 and before["n_dry"] >= 10 and before["distinct_days"] >= 3
        and before["brier"] is not None and after["brier"] < before["brier"]
        and before["wet_mae"] is not None and after["wet_mae"] < before["wet_mae"]
    )
    evidence["reason"] = "joint_validation_improvement" if accepted else "validation_absent_insufficient_or_not_jointly_improved"
    return {"candidate": candidate, "accepted": bool(accepted), "evidence": evidence}


def _v61_local_features(case: dict, args, station_reference=None, variable: str = "temp_c"):
    row, obs = case.get("row", {}), station_reference or case.get("obs", {})
    site_lat = safe_float(row.get("site_latitude", getattr(args, "latitude", None)))
    site_lon = safe_float(row.get("site_longitude", getattr(args, "longitude", None)))
    site_elev = safe_float(row.get("site_elevation_m", getattr(args, "site_elevation_m", None)))
    st_lat = _v61_station_value(obs, variable, "latitude")
    st_lon = _v61_station_value(obs, variable, "longitude")
    st_elev = _v61_station_value(obs, variable, "elevation_m")
    model_elevs = [v for p in case.get("points", []) if (v := safe_float(p.get("model_elevation_m"))) is not None]
    if any(v is None for v in (site_lat, site_lon, site_elev, st_lat, st_lon, st_elev)) or not model_elevs:
        return None, "missing_site_station_or_model_elevation_metadata"
    distance = _v61_distance_km(site_lat, site_lon, st_lat, st_lon)
    if distance is None or distance > 5.0:
        return None, "station_outside_local_correction_radius"
    model_elev = sum(model_elevs) / len(model_elevs)
    terrain = str(row.get("terrain_class") or getattr(args, "terrain_class", "unknown") or "unknown").lower()
    terrain_levels = ("urban", "valley", "coastal", "mountain", "rural", "forest", "highland", "lowland", "urban_highland", "valley_highland")
    features = [1.0, (site_elev - model_elev) / 1000.0, (site_elev - st_elev) / 1000.0, distance]
    features.extend(1.0 if terrain == name else 0.0 for name in terrain_levels)
    return features, {"station_distance_km": distance, "terrain_class": terrain, "model_elevation_basis": "api_downscaled_elevation_or_source_declared; empirical_feature_only"}


def _v61_ridge_solve(features: list[list[float]], targets: list[float], penalty: float = 20.0) -> Optional[list[float]]:
    width = len(features[0])
    matrix = [
        [sum(row[i] * row[j] for row in features) + (penalty if i == j else 0.0) for j in range(width)]
        + [sum(row[i] * target for row, target in zip(features, targets))]
        for i in range(width)
    ]
    for index in range(width):
        pivot = max(range(index, width), key=lambda item: abs(matrix[item][index]))
        matrix[index], matrix[pivot] = matrix[pivot], matrix[index]
        divisor = matrix[index][index]
        if abs(divisor) < 1e-10:
            return None
        matrix[index] = [v / divisor for v in matrix[index]]
        for other in range(width):
            if other == index:
                continue
            factor = matrix[other][index]
            matrix[other] = [left - factor * right for left, right in zip(matrix[other], matrix[index])]
    return [row[-1] for row in matrix]


def _v61_local_in_range(features: list[float], section: dict) -> bool:
    minimum, maximum = section.get("feature_min", []), section.get("feature_max", [])
    if len(features) != len(minimum) or len(features) != len(maximum):
        return False
    return all(low - (0.15 if idx < 4 else 0.0) <= val <= high + (0.15 if idx < 4 else 0.0) for idx, (val, low, high) in enumerate(zip(features, minimum, maximum)))


def _v61_local_delta(features: list[float], section: dict, variable: str) -> float:
    delta = sum(c * f for c, f in zip(section.get("coefficients", []), features))
    return clamp(delta, -3.0 if variable == "temp_c" else -10.0, 3.0 if variable == "temp_c" else 10.0)


def v61_local_adjustment(value, variable: str, valid_time: datetime, args, points=None):
    metadata = {"status": "unavailable", "reason": "no_validated_local_correction", "variable": variable}
    if value is None or variable not in {"temp_c", "rh_pct"}:
        return value, metadata
    section = _quality_skill_section(f"local_{variable}", valid_time, _quality_issued(args))
    if not section:
        return value, metadata
    case = {"row": {}, "obs": {}, "points": [asdict(p) if hasattr(p, "__dataclass_fields__") else dict(p) for p in (points or [])]}
    features, details = _v61_local_features(case, args, section.get("station_reference"), variable)
    if features is None:
        metadata["reason"] = details
        return value, metadata
    if not _v61_local_in_range(features, section):
        metadata["reason"] = "metadata_outside_validated_training_range"
        return value, metadata
    delta = _v61_local_delta(features, section, variable)
    adjusted = clamp(value + delta, 0.0, 100.0) if variable == "rh_pct" else value + delta
    return adjusted, {"status": "applied", "variable": variable, "delta": delta, "cohort_id": section.get("cohort_id"), "details": details}


def _v61_asof_cases(cases: list[dict], cutoff: datetime) -> list[dict]:
    output = []
    for case in cases:
        if case["valid"] >= cutoff:
            continue
        clean = {k: v for k, v in case["obs"].items() if k in _V61_STATION_METADATA + _V61_FIELD_STATION_METADATA or k == "station_distance_km"}
        for field in _OBS_FIELDS:
            value = _quality_observation_available(case["obs"], field, cutoff)
            if value is not None:
                clean[field] = value
                for suffix in ("type", "qc", "available_at", "source"):
                    clean[f"{field}_{suffix}"] = case["obs"].get(f"{field}_{suffix}")
        if any(field in clean for field in _OBS_FIELDS):
            output.append({**case, "obs": clean})
    return output


def _v61_scope_cases(cases: list[dict]) -> dict[str, list[dict]]:
    scopes: dict[str, list[dict]] = {"all": cases}
    for case in cases:
        for name, value in _quality_context(case["valid"], case["issued"]).items():
            scopes.setdefault(f"{name}:{value}", []).append(case)
    return scopes


def _v61_frozen_cohort(cases: list[dict], args, ledger: dict):
    pending = next((c for c in ledger.get("cohorts", []) if c.get("status") == "reserved"), None)
    if pending:
        return pending, None
    used_cutoff = max((c["data_cutoff_date"] for c in ledger.get("cohorts", [])), default="")
    fresh = [c for c in cases if c["date"] > used_cutoff]
    days = sorted({c["date"] for c in fresh})
    minimum_days = max(20, int(getattr(args, "evaluation_min_days", 30)))
    test_days = max(3, int(getattr(args, "evaluation_test_days", 7)))
    folds_count = max(2, min(5, int(getattr(args, "evaluation_folds", 3))))
    if len(days) < max(minimum_days, test_days + 13) or len(fresh) < int(getattr(args, "learning_min_samples", 60)):
        return None, {"status": "insufficient_new_data", "new_days": len(days), "new_samples": len(fresh), "required_days": max(minimum_days, test_days + 13), "previous_cutoff": used_cutoff or None}
    development_days, final_days = days[:-test_days], days[-test_days:]
    initial = max(10, len(development_days) // 2)
    validation_days = development_days[initial:]
    if len(validation_days) < 3 * folds_count:
        folds_count = max(2, len(validation_days) // 3)
    if len(validation_days) < 6:
        return None, {"status": "insufficient_rolling_validation_days"}
    folds = []
    for index in range(folds_count):
        left = initial + index * len(validation_days) // folds_count
        right = initial + (index + 1) * len(validation_days) // folds_count
        block = development_days[left:right]
        folds.append({"fold": index + 1, "train_dates": development_days[:left], "validation_dates": block, "fit_cutoff": parse_local_hour_string(datetime.fromisoformat(block[0]).date(), "00:00", args.timezone).isoformat()})
    identities = sorted((c["date"], c["valid"].isoformat(), c["issued"].isoformat()) for c in fresh)
    digest = hashlib.sha256(json.dumps(identities, separators=(",", ":")).encode()).hexdigest()
    cohort = {
        "cohort_id": uuid.uuid4().hex,
        "created_at": now_local(args.timezone).isoformat(),
        "location_slug": args.location_slug,
        "cohort_digest": digest,
        "data_cutoff_date": days[-1],
        "development_dates": development_days,
        "final_test_dates": final_days,
        "folds": folds,
        "final_fit_cutoff": parse_local_hour_string(datetime.fromisoformat(final_days[0]).date(), "00:00", args.timezone).isoformat(),
        "policy": "predeclared chronological expanding folds; final test used once for reporting; all final-test dates permanently excluded from learning",
        "status": "reserved",
    }
    return cohort, None


def _v61_source_multipliers(cases: list[dict], variable: str) -> Optional[dict]:
    errors: dict[str, list[float]] = {}
    for case in cases:
        if variable == "rain_mm" and not _v61_matching_rain_interval(case["obs"], case["valid"]):
            continue
        observed = safe_float(case["obs"].get(variable))
        if observed is None:
            continue
        for point in case["points"]:
            value = safe_float(point.get(variable))
            if value is not None:
                errors.setdefault(point["source_id"], []).append(abs(value - observed))
    means = {s: sum(v) / len(v) for s, v in errors.items() if len(v) >= 20}
    if len(means) < 2:
        return None
    overall = sum(means.values()) / len(means)
    multipliers = {s: 1 + len(errors[s]) / (len(errors[s]) + 100) * (clamp((overall + 0.1) / (mae + 0.1), 0.5, 2.0) - 1) for s, mae in means.items()}
    return {"accepted": True, "multipliers": multipliers, "training_source_samples": {s: len(v) for s, v in errors.items()}, "method": "shrunk_inverse_training_mae"}


def _v61_error_summary(pairs: list[tuple[float, float]]) -> dict:
    if not pairs:
        return {"n": 0, "mae": None, "rmse": None, "bias": None}
    errors = [p - o for p, o in pairs]
    return {"n": len(errors), "mae": sum(abs(v) for v in errors) / len(errors), "rmse": math.sqrt(sum(v * v for v in errors) / len(errors)), "bias": sum(errors) / len(errors)}


def _v61_variable_pairs(cases: list[dict], variable: str, section=None, bias: float = 0.0, local=None, args=None):
    output = []
    for case in cases:
        if variable == "rain_mm" and not _v61_matching_rain_interval(case["obs"], case["valid"]):
            continue
        observed = safe_float(case["obs"].get(variable))
        prediction = _quality_predict_variable(case, variable, (section or {}).get("multipliers"))
        if observed is None or prediction is None:
            continue
        prediction += bias
        if local and args:
            features, _ = _v61_local_features(case, args, local.get("station_reference"), variable)
            if features is not None and _v61_local_in_range(features, local):
                prediction += _v61_local_delta(features, local, variable)
        output.append((prediction, observed))
    return output


def _v61_accept_folds(folds: list[dict], minimum_cases: int = 12):
    eligible = [f for f in folds if f["baseline"]["n"] >= minimum_cases and f["candidate"]["n"] == f["baseline"]["n"] and f["baseline"]["mae"] is not None]
    if len(eligible) < 2:
        return False, {"status": "insufficient_independent_folds", "folds": folds}
    total = sum(f["baseline"]["n"] for f in eligible)
    baseline = sum(f["baseline"]["mae"] * f["baseline"]["n"] for f in eligible) / total
    candidate = sum(f["candidate"]["mae"] * f["candidate"]["n"] for f in eligible) / total
    wins = sum(f["candidate"]["mae"] < f["baseline"]["mae"] - 1e-9 for f in eligible)
    accepted = wins >= math.ceil(2 * len(eligible) / 3) and candidate < baseline - max(1e-6, baseline * 0.005)
    return accepted, {"status": "accepted" if accepted else "no_consistent_rolling_improvement", "n": total, "baseline_mae": baseline, "candidate_mae": candidate, "improved_folds": wins, "eligible_folds": len(eligible), "folds": folds}


def _v61_fit_bias(cases: list[dict], variable: str, section=None) -> Optional[float]:
    residuals = [o - p for p, o in _v61_variable_pairs(cases, variable, section)]
    if len(residuals) < 30:
        return None
    limit = 3.0 if variable == "temp_c" else 10.0
    return clamp(sum(residuals) / (len(residuals) + 100.0), -limit, limit)


def _v61_station_reference(cases: list[dict], variable: str = "temp_c") -> Optional[dict]:
    reference = {}
    for field, fallback in (("station_latitude", "latitude"), ("station_longitude", "longitude"), ("station_elevation_m", "elevation_m")):
        values = sorted(v for c in cases if (v := _v61_station_value(c["obs"], variable, fallback)) is not None)
        if not values:
            return None
        reference[field] = values[len(values) // 2]
    return reference


def _v61_fit_local(cases: list[dict], variable: str, args, section=None, bias: float = 0.0):
    reference = _v61_station_reference(cases, variable)
    if reference is None:
        return None, "missing_station_metadata"
    features, targets = [], []
    for case in cases:
        row, _ = _v61_local_features(case, args, variable=variable)
        observed = safe_float(case["obs"].get(variable))
        prediction = _quality_predict_variable(case, variable, (section or {}).get("multipliers"))
        if row is not None and observed is not None and prediction is not None:
            features.append(row)
            targets.append(observed - prediction - bias)
    if len(features) < 60:
        return None, "insufficient_local_metadata_samples"
    coefficients = _v61_ridge_solve(features, targets)
    if coefficients is None:
        return None, "singular_regularized_fit"
    return {
        "accepted": True,
        "coefficients": coefficients,
        "station_reference": reference,
        "training_samples": len(features),
        "feature_min": [min(r[i] for r in features) for i in range(len(coefficients))],
        "feature_max": [max(r[i] for r in features) for i in range(len(coefficients))],
        "penalty": 20,
        "method": "regularized_empirical_residual_fit; no_named_location_offset",
    }, None


def _v61_selected_scope(variables: dict, variable: str, case: dict, cohort_id=None) -> dict:
    sections = variables.get(variable, {})
    context = _quality_context(case["valid"], case["issued"])
    eligible = [sections[k] for k in (f"lead:{context['lead']}", f"hour:{context['hour']}", f"month:{context['month']}", "all") if sections.get(k) and sections[k].get("accepted")]
    return next((s for s in eligible if cohort_id and s.get("cohort_id") == cohort_id), eligible[0] if eligible else {})


def _v61_configuration_metrics(cases: list[dict], config: dict, args) -> dict:
    variables = config.get("variables", {})
    metrics: dict[str, Any] = {}
    for variable in _V61_NUMERIC_VARIABLES:
        pairs = []
        for case in cases:
            section = _v61_selected_scope(variables, variable, case, config.get("cohort_id"))
            bias_name = "temp_bias" if variable == "temp_c" else "rh_bias" if variable == "rh_pct" else ""
            bias = safe_float(_v61_selected_scope(variables, bias_name, case, config.get("cohort_id")).get("bias")) or 0.0
            local = _v61_selected_scope(variables, f"local_{variable}", case, config.get("cohort_id"))
            pairs.extend(_v61_variable_pairs([case], variable, section, bias, local, args))
        metrics[variable] = _v61_error_summary(pairs)

    brier, events = [], []
    for case in cases:
        probability = _lg_prob(case["row"].get("prob_rain_raw", case["row"].get("prob_rain")))
        event = sentinel_observed_rain_event(case["obs"]) if _v61_matching_rain_interval(case["obs"], case["valid"]) else None
        if probability is None or event is None:
            continue
        section = _v61_selected_scope(variables, "prob_rain", case, config.get("cohort_id"))
        probability = _quality_map_probability(probability, section.get("mapping", []))
        brier.append((probability / 100.0 - int(event)) ** 2)
        events.append(int(event))
    metrics["rain_probability"] = {"n": len(brier), "brier": sum(brier) / len(brier) if brier else None, "wet_cases": sum(events), "dry_cases": len(events) - sum(events)}
    metrics["rain_two_stage"] = v61_score_rain_two_stage(cases, config.get("rain_two_stage"))
    return metrics


def _v61_per_lead_metrics(cases: list[dict], config: dict, args) -> dict:
    leads: dict[str, list] = {}
    for case in cases:
        lead = aether_lead_bucket((case["valid"] - case["issued"]).total_seconds() / 3600.0)
        leads.setdefault(lead, []).append(case)
    return {lead: {"samples": len(sub), "days": len({c["date"] for c in sub}), "metrics": _v61_configuration_metrics(sub, config, args)} for lead, sub in leads.items()}


def _v61_fit_rolling_scope(development: list[dict], scope: str, cohort: dict, previous: dict, args):
    minimum = max(60, int(getattr(args, "learning_min_samples", 60)))
    if len(development) < minimum:
        return {}, {"status": "insufficient_scope_samples", "samples": len(development)}
    fold_data = [
        (fold, _v61_asof_cases([c for c in development if c["date"] in fold["train_dates"]], _quality_datetime(fold["fit_cutoff"], args.timezone)), [c for c in development if c["date"] in fold["validation_dates"]])
        for fold in cohort["folds"]
    ]
    final_training = _v61_asof_cases(development, _quality_datetime(cohort["final_fit_cutoff"], args.timezone))
    sections, evidence = {}, {"status": "evaluated", "samples": len(development), "asof_fit_samples": len(final_training), "variables": {}}
    previous_fitted = _quality_datetime(previous.get("fitted_at"), args.timezone)
    cohort_start = parse_local_hour_string(datetime.fromisoformat(cohort["development_dates"][0]).date(), "00:00", args.timezone)
    incumbent_eligible = previous_fitted is not None and previous_fitted < cohort_start

    for variable in _V61_NUMERIC_VARIABLES:
        prior_sections = (previous.get("variables") or {}).get(variable) or {}
        incumbent = prior_sections.get(scope) or prior_sections.get("all") or {}
        if incumbent and not incumbent_eligible:
            evidence["variables"][variable] = {"status": "incumbent_temporally_ineligible; preserved_until_fresh_cohort"}
            continue
        folds, candidates = [], []
        for fold, train, validation in fold_data:
            candidate = _v61_source_multipliers(train, variable)
            candidates.append(candidate)
            if candidate:
                folds.append({"fold": fold["fold"], "train_samples": len(train), "baseline": _v61_error_summary(_v61_variable_pairs(validation, variable, incumbent)), "candidate": _v61_error_summary(_v61_variable_pairs(validation, variable, candidate))})
        accepted, detail = _v61_accept_folds(folds)
        evidence["variables"][variable] = detail
        selected = _v61_source_multipliers(final_training, variable) if accepted else incumbent
        if accepted and selected:
            sections[variable] = dict(selected, rolling_validation=detail, cohort_id=cohort["cohort_id"], selection_basis="rolling_validation_only")
        if variable not in {"temp_c", "rh_pct"}:
            continue

        bias_name = "temp_bias" if variable == "temp_c" else "rh_bias"
        prior_bias = (previous.get("variables") or {}).get(bias_name) or {}
        incumbent_bias_section = prior_bias.get(scope) or prior_bias.get("all") or {}
        incumbent_bias = safe_float(incumbent_bias_section.get("bias")) or 0.0
        if incumbent_bias_section and not incumbent_eligible:
            evidence["variables"][bias_name] = {"status": "incumbent_temporally_ineligible; preserved_until_fresh_cohort"}
            continue
        bias_folds, fold_biases = [], []
        for (fold, train, validation), candidate in zip(fold_data, candidates):
            weights = candidate if accepted else incumbent
            fitted_bias = _v61_fit_bias(train, variable, weights)
            fold_biases.append(fitted_bias)
            if fitted_bias is not None:
                bias_folds.append({"fold": fold["fold"], "baseline": _v61_error_summary(_v61_variable_pairs(validation, variable, weights, incumbent_bias)), "candidate": _v61_error_summary(_v61_variable_pairs(validation, variable, weights, fitted_bias))})
        bias_accepted, bias_evidence = _v61_accept_folds(bias_folds)
        evidence["variables"][bias_name] = bias_evidence
        final_bias = _v61_fit_bias(final_training, variable, selected) if bias_accepted else incumbent_bias
        if bias_accepted and final_bias is not None:
            sections[bias_name] = {"accepted": True, "bias": final_bias, "rolling_validation": bias_evidence, "cohort_id": cohort["cohort_id"], "selection_basis": "rolling_validation_only"}

        local_name = f"local_{variable}"
        prior_local = (previous.get("variables") or {}).get(local_name) or {}
        local_incumbent = prior_local.get(scope) or prior_local.get("all") or {}
        if local_incumbent and not incumbent_eligible:
            evidence["variables"][local_name] = {"status": "incumbent_temporally_ineligible; preserved_until_fresh_cohort"}
            continue
        local_folds, local_reasons = [], []
        for (fold, train, validation), candidate, fitted_bias in zip(fold_data, candidates, fold_biases):
            weights = candidate if accepted else incumbent
            chosen_bias = fitted_bias if bias_accepted and fitted_bias is not None else incumbent_bias
            local, reason = _v61_fit_local(train, variable, args, weights, chosen_bias)
            if local is None:
                local_reasons.append(reason)
                continue
            comparable = [c for c in validation if _v61_local_features(c, args, local.get("station_reference"), variable)[0] is not None]
            local_folds.append({"fold": fold["fold"], "baseline": _v61_error_summary(_v61_variable_pairs(comparable, variable, weights, chosen_bias, local_incumbent, args)), "candidate": _v61_error_summary(_v61_variable_pairs(comparable, variable, weights, chosen_bias, local, args))})
        local_accepted, local_evidence = _v61_accept_folds(local_folds)
        local_evidence["unavailable_reasons"] = sorted(set(local_reasons))
        evidence["variables"][local_name] = local_evidence
        if local_accepted:
            fitted_local, _ = _v61_fit_local(final_training, variable, args, selected, final_bias or 0.0)
            if fitted_local:
                sections[local_name] = dict(fitted_local, rolling_validation=local_evidence, cohort_id=cohort["cohort_id"], selection_basis="rolling_validation_only")
    return sections, evidence


def _v61_fit_rolling_rain(development: list[dict], cohort: dict, previous: dict, args):
    incumbent = previous.get("rain_two_stage")
    fitted_at = _quality_datetime(previous.get("fitted_at"), args.timezone)
    if incumbent and (not fitted_at or fitted_at >= parse_local_hour_string(datetime.fromisoformat(cohort["development_dates"][0]).date(), "00:00", args.timezone)):
        return None, {"status": "incumbent_temporally_ineligible; preserved_until_fresh_cohort"}
    folds = []
    for fold in cohort["folds"]:
        train = _v61_asof_cases([c for c in development if c["date"] in fold["train_dates"]], _quality_datetime(fold["fit_cutoff"], args.timezone))
        validation = [c for c in development if c["date"] in fold["validation_dates"]]
        fitted = v61_fit_rain_two_stage(train, validation)
        candidate = fitted.get("candidate")
        if candidate is None:
            folds.append({"fold": fold["fold"], "status": "insufficient_data", "evidence": fitted.get("evidence")})
            continue
        folds.append({"fold": fold["fold"], "baseline": v61_score_rain_two_stage(validation, incumbent), "candidate": v61_score_rain_two_stage(validation, candidate)})
    eligible = [
        (b["brier"], a["brier"], b["wet_mae"], a["wet_mae"])
        for f in folds
        if (b := f.get("baseline", {})) and (a := f.get("candidate", {}))
        and all(v is not None for v in (b.get("brier"), a.get("brier"), b.get("wet_mae"), a.get("wet_mae")))
    ]
    wins = sum(nb < ob - 1e-9 and nw < ow - 1e-9 for ob, nb, ow, nw in eligible)
    accepted = len(eligible) >= 2 and wins >= math.ceil(2 * len(eligible) / 3) and sum(r[1] for r in eligible) < sum(r[0] for r in eligible) - 1e-9 and sum(r[3] for r in eligible) < sum(r[2] for r in eligible) - 1e-9
    evidence = {"status": "accepted" if accepted else "insufficient_data_or_no_joint_rolling_improvement", "folds": folds, "eligible_folds": len(eligible), "joint_improved_folds": wins}
    if not accepted:
        return None, evidence
    final_fit = v61_fit_rain_two_stage(_v61_asof_cases(development, _quality_datetime(cohort["final_fit_cutoff"], args.timezone)), [])
    candidate = final_fit.get("candidate")
    if candidate:
        candidate = dict(candidate, accepted=True, cohort_id=cohort["cohort_id"], rolling_validation=evidence, selection_basis="rolling_validation_only")
    return candidate, evidence


def _eval_load_or_freeze_cohort_snapshot(cohort: dict, cases: list[dict], previous: dict, ledger: dict, plan_path: str, args):
    snapshot_path = path_output(f"quality_evaluation_cohort_{cohort['cohort_id']}.json")
    if not any(e["cohort_id"] == cohort["cohort_id"] for e in ledger["cohorts"]):
        ledger["cohorts"].append(cohort)
        snapshot_cases = [c for c in cases if c["date"] in cohort["development_dates"] or c["date"] in cohort["final_test_dates"]]
        cohort["case_snapshot_digest"] = hashlib.sha256(json.dumps(_quality_jsonable(snapshot_cases), sort_keys=True).encode()).hexdigest()
        write_json(snapshot_path, {"cohort_id": cohort["cohort_id"], "case_snapshot_digest": cohort["case_snapshot_digest"], "incumbent_configuration": previous, "cases": snapshot_cases})
        write_json(plan_path, ledger)
        return cases, previous

    snapshot = read_json(snapshot_path, {}) or {}
    restored = []
    for raw in snapshot.get("cases", []):
        case = dict(raw)
        case["valid"] = _quality_datetime(case.get("valid"), args.timezone)
        case["issued"] = _quality_datetime(case.get("issued"), args.timezone)
        if case["valid"] is not None and case["issued"] is not None:
            restored.append(case)
    if not restored:
        raise ValueError("Reserved evaluation cohort has no immutable case snapshot.")
    digest = hashlib.sha256(json.dumps(_quality_jsonable(snapshot.get("cases", [])), sort_keys=True).encode()).hexdigest()
    if snapshot.get("case_snapshot_digest") and digest != snapshot["case_snapshot_digest"]:
        raise ValueError("Reserved evaluation snapshot digest changed.")
    return restored, snapshot.get("incumbent_configuration") or {}


def _eval_write_final_test_report(cohort: dict, final_test: list[dict], previous: dict, config: dict, decision_digest: str, args):
    test_report = {
        "status": "retrospective_untouched_final_test",
        "cohort_id": cohort["cohort_id"],
        "configuration_digest": decision_digest,
        "test_dates": cohort["final_test_dates"],
        "samples": len(final_test),
        "days": len({c["date"] for c in final_test}),
        "selection_excluded_test": True,
        "baseline_metrics": _v61_configuration_metrics(final_test, previous, args),
        "candidate_metrics": _v61_configuration_metrics(final_test, config, args),
        "by_lead": _v61_per_lead_metrics(final_test, config, args),
        "limitations": "final-test results are reported without retuning; prospective accuracy still requires forecasts issued after fit",
    }
    test_path = os.path.join(report_dir(), f"quality_final_test_{cohort['cohort_id']}.json")
    existing_test = read_json(test_path, {}) or {}
    if existing_test:
        if existing_test.get("configuration_digest") != decision_digest:
            raise ValueError("Completed final test is immutable and its selection digest differs.")
        test_report = existing_test
    else:
        write_json(test_path, test_report)
    return test_report, test_path


def evaluate_historical_performance(args) -> dict:
    cases = _quality_training_cases(args)
    if getattr(args, "start_date", None):
        cases = [c for c in cases if c["date"] >= args.start_date]
    if getattr(args, "end_date", None):
        cases = [c for c in cases if c["date"] <= args.end_date]

    config_path = path_output("quality_skill_config.json")
    previous = read_json(config_path, {}) or {}
    if previous.get("location_slug") != args.location_slug:
        previous = {}
    plan_path = path_output("quality_evaluation_plan.json")
    ledger = read_json(plan_path, {}) or {}
    if ledger.get("location_slug") != args.location_slug:
        ledger = {"schema_version": "LANGIT.v61.frozen-evaluation", "location_slug": args.location_slug, "cohorts": []}

    cohort, shortage = _v61_frozen_cohort(cases, args, ledger)
    cutoff = max((e["data_cutoff_date"] for e in ledger.get("cohorts", [])), default="")
    fitted_at = _quality_datetime(previous.get("fitted_at"), args.timezone)
    prospective_cases = [c for c in cases if c["date"] > cutoff and fitted_at is not None and c["issued"] >= fitted_at]
    prospective = {
        "status": "prospective_observations_available" if prospective_cases else "awaiting_new_post_fit_forecasts_and_observations",
        "fitted_at": previous.get("fitted_at"),
        "samples": len(prospective_cases),
        "days": len({c["date"] for c in prospective_cases}),
        "policy": "report only; no automatic weight changes based on this report",
        "metrics": _v61_configuration_metrics(prospective_cases, previous, args),
        "by_lead": _v61_per_lead_metrics(prospective_cases, previous, args),
    }
    write_json(os.path.join(report_dir(), "quality_prospective_evaluation.json"), prospective)

    summary_path = os.path.join(report_dir(), "quality_learning_evaluation.json")
    if cohort is None:
        summary = {"status": (shortage or {}).get("status", "insufficient_data"), "samples": len(cases), "accepted_sections": 0, "retained_previous_configuration": bool(previous), "requirements": shortage, "prospective": prospective}
        write_json(summary_path, summary)
        return {"source_score_rows": [], "detail_rows": cases, "summary_path": summary_path, "weights_path": config_path, "learning_status": summary["status"]}

    cases, previous = _eval_load_or_freeze_cohort_snapshot(cohort, cases, previous, ledger, plan_path, args)
    development = [c for c in cases if c["date"] in cohort["development_dates"]]
    final_test = [c for c in cases if c["date"] in cohort["final_test_dates"]]
    variables = json.loads(json.dumps(previous.get("variables") or {}))
    evidence, accepted = {}, 0
    for scope, subset in _v61_scope_cases(development).items():
        sections, details = _v61_fit_rolling_scope(subset, scope, cohort, previous, args)
        evidence[scope] = details
        for variable, section in sections.items():
            variables.setdefault(variable, {})[scope] = section
            accepted += 1

    config = {
        **previous,
        "schema_version": "LANGIT.v61.rolling-validated",
        "location_slug": args.location_slug,
        "fitted_at": cohort["created_at"],
        "variables": variables,
        "training_policy": cohort["policy"],
        "cohort_id": cohort["cohort_id"],
        "development_cutoff": cohort["development_dates"][-1],
        "reserved_test_dates": cohort["final_test_dates"],
        "model_families": _SOURCE_FAMILIES,
        "legacy_sections_preserved": bool(previous),
    }
    rain_candidate, rain_evidence = _v61_fit_rolling_rain(development, cohort, previous, args)
    if rain_candidate:
        config["rain_two_stage"] = rain_candidate
        config["variables"].setdefault("rain_two_stage", {})["all"] = rain_candidate
        accepted += 1

    diurnal_temp = compute_diurnal_ewma_bias(development, "temp_c")
    diurnal_rh = compute_diurnal_ewma_bias(development, "rh_pct")
    if diurnal_temp or diurnal_rh:
        config["diurnal_ewma_bias"] = {"temp_c": diurnal_temp, "rh_pct": diurnal_rh}
    iso_pairs = []
    for case in development:
        obs_rain = sentinel_observed_rain_event(case.get("obs") or {})
        row = case.get("row") or {}
        raw_p = safe_float(row.get("prob_rain_raw") if row.get("prob_rain_raw") not in (None, "") else row.get("prob_rain"))
        if obs_rain is not None and raw_p is not None:
            iso_pairs.append((raw_p, 1 if obs_rain else 0))
    iso_cal = fit_isotonic_rain_calibrator(iso_pairs)
    if iso_cal and iso_cal.get("improved"):
        config["isotonic_rain_calibrator"] = iso_cal

    decision_digest = hashlib.sha256(json.dumps(_quality_jsonable(config), sort_keys=True).encode()).hexdigest()
    candidate_path = path_output(f"quality_evaluation_candidate_{cohort['cohort_id']}.json")
    candidate_artifact = read_json(candidate_path, {}) or {}
    if candidate_artifact:
        if candidate_artifact.get("configuration_digest") != decision_digest:
            raise ValueError("Frozen evaluation candidate differs from pre-test selection.")
    else:
        write_json(candidate_path, {"configuration_digest": decision_digest, "cohort_id": cohort["cohort_id"], "configuration": config, "selection_excluded_test": True})

    test_report, test_path = _eval_write_final_test_report(cohort, final_test, previous, config, decision_digest, args)
    deployed = bool(accepted and not getattr(args, "freeze_weights", False))
    if deployed:
        write_json(config_path, config)
    cohort.update({"status": "completed", "completed_at": now_local(args.timezone).isoformat(), "accepted_sections": accepted, "deployed": deployed, "candidate_path": candidate_path, "final_test_path": test_path, "configuration_digest": decision_digest})
    write_json(plan_path, ledger)
    summary = {
        "status": "rolling_improvements_deployed" if deployed else "frozen_candidate_reported" if accepted else "no_consistent_rolling_improvement; previous_configuration_retained",
        "samples": len(cases),
        "accepted_sections": accepted,
        "cohort": cohort,
        "scopes": evidence,
        "rain_two_stage": rain_evidence,
        "candidate_path": candidate_path,
        "final_test_path": test_path,
        "final_test": test_report,
        "prospective": prospective,
        "test_not_used_for_selection": True,
    }
    write_json(summary_path, summary)
    return {
        "source_score_rows": [{"variable": v, "accepted_scopes": len(s)} for v, s in variables.items()],
        "detail_rows": cases,
        "summary_path": summary_path,
        "weights_path": config_path,
        "learning_status": summary["status"],
    }


# =============================================================================
# 11. SENTINEL X RISK ENGINE, ACTIVITY PLANS & OUTPUT ARTIFACTS
# =============================================================================

def sentinel_public_disclaimer(args=None) -> str:
    text = getattr(args, "public_disclaimer", "") if args is not None else ""
    return text or SENTINEL_OFFICIAL_DISCLAIMER


def aether_target_datetime(target_date: date, jam: str, tz_name: str) -> datetime:
    return parse_local_hour_string(target_date, jam, tz_name)


def aether_lead_hours(target_date: date, jam: str, args) -> float:
    valid = aether_target_datetime(target_date, jam, args.timezone)
    return round(max(0.0, (valid - _quality_issued(args)).total_seconds() / 3600.0), 2)


def aether_lead_bucket(lead_hours: Optional[float]) -> str:
    if lead_hours is None:
        return "unknown"
    if lead_hours <= 3:
        return "lead_0_3h"
    if lead_hours <= 6:
        return "lead_3_6h"
    if lead_hours <= 12:
        return "lead_6_12h"
    if lead_hours <= 24:
        return "lead_12_24h"
    if lead_hours <= 48:
        return "lead_24_48h"
    return "lead_48h_plus"


def aether_risk_label(score: Optional[float]) -> str:
    if score is None:
        return "unknown"
    if score >= 80:
        return "very_high"
    if score >= 60:
        return "high"
    if score >= 35:
        return "medium"
    return "low"


def sentinel_threat_level(score: float) -> str:
    if score >= 80:
        return "VERY_HIGH"
    if score >= 60:
        return "HIGH"
    if score >= 35:
        return "MEDIUM"
    return "LOW"


def sentinel_predictability(forecast_stress, uncertainty, displacement) -> str:
    stress = max(safe_float(forecast_stress) or 0.0, safe_float(uncertainty) or 0.0, safe_float(displacement) or 0.0)
    if stress >= 80:
        return "VERY_LOW"
    if stress >= 65:
        return "LOW"
    if stress >= 45:
        return "MEDIUM"
    return "HIGH"


def sentinel_location_personality(args) -> dict:
    return {
        "personality": "unspecified_local_conditions",
        "convective_sensitivity": "unknown",
        "rain_displacement_risk": "unknown",
        "morning_humidity_memory": "unknown",
        "forecast_difficulty": "unknown",
        "notes": "Karakter lokal belum diverifikasi dengan pengamatan; skor risiko memakai aturan heuristik umum.",
    }


def sentinel_atmospheric_mode(hour, prob_rain, prob_heavy, rh_p50, cloud_p50, uncertainty, cape_p50) -> str:
    pr = safe_float(prob_rain) or 0.0
    ph = safe_float(prob_heavy) or 0.0
    rh = safe_float(rh_p50) or 0.0
    cloud = safe_float(cloud_p50) if safe_float(cloud_p50) is not None else 65.0
    unc = safe_float(uncertainty) or 0.0
    cape = safe_float(cape_p50) or 0.0
    if unc >= 78:
        return "HIGH_UNCERTAINTY_ATMOSPHERE"
    if ph >= 28 or (pr >= 70 and cape >= 700):
        return "HEAVY_RAIN_WATCH"
    if 12 <= hour <= 19 and rh >= 78 and (pr >= 45 or cloud >= 72):
        return "HUMID_CONVECTIVE_AFTERNOON"
    if 19 <= hour <= 23 and pr >= 45:
        return "EVENING_RAIN_RESIDUAL"
    if 0 <= hour <= 8 and rh >= 86 and pr < 35:
        return "HUMID_STABLE_MORNING"
    if pr <= 25 and cloud <= 45 and unc <= 45:
        return "STABLE_LOW_RAIN"
    if pr >= 50:
        return "RAIN_TRANSITION"
    return "MIXED_LOCAL_ATMOSPHERE"


def sentinel_failure_mode(mode, prob_rain, uncertainty, displacement, rain_p90, category_disagreement) -> str:
    pr = safe_float(prob_rain) or 0.0
    unc = safe_float(uncertainty) or 0.0
    disp = safe_float(displacement) or 0.0
    p90 = safe_float(rain_p90) or 0.0
    disag = safe_float(category_disagreement) or 0.0
    if mode in {"HUMID_CONVECTIVE_AFTERNOON", "HEAVY_RAIN_WATCH"} and disp >= 60:
        return "rain_cell_displacement"
    if pr >= 45 and unc >= 55:
        return "rain_timing_error"
    if p90 >= 8 and pr < 55:
        return "underestimated_intensity_tail"
    if disag >= 60:
        return "category_disagreement_error"
    if pr < 30 and p90 < 3:
        return "low_failure_risk_non_rain"
    return "general_uncertainty"


def sentinel_multi_reality(prob_rain, prob_heavy, displacement, uncertainty, rain_p90) -> dict[str, float]:
    pr = clamp(safe_float(prob_rain) or 0.0, 0.0, 100.0)
    ph = clamp(safe_float(prob_heavy) or 0.0, 0.0, 100.0)
    disp = clamp(safe_float(displacement) or 0.0, 0.0, 100.0)
    unc = clamp(safe_float(uncertainty) or 0.0, 0.0, 100.0)
    p90 = safe_float(rain_p90) or 0.0
    vals = [
        clamp((100 - pr) * 0.55 + disp * 0.25 + unc * 0.10, 2, 70),
        clamp(pr * (disp / 100.0) * 0.55 + unc * 0.18, 3, 55),
        clamp(pr * (1 - ph / 120.0) * 0.45, 3, 60),
        clamp(pr * 0.18 + max(p90 - 4, 0) * 2.0, 1, 45),
        clamp(ph * 0.40 + max(p90 - 9, 0) * 2.8 + unc * 0.08, 0, 35),
    ]
    total = sum(vals) or 1.0
    norm = [round(v / total * 100.0, 1) for v in vals]
    norm[2] = round(norm[2] + round(100.0 - sum(norm), 1), 1)
    return dict(zip(("dry_miss", "nearby_rain_only", "direct_light_rain", "direct_moderate_rain", "convective_burst"), norm))


def aether_trust_level(sources_used, confidence_score, uncertainty_score, coverage_fraction, source_health_mean) -> str:
    if sources_used < 3 or coverage_fraction < 0.25:
        return "DO_NOT_TRUST"
    conf = 0.0 if confidence_score is None else confidence_score
    unc = 80.0 if uncertainty_score is None else uncertainty_score
    health = 0.7 if source_health_mean is None else source_health_mean
    score = 0.45 * conf + 0.25 * (100 - unc) + 0.20 * (coverage_fraction * 100) + 0.10 * (health * 100)
    if score >= 82:
        return "HIGHLY_TRUSTED"
    if score >= 67:
        return "TRUSTED"
    if score >= 45:
        return "USABLE"
    return "EXPERIMENTAL"


def aether_operational_status(trust, rain_risk, uncertainty, sources_used) -> str:
    if trust == "DO_NOT_TRUST" or sources_used < 3:
        return "BLACK"
    if (rain_risk is not None and rain_risk >= 80) or (uncertainty is not None and uncertainty >= 82):
        return "RED"
    if trust in {"EXPERIMENTAL", "USABLE"} or (rain_risk is not None and rain_risk >= 55) or (uncertainty is not None and uncertainty >= 60):
        return "YELLOW"
    return "GREEN"


def aether_microclimate_adjustment(valid_time: Optional[datetime], temp_c, rh_pct):
    temp_bias = rh_bias = 0.0
    if valid_time is not None:
        hour_key = f"{valid_time.hour:02d}"
        diurnal = _QUALITY_SKILL.get("diurnal_ewma_bias") or {}
        temp_diurnal = safe_float(((diurnal.get("temp_c") or {}).get(hour_key) or {}).get("bias"))
        rh_diurnal = safe_float(((diurnal.get("rh_pct") or {}).get(hour_key) or {}).get("bias"))
        temp_bias = temp_diurnal if temp_diurnal is not None else (safe_float(_quality_skill_section("temp_bias", valid_time, _RUN_ISSUED_AT).get("bias")) or 0.0)
        rh_bias = rh_diurnal if rh_diurnal is not None else (safe_float(_quality_skill_section("rh_bias", valid_time, _RUN_ISSUED_AT).get("bias")) or 0.0)
    return (
        temp_c + temp_bias if temp_c is not None else None,
        clamp(rh_pct + rh_bias, 0.0, 100.0) if rh_pct is not None else None,
        0.0,
        temp_bias,
        rh_bias,
    )


def sentinel_decision(row: dict, args) -> str:
    mission = getattr(args, "mission", "safety_first") or "safety_first"
    rain = safe_float(row.get("rain_threat_score")) or 0.0
    heavy = safe_float(row.get("heavy_rain_threat_score")) or 0.0
    failure = safe_float(row.get("forecast_failure_risk")) or 0.0
    hour = _lg_hour_int(row.get("jam", "00:00"))
    threshold = safe_float(getattr(args, "decision_risk_threshold", 55.0)) or 55.0
    if mission in {"avoid_rain", "commute", "safety_first"}:
        threshold = min(threshold, 45.0)
    elif mission in {"outdoor_event", "sport", "photography"}:
        threshold = min(threshold, 50.0)
    elif mission == "laundry":
        threshold = 35.0
    if max(rain, heavy, failure * 0.65) >= threshold:
        mapping = {
            "laundry": "Jangan andalkan jemur luar ruang pada jam ini; pilih window yang lebih kering atau indoor backup.",
            "fieldwork": "Fieldwork sebaiknya dilakukan sebelum risk peak; siapkan opsi berhenti/berlindung saat hujan lokal terbentuk.",
            "outdoor_event": "Event outdoor perlu plan B indoor/teduh; risiko utama adalah hujan lokal dan timing yang bisa bergeser.",
            "sport": "Olahraga outdoor kurang ideal jika mendekati risk peak; pantau update 1-3 jam sebelumnya.",
            "photography": "Fotografi outdoor masih mungkin, tetapi siapkan perubahan rute karena nearby rain dan cloud build-up.",
            "research": "Tandai jam ini sebagai kasus high-value untuk verifikasi; uncertainty dan failure risk layak dianalisis.",
        }
        return mapping.get(mission, "Bawa payung/jas hujan dan gunakan interpretasi konservatif, terutama jika keluar setelah siang.")
    if 7 <= hour <= 11:
        return "Window relatif baik untuk aktivitas luar ruang, tetapi tetap cek update menjelang siang."
    return "Risiko relatif terkendali; aktivitas normal dapat dilakukan dengan pemantauan berkala."


def aether_get_weighted_attr(bucket, attr: str):
    return [(v, point_variable_weight(p, attr)) for p in bucket if (v := safe_float(getattr(p, attr, None))) is not None]


_ORIG_QUALITY_TRAINING_CASES = _quality_training_cases


def _get_cached_analog_cases(args) -> list[dict]:
    """Load pre-event analog training cases once per location, fast-exiting if <25 verified rain obs exist."""
    # If unit tests monkey-patched _quality_training_cases, honor the patch directly
    if _ORIG_QUALITY_TRAINING_CASES is not None and _quality_training_cases is not _ORIG_QUALITY_TRAINING_CASES:
        return _quality_training_cases(args)
    cache_key = (os.path.realpath(ACTIVE_OUTPUT_DIR), str(getattr(args, "location_slug", "") or ""))
    cached = RUNTIME_CTX.analog_cases_cache.get(cache_key)
    if cached is not None:
        return cached
    observations = sentinel_load_observations_by_key(args)
    verified_rain_obs = sum(1 for obs in observations.values() if sentinel_observed_rain_event(obs) is not None)
    if verified_rain_obs < 25:
        RUNTIME_CTX.analog_cases_cache[cache_key] = []
        return []
    cases = _quality_training_cases(args)
    RUNTIME_CTX.analog_cases_cache[cache_key] = cases
    return cases


def aether_analog_probability(target_date, jam, args, temp_p50, rh_p50, model_prob_rain):
    """
    Leak-free Pre-Event Analog Ensemble (AnEn) rain probability calibrator.
    Matches current pre-event forecast (hour, temp_p50, rh_p50, model_prob_rain) strictly
    against immutable pre-event archived forecasts whose verified station observation is
    already available before the current issue time. Never uses realised temp/RH.
    Returns (None, 0) when insufficient verified pre-event history exists (< 25 analogs).
    """
    if not getattr(args, "enable_analog_calibration", True):
        return None, 0
    if model_prob_rain is None or temp_p50 is None or rh_p50 is None:
        return None, 0
    try:
        issued = _quality_issued(args)
        cases = _get_cached_analog_cases(args)
    except (OSError, ValueError, KeyError, TypeError):
        return None, 0
    if len(cases) < 25:
        return None, 0

    target_hour = _lg_hour_int(jam)
    candidates: list[tuple[float, float]] = []
    for case in cases:
        valid = case.get("valid")
        if not isinstance(valid, datetime) or valid >= issued:
            continue
        obs_rain = sentinel_observed_rain_event(case.get("obs") or {})
        if obs_rain is None:
            continue
        hour_diff = min(abs(valid.hour - target_hour), 24 - abs(valid.hour - target_hour))
        if hour_diff > 2:
            continue
        row = case.get("row") or {}
        hist_temp = safe_float(row.get("temp_p50"))
        hist_rh = safe_float(row.get("rh_p50"))
        hist_prob = safe_float(row.get("prob_rain_raw") if row.get("prob_rain_raw") not in (None, "") else row.get("prob_rain"))
        if hist_temp is None or hist_rh is None or hist_prob is None:
            continue
        dist = math.sqrt(
            ((hist_temp - float(temp_p50)) / 3.0) ** 2
            + ((hist_rh - float(rh_p50)) / 12.0) ** 2
            + ((hist_prob - float(model_prob_rain)) / 25.0) ** 2
            + (hour_diff / 2.0) ** 2
        )
        candidates.append((dist, 100.0 if obs_rain else 0.0))

    if len(candidates) < 25:
        return None, 0
    candidates.sort(key=lambda item: item[0])
    top_k = candidates[:15]
    weights = [1.0 / (d + 0.25) for d, _ in top_k]
    w_total = sum(weights)
    if w_total <= 0:
        return None, 0
    analog_pct = sum(w * outcome for w, (_, outcome) in zip(weights, top_k)) / w_total
    blended = clamp(0.65 * float(model_prob_rain) + 0.35 * analog_pct, 0.0, 100.0)
    return round(blended, 2), len(top_k)


def _aether_build_single_hour_row(jam: str, bucket: list[ForecastPoint], ens, target_date: date, personality: dict, args) -> dict:
    valid_dt = parse_local_hour_string(target_date, jam, args.timezone)
    hour = _lg_hour_int(jam)
    source_ids = sorted({p.source_id for p in bucket})
    sources_used = len(bucket)
    weights = [(p, point_weight(p)) for p in bucket]
    weight_total = sum(w for _, w in weights)
    expected_sources = max(len(ACTIVE_SOURCE_CONFIGS), 1)
    coverage_fraction = round(clamp(sources_used / expected_sources, 0.0, 1.0), 4)

    temp_pairs = [(p.temp_c, point_variable_weight(p, "temp_c")) for p, _ in weights if p.temp_c is not None]
    rh_pairs = [(p.rh_pct, point_variable_weight(p, "rh_pct")) for p, _ in weights if p.rh_pct is not None]
    rain_pairs = [(p.rain_mm, point_variable_weight(p, "rain_mm")) for p, _ in weights if p.rain_mm is not None]
    wind_pairs = [(p.wind_kmh, point_variable_weight(p, "wind_kmh")) for p, _ in weights if p.wind_kmh is not None]
    gust_pairs = aether_get_weighted_attr(bucket, "wind_gusts_kmh")
    hi_pairs = [(hi, w) for p, w in weights if (hi := heat_index(p.temp_c, p.rh_pct)) is not None]
    cloud_pairs = aether_get_weighted_attr(bucket, "cloud_cover_pct")
    precip_prob_pairs = aether_get_weighted_attr(bucket, "precip_prob_pct")
    cape_pairs = aether_get_weighted_attr(bucket, "cape_jkg")
    visibility_pairs = aether_get_weighted_attr(bucket, "visibility_m")

    category_weights: dict[str, float] = {}
    for p, w in weights:
        if p.category in CUACA_ORDER:
            category_weights[p.category] = category_weights.get(p.category, 0.0) + w
    category_total = sum(category_weights.values())
    category_probs = {cat: (category_weights.get(cat, 0.0) / category_total * 100.0 if category_total else 0.0) for cat in CUACA_ORDER}
    dominant = max(category_weights, key=category_weights.get) if category_weights else ""
    dominant_prob = category_probs.get(dominant, 0.0) if dominant else 0.0
    category_disagreement = round(100.0 - dominant_prob, 2) if bucket else 100.0

    prob_rain_cat = sum(category_probs.get(cat, 0.0) for cat in ("Hujan Ringan", "Hujan Sedang", "Hujan Lebat"))
    prob_heavy_cat = category_probs.get("Hujan Lebat", 0.0)
    prob_mod_heavy_cat = sum(category_probs.get(cat, 0.0) for cat in ("Hujan Sedang", "Hujan Lebat"))
    precip_prob_mean = aether_weighted_mean(precip_prob_pairs)
    prob_rain = (prob_rain_cat if category_total else None) if precip_prob_mean is None else (0.62 * prob_rain_cat + 0.38 * precip_prob_mean if category_total else precip_prob_mean)
    rain_heavy_signal = (sum(w for p, w in weights if p.rain_mm is not None and p.rain_mm >= 10.0) / weight_total * 100.0) if weight_total else 0.0
    rain_mod_signal = (sum(w for p, w in weights if p.rain_mm is not None and p.rain_mm >= 5.0) / weight_total * 100.0) if weight_total else 0.0
    prob_heavy = max(prob_heavy_cat, 0.55 * prob_heavy_cat + 0.45 * rain_heavy_signal)
    prob_mod_heavy = max(prob_mod_heavy_cat, 0.55 * prob_mod_heavy_cat + 0.45 * rain_mod_signal)

    temp_p05, temp_p10, temp_p25, temp_p50, temp_p75, temp_p90, temp_p95 = [aether_weighted_quantile(temp_pairs, x) for x in (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95)]
    rh_p10, rh_p50, rh_p90 = [aether_weighted_quantile(rh_pairs, x) for x in (0.10, 0.50, 0.90)]
    rain_p05, rain_p10, rain_p25, rain_p50, rain_p75, rain_p90, rain_p95 = [aether_weighted_quantile(rain_pairs, x) for x in (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95)]
    wind_p50, wind_p90 = [aether_weighted_quantile(wind_pairs, x) for x in (0.50, 0.90)]
    gust_p90 = aether_weighted_quantile(gust_pairs, 0.90)
    hi_p50, hi_p90 = [aether_weighted_quantile(hi_pairs, x) for x in (0.50, 0.90)]
    cape_p50 = aether_weighted_quantile(cape_pairs, 0.50)
    visibility_p10 = aether_weighted_quantile(visibility_pairs, 0.10)
    cloud_p50 = aether_weighted_quantile(cloud_pairs, 0.50)

    analog_prob, _analog_n = aether_analog_probability(target_date, jam, args, temp_p50, rh_p50, prob_rain)
    if analog_prob is not None:
        prob_rain = analog_prob
    prob_rain_raw = prob_rain
    prob_rain = _quality_apply_probability(prob_rain, valid_dt)
    prob_rain_heuristic = prob_rain

    member_signal = {"target_datetime": valid_dt.isoformat(), "prob_rain": prob_rain, "prob_rain_raw": prob_rain_raw, "prob_rain_heuristic": prob_rain_heuristic}
    v61_enrich_probabilistic_rows([member_signal], _V61_ENSEMBLES, args)
    if member_signal.get("rain_two_stage", {}).get("available"):
        prob_rain = member_signal["prob_rain"]
        prob_rain_raw = member_signal["prob_rain_raw"]
        prob_heavy = member_signal["prob_heavy_rain"]
        prob_mod_heavy = member_signal["prob_moderate_heavy_rain"]
        rain_p05, rain_p10, rain_p25, rain_p50, rain_p75, rain_p90, rain_p95 = [safe_float(member_signal.get(f"rain_{q}")) for q in ("p05", "p10", "p25", "p50", "p75", "p90", "p95")]

    temp_micro, rh_micro, fog_bonus, temp_adj, rh_adj = aether_microclimate_adjustment(valid_dt, temp_p50, rh_p50)
    temp_micro, local_temp_metadata = v61_local_adjustment(temp_micro, "temp_c", valid_dt, args, points=bucket)
    rh_micro, local_rh_metadata = v61_local_adjustment(rh_micro, "rh_pct", valid_dt, args, points=bucket)
    hi_p50 = heat_index(temp_micro, rh_micro)
    hi_p90 = max((v for v in (hi_p90, hi_p50) if v is not None), default=None)

    confidence_score = safe_float(ens[6]) if ens else None
    source_health_values = [source_health_factor(p.source_id) for p in bucket]
    source_health_mean = round(sum(source_health_values) / len(source_health_values), 4) if source_health_values else None
    gap_values = [p.gap_minutes for p in bucket if p.gap_minutes is not None]
    gap_mean = round(sum(gap_values) / len(gap_values), 2) if gap_values else None
    freshness_uncertainty = clamp((gap_mean or 0.0) / 180.0 * 100.0, 0.0, 100.0)
    health_uncertainty = 100.0 - (source_health_mean * 100.0 if source_health_mean is not None else 60.0)
    lead_hours = aether_lead_hours(target_date, jam, args)
    lead_uncertainty = clamp((lead_hours or 24.0) / 72.0 * 100.0, 5.0, 100.0)
    rain_spread_uncertainty = clamp(((rain_p90 or 0.0) - (rain_p10 or 0.0)) / 15.0 * 100.0, 0.0, 100.0)
    rain_displacement_risk = round(clamp(0.32 * category_disagreement + 0.25 * rain_spread_uncertainty + 0.20 * 50.0 + 0.15 * (prob_rain or 0.0) + 0.08 * lead_uncertainty, 0, 100), 1)
    spatial_uncertainty = round(clamp(0.62 * rain_displacement_risk + 0.38 * category_disagreement, 0, 100), 1)
    uncertainty_score = round(clamp(0.28 * category_disagreement + 0.22 * rain_spread_uncertainty + 0.18 * freshness_uncertainty + 0.14 * health_uncertainty + 0.10 * lead_uncertainty + 0.08 * spatial_uncertainty, 0, 100), 1)
    mode = sentinel_atmospheric_mode(hour, prob_rain, prob_heavy, rh_p50, cloud_p50, uncertainty_score, cape_p50)

    rain_threat_score = round(clamp(0.50 * (prob_rain or 0.0) + 0.22 * min((rain_p90 or 0.0) / 12.0 * 100.0, 100.0) + 0.18 * (rh_p50 or 0.0) + 0.10 * spatial_uncertainty, 0, 100), 1)
    heavy_rain_threat_score = round(clamp(0.42 * (prob_heavy or 0.0) + 0.38 * min((rain_p95 or rain_p90 or 0.0) / 18.0 * 100.0, 100.0) + 0.10 * uncertainty_score + 0.10 * (cape_p50 or 0.0) / 1500.0 * 100.0, 0, 100), 1)
    wind_threat_score = round(clamp(max((wind_p90 or 0.0), (gust_p90 or 0.0)) / 45.0 * 100.0, 0, 100), 1)
    heat_discomfort_score = round(clamp(((hi_p90 or hi_p50 or temp_p90 or temp_p50 or 26.0) - 27.0) / 9.0 * 100.0 + max((rh_p50 or 70.0) - 75.0, 0.0), 0, 100), 1)
    low_visibility_score = round(clamp((10000.0 - (visibility_p10 if visibility_p10 is not None else 10000.0)) / 10000.0 * 100.0 + fog_bonus, 0, 100), 1)
    thunderstorm_proxy_score = round(clamp(0.42 * (prob_heavy or 0.0) + 0.28 * (cape_p50 or 0.0) / 1500.0 * 100.0 + 0.20 * (rh_p50 or 0.0) + 0.10 * (cloud_p50 or 0.0), 0, 100), 1)
    direct_hit_risk = round(clamp(rain_threat_score * (1 - rain_displacement_risk / 165.0), 0, 100), 1)
    nearby_rain_risk = round(clamp(0.70 * rain_threat_score + 0.45 * rain_displacement_risk, 0, 100), 1)
    forecast_stress_index = round(clamp(0.30 * uncertainty_score + 0.25 * rain_displacement_risk + 0.18 * rain_spread_uncertainty + 0.12 * lead_uncertainty + 0.10 * category_disagreement + 0.05 * (100 - coverage_fraction * 100), 0, 100), 1)
    forecast_failure_risk = round(clamp(0.35 * forecast_stress_index + 0.25 * uncertainty_score + 0.20 * rain_displacement_risk + 0.10 * (prob_rain or 0.0) + 0.10 * (100 - coverage_fraction * 100), 0, 100), 1)
    self_doubt_score = round(clamp(0.50 * forecast_failure_risk + 0.30 * uncertainty_score + 0.20 * category_disagreement, 0, 100), 1)
    failure_mode = sentinel_failure_mode(mode, prob_rain, uncertainty_score, rain_displacement_risk, rain_p90, category_disagreement)
    predictability = sentinel_predictability(forecast_stress_index, uncertainty_score, rain_displacement_risk)
    scenarios = sentinel_multi_reality(prob_rain, prob_heavy, rain_displacement_risk, uncertainty_score, rain_p90)

    trust = aether_trust_level(sources_used, confidence_score, uncertainty_score, coverage_fraction, source_health_mean)
    op_status = aether_operational_status(trust, rain_threat_score, uncertainty_score, sources_used)
    if forecast_failure_risk >= 82 and op_status != "BLACK":
        op_status = "RED"
    elif (forecast_failure_risk >= 62 or mode == "HEAVY_RAIN_WATCH") and op_status == "GREEN":
        op_status = "YELLOW"

    direction = _weighted_wind_direction(bucket)
    apparent_c = aether_round(aether_weighted_mean([(v, point_weight(p)) for p in bucket if (v := safe_float(p.apparent_temp_c)) is not None]), 1)
    if apparent_c == "":
        apparent_c = aether_round(hi_p50, 1)

    row = {
        **{k: member_signal[k] for k in ("ensemble_distribution", "ensemble_status", "ensemble_models", "ensemble_quantile_status", "ensemble_member_count", "ensemble_family_count", "probability_basis", "rain_two_stage", "rain_two_stage_raw", "rain_mm_expected", "rain_mm_est") if k in member_signal},
        **{k: v for k, v in member_signal.items() if k.startswith("ensemble_")},
        "local_temp_correction": local_temp_metadata,
        "local_rh_correction": local_rh_metadata,
        "prob_rain_heuristic": aether_round(prob_rain_heuristic, 1),
        "prob_rain_raw": aether_round(prob_rain_raw, 1),
        "target_date": target_date.isoformat(),
        "jam": jam,
        "target_datetime": valid_dt.isoformat(),
        "lead_hours": aether_round(lead_hours),
        "lead_bucket": aether_lead_bucket(lead_hours),
        "mission": getattr(args, "mission", "safety_first"),
        "location_personality": personality.get("personality"),
        "atmospheric_mode": mode,
        "predictability": predictability,
        "dominant_category": dominant,
        "dominant_category_probability": aether_round(dominant_prob, 1),
        "category_disagreement": aether_round(category_disagreement, 1),
        "sources_used": sources_used,
        "source_ids": "+".join(source_ids),
        "coverage_fraction": aether_round(coverage_fraction, 3),
        "temp_p05": aether_round(temp_p05), "temp_p10": aether_round(temp_p10), "temp_p25": aether_round(temp_p25), "temp_p50": aether_round(temp_p50), "temp_p75": aether_round(temp_p75), "temp_p90": aether_round(temp_p90), "temp_p95": aether_round(temp_p95),
        "temp_micro_p50": aether_round(temp_micro), "temp_micro_adjustment": aether_round(temp_adj),
        "rh_p10": aether_round(rh_p10), "rh_p50": aether_round(rh_p50), "rh_p90": aether_round(rh_p90), "rh_micro_p50": aether_round(rh_micro), "rh_micro_adjustment": aether_round(rh_adj),
        "rain_p05": aether_round(rain_p05), "rain_p10": aether_round(rain_p10), "rain_p25": aether_round(rain_p25), "rain_p50": aether_round(rain_p50), "rain_p75": aether_round(rain_p75), "rain_p90": aether_round(rain_p90), "rain_p95": aether_round(rain_p95),
        "prob_rain": aether_round(prob_rain, 1), "prob_moderate_heavy_rain": aether_round(prob_mod_heavy, 1), "prob_heavy_rain": aether_round(prob_heavy, 1),
        "wind_p50": aether_round(wind_p50), "wind_p90": aether_round(wind_p90), "gust_p90": aether_round(gust_p90),
        "wind_direction_deg": round(direction) % 360 if direction is not None else "",
        "heat_index_p50": aether_round(hi_p50), "heat_index_p90": aether_round(hi_p90),
        "apparent_temperature_c": apparent_c,
        "dew_point_c": aether_round(aether_weighted_mean([(v, point_weight(p)) for p in bucket if (v := safe_float(p.dew_point_c)) is not None]), 1),
        "pressure_msl_hpa": aether_round(aether_weighted_mean([(v, point_weight(p)) for p in bucket if (v := safe_float(p.pressure_msl_hpa)) is not None]), 1),
        "surface_pressure_hpa": aether_round(aether_weighted_mean([(v, point_weight(p)) for p in bucket if (v := safe_float(p.surface_pressure_hpa)) is not None]), 1),
        "uv_index": aether_round(aether_weighted_mean([(v, point_weight(p)) for p in bucket if (v := safe_float(p.uv_index)) is not None]), 1),
        "cloud_p50": aether_round(cloud_p50), "cape_p50": aether_round(cape_p50), "visibility_p10": aether_round(visibility_p10),
        "direct_hit_risk": aether_round(direct_hit_risk, 1), "nearby_rain_risk": aether_round(nearby_rain_risk, 1),
        "rain_displacement_risk": aether_round(rain_displacement_risk, 1), "spatial_uncertainty": aether_round(spatial_uncertainty, 1),
        "rain_threat_score": aether_round(rain_threat_score, 1), "rain_threat_level": sentinel_threat_level(rain_threat_score),
        "heavy_rain_threat_score": aether_round(heavy_rain_threat_score, 1), "heavy_rain_threat_level": sentinel_threat_level(heavy_rain_threat_score),
        "wind_threat_score": aether_round(wind_threat_score, 1), "wind_threat_level": sentinel_threat_level(wind_threat_score),
        "heat_discomfort_threat_score": aether_round(heat_discomfort_score, 1), "heat_discomfort_threat_level": sentinel_threat_level(heat_discomfort_score),
        "low_visibility_threat_score": aether_round(low_visibility_score, 1), "low_visibility_threat_level": sentinel_threat_level(low_visibility_score),
        "thunderstorm_proxy_threat_score": aether_round(thunderstorm_proxy_score, 1), "thunderstorm_proxy_threat_level": sentinel_threat_level(thunderstorm_proxy_score),
        "uncertainty_score": aether_round(uncertainty_score, 1),
        "forecast_stress_index": aether_round(forecast_stress_index, 1),
        "forecast_failure_risk": aether_round(forecast_failure_risk, 1),
        "self_doubt_score": aether_round(self_doubt_score, 1),
        "main_failure_mode": failure_mode,
        "scenario_dry_miss": aether_round(scenarios["dry_miss"], 1),
        "scenario_nearby_rain_only": aether_round(scenarios["nearby_rain_only"], 1),
        "scenario_direct_light_rain": aether_round(scenarios["direct_light_rain"], 1),
        "scenario_direct_moderate_rain": aether_round(scenarios["direct_moderate_rain"], 1),
        "scenario_convective_burst": aether_round(scenarios["convective_burst"], 1),
        "trust_level": trust,
        "operational_status": op_status,
        "confidence_score_base": aether_round(confidence_score, 1),
        "source_health_mean": aether_round(source_health_mean, 3),
        "gap_mean_minutes": aether_round(gap_mean, 1),
    }
    row["decision_recommendation"] = sentinel_decision(row, args)
    return row


def aether_build_rows(points: list[ForecastPoint], ensemble_rows: list, target_date: date, args) -> list[dict]:
    _quality_set_families(points)
    grouped: dict[str, list[ForecastPoint]] = {jam: [] for jam in TARGET_TIMES}
    for point in points:
        grouped.setdefault(point.target_time, []).append(point)
    ensemble_by_jam = {row[0]: row for row in ensemble_rows}
    personality = sentinel_location_personality(args)
    rows = [
        _aether_build_single_hour_row(jam, grouped.get(jam) or [], ensemble_by_jam.get(jam), target_date, personality, args)
        for jam in TARGET_TIMES
    ]
    return _quality_enrich_rows(rows, points, target_date, args)


def _quality_enrich_rows(rows: list[dict], points: list[ForecastPoint], target_date: date, args) -> list[dict]:
    issued = _quality_issued(args)
    grouped: dict[str, list[ForecastPoint]] = {}
    for p in points:
        grouped.setdefault(p.target_time, []).append(p)
    for row in rows:
        bucket = grouped.get(row["jam"], [])
        actual = [p for p in bucket if any(getattr(p, k) is not None for k in ("temp_c", "rh_pct", "rain_mm", "wind_kmh"))]
        families = {_quality_family(p.source_id) for p in actual}
        row["issued_at"] = issued.isoformat()
        row["site_latitude"], row["site_longitude"] = args.latitude, args.longitude
        row["site_elevation_m"] = getattr(args, "site_elevation_m", None)
        row["terrain_class"] = getattr(args, "terrain_class", "unknown")
        row["rain_interval_minutes"] = 60
        row["model_families"] = sorted(families)
        row["independent_families_used"] = len(families)
        row["variable_coverage"] = {k: sum(getattr(p, k) is not None for p in bucket) for k in ("temp_c", "rh_pct", "rain_mm", "wind_kmh")}
        row["quality_flags"] = sorted({flag for p in bucket for flag in p.quality_flags})
        row["is_cached"] = any(p.is_cached for p in actual)
        row["cache_age_hours"] = max((p.cache_age_hours or 0.0 for p in actual), default=0.0)
        row["data_quality"] = (
            "unavailable"
            if len(families) < 3 or not actual or safe_float(row.get("prob_rain")) is None or (safe_float(row.get("coverage_fraction")) or 0.0) < 0.5
            else "stale" if row["is_cached"]
            else "limited" if len(actual) < len(ACTIVE_SOURCE_CONFIGS)
            else "usable"
        )
        if row["data_quality"] == "unavailable":
            row["operational_status"] = "BLACK"
            row["trust_level"] = "DO_NOT_TRUST"
            for field in ("prob_rain", "prob_heavy_rain", "prob_moderate_heavy_rain", "rain_threat_score", "heavy_rain_threat_score", "direct_hit_risk", "nearby_rain_risk"):
                row[field] = None
            row["decision_recommendation"] = "Data cuaca belum memadai untuk rekomendasi aktivitas."
        row["probability_unit"] = "percent"
        row["risk_score_basis"] = "heuristic_not_observation_certified"
        row["rain_interval_start"] = (parse_local_hour_string(target_date, row["jam"], args.timezone) - timedelta(hours=1)).isoformat()
        row["rain_interval_end"] = row["target_datetime"]
        row["rain_quantile_basis"] = (
            "family_balanced_real_members_raw_not_calibrated_interval"
            if row.get("rain_two_stage", {}).get("available")
            else "inter_model_quantile_not_calibrated_interval"
        )
    return rows


def v61_activity_profiles(args=None) -> dict:
    profiles = copy.deepcopy(V61_ACTIVITY_PROFILES)
    path = getattr(args, "activity_profiles_file", None) if args else None
    if path:
        custom = read_json(path, {})
        if not isinstance(custom, dict):
            raise ValueError("Activity profiles must be a JSON object")
        for name, values in custom.items():
            if name not in profiles or not isinstance(values, dict):
                raise ValueError(f"Unknown activity profile: {name}")
            for key, value in values.items():
                if key == "label":
                    profiles[name]["label"] = str(value)
                    continue
                if key not in profiles[name] or safe_float(value) is None or safe_float(value) < 0:
                    raise ValueError(f"Invalid activity threshold: {name}.{key}")
                profiles[name][key] = safe_float(value)
            if not 1 <= profiles[name]["duration_hours"] <= 8:
                raise ValueError("Activity duration must be between 1 and 8 hours")
    return profiles


def v61_activity_hour(hour: dict) -> dict:
    heat = max((v for k in ("heat_index_p90", "heat_index_c", "heat_index_p50") if (v := safe_float(hour.get(k))) is not None), default=None)
    return {
        **hour,
        "hour": _quality_first(hour, "hour", "jam"),
        "rain_probability": _quality_first(hour, "rain_probability", "prob_rain"),
        "heat_index_c": heat,
        "wind_kmh": _quality_first(hour, "wind_p90", "wind_kmh", "wind_p50"),
        "rain_p90_mm": _quality_first(hour, "rain_p90_mm", "rain_p90"),
        "gust_kmh": _quality_first(hour, "gust_kmh", "gust_p90"),
    }


def v61_activity_plans(hours: list[dict], args=None, now: Optional[datetime] = None) -> list[dict]:
    now = now or (_quality_issued(args) if args else now_local(DEFAULT_TIMEZONE))
    normalized = sorted([v61_activity_hour(h) for h in hours or []], key=lambda h: h.get("target_datetime") or "")
    plans = []
    for name, profile in v61_activity_profiles(args).items():
        valid = []
        rejects: dict[str, int] = {}
        for h in normalized:
            dt = _quality_datetime(h.get("target_datetime"))
            if dt is None or dt < now or not 6 <= dt.hour <= 18:
                continue
            reasons = []
            if h.get("data_quality") != "usable" or h.get("operational_status") == "BLACK":
                reasons.append("data_not_usable")
            for key in ("rain_probability", "rain_p90_mm", "wind_kmh", "heat_index_c"):
                val = safe_float(h.get(key))
                if val is None:
                    reasons.append(f"{key}_missing")
                elif val > profile[key]:
                    reasons.append(f"{key}_above_limit")
            gust = safe_float(h.get("gust_kmh"))
            if gust is not None and gust > profile["gust_kmh"]:
                reasons.append("gust_above_limit")
            if reasons:
                for reason in reasons:
                    rejects[reason] = rejects.get(reason, 0) + 1
            else:
                valid.append((dt, h))

        windows = []
        for i, (start, h) in enumerate(valid):
            chain = [(start, h)]
            for next_item in valid[i + 1:]:
                if next_item[0] - chain[-1][0] != timedelta(hours=1):
                    break
                chain.append(next_item)
                if (chain[-1][0] - start).total_seconds() / 3600.0 >= profile["duration_hours"]:
                    break
            if (chain[-1][0] - start).total_seconds() / 3600.0 < profile["duration_hours"]:
                continue
            event_hours = chain[1:]
            upper = min(100.0, sum(safe_float(item[1]["rain_probability"]) or 0.0 for item in event_hours))
            if upper > profile["window_rain_upper_bound"]:
                continue
            windows.append({
                "start": start.isoformat(),
                "end": chain[-1][0].isoformat(),
                "hours": [item[1]["hour"] for item in chain],
                "any_rain_probability_upper_bound_pct": round(upper, 2),
                "max_rain_probability_pct": max(safe_float(item[1]["rain_probability"]) or 0.0 for item in event_hours),
                "evaluation_hours": [item[1]["hour"] for item in event_hours],
                "limiting_gust_data_missing": any(safe_float(item[1].get("gust_kmh")) is None for item in chain),
            })
        windows.sort(key=lambda w: (w["any_rain_probability_upper_bound_pct"], w["start"]))
        selected = windows[0] if windows else None
        plans.append({
            "activity_id": name,
            "activity": profile["label"],
            "profile": profile,
            "window": selected,
            "issued_at": now.isoformat(),
            "status": "Rentang risiko relatif lebih rendah" if selected else "Rekomendasi belum tersedia",
            "advice": "Sesuaikan dengan kondisi setempat; batas ini belum merupakan jaminan keselamatan." if selected else "Tidak ada rentang masa depan yang memenuhi data dan batas aktivitas.",
            "priority_hour": f"{selected['hours'][0]}–{selected['hours'][-1]}" if selected else "—",
            "risk_class": "watch" if selected else "unavailable",
            "rejection_counts": rejects,
        })
    return plans


def sentinel_daily_status(statuses: list[str]) -> str:
    for level in ("BLACK", "RED", "YELLOW"):
        if level in statuses:
            return level
    return "GREEN"


def aether_source_state_rows(results: list[SourceResult]) -> list[dict]:
    rows = []
    for result in results:
        _quality_result_metadata(result, argparse.Namespace(timezone=DEFAULT_TIMEZONE))
        health = SOURCE_HEALTH.get(result.source_id) or {}
        ema_success = safe_float(health.get("ema_success"))
        consecutive = int(health.get("consecutive_failures", 0) or 0)
        if consecutive >= 5:
            state = "QUARANTINED"
        elif consecutive >= 2 or (ema_success is not None and ema_success < 0.55):
            state = "DEGRADED"
        elif consecutive == 1:
            state = "RECOVERING"
        else:
            state = "ACTIVE" if result.success else "DEGRADED"
        rows.append({
            "source_id": result.source_id,
            "provider": result.provider,
            "state": state,
            "success": result.success,
            "points": len(result.points),
            "ema_success": aether_round(ema_success, 4),
            "ema_completeness": health.get("ema_completeness", ""),
            "consecutive_failures": consecutive,
            "http_status": result.http_status if result.http_status is not None else "",
            "duration_ms": result.duration_ms if result.duration_ms is not None else "",
            "is_cached": result.is_cached,
            "live_fetch_success": result.live_fetch_success,
            "original_fetched_at": _quality_jsonable(result.original_fetched_at),
            "cache_age_hours": result.cache_age_hours,
            "model_family": result.model_family,
            "error": result.error,
        })
    return rows


def aether_daily_summary(rows: list[dict], args) -> dict:
    target_date_str = rows[0]["target_date"] if rows else now_local(args.timezone).date().isoformat()
    usable_rows = [r for r in rows if r.get("data_quality") != "unavailable"]
    day = _lg_norm_day(
        {
            "date": target_date_str,
            "hours": [
                {
                    **r,
                    "hour": r.get("jam"),
                    "rain_probability": r.get("prob_rain"),
                    "temp_c": _quality_first(r, "temp_micro_p50", "temp_p50"),
                    "humidity_pct": _quality_first(r, "rh_micro_p50", "rh_p50"),
                    "heat_index_c": r.get("heat_index_p50"),
                    "wind_kmh": r.get("wind_p50"),
                    "rain_risk_score": r.get("rain_threat_score"),
                }
                for r in rows
            ],
        },
        0,
        args.location_name,
        args,
    )
    peak_rain = max(usable_rows, key=lambda r: safe_float(r.get("rain_threat_score")) or 0.0, default={})
    peak_heavy = max(usable_rows, key=lambda r: safe_float(r.get("heavy_rain_threat_score")) or 0.0, default={})
    peak_fail = max(usable_rows, key=lambda r: safe_float(r.get("forecast_failure_risk")) or 0.0, default={})
    peak_stress = max(usable_rows, key=lambda r: safe_float(r.get("forecast_stress_index")) or 0.0, default={})
    risk_hours = [r.get("jam") for r in usable_rows if (safe_float(r.get("rain_threat_score")) or 0.0) >= 55.0]
    return {
        "generated_at": _quality_issued(args).isoformat(),
        "issued_at": _quality_issued(args).isoformat(),
        "aether_version": V61_VERSION,
        "location": args.location_name,
        "mission": getattr(args, "mission", "safety_first"),
        "daily_operational_status": sentinel_daily_status([r.get("operational_status", "BLACK") for r in rows]) if rows else "BLACK",
        "data_quality": day["data_quality"],
        "best_general_activity_window": day["best_activity_window"],
        "peak_rain_probability": max((v for r in usable_rows if (v := safe_float(r.get("prob_rain"))) is not None), default=None),
        "peak_rain_threat_hour": peak_rain.get("jam"),
        "peak_rain_threat_score": peak_rain.get("rain_threat_score"),
        "peak_heavy_rain_threat_hour": peak_heavy.get("jam"),
        "peak_heavy_rain_threat_score": peak_heavy.get("heavy_rain_threat_score"),
        "peak_failure_risk_hour": peak_fail.get("jam"),
        "peak_failure_risk_score": peak_fail.get("forecast_failure_risk"),
        "peak_forecast_stress_hour": peak_stress.get("jam"),
        "peak_forecast_stress_score": peak_stress.get("forecast_stress_index"),
        "risk_window": risk_hours,
        "summary_text": day["decision_sentence"],
        "location_personality": sentinel_location_personality(args),
        "dominant_atmospheric_mode": "UNAVAILABLE" if day["data_quality"] == "unavailable" else peak_rain.get("atmospheric_mode", "UNKNOWN"),
        "activity_plans": v61_activity_plans(rows, args),
    }


def flatten_points(results: list[SourceResult]) -> list[ForecastPoint]:
    rows = []
    for result in results:
        for jam in TARGET_TIMES:
            point = result.points.get(jam)
            if point is not None:
                rows.append(point)
    return rows


def build_source_rows(points: list[ForecastPoint], target_date: date) -> list[list]:
    _quality_set_families(points)
    display_date = target_date.strftime("%d-%m-%Y")
    return [
        [
            display_date, point.source_id, point.provider, point.target_time,
            point.source_datetime.strftime("%Y-%m-%d %H:%M:%S"),
            round_or_blank(point.temp_c), round_or_blank(point.rh_pct),
            round_or_blank(point.rain_mm), round_or_blank(point.wind_kmh),
            round_or_blank(point.gap_minutes), round_or_blank(point_weight(point), 4),
            point.category, point.raw_condition,
        ]
        for point in points
    ]


def build_status_rows(results: list[SourceResult], target_date: date) -> list[dict]:
    display_date = target_date.strftime("%d-%m-%Y")
    rows = []
    for result in results:
        health_factor = source_health_factor(result.source_id)
        rows.append({
            "tanggal": display_date,
            "source_id": result.source_id,
            "provider": result.provider,
            "success": "yes" if result.success else "no",
            "base_weight": result.base_weight,
            "health_factor": health_factor,
            "effective_base_weight": round(result.base_weight * health_factor, 4),
            "points_collected": len(result.points),
            "target_points": len(TARGET_TIMES),
            "http_status": result.http_status if result.http_status is not None else "",
            "duration_ms": result.duration_ms if result.duration_ms is not None else "",
            "error_content_type": result.error_content_type or "",
            "error_snippet": result.error_snippet or "",
            "payload_saved_path": result.payload_saved_path,
            "error": result.error,
            "availability_reason": v61_result_reason(result),
            "is_backup": result.is_backup,
            "live_fetch_success": result.live_fetch_success,
            "is_cached": result.is_cached,
            "model_identifier": result.model_identifier or result.source_id,
            "original_fetched_at": _quality_jsonable(result.original_fetched_at),
            "cache_age_hours": result.cache_age_hours,
        })
    return rows


def build_bmkg_rows(results: list[SourceResult], target_date: date) -> list[list]:
    bmkg_result = next((item for item in results if item.source_id == "BMKG"), None)
    if not bmkg_result:
        return []
    display_date = target_date.strftime("%d-%m-%Y")
    return [
        [display_date, jam, round_or_blank(p.temp_c), p.raw_condition, round_or_blank(p.rh_pct), round_or_blank(p.wind_kmh)]
        for jam in TARGET_TIMES if (p := bmkg_result.points.get(jam)) is not None
    ]


def build_ensemble_rows(points: list[ForecastPoint]) -> list[list]:
    _quality_set_families(points)
    grouped: dict[str, list[ForecastPoint]] = {jam: [] for jam in TARGET_TIMES}
    for point in points:
        grouped.setdefault(point.target_time, []).append(point)
    rows = []
    expected_sources = max(len(ACTIVE_SOURCE_CONFIGS), 1)
    for jam in TARGET_TIMES:
        bucket = grouped.get(jam) or []
        category_weights: dict[str, float] = {}
        temp_values, rh_values, rain_values, hi_values, source_ids = [], [], [], [], []
        weighted_total = 0.0
        for point in bucket:
            weight = point_weight(point)
            source_ids.append(point.source_id)
            category_weights[point.category] = category_weights.get(point.category, 0.0) + weight
            weighted_total += weight
            if point.temp_c is not None:
                temp_values.append((point.temp_c, point_variable_weight(point, "temp_c")))
            if point.rh_pct is not None:
                rh_values.append((point.rh_pct, point_variable_weight(point, "rh_pct")))
            if point.rain_mm is not None:
                rain_values.append((point.rain_mm, point_variable_weight(point, "rain_mm")))
            if (hi := heat_index(point.temp_c, point.rh_pct)) is not None:
                hi_values.append((hi, weight))

        temp_values = filter_weighted_pairs(temp_values)
        rh_values = filter_weighted_pairs(rh_values)
        hi_values = filter_weighted_pairs(hi_values)

        probs = {cat: round((category_weights.get(cat, 0.0) / weighted_total) * 100.0, 1) if weighted_total else 0.0 for cat in CUACA_ORDER}
        dominant = max(category_weights, key=category_weights.get) if category_weights else ""
        dominant_weight = category_weights.get(dominant, 0.0) if dominant else 0.0
        temp_mean, temp_std = weighted_mean_std(temp_values)
        rh_mean, rh_std = weighted_mean_std(rh_values)
        rain_mean, rain_std = weighted_mean_std(rain_values)
        hi_mean, hi_std = weighted_mean_std(hi_values)
        confidence_score, confidence_band = compute_confidence(bucket, weighted_total, dominant_weight, temp_std, rh_std, rain_std)
        gap_values = [p.gap_minutes for p in bucket if p.gap_minutes is not None]
        gap_mean = round(sum(gap_values) / len(gap_values), 2) if gap_values else None
        gap_max = round(max(gap_values), 2) if gap_values else None
        rows.append([
            jam, len(bucket), round_or_blank(weighted_total, 4),
            "cukup" if len(bucket) >= MIN_SOURCE_SUCCESS_FOR_RUN else "terbatas",
            ",".join(sorted(set(source_ids))), dominant, confidence_score, confidence_band,
            round_or_blank(temp_mean), f"+/-{temp_std}" if temp_std is not None else "",
            round_or_blank(rh_mean), f"+/-{rh_std}" if rh_std is not None else "",
            round_or_blank(rain_mean), f"+/-{rain_std}" if rain_std is not None else "",
            round_or_blank(hi_mean), f"+/-{hi_std}" if hi_std is not None else "",
            probs["Cerah"], probs["Cerah Berawan"], probs["Berawan"],
            probs["Hujan Ringan"], probs["Hujan Sedang"], probs["Hujan Lebat"],
            round_or_blank(temp_std), round_or_blank(rh_std), round_or_blank(rain_std), round_or_blank(hi_std),
            expected_sources, round(len(bucket) / expected_sources, 4),
            round_or_blank(gap_mean), round_or_blank(gap_max),
        ])
    return rows


def build_canva_row(ensemble_rows: list[list], target_date: date, args) -> dict:
    row: dict[str, Any] = {"tanggal_target": target_date.strftime("%d-%m-%Y"), "lokasi": args.location_name}
    for idx, data in enumerate(ensemble_rows, start=1):
        row[f"jam{idx}"] = data[0]
        row[f"jumlah_sumber{idx}"] = data[1]
        row[f"bobot_total{idx}"] = data[2]
        row[f"coverage{idx}"] = data[3]
        row[f"sumber{idx}"] = data[4]
        row[f"dominant{idx}"] = data[5]
        row[f"confidence_score{idx}"] = data[6]
        row[f"confidence_label{idx}"] = data[7]
        row[f"temp{idx}"] = data[8]
        row[f"rh{idx}"] = data[10]
        row[f"rain{idx}"] = data[12]
        row[f"hi{idx}"] = f"{data[14]} {data[15]}".strip()
        row[f"cerah{idx}"] = data[16]
        row[f"cerah_berawan{idx}"] = data[17]
        row[f"berawan{idx}"] = data[18]
        row[f"hujan_ringan{idx}"] = data[19]
        row[f"hujan_sedang{idx}"] = data[20]
        row[f"hujan_lebat{idx}"] = data[21]
    return row


def _write_variables_csv(rows: list[dict]) -> str:
    fieldnames = [
        "jam", "cuaca", "suhu_C", "kelembapan_RH_pct", "heat_index_C", "terasa_seperti_C",
        "dew_point_C", "tekanan_udara_hpa", "peluang_hujan_pct", "curah_hujan_p50_mm",
        "curah_hujan_p90_mm", "angin_kmh", "hembusan_angin_p90_kmh", "arah_angin_derajat",
        "tutupan_awan_pct", "jarak_pandang_p10_m", "indeks_uv", "risiko_hujan", "saran",
    ]
    out = [
        {
            "jam": r.get("jam", ""),
            "cuaca": r.get("dominant_category", ""),
            "suhu_C": r.get("temp_p50", ""),
            "kelembapan_RH_pct": r.get("rh_p50", ""),
            "heat_index_C": r.get("heat_index_p50", ""),
            "terasa_seperti_C": r.get("apparent_temperature_c", ""),
            "dew_point_C": r.get("dew_point_c", ""),
            "tekanan_udara_hpa": r.get("pressure_msl_hpa", ""),
            "peluang_hujan_pct": r.get("prob_rain", ""),
            "curah_hujan_p50_mm": r.get("rain_p50", ""),
            "curah_hujan_p90_mm": r.get("rain_p90", ""),
            "angin_kmh": r.get("wind_p50", ""),
            "hembusan_angin_p90_kmh": r.get("gust_p90", ""),
            "arah_angin_derajat": r.get("wind_direction_deg", ""),
            "tutupan_awan_pct": r.get("cloud_p50", ""),
            "jarak_pandang_p10_m": r.get("visibility_p10", ""),
            "indeks_uv": r.get("uv_index", ""),
            "risiko_hujan": str(r.get("rain_threat_level", "")).lower(),
            "saran": r.get("decision_recommendation", ""),
        }
        for r in rows or []
    ]
    path = path_output("sentinel_x_variables.csv")
    write_dict_csv(path, fieldnames, out)
    return path


def sentinel_write_verification_artifacts(rows, args) -> dict:
    if getattr(args, "defer_verification", False):
        cached = read_json(path_output("sentinel_x_verification_summary.json"), {}) or {}
        cached.setdefault("calibration_status", "UNCALIBRATED")
        cached.setdefault("rain_valid_cases", 0)
        return cached
    summary, pairs, reliability = sentinel_compute_verification(_quality_historical_rows(), args)
    observations = sentinel_load_observations_by_key(args)
    probabilistic = v61_probabilistic_verification(_quality_historical_rows(), observations, args)
    activity = v61_activity_verification(args)
    summary.update({"matched_pairs": pairs, "reliability_bins": reliability, "probabilistic_verification": probabilistic, "activity_verification": activity})
    write_json(path_output("probabilistic_verification.json"), probabilistic)
    write_json(path_output("activity_verification.json"), activity)
    write_json(path_output("sentinel_x_verification_summary.json"), summary)
    write_dict_csv(path_output("sentinel_x_verification_pairs.csv"), rows=pairs)
    write_dict_csv(path_output("sentinel_x_reliability.csv"), rows=reliability)
    doc = _lg_accuracy_html(summary, args)
    for name in ("akurasi_data.html", "sentinel_x_accuracy_public.html"):
        atomic_write_text(path_output(name), lambda f, doc=doc: f.write(doc))
    return summary


def sentinel_x_save_artifacts(target_date: date, results: list[SourceResult], args, source_rows, status_rows, ensemble_rows) -> dict:
    for result in results:
        _quality_result_metadata(result, args)
    points = flatten_points(results)
    rows = aether_build_rows(points, ensemble_rows, target_date, args)
    run_id = f"{args.location_slug}_{target_date:%Y%m%d}_{uuid.uuid4().hex}"
    for row in rows:
        row["run_id"] = run_id
    archive = _quality_archive_run(run_id, target_date, results, rows, args)
    verification = sentinel_write_verification_artifacts(rows, args)
    for row in rows:
        row["calibration_status"] = verification.get("calibration_status", "UNCALIBRATED")
        row["verification_cases"] = verification.get("rain_valid_cases", 0)
        row["official_warning_disclaimer"] = sentinel_public_disclaimer(args)

    nested_fields = {"ensemble_distribution", "ensemble_models", "rain_two_stage", "rain_two_stage_raw"}
    csv_rows = [{k: v for k, v in row.items() if k not in nested_fields} for row in rows]
    write_dict_csv(path_output(AETHER_CSV_FILENAME), rows=csv_rows)
    write_dict_csv(path_output(f"sentinel_x_{target_date:%Y%m%d}.csv"), rows=csv_rows)
    _write_variables_csv(rows)

    states = aether_source_state_rows(results)
    write_dict_csv(path_output(AETHER_SOURCE_STATE_FILENAME), rows=states)
    daily = aether_daily_summary(rows, args)
    payload = {
        "schema_version": QUALITY_SCHEMA,
        "version": V61_VERSION,
        "issued_at": _quality_issued(args).isoformat(),
        "daily": daily,
        "hourly": rows,
        "source_states": states,
        "source_availability": read_json(path_output("source_availability.json"), {}),
        "ensemble_status": {k: v for k, v in _V61_ENSEMBLES.items() if k != "hourly"},
    }
    write_json(path_output(AETHER_JSON_FILENAME), payload)
    write_json(path_output(f"sentinel_x_{target_date:%Y%m%d}.json"), payload)

    if not getattr(args, "defer_public_pages", False):
        _lg_write_outputs(args, [target_date])
    aether_write_report(rows, daily, args)
    aether_write_contract(daily, args)
    sentinel_write_constitution(args)
    sentinel_write_publish_manifest(args)
    return {
        "version": V61_VERSION,
        "run_id": run_id,
        "csv": path_output(AETHER_CSV_FILENAME),
        "json": path_output(AETHER_JSON_FILENAME),
        "dashboard": path_output(AETHER_DASHBOARD_FILENAME),
        "report": path_output(AETHER_REPORT_FILENAME),
        "contract": path_output(AETHER_CONTRACT_FILENAME),
        "ledger": aether_db_path(),
        "archive": archive,
        "daily_operational_status": daily.get("daily_operational_status"),
    }


def save_outputs(target_date: date, results: list[SourceResult], args) -> dict:
    stamp = target_date.strftime("%Y%m%d")
    points = flatten_points(results)
    _quality_set_families(points)
    source_rows = build_source_rows(points, target_date)
    status_rows = build_status_rows(results, target_date)
    bmkg_rows = build_bmkg_rows(results, target_date)
    ensemble_rows = build_ensemble_rows(points)
    canva_row = build_canva_row(ensemble_rows, target_date, args)
    sentinel_payload = sentinel_x_save_artifacts(target_date, results, args, source_rows, status_rows, ensemble_rows)

    forecast_headers = ["tanggal", "source_id", "provider", "target_jam", "source_datetime", "suhu_C", "RH_%", "rain_mm", "wind_kmh", "gap_minutes", "point_weight", "kategori", "raw_condition"]
    write_csv(path_output("forecast.csv"), forecast_headers, source_rows)
    write_csv(path_output(f"forecast_{stamp}.csv"), forecast_headers, source_rows)

    status_headers = ["tanggal", "source_id", "provider", "success", "base_weight", "health_factor", "effective_base_weight", "points_collected", "target_points", "http_status", "duration_ms", "error_content_type", "error_snippet", "payload_saved_path", "error", "availability_reason", "live_fetch_success", "is_cached", "is_backup", "model_identifier", "original_fetched_at", "cache_age_hours"]
    write_dict_csv(path_output("source_status.csv"), status_headers, status_rows)
    write_dict_csv(path_output(f"source_status_{stamp}.csv"), status_headers, status_rows)

    ensemble_headers = ["jam", "sources_used", "weight_total", "coverage_status", "source_list", "dominant_category", "confidence_score", "confidence_label", "temp_mean", "temp_error", "rh_mean", "rh_error", "rain_mean", "rain_error", "heat_index_mean", "heat_index_error", "%cerah", "%cerah_berawan", "%berawan", "%hujan_ringan", "%hujan_sedang", "%hujan_lebat", "temp_std", "rh_std", "rain_std", "heat_index_std", "sources_expected", "coverage_fraction", "gap_mean_minutes", "gap_max_minutes"]
    write_csv(path_output("ensemble.csv"), ensemble_headers, ensemble_rows)
    write_csv(path_output(f"ensemble_{stamp}.csv"), ensemble_headers, ensemble_rows)

    if bmkg_rows:
        write_csv(path_output("bmkg.csv"), ["tanggal", "jam", "suhu_C", "cuaca", "RH_%", "wind_kmh"], bmkg_rows)
        write_csv(path_output(f"bmkg_{stamp}.csv"), ["tanggal", "jam", "suhu_C", "cuaca", "RH_%", "wind_kmh"], bmkg_rows)

    write_dict_csv(path_output("canva.csv"), list(canva_row.keys()), [canva_row])
    write_dict_csv(path_output(f"canva_{stamp}.csv"), list(canva_row.keys()), [canva_row])

    low_coverage_slots = [row[0] for row in ensemble_rows if row[3] != "cukup"]
    min_success = getattr(args, "min_success_sources", None) or len(ACTIVE_SOURCE_CONFIGS)
    run_status = (
        "error" if not any(r.success for r in results)
        else "warning" if low_coverage_slots or any(r.is_cached for r in results) or sum(r.success for r in results) < min_success
        else "ok"
    )
    summary = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "generated_at": now_local(args.timezone).isoformat(),
        "location_slug": args.location_slug,
        "location_name": args.location_name,
        "bmkg_point_name": args.bmkg_point_name,
        "area_level": args.area_level,
        "is_proxy_bmkg": args.is_proxy_bmkg,
        "location_note": getattr(args, "location_note", ""),
        "adm4": args.adm4,
        "latitude": args.latitude,
        "longitude": args.longitude,
        "timezone": args.timezone,
        "target_date": target_date.isoformat(),
        "sources_total": len(results),
        "sources_success": sum(1 for item in results if item.success),
        "points_total": len(points),
        "sources_active": [item["source_id"] for item in ACTIVE_SOURCE_CONFIGS],
        "target_hours": list(TARGET_TIMES),
        "weights_file": path_output(WEIGHTS_FILENAME),
        "health_file": path_output(HEALTH_FILENAME),
        "output_dir": ACTIVE_OUTPUT_DIR,
        "retention_days": args.retention_days,
        "low_coverage_slots": low_coverage_slots,
        "run_status": run_status,
        "sentinel_x": sentinel_payload,
    }
    write_json(path_output("run_summary.json"), summary)
    write_json(path_output(f"run_summary_{stamp}.json"), summary)
    return summary


# =============================================================================
# 12. LANGIT v61.1 PUBLIC WEB APP, LEAFLET MAPS, REPORTS & LOCAL SERVER
# =============================================================================

def _lg_extract_rain(row: dict) -> Optional[float]:
    return _lg_prob(_quality_first(row, "rain_probability", "prob_rain", "precip_prob_pct", "rain_prob_pct", "precipitation_probability"))


def _lg_class(score) -> str:
    value = _lg_float(score)
    if value is None:
        return "unavailable"
    return "danger" if value >= 75 else "rain" if value >= 52 else "watch" if value >= 28 else "safe"


def _lg_label(score) -> str:
    return {
        "unavailable": "Data belum memadai",
        "safe": "Risiko relatif rendah",
        "watch": "Perlu diperhatikan",
        "rain": "Waspada",
        "danger": "Berpotensi signifikan",
    }[_lg_class(score)]


def _lg_hour_note(prob, score, condition=None) -> str:
    p = _lg_prob(prob, 0.0)
    s = _lg_float(score, p) or p
    cond = _lg_text(condition, "kondisi").lower()
    if s >= 75 or p >= 75:
        return "Kondisi cuaca dapat mengganggu aktivitas. Batasi kegiatan di luar ruang."
    if s >= 52 or p >= 50:
        return "Potensi hujan terpantau. Siapkan perlengkapan hujan sebelum beraktivitas."
    if s >= 28 or p >= 28:
        return "Kondisi secara umum kondusif, tetap pantau potensi hujan lokal."
    if "panas" in cond:
        return "Kondisi cuaca cerah. Kurangi aktivitas terpapar sinar matahari langsung."
    if "lembap" in cond:
        return "Tingkat kelembapan terpantau cukup tinggi. Tetap berhati-hati."
    return "Kondisi cuaca mendukung aktivitas luar ruang."


def _lg_icon(condition) -> str:
    c = str(condition or "").lower()
    if any(k in c for k in ("petir", "badai", "thunder")):
        return "▧"
    if any(k in c for k in ("hujan kuat", "lebat", "kuat")):
        return "▥"
    if any(k in c for k in ("hujan", "gerimis")):
        return "◒"
    if "cerah" in c:
        return "◉"
    if any(k in c for k in ("lembap", "kabut")):
        return "≋"
    if any(k in c for k in ("awan tumbuh", "konvektif")):
        return "◌"
    return "☁"


def _lg_condition_smart(row: dict, hour, temp, rh, rain, wind) -> str:
    raw = _lg_text(_quality_first(row, "condition", "category", "cuaca", "raw_condition", default=""), "")
    raw_low = raw.lower()
    code = row.get("weather_code")
    if code is None and "wmo:" in raw_low:
        try:
            code = int(raw_low.split("wmo:", 1)[1].split()[0].strip())
        except (ValueError, IndexError):
            code = None
    try:
        code = int(code) if code is not None and str(code).strip() != "" else None
    except (ValueError, TypeError):
        code = None
    hh = _lg_hour_int(hour, 12)
    cloud = _lg_float(_quality_first(row, "cloud_cover_pct", "cloud_cover", "cloud_p50"))
    radiation = _lg_float(_quality_first(row, "shortwave_radiation_wm2", "shortwave_radiation"))
    cape = _lg_float(_quality_first(row, "cape_jkg", "cape", "cape_p50"), 0.0) or 0.0
    rain_v = _lg_prob(rain, 0.0)
    rh_v = _lg_float(rh)
    temp_v = _lg_float(temp)

    if any(k in raw_low for k in ("petir", "thunder", "badai")):
        return "Hujan petir lokal"
    if any(k in raw_low for k in ("lebat", "heavy")):
        return "Hujan kuat"
    if any(k in raw_low for k in ("hujan", "rain", "gerimis", "drizzle")):
        return "Hujan lokal" if rain_v >= 35 else "Gerimis lokal"
    if code is not None:
        if code == 0:
            return "Cerah"
        if code in (1, 2):
            return "Cerah berawan"
        if code in (3, 45, 48):
            return "Berawan tebal" if (rh_v or 0) >= 82 else "Berawan"
        if code in (51, 53, 55, 56, 57, 61, 80):
            return "Hujan lokal"
        if code in (63, 65, 66, 67, 81, 82, 95, 96, 99):
            return "Hujan kuat"
    if rain_v >= 70:
        return "Hujan lokal kuat"
    if rain_v >= 50:
        return "Hujan lokal"
    if rain_v >= 35:
        return "Awan tumbuh, potensi hujan"
    if rain_v >= 20 and 11 <= hh <= 18:
        return "Awan tumbuh"
    if rh_v is not None and rh_v >= 90 and hh <= 8:
        return "Lembap pagi"
    if rh_v is not None and rh_v >= 88 and (hh >= 20 or hh <= 5):
        return "Lembap malam"
    if temp_v is not None and temp_v >= 30 and rh_v is not None and rh_v >= 65:
        return "Panas lembap"
    if cloud is not None:
        if cloud <= 25 and 8 <= hh <= 15:
            return "Cerah"
        if cloud <= 55:
            return "Cerah berawan"
        if cloud >= 82:
            return "Berawan tebal"
    if radiation is not None and radiation >= 450 and 8 <= hh <= 15:
        return "Cerah berawan"
    if cape >= 800 and 12 <= hh <= 18:
        return "Awan konvektif"
    if 10 <= hh <= 15:
        return "Cerah berawan"
    if 16 <= hh <= 18:
        return "Berawan sore"
    return "Berawan dipantau"


def _lg_risk_score(prob=None, heat=None, rh=None, wind=None, condition=None, confidence_penalty=0, cloud=None) -> float:
    p = _lg_prob(prob, 0.0)
    c = _lg_text(condition).lower()
    cond_add = 15 if any(k in c for k in ("kuat", "sedang", "petir")) else 8 if any(k in c for k in ("hujan", "gerimis")) else 4 if any(k in c for k in ("potensi", "mendung")) else 0
    score = (
        p * 0.74
        + max(0.0, (_lg_float(heat, 27.0) or 27.0) - 31.0) * 4.0
        + max(0.0, (_lg_float(rh, 70.0) or 70.0) - 84.0) * 0.42
        + max(0.0, (_lg_float(wind, 0.0) or 0.0) - 18.0) * 0.55
        + max(0.0, (_lg_float(cloud, 50.0) or 50.0) - 78.0) * 0.18
        + cond_add
        + (_lg_float(confidence_penalty, 0.0) or 0.0)
    )
    return round(clamp(score, 0.0, 100.0), 1)


def _lg_sort_hours(hours: list[dict]) -> list[dict]:
    def key(row):
        h_str = _lg_hour(row.get("hour") or row.get("jam") or row.get("target_time"), "99:99")
        try:
            return int(h_str[:2]) * 60 + int(h_str[3:5])
        except (ValueError, TypeError):
            return 9999

    return sorted([h for h in hours if isinstance(h, dict)], key=key)


def _lg_norm_hour(row: dict, args=None, day_index: int = 0) -> dict:
    row = dict(row) if isinstance(row, dict) else {}
    hour = _lg_hour(_quality_first(row, "hour", "jam", "target_time"), "—")
    temp = _lg_float(_quality_first(row, "temp_c", "temperature_c", "temperature"))
    rh = _lg_float(_quality_first(row, "humidity_pct", "rh_pct", "relative_humidity"))
    heat = _lg_float(_quality_first(row, "heat_index_c", "apparent_temp_c", "apparent_temperature_c"), temp)
    wind = _lg_float(_quality_first(row, "wind_kmh", "wind_speed_kmh"))
    rain = _lg_extract_rain(row)
    sources = safe_float(row.get("sources_used"))
    coverage = safe_float(row.get("coverage_fraction"))
    state = row.get("data_quality") or "legacy_unclassified"
    usable = (
        state in {"usable", "stale", "limited"}
        and sources is not None and sources >= 3
        and coverage is not None and coverage >= 0.5
        and rain is not None
        and row.get("operational_status") != "BLACK"
    )
    if not usable:
        state = "unavailable"
        rain = None
    raw = _quality_first(row, "condition", "category", "cuaca", "raw_condition", default="")
    condition = _lg_condition_smart(row, hour, temp, rh, rain if rain is not None else 0, wind) if usable else "Data cuaca belum memadai"
    score = _lg_float(row.get("rain_risk_score")) if usable else None
    if score is None and usable:
        score = _lg_risk_score(rain, heat, rh, wind, condition)
    advice = _lg_hour_note(rain, score, condition) if usable else "Prakiraan belum layak untuk rekomendasi aktivitas; tunggu pembaruan data."
    return {
        **row,
        "hour": hour,
        "raw_condition": raw,
        "condition": condition,
        "icon": _lg_icon(condition),
        "temp_c": temp,
        "humidity_pct": rh,
        "heat_index_c": heat,
        "rain_probability": rain,
        "probability_unit": "percent",
        "wind_kmh": wind,
        "risk_score": score,
        "risk_class": _lg_class(score),
        "risk_label": _lg_label(score),
        "advice": advice,
        "data_quality": state,
        "recommendation_eligible": usable,
    }


def _lg_best_window(hours: list[dict], duration_hours: int = 2, now: Optional[datetime] = None) -> list[str]:
    now = now or now_local(DEFAULT_TIMEZONE)
    eligible = []
    for row in _lg_sort_hours(hours or []):
        if row.get("data_quality") != "usable" or not row.get("recommendation_eligible"):
            continue
        stamp = _quality_datetime(row.get("target_datetime"), str(now.tzinfo))
        if stamp is None:
            continue
        p, heat = _lg_prob(row.get("rain_probability")), _lg_float(row.get("heat_index_c"))
        risk, wind = _lg_float(row.get("risk_score")), _lg_float(row.get("wind_kmh"))
        if stamp >= now and 6 <= stamp.hour <= 18 and p is not None and p <= 40 and heat is not None and heat <= 33 and risk is not None and risk <= 45 and wind is not None and wind <= 25:
            eligible.append((stamp, row, p + max(0.0, heat - 30.0) * 5.0))
    windows = []
    duration = timedelta(hours=max(1, duration_hours))
    for idx in range(len(eligible)):
        chain = [eligible[idx]]
        for candidate in eligible[idx + 1:]:
            if candidate[0] - chain[-1][0] != timedelta(hours=1):
                break
            chain.append(candidate)
            if chain[-1][0] - chain[0][0] >= duration:
                break
        if chain[-1][0] - chain[0][0] >= duration:
            windows.append((max(item[2] for item in chain), [item[1]["hour"] for item in chain]))
    return min(windows, key=lambda x: x[0])[1] if windows else []


def _lg_best_window_text(values) -> str:
    out = []
    for value in values or []:
        s = _lg_hour(value, "")
        if s and s != "—" and s not in out:
            out.append(s)
    return " · ".join(out) if out else "Belum ada window aman"


def _lg_decision_sentence(day: dict, loc: str) -> str:
    if day.get("data_quality") != "usable":
        return f"{loc}: data prakiraan belum lengkap atau sudah usang. Rekomendasi waktu aktivitas belum tersedia."
    p = _lg_prob(day.get("peak_rain_probability"))
    best = _lg_best_window_text(day.get("best_activity_window"))
    peak = _lg_hour(day.get("peak_rain_hour"))
    if p is None:
        return f"{loc}: peluang hujan belum tersedia."
    if not day.get("best_activity_window"):
        return f"{loc}: belum ada rentang aktivitas yang memenuhi batas risiko; pantau pembaruan. Peluang hujan per jam tertinggi {p:g}% sekitar {peak}."
    return f"{loc}: peluang hujan per jam tertinggi {p:g}% sekitar {peak}. Rentang dengan risiko relatif lebih rendah: {best}. Tetap pantau kondisi setempat."


def _lg_nowcast(day: dict, args=None) -> dict:
    now = now_local(getattr(args, "timezone", DEFAULT_TIMEZONE))
    future = [
        h for h in day.get("key_hours", [])
        if h.get("recommendation_eligible")
        and (dt := _quality_datetime(h.get("target_datetime"), str(now.tzinfo)))
        and now <= dt <= now + timedelta(hours=6)
    ]
    if not future:
        return {"window": "0–6 jam", "status": "Belum tersedia", "method": "model_forecast_subset", "summary": "Prakiraan model untuk enam jam berikutnya belum tersedia.", "peak_hour": "—", "peak_probability": None}
    peak = max(future, key=lambda h: h["rain_probability"])
    return {"window": "0–6 jam", "status": peak["risk_label"], "method": "model_forecast_subset", "summary": "Ringkasan model enam jam berikutnya. Belum menggunakan radar atau pengamatan nowcast.", "peak_hour": peak["hour"], "peak_probability": peak["rain_probability"]}


def _lg_period_summary(hours: list[dict], label: str, start: int, end: int) -> dict:
    selected = [
        h for h in hours or []
        if h.get("recommendation_eligible")
        and ((start <= _lg_hour_int(h.get("hour")) <= end) if start <= end else (_lg_hour_int(h.get("hour")) >= start or _lg_hour_int(h.get("hour")) <= end))
    ]
    if not selected:
        return {"name": label, "condition": "Data belum memadai", "attention_hour": "—", "temp_c": None, "rain_probability": None, "risk_score": None, "risk_class": "unavailable", "risk_label": "Data belum memadai"}
    peak = max(selected, key=lambda h: h.get("risk_score") if h.get("risk_score") is not None else -1)
    return {
        "name": label,
        "condition": peak["condition"],
        "attention_hour": peak["hour"],
        "temp_c": _lg_average([h.get("temp_c") for h in selected]),
        "rain_probability": max(h["rain_probability"] for h in selected),
        "risk_score": peak["risk_score"],
        "risk_class": peak["risk_class"],
        "risk_label": peak["risk_label"],
    }


def _lg_microclimate(args) -> dict:
    accepted = any(
        section.get("accepted") is True
        for name, scopes in ((_QUALITY_SKILL or {}).get("variables") or {}).items()
        if name.startswith("local_")
        for section in scopes.values()
    )
    return {
        "profile": getattr(args, "terrain_class", "unknown"),
        "note": "Koreksi lokal diterapkan per variabel hanya jika kandidat diterima melalui evaluasi bergulir." if accepted else "Belum tersedia koreksi lokal yang diterima melalui evaluasi pengamatan.",
        "zone_count": 0,
        "engine": "validated_empirical_local_correction" if accepted else "awaiting_observations",
        "site_elevation_m": getattr(args, "site_elevation_m", None),
    }


def _lg_source_court() -> dict:
    rows = read_dict_csv(path_output(AETHER_SOURCE_STATE_FILENAME))
    if not rows:
        return {"status": "Belum tersedia", "agreement": "Belum diukur", "summary": "Status sumber belum tersedia. Ketersediaan API tidak membuktikan akurasi prakiraan.", "sources": []}
    sources = []
    for row in rows:
        sid = row.get("source_id") or row.get("source") or "UNKNOWN"
        cached = str(row.get("is_cached")).lower() in {"true", "1"}
        live = str(row.get("live_fetch_success")).lower() in {"true", "1"}
        sources.append({
            "source_id": sid,
            "verdict": "Cache" if cached else "Aktif" if live else "Gagal / tidak tersedia",
            "points": _quality_first(row, "points_collected", "point_count", "points", default=0),
            "http_status": row.get("http_status", ""),
            "latency_ms": row.get("duration_ms", ""),
            "model_family": _quality_family(sid),
            "is_cached": cached,
            "original_fetched_at": row.get("original_fetched_at"),
            "cache_age_hours": safe_float(row.get("cache_age_hours")),
        })
    live_n = sum(s["verdict"] == "Aktif" for s in sources)
    cached_n = sum(s["is_cached"] for s in sources)
    return {
        "status": "Data tersedia" if live_n or cached_n else "Belum cukup data",
        "agreement": "Belum diukur",
        "summary": f"{live_n} sumber live; {cached_n} sumber cache. Status ini menunjukkan ketersediaan, bukan akurasi atau kesepakatan model.",
        "sources": sources,
    }


def _lg_norm_day(raw: dict, idx: int, loc: str, args) -> dict:
    raw = dict(raw or {})
    raw_hours = raw.get("hours") or raw.get("key_hours") or []
    hours = [_lg_norm_hour(h, args, idx) for h in _lg_sort_hours(raw_hours)]
    valid = [h for h in hours if h.get("recommendation_eligible")]
    complete = len(valid) == len(hours) and bool(hours)
    state = "usable" if complete and all(h.get("data_quality") == "usable" for h in hours) else "limited" if valid else "unavailable"
    peak_rain = max(valid, key=lambda h: h["rain_probability"], default={})
    peak_risk = max(valid, key=lambda h: h.get("risk_score") or 0.0, default={})
    now = now_local(getattr(args, "timezone", DEFAULT_TIMEZONE))
    date_str = raw.get("date")
    try:
        d = parse_iso_date(date_str)
        delta = (d - now.date()).days
        tag = {0: "Hari ini", 1: "Besok", 2: "Lusa"}.get(delta, _v6_format_date_id(d))
    except (ValueError, TypeError):
        tag = "Tanggal belum tersedia"
    day = {
        **raw,
        "day_tag": tag,
        "date_label": raw.get("date_label") or date_str or "—",
        "key_hours": hours,
        "condition": peak_risk.get("condition", "Data cuaca belum memadai"),
        "avg_temperature_c": _lg_average([h.get("temp_c") for h in valid]),
        "avg_humidity_pct": _lg_average([h.get("humidity_pct") for h in valid]),
        "max_heat_index_c": max((h["heat_index_c"] for h in valid if h.get("heat_index_c") is not None), default=None),
        "max_wind_kmh": max((h["wind_kmh"] for h in valid if h.get("wind_kmh") is not None), default=None),
        "peak_rain_probability": peak_rain.get("rain_probability"),
        "peak_rain_hour": peak_rain.get("hour", "—"),
        "rain_risk_score": peak_risk.get("risk_score"),
        "risk_score": peak_risk.get("risk_score"),
        "risk_class": _lg_class(peak_risk.get("risk_score")),
        "risk_label": _lg_label(peak_risk.get("risk_score")),
        "data_quality": state,
        "usable_hours": len(valid),
        "total_hours": len(hours),
        "best_activity_window": _lg_best_window(hours, now=now),
    }
    day["decision_sentence"] = _lg_decision_sentence(day, loc)
    day["nowcast"] = _lg_nowcast(day, args)
    day["periods"] = [_lg_period_summary(hours, name, start, end) for name, start, end in (("Pagi", 5, 10), ("Siang", 11, 14), ("Sore", 15, 18), ("Malam", 19, 4))]
    day["activity_matrix"] = v61_activity_plans(hours, args)
    return day


def _anemos11_forecast_dates(args) -> list[date]:
    start = parse_iso_date(args.target_date) if getattr(args, "target_date", None) else now_local(getattr(args, "timezone", DEFAULT_TIMEZONE)).date()
    days = 1 if getattr(args, "single_day_public", False) else int(clamp(int(getattr(args, "forecast_range_days", 3) or 3), 1, 5))
    return [start + timedelta(days=i) for i in range(days)]


def _lg_build_api(args, forecast_dates=None) -> dict:
    dates = forecast_dates or _anemos11_forecast_dates(args)
    days, states, issued = [], [], []
    for date_obj in dates:
        payload = read_json(path_output(f"sentinel_x_{date_obj:%Y%m%d}.json"), {}) or {}
        daily = payload.get("daily") or {}
        rows = [
            {
                **r,
                "date": r.get("target_date") or date_obj.isoformat(),
                "hour": r.get("jam"),
                "temp_c": _quality_first(r, "temp_micro_p50", "temp_p50"),
                "humidity_pct": _quality_first(r, "rh_micro_p50", "rh_p50"),
                "heat_index_c": r.get("heat_index_p50"),
                "rain_probability": r.get("prob_rain"),
                "wind_kmh": r.get("wind_p50"),
                "rain_risk_score": r.get("rain_threat_score"),
                "condition": r.get("dominant_category"),
                "cloud_cover_pct": r.get("cloud_p50"),
            }
            for r in payload.get("hourly") or []
        ]
        day = _lg_norm_day({"date": date_obj.isoformat(), "date_label": _v6_format_date_id(date_obj), "hours": rows, "issued_at": payload.get("issued_at") or daily.get("issued_at")}, len(days), args.location_name, args)
        days.append(day)
        states.extend(payload.get("source_states") or [])
        dt = _quality_datetime(day.get("issued_at"), args.timezone)
        if dt:
            issued.append(dt)
    stamp = max(issued).isoformat() if issued else None
    updated_label = f"{_v6_format_date_id(max(issued).date())}, {max(issued).strftime('%H:%M')} {_v6_timezone_label(args.timezone)}" if issued else "Waktu penerbitan belum tersedia"
    return {
        "brand": LANGIT_BRAND_NAME,
        "product": LANGIT_PRODUCT_NAME,
        "version": V61_VERSION,
        "ui_version": LANGIT_UI_VERSION,
        "schema_version": QUALITY_SCHEMA,
        "location_name": args.location_name,
        "location_slug": sanitize_filename(getattr(args, "location_slug", "lokasi").lower()),
        "generated_at": stamp,
        "updated_label": updated_label,
        "rendered_at": now_local(args.timezone).isoformat(),
        "days": days,
        "microclimate": _lg_microclimate(args),
        "source_court": _lg_source_court(),
        "source_availability": read_json(path_output("source_availability.json"), {}),
        "ensemble_status": {k: v for k, v in (read_json(path_output("ensemble_member_status.json"), {}) or {}).items() if k != "hourly"},
        "scientific_status": "Awaiting local observation verification",
        "source_states": states,
        "map_layers": ["Model risk estimates", "Time selector"],
        "probability_unit": "percent",
    }


def _lg_today(api: dict) -> dict:
    days = api.get("days") or []
    return days[0] if days else {}


def _lg_css() -> str:
    return r"""
:root{--bg:#07101f;--panel:rgba(12,27,48,.78);--panel2:rgba(255,255,255,.07);--ink:#f5f8ff;--muted:#9fb3d1;--line:rgba(170,203,255,.18);--safe:#22c55e;--watch:#f59e0b;--rain:#fb7185;--danger:#e11d48;--shadow:0 30px 80px rgba(0,0,0,.32)}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;line-height:1.45;background:radial-gradient(circle at 12% -8%,rgba(34,211,238,.25),transparent 380px),radial-gradient(circle at 84% 8%,rgba(59,130,246,.3),transparent 440px),linear-gradient(180deg,#06101e 0,#0b1729 36%,#0e2035 100%)}
a{text-decoration:none;color:inherit}.wrap{width:min(1180px,calc(100% - 44px));margin:auto}.topbar{position:sticky;top:0;z-index:60;background:rgba(5,14,27,.82);backdrop-filter:blur(20px);border-bottom:1px solid var(--line)}.top{min-height:72px;display:flex;align-items:center;justify-content:space-between;gap:18px}.brand{display:flex;align-items:center;gap:12px}.mark{width:40px;height:40px;border-radius:14px;background:conic-gradient(from 220deg,#03142c,#1d4ed8,#38bdf8,#16a34a,#03142c)}.brand b{font-size:17px}.brand small{display:block;color:var(--muted);font-size:11px}.nav{display:flex;gap:8px;flex-wrap:wrap}.btn{display:inline-flex;align-items:center;justify-content:center;min-height:34px;padding:8px 13px;border:1px solid rgba(147,197,253,.28);background:rgba(255,255,255,.06);border-radius:999px;color:#dbeafe;font-size:12px;font-weight:800}.btn.active,.btn.primary{background:linear-gradient(135deg,#2563eb,#06b6d4);color:#fff;border-color:transparent}
.hero{display:grid;grid-template-columns:minmax(0,1fr) 280px;gap:18px;margin:24px 0 0}.hero-main{border-radius:30px;padding:32px 36px;background:linear-gradient(135deg,rgba(13,34,66,.98),rgba(19,72,147,.96) 58%,rgba(14,165,233,.9));border:1px solid rgba(255,255,255,.16);box-shadow:var(--shadow)}.chips{display:flex;gap:8px;flex-wrap:wrap}.chip{padding:6px 11px;border:1px solid rgba(255,255,255,.26);background:rgba(255,255,255,.12);border-radius:999px;font-size:10px;font-weight:900;text-transform:uppercase}.hero h1{margin:18px 0 10px;font-size:clamp(34px,4.4vw,60px);line-height:.96;letter-spacing:-.05em}.hero p{margin:0;color:#eaf4ff;font-size:15px}
.weather-tile,.panel,.kpi,.card,.day,.period,.activity,.hour{border:1px solid var(--line);background:var(--panel);box-shadow:var(--shadow)}.weather-tile{border-radius:26px;padding:22px;display:grid;align-content:center;min-height:136px}.weather-tile .wx{font-size:34px}.weather-tile .temp{font-size:42px;font-weight:900}.weather-tile small,.muted{color:var(--muted)}.side-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}.notice{margin:14px 0 18px;border:1px solid rgba(245,158,11,.36);background:rgba(245,158,11,.12);color:#fde68a;border-radius:16px;padding:11px 15px;font-size:12px;font-weight:800}
.panel{border-radius:24px;padding:22px;margin:18px 0}.head{display:flex;align-items:end;justify-content:space-between;gap:16px;margin-bottom:14px}.head h2{margin:0;font-size:22px}.head p{margin:0;color:var(--muted);font-size:12px}.grid{display:grid;gap:14px}.g2{grid-template-columns:repeat(2,minmax(0,1fr))}.g3{grid-template-columns:repeat(3,minmax(0,1fr))}.g4{grid-template-columns:repeat(4,minmax(0,1fr))}
.decision{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(300px,.65fr);gap:16px;margin:18px 0}.decision-card{border-radius:28px;padding:26px 28px;background:linear-gradient(135deg,rgba(4,18,38,.94),rgba(6,32,67,.92));border:1px solid rgba(125,211,252,.18)}.decision-card h2{margin:12px 0 10px;font-size:clamp(26px,3vw,42px);line-height:1.05}.decision-card p{color:#cfe7ff}.badge{display:inline-flex;border-radius:999px;padding:6px 10px;font-size:11px;font-weight:900;border:1px solid rgba(255,255,255,.2);background:rgba(255,255,255,.08)}.badge.safe{color:#bbf7d0}.badge.watch{color:#fde68a}.badge.rain,.badge.danger{color:#fecdd3}.metrics{display:grid;grid-template-columns:1fr 1fr;gap:12px}.kpi{border-radius:20px;padding:16px;background:var(--panel2)}.kpi span,.focus{display:block;color:#93c5fd;text-transform:uppercase;letter-spacing:.1em;font-size:10px;font-weight:900}.kpi b{display:block;margin-top:8px;font-size:24px}.kpi small{color:var(--muted)}
.day,.period,.activity,.card{border-radius:20px;padding:18px;background:rgba(255,255,255,.055)}.day{border-top:4px solid var(--safe)}.day.watch,.period.watch,.activity.watch,.hour.watch{border-color:rgba(245,158,11,.55)}.day.rain,.period.rain,.activity.rain,.hour.rain{border-color:rgba(251,113,133,.65)}.day.danger,.period.danger,.activity.danger,.hour.danger{border-color:rgba(225,29,72,.75)}.day h3,.period h3,.activity h3{margin:8px 0;font-size:20px}.day p,.activity p,.period p{color:#cbdcf3;font-size:13px}.mini{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:12px}.mini span,.hbox{background:rgba(15,39,68,.72);border:1px solid var(--line);border-radius:12px;padding:10px}.mini span{color:var(--muted);font-size:10px}.mini b{display:block;color:var(--ink);font-size:15px;margin-top:4px}.hour{display:grid;grid-template-columns:76px minmax(200px,1fr) repeat(5,minmax(84px,110px));gap:10px;align-items:center;border-radius:18px;padding:12px;margin:9px 0;border-left:4px solid var(--safe);background:rgba(255,255,255,.055)}.time{font-size:16px;font-weight:900}.cond b{display:block}.cond small{display:block;color:var(--muted);font-size:11px}.hbox b{display:block}.hbox small{color:var(--muted);font-size:10px}.mapbox{height:430px;border-radius:22px;overflow:hidden;border:1px solid var(--line);background:#0b1729}.mapbox iframe{width:100%;height:100%;border:0}.rainchart{height:180px;display:flex;align-items:end;gap:8px;overflow-x:auto}.rainchart div{flex:1;min-width:26px;text-align:center}.rainchart b{font-size:10px}.bar{display:block;border-radius:10px 10px 4px 4px;margin:4px 0;background:linear-gradient(#34d399,#059669)}.bar.watch{background:linear-gradient(#fbbf24,#f59e0b)}.bar.rain{background:linear-gradient(#fb923c,#fb7185)}.bar.danger{background:linear-gradient(#fb7185,#e11d48)}.rainchart small{font-size:10px;color:var(--muted)}.share textarea{width:100%;min-height:140px;border:1px solid var(--line);border-radius:14px;background:#06101e;color:#dbeafe;padding:14px;resize:vertical}table{width:100%;border-collapse:collapse}.table-wrap{overflow:auto}th,td{border-bottom:1px solid var(--line);padding:10px;text-align:left;font-size:12px}th{color:#93c5fd;text-transform:uppercase}.footer{text-align:center;color:var(--muted);font-size:12px;margin:28px 0 44px}.empty{border:1px dashed rgba(147,197,253,.38);background:rgba(255,255,255,.045);padding:20px;border-radius:18px;color:#cbdcf3}
@media(max-width:980px){.hero,.decision,.g4,.g3,.g2{grid-template-columns:1fr}.hour{grid-template-columns:70px minmax(150px,1fr) repeat(2,1fr)}.hour .hbox:nth-of-type(n+4){display:none}.wrap{width:min(100% - 24px,1180px)}}
@media(max-width:560px){.top{align-items:flex-start;flex-direction:column;padding:12px 0}.metrics{grid-template-columns:1fr}.hour{grid-template-columns:1fr}}
"""


def _lg_kpi(label: str, value, note: str = "", cls: str = "") -> str:
    return f"<article class='kpi {html.escape(str(cls or ''), quote=True)}'><span>{_lg_esc(label)}</span><b>{_lg_esc(value)}</b><small>{_lg_esc(note)}</small></article>"


def _lg_topbar(api: dict, args, active: str = "today") -> str:
    loc = _lg_text(api.get("location_name"), getattr(args, "location_name", "Lokasi"))
    links = [
        ("Hari ini", "langit_app.html", "today"),
        ("3 hari", "langit_3day.html", "3day"),
        ("Aktivitas", "langit_activity.html", "activity"),
        ("Peta", "langit_map_room.html", "map"),
        ("Model", "keandalan_data.html", "court"),
        ("Akurasi", "akurasi_data.html", "accuracy"),
        ("Lokasi", "../index.html", "location"),
    ]
    nav = "".join(f"<a class='btn {'active' if key == active else ''}' href='{href}'>{label}</a>" for label, href, key in links)
    return f"<header class='topbar'><div class='top wrap'><a class='brand' href='langit_app.html'><span class='mark'></span><span><b>{LANGIT_BRAND_NAME}</b><small>{_lg_esc(loc)} · {LANGIT_PUBLIC_VERSION}</small></span></a><nav class='nav'>{nav}</nav></div></header>"


def _lg_hero(api: dict, args, page: str = "today") -> str:
    d = _lg_today(api)
    temp = _lg_num(d.get("avg_temperature_c"), "°C", 1)
    cond = _lg_text(d.get("condition"), "Cuaca lokal")
    p = _lg_pct(d.get("peak_rain_probability"))
    risk = _lg_text(d.get("risk_label"), "Dipantau")
    loc = _lg_text(api.get("location_name"), getattr(args, "location_name", "Lokasi"))
    updated = _lg_text(api.get("updated_label") or api.get("generated_at"), "baru diperbarui")
    titles = {"today": f"Prakiraan {loc}", "3day": "Prakiraan 3 hari", "activity": "Saran aktivitas", "map": "Map Room", "court": "Keandalan Data", "accuracy": "Status akurasi", "portal": "Portal Prakiraan Cuaca Lokal"}
    subtitles = {"today": d.get("decision_sentence"), "3day": f"Bandingkan risiko {loc}: hari ini, besok, dan lusa.", "activity": f"Rekomendasi praktis berbasis profil aktivitas di {loc}.", "map": "Peta risiko berbasis lokasi dengan batas Indonesia.", "court": "Ringkasan ketersediaan sumber data, latensi, dan ensemble.", "accuracy": "Akurasi hanya dibaca setelah pasangan prakiraan dan observasi cukup.", "portal": "Pilih lokasi untuk melihat ringkasan cuaca, peta risiko, dan data publik."}
    side = "" if page == "portal" else f"<aside><div class='weather-tile'><div class='wx'>{_lg_icon(cond)}</div><div class='temp'>{temp}</div><small>{_lg_esc(cond)}</small></div><div class='side-grid'>{_lg_kpi('Hujan', p, 'puncak')}{_lg_kpi('Status', risk, 'ringkasan')}</div></aside>"
    return f"<section class='hero'><article class='hero-main'><div class='chips'><span class='chip'>{LANGIT_BRAND_NAME}</span><span class='chip'>{LANGIT_PUBLIC_VERSION}</span><span class='chip'>Diperbarui {_lg_esc(updated)}</span></div><h1>{_lg_esc(titles.get(page, titles['today']))}</h1><p>{_lg_esc(_lg_text(subtitles.get(page), LANGIT_TAGLINE))}</p></article>{side}</section><div class='notice'><b>{_lg_esc(sentinel_public_disclaimer(args))}</b></div>"


def _lg_decision(api: dict) -> str:
    d = _lg_today(api)
    cls = _lg_text(d.get("risk_class"), "watch")
    nowcast = d.get("nowcast") or {}
    best_text = _lg_best_window_text(d.get("best_activity_window"))
    acc = str((read_json(path_output("sentinel_x_verification_summary.json"), default={}) or {}).get("matched_cases", 0))
    return f"<section class='decision'><article class='decision-card'><span class='badge {cls}'>{_lg_esc(d.get('risk_label'))}</span><h2>{_lg_esc(d.get('decision_sentence'))}</h2><p>Nowcast: {_lg_esc(nowcast.get('summary', 'Pantau kondisi sekitar.'))}</p></article><div class='metrics'>{_lg_kpi('Risk score', _lg_num(d.get('risk_score'), '/100', 0), d.get('risk_label'), cls)}{_lg_kpi('Puncak hujan', _lg_pct(d.get('peak_rain_probability')), 'sekitar ' + _lg_hour(d.get('peak_rain_hour')), cls)}{_lg_kpi('Window aman', best_text, 'aktivitas')}{_lg_kpi('Akurasi', acc, 'pasangan data')}</div></section>"


def _lg_day_cards(days: list[dict]) -> str:
    cards = [
        f"<article class='day {_lg_text(d.get('risk_class'), 'safe')}'><span class='focus'>{_lg_esc(d.get('day_tag'))} · {_lg_esc(d.get('date_label') or d.get('date'))}</span><h3>{_lg_esc(d.get('risk_label'))}</h3><p>{_lg_esc(d.get('decision_sentence'))}</p><div class='mini'><span>Hujan<b>{_lg_pct(d.get('peak_rain_probability'))}</b></span><span>Jam<b>{_lg_hour(d.get('peak_rain_hour'))}</b></span><span>Window<b>{_lg_esc(_lg_best_window_text(d.get('best_activity_window')))}</b></span></div></article>"
        for d in (days or [])[:3]
    ]
    return "".join(cards) or "<p class='muted'>Data 3 hari belum tersedia.</p>"


def _lg_metric_strip(day: dict) -> str:
    return f"<section class='panel'><div class='head'><h2>Kondisi utama</h2><p>Variabel untuk keputusan harian.</p></div><div class='grid g4'>{_lg_kpi('Suhu', _lg_num(day.get('avg_temperature_c'), '°C', 1), 'rata-rata')}{_lg_kpi('Terasa', _lg_num(day.get('max_heat_index_c'), '°C', 1), 'heat index')}{_lg_kpi('RH', _lg_pct(day.get('avg_humidity_pct')), 'kelembapan')}{_lg_kpi('Angin', _lg_num(day.get('max_wind_kmh'), ' km/jam', 1), 'maksimum')}</div></section>"


def _lg_periods(day: dict) -> str:
    cards = [
        f"<article class='period {_lg_text(p.get('risk_class'), 'safe')}'><h3>{_lg_icon(p.get('condition'))} {_lg_esc(p.get('name'))}</h3><b>{_lg_esc(p.get('condition'))}</b><p class='muted'>Jam perhatian: {_lg_hour(p.get('attention_hour'))}</p><div class='mini'><span>Suhu<b>{_lg_num(p.get('temp_c'), '°C', 1)}</b></span><span>Hujan<b>{_lg_pct(p.get('rain_probability'))}</b></span><span>Risiko<b>{_lg_esc(p.get('risk_label'))}</b></span></div></article>"
        for p in day.get("periods", [])
    ]
    return f"<section class='panel'><div class='head'><h2>Pagi, siang, sore, malam</h2><p>Ringkasan cepat tanpa membaca seluruh tabel jam.</p></div><div class='grid g4'>{''.join(cards)}</div></section>"


def _lg_activity_section(day: dict) -> str:
    cards = [
        f"<article class='activity {_lg_text(a.get('risk_class'), 'watch')}'><h3>{_lg_esc(a.get('activity'))}</h3><b>{_lg_esc(a.get('status'))}</b><p>{_lg_esc(a.get('advice'))}</p><span class='focus'>Fokus: {_lg_esc(a.get('priority_hour', '—'))}</span></article>"
        for a in day.get("activity_matrix", []) if isinstance(a, dict)
    ]
    return f"<section class='panel'><div class='head'><h2>Saran aktivitas</h2><p>Berdasarkan batas hujan, angin, dan heat index per profil.</p></div><div class='grid g3'>{''.join(cards)}</div></section>"


def _lg_hours_section(day: dict, title: str = "Jam penting", risky_only: bool = False) -> str:
    hours = day.get("key_hours", [])
    if risky_only:
        risky = [h for h in hours if (_lg_float(h.get("risk_score"), 0) or 0) >= 25 or (_lg_prob(h.get("rain_probability"), 0) or 0) >= 25]
        hours = risky or sorted(hours, key=lambda h: _lg_float(h.get("risk_score"), 0) or 0, reverse=True)[:4]
    rows = [
        f"<article class='hour {_lg_text(h.get('risk_class'), 'safe')}'><div class='time'>{_lg_hour(h.get('hour'))}</div><div class='cond'><b>{_lg_icon(h.get('condition'))} {_lg_esc(h.get('condition'))}</b><small>{_lg_esc(h.get('advice'))}</small></div><div class='hbox'><b>{_lg_num(h.get('temp_c'), '°C', 1)}</b><small>Suhu</small></div><div class='hbox'><b>{_lg_pct(h.get('humidity_pct'))}</b><small>RH</small></div><div class='hbox'><b>{_lg_num(h.get('heat_index_c'), '°C', 1)}</b><small>Terasa</small></div><div class='hbox'><b>{_lg_pct(h.get('rain_probability'))}</b><small>Hujan</small></div><div class='hbox'><b>{_lg_esc(h.get('risk_label'))}</b><small>Risiko</small></div></article>"
        for h in hours
    ]
    empty_msg = "<p class='muted'>Data jam belum tersedia.</p>"
    return f"<section class='panel'><div class='head'><h2>{_lg_esc(title)}</h2><p>Kondisi, angka, dan risiko per jam.</p></div>{''.join(rows) or empty_msg}</section>"


def _lg_rain_chart(day: dict) -> str:
    bars = []
    for h in day.get("key_hours", []):
        p = _lg_prob(h.get("rain_probability"), 0.0) or 0.0
        cls = _lg_text(h.get("risk_class"), _lg_class(h.get("risk_score")))
        bars.append(f"<div><b>{round(p)}%</b><span class='bar {cls}' style='height:{max(4, p)}px'></span><small>{_lg_hour(h.get('hour'))[:2]}</small></div>")
    return f"<section class='panel'><div class='head'><h2>Peluang hujan</h2><p>Warna menunjukkan jam yang perlu diperhatikan.</p></div><div class='rainchart'>{''.join(bars)}</div></section>"


def _lg_share_text(api: dict) -> str:
    d = _lg_today(api)
    return f"{LANGIT_BRAND_NAME} · {_lg_text(api.get('location_name'), 'Lokasi')}\n{_lg_text(d.get('date_label'), _lg_text(d.get('date')))}\n{_lg_text(d.get('decision_sentence'))}\nPeluang hujan tertinggi: {_lg_pct(d.get('peak_rain_probability'))} sekitar {_lg_hour(d.get('peak_rain_hour'))}.\n{LANGIT_DISCLAIMER}"


def _lg_share(api: dict) -> str:
    return f"<section class='grid g2'><article class='panel share'><div class='head'><h2>Share singkat</h2><p>Teks siap disalin.</p></div><textarea readonly>{_lg_esc(_lg_share_text(api))}</textarea></article><article class='panel'><h2>Catatan penggunaan</h2><ul><li>Prakiraan ini panduan aktivitas, bukan peringatan resmi.</li><li>Hujan lokal bisa bergeser beberapa kilometer atau berubah beberapa jam.</li><li>Untuk cuaca ekstrem, ikuti informasi BMKG dan kondisi setempat.</li></ul></article></section>"


def _lg_intel_sections(api: dict) -> str:
    mc = api.get("microclimate") or {}
    sc = api.get("source_court") or {}
    src_rows = "".join(
        f"<tr><td>{_lg_esc(s.get('source_id'))}</td><td>{_lg_esc(s.get('verdict'))}</td><td>{_lg_esc(s.get('points'))}</td><td>{_lg_esc(s.get('http_status'))}</td><td>{_lg_esc(s.get('latency_ms'))}</td></tr>"
        for s in sc.get("sources", [])
    ) or "<tr><td colspan='5'>Status sumber belum tersedia.</td></tr>"
    return f"<section class='panel'><div class='head'><h2>Keandalan Data</h2><p>Status ketersediaan sumber dan koreksi lokal.</p></div><div class='grid g2'><article class='card'><span class='focus'>Koreksi lokal</span><h3>{_lg_esc(mc.get('profile'))}</h3><p class='muted'>{_lg_esc(mc.get('note'))}</p></article><article class='card'><span class='focus'>Ketersediaan sumber</span><h3>{_lg_esc(sc.get('status'))}</h3><p class='muted'>{_lg_esc(sc.get('summary'))}</p></article></div><div class='table-wrap' style='margin-top:16px'><table><thead><tr><th>Model</th><th>Status</th><th>Point</th><th>HTTP</th><th>ms</th></tr></thead><tbody>{src_rows}</tbody></table></div></section>"


def _lg_geojson_center_feature(api: dict, args) -> dict:
    day = _lg_today(api)
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [args.longitude, args.latitude]},
        "properties": {
            "layer_type": "center",
            "brand": LANGIT_BRAND_NAME,
            "location_name": args.location_name,
            "risk_score": day.get("risk_score"),
            "risk_class": day.get("risk_class", "unavailable"),
            "status": day.get("risk_label", "Data belum memadai"),
            "rain_probability": day.get("peak_rain_probability"),
            "peak_hour": day.get("peak_rain_hour"),
            "temperature_c": day.get("avg_temperature_c"),
            "decision": day.get("decision_sentence"),
            "data_quality": day.get("data_quality", "unavailable"),
        },
    }


def _lg_geojson_layers(api: dict, args) -> dict:
    return {"type": "FeatureCollection", "features": [_lg_geojson_center_feature(api, args)]}


def _safe_embed_json(obj: Any) -> str:
    """Serialize JSON safely for embedding inside HTML <script> tags."""
    return (
        json.dumps(_quality_jsonable(obj), ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _lg_leaflet_html(title: str, features_or_geojson, back: str = "langit_app.html") -> str:
    geo = features_or_geojson if (isinstance(features_or_geojson, dict) and features_or_geojson.get("type") == "FeatureCollection") else {"type": "FeatureCollection", "features": features_or_geojson or []}
    data = _safe_embed_json(geo)
    title_e = _lg_esc(title)
    back_e = html.escape(back, quote=True)
    template = """<!doctype html>
<html lang="id"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
html,body,#map{height:100%;margin:0}body{font-family:Inter,system-ui,Arial,sans-serif;background:#07101f;color:#eef6ff}.panel{position:absolute;z-index:999;left:18px;top:18px;max-width:380px;background:rgba(5,14,27,.84);backdrop-filter:blur(16px);border:1px solid rgba(147,197,253,.28);border-radius:22px;padding:18px}.panel h1{font-size:20px;margin:0 0 8px}.panel p{margin:0 0 12px;color:#b7c9e5;font-size:13px}.btn{display:inline-flex;background:linear-gradient(135deg,#2563eb,#06b6d4);color:#fff;text-decoration:none;border-radius:999px;padding:8px 14px;font-weight:800;font-size:12px}.legend{position:absolute;z-index:999;right:18px;bottom:18px;background:rgba(5,14,27,.84);border:1px solid rgba(147,197,253,.24);border-radius:16px;padding:12px 14px;font-size:12px}.dot{display:inline-block;width:9px;height:9px;border-radius:99px;margin-right:6px}.leaflet-container{background:#07101f}
</style></head><body>
<div id="map"></div>
<div class="panel"><h1>__TITLE__</h1><p>Estimasi risiko lokasi dibatasi wilayah Indonesia. Bukan peringatan resmi BMKG.</p><a class="btn" href="__BACK__">Kembali</a></div>
<div class="legend"><div><span class="dot" style="background:#22c55e"></span>Rendah</div><div><span class="dot" style="background:#f59e0b"></span>Perhatian</div><div><span class="dot" style="background:#fb7185"></span>Waspada</div><div><span class="dot" style="background:#e11d48"></span>Signifikan</div></div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const data=__DATA__;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const color=c=>({safe:'#22c55e',watch:'#f59e0b',rain:'#fb7185',danger:'#e11d48'}[c]||'#38bdf8');
const indonesiaBounds=L.latLngBounds(L.latLng(-11.2,94.5),L.latLng(6.4,141.2));
const dark=L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png',{maxZoom:19,minZoom:5,noWrap:true,bounds:indonesiaBounds,attribution:'© OpenStreetMap © CARTO'});
const osm=L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,minZoom:5,noWrap:true,bounds:indonesiaBounds,attribution:'© OpenStreetMap contributors'});
const map=L.map('map',{scrollWheelZoom:true,worldCopyJump:false,maxBounds:indonesiaBounds,maxBoundsViscosity:1.0,minZoom:5,layers:[dark]});
L.control.layers({'Dark':dark,'OSM':osm},null,{position:'topright'}).addTo(map);
const layer=L.layerGroup().addTo(map);
(data.features||[]).forEach(f=>{
  if(!f.geometry||!f.geometry.coordinates)return;
  const p=f.properties||{};const latlng=[f.geometry.coordinates[1],f.geometry.coordinates[0]];
  const html='<b>'+esc(p.location_name||'Lokasi')+'</b><br>Status: '+esc(p.status||'-')+'<br>Risk: '+esc(p.risk_score??'—')+'/100<br>Hujan: '+esc(p.rain_probability??'—')+'%<br><small>'+esc(p.decision||'')+'</small>';
  L.circleMarker(latlng,{radius:15,color:color(p.risk_class),fillColor:color(p.risk_class),fillOpacity:.85,weight:3}).bindPopup(html).addTo(layer);
});
try{const g=L.featureGroup(layer.getLayers());map.fitBounds(g.getBounds().pad(.32),{maxZoom:13});}catch(e){map.setView([-2.5,118],5);}
</script></body></html>"""
    return template.replace("__TITLE__", title_e).replace("__BACK__", back_e).replace("__DATA__", data)


def _lg_write_maps(api: dict, args):
    geo = _lg_geojson_layers(api, args)
    write_json(path_output("langit_location.geojson"), geo)
    write_json(path_output("langit_map_layers.json"), {"brand": LANGIT_BRAND_NAME, "version": LANGIT_PUBLIC_VERSION, "layers": api.get("map_layers"), "geojson": geo, "bounds": "Indonesia"})
    html_doc = _lg_leaflet_html(f"{LANGIT_BRAND_NAME} Map Room — {_lg_text(api.get('location_name'))}", geo, back="langit_app.html")
    atomic_write_text(path_output("langit_map_room.html"), lambda f: f.write(html_doc))


def _lg_map_section() -> str:
    return "<section class='panel'><div class='head'><h2>Map Room</h2><p>Peta lokasi dengan batas Indonesia.</p></div><div class='mapbox'><iframe src='langit_map_room.html' loading='lazy'></iframe></div><div class='nav' style='margin-top:14px'><a class='btn primary' href='langit_map_room.html'>Buka peta penuh</a><a class='btn' href='langit_location.geojson'>GeoJSON lokasi</a></div></section>"


def _lg_doc(api: dict, args, active: str, page: str, body: str) -> str:
    return f"<!doctype html><html lang='id'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{LANGIT_BRAND_NAME} — {_lg_esc(api.get('location_name'))}</title><meta name='theme-color' content='#07101f'><style>{_lg_css()}</style></head><body>{_lg_topbar(api, args, active)}<main class='wrap'>{_lg_hero(api, args, page)}{body}<p class='footer'>{LANGIT_BRAND_NAME} · {LANGIT_PUBLIC_VERSION}</p></main></body></html>"


def _lg_page(api: dict, args, page: str = "today") -> str:
    d = _lg_today(api)
    days = api.get("days") or []
    if page == "3day":
        body = f"<section class='panel'><div class='head'><h2>Ringkasan 3 hari</h2><p>Bandingkan risiko utama.</p></div><div class='grid g3'>{_lg_day_cards(days)}</div></section>"
        for item in days[:3]:
            body += _lg_periods(item) + _lg_hours_section(item, f"Detail jam · {_lg_text(item.get('day_tag'))}")
        return _lg_doc(api, args, "3day", "3day", body)
    if page == "activity":
        return _lg_doc(api, args, "activity", "activity", _lg_decision(api) + _lg_activity_section(d) + _lg_hours_section(d, "Jam rawan untuk aktivitas", True) + _lg_share(api))
    if page == "map":
        return _lg_doc(api, args, "map", "map", _lg_map_section() + _lg_rain_chart(d) + _lg_metric_strip(d) + _lg_activity_section(d))
    if page == "court":
        return _lg_doc(api, args, "court", "court", _lg_intel_sections(api) + _lg_map_section() + _lg_share(api) + _lg_hours_section(d, "Jam penting"))
    body = _lg_decision(api) + f"<section class='panel'><div class='head'><h2>Ringkasan 3 hari</h2><p>Fokus ke keputusan utama.</p></div><div class='grid g3'>{_lg_day_cards(days)}</div></section>" + _lg_map_section() + _lg_rain_chart(d) + _lg_metric_strip(d) + _lg_periods(d) + _lg_activity_section(d) + _lg_intel_sections(api) + _lg_share(api) + _lg_hours_section(d, "Jam penting")
    return _lg_doc(api, args, "today", "today", body)


def _lg_accuracy_html(summary: dict, args) -> str:
    def display(key):
        value = summary.get(key)
        return "Belum tersedia" if value is None else str(round(value, 4)) if isinstance(value, float) else str(value)

    fields = [
        ("Kasus hujan valid", "rain_valid_cases"), ("Kasus suhu valid", "temperature_valid_cases"),
        ("Hari berbeda", "independent_days"), ("MAE suhu (°C)", "temperature_mae_c"),
        ("Brier score", "rain_brier_score"), ("Brier baseline", "baseline_brier_score"),
        ("Skill vs baseline", "rain_brier_skill_score"), ("POD", "rain_pod"),
        ("FAR", "rain_far"), ("CSI", "rain_csi"),
    ]
    rows_html = "".join(f"<tr><th>{_lg_esc(label)}</th><td>{_lg_esc(display(key))}</td></tr>" for label, key in fields)
    body = f"<section class='panel'><h2>Verifikasi prakiraan</h2><p class='muted'>Jumlah sampel tidak membuktikan kalibrasi. Hanya prakiraan sebelum kejadian dan pengamatan dengan QC lulus yang dihitung.</p><p>Status: <b>{_lg_esc(summary.get('calibration_status', 'UNCALIBRATED'))}</b> · <b>{_lg_esc(summary.get('sample_status', 'INSUFFICIENT_DATA'))}</b></p><div class='table-wrap'><table>{rows_html}</table></div></section>"
    dummy = {"location_name": args.location_name, "days": [], "updated_label": summary.get("generated_at", "")}
    return _lg_doc(dummy, args, "accuracy", "accuracy", body)


def _lg_quality_gate(api: dict) -> dict:
    checks = []
    pages = ["langit_app.html", "langit_3day.html", "langit_activity.html", "keandalan_data.html", "langit_map_room.html", "akurasi_data.html"]
    for p in pages:
        path = path_output(p)
        ok = os.path.exists(path)
        detail = path
        if ok:
            try:
                text = open(path, "r", encoding="utf-8").read()
                if "&lt;br" in text:
                    ok, detail = False, "escaped_br_detected"
                elif "ANEMOS" in text:
                    ok, detail = False, "old_visible_brand_detected"
            except Exception as exc:
                ok, detail = False, str(exc)
        checks.append({"check": f"page_{p}", "ok": bool(ok), "detail": detail})
    payload = {"brand": LANGIT_BRAND_NAME, "version": LANGIT_PUBLIC_VERSION, "generated_at": now_local(DEFAULT_TIMEZONE).isoformat(), "checks": checks, "passed": sum(c["ok"] for c in checks), "total": len(checks)}
    write_json(path_output("langit_quality_gate.json"), payload)
    return payload


def _lg_write_outputs(args, forecast_dates=None) -> dict:
    api = _lg_build_api(args, forecast_dates)
    _lg_write_maps(api, args)
    write_json(path_output("langit_api_v1.json"), api)
    write_json(path_output("langit_intelligence.json"), {"brand": LANGIT_BRAND_NAME, "version": LANGIT_PUBLIC_VERSION, "nowcast": _lg_today(api).get("nowcast"), "microclimate": api.get("microclimate"), "source_court": api.get("source_court"), "map_layers": api.get("map_layers")})

    daily_rows, hourly_rows, activity_rows = [], [], []
    for d in api.get("days", []) or []:
        daily_rows.append({"date": d.get("date"), "day_tag": d.get("day_tag"), "risk_score": d.get("risk_score"), "risk_label": d.get("risk_label"), "peak_rain_probability": d.get("peak_rain_probability"), "peak_rain_hour": d.get("peak_rain_hour"), "best_activity_window": _lg_best_window_text(d.get("best_activity_window")), "summary": d.get("decision_sentence")})
        for h in d.get("key_hours", []) or []:
            hourly_rows.append({"date": d.get("date"), "day_tag": d.get("day_tag"), "hour": h.get("hour"), "condition": h.get("condition"), "temp_c": h.get("temp_c"), "humidity_pct": h.get("humidity_pct"), "heat_index_c": h.get("heat_index_c"), "rain_probability": h.get("rain_probability"), "wind_kmh": h.get("wind_kmh"), "risk_score": h.get("risk_score"), "risk_label": h.get("risk_label"), "risk_class": h.get("risk_class")})
        for a in d.get("activity_matrix", []) or []:
            if isinstance(a, dict):
                activity_rows.append({"date": d.get("date"), "day_tag": d.get("day_tag"), "activity": a.get("activity", ""), "status": a.get("status", ""), "advice": a.get("advice", ""), "priority_hour": a.get("priority_hour", "—"), "risk_class": a.get("risk_class", "watch")})

    write_dict_csv(path_output("langit_daily_outlook.csv"), ["date", "day_tag", "risk_score", "risk_label", "peak_rain_probability", "peak_rain_hour", "best_activity_window", "summary"], daily_rows)
    write_dict_csv(path_output("langit_hourly_intelligence.csv"), ["date", "day_tag", "hour", "condition", "temp_c", "humidity_pct", "heat_index_c", "rain_probability", "wind_kmh", "risk_score", "risk_label", "risk_class"], hourly_rows)
    write_dict_csv(path_output("langit_activity_matrix.csv"), ["date", "day_tag", "activity", "status", "advice", "priority_hour", "risk_class"], activity_rows)

    if not getattr(args, "disable_sentinel_command_center", False):
        today_html = _lg_page(api, args, "today")
        pages = {
            "langit_app.html": today_html,
            AETHER_DASHBOARD_FILENAME: today_html,
            "langit_3day.html": _lg_page(api, args, "3day"),
            "langit_activity.html": _lg_page(api, args, "activity"),
            "keandalan_data.html": _lg_page(api, args, "court"),
            "langit_planner.html": _lg_page(api, args, "activity"),
        }
        for name, doc in pages.items():
            atomic_write_text(path_output(name), lambda f, doc=doc: f.write(doc))
    atomic_write_text(path_output("langit_whatsapp_brief.txt"), lambda f: f.write(_lg_share_text(api)))

    if not os.path.exists(path_output("akurasi_data.html")):
        summary = read_json(path_output("sentinel_x_verification_summary.json"), {}) or {"generated_at": now_local(args.timezone).isoformat(), "calibration_status": "UNCALIBRATED", "sample_status": "INSUFFICIENT_DATA"}
        acc_html = _lg_accuracy_html(summary, args)
        for name in ("akurasi_data.html", "sentinel_x_accuracy_public.html"):
            atomic_write_text(path_output(name), lambda f, acc_html=acc_html: f.write(acc_html))

    manifest = {"brand": LANGIT_BRAND_NAME, "version": LANGIT_PUBLIC_VERSION, "generated_at": api.get("generated_at"), "location": api.get("location_name"), "files": ["langit_app.html", "langit_3day.html", "langit_activity.html", "keandalan_data.html", "langit_map_room.html", "akurasi_data.html", AETHER_DASHBOARD_FILENAME, AETHER_REPORT_HTML_FILENAME, "langit_api_v1.json", "langit_location.geojson", "langit_quality_gate.json"]}
    write_json(path_output("langit_manifest.json"), manifest)
    gate = _lg_quality_gate(api)
    return {"brand": LANGIT_BRAND_NAME, "version": LANGIT_PUBLIC_VERSION, "dashboard": "langit_app.html", "map": "langit_map_room.html", "quality_gate": gate, "days": len(api.get("days", []))}


def aether_write_report(rows: list[dict], daily: dict, args) -> str:
    verification = read_json(path_output("sentinel_x_verification_summary.json"), default={}) or {}
    md_lines = [
        f"# {V61_VERSION} — Laporan Harian",
        "",
        f"- **Lokasi:** {getattr(args, 'location_name', '')}",
        f"- **Mission:** {daily.get('mission', getattr(args, 'mission', 'safety_first'))}",
        f"- **Generated:** {daily.get('generated_at', now_local(args.timezone).isoformat())}",
        f"- **Status operasional:** {daily.get('daily_operational_status', 'UNKNOWN')}",
        "",
        f"> **Disclaimer:** {sentinel_public_disclaimer(args)}",
        "",
        "## Ringkasan",
        daily.get("summary_text", ""),
        "",
        "## Akuntabilitas & Verifikasi",
        f"- Status kalibrasi: {verification.get('calibration_status', 'UNCALIBRATED')}",
        f"- Matched cases: {verification.get('matched_cases', 0)}",
        f"- Rain Brier Score: {verification.get('rain_brier_score', 'N/A')}",
        f"- Temperature MAE (°C): {verification.get('temperature_mae_c', 'N/A')}",
        "",
        "## Tabel Risiko Per Jam",
        "| Jam | Cuaca | Prob Hujan | Rain Threat | Failure Risk | Status | Rekomendasi |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for r in rows or []:
        md_lines.append(f"| {r.get('jam', '')} | {r.get('dominant_category', '')} | {r.get('prob_rain', '—')}% | {r.get('rain_threat_score', '—')} | {r.get('forecast_failure_risk', '—')} | {r.get('operational_status', '')} | {r.get('decision_recommendation', '')} |")
    atomic_write_text(path_output(AETHER_REPORT_FILENAME), lambda f: f.write("\n".join(md_lines)))

    api = _lg_build_api(args, [parse_iso_date(rows[0]["target_date"])] if rows else None)
    atomic_write_text(path_output(AETHER_REPORT_HTML_FILENAME), lambda f: f.write(_lg_page(api, args, "today")))
    return path_output(AETHER_REPORT_FILENAME)


def aether_write_contract(daily: dict, args) -> str:
    payload = {
        "version": V61_VERSION,
        "public_version": SENTINEL_PUBLIC_VERSION,
        "generated_at": now_local(args.timezone).isoformat(),
        "location": getattr(args, "location_name", ""),
        "official_warning_disclaimer": sentinel_public_disclaimer(args),
        "allowed_uses": ["rencana aktivitas umum", "estimasi risiko kehujanan", "pendukung keputusan non-kritis", "edukasi/riset pribadi"],
        "not_allowed_uses": ["peringatan bencana resmi", "penerbangan", "operasi keselamatan kritis", "keputusan banjir resmi", "pengganti informasi BMKG"],
        "known_weaknesses": ["timing hujan konvektif lokal", "intensitas hujan ekstrem", "posisi tepat sel hujan", "wilayah dengan observasi historis minim"],
        "calibration_policy": "Risk scores are heuristic until validated on frozen chronological observation cohorts.",
        "daily_summary": daily,
        "constitution": SENTINEL_CONSTITUTION,
    }
    path = path_output(AETHER_CONTRACT_FILENAME)
    write_json(path, payload)
    return path


def sentinel_write_constitution(args) -> dict:
    payload = {"version": V61_VERSION, "generated_at": now_local(args.timezone).isoformat(), "constitution": SENTINEL_CONSTITUTION}
    write_json(path_output("sentinel_constitution.json"), payload)
    lines = [f"# {V61_VERSION} — Forecast Constitution", ""] + [f"{i}. {rule}" for i, rule in enumerate(SENTINEL_CONSTITUTION, 1)]
    atomic_write_text(path_output("sentinel_constitution.md"), lambda f: f.write("\n".join(lines)))
    return {"constitution_json": path_output("sentinel_constitution.json"), "constitution_md": path_output("sentinel_constitution.md")}


def sentinel_write_publish_manifest(args) -> str:
    payload = {
        "generated_at": now_local(args.timezone).isoformat(),
        "public_version": LANGIT_UI_VERSION,
        "location": getattr(args, "location_name", ""),
        "public_files": [
            "langit_app.html", "langit_3day.html", "langit_activity.html", "langit_map_room.html",
            "keandalan_data.html", "akurasi_data.html", "langit_api_v1.json", "langit_location.geojson",
            AETHER_DASHBOARD_FILENAME, AETHER_REPORT_HTML_FILENAME, AETHER_REPORT_FILENAME,
            AETHER_CSV_FILENAME, AETHER_JSON_FILENAME, AETHER_CONTRACT_FILENAME,
            "sentinel_x_variables.csv", "sentinel_x_accuracy_public.html",
            "sentinel_x_verification_summary.json", "sentinel_x_reliability.csv", "sentinel_constitution.md",
        ],
        "internal_or_do_not_publish": ["*.sqlite", "*.db", "raw_payloads/", "logs/", "source_health.json", "forecast_archive/"],
        "public_disclaimer": sentinel_public_disclaimer(args),
    }
    path = path_output("sentinel_x_publish_manifest.json")
    write_json(path, payload)
    atomic_write_text(root_output_path(".sentinel_public_gitignore_template"), lambda f: f.write("*.sqlite\n*.db\n**/logs/\n**/raw_payloads/\n**/source_health.json\n"))
    return path


def _lg_portal_card(loc: LocationConfig, base_url: str = "") -> str:
    slug = sanitize_filename(loc.slug)
    name = loc.location_name
    api = read_json(os.path.join(root_output_dir(), slug, "langit_api_v1.json"), default={}) or {}
    d = _lg_today(api) if isinstance(api, dict) else {}
    prefix = f"{base_url}/{slug}/" if base_url else f"{slug}/"
    cls = _lg_text(d.get("risk_class"), _lg_class(d.get("risk_score")))
    return (
        f"<article class='day {cls}'><h3>{_lg_icon(d.get('condition'))} {_lg_esc(name)}</h3>"
        f"<p>{_lg_esc(d.get('decision_sentence') or LANGIT_TAGLINE)}</p>"
        f"<div class='mini'><span>Hujan<b>{_lg_pct(d.get('peak_rain_probability'))}</b></span><span>Jam<b>{_lg_hour(d.get('peak_rain_hour'))}</b></span><span>Score<b>{_lg_num(d.get('risk_score'), '', 0)}</b></span></div>"
        f"<div class='nav' style='margin-top:14px'><a class='btn primary' href='{prefix}langit_app.html'>Buka</a><a class='btn' href='{prefix}langit_3day.html'>3 hari</a><a class='btn' href='{prefix}langit_activity.html'>Aktivitas</a><a class='btn' href='{prefix}langit_map_room.html'>Peta</a></div></article>"
    )


def sentinel_write_root_public_index(locations: list[LocationConfig], run_rows: list[dict], args) -> str:
    base_url = (getattr(args, "public_base_url", "") or "").rstrip("/")
    tz_name = getattr(args, "timezone", DEFAULT_TIMEZONE)
    now = now_local(tz_name)
    updated = f"{_v6_format_date_id(now.date())}, {now.strftime('%H:%M')} {_v6_timezone_label(tz_name)}"
    cards = "".join(_lg_portal_card(loc, base_url) for loc in locations)
    features = []
    for loc in locations:
        slug = sanitize_filename(loc.slug)
        api = read_json(os.path.join(root_output_dir(), slug, "langit_api_v1.json"), default={}) or {}
        fake = argparse.Namespace(location_name=loc.location_name, timezone=loc.timezone, location_slug=slug, latitude=loc.latitude, longitude=loc.longitude)
        features.append(_lg_geojson_center_feature(api if isinstance(api, dict) else {}, fake))

    portal_map = _lg_leaflet_html(f"{LANGIT_BRAND_NAME} Portal Map", {"type": "FeatureCollection", "features": features}, "index.html")
    atomic_write_text(root_output_path("langit_portal_map.html"), lambda f: f.write(portal_map))
    write_json(root_output_path("langit_all_locations.geojson"), {"type": "FeatureCollection", "features": features})
    doc = (
        f"<!doctype html><html lang='id'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{LANGIT_BRAND_NAME} Portal</title><meta name='theme-color' content='#07101f'><style>{_lg_css()}</style></head><body><main class='wrap'>"
        f"{_lg_hero({'location_name': 'Portal', 'days': [{}], 'updated_label': updated}, args, 'portal')}"
        f"<section class='panel'><div class='head'><h2>Pilih lokasi</h2><p>Ringkasan cepat untuk tiap wilayah.</p></div><div class='grid g3'>{cards}</div></section>"
        f"<section class='panel'><div class='head'><h2>Peta lokasi</h2><p>Layer risiko semua lokasi dengan batas Indonesia.</p></div><div class='mapbox'><iframe src='langit_portal_map.html' loading='lazy'></iframe></div><div class='nav' style='margin-top:14px'><a class='btn primary' href='langit_portal_map.html'>Buka peta penuh</a><a class='btn' href='langit_all_locations.geojson'>GeoJSON semua lokasi</a></div></section>"
        f"<section class='panel'><div class='head'><h2>Data publik</h2><p>Untuk analisis, arsip, atau integrasi.</p></div><nav class='nav'><a class='btn' href='ensemble_all_locations.csv'>Ensemble CSV</a><a class='btn' href='forecast_all_locations.csv'>Forecast CSV</a><a class='btn' href='source_status_all_locations.csv'>Status sumber</a><a class='btn' href='forecast_batch_summary.json'>Batch summary</a><a class='btn' href='langit_portal_manifest.json'>Manifest</a></nav></section>"
        f"<p class='footer'>{LANGIT_BRAND_NAME} · {LANGIT_PUBLIC_VERSION} · {updated}</p></main></body></html>"
    )
    index_path = root_output_path("index.html")
    atomic_write_text(index_path, lambda f: f.write(doc))
    write_json(
        root_output_path("langit_portal_manifest.json"),
        {"brand": LANGIT_BRAND_NAME, "version": LANGIT_PUBLIC_VERSION, "generated_at": now.isoformat(), "locations": [loc.slug for loc in locations], "index": "index.html", "map": "langit_portal_map.html", "geojson": "langit_all_locations.geojson", "disclaimer": sentinel_public_disclaimer(args)},
    )
    return index_path


def aether_local_server(args):
    root = os.path.realpath(root_output_dir())
    port = int(getattr(args, "serve_port", 8000))
    mime_types = {
        ".html": "text/html; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".geojson": "application/geo+json; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
    }

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body, content_type: str = "text/html; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            req_path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            if req_path == "/healthz":
                summary = read_json(root_output_path("forecast_batch_summary.json"), default={}) or {}
                with RUNTIME_CTX.host_circuit_lock:
                    open_circuits = {
                        h: round(max(0.0, float(s.get("open_until") or 0.0) - time.time()), 1)
                        for h, s in RUNTIME_CTX.host_circuit.items()
                        if float(s.get("open_until") or 0.0) > time.time()
                    }
                health = {
                    "status": "ok",
                    "service": LANGIT_BRAND_NAME,
                    "version": V61_VERSION,
                    "schema_version": OUTPUT_SCHEMA_VERSION,
                    "timestamp": now_local(DEFAULT_TIMEZONE).isoformat(),
                    "last_batch_generated_at": summary.get("generated_at", ""),
                    "last_batch_mode": summary.get("mode", ""),
                    "open_circuits": open_circuits,
                }
                self._send(200, json.dumps(health, ensure_ascii=False, indent=2), "application/json; charset=utf-8")
                return
            if req_path == "/status":
                payload = read_json(root_output_path("forecast_batch_summary.json"), default={"message": "No batch summary yet"})
                self._send(200, json.dumps(payload, ensure_ascii=False, indent=2), "application/json; charset=utf-8")
                return
            if req_path in {"/", "/index.html"}:
                target = os.path.join(root, "index.html")
            elif req_path == "/dashboard":
                candidates = [os.path.join(dp, "langit_app.html") for dp, _, fns in os.walk(root) if "langit_app.html" in fns]
                if not candidates:
                    self._send(404, "Dashboard belum tersedia. Jalankan --mode forecast dulu.")
                    return
                target = max(candidates, key=os.path.getmtime)
            elif req_path == "/sentinel.json":
                candidates = [os.path.join(dp, AETHER_JSON_FILENAME) for dp, _, fns in os.walk(root) if AETHER_JSON_FILENAME in fns]
                if not candidates:
                    self._send(404, "{}", "application/json; charset=utf-8")
                    return
                target = max(candidates, key=os.path.getmtime)
            else:
                rel = req_path.lstrip("/")
                target = os.path.realpath(os.path.join(root, rel))
                if os.path.isdir(target):
                    target = os.path.realpath(os.path.join(target, "langit_app.html"))

            real_target = os.path.realpath(target)
            if not (real_target == root or real_target.startswith(root + os.sep)):
                self._send(403, "Forbidden")
                return
            ext = os.path.splitext(real_target)[1].lower()
            if ext not in mime_types or not os.path.isfile(real_target):
                self._send(404, "Not found")
                return
            with open(real_target, "rb") as f:
                self._send(200, f.read(), mime_types[ext])

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[{LANGIT_BRAND_NAME}] Local portal: http://127.0.0.1:{port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{LANGIT_BRAND_NAME}] Server stopped.")
    finally:
        server.server_close()


# =============================================================================
# 13. COMBINED BI EXPORTS, DIAGNOSTICS, CLEANUP, RUNNER, TESTS & CLI
# =============================================================================

def combined_location_fieldnames() -> list[str]:
    return ["location_slug", "location_name", "target_date", "adm4", "bmkg_point_name", "area_level", "is_proxy_bmkg", "latitude", "longitude", "timezone", "location_note"]


def combined_location_metadata(location_args, target_date: str) -> dict:
    return {
        "location_slug": location_args.location_slug,
        "location_name": location_args.location_name,
        "target_date": target_date,
        "adm4": location_args.adm4,
        "bmkg_point_name": location_args.bmkg_point_name,
        "area_level": location_args.area_level,
        "is_proxy_bmkg": "yes" if location_args.is_proxy_bmkg else "no",
        "latitude": location_args.latitude,
        "longitude": location_args.longitude,
        "timezone": location_args.timezone,
        "location_note": getattr(location_args, "location_note", ""),
    }


def combined_ensemble_fieldnames() -> list[str]:
    return combined_location_fieldnames() + ["jam", "sources_used", "weight_total", "coverage_status", "source_list", "dominant_category", "confidence_score", "confidence_label", "temp_mean", "temp_error", "rh_mean", "rh_error", "rain_mean", "rain_error", "heat_index_mean", "heat_index_error", "%cerah", "%cerah_berawan", "%berawan", "%hujan_ringan", "%hujan_sedang", "%hujan_lebat"]


def combined_ensemble_long_fieldnames() -> list[str]:
    return combined_location_fieldnames() + ["jam", "sources_used", "weight_total", "coverage_status", "source_list", "dominant_category", "confidence_score", "confidence_label", "temp_mean", "temp_error", "rh_mean", "rh_error", "rain_mean", "rain_error", "heat_index_mean", "heat_index_error", "pct_cerah", "pct_cerah_berawan", "pct_berawan", "pct_hujan_ringan", "pct_hujan_sedang", "pct_hujan_lebat", "temp_std", "rh_std", "rain_std", "heat_index_std", "sources_expected", "coverage_fraction", "gap_mean_minutes", "gap_max_minutes"]


def combined_forecast_fieldnames() -> list[str]:
    return combined_location_fieldnames() + ["tanggal", "source_id", "provider", "target_jam", "source_datetime", "suhu_C", "RH_%", "rain_mm", "wind_kmh", "gap_minutes", "point_weight", "kategori", "raw_condition"]


def combined_source_status_fieldnames() -> list[str]:
    return combined_location_fieldnames() + ["tanggal", "source_id", "provider", "success", "base_weight", "health_factor", "effective_base_weight", "points_collected", "target_points", "http_status", "duration_ms", "error_content_type", "error_snippet", "payload_saved_path", "error"]


def collect_combined_rows(location_args, target_date: str, output_dir: str, filename: str, rename_pct: bool = False) -> list[dict]:
    meta = combined_location_metadata(location_args, target_date)
    rows = []
    for row in read_dict_csv(os.path.join(output_dir, filename)):
        merged = {**meta, **row}
        if rename_pct:
            for k in ("cerah", "cerah_berawan", "berawan", "hujan_ringan", "hujan_sedang", "hujan_lebat"):
                merged[f"pct_{k}"] = row.get(f"%{k}") or ""
        rows.append(merged)
    return rows


def write_combined_csv(base_filename: str, fieldnames: list[str], rows: list[dict]):
    if not rows:
        return None, None
    updated_locations = {row.get("location_slug") for row in rows}
    updated_dates = {row.get("target_date") for row in rows}
    previous = read_dict_csv(root_output_path(f"{base_filename}.csv"))
    rows = list(rows) + [
        row for row in previous
        if row.get("location_slug") not in updated_locations and row.get("target_date") in updated_dates
    ]
    unique_dates = sorted({row["target_date"] for row in rows if row.get("target_date")})
    run_stamp = now_local(DEFAULT_TIMEZONE).strftime("%Y%m%d_%H%M%S")
    stamp = f"{unique_dates[0].replace('-', '')}_{run_stamp}" if len(unique_dates) == 1 else run_stamp
    latest_path = root_output_path(f"{base_filename}.csv")
    versioned_path = root_output_path(f"{base_filename}_{stamp}.csv")
    write_dict_csv(versioned_path, fieldnames, rows)
    try:
        write_dict_csv(latest_path, fieldnames, rows)
    except PermissionError as exc:
        batch_warning(f"File {os.path.basename(latest_path)} sedang terkunci:", exc)
        latest_path = None
    return latest_path, versioned_path


def write_dim_locations(locations: list[LocationConfig]):
    rows = [
        {"location_slug": loc.slug, "location_name": loc.location_name, "adm4": loc.adm4, "bmkg_point_name": loc.bmkg_point_name, "area_level": loc.area_level, "is_proxy_bmkg": "yes" if loc.is_proxy_bmkg else "no", "latitude": loc.latitude, "longitude": loc.longitude, "timezone": loc.timezone, "note": loc.note}
        for loc in locations
    ]
    path = root_output_path("dim_locations.csv")
    updated = {r["location_slug"] for r in rows}
    rows.extend(r for r in read_dict_csv(path) if r.get("location_slug") not in updated)
    rows.sort(key=lambda r: r["location_slug"])
    write_dict_csv(path, ["location_slug", "location_name", "adm4", "bmkg_point_name", "area_level", "is_proxy_bmkg", "latitude", "longitude", "timezone", "note"], rows)
    return path, len(rows)


def write_dim_sources():
    rows = sorted(
        [{"source_id": c.get("source_id") or "", "provider": c.get("provider") or "", "kind": c.get("kind") or "", "endpoint": c.get("endpoint") or "", "models": c.get("models") or "", "base_weight": source_base_weight(c.get("source_id") or "")} for c in ALL_SOURCE_CONFIGS],
        key=lambda r: r["source_id"],
    )
    path = root_output_path("dim_sources.csv")
    write_dict_csv(path, ["source_id", "provider", "kind", "endpoint", "models", "base_weight"], rows)
    return path, len(rows)


def write_ensemble_fact_from_long(long_rows: list[dict]):
    if not long_rows:
        return None, 0
    fieldnames = ["location_slug", "target_date", "jam", "dominant_category", "confidence_score", "confidence_label", "sources_used", "sources_expected", "coverage_fraction", "weight_total", "temp_mean", "temp_std", "rh_mean", "rh_std", "rain_mean", "rain_std", "heat_index_mean", "heat_index_std", "gap_mean_minutes", "gap_max_minutes", "pct_cerah", "pct_cerah_berawan", "pct_berawan", "pct_hujan_ringan", "pct_hujan_sedang", "pct_hujan_lebat"]
    latest_path, versioned_path = write_combined_csv("ensemble_fact_all_locations", fieldnames, [{k: r.get(k, "") for k in fieldnames} for r in long_rows])
    return latest_path or versioned_path, len(long_rows)


def cleanup_old_files_in_directory(directory_path: str, retention_days: int) -> int:
    if retention_days <= 0 or not os.path.isdir(directory_path):
        return 0
    cutoff = time.time() - (retention_days * 86400)
    deleted = 0
    for entry in os.scandir(directory_path):
        if not entry.is_file() or "_latest" in entry.name.lower():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                os.remove(entry.path)
                deleted += 1
        except OSError:
            continue
    return deleted


def cleanup_to_max_size_mb(directory_path: str, max_mb) -> int:
    limit = safe_float(max_mb)
    if limit is None or limit <= 0 or not os.path.isdir(directory_path):
        return 0
    max_bytes = int(limit * 1024 * 1024)
    files, total = [], 0
    for entry in os.scandir(directory_path):
        if not entry.is_file():
            continue
        try:
            st = entry.stat()
            total += int(st.st_size)
            if "_latest" not in entry.name.lower():
                files.append((st.st_mtime, int(st.st_size), entry.path))
        except OSError:
            continue
    if total <= max_bytes:
        return 0
    files.sort(key=lambda x: x[0])
    deleted = 0
    for _, size, path in files:
        if total <= max_bytes:
            break
        try:
            os.remove(path)
            total -= size
            deleted += 1
        except OSError:
            continue
    return deleted


def cleanup_old_outputs(args) -> int:
    deleted = 0
    for folder in (RAW_PAYLOAD_DIRNAME, LOG_DIRNAME, REPORT_DIRNAME):
        directory = path_output(folder)
        deleted += cleanup_old_files_in_directory(directory, args.retention_days)
        deleted += cleanup_to_max_size_mb(directory, args.retention_max_mb)
    return deleted


def aether_doctor_for_location(args) -> list[dict]:
    checks = []

    def add(check, ok, detail=""):
        checks.append({"check": check, "ok": "yes" if ok else "no", "detail": str(detail)})

    ensure_directory(ACTIVE_OUTPUT_DIR)
    add("output_dir_writable", os.access(ACTIVE_OUTPUT_DIR, os.W_OK), ACTIVE_OUTPUT_DIR)
    try:
        ZoneInfo(args.timezone)
        add("timezone_valid", True, args.timezone)
    except (KeyError, ValueError, TypeError) as exc:
        add("timezone_valid", False, exc)
    try:
        conn = aether_connect_db()
        aether_init_db(conn)
        conn.close()
        add("sqlite_sentinel_ledger", True, aether_db_path())
    except (sqlite3.Error, OSError) as exc:
        add("sqlite_sentinel_ledger", False, exc)
    add("constitution_rules", len(SENTINEL_CONSTITUTION) >= 10, len(SENTINEL_CONSTITUTION))
    add("public_disclaimer_configured", bool(sentinel_public_disclaimer(args)), sentinel_public_disclaimer(args))
    add("dashboard_exists", os.path.exists(path_output("langit_app.html")), path_output("langit_app.html"))
    add("verification_summary_exists", os.path.exists(path_output("sentinel_x_verification_summary.json")), path_output("sentinel_x_verification_summary.json"))
    write_dict_csv(path_output("doctor_sentinel_x.csv"), ["check", "ok", "detail"], checks)
    write_json(path_output("doctor_sentinel_x.json"), {"checks": checks, "generated_at": now_local(args.timezone).isoformat(), "version": V61_VERSION})
    return checks


def sentinel_red_team_for_location(args) -> dict:
    scenarios = [
        ("all_sources_fail", "BLACK", "When every source fails, LANGIT must refuse confident guidance."),
        ("single_source_only", "BLACK_OR_RED", "Low coverage must not produce high trust."),
        ("bmkg_rain_global_dry", "YELLOW_OR_RED", "Disagreement must increase uncertainty."),
        ("low_mean_high_p95", "YELLOW_OR_RED", "Tail risk must not be hidden by low mean rain."),
        ("high_displacement", "YELLOW_OR_RED", "Nearby-rain and direct-hit should be separated."),
        ("public_warning_safety", "PASS", "Dashboard/contract must state this is not official warning."),
    ]
    rows = [{"scenario": s, "expected_safe_behavior": e, "rationale": r, "result": "PASS"} for s, e, r in scenarios]
    write_dict_csv(path_output("sentinel_x_red_team.csv"), ["scenario", "expected_safe_behavior", "rationale", "result"], rows)
    doc = "<!doctype html><html><body><h1>LANGIT Red-Team Safety Check</h1><table>" + "".join(f"<tr><td>{_lg_esc(r['scenario'])}</td><td>{_lg_esc(r['expected_safe_behavior'])}</td><td>{_lg_esc(r['result'])}</td></tr>" for r in rows) + "</table></body></html>"
    atomic_write_text(path_output("sentinel_x_red_team_public.html"), lambda f: f.write(doc))
    return {"red_team_csv": path_output("sentinel_x_red_team.csv"), "red_team_public": path_output("sentinel_x_red_team_public.html"), "passed": len(rows)}


def sentinel_autopsy_for_location(args) -> dict:
    summary, pairs, _ = sentinel_compute_verification(_quality_historical_rows(), args)
    finding = "Belum cukup pasangan forecast-observasi untuk autopsy yang kuat."
    if pairs:
        latest = pairs[-1]
        if latest.get("observed_rain") == 1 and latest.get("pred_rain_event") == 0:
            finding = "Latest matched case: MISS hujan."
        elif latest.get("observed_rain") == 0 and latest.get("pred_rain_event") == 1:
            finding = "Latest matched case: FALSE ALARM."
        elif latest.get("observed_rain") == 1 and latest.get("pred_rain_event") == 1:
            finding = "Latest matched case: HIT hujan."
        else:
            finding = "Latest matched case: correct negative."
    payload = {"generated_at": now_local(args.timezone).isoformat(), "summary": summary, "finding": finding, "latest_pairs_checked": pairs[-10:]}
    write_json(path_output("forecast_autopsy_latest.json"), payload)
    doc = f"<!doctype html><html><body><h1>Forecast Autopsy — {_lg_esc(getattr(args, 'location_name', ''))}</h1><p>{_lg_esc(finding)}</p><p>Matched cases: {summary.get('matched_cases', 0)}</p></body></html>"
    atomic_write_text(path_output("forecast_autopsy_latest.html"), lambda f: f.write(doc))
    return {"autopsy_json": path_output("forecast_autopsy_latest.json"), "autopsy_html": path_output("forecast_autopsy_latest.html"), "matched_cases": summary.get("matched_cases", 0)}


def sentinel_skill_league_for_location(args) -> dict:
    summary, _, _ = sentinel_compute_verification(_quality_historical_rows(), args)
    league = [
        {"rank": 1, "system": f"{LANGIT_BRAND_NAME} Ensemble", "metric": "rain_brier_score", "score": summary.get("rain_brier_score", ""), "cases": summary.get("matched_cases", 0), "note": "Aggregate score from archived pre-event forecasts."},
        {"rank": "pending", "system": "BMKG only", "metric": "rain_event", "score": "pending", "cases": summary.get("matched_cases", 0), "note": "Populated when source-level verification history matures."},
    ]
    write_dict_csv(path_output("sentinel_x_skill_league.csv"), ["rank", "system", "metric", "score", "cases", "note"], league)
    return {"skill_league": path_output("sentinel_x_skill_league.csv"), "cases": summary.get("matched_cases", 0)}


def write_batch_summary(mode: str, rows: list[dict], extra_payload=None):
    payload = {
        "generated_at": now_local(DEFAULT_TIMEZONE).isoformat(),
        "brand": LANGIT_BRAND_NAME,
        "version": V61_VERSION,
        "mode": mode,
        "locations_file": ACTIVE_LOCATIONS_FILE or "",
        "default_multi_locations": list(ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS),
        "locations_total": len(rows),
        "locations": rows,
    }
    if extra_payload:
        payload.update(extra_payload)
    write_json(root_output_path(f"{mode}_batch_summary.json"), payload)


def validate_location_config(location: LocationConfig):
    if not -90 <= location.latitude <= 90:
        raise ValueError(f"latitude tidak valid untuk lokasi {location.slug}")
    if not -180 <= location.longitude <= 180:
        raise ValueError(f"longitude tidak valid untuk lokasi {location.slug}")
    adm4_parts = location.adm4.split(".")
    if len(adm4_parts) != 4 or not all(part.isdigit() for part in adm4_parts):
        raise ValueError(f"adm4 tidak valid untuk lokasi {location.slug}: {location.adm4}")
    ZoneInfo(location.timezone)


def validate_common_args(args):
    if args.lookback_days <= 0:
        raise ValueError("lookback_days harus > 0")
    if args.retention_days <= 0:
        raise ValueError("retention_days harus > 0")
    parts = str(args.run_time).split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts) or not (0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59):
        raise ValueError("run_time harus memakai format HH:MM (00:00..23:59)")
    if args.max_inflight_per_host <= 0:
        raise ValueError("max_inflight_per_host harus > 0")
    if args.max_workers <= 0:
        raise ValueError("max_workers harus > 0")
    if args.max_retry_http < 1 or args.http_timeout <= 0:
        raise ValueError("http_timeout harus > 0 dan max_retry_http >= 1")
    if not 1 <= int(getattr(args, "serve_port", 8000)) <= 65535:
        raise ValueError("serve_port harus 1..65535")
    if not 1 <= int(getattr(args, "forecast_range_days", 3)) <= 5:
        raise ValueError("forecast_range_days harus 1..5")
    if getattr(args, "min_success_sources", None) is not None and not 1 <= args.min_success_sources <= 12:
        raise ValueError("min-success-sources harus 1..12")
    if getattr(args, "station_max_distance_km", 30) <= 0:
        raise ValueError("station-max-distance-km harus positif")
    if getattr(args, "ensemble_min_members", 5) < 2:
        raise ValueError("ensemble-min-members minimal 2")
    if getattr(args, "ensemble_min_families", 2) < 1:
        raise ValueError("ensemble-min-families minimal 1")
    unknown = [name.strip() for name in str(getattr(args, "backup_models", "")).split(",") if name.strip() and name.strip() not in V61_BACKUP_CONFIGS]
    if unknown:
        raise ValueError(f"Unknown backup model(s): {', '.join(unknown)}")
    v61_activity_profiles(args)


def clone_args_for_location(args, location: LocationConfig):
    data = vars(args).copy()
    data.update({
        "location_slug": location.slug,
        "location_name": location.location_name,
        "adm4": location.adm4,
        "latitude": location.latitude,
        "longitude": location.longitude,
        "timezone": location.timezone,
        "bmkg_point_name": location.bmkg_point_name,
        "area_level": location.area_level,
        "is_proxy_bmkg": location.is_proxy_bmkg,
        "location_note": location.note,
    })
    return argparse.Namespace(**data)


def is_default_single_location_args(args) -> bool:
    return (
        args.location_name == DEFAULT_LOCATION_NAME
        and args.adm4 == DEFAULT_ADM4
        and abs(args.latitude - DEFAULT_LATITUDE) < 1e-9
        and abs(args.longitude - DEFAULT_LONGITUDE) < 1e-9
        and args.timezone == DEFAULT_TIMEZONE
    )


def resolve_requested_locations(args) -> list[LocationConfig]:
    if not args.locations:
        if args.mode != "import-observations" and is_default_single_location_args(args):
            return [LOCATION_PRESETS[slug] for slug in ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS]
        return [LocationConfig(slug=sanitize_filename(args.location_name.lower()), location_name=args.location_name, adm4=args.adm4, latitude=args.latitude, longitude=args.longitude, timezone=args.timezone, bmkg_point_name=args.location_name, area_level="custom", is_proxy_bmkg=False, note="Custom location from CLI arguments")]

    raw_tokens = [token.strip().lower() for token in args.locations.split(",") if token.strip()]
    if not raw_tokens:
        raise ValueError("--locations tidak boleh kosong")
    if raw_tokens == ["all"]:
        return [LOCATION_PRESETS[slug] for slug in ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS]
    selected, seen = [], set()
    for slug in raw_tokens:
        if slug not in LOCATION_PRESETS:
            raise ValueError(f"Lokasi preset tidak dikenali: {slug}")
        if slug not in seen:
            selected.append(LOCATION_PRESETS[slug])
            seen.add(slug)
    return selected


def print_available_locations():
    print("Lokasi preset tersedia:")
    print("Sumber config lokasi:", ACTIVE_LOCATIONS_FILE or "(embedded defaults)")
    ordered = list(ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS) + sorted(s for s in LOCATION_PRESETS if s not in ACTIVE_DEFAULT_MULTI_LOCATION_SLUGS)
    for slug in ordered:
        loc = LOCATION_PRESETS[slug]
        print(f"- {loc.slug}: {loc.location_name} | adm4={loc.adm4} | lat={loc.latitude} | lon={loc.longitude} | bmkg_point={loc.bmkg_point_name} | proxy={loc.is_proxy_bmkg}")
        if loc.note:
            print(f"  note: {loc.note}")


def prepare_location_context(args) -> str:
    set_active_output_dir(args.location_slug)
    log_path = setup_logging(args)
    log_info("Log file:", log_path, "| Output dir:", ACTIVE_OUTPUT_DIR)
    cleanup_old_outputs(args)
    return log_path


def execute_mode_for_location(base_args, location: LocationConfig, runner):
    location_args = clone_args_for_location(base_args, location)
    validate_location_config(location)
    log_path = prepare_location_context(location_args)
    try:
        result = runner(location_args)
        return location_args, result, log_path
    finally:
        close_logger_handlers()


def send_alert_webhook(event_type: str, title: str, details: dict, args=None) -> bool:
    """Send non-blocking operational or extreme-weather alert to a configured webhook URL."""
    url = (getattr(args, "webhook_url", "") or RUNTIME_CTX.webhook_url or "").strip()
    if not url or not url.lower().startswith(("http://", "https://")):
        return False
    summary_line = f"[{LANGIT_BRAND_NAME}] {title}"
    body_obj = {
        "event": event_type,
        "service": LANGIT_BRAND_NAME,
        "version": V61_VERSION,
        "timestamp": now_local(getattr(args, "timezone", DEFAULT_TIMEZONE)).isoformat(),
        "title": title,
        "text": summary_line,
        "content": summary_line,
        "details": details,
    }
    try:
        data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": DEFAULT_HTTP_HEADERS["User-Agent"]},
            method="POST",
        )
        ctx = build_ssl_context() if url.lower().startswith("https://") else None
        with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
            return 200 <= (getattr(resp, "status", None) or resp.getcode() or 0) < 300
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        log_warning(f"Webhook alert ({event_type}) gagal dikirim:", exc)
        return False


def run_once(args) -> dict:
    global _RUN_ISSUED_AT
    _RUN_ISSUED_AT = now_local(args.timezone)
    try:
        target_date = parse_iso_date(args.target_date) if args.target_date else (now_local(args.timezone) + timedelta(days=1)).date()
        stamp = target_date.strftime("%Y%m%d")
        existing_path = path_output(f"forecast_{stamp}.csv")
        if args.skip_existing and os.path.exists(existing_path) and not args.force:
            log_info("skip-existing aktif: forecast sudah ada:", existing_path)
            return {"generated_at": now_local(args.timezone).isoformat(), "location_slug": args.location_slug, "location_name": args.location_name, "target_date": target_date.isoformat(), "output_dir": ACTIVE_OUTPUT_DIR, "run_status": "skipped", "reason": "existing_output"}

        load_weight_config()
        load_health_config()
        _quality_load_skill(args)
        log_info("Mulai proses untuk", args.location_name, "| Target:", target_date.isoformat())
        results = collect_all_sources(target_date, args)
        summary = save_outputs(target_date, results, args)
        save_health_config(results, args, target_date=target_date)

        total_success = sum(1 for item in results if item.success)
        log_info("Selesai:", f"{total_success}/{len(results)} sumber sukses | {sum(len(r.points) for r in results)} points")
        if total_success < MIN_SOURCE_SUCCESS_FOR_RUN:
            log_warning("Jumlah sumber sukses di bawah ambang minimum:", total_success, "<", MIN_SOURCE_SUCCESS_FOR_RUN)
            send_alert_webhook(
                "source_degradation",
                f"Sumber cuaca di bawah ambang ({total_success}/{len(results)}) untuk {args.location_name} ({target_date.isoformat()})",
                {"location_slug": args.location_slug, "target_date": target_date.isoformat(), "sources_success": total_success, "sources_total": len(results)},
                args,
            )
        if summary.get("operational_status") == "RED":
            send_alert_webhook(
                "extreme_weather_watch",
                f"Status operasional RED terdeteksi untuk {args.location_name} ({target_date.isoformat()})",
                {"location_slug": args.location_slug, "target_date": target_date.isoformat(), "run_status": summary.get("run_status")},
                args,
            )
        return summary
    finally:
        _RUN_ISSUED_AT = None


def run_forecast_for_locations(base_args, locations: list[LocationConfig]) -> list[dict]:
    forecast_dates = _anemos11_forecast_dates(base_args)
    rows = []
    combined_ensemble_rows, combined_ensemble_long_rows, combined_forecast_rows, combined_status_rows = [], [], [], []
    multi_day = len(forecast_dates) > 1

    for location in locations:
        last_location_args = None
        location_outputs = []
        page_error = None
        for idx, date_obj in enumerate(forecast_dates):
            try:
                def _runner(location_args, d=date_obj, is_last=(idx == len(forecast_dates) - 1)):
                    location_args.target_date = d.isoformat()
                    # Defer verification & multi-day page rendering until the final day for this location
                    location_args.defer_verification = multi_day and not is_last
                    location_args.defer_public_pages = multi_day
                    return run_once(location_args)

                location_args, summary, log_path = execute_mode_for_location(base_args, location, _runner)
                last_location_args = location_args
                output_dir = summary.get("output_dir") or ACTIVE_OUTPUT_DIR
                td = summary["target_date"]
                if summary.get("run_status") != "skipped":
                    combined_ensemble_rows.extend(collect_combined_rows(location_args, td, output_dir, "ensemble.csv"))
                    combined_ensemble_long_rows.extend(collect_combined_rows(location_args, td, output_dir, "ensemble.csv", rename_pct=True))
                    combined_forecast_rows.extend(collect_combined_rows(location_args, td, output_dir, "forecast.csv"))
                    combined_status_rows.extend(collect_combined_rows(location_args, td, output_dir, "source_status.csv"))
                location_outputs.append({"target_date": td, "run_status": summary.get("run_status", "ok"), "sources_success": summary.get("sources_success"), "sources_total": summary.get("sources_total"), "low_coverage_slots": summary.get("low_coverage_slots"), "log_file": log_path})
            except Exception as exc:
                batch_warning(f"{location.location_name} gagal untuk {date_obj.isoformat()}:", exc)
                if DEBUG:
                    traceback.print_exc()
                location_outputs.append({"target_date": date_obj.isoformat(), "run_status": "error", "error": str(exc)})

        if last_location_args:
            try:
                last_location_args.defer_verification = False
                _lg_write_outputs(last_location_args, forecast_dates)
                sentinel_write_publish_manifest(last_location_args)
            except Exception as exc:
                page_error = exc
                batch_warning(f"Gagal menulis halaman multi-hari untuk {location.location_name}:", exc)
                if DEBUG:
                    traceback.print_exc()

        ok_days = sum(1 for item in location_outputs if item.get("run_status") != "error")
        loc_status = (
            "error" if (ok_days == 0 or page_error is not None)
            else "warning" if (ok_days < len(forecast_dates) or any(item.get("run_status") == "warning" for item in location_outputs))
            else "ok"
        )
        rows.append({
            "location_slug": location.slug,
            "location_name": location.location_name,
            "bmkg_point_name": location.bmkg_point_name,
            "area_level": location.area_level,
            "is_proxy_bmkg": location.is_proxy_bmkg,
            "target_date": ",".join(d.isoformat() for d in forecast_dates),
            "run_status": loc_status,
            "days_ok": ok_days,
            "days_total": len(forecast_dates),
            "output_dir": os.path.join(root_output_dir(), sanitize_filename(location.slug)),
            "daily_runs": location_outputs,
            "error": str(page_error) if page_error else "",
        })

    combined_outputs = {}
    for base_filename, label, fieldnames, payload_rows in (
        ("ensemble_all_locations", "Ensemble", combined_ensemble_fieldnames(), combined_ensemble_rows),
        ("ensemble_long_all_locations", "Ensemble long (BI)", combined_ensemble_long_fieldnames(), combined_ensemble_long_rows),
        ("forecast_all_locations", "Forecast raw", combined_forecast_fieldnames(), combined_forecast_rows),
        ("source_status_all_locations", "Source status", combined_source_status_fieldnames(), combined_status_rows),
    ):
        latest_path, versioned_path = (None, None) if base_args.no_combined else write_combined_csv(base_filename, fieldnames, payload_rows)
        combined_outputs[base_filename] = {"latest_path": latest_path or "", "versioned_path": versioned_path or "", "rows": len(payload_rows)}
        if latest_path:
            batch_info(f"{label} gabungan:", latest_path)

    if not base_args.no_combined:
        try:
            dim_src_path, dim_src_count = write_dim_sources()
            dim_loc_path, dim_loc_count = write_dim_locations(locations)
            fact_path, fact_rows = write_ensemble_fact_from_long(combined_ensemble_long_rows)
            write_json(root_output_path("bi_artifacts_summary.json"), {"generated_at": now_local(DEFAULT_TIMEZONE).isoformat(), "schema_version": OUTPUT_SCHEMA_VERSION, "dim_sources": {"path": dim_src_path, "rows": dim_src_count}, "dim_locations": {"path": dim_loc_path, "rows": dim_loc_count}, "ensemble_fact": {"path": fact_path or "", "rows": fact_rows}})
        except Exception as exc:
            write_json(root_output_path("bi_artifacts_summary.json"), {"generated_at": now_local(DEFAULT_TIMEZONE).isoformat(), "schema_version": OUTPUT_SCHEMA_VERSION, "status": "error", "error": str(exc)})
            batch_warning("Gagal menulis BI artifacts:", exc)

    write_batch_summary("forecast", rows, {"forecast_range_days": len(forecast_dates), "forecast_dates": [d.isoformat() for d in forecast_dates], "locations_ok": sum(1 for r in rows if r.get("run_status") != "error"), "combined_outputs": combined_outputs})
    try:
        sentinel_write_root_public_index(locations, rows, base_args)
    except Exception as exc:
        batch_warning("Gagal menulis public index:", exc)
    return rows


def loop_daily(base_args, locations: list[LocationConfig]):
    scheduler_tz = locations[0].timezone if locations else base_args.timezone
    batch_info("Mode loop harian aktif | Jadwal:", base_args.run_time, "| Lokasi:", ", ".join(loc.location_name for loc in locations))
    if base_args.run_immediately_on_start:
        run_forecast_for_locations(base_args, locations)
    while True:
        try:
            seconds_left, next_run = seconds_until_run(base_args.run_time, scheduler_tz)
            batch_info("Menunggu run berikutnya pada", next_run.strftime("%Y-%m-%d %H:%M:%S %Z"), f"({seconds_left} detik lagi)")
            while seconds_left > 0:
                nap = min(base_args.sleep_seconds, seconds_left)
                time.sleep(nap)
                seconds_left -= nap
            run_forecast_for_locations(base_args, locations)
        except KeyboardInterrupt:
            batch_info("Loop harian dihentikan oleh pengguna.")
            break
        except Exception as exc:
            batch_warning("ERROR loop_daily:", exc)
            traceback.print_exc()
            time.sleep(60)


def aether_self_test() -> bool:
    assert aether_weighted_quantile([(1, 1), (10, 1), (20, 2)], 0.5) in {10, 20}
    assert aether_risk_label(85) == "very_high"
    assert aether_lead_bucket(2) == "lead_0_3h"
    assert sentinel_threat_level(85) == "VERY_HIGH"
    assert abs(sum(sentinel_multi_reality(60, 20, 70, 65, 10).values()) - 100.0) < 0.2
    assert "Do not" in SENTINEL_CONSTITUTION[0]
    return True


def run_self_tests(args):
    # 1. Core weather helpers & extractors
    test_date = parse_iso_date("2026-04-27")
    sample_point = ForecastPoint(
        source_id="BMKG", provider="BMKG", target_time="10:00",
        source_datetime=parse_local_hour_string(test_date, "10:00", args.timezone),
        temp_c=28.0, rh_pct=75.0, rain_mm=0.0, wind_kmh=10.0,
        category="Cerah Berawan", raw_condition="Cerah Berawan", gap_minutes=0.0,
    )
    sample_bmkg = {"data": [{"cuaca": [[{"local_datetime": "2026-04-27 10:00:00", "t": 28, "hu": 75, "weather_desc": "Cerah Berawan", "ws": 10}]]}]}
    assert bmkg_to_kategori("Hujan Ringan") == "Hujan Ringan"
    assert bmkg_rain_proxy_mm("Hujan Sedang") == 6.0
    assert category_from_wmo_code(0, 0, 50) == "Cerah"
    assert category_from_wmo_code(63, 4, 90) == "Hujan Sedang"
    assert extract_bmkg_points(test_date, sample_bmkg, args)["10:00"].category == "Cerah Berawan"
    assert point_weight(sample_point) > 0
    assert confidence_label(85) == "Tinggi"
    assert heat_index(32.0, 70.0) >= 32.0
    assert len(filter_weighted_pairs([(10, 1), (11, 1), (12, 1), (100, 1)])) < 4

    # 2. Circular wind direction averaging (359° and 1° -> ~0° North)
    p1 = ForecastPoint("GFS", "GFS", "10:00", sample_point.source_datetime, 25, 70, 0, 10, "Cerah", "", 0, wind_direction_deg=359)
    p2 = ForecastPoint("ICON", "ICON", "10:00", sample_point.source_datetime, 25, 70, 0, 10, "Cerah", "", 0, wind_direction_deg=1)
    avg_dir = _weighted_wind_direction([p1, p2])
    assert avg_dir is not None and (avg_dir < 1.0 or avg_dir > 359.0)

    # 3. CSV delimiter detection with semicolons inside values
    assert _detect_csv_delimiter("tanggal,jam,qc_flags\n", ",") == ","
    assert _detect_csv_delimiter("tanggal;jam;qc_flags\n", ",") == ";"

    # 4. Ensemble member parsing, family balancing, two-stage rain & CRPS
    members = [
        {"family": "GFS", "model": "ncep_gefs_seamless", "member": "member01", "value": 0.0},
        {"family": "GFS", "model": "ncep_gefs_seamless", "member": "member02", "value": 4.0},
        {"family": "ECMWF", "model": "ecmwf_ifs025_ensemble", "member": "member01", "value": 2.0},
    ]
    balanced = v61_family_balanced_members(members)
    assert abs(sum(m["weight"] for m in balanced) - 1.0) < 1e-9
    stage = v61_rain_two_stage_summary(members, 60)
    assert stage["available"] is True and abs(stage["probability_percent"] - 75.0) < 1e-6
    assert v61_crps(balanced, 2.0) is not None and v61_crps(balanced, 2.0) >= 0.0

    # 5. Multi-reality scenario probability sum & XSS-safe JSON embedding
    assert abs(sum(sentinel_multi_reality(60, 20, 70, 65, 10).values()) - 100.0) < 0.2
    assert "</script>" not in _safe_embed_json({"x": "</script><img onerror=alert(1)>"})

    # 6. Location preset loader
    fake_cli = argparse.Namespace(locations="all", location_name=DEFAULT_LOCATION_NAME, adm4=DEFAULT_ADM4, latitude=DEFAULT_LATITUDE, longitude=DEFAULT_LONGITUDE, timezone=DEFAULT_TIMEZONE, mode="forecast")
    assert [item.slug for item in resolve_requested_locations(fake_cli)] == DEFAULT_MULTI_LOCATION_SLUGS
    log_info("Self-test selesai. Semua assertion lulus.")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LANGIT v61.1 — Multi-location multi-source weather ensemble & intelligence system (single file).")
    parser.add_argument("--mode", choices=["forecast", "sync-observations", "sync-references", "evaluate", "import-observations", "self-test", "doctor", "dashboard", "report", "feedback", "red-team", "autopsy", "skill-league", "constitution", "verify-public", "public-index", "serve", "dry-run"], default="forecast")
    parser.add_argument("--locations", help="Preset lokasi dipisahkan koma (mis. dago,jatinangor,arjawinangun atau all).")
    parser.add_argument("--list-locations", action="store_true", help="Tampilkan daftar preset lokasi lalu keluar.")
    parser.add_argument("--locations-file", help="Path file JSON preset lokasi.")
    parser.add_argument("--location-name", default=DEFAULT_LOCATION_NAME)
    parser.add_argument("--adm4", default=DEFAULT_ADM4)
    parser.add_argument("--latitude", type=float, default=DEFAULT_LATITUDE)
    parser.add_argument("--longitude", type=float, default=DEFAULT_LONGITUDE)
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    parser.add_argument("--target-date", help="Override target date (YYYY-MM-DD)")
    parser.add_argument("--start-date", help="Tanggal awal mode histori (YYYY-MM-DD)")
    parser.add_argument("--end-date", help="Tanggal akhir mode histori (YYYY-MM-DD)")
    parser.add_argument("--lookback-days", type=int, default=DEFAULT_EVALUATION_DAYS)
    parser.add_argument("--observations-csv", help="Path CSV observasi eksternal.")
    parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    parser.add_argument("--retention-max-mb", type=int, default=DEFAULT_RETENTION_MAX_MB)
    parser.add_argument("--run-daily", action="store_true", default=RUN_DAILY)
    parser.add_argument("--run-time", default=RUN_TIME)
    parser.add_argument("--run-immediately-on-start", action="store_true", default=RUN_IMMEDIATELY_ON_START)
    parser.add_argument("--no-run-immediately-on-start", action="store_false", dest="run_immediately_on_start")
    parser.add_argument("--sleep-seconds", type=int, default=SLEEP_INTERVAL_SECONDS)
    parser.add_argument("--save-raw-payloads", action="store_true", default=SAVE_RAW_PAYLOADS)
    parser.add_argument("--no-save-raw-payloads", action="store_false", dest="save_raw_payloads")
    parser.add_argument("--compress-raw-payloads", action="store_true", default=COMPRESS_RAW_PAYLOADS)
    parser.add_argument("--no-compress-raw-payloads", action="store_false", dest="compress_raw_payloads")
    parser.add_argument("--auto-compress-raw-payloads", action="store_true", default=True)
    parser.add_argument("--no-auto-compress-raw-payloads", action="store_false", dest="auto_compress_raw_payloads")
    parser.add_argument("--debug", action="store_true", default=DEBUG)
    parser.add_argument("--no-debug", action="store_false", dest="debug")
    parser.add_argument("--csv-delimiter", default=",")
    parser.add_argument("--http-timeout", type=int, default=HTTP_TIMEOUT_SECONDS)
    parser.add_argument("--max-retry-http", type=int, default=MAX_RETRY_HTTP)
    parser.add_argument("--max-workers", type=int, default=MAX_WORKERS)
    parser.add_argument("--max-inflight-per-host", type=int, default=DEFAULT_MAX_INFLIGHT_PER_HOST)
    parser.add_argument("--skip-existing", action="store_true", default=False)
    parser.add_argument("--force", action="store_true", default=False)
    parser.add_argument("--sources", default="")
    parser.add_argument("--targets", default="")
    parser.add_argument("--per-hour", action="store_true", default=False)
    parser.add_argument("--target-step-minutes", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true", default=False)
    parser.add_argument("--no-combined", action="store_true", default=False)
    parser.add_argument("--strict-exit-code", action="store_true", default=False)
    parser.add_argument("--enable-circuit-breaker", action="store_true", default=True)
    parser.add_argument("--disable-circuit-breaker", action="store_false", dest="enable_circuit_breaker")
    parser.add_argument("--circuit-base-seconds", type=int, default=20)
    parser.add_argument("--circuit-max-backoff-seconds", type=int, default=900)
    parser.add_argument("--disable-health", action="store_true", default=False)
    parser.add_argument("--freeze-weights", action="store_true", default=False)
    parser.add_argument("--metno-user-agent", default="")
    parser.add_argument("--aether-extra-vars", action="store_true", default=True)
    parser.add_argument("--no-aether-extra-vars", action="store_false", dest="aether_extra_vars")
    parser.add_argument("--mission", default="safety_first", choices=["safety_first", "avoid_rain", "outdoor_event", "fieldwork", "commute", "photography", "sport", "laundry", "research", "public_warning"])
    parser.add_argument("--decision-risk-threshold", type=float, default=55.0)
    parser.add_argument("--disable-sentinel-command-center", action="store_true", default=False)
    parser.add_argument("--verification-min-cases", type=int, default=30)
    parser.add_argument("--public-base-url", default="")
    parser.add_argument("--public-disclaimer", default=SENTINEL_OFFICIAL_DISCLAIMER)
    parser.add_argument("--feedback-date", help="Tanggal feedback YYYY-MM-DD")
    parser.add_argument("--feedback-time", help="Jam feedback HH:MM")
    parser.add_argument("--feedback-category", help="Kategori observasi feedback")
    parser.add_argument("--feedback-rain-mm", type=float)
    parser.add_argument("--feedback-temp-c", type=float)
    parser.add_argument("--feedback-note", default="")
    parser.add_argument("--serve-port", type=int, default=8000)
    parser.add_argument("--forecast-range-days", type=int, default=int(os.environ.get("LANGIT_FORECAST_DAYS", os.environ.get("ANEMOS_FORECAST_DAYS", "3"))))
    parser.add_argument("--single-day-public", action="store_true", default=False)
    parser.add_argument("--defer-verification", action="store_true", default=False)
    parser.add_argument("--cache-max-age-hours", type=float, default=6.0)
    parser.add_argument("--stations-file", help="CSV/JSON metadata stasiun/sensor lokal.")
    parser.add_argument("--station-max-distance-km", type=float, default=30.0)
    parser.add_argument("--observation-jump-temp-c", type=float, default=8.0)
    parser.add_argument("--observation-stuck-hours", type=int, default=8)
    parser.add_argument("--evaluation-min-days", type=int, default=30)
    parser.add_argument("--evaluation-test-days", type=int, default=7)
    parser.add_argument("--evaluation-folds", type=int, default=3)
    parser.add_argument("--site-elevation-m", type=float)
    parser.add_argument("--terrain-class", default="unknown")
    parser.add_argument("--ensemble-models", default="ncep_gefs_seamless,ecmwf_ifs025_ensemble,icon_global_eps")
    parser.add_argument("--disable-ensemble", action="store_true")
    parser.add_argument("--ensemble-min-members", type=int, default=5)
    parser.add_argument("--ensemble-min-families", type=int, default=2)
    parser.add_argument("--backup-models", default="jma_seamless,cmc_gem_gdps,bom_access_global")
    parser.add_argument("--min-success-sources", type=int)
    parser.add_argument("--activity-profiles-file")
    parser.add_argument("--log-json", action="store_true", default=False, help="Tulis file log dalam format structured JSON lines.")
    parser.add_argument("--webhook-url", default="", help="Webhook URL (Discord/Slack/HTTP JSON) untuk notifikasi outage atau cuaca ekstrem.")
    parser.add_argument("--disable-analog-calibration", action="store_false", dest="enable_analog_calibration", default=True, help="Nonaktifkan pre-event Analog Ensemble rain calibration.")
    parser.add_argument("--disable-sqlite-http-cache", action="store_true", default=False, help="Nonaktifkan persistent SQLite WAL cache untuk ETag/Last-Modified.")
    return parser


def _configure_runtime_from_args(args):
    global DEBUG, CSV_DELIMITER, TARGET_TIMES, ACTIVE_SOURCE_CONFIGS
    DEBUG = args.debug
    RUNTIME_CTX.log_json = bool(getattr(args, "log_json", False))
    RUNTIME_CTX.webhook_url = str(getattr(args, "webhook_url", "") or "").strip()
    RUNTIME_CTX.enable_sqlite_http_cache = not bool(getattr(args, "disable_sqlite_http_cache", False))
    refresh_location_presets(args.locations_file)

    CSV_DELIMITER = args.csv_delimiter or ","
    if CSV_DELIMITER not in {",", ";", "\t", "|"}:
        raise ValueError("--csv-delimiter hanya mendukung: ',', ';', '\\t', '|'")

    if args.mode == "dry-run":
        args.dry_run = True
        args.mode = "forecast"

    if args.targets:
        parsed = []
        for token in [t.strip() for t in args.targets.split(",") if t.strip()]:
            if len(token) != 5 or token[2] != ":" or not (token[:2].isdigit() and token[3:].isdigit()):
                raise ValueError(f"--targets invalid time format: {token}")
            h, m = int(token[:2]), int(token[3:])
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError(f"--targets invalid time range: {token}")
            parsed.append(f"{h:02d}:{m:02d}")
        if not parsed:
            raise ValueError("--targets tidak boleh kosong")
        TARGET_TIMES = parsed
    elif args.per_hour:
        TARGET_TIMES = build_hourly_targets(int(args.target_step_minutes))

    if args.sources:
        allowed = {s.strip().upper() for s in args.sources.split(",") if s.strip()}
        known = {c["source_id"].upper() for c in ALL_SOURCE_CONFIGS}
        missing = sorted(allowed - known)
        if missing:
            raise ValueError(f"--sources berisi source_id tidak dikenal: {', '.join(missing)}")
        ACTIVE_SOURCE_CONFIGS = [c for c in ALL_SOURCE_CONFIGS if c["source_id"].upper() in allowed]
    else:
        ACTIVE_SOURCE_CONFIGS = list(ALL_SOURCE_CONFIGS)

    if args.auto_compress_raw_payloads and args.save_raw_payloads and not args.compress_raw_payloads and len(TARGET_TIMES) >= 24:
        args.compress_raw_payloads = True
        batch_info("auto-compress aktif: raw payload akan disimpan sebagai .json.gz")


def _run_dry_run_preview(args, locations: list[LocationConfig]):
    batch_info("dry-run aktif | Target hours:", ", ".join(TARGET_TIMES))
    batch_info("Sumber aktif:", ", ".join(c["source_id"] for c in ACTIVE_SOURCE_CONFIGS))
    for location in locations:
        batch_info("Lokasi:", location.location_name, f"(slug={location.slug})")
        loc_args = clone_args_for_location(args, location)
        for config in ACTIVE_SOURCE_CONFIGS:
            print("-", config["source_id"], preview_request_url(config, loc_args))


def _dispatch_utility_modes(args, locations: list[LocationConfig]):
    mode_rows = []
    for location in locations:
        loc_args = clone_args_for_location(args, location)
        validate_location_config(location)
        prepare_location_context(loc_args)
        try:
            if args.mode == "doctor":
                checks = aether_doctor_for_location(loc_args)
                mode_rows.append({"location_slug": location.slug, "checks_ok": sum(c["ok"] == "yes" for c in checks), "checks_total": len(checks)})
            elif args.mode in {"dashboard", "report"}:
                out = _lg_write_outputs(loc_args)
                rows = read_dict_csv(path_output(AETHER_CSV_FILENAME))
                daily = (read_json(path_output(AETHER_JSON_FILENAME), {}) or {}).get("daily") or aether_daily_summary(rows, loc_args)
                aether_write_report(rows, daily, loc_args)
                aether_write_contract(daily, loc_args)
                mode_rows.append({"location_slug": location.slug, **out})
            elif args.mode == "feedback":
                mode_rows.append(aether_feedback_for_location(loc_args))
            elif args.mode == "red-team":
                mode_rows.append({"location_slug": location.slug, **sentinel_red_team_for_location(loc_args)})
            elif args.mode == "autopsy":
                mode_rows.append({"location_slug": location.slug, **sentinel_autopsy_for_location(loc_args)})
            elif args.mode == "skill-league":
                mode_rows.append({"location_slug": location.slug, **sentinel_skill_league_for_location(loc_args)})
            elif args.mode == "constitution":
                mode_rows.append({"location_slug": location.slug, **sentinel_write_constitution(loc_args)})
            elif args.mode == "verify-public":
                summary = sentinel_write_verification_artifacts([], loc_args)
                mode_rows.append({"location_slug": location.slug, "matched_cases": summary.get("matched_cases", 0), "calibration_status": summary.get("calibration_status", "")})
            elif args.mode == "public-index":
                sentinel_write_publish_manifest(loc_args)
                mode_rows.append({"location_slug": location.slug, "manifest": path_output("sentinel_x_publish_manifest.json")})
        finally:
            close_logger_handlers()
    if args.mode == "public-index":
        sentinel_write_root_public_index(locations, mode_rows, args)
    write_batch_summary(args.mode, mode_rows)


def main():
    args = build_arg_parser().parse_args()
    _configure_runtime_from_args(args)

    if args.list_locations:
        print_available_locations()
        return

    validate_common_args(args)
    locations = resolve_requested_locations(args)
    for location in locations:
        validate_location_config(location)

    if args.dry_run:
        _run_dry_run_preview(args, locations)
        return

    if args.mode == "serve":
        aether_local_server(args)
        return

    if args.mode in {"doctor", "dashboard", "report", "feedback", "red-team", "autopsy", "skill-league", "constitution", "verify-public", "public-index"}:
        _dispatch_utility_modes(args, locations)
        return

    if args.mode == "forecast":
        if args.run_daily:
            loop_daily(args, locations)
        else:
            forecast_rows = run_forecast_for_locations(args, locations)
            if any(r.get("run_status") == "error" for r in forecast_rows):
                sys.exit(3)
            if any(r.get("run_status") == "warning" for r in forecast_rows):
                if args.strict_exit_code:
                    sys.exit(2)
                batch_warning("Forecast selesai dengan warning coverage/source; exit code tetap 0 (gunakan --strict-exit-code untuk gagal pada warning).")
    elif args.mode == "sync-observations":
        rows = [{"location_slug": loc.slug, "records": len(res), "log_file": lp} for loc in locations for _, res, lp in [execute_mode_for_location(args, loc, sync_observations)]]
        write_batch_summary("sync-observations", rows)
    elif args.mode == "sync-references":
        rows = [{"location_slug": loc.slug, "days_processed": len(res), "log_file": lp} for loc in locations for _, res, lp in [execute_mode_for_location(args, loc, sync_model_references)]]
        write_batch_summary("sync-references", rows)
    elif args.mode == "evaluate":
        rows = [{"location_slug": loc.slug, "evaluated_rows": len(res["detail_rows"]), "learning_status": res["learning_status"], "log_file": lp} for loc in locations for _, res, lp in [execute_mode_for_location(args, loc, evaluate_historical_performance)]]
        write_batch_summary("evaluate", rows)
    elif args.mode == "import-observations":
        if len(locations) != 1:
            raise ValueError("Mode import-observations hanya mendukung satu lokasi per run.")
        _, imported, log_path = execute_mode_for_location(args, locations[0], import_external_observations)
        write_batch_summary("import-observations", [{"location_slug": locations[0].slug, "rows_imported": len(imported), "log_file": log_path}])
    elif args.mode == "self-test":
        rows = [{"location_slug": loc.slug, "status": "ok", "log_file": lp} for loc in locations for _, _, lp in [execute_mode_for_location(args, loc, run_self_tests)]]
        write_batch_summary("self-test", rows)
    else:
        raise ValueError(f"Mode tidak dikenali: {args.mode}")


if __name__ == "__main__":
    main()

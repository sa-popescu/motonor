"""
Corrections learned from the airports: what the models get wrong, and where.

Every week a GitHub workflow (ml_train.py) puts a year of METAR reports from
Romania's airports next to what Open-Meteo forecast for the same hours, and
learns three things from it:

- temperature: what the models' 2 m temperature misses, per airport (a ridge
  regression on the hour's own model fields: humidity, low cloud, the air at
  925 and 850 hPa, wind, the hour of day), plus one for the whole country;
- wind: the same for the 10 m wind speed, per airport only (an airport's
  anemometer stands in the open, and so does a rider on the road, but a
  town's streets do not);
- freezing drizzle: the chance that the hour brings it (a gradient-boosted
  tree ensemble). The models' own codes caught 25 of 225 such hours in winter
  2025-26; drizzle from a shallow stratus deck under an inversion is what
  they cannot resolve.

The result is one JSON file, published as a release asset of the repository
(free, public). This module loads it, keeps it for a day, and applies it to
the hours: a location near an airport (and near its altitude) gets that
airport's correction, fading to the national one by MAX_KM. Nothing here
blocks a request: with no file yet, or a broken one, the hours stay as the
models gave them.

Pure Python on purpose: the trees are walked by hand, so the API needs no
numpy or scikit-learn.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger("motonor.ml")

MODELS_URL = os.getenv(
    "ML_MODELS_URL",
    "https://github.com/sa-popescu/motonor/releases/download/ml-models/models.json",
)
ENABLED = os.getenv("ML_CORRECTIONS", "true").lower() != "false"
REFRESH_S = 24 * 3600
RETRY_S = 1800
FETCH_TIMEOUT_S = 15.0

# Hourly Open-Meteo fields the features read. The forecast request asks for
# all of them (weather_service.fetch_open_meteo), the training too.
HOURLY_FIELDS: tuple[str, ...] = (
    "temperature_2m", "relative_humidity_2m", "cloud_cover_low", "temperature_925hPa",
    "temperature_850hPa", "relative_humidity_925hPa", "relative_humidity_850hPa",
    "precipitation", "wind_speed_10m", "cloud_cover",
)
FEATURES: tuple[str, ...] = (
    *HOURLY_FIELDS, "inversion_925", "lapse_850", "hour_sin", "hour_cos", "elevation",
)
# The hours the freezing-drizzle model was trained on (2 m air, °C).
ICE_MIN_C, ICE_MAX_C = -12.0, 2.0

# A station's correction counts in full up to FULL_KM and ALT_FULL_M of height
# difference, and fades to nothing at MAX_KM and ALT_MAX_M.
FULL_KM, MAX_KM = 15.0, 50.0
ALT_FULL_M, ALT_MAX_M = 100.0, 300.0
# Never move a value by more than this, whatever the model says.
MAX_TEMP_DELTA_C = 4.0
MAX_WIND_DELTA_KMH = 15.0

_models: dict[str, Any] | None = None
_loaded_at = 0.0
_next_try = 0.0
_loading: asyncio.Task | None = None


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------

def hour_features(hourly: dict[str, Any], i: int, utc_hour: int, elevation: float | None) -> list[float] | None:
    """The feature row of hour ``i`` of an Open-Meteo hourly block, or None when a field is missing."""
    values: list[float] = []
    for name in HOURLY_FIELDS:
        series = hourly.get(name)
        try:
            v = series[i] if series is not None else None
        except IndexError:
            v = None
        if v is None:
            return None
        values.append(float(v))
    t2, t925, t850 = values[0], values[3], values[4]
    angle = 2 * math.pi * (utc_hour % 24) / 24
    return values + [t925 - t2, t850 - t925, math.sin(angle), math.cos(angle), float(elevation or 0.0)]


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

def linear(model: dict[str, Any], x: list[float]) -> float:
    """A standardised linear model: intercept + Σ coef·(x - mean)/std."""
    total = float(model["intercept"])
    for c, v, m, s in zip(model["coef"], x, model["mean"], model["std"]):
        total += c * (v - m) / (s or 1.0)
    return total


def trees(model: dict[str, Any], x: list[float]) -> float:
    """The probability of a gradient-boosted tree ensemble (binary, log-loss) for one row.

    Each tree is a flat list of nodes [feature, threshold, left, right,
    missing_left, value]; a leaf has feature -1.
    """
    raw = float(model["baseline"])
    for tree in model["trees"]:
        node = 0
        while True:
            feature, threshold, left, right, missing_left, value = tree[node]
            if feature < 0:
                raw += value
                break
            v = x[feature]
            if v is None or (isinstance(v, float) and math.isnan(v)):
                node = left if missing_left else right
            else:
                node = left if v <= threshold else right
    return 1 / (1 + math.exp(-raw))


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def _fade(value: float, full: float, zero: float) -> float:
    if value <= full:
        return 1.0
    if value >= zero:
        return 0.0
    return 1.0 - (value - full) / (zero - full)


def station_weight(station: dict[str, Any], lat: float, lon: float, elevation: float | None) -> float:
    """How much an airport's own correction counts here (0..1)."""
    w = _fade(_km(lat, lon, station["lat"], station["lon"]), FULL_KM, MAX_KM)
    if elevation is not None and station.get("elevation") is not None:
        w *= _fade(abs(float(elevation) - float(station["elevation"])), ALT_FULL_M, ALT_MAX_M)
    return w


def nearest_station(models: dict[str, Any], lat: float, lon: float,
                    elevation: float | None) -> tuple[str, dict[str, Any], float] | None:
    best: tuple[str, dict[str, Any], float] | None = None
    for sid, station in (models.get("stations") or {}).items():
        w = station_weight(station, lat, lon, elevation)
        if w > 0 and (best is None or w > best[2]):
            best = (sid, station, w)
    return best


def _clamp(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


def corrections(models: dict[str, Any], x: list[float], lat: float, lon: float,
                elevation: float | None) -> dict[str, Any]:
    """The temperature and wind deltas and the freezing-drizzle chance for one feature row."""
    out: dict[str, Any] = {}
    near = nearest_station(models, lat, lon, elevation)
    pooled = models.get("temperature")
    temp = linear(pooled, x) if pooled else 0.0
    if near and near[1].get("temperature"):
        temp = near[2] * linear(near[1]["temperature"], x) + (1 - near[2]) * temp
    if pooled or (near and near[1].get("temperature")):
        out["temperature"] = _clamp(temp, MAX_TEMP_DELTA_C)
    if near and near[1].get("wind"):
        out["wind"] = _clamp(near[2] * linear(near[1]["wind"], x), MAX_WIND_DELTA_KMH)
    ice = models.get("ice")
    if ice and ICE_MIN_C <= x[0] <= ICE_MAX_C:
        p = trees(ice, x)
        out["ice_probability"] = p
        out["ice_risk"] = p >= float(ice.get("threshold", 0.5))
    if near:
        out["station"] = near[0]
    return out


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def valid(models: Any) -> bool:
    return (isinstance(models, dict) and models.get("features") == list(FEATURES)
            and isinstance(models.get("stations"), dict))


async def _load(client: Any) -> None:
    global _models, _loaded_at, _next_try
    try:
        response = await client.get(MODELS_URL, timeout=FETCH_TIMEOUT_S, follow_redirects=True)
        response.raise_for_status()
        data = response.json()
        if not valid(data):
            raise ValueError("models.json does not match this code's features")
        _models, _loaded_at = data, time.time()
        logger.info("ML models loaded: %s, trained %s", len(data["stations"]), data.get("trained_at"))
    except Exception as exc:  # a missing or broken file only means no corrections
        _next_try = time.time() + RETRY_S
        logger.warning("ML models not loaded: %s", exc)


def current(client: Any | None = None) -> dict[str, Any] | None:
    """The models in memory now; starts a refresh in the background when they are old or missing."""
    global _loading
    if not ENABLED:
        return None
    now = time.time()
    stale = _models is None or now - _loaded_at > REFRESH_S
    if stale and client is not None and now >= _next_try and (_loading is None or _loading.done()):
        try:
            _loading = asyncio.get_running_loop().create_task(_load(client))
        except RuntimeError:
            pass
    return _models


def set_for_tests(models: dict[str, Any] | None) -> None:
    global _models, _loaded_at, _next_try, _loading
    _models, _loaded_at, _next_try, _loading = models, time.time() if models else 0.0, 0.0, None


# ---------------------------------------------------------------------------
# Applying to the forecast
# ---------------------------------------------------------------------------

def _utc_hour(local_iso: str, utc_offset_seconds: int) -> int | None:
    try:
        return (datetime.fromisoformat(local_iso) - timedelta(seconds=utc_offset_seconds)).hour
    except ValueError:
        return None


def apply(models: dict[str, Any] | None, om_data: dict[str, Any], hourly: list[dict[str, Any]],
          lat: float, lon: float, *, temperature: bool = True) -> int:
    """Correct the hours in place; returns how many changed.

    Each hour gets ``ml`` = {temperature delta, wind delta, ice chance, the
    airport}; the temperature and the feel move by the same delta (left out
    when ``temperature`` is False, for a cell the verification log already
    corrects), the wind by its own; an hour with a freezing-drizzle risk gets
    ``freezing_drizzle_risk`` and counts as a frost hour.
    """
    if not models or not hourly:
        return 0
    raw = om_data.get("hourly") or {}
    index = {str(t): i for i, t in enumerate(raw.get("time") or [])}
    offset = int(om_data.get("utc_offset_seconds") or 0)
    elevation = om_data.get("elevation")
    changed = 0
    for hour in hourly:
        i = index.get(str(hour.get("time")))
        utc_hour = _utc_hour(str(hour.get("time")), offset)
        if i is None or utc_hour is None:
            continue
        x = hour_features(raw, i, utc_hour, elevation)
        if x is None:
            continue
        fix = corrections(models, x, lat, lon, elevation)
        if not fix:
            continue
        hour["ml"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in fix.items()}
        dt = fix.get("temperature") if temperature else None
        if dt:
            for field in ("temperature", "feels_like"):
                if hour.get(field) is not None:
                    hour[field] = round(float(hour[field]) + dt, 2)
        dw = fix.get("wind")
        if dw and hour.get("wind_speed_kmh") is not None:
            hour["wind_speed_kmh"] = round(max(0.0, float(hour["wind_speed_kmh"]) + dw), 1)
        hour["freezing_drizzle_risk"] = bool(fix.get("ice_risk"))
        changed += 1
    return changed


def as_meta(models: dict[str, Any] | None) -> dict[str, Any] | None:
    """What /meta/scoring says about the loaded models: when, on what, how good."""
    if not models:
        return None
    return {k: models.get(k) for k in ("trained_at", "window", "metrics")} | {
        "stations": sorted((models.get("stations") or {}).keys())}


def load_file(path: str) -> dict[str, Any] | None:
    """A models.json from disk (tests, local runs)."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if valid(data) else None

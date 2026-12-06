"""
Weather data aggregation service.

Fetches data from:
  1. OpenWeatherMap (paid key, detailed forecast & air quality)
  2. Open-Meteo (free, no key, high-resolution European model)
  3. MET Norway / Yr (free, no key, AROME/MetCoOp model, best for Europe)
  4. Pirate Weather (free key, Dark Sky-compatible, NOAA GFS/HRRR)

All sources are normalised to the same schema and then merged so that
each numeric field is the weighted average of the available values,
giving more accurate results than any single source alone.
"""

import asyncio
import json
import logging
import math
import os
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

import anm_nowcast
import arbiter
import value_arbiter
import meteoalarm
import metar
import ml_models
import official_stations
import mtg_lightning
import opera_radar
import calibration
import last_good
import rain_area
import rain_fusion
import road_surface
import sensor_community
import verification
import wet_road

logger = logging.getLogger("motonor.weather")

# ---------------------------------------------------------------------------
# Source URLs
# ---------------------------------------------------------------------------
OWM_BASE = "https://api.openweathermap.org"
OPENMETEO_BASE = "https://api.open-meteo.com/v1/forecast"
GEOCODING_OPENMETEO = "https://geocoding-api.open-meteo.com/v1/search"
OPENMETEO_AIR_BASE = "https://air-quality-api.open-meteo.com/v1/air-quality"
OWM_GEO_URL = f"{OWM_BASE}/geo/1.0/direct"
MET_NO_BASE = "https://api.met.no/weatherapi/locationforecast/2.0/complete"
PIRATE_WEATHER_BASE = "https://api.pirateweather.net/forecast"
WEATHERXM_PRO_BASE = "https://pro.weatherxm.com/api/v1"
NETATMO_TOKEN_URL = "https://api.netatmo.com/oauth2/token"
NETATMO_PUBLICDATA_URL = "https://api.netatmo.com/api/getpublicdata"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _weighted_avg(values: list[float | None], weights: list[float]) -> float | None:
    """Return a weighted average, ignoring None values."""
    total_w = 0.0
    total_v = 0.0
    for v, w in zip(values, weights):
        if v is not None:
            total_v += v * w
            total_w += w
    return round(total_v / total_w, 2) if total_w else None


def _wind_direction_label(degrees: float | None) -> str:
    # Romanian cardinal directions: N=Nord, NE=Nord-Est, E=Est, SE=Sud-Est,
    # S=Sud, SV=Sud-Vest, V=Vest, NV=Nord-Vest
    if degrees is None:
        return "—"
    dirs = ["N", "NE", "E", "SE", "S", "SV", "V", "NV"]
    return dirs[round(degrees / 45) % 8]


def _beaufort(speed_kmh: float | None) -> str:
    if speed_kmh is None:
        return "—"
    mps = speed_kmh / 3.6
    scale = [0.3, 1.5, 3.4, 5.4, 7.9, 10.7, 13.8, 17.1, 20.7, 24.4, 28.4, 32.6]
    for i, threshold in enumerate(scale):
        if mps < threshold:
            return str(i)
    return "12"


# ---------------------------------------------------------------------------
# Moto score model
# ---------------------------------------------------------------------------
# Every number the score depends on lives in the constants below, so the
# /meta/scoring endpoint publishes exactly what the backend uses and the
# frontend never has to keep a hand-maintained copy in sync.

SCORING_MODEL_VERSION = 2

# Label bands, checked top-down: the first threshold the score reaches wins.
MOTO_LABEL_THRESHOLDS: tuple[tuple[str, int], ...] = (
    ("IDEAL", 85),
    ("OK", 60),
    ("ATENȚIE", 40),
    ("EVITĂ", 0),
)

# WMO weather-code families.
LIGHT_RAIN_CODES = frozenset({51, 53, 55, 61, 80})
HEAVY_RAIN_CODES = frozenset({63, 65, 81, 82})
STORM_CODES = frozenset({95, 96, 99})
SNOW_CODES = frozenset({71, 73, 75, 77, 85, 86})
ICE_CODES = frozenset({56, 57, 66, 67})  # freezing drizzle / freezing rain
FOG_CODES = frozenset({45, 48})

# A precipitation-type code (>= 51) only counts when the forecast carries some
# rain risk; with a known low probability and no amount it is a stale code.
STALE_CODE_MIN = 51
CODE_ACTIVE_MIN_PROBABILITY = 20
CODE_ACTIVE_MIN_AMOUNT_MM = 0.1
# "Right now" with no rain gauge nearby: an amount below this (the "urme" band)
# that the hour's sources give under CODE_ACTIVE_MIN_PROBABILITY is one
# provider's noise, not rain. OpenWeatherMap's current block in particular
# follows radar echoes that never reach the ground (anomalous propagation on
# cold, stable evenings) and reports "moderate rain" with a fraction of a mm
# while every other source, and the airport next door, says dry. Without this
# the blend kept ~0.2 mm, which kept OWM's rain code alive (above the stale
# amount) and drew rain, "Urme" and a wet road on a dry evening.
UNBACKED_TRACE_MAX_MM_H = 0.5
# An airport this close that reports no precipitation right now (its observer
# or sensor looks at the sky every 30 minutes) is a witness: a trace the
# providers give for this moment did not happen. Further away it says little.
AIRPORT_DRY_WITNESS_KM = 10.0
# One satellite flash alone, in air that cannot make thunderstorms, is far more
# often the Lightning Imager's noise (sun glint, a bright cloud edge) than a
# storm: it is not shown. From this many flashes, or with convective air or a
# real chance of rain, it is.
LIGHTNING_MIN_UNCORROBORATED_FLASHES = 2

# A rain code with nothing to measure is a chance, not a fact. Below the stale
# threshold it is not worth a word (the sky is simply grey); from there up to
# this probability it is shown as possible showers rather than as rain, because
# "Ploaie usoara" at 20% and 0 mm is what makes the app cry wolf on a dry day.
RAIN_CHANCE_MAX_PROBABILITY = 60
# Sun behind a shower: the icon for a chance, not the steady-rain one.
RAIN_CHANCE_CODE = 80
# What that state is called, once the air says what kind of rain it would be.
# "Izolate" is the honest part of the convective one: when it does fall, it
# falls on part of the area, and often not on you.
RAIN_CHANCE_DESC = "Ploaie posibilă"
RAIN_CHANCE_DESC_BY_CHARACTER: dict[str, str] = {
    "convective": "Posibile averse izolate",
    "frontal": "Posibilă ploaie slabă",
}
# Measured coverage beats inferred character: CAPE says what kind of rain the
# air would make, the ring around you says how much of it would get wet.
RAIN_CHANCE_DESC_BY_EXTENT: dict[str, str] = {
    rain_area.EXTENT_ISOLATED: "Posibile averse izolate",
    rain_area.EXTENT_SCATTERED: "Posibile averse pe alocuri",
    rain_area.EXTENT_WIDESPREAD: "Posibilă ploaie slabă",
}
# Steady-rain codes and the shower code that says the same amount fell out of a
# convective sky: the icon then matches what you would actually see.
_SHOWER_EQUIVALENT: dict[int, int] = {61: 80, 63: 81, 65: 82}

# --- Rain character: convective or frontal ---------------------------------
# The same 40% means two different afternoons. Convective air (buoyant, high
# CAPE) makes showers: short, heavy, and falling on part of the area, so it
# rains 3 km away and not on you. A frontal deck makes steady light rain over
# everything at once. CAPE in J/kg, from Open-Meteo's hourly fields.
CONVECTIVE_CAPE_MIN = 300.0
FRONTAL_CAPE_MAX = 150.0
# Convection needs the lid off as well: strong inhibition keeps the air capped
# whatever the CAPE says. Open-Meteo reports it as a negative number.
CONVECTION_INHIBITION_MAX = 50.0

# --- Rain: probability x intensity -----------------------------------------
# Hourly amounts (mm/h) below this count as "none".
RAIN_NEGLIGIBLE_MM_H = 0.05
# Intensity bands: (name, lower bound in mm/h, inclusive).
RAIN_INTENSITY_BANDS: tuple[tuple[str, float], ...] = (
    ("urme", RAIN_NEGLIGIBLE_MM_H),
    ("slaba", 0.5),
    ("moderata", 2.5),
    ("puternica", 7.5),
)
RAIN_INTENSITY_ORDER: tuple[str, ...] = ("none", "urme", "slaba", "moderata", "puternica")
# Probability rows of the impact matrix: below the first bound, between the
# two bounds (both inclusive), above the second bound.
RAIN_PROBABILITY_ROW_BOUNDS: tuple[int, int] = (30, 60)
# Rows = probability (< 30 %, 30-60 %, > 60 %); columns = urme, slaba, moderata, puternica.
RAIN_IMPACT_MATRIX: tuple[tuple[str, str, str, str], ...] = (
    ("none", "none", "low", "medium"),
    ("none", "low", "medium", "high"),
    ("low", "medium", "high", "high"),
)
RAIN_IMPACT_CAPS: dict[str, int | None] = {"none": None, "low": 84, "medium": 59, "high": 39}
# Continuous penalty inside the cap: 10 x log2(1 + mm/h) capped at 35 points,
# plus 0.1 points per percent of probability (10 points at 100 %).
RAIN_AMOUNT_PENALTY_SCALE = 10.0
RAIN_AMOUNT_PENALTY_MAX = 35.0
RAIN_PROBABILITY_PENALTY_PER_PCT = 0.1
# When the model expects no measurable amount but the probability is in the
# top row, at least traces are likely: that hour is scored as "urme".
RAIN_HIGH_PROBABILITY_IMPLIES_TRACES = True
# Without any amount, an active rain code implies this intensity.
RAIN_CODE_IMPLIED_INTENSITY: dict[str, str] = {"light": "slaba", "heavy": "moderata"}

# --- Weather-code hazards: (penalty, cap) ----------------------------------
STORM_PENALTY, STORM_CAP = 40, 39
SNOW_PENALTY, SNOW_CAP = 45, 30
ICE_PENALTY, ICE_CAP = 50, 25

# --- Fog / visibility ---------------------------------------------------------
# (visibility upper bound in metres, exclusive; penalty; cap)
VISIBILITY_TIERS: tuple[tuple[int, int, int], ...] = (
    (200, 40, 39),
    (500, 30, 59),
    (1000, 20, 74),
)
# A fog code with good or unknown visibility still costs this much.
FOG_CODE_PENALTY, FOG_CODE_CAP = 15, 84

# --- Wind gusts: (gust above km/h, penalty) --------------------------------
WIND_GUST_PENALTY_TIERS: tuple[tuple[float, int], ...] = ((70, 30), (50, 15), (35, 8))

# --- Temperature (feels-like, °C), tiers ported from the frontend engine ----
# Cold tiers: (feels below, penalty), checked top-down.
COLD_PENALTY_TIERS: tuple[tuple[float, int], ...] = (
    (-5, 50), (0, 40), (5, 28), (10, 15), (14, 5),
)
# Extra penalty below 0 °C feels-like (numb hands, road close to freezing).
SUBZERO_EXTRA_PENALTY = 15
# Heat tiers: (feels above, penalty), checked top-down.
HEAT_PENALTY_TIERS: tuple[tuple[float, int], ...] = ((40, 25), (38, 18), (35, 10))
# Cold and wet together: feels below 5 °C with a rain probability >= 30 %.
COLD_WET_MAX_FEELS, COLD_WET_MIN_PROBABILITY, COLD_WET_PENALTY = 5, 30, 12

# --- Frost / black ice ------------------------------------------------------
# The road (or the air, when the road is unknown) must be at or below this.
FROST_SURFACE_MAX_C = 1.0
# Surface within this many degrees of the dew point: deposition / hoar frost.
FROST_DEWPOINT_MARGIN_C = 1.0
FROST_RISK_CAP = 59

# --- Daily score --------------------------------------------------------------
# Daily score = weighted mix of the mean of the worst quarter of the riding
# hours and the mean of all riding hours, then limited by the rain / storm /
# snow / ice cap that a sustained part (at least a quarter) of those hours
# reach, so one wet hour in an otherwise dry day does not cap the whole day.
DAILY_WORST_HOURS_FRACTION = 0.25
DAILY_WORST_HOURS_WEIGHT = 0.5
DAILY_SUSTAINED_CAP_FRACTION = 0.25
DAILY_HAZARD_FACTORS: tuple[str, ...] = ("rain", "storm", "snow", "ice")
# Fallback for a day without hourly data: assume the daily sum falls within
# this many hours to estimate a peak hourly intensity.
DAILY_SUM_PEAK_HOURS = 4.0
# Daylight fallback when neither is_day nor sunrise/sunset are available.
DEFAULT_DAY_START_HOUR, DEFAULT_DAY_END_HOUR = 7, 20

# WMO codes ordered from least to most severe for riding; used to pick the
# most severe condition of a day across sources.
_CODE_SEVERITY_ORDER: tuple[int, ...] = (
    0, 1, 2, 3, 45, 48, 51, 53, 55, 61, 80, 63, 81, 65, 82,
    71, 77, 85, 73, 75, 86, 56, 57, 66, 67, 95, 96, 99,
)
_CODE_SEVERITY: dict[int, int] = {code: rank for rank, code in enumerate(_CODE_SEVERITY_ORDER)}

_RAIN_IMPACT_RO: dict[str, str] = {
    "none": "neglijabil", "low": "scăzut", "medium": "mediu", "high": "ridicat",
}


def _factor(name: str, penalty: float, cap: int | None, detail: str) -> dict[str, Any]:
    """Build one score_breakdown entry (penalty rounded to whole points)."""
    return {"factor": name, "penalty": int(round(penalty)), "cap": cap, "detail": detail}


def _code_is_stale(
    code: int | None, amount_mm: float | None, probability: float | None
) -> bool:
    """True when a precipitation-type code (>= 51) has no rain risk behind it.

    Models sometimes keep a rain/storm code for an hour that is essentially
    dry. Only a KNOWN low probability together with no measured amount marks
    the code as stale; an unknown probability trusts the code (safety first).
    """
    if code is None or code < STALE_CODE_MIN or probability is None:
        return False
    return (
        probability < CODE_ACTIVE_MIN_PROBABILITY
        and (amount_mm or 0) < CODE_ACTIVE_MIN_AMOUNT_MM
    )


def _rain_intensity(amount_mm_h: float | None) -> str:
    """Classify an hourly amount as none / urme / slaba / moderata / puternica."""
    label = "none"
    if amount_mm_h is None:
        return label
    for name, lower_bound in RAIN_INTENSITY_BANDS:
        if amount_mm_h >= lower_bound:
            label = name
    return label


def _probability_row(probability: float) -> int:
    """Row of the impact matrix: 0 below 30 %, 1 for 30-60 %, 2 above 60 %."""
    low, high = RAIN_PROBABILITY_ROW_BOUNDS
    if probability < low:
        return 0
    if probability <= high:
        return 1
    return 2


def _rain_impact(probability: float, intensity: str) -> str:
    """Look up the impact level (none / low / medium / high) in the matrix."""
    if intensity == "none":
        return "none"
    column = RAIN_INTENSITY_ORDER.index(intensity) - 1
    return RAIN_IMPACT_MATRIX[_probability_row(probability)][column]


def _rain_factor(
    amount_mm: float | None, probability: float | None, code: int | None
) -> dict[str, Any] | None:
    """Rain: continuous penalty, capped by the probability x intensity matrix.

    An unknown probability together with a measurable amount (or an active
    rain code) means it is raining, so it is scored as a certainty.
    """
    intensity = _rain_intensity(amount_mm)
    if amount_mm is None and not _code_is_stale(code, amount_mm, probability):
        if code in LIGHT_RAIN_CODES:
            intensity = RAIN_CODE_IMPLIED_INTENSITY["light"]
        elif code in HEAVY_RAIN_CODES:
            intensity = RAIN_CODE_IMPLIED_INTENSITY["heavy"]

    if probability is None:
        if intensity == "none":
            return None
        prob = 100.0
    else:
        prob = float(max(0.0, min(100.0, probability)))

    scored_intensity = intensity
    if (
        intensity == "none"
        and RAIN_HIGH_PROBABILITY_IMPLIES_TRACES
        and _probability_row(prob) == 2
    ):
        scored_intensity = "urme"

    amount = max(0.0, amount_mm or 0.0)
    penalty = min(RAIN_AMOUNT_PENALTY_MAX, RAIN_AMOUNT_PENALTY_SCALE * math.log2(1 + amount))
    penalty += prob * RAIN_PROBABILITY_PENALTY_PER_PCT
    impact = _rain_impact(prob, scored_intensity)
    amount_text = f"{amount:.1f} mm/h" if amount_mm is not None else "cantitate necunoscută"
    detail = f"probabilitate {prob:.0f}%, {amount_text} ({intensity}) → impact {_RAIN_IMPACT_RO[impact]}"
    return _factor("rain", penalty, RAIN_IMPACT_CAPS[impact], detail)


def _code_hazard_factor(
    code: int | None, amount_mm: float | None, probability: float | None
) -> dict[str, Any] | None:
    """Freezing rain, snow and thunderstorm codes: fixed penalty plus a hard cap."""
    if code is None or _code_is_stale(code, amount_mm, probability):
        return None
    if code in ICE_CODES:
        return _factor("ice", ICE_PENALTY, ICE_CAP, f"polei / precipitații înghețate (cod WMO {code})")
    if code in SNOW_CODES:
        return _factor("snow", SNOW_PENALTY, SNOW_CAP, f"ninsoare (cod WMO {code})")
    if code in STORM_CODES:
        return _factor("storm", STORM_PENALTY, STORM_CAP, f"furtună (cod WMO {code})")
    return None


def _visibility_factor(code: int | None, visibility_m: float | None) -> dict[str, Any] | None:
    """Fog and low visibility. A fog code is never ignored, even when dry."""
    if visibility_m is not None:
        for upper_bound, penalty, cap in VISIBILITY_TIERS:
            if visibility_m < upper_bound:
                return _factor("fog", penalty, cap, f"vizibilitate {visibility_m:.0f} m")
    if code in FOG_CODES:
        seen = f", vizibilitate {visibility_m / 1000:.1f} km" if visibility_m is not None else ""
        return _factor("fog", FOG_CODE_PENALTY, FOG_CODE_CAP, f"ceață (cod WMO {code}){seen}")
    return None


def _wind_penalty(wind_gusts_kmh: float | None) -> int:
    """Penalty for wind gusts (km/h); missing data costs nothing."""
    if wind_gusts_kmh is None:
        return 0
    for threshold, penalty in WIND_GUST_PENALTY_TIERS:
        if wind_gusts_kmh > threshold:
            return penalty
    return 0


def _wind_factor(wind_gusts_kmh: float | None) -> dict[str, Any] | None:
    penalty = _wind_penalty(wind_gusts_kmh)
    if not penalty or wind_gusts_kmh is None:
        return None
    return _factor("wind", penalty, None, f"rafale {wind_gusts_kmh:.0f} km/h")


def _hourly_temperature_penalty(feels_like: float | None) -> int:
    """Cold / heat penalty for a feels-like temperature, sub-zero steps included."""
    if feels_like is None:
        return 0
    for threshold, penalty in COLD_PENALTY_TIERS:
        if feels_like < threshold:
            return penalty + (SUBZERO_EXTRA_PENALTY if feels_like < 0 else 0)
    for threshold, penalty in HEAT_PENALTY_TIERS:
        if feels_like > threshold:
            return penalty
    return 0


def _temperature_factors(
    feels_like: float | None, probability: float | None
) -> list[dict[str, Any]]:
    """Cold or heat factor, plus the cold-and-wet compound factor."""
    factors: list[dict[str, Any]] = []
    if feels_like is None:
        return factors
    penalty = _hourly_temperature_penalty(feels_like)
    if penalty:
        is_cold = feels_like < COLD_PENALTY_TIERS[-1][0]
        detail = f"resimțit {feels_like:.0f} °C" + (" (sub 0 °C)" if feels_like < 0 else "")
        factors.append(_factor("cold" if is_cold else "heat", penalty, None, detail))
    if (
        feels_like < COLD_WET_MAX_FEELS
        and probability is not None
        and probability >= COLD_WET_MIN_PROBABILITY
    ):
        factors.append(_factor(
            "cold_wet", COLD_WET_PENALTY, None,
            f"frig și probabilitate de ploaie {probability:.0f}%",
        ))
    return factors


def _frost_factor(frost_risk: bool) -> dict[str, Any] | None:
    if not frost_risk:
        return None
    return _factor("frost", 0, FROST_RISK_CAP, "risc de gheață / polei pe carosabil")


def _wet_road_factor(state: str | None) -> dict[str, Any] | None:
    """The road still wet after rain, or the first rain after dry days (wet_road.py): a penalty, no cap."""
    if state == wet_road.WET:
        return _factor("wet_road", wet_road.WET_ROAD_PENALTY, None, "carosabil probabil încă ud după ploaie (estimare)")
    if state == wet_road.FIRST_RAIN:
        return _factor("first_rain", wet_road.FIRST_RAIN_PENALTY, None, "prima ploaie după zile uscate: asfalt alunecos (estimare)")
    return None


def _score_with_breakdown(
    feels_like: float | None,
    wind_gusts_kmh: float | None,
    precipitation_mm: float | None,
    weather_code: int | None,
    precipitation_probability: float | None = None,
    *,
    visibility_m: float | None = None,
    frost_risk: bool = False,
    wet_road_state: str | None = None,
) -> tuple[int | None, list[dict[str, Any]]]:
    """Compute the 0-100 moto score and the factors that explain it.

    Score = 100 minus the sum of the factor penalties, then limited by the
    lowest factor cap. Returns (None, []) when there is nothing to score.
    """
    inputs = (
        feels_like, wind_gusts_kmh, precipitation_mm, weather_code,
        precipitation_probability, visibility_m,
    )
    if all(value is None for value in inputs):
        return None, []

    rain = _rain_factor(precipitation_mm, precipitation_probability, weather_code)
    hazard = _code_hazard_factor(weather_code, precipitation_mm, precipitation_probability)
    if rain is not None and hazard is not None:
        # Storm / snow / ice precipitation is the same water the rain factor
        # already counts: the hazard only adds what exceeds the rain penalty
        # (its cap still applies in full).
        hazard["penalty"] = max(0, hazard["penalty"] - rain["penalty"])
    candidates = [
        rain,
        hazard,
        _visibility_factor(weather_code, visibility_m),
        _wind_factor(wind_gusts_kmh),
        *_temperature_factors(feels_like, precipitation_probability),
        _frost_factor(frost_risk),
        _wet_road_factor(wet_road_state),
    ]
    factors = [
        f for f in candidates
        if f is not None and (f["penalty"] > 0 or f["cap"] is not None)
    ]
    score = 100 - sum(f["penalty"] for f in factors)
    caps = [f["cap"] for f in factors if f["cap"] is not None]
    if caps:
        score = min(score, min(caps))
    return max(0, min(100, score)), factors


def _moto_score(
    feels_like: float | None,
    wind_gusts_kmh: float | None,
    precipitation_mm: float | None,
    weather_code: int | None,
    precipitation_probability: float | None = None,
    *,
    visibility_m: float | None = None,
    frost_risk: bool = False,
    wet_road_state: str | None = None,
) -> int | None:
    """
    Compute a 0-100 'moto suitability' score (higher = better riding).
    Returns None when no input at all is available.
    """
    score, _ = _score_with_breakdown(
        feels_like, wind_gusts_kmh, precipitation_mm, weather_code,
        precipitation_probability, visibility_m=visibility_m, frost_risk=frost_risk,
        wet_road_state=wet_road_state,
    )
    return score


def _is_rain_chance_only(
    code: int | None, amount_mm: float | None, probability: float | None
) -> bool:
    """True for a rain code that carries a middling chance and no amount.

    Between the stale threshold and RAIN_CHANCE_MAX_PROBABILITY the models are
    saying rain is possible somewhere around here, not that it rains. Snow, ice
    and storm codes are left alone: those are worth naming even as a chance.
    """
    if code is None or probability is None:
        return False
    if code not in LIGHT_RAIN_CODES and code not in HEAVY_RAIN_CODES:
        return False
    # Below the stale threshold the code is shown as a grey sky, and its words
    # must say the same (not "Ploaie posibilă" under an overcast icon at 0%).
    if _code_is_stale(code, amount_mm, probability):
        return False
    return (
        (amount_mm or 0) < CODE_ACTIVE_MIN_AMOUNT_MM
        and probability <= RAIN_CHANCE_MAX_PROBABILITY
    )


def _ground_code(
    code: int | None, amount_mm: float | None, probability: float | None
) -> int | None:
    """The code the road and the frost risk are judged on: what actually falls.

    A stale code or a rain code that is only a chance puts no water on the
    asphalt, so for the road it is a grey sky (3). Without this a leftover
    snow code at 0% raised the ice warning, and a "possible showers" hour
    was treated as a wet road.
    """
    if _code_is_stale(code, amount_mm, probability):
        return 3
    if _is_rain_chance_only(code, amount_mm, probability):
        return 3
    return code


def _airport_saw_it_dry(obs: dict[str, Any] | None) -> bool:
    """True when a recent METAR within AIRPORT_DRY_WITNESS_KM reports no precipitation.

    metar.nearest already keeps only fresh reports; fog or mist alone is not
    precipitation, so those still count as dry.
    """
    if not obs:
        return False
    distance = _to_float(obs.get("distance_km"))
    if distance is None or distance > AIRPORT_DRY_WITNESS_KM:
        return False
    code = obs.get("wmo_code")
    return code is None or code in FOG_CODES


def _rain_character(cape: float | None, inhibition: float | None) -> str | None:
    """"convective", "frontal", or None when the air does not say.

    Convective means showers you can ride around or wait out: they fall on part
    of the area for twenty minutes. Frontal means everyone gets it, for hours.
    The middle band is left unnamed rather than guessed.
    """
    if cape is None:
        return None
    if cape >= CONVECTIVE_CAPE_MIN:
        # A strong cap holds the air down even with the energy there.
        if inhibition is not None and abs(inhibition) > CONVECTION_INHIBITION_MAX:
            return None
        return "convective"
    if cape <= FRONTAL_CAPE_MAX:
        return "frontal"
    return None


def _effective_display_code(
    code: int | None,
    precipitation_mm: float | None,
    precipitation_probability: float | None = 0,
    character: str | None = None,
) -> int | None:
    """Keep the displayed weather code consistent with the score's de-weight.

    Three states instead of two:
    - a precipitation/storm code with a known probability below 20% AND no
      measured precip is a leftover: it becomes overcast (3), so the icon and
      description never show a storm next to a high (green) score;
    - a rain code up to 60% with nothing to measure becomes the shower code,
      which the description then words as a possibility;
    - anything else stands.
    """
    if code is None:
        return code
    if _code_is_stale(code, precipitation_mm, precipitation_probability):
        return 3
    if _is_rain_chance_only(code, precipitation_mm, precipitation_probability):
        return RAIN_CHANCE_CODE
    # Rain falling out of convective air is showers; the icon should say so.
    if character == "convective":
        return _SHOWER_EQUIVALENT.get(code, code)
    return code


# The light code of each kind the arbiter can say is falling.
VERDICT_KIND_CODE = {"rain": 61, "drizzle": 51, "snow": 71, "ice": 66}


def _code_in_phase(code: int | None, phase: str | None) -> int | None:
    """A rain code turned to snow (or back) when the weighed phase says otherwise."""
    if code is None or phase is None:
        return code
    if phase == "rain":
        return arbiter.SNOW_TO_RAIN.get(code, code)
    if phase == "snow":
        return arbiter.RAIN_TO_SNOW.get(code, code)
    return code


def _display_description(
    code: int | None,
    precipitation_mm: float | None,
    precipitation_probability: float | None = 0,
    character: str | None = None,
    extent: str | None = None,
) -> str:
    """The description for that display code, worded as a chance where it is one."""
    if _is_rain_chance_only(code, precipitation_mm, precipitation_probability):
        if extent:
            return RAIN_CHANCE_DESC_BY_EXTENT.get(extent, RAIN_CHANCE_DESC)
        return RAIN_CHANCE_DESC_BY_CHARACTER.get(character or "", RAIN_CHANCE_DESC)
    return _wmo_desc(
        _effective_display_code(code, precipitation_mm, precipitation_probability, character)
    )


def _most_severe_code(codes: Iterable[int | None]) -> int | None:
    """Return the most severe WMO code of a set (unknown codes rank lowest)."""
    known = [c for c in codes if c is not None]
    if not known:
        return None
    return max(known, key=lambda c: _CODE_SEVERITY.get(c, -1))


def _hour_hazard_cap(hour: dict[str, Any]) -> int | None:
    """Lowest rain / storm / snow / ice cap of one hourly item (None = no cap)."""
    _, factors = _score_with_breakdown(
        hour.get("feels_like"),
        hour.get("wind_gusts_kmh"),
        hour.get("precipitation_mm"),
        hour.get("weather_code"),
        hour.get("precipitation_probability"),
        visibility_m=hour.get("visibility"),
        frost_risk=bool(hour.get("frost_risk")),
    )
    caps = [
        f["cap"] for f in factors
        if f["factor"] in DAILY_HAZARD_FACTORS and f["cap"] is not None
    ]
    return min(caps) if caps else None


def _sustained_hazard_cap(scored_hours: list[dict[str, Any]]) -> int | None:
    """Hazard cap reached by a sustained part of the scored hours (None = no cap).

    The hours' rain / storm / snow / ice caps are sorted from worst to none
    and the cap at index ceil(0.25 x n) - 1 is used: the worst cap that at
    least a quarter of the hours share. With 1-4 hours that is the worst hour.
    """
    if not scored_hours:
        return None
    caps = sorted(
        (_hour_hazard_cap(h) for h in scored_hours),
        key=lambda cap: math.inf if cap is None else cap,
    )
    index = max(1, math.ceil(len(caps) * DAILY_SUSTAINED_CAP_FRACTION)) - 1
    return caps[index]


def _daily_score_from_hours(hours: list[dict[str, Any]]) -> int | None:
    """Daily score from the riding hours: weight the worst hours, cap by sustained hazards."""
    scored = [h for h in hours if h.get("moto_score") is not None]
    if not scored:
        return None
    scores = sorted(h["moto_score"] for h in scored)
    worst_count = max(1, math.ceil(len(scores) * DAILY_WORST_HOURS_FRACTION))
    worst_mean = sum(scores[:worst_count]) / worst_count
    all_mean = sum(scores) / len(scores)
    score = DAILY_WORST_HOURS_WEIGHT * worst_mean + (1 - DAILY_WORST_HOURS_WEIGHT) * all_mean
    cap = _sustained_hazard_cap(scored)
    if cap is not None:
        score = min(score, cap)
    return max(0, min(100, round(score)))


def _daylight_display_code(hours: list[dict[str, Any]]) -> int | None:
    """Most severe display code of the scored daylight hours (None if there are none).

    Uses the same stale-code rule as the score, so a dry hour's leftover rain
    code does not drive the day's icon.
    """
    return _most_severe_code(
        _effective_display_code(
            h.get("weather_code"), h.get("precipitation_mm"), h.get("precipitation_probability")
        )
        for h in hours
        if h.get("is_day") and h.get("moto_score") is not None
    )


def _riding_hours(day_hours: list[dict[str, Any]], now_local: str | None) -> list[dict[str, Any]]:
    """Hours a daily score describes: daylight ones, and for today only those ahead.

    ``now_local`` ("YYYY-MM-DDTHH:MM", location time) is given only for today.
    Falls back to the remaining (or all) hours when no daylight hour is left.
    """
    candidates = day_hours
    if now_local is not None:
        ahead = [h for h in day_hours if str(h.get("time", "")) >= now_local[:13]]
        candidates = ahead or day_hours
    daylight = [h for h in candidates if h.get("is_day")]
    return daylight or candidates


def _moto_score_daily(
    feels_min: float | None,
    feels_max: float | None,
    wind_gusts_kmh: float | None,
    precipitation_mm_day: float | None,
    weather_code: int | None,
    precipitation_probability: float | None = None,
) -> int | None:
    """
    Daily 0-100 moto score from daily aggregates only.

    Fallback for days without hourly data: the daily sum is turned into an
    estimated peak hourly intensity and scored with the hourly model, using
    the average feels-like (or the maximum on hot days).
    """
    known = [v for v in (feels_min, feels_max) if v is not None]
    feels = sum(known) / len(known) if known else None
    if feels_max is not None and feels_max > HEAT_PENALTY_TIERS[-1][0]:
        feels = feels_max
    peak_mm_h = (
        precipitation_mm_day / DAILY_SUM_PEAK_HOURS
        if precipitation_mm_day is not None else None
    )
    return _moto_score(feels, wind_gusts_kmh, peak_mm_h, weather_code, precipitation_probability)


def _moto_label(score: int | None) -> str | None:
    """Map a score to IDEAL / OK / ATENȚIE / EVITĂ (None when not computable)."""
    if score is None:
        return None
    for label, threshold in MOTO_LABEL_THRESHOLDS:
        if score >= threshold:
            return label
    return MOTO_LABEL_THRESHOLDS[-1][0]


def scoring_metadata() -> dict[str, Any]:
    """Describe the score model for GET /meta/scoring (same numbers as above)."""
    low, high = RAIN_PROBABILITY_ROW_BOUNDS
    bands: list[dict[str, Any]] = [
        {"name": "none", "min_mm_h": 0.0, "max_mm_h": RAIN_INTENSITY_BANDS[0][1]},
    ]
    for index, (name, lower_bound) in enumerate(RAIN_INTENSITY_BANDS):
        upper_bound = (
            RAIN_INTENSITY_BANDS[index + 1][1] if index + 1 < len(RAIN_INTENSITY_BANDS) else None
        )
        bands.append({"name": name, "min_mm_h": lower_bound, "max_mm_h": upper_bound})

    def _hazard(codes: frozenset[int], penalty: int, cap: int) -> dict[str, Any]:
        return {"codes": sorted(codes), "penalty": penalty, "cap": cap}

    return {
        "version": SCORING_MODEL_VERSION,
        "labels": [
            {"label": label, "min_score": threshold}
            for label, threshold in MOTO_LABEL_THRESHOLDS
        ],
        "rain": {
            "intensity_bands": bands,  # min inclusive, max exclusive, null = open
            "probability_rows": [
                {"row": 0, "label": f"<{low}%", "min_pct": 0, "max_pct_exclusive": low},
                {"row": 1, "label": f"{low}-{high}%", "min_pct": low, "max_pct_inclusive": high},
                {"row": 2, "label": f">{high}%", "min_pct_exclusive": high, "max_pct": 100},
            ],
            "impact_matrix": {
                "columns": list(RAIN_INTENSITY_ORDER[1:]),
                "rows": [list(row) for row in RAIN_IMPACT_MATRIX],
            },
            "impact_caps": dict(RAIN_IMPACT_CAPS),
            "amount_penalty": {
                "formula": "min(max, scale * log2(1 + mm_h))",
                "scale": RAIN_AMOUNT_PENALTY_SCALE,
                "max": RAIN_AMOUNT_PENALTY_MAX,
            },
            "probability_penalty_per_pct": RAIN_PROBABILITY_PENALTY_PER_PCT,
            "high_probability_implies_traces": RAIN_HIGH_PROBABILITY_IMPLIES_TRACES,
            "unknown_probability_with_rain_pct": 100,
            "code_implied_intensity": dict(RAIN_CODE_IMPLIED_INTENSITY),
        },
        "stale_code_rule": {
            "codes_from": STALE_CODE_MIN,
            "min_probability_pct": CODE_ACTIVE_MIN_PROBABILITY,
            "min_amount_mm": CODE_ACTIVE_MIN_AMOUNT_MM,
        },
        # A trace under max_amount_mm that the sources give under
        # max_probability_pct is noise: the hour reads dry (amount 0).
        "unbacked_trace_rule": {
            "max_amount_mm": UNBACKED_TRACE_MAX_MM_H,
            "max_probability_pct": CODE_ACTIVE_MIN_PROBABILITY,
        },
        # What the verification log has taught us so far, and whether it has.
        "calibration": calibration.current(rain_fusion.WEIGHTS).as_meta(),
        "ml": ml_models.as_meta(ml_models.current()),
        # Convective air makes showers on part of the area; a frontal deck rains
        # on everything. CAPE in J/kg, inhibition as an absolute value.
        "rain_character_rule": {
            "convective_cape_min": CONVECTIVE_CAPE_MIN,
            "frontal_cape_max": FRONTAL_CAPE_MAX,
            "inhibition_max": CONVECTION_INHIBITION_MAX,
        },
        # Above the stale rule: a rain code with a chance but nothing to measure
        # is shown as possible showers, not as rain.
        "rain_chance_rule": {
            "codes": sorted(LIGHT_RAIN_CODES | HEAVY_RAIN_CODES),
            "max_probability_pct": RAIN_CHANCE_MAX_PROBABILITY,
            "max_amount_mm": CODE_ACTIVE_MIN_AMOUNT_MM,
            "display_code": RAIN_CHANCE_CODE,
        },
        "hazards": {
            "storm": _hazard(STORM_CODES, STORM_PENALTY, STORM_CAP),
            "snow": _hazard(SNOW_CODES, SNOW_PENALTY, SNOW_CAP),
            "ice": _hazard(ICE_CODES, ICE_PENALTY, ICE_CAP),
            "fog": {
                **_hazard(FOG_CODES, FOG_CODE_PENALTY, FOG_CODE_CAP),
                "visibility_tiers": [
                    {"below_m": bound, "penalty": penalty, "cap": cap}
                    for bound, penalty, cap in VISIBILITY_TIERS
                ],
            },
        },
        "wind_gust_tiers": [
            {"above_kmh": threshold, "penalty": penalty}
            for threshold, penalty in WIND_GUST_PENALTY_TIERS
        ],
        "temperature": {
            "cold_tiers": [
                {"feels_below_c": threshold, "penalty": penalty}
                for threshold, penalty in COLD_PENALTY_TIERS
            ],
            "subzero_extra_penalty": SUBZERO_EXTRA_PENALTY,
            "heat_tiers": [
                {"feels_above_c": threshold, "penalty": penalty}
                for threshold, penalty in HEAT_PENALTY_TIERS
            ],
            "cold_wet": {
                "feels_below_c": COLD_WET_MAX_FEELS,
                "min_probability_pct": COLD_WET_MIN_PROBABILITY,
                "penalty": COLD_WET_PENALTY,
            },
        },
        "frost": {
            "surface_max_c": FROST_SURFACE_MAX_C,
            "dewpoint_margin_c": FROST_DEWPOINT_MARGIN_C,
            "cap": FROST_RISK_CAP,
        },
        # The road still wet after rain, and the first rain after dry days (wet_road.py).
        "wet_road": wet_road.metadata(),
        # The asphalt's temperature from its heat balance (road_surface.py).
        "road_surface": road_surface.metadata(),
        "daily": {
            "worst_hours_fraction": DAILY_WORST_HOURS_FRACTION,
            "worst_hours_weight": DAILY_WORST_HOURS_WEIGHT,
            "hazard_factors": list(DAILY_HAZARD_FACTORS),
            "sustained_cap_fraction": DAILY_SUSTAINED_CAP_FRACTION,
            "sustained_cap_rule": "caps sorted worst first; cap at index ceil(fraction * n) - 1",
            "hours": "daylight hours (sunrise to sunset); for today only the hours still ahead",
            "weather_code": "most severe display code of the scored daylight hours; "
                            "whole day across sources when no daylight hour is scored",
        },
        "confidence": {
            "models": list(ENSEMBLE_MODELS),
            "variables": list(ENSEMBLE_VARIABLES),
            "min_models": ENSEMBLE_MIN_MODELS,
            "blend": {
                "seamless_weight": ENSEMBLE_SEAMLESS_WEIGHT,
                "model_mean_weight": ENSEMBLE_MODEL_WEIGHT,
                "median_variables": sorted(ENSEMBLE_MEDIAN_VARIABLES),
                "weather_code": "severity-ranked vote of the models, the seamless blend "
                                "voting with its weight; the middle vote wins",
            },
            "measured_bias": {
                "fade_hours": BIAS_FADE_HOURS,
                "limits": {hour_field: limit for _, hour_field, limit in BIAS_FIELDS},
                "rule": "station minus forecast for the current hour, carried to the next "
                        "hours with a weight falling linearly from 1 to 0",
            },
            "station_altitude": {
                "lapse_rate_c_per_m": LAPSE_RATE_C_PER_M,
                "max_correction_c": MAX_ALTITUDE_CORRECTION_C,
            },
            "spread_max": {
                "high": dict(ENSEMBLE_HIGH_SPREAD),
                "medium": dict(ENSEMBLE_MEDIUM_SPREAD),
            },
            "rule": "spread is max - min across the models for that hour; "
                    "the worst variable decides the level, and anything above "
                    "the medium limits is low",
        },
    }


def _road_surface_temp(
    air_temp: float | None,
    humidity: float | None,
    weather_code: int | None,
    precipitation_mm: float | None,
    is_day: bool | None = None,
) -> float | None:
    """
    Estimate road surface temperature.
    Dark asphalt absorbs solar radiation — on sunny days it can be
    significantly warmer than the air. Wet roads approach air temp.
    At night there is no solar gain: under a clear sky the asphalt radiates
    heat away and ends up colder than the air, which is exactly when black
    ice forms. ``is_day=None`` (unknown) keeps the daytime estimate.
    """
    if air_temp is None:
        return None

    t = air_temp
    h = humidity or 60
    code = weather_code or 0
    p = precipitation_mm or 0
    night = is_day is False

    if p > 0.5 or code in (51, 53, 55, 61, 63, 65, 80, 81, 82, 95, 96, 99):
        # Wet road — evaporative cooling, close to air temp
        road_temp = t - 1.0
    elif code in SNOW_CODES:
        # Snow — insulating layer, road near air temp
        road_temp = t
    elif code in FOG_CODES:
        # Fog — high humidity, reduced solar
        road_temp = t - 0.5
    elif night:
        if code in (0, 1):
            # Clear night — strong radiative cooling of the asphalt
            road_temp = t - 1.5
        elif code == 2:
            road_temp = t - 0.5
        else:
            # Clouds keep some of the ground's stored heat
            road_temp = t + 0.5
    elif code in (0, 1):
        # Clear sky — dark asphalt strongly absorbs solar radiation
        road_temp = t + 9.0 if t > 15 else t + 4.0
    elif code == 2:
        # Partly cloudy
        road_temp = t + 4.0
    elif code == 3:
        # Overcast
        road_temp = t + 1.0
    else:
        road_temp = t + 1.0

    # High humidity reduces the solar heating effect (daytime only)
    if not night and h > 85 and p < 0.2:
        road_temp -= 2.0

    return round(road_temp, 1)


def _apparent_temperature(
    temp_c: float | None, humidity_pct: float | None, wind_kmh: float | None
) -> float | None:
    """The real feel of the air: Steadman's apparent temperature, without the sun.

    The formula Open-Meteo itself uses for apparent_temperature (Australian
    Bureau of Meteorology): AT = T + 0.33 e - 0.70 v - 4.00, with the water
    vapour pressure e in hPa and the 10 m wind v in m/s. Computed here from the
    final temperature, humidity and wind, so a station that moves the
    temperature moves the real feel with it.
    """
    if temp_c is None or humidity_pct is None or wind_kmh is None:
        return None
    t = float(temp_c)
    rh = max(0.0, min(100.0, float(humidity_pct)))
    vapour_hpa = rh / 100.0 * 6.105 * math.exp(17.27 * t / (237.7 + t))
    wind_ms = max(0.0, float(wind_kmh)) / 3.6
    return round(t + 0.33 * vapour_hpa - 0.70 * wind_ms - 4.00, 2)


def _dew_point_c(temp_c: float | None, humidity_pct: float | None) -> float | None:
    """Dew point from air temperature and relative humidity (Magnus formula)."""
    if temp_c is None or humidity_pct is None or humidity_pct <= 0:
        return None
    a, b = 17.62, 243.12
    gamma = math.log(min(humidity_pct, 100.0) / 100.0) + a * temp_c / (b + temp_c)
    return round(b * gamma / (a - gamma), 1)


def _frost_risk(
    air_temp: float | None,
    road_temp: float | None,
    dew_point: float | None,
    precipitation_mm: float | None,
    weather_code: int | None,
) -> bool:
    """Risk of ice / hoar frost on the road surface.

    Needs a surface (road, else air) at or below ~1 °C plus a source of
    moisture: freezing / frozen precipitation codes, a wet road, or a surface
    at or below the dew point (+margin), where water vapour deposits as frost.
    Rain is NOT required: clear, humid nights are the classic black-ice case.
    """
    surface = road_temp if road_temp is not None else air_temp
    if surface is None or surface > FROST_SURFACE_MAX_C:
        return False
    if weather_code in ICE_CODES or weather_code in SNOW_CODES or weather_code == 48:
        return True
    if (precipitation_mm or 0) >= RAIN_NEGLIGIBLE_MM_H:
        return True
    if dew_point is not None:
        return surface <= dew_point + FROST_DEWPOINT_MARGIN_C
    # No humidity information: a surface below zero is treated as a risk.
    return surface <= 0.0


def _sun_times_by_date(om_data: dict) -> dict[str, tuple[str, str]]:
    """Map local date -> (sunrise, sunset) local ISO strings from Open-Meteo daily."""
    daily = om_data.get("daily") or {}
    result: dict[str, tuple[str, str]] = {}
    for date, sunrise, sunset in zip(
        daily.get("time") or [], daily.get("sunrise") or [], daily.get("sunset") or []
    ):
        if date and sunrise and sunset:
            result[date] = (sunrise[:16], sunset[:16])
    return result


def _hour_is_day(
    is_day_value: Any, time_iso: str, sun_by_date: dict[str, tuple[str, str]]
) -> bool:
    """Daylight flag for one local timestamp.

    Uses Open-Meteo's is_day when present, else sunrise/sunset of that date,
    else a fixed 07:00-20:00 window.
    """
    if is_day_value is not None:
        return bool(is_day_value)
    sun = sun_by_date.get(time_iso[:10])
    if sun is not None:
        return sun[0] <= time_iso[:16] < sun[1]
    try:
        hour = int(time_iso[11:13])
    except ValueError:
        return True
    return DEFAULT_DAY_START_HOUR <= hour < DEFAULT_DAY_END_HOUR


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in km between two points."""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Open-Meteo WMO weather-code → (description, emoji)
# ---------------------------------------------------------------------------
_WMO_MAP: dict[int, tuple[str, str]] = {
    0: ("Cer senin", "☀️"),
    1: ("Predominant senin", "🌤️"),
    2: ("Parțial înnorat", "⛅"),
    3: ("Înnorat", "☁️"),
    45: ("Ceață", "🌫️"),
    48: ("Ceață cu chiciură", "🌫️"),
    51: ("Burniță ușoară", "🌦️"),
    53: ("Burniță moderată", "🌦️"),
    55: ("Burniță densă", "🌧️"),
    56: ("Burniță înghețată ușoară", "🧊"),
    57: ("Burniță înghețată densă", "🧊"),
    61: ("Ploaie ușoară", "🌧️"),
    63: ("Ploaie moderată", "🌧️"),
    65: ("Ploaie torențială", "🌧️"),
    66: ("Ploaie înghețată ușoară (polei)", "🧊"),
    67: ("Ploaie înghețată puternică (polei)", "🧊"),
    71: ("Ninsoare ușoară", "🌨️"),
    73: ("Ninsoare moderată", "❄️"),
    75: ("Ninsoare puternică", "❄️"),
    77: ("Grăunțe de zăpadă", "🌨️"),
    80: ("Averse ușoare", "🌦️"),
    81: ("Averse moderate", "🌧️"),
    82: ("Averse violente", "⛈️"),
    85: ("Averse de ninsoare ușoare", "🌨️"),
    86: ("Averse de ninsoare puternice", "❄️"),
    95: ("Furtună", "⛈️"),
    96: ("Furtună cu grindină", "⛈️"),
    99: ("Furtună puternică cu grindină", "⛈️"),
}


def _wmo_desc(code: int | None) -> str:
    if code is None:
        return "—"
    return _WMO_MAP.get(code, ("—", "🌡️"))[0]


def _wmo_icon(code: int | None) -> str:
    if code is None:
        return "🌡️"
    return _WMO_MAP.get(code, ("—", "🌡️"))[1]


# ---------------------------------------------------------------------------
# OWM weather-condition id → WMO-like code (approximate mapping)
# ---------------------------------------------------------------------------
def _owm_id_to_wmo(owm_id: int) -> int | None:
    """Best-effort mapping of OWM condition IDs to WMO codes."""
    if 200 <= owm_id < 300:
        return 95
    if 300 <= owm_id < 400:
        return 53
    if owm_id in (500,):
        return 61
    if owm_id in (501,):
        return 63
    if 500 <= owm_id < 510:
        return 65
    if owm_id == 511:
        return 66  # freezing rain
    if 510 <= owm_id < 600:
        return 80
    if owm_id in (600,):
        return 71
    if owm_id in (601,):
        return 73
    if 600 <= owm_id < 700:
        return 75
    if owm_id in (741,):
        return 45
    # Mist (701, 1-5 km), smoke, haze, dust, sand, ash, squalls and tornadoes
    # are not fog (under 1 km): calling them "Ceață" was a false fog warning
    # on a merely hazy afternoon. They say nothing about the sky, so the other
    # providers' code decides (see _merge_current).
    if 700 <= owm_id < 800:
        return None
    if owm_id == 800:
        return 0
    if owm_id == 801:
        return 1
    if owm_id == 802:
        return 2
    if owm_id in (803, 804):
        return 3
    return 0


# MET Norway symbol (without _day/_night suffix) → WMO code. MET "sleet" is a
# rain and snow mix (Romanian "lapoviță"); it maps to the snow family so it is
# scored with the snow cap. The "lights..." spellings are MET's own typos.
_MET_SYMBOL_TO_WMO: dict[str, int] = {
    "clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3,
    "fog": 45,
    "lightrain": 61, "rain": 63, "heavyrain": 65,
    "lightrainshowers": 80, "rainshowers": 81, "heavyrainshowers": 82,
    "lightsleet": 71, "sleet": 73, "heavysleet": 75,
    "lightsleetshowers": 85, "sleetshowers": 85, "heavysleetshowers": 86,
    "lightsnow": 71, "snow": 73, "heavysnow": 75,
    "lightsnowshowers": 85, "snowshowers": 85, "heavysnowshowers": 86,
    "lightrainandthunder": 95, "rainandthunder": 95, "heavyrainandthunder": 99,
    "lightrainshowersandthunder": 95, "rainshowersandthunder": 95,
    "heavyrainshowersandthunder": 99,
    "lightsleetandthunder": 95, "sleetandthunder": 95, "heavysleetandthunder": 99,
    "lightssleetshowersandthunder": 95, "sleetshowersandthunder": 95,
    "heavysleetshowersandthunder": 99,
    "lightsnowandthunder": 95, "snowandthunder": 95, "heavysnowandthunder": 99,
    "lightssnowshowersandthunder": 95, "snowshowersandthunder": 95,
    "heavysnowshowersandthunder": 99,
}


def _met_symbol_to_wmo(symbol: str | None) -> int | None:
    """Map MET Norway symbol_code strings to WMO weather codes (None if unknown)."""
    if not symbol:
        return None
    s = symbol
    for suffix in ("_day", "_night", "_polartwilight"):
        if symbol.endswith(suffix):
            s = symbol[: -len(suffix)]
            break
    code = _MET_SYMBOL_TO_WMO.get(s)
    if code is None:
        logger.info("Unknown MET Norway symbol_code %r ignored", symbol)
    return code


def _pw_icon_to_wmo(icon: str | None) -> int | None:
    """Map Pirate Weather (Dark Sky) icon strings to WMO weather codes (None if unknown).

    Dark Sky's "sleet" covers sleet, freezing rain and ice pellets, so it maps
    to light freezing rain (66) and gets the ice cap.
    """
    table = {
        "clear-day": 0, "clear-night": 0,
        "partly-cloudy-day": 2, "partly-cloudy-night": 2,
        "cloudy": 3, "wind": 3, "fog": 45,
        "rain": 63, "sleet": 66, "snow": 73,
    }
    return table.get(icon or "")


# ---------------------------------------------------------------------------
# Shared HTTP client, response cache and time budget
# ---------------------------------------------------------------------------
# MET Norway's terms require an identifying User-Agent (app + contact URL).
DEFAULT_MET_USER_AGENT = "Motonor/1.0 (+https://motonor.bluemouse.cc)"
# The old placeholder default; MET Norway may throttle or block it.
_PLACEHOLDER_USER_AGENT_MARKER = "github.com/user/"

# Time budget (seconds). Optional providers get a short wait; a slower answer
# still completes in the background and fills the cache for the next request.
# Open-Meteo is required, so it gets longer attempts and one retry, and the
# whole aggregation is bounded so the frontend (12 s timeout) gets an answer.
OPTIONAL_PROVIDER_BUDGET_S = 3.5
OPTIONAL_PROVIDER_HTTP_TIMEOUT_S = 8.0
OPENMETEO_ATTEMPT_TIMEOUT_S = 6.0
OPENMETEO_ATTEMPTS = 2
OPENMETEO_RETRY_DELAY_S = 0.5
WEATHER_TOTAL_BUDGET_S = 8.0

# Cache: coordinates rounded to this grid (~5 km) share an entry.
CACHE_COORD_STEP_DEG = 0.05
# Weight of the citizens' sensors' median in the current blend (Netatmo has 1.3).
COMMUNITY_SENSORS_WEIGHT = 0.8
TTL_OPENMETEO_S = 12 * 60
TTL_OWM_S = 12 * 60
TTL_AIR_QUALITY_S = 30 * 60
TTL_MET_DEFAULT_S = 30 * 60
TTL_MET_MIN_S = 60
TTL_MET_MAX_S = 2 * 3600
TTL_PIRATE_S = 30 * 60
TTL_ENSEMBLE_S = 30 * 60
# Ensemble systems run every 6-12 hours; an hour-old answer is as good as a new one.
TTL_RAIN_ENSEMBLE_S = 60 * 60
# The shape of a rain area moves slower than its timing.
TTL_RAIN_AREA_S = 30 * 60
# Coverage is only used for the wording of the next couple of days.
RAIN_AREA_DAYS = 2
# The rain of the past days moves only once an hour, as the newest hour fills in.
TTL_PAST_RAIN_S = 30 * 60
# Sensor.Community gives the readings of the last five minutes.
TTL_COMMUNITY_S = 5 * 60
# Ensemble runs beyond a week add size, not skill, to a riding forecast.
RAIN_ENSEMBLE_MAX_DAYS = 7
TTL_METEOALARM_S = 10 * 60
# Stations report hourly and airports every 30 minutes; nowcasting warnings last under two hours.
TTL_STATIONS_S = 10 * 60
TTL_METAR_S = 10 * 60
TTL_ANM_NOWCAST_S = 5 * 60
# Weight of an official station's reading in the current-conditions blend
# (models weigh about 1, a Netatmo citizen station 1.3).
OFFICIAL_STATION_WEIGHT = 2.0
TTL_GEOCODE_S = 24 * 3600
FORECAST_CACHE_MAX_ENTRIES = 400
GEOCODE_CACHE_MAX_ENTRIES = 1000

_DEFAULT_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_shared_client: httpx.AsyncClient | None = None
_shared_client_loop: asyncio.AbstractEventLoop | None = None


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Register the app-wide client created in main.py's lifespan (None clears it)."""
    global _shared_client, _shared_client_loop
    _shared_client = client
    try:
        _shared_client_loop = asyncio.get_running_loop() if client is not None else None
    except RuntimeError:
        _shared_client_loop = None


def _ml_client() -> httpx.AsyncClient | None:
    """The app-wide client, for ml_models' background refresh (None in tests and scripts)."""
    shared = _shared_client
    return shared if shared is not None and not shared.is_closed else None


@asynccontextmanager
async def http_client_scope() -> AsyncIterator[httpx.AsyncClient]:
    """Yield the shared client when usable here, else a short-lived one.

    The fallback covers tests, scripts and callers running on another event
    loop (an AsyncClient must not be shared across event loops).
    """
    shared = _shared_client
    if (
        shared is not None
        and not shared.is_closed
        and _shared_client_loop in (None, asyncio.get_running_loop())
    ):
        yield shared
        return
    async with httpx.AsyncClient(timeout=_DEFAULT_HTTP_TIMEOUT) as client:
        yield client


class _TTLCache:
    """Bounded in-process LRU cache with per-entry TTL and single-flight fetches.

    Concurrent requests for the same key share one upstream call. Only
    non-None values are stored, so a failing provider is retried next time.
    """

    def __init__(self, name: str, max_entries: int) -> None:
        self.name = name
        self.max_entries = max_entries
        self._entries: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._inflight: dict[Hashable, asyncio.Task] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()
        self._inflight.clear()

    def get(self, key: Hashable) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return value

    def put(self, key: Hashable, value: Any, ttl_s: float) -> None:
        if value is None or ttl_s <= 0:
            return
        self._entries[key] = (time.monotonic() + ttl_s, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def _task_for(
        self, key: Hashable, fetch: Callable[[], Awaitable[tuple[Any, float]]]
    ) -> asyncio.Task:
        """Return the in-flight fetch for ``key`` or start one (single-flight)."""
        loop = asyncio.get_running_loop()
        task = self._inflight.get(key)
        if task is not None and not task.done() and task.get_loop() is loop:
            return task
        task = loop.create_task(self._run_fetch(key, fetch))
        task.add_done_callback(_consume_background_result)
        self._inflight[key] = task
        return task

    async def _run_fetch(
        self, key: Hashable, fetch: Callable[[], Awaitable[tuple[Any, float]]]
    ) -> Any:
        try:
            value, ttl_s = await fetch()
            self.put(key, value, ttl_s)
            return value
        finally:
            if self._inflight.get(key) is asyncio.current_task():
                del self._inflight[key]

    async def get_or_fetch(
        self,
        key: Hashable,
        fetch: Callable[[], Awaitable[tuple[Any, float]]],
        wait_s: float | None = None,
    ) -> Any | None:
        """Return the cached value, or fetch it once for all concurrent callers.

        ``fetch`` returns (value, ttl_seconds). With ``wait_s`` the caller stops
        waiting after that many seconds (TimeoutError) while the fetch keeps
        running and still fills the cache.
        """
        cached = self.get(key)
        if cached is not None:
            return cached
        task = self._task_for(key, fetch)
        if wait_s is None:
            return await asyncio.shield(task)
        return await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)


_forecast_cache = _TTLCache("forecast", FORECAST_CACHE_MAX_ENTRIES)
_geocode_cache = _TTLCache("geocode", GEOCODE_CACHE_MAX_ENTRIES)


def clear_caches() -> None:
    """Drop every cached provider and geocoding response (used by tests)."""
    _forecast_cache.clear()
    _geocode_cache.clear()
    _last_good.clear()
    last_good.reset_for_tests()
    global _metar_last
    _metar_last = None


def _coord_key(lat: float, lon: float) -> tuple[float, float]:
    """Round coordinates to the cache grid so nearby requests share entries."""
    step = CACHE_COORD_STEP_DEG
    return (round(round(lat / step) * step, 4), round(round(lon / step) * step, 4))


def _describe_error(exc: BaseException) -> str:
    """Short error description that never includes a URL (keys can live in URLs)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _consume_background_result(task: asyncio.Future) -> None:
    """Retrieve a finished task's outcome so a failure nobody awaited is not lost."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug("Background provider task failed: %s", _describe_error(exc))


async def _await_optional(name: str, awaitable: Awaitable[Any]) -> Any | None:
    """Wait up to the optional-provider budget; None on timeout or failure.

    The task is shielded, so a slow provider keeps running in the background
    (and fills its own cache) instead of being cancelled.
    """
    task = asyncio.ensure_future(awaitable)
    task.add_done_callback(_consume_background_result)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=OPTIONAL_PROVIDER_BUDGET_S)
    except TimeoutError:
        logger.info("%s did not answer within %.1fs; continuing without it",
                    name, OPTIONAL_PROVIDER_BUDGET_S)
    except Exception as exc:
        logger.warning("%s failed: %s", name, _describe_error(exc))
    return None


async def _cached_optional(
    name: str, key: Hashable, fetch: Callable[[], Awaitable[tuple[Any, float]]],
    wait_s: float | None = None,
) -> Any | None:
    """Cached optional provider bounded by the optional-provider budget (or ``wait_s``)."""
    wait_s = OPTIONAL_PROVIDER_BUDGET_S if wait_s is None else wait_s
    try:
        return await _forecast_cache.get_or_fetch(key, fetch, wait_s=wait_s)
    except TimeoutError:
        logger.info("%s did not answer within %.1fs; continuing without it", name, wait_s)
    except Exception as exc:
        logger.warning("%s failed: %s", name, _describe_error(exc))
    return None


# The airports are the arbiter's surest witness of what falls now, and the
# only one that sees fine snow or drizzle. aviationweather.gov sometimes takes
# 3-6 s, and on a cold start the general budget dropped them: Bucharest, 6 Dec
# 14:05, LRBS -SN and the first answer after a deploy had no airport at all.
# They get the fetch's own timeout, and the last list this process read stands
# in when a refresh fails (metar.within/nearest still drop stale reports).
METAR_BUDGET_S = metar.FETCH_TIMEOUT_S + 0.5
_metar_last: list[dict[str, Any]] | None = None


# A fresh process has no last list, and that is when the fetch is slowest
# (Rahova, 6 Dec 21:10: the first answer after a deploy still had no airport
# while both reported -SN). The list is also kept in Turso (last_good, under
# its own cell) and read in parallel with the fetch while the process has none.
METAR_STORE_CELL = "metar"
# An answer with no fresh report is asked again after this, not after TTL_METAR_S.
METAR_RETRY_TTL_S = 60
# After this long without a fresh list from the data API, the text server is asked too.
METAR_TEXT_AFTER_S = 2.5


async def _metar_reports(client: httpx.AsyncClient, user_agent: str) -> list[dict[str, Any]] | None:
    global _metar_last
    stored_task = asyncio.ensure_future(last_good.load(METAR_STORE_CELL, 0)) if _metar_last is None else None

    async def from_api() -> tuple[Any, float]:
        found = await metar.fetch(client, user_agent)
        # Nothing fresh in it (an empty answer, an outage): asked again soon.
        return found, TTL_METAR_S if metar.fresh(found) else METAR_RETRY_TTL_S

    async def from_text() -> tuple[Any, float]:
        found = await metar.fetch_text(client, user_agent)
        return found, TTL_METAR_S if metar.fresh(found) else METAR_RETRY_TTL_S

    # The data API first; when it has not answered with something fresh after
    # METAR_TEXT_AFTER_S, the text server is asked alongside it, and the first
    # fresh list wins. Both stay inside METAR_BUDGET_S.
    api = asyncio.ensure_future(_cached_optional("METAR", ("metar",), from_api, wait_s=METAR_BUDGET_S))
    await asyncio.wait({api}, timeout=METAR_TEXT_AFTER_S)
    reports = api.result() if api.done() else None
    if not metar.fresh(reports):
        text = asyncio.ensure_future(_cached_optional(
            "METAR text", ("metar-text",), from_text, wait_s=METAR_BUDGET_S - METAR_TEXT_AFTER_S))
        pending = {text} | ({api} if not api.done() else set())
        while pending and not metar.fresh(reports):
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                found = task.result()
                if metar.fresh(found) or reports is None:
                    reports = found
    if metar.fresh(reports):
        if stored_task is not None:
            stored_task.cancel()
        _metar_last = reports
        last_good.remember(METAR_STORE_CELL, 0, time.time(), {"reports": reports})
        return reports
    if stored_task is not None:
        try:
            stored = await stored_task
        except Exception:  # the safety net must never cost the answer
            stored = None
        kept = (stored[1] or {}).get("reports") if stored else None
        if isinstance(kept, list) and metar.fresh(kept):
            _metar_last = kept
    if metar.fresh(_metar_last):
        return _metar_last
    return reports if reports is not None else _metar_last


def _resolve_met_user_agent(explicit: str | None) -> str:
    """MET Norway User-Agent: explicit value, else MET_NORWAY_USER_AGENT, else default.

    A leftover placeholder identifier is replaced by the default.
    """
    for candidate in (explicit, os.getenv("MET_NORWAY_USER_AGENT")):
        if candidate and _PLACEHOLDER_USER_AGENT_MARKER not in candidate:
            return candidate
    return DEFAULT_MET_USER_AGENT


def _ttl_from_expires(expires_header: str | None) -> float:
    """Seconds until an HTTP Expires date (clamped); the default when absent/invalid."""
    if not expires_header:
        return TTL_MET_DEFAULT_S
    try:
        expires_at = parsedate_to_datetime(expires_header)
    except (TypeError, ValueError):
        return TTL_MET_DEFAULT_S
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    seconds = (expires_at - datetime.now(timezone.utc)).total_seconds()
    return min(max(seconds, TTL_MET_MIN_S), TTL_MET_MAX_S)


# ---------------------------------------------------------------------------
# Geocoding
# ---------------------------------------------------------------------------
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_HEADERS = {"User-Agent": "Motonor/1.0 (motonor@bluemouse.cc)"}
# Nominatim's usage policy allows at most one request per second.
NOMINATIM_MIN_INTERVAL_S = 1.1
_nominatim_lock: asyncio.Lock | None = None
_nominatim_lock_loop: asyncio.AbstractEventLoop | None = None
_nominatim_last_call: float = 0.0


def _ascii_fold(s: str) -> str:
    """Lower-case and strip diacritics ('Răsmirești' → 'rasmiresti')."""
    return unicodedata.normalize("NFD", s.lower()).encode("ascii", "ignore").decode()


def _get_nominatim_lock() -> asyncio.Lock:
    """Lock (one per event loop) that serialises Nominatim calls."""
    global _nominatim_lock, _nominatim_lock_loop
    loop = asyncio.get_running_loop()
    if _nominatim_lock is None or _nominatim_lock_loop is not loop:
        _nominatim_lock = asyncio.Lock()
        _nominatim_lock_loop = loop
    return _nominatim_lock


async def _nominatim_search(
    client: httpx.AsyncClient, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """Query Nominatim, keeping NOMINATIM_MIN_INTERVAL_S between requests.

    Raises RuntimeError on transport errors and non-200 answers (429 too), so
    an outage is reported as such instead of "location not found".
    """
    global _nominatim_last_call
    async with _get_nominatim_lock():
        wait_s = _nominatim_last_call + NOMINATIM_MIN_INTERVAL_S - time.monotonic()
        if wait_s > 0:
            await asyncio.sleep(wait_s)
        try:
            resp = await client.get(NOMINATIM_URL, params=params,
                                    headers=NOMINATIM_HEADERS, timeout=8)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Nominatim unreachable: {type(exc).__name__}") from exc
        finally:
            _nominatim_last_call = time.monotonic()
    if resp.status_code != 200:
        raise RuntimeError(f"Nominatim HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError("Nominatim returned invalid JSON") from exc
    return data if isinstance(data, list) else []


async def _geocode_wikidata(village: str, county: str, client: httpx.AsyncClient) -> dict[str, Any] | None:
    """Last-resort geocoder using Wikidata's fuzzy entity search.

    Handles Romanian village names where OSM spelling differs from what the
    user typed (e.g. 'razmiresti' → 'Răsmirești'). Wikidata search tolerates
    diacritics and minor spelling variants. Returns None when nothing matches
    and raises RuntimeError when Wikidata cannot be reached.
    """
    try:
        resp = await client.get(
            WIKIDATA_API,
            params={"action": "wbsearchentities", "search": f"{village} {county}",
                    "language": "ro", "format": "json", "limit": 10},
            timeout=10,
        )
        resp.raise_for_status()
        items = resp.json().get("search", [])
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("geocode: Wikidata search failed: %s", _describe_error(exc))
        raise RuntimeError("Wikidata geocoding unavailable") from exc

    county_folded = _ascii_fold(county)
    for item in items:
        if county_folded not in _ascii_fold(item.get("description", "")):
            continue
        qid = item.get("id")
        if not qid:
            continue
        try:
            ent_resp = await client.get(
                WIKIDATA_API,
                params={"action": "wbgetentities", "ids": qid,
                        "props": "claims|labels", "format": "json"},
                timeout=10,
            )
            ent_resp.raise_for_status()
            ent = ent_resp.json()["entities"][qid]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("geocode: Wikidata entity lookup failed: %s", _describe_error(exc))
            raise RuntimeError("Wikidata geocoding unavailable") from exc
        try:
            val = ent["claims"]["P625"][0]["mainsnak"]["datavalue"]["value"]
            lat, lon = float(val["latitude"]), float(val["longitude"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue  # entity without usable coordinates
        name = ent.get("labels", {}).get("ro", {}).get("value", village)
        return {"lat": lat, "lon": lon, "name": name, "country": "RO", "timezone": "auto"}
    return None


async def geocode_city(city: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Return {lat, lon, name, country} for a city name, cached for 24 hours.

    Raises ValueError when the place is not found and RuntimeError when the
    geocoding services are unreachable. Concurrent lookups of the same name
    share one upstream call.
    """
    key = ("geocode", unicodedata.normalize("NFC", city.strip().casefold()))

    async def fetch() -> tuple[dict[str, Any], float]:
        return await _geocode_uncached(city, client), TTL_GEOCODE_S

    return await _geocode_cache.get_or_fetch(key, fetch)


async def _geocode_uncached(city: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Resolve a city name without the cache.

    Strategy:
    1. Open-Meteo geocoding (fast, good for cities)
    2. Nominatim free-text + county filter for "village, county" queries
    3. Wikidata fallback for fuzzy village name matching (county queries only)
    4. Nominatim free-text, Romania only
    5. Nominatim free-text, worldwide
    """
    # Track the last upstream transport error so a genuine service outage maps to
    # a 502 (via RuntimeError) instead of masquerading as a 404 "city not found".
    last_error: Exception | None = None

    # 1. Try Open-Meteo first (GeoNames — fast, good for known cities).
    # Skip when query has a comma (user specified county hint) — Open-Meteo
    # ignores county context and will return the first alphabetical match,
    # which may be in the wrong county.
    if "," not in city:
        try:
            resp = await client.get(
                GEOCODING_OPENMETEO,
                params={"name": city, "count": 1, "language": "ro"},
                timeout=8,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("results"):
                r = data["results"][0]
                return {
                    "lat": r["latitude"],
                    "lon": r["longitude"],
                    "name": r.get("name", city),
                    "country": r.get("country_code", ""),
                    "timezone": r.get("timezone", "auto"),
                }
        except Exception as exc:
            last_error = exc
            logger.warning("geocode: Open-Meteo lookup failed: %s", _describe_error(exc))

    # 2. Nominatim free-text with county filter (for "village, county" queries).
    # Structured params (city=, state=, county=) don't reliably match Romanian
    # OSM admin levels, so we fetch broadly with addressdetails and filter.
    if "," in city:
        parts = [p.strip() for p in city.split(",", 1)]
        village_part, county_part = parts[0], parts[1]
        try:
            rows = await _nominatim_search(client, {
                "q": f"{village_part} {county_part}", "countrycodes": "ro",
                "format": "json", "limit": 20, "addressdetails": 1,
            })
            county_folded = _ascii_fold(county_part)
            matched = [
                r for r in rows
                if county_folded in _ascii_fold(r.get("address", {}).get("county", ""))
                or county_folded in _ascii_fold(r.get("address", {}).get("state", ""))
            ]
            if matched:
                r = matched[0]
                display = r.get("display_name", city).split(",")[0].strip()
                return {"lat": float(r["lat"]), "lon": float(r["lon"]),
                        "name": display, "country": "RO", "timezone": "auto"}
        except (RuntimeError, KeyError, TypeError, ValueError) as exc:
            last_error = exc
            logger.warning("geocode: Nominatim county lookup failed: %s", exc)

        # 3. Wikidata fallback — handles spelling variants OSM can't match
        # (e.g. 'razmiresti' → 'Răsmirești', diacritics, z/s differences)
        try:
            wd = await _geocode_wikidata(village_part, county_part, client)
        except RuntimeError as exc:
            last_error = exc
            wd = None
        if wd:
            return wd
        if last_error is not None:
            raise RuntimeError("Geocoding service temporarily unavailable") from last_error
        raise ValueError(
            f"Locația '{village_part}' nu a fost găsită în județul '{county_part}'."
        )

    # 4. Nominatim free-text, Romania only
    try:
        data = await _nominatim_search(client, {
            "q": city, "countrycodes": "ro", "format": "json", "limit": 1, "addressdetails": 0,
        })
        if data:
            r = data[0]
            display = r.get("display_name", city).split(",")[0].strip()
            return {"lat": float(r["lat"]), "lon": float(r["lon"]),
                    "name": display, "country": "RO", "timezone": "auto"}
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        last_error = exc
        logger.warning("geocode: Nominatim RO lookup failed: %s", exc)

    # 5. Nominatim free-text, worldwide
    try:
        data = await _nominatim_search(client, {
            "q": city, "format": "json", "limit": 1, "addressdetails": 0,
        })
        if data:
            r = data[0]
            display = r.get("display_name", city).split(",")[0].strip()
            country = r.get("display_name", "").split(",")[-1].strip()
            return {"lat": float(r["lat"]), "lon": float(r["lon"]),
                    "name": display, "country": country, "timezone": "auto"}
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        last_error = exc
        logger.warning("geocode: Nominatim worldwide lookup failed: %s", exc)

    if last_error is not None:
        raise RuntimeError("Geocoding service temporarily unavailable") from last_error
    raise ValueError(f"Locația '{city}' nu a fost găsită.")


# ---------------------------------------------------------------------------
# Fetch from Open-Meteo
# ---------------------------------------------------------------------------

async def _fetch_openmeteo(
    lat: float, lon: float, client: httpx.AsyncClient, forecast_days: int = 7
) -> dict[str, Any]:
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": (
            "temperature_2m,apparent_temperature,relative_humidity_2m,"
            "wind_speed_10m,wind_gusts_10m,wind_direction_10m,"
            "precipitation,weather_code,surface_pressure,pressure_msl,visibility,is_day"
        ),
        "hourly": (
            "temperature_2m,apparent_temperature,precipitation_probability,"
            "precipitation,weather_code,wind_speed_10m,wind_gusts_10m,wind_direction_10m,"
            "uv_index,relative_humidity_2m,surface_pressure,pressure_msl,dew_point_2m,"
            "cloud_cover,visibility,is_day,cape,convective_inhibition,"
            # For the asphalt's heat balance (road_surface.py).
            "shortwave_radiation,cloud_cover_low,cloud_cover_mid,cloud_cover_high,"
            "soil_temperature_0cm,soil_temperature_54cm,"
            # The air above, for the corrections learned from the airports (ml_models.py).
            "temperature_925hPa,temperature_850hPa,relative_humidity_925hPa,relative_humidity_850hPa"
        ),
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "apparent_temperature_max,apparent_temperature_min,"
            "precipitation_sum,wind_speed_10m_max,wind_gusts_10m_max,"
            "precipitation_probability_max,sunrise,sunset"
        ),
        "timezone": "auto",
        "forecast_days": min(max(int(forecast_days), 1), 16),
        "wind_speed_unit": "kmh",
    }
    # Open-Meteo is the primary source — every other part of the response
    # (hourly, daily, the current block) is built on it. A transient timeout
    # or network blip would otherwise fail the whole /weather request, so
    # retry once before giving up. Each attempt has a hard deadline so the
    # whole request stays inside WEATHER_TOTAL_BUDGET_S. Real API errors
    # (4xx / error body) are raised immediately since a retry would not help.
    last_exc: Exception | None = None
    for attempt in range(OPENMETEO_ATTEMPTS):
        try:
            resp = await asyncio.wait_for(
                client.get(OPENMETEO_BASE, params=params, timeout=OPENMETEO_ATTEMPT_TIMEOUT_S),
                timeout=OPENMETEO_ATTEMPT_TIMEOUT_S,
            )
            if resp.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"Open-Meteo {resp.status_code}", request=resp.request, response=resp
                )
            if not resp.is_success:
                reason: str = resp.text[:200]
                try:
                    reason = resp.json().get("reason", reason)
                except (ValueError, AttributeError):
                    pass  # body is not a JSON object; keep the raw text
                raise ValueError(f"Open-Meteo error {resp.status_code}: {reason}")
            data = resp.json()
            if data.get("error"):
                raise ValueError(f"Open-Meteo error: {data.get('reason', 'unknown error')}")
            return data
        except (httpx.TransportError, httpx.HTTPStatusError, TimeoutError) as exc:
            last_exc = exc
            logger.warning("Open-Meteo attempt %d/%d failed: %s",
                           attempt + 1, OPENMETEO_ATTEMPTS, _describe_error(exc))
            if attempt < OPENMETEO_ATTEMPTS - 1:
                await asyncio.sleep(OPENMETEO_RETRY_DELAY_S)
    raise ValueError(
        f"Open-Meteo unreachable after {OPENMETEO_ATTEMPTS} attempts: "
        f"{_describe_error(last_exc) if last_exc else 'unknown error'}"
    ) from last_exc


# ---------------------------------------------------------------------------
# Model ensemble (Open-Meteo, several national models)
# ---------------------------------------------------------------------------
# Open-Meteo's default answer is its "seamless" blend, already curated per
# region. Asking the same endpoint for the individual national models costs one
# more request and no API key, and gives two things the blend alone cannot: a
# mean that does not depend on a single centre, and the spread between the
# models, which is the honest measure of how sure the forecast is.

ENSEMBLE_MODELS: tuple[str, ...] = (
    "ecmwf_ifs",              # ECMWF, Reading (HRES, 9 km, open data)
    "icon_seamless",          # DWD, Offenbach
    "gfs_seamless",           # NOAA, College Park
    "meteofrance_seamless",   # Météo-France, Toulouse
    "ukmo_seamless",          # Met Office, Exeter
    "gem_seamless",           # Environment Canada, Montreal
    # ECMWF's machine learning model (AIFS Single, 0.25 degrees, open data,
    # operational since 2025). No gusts: it votes on the other variables.
    "ecmwf_aifs025_single",
)

ENSEMBLE_VARIABLES: tuple[str, ...] = (
    "temperature_2m",
    "apparent_temperature",
    "precipitation",
    "wind_speed_10m",
    "wind_gusts_10m",
    "weather_code",
    # The asphalt's heat balance: the models' sun and cloud set the range of the
    # road's temperature, their ground surface is a witness (road_surface.py).
    "shortwave_radiation",
    "cloud_cover",
    "soil_temperature_0cm",
)

# Rain is skewed: one model with a 4 mm/h shower and four dry ones average to a
# drizzle nobody forecast. The median keeps the answer most models give.
ENSEMBLE_MEDIAN_VARIABLES = frozenset({"precipitation"})
# Weather codes are categories; they are voted on (see _consensus_code), never averaged.
ENSEMBLE_CATEGORICAL_VARIABLES = frozenset({"weather_code"})
# A model "gives rain" for an hour from this amount on (the same bar a rain code needs).
ENSEMBLE_WET_MM = CODE_ACTIVE_MIN_AMOUNT_MM

# The seamless blend keeps twice the weight of the raw model mean: it is a
# curated product, not just another member.
ENSEMBLE_SEAMLESS_WEIGHT = 2.0
ENSEMBLE_MODEL_WEIGHT = 1.0

# An hour needs at least this many models before its spread means anything.
ENSEMBLE_MIN_MODELS = 2

# Spread (max - min across the models) up to which an hour still counts as
# agreed. The values are what matters on a bike: 2 °C does not change what you
# wear, 0.5 mm/h does not change whether the road is wet, 10 km/h of gust does
# not change how the bike behaves.
ENSEMBLE_HIGH_SPREAD: dict[str, float] = {
    "temperature_2m": 2.0,
    "precipitation": 0.5,
    "wind_gusts_10m": 10.0,
}
ENSEMBLE_MEDIUM_SPREAD: dict[str, float] = {
    "temperature_2m": 4.0,
    "precipitation": 1.5,
    "wind_gusts_10m": 20.0,
}


async def _fetch_openmeteo_ensemble(
    lat: float, lon: float, client: httpx.AsyncClient, forecast_days: int = 7
) -> dict[str, Any] | None:
    """The same hours from every model in ENSEMBLE_MODELS; None on failure."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": ",".join(ENSEMBLE_VARIABLES),
        "models": ",".join(ENSEMBLE_MODELS),
        "timezone": "auto",
        "forecast_days": min(max(int(forecast_days), 1), 16),
        "wind_speed_unit": "kmh",
    }
    try:
        resp = await client.get(OPENMETEO_BASE, params=params,
                                timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get("error"):
            reason = data.get("reason", "unknown error") if isinstance(data, dict) else "not an object"
            logger.warning("Open-Meteo ensemble error: %s", reason)
            return None
        return data
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Open-Meteo ensemble fetch failed: %s", _describe_error(exc))
        return None


async def _fetch_rain_area(
    lat: float, lon: float, client: httpx.AsyncClient
) -> Any | None:
    """Hourly rain at the centre and on a ring around it, in one request.

    One call carries every coordinate, so the cost is a single round trip. Only
    precipitation is asked for, and only the days the wording needs.
    """
    points = rain_area.ring_points(lat, lon)
    params = {
        "latitude": ",".join(f"{p[0]}" for p in points),
        "longitude": ",".join(f"{p[1]}" for p in points),
        "hourly": "precipitation",
        # The same clock as the main forecast: every point is within 15 km, so
        # they share a timezone and the hour keys line up with the series.
        "timezone": "auto",
        "forecast_days": RAIN_AREA_DAYS,
    }
    try:
        resp = await client.get(OPENMETEO_BASE, params=params,
                                timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            logger.warning("Open-Meteo rain area error: %s", data.get("reason", "unknown error"))
            return None
        return data
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Open-Meteo rain area fetch failed: %s", _describe_error(exc))
        return None


PAST_HOURLY_VARIABLES = (
    "precipitation,temperature_2m,dew_point_2m,wind_speed_10m,weather_code,"
    "shortwave_radiation,cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,"
    "soil_temperature_0cm,soil_temperature_6cm,soil_temperature_18cm,soil_temperature_54cm"
)


async def _fetch_past_rain(
    lat: float, lon: float, client: httpx.AsyncClient
) -> Any | None:
    """The weather of the past days and of today, hour by hour, for the state of the road.

    The rain, for whether the road is wet (wet_road.py), and what heats and
    cools the asphalt, for its temperature (road_surface.py): the column needs
    the days before today to know how much heat it holds. The main forecast
    starts at midnight; this one starts PAST_DAYS earlier.
    """
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": PAST_HOURLY_VARIABLES,
        "timezone": "auto",
        "wind_speed_unit": "kmh",
        "past_days": wet_road.PAST_DAYS,
        "forecast_days": 1,
    }
    try:
        resp = await client.get(OPENMETEO_BASE, params=params,
                                timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            logger.warning("Open-Meteo past rain error: %s", data.get("reason", "unknown error"))
            return None
        return data
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Open-Meteo past rain fetch failed: %s", _describe_error(exc))
        return None


async def _fetch_rain_ensemble(
    lat: float, lon: float, client: httpx.AsyncClient, forecast_days: int = 7
) -> dict[str, Any] | None:
    """Every run of the rain ensembles (see rain_fusion.ENSEMBLE_SYSTEMS); None on failure."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "precipitation",
        "models": ",".join(rain_fusion.ENSEMBLE_SYSTEMS),
        "timezone": "auto",
        "forecast_days": min(max(int(forecast_days), 1), RAIN_ENSEMBLE_MAX_DAYS),
    }
    try:
        resp = await client.get(rain_fusion.ENSEMBLE_API_URL, params=params,
                                timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get("error"):
            reason = data.get("reason", "unknown error") if isinstance(data, dict) else "not an object"
            logger.warning("Open-Meteo rain ensemble error: %s", reason)
            return None
        return data
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Open-Meteo rain ensemble fetch failed: %s", _describe_error(exc))
        return None


def _ensemble_series(hourly: dict[str, Any], variable: str) -> list[list[Any]]:
    """One list per model: Open-Meteo suffixes the key with the model name."""
    series: list[list[Any]] = []
    for key, values in hourly.items():
        if isinstance(values, list) and (key == variable or key.startswith(f"{variable}_")):
            series.append(values)
    return series


def _spread_confidence(spreads: dict[str, float]) -> str:
    """"high", "medium" or "low" — the worst of the variables decides."""
    level = "high"
    for name, spread in spreads.items():
        if name not in ENSEMBLE_HIGH_SPREAD:
            continue
        if spread > ENSEMBLE_MEDIUM_SPREAD[name]:
            return "low"
        if spread > ENSEMBLE_HIGH_SPREAD[name]:
            level = "medium"
    return level


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _ensemble_by_time(ens_data: dict | None) -> dict[str, dict[str, Any]]:
    """Per local hour: the central value of the models, how many answered, and how much they agree.

    "means" holds the mean for smooth variables and the median for rain (see
    ENSEMBLE_MEDIAN_VARIABLES). "codes" lists each model's weather code, and
    "wet_models" / "rain_models" count how many models give rain out of how
    many answered for rain.
    """
    if not isinstance(ens_data, dict):
        return {}
    hourly = ens_data.get("hourly")
    if not isinstance(hourly, dict):
        return {}
    times = hourly.get("time")
    if not isinstance(times, list):
        return {}

    series = {variable: _ensemble_series(hourly, variable) for variable in ENSEMBLE_VARIABLES}
    out: dict[str, dict[str, Any]] = {}
    for i, time_value in enumerate(times):
        means: dict[str, float] = {}
        spreads: dict[str, float] = {}
        ranges: dict[str, tuple[float, float]] = {}
        codes: list[int] = []
        wet_models = rain_models = 0
        models = 0
        for variable, lists in series.items():
            values = [v for v in (_to_float(_safe(lst, i)) for lst in lists) if v is not None]
            if not values:
                continue
            models = max(models, len(values))
            if variable in ENSEMBLE_CATEGORICAL_VARIABLES:
                codes = [int(v) for v in values]
                continue
            if variable in ENSEMBLE_MEDIAN_VARIABLES:
                means[variable] = _median(values)
            else:
                means[variable] = sum(values) / len(values)
            spreads[variable] = max(values) - min(values)
            ranges[variable] = (min(values), max(values))
            if variable == "precipitation":
                rain_models = len(values)
                wet_models = sum(1 for v in values if v >= ENSEMBLE_WET_MM)
        if models < ENSEMBLE_MIN_MODELS:
            continue
        out[str(time_value)] = {
            "means": means,
            "spreads": spreads,
            "ranges": ranges,
            "codes": codes,
            "wet_models": wet_models,
            "rain_models": rain_models,
            "models": models,
            "confidence": _spread_confidence(spreads),
        }
    return out


def _consensus_code(seamless_code: int | None, model_codes: list[int]) -> int | None:
    """The weather code most of the models back.

    Every model votes with its code and Open-Meteo's own blend votes with the
    seamless weight; the votes are ranked by severity and the middle one wins.
    A thunderstorm only one model draws stays a shower, and a dry blend is
    outvoted when most national models give rain. With fewer than
    ENSEMBLE_MIN_MODELS codes the blend's code stands.
    """
    if len(model_codes) < ENSEMBLE_MIN_MODELS:
        return seamless_code
    votes = list(model_codes)
    if seamless_code is not None:
        votes += [seamless_code] * int(ENSEMBLE_SEAMLESS_WEIGHT)
    votes.sort(key=lambda c: _CODE_SEVERITY.get(c, -1))
    return votes[len(votes) // 2]


def _blend_with_model_mean(seamless: float | None, model_mean: float | None) -> float | None:
    """Open-Meteo's own value, pulled toward the mean of the national models."""
    if model_mean is None:
        return seamless
    if seamless is None:
        return round(model_mean, 2)
    return _weighted_avg([seamless, model_mean], [ENSEMBLE_SEAMLESS_WEIGHT, ENSEMBLE_MODEL_WEIGHT])


# ---------------------------------------------------------------------------
# Fetch from OpenWeatherMap
# ---------------------------------------------------------------------------

async def _fetch_owm_json(
    path: str, params: dict[str, Any], client: httpx.AsyncClient, name: str
) -> dict[str, Any] | None:
    """GET an OpenWeatherMap endpoint; None on failure (logged without the URL,
    since the API key travels in the query string)."""
    try:
        resp = await client.get(f"{OWM_BASE}{path}", params=params,
                                timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S)
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("%s fetch failed: %s", name, _describe_error(exc))
        return None


async def _fetch_owm_current(
    lat: float, lon: float, api_key: str, client: httpx.AsyncClient
) -> dict[str, Any] | None:
    if not api_key:
        return None
    return await _fetch_owm_json(
        "/data/2.5/weather",
        {"lat": lat, "lon": lon, "appid": api_key, "units": "metric", "lang": "ro"},
        client, "OWM current",
    )


async def _fetch_owm_forecast(
    lat: float, lon: float, api_key: str, client: httpx.AsyncClient
) -> dict[str, Any] | None:
    if not api_key:
        return None
    return await _fetch_owm_json(
        "/data/2.5/forecast",
        {"lat": lat, "lon": lon, "appid": api_key, "units": "metric", "lang": "ro", "cnt": 40},
        client, "OWM forecast",
    )


async def _fetch_owm_air(
    lat: float, lon: float, api_key: str, client: httpx.AsyncClient
) -> dict[str, Any] | None:
    if not api_key:
        return None
    return await _fetch_owm_json(
        "/data/2.5/air_pollution", {"lat": lat, "lon": lon, "appid": api_key},
        client, "OWM air pollution",
    )


async def _fetch_openmeteo_air_quality(
    lat: float, lon: float, client: httpx.AsyncClient
) -> dict[str, Any] | None:
    try:
        resp = await client.get(
            OPENMETEO_AIR_BASE,
            params={
                "latitude": lat,
                "longitude": lon,
                "hourly": (
                    "pm10,pm2_5,ozone,european_aqi,us_aqi,dust,"
                    "alder_pollen,birch_pollen,grass_pollen,mugwort_pollen,ragweed_pollen"
                ),
                "timezone": "auto",
                # Two days, so the dust outlook still sees 24 hours ahead late in the evening.
                "forecast_days": 2,
            },
            timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S,
        )
        if not resp.is_success:
            logger.warning("Open-Meteo air quality fetch failed: HTTP %s", resp.status_code)
            return None
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Open-Meteo air quality fetch failed: %s", _describe_error(exc))
        return None


async def _fetch_met_norway(
    lat: float, lon: float, client: httpx.AsyncClient, user_agent: str
) -> tuple[dict | None, float]:
    """Fetch MET Norway LocationForecast 2.0 (free, no key, Europe-optimised).

    Returns (data, cache_ttl_seconds); the TTL honours the Expires header as
    MET's terms of service ask.
    """
    try:
        resp = await client.get(
            MET_NO_BASE,
            params={"lat": round(lat, 4), "lon": round(lon, 4)},
            headers={"User-Agent": user_agent},
            timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S,
        )
        if not resp.is_success:
            logger.warning("MET Norway fetch failed: HTTP %s", resp.status_code)
            return None, 0.0
        return resp.json(), _ttl_from_expires(resp.headers.get("Expires"))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("MET Norway fetch failed: %s", _describe_error(exc))
        return None, 0.0


async def _fetch_pirate_weather(
    lat: float, lon: float, api_key: str, client: httpx.AsyncClient
) -> dict | None:
    """Fetch Pirate Weather forecast (Dark Sky-compatible, requires API key)."""
    if not api_key:
        return None
    try:
        resp = await client.get(
            f"{PIRATE_WEATHER_BASE}/{api_key}/{lat:.4f},{lon:.4f}",
            params={"units": "si", "exclude": "minutely,alerts,flags"},
            timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S,
        )
        if not resp.is_success:
            logger.warning("Pirate Weather fetch failed: HTTP %s", resp.status_code)
            return None
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        # Never log the URL: the API key is part of the path.
        logger.warning("Pirate Weather fetch failed: %s", _describe_error(exc))
        return None


# WeatherXM PRO. The plan this app has allows about 500 requests a month (the
# logs of November 2026: some 500 answers on the 1st to the 5th, then "Request
# limit reached" until the month ended, midnight included). So the requests are
# rationed: only the screen of the place being looked at asks (get_weather with
# stations=False, for the forecast of route points, leaves it out), and the app
# spends at most WXM_DAILY_BUDGET requests a UTC day, which lasts the month.
#
# The day's requests are also spread over the hours riders use the app, not
# spent first come first served: by 09:00 on 1 December 2026 the whole day was
# gone. A few are there at once (WXM_BURST, enough to open the app in a new
# area), the rest come in evenly from _WXM_DAY_START_H to _WXM_DAY_END_H UTC
# (06:00 to 22:00 in Romania in winter). And what was asked is kept in the
# database, not only in the memory of one Cloud Run instance: a cold start, a
# second instance or a deploy used to ask for the station list and the reading
# all over again.
WXM_DAILY_BUDGET = 15
WXM_BURST = 3
_WXM_DAY_START_H = 4
_WXM_DAY_END_H = 20
_WXM_NEAR_TTL_S = 7 * 86400
# A reading this old is worth asking for again, when the day's allowance has one.
_WXM_REFRESH_AFTER_S = 30 * 60
# Nearby stations by area (the ~5 km cache cell): cell -> (wall-clock time, active stations).
_wxm_near_cache: dict[tuple, tuple[float, list[dict[str, Any]]]] = {}
# The latest reading by station: station id -> (wall-clock time asked, payload).
_wxm_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
# Requests spent by UTC day, and whether the persisted count was read in this process.
_wxm_spent: dict[str, int] = {}
_wxm_spent_loaded: bool = False
_WXM_SPENT_KEY = "wxm_spent"
_WXM_NEAR_KEY = "wxm_near:{0},{1}"
_WXM_OBS_KEY = "wxm_obs:{0}"
# One ask per area at a time: two screens opening together share one request.
_wxm_locks: dict[tuple, asyncio.Lock] = {}

# Global rate-limit backoff for external APIs (WeatherXM, Netatmo).
# Persisted in the Turso DB (app_state table) so it survives Cloud Run cold
# starts and is shared across instances — a per-instance /tmp file would not.
# Note: stored values are wall-clock Unix timestamps (time.time()), NOT
# monotonic ones, since monotonic clocks are not comparable across processes.
_WXM_BACKOFF_KEY = "wxm_backoff_until"
# The quota is monthly: after a refusal the source is quiet until the first of
# next month, but asks once a day in case it came back sooner (a refused
# request costs nothing). The floor keeps a burst from hammering the API.
_WXM_MIN_BACKOFF_S = 900
_wxm_backoff_until: float = 0.0       # cached wall-clock expiry for this process
_wxm_backoff_loaded: bool = False     # whether persisted state was read this process
# Why the last attempt for a cell gave nothing, so the app can say it instead of
# the catch-all "no data": {cell: {"reason": str, "retry_at": float | None}}.
_wxm_note: dict[tuple, dict[str, Any]] = {}


def _wxm_day(moment: float | None = None) -> str:
    return datetime.fromtimestamp(moment if moment is not None else time.time(), tz=timezone.utc).strftime("%Y-%m-%d")


def _wxm_quota_reset_at(now: float | None = None) -> float:
    """When to ask again after a refusal: the next UTC midnight, as a Unix timestamp."""
    moment = now if now is not None else time.time()
    midnight = (
        datetime.fromtimestamp(moment, tz=timezone.utc) + timedelta(days=1)
    ).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(midnight.timestamp(), moment + _WXM_MIN_BACKOFF_S)


def _wxm_month_reset_at(now: float | None = None) -> float:
    """When the monthly quota comes back: the first of next month, 00:00 UTC."""
    today = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    first = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = first.replace(year=first.year + 1, month=1) if first.month == 12 else first.replace(month=first.month + 1)
    return nxt.timestamp()


def _backoff_read(key: str) -> float:
    """Read a persisted backoff expiry (Unix timestamp) from Turso app_state."""
    try:
        from auth_alerts import get_app_state
        val = get_app_state(key)
        return float(val) if val else 0.0
    except Exception:
        return 0.0


def _backoff_write(key: str, until: float) -> None:
    """Persist a backoff expiry (Unix timestamp) to Turso app_state."""
    try:
        from auth_alerts import set_app_state
        set_app_state(key, str(until))
    except Exception:
        pass


# How much of the other side's own explanation is worth carrying to the screen.
_UPSTREAM_DETAIL_MAX = 120


def _upstream_detail(response: httpx.Response) -> str | None:
    """The API's own message, short enough for a line under the source."""
    try:
        body = response.json()
    except ValueError:
        body = None
    text = None
    if isinstance(body, dict):
        for key in ("message", "detail", "error", "title"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                text = value
                break
    if text is None:
        text = response.text
    text = " ".join((text or "").split())
    if not text:
        return None
    return text[:_UPSTREAM_DETAIL_MAX].rstrip() + ("…" if len(text) > _UPSTREAM_DETAIL_MAX else "")


def _wxm_distance_km(station: dict[str, Any], lat: float, lon: float) -> float:
    """How far a station from stations/near is, in km.

    The API's own distance is used when it gives one (metres); otherwise the
    station's coordinates are measured against the point. A station that says
    neither sorts last rather than pretending to be next door.
    """
    metres = station.get("distance")
    if isinstance(metres, (int, float)):
        return float(metres) / 1000
    location = station.get("location") or {}
    s_lat = _to_float(location.get("lat", station.get("lat")))
    s_lon = _to_float(location.get("lon", station.get("lon")))
    if s_lat is None or s_lon is None:
        return float("inf")
    return _haversine_km(lat, lon, s_lat, s_lon)


def _wxm_allowance(now: float | None = None) -> int:
    """How many of today's requests may be spent by this moment (UTC)."""
    moment = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    hours = moment.hour + moment.minute / 60 + moment.second / 3600
    span = _WXM_DAY_END_H - _WXM_DAY_START_H
    frac = min(1.0, max(0.0, (hours - _WXM_DAY_START_H) / span))
    return min(WXM_DAILY_BUDGET, WXM_BURST + math.floor((WXM_DAILY_BUDGET - WXM_BURST) * frac + 1e-9))


def _wxm_next_request_at(used: int, now: float | None = None) -> float:
    """When the request after `used` becomes available (Unix time)."""
    moment = now if now is not None else time.time()
    if used >= WXM_DAILY_BUDGET:
        return _wxm_quota_reset_at(moment)
    midnight = datetime.fromtimestamp(moment, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    frac = (used + 1 - WXM_BURST) / (WXM_DAILY_BUDGET - WXM_BURST)
    hours = _WXM_DAY_START_H + frac * (_WXM_DAY_END_H - _WXM_DAY_START_H)
    return max(moment, math.ceil(midnight.timestamp() + hours * 3600))


async def _wxm_spent_today() -> int:
    """Requests spent today, read from the database once per process."""
    global _wxm_spent_loaded
    day = _wxm_day()
    if not _wxm_spent_loaded:
        stored = await asyncio.to_thread(_backoff_read_str, _WXM_SPENT_KEY)
        if stored and ":" in stored:
            stored_day, _, count = stored.partition(":")
            if stored_day == day and count.isdigit():
                _wxm_spent[day] = max(_wxm_spent.get(day, 0), int(count))
        _wxm_spent_loaded = True
    return _wxm_spent.get(day, 0)


async def _wxm_take_budget() -> tuple[bool, str | None, float | None]:
    """Spend one request if the day's allowance has one by now.

    Returns (spent, reason, retry_at): reason "budget" when the day's
    requests are all spent, "paced" when the next one only comes later today.
    """
    day = _wxm_day()
    used = await _wxm_spent_today()
    if used >= WXM_DAILY_BUDGET:
        return False, "budget", _wxm_quota_reset_at()
    if used >= _wxm_allowance():
        return False, "paced", _wxm_next_request_at(used)
    _wxm_spent.clear()
    _wxm_spent[day] = used + 1
    await asyncio.to_thread(_backoff_write_str, _WXM_SPENT_KEY, f"{day}:{used + 1}")
    return True, None, None


def _wxm_slim_station(station: dict[str, Any]) -> dict[str, Any]:
    """What is kept of a station from stations/near: enough to pick and name it."""
    return {k: station[k] for k in ("id", "name", "distance", "location", "lat", "lon", "lastDayQod") if k in station}


async def _wxm_load_near(cell: tuple) -> tuple[float, list[dict[str, Any]]] | None:
    """The area's station list, from memory or from the database."""
    near = _wxm_near_cache.get(cell)
    if near is None:
        stored = await asyncio.to_thread(_backoff_read_str, _WXM_NEAR_KEY.format(*cell))
        try:
            data = json.loads(stored) if stored else None
            if isinstance(data, dict) and isinstance(data.get("stations"), list):
                near = (float(data["t"]), [st for st in data["stations"] if isinstance(st, dict)])
                _wxm_near_cache[cell] = near
        except (ValueError, TypeError, KeyError):
            near = None
    if near is not None and time.time() - near[0] >= _WXM_NEAR_TTL_S:
        return None
    return near


async def _wxm_load_reading(station_id: str) -> tuple[float, dict[str, Any] | None] | None:
    """A station's last reading, from memory or from the database."""
    cached = _wxm_cache.get(station_id)
    if cached is not None:
        return cached
    stored = await asyncio.to_thread(_backoff_read_str, _WXM_OBS_KEY.format(station_id))
    try:
        data = json.loads(stored) if stored else None
        if isinstance(data, dict) and "t" in data:
            cached = (float(data["t"]), data.get("payload") if isinstance(data.get("payload"), dict) else None)
            _wxm_cache[station_id] = cached
    except (ValueError, TypeError):
        cached = None
    return cached


def _wxm_reading_age_s(wxm_data: Any) -> float | None:
    """How old a payload's observation is, in seconds; None when undated."""
    if not isinstance(wxm_data, dict):
        return None
    obs = wxm_data.get("observation", wxm_data)
    if not isinstance(obs, dict):
        return None
    observed_at = _parse_observation_time(obs.get("timestamp") or obs.get("ts"))
    if observed_at is None:
        return None
    return (datetime.now(timezone.utc) - observed_at).total_seconds()


async def _fetch_weatherxm(
    lat: float, lon: float, api_key: str, client: httpx.AsyncClient,
    radius_m: int = 20_000,
) -> dict | None:
    """The nearest WeatherXM PRO station's latest observation, within the budget.

    The stations near an area are asked for once a week; a station's reading
    is asked for again once it is _WXM_REFRESH_AFTER_S old and the day's
    allowance has a request left by now. Both are kept in the database, so
    every instance shares them. Without a request to spend, the last reading
    is served while it is young enough to count.
    """
    if not api_key:
        return None
    cell = _coord_key(lat, lon)
    lock = _wxm_locks.setdefault(cell, asyncio.Lock())
    async with lock:
        return await _fetch_weatherxm_locked(lat, lon, api_key, client, radius_m, cell)


async def _fetch_weatherxm_locked(
    lat: float, lon: float, api_key: str, client: httpx.AsyncClient,
    radius_m: int, cell: tuple,
) -> dict | None:
    global _wxm_backoff_until, _wxm_backoff_loaded

    def note(reason: str, retry_at: float | None = None, detail: str | None = None) -> None:
        """Remember why this cell got nothing, for the sources screen."""
        _wxm_note[cell] = {"reason": reason, "retry_at": retry_at, "detail": detail}

    async def rate_limited(response: httpx.Response) -> None:
        global _wxm_backoff_until
        _wxm_backoff_until = _wxm_quota_reset_at()
        # WeatherXM says which limit was hit; that belongs on the screen, not
        # only in a log nobody reads from a phone.
        note("rate-limited", _wxm_month_reset_at(), _upstream_detail(response))
        await asyncio.to_thread(_backoff_write, _WXM_BACKOFF_KEY, _wxm_backoff_until)
        logger.info("WeatherXM refused (limit reached); asking again at %s UTC",
                    datetime.fromtimestamp(_wxm_backoff_until, tz=timezone.utc).isoformat(timespec="minutes"))

    def refused(response: httpx.Response) -> bool:
        """A key the other side will not take is not a network hiccup."""
        if response.status_code not in (401, 403):
            return False
        note("key-rejected", detail=_upstream_detail(response))
        return True

    async def may_ask() -> bool:
        """Not refused lately, and the day's allowance has one now; says why otherwise."""
        if time.time() < _wxm_backoff_until:
            note("rate-limited", _wxm_month_reset_at())
            return False
        spent, reason, retry_at = await _wxm_take_budget()
        if not spent:
            note(reason or "budget", retry_at)
        return spent

    # Load the persisted expiry from Turso once per process, so a cold-started
    # instance inherits it instead of asking again at once.
    if not _wxm_backoff_loaded:
        stored = await asyncio.to_thread(_backoff_read, _WXM_BACKOFF_KEY)
        # Never past the next daily check: an older rule waited a whole day.
        _wxm_backoff_until = min(stored, _wxm_quota_reset_at()) if stored else 0.0
        _wxm_backoff_loaded = True

    try:
        near = await _wxm_load_near(cell)
        if near is None:
            if not await may_ask():
                return None
            resp = await client.get(
                f"{WEATHERXM_PRO_BASE}/stations/near",
                params={"lat": round(lat, 4), "lon": round(lon, 4), "radius": radius_m},
                headers={"X-API-KEY": api_key},
                timeout=10,
            )
            logger.info("WeatherXM stations/near status=%s", resp.status_code)
            if resp.status_code == 429:
                await rate_limited(resp)
                return None
            if refused(resp):
                return None
            if not resp.is_success:
                note(f"http-{resp.status_code}", detail=_upstream_detail(resp))
                return None
            payload = resp.json()
            stations = payload.get("stations", payload) if isinstance(payload, dict) else payload
            active = [_wxm_slim_station(st) for st in stations
                      if isinstance(st, dict) and (st.get("lastDayQod") or 0) > 0]
            near = (time.time(), active)
            _wxm_near_cache[cell] = near
            await asyncio.to_thread(_backoff_write_str, _WXM_NEAR_KEY.format(*cell),
                                    json.dumps({"t": near[0], "stations": active}))
            if not active:
                note("none-nearby" if stations else "no-stations")
                return None
        if not near[1]:
            note("none-nearby")
            return None
        # The nearest one, not whichever the API listed first.
        station = min(near[1], key=lambda st: _wxm_distance_km(st, lat, lon))
        station_id = station.get("id")
        if not station_id:
            note("none-nearby")
            return None

        cached = await _wxm_load_reading(station_id)
        if cached is not None:
            age = _wxm_reading_age_s(cached[1])
            recently_asked = time.time() - cached[0] < _WXM_REFRESH_AFTER_S
            if cached[1] is None and recently_asked:
                return None
            if cached[1] is not None and (recently_asked or (age is not None and age < _WXM_REFRESH_AFTER_S)):
                _wxm_note.pop(cell, None)
                return cached[1]
        if not await may_ask():
            # No request to spend now: the last reading still counts while young enough.
            if cached is not None and cached[1] is not None and not _wxm_observation_is_stale(cached[1]):
                _wxm_note.pop(cell, None)
                return cached[1]
            return None
        obs_resp = await client.get(
            f"{WEATHERXM_PRO_BASE}/stations/{station_id}/latest",
            headers={"X-API-KEY": api_key},
            timeout=10,
        )
        logger.info("WeatherXM latest status=%s", obs_resp.status_code)
        if obs_resp.status_code == 429:
            await rate_limited(obs_resp)
            return None
        if refused(obs_resp):
            return None
        if not obs_resp.is_success:
            note(f"http-{obs_resp.status_code}", detail=_upstream_detail(obs_resp))
            _wxm_cache[station_id] = (time.time(), None)
            return None
        result = obs_resp.json()
        if isinstance(result, dict):
            result.setdefault("station", station)
        _wxm_note.pop(cell, None)
        asked = time.time()
        _wxm_cache[station_id] = (asked, result)
        await asyncio.to_thread(_backoff_write_str, _WXM_OBS_KEY.format(station_id),
                                json.dumps({"t": asked, "payload": result}))
        return result
    except Exception as exc:
        note("error")
        logger.warning("WeatherXM exception: %s", type(exc).__name__)
        return None


_WXM_ICON_TO_WMO: dict[str, int] = {
    "clear-day": 0, "clear-night": 0,
    "partly-cloudy-day": 2, "partly-cloudy-night": 2,
    "cloudy": 3, "wind": 3, "fog": 45,
    "rain": 63, "drizzle": 51, "sleet": 66, "snow": 73,
    "thunderstorm": 95, "hail": 96,
}

# A station reading older than this is not "current" conditions any more.
# The same limit as an airport's METAR: a station reading up to 75 minutes old
# still says what the air is doing, and lets the day's few requests go further.
WXM_MAX_OBSERVATION_AGE_S = 75 * 60


def _to_float(value: Any) -> float | None:
    """Convert a sensor value to float, keeping missing / invalid values as None."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _mps_to_kmh(value: Any) -> float | None:
    """m/s → km/h; a missing value stays None (never 0)."""
    speed = _to_float(value)
    return speed * 3.6 if speed is not None else None


def _parse_observation_time(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or Unix seconds into an aware UTC datetime."""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _wxm_observation_is_stale(wxm_data: Any, now: datetime | None = None) -> bool:
    """True when a WeatherXM payload's observation is too old to use (or undated).

    A cached "no station" result (None) is not stale: it keeps its normal
    cache lifetime.
    """
    if not isinstance(wxm_data, dict):
        return False
    obs = wxm_data.get("observation", wxm_data)
    if not isinstance(obs, dict):
        return True
    observed_at = _parse_observation_time(obs.get("timestamp") or obs.get("ts"))
    if observed_at is None:
        return True
    age_s = ((now or datetime.now(timezone.utc)) - observed_at).total_seconds()
    return age_s > WXM_MAX_OBSERVATION_AGE_S


def _normalize_wxm_current(wxm_data: dict | None, now: datetime | None = None) -> dict | None:
    """Normalise a WeatherXM PRO latest-observation response.

    Missing sensor values stay None, so every field falls back to the model
    blend on its own instead of a 0 overriding all models. Observations older
    than WXM_MAX_OBSERVATION_AGE_S, or without a timestamp, are rejected.
    """
    if not isinstance(wxm_data, dict) or not wxm_data:
        return None
    # Response is wrapped: {"observation": {...}, "health": {...}, "location": {...}}
    obs = wxm_data.get("observation", wxm_data)
    station = wxm_data.get("station") or {}
    if not isinstance(obs, dict):
        return None
    observed_at = _parse_observation_time(obs.get("timestamp") or obs.get("ts"))
    if observed_at is None:
        logger.info("WeatherXM observation without a usable timestamp ignored")
        return None
    age_s = ((now or datetime.now(timezone.utc)) - observed_at).total_seconds()
    if age_s > WXM_MAX_OBSERVATION_AGE_S:
        logger.info("WeatherXM observation is %.0f min old; ignored", age_s / 60)
        return None
    icon = obs.get("icon")
    return {
        "temp": _to_float(obs.get("temperature")),
        "feels_like": _to_float(obs.get("feels_like")),
        "humidity": _to_float(obs.get("humidity")),
        "wind_speed_kmh": _mps_to_kmh(obs.get("wind_speed")),
        "wind_gusts_kmh": _mps_to_kmh(obs.get("wind_gust")),
        "wind_dir": _to_float(obs.get("wind_direction")),
        "pressure": _to_float(obs.get("pressure")),
        "precipitation": _to_float(obs.get("precipitation_rate")),  # mm/h
        "solar_wm2": _to_float(obs.get("solar_irradiance")),
        "wmo_code": _WXM_ICON_TO_WMO.get(icon) if icon else None,
        "observed_at": observed_at.isoformat(),
        # Which station answered, so the sources screen can name it.
        "station": station.get("name") or station.get("id") if isinstance(station, dict) else None,
        "distance_km": (round(float(station["distance"]) / 1000, 1)
                        if isinstance(station, dict) and isinstance(station.get("distance"), (int, float))
                        else None),
    }


# ---------------------------------------------------------------------------
# Netatmo — public personal-weather-station network (physical stations)
# ---------------------------------------------------------------------------
# The public stations around an area (the ~5 km cache cell), shared by every
# request there: cell -> {"at": monotonic time of the last answer or None,
# "stations": the last list or None, "retry_at": monotonic, "task": refresh}.
# Netatmo's server fails often (about one request in four in November 2026:
# 503s, slow answers, a refused token now and then). A failure used to leave
# the area without stations for an hour; now the last list keeps serving
# (readings older than _NETATMO_MAX_AGE still drop out) while a new one is
# asked for in the background, and a failure is tried again after a few minutes.
_netatmo_cache: dict[tuple, dict[str, Any]] = {}
_NETATMO_REFRESH_S = 15 * 60
_NETATMO_RETRY_S = 5 * 60
# Half the side of the box asked for, around the cell's centre (the cell is 0.05 degrees).
_NETATMO_BOX_DEG = 0.07
# Why the last attempt for a cell gave nothing: {cell: {"reason": str, "detail": str | None}}.
_netatmo_note: dict[tuple, dict[str, Any]] = {}

# Rate-limit backoff (Netatmo allows ~500 req/hour — short window, so 1h backoff).
_NETATMO_BACKOFF_KEY = "netatmo_backoff_until"
_NETATMO_BACKOFF_SECS = 3600
_netatmo_backoff_until: float = 0.0
_netatmo_backoff_loaded: bool = False

# OAuth access token cache (Netatmo access tokens live ~3h). The refresh token
# is long-lived; the persisted copy in app_state covers the case where Netatmo
# ever rotates it (it currently returns the same one).
_netatmo_token: str | None = None
_netatmo_token_expiry: float = 0.0  # wall-clock
_NETATMO_REFRESH_KEY = "netatmo_refresh_token"

# Reject station readings older than this (seconds) — stale data is not "current".
_NETATMO_MAX_AGE = 3600


async def _netatmo_access_token(
    client_id: str, client_secret: str, refresh_token: str, client: httpx.AsyncClient,
) -> str | None:
    """Return a valid Netatmo OAuth access token, refreshing it when expired."""
    import time
    global _netatmo_token, _netatmo_token_expiry
    if _netatmo_token and time.time() < _netatmo_token_expiry - 120:
        return _netatmo_token

    import logging
    _log = logging.getLogger("motonor")
    # Prefer a persisted refresh token (handles rotation); fall back to env seed.
    persisted = await asyncio.to_thread(_backoff_read_str, _NETATMO_REFRESH_KEY)
    rt = persisted or refresh_token
    try:
        resp = await client.post(
            NETATMO_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            timeout=10,
        )
        if not resp.is_success:
            _log.warning("Netatmo token refresh status=%s body=%s", resp.status_code, resp.text[:200])
            return None
        data = resp.json()
        _netatmo_token = data.get("access_token")
        _netatmo_token_expiry = time.time() + float(data.get("expires_in", 10800))
        new_rt = data.get("refresh_token")
        if new_rt and new_rt != rt:
            await asyncio.to_thread(_backoff_write, _NETATMO_REFRESH_KEY, new_rt)
        return _netatmo_token
    except Exception as exc:
        _log.warning("Netatmo token exception: %s", exc)
        return None


def _backoff_read_str(key: str) -> str | None:
    """Read a raw string value from Turso app_state (for non-numeric state)."""
    try:
        from auth_alerts import get_app_state
        return get_app_state(key)
    except Exception:
        return None


def _backoff_write_str(key: str, value: str) -> None:
    """Persist a raw string value to Turso app_state; a failure only loses it across instances."""
    try:
        from auth_alerts import set_app_state
        set_app_state(key, value)
    except Exception:
        pass


class _NetatmoFailure(Exception):
    """Why Netatmo gave no stations: unavailable, token or rate-limited, with its own words."""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


async def _netatmo_publicdata(
    cell: tuple[float, float], client_id: str, client_secret: str, refresh_token: str, client: httpx.AsyncClient,
) -> list[dict[str, Any]]:
    """The public stations in the cell's box. A refused token is renewed and the request tried once more."""
    global _netatmo_token, _netatmo_backoff_until
    lat, lon = cell
    params = {
        "lat_ne": round(lat + _NETATMO_BOX_DEG, 4),
        "lon_ne": round(lon + _NETATMO_BOX_DEG, 4),
        "lat_sw": round(lat - _NETATMO_BOX_DEG, 4),
        "lon_sw": round(lon - _NETATMO_BOX_DEG, 4),
        "filter": "true",
    }
    for attempt in (1, 2):
        token = await _netatmo_access_token(client_id, client_secret, refresh_token, client)
        if not token:
            raise _NetatmoFailure("token")
        try:
            resp = await client.get(NETATMO_PUBLICDATA_URL, params=params,
                                    headers={"Authorization": f"Bearer {token}"}, timeout=10)
        except httpx.HTTPError as exc:
            raise _NetatmoFailure("unavailable", type(exc).__name__) from None
        if resp.status_code == 403 and attempt == 1:
            # Another instance may have renewed the token and so retired this one.
            logger.info("Netatmo refused the access token; renewing it")
            _netatmo_token = None
            continue
        if resp.status_code == 429:
            _netatmo_backoff_until = time.time() + _NETATMO_BACKOFF_SECS
            await asyncio.to_thread(_backoff_write, _NETATMO_BACKOFF_KEY, _netatmo_backoff_until)
            logger.info("Netatmo rate-limited; backing off for %d min", _NETATMO_BACKOFF_SECS // 60)
            raise _NetatmoFailure("rate-limited")
        if not resp.is_success:
            raise _NetatmoFailure("unavailable", f"HTTP {resp.status_code}")
        try:
            body = resp.json().get("body", [])
        except ValueError:
            raise _NetatmoFailure("unavailable", "not JSON") from None
        return body if isinstance(body, list) else []
    raise _NetatmoFailure("token", "HTTP 403")


async def _netatmo_refresh(
    cell: tuple[float, float], client_id: str, client_secret: str, refresh_token: str, client: httpx.AsyncClient,
) -> list[dict[str, Any]] | None:
    """Ask for the cell's stations and keep them; on a failure keep the old list and say when to try again."""
    entry = _netatmo_cache[cell]
    try:
        stations = await _netatmo_publicdata(cell, client_id, client_secret, refresh_token, client)
    except _NetatmoFailure as failure:
        entry["retry_at"] = time.monotonic() + _NETATMO_RETRY_S
        _netatmo_note[cell] = {"reason": failure.reason, "detail": failure.detail}
        logger.warning("Netatmo gave no stations (%s%s)", failure.reason, f", {failure.detail}" if failure.detail else "")
        return entry["stations"]
    except Exception as exc:  # never let a surprise end the background refresh silently
        entry["retry_at"] = time.monotonic() + _NETATMO_RETRY_S
        _netatmo_note[cell] = {"reason": "unavailable", "detail": type(exc).__name__}
        logger.warning("Netatmo exception: %s", type(exc).__name__)
        return entry["stations"]
    entry.update({"at": time.monotonic(), "stations": stations, "retry_at": 0.0})
    _netatmo_note.pop(cell, None)
    logger.info("Netatmo getpublicdata stations=%d", len(stations))
    return stations


async def _fetch_netatmo(
    lat: float, lon: float, client_id: str, client_secret: str, refresh_token: str,
    client: httpx.AsyncClient,
) -> dict | None:
    """Public Netatmo stations around (lat, lon).

    Returns {"stations": [...], "ref_lat": lat, "ref_lon": lon}, the stations
    being those of the ~5 km cell the point is in, or None while the cell has
    none yet. A list older than _NETATMO_REFRESH_S is still served while a new
    one is asked for in the background; only the first request of a cell waits.
    """
    if not (client_id and client_secret and refresh_token):
        return None

    global _netatmo_backoff_until, _netatmo_backoff_loaded
    cell = _coord_key(lat, lon)
    mono = time.monotonic()
    entry = _netatmo_cache.setdefault(cell, {"at": None, "stations": None, "retry_at": 0.0, "task": None})

    def answer(stations: list[dict[str, Any]] | None) -> dict | None:
        return {"stations": stations, "ref_lat": lat, "ref_lon": lon} if stations is not None else None

    if entry["stations"] is not None and entry["at"] is not None and mono - entry["at"] < _NETATMO_REFRESH_S:
        return answer(entry["stations"])
    if not _netatmo_backoff_loaded:
        _netatmo_backoff_until = await asyncio.to_thread(_backoff_read, _NETATMO_BACKOFF_KEY)
        _netatmo_backoff_loaded = True
    if time.time() < _netatmo_backoff_until:
        _netatmo_note[cell] = {"reason": "rate-limited", "detail": None, "retry_at": _netatmo_backoff_until}
        return answer(entry["stations"])
    if mono < entry["retry_at"]:
        return answer(entry["stations"])
    task = entry["task"]
    if task is None or task.done():
        task = asyncio.ensure_future(_netatmo_refresh(cell, client_id, client_secret, refresh_token, client))
        task.add_done_callback(_consume_background_result)
        entry["task"] = task
    if entry["stations"] is not None:
        return answer(entry["stations"])
    return answer(await asyncio.shield(task))


def _normalize_netatmo_current(payload: dict | None) -> dict | None:
    """Normalise Netatmo public-station data to the common current-conditions dict.

    Each Netatmo station carries separate modules (temp/humidity, pressure, rain,
    wind) and most stations lack rain/wind add-ons. For every measurement we keep
    the value from the *closest* station that reports it fresh — so temperature
    may come from one station and wind from another, both within the search box.
    """
    if not payload or not payload.get("stations"):
        return None
    import time
    ref_lat = payload["ref_lat"]
    ref_lon = payload["ref_lon"]
    now = time.time()

    # field -> (distance_km, value); keep the nearest fresh reading per field.
    best: dict[str, tuple[float, float]] = {}
    # The station behind the temperature: (distance_km, its place name, when it measured).
    temp_from: tuple[float, str | None, int] | None = None

    def consider(field: str, dist: float, value) -> None:
        if value is None:
            return
        if field not in best or dist < best[field][0]:
            best[field] = (dist, value)

    for st in payload["stations"]:
        loc = (st.get("place") or {}).get("location")
        if not loc or len(loc) != 2:
            continue
        dist = _haversine_km(ref_lat, ref_lon, loc[1], loc[0])
        for module in (st.get("measures") or {}).values():
            # temperature / humidity / pressure modules: timestamp-keyed `res`
            if "res" in module and "type" in module:
                res = module.get("res") or {}
                if not res:
                    continue
                latest_ts = max(res.keys(), key=lambda k: int(k))
                if now - int(latest_ts) > _NETATMO_MAX_AGE:
                    continue
                for typ, val in zip(module["type"], res[latest_ts]):
                    if typ == "temperature":
                        if val is not None and (temp_from is None or dist < temp_from[0]):
                            place = st.get("place") or {}
                            temp_from = (dist, place.get("street") or place.get("city"), int(latest_ts))
                        consider("temp", dist, val)
                    elif typ == "humidity":
                        consider("humidity", dist, val)
                    elif typ == "pressure":
                        consider("pressure", dist, val)
            # rain module
            if "rain_60min" in module:
                if now - module.get("rain_timeutc", 0) <= _NETATMO_MAX_AGE:
                    consider("rain", dist, module.get("rain_60min"))
            # wind module (wind_strength / gust_strength already in km/h)
            if "wind_strength" in module:
                if now - module.get("wind_timeutc", 0) <= _NETATMO_MAX_AGE:
                    consider("wind", dist, module.get("wind_strength"))
                    consider("gust", dist, module.get("gust_strength"))
                    consider("wind_dir", dist, module.get("wind_angle"))

    if "temp" not in best:
        return None  # without a temperature reading the station data is not useful

    def value(field: str):
        return best[field][1] if field in best else None

    return {
        "temp": value("temp"),
        "feels_like": None,            # Netatmo public data has no feels-like
        "humidity": value("humidity"),
        "wind_speed_kmh": value("wind"),
        "wind_gusts_kmh": value("gust"),
        "wind_dir": value("wind_dir"),
        "pressure": value("pressure"),
        "precipitation": value("rain"),
        "wmo_code": None,              # stations report no weather condition/icon
        # The station behind the temperature, for the sources screen.
        "station": temp_from[1] if temp_from else None,
        "distance_km": round(temp_from[0], 1) if temp_from else None,
        # Each field can come from another station: how far each one is.
        "distances_km": {
            key: round(best[field][0], 1)
            for key, field in (("temp", "temp"), ("humidity", "humidity"),
                               ("wind_speed_kmh", "wind"), ("wind_gusts_kmh", "gust"))
            if field in best
        },
        "observed_at": (datetime.fromtimestamp(temp_from[2], tz=timezone.utc).isoformat()
                        if temp_from else None),
    }


def _normalize_met_current(met_data: dict | None) -> dict | None:
    """Extract current conditions from MET Norway timeseries."""
    if not met_data:
        return None
    try:
        ts = met_data["properties"]["timeseries"]
        if not ts:
            return None
        first = ts[0]
        inst = first["data"]["instant"]["details"]
        next_1h = first["data"].get("next_1_hours")
        next_6h = first["data"].get("next_6_hours")
        prec_block = next_1h or next_6h or {}
        symbol = prec_block.get("summary", {}).get("symbol_code")
        prec = _to_float(prec_block.get("details", {}).get("precipitation_amount"))
        if prec is not None and not next_1h and next_6h:
            prec = prec / 6  # a 6-hour total, turned into an hourly rate
        return {
            "temp": inst.get("air_temperature"),
            "humidity": inst.get("relative_humidity"),
            "wind_speed_kmh": _mps_to_kmh(inst.get("wind_speed")),
            # Only MET's gust field is a gust; sustained wind never stands in for it.
            "wind_gusts_kmh": _mps_to_kmh(inst.get("wind_speed_of_gust")),
            "wind_dir": inst.get("wind_from_direction"),
            "pressure": inst.get("air_pressure_at_sea_level"),
            "cloud_cover": _to_float(inst.get("cloud_area_fraction")),
            "precipitation": prec,
            "wmo_code": _met_symbol_to_wmo(symbol),
        }
    except (KeyError, IndexError, TypeError):
        return None


def _normalize_pw_current(pw_data: dict | None) -> dict | None:
    """Extract current conditions from Pirate Weather response (units=si)."""
    if not isinstance(pw_data, dict):
        return None
    cur = pw_data.get("currently", {})
    if not cur:
        return None
    hum = cur.get("humidity")   # 0–1 fraction
    return {
        "temp": cur.get("temperature"),
        "feels_like": cur.get("apparentTemperature"),
        "humidity": (hum * 100) if hum is not None else None,
        "wind_speed_kmh": _mps_to_kmh(cur.get("windSpeed")),   # m/s with units=si
        "wind_gusts_kmh": _mps_to_kmh(cur.get("windGust")),
        "wind_dir": cur.get("windBearing"),
        "pressure": cur.get("pressure"),
        "precipitation": _to_float(cur.get("precipIntensity")),
        "wmo_code": _pw_icon_to_wmo(cur.get("icon")),
        "visibility_km": cur.get("visibility"),
        "cloud_cover": (cur.get("cloudCover") * 100) if isinstance(cur.get("cloudCover"), (int, float)) else None,
    }


# A provider's day is only merged when it covers at least this many hours of
# the local day; partial days (today, the forecast edge) would skew max/min/sum.
MIN_DAY_COVERAGE_HOURS = 18


def _utc_to_local(utc_value: Any, utc_offset_seconds: int) -> datetime | None:
    """Shift a UTC timestamp (ISO string or Unix seconds) to local wall-clock time."""
    parsed = _parse_observation_time(utc_value)
    if parsed is None:
        return None
    return (parsed + timedelta(seconds=utc_offset_seconds)).replace(tzinfo=None)


def _aggregate_met_daily(
    met_data: dict | None, utc_offset_seconds: int = 0
) -> dict[str, dict] | None:
    """Aggregate MET Norway timeseries into per-LOCAL-date summaries.

    MET times are UTC; they are shifted by the location's UTC offset so the
    days line up with Open-Meteo's local daily rows. Days covering fewer than
    MIN_DAY_COVERAGE_HOURS are left out. Gusts come only from
    wind_speed_of_gust, and the day's code is the most severe one.
    """
    if not met_data:
        return None
    try:
        ts = met_data["properties"]["timeseries"]
    except (KeyError, TypeError):
        return None
    by_date: dict[str, list] = {}
    for entry in ts:
        local = _utc_to_local(entry.get("time"), utc_offset_seconds)
        if local is not None:
            by_date.setdefault(local.strftime("%Y-%m-%d"), []).append(entry)
    result: dict[str, dict] = {}
    for date, entries in by_date.items():
        temps, winds, gusts, precs, codes = [], [], [], [], []
        covered_hours = 0
        for entry in entries:
            data = entry.get("data") or {}
            inst = (data.get("instant") or {}).get("details") or {}
            if (t := inst.get("air_temperature")) is not None:
                temps.append(t)
            if (w := inst.get("wind_speed")) is not None:
                winds.append(w * 3.6)
            if (g := inst.get("wind_speed_of_gust")) is not None:
                gusts.append(g * 3.6)
            for blk_key, block_hours in (("next_1_hours", 1), ("next_6_hours", 6)):
                if blk := data.get(blk_key):
                    covered_hours += block_hours
                    amount = (blk.get("details") or {}).get("precipitation_amount")
                    if amount is not None:
                        precs.append(amount)
                    code = _met_symbol_to_wmo((blk.get("summary") or {}).get("symbol_code"))
                    if code is not None:
                        codes.append(code)
                    break
        if covered_hours < MIN_DAY_COVERAGE_HOURS:
            continue
        result[date] = {
            "t_max": max(temps) if temps else None,
            "t_min": min(temps) if temps else None,
            "wind_max_kmh": max(winds) if winds else None,
            "gust_max_kmh": max(gusts) if gusts else None,
            "precipitation_sum": sum(precs) if precs else None,
            "wmo_code": _most_severe_code(codes),
            "coverage_hours": min(covered_hours, 24),
        }
    return result


# ---------------------------------------------------------------------------
# Normalise & merge
# ---------------------------------------------------------------------------

def _local_now_iso(om_data: dict) -> str:
    """Current wall-clock time at the location as "YYYY-MM-DDTHH:MM"."""
    offset = int(om_data.get("utc_offset_seconds") or 0)
    local = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return local.strftime("%Y-%m-%dT%H:%M")


# Saharan dust near the ground (CAMS, µg/m³): above NOTABLE the air is hazy and
# rain falls muddy; above STRONG visibility drops and the air is heavy to breathe.
DUST_NOTABLE_UG = 50.0
DUST_STRONG_UG = 150.0
DUST_LOOKAHEAD_H = 24
# An hour counts as rainy for "muddy rain" at this much rain and this chance.
DUST_RAIN_MM = 0.2
DUST_RAIN_PROBABILITY = 40


def _dust_outlook(om_air: dict | None, om_data: dict, hourly: list[dict]) -> dict[str, Any] | None:
    """
    Saharan dust over the next DUST_LOOKAHEAD_H hours, from CAMS through
    Open-Meteo: the level of the worst hour, when it comes, and the first hour
    that brings rain while the dust is in the air (rain then leaves mud on the
    visor and the bike). None when the air stays clean or nothing is known.
    """
    h = (om_air or {}).get("hourly") or {}
    times = [str(t) for t in h.get("time") or []]
    dust = h.get("dust") or []
    start = _current_hour_index(om_data, times)
    if start is None or not dust:
        return None
    window = [(times[i], _to_float(dust[i])) for i in range(start, min(len(times), len(dust), start + DUST_LOOKAHEAD_H))]
    window = [(t, v) for t, v in window if v is not None]
    if not window:
        return None
    peak_time, peak = max(window, key=lambda item: item[1])
    if peak < DUST_NOTABLE_UG:
        return None
    dusty = {t[:13] for t, v in window if v >= DUST_NOTABLE_UG}
    muddy_rain_at = None
    for hour in hourly:
        slot = str(hour.get("time", ""))
        if slot[:13] not in dusty:
            continue
        mm = _to_float(hour.get("precipitation_mm")) or 0.0
        chance = _to_float(hour.get("precipitation_probability")) or 0.0
        if mm >= DUST_RAIN_MM and chance >= DUST_RAIN_PROBABILITY:
            muddy_rain_at = slot
            break
    return {
        "level": "strong" if peak >= DUST_STRONG_UG else "notable",
        "now_ug": round(window[0][1]) if window[0][0][:13] == times[start][:13] else None,
        "peak_ug": round(peak),
        "peak_time": peak_time,
        "muddy_rain_at": muddy_rain_at,
        "source": "CAMS (Copernicus)",
    }


def _current_hour_index(om_data: dict, hourly_times: list[str]) -> int | None:
    """Index of the hourly slot that CONTAINS the current local time.

    The slot stamped 22:00 is the hour you are living between 22:00 and 22:59,
    so the comparison is on the hour (first 13 characters), never on the
    minute: at 22:15 a minute comparison would skip 22:00 and describe 23:00
    instead. The frontend (currentHourIndex in app/src/lib/format.ts) uses the
    same rule, and the two must agree or the gauge and the timeline contradict
    each other. Falls back to the first slot after now when the current hour is
    missing from the series.
    """
    if not hourly_times:
        return None
    now_local = (om_data.get("current") or {}).get("time") or _local_now_iso(om_data)
    now_hour = now_local[:13]
    for index, slot in enumerate(hourly_times):
        if slot[:13] == now_hour:
            return index
    for index, slot in enumerate(hourly_times):
        if slot[:13] > now_hour:
            return index
    return None


# What the observed block replaces in the hour it belongs to. The amount and
# the probability travel with the score, so the bar's tooltip explains the
# number it shows instead of contradicting it.
_CURRENT_HOUR_FIELDS: tuple[str, ...] = (
    "moto_score", "moto_label", "precipitation_mm", "rain_intensity",
    "precipitation_probability", "weather_code", "icon", "description",
    "road_surface_temp", "road_surface_range", "frost_risk",
)


def _apply_rain_coverage(hourly: list[dict], area_raw: Any | None) -> None:
    """Attach how much of the area each hour's rain covers, and say it, in place.

    Runs before the current block is merged, so the hour being lived can hand
    its extent to the gauge's own wording.
    """
    if not area_raw:
        return
    coverage = rain_area.coverage_by_time(area_raw)
    if not coverage:
        return
    for hour in hourly:
        share = coverage.get(str(hour.get("time")))
        if share is None:
            continue
        extent = rain_area.extent(share)
        hour["rain_coverage"] = share
        hour["rain_extent"] = extent
        hour["description"] = _display_description(
            hour.get("weather_code"),
            hour.get("precipitation_mm"),
            hour.get("precipitation_probability"),
            hour.get("rain_character"),
            extent,
        )


def _past_rain_before(past_raw: Any | None, first_time: str) -> list[tuple[str, float | None]] | None:
    """The past answer's rain for the hours before ``first_time`` as (local time, mm), oldest first; None without it."""
    if not isinstance(past_raw, dict):
        return None
    hourly = past_raw.get("hourly") or {}
    times = hourly.get("time") or []
    values = hourly.get("precipitation") or []
    if not times:
        return None
    return [(str(t), _to_float(_safe(values, i))) for i, t in enumerate(times) if str(t) < first_time]


# Rain that reaches the road wets the air above it too: under real rain the
# relative humidity near the ground climbs well above this. An echo the radar
# sees over air this dry is rain evaporating on the way down, or no rain at all
# (anomalous propagation bends the beam into the ground on cold, stable
# evenings; Bucharest showed 2.2 mm "measured" at 52% humidity, airport CAVOK).
RADAR_RAIN_MIN_HUMIDITY = arbiter.RADAR_MIN_HUMIDITY


def _radar_rain_plausible(hour: dict[str, Any], radar_mm: float | None) -> bool:
    """False when the radar adds rain to an hour whose air was too dry for it to land.

    The radar saying "dry" is always taken (it removes rain the model invented);
    only rain it adds over the model's is checked against the hour's humidity,
    by the arbiter's rule (arbiter.radar_rain_plausible: a light echo needs
    moister air than a real shower). An hour without a humidity value trusts
    the radar.
    """
    if radar_mm is None or radar_mm <= (hour.get("precipitation_mm") or 0):
        return True
    return arbiter.radar_rain_plausible(radar_mm, _to_float(hour.get("relative_humidity")))


def _gauges_saw_dry_hour(*gauges: dict | None) -> bool:
    """True when every gauge that measured the last hour here found no rain.

    The official station's and Netatmo's totals both cover the last full hour,
    the same hour as the radar's newest sum. Rain the radar alone saw in it,
    with each gauge around at 0 mm, did not reach the ground.
    """
    readings = [
        _to_float(g.get("precipitation")) for g in gauges
        if g and _to_float(g.get("precipitation")) is not None
        and (_to_float(g.get("distance_km")) is None or _to_float(g.get("distance_km")) <= 25.0)
    ]
    return bool(readings) and all(r < RAIN_NEGLIGIBLE_MM_H for r in readings)


def _apply_wet_road(hourly: list[dict], past_raw: Any | None, measured: dict[str, float] | None = None) -> None:
    """Mark the hours whose road is still wet, or that bring the first rain after dry days, and rescore them, in place.

    Runs once the rain of every hour is settled (after the fusion), and before
    the current block is merged, so the hour being lived can hand its state to
    the gauge. ``measured`` is the radar's rain of the last hours by local hour
    (opera_radar.local_hours): where it has an hour, it stands for that hour's
    rain instead of the model's. A missing past answer leaves the start of the
    series dry and first rains unknown, never wrong in the other direction.
    """
    if not hourly:
        return
    measured = measured or {}
    past = _past_rain_before(past_raw, str(hourly[0].get("time", "")))
    past_rain = [measured.get(t, mm) for t, mm in past] if past is not None else None
    # Copies, so the radar's hours shape the road's state without changing the forecast shown.
    seen = [
        {**hour, "precipitation_mm": measured[str(hour.get("time"))]}
        if str(hour.get("time")) in measured and _radar_rain_plausible(hour, measured[str(hour.get("time"))])
        else hour
        for hour in hourly
    ]
    for hour, state in zip(hourly, wet_road.road_states(seen, past_rain)):
        hour["wet_road"] = state
        if state is not None:
            _rescore_hour(hour)


def _sync_current_hour(om_data: dict, hourly: list[dict], current: dict) -> None:
    """Give the hour being lived the measured conditions, in place.

    The gauge scores what the sources report right now; the hourly series is
    the models' average for each hour. For the hour you are in those two can
    disagree — a bar reading 90 above a gauge reading 59 — and the screen then
    contradicts itself. The measurement wins for that one hour; every hour
    ahead stays forecast.
    """
    index = _current_hour_index(om_data, [str(h.get("time", "")) for h in hourly])
    if index is None:
        return
    hour = hourly[index]
    for field in _CURRENT_HOUR_FIELDS:
        value = current.get(field)
        if value is not None:
            hour[field] = value


# ---------------------------------------------------------------------------
# Observed precipitation carried into the next hours (persistence)
# ---------------------------------------------------------------------------
# What an observer sees falling now goes on falling for a while: steady snow,
# rain or drizzle from a stratus deck lasts hours, a shower less. The models
# that missed it now (the reason the arbiter had to overrule them) miss it in
# the next hours too, so the hourly row cannot drop back to their 2% at the
# next full hour. The verdict's chance is carried forward, faded per hour; an
# hour the models already make wetter keeps its own. Bucharest, 6 Dec 18:30:
# both airports -SN for five hours, the app "Ninge" now and "Înnorat" 4% at
# the next hour.
PERSIST_STEADY = (0.85, 0.7, 0.5)
PERSIST_SHOWER = (0.5, 0.25)
# From this carried chance on, the hour shows what falls, not just the cloud.
PERSIST_SHOW_AT = 50


def _carry_observed_precip(om_data: dict, hourly: list[dict], current: dict) -> None:
    """Carry an observed rain or snow into the next hours, in place."""
    verdict = ((current.get("verdict") or {}).get("precipitation")) or {}
    if verdict.get("state") != "wet" or not verdict.get("observed"):
        return
    index = _current_hour_index(om_data, [str(h.get("time", "")) for h in hourly])
    if index is None:
        return
    seen = [w.get("code") for w in verdict.get("witnesses") or []
            if w.get("says") == "wet" and w.get("kind") == "observation" and w.get("code") is not None]
    shower = bool(seen) and all(code >= 80 for code in seen)
    kind = verdict.get("kind") or "rain"
    p_now = float(verdict.get("probability") or 0)
    for step, fade in enumerate(PERSIST_SHOWER if shower else PERSIST_STEADY, start=1):
        if index + step >= len(hourly):
            break
        hour = hourly[index + step]
        carried = round(p_now * fade)
        if carried <= (hour.get("precipitation_probability") or 0):
            continue
        hour["precipitation_probability"] = carried
        hour["persisted"] = True
        code = hour.get("weather_code")
        if carried >= PERSIST_SHOW_AT and (code is None or code < arbiter.PRECIP_MIN_CODE or code in FOG_CODES):
            wanted = VERDICT_KIND_CODE.get(kind, 61)
            if kind in ("rain", "snow"):
                phase = arbiter.hour_phase(hour.get("temperature"), hour.get("relative_humidity"), wanted)
                wanted = VERDICT_KIND_CODE.get(phase or kind, wanted)
            code = wanted
            hour["weather_code"] = code
            if (hour.get("precipitation_mm") or 0) < CODE_ACTIVE_MIN_AMOUNT_MM:
                hour["precipitation_mm"] = CODE_ACTIVE_MIN_AMOUNT_MM
                hour["rain_intensity"] = _rain_intensity(CODE_ACTIVE_MIN_AMOUNT_MM)
        hour["icon"] = _wmo_icon(code)
        hour["description"] = _display_description(code, hour.get("precipitation_mm"), carried,
                                                   hour.get("rain_character"), hour.get("rain_extent"))
        _rescore_hour(hour)


# ---------------------------------------------------------------------------
# Measured correction carried into the next hours
# ---------------------------------------------------------------------------
# When a station measures the air right now, the gap between it and the
# forecast for this hour is mostly the model's error at this spot (a valley
# fog, a city heat island, a sea breeze), and that error does not vanish at the
# next full hour. It is carried forward and faded out linearly: full weight on
# the hour being lived, nothing left after BIAS_FADE_HOURS.

BIAS_FADE_HOURS = 6

# (field in the current block, field in an hourly item, largest correction).
# A gap bigger than the limit is more likely a bad station than a model error.
BIAS_FIELDS: tuple[tuple[str, str, float], ...] = (
    ("temperature", "temperature", 6.0),
    ("feels_like", "feels_like", 6.0),
    ("humidity", "relative_humidity", 25.0),
    ("wind_speed_kmh", "wind_speed_kmh", 15.0),
    ("wind_gusts_kmh", "wind_gusts_kmh", 20.0),
)

# Which station field backs each current field (feels-like follows the temperature).
_BIAS_STATION_KEYS: dict[str, str] = {
    "temperature": "temp",
    "feels_like": "temp",
    "humidity": "humidity",
    "wind_speed_kmh": "wind_speed_kmh",
    "wind_gusts_kmh": "wind_gusts_kmh",
}


def _measured_fields(*stations: dict | None) -> set[str]:
    """Current-block fields that at least one station actually measured."""
    return {
        field for field, key in _BIAS_STATION_KEYS.items()
        if any(station and station.get(key) is not None for station in stations)
    }


def _rescore_hour(hour: dict[str, Any]) -> None:
    """Recompute an hourly item's road temperature, frost risk and score, in place.

    Once the asphalt's heat balance has run (_apply_road_surface) its value is
    kept; before that, and without it, the quick estimate stands in.
    """
    ground_code = _ground_code(hour.get("weather_code"), hour.get("precipitation_mm"),
                               hour.get("precipitation_probability"))
    simulated = hour.get("_road_sim")
    road_temp = round(simulated, 1) if simulated is not None else _road_surface_temp(
        hour.get("temperature"), hour.get("relative_humidity"), ground_code,
        hour.get("precipitation_mm"), is_day=hour.get("is_day"))
    dew_point = _first_not_none(hour.get("dew_point_2m"),
                                _dew_point_c(hour.get("temperature"), hour.get("relative_humidity")))
    frost_risk = _frost_risk(hour.get("temperature"), road_temp, dew_point,
                             hour.get("precipitation_mm"), ground_code)
    # Freezing drizzle the airports' model expects (ml_models.py): glaze on the road.
    frost_risk = frost_risk or bool(hour.get("freezing_drizzle_risk"))
    score = _moto_score(hour.get("feels_like"), hour.get("wind_gusts_kmh"), hour.get("precipitation_mm"),
                        hour.get("weather_code"), hour.get("precipitation_probability"),
                        visibility_m=hour.get("visibility"), frost_risk=frost_risk,
                        wet_road_state=hour.get("wet_road"))
    hour.update({
        "road_surface_temp": road_temp,
        "frost_risk": frost_risk,
        "moto_score": score,
        "moto_label": _moto_label(score),
    })


# ---------------------------------------------------------------------------
# Asphalt temperature: the heat balance of the road (road_surface.py)
# ---------------------------------------------------------------------------
# The column needs a few days behind it to know how much heat it holds; three
# are plenty (the day's wave fades within 15 cm).
ROAD_SPINUP_HOURS = 72
# The clearer and cloudier skies run from a day before now to this far ahead.
ROAD_RANGE_BEFORE_H = 24
ROAD_RANGE_AHEAD_H = 72
# Cloud is shared over a wider area than showers: an airport this close says what the sky is.
ROAD_SKY_MAX_KM = 40.0
# A station's sunshine sensor is often shaded or dirty: it counts as much as the models.
STATION_SUN_SHARE = 0.5


def _road_inputs(raw: dict[str, Any], i: int, ens_hour: dict[str, Any] | None) -> dict[str, Any]:
    """An hourly item's private inputs for the asphalt: sun, cloud, the models' ground and soil."""
    means = (ens_hour or {}).get("means") or {}
    ranges = (ens_hour or {}).get("ranges") or {}
    sun = _blend_with_model_mean(_to_float(_safe(raw.get("shortwave_radiation"), i)),
                                 means.get("shortwave_radiation"))
    total = _to_float(_safe(raw.get("cloud_cover"), i))
    cloud = road_surface.cloud_effective(
        total, _to_float(_safe(raw.get("cloud_cover_low"), i)),
        _to_float(_safe(raw.get("cloud_cover_mid"), i)), _to_float(_safe(raw.get("cloud_cover_high"), i)))
    # Pulled toward the national models' cloud with the weight the other blended values use.
    if cloud is not None and total is not None and means.get("cloud_cover") is not None:
        cloud = max(0.0, min(1.0, cloud + ENSEMBLE_MODEL_WEIGHT / (ENSEMBLE_MODEL_WEIGHT + ENSEMBLE_SEAMLESS_WEIGHT)
                             * (means["cloud_cover"] - total) / 100))
    sun_range = ranges.get("shortwave_radiation")
    cloud_range = ranges.get("cloud_cover")
    skin = _to_float(_safe(raw.get("soil_temperature_0cm"), i))
    skins = [v for v in (skin, *(ranges.get("soil_temperature_0cm") or ())) if v is not None]
    return {
        "_sun": sun,
        "_sun_spread": (sun_range[1] - sun_range[0]) / 2 if sun_range else 0.0,
        "_cloud": cloud,
        "_cloud_high": _to_float(_safe(raw.get("cloud_cover_high"), i)),
        "_cloud_spread": (cloud_range[1] - cloud_range[0]) / 200 if cloud_range else 0.0,
        "_skins": skins,
        "_soil54": _to_float(_safe(raw.get("soil_temperature_54cm"), i)),
    }


def _observed_cloud(sky: dict[str, Any] | None, model_high: float | None) -> float | None:
    """The airport's sky as the road feels it, with the models' high cloud it cannot see."""
    if not sky or sky.get("cloud") is None:
        return None
    observed = float(sky["cloud"])
    if sky.get("sees_high"):
        return observed
    high = road_surface.CLOUD_WEIGHT_HIGH * max(0.0, min(1.0, (model_high or 0) / 100))
    return 1 - (1 - observed) * (1 - high)


def _past_road_hours(past_raw: Any | None, first_time: str, utc_offset: int,
                     temp_gap: float) -> tuple[list[road_surface.Hour], list[tuple[float, float | None]]]:
    """The spin-up hours before ``first_time`` and the models' soil profile at the first of them."""
    if not isinstance(past_raw, dict):
        return [], []
    raw = past_raw.get("hourly") or {}
    times = [str(t) for t in raw.get("time") or []]
    indices = [i for i, t in enumerate(times) if t < first_time][-ROAD_SPINUP_HOURS:]
    hours: list[road_surface.Hour] = []
    for k, i in enumerate(indices):
        ts = road_surface.local_to_ts(times[i], utc_offset)
        temp = _to_float(_safe(raw.get("temperature_2m"), i))
        if ts is None or temp is None:
            continue
        # The model error the stations measure now was there in the hours before, fading back.
        back = len(indices) - k
        temp += temp_gap * max(0.0, 1 - back / BIAS_FADE_HOURS)
        code = _safe(raw.get("weather_code"), i)
        hours.append(road_surface.Hour(
            ts=ts, temp=temp,
            dew=_to_float(_safe(raw.get("dew_point_2m"), i)),
            wind_kmh=_to_float(_safe(raw.get("wind_speed_10m"), i)),
            cloud=road_surface.cloud_effective(
                _to_float(_safe(raw.get("cloud_cover"), i)), _to_float(_safe(raw.get("cloud_cover_low"), i)),
                _to_float(_safe(raw.get("cloud_cover_mid"), i)), _to_float(_safe(raw.get("cloud_cover_high"), i))),
            sun=_to_float(_safe(raw.get("shortwave_radiation"), i)),
            precip_mm=_to_float(_safe(raw.get("precipitation"), i)),
            snowing=code in SNOW_CODES,
            soil_deep=_to_float(_safe(raw.get("soil_temperature_54cm"), i)),
        ))
    profile: list[tuple[float, float | None]] = []
    if indices:
        first = indices[0]
        profile = [(depth, _to_float(_safe(raw.get(f"soil_temperature_{cm}cm"), first)))
                   for depth, cm in ((0.0, 0), (0.06, 6), (0.18, 18), (0.54, 54))]
    return hours, profile


def _apply_road_surface(
    om_data: dict,
    hourly: list[dict],
    current: dict,
    past_raw: Any | None,
    *,
    lat: float,
    lon: float,
    metar_sky: dict[str, Any] | None = None,
    station_sun: float | None = None,
) -> None:
    """The asphalt's temperature for every hour and for now, from its heat balance, in place.

    Runs once the hours carry the stations' corrections (_carry_measured_bias)
    and before the hour being lived takes the current block's values. Each hour
    gets ``road_surface_temp`` (and its likely range near now), its frost risk
    and score again; the current block gets the value at this minute and
    ``road_surface``: range, confidence, the witnesses and one sentence on why.
    Without enough inputs nothing changes and the quick estimate stays.
    """
    if not hourly:
        return
    utc_offset = int(om_data.get("utc_offset_seconds") or 0)
    times = [str(h.get("time", "")) for h in hourly]
    index = _current_hour_index(om_data, times)
    raw_temps = (om_data.get("hourly") or {}).get("temperature_2m") or []
    temp_gap = 0.0
    if index is not None and hourly[index].get("temperature") is not None and _safe(raw_temps, index) is not None:
        temp_gap = float(hourly[index]["temperature"]) - float(raw_temps[index])
    past, soil = _past_road_hours(past_raw, times[0], utc_offset, temp_gap)

    hours = list(past)
    positions: list[int | None] = []
    sky_weight_now = 0.0
    for j, hour in enumerate(hourly):
        ts = road_surface.local_to_ts(times[j], utc_offset)
        temp = _to_float(hour.get("temperature"))
        if ts is None or temp is None:
            positions.append(None)
            continue
        if index is not None and j < index:
            temp += temp_gap * max(0.0, 1 - (index - j) / BIAS_FADE_HOURS)
        cloud = hour.get("_cloud")
        spread = hour.get("_cloud_spread") or 0.0
        if index is not None and metar_sky:
            observed = _observed_cloud(metar_sky, hour.get("_cloud_high"))
            cloud, weight = road_surface.blend_observed_cloud(cloud, observed, j - index)
            spread *= 1 - weight
            if j == index:
                sky_weight_now = weight
        ground = _ground_code(hour.get("weather_code"), hour.get("precipitation_mm"),
                              hour.get("precipitation_probability"))
        positions.append(len(hours))
        hours.append(road_surface.Hour(
            ts=ts, temp=temp,
            dew=_first_not_none(_dew_point_c(hour.get("temperature"), hour.get("relative_humidity")),
                                hour.get("dew_point_2m")),
            wind_kmh=_to_float(hour.get("wind_speed_kmh")),
            cloud=cloud, cloud_spread=spread,
            sun=hour.get("_sun"), sun_spread=hour.get("_sun_spread") or 0.0,
            precip_mm=_to_float(hour.get("precipitation_mm")),
            snowing=ground in SNOW_CODES,
            soil_deep=hour.get("_soil54"),
        ))
    if len(hours) < 2:
        return
    # The bottom of the column without the models' soil: the mean air of the days run.
    mean_air = sum(h.temp for h in hours) / len(hours)
    for h in hours:
        if h.soil_deep is None:
            h.soil_deep = mean_air
    start = road_surface.initial_profile(hours[0].temp, soil, hours[0].soil_deep)

    now_pos = positions[index] if index is not None else None
    sun_override: dict[int, float] = {}
    if station_sun is not None and now_pos is not None and now_pos + 1 < len(hours):
        model = hours[now_pos + 1].sun
        sun_override[now_pos + 1] = (station_sun if model is None
                                     else STATION_SUN_SHARE * station_sun + (1 - STATION_SUN_SHARE) * model)
    window = None
    if now_pos is not None:
        window = (now_pos - ROAD_RANGE_BEFORE_H, now_pos + ROAD_RANGE_AHEAD_H + 1)
    try:
        result = road_surface.run(hours, lat, lon, start, sun_override=sun_override, window=window)
    except (ArithmeticError, ValueError) as exc:  # a bad input must never cost the answer
        logger.warning("road surface model failed: %s", exc)
        return

    in_window = (lambda p: window[0] <= p < window[1]) if window else (lambda p: False)
    for hour, pos in zip(hourly, positions):
        if pos is None:
            continue
        hour["_road_sim"] = result.temps[pos]
        hour["road_surface_range"] = (
            [round(result.lows[pos], 1), round(result.highs[pos], 1)] if in_window(pos) else None)
        _rescore_hour(hour)

    if now_pos is None:
        return
    now_local = str((om_data.get("current") or {}).get("time") or "")
    try:
        fraction = int(now_local[14:16]) / 60 if len(now_local) >= 16 else 0.0
    except ValueError:
        fraction = 0.0
    nxt = min(now_pos + 1, len(hours) - 1)

    def at_now(values: list[float]) -> float:
        return values[now_pos] + (values[nxt] - values[now_pos]) * fraction

    road, low, high = at_now(result.temps), at_now(result.lows), at_now(result.highs)
    low, high = min(low, road), max(high, road)
    now_hour = hourly[index]
    is_day = bool(current.get("is_day", now_hour.get("is_day", True)))
    skins = now_hour.get("_skins") or []
    odd = road_surface.skin_is_odd(road, skins, is_day)
    level = road_surface.confidence(low, high, odd)
    cloud_now = _first_not_none(hours[now_pos].cloud, hours[nxt].cloud)
    snowing = current.get("weather_code") in SNOW_CODES
    sky_station = None
    if metar_sky and sky_weight_now > 0:
        sky_station = arbiter.airport_name(metar_sky)
    ro, en = road_surface.explain(
        road=road, air=_to_float(current.get("temperature")), is_day=is_day,
        sun=hours[nxt].sun, cloud=cloud_now, wet=result.wet[now_pos], snowing=snowing,
        observed_sky=sky_station, low=low, high=high, skin_odd=odd,
    )
    road_r = round(road, 1)
    current["road_surface_temp"] = road_r
    current["road_surface_range"] = [round(low, 1), round(high, 1)]
    current["road_surface"] = {
        "temp": road_r,
        "low": round(low, 1),
        "high": round(high, 1),
        "confidence": level,
        "explanation": ro,
        "explanation_en": en,
        "method": "heat-balance",
        "sky": ({"station": metar_sky.get("station"), "name": metar_sky.get("name"),
                 "distance_km": metar_sky.get("distance_km"), "reported": metar_sky.get("sky"),
                 "cloud": metar_sky.get("cloud")} if sky_station else None),
        "station_sun_wm2": station_sun,
        "model_ground": [round(min(skins), 1), round(max(skins), 1)] if skins else None,
    }
    inputs = current.get("_score_inputs")
    if not isinstance(inputs, dict):
        return
    frost = _frost_risk(current.get("temperature"), road_r, inputs.get("dew_point"),
                        inputs.get("precipitation"), inputs.get("ground_code"))
    if frost != current.get("frost_risk"):
        score, breakdown = _score_with_breakdown(
            inputs.get("feels"), inputs.get("gusts"), inputs.get("precipitation"), inputs.get("code"),
            inputs.get("probability"), visibility_m=inputs.get("visibility_m"),
            frost_risk=frost, wet_road_state=inputs.get("wet_road_state"),
        )
        current.update({"frost_risk": frost, "moto_score": score,
                        "moto_label": _moto_label(score), "score_breakdown": breakdown})


def _carry_measured_bias(om_data: dict, hourly: list[dict], current: dict, measured: set[str]) -> None:
    """Shift the next hours by the measured-minus-forecast gap of this hour, in place."""
    index = _current_hour_index(om_data, [str(h.get("time", "")) for h in hourly])
    if index is None or not measured:
        return
    gaps: dict[str, float] = {}
    for current_field, hour_field, limit in BIAS_FIELDS:
        observed = current.get(current_field)
        forecast = hourly[index].get(hour_field)
        if current_field in measured and observed is not None and forecast is not None:
            gaps[hour_field] = max(-limit, min(limit, float(observed) - float(forecast)))
    if not gaps:
        return
    for offset in range(BIAS_FADE_HOURS):
        if index + offset >= len(hourly):
            break
        weight = 1 - offset / BIAS_FADE_HOURS
        hour = hourly[index + offset]
        for field, gap in gaps.items():
            value = hour.get(field)
            if value is None:
                continue
            shifted = float(value) + gap * weight
            if field == "relative_humidity":
                shifted = max(0.0, min(100.0, shifted))
            elif field in ("wind_speed_kmh", "wind_gusts_kmh"):
                shifted = max(0.0, shifted)
            hour[field] = round(shifted, 2)
        _rescore_hour(hour)


# ---------------------------------------------------------------------------
# Station altitude
# ---------------------------------------------------------------------------
# An official station up to 40 km away can sit hundreds of metres above or
# below the rider. Its temperature is brought to the rider's altitude with the
# standard lapse rate before it joins the blend. Station heights come from
# Open-Meteo's elevation API (Copernicus 90 m DEM) and never change, so each is
# asked once per process.

OPENMETEO_ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
LAPSE_RATE_C_PER_M = 0.0065
# Morning inversions break the lapse rate; beyond this the correction guesses.
MAX_ALTITUDE_CORRECTION_C = 4.0
ELEVATION_CACHE_MAX_ENTRIES = 2000
_elevation_cache: dict[tuple[float, float], float] = {}


async def _elevation_m(lat: float, lon: float, client: httpx.AsyncClient) -> float | None:
    """Ground elevation of a point, cached for the life of the process; None when the API fails."""
    key = (round(lat, 4), round(lon, 4))
    if key in _elevation_cache:
        return _elevation_cache[key]
    try:
        resp = await client.get(OPENMETEO_ELEVATION_URL, params={"latitude": key[0], "longitude": key[1]},
                                timeout=OPTIONAL_PROVIDER_HTTP_TIMEOUT_S)
        resp.raise_for_status()
        values = resp.json().get("elevation")
        elevation = _to_float(values[0]) if isinstance(values, list) and values else None
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("Open-Meteo elevation fetch failed: %s", _describe_error(exc))
        return None
    if elevation is None:
        return None
    if len(_elevation_cache) >= ELEVATION_CACHE_MAX_ENTRIES:
        _elevation_cache.clear()
    _elevation_cache[key] = elevation
    return elevation


def _altitude_corrected(station: dict, station_elevation: float | None, point_elevation: float | None) -> dict:
    """The station reading with its temperature moved to the rider's altitude."""
    temp = station.get("temp")
    if temp is None or station_elevation is None or point_elevation is None:
        return station
    correction = LAPSE_RATE_C_PER_M * (station_elevation - point_elevation)
    correction = max(-MAX_ALTITUDE_CORRECTION_C, min(MAX_ALTITUDE_CORRECTION_C, correction))
    return {
        **station,
        "temp": round(float(temp) + correction, 1),
        "measured_temp": temp,
        "elevation_m": round(station_elevation),
        "altitude_correction_c": round(correction, 1),
    }


def _first_not_none(*values: Any) -> Any:
    """First value that is not None (0 and 0.0 are valid values)."""
    for value in values:
        if value is not None:
            return value
    return None


# The sky without a phenomenon: clear, mainly clear, partly cloudy, overcast.
SKY_CODES = frozenset({0, 1, 2, 3})
# Cover (%) up to which each of those codes holds (WMO's oktas, roughly).
SKY_CODE_MAX_COVER: tuple[tuple[float, int], ...] = ((12.0, 0), (38.0, 1), (70.0, 2))
# How much each witness of the cover counts. The airport's observer sees the
# sky itself; "no cloud" reports (CAVOK, NSC) only see it up to about 1.5 km,
# so they count for less against the models' high cloud.
SKY_WEIGHTS: dict[str, float] = {
    "airport": 3.0, "airport-clear": 1.5, "models": 1.2, "openweathermap": 1.0,
    "met-norway": 1.0, "pirate-weather": 0.8,
}


# The cover a sky code stands for, when a source gives only the code.
_CODE_COVER: dict[int, float] = {0: 0.0, 1: 25.0, 2: 55.0, 3: 90.0}


def _cover_of_code(code: Any) -> float | None:
    try:
        return _CODE_COVER.get(int(code)) if code is not None else None
    except (TypeError, ValueError):
        return None


def _judge_sky(
    *,
    metar_sky: dict[str, Any] | None,
    model_cover: float | None,
    owm_cover: float | None,
    met_cover: float | None,
    pirate_cover: float | None,
) -> dict[str, Any] | None:
    """The cloud cover now (%) from every witness, and the sky code it means; None without any."""
    witnesses: list[tuple[str, float, float]] = []
    if metar_sky and metar_sky.get("cloud") is not None:
        cover = 100.0 * float(metar_sky["cloud"])
        key = "airport-clear" if not metar_sky.get("sees_high", True) else "airport"
        witnesses.append(("airport", cover, SKY_WEIGHTS[key]))
    for name, cover in (("models", model_cover), ("openweathermap", owm_cover),
                        ("met-norway", met_cover), ("pirate-weather", pirate_cover)):
        if cover is not None:
            witnesses.append((name, max(0.0, min(100.0, float(cover))), SKY_WEIGHTS[name]))
    if not witnesses:
        return None
    total = sum(w for _, _, w in witnesses)
    cover = sum(c * w for _, c, w in witnesses) / total
    code = next((code for limit, code in SKY_CODE_MAX_COVER if cover < limit), 3)
    return {
        "cover": round(cover, 1),
        "code": code,
        "witnesses": [{"id": name, "cover": round(c, 1), "share": round(w / total, 3)} for name, c, w in witnesses],
    }


# Visibility: providers cap it differently (OpenWeatherMap at 10 km, Pirate at
# 16, Open-Meteo at tens of km), so every value is read up to VISIBILITY_CAP_M.
VISIBILITY_CAP_M = 10000.0
# An airport this close measures the visibility here; farther, it is one vote of two.
VISIBILITY_AIRPORT_KM = 10.0


def _judge_visibility(*, airport_m: float | None, airport_km: float | None,
                      providers: list[float | None]) -> float | None:
    """The visibility now (m): a near airport's own, else the median of every witness.

    The median keeps one provider's lone fog (or its default 10 km) from
    deciding alone; an airport farther than VISIBILITY_AIRPORT_KM still votes,
    twice, being a measurement.
    """
    if airport_m is not None and (airport_km is None or airport_km <= VISIBILITY_AIRPORT_KM):
        return airport_m
    votes = [min(VISIBILITY_CAP_M, max(0.0, v)) for v in providers if v is not None]
    if airport_m is not None:
        votes += [min(VISIBILITY_CAP_M, airport_m)] * 2
    if not votes:
        return None
    return round(_median(votes))


def _merge_current(
    om_data: dict,
    owm_current: dict | None,
    owm_air: dict | None,
    om_air: dict | None = None,
    met_norm: dict | None = None,
    pw_norm: dict | None = None,
    wxm_norm: dict | None = None,
    netatmo_norm: dict | None = None,
    hourly: list[dict] | None = None,
    official_norm: dict | None = None,
    metar_obs: dict | None = None,
    community_norm: dict | None = None,
    radar_hours: dict[str, float] | None = None,
    learned_weights: dict[str, float] | None = None,
    value_learning: dict[str, Any] | None = None,
    phase_airports: list[dict[str, Any]] | None = None,
) -> dict:
    c = om_data.get("current", {})
    nta = netatmo_norm or {}
    com = community_norm or {}
    off = official_norm or {}
    obs = metar_obs or {}
    if hourly is None:
        hourly = _build_hourly(om_data)
    hour_index = _current_hour_index(om_data, [str(h.get("time", "")) for h in hourly])
    current_hour = hourly[hour_index] if hour_index is not None else {}

    # --- temperature & feels-like
    om_temp = c.get("temperature_2m")
    om_feel = c.get("apparent_temperature")
    owm_temp = owm_current["main"]["temp"] if owm_current else None
    owm_feel = owm_current["main"]["feels_like"] if owm_current else None
    met_temp = met_norm.get("temp") if met_norm else None
    pw_temp = pw_norm.get("temp") if pw_norm else None
    pw_feel = pw_norm.get("feels_like") if pw_norm else None
    wxm_feel = wxm_norm.get("feels_like") if wxm_norm else None

    # When a physical WeatherXM station is available it is measuring the actual
    # air at that point — numerical models average over km² grid cells and can
    # be several degrees off for current conditions (urban heat island, terrain,
    # etc.).  Use the WeatherXM reading directly; otherwise blend the models, and
    # when a Netatmo public station is present add it to that blend with a high
    # weight.  Netatmo is *blended* rather than used as ground truth because
    # public stations vary in siting quality (rooftops, sun-exposed) — blending
    # keeps a poorly-sited station from dominating. An official synoptic
    # station (ANM, through MeteoGate) is sited to WMO rules but reports once an
    # hour, so it gets the largest weight in the blend without replacing it.
    # The weight fades with distance: a station 25 km away, often at another
    # altitude, says less about this point than one down the road.
    official_distance = off.get("distance_km")
    official_weight = OFFICIAL_STATION_WEIGHT * (
        max(0.3, 1 - float(official_distance) / 40) if official_distance is not None else 1.0
    )

    def _wxm_or_blend(wxm_val, model_vals, model_weights, nta_val=None, official_val=None, community_val=None):
        if wxm_val is not None:
            return round(float(wxm_val), 2)
        values, weights = list(model_vals), list(model_weights)
        if official_val is not None:
            values.append(official_val)
            weights.append(official_weight)
        if nta_val is not None:
            values.append(nta_val)
            weights.append(1.3)
        # The median of the citizens' sensors around (sensor_community.py): home
        # made and sited where their owners could, so below Netatmo.
        if community_val is not None:
            values.append(community_val)
            weights.append(COMMUNITY_SENSORS_WEIGHT)
        return _weighted_avg(values, weights)

    # Every station is a witness with an uncertainty that grows with distance and
    # age; the providers speak together as "the models" (value_arbiter.py). A
    # station that disagrees with everyone else is set aside, not obeyed.
    now_utc = datetime.now(timezone.utc)
    station_sets = {"official": off, "weatherxm": wxm_norm or {}, "netatmo": nta, "sensor-community": com}

    def _readings(key: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for source, station in station_sets.items():
            if not station or station.get(key) is None:
                continue
            observed = _parse_observation_time(station.get("observed_at"))
            distance = (station.get("distances_km") or {}).get(key, station.get("distance_km"))
            out[source] = {
                "value": station.get(key),
                "distance_km": distance,
                "age_h": (now_utc - observed).total_seconds() / 3600 if observed else None,
                "station": station.get("station"),
            }
        return out

    value_verdicts: dict[str, Any] = {}

    def _judged(variable: str, key: str, model_vals: list, model_weights: list[float]) -> float | None:
        verdict = value_arbiter.judge_value(
            variable, models=(model_vals, model_weights), stations=_readings(key),
            learned=value_learning)
        value_verdicts[variable] = verdict
        return verdict["value"] if verdict else None

    temp = _judged("temperature", "temp", [om_temp, owm_temp, met_temp, pw_temp], [1.2, 1.0, 1.1, 0.8])

    # --- humidity
    om_hum = c.get("relative_humidity_2m")
    owm_hum = owm_current["main"]["humidity"] if owm_current else None
    met_hum = met_norm.get("humidity") if met_norm else None
    pw_hum = pw_norm.get("humidity") if pw_norm else None
    humidity = _judged("humidity", "humidity", [om_hum, owm_hum, met_hum, pw_hum], [1.2, 1.0, 1.1, 0.8])

    # --- wind speed (km/h) and gusts
    om_wind = c.get("wind_speed_10m")
    owm_wind = (owm_current["wind"]["speed"] * 3.6) if owm_current else None
    met_wind = met_norm.get("wind_speed_kmh") if met_norm else None
    pw_wind = pw_norm.get("wind_speed_kmh") if pw_norm else None
    wind_speed = _judged("wind", "wind_speed_kmh", [om_wind, owm_wind, met_wind, pw_wind], [1.2, 1.0, 1.1, 0.8])

    om_gusts = c.get("wind_gusts_10m")
    # Only real gust values are blended; sustained wind never stands in for a gust.
    owm_gusts = _mps_to_kmh(owm_current["wind"].get("gust")) if owm_current else None
    met_gusts = met_norm.get("wind_gusts_kmh") if met_norm else None
    pw_gusts = pw_norm.get("wind_gusts_kmh") if pw_norm else None
    wind_gusts = _judged("gusts", "wind_gusts_kmh", [om_gusts, owm_gusts, met_gusts, pw_gusts],
                         [1.2, 0.8, 1.1, 1.0])

    # --- real feel: from the temperature, humidity and wind decided above, so it
    # follows a station the same way the temperature does. The providers' own
    # feels-like (each computed on its own model temperature) is only the
    # fallback when one of the three is missing.
    feels = _apparent_temperature(temp, humidity, wind_speed)
    if feels is None:
        feels = _wxm_or_blend(wxm_feel, [om_feel, owm_feel, pw_feel], [1.0, 1.0, 0.8])

    # A measured direction when the official station has one, else the model's.
    wind_dir = _first_not_none(off.get("wind_dir"), c.get("wind_direction_10m"))

    # --- precipitation (physical station is ground truth here)
    om_prec = c.get("precipitation")
    owm_prec = (
        # OWM omits "rain" when it is dry, so absence really means 0 mm. Snow
        # comes in its own "snow" field, in water like the rain.
        (owm_current.get("rain") or {}).get("1h", 0.0) + (owm_current.get("snow") or {}).get("1h", 0.0)
        if owm_current
        else None
    )
    met_prec = met_norm.get("precipitation") if met_norm else None
    pw_prec = pw_norm.get("precipitation") if pw_norm else None
    wxm_prec = wxm_norm.get("precipitation") if wxm_norm else None
    hour_probability = current_hour.get("precipitation_probability")
    airport_dry = _airport_saw_it_dry(obs)
    # A private Netatmo gauge that alone reports rain is weighed by the arbiter below.
    nta_prec = nta.get("precipitation")
    # The official gauge's total covers the last full hour, not this moment: it
    # joins the blend, but does not count as the "station" reading below.
    precipitation = _wxm_or_blend(wxm_prec, [om_prec, owm_prec, met_prec, pw_prec], [1.0, 1.0, 1.1, 0.8],
                                  nta_val=nta_prec, official_val=off.get("precipitation"))

    # Without a physical station the blend can read ~0 mm while the hour you are
    # actually in is forecast with real rain: the models' "current" block lags,
    # and OWM omits its "rain" field, which the blend takes as a measured zero.
    # Keep the wetter of the two so the gauge can never look better than the hour
    # its own timeline shows. A station reading stays ground truth.
    station_prec = _first_not_none(wxm_prec, nta_prec)
    hour_prec = current_hour.get("precipitation_mm")
    if station_prec is None and hour_prec is not None:
        hour_prec = round(float(hour_prec), 2)
        precipitation = hour_prec if precipitation is None else max(precipitation, hour_prec)

    # --- rain probability of the current hour. A station that is measuring
    # rain right now makes it a certainty for the score.
    score_probability = hour_probability
    if wxm_prec is not None and wxm_prec >= RAIN_NEGLIGIBLE_MM_H:
        score_probability = 100
    # --- the arbiter: every witness of this moment, weighed once (arbiter.py).
    # Its verdict replaces the separate rules against a lone source: a trace
    # under a dry airport, a yard gauge alone, a radar echo over dry air.
    owm_code_raw = owm_current["weather"][0]["id"] if owm_current else None
    owm_code = _owm_id_to_wmo(owm_code_raw) if owm_code_raw is not None else None
    # Rain or snow is weighed apart: the radar sees water, not its phase, and
    # one airport's "-RASN" or one provider's snow icon must not decide it.
    phase = arbiter.judge_phase(
        temperature=temp,
        humidity=humidity,
        airports=phase_airports if phase_airports is not None else ([obs] if obs else []),
        provider_codes={
            "open-meteo": c.get("weather_code"),
            **({"openweathermap": owm_code} if owm_current else {}),
            **({"met-norway": met_norm.get("wmo_code")} if met_norm else {}),
            **({"pirate-weather": pw_norm.get("wmo_code")} if pw_norm else {}),
        },
    )
    radar_mm = (radar_hours or {}).get(str(current_hour.get("time", ""))) if current_hour else None
    witnesses = arbiter.precipitation_witnesses(
        providers={
            "open-meteo": (om_prec, c.get("weather_code")),
            **({"openweathermap": (owm_prec, owm_code)} if owm_current else {}),
            **({"met-norway": (met_prec, met_norm.get("wmo_code"))} if met_norm else {}),
            **({"pirate-weather": (pw_prec, pw_norm.get("wmo_code"))} if pw_norm else {}),
        },
        models=(
            (int(current_hour["_wet_models"]), int(current_hour["_rain_models"]))
            if current_hour.get("_rain_models") else None
        ),
        weatherxm_mm=wxm_prec,
        netatmo_mm=nta_prec,
        official=off or None,
        airport=obs or None,
        radar_mm=radar_mm,
        humidity=humidity,
        learned=learned_weights,
        defaults=rain_fusion.WEIGHTS,
        # A gauge's "dry" under snow is worth little; other airports tell how widespread it is.
        snow_probability=phase.get("snow_probability"),
        airports=phase_airports,
    )
    rain_verdict = arbiter.judge_precipitation(
        witnesses, hour_probability=hour_probability, temperature=temp, phase=phase)
    if rain_verdict["state"] == "dry" and precipitation is not None:
        # Nothing falls: whatever amount a source alone gave is not shown.
        precipitation = 0.0
    elif rain_verdict["state"] == "wet" and rain_verdict["observed"]:
        # Observed falling: at least a trace, and a chance the code cannot call stale.
        if precipitation is None or precipitation < CODE_ACTIVE_MIN_AMOUNT_MM:
            precipitation = CODE_ACTIVE_MIN_AMOUNT_MM
        score_probability = max(score_probability or 0, rain_verdict["probability"])

    # --- weather code / description
    om_code = c.get("weather_code")
    wxm_code = wxm_norm.get("wmo_code") if wxm_norm else None
    # What an observer at a nearby airport reports right now (rain, storm, fog).
    metar_code = obs.get("wmo_code")

    # Weather code: when WXM station is active use its icon-derived code to
    # decide the icon (keeps visual in sync with measured conditions); then a
    # phenomenon observed at a nearby airport; then the providers.
    # Use OWM Romanian description for text since WXM has no localization.
    # OWM code 0 (clear sky) is a valid value, hence the explicit None checks.
    effective_code = _first_not_none(wxm_code, metar_code, owm_code, om_code)
    # Fog the arbiter does not believe (an airport next door sees 10 km) gives
    # way to the next provider's sky; fog it does believe is named.
    fog_verdict = arbiter.judge_fog(
        codes={
            "open-meteo": om_code,
            **({"openweathermap": owm_code} if owm_current else {}),
            **({"met-norway": met_norm.get("wmo_code")} if met_norm else {}),
            **({"pirate-weather": pw_norm.get("wmo_code")} if pw_norm else {}),
        },
        airport=obs or None,
        model_visibility_m=_to_float(c.get("visibility")),
    )
    if fog_verdict and effective_code in FOG_CODES and fog_verdict["state"] == "clear":
        effective_code = _first_not_none(
            *[code for code in (wxm_code, metar_code, owm_code, om_code) if code not in FOG_CODES], 3)
    elif fog_verdict and fog_verdict["state"] == "fog" and (effective_code is None or effective_code < 45):
        effective_code = 45
    # How cloudy: every source's cover, weighed, instead of the first code in line.
    # Only a sky without a phenomenon (codes 0-3) takes the voted code.
    # A provider without a cover in % speaks through its sky code; Open-Meteo's
    # current code is fresher than its hourly cover, so it is read first.
    sky = _judge_sky(
        metar_sky=obs.get("sky"),
        model_cover=_first_not_none(_cover_of_code(om_code), _to_float(current_hour.get("cloud_cover"))),
        owm_cover=(_first_not_none(_to_float((owm_current.get("clouds") or {}).get("all")), _cover_of_code(owm_code))
                   if owm_current else None),
        met_cover=_first_not_none(met_norm.get("cloud_cover"), _cover_of_code(met_norm.get("wmo_code"))) if met_norm else None,
        pirate_cover=(_first_not_none(pw_norm.get("cloud_cover"), _cover_of_code(pw_norm.get("wmo_code")))
                      if pw_norm else None),
    )
    if sky and (effective_code is None or effective_code in SKY_CODES):
        effective_code = sky["code"]
    # The code shown says what the arbiter weighed is falling, rain or snow, so
    # the description, the background, the "Ninge acum" banner and the score
    # agree with the verdict's sentence.
    # Snow is named only when something does fall; a rain code over cold air
    # with nothing falling stays a chance of rain, not a snow warning.
    # A verdict that it falls is not left under a dry sky code (a WeatherXM
    # icon, a provider's "overcast"): the code an observer reports, else the
    # verdict's own kind, light.
    if rain_verdict["state"] == "wet" and (effective_code is None or effective_code < arbiter.PRECIP_MIN_CODE):
        observed_code = next(
            (w["code"] for w in rain_verdict["witnesses"]
             if w["says"] == "wet" and w["kind"] == "observation" and (w.get("code") or 0) >= arbiter.PRECIP_MIN_CODE),
            None,
        )
        effective_code = observed_code or VERDICT_KIND_CODE.get(rain_verdict.get("kind") or "rain", 61)
    if phase.get("kind") == "rain" or rain_verdict["state"] != "dry":
        effective_code = _code_in_phase(effective_code, phase.get("kind"))
    # Downgrade a precip/storm code to overcast for DISPLAY when it isn't actually
    # precipitating, so the icon and description stay consistent with the score.
    # The hour being lived already knows whether the air is convective.
    character = current_hour.get("rain_character")
    extent = current_hour.get("rain_extent")
    display_code = _effective_display_code(
        effective_code, precipitation, score_probability, character
    )
    _downgraded = display_code != effective_code
    # OWM's text describes its own code, so it is used only when that code is
    # the one shown (not for an airport's, nor for its haze, which maps to none).
    if owm_current and not _downgraded and owm_code is not None and effective_code == owm_code:
        description = owm_current["weather"][0].get("description", _wmo_desc(display_code)).capitalize()
    else:
        description = _display_description(
            effective_code, precipitation, score_probability, character, extent
        )
    icon_emoji = _wmo_icon(display_code)

    # --- pressure (sea level: stations, OWM and MET report it; Open-Meteo's
    # pressure_msl before the station-level surface_pressure), visibility
    pressure = _first_not_none(
        wxm_norm.get("pressure") if wxm_norm else None,
        off.get("pressure"),
        nta.get("pressure"),
        com.get("pressure"),
        owm_current["main"].get("pressure") if owm_current else None,
        met_norm.get("pressure") if met_norm else None,
        c.get("pressure_msl"),
        c.get("surface_pressure"),
    )
    pw_vis = pw_norm.get("visibility_km") if pw_norm else None
    visibility_m = _judge_visibility(
        airport_m=_to_float(obs.get("visibility_m")),
        airport_km=_to_float(obs.get("distance_km")),
        providers=[
            _to_float(owm_current.get("visibility")) if owm_current else None,
            _to_float(c.get("visibility")),
            _to_float(pw_vis) * 1000 if _to_float(pw_vis) is not None else None,
        ],
    )
    visibility_km = round(visibility_m / 1000, 1) if visibility_m is not None else None

    # --- air quality
    aqi = None
    if owm_air and owm_air.get("list"):
        aqi = owm_air["list"][0]["main"]["aqi"]

    pm10 = None
    pm2_5 = None
    ozone = None
    eu_aqi = None
    us_aqi = None
    pollen_index = None
    if om_air and om_air.get("hourly"):
        h = om_air["hourly"]
        # The hour we are in, not the first of the series (midnight).
        air_index = _current_hour_index(om_data, [str(t) for t in h.get("time") or []]) or 0

        def _first(name: str):
            vals = h.get(name) or []
            return vals[air_index] if len(vals) > air_index else None

        pm10 = _first("pm10")
        pm2_5 = _first("pm2_5")
        ozone = _first("ozone")
        eu_aqi = _first("european_aqi")
        us_aqi = _first("us_aqi")

        pollen_vals = [
            _first("alder_pollen"),
            _first("birch_pollen"),
            _first("grass_pollen"),
            _first("mugwort_pollen"),
            _first("ragweed_pollen"),
        ]
        pollen_vals = [v for v in pollen_vals if v is not None]
        if pollen_vals:
            pollen_index = max(float(v) for v in pollen_vals)

    # --- day / night, road surface and frost risk
    is_day_raw = c.get("is_day")
    is_day = (
        bool(is_day_raw) if is_day_raw is not None
        else bool(current_hour.get("is_day", True))
    )
    dew_point = _dew_point_c(temp, humidity)
    # The road is judged on what falls, not on a leftover code (_ground_code).
    ground_code = _ground_code(effective_code, precipitation, score_probability)
    road_temp = _road_surface_temp(temp, humidity, ground_code, precipitation, is_day=is_day)
    frost_risk = _frost_risk(temp, road_temp, dew_point, precipitation, ground_code)

    # --- moto score
    # The score must use the same code that drives the displayed icon and
    # description (effective_code), and the rain probability of the current
    # hour (without it a storm code with 0 mm used to score 100).
    # The road's state comes from the hour (wet_road.py), checked against the rain measured now.
    road_state = wet_road.current_state(current_hour.get("wet_road"), precipitation)
    score_visibility = visibility_km * 1000 if visibility_km is not None else None
    score, breakdown = _score_with_breakdown(
        feels, wind_gusts, precipitation, effective_code, score_probability,
        visibility_m=score_visibility,
        frost_risk=frost_risk,
        wet_road_state=road_state,
    )

    return {
        "temperature": temp,
        "feels_like": feels,
        "humidity": humidity,
        "wind_speed_kmh": wind_speed,
        "wind_gusts_kmh": wind_gusts,
        "wind_direction_deg": wind_dir,
        "wind_direction": _wind_direction_label(wind_dir),
        "beaufort": _beaufort(wind_speed),
        "precipitation_mm": precipitation,
        "precipitation_probability": hour_probability,
        "rain_intensity": _rain_intensity(precipitation),
        "rain_character": character,
        "rain_coverage": current_hour.get("rain_coverage"),
        "rain_extent": extent,
        "weather_code": display_code,
        "cloud_cover": sky["cover"] if sky else _to_float(current_hour.get("cloud_cover")),
        "description": description,
        "icon": icon_emoji,
        "pressure_hpa": pressure,
        "visibility_km": visibility_km,
        "aqi": aqi,
        "pm10": pm10,
        "pm2_5": pm2_5,
        "ozone": ozone,
        "eu_aqi": eu_aqi,
        "us_aqi": us_aqi,
        "pollen_index": round(float(pollen_index), 1) if pollen_index is not None else None,
        "dust": _dust_outlook(om_air, om_data, hourly),
        "uv_index": current_hour.get("uv_index"),
        "is_day": is_day,
        "dew_point": dew_point,
        "frost_risk": frost_risk,
        "wet_road": road_state,
        "moto_score": score,
        "moto_label": _moto_label(score),
        "score_breakdown": breakdown,
        # The arbiter's verdict on now, with its confidence and its reasons.
        "verdict": {
            "precipitation": rain_verdict,
            "fog": fog_verdict,
            "storm": None,
            "sky": sky,
            "summary": rain_verdict["explanation"],
            "summary_en": rain_verdict["explanation_en"],
            # The numbers too: who said what, who was believed, and why.
            "values": {name: verdict for name, verdict in value_verdicts.items() if verdict},
        },
        "road_surface_temp": road_temp,
        "road_surface_range": None,
        # Filled by _apply_road_surface: range, confidence and why.
        "road_surface": None,
        # What the score was computed from, so a new asphalt value can redo it. Removed before the answer leaves.
        "_score_inputs": {
            "feels": feels, "gusts": wind_gusts, "precipitation": precipitation, "code": effective_code,
            "probability": score_probability, "visibility_m": score_visibility,
            "wet_road_state": road_state, "dew_point": dew_point, "ground_code": ground_code,
        },
        # How much the national models agree on this hour, and how many answered.
        "forecast_confidence": current_hour.get("forecast_confidence"),
        "model_count": current_hour.get("model_count"),
        "sources": (
            ["open-meteo"]
            + (["model-ensemble"] if current_hour.get("model_count") else [])
            + (["openweathermap"] if owm_current else [])
            + (["met-norway"] if met_norm else [])
            + (["pirate-weather"] if pw_norm else [])
            + (["weatherxm"] if wxm_norm else [])
            + (["netatmo"] if netatmo_norm else [])
            + (["sensor-community"] if community_norm else [])
            + (["official-stations"] if official_norm else [])
            + (["metar"] if metar_obs else [])
        ),
    }


def _owm_items_by_local_date(
    owm_forecast: dict | None, utc_offset_seconds: int
) -> dict[str, list[dict]]:
    """Group OWM 3-hour forecast items by LOCAL date.

    OWM timestamps are UTC (``dt`` / ``dt_txt``) while Open-Meteo's daily rows
    are local, so items are shifted by the location's UTC offset first. Days
    covering fewer than MIN_DAY_COVERAGE_HOURS are dropped.
    """
    by_date: dict[str, list[dict]] = {}
    if not owm_forecast:
        return by_date
    for item in owm_forecast.get("list", []):
        stamp = item.get("dt")
        if stamp is None:
            stamp = str(item.get("dt_txt", "")).replace(" ", "T")  # UTC wall clock
        local = _utc_to_local(stamp, utc_offset_seconds)
        if local is not None:
            by_date.setdefault(local.strftime("%Y-%m-%d"), []).append(item)
    return {
        date: items for date, items in by_date.items()
        if len(items) * 3 >= MIN_DAY_COVERAGE_HOURS
    }


def _day_extremes_from_hours(day_hours: list[dict[str, Any]]) -> dict[str, float] | None:
    """The day's highs and lows read off its own hours; None for a day they only partly cover."""
    if len(day_hours) < MIN_DAY_COVERAGE_HOURS:
        return None

    def values(field: str) -> list[float]:
        return [float(h[field]) for h in day_hours if h.get(field) is not None]

    out: dict[str, float] = {}
    for field, key_max, key_min in (("temperature", "temp_max", "temp_min"),
                                    ("feels_like", "feels_max", "feels_min")):
        vals = values(field)
        if len(vals) >= MIN_DAY_COVERAGE_HOURS:
            out[key_max] = round(max(vals), 1)
            out[key_min] = round(min(vals), 1)
    gusts = values("wind_gusts_kmh")
    if len(gusts) >= MIN_DAY_COVERAGE_HOURS:
        out["gusts_max"] = round(max(gusts), 1)
    # The day's rain is the rain of its hours, each already weighed from every
    # source (_fuse_rain) and stripped of unbacked traces (_settle_hours).
    rain = values("precipitation_mm")
    if len(rain) >= MIN_DAY_COVERAGE_HOURS:
        out["precip_sum"] = round(sum(rain), 1)
    winds = values("wind_speed_kmh")
    if len(winds) >= MIN_DAY_COVERAGE_HOURS:
        out["wind_max"] = round(max(winds), 1)
    return out or None


def _merge_daily(
    om_data: dict,
    owm_forecast: dict | None,
    met_daily: dict | None = None,
    hourly: list[dict] | None = None,
    now_local: str | None = None,
) -> list[dict]:
    """Merge the daily rows of all sources.

    The score of each day comes from its riding hours (see _riding_hours and
    _daily_score_from_hours). ``now_local`` ("YYYY-MM-DDTHH:MM" at the
    location) defaults to the real current time; today's score only looks at
    the hours still ahead.
    """
    daily = om_data.get("daily", {})
    dates = daily.get("time", [])
    result = []
    utc_offset = int(om_data.get("utc_offset_seconds") or 0)
    if hourly is None:
        hourly = _build_hourly(om_data)
    if now_local is None:
        now_local = _local_now_iso(om_data)
    hours_by_date: dict[str, list[dict]] = {}
    for hour in hourly:
        hours_by_date.setdefault(str(hour.get("time", ""))[:10], []).append(hour)

    # Per-local-date OWM 3-hour items (only days with enough coverage)
    owm_by_date = _owm_items_by_local_date(owm_forecast, utc_offset)

    for i, date in enumerate(dates):
        om_code = _safe(daily.get("weather_code"), i)
        owm_items = owm_by_date.get(date, [])
        met_day = met_daily.get(date, {}) if met_daily else {}

        # temperatures
        t_max_om = _safe(daily.get("temperature_2m_max"), i)
        t_min_om = _safe(daily.get("temperature_2m_min"), i)
        fa_max_om = _safe(daily.get("apparent_temperature_max"), i)
        fa_min_om = _safe(daily.get("apparent_temperature_min"), i)

        if owm_items:
            owm_temps = [x["main"]["temp"] for x in owm_items]
            owm_feels = [x["main"]["feels_like"] for x in owm_items]
            t_max_owm = max(owm_temps)
            t_min_owm = min(owm_temps)
            fa_max_owm = max(owm_feels)
            fa_min_owm = min(owm_feels)
        else:
            t_max_owm = t_min_owm = fa_max_owm = fa_min_owm = None

        t_max_met = met_day.get("t_max")
        t_min_met = met_day.get("t_min")

        t_max = _weighted_avg([t_max_om, t_max_owm, t_max_met], [1.2, 1.0, 1.1])
        t_min = _weighted_avg([t_min_om, t_min_owm, t_min_met], [1.2, 1.0, 1.1])
        fa_max = _weighted_avg([fa_max_om, fa_max_owm], [1.0, 1.0])
        fa_min = _weighted_avg([fa_min_om, fa_min_owm], [1.0, 1.0])
        # A day the hours fully cover takes its extremes from them: they already
        # weigh every model and provider, and carry what a station measured, so
        # the day's maximum can no longer disagree with its own hour list.
        day_hours = hours_by_date.get(date, [])
        from_hours = _day_extremes_from_hours(day_hours)
        if from_hours:
            t_max = _first_not_none(from_hours.get("temp_max"), t_max)
            t_min = _first_not_none(from_hours.get("temp_min"), t_min)
            fa_max = _first_not_none(from_hours.get("feels_max"), fa_max)
            fa_min = _first_not_none(from_hours.get("feels_min"), fa_min)

        # precipitation (OWM/MET only for days they fully cover)
        prec_om = _safe(daily.get("precipitation_sum"), i)
        if owm_items:
            prec_owm = sum(
                x.get("rain", {}).get("3h", 0.0) + x.get("snow", {}).get("3h", 0.0)
                for x in owm_items
            )
        else:
            prec_owm = None
        prec_met = met_day.get("precipitation_sum")
        precipitation = _weighted_avg([prec_om, prec_owm, prec_met], [1.0, 1.0, 1.1])
        if from_hours and from_hours.get("precip_sum") is not None:
            precipitation = from_hours["precip_sum"]

        # wind gusts: only real gust values; sustained wind is never a gust
        gusts_om = _safe(daily.get("wind_gusts_10m_max"), i)
        owm_gust_values = [
            x["wind"]["gust"] * 3.6 for x in owm_items
            if (x.get("wind") or {}).get("gust") is not None
        ]
        gusts_owm = max(owm_gust_values) if owm_gust_values else None
        gusts_met = met_day.get("gust_max_kmh")
        wind_gusts = _weighted_avg([gusts_om, gusts_owm, gusts_met], [1.2, 0.8, 1.0])
        if from_hours and from_hours.get("gusts_max") is not None:
            wind_gusts = from_hours["gusts_max"]

        wind_max = _safe(daily.get("wind_speed_10m_max"), i)
        if from_hours and from_hours.get("wind_max") is not None:
            wind_max = from_hours["wind_max"]

        # The day's chance is its wettest hour, from the fused hours when they
        # exist (see _fuse_rain), else Open-Meteo's daily maximum.
        fused_probs = [h["precipitation_probability"] for h in hours_by_date.get(date, [])
                       if h.get("rain_sources") and h.get("precipitation_probability") is not None]
        prec_prob_raw = _safe(daily.get("precipitation_probability_max"), i)
        prec_prob = max(fused_probs) if fused_probs else (prec_prob_raw or 0)

        # score: from the day's riding hours (daylight; for today the hours
        # still ahead), weighting the worst hours; aggregate fallback otherwise.
        riding = _riding_hours(
            hours_by_date.get(date, []), now_local if date == now_local[:10] else None
        )

        # weather code: the most severe condition of the scored daylight hours,
        # so a night storm does not put a storm icon next to a good day score.
        # Only without scored daylight hours: the most severe code of the whole
        # day across sources (Open-Meteo's daily code is the day's most severe).
        owm_day_code = _most_severe_code(
            _owm_id_to_wmo(x["weather"][0]["id"]) for x in owm_items if x.get("weather")
        )
        whole_day_code = _most_severe_code([om_code, owm_day_code, met_day.get("wmo_code")])
        final_code = _first_not_none(_daylight_display_code(riding), whole_day_code)

        if riding:
            score = _daily_score_from_hours(riding)
            amounts = [h["precipitation_mm"] for h in riding if h.get("precipitation_mm") is not None]
            precipitation_max = round(max(amounts), 1) if amounts else None
            rain_intensity_max = _rain_intensity(precipitation_max)
        else:
            score = _moto_score_daily(fa_min, fa_max, wind_gusts, precipitation, final_code, prec_prob_raw)
            precipitation_max = None
            rain_intensity_max = _rain_intensity(
                precipitation / DAILY_SUM_PEAK_HOURS if precipitation is not None else None
            )

        result.append({
            "date": date,
            "weather_code": final_code,
            "icon": _wmo_icon(final_code),
            "description": _wmo_desc(final_code),
            "temp_max": t_max,
            "temp_min": t_min,
            "feels_max": fa_max,
            "feels_min": fa_min,
            "precipitation_mm": round(precipitation, 1) if precipitation is not None else 0.0,
            "precipitation_probability": prec_prob,
            "precipitation_max_mm_h": precipitation_max,
            "rain_intensity_max": rain_intensity_max,
            "wind_max_kmh": wind_max,
            "wind_gusts_kmh": wind_gusts,
            "moto_score": score,
            "moto_label": _moto_label(score),
            "sunrise": _safe(daily.get("sunrise"), i),
            "sunset": _safe(daily.get("sunset"), i),
        })

    return result


def _build_hourly(om_data: dict, ensemble: dict[str, dict[str, Any]] | None = None) -> list[dict]:
    """
    Hourly items, each with its own moto score and risk flags.

    Values come from Open-Meteo. When the model ensemble is available they are
    pulled toward the national models (their mean, the median for rain), the
    weather code is the one most models back, and the hour also carries how
    much those models agree (see ENSEMBLE_* above).
    """
    hourly = om_data.get("hourly", {})
    times = hourly.get("time", [])
    sun_by_date = _sun_times_by_date(om_data)
    result = []
    for i, t in enumerate(times):
        ens_hour = ensemble.get(str(t)) if ensemble else None
        means: dict[str, float] = ens_hour["means"] if ens_hour else {}
        code = _consensus_code(_safe(hourly.get("weather_code"), i), ens_hour.get("codes", []) if ens_hour else [])
        temp = _blend_with_model_mean(_safe(hourly.get("temperature_2m"), i),
                                      means.get("temperature_2m"))
        feels = _blend_with_model_mean(_safe(hourly.get("apparent_temperature"), i),
                                       means.get("apparent_temperature"))
        precipitation = _blend_with_model_mean(_safe(hourly.get("precipitation"), i),
                                               means.get("precipitation"))
        probability = _safe(hourly.get("precipitation_probability"), i)
        gusts = _blend_with_model_mean(_safe(hourly.get("wind_gusts_10m"), i),
                                       means.get("wind_gusts_10m"))
        humidity = _safe(hourly.get("relative_humidity_2m"), i)
        visibility = _safe(hourly.get("visibility"), i)
        dew_point_raw = _safe(hourly.get("dew_point_2m"), i)
        dew_point = dew_point_raw if dew_point_raw is not None else _dew_point_c(temp, humidity)
        is_day = _hour_is_day(_safe(hourly.get("is_day"), i), t, sun_by_date)
        ground_code = _ground_code(code, precipitation, probability)
        road_temp = _road_surface_temp(temp, humidity, ground_code, precipitation, is_day=is_day)
        frost_risk = _frost_risk(temp, road_temp, dew_point, precipitation, ground_code)
        score = _moto_score(feels, gusts, precipitation, code, probability,
                            visibility_m=visibility, frost_risk=frost_risk)
        character = _rain_character(_safe(hourly.get("cape"), i),
                                    _safe(hourly.get("convective_inhibition"), i))
        # Scored on the model's own code, shown on the one the hour deserves.
        display_code = _effective_display_code(code, precipitation, probability, character)
        result.append({
            "time": t,
            "temperature": temp,
            "feels_like": feels,
            "precipitation_mm": precipitation,
            "precipitation_probability": probability,
            "rain_intensity": _rain_intensity(precipitation),
            "wind_speed_kmh": _blend_with_model_mean(_safe(hourly.get("wind_speed_10m"), i),
                                                     means.get("wind_speed_10m")),
            "wind_gusts_kmh": gusts,
            "weather_code": display_code,
            "icon": _wmo_icon(display_code),
            "description": _display_description(code, precipitation, probability, character),
            "rain_character": character,
            "uv_index": _safe(hourly.get("uv_index"), i),
            "relative_humidity": humidity,
            "surface_pressure": _safe(hourly.get("surface_pressure"), i),
            "pressure_msl": _safe(hourly.get("pressure_msl"), i),
            "dew_point_2m": dew_point_raw,
            "cloud_cover": _safe(hourly.get("cloud_cover"), i),
            "visibility": visibility,
            "wind_direction_10m": _safe(hourly.get("wind_direction_10m"), i),
            "is_day": is_day,
            "road_surface_temp": road_temp,
            # The likely range near now, set by _apply_road_surface.
            "road_surface_range": None,
            "frost_risk": frost_risk,
            # Set once the whole series is known (_apply_wet_road).
            "wet_road": None,
            "moto_score": score,
            "moto_label": _moto_label(score),
            "forecast_confidence": ens_hour["confidence"] if ens_hour else None,
            "model_count": ens_hour["models"] if ens_hour else None,
            # Filled by _fuse_rain when other sources speak about rain.
            "rain_sources": None,
            "precipitation_range_mm": None,
            # The models' own code, before display: _settle_hours re-reads it once
            # the probability is fused. Removed before the answer leaves.
            "_code": code,
            # How many national models give rain, for the arbiter of the current hour.
            "_wet_models": ens_hour.get("wet_models") if ens_hour else None,
            "_rain_models": ens_hour.get("rain_models") if ens_hour else None,
            # What the asphalt's heat balance needs (_apply_road_surface).
            **_road_inputs(hourly, i, ens_hour),
        })
    return result


# The hourly forecasts of MET Norway and Pirate Weather join Open-Meteo's
# (which already carries the seamless blend and the national models' mean,
# weight HOURLY_BASE_WEIGHT together). Only hours a provider forecasts on the
# hour count: MET's 6-hour blocks past the first days are left out.
HOURLY_BASE_WEIGHT = 3.0
HOURLY_PROVIDER_WEIGHTS: dict[str, float] = {"met-norway": 1.1, "pirate-weather": 0.8}
_HOURLY_PROVIDER_FIELDS = ("temperature", "relative_humidity", "wind_speed_kmh", "wind_gusts_kmh")


def _provider_hours(met: dict | None, pirate: dict | None, utc_offset_seconds: int) -> dict[str, dict[str, dict[str, float]]]:
    """Per provider, per local hour "YYYY-MM-DDTHH:00": its temperature, humidity, wind and gusts."""
    out: dict[str, dict[str, dict[str, float]]] = {"met-norway": {}, "pirate-weather": {}}
    try:
        series = met["properties"]["timeseries"] if isinstance(met, dict) else []
    except (KeyError, TypeError):
        series = []
    for step in series if isinstance(series, list) else []:
        if not isinstance(step, dict) or "next_1_hours" not in (step.get("data") or {}):
            continue
        moment = rain_fusion._parse_utc(step.get("time"))
        details = ((step.get("data") or {}).get("instant") or {}).get("details") or {}
        if moment is None:
            continue
        row = {
            "temperature": _to_float(details.get("air_temperature")),
            "relative_humidity": _to_float(details.get("relative_humidity")),
            "wind_speed_kmh": _mps_to_kmh(details.get("wind_speed")),
            "wind_gusts_kmh": _mps_to_kmh(details.get("wind_speed_of_gust")),
        }
        out["met-norway"][rain_fusion._local_hour(moment, utc_offset_seconds)] = {
            k: v for k, v in row.items() if v is not None}
    rows = ((pirate or {}).get("hourly") or {}).get("data") if isinstance(pirate, dict) else None
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict):
            continue
        moment = rain_fusion._parse_utc(item.get("time"))
        if moment is None:
            continue
        humidity = _to_float(item.get("humidity"))
        row = {
            "temperature": _to_float(item.get("temperature")),
            "relative_humidity": humidity * 100 if humidity is not None else None,
            "wind_speed_kmh": _mps_to_kmh(item.get("windSpeed")),
            "wind_gusts_kmh": _mps_to_kmh(item.get("windGust")),
            "uv_index": _to_float(item.get("uvIndex")),
            "visibility": (_to_float(item.get("visibility")) * 1000
                           if _to_float(item.get("visibility")) is not None else None),
        }
        out["pirate-weather"][rain_fusion._local_hour(moment, utc_offset_seconds)] = {
            k: v for k, v in row.items() if v is not None}
    return out


def _owm_visibility_hours(owm_forecast: dict | None, utc_offset_seconds: int) -> dict[str, float]:
    """OpenWeatherMap's 3-hour visibility (m), given to each hour of its block."""
    out: dict[str, float] = {}
    for item in (owm_forecast or {}).get("list") or [] if isinstance(owm_forecast, dict) else []:
        if not isinstance(item, dict):
            continue
        moment = rain_fusion._parse_utc(item.get("dt"))
        visibility = _to_float(item.get("visibility"))
        if moment is None or visibility is None:
            continue
        for shift in (-1, 0, 1):
            out.setdefault(rain_fusion._local_hour(moment + timedelta(hours=shift), utc_offset_seconds), visibility)
    return out


# UV: Open-Meteo (CAMS) and Pirate Weather; MET gives only a clear-sky UV.
HOURLY_UV_WEIGHTS: dict[str, float] = {"open-meteo": 1.2, "pirate-weather": 0.8}


def _blend_provider_hours(hourly: list[dict], met: dict | None, pirate: dict | None,
                          utc_offset_seconds: int, owm_forecast: dict | None = None) -> None:
    """Pull every hour toward MET Norway's and Pirate Weather's own forecast, in place.

    The real feel moves with the temperature, and the hour is rescored. The UV
    index is weighed from Open-Meteo and Pirate Weather; the visibility is the
    median of Open-Meteo, Pirate Weather and OpenWeatherMap, each read up to
    VISIBILITY_CAP_M, so one model's lone fog does not decide an hour alone.
    """
    by_provider = _provider_hours(met, pirate, utc_offset_seconds)
    owm_visibility = _owm_visibility_hours(owm_forecast, utc_offset_seconds)
    if not any(by_provider.values()) and not owm_visibility:
        return
    for hour in hourly:
        slot = str(hour.get("time", ""))[:13] + ":00"
        changed = False
        old_temp = hour.get("temperature")
        pirate_hour = by_provider.get("pirate-weather", {}).get(slot) or {}
        if hour.get("uv_index") is not None and pirate_hour.get("uv_index") is not None:
            hour["uv_index"] = round(_weighted_avg(
                [float(hour["uv_index"]), pirate_hour["uv_index"]],
                [HOURLY_UV_WEIGHTS["open-meteo"], HOURLY_UV_WEIGHTS["pirate-weather"]]), 1)
        votes = [v for v in (_to_float(hour.get("visibility")), pirate_hour.get("visibility"),
                             owm_visibility.get(slot)) if v is not None]
        if len(votes) > 1:
            visibility = float(_median([min(VISIBILITY_CAP_M, max(0.0, v)) for v in votes]))
            if visibility != hour.get("visibility"):
                hour["visibility"] = round(visibility)
                changed = True
        for field in _HOURLY_PROVIDER_FIELDS:
            base = hour.get(field)
            if base is None:
                continue
            values, weights = [float(base)], [HOURLY_BASE_WEIGHT]
            for name, weight in HOURLY_PROVIDER_WEIGHTS.items():
                value = (by_provider.get(name, {}).get(slot) or {}).get(field)
                if value is not None:
                    values.append(value)
                    weights.append(weight)
            if len(values) > 1:
                hour[field] = _weighted_avg(values, weights)
                changed = True
        if not changed:
            continue
        if old_temp is not None and hour.get("temperature") is not None and hour.get("feels_like") is not None:
            hour["feels_like"] = round(float(hour["feels_like"]) + float(hour["temperature"]) - float(old_temp), 2)
        _rescore_hour(hour)


def _apply_cell_temperature_bias(hourly: list[dict], bias_c: float | None) -> None:
    """Take out what the log says the models add to the temperature in this cell, in place.

    calibration.learn_values compares Open-Meteo's temperature an hour ahead
    with the official station of the same cell; a cell where it keeps running
    warm or cold (a valley, a city) gets every hour corrected by that amount,
    already halved and capped there. The real feel moves with it.
    """
    if not bias_c:
        return
    for hour in hourly:
        changed = False
        for field in ("temperature", "feels_like"):
            if hour.get(field) is not None:
                hour[field] = round(float(hour[field]) - bias_c, 2)
                changed = True
        if changed:
            _rescore_hour(hour)


def _settle_hours(hourly: list[dict]) -> None:
    """Re-judge every hour's rain against its final, fused probability, in place.

    _build_hourly picks each hour's code and words with Open-Meteo's own
    probability; the fusion then replaces that number with what all sources
    agree on. Without this pass an hour Open-Meteo gave 30% kept "Ploaie
    posibilă" after the fusion brought it to 5%, and a model trace (0.2 mm)
    at 0% kept its rain code, "Urme" and a wet road. Here a trace under
    UNBACKED_TRACE_MAX_MM_H that the sources give under
    CODE_ACTIVE_MIN_PROBABILITY is dropped, the display code and words are
    chosen again from the models' code, and the hour is rescored.
    """
    for hour in hourly:
        probability = hour.get("precipitation_probability")
        amount = hour.get("precipitation_mm")
        if (
            amount is not None
            and 0 < amount < UNBACKED_TRACE_MAX_MM_H
            and probability is not None
            and probability < CODE_ACTIVE_MIN_PROBABILITY
        ):
            amount = 0.0
            hour["precipitation_mm"] = amount
            hour["rain_intensity"] = _rain_intensity(amount)
        code = hour.get("_code", hour.get("weather_code"))
        # Rain or snow: the models' code against the hour's own air (wet-bulb).
        phase = arbiter.hour_phase(_to_float(hour.get("temperature")), _to_float(hour.get("relative_humidity")), code)
        if phase == "rain" or (amount or 0) >= CODE_ACTIVE_MIN_AMOUNT_MM:
            code = _code_in_phase(code, phase)
        character = hour.get("rain_character")
        display_code = _effective_display_code(code, amount, probability, character)
        hour["weather_code"] = display_code
        hour["icon"] = _wmo_icon(display_code)
        hour["description"] = _display_description(code, amount, probability, character)
        _rescore_hour(hour)


def _strip_private(hourly: list[dict]) -> None:
    """Drop the working fields (leading underscore) before the hours are sent."""
    for hour in hourly:
        for key in [k for k in hour if k.startswith("_")]:
            del hour[key]


def _calibration_since() -> str:
    """The oldest issue hour the calibration window reads, as the log stores it."""
    start = datetime.now(timezone.utc) - timedelta(days=calibration.WINDOW_DAYS)
    return start.strftime("%Y-%m-%dT%H")


def _fuse_rain(
    hourly: list[dict],
    ensemble: dict[str, dict[str, Any]],
    *,
    rain_ensemble: dict | None,
    pirate: dict | None,
    owm_forecast: dict | None,
    met: dict | None,
    utc_offset_seconds: int,
    learned: calibration.Snapshot | None = None,
) -> tuple[int | None, dict[str, dict[str, float]]]:
    """Give every hour the chance of rain all sources agree on, and rescore it, in place.

    The hour keeps Open-Meteo's amount blend (see _build_hourly); what changes
    is the probability, plus "rain_sources" (how many sources give rain out of
    how many) and "precipitation_range_mm" (the ensembles' 25th to 90th
    percentile), which the app shows to explain the number. Returns how many
    ensemble runs answered (None without the ensembles) and, per hour, each
    source's own chance of rain (0-1), for the verification log.

    ``learned`` carries what the verification log taught us: which sources to
    trust more here, and how the fused percentage compares with what actually
    happened. Without it the hand-set weights stand and the number is untouched.
    """
    weights = learned.weights if learned else None
    reliability = learned.reliability if learned else ()
    by_source = {
        "ensemble": rain_fusion.ensemble_votes(rain_ensemble),
        "pirate-weather": rain_fusion.pirate_votes(pirate, utc_offset_seconds),
        "openweathermap": rain_fusion.owm_votes(owm_forecast, utc_offset_seconds),
        "met-norway": rain_fusion.met_votes(met, utc_offset_seconds),
    }
    per_source: dict[str, dict[str, float]] = {}
    for hour in hourly:
        slot = str(hour.get("time", ""))[:13] + ":00"
        models = ensemble.get(str(hour.get("time", ""))) or {}
        votes = {name: source_votes.get(slot) for name, source_votes in by_source.items()}
        own = {name: float(vote["probability"]) for name, vote in votes.items() if vote is not None}
        if hour.get("precipitation_probability") is not None:
            own["open-meteo"] = float(hour["precipitation_probability"]) / 100
        if models.get("rain_models"):
            own["models"] = models["wet_models"] / models["rain_models"]
        per_source[str(hour.get("time", ""))] = own
        fused = rain_fusion.fuse_hour(
            open_meteo_probability=hour.get("precipitation_probability"),
            wet_models=models.get("wet_models", 0),
            rain_models=models.get("rain_models", 0),
            votes=votes,
            weights=weights,
            model_amount=hour.get("precipitation_mm"),
        )
        if fused is None:
            continue
        if fused.get("amount_mm") is not None:
            hour["precipitation_mm"] = fused["amount_mm"]
            hour["rain_intensity"] = _rain_intensity(fused["amount_mm"])
        # What the log says hours like this one actually did.
        hour["precipitation_probability"] = calibration.calibrated(
            fused["probability"], reliability
        )
        hour["rain_sources"] = {"wet": fused["wet_sources"], "total": fused["total_sources"]}
        hour["precipitation_range_mm"] = list(fused["range"]) if fused["range"] else None
        _rescore_hour(hour)
    return max((vote["members"] for vote in by_source["ensemble"].values()), default=None), per_source


# ---------------------------------------------------------------------------
# Verification snapshot
# ---------------------------------------------------------------------------
# weather_service only builds the snapshot; main.py plugs in the writer
# (verification.record) when a database is configured, so this module never
# depends on the storage layer.

_verification_sink: Callable[[dict[str, Any]], None] | None = None


def set_verification_sink(sink: Callable[[dict[str, Any]], None] | None) -> None:
    """Where snapshots go (must return at once); None turns the log off."""
    global _verification_sink
    _verification_sink = sink


def _utc_hour_of_local(local_iso: str, utc_offset_seconds: int) -> str | None:
    """Local "YYYY-MM-DDTHH:MM" -> UTC "YYYY-MM-DDTHH"."""
    try:
        local = datetime.strptime(local_iso[:16], "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    return (local - timedelta(seconds=utc_offset_seconds)).strftime("%Y-%m-%dT%H")


def _utc_hour_of(iso_utc: str | None) -> str | None:
    """"2026-09-14T08:12:00Z" -> "2026-09-14T08"."""
    parsed = _parse_observation_time(iso_utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H") if parsed else None


def _verification_snapshot(
    *,
    cell: tuple[float, float],
    om_data: dict,
    hourly: list[dict],
    rain_by_source: dict[str, dict[str, float]],
    stations: dict[str, dict | None],
    metar_obs: dict | None,
    now_utc: datetime,
) -> dict[str, Any]:
    """The rows verification.record writes for this answer (see verification.py)."""
    offset = int(om_data.get("utc_offset_seconds") or 0)
    raw = om_data.get("hourly") or {}
    times = [str(h.get("time", "")) for h in hourly]
    index = _current_hour_index(om_data, times)
    issued = now_utc.strftime("%Y-%m-%dT%H")
    key = verification.cell_key(cell)
    forecasts: list[dict[str, Any]] = []
    for lead in verification.LEAD_HOURS if index is not None else ():
        i = index + lead
        if i >= len(hourly):
            break
        hour = hourly[i]
        valid = _utc_hour_of_local(times[i], offset)
        if valid is None:
            continue
        own = rain_by_source.get(times[i], {})
        row: dict[str, Any] = {
            "cell": key, "issued_hour": issued, "valid_hour": valid, "lead_h": lead,
            "temp": hour.get("temperature"), "om_temp": _safe(raw.get("temperature_2m"), i),
            "gusts": hour.get("wind_gusts_kmh"), "precip_mm": hour.get("precipitation_mm"),
            "precip_prob": hour.get("precipitation_probability"),
        }
        for name in verification.RAIN_SOURCES:
            row[f"prob_{name.replace('-', '_')}"] = own.get(name)
        forecasts.append(row)

    observations: list[dict[str, Any]] = []
    for source, station in stations.items():
        hour = _utc_hour_of(station.get("observed_at")) if station else None
        if not station or hour is None:
            continue
        precip = station.get("precipitation")
        observations.append({
            "cell": key, "hour": hour, "source": source,
            "station": station.get("station") or station.get("station_id"),
            "distance_km": station.get("distance_km"), "temp": station.get("temp"),
            "gusts": station.get("wind_gusts_kmh"), "precip_mm": precip,
            "raining": None if precip is None else int(precip >= CODE_ACTIVE_MIN_AMOUNT_MM),
        })
    if metar_obs and _utc_hour_of(metar_obs.get("observed_at")):
        code = metar_obs.get("wmo_code")
        observations.append({
            "cell": key, "hour": _utc_hour_of(metar_obs.get("observed_at")), "source": "metar",
            "station": metar_obs.get("station"), "distance_km": metar_obs.get("distance_km"),
            # An airport reports what falls, not how much: rain, snow or storm is "raining".
            "raining": int(code is not None and code >= STALE_CODE_MIN),
        })
    return {"cell": key, "issued_hour": issued, "forecasts": forecasts, "observations": observations}


def _safe(lst: list | None, i: int) -> Any:
    if lst is None or i >= len(lst):
        return None
    return lst[i]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _with_ttl(
    fetch: Callable[[], Awaitable[Any]], ttl_s: float
) -> Callable[[], Awaitable[tuple[Any, float]]]:
    """Adapt a provider fetch that returns a value to the cache's (value, ttl) form."""
    async def fetch_with_ttl() -> tuple[Any, float]:
        return await fetch(), ttl_s
    return fetch_with_ttl


# --- Last good answer ------------------------------------------------------
# Open-Meteo is the primary source, and the app's own fallback is Open-Meteo
# again, asked straight from the browser. So when it refuses us, both legs fail
# at once and the rider gets an error card. Twenty-minute-old weather is not
# the same as no weather, so the last good answer per cell is kept and served
# instead, saying how old it is and what went wrong.
_last_good: OrderedDict[Hashable, tuple[float, dict[str, Any]]] = OrderedDict()
_LAST_GOOD_MAX_ENTRIES = 200
# Beyond this an old answer stops being useful and the error is the honest reply.
LAST_GOOD_MAX_AGE_S = 3 * 3600

_StoreKey = tuple[tuple[float, float], int]


def _store_cell(key: _StoreKey) -> str:
    """The cache key as the store spells it: "44.4500,26.1000"."""
    (lat, lon), _days = key
    return f"{lat:.4f},{lon:.4f}"


def _keep_in_memory(key: _StoreKey, entry: tuple[float, dict[str, Any]]) -> None:
    _last_good[key] = entry
    _last_good.move_to_end(key)
    while len(_last_good) > _LAST_GOOD_MAX_ENTRIES:
        _last_good.popitem(last=False)


def _remember_good(key: _StoreKey, payload: dict[str, Any]) -> None:
    stored_at = time.time()
    _keep_in_memory(key, (stored_at, payload))
    # This process may not be the one that needs it: Cloud Run scales to zero,
    # so the instance holding the answer is usually gone by the next request.
    last_good.remember(_store_cell(key), key[1], stored_at, payload)


def _mark_stale(stored_at: float, payload: dict[str, Any], reason: str) -> dict[str, Any] | None:
    """The answer, marked with its age and what went wrong; None when too old."""
    age_s = time.time() - stored_at
    if age_s > LAST_GOOD_MAX_AGE_S:
        return None
    answer = dict(payload)
    answer["stale"] = {
        "age_min": int(age_s // 60),
        "reason": reason[:160] or None,
    }
    return answer


async def _stale_answer(key: _StoreKey, reason: str) -> dict[str, Any] | None:
    """The last good answer for this cell, from memory or, failing that, the store."""
    entry = _last_good.get(key)
    if entry is not None:
        answer = _mark_stale(entry[0], entry[1], reason)
        if answer is not None:
            return answer
        del _last_good[key]
    stored = await last_good.load(_store_cell(key), key[1])
    if stored is None:
        return None
    answer = _mark_stale(stored[0], stored[1], reason)
    if answer is None:
        return None
    _keep_in_memory(key, stored)  # a cold instance warms itself from the store
    return answer


_URL_IN_TEXT = re.compile(r"https?://\S+")
# An upstream can answer with a whole HTML page; the screen gets a line.
_REASON_MAX = 200


def failure_reason(exc: BaseException) -> str:
    """Short, human-readable cause for the screen ("Open-Meteo error 429: ...").

    This text reaches the rider's screen and the 502 body, so it must never
    carry a URL: httpx writes the request URL into its own messages, and a
    provider key can live in a URL. Our own ValueErrors are written here and
    already say what happened, so they are used as they are; everything else
    is described rather than quoted, and any URL that still slips in is cut.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        head = f"HTTP {exc.response.status_code}"
        detail = _upstream_detail(exc.response)
        return f"{head}: {detail}" if detail else head
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "Timp depășit la surse"
    if isinstance(exc, ValueError):
        text = _URL_IN_TEXT.sub("<url>", " ".join(str(exc).split()))
        return text[:_REASON_MAX] if text else type(exc).__name__
    return type(exc).__name__


async def get_weather(
    lat: float,
    lon: float,
    city_name: str,
    owm_api_key: str,
    forecast_days: int = 7,
    pirate_weather_key: str = "",
    met_user_agent: str | None = None,
    weatherxm_api_key: str = "",
    netatmo_client_id: str = "",
    netatmo_client_secret: str = "",
    netatmo_refresh_token: str = "",
    stations: bool = True,
) -> dict[str, Any]:
    """
    Fetch and aggregate weather data from Open-Meteo (and its five-model
    ensemble), OpenWeatherMap, MET Norway, Pirate Weather, and measurements:
    official stations (MeteoGate), airports (METAR), WeatherXM and Netatmo;
    plus Meteoalarm and ANM nowcasting warnings.
    Returns a unified JSON-serialisable dict; current.source_status says what
    each source did for this answer.
    forecast_days: 7 (free) or 14 (premium — Open-Meteo supports up to 16).
    met_user_agent: optional; defaults to the MET_NORWAY_USER_AGENT env value.

    The whole call is bounded by WEATHER_TOTAL_BUDGET_S. Optional providers
    that miss OPTIONAL_PROVIDER_BUDGET_S are left out; Open-Meteo is required
    and its failure (or a blown budget) raises.
    """
    key = (_coord_key(lat, lon), int(forecast_days))
    try:
        answer = await asyncio.wait_for(
            _collect_weather(
                lat, lon, city_name, owm_api_key, forecast_days, pirate_weather_key,
                _resolve_met_user_agent(met_user_agent), weatherxm_api_key,
                netatmo_client_id, netatmo_client_secret, netatmo_refresh_token,
                stations=stations,
            ),
            timeout=WEATHER_TOTAL_BUDGET_S,
        )
    except TimeoutError as exc:
        logger.warning("Weather aggregation exceeded the %.1fs budget without Open-Meteo data",
                       WEATHER_TOTAL_BUDGET_S)
        stale = await _stale_answer(key, "Timp depășit la surse")
        if stale is not None:
            logger.info("serving the last good answer, %d min old", stale["stale"]["age_min"])
            return stale
        raise RuntimeError("Weather data not available within the time budget") from exc
    except Exception as exc:
        reason = failure_reason(exc)
        stale = await _stale_answer(key, reason)
        if stale is None:
            raise
        logger.warning("sources failed (%s); serving the last good answer, %d min old",
                       reason, stale["stale"]["age_min"])
        return stale
    answer["stale"] = None
    _remember_good(key, answer)
    return answer


def _weatherxm_row(
    *, configured: bool, raw: Any, norm: dict | None, note: dict[str, Any] | None
) -> dict[str, Any]:
    """WeatherXM's row: what it gave, or why it gave nothing.

    Silence had exactly one word for four different situations, which is how a
    spent quota looked the same as a dead station. Each one now says itself.
    """
    if not configured:
        return {"id": "weatherxm", "status": "off"}
    if norm:
        return {
            "id": "weatherxm",
            "status": "used",
            "station": norm.get("station"),
            "distance_km": norm.get("distance_km"),
            "observed_at": norm.get("observed_at"),
        }
    reason = (note or {}).get("reason")
    detail = (note or {}).get("detail")
    if reason == "rate-limited":
        retry_at = (note or {}).get("retry_at")
        return {
            "id": "weatherxm",
            "status": "rate-limited",
            "retry_at": (datetime.fromtimestamp(retry_at, tz=timezone.utc).isoformat()
                         if isinstance(retry_at, (int, float)) else None),
            "detail": detail,
        }
    if reason in ("budget", "paced"):
        retry_at = (note or {}).get("retry_at")
        return {
            "id": "weatherxm",
            "status": "paused",
            # "paced": the next request of the day comes later today, not tomorrow.
            "reason": reason,
            "retry_at": (datetime.fromtimestamp(retry_at, tz=timezone.utc).isoformat()
                         if isinstance(retry_at, (int, float)) else None),
        }
    if reason == "key-rejected":
        return {"id": "weatherxm", "status": "key-rejected", "detail": detail}
    if reason in ("none-nearby", "no-stations"):
        return {"id": "weatherxm", "status": "none-nearby"}
    # A station answered but the reading was too old, or had no usable time.
    if raw is not None:
        return {"id": "weatherxm", "status": "stale"}
    return {"id": "weatherxm", "status": "no-data"}


def _netatmo_row(
    *, configured: bool, raw: Any, norm: dict | None, note: dict[str, Any] | None
) -> dict[str, Any]:
    """Netatmo's row: the station behind the reading, or why there is none.

    "none-nearby" when stations answered but none measured lately; otherwise
    "no-data" with a reason the app can word: "unavailable" (Netatmo's server
    failed), "token" (the access was refused), "slow" (the first answer for the
    area did not come in time; the next one will).
    """
    if not configured:
        return {"id": "netatmo", "status": "off"}
    if norm:
        return {
            "id": "netatmo",
            "status": "used",
            "station": norm.get("station"),
            "distance_km": norm.get("distance_km"),
            "observed_at": norm.get("observed_at"),
        }
    reason = (note or {}).get("reason")
    if reason == "rate-limited":
        retry_at = (note or {}).get("retry_at")
        return {
            "id": "netatmo",
            "status": "rate-limited",
            "retry_at": (datetime.fromtimestamp(retry_at, tz=timezone.utc).isoformat()
                         if isinstance(retry_at, (int, float)) else None),
        }
    if raw is not None:
        return {"id": "netatmo", "status": "none-nearby"}
    return {"id": "netatmo", "status": "no-data", "reason": reason or "slow", "detail": (note or {}).get("detail")}


def _source_status(
    *,
    current: dict[str, Any],
    keys: dict[str, bool],
    used: dict[str, bool],
    stations: tuple[Any, dict | None],
    airports: tuple[Any, dict | None],
    weatherxm: tuple[Any, dict | None, dict[str, Any] | None],
    warnings: dict[str, tuple[Any, int]],
    rain_ensemble_members: int | None = None,
    netatmo: tuple[Any, dict | None, dict[str, Any] | None] = (None, None, None),
    community: tuple[Any, dict | None] = (None, None),
    radar: dict[str, float] | None = None,
    lightning: tuple[bool, dict[str, Any] | None] = (False, None),
) -> list[dict[str, Any]]:
    """
    Every source and what it did for this answer, for the "data sources" view.

    status: "used" (it contributed), "off" (not configured on this server),
    "none-nearby" (answered, but nothing close enough or fresh enough),
    "no-data" (did not answer in time, failed, or had nothing to give),
    and for WeatherXM also "rate-limited" (the monthly quota is spent, with when
    it comes back), "paused" (the app's own daily budget is spent, until the
    next UTC day), "key-rejected" (the key was refused, which no amount of
    waiting fixes) and "stale" (a station answered, but too long ago to count).
    Both of the first two carry the other side's own wording as "detail".
    Warning feeds are "used" when they were read, with how many apply here.
    """
    out: list[dict[str, Any]] = [
        {"id": "open-meteo", "status": "used"},
        {"id": "model-ensemble", "status": "used" if current.get("model_count") else "no-data",
         "models": current.get("model_count")},
        {"id": "rain-ensemble", "status": "used" if rain_ensemble_members else "no-data",
         "members": rain_ensemble_members},
    ]
    for source in ("openweathermap", "met-norway", "pirate-weather"):
        configured = keys.get(source, True)
        out.append({"id": source, "status": "used" if used[source] else ("no-data" if configured else "off")})

    raw, norm = stations
    out.append({
        "id": "official-stations",
        "status": "used" if norm else ("none-nearby" if raw is not None else "no-data"),
        "station": norm.get("station") if norm else None,
        "distance_km": norm.get("distance_km") if norm else None,
        "observed_at": norm.get("observed_at") if norm else None,
    })
    raw, obs = airports
    out.append({
        "id": "metar",
        # A list without one fresh report is an outage, not a quiet sky.
        "status": "used" if obs else ("none-nearby" if metar.fresh(raw) else "stale" if raw is not None else "no-data"),
        "station": (obs.get("name") or obs.get("station")) if obs else None,
        "distance_km": obs.get("distance_km") if obs else None,
        "observed_at": obs.get("observed_at") if obs else None,
    })
    raw, norm, note = weatherxm
    out.append(_weatherxm_row(configured=keys.get("weatherxm", True), raw=raw, norm=norm, note=note))
    raw, norm, note = netatmo
    out.append(_netatmo_row(configured=keys.get("netatmo", True), raw=raw, norm=norm, note=note))
    raw, norm = community
    if not keys.get("sensor-community", True):
        out.append({"id": "sensor-community", "status": "off"})
    else:
        out.append({
            "id": "sensor-community",
            "status": "used" if norm else ("none-nearby" if raw is not None else "no-data"),
            "sensors": norm.get("sensors") if norm else None,
            "distance_km": norm.get("distance_km") if norm else None,
            "observed_at": norm.get("observed_at") if norm else None,
        })
    # The radar's rain of the last hours here, for the road's state after rain.
    out.append({
        "id": "opera-radar",
        "status": "used" if radar else "no-data",
        "hours": len(radar) if radar else None,
        "rain_mm": round(sum(radar.values()), 1) if radar else None,
    })
    # Flashes seen from space around here: "used" whenever the files were read, flashes or not.
    configured, flashes = lightning
    out.append({
        "id": "mtg-lightning",
        "status": ("used" if flashes is not None else "no-data") if configured else "off",
        "count": flashes.get("count") if flashes else None,
        "distance_km": flashes.get("nearest_km") if flashes else None,
        "observed_at": flashes.get("observed_until") if flashes else None,
    })

    for source, (feed, count) in warnings.items():
        out.append({"id": source, "status": "used" if feed is not None else "no-data", "count": count})
    return out


async def _collect_weather(
    lat: float,
    lon: float,
    city_name: str,
    owm_api_key: str,
    forecast_days: int,
    pirate_weather_key: str,
    met_user_agent: str,
    weatherxm_api_key: str,
    netatmo_client_id: str,
    netatmo_client_secret: str,
    netatmo_refresh_token: str,
    stations: bool = True,
) -> dict[str, Any]:
    """Fetch every provider concurrently (cached, time-bounded) and merge them.

    ``stations=False`` leaves out the station networks asked one area at a
    time (WeatherXM, Netatmo, Sensor.Community): a forecast for later, such as
    a route point's, needs no "now" measured there, and those services have
    tight limits. The country-wide feeds (official stations, airports) stay.
    """
    days = min(max(int(forecast_days), 1), 16)
    cell = _coord_key(lat, lon)
    if not stations:
        weatherxm_api_key = netatmo_client_id = netatmo_client_secret = netatmo_refresh_token = ""

    async def community() -> Any | None:
        if not stations:
            return None
        return await _cached_optional("Sensor.Community", ("sensor-community", cell), _with_ttl(
            lambda: sensor_community.fetch_area(cell[0], cell[1], client), TTL_COMMUNITY_S))

    async with http_client_scope() as client:
        (om_data, ens_raw, rain_ens_raw, area_raw, past_rain_raw, owm_current, owm_forecast, owm_air, om_air, met_raw,
         pw_raw, wxm_raw, netatmo_raw, community_raw, radar_rain, meteoalarm_feed, stations_raw, metar_raw,
         nowcast_feed, lightning) = await asyncio.gather(
            _forecast_cache.get_or_fetch(
                ("open-meteo", cell, days),
                _with_ttl(lambda: _fetch_openmeteo(lat, lon, client, forecast_days=days),
                          TTL_OPENMETEO_S),
            ),
            _cached_optional("Open-Meteo ensemble", ("om-ensemble", cell, days), _with_ttl(
                lambda: _fetch_openmeteo_ensemble(lat, lon, client, forecast_days=days),
                TTL_ENSEMBLE_S)),
            _cached_optional("Open-Meteo rain ensemble", ("rain-ensemble", cell, days), _with_ttl(
                lambda: _fetch_rain_ensemble(lat, lon, client, forecast_days=days),
                TTL_RAIN_ENSEMBLE_S)),
            _cached_optional("Open-Meteo rain area", ("rain-area", cell), _with_ttl(
                lambda: _fetch_rain_area(lat, lon, client), TTL_RAIN_AREA_S)),
            _cached_optional("Open-Meteo past rain", ("past-rain", cell), _with_ttl(
                lambda: _fetch_past_rain(lat, lon, client), TTL_PAST_RAIN_S)),
            _cached_optional("OWM current", ("owm-current", cell), _with_ttl(
                lambda: _fetch_owm_current(lat, lon, owm_api_key, client), TTL_OWM_S)),
            _cached_optional("OWM forecast", ("owm-forecast", cell), _with_ttl(
                lambda: _fetch_owm_forecast(lat, lon, owm_api_key, client), TTL_OWM_S)),
            _cached_optional("OWM air", ("owm-air", cell), _with_ttl(
                lambda: _fetch_owm_air(lat, lon, owm_api_key, client), TTL_OWM_S)),
            _cached_optional("Open-Meteo air quality", ("om-air", cell), _with_ttl(
                lambda: _fetch_openmeteo_air_quality(lat, lon, client), TTL_AIR_QUALITY_S)),
            # MET's fetch already returns (data, ttl from the Expires header).
            _cached_optional("MET Norway", ("met-norway", cell),
                             lambda: _fetch_met_norway(lat, lon, client, met_user_agent)),
            _cached_optional("Pirate Weather", ("pirate-weather", cell), _with_ttl(
                lambda: _fetch_pirate_weather(lat, lon, pirate_weather_key, client), TTL_PIRATE_S)),
            # Station providers keep their own per-area caches, budgets and backoff.
            _await_optional("WeatherXM", _fetch_weatherxm(lat, lon, weatherxm_api_key, client)),
            _await_optional("Netatmo", _fetch_netatmo(
                lat, lon, netatmo_client_id, netatmo_client_secret, netatmo_refresh_token, client)),
            community(),
            # The radar's files are shared by every place; most requests only read them.
            _await_optional("OPERA radar", opera_radar.measured_rain(lat, lon, client)),
            # One feed covers the whole country, so every location shares the entry.
            _cached_optional("Meteoalarm", ("meteoalarm", meteoalarm.feed_url()), _with_ttl(
                lambda: meteoalarm.fetch_feed(client, met_user_agent), TTL_METEOALARM_S)),
            _cached_optional("Official stations", ("official-stations", cell), _with_ttl(
                lambda: official_stations.fetch(lat, lon, client, met_user_agent), TTL_STATIONS_S)),
            # Airports and nowcasting warnings: one answer for the whole country.
            _metar_reports(client, met_user_agent),
            _cached_optional("ANM nowcasting", ("anm-nowcast",), _with_ttl(
                lambda: anm_nowcast.fetch_feed(client, met_user_agent), TTL_ANM_NOWCAST_S)),
            # Satellite lightning: shared files, like the radar's.
            _await_optional("MTG lightning", mtg_lightning.near(lat, lon, client)),
        )
        official_norm = official_stations.normalize(stations_raw)
        if official_norm and official_norm.get("lat") is not None:
            station_elevation = await _await_optional("Open-Meteo elevation", _elevation_m(
                official_norm["lat"], official_norm["lon"], client))
            official_norm = _altitude_corrected(official_norm, station_elevation,
                                                _to_float(om_data.get("elevation")))

    utc_offset = int(om_data.get("utc_offset_seconds") or 0)
    met_norm = _normalize_met_current(met_raw)
    pw_norm = _normalize_pw_current(pw_raw)
    wxm_norm = _normalize_wxm_current(wxm_raw)
    netatmo_norm = _normalize_netatmo_current(netatmo_raw)
    community_norm = sensor_community.normalize(community_raw, lat, lon)
    metar_obs = metar.nearest(metar_raw, lat, lon)
    met_daily = _aggregate_met_daily(met_raw, utc_offset)

    ensemble = _ensemble_by_time(ens_raw)
    hourly = _build_hourly(om_data, ensemble)
    _blend_provider_hours(hourly, met_raw, pw_raw, utc_offset, owm_forecast)
    learned = calibration.current(rain_fusion.WEIGHTS)
    # What the log learned about the numbers here: station spreads and biases,
    # and how warm or cold the models run in this very cell.
    cell_id = verification.cell_key(cell)
    value_learning = calibration.values_for_cell(learned.values, cell_id) if learned else None
    cell_bias = calibration.cell_temperature_bias(learned.values if learned else None, cell_id)
    # What the airports taught about the models (ml_models.py): the cell's own
    # station bias, where the log has one, wins for the temperature.
    if ml_models.apply(ml_models.current(_ml_client()), om_data, hourly, lat, lon, temperature=not cell_bias):
        for hour in hourly:
            if "ml" in hour:
                _rescore_hour(hour)
    _apply_cell_temperature_bias(hourly, cell_bias)
    rain_members, rain_by_source = _fuse_rain(hourly, ensemble, rain_ensemble=rain_ens_raw, pirate=pw_raw,
                                              owm_forecast=owm_forecast, met=met_raw,
                                              utc_offset_seconds=utc_offset, learned=learned)
    # Off the request path: the log is read at most once a day, in a thread.
    calibration.refresh_soon(_calibration_since(), verification.RAIN_SOURCES, rain_fusion.WEIGHTS)
    _settle_hours(hourly)
    _apply_rain_coverage(hourly, area_raw)
    radar_hours = opera_radar.local_hours(radar_rain, utc_offset)
    road_radar = radar_hours
    # The newest radar hour is the one the gauges just measured: when they all
    # found it dry, the radar's rain in it never landed (virga, clutter).
    now_index = _current_hour_index(om_data, [str(h.get("time", "")) for h in hourly])
    if now_index is not None and _gauges_saw_dry_hour(official_norm, netatmo_norm):
        now_time = str(hourly[now_index].get("time", ""))
        if radar_hours.get(now_time, 0) >= arbiter.WET_MM:
            road_radar = {**radar_hours, now_time: 0.0}
    _apply_wet_road(hourly, past_rain_raw, road_radar)
    current = _merge_current(om_data, owm_current, owm_air, om_air, met_norm, pw_norm,
                             wxm_norm, netatmo_norm, hourly=hourly,
                             official_norm=official_norm, metar_obs=metar_obs, community_norm=community_norm,
                             radar_hours=radar_hours,
                             learned_weights=learned.weights if learned else None,
                             value_learning=value_learning,
                             phase_airports=metar.within(metar_raw, lat, lon, arbiter.PHASE_AIRPORT_MAX_KM))
    # Before the daily scores are built, so the day counts the hours as corrected.
    _carry_measured_bias(om_data, hourly, current,
                         _measured_fields(wxm_norm, netatmo_norm, official_norm, community_norm))
    sky_airport = metar.nearest(metar_raw, lat, lon, max_km=ROAD_SKY_MAX_KM)
    _apply_road_surface(
        om_data, hourly, current, past_rain_raw, lat=lat, lon=lon,
        metar_sky={**sky_airport["sky"], "station": sky_airport.get("station"), "name": sky_airport.get("name"),
                   "distance_km": sky_airport.get("distance_km")} if sky_airport and sky_airport.get("sky") else None,
        station_sun=wxm_norm.get("solar_wm2") if wxm_norm and current.get("is_day") else None,
    )
    current.pop("_score_inputs", None)
    _sync_current_hour(om_data, hourly, current)
    _carry_observed_precip(om_data, hourly, current)
    _strip_private(hourly)
    lightning = _corroborated_lightning(lightning, current)
    if _verification_sink is not None:
        try:
            _verification_sink(_verification_snapshot(
                cell=cell, om_data=om_data, hourly=hourly, rain_by_source=rain_by_source,
                stations={"official": official_norm, "weatherxm": wxm_norm, "netatmo": netatmo_norm},
                metar_obs=metar_obs, now_utc=datetime.now(timezone.utc),
            ))
        except Exception as exc:  # the log must never cost the rider an answer
            logger.warning("verification snapshot failed: %s", type(exc).__name__)
    daily = _merge_daily(om_data, owm_forecast, met_daily, hourly=hourly)
    # Official warnings are advisory on top of our own score, never a source for it.
    county_alerts = meteoalarm.warnings_for(meteoalarm_feed, lat, lon, city_name) if meteoalarm_feed else []
    nowcast_alerts = anm_nowcast.warnings_for(nowcast_feed, lat, lon, city_name) if nowcast_feed else []
    alerts = sorted(county_alerts + nowcast_alerts,
                    key=lambda w: (meteoalarm.LEVEL_ORDER.get(w["level"], 9), w["onset"] or ""))
    if rain_members:
        current["sources"].insert(2, "rain-ensemble")
    current["source_status"] = _source_status(
        current=current,
        keys={
            "openweathermap": bool(owm_api_key),
            "pirate-weather": bool(pirate_weather_key),
            "weatherxm": bool(weatherxm_api_key),
            "netatmo": bool(netatmo_client_id and netatmo_client_secret),
            "sensor-community": stations,
        },
        used={
            "openweathermap": owm_current is not None,
            "met-norway": met_norm is not None,
            "pirate-weather": pw_norm is not None,
            "weatherxm": wxm_norm is not None,
            "netatmo": netatmo_norm is not None,
        },
        stations=(stations_raw, official_norm),
        airports=(metar_raw, metar_obs),
        weatherxm=(wxm_raw, wxm_norm, _wxm_note.get(cell)),
        netatmo=(netatmo_raw, netatmo_norm, _netatmo_note.get(cell)),
        community=(community_raw, community_norm),
        radar=radar_rain,
        lightning=(mtg_lightning.enabled(), lightning),
        warnings={
            "anm-nowcast": (nowcast_feed, len(nowcast_alerts)),
            "meteoalarm": (meteoalarm_feed, len(county_alerts)),
        },
        rain_ensemble_members=rain_members,
    )

    return {
        "city": city_name,
        "latitude": lat,
        "longitude": lon,
        "timezone": om_data.get("timezone") or "UTC",
        "utc_offset_seconds": utc_offset,
        "current": current,
        "daily": daily,
        "hourly": hourly,
        "alerts": alerts,
        # Measured, not a warning: flashes seen by the satellite around here lately.
        "lightning": lightning,
    }


def _corroborated_lightning(lightning: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any] | None:
    """The satellite's flashes, without a lone one the weather here cannot back.

    The arbiter weighs the flashes against the air (arbiter.judge_storm): one
    flash counts only when something else says a storm is possible, convective
    air, a storm code, or a real chance of rain. Otherwise the summary is
    returned empty, with what was set aside under "unconfirmed". The storm
    verdict joins the current block's.
    """
    count = int((lightning or {}).get("count") or 0)
    probability = current.get("precipitation_probability")
    storm = arbiter.judge_storm(
        flashes=count,
        convective=current.get("rain_character") == "convective",
        storm_code=current.get("weather_code") in STORM_CODES,
        probability=probability,
        nearest_km=_to_float((lightning or {}).get("nearest_km")),
    )
    verdict = current.get("verdict")
    if isinstance(verdict, dict):
        verdict["storm"] = storm
    if not lightning or count == 0 or storm is None or storm["state"] == "storm":
        return lightning
    return {
        **lightning,
        "count": 0, "near_count": 0, "nearest_km": None, "bearing_deg": None,
        "last_minutes_ago": None, "unconfirmed": count,
    }


async def severe_inputs(lat: float, lon: float, city_name: str, met_user_agent: str | None = None) -> dict[str, Any]:
    """Only what severe-weather alerts read between two full forecasts: the
    official warnings over the point and the satellite's lightning around it.

    The feeds are country-wide and cached like the full answer's, so checking
    every rider costs two downloads, not one per rider. No forecast provider
    is asked, so this can run every few minutes.
    """
    user_agent = _resolve_met_user_agent(met_user_agent)
    async with http_client_scope() as client:
        meteoalarm_feed, nowcast_feed, lightning = await asyncio.gather(
            _cached_optional("Meteoalarm", ("meteoalarm", meteoalarm.feed_url()), _with_ttl(
                lambda: meteoalarm.fetch_feed(client, user_agent), TTL_METEOALARM_S)),
            _cached_optional("ANM nowcasting", ("anm-nowcast",), _with_ttl(
                lambda: anm_nowcast.fetch_feed(client, user_agent), TTL_ANM_NOWCAST_S)),
            _await_optional("MTG lightning", mtg_lightning.near(lat, lon, client)),
        )
    alerts = (meteoalarm.warnings_for(meteoalarm_feed, lat, lon, city_name) if meteoalarm_feed else []) + \
        (anm_nowcast.warnings_for(nowcast_feed, lat, lon, city_name) if nowcast_feed else [])
    return {"alerts": alerts, "lightning": lightning}

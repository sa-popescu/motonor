"""Tests for scoring model v2, source merging, caching and the time budget.

Run from backend/:  python -m unittest test_scoring -v   (or: python test_scoring.py)
No network: every HTTP call goes through httpx.MockTransport.
"""

import asyncio
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

import weather_service as ws  # noqa: E402
from weather_service import (  # noqa: E402
    _MET_SYMBOL_TO_WMO,
    _WMO_MAP,
    _aggregate_met_daily,
    _altitude_corrected,
    _blend_with_model_mean,
    _build_hourly,
    _carry_measured_bias,
    _consensus_code,
    _ensemble_by_time,
    _frost_risk,
    _merge_current,
    _merge_daily,
    _measured_fields,
    _met_symbol_to_wmo,
    _moto_label,
    _moto_score,
    _normalize_met_current,
    _normalize_wxm_current,
    _owm_items_by_local_date,
    _pw_icon_to_wmo,
    _rain_impact,
    _rain_intensity,
    _road_surface_temp,
    _score_with_breakdown,
    _spread_confidence,
    _sync_current_hour,
    _wmo_desc,
)

OFFSET_S = 3 * 3600  # Europe/Bucharest in summer
FIXED_NOW = datetime(2024, 6, 1, 10, 15)  # local wall clock used by the merge tests
CURRENT_HOUR_INDEX = 10  # 10:15 is lived inside the 10:00 slot



def is_ensemble_request(request: httpx.Request) -> bool:
    """The ensemble call is the Open-Meteo forecast asked for several models."""
    return b"models=" in request.url.query


def is_area_request(request: httpx.Request) -> bool:
    """The rain-area call carries a whole ring of coordinates in one request."""
    return "," in request.url.params.get("latitude", "")


def is_past_rain_request(request: httpx.Request) -> bool:
    """The past rain call (the state of the road) is the only one asking for past days."""
    return "past_days" in request.url.params

def make_om_payload(now_local: datetime = FIXED_NOW, hours: int = 48, **hourly_overrides: Any) -> dict:
    """Open-Meteo-shaped payload: dry, mild, breezy; hourly from 00:00 of now_local's day."""
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    times = [(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(hours)]
    n = len(times)
    hourly: dict[str, list] = {
        "time": times,
        "temperature_2m": [18.0] * n,
        "apparent_temperature": [18.0] * n,
        "precipitation_probability": [0] * n,
        "precipitation": [0.0] * n,
        "weather_code": [1] * n,
        "wind_speed_10m": [10.0] * n,
        "wind_gusts_10m": [20.0] * n,
        "wind_direction_10m": [90.0] * n,
        "uv_index": [3.0] * n,
        "relative_humidity_2m": [60] * n,
        "surface_pressure": [1000.0] * n,
        "pressure_msl": [1013.0] * n,
        "dew_point_2m": [10.0] * n,
        "cloud_cover": [20] * n,
        "visibility": [20000.0] * n,
        "is_day": [1 if 7 <= int(t[11:13]) < 20 else 0 for t in times],
    }
    for key, value in hourly_overrides.items():
        hourly[key] = value
    dates = sorted({t[:10] for t in times})
    d = len(dates)
    daily = {
        "time": dates,
        "weather_code": [1] * d,
        "temperature_2m_max": [22.0] * d,
        "temperature_2m_min": [14.0] * d,
        "apparent_temperature_max": [21.0] * d,
        "apparent_temperature_min": [13.0] * d,
        "precipitation_sum": [0.0] * d,
        "wind_speed_10m_max": [20.0] * d,
        "wind_gusts_10m_max": [30.0] * d,
        "precipitation_probability_max": [5] * d,
        "sunrise": [f"{x}T06:30" for x in dates],
        "sunset": [f"{x}T20:00" for x in dates],
    }
    current = {
        "time": now_local.strftime("%Y-%m-%dT%H:%M"),
        "temperature_2m": 18.0,
        "apparent_temperature": 18.0,
        "relative_humidity_2m": 60,
        "wind_speed_10m": 10.0,
        "wind_gusts_10m": 20.0,
        "wind_direction_10m": 90.0,
        "precipitation": 0.0,
        "weather_code": 1,
        "surface_pressure": 1000.0,
        "pressure_msl": 1013.0,
        "visibility": 20000.0,
        "is_day": 1,
    }
    return {
        "latitude": 44.43,
        "longitude": 26.10,
        "timezone": "Europe/Bucharest",
        "utc_offset_seconds": OFFSET_S,
        "current": current,
        "hourly": hourly,
        "daily": daily,
    }


def with_value_at(values: list, index: int, value: Any) -> list:
    """Copy of a list with one element replaced."""
    copy = list(values)
    copy[index] = value
    return copy


def utc_ts(year: int, month: int, day: int, hour: int) -> int:
    return int(datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp())


# ---------------------------------------------------------------------------
# Rain = probability x intensity
# ---------------------------------------------------------------------------

class RainMatrixTests(unittest.TestCase):
    def test_70_percent_with_traces_is_not_real_rain(self) -> None:
        self.assertGreaterEqual(_moto_score(20, 10, 0.1, 61, 70), 80)
        self.assertGreaterEqual(_moto_score(20, 10, 0.1, 0, 70), 80)

    def test_80_percent_moderate_rain_is_at_most_59(self) -> None:
        self.assertLessEqual(_moto_score(20, 10, 3.2, 63, 80), 59)

    def test_90_percent_heavy_rain_is_at_most_39(self) -> None:
        self.assertLessEqual(_moto_score(20, 10, 12.0, 65, 90), 39)

    def test_high_probability_without_amount_counts_as_traces(self) -> None:
        score = _moto_score(20, 10, 0.0, 0, 70)
        self.assertLessEqual(score, 84)
        self.assertGreaterEqual(score, 80)

    def test_intensity_band_boundaries(self) -> None:
        cases = [(None, "none"), (0.0, "none"), (0.04, "none"), (0.05, "urme"), (0.49, "urme"),
                 (0.5, "slaba"), (2.49, "slaba"), (2.5, "moderata"), (7.49, "moderata"),
                 (7.5, "puternica"), (30.0, "puternica")]
        for amount, expected in cases:
            with self.subTest(amount=amount):
                self.assertEqual(_rain_intensity(amount), expected)

    def test_impact_matrix_cells(self) -> None:
        cases = [
            (20, 0.3, "none"), (20, 1.0, "none"), (20, 3.0, "low"), (20, 8.0, "medium"),
            (30, 1.0, "low"), (45, 0.3, "none"), (45, 3.0, "medium"), (60, 8.0, "high"),
            (61, 0.3, "low"), (70, 1.0, "medium"), (70, 3.0, "high"), (95, 8.0, "high"),
        ]
        for probability, amount, expected in cases:
            with self.subTest(probability=probability, amount=amount):
                self.assertEqual(_rain_impact(probability, _rain_intensity(amount)), expected)

    def test_score_is_explained_by_breakdown(self) -> None:
        score, breakdown = _score_with_breakdown(2, 55, 3.2, 63, 80, visibility_m=400)
        self.assertTrue(breakdown)
        for item in breakdown:
            self.assertEqual(set(item), {"factor", "penalty", "cap", "detail"})
            self.assertIsInstance(item["penalty"], int)
            self.assertTrue(item["cap"] is None or isinstance(item["cap"], int))
            self.assertIsInstance(item["detail"], str)
        expected = 100 - sum(item["penalty"] for item in breakdown)
        caps = [item["cap"] for item in breakdown if item["cap"] is not None]
        self.assertEqual(score, max(0, min([expected] + caps)))

    def test_no_input_is_not_scored(self) -> None:
        self.assertIsNone(_moto_score(None, None, None, None, None))
        self.assertEqual(_score_with_breakdown(None, None, None, None, None), (None, []))
        self.assertIsNone(_moto_label(None))


class LabelTests(unittest.TestCase):
    def test_label_boundaries(self) -> None:
        cases = {39: "EVITĂ", 40: "ATENȚIE", 59: "ATENȚIE", 60: "OK", 84: "OK", 85: "IDEAL"}
        for score, label in cases.items():
            with self.subTest(score=score):
                self.assertEqual(_moto_label(score), label)


# ---------------------------------------------------------------------------
# Cold, snow / ice, fog
# ---------------------------------------------------------------------------

class HazardTests(unittest.TestCase):
    def test_sub_zero_dry_day_is_never_ideal_or_ok(self) -> None:
        for feels in (-10, -6, -3, -0.5):
            with self.subTest(feels=feels):
                self.assertLessEqual(_moto_score(feels, 10, 0, 0, 0), 59)
        self.assertEqual(_moto_label(_moto_score(-10, 10, 0, 0, 0)), "EVITĂ")

    def test_cold_tiers_are_graded(self) -> None:
        scores = [_moto_score(feels, 10, 0, 0, 0) for feels in (-6, -1, 3, 8, 12, 18)]
        self.assertEqual(scores, sorted(scores))
        self.assertEqual(scores[-1], 100)

    def test_snow_and_ice_caps(self) -> None:
        self.assertLessEqual(_moto_score(1, 10, 1.0, 73, 80), 30)
        self.assertLessEqual(_moto_score(20, 10, None, 71, None), 30)
        self.assertLessEqual(_moto_score(1, 10, 0.5, 66, 80), 25)
        self.assertLessEqual(_moto_score(1, 10, 0.2, 56, 50), 25)

    def test_new_wmo_descriptions(self) -> None:
        for code in (56, 57, 66, 67, 77, 85, 86):
            with self.subTest(code=code):
                self.assertNotEqual(_wmo_desc(code), "—")

    def test_provider_codes_are_valid(self) -> None:
        for symbol, code in _MET_SYMBOL_TO_WMO.items():
            with self.subTest(symbol=symbol):
                self.assertIn(code, _WMO_MAP)
        self.assertIn(_met_symbol_to_wmo("sleet"), ws.SNOW_CODES)
        self.assertEqual(_met_symbol_to_wmo("lightrainshowersandthunder_day"), 95)
        self.assertIsNone(_met_symbol_to_wmo("not-a-symbol"))
        self.assertIsNone(_met_symbol_to_wmo(None))
        self.assertIn(_pw_icon_to_wmo("sleet"), ws.ICE_CODES)
        self.assertIsNone(_pw_icon_to_wmo("unknown-icon"))

    def test_fog_is_never_ignored_when_dry(self) -> None:
        self.assertLessEqual(_moto_score(15, 10, 0, 45, 0), 84)
        self.assertLessEqual(_moto_score(15, 10, 0, 45, 0, visibility_m=20000), 84)
        self.assertLessEqual(_moto_score(15, 10, 0, 45, 0, visibility_m=800), 74)
        self.assertLessEqual(_moto_score(15, 10, 0, 45, 0, visibility_m=400), 59)
        self.assertLessEqual(_moto_score(15, 10, 0, 45, 0, visibility_m=150), 39)

    def test_stale_storm_code_is_deweighted_only_when_probability_is_known_low(self) -> None:
        self.assertGreaterEqual(_moto_score(20, 10, 0, 95, 10), 85)
        self.assertLessEqual(_moto_score(20, 10, 0, 95, 40), 39)
        self.assertLessEqual(_moto_score(20, 10, 0, 95, None), 39)


class FrostAndRoadTests(unittest.TestCase):
    def test_clear_night_road_is_colder_than_air(self) -> None:
        self.assertLess(_road_surface_temp(2, 60, 0, 0, is_day=False), 2)
        self.assertGreater(_road_surface_temp(2, 60, 0, 0, is_day=True), 2)

    def test_frost_risk_without_precipitation(self) -> None:
        road = _road_surface_temp(2, 90, 0, 0, is_day=False)
        self.assertTrue(_frost_risk(2, road, 0.5, 0.0, 0))
        # Sunny afternoon at 2 °C: the asphalt is warmed well above freezing.
        road_day = _road_surface_temp(2, 60, 0, 0, is_day=True)
        self.assertFalse(_frost_risk(2, road_day, -5.0, 0.0, 0))
        # Dry air far below the surface temperature: no deposition.
        self.assertFalse(_frost_risk(0.5, 0.5, -12.0, 0.0, 0))

    def test_hourly_frost_caps_the_score(self) -> None:
        n = 48
        night_idx = 3  # 03:00, is_day = 0
        om = make_om_payload(
            temperature_2m=with_value_at([18.0] * n, night_idx, 2.0),
            apparent_temperature=with_value_at([18.0] * n, night_idx, 1.0),
            relative_humidity_2m=with_value_at([60] * n, night_idx, 92),
            dew_point_2m=with_value_at([10.0] * n, night_idx, 0.8),
            weather_code=with_value_at([1] * n, night_idx, 0),
        )
        hour = _build_hourly(om)[night_idx]
        self.assertFalse(hour["is_day"])
        self.assertTrue(hour["frost_risk"])
        self.assertLessEqual(hour["moto_score"], 59)


# ---------------------------------------------------------------------------
# Current block
# ---------------------------------------------------------------------------

class CurrentBlockTests(unittest.TestCase):
    def test_storm_code_uses_current_hour_probability(self) -> None:
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 40))
        om["current"]["weather_code"] = 95
        current = _merge_current(om, None, None)
        self.assertEqual(current["precipitation_probability"], 40)
        self.assertLessEqual(current["moto_score"], 39)
        self.assertEqual(current["weather_code"], 95)

    def test_stale_storm_code_is_downgraded(self) -> None:
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 10))
        om["current"]["weather_code"] = 95
        current = _merge_current(om, None, None)
        self.assertEqual(current["weather_code"], 3)
        self.assertGreaterEqual(current["moto_score"], 85)

    @staticmethod
    def _owm_raining(mm: float) -> dict:
        return {
            "main": {"temp": 18.0, "feels_like": 18.0, "humidity": 60, "pressure": 1013},
            "wind": {"speed": 3.0},
            "weather": [{"id": 501, "description": "ploaie moderată"}],
            "rain": {"1h": mm},
            "visibility": 10000,
        }

    def test_a_lone_trace_at_zero_percent_is_not_rain(self) -> None:
        # Bucharest, 25 Nov 2026, 17:00: OWM alone said "moderate rain" with
        # ~0.2 mm in the blend, every other source and the airport said dry, the hour 0%.
        om = make_om_payload()
        om["current"].update({"weather_code": 3, "precipitation": 0.0})
        current = _merge_current(om, self._owm_raining(0.5), None)
        self.assertEqual(current["precipitation_mm"], 0.0)
        self.assertEqual(current["rain_intensity"], "none")
        self.assertEqual(current["weather_code"], 3)
        self.assertEqual(current["description"], "Înnorat")

    def test_a_real_amount_stands_even_against_a_low_chance(self) -> None:
        om = make_om_payload()
        om["current"].update({"weather_code": 61, "precipitation": 2.0})
        current = _merge_current(om, self._owm_raining(2.0), None)
        self.assertGreaterEqual(current["precipitation_mm"], ws.UNBACKED_TRACE_MAX_MM_H)
        self.assertNotEqual(current["weather_code"], 3)

    def test_a_trace_the_sources_back_is_kept(self) -> None:
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 50))
        om["current"].update({"weather_code": 61, "precipitation": 0.0})
        current = _merge_current(om, self._owm_raining(0.5), None)
        self.assertGreater(current["precipitation_mm"], 0)
        self.assertEqual(current["rain_intensity"], "urme")

    def test_a_stale_rain_code_is_described_as_grey_sky_not_as_a_chance(self) -> None:
        self.assertEqual(ws._display_description(63, 0.0, 0), "Înnorat")
        self.assertEqual(ws._effective_display_code(63, 0.0, 0), 3)

    def test_a_chance_with_no_amount_is_not_called_rain(self) -> None:
        # 20% and nothing to measure: possible showers, not "Ploaie usoara".
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 20))
        om["current"].update({"weather_code": 61, "precipitation": 0.0})
        current = _merge_current(om, None, None)
        self.assertEqual(current["weather_code"], ws.RAIN_CHANCE_CODE)
        self.assertEqual(current["description"], ws.RAIN_CHANCE_DESC)

    def test_the_air_decides_what_kind_of_rain_it_would_be(self) -> None:
        # Buoyant air makes showers on part of the area; a flat, frontal sky
        # rains on all of it. The middle band is left unnamed.
        self.assertEqual(ws._rain_character(900.0, -10.0), "convective")
        self.assertEqual(ws._rain_character(40.0, None), "frontal")
        self.assertIsNone(ws._rain_character(220.0, None))
        self.assertIsNone(ws._rain_character(None, None))
        # Energy with a lid on it stays energy: no showers.
        self.assertIsNone(ws._rain_character(900.0, -200.0))

    def test_measured_coverage_says_it_better_than_the_air_does(self) -> None:
        # Half the ring wet: showers "pe alocuri", whatever CAPE thinks.
        om = make_om_payload(
            precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 30),
            weather_code=with_value_at([1] * 48, CURRENT_HOUR_INDEX, 61),
            cape=[40.0] * 48,  # frontal air, which alone would say "ploaie slabă"
        )
        om["current"].update({"weather_code": 61, "precipitation": 0.0})
        hourly = _build_hourly(om)
        hour_time = hourly[CURRENT_HOUR_INDEX]["time"]
        area = [
            {"hourly": {"time": [hour_time], "precipitation": [amount]}}
            for amount in (1.0, 1.0, 0.0, 0.0)
        ]
        ws._apply_rain_coverage(hourly, area)
        self.assertEqual(hourly[CURRENT_HOUR_INDEX]["rain_coverage"], 0.5)
        self.assertEqual(hourly[CURRENT_HOUR_INDEX]["rain_extent"], "scattered")
        self.assertEqual(hourly[CURRENT_HOUR_INDEX]["description"], "Posibile averse pe alocuri")

        current = _merge_current(om, None, None, hourly=hourly)
        self.assertEqual(current["description"], "Posibile averse pe alocuri")
        self.assertEqual(current["rain_extent"], "scattered")

    def test_no_area_answer_leaves_the_hours_as_they_were(self) -> None:
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 30))
        hourly = _build_hourly(om)
        before = [dict(h) for h in hourly]
        ws._apply_rain_coverage(hourly, None)
        ws._apply_rain_coverage(hourly, [])
        self.assertEqual(hourly, before)

    def test_the_chance_is_worded_by_character(self) -> None:
        for cape, expected in ((900.0, "Posibile averse izolate"), (40.0, "Posibilă ploaie slabă")):
            with self.subTest(cape=cape):
                om = make_om_payload(
                    precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 30),
                    cape=[cape] * 48,
                )
                om["current"].update({"weather_code": 61, "precipitation": 0.0})
                self.assertEqual(_merge_current(om, None, None)["description"], expected)

    def test_rain_out_of_convective_air_is_shown_as_showers(self) -> None:
        om = make_om_payload(
            precipitation=with_value_at([0.0] * 48, CURRENT_HOUR_INDEX, 1.5),
            precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 70),
            cape=[900.0] * 48,
        )
        om["current"].update({"weather_code": 61, "precipitation": 1.5})
        current = _merge_current(om, None, None)
        self.assertEqual(current["weather_code"], 80)  # rain showers, not steady rain
        self.assertEqual(current["rain_character"], "convective")

    def test_a_real_amount_is_still_called_rain(self) -> None:
        om = make_om_payload(
            precipitation=with_value_at([0.0] * 48, CURRENT_HOUR_INDEX, 0.8),
            precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 20),
        )
        om["current"].update({"weather_code": 61, "precipitation": 0.8})
        current = _merge_current(om, None, None)
        self.assertEqual(current["weather_code"], 61)
        self.assertEqual(current["description"], _wmo_desc(61))

    def test_a_high_chance_without_amount_still_reads_as_rain(self) -> None:
        # Above the ceiling the models agree enough that the code stands.
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 80))
        om["current"].update({"weather_code": 61, "precipitation": 0.0})
        current = _merge_current(om, None, None)
        self.assertEqual(current["weather_code"], 61)

    def test_snow_and_storm_chances_keep_their_names(self) -> None:
        # Only rain is softened: a chance of snow or of a storm is worth naming.
        # (Snow in air cold enough for it: at 18 °C the arbiter calls it rain.)
        for code in (71, 95):
            with self.subTest(code=code):
                om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 40))
                om["current"].update({"weather_code": code, "precipitation": 0.0,
                                      "temperature_2m": -2.0, "relative_humidity_2m": 85})
                self.assertEqual(_merge_current(om, None, None)["weather_code"], code)

    def test_now_is_the_hour_you_are_in_not_the_next_one(self) -> None:
        # At 10:15 and at 10:45 the hour being lived is 10:00. Reading 11:00
        # instead used to put a different hour behind the gauge than the one the
        # timeline highlights.
        for minute in (15, 45):
            with self.subTest(minute=minute):
                now = FIXED_NOW.replace(minute=minute)
                om = make_om_payload(
                    now, precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 70)
                )
                current = _merge_current(om, None, None)
                self.assertEqual(current["precipitation_probability"], 70)

    def test_gauge_cannot_beat_the_wet_hour_it_is_in(self) -> None:
        # Models often report 0 mm in their "current" block while the hour is
        # forecast with real rain; the gauge must not come out "ideal" then.
        om = make_om_payload(
            precipitation=with_value_at([0.0] * 48, CURRENT_HOUR_INDEX, 1.0),
            precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 65),
            weather_code=with_value_at([1] * 48, CURRENT_HOUR_INDEX, 61),
        )
        om["current"]["precipitation"] = 0.0
        hour = _build_hourly(om)[CURRENT_HOUR_INDEX]
        current = _merge_current(om, None, None)
        self.assertEqual(current["precipitation_mm"], 1.0)
        self.assertEqual(current["rain_intensity"], "slaba")
        self.assertLessEqual(current["moto_score"], hour["moto_score"])

    def test_station_reading_stays_ground_truth_over_the_hour(self) -> None:
        # A physical station measuring a dry minute is not overruled by the model.
        om = make_om_payload(
            precipitation=with_value_at([0.0] * 48, CURRENT_HOUR_INDEX, 1.0),
            precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 65),
        )
        wxm = {"temp": 18.0, "feels_like": 18.0, "humidity": 60, "wind_speed_kmh": 10.0,
               "wind_gusts_kmh": 20.0, "precipitation": 0.0, "pressure": 1013.0,
               "wmo_code": None}
        current = _merge_current(om, None, None, wxm_norm=wxm)
        self.assertEqual(current["precipitation_mm"], 0.0)

    def test_the_hour_you_are_in_says_what_the_gauge_says(self) -> None:
        # The models put light rain in the current hour; the sources measure more
        # than that right now. The bar must not read better than the gauge.
        om = make_om_payload(
            precipitation=with_value_at([0.0] * 48, CURRENT_HOUR_INDEX, 0.4),
            precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 48),
        )
        om["current"]["precipitation"] = 1.2
        hourly = _build_hourly(om)
        forecast_score = hourly[CURRENT_HOUR_INDEX]["moto_score"]
        next_score = hourly[CURRENT_HOUR_INDEX + 1]["moto_score"]
        current = _merge_current(om, None, None, hourly=hourly)
        self.assertLess(current["moto_score"], forecast_score)

        _sync_current_hour(om, hourly, current)
        hour = hourly[CURRENT_HOUR_INDEX]
        self.assertEqual(hour["moto_score"], current["moto_score"])
        self.assertEqual(hour["moto_label"], current["moto_label"])
        self.assertEqual(hour["precipitation_mm"], current["precipitation_mm"])
        self.assertEqual(hour["rain_intensity"], current["rain_intensity"])
        # Only that hour: the next one stays the model's own forecast.
        self.assertEqual(hourly[CURRENT_HOUR_INDEX + 1]["precipitation_mm"], 0.0)
        self.assertEqual(hourly[CURRENT_HOUR_INDEX + 1]["moto_score"], next_score)

    def test_current_contract_fields(self) -> None:
        current = _merge_current(make_om_payload(), None, None)
        for key in ("moto_score", "moto_label", "precipitation_probability", "rain_intensity",
                    "frost_risk", "score_breakdown", "is_day", "road_surface_temp"):
            self.assertIn(key, current)
        self.assertIsInstance(current["score_breakdown"], list)
        self.assertEqual(current["pressure_hpa"], 1013.0)  # pressure_msl, not surface

    def test_owm_clear_sky_code_zero_is_not_missing(self) -> None:
        om = make_om_payload()
        om["current"]["weather_code"] = 3
        owm_current = {
            "main": {"temp": 18.0, "feels_like": 18.0, "humidity": 60, "pressure": 1013},
            "wind": {"speed": 3.0},
            "weather": [{"id": 800, "description": "cer senin"}],
            "visibility": 10000,
        }
        current = _merge_current(om, owm_current, None)
        # OWM's clear sky (code 0) is a vote, not a missing value: the sky is
        # weighed (_judge_sky), so it pulls Open-Meteo's overcast down to partly cloudy.
        self.assertEqual(current["weather_code"], 2)
        self.assertEqual(_merge_current(om, None, None)["weather_code"], 3)
        # OWM without a gust value must not turn sustained wind into a gust.
        self.assertEqual(current["wind_gusts_kmh"], 20.0)


class WeatherXMTests(unittest.TestCase):
    @staticmethod
    def _stormy_om() -> dict:
        om = make_om_payload(precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, 80))
        om["current"].update({"wind_gusts_10m": 70.0, "precipitation": 2.0, "weather_code": 63})
        return om

    def test_missing_sensors_fall_back_to_models(self) -> None:
        now = datetime.now(timezone.utc)
        wxm = _normalize_wxm_current({"observation": {
            "timestamp": (now - timedelta(minutes=5)).isoformat(),
            "temperature": 18.0, "feels_like": 18.0, "humidity": 60,
        }})
        self.assertIsNotNone(wxm)
        self.assertIsNone(wxm["wind_gusts_kmh"])
        self.assertIsNone(wxm["precipitation"])
        self.assertIsNone(wxm["wmo_code"])  # no icon → no code, not "clear sky"

        om = self._stormy_om()
        with_station = _merge_current(om, None, None, wxm_norm=wxm)
        without_station = _merge_current(om, None, None)
        self.assertEqual(with_station["wind_gusts_kmh"], 70.0)
        self.assertEqual(with_station["precipitation_mm"], 2.0)
        self.assertEqual(with_station["moto_score"], without_station["moto_score"])
        self.assertLessEqual(with_station["moto_score"], 59)

    def test_stale_observation_is_rejected(self) -> None:
        now = datetime.now(timezone.utc)
        stale = {"observation": {"timestamp": (now - timedelta(minutes=90)).isoformat(),
                                 "temperature": 30.0}}
        self.assertIsNone(_normalize_wxm_current(stale))
        self.assertIsNone(_normalize_wxm_current({"observation": {"temperature": 30.0}}))


# ---------------------------------------------------------------------------
# Daily merge: UTC vs local, coverage, severity, daily score
# ---------------------------------------------------------------------------

def owm_item(ts: int, owm_id: int = 800, temp: float = 20.0, gust: float | None = 5.0) -> dict:
    wind: dict[str, float] = {"speed": 3.0}
    if gust is not None:
        wind["gust"] = gust
    return {
        "dt": ts,
        "dt_txt": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "main": {"temp": temp, "feels_like": temp},
        "wind": wind,
        "weather": [{"id": owm_id}],
    }


class DailyMergeTests(unittest.TestCase):
    def test_owm_utc_items_are_grouped_by_local_date(self) -> None:
        # 21:00 UTC on June 1 is 00:00 local (UTC+3) on June 2.
        items = [owm_item(utc_ts(2024, 6, 1, 21) + 3 * 3600 * k) for k in range(8)]
        grouped = _owm_items_by_local_date({"list": items}, OFFSET_S)
        self.assertEqual(list(grouped), ["2024-06-02"])
        self.assertEqual(len(grouped["2024-06-02"]), 8)

    def test_partial_days_are_not_merged(self) -> None:
        items = [owm_item(utc_ts(2024, 6, 1, 21) + 3 * 3600 * k) for k in range(4)]
        self.assertEqual(_owm_items_by_local_date({"list": items}, OFFSET_S), {})

    def test_daily_code_is_the_most_severe_daylight_code(self) -> None:
        n = 48
        codes = [1] * n
        codes[10] = 3        # June 1, 10:00 overcast
        codes[14] = 95       # June 1, 14:00 thunderstorm (daylight)
        codes[24 + 2] = 95   # June 2, 02:00 thunderstorm (night only)
        probability = with_value_at(with_value_at([0] * n, 14, 40), 24 + 2, 60)
        om = make_om_payload(weather_code=codes, precipitation_probability=probability)
        by_date = {d["date"]: d for d in _merge_daily(om, None, None, now_local="2000-01-01T00:00")}
        self.assertEqual(by_date["2024-06-01"]["weather_code"], 95)
        # A night storm does not put a storm icon on a dry riding day.
        self.assertEqual(by_date["2024-06-02"]["weather_code"], 1)

    def test_stale_daylight_code_does_not_drive_the_icon(self) -> None:
        n = 48
        om = make_om_payload(
            weather_code=with_value_at([1] * n, 12, 63),
            precipitation_probability=with_value_at([0] * n, 12, 5),
        )
        day = _merge_daily(om, None, None, now_local="2000-01-01T00:00")[0]
        self.assertEqual(day["weather_code"], 3)

    def test_whole_day_code_is_used_without_daylight_hours(self) -> None:
        om = make_om_payload(hours=24)  # hourly data only for June 1
        for values in om["daily"].values():
            values.append(values[0])
        om["daily"]["time"][1] = "2024-06-02"
        om["daily"]["sunrise"][1] = "2024-06-02T06:30"
        om["daily"]["sunset"][1] = "2024-06-02T20:00"
        items = [owm_item(utc_ts(2024, 6, 1, 21) + 3 * 3600 * k) for k in range(7)]
        items.append(owm_item(utc_ts(2024, 6, 2, 18), owm_id=211))  # one thunderstorm slot
        daily = _merge_daily(om, {"list": items}, None, now_local="2000-01-01T00:00")
        by_date = {d["date"]: d for d in daily}
        self.assertEqual(by_date["2024-06-02"]["weather_code"], 95)
        self.assertEqual(by_date["2024-06-01"]["weather_code"], 1)

    def test_met_daily_uses_local_dates_and_real_gusts(self) -> None:
        start = datetime(2024, 6, 1, 21, tzinfo=timezone.utc)
        timeseries = []
        for k in range(24):
            details: dict[str, float] = {"air_temperature": 15.0 + k % 5, "wind_speed": 5.0}
            if k == 10:
                details["wind_speed_of_gust"] = 12.0
            timeseries.append({
                "time": (start + timedelta(hours=k)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "data": {"instant": {"details": details},
                         "next_1_hours": {"summary": {"symbol_code": "cloudy"},
                                          "details": {"precipitation_amount": 0.0}}},
            })
        met = {"properties": {"timeseries": timeseries}}
        days = _aggregate_met_daily(met, OFFSET_S)
        self.assertEqual(list(days), ["2024-06-02"])
        self.assertAlmostEqual(days["2024-06-02"]["gust_max_kmh"], 43.2)
        self.assertAlmostEqual(days["2024-06-02"]["wind_max_kmh"], 18.0)

    def test_met_current_without_gust_keeps_none(self) -> None:
        met = {"properties": {"timeseries": [{
            "time": "2024-06-01T07:00:00Z",
            "data": {"instant": {"details": {"air_temperature": 15.0, "wind_speed": 8.0}},
                     "next_1_hours": {"summary": {"symbol_code": "rain"},
                                      "details": {"precipitation_amount": 1.2}}},
        }]}}
        norm = _normalize_met_current(met)
        self.assertIsNone(norm["wind_gusts_kmh"])
        self.assertAlmostEqual(norm["wind_speed_kmh"], 28.8)

    def test_evening_rain_leaves_the_day_ok(self) -> None:
        # Rain from 16:00 to 21:00, sunset ~19:40: only 4 of 13 daylight hours wet.
        n = 48
        rain = {16: (55, 0.6, 61), 17: (80, 3.2, 63), 18: (75, 2.4, 61), 19: (60, 1.1, 61),
                20: (60, 1.0, 61), 21: (50, 0.5, 61)}
        precipitation, probability, codes = [0.0] * n, [0] * n, [1] * n
        for hour, (prob, amount, code) in rain.items():
            probability[hour], precipitation[hour], codes[hour] = prob, amount, code
        om = make_om_payload(precipitation=precipitation, precipitation_probability=probability,
                             weather_code=codes)
        om["daily"]["sunset"] = [f"{x}T19:40" for x in om["daily"]["time"]]
        day = _merge_daily(om, None, None, now_local="2000-01-01T00:00")[0]
        self.assertEqual(day["moto_label"], "OK")
        self.assertEqual(day["rain_intensity_max"], "moderata")
        self.assertEqual(day["precipitation_max_mm_h"], 3.2)
        self.assertEqual(day["weather_code"], 63)

    def test_rain_most_of_the_day_is_still_avoid(self) -> None:
        wet = range(8, 19)  # 11 of the 13 daylight hours
        om = make_om_payload(
            precipitation=[3.2 if h in wet else 0.0 for h in range(48)],
            precipitation_probability=[80 if h in wet else 0 for h in range(48)],
            weather_code=[63 if h in wet else 1 for h in range(48)],
        )
        day = _merge_daily(om, None, None, now_local="2000-01-01T00:00")[0]
        self.assertEqual(day["moto_label"], "EVITĂ")

    def test_storm_most_of_the_afternoon_is_at_most_caution(self) -> None:
        stormy = range(11, 20)  # 9 of the 13 daylight hours
        om = make_om_payload(
            precipitation=[1.0 if h in stormy else 0.0 for h in range(48)],
            precipitation_probability=[50 if h in stormy else 0 for h in range(48)],
            weather_code=[95 if h in stormy else 1 for h in range(48)],
        )
        day = _merge_daily(om, None, None, now_local="2000-01-01T00:00")[0]
        self.assertLessEqual(day["moto_score"], 59)
        self.assertEqual(day["weather_code"], 95)

    def test_sustained_cap_uses_a_quarter_of_the_hours(self) -> None:
        def hour(cap_prob: int, amount: float) -> dict:
            return {"moto_score": 50, "is_day": True, "precipitation_mm": amount,
                    "precipitation_probability": cap_prob, "weather_code": 63}
        dry = {"moto_score": 100, "is_day": True, "precipitation_mm": 0.0,
               "precipitation_probability": 0, "weather_code": 1}
        # 1-4 scored hours: the worst hour's cap applies.
        self.assertEqual(ws._sustained_hazard_cap([hour(80, 3.2), dry, dry, dry]), 39)
        # 8 hours: index ceil(2) - 1 = 1, so two hours must share the cap.
        self.assertIsNone(ws._sustained_hazard_cap([hour(80, 3.2)] + [dry] * 7))
        self.assertEqual(ws._sustained_hazard_cap([hour(80, 3.2), hour(80, 3.2)] + [dry] * 6), 39)

    def test_night_rain_does_not_spoil_the_riding_day(self) -> None:
        n = 48
        om = make_om_payload(
            precipitation=with_value_at([0.0] * n, 2, 12.0),
            precipitation_probability=with_value_at([0] * n, 2, 90),
            weather_code=with_value_at([1] * n, 2, 65),
        )
        day = _merge_daily(om, None, None, now_local="2000-01-01T00:00")[0]
        self.assertGreaterEqual(day["moto_score"], 85)
        self.assertEqual(day["rain_intensity_max"], "none")
        self.assertEqual(day["weather_code"], 1)

    def test_today_only_counts_the_hours_ahead(self) -> None:
        wet = range(7, 16)  # heavy rain all morning and early afternoon
        om = make_om_payload(
            precipitation=[12.0 if h in wet else 0.0 for h in range(48)],
            precipitation_probability=[90 if h in wet else 0 for h in range(48)],
        )
        later_today = _merge_daily(om, None, None, now_local="2024-06-01T16:00")[0]
        this_morning = _merge_daily(om, None, None, now_local="2024-06-01T06:00")[0]
        self.assertGreaterEqual(later_today["moto_score"], 85)
        self.assertLessEqual(this_morning["moto_score"], 39)

    def test_daily_contract_fields(self) -> None:
        for day in _merge_daily(make_om_payload(), None, None):
            for key in ("moto_score", "moto_label", "precipitation_max_mm_h", "rain_intensity_max"):
                self.assertIn(key, day)


# ---------------------------------------------------------------------------
# Network behaviour: time budget, retries, cache (httpx.MockTransport)
# ---------------------------------------------------------------------------

def now_local_for_offset() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=OFFSET_S)


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        ws.clear_caches()
        ws._wxm_cache.clear()
        self.calls: dict[str, int] = {}

    def tearDown(self) -> None:
        ws.set_http_client(None)
        ws.clear_caches()
        ws._wxm_cache.clear()

    def _reset_weatherxm(self) -> None:
        ws._wxm_cache.clear()
        ws._wxm_near_cache.clear()
        ws._wxm_note.clear()
        ws._wxm_spent.clear()

    def _wxm_store(self) -> tuple[dict[str, str], Any]:
        """A stand-in for the database's app_state, and the patches that route to it."""
        store: dict[str, str] = {}
        patches = (
            patch.object(ws, "_wxm_backoff_loaded", True), patch.object(ws, "_wxm_backoff_until", 0.0),
            patch.object(ws, "_wxm_spent_loaded", True),
            patch.object(ws, "_backoff_read_str", lambda key: store.get(key)),
            patch.object(ws, "_backoff_write_str", lambda key, value: store.__setitem__(key, value)),
        )
        return store, patches

    async def test_weatherxm_spends_its_requests_sparingly(self) -> None:
        self._reset_weatherxm()
        now = datetime.now(timezone.utc)
        fresh = {"observation": {"timestamp": now.isoformat(), "temperature": 21.0}}
        older = {"observation": {"timestamp": (now - timedelta(minutes=45)).isoformat(), "temperature": 30.0}}
        paths: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            if request.url.path.endswith("/stations/near"):
                return httpx.Response(200, json={"stations": [{"id": "s1", "lastDayQod": 0.9, "extra": "x" * 50}]})
            return httpx.Response(200, json=fresh)

        store, patches = self._wxm_store()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                 patch.object(ws, "_wxm_allowance", lambda now=None: ws.WXM_DAILY_BUDGET):
                first = await ws._fetch_weatherxm(44.43, 26.10, "key", client)
                # The same area again, and a point next to it: from memory, no request.
                self.assertIs(await ws._fetch_weatherxm(44.431, 26.101, "key", client), first)
                self.assertEqual(len(paths), 2)
                # A reading asked for lately is not asked for again, even when it is older.
                ws._wxm_cache["s1"] = (time.time() - 120, older)
                self.assertIs(await ws._fetch_weatherxm(44.43, 26.10, "key", client), older)
                ws._wxm_cache["s1"] = (time.time() - 3600, older)
                again = await ws._fetch_weatherxm(44.43, 26.10, "key", client)
                # A new instance (memory empty) finds both in the database: no request.
                ws._wxm_cache.clear()
                ws._wxm_near_cache.clear()
                self.assertEqual((await ws._fetch_weatherxm(44.43, 26.10, "key", client))["observation"],
                                 fresh["observation"])
        # The station list was asked for once; each reading cost one request.
        self.assertEqual(sum(p.endswith("/stations/near") for p in paths), 1)
        self.assertEqual(len(paths), 3)
        self.assertEqual(again["observation"], fresh["observation"])
        # The station that answered rides along, for the sources screen; only what is needed is kept.
        self.assertEqual(again["station"]["id"], "s1")
        self.assertNotIn("extra", again["station"])
        self.assertIsNotNone(_normalize_wxm_current(again))
        self.assertEqual(sum(ws._wxm_spent.values()), 3)
        self.assertIn("wxm_obs:s1", store)

    async def test_weatherxm_shares_one_request_between_screens_opened_together(self) -> None:
        self._reset_weatherxm()
        now = datetime.now(timezone.utc)
        paths: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            await asyncio.sleep(0.01)
            if request.url.path.endswith("/stations/near"):
                return httpx.Response(200, json={"stations": [{"id": "s1", "lastDayQod": 0.9}]})
            return httpx.Response(200, json={"observation": {"timestamp": now.isoformat()}})

        _, patches = self._wxm_store()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                 patch.object(ws, "_wxm_allowance", lambda now=None: ws.WXM_DAILY_BUDGET):
                results = await asyncio.gather(*(ws._fetch_weatherxm(44.43, 26.10, "key", client) for _ in range(3)))
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(r is not None for r in results))

    async def test_weatherxm_spreads_the_day_and_keeps_the_last_reading(self) -> None:
        self._reset_weatherxm()
        now = datetime.now(timezone.utc)
        kept = {"observation": {"timestamp": (now - timedelta(minutes=50)).isoformat(), "temperature": 5.0},
                "station": {"id": "s1"}}
        paths: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            return httpx.Response(200, json={})

        _, patches = self._wxm_store()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                 patch.object(ws, "_wxm_allowance", lambda now=None: 4):
                ws._wxm_spent[ws._wxm_day()] = 4
                ws._wxm_near_cache[ws._coord_key(44.43, 26.10)] = (time.time(), [{"id": "s1", "lastDayQod": 1}])
                ws._wxm_cache["s1"] = (time.time() - 3600, kept)
                # No request left for now: the 50-minute-old reading still counts.
                self.assertIs(await ws._fetch_weatherxm(44.43, 26.10, "key", client), kept)
                self.assertIsNotNone(_normalize_wxm_current(kept))
                # Without a reading to fall back on, it says when the next request comes.
                ws._wxm_cache.clear()
                self.assertIsNone(await ws._fetch_weatherxm(44.43, 26.10, "key", client))
        self.assertEqual(paths, [])
        note = ws._wxm_note[ws._coord_key(44.43, 26.10)]
        self.assertEqual(note["reason"], "paced")
        row = ws._weatherxm_row(configured=True, raw=None, norm=None, note=note)
        self.assertEqual((row["status"], row["reason"]), ("paused", "paced"))

    def test_weatherxm_allowance_over_the_day(self) -> None:
        day = datetime(2026, 12, 1, tzinfo=timezone.utc)
        at = lambda h, m=0: (day + timedelta(hours=h, minutes=m)).timestamp()  # noqa: E731
        # A few at once, even at night; the rest come in through the day.
        self.assertEqual(ws._wxm_allowance(at(1)), ws.WXM_BURST)
        self.assertEqual(ws._wxm_allowance(at(7, 12)), ws.WXM_BURST + 2)
        self.assertEqual(ws._wxm_allowance(at(12)), ws.WXM_BURST + 6)
        self.assertEqual(ws._wxm_allowance(at(20)), ws.WXM_DAILY_BUDGET)
        self.assertEqual(ws._wxm_allowance(at(23, 59)), ws.WXM_DAILY_BUDGET)
        # Never fewer later than earlier, and the next one comes when promised.
        values = [ws._wxm_allowance(at(0, m)) for m in range(0, 24 * 60, 7)]
        self.assertEqual(values, sorted(values))
        for used in range(ws.WXM_BURST, ws.WXM_DAILY_BUDGET):
            when = ws._wxm_next_request_at(used, at(0))
            self.assertGreater(ws._wxm_allowance(when), used)
            self.assertLessEqual(ws._wxm_allowance(when - 60), used)
        self.assertEqual(ws._wxm_next_request_at(ws.WXM_DAILY_BUDGET, at(10)), at(24))

    async def test_weatherxm_stops_at_the_daily_budget(self) -> None:
        self._reset_weatherxm()
        calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, json={"stations": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ws, "_wxm_backoff_loaded", True), patch.object(ws, "_wxm_backoff_until", 0.0), \
                 patch.object(ws, "_wxm_spent_loaded", True), patch.object(ws, "_backoff_write_str", lambda *a: None):
                ws._wxm_spent[ws._wxm_day()] = ws.WXM_DAILY_BUDGET
                self.assertIsNone(await ws._fetch_weatherxm(44.43, 26.10, "key", client))
        self.assertEqual(calls, [])
        note = ws._wxm_note[ws._coord_key(44.43, 26.10)]
        self.assertEqual(note["reason"], "budget")
        self.assertEqual(ws._weatherxm_row(configured=True, raw=None, norm=None, note=note)["status"], "paused")

    async def test_weatherxm_waits_for_the_month_after_a_refusal(self) -> None:
        self._reset_weatherxm()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"message": "Request limit reached"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ws, "_wxm_backoff_loaded", True), patch.object(ws, "_wxm_backoff_until", 0.0), \
                 patch.object(ws, "_wxm_spent_loaded", True), patch.object(ws, "_backoff_write_str", lambda *a: None), \
                 patch.object(ws, "_backoff_write", lambda *a: None):
                self.assertIsNone(await ws._fetch_weatherxm(44.43, 26.10, "key", client))
                # It asks again the next UTC day, not before.
                self.assertGreater(ws._wxm_backoff_until, time.time() + 600)
                self.assertLessEqual(ws._wxm_backoff_until, time.time() + 86400 + 1)
        note = ws._wxm_note[ws._coord_key(44.43, 26.10)]
        self.assertEqual(note["detail"], "Request limit reached")
        # The screen says the first of next month.
        back = datetime.fromtimestamp(note["retry_at"], tz=timezone.utc)
        self.assertEqual((back.day, back.hour), (1, 0))
        self.assertGreater(back, datetime.now(timezone.utc))

    def test_month_reset(self) -> None:
        self.assertEqual(
            datetime.fromtimestamp(ws._wxm_month_reset_at(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()), tz=timezone.utc),
            datetime(2027, 1, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(
            datetime.fromtimestamp(ws._wxm_month_reset_at(datetime(2026, 11, 23, 22, tzinfo=timezone.utc).timestamp()), tz=timezone.utc),
            datetime(2026, 12, 1, tzinfo=timezone.utc),
        )

    def count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    def make_client(self, handler: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ws.set_http_client(client)
        return client

    async def test_old_weather_beats_no_weather(self) -> None:
        # Open-Meteo is the primary source AND the app's own fallback, so when
        # it refuses the rider gets an error card. The last good answer is
        # served instead, saying how old it is and what went wrong.
        payload = make_om_payload(now_local_for_offset())
        failing = {"on": False}

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host != "api.open-meteo.com":
                return httpx.Response(404, json={})
            if failing["on"]:
                return httpx.Response(429, text="Minutely API request limit exceeded")
            return httpx.Response(200, json=payload)

        async with self.make_client(handler):
            with patch.object(ws, "OPENMETEO_RETRY_DELAY_S", 0):
                good = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
                self.assertIsNone(good["stale"])

                failing["on"] = True
                # Only the provider cache: clear_caches() would also drop the
                # last good answer, which is the thing under test.
                ws._forecast_cache.clear()
                stale = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)

        self.assertEqual(stale["current"]["temperature"], good["current"]["temperature"])
        self.assertEqual(stale["stale"]["age_min"], 0)
        self.assertIn("429", stale["stale"]["reason"])

    async def test_an_answer_too_old_to_help_is_still_an_error(self) -> None:
        payload = make_om_payload(now_local_for_offset())
        failing = {"on": False}

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host != "api.open-meteo.com":
                return httpx.Response(404, json={})
            return httpx.Response(503, text="down") if failing["on"] else httpx.Response(200, json=payload)

        async with self.make_client(handler):
            with patch.object(ws, "OPENMETEO_RETRY_DELAY_S", 0):
                await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
                failing["on"] = True
                ws._forecast_cache.clear()
                # Pretend the stored answer is older than the limit allows.
                key = next(iter(ws._last_good))
                stored_at, body = ws._last_good[key]
                ws._last_good[key] = (stored_at - ws.LAST_GOOD_MAX_AGE_S - 60, body)
                with self.assertRaises(Exception):
                    await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)

    async def test_a_cold_instance_finds_the_answer_in_the_store(self) -> None:
        # Cloud Run scales to zero, so the instance that stored the answer in
        # memory is usually gone by the next request. The one that takes over
        # must still find it, or the safety net only ever helps a warm process.
        payload = make_om_payload(now_local_for_offset())
        failing = {"on": False}
        store: dict[tuple[str, int], tuple[float, dict]] = {}

        def remember(cell: str, days: int, stored_at: float, body: dict) -> None:
            store[(cell, days)] = (stored_at, body)

        async def load(cell: str, days: int):
            return store.get((cell, days))

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host != "api.open-meteo.com":
                return httpx.Response(404, json={})
            if failing["on"]:
                return httpx.Response(429, text="Minutely API request limit exceeded")
            return httpx.Response(200, json=payload)

        async with self.make_client(handler):
            with patch.object(ws, "OPENMETEO_RETRY_DELAY_S", 0), \
                 patch.object(ws.last_good, "remember", remember), \
                 patch.object(ws.last_good, "load", load):
                good = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
                failing["on"] = True
                # A fresh process: the provider cache and the in-memory copy of
                # the last good answer are both gone. Only the store is left.
                ws._forecast_cache.clear()
                ws._last_good.clear()
                stale = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)

        self.assertEqual(stale["current"]["temperature"], good["current"]["temperature"])
        self.assertIn("429", stale["stale"]["reason"])

    async def test_the_store_does_not_resurrect_an_expired_answer(self) -> None:
        payload = make_om_payload(now_local_for_offset())
        failing = {"on": False}
        store: dict[tuple[str, int], tuple[float, dict]] = {}

        def remember(cell: str, days: int, stored_at: float, body: dict) -> None:
            # Older than the limit allows, as a row left over from hours ago.
            store[(cell, days)] = (stored_at - ws.LAST_GOOD_MAX_AGE_S - 60, body)

        async def load(cell: str, days: int):
            return store.get((cell, days))

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host != "api.open-meteo.com":
                return httpx.Response(404, json={})
            return httpx.Response(503, text="down") if failing["on"] else httpx.Response(200, json=payload)

        async with self.make_client(handler):
            with patch.object(ws, "OPENMETEO_RETRY_DELAY_S", 0), \
                 patch.object(ws.last_good, "remember", remember), \
                 patch.object(ws.last_good, "load", load):
                await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
                failing["on"] = True
                ws._forecast_cache.clear()
                ws._last_good.clear()
                with self.assertRaises(Exception):
                    await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)

    async def test_the_reason_on_screen_carries_no_url(self) -> None:
        # failure_reason text reaches the rider's screen and the 502 body. httpx
        # writes the request URL into its own messages, and a provider key can
        # live in a URL, so the reason is built rather than copied from str(exc).
        request = httpx.Request("GET", "https://api.openweathermap.org/data?appid=SECRET-KEY")
        response = httpx.Response(401, text="Invalid API key", request=request)
        reason = ws.failure_reason(httpx.HTTPStatusError("boom", request=request, response=response))
        self.assertIn("401", reason)
        self.assertNotIn("SECRET-KEY", reason)
        self.assertNotIn("openweathermap.org", reason)

        # Our own messages are kept, because they say more than a type name —
        # but a URL inside one is still cut out.
        self.assertEqual(
            ws.failure_reason(ValueError("Open-Meteo error 429: Minutely API request limit exceeded")),
            "Open-Meteo error 429: Minutely API request limit exceeded",
        )
        leaky = ws.failure_reason(ValueError("failed https://api.openweathermap.org/x?appid=SECRET-KEY now"))
        self.assertNotIn("SECRET-KEY", leaky)
        self.assertIn("failed", leaky)

    async def test_slow_optional_provider_does_not_block(self) -> None:
        payload = make_om_payload(now_local_for_offset())

        async def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            if host == "api.open-meteo.com":
                return httpx.Response(200, json=payload)
            if host == "api.met.no":
                self.count("met")
                await asyncio.sleep(2.0)
                return httpx.Response(200, json={"properties": {"timeseries": []}})
            return httpx.Response(404, json={})

        async with self.make_client(handler):
            with patch.object(ws, "OPTIONAL_PROVIDER_BUDGET_S", 0.3):
                started = time.perf_counter()
                data = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
                elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 1.5)
        self.assertEqual(self.calls.get("met"), 1)
        self.assertNotIn("met-norway", data["current"]["sources"])
        self.assertEqual(data["timezone"], "Europe/Bucharest")
        self.assertEqual(data["utc_offset_seconds"], OFFSET_S)

    async def test_whole_request_is_bounded(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(3.0)
            return httpx.Response(200, json={})

        async with self.make_client(handler):
            with patch.object(ws, "WEATHER_TOTAL_BUDGET_S", 0.4):
                started = time.perf_counter()
                with self.assertRaises(RuntimeError):
                    await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
                self.assertLess(time.perf_counter() - started, 1.5)

    async def test_open_meteo_is_retried_once(self) -> None:
        payload = make_om_payload(now_local_for_offset())

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.open-meteo.com":
                if is_ensemble_request(request) or is_area_request(request) or is_past_rain_request(request):
                    return httpx.Response(200, json={"hourly": {"time": []}})
                self.count("om")
                if self.calls["om"] == 1:
                    return httpx.Response(503, text="busy")
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={})

        async with self.make_client(handler):
            with patch.object(ws, "OPENMETEO_RETRY_DELAY_S", 0):
                data = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
        self.assertEqual(self.calls["om"], 2)
        self.assertIn("current", data)

    async def test_concurrent_requests_share_one_upstream_call(self) -> None:
        payload = make_om_payload(now_local_for_offset())

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.open-meteo.com":
                if is_area_request(request):
                    self.count("area")
                elif is_past_rain_request(request):
                    self.count("past")
                else:
                    self.count("ensemble" if is_ensemble_request(request) else "om")
                await asyncio.sleep(0.1)
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={})

        async with self.make_client(handler):
            # Both points fall in the same ~5 km cache cell.
            await asyncio.gather(
                ws.get_weather(44.431, 26.101, "A", "", forecast_days=2),
                ws.get_weather(44.439, 26.109, "B", "", forecast_days=2),
            )
            await ws.get_weather(44.43, 26.10, "C", "", forecast_days=2)
        self.assertEqual(self.calls["om"], 1)
        self.assertEqual(self.calls["ensemble"], 1)
        # The ring around the cell is fetched once for the cell as well, and so is the past rain.
        self.assertEqual(self.calls["area"], 1)
        self.assertEqual(self.calls["past"], 1)

    async def test_cache_single_flight_ttl_and_bound(self) -> None:
        cache = ws._TTLCache("test", max_entries=2)

        async def fetch() -> tuple[str, float]:
            self.count("fetch")
            await asyncio.sleep(0.05)
            return "value", 60.0

        results = await asyncio.gather(*[cache.get_or_fetch("k", fetch) for _ in range(5)])
        self.assertEqual(results, ["value"] * 5)
        self.assertEqual(self.calls["fetch"], 1)
        self.assertEqual(await cache.get_or_fetch("k", fetch), "value")
        self.assertEqual(self.calls["fetch"], 1)

        cache.put("short", "x", 0.01)
        await asyncio.sleep(0.03)
        self.assertIsNone(cache.get("short"))

        cache.put("a", 1, 60)
        cache.put("b", 2, 60)
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get("k"))  # least recently used entry evicted

    async def test_hourly_items_carry_contract_fields(self) -> None:
        payload = make_om_payload(now_local_for_offset())

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={})

        async with self.make_client(handler):
            data = await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
        self.assertIsInstance(data["utc_offset_seconds"], int)
        labels = {"IDEAL", "OK", "ATENȚIE", "EVITĂ", None}
        intensities = {"none", "urme", "slaba", "moderata", "puternica"}
        for hour in data["hourly"]:
            self.assertRegex(hour["time"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")
            self.assertTrue(hour["moto_score"] is None or 0 <= hour["moto_score"] <= 100)
            self.assertIn(hour["moto_label"], labels)
            self.assertIn(hour["rain_intensity"], intensities)
            self.assertIsInstance(hour["frost_risk"], bool)
            self.assertIsInstance(hour["is_day"], bool)
            for key in ("precipitation_mm", "precipitation_probability", "temperature",
                        "feels_like", "wind_gusts_kmh", "weather_code"):
                self.assertIn(key, hour)
        for key in ("precipitation_probability", "rain_intensity", "frost_risk", "score_breakdown"):
            self.assertIn(key, data["current"])
        for day in data["daily"]:
            for key in ("moto_score", "moto_label", "precipitation_max_mm_h", "rain_intensity_max"):
                self.assertIn(key, day)

    async def test_met_user_agent_comes_from_env(self) -> None:
        seen: list[str] = []
        payload = make_om_payload(now_local_for_offset())

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.met.no":
                seen.append(request.headers.get("User-Agent", ""))
                return httpx.Response(200, json={"properties": {"timeseries": []}})
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={})

        async with self.make_client(handler):
            with patch.dict("os.environ", {"MET_NORWAY_USER_AGENT": "TestAgent/2.0 (+https://example.test)"}):
                await ws.get_weather(44.43, 26.10, "Test", "", forecast_days=2)
        self.assertEqual(seen, ["TestAgent/2.0 (+https://example.test)"])
        with patch.dict("os.environ", {"MET_NORWAY_USER_AGENT": "X github.com/user/motonor"}):
            self.assertEqual(ws._resolve_met_user_agent(None), ws.DEFAULT_MET_USER_AGENT)


class GeocodingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        ws.clear_caches()

    def tearDown(self) -> None:
        ws.clear_caches()

    async def test_wikidata_outage_is_not_reported_as_not_found(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "nominatim.openstreetmap.org":
                return httpx.Response(200, json=[])
            return httpx.Response(503, text="maintenance")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ws, "NOMINATIM_MIN_INTERVAL_S", 0):
                with self.assertRaises(RuntimeError):
                    await ws.geocode_city("Razmiresti, Teleorman", client)

    async def test_nothing_found_is_value_error_and_hits_are_cached(self) -> None:
        calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.host)
            if request.url.host == "geocoding-api.open-meteo.com":
                if "Sibiu" in str(request.url):
                    return httpx.Response(200, json={"results": [
                        {"latitude": 45.8, "longitude": 24.15, "name": "Sibiu", "country_code": "RO"}]})
                return httpx.Response(200, json={})
            if request.url.host == "nominatim.openstreetmap.org":
                return httpx.Response(200, json=[])
            return httpx.Response(404, json={})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ws, "NOMINATIM_MIN_INTERVAL_S", 0):
                with self.assertRaises(ValueError):
                    await ws.geocode_city("Nowhereville", client)
                first = await ws.geocode_city("Sibiu", client)
                calls_after_first = len(calls)
                second = await ws.geocode_city("  sibiu ", client)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), calls_after_first)

    async def test_nominatim_calls_are_spaced(self) -> None:
        stamps: list[float] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            stamps.append(time.monotonic())
            return httpx.Response(200, json=[])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ws, "NOMINATIM_MIN_INTERVAL_S", 0.2):
                await asyncio.gather(
                    ws._nominatim_search(client, {"q": "a"}),
                    ws._nominatim_search(client, {"q": "b"}),
                    ws._nominatim_search(client, {"q": "c"}),
                )
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertTrue(all(gap >= 0.18 for gap in gaps), gaps)


# ---------------------------------------------------------------------------
# API endpoints (no network needed)
# ---------------------------------------------------------------------------

class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient
        import main
        cls.client = TestClient(main.app)

    def test_meta_scoring_shape(self) -> None:
        resp = self.client.get("/meta/scoring", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("content-encoding"), "gzip")
        body = resp.json()
        self.assertEqual(
            [(x["label"], x["min_score"]) for x in body["labels"]],
            [("IDEAL", 85), ("OK", 60), ("ATENȚIE", 40), ("EVITĂ", 0)],
        )
        matrix = body["rain"]["impact_matrix"]
        self.assertEqual(matrix["columns"], ["urme", "slaba", "moderata", "puternica"])
        self.assertEqual(matrix["rows"], [
            ["none", "none", "low", "medium"],
            ["none", "low", "medium", "high"],
            ["low", "medium", "high", "high"],
        ])
        self.assertEqual(body["rain"]["impact_caps"], {"none": None, "low": 84, "medium": 59, "high": 39})
        bands = {b["name"]: (b["min_mm_h"], b["max_mm_h"]) for b in body["rain"]["intensity_bands"]}
        self.assertEqual(bands["slaba"], (0.5, 2.5))
        self.assertEqual(bands["puternica"], (7.5, None))
        self.assertEqual(body["hazards"]["snow"]["cap"], 30)
        self.assertEqual(body["hazards"]["ice"]["cap"], 25)

    def test_the_old_route_endpoints_are_gone(self) -> None:
        # Open-Meteo alone, unused by the app: route weather now goes through /weather.
        self.assertEqual(self.client.get("/route", params={"origin": "A", "destination": "B"}).status_code, 404)
        self.assertEqual(self.client.get("/route/multi", params={"stops": "A;B"}).status_code, 404)



def make_ensemble_payload(times: list[str], **series: list[list[float]]) -> dict:
    """Open-Meteo multi-model shape: one suffixed key per model and variable."""
    hourly: dict[str, Any] = {"time": times}
    for variable, per_model in series.items():
        for index, values in enumerate(per_model):
            hourly[f"{variable}_model{index}"] = values
    return {"hourly": hourly}


class EnsembleTests(unittest.TestCase):
    def test_models_that_agree_give_high_confidence(self) -> None:
        times = ["2024-06-01T00:00"]
        data = make_ensemble_payload(
            times,
            temperature_2m=[[18.0], [18.5], [19.0]],
            precipitation=[[0.0], [0.1], [0.0]],
            wind_gusts_10m=[[30.0], [33.0], [35.0]],
        )
        hour = _ensemble_by_time(data)["2024-06-01T00:00"]
        self.assertEqual(hour["confidence"], "high")
        self.assertEqual(hour["models"], 3)
        self.assertAlmostEqual(hour["means"]["temperature_2m"], 18.5, places=2)

    def test_models_that_disagree_on_rain_give_low_confidence(self) -> None:
        times = ["2024-06-01T00:00"]
        data = make_ensemble_payload(
            times,
            temperature_2m=[[18.0], [18.5]],
            precipitation=[[0.0], [4.0]],
        )
        self.assertEqual(_ensemble_by_time(data)["2024-06-01T00:00"]["confidence"], "low")

    def test_a_single_model_is_not_an_ensemble(self) -> None:
        data = make_ensemble_payload(["2024-06-01T00:00"], temperature_2m=[[18.0]])
        self.assertEqual(_ensemble_by_time(data), {})

    def test_junk_payloads_are_ignored(self) -> None:
        self.assertEqual(_ensemble_by_time(None), {})
        self.assertEqual(_ensemble_by_time({}), {})
        self.assertEqual(_ensemble_by_time({"hourly": {"time": "not a list"}}), {})

    def test_worst_variable_decides_the_level(self) -> None:
        self.assertEqual(_spread_confidence({"temperature_2m": 1.0, "wind_gusts_10m": 5.0}), "high")
        self.assertEqual(_spread_confidence({"temperature_2m": 1.0, "wind_gusts_10m": 15.0}), "medium")
        self.assertEqual(_spread_confidence({"temperature_2m": 5.0, "wind_gusts_10m": 5.0}), "low")

    def test_blend_keeps_the_seamless_value_dominant(self) -> None:
        # 2 : 1 in favour of Open-Meteo's own blend.
        self.assertAlmostEqual(_blend_with_model_mean(18.0, 21.0), 19.0, places=2)
        self.assertEqual(_blend_with_model_mean(18.0, None), 18.0)
        self.assertEqual(_blend_with_model_mean(None, 21.0), 21.0)
        self.assertIsNone(_blend_with_model_mean(None, None))

    def test_hourly_carries_the_agreement_and_uses_the_blend(self) -> None:
        om = make_om_payload()
        times = om["hourly"]["time"]
        n = len(times)
        ensemble = _ensemble_by_time(make_ensemble_payload(
            times,
            temperature_2m=[[21.0] * n, [21.0] * n],
            apparent_temperature=[[21.0] * n, [21.0] * n],
            precipitation=[[0.0] * n, [0.0] * n],
            wind_gusts_10m=[[35.0] * n, [35.0] * n],
        ))
        hours = _build_hourly(om, ensemble)
        self.assertEqual(hours[0]["forecast_confidence"], "high")
        self.assertEqual(hours[0]["model_count"], 2)
        # Open-Meteo says 18 °C, the models 21 °C, so the hour lands at 19 °C.
        self.assertAlmostEqual(hours[0]["temperature"], 19.0, places=2)

    def test_hourly_without_an_ensemble_is_unchanged(self) -> None:
        om = make_om_payload()
        plain = _build_hourly(om)
        self.assertIsNone(plain[0]["forecast_confidence"])
        self.assertIsNone(plain[0]["model_count"])
        self.assertAlmostEqual(plain[0]["temperature"], 18.0, places=2)


    def test_rain_takes_the_median_and_counts_the_wet_models(self) -> None:
        data = make_ensemble_payload(
            ["2024-06-01T00:00"],
            precipitation=[[0.0], [0.0], [0.0], [0.2], [4.0]],
        )
        hour = _ensemble_by_time(data)["2024-06-01T00:00"]
        # The mean would be 0.84 mm/h, a drizzle no model forecast.
        self.assertEqual(hour["means"]["precipitation"], 0.0)
        self.assertEqual((hour["wet_models"], hour["rain_models"]), (2, 5))

    def test_weather_codes_are_voted_not_averaged(self) -> None:
        data = make_ensemble_payload(["2024-06-01T00:00"], weather_code=[[3], [61], [95]])
        self.assertEqual(_ensemble_by_time(data)["2024-06-01T00:00"]["codes"], [3, 61, 95])
        # One model's storm does not win against a showery majority...
        self.assertEqual(_consensus_code(61, [3, 61, 95, 61, 80]), 61)
        # ...a dry blend is outvoted when most models give rain...
        self.assertEqual(_consensus_code(3, [61, 61, 63, 61, 3]), 61)
        # ...and without enough models the blend stands.
        self.assertEqual(_consensus_code(95, [3]), 95)


class MeasuredBiasTests(unittest.TestCase):
    def test_the_measured_gap_fades_over_the_next_hours(self) -> None:
        om = make_om_payload()
        hourly = _build_hourly(om)
        current = {"temperature": 12.0, "feels_like": 12.0, "humidity": 60, "wind_speed_kmh": 10.0,
                   "wind_gusts_kmh": 20.0}
        _carry_measured_bias(om, hourly, current, {"temperature", "feels_like"})
        temps = [hourly[CURRENT_HOUR_INDEX + k]["temperature"] for k in range(7)]
        # Forecast 18 °C, measured 12 °C: -6 now, then 1/6 less every hour, gone after 6.
        self.assertEqual(temps, [12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0])
        self.assertEqual(hourly[CURRENT_HOUR_INDEX - 1]["temperature"], 18.0)

    def test_only_measured_fields_are_carried_and_gaps_are_limited(self) -> None:
        om = make_om_payload()
        hourly = _build_hourly(om)
        current = {"temperature": 0.0, "wind_gusts_kmh": 90.0}
        _carry_measured_bias(om, hourly, current, {"temperature"})
        self.assertEqual(hourly[CURRENT_HOUR_INDEX]["temperature"], 12.0)
        self.assertEqual(hourly[CURRENT_HOUR_INDEX]["wind_gusts_kmh"], 20.0)

    def test_the_score_follows_the_corrected_hour(self) -> None:
        om = make_om_payload()
        hourly = _build_hourly(om)
        before = hourly[CURRENT_HOUR_INDEX + 1]["moto_score"]
        _carry_measured_bias(om, hourly, {"wind_gusts_kmh": 40.0}, {"wind_gusts_kmh"})
        self.assertLess(hourly[CURRENT_HOUR_INDEX + 1]["moto_score"], before)

    def test_nothing_measured_changes_nothing(self) -> None:
        om = make_om_payload()
        hourly = _build_hourly(om)
        _carry_measured_bias(om, hourly, {"temperature": 5.0}, set())
        self.assertEqual(hourly[CURRENT_HOUR_INDEX]["temperature"], 18.0)

    def test_measured_fields_come_from_stations_only(self) -> None:
        self.assertEqual(_measured_fields(None, {"temp": 10.0, "humidity": None}),
                         {"temperature", "feels_like"})
        self.assertEqual(_measured_fields(None, None), set())


class AltitudeTests(unittest.TestCase):
    def test_a_higher_station_reads_warmer_at_the_rider(self) -> None:
        station = {"temp": 10.0, "distance_km": 25.0}
        corrected = _altitude_corrected(station, 700.0, 100.0)
        self.assertEqual(corrected["temp"], 13.9)
        self.assertEqual(corrected["measured_temp"], 10.0)
        self.assertEqual(corrected["altitude_correction_c"], 3.9)

    def test_the_correction_is_limited_and_needs_both_heights(self) -> None:
        self.assertEqual(_altitude_corrected({"temp": 10.0}, 2000.0, 100.0)["temp"], 14.0)
        self.assertEqual(_altitude_corrected({"temp": 10.0}, None, 100.0), {"temp": 10.0})
        self.assertEqual(_altitude_corrected({"temp": None}, 500.0, 100.0), {"temp": None})


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""ml_models: the features, the walk of the trees, the weights and applying them."""

import math
import unittest

import ml_models
import weather_service as ws


def linear_model(intercept: float) -> dict:
    n = len(ml_models.FEATURES)
    return {"intercept": intercept, "coef": [0.0] * n, "mean": [0.0] * n, "std": [1.0] * n}


# One stump on the 2 m temperature: under -1 °C a high chance, else a low one.
STUMP = {"baseline": 0.0, "threshold": 0.5,
         "trees": [[[0, -1.0, 1, 2, 1, 0.0], [-1, 0.0, 0, 0, 0, 3.0], [-1, 0.0, 0, 0, 0, -3.0]]]}

MODELS = {
    "features": list(ml_models.FEATURES),
    "stations": {"LRTR": {"lat": 45.81, "lon": 21.34, "elevation": 106,
                          "temperature": linear_model(-1.0), "wind": linear_model(4.0)}},
    "temperature": linear_model(0.5),
    "ice": STUMP,
}


def om(t2: float, times=("2026-12-05T13:00",)) -> dict:
    n = len(times)
    hourly = {name: [50.0] * n for name in ml_models.HOURLY_FIELDS}
    hourly["temperature_2m"] = [t2] * n
    hourly["time"] = list(times)
    return {"hourly": hourly, "utc_offset_seconds": 7200, "elevation": 90}


class FeatureTests(unittest.TestCase):
    def test_a_missing_field_gives_no_row(self) -> None:
        data = om(-2.0)["hourly"]
        data["temperature_850hPa"] = [None]
        self.assertIsNone(ml_models.hour_features(data, 0, 11, 90))

    def test_row_order_matches_the_features(self) -> None:
        x = ml_models.hour_features(om(-2.0)["hourly"], 0, 6, 90)
        self.assertEqual(len(x), len(ml_models.FEATURES))
        self.assertAlmostEqual(x[ml_models.FEATURES.index("hour_sin")], 1.0)


class ModelTests(unittest.TestCase):
    def test_trees_walk_left_under_the_threshold(self) -> None:
        x = [0.0] * len(ml_models.FEATURES)
        x[0] = -3.0
        self.assertAlmostEqual(ml_models.trees(STUMP, x), 1 / (1 + math.exp(-3)))
        x[0] = 1.0
        self.assertLess(ml_models.trees(STUMP, x), 0.1)

    def test_the_station_counts_near_and_fades_away(self) -> None:
        station = MODELS["stations"]["LRTR"]
        self.assertEqual(ml_models.station_weight(station, 45.81, 21.34, 106), 1.0)
        self.assertEqual(ml_models.station_weight(station, 44.43, 26.10, 80), 0.0)  # Bucharest
        self.assertEqual(ml_models.station_weight(station, 45.81, 21.34, 700), 0.0)  # far above it

    def test_far_away_only_the_national_temperature_and_no_wind(self) -> None:
        x = ml_models.hour_features(om(-2.0)["hourly"], 0, 11, 80)
        fix = ml_models.corrections(MODELS, x, 44.43, 26.10, 80)
        self.assertEqual(fix["temperature"], 0.5)
        self.assertNotIn("wind", fix)

    def test_corrections_are_clamped(self) -> None:
        models = {**MODELS, "temperature": linear_model(20.0)}
        x = ml_models.hour_features(om(-2.0)["hourly"], 0, 11, 80)
        self.assertEqual(ml_models.corrections(models, x, 44.43, 26.10, 80)["temperature"],
                         ml_models.MAX_TEMP_DELTA_C)

    def test_a_file_for_other_features_is_refused(self) -> None:
        self.assertFalse(ml_models.valid({**MODELS, "features": ["temperature_2m"]}))
        self.assertTrue(ml_models.valid(MODELS))


class ApplyTests(unittest.TestCase):
    def hours(self, t2: float, temperature: bool = True) -> dict:
        hour = {"time": "2026-12-05T13:00", "temperature": -0.6, "feels_like": -4.0,
                "wind_speed_kmh": 6.0, "wind_gusts_kmh": 15.0, "precipitation_mm": 0.0,
                "precipitation_probability": 2, "weather_code": 3, "relative_humidity": 91,
                "is_day": True, "visibility": 2500}
        ml_models.apply(MODELS, om(t2), [hour], 45.81, 21.34, temperature=temperature)
        return hour

    def test_near_the_airport_its_own_correction(self) -> None:
        hour = self.hours(-2.0)
        self.assertEqual(hour["temperature"], -1.6)
        self.assertEqual(hour["feels_like"], -5.0)
        self.assertEqual(hour["wind_speed_kmh"], 10.0)
        self.assertEqual(hour["ml"]["station"], "LRTR")

    def test_freezing_drizzle_risk_makes_a_frost_hour(self) -> None:
        hour = self.hours(-2.0)
        self.assertTrue(hour["freezing_drizzle_risk"])
        ws._rescore_hour(hour)
        self.assertTrue(hour["frost_risk"])
        self.assertLessEqual(hour["moto_score"], ws.FROST_RISK_CAP)

    def test_warm_hours_have_no_ice_chance(self) -> None:
        hour = self.hours(8.0)
        self.assertFalse(hour["freezing_drizzle_risk"])
        self.assertNotIn("ice_probability", hour["ml"])

    def test_a_cell_with_its_own_bias_keeps_its_temperature(self) -> None:
        hour = self.hours(-2.0, temperature=False)
        self.assertEqual(hour["temperature"], -0.6)

    def test_no_models_changes_nothing(self) -> None:
        hour = {"time": "2026-12-05T13:00", "temperature": 1.0}
        self.assertEqual(ml_models.apply(None, om(-2.0), [hour], 45.8, 21.3), 0)
        self.assertNotIn("ml", hour)


if __name__ == "__main__":
    unittest.main()

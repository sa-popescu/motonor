"""The arbiter: one verdict on now, from every witness, with its reasons.

Each case is a moment the app used to get wrong because one source spoke
alone, or a moment it must keep getting right because the witnesses agree.
"""

from __future__ import annotations

import unittest

import arbiter
import weather_service as ws
from test_false_precip import DRY_AIRPORT, owm
from test_scoring import CURRENT_HOUR_INDEX, make_om_payload, with_value_at

BANEASA = {**DRY_AIRPORT, "name": "Bucharest/Băneasa Intl", "visibility_m": 10000.0}
DRY_MET = {"precipitation": 0.0, "wmo_code": 3}
DRY_PW = {"precipitation": 0.0, "wmo_code": 3}


def dry_now(probability: int = 0) -> dict:
    om = make_om_payload(
        precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, probability))
    om["current"].update({"weather_code": 3, "precipitation": 0.0})
    return om


class BucharestTests(unittest.TestCase):
    """25 Nov 17:00: OWM alone said 1 mm of rain under a CAVOK airport."""

    def setUp(self) -> None:
        self.current = ws._merge_current(
            dry_now(), owm(501, "ploaie moderată", 1.0), None,
            met_norm=DRY_MET, pw_norm=DRY_PW, metar_obs=BANEASA)
        self.verdict = self.current["verdict"]["precipitation"]

    def test_it_does_not_rain(self) -> None:
        self.assertEqual(self.verdict["state"], "dry")
        self.assertGreaterEqual(self.verdict["confidence"], 90)
        self.assertEqual(self.current["precipitation_mm"], 0.0)
        self.assertEqual(self.current["weather_code"], 3)

    def test_and_says_why(self) -> None:
        text = self.verdict["explanation"]
        self.assertTrue(text.startswith("Nu plouă: aeroportul Băneasa și 3 din 4 surse spun uscat."), text)
        self.assertIn("OpenWeatherMap dă ploaie, dar e singura sursă", text)
        self.assertEqual(self.current["verdict"]["summary"], text)
        self.assertTrue(self.current["verdict"]["summary_en"].startswith("No rain: Băneasa airport"))

    def test_every_witness_is_listed(self) -> None:
        ids = [w["id"] for w in self.verdict["witnesses"]]
        self.assertEqual(ids, ["airport", "open-meteo", "openweathermap", "met-norway", "pirate-weather"])


class ObservedRainTests(unittest.TestCase):
    def test_an_airport_seeing_rain_is_rain_even_at_a_low_chance(self) -> None:
        # Before: the code was called stale at 10% and shown as a grey sky.
        current = ws._merge_current(dry_now(10), owm(800, "cer senin"), None,
                                    metar_obs={**BANEASA, "wmo_code": 61})
        self.assertEqual(current["verdict"]["precipitation"]["state"], "wet")
        self.assertEqual(current["weather_code"], 61)
        self.assertGreater(current["precipitation_mm"], 0)
        self.assertTrue(current["verdict"]["summary"].startswith("Plouă: aeroportul Băneasa"))

    def test_a_weatherxm_gauge_is_ground_truth(self) -> None:
        current = ws._merge_current(dry_now(), None, None, metar_obs=BANEASA,
                                    wxm_norm={"temp": 8.0, "precipitation": 1.2})
        verdict = current["verdict"]["precipitation"]
        self.assertEqual(verdict["state"], "wet")
        self.assertIn("stația WeatherXM (1,2 mm)", verdict["explanation"])

    def test_snow_is_named(self) -> None:
        om = dry_now(80)
        om["current"].update({"temperature_2m": -1.0, "relative_humidity_2m": 85})
        current = ws._merge_current(om, None, None,
                                    metar_obs={**BANEASA, "wmo_code": 73, "phase": "snow"})
        self.assertEqual(current["verdict"]["precipitation"]["kind"], "snow")
        self.assertTrue(current["verdict"]["summary"].startswith("Ninge"))


class RadarTests(unittest.TestCase):
    def test_radar_rain_over_dry_air_is_set_aside_and_said(self) -> None:
        witnesses = arbiter.precipitation_witnesses(
            providers={"open-meteo": (0.0, 3)}, radar_mm=2.2, humidity=52.0)
        verdict = arbiter.judge_precipitation(witnesses, hour_probability=5)
        self.assertEqual(verdict["state"], "dry")
        self.assertIn("Radarul vede ploaie, dar aer prea uscat (52%)", verdict["explanation"])

    def test_radar_rain_in_moist_air_counts(self) -> None:
        witnesses = arbiter.precipitation_witnesses(
            providers={"open-meteo": (0.3, 61)}, radar_mm=2.2, humidity=90.0)
        verdict = arbiter.judge_precipitation(witnesses, hour_probability=60)
        self.assertEqual(verdict["state"], "wet")
        self.assertTrue(verdict["observed"])

    def test_the_current_hours_radar_reaches_the_merge(self) -> None:
        om = dry_now(5)
        hour_time = ws._build_hourly(om)[CURRENT_HOUR_INDEX]["time"]
        current = ws._merge_current(om, None, None, radar_hours={hour_time: 0.0})
        ids = [w["id"] for w in current["verdict"]["precipitation"]["witnesses"]]
        self.assertIn("radar", ids)


class DisagreementTests(unittest.TestCase):
    def test_real_disagreement_is_said_and_left_to_the_forecast(self) -> None:
        # Two providers give 3 mm, the airport next door is dry: not a verdict either way.
        om = dry_now(40)
        om["current"].update({"weather_code": 63, "precipitation": 3.0})
        current = ws._merge_current(om, owm(501, "ploaie moderată", 3.0), None, metar_obs=BANEASA)
        verdict = current["verdict"]["precipitation"]
        self.assertEqual(verdict["state"], "uncertain")
        self.assertTrue(verdict["explanation"].startswith("Semnale amestecate"))
        self.assertGreater(current["precipitation_mm"], 0)

    def test_the_national_models_count_one_by_one(self) -> None:
        witnesses = arbiter.precipitation_witnesses(providers={"open-meteo": (0.0, 3)}, models=(1, 10))
        verdict = arbiter.judge_precipitation(witnesses, hour_probability=5)
        self.assertIn("10 din 11 surse spun uscat", verdict["explanation"])

    def test_learned_trust_moves_a_source(self) -> None:
        def weight(learned: dict[str, float] | None) -> float:
            ws_ = arbiter.precipitation_witnesses(
                providers={"openweathermap": (1.0, 61)}, learned=learned, defaults={"openweathermap": 1.0})
            return ws_[0].llr
        self.assertLess(weight({"openweathermap": 0.6}), weight(None))
        self.assertEqual(weight({"openweathermap": 9.0}), weight(None) * arbiter.TRUST_MAX)


class FogTests(unittest.TestCase):
    def test_a_clear_airport_overrules_a_models_fog(self) -> None:
        om = make_om_payload()
        om["current"]["weather_code"] = 45
        current = ws._merge_current(om, owm(800, "cer senin"), None, metar_obs=BANEASA)
        self.assertEqual(current["weather_code"], 0)
        fog = current["verdict"]["fog"]
        self.assertEqual(fog["state"], "clear")
        self.assertEqual(fog["explanation"], "Fără ceață: aeroportul Băneasa vede 10 km, deși 1 din 2 surse dau ceață.")

    def test_fog_the_airport_sees_is_fog(self) -> None:
        current = ws._merge_current(make_om_payload(), owm(800, "cer senin"), None,
                                    metar_obs={**BANEASA, "visibility_m": 300.0, "wmo_code": 45})
        self.assertEqual(current["weather_code"], 45)
        self.assertEqual(current["verdict"]["fog"]["state"], "fog")

    def test_no_word_about_fog_when_no_one_mentions_it(self) -> None:
        current = ws._merge_current(make_om_payload(), owm(800, "cer senin"), None, metar_obs=BANEASA)
        self.assertIsNone(current["verdict"]["fog"])


class StormTests(unittest.TestCase):
    one = {"count": 1, "near_count": 1, "nearest_km": 6.0, "bearing_deg": 90, "last_minutes_ago": 4, "radius_km": 30}

    def test_a_stray_flash_is_explained(self) -> None:
        current = {"precipitation_probability": 0, "weather_code": 3, "verdict": {"storm": None}}
        ws._corroborated_lightning(self.one, current)
        storm = current["verdict"]["storm"]
        self.assertEqual(storm["state"], "none")
        self.assertIn("un singur fulger la 6 km", storm["explanation"])

    def test_many_flashes_are_a_storm(self) -> None:
        current = {"precipitation_probability": 0, "weather_code": 3, "verdict": {"storm": None}}
        ws._corroborated_lightning({**self.one, "count": 5}, current)
        self.assertEqual(current["verdict"]["storm"]["state"], "storm")
        self.assertIn("5 fulgere", current["verdict"]["storm"]["explanation"])

    def test_quiet_sky_no_storm_verdict(self) -> None:
        current = {"precipitation_probability": 0, "weather_code": 3, "verdict": {"storm": None}}
        ws._corroborated_lightning(None, current)
        self.assertIsNone(current["verdict"]["storm"])


class NamesTests(unittest.TestCase):
    def test_airport_names(self) -> None:
        self.assertEqual(arbiter.airport_name({"name": "Bucharest/Băneasa Intl"}), "Băneasa")
        self.assertEqual(arbiter.airport_name({"name": "Cluj-Napoca Intl"}), "Cluj-Napoca")
        self.assertEqual(arbiter.airport_name({"station": "LRIA"}), "LRIA")
        self.assertIsNone(arbiter.airport_name(None))


class CivicCentreTests(unittest.TestCase):
    """25 Nov 18:42, clear: the radar summed 0.1-0.8 mm an hour from 15:00 under
    a mid-level overcast at 47-66% humidity; every gauge and the airport dry."""

    def test_a_light_echo_in_air_under_75_percent_is_set_aside(self) -> None:
        self.assertFalse(arbiter.radar_rain_plausible(0.24, 65.8))
        self.assertTrue(arbiter.radar_rain_plausible(0.24, 80.0))
        self.assertTrue(arbiter.radar_rain_plausible(2.0, 66.0))
        self.assertFalse(arbiter.radar_rain_plausible(2.0, 52.0))
        witnesses = arbiter.precipitation_witnesses(providers={"open-meteo": (0.0, 0)}, radar_mm=0.24, humidity=65.8)
        verdict = arbiter.judge_precipitation(witnesses, hour_probability=0)
        self.assertIn("Radarul vede ploaie, dar aer prea uscat (66%)", verdict["explanation"])

    def test_the_road_ignores_it_too(self) -> None:
        hour = {"precipitation_mm": 0.0, "relative_humidity": 65.8}
        self.assertFalse(ws._radar_rain_plausible(hour, 0.24))

    def test_gauges_that_measured_the_hour_dry_veto_the_radar(self) -> None:
        self.assertTrue(ws._gauges_saw_dry_hour({"precipitation": 0.0, "distance_km": 8}, {"precipitation": 0}))
        self.assertFalse(ws._gauges_saw_dry_hour({"precipitation": 0.4, "distance_km": 8}, {"precipitation": 0}))
        self.assertFalse(ws._gauges_saw_dry_hour({"precipitation": 0.0, "distance_km": 60}))
        self.assertFalse(ws._gauges_saw_dry_hour(None, {}))


class ShortLineTests(unittest.TestCase):
    def test_the_verdict_fits_one_line(self) -> None:
        current = ws._merge_current(
            dry_now(), owm(501, "ploaie moderată", 1.0), None,
            met_norm=DRY_MET, pw_norm=DRY_PW, metar_obs=BANEASA)
        verdict = current["verdict"]["precipitation"]
        self.assertEqual(verdict["short"], "Nu plouă · 4 din 5 surse")
        self.assertEqual(verdict["short_en"], "No rain · 4 of 5 sources")

    def test_mixed_signals_say_so(self) -> None:
        om = dry_now(40)
        om["current"].update({"weather_code": 63, "precipitation": 3.0})
        current = ws._merge_current(om, owm(501, "ploaie moderată", 3.0), None, metar_obs=BANEASA)
        self.assertEqual(current["verdict"]["precipitation"]["short"], "Semnale amestecate · 2 din 3 surse dau ploaie")


if __name__ == "__main__":
    unittest.main()


def winter_now(temp: float, humidity: float, om_code: int, probability: int = 85) -> dict:
    om = make_om_payload(
        precipitation_probability=with_value_at([0] * 48, CURRENT_HOUR_INDEX, probability))
    om["current"].update({"weather_code": om_code, "precipitation": 0.3,
                          "temperature_2m": temp, "relative_humidity_2m": humidity})
    return om


def winter_owm(owm_id: int, description: str, temp: float, humidity: float) -> dict:
    current = owm(owm_id, description)
    current["main"].update({"temp": temp, "feels_like": temp - 5, "humidity": humidity})
    current["snow" if 600 <= owm_id < 700 else "rain"] = {"1h": 0.3}
    return current


class PhaseTests(unittest.TestCase):
    """28 Nov 09:00, Rahova: 2.1 °C, 94% humidity, both Bucharest airports
    reporting rain (Băneasa had "-RASN" half an hour before), rain outside the
    window, and the app said "Ninsoare" with the snow background and "Ninge
    acum", because the first code in line was a snow code."""

    BANEASA_MIXED = {**BANEASA, "distance_km": 12.0, "wmo_code": 71, "phase": "mixed", "raw": "-RASN"}
    OTOPENI_RAIN = {"station": "LROP", "name": "Bucharest/Henri Coandă Intl", "distance_km": 20.5,
                    "wmo_code": 61, "phase": "rain"}

    def rahova(self, airports: list[dict]) -> dict:
        return ws._merge_current(
            winter_now(2.1, 94, 71), winter_owm(600, "ninsoare ușoară", 2.1, 94), None,
            met_norm={"precipitation": 0.2, "wmo_code": 71}, pw_norm={"precipitation": 0.5, "wmo_code": 73},
            metar_obs=airports[0], phase_airports=airports)

    def test_it_rains_on_every_surface(self) -> None:
        current = self.rahova([self.BANEASA_MIXED, self.OTOPENI_RAIN])
        verdict = current["verdict"]["precipitation"]
        self.assertEqual(verdict["state"], "wet")
        self.assertEqual(verdict["kind"], "rain")
        self.assertNotIn(current["weather_code"], arbiter.SNOW_CODES)
        self.assertNotIn("ninsoare", current["description"].lower())
        self.assertTrue(verdict["explanation"].startswith("Plouă"), verdict["explanation"])
        self.assertIn("Ploaie, nu ninsoare: la 2,1° și 94% umezeală fulgii se topesc până jos", verdict["explanation"])
        self.assertIn("aeroportul Henri Coandă raportează ploaie", verdict["explanation"])
        self.assertEqual(verdict["phase"]["kind"], "rain")

    def test_four_snow_icons_and_a_mixed_report_are_not_snow_alone(self) -> None:
        # Without Otopeni the air (wet-bulb 1.7 °C) still weighs against the icons.
        phase = arbiter.judge_phase(temperature=2.1, humidity=94, airports=[self.BANEASA_MIXED],
                                    provider_codes={"open-meteo": 71})
        self.assertEqual(phase["kind"], "rain")

    def test_cold_air_and_a_snowing_airport_is_snow_whatever_the_icons(self) -> None:
        om = winter_now(-1.0, 88, 61)
        current = ws._merge_current(
            om, winter_owm(500, "ploaie ușoară", -1.0, 88), None,
            metar_obs={**BANEASA, "wmo_code": 71, "phase": "snow"},
            phase_airports=[{**BANEASA, "wmo_code": 71, "phase": "snow"}])
        self.assertEqual(current["verdict"]["precipitation"]["kind"], "snow")
        self.assertIn(current["weather_code"], arbiter.SNOW_CODES)
        self.assertIn("Ninsoare, nu ploaie", current["verdict"]["summary"])

    def test_freezing_rain_an_airport_reports_stays_ice(self) -> None:
        phase = arbiter.judge_phase(temperature=-0.5, humidity=95,
                                    airports=[{**BANEASA, "phase": "freezing", "wmo_code": 66}])
        witnesses = [arbiter.Witness("airport", "observation", "a", "a", True, 3.5, code=66)]
        self.assertEqual(arbiter.judge_precipitation(witnesses, hour_probability=80, phase=phase)["kind"], "ice")

    def test_an_hour_ahead_weighs_the_models_code_against_its_air(self) -> None:
        self.assertEqual(arbiter.hour_phase(1.2, 90, 71), "snow")   # wet-bulb ~0.6: the models' snow stands
        self.assertEqual(arbiter.hour_phase(5.0, 90, 71), "rain")   # a snow code at 5 °C, 90%: rain
        self.assertEqual(arbiter.hour_phase(-3.0, 90, 61), "snow")  # a rain code at -3 °C: snow
        self.assertIsNone(arbiter.hour_phase(2.0, 90, 3))

    def test_wet_bulb(self) -> None:
        self.assertAlmostEqual(arbiter.wet_bulb_c(2.1, 94), 1.7, delta=0.3)
        self.assertAlmostEqual(arbiter.wet_bulb_c(4.0, 40), -0.6, delta=0.5)
        # Dry air: snow at 4 °C is not unusual, the flakes cool the air as they evaporate.
        self.assertEqual(arbiter.judge_phase(temperature=4.0, humidity=40)["kind"], "snow")
        self.assertEqual(arbiter.judge_phase(temperature=4.0, humidity=90)["kind"], "rain")


class FineSnowTests(unittest.TestCase):
    """5 Dec 11:00, Rahova: -0.8 °C, 80% humidity, fine snow falling, both
    Bucharest airports reporting -SN and the radar map purple. The WeatherXM
    station, the Netatmo gauge and Filaret read 0 mm (a tipping bucket does not
    see fine snow), Open-Meteo gave snow at 0.03 mm, and the app said "Nu ninge"
    at 99% with "Înnorat" under it."""

    BANEASA_SNOW = {**BANEASA, "distance_km": 11.9, "wmo_code": 71, "phase": "snow", "raw": "-SN"}
    OTOPENI_SNOW = {"station": "LROP", "name": "Bucharest/Henri Coandă Intl", "distance_km": 19.5,
                    "wmo_code": 71, "phase": "snow"}
    WXM_DRY = {"precipitation": 0.0, "wmo_code": 3}

    def rahova(self, airports: list[dict], wxm: dict | None = None) -> dict:
        om = winter_now(-0.8, 80, 71, probability=18)
        om["current"]["precipitation"] = 0.03
        owm_now = winter_owm(600, "ninsoare ușoară", -0.8, 80)
        owm_now.pop("snow")
        return ws._merge_current(
            om, owm_now, None,
            met_norm=DRY_MET, pw_norm=DRY_PW,
            wxm_norm=wxm if wxm is not None else self.WXM_DRY,
            netatmo_norm={"precipitation": 0.0},
            official_norm={"precipitation": 0.0, "distance_km": 2.8},
            metar_obs=airports[0] if airports else None, phase_airports=airports)

    def test_it_snows_when_both_airports_see_it(self) -> None:
        current = self.rahova([self.BANEASA_SNOW, self.OTOPENI_SNOW])
        verdict = current["verdict"]["precipitation"]
        self.assertEqual(verdict["state"], "wet", verdict["explanation"])
        self.assertEqual(verdict["kind"], "snow")
        self.assertIn(current["weather_code"], arbiter.SNOW_CODES)
        self.assertTrue(verdict["explanation"].startswith("Ninge"), verdict["explanation"])
        self.assertIn("nu prind ninsoarea fină", verdict["explanation"])
        muted = {w["id"] for w in verdict["witnesses"] if w.get("muted")}
        # Light snow at the nearest airport mutes the providers' dry too (6 Dec).
        self.assertLessEqual({"weatherxm", "netatmo", "official", "met-norway"}, muted)

    def test_a_dry_weatherxm_icon_does_not_hide_it(self) -> None:
        current = self.rahova([self.BANEASA_SNOW, self.OTOPENI_SNOW], wxm={"precipitation": 0.0, "wmo_code": 3})
        self.assertIn(current["weather_code"], arbiter.SNOW_CODES)

    def test_one_airport_alone_is_not_yet_a_sure_dry(self) -> None:
        # Otopeni not reporting: the sources really disagree, and the app must
        # not call it a sure "Nu ninge" (that also hid the radar's note).
        verdict = self.rahova([self.BANEASA_SNOW])["verdict"]["precipitation"]
        self.assertNotEqual(verdict["state"], "dry", verdict["explanation"])
        self.assertIn("ninsoare", verdict["explanation"])

    def test_cold_and_grey_with_dry_airports_stays_dry(self) -> None:
        # No one sees snow: the muted gauges do not turn the models' snow icon into "Ninge".
        dry_baneasa = {**BANEASA, "distance_km": 4.0, "wmo_code": None, "phase": None}
        verdict = self.rahova([dry_baneasa])["verdict"]["precipitation"]
        self.assertEqual(verdict["state"], "dry", verdict["explanation"])

    def test_the_gauges_keep_their_weight_in_rain(self) -> None:
        witnesses = arbiter.precipitation_witnesses(providers={}, weatherxm_mm=0.0, snow_probability=2)
        self.assertAlmostEqual(witnesses[0].llr, arbiter.LLR["weatherxm"][1], delta=0.1)
        self.assertFalse(witnesses[0].muted)

    def test_a_gauge_that_measures_something_counts_in_full_under_snow(self) -> None:
        witnesses = arbiter.precipitation_witnesses(providers={}, weatherxm_mm=0.2, snow_probability=100)
        self.assertEqual(witnesses[0].llr, arbiter.LLR["weatherxm"][0])

    def test_a_snow_code_with_a_trace_is_a_hint_a_rain_trace_is_not(self) -> None:
        snow, rain = arbiter.precipitation_witnesses(
            providers={"open-meteo": (0.03, 71), "met-norway": (0.03, 61)})
        self.assertTrue(snow.wet)
        self.assertGreater(snow.llr, 0)
        self.assertFalse(rain.wet)

    def test_another_airport_seeing_it_adds_evidence_a_dry_one_says_nothing(self) -> None:
        near = {**BANEASA, "wmo_code": 71}
        witnesses = arbiter.precipitation_witnesses(
            providers={}, airport=near,
            airports=[near, self.OTOPENI_SNOW, {"station": "LRBV", "distance_km": 45.0, "wmo_code": None}])
        self.assertEqual([w.id for w in witnesses], ["airport", "airport_area"])
        self.assertEqual(witnesses[1].llr, arbiter.AREA_AIRPORT_LLR)


class ObservedDrizzleTests(unittest.TestCase):
    """Timișoara, 5 Dec 11:00, -0.6 °C, 91%: LRTR (11.9 km) -FZDZ BR BKN002,
    one dry ANM gauge, every provider and model dry at 1.7%: "Nu plouă" at 94%."""

    TRAIAN_VUIA = {"station": "LRTR", "name": "Timişoara/Traian Vuia Arpt", "distance_km": 11.9,
                   "wmo_code": 56, "phase": "freezing"}

    def verdict(self, airport: dict) -> dict:
        phase = arbiter.judge_phase(temperature=-0.6, humidity=91, airports=[airport],
                                    provider_codes={"open-meteo": 3, "met-norway": 3, "pirate-weather": 45})
        witnesses = arbiter.precipitation_witnesses(
            providers={"open-meteo": (0.0, 3), "openweathermap": (0.0, None),
                       "met-norway": (0.0, 3), "pirate-weather": (0.0, 45)},
            models=(0, 7), official={"precipitation": 0.0, "distance_km": 4.6}, airport=airport,
            humidity=91, snow_probability=phase["snow_probability"], airports=[airport])
        return arbiter.judge_precipitation(witnesses, hour_probability=1.7, temperature=-0.6, phase=phase)

    def test_freezing_drizzle_the_airport_reports_is_ice(self) -> None:
        v = self.verdict(self.TRAIAN_VUIA)
        self.assertEqual(v["state"], "wet")
        self.assertEqual(v["kind"], "ice")
        self.assertIn("burnița", v["explanation"])

    def test_plain_drizzle_counts_too(self) -> None:
        v = self.verdict({**self.TRAIAN_VUIA, "wmo_code": 51, "phase": "rain"})
        self.assertNotEqual(v["state"], "dry")

    def test_drizzle_far_away_does_not_mute_anyone(self) -> None:
        self.assertFalse(arbiter.drizzle_observed({**self.TRAIAN_VUIA, "distance_km": 30.0}))
        self.assertFalse(arbiter.drizzle_observed({**self.TRAIAN_VUIA, "wmo_code": 61}))

    def test_rain_reported_keeps_the_models_full_weight(self) -> None:
        dry = arbiter.precipitation_witnesses(providers={"open-meteo": (0.0, 3)},
                                              airport={**self.TRAIAN_VUIA, "wmo_code": 61})
        self.assertEqual(dry[-1].llr, arbiter.FORECAST_DRY_LLR)


class ObservedLightSnowTests(unittest.TestCase):
    """Rahova, 6 Dec 13:30 UTC, -1 °C, 80%, Q1036: LRBS (11.6 km) and LROP
    "-SN OVC010", the radar's last hour dry, three dry gauges, every provider
    and model plain overcast at 2%: "Nu ninge" at 95%."""

    BANEASA = {"station": "LRBS", "name": "Bucuresti/Aurel Vlaicu", "distance_km": 11.6,
               "wmo_code": 71, "phase": "snow"}
    OTOPENI = {"station": "LROP", "name": "Bucuresti Henri Coanda", "distance_km": 19.0,
               "wmo_code": 71, "phase": "snow"}

    def verdict(self, airport: dict, airports: list[dict]) -> dict:
        phase = arbiter.judge_phase(temperature=-0.5, humidity=80, airports=airports,
                                    provider_codes={"open-meteo": 3, "openweathermap": 3,
                                                    "met-norway": 0, "pirate-weather": 2})
        witnesses = arbiter.precipitation_witnesses(
            providers={"open-meteo": (0.0, 3), "openweathermap": (0.0, 3),
                       "met-norway": (0.0, 0), "pirate-weather": (0.0, 2)},
            models=(0, 7), weatherxm_mm=0.0, netatmo_mm=0.0,
            official={"precipitation": 0.0, "distance_km": 6.0}, airport=airport, radar_mm=0.0,
            humidity=80, snow_probability=phase["snow_probability"], airports=airports)
        return arbiter.judge_precipitation(witnesses, hour_probability=2.0, temperature=-0.5, phase=phase)

    def test_light_snow_both_airports_report_is_shown(self) -> None:
        v = self.verdict(self.BANEASA, [self.BANEASA, self.OTOPENI])
        self.assertEqual(v["state"], "wet")
        self.assertEqual(v["kind"], "snow")
        self.assertIn("radarul și modelele nu prind ninsoarea fină", v["explanation"])
        radar = next(w for w in v["witnesses"] if w["id"] == "radar")
        self.assertTrue(radar.get("muted"))

    def test_one_airport_alone_is_enough_for_steady_light_snow(self) -> None:
        # 14:00: Otopeni stopped reporting it, Băneasa still -SN OVC010.
        v = self.verdict(self.BANEASA, [self.BANEASA, {**self.OTOPENI, "wmo_code": 3}])
        self.assertEqual(v["state"], "wet", v["explanation"])
        self.assertEqual(v["kind"], "snow")

    def test_steady_snow_holds_to_20_km_a_shower_fades(self) -> None:
        steady = arbiter.precipitation_witnesses(providers={}, airport={**self.BANEASA, "distance_km": 18.0})
        shower = arbiter.precipitation_witnesses(
            providers={}, airport={**self.BANEASA, "distance_km": 18.0, "wmo_code": 85})
        self.assertEqual(steady[0].llr, arbiter.LLR["airport"][0])
        self.assertLess(shower[0].llr, arbiter.LLR["airport"][0])

    def test_a_yard_gauge_under_snow_counts_less_than_an_official_one(self) -> None:
        ws_ = arbiter.precipitation_witnesses(
            providers={}, weatherxm_mm=0.0, official={"precipitation": 0.0, "distance_km": 5.0},
            snow_probability=100)
        by_id = {w.id: w for w in ws_}
        self.assertAlmostEqual(by_id["weatherxm"].llr, arbiter.LLR["weatherxm"][1] * arbiter.PRIVATE_GAUGE_DRY_IN_SNOW)
        self.assertAlmostEqual(by_id["official"].llr, arbiter.LLR["official"][1] * arbiter.GAUGE_DRY_IN_SNOW)

    def test_light_snow_far_away_mutes_nobody(self) -> None:
        far = {**self.BANEASA, "distance_km": 30.0}
        self.assertFalse(arbiter.shallow_precip_observed(far))
        self.assertTrue(arbiter.shallow_precip_observed(self.BANEASA))
        self.assertFalse(arbiter.shallow_precip_observed({**self.BANEASA, "wmo_code": 73}))

    def test_a_dry_airport_keeps_the_radar_full_weight(self) -> None:
        witnesses = arbiter.precipitation_witnesses(
            providers={}, airport={**self.BANEASA, "wmo_code": 3}, radar_mm=0.0)
        radar = next(w for w in witnesses if w.id == "radar")
        self.assertEqual(radar.llr, arbiter.LLR["radar"][1])


class ObservedSnowPersistsTests(unittest.TestCase):
    """6 Dec 18:30, Rahova: both airports -SN for five hours, the app "Ninge"
    92% now and "Înnorat" 4% at the next full hour."""

    @staticmethod
    def hours() -> list[dict]:
        return [{"time": f"2026-12-06T{h:02d}:00", "temperature": -2.0, "relative_humidity": 85,
                 "feels_like": -5.0, "wind_gusts_kmh": 8.0, "precipitation_mm": 0.0,
                 "precipitation_probability": 4.0, "weather_code": 3, "icon": "", "description": "Înnorat",
                 "visibility": 9000, "is_day": False}
                for h in range(18, 24)]

    @staticmethod
    def current(state: str = "wet", code: int = 71, probability: int = 92) -> dict:
        return {"verdict": {"precipitation": {
            "state": state, "kind": "snow", "probability": probability, "observed": state == "wet",
            "witnesses": [{"id": "airport", "kind": "observation", "says": "wet", "code": code}]}}}

    def test_steady_snow_seen_now_goes_on_in_the_next_hours(self) -> None:
        hourly = self.hours()
        ws._carry_observed_precip({"current": {"time": "2026-12-06T20:30"}}, hourly, self.current())
        now, h1, h2, h3 = hourly[2:6]
        self.assertEqual(now["weather_code"], 3)  # the hour being lived is _sync_current_hour's
        self.assertEqual(h1["precipitation_probability"], 78)
        self.assertIn(h1["weather_code"], arbiter.SNOW_CODES)
        self.assertEqual(h2["precipitation_probability"], 64)
        self.assertIn(h2["weather_code"], arbiter.SNOW_CODES)
        self.assertEqual(h3["precipitation_probability"], 46)
        self.assertEqual(h3["weather_code"], 3)  # under 50%: a chance, not a snowfall

    def test_a_shower_fades_faster(self) -> None:
        hourly = self.hours()
        ws._carry_observed_precip({"current": {"time": "2026-12-06T20:30"}}, hourly, self.current(code=85))
        self.assertEqual(hourly[3]["precipitation_probability"], 46)
        self.assertEqual(hourly[5]["precipitation_probability"], 4.0)

    def test_nothing_carried_when_dry(self) -> None:
        hourly = self.hours()
        ws._carry_observed_precip({"current": {"time": "2026-12-06T20:30"}}, hourly, self.current("dry"))
        self.assertTrue(all(h["precipitation_probability"] == 4.0 for h in hourly))

    def test_two_airports_around_are_a_deck_over_the_area(self) -> None:
        far = [{"station": "LRBS", "distance_km": 32.0, "wmo_code": 71},
               {"station": "LROP", "distance_km": 40.0, "wmo_code": 71}]
        self.assertTrue(arbiter.shallow_precip_observed(None, far))
        self.assertFalse(arbiter.shallow_precip_observed(None, far[:1]))
        self.assertFalse(arbiter.shallow_precip_observed(None, [{**a, "wmo_code": 85} for a in far]))


class MetarSkyTests(unittest.TestCase):
    def test_snow_under_few_clouds_says_nothing_about_the_sky(self) -> None:
        import metar
        self.assertIsNone(metar.sky_cover({"cover": "FEW", "clouds": [{"cover": "FEW", "base": 2400}],
                                           "wxString": "-SN BR"}))
        self.assertIsNone(metar.sky_cover({"cover": "NSC", "clouds": [], "wxString": "-SN"}))

    def test_snow_under_an_overcast_and_mist_alone_still_count(self) -> None:
        import metar
        self.assertEqual(metar.sky_cover({"cover": "OVC", "clouds": [{"cover": "OVC", "base": 700}],
                                          "wxString": "-SN"})["cloud"], 1.0)
        self.assertEqual(metar.sky_cover({"cover": "NSC", "clouds": [], "wxString": "BR"})["cloud"], 0.0)


class MetarPhaseTests(unittest.TestCase):
    def test_phases(self) -> None:
        import metar
        self.assertEqual(metar.phase("-RA"), "rain")
        self.assertEqual(metar.phase("-RASN"), "mixed")
        self.assertEqual(metar.phase("-SN BR"), "snow")
        self.assertEqual(metar.phase("-SHRA -SN"), "mixed")
        self.assertEqual(metar.phase("FZRA"), "freezing")
        self.assertEqual(metar.phase("TSRA"), "rain")
        self.assertEqual(metar.phase("VCSH BR"), None)
        self.assertIsNone(metar.phase(None))

    def test_within_lists_every_airport_in_reach(self) -> None:
        import metar
        from datetime import datetime, timezone
        now = datetime(2026, 11, 28, 7, 10, tzinfo=timezone.utc)
        reports = [
            {"icaoId": "LRBS", "lat": 44.503, "lon": 26.102, "reportTime": "2026-11-28T07:00:00Z", "wxString": "-RA"},
            {"icaoId": "LROP", "lat": 44.571, "lon": 26.085, "reportTime": "2026-11-28T07:00:00Z", "wxString": "-RA"},
            {"icaoId": "LRCL", "lat": 46.785, "lon": 23.686, "reportTime": "2026-11-28T07:00:00Z", "wxString": "-SN"},
        ]
        found = metar.within(reports, 44.39, 26.07, 50.0, now=now)
        self.assertEqual([r["station"] for r in found], ["LRBS", "LROP"])
        self.assertEqual(found[0]["phase"], "rain")

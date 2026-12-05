import unittest

import audit_airports as audit

TIMISOARA = {"icaoId": "LRTR", "wxString": "-FZDZ BR", "visib": 1.55, "temp": -2,
             "cover": "OVC", "clouds": [{"cover": "BKN", "base": 200}, {"cover": "OVC", "base": 500}]}


def current(state, kind=None, code=3, temp=-0.6, cover=98.0, fog="clear"):
    return {"temperature": temp, "weather_code": code, "cloud_cover": cover, "description": "x",
            "verdict": {"precipitation": {"state": state, "kind": kind, "probability": 6, "short": "Nu plouă"},
                        "fog": {"state": fog}}}


class CompareTests(unittest.TestCase):
    def checks(self, report, cur):
        return {(f.check, f.severity) for f in audit.compare("LRTR", report, cur)}

    def test_freezing_drizzle_shown_dry_is_two_findings(self):
        self.assertEqual(self.checks(TIMISOARA, current("dry")),
                         {("precipitation", "bad"), ("freezing", "bad")})

    def test_freezing_drizzle_shown_as_ice_is_fine(self):
        self.assertEqual(self.checks(TIMISOARA, current("wet", "ice", 66)), set())

    def test_snow_shown_as_rain_is_a_phase_finding(self):
        report = {**TIMISOARA, "wxString": "-SN"}
        self.assertIn(("phase", "bad"), self.checks(report, current("wet", "rain", 61)))

    def test_a_falling_icon_under_a_dry_verdict(self):
        report = {**TIMISOARA, "wxString": None}
        self.assertIn(("icon vs verdict", "warn"), self.checks(report, current("dry", code=71)))

    def test_fog_and_temperature(self):
        report = {**TIMISOARA, "wxString": "FG", "visib": 0.25, "temp": 5}
        found = self.checks(report, current("dry"))
        self.assertIn(("fog", "bad"), found)
        self.assertIn(("temperature", "warn"), found)


if __name__ == "__main__":
    unittest.main()

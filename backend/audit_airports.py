"""
The app's "now" against the airports, every few hours: where do they disagree?

Every false signal fixed so far (rain under CAVOK, snow hidden by dry gauges,
freezing drizzle shown as "Nu plouă") was found by hand, by putting the app's
answer next to the nearest METAR. This does that on its own: for each airport
in AIRPORTS it asks the live API for the weather at the airport itself and
compares the verdict with what the observer reports in the same hour.

    python audit_airports.py                 # prints a Markdown table
    python audit_airports.py --json out.jsonl --summary "$GITHUB_STEP_SUMMARY"

Needs only httpx (for metar.py) besides the standard library.
Each run asks the API once per airport: AIRPORTS is kept short because every
fresh answer also asks the paid providers.

The airport is one of the app's own witnesses, so agreement proves little; a
contradiction is what matters: the closest trained observer says one thing,
the app another, and one of the two weightings is wrong.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import metar

API_URL = "https://weatherformoto-1056457771445.europe-west1.run.app"
AWC_URL = "https://aviationweather.gov/api/data/metar"
# One airport per region the app is used in (Bucharest counts once).
AIRPORTS: tuple[str, ...] = ("LRBS", "LRCL", "LRTR", "LRIA", "LRBV", "LRSB", "LRCK", "LRCV")
# A METAR older than this says nothing about now.
MAX_AGE_MIN = 75
# Air temperature: the app's value at the airport against the airport's.
TEMP_GAP_C = 2.5
# Fog: under this the observer sees fog; over CLEAR_VIS_M certainly none.
FOG_VIS_M = 1000.0
CLEAR_VIS_M = 5000.0
USER_AGENT = "motonor-audit"


@dataclass
class Finding:
    station: str
    check: str
    airport: str
    app: str
    severity: str = "warn"  # warn | bad


@dataclass
class Report:
    station: str
    observed_at: str | None
    raw: str | None
    findings: list[Finding] = field(default_factory=list)
    error: str | None = None


def _get_json(url: str, timeout: float = 60.0) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_metars(stations: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    query = urllib.parse.urlencode({"ids": ",".join(stations), "format": "json"})
    reports = _get_json(f"{AWC_URL}?{query}") or []
    latest: dict[str, dict[str, Any]] = {}
    for report in reports:
        sid = report.get("icaoId")
        if sid and (sid not in latest or str(report.get("reportTime")) > str(latest[sid].get("reportTime"))):
            latest[sid] = report
    return latest


def fetch_weather(lat: float, lon: float) -> dict[str, Any]:
    query = urllib.parse.urlencode({"lat": round(lat, 4), "lon": round(lon, 4)})
    return _get_json(f"{API_URL}/weather?{query}", timeout=90.0)


def _age_min(report: dict[str, Any], now: datetime) -> float | None:
    try:
        observed = datetime.fromisoformat(str(report.get("reportTime")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    return (now - observed).total_seconds() / 60


def compare(station: str, report: dict[str, Any], current: dict[str, Any]) -> list[Finding]:
    """Every way the app's current block contradicts the airport's report."""
    out: list[Finding] = []
    wx = report.get("wxString")
    code = metar.weather_code(wx)
    phase = metar.phase(wx)
    falling = code is not None and code not in (45, 48)
    verdict = current.get("verdict") or {}
    precip = verdict.get("precipitation") or {}
    state = precip.get("state")
    kind = precip.get("kind")
    app_code = current.get("weather_code")
    said = f"{precip.get('short') or state} ({precip.get('probability')}%)"

    if falling and state == "dry":
        out.append(Finding(station, "precipitation", f"{wx}", said, "bad"))
    elif falling and state == "uncertain":
        out.append(Finding(station, "precipitation", f"{wx}", said))
    elif not falling and state == "wet":
        out.append(Finding(station, "precipitation", wx or "nothing falling", said, "bad"))

    if falling and state == "wet" and phase:
        expected = {"snow": "snow", "rain": ("rain", "drizzle"), "freezing": "ice"}.get(phase)
        if expected and kind not in (expected if isinstance(expected, tuple) else (expected,)):
            out.append(Finding(station, "phase", f"{wx} ({phase})", f"kind {kind}", "bad"))
    if phase == "freezing" and kind != "ice":
        out.append(Finding(station, "freezing", f"{wx}", f"kind {kind}, code {app_code}", "bad"))

    # The app contradicting itself: a dry verdict under a falling icon, or the reverse.
    if state == "dry" and isinstance(app_code, int) and app_code >= 51 and app_code not in (45, 48):
        out.append(Finding(station, "icon vs verdict", wx or "-", f"verdict dry, code {app_code} ({current.get('description')})"))

    vis = metar.visibility_m(report.get("visib"))
    fog = (verdict.get("fog") or {}).get("state")
    if vis is not None and vis < FOG_VIS_M and fog != "fog":
        out.append(Finding(station, "fog", f"{round(vis)} m {wx or ''}".strip(), f"fog {fog}", "bad"))
    elif vis is not None and vis > CLEAR_VIS_M and fog == "fog":
        out.append(Finding(station, "fog", f"{round(vis)} m", "fog"))

    temp = report.get("temp")
    app_temp = current.get("temperature")
    if isinstance(temp, (int, float)) and isinstance(app_temp, (int, float)) and abs(app_temp - temp) > TEMP_GAP_C:
        out.append(Finding(station, "temperature", f"{temp:.0f} °C", f"{app_temp:.1f} °C"))

    sky = metar.sky_cover(report)
    cover = current.get("cloud_cover")
    if sky and isinstance(cover, (int, float)):
        seen = 100 * float(sky["cloud"])
        if sky.get("sees_high") and seen >= 75 and cover < 40:
            out.append(Finding(station, "sky", f"{sky.get('sky')} ({seen:.0f}%)", f"{cover:.0f}%"))
        elif seen == 0 and not sky.get("sees_high") and cover > 85 and report.get("cover") == "CAVOK":
            out.append(Finding(station, "sky", "CAVOK", f"{cover:.0f}%"))
    return out


def audit(stations: tuple[str, ...] = AIRPORTS, now: datetime | None = None) -> list[Report]:
    now = now or datetime.now(timezone.utc)
    metars = fetch_metars(stations)
    reports: list[Report] = []
    for station in stations:
        report = metars.get(station)
        if not report:
            reports.append(Report(station, None, None, error="no METAR"))
            continue
        age = _age_min(report, now)
        if age is None or age > MAX_AGE_MIN:
            reports.append(Report(station, report.get("reportTime"), report.get("rawOb"), error="METAR too old"))
            continue
        try:
            weather = fetch_weather(float(report["lat"]), float(report["lon"]))
        except Exception as exc:  # one airport failing must not stop the rest
            reports.append(Report(station, report.get("reportTime"), report.get("rawOb"), error=f"API: {exc}"))
            continue
        current = weather.get("current") or {}
        reports.append(Report(station, report.get("reportTime"), report.get("rawOb"),
                              findings=compare(station, report, current)))
        time.sleep(1)
    return reports


def markdown(reports: list[Report], when: datetime) -> str:
    lines = [f"### Motonor vs airports, {when:%Y-%m-%d %H:%M} UTC", ""]
    findings = [f for r in reports for f in r.findings]
    if not findings:
        lines.append(f"No contradictions at {len([r for r in reports if not r.error])} airports.")
    else:
        lines += ["| Airport | Check | Airport says | App says | |", "| --- | --- | --- | --- | --- |"]
        for f in sorted(findings, key=lambda f: (f.severity != "bad", f.station)):
            lines.append(f"| {f.station} | {f.check} | {f.airport} | {f.app} | {'❌' if f.severity == 'bad' else '⚠️'} |")
    errors = [r for r in reports if r.error]
    if errors:
        lines += ["", "Skipped: " + ", ".join(f"{r.station} ({r.error})" for r in errors)]
    lines += ["", "<details><summary>METARs</summary>", ""]
    lines += [f"    {r.raw}" for r in reports if r.raw]
    lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", help="append one JSON line per finding to this file")
    parser.add_argument("--summary", help="append the Markdown table to this file")
    args = parser.parse_args(argv)
    when = datetime.now(timezone.utc)
    reports = audit(now=when)
    text = markdown(reports, when)
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    if args.json:
        with open(args.json, "a", encoding="utf-8") as fh:
            for r in reports:
                for f in r.findings:
                    fh.write(json.dumps({"at": when.isoformat(timespec="minutes"), "metar": r.raw,
                                         **f.__dict__}, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

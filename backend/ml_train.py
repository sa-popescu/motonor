"""
Learn the corrections ml_models.py applies, from a year of airport reports.

    pip install numpy scikit-learn httpx
    python ml_train.py --out models.json [--days 400]

Run by .github/workflows/ml-train.yml once a week, which publishes the file
as the release asset ml_models.MODELS_URL reads. Free: METAR history from the
Iowa Environmental Mesonet, past forecasts from Open-Meteo's Historical
Forecast API (the same best-match blend the app asks for), GitHub's minutes.

What it learns (ml_models.py has the why):
- per airport, ridge regressions of (observed - forecast) temperature and wind;
- for the whole country, the same for temperature;
- a gradient-boosted classifier of freezing drizzle / rain in the cold hours.

Every HOLDOUT_EVERY-th week of the window is held out first (whole weeks, so
a held-out hour has no neighbour in the training; spread over the year, so
the winter is in both): the scores in the file's ``metrics`` are on those
hours, which the models never saw. Then every model is fitted again on the
whole window.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier

import ml_models

STATIONS: tuple[str, ...] = (
    "LROP", "LRBS", "LRCL", "LRBV", "LRIA", "LRCK", "LRTR", "LRSB", "LRCV",
    "LRAR", "LRSV", "LRBC", "LRTM", "LROD", "LRBM", "LRSM", "LRTC", "LRCS",
)
IEM_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
OM_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
CHUNK_DAYS = 100
HOLDOUT_EVERY = 4
RIDGE_ALPHA = 3.0
# An airport needs this many hours to get its own correction.
MIN_STATION_HOURS = 1500
# Freezing drizzle: keep at least this share of the held-out days that had it.
ICE_DAY_RECALL = 0.85
ICE_THRESHOLD_MIN, ICE_THRESHOLD_MAX = 0.2, 0.8
FREEZING = re.compile(r"(^|\s)[-+]?FZ(DZ|RA)")
USER_AGENT = "motonor-ml-train"


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def fetch_metars(start: date, end: date) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, tuple[float, float]]]:
    """Hourly reports on the hour: {(station, "YYYY-MM-DDTHH:00"): {temp, wind, freezing}}, and each airport's place."""
    params = [("station", s) for s in STATIONS] + [
        ("data", "tmpf"), ("data", "sknt"), ("data", "metar"),
        ("year1", start.year), ("month1", start.month), ("day1", start.day),
        ("year2", end.year), ("month2", end.month), ("day2", end.day),
        ("tz", "Etc/UTC"), ("format", "onlycomma"), ("latlon", "yes"), ("missing", "M"),
        ("direct", "no"), ("report_type", 3), ("report_type", 4),
    ]
    response = httpx.get(IEM_URL, params=params, timeout=300, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    out: dict[tuple[str, str], dict[str, Any]] = {}
    places: dict[str, tuple[float, float]] = {}
    for row in csv.DictReader(io.StringIO(response.text)):
        valid = row.get("valid") or ""
        if not valid.endswith(":00"):
            continue
        sid = row["station"]
        places.setdefault(sid, (float(row["lat"]), float(row["lon"])))

        def num(key: str) -> float | None:
            try:
                return float(row[key])
            except (KeyError, ValueError):
                return None

        tf, kt = num("tmpf"), num("sknt")
        body = (row.get("metar") or "").split(" RMK")[0]
        out[(sid, valid.replace(" ", "T"))] = {
            "temp": None if tf is None else (tf - 32) / 1.8,
            "wind": None if kt is None else kt * 1.852,
            "freezing": bool(FREEZING.search(body.split(" TEMPO")[0].split(" BECMG")[0])),
        }
    return out, places


def fetch_forecasts(places: dict[str, tuple[float, float]], start: date, end: date) -> dict[str, dict[str, Any]]:
    """Open-Meteo's past best-match forecast for every airport: {station: {elevation, hourly}}."""
    ids = list(places)
    merged: dict[str, dict[str, Any]] = {sid: {"elevation": None, "hourly": {}} for sid in ids}
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + timedelta(days=CHUNK_DAYS - 1))
        params = {
            "latitude": ",".join(f"{places[s][0]:.4f}" for s in ids),
            "longitude": ",".join(f"{places[s][1]:.4f}" for s in ids),
            "start_date": chunk_start.isoformat(), "end_date": chunk_end.isoformat(),
            "hourly": ",".join(ml_models.HOURLY_FIELDS), "timezone": "UTC", "wind_speed_unit": "kmh",
        }
        for attempt in range(6):
            try:
                response = httpx.get(OM_URL, params=params, timeout=300, headers={"User-Agent": USER_AGENT})
                if response.status_code == 429:
                    raise httpx.HTTPStatusError("429", request=response.request, response=response)
                response.raise_for_status()
                data = response.json()
                break
            except httpx.HTTPError as exc:
                print(f"Open-Meteo {chunk_start}: {exc}, waiting", file=sys.stderr)
                time.sleep(90 * (attempt + 1))
        else:
            raise RuntimeError(f"Open-Meteo refused {chunk_start}..{chunk_end}")
        for sid, block in zip(ids, data if isinstance(data, list) else [data]):
            merged[sid]["elevation"] = block.get("elevation")
            for key, series in block["hourly"].items():
                merged[sid]["hourly"].setdefault(key, []).extend(series)
        chunk_start = chunk_end + timedelta(days=1)
        time.sleep(20)
    return merged


def rows(metars: dict, forecasts: dict) -> list[dict[str, Any]]:
    out = []
    for sid, block in forecasts.items():
        hourly = block["hourly"]
        for i, t in enumerate(hourly.get("time") or []):
            obs = metars.get((sid, t))
            if not obs:
                continue
            x = ml_models.hour_features(hourly, i, int(t[11:13]), block["elevation"])
            if x is None:
                continue
            out.append({"station": sid, "time": t, "x": x, **obs})
    return out


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

def fit_ridge(X: np.ndarray, y: np.ndarray, alpha: float = RIDGE_ALPHA) -> dict[str, Any]:
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std[std < 1e-9] = 1.0
    Z = (X - mean) / std
    intercept = float(y.mean())
    coef = np.linalg.solve(Z.T @ Z + alpha * np.eye(Z.shape[1]), Z.T @ (y - intercept))
    return {"intercept": intercept, "coef": [round(float(c), 6) for c in coef],
            "mean": [round(float(m), 6) for m in mean], "std": [round(float(s), 6) for s in std]}


def export_trees(clf: HistGradientBoostingClassifier) -> dict[str, Any]:
    out = []
    for predictors in clf._predictors:  # one list per iteration; binary: one tree each
        nodes = predictors[0].nodes
        out.append([
            [-1 if n["is_leaf"] else int(n["feature_idx"]), float(n["num_threshold"]),
             int(n["left"]), int(n["right"]), int(n["missing_go_to_left"]), round(float(n["value"]), 6)]
            for n in nodes
        ])
    return {"baseline": float(np.ravel(clf._baseline_prediction)[0]), "trees": out}


def ice_classifier() -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
                                          l2_regularization=1.0, class_weight="balanced", random_state=0)


def day_scores(flags: np.ndarray, truth: np.ndarray, keys: list[tuple[str, str]]) -> tuple[int, int, int]:
    """(days caught, days with freezing drizzle, days flagged without it), per airport and UTC date."""
    days: dict[tuple[str, str], list[bool]] = {}
    for f, y, k in zip(flags, truth, keys):
        d = days.setdefault(k, [False, False])
        d[0] |= bool(y)
        d[1] |= bool(f)
    values = list(days.values())
    return (sum(a and b for a, b in values), sum(a for a, _ in values), sum(b and not a for a, b in values))


def _week(iso: str) -> int:
    return datetime.fromisoformat(iso).isocalendar()[1]


def train(data: list[dict[str, Any]]) -> dict[str, Any]:
    X = np.array([r["x"] for r in data])
    station = np.array([r["station"] for r in data])
    is_train = np.array([_week(r["time"]) % HOLDOUT_EVERY != 0 for r in data])
    metrics: dict[str, Any] = {"holdout": f"every {HOLDOUT_EVERY}th week"}

    def corrected(field: str, base: int, per_station: bool, pooled: bool, mask_fit: np.ndarray) -> tuple[dict, dict | None]:
        y = np.array([np.nan if r[field] is None else r[field] for r in data])
        ok = ~np.isnan(y)
        target = y - X[:, base]
        models: dict[str, dict] = {}
        pooled_model = fit_ridge(X[mask_fit & ok], target[mask_fit & ok]) if pooled else None
        if per_station:
            for sid in np.unique(station):
                m = mask_fit & ok & (station == sid)
                if m.sum() >= MIN_STATION_HOURS:
                    models[str(sid)] = fit_ridge(X[m], target[m])
        return models, pooled_model

    # Scores on the held-out hours, for the station near enough to be used in full.
    for field, base, pooled in (("temp", 0, True), ("wind", 8, False)):
        per, pool = corrected(field, base, True, pooled, is_train)
        y = np.array([np.nan if r[field] is None else r[field] for r in data])
        test = ~is_train & ~np.isnan(y)
        raw = X[test, base]
        fixed = raw.copy()
        for k, (row, sid) in enumerate(zip(X[test], station[test])):
            model = per.get(str(sid)) or pool
            if model:
                fixed[k] = raw[k] + ml_models.linear(model, list(row))
        metrics[field] = {"hours": int(test.sum()),
                          "mae_models": round(float(np.mean(np.abs(raw - y[test]))), 3),
                          "mae_corrected": round(float(np.mean(np.abs(fixed - y[test]))), 3)}

    cold = (X[:, 0] >= ml_models.ICE_MIN_C) & (X[:, 0] <= ml_models.ICE_MAX_C)
    yi = np.array([r["freezing"] for r in data])
    keys = [(r["station"], r["time"][:10]) for r in data]
    fit_mask = cold & is_train
    threshold = 0.5
    if yi[fit_mask].sum() >= 20:
        clf = ice_classifier().fit(X[fit_mask], yi[fit_mask])
        test = cold & ~is_train
        p = clf.predict_proba(X[test])[:, 1]
        test_keys = [k for k, m in zip(keys, test) if m]
        best = None
        for q in np.arange(0.95, 0.05, -0.05):
            caught, total, false = day_scores(p >= q, yi[test], test_keys)
            if total and caught / total >= ICE_DAY_RECALL:
                best = (float(q), caught, total, false)
                break
        if best:
            threshold = round(min(ICE_THRESHOLD_MAX, max(ICE_THRESHOLD_MIN, best[0])), 2)
            metrics["ice"] = {"threshold": threshold, "days_caught": best[1], "days_with_it": best[2],
                              "false_alarm_days": best[3],
                              "hours_with_it": int(yi[test].sum())}
    temp_per, temp_pool = corrected("temp", 0, True, True, np.ones(len(data), bool))
    wind_per, _ = corrected("wind", 8, True, False, np.ones(len(data), bool))
    ice = None
    if yi[cold].sum() >= 20:
        ice = {**export_trees(ice_classifier().fit(X[cold], yi[cold])), "threshold": threshold}

    stations: dict[str, Any] = {}
    for sid in sorted(set(temp_per) | set(wind_per)):
        stations[sid] = {"temperature": temp_per.get(sid), "wind": wind_per.get(sid)}
    return {"stations": stations, "temperature": temp_pool, "ice": ice, "metrics": metrics}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True)
    parser.add_argument("--days", type=int, default=400)
    args = parser.parse_args(argv)
    end = datetime.now(timezone.utc).date() - timedelta(days=2)
    start = end - timedelta(days=args.days)
    metars, places = fetch_metars(start, end)
    forecasts = fetch_forecasts(places, start, end)
    data = rows(metars, forecasts)
    print(f"{len(data)} hours at {len(places)} airports, {start}..{end}")
    learned = train(data)
    for sid, station in learned["stations"].items():
        lat, lon = places[sid]
        station.update({"lat": lat, "lon": lon, "elevation": forecasts[sid]["elevation"]})
    out = {"features": list(ml_models.FEATURES), "trained_at": datetime.now(timezone.utc).isoformat(timespec="minutes"),
           "window": [start.isoformat(), end.isoformat()], **learned}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, separators=(",", ":"))
    print(json.dumps(out["metrics"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

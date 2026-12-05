"""
Once a day: what the airport audit found in the last 24 hours, grouped, and read by a free model.

    python audit_digest.py audit-log/findings.jsonl --summary "$GITHUB_STEP_SUMMARY"

The grouping is plain counting (airport x check, worst first) and always
runs. When CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_AI_TOKEN are set, the groups
and their METARs also go to Cloudflare Workers AI (MODEL, on the free daily
allowance of the Workers Free plan), which writes a short reading in
Romanian: which contradictions share a cause, and which part of the arbiter
(arbiter.py / value_arbiter.py) they point at. The model only reads and
suggests; nothing it says changes the app. Without the secrets, or when the
call fails, the digest is the counts alone.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

# Gemma 4 (free plan). It thinks before it answers, so it needs room: a
# reading costs about 30 of the 10,000 free daily Neurons. Tried on 5 Dec
# 2026: GLM 4.7 Flash spent all its tokens thinking, and without thinking
# its physics was wrong; Gemma was closer. Neither is a meteorologist: the
# counts above its reading are the facts, the reading a pointer.
MODEL = "@cf/google/gemma-4-26b-a4b-it"
AI_URL = "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}"
WINDOW_H = 24
MAX_EXAMPLES = 3
MAX_TOKENS = 5000

SYSTEM = (
    "Ești meteorolog și verifici o aplicație meteo pentru motocicliști din România. "
    "Primești contradicțiile din ultimele 24 de ore dintre verdictul aplicației și rapoartele METAR "
    "ale aeroporturilor, grupate pe aeroport și tip. Aplicația cântărește martori în log-odds "
    "(pluviometre, aeroporturi, radar, furnizori, modele), alege faza după temperatura umedă și "
    "aeroporturi, și ceața după vizibilitate. Scrie în română, scurt (cel mult 10 rânduri): "
    "care contradicții au probabil aceeași cauză, care par erori reale ale aplicației și care sunt "
    "doar diferențe locale normale (aeroportul e la câțiva km), și ce parte a cântăririi ar trebui "
    "verificată. Nu inventa date care nu sunt în listă."
)


def recent(path: str, now: datetime) -> list[dict[str, Any]]:
    since = (now - timedelta(hours=WINDOW_H)).isoformat(timespec="minutes")
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                row = json.loads(line)
                if row.get("at", "") >= since:
                    out.append(row)
    except FileNotFoundError:
        pass
    return out


def groups(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for f in findings:
        by[(f["station"], f["check"])].append(f)
    out = []
    for (station, check), rows in by.items():
        bad = sum(1 for r in rows if r.get("severity") == "bad")
        out.append({"station": station, "check": check, "runs": len(rows), "bad": bad,
                    "examples": [{k: r.get(k) for k in ("at", "airport", "app", "metar")}
                                 for r in rows[-MAX_EXAMPLES:]]})
    return sorted(out, key=lambda g: (-g["bad"], -g["runs"], g["station"]))


def ask_model(grouped: list[dict[str, Any]]) -> str | None:
    account, token = os.getenv("CLOUDFLARE_ACCOUNT_ID"), os.getenv("CLOUDFLARE_AI_TOKEN")
    if not account or not token or not grouped:
        return None
    try:
        response = httpx.post(
            AI_URL.format(account=account, model=MODEL),
            headers={"Authorization": f"Bearer {token}"},
            json={"messages": [{"role": "system", "content": SYSTEM},
                               {"role": "user", "content": json.dumps(grouped, ensure_ascii=False)}],
                  "max_tokens": MAX_TOKENS},
            timeout=280,
        )
        response.raise_for_status()
        result = response.json().get("result") or {}
        if isinstance(result.get("response"), str):
            return result["response"].strip()
        choices = result.get("choices") or []
        if choices:
            return str(choices[0].get("message", {}).get("content") or "").strip() or None
    except (httpx.HTTPError, ValueError) as exc:
        print(f"Workers AI: {exc}", file=sys.stderr)
    return None


def markdown(grouped: list[dict[str, Any]], reading: str | None, now: datetime) -> str:
    lines = [f"### Audit, ultimele {WINDOW_H} de ore ({now:%Y-%m-%d %H:%M} UTC)", ""]
    if not grouped:
        return "\n".join(lines + ["Nicio contradicție cu aeroporturile.", ""])
    lines += ["| Aeroport | Verificare | Rulări | Grave |", "| --- | --- | --- | --- |"]
    lines += [f"| {g['station']} | {g['check']} | {g['runs']} | {g['bad']} |" for g in grouped]
    if reading:
        lines += ["", f"**Lectura modelului ({MODEL}, Workers AI, gratuit):**", "", reading]
    totals = Counter(g["check"] for g in grouped)
    lines += ["", "Pe tipuri: " + ", ".join(f"{k} {v}" for k, v in totals.most_common()), ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("log")
    parser.add_argument("--summary")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    grouped = groups(recent(args.log, now))
    text = markdown(grouped, ask_model(grouped), now)
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

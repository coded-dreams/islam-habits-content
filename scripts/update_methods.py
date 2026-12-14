"""Brings calculation.json's prayer-method parameters in line with the Aladhan methods catalogue.

Aladhan (api.aladhan.com/v1/methods) is the widely used public catalogue of the calculation
authorities' twilight angles and intervals. For each authority the app knows, its Fajr angle and
its Isha angle or interval are copied in; nothing else in the file is touched (per-prayer minute
adjustments stay as they are). Authorities fitted to their own official timetable by the watchdog
(listed in official/state.json) are left alone: their official times outrank Aladhan's catalogue.
Prints what changed. Never fails the workflow and never contacts anyone: on any problem the file is
left as it was.
"""
import json
import os
import re
import sys
import urllib.request

import calcdata

URL = "https://api.aladhan.com/v1/methods"
HEADERS = {"User-Agent": "islam-habits-content-updater (+https://github.com/coded-dreams/islam-habits-content)"}

# Aladhan key -> the app's PrayerCalculationSource name.
ALADHAN_TO_APP = {
    "MWL": "MUSLIM_WORLD_LEAGUE",
    "ISNA": "NORTH_AMERICA",
    "EGYPT": "EGYPTIAN",
    "MAKKAH": "UMM_AL_QURA",
    "KARACHI": "KARACHI",
    "DUBAI": "DUBAI",
    "QATAR": "QATAR",
    "KUWAIT": "KUWAIT",
    "SINGAPORE": "SINGAPORE",
    "TURKEY": "TURKEY",
    "JAKIM": "JAKIM",
    "KEMENAG": "KEMENAG",
}
STATE_PATH = os.path.join(calcdata.ROOT, "official", "state.json")


def pinned():
    """Authorities the watchdog fits to their official timetable."""
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return set(json.load(f).get("fitted", []))
    except (OSError, ValueError):
        return set()


def parse_isha(value):
    """Aladhan gives Isha as an angle (17.5) or an interval ("90 min")."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"ishaAngle": float(value), "ishaInterval": 0}
    match = re.fullmatch(r"\s*(\d+)\s*min\s*", str(value))
    if match:
        return {"ishaInterval": int(match.group(1))}
    raise ValueError(f"unrecognised Isha value {value!r}")


def main():
    with urllib.request.urlopen(urllib.request.Request(URL, headers=HEADERS), timeout=60) as r:
        payload = json.load(r)
    if payload.get("code") != 200:
        raise SystemExit(f"Aladhan returned code {payload.get('code')}")
    catalogue = payload["data"]

    data = calcdata.load(calcdata.METHODS_PATH)
    methods = data.setdefault("methods", {})
    skip = pinned()
    changes = []
    for aladhan_key, app_key in ALADHAN_TO_APP.items():
        if app_key in skip:
            continue
        params = (catalogue.get(aladhan_key) or {}).get("params") or {}
        if "Fajr" not in params or "Isha" not in params:
            print(f"{app_key}: Aladhan no longer lists Fajr/Isha for {aladhan_key}; left unchanged")
            continue
        incoming = {"fajrAngle": float(params["Fajr"]), **parse_isha(params["Isha"])}
        current = methods.get(app_key, {})
        merged = {**current, **incoming}
        if "ishaInterval" in incoming and incoming["ishaInterval"] > 0:
            merged.pop("ishaAngle", None)
        if merged == current:
            continue
        for field in ("fajrAngle", "ishaAngle", "ishaInterval"):
            before, after = current.get(field), merged.get(field)
            if before == after:
                continue
            changes.append(f"- {app_key}.{field}: {before} -> {after}")
        methods[app_key] = merged

    if not changes:
        print("Methods already current")
        return
    calcdata.write(calcdata.METHODS_PATH, data)
    print("Methods updated:\n" + "\n".join(changes))


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # never fail the workflow; the file stays as it was
        print(f"Aladhan sync skipped: {type(e).__name__}: {e}")
    sys.exit(0)

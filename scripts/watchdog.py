"""Decides, from official/fit.json, which fitted parameters go into calculation.json - unattended.

Runs after official_sources.py (fetch) and the Kotlin fitter (watchdog/, measure). For each
authority with an official timetable:

- The fitted parameters replace what phones use now only when they clearly do better: fewer days
  more than a minute off the official time (by at least 1% of that authority's prayer times), or
  the current ones fail the verified bar below and the fitted ones pass it. Otherwise nothing
  changes, so the file does not churn.
- A change is applied only once two consecutive runs agree on exactly the same parameters (the
  first run records it as pending), so one bad day of source data never reaches phones.
- An authority that has just changed its rules shows up as the recent days (the week back to the
  month ahead that every run fetches afresh) disagreeing with what phones use, with no year-long
  fit that holds, while a fit to the recent days alone (minutes only) matches them: then that
  recent fit is used, and the authority's days outside the recent window are dropped so the new
  rules are learned from here on (the year-long fit moves the angles as the days pile up again).
- No fit is applied whose times would sit more than MAX_FROM_ANCHOR_MINUTES from the authority's
  own published rule (its twilight angles, computed independently of any timetable source; see
  ANCHORS in watchdog/). A wrong or tampered source - a mirror above all - can steer prayer times no
  further than that, however slowly it tries.
- Every applied value is inside the safety limits (the fitter never proposes anything else, and
  calcdata.validate refuses to write anything else); nothing outside them ever reaches phones.

An authority is "verified" when the parameters phones now use match its official times within a
minute on at least 85% of days for every prayer, and are never more than 2 minutes off.
official/verified.json carries those authorities' official days for the app's release test
(OfficialTimetableTest), which proves the app itself reproduces them.

Fitted authorities are pinned in official/state.json, so the weekly Aladhan sync
(update_methods.py) leaves them alone. Everything that happens is written to official/log.md.
Nothing here ever fails the workflow, opens an issue or contacts anyone.

Usage: watchdog.py [--apply-now]   (--apply-now skips the two-run agreement; for a first setup)
"""
import datetime as dt
import json
import math
import os
import sys
import traceback

import calcdata

OFFICIAL = os.path.join(calcdata.ROOT, "official")
FIT_PATH = os.path.join(OFFICIAL, "fit.json")
STATE_PATH = os.path.join(OFFICIAL, "state.json")
SAMPLES_PATH = os.path.join(OFFICIAL, "samples.json")
VERIFIED_PATH = os.path.join(OFFICIAL, "verified.json")
LOG_PATH = os.path.join(OFFICIAL, "log.md")
PRAYERS = ("fajr", "sunrise", "dhuhr", "asr", "maghrib", "isha")

VERIFIED_WITHIN_ONE_SHARE = 0.85
VERIFIED_MAX_GAP = 2
IMPROVEMENT_SHARE = 0.01
# Rule change: for some prayer, the parameters phones use are more than a minute off on over this
# share of the recent days, no year-long fit holds, and a fit to the recent days alone (minutes
# only, the angles kept) removes most of those gaps (see fixes_recent). Judged prayer by prayer: a change to one prayer is a
# sixth of the times at most.
RULE_CHANGE_SHARE = 0.10
MIN_RECENT_SAMPLES = 20
# The recent days (fetched afresh every run): official_sources.py's default window.
RECENT_DAYS_BEFORE = 7
RECENT_DAYS_AFTER = 30
# Every n-th official day goes into verified.json: enough for the release test, a small file.
VERIFIED_EVERY_NTH_DAY = 5
LOG_LINES = 400
MAX_FROM_ANCHOR_MINUTES = 15


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")


def gaps_over_a_minute(stats):
    return sum(stats[p]["n"] - stats[p]["within1"] for p in PRAYERS)


def prayer_times_count(stats):
    return sum(stats[p]["n"] for p in PRAYERS)


def verified(stats):
    return all(
        stats[p]["n"] > 0
        and stats[p]["within1"] >= VERIFIED_WITHIN_ONE_SHARE * stats[p]["n"]
        and stats[p]["maxGap"] <= VERIFIED_MAX_GAP
        for p in PRAYERS
    )


def fixes_recent(now, fit):
    """The recent fit removes at least half of the recent days' gaps over a minute, and at least
    RULE_CHANGE_SHARE of the recent prayer times' worth, while making no prayer worse there. Day to
    day noise (a zone's sunrise a minute or two off now and then) cannot do that; new rules do."""
    before, after = gaps_over_a_minute(now), gaps_over_a_minute(fit)
    removed = before - after
    return (
        removed >= RULE_CHANGE_SHARE * prayer_times_count(now)
        and removed >= 0.5 * before
        and all(fit[p]["within1"] >= now[p]["within1"] for p in PRAYERS)
    )


def off_on_recent(stats):
    """Some prayer more than a minute off on over RULE_CHANGE_SHARE of the recent days."""
    return any(stats[p]["n"] - stats[p]["within1"] > RULE_CHANGE_SHARE * stats[p]["n"] for p in stats)


def to_method(params, existing):
    """The fitted parameters as a calculation.json entry, keeping fields the fit does not set."""
    entry = {k: v for k, v in (existing or {}).items() if k == "ramadanIshaInterval"}
    entry.update(
        fajrAngle=round(float(params["fajrAngle"]), 1),
        ishaAngle=round(float(params["ishaAngle"]), 1),
        ishaInterval=int(params["ishaInterval"]),
        adjustments={p: int(params["adjustments"][p]) for p in PRAYERS},
        rounding=params["rounding"],
    )
    return entry


def summary(stats):
    return ", ".join(f"{p} {100 * stats[p]['within1'] // max(1, stats[p]['n'])}%" for p in PRAYERS)


def main(argv):
    apply_now = "--apply-now" in argv
    today = dt.date.today()
    fit = load(FIT_PATH, {})
    state = load(STATE_PATH, {"schemaVersion": 1, "pending": {}, "fitted": [], "authorities": {}})
    samples = load(SAMPLES_PATH, {"schemaVersion": 1, "authorities": {}})
    data = calcdata.load(calcdata.METHODS_PATH)
    methods = data.setdefault("methods", {})
    log, changed, verified_keys = [], False, []

    for key in sorted(k for k in fit if k != "schemaVersion"):
        entry = fit[key]
        current_stats = entry["currentStats"]
        chosen, chosen_stats, why = None, None, None

        recent_n = entry.get("recentSamples", 0)
        recent_off = (
            recent_n >= MIN_RECENT_SAMPLES
            and "currentRecentStats" in entry
            and off_on_recent(entry["currentRecentStats"])
        )
        year_fit_holds = (
            "candidate" in entry
            and verified(entry["candidateStats"])
            and not off_on_recent(entry["candidateRecentStats"])
        )
        if (
            recent_off
            and not year_fit_holds
            and "recentCandidate" in entry
            and fixes_recent(entry["currentRecentStats"], entry["recentCandidateRecentStats"])
        ):
            chosen, chosen_stats = entry["recentCandidate"], entry["recentCandidateRecentStats"]
            why = "its recent official times changed (rules change): fitted to the recent days"
        elif "candidate" in entry:
            cand_stats = entry["candidateStats"]
            margin = math.ceil(IMPROVEMENT_SHARE * prayer_times_count(cand_stats))
            better = gaps_over_a_minute(cand_stats) <= gaps_over_a_minute(current_stats) - margin
            rescues = not verified(current_stats) and verified(cand_stats)
            if (better or rescues) and entry["candidate"] != entry["current"]:
                chosen, chosen_stats = entry["candidate"], cand_stats
                why = "fewer days more than a minute off" if better else "now within the verified bar"

        if chosen is not None:
            from_anchor = entry.get("recentCandidateFromAnchor" if why.startswith("its recent") else "candidateFromAnchor")
            if from_anchor is None or from_anchor > MAX_FROM_ANCHOR_MINUTES:
                log.append(f"- {key}: fit refused: {from_anchor} minutes from the authority's published rule (limit {MAX_FROM_ANCHOR_MINUTES}); kept as they are")
                chosen = None
        if chosen is not None:
            new_method = to_method(chosen, methods.get(key))
            if apply_now or state["pending"].get(key) == new_method:
                methods[key] = new_method
                state["pending"].pop(key, None)
                changed = True
                log.append(f"- {key}: applied ({why}): {json.dumps(new_method, sort_keys=True)}; {summary(chosen_stats)}")
                if why.startswith("its recent"):
                    first = (today - dt.timedelta(days=RECENT_DAYS_BEFORE)).isoformat()
                    last = (today + dt.timedelta(days=RECENT_DAYS_AFTER)).isoformat()
                    for place in samples["authorities"].get(key, {}).get("places", []):
                        place["days"] = {d: t for d, t in place.get("days", {}).items() if first <= d <= last}
                    log.append(f"- {key}: official days under the old rules dropped; the new rules are learned from {first} on")
                now_stats = chosen_stats
            else:
                state["pending"][key] = new_method
                log.append(f"- {key}: pending until the next run agrees ({why}): {json.dumps(new_method, sort_keys=True)}")
                now_stats = current_stats
        else:
            state["pending"].pop(key, None)
            now_stats = current_stats

        if key not in state["fitted"] and key in methods:
            state["fitted"].append(key)
        is_verified = verified(now_stats)
        if is_verified:
            verified_keys.append(key)
        state["authorities"][key] = {
            "checked": today.isoformat(),
            "samples": entry.get("samples", 0),
            "verified": is_verified,
            "withinOneMinute": {p: round(now_stats[p]["within1"] / max(1, now_stats[p]["n"]), 3) for p in PRAYERS},
            "maxGapMinutes": {p: now_stats[p]["maxGap"] for p in PRAYERS},
        }
        if not is_verified:
            log.append(f"- {key}: not verified with the parameters in use ({summary(now_stats)}); kept as they are")

    if changed:
        calcdata.write(calcdata.METHODS_PATH, data)  # validates; refuses anything outside the limits
    state["fitted"].sort()
    save(STATE_PATH, state)
    save(SAMPLES_PATH, samples)

    verified_file = {"schemaVersion": 1, "generated": today.isoformat(),
                     "withinOneMinuteShare": VERIFIED_WITHIN_ONE_SHARE, "maxGapMinutes": VERIFIED_MAX_GAP,
                     "authorities": {}}
    for key in verified_keys:
        places = []
        for place in samples["authorities"].get(key, {}).get("places", []):
            days = sorted(place.get("days", {}).items())[::VERIFIED_EVERY_NTH_DAY]
            places.append({k: place[k] for k in ("name", "latitude", "longitude", "timeZone")} | {"days": dict(days)})
        verified_file["authorities"][key] = {"places": places}
    save(VERIFIED_PATH, verified_file)

    lines = load_log()
    lines.append(f"## {today.isoformat()}")
    lines.extend(log or ["- nothing to change; every authority as before"])
    with open(LOG_PATH, "w", encoding="utf-8") as f:
        f.write("# Official timetable watchdog log\n\n" + "\n".join(lines[-LOG_LINES:]) + "\n")
    print("\n".join(log) or "nothing to change")


def load_log():
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            return [l for l in f.read().splitlines()[2:] if l.strip()]
    except OSError:
        return []


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except BaseException:  # never fail the workflow (calcdata.write's refusal is a SystemExit too);
        # calculation.json is untouched unless fully valid
        traceback.print_exc()
    sys.exit(0)

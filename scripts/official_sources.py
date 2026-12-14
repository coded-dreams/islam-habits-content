"""Fetches the official prayer timetables the app is fitted to, into official/samples.json.

Each place keeps a rolling year of official days: every run fetches a window around today (by
default a week back to a month ahead) and merges it in, newest values winning, and days more than a
year old are dropped. A year of days lets the fit tell a twilight angle apart from a fixed minute
offset - over a few weeks the two look the same, over the seasons they do not. Run it once with
`--before 183 --after 182` to fill a whole year at the start.

Every source is open: no account, key or sign-up, and free. Each authority has reference places
(a city or zone the authority publishes times for, with that city's coordinates) and one or more
sources tried in order: when the official endpoint fails, an open mirror of the same official data
is tried. An authority whose sources all fail keeps the samples it had (they are dated, so the
fitter knows how old they are) - nothing here ever fails the workflow or contacts anyone.

Times are stored as published: local "HH:MM" in the place's time zone, Fajr, Sunrise, Dhuhr, Asr,
Maghrib, Isha. Each day is checked before it is kept: six times, in order, within one day.
Standard library only.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES_PATH = os.path.join(ROOT, "official", "samples.json")
UA = {"User-Agent": "Mozilla/5.0 (islam-habits-content watchdog; +https://github.com/coded-dreams/islam-habits-content)"}
# Days fetched around today by default: a little past (so a fresh month's start is covered) and a
# month ahead. Days kept: a year back from today.
DAYS_BEFORE = 7
DAYS_AFTER = 30
KEEP_DAYS = 366


def get(url, data=None, timeout=60):
    """One request, retried twice after a pause when the server is busy or rate-limits."""
    body = urllib.parse.urlencode(data).encode() if data else None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 502, 503, 504) or attempt == 2:
                raise
            time.sleep(30 * (attempt + 1))


def get_json(url, data=None):
    return json.loads(get(url, data).decode("utf-8"))


def months(start, end):
    """(year, month) for every month touching [start, end]."""
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def hhmm(value):
    """'5:07', '05:07' or '05:07:00' -> '05:07'."""
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", str(value))
    if not match:
        raise ValueError(f"not a time: {value!r}")
    h, m = int(match.group(1)), int(match.group(2))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"not a time: {value!r}")
    return f"{h:02d}:{m:02d}"


def valid_day(times):
    minutes = [int(t[:2]) * 60 + int(t[3:]) for t in times]
    return len(minutes) == 6 and all(a < b for a, b in zip(minutes, minutes[1:]))


# ---------------------------------------------------------------- sources
# Each returns {date_iso: [6 x "HH:MM"]} for one place over [start, end].

# JAKIM writes dates as 01-Mac-2026 / 01-Ogos-2026: Malay month names, matched on their first three letters.
MALAY_MONTHS = {"Jan": 1, "Feb": 2, "Mac": 3, "Apr": 4, "Mei": 5, "Jun": 6, "Jul": 7, "Ogo": 8,
                "Sep": 9, "Okt": 10, "Nov": 11, "Dis": 12}


def jakim(zone, start, end):
    """JAKIM e-Solat, Malaysia's official API. One request per month (it refuses longer ranges)."""
    out = {}
    for y, m in months(start, end):
        first = max(start, dt.date(y, m, 1))
        last = min(end, (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)))
        data = get_json(
            f"https://www.e-solat.gov.my/index.php?r=esolatApi/TakwimSolat&period=duration&zone={zone}",
            {"datestart": first.isoformat(), "dateend": last.isoformat()},
        )
        for row in data.get("prayerTime") or []:
            d, mon, yr = row["date"].split("-")
            date = dt.date(int(yr), MALAY_MONTHS[mon[:3]], int(d))
            out[date.isoformat()] = [hhmm(row[k]) for k in ("fajr", "syuruk", "dhuhr", "asr", "maghrib", "isha")]
    return out


def waktusolat(zone, start, end, tz):
    """waktusolat.app: an open mirror of JAKIM's times, given as Unix times."""
    from zoneinfo import ZoneInfo
    out = {}
    for y, m in months(start, end):
        data = get_json(f"https://api.waktusolat.app/v2/solat/{zone}?year={y}&month={m}")
        for row in data.get("prayers") or []:
            date = dt.date(y, m, int(row["day"]))
            out[date.isoformat()] = [
                dt.datetime.fromtimestamp(row[k], ZoneInfo(tz)).strftime("%H:%M")
                for k in ("fajr", "syuruk", "dhuhr", "asr", "maghrib", "isha")
            ]
    return out


def muis(start, end):
    """MUIS's yearly timetables on data.gov.sg. The datasets are found through MUIS's collection,
    so a new year's dataset is picked up without any change here."""
    meta = get_json("https://api-production.data.gov.sg/v2/public/api/collections/2312/metadata")
    out = {}
    for dataset in meta["data"]["collectionMetadata"]["childDatasets"]:
        info = get_json(f"https://api-production.data.gov.sg/v2/public/api/datasets/{dataset}/metadata")["data"]
        cover_from = dt.date.fromisoformat(info["coverageStart"][:10])
        cover_to = dt.date.fromisoformat(info["coverageEnd"][:10])
        if cover_to < start or cover_from > end:
            continue
        # One request per dataset (a year is ~365 rows); filtering day by day trips its rate limit.
        rows = get_json(
            f"https://data.gov.sg/api/action/datastore_search?resource_id={dataset}&limit=5000"
        )["result"]["records"]
        for row in rows:
            date = dt.date.fromisoformat(row["Date"])
            if start <= date <= end and row["Date"] not in out:
                out[row["Date"]] = [hhmm(row[k]) for k in ("Subuh", "Syuruk", "Zohor", "Asar", "Maghrib", "Isyak")]
    return out


TURKISH_MONTHS = {"Ocak": 1, "Şubat": 2, "Mart": 3, "Nisan": 4, "Mayıs": 5, "Haziran": 6, "Temmuz": 7,
                  "Ağustos": 8, "Eylül": 9, "Ekim": 10, "Kasım": 11, "Aralık": 12}


def diyanet(district, start, end):
    """Diyanet's own timetable page (namazvakitleri.diyanet.gov.tr), which lists the year ahead."""
    page = get(f"https://namazvakitleri.diyanet.gov.tr/tr-TR/{district}").decode("utf-8")
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [html.unescape(re.sub(r"<[^>]*>", "", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) < 8:
            continue
        match = re.match(r"(\d{1,2}) (\S+) (\d{4})", cells[0])
        if not match or match.group(2) not in TURKISH_MONTHS:
            continue
        date = dt.date(int(match.group(3)), TURKISH_MONTHS[match.group(2)], int(match.group(1)))
        if start <= date <= end:
            out[date.isoformat()] = [hhmm(c) for c in cells[2:8]]
    return out


def ezanvakti(district, start, end):
    """ezanvakti.emushaf.net: an open mirror of Diyanet's times (about 30 days ahead)."""
    out = {}
    for row in get_json(f"https://ezanvakti.emushaf.net/vakitler/{district}"):
        d, m, y = row["MiladiTarihKisa"].split(".")
        date = dt.date(int(y), int(m), int(d))
        if start <= date <= end:
            out[date.isoformat()] = [hhmm(row[k]) for k in ("Imsak", "Gunes", "Ogle", "Ikindi", "Aksam", "Yatsi")]
    return out


def myquran(city, start, end):
    """myquran.com: an open mirror of Kemenag's (Indonesia's ministry) official schedule."""
    out = {}
    for y, m in months(start, end):
        data = get_json(f"https://api.myquran.com/v2/sholat/jadwal/{city}/{y}/{m:02d}")
        for row in data["data"]["jadwal"]:
            if not start <= dt.date.fromisoformat(row["date"]) <= end:
                continue
            out[row["date"]] = [hhmm(row[k]) for k in ("subuh", "terbit", "dzuhur", "ashar", "maghrib", "isya")]
    return out


def habous(city, start, end):
    """Morocco's Ministry of Habous: the monthly data files its home page loads. Published in GMT."""
    home = get("https://www.habous.gov.ma/").decode("utf-8", "ignore")
    out = {}
    for path in sorted(set(re.findall(r'src="(data/horaires-\d{4}-\d{2}\.js)[^"]*"', home))):
        text = get("https://www.habous.gov.ma/" + path).decode("utf-8")
        payload = json.loads(text[text.index("push(") + 5: text.rindex(")")])
        if payload.get("fuseau") != "GMT":
            raise ValueError(f"unexpected time zone {payload.get('fuseau')!r}")
        y, m = payload["annee"], payload["mois"]
        for ville in payload["villes"]:
            if ville["c"] != city:
                continue
            for i, times in enumerate(ville["h"]):
                date = dt.date(y, m, i + 1)
                if start <= date <= end:
                    out[date.isoformat()] = [hhmm(t) for t in times]
    return out


def vaktija(location, start, end):
    """vaktija.ba, the Islamic Community of Bosnia and Herzegovina's own timetable API. It limits
    request rates, so requests are spaced out."""
    out = {}
    for y, m in months(start, end):
        time.sleep(5)
        data = get_json(f"https://api.vaktija.ba/vaktija/v1/{location}/{y}/{m}")
        for i, day in enumerate(data["dan"]):
            date = dt.date(y, m, i + 1)
            if start <= date <= end:
                out[date.isoformat()] = [hhmm(t) for t in day["vakat"]]
    return out


def mara(city, start, end):
    """Oman's Ministry of Awqaf and Religious Affairs: its monthly timetable page. Times after noon
    are printed on a 12-hour clock (Asr '03:04'), so Asr, Maghrib and Isha get 12 hours added."""
    out = {}
    for y, m in months(start, end):
        page = get("https://www.mara.gov.om/calendar_page2.asp",
                   {"year": y, "month": m, "CityID": city, "B1": "Show"}).decode("cp1256", "ignore")
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
            cells = [re.sub(r"<[^>]*>|&[^;]+;", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", cells[0]) if cells else None
            if not match or len(cells) < 7:
                continue
            date = dt.date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
            if date.month != m:
                raise ValueError("MARA returned another month than asked")
            times = [hhmm(c) for c in cells[1:7]]
            times[3:] = [f"{int(t[:2]) % 12 + 12:02d}{t[2:]}" for t in times[3:]]
            if start <= date <= end:
                out[date.isoformat()] = times
    return out


# ---------------------------------------------------------------- authorities

def place(name, lat, lon, tz, *sources):
    return {"name": name, "latitude": lat, "longitude": lon, "timeZone": tz, "sources": sources}


AUTHORITIES = {
    "JAKIM": [
        place("Kuala Lumpur (WLY01)", 3.1390, 101.6869, "Asia/Kuala_Lumpur",
              ("JAKIM e-Solat", lambda s, e: jakim("WLY01", s, e)),
              ("waktusolat.app", lambda s, e: waktusolat("WLY01", s, e, "Asia/Kuala_Lumpur"))),
        place("Johor Bahru (JHR02)", 1.4927, 103.7414, "Asia/Kuala_Lumpur",
              ("JAKIM e-Solat", lambda s, e: jakim("JHR02", s, e)),
              ("waktusolat.app", lambda s, e: waktusolat("JHR02", s, e, "Asia/Kuala_Lumpur"))),
        place("George Town (PNG01)", 5.4141, 100.3288, "Asia/Kuala_Lumpur",
              ("JAKIM e-Solat", lambda s, e: jakim("PNG01", s, e)),
              ("waktusolat.app", lambda s, e: waktusolat("PNG01", s, e, "Asia/Kuala_Lumpur"))),
    ],
    "SINGAPORE": [
        place("Singapore", 1.3521, 103.8198, "Asia/Singapore",
              ("MUIS on data.gov.sg", muis)),
    ],
    "TURKEY": [
        place("Istanbul", 41.0082, 28.9784, "Europe/Istanbul",
              ("Diyanet", lambda s, e: diyanet(9541, s, e)),
              ("ezanvakti", lambda s, e: ezanvakti(9541, s, e))),
        place("Ankara", 39.9334, 32.8597, "Europe/Istanbul",
              ("Diyanet", lambda s, e: diyanet(9206, s, e)),
              ("ezanvakti", lambda s, e: ezanvakti(9206, s, e))),
        place("Izmir", 38.4237, 27.1428, "Europe/Istanbul",
              ("Diyanet", lambda s, e: diyanet(9560, s, e)),
              ("ezanvakti", lambda s, e: ezanvakti(9560, s, e))),
    ],
    "KEMENAG": [
        place("Jakarta", -6.2088, 106.8456, "Asia/Jakarta",
              ("myquran (Kemenag)", lambda s, e: myquran(1301, s, e))),
        place("Surabaya", -7.2575, 112.7521, "Asia/Jakarta",
              ("myquran (Kemenag)", lambda s, e: myquran(1638, s, e))),
        place("Medan", 3.5952, 98.6722, "Asia/Jakarta",
              ("myquran (Kemenag)", lambda s, e: myquran("0228", s, e))),
    ],
    "MOROCCO": [
        place("Rabat", 34.0209, -6.8416, "UTC", ("Habous", lambda s, e: habous(1, s, e))),
        place("Casablanca", 33.5731, -7.5898, "UTC", ("Habous", lambda s, e: habous(58, s, e))),
        place("Fes", 34.0181, -5.0078, "UTC", ("Habous", lambda s, e: habous(81, s, e))),
    ],
    "BOSNIA": [
        place("Sarajevo", 43.8563, 18.4131, "Europe/Sarajevo", ("vaktija.ba", lambda s, e: vaktija(77, s, e))),
    ],
    "OMAN": [
        place("Muscat", 23.5880, 58.3829, "Asia/Muscat", ("MARA", lambda s, e: mara(0, s, e))),
        place("Salalah", 17.0151, 54.0924, "Asia/Muscat", ("MARA", lambda s, e: mara(55, s, e))),
        place("Nizwa", 22.9333, 57.5333, "Asia/Muscat", ("MARA", lambda s, e: mara(78, s, e))),
    ],
}


def load_samples():
    try:
        with open(SAMPLES_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"schemaVersion": 1, "authorities": {}}


def main(argv):
    before = int(argv[argv.index("--before") + 1]) if "--before" in argv else DAYS_BEFORE
    after = int(argv[argv.index("--after") + 1]) if "--after" in argv else DAYS_AFTER
    today = dt.date.today()
    start, end = today - dt.timedelta(days=before), today + dt.timedelta(days=after)
    oldest = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    samples = load_samples()
    report = []
    for key, places in AUTHORITIES.items():
        previous = {p["name"]: p for p in samples["authorities"].get(key, {}).get("places", [])}
        kept = []
        for p in places:
            entry = {k: p[k] for k in ("name", "latitude", "longitude", "timeZone")}
            old = previous.get(p["name"], {})
            days = {d: t for d, t in old.get("days", {}).items() if d >= oldest}
            entry.update({k: old[k] for k in ("source", "fetched") if k in old})
            for source_name, fetch in p["sources"]:
                try:
                    got = {d: t for d, t in fetch(start, end).items() if valid_day(t)}
                except Exception as e:  # any failure: try the next source
                    report.append(f"{key} / {p['name']}: {source_name} failed ({type(e).__name__}: {e})")
                    continue
                if len(got) >= 10:
                    days.update(got)
                    entry.update(source=source_name, fetched=today.isoformat())
                    report.append(f"{key} / {p['name']}: {len(got)} days from {source_name}")
                    break
                report.append(f"{key} / {p['name']}: {source_name} gave only {len(got)} valid days")
            if days:
                entry["days"] = dict(sorted(days.items()))
                kept.append(entry)
        if kept:
            samples["authorities"][key] = {"places": kept}
    os.makedirs(os.path.dirname(SAMPLES_PATH), exist_ok=True)
    with open(SAMPLES_PATH, "w", encoding="utf-8") as f:
        json.dump(samples, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    print("\n".join(report))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:  # never fail the workflow: the fitter simply works from the samples it has
        traceback.print_exc()
    sys.exit(0)

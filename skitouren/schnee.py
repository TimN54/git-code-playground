#!/usr/bin/env python3
"""Schneeverhältnisse für Skitouren, bis 6 Tage im Voraus.

Zeigt pro Gebiet Neuschnee, Sonnenstunden, Böen, Schneezustand und Talabfahrt.
Quellen: meteoblue (Prognose), MeteoSchweiz (Taupunkt, Schneehöhe im Tal),
SLF (Schneehöhe am Berg, Neuschnee, Lawinenbulletin).
Das Resultat beschreibt den Schnee, NICHT die Sicherheit einer Tour.
"""
import argparse
import csv
import html
import io
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "cache"
SLF = "https://measurement-api.slf.ch/public/api"
BULLETIN = "https://aws.slf.ch/api/bulletin/caaml/de/geojson"
SMN = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-smn"

# Gebiet: SLF-Station am Berg (2050 bis 2700 m), Station im Tal (MeteoSchweiz, mit Ziffer am
# Anfang: SLF-Messfeld),
# MeteoSchweiz-Station am Berg für den Taupunkt (höchstens 10 km entfernt und 250 m höher
# oder tiefer). None: Dort gibt es keine, es zählt die Messung der SLF-Station.
AREAS = {
    "Andermatt": ("GOS3", "ANT", "GUE"),
    "Davos": ("WFJ2", "DAV", "WFJ"),
    "Unterengadin": ("NAS2", "SCU", "NAS"),
    "Flims Laax": ("CMA2", "ILZ", "CMA"),
    "Verbier": ("ATT2", "MOB", "ATT"),
    "Zermatt": ("ZER4", "ZER", None),
    "Goms": ("OBW3", "ULR", "GRH"),
    "Puschlav": ("BER2", "ROB", "BEH"),
    "Oberengadin": ("BEV2", "SAM", None),
    "Engelberg": ("TIT2", "ENG", None),
    "Adelboden": ("ADE2", "ABO", None),
    "Elm": ("ELM2", "ELM", None),
    "Leventina": ("CAM2", "PIO", None),
    "Disentis": ("TUJ3", "DIS", "GUE"),
    "Pays-d'Enhaut": ("OBM2", "CHD", None),
    "Les Mosses": ("CHA2", "CDM", None),
    "Simplon": ("SPN3", "SIM", None),
    "San Bernardino": ("MES2", "SBE", None),
    "St. Antönien": ("KLO2", "5SA0", None),
    "Val d'Hérens": ("ARO3", "4AO0", None),
    "Olivone": ("DTR2", "6CB0", None),
    "Bourg-St-Pierre": ("BOV2", "4BP0", "GSB"),
}

# Annahmen (einfache Faustregeln, nicht an Messdaten geeicht)
SETTLE_PER_HOUR = 0.993      # Neuschnee setzt sich: rund 15 % pro Tag
MELT = 0.055                 # cm Schneehöhe pro Stunde und Grad über 0 °C
RUN_OK, RUN_THIN = 30.0, 10.0    # cm Schnee im Tal für eine Abfahrt
FRESH_COVER = 10.0           # cm Neuschnee decken eine alte Kruste zu
WARM = 2.0                   # °C, ab hier werden Sonnenhänge feucht
NEW_SNOW_WARNING = 30.0      # cm Neuschnee in 72 h
NEARBY_KM = 20
TOUR_START, TOUR_END = 8, 15

DANGER = {"low": (1, "gering"), "moderate": (2, "mässig"), "considerable": (3, "erheblich"),
          "high": (4, "gross"), "very_high": (5, "sehr gross")}
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


# --- Modell ---------------------------------------------------------------

def snow_cm_per_mm(temp):
    """Kalter Schnee ist lockerer: 1 cm/mm bei -5 °C, zwischen 0,6 und 1,5."""
    return clamp(1.0 + (-5.0 - temp) * 0.06, 0.6, 1.5)


def step(state, temp, precip=0.0, snowfraction=0.0):
    """Eine Stunde weiterrechnen. Gibt den Neuschnee in cm zurück."""
    new = precip * snowfraction * snow_cm_per_mm(temp)
    settled = state["fresh"] * (1 - SETTLE_PER_HOUR)
    state["fresh"] += new - settled
    state["hs"] = max(0.0, state["hs"] + new - 0.5 * settled - MELT * max(0.0, temp))
    return new


def dew_point(temp, humidity):
    """Taupunkt nach Magnus."""
    g = math.log(max(humidity, 1) / 100) + 17.62 * temp / (243.12 + temp)
    return 243.12 * g / (17.62 - g)


def wind_flags(gust):
    """Anzahl Windfahnen für Böen in km/h."""
    gust = round(gust)       # gleich gerundet wie in der Anzeige
    return 0 if gust < 20 else 1 if gust < 40 else 2 if gust <= 80 else 3


def snow_state(events, start, end):
    """Schneezustand für eine Tour von `start` bis `end`.

    events: zeitlich sortiert (Zeit, Temperatur, Taupunkt, Neuschnee, Regen).
    Taupunkt ab 0 °C heisst: Feuchtigkeit schlägt sich auf dem Schnee nieder, er wird nass.
    """
    since_wet = since_warm = None      # Neuschnee seit dem letzten Tauen, None = kein Tauen
    dews, during = [], False
    for t, temp, dew, new, rain in events:
        if t >= end:
            break
        wet = dew >= 0 or rain > 0.2
        if t >= start:
            during = during or wet
        dews.append(dew)
        since_wet = 0.0 if wet else None if since_wet is None else since_wet + new
        since_warm = 0.0 if temp >= WARM else None if since_warm is None else since_warm + new
    top = max(dews, default=None)
    if top is None:
        return "unbekannt", None
    if during:
        return "nass", top
    if since_wet is not None and since_wet < FRESH_COVER:
        return "nicht mehr pulvrig", top
    if since_warm is not None and since_warm < FRESH_COVER:
        return "Pulver nur schattseitig", top
    return "pulvrig", top


def valley_run(depth):
    return "ja" if depth >= RUN_OK else "knapp" if depth >= RUN_THIN else "nein"


def simulate(hs, hours, now):
    """Neuschnee pro Stunde und Schneehöhe jeweils zu Beginn der Tour."""
    state, new, depth = {"hs": hs, "fresh": 0.0}, [], {}
    for h in hours:
        if h["time"] < now:
            continue
        if h["time"].hour == TOUR_START:
            depth[h["time"].date()] = state["hs"]
        new.append((h["time"], step(state, h["temperature"], h["precipitation"], h["snowfraction"])))
    return new, depth


def snow_72h(past, forecast_snow, start):
    since = start - timedelta(hours=72)
    return sum(cm for t, cm in past + forecast_snow if since < t < start)


# --- Daten holen ------------------------------------------------------------

def get(url, name):
    """Lädt eine Datei. `name` steht in Fehlermeldungen, damit der Schlüssel nie erscheint."""
    req = urllib.request.Request(url, headers={"User-Agent": "skitouren-schnee/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("error_message", "")
        except ValueError:
            detail = ""
        raise SystemExit(f"Fehler bei {name}: HTTP {e.code} {detail}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise SystemExit(f"{name} nicht erreichbar: {getattr(e, 'reason', e)}") from None


def get_json(url, name):
    return json.loads(get(url, name))


def api_key():
    key = os.environ.get("METEOBLUE_API_KEY", "").strip()
    path = HERE / "api_key.txt"
    if not key and path.exists():
        key = path.read_text(encoding="utf-8-sig").strip()
    if not key:
        raise SystemExit(f"Kein meteoblue-Schlüssel. Bitte in {path} speichern "
                         "oder als METEOBLUE_API_KEY setzen.")
    return key


def smn_history(code):
    """Stündliche MeteoSchweiz-Werte seit Jahresbeginn bis heute, Zeiten in UTC."""
    rows = {}
    for part in ("recent", "now"):
        name = code.lower()
        text = get(f"{SMN}/{name}/ogd-smn_{name}_h_{part}.csv", f"MeteoSchweiz {code}").decode("cp1252")
        for r in csv.DictReader(io.StringIO(text), delimiter=";"):
            t = datetime.strptime(r["reference_timestamp"], "%d.%m.%Y %H:%M")
            rows[t] = {k: float(r[c]) if r.get(c) else None for k, c in
                       (("temp", "tre200h0"), ("dew", "tde200h0"), ("hs", "htoauths"))}
    last = max(rows, default=None)
    return {t: v for t, v in sorted(rows.items()) if t > last - timedelta(days=7)} if last else {}


def imis_history(code):
    """Temperatur und Taupunkt der SLF-Station, letzte 7 Tage, Zeiten in UTC."""
    rows = {}
    for r in get_json(f"{SLF}/imis/station/{code}/measurements?period_in_days=7", f"SLF {code}"):
        temp, humidity = r.get("TA_30MIN_MEAN"), r.get("RH_30MIN_MEAN")
        ok = temp is not None and humidity is not None
        rows[datetime.fromisoformat(r["measure_date"][:19])] = {
            "temp": temp, "dew": dew_point(temp, humidity) if ok else None}
    return dict(sorted(rows.items()))


def smn_stations():
    text = get(f"{SMN}/ogd-smn_meta_stations.csv", "MeteoSchweiz-Stationen").decode("cp1252")
    return {r["station_abbr"]: {
        "code": r["station_abbr"], "label": r["station_name"],
        "elevation": float(r["station_height_masl"]), "lat": float(r["station_coordinates_wgs84_lat"]),
        "lon": float(r["station_coordinates_wgs84_lon"])}
        for r in csv.DictReader(io.StringIO(text), delimiter=";")}


def forecast(station, packages, refresh):
    """Prognose pro Station, höchstens einmal pro Kalendertag abgerufen."""
    path = CACHE / f"{date.today()}_{station['code']}_{packages}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    query = urllib.parse.urlencode({
        "lat": round(station["lat"], 4), "lon": round(station["lon"], 4),
        "asl": round(station["elevation"]), "tz": "Europe/Zurich", "apikey": api_key()})
    data = get_json(f"https://my.meteoblue.com/packages/{packages}?{query}", "meteoblue")
    CACHE.mkdir(exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def parse_hours(data):
    d = data["data_1h"]
    keys = ("temperature", "relativehumidity", "precipitation", "snowfraction")
    return [{"time": datetime.fromisoformat(t), **{k: d[k][i] for k in keys}}
            for i, t in enumerate(d["time"]) if all(d[k][i] is not None for k in keys)]


def in_ring(x, y, ring):
    inside = False
    for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def region_of(station, features):
    """Region und heutige Gefahrenstufe (höchste des Tages) aus dem SLF-Bulletin."""
    for f in features:
        g = f["geometry"]
        polygons = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        if any(in_ring(station["lon"], station["lat"], p[0]) for p in polygons):
            p = f["properties"]
            levels = [DANGER[r["mainValue"]] for r in p.get("dangerRatings", [])
                      if r["mainValue"] in DANGER]
            return p["regions"][0]["name"], max(levels, default=None)
    return None, None


def km(a, b):
    return math.hypot((a["lat"] - b["lat"]) * 111.2, (a["lon"] - b["lon"]) * 76)


def build_area(name, top, valley, high, src, refresh):
    """Alle Tage eines Gebiets. Gibt None zurück, wenn eine aktuelle Schneehöhe fehlt."""
    hs_top = src["depth"].get(top["code"])
    hist_v, hist_h = src["history"][valley["code"]], src["history"][(high or top)["code"]]
    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=36)
    measured_at, hs_valley = next(((t, v["hs"]) for t, v in reversed(hist_v.items())
                                   if v["hs"] is not None and t > recent), (None, None))
    if hs_top is None or hs_valley is None:
        return None
    data = forecast(top, "basic-1h_basic-day_clouds-day_wind-3h", refresh)
    hours = parse_hours(data)
    valley_hours = parse_hours(forecast(valley, "basic-1h", refresh))
    offset = timedelta(hours=data["metadata"]["utc_timeoffset"])
    now = datetime.now(timezone.utc).replace(tzinfo=None) + offset

    past = [(datetime.fromisoformat(r["measure_date"][:10]) + timedelta(hours=TOUR_START - 1),
             r.get("HN_1D") or 0.0) for r in src["daily"].get(top["code"], [])]
    # Die SLF-Tageswerte gelten für heute Morgen, der Schneefall seither kommt aus der Prognose
    since = past[-1][0] if past and past[-1][0] > now - timedelta(hours=36) else now
    new_top, depth_top = simulate(hs_top, hours, since)
    new_valley, depth_valley = simulate(hs_valley, valley_hours, measured_at + offset)

    source = f"MeteoSchweiz {high['label']}" if high else f"SLF {top['label']}"
    if not hist_h:
        return None
    events = [(t + offset, v["temp"], v["dew"], 0.0, 0.0) for t, v in hist_h.items()
              if v["temp"] is not None and v["dew"] is not None and t + offset < now]
    measured_dew = max((e[2] for e in events if e[0] > now - timedelta(hours=72)), default=None)
    events += [(t, -99.0, -99.0, cm, 0.0) for t, cm in past if cm and t < now]
    snow = dict(new_top)
    events += [(h["time"], h["temperature"], dew_point(h["temperature"], h["relativehumidity"]),
                snow[h["time"]], h["precipitation"] * (1 - h["snowfraction"]))
               for h in hours if h["time"] >= now and h["time"] in snow]
    events += [(t, -99.0, -99.0, cm, 0.0) for t, cm in new_top if t < now]
    events.sort()

    day, gusts = data["data_day"], data["data_3h"]
    days = []
    for i, text in enumerate(day["time"]):
        d = date.fromisoformat(text)
        start = datetime(d.year, d.month, d.day, TOUR_START)
        end = start.replace(hour=TOUR_END)
        tour = [h for h in hours if start <= h["time"] < end]
        gust = [g for t, g in zip(gusts["time"], gusts["gust"]) if g is not None
                and start - timedelta(hours=2) <= datetime.fromisoformat(t) <= end]
        if start < now or d not in depth_top or d not in depth_valley or len(tour) < TOUR_END - TOUR_START or not gust:
            continue
        condition, _ = snow_state(events, start, end)
        days.append({
            "date": d, "new": snow_72h(past, new_top, start), "sun": (day["sunshine_time"][i] or 0) / 60,
            "gust": 3.6 * max(gust), "condition": condition,
            "dew": max(dew_point(h["temperature"], h["relativehumidity"]) for h in tour),
            "hs": depth_top[d], "hs_valley": depth_valley[d], "run": valley_run(depth_valley[d]),
            "temp": sum(h["temperature"] for h in tour) / len(tour),
            "predictability": day["predictability"][i]})
    near = [p for p in src["depth_points"] if p["hs"] >= RUN_OK and km(p, top) <= NEARBY_KM]
    region, danger = region_of(top, src["features"])
    return {"name": name, "region": region, "danger": danger, "top": top, "valley": valley,
            "hs_valley_now": hs_valley, "measured_dew": measured_dew, "dew_source": source, "days": days,
            "lowest": min(near, key=lambda p: p["elevation"], default=None)}


def load(refresh):
    api_key()    # fehlt der Schlüssel, sofort abbrechen
    codes = sorted({c for a in AREAS.values() for c in a[1:] if c and not c[0].isdigit()})
    slf_codes = [a[0] for a in AREAS.values() if not a[2]]
    with ThreadPoolExecutor(8) as pool:
        jobs = {k: pool.submit(get_json, *v) for k, v in {
            "stations": (f"{SLF}/imis/stations", "SLF-Stationen"),
            "daily": (f"{SLF}/imis/daily-snow?period_in_days=7", "SLF-Tageswerte"),
            "plots": (f"{SLF}/study-plot/stations", "SLF-Messfelder"),
            "plot_values": (f"{SLF}/study-plot/measurements", "SLF-Messfelder"),
            "bulletin": (BULLETIN, "SLF-Lawinenbulletin")}.items()}
        smn_job = pool.submit(smn_stations)
        history = dict(zip(codes, pool.map(smn_history, codes)))
        history.update(zip(slf_codes, pool.map(imis_history, slf_codes)))
        raw = {k: j.result() for k, j in jobs.items()}
        smn = smn_job.result()

    imis = {s["code"]: s for s in raw["stations"]}
    daily = {}
    for r in sorted(raw["daily"], key=lambda r: r["measure_date"]):
        daily.setdefault(r["station_code"], []).append(r)
    depth = {c: rows[-1]["HS"] for c, rows in daily.items() if rows[-1].get("HS") is not None}
    points = [{**s, "hs": depth[c]} for c, s in imis.items() if s["type"] == "SNOW_FLAT" and c in depth]
    plots = {s["code"]: s for s in raw["plots"]}
    points += [{**plots[r["station_code"]], "hs": r["HS"]} for r in raw["plot_values"]
               if r["station_code"] in plots and r.get("HS") is not None]
    for r in raw["plot_values"]:
        history[r["station_code"]] = {datetime.fromisoformat(r["measure_date"][:19]): {"hs": r.get("HS")}}
    valleys = {**plots, **smn}
    src = {"daily": daily, "depth": depth, "history": history, "depth_points": points,
           "features": raw["bulletin"]["features"]}

    def job(item):
        name, (top, valley, high) = item
        if top not in imis or valley not in valleys or valley not in history or (high and high not in smn):
            return None
        return build_area(name, imis[top], valleys[valley], smn.get(high), src, refresh)

    with ThreadPoolExecutor(4) as pool:
        areas = list(pool.map(job, AREAS.items()))
    skipped = [n for n, a in zip(AREAS, areas) if not a or not a["days"]]
    return [a for a in areas if a and a["days"]], skipped


# --- Ausgabe ------------------------------------------------------------------

def label(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day}.{d.month}."


def ranking(areas, target):
    """Meister Neuschnee zuerst, bei Gleichstand mehr Sonne."""
    rows = [(a, d) for a in areas for d in a["days"] if d["date"] == target]
    return sorted(rows, key=lambda r: (-round(r[1]["new"]), -r[1]["sun"]))


def reliability_note(rows):
    values = sorted(d["predictability"] for _, d in rows if d["predictability"] is not None)
    if values and values[len(values) // 2] < 30:
        return (f"Sehr unsicher: Die Verlässlichkeit liegt im Mittel bei {values[len(values) // 2]} %. "
                "Die Rangliste ist nur ein grober Trend. 2 bis 3 Tage vorher nochmals prüfen.")
    return ""


def degrees(x):
    return f"{round(x) + 0:d}"      # ohne «-0»


def danger_text(level):
    return f"{level[0]} {level[1]}" if level else "keine Angabe"


def run_text(a, d):
    if d["run"] == "ja":
        return f"ja, {d['hs_valley']:.0f} cm im Tal"
    if d["run"] == "knapp":
        return f"knapp, {d['hs_valley']:.0f} cm im Tal"
    low = a["lowest"]
    return "nein" + (f", {RUN_OK:.0f} cm ab ca. {round(low['elevation'], -1):.0f} m" if low else "")


def percent(d):
    return f"{d['predictability']} %" if d["predictability"] is not None else "?"


def print_table(rows, target, top):
    print(f"\nSchneeverhältnisse am {label(target)}{target.year}, meister Neuschnee zuerst\n")
    print(f"{'Gebiet':<16}{'Berg/Tal':>12} {'Neu 3 T.':>9} {'Sonne':>6}  {'Böen':<13}{'Taupunkt':>8}  "
          f"{'Schneezustand':<24}{'Abfahrt ins Tal':<27}{'Progn.':>6}  Lawinen HEUTE")
    for a, d in rows[:top]:
        gust = f"{'⚑' * wind_flags(d['gust']):<3} {d['gust']:.0f} km/h"
        heights = f"{a['top']['elevation']:.0f}/{a['valley']['elevation']:.0f}"
        print(f"{a['name']:<16}{heights:>12} {d['new']:>6.0f} cm {d['sun']:>4.1f} h  {gust:<13}"
              f"{degrees(d['dew']):>7}°  {d['condition']:<24}{run_text(a, d):<27}{percent(d):>6}  "
              f"{danger_text(a['danger'])}{'  ! viel Neuschnee' if d['new'] >= NEW_SNOW_WARNING else ''}")
    if reliability_note(rows):
        print("\n" + reliability_note(rows))
    print("\nDie Tabelle beschreibt den Schnee, nicht die Sicherheit."
          "\nVor jeder Tour das aktuelle Bulletin lesen: https://www.slf.ch")


CSS = """
:root{color-scheme:light;--bg:#fff;--ink:#191919;--ink2:#666;--line:#e4e4e4;--warn:#fbb315}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#191919;--ink:#efefef;--ink2:#9c9c9c;--line:#383838}}
body{background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif;margin:0 auto;max-width:1180px;padding:24px 16px}
h1{font-size:26px;line-height:1.2;margin:0 0 4px}h2{font-size:18px;margin:32px 0 8px}
p,li{max-width:76ch}.sub{color:var(--ink2);margin:0 0 8px}
.note{border-left:4px solid var(--warn);padding:4px 12px;margin:16px 0}
.scroll{overflow-x:auto}table{border-collapse:separate;border-spacing:2px;width:100%;font-variant-numeric:tabular-nums}
th{color:var(--ink2);font-weight:500;font-size:13px;text-align:left;padding:4px 5px;white-space:nowrap}
td{padding:6px 5px;white-space:nowrap;vertical-align:top}.list td{border-bottom:1px solid var(--line)}
small{color:var(--ink2);display:block}.big{font-size:17px;font-weight:600}
.cell{text-align:center;border-radius:4px;min-width:84px}.cell small{color:inherit}.cell.sel{outline:2px solid var(--ink);outline-offset:-2px}
.heat th{text-align:center}.heat th:first-child{text-align:left}
svg.flag{height:16px;width:15px;vertical-align:-2px;margin-right:4px}
"""
RAMP = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]


def heat(cm):
    """Farbe nach Neuschnee, in Schritten von 7 cm."""
    i = min(len(RAMP) - 1, int(max(0, cm) // 7))
    return RAMP[i], "#191919" if i < 4 else "#ffffff"


def flag_svg(gust):
    n = wind_flags(gust)
    if not n:
        return ""
    flags = "".join(f'<path d="M3 {1 + 5 * i}l10 2-10 2z"/>' for i in range(n))
    return (f'<svg class="flag" viewBox="0 0 15 18" fill="currentColor" role="img" '
            f'aria-label="{n} Windfahne{"n" if n > 1 else ""}"><path d="M2 0h1v18h-1z"/>{flags}</svg>')


def write_report(areas, rows, target, path):
    e = html.escape
    dates = sorted({d["date"] for a in areas for d in a["days"]})
    lines = []
    for a, d in rows:
        warn = "<small>⚠ viel Neuschnee</small>" if d["new"] >= NEW_SNOW_WARNING else ""
        run, _, detail = run_text(a, d).partition(", ")
        seen = f"{degrees(a['measured_dew'])} °C" if a["measured_dew"] is not None else "keine Messung"
        seen = f'<span title="{e(a["dew_source"])}">{seen}</span>'
        lines.append(
            f"<tr><td><b>{e(a['name'])}</b><small>Berg {a['top']['elevation']:.0f} m, "
            f"Tal {a['valley']['elevation']:.0f} m</small></td>"
            f"<td><span class='big'>{d['new']:.0f} cm</span><small>Schneehöhe {d['hs']:.0f} cm</small></td>"
            f"<td><span class='big'>{d['sun']:.1f} h</span></td>"
            f"<td>{flag_svg(d['gust'])}{d['gust']:.0f} km/h<small>{degrees(d['temp'])} °C</small></td>"
            f"<td><b>{e(d['condition'])}</b><small>Taupunkt {degrees(d['dew'])} °C, zuletzt max. {seen}</small></td>"
            f"<td><b>{run}</b><small>{e(detail)}</small></td>"
            f"<td>{percent(d)}</td><td>{e(danger_text(a['danger']))}{warn}</td></tr>")
    grid = []
    for a, _ in rows:
        by = {d["date"]: d for d in a["days"]}
        cells = ""
        for day in dates:
            d = by.get(day)
            if not d:
                cells += "<td></td>"
                continue
            bg, ink = heat(d["new"])
            tip = (f"{a['name']}, {label(day)}: {d['new']:.0f} cm Neuschnee, {d['sun']:.1f} h Sonne, "
                   f"Böen {d['gust']:.0f} km/h, {d['condition']}, Talabfahrt {run_text(a, d)}")
            cells += (f'<td class="cell{" sel" if day == target else ""}" title="{e(tip)}" '
                      f'style="background:{bg};color:{ink}"><b>{d["new"]:.0f} cm</b>'
                      f'<small>{flag_svg(d["gust"])}☀ {d["sun"]:.0f} h</small></td>')
        grid.append(f"<tr><td>{e(a['name'])}</td>{cells}</tr>")
    note = reliability_note(rows)
    mch = ", ".join(sorted(a["name"] for a in areas if a["dew_source"].startswith("MeteoSchweiz")))
    path.write_text(f"""<!DOCTYPE html><html lang="de-CH"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Schneeverhältnisse Skitouren</title>
<style>{CSS}</style>
<h1>Schneeverhältnisse am {label(target)}{target.year}</h1>
<p class="sub">Berechnet am {datetime.now():%d.%m.%Y}. Sortiert nach Neuschnee der letzten 3 Tage vor der Tour, danach nach Sonne.</p>
<p class="note"><b>Die Tabelle beschreibt den Schnee, nicht die Sicherheit.</b> Die Lawinenstufe gilt für heute,
nicht für den Tourentag. Neuschnee und Wind können sie stark erhöhen. Vor jeder Tour das aktuelle
<a href="https://www.slf.ch/de/lawinenbulletin-und-schneesituation/">Lawinenbulletin</a> lesen.</p>
{f'<p class="note">{e(note)}</p>' if note else ""}
<div class="scroll"><table class="list"><tr><th>Gebiet</th><th>Neuschnee</th><th>Sonne</th><th>Böen am Berg</th>
<th>Schneezustand am Berg</th><th>Abfahrt ins Tal</th><th>Verlässlichkeit</th><th>Lawinen heute</th></tr>{''.join(lines)}</table></div>
<p class="sub">Windfahnen: {flag_svg(30)}20 bis 40 km/h &nbsp; {flag_svg(60)}40 bis 80 km/h &nbsp; {flag_svg(90)}über 80 km/h</p>
<h2>Wochenverlauf</h2><p class="sub">Je dunkler, desto mehr Neuschnee. Umrandet ist der gewählte Tag.</p>
<div class="scroll"><table class="heat"><tr><th>Gebiet</th>{''.join(f'<th>{label(d)}</th>' for d in dates)}</tr>{''.join(grid)}</table></div>
<h2>So sind die Angaben zu lesen</h2><ul>
<li><b>Schneezustand:</b> Erreicht der Taupunkt 0 °C oder regnet es, wird der Schnee nass und danach hart. Er gilt erst nach
{FRESH_COVER:.0f} cm Neuschnee wieder als pulvrig. Ab {WARM:.0f} °C Lufttemperatur bleibt Pulver nur schattseitig. Bis heute zählen Messwerte
von MeteoSchweiz, wo eine Station auf ähnlicher Höhe steht ({e(mch)}). In den übrigen Gebieten misst die SLF-Station am Berg. Danach zählt die Prognose. «Zuletzt» meint die letzten 72 Stunden.</li>
<li><b>Abfahrt ins Tal:</b> «ja» ab {RUN_OK:.0f} cm Schnee an der Talstation (im Val d'Hérens ist das Arolla, bei Olivone Campo Blenio), «knapp» ab {RUN_THIN:.0f} cm. Bei «nein» steht die tiefste SLF-Station im Umkreis
von {NEARBY_KM} km, die heute mindestens {RUN_OK:.0f} cm misst. Das ist ein Anhaltspunkt, keine genaue Schneegrenze.</li></ul>
<p class="sub">Quellen: meteoblue (Prognose), MeteoSchweiz (Messwerte), WSL-Institut für Schnee- und Lawinenforschung SLF
(Messwerte und Bulletin, CC BY 4.0). Die Werte gelten für die Messstationen, nicht für das ganze Gebiet.</p></html>""", encoding="utf-8")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Schneeverhältnisse für Skitouren")
    p.add_argument("--datum", type=date.fromisoformat, help="Tourentag JJJJ-MM-TT (Standard: letzter Prognosetag)")
    p.add_argument("--top", type=int, default=len(AREAS), help="Anzahl Gebiete in der Tabelle")
    p.add_argument("--neu", action="store_true", help="Prognose neu abrufen (braucht Credits)")
    args = p.parse_args()
    areas, skipped = load(args.neu)
    dates = sorted({d["date"] for a in areas for d in a["days"]})
    if not dates:
        raise SystemExit("Die Prognose enthält keinen vollständigen Tourentag.")
    target = args.datum or dates[-1]
    if target not in dates:
        raise SystemExit(f"Kein Resultat für {target}. Möglich: {dates[0]} bis {dates[-1]}.")
    rows = ranking(areas, target)
    print_table(rows, target, args.top)
    if skipped:
        print("Wegen fehlender Daten ausgelassen:", ", ".join(skipped))
    out = HERE / "bericht.html"
    write_report(areas, rows, target, out)
    print(f"Bericht: {out}")


if __name__ == "__main__":
    main()

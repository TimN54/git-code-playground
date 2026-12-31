"""Schneeverhältnisse für Skitouren, bis 8 Tage im Voraus.

Zeigt pro Gebiet Neuschnee, Sonnenstunden, Böen, Schneezustand und Talabfahrt.
Quellen: MeteoSchweiz (Prognose, Taupunkt), meteoblue (Vergleich, freiwillig),
SLF (Schneehöhe, Neuschnee, Schneehöhenkarte für die Talabfahrt, Lawinenbulletin),
swisstopo (Höhenmodell in gelaende.json).
Das Resultat beschreibt den Schnee, NICHT die Sicherheit einer Tour.
"""
import argparse
import csv
import html
import http.client
import io
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
CACHE = HERE / "cache"
SLF = "https://measurement-api.slf.ch/public/api"
BULLETIN = "https://aws.slf.ch/api/bulletin/caaml/de/geojson"
SNOW_MAP = "https://snow-maps-hs.slf.ch/public/hs/map/HS1D-v2/current/encoded"
NEW_SNOW_MAP = "https://snow-maps-hs.slf.ch/public/hn/map/HN1D/{}/encoded"
STAC = "https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-local-forecasting"
MCH_PARAMS = {"temperature": "tre200h0", "rain": "rre150h0", "rain_high": "rreq90h0", "gust": "fu3010h1",
              "sun": "sre000h0"}
# Tagessumme in Lokalzeit, wie in der App von MeteoSchweiz. Die Stundenwerte sind Mediane der Modellläufe:
# Solange der Zeitpunkt des Niederschlags unsicher ist, ergibt ihre Summe viel zu wenig.
MCH_DAY_RAIN = "rka150p0"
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
    "Oberwald": ("OBW2", "4OW0", None),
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
# Schwellen auf der SLF-Karte. Sie zeigt weniger als die Messstationen: 15 cm entsprechen dort
# rund 30 cm, 5 cm rund 10 cm (Vergleich mit 91 Stationen unter 1800 m am 27.12.2026).
RUN_OK, RUN_THIN = 15.0, 5.0
BAND, BAND_POINTS = 100, 4       # Höhenstufen in m, Mindestzahl Geländepunkte pro Stufe
# Bewertung über mehrere Tage: Wert für 0 Punkte und Wert für 10 Punkte
RATE_DAYS = 5
RATE_TOP_SNOW, RATE_VALLEY_SNOW = (0, 30), (0, 15)      # Summe Neuschnee in cm am Berg und im Tal
RATE_SUN, RATE_GUST = (0, 15), (60, 20)                 # Summe Sonnenstunden, Böen in km/h (tagsüber und beim Schneefall)
SUN_MIN_ELEVATION, SUN_POINTS = 1800, 5
LAPSE = 0.0055                   # °C pro Meter Höhenunterschied
DEW_GAP = 3.0                    # Taupunkt unter der Temperatur, wenn die Feuchte fehlt
FRESH_COVER = 10.0           # cm Neuschnee decken eine alte Kruste zu
WARM = 2.0                   # °C, ab hier werden Sonnenhänge feucht
NEW_SNOW_WARNING = 30.0      # cm Neuschnee in 72 h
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


def run_limit(bands):
    """Talabfahrt aus {Höhenstufe: Schneehöhe}: (Urteil, Höhe, bis zu der genug Schnee liegt)."""
    limit = None
    for z in sorted(bands, reverse=True):
        if bands[z] < RUN_OK:
            break
        limit = z
    if limit is None:
        return "nein", None
    if limit == min(bands):
        return "ja", limit
    return ("knapp" if min(bands.values()) >= RUN_THIN else "nein"), limit


def between(low, high, share):
    """Stundenwerte auf einer Höhe zwischen Tal (0) und Berg (1)."""
    upper = {h["time"]: h for h in high}
    out = []
    for h in low:
        u = upper.get(h["time"])
        if u:
            t, mm = (h[k] + (u[k] - h[k]) * share for k in ("temperature", "precipitation"))
            out.append({"time": h["time"], "temperature": t, "precipitation": mm, "snowfraction": snow_share(t)})
    return out


def snow_share(temp):
    """Schneeanteil am Niederschlag: alles Schnee bis 0 °C, alles Regen ab 2 °C."""
    return clamp((2.0 - temp) / 2.0)


def same_view(a, b):
    """Sind sich zwei Neuschneeprognosen in etwa einig?"""
    return abs(a - b) <= max(5.0, 0.35 * max(a, b))


def simulate(hs, hours, start):
    """Neuschnee pro Stunde und Schneehöhe jeweils zu Beginn der Tour."""
    state, new, depth = {"hs": hs, "fresh": 0.0}, [], {}
    for h in hours:
        if h["time"] < start:
            continue
        if h["time"].hour == TOUR_START:
            depth[h["time"].date()] = state["hs"]
        new.append((h["time"], step(state, h["temperature"], h["precipitation"], h["snowfraction"])))
    return new, depth


def snow_72h(past, forecast_snow, start):
    since = start - timedelta(hours=72)
    return sum(cm for t, cm in past + forecast_snow if since < t < start)


def rate(new, new_valley, sun, gust, snow_gust=None):
    """Bewertung von 0 bis 10: viel Neuschnee bis ins Tal, viel Sonne und wenig Wind.

    Der Wind zählt je zur Hälfte tagsüber und während des Schneefalls (None: kein Schneefall).
    Gesamtnote ist das geometrische Mittel: Ist ein Teil schlecht, hilft der Rest nur wenig.
    """
    def part(value, scale):
        zero, full = scale
        return 10 * clamp((value - zero) / (full - zero))
    snow = (part(new, RATE_TOP_SNOW) + part(new_valley, RATE_VALLEY_SNOW)) / 2
    wind = part(gust, RATE_GUST)
    if snow_gust is not None:
        wind = (wind + part(snow_gust, RATE_GUST)) / 2
    parts = {"Schnee": snow, "Sonne": part(sun, RATE_SUN), "Wind": wind}
    return {"total": math.prod(parts.values()) ** (1 / 3), **parts}


def snowfall_wind(forecast_snow, hours, day):
    """Böen mal Neuschnee, summiert über einen Kalendertag. Geteilt durch den Neuschnee ergibt das die Böen beim Schneefall."""
    gust = {h["time"]: h["gust"] for h in hours}
    return sum(cm * gust[t] for t, cm in forecast_snow if t.date() == day)


def snow_on_day(forecast_snow, day):
    """Neuschnee an einem Kalendertag, 0 bis 24 Uhr."""
    return sum(cm for t, cm in forecast_snow if t.date() == day)


# --- Daten holen ------------------------------------------------------------

def get(url, name):
    """Lädt eine Datei, bei Verbindungsabbruch bis zu dreimal.

    `name` steht in Fehlermeldungen, damit der Schlüssel nie erscheint.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "skitouren-schnee/1.0"})
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = json.load(e).get("error_message", "")
            except ValueError:
                detail = ""
            raise SystemExit(f"Fehler bei {name}: HTTP {e.code} {detail}") from None
        except (OSError, http.client.HTTPException) as e:
            if attempt == 3:
                raise SystemExit(f"{name} nicht erreichbar: {getattr(e, 'reason', e)}") from None
            time.sleep(2 * attempt)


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


def utc_offset(t):
    """Schweizer Zeit: +2 h von Ende März bis Ende Oktober, sonst +1 h."""
    def last_sunday(month):
        d = datetime(t.year, month, 31, 1)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    return timedelta(hours=2 if last_sunday(3) <= t < last_sunday(10) else 1)


def mch_points():
    text = get(f"{STAC.replace('api/stac/v1/collections/', '')}/ogd-local-forecasting_meta_point.csv",
               "MeteoSchweiz-Prognosepunkte").decode("cp1252")
    return [{"id": f"{r['point_id']};{r['point_type_id']}", "label": r["point_name"],
             "elevation": float(r["point_height_masl"]), "lat": float(r["point_coordinates_wgs84_lat"]),
             "lon": float(r["point_coordinates_wgs84_lon"])} for r in csv.DictReader(io.StringIO(text), delimiter=";")
            if r["point_height_masl"] and r["point_coordinates_wgs84_lat"]]


def nearest_point(place, points):
    """Prognosepunkt mit ähnlicher Höhe: 1 km Distanz zählt wie 40 m Höhe."""
    return min(points, key=lambda q: abs(q["elevation"] - place["elevation"]) + 40 * km(q, place))


def rain_point(place, points):
    """Prognosepunkt für den Niederschlag. Die Nähe zählt mehr als die Höhe: 1 km wie 200 m Höhe."""
    return min(points, key=lambda q: abs(q["elevation"] - place["elevation"]) / 200 + km(q, place))


def spread_day(total, hours):
    """Verteilt die Tagessumme auf die Stunden, dort am meisten, wo Niederschlag am wahrscheinlichsten ist."""
    weights = [h["rain"] + h["rain_high"] for h in hours]
    if not sum(weights):
        weights = [1.0] * len(hours)
    return [total * w / sum(weights) for w in weights]


def sun_points(place, points):
    """Die nächsten Punkte in der Höhe. Ein einzelner kann den ganzen Tag im Bergschatten liegen."""
    return sorted((p for p in points if p["elevation"] >= SUN_MIN_ELEVATION), key=lambda p: km(p, place))[:SUN_POINTS]


def sun_hours(ids, data, day):
    """Sonnenstunden an einem Tag: mittlerer Wert (Median) der Punkte."""
    sums = {i: 0.0 for i in ids}
    for i in ids:
        for text, v in data[i].items():
            t = datetime.strptime(text, "%Y%m%d%H%M")
            if (t + utc_offset(t)).date() == day:
                sums[i] += v.get("sun", 0.0) / 60
    return median(sums.values())


def mch_forecast(ids):
    """Neuste MeteoSchweiz-Prognose für die Punkte.

    Gibt den Lauf, {Punkt: {Zeit in UTC: Werte}} und {Punkt: {Tag in Lokalzeit: Niederschlag in mm}} zurück.
    """
    wanted = {*MCH_PARAMS.values(), MCH_DAY_RAIN}
    today = datetime.now(timezone.utc).date()
    runs = {}
    for day in (today, today - timedelta(days=1)):
        try:
            assets = json.loads(get(f"{STAC}/items/{day:%Y%m%d}-ch", "MeteoSchweiz-Prognose"))["assets"]
        except SystemExit:
            continue        # kurz nach Mitternacht fehlt der heutige Eintrag noch
        for name, asset in assets.items():
            run, param = name.split(".")[2:4]
            runs.setdefault(run, {})[param] = asset["href"]
        if any(wanted <= set(v) for v in runs.values()):
            break
    complete = [k for k, v in runs.items() if wanted <= set(v)]
    if not complete:
        raise SystemExit("Keine vollständige Prognose von MeteoSchweiz gefunden.")
    run = max(complete)
    path = CACHE / f"mch2_{run}.json"
    data, days = json.loads(path.read_text(encoding="utf-8")) if path.exists() else ({}, {})
    if not set(ids) <= set(data):
        data, days = {i: {} for i in ids}, {i: {} for i in ids}

        def read(item):
            key, param = item
            lines = get(runs[run][param], "MeteoSchweiz-Prognose").decode("cp1252").splitlines()
            head = lines[0].split(";")
            a, b, t, v = (head.index(c) for c in ("point_id", "point_type_id", "Date", param))
            return key, [(f"{x[a]};{x[b]}", x[t], float(x[v])) for x in (ln.split(";") for ln in lines[1:])
                         if f"{x[a]};{x[b]}" in data and x[v]]

        with ThreadPoolExecutor(4) as pool:
            for key, rows in pool.map(read, [*MCH_PARAMS.items(), ("day", MCH_DAY_RAIN)]):
                for point, t, value in rows:
                    if key == "day":
                        days[point][t[:8]] = value
                    else:
                        data[point].setdefault(t, {})[key] = value
        CACHE.mkdir(exist_ok=True)
        path.write_text(json.dumps([data, days]), encoding="utf-8")
    return run, data, days


def mch_rain(point, data, days):
    """Niederschlag pro Stunde in Schweizer Zeit, passend zur Tagessumme."""
    by_day = {}
    for text, v in sorted(data[point["id"]].items()):
        if "rain" in v and "rain_high" in v:
            t = datetime.strptime(text, "%Y%m%d%H%M")
            by_day.setdefault((t + utc_offset(t)).date(), []).append({**v, "time": t + utc_offset(t)})
    out = {}
    for day, hours in by_day.items():
        total = days[point["id"]].get(f"{day:%Y%m%d}")
        if total is not None:
            out.update(zip((h["time"] for h in hours), spread_day(total, hours)))
    return out


def mch_hours(place, points, data, days):
    """Stundenwerte in Schweizer Zeit, Temperatur auf die gesuchte Höhe umgerechnet."""
    point, rain, out = nearest_point(place, points), mch_rain(rain_point(place, points), data, days), []
    for text, v in sorted(data[point["id"]].items()):
        t = datetime.strptime(text, "%Y%m%d%H%M")
        local = t + utc_offset(t)
        if len(v) == len(MCH_PARAMS) and local in rain:
            temp = v["temperature"] - LAPSE * (place["elevation"] - point["elevation"])
            out.append({"time": local, "temperature": temp, "snowfraction": snow_share(temp),
                        "precipitation": rain[local], "gust": v["gust"]})
    return out


def red_to_cm(red, highest=400):
    """Rotwert der SLF-Karte in cm: linear von 1 cm bis `highest`, 0 heisst kein Schnee."""
    return 1 + red * (highest - 1) / 255 if red else 0.0


def web_mercator(place):
    r = 6378137.0
    return r * math.radians(place["lon"]), r * math.log(math.tan(math.pi / 4 + math.radians(place["lat"]) / 2))


def past_new_snow_maps():
    """Neuschneekarten des SLF der letzten Tage, je 24 Stunden bis 6 Uhr UTC."""
    today = datetime.now(timezone.utc).date()
    urls = [NEW_SNOW_MAP.format(today - timedelta(days=i)) for i in range(4)]
    with ThreadPoolExecutor(4) as pool:
        maps = pool.map(lambda u: slf_snow_map(u, 100), urls)
    return sorted((m for m in maps if m), key=lambda m: m[1])


def slf_snow_map(url=SNOW_MAP, highest=400):
    """Karte des SLF als Funktion (x, y in EPSG:3857) -> cm, dazu die gültige Zeit in UTC.

    Blau markiert Flächen ohne Schneedecke oder ohne Daten. In unseren Gebieten sind sie schneefrei. Von Juli bis Oktober gibt es keine Karte.
    """
    try:
        from PIL import Image
    except ImportError:
        raise SystemExit("Es fehlt das Paket Pillow. Bitte installieren: pip install pillow") from None
    req = urllib.request.Request(url, headers={"User-Agent": "skitouren-schnee/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            image = Image.open(io.BytesIO(resp.read())).convert("RGB")
            x0, y0, x1, y1 = json.loads(resp.headers["ch.slf.snow-maps.extent"])
            valid = datetime.strptime(resp.headers["ch.slf.snow-maps.valid-at"][:19], "%Y-%m-%dT%H:%M:%S")
    except (urllib.error.URLError, TimeoutError, OSError, TypeError, ValueError) as e:
        if url == SNOW_MAP:
            print(f"Hinweis: SLF-Schneehöhenkarte nicht verfügbar ({e}), Talabfahrt ohne Angabe.", file=sys.stderr)
        return None
    pixels, (w, h) = image.load(), image.size

    def depth(x, y):
        col, row = int((x - x0) / (x1 - x0) * w), int((y1 - y) / (y1 - y0) * h)
        if not (0 <= col < w and 0 <= row < h):
            return None
        return red_to_cm(pixels[col, row][0], highest)

    return depth, valid


def snow_bands(terrain, depth):
    """Mittlere Schneehöhe (Median) pro 100-m-Höhenstufe zwischen Tal und Berg."""
    bands = {}
    for x, y, z in terrain:
        cm = depth(x, y)
        if cm is not None:
            bands.setdefault(z // BAND * BAND, []).append(cm)
    return {z: median(v) for z, v in bands.items() if len(v) >= BAND_POINTS}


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
    """Alle Tage eines Gebiets. Gibt None zurück, wenn Messwerte am Berg fehlen."""
    hs_top, history = src["depth"].get(top["code"]), src["history"][(high or top)["code"]]
    if hs_top is None or not history:
        return None
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    offset = utc_offset(now_utc)
    now = now_utc + offset
    hours = mch_hours(top, src["points"], src["mch"], src["mch_days"])
    sun_ids = [p["id"] for p in sun_points(top, src["points"])]
    valley_hours = mch_hours(valley, src["points"], src["mch"], src["mch_days"])

    blue, humidity, blue_snow, blue_days, predictability = None, {}, [], set(), {}
    if src["blue"]:
        blue = forecast(top, "basic-1h_basic-day", refresh)
        blue_hours = parse_hours(blue)
        humidity = {h["time"]: h["relativehumidity"] for h in blue_hours}
        predictability = dict(zip(blue["data_day"]["time"], blue["data_day"]["predictability"]))

    past = [(datetime.fromisoformat(r["measure_date"][:10]) + timedelta(hours=TOUR_START - 1),
             r.get("HN_1D") or 0.0) for r in src["daily"].get(top["code"], [])]
    # Die SLF-Tageswerte gelten für heute Morgen, der Schneefall seither kommt aus der Prognose
    since = past[-1][0] if past and past[-1][0] > now - timedelta(hours=36) else now
    new_top, depth_top = simulate(hs_top, hours, since)
    if blue:
        blue_snow, blue_depth = simulate(hs_top, blue_hours, since)
        blue_days = set(blue_depth)

    bands = {}      # Höhenstufe -> Schneehöhe pro Tag, ausgehend von der SLF-Karte
    if src["map"]:
        depth, valid = src["map"]
        for z, cm in snow_bands(src["terrain"][name], depth).items():
            share = clamp((z + BAND / 2 - valley["elevation"]) / (top["elevation"] - valley["elevation"]))
            bands[z] = simulate(cm, between(valley_hours, hours, share), valid + offset)[1]

    # Neuschnee im Tal: bis heute aus den SLF-Karten, danach aus der Prognose
    past_valley = [(t + offset, cm(*web_mercator(valley)) or 0.0) for cm, t in src["new_maps"]]
    new_valley, _ = simulate(0.0, valley_hours, past_valley[-1][0] if past_valley else now)

    def dew(h):
        rh = humidity.get(h["time"])
        return dew_point(h["temperature"], rh) if rh is not None else h["temperature"] - DEW_GAP

    source = f"MeteoSchweiz {high['label']}" if high else f"SLF {top['label']}"
    events = [(t + offset, v["temp"], v["dew"], 0.0, 0.0) for t, v in history.items()
              if v["temp"] is not None and v["dew"] is not None and t + offset < now]
    measured_dew = max((e[2] for e in events if e[0] > now - timedelta(hours=72)), default=None)
    events += [(t, -99.0, -99.0, cm, 0.0) for t, cm in past if cm and t < now]
    snow = dict(new_top)
    events += [(h["time"], h["temperature"], dew(h), snow[h["time"]], h["precipitation"] * (1 - h["snowfraction"]))
               for h in hours if h["time"] >= now and h["time"] in snow]
    events += [(t, -99.0, -99.0, cm, 0.0) for t, cm in new_top if t < now]
    events.sort()

    days = []
    for d in sorted(depth_top):
        start = datetime(d.year, d.month, d.day, TOUR_START)
        end = start.replace(hour=TOUR_END)
        tour = [h for h in hours if start <= h["time"] < end]
        if start < now or len(tour) < TOUR_END - TOUR_START:
            continue
        run = run_limit({z: v[d] for z, v in bands.items()}) if bands and all(d in v for v in bands.values()) else None
        new, new_low = snow_72h(past, new_top, start), snow_72h(past_valley, new_valley, start)
        sun = sun_hours(sun_ids, src["mch"], d)
        gust = max(h["gust"] for h in hours if start - timedelta(hours=2) <= h["time"] < end)
        days.append({
            "date": d, "new": new, "new_valley": new_low,
            "day_new": snow_on_day(new_top, d), "day_new_valley": snow_on_day(new_valley, d),
            "snow_wind": snowfall_wind(new_top, hours, d),
            "blue": snow_72h(past, blue_snow, start) if d in blue_days else None,
            "sun": sun, "gust": gust,
            "condition": snow_state(events, start, end)[0], "dew": max(dew(h) for h in tour),
            "hs": depth_top[d], "run": run, "temp": sum(h["temperature"] for h in tour) / len(tour),
            "predictability": predictability.get(d.isoformat())})
    region, danger = region_of(top, src["features"])
    return {"name": name, "region": region, "danger": danger, "top": top, "valley": valley,
            "measured_dew": measured_dew, "dew_source": source, "days": days}


def load(refresh, use_blue):
    if use_blue:
        api_key()    # fehlt der Schlüssel, sofort abbrechen
    codes = sorted({a[2] for a in AREAS.values() if a[2]})
    slf_codes = [a[0] for a in AREAS.values() if not a[2]]
    with ThreadPoolExecutor(8) as pool:
        jobs = {k: pool.submit(get_json, *v) for k, v in {
            "stations": (f"{SLF}/imis/stations", "SLF-Stationen"),
            "daily": (f"{SLF}/imis/daily-snow?period_in_days=7", "SLF-Tageswerte"),
            "plots": (f"{SLF}/study-plot/stations", "SLF-Messfelder"),
            "bulletin": (BULLETIN, "SLF-Lawinenbulletin")}.items()}
        smn_job, points_job, map_job = pool.submit(smn_stations), pool.submit(mch_points), pool.submit(slf_snow_map)
        new_maps_job = pool.submit(past_new_snow_maps)
        history = dict(zip(codes, pool.map(smn_history, codes)))
        history.update(zip(slf_codes, pool.map(imis_history, slf_codes)))
        raw = {k: j.result() for k, j in jobs.items()}
        smn, points, snow_map = smn_job.result(), points_job.result(), map_job.result()
        new_maps = new_maps_job.result()

    imis = {s["code"]: s for s in raw["stations"]}
    valleys = {**{s["code"]: s for s in raw["plots"]}, **smn}
    daily = {}
    for r in sorted(raw["daily"], key=lambda r: r["measure_date"]):
        daily.setdefault(r["station_code"], []).append(r)
    places = {n: (imis.get(t), valleys.get(v), smn.get(h)) for n, (t, v, h) in AREAS.items()}
    usable = {n: p for n, p in places.items() if p[0] and p[1] and (p[2] or not AREAS[n][2])}
    ids = sorted({pick(x, points)["id"] for p in usable.values() for x in p[:2] for pick in (nearest_point, rain_point)}
                 | {q["id"] for p in usable.values() for q in sun_points(p[0], points)})
    _, mch, mch_days = mch_forecast(ids)
    src = {"daily": daily, "history": history, "points": points, "mch": mch, "mch_days": mch_days, "map": snow_map, "new_maps": new_maps, "blue": use_blue,
           "depth": {c: rows[-1]["HS"] for c, rows in daily.items() if rows[-1].get("HS") is not None},
           "terrain": json.loads((HERE / "gelaende.json").read_text(encoding="utf-8")),
           "features": raw["bulletin"]["features"]}
    with ThreadPoolExecutor(4) as pool:
        areas = [a for a in pool.map(lambda i: build_area(i[0], *i[1], src, refresh), usable.items()) if a and a["days"]]
    return areas, [n for n in AREAS if n not in {a["name"] for a in areas}]


# --- Ausgabe ------------------------------------------------------------------

def label(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day}.{d.month}."


def ranking(areas, target):
    """Meister Neuschnee zuerst, bei Gleichstand mehr Sonne."""
    rows = [(a, d) for a in areas for d in a["days"] if d["date"] == target]
    return sorted(rows, key=lambda r: (-round(r[1]["new"]), -r[1]["sun"]))


def period_rating(areas, dates):
    """Eine Bewertung pro Gebiet über alle `dates`, beste zuerst."""
    out = []
    for a in areas:
        days = [d for d in a["days"] if d["date"] in dates]
        if len(days) < len(dates):
            continue
        total = {k: sum(d[k] for d in days) for k in ("day_new", "day_new_valley", "sun", "snow_wind")}
        snow_gust = total["snow_wind"] / total["day_new"] if total["day_new"] >= 1 else None
        gust = sum(d["gust"] for d in days) / len(days)
        out.append({"area": a, "gust": gust, "snow_gust": snow_gust, "gust_max": max(d["gust"] for d in days), **total,
                    "rating": rate(total["day_new"], total["day_new_valley"], total["sun"], gust, snow_gust)})
    return sorted(out, key=lambda x: (-round(x["rating"]["total"], 1), -x["day_new"]))


def period_label(dates):
    return f"{label(dates[0])} bis {label(dates[-1])}"


def gust_text(gust):
    return "–" if gust is None else f"{gust:.0f}"


def print_rating(rated, dates):
    print(f"\nBewertung {period_label(dates)} (0 bis 10)\n")
    print(f"{'Gebiet':<16}{'Note':>5} {'Neuschnee Berg/Tal':>20} {'Sonne':>8}  {'Böen Tag/Schneefall':<21}Lawinen HEUTE")
    for x in rated:
        print(f"{x['area']['name']:<16}{x['rating']['total']:>5.1f} {x['day_new']:>12.0f}/{x['day_new_valley']:<3.0f} cm "
              f"{x['sun']:>6.0f} h  {x['gust']:>3.0f}/{gust_text(x['snow_gust']):<3} km/h         {danger_text(x['area']['danger'])}")


def reliability_note(rows):
    if all(d["blue"] is None for _, d in rows):
        return ("Für diesen Tag gibt es keinen Vergleich mit meteoblue. Prognosen über mehr als 5 Tage "
                "sind nur ein grober Trend. 2 bis 3 Tage vorher nochmals prüfen.")
    split = [a["name"] for a, d in rows if d["blue"] is not None and not same_view(d["new"], d["blue"])]
    low = median([d["predictability"] for _, d in rows if d["predictability"] is not None] or [100])
    if len(split) > len(rows) / 3 or low < 30:
        return (f"Unsicher: In {len(split)} von {len(rows)} Gebieten sind sich MeteoSchweiz und meteoblue beim "
                "Neuschnee nicht einig. 2 bis 3 Tage vorher nochmals prüfen.")
    return ""


def degrees(x):
    return f"{round(x) + 0:d}"      # ohne «-0»


def danger_text(level):
    return f"{level[0]} {level[1]}" if level else "keine Angabe"


def run_text(d):
    """Urteil und Erklärung zur Talabfahrt."""
    if d["run"] is None:
        return "keine Angabe", ""
    verdict, limit = d["run"]
    if limit is None:
        return "nein", "auch oben zu wenig"
    if verdict == "ja":
        return "ja", "bis ins Tal"
    return verdict, f"dünn unter {limit} m" if verdict == "knapp" else f"bis ca. {limit} m"


def compare_text(d):
    """Vergleich mit meteoblue: Urteil und Neuschnee."""
    if d["blue"] is None:
        return "", ""
    return ("einig" if same_view(d["new"], d["blue"]) else "uneinig"), f"{d['blue']:.0f} cm"


def print_table(rows, target, top):
    print(f"\nSchneeverhältnisse am {label(target)}{target.year}, meister Neuschnee zuerst\n")
    print(f"{'Gebiet':<16}{'Berg/Tal':>12} {'Neu Berg/Tal':>13} {'Sonne':>6}  {'Böen':<13}{'Taupunkt':>8}  "
          f"{'Schneezustand':<24}{'Abfahrt ins Tal':<25}{'meteoblue':<15}  Lawinen HEUTE")
    for a, d in rows[:top]:
        gust = f"{'⚑' * wind_flags(d['gust']):<3} {d['gust']:.0f} km/h"
        heights = f"{a['top']['elevation']:.0f}/{a['valley']['elevation']:.0f}"
        print(f"{a['name']:<16}{heights:>12} {d['new']:>6.0f}/{d['new_valley']:<3.0f}cm {d['sun']:>4.1f} h  {gust:<13}"
              f"{degrees(d['dew']):>7}°  {d['condition']:<24}{', '.join(filter(None, run_text(d))):<25}"
              f"{' '.join(compare_text(d)):<15}  "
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


def write_report(areas, rows, target, rated, period, path):
    e = html.escape
    dates = sorted({d["date"] for a in areas for d in a["days"]})
    lines = []
    compared = any(d["blue"] is not None for _, d in rows)
    for a, d in rows:
        warn = "<small>⚠ viel Neuschnee</small>" if d["new"] >= NEW_SNOW_WARNING else ""
        run, detail = run_text(d)
        view, blue = compare_text(d)
        seen = f"{degrees(a['measured_dew'])} °C" if a["measured_dew"] is not None else "keine Messung"
        seen = f'<span title="{e(a["dew_source"])}">{seen}</span>'
        lines.append(
            f"<tr><td><b>{e(a['name'])}</b><small>Berg {a['top']['elevation']:.0f} m, "
            f"Tal {a['valley']['elevation']:.0f} m</small></td>"
            f"<td>{e(danger_text(a['danger']))}{warn}</td>"
            f"<td><span class='big'>{d['new']:.0f} cm</span><small>im Tal {d['new_valley']:.0f} cm</small></td>"
            f"<td><span class='big'>{d['sun']:.1f} h</span></td>"
            f"<td>{flag_svg(d['gust'])}{d['gust']:.0f} km/h<small>{degrees(d['temp'])} °C</small></td>"
            f"<td><b>{e(d['condition'])}</b><small>Taupunkt {degrees(d['dew'])} °C</small><small>zuletzt max. {seen}</small></td>"
            f"<td><b>{run}</b><small>{e(detail)}</small></td>"
            + (f"<td>{f'<b>{view}</b><small>{blue}</small>' if view else '–'}</td>" if compared else "") + "</tr>")
    best = "".join(
        f"<tr><td><b>{e(x['area']['name'])}</b></td><td><span class='big'>{x['rating']['total']:.1f}</span></td>"
        f"<td>{e(danger_text(x['area']['danger']))}</td>"
        f"<td><b>{x['day_new']:.0f} cm</b><small>im Tal {x['day_new_valley']:.0f} cm</small></td><td><b>{x['sun']:.0f} h</b></td>"
        f"<td>{flag_svg(x['gust'])}{x['gust']:.0f} km/h<small>beim Schneefall {gust_text(x['snow_gust'])} km/h, stärkste {x['gust_max']:.0f} km/h</small></td>"
        f"<td><small>Schnee {x['rating']['Schnee']:.0f}, Sonne {x['rating']['Sonne']:.0f}, Wind {x['rating']['Wind']:.0f}</small></td></tr>"
        for x in rated)
    grid = []
    for a, _ in rows:
        by = {d["date"]: d for d in a["days"]}
        cells = ""
        for day in dates:
            d = by.get(day)
            if not d:
                cells += "<td></td>"
                continue
            bg, ink = heat(d["day_new"])
            tip = (f"{a['name']}, {label(day)}: {d['day_new']:.0f} cm Neuschnee an diesem Tag, {d['sun']:.1f} h Sonne, "
                   f"Böen {d['gust']:.0f} km/h, {d['condition']}, Talabfahrt {' '.join(run_text(d))}")
            cells += (f'<td class="cell{" sel" if day == target else ""}" title="{e(tip)}" '
                      f'style="background:{bg};color:{ink}"><b>{d["day_new"]:.0f} cm</b>'
                      f'<small>{flag_svg(d["gust"])}☀ {d["sun"]:.0f} h</small></td>')
        grid.append(f"<tr><td>{e(a['name'])}</td>{cells}</tr>")
    note = reliability_note(rows)
    mch = ", ".join(sorted(a["name"] for a in areas if a["dew_source"].startswith("MeteoSchweiz")))
    path.write_text(f"""<!DOCTYPE html><html lang="de-CH"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Schneeverhältnisse Skitouren</title>
<style>{CSS}</style>
<h1>Schneeverhältnisse für Skitouren</h1>
<p class="sub">Berechnet am {datetime.now():%d.%m.%Y}</p>
<p class="note"><b>Die Tabelle beschreibt den Schnee, nicht die Sicherheit.</b> Die Lawinenstufe gilt für heute,
nicht für die kommenden Tage. Neuschnee und Wind können sie stark erhöhen. Vor jeder Tour das aktuelle
<a href="https://www.slf.ch/de/lawinenbulletin-und-schneesituation/">Lawinenbulletin</a> lesen.</p>
<h2>Bewertung {period_label(period)}</h2><p class="sub">Neuschnee und Sonne über {len(period)} Tage summiert, Böen tagsüber (6 bis 15 Uhr) im Mittel. Ohne Lawinengefahr.</p>
<div class="scroll"><table class="list"><tr><th>Gebiet</th><th>Note</th><th>Lawinen heute</th><th>Neuschnee</th><th>Sonne</th><th>Böen am Berg</th><th>Punkte</th></tr>{best}</table></div>
<h2>Details für {label(target)}{target.year}</h2><p class="sub">Sortiert nach Neuschnee der letzten 3 Tage vor der Tour.</p>
{f'<p class="note">{e(note)}</p>' if note else ""}
<div class="scroll"><table class="list"><tr><th>Gebiet</th><th>Lawinen heute</th><th>Neuschnee<br>3 Tage</th><th>Sonne</th><th>Böen am Berg</th>
<th>Schneezustand am Berg</th><th>Abfahrt ins Tal</th>{"<th>meteoblue</th>" if compared else ""}</tr>{''.join(lines)}</table></div>
<p class="sub">Windfahnen: {flag_svg(30)}20 bis 40 km/h &nbsp; {flag_svg(60)}40 bis 80 km/h &nbsp; {flag_svg(90)}über 80 km/h</p>
<h2>Wochenverlauf</h2><p class="sub">Neuschnee am jeweiligen Tag (0 bis 24 Uhr), nicht aufsummiert. Je dunkler, desto mehr. Umrandet ist der gewählte Tag.</p>
<div class="scroll"><table class="heat"><tr><th>Gebiet</th>{''.join(f'<th>{label(d)}</th>' for d in dates)}</tr>{''.join(grid)}</table></div>
<h2>So sind die Angaben zu lesen</h2><ul>
<li><b>Bewertung (0 bis 10):</b> Gut ist viel Neuschnee bis ins Tal, viel Sonne und wenig Wind über {len(period)} Tage. Volle Punkte gibt es ab
{RATE_TOP_SNOW[1]} cm am Berg und {RATE_VALLEY_SNOW[1]} cm im Tal, ab {RATE_SUN[1]} h Sonne und bei Böen bis {RATE_GUST[1]} km/h. Beim Wind zählen je zur Hälfte
die stärksten Böen tagsüber und die Böen während des Schneefalls am Berg, weil Wind den Neuschnee verfrachtet. Keine
Punkte gibt es ohne Schnee, ohne Sonne oder ab {RATE_GUST[0]} km/h. Ist ein Teil schlecht, sinkt die Note stark. Ob die Sonne vor oder nach dem
Schnee kommt, zeigt der Wochenverlauf. <b>Die Lawinengefahr ist nicht enthalten:</b> Bei viel Neuschnee ist sie oft erhöht, trotz guter Note.</li>
<li><b>Schneezustand:</b> Erreicht der Taupunkt 0 °C oder regnet es, wird der Schnee nass und danach hart. Er gilt erst nach
{FRESH_COVER:.0f} cm Neuschnee wieder als pulvrig. Ab {WARM:.0f} °C Lufttemperatur bleibt Pulver nur schattseitig. Bis heute zählen Messwerte
von MeteoSchweiz, wo eine Station auf ähnlicher Höhe steht ({e(mch)}). In den übrigen Gebieten misst die SLF-Station am Berg. Danach zählt die Prognose. «Zuletzt» meint die letzten 72 Stunden.</li>
<li><b>Sonne:</b> Mittlerer Wert der {SUN_POINTS} nächsten Prognosepunkte über {SUN_MIN_ELEVATION} m, weil ein einzelner Punkt im Bergschatten liegen kann.</li>
<li><b>Abfahrt ins Tal:</b> Grundlage ist die Schneehöhenkarte des SLF (250 m), gemittelt pro 100 Höhenmeter zwischen Berg und Tal
und mit der Prognose bis zum Tourentag fortgeschrieben. «bis ca. 1500 m» heisst: Darunter liegt im Mittel zu wenig Schnee. Schattenhänge
haben oft mehr, Sonnenhänge weniger. Im Val d'Hérens ist das Tal Arolla, bei Olivone Campo Blenio.</li>
<li><b>meteoblue:</b> Neuschnee nach der zweiten Prognose. «einig» heisst, der Unterschied beträgt höchstens 5 cm oder 35 %.</li></ul>
<p class="sub">Quellen: MeteoSchweiz (Prognose und Messwerte), meteoblue (Vergleich), <a href="https://www.slf.ch">WSL-Institut für Schnee- und Lawinenforschung SLF</a>
(Messwerte und Bulletin, CC BY 4.0; Schneehöhenkarte), swisstopo (Höhenmodell). Die Werte gelten für die Messstationen, nicht für das ganze Gebiet.</p></html>""", encoding="utf-8")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Schneeverhältnisse für Skitouren")
    p.add_argument("--datum", type=date.fromisoformat, help="Tourentag JJJJ-MM-TT (Standard: in 7 Tagen)")
    p.add_argument("--ab", type=date.fromisoformat, help=f"erster Tag der Bewertung über {RATE_DAYS} Tage (Standard: nächster Tourentag)")
    p.add_argument("--top", type=int, default=len(AREAS), help="Anzahl Gebiete in der Tabelle")
    p.add_argument("--neu", action="store_true", help="meteoblue neu abrufen (braucht Credits)")
    p.add_argument("--ohne-meteoblue", action="store_true", help="nur MeteoSchweiz, braucht keinen Schlüssel")
    args = p.parse_args()
    areas, skipped = load(args.neu, not args.ohne_meteoblue)
    dates = sorted({d["date"] for a in areas for d in a["days"]})
    if not dates:
        raise SystemExit("Die Prognose enthält keinen vollständigen Tourentag.")
    target = args.datum or min(dates[-1], date.today() + timedelta(days=7))
    if target not in dates:
        raise SystemExit(f"Kein Resultat für {target}. Möglich: {dates[0]} bis {dates[-1]}.")
    period = [d for d in dates if d >= (args.ab or dates[0])][:RATE_DAYS]
    if len(period) < RATE_DAYS:
        raise SystemExit(f"--ab ist zu spät, die Prognose reicht nur bis {dates[-1]}.")
    rated = period_rating(areas, period)
    print_rating(rated, period)
    rows = ranking(areas, target)
    print_table(rows, target, args.top)
    if skipped:
        print("Wegen fehlender Daten ausgelassen:", ", ".join(skipped))
    out = HERE / "bericht.html"
    write_report(areas, rows, target, rated, period, out)
    print(f"Bericht: {out}")


if __name__ == "__main__":
    main()

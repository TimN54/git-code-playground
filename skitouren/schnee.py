#!/usr/bin/env python3
"""Schneeverhältnisse für Skitouren, bis 6 Tage im Voraus.

Quellen: meteoblue (Prognose) und SLF (Schneehöhe, Neuschnee, Lawinenbulletin).
Das Resultat bewertet die Schneequalität, NICHT die Sicherheit einer Tour.
"""
import argparse
import html
import json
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
SLF = "https://measurement-api.slf.ch/public/api/imis"
BULLETIN = "https://aws.slf.ch/api/bulletin/caaml/de/geojson"

# Eine IMIS-Schneestation pro Gebiet. Mehr Stationen kosten mehr meteoblue-Credits.
STATIONS = [
    "CHA2", "FNH2", "FOU2", "ARO2", "ANV2", "GAN2", "BOR2", "OBW3", "OBM2", "ADE2",
    "SCH2", "GAD2", "SCB2", "MEI2", "SCA3", "MUT2", "AMD2", "TAM2", "BED4", "CAM2",
    "LUK2", "HTR2", "JUL2", "LAG2", "KLO2", "DAV3", "VIN2", "OFE2",
]

# Annahmen des Modells (einfache Faustregeln, nicht an Messdaten geeicht)
SETTLE_PER_HOUR = 0.993      # Pulver setzt sich: rund 15 % pro Tag
WARM_LOSS = 0.4              # cm Pulver pro Stunde und Grad über 0 °C
RAIN_LOSS = 2.0              # cm Pulver pro mm Regen
WIND_LIMIT = 8.0             # m/s, ab hier wird Pulver verfrachtet
WIND_LOSS_PER_HOUR = 0.97
MELT_BASE = 0.055            # cm Schneehöhe pro Stunde und Grad über 0 °C
POWDER_FULL = 25.0           # cm Pulver für die volle Punktzahl
BASE_MIN, BASE_FULL = 40.0, 120.0
WEIGHTS = {"powder": 0.45, "base": 0.30, "weather": 0.25}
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


def step(state, temp, wind, precip=0.0, snowfraction=0.0):
    """Eine Stunde weiterrechnen. Gibt den Neuschnee in cm zurück."""
    new = precip * snowfraction * snow_cm_per_mm(temp)
    rain = precip * (1 - snowfraction)
    settled = state["powder"] * (1 - SETTLE_PER_HOUR)
    powder = state["powder"] - settled - WARM_LOSS * max(0.0, temp) - RAIN_LOSS * rain
    if wind > WIND_LIMIT:
        powder *= WIND_LOSS_PER_HOUR
    state["powder"] = max(0.0, powder) + new
    state["hs"] = max(0.0, state["hs"] + new - 0.5 * settled - MELT_BASE * max(0.0, temp))
    return new


def sky(pictocode):
    """Sicht und Sonne aus dem stündlichen meteoblue-Piktogramm (1 bis 35)."""
    if pictocode <= 15:
        return 1.0
    if pictocode <= 18:      # Nebel
        return 0.0
    if pictocode <= 21:      # meist bewölkt
        return 0.5
    return 0.2               # bedeckt oder Niederschlag


def day_weather(hours):
    n = len(hours)
    precip = sum(h["precipitation"] for h in hours)
    wind = sum(h["windspeed"] for h in hours) / n
    felt = min(h["felttemperature"] for h in hours)
    light = sum(sky(h["pictocode"]) for h in hours) / n
    score = 0.5 * light + 0.3 * (1 - clamp((wind - 4) / 8)) + 0.2 * (1 - clamp(precip / 5))
    return score * (1 - 0.3 * clamp((-15 - felt) / 10))


def score(powder, hs, weather):
    parts = {"powder": clamp(powder / POWDER_FULL),
             "base": clamp((hs - BASE_MIN) / (BASE_FULL - BASE_MIN)),
             "weather": weather}
    total = sum(WEIGHTS[k] * v for k, v in parts.items())
    return round(100 * total * clamp(hs / 60))    # wenig Unterlage drückt alles


def initial_state(daily, measured):
    """Ausgangslage aus SLF-Tageswerten und den Messungen der letzten 24 h."""
    state = {"powder": 0.0, "hs": 0.0}
    for row in daily:
        state["powder"] = state["powder"] * SETTLE_PER_HOUR ** 24 + (row.get("HN_1D") or 0.0)
    hs = [r["HS"] for r in measured if r.get("HS") is not None]
    hs += [r["HS"] for r in daily[-1:] if r.get("HS") is not None] if not hs else []
    if not hs:
        return None
    for r in measured:       # Halbstundenwerte: nur Wärme und Wind, Setzung ist oben drin
        state["powder"] -= 0.5 * WARM_LOSS * max(0.0, r.get("TA_30MIN_MEAN") or 0.0)
        if (r.get("VW_30MIN_MEAN") or 0.0) > WIND_LIMIT:
            state["powder"] *= WIND_LOSS_PER_HOUR ** 0.5
        state["powder"] = max(0.0, state["powder"])
    state["hs"] = hs[-1]
    return state


def simulate(state, daily, hours, now, predictability):
    """Bewertung für jeden Tag, für den alle Tourenstunden vorliegen."""
    state = dict(state)
    log = [(datetime.fromisoformat(r["measure_date"][:10]), r.get("HN_1D") or 0.0) for r in daily]
    days = []
    for h in hours:
        t = h["time"]
        if t.hour == TOUR_START and t >= now:
            tour = [x for x in hours if x["time"].date() == t.date()
                    and TOUR_START <= x["time"].hour < TOUR_END]
            if len(tour) == TOUR_END - TOUR_START:
                days.append({
                    "date": t.date(), "powder": state["powder"], "hs": state["hs"],
                    "new72": sum(cm for when, cm in log if when > t - timedelta(hours=72)),
                    "temp": sum(x["temperature"] for x in tour) / len(tour),
                    "wind": 3.6 * sum(x["windspeed"] for x in tour) / len(tour),
                    "precip": sum(x["precipitation"] for x in tour),
                    "predictability": predictability.get(t.date()),
                    "score": score(state["powder"], state["hs"], day_weather(tour)),
                })
        if t >= now:
            log.append((t, step(state, h["temperature"], h["windspeed"],
                                h["precipitation"], h["snowfraction"])))
    return days


# --- Daten holen ------------------------------------------------------------

def get_json(url, name):
    """Lädt JSON. `name` steht in Fehlermeldungen, damit der Schlüssel nie erscheint."""
    req = urllib.request.Request(url, headers={"User-Agent": "skitouren-schnee/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("error_message", "")
        except ValueError:
            detail = ""
        raise SystemExit(f"Fehler bei {name}: HTTP {e.code} {detail}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise SystemExit(f"{name} nicht erreichbar: {getattr(e, 'reason', e)}") from None


def api_key():
    key = os.environ.get("METEOBLUE_API_KEY", "").strip()
    path = HERE / "api_key.txt"
    if not key and path.exists():
        key = path.read_text(encoding="utf-8-sig").strip()
    if not key:
        raise SystemExit(f"Kein meteoblue-Schlüssel. Bitte in {path} speichern "
                         "oder als METEOBLUE_API_KEY setzen.")
    return key


def forecast(station, refresh):
    """Prognose pro Station, höchstens einmal pro Kalendertag abgerufen."""
    path = CACHE / f"{date.today()}_{station['code']}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    query = urllib.parse.urlencode({
        "lat": round(station["lat"], 4), "lon": round(station["lon"], 4),
        "asl": round(station["elevation"]), "tz": "Europe/Zurich", "apikey": api_key()})
    data = get_json(f"https://my.meteoblue.com/packages/basic-1h_basic-day?{query}", "meteoblue")
    CACHE.mkdir(exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def parse_forecast(data):
    d = data["data_1h"]
    keys = ("temperature", "windspeed", "precipitation", "snowfraction", "felttemperature", "pictocode")
    hours = [{"time": datetime.fromisoformat(t), **{k: d[k][i] for k in keys}}
             for i, t in enumerate(d["time"]) if all(d[k][i] is not None for k in keys)]
    day = data["data_day"]
    return hours, {date.fromisoformat(t): p for t, p in zip(day["time"], day["predictability"])}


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


def load(refresh):
    stations = {s["code"]: s for s in get_json(f"{SLF}/stations", "SLF-Stationen")}
    daily, measured = {}, {}
    for r in get_json(f"{SLF}/daily-snow?period_in_days=7", "SLF-Tageswerte"):
        daily.setdefault(r["station_code"], []).append(r)
    for r in get_json(f"{SLF}/measurements", "SLF-Messwerte"):
        measured.setdefault(r["station_code"], []).append(r)
    features = get_json(BULLETIN, "SLF-Lawinenbulletin")["features"]

    chosen, skipped = [], []
    for code in STATIONS:
        rows = sorted(daily.get(code, []), key=lambda r: r["measure_date"])
        meas = sorted(measured.get(code, []), key=lambda r: r["measure_date"])
        state = initial_state(rows, meas) if code in stations else None
        if state is None:
            skipped.append(code)
        else:
            chosen.append((stations[code], rows, state))
    if not chosen:
        raise SystemExit("Keine Station mit aktueller Schneehöhe gefunden.")
    api_key()    # fehlt der Schlüssel, hier abbrechen statt in jedem Thread
    with ThreadPoolExecutor(4) as pool:
        forecasts = list(pool.map(lambda c: forecast(c[0], refresh), chosen))

    areas = []
    for (st, rows, state), data in zip(chosen, forecasts):
        hours, pred = parse_forecast(data)
        offset = timedelta(hours=data["metadata"]["utc_timeoffset"])
        now = datetime.now(timezone.utc).replace(tzinfo=None) + offset
        region, danger = region_of(st, features)
        areas.append({"code": st["code"], "station": st["label"], "canton": st["canton_code"],
                      "elevation": round(st["elevation"]), "region": region or st["label"],
                      "danger": danger, "hs_now": state["hs"],
                      "days": simulate(state, rows, hours, now, pred)})
    return areas, skipped


# --- Ausgabe ------------------------------------------------------------------

def label(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day}.{d.month}."


def ranking(areas, target):
    rows = [(a, d) for a in areas for d in a["days"] if d["date"] == target]
    return sorted(rows, key=lambda r: -r[1]["score"])


def reliability_note(rows):
    values = sorted(d["predictability"] for _, d in rows if d["predictability"] is not None)
    if values and values[len(values) // 2] < 30:
        return (f"Sehr unsicher: Die Verlässlichkeit liegt im Mittel bei {values[len(values) // 2]} %. "
                "Die Rangliste ist nur ein grober Trend. 2 bis 3 Tage vorher nochmals prüfen.")
    return ""


def danger_text(level):
    return f"{level[0]} {level[1]}" if level else "keine Angabe"


def print_table(rows, target, top):
    print(f"\nBeste Schneeverhältnisse am {label(target)}{target.year}\n")
    print(f"{'':>3} {'Punkte':>6}  {'Gebiet':<34}{'Höhe':>6} {'Pulver':>7} {'Schnee':>7} "
          f"{'Temp':>5} {'Wind':>8} {'Prognose':>9}  Lawinen HEUTE")
    for i, (a, d) in enumerate(rows[:top], 1):
        pred = f"{d['predictability']} %" if d["predictability"] is not None else "?"
        flag = "  ! viel Neuschnee" if d["new72"] >= NEW_SNOW_WARNING else ""
        print(f"{i:>3} {d['score']:>6}  {(a['region'] + ' ' + a['canton'])[:33]:<34}"
              f"{a['elevation']:>5}m {d['powder']:>4.0f} cm {d['hs']:>4.0f} cm {d['temp']:>4.0f}° "
              f"{d['wind']:>3.0f} km/h {pred:>9}  {danger_text(a['danger'])}{flag}")
    if reliability_note(rows):
        print("\n" + reliability_note(rows))
    print("\n«Prognose» = Verlässlichkeit laut meteoblue. Die Punkte bewerten den Schnee, nicht die"
          "\nSicherheit. Vor jeder Tour das aktuelle Bulletin lesen: https://www.slf.ch")


CSS = """
:root{color-scheme:light;--bg:#fff;--ink:#191919;--ink2:#666;--line:#e4e4e4;--warn:#fbb315}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#191919;--ink:#efefef;--ink2:#9c9c9c;--line:#383838}}
body{background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif;margin:0 auto;max-width:1080px;padding:24px 16px}
h1{font-size:26px;line-height:1.2;margin:0 0 4px}h2{font-size:18px;margin:32px 0 8px}
p{max-width:72ch}.sub{color:var(--ink2);margin:0}
.note{border-left:4px solid var(--warn);padding:4px 12px;margin:20px 0}
.scroll{overflow-x:auto}table{border-collapse:separate;border-spacing:2px;width:100%;font-variant-numeric:tabular-nums}
th{color:var(--ink2);font-weight:500;font-size:13px;text-align:right;padding:4px 8px;white-space:nowrap}
td{text-align:right;padding:6px 8px;white-space:nowrap}th:first-child,td:first-child{text-align:left}
.list td{border-bottom:1px solid var(--line)}small{color:var(--ink2);display:block}
.cell{text-align:center;border-radius:4px;min-width:44px}.cell.sel{outline:2px solid var(--ink);outline-offset:-2px}
.heat th{text-align:center}.heat th:first-child{text-align:left}
"""
RAMP = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]


def heat(value):
    i = min(len(RAMP) - 1, value * len(RAMP) // 100)
    return RAMP[i], "#191919" if i < 4 else "#ffffff"


def write_report(areas, rows, target, path):
    e = html.escape
    dates = sorted({d["date"] for a in areas for d in a["days"]})
    lines = []
    for a, d in rows[:10]:
        pred = f"{d['predictability']} %" if d["predictability"] is not None else "?"
        flag = "<small>⚠ viel Neuschnee</small>" if d["new72"] >= NEW_SNOW_WARNING else ""
        lines.append(
            f"<tr><td><b>{e(a['region'])}</b> {e(a['canton'])}<small>{e(a['station'])}, "
            f"{a['elevation']} m</small></td><td><b>{d['score']}</b></td><td>{d['powder']:.0f} cm</td>"
            f"<td>{d['hs']:.0f} cm</td><td>{d['temp']:.0f} °C</td><td>{d['wind']:.0f} km/h</td>"
            f"<td>{pred}</td><td>{e(danger_text(a['danger']))}{flag}</td></tr>")
    grid = []
    for a, _ in rows:
        by = {d["date"]: d for d in a["days"]}
        cells = ""
        for day in dates:
            d = by.get(day)
            if not d:
                cells += "<td></td>"
                continue
            bg, ink = heat(d["score"])
            tip = (f"{a['region']}, {label(day)}: {d['score']} Punkte, Pulver {d['powder']:.0f} cm, "
                   f"Schneehöhe {d['hs']:.0f} cm, {d['temp']:.0f} °C, Wind {d['wind']:.0f} km/h")
            cells += (f'<td class="cell{" sel" if day == target else ""}" title="{e(tip)}" '
                      f'style="background:{bg};color:{ink}">{d["score"]}</td>')
        grid.append(f"<tr><td>{e(a['region'])} {e(a['canton'])}<small>{e(a['station'])}</small></td>{cells}</tr>")
    path.write_text(f"""<!DOCTYPE html><html lang="de-CH"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Schneeverhältnisse Skitouren</title>
<style>{CSS}</style>
<h1>Beste Schneeverhältnisse am {label(target)}{target.year}</h1>
<p class="sub">Berechnet am {datetime.now():%d.%m.%Y}. Punkte von 0 bis 100: Pulver 45 %, Schneehöhe 30 %, Tourenwetter 25 %.</p>
<p class="note"><b>Die Punkte bewerten den Schnee, nicht die Sicherheit.</b> Die Lawinenstufe gilt für heute,
nicht für den Tourentag. Neuschnee und Wind können sie stark erhöhen. Vor jeder Tour das aktuelle
<a href="https://www.slf.ch/de/lawinenbulletin-und-schneesituation/">Lawinenbulletin</a> lesen.</p>
{f'<p class="note">{e(reliability_note(rows))}</p>' if reliability_note(rows) else ""}
<h2>Die 10 besten Gebiete</h2><div class="scroll"><table class="list"><tr><th>Gebiet</th><th>Punkte</th><th>Pulver</th>
<th>Schneehöhe</th><th>Temperatur</th><th>Wind</th><th>Verlässlichkeit</th><th>Lawinen heute</th></tr>{''.join(lines)}</table></div>
<h2>Alle Gebiete im Wochenverlauf</h2><p class="sub">Je dunkler, desto besser. Umrandet ist der gewählte Tag.</p>
<div class="scroll"><table class="heat"><tr><th>Gebiet</th>{''.join(f'<th>{label(d)}</th>' for d in dates)}</tr>{''.join(grid)}</table></div>
<p class="sub">Quellen: meteoblue (Prognose), WSL-Institut für Schnee- und Lawinenforschung SLF (Messwerte und Bulletin, CC BY 4.0).
Die Werte gelten für die jeweilige Messstation, nicht für das ganze Gebiet.</p></html>""", encoding="utf-8")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Beste Schneeverhältnisse für Skitouren")
    p.add_argument("--datum", type=date.fromisoformat, help="Tourentag JJJJ-MM-TT (Standard: letzter Prognosetag)")
    p.add_argument("--top", type=int, default=10, help="Anzahl Gebiete in der Tabelle")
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
        print("Ohne aktuelle Schneehöhe ausgelassen:", ", ".join(skipped))
    out = HERE / "bericht.html"
    write_report(areas, rows, target, out)
    print(f"Bericht: {out}")


if __name__ == "__main__":
    main()

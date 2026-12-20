#!/usr/bin/env python3
"""Lokale Kopie der Abstimmungsdatenbank des Parlaments (ws.parlament.ch, OData).

Befehle (Details mit --help):
  sessionen                  Sessionen einer Legislatur auflisten
  sync --session 5216        Abstimmungen einer Session laden bzw. ergänzen
  sync --aktuell             letzte begonnene Session laden bzw. ergänzen
  sync --legislatur 52       alle Sessionen einer Legislatur laden
  sync --geschaeft 26.023    Abstimmungen zu einem Geschäft laden
  fraktion 26.023            Stimmverhalten der GLP-Fraktion als Excel ausgeben

Nur Python-Standardbibliothek, für den Excel-Export zusätzlich openpyxl.
"""
import argparse
import collections
import datetime as dt
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = "https://ws.parlament.ch/odata.svc/"
TZ = ZoneInfo("Europe/Zurich")
DEFAULT_DB = Path(__file__).with_name("parlament.sqlite")
PARALLEL = 8

VOTE_FIELDS = ("ID,IdSession,SessionName,BusinessNumber,BusinessShortNumber,BusinessTitle,"
               "BillNumber,BillTitle,Subject,MeaningYes,MeaningNo,VoteEnd")
VOTING_FIELDS = ("IdVote,PersonNumber,FirstName,LastName,Canton,ParlGroupCode,"
                 "ParlGroupName,Decision,DecisionText")

SCHEMA = """
CREATE TABLE IF NOT EXISTS vote (
    id INTEGER PRIMARY KEY,
    session_id INTEGER, session_name TEXT,
    business_number INTEGER, business_short TEXT, business_title TEXT,
    bill_number INTEGER, bill_title TEXT,
    subject TEXT, meaning_yes TEXT, meaning_no TEXT,
    vote_end TEXT,
    votings_loaded INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_vote_business ON vote(business_short);
CREATE INDEX IF NOT EXISTS ix_vote_session ON vote(session_id);
CREATE TABLE IF NOT EXISTS voting (
    vote_id INTEGER, person_number INTEGER,
    first_name TEXT, last_name TEXT, canton TEXT,
    parl_group_code TEXT, parl_group_name TEXT,
    decision INTEGER, decision_text TEXT,
    PRIMARY KEY (vote_id, person_number)
);
CREATE INDEX IF NOT EXISTS ix_voting_group ON voting(parl_group_code, vote_id);
CREATE TABLE IF NOT EXISTS session (
    id INTEGER PRIMARY KEY, name TEXT, start_date TEXT, end_date TEXT,
    legislature INTEGER, synced_at TEXT
);
"""

JA, NEIN, ENTHALTUNG = 1, 2, 3

# Kurznamen und Reihenfolge der Fraktionen im Export; unbekannte Codes kommen ans Ende.
FRAKTIONEN = {"V": "SVP", "S": "SP", "M-E": "Mitte", "RL": "FDP", "G": "Grüne", "GL": "GLP",
              "FRAKTIONSLOS": "Fraktionslos"}


# --------------------------------------------------------------------------- Schnittstelle

def odata(entity, filter_, select=None, top=1000, skip=0, orderby=None):
    """Eine Seite aus der OData-Schnittstelle holen, mit Wiederholung bei Fehlern."""
    params = {"$filter": filter_, "$format": "json", "$top": str(top)}
    if skip:
        params["$skip"] = str(skip)
    if select:
        params["$select"] = select
    if orderby:
        params["$orderby"] = orderby
    url = BASE + entity + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote, safe="',")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                d = json.load(r)["d"]
            return d["results"] if isinstance(d, dict) else d
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == 3:
                raise RuntimeError(f"Abfrage fehlgeschlagen: {url}\n{e}") from e
            time.sleep(2 ** attempt * 2)


def odata_all(entity, filter_, select=None):
    """Alle Seiten holen. Nur für kleine Tabellen (Vote, Session), nicht für Voting."""
    rows, skip = [], 0
    while True:
        page = odata(entity, filter_, select, top=1000, skip=skip)
        rows += page
        if len(page) < 1000:
            return rows
        skip += 1000


def parse_date(value):
    """'/Date(1796680855383)/' in Ortszeit Zürich (ISO-Format) umwandeln."""
    if not value:
        return None
    ms = int(re.search(r"-?\d+", value).group())
    return dt.datetime.fromtimestamp(ms / 1000, TZ).isoformat(timespec="minutes")


# --------------------------------------------------------------------------- Datenbank

def connect(path):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    return con


def store_votes(con, votes):
    con.executemany(
        """INSERT INTO vote (id, session_id, session_name, business_number, business_short,
               business_title, bill_number, bill_title, subject, meaning_yes, meaning_no, vote_end)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET subject=excluded.subject,
               meaning_yes=excluded.meaning_yes, meaning_no=excluded.meaning_no""",
        [(v["ID"], v["IdSession"], v["SessionName"], v["BusinessNumber"], v["BusinessShortNumber"],
          v["BusinessTitle"], v["BillNumber"], v["BillTitle"], v["Subject"], v["MeaningYes"],
          v["MeaningNo"], parse_date(v["VoteEnd"])) for v in votes])
    con.commit()


def fetch_votings(vote_id):
    # Pro Abstimmung abfragen: Filter auf IdVote ist schnell, Filter auf die
    # Geschäftsnummer in der grossen Tabelle Voting dagegen sehr langsam.
    return vote_id, odata("Voting", f"Language eq 'DE' and IdVote eq {vote_id}", VOTING_FIELDS, top=300)


def load_missing_votings(con):
    """Einzelstimmen für alle Abstimmungen holen, die noch keine haben."""
    missing = [r[0] for r in con.execute("SELECT id FROM vote WHERE votings_loaded = 0 ORDER BY id")]
    if not missing:
        print("  Keine neuen Abstimmungen.")
        return
    print(f"  Lade Einzelstimmen für {len(missing)} Abstimmungen ...")
    done = 0
    with ThreadPoolExecutor(PARALLEL) as ex:
        for vote_id, rows in ex.map(fetch_votings, missing):
            con.executemany(
                "INSERT OR REPLACE INTO voting VALUES (?,?,?,?,?,?,?,?,?)",
                [(vote_id, r["PersonNumber"], r["FirstName"], r["LastName"], r["Canton"],
                  r["ParlGroupCode"], r["ParlGroupName"], r["Decision"], r["DecisionText"])
                 for r in rows])
            if rows:  # Abstimmung ohne Einzelstimmen beim nächsten Mal nochmals versuchen
                con.execute("UPDATE vote SET votings_loaded = 1 WHERE id = ?", (vote_id,))
            con.commit()
            done += 1
            if done % 50 == 0:
                print(f"    {done}/{len(missing)}")
    print(f"  Fertig: {len(missing)} Abstimmungen.")


def sync_session(con, session):
    sid = session["ID"]
    print(f"Session {sid} ({session['SessionName']})")
    votes = odata_all("Vote", f"Language eq 'DE' and IdSession eq {sid}", VOTE_FIELDS)
    known = {r[0] for r in con.execute("SELECT id FROM vote WHERE session_id = ?", (sid,))}
    print(f"  {len(votes)} Abstimmungen in der Schnittstelle, davon {len(votes) - len(known & {v['ID'] for v in votes})} neu.")
    store_votes(con, votes)
    load_missing_votings(con)
    con.execute(
        "INSERT OR REPLACE INTO session VALUES (?,?,?,?,?,?)",
        (sid, session["SessionName"], parse_date(session["StartDate"]), parse_date(session["EndDate"]),
         session["LegislativePeriodNumber"], dt.datetime.now(TZ).isoformat(timespec="minutes")))
    con.commit()


def get_sessions(legislature=None):
    f = "Language eq 'DE'"
    if legislature:
        f += f" and LegislativePeriodNumber eq {legislature}"
    sessions = odata_all("Session", f, "ID,SessionName,StartDate,EndDate,LegislativePeriodNumber")
    return sorted(sessions, key=lambda s: s["StartDate"] and int(re.search(r"\d+", s["StartDate"]).group()))


def current_legislature():
    rows = odata("LegislativePeriod", "Language eq 'DE'", "LegislativePeriodNumber,StartDate", top=200)
    return max(r["LegislativePeriodNumber"] for r in rows)


def latest_session():
    now_ms = time.time() * 1000
    started = [s for s in get_sessions(current_legislature())
               if int(re.search(r"\d+", s["StartDate"]).group()) <= now_ms]
    return started[-1]


def sync_business(con, number):
    print(f"Geschäft {number}")
    votes = odata_all("Vote", f"Language eq 'DE' and BusinessShortNumber eq '{number}'", VOTE_FIELDS)
    print(f"  {len(votes)} Abstimmungen in der Schnittstelle.")
    store_votes(con, votes)
    load_missing_votings(con)
    return len(votes)


# --------------------------------------------------------------------------- Auswertung

def group_line(counter):
    """Mehrheitsposition einer Fraktion (Ja, Nein, Enthaltung) aus den Stimmen ableiten."""
    j, n, e = counter[JA], counter[NEIN], counter[ENTHALTUNG]
    if j + n + e == 0:
        return "abwesend"
    best = max(j, n, e)
    winners = [name for name, c in (("Ja", j), ("Nein", n), ("Enthaltung", e)) if c == best]
    return winners[0] if len(winners) == 1 else "gespalten"


def report_rows(con, number, group):
    votes = con.execute(
        """SELECT id, vote_end, bill_title, subject, meaning_yes, meaning_no FROM vote
           WHERE business_short = ? ORDER BY vote_end, id""", (number,)).fetchall()
    codes = [r[0] for r in con.execute(
        """SELECT DISTINCT parl_group_code FROM voting JOIN vote ON vote.id = voting.vote_id
           WHERE business_short = ?""", (number,))]
    order = list(FRAKTIONEN)
    codes.sort(key=lambda c: (order.index(c) if c in order else len(order), c or ""))
    rows, singles, factions = [], [], []
    for vote_id, end, bill, subject, yes, no in votes:
        votings = con.execute(
            "SELECT first_name, last_name, canton, parl_group_code, decision, decision_text "
            "FROM voting WHERE vote_id = ?", (vote_id,)).fetchall()
        total = collections.Counter(v[4] for v in votings)
        mine = [v for v in votings if v[3] == group]
        gc = collections.Counter(v[4] for v in mine)
        line = group_line(gc)
        code = {"Ja": JA, "Nein": NEIN, "Enthaltung": ENTHALTUNG}.get(line)
        dissent = [f"{v[1]} {v[0]} ({v[5]})" for v in mine
                   if v[4] in (JA, NEIN, ENTHALTUNG) and code and v[4] != code]
        if total[JA] > total[NEIN]:
            result = "angenommen (Ja)"
        elif total[NEIN] > total[JA]:
            result = "abgelehnt (Nein)"
        else:
            result = "Stimmengleichheit (Stichentscheid prüfen)"
        won = ("Ja" if line == "Ja" and total[JA] > total[NEIN] else
               "Ja" if line == "Nein" and total[NEIN] > total[JA] else
               "Nein" if line in ("Ja", "Nein") and total[JA] != total[NEIN] else "")
        lines = {}
        frow = [end.replace("T", " ") if end else "", bill or "", (subject or "").replace("\n", " "),
                yes or "", no or "", result, f"{total[JA]}:{total[NEIN]}:{total[ENTHALTUNG]}"]
        for c in codes:
            fc = collections.Counter(v[4] for v in votings if v[3] == c)
            lines[c] = group_line(fc)
            frow += [lines[c], f"{fc[JA]}/{fc[NEIN]}/{fc[ENTHALTUNG]}"]
        factions.append(frow)
        same = ", ".join(FRAKTIONEN.get(c, c) for c in codes
                         if c != group and line in ("Ja", "Nein", "Enthaltung") and lines[c] == line)
        rows.append([
            end.replace("T", " ") if end else "", bill or "", (subject or "").replace("\n", " "),
            yes or "", no or "", line, gc[JA], gc[NEIN], gc[ENTHALTUNG],
            len(mine) - gc[JA] - gc[NEIN] - gc[ENTHALTUNG],
            total[JA], total[NEIN], total[ENTHALTUNG], result, won, "; ".join(dissent), same, vote_id])
        for v in mine:
            singles.append([end.replace("T", " ") if end else "", (subject or "").replace("\n", " "),
                            f"{v[1]} {v[0]}", v[2], v[5], vote_id])
    return rows, singles, codes, factions


def write_excel(path, number, group, rows, singles, codes, factions):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Abstimmungen"
    head = ["Zeitpunkt", "Vorlage", "Gegenstand", "Ja bedeutet", "Nein bedeutet",
            f"Linie {group}", f"{group} Ja", f"{group} Nein", f"{group} Enth.", f"{group} nicht dabei",
            "Rat Ja", "Rat Nein", "Rat Enth.", "Ergebnis", f"{group} auf Siegerseite",
            "Abweichende", f"Gleiche Linie wie {FRAKTIONEN.get(group, group)}", "Abstimmungs-ID"]
    widths = [16, 40, 40, 45, 45, 11, 7, 7, 7, 9, 7, 7, 7, 18, 11, 40, 25, 12]
    ws.append(head)
    for r in rows:
        ws.append(r)
    red = PatternFill("solid", fgColor="F8D7DA")
    yellow = PatternFill("solid", fgColor="FFF3CD")
    for i, r in enumerate(rows, start=2):
        if r[14] == "Nein":
            for c in ws[i]:
                c.fill = red
        elif r[15]:
            for c in ws[i]:
                c.fill = yellow

    wsf = wb.create_sheet("Fraktionen")
    top = ["", "", "", "", "", "", ""]
    sub = ["Zeitpunkt", "Vorlage", "Gegenstand", "Ja bedeutet", "Nein bedeutet", "Ergebnis", "Rat J:N:E"]
    for c in codes:
        top += [FRAKTIONEN.get(c, c), ""]
        sub += ["Linie", "J/N/E"]
    wsf.append(top)
    wsf.append(sub)
    for f in factions:
        wsf.append(f)
    fills = {"Ja": PatternFill("solid", fgColor="D4EDDA"), "Nein": PatternFill("solid", fgColor="F8D7DA"),
             "Enthaltung": PatternFill("solid", fgColor="E2E3E5"), "gespalten": yellow}
    for i in range(len(codes)):
        col = 8 + 2 * i
        wsf.merge_cells(start_row=1, start_column=col, end_row=1, end_column=col + 1)
        wsf.cell(1, col).alignment = Alignment(horizontal="center")
        for r in range(3, len(factions) + 3):
            fill = fills.get(wsf.cell(r, col).value)
            if fill:
                wsf.cell(r, col).fill = fill
                wsf.cell(r, col + 1).fill = fill
    for i, width in enumerate([16, 35, 40, 40, 40, 16, 10] + [11, 9] * len(codes), start=1):
        wsf.column_dimensions[get_column_letter(i)].width = width
    for row in wsf.iter_rows(min_row=1, max_row=2):
        for c in row:
            c.font = Font(bold=True)
    for row in wsf.iter_rows(min_row=3):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    wsf.freeze_panes = "D3"
    wsf.auto_filter.ref = f"A2:{get_column_letter(wsf.max_column)}{wsf.max_row}"

    ws2 = wb.create_sheet(f"Einzelstimmen {group}")
    ws2.append(["Zeitpunkt", "Gegenstand", "Name", "Kanton", "Stimme", "Abstimmungs-ID"])
    for s in singles:
        ws2.append(s)

    for sheet, w in ((ws, widths), (ws2, [16, 50, 25, 8, 25, 12])):
        for i, width in enumerate(w, start=1):
            sheet.column_dimensions[get_column_letter(i)].width = width
        for c in sheet[1]:
            c.font = Font(bold=True)
        for row in sheet.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

    info = wb.create_sheet("Info")
    info.append(["Geschäft", number])
    info.append(["Fraktion", group])
    info.append(["Quelle", BASE])
    info.append(["Erstellt", dt.datetime.now(TZ).strftime("%d.%m.%Y %H:%M")])
    info.append(["Rot", f"{group} unterlegen"])
    info.append(["Gelb", f"Abweichungen innerhalb der Fraktion {group}"])
    info.append(["Fraktionen", "Linie = Mehrheit der Fraktionsstimmen; J/N/E = Ja/Nein/Enthaltung. "
                               "Grün Ja, Rot Nein, Grau Enthaltung, Gelb gespalten."])
    info.append(["Hinweis", "Linie = Mehrheit der Fraktionsstimmen. Ergebnis aus Ja gegen Nein "
                            "berechnet; Stichentscheide und qualifizierte Mehrheiten (Ausgabenbremse) "
                            "bitte im Amtlichen Bulletin prüfen."])
    info.column_dimensions["A"].width = 12
    info.column_dimensions["B"].width = 90
    wb.save(path)


# --------------------------------------------------------------------------- Befehle

def cmd_sessionen(args):
    leg = args.legislatur or current_legislature()
    con = connect(args.db)
    synced = dict(con.execute("SELECT id, synced_at FROM session"))
    print(f"Legislatur {leg}:")
    for s in get_sessions(leg):
        start = parse_date(s["StartDate"])[:10]
        mark = f"  geladen {synced[s['ID']]}" if s["ID"] in synced else ""
        print(f"  {s['ID']}  {start}  {s['SessionName']}{mark}")


def cmd_sync(args):
    con = connect(args.db)
    t0 = time.time()
    if args.geschaeft:
        sync_business(con, args.geschaeft)
    elif args.session:
        match = [s for s in get_sessions() if s["ID"] == args.session]
        if not match:
            sys.exit(f"Session {args.session} nicht gefunden.")
        sync_session(con, match[0])
    elif args.legislatur:
        now_ms = time.time() * 1000
        for s in get_sessions(args.legislatur):
            if int(re.search(r"\d+", s["StartDate"]).group()) <= now_ms:
                sync_session(con, s)
    else:  # --aktuell
        sync_session(con, latest_session())
    print(f"Dauer: {time.time() - t0:.0f} s. Datenbank: {args.db}")


def cmd_fraktion(args):
    con = connect(args.db)
    number = args.geschaeft
    have = con.execute("SELECT COUNT(*) FROM vote WHERE business_short = ?", (number,)).fetchone()[0]
    if args.aktualisieren or not have:
        if not sync_business(con, number):
            sys.exit(f"Zu {number} gibt es keine Abstimmungen in der Datenbank des Parlaments.")
    rows, singles, codes, factions = report_rows(con, number, args.code)
    out = Path(args.out or f"{number}_{args.code}.xlsx")
    write_excel(out, number, args.code, rows, singles, codes, factions)

    lost = sum(r[14] == "Nein" for r in rows)
    split = sum(bool(r[15]) for r in rows)
    print(f"{number}: {len(rows)} Abstimmungen, Fraktion {args.code} unterlegen in {lost}, "
          f"mit Abweichungen in {split}.")
    names = [FRAKTIONEN.get(c, c) for c in codes]
    for f in factions:
        if "Gesamtabstimmung" in f[2] or "Schlussabstimmung" in f[2] or f[2] == "Eintreten":
            parts = "  ".join(f"{n} {f[7 + 2 * i]} ({f[8 + 2 * i]})" for i, n in enumerate(names))
            print(f"  {f[0][:10]}  {f[2]:<17} {f[1][:50]:<50}  Rat {f[6]}\n      {parts}")
    print(f"Excel: {out.resolve()}")


def main():
    p = argparse.ArgumentParser(description="Lokale Abstimmungsdatenbank des Parlaments.")
    p.add_argument("--db", type=Path, default=DEFAULT_DB,
                   help=f"Pfad zur SQLite-Datei (Standard: {DEFAULT_DB.name} neben dem Skript)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sessionen", help="Sessionen einer Legislatur auflisten")
    s.add_argument("--legislatur", type=int, help="Nummer der Legislatur (Standard: aktuelle)")
    s.set_defaults(func=cmd_sessionen)

    s = sub.add_parser("sync", help="Abstimmungen laden bzw. ergänzen")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--aktuell", action="store_true", help="letzte begonnene Session")
    g.add_argument("--session", type=int, help="Session-ID, z. B. 5216")
    g.add_argument("--legislatur", type=int, help="alle bisherigen Sessionen einer Legislatur, z. B. 52")
    g.add_argument("--geschaeft", help="Geschäftsnummer, z. B. 26.023")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("fraktion", help="Stimmverhalten einer Fraktion zu einem Geschäft als Excel")
    s.add_argument("geschaeft", help="Geschäftsnummer, z. B. 26.023")
    s.add_argument("--code", default="GL", help="Fraktionscode (Standard: GL = GLP)")
    s.add_argument("--out", help="Name der Excel-Datei (Standard: <Geschäft>_<Code>.xlsx)")
    s.add_argument("--aktualisieren", action="store_true",
                   help="vorher neue Abstimmungen zum Geschäft aus der Schnittstelle holen")
    s.set_defaults(func=cmd_fraktion)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

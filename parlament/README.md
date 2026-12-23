# Abstimmungsdatenbank Parlament (lokal)

`parlament_db.py` lädt die Abstimmungen des Nationalrats aus dem offiziellen Webservice der Parlamentsdienste (https://ws.parlament.ch/odata.svc/) in eine lokale SQLite-Datei und wertet das Stimmverhalten einer Fraktion aus. Abgeschlossene Abstimmungen werden nur einmal geladen. Danach braucht jede Auswertung weniger als eine Sekunde.

## Einrichten

- Python 3.9 oder neuer
- Für den Excel-Export: `pip install openpyxl`

Die Datenbank `parlament.sqlite` liegt neben dem Skript. Mit `--db PFAD` lässt sich ein anderer Ort wählen, zum Beispiel ein Ordner auf dem eigenen Computer. Die Datei gehört nicht ins Repository (siehe `.gitignore`), weil eine Session rund 10 MB belegt.

## Gebrauch

```bash
# Sessionen der aktuellen Legislatur mit ihren IDs anzeigen
python3 parlament_db.py sessionen

# Letzte begonnene Session laden; während der Session täglich ausführen, lädt nur Neues
python3 parlament_db.py sync --aktuell

# Bestimmte Session oder ganze Legislatur laden (einmalig)
python3 parlament_db.py sync --session 5216
python3 parlament_db.py sync --legislatur 52

# Stimmverhalten der GLP zu einem Geschäft als Excel
python3 parlament_db.py fraktion 26.023
python3 parlament_db.py fraktion 26.023 --aktualisieren   # vorher neue Abstimmungen holen
python3 parlament_db.py fraktion 26.023 --code S          # andere Fraktion
```

Ist ein Geschäft noch nicht in der Datenbank, lädt `fraktion` es automatisch.

## Excel-Datei

- **Abstimmungen:** eine Zeile pro Abstimmung, mit Gegenstand, Bedeutung von Ja und Nein, Linie der Fraktion, Stimmen von Fraktion und Rat, Ergebnis und abweichenden Mitgliedern. Rot heisst, die Fraktion ist unterlegen. Gelb heisst, es gab Abweichungen innerhalb der Fraktion.
- **Fraktionen:** eine Zeile pro Abstimmung mit Linie und Stimmen (Ja/Nein/Enthaltung) jeder Fraktion. Grün heisst Ja, Rot Nein, Grau Enthaltung, Gelb gespalten. Im Blatt **Abstimmungen** zeigt zudem die Spalte «Gleiche Linie wie GLP», welche Fraktionen gleich gestimmt haben.
- **Einzelstimmen:** Stimme jedes Fraktionsmitglieds pro Abstimmung.

## Hinweise

- Die **Linie** einer Fraktion ist die Mehrheit ihrer Stimmen. Das **Ergebnis** ist aus Ja gegen Nein berechnet. Stichentscheide des Präsidiums und qualifizierte Mehrheiten (Ausgabenbremse) im Amtlichen Bulletin prüfen.
- Gegenstand und Bedeutung von Ja und Nein stammen unverändert aus der Datenbank des Parlaments.
- Die Einzelstimmen werden pro Abstimmung abgefragt (Filter auf `IdVote`). Ein Filter auf die Geschäftsnummer in der Tabelle `Voting` ist in der Schnittstelle sehr langsam oder bricht ab.

---

# R-Skript: Abstimmungen und Voten (`parl_abstimmungen_voten.R`)

Lädt die Daten für drei Auswertungen in einem Lauf und legt sie als CSV und Markdown ab, unter anderem für den Upload in Claude.

| Teil | Inhalt | Dateien |
|---|---|---|
| A | Abstimmungen zu Motionen, Postulaten, Interpellationen und «Folge geben» bei Pa. Iv.: Stimmverhältnisse aller Fraktionen, GLP im Detail | `A_vorstoesse_abstimmungen.csv`, `A_vorstoesse_einzelstimmen_GLP.csv` |
| B | Abstimmungen zu Geschäften des Bundesrates und zu Entwürfen aus Pa. Iv.: wie A, dazu Vorlage, Ankündigung des Präsidiums, Resultat laut Bulletin, Debattenblock und Redner | `B_vorlagen_abstimmungen.csv`, `B_vorlagen_einzelstimmen_GLP.csv`, `B_vorlagen_debatten_<Jahr>.md` |
| C | Alle Voten von GLP-Ratsmitgliedern seit 2019 (NR und SR) | `C_voten_GLP.csv`, `C_voten_GLP_<Jahr>.md`, Ordner `C_voten_GLP_personen/` |

`B_vorlagen_debatten_<Jahr>.md` enthält die Voten im Nationalrat in der Reihenfolge des Bulletins. Jede Abstimmung steht an der Stelle, an der sie stattfand, mit Bedeutung von Ja und Nein, Resultat und Stimmen aller Fraktionen. So lässt sich nachlesen, was zur Abstimmung geführt hat.

## Gebrauch

1. `output_dir` steht oben im Skript auf `C:/Users/t.nussbaumer/Documents/Automatisierung/swissparl`. Dort landen Cache (`cache_parl`), Export (`export_parl`) und die Datenbank `parlament.sqlite`.
2. Ausführen. Fehlende Pakete (`httr`, `jsonlite`, `dplyr`, `purrr`, `tidyr`, `readr`, `DBI`, `RSQLite`) werden installiert.
3. Dateien im Export über 20 MB werden nach Jahr bzw. Session aufgeteilt (`limit_mb`).

## SQLite-Datenbank `parlament.sqlite`

Für Abfragen mit Claude Code oder Cowork: den Ordner `swissparl` öffnen, Claude fragt die Datei mit SQL ab und liest nur das Resultat. Ab 2011 belegt sie rund 450 MB, gehört also nicht ins Repository. Sie wird bei jedem Lauf aus dem Cache neu aufgebaut (etwa eine Minute). Ist sie gerade geöffnet, liegt die neue Version in `parlament.sqlite.neu`.

| Tabelle | Inhalt |
|---|---|
| `abstimmungen` | eine Zeile pro Abstimmung (`Teil` A oder B), mit Bedeutung von Ja/Nein, Resultat, GLP im Detail, Bulletin-Angaben |
| `fraktionsstimmen` | eine Zeile pro Abstimmung und Fraktion: Linie, Ja, Nein, Enthaltung, nicht dabei |
| `einzelstimmen` | eine Zeile pro Abstimmung und Ratsmitglied |
| `personen`, `geschaefte`, `fraktionen` | Namen, Geschäftsangaben, Fraktionscodes |
| `debatten` | Bulletin-Einträge zu Teil B in Reihenfolge, Voten und Abstimmungen (`IdVote`) |
| `voten_glp` | alle Voten von GLP-Ratsmitgliedern seit 2019 |
| `debatten_fts`, `voten_glp_fts` | Volltextindizes (Umlaute egal) |

```sql
-- Wo stimmten GLP und FDP unterschiedlich?
SELECT a.Datum, a.Geschaeft, a.Gegenstand, a.GLP_Linie, f.Linie AS FDP
FROM abstimmungen a
JOIN fraktionsstimmen f ON f.IdVote = a.IdVote AND f.Fraktion = 'RL'
WHERE a.GLP_Linie IN ('Ja','Nein') AND f.Linie IN ('Ja','Nein') AND a.GLP_Linie <> f.Linie;

-- GLP-Voten zu einem Stichwort
SELECT v.Datum, v.Name, v.Geschaefte, snippet(voten_glp_fts, 0, '[', ']', ' ... ', 20)
FROM voten_glp_fts JOIN voten_glp v ON v.rowid = voten_glp_fts.rowid
WHERE voten_glp_fts MATCH 'Netto* AND Null' ORDER BY v.Datum_ISO;
```

Abgeschlossene Sessionen landen in `cache_parl` und werden nie mehr abgefragt. Bei späteren Läufen kommt nur die laufende bzw. letzte Session dazu. Den Cache einer Session löscht man, um sie neu zu laden. `geschaefte.rds` im Cache enthält den Status der Geschäfte zum Zeitpunkt der ersten Abfrage; diese Datei löschen, um den Status zu aktualisieren.

## Wie die Verknüpfung funktioniert

- Abstimmungen pro Session (`Vote`), Einzelstimmen in Paketen zu 50 Abstimmungen (`Voting`, Filter auf `IdVote`).
- Im Bulletin (`Transcript`) steht jede namentliche Abstimmung als Eintrag vom Typ 2. Sein Feld `VoteId` entspricht der `RegistrationNumber` der Abstimmung.
- Ein **Debattenblock** sind die Voten im selben Traktandum seit der vorangehenden Abstimmung. Abstimmungen ohne Votum dazwischen teilen sich den Block.
- Pa. Iv.: Die Abstimmung «Folge geben» wird an `Ja_bedeutet`/`Nein_bedeutet` erkannt und gehört zu A, alle anderen Abstimmungen einer Pa. Iv. betreffen den Entwurf und gehören zu B.

## Grenzen

- Nur namentliche Abstimmungen des Nationalrats; der Ständerat stimmt meist ohne Namensliste ab.
- Ohne Abstimmung erledigte Vorstösse (z.B. oppositionslos angenommen) fehlen in A.
- «Ja» heisst nicht automatisch Zustimmung zum Vorstoss: massgebend sind `Ja_bedeutet` und `Nein_bedeutet`.
- Die Linie einer Fraktion ist die Mehrheit ihrer Stimmen. Das Ergebnis ist aus Ja gegen Nein berechnet; bei Ausgabenbremse und Stichentscheiden gilt das Resultat im Bulletin (`Resultat_Bulletin`).

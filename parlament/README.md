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

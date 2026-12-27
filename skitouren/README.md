# Schneeverhältnisse für Skitouren

`schnee.py` vergleicht 22 Gebiete in den Schweizer Alpen, bis 6 Tage im Voraus. Pro Gebiet gibt es einen Punkt am Berg (2050 bis 2700 m) und einen im Tal darunter.

**Die Tabelle beschreibt den Schnee, nicht die Sicherheit.** Die angezeigte Lawinenstufe gilt für heute, nicht für den Tourentag. Massgebend ist immer das aktuelle [Lawinenbulletin](https://www.slf.ch).

## Einrichten

- Python 3.9 oder neuer, keine weiteren Pakete
- meteoblue-Schlüssel in `skitouren/api_key.txt` speichern (wird nicht ins Repository aufgenommen) oder als `METEOBLUE_API_KEY` setzen

## Gebrauch

```bash
python3 schnee.py                      # letzter Prognosetag, also 6 Tage voraus
python3 schnee.py --datum 2027-01-02   # bestimmter Tag
python3 schnee.py --neu                # Prognose neu abrufen statt Tageskopie
python3 -m unittest test_schnee        # Tests
```

Das Skript zeigt eine Tabelle und schreibt `bericht.html` mit der Wochenübersicht.

## Angaben

| Spalte | Bedeutung | Quelle |
|---|---|---|
| Neuschnee | Summe der 72 Stunden vor 8 Uhr am Tourentag, am Berg | SLF (gemessen), meteoblue |
| Sonne | Sonnenstunden am Berg | meteoblue |
| Böen | stärkste Böe von 6 bis 15 Uhr: eine Fahne ab 20, zwei ab 40, drei über 80 km/h | meteoblue |
| Schneezustand | Taupunkt ab 0 °C oder Regen: nicht mehr pulvrig, bis 10 cm Neuschnee darauf liegen. Lufttemperatur ab 2 °C: Pulver nur schattseitig | MeteoSchweiz oder SLF (gemessen), meteoblue |
| Abfahrt ins Tal | ja ab 30 cm Schnee an der Talstation, knapp ab 10 cm | MeteoSchweiz oder SLF (gemessen), meteoblue |

Die Schwellen stehen oben im Skript. Es sind Faustregeln und noch nicht an echten Touren geprüft.

## Grenzen

- Die Werte gelten für die Messstationen. Hangrichtung und Triebschnee sind nicht abgebildet.
- Nach 4 bis 5 Tagen ist die Prognose oft sehr unsicher. Die Verlässlichkeit steht in jeder Zeile.
- Ein Lauf ruft meteoblue 44-mal ab und verbraucht Credits. Die Prognose wird deshalb pro Tag zwischengespeichert.
- Die Schneebedeckung von ExoLabs (20 m Auflösung) ist nicht eingebaut. Der Zugang braucht ein Kundenlogin: https://exolabs-ch.gitbook.io/cosmos/service-authentication

Quellen: meteoblue; MeteoSchweiz; WSL-Institut für Schnee- und Lawinenforschung SLF (CC BY 4.0).

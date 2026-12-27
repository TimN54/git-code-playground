# Schneeverhältnisse für Skitouren

`schnee.py` vergleicht 28 Gebiete in den Schweizer Alpen und zeigt, wo der Schnee am gewählten Tag voraussichtlich am besten ist, bis 6 Tage im Voraus.

**Die Punkte bewerten den Schnee, nicht die Sicherheit.** Die angezeigte Lawinenstufe gilt für heute, nicht für den Tourentag. Massgebend ist immer das aktuelle [Lawinenbulletin](https://www.slf.ch).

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

Das Skript zeigt eine Rangliste und schreibt `bericht.html` mit der Wochenübersicht aller Gebiete.

## Berechnung

1. **Ausgangslage:** Schneehöhe und Neuschnee der letzten 7 Tage an einer SLF-Station pro Gebiet, dazu Wärme und Wind der letzten 24 Stunden.
2. **Prognose:** stündlich mit meteoblue. Schneefall bringt Pulver. Setzung, Wärme, Regen und starker Wind bauen es ab.
3. **Punkte (0 bis 100):** Pulver 45 %, Schneehöhe 30 %, Wetter von 8 bis 15 Uhr 25 %. Unter 60 cm Schneehöhe gibt es Abzug.

Die Gewichte und Abbauraten stehen oben im Skript. Es sind Faustregeln und noch nicht an echten Tourenverhältnissen geprüft.

## Grenzen

- Die Werte gelten für die Messstation. Hangrichtung, Höhenlage und Triebschnee sind nicht abgebildet.
- Nach 4 bis 5 Tagen ist die Prognose oft sehr unsicher. Die Verlässlichkeit steht in jeder Zeile.
- Ein Lauf ruft meteoblue 28-mal ab und verbraucht Credits. Die Prognose wird deshalb pro Tag zwischengespeichert.

Quellen: meteoblue; WSL-Institut für Schnee- und Lawinenforschung SLF (CC BY 4.0).

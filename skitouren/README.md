# Schneeverhältnisse für Skitouren

`schnee.py` vergleicht 22 Gebiete in den Schweizer Alpen, bis 8 Tage im Voraus. Pro Gebiet gibt es einen Punkt am Berg (2050 bis 2700 m) und einen im Tal darunter.

**Die Tabelle beschreibt den Schnee, nicht die Sicherheit.** Die angezeigte Lawinenstufe gilt für heute, nicht für den Tourentag. Massgebend ist immer das aktuelle [Lawinenbulletin](https://www.slf.ch).

## Einrichten

- Python 3.9 oder neuer und das Paket Pillow: `pip install pillow`
- Freiwillig, für den Vergleich: meteoblue-Schlüssel in `skitouren/api_key.txt` speichern (wird nicht ins Repository aufgenommen) oder als `METEOBLUE_API_KEY` setzen

## Gebrauch

```bash
python3 schnee.py                      # in 7 Tagen
python3 schnee.py --datum 2027-01-02   # bestimmter Tag
python3 schnee.py --ab 2027-01-01      # Bewertung ab diesem Tag statt ab dem nächsten
python3 schnee.py --ohne-meteoblue     # nur MeteoSchweiz, braucht keinen Schlüssel
python3 schnee.py --neu                # meteoblue neu abrufen statt Tageskopie
python3 -m unittest test_schnee        # Tests
```

Das Skript zeigt eine Tabelle und schreibt `bericht.html` mit der Wochenübersicht. Dort steht der Neuschnee pro Kalendertag, in der Rangliste die Summe von 3 Tagen.

## Angaben

| Spalte | Bedeutung | Quelle |
|---|---|---|
| Bewertung | eine Note von 0 bis 10 pro Gebiet über 5 Tage: Neuschnee am Berg und im Tal und Sonne summiert, Böen je zur Hälfte tagsüber und während des Schneefalls. Geometrisches Mittel der drei Teile, ein schlechter Teil senkt die Note also stark. Ohne Lawinengefahr | alle |
| Neuschnee im Tal | gleiche Summe an der Talstation | Neuschneekarten des SLF, MeteoSchweiz |
| Neuschnee | Summe der 72 Stunden vor 8 Uhr am Tourentag, am Berg | SLF (gemessen), MeteoSchweiz |
| Sonne | Sonnenstunden, mittlerer Wert der 5 nächsten Punkte über 1800 m | MeteoSchweiz |
| Böen | stärkste Böe von 6 bis 15 Uhr: eine Fahne ab 20, zwei ab 40, drei über 80 km/h | MeteoSchweiz |
| Schneezustand | Taupunkt ab 0 °C oder Regen: nicht mehr pulvrig, bis 10 cm Neuschnee darauf liegen. Lufttemperatur ab 2 °C: Pulver nur schattseitig | MeteoSchweiz oder SLF (gemessen), Prognose |
| Abfahrt ins Tal | bis auf welche Höhe genug Schnee liegt, geprüft pro 100 Höhenmeter | Schneehöhenkarte des SLF, fortgeschrieben mit MeteoSchweiz |
| meteoblue | Neuschnee nach der zweiten Prognose. «einig» bei höchstens 5 cm oder 35 % Unterschied | meteoblue |

Die Schwellen stehen oben im Skript. Es sind Faustregeln und noch nicht an echten Touren geprüft.

## Grenzen

- Die Neuschnee- und Windwerte gelten für den Messpunkt am Berg. Hangrichtung und Triebschnee sind nicht abgebildet.
- Prognosen über mehr als 5 Tage sind nur ein grober Trend. meteoblue reicht 6 Tage voraus, der letzte Teil hat also keinen Vergleich.
- Der Niederschlag ist die Tagessumme von MeteoSchweiz (`rka150p0`), dieselbe wie in der App. Die Stundenwerte (`rre150h0`) sind Mediane und dürfen nicht addiert werden, sie bestimmen nur die Verteilung über den Tag.
- MeteoSchweiz liefert keine Feuchte. Ohne meteoblue wird der Taupunkt 3 °C unter der Temperatur angenommen.
- Die SLF-Karte (250 m) zeigt weniger Schnee als die Messstationen, im Mittel 15 cm. Die Schwellen sind darauf abgestimmt: 15 cm auf der Karte entsprechen etwa 30 cm an der Station. An einzelnen Orten weicht sie stärker ab, am 27.12.2026 zum Beispiel im Goms.
- Die Karte ist keine offizielle Schnittstelle und kann sich ändern. Vor einer Veröffentlichung beim SLF nachfragen: data@slf.ch
- `gelaende.json` enthält Geländepunkte zwischen Berg und Tal, berechnet aus dem Höhenmodell DHM25/200 m von swisstopo. Wer ein Gebiet hinzufügt, muss die Punkte ergänzen.

Quellen: MeteoSchweiz; meteoblue; [WSL-Institut für Schnee- und Lawinenforschung SLF](https://www.slf.ch) (Messwerte und Bulletin CC BY 4.0); swisstopo.

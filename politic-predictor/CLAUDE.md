# Politic Predictor

Ökonometrisches Modell, das das Stimmverhalten jedes Nationalratsmitglieds erklärt und für neue Vorlagen prognostiziert.

## Arbeitsweise

- Immer nur einen Schritt bearbeiten. Am Schluss Resultat zeigen, Auffälligkeiten nennen und auf Freigabe warten.
- Vor jedem Schritt kurz den Plan nennen. Annahmen in `docs/entscheide.md` festhalten.
- Keine Zahlen, Feldnamen oder Quellen erfinden. Feldnamen mit `get_variables()` oder `get_glimpse()` prüfen, oder im Metadatendokument `https://ws.parlament.ch/odata.svc/$metadata`.
- Sprache: Deutsch, Schweizer Rechtschreibung (kein ß). Code und Variablennamen auf Englisch.
- Bei Vergleichen immer dieselben Testdaten verwenden.

## Technik

- R, Pakete: swissparl, tidyverse, DBI, RSQLite, pscl, wnominate, später emIRT, brms oder Stan, issueirt
- Für grosse Abfragen statt swissparl direkt `httr` + `jsonlite` auf den OData-Webservice (siehe «Abfragen, die funktionieren»)
- Paketversionen mit renv festhalten
- Projektordner: `C:\Users\t.nussbaumer\Documents\Automatisierung\swissparl\predict`. Alle Pfade im Code relativ zu diesem Ordner, z.B. mit `here::here()` oder als Arbeitsverzeichnis.
- Struktur: `R/` Skripte (nummeriert), `data/raw/` Rohdaten, `data/politic.sqlite`, `output/`, `docs/`
- Daten des übergeordneten Ordners `swissparl` nur lesen, nie verändern (siehe «Vorhandene Daten»)
- `data/` nicht ins Git-Repository aufnehmen

## Daten: was bekannt ist

### Quelle und Tabellen

- Quelle: OData-Webservice des Parlaments, `https://ws.parlament.ch/odata.svc/`, frei zugänglich, ohne Schlüssel
- `Vote` = eine Abstimmung (ID, RegistrationNumber, BusinessNumber, BusinessShortNumber, BusinessTitle, BillTitle, Subject, MeaningYes, MeaningNo, VoteEnd, IdSession, SessionName)
- `Voting` = Einzelstimme pro Person (IdVote, PersonNumber, FirstName, LastName, ParlGroupCode, Decision, DecisionText)
- `Business` = Geschäft (ID = BusinessNumber, BusinessTypeAbbreviation wie `Mo.`, `Po.`, `Pa. Iv.`, `BRG`, Title, SubmittedBy, BusinessStatusText, ResponsibleDepartmentAbbreviation)
- `Session` = Session (ID, SessionName, StartDate, EndDate, LegislativePeriodNumber)
- `Transcript` = Amtliches Bulletin, ein Eintrag pro Votum oder Abstimmung
- `SubjectBusiness` = welches Traktandum (IdSubject) welches Geschäft behandelt
- Verknüpfungen:
  - `Voting.IdVote = Vote.ID`
  - `Vote.BusinessNumber = Business.ID`
  - Bulletin: `Transcript.VoteId = Vote.RegistrationNumber` bei Einträgen mit `Type = 2` (VoteId ist Text, innerhalb derselben `IdSession` abgleichen)
- Immer `Language = "DE"` filtern, sonst kommt jeder Datensatz mehrfach.

### Sessionen der 52. Legislatur (Session-IDs geprüft)

| ID | Session | Verwendung |
|---|---|---|
| 5201 bis 5211 | Wintersession 2023 bis Wintersession 2025 | Training |
| 5212 | Frühjahrssession 2026 | Validierung |
| 5213 | Sondersession 4. 2026 | Validierung |
| 5214 | Sommersession 2026 | Validierung |
| 5215 | Herbstsession 2026 | Test |
| 5216 | Wintersession 2026 | Test |

Zur Grössenordnung: 2026 gab es 1574 namentliche Abstimmungen, in der Wintersession 2026 allein 448, mit je 200 Einzelstimmen.

### Werte und Eigenheiten

- Decision (geprüft an rund 90 000 Einzelstimmen):
  - 1 = Ja, 2 = Nein, 3 = Enthaltung
  - 5 = Hat nicht teilgenommen
  - 6 = Entschuldigt gemäss Art. 57 Abs. 4
  - 7 = Die Präsidentin/der Präsident stimmt nicht
  - Code 4 kam nicht vor. Neue Codes anhand von DecisionText prüfen.
- Nur Nationalrat. Ständeratsstimmen sind nicht enthalten.
- Einzelne Texte sind trotz `Language = "DE"` französisch oder italienisch:
  - `Vote sur l'ensemble` statt `Gesamtabstimmung`, `Vote final` statt `Schlussabstimmung`
  - auch MeaningYes/MeaningNo, z.B. `Proposition de la commission`
  - Muster deshalb dreisprachig schreiben, z.B. `Folge|donner suite|dare seguito`
- «Ja» heisst nicht automatisch Zustimmung zur Vorlage. Massgebend sind MeaningYes und MeaningNo, z.B. Ja = «Antrag der Kommission (keine Folge geben)».
- Doppelte Einzelstimmen kommen vor (mehr als 200 Stimmen pro Abstimmung). Immer `distinct(IdVote, PersonNumber)`.
- VoteEnd kommt als `/Date(Millisekunden)/` in UTC. Mit `as.POSIXct(ms / 1000, origin = "1970-01-01", tz = "Europe/Zurich")` umrechnen.
- `Transcript`: IdSession und VoteId sind Text, IdSubject ist Int64 (in Filtern als Zahl übergeben). Type: 1 = Votum, 2 = Abstimmung, 3 = übrige Einträge.

### Fraktionscodes

- Aktuell: GL = GLP, S = SP, G = Grüne, M-E = Mitte, RL = FDP, V = SVP, FRAKTIONSLOS
- Achtung: ParlGroupCode in `Voting` ist nicht durchgehend historisch. Wer bis heute in einer umbenannten Fraktion sitzt, trägt auch bei alten Abstimmungen den neuen Code (z.B. M-E bei Abstimmungen von 2012), wer früher ausschied, den alten.
  - Linie der CVP-/Mitte-Fraktion: CEg (CVP/EVP/glp bis Ende 2011), CE (CVP-EVP), C (CVP), M-E (Mitte)
  - Fraktionslos: `-` (alt) und `FRAKTIONSLOS` (neu), dazu einzelne fehlende Werte
  - BD = BDP bis 2019
- Für die 52. Legislatur betrifft das vor allem Fraktionswechsel während der Legislatur. Fraktion zum Zeitpunkt der Abstimmung bei Bedarf mit der Tabelle `MemberParlGroup` abgleichen (Felder vorher prüfen).

### Abfragen, die funktionieren

- **Abstimmungen:** `Vote` pro Session, Filter `IdSession eq 5216`: unter 1 Sekunde.
- **Einzelstimmen:** `Voting` in Paketen zu 50 Abstimmungen, Filter `(IdVote eq 1 or IdVote eq 2 ...)`, nur benötigte Felder mit `$select`: unter 1 Sekunde pro Paket. Die 52. Legislatur ist so in wenigen Minuten geladen.
- **Nicht verwenden:**
  - Filter auf BusinessShortNumber oder IdSession in `Voting`: dauert über 10 Sekunden bis Minuten oder bricht mit Fehler 500 ab.
  - `$orderby` auf `Voting`: Fehler 500.
- **Geschäftsangaben:** `Business` in Paketen zu 50 IDs.
- **Bulletin:** `Transcript` pro Session und Rat (`IdSession eq '5216' and MeetingCouncilAbbreviation eq 'N'`): wenige Sekunden. Nie nach Geschäft filtern.
- **Seitenweise Antworten:** `Transcript` liefert höchstens 1000 Zeilen pro Antwort. Bei eigenen Abfragen dem Link `d.__next` folgen, bis keiner mehr kommt.
- **Antwortformat:** `$format=json`. Die Antwort steht entweder direkt in `d` oder in `d.results`; beide Fälle behandeln.
- Abgeschlossene Sessionen einmal laden und als RDS speichern, nur die laufende Session neu abfragen.

### Vorhandene Daten (vor eigenem Download prüfen)

- `../cache_parl/abst_<Session-ID>.rds` (also `swissparl\cache_parl`) aus dem Skript `parl_abstimmungen_voten.R`:
  - pro Session eine Liste mit `votes` und `votings`
  - **alle** namentlichen Abstimmungen seit 2011, ungefiltert
  - Felder wie oben bei Vote und Voting, ParlGroupCode unverändert
  - Kandidat für Schritt 1, statt neu herunterzuladen: die Dateien 5201 bis 5216 nach `data/raw/` kopieren oder direkt lesen
  - nur abgeschlossene Sessionen sind dort endgültig; die laufende Session wird beim nächsten Lauf des Skripts ersetzt
- `../parlament.sqlite`: enthält nur Abstimmungen zu Vorstössen, BRG und Pa.-Iv.-Entwürfen, nicht alle Abstimmungen. Fraktionscodes dort zusammengefasst (CVP-Linie = M-E). Für das Modell deshalb die RDS-Dateien verwenden.

## Methodische Regeln

1. **Zeitlich trennen.** 52. Legislatur (seit Dezember 2023):
   - Training: bis und mit Wintersession 2025 (Sessionen 5201 bis 5211)
   - Validierung: Frühjahrs-, Sonder- und Sommersession 2026 (5212 bis 5214)
   - Test: Herbst- und Wintersession 2026 (5215 und 5216), erst ganz am Schluss verwenden
2. **Kein Vorwissen aus der Zukunft.** Jeder Prädiktor muss vor der Abstimmung bekannt sein. Die Fraktionsmehrheit derselben Abstimmung ist es nicht.
3. **Zwei Prüfungen auseinanderhalten:**
   - A: fehlende Stimmen in bekannten Abstimmungen (einzelne Stimmen zurückhalten)
   - B: ganz neue Abstimmungen. Nur das ist eine echte Prognose.
4. **Zwei Messlatten:**
   - Fraktionsmehrheit derselben Abstimmung ohne die betroffene Person: Vergleichswert für Prüfung A, für B nur theoretische Referenz
   - Für Prüfung B: Regeln mit Vorwissen, z.B. häufigste Stimme der Fraktion nach Thema, Urheber und Antrag des Bundesrats
5. **Kennzahlen:** Trefferquote, Log-Loss, Brier-Score und Kalibrierung, dazu Trefferquote bei Abweichlern separat. Einstimmige und sehr klare Abstimmungen getrennt ausweisen.
6. Enthaltungen und Abwesenheiten im Grundmodell als fehlend behandeln, Häufigkeit aber dokumentieren (Decision 3, 5, 6, 7 getrennt zählen).
7. Koeffizienten nicht kausal deuten. Fraktion, Smartvote und Idealpunkt hängen stark zusammen.
8. Religion, Beziehungsstatus und Vermögen nicht erheben.
9. Ja/Nein vor der Modellierung nicht umpolen, ohne MeaningYes/MeaningNo zu berücksichtigen. Für Vorlagenmerkmale die Richtung aus diesen Feldern ableiten.

## Schritte

- [ ] **1 Daten:** Sessionen, Vote, Voting und Ratsmitglieder der 52. Legislatur laden (zuerst vorhandene RDS-Dateien prüfen), in SQLite ablegen, prüfen: 200 Stimmen pro Abstimmung, Duplikate, Decision-Codes, Fraktionswechsel
- [ ] **2 Beschreibung und Messlatten:** Geschlossenheit und Abweichungsquote je Fraktion und Person, Messlatten berechnen
- [ ] **3 Grundmodell:** W-NOMINATE und IRT mit einer und zwei Dimensionen, Prüfung A
- [ ] **4 Personenmerkmale:** Smartvote, Fraktion, Kanton, Alter, Geschlecht, Amtsdauer als Prior für die Position
- [ ] **5 Vorlagenmerkmale:** Thema, Urheber, Antrag Bundesrat, Kommissionsmehrheit, Abstimmungstyp. Erstmals Prüfung B
- [ ] **6 Themenachsen:** zwei Dimensionen (Wirtschaft, Kultur) gegen acht Themen (IssueIRT)
- [ ] **7 Kombinationen:** Kommissionsmitglied, eigener Vorstoss, Interessenbindung, Betroffenheit des Kantons
- [ ] **8 Schlusstest:** bestes Modell einmalig auf den Testdaten, Bericht

Ein Schritt bleibt nur im Modell, wenn er die Validierung verbessert.

## Offene Punkte

- Zugang zu Smartvote-Daten 2023 (Nutzungsbedingungen klären, evtl. Anfrage bei Politools)
- Quelle für Antrag des Bundesrats und Kommissionsmehrheit pro Abstimmung. Kandidaten, vor Gebrauch prüfen:
  - MeaningYes/MeaningNo nennen oft «Antrag der Mehrheit», «Antrag der Minderheit [Name]», «gemäss BR/SR» oder «Antrag des Bundesrates»
  - Im Bulletin steht direkt vor jeder Abstimmung die Ankündigung des Präsidiums (`Transcript`, Eintrag vor `Type = 2`), oft mit den Anträgen im Wortlaut
  - `Business.FederalCouncilProposalText` bei Motionen und Postulaten
- Vorlagentyp aus `Business.BusinessTypeAbbreviation`. Bei Pa. Iv. unterscheiden zwischen «Folge geben» (an MeaningYes/MeaningNo erkennbar) und Abstimmungen zum Entwurf.

## Literatur

- Hug und Schulz (2007), Party Politics: Links-rechts-Positionen der Schweizer Parteien
- Schwarz, Schädel und Ladner (2010), SPSR: Smartvote und Stimmverhalten
- Etter et al. (2014), Mining Democracy: Smartvote sagt Nationalratsstimmen voraus
- Wüest und Rosset (2019), Working Paper: IRT mit Personenmerkmalen, Nationalrat
- Gerrish und Blei (2012), How They Vote: Grundposition plus Themenabweichung
- Shin (2024), IssueIRT: https://github.com/sooahnshin/issueirt

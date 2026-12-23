# =====================================================================
# Abstimmungen und Voten aus dem Webservice des Parlaments
# =====================================================================
# Lädt möglichst schlank aus https://ws.parlament.ch/odata.svc/:
#
#  (A) Vorstösse: Abstimmungsverhalten aller Fraktionen und der GLP im
#      Detail zu Motionen, Postulaten, Interpellationen und zur Abstimmung
#      "Folge geben" bei parlamentarischen Initiativen.
#  (B) Geschäfte des Bundesrates und Entwürfe aus parlamentarischen
#      Initiativen: dasselbe, ergänzt um das, was die Abstimmung betraf
#      (Vorlage, Gegenstand, Bedeutung von Ja und Nein, Ankündigung des
#      Präsidiums, Resultat laut Bulletin) und um die Voten aus dem
#      Amtlichen Bulletin, die zur Abstimmung geführt haben.
#  (C) Alle Voten von GLP-Ratsmitgliedern seit 2019, je einmal nach Jahr
#      und nach Person aufgeteilt.
#
# Warum schlank:
#  - Die Abstimmungen werden pro Session geholt (Tabelle Vote), die
#    Einzelstimmen in Paketen zu 50 Abstimmungen (Tabelle Voting, Filter
#    auf IdVote). Das ist um ein Vielfaches schneller als Filter auf die
#    Geschäftsnummer, und es werden nur 6 Felder übertragen.
#  - Die Voten zu (B) kommen pro Session in einer Abfrage (nur
#    Nationalrat), die GLP-Voten zu (C) pro Session mit Filter auf die
#    Fraktion. Transcript wird nie nach Geschäft gefiltert.
#  - Abgeschlossene Sessionen landen im Cache und werden nie mehr
#    abgefragt. Bei späteren Läufen kommt nur die laufende bzw. letzte
#    Session neu dazu.
#
# Verknüpfung Abstimmung - Bulletin: Jede namentliche Abstimmung steht im
# Bulletin als Eintrag vom Typ 2, dessen VoteId der RegistrationNumber der
# Abstimmung entspricht. Die Voten desselben Traktandums (IdSubject) seit
# der vorangehenden Abstimmung bilden den "Debattenblock" zur Abstimmung.
#
# Einschränkungen:
#  - Vote/Voting enthalten nur namentliche Abstimmungen des NATIONALRATS.
#  - "Ja" heisst nicht automatisch Zustimmung zum Vorstoss: massgebend
#    sind die Spalten Ja_bedeutet und Nein_bedeutet.
#  - Ohne Abstimmung erledigte Vorstösse (z.B. oppositionslos angenommen)
#    erscheinen nicht, weil es keine Abstimmung gibt.
# =====================================================================


# ---------------------------------------------------------------------
# 0. Einstellungen
# ---------------------------------------------------------------------
output_dir <- "C:/Users/t.nussbaumer/Documents/Automatisierung/swissparl" # hier liegen Cache, Export und SQLite
jahr_ab_abstimmungen <- 2011 # (A) und (B)
jahr_ab_voten <- 2019 # (C)
fraktion <- "GL" # Fraktionscode der GLP
vorstoss_typen <- c("Mo.", "Po.", "Ip.", "D.Ip.") # (A), Pa. Iv. wird unten separat behandelt
br_typen <- c("BRG") # (B), zusätzlich Entwürfe aus Pa. Iv.
limit_mb <- 20 # grössere Dateien werden nach Jahr (bzw. Session) aufgeteilt
praesidium_bei_c_weglassen <- TRUE # Sitzungsleitung durch GLP-Ratspräsidium nicht als Votum zählen
sqlite_export <- TRUE # zusätzlich alles in output_dir/parlament.sqlite schreiben

pakete <- c("httr", "jsonlite", "dplyr", "purrr", "tidyr", "readr", if (sqlite_export) c("DBI", "RSQLite"))
fehlend <- setdiff(pakete, rownames(installed.packages()))
if (length(fehlend)) install.packages(fehlend)
suppressPackageStartupMessages(invisible(lapply(pakete, library, character.only = TRUE)))

cache_dir <- file.path(output_dir, "cache_parl")
export_dir <- file.path(output_dir, "export_parl")
dir.create(cache_dir, showWarnings = FALSE, recursive = TRUE)
dir.create(export_dir, showWarnings = FALSE, recursive = TRUE)

# Die Schnittstelle führt dieselbe Fraktion je nach Person unter altem oder neuem
# Code: Wer bis heute in der Mitte-Fraktion sitzt, hat auch bei Abstimmungen von
# 2012 den Code M-E, wer früher ausschied, CE oder C. Diese Codes werden deshalb
# zu einer Fraktion zusammengefasst (CEg = CVP/EVP/glp bis Ende 2011, CE = CVP-EVP,
# C = CVP, M-E = Mitte).
fraktion_zusammenfassen <- c(CEg = "M-E", CE = "M-E", C = "M-E", "-" = "FRAKTIONSLOS")
fraktion_code <- function(x) ifelse(x %in% names(fraktion_zusammenfassen), fraktion_zusammenfassen[x], x)

# Kurznamen für die Ausgabe. Codes, die hier fehlen, erscheinen unverändert.
fraktion_kurz <- c(
  V = "SVP", S = "SP", RL = "FDP", "M-E" = "Mitte/CVP", BD = "BDP",
  G = "Grüne", GL = "GLP", FRAKTIONSLOS = "Fraktionslos"
)
kurz <- function(code) ifelse(code %in% names(fraktion_kurz), fraktion_kurz[code], code)
glp <- kurz(fraktion)


# ---------------------------------------------------------------------
# 1. Hilfsfunktionen
# ---------------------------------------------------------------------
BASE <- "https://ws.parlament.ch/odata.svc/"

# Eine Tabelle abfragen und allen Folgeseiten (__next) folgen.
api <- function(tabelle, filter, felder) {
  url <- paste0(
    BASE, tabelle,
    "?$filter=", URLencode(paste0("Language eq 'DE' and ", filter), reserved = TRUE),
    "&$select=", felder, "&$format=json"
  )
  seiten <- list()
  while (!is.null(url)) {
    res <- RETRY("GET", url, timeout(180), times = 5, pause_base = 2, pause_cap = 30,
                 quiet = TRUE, terminate_on = c(400, 404))
    stop_for_status(res, task = paste("Abfrage", tabelle))
    d <- fromJSON(content(res, "text", encoding = "UTF-8"))$d
    rows <- if (is.data.frame(d)) d else d$results
    url <- if (is.data.frame(d)) NULL else d$`__next`
    if (is.data.frame(rows) && nrow(rows)) {
      rows$`__metadata` <- NULL
      seiten[[length(seiten) + 1]] <- as_tibble(rows)
    }
  }
  bind_rows(seiten)
}

# Viele IDs in Paketen abfragen ("feld eq 1 or feld eq 2 ...").
in_paketen <- function(ids, n, tabelle, feld, felder, quote = FALSE) {
  ids <- unique(ids[!is.na(ids)])
  if (!length(ids)) return(tibble())
  map(split(ids, ceiling(seq_along(ids) / n)), function(teil) {
    werte <- if (quote) paste0("'", teil, "'") else teil
    api(tabelle, paste0("(", paste0(feld, " eq ", werte, collapse = " or "), ")"), felder)
  }) |> bind_rows()
}

# Ergebnis im Cache ablegen; gelesen wird der Cache nur bei abgeschlossenen Sessionen.
mit_cache <- function(datei, final, f) {
  pfad <- file.path(cache_dir, datei)
  if (final && file.exists(pfad)) return(readRDS(pfad))
  x <- f()
  saveRDS(x, pfad)
  x
}

ms_zeit <- function(x) as.POSIXct(as.numeric(gsub("\\D", "", x)) / 1000, origin = "1970-01-01", tz = "Europe/Zurich")
datum_ch <- function(yyyymmdd) format(as.Date(yyyymmdd, "%Y%m%d"), "%d.%m.%Y")
link_curia <- function(nr) paste0("https://www.parlament.ch/de/ratsbetrieb/suche-curia-vista/geschaeft?AffairId=", nr)
link_bulletin <- function(id) paste0("https://www.parlament.ch/de/ratsbetrieb/amtliches-bulletin/amtliches-bulletin-die-verhandlungen?SubjectId=", id)

text_bereinigen <- function(x) {
  x <- gsub("<[^>]+>", " ", x)
  x <- gsub("\\[[A-Z]{1,4}\\]", " ", x) # Steuerzeichen des Bulletins wie [NB], [GZ], [NAM]
  trimws(gsub("\\s+", " ", x))
}

kuerzen <- function(x, n) ifelse(nchar(x) > n, paste0(substr(x, 1, n), " [...]"), x)

rat_name <- function(x) recode(x, N = "Nationalrat", S = "Ständerat", V = "Vereinigte Bundesversammlung", .default = x)

entscheid <- function(d) case_when(d == 1 ~ "Ja", d == 2 ~ "Nein", d == 3 ~ "Enthaltung", TRUE ~ "nicht dabei")

linie <- function(j, n, e) {
  m <- pmax(j, n, e)
  case_when(
    j + n + e == 0 ~ "abwesend",
    (j == m) + (n == m) + (e == m) > 1 ~ "gespalten",
    j == m ~ "Ja", n == m ~ "Nein", TRUE ~ "Enthaltung"
  )
}

# CSV schreiben; ist sie grösser als limit_mb, stattdessen eine Datei pro Gruppe (z.B. Jahr).
schreibe_csv <- function(df, name, gruppe = NULL) {
  unlink(list.files(export_dir, paste0("^", name, "(_.+)?\\.csv$"), full.names = TRUE))
  pfad <- file.path(export_dir, paste0(name, ".csv"))
  write_csv(df, pfad, na = "")
  if (!is.null(gruppe) && file.size(pfad) > limit_mb * 1e6) {
    file.remove(pfad)
    for (g in sort(unique(gruppe))) write_csv(df[gruppe == g, ], file.path(export_dir, paste0(name, "_", g, ".csv")), na = "")
    message("  ", name, ": aufgeteilt nach ", paste(range(gruppe), collapse = "-"))
  }
}

# Markdown pro Jahr schreiben; ein Jahr über limit_mb wird nach Session aufgeteilt.
schreibe_md_jahre <- function(teile, name, kopf) {
  # teile: tibble(jahr, session, text)
  unlink(list.files(export_dir, paste0("^", name, "_.+\\.md$"), full.names = TRUE))
  for (j in sort(unique(teile$jahr))) {
    t <- teile[teile$jahr == j, ]
    ganz <- paste(t$text, collapse = "\n\n")
    if (nchar(ganz, "bytes") <= limit_mb * 1e6) {
      writeLines(c(sprintf(kopf, j), "", ganz), file.path(export_dir, sprintf("%s_%s.md", name, j)), useBytes = TRUE)
    } else {
      for (s in unique(t$session)) {
        writeLines(c(sprintf(kopf, s), "", paste(t$text[t$session == s], collapse = "\n\n")),
                   file.path(export_dir, sprintf("%s_%s_%s.md", name, j, gsub("\\W+", "_", s))), useBytes = TRUE)
      }
    }
  }
}

dateiname <- function(x) gsub("_+", "_", gsub("[^A-Za-z0-9ÄÖÜäöüÉÈÀéèàçÇ-]+", "_", x))


# ---------------------------------------------------------------------
# 2. Sessionen
# ---------------------------------------------------------------------
heute <- Sys.Date()
sessionen <- api(
  "Session",
  sprintf("StartDate ge datetime'%d-01-01T00:00:00'", min(jahr_ab_abstimmungen, jahr_ab_voten)),
  "ID,SessionName,StartDate,EndDate"
) |>
  mutate(start = as.Date(ms_zeit(StartDate)), ende = as.Date(ms_zeit(EndDate)),
         jahr = as.integer(format(start, "%Y")),
         final = ende < heute - 14) |> # Bulletin ist dann sicher publiziert
  filter(start <= heute) |>
  arrange(start)

message(nrow(sessionen), " Sessionen seit ", min(sessionen$jahr))


# ---------------------------------------------------------------------
# 3. Abstimmungen und Einzelstimmen (Nationalrat)
# ---------------------------------------------------------------------
VOTE_FELDER <- "ID,RegistrationNumber,IdSession,SessionName,BusinessNumber,BusinessShortNumber,BusinessTitle,BillTitle,Subject,MeaningYes,MeaningNo,VoteEnd"
VOTING_FELDER <- "IdVote,PersonNumber,FirstName,LastName,ParlGroupCode,Decision"

sess_abst <- sessionen |> filter(jahr >= jahr_ab_abstimmungen)
abst_daten <- map(seq_len(nrow(sess_abst)), function(i) {
  s <- sess_abst[i, ]
  mit_cache(sprintf("abst_%s.rds", s$ID), s$final, function() {
    message("  Abstimmungen ", s$SessionName)
    votes <- api("Vote", sprintf("IdSession eq %s", s$ID), VOTE_FELDER)
    votings <- if (nrow(votes)) in_paketen(votes$ID, 50, "Voting", "IdVote", VOTING_FELDER) else tibble()
    list(votes = votes, votings = votings)
  })
})
votes <- map(abst_daten, "votes") |> bind_rows()
votings <- map(abst_daten, "votings") |> bind_rows() |>
  distinct(IdVote, PersonNumber, .keep_all = TRUE) # Duplikate in der Schnittstelle entfernen
rm(abst_daten)
message(nrow(votes), " Abstimmungen, ", nrow(votings), " Einzelstimmen")

# Geschäftsangaben (Typ, Titel, Urheber, Status); nur fehlende nachladen.
BUSINESS_FELDER <- "ID,BusinessShortNumber,BusinessTypeAbbreviation,BusinessTypeName,Title,SubmittedBy,BusinessStatusText,ResponsibleDepartmentAbbreviation"
geschaefte_pfad <- file.path(cache_dir, "geschaefte.rds")
geschaefte <- if (file.exists(geschaefte_pfad)) readRDS(geschaefte_pfad) else tibble(ID = integer())
neu <- in_paketen(setdiff(votes$BusinessNumber, geschaefte$ID), 50, "Business", "ID", BUSINESS_FELDER)
geschaefte <- bind_rows(geschaefte, neu)
saveRDS(geschaefte, geschaefte_pfad)

# Zuteilung zu (A) oder (B). Bei Pa. Iv. entscheidet die Bedeutung von Ja/Nein:
# "Folge geben" gehört zu (A), alles andere betrifft den Entwurf und gehört zu (B).
folge_muster <- "Folge|donner suite|dare seguito"
votes <- votes |>
  left_join(geschaefte |> select(-BusinessShortNumber), by = c("BusinessNumber" = "ID")) |>
  mutate(
    zeit = ms_zeit(VoteEnd),
    jahr = as.integer(format(zeit, "%Y")),
    folge_geben = grepl(folge_muster, paste(MeaningYes, MeaningNo), ignore.case = TRUE),
    teil = case_when(
      BusinessTypeAbbreviation == "Pa. Iv." & folge_geben ~ "A",
      BusinessTypeAbbreviation == "Pa. Iv." ~ "B",
      BusinessTypeAbbreviation %in% vorstoss_typen ~ "A",
      BusinessTypeAbbreviation %in% br_typen ~ "B"
    )
  ) |>
  filter(!is.na(teil)) |>
  arrange(zeit, ID)
votings <- votings |>
  filter(IdVote %in% votes$ID) |>
  mutate(e = entscheid(Decision), ParlGroupCode = fraktion_code(coalesce(ParlGroupCode, "FRAKTIONSLOS")))


# ---------------------------------------------------------------------
# 4. Stimmverhältnisse pro Abstimmung
# ---------------------------------------------------------------------
pro_fraktion <- votings |>
  count(IdVote, ParlGroupCode, e) |>
  pivot_wider(names_from = e, values_from = n, values_fill = 0)
for (sp in c("Ja", "Nein", "Enthaltung", "nicht dabei")) if (!sp %in% names(pro_fraktion)) pro_fraktion[[sp]] <- 0L
pro_fraktion <- pro_fraktion |>
  mutate(Linie = linie(Ja, Nein, Enthaltung), JNE = paste(Ja, Nein, Enthaltung, sep = "/"))

# Reihenfolge der Fraktionen: bekannte zuerst, dann weitere nach Code.
codes <- unique(pro_fraktion$ParlGroupCode)
codes <- c(intersect(names(fraktion_kurz), codes), sort(setdiff(codes, names(fraktion_kurz))))

# Die eigene Fraktion fehlt hier, sie hat eigene, ausführlichere Spalten (glp_detail).
andere <- setdiff(codes, fraktion)
fraktionen_breit <- pro_fraktion |>
  filter(ParlGroupCode %in% andere) |>
  mutate(spalte = kurz(ParlGroupCode)) |>
  select(IdVote, spalte, Linie, JNE) |>
  pivot_wider(names_from = spalte, values_from = c(Linie, JNE), names_glue = "{spalte}_{.value}")
fraktionen_breit <- fraktionen_breit[c("IdVote", as.vector(rbind(paste0(kurz(andere), "_Linie"), paste0(kurz(andere), "_JNE"))))]
names(fraktionen_breit) <- sub("_JNE$", "_Ja/Nein/Enth", names(fraktionen_breit))

rat <- votings |>
  group_by(IdVote) |>
  summarise(NR_Ja = sum(e == "Ja"), NR_Nein = sum(e == "Nein"), NR_Enthaltung = sum(e == "Enthaltung"), .groups = "drop") |>
  mutate(Ergebnis = case_when(NR_Ja > NR_Nein ~ "angenommen (Ja)", NR_Nein > NR_Ja ~ "abgelehnt (Nein)", TRUE ~ "Stimmengleichheit"))

abweichende <- function(vorname, name, e, l) {
  k <- l %in% c("Ja", "Nein", "Enthaltung") & e %in% c("Ja", "Nein", "Enthaltung") & e != l
  if (!any(k)) return("")
  paste(sort(paste0(vorname[k], " ", name[k], " (", e[k], ")")), collapse = "; ")
}

glp_detail <- votings |>
  filter(ParlGroupCode == fraktion) |>
  group_by(IdVote) |>
  summarise(
    G_Ja = sum(e == "Ja"), G_Nein = sum(e == "Nein"), G_Enth = sum(e == "Enthaltung"), G_weg = sum(e == "nicht dabei"),
    G_Linie = linie(G_Ja, G_Nein, G_Enth),
    G_Abweichende = abweichende(FirstName, LastName, e, G_Linie),
    .groups = "drop"
  )

gleiche_linie <- pro_fraktion |>
  inner_join(glp_detail |> select(IdVote, G_Linie), by = "IdVote") |>
  filter(ParlGroupCode != fraktion, Linie == G_Linie, Linie %in% c("Ja", "Nein", "Enthaltung")) |>
  arrange(IdVote, match(ParlGroupCode, codes)) |>
  group_by(IdVote) |>
  summarise(G_gleich = paste(kurz(ParlGroupCode), collapse = ", "), .groups = "drop")

abst <- votes |>
  transmute(
    IdVote = ID, Teil = teil, Jahr = jahr, Session = SessionName, Datum = format(zeit, "%d.%m.%Y"),
    Geschaeft = BusinessShortNumber, Typ = BusinessTypeAbbreviation,
    Titel = coalesce(Title, BusinessTitle), Urheber = SubmittedBy, Departement = ResponsibleDepartmentAbbreviation,
    Status = BusinessStatusText, Vorlage = BillTitle,
    Gegenstand = gsub("\\s+", " ", Subject), Ja_bedeutet = MeaningYes, Nein_bedeutet = MeaningNo,
    Link_Curia = link_curia(BusinessNumber)
  ) |>
  left_join(rat, by = "IdVote") |>
  left_join(glp_detail, by = "IdVote") |>
  mutate(G_Siegerseite = case_when(
    G_Linie == "Ja" & NR_Ja > NR_Nein | G_Linie == "Nein" & NR_Nein > NR_Ja ~ "ja",
    G_Linie %in% c("Ja", "Nein") & NR_Ja != NR_Nein ~ "nein",
    TRUE ~ ""
  )) |>
  left_join(gleiche_linie, by = "IdVote") |>
  left_join(fraktionen_breit, by = "IdVote")
names(abst) <- sub("^G_", paste0(glp, "_"), names(abst))
names(abst) <- sub(paste0("^", glp, "_(weg)$"), paste0(glp, "_nicht_dabei"), names(abst))
names(abst) <- sub(paste0("^", glp, "_gleich$"), paste0("Gleiche_Linie_wie_", glp), names(abst))

einzel <- votings |>
  filter(ParlGroupCode == fraktion) |>
  inner_join(votes |> select(IdVote = ID, teil, jahr, zeit, Geschaeft = BusinessShortNumber, Gegenstand = Subject), by = "IdVote") |>
  arrange(zeit, IdVote, LastName) |>
  transmute(Teil = teil, Jahr = jahr, IdVote, Datum = format(zeit, "%d.%m.%Y"), Geschaeft,
            Gegenstand = gsub("\\s+", " ", Gegenstand), Name = paste(FirstName, LastName), Stimme = e)

legende <- votings |> distinct(ParlGroupCode) |> mutate(Kurzname = kurz(ParlGroupCode)) |> arrange(ParlGroupCode)


# ---------------------------------------------------------------------
# 5. (B) Verknüpfung mit dem Amtlichen Bulletin
# ---------------------------------------------------------------------
PROTOKOLL_FELDER <- "ID,IdSubject,VoteId,Type,MeetingDate,IdSession,SpeakerFullName,SpeakerFunction,ParlGroupAbbreviation,CantonAbbreviation,SortOrder,Text"
votes_b <- votes |> filter(teil == "B")
sess_b <- sessionen |> filter(ID %in% votes_b$IdSession)

protokoll <- map(seq_len(nrow(sess_b)), function(i) {
  s <- sess_b[i, ]
  mit_cache(sprintf("protokoll_N_%s.rds", s$ID), s$final, function() {
    message("  Bulletin Nationalrat ", s$SessionName)
    api("Transcript", sprintf("IdSession eq '%s' and MeetingCouncilAbbreviation eq 'N' and Type le 2", s$ID), PROTOKOLL_FELDER) |>
      mutate(Text = text_bereinigen(Text), IdSubject = as.numeric(IdSubject))
  })
}) |> bind_rows() |>
  mutate(ParlGroupAbbreviation = fraktion_code(ParlGroupAbbreviation))

# Abstimmungseinträge im Bulletin den Abstimmungen zuordnen (VoteId = RegistrationNumber).
bulletin_abst <- protokoll |>
  filter(Type == 2, !is.na(VoteId)) |>
  transmute(IdSession = as.integer(IdSession), RegistrationNumber = as.integer(VoteId), ProtokollID = ID) |>
  inner_join(votes_b |> select(IdVote = ID, IdSession, RegistrationNumber), by = c("IdSession", "RegistrationNumber")) |>
  distinct(ProtokollID, .keep_all = TRUE)

# Traktanden mit mindestens einer (B)-Abstimmung in Debattenblöcke teilen: ein Block
# beginnt mit dem ersten Votum nach einer Abstimmung; Abstimmungen ohne Votum
# dazwischen gehören zum selben Block.
subjekte <- protokoll |> filter(ID %in% bulletin_abst$ProtokollID) |> distinct(IdSubject) |> pull()
debatte <- protokoll |>
  filter(IdSubject %in% subjekte) |>
  arrange(IdSubject, SortOrder) |>
  group_by(IdSubject) |>
  mutate(
    block = 1 + cumsum(Type == 1 & lag(Type, default = 1L) == 2),
    Block = paste0(IdSubject, "-", block),
    vorher_praesidium = ifelse(lag(Type, default = 0L) == 1 & grepl("^(P|1VP|2VP)-", lag(SpeakerFunction)), lag(Text), NA)
  ) |>
  ungroup() |>
  left_join(bulletin_abst |> select(ProtokollID, IdVote), by = c("ID" = "ProtokollID"))

redner_label <- function(name, fr, fn) {
  rolle <- case_when(grepl("^BR-", fn) ~ "Bundesrat", grepl("^VPBR-", fn) ~ "Bundesrat",
                     grepl("^BPR-", fn) ~ "Bundespräsidium", grepl("^(P|1VP|2VP)-", fn) ~ "Ratspräsidium",
                     TRUE ~ kurz(fr))
  paste0(name, ifelse(is.na(rolle), "", paste0(" (", rolle, ")")))
}

block_redner <- debatte |>
  filter(Type == 1, !grepl("^(P|1VP|2VP)-", coalesce(SpeakerFunction, "")), !is.na(SpeakerFullName)) |>
  mutate(label = redner_label(SpeakerFullName, ParlGroupAbbreviation, SpeakerFunction)) |>
  group_by(Block) |>
  summarise(
    Redner_im_Block = paste(unique(label), collapse = "; "),
    Redner_GLP = paste(unique(label[ParlGroupAbbreviation %in% fraktion]), collapse = "; "),
    Anzahl_Voten = n(), .groups = "drop"
  )
names(block_redner) <- sub("_GLP$", paste0("_", glp), names(block_redner))

b_bulletin <- debatte |>
  filter(!is.na(IdVote)) |>
  transmute(IdVote, IdSubject, Block, Datum_Bulletin = datum_ch(MeetingDate),
            Praesidium_vor_Abstimmung = kuerzen(vorher_praesidium, 2000), Resultat_Bulletin = Text,
            Link_Bulletin = link_bulletin(IdSubject)) |>
  distinct(IdVote, .keep_all = TRUE) |>
  left_join(block_redner, by = "Block")

abst_b <- abst |>
  filter(Teil == "B") |>
  left_join(b_bulletin, by = "IdVote") |>
  relocate(Praesidium_vor_Abstimmung, Resultat_Bulletin, .after = Nein_bedeutet)
message("(B): ", sum(!is.na(abst_b$Block)), " von ", nrow(abst_b), " Abstimmungen mit dem Bulletin verknüpft")


# ---------------------------------------------------------------------
# 6. (B) Debatten als Markdown: Voten mit den Abstimmungen an Ort und Stelle
# ---------------------------------------------------------------------
fraktionen_text <- pro_fraktion |>
  mutate(rang = match(ParlGroupCode, codes)) |>
  arrange(IdVote, rang) |>
  group_by(IdVote) |>
  summarise(txt = paste0(kurz(ParlGroupCode), " ", Linie, " (", JNE, ")", collapse = " · "), .groups = "drop")

abst_box <- abst_b |>
  left_join(fraktionen_text, by = "IdVote") |>
  transmute(
    IdVote,
    box = paste0(
      "> **Abstimmung ", IdVote, "** (", Datum, ")  \n",
      ifelse(is.na(Vorlage) | Vorlage == "", "", paste0("> Vorlage: ", Vorlage, "  \n")),
      ifelse(is.na(Gegenstand) | Gegenstand == "", "", paste0("> Gegenstand: ", Gegenstand, "  \n")),
      "> Ja = ", coalesce(Ja_bedeutet, "?"), "; Nein = ", coalesce(Nein_bedeutet, "?"), "  \n",
      "> Ergebnis: ", NR_Ja, ":", NR_Nein, ":", NR_Enthaltung, ", ", Ergebnis, "  \n",
      "> ", glp, ": ", .data[[paste0(glp, "_Linie")]], " (", .data[[paste0(glp, "_Ja")]], "/", .data[[paste0(glp, "_Nein")]], "/",
      .data[[paste0(glp, "_Enth")]], ")",
      ifelse(.data[[paste0(glp, "_Abweichende")]] %in% c("", NA), "", paste0(", Abweichende: ", .data[[paste0(glp, "_Abweichende")]])), "  \n",
      "> Fraktionen: ", txt
    )
  )

# Jedes Traktandum dem Geschäft seiner ersten (B)-Abstimmung zuordnen.
subjekt_info <- debatte |>
  filter(!is.na(IdVote)) |>
  left_join(votes_b |> select(IdVote = ID, BusinessNumber, BusinessShortNumber, Title, BusinessTitle, BusinessTypeAbbreviation, zeit), by = "IdVote") |>
  arrange(zeit) |>
  group_by(IdSubject) |>
  summarise(Geschaeft = first(BusinessShortNumber), BusinessNumber = first(BusinessNumber), Titel = first(coalesce(Title, BusinessTitle)),
            Typ = first(BusinessTypeAbbreviation), erste = min(zeit), letzte_sort = max(SortOrder),
            MeetingDate = first(MeetingDate), IdSession = first(IdSession), .groups = "drop") |>
  left_join(sessionen |> transmute(IdSession = as.character(ID), SessionName), by = "IdSession")

md_subjekt <- debatte |>
  inner_join(subjekt_info |> select(IdSubject, letzte_sort), by = "IdSubject") |>
  filter(SortOrder <= letzte_sort, !(Type == 1 & (is.na(Text) | Text == ""))) |>
  left_join(abst_box, by = "IdVote") |>
  mutate(zeile = case_when(
    Type == 2 & !is.na(box) ~ box,
    Type == 2 ~ paste0("> Abstimmung (andere Vorlage): ", Text),
    TRUE ~ paste0("**", redner_label(SpeakerFullName, ParlGroupAbbreviation, SpeakerFunction), ":** ", Text)
  )) |>
  group_by(IdSubject) |>
  summarise(inhalt = paste(zeile, collapse = "\n\n"), .groups = "drop") |>
  inner_join(subjekt_info, by = "IdSubject") |>
  arrange(erste) |>
  mutate(text = paste0(
    "## ", Geschaeft, " ", Titel, " (", Typ, ")\n\n",
    "Nationalrat, ", datum_ch(MeetingDate), ", ", SessionName, " · Bulletin: ", link_bulletin(IdSubject),
    " · Curia Vista: ", link_curia(BusinessNumber), "\n\n",
    inhalt
  ), jahr = as.integer(substr(MeetingDate, 1, 4)), session = SessionName)


# ---------------------------------------------------------------------
# 7. (C) Voten der GLP-Ratsmitglieder
# ---------------------------------------------------------------------
VOTEN_FELDER <- "ID,IdSubject,PersonNumber,MeetingCouncilAbbreviation,MeetingDate,IdSession,SpeakerFullName,SpeakerFunction,CantonAbbreviation,SortOrder,Text"
sess_c <- sessionen |> filter(jahr >= jahr_ab_voten)
voten <- map(seq_len(nrow(sess_c)), function(i) {
  s <- sess_c[i, ]
  mit_cache(sprintf("voten_%s_%s.rds", fraktion, s$ID), s$final, function() {
    message("  Voten ", glp, " ", s$SessionName)
    api("Transcript", sprintf("IdSession eq '%s' and ParlGroupAbbreviation eq '%s' and Type eq 1", s$ID, fraktion), VOTEN_FELDER) |>
      mutate(Text = text_bereinigen(Text), IdSubject = as.numeric(IdSubject))
  })
}) |> bind_rows()

if (praesidium_bei_c_weglassen) {
  # Sitzungsleitung erkennt man an der Funktion (P, 1VP, 2VP) zusammen mit dem
  # Kopf "Präsidentin (Name, ...)"; Vizepräsidien, die vom Pult aus sprechen,
  # behalten ihre Voten.
  voten <- voten |> filter(!(grepl("^(P|1VP|2VP)-", coalesce(SpeakerFunction, "")) &
                               grepl("(Präsident|Président|Presidente)\\S*\\s*\\(", Text)))
}
voten <- voten |> filter(Text != "")

# Geschäfte zu den Traktanden (SubjectBusiness), nur fehlende nachladen.
sb_pfad <- file.path(cache_dir, "subject_geschaefte.rds")
sb <- if (file.exists(sb_pfad)) readRDS(sb_pfad) else tibble(IdSubject = numeric())
sb_neu <- in_paketen(setdiff(voten$IdSubject, sb$IdSubject), 50, "SubjectBusiness", "IdSubject", "IdSubject,BusinessNumber,BusinessShortNumber,Title")
if (nrow(sb_neu)) sb <- bind_rows(sb, sb_neu |> mutate(IdSubject = as.numeric(IdSubject)))
saveRDS(sb, sb_pfad)

sb_kurz <- sb |>
  group_by(IdSubject) |>
  summarise(Geschaefte = paste(BusinessShortNumber, collapse = "; "),
            Titel = paste(unique(Title), collapse = "; "),
            BusinessNumber = first(BusinessNumber), .groups = "drop")

voten_c <- voten |>
  left_join(sb_kurz, by = "IdSubject") |>
  left_join(sessionen |> transmute(IdSession = as.character(ID), Session = SessionName), by = "IdSession") |>
  arrange(MeetingDate, IdSubject, SortOrder) |>
  transmute(
    Jahr = as.integer(substr(MeetingDate, 1, 4)), Datum = datum_ch(MeetingDate), Session, Rat = rat_name(MeetingCouncilAbbreviation),
    Name = SpeakerFullName, PersonNumber, Kanton = CantonAbbreviation, Funktion = SpeakerFunction,
    Geschaefte, Titel, IdSubject, Link_Bulletin = link_bulletin(IdSubject),
    Link_Curia = ifelse(is.na(BusinessNumber), NA, link_curia(BusinessNumber)), Text
  )

md_votum <- function(d) paste0(
  "### ", coalesce(d$Geschaefte, "ohne Geschäft"), " ", coalesce(d$Titel, ""), "\n\n",
  "- ", d$Name, ", ", d$Rat, ", ", d$Datum, " (", d$Session, ")\n",
  "- Bulletin: ", d$Link_Bulletin, "\n\n", d$Text
)


# ---------------------------------------------------------------------
# 8. Export
# ---------------------------------------------------------------------
abst_a <- abst |> filter(Teil == "A") |> select(-Teil, -Vorlage)
schreibe_csv(abst_a, "A_vorstoesse_abstimmungen", abst_a$Jahr)
schreibe_csv(einzel |> filter(Teil == "A") |> select(-Teil), paste0("A_vorstoesse_einzelstimmen_", glp))

schreibe_csv(abst_b |> select(-Teil), "B_vorlagen_abstimmungen", abst_b$Jahr)
schreibe_csv(einzel |> filter(Teil == "B") |> select(-Teil), paste0("B_vorlagen_einzelstimmen_", glp),
             einzel$Jahr[einzel$Teil == "B"])
schreibe_md_jahre(md_subjekt |> select(jahr, session, text), "B_vorlagen_debatten",
                  "# Debatten im Nationalrat zu Vorlagen des Bundesrates und Entwürfen aus Pa. Iv., %s")

schreibe_csv(voten_c, paste0("C_voten_", glp), voten_c$Jahr)
schreibe_md_jahre(
  voten_c |> mutate(text = md_votum(voten_c)) |> group_by(jahr = Jahr, session = Session) |>
    summarise(text = paste(text, collapse = "\n\n---\n\n"), .groups = "drop") |>
    left_join(sessionen |> select(session = SessionName, start), by = "session") |> arrange(start),
  paste0("C_voten_", glp), paste0("# Voten von ", glp, "-Ratsmitgliedern, %s")
)
personen_dir <- file.path(export_dir, paste0("C_voten_", glp, "_personen"))
unlink(personen_dir, recursive = TRUE)
dir.create(personen_dir, showWarnings = FALSE)
for (p in sort(unique(voten_c$Name))) {
  d <- voten_c[voten_c$Name == p, ]
  writeLines(c(paste0("# Voten von ", p, " seit ", jahr_ab_voten), "", paste(md_votum(d), collapse = "\n\n---\n\n")),
             file.path(personen_dir, paste0(dateiname(p), ".md")), useBytes = TRUE)
}

write_csv(legende, file.path(export_dir, "Fraktionen_Legende.csv"))

message("\nFertig. Export in ", normalizePath(export_dir), ":")
dateien <- list.files(export_dir, recursive = TRUE, full.names = TRUE)
print(data.frame(Datei = sub(paste0(normalizePath(export_dir), "/?"), "", normalizePath(dateien)),
                 MB = round(file.size(dateien) / 1e6, 2)), row.names = FALSE)


# ---------------------------------------------------------------------
# 9. SQLite-Datenbank (output_dir/parlament.sqlite)
# ---------------------------------------------------------------------
# Alles in einer Datei, per SQL abfragbar (Claude Code/Cowork, DB Browser for
# SQLite, R, Python). Die Datei wird bei jedem Lauf neu aufgebaut; die Daten
# kommen aus dem Cache, das dauert etwa eine Minute.
#
# Tabellen:
#   abstimmungen      eine Zeile pro Abstimmung (Teil A oder B), mit Bedeutung
#                     von Ja/Nein, Resultat, GLP im Detail und Bulletin-Angaben
#   fraktionsstimmen  eine Zeile pro Abstimmung und Fraktion (Linie, Ja, Nein, ...)
#   einzelstimmen     eine Zeile pro Abstimmung und Ratsmitglied
#   personen          Namen zu PersonNumber
#   geschaefte        Typ, Titel, Urheber, Status der Geschäfte
#   debatten          Bulletin-Einträge zu (B), Voten und Abstimmungen in Reihenfolge
#   voten_glp         alle Voten von GLP-Ratsmitgliedern (C)
#   debatten_fts, voten_glp_fts  Volltextindizes (FTS5)
#
# Beispiele:
#   -- GLP-Linie bei allen Gesamtabstimmungen 2026
#   SELECT Datum, Geschaeft, Titel, GLP_Linie, NR_Ja, NR_Nein FROM abstimmungen
#   WHERE Jahr = 2026 AND Gegenstand = 'Gesamtabstimmung';
#   -- Wo stimmten GLP und FDP unterschiedlich?
#   SELECT a.Datum, a.Geschaeft, a.Gegenstand, a.GLP_Linie, f.Linie AS FDP
#   FROM abstimmungen a JOIN fraktionsstimmen f ON f.IdVote = a.IdVote AND f.Fraktion = 'RL'
#   WHERE a.GLP_Linie IN ('Ja','Nein') AND f.Linie IN ('Ja','Nein') AND a.GLP_Linie <> f.Linie;
#   -- GLP-Voten zu einem Stichwort
#   SELECT v.Datum, v.Name, v.Geschaefte, snippet(voten_glp_fts, 0, '[', ']', ' ... ', 20)
#   FROM voten_glp_fts JOIN voten_glp v ON v.rowid = voten_glp_fts.rowid
#   WHERE voten_glp_fts MATCH 'Netto* AND Null' ORDER BY v.Datum_ISO;
if (sqlite_export) {
  sqlite_pfad <- file.path(output_dir, "parlament.sqlite")
  tmp_pfad <- paste0(sqlite_pfad, ".neu")
  unlink(tmp_pfad)
  con <- DBI::dbConnect(RSQLite::SQLite(), tmp_pfad)

  zusatz <- votes |> transmute(IdVote = ID, Datum_ISO = format(zeit, "%Y-%m-%d"), Zeit = format(zeit, "%H:%M"), BusinessNumber)
  db_abst <- bind_rows(abst |> filter(Teil == "A"), abst_b) |>
    select(-matches("_(Linie|Ja/Nein/Enth)$") & !starts_with(paste0(glp, "_"))) |>
    bind_cols(bind_rows(abst |> filter(Teil == "A"), abst_b) |> select(starts_with(paste0(glp, "_")))) |>
    left_join(zusatz, by = "IdVote") |>
    relocate(Datum_ISO, Zeit, .after = Datum) |>
    relocate(BusinessNumber, .after = Geschaeft) |>
    arrange(Datum_ISO, Zeit, IdVote)

  db_fraktionen <- pro_fraktion |>
    transmute(IdVote, Fraktion = ParlGroupCode, Fraktion_Name = kurz(ParlGroupCode),
              Linie, Ja, Nein, Enthaltung, nicht_dabei = `nicht dabei`)

  db_einzel <- votings |> transmute(IdVote, PersonNumber, Fraktion = ParlGroupCode, Stimme = e)

  db_personen <- bind_rows(
    votings |> distinct(PersonNumber, Vorname = FirstName, Nachname = LastName),
    voten |> distinct(PersonNumber, Name = SpeakerFullName)
  ) |>
    group_by(PersonNumber) |>
    summarise(Vorname = first(na.omit(Vorname)), Nachname = first(na.omit(Nachname)),
              Name_Bulletin = first(na.omit(Name)), .groups = "drop")

  db_debatten <- debatte |>
    transmute(ID, IdSubject, SortOrder, Block, Datum_ISO = format(as.Date(MeetingDate, "%Y%m%d")),
              Eintrag = ifelse(Type == 2, "Abstimmung", "Votum"), IdVote,
              Redner = SpeakerFullName, Fraktion = ParlGroupAbbreviation, Funktion = SpeakerFunction,
              Kanton = CantonAbbreviation, Text)

  db_voten <- voten_c |>
    mutate(Datum_ISO = format(as.Date(Datum, "%d.%m.%Y")), .after = Datum)

  DBI::dbWithTransaction(con, {
    DBI::dbWriteTable(con, "abstimmungen", db_abst)
    DBI::dbWriteTable(con, "fraktionsstimmen", db_fraktionen)
    DBI::dbWriteTable(con, "einzelstimmen", db_einzel)
    DBI::dbWriteTable(con, "personen", db_personen)
    DBI::dbWriteTable(con, "geschaefte", geschaefte)
    DBI::dbWriteTable(con, "debatten", db_debatten)
    DBI::dbWriteTable(con, "voten_glp", db_voten)
    DBI::dbWriteTable(con, "fraktionen", legende)

    for (sql in c(
      "CREATE UNIQUE INDEX ix_abst ON abstimmungen (IdVote)",
      "CREATE INDEX ix_abst_geschaeft ON abstimmungen (Geschaeft)",
      "CREATE INDEX ix_abst_datum ON abstimmungen (Datum_ISO)",
      "CREATE INDEX ix_fr ON fraktionsstimmen (IdVote, Fraktion)",
      "CREATE INDEX ix_einzel_vote ON einzelstimmen (IdVote)",
      "CREATE INDEX ix_einzel_person ON einzelstimmen (PersonNumber)",
      "CREATE UNIQUE INDEX ix_personen ON personen (PersonNumber)",
      "CREATE UNIQUE INDEX ix_geschaefte ON geschaefte (ID)",
      "CREATE INDEX ix_debatten ON debatten (IdSubject, SortOrder)",
      "CREATE INDEX ix_debatten_vote ON debatten (IdVote)",
      "CREATE INDEX ix_voten_name ON voten_glp (Name)",
      "CREATE VIRTUAL TABLE debatten_fts USING fts5(Text, Redner, content = 'debatten', content_rowid = 'rowid', tokenize = 'unicode61 remove_diacritics 2')",
      "INSERT INTO debatten_fts (debatten_fts) VALUES ('rebuild')",
      "CREATE VIRTUAL TABLE voten_glp_fts USING fts5(Text, Name, Geschaefte, Titel, content = 'voten_glp', content_rowid = 'rowid', tokenize = 'unicode61 remove_diacritics 2')",
      "INSERT INTO voten_glp_fts (voten_glp_fts) VALUES ('rebuild')"
    )) DBI::dbExecute(con, sql)
  })
  DBI::dbDisconnect(con)

  unlink(sqlite_pfad)
  if (file.exists(sqlite_pfad) || !file.rename(tmp_pfad, sqlite_pfad)) {
    message("parlament.sqlite ist noch geöffnet (z.B. im DB Browser). Neue Version liegt in ", tmp_pfad)
  } else {
    message("SQLite: ", normalizePath(sqlite_pfad), " (", round(file.size(sqlite_pfad) / 1e6), " MB)")
  }
}

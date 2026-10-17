# Live-API-Spike — Findings (2026-07-06)

> Ergebnis des §9-Spikes gegen die GENESIS-REST-API, Teil 2 mit registriertem
> Token. Fixtures in `raw/` (ZIPs entpackt in `raw/extracted/`), reproduzierbar
> via `capture.sh` (liest `.env`). Prosa DE, technische Begriffe EN.

## 1. 🔴 Gastzugang ist tot → Auth-Strategie neu (entschieden)

`GAST`/`GAST` (und komplett anonyme Requests) funktionieren nur noch für:

- `helloworld/whoami` (GET, reiner Connectivity-Check)
- `helloworld/logincheck`
- `find/find` (!) — Discovery geht weiterhin ohne Account

**Alles andere — `catalogue/*`, `metadata/*`, `data/*` — liefert Error `Code 15`**,
unabhängig vom `area`-Parameter, auf **allen drei Portalen** (destatis,
Regionalstatistik, Zensus 2022). pystatis bestätigt: registrierte User only.

**Entscheidung (User, 2026-07-06):** Kein Zero-Friction-Trial mehr — ehrliche
Story: kostenloser Account erforderlich. README/Repo liefert Beispiele zum
Anschauen ohne Account; `find` bleibt account-frei nutzbar. Token via `.env`
(`GENESIS_TOKEN`).

## 2. Auth: Token-as-Username **live verifiziert** ✅

- POST mit HTTP-Headern `username: <token>` / `password:` (leer) → funktioniert
  für alle Services (destatis kennt Token-Auth entgegen pystatis-README, die
  Token nur für Zensus nennt).
- Fehlermeldung bei falschen Creds erwähnt explizit „Nutzernamen oder Ihren Token".
- `area=free` und `area=all` funktionieren beide mit registriertem Token
  (`Parameter`-Echo zeigt Label „Alle" für `all`).
- Responses maskieren Creds im `Parameter`-Echo — **aber `logincheck` echot den
  Token im Klartext im `Username`-Feld** → `capture.sh` redigiert das im Fixture.
- Parallel-Limit auch für registrierte User: **3** (wie GAST; destatis).

## 3. Base-URL geändert

`www-genesis.destatis.de` → **307 Redirect** → `genesis.destatis.de`.
POST-Redirect = Body-Drop-Risiko → **direkt `https://genesis.destatis.de/genesisWS/rest/2020/`.**
Regionalstatistik: `https://www.regionalstatistik.de/genesisws/rest/2020/`
(kleingeschriebenes `genesisws`). Zensus: `https://ergebnisse.zensus2022.de/api/rest/2020/`.

## 4. 🔴 ffcsv sieht KOMPLETT anders aus als in DECISIONS §5 dokumentiert

Die Doku-Annahme (deutsche Header `Statistik_Code;…;1_Merkmal_Code;…` + breite
Wertspalten `BEV013__Zuzuege__Anzahl`) ist **veraltet**. Realität (2026):

```
statistics_code;statistics_label;time_code;time_label;time;
1_variable_code;1_variable_label;1_variable_attribute_code;1_variable_attribute_label;
…(2_, 3_ je nach Tabelle)…;
value;value_unit;value_variable_code;value_variable_label
```

- **Bereits long/tidy!** Eine Zeile pro Measure (`value_variable_code` +
  `value` + `value_unit`). Kein Melt nötig — §6.1-Schema ist im Wesentlichen
  Rename + Typisierung + Pivot der Dimensionsspalten.
- Header englisch/snake_case, unabhängig von `language`.
- **UTF-8 BOM** am Dateianfang, Semikolon-Delimiter, **kein Quoting** beobachtet.
- **Auslieferung als ZIP** (ein Archiv, eine Datei `<code>_<ts>_<lang>_flat.csv`) —
  Content ist NICHT direkt CSV. Parser: Zip-Unwrap zuerst (pystatis macht dasselbe).

## 5. 🔴 Zahlenformat hängt an `language`!

- `language=de` → Dezimal**komma** (`0,000`, `2,3`), kein Tausenderpunkt beobachtet.
- `language=en` → Dezimal**punkt** (`0.000`).
- Kein Fall von Tausendertrennern in ffcsv gesichtet (anders als im alten Format).
- Parser-Optionen: value-Spalte als String lesen + language-abhängig casten.

## 6. Zeit-Encoding: Perioden sind VARIABLEN, nicht Zeitwerte

- `time` trägt **immer das Jahr** (int) — außer bei Stichtags-Statistiken
  (`time_code=STAG`): dort volles Datum (`2023-12-31`).
- Monat/Quartal/Halbjahr stecken als **normale Variable** in den Dimensionsspalten
  (`MONAT`/`MONAT03`, `QUARTG`/`QUART4`, `HALBJA`/`HALBJH1`+`HALBJH2` — letzteres
  im Review live bestätigt via 61243-0001).
- **Konsequenz für §6.1 `time_start`/`freq`:** Ableitung = `time` (+ ggf.
  `MONAT*`/`QUART*`-Variable erkennen und in die Periode falten). `freq` ergibt
  sich aus time_code + vorhandenen Periodenvariablen (A/Q/M + Stichtag).

## 7. Weitere Parser-Gotchas (live gesichtet)

- **Marker im value-Feld:** `-` (nichts vorhanden), `...` (noch nicht verfügbar),
  `.` (unbekannt/geheim). `/` und `x` noch nicht in Fixtures — Mapping trotzdem
  vorsehen (offizielle Zeichenliste in `docs/GENESIS-Webservices_Einfuehrung.pdf`).
- **„Insgesamt"-Zeilen haben leeren attribute_code:** `GES;Geschlecht;;Insgesamt`
  → leerer String ≠ null ≠ Code; explizit behandeln (z. B. `_TOTAL`-Sentinel).
- **🔴 PREIS1-Landmine (61111-0002):** Monats- und Jahresveränderung des VPI sind
  in ffcsv **ununterscheidbar** — identischer `value_variable_code` (PREIS1),
  identische Unit (%), identisches (kaputtes) Label („in"). Zwei semantisch
  verschiedene Measures, gleiche Schlüssel, unterschiedliche Werte.
  → Der §7.1-Kardinalitäts-Check (Uniqueness auf vollem Key) MUSS im Parser/Fetch
  laufen, nicht erst beim Join: fail loud bei Key-Duplikaten.
- **Ohne `startyear` kommt nur die NEUESTE Periode**, nicht alles (12411-0013:
  nur 2025-12-31). „Alles" = explizit `startyear=1950` o. ä. setzen.
- **Labels können mehrdeutig/kaputt sein** (s. PREIS1 „in") → Codes sind die
  verlässliche Währung, Labels nur Anzeige (bestätigt §6.7-Call Nr. 2).

## 7a. Review-Funde (2026-07-06, extern verifiziert)

- **`language`: nur `de`/`en` existieren.** Ungültige Werte (z. B. `fr`) beantwortet
  die API **stillschweigend mit einer deutschen Datei** — der Membername im ZIP
  (`…_de_flat.csv`) ist die Wahrheit über den Inhalt. Client: Sprache als Enum,
  Parser: Mismatch zwischen angefordertem und geliefertem `lang` = fail loud.
- **`Status.Code 22` (Type „Warnung") = Server hat ungültige Parameter STILL
  angepasst** („…wurde angepasst, um den Service starten zu können") — z. B.
  `area=quatsch` → `Alle`. Wird als Fehler behandelt (silent repair widerspricht
  dem Fail-loud-Prinzip).
- Ungültige `regionalvariable`/`classifyingvariable1`-Werte können trotzdem eine
  ZIP-Antwort liefern → clientseitige Validierung nötig, wenn diese Filter kommen (M2).

## 8. Response-/Fehler-Taxonomie (drei Formate!)

1. **Erfolg:** Envelope `Ident/Status(Code 0)/Parameter/Copyright/Payload`.
   Leeres `find`-Ergebnis = `Code 0` + `Tables: null` (nicht `[]`).
2. **Transport-/Auth-Fehler:** FLACH, ohne Envelope:
   `{"Code":15,"Content":"…","Type":"ERROR"}`.
3. **Fachliche Fehler im Envelope:** z. B. Job-Schwelle:
   `Status.Code 98`, `Type: "Fehler"` (dt.!), Content „Tabelle ist zu gross …
   job=true (REST) …". `Type`-Werte sind inkonsistent (`ERROR` vs `Fehler`
   vs `Information`).
4. `logincheck` hat ein viertes Format: `{"Status":"<text>","Username":"…"}`.

## 9. Job-Mechanik (live verifiziert bis Code 98)

- 42153-0001 ab 1991 (Monats-Produktionsindex) → **`Status.Code 98`** ✅
- 12411-0013 mit `startyear=2020` (~5,8 MB CSV, ~90k Zeilen) läuft noch synchron
  durch — Schwelle liegt also spürbar über „ein paar MB".
- **Aber:** 31111-0104 (BL × 17 × 4 × 12 Dimensionen) triggert Code 98 schon ab
  ~3 Jahren; 2 Jahre laufen synchron. Schwelle scheint an der *Zellenzahl vor
  Slicing* zu hängen, nicht am Ergebnisvolumen. Praxis: multidimensionale
  Länder-Tabellen jahresweise holen.
- Restpfad (job=true → `catalogue/jobs` → `data/resultfile`) noch offen (M1).

## 9a. 🔴 Transienter „kein Datenquader"-Fehler (API-Status -1)

Live beobachtet (2026-07-06 abends): sämtliche `data/tablefile`-Abrufe der
Statistik 12411 schlugen mit `Status.Code -1` fehl („…wurde kein Datenquader
gefunden! (Keine Datenquader oder Zeitscheibe nach PTable)"), obwohl
`metadata/table` weiter funktionierte und dieselbe Tabelle (12411-0013)
Stunden zuvor erfolgreich geliefert wurde. Interpretation: API-seitiger
Datenbestand-Rebuild (z. B. Einspielen neuer Zeitscheiben). **Konsequenz:**
-1 „kein Datenquader" ≠ „Tabelle existiert nicht" — Client gibt Retry-Hinweis
(implementiert in `client.py`).

## 10. Captured Fixtures (`raw/`)

| Datei | Inhalt |
|---|---|
| `helloworld_*` | Connectivity, GAST- & Token-logincheck (Token redigiert) |
| `find_*.json` | find: Treffer, Statistiken, leeres Ergebnis (`Tables: null`) |
| `error_code15_*` | flacher Auth-Fehler |
| `error_logincheck_badcreds.json` | Bad-Creds-Text (erwähnt Token) |
| `catalogue_*` / `metadata_*` | Navigation + Tabellenstruktur (43312-0001, 12411-0013) |
| `tablefile_*.zip` | ffcsv-Golden-Matrix: monatlich (de+en), jährlich, quartalsweise, multidim/Stichtag, VPI, Default-Periode |
| `probe_job_threshold_code98.json` | Job-Schwelle (Envelope-Fehler 98) |
| `extracted/*.csv` | entpackte Flat-CSVs |

## 10a. `find category=all` verliert Volltexttreffer (2026-10-17)

Die offizielle [Webservice-Dokumentation, §2.3.1](https://genesis.destatis.de/datenbank/online/docs/GENESIS-Webservices_Introduction.pdf)
führt `all` als gültigen Default. Live liefert `term=stromerzeugung` damit
jedoch leere Listen (Status 0, bei `pagelength=20` und `100`). Die gezielten
Kategorien liefern dagegen 9 Tabellen, 4 Statistiken und 4 Merkmale.
Eine Codesuche nach `43312` funktioniert auch mit `all`.

Die CLI fragt für `--category all` deshalb die vier unterstützten Kategorien
sequenziell ab und kombiniert die Listen. Eine explizite Einzelkategorie
bleibt ein Request. Fehler einer Teilabfrage werden weitergegeben, damit
ein unvollständiges Ergebnis nicht als vollständige Suche ausgegeben wird.

## 11. Offene Punkte (nicht mehr Spike-blocking → M1-Backlog)

- [ ] Job-Pfad zu Ende: `job=true` → poll `catalogue/jobs` → `data/resultfile`
- [ ] Marker `/` und `x` in freier Wildbahn finden (oder aus PDF-Doku übernehmen)
- [ ] `area`-Semantik `free` vs `all` bei Objekten, die nicht öffentlich sind
- [ ] AGS-5/8-Fixtures (braucht Regionalstatistik-Account, separate Registrierung)
- [ ] `pagelength`-Verhalten bei catalogue/find (Paging-Contract)

---
name: destatis-data
description: >
  Fetch and combine German official statistics (destatis GENESIS) via the
  destatis CLI. Use whenever a task needs German official data: population,
  energy, emissions, prices/CPI, GDP, construction, transport — especially
  when tables must be joined, deflated, or indexed. Trigger words: destatis,
  GENESIS, amtliche Statistik, Statistisches Bundesamt, German statistics,
  Energiewende, VPI/CPI Deutschland.
---

# German official statistics via `destatis` CLI

You have `destatis` (install: `uv tool install destatis-cli`, or run via
`uvx destatis-cli`). It turns the GENESIS API into tidy Parquet files on disk
plus compact JSON summaries on stdout. **Analyze data by writing code against
the Parquet files (polars/duckdb) — never by pasting bulk data into context.**

## Setup / auth

- No account needed: `catalog` and `version` (offline), `find` (live API),
  and the local helpers `join`, `deflate`, `index` on existing fetch files.
  If the user already supplied Parquet files from `destatis fetch`, work on
  those — do not ask for credentials.
- Account needed: `tables`, `metadata`, `fetch`. Register for free at
  https://genesis.destatis.de, create an API token in the profile, export it
  as `GENESIS_TOKEN` (or set `GENESIS_USERNAME`/`GENESIS_PASSWORD`); a `.env`
  file in the working directory is read too (real environment variables take
  precedence).
- Missing/invalid credentials → exit code 4 with a JSON error on stderr.
  Tell the user to register — do not retry.

## Workflow: finden → verstehen → abrufen

```bash
destatis catalog --topic energie        # 1a. curated catalog (59 tables, DE+EN, offline)
destatis catalog --search "heat pump"
destatis find fernwärme                 # 1b. full-text search — GERMAN terms only!
destatis tables '43312*'                # 1c. all tables of a statistic + time coverage
destatis metadata 43312-0001            # 2. structure BEFORE fetching: variables, measures, time range
destatis fetch 43312-0001 --startyear 2018   # 3. data → ./genesis-data/*.parquet
```

- Table codes: `12345-0001` = statistic `12345`, table `0001`. Higher table
  numbers often mean finer regional depth (Bundesländer/Kreise variants).
- `find` only understands German terms ("stromerzeugung", not "power
  generation"); umlauts are transliterated for you (ä→ae …). The catalog is
  bilingual but small — prefer it for orientation; an empty catalog result
  just means "not curated", go on with `find`.
- By default, `find` searches tables, statistics, variables and cubes with
  four sequential requests. GENESIS `category=all` can miss full-text hits;
  the CLI queries each category explicitly. Use `--category tables` (or
  `statistics`, `variables`, `cubes`) to make just one request.
- **Always check `metadata` before a big fetch** — it shows dimensions and
  value counts, so you can predict result size and pick sensible year ranges.
  Its `updated` field is the date of the table *structure*, not of the data —
  a 2022 date on a table with 2026 data is normal. Coverage is `time.from/to`.

## fetch: what you get

`fetch` writes the full table to disk and prints ONLY a JSON summary
(title, rows, time_range, dimensions with cardinalities, measures with units,
flags, null_count, provenance, output_file, 8 preview rows). Read the summary;
load the Parquet in code for actual analysis.

Canonical long schema (one row per measure value):

| column | meaning |
|---|---|
| `region_code`, `region_label` | normalized regional key (AGS: 2=Land, 5=Kreis, 8=Gemeinde; `DG`=Deutschland) |
| `time_start` (date), `freq` (`A/Q/M/H`), `year` (int), `time_label` | canonical time. Monthly/quarterly/half-year tables have the period folded into `time_start` (`H` = half-year, e.g. electricity prices 61243-0001); `time_label` is the human-readable period ("Februar 2026") |
| `<DIM>`, `<DIM>_label` | one column pair per dimension, e.g. `ENRG07` |
| `measure_code`, `measure_label`, `value` (float, nullable), `unit`, `flag` | the measure, long format |

Semantics you must respect:
- **`value` null + `flag` set is NOT zero.** Flags: `-` (does not occur),
  `...` (not yet available), `.` (unknown/confidential), `/` (unreliable),
  `x` (blocked). Never impute 0 for `...`, `.`, `/`, `x` — report them as
  missing with reason. `-` means "nothing there": a true 0 for counts and
  quantities, but in price/index series it often marks periods before the
  series starts — never plot or average those as 0.
- **Withheld categories break sums.** When categories are mostly withheld
  (`.`/`/`/`x`), the summary's `warnings` names them and `withheld` lists
  them per measure with counts (e.g. raw lignite in power feed-in 43312-0001:
  103 of 105 months). Sums over that dimension then do NOT reach `_TOTAL` —
  check `withheld` before summing categories. If you show `_TOTAL − listed`,
  label it as derived ("withheld: DK, CH").
- **Hierarchy levels as separate columns.** Some tables put several levels of
  one classification in one block, e.g. CPI by purpose `61111-0004`: COICOP
  2/3/4/5-digit levels `CC13A2`…`CC13A5`. Each level is its own column and
  each row sets exactly ONE of them (the others are null); the summary lists
  them under `hierarchy_levels`. Pick one level (`filter(pl.col("CC13A5")
  .is_not_null())`) — never sum or rank across levels.
- **Some measures are not broken down by every dimension.** E.g. in GHG table
  `85111-0004` the totals EMS020–EMS028 have no industry; their `WZ08U1` is
  null (not `_TOTAL`). The summary lists them under `ungrouped_measures` —
  select those with the measure code, not with a dimension filter.
- **Region is not always in `region_code`.** Some tables carry places as an
  ordinary dimension (e.g. `BEORT1` in heating-oil prices `61241-0101`: cities,
  "Früheres Bundesgebiet", "Deutschland" mixed); `region_code` is then null.
  Such dimensions are hierarchies — never sum them, and check coverage per
  series (series in one table can start in different years).
- Totals carry the sentinel code `_TOTAL` (label "Insgesamt"). **Not every
  dimension has one** — check `df.select("<DIM>", "<DIM>_label").unique()`
  first. If `_TOTAL` exists, filter to it OR exclude it; mixing both
  double-counts.
- **No `_TOTAL` does NOT mean the categories are additive.** Many dimensions
  are hierarchies: parent categories sit next to their children with no
  sentinel (e.g. building type `BAUGB7`: `GBD-W` "Wohngebäude" next to
  `GBD-W-WO1` "Wohngebäude mit 1 Wohnung", …). Read the code-label pairs,
  pick ONE disjoint scope (usually the parent, e.g. `GBD-W`), and sum only
  categories that do not overlap. The helpers check keys and coverage, not
  meaning — they cannot detect this double-count for you.
- **Without `--startyear` you only get the latest time slice** (monthly
  tables: current year, future months flagged `...`). For history always set
  `--startyear`.
- **Server-side slicing** (fetch less, avoid the job threshold): use variable
  codes from `metadata`. `--regionalvariable DLAND --regionalkey 07,16`
  (regions, `*` wildcard), `--classify VAR=KEY` (repeatable, max 5, e.g.
  `--classify ENRG07=ENR-SOLAR`), `--timeslices N` (latest N periods only).
  Slices are recorded in provenance and change the deterministic output path.
  `_TOTAL` is the CLI's own sentinel, not an API key — `fetch` rejects it in
  `--classify`/`--regionalkey`. Fetch unfiltered and select totals locally
  (helpers: `--left-filter DIM=_TOTAL`, `--filter DIM=_TOTAL`). A
  `--classify` result still contains the `_TOTAL` row of that dimension next
  to the selected codes — filter before summing. If the server returns other
  codes outside the selection, the summary carries a `warnings` entry.
- `--language en` gives English labels (numbers are handled either way).

## Combining tables — ALWAYS use the guided helpers

The three dangerous operations are CLI subcommands with guardrails baked in.
**Never hand-write a regional join, deflation, or indexing in raw polars** —
the helpers fail loud on the known traps and record everything in provenance.
Free analysis (filtering, aggregation, ratios, charts) stays in polars/duckdb.

```bash
destatis join left.parquet right.parquet --out joined.parquet
destatis deflate nominal.parquet vpi.parquet --base-year 2020 --out real.parquet
destatis index series.parquet --base-year 2015 --out indexed.parquet
```

All three print a JSON summary (like `fetch`) and write Parquet with the full
provenance chain (inputs' provenance travels along) in the file metadata.
Helper inputs must be `fetch` artifacts; combine outputs are final — continue
in polars, they are rejected as helper inputs.

**`join`** — joins on `region_code` + time (`year` for annual/reporting date,
`time_start` otherwise). Each side must reduce to ONE unambiguous value per
key; the helper guides you there:
- multiple measures → `--left-measure CODE`; a measure with several units
  (CPI `PREIS1` has `%` and `2020=100`) → `--left-unit '2020=100'`.
- a dimension both tables share (e.g. energy source) → `--on DIM` keeps it as
  an additional join key and output column instead of filtering it away.
- leftover dimensions → `--left-filter DIM=CODE[,CODE…]` (repeatable) to pick
  attributes, or `--left-agg sum` to sum over the rest (only if additive!).
  Partial sums (some cells missing/confidential) come back with
  `flag="partial"`, all-missing groups stay null with `flag="missing"`.
  Everything is recorded in provenance. (Same options with `--right-*`.)
- value columns are named by measure code; override with
  `--left-name/--right-name`.
- Fails loud on: freq mismatch, AGS-level mismatch (2=Land, 5=Kreis,
  8=Gemeinde), unmatched left keys (lists them), duplicate keys. Warns on
  differing region-code sets (possible boundary changes, e.g. district reforms).
  Overrides `--allow-partial` / `--allow-level-mismatch` are possible but land
  visibly in provenance — use only deliberately, and say so in your report.

**`deflate`** — `real_value = value · D(base)/D(t)`. Deflator = CPI
`61111-0001` (annual) or `61111-0002` (monthly; needs
`--deflator-unit '2020=100'`). Refuses dimensionless targets (index/%/share),
fails loud on deflator gaps or missing base year. Report results as
"real, base year X" (the summary's `real_label`).
- **The CPI in GENESIS starts in 1991** — there is no consumer deflator for
  earlier years (old West-German "Lebenshaltung" indices are not in GENESIS).
  For longer targets use `--allow-partial`: the nominal history stays,
  `real_value` is null before 1991, and the override is recorded. Say so in
  the report instead of extrapolating.
- National-accounts tables (`81000-*`) already contain price-adjusted values
  (chain indices, e.g. `VGRPB5`) — use those for real output; don't deflate
  output or value added with the CPI.

**`index`** — adds `index_value` (base year = 100), computed per series
(region × remaining dimensions), never across groups; sub-annual series are
based on the base-year mean (all periods of the base year must be present).
Fails loud if the base year is missing, incomplete, null, or 0 for any series
(list included) — pick a fully covered base year, or narrow to the series you
want with `--filter` (an include-list; to drop a few bad series, pre-filter
in polars).

Known trap: `61111-0002` (monthly CPI) contains month-over-month AND
year-over-year change rates with identical keys — `fetch` fails loud on this
(exit 1, duplicate_key). Recovery: `fetch 61111-0002 --keep-duplicates`, then
select the duplicate-free index level in the helpers via
`--deflator-unit '2020=100'` (or `--left-unit`/`--right-unit`); the helpers
re-check cardinality, so the ambiguous change-rate rows can never slip into
a result.

## Reporting rules (non-negotiable)

- Every number you report must come from executed code or a fetch summary —
  never from memory or estimation.
- Cite provenance: table code, title, retrieved_at (all in the summary and
  embedded in the Parquet metadata under `destatis_cli_provenance`; read it
  with `json.loads(pl.read_parquet_metadata(path)["destatis_cli_provenance"])`).
- Show your work: which tables, which join keys, which transformations.
- Attribution is a license duty (dl-de/by-2-0): include
  "© Statistisches Bundesamt (Destatis)" wherever results are presented.

## Errors (JSON on stderr)

| exit | kind | do |
|---|---|---|
| 3 | not_found | check code via `catalog`/`find`/`tables` |
| 4 | auth | user must register / set `GENESIS_TOKEN` |
| 5 | limit | max 3 parallel requests — run fetches sequentially, retry |
| 6 | job_pending | table too big for sync fetch → narrow `--startyear`/`--endyear`, or slice with `--regionalkey`/`--classify`/`--timeslices` (multi-dim Länder tables often allow only 1–2 years per fetch; fetch year-wise and concat) |
| 7 | transient | portal hiccup (HTTP 404/5xx, network, timeout, "kein Datenquader"); the CLI already retried. Does NOT mean the table is missing — wait 1–2 min and retry (at most a few times); after a timeout, fetch a smaller slice |
| 7 | unavailable | the table has no data right now (metadata shows no time range — the portal is revising it; seen lasting hours). Don't retry-loop: tell the user, look for an alternative table, or try much later |
| 1 | parse_error | the table has a flat-file shape the parser does not know (a CLI bug) — tell the user with the table code (issue tracker in the hint); don't hand-parse around it |
| 1 | other kinds (`input`, `duplicate_key`, `time_mismatch`, …) | your call needs fixing — read the message and hint |

## Worked example: heat pumps in permitted new residential buildings by Bundesland (verified)

```bash
# The BL permits table exceeds the sync limit beyond ~2 years — fetch narrow:
destatis fetch 31111-0104 --startyear 2024 --endyear 2025 --out permits.parquet
destatis fetch 12411-0013 --startyear 2024 --out pop.parquet   # population by BL/sex/age
```

```python
# 1. Inspect code-label pairs BEFORE filtering or summing — never guess:
import polars as pl
permits = pl.read_parquet("permits.parquet")  # dims: BAUGB7, ENRVW1, ENRAT1 (see metadata)
for dim in ["BAUGB7", "ENRVW1", "ENRAT1"]:
    print(permits.select(dim, f"{dim}_label").unique().sort(dim))
# Findings:
# - BAUGB7 has NO _TOTAL but is a hierarchy: GBD-W (Wohngebäude) contains
#   GBD-W-WO1/-WO2/-WO3UM/-ETW/-WH; GBD-NW (Nichtwohngebäude) contains its own
#   subtypes. Summing over BAUGB7 would count buildings two or three times.
#   Scope: residential buildings → filter to the parent GBD-W only.
# - ENRVW1 has one code: ENR-HZG-PRM (primary heating energy).
# - ENRAT1 categories are disjoint energy sources: heat pumps =
#   ENR-GEOTH + ENR-UMWTH, which may be summed.
# - pop: GES and ALT103 both HAVE _TOTAL (filter to them).
```

```bash
# 2. Guided join (annual permits ↔ reporting-date population joins on `year`):
destatis join permits.parquet pop.parquet \
  --left-filter 'BAUGB7=GBD-W' --left-filter 'ENRVW1=ENR-HZG-PRM' \
  --left-filter 'ENRAT1=ENR-GEOTH,ENR-UMWTH' \
  --left-agg sum --left-name hp_permits \
  --right-filter 'GES=_TOTAL' --right-filter 'ALT103=_TOTAL' --right-name population \
  --out hp_join.parquet
# Summary: coverage_pct 100.0, join_key [region_code, year], null_counts 0.
# Germany-wide: 44,394 (2024) and 51,595 (2025) residential buildings with a
# heat pump as primary heating (data retrieved 2026-10-18).
```

```python
# 3. Free analysis on the joined file — check flags before reporting:
import polars as pl
result = pl.read_parquet("hp_join.parquet")
assert result["hp_permits_flag"].is_null().all()  # "partial" = some cells missing
result = result.with_columns(
    (pl.col("hp_permits") / pl.col("population") * 100_000).alias("per_100k")
)
```

Report `per_100k` as "permitted new residential buildings with heat pumps per
100,000 inhabitants" with source: "31111-0104 & 12411-0013, © Statistisches
Bundesamt (Destatis), dl-de/by-2-0, retrieved <retrieved_at>". Permits are not
installations or the building stock — say so.

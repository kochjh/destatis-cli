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

- `catalog` and `find` work without an account. Everything else needs a free
  destatis account: register at https://www-genesis.destatis.de, create an
  API token in the profile, export it as `GENESIS_TOKEN` (or set
  `GENESIS_USERNAME`/`GENESIS_PASSWORD`); a `.env` file in the working
  directory is read too (real environment variables take precedence).
- Missing/invalid credentials → exit code 4 with a JSON error on stderr.
  Tell the user to register — do not retry.

## Workflow: finden → verstehen → abrufen

```bash
destatis catalog --topic energie        # 1a. curated catalog (55 tables, DE+EN, offline)
destatis catalog --search "heat pump"
destatis find fernwärme                 # 1b. full-text search — GERMAN terms only!
destatis tables '43312*'                # 1c. all tables of a statistic + time coverage
destatis metadata 43312-0001            # 2. structure BEFORE fetching: variables, measures, time range
destatis fetch 43312-0001 --startyear 2018   # 3. data → ./genesis-data/*.parquet
```

- Table codes: `12345-0001` = statistic `12345`, table `0001`. Higher table
  numbers often mean finer regional depth (Bundesländer/Kreise variants).
- `find` only understands German terms ("stromerzeugung", not "power
  generation"). The catalog is bilingual — prefer it for orientation.
- By default, `find` searches tables, statistics, variables and cubes with
  four sequential requests. GENESIS `category=all` can miss full-text hits;
  the CLI queries each category explicitly. Use `--category tables` (or
  `statistics`, `variables`, `cubes`) to make just one request.
- **Always check `metadata` before a big fetch** — it shows dimensions and
  value counts, so you can predict result size and pick sensible year ranges.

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
  `x` (blocked). Never impute 0; report flagged cells as missing with reason.
- Totals carry the sentinel code `_TOTAL` (label "Insgesamt"). **Not every
  dimension has one** — check `df["<DIM>"].unique()` first. If `_TOTAL`
  exists, filter to it OR exclude it; mixing both double-counts. If it does
  not exist, aggregate yourself.
- **Without `--startyear` you only get the latest time slice** (monthly
  tables: current year, future months flagged `...`). For history always set
  `--startyear`.
- **Server-side slicing** (fetch less, avoid the job threshold): use variable
  codes from `metadata`. `--regionalvariable DLAND --regionalkey 07,16`
  (regions, `*` wildcard), `--classify VAR=KEY` (repeatable, max 5, e.g.
  `--classify ENRG07=ENR-SOLAR`), `--timeslices N` (latest N periods only).
  Slices are recorded in provenance and change the deterministic output path.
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

**`join`** — joins on `region_code` + time (`year` for annual/Stichtag,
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
  differing region-code sets (Gebietsstand / district-reform suspicion).
  Overrides `--allow-partial` / `--allow-level-mismatch` are possible but land
  visibly in provenance — use only deliberately, and say so in your report.

**`deflate`** — `real_value = value · D(base)/D(t)`. Deflator = CPI
`61111-0001` (annual) or `61111-0002` (monthly; needs
`--deflator-unit '2020=100'`). Refuses dimensionless targets (index/%/share),
fails loud on deflator gaps or missing base year. Report results as
"real, Basisjahr X" (the summary's `real_label`).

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
  embedded in the Parquet metadata under `destatis_cli_provenance`).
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
| 1 | api_error "kein Datenquader" | can be TRANSIENT (data being reloaded server-side) even though `metadata` works — retry later, don't conclude the table is gone |

## Worked example: heating transition per capita by Bundesland (verified)

```bash
# The BL permits table exceeds the sync limit beyond ~2 years — fetch narrow:
destatis fetch 31111-0104 --startyear 2023 --endyear 2024 --out permits.parquet
destatis fetch 12411-0013 --startyear 2023 --out pop.parquet   # population by BL/sex/age
```

```python
# 1. Inspect attribute codes BEFORE filtering — never guess:
import polars as pl
permits = pl.read_parquet("permits.parquet")  # dims: BAUGB7, ENRVW1, ENRAT1 (see metadata)
print(permits.select("ENRAT1", "ENRAT1_label").unique().sort("ENRAT1"))
print(permits.select("ENRVW1", "ENRVW1_label").unique())
# Findings: heat pumps = ENR-GEOTH + ENR-UMWTH; ENRVW1 has NO _TOTAL
# (pick ENR-HZG-PRM = primary heating); BAUGB7 has NO _TOTAL (sum over it);
# pop: GES and ALT103 both HAVE _TOTAL (filter to them).
```

```bash
# 2. Guided join (annual permits ↔ Stichtag population joins on `year`):
destatis join permits.parquet pop.parquet \
  --left-filter 'ENRAT1=ENR-GEOTH,ENR-UMWTH' --left-filter 'ENRVW1=ENR-HZG-PRM' \
  --left-agg sum --left-name hp_permits \
  --right-filter 'GES=_TOTAL' --right-filter 'ALT103=_TOTAL' --right-name population \
  --out hp_join.parquet
# Summary: coverage_pct 100.0, join_key [region_code, year]. A warning that
# some right keys (population 2025) have no permits counterpart is expected.
```

```python
# 3. Free analysis on the joined file:
import polars as pl
result = pl.read_parquet("hp_join.parquet").with_columns(
    (pl.col("hp_permits") / pl.col("population") * 100_000).alias("per_100k")
)
```

Report `per_100k` with source: "31111-0104 & 12411-0013, © Statistisches
Bundesamt (Destatis), dl-de/by-2-0, retrieved <retrieved_at>".

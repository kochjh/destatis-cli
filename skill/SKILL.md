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

## Combining tables (the dangerous part — be rigorous)

Join on `region_code` + time. Rules until guided helpers land:

1. **Time key by freq:** same freq → join on `time_start`. Annual ↔ Stichtag
   (e.g. population at Dec 31) → join on `year`. NEVER join across different
   freqs without explicit aggregation first.
2. **Region granularity:** AGS length must match on both sides (2 vs 5 vs 8).
   Check `region_code` sets before joining; report unmatched keys instead of
   silently inner-joining them away. If the key sets differ, suspect
   different Gebietsstände (district reforms) and say so.
3. **Cardinality:** validate the join is 1:1 on the full key (region, time,
   dims, measure). Unexpected fan-out = wrong join.
4. **Deflating (real vs nominal):** deflator = CPI `61111-0001` (annual).
   Check the deflator covers the full target period; label results
   "real, base year X". Never deflate something that is already an index or
   a percentage.
5. **Indexing (base year = 100):** base year must exist in the series with a
   non-null value; index each series within its own group.

Known trap: `61111-0002` (monthly CPI) contains month-over-month AND
year-over-year change rates with identical keys — `fetch` fails loud on this
(exit 1, duplicate_key). Use the index level or `--keep-duplicates` only if
you handle the ambiguity explicitly.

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
import polars as pl
permits = pl.read_parquet("permits.parquet")  # dims: BAUGB7, ENRVW1, ENRAT1 (see metadata)
pop_raw = pl.read_parquet("pop.parquet")      # dims: GES, ALT103

# 1. Inspect attribute codes BEFORE filtering — never guess:
print(permits.select("ENRAT1", "ENRAT1_label").unique().sort("ENRAT1"))
print(permits.select("ENRVW1", "ENRVW1_label").unique())
# Findings: heat pumps = ENR-GEOTH + ENR-UMWTH; ENRVW1 has NO _TOTAL
# (pick ENR-HZG-PRM = primary heating); BAUGB7 has NO _TOTAL (aggregate);
# pop: GES and ALT103 both HAVE _TOTAL (filter to them).

# 2. Population per BL and year:
pop = pop_raw.filter(
    pl.col("GES") == "_TOTAL", pl.col("ALT103") == "_TOTAL"
).select("region_code", "year", pl.col("value").alias("population"))

# 3. Heat-pump permits, summed over building types:
hp = permits.filter(
    pl.col("ENRAT1").is_in(["ENR-GEOTH", "ENR-UMWTH"]),
    pl.col("ENRVW1") == "ENR-HZG-PRM",
)

# 4. Join on region + year, validate the key match:
joined = (
    hp.group_by("region_code", "region_label", "year")
    .agg(pl.col("value").sum().alias("hp_permits"))
    .join(pop, on=["region_code", "year"], how="left", validate="1:1")
)
assert joined.get_column("population").null_count() == 0, "unmatched region/year keys!"
result = joined.with_columns((pl.col("hp_permits") / pl.col("population") * 100_000).alias("per_100k"))
```

Report `per_100k` with source: "31111-0104 & 12411-0013, © Statistisches
Bundesamt (Destatis), dl-de/by-2-0, retrieved <retrieved_at>".

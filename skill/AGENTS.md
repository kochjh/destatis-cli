# German official statistics via `destatis` CLI (AGENTS.md snippet)

<!-- Condensed variant of skill/SKILL.md for Codex/Cursor/other agents.
     Paste into your project's AGENTS.md or agent instructions. -->

`destatis` (PyPI: `destatis-cli`, run via `uvx destatis-cli` or `uv tool
install destatis-cli`) fetches German official statistics (destatis GENESIS)
as tidy Parquet files + compact JSON summaries. Analyze via code against the
Parquet (polars/duckdb); never paste bulk data into context.

**Auth:** `catalog`/`find` work without an account. Everything else: free
registration at https://www-genesis.destatis.de → API token → `GENESIS_TOKEN`
env var (a `.env` in the working directory is read too). Exit 4 = credentials
missing/invalid; ask the user, don't retry.

**Workflow:**
```bash
destatis catalog --topic energie     # curated, bilingual, offline
destatis find fernwärme              # full-text search — GERMAN terms only
destatis tables '43312*'             # tables of a statistic + time coverage
destatis metadata 43312-0001         # structure BEFORE fetching
destatis fetch 43312-0001 --startyear 2018   # → ./genesis-data/*.parquet
```

**Contract:** fetch prints a JSON summary (rows, dimensions, measures, flags,
provenance, output_file, preview); data lands on disk in a canonical long
schema: `region_code/region_label`, `time_start` (date) / `freq` (A/Q/M/H) /
`year`, one `<DIM>`+`<DIM>_label` pair per dimension, `measure_code`,
`value` (nullable float), `unit`, `flag`.

**Rules:**
- `value` null + `flag` (`-`, `...`, `.`, `/`, `x`) is NOT zero — report as
  missing with reason, never impute.
- `_TOTAL` sentinel rows are totals — but not every dimension has one; check
  `unique()` first, then either filter to `_TOTAL` or exclude it (never mix).
- Without `--startyear` you get only the latest time slice; set it for history.
- Joins: `region_code` + `time_start` (same freq) or `year` (annual ↔
  Stichtag). Check AGS length (2=Land, 5=Kreis, 8=Gemeinde) matches, validate
  1:1 cardinality, report unmatched keys — no silent inner joins.
- Deflating: CPI = table `61111-0001`; check coverage, label "real, base
  year X". Known trap: `61111-0002` has duplicate-key change rates → fetch
  fails loud; use the index level.
- Every reported number must come from executed code or a fetch summary.
  Cite table code + retrieved_at. Attribution duty (dl-de/by-2-0):
  "© Statistisches Bundesamt (Destatis)".

**Exit codes:** 3 not found · 4 auth · 5 parallel limit (max 3, go
sequential) · 6 table too big (narrow `--startyear`/`--endyear` or slice via
`--regionalvariable`/`--regionalkey`, `--classify VAR=KEY`, `--timeslices N`;
multi-dim Länder tables often allow only 1–2 years — fetch year-wise and
concat) · 1 with "kein Datenquader" can be transient (server-side reload) —
retry later.

# destatis-cli

Find, download and combine German official statistics from [Destatis GENESIS-Online](https://genesis.destatis.de/).

`destatis` combines a CLI with a [companion skill for coding agents](https://github.com/kochjh/destatis-cli/blob/main/skill/SKILL.md).
It works across population, prices, the economy, construction, energy, transport
and other subjects covered by GENESIS.
It saves normalized data files for analysis and prints compact JSON summaries with
source information. Guided commands check common mistakes when joining tables,
adjusting nominal values for inflation or indexing time series.

> This is an independent, unofficial project. It is not affiliated with or
> endorsed by the Federal Statistical Office of Germany (Statistisches
> Bundesamt / Destatis).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kochjh/destatis-cli/main/examples/prices/chart-dark.png">
  <img alt="Bar chart: change in German consumer prices by item since 2020. TV sets are 27% cheaper, chocolate costs 75% more, all items together 25% more." src="https://raw.githubusercontent.com/kochjh/destatis-cli/main/examples/prices/chart-light.png">
</picture>

Only 10 of 273 items in the consumer price index cost less than in 2020.
[Reproduce this chart](https://github.com/kochjh/destatis-cli/tree/main/examples/prices) or see [more examples](#examples).

## Install

Requires Python 3.11 or later. With [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uv tool install destatis-cli
destatis --help
```

Or with pip, ideally in a virtual environment: `pip install destatis-cli`.
To run it without installing, use `uvx destatis-cli catalog`.

If `destatis` is not on your `PATH` after installing with uv, run `uv tool update-shell` and restart your shell.
Both `destatis` and `destatis-cli` invoke the same CLI.

## Skill for coding agents

The [Destatis skill](https://github.com/kochjh/destatis-cli/blob/main/skill/SKILL.md) guides agents through discovering, downloading
and analyzing data with the CLI, with combination rules and a worked example.
For Claude Code, copy it into your project or user skills directory:

```bash
mkdir -p .claude/skills/destatis-data
curl -fsSL https://raw.githubusercontent.com/kochjh/destatis-cli/main/skill/SKILL.md \
  -o .claude/skills/destatis-data/SKILL.md
```

Other agents can read the same file as instructions, e.g. referenced from `AGENTS.md`.

## Quick start

Explore the bundled catalog offline, without an API account:

```bash
destatis catalog
destatis catalog --search population
destatis catalog --topic preise
```

The catalog contains 59 selected tables with German and English descriptions.
Use GENESIS search for tables outside that selection:

```bash
destatis find 12411 --category tables
```

`find` uses the live API and works without an account. Use statistic/table codes
or German search terms. If a term yields no results, try a known code or the catalog.
The default search queries tables, statistics, variables and cubes sequentially;
`--category tables` makes a single request.

### Set up API access

`tables`, `metadata` and `fetch` require a free [GENESIS-Online account](https://genesis.destatis.de/).
Create an API token in your account profile and set it in your shell:

```bash
export GENESIS_TOKEN='your-api-token'
```

Alternatively, put `GENESIS_TOKEN=your-api-token` in a `.env` file in the directory
where you run the CLI. Username/password authentication is also supported through
`GENESIS_USERNAME` and `GENESIS_PASSWORD`. Environment variables override matching
`.env` entries; a token takes precedence over username/password credentials.

### Inspect, fetch and index a time series

Check a table's dimensions and measures, then download a bounded period:

```bash
destatis metadata 12411-0001
destatis fetch 12411-0001 --startyear 2020 --endyear 2024 \
  --out population.parquet --no-preview
destatis index population.parquet --base-year 2020 \
  --out population-index.parquet --no-preview
```

This downloads Germany's population at the reporting date and adds an
`index_value` column with 2020 as the base year, equal to 100.
The full results are in the Parquet files; stdout contains JSON summaries with
row counts, source information and output paths.

**Always specify `--startyear` for historical data.** Without it, GENESIS returns
only the latest time slice; for monthly tables this can include future months
marked as not yet available.

## Examples

The scripts in [`examples`](https://github.com/kochjh/destatis-cli/tree/main/examples) download the data and draw
the charts on this page.

**When did wind and solar overtake fossil power?** In 2023, and they have stayed
ahead every full year since. Destatis withholds lignite in the feed-in table, so the
script adds it from a second table with `destatis join`.
[Script](https://github.com/kochjh/destatis-cli/tree/main/examples/wind-solar)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kochjh/destatis-cli/main/examples/wind-solar/chart-dark.png">
  <img alt="Line chart: monthly electricity from wind and solar and from fossil fuels in Germany since 2018. Wind and solar lead on a 12-month average since late 2023." src="https://raw.githubusercontent.com/kochjh/destatis-cli/main/examples/wind-solar/chart-light.png">
</picture>

**Who cut greenhouse gas emissions?** Energy supply delivered 43% of the reduction
between 2000 and 2024. Transport and storage was the only sector shown that emitted more.
[Script](https://github.com/kochjh/destatis-cli/tree/main/examples/emissions)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kochjh/destatis-cli/main/examples/emissions/chart-dark.png">
  <img alt="Bar chart: change in German greenhouse gas emissions by sector from 2000 to 2024. Energy supply fell by 127 million tonnes, transport and storage rose by 2 million." src="https://raw.githubusercontent.com/kochjh/destatis-cli/main/examples/emissions/chart-light.png">
</picture>

## Commands

| Command | Purpose | Access |
| --- | --- | --- |
| `catalog` | Browse or search the bundled, bilingual table selection | Offline |
| `find TERM` | Search GENESIS tables, statistics, variables and cubes | Live API, no account needed |
| `tables '12411*'` | List tables matching a code pattern | Live API, account required |
| `metadata TABLE` | Inspect a table's structure, measures and time coverage | Live API, account required |
| `fetch TABLE` | Download and normalize a table | Live API, account required |
| `join LEFT RIGHT` | Join two fetched Parquet files with key and coverage checks | Local files |
| `deflate NOMINAL DEFLATOR` | Add inflation-adjusted values using a price index | Local files |
| `index TABLE` | Add an index relative to a required base year | Local files |
| `version` | Print the CLI version | Offline |

Run `destatis COMMAND --help` for options.

## Download only what you need

Use variable and attribute codes from the table metadata and data. Region keys
are strings, preserving leading zeros. For example, retrieve population data
for two federal states:

```bash
destatis metadata 12411-0013
destatis fetch 12411-0013 --startyear 2023 --endyear 2024 \
  --regionalvariable DLAND --regionalkey 07,16 \
  --out population-states.parquet
```

Other options include repeatable `--classify VARIABLE=KEY` selections, up to five
classification variables, and `--timeslices N` for the latest N time slices.
`--language en` requests English labels.
`_TOTAL` is the CLI's own marker for total rows, not an API key: `fetch` rejects
it as a selection. Fetch without it and filter to `_TOTAL` locally. A `--classify`
result still includes that dimension's total row; if the API returns other codes
outside the selection, the summary contains a `warnings` entry. Region and classification selections
accept comma-separated codes and wildcards; quote arguments containing `*`.

`fetch` supports `--format parquet` (the default), `csv`, `ndjson` and `json`.
Without `--out`, it writes to a deterministic path under `./genesis-data/`.
Every fetch is live and overwrites its destination; there is no data cache.
`--preview N` controls the number of preview rows in the summary; `--no-preview`
omits the preview entirely.

## Combine tables with explicit checks

These commands take Parquet files produced by `destatis fetch` and write derived
Parquet files. Choose the relevant measures and dimensions before combining data.
The following examples assume you have fetched compatible input tables:

```bash
destatis join left.parquet right.parquet --out joined.parquet
destatis deflate nominal.parquet cpi.parquet --base-year 2020 --out real.parquet
destatis index series.parquet --base-year 2020 --out indexed.parquet
```

**Join:** checks unique keys, regional levels, matching frequencies and coverage of
the left-hand keys. Annual and reporting-date tables join on `region_code` and
`year`; other frequencies use `time_start`. A shared dimension can be retained
with `--on DIMENSION`. Select measures, units and attributes with
`--left-measure`, `--left-unit` and `--left-filter DIMENSION=CODE`; the right side
has corresponding options. Use `--left-agg sum` or `--right-agg sum` only for
additive values. Partial sums are flagged, and all-missing groups stay null.

**Deflate:** computes `real_value = value × D(base year) / D(period)`. It checks
the target's unit, deflator coverage and base-year completeness and validity.
The output records the deflator and base year. Choose a deflator appropriate to
the target series; the CLI cannot determine that choice for you.

**Index:** computes `index_value = value / base value × 100` separately for each
series. The base year must be present, complete and have a finite, nonzero base
value. Subannual series use the mean of a complete base year.

`--allow-partial` can explicitly allow unmatched join keys or missing deflator
coverage. `join --allow-level-mismatch` overrides the regional-level check.
Overrides are recorded in provenance. Differing regional key sets produce a
warning about possible boundary changes; the CLI does not harmonize boundaries.

Combine outputs are final inputs for further analysis in tools such as Polars or
DuckDB. They are not accepted as inputs to another combine command.

## Data and provenance

Fetched data uses a long schema, with one row per measure value:

| Columns | Meaning |
| --- | --- |
| `source`, `table_code` | Data source and table identifier |
| `region_code`, `region_label` | Regional key and readable label |
| `time_start`, `freq`, `year`, `time_label` | Date, frequency, year and readable period |
| `<DIMENSION>`, `<DIMENSION>_label` | Attribute code and label for each remaining dimension |
| `measure_code`, `measure_label`, `value`, `unit` | Measure identifier, label, numeric value and unit |
| `flag` | Original special-value marker, when present |

- GENESIS markers such as `-`, `...`, `.`, `/` and `x` become null values with
  their original marker in `flag`. They are never silently converted to zero.
- Total attributes with an empty source code use `_TOTAL`. Filter to totals or
  aggregate the appropriate components; mixing both double-counts values.
- When a table nests several classification levels, each level gets its own column
  and each row fills only one of them. Pick one level; summing across levels
  double-counts values.
- Frequencies are `A` (annual/reporting date), `Q` (quarterly), `M` (monthly)
  and `H` (half-yearly). Reporting dates retain their original date.

Fetch provenance contains the table code and title, API URL, query parameters,
retrieval timestamp, license and tool version. It is returned in the JSON summary
and embedded in Parquet metadata under `destatis_cli_provenance`. Combine commands
carry their inputs' provenance and transformation details into their outputs.
CSV, JSON and NDJSON exports carry provenance in the summary rather than embedded
Parquet metadata, so retain the summary when using those formats.

## Errors and current limits

API, parser and combine errors are JSON objects on stderr with an `error.kind`,
a message and, where available, a recovery hint. CLI usage errors use the normal
command-line help format.

| Exit code | Meaning | Next step |
| --- | --- | --- |
| `0` | Success | Read the summary or output file |
| `1` | API, parsing or combine failure | Inspect `error.kind` and the hint |
| `2` | Invalid command or options | Run the command with `--help` |
| `3` | Table/object or catalog topic not found | Check the code or topic |
| `4` | Authentication failure | Check your GENESIS token or credentials |
| `5` | API concurrency limit | Reduce parallel requests and retry later |
| `6` | Result requires an asynchronous API job | Narrow the years, regions or attributes |
| `7` | Temporary portal or network failure (already retried), or the table currently has no data (`unavailable`) | Wait a minute and retry; after a timeout, fetch a smaller slice; for `unavailable`, try much later |

Large asynchronous jobs are not implemented yet. Exit `6` does not create a
downloadable job; request a smaller slice instead. Temporary portal errors
(HTTP 404/5xx, connection failures) are retried automatically up to three times.

Some tables have ambiguous flat-file keys. In particular, monthly CPI table
`61111-0002` includes change rates with indistinguishable keys. Fetching it fails
by default. If you deliberately fetch with `--keep-duplicates`, select the
unambiguous index level in the combine command, for example with
`--deflator-unit '2020=100'`. Combine commands still check uniqueness.

The current supported portal is Destatis GENESIS-Online. A configurable
`--base-url` / `GENESIS_BASE_URL` exists, but Regionalstatistik, Zensus and other
GENESIS portals are not yet supported end to end.

## Development

From the checkout:

```bash
uv sync --frozen --dev
uv lock --check
uv run --frozen --no-sync pytest -q
uv build
```

The lockfile uses the lowest allowed direct dependency versions. CI checks it
against the project configuration, tests Python 3.11 and 3.14 with both locked
and latest compatible dependencies, and validates installed wheels with both
dependency sets. Normal CI uses fixtures and the offline catalog; it does not
need a GENESIS account or call the live API.

To release, bump `__version__` in `src/destatis_cli/__init__.py`, then push a
matching tag such as `v0.1.0`. The release workflow tests, builds and publishes
to PyPI through Trusted Publishing.

## License

The CLI is [MIT licensed](https://github.com/kochjh/destatis-cli/blob/main/LICENSE). Retrieved Destatis data carries
[Datenlizenz Deutschland – Namensnennung – Version 2.0](https://www.govdata.de/dl-de/by-2-0).
Keep the source attribution when presenting results, including
“© Statistisches Bundesamt (Destatis)”, and identify the tables and any
transformations used.

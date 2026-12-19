#!/usr/bin/env bash
# Downloads the data and redraws the chart. Run it from the directory with your .env,
# or set GENESIS_TOKEN.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA="$HERE/data"
D="${DESTATIS:-uvx destatis-cli@0.1.1}"
mkdir -p "$DATA"

# Consumer price index: by item (monthly) and overall.
# 61111-0002 contains change rates with ambiguous keys; --unit below picks the index series.
$D fetch 61111-0004 --startyear 2020 --language en --no-preview --out "$DATA/items.parquet"
$D fetch 61111-0002 --startyear 2020 --keep-duplicates --no-preview --out "$DATA/total.parquet"

# All 5-digit items with complete 2020 data (two are withheld by Destatis).
CODES=$(uv run --no-config --no-project --with polars python - "$DATA/items.parquet" <<'PY'
import sys
import polars as pl
items = pl.read_parquet(sys.argv[1]).filter(pl.col("CC13A5").is_not_null(), pl.col("year") == 2020)
complete = items.group_by("CC13A5").agg(n=pl.col("value").count()).filter(pl.col("n") == 12)
print(",".join(sorted(complete["CC13A5"])))
PY
)
$D index "$DATA/items.parquet" --base-year 2020 --filter "CC13A5=$CODES" --no-preview --out "$DATA/items_index.parquet"
$D index "$DATA/total.parquet" --base-year 2020 --unit '2020=100' --no-preview --out "$DATA/total_index.parquet"

uv run --no-config --no-project --with polars --with matplotlib python "$HERE/chart.py"

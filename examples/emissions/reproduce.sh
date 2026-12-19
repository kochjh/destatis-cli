#!/usr/bin/env bash
# Downloads the data and redraws the chart. Run it from the directory with your .env,
# or set GENESIS_TOKEN.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA="$HERE/data"
D="${DESTATIS:-uvx destatis-cli@0.1.1}"
mkdir -p "$DATA"

# Greenhouse gas emissions by industry (air emission accounts).
$D fetch 85111-0004 --startyear 2000 --no-preview --out "$DATA/ghg.parquet"

uv run --no-config --no-project --with polars --with matplotlib python "$HERE/chart.py"

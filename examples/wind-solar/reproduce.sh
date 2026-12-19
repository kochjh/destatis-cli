#!/usr/bin/env bash
# Downloads the data and redraws the chart. Run it from the directory with your .env,
# or set GENESIS_TOKEN.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA="$HERE/data"
D="${DESTATIS:-uvx destatis-cli@0.1.1}"
mkdir -p "$DATA"

# Monthly grid feed-in by energy source, and net generation of power plants.
$D fetch 43312-0001 --startyear 2018 --no-preview --out "$DATA/feedin.parquet"
$D fetch 43311-0002 --startyear 2018 --no-preview --out "$DATA/generation.parquet"

# Lignite is withheld in the feed-in table, so take its net generation instead.
$D join "$DATA/feedin.parquet" "$DATA/generation.parquet" \
  --left-measure SPE001 \
  --left-filter 'ENRG07=KHL-S-01,KHL-S-BRIK,KHL-S-KOKS,KHL-S-KWS,GAS-E-02,GAS-K-01,GAS-HO-02,GAS-GRUB,GAS-FL,GAS-RAF,OEL-H-L-01,OEL-H-S-01,OEL-SONST,DIESEL-01,PKOKS-01' \
  --left-agg sum --left-name fossil_ex_lignite \
  --right-measure EKT002 \
  --right-filter 'ENRG03=KHL-B-ROH,KHL-B-BRIK,KHL-B-HART,KHL-B-KOKS,KHL-B-SONST,KHL-B-STK,KHL-B-WSK' \
  --right-agg sum --right-name lignite \
  --no-preview --out "$DATA/fossil.parquet"

uv run --no-config --no-project --with polars --with matplotlib python "$HERE/chart.py"

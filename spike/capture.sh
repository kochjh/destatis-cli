#!/usr/bin/env bash
# Live-API spike capture for the GENESIS REST API (destatis).
# Part 1 runs without credentials (GAST). Part 2 (catalogue/metadata/data
# golden files) requires a registered account. Auth, in order of precedence:
#   GENESIS_TOKEN=<token> ./capture.sh          # token goes in as username, password empty
#   GENESIS_USERNAME=... GENESIS_PASSWORD=... ./capture.sh
# Reads .env from the repo root if present.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$REPO_ROOT/.env" ] && { set -a; . "$REPO_ROOT/.env"; set +a; }

BASE="${GENESIS_BASE:-https://genesis.destatis.de/genesisWS/rest/2020}"
if [ -n "${GENESIS_TOKEN:-}" ]; then
  USER="$GENESIS_TOKEN"; PASS=""
else
  USER="${GENESIS_USERNAME:-GAST}"; PASS="${GENESIS_PASSWORD:-GAST}"
fi
OUT="$(cd "$(dirname "$0")" && pwd)/raw"
mkdir -p "$OUT"

post() { # post <service/method> <form-data> <outfile>
  echo "→ $1 → $3"
  curl -sS -X POST "$BASE/$1" \
    -H 'Content-Type: application/x-www-form-urlencoded' \
    -H "username: $USER" -H "password: $PASS" \
    -d "$2" --max-time 300 -o "$OUT/$3"
  head -c 200 "$OUT/$3"; echo; echo
}

echo "== Part 1: no-auth / GAST =="
curl -sS "$BASE/helloworld/whoami" --max-time 30 -o "$OUT/helloworld_whoami.json"
post helloworld/logincheck 'language=de' helloworld_logincheck.json
# logincheck echoes the username (= token!) back — redact it in the fixture.
# sed -i.bak (Suffix am Flag) funktioniert in BSD- UND GNU-sed; `sed -i ''` ist BSD-only
# und ließe auf Linux den Klartext-Token in der Datei zurück.
if [ "$USER" != "GAST" ]; then
  LC_ALL=C sed -i.bak "s/$USER/<REDACTED-TOKEN>/g" "$OUT/helloworld_logincheck.json"
  rm -f "$OUT/helloworld_logincheck.json.bak"
fi
post find/find 'term=stromerzeugung&category=tables&pagelength=10&language=de' find_stromerzeugung.json
post find/find 'term=energie&category=statistics&pagelength=10&language=de' find_energie_statistics.json
post find/find 'term=xyzzyqwertz&category=tables&pagelength=10&language=de' find_no_results.json

if [ "$USER" = "GAST" ]; then
  echo "!! No GENESIS_TOKEN / GENESIS_USERNAME set — skipping Part 2 (catalogue/metadata/data)."
  echo "!! Register (free) at https://www-genesis.destatis.de → Webservice, then re-run."
  exit 0
fi

echo "== Part 2: registered account required =="
# Navigation / metadata
post catalogue/tables 'selection=43312*&area=all&language=de' catalogue_tables_43312.json
post catalogue/tables2statistic 'name=43312&area=all&language=de' catalogue_tables2statistic_43312.json
post metadata/table 'name=43312-0001&area=all&language=de' metadata_table_43312-0001.json
post metadata/table 'name=12411-0013&area=all&language=de' metadata_table_12411-0013.json

# Golden ffcsv matrix: shape variety for the parser test suite.
# NOTE: responses are ZIP archives containing one <code>_<ts>_<lang>_flat.csv.
# NOTE: without startyear only the LATEST period is returned.
# monthly, 1 Merkmal (Energieträger) — launch domain
post data/tablefile 'name=43312-0001&area=all&format=ffcsv&language=de' tablefile_43312-0001_monthly_de.zip
# annual, Wirtschaftszweige
post data/tablefile 'name=43531-0002&area=all&format=ffcsv&language=de' tablefile_43531-0002_annual_wz.zip
# quarterly (VGR)
post data/tablefile 'name=81000-0002&area=all&format=ffcsv&language=de' tablefile_81000-0002_quarterly.zip
# monthly (Produktionsindex)
post data/tablefile 'name=42153-0001&area=all&format=ffcsv&startyear=2020&language=de' tablefile_42153-0001_monthly.zip
# multi-dim (Geschlecht x Altersjahre, Laender = AGS-2), Stichtag-Zeitbasis
post data/tablefile 'name=12411-0013&area=all&format=ffcsv&startyear=2020&language=de' tablefile_12411-0013_multidim_ags2.zip
# default period behavior: no startyear -> latest period only
post data/tablefile 'name=12411-0013&area=all&format=ffcsv&language=de' tablefile_12411-0013_default_latest_period.zip
# VPI (spaeterer Deflator; enthaelt die PREIS1-Mehrdeutigkeit, s. FINDINGS §)
post data/tablefile 'name=61111-0002&area=all&format=ffcsv&language=de' tablefile_61111-0002_vpi.zip
# halbjaehrlich (HALBJA/HALBJHn — Strompreise Haushalte)
post data/tablefile 'name=61243-0001&area=all&format=ffcsv&language=de' tablefile_61243-0001_halfyear.zip
# English labels variant — CAUTION: en switches decimal comma to decimal POINT
post data/tablefile 'name=43312-0001&area=all&format=ffcsv&language=en' tablefile_43312-0001_monthly_en.zip

# Job threshold probe: huge request -> enveloped Status.Code 98 ("zu gross, job=true nutzen")
post data/tablefile 'name=42153-0001&area=all&format=ffcsv&startyear=1991&language=de' probe_job_threshold_code98.json

echo "== done. Unzip tablefile_*.zip to inspect; check marker coverage (-, ..., ., /, x) =="

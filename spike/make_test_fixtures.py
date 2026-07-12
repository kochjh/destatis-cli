"""Erzeugt kleine, byte-getreue Test-Fixtures aus den Spike-Golden-Files.

Zeilen werden roh übernommen (kein Re-Serialisieren), BOM bleibt erhalten.
Einmalig laufen lassen; Ergebnis wird in tests/fixtures/ffcsv/ committet:

    uv run python spike/make_test_fixtures.py
"""

from __future__ import annotations

import zipfile
from pathlib import Path

SPIKE = Path(__file__).parent / "raw" / "extracted"
OUT = Path(__file__).parent.parent / "tests" / "fixtures" / "ffcsv"

BOM = "﻿"


def load(name: str) -> tuple[str, list[str], dict[str, int]]:
    text = (SPIKE / name).read_text(encoding="utf-8-sig")
    header, *rows = text.splitlines()
    cols = {c: i for i, c in enumerate(header.split(";"))}
    return header, rows, cols


def subset(name: str, keep, cap_markers: int = 40) -> str:
    """Behält Zeilen laut Prädikat + bis zu cap_markers Marker-Zeilen."""
    header, rows, cols = load(name)
    value_idx = cols["value"]
    selected, markers = [], 0
    for row in rows:
        fields = row.split(";")
        is_marker = fields[value_idx] in ("-", "...", ".", "/", "x")
        if keep(fields, cols):
            selected.append(row)
        elif is_marker and markers < cap_markers:
            selected.append(row)
            markers += 1
    return BOM + "\n".join([header, *selected]) + "\n"


def write_csv(filename: str, content: str) -> None:
    path = OUT / filename
    path.write_text(content, encoding="utf-8")
    print(f"{path} ({path.stat().st_size:,} bytes)")


def write_zip(filename: str, member: str, content: str) -> None:
    path = OUT / filename
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, content.encode("utf-8"))
    print(f"{path} ({path.stat().st_size:,} bytes)")


OUT.mkdir(parents=True, exist_ok=True)

# 43312-0001 monatlich DE: als ZIP (testet Unwrap + Ableitung von code/lang aus Membernamen)
# Achtung: der Default-Abruf enthält NUR das laufende Jahr (2026); Jan/Feb tragen echte Werte.
monthly = subset(
    "43312-0001_1783347005025_de_flat.csv",
    lambda f, c: f[c["1_variable_attribute_code"]] in ("MONAT01", "MONAT02"),
)
write_zip("tablefile_43312-0001_monthly_de.zip", "43312-0001_1783347005025_de_flat.csv", monthly)

# 43312-0001 monatlich EN: Dezimalpunkt-Variante als rohes CSV
monthly_en = subset(
    "43312-0001_1783347037453_en_flat.csv",
    lambda f, c: f[c["1_variable_attribute_code"]] in ("MONAT01", "MONAT02"),
    cap_markers=20,
)
write_csv("43312-0001_monthly_en_flat.csv", monthly_en)

# 81000-0002 quartalsweise
quarterly = subset(
    "81000-0002_1783347012524_de_flat.csv",
    lambda f, c: f[c["time"]] in ("2024", "2025", "2026"),
    cap_markers=20,
)
write_csv("81000-0002_quarterly_de_flat.csv", quarterly)

# 12411-0013 Stichtag/multidim: 2 Länder, wenige Altersjahre, alle GES inkl. Insgesamt (leerer Code)
AGES = ("ALT000", "ALT057", "ALT075", "ALT095B")
stag = subset(
    "12411-0013_1783347026487_de_flat.csv",
    lambda f, c: (
        f[c["time"]] == "2023-12-31"
        and f[c["1_variable_attribute_code"]] in ("07", "16")
        and f[c["3_variable_attribute_code"]] in AGES
    ),
    cap_markers=0,
)
write_csv("12411-0013_stag_de_flat.csv", stag)

# 61111-0002 VPI: komplett (klein) — enthält die PREIS1-Duplikat-Landmine
header, rows, _ = load("61111-0002_1783347032650_de_flat.csv")
write_csv("61111-0002_vpi_de_flat.csv", BOM + "\n".join([header, *rows]) + "\n")

# 43531-0002 jährlich: komplett (klein)
header, rows, _ = load("43531-0002_1783347008675_de_flat.csv")
write_csv("43531-0002_annual_de_flat.csv", BOM + "\n".join([header, *rows]) + "\n")

# 61243-0001 halbjährlich (HALBJA/HALBJHn): komplett (klein)
header, rows, _ = load("61243-0001_1783363008008_de_flat.csv")
write_csv("61243-0001_halfyear_de_flat.csv", BOM + "\n".join([header, *rows]) + "\n")

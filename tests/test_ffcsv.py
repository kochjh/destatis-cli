"""Tests für den ffcsv-Parser gegen eingefrorene Live-API-Fixtures (Spike 2026-07-06)."""

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from destatis_cli.ffcsv import (
    TOTAL_CODE,
    DuplicateKeyError,
    FfcsvError,
    parse_ffcsv,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ffcsv"

CANONICAL_PREFIX = [
    "source",
    "table_code",
    "region_code",
    "region_label",
    "time_start",
    "freq",
    "year",
    "time_label",
]
CANONICAL_SUFFIX = ["measure_code", "measure_label", "value", "unit", "flag"]


def test_zip_roundtrip_derives_code_and_language():
    parsed = parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip")
    assert parsed.table_code == "43312-0001"
    assert parsed.language == "de"
    assert parsed.statistics_code == "43312"
    assert parsed.freq == "M"


def test_canonical_schema_and_dtypes():
    parsed = parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip")
    df = parsed.df
    assert df.columns == CANONICAL_PREFIX + ["ENRG07", "ENRG07_label"] + CANONICAL_SUFFIX
    assert df.get_column("time_start").dtype == pl.Date
    assert df.get_column("year").dtype == pl.Int32
    assert df.get_column("value").dtype == pl.Float64
    assert df.get_column("source").unique().to_list() == ["destatis"]
    assert df.get_column("table_code").unique().to_list() == ["43312-0001"]


def test_monthly_period_folded_into_time_start():
    df = parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip").df
    starts = set(df.get_column("time_start").to_list())
    # Fixture: Jan+Feb 2026 plus Marker-Zeilen anderer Monate
    assert date(2026, 1, 1) in starts
    assert date(2026, 2, 1) in starts
    assert all(d.day == 1 for d in starts)
    # MONAT ist keine Dimension mehr
    assert "MONAT" not in df.columns


def test_german_decimal_comma():
    df = parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip").df
    values = df.filter(pl.col("flag").is_null()).get_column("value")
    assert values.null_count() == 0
    # MW-Leistungswerte haben Nachkommastellen → Kommaparsing hat stattgefunden
    mw = df.filter((pl.col("unit") == "MW") & pl.col("flag").is_null()).get_column("value")
    assert any(v != int(v) for v in mw.to_list())


def test_english_decimal_point():
    parsed = parse_ffcsv(
        FIXTURES / "43312-0001_monthly_en_flat.csv", language="en", table_code="43312-0001"
    )
    df = parsed.df
    assert df.filter(pl.col("flag").is_null()).get_column("value").null_count() == 0
    assert parsed.freq == "M"


def test_markers_become_null_plus_flag_never_zero():
    df = parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip").df
    flagged = df.filter(pl.col("flag").is_not_null())
    assert set(flagged.get_column("flag").to_list()) <= {"-", "...", ".", "/", "x"}
    assert flagged.get_column("value").null_count() == flagged.height  # nie 0!
    unflagged = df.filter(pl.col("flag").is_null())
    assert unflagged.get_column("value").null_count() == 0


def test_quarterly():
    parsed = parse_ffcsv(
        FIXTURES / "81000-0002_quarterly_de_flat.csv", table_code="81000-0002"
    )
    assert parsed.freq == "Q"
    starts = {d.month for d in parsed.df.get_column("time_start").to_list()}
    assert starts <= {1, 4, 7, 10}
    assert parsed.dimension_codes == ("WERT05", "VGRPB5")


def test_halfyear_period_folded_into_time_start():
    parsed = parse_ffcsv(FIXTURES / "61243-0001_halfyear_de_flat.csv", table_code="61243-0001")
    assert parsed.freq == "H"
    months = {d.month for d in parsed.df.get_column("time_start").to_list()}
    assert months <= {1, 7}
    assert "HALBJA" not in parsed.df.columns  # Periode ist keine Dimension mehr
    assert "HALBJA" not in parsed.dimension_codes


def test_zip_language_mismatch_fails_loud():
    # de-ZIP, aber en angefordert → API hätte still Deutsch geliefert
    with pytest.raises(FfcsvError, match="language"):
        parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip", language="en")


def test_annual():
    parsed = parse_ffcsv(FIXTURES / "43531-0002_annual_de_flat.csv", table_code="43531-0002")
    assert parsed.freq == "A"
    assert all(d.month == 1 and d.day == 1 for d in parsed.df.get_column("time_start").to_list())


def test_stichtag_keeps_date_and_derives_year():
    parsed = parse_ffcsv(FIXTURES / "12411-0013_stag_de_flat.csv", table_code="12411-0013")
    df = parsed.df
    assert parsed.freq == "A"
    assert df.get_column("time_start").unique().to_list() == [date(2023, 12, 31)]
    assert df.get_column("year").unique().to_list() == [2023]


def test_region_normalization():
    parsed = parse_ffcsv(FIXTURES / "12411-0013_stag_de_flat.csv", table_code="12411-0013")
    df = parsed.df
    assert parsed.region_variable == "DLAND"
    assert set(df.get_column("region_code").to_list()) == {"07", "16"}
    assert "DLAND" not in df.columns  # Region wandert in region_code, nicht in Dims


def test_total_rows_get_sentinel_code():
    df = parse_ffcsv(FIXTURES / "12411-0013_stag_de_flat.csv", table_code="12411-0013").df
    totals = df.filter(pl.col("GES") == TOTAL_CODE)
    assert totals.height > 0
    assert totals.get_column("GES_label").unique().to_list() == ["Insgesamt"]


def test_duplicate_key_fails_loud():
    with pytest.raises(DuplicateKeyError) as exc:
        parse_ffcsv(FIXTURES / "61111-0002_vpi_de_flat.csv", table_code="61111-0002")
    assert exc.value.duplicates.height > 0


def test_duplicate_key_keep_mode():
    parsed = parse_ffcsv(
        FIXTURES / "61111-0002_vpi_de_flat.csv", table_code="61111-0002", on_duplicate="keep"
    )
    assert parsed.n_duplicate_key_rows == 48


HDR = (
    "statistics_code;statistics_label;time_code;time_label;time;"
    "1_variable_code;1_variable_label;1_variable_attribute_code;1_variable_attribute_label;"
    "value;value_unit;value_variable_code;value_variable_label\n"
)


def test_time_label_is_per_row_period_label():
    # monatlich: "Februar 2026" statt konstantem Achsen-Label "Jahr"
    df = parse_ffcsv(FIXTURES / "tablefile_43312-0001_monthly_de.zip").df
    labels = set(df.get_column("time_label").to_list())
    assert "Jahr" not in labels
    assert "Februar 2026" in labels
    # jährlich: das Jahr selbst
    annual = parse_ffcsv(FIXTURES / "43531-0002_annual_de_flat.csv", table_code="43531-0002").df
    assert all(lbl.isdigit() for lbl in annual.get_column("time_label").unique().to_list())
    # Stichtag: das Datum
    stag = parse_ffcsv(FIXTURES / "12411-0013_stag_de_flat.csv", table_code="12411-0013").df
    assert stag.get_column("time_label").unique().to_list() == ["2023-12-31"]


def test_label_containing_quotes_parses():
    # ffcsv ist unquoted — Labels mit `"` dürfen den Parser nicht crashen
    csv = HDR + '999;Test;JAHR;Jahr;2024;DINSG;Deutschland;DG;"Fertiggaragen"-Hersteller;1;MW;X01;Messwert\n'
    df = parse_ffcsv(csv.encode()).df
    assert df.get_column("region_label").to_list() == ['"Fertiggaragen"-Hersteller']


def test_unparsable_time_fails_as_ffcsv_error():
    # z. B. Wirtschaftsjahr "2024/25" — polars-Fehler muss als FfcsvError ankommen (§6.5)
    csv = HDR + "999;Test;JAHR;Jahr;2024/25;DINSG;Deutschland;DG;Deutschland;1;MW;X01;Messwert\n"
    with pytest.raises(FfcsvError, match="Normalisierung"):
        parse_ffcsv(csv.encode())


def test_ragged_row_fails_as_ffcsv_error():
    csv = HDR + "999;Test;JAHR;Jahr;2024;DINSG;Deutschland;DG;Deutschland;1;MW;X01;Messwert;EXTRA\n"
    with pytest.raises(FfcsvError, match="nicht lesbar"):
        parse_ffcsv(csv.encode())


def test_broken_zip_fails_as_ffcsv_error():
    with pytest.raises(FfcsvError, match="ZIP"):
        parse_ffcsv(b"PK\x03\x04 kaputt")


def test_unrecognized_period_variable_fails_loud():
    # WOCHE ist (noch) nicht registriert → darf NICHT still als freq=A durchgehen
    csv = (
        HDR
        + "999;Test;JAHR;Jahr;2024;WOCHE;Wochen;WOCHE01;1. Woche;1;MW;X01;Messwert\n"
        + "999;Test;JAHR;Jahr;2024;WOCHE;Wochen;WOCHE02;2. Woche;2;MW;X01;Messwert\n"
    )
    with pytest.raises(FfcsvError, match="Perioden-Variable"):
        parse_ffcsv(csv.encode())


def test_zensus_geo_region_recognized():
    # GEO*-Familie (Zensus/Regionalstatistik) zählt als Region
    csv = (
        HDR
        + "999;Test;JAHR;Jahr;2024;GEOBL;Bundesländer;01;Schleswig-Holstein;1;Anzahl;X01;Messwert\n"
        + "999;Test;JAHR;Jahr;2024;GEOBL;Bundesländer;16;Thüringen;2;Anzahl;X01;Messwert\n"
    )
    parsed = parse_ffcsv(csv.encode())
    assert parsed.region_variable == "GEOBL"
    assert set(parsed.df.get_column("region_code").to_list()) == {"01", "16"}


def test_ags_like_dimension_without_region_fails_loud():
    # AGS-artige Codes ohne erkannte Region → region_code bliebe null → fail loud
    csv = (
        HDR
        + "999;Test;JAHR;Jahr;2024;XREGIO;Gebiete;07000;Rheinland-Pfalz;1;Anzahl;X01;Messwert\n"
        + "999;Test;JAHR;Jahr;2024;XREGIO;Gebiete;16000;Thüringen;2;Anzahl;X01;Messwert\n"
    )
    with pytest.raises(FfcsvError, match="Regionalschlüssel"):
        parse_ffcsv(csv.encode())


def test_unknown_marker_fails_loud():
    csv = (
        "statistics_code;statistics_label;time_code;time_label;time;"
        "1_variable_code;1_variable_label;1_variable_attribute_code;1_variable_attribute_label;"
        "value;value_unit;value_variable_code;value_variable_label\n"
        "999;Test;JAHR;Jahr;2024;DINSG;Deutschland;DG;Deutschland;kaputt;MW;X01;Messwert\n"
    )
    with pytest.raises(FfcsvError, match="nicht parsbare"):
        parse_ffcsv(csv.encode())


def test_unknown_time_code_fails_loud():
    csv = (
        "statistics_code;statistics_label;time_code;time_label;time;"
        "1_variable_code;1_variable_label;1_variable_attribute_code;1_variable_attribute_label;"
        "value;value_unit;value_variable_code;value_variable_label\n"
        "999;Test;WOCHE;Woche;2024;DINSG;Deutschland;DG;Deutschland;1;MW;X01;Messwert\n"
    )
    with pytest.raises(FfcsvError, match="time_code"):
        parse_ffcsv(csv.encode())


def test_measures_without_a_dimension_get_null_not_total():
    # 85111-0004: Summen-Measures (EMS020–028) haben keinen WZ08U1-Block —
    # früher parse_error „3_variable_code sollte konstant sein".
    parsed = parse_ffcsv(FIXTURES / "tablefile_85111-0004_ungrouped_measures_de.zip")
    df = parsed.df
    assert parsed.dimension_codes == ("UMWEM3", "WZ08U1")
    assert parsed.ungrouped_measures == {"WZ08U1": ["EMS025"]}
    totals = df.filter(pl.col("measure_code") == "EMS025")
    assert totals.height == 5
    assert totals.get_column("WZ08U1").null_count() == 5
    assert totals.get_column("WZ08U1_label").null_count() == 5
    by_industry = df.filter(pl.col("measure_code") == "EMS002")
    assert sorted(by_industry.get_column("WZ08U1").unique().to_list()) == ["WZ08-C", "WZ08-D"]
    assert by_industry.get_column("UMWEM3").null_count() == 0


def test_hierarchy_levels_in_one_block_become_separate_columns():
    # 61111-0004: COICOP-Ebenen CC13A2…CC13A5 teilen sich einen ffcsv-Block —
    # früher parse_error. Jede Ebene wird eine Spalte, je Zeile genau eine gesetzt.
    parsed = parse_ffcsv(FIXTURES / "tablefile_61111-0004_hierarchy_levels_de.zip")
    df = parsed.df
    levels = ["CC13A2", "CC13A3", "CC13A4", "CC13A5"]
    assert parsed.hierarchy_levels == [levels]
    assert parsed.ungrouped_measures == {}
    assert set(levels) <= set(parsed.dimension_codes)
    set_per_row = df.select(pl.sum_horizontal(pl.col(levels).is_not_null().cast(pl.Int8)))
    assert set_per_row.to_series().to_list() == [1] * df.height
    bread = df.filter(pl.col("CC13A5") == "CC13-01111")
    assert bread.height == 1 and bread.get_column("CC13A2").to_list() == [None]
    assert df.filter(pl.col("CC13A2").is_not_null()).get_column("CC13A2").sort().to_list() == [
        "CC13-01",
        "CC13-07",
    ]

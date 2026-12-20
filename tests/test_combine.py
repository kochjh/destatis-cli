"""Tests for join, deflate and index with small synthetic tables."""

import datetime as dt
import json
from pathlib import Path

import polars as pl
import pytest
from typer.testing import CliRunner

from destatis_cli.combine import (
    PROVENANCE_KEY,
    CombineError,
    deflate_table,
    index_table,
    join_tables,
)

_BASE_SCHEMA = {
    "source": pl.String,
    "table_code": pl.String,
    "region_code": pl.String,
    "region_label": pl.String,
    "time_start": pl.Date,
    "freq": pl.String,
    "year": pl.Int32,
    "time_label": pl.String,
    "measure_code": pl.String,
    "measure_label": pl.String,
    "value": pl.Float64,
    "unit": pl.String,
    "flag": pl.String,
}


def make_df(rows: list[dict], dims: tuple[str, ...] = ()) -> pl.DataFrame:
    """Turn short rows (region, year, value, …) into the layout that fetch writes."""
    records = []
    for r in rows:
        year = r["year"]
        month = r.get("month")
        freq = r.get("freq", "M" if month else "A")
        time_start = r.get("time_start") or dt.date(year, month or 1, 1)
        rec = {
            "source": "destatis",
            "table_code": r.get("table", "11111-0001"),
            "region_code": r.get("region"),
            "region_label": None if r.get("region") is None else f"Region {r['region']}",
            "time_start": time_start,
            "freq": freq,
            "year": year,
            "time_label": str(year),
        }
        for d in dims:
            rec[d] = r.get(d, "_TOTAL")
            rec[f"{d}_label"] = f"{rec[d]} (Label)"
        rec.update(
            measure_code=r.get("measure", "M1"),
            measure_label=f"Measure {r.get('measure', 'M1')}",
            value=None if r.get("value") is None else float(r["value"]),
            unit=r.get("unit", "EUR"),
            flag=r.get("flag"),
        )
        records.append(rec)
    schema = dict(_BASE_SCHEMA)
    for d in dims:
        schema[d] = pl.String
        schema[f"{d}_label"] = pl.String
    ordered = [c for c in records[0]]
    return pl.DataFrame(records, schema={c: schema[c] for c in ordered})


def write_table(path: Path, rows: list[dict], dims: tuple[str, ...] = ()) -> Path:
    df = make_df(rows, dims)
    df.write_parquet(path, metadata={PROVENANCE_KEY: json.dumps({"source": "test", "table": rows[0].get("table", "11111-0001")})})
    return path


def kind_of(excinfo) -> str:
    return excinfo.value.kind


@pytest.fixture
def paths(tmp_path):
    return tmp_path / "left.parquet", tmp_path / "right.parquet", tmp_path / "out.parquet"


def basic_left(regions=("01", "02"), years=(2020, 2021), measure="EINSP", unit="GWh"):
    return [
        {"region": r, "year": y, "value": 10 * int(r) + y - 2020, "measure": measure, "unit": unit}
        for r in regions
        for y in years
    ]


def basic_right(regions=("01", "02"), years=(2020, 2021), measure="BEVSTD", unit="Anzahl"):
    return [
        {"region": r, "year": y, "value": 1000 * int(r) + y, "measure": measure, "unit": unit}
        for r in regions
        for y in years
    ]


def test_join_happy_path(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_right())
    res = join_tables(l, r, out=out)

    assert res.summary["operation"] == "join"
    assert res.summary["rows"] == 4
    assert res.summary["coverage_pct"] == 100.0
    assert res.summary["unmatched_left"] == 0
    assert res.summary["join_key"] == ["region_code", "year"]
    assert "warnings" not in res.summary

    df = pl.read_parquet(out)
    assert {"EINSP", "BEVSTD", "EINSP_unit", "BEVSTD_flag"} <= set(df.columns)
    row = df.filter((pl.col("region_code") == "02") & (pl.col("year") == 2021)).row(0, named=True)
    assert row["EINSP"] == 21.0 and row["BEVSTD"] == 4021.0

    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert prov["operation"] == "join"
    assert prov["coverage"]["matched"] == 4
    assert prov["inputs"]["left"]["provenance"]["source"] == "test"


def test_join_matches_year_with_reporting_date(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(
        r,
        [
            {**row, "time_start": dt.date(row["year"], 12, 31)}
            for row in basic_right()
        ],
    )
    res = join_tables(l, r, out=out)
    assert res.summary["rows"] == 4
    # Time columns come from the left side
    assert pl.read_parquet(out).get_column("time_start").to_list()[0] == dt.date(2020, 1, 1)


def test_join_key_coverage_fails_loud_and_allow_partial(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_right()[:-1])  # region 02 / 2021 is missing

    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "key_coverage"
    assert "02" in str(exc.value)

    res = join_tables(l, r, out=out, allow_partial=True)
    assert res.summary["unmatched_left"] == 1
    assert res.summary["null_counts"]["BEVSTD"] == 1
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert any("--allow-partial" in n for n in prov["notes"])


def test_join_overrides_recorded_even_when_unexercised(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_right())
    res = join_tables(l, r, out=out, allow_partial=True, allow_level_mismatch=True)
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert prov["overrides"] == ["--allow-partial", "--allow-level-mismatch"]
    assert "notes" not in prov
    assert res.summary["coverage_pct"] == 100.0


def test_join_level_mismatch(paths):
    l, r, out = paths
    write_table(l, basic_left())  # AGS-2
    write_table(r, basic_right(regions=("01001", "02002")))  # AGS-5

    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "level_mismatch"

    res = join_tables(l, r, out=out, allow_partial=True, allow_level_mismatch=True)
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert any("--allow-level-mismatch" in n for n in prov["notes"])
    assert res.summary["coverage_pct"] == 0.0


def test_join_freq_mismatch(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(
        r,
        [
            {"region": "01", "year": 2020, "month": m, "freq": "Q", "value": m}
            for m in (1, 4, 7, 10)
        ],
    )
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "time_mismatch"


def test_join_ambiguous_dims_fail_and_filter_resolves(paths):
    l, r, out = paths
    rows = [
        {**row, "GES": ges, "value": row["value"] + i}
        for row in basic_left()
        for i, ges in enumerate(("GESM", "GESW"))
    ]
    write_table(l, rows, dims=("GES",))
    write_table(r, basic_right())

    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "ambiguous_dimensions"
    assert "GES" in str(exc.value)

    res = join_tables(l, r, out=out, left_filters={"GES": "GESM"})
    assert res.summary["rows"] == 4
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert prov["inputs"]["left"]["resolved_dims"] == {"GES": "GESM"}


def test_join_unknown_filter_code_fails(paths):
    l, r, out = paths
    write_table(l, [{**row, "GES": "GESM"} for row in basic_left()], dims=("GES",))
    write_table(r, basic_right())
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out, left_filters={"GES": "NONSENSE"})
    assert kind_of(exc) == "input"
    assert "GESM" in str(exc.value)  # lists the available codes


def test_join_agg_sum_folds_dims_and_respects_missing(paths):
    l, r, out = paths
    rows = []
    for row in basic_left():
        rows.append({**row, "BAUGB7": "B1"})
        rows.append({**row, "BAUGB7": "B2", "value": 100})
    # Region 02/2021 has markers only, so its sum must be null, not 0
    for row in rows:
        if row["region"] == "02" and row["year"] == 2021:
            row["value"], row["flag"] = None, "-"
    write_table(l, rows, dims=("BAUGB7",))
    write_table(r, basic_right())

    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "ambiguous_dimensions"

    join_tables(l, r, out=out, left_agg="sum", left_name="permits")
    df = pl.read_parquet(out)
    assert df.filter((pl.col("region_code") == "01") & (pl.col("year") == 2020)).get_column("permits")[0] == 110.0
    assert df.filter((pl.col("region_code") == "02") & (pl.col("year") == 2021)).get_column("permits")[0] is None
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    agg = prov["inputs"]["left"]["aggregated"]
    assert agg == {"dims": ["BAUGB7"], "agg": "sum", "rows_in": 8, "missing_values": 2}
    flags = {(r["region_code"], r["year"]): r["permits_flag"] for r in df.to_dicts()}
    assert flags[("01", 2020)] is None and flags[("02", 2021)] == "missing"


def test_join_agg_sum_marks_partial_sums(paths):
    l, r, out = paths
    rows = [
        {"region": "01", "year": 2020, "BAUGB7": "B1", "value": 10},
        {"region": "01", "year": 2020, "BAUGB7": "B2", "value": None, "flag": "x"},
        {"region": "01", "year": 2020, "BAUGB7": "B3", "value": 5},
    ]
    write_table(l, rows, dims=("BAUGB7",))
    write_table(r, basic_right(regions=("01",), years=(2020,)))
    join_tables(l, r, out=out, left_agg="sum", left_name="permits")
    row = pl.read_parquet(out).row(0, named=True)
    assert row["permits"] == 15.0
    assert row["permits_flag"] == "partial"


@pytest.mark.parametrize("side", ["left", "right"])
def test_join_aggregation_cannot_hide_duplicate_source_keys(paths, side):
    l, r, out = paths
    rows = [
        {"region": "01", "year": 2020, "value": 4, "D": "a"},
        {"region": "01", "year": 2020, "value": 4, "D": "a"},
        {"region": "01", "year": 2020, "value": 6, "D": "b"},
    ]
    duplicate_path, other_path = (l, r) if side == "left" else (r, l)
    write_table(duplicate_path, rows, dims=("D",))
    write_table(other_path, basic_right(regions=("01",), years=(2020,)))
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out, **{f"{side}_agg": "sum"})
    assert kind_of(exc) == "cardinality"
    assert not out.exists()


def test_join_multi_measure_requires_selection(paths):
    l, r, out = paths
    write_table(l, basic_left() + basic_left(measure="VERBR", unit="GWh"))
    write_table(r, basic_right())
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert "--left-measure" in (exc.value.hint or "")

    res = join_tables(l, r, out=out, left_measure="VERBR")
    assert res.summary["left"]["measure"] == "VERBR"


def test_join_same_measure_code_requires_names(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_left(measure="EINSP"))
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert "--left-name" in (exc.value.hint or "")

    res = join_tables(l, r, out=out, left_name="a", right_name="b")
    assert {"a", "b"} <= set(res.summary["columns"])


def test_join_cardinality_guard(paths):
    l, r, out = paths
    write_table(l, basic_left() + basic_left()[:1])  # duplicate row
    write_table(r, basic_right())
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "cardinality"


def test_join_warns_about_different_regional_keys(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_right(regions=("01", "02", "03")))
    res = join_tables(l, r, out=out)
    assert res.summary["unmatched_right"] == 2
    assert any("boundary changes" in w for w in res.summary["warnings"])


def test_join_region_missing_side(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, [{**row, "region": None} for row in basic_right()])
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "region_missing"


def test_join_national_time_only(paths):
    l, r, out = paths
    write_table(l, [{**row, "region": None} for row in basic_left(regions=("01",))])
    write_table(r, [{**row, "region": None} for row in basic_right(regions=("01",))])
    res = join_tables(l, r, out=out)
    assert res.summary["join_key"] == ["year"]
    assert res.summary["rows"] == 2


def test_join_non_canonical_input(tmp_path):
    bad = tmp_path / "bad.parquet"
    pl.DataFrame({"a": [1]}).write_parquet(bad)
    with pytest.raises(CombineError) as exc:
        join_tables(bad, bad)
    assert kind_of(exc) == "input"


def test_join_on_shared_dimension(paths):
    l, r, out = paths
    left_rows = [
        {**row, "ENRG": e, "value": row["value"] + i}
        for row in basic_left()
        for i, e in enumerate(("SOLAR", "WIND"))
    ]
    right_rows = [
        {**row, "ENRG": e, "value": row["value"] + i}
        for row in basic_right()
        for i, e in enumerate(("SOLAR", "WIND"))
    ]
    write_table(l, left_rows, dims=("ENRG",))
    write_table(r, right_rows, dims=("ENRG",))

    res = join_tables(l, r, out=out, on=["ENRG"])
    assert res.summary["join_key"] == ["region_code", "ENRG", "year"]
    assert res.summary["rows"] == 8
    assert res.summary["coverage_pct"] == 100.0
    df = pl.read_parquet(out)
    assert {"ENRG", "ENRG_label"} <= set(df.columns)
    row = df.filter(
        (pl.col("region_code") == "01") & (pl.col("year") == 2020) & (pl.col("ENRG") == "WIND")
    ).row(0, named=True)
    assert row["EINSP"] == 11.0 and row["BEVSTD"] == 3021.0


def test_join_duplicate_on_rejected(paths):
    l, r, out = paths
    write_table(l, [{**row, "ENRG": "E1"} for row in basic_left()], dims=("ENRG",))
    write_table(r, [{**row, "ENRG": "E1"} for row in basic_right()], dims=("ENRG",))
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, on=["ENRG", "ENRG"], out=out)
    assert kind_of(exc) == "input"
    assert "more than once" in str(exc.value)


def test_join_on_unknown_dimension(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_right())
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out, on=["ENRG"])
    assert kind_of(exc) == "input"
    assert "ENRG" in str(exc.value)


def test_join_name_collisions_fail_loud(paths):
    l, r, out = paths
    write_table(l, basic_left())
    write_table(r, basic_right())

    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out, left_name="year")
    assert kind_of(exc) == "input"

    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out, right_name="EINSP_unit")
    assert kind_of(exc) == "input"


def test_combine_outputs_are_not_reaccepted(paths):
    target, deflator, out = paths
    write_table(target, basic_left())
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    deflate_table(target, deflator, base_year=2020, out=out)

    for op in (
        lambda: join_tables(out, deflator, out=target.with_suffix(".x.parquet")),
        lambda: index_table(out, base_year=2020, out=target.with_suffix(".y.parquet")),
    ):
        with pytest.raises(CombineError) as exc:
            op()
        assert kind_of(exc) == "input"
        assert "combine output" in str(exc.value)


def test_foreign_float_column_rejected(paths):
    l, r, out = paths
    df = make_df(basic_left()).with_columns(pl.lit(1.5).alias("derived"))
    df.write_parquet(l, metadata={PROVENANCE_KEY: json.dumps({"source": "test"})})
    write_table(r, basic_right())
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "input"
    assert "derived" in str(exc.value)


def test_missing_or_malformed_provenance_rejected(paths):
    l, r, out = paths
    write_table(r, basic_right())

    make_df(basic_left()).write_parquet(l)
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "input"
    assert "provenance" in str(exc.value)

    make_df(basic_left()).write_parquet(l, metadata={PROVENANCE_KEY: "{broken"})
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "input"
    assert "JSON" in str(exc.value)

    make_df(basic_left()).write_parquet(l, metadata={PROVENANCE_KEY: json.dumps(["list"])})
    with pytest.raises(CombineError) as exc:
        join_tables(l, r, out=out)
    assert kind_of(exc) == "input"


def vpi_rows(values: dict[int, float | None], unit="2020=100", region="DG"):
    return [
        {"region": region, "year": y, "value": v, "measure": "PREIS1", "unit": unit, "table": "61111-0001"}
        for y, v in values.items()
    ]


def test_deflate_happy_path(paths):
    target, deflator, out = paths
    write_table(target, basic_left(years=(2020, 2021)))
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    res = deflate_table(target, deflator, base_year=2020, out=out)

    df = pl.read_parquet(out)
    row = df.filter((pl.col("region_code") == "01") & (pl.col("year") == 2021)).row(0, named=True)
    assert row["real_value"] == pytest.approx(11 * 100 / 110)
    assert res.summary["real_label"] == "GWh (real, base year 2020)"
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    derived = prov["derived_columns"]["real_value"]
    assert derived["base_year"] == 2020 and derived["deflator_table"] == "61111-0001"


@pytest.mark.parametrize("dims", [(), ("D",)])
def test_deflate_duplicate_target_keys_fail(paths, dims):
    target, deflator, out = paths
    rows = [
        {"region": "01", "year": 2020, "value": 10, "D": "a"},
        {"region": "01", "year": 2020, "value": 20, "D": "a"},
    ]
    if dims:
        rows.append({"region": "01", "year": 2020, "value": 30, "D": "b"})
    write_table(target, rows, dims=dims)
    write_table(deflator, vpi_rows({2020: 100.0}))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "cardinality"
    assert not out.exists()


def test_deflate_unit_guard(paths):
    target, deflator, out = paths
    write_table(target, basic_left(unit="%"))
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "unit_guard"


def test_deflate_coverage_fails_and_allow_partial(paths):
    target, deflator, out = paths
    write_table(target, basic_left(years=(2020, 2021, 2022)))
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "deflator_coverage"
    assert "2022" in str(exc.value)

    res = deflate_table(target, deflator, base_year=2020, out=out, allow_partial=True)
    assert res.summary["null_counts"]["deflator_missing"] == 2  # 2 regions in 2022
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert any("--allow-partial" in n for n in prov["notes"])


def test_deflate_base_year_guards(paths):
    target, deflator, out = paths
    write_table(target, basic_left())
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2010, out=out)
    assert kind_of(exc) == "base_year"

    write_table(deflator, vpi_rows({2020: None, 2021: 110.0}))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"


@pytest.mark.parametrize("invalid", [0.0, float("nan"), float("inf"), -float("inf")])
def test_deflate_zero_or_nonfinite_deflator_fails(paths, invalid):
    target, deflator, out = paths
    write_table(target, basic_left(years=(2020, 2021)))
    write_table(deflator, vpi_rows({2020: 100.0, 2021: invalid}))

    for kwargs in ({}, {"allow_partial": True}):
        with pytest.raises(CombineError) as exc:
            deflate_table(target, deflator, base_year=2020, out=out, **kwargs)
        assert kind_of(exc) == "deflator_invalid"

    # A 0 outside the target period does not matter
    write_table(target, basic_left(years=(2020, 2021)))
    write_table(deflator, vpi_rows({2019: 0.0, 2020: 100.0, 2021: 110.0}))
    res = deflate_table(target, deflator, base_year=2020, out=out)
    assert res.summary["null_counts"]["real_value"] == 0


def test_deflate_overrides_recorded_even_when_unexercised(paths):
    target, deflator, out = paths
    write_table(target, basic_left(years=(2020, 2021)))
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    deflate_table(target, deflator, base_year=2020, out=out, allow_partial=True)
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert prov["overrides"] == ["--allow-partial"]
    assert "notes" not in prov


def test_deflate_freq_mismatch(paths):
    target, deflator, out = paths
    write_table(
        target,
        [{"region": "01", "year": 2020, "month": m, "value": m} for m in (1, 2)],
    )
    write_table(deflator, vpi_rows({2020: 100.0}))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "time_mismatch"


def test_deflate_rejects_regional_deflator(paths):
    target, deflator, out = paths
    write_table(target, basic_left())
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}, region="01") + vpi_rows({2020: 99.0, 2021: 111.0}, region="02"))
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "input"


def test_deflate_vpi_unit_disambiguation(paths):
    """The CPI has the measure PREIS1 with the units % and 2020=100."""
    target, deflator, out = paths
    write_table(target, basic_left())
    write_table(
        deflator,
        vpi_rows({2020: 100.0, 2021: 110.0}) + vpi_rows({2020: 1.0, 2021: 2.0}, unit="%"),
    )
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert "--deflator-unit" in (exc.value.hint or "")

    res = deflate_table(target, deflator, base_year=2020, out=out, deflator_unit="2020=100")
    assert res.summary["deflator"]["unit"] == "2020=100"


def test_deflate_warns_on_non_index_deflator(paths):
    target, deflator, out = paths
    write_table(target, basic_left())
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}, unit="Anzahl"))
    res = deflate_table(target, deflator, base_year=2020, out=out)
    assert any("price index" in w for w in res.summary["warnings"])


def test_deflate_coverage_ignores_marker_only_periods(paths):
    target, deflator, out = paths
    rows = basic_left(years=(2020, 2021)) + [
        {"region": r, "year": 2022, "value": None, "flag": "...", "measure": "EINSP", "unit": "GWh"}
        for r in ("01", "02")
    ]
    write_table(target, rows)
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))
    res = deflate_table(target, deflator, base_year=2020, out=out)
    assert res.summary["null_counts"]["nominal_missing"] == 2
    assert res.summary["null_counts"]["deflator_missing"] == 0
    assert "notes" not in res.summary


def test_deflate_incomplete_base_year_fails(paths):
    target, deflator, out = paths
    write_table(target, [{"region": "01", "year": 2021, "month": 1, "value": 100}])
    write_table(
        deflator,
        [
            {"region": "DG", "year": 2020, "month": m, "value": 100.0, "measure": "PREIS1", "unit": "2020=100"}
            for m in range(1, 7)
        ]
        + [{"region": "DG", "year": 2021, "month": 1, "value": 110.0, "measure": "PREIS1", "unit": "2020=100"}],
    )
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"
    assert "12" in str(exc.value)


def test_deflate_zero_base_period_fails_even_outside_target_periods(paths):
    target, deflator, out = paths
    write_table(target, [{"region": "01", "year": 2021, "month": 1, "value": 100}])
    write_table(deflator, [
        {"region": "DG", "year": 2020, "month": m, "value": 0 if m == 1 else 100}
        for m in range(1, 13)
    ] + [{"region": "DG", "year": 2021, "month": 1, "value": 110}])
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out, allow_partial=True)
    assert kind_of(exc) == "base_year"
    assert not out.exists()


def test_deflator_ambiguous_hint_names_only_real_flags(paths):
    """There is no --deflator-agg, so the hint must not suggest it."""
    target, deflator, out = paths
    write_table(target, basic_left())
    write_table(
        deflator,
        [
            {**row, "WOHN": w}
            for row in vpi_rows({2020: 100.0, 2021: 110.0})
            for w in ("W1", "W2")
        ],
        dims=("WOHN",),
    )
    with pytest.raises(CombineError) as exc:
        deflate_table(target, deflator, base_year=2020, out=out)
    assert kind_of(exc) == "ambiguous_dimensions"
    assert "--deflator-filter" in exc.value.hint
    assert "agg" not in exc.value.hint


def test_index_happy_group_consistent(paths):
    target, _, out = paths
    rows = [
        {"region": "01", "year": 2020, "value": 50},
        {"region": "01", "year": 2021, "value": 75},
        {"region": "02", "year": 2020, "value": 200},
        {"region": "02", "year": 2021, "value": 100},
    ]
    write_table(target, rows)
    res = index_table(target, base_year=2020, out=out)

    df = pl.read_parquet(out)
    by = {(r["region_code"], r["year"]): r["index_value"] for r in df.to_dicts()}
    assert by[("01", 2020)] == 100.0 and by[("01", 2021)] == 150.0
    assert by[("02", 2021)] == 50.0
    assert res.summary["index_unit"] == "2020=100"
    assert res.summary["series"] == 2
    prov = json.loads(pl.read_parquet_metadata(out)[PROVENANCE_KEY])
    assert prov["derived_columns"]["index_value"]["base_year"] == 2020


def test_index_base_year_missing_in_one_group(paths):
    target, _, out = paths
    rows = [
        {"region": "01", "year": 2020, "value": 50},
        {"region": "01", "year": 2021, "value": 75},
        {"region": "02", "year": 2021, "value": 100},
    ]
    write_table(target, rows)
    with pytest.raises(CombineError) as exc:
        index_table(target, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"
    assert "02" in str(exc.value)


def test_index_base_null_or_zero(paths):
    target, _, out = paths
    write_table(target, [
        {"region": "01", "year": 2020, "value": None, "flag": "-"},
        {"region": "01", "year": 2021, "value": 75},
    ])
    with pytest.raises(CombineError) as exc:
        index_table(target, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"
    assert "'region_code': '01'" in str(exc.value)

    write_table(target, [
        {"region": "01", "year": 2020, "value": 0},
        {"region": "01", "year": 2021, "value": 75},
    ])
    with pytest.raises(CombineError) as exc:
        index_table(target, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf")])
def test_index_nonfinite_base_fails(paths, invalid):
    target, _, out = paths
    write_table(target, [
        {"region": "01", "year": 2020, "value": invalid},
        {"region": "01", "year": 2021, "value": 11.0},
    ])
    with pytest.raises(CombineError) as exc:
        index_table(target, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"


def test_index_monthly_uses_base_year_mean(paths):
    target, _, out = paths
    # Full base year (mean 100) and one more month
    rows = [
        {"region": "01", "year": 2020, "month": m, "value": 90 if m % 2 else 110}
        for m in range(1, 13)
    ] + [{"region": "01", "year": 2021, "month": 1, "value": 150}]
    write_table(target, rows)
    res = index_table(target, base_year=2020, out=out)
    df = pl.read_parquet(out)
    assert df.filter(pl.col("year") == 2021).get_column("index_value")[0] == 150.0
    assert df.get_column("index_value")[0] == 90.0
    assert "mean of the base year" in res.summary["provenance"]["derived_columns"]["index_value"]["base"]


def test_index_incomplete_base_year_fails(paths):
    target, _, out = paths
    write_table(target, [
        {"region": "01", "year": 2020, "month": 1, "value": 90},
        {"region": "01", "year": 2020, "month": 2, "value": 110},
        {"region": "01", "year": 2021, "month": 1, "value": 150},
    ])
    with pytest.raises(CombineError) as exc:
        index_table(target, base_year=2020, out=out)
    assert kind_of(exc) == "base_year"
    assert "12" in str(exc.value)


def test_index_duplicate_keys_fail(paths):
    """Such files come from fetch --keep-duplicates."""
    target, _, out = paths
    rows = [
        {"region": "01", "year": 2020, "value": 50},
        {"region": "01", "year": 2020, "value": 60},
        {"region": "01", "year": 2021, "value": 75},
    ]
    write_table(target, rows)
    with pytest.raises(CombineError) as exc:
        index_table(target, base_year=2020, out=out)
    assert kind_of(exc) == "cardinality"


def test_index_without_region_or_dims(paths):
    target, _, out = paths
    write_table(target, [
        {"region": None, "year": 2020, "value": 50},
        {"region": None, "year": 2021, "value": 60},
    ])
    res = index_table(target, base_year=2020, out=out)
    assert res.summary["series"] == 1
    df = pl.read_parquet(out)
    assert df.get_column("index_value").to_list() == [100.0, 120.0]
    assert "_group" not in df.columns


def test_index_keeps_dims_as_groups(paths):
    target, _, out = paths
    rows = [
        {"region": "01", "year": y, "GES": ges, "value": v}
        for (y, ges, v) in [(2020, "GESM", 10), (2021, "GESM", 20), (2020, "GESW", 40), (2021, "GESW", 20)]
    ]
    write_table(target, rows, dims=("GES",))
    res = index_table(target, base_year=2020, out=out)
    df = pl.read_parquet(out)
    by = {(r["GES"], r["year"]): r["index_value"] for r in df.to_dicts()}
    assert by[("GESM", 2021)] == 200.0 and by[("GESW", 2021)] == 50.0
    assert res.summary["grouped_by"] == ["region_code", "GES"]


def test_join_on_real_fetch_artifact(tmp_path):
    from destatis_cli.ffcsv import parse_ffcsv

    parsed = parse_ffcsv(
        Path(__file__).parent / "fixtures" / "ffcsv" / "12411-0013_stag_de_flat.csv",
        table_code="12411-0013",
    )
    pop_path = tmp_path / "pop.parquet"
    parsed.df.write_parquet(pop_path, metadata={PROVENANCE_KEY: json.dumps({"table": "12411-0013"})})

    keys = (
        parsed.df.filter(pl.col("GES") == "_TOTAL", pl.col("ALT103") == "ALT075")
        .select("region_code", "year")
        .unique()
    )
    other = tmp_path / "other.parquet"
    write_table(other, [
        {"region": r["region_code"], "year": r["year"], "value": 1.0, "measure": "TEST", "unit": "Anzahl"}
        for r in keys.to_dicts()
    ])

    res = join_tables(
        pop_path, other,
        left_filters={"GES": "_TOTAL", "ALT103": "ALT075"},
        out=tmp_path / "joined.parquet",
    )
    assert res.summary["coverage_pct"] == 100.0
    assert res.summary["join_key"] == ["region_code", "year"]


def test_cli_join_happy_and_guardrail_error(tmp_path):
    from destatis_cli.cli import app

    l, r = tmp_path / "l.parquet", tmp_path / "r.parquet"
    write_table(l, basic_left())
    write_table(r, basic_right())
    res = CliRunner().invoke(app, ["join", str(l), str(r), "--out", str(tmp_path / "j.parquet"), "--no-preview"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["operation"] == "join"

    write_table(r, basic_right()[:-1])
    res = CliRunner().invoke(app, ["join", str(l), str(r), "--out", str(tmp_path / "j.parquet")])
    assert res.exit_code == 1
    err = json.loads(res.stderr)
    assert err["error"]["kind"] == "key_coverage"
    assert "hint" in err["error"]


def test_cli_deflate_and_index(tmp_path):
    from destatis_cli.cli import app

    target, deflator = tmp_path / "t.parquet", tmp_path / "d.parquet"
    write_table(target, basic_left())
    write_table(deflator, vpi_rows({2020: 100.0, 2021: 110.0}))

    res = CliRunner().invoke(
        app,
        ["deflate", str(target), str(deflator), "--base-year", "2020", "--out", str(tmp_path / "real.parquet")],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["base_year"] == 2020

    res = CliRunner().invoke(
        app, ["index", str(target), "--base-year", "2030", "--out", str(tmp_path / "idx.parquet")]
    )
    assert res.exit_code == 1
    assert json.loads(res.stderr)["error"]["kind"] == "base_year"


def test_cli_filter_bad_format(tmp_path):
    from destatis_cli.cli import app

    res = CliRunner().invoke(app, ["join", "a.parquet", "b.parquet", "--left-filter", "GES"])
    assert res.exit_code == 2


def test_index_handles_hierarchy_level_columns_with_nulls(paths):
    # As in 61111-0004: each row sets one level column, the others are null
    target, _, out = paths
    rows = []
    for year, top, item in ((2020, 100, 100), (2021, 110, 80)):
        rows.append({"region": "DG", "year": year, "value": top, "L2": "CC13-01", "L5": None})
        rows.append({"region": "DG", "year": year, "value": item, "L2": None, "L5": "CC13-01111"})
    write_table(target, rows, dims=("L2", "L5"))
    res = index_table(target, base_year=2020, out=out)
    df = pl.read_parquet(out).filter(pl.col("year") == 2021)
    assert sorted(df.get_column("index_value").to_list()) == pytest.approx([80.0, 110.0])
    assert res.summary["series"] == 2

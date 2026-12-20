"""Guided helpers that combine fetched tables: join, deflate and index.

They read Parquet files written by ``fetch`` and write Parquet with provenance.
Known pitfalls (missing keys, mixed regional levels, different time bases,
incomplete base years) raise an error instead of producing wrong numbers.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import polars as pl

from destatis_cli import TOTAL_CODE, __version__
from destatis_cli.client import LICENSE
from destatis_cli.fetch import (
    DEFAULT_OUTPUT_DIR,
    PREVIEW_ROWS_DEFAULT,
    PROVENANCE_KEY,
    params_digest,
    write_parquet_with_provenance,
)

CANONICAL_COLUMNS = (
    "source",
    "table_code",
    "region_code",
    "region_label",
    "time_start",
    "freq",
    "year",
    "time_label",
    "measure_code",
    "measure_label",
    "value",
    "unit",
    "flag",
)

_TIME_COLUMNS = ("time_start", "freq", "year", "time_label")

# Units of values that are already relative and must not be deflated.
_DIMENSIONLESS_UNIT_RE = re.compile(r"%|=|index|prozent|anteil", re.IGNORECASE)

# Length of the regional key (AGS) -> official name of the level.
_AGS_LEVEL_NAMES = {2: "Land", 3: "Regierungsbezirk", 5: "Kreis", 8: "Gemeinde"}

_PERIODS_PER_YEAR = {"A": 1, "H": 2, "Q": 4, "M": 12}


class CombineError(ValueError):
    """Unusable input or a violated guardrail; ``kind`` tells them apart."""

    exit_code = 1

    def __init__(self, message: str, *, kind: str = "combine_guardrail", hint: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.hint = hint


@dataclass(frozen=True)
class CombineResult:
    summary: dict
    output_file: Path


@dataclass(frozen=True)
class TableSlice:
    """One measure of an input table, reduced to the rows to combine."""

    path: Path
    df: pl.DataFrame
    freq: str
    time_key: str  # "year" for annual data (also matches reporting dates), else "time_start"
    table_code: str | None
    measure_code: str
    measure_label: str | None
    unit: str | None
    dims: tuple[str, ...]  # dimensions still present as columns
    resolved: dict[str, str]  # dropped dimensions with their only value
    aggregated: dict | None
    has_region: bool
    region_levels: tuple[str, ...]
    provenance: dict


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _read_input(path: Path) -> tuple[pl.DataFrame, dict]:
    if not path.is_file():
        raise CombineError(f"{path}: file not found", kind="input")
    if path.suffix != ".parquet":
        raise CombineError(
            f"{path}: the combine helpers read Parquet",
            kind="input",
            hint="Use `destatis fetch` with --format parquet (the default); work with other formats directly in polars.",
        )
    try:
        df = pl.read_parquet(path)
        metadata = pl.read_parquet_metadata(path)
    except Exception as exc:
        raise CombineError(f"{path}: cannot read the Parquet file: {exc}", kind="input") from exc

    missing = [c for c in CANONICAL_COLUMNS if c not in df.columns]
    if missing:
        raise CombineError(
            f"{path}: not a table from `destatis fetch`, missing columns: {missing}",
            kind="input",
            hint="Inputs need the column layout that `destatis fetch` writes.",
        )

    raw = metadata.get(PROVENANCE_KEY)
    if not raw:
        raise CombineError(
            f"{path}: no provenance in the Parquet metadata, so this is not a `destatis fetch` file.",
            kind="input",
            hint="Inputs must come from `destatis fetch` so that sources stay traceable; "
            "combine your own tables in polars.",
        )
    try:
        provenance = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CombineError(
            f"{path}: the provenance metadata is not valid JSON, the file is damaged.",
            kind="input",
            hint="Recreate the file with `destatis fetch`.",
        ) from exc
    if not isinstance(provenance, dict):
        raise CombineError(
            f"{path}: the provenance metadata has an unexpected format, the file is damaged.",
            kind="input",
            hint="Recreate the file with `destatis fetch`.",
        )
    # These keep all required columns, but their derived columns would be taken for dimensions.
    if provenance.get("operation") in ("join", "deflate", "index"):
        raise CombineError(
            f"{path}: this is a combine output (operation={provenance['operation']!r}) and "
            "cannot be combined again.",
            kind="input",
            hint="Combine files from `destatis fetch`; continue with combine outputs in polars.",
        )
    return df, provenance


def _dimension_columns(df: pl.DataFrame) -> list[str]:
    fixed = set(CANONICAL_COLUMNS)
    dims = []
    for c in df.columns:
        if c in fixed or c.endswith("_label"):
            continue
        if df.schema[c] != pl.String:
            raise CombineError(
                f"Column {c!r} ({df.schema[c]}) is not a dimension; the input contains a derived "
                "or foreign column (combine output?).",
                kind="input",
                hint="Only unchanged `destatis fetch` files can be combined; drop extra columns in polars first.",
            )
        dims.append(c)
    return dims


def _region_levels(codes: list[str]) -> tuple[str, ...]:
    def level(code: str) -> str:
        if code == "DG":
            return "national (DG)"
        if code == TOTAL_CODE:
            return f"total ({TOTAL_CODE})"
        name = _AGS_LEVEL_NAMES.get(len(code))
        return f"AGS-{len(code)} ({name})" if name else f"AGS-{len(code)}"

    return tuple(sorted({level(c) for c in codes}))


def _prepare_side(
    path: Path,
    *,
    side: str,
    measure: str | None = None,
    unit: str | None = None,
    filters: dict[str, str] | None = None,
    agg: Literal["sum"] | None = None,
    resolve_dims: bool = True,
    keep_dims: tuple[str, ...] = (),
) -> TableSlice:
    """Reduce an input to one measure with one unit.

    Dimensions with more than one value must be resolved by a filter, ``agg`` or
    ``keep_dims``, unless ``resolve_dims`` is False.
    """
    df, provenance = _read_input(path)
    prefix = f"--{side}-" if side in ("left", "right", "deflator") else "--"
    filters = filters or {}

    dims = _dimension_columns(df)
    if unknown_keep := [k for k in keep_dims if k not in dims]:
        raise CombineError(
            f"{side}: --on {unknown_keep}: no such dimension. Available: {dims}",
            kind="input",
        )
    filterable = [*dims, "region_code"]
    for var, codes in filters.items():
        if var not in filterable:
            raise CombineError(
                f"{side}: cannot filter by {var!r}, available: {filterable}",
                kind="input",
            )
        wanted = [c.strip() for c in codes.split(",") if c.strip()]
        available = df.get_column(var).unique().to_list()
        unknown = sorted(set(wanted) - set(available))
        if unknown:
            raise CombineError(
                f"{side}: filter {var}={unknown}: no such code. "
                f"Available: {sorted(str(a) for a in available)[:20]}",
                kind="input",
            )
        df = df.filter(pl.col(var).is_in(wanted))
    if not df.height:
        raise CombineError(f"{side}: no rows left after the filters {filters}", kind="input")

    measures = df.select("measure_code", "measure_label", "unit").unique(maintain_order=True)
    codes = measures.get_column("measure_code").unique().to_list()
    if measure is not None:
        if measure not in codes:
            raise CombineError(
                f"{side}: measure {measure!r} not found, available: {measures.to_dicts()}",
                kind="input",
            )
        df = df.filter(pl.col("measure_code") == measure)
    elif len(codes) > 1:
        raise CombineError(
            f"{side}: the table has {len(codes)} measures, choose one: {measures.to_dicts()}",
            kind="input",
            hint=f"Set {prefix}measure CODE.",
        )

    units = df.get_column("unit").unique().to_list()
    if unit is not None:
        if unit not in units:
            raise CombineError(
                f"{side}: unit {unit!r} not found, available: {units}", kind="input"
            )
        df = df.filter(pl.col("unit") == unit)
        units = [unit]
    elif len(units) > 1:
        raise CombineError(
            f"{side}: measure {df.get_column('measure_code')[0]!r} has several units {units}. "
            "ffcsv cannot always tell such measures apart (known case: CPI PREIS1).",
            kind="input",
            hint=f"Set {prefix}unit UNIT (e.g. '2020=100').",
        )

    measure_code, measure_label = df.select("measure_code", "measure_label").row(0)

    freqs = df.get_column("freq").unique().to_list()
    if len(freqs) > 1:
        raise CombineError(
            f"{side}: mixed time bases {freqs} in one file, split the input.",
            kind="time_mismatch",
        )
    freq = freqs[0]

    table_codes = df.get_column("table_code").unique().to_list()
    table_code = table_codes[0] if len(table_codes) == 1 else "+".join(sorted(map(str, table_codes)))

    region_nulls = df.get_column("region_code").null_count()
    has_region = region_nulls < df.height
    if 0 < region_nulls < df.height:
        raise CombineError(
            f"{side}: region_code is only partly filled ({region_nulls}/{df.height} null), "
            "the input is mixed or damaged.",
            kind="input",
        )
    region_levels = (
        _region_levels(df.get_column("region_code").unique().to_list()) if has_region else ()
    )

    resolved: dict[str, str] = {}
    ambiguous: list[tuple[str, int, list[str]]] = []
    remaining: list[str] = []
    for dim in dims:
        if dim in keep_dims:
            remaining.append(dim)
            continue
        values = df.get_column(dim).unique().to_list()
        if len(values) == 1:
            resolved[dim] = values[0]
            df = df.drop(dim, f"{dim}_label", strict=False)
        elif resolve_dims:
            ambiguous.append((dim, len(values), sorted(map(str, values))[:8]))
        else:
            remaining.append(dim)

    aggregated = None
    if ambiguous and agg == "sum":
        agg_dims = [d for d, _, _ in ambiguous]
        # Otherwise duplicates would disappear in plausible sums.
        _check_unique_key(
            df,
            (["region_code"] if has_region else []) + [*remaining, *agg_dims, "time_start"],
            side,
        )
        rows_in, missing_values = df.height, df.get_column("value").null_count()
        keys = (["region_code", "region_label"] if has_region else []) + [
            *(c for d in remaining for c in (d, f"{d}_label") if c in df.columns),
            *_TIME_COLUMNS,
        ]
        df = (
            df.group_by(keys, maintain_order=True)
            .agg(
                pl.col("value").sum().alias("_sum"),
                pl.col("value").is_not_null().sum().alias("_n"),
                pl.len().alias("_rows"),
            )
            # A sum over missing values only must be null, not 0.
            .with_columns(
                pl.when(pl.col("_n") > 0).then(pl.col("_sum")).otherwise(None).alias("value"),
                pl.when(pl.col("_n") == pl.col("_rows"))
                .then(pl.lit(None, dtype=pl.String))
                .when(pl.col("_n") > 0)
                .then(pl.lit("partial"))
                .otherwise(pl.lit("missing"))
                .alias("flag"),
            )
            .drop("_sum", "_n", "_rows")
            .with_columns(pl.lit(units[0], dtype=pl.String).alias("unit"))
        )
        aggregated = {
            "dims": agg_dims,
            "agg": "sum",
            "rows_in": rows_in,
            "missing_values": missing_values,
        }
    elif ambiguous:
        detail = "; ".join(f"{d} ({n} values, e.g. {vals})" for d, n, vals in ambiguous)
        if side in ("left", "right"):
            hint = (
                f"Filter to one value with {prefix}filter DIM=CODE, keep the dimension as a join "
                f"key with --on DIM, or set {prefix}agg sum (sums over the remaining dimensions; "
                "only if that makes sense for the data)."
            )
        else:
            hint = f"Filter to one value with {prefix}filter DIM=CODE."
        raise CombineError(
            f"{side}: unresolved dimensions: {detail}. The key would be ambiguous.",
            kind="ambiguous_dimensions",
            hint=hint,
        )

    return TableSlice(
        path=path,
        df=df,
        freq=freq,
        time_key="year" if freq == "A" else "time_start",
        table_code=table_code,
        measure_code=measure_code,
        measure_label=measure_label,
        unit=units[0],
        dims=tuple(remaining),
        resolved=resolved,
        aggregated=aggregated,
        has_region=has_region,
        region_levels=region_levels,
        provenance=provenance,
    )


def _input_record(side: TableSlice, filters: dict[str, str] | None) -> dict:
    record: dict = {
        "path": str(side.path),
        "table": side.table_code,
        "measure": side.measure_code,
        "unit": side.unit,
    }
    if filters:
        record["filters"] = filters
    if side.resolved:
        record["resolved_dims"] = side.resolved
    if side.aggregated:
        record["aggregated"] = side.aggregated
    record["provenance"] = side.provenance
    return record


def _default_out(operation: str, parts: list[str | None], params: dict) -> Path:
    stem = "_".join([operation, *[p for p in parts if p]])
    return DEFAULT_OUTPUT_DIR / f"{stem}_{params_digest(params)}.parquet"


def _write_output(df: pl.DataFrame, out: Path, provenance: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    write_parquet_with_provenance(df, out, provenance)


def _finish_summary(summary: dict, df: pl.DataFrame, out: Path, provenance: dict, preview: int) -> dict:
    summary["license"] = LICENSE
    summary["output_file"] = str(out)
    summary["provenance"] = provenance
    if preview > 0:
        summary["preview"] = json.loads(df.head(preview).write_json())
    return summary


def _check_unique_key(df: pl.DataFrame, key: list[str], side: str) -> None:
    dups = df.filter(pl.struct(key).is_duplicated())
    if dups.height:
        raise CombineError(
            f"{side}: {dups.height} rows share the same key {key}, expected one row per key "
            f"(e.g. {dups.select(key).head(5).to_dicts()}).",
            kind="cardinality",
        )


def join_tables(
    left_path: Path,
    right_path: Path,
    *,
    left_measure: str | None = None,
    right_measure: str | None = None,
    left_unit: str | None = None,
    right_unit: str | None = None,
    left_filters: dict[str, str] | None = None,
    right_filters: dict[str, str] | None = None,
    left_agg: Literal["sum"] | None = None,
    right_agg: Literal["sum"] | None = None,
    left_name: str | None = None,
    right_name: str | None = None,
    on: list[str] | None = None,
    allow_partial: bool = False,
    allow_level_mismatch: bool = False,
    out: Path | None = None,
    preview: int = PREVIEW_ROWS_DEFAULT,
) -> CombineResult:
    """Join two tables on region_code and time.

    ``on`` adds shared dimensions to the join key. Annual data joins on ``year``,
    so that tables by year and by reporting date match.
    """
    on_dims = tuple(on or ())
    if dupes := sorted({d for d in on_dims if on_dims.count(d) > 1}):
        raise CombineError(
            f"--on {dupes}: dimension(s) given more than once.",
            kind="input",
            hint="Name each join dimension only once with --on.",
        )
    left = _prepare_side(
        left_path, side="left", measure=left_measure, unit=left_unit,
        filters=left_filters, agg=left_agg, keep_dims=on_dims,
    )
    right = _prepare_side(
        right_path, side="right", measure=right_measure, unit=right_unit,
        filters=right_filters, agg=right_agg, keep_dims=on_dims,
    )

    if left.freq != right.freq:
        raise CombineError(
            f"Time bases do not match: left is {left.freq}, right is {right.freq}.",
            kind="time_mismatch",
            hint="Aggregate to a common time basis first (polars) or fetch the matching table variant.",
        )
    if left.has_region != right.has_region:
        missing = "left" if not left.has_region else "right"
        raise CombineError(
            f"{missing} has no region_code values, a regional join is not possible.",
            kind="region_missing",
            hint="National series against regional data? Use `destatis deflate` to deflate; otherwise broadcast it in polars.",
        )
    if left.has_region and set(left.region_levels) != set(right.region_levels) and not allow_level_mismatch:
        raise CombineError(
            f"Regional levels do not match: left {list(left.region_levels)} vs "
            f"right {list(right.region_levels)}.",
            kind="level_mismatch",
            hint="Fetch the matching table variant (higher table number = finer level) "
            "or override with --allow-level-mismatch (is recorded in the provenance).",
        )

    left_name = left_name or left.measure_code
    right_name = right_name or right.measure_code
    if left_name == right_name:
        raise CombineError(
            f"Both value columns would be named {left_name!r} (same measure code on both sides).",
            kind="input",
            hint="Set --left-name/--right-name.",
        )

    time_key = left.time_key
    join_key = (["region_code"] if left.has_region else []) + [*on_dims, time_key]
    region_cols = ["region_code", "region_label"] if left.has_region else []
    on_label_cols = [c for d in on_dims if (c := f"{d}_label") in left.df.columns]

    generated = [
        c for n in (left_name, right_name) for c in (n, f"{n}_unit", f"{n}_flag")
    ]
    reserved = {"region_code", "region_label", *_TIME_COLUMNS, *on_dims, *on_label_cols}
    clashes = sorted({c for c in generated if c in reserved or generated.count(c) > 1})
    if clashes:
        raise CombineError(
            f"Names of the value columns clash with the output columns: {clashes}.",
            kind="input",
            hint="Choose different names with --left-name/--right-name.",
        )

    lf = left.df.select(
        *region_cols,
        *on_dims,
        *on_label_cols,
        *_TIME_COLUMNS,
        pl.col("value").alias(left_name),
        pl.col("unit").alias(f"{left_name}_unit"),
        pl.col("flag").alias(f"{left_name}_flag"),
    )
    rf = right.df.select(
        *(["region_code"] if left.has_region else []),
        *on_dims,
        pl.col(time_key),
        pl.col("value").alias(right_name),
        pl.col("unit").alias(f"{right_name}_unit"),
        pl.col("flag").alias(f"{right_name}_flag"),
    )
    _check_unique_key(lf, join_key, "left")
    _check_unique_key(rf, join_key, "right")

    unmatched_left = lf.join(rf, on=join_key, how="anti", nulls_equal=True).select(join_key).sort(join_key)
    unmatched_right = rf.join(lf, on=join_key, how="anti", nulls_equal=True).select(join_key).sort(join_key)

    warnings: list[str] = []
    notes: list[str] = []
    regions_differ = False
    if left.has_region:
        left_regions = set(left.df.get_column("region_code").unique().to_list())
        right_regions = set(right.df.get_column("region_code").unique().to_list())
        regions_differ = left_regions != right_regions
        if regions_differ:
            only_left = sorted(left_regions - right_regions)[:10]
            only_right = sorted(right_regions - left_regions)[:10]
            warnings.append(
                "The two sides contain different regional keys "
                f"(only left: {only_left}, only right: {only_right}). Possible cause: boundary changes "
                "such as district reforms, which are not harmonized. Check the result."
            )

    if unmatched_left.height and not allow_partial:
        pct = 100 * (1 - unmatched_left.height / lf.height)
        raise CombineError(
            f"Incomplete key coverage: {unmatched_left.height}/{lf.height} left keys have no match "
            f"(coverage {pct:.1f}%). Unmatched (max. 10): {unmatched_left.head(10).to_dicts()}"
            + (". The regional keys differ, possibly because of boundary changes." if regions_differ else ""),
            kind="key_coverage",
            hint="Align the periods and levels of the inputs, or use --allow-partial: unmatched keys "
            "stay in the result with null and are recorded in the provenance.",
        )
    if unmatched_left.height:
        notes.append(
            f"computed with --allow-partial: {unmatched_left.height} left keys have no match; "
            "their right-hand values are null"
        )
    if allow_level_mismatch and set(left.region_levels) != set(right.region_levels):
        notes.append(
            "computed with --allow-level-mismatch: joined across regional levels "
            f"{list(left.region_levels)} vs {list(right.region_levels)}"
        )
    if unmatched_right.height:
        warnings.append(
            f"{unmatched_right.height} keys of the right table do not occur on the left "
            f"(e.g. {unmatched_right.head(5).to_dicts()}) and are missing from the result."
        )

    joined = lf.join(rf, on=join_key, how="left", nulls_equal=True).sort(join_key)

    params = {
        "left": str(left_path), "right": str(right_path),
        "left_measure": left.measure_code, "right_measure": right.measure_code,
        "left_unit": left.unit, "right_unit": right.unit,
        "left_filters": left_filters, "right_filters": right_filters,
        "left_agg": left_agg, "right_agg": right_agg, "on": list(on_dims),
        "allow_partial": allow_partial, "allow_level_mismatch": allow_level_mismatch,
    }
    provenance = {
        "operation": "join",
        "computed_at": _now(),
        "tool": f"destatis-cli {__version__}",
        "join_key": join_key,
        "freq": left.freq,
        "coverage": {
            "left_keys": lf.height,
            "matched": lf.height - unmatched_left.height,
            "unmatched_left": unmatched_left.height,
            "unmatched_right": unmatched_right.height,
        },
        "inputs": {
            "left": {**_input_record(left, left_filters), "column": left_name},
            "right": {**_input_record(right, right_filters), "column": right_name},
        },
        "license": LICENSE,
    }
    # Record overrides even if they had no effect in this run.
    overrides = [
        flag
        for flag, is_set in (
            ("--allow-partial", allow_partial),
            ("--allow-level-mismatch", allow_level_mismatch),
        )
        if is_set
    ]
    if overrides:
        provenance["overrides"] = overrides
    if notes:
        provenance["notes"] = notes
    if warnings:
        provenance["warnings"] = warnings

    out = out or _default_out("join", [left.table_code, right.table_code], params)
    _write_output(joined, out, provenance)

    summary = {
        "operation": "join",
        "rows": joined.height,
        "join_key": join_key,
        "freq": left.freq,
        "coverage_pct": round(100 * (lf.height - unmatched_left.height) / lf.height, 2) if lf.height else None,
        "unmatched_left": unmatched_left.height,
        "unmatched_right": unmatched_right.height,
        "columns": joined.columns,
        "left": {"table": left.table_code, "measure": left.measure_code, "unit": left.unit, "column": left_name},
        "right": {"table": right.table_code, "measure": right.measure_code, "unit": right.unit, "column": right_name},
        "null_counts": {
            left_name: joined.get_column(left_name).null_count(),
            right_name: joined.get_column(right_name).null_count(),
        },
    }
    if warnings:
        summary["warnings"] = warnings
    if notes:
        summary["notes"] = notes
    return CombineResult(
        summary=_finish_summary(summary, joined, out, provenance, preview), output_file=out
    )


def deflate_table(
    target_path: Path,
    deflator_path: Path,
    *,
    base_year: int,
    measure: str | None = None,
    unit: str | None = None,
    filters: dict[str, str] | None = None,
    deflator_measure: str | None = None,
    deflator_unit: str | None = None,
    deflator_filters: dict[str, str] | None = None,
    allow_partial: bool = False,
    out: Path | None = None,
    preview: int = PREVIEW_ROWS_DEFAULT,
) -> CombineResult:
    """Convert nominal values to prices of ``base_year`` with a price index.

    ``real_value = value * D(base_year) / D(t)``, where D(base_year) is the mean
    of the deflator in the base year.
    """
    target = _prepare_side(
        target_path, side="target", measure=measure, unit=unit, filters=filters, resolve_dims=False
    )
    deflator = _prepare_side(
        deflator_path, side="deflator", measure=deflator_measure, unit=deflator_unit,
        filters=deflator_filters,
    )

    if target.unit and _DIMENSIONLESS_UNIT_RE.search(target.unit):
        raise CombineError(
            f"Target unit {target.unit!r} is already relative (index, share or percent) and "
            "cannot be deflated.",
            kind="unit_guard",
            hint="Deflate nominal values only (EUR, …); rebase indices with `destatis index`.",
        )
    warnings: list[str] = []
    if deflator.unit and "=" not in deflator.unit:
        warnings.append(
            f"Deflator unit {deflator.unit!r} does not look like a price index (base year=100). "
            "Is this the right deflator (e.g. CPI 61111-0001 for consumer prices)?"
        )
    if target.freq != deflator.freq:
        raise CombineError(
            f"Time bases do not match: target is {target.freq}, deflator is {deflator.freq}.",
            kind="time_mismatch",
            hint="Fetch the deflator with the same frequency (CPI: 61111-0001 annual; monthly "
            "61111-0002 via `fetch --keep-duplicates`, then --deflator-unit '2020=100' here).",
        )
    if deflator.has_region and deflator.df.get_column("region_code").n_unique() > 1:
        raise CombineError(
            "The deflator contains several regions, expected is ONE (national) index series.",
            kind="input",
            hint="--deflator-filter region_code=DG (or fetch the national CPI table).",
        )

    time_key = target.time_key
    _check_unique_key(
        target.df,
        (["region_code"] if target.has_region else []) + [*target.dims, time_key],
        "target",
    )
    _check_unique_key(deflator.df, [time_key], "deflator")

    base_rows = deflator.df.filter(pl.col("year") == base_year)
    year_min, year_max = deflator.df.get_column("year").min(), deflator.df.get_column("year").max()
    if not base_rows.height:
        raise CombineError(
            f"Base year {base_year} is not covered by the deflator ({year_min}–{year_max}).",
            kind="base_year",
            hint="Fetch the deflator with an earlier --startyear or choose another base year.",
        )
    if base_rows.get_column("value").null_count():
        raise CombineError(
            f"Base year {base_year}: the deflator has missing values.",
            kind="base_year",
        )
    expected_periods = _PERIODS_PER_YEAR.get(deflator.freq)
    if expected_periods is not None and base_rows.height != expected_periods:
        raise CombineError(
            f"Base year {base_year}: the deflator has {base_rows.height} instead of {expected_periods} "
            f"periods (freq {deflator.freq}), the base would not be an annual mean.",
            kind="base_year",
            hint="Fetch the deflator for the whole base year or choose a fully covered base year.",
        )
    # A single 0 would go unnoticed in the mean.
    if base_rows.filter((pl.col("value") == 0) | ~pl.col("value").is_finite()).height:
        raise CombineError(
            f"Base year {base_year}: the deflator contains 0 or non-finite values.",
            kind="base_year",
        )
    base_value = base_rows.get_column("value").mean()
    if base_value == 0 or not math.isfinite(base_value):
        raise CombineError(
            f"Base year {base_year}: the deflator base value is {base_value}.",
            kind="base_year",
        )

    # Periods without a nominal value (e.g. future months) need no deflator.
    target_times = target.df.filter(pl.col("value").is_not_null()).select(time_key).unique()
    # Would give inf/NaN, so this fails even with --allow-partial.
    invalid = deflator.df.filter(
        pl.col("value").is_not_null()
        & ((pl.col("value") == 0) | pl.col("value").is_nan() | pl.col("value").is_infinite())
    ).select(time_key).unique()
    invalid_matched = target_times.join(invalid, on=time_key, how="semi").sort(time_key)
    if invalid_matched.height:
        raise CombineError(
            f"The deflator is 0 or non-finite in {invalid_matched.height} target period(s) "
            f"(e.g. {invalid_matched.head(10).get_column(time_key).to_list()}); "
            "real_value would be inf/NaN.",
            kind="deflator_invalid",
            hint="Check the deflator (a price index is never 0), probably the wrong measure or unit.",
        )
    covered = deflator.df.filter(pl.col("value").is_not_null()).select(time_key).unique()
    missing = target_times.join(covered, on=time_key, how="anti").sort(time_key)
    if missing.height and not allow_partial:
        raise CombineError(
            f"Incomplete deflator coverage: {missing.height} target periods have no deflator value "
            f"(e.g. {missing.head(10).get_column(time_key).to_list()}; deflator: {year_min}–{year_max}).",
            kind="deflator_coverage",
            hint="Fetch the deflator for the whole target period, or use --allow-partial: "
            "real_value stays null there and is counted.",
        )

    joined = target.df.join(
        deflator.df.select(time_key, pl.col("value").alias("_deflator")), on=time_key, how="left"
    )
    result = joined.with_columns(
        (pl.col("value") * base_value / pl.col("_deflator")).alias("real_value")
    )
    nominal_missing = result.filter(pl.col("value").is_null()).height
    deflator_missing = result.filter(
        pl.col("value").is_not_null() & pl.col("_deflator").is_null()
    ).height
    result = result.drop("_deflator").sort(
        [c for c in ("region_code", time_key) if c in joined.columns]
    )

    notes = []
    if deflator_missing:
        notes.append(
            f"computed with --allow-partial: {deflator_missing} rows have no deflator value; real_value is null there"
        )

    real_label = f"{target.unit or ''} (real, base year {base_year})".strip()
    params = {
        "target": str(target_path), "deflator": str(deflator_path), "base_year": base_year,
        "measure": target.measure_code, "unit": target.unit,
        "filters": filters, "deflator_measure": deflator.measure_code,
        "deflator_unit": deflator.unit, "deflator_filters": deflator_filters,
        "allow_partial": allow_partial,
    }
    provenance = {
        "operation": "deflate",
        "computed_at": _now(),
        "tool": f"destatis-cli {__version__}",
        "derived_columns": {
            "real_value": {
                "label": real_label,
                "base_year": base_year,
                "base_value": base_value,
                "deflator_table": deflator.table_code,
                "deflator_measure": deflator.measure_code,
                "deflator_unit": deflator.unit,
                "deflator_path": str(deflator_path),
            }
        },
        "inputs": {
            "target": _input_record(target, filters),
            "deflator": _input_record(deflator, deflator_filters),
        },
        "license": LICENSE,
    }
    if allow_partial:
        provenance["overrides"] = ["--allow-partial"]
    if notes:
        provenance["notes"] = notes
    if warnings:
        provenance["warnings"] = warnings

    out = out or _default_out("real", [target.table_code], params)
    _write_output(result, out, provenance)

    summary = {
        "operation": "deflate",
        "rows": result.height,
        "real_label": real_label,
        "base_year": base_year,
        "deflator": {
            "table": deflator.table_code,
            "measure": deflator.measure_code,
            "unit": deflator.unit,
            "base_value": base_value,
        },
        "null_counts": {
            "real_value": result.get_column("real_value").null_count(),
            "nominal_missing": nominal_missing,
            "deflator_missing": deflator_missing,
        },
    }
    if warnings:
        summary["warnings"] = warnings
    if notes:
        summary["notes"] = notes
    return CombineResult(
        summary=_finish_summary(summary, result, out, provenance, preview), output_file=out
    )


def index_table(
    target_path: Path,
    *,
    base_year: int,
    measure: str | None = None,
    unit: str | None = None,
    filters: dict[str, str] | None = None,
    out: Path | None = None,
    preview: int = PREVIEW_ROWS_DEFAULT,
) -> CombineResult:
    """Index each series (region and remaining dimensions) to base year = 100.

    For data below annual frequency the base is the mean of the base year, as in the CPI.
    """
    target = _prepare_side(
        target_path, side="target", measure=measure, unit=unit, filters=filters, resolve_dims=False
    )
    df = target.df
    group_cols = (["region_code"] if target.has_region else []) + list(target.dims)
    dummy = not group_cols
    if dummy:
        group_cols = ["_group"]
        df = df.with_columns(pl.lit(1).alias("_group"))

    # Otherwise duplicates would be averaged into the base.
    _check_unique_key(df, [*group_cols, "time_start"], "target")

    groups = df.select(group_cols).unique()
    base_rows = df.filter(pl.col("year") == base_year)
    year_min, year_max = df.get_column("year").min(), df.get_column("year").max()

    missing_groups = groups.join(base_rows.select(group_cols).unique(), on=group_cols, how="anti", nulls_equal=True)
    if missing_groups.height:
        detail = "all series" if dummy else f"{missing_groups.height} series, e.g. {missing_groups.head(10).to_dicts()}"
        raise CombineError(
            f"Base year {base_year} is missing in the data ({detail}; data: {year_min}–{year_max}).",
            kind="base_year",
            hint="Extend the period with --startyear or choose an existing base year.",
        )

    expected_periods = _PERIODS_PER_YEAR.get(target.freq)
    stats = base_rows.group_by(group_cols).agg(
        pl.len().alias("_count"),
        pl.col("value").null_count().alias("_nulls"),
        pl.col("value").mean().alias("_base"),
    )
    incomplete = (
        pl.lit(False) if expected_periods is None else pl.col("_count") != expected_periods
    )
    bad = stats.filter(
        (pl.col("_nulls") > 0)
        | pl.col("_base").is_null()
        | (pl.col("_base") == 0)
        | pl.col("_base").is_nan()
        | pl.col("_base").is_infinite()
        | incomplete
    )
    if bad.height:
        raise CombineError(
            f"Base year {base_year}: {bad.height} series have a missing, zero or incomplete base "
            f"value (expected {expected_periods} period(s) with freq {target.freq}). Affected: "
            f"{bad.select(*group_cols, '_base', '_nulls', '_count').head(10).to_dicts()}",
            kind="base_year",
            hint="Choose another, fully covered base year, or select the series you need with "
            "--filter DIM=CODE (it includes codes; to exclude single series, filter in polars first).",
        )

    index_unit = f"{base_year}=100"
    result = (
        df.join(stats.select(*group_cols, "_base"), on=group_cols, how="left", nulls_equal=True)
        .with_columns((pl.col("value") / pl.col("_base") * 100).alias("index_value"))
        .drop("_base", *(["_group"] if dummy else []))
        .sort([c for c in ("region_code", *target.dims, "time_start") if c in target.df.columns])
    )

    params = {
        "target": str(target_path), "base_year": base_year,
        "measure": target.measure_code, "unit": target.unit, "filters": filters,
    }
    provenance = {
        "operation": "index",
        "computed_at": _now(),
        "tool": f"destatis-cli {__version__}",
        "derived_columns": {
            "index_value": {
                "unit": index_unit,
                "base_year": base_year,
                "grouped_by": [] if dummy else group_cols,
                "base": "mean of the base year" if target.freq != "A" else "value of the base year",
            }
        },
        "inputs": {"target": _input_record(target, filters)},
        "license": LICENSE,
    }

    out = out or _default_out("index", [target.table_code], params)
    _write_output(result, out, provenance)

    summary = {
        "operation": "index",
        "rows": result.height,
        "index_unit": index_unit,
        "base_year": base_year,
        "series": groups.height if not dummy else 1,
        "grouped_by": [] if dummy else group_cols,
        "null_counts": {"index_value": result.get_column("index_value").null_count()},
    }
    return CombineResult(
        summary=_finish_summary(summary, result, out, provenance, preview), output_file=out
    )

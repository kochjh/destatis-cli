"""Parser for ffcsv, the flat-file CSV format of GENESIS.

Returns a long table with one row per value:

    source, table_code, region_code, region_label,
    time_start, freq, year, time_label,
    <DIM_CODE>, <DIM_CODE>_label, ...,
    measure_code, measure_label, value, unit, flag

Anything unexpected raises an FfcsvError instead of being repaired silently.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import polars as pl

from destatis_cli import TOTAL_CODE

# Official symbols in place of a number: "-" nothing, "..." published later,
# "." unknown or secret, "/" not reliable enough, "x" not applicable.
VALUE_MARKERS = ("-", "...", ".", "/", "x")

MONTH_VARIABLE = "MONAT"
QUARTER_VARIABLE = "QUARTG"
HALFYEAR_VARIABLE = "HALBJA"
PERIOD_VARIABLES = (MONTH_VARIABLE, QUARTER_VARIABLE, HALFYEAR_VARIABLE)

# GEO* variables come from the census and regional statistics portals.
REGION_VARIABLES = (
    "DINSG", "DLAND", "REGBEZ", "KREISE", "GEMEIN",
    "GEODL", "GEOBL", "GEORB", "GEOLK", "GEOGM", "GEOVB",
)

_ZIP_MEMBER_RE = re.compile(r"^(?P<code>.+?)_\d+_(?P<lang>[a-z]{2})_flat\.csv$")
_DIM_COL_RE = re.compile(r"^(\d+)_variable_code$")
# Attribute codes that look like periods or regional keys (AGS) of an unknown variable.
_PERIODISH_ATTR_RE = r"^(?:MONAT|QUART|HALBJ|WOCHE|KW)\d+$"
_AGS_ATTR_RE = r"^(?:\d{2}|\d{5}|\d{8})$"

_FIXED_COLUMNS = (
    "statistics_code",
    "statistics_label",
    "time_code",
    "time_label",
    "time",
    "value",
    "value_unit",
    "value_variable_code",
    "value_variable_label",
)


class FfcsvError(ValueError):
    """Unexpected structure or content in an ffcsv file."""


class DuplicateKeyError(FfcsvError):
    """Several rows share the same full key."""

    def __init__(self, message: str, duplicates: pl.DataFrame):
        super().__init__(message)
        self.duplicates = duplicates


@dataclass(frozen=True)
class ParsedTable:
    df: pl.DataFrame
    table_code: str | None
    statistics_code: str
    statistics_label: str
    language: str
    freq: str
    region_variable: str | None
    region_variable_label: str | None
    dimension_codes: tuple[str, ...]
    dimension_labels: dict[str, str]
    n_duplicate_key_rows: int
    # Dimension -> measures that are not broken down by it (its column is null there)
    ungrouped_measures: dict[str, list[str]] = field(default_factory=dict)
    # Groups of dimensions that are levels of one hierarchy (each row sets exactly one)
    hierarchy_levels: list[list[str]] = field(default_factory=list)


def parse_ffcsv(
    source: bytes | str | Path,
    *,
    language: str | None = None,
    table_code: str | None = None,
    source_name: str = "destatis",
    on_duplicate: Literal["error", "keep"] = "error",
) -> ParsedTable:
    """Parse an ffcsv response (ZIP bytes) or file (ZIP or CSV).

    ``language`` decides the decimal separator. Both ``language`` and
    ``table_code`` are taken from the file name inside the ZIP if possible.
    With ``on_duplicate="keep"``, rows with the same key are kept and counted.
    """
    raw, table_code, language = _load_bytes(source, table_code, language)
    if language is None:
        language = "de"

    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]
    try:
        # ffcsv does not quote fields, so labels may contain quotation marks.
        df = pl.read_csv(raw, separator=";", infer_schema_length=0, quote_char=None)
    except pl.exceptions.PolarsError as exc:
        raise FfcsvError(f"ffcsv: cannot read the CSV: {exc}") from exc

    missing = [c for c in _FIXED_COLUMNS if c not in df.columns]
    if missing:
        raise FfcsvError(f"ffcsv: expected columns are missing: {missing} (header: {df.columns[:6]}…)")

    statistics_code = _single_value(df, "statistics_code")
    statistics_label = _single_value(df, "statistics_label")
    time_code = _single_value(df, "time_code")

    variables = _collect_variables(df)
    period_vars = [v for v in variables if v[1] in PERIOD_VARIABLES]
    if len(period_vars) > 1:
        raise FfcsvError(
            f"ffcsv: several period variables ({[v[1] for v in period_vars]}), unknown layout"
        )

    time_start, year, freq, time_label = _time_expressions(time_code, period_vars)

    region = next((v for v in variables if v[1] in REGION_VARIABLES), None)
    hierarchy = _hierarchy_blocks(variables)
    for v in [*period_vars, *([region] if region else [])]:
        if v[0] in hierarchy:
            raise FfcsvError(
                f"ffcsv: {v[1]} shares block {v[0]} with {hierarchy[v[0]]}, unknown layout"
            )
    dims = [v for v in variables if v is not region and v not in period_vars]
    _guard_unrecognized_dimensions(df, dims, region)

    value, flag = _value_expressions(language)

    no_region = pl.lit(None, dtype=pl.String)
    columns: list[pl.Expr] = [
        pl.lit(source_name).alias("source"),
        pl.lit(table_code, dtype=pl.String).alias("table_code"),
        (_code_expr(region[0], region[1]) if region else no_region).alias("region_code"),
        (_label_expr(region[0], region[1]) if region else no_region).alias("region_label"),
        time_start.alias("time_start"),
        pl.lit(freq).alias("freq"),
        year.alias("year"),
        time_label.alias("time_label"),
    ]
    for idx, var_code, _ in dims:
        columns.append(_code_expr(idx, var_code).alias(var_code))
        columns.append(_label_expr(idx, var_code).alias(f"{var_code}_label"))
    columns += [
        pl.col("value_variable_code").alias("measure_code"),
        pl.col("value_variable_label").alias("measure_label"),
        value.alias("value"),
        pl.col("value_unit").alias("unit"),
        flag.alias("flag"),
    ]

    try:
        out = df.select([*columns, pl.col("value").str.strip_chars().alias("_value_raw")])
    except pl.exceptions.PolarsError as exc:
        raise FfcsvError(
            f"ffcsv: normalization failed, possibly unexpected time or period values: {exc}"
        ) from exc

    bad = (
        out.filter(pl.col("flag").is_null() & pl.col("value").is_null())
        .get_column("_value_raw")
        .unique()
    )
    if len(bad):
        raise FfcsvError(
            f"ffcsv: values that are neither a number nor a known symbol "
            f"{list(VALUE_MARKERS)}: {bad.head(10).to_list()}"
        )
    out = out.drop("_value_raw")

    if out.get_column("time_start").null_count():
        raise FfcsvError(
            "ffcsv: cannot derive time_start for all rows "
            "(expected period codes MONATnn, QUARTn or HALBJHn)"
        )

    key = ["time_start", "region_code", *[v[1] for v in dims], "measure_code", "unit"]
    if region is None:
        key.remove("region_code")
    dup_mask = pl.struct(key).is_duplicated()
    duplicates = out.filter(dup_mask)
    if duplicates.height and on_duplicate == "error":
        raise DuplicateKeyError(
            f"ffcsv: {duplicates.height} rows share the same key {key}. ffcsv cannot tell these "
            "measures apart (known case: CPI change rates in 61111-*).",
            duplicates.sort(key).head(10),
        )

    ungrouped_measures = {}
    for idx, var_code, _ in [*dims, *([region] if region else [])]:
        if idx in hierarchy:
            continue
        absent = df.filter(~_has_variable(idx, var_code)).get_column("value_variable_code")
        if len(absent):
            ungrouped_measures[var_code] = absent.unique().sort().to_list()

    return ParsedTable(
        df=out,
        table_code=table_code,
        statistics_code=statistics_code,
        statistics_label=statistics_label,
        language=language,
        freq=freq,
        region_variable=region[1] if region else None,
        region_variable_label=region[2] if region else None,
        dimension_codes=tuple(v[1] for v in dims),
        dimension_labels={v[1]: v[2] for v in dims},
        n_duplicate_key_rows=duplicates.height,
        ungrouped_measures=ungrouped_measures,
        hierarchy_levels=list(hierarchy.values()),
    )


def _has_variable(idx: int, var_code: str) -> pl.Expr:
    return (pl.col(f"{idx}_variable_code") == var_code).fill_null(False)


def _code_expr(idx: int, var_code: str) -> pl.Expr:
    """Attribute code; null (not _TOTAL) in rows that do not use the variable."""
    code = pl.col(f"{idx}_variable_attribute_code").fill_null("").replace("", TOTAL_CODE)
    return pl.when(_has_variable(idx, var_code)).then(code)


def _label_expr(idx: int, var_code: str) -> pl.Expr:
    return pl.when(_has_variable(idx, var_code)).then(pl.col(f"{idx}_variable_attribute_label"))


def _load_bytes(
    source: bytes | str | Path, table_code: str | None, language: str | None
) -> tuple[bytes, str | None, str | None]:
    if isinstance(source, (str, Path)):
        raw = Path(source).read_bytes()
    else:
        raw = source

    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                names = zf.namelist()
                if len(names) != 1:
                    raise FfcsvError(f"ffcsv: expected exactly 1 file in the ZIP, found {names}")
                member = names[0]
                raw = zf.read(member)
        except zipfile.BadZipFile as exc:
            raise FfcsvError(f"ffcsv: cannot read the ZIP: {exc}") from exc
        if m := _ZIP_MEMBER_RE.match(member):
            table_code = table_code or m["code"]
            # The API silently returns German for an unsupported language.
            if language is not None and language != m["lang"]:
                raise FfcsvError(
                    f"ffcsv: requested language={language!r}, but the API returned "
                    f"{m['lang']!r} ({member}). Only de and en are supported."
                )
            language = m["lang"]
    return raw, table_code, language


def _single_value(df: pl.DataFrame, column: str) -> str:
    values = df.get_column(column).unique()
    if len(values) != 1:
        raise FfcsvError(
            f"ffcsv: column {column!r} should be constant but contains {values.head(5).to_list()}"
        )
    return values[0]


def _collect_variables(df: pl.DataFrame) -> list[tuple[int, str, str]]:
    """Return (block index, variable code, variable label) for each variable.

    A block normally holds one variable. In tables with nested classifications
    (e.g. 61111-0004) it holds one per level, and each row uses one of them.
    """
    indices = sorted(int(m[1]) for c in df.columns if (m := _DIM_COL_RE.match(c)))
    if not indices:
        raise FfcsvError("ffcsv: no *_variable_code columns found")
    variables = []
    for idx in indices:
        for suffix in ("variable_label", "variable_attribute_code", "variable_attribute_label"):
            if f"{idx}_{suffix}" not in df.columns:
                raise FfcsvError(f"ffcsv: column {idx}_{suffix} is missing")
        pairs = (
            df.select(pl.col(f"{idx}_variable_code").alias("code"), pl.col(f"{idx}_variable_label").alias("label"))
            .filter(pl.col("code").is_not_null() & (pl.col("code") != ""))
            .unique(maintain_order=True)
        )
        if pairs.get_column("code").is_duplicated().any():
            raise FfcsvError(
                f"ffcsv: variable in block {idx} has inconsistent labels: {pairs.head(5).rows()}"
            )
        if not pairs.height:
            raise FfcsvError(f"ffcsv: block {idx} contains no variable")
        variables += [(idx, code, label) for code, label in sorted(pairs.rows())]
    codes = [v[1] for v in variables]
    if repeated := sorted({c for c in codes if codes.count(c) > 1}):
        raise FfcsvError(f"ffcsv: variable(s) {repeated} appear in several blocks, unknown layout")
    return variables


def _hierarchy_blocks(variables: list[tuple[int, str, str]]) -> dict[int, list[str]]:
    by_block: dict[int, list[str]] = {}
    for idx, code, _ in variables:
        by_block.setdefault(idx, []).append(code)
    return {idx: codes for idx, codes in by_block.items() if len(codes) > 1}


def _guard_unrecognized_dimensions(
    df: pl.DataFrame,
    dims: list[tuple[int, str, str]],
    region: tuple[int, str, str] | None,
) -> None:
    """Raise if a dimension looks like an unknown period or region variable.

    Otherwise freq/time_start would be wrong or region_code would stay empty.
    """
    for idx, var_code, _ in dims:
        attrs = df.filter(_has_variable(idx, var_code)).get_column(f"{idx}_variable_attribute_code")
        non_empty = attrs.filter(attrs.is_not_null() & (attrs != ""))
        if not len(non_empty):
            continue
        if non_empty.str.contains(_PERIODISH_ATTR_RE).any():
            raise FfcsvError(
                f"ffcsv: variable {var_code!r} looks like a period "
                f"(e.g. {non_empty.head(3).to_list()}) but is not a known period variable "
                f"{list(PERIOD_VARIABLES)}"
            )
        if region is None and non_empty.str.contains(_AGS_ATTR_RE).all():
            raise FfcsvError(
                f"ffcsv: variable {var_code!r} looks like regional keys "
                f"(e.g. {non_empty.head(3).to_list()}) but is not a known region variable "
                f"{list(REGION_VARIABLES)}"
            )


def _time_expressions(
    time_code: str, period_vars: list[tuple[int, str, str]]
) -> tuple[pl.Expr, pl.Expr, str, pl.Expr]:
    """Return expressions for time_start, year and time_label plus the frequency."""
    if time_code == "JAHR":
        year = pl.col("time").cast(pl.Int32)
        if not period_vars:
            return pl.date(year, 1, 1), year, "A", pl.col("time")
        idx, var_code, _ = period_vars[0]
        attr = pl.col(f"{idx}_variable_attribute_code")
        label = pl.format("{} {}", pl.col(f"{idx}_variable_attribute_label"), pl.col("time"))
        if var_code == MONTH_VARIABLE:
            month = attr.str.extract(r"^MONAT(\d{2})$", 1).cast(pl.Int8)
            return pl.date(year, month, 1), year, "M", label
        if var_code == QUARTER_VARIABLE:
            quarter = attr.str.extract(r"^QUART(\d)$", 1).cast(pl.Int8)
            return pl.date(year, (quarter - 1) * 3 + 1, 1), year, "Q", label
        halfyear = attr.str.extract(r"^HALBJH(\d)$", 1).cast(pl.Int8)
        return pl.date(year, (halfyear - 1) * 6 + 1, 1), year, "H", label

    if time_code == "STAG":
        if period_vars:
            raise FfcsvError("ffcsv: reporting date combined with a period variable, unknown layout")
        time_start = pl.col("time").str.strptime(pl.Date, "%Y-%m-%d", strict=True)
        return time_start, time_start.dt.year(), "A", pl.col("time")

    raise FfcsvError(
        f"ffcsv: time_code {time_code!r} is not supported (known: JAHR, STAG)"
    )


def _value_expressions(language: str) -> tuple[pl.Expr, pl.Expr]:
    raw = pl.col("value").str.strip_chars()
    flag = pl.when(raw.is_in(VALUE_MARKERS)).then(raw).otherwise(None)
    number = raw.str.replace_all(",", ".") if language == "de" else raw
    value = (
        pl.when(flag.is_null())
        .then(number.cast(pl.Float64, strict=False))
        .otherwise(None)
    )
    return value, flag

"""Download a table, write it to a file and summarize it (``fetch``)."""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from destatis_cli import TOTAL_CODE, __version__
from destatis_cli.client import (
    LICENSE,
    GenesisClient,
    GenesisError,
    TransientError,
    UnavailableError,
    clean_text,
)

if TYPE_CHECKING:
    import polars as pl

    from destatis_cli.ffcsv import ParsedTable


class OutputFormat(str, Enum):
    parquet = "parquet"
    csv = "csv"
    ndjson = "ndjson"
    json = "json"


DEFAULT_OUTPUT_DIR = Path("genesis-data")
PREVIEW_ROWS_DEFAULT = 8

# Parquet metadata key. Existing files depend on it, do not rename.
PROVENANCE_KEY = "destatis_cli_provenance"


def params_digest(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:8]


def write_parquet_with_provenance(df: pl.DataFrame, path: Path, provenance: dict) -> None:
    df.write_parquet(path, metadata={PROVENANCE_KEY: json.dumps(provenance, default=str)})


def validate_slices(classify: dict[str, str], regionalkey: str | None) -> None:
    """Check the selections before sending them: the API silently ignores unknown
    keys, including our own ``_TOTAL``, and returns everything."""
    if len(classify) > 5:
        raise ValueError("classify: at most 5 selections are possible")
    selections = [(f"--classify {var}", keys) for var, keys in classify.items()]
    if regionalkey:
        selections.append(("--regionalkey", regionalkey))
    for option, keys in selections:
        if TOTAL_CODE in _split_keys(keys):
            raise ValueError(
                f"{option}: {TOTAL_CODE} is the CLI's own code for totals, not an API key. Fetch "
                f"without this selection and filter to {TOTAL_CODE} locally, e.g. with "
                f"--left-filter/--filter VAR={TOTAL_CODE}."
            )


def _split_keys(keys: str) -> list[str]:
    return [k.strip() for k in keys.split(",") if k.strip()]


def _classify_scope_warnings(df: pl.DataFrame, classify: dict[str, str]) -> list[str]:
    """Compare the requested with the returned attributes (the API may ignore a selection)."""
    warnings = []
    for var, keys in sorted(classify.items()):
        patterns = _split_keys(keys)
        if var not in df.columns:
            warnings.append(
                f"--classify {var}={keys}: {var} does not appear in the result. The selection was "
                "not applied or the variable does not belong to this table "
                "(check the codes with `destatis metadata`)."
            )
            continue
        returned = df.get_column(var).unique().drop_nulls().to_list()
        # The API always returns the total row as well.
        unexpected = sorted(
            code for code in returned
            if code != TOTAL_CODE and not any(fnmatch.fnmatchcase(code, pattern) for pattern in patterns)
        )
        if unexpected:
            shown = ", ".join(unexpected[:10]) + (" …" if len(unexpected) > 10 else "")
            warnings.append(
                f"--classify {var}={keys}: the result contains {len(unexpected)} attribute(s) that "
                f"were not requested ({shown}). Filter to the {var} codes you need before "
                "doing any calculations."
            )
    return warnings


# Values that exist but are unknown or secret, unlike "-" (nothing) and "..." (not yet published).
WITHHELD_FLAGS = (".", "/", "x")
# Share of withheld periods from which an attribute is reported.
WITHHELD_SHARE_WARN = 0.25


def _withheld_categories(df: pl.DataFrame, dims: list[str]) -> list[dict]:
    """Find attributes with many withheld values; sums over them miss real amounts."""
    import polars as pl

    records: list[dict] = []
    for dim in dims:
        if df.get_column(dim).drop_nulls().n_unique() < 2:
            continue
        stats = (
            df.filter(pl.col(dim).is_not_null() & (pl.col("flag").fill_null("") != "..."))
            .group_by(dim, "measure_code")
            .agg(
                pl.len().alias("rows"),
                pl.col("flag").is_in(WITHHELD_FLAGS).sum().alias("withheld"),
            )
            .filter((pl.col("withheld") > 0) & (pl.col("withheld") >= WITHHELD_SHARE_WARN * pl.col("rows")))
            .sort(dim, "measure_code")
        )
        records += [
            {"dimension": dim, "code": code, "measure": measure, "withheld": withheld, "rows": rows}
            for code, measure, rows, withheld in stats.iter_rows()
        ]
    return records


def _withheld_warnings(records: list[dict]) -> list[str]:
    warnings = []
    for dim in dict.fromkeys(r["dimension"] for r in records):
        codes = list(dict.fromkeys(r["code"] for r in records if r["dimension"] == dim))
        shown = ", ".join(codes[:12]) + (f" … (+{len(codes) - 12})" if len(codes) > 12 else "")
        warnings.append(
            f"{dim}: {len(codes)} attribute(s) with many withheld or unknown values "
            f"(flags {', '.join(WITHHELD_FLAGS)}): {shown}. Sums over {dim} are incomplete there "
            f"and do not add up to {TOTAL_CODE}; a missing value is not 0. "
            "Details per measure: summary.withheld."
        )
    return warnings


@dataclass(frozen=True)
class FetchResult:
    summary: dict
    output_file: Path


def fetch_table(
    client: GenesisClient,
    name: str,
    *,
    startyear: int | None = None,
    endyear: int | None = None,
    language: str = "de",
    area: str = "all",
    regionalvariable: str | None = None,
    regionalkey: str | None = None,
    classify: dict[str, str] | None = None,
    timeslices: int | None = None,
    output_format: OutputFormat | str = OutputFormat.parquet,
    out: Path | None = None,
    preview: int = PREVIEW_ROWS_DEFAULT,
    on_duplicate: Literal["error", "keep"] = "error",
    source_name: str = "destatis",
) -> FetchResult:
    from destatis_cli.ffcsv import parse_ffcsv

    output_format = OutputFormat(output_format)
    classify = classify or {}
    validate_slices(classify, regionalkey)
    if regionalkey and not regionalvariable:
        raise ValueError("regionalkey needs regionalvariable")
    # Sorted, so that the order of the options does not change the default path.
    classify_params = {}
    for i, var in enumerate(sorted(classify), 1):
        classify_params[f"classifyingvariable{i}"] = var
        classify_params[f"classifyingkey{i}"] = classify[var]
    query = {
        "name": name,
        "area": area,
        "format": "ffcsv",
        "startyear": startyear,
        "endyear": endyear,
        "regionalvariable": regionalvariable,
        "regionalkey": regionalkey,
        "timeslices": timeslices,
        **classify_params,
        "language": language,
    }
    try:
        raw = client.request("data", "tablefile", **query)
    except TransientError as exc:
        if "Datenquader" in str(exc) and _has_no_time_coverage(client, name, area, language):
            raise UnavailableError(
                f"{name}: no data available at the moment, metadata shows no time coverage "
                f"(API: {str(exc).splitlines()[-1]})",
                hint="The data is probably being revised, which can take more than an hour. Do not "
                "retry every minute: tell the user, try again later or look for an alternative "
                "table (catalog/find/tables).",
            ) from exc
        raise
    parsed = parse_ffcsv(
        raw, language=language, table_code=name, source_name=source_name, on_duplicate=on_duplicate
    )

    title, copyright_, updated = _table_info(
        client, name, area, language, fallback=parsed.statistics_label
    )
    retrieved_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    provenance = {
        "source": source_name,
        "base_url": client.base_url,
        "table": name,
        "title": title,
        "query": {k: v for k, v in query.items() if v is not None},
        "retrieved_at": retrieved_at,
        "metadata_updated": updated,
        "license": LICENSE,
        "copyright": copyright_,
        "tool": f"destatis-cli {__version__}",
    }
    if parsed.n_duplicate_key_rows:
        provenance["notes"] = [
            f"computed with on_duplicate=keep: {parsed.n_duplicate_key_rows} rows share a full key "
            "(in ffcsv indistinguishable measures)"
        ]

    for var, measures in parsed.ungrouped_measures.items():
        provenance.setdefault("notes", []).append(
            f"measures {', '.join(measures)} are not broken down by {var}: {var} is null in "
            f"those rows (not {TOTAL_CODE}) — select them by measure_code (helpers: --*-measure), not with a {var} filter"
        )

    for levels in parsed.hierarchy_levels:
        provenance.setdefault("notes", []).append(
            f"{', '.join(levels)} are levels of ONE hierarchy: each row sets exactly one of them "
            "(the others are null) — pick one level, never sum across levels"
        )

    warnings = _classify_scope_warnings(parsed.df, classify)
    withheld = _withheld_categories(
        parsed.df, [*(["region_code"] if parsed.region_variable else []), *parsed.dimension_codes]
    )
    warnings += _withheld_warnings(withheld)
    if warnings:
        provenance.setdefault("notes", []).extend(warnings)

    output_file = out or _default_path(source_name, name, query, output_format)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    _write(parsed.df, output_file, output_format, provenance)

    summary = _build_summary(parsed, title, provenance, output_file, preview)
    if warnings:
        summary["warnings"] = warnings
    if withheld:
        summary["withheld"] = withheld
    return FetchResult(summary=summary, output_file=output_file)


def _has_no_time_coverage(client: GenesisClient, name: str, area: str, language: str) -> bool:
    try:
        payload = client.request_json("metadata", "table", name=name, area=area, language=language)
    except GenesisError:
        return False
    # Only an explicitly empty range counts; a missing block says nothing.
    time = (payload.get("Object") or {}).get("Time")
    return isinstance(time, dict) and "From" in time and not (time.get("From") or time.get("To"))


def _table_info(
    client: GenesisClient, name: str, area: str, language: str, *, fallback: str
) -> tuple[str, str | None, str | None]:
    """Return title, copyright and update date; metadata errors are not fatal."""
    try:
        payload = client.request_json("metadata", "table", name=name, area=area, language=language)
    except GenesisError:
        return fallback, None, None
    obj = payload.get("Object") or {}
    title = clean_text(str(obj.get("Content", ""))) or fallback
    updated = clean_text(str(obj.get("Updated", ""))) or None
    return title, payload.get("Copyright"), updated


def _default_path(source_name: str, name: str, query: dict, output_format: OutputFormat) -> Path:
    return DEFAULT_OUTPUT_DIR / f"{source_name}_{name}_{params_digest(query)}.{output_format.value}"


def _write(df: pl.DataFrame, path: Path, output_format: OutputFormat, provenance: dict) -> None:
    if output_format is OutputFormat.parquet:
        write_parquet_with_provenance(df, path, provenance)
    elif output_format is OutputFormat.csv:
        df.write_csv(path)
    elif output_format is OutputFormat.ndjson:
        df.write_ndjson(path)
    else:
        df.write_json(path)


def _build_summary(
    parsed: ParsedTable, title: str, provenance: dict, output_file: Path, preview: int
) -> dict:
    df = parsed.df
    years = df.get_column("year")
    time_range = f"{years.min()}–{years.max()}" if df.height else None

    dimensions = [
        {
            "code": code,
            "label": parsed.dimension_labels.get(code),
            "values": df.get_column(code).drop_nulls().n_unique(),
        }
        for code in parsed.dimension_codes
    ]
    if parsed.region_variable:
        dimensions.insert(
            0,
            {
                "code": "region_code",
                "label": parsed.region_variable_label or parsed.region_variable,
                "values": df.get_column("region_code").n_unique(),
            },
        )

    measures = (
        df.select("measure_code", "measure_label", "unit")
        .unique(maintain_order=True)
        .rename({"measure_code": "code", "measure_label": "label"})
        .to_dicts()
    )

    summary = {
        "source": provenance["source"],
        "table": parsed.table_code,
        "title": title,
        "rows": df.height,
        "time_range": time_range,
        "freq": parsed.freq,
        "retrieved_at": provenance["retrieved_at"],
        "dimensions": dimensions,
        "measures": measures,
        "flags_present": sorted(df.get_column("flag").drop_nulls().unique().to_list()),
        "null_count": df.get_column("value").null_count(),
        "license": LICENSE,
        "output_file": str(output_file),
        "provenance": provenance,
    }
    if parsed.n_duplicate_key_rows:
        summary["duplicate_key_rows"] = parsed.n_duplicate_key_rows
    if parsed.ungrouped_measures:
        summary["ungrouped_measures"] = parsed.ungrouped_measures
    if parsed.hierarchy_levels:
        summary["hierarchy_levels"] = parsed.hierarchy_levels
    if preview > 0:
        summary["preview"] = json.loads(df.head(preview).write_json())
    return summary

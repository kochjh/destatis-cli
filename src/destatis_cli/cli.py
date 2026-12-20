"""Command-line interface.

stdout carries a compact JSON summary and stderr a JSON error; data goes to files.
Modules that need polars are imported inside the commands to keep ``--help`` fast.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer

from destatis_cli import __version__
from destatis_cli.catalog import catalog_entries, catalog_overview
from destatis_cli.client import DESTATIS_BASE_URL, GenesisClient, GenesisError
from destatis_cli.discovery import find_objects, list_tables, table_metadata
from destatis_cli.fetch import PREVIEW_ROWS_DEFAULT, OutputFormat, fetch_table, validate_slices

app = typer.Typer(help="agent-native CLI for German official statistics (GENESIS)")


class Area(str, Enum):
    free = "free"
    all = "all"
    user = "user"


class Language(str, Enum):
    de = "de"
    en = "en"


class FindCategory(str, Enum):
    all = "all"
    tables = "tables"
    statistics = "statistics"
    variables = "variables"
    cubes = "cubes"


BaseUrlOption = Annotated[
    str,
    typer.Option(envvar="GENESIS_BASE_URL", help="Base URL of the GENESIS API"),
]
AreaOption = Annotated[Area, typer.Option(help="GENESIS object area")]
LanguageOption = Annotated[Language, typer.Option(help="Language of the labels")]


@contextmanager
def _api_errors():
    """Report a GenesisError as JSON on stderr and exit with its code."""
    try:
        yield
    except GenesisError as exc:
        _fail(exc.kind, str(exc), exc.exit_code, hint=exc.hint)


def _emit(result: dict) -> None:
    typer.echo(json.dumps(result, ensure_ascii=False, default=str))


@app.callback()
def main() -> None:
    """agent-native CLI for German official statistics (GENESIS)."""


@app.command()
def version() -> None:
    """Print the tool version."""
    typer.echo(__version__)


def _parse_kv(values: list[str] | None, example: str = "ENRG07=ENR-SOLAR") -> dict[str, str]:
    """Parse repeated ``VAR=KEY`` options."""
    parsed: dict[str, str] = {}
    for item in values or []:
        var, sep, key = item.partition("=")
        var, key = var.strip(), key.strip()
        if not sep or not var or not key:
            raise typer.BadParameter(f"expected VAR=KEY (e.g. {example}), got {item!r}")
        if var in parsed:
            raise typer.BadParameter(f"variable {var!r} given more than once")
        parsed[var] = key
    return parsed


@app.command()
def fetch(
    table: Annotated[str, typer.Argument(help="Table code, e.g. 43312-0001")],
    startyear: Annotated[int | None, typer.Option(help="First year (without it: only the latest period!)")] = None,
    endyear: Annotated[int | None, typer.Option(help="Last year")] = None,
    language: Annotated[Language, typer.Option(help="Language of the labels")] = Language.de,
    area: AreaOption = Area.all,
    regionalvariable: Annotated[str | None, typer.Option(help="Regional variable to slice by (e.g. DLAND, KREISE)")] = None,
    regionalkey: Annotated[str | None, typer.Option(help="Regional keys, comma-separated, * as wildcard (needs --regionalvariable)")] = None,
    classify: Annotated[list[str] | None, typer.Option("--classify", help="Select attributes VAR=KEY, repeatable (max. 5); KEY comma-separated, * as wildcard")] = None,
    timeslices: Annotated[int | None, typer.Option(help="Only the latest N periods")] = None,
    format: Annotated[OutputFormat, typer.Option(help="File format")] = OutputFormat.parquet,
    out: Annotated[Path | None, typer.Option(help="Output path (default: deterministic name in ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview rows in the summary (0 = none)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="No preview in the summary (same as --preview 0)")] = False,
    keep_duplicates: Annotated[bool, typer.Option("--keep-duplicates", help="Keep rows with duplicate keys instead of failing (recorded in the provenance)")] = False,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Download a table, normalize it and write it to a file.

    Prints a JSON summary with provenance and the file path. Always downloads
    live and overwrites the file. If a table is too large (exit code 6), narrow it
    with --startyear/--endyear, --regionalkey, --classify or --timeslices.
    """
    from destatis_cli.ffcsv import DuplicateKeyError, FfcsvError

    classify_map = _parse_kv(classify)
    if regionalkey and not regionalvariable:
        raise typer.BadParameter("--regionalkey needs --regionalvariable")
    try:
        validate_slices(classify_map, regionalkey)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    client = GenesisClient.from_env(base_url=base_url)
    with _api_errors():
        try:
            result = fetch_table(
                client,
                table,
                startyear=startyear,
                endyear=endyear,
                language=language.value,
                area=area.value,
                regionalvariable=regionalvariable,
                regionalkey=regionalkey,
                classify=classify_map,
                timeslices=timeslices,
                output_format=format,
                out=out,
                preview=0 if no_preview else preview,
                on_duplicate="keep" if keep_duplicates else "error",
            )
        except DuplicateKeyError as exc:
            _fail(
                "duplicate_key",
                str(exc),
                1,
                hint="Set --keep-duplicates to accept the duplicates deliberately.",
            )
        except FfcsvError as exc:
            _fail(
                "parse_error",
                str(exc),
                1,
                hint="Unknown table layout. This is a bug in the CLI, please report the table code: "
                "https://github.com/kochjh/destatis-cli/issues",
            )

    _emit(result.summary)


class Agg(str, Enum):
    sum = "sum"


@contextmanager
def _combine_errors():
    """Report a CombineError as JSON on stderr and exit with its code."""
    from destatis_cli.combine import CombineError

    try:
        yield
    except CombineError as exc:
        _fail(exc.kind, str(exc), exc.exit_code, hint=exc.hint)


@app.command()
def join(
    left: Annotated[Path, typer.Argument(help="Left Parquet file (from `destatis fetch`)")],
    right: Annotated[Path, typer.Argument(help="Right Parquet file (from `destatis fetch`)")],
    left_measure: Annotated[str | None, typer.Option(help="Measure code on the left (needed if there are several)")] = None,
    right_measure: Annotated[str | None, typer.Option(help="Measure code on the right")] = None,
    left_unit: Annotated[str | None, typer.Option(help="Unit on the left (needed if a measure has several, e.g. CPI PREIS1)")] = None,
    right_unit: Annotated[str | None, typer.Option(help="Unit on the right")] = None,
    left_filter: Annotated[list[str] | None, typer.Option("--left-filter", help="Filter a left dimension: DIM=CODE[,CODE…], repeatable")] = None,
    right_filter: Annotated[list[str] | None, typer.Option("--right-filter", help="Filter a right dimension: DIM=CODE[,CODE…], repeatable")] = None,
    left_agg: Annotated[Agg | None, typer.Option(help="Aggregate the remaining left dimensions (recorded in the provenance)")] = None,
    right_agg: Annotated[Agg | None, typer.Option(help="Aggregate the remaining right dimensions (recorded in the provenance)")] = None,
    left_name: Annotated[str | None, typer.Option(help="Name of the left value column (default: measure code)")] = None,
    right_name: Annotated[str | None, typer.Option(help="Name of the right value column (default: measure code)")] = None,
    on: Annotated[list[str] | None, typer.Option("--on", help="Shared dimension to keep as a join key, repeatable, e.g. --on ENRG07")] = None,
    allow_partial: Annotated[bool, typer.Option("--allow-partial", help="Allow left keys without a match (values stay null; recorded in the provenance)")] = False,
    allow_level_mismatch: Annotated[bool, typer.Option("--allow-level-mismatch", help="Allow a join across regional levels (recorded in the provenance)")] = False,
    out: Annotated[Path | None, typer.Option(help="Output path (default: deterministic name in ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview rows in the summary (0 = none)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="No preview in the summary (same as --preview 0)")] = False,
) -> None:
    """Join two fetched tables by region and time.

    Annual tables join on `year`, others on `time_start`. Fails if frequencies or
    regional levels differ, keys have no match or are not unique. Warns if the
    regional keys differ. For anything else, use polars or DuckDB on the files.
    """
    from destatis_cli.combine import join_tables

    with _combine_errors():
        result = join_tables(
            left,
            right,
            left_measure=left_measure,
            right_measure=right_measure,
            left_unit=left_unit,
            right_unit=right_unit,
            left_filters=_parse_kv(left_filter, example="GES=_TOTAL"),
            right_filters=_parse_kv(right_filter, example="GES=_TOTAL"),
            left_agg=left_agg.value if left_agg else None,
            right_agg=right_agg.value if right_agg else None,
            left_name=left_name,
            right_name=right_name,
            on=on,
            allow_partial=allow_partial,
            allow_level_mismatch=allow_level_mismatch,
            out=out,
            preview=0 if no_preview else preview,
        )
    _emit(result.summary)


@app.command()
def deflate(
    target: Annotated[Path, typer.Argument(help="Nominal series (Parquet from `destatis fetch`)")],
    deflator: Annotated[Path, typer.Argument(help="Price index (Parquet, e.g. CPI 61111-0001)")],
    base_year: Annotated[int, typer.Option(help="Base year; results are in prices of this year")],
    measure: Annotated[str | None, typer.Option(help="Measure code of the series (needed if there are several)")] = None,
    unit: Annotated[str | None, typer.Option(help="Unit of the series (needed if there are several)")] = None,
    filter: Annotated[list[str] | None, typer.Option("--filter", help="Filter a dimension of the series: DIM=CODE[,CODE…], repeatable")] = None,
    deflator_measure: Annotated[str | None, typer.Option(help="Measure code of the deflator")] = None,
    deflator_unit: Annotated[str | None, typer.Option(help="Unit of the deflator (e.g. '2020=100')")] = None,
    deflator_filter: Annotated[list[str] | None, typer.Option("--deflator-filter", help="Filter a deflator dimension: DIM=CODE[,CODE…], repeatable")] = None,
    allow_partial: Annotated[bool, typer.Option("--allow-partial", help="Allow periods without a deflator (real_value stays null; recorded in the provenance)")] = False,
    out: Annotated[Path | None, typer.Option(help="Output path (default: deterministic name in ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview rows in the summary (0 = none)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="No preview in the summary (same as --preview 0)")] = False,
) -> None:
    """Adjust a nominal series for inflation: value * D(base year) / D(period).

    Fails if the series is already an index or a percentage, the deflator has gaps,
    the base year is missing or the frequencies differ.
    """
    from destatis_cli.combine import deflate_table

    with _combine_errors():
        result = deflate_table(
            target,
            deflator,
            base_year=base_year,
            measure=measure,
            unit=unit,
            filters=_parse_kv(filter, example="GES=_TOTAL"),
            deflator_measure=deflator_measure,
            deflator_unit=deflator_unit,
            deflator_filters=_parse_kv(deflator_filter, example="region_code=DG"),
            allow_partial=allow_partial,
            out=out,
            preview=0 if no_preview else preview,
        )
    _emit(result.summary)


@app.command()
def index(
    target: Annotated[Path, typer.Argument(help="Series (Parquet from `destatis fetch`)")],
    base_year: Annotated[int, typer.Option(help="Base year, index_value = 100")],
    measure: Annotated[str | None, typer.Option(help="Measure code (needed if there are several)")] = None,
    unit: Annotated[str | None, typer.Option(help="Unit (needed if there are several)")] = None,
    filter: Annotated[list[str] | None, typer.Option("--filter", help="Filter a dimension: DIM=CODE[,CODE…], repeatable")] = None,
    out: Annotated[Path | None, typer.Option(help="Output path (default: deterministic name in ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview rows in the summary (0 = none)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="No preview in the summary (same as --preview 0)")] = False,
) -> None:
    """Index every series to base year = 100.

    Each combination of region and dimensions gets its own base value; subannual
    series use the mean of the base year. Fails if a base value is missing or 0.
    """
    from destatis_cli.combine import index_table

    with _combine_errors():
        result = index_table(
            target,
            base_year=base_year,
            measure=measure,
            unit=unit,
            filters=_parse_kv(filter, example="GES=_TOTAL"),
            out=out,
            preview=0 if no_preview else preview,
        )
    _emit(result.summary)


@app.command()
def catalog(
    topic: Annotated[str | None, typer.Option(help="Topic (e.g. energie, klima-umwelt, preise)")] = None,
    search: Annotated[str | None, typer.Option(help="Search codes and descriptions (German and English)")] = None,
) -> None:
    """Browse a curated selection of tables, offline and without an account.

    Without options, lists the topics.
    """
    with _api_errors():
        if topic or search:
            result = catalog_entries(topic=topic, search=search)
        else:
            result = catalog_overview()
    _emit(result)


@app.command()
def find(
    term: Annotated[str, typer.Argument(help="Search term in German, e.g. 'stromerzeugung'")],
    category: Annotated[FindCategory, typer.Option(help="Object type; all queries the four types one after another")] = FindCategory.all,
    pagelength: Annotated[int, typer.Option(help="Maximum hits per object type")] = 20,
    language: LanguageOption = Language.de,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Search tables, statistics, variables and cubes. Works without an account."""
    client = GenesisClient.from_env(base_url=base_url)
    with _api_errors():
        result = find_objects(
            client, term, category=category.value, pagelength=pagelength, language=language.value
        )
    _emit(result)


@app.command()
def tables(
    selection: Annotated[str, typer.Argument(help="Code pattern with * as wildcard, e.g. '43312*' for all tables of statistic 43312")],
    area: AreaOption = Area.all,
    pagelength: Annotated[int, typer.Option(help="Maximum hits")] = 50,
    language: LanguageOption = Language.de,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """List tables matching a code pattern with their time coverage. Needs an account."""
    client = GenesisClient.from_env(base_url=base_url)
    with _api_errors():
        result = list_tables(
            client, selection, area=area.value, pagelength=pagelength, language=language.value
        )
    _emit(result)


@app.command()
def metadata(
    table: Annotated[str, typer.Argument(help="Table code, e.g. 43312-0001")],
    area: AreaOption = Area.all,
    language: LanguageOption = Language.de,
    raw: Annotated[bool, typer.Option("--raw", help="Print the original API object")] = False,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Show the variables, measures and time coverage of a table. Needs an account."""
    client = GenesisClient.from_env(base_url=base_url)
    with _api_errors():
        result = table_metadata(client, table, area=area.value, language=language.value, raw=raw)
    _emit(result)


def _fail(kind: str, message: str, exit_code: int, *, hint: str | None = None) -> None:
    error = {"error": {"kind": kind, "message": message}}
    if hint:
        error["error"]["hint"] = hint
    typer.echo(json.dumps(error, ensure_ascii=False), file=sys.stderr)
    raise typer.Exit(exit_code)


if __name__ == "__main__":
    app()

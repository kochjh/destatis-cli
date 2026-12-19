"""CLI-Surface. Contract (docs/DECISIONS.md §6):

- stdout = maschinenlesbarer JSON-Summary (Daten liegen auf Disk), quiet by default.
- Fehler = JSON auf stderr + Exit-Code: 3 not found, 4 auth, 5 limit, 6 job pending,
  7 transient (Portal-Störung, bereits wiederholt).

Ein Error-Boundary (:func:`_api_errors`) setzt den Contract für alle Kommandos
um; polars-lastige Module werden erst im ``fetch``-Body importiert, damit
``--help``/``catalog`` schnell starten.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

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
    """Nur de/en — steuert auch das Dezimaltrennzeichen im ffcsv-Parsing."""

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
    typer.Option(envvar="GENESIS_BASE_URL", help="GENESIS-Portal-Base-URL (Multi-Portal)"),
]
AreaOption = Annotated[Area, typer.Option(help="Objektbereich")]
LanguageOption = Annotated[Language, typer.Option(help="Sprache")]


@contextmanager
def _api_errors():
    """Error-Boundary aller Kommandos: GenesisError → JSON auf stderr + Exit-Code (§6.5)."""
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
    """Wiederholbare ``VAR=KEY``-Optionen → dict (fail loud bei Format/Duplikat)."""
    parsed: dict[str, str] = {}
    for item in values or []:
        var, sep, key = item.partition("=")
        var, key = var.strip(), key.strip()
        if not sep or not var or not key:
            raise typer.BadParameter(f"erwartet VAR=KEY (z. B. {example}), bekommen: {item!r}")
        if var in parsed:
            raise typer.BadParameter(f"Variable {var!r} mehrfach angegeben")
        parsed[var] = key
    return parsed


def _parse_classify(values: list[str] | None) -> dict[str, str]:
    """``--classify VAR=KEY`` → dict; API erlaubt max. 5 Slices (classifyingvariable1..5)."""
    classify = _parse_kv(values)
    if len(classify) > 5:
        raise typer.BadParameter("höchstens 5 Merkmals-Slices (API: classifyingvariable1..5)")
    return classify


@app.command()
def fetch(
    table: Annotated[str, typer.Argument(help="Tabellencode, z. B. 43312-0001")],
    startyear: Annotated[Optional[int], typer.Option(help="Ab Jahr (ohne: nur jüngste Zeitscheibe!)")] = None,
    endyear: Annotated[Optional[int], typer.Option(help="Bis Jahr")] = None,
    language: Annotated[Language, typer.Option(help="Label-Sprache; steuert Dezimalformat")] = Language.de,
    area: AreaOption = Area.all,
    regionalvariable: Annotated[Optional[str], typer.Option(help="Regionale Variable fürs Slicing (z. B. DLAND, KREISE)")] = None,
    regionalkey: Annotated[Optional[str], typer.Option(help="Auswahl von Regionalschlüsseln (kommasepariert, * als Wildcard; erfordert --regionalvariable)")] = None,
    classify: Annotated[Optional[list[str]], typer.Option("--classify", help="Merkmals-Slice VAR=KEY, wiederholbar (max. 5); KEY kommasepariert, * als Wildcard")] = None,
    timeslices: Annotated[Optional[int], typer.Option(help="Nur die jüngsten N Zeitscheiben")] = None,
    format: Annotated[OutputFormat, typer.Option(help="Disk-Format")] = OutputFormat.parquet,
    out: Annotated[Optional[Path], typer.Option(help="Zielpfad (Default: deterministisch unter ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview-Zeilen im Summary (0 = keine)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="Kein Preview im Summary (= --preview 0)")] = False,
    keep_duplicates: Annotated[bool, typer.Option("--keep-duplicates", help="Key-Duplikate behalten statt abzubrechen (wird in Provenance vermerkt)")] = False,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Tabelle als ffcsv abrufen, kanonisch normalisieren, auf Disk schreiben.

    stdout: kompakter JSON-Summary (inkl. Provenance & Dateipfad).
    Immer Live-Abruf, Zieldatei wird überschrieben (kein Caching).
    Große Tabellen (Exit 6) via --startyear/--endyear, --regionalkey,
    --classify oder --timeslices einschränken.
    """
    from destatis_cli.ffcsv import DuplicateKeyError, FfcsvError

    classify_map = _parse_classify(classify)
    if regionalkey and not regionalvariable:
        raise typer.BadParameter("--regionalkey erfordert --regionalvariable")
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
                hint="--keep-duplicates setzen, wenn die Duplikate bewusst akzeptiert werden.",
            )
        except FfcsvError as exc:
            _fail(
                "parse_error",
                str(exc),
                1,
                hint="Unbekannte Tabellenform — CLI-Fehler, bitte mit Tabellencode melden: "
                "https://github.com/kochjh/destatis-cli/issues",
            )

    _emit(result.summary)


class Agg(str, Enum):
    sum = "sum"


@contextmanager
def _combine_errors():
    """Error-Boundary der Combine-Helper: CombineError → JSON auf stderr + Exit 1."""
    from destatis_cli.combine import CombineError

    try:
        yield
    except CombineError as exc:
        _fail(exc.kind, str(exc), exc.exit_code, hint=exc.hint)


@app.command()
def join(
    left: Annotated[Path, typer.Argument(help="Linkes kanonisches Parquet (aus `destatis fetch`)")],
    right: Annotated[Path, typer.Argument(help="Rechtes kanonisches Parquet")],
    left_measure: Annotated[Optional[str], typer.Option(help="Measure-Code links (nötig bei mehreren Measures)")] = None,
    right_measure: Annotated[Optional[str], typer.Option(help="Measure-Code rechts")] = None,
    left_unit: Annotated[Optional[str], typer.Option(help="Unit links (nötig, wenn eine Measure mehrere Units hat, z. B. VPI PREIS1)")] = None,
    right_unit: Annotated[Optional[str], typer.Option(help="Unit rechts")] = None,
    left_filter: Annotated[Optional[list[str]], typer.Option("--left-filter", help="Dimension links auf Ausprägung(en) filtern: DIM=CODE[,CODE…], wiederholbar")] = None,
    right_filter: Annotated[Optional[list[str]], typer.Option("--right-filter", help="Dimension rechts filtern: DIM=CODE[,CODE…]")] = None,
    left_agg: Annotated[Optional[Agg], typer.Option(help="Verbleibende Dimensionen links aggregieren (sum; wird protokolliert)")] = None,
    right_agg: Annotated[Optional[Agg], typer.Option(help="Verbleibende Dimensionen rechts aggregieren (sum)")] = None,
    left_name: Annotated[Optional[str], typer.Option(help="Name der linken Wertspalte (Default: Measure-Code)")] = None,
    right_name: Annotated[Optional[str], typer.Option(help="Name der rechten Wertspalte")] = None,
    on: Annotated[Optional[list[str]], typer.Option("--on", help="Gemeinsame Dimension zusätzlich als Join-Key behalten (wiederholbar), z. B. --on ENRG07")] = None,
    allow_partial: Annotated[bool, typer.Option("--allow-partial", help="Unmatched linke Keys zulassen (bleiben null; wird in Provenance vermerkt)")] = False,
    allow_level_mismatch: Annotated[bool, typer.Option("--allow-level-mismatch", help="Join über unterschiedliche AGS-Ebenen zulassen (wird protokolliert)")] = False,
    out: Annotated[Optional[Path], typer.Option(help="Zielpfad (Default: deterministisch unter ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview-Zeilen im Summary (0 = keine)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="Kein Preview im Summary")] = False,
) -> None:
    """Geführter regionaler Join zweier fetch-Artefakte (Guardrails, §7.1).

    Joint auf region_code + Zeitbasis (freq A auf `year`, sonst `time_start`).
    Fail loud bei: Zeitbasis-Mismatch, AGS-Ebenen-Mismatch, unvollständiger
    Key-Coverage (mit Liste), Kardinalitäts-Verletzung; Gebietsstand-Warnung
    bei differierenden Regionalschlüssel-Mengen. Für freie Analyse jenseits
    des Joins: polars/duckdb auf den Parquet-Dateien.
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
    target: Annotated[Path, typer.Argument(help="Nominale Zielreihe (kanonisches Parquet)")],
    deflator: Annotated[Path, typer.Argument(help="Preisindex-Parquet (z. B. VPI 61111-0001)")],
    base_year: Annotated[int, typer.Option(help="Basisjahr — Ergebnis ist 'real, Basisjahr X'")],
    measure: Annotated[Optional[str], typer.Option(help="Measure-Code der Zielreihe (nötig bei mehreren)")] = None,
    unit: Annotated[Optional[str], typer.Option(help="Unit der Zielreihe (nötig bei mehreren)")] = None,
    filter: Annotated[Optional[list[str]], typer.Option("--filter", help="Ziel-Dimension filtern: DIM=CODE[,CODE…]")] = None,
    deflator_measure: Annotated[Optional[str], typer.Option(help="Measure-Code des Deflators")] = None,
    deflator_unit: Annotated[Optional[str], typer.Option(help="Unit des Deflators (z. B. '2020=100')")] = None,
    deflator_filter: Annotated[Optional[list[str]], typer.Option("--deflator-filter", help="Deflator-Dimension filtern: DIM=CODE[,CODE…]")] = None,
    allow_partial: Annotated[bool, typer.Option("--allow-partial", help="Ziel-Perioden ohne Deflator zulassen (real_value bleibt null; wird vermerkt)")] = False,
    out: Annotated[Optional[Path], typer.Option(help="Zielpfad (Default: deterministisch unter ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview-Zeilen im Summary (0 = keine)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="Kein Preview im Summary")] = False,
) -> None:
    """Nominale Reihe deflationieren: real_value = value · D(Basisjahr)/D(t) (§7.2).

    Fail loud bei: bereits dimensionsloser Ziel-Unit (Index/%), Deflator-Lücken
    im Zielzeitraum, fehlendem Basisjahr, Zeitbasis-Mismatch. Das Basisjahr
    reist als Label in Summary und Provenance mit.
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
    target: Annotated[Path, typer.Argument(help="Zielreihe (kanonisches Parquet)")],
    base_year: Annotated[int, typer.Option(help="Basisjahr → index_value = 100")],
    measure: Annotated[Optional[str], typer.Option(help="Measure-Code (nötig bei mehreren)")] = None,
    unit: Annotated[Optional[str], typer.Option(help="Unit (nötig bei mehreren)")] = None,
    filter: Annotated[Optional[list[str]], typer.Option("--filter", help="Dimension filtern: DIM=CODE[,CODE…]")] = None,
    out: Annotated[Optional[Path], typer.Option(help="Zielpfad (Default: deterministisch unter ./genesis-data/)")] = None,
    preview: Annotated[int, typer.Option(min=0, help="Preview-Zeilen im Summary (0 = keine)")] = PREVIEW_ROWS_DEFAULT,
    no_preview: Annotated[bool, typer.Option("--no-preview", help="Kein Preview im Summary")] = False,
) -> None:
    """Reihe(n) auf Basisjahr = 100 indexieren, gruppen-konsistent (§7.3).

    Jede Reihe (region × Dimensionen) wird auf IHREN Basiswert indexiert;
    sub-jährliche Reihen auf das Jahresmittel des Basisjahres. Fail loud,
    wenn das Basisjahr in einer Reihe fehlt oder der Basiswert null/0 ist.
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
    topic: Annotated[Optional[str], typer.Option(help="Thema (z. B. energie, klima-umwelt, preise)")] = None,
    search: Annotated[Optional[str], typer.Option(help="Volltextsuche im Katalog (DE/EN/Code)")] = None,
) -> None:
    """Kuratierter Tabellen-Katalog mit Klartext-Beschreibungen (DE+EN).

    Ohne Optionen: Themenübersicht. Funktioniert offline und ohne Account.
    """
    with _api_errors():
        if topic or search:
            result = catalog_entries(topic=topic, search=search)
        else:
            result = catalog_overview()
    _emit(result)


@app.command()
def find(
    term: Annotated[str, typer.Argument(help="Suchbegriff (deutsch! z. B. 'stromerzeugung')")],
    category: Annotated[FindCategory, typer.Option(help="Objekttyp; all fragt die vier Kategorien sequenziell ab")] = FindCategory.all,
    pagelength: Annotated[int, typer.Option(help="Max. Treffer pro Objekttyp")] = 20,
    language: LanguageOption = Language.de,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Objekte suchen (Discovery). Funktioniert auch ohne Account.

    stdout: JSON mit tables/statistics/variables/cubes (code + title).
    """
    client = GenesisClient.from_env(base_url=base_url)
    with _api_errors():
        result = find_objects(
            client, term, category=category.value, pagelength=pagelength, language=language.value
        )
    _emit(result)


@app.command()
def tables(
    selection: Annotated[str, typer.Argument(help="Selektionsmuster mit *-Wildcard, z. B. '43312*' (alle Tabellen der Statistik 43312) oder '433*'")],
    area: AreaOption = Area.all,
    pagelength: Annotated[int, typer.Option(help="Max. Treffer")] = 50,
    language: LanguageOption = Language.de,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Tabellen zu einem Selektionsmuster listen (inkl. Zeitabdeckung).

    stdout: JSON mit tables (code, title, time). Benötigt Account.
    """
    client = GenesisClient.from_env(base_url=base_url)
    with _api_errors():
        result = list_tables(
            client, selection, area=area.value, pagelength=pagelength, language=language.value
        )
    _emit(result)


@app.command()
def metadata(
    table: Annotated[str, typer.Argument(help="Tabellencode, z. B. 43312-0001")],
    area: AreaOption = Area.all,
    language: LanguageOption = Language.de,
    raw: Annotated[bool, typer.Option("--raw", help="Rohes Object-JSON statt normalisierter Sicht")] = False,
    base_url: BaseUrlOption = DESTATIS_BASE_URL,
) -> None:
    """Tabellenstruktur verstehen VOR dem Abruf (Variablen, Achsen, Measures, Zeitraum).

    stdout: normalisiertes JSON; Measures via Values==-1-Heuristik erkannt.
    """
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

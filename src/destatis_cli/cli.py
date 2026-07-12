"""CLI-Surface. Contract (docs/DECISIONS.md §6):

- stdout = maschinenlesbarer JSON-Summary (Daten liegen auf Disk), quiet by default.
- Fehler = JSON auf stderr + Exit-Code: 3 not found, 4 auth, 5 limit, 6 job pending.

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
from destatis_cli.fetch import PREVIEW_ROWS_DEFAULT, OutputFormat, fetch_table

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


def _parse_classify(values: list[str] | None) -> dict[str, str]:
    """``--classify VAR=KEY`` → dict; API erlaubt max. 5 Slices (classifyingvariable1..5)."""
    classify: dict[str, str] = {}
    for item in values or []:
        var, sep, key = item.partition("=")
        var, key = var.strip(), key.strip()
        if not sep or not var or not key:
            raise typer.BadParameter(f"erwartet VAR=KEY (z. B. ENRG07=ENR-SOLAR), bekommen: {item!r}")
        if var in classify:
            raise typer.BadParameter(f"Variable {var!r} mehrfach angegeben")
        classify[var] = key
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
            _fail("parse_error", str(exc), 1)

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
    category: Annotated[FindCategory, typer.Option(help="Objekttyp")] = FindCategory.all,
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

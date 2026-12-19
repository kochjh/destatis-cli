"""``fetch``: Tabelle abrufen → Datei auf Disk + kompakter Summary (§6-Contract).

Zwei Konsumenten: die Datei (vollständig, für Combine-Code) und der
stdout-Summary (kompakt, für den Agent-Kontext). Kein Caching: es wird immer
live geholt und überschrieben; der deterministische Default-Pfad dient der
Reproduzierbarkeit.

polars/ffcsv werden erst beim Abruf importiert, damit ``--help``/``catalog``
nicht den polars-Import bezahlen.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from destatis_cli import __version__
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

#: Parquet-KV-Metadata-Schlüssel der Provenance (§6.4) — auch combine.py
#: liest/schreibt darüber; nie unabgestimmt umbenennen (alte Dateien!).
PROVENANCE_KEY = "destatis_cli_provenance"


def params_digest(params: dict) -> str:
    """Deterministischer 8-Hex-Hash für Default-Dateinamen (§6.6)."""
    return hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:8]


def write_parquet_with_provenance(df: pl.DataFrame, path: Path, provenance: dict) -> None:
    """Parquet + Provenance als KV-Metadata (klebt an der Datei, übersteht Kopien)."""
    df.write_parquet(path, metadata={PROVENANCE_KEY: json.dumps(provenance, default=str)})


TOTAL_CODE = "_TOTAL"  # == ffcsv.TOTAL_CODE; hier dupliziert, um polars nicht beim Import zu laden


def validate_slices(classify: dict[str, str], regionalkey: str | None) -> None:
    """Clientseitige Slice-Prüfung. ``_TOTAL`` ist der synthetische Gesamt-Code
    des Parsers (leerer Quell-Code), kein API-Schlüssel: die API ignoriert ihn
    still und liefert alle Ausprägungen (Backlog IND-01)."""
    if len(classify) > 5:
        raise ValueError("classify: höchstens 5 Merkmals-Slices (API: classifyingvariable1..5)")
    selections = [(f"--classify {var}", keys) for var, keys in classify.items()]
    if regionalkey:
        selections.append(("--regionalkey", regionalkey))
    for option, keys in selections:
        if TOTAL_CODE in _split_keys(keys):
            raise ValueError(
                f"{option}: {TOTAL_CODE} ist der CLI-interne Gesamt-Code und kein API-Schlüssel "
                "(die API würde ihn ignorieren und alle Ausprägungen liefern). Ohne diese "
                f"Auswahl abrufen und lokal auf {TOTAL_CODE} filtern, z. B. mit "
                f"--left-filter/--filter VAR={TOTAL_CODE}."
            )


def _split_keys(keys: str) -> list[str]:
    return [k.strip() for k in keys.split(",") if k.strip()]


def _classify_scope_warnings(df: pl.DataFrame, classify: dict[str, str]) -> list[str]:
    """Angeforderte vs. tatsächlich gelieferte Ausprägungen vergleichen: die API
    ignoriert unbekannte Variablen/Schlüssel still, der Abruf sähe sonst wie ein
    erfüllter Filter aus."""
    warnings = []
    for var, keys in sorted(classify.items()):
        patterns = _split_keys(keys)
        if var not in df.columns:
            warnings.append(
                f"--classify {var}={keys}: Merkmal {var} kommt im Ergebnis nicht vor — "
                "Auswahl wurde nicht angewendet oder das Merkmal gehört nicht zur Tabelle "
                "(Codes via `destatis metadata` prüfen)."
            )
            continue
        returned = df.get_column(var).unique().drop_nulls().to_list()
        # Die API liefert zur Auswahl stets die Gesamtzeile mit (live beobachtet,
        # 43531-0001) — das ist kein Filterfehler; _TOTAL-Regeln gelten wie sonst.
        unexpected = sorted(
            code for code in returned
            if code != TOTAL_CODE and not any(fnmatch.fnmatchcase(code, pattern) for pattern in patterns)
        )
        if unexpected:
            shown = ", ".join(unexpected[:10]) + (" …" if len(unexpected) > 10 else "")
            warnings.append(
                f"--classify {var}={keys}: Ergebnis enthält {len(unexpected)} nicht angeforderte "
                f"Ausprägung(en) ({shown}) — die Auswahl wurde nicht wie angefordert angewendet. "
                f"Vor dem Weiterrechnen lokal auf die gewünschten {var}-Codes filtern."
            )
    return warnings


#: Marker für geheim gehaltene/unbekannte Werte — anders als "-" (nichts
#: vorhanden, = 0) und "..." (folgt später) fehlt hier echte Information.
WITHHELD_FLAGS = (".", "/", "x")


#: Ab diesem Anteil geheim gehaltener Perioden wird eine Ausprägung gemeldet.
WITHHELD_SHARE_WARN = 0.25


def _withheld_categories(df: pl.DataFrame, dims: list[str]) -> list[dict]:
    """Ausprägung × Measure, deren Werte überwiegend geheim gehalten/unbekannt
    sind: Summen über die Dimension ergeben dann nicht die Gesamtzeile — im
    Summary sonst nur als anonymer null_count sichtbar (live: Rohbraunkohle in
    43312-0001 fast durchgehend „.", die größte fossile Quelle)."""
    import polars as pl

    records: list[dict] = []
    for dim in dims:
        if df.get_column(dim).drop_nulls().n_unique() < 2:
            continue  # nichts, worüber summiert würde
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
            f"{dim}: {len(codes)} Ausprägung(en) überwiegend geheim gehalten/unbekannt "
            f"(flags {', '.join(WITHHELD_FLAGS)}): {shown} — Summen über {dim} sind dort "
            f"unvollständig und ergeben nicht {TOTAL_CODE}; die Lücke ist ein echter Wert, "
            "nicht 0. Details je Measure: summary.withheld."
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
    """Slicing (``regionalvariable``/``regionalkey``, ``classify`` als
    {Variable: Schlüssel}, ``timeslices``) wird 1:1 an ``data/tablefile``
    durchgereicht und reist über ``query`` in Pfad-Hash und Provenance mit.
    """
    from destatis_cli.ffcsv import parse_ffcsv

    output_format = OutputFormat(output_format)
    classify = classify or {}
    validate_slices(classify, regionalkey)
    if regionalkey and not regionalvariable:
        raise ValueError("regionalkey erfordert regionalvariable")
    # Slots deterministisch (alphabetisch) vergeben → stabiler Pfad-Hash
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
                f"{name}: aktuell keine Daten abrufbar — metadata zeigt keinen Zeitraum "
                f"(API: {str(exc).splitlines()[-1]})",
                hint="Datenbestand wird überarbeitet; beobachtet über mehr als eine Stunde. Nicht im "
                "Minutentakt wiederholen: Nutzer informieren, später erneut versuchen oder eine "
                "Alternativtabelle suchen (catalog/find/tables).",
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
        # API-„Stand" der Tabelle (DECISIONS §6.4) — Feld ist laut Doku nicht
        # immer verlässlich gepflegt, daher der ehrliche Name metadata_updated.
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
    # Nur ein explizit leerer Zeitraum zählt (live während der VPI-Revision:
    # From/To = ""); fehlt der Block, ist das keine Aussage.
    time = (payload.get("Object") or {}).get("Time")
    return isinstance(time, dict) and "From" in time and not (time.get("From") or time.get("To"))


def _table_info(
    client: GenesisClient, name: str, area: str, language: str, *, fallback: str
) -> tuple[str, str | None, str | None]:
    """Titel, Copyright + „Stand" (Updated) aus ``metadata/table``; tolerant bei Fehlern."""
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
    else:  # OutputFormat.json — write_json: UTF-8, streamend, Dates als ISO-Strings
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
    if preview > 0:  # negatives head() hieße „alles außer den letzten n" — nie gewollt
        summary["preview"] = json.loads(df.head(preview).write_json())
    return summary

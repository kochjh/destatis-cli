"""Geführte Combine-Helper (M2, docs/DECISIONS.md §7): join / deflate / index.

Architektur-Grundsatz: die drei gefährlichen Operationen — regionaler Join,
Deflationierung, Indexierung — laufen durch diese Helper und failen laut auf
die bekannten Fallen (Key-Coverage, AGS-Ebenen, Gebietsstand, Kardinalität,
Zeitbasis, Unit-Guard, Basisjahr). Freie Analyse bleibt polars/duckdb.

Alle Helper konsumieren die kanonischen Parquet-Artefakte aus ``fetch``
(§6.1-Schema) und schreiben wieder Parquet mit Provenance in den
KV-Metadaten. Querschnitt (§7.4): Overrides (``--allow-*``) und Aggregationen
wandern sichtbar in Provenance + Summary; jede Operation, die Zeilen droppt
oder nullt, meldet wie viele und warum; abgeleitete Spalten (``real_value``,
``index_value``) tragen ihre Herkunft in den Parquet-Metadaten mit.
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

from destatis_cli import __version__
from destatis_cli.client import LICENSE
from destatis_cli.fetch import (
    DEFAULT_OUTPUT_DIR,
    PREVIEW_ROWS_DEFAULT,
    PROVENANCE_KEY,
    params_digest,
    write_parquet_with_provenance,
)

#: Kanonisches §6.1-Schema — Pflichtspalten jedes Inputs.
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

#: Zeit-Spalten, die als Join-/Gruppen-Kontext mitreisen.
_TIME_COLUMNS = ("time_start", "freq", "year", "time_label")

#: Units, die eine bereits dimensionslose Größe (Index/Anteil/Prozent)
#: signalisieren → Deflationierung wird verweigert (§7.2).
_DIMENSIONLESS_UNIT_RE = re.compile(r"%|=|index|prozent|anteil", re.IGNORECASE)

#: AGS-Länge → Ebene (destatis; Regionalstatistik nutzt dieselben Längen).
_AGS_LEVEL_NAMES = {2: "Land", 3: "Regierungsbezirk", 5: "Kreis", 8: "Gemeinde"}

#: Erwartete Periodenzahl pro Jahr je freq — für den Vollständigkeits-Check
#: der Basisjahres-Mittel (§7.2/§7.3): ein „Jahresmittel" aus 6 Monaten wäre
#: still falsch.
_PERIODS_PER_YEAR = {"A": 1, "H": 2, "Q": 4, "M": 12}


class CombineError(ValueError):
    """Guardrail-Verletzung oder unbrauchbarer Input (fail loud, §7)."""

    #: §6.5: alle Guardrail-Fehler sind Exit 1 — `kind` differenziert maschinenlesbar.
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
    """Ein auf eine eindeutige Measure-Scheibe reduzierter kanonischer Input."""

    path: Path
    df: pl.DataFrame
    freq: str
    time_key: str  # "year" (freq A, joint auch STAG↔JAHR) oder "time_start"
    table_code: str | None
    measure_code: str
    measure_label: str | None
    unit: str | None
    dims: tuple[str, ...]  # verbleibende Dimensionsspalten (nur resolve_dims=False)
    resolved: dict[str, str]  # Dimension → konstante Ausprägung (weggefaltet)
    aggregated: dict | None  # {"dims": […], "agg": "sum", "rows_in": n, "missing_values": m}
    has_region: bool
    region_levels: tuple[str, ...]
    provenance: dict


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _read_input(path: Path) -> tuple[pl.DataFrame, dict]:
    if not path.is_file():
        raise CombineError(f"{path}: Datei nicht gefunden", kind="input")
    if path.suffix != ".parquet":
        raise CombineError(
            f"{path}: Combine-Helper lesen Parquet",
            kind="input",
            hint="`destatis fetch` mit --format parquet (Default) nutzen; für andere Formate frei in polars arbeiten.",
        )
    try:
        df = pl.read_parquet(path)
        metadata = pl.read_parquet_metadata(path)
    except Exception as exc:
        raise CombineError(f"{path}: Parquet nicht lesbar: {exc}", kind="input") from exc

    missing = [c for c in CANONICAL_COLUMNS if c not in df.columns]
    if missing:
        raise CombineError(
            f"{path}: kein kanonisches fetch-Artefakt — Spalten fehlen: {missing}",
            kind="input",
            hint="Inputs müssen dem §6.1-Schema aus `destatis fetch` folgen (Combine-Outputs sind nicht erneut kombinierbar).",
        )

    # Fetch-only-Inputs (§6.4/§7.4): ohne lesbare Provenance keine Kombination —
    # sonst entstünden Outputs mit Löchern in der versprochenen Provenance-Kette.
    raw = metadata.get(PROVENANCE_KEY)
    if not raw:
        raise CombineError(
            f"{path}: keine Provenance in den Parquet-Metadaten — kein `destatis fetch`-Artefakt.",
            kind="input",
            hint="Combine-Inputs müssen aus `destatis fetch` stammen (Provenance-Kette); "
            "frei gebaute Tabellen bewusst in polars kombinieren.",
        )
    try:
        provenance = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CombineError(
            f"{path}: Provenance-Metadaten sind kein gültiges JSON — beschädigtes Artefakt.",
            kind="input",
            hint="Datei mit `destatis fetch` neu erzeugen.",
        ) from exc
    if not isinstance(provenance, dict):
        raise CombineError(
            f"{path}: Provenance-Metadaten haben ein unerwartetes Format — beschädigtes Artefakt.",
            kind="input",
            hint="Datei mit `destatis fetch` neu erzeugen.",
        )
    # Combine-Outputs sind KEINE gültigen Inputs: deflate/index-Outputs behalten
    # alle Pflichtspalten und rutschten sonst durch — ihre abgeleiteten Spalten
    # würden als Dimensionen fehlgedeutet (und z. B. via agg still verworfen).
    if provenance.get("operation") in ("join", "deflate", "index"):
        raise CombineError(
            f"{path}: ist ein Combine-Output (operation={provenance['operation']!r}) — "
            "nicht erneut kombinierbar.",
            kind="input",
            hint="Frische fetch-Artefakte kombinieren; auf Combine-Outputs frei in polars weiterrechnen.",
        )
    return df, provenance


def _dimension_columns(df: pl.DataFrame) -> list[str]:
    """Nicht-kanonische String-Spalten = Dimensionen; alles andere ist verdächtig."""
    fixed = set(CANONICAL_COLUMNS)
    dims = []
    for c in df.columns:
        if c in fixed or c.endswith("_label"):
            continue
        if df.schema[c] != pl.String:
            raise CombineError(
                f"Spalte {c!r} ({df.schema[c]}) ist keine Dimensionsspalte — abgeleitete oder "
                "fremde Spalte im Input (Combine-Output?).",
                kind="input",
                hint="Nur kanonische fetch-Artefakte sind kombinierbar; Zusatzspalten vorher in polars droppen.",
            )
        dims.append(c)
    return dims


def _region_levels(codes: list[str]) -> tuple[str, ...]:
    def level(code: str) -> str:
        if code == "DG":
            return "national (DG)"
        if code == "_TOTAL":
            return "total (_TOTAL)"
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
    """Reduziert einen kanonischen Input auf eine eindeutige Measure-Scheibe.

    Fail loud bei: unbekannten Filter-Variablen/-Codes, mehrdeutiger Measure
    oder Unit (bekannter Fall: VPI ``PREIS1`` mit ``%`` und ``2020=100``),
    gemischter freq und — bei ``resolve_dims=True`` — nicht aufgelösten
    Dimensionen (außer sie stehen in ``keep_dims`` und werden Join-Keys,
    oder ``agg`` faltet sie explizit und protokolliert weg).
    """
    df, provenance = _read_input(path)
    prefix = f"--{side}-" if side in ("left", "right", "deflator") else "--"
    filters = filters or {}

    dims = _dimension_columns(df)
    if unknown_keep := [k for k in keep_dims if k not in dims]:
        raise CombineError(
            f"{side}: --on {unknown_keep} — Dimension(en) nicht vorhanden. Verfügbar: {dims}",
            kind="input",
        )
    filterable = [*dims, "region_code"]
    for var, codes in filters.items():
        if var not in filterable:
            raise CombineError(
                f"{side}: Filter-Variable {var!r} nicht filterbar — verfügbar: {filterable}",
                kind="input",
            )
        wanted = [c.strip() for c in codes.split(",") if c.strip()]
        available = df.get_column(var).unique().to_list()
        unknown = sorted(set(wanted) - set(available))
        if unknown:
            raise CombineError(
                f"{side}: Filter {var}={unknown} — Codes nicht vorhanden. "
                f"Verfügbar: {sorted(str(a) for a in available)[:20]}",
                kind="input",
            )
        df = df.filter(pl.col(var).is_in(wanted))
    if not df.height:
        raise CombineError(f"{side}: nach Filtern {filters} keine Zeilen übrig", kind="input")

    # Measure-Auswahl: Helper arbeiten immer auf genau einer Measure-Scheibe.
    measures = df.select("measure_code", "measure_label", "unit").unique(maintain_order=True)
    codes = measures.get_column("measure_code").unique().to_list()
    if measure is not None:
        if measure not in codes:
            raise CombineError(
                f"{side}: Measure {measure!r} nicht vorhanden — verfügbar: {measures.to_dicts()}",
                kind="input",
            )
        df = df.filter(pl.col("measure_code") == measure)
    elif len(codes) > 1:
        raise CombineError(
            f"{side}: Tabelle hat {len(codes)} Measures — welche? {measures.to_dicts()}",
            kind="input",
            hint=f"{prefix}measure CODE setzen.",
        )

    units = df.get_column("unit").unique().to_list()
    if unit is not None:
        if unit not in units:
            raise CombineError(
                f"{side}: Unit {unit!r} nicht vorhanden — verfügbar: {units}", kind="input"
            )
        df = df.filter(pl.col("unit") == unit)
        units = [unit]
    elif len(units) > 1:
        raise CombineError(
            f"{side}: Measure {df.get_column('measure_code')[0]!r} hat mehrere Units {units} — "
            "in ffcsv teils ununterscheidbare Kennzahlen (bekannter Fall: VPI PREIS1).",
            kind="input",
            hint=f"{prefix}unit UNIT setzen (z. B. '2020=100').",
        )

    # Ab hier ist df eine eindeutige Measure-Scheibe.
    measure_code, measure_label = df.select("measure_code", "measure_label").row(0)

    freqs = df.get_column("freq").unique().to_list()
    if len(freqs) > 1:
        raise CombineError(
            f"{side}: gemischte Zeitbasen {freqs} in einer Datei — Input trennen.",
            kind="time_mismatch",
        )
    freq = freqs[0]

    table_codes = df.get_column("table_code").unique().to_list()
    table_code = table_codes[0] if len(table_codes) == 1 else "+".join(sorted(map(str, table_codes)))

    region_nulls = df.get_column("region_code").null_count()
    has_region = region_nulls < df.height
    if 0 < region_nulls < df.height:
        raise CombineError(
            f"{side}: region_code ist nur teilweise befüllt ({region_nulls}/{df.height} null) — "
            "gemischter/beschädigter Input.",
            kind="input",
        )
    region_levels = (
        _region_levels(df.get_column("region_code").unique().to_list()) if has_region else ()
    )

    # Dimensionen: Konstanten wegfalten (in `resolved` protokolliert); Rest je
    # nach Modus behalten (deflate/index) oder auflösen/aggregieren (join).
    resolved: dict[str, str] = {}
    ambiguous: list[tuple[str, int, list[str]]] = []
    remaining: list[str] = []
    for dim in dims:
        if dim in keep_dims:
            remaining.append(dim)  # bleibt als Join-Key erhalten (--on)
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
        # Erst den vollen Ausgangsschlüssel prüfen: eine Aggregation würde
        # Duplikate aus --keep-duplicates sonst zu plausiblen Summen verdichten.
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
            # Summe über lauter Marker/null darf nicht 0 werden (§6.2: nie 0 aus
            # fehlend); Teilsummen bleiben per flag als solche erkennbar.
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
        detail = "; ".join(f"{d} ({n} Ausprägungen, z. B. {vals})" for d, n, vals in ambiguous)
        if side in ("left", "right"):
            hint = (
                f"Mit {prefix}filter DIM=CODE auf eine Ausprägung filtern, die Dimension mit "
                f"--on DIM als Join-Key behalten, oder {prefix}agg sum setzen (summiert über "
                "die Rest-Dimensionen; nur wenn fachlich sinnvoll)."
            )
        else:
            hint = f"Mit {prefix}filter DIM=CODE auf eine Ausprägung filtern."
        raise CombineError(
            f"{side}: Dimensionen nicht aufgelöst: {detail} — der Join-Key wäre mehrdeutig.",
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
            f"{side}: {dups.height} Zeilen mit identischem Key {key} — 1:1-Erwartung verletzt "
            f"(z. B. {dups.select(key).head(5).to_dicts()}). Unerwarteter Fan-out wäre ein falscher Join.",
            kind="cardinality",
        )


# ---------------------------------------------------------------------------
# 7.1 Regionaler Join
# ---------------------------------------------------------------------------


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
    """Join zweier kanonischer Tabellen auf region_code + Zeitbasis (§7.1).

    ``on`` nimmt gemeinsame Dimensionen zusätzlich in den Join-Key (z. B.
    Erzeugung × Verbrauch je Bundesland UND Energieträger) — sie bleiben als
    Spalten erhalten statt gefiltert/aggregiert zu werden.

    Guardrails: Zeitbasis-Alignment (freq muss übereinstimmen; freq A joint
    auf ``year``, damit Jahres- und Stichtagstabellen zusammenfinden),
    AGS-Ebenen-Check, Key-Coverage mit Liste der unmatched Regionalschlüssel,
    Gebietsstand-Warnung bei differierenden Schlüsselmengen, 1:1-Kardinalität.
    """
    on_dims = tuple(on or ())
    if dupes := sorted({d for d in on_dims if on_dims.count(d) > 1}):
        raise CombineError(
            f"--on {dupes}: Dimension(en) mehrfach angegeben.",
            kind="input",
            hint="Jede Join-Dimension nur einmal mit --on nennen.",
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
            f"Zeitbasis-Mismatch: left ist {left.freq}, right ist {right.freq} — "
            "Jahr nicht still gegen Quartal/Monat joinen.",
            kind="time_mismatch",
            hint="Erst auf eine gemeinsame Zeitbasis aggregieren (polars) oder die passende Tabellen-Variante fetchen.",
        )
    if left.has_region != right.has_region:
        missing = "left" if not left.has_region else "right"
        raise CombineError(
            f"{missing} hat keine region_code-Spalte — regionaler Join unmöglich.",
            kind="region_missing",
            hint="Nationale Zeitreihe gegen Regionaldaten? Für Deflationierung `destatis deflate` nutzen; sonst bewusst in polars broadcasten.",
        )
    if left.has_region and set(left.region_levels) != set(right.region_levels) and not allow_level_mismatch:
        raise CombineError(
            f"Regionale Ebenen passen nicht: left {list(left.region_levels)} vs "
            f"right {list(right.region_levels)} — Join über AGS-Ebenen hinweg wäre falsch.",
            kind="level_mismatch",
            hint="Passende Tabellen-Variante fetchen (höhere Tabellennummer = feinere Ebene) "
            "oder bewusst mit --allow-level-mismatch überstimmen (wird protokolliert).",
        )

    left_name = left_name or left.measure_code
    right_name = right_name or right.measure_code
    if left_name == right_name:
        raise CombineError(
            f"Beide Wertspalten hießen {left_name!r} (gleicher Measure-Code beidseits).",
            kind="input",
            hint="--left-name/--right-name vergeben.",
        )

    time_key = left.time_key
    join_key = (["region_code"] if left.has_region else []) + [*on_dims, time_key]
    region_cols = ["region_code", "region_label"] if left.has_region else []
    on_label_cols = [c for d in on_dims if (c := f"{d}_label") in left.df.columns]

    # Kollisions-Check der Wertspalten mit dem Output-Schema — sonst gäbe es
    # einen polars-DuplicateError (roher Traceback) oder still falsch
    # zugeordnete Spalten (Suffix _right).
    generated = [
        c for n in (left_name, right_name) for c in (n, f"{n}_unit", f"{n}_flag")
    ]
    reserved = {"region_code", "region_label", *_TIME_COLUMNS, *on_dims, *on_label_cols}
    clashes = sorted({c for c in generated if c in reserved or generated.count(c) > 1})
    if clashes:
        raise CombineError(
            f"Wertspalten-Namen kollidieren mit dem Output-Schema: {clashes}.",
            kind="input",
            hint="--left-name/--right-name anders wählen.",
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
    gebietsstand = False
    if left.has_region:
        left_regions = set(left.df.get_column("region_code").unique().to_list())
        right_regions = set(right.df.get_column("region_code").unique().to_list())
        gebietsstand = left_regions != right_regions
        if gebietsstand:
            only_left = sorted(left_regions - right_regions)[:10]
            only_right = sorted(right_regions - left_regions)[:10]
            warnings.append(
                "Gebietsstand-Verdacht: die Regionalschlüssel-Mengen differieren "
                f"(nur links: {only_left}, nur rechts: {only_right}) — mögliche Kreisreform/"
                "unterschiedliche Gebietsstände. Harmonisierung ist v2; Ergebnis kritisch prüfen."
            )

    if unmatched_left.height and not allow_partial:
        pct = 100 * (1 - unmatched_left.height / lf.height)
        raise CombineError(
            f"Key-Coverage verletzt: {unmatched_left.height}/{lf.height} linke Keys ohne Match "
            f"(Coverage {pct:.1f}%). Unmatched (max. 10): {unmatched_left.head(10).to_dicts()}"
            + (" — Regionalschlüssel-Mengen differieren (Gebietsstand-Verdacht)." if gebietsstand else ""),
            kind="key_coverage",
            hint="Zeiträume/Ebenen der Inputs angleichen — oder --allow-partial: unmatched Keys "
            "bleiben mit null erhalten und werden in der Provenance vermerkt.",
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
            f"{unmatched_right.height} Keys der rechten Tabelle kommen links nicht vor "
            f"(z. B. {unmatched_right.head(5).to_dicts()}) — sie fehlen im Ergebnis."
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
    # §7.4: gesetzte Overrides reisen IMMER in der Provenance — auch wenn sie
    # in diesem Lauf nicht griffen (notes sagen zusätzlich, was tatsächlich passierte).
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


# ---------------------------------------------------------------------------
# 7.2 Deflationierung
# ---------------------------------------------------------------------------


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
    """Nominale Reihe mit einem Preisindex deflationieren (§7.2).

    ``real_value = value * D(base_year) / D(t)``; D(base_year) ist der
    Jahresmittelwert des Deflators im Basisjahr. Guardrails: Unit-Check
    (dimensionslose Ziele verweigern), Deflator-Abdeckung über den vollen
    Zielzeitraum, Basisjahr-Zwang (Label + Provenance), Zeitbasis-Alignment.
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
            f"Ziel-Unit {target.unit!r} ist bereits dimensionslos (Index/Anteil/Prozent) — "
            "Deflationierung verweigert.",
            kind="unit_guard",
            hint="Nur nominale Größen (EUR, …) deflationieren; Indizes ggf. mit `destatis index` umbasieren.",
        )
    warnings: list[str] = []
    if deflator.unit and "=" not in deflator.unit:
        warnings.append(
            f"Deflator-Unit {deflator.unit!r} sieht nicht nach einem Preisindex (Basisjahr=100) aus — "
            "passt der Deflator fachlich (z. B. VPI 61111-0001 für Verbraucherpreise)?"
        )
    if target.freq != deflator.freq:
        raise CombineError(
            f"Zeitbasis-Mismatch: Ziel ist {target.freq}, Deflator ist {deflator.freq}.",
            kind="time_mismatch",
            hint="Deflator in passender Frequenz fetchen (VPI: 61111-0001 jährlich; monatlich "
            "61111-0002 via `fetch --keep-duplicates`, dann hier --deflator-unit '2020=100').",
        )
    if deflator.has_region and deflator.df.get_column("region_code").n_unique() > 1:
        raise CombineError(
            "Deflator enthält mehrere Regionen — erwartet wird EINE (nationale) Indexreihe.",
            kind="input",
            hint="--deflator-filter region_code=DG (oder die nationale VPI-Tabelle fetchen).",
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
            f"Basisjahr {base_year} liegt nicht im Deflator ({year_min}–{year_max}).",
            kind="base_year",
            hint="Deflator mit --startyear weiter zurück fetchen oder anderes Basisjahr wählen.",
        )
    if base_rows.get_column("value").null_count():
        raise CombineError(
            f"Basisjahr {base_year}: Deflator enthält fehlende Werte (Marker) — keine Basis bildbar.",
            kind="base_year",
        )
    expected_periods = _PERIODS_PER_YEAR.get(deflator.freq)
    if expected_periods is not None and base_rows.height != expected_periods:
        raise CombineError(
            f"Basisjahr {base_year}: Deflator hat {base_rows.height} statt {expected_periods} "
            f"Perioden (freq {deflator.freq}) — die Basis wäre kein echtes Jahresmittel.",
            kind="base_year",
            hint="Deflator über das volle Basisjahr fetchen oder ein vollständig abgedecktes Basisjahr wählen.",
        )
    # Auch einzelne Basisperioden müssen gültig sein: ein Monatswert 0
    # verschwindet sonst in einem endlichen, von 0 verschiedenen Jahresmittel.
    if base_rows.filter((pl.col("value") == 0) | ~pl.col("value").is_finite()).height:
        raise CombineError(
            f"Basisjahr {base_year}: Deflator enthält 0 oder nicht-finite Periodenwerte — keine gültige Basis.",
            kind="base_year",
        )
    base_value = base_rows.get_column("value").mean()
    if base_value == 0 or not math.isfinite(base_value):
        raise CombineError(
            f"Basisjahr {base_year}: Deflator-Basiswert ist {base_value} — keine gültige Basis.",
            kind="base_year",
        )

    # Abdeckung nur für Perioden mit tatsächlichem Nominalwert verlangen —
    # Marker-Zeilen (z. B. `...`-Zukunftsmonate) bleiben ohnehin null und
    # dürfen keinen unerfüllbaren Coverage-Fail erzwingen.
    target_times = target.df.filter(pl.col("value").is_not_null()).select(time_key).unique()
    # 0/NaN/inf im Deflator ist kein Abdeckungs-, sondern ein Datenproblem:
    # Division ergäbe inf/NaN mit Exit 0 — hart failen, auch mit --allow-partial.
    invalid = deflator.df.filter(
        pl.col("value").is_not_null()
        & ((pl.col("value") == 0) | pl.col("value").is_nan() | pl.col("value").is_infinite())
    ).select(time_key).unique()
    invalid_matched = target_times.join(invalid, on=time_key, how="semi").sort(time_key)
    if invalid_matched.height:
        raise CombineError(
            f"Deflator hat 0 oder nicht-finite Werte in {invalid_matched.height} Ziel-Periode(n) "
            f"(z. B. {invalid_matched.head(10).get_column(time_key).to_list()}) — "
            "real_value würde inf/NaN.",
            kind="deflator_invalid",
            hint="Deflator-Daten prüfen (ein Preisindex ist nie 0) — vermutlich falsche Measure/Unit gewählt.",
        )
    covered = deflator.df.filter(pl.col("value").is_not_null()).select(time_key).unique()
    missing = target_times.join(covered, on=time_key, how="anti").sort(time_key)
    if missing.height and not allow_partial:
        raise CombineError(
            f"Deflator-Abdeckung verletzt: {missing.height} Ziel-Perioden ohne Deflator-Wert "
            f"(z. B. {missing.head(10).get_column(time_key).to_list()}; Deflator: {year_min}–{year_max}).",
            kind="deflator_coverage",
            hint="Deflator über den vollen Zielzeitraum fetchen — oder --allow-partial: "
            "real_value bleibt dort null und wird gezählt.",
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

    real_label = f"{target.unit or ''} (real, Basisjahr {base_year})".strip()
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


# ---------------------------------------------------------------------------
# 7.3 Indexierung
# ---------------------------------------------------------------------------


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
    """Reihe(n) auf Basisjahr = 100 indexieren (§7.3).

    Gruppen-konsistent: jede Reihe (region_code × verbleibende Dimensionen)
    wird auf IHREN Basisjahres-Wert indexiert. Bei sub-jährlichen Reihen ist
    die Basis der Mittelwert des Basisjahres (VPI-Konvention). Fail loud:
    Basisjahr fehlt in einer Gruppe, Basiswert null/Marker oder 0.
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

    # Kardinalität wie bei join/deflate: Duplikate (z. B. ein --keep-duplicates-
    # Artefakt der VPI-Veränderungsraten) würden sonst still in die Basis gemittelt.
    _check_unique_key(df, [*group_cols, "time_start"], "target")

    groups = df.select(group_cols).unique()
    base_rows = df.filter(pl.col("year") == base_year)
    year_min, year_max = df.get_column("year").min(), df.get_column("year").max()

    missing_groups = groups.join(base_rows.select(group_cols).unique(), on=group_cols, how="anti", nulls_equal=True)
    if missing_groups.height:
        detail = "alle Reihen" if dummy else f"{missing_groups.height} Reihen, z. B. {missing_groups.head(10).to_dicts()}"
        raise CombineError(
            f"Basisjahr {base_year} fehlt in der Reihe ({detail}; Daten: {year_min}–{year_max}).",
            kind="base_year",
            hint="Zeitraum mit --startyear erweitern oder existierendes Basisjahr wählen.",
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
            f"Basisjahr {base_year}: {bad.height} Reihen mit fehlendem (Marker), 0- oder "
            f"unvollständigem Basiswert (erwartet {expected_periods} Periode(n) bei freq "
            f"{target.freq}) — keine Indexierung auf kaputte Basis. Betroffen: "
            f"{bad.select(*group_cols, '_base', '_nulls', '_count').head(10).to_dicts()}",
            kind="base_year",
            hint="Anderes, vollständig abgedecktes Basisjahr wählen — oder mit --filter DIM=CODE "
            "auf die gewünschten Reihen einschränken (--filter ist eine Include-Liste; "
            "zum Ausschließen einzelner Reihen vorab in polars filtern).",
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
                "base": "Jahresmittel des Basisjahres" if target.freq != "A" else "Wert des Basisjahres",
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

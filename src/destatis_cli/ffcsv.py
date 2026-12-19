"""Parser für das GENESIS-ffcsv-Format (flat file CSV).

Formatdetails sind live gegen die API verifiziert, siehe spike/FINDINGS.md.
Der Output folgt dem kanonischen Long-Schema aus docs/DECISIONS.md §6.1:

    source, table_code,
    region_code, region_label,
    time_start, freq, year, time_label,
    <DIM_CODE>, <DIM_CODE>_label, ...,
    measure_code, measure_label, value, unit, flag

Fail-loud-Prinzip: unbekannte time_codes, nicht parsbare Werte, uneinheitliche
Variablenspalten, Key-Duplikate (PREIS1-Landmine), nicht erkannte Perioden-
Variablen und AGS-artige Dimensionen ohne erkannte Region sind Fehler, keine
stillen Reparaturen. Polars-interne Fehler werden auf :class:`FfcsvError`
gemappt, damit die CLI den JSON-Fehler-Contract (§6.5) einhalten kann.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import polars as pl

#: Marker im value-Feld statt Zahl → value=null + flag=<Marker>.
#: Bedeutungen (amtliche Zeichenliste): "-" nichts vorhanden, "..." Angabe
#: fällt später an, "." unbekannt/geheimzuhalten, "/" kein Nachweis sinnvoll,
#: "x" Nachweis nicht sinnvoll/gesperrt.
VALUE_MARKERS = ("-", "...", ".", "/", "x")

#: Perioden-Variablen: werden in time_start/freq gefaltet, nicht als Dimension geführt.
MONTH_VARIABLE = "MONAT"
QUARTER_VARIABLE = "QUARTG"
HALFYEAR_VARIABLE = "HALBJA"
PERIOD_VARIABLES = (MONTH_VARIABLE, QUARTER_VARIABLE, HALFYEAR_VARIABLE)

#: Als regionale Dimension erkannte Variablen (destatis + GEO*-Familie der
#: Zensus-/Regionalstatistik-Portale; erweiterbar — unbekannte AGS-artige
#: Dimensionen failen laut, s. _guard_unrecognized_dimensions).
REGION_VARIABLES = (
    "DINSG", "DLAND", "REGBEZ", "KREISE", "GEMEIN",
    "GEODL", "GEOBL", "GEORB", "GEOLK", "GEOGM", "GEOVB",
)

#: Sentinel für leere attribute_codes („Insgesamt"-Zeilen).
TOTAL_CODE = "_TOTAL"

_ZIP_MEMBER_RE = re.compile(r"^(?P<code>.+?)_\d+_(?P<lang>[a-z]{2})_flat\.csv$")
_DIM_COL_RE = re.compile(r"^(\d+)_variable_code$")
#: Ausprägungs-Codes, die nach einer (nicht registrierten) Perioden-Variable aussehen.
_PERIODISH_ATTR_RE = r"^(?:MONAT|QUART|HALBJ|WOCHE|KW)\d+$"
#: Ausprägungs-Codes, die nach Regionalschlüsseln (AGS 2/5/8) aussehen.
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
    """Strukturfehler im ffcsv-Input (fail loud)."""


class DuplicateKeyError(FfcsvError):
    """Mehrere Zeilen mit identischem vollem Key (z. B. PREIS1-Landmine in 61111-*)."""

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
    #: Dimension → Measures, die nicht nach ihr gegliedert sind (Spalte dort null)
    ungrouped_measures: dict[str, list[str]] = field(default_factory=dict)
    #: Merkmalsgruppen, die Ebenen EINER Hierarchie sind (je Zeile genau eine gesetzt)
    hierarchy_levels: list[list[str]] = field(default_factory=list)


def parse_ffcsv(
    source: bytes | str | Path,
    *,
    language: str | None = None,
    table_code: str | None = None,
    source_name: str = "destatis",
    on_duplicate: Literal["error", "keep"] = "error",
) -> ParsedTable:
    """Parst eine ffcsv-Antwort (ZIP-Bytes, ZIP-/CSV-Datei) ins kanonische Long-Schema.

    Args:
        source: ZIP-Bytes wie von ``data/tablefile`` geliefert, oder Pfad zu
            einer ZIP-/CSV-Datei.
        language: Sprache des Abrufs; steuert das Dezimaltrennzeichen
            (de → Komma, en → Punkt). Wird, wenn möglich, aus dem
            ZIP-Membernamen abgeleitet; Default ``de``.
        table_code: Tabellencode (z. B. ``43312-0001``); wird, wenn möglich,
            aus dem ZIP-Membernamen abgeleitet.
        source_name: Wert der ``source``-Spalte (Portal-Kürzel).
        on_duplicate: ``error`` (Default) → :class:`DuplicateKeyError` bei
            Zeilen mit identischem vollem Key; ``keep`` → Duplikate behalten
            und in ``n_duplicate_key_rows`` ausweisen.
    """
    raw, table_code, language = _load_bytes(source, table_code, language)
    if language is None:
        language = "de"

    if raw[:3] == b"\xef\xbb\xbf":  # UTF-8-BOM strippen statt die Datei zu decodieren
        raw = raw[3:]
    try:
        # quote_char=None: ffcsv ist unquoted — Labels dürfen `"` enthalten.
        df = pl.read_csv(raw, separator=";", infer_schema_length=0, quote_char=None)
    except pl.exceptions.PolarsError as exc:
        raise FfcsvError(f"ffcsv: CSV nicht lesbar: {exc}") from exc

    missing = [c for c in _FIXED_COLUMNS if c not in df.columns]
    if missing:
        raise FfcsvError(f"ffcsv: erwartete Spalten fehlen: {missing} (Header: {df.columns[:6]}…)")

    statistics_code = _single_value(df, "statistics_code")
    statistics_label = _single_value(df, "statistics_label")
    time_code = _single_value(df, "time_code")

    variables = _collect_variables(df)
    period_vars = [v for v in variables if v[1] in PERIOD_VARIABLES]
    if len(period_vars) > 1:
        raise FfcsvError(
            f"ffcsv: mehrere Perioden-Variablen ({[v[1] for v in period_vars]}) — Form unbekannt, bitte Tabelle als Fixture melden."
        )

    time_start, year, freq, time_label = _time_expressions(time_code, period_vars)

    region = next((v for v in variables if v[1] in REGION_VARIABLES), None)
    hierarchy = _hierarchy_blocks(variables)
    for v in [*period_vars, *([region] if region else [])]:
        if v[0] in hierarchy:
            raise FfcsvError(
                f"ffcsv: {v[1]} teilt Block {v[0]} mit {hierarchy[v[0]]} — Form unbekannt, "
                "bitte Tabelle als Fixture melden."
            )
    dims = [v for v in variables if v is not region and v not in period_vars]
    _guard_unrecognized_dimensions(df, dims, region)

    value, flag = _value_expressions(language)

    code_expr = lambda idx, var: (  # noqa: E731 — kurze lokale Helfer
        # Zeile gehört nicht zu diesem Merkmal (Block leer oder andere
        # Hierarchie-Ebene) → null, nicht _TOTAL
        pl.when(_has_variable(idx, var))
        .then(pl.col(f"{idx}_variable_attribute_code").fill_null("").replace("", TOTAL_CODE))
        .otherwise(pl.lit(None, dtype=pl.String))
    )
    label_expr = lambda idx, var: (  # noqa: E731
        pl.when(_has_variable(idx, var))
        .then(pl.col(f"{idx}_variable_attribute_label"))
        .otherwise(pl.lit(None, dtype=pl.String))
    )

    columns: list[pl.Expr] = [
        pl.lit(source_name).alias("source"),
        pl.lit(table_code, dtype=pl.String).alias("table_code"),
        (code_expr(region[0], region[1]) if region else pl.lit(None, dtype=pl.String)).alias("region_code"),
        (label_expr(region[0], region[1]) if region else pl.lit(None, dtype=pl.String)).alias("region_label"),
        time_start.alias("time_start"),
        pl.lit(freq).alias("freq"),
        year.alias("year"),
        time_label.alias("time_label"),
    ]
    for idx, var_code, _ in dims:
        columns.append(code_expr(idx, var_code).alias(var_code))
        columns.append(label_expr(idx, var_code).alias(f"{var_code}_label"))
    columns += [
        pl.col("value_variable_code").alias("measure_code"),
        pl.col("value_variable_label").alias("measure_label"),
        value.alias("value"),
        pl.col("value_unit").alias("unit"),
        flag.alias("flag"),
    ]

    try:
        # _value_raw reist einmalig mit, damit die Validierung unten keine
        # zweite Auswertung der value-Expressions braucht.
        out = df.select([*columns, pl.col("value").str.strip_chars().alias("_value_raw")])
    except pl.exceptions.PolarsError as exc:
        raise FfcsvError(
            f"ffcsv: Normalisierung fehlgeschlagen (unerwartete Zeit-/Perioden-Werte?): {exc}"
        ) from exc

    bad = (
        out.filter(pl.col("flag").is_null() & pl.col("value").is_null())
        .get_column("_value_raw")
        .unique()
    )
    if len(bad):
        raise FfcsvError(
            f"ffcsv: nicht parsbare value-Einträge (weder Zahl noch bekannter Marker "
            f"{list(VALUE_MARKERS)}): {bad.head(10).to_list()}"
        )
    out = out.drop("_value_raw")

    if out.get_column("time_start").null_count():
        raise FfcsvError(
            "ffcsv: time_start konnte nicht für alle Zeilen abgeleitet werden "
            "(unerwartete Perioden-Codes? erwartet MONATnn / QUARTn / HALBJHn)"
        )

    key = ["time_start", "region_code", *[v[1] for v in dims], "measure_code", "unit"]
    if region is None:
        key.remove("region_code")
    dup_mask = pl.struct(key).is_duplicated()
    duplicates = out.filter(dup_mask)
    if duplicates.height and on_duplicate == "error":
        raise DuplicateKeyError(
            f"ffcsv: {duplicates.height} Zeilen mit identischem Key {key} — "
            "in ffcsv ununterscheidbare Measures (bekannter Fall: VPI-Veränderungsraten "
            "in 61111-*). Abruf einschränken oder on_duplicate='keep' + manuell prüfen.",
            duplicates.sort(key).head(10),
        )

    ungrouped_measures = {}
    for idx, var_code, _ in [*dims, *([region] if region else [])]:
        if idx in hierarchy:  # Ebenen-Spalten sind per Konstruktion teils null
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
                    raise FfcsvError(f"ffcsv-ZIP: genau 1 Datei erwartet, gefunden: {names}")
                member = names[0]
                raw = zf.read(member)
        except zipfile.BadZipFile as exc:
            raise FfcsvError(f"ffcsv: ZIP-Antwort nicht lesbar: {exc}") from exc
        if m := _ZIP_MEMBER_RE.match(member):
            table_code = table_code or m["code"]
            # Die Sprache im Membernamen ist die Wahrheit über den Dateiinhalt
            # (bestimmt das Dezimaltrennzeichen). Die API liefert bei ungültigem
            # language-Parameter stillschweigend Deutsch → Mismatch = fail loud.
            if language is not None and language != m["lang"]:
                raise FfcsvError(
                    f"ffcsv: language={language!r} angefordert, aber die API lieferte "
                    f"eine {m['lang']!r}-Datei ({member}) — nur de/en werden unterstützt."
                )
            language = m["lang"]
    return raw, table_code, language


def _single_value(df: pl.DataFrame, column: str) -> str:
    values = df.get_column(column).unique()
    if len(values) != 1:
        raise FfcsvError(
            f"ffcsv: Spalte {column!r} sollte konstant sein, enthält aber {values.head(5).to_list()}…"
        )
    return values[0]


def _collect_variables(df: pl.DataFrame) -> list[tuple[int, str, str]]:
    """Liefert (index, variable_code, variable_label) je Merkmal.

    Ein Block kann mehrere Merkmale tragen: Hierarchie-Tabellen (61111-0004:
    COICOP-Ebenen CC13A2…CC13A5) schreiben je Zeile das Merkmal ihrer Ebene in
    denselben Block. Jedes Merkmal wird eine eigene Spalte, gefüllt nur in den
    Zeilen seiner Ebene. Leere Blockzellen = Measure nicht nach dem Merkmal
    gegliedert (85111-0004: Summen-Measures ohne WZ08U1).
    """
    indices = sorted(int(m[1]) for c in df.columns if (m := _DIM_COL_RE.match(c)))
    if not indices:
        raise FfcsvError("ffcsv: keine *_variable_code-Spalten gefunden")
    variables = []
    for idx in indices:
        for suffix in ("variable_label", "variable_attribute_code", "variable_attribute_label"):
            if f"{idx}_{suffix}" not in df.columns:
                raise FfcsvError(f"ffcsv: Spalte {idx}_{suffix} fehlt")
        pairs = (
            df.select(pl.col(f"{idx}_variable_code").alias("code"), pl.col(f"{idx}_variable_label").alias("label"))
            .filter(pl.col("code").is_not_null() & (pl.col("code") != ""))
            .unique(maintain_order=True)
        )
        if pairs.get_column("code").is_duplicated().any():
            raise FfcsvError(
                f"ffcsv: Merkmal in Block {idx} mit uneinheitlichen Labels: {pairs.head(5).rows()}"
            )
        if not pairs.height:
            raise FfcsvError(f"ffcsv: Block {idx} enthält kein Merkmal")
        variables += [(idx, code, label) for code, label in sorted(pairs.rows())]
    codes = [v[1] for v in variables]
    if repeated := sorted({c for c in codes if codes.count(c) > 1}):
        raise FfcsvError(
            f"ffcsv: Variable(n) {repeated} stehen in mehreren Merkmalsblöcken — Form unbekannt, "
            "bitte Tabelle als Fixture melden."
        )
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
    """Fail loud, wenn eine „normale" Dimension in Wahrheit Periode oder Region ist.

    Beides würde sonst still das kanonische Schema vergiften: eine nicht
    erkannte Perioden-Variable ließe freq='A' und time_start=1.1. für
    sub-jährliche Daten stehen; eine nicht erkannte Region ließe region_code
    leer und SKILL-konforme Joins liefen auf einem Null-Key ins Leere.
    """
    for idx, var_code, _ in dims:
        attrs = df.filter(_has_variable(idx, var_code)).get_column(f"{idx}_variable_attribute_code")
        non_empty = attrs.filter(attrs.is_not_null() & (attrs != ""))
        if not len(non_empty):
            continue
        if non_empty.str.contains(_PERIODISH_ATTR_RE).any():
            raise FfcsvError(
                f"ffcsv: Variable {var_code!r} sieht nach einer Perioden-Variable aus "
                f"(Ausprägungen wie {non_empty.head(3).to_list()}), wird aber nicht als "
                f"solche erkannt (bekannt: {list(PERIOD_VARIABLES)}) — freq/time_start "
                "wären falsch. Bitte Tabelle als Fixture melden."
            )
        if region is None and non_empty.str.contains(_AGS_ATTR_RE).all():
            raise FfcsvError(
                f"ffcsv: Variable {var_code!r} sieht nach Regionalschlüsseln (AGS) aus "
                f"(Ausprägungen wie {non_empty.head(3).to_list()}), wird aber nicht als "
                f"Region erkannt (bekannt: {list(REGION_VARIABLES)}) — region_code bliebe "
                "leer und regionale Joins liefen ins Leere. Bitte Tabelle als Fixture melden."
            )


def _time_expressions(
    time_code: str, period_vars: list[tuple[int, str, str]]
) -> tuple[pl.Expr, pl.Expr, str, pl.Expr]:
    """(time_start, year, freq, time_label) — Ableitung s. FINDINGS §6.

    time_label ist das menschenlesbare Perioden-Label pro Zeile: Jahr („2024"),
    Periode + Jahr („Februar 2026", „2. Quartal 2024") oder Stichtagsdatum —
    NICHT das konstante Achsen-Label („Jahr") aus der ffcsv-Spalte.
    """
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
            raise FfcsvError("ffcsv: STAG-Zeitbasis mit Perioden-Variable — Form unbekannt")
        # Stichtag (z. B. 2023-12-31): time_start = Stichtag selbst, freq A.
        # Für Joins mit Jahresreihen `year` verwenden (DECISIONS §6.1).
        time_start = pl.col("time").str.strptime(pl.Date, "%Y-%m-%d", strict=True)
        return time_start, time_start.dt.year(), "A", pl.col("time")

    raise FfcsvError(
        f"ffcsv: time_code {time_code!r} wird noch nicht unterstützt (bekannt: JAHR, STAG)"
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

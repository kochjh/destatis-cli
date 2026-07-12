"""``find`` und ``metadata``: Discovery-Schicht (finden → verstehen → abrufen).

Beide Kommandos normalisieren die GENESIS-Payloads in kompakte, agent-lesbare
JSON-Strukturen: Codes zuerst, Labels whitespace-bereinigt, keine verschachtelten
Envelope-Details. ``find`` funktioniert auch ohne Account (GAST), ``metadata``
braucht Registrierung.
"""

from __future__ import annotations

from destatis_cli.client import LICENSE, GenesisClient
from destatis_cli.client import clean_text as _clean


def _normalize_items(items: list[dict] | None) -> list[dict]:
    """GENESIS-Objektlisten → [{code, title[, time]}] (Whitespace kollabiert)."""
    normalized = []
    for item in items or []:
        entry = {"code": item.get("Code"), "title": _clean(item.get("Content"))}
        if time := _clean(item.get("Time")):
            entry["time"] = time
        normalized.append(entry)
    return normalized


def find_objects(
    client: GenesisClient,
    term: str,
    *,
    category: str = "all",
    pagelength: int = 20,
    language: str = "de",
) -> dict:
    """``find/find`` normalisiert: {tables, statistics, variables, cubes}."""
    payload = client.request_json(
        "find", "find", term=term, category=category, pagelength=pagelength, language=language
    )

    return {
        "term": term,
        "tables": _normalize_items(payload.get("Tables")),
        "statistics": _normalize_items(payload.get("Statistics")),
        "variables": _normalize_items(payload.get("Variables")),
        "cubes": _normalize_items(payload.get("Cubes")),
        "license": LICENSE,
        "copyright": payload.get("Copyright"),
    }


def list_tables(
    client: GenesisClient,
    selection: str,
    *,
    area: str = "all",
    pagelength: int = 50,
    language: str = "de",
) -> dict:
    """``catalogue/tables`` normalisiert: Tabellen zu einem Selektionsmuster.

    ``selection`` unterstützt ``*``-Wildcards; ``43312*`` listet damit auch
    alle Tabellen einer Statistik (ersetzt ``tables2statistic``).
    """
    payload = client.request_json(
        "catalogue", "tables",
        selection=selection, area=area, pagelength=pagelength, language=language,
    )
    return {
        "selection": selection,
        "tables": _normalize_items(payload.get("List")),
        "license": LICENSE,
        "copyright": payload.get("Copyright"),
    }


def table_metadata(
    client: GenesisClient,
    name: str,
    *,
    area: str = "all",
    language: str = "de",
    raw: bool = False,
) -> dict:
    """``metadata/table`` normalisiert: Variablen (mit Achse + Wertezahl) und Measures.

    Heuristiken (live verifiziert): Wert-Merkmale tragen ``Values == -1``
    (keine Ausprägungen, sondern Kennzahlen); die Zeitvariable (JAHR/STAG)
    steht auf der ``Subtitel``-Achse und ist kein Measure.
    """
    payload = client.request_json("metadata", "table", name=name, area=area, language=language)
    obj = payload.get("Object") or {}

    if raw:
        return {"table": name, "object": obj, "copyright": payload.get("Copyright")}

    statistic: dict | None = None
    time_variables: list[dict] = []
    variables: list[dict] = []
    measures: list[dict] = []

    def walk(node: dict, axis: str) -> None:
        nonlocal statistic
        code, label = node.get("Code"), _clean(node.get("Content"))
        values = node.get("Values")
        values = int(values) if values not in (None, "") else None
        if node.get("Type") == "Statistik":
            statistic = {"code": code, "label": label}
        elif axis == "subtitle":
            # Zeit-Hierarchie erhalten: z. B. JAHR mit darunter HALBJA
            # (halbjährliche Tabellen wie 61243-*)
            time_variables.append({"code": code, "label": label})
        elif values == -1:
            measures.append({"code": code, "label": label})
        else:
            variables.append({"code": code, "label": label, "values": values, "axis": axis})
        for child in node.get("Structure") or []:
            walk(child, axis)

    structure = obj.get("Structure") or {}
    for key, axis in (
        ("Head", "head"),
        ("Columns", "columns"),
        ("Rows", "rows"),
        ("Subtitel", "subtitle"),
        ("Subheading", "subheading"),
    ):
        nodes = structure.get(key)
        for node in nodes if isinstance(nodes, list) else ([nodes] if nodes else []):
            walk(node, axis)

    time = obj.get("Time") or {}
    return {
        "table": obj.get("Code") or name,
        "title": _clean(obj.get("Content")),
        "statistic": statistic,
        "time": {"from": time.get("From"), "to": time.get("To"), "variables": time_variables},
        "updated": _clean(obj.get("Updated")),
        "variables": variables,
        "measures": measures,
        "license": LICENSE,
        "copyright": payload.get("Copyright"),
    }

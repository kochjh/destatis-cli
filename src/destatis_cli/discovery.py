"""Search tables and describe their structure (``find``, ``tables``, ``metadata``)."""

from __future__ import annotations

from destatis_cli.client import LICENSE, GenesisClient, GenesisError
from destatis_cli.client import clean_text as _clean

_FIND_CATEGORIES = {
    "tables": "Tables",
    "statistics": "Statistics",
    "variables": "Variables",
    "cubes": "Cubes",
}

# Time variables are not always on the subtitle axis, e.g. in 81000-*.
_TIME_CODES = frozenset({"JAHR", "STAG"})

# GENESIS search finds terms with umlauts only in transliterated form.
_TRANSLITERATION = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})


def _normalize_items(items: list[dict] | None) -> list[dict]:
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
    """Search GENESIS objects by term.

    ``all`` queries the categories one by one: the API's own ``category=all``
    misses hits, and parallel requests are limited per account.
    """
    if category != "all" and category not in _FIND_CATEGORIES:
        raise GenesisError(
            f"Unknown search category {category!r}.",
            hint=f"Allowed: all, {', '.join(_FIND_CATEGORIES)}.",
        )

    result = {
        "term": term,
        **{name: [] for name in _FIND_CATEGORIES},
        "license": LICENSE,
        "copyright": None,
    }
    if (query := term.translate(_TRANSLITERATION)) != term:
        result["searched_as"] = query
    categories = _FIND_CATEGORIES if category == "all" else (category,)
    for name in categories:
        payload = client.request_json(
            "find", "find", term=query, category=name, pagelength=pagelength, language=language
        )
        result[name] = _normalize_items(payload.get(_FIND_CATEGORIES[name]))
        if payload.get("Copyright"):
            result["copyright"] = payload["Copyright"]
    return result


def list_tables(
    client: GenesisClient,
    selection: str,
    *,
    area: str = "all",
    pagelength: int = 50,
    language: str = "de",
) -> dict:
    """List tables whose code matches ``selection`` (``*`` as wildcard)."""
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
    """Describe a table's variables, measures and time coverage.

    The API marks measures with ``Values == -1``.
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
        elif axis == "subtitle" or code in _TIME_CODES:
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
    time_variables = list({v["code"]: v for v in time_variables}.values())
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

"""``catalog``: kuratierter Tabellen-Katalog — der Discovery-Layer für den Cold-Start.

Die GENESIS-Volltextsuche (``find``) verlangt deutsche, amtliche Begriffe.
Der Katalog löst das: handverlesene Tabellen mit Klartext-Beschreibung (DE+EN),
Themenclustern und Regionalebene. Statische Daten im Paket → funktioniert
offline und ohne Account. ``find``/``tables`` bleiben der Weg zu allem,
was nicht im Katalog steht.
"""

from __future__ import annotations

import json
import re
from importlib.resources import files

from destatis_cli.client import LICENSE, GenesisError


class UnknownTopicError(GenesisError):
    """Unbekanntes ``--topic`` — Exit 3 wie „nicht gefunden" (§6.5-Contract).

    Bewusst typisiert statt ``KeyError``: ein ``KeyError`` aus defektem
    Katalog-JSON soll als Bug auffliegen, nicht als „Thema unbekannt".
    """

    exit_code = 3
    kind = "unknown_topic"


def _load() -> dict:
    return json.loads(files("destatis_cli.data").joinpath("catalog.json").read_text("utf-8"))


def catalog_overview() -> dict:
    """Themen + Zählung — Einstiegspunkt ohne Argumente."""
    data = _load()
    counts: dict[str, int] = {}
    for table in data["tables"]:
        for topic in table["topics"]:
            counts[topic] = counts.get(topic, 0) + 1
    return {
        "topics": [
            {"topic": topic, "description": desc, "tables": counts.get(topic, 0)}
            for topic, desc in data["topics"].items()
        ],
        "total_tables": len(data["tables"]),
        "curated_at": data["_meta"]["curated_at"],
        "note": "Kuratierte Auswahl (destatis). Alles andere: `destatis find <begriff>` (deutsche Suchbegriffe!) oder `destatis tables '<selection>*'`.",
        "license": LICENSE,
    }


def catalog_entries(*, topic: str | None = None, search: str | None = None) -> dict:
    """Katalogeinträge, gefiltert nach Thema und/oder Volltext (code/title/de/en)."""
    data = _load()
    tables = data["tables"]
    if topic:
        known = set(data["topics"])
        if topic not in known:
            raise UnknownTopicError(f"Unbekanntes Thema {topic!r}. Bekannt: {sorted(known)}")
        tables = [t for t in tables if topic in t["topics"]]
    if search:
        # Jedes Wort muss als Wortanfang vorkommen (irgendwo im Eintrag):
        # „real wage" findet „Real … wage index", „wage" nicht „Sewage gas".
        patterns = [re.compile(r"\b" + re.escape(w), re.IGNORECASE) for w in search.split()]
        tables = [
            t for t in tables
            if all(
                any(p.search(str(t[k])) for k in ("code", "title", "de", "en")) for p in patterns
            )
        ]
    note = "Zeitabdeckung = Stand der Kuratierung; `destatis metadata <code>` liefert die aktuelle Wahrheit."
    if search and not tables:
        note = (
            f"Keine Treffer in der kuratierten Auswahl ({len(data['tables'])} Tabellen). Weiter mit "
            "`destatis find <deutscher Begriff>` (Volltextsuche über alles)."
        )
    return {
        "topic": topic,
        "search": search,
        "tables": tables,
        "curated_at": data["_meta"]["curated_at"],
        "note": note,
        "license": LICENSE,
    }

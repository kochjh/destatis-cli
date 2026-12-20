"""Curated selection of tables with German and English descriptions.

GENESIS search only understands official German terms; the catalog offers an
offline starting point.
"""

from __future__ import annotations

import json
import re
from importlib.resources import files

from destatis_cli.client import LICENSE, GenesisError


class UnknownTopicError(GenesisError):
    exit_code = 3
    kind = "unknown_topic"


def _load() -> dict:
    return json.loads(files("destatis_cli.data").joinpath("catalog.json").read_text("utf-8"))


def catalog_overview() -> dict:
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
        "note": "Curated selection. For everything else use `destatis find <German term>` or `destatis tables '<code>*'`.",
        "license": LICENSE,
    }


def catalog_entries(*, topic: str | None = None, search: str | None = None) -> dict:
    """Filter the catalog by topic and/or search words."""
    data = _load()
    tables = data["tables"]
    if topic:
        known = set(data["topics"])
        if topic not in known:
            raise UnknownTopicError(f"Unknown topic {topic!r}. Available: {sorted(known)}")
        tables = [t for t in tables if topic in t["topics"]]
    if search:
        # Match word starts only, so that "wage" does not find "Sewage gas".
        patterns = [re.compile(r"\b" + re.escape(w), re.IGNORECASE) for w in search.split()]
        tables = [
            t for t in tables
            if all(
                any(p.search(str(t[k])) for k in ("code", "title", "de", "en")) for p in patterns
            )
        ]
    note = "Time coverage as of the curation date; `destatis metadata <code>` shows the current state."
    if search and not tables:
        note = (
            f"No match in the curated selection ({len(data['tables'])} tables). Search all tables "
            "with `destatis find <German term>`."
        )
    return {
        "topic": topic,
        "search": search,
        "tables": tables,
        "curated_at": data["_meta"]["curated_at"],
        "note": note,
        "license": LICENSE,
    }

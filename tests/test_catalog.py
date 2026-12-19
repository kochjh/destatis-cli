"""Tests für den kuratierten Katalog: Datenqualität + Filterlogik."""

import json
import re

import pytest
from typer.testing import CliRunner

from destatis_cli.catalog import UnknownTopicError, _load, catalog_entries, catalog_overview

TABLE_CODE = re.compile(r"^\d{5}-\d{4}$")


def test_catalog_data_quality():
    data = _load()
    codes = [t["code"] for t in data["tables"]]
    assert len(codes) == len(set(codes)), "Doppelte Tabellencodes im Katalog"
    known_topics = set(data["topics"])
    for t in data["tables"]:
        assert TABLE_CODE.match(t["code"]), f"Ungültiger Code: {t['code']}"
        assert set(t["topics"]) <= known_topics, f"Unbekanntes Thema in {t['code']}"
        assert t["de"] and t["en"], f"Beschreibung fehlt: {t['code']}"
        assert t["region"] in ("DE", "BL", "KRS"), f"Unbekannte Regionalebene: {t['code']}"
        assert t["freq"] in ("A", "Q", "M", "H"), f"Unbekannte Frequenz: {t['code']}"


def test_overview_counts():
    overview = catalog_overview()
    assert overview["total_tables"] >= 40
    energie = next(t for t in overview["topics"] if t["topic"] == "energie")
    assert energie["tables"] >= 10


def test_topic_filter():
    result = catalog_entries(topic="bevoelkerung")
    assert result["tables"]
    assert all("bevoelkerung" in t["topics"] for t in result["tables"])


def test_search_filter_matches_english_too():
    result = catalog_entries(search="heat pump")
    assert any(t["code"] == "31111-0005" for t in result["tables"])


def test_search_and_topic_combined():
    result = catalog_entries(topic="preise", search="vpi")
    assert all("preise" in t["topics"] for t in result["tables"])


def test_unknown_topic_raises():
    with pytest.raises(UnknownTopicError):
        catalog_entries(topic="quatsch")


def test_cli_catalog():
    from destatis_cli import cli

    runner = CliRunner()
    res = runner.invoke(cli.app, ["catalog"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["total_tables"] >= 40

    res = runner.invoke(cli.app, ["catalog", "--topic", "energie"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["tables"]

    res = runner.invoke(cli.app, ["catalog", "--topic", "gibtsnicht"])
    assert res.exit_code == 3


def test_catalog_search_matches_word_starts_and_all_words():
    codes = [t["code"] for t in catalog_entries(search="real wage")["tables"]]
    assert "62361-0010" in codes
    assert not any("Klärgas" in t["title"] for t in catalog_entries(search="wage")["tables"])
    empty = catalog_entries(search="beer")
    assert empty["tables"] == [] and "destatis find" in empty["note"]

"""Tests für find/metadata gegen eingefrorene Live-API-Fixtures."""

import json
from pathlib import Path

from conftest import FakeClient
from typer.testing import CliRunner

from destatis_cli.client import AuthError
from destatis_cli.discovery import find_objects, list_tables, table_metadata

FIXTURES = Path(__file__).parent / "fixtures" / "api"


def find_client(fixture: str) -> FakeClient:
    return FakeClient({("find", "find"): (FIXTURES / fixture).read_bytes()})


def test_find_normalizes_hits():
    client = find_client("find_stromerzeugung.json")
    result = find_objects(client, "stromerzeugung", category="tables", pagelength=10)
    assert client.requests[0][2]["category"] == "tables"
    tables = result["tables"]
    assert len(tables) == 9  # Fixture enthält 9 Treffer
    assert tables[0] == {
        "code": "42131-0002",
        "title": "Produktion im Verarbeitenden Gewerbe: Deutschland, Quartale, Güterverzeichnis (9-Steller)",
    }  # Newlines im Content sind kollabiert
    assert result["copyright"].startswith("©")
    assert result["license"].startswith("dl-de/by-2-0")


def test_find_empty_result_gives_empty_lists():
    result = find_objects(find_client("find_no_results.json"), "xyzzyqwertz")
    assert result["tables"] == []
    assert result["statistics"] == []
    assert result["variables"] == []
    assert result["cubes"] == []


def test_list_tables_normalizes_with_time_coverage():
    client = FakeClient(
        {("catalogue", "tables"): (FIXTURES / "catalogue_tables_43312.json").read_bytes()}
    )
    result = list_tables(client, "43312*", pagelength=50)
    assert client.requests[0][2]["selection"] == "43312*"
    assert result["tables"][0] == {
        "code": "43312-0001",
        "title": "Stromeinspeisende Anlagen, Nettonennleistung, Stromeinspeisung: Deutschland, Monate, Energieträger",
        "time": "Januar 2018 - März 2026",
    }
    assert all(t["code"].startswith("43312") for t in result["tables"])


def metadata_client() -> FakeClient:
    return FakeClient(
        {("metadata", "table"): (FIXTURES / "metadata_table_43312-0001.json").read_bytes()}
    )


def test_metadata_normalizes_structure():
    result = table_metadata(metadata_client(), "43312-0001")
    assert result["table"] == "43312-0001"
    assert result["statistic"]["code"] == "43312"
    assert result["time"]["from"] == "2018"
    assert result["time"]["to"] == "2026"
    assert [v["code"] for v in result["time"]["variables"]] == ["JAHR"]  # Zeitvariable ≠ Measure

    by_code = {v["code"]: v for v in result["variables"]}
    assert by_code["MONAT"]["axis"] == "columns"
    assert by_code["MONAT"]["values"] == 12
    assert by_code["ENRG07"]["axis"] == "rows"
    assert by_code["DINSG"]["axis"] == "head"

    measure_codes = {m["code"] for m in result["measures"]}
    assert measure_codes == {"ANL014", "LST013", "SPE001"}


def test_metadata_raw_passthrough():
    result = table_metadata(metadata_client(), "43312-0001", raw=True)
    assert result["object"]["Code"] == "43312-0001"
    assert "Structure" in result["object"]


def test_cli_find_and_metadata(patch_client):
    from destatis_cli import cli

    patch_client(
        FakeClient(
            {
                ("find", "find"): (FIXTURES / "find_stromerzeugung.json").read_bytes(),
                ("metadata", "table"): (FIXTURES / "metadata_table_43312-0001.json").read_bytes(),
            }
        )
    )
    runner = CliRunner()

    res = runner.invoke(cli.app, ["find", "stromerzeugung"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["tables"][0]["code"] == "42131-0002"

    res = runner.invoke(cli.app, ["metadata", "43312-0001"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["measures"]


def test_cli_metadata_auth_error_exit_4(patch_client):
    from destatis_cli import cli

    patch_client(FakeClient({("metadata", "table"): AuthError("nicht berechtigt")}))
    res = CliRunner().invoke(cli.app, ["metadata", "43312-0001"])
    assert res.exit_code == 4
    assert json.loads(res.stderr)["error"]["kind"] == "auth"

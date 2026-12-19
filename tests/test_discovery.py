"""Tests für find/metadata gegen eingefrorene Live-API-Fixtures."""

import json
from pathlib import Path

import pytest
from conftest import FakeClient
from typer.testing import CliRunner

from destatis_cli.client import AuthError, GenesisError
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


class CategoryClient(FakeClient):
    """API-Regression: all ist leer, Einzelkategorien haben Treffer."""

    def _post(self, service, method, params):
        self.requests.append((service, method, params))
        categories = {
            "tables": ("Tables", "43531-0002"),
            "statistics": ("Statistics", "43531"),
            "variables": ("Variables", "GAS006"),
            "cubes": ("Cubes", "43531BJ001"),
        }
        payload = {"Status": {"Code": 0}, "Copyright": "© Destatis"}
        if match := categories.get(params["category"]):
            key, code = match
            payload[key] = [{"Code": code, "Content": "Ein Treffer"}]
        return json.dumps(payload).encode()


def test_find_all_collects_fulltext_hits_from_each_category():
    client = CategoryClient()
    result = find_objects(client, "stromerzeugung", pagelength=7, language="en")
    assert {key: result[key][0]["code"] for key in ("tables", "statistics", "variables", "cubes")} == {
        "tables": "43531-0002", "statistics": "43531", "variables": "GAS006", "cubes": "43531BJ001",
    }
    assert result["copyright"] == "© Destatis"
    assert [params for _, _, params in client.requests] == [
        {"term": "stromerzeugung", "category": category, "pagelength": 7, "language": "en"}
        for category in ("tables", "statistics", "variables", "cubes")
    ]


@pytest.mark.parametrize("category", ["tables", "statistics", "variables", "cubes"])
def test_find_explicit_category_makes_one_request(category):
    client = CategoryClient()
    result = find_objects(client, "43312", category=category)
    assert len(client.requests) == 1
    assert len(result[category]) == 1
    assert all(result[key] == [] for key in ("tables", "statistics", "variables", "cubes") if key != category)


def test_find_all_propagates_category_errors():
    class FailingClient(CategoryClient):
        def _post(self, service, method, params):
            if params["category"] == "statistics":
                raise AuthError("Auth fehlgeschlagen")
            return super()._post(service, method, params)

    with pytest.raises(AuthError):
        find_objects(FailingClient(), "stromerzeugung")


def test_find_rejects_unknown_category_before_request():
    client = CategoryClient()
    with pytest.raises(GenesisError):
        find_objects(client, "stromerzeugung", category="typo")
    assert client.requests == []


def test_cli_default_find_uses_all_categories(patch_client):
    from destatis_cli.cli import app

    client = patch_client(CategoryClient())
    result = CliRunner().invoke(app, ["find", "stromerzeugung"])
    assert result.exit_code == 0, result.output
    assert all(json.loads(result.stdout)[key] for key in ("tables", "statistics", "variables", "cubes"))
    assert len(client.requests) == 4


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


def test_find_transliterates_umlauts():
    client = find_client("find_no_results.json")
    result = find_objects(client, "Fernwärme Größe", category="tables")
    assert client.requests[0][2]["term"] == "Fernwaerme Groesse"
    assert result["term"] == "Fernwärme Größe" and result["searched_as"] == "Fernwaerme Groesse"
    plain = find_client("find_no_results.json")
    assert "searched_as" not in find_objects(plain, "strom", category="tables")

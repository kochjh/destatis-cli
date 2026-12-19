"""Tests für fetch: Output-Contract (§6.3), Provenance, Pfade, Exit-Codes (§6.5)."""

import json
from pathlib import Path

import polars as pl
import pytest
from conftest import FakeClient
from typer.testing import CliRunner

from destatis_cli.client import (
    AuthError,
    GenesisError,
    JobPendingError,
    LimitError,
    NotFoundError,
    _raise_for_payload,
)
from destatis_cli.fetch import OutputFormat, _default_path, fetch_table

FIXTURES = Path(__file__).parent / "fixtures" / "ffcsv"
ZIP_BYTES = (FIXTURES / "tablefile_43312-0001_monthly_de.zip").read_bytes()

METADATA_ENVELOPE = json.dumps(
    {
        "Ident": {"Service": "metadata", "Method": "table"},
        "Status": {"Code": 0, "Content": "erfolgreich", "Type": "Information"},
        "Object": {
            "Code": "43312-0001",
            "Content": "Stromeinspeisende Anlagen,\nNettonennleistung",
            "Updated": "28.12.2022 17:05:14h",
        },
        "Copyright": "© Statistisches Bundesamt (Destatis), 2026",
    }
).encode()


def make_client(overrides: dict | None = None) -> FakeClient:
    responses = {
        ("data", "tablefile"): ZIP_BYTES,
        ("metadata", "table"): METADATA_ENVELOPE,
        **(overrides or {}),
    }
    return FakeClient(responses)


@pytest.fixture
def result(tmp_path):
    client = make_client()
    res = fetch_table(client, "43312-0001", startyear=2026, out=tmp_path / "out.parquet")
    return client, res


def test_summary_contract(result):
    _, res = result
    s = res.summary
    df = pl.read_parquet(res.output_file)
    assert s["source"] == "destatis"
    assert s["table"] == "43312-0001"
    assert s["title"] == "Stromeinspeisende Anlagen, Nettonennleistung"
    assert s["rows"] == df.height
    assert s["freq"] == "M"
    assert s["time_range"] == "2026–2026"
    assert {d["code"] for d in s["dimensions"]} == {"region_code", "ENRG07"}
    assert all({"code", "label", "unit"} <= m.keys() for m in s["measures"])
    assert set(s["flags_present"]) <= {"-", "...", ".", "/", "x"}
    assert s["license"].startswith("dl-de/by-2-0")
    assert s["retrieved_at"]
    assert len(s["preview"]) == 8


def test_summary_region_dimension_has_human_label(result):
    _, res = result
    region_dim = res.summary["dimensions"][0]
    assert region_dim["code"] == "region_code"
    # menschenlesbares Variablen-Label, nicht der rohe Code "DINSG"
    assert region_dim["label"] == "Deutschland insgesamt"


def test_provenance_travels_in_summary_and_parquet(result):
    _, res = result
    prov = res.summary["provenance"]
    assert prov["query"]["startyear"] == 2026
    assert prov["base_url"] == "fake://genesis"
    assert prov["tool"].startswith("destatis-cli ")
    assert prov["copyright"] == "© Statistisches Bundesamt (Destatis), 2026"
    assert prov["metadata_updated"] == "28.12.2022 17:05:14h"  # API-„Stand" (§6.4)
    # Parquet-KV-Metadata: klebt an der Datei
    metadata = pl.read_parquet_metadata(res.output_file)
    stored = json.loads(metadata["destatis_cli_provenance"])
    assert stored == prov


def test_output_file_readable_roundtrip(result):
    _, res = result
    df = pl.read_parquet(res.output_file)
    assert df.height == res.summary["rows"]
    assert df.get_column("value").dtype == pl.Float64


def test_json_format_is_utf8(tmp_path):
    res = fetch_table(
        make_client(), "43312-0001", out=tmp_path / "out.json", output_format=OutputFormat.json
    )
    raw = res.output_file.read_bytes()
    rows = json.loads(raw.decode("utf-8"))  # muss UTF-8 sein, nicht Locale-abhängig
    assert len(rows) == res.summary["rows"]
    assert any("ä" in (r.get("ENRG07_label") or "") for r in rows)  # Umlaute intakt


def test_metadata_failure_falls_back_to_statistics_label(tmp_path):
    client = make_client({("metadata", "table"): NotFoundError("kein Objekt")})
    res = fetch_table(client, "43312-0001", out=tmp_path / "o.parquet")
    assert res.summary["title"]  # Fallback auf statistics_label


def test_default_path_deterministic_and_param_sensitive():
    q1 = {"name": "43312-0001", "startyear": 2020, "language": "de"}
    q2 = {"name": "43312-0001", "startyear": 2021, "language": "de"}
    assert _default_path("destatis", "43312-0001", q1, OutputFormat.parquet) == _default_path(
        "destatis", "43312-0001", dict(reversed(q1.items())), OutputFormat.parquet
    )
    assert _default_path("destatis", "43312-0001", q1, OutputFormat.parquet) != _default_path(
        "destatis", "43312-0001", q2, OutputFormat.parquet
    )


def test_error_payload_mapping():
    with pytest.raises(AuthError):
        _raise_for_payload({"Code": 15, "Content": "nicht berechtigt", "Type": "ERROR"})
    # Code 22 = Server hat ungültige Parameter still angepasst → fail loud
    with pytest.raises(GenesisError, match="angepasst"):
        _raise_for_payload(
            {"Status": {"Code": 22, "Content": "erfolgreich (Mindestens ein Parameter enthält ungültige Werte. Er wurde angepasst…: bereich)", "Type": "Warnung"}}
        )
    with pytest.raises(JobPendingError):
        _raise_for_payload({"Status": {"Code": 98, "Content": "zu gross", "Type": "Fehler"}})
    with pytest.raises(NotFoundError):
        _raise_for_payload({"Status": {"Code": 104, "Content": "keine Objekte", "Type": "Information"}})
    _raise_for_payload({"Status": {"Code": 0, "Content": "erfolgreich", "Type": "Information"}})


def test_flat_parallel_limit_maps_to_limit_error():
    # Limit-Fehler auch im flachen Format (wie Auth-Code 15) → Exit-5-Semantik
    with pytest.raises(LimitError):
        _raise_for_payload(
            {"Code": 99, "Content": "Maximale Anzahl paralleler Requests erreicht", "Type": "ERROR"}
        )


def test_no_cube_code_minus_one_is_transient_hint():
    # FINDINGS §9a: Code -1 = transienter Datenbestand-Rebuild — Hint auch ohne
    # deutschen Message-Text (language=en)
    with pytest.raises(GenesisError) as exc:
        _raise_for_payload({"Status": {"Code": -1, "Content": "no data cube found", "Type": "Information"}})
    assert exc.value.hint and "vorübergehend" in exc.value.hint


def test_unmapped_code_typed_information_fails_loud():
    # Type ist unzuverlässig — unbekannte Codes dürfen NICHT als Erfolg durchrutschen
    with pytest.raises(GenesisError, match="API-Status 77"):
        _raise_for_payload({"Status": {"Code": 77, "Content": "irgendwas", "Type": "Information"}})


def _run_cli_with(patch_client, tmp_path, client):
    from destatis_cli import cli

    patch_client(client)
    runner = CliRunner()
    return runner.invoke(
        cli.app, ["fetch", "43312-0001", "--out", str(tmp_path / "x.parquet")]
    )


def test_cli_success_prints_summary_json(patch_client, tmp_path):
    res = _run_cli_with(patch_client, tmp_path, make_client())
    assert res.exit_code == 0
    summary = json.loads(res.stdout)
    assert summary["table"] == "43312-0001"


def test_cli_exit_codes(patch_client, tmp_path):
    cases = [
        (NotFoundError("keine Objekte"), 3),
        (AuthError("nicht berechtigt"), 4),
        (LimitError("parallel-Limit"), 5),
        (JobPendingError("zu gross"), 6),
    ]
    for error, expected in cases:
        client = make_client({("data", "tablefile"): error})
        res = _run_cli_with(patch_client, tmp_path, client)
        assert res.exit_code == expected, f"{error!r} → {res.exit_code}, erwartet {expected}"
        err = json.loads(res.stderr)
        assert err["error"]["kind"]


def test_cli_parse_error_is_json_not_traceback(patch_client, tmp_path):
    # Kaputtes ZIP/CSV → parse_error-JSON auf stderr, kein Python-Traceback (§6.5)
    broken = b"PK\x03\x04 kaputt"
    client = make_client({("data", "tablefile"): broken})
    res = _run_cli_with(patch_client, tmp_path, client)
    assert res.exit_code == 1
    err = json.loads(res.stderr)
    assert err["error"]["kind"] == "parse_error"


def test_http_401_maps_to_auth_error():
    import httpx

    from destatis_cli.client import GenesisClient

    client = GenesisClient()
    client.__dict__["_http"] = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(401, text="Unauthorized"))
    )
    with pytest.raises(AuthError):  # Exit-4-Contract auch auf Transport-Ebene
        client.request("data", "tablefile", name="43312-0001")


def test_requests_identify_the_tool():
    import httpx

    from destatis_cli import __version__
    from destatis_cli.client import GenesisClient

    seen = {}

    def handler(req):
        seen.update(req.headers)
        return httpx.Response(200, content=b"PK fake")

    client = GenesisClient()
    client.__dict__["_http"] = httpx.Client(transport=httpx.MockTransport(handler))
    client.request("data", "tablefile", name="43312-0001")
    assert seen["user-agent"].startswith(f"destatis-cli/{__version__}")


def test_from_env_reads_dotenv(tmp_path, monkeypatch):
    from destatis_cli.client import GenesisClient

    for var in ("GENESIS_TOKEN", "GENESIS_USERNAME", "GENESIS_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text('# Kommentar\nexport GENESIS_TOKEN="tok-aus-dotenv"\n')
    assert GenesisClient.from_env().username == "tok-aus-dotenv"
    # echte Umgebungsvariablen haben Vorrang vor .env
    monkeypatch.setenv("GENESIS_TOKEN", "tok-aus-env")
    assert GenesisClient.from_env().username == "tok-aus-env"


def test_negative_preview_never_dumps_table(tmp_path):
    res = fetch_table(make_client(), "43312-0001", out=tmp_path / "o.parquet", preview=-1)
    assert "preview" not in res.summary  # head(-1) hieße „fast alles" → stdout-Contract


def test_cli_rejects_negative_preview(patch_client, tmp_path):
    from destatis_cli import cli

    patch_client(make_client())
    res = CliRunner().invoke(
        cli.app, ["fetch", "43312-0001", "--out", str(tmp_path / "x.parquet"), "--preview", "-1"]
    )
    assert res.exit_code == 2  # Typer-Usage-Fehler (min=0)


def test_cli_no_preview_flag(patch_client, tmp_path):
    from destatis_cli import cli

    patch_client(make_client())
    res = CliRunner().invoke(
        cli.app, ["fetch", "43312-0001", "--out", str(tmp_path / "x.parquet"), "--no-preview"]
    )
    assert res.exit_code == 0
    assert "preview" not in json.loads(res.stdout)


def test_slicing_params_passed_hashed_and_in_provenance(tmp_path):
    client = make_client()
    res = fetch_table(
        client,
        "43312-0001",
        out=tmp_path / "o.parquet",
        regionalvariable="DLAND",
        regionalkey="07,16",
        classify={"ENRG07": "ENR-SOLAR"},
        timeslices=4,
    )
    service, method, params = client.requests[0]
    assert (service, method) == ("data", "tablefile")
    assert params["regionalvariable"] == "DLAND"
    assert params["regionalkey"] == "07,16"
    assert params["classifyingvariable1"] == "ENRG07"
    assert params["classifyingkey1"] == "ENR-SOLAR"
    assert params["timeslices"] == 4
    assert res.summary["provenance"]["query"]["classifyingkey1"] == "ENR-SOLAR"
    # Slicing ändert den deterministischen Default-Pfad
    q_plain = {"name": "43312-0001", "language": "de"}
    q_sliced = {**q_plain, "regionalkey": "07,16"}
    assert _default_path("destatis", "43312-0001", q_plain, OutputFormat.parquet) != _default_path(
        "destatis", "43312-0001", q_sliced, OutputFormat.parquet
    )


def test_slicing_validation():
    with pytest.raises(ValueError, match="regionalvariable"):
        fetch_table(make_client(), "43312-0001", regionalkey="07")
    with pytest.raises(ValueError, match="höchstens 5"):
        fetch_table(
            make_client(), "43312-0001", classify={f"VAR{i}": "K" for i in range(6)}
        )


def test_cli_classify_parsing(patch_client, tmp_path):
    from destatis_cli import cli

    client = patch_client(make_client())
    res = CliRunner().invoke(
        cli.app,
        ["fetch", "43312-0001", "--out", str(tmp_path / "x.parquet"),
         "--classify", "ENRG07=ENR-SOLAR,ENR-WIND", "--classify", "GES=GESM"],
    )
    assert res.exit_code == 0
    params = client.requests[0][2]
    assert params["classifyingvariable1"] == "ENRG07"
    assert params["classifyingkey1"] == "ENR-SOLAR,ENR-WIND"
    assert params["classifyingvariable2"] == "GES"

    for bad in (["--classify", "kaputt"], ["--classify", "A=1", "--classify", "A=2"],
                ["--regionalkey", "07"]):
        res = CliRunner().invoke(
            cli.app, ["fetch", "43312-0001", "--out", str(tmp_path / "y.parquet"), *bad]
        )
        assert res.exit_code == 2, f"{bad} → {res.exit_code}, erwartet Usage-Fehler"


def test_total_sentinel_rejected_in_slices():
    # IND-01: _TOTAL ist CLI-intern; die API ignoriert ihn still und liefert alles
    with pytest.raises(ValueError, match="_TOTAL"):
        fetch_table(make_client(), "43312-0001", classify={"ENRG07": "_TOTAL"})
    with pytest.raises(ValueError, match="_TOTAL"):
        fetch_table(make_client(), "43312-0001", classify={"ENRG07": "ENR-SOLAR, _TOTAL"})
    with pytest.raises(ValueError, match="_TOTAL"):
        fetch_table(make_client(), "43312-0001", regionalvariable="DLAND", regionalkey="_TOTAL")


def test_cli_total_sentinel_is_usage_error(patch_client, tmp_path):
    from destatis_cli import cli

    client = patch_client(make_client())
    res = CliRunner().invoke(
        cli.app,
        ["fetch", "43312-0001", "--out", str(tmp_path / "x.parquet"), "--classify", "ENRG07=_TOTAL"],
    )
    assert res.exit_code == 2
    assert client.requests == []


def test_unapplied_classify_selection_warns(tmp_path):
    # Fake-Client filtert nicht → liefert alle Energieträger wie eine API, die
    # die Auswahl ignoriert hat; das darf nicht wie ein erfüllter Filter aussehen.
    res = fetch_table(
        make_client(), "43312-0001", out=tmp_path / "o.parquet", classify={"ENRG07": "ENR-SOLAR"}
    )
    warnings = [w for w in res.summary["warnings"] if w.startswith("--classify")]
    assert len(warnings) == 1 and "ENRG07" in warnings[0] and "nicht angeforderte" in warnings[0]
    assert warnings[0] in res.summary["provenance"]["notes"]


def test_applied_or_wildcard_classify_selection_has_no_warning(tmp_path):
    from destatis_cli.fetch import _classify_scope_warnings

    res = fetch_table(make_client(), "43312-0001", out=tmp_path / "o.parquet", classify={"ENRG07": "*"})
    assert not [w for w in res.summary.get("warnings", []) if w.startswith("--classify")]
    df = pl.DataFrame({"ENRG07": ["ENR-SOLAR", "ENR-WIND"]})
    assert _classify_scope_warnings(df, {"ENRG07": "ENR-SOLAR, ENR-WIND"}) == []
    assert _classify_scope_warnings(df, {"ENRG07": "ENR-S*,ENR-WIND"}) == []
    # Gesamtzeile kommt von der API immer mit → keine Warnung
    with_total = pl.DataFrame({"ENRG07": ["ENR-SOLAR", "_TOTAL"]})
    assert _classify_scope_warnings(with_total, {"ENRG07": "ENR-SOLAR"}) == []


def test_unknown_classify_variable_warns(tmp_path):
    res = fetch_table(make_client(), "43312-0001", out=tmp_path / "o.parquet", classify={"NOPE01": "X"})
    assert "NOPE01" in res.summary["warnings"][0]


def _client_with(handler, delays=(0.0, 0.0)):
    import httpx

    from destatis_cli.client import GenesisClient

    client = GenesisClient(retry_delays=delays)
    client.__dict__["_http"] = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_transient_http_status_is_retried_then_succeeds():
    import httpx

    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(404 if len(calls) < 3 else 200, content=b"PK ok")

    assert _client_with(handler).request("data", "tablefile", name="x") == b"PK ok"
    assert len(calls) == 3


def test_persistent_portal_errors_become_transient_exit_7():
    import httpx

    from destatis_cli.client import TransientError

    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(500)

    with pytest.raises(TransientError) as exc_info:
        _client_with(handler).request("metadata", "table", name="x")
    assert len(calls) == 3  # 1 + 2 Wiederholungen
    assert exc_info.value.exit_code == 7
    assert "kein Hinweis darauf, dass die Tabelle fehlt" in exc_info.value.hint


def test_other_http_status_is_not_retried():
    import httpx

    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(400)

    with pytest.raises(GenesisError) as exc_info:
        _client_with(handler).request("data", "tablefile", name="x")
    assert len(calls) == 1
    assert exc_info.value.exit_code == 1


def test_timeout_is_transient_without_retry():
    import httpx

    from destatis_cli.client import TransientError

    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(TransientError):
        _client_with(handler).request("data", "tablefile", name="x")
    assert len(calls) == 1


def test_no_cube_status_is_transient():
    from destatis_cli.client import TransientError

    with pytest.raises(TransientError):
        _raise_for_payload({"Status": {"Code": -1, "Content": "kein Datenquader"}})


def test_fully_withheld_categories_are_warned():
    from destatis_cli.fetch import _withheld_categories, _withheld_warnings

    def _withheld_category_warnings(df, dims):
        return _withheld_warnings(_withheld_categories(df, dims))

    df = pl.DataFrame(
        {
            "LAND": ["_TOTAL", "FR", "DK", "DK", "NONE", "LATE"],
            "value": [10.0, 4.0, None, None, None, None],
            "flag": [None, None, ".", ".", "-", "..."],
            "measure_code": ["M"] * 6,
        }
    )
    warnings = _withheld_category_warnings(df, ["LAND"])
    assert len(warnings) == 1
    assert "DK" in warnings[0] and "NONE" not in warnings[0] and "LATE" not in warnings[0]
    assert _withheld_category_warnings(df.filter(pl.col("LAND") != "DK"), ["LAND"]) == []


def test_mostly_withheld_categories_are_warned_with_counts():
    from destatis_cli.fetch import _withheld_categories

    df = pl.DataFrame(
        {
            "SRC": ["LIGNITE"] * 4 + ["GAS"] * 10 + ["LIGNITE"],
            "value": [None, None, None, 5.0] + [1.0] * 9 + [None] + [None],
            "flag": [".", ".", ".", None] + [None] * 9 + ["."] + ["..."],
            "measure_code": ["M"] * 15,
        }
    )
    # "..." (folgt später) zählt nicht mit; GAS 1/10 geheim → unter der Schwelle
    assert _withheld_categories(df, ["SRC"]) == [
        {"dimension": "SRC", "code": "LIGNITE", "measure": "M", "withheld": 3, "rows": 4}
    ]


def _no_cube():
    return json.dumps(
        {"Status": {"Code": -1, "Content": "Für die Teiltabelle ...\nwurde kein Datenquader gefunden!"}}
    ).encode()


def test_no_cube_with_empty_time_range_is_unavailable(tmp_path):
    from destatis_cli.client import UnavailableError

    meta = json.dumps(
        {"Status": {"Code": 0, "Content": "ok"}, "Object": {"Code": "61111-0001", "Time": {"From": "", "To": ""}}}
    ).encode()
    client = make_client({("data", "tablefile"): _no_cube(), ("metadata", "table"): meta})
    with pytest.raises(UnavailableError) as exc_info:
        fetch_table(client, "61111-0001", out=tmp_path / "o.parquet")
    assert exc_info.value.exit_code == 7 and exc_info.value.kind == "unavailable"


def test_no_cube_with_time_range_stays_transient(tmp_path):
    from destatis_cli.client import TransientError, UnavailableError

    client = make_client({("data", "tablefile"): _no_cube()})
    with pytest.raises(TransientError) as exc_info:
        fetch_table(client, "43312-0001", out=tmp_path / "o.parquet")
    assert not isinstance(exc_info.value, UnavailableError)

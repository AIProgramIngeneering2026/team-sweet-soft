import asyncio
import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

import pytest
import yaml
from alembic import command
from alembic.config import Config
from fake_replays import FakeReplayParser, game, upload
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator, FormatChecker

from sweetsoft import api

CONTRACT = Path(__file__).resolve().parents[1] / "docs" / "api" / "openapi.yaml"


@pytest.fixture(scope="module")
def contract():
    return yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))


@pytest.fixture
def database_path(tmp_path, monkeypatch):
    monkeypatch.delenv("SWEETSOFT_DATABASE_URL", raising=False)
    path = tmp_path / "api.sqlite3"
    monkeypatch.setenv("SWEETSOFT_DB_PATH", str(path))
    return path


@pytest.fixture
def database(database_path):
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def api_client():
    async with api.app.router.lifespan_context(api.app):
        async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
            yield client


@pytest.fixture
async def client(database, monkeypatch):
    monkeypatch.setattr(api, "SC2ReplayParser", FakeReplayParser)
    async with api_client() as client:
        yield client


def resolve(document, schema):
    if "$ref" not in schema:
        return schema
    for part in schema["$ref"].removeprefix("#/").split("/"):
        document = document[part]
    return document


def assert_response(contract, path, method, response, status):
    assert response.status_code == status, response.text
    data = response.json()
    for document in (contract, api.app.openapi()):
        spec = resolve(document, document["paths"][path][method]["responses"][str(status)])
        for name in spec.get("headers", {}):
            header = resolve(document, spec["headers"][name])
            Draft202012Validator(header["schema"]).validate(response.headers[name])
        schema = spec["content"]["application/json"]["schema"]
        Draft202012Validator(
            {**schema, "components": document["components"]}, format_checker=FormatChecker()
        ).validate(data)
    return data


def test_openapi_routes_operation_ids_status_codes_and_response_headers(contract):
    documented = contract["paths"]
    implemented = api.app.openapi()["paths"]
    assert implemented.keys() == documented.keys()
    for path, operations in documented.items():
        assert implemented[path].keys() == operations.keys()
        for method, operation in operations.items():
            route = implemented[path][method]
            assert route["operationId"] == operation["operationId"]
            assert route["responses"].keys() == operation["responses"].keys()
            for code, response in operation["responses"].items():
                assert route["responses"][code]["headers"].keys() == resolve(contract, response)["headers"].keys()


@pytest.mark.anyio
async def test_published_openapi_describes_run_and_validation_error(client, contract):
    openapi = (await client.get("/openapi.json")).json()

    def response_schema(document, status):
        response = document["paths"]["/runs"]["post"]["responses"][status]
        return resolve(document, response["content"]["application/json"]["schema"])

    expected_run = response_schema(contract, "201")
    run = response_schema(openapi, "201")
    assert set(run["required"]) == set(expected_run["required"])
    assert run["properties"].keys() == expected_run["properties"].keys()
    assert run["properties"]["id"]["format"] == "uuid"

    expected_error = response_schema(contract, "422")
    error = response_schema(openapi, "422")
    assert error["required"] == expected_error["required"]
    expected_details = resolve(contract, expected_error["properties"]["error"])
    details = resolve(openapi, error["properties"]["error"])
    assert set(details["required"]) == set(expected_details["required"])
    assert details["properties"].keys() == expected_details["properties"].keys()
    error_codes = resolve(contract, expected_details["properties"]["code"])["enum"]
    assert set(details["properties"]["code"]["enum"]) == set(error_codes)
    field_error = resolve(openapi, details["properties"]["details"]["items"])
    assert set(field_error["required"]) == {"field", "message"}


async def wait_for_finished(client, contract, run_path):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        run = assert_response(contract, "/runs/{run_id}", "get", await client.get(run_path), 200)
        if run["status"] in {"done", "failed", "cancelled", "partial"}:
            return run
        await asyncio.sleep(0.02)
    pytest.fail("Диспетчер не завершил Job")


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/health", "/health/ready"])
async def test_health_after_migrating_empty_sqlite_returns_ready(database_path, contract, path):
    assert not database_path.exists()
    async with api_client() as client:
        live = "/health/live"
        assert assert_response(contract, live, "get", await client.get(live), 200) == {"status": "ok"}
        unavailable = assert_response(contract, path, "get", await client.get(path), 503)
        assert unavailable["error"]["code"] == "service_unavailable"
        assert not database_path.exists()

        command.upgrade(Config("alembic.ini"), "head")
        ready = assert_response(contract, path, "get", await client.get(path), 200)

    assert ready == {"status": "ok", "checks": {"db": "ok"}}


@pytest.mark.anyio
async def test_create_read_list_and_cancel_finished_run(client, contract):
    replay = game("A", "Alpha", "win")
    payload = {"tool": "series_summary", "params": {"bot_name": "X", "replays": [upload(replay)]}}
    response = await client.post("/runs", json=payload, headers={
        "X-Correlation-ID": "create.1",
        "Content-Type": "application/json; charset=utf-8",
    })
    created = assert_response(contract, "/runs", "post", response, 201)
    correlation_id = response.headers["X-Correlation-ID"]
    run_path = f"/runs/{created['id']}"
    assert created["status"] == "queued"
    assert created["params"]["replays"] == [
        {"name": "game.SC2Replay", "sha256": hashlib.sha256(replay).hexdigest(), "size_bytes": len(replay)}
    ]
    assert [event["to"] for event in created["history"]] == ["created", "queued"]
    assert correlation_id != "create.1"
    assert all(event["correlation_id"] == correlation_id for event in created["history"])

    finished = await wait_for_finished(client, contract, run_path)
    assert finished["status"] == "done"
    assert finished["result"]["data"]["wins"] == 1
    assert finished["result"]["data"]["win_rate"] == 100.0
    assert [event["to"] for event in finished["history"]] == ["created", "queued", "running", "done"]
    assert all(event["correlation_id"] == correlation_id for event in finished["history"])

    page = assert_response(
        contract, "/runs", "get", await client.get("/runs?status=done&tool=series_summary&limit=1"), 200
    )
    assert page["total"] == 1
    assert [item["id"] for item in page["items"]] == [created["id"]]
    assert page["items"][0].keys() == {"id", "tool", "status", "created_at", "updated_at", "error_code"}
    assert (await client.get("/runs?limit=1&offset=1")).json()["items"] == []

    error = assert_response(
        contract, "/runs/{run_id}/cancel", "post", await client.post(f"{run_path}/cancel"), 409
    )
    assert error["error"]["code"] == "invalid_transition"
    assert (await client.get(run_path)).json() == finished

    tools = assert_response(contract, "/tools", "get", await client.get("/tools"), 200)
    assert [tool["name"] for tool in tools["items"]] == ["ab_compare", "arena_sync", "series_summary"]
    assert_response(contract, "/health", "get", await client.get("/health"), 200)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method,path,request_args,documented_path,status,code,field",
    [
        ("GET", "/runs", {"params": {"limit": 101}}, "/runs", 422, "invalid_params", "query.limit"),
        ("GET", "/runs", {"params": {"tool": "\x00"}}, "/runs", 422, "invalid_params", "query.tool"),
        ("POST", "/runs", {"json": {"tool": "missing", "params": {}}}, "/runs", 422, "unknown_tool", None),
        ("POST", "/runs", {"json": {"tool": "arena_sync", "params": {}}},
         "/runs", 422, "invalid_params", "params.bot_id"),
        ("POST", "/runs", {"json": {"tool": "arena_sync", "params": {"bot_id": True}}},
         "/runs", 422, "invalid_params", "params.bot_id"),
        ("POST", "/runs", {"json": {"tool": "series_summary", "params": {"bot_name": "X", "replays": []}}},
         "/runs", 422, "invalid_params", "params.replays"),
        ("POST", "/runs", {"json": {"tool": "series_summary", "params": {}, "status": "done"}},
         "/runs", 422, "invalid_params", "status"),
        ("GET", "/runs/invalid-id", {}, "/runs/{run_id}", 404, "run_not_found", None),
    ],
)
async def test_api_errors(client, contract, method, path, request_args, documented_path, status, code, field):
    response = await client.request(method, path, **request_args)
    error = assert_response(contract, documented_path, method.lower(), response, status)["error"]
    assert error["correlation_id"] == response.headers["X-Correlation-ID"]
    assert error["code"] == code
    if field:
        assert field in {detail["field"] for detail in error["details"]}
    assert (await client.get("/runs")).json()["total"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("headers", [{}, {"Content-Type": "text/plain"}])
async def test_create_run_requires_json_content_type(client, contract, headers):
    response = await client.post(
        "/runs",
        content='{"tool":"ab_compare","params":{"baseline_run_id":"first","candidate_run_id":"second"}}',
        headers=headers,
    )
    error = assert_response(contract, "/runs", "post", response, 415)
    assert error["error"]["code"] == "unsupported_media_type"
    assert (await client.get("/runs")).json()["total"] == 0


@pytest.mark.anyio
async def test_create_run_without_key_validates_tool_before_accessing_database(tmp_path, monkeypatch, contract):
    monkeypatch.delenv("SWEETSOFT_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWEETSOFT_DB_PATH", str(tmp_path / "missing.sqlite3"))
    async with api_client() as client:
        unknown_tool = await client.post("/runs", json={"tool": "missing", "params": {}})
        assert assert_response(contract, "/runs", "post", unknown_tool, 422)["error"]["code"] == "unknown_tool"
        invalid_params = await client.post("/runs", json={"tool": "ab_compare", "params": {}})
        assert assert_response(contract, "/runs", "post", invalid_params, 422)["error"]["code"] == "invalid_params"
        valid = await client.post("/runs", json={
            "tool": "ab_compare", "params": {"baseline_run_id": "first", "candidate_run_id": "second"},
        })
        assert assert_response(contract, "/runs", "post", valid, 503)["error"]["code"] == "service_unavailable"


@pytest.mark.anyio
async def test_create_with_key_after_api_restart_replays_saved_result(database, contract, monkeypatch):
    headers = {"Idempotency-Key": "create-first"}
    params = {"bot_name": "X", "replays": [upload(game("A", "Alpha", "win"))]}
    parser = FakeReplayParser()
    monkeypatch.setattr(api, "SC2ReplayParser", lambda: parser)

    async with api_client() as client:
        response = await client.post("/runs", json={"tool": "series_summary", "params": params}, headers=headers)
        assert_response(contract, "/runs", "post", response, 201)
        location = response.headers["Location"]
        finished = await wait_for_finished(client, contract, location)
        assert finished["status"] == "done"
        assert finished["result"]["data"]["wins"] == 1

    async with api_client() as client:
        repeated = await client.post(
            "/runs", json={"params": dict(reversed(list(params.items()))), "tool": "series_summary"}, headers=headers
        )
        assert repeated.headers["Location"] == location
        assert repeated.headers["Idempotent-Replayed"] == "true"
        assert assert_response(contract, "/runs", "post", repeated, 200) == finished
        conflict = await client.post("/runs", json={"tool": "missing", "params": {}}, headers=headers)
        assert assert_response(contract, "/runs", "post", conflict, 409)["error"]["code"] == "idempotency_key_conflict"
        assert (await client.get("/runs")).json()["total"] == 1
    assert parser.calls == 1

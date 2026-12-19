import asyncio
import base64
import json
import logging
from datetime import datetime, timezone
from time import monotonic
from uuid import UUID

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fake_arena import serve_arena
from httpx import ASGITransport, AsyncClient

from sweetsoft import api
from sweetsoft.adapters import arena


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.delenv("SWEETSOFT_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWEETSOFT_DB_PATH", str(tmp_path / "logging.sqlite3"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("SWEETSOFT_ARENA_TIMEOUT", "2")
    monkeypatch.setenv("SWEETSOFT_ARENA_DEADLINE", "4")
    command.upgrade(Config("alembic.ini"), "head")


async def finish_job(client, created):
    correlations = []
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = await client.get(created.headers["Location"])
        assert response.status_code == 200
        correlations.append(response.headers["X-Correlation-ID"])
        job = response.json()
        if job["status"] in {"done", "partial", "failed", "cancelled"}:
            return job, correlations
        await asyncio.sleep(0.02)
    pytest.fail("Dispatcher не завершил Job")


def read_events(output):
    events = [json.loads(line) for line in output.splitlines()]
    for event in events:
        assert datetime.fromisoformat(event["timestamp"]).utcoffset() == timezone.utc.utcoffset(None)
        assert event["level"] in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    return events


@pytest.mark.anyio
@pytest.mark.parametrize(("http_status", "status", "code", "attempts"), [
    (200, "done", None, 1),
    (500, "failed", "external_unavailable", 3),
])
async def test_job_events_link_http_requests_and_external_attempts(
    database, monkeypatch, capsys, http_status, status, code, attempts,
):
    token = "artificial-arena-token"
    monkeypatch.setenv("SWEETSOFT_ARENA_TOKEN", token)
    matches = [{"id": 101, "result": {"match": 101, "winner": 1234}}]
    with serve_arena(matches, status=http_status) as (base_url, requests):
        monkeypatch.setenv("SWEETSOFT_ARENA_BASE_URL", base_url)
        async with api.app.router.lifespan_context(api.app):
            async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
                created = await client.post("/runs", json={
                    "tool": "arena_sync", "params": {"bot_id": 1234},
                }, headers={"Idempotency-Key": "private-idempotency-key"})
                assert created.status_code == 201
                creation_id = created.headers["X-Correlation-ID"]
                job, polls = await finish_job(client, created)

    assert len(requests) == attempts
    assert all(request[2] == f"Token {token}" for request in requests)
    assert job["status"] == status
    assert job["error_code"] == code
    assert len(set([creation_id, *polls])) == len(polls) + 1
    output = capsys.readouterr().out
    assert token not in output
    assert "private-idempotency-key" not in output
    events = read_events(output)
    related = [event for event in events if event.get("job_id") == job["id"]]
    lifecycle = [event for event in related if event["event"].startswith("job_")]
    assert [event["event"] for event in lifecycle] == ["job_started", "job_finished"]
    assert all(event["tool"] == "arena_sync" and event["correlation_id"] == creation_id for event in lifecycle)
    assert lifecycle[0]["status"] == "running"
    assert lifecycle[1]["status"] == status
    assert lifecycle[1]["error_code"] == code
    assert lifecycle[1]["level"] == ("ERROR" if code else "INFO")

    http = [event for event in related if event["event"] == "http_response"]
    assert [(event["method"], event["http_status"], event["correlation_id"]) for event in http] == [
        ("POST", 201, creation_id), *[("GET", 200, correlation) for correlation in polls],
    ]
    assert [event["route"] for event in http] == ["/runs", *["/runs/{run_id}"] * len(polls)]
    external = [event for event in related if event["event"] == "arena_attempt_finished"]
    assert [event["attempt"] for event in external] == list(range(1, attempts + 1))
    assert all(event["correlation_id"] == creation_id and event["http_status"] == http_status for event in external)


@pytest.mark.anyio
async def test_logs_do_not_include_user_content_or_exception_messages(database, monkeypatch, capsys, caplog):
    secret = "artificial-document-secret"
    document = (secret + "-replay").encode()
    encoded = base64.b64encode(document).decode()

    class BrokenParser:
        def parse(self, content):
            assert content == document
            logging.getLogger("sc2reader.resources.Replay").error("private content: %s", secret)
            raise RuntimeError(secret)

    monkeypatch.setattr(api, "SC2ReplayParser", BrokenParser)
    with caplog.at_level(logging.DEBUG):
        async with api.app.router.lifespan_context(api.app):
            async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
                created = await client.post("/runs", json={
                    "tool": "series_summary", "params": {
                        "bot_name": "X",
                        "replays": [{"name": secret + ".SC2Replay", "content_base64": encoded}],
                    },
                }, headers={"Authorization": f"Bearer {secret}", "X-Correlation-ID": "create-secret-test"})
                assert created.status_code == 201
                assert UUID(created.headers["X-Correlation-ID"]).version == 4
                job, _ = await finish_job(client, created)
                assert job["status"] == "failed"
                assert job["error_code"] == "internal_error"
                invalid = await client.get(f"/runs/{secret}?private={secret}")
                assert invalid.status_code == 404
                missing = await client.get(f"/{secret}")
                assert missing.status_code == 404

                def broken_request(body):
                    raise RuntimeError(secret)

                monkeypatch.setattr(api, "parse_run_request", broken_request)
                rejected = await client.post("/runs", json={"secret": secret})
                assert rejected.status_code == 500

    captured = capsys.readouterr()
    for value in (secret, encoded):
        assert value not in captured.out
        assert value not in captured.err
        assert value not in caplog.text
    events = read_events(captured.out)
    finished = next(event for event in events if event["event"] == "job_finished")
    assert finished["job_id"] == job["id"]
    assert finished["error_code"] == "internal_error"
    assert any(event.get("http_status") == 500 and event.get("error_code") == "internal_error"
               for event in events)


@pytest.mark.anyio
async def test_creation_correlation_id_is_sent_to_arena(database, monkeypatch):
    sent = []

    async def respond(request):
        sent.append(request.headers["X-Correlation-ID"])
        return httpx.Response(200, json={"results": [], "next": None})

    def fake_client(**kwargs):
        return AsyncClient(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(arena.httpx, "AsyncClient", fake_client)
    async with api.app.router.lifespan_context(api.app):
        async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
            created = await client.post("/runs", json={"tool": "arena_sync", "params": {"bot_id": 1234}},
                                        headers={"X-Correlation-ID": "arena-create"})
            assert created.status_code == 201
            job, _ = await finish_job(client, created)
    assert job["status"] == "done"
    assert sent == [created.headers["X-Correlation-ID"]]
    assert sent[0] != "arena-create"


@pytest.mark.anyio
async def test_repeated_client_correlation_id_has_distinct_request_ids(database, monkeypatch, capsys):
    repeated_headers = {"X-Correlation-ID": "same-id"}
    with serve_arena([]) as (base_url, _):
        monkeypatch.setenv("SWEETSOFT_ARENA_BASE_URL", base_url)
        async with api.app.router.lifespan_context(api.app):
            async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
                created = await client.post("/runs", json={
                    "tool": "arena_sync", "params": {"bot_id": 1234},
                }, headers=repeated_headers)
                assert created.status_code == 201
                job, _ = await finish_job(client, created)
                assert job["status"] == "done"
                reads = [
                    await client.get(created.headers["Location"], headers=repeated_headers)
                    for _ in range(2)
                ]

    responses = [created, *reads]
    request_ids = [response.headers["X-Correlation-ID"] for response in responses]
    assert len(set(request_ids)) == 3
    assert all(UUID(request_id).version == 4 for request_id in request_ids)
    assert all(response.status_code == 200 and response.json()["id"] == job["id"] for response in reads)
    events = read_events(capsys.readouterr().out)
    related = [event for event in events if event.get("job_id") == job["id"]]
    requests = [event for event in related if event.get("client_correlation_id") == "same-id"]
    assert [(event["method"], event["correlation_id"]) for event in requests] == [
        ("POST", request_ids[0]), ("GET", request_ids[1]), ("GET", request_ids[2]),
    ]
    background = [event for event in related if event["event"].startswith(("job_", "arena_attempt_"))]
    assert {event["event"] for event in background} == {
        "job_started", "job_finished", "arena_attempt_started", "arena_attempt_finished",
    }
    assert all(event["correlation_id"] == request_ids[0] for event in background)
    assert all(transition["correlation_id"] == request_ids[0] for transition in job["history"])


@pytest.mark.anyio
async def test_cancelled_queued_job_has_terminal_event(database, monkeypatch, capsys):
    async def idle_worker(store, registry, wake, stop):
        await stop.wait()

    monkeypatch.setattr(api, "run_worker", idle_worker)
    async with api.app.router.lifespan_context(api.app):
        async with AsyncClient(transport=ASGITransport(app=api.app), base_url="http://test") as client:
            created = await client.post("/runs", json={
                "tool": "arena_sync", "params": {"bot_id": 1234},
            })
            assert created.status_code == 201
            cancelled = await client.post(created.headers["Location"] + "/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelled"

    events = read_events(capsys.readouterr().out)
    lifecycle = [event for event in events if event["event"].startswith("job_")]
    assert len(lifecycle) == 1
    assert lifecycle[0]["event"] == "job_finished"
    assert lifecycle[0]["job_id"] == created.json()["id"]
    assert lifecycle[0]["correlation_id"] == created.headers["X-Correlation-ID"]
    assert lifecycle[0]["status"] == "cancelled"
    assert cancelled.headers["X-Correlation-ID"] != lifecycle[0]["correlation_id"]

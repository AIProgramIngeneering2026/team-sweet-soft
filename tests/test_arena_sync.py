import asyncio
import json
import sqlite3
from contextlib import closing
from time import monotonic

import pytest
from alembic import command
from alembic.config import Config
from fake_arena import serve_arena
from httpx import ASGITransport, AsyncClient

from sweetsoft.api import app


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def run_arena_sync(client):
    response = await client.post("/runs", json={"tool": "arena_sync", "params": {"bot_id": 1234}})
    assert response.status_code == 201, response.text
    run_path = response.headers["Location"]

    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = await client.get(run_path)
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] not in {"queued", "running"}:
            return job
        await asyncio.sleep(0.02)
    pytest.fail("Dispatcher не завершил arena_sync")


@pytest.fixture
def arena_db(tmp_path, monkeypatch):
    db_path = tmp_path / "arena.sqlite3"
    monkeypatch.delenv("SWEETSOFT_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWEETSOFT_DB_PATH", str(db_path))
    # В этих тестах HTTPX обращается только к локальному fake-сервису.
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("SWEETSOFT_ARENA_TOKEN", "fake-token")
    monkeypatch.setenv("SWEETSOFT_ARENA_TIMEOUT", "2")
    command.upgrade(Config("alembic.ini"), "head")
    return db_path


@pytest.fixture
def matches():
    return [
        {"id": match_id, "result": {"match": match_id, "winner": 1234}}
        for match_id in range(101, 106)
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("content_type", ["application/json", "Application/JSON; charset=utf-8"])
@pytest.mark.parametrize(
    ("completed_count", "has_pending_match"),
    [(5, False), (1, True)],
    ids=["five-completed", "one-completed-one-pending"],
)
async def test_arena_sync_counts_all_matches_and_stores_only_new_results(
    arena_db, monkeypatch, matches, content_type, completed_count, has_pending_match
):
    db_path = arena_db
    completed = matches[:completed_count]
    matches = completed.copy()
    if has_pending_match:
        matches.append({"id": 200, "result": None})
    with serve_arena(matches, content_types=(content_type,)) as (base_url, requests):
        monkeypatch.setenv("SWEETSOFT_ARENA_BASE_URL", base_url)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                first = await run_arena_sync(client)
                assert first["status"] == "done", first
                assert first["result"]["data"] == {"fetched": len(matches), "new_matches": completed_count}

                with closing(sqlite3.connect(db_path)) as connection:
                    stored = connection.execute(
                        "SELECT arena_match_id, payload FROM arena_matches ORDER BY arena_match_id"
                    ).fetchall()
                assert [(match_id, json.loads(payload)) for match_id, payload in stored] == [
                    (match["id"], match) for match in completed
                ]

                second = await run_arena_sync(client)
                assert second["status"] == "done", second
                assert second["result"]["data"] == {"fetched": len(matches), "new_matches": 0}
                with closing(sqlite3.connect(db_path)) as connection:
                    assert connection.execute("SELECT COUNT(*) FROM arena_matches").fetchone() == (completed_count,)

    assert requests == [("/api/matches/", {"bot": ["1234"], "ordering": ["id"]}, "Token fake-token")] * 2


async def check_bad_response(arena_db, monkeypatch, matches, **response_options):
    with serve_arena(matches, **response_options) as (base_url, requests):
        monkeypatch.setenv("SWEETSOFT_ARENA_BASE_URL", base_url)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                job = await run_arena_sync(client)

    with closing(sqlite3.connect(arena_db)) as connection:
        count = connection.execute("SELECT COUNT(*) FROM arena_matches").fetchone()[0]
    assert len(requests) == 1
    assert job["status"] == "failed", (job["result"], count)
    assert job["error_code"] == "external_bad_response"
    assert job["result"] is None
    assert count == 0


@pytest.mark.anyio
@pytest.mark.parametrize("response_options", [
    {"status": 206},
    {"content_types": ("text/html",)},
    {"content_types": ()},
    pytest.param(
        {"content_types": ("application/json; charset=utf-8", "text/html")},
        id="conflicting-content-types",
    ),
])
async def test_arena_sync_rejects_bad_http_contract(arena_db, monkeypatch, matches, response_options):
    await check_bad_response(arena_db, monkeypatch, matches, **response_options)


@pytest.mark.anyio
async def test_arena_sync_rejects_duplicate_match_id(arena_db, monkeypatch, matches):
    matches[-1] = {"id": 101, "result": {"match": 101, "winner": 5678}}
    await check_bad_response(arena_db, monkeypatch, matches)

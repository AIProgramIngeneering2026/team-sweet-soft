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


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("completed_count", "has_pending_match"),
    [(5, False), (1, True)],
    ids=["five-completed", "one-completed-one-pending"],
)
async def test_arena_sync_counts_all_matches_and_stores_only_new_results(
    tmp_path, monkeypatch, completed_count, has_pending_match
):
    db_path = tmp_path / "arena.sqlite3"
    monkeypatch.delenv("SWEETSOFT_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWEETSOFT_DB_PATH", str(db_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    command.upgrade(Config("alembic.ini"), "head")

    completed = [
        {"id": match_id, "result": {"match": match_id, "winner": 1234}}
        for match_id in range(101, 101 + completed_count)
    ]
    matches = completed.copy()
    if has_pending_match:
        matches.append({"id": 200, "result": None})
    with serve_arena(matches) as (base_url, requests):
        monkeypatch.setenv("SWEETSOFT_ARENA_BASE_URL", base_url)
        monkeypatch.setenv("SWEETSOFT_ARENA_TOKEN", "fake-token")
        monkeypatch.setenv("SWEETSOFT_ARENA_TIMEOUT", "2")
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

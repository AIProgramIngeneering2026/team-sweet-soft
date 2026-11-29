"""Наш API против нарушений из практики 4 (Н40–Н49).

Каждый тест — одно нарушение из tasks/p4_ctf/README.md, переложенное на наш сервис.
На эти тесты ссылается раздел отчета "Наш API против нарушений".

Н40, Н42 и Н44 к нам неприменимы: в сервисе нет пользователей, паролей исполнителей
и служебных операций, см. teams/sweet-soft/p4.md в Zadania.
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

import pytest
import yaml
from alembic import command
from alembic.config import Config
from fake_replays import FakeReplayParser, game, upload
from httpx import ASGITransport, AsyncClient

from sweetsoft import api

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "docs" / "api" / "openapi.yaml"
FINISHED = {"done", "failed", "cancelled", "partial"}
TRACE_MARKERS = ("Traceback", "SELECT ", "sqlite3", ".sqlite3", ".py", "File \"")


@pytest.fixture(scope="module")
def contract():
    return yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.delenv("SWEETSOFT_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWEETSOFT_DB_PATH", str(tmp_path / "violations.sqlite3"))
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


class IdleDispatcher:
    """Диспетчер-заглушка: очередь не разбирает, Job остаются в queued."""

    def __init__(self, registry, store):
        self.registry = registry
        self.store = store

    def run_next(self):
        return None


@pytest.fixture
async def paused_client(database, monkeypatch):
    # Подменяем диспетчер до старта lifespan, чтобы worker не успел забрать Job
    monkeypatch.setattr(api, "SC2ReplayParser", FakeReplayParser)
    monkeypatch.setattr(api, "Dispatcher", IdleDispatcher)
    async with api_client() as client:
        yield client


def error_of(response):
    """Единый формат из контракта: {"error": {"code", "message", "correlation_id"}}."""
    assert set(response.json()) == {"error"}, response.text
    body = response.json()["error"]
    assert {"code", "message", "correlation_id"} <= set(body)
    return body


def assert_clean(response):
    """В ответе нет трасс, путей к файлам и SQL."""
    text = response.text
    for marker in TRACE_MARKERS:
        assert marker not in text, f"в ответе лишнее: {marker!r}"


async def wait_finished(client, run_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        run = (await client.get(f"/runs/{run_id}")).json()
        if run["status"] in FINISHED:
            return run
        await asyncio.sleep(0.02)
    pytest.fail("Диспетчер не завершил Job")


@pytest.mark.anyio
async def test_unknown_run_id_is_404_with_clean_error(client, contract):
    # Н40 (чужой Job) к нам неприменим: пользователей в сервисе нет. Тест проверяет
    # соседнее поведение: неизвестный и кривой id дают один и тот же ответ без следов.
    missing = "123e4567-e89b-12d3-a456-426614174000"
    response = await client.get(f"/runs/{missing}")
    assert response.status_code == 404
    assert error_of(response)["code"] == "run_not_found"
    assert_clean(response)

    # Не UUID и UUID в верхнем регистре тоже 404, а не 500 и не подсказка
    for bad in ("not-a-uuid", missing.upper()):
        response = await client.get(f"/runs/{bad}")
        assert response.status_code == 404
        assert error_of(response)["code"] == "run_not_found"
        assert_clean(response)


@pytest.mark.anyio
async def test_h41_client_cannot_set_status_or_price(client, contract):
    payload = {"tool": "ab_compare", "params": {"baseline_run_id": "a", "candidate_run_id": "b"}}
    # Статус при создании — лишнее поле, 422 invalid_params, а не 201
    response = await client.post("/runs", json={**payload, "status": "done"})
    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "invalid_params"
    assert "status" in {detail["field"] for detail in error["details"]}
    assert (await client.get("/runs")).json()["total"] == 0

    # Менять Job после создания можно только отменой, PATCH нет
    created = (await client.post("/runs", json=payload)).json()
    response = await client.patch(f"/runs/{created['id']}", json={"status": "done"})
    assert response.status_code == 405
    assert error_of(response)["code"] == "method_not_allowed"
    assert_clean(response)
    assert (await client.get(f"/runs/{created['id']}")).json()["status"] != "done"


@pytest.mark.anyio
async def test_h43_catalog_page_is_capped(client, contract):
    # Больше 1000 записей одним запросом не получить: максимум страницы 100
    for limit in (101, 1000, 1000000):
        response = await client.get("/runs", params={"limit": limit})
        assert response.status_code == 422
        error = error_of(response)
        assert error["code"] == "invalid_params"
        assert "query.limit" in {detail["field"] for detail in error["details"]}

    payload = {"tool": "ab_compare", "params": {"baseline_run_id": "a", "candidate_run_id": "b"}}
    for _ in range(2):
        assert (await client.post("/runs", json=payload)).status_code == 201

    page = (await client.get("/runs", params={"limit": 1})).json()
    assert page["total"] == 2
    assert len(page["items"]) == 1

    page = (await client.get("/runs", params={"limit": 100})).json()
    assert len(page["items"]) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool,params,field",
    [
        # Ноль реплеев
        ("series_summary", {"bot_name": "X", "replays": []}, "params.replays"),
        # Больше 200 реплеев
        ("series_summary", {"bot_name": "X", "replays": [upload(game("A", "Alpha", "win"))] * 201},
         "params.replays"),
        # Реплей больше 5 МБ после декодирования
        ("series_summary", {"bot_name": "X", "replays": [upload(b"x" * (5 * 1024 * 1024 + 1))]},
         "params.replays[0]"),
        # Имя бота из одних пробелов
        ("series_summary", {"bot_name": "   ", "replays": [upload(game("A", "Alpha", "win"))]},
         "params.bot_name"),
        # ab_compare с одинаковыми источниками
        ("ab_compare", {"baseline_run_id": "same", "candidate_run_id": "same"}, "params.candidate_run_id"),
    ],
)
async def test_h45_out_of_range_values_are_rejected(client, tool, params, field):
    # «Минус товар» у нас — любое значение, которое контракт запрещает, а API пропускает
    response = await client.post("/runs", json={"tool": tool, "params": params})
    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "invalid_params"
    assert field in {detail["field"] for detail in error["details"]}
    assert (await client.get("/runs")).json()["total"] == 0


@pytest.mark.anyio
async def test_h46_finished_run_cannot_lack_result_or_error(client):
    # «Оплата без денег» у нас — Job в done без результата. Держим два инварианта:
    # done/partial всегда с result, failed всегда с error_code.
    replay = upload(game("A", "Alpha", "win"))
    done = (await client.post("/runs", json={
        "tool": "series_summary", "params": {"bot_name": "X", "replays": [replay]},
    })).json()
    finished = await wait_finished(client, done["id"])
    assert finished["status"] == "done"
    assert finished["result"] is not None
    assert finished["error_code"] is None

    # Ни одного подходящего реплея — failed с кодом и без результата
    failed = (await client.post("/runs", json={
        "tool": "series_summary", "params": {"bot_name": "Nobody", "replays": [replay]},
    })).json()
    finished = await wait_finished(client, failed["id"])
    assert finished["status"] == "failed"
    assert finished["result"] is None
    assert finished["error_code"] == "no_valid_replays"
    assert finished["error_message"]


@pytest.mark.anyio
async def test_h47_double_click_creates_one_job(client):
    headers = {"Idempotency-Key": "double-click-1"}
    payload = {"tool": "ab_compare", "params": {"baseline_run_id": "a", "candidate_run_id": "b"}}
    first = await client.post("/runs", json=payload, headers=headers)
    second = await client.post("/runs", json=payload, headers=headers)
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert first.headers["Location"] == second.headers["Location"]
    assert second.json()["id"] == first.json()["id"]
    assert (await client.get("/runs")).json()["total"] == 1


@pytest.mark.anyio
async def test_h47_rejected_request_does_not_take_the_key(client):
    # Ключ занимает только созданный Job. Иначе отклоненный запрос «съел» бы ключ
    # и повторное создание с тем же ключом не сработало.
    headers = {"Idempotency-Key": "retry-after-error"}
    bad = await client.post("/runs", json={"tool": "series_summary", "params": {"replays": []}}, headers=headers)
    assert bad.status_code == 422
    good = await client.post("/runs", json={
        "tool": "ab_compare", "params": {"baseline_run_id": "a", "candidate_run_id": "b"},
    }, headers=headers)
    assert good.status_code == 201
    assert (await client.get("/runs")).json()["total"] == 1


@pytest.mark.anyio
async def test_h48_first_cancel_wins_and_repeat_gives_409(paused_client):
    # Worker на паузе, поэтому Job гарантированно в queued и первая отмена срабатывает
    client = paused_client
    payload = {"tool": "ab_compare", "params": {"baseline_run_id": "a", "candidate_run_id": "b"}}
    created = (await client.post("/runs", json=payload)).json()
    assert created["status"] == "queued"

    first = await client.post(f"/runs/{created['id']}/cancel")
    assert first.status_code == 200
    cancelled = first.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["history"][-1]["to"] == "cancelled"

    # Повтор ничего не делает второй раз: 409 и та же история
    for _ in range(2):
        response = await client.post(f"/runs/{created['id']}/cancel")
        assert response.status_code == 409
        error = error_of(response)
        assert error["code"] == "invalid_transition"
        assert_clean(response)

    after = (await client.get(f"/runs/{created['id']}")).json()
    assert after["status"] == "cancelled"
    assert after["history"] == cancelled["history"]


@pytest.mark.anyio
async def test_h49_old_key_with_new_body_is_rejected(client):
    headers = {"Idempotency-Key": "reuse-key"}
    first = await client.post("/runs", json={
        "tool": "ab_compare", "params": {"baseline_run_id": "a", "candidate_run_id": "b"},
    }, headers=headers)
    assert first.status_code == 201

    conflict = await client.post("/runs", json={
        "tool": "ab_compare", "params": {"baseline_run_id": "c", "candidate_run_id": "d"},
    }, headers=headers)
    assert conflict.status_code == 409
    assert error_of(conflict)["code"] == "idempotency_key_conflict"
    assert_clean(conflict)
    assert (await client.get("/runs")).json()["total"] == 1

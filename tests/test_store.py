"""Модульные тесты InMemoryJobStore: добавление, переходы, очередь, ключи идемпотентности.

Хранилище в памяти это fake JobStore для модульных тестов ядра: интерфейс как у
SQLiteJobStore и PostgreSQLJobStore, но без базы и без сети.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sweetsoft.core import InvalidTransition, Job, SkippedItem, ToolResult
from sweetsoft.core.errors import IdempotencyKeyConflict
from sweetsoft.core.store import InMemoryJobStore

CID = "test-cid"
DONE_RESULT = ToolResult(status="done", data={"total": 10})
PARTIAL_RESULT = ToolResult(
    status="partial",
    data={"total": 9},
    skipped=[SkippedItem(item="replays[2]", reason="corrupted_replay")],
)


def make_job(job_id: str = "job-1", tool: str = "series_summary") -> Job:
    return Job.create(tool, {"bot_name": "X"}, f"corr-{job_id}", job_id=job_id)


def add_job(store: InMemoryJobStore, job_id: str = "job-1", state: str = "created") -> Job:
    """Добавить Job и довести его до state разрешенными переходами через хранилище."""
    job = make_job(job_id)
    store.add(job)
    if state == "created":
        return job
    store.transition(job_id, "queued")
    if state == "queued":
        return job
    store.transition(job_id, "running")
    if state == "running":
        return job
    if state == "done":
        store.transition(job_id, "done", result=DONE_RESULT)
    elif state == "partial":
        store.transition(job_id, "partial", result=PARTIAL_RESULT)
    elif state == "failed":
        store.transition(job_id, "failed", reason="internal_error", error_code="internal_error",
                         error_message="упал")
    elif state == "cancelled":
        store.transition(job_id, "cancelled", reason="cancelled_by_user")
    return job


# Добавление и чтение


def test_add_job_with_new_id_keeps_it_for_reading():
    store = InMemoryJobStore()
    job = make_job()

    store.add(job)

    assert store.get("job-1") is job
    assert store.get("job-1").state == "created"


def test_add_job_with_duplicate_id_raises_value_error():
    store = InMemoryJobStore()
    store.add(make_job("job-1"))

    with pytest.raises(ValueError, match="job-1"):
        store.add(make_job("job-1"))


def test_get_unknown_job_raises_key_error():
    store = InMemoryJobStore()

    with pytest.raises(KeyError):
        store.get("no-such-job")


# Переходы через хранилище


def test_transition_writes_history_and_returns_job():
    store = InMemoryJobStore()
    job = add_job(store)

    returned = store.transition("job-1", "queued", correlation_id=CID)

    assert returned is job
    assert job.state == "queued"
    assert [(t.from_state, t.to_state) for t in job.history] == [
        (None, "created"),
        ("created", "queued"),
    ]
    assert job.history[-1].correlation_id == CID


def test_transition_to_done_saves_result():
    store = InMemoryJobStore()
    add_job(store, state="running")

    job = store.transition("job-1", "done", result=DONE_RESULT)

    assert job.state == "done"
    assert job.result == DONE_RESULT


def test_transition_to_failed_saves_error_code_and_message():
    store = InMemoryJobStore()
    add_job(store, state="running")

    job = store.transition(
        "job-1", "failed", reason="external_unavailable",
        error_code="external_unavailable", error_message="AI Arena не отвечает",
    )

    assert job.state == "failed"
    assert job.error_code == "external_unavailable"
    assert job.error_message == "AI Arena не отвечает"
    assert job.history[-1].reason == "external_unavailable"
    assert job.result is None


@pytest.mark.parametrize(
    ("start", "to_state"),
    [
        ("created", "running"),
        ("created", "done"),
        ("created", "partial"),
        ("created", "failed"),
        ("queued", "done"),
        ("queued", "partial"),
        ("queued", "failed"),
        ("running", "queued"),
        ("done", "running"),
        ("failed", "done"),
    ],
)
def test_transition_to_forbidden_state_raises_invalid_transition(start, to_state):
    store = InMemoryJobStore()
    job = add_job(store, state=start)
    history = list(job.history)

    with pytest.raises(InvalidTransition) as exc:
        store.transition("job-1", to_state)

    assert exc.value.code == "invalid_transition"
    assert job.state == start
    assert job.history == history


def test_transition_with_unknown_state_name_raises_invalid_transition():
    store = InMemoryJobStore()
    add_job(store)

    with pytest.raises(InvalidTransition):
        store.transition("job-1", "teleported")

    assert store.get("job-1").state == "created"


# Очередь


def test_claim_next_with_empty_store_returns_none():
    assert InMemoryJobStore().claim_next() is None


def test_claim_next_takes_oldest_queued_job_first():
    """claim_next должен брать самый старый Job по времени создания, а не по порядку вставки в dict."""
    store = InMemoryJobStore()

    # Создаём первый Job и добавляем его в store со старым временем
    older = Job.create("series_summary", {"bot_name": "X"}, "corr-1",
                       job_id="job-old", at=datetime(2024, 1, 1, tzinfo=timezone.utc))
    store.add(older)
    store.transition("job-old", "queued")

    # Создаём второй Job, добавляем его после первого, но с более свежим временем
    newer = Job.create("series_summary", {"bot_name": "Y"}, "corr-2",
                       job_id="job-new", at=datetime(2024, 12, 5, tzinfo=timezone.utc))
    store.add(newer)
    store.transition("job-new", "queued")

    # claim_next должен взять более старый Job первым, несмотря на порядок добавления
    first = store.claim_next()
    second = store.claim_next()

    assert [first.id, second.id] == ["job-old", "job-new"]
    assert first.state == "running"
    assert second.state == "running"
    assert store.claim_next() is None


def test_claim_next_ignores_jobs_not_in_queued():
    store = InMemoryJobStore()
    add_job(store, "job-1", "created")

    assert store.claim_next() is None
    assert store.get("job-1").state == "created"


def test_claim_next_skips_finished_jobs():
    store = InMemoryJobStore()
    add_job(store, "job-1", "done")
    add_job(store, "job-2", "queued")

    claimed = store.claim_next()

    assert claimed.id == "job-2"
    assert store.get("job-1").state == "done"


def test_list_by_state_returns_only_matching_jobs():
    store = InMemoryJobStore()
    add_job(store, "job-1", "queued")
    add_job(store, "job-2", "created")
    add_job(store, "job-3", "queued")

    assert [job.id for job in store.list_by_state("queued")] == ["job-1", "job-3"]
    assert store.list_by_state("failed") == []


# Ключ идемпотентности


def test_create_with_key_with_new_key_creates_job():
    store = InMemoryJobStore()
    job = make_job()

    created, saved = store.create_with_key(job, key="key-1", request_hash="hash-1")

    assert created is True
    assert saved is job
    assert store.get("job-1") is job


def test_create_with_key_same_key_and_same_hash_returns_saved_job():
    store = InMemoryJobStore()
    first = make_job("job-1")
    store.create_with_key(first, key="key-1", request_hash="hash-1")

    created, saved = store.create_with_key(make_job("job-2"), key="key-1", request_hash="hash-1")

    assert created is False
    assert saved is first
    assert [job.id for job in store.list_by_state("created")] == ["job-1"]


def test_create_with_key_same_key_and_other_hash_raises_conflict():
    store = InMemoryJobStore()
    store.create_with_key(make_job("job-1"), key="key-1", request_hash="hash-1")

    with pytest.raises(IdempotencyKeyConflict) as exc:
        store.create_with_key(make_job("job-2"), key="key-1", request_hash="hash-2")

    assert exc.value.code == "idempotency_key_conflict"
    assert exc.value.job_id == "job-1"
    assert [job.id for job in store.list_by_state("created")] == ["job-1"]


def test_create_with_key_keeps_keys_independent():
    store = InMemoryJobStore()

    created_1, _ = store.create_with_key(make_job("job-1"), key="key-1", request_hash="hash-1")
    created_2, _ = store.create_with_key(make_job("job-2"), key="key-2", request_hash="hash-2")

    assert created_1 is True
    assert created_2 is True
    assert len(store.list_by_state("created")) == 2

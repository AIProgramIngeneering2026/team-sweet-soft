"""Тесты Dispatcher и восстановления после перезапуска."""

from __future__ import annotations

from typing import Any, Callable

import pytest

from sweetsoft.core import Job, ParamError, RunContext, SkippedItem, ToolError, ToolResult
from sweetsoft.core.dispatcher import RESTART_MESSAGE, Dispatcher, recover_after_restart
from sweetsoft.core.errors import InvalidTransition
from sweetsoft.core.registry import Registry
from sweetsoft.core.store import InMemoryJobStore


class FakeTool:
    """Tool, который делает то, что ему передали в behavior, и считает запуски."""

    def __init__(self, name: str, behavior: Callable[[RunContext], Any]) -> None:
        self.name = name
        self.description = f"тестовый Tool {name}"
        self.behavior = behavior
        self.runs = 0

    def validate(self, params: dict[str, Any]) -> list[ParamError]:
        return []

    def run(self, params: dict[str, Any], context: RunContext) -> ToolResult:
        self.runs += 1
        return self.behavior(context)


def done(context: RunContext) -> ToolResult:
    return ToolResult(status="done", data={"total": 10})


def queued_job(store: InMemoryJobStore, job_id: str, tool: str) -> Job:
    job = Job.create(tool, {}, f"corr-{job_id}", job_id=job_id)
    store.add(job)
    store.transition(job_id, "queued")
    return job


def setup(behavior: Callable[[RunContext], Any] = done):
    tool = FakeTool("series_summary", behavior)
    store = InMemoryJobStore()
    return tool, store, Dispatcher(Registry([tool]), store)


def test_normal_path_from_created_to_done():
    tool, store, dispatcher = setup()
    queued_job(store, "job-1", "series_summary")

    job = dispatcher.run_next()

    assert job.state == "done"
    assert job.result.data == {"total": 10}
    assert [(t.from_state, t.to_state) for t in job.history] == [
        (None, "created"),
        ("created", "queued"),
        ("queued", "running"),
        ("running", "done"),
    ]
    assert tool.runs == 1


def test_transitions_and_tool_use_correlation_id_of_job():
    seen = {}

    def remember(context):
        seen["correlation_id"] = context.correlation_id
        return ToolResult(status="done", data={})

    _, store, dispatcher = setup(remember)
    queued_job(store, "job-1", "series_summary")

    job = dispatcher.run_next()

    assert seen["correlation_id"] == "corr-job-1"
    assert {t.correlation_id for t in job.history} == {"corr-job-1"}


def test_partial_result_gives_partial_job():
    def partial(context):
        return ToolResult(
            status="partial",
            data={},
            skipped=[SkippedItem(item="params.replays[1]", reason="corrupted_replay")],
        )

    _, store, dispatcher = setup(partial)
    queued_job(store, "job-1", "series_summary")

    assert dispatcher.run_next().state == "partial"


def test_tool_error_gives_failed_with_code_in_reason_and_text_in_message():
    def invalid_source(context):
        raise ToolError("invalid_source_run", "baseline_run_id 'job-7': Job в состоянии running")

    _, store, dispatcher = setup(invalid_source)
    queued_job(store, "job-1", "series_summary")

    job = dispatcher.run_next()

    assert job.state == "failed"
    assert job.error_code == "invalid_source_run"
    assert job.error_message == "baseline_run_id 'job-7': Job в состоянии running"
    assert job.history[-1].reason == "invalid_source_run"


def test_tool_crash_gives_failed_with_internal_error():
    def crash(context):
        raise RuntimeError("неожиданное падение")

    _, store, dispatcher = setup(crash)
    queued_job(store, "job-1", "series_summary")

    job = dispatcher.run_next()

    assert job.state == "failed"
    assert job.error_code == "internal_error"
    assert job.history[-1].reason == "internal_error"
    assert job.result is None


def test_tool_returning_not_tool_result_gives_failed_with_internal_error():
    _, store, dispatcher = setup(lambda context: None)
    queued_job(store, "job-1", "series_summary")

    job = dispatcher.run_next()

    assert job.state == "failed"
    assert job.error_code == "internal_error"


def test_tool_missing_from_registry_gives_failed_with_internal_error():
    _, store, dispatcher = setup()
    queued_job(store, "job-1", "local_match")

    job = dispatcher.run_next()

    assert job.state == "failed"
    assert job.error_code == "internal_error"


def test_empty_queue_returns_none():
    _, _, dispatcher = setup()

    assert dispatcher.run_next() is None


@pytest.mark.parametrize("outcome", ["done", "partial", "tool_error", "exception"])
def test_dispatcher_discards_outcome_when_job_is_cancelled(outcome):
    cancellation_observations = []

    def cancelled_while_running(context: RunContext) -> ToolResult:
        store.transition(context.job_id, "cancelled")
        cancellation_observations.append(context.is_cancelled())
        if outcome == "partial":
            return ToolResult(
                status="partial",
                data={"total": 9},
                skipped=[SkippedItem(item="replays[0]", reason="corrupted_replay")],
            )
        if outcome == "tool_error":
            raise ToolError("external_unavailable", "AI Arena не отвечает")
        if outcome == "exception":
            raise RuntimeError("Tool упал после отмены")
        return ToolResult(status="done", data={"total": 10})

    tool, store, dispatcher = setup(cancelled_while_running)
    queued_job(store, "job-1", "series_summary")

    job = dispatcher.run_next()

    assert cancellation_observations == [True]
    assert tool.runs == 1
    assert job.state == "cancelled"
    assert job.result is None
    assert job.error_code is None
    assert job.error_message is None
    assert [transition.to_state for transition in job.history] == [
        "created", "queued", "running", "cancelled",
    ]


def test_villain_1_two_tools_in_one_job_are_rejected():
    """З1: в одном Job одновременно работают два Tool."""
    tool, store, dispatcher = setup()
    job = queued_job(store, "job-1", "series_summary")

    assert store.claim_next() is job  # первый Tool взял Job
    assert dispatcher.run_next() is None  # второму брать нечего
    with pytest.raises(InvalidTransition):
        store.transition("job-1", "running")  # повторный старт работающего Job

    assert job.state == "running"
    assert tool.runs == 0


def test_villain_2_job_does_not_stay_running_after_restart():
    """З2: сервер перезапустился, а Job так и остался в рабочем состоянии."""
    tool, store, dispatcher = setup()
    running = queued_job(store, "job-1", "series_summary")
    store.claim_next()  # Tool работал, потом сервер перезапустился
    waiting = queued_job(store, "job-2", "series_summary")

    recovered = recover_after_restart(store)

    assert recovered == [running]
    assert running.state == "failed"
    assert running.error_code == "internal_error"
    assert running.error_message == RESTART_MESSAGE
    assert running.history[-1].reason == "internal_error"
    assert waiting.state == "queued"

    assert dispatcher.run_next() is waiting  # Job из очереди выполняется после старта
    assert waiting.state == "done"
    assert running.state == "failed"
    assert tool.runs == 1

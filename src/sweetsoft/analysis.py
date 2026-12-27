"""Сервис анализа завершенных прогонов arena_sync и фиксации решений оператора."""

from __future__ import annotations

import copy
import logging
import math
import time
from dataclasses import dataclass
from threading import BoundedSemaphore, Event, Thread
from typing import Any, TYPE_CHECKING
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from sweetsoft.analysis_models import (
    AnalysisInput,
    DecisionRequest,
    Proposal,
    Recommendation,
    ResolvedProposal,
    SyncFailure,
    SyncSuccess,
)
from sweetsoft.core.job import JobState
from sweetsoft.core.store import Job as StoredJob
from sweetsoft.core.tool import Tool, ToolError, ToolResult
from sweetsoft.event_log import log_event

if TYPE_CHECKING:
    from sweetsoft.storage.sql import SQLJobStore

DEFAULT_ANALYSIS_TIMEOUT = 5.0
DEFAULT_ANALYSIS_MAX_CONCURRENCY = 4
ALLOWED_ANALYSIS_TOOL = "arena_sync"
ALLOWED_ANALYSIS_STATES = frozenset({JobState.DONE, JobState.FAILED})

_INPUT_ADAPTER = TypeAdapter(AnalysisInput)


class AnalysisError(Exception):
    """Доменная ошибка сценария анализа, отображаемая HTTP-слоем в код контракта."""

    status: int = 500
    code: str = "internal_error"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason or self.code


class ProposalNotFound(AnalysisError):
    status = 404
    code = "proposal_not_found"

    def __init__(self) -> None:
        super().__init__("Предложение для этого прогона не найдено")


class AnalysisUnavailable(AnalysisError):
    status = 409
    code = "analysis_unavailable"

    def __init__(self) -> None:
        super().__init__("Анализ доступен только для завершенного прогона arena_sync")


class InvalidAnalysisInput(AnalysisError):
    status = 409
    code = "invalid_analysis_input"

    def __init__(self) -> None:
        super().__init__("Данные завершенного прогона не подходят для анализа")


class DecisionConflict(AnalysisError):
    status = 409
    code = "decision_conflict"

    def __init__(self) -> None:
        super().__init__("Решение по этому предложению уже зафиксировано с другими данными")


class InvalidRecommendation(AnalysisError):
    status = 502
    code = "invalid_recommendation"

    def __init__(self, *, reason: str = "invalid_recommendation") -> None:
        super().__init__("Агент вернул недопустимую рекомендацию", reason=reason)


class AnalysisTimeout(AnalysisError):
    status = 504
    code = "analysis_timeout"

    def __init__(self) -> None:
        super().__init__("Истекло время ожидания ответа агента", reason="analysis_timeout")


@dataclass(frozen=True)
class AnalysisRunContext:
    """Контекст вызова Tool анализа; идентификаторы не входят в факты совета."""

    job_id: str
    correlation_id: str
    _cancelled: Event

    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()


def allowed_actions_for(analysis_input: SyncSuccess | SyncFailure) -> frozenset[str]:
    """Закрытый перечень допустимых рекомендаций для конкретного исхода Job."""
    if isinstance(analysis_input, SyncSuccess):
        if analysis_input.new_matches > 0:
            return frozenset({"review_matches", "manual_review"})
        return frozenset({"check_selection", "manual_review"})
    if analysis_input.error_code == "external_unavailable":
        return frozenset({"check_availability", "manual_review"})
    return frozenset({"manual_review"})


def build_analysis_input(job: StoredJob) -> SyncSuccess | SyncFailure:
    """Сформировать контекст анализа только по списку разрешенных полей Job."""
    if job.tool != ALLOWED_ANALYSIS_TOOL or job.state not in ALLOWED_ANALYSIS_STATES:
        raise AnalysisUnavailable()

    if job.state == JobState.DONE:
        if job.result is None or not isinstance(job.result.data, dict):
            raise InvalidAnalysisInput()
        data = job.result.data
        if "fetched" not in data or "new_matches" not in data:
            raise InvalidAnalysisInput()
        raw_context: dict[str, Any] = {
            "status": "done",
            "fetched": data["fetched"],
            "new_matches": data["new_matches"],
        }
    else:
        raw_context = {
            "status": "failed",
            "error_code": job.error_code,
        }

    try:
        return _INPUT_ADAPTER.validate_python(raw_context)
    except ValidationError:
        raise InvalidAnalysisInput() from None


def validate_recommendation(
    raw_result: Any,
    analysis_input: SyncSuccess | SyncFailure,
    snapshot: dict[str, Any],
) -> Recommendation:
    """Проверить ответ Tool: схему, допустимость действия и совпадение каждого факта со снимком."""
    if not isinstance(raw_result, ToolResult) or raw_result.status != "done" or not isinstance(raw_result.data, dict):
        raise InvalidRecommendation(reason="invalid_tool_result")

    try:
        recommendation = Recommendation.model_validate(raw_result.data)
    except ValidationError:
        raise InvalidRecommendation(reason="invalid_schema") from None

    if recommendation.action not in allowed_actions_for(analysis_input):
        raise InvalidRecommendation(reason="disallowed_action")

    for fact in recommendation.evidence:
        if fact.field not in snapshot:
            raise InvalidRecommendation(reason="evidence_field_missing")
        expected = snapshot[fact.field]
        if type(fact.value) is not type(expected) or fact.value != expected:
            raise InvalidRecommendation(reason="evidence_mismatch")

    return recommendation


def normalize_proposal_id(proposal_id: str) -> str:
    """Проверить канонический формат UUID предложения."""
    try:
        value = str(UUID(proposal_id))
    except ValueError:
        raise ProposalNotFound() from None
    if value != proposal_id.lower():
        raise ProposalNotFound()
    return value


def run_analysis_tool(
    tool: Tool,
    snapshot: dict[str, Any],
    *,
    job_id: str,
    correlation_id: str,
    timeout: float,
    limiter: BoundedSemaphore | None = None,
) -> ToolResult:
    """Вызвать Tool анализа с ограничением времени, конкурентности и изолированной копией входа."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout анализа должен быть конечным числом больше 0")

    deadline = time.monotonic() + timeout
    if limiter is not None and not limiter.acquire(timeout=timeout):
        raise AnalysisTimeout()

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        if limiter is not None:
            limiter.release()
        raise AnalysisTimeout()

    cancelled = Event()
    finished = Event()
    outcome: dict[str, Any] = {}
    context = AnalysisRunContext(job_id=job_id, correlation_id=correlation_id, _cancelled=cancelled)

    def invoke() -> None:
        try:
            errors = tool.validate(copy.deepcopy(snapshot))
            if errors:
                outcome["error"] = InvalidRecommendation(reason="tool_validation_failed")
                return
            outcome["result"] = tool.run(copy.deepcopy(snapshot), context)
        except TimeoutError:
            outcome["error"] = AnalysisTimeout()
        except ToolError as exc:
            if exc.code == "analysis_timeout":
                outcome["error"] = AnalysisTimeout()
            else:
                outcome["error"] = InvalidRecommendation(reason="tool_error")
        except Exception:
            outcome["error"] = InvalidRecommendation(reason="tool_error")
        finally:
            finished.set()
            if limiter is not None:
                limiter.release()

    worker = Thread(target=invoke, daemon=True)
    try:
        worker.start()
    except Exception:
        if limiter is not None:
            limiter.release()
        raise

    if not finished.wait(timeout=remaining):
        cancelled.set()
        raise AnalysisTimeout()

    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


class AnalysisService:
    """Оркестрация анализа завершенного прогона и фиксации решения оператора."""

    def __init__(
        self,
        store: SQLJobStore,
        tool: Tool,
        *,
        timeout: float = DEFAULT_ANALYSIS_TIMEOUT,
        limiter: BoundedSemaphore | None = None,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout анализа должен быть конечным числом больше 0")
        self._store = store
        self._tool = tool
        self._timeout = timeout
        self._limiter = limiter

    def analyze_run(self, run_id: str, *, correlation_id: str) -> Proposal:
        self._store.check_health()
        job = self._store.get(run_id)
        if job.tool != ALLOWED_ANALYSIS_TOOL or job.state not in ALLOWED_ANALYSIS_STATES:
            raise AnalysisUnavailable()

        existing = self._store.get_proposal_by_run(run_id)
        if existing is not None:
            log_event(
                logging.INFO,
                "analysis_proposal_returned",
                correlation_id=correlation_id,
                job_id=run_id,
                proposal_id=str(existing.proposal_id),
                action=existing.recommendation.action,
                replayed=True,
            )
            return existing

        analysis_input = build_analysis_input(job)
        # Снимок входа создаем до вызова Tool, чтобы сохранить исходные значения для проверки.
        snapshot = analysis_input.model_dump()

        try:
            raw_result = run_analysis_tool(
                self._tool,
                snapshot,
                job_id=job.id,
                correlation_id=correlation_id,
                timeout=self._timeout,
                limiter=self._limiter,
            )
            recommendation = validate_recommendation(raw_result, analysis_input, snapshot)
        except AnalysisError as exc:
            log_event(
                logging.WARNING,
                "analysis_rejected",
                correlation_id=correlation_id,
                job_id=run_id,
                error_code=exc.code,
                reason=exc.reason,
            )
            raise

        created, proposal = self._store.save_proposal(run_id, recommendation)
        log_event(
            logging.INFO,
            "analysis_proposal_created" if created else "analysis_proposal_returned",
            correlation_id=correlation_id,
            job_id=run_id,
            proposal_id=str(proposal.proposal_id),
            action=proposal.recommendation.action,
            replayed=not created,
        )
        return proposal

    def get_analysis(self, run_id: str) -> Proposal:
        self._store.check_health()
        self._store.get(run_id)
        proposal = self._store.get_proposal_by_run(run_id)
        if proposal is None:
            raise ProposalNotFound()
        return proposal

    def record_decision(
        self,
        run_id: str,
        proposal_id: str,
        decision_request: DecisionRequest,
        *,
        correlation_id: str,
    ) -> ResolvedProposal:
        self._store.check_health()
        self._store.get(run_id)
        normalized_pid = normalize_proposal_id(proposal_id)
        try:
            created, proposal = self._store.save_decision(run_id, normalized_pid, decision_request)
        except DecisionConflict:
            log_event(
                logging.WARNING,
                "analysis_decision_conflict",
                correlation_id=correlation_id,
                job_id=run_id,
                proposal_id=normalized_pid,
                error_code="decision_conflict",
            )
            raise

        log_event(
            logging.INFO,
            "analysis_decision_saved",
            correlation_id=correlation_id,
            job_id=run_id,
            proposal_id=str(proposal.proposal_id),
            choice=proposal.decision.choice,
            replayed=not created,
        )
        return proposal

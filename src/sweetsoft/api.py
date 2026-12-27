"""HTTP-приложение сервиса."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from threading import BoundedSemaphore
from typing import Annotated, Any
from uuid import UUID

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from sweetsoft.adapters.arena import DEFAULT_BASE_URL, DEFAULT_DEADLINE, DEFAULT_TIMEOUT, ArenaAdapter
from sweetsoft.analysis import (
    AnalysisService,
    DEFAULT_ANALYSIS_MAX_CONCURRENCY,
    DEFAULT_ANALYSIS_TIMEOUT,
    DecisionConflict,
    normalize_proposal_id,
)
from sweetsoft.analysis_models import DecisionRequest, Proposal
from sweetsoft.api_errors import APIError, CORRELATION_ID_HEADER, install_error_handling, validation_details
from sweetsoft.api_models import Error, Health, Liveness, Run, RunList, ToolList
from sweetsoft.core.dispatcher import Dispatcher, log_job_finished, recover_after_restart
from sweetsoft.core.errors import InvalidTransition
from sweetsoft.core.job import Job, JobState
from sweetsoft.core.registry import Registry
from sweetsoft.core.store import Job as StoredJob
from sweetsoft.core.tool import ParamError, Tool
from sweetsoft.event_log import application_logging, log_event
from sweetsoft.storage import create_job_store
from sweetsoft.storage.sql import SQLJobStore, SchemaVersionMismatch
from sweetsoft.tools.ab_compare import AbCompare
from sweetsoft.tools.arena_analysis_mock import MockArenaAnalysisTool
from sweetsoft.tools.arena_sync import ArenaSync
from sweetsoft.tools.sc2_replay_parser import SC2ReplayParser
from sweetsoft.tools.series_summary import SeriesSummary

MAX_BODY_BYTES = 100 * 1024 * 1024
IDEMPOTENCY_KEY_PATTERN = r"^[!-~]+$"
RUN_ID_PARAMETER = {"name": "run_id", "in": "path", "required": True, "schema": {"type": "string"}}
PROPOSAL_ID_PARAMETER = {"name": "proposal_id", "in": "path", "required": True, "schema": {"type": "string"}}
CORRELATION_HEADER = {CORRELATION_ID_HEADER: {
    "description": "Уникальный UUID, назначенный сервисом текущему HTTP-запросу",
    "schema": {"type": "string", "format": "uuid"},
}}
RUN_CREATION_HEADERS = {**CORRELATION_HEADER, "Location": {"schema": {"type": "string"}}}


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    tool: str = Field(min_length=1)
    params: dict[str, Any]


def create_registry(store: SQLJobStore) -> Registry:
    arena = ArenaAdapter(
        base_url=os.environ.get("SWEETSOFT_ARENA_BASE_URL", DEFAULT_BASE_URL),
        token=os.environ.get("SWEETSOFT_ARENA_TOKEN"),
        timeout=float(os.environ.get("SWEETSOFT_ARENA_TIMEOUT", str(DEFAULT_TIMEOUT))),
        deadline=float(os.environ.get("SWEETSOFT_ARENA_DEADLINE", str(DEFAULT_DEADLINE))),
    )
    return Registry([SeriesSummary(SC2ReplayParser()), AbCompare(store), ArenaSync(arena, store)])


def create_analysis_tool() -> Tool:
    return MockArenaAnalysisTool()


def analysis_timeout() -> float:
    return float(os.environ.get("SWEETSOFT_ANALYSIS_TIMEOUT", str(DEFAULT_ANALYSIS_TIMEOUT)))


def analysis_max_concurrency() -> int:
    value = int(os.environ.get("SWEETSOFT_ANALYSIS_MAX_CONCURRENCY", str(DEFAULT_ANALYSIS_MAX_CONCURRENCY)))
    if value < 1:
        raise ValueError("SWEETSOFT_ANALYSIS_MAX_CONCURRENCY должен быть не меньше 1")
    return value


async def run_worker(store: SQLJobStore, registry: Registry, wake: asyncio.Event, stop: asyncio.Event) -> None:
    dispatcher = Dispatcher(registry, store)
    recovered = False
    while not stop.is_set():
        wake.clear()
        try:
            if not recovered:
                await run_in_threadpool(store.check_health)
                try:
                    await run_in_threadpool(recover_after_restart, store)
                except InvalidTransition:
                    # Запрос на отмену мог изменить Job между чтением и восстановлением.
                    continue
                recovered = True
            if await run_in_threadpool(dispatcher.run_next) is not None:
                continue
        except (SQLAlchemyError, SchemaVersionMismatch):
            log_event(logging.DEBUG, "worker_database_unavailable", error_code="service_unavailable")
        try:
            await asyncio.wait_for(wake.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    with application_logging():
        store = create_job_store()
        wake, stop = asyncio.Event(), asyncio.Event()
        try:
            registry = create_registry(store)
            app.state.job_store = store
            app.state.registry = registry
            app.state.analysis_tool = create_analysis_tool()
            app.state.analysis_timeout = analysis_timeout()
            app.state.analysis_limiter = BoundedSemaphore(analysis_max_concurrency())
            app.state.wake_worker = wake
            worker = asyncio.create_task(run_worker(store, registry, wake, stop))
            try:
                yield
            finally:
                stop.set()
                wake.set()
                await worker
        finally:
            store.close()


app = FastAPI(title="Sweet Soft", lifespan=lifespan)
install_error_handling(app)


def api_responses(*errors: int) -> dict:
    return {
        200: {"headers": CORRELATION_HEADER},
        **{status: {"model": Error, "headers": CORRELATION_HEADER} for status in errors},
    }


def run_summary(job: StoredJob) -> dict:
    return {
        "id": job.id,
        "tool": job.tool,
        "status": job.state,
        "created_at": job.history[0].at.isoformat(),
        "updated_at": job.history[-1].at.isoformat(),
        "error_code": job.error_code,
    }


def run_payload(job: StoredJob) -> dict:
    params = job.params
    if job.tool == SeriesSummary.name and "replays" in params:
        replays = []
        for replay in params["replays"]:
            content = base64.b64decode(replay["content_base64"])
            replays.append({
                "name": replay["name"],
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            })
        params = {**params, "replays": replays}
    return {
        **run_summary(job),
        "params": params,
        "result": (
            {"data": job.result.data, "skipped": [asdict(item) for item in job.result.skipped],
             "warnings": job.result.warnings}
            if job.result is not None else None
        ),
        "error_message": job.error_message,
        "history": [
            {"from": event.from_state, "to": event.to_state, "at": event.at.isoformat(),
             "reason": event.reason, "correlation_id": event.correlation_id}
            for event in job.history
        ],
    }


def require_json_value(value: str) -> None:
    raise ValueError(f"Константа {value} недопустима в JSON")


async def read_json_body(request: Request) -> bytearray:
    media_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise APIError(415, "unsupported_media_type", "Ожидается Content-Type: application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise APIError(413, "payload_too_large", "Тело запроса больше 100 МБ")
        body.extend(chunk)
    return body


async def read_run_request(request: Request) -> CreateRunRequest:
    body = await read_json_body(request)
    return await run_in_threadpool(parse_run_request, body)


def parse_run_request(body: bytearray) -> CreateRunRequest:
    try:
        data = json.loads(body, parse_constant=require_json_value)
        # Дополнительно отсекает числа за диапазоном float и суррогаты Unicode.
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return CreateRunRequest.model_validate(data)
    except ValidationError as exc:
        raise validation_details(exc.errors()) from None
    except (UnicodeError, ValueError, RecursionError):
        raise APIError.invalid_params([ParamError("body", "Ожидается корректный JSON")]) from None


async def read_decision_request(request: Request) -> DecisionRequest:
    body = await read_json_body(request)
    return await run_in_threadpool(parse_decision_request, body)


def parse_decision_request(body: bytearray) -> DecisionRequest:
    try:
        data = json.loads(body, parse_constant=require_json_value)
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return DecisionRequest.model_validate(data)
    except ValidationError as exc:
        raise validation_details(exc.errors()) from None
    except (UnicodeError, ValueError, RecursionError):
        raise APIError.invalid_params([ParamError("body", "Ожидается корректный JSON")]) from None


def create_queued_job(
    store: SQLJobStore,
    registry: Registry,
    payload: CreateRunRequest,
    correlation_id: str,
    key: str | None,
) -> tuple[bool, StoredJob]:
    if key is not None:
        store.check_health()
        canonical = json.dumps(payload.model_dump(), sort_keys=True, separators=(",", ":"))
        request_hash = hashlib.sha256(canonical.encode()).hexdigest()
        previous = store.find_by_key(key, request_hash)
        if previous is not None:
            return False, previous

    errors = registry.get(payload.tool).validate(payload.params)
    if errors:
        raise APIError.invalid_params([ParamError(f"params.{err.field}", err.message) for err in errors])
    if key is None:
        store.check_health()

    job = Job.create(payload.tool, payload.params, correlation_id)
    job.enqueue(correlation_id)
    if key is not None:
        return store.create_with_key(job, key=key, request_hash=request_hash)
    store.add(job)
    return True, job


@app.post(
    "/runs", operation_id="createRun", tags=["runs"], status_code=201, response_model=Run,
    responses={
        **api_responses(409, 413, 415, 422, 500, 503),
        201: {"headers": RUN_CREATION_HEADERS},
        200: {
            "model": Run,
            "description": "Повтор запроса",
            "headers": {
                **RUN_CREATION_HEADERS,
                "Idempotent-Replayed": {"schema": {"type": "string", "const": "true"}},
            },
        },
    },
    openapi_extra={"requestBody": {
        "required": True, "content": {"application/json": {"schema": CreateRunRequest.model_json_schema()}},
    }},
)
async def create_run(
    request: Request,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=255,
                                      pattern=IDEMPOTENCY_KEY_PATTERN)] = None,
) -> JSONResponse:
    # fullmatch также запрещает перевод строки в конце значения.
    if key is not None and not re.fullmatch(r"[!-~]{1,255}", key):
        raise APIError.invalid_params([ParamError("header.Idempotency-Key", "Нужно от 1 до 255 символов ASCII")])
    payload = await read_run_request(request)
    created, job = await run_in_threadpool(
        create_queued_job, request.app.state.job_store, request.app.state.registry,
        payload, request.state.correlation_id, key,
    )
    request.state.job_id = job.id
    headers = {"Location": f"/runs/{job.id}"}
    if created:
        request.app.state.wake_worker.set()
    else:
        headers["Idempotent-Replayed"] = "true"
    return JSONResponse(await run_in_threadpool(run_payload, job), 201 if created else 200, headers)


@app.get(
    "/runs", operation_id="listRuns", tags=["runs"],
    response_model=RunList, responses=api_responses(422, 500, 503),
)
def list_runs(
    request: Request,
    status: JobState | None = None,
    tool: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    if tool is not None and "\x00" in tool:
        raise APIError.invalid_params([ParamError("query.tool", "Имя Tool содержит нулевой символ")])
    store = request.app.state.job_store
    store.check_health()
    total, items = store.list_runs(state=status, tool=tool, limit=limit, offset=offset)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def normalized_run_id(run_id: str) -> str:
    try:
        value = str(UUID(run_id))
    except ValueError:
        raise APIError.run_not_found() from None
    if value != run_id.lower():
        raise APIError.run_not_found()
    return value


def analysis_service(request: Request) -> AnalysisService:
    return AnalysisService(
        request.app.state.job_store,
        request.app.state.analysis_tool,
        timeout=request.app.state.analysis_timeout,
        limiter=request.app.state.analysis_limiter,
    )


@app.get(
    "/runs/{run_id}", operation_id="getRun", tags=["runs"],
    response_model=Run, responses=api_responses(404, 500, 503),
    openapi_extra={"parameters": [RUN_ID_PARAMETER]},
)
def get_run(request: Request) -> dict:
    run_id = normalized_run_id(request.path_params["run_id"])
    request.state.job_id = run_id
    store = request.app.state.job_store
    store.check_health()
    try:
        job = store.get(run_id)
    except KeyError:
        raise APIError.run_not_found() from None
    return run_payload(job)


@app.post(
    "/runs/{run_id}/cancel", operation_id="cancelRun", tags=["runs"],
    response_model=Run, responses=api_responses(404, 409, 500, 503),
    openapi_extra={"parameters": [RUN_ID_PARAMETER]},
)
def cancel_run(request: Request) -> dict:
    run_id = normalized_run_id(request.path_params["run_id"])
    request.state.job_id = run_id
    store = request.app.state.job_store
    store.check_health()
    try:
        job = store.transition(
            run_id, JobState.CANCELLED, reason="cancelled_by_user",
            correlation_id=request.state.correlation_id,
        )
    except KeyError:
        raise APIError.run_not_found() from None
    if job.history[-1].from_state != JobState.RUNNING:
        log_job_finished(job)
    return run_payload(job)


@app.post(
    "/runs/{run_id}/analysis", operation_id="analyzeRun", tags=["runs"],
    response_model=Proposal, responses=api_responses(404, 409, 500, 502, 503, 504),
    openapi_extra={"parameters": [RUN_ID_PARAMETER]},
)
async def analyze_run(request: Request) -> Proposal:
    run_id = normalized_run_id(request.path_params["run_id"])
    request.state.job_id = run_id
    service = analysis_service(request)
    try:
        proposal = await run_in_threadpool(
            service.analyze_run, run_id, correlation_id=request.state.correlation_id,
        )
    except KeyError:
        raise APIError.run_not_found() from None
    request.state.proposal_id = str(proposal.proposal_id)
    return proposal


@app.get(
    "/runs/{run_id}/analysis", operation_id="getRunAnalysis", tags=["runs"],
    response_model=Proposal, responses=api_responses(404, 500, 503),
    openapi_extra={"parameters": [RUN_ID_PARAMETER]},
)
def get_run_analysis(request: Request) -> Proposal:
    run_id = normalized_run_id(request.path_params["run_id"])
    request.state.job_id = run_id
    service = analysis_service(request)
    try:
        proposal = service.get_analysis(run_id)
    except KeyError:
        raise APIError.run_not_found() from None
    request.state.proposal_id = str(proposal.proposal_id)
    return proposal


@app.post(
    "/runs/{run_id}/analysis/{proposal_id}/decision", operation_id="decideRunAnalysis", tags=["runs"],
    response_model=Proposal, responses=api_responses(404, 409, 413, 415, 422, 500, 503),
    openapi_extra={
        "parameters": [RUN_ID_PARAMETER, PROPOSAL_ID_PARAMETER],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": DecisionRequest.model_json_schema()}},
        },
    },
)
async def decide_run_analysis(request: Request) -> Proposal:
    payload = await read_decision_request(request)
    run_id = normalized_run_id(request.path_params["run_id"])
    request.state.job_id = run_id
    raw_proposal_id = request.path_params["proposal_id"]
    service = analysis_service(request)
    try:
        proposal = await run_in_threadpool(
            service.record_decision,
            run_id,
            raw_proposal_id,
            payload,
            correlation_id=request.state.correlation_id,
        )
    except KeyError:
        raise APIError.run_not_found() from None
    except DecisionConflict:
        request.state.proposal_id = normalize_proposal_id(raw_proposal_id)
        raise
    request.state.proposal_id = str(proposal.proposal_id)
    return proposal


@app.get("/tools", operation_id="listTools", tags=["tools"], response_model=ToolList, responses=api_responses(500))
def list_tools(request: Request) -> dict:
    return {"items": [
        {"name": tool.name, "description": tool.description}
        for tool in request.app.state.registry.list()
    ]}


@app.get("/health/live", operation_id="getLiveness", tags=["service"],
         response_model=Liveness, responses=api_responses(500))
async def get_liveness() -> dict:
    """Проверить, отвечает ли приложение, без обращения к БД и внешним сервисам."""
    return {"status": "ok"}


@app.get("/health/ready", operation_id="getReadiness", tags=["service"],
         response_model=Health, responses=api_responses(500, 503))
@app.get("/health", operation_id="getHealth", tags=["service"], response_model=Health, responses=api_responses(500, 503))
def get_health(request: Request) -> dict:
    """Проверить доступ к таблицам и актуальность миграций перед приемом Job."""
    request.app.state.job_store.check_health()
    return {"status": "ok", "checks": {"db": "ok"}}

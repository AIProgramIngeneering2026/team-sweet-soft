"""Модели ответов, публикуемые FastAPI в OpenAPI."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from sweetsoft.core.job import JobState
from sweetsoft.core.tool import ParamError, SkippedItem

RunId = Annotated[str, Field(json_schema_extra={"format": "uuid"})]
Timestamp = Annotated[str, Field(json_schema_extra={"format": "date-time"})]
JobErrorCode = Literal[
    "external_unavailable", "external_bad_response", "invalid_source_run",
    "no_valid_replays", "internal_error",
]
ErrorCode = Literal[
    "invalid_params", "unknown_tool", "payload_too_large", "unsupported_media_type",
    "idempotency_key_conflict", "invalid_transition", "run_not_found", "route_not_found",
    "method_not_allowed", "http_error", "internal_error", "service_unavailable",
    "proposal_not_found", "analysis_unavailable", "invalid_analysis_input",
    "decision_conflict", "invalid_recommendation", "analysis_timeout",
]


class ErrorDetails(BaseModel):
    code: ErrorCode
    message: str
    correlation_id: str
    details: list[ParamError] = Field(default_factory=list)


class Error(BaseModel):
    error: ErrorDetails


class RunSummary(BaseModel):
    id: RunId
    tool: str
    status: JobState
    created_at: Timestamp
    updated_at: Timestamp
    error_code: JobErrorCode | None


class RunResult(BaseModel):
    data: dict[str, Any]
    skipped: list[SkippedItem]
    warnings: list[str]


class RunTransition(BaseModel):
    from_state: JobState | None = Field(alias="from")
    to: JobState
    at: Timestamp
    reason: str | None
    correlation_id: str


class Run(RunSummary):
    params: dict[str, Any]
    result: RunResult | None
    error_message: str | None
    history: list[RunTransition]


class RunList(BaseModel):
    items: list[RunSummary]
    total: int
    limit: int
    offset: int


class ToolInfo(BaseModel):
    name: str
    description: str


class ToolList(BaseModel):
    items: list[ToolInfo]


class HealthChecks(BaseModel):
    db: Literal["ok"]


class Liveness(BaseModel):
    status: Literal["ok"]


class Health(Liveness):
    checks: HealthChecks

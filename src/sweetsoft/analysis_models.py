"""Контракт разбора arena_sync. Правила применения описаны в docs/p8-contract.md."""

from typing import Annotated, Literal, Union
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from sweetsoft.api_models import JobErrorCode

Count = Annotated[int, Field(strict=True, ge=0)]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Action = Literal["review_matches", "check_selection", "check_availability", "manual_review"]


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SyncSuccess(_ClosedModel):
    status: Literal["done"]
    fetched: Count
    new_matches: Count


class SyncFailure(_ClosedModel):
    status: Literal["failed"]
    error_code: JobErrorCode


AnalysisInput = Annotated[Union[SyncSuccess, SyncFailure], Field(discriminator="status")]


class Evidence(_ClosedModel):
    field: Literal["status", "fetched", "new_matches", "error_code"]
    value: str | Count


class Recommendation(_ClosedModel):
    """Только данные Tool. Сопоставление с конкретным Job выполняет сервис."""

    action: Action
    reason: NonBlank
    evidence: list[Evidence] = Field(min_length=1)
    confidence: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)


class DecisionRequest(_ClosedModel):
    choice: Literal["accept", "reject"]
    comment: NonBlank


class Decision(DecisionRequest):
    decided_at: AwareDatetime


class _Proposal(_ClosedModel):
    run_id: UUID
    proposal_id: UUID
    created_at: AwareDatetime
    recommendation: Recommendation


class PendingProposal(_Proposal):
    status: Literal["pending_operator"]
    decision: None


class ResolvedProposal(_Proposal):
    status: Literal["decided"]
    decision: Decision


Proposal = Annotated[Union[PendingProposal, ResolvedProposal], Field(discriminator="status")]

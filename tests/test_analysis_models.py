"""Проверки контракта без запуска API и обращения к AI Arena."""

import json
import re
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from sweetsoft.analysis_models import (
    AnalysisInput,
    Decision,
    DecisionRequest,
    Proposal,
    Recommendation,
)


def test_contract_examples():
    doc = (Path(__file__).parents[1] / "docs" / "p8-contract.md").read_text(encoding="utf-8")
    examples = re.findall(r"```json\n(.*?)\n```", doc, re.DOTALL)
    success, failure, advice, pending, request, decision = map(json.loads, examples)
    inputs = TypeAdapter(AnalysisInput)
    assert inputs.validate_python(success).new_matches == 3
    assert inputs.validate_python(failure).error_code == "external_unavailable"
    assert Recommendation.model_validate(advice).action == "check_availability"
    proposals = TypeAdapter(Proposal)
    assert proposals.validate_python(pending).decision is None
    assert DecisionRequest.model_validate(request).choice == "accept"
    saved = Decision.model_validate(decision)
    resolved = proposals.validate_python({**pending, "status": "decided", "decision": decision})
    assert resolved.decision == saved
    assert saved.comment == request["comment"]


@pytest.mark.parametrize("extra", [
    {"token": "secret"}, {"new_matches": True}, {"fetched": -1}, {"new_matches": 5},
])
def test_input_rejects_unexpected_or_invalid_fields(extra):
    params = {"status": "done", "fetched": 2, "new_matches": 1}
    with pytest.raises(ValidationError):
        TypeAdapter(AnalysisInput).validate_python({**params, **extra})


@pytest.mark.parametrize("count", [0, 2])
def test_all_fetched_matches_can_be_new(count):
    params = {"status": "done", "fetched": count, "new_matches": count}
    assert TypeAdapter(AnalysisInput).validate_python(params).new_matches == count


@pytest.mark.parametrize("code", ["invalid_source_run", "no_valid_replays"])
def test_sync_rejects_errors_from_other_tools(code):
    with pytest.raises(ValidationError):
        TypeAdapter(AnalysisInput).validate_python({"status": "failed", "error_code": code})


@pytest.mark.parametrize("confidence", [0, 1, 1.0])
def test_confidence_bounds(confidence):
    advice = Recommendation(action="review_matches", reason="Проверить матчи",
                            evidence=[{"field": "new_matches", "value": 2}],
                            confidence=confidence)
    assert advice.confidence == confidence


@pytest.mark.parametrize("second", [2, 3])
def test_duplicate_evidence_field(second):
    facts = [{"field": "new_matches", "value": n} for n in (2, second)]
    with pytest.raises(ValidationError, match="только один раз"):
        Recommendation(action="review_matches", reason="Проверить матчи",
                       evidence=facts, confidence=1)


@pytest.mark.parametrize("change", [
    {"approved": True}, {"decision": "accept"}, {"status": "done"},
    {"action": "run_again"}, {"reason": "  "}, {"evidence": []},
    {"evidence": [{"field": "token", "value": "secret"}]},
    {"confidence": -0.1}, {"confidence": 1.1}, {"confidence": True},
    {"confidence": "1"}, {"confidence": float("nan")},
    {"confidence": float("inf")}, {"confidence": float("-inf")},
])
def test_invalid_recommendation(change):
    data = dict(action="check_selection", reason="Проверить выборку",
                evidence=[{"field": "new_matches", "value": 0}], confidence=0)
    Recommendation.model_validate(data)
    with pytest.raises(ValidationError):
        Recommendation.model_validate({**data, **change})


@pytest.mark.parametrize("change", [
    {"comment": " \t"}, {"comment": "Текст\x00с нулем"},
    {"choice": "approve"}, {"decided_at": "2026-12-27T09:00:00Z"},
])
def test_invalid_decision_request(change):
    with pytest.raises(ValidationError):
        DecisionRequest.model_validate({"choice": "reject", "comment": "Уже проверено", **change})

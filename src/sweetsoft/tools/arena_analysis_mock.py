"""Mock-агент рекомендаций по завершенному прогону arena_sync."""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter, ValidationError

from sweetsoft.analysis_models import AnalysisInput, SyncSuccess
from sweetsoft.core.tool import ParamError, RunContext, ToolResult

_INPUT_ADAPTER = TypeAdapter(AnalysisInput)


class MockArenaAnalysisTool:
    """Детерминированный локальный mock через контракт Tool без доступа к БД и сети."""

    name = "arena_sync_analysis"
    description = "Mock-агент рекомендаций по завершенному прогону arena_sync"

    def validate(self, params: dict[str, Any]) -> list[ParamError]:
        if not isinstance(params, dict):
            return [ParamError("params", "ожидается словарь параметров анализа")]
        try:
            _INPUT_ADAPTER.validate_python(params)
        except ValidationError as exc:
            errors = []
            for err in exc.errors():
                field = ".".join(str(part) for part in err["loc"]) or "params"
                errors.append(ParamError(field, err["msg"]))
            return errors
        return []

    def run(self, params: dict[str, Any], context: RunContext) -> ToolResult:
        if context.is_cancelled():
            raise TimeoutError("Анализ прерван до начала выполнения")
        parsed = _INPUT_ADAPTER.validate_python(params)

        if isinstance(parsed, SyncSuccess):
            if parsed.new_matches > 0:
                data = {
                    "action": "review_matches",
                    "reason": (
                        f"Сохранены новые матчи ({parsed.new_matches} из {parsed.fetched}). "
                        "Проверьте их результаты."
                    ),
                    "evidence": [
                        {"field": "status", "value": "done"},
                        {"field": "fetched", "value": parsed.fetched},
                        {"field": "new_matches", "value": parsed.new_matches},
                    ],
                    "confidence": 1,
                }
            else:
                data = {
                    "action": "check_selection",
                    "reason": "Новых матчей не обнаружено. Проверьте выборку матчей и параметры бота.",
                    "evidence": [
                        {"field": "status", "value": "done"},
                        {"field": "fetched", "value": parsed.fetched},
                        {"field": "new_matches", "value": 0},
                    ],
                    "confidence": 0.8,
                }
        elif parsed.error_code == "external_unavailable":
            data = {
                "action": "check_availability",
                "reason": "AI Arena недоступна. Проверьте доступность сервиса перед новой синхронизацией.",
                "evidence": [{"field": "error_code", "value": "external_unavailable"}],
                "confidence": 0.9,
            }
        elif parsed.error_code == "external_bad_response":
            data = {
                "action": "manual_review",
                "reason": "AI Arena вернула некорректный ответ. Разберите прогон вручную.",
                "evidence": [
                    {"field": "status", "value": "failed"},
                    {"field": "error_code", "value": "external_bad_response"},
                ],
                "confidence": 0.85,
            }
        else:
            data = {
                "action": "manual_review",
                "reason": "Прогон завершился внутренней ошибкой. Разберите прогон вручную.",
                "evidence": [
                    {"field": "status", "value": "failed"},
                    {"field": "error_code", "value": "internal_error"},
                ],
                "confidence": 0.85,
            }

        if context.is_cancelled():
            raise TimeoutError("Анализ прерван во время выполнения")
        return ToolResult(status="done", data=data)

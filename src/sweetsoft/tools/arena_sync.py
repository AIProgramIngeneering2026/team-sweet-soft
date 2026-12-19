"""Инструмент синхронизации матчей AI Arena."""

from __future__ import annotations

from typing import Any

from sweetsoft.adapters.arena import ArenaAdapter
from sweetsoft.core.tool import ParamError, RunContext, ToolResult
from sweetsoft.storage.sql import SQLJobStore


class ArenaSync:
    name = "arena_sync"
    description = "Синхронизация матчей бота с AI Arena"

    def __init__(self, adapter: ArenaAdapter, store: SQLJobStore) -> None:
        self._adapter = adapter
        self._store = store

    def validate(self, params: dict[str, Any]) -> list[ParamError]:
        bot_id = params.get("bot_id")
        if "bot_id" not in params:
            return [ParamError("bot_id", "обязательное поле")]
        if type(bot_id) is not int or bot_id <= 0:
            return [ParamError("bot_id", "ожидается целое число больше нуля")]
        return []

    def run(self, params: dict[str, Any], context: RunContext) -> ToolResult:
        matches = self._adapter.fetch_matches(
            params["bot_id"], context.is_cancelled,
            job_id=context.job_id, correlation_id=context.correlation_id,
        )
        new_matches = 0
        if not context.is_cancelled():
            # Незавершённый матч можно сохранить, когда появится его результат.
            completed = [match for match in matches if match["result"] is not None]
            new_matches = self._store.save_arena_matches(completed)
        return ToolResult(status="done", data={"fetched": len(matches), "new_matches": new_matches})

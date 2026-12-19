"""Чтение матчей бота через публичный Data API AI Arena."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from sweetsoft.core.tool import ToolError
from sweetsoft.event_log import log_event

DEFAULT_BASE_URL = "https://aiarena.net"
DEFAULT_TIMEOUT = 10.0
DEFAULT_DEADLINE = 30.0
MAX_ATTEMPTS = 3
MATCHES_PATH = "/api/matches/"


class ArenaAdapter:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        deadline: float = DEFAULT_DEADLINE,
    ) -> None:
        for value in (timeout, deadline):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("Таймаут и дедлайн AI Arena должны быть положительными конечными числами")
        self._matches_url = httpx.URL(base_url.rstrip("/") + MATCHES_PATH)
        self._headers = {"Accept": "application/json"}
        if token:
            self._headers["Authorization"] = f"Token {token}"
        self._timeout = timeout
        self._deadline = deadline

    def fetch_matches(
        self, bot_id: int, is_cancelled: Callable[[], bool], *,
        job_id: str | None = None, correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        # Dispatcher запускает синхронный Tool в рабочем потоке.
        log_fields = {"job_id": job_id, "correlation_id": correlation_id, "tool": "arena_sync"}
        return asyncio.run(self._fetch_with_deadline(bot_id, is_cancelled, log_fields))

    async def _fetch_with_deadline(
        self, bot_id: int, is_cancelled: Callable[[], bool], log_fields: dict[str, str | None],
    ) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._deadline
        try:
            matches = await asyncio.wait_for(
                self._fetch_matches(bot_id, is_cancelled, deadline, log_fields), self._deadline
            )
            if loop.time() < deadline:
                return matches
        except asyncio.TimeoutError:
            pass
        raise ToolError("external_unavailable", "Истёк общий срок ожидания AI Arena")

    async def _fetch_matches(
        self, bot_id: int, is_cancelled: Callable[[], bool], deadline: float,
        log_fields: dict[str, str | None],
    ) -> list[dict[str, Any]]:
        url = self._matches_url.copy_merge_params({"bot": bot_id, "ordering": "id"})
        visited: set[httpx.URL] = set()
        seen_match_ids: set[int] = set()
        matches: list[dict[str, Any]] = []
        headers = self._headers.copy()
        if log_fields["correlation_id"] is not None:
            headers["X-Correlation-ID"] = log_fields["correlation_id"]
        async with httpx.AsyncClient(headers=headers, timeout=self._timeout) as client:
            while True:
                if url in visited:
                    raise ToolError("external_bad_response", "AI Arena повторила ссылку на страницу")
                visited.add(url)

                response = await self._request_page(client, url, is_cancelled, deadline, log_fields)
                if response is None:
                    break
                page = self._parse_page(response)
                for match in page["results"]:
                    match_id = match.get("id") if isinstance(match, dict) else None
                    if type(match_id) is not int or not 0 < match_id < 2**63 or "result" not in match:
                        raise ToolError("external_bad_response", "AI Arena вернула матч без допустимого id или результата")
                    if match_id in seen_match_ids:
                        raise ToolError("external_bad_response", "AI Arena повторила id матча")
                    seen_match_ids.add(match_id)
                    matches.append(match)
                if page["next"] is None:
                    break
                next_url = url.join(page["next"])
                if (
                    (next_url.scheme, next_url.netloc, next_url.path)
                    != (self._matches_url.scheme, self._matches_url.netloc, self._matches_url.path)
                    or next_url.username or next_url.password
                ):
                    raise ToolError("external_bad_response", "Некорректная ссылка на страницу AI Arena")
                url = next_url
        return matches

    async def _request_page(
        self, client: httpx.AsyncClient, url: httpx.URL, is_cancelled: Callable[[], bool], deadline: float,
        log_fields: dict[str, str | None],
    ) -> httpx.Response | None:
        loop = asyncio.get_running_loop()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if is_cancelled():
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            delay = 0.0
            log_event(logging.INFO, "arena_attempt_started", **log_fields, attempt=attempt)
            try:
                response = await asyncio.wait_for(client.get(url), min(self._timeout, remaining))
            except (asyncio.TimeoutError, httpx.TimeoutException):
                log_event(logging.WARNING, "arena_attempt_finished", **log_fields,
                          attempt=attempt, outcome="timeout")
                if remaining <= self._timeout:
                    raise asyncio.TimeoutError from None
                message = "Истёк таймаут запроса к AI Arena"
            except httpx.RequestError:
                log_event(logging.WARNING, "arena_attempt_finished", **log_fields,
                          attempt=attempt, outcome="request_error")
                raise ToolError("external_unavailable", "AI Arena недоступна") from None
            except asyncio.CancelledError:
                log_event(logging.WARNING, "arena_attempt_finished", **log_fields,
                          attempt=attempt, outcome="interrupted")
                raise
            else:
                status = response.status_code
                log_event(logging.INFO if status == 200 else logging.WARNING, "arena_attempt_finished",
                          **log_fields, attempt=attempt, outcome="response", http_status=status)
                if status != 429 and not 500 <= status < 600:
                    return response
                message = f"AI Arena ответила HTTP {status}"
                if status == 429:
                    delay = self._retry_after(response.headers.get("Retry-After"))

            if attempt == MAX_ATTEMPTS or delay > min(self._timeout, DEFAULT_TIMEOUT):
                raise ToolError("external_unavailable", message)
            if delay:
                await asyncio.sleep(delay)

    @staticmethod
    def _retry_after(value: str | None) -> float:
        if not value:
            return 0.0
        value = value.strip()
        try:
            if value.isascii() and value.isdecimal():
                return float(value)
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, OverflowError):
            return 0.0

    @staticmethod
    def _parse_page(response: httpx.Response) -> dict[str, Any]:
        if response.status_code != 200:
            raise ToolError("external_bad_response", f"AI Arena ответила HTTP {response.status_code}")
        content_types = response.headers.get_list("Content-Type")
        if len(content_types) != 1:
            raise ToolError("external_bad_response", "Ожидался ровно один заголовок Content-Type от AI Arena")
        media_type = content_types[0].partition(";")[0].strip().lower()
        if media_type != "application/json":
            raise ToolError("external_bad_response", "Ожидался Content-Type application/json от AI Arena")

        try:
            page = response.json()
        except ValueError:
            raise ToolError("external_bad_response", "AI Arena вернула некорректный JSON") from None
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("results"), list)
            or "next" not in page
            or (page["next"] is not None and not isinstance(page["next"], str))
        ):
            raise ToolError("external_bad_response", "AI Arena вернула некорректную страницу матчей")
        return page

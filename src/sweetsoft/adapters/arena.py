"""Чтение матчей бота через публичный Data API AI Arena."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from sweetsoft.core.tool import ToolError

DEFAULT_BASE_URL = "https://aiarena.net"
DEFAULT_TIMEOUT = 10.0
MATCHES_PATH = "/api/matches/"


class ArenaAdapter:
    def __init__(
        self, base_url: str = DEFAULT_BASE_URL, token: str | None = None, timeout: float = DEFAULT_TIMEOUT
    ) -> None:
        self._matches_url = httpx.URL(base_url.rstrip("/") + MATCHES_PATH)
        self._headers = {"Accept": "application/json"}
        if token:
            self._headers["Authorization"] = f"Token {token}"
        self._timeout = timeout

    def fetch_matches(self, bot_id: int, is_cancelled: Callable[[], bool]) -> list[dict[str, Any]]:
        url = self._matches_url.copy_merge_params({"bot": bot_id, "ordering": "id"})
        visited: set[httpx.URL] = set()
        seen_match_ids: set[int] = set()
        matches: list[dict[str, Any]] = []
        with httpx.Client(headers=self._headers, timeout=self._timeout) as client:
            while not is_cancelled():
                if url in visited:
                    raise ToolError("external_bad_response", "AI Arena повторила ссылку на страницу")
                visited.add(url)

                page = self._get_page(client, url)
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

    @staticmethod
    def _get_page(client: httpx.Client, url: httpx.URL) -> dict[str, Any]:
        try:
            response = client.get(url)
            response.raise_for_status()
        except httpx.RequestError:
            raise ToolError("external_unavailable", "AI Arena недоступна") from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            code = "external_unavailable" if status == 429 or status >= 500 else "external_bad_response"
            raise ToolError(code, f"AI Arena ответила HTTP {status}") from None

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

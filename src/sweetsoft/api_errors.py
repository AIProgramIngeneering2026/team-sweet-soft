"""Преобразование ошибок HTTP и ядра в формат OpenAPI."""

import logging
import re
from http import HTTPStatus
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from sweetsoft.analysis import AnalysisError
from sweetsoft.core.errors import IdempotencyKeyConflict, InvalidTransition, UnknownTool
from sweetsoft.core.tool import ParamError
from sweetsoft.storage.sql import SchemaVersionMismatch
from sweetsoft.event_log import log_event

CORRELATION_ID_HEADER = "X-Correlation-ID"
CORRELATION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
BODY_HEADERS = {"content-type", "content-length", "content-encoding", "transfer-encoding"}
HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"}


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str, details: list[ParamError] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details

    @classmethod
    def invalid_params(cls, details: list[ParamError]) -> "APIError":
        return cls(422, "invalid_params", "Параметры запроса не прошли проверку", details)

    @classmethod
    def run_not_found(cls) -> "APIError":
        return cls(404, "run_not_found", "Прогон не найден")


def validation_details(errors: list[dict]) -> APIError:
    details = []
    for error in errors:
        loc = error["loc"]
        field = ""
        for item in loc:
            field += f"[{item}]" if isinstance(item, int) else f".{item}"
        details.append(ParamError(field.lstrip(".") or "body", error["msg"]))
    return APIError.invalid_params(details)


def install_error_handling(app: FastAPI) -> None:
    @app.middleware("http")
    async def handle_api_request(request: Request, call_next):
        correlation_id = str(uuid4())
        incoming_id = request.headers.get(CORRELATION_ID_HEADER, "")
        client_correlation_id = incoming_id if CORRELATION_ID.fullmatch(incoming_id) else None
        request.state.correlation_id = correlation_id
        try:
            response = await call_next(request)
        except Exception as exc:
            response = await error_response(request, exc)
        response.headers[CORRELATION_ID_HEADER] = correlation_id
        extra = {}
        proposal_id = getattr(request.state, "proposal_id", None)
        if proposal_id is not None:
            extra["proposal_id"] = proposal_id
        log_event(logging.INFO, "http_response",
                  correlation_id=correlation_id,
                  client_correlation_id=client_correlation_id,
                  job_id=getattr(request.state, "job_id", None),
                  **extra,
                  method=request.method if request.method in HTTP_METHODS else "OTHER",
                  route=getattr(request.scope.get("route"), "path", None),
                  http_status=response.status_code,
                  error_code=getattr(request.state, "error_code", None))
        return response

    app.add_exception_handler(RequestValidationError, error_response)
    app.add_exception_handler(HTTPException, error_response)


async def error_response(request: Request, exc: Exception) -> Response:
    headers = None
    if isinstance(exc, RequestValidationError):
        error = validation_details(exc.errors())
    elif isinstance(exc, APIError):
        error = exc
    elif isinstance(exc, AnalysisError):
        error = APIError(exc.status, exc.code, exc.message)
    elif isinstance(exc, (IdempotencyKeyConflict, InvalidTransition, UnknownTool)):
        error = APIError(422 if isinstance(exc, UnknownTool) else 409, exc.code, exc.message)
    elif isinstance(exc, HTTPException):
        status = exc.status_code
        headers = {
            name: value for name, value in (exc.headers or {}).items()
            if name.lower() not in BODY_HEADERS
        }
        if status < 400:
            return Response(status_code=status, headers=headers)
        if status == 404:
            error = APIError(404, "route_not_found", "Маршрут не найден")
        elif status == 405:
            error = APIError(405, "method_not_allowed", "Метод для этого маршрута недоступен")
        else:
            try:
                message = HTTPStatus(status).phrase
            except ValueError:
                message = "Ошибка HTTP"
            error = APIError(status, "http_error", message)
    elif isinstance(exc, (SQLAlchemyError, SchemaVersionMismatch)):
        error = APIError(503, "service_unavailable", "БД недоступна")
    else:
        error = APIError(500, "internal_error", "Внутренняя ошибка сервиса")
    request.state.error_code = error.code
    body = {"code": error.code, "message": str(error), "correlation_id": request.state.correlation_id}
    if error.details is not None:
        body["details"] = [{"field": item.field, "message": item.message} for item in error.details]
    return JSONResponse({"error": body}, status_code=error.status, headers=headers)

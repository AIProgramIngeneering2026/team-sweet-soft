from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from sweetsoft.api_errors import install_error_handling


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,header,value,message",
    [
        (401, "WWW-Authenticate", "Bearer", "Unauthorized"),
        (429, "Retry-After", "30", "Too Many Requests"),
        (503, "Retry-After", "60", "Service Unavailable"),
    ],
)
async def test_http_exception_preserves_status_and_headers(status, header, value, message):
    app = FastAPI()
    install_error_handling(app)

    def reject():
        raise HTTPException(
            status_code=status,
            detail={"diagnostic": "Внутренняя информация"},
            headers={header: value, "Content-Type": "text/plain", "Content-Length": "0"},
        )

    @app.get("/", dependencies=[Depends(reject)])
    def endpoint():
        return {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/", headers={"X-Correlation-ID": "http-error-test"})

    assert response.status_code == status
    assert response.headers[header] == value
    correlation_id = response.headers["X-Correlation-ID"]
    assert UUID(correlation_id).version == 4
    assert correlation_id != "http-error-test"
    assert response.headers["Content-Type"] == "application/json"
    assert int(response.headers["Content-Length"]) == len(response.content)
    assert response.json() == {
        "error": {"code": "http_error", "message": message, "correlation_id": correlation_id},
    }


@pytest.mark.anyio
async def test_http_exception_for_not_modified_has_no_body():
    app = FastAPI()
    install_error_handling(app)

    @app.get("/")
    def endpoint():
        raise HTTPException(status_code=304, headers={"ETag": '"unchanged"'})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/")

    assert response.status_code == 304
    assert response.headers["ETag"] == '"unchanged"'
    assert response.content == b""

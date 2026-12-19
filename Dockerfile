FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

FROM base AS fake
COPY tests/fake_arena.py .
USER 10001
CMD ["python", "fake_arena.py"]

FROM base AS runtime
COPY pyproject.toml alembic.ini ./
COPY src/ src/
RUN python -m pip install --no-cache-dir .

FROM runtime AS tests
RUN python -m pip install --no-cache-dir ".[dev]"
COPY tests/ tests/
COPY docs/api/openapi.yaml docs/api/openapi.yaml
CMD ["python", "-m", "pytest", "-ra"]

FROM runtime AS api
USER 10001
CMD ["sh", "-c", "python -m alembic upgrade head && exec python -m uvicorn sweetsoft.api:app --host 0.0.0.0 --port 8000"]

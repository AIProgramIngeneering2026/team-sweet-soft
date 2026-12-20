"""Перенос одной синтетической Job из временной SQLite в PostgreSQL."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from alembic import command
from alembic.config import Config

from sweetsoft.core import Job, ToolResult
from sweetsoft.storage import PostgreSQLJobStore, SQLiteJobStore
from sweetsoft.storage.settings import database_url, sqlite_url


def create_demo_job(path: Path) -> Job:
    config = Config("alembic.ini")
    config.attributes["database_url"] = sqlite_url(path)
    command.upgrade(config, "head")

    correlation_id = str(uuid4())
    job = Job.create("arena_sync", {"bot_id": 1234}, correlation_id)
    job.enqueue(correlation_id)
    job.start(correlation_id)
    job.complete(ToolResult("done", {"fetched": 0, "new_matches": 0}), correlation_id)
    with closing(SQLiteJobStore(path)) as source:
        source.add(job)
    return job


def transfer_demo_job(path: Path, job_id: str) -> Job:
    url = database_url()
    if url.get_backend_name() != "postgresql":
        raise ValueError("Для переноса задайте SWEETSOFT_DATABASE_URL с адресом PostgreSQL")

    with closing(SQLiteJobStore(path)) as source:
        source.check_health()
        job = source.get(job_id)
    if not job.is_terminal:
        raise ValueError("Для переноса нужна завершенная Job")
    with closing(PostgreSQLJobStore(url)) as target:
        target.check_health()
        target.add(job)
        restored = target.get(job_id)
        if restored != job:
            raise RuntimeError("После переноса Job отличается от записи в SQLite")
    return restored


def main() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "demo.sqlite3"
        original = create_demo_job(path)
        restored = transfer_demo_job(path, original.id)
        print(restored.id)


if __name__ == "__main__":
    main()

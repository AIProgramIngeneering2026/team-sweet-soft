"""Общее SQL-хранилище Job для SQLite и PostgreSQL."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine, RowMapping

from sweetsoft.analysis import DecisionConflict, ProposalNotFound
from sweetsoft.analysis_models import (
    Decision,
    DecisionRequest,
    PendingProposal,
    Proposal,
    Recommendation,
    ResolvedProposal,
)
from sweetsoft.core.errors import IdempotencyKeyConflict
from sweetsoft.core.job import Job, JobState, Transition
from sweetsoft.core.store import Job as StoredJob
from sweetsoft.core.tool import SkippedItem, ToolResult
from sweetsoft.migrations import migration_heads


class SchemaVersionMismatch(RuntimeError):
    """В базе применён другой набор ревизий Alembic."""


class SQLJobStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sqlite = engine.dialect.name == "sqlite"

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[Connection]:
        with self._engine.connect() as connection:
            if not self._sqlite and not write:
                # Job и историю читаем из одного снимка при параллельных обновлениях.
                connection.execution_options(isolation_level="REPEATABLE READ")
            with connection.begin():
                if self._sqlite:
                    connection.exec_driver_sql("PRAGMA foreign_keys = ON")
                    # Второй писатель ждёт конца транзакции и читает уже обновлённую очередь.
                    connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection

    def close(self) -> None:
        self._engine.dispose()

    def check_health(self) -> None:
        """Проверить ревизии Alembic и доступ к таблицам прогонов и матчей."""
        with self._transaction() as connection:
            expected = migration_heads()
            current = MigrationContext.configure(connection).get_current_heads()
            if not expected or frozenset(current) != expected:
                raise SchemaVersionMismatch("База не на актуальной ревизии Alembic")
            connection.execute(text("SELECT 1 FROM jobs LIMIT 1")).first()
            connection.execute(text("SELECT 1 FROM job_transitions LIMIT 1")).first()
            connection.execute(text("SELECT 1 FROM arena_matches LIMIT 1")).first()
            connection.execute(text("SELECT 1 FROM analysis_proposals LIMIT 1")).first()
            connection.execute(text("SELECT 1 FROM analysis_decisions LIMIT 1")).first()

    def get_proposal_by_run(self, run_id: str) -> Proposal | None:
        """Прочитать предложение анализа и решение оператора для Job без вызова Tool."""
        with self._transaction() as connection:
            row = connection.execute(
                text("""SELECT p.proposal_id, p.run_id, p.recommendation, p.created_at,
                               d.choice, d.comment, d.decided_at
                        FROM analysis_proposals p
                        LEFT JOIN analysis_decisions d ON d.proposal_id = p.proposal_id
                        WHERE p.run_id = :run_id"""),
                {"run_id": run_id},
            ).mappings().first()
            if row is None:
                return None
            return _decode_proposal(row)

    def save_proposal(
        self,
        run_id: str,
        recommendation: Recommendation,
        *,
        proposal_id: str | None = None,
        created_at: datetime | None = None,
    ) -> tuple[bool, Proposal]:
        """Сохранить предложение для Job или вернуть победившую запись при гонке."""
        pid = proposal_id or str(uuid4())
        ts = _utc_timestamp(created_at)
        with self._transaction(write=True) as connection:
            inserted = connection.execute(
                text("""INSERT INTO analysis_proposals
                        (proposal_id, run_id, recommendation, created_at)
                        VALUES (:proposal_id, :run_id, :recommendation, :created_at)
                        ON CONFLICT (run_id) DO NOTHING"""),
                {
                    "proposal_id": pid,
                    "run_id": run_id,
                    "recommendation": json.dumps(recommendation.model_dump(mode="json"), ensure_ascii=False),
                    "created_at": ts.isoformat(timespec="microseconds"),
                },
            )
            if inserted.rowcount == 1:
                return True, PendingProposal(
                    run_id=UUID(run_id),
                    proposal_id=UUID(pid),
                    created_at=ts,
                    status="pending_operator",
                    recommendation=recommendation,
                    decision=None,
                )

        existing = self.get_proposal_by_run(run_id)
        if existing is None:
            raise RuntimeError(f"Предложение для Job {run_id} не найдено после конфликта вставки")
        return False, existing

    def save_decision(
        self,
        run_id: str,
        proposal_id: str,
        decision_request: DecisionRequest,
        *,
        decided_at: datetime | None = None,
    ) -> tuple[bool, ResolvedProposal]:
        """Сохранить первое решение оператора или вернуть его при идентичном повторе."""
        ts = _utc_timestamp(decided_at)
        with self._transaction(write=True) as connection:
            proposal_row = connection.execute(
                text("""SELECT proposal_id, run_id, recommendation, created_at
                        FROM analysis_proposals
                        WHERE proposal_id = :proposal_id AND run_id = :run_id"""),
                {"proposal_id": proposal_id, "run_id": run_id},
            ).mappings().first()
            if proposal_row is None:
                raise ProposalNotFound()

            inserted = connection.execute(
                text("""INSERT INTO analysis_decisions (proposal_id, choice, comment, decided_at)
                        VALUES (:proposal_id, :choice, :comment, :decided_at)
                        ON CONFLICT (proposal_id) DO NOTHING"""),
                {
                    "proposal_id": proposal_id,
                    "choice": decision_request.choice,
                    "comment": decision_request.comment,
                    "decided_at": ts.isoformat(timespec="microseconds"),
                },
            )
            if inserted.rowcount == 1:
                return True, ResolvedProposal(
                    run_id=UUID(proposal_row["run_id"]),
                    proposal_id=UUID(proposal_row["proposal_id"]),
                    created_at=datetime.fromisoformat(proposal_row["created_at"]),
                    status="decided",
                    recommendation=Recommendation.model_validate(json.loads(proposal_row["recommendation"])),
                    decision=Decision(
                        choice=decision_request.choice,
                        comment=decision_request.comment,
                        decided_at=ts,
                    ),
                )

        existing = self.get_proposal_by_run(run_id)
        if not isinstance(existing, ResolvedProposal) or str(existing.proposal_id) != proposal_id:
            raise ProposalNotFound()
        if (
            existing.decision.choice == decision_request.choice
            and existing.decision.comment == decision_request.comment
        ):
            return False, existing
        raise DecisionConflict()

    def save_arena_matches(self, matches: Sequence[dict[str, Any]]) -> int:
        # Одновременные синхронизации захватывают уникальные ключи в одном порядке.
        rows = [
            {"arena_match_id": match["id"], "payload": json.dumps(match)}
            for match in sorted(matches, key=lambda match: match["id"])
        ]
        if not rows:
            return 0
        with self._transaction(write=True) as connection:
            inserted = connection.execute(
                text("""INSERT INTO arena_matches (arena_match_id, payload)
                     VALUES (:arena_match_id, :payload)
                     ON CONFLICT (arena_match_id) DO NOTHING"""),
                rows,
            )
            return inserted.rowcount

    def add(self, job: StoredJob) -> None:
        with self._transaction(write=True) as connection:
            if not self._insert_job(connection, job):
                raise ValueError(f"Job {job.id} уже есть в хранилище")

    def create_with_key(
        self, job: StoredJob, *, key: str, request_hash: str
    ) -> tuple[bool, StoredJob]:
        with self._transaction(write=True) as connection:
            if self._insert_job(connection, job, key=key, request_hash=request_hash):
                return True, job

            query = "SELECT * FROM jobs WHERE idempotency_key = :key"
            if not self._sqlite:
                # Держим состояние Job и историю согласованными до конца чтения.
                query += " FOR SHARE"
            existing = connection.execute(text(query), {"key": key}).mappings().first()
            if existing is None:
                raise ValueError(f"Job {job.id} уже есть в хранилище")
            if existing["request_hash"] != request_hash:
                raise IdempotencyKeyConflict(existing["id"])
            return False, self._load(connection, existing)

    @staticmethod
    def _insert_job(
        connection: Connection,
        job: StoredJob,
        *,
        key: str | None = None,
        request_hash: str | None = None,
    ) -> bool:
        history = job.history
        created_at = history[0].at if history else datetime.now(timezone.utc)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)

        inserted = connection.execute(
            text("""INSERT INTO jobs
               (id, tool, params, state, correlation_id, created_at,
                result, error_code, error_message, idempotency_key, request_hash)
               VALUES (:id, :tool, :params, :state, :correlation_id, :created_at,
                       :result, :error_code, :error_message, :key, :request_hash)
               ON CONFLICT DO NOTHING"""),
            {
                "id": job.id,
                "tool": job.tool,
                "params": json.dumps(job.params),
                "state": str(job.state),
                "correlation_id": job.correlation_id,
                "created_at": created_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                "result": _encode_result(job.result),
                "error_code": job.error_code,
                "error_message": job.error_message,
                "key": key,
                "request_hash": request_hash,
            },
        )
        if inserted.rowcount == 0:
            return False
        _append_history(connection, job.id, 0, history)
        return True

    def get(self, job_id: str) -> Job:
        with self._transaction() as connection:
            return self._get(connection, job_id)

    def find_by_key(self, key: str, request_hash: str) -> Job | None:
        """Прочитать предыдущий Job до проверки параметров нового запроса."""
        with self._transaction() as connection:
            row = connection.execute(
                text("SELECT * FROM jobs WHERE idempotency_key = :key"), {"key": key}
            ).mappings().first()
            if row is None:
                return None
            if row["request_hash"] != request_hash:
                raise IdempotencyKeyConflict(row["id"])
            return self._load(connection, row)

    def list_runs(
        self, *, state: str | None, tool: str | None, limit: int, offset: int
    ) -> tuple[int, list[dict]]:
        """Страница кратких сведений без чтения тела запроса и результата."""
        filters = []
        if state is not None:
            filters.append("state = :state")
        if tool is not None:
            filters.append("tool = :tool")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        params = {"state": state, "tool": tool, "limit": limit, "offset": min(offset, 2**63 - 1)}
        with self._transaction() as connection:
            total = connection.execute(text("SELECT count(*) FROM jobs" + where), params).scalar_one()
            rows = connection.execute(
                text(
                    """SELECT id, tool, state AS status, created_at, error_code,
                         COALESCE((SELECT at FROM job_transitions WHERE job_id = jobs.id
                           ORDER BY position DESC LIMIT 1), created_at) AS updated_at
                       FROM jobs""" + where
                    + " ORDER BY created_at DESC, sequence DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            ).mappings()
            return total, [dict(row) for row in rows]

    def transition(
        self,
        job_id: str,
        to_state: str,
        *,
        reason: str | None = None,
        correlation_id: str | None = None,
        result: ToolResult | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> Job:
        with self._transaction(write=True) as connection:
            job = self._get(connection, job_id, lock=True)
            job.transition(
                to_state,
                reason=reason,
                correlation_id=correlation_id,
                result=result,
                error_code=error_code,
                error_message=error_message,
            )
            self._save_transition(connection, job)
            return job

    def claim_next(self) -> Job | None:
        query = "SELECT * FROM jobs WHERE state = :state ORDER BY created_at, sequence LIMIT 1"
        if not self._sqlite:
            query += " FOR UPDATE SKIP LOCKED"
        with self._transaction(write=True) as connection:
            row = connection.execute(text(query), {"state": JobState.QUEUED.value}).mappings().first()
            if row is None:
                return None
            job = self._load(connection, row)
            job.start(job.correlation_id)
            self._save_transition(connection, job)
            return job

    def list_by_state(self, state: str) -> list[Job]:
        with self._transaction() as connection:
            rows = connection.execute(
                text("SELECT * FROM jobs WHERE state = :state ORDER BY created_at, sequence"),
                {"state": str(state)},
            ).mappings()
            return [self._load(connection, row) for row in rows]

    def _get(self, connection: Connection, job_id: str, *, lock: bool = False) -> Job:
        query = "SELECT * FROM jobs WHERE id = :id"
        if lock and not self._sqlite:
            query += " FOR UPDATE"
        row = connection.execute(text(query), {"id": job_id}).mappings().first()
        if row is None:
            raise KeyError(job_id)
        return self._load(connection, row)

    @staticmethod
    def _load(connection: Connection, row: RowMapping) -> Job:
        history = connection.execute(
            text("""SELECT from_state, to_state, at, correlation_id, reason
                    FROM job_transitions WHERE job_id = :id ORDER BY position"""),
            {"id": row["id"]},
        ).mappings()
        return Job(
            id=row["id"],
            tool=row["tool"],
            params=json.loads(row["params"]),
            state=JobState(row["state"]),
            correlation_id=row["correlation_id"],
            history=[
                Transition(
                    from_state=JobState(event["from_state"]) if event["from_state"] else None,
                    to_state=JobState(event["to_state"]),
                    at=datetime.fromisoformat(event["at"]),
                    correlation_id=event["correlation_id"],
                    reason=event["reason"],
                )
                for event in history
            ],
            result=_decode_result(row["result"]),
            error_code=row["error_code"],
            error_message=row["error_message"],
        )

    @staticmethod
    def _save_transition(connection: Connection, job: Job) -> None:
        connection.execute(
            text("""UPDATE jobs SET state = :state, result = :result,
                   error_code = :error_code, error_message = :error_message WHERE id = :id"""),
            {
                "id": job.id,
                "state": job.state.value,
                "result": _encode_result(job.result),
                "error_code": job.error_code,
                "error_message": job.error_message,
            },
        )
        _append_history(connection, job.id, len(job.history) - 1, job.history[-1:])


def _append_history(
    connection: Connection, job_id: str, start: int, history: Sequence[Transition]
) -> None:
    if not history:
        return
    connection.execute(
        text("""INSERT INTO job_transitions
                (job_id, position, from_state, to_state, at, correlation_id, reason)
                VALUES (:job_id, :position, :from_state, :to_state, :at, :correlation_id, :reason)"""),
        [
            {
                "job_id": job_id,
                "position": position,
                "from_state": event.from_state.value if event.from_state is not None else None,
                "to_state": event.to_state.value,
                "at": event.at.isoformat(),
                "correlation_id": event.correlation_id,
                "reason": event.reason,
            }
            for position, event in enumerate(history, start)
        ],
    )


def _encode_result(result: ToolResult | None) -> str | None:
    return json.dumps(asdict(result)) if result is not None else None


def _decode_result(value: str | None) -> ToolResult | None:
    if value is None:
        return None
    result = json.loads(value)
    return ToolResult(
        status=result["status"],
        data=result["data"],
        skipped=[SkippedItem(**item) for item in result["skipped"]],
        warnings=result["warnings"],
    )


def _utc_timestamp(value: datetime | None = None) -> datetime:
    ts = value or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _decode_proposal(row: RowMapping) -> Proposal:
    recommendation = Recommendation.model_validate(json.loads(row["recommendation"]))
    created_at = datetime.fromisoformat(row["created_at"])
    if row["choice"] is None:
        return PendingProposal(
            run_id=UUID(row["run_id"]),
            proposal_id=UUID(row["proposal_id"]),
            created_at=created_at,
            status="pending_operator",
            recommendation=recommendation,
            decision=None,
        )
    return ResolvedProposal(
        run_id=UUID(row["run_id"]),
        proposal_id=UUID(row["proposal_id"]),
        created_at=created_at,
        status="decided",
        recommendation=recommendation,
        decision=Decision(
            choice=row["choice"],
            comment=row["comment"],
            decided_at=datetime.fromisoformat(row["decided_at"]),
        ),
    )

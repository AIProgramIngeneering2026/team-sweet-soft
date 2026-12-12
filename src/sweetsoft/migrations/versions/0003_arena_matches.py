"""Добавить хранилище матчей AI Arena."""

from alembic import op
import sqlalchemy as sa

revision = "0003_arena_matches"
down_revision = "0002_job_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "arena_matches",
        sa.Column("arena_match_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("arena_matches")

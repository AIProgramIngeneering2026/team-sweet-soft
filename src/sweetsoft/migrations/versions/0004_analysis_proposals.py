"""Добавить таблицы предложений анализа и решений оператора."""

from alembic import op
import sqlalchemy as sa

revision = "0004_analysis_proposals"
down_revision = "0003_arena_matches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_proposals",
        sa.Column("proposal_id", sa.String(36), primary_key=True),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("jobs.id"), nullable=False, unique=True),
        sa.Column("recommendation", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "analysis_decisions",
        sa.Column(
            "proposal_id",
            sa.String(36),
            sa.ForeignKey("analysis_proposals.proposal_id"),
            primary_key=True,
        ),
        sa.Column("choice", sa.Text(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("decided_at", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("analysis_decisions")
    op.drop_table("analysis_proposals")

"""Add durable per-user ranking input generations.

Revision ID: 0059
Revises: 0058
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add generation, scope and content revision metadata."""
    op.create_table(
        "user_ranking_recalc_state",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("requested_version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("completed_version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("applied_version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("dirty_from", sa.Date(), nullable=True),
        sa.Column("affected_table_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("force_full", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("legacy", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("last_change_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_user_ranking_recalc_state_next_retry_at", "user_ranking_recalc_state", ["next_retry_at"])
    op.add_column("user_rankings", sa.Column("source_version", sa.BigInteger(), nullable=True))
    op.add_column("user_rating_derived_state", sa.Column("source_version", sa.BigInteger(), nullable=True))
    op.add_column("user_rating_derived_state", sa.Column("rating_content_revision", sa.BigInteger(), nullable=True))
    op.add_column("difficulty_tables", sa.Column("rating_content_revision", sa.BigInteger(), nullable=False, server_default="0"))
    op.execute("""INSERT INTO user_ranking_recalc_state
        (user_id, requested_version, completed_version, applied_version, force_full, legacy)
        SELECT id, 1, 1, 0, true, true FROM users""")


def downgrade() -> None:
    """Remove generation metadata without modifying user score records."""
    op.drop_column("difficulty_tables", "rating_content_revision")
    op.drop_column("user_rating_derived_state", "rating_content_revision")
    op.drop_column("user_rating_derived_state", "source_version")
    op.drop_column("user_rankings", "source_version")
    op.drop_table("user_ranking_recalc_state")

"""Add a monotonic publication identity for ranking snapshots.

Revision ID: 0061
Revises: 0060
"""
import sqlalchemy as sa
from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the counter without rewriting score or player-stat data."""
    op.add_column("user_ranking_recalc_state", sa.Column("published_version", sa.BigInteger(), nullable=False, server_default="0"))


def downgrade() -> None:
    """Remove the publication counter."""
    op.drop_column("user_ranking_recalc_state", "published_version")

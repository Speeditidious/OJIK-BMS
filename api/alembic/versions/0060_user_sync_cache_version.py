"""Add a per-user play-data replay version.

Revision ID: 0060
Revises: 0059
"""
import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the replay version with an initial value of zero."""
    op.add_column("users", sa.Column("sync_cache_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    """Remove the replay-version field."""
    op.drop_column("users", "sync_cache_version")

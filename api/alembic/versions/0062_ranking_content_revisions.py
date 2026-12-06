"""Move ranking content revisions into writer-locked revision rows.

Revision ID: 0062
Revises: 0061

``difficulty_tables.rating_content_revision`` (0059) was never advanced by
writers. Revisions now live in ``ranking_content_revisions`` rows without a
parent foreign key, locked in sorted order as the final step of each
shared-content writer transaction together with a content digest so no-op
imports do not advance them. Existing revision values are carried over and the
current digest is seeded so the first later write only advances on real change.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None

# Must match app.services.ranking_content.CONTENT_DIGEST_SQL (correlated on d.id).
_DIGEST_FOR_TABLE = """
md5(
    'entries:' || COALESCE((
        SELECT string_agg(
            fte.fumen_id::text || '|' || fte.level || '|' || COALESCE(f.sha256, '') || '|' || COALESCE(f.md5, ''),
            ',' ORDER BY fte.fumen_id)
        FROM fumen_table_entries fte
        JOIN fumens f ON f.fumen_id = fte.fumen_id
        WHERE fte.table_id = d.id
    ), '')
    || ';courses:' || COALESCE((
        SELECT string_agg(
            c.id::text || '|' || c.name || '|' || c.md5_list::text || '|'
                || COALESCE(c.sha256_list::text, '') || '|' || c.is_active::text,
            ',' ORDER BY c.id)
        FROM courses c
        WHERE c.source_table_id = d.id
    ), '')
)
"""


def upgrade() -> None:
    """Create revision rows, carry existing values and drop the unused column."""
    op.create_table(
        "ranking_content_revisions",
        sa.Column("table_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("content_digest", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.execute(f"""
        INSERT INTO ranking_content_revisions (table_id, revision, content_digest)
        SELECT d.id, d.rating_content_revision, {_DIGEST_FOR_TABLE}
        FROM difficulty_tables d
    """)
    op.drop_column("difficulty_tables", "rating_content_revision")


def downgrade() -> None:
    """Restore the column with the latest revision values."""
    op.add_column(
        "difficulty_tables",
        sa.Column("rating_content_revision", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.execute("""
        UPDATE difficulty_tables d SET rating_content_revision = r.revision
        FROM ranking_content_revisions r WHERE r.table_id = d.id
    """)
    op.drop_table("ranking_content_revisions")

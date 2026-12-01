"""Per-table ranking content revisions maintained by shared-content writers.

A ranking table's calculation reads its membership (``fumen_table_entries``),
the canonical identities of those fumens and the dan courses sourced from it.
When any of these change, stored per-user derived rows built from the old
content can no longer be carried forward or partially replayed. Instead of
fanning out a rebuild to every user, each table owns one revision row in
``ranking_content_revisions``. Publishers stamp the revision they consumed and
fall back to a full replay at the next calculation when it differs; live
response caches key on it.

Writers register candidate tables in the session. ORM changes to the tracked
models are registered automatically on flush; Core/raw SQL writers call
``record_tables``/``record_fumen_tables`` explicitly. As the final step of the
top-level commit all source DML is flushed, then candidate revision rows are
locked in sorted order and advanced only when the table's content digest
actually changed (or a writer forced it, e.g. score identity reassignment).
No source DML follows, so a transaction holding a revision row never waits for
source row locks and two writers cannot deadlock through these rows.

The rows intentionally have no foreign key to ``difficulty_tables``: FK checks
would add parent-row locks to every revision update.
"""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.orm import Session

_INFO_KEY = "ojik_ranking_content_tables"

# Keep identical to the expression used by migration 0062.
CONTENT_DIGEST_SQL = """
SELECT md5(
    'entries:' || COALESCE((
        SELECT string_agg(
            fte.fumen_id::text || '|' || fte.level || '|' || COALESCE(f.sha256, '') || '|' || COALESCE(f.md5, ''),
            ',' ORDER BY fte.fumen_id)
        FROM fumen_table_entries fte
        JOIN fumens f ON f.fumen_id = fte.fumen_id
        WHERE fte.table_id = :table_id
    ), '')
    || ';courses:' || COALESCE((
        SELECT string_agg(
            c.id::text || '|' || c.name || '|' || c.md5_list::text || '|'
                || COALESCE(c.sha256_list::text, '') || '|' || c.is_active::text,
            ',' ORDER BY c.id)
        FROM courses c
        WHERE c.source_table_id = :table_id
    ), '')
)
"""


def _sync_session(db: Any) -> Session:
    """Return the ORM ``Session`` behind an ``AsyncSession`` or itself."""
    return getattr(db, "sync_session", db)


def record_tables(db: Any, table_ids: Iterable[uuid.UUID | str | None], *, force: bool = False) -> None:
    """Register tables whose ranking content may change in this transaction."""
    pending: dict[str, bool] = _sync_session(db).info.setdefault(_INFO_KEY, {})
    for table_id in table_ids:
        if table_id is None:
            continue
        key = str(table_id)
        pending[key] = pending.get(key, False) or force


async def fumen_table_ids(db: Any, fumen_ids: Iterable[uuid.UUID | str | None]) -> set[uuid.UUID]:
    """Return tables currently containing any of the given fumens."""
    ids = sorted({str(value) for value in fumen_ids if value is not None})
    if not ids:
        return set()
    result = await db.execute(
        text("SELECT DISTINCT table_id FROM fumen_table_entries WHERE fumen_id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": ids},
    )
    return {uuid.UUID(str(value)) for value in result.scalars().all()}


async def record_fumen_tables(db: Any, fumen_ids: Iterable[uuid.UUID | str | None], *, force: bool = False) -> None:
    """Register the current tables of fumens whose identity or membership changes.

    Call before deleting/merging a fumen (its entries disappear) and after
    moving entries to a canonical fumen.
    """
    record_tables(db, await fumen_table_ids(db, fumen_ids), force=force)


async def record_hash_tables(
    db: Any, *, sha256s: Iterable[str] = (), md5s: Iterable[str] = (), force: bool = False,
) -> None:
    """Register tables of fumens matched by either identity hash."""
    sha_list = sorted({value for value in sha256s if value})
    md5_list = sorted({value for value in md5s if value})
    if not sha_list and not md5_list:
        return
    result = await db.execute(
        text("""
            SELECT DISTINCT fte.table_id
            FROM fumen_table_entries fte
            JOIN fumens f ON f.fumen_id = fte.fumen_id
            WHERE f.sha256 = ANY(CAST(:sha AS text[])) OR f.md5 = ANY(CAST(:md5 AS text[]))
        """),
        {"sha": sha_list, "md5": md5_list},
    )
    record_tables(db, result.scalars().all(), force=force)


def pending_tables(db: Any) -> dict[str, bool]:
    """Return the registered candidates (for tests and diagnostics)."""
    return dict(_sync_session(db).info.get(_INFO_KEY, {}))


def apply_content_revisions(session: Session, pending: dict[str, bool]) -> None:
    """Advance changed tables' revisions; called as the commit's final step."""
    for table_id in sorted(pending):
        params = {"table_id": table_id}
        session.execute(
            text("INSERT INTO ranking_content_revisions (table_id) VALUES (CAST(:table_id AS uuid)) ON CONFLICT (table_id) DO NOTHING"),
            params,
        )
        stored = session.execute(
            text("SELECT content_digest FROM ranking_content_revisions WHERE table_id = CAST(:table_id AS uuid) FOR UPDATE"),
            params,
        ).scalar_one_or_none()
        digest = session.execute(
            text(CONTENT_DIGEST_SQL.replace(":table_id", "CAST(:table_id AS uuid)")), params,
        ).scalar_one()
        if pending[table_id] or digest != stored:
            session.execute(
                text("""
                    UPDATE ranking_content_revisions
                    SET revision = revision + 1, content_digest = :digest, updated_at = now()
                    WHERE table_id = CAST(:table_id AS uuid)
                """),
                {**params, "digest": digest},
            )


def _tracked_tables_for_flush(session: Session) -> tuple[set[Any], set[Any]]:
    """Collect table IDs and fumen IDs from pending ORM changes."""
    from sqlalchemy import inspect as sa_inspect

    from app.models.course import Course
    from app.models.difficulty_table import DifficultyTable
    from app.models.fumen import Fumen, FumenTableEntry

    tables: set[Any] = set()
    fumens: set[Any] = set()
    for obj in list(session.new) + list(session.dirty) + list(session.deleted):
        if isinstance(obj, Course):
            history = sa_inspect(obj).attrs.source_table_id.history
            tables.update(value for value in (*history.deleted, *history.unchanged, *history.added) if value)
            if obj.source_table_id:
                tables.add(obj.source_table_id)
        elif isinstance(obj, FumenTableEntry):
            tables.add(obj.table_id)
        elif isinstance(obj, Fumen):
            # New fumens have no membership yet; only identity edits and deletes matter.
            state = sa_inspect(obj)
            identity_changed = state.attrs.sha256.history.has_changes() or state.attrs.md5.history.has_changes()
            if obj.fumen_id is not None and (obj in session.deleted or (state.persistent and identity_changed)):
                fumens.add(obj.fumen_id)
        elif isinstance(obj, DifficultyTable) and obj in session.deleted:
            tables.add(obj.id)
    return tables, fumens


@event.listens_for(Session, "before_flush")
def _register_orm_content_changes(session: Session, _flush_context: Any, _instances: Any) -> None:
    """Register ORM-level writes to tracked content before they are flushed."""
    tables, fumens = _tracked_tables_for_flush(session)
    if fumens:
        from sqlalchemy import select

        from app.models.fumen import FumenTableEntry

        with session.no_autoflush:
            rows = session.execute(
                select(FumenTableEntry.table_id).where(FumenTableEntry.fumen_id.in_(fumens)).distinct()
            ).scalars().all()
        tables.update(rows)
    if tables:
        record_tables(session, tables)


@event.listens_for(Session, "before_commit")
def _apply_on_top_level_commit(session: Session) -> None:
    """Finish source DML, then lock and advance revision rows as the last step."""
    if session.in_nested_transaction():
        return
    # Flushing first also runs before_flush registration of pending ORM changes.
    session.flush()
    pending = session.info.pop(_INFO_KEY, {})
    if pending:
        _apply_impl(session, pending)


@event.listens_for(Session, "after_transaction_end")
def _clear_on_transaction_end(session: Session, transaction: Any) -> None:
    """Discard candidates of a rolled back or finished top-level transaction."""
    if transaction.parent is None:
        session.info.pop(_INFO_KEY, None)


def _apply_impl(session: Session, pending: dict[str, bool]) -> None:
    """Indirection so tests can isolate non-PostgreSQL fixtures."""
    apply_content_revisions(session, pending)


async def read_content_revisions(db: Any, table_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Return current revisions; tables without a row are at revision 0."""
    ids = sorted({str(value) for value in table_ids})
    if not ids:
        return {}
    result = await db.execute(
        text("SELECT table_id, revision FROM ranking_content_revisions WHERE table_id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": ids},
    )
    revisions = {uuid.UUID(str(row.table_id)): int(row.revision) for row in result}
    return {uuid.UUID(value): revisions.get(uuid.UUID(value), 0) for value in ids}

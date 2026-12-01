"""Repair limits bound real score rows, including repeated hashes and no-work scans."""
import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from .test_sync_idempotency import _disposable_url


@asynccontextmanager
async def _isolated_scores():
    """Shadow scores on one connection; roll back all synthetic metadata afterward."""
    engine = create_async_engine(_disposable_url())
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            await conn.execute(text("CREATE TEMP TABLE user_scores (LIKE public.user_scores INCLUDING ALL) ON COMMIT DROP"))
            async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint") as db:
                yield db
            await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_one_hash_cannot_escape_repair_row_budget():
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.table_import import catch_up_unresolved_score_fumens

    async with _isolated_scores() as db:
        md5 = uuid.uuid4().hex
        await db.execute(text("INSERT INTO fumens (md5) VALUES (:md5)"), {"md5": md5})
        for number in range(1, 10):
            await db.execute(text("INSERT INTO user_scores (id, user_id, client_type, fumen_md5) VALUES (:id, :uid, 'lr2', :md5)"),
                             {"id": uuid.UUID(int=number), "uid": uuid.uuid4(), "md5": md5})
        result = await catch_up_unresolved_score_fumens(db, limit=2)
        repaired = await db.scalar(text("SELECT count(*) FROM user_scores WHERE fumen_id IS NOT NULL"))
        assert repaired == 2
        assert result.scanned == result.resolved == 2
        assert result.next_after == uuid.UUID(int=2) and not result.wrapped


@pytest.mark.asyncio
async def test_conflicting_examined_pairs_are_not_arbitrarily_selected():
    """Conflicting stored SHA values do not choose a canonical identity by sorting."""
    if _disposable_url() is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.table_import import _pair_md5_only_fumens_from_scores

    async with _isolated_scores() as db:
        md5 = uuid.uuid4().hex
        fid = await db.scalar(text("INSERT INTO fumens (md5) VALUES (:md5) RETURNING fumen_id"), {"md5": md5})
        for number in (1, 2):
            await db.execute(text("""
                INSERT INTO user_scores (id, user_id, client_type, fumen_md5, fumen_sha256)
                VALUES (:id, :uid, 'beatoraja', :md5, :sha)
            """), {"id": uuid.UUID(int=number), "uid": uuid.uuid4(), "md5": md5, "sha": uuid.uuid4().hex * 2})
        await _pair_md5_only_fumens_from_scores(db, {md5})
        assert await db.scalar(text("SELECT sha256 FROM fumens WHERE fumen_id=:fid"), {"fid": fid}) is None


@pytest.mark.asyncio
async def test_resolved_rows_still_restore_a_missing_fumen_hash():
    """A cached chart's stored pair repairs metadata even when its FK is intact."""
    if _disposable_url() is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.table_import import catch_up_unresolved_score_fumens

    async with _isolated_scores() as db:
        md5, sha = uuid.uuid4().hex, uuid.uuid4().hex * 2
        fid = await db.scalar(text("INSERT INTO fumens (md5) VALUES (:md5) RETURNING fumen_id"), {"md5": md5})
        await db.execute(text("""
            INSERT INTO user_scores (id, user_id, client_type, fumen_id, fumen_sha256, fumen_md5)
            VALUES (:id, :uid, 'beatoraja', :fid, :sha, :md5)
        """), {"id": uuid.UUID(int=1), "uid": uuid.uuid4(), "fid": fid, "sha": sha, "md5": md5})
        before = await db.scalar(text("SELECT row_to_json(us)::text FROM user_scores us"))
        batch = await catch_up_unresolved_score_fumens(db, limit=2)
        assert batch.resolved == 0 and batch.scanned == 1
        assert await db.scalar(text("SELECT sha256 FROM fumens WHERE fumen_id=:fid"), {"fid": fid}) == sha
        assert await db.scalar(text("SELECT row_to_json(us)::text FROM user_scores us")) == before


@pytest.mark.asyncio
async def test_unresolvable_prefix_does_not_restart_or_hide_later_repairs():
    if _disposable_url() is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.table_import import catch_up_unresolved_score_fumens

    async with _isolated_scores() as db:
        known, unknown = uuid.uuid4().hex, uuid.uuid4().hex
        await db.execute(text("INSERT INTO fumens (md5) VALUES (:md5)"), {"md5": known})
        for number in range(1, 10):
            await db.execute(text("INSERT INTO user_scores (id, user_id, client_type, fumen_md5) VALUES (:id, :uid, 'lr2', :md5)"),
                             {"id": uuid.UUID(int=number), "uid": uuid.uuid4(), "md5": unknown if number <= 4 else known})
        cursor = None
        scanned = resolved = 0
        for _ in range(5):
            result = await catch_up_unresolved_score_fumens(db, limit=2, after_id=cursor)
            assert result.scanned <= 2 and result.resolved <= 2
            scanned += result.scanned
            resolved += result.resolved
            cursor = result.next_after
            if result.wrapped:
                break
        assert scanned == 9 and resolved == 5 and result.wrapped and cursor is None

"""PostgreSQL regression for popularity after a fumen hash merge."""

import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.base import Base
from app.models.fumen import Fumen, FumenPlayPopularity
from app.models.score import UserScore
from app.models.user import User
from app.routers.fumens import SupplementRequest, supplement_fumen_hashes
from app.services.fumen_popularity import (
    mark_fumens_dirty,
    refresh_dirty_fumen_popularity,
)


@pytest.mark.asyncio
async def test_supplement_merge_refreshes_all_time_popularity():
    url = os.environ.get("OJIK_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set OJIK_TEST_POSTGRES_URL to a disposable PostgreSQL database")
    schema = f"test_supplement_{uuid.uuid4().hex}"
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
            await conn.run_sync(Base.metadata.create_all)
        test_engine = create_async_engine(url, connect_args={"server_settings": {"search_path": f"{schema},public"}})
        try:
            async with async_sessionmaker(test_engine, expire_on_commit=False)() as db:
                sha_id, md5_id = uuid.uuid4(), uuid.uuid4()
                sha, md5 = "a" * 64, "b" * 32
                users = [User(id=uuid.uuid4(), username=f"supplement-{n}") for n in range(2)]
                db.add_all(users)
                db.add_all([Fumen(fumen_id=sha_id, sha256=sha), Fumen(fumen_id=md5_id, md5=md5)])
                await db.flush()
                now = datetime.now(UTC)
                db.add_all([
                    UserScore(user_id=users[0].id, fumen_id=sha_id, client_type="beatoraja",
                              fumen_sha256=sha, play_count=2, synced_at=now),
                    UserScore(user_id=users[1].id, fumen_id=md5_id, client_type="lr2",
                              fumen_md5=md5, play_count=3, synced_at=now),
                ])
                await db.flush()
                await mark_fumens_dirty(db, [sha_id, md5_id])
                await refresh_dirty_fumen_popularity(db)
                await db.commit()
                response = await supplement_fumen_hashes(
                    SupplementRequest(client_type="beatoraja", items=[{"md5": md5, "sha256": sha}]),
                    current_user=SimpleNamespace(id=users[0].id), db=db,
                )
                assert response.supplemented == 1
                await refresh_dirty_fumen_popularity(db)
                popularity = await db.scalar(select(FumenPlayPopularity).where(FumenPlayPopularity.fumen_id == sha_id))
                assert (popularity.played_user_count, popularity.total_play_count) == (2, 5)
                assert set((await db.scalars(select(UserScore.fumen_id))).all()) == {sha_id}
        finally:
            await test_engine.dispose()
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()

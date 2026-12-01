"""Pytest configuration and fixtures for API tests."""
import asyncio
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.database import get_db
from app.main import app
from app.models.base import Base


@pytest.fixture(autouse=True)
def isolate_postgres_recalc_from_legacy_sqlite_fixtures(request, monkeypatch):
    """Keep score-specific SQLite fixtures separate from PostgreSQL generation tests."""
    sqlite_modules = {"test_bmz_import_events.py", "test_bmz_markerless.py", "test_bmz_parity.py",
                      "test_bmz_support.py", "test_sync_goal_achievement.py"}
    if request.path.name not in sqlite_modules:
        return
    from app.routers import sync

    dirty_users = set()

    async def mark_dirty(_db, user_id, *_args, **_kwargs):
        dirty_users.add(user_id)

    async def finalize(_db, user_id):
        pending = user_id in dirty_users
        dirty_users.discard(user_id)
        return pending

    async def mark_scope(scope, _db, user_id):
        # The scope query is PostgreSQL-specific; real scope is covered on PostgreSQL.
        if scope.changed:
            dirty_users.add(user_id)

    monkeypatch.setattr(sync, "mark_dirty", mark_dirty)
    monkeypatch.setattr(sync, "finalize", finalize)
    monkeypatch.setattr(sync._RankingScope, "mark", mark_scope)


@pytest.fixture(autouse=True)
def apply_content_revisions_only_on_postgresql(monkeypatch):
    """Legacy SQLite fixtures lack revision rows; PostgreSQL sessions apply them for real."""
    from app.services import ranking_content

    real_apply = ranking_content.apply_content_revisions

    def apply(session, pending):
        if session.get_bind().dialect.name == "postgresql":
            real_apply(session, pending)

    monkeypatch.setattr(ranking_content, "_apply_impl", apply)

# Use an in-memory SQLite database for tests (or a test PostgreSQL URL)
TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest.fixture(scope="session")
def event_loop():
    """Create an event loop for the test session."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture(scope="session")
async def test_engine():
    """Create test database engine."""
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    """Provide a transactional database session for each test."""
    TestSessionLocal = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async with TestSessionLocal() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """Provide an async HTTP client with DB session override."""

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac

    app.dependency_overrides.clear()

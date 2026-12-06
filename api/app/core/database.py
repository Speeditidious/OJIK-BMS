from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    # insertmanyvalues uses Python % formatting internally; values containing
    # literal '%' (e.g. URLs like "...%20...") trigger "not all arguments
    # converted during string formatting". Disable the optimisation to use
    # standard parameterised queries instead.
    use_insertmanyvalues=False,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides an async database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# Register shared ranking-content revision bookkeeping on every ORM session.
from app.services import ranking_content as _ranking_content  # noqa: E402,F401

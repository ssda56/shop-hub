"""Shared offline pytest fixtures using real SQLite (aiosqlite) databases."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.models import Base


@pytest.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Provide a real SQLite-backed AsyncSession with all 8 ORM tables created."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def sqlite_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """Provide a file-backed aiosqlite engine shared by multiple sessions."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'shop_test.db'}", connect_args={"timeout": 30}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session_factory(
    sqlite_engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """Return a session factory bound to the shared file-backed engine."""
    return async_sessionmaker(sqlite_engine, expire_on_commit=False)


@pytest.fixture
def test_settings() -> Settings:
    """Return deterministic settings for offline tests."""
    return Settings(
        jwt_secret_key="unit-test-secret-key-with-at-least-32-bytes",
        order_expire_minutes=15,
        outbox_max_retries=3,
        enable_background_sweepers=False,
    )

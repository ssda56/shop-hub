"""Async SQLAlchemy 2.0 database engine and session management."""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings, get_settings


class DatabaseManager:
    """Manages the async SQLAlchemy engine and session factory for `shop_db`."""

    def __init__(self, settings: Settings | None = None, engine: AsyncEngine | None = None) -> None:
        self._settings = settings or get_settings()
        self._engine = engine or self._build_mysql_engine()
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)

    def _build_mysql_engine(self) -> AsyncEngine:
        return create_async_engine(
            self._settings.build_mysql_url(),
            pool_size=4,
            max_overflow=6,
            pool_pre_ping=True,
            pool_recycle=240,
            connect_args={
                "connect_timeout": 10,
                "init_command": "SET time_zone = '+08:00', wait_timeout = 300",
            },
        )

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @property
    def sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        return self._sessionmaker

    async def get_session(self) -> AsyncIterator[AsyncSession]:
        async with self._sessionmaker() as session:
            yield session

    async def close(self) -> None:
        await self._engine.dispose()

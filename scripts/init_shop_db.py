"""Safely ensure the `shop_db` database exists on MySQL 8.4 before running Alembic migrations.

Usage:
    uv run python scripts/init_shop_db.py
    uv run alembic upgrade head
"""

import asyncio
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import ALLOWED_DATABASES, get_settings


async def main() -> None:
    settings = get_settings()
    if settings.db_name not in ALLOWED_DATABASES:
        raise RuntimeError(f"Refusing to initialize unauthorized database: {settings.db_name}")

    root_url = URL.create(
        drivername="mysql+asyncmy",
        username=settings.db_user,
        password=settings.db_password,
        host=settings.db_host,
        port=settings.db_port,
        database=None,
        query={"charset": "utf8mb4"},
    )
    engine = create_async_engine(
        root_url,
        pool_size=2,
        max_overflow=0,
        connect_args={"connect_timeout": 10, "init_command": "SET time_zone = '+08:00'"},
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{settings.db_name}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;"
                )
            )
    finally:
        await engine.dispose()
    print(f"Database `{settings.db_name}` is ready. Next: uv run alembic upgrade head")


if __name__ == "__main__":
    asyncio.run(main())

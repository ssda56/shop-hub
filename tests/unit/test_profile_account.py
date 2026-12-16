"""Buyer account, avatar upload, password rotation, and migration 0007 tests."""

import importlib.util
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import httpx
import jwt
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.security import UserRole, create_access_token, verify_password
from app.models import User
from app.services.auth_service import AuthService
from app.services.catalog_service import CatalogService
from app.services.profile_service import ProfileService

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "alembic" / "versions"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP_BYTES = b"RIFF" + (40).to_bytes(4, "little") + b"WEBP" + b"\x00" * 40


def _load_migration(name: str) -> ModuleType:
    path = MIGRATIONS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_{name}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration(connection: Connection, name: str, action: str) -> None:
    module = _load_migration(name)
    migration_context = MigrationContext.configure(connection)
    with Operations.context(migration_context):
        getattr(module, action)()


def _upgrade_to_0006(connection: Connection) -> None:
    for name in (
        "0001_initial_shop_schema",
        "0002_add_product_image_url",
        "0003_add_chat_tables",
        "0004_add_order_fulfillment_and_item_image",
        "0005_add_payment_records",
        "0006_add_product_category_and_sales",
    ):
        _run_migration(connection, name, "upgrade")


def _upgrade_0007(connection: Connection) -> None:
    _run_migration(connection, "0007_add_buyer_profile_tables", "upgrade")


def _downgrade_0007(connection: Connection) -> None:
    _run_migration(connection, "0007_add_buyer_profile_tables", "downgrade")


def _table_columns(connection: Connection, table: str) -> dict[str, tuple[object, ...]]:
    rows = connection.execute(text(f"PRAGMA table_info('{table}')")).all()
    return {str(row[1]): tuple(row) for row in rows}


def _table_indexes(connection: Connection, table: str) -> set[str]:
    rows = connection.execute(text(f"PRAGMA index_list('{table}')")).all()
    return {str(row[1]) for row in rows}


async def test_migration_0007_upgrade_defaults_and_downgrade_cleanup(tmp_path: Path) -> None:
    module = _load_migration("0007_add_buyer_profile_tables")
    assert module.revision == "0007_add_buyer_profile_tables"
    assert len(module.revision) <= 32
    assert module.down_revision == "0006_add_product_category_sales"
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'profile_0007.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to_0006)
            await connection.execute(
                text(
                    "INSERT INTO t_user "
                    "(id, username, password_hash, role, shop_number, created_at) "
                    "VALUES (501, 'legacy_buyer', 'x', 'BUYER', NULL, '2026-12-01 10:00:00')"
                )
            )
            await connection.run_sync(_upgrade_0007)

        async with engine.connect() as connection:
            user_columns = await connection.run_sync(_table_columns, "t_user")
            favorite_columns = await connection.run_sync(_table_columns, "t_user_favorite")
            history_columns = await connection.run_sync(_table_columns, "t_browse_history")
            favorite_indexes = await connection.run_sync(_table_indexes, "t_user_favorite")
            history_indexes = await connection.run_sync(_table_indexes, "t_browse_history")
            user_row = (
                await connection.execute(
                    text("SELECT nickname, avatar_url, token_version FROM t_user WHERE id = 501")
                )
            ).one()
            favorite_sql = await connection.scalar(
                text(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' "
                    "AND name = 't_user_favorite'"
                )
            )
            history_sql = await connection.scalar(
                text(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' "
                    "AND name = 't_browse_history'"
                )
            )
        assert "nickname" in user_columns
        assert user_columns["nickname"][3] == 0
        assert "avatar_url" in user_columns
        assert user_columns["avatar_url"][3] == 0
        assert "token_version" in user_columns
        assert user_columns["token_version"][3] == 1
        assert str(user_columns["token_version"][4]) == "0"
        assert tuple(row for row in user_row) == (None, None, 0)
        assert set(favorite_columns) == {"id", "user_id", "product_id", "created_at"}
        assert set(history_columns) == {"id", "user_id", "product_id", "viewed_at"}
        assert "ix_t_user_favorite_user_id" in favorite_indexes
        assert "idx_favorite_user_created" in favorite_indexes
        assert "ix_t_browse_history_user_id" in history_indexes
        assert "idx_browse_user_viewed" in history_indexes
        assert "uk_favorite_user_product" in str(favorite_sql)
        assert "uk_browse_user_product" in str(history_sql)

        async with engine.begin() as connection:
            await connection.run_sync(_downgrade_0007)
        async with engine.connect() as connection:
            remaining_tables = set(
                (
                    await connection.execute(
                        text("SELECT name FROM sqlite_master WHERE type = 'table'")
                    )
                ).scalars()
            )
            user_columns_after = await connection.run_sync(_table_columns, "t_user")
            user_count = await connection.scalar(text("SELECT COUNT(*) FROM t_user"))
        assert "t_user_favorite" not in remaining_tables
        assert "t_browse_history" not in remaining_tables
        assert "nickname" not in user_columns_after
        assert "avatar_url" not in user_columns_after
        assert "token_version" not in user_columns_after
        assert set(user_columns_after) == {
            "id",
            "username",
            "password_hash",
            "role",
            "shop_number",
            "created_at",
        }
        assert user_count == 1
    finally:
        await engine.dispose()


def _profile_settings(tmp_path: Path, *, max_image_size_mb: int = 1) -> Settings:
    return Settings(
        jwt_secret_key="unit-test-secret-key-with-at-least-32-bytes",
        upload_dir=tmp_path / "uploads",
        max_image_size_mb=max_image_size_mb,
        enable_background_sweepers=False,
    )


def _build_profile_app(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.auth_service = AuthService(settings)
    app.state.catalog_service = CatalogService()
    app.state.profile_service = ProfileService(settings)

    async def override_session() -> AsyncSession:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    return app


async def _register_buyer(
    client: httpx.AsyncClient,
    *,
    username: str = "profile_buyer",
    password: str = "secret123",
) -> dict[str, object]:
    response = await client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password, "role": "BUYER"},
    )
    assert response.status_code == 201
    return response.json()


async def test_get_me_and_patch_profile_nickname_avatar_clear_and_validation(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    settings = _profile_settings(tmp_path)
    app = _build_profile_app(session_factory, settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client)
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        initial = await client.get("/api/v1/me", headers=headers)
        assert initial.status_code == 200
        assert initial.json()["username"] == "profile_buyer"
        assert initial.json()["nickname"] is None
        assert initial.json()["avatar_url"] is None

        nickname_only = await client.patch(
            "/api/v1/me/profile", headers=headers, json={"nickname": "小买家"}
        )
        assert nickname_only.status_code == 200
        assert nickname_only.json()["nickname"] == "小买家"
        assert nickname_only.json()["avatar_url"] is None

        avatar_url = "/uploads/avatars/" + "a" * 32 + ".png"
        avatar_only = await client.patch(
            "/api/v1/me/profile", headers=headers, json={"avatar_url": avatar_url}
        )
        assert avatar_only.status_code == 200
        assert avatar_only.json()["avatar_url"] == avatar_url
        assert avatar_only.json()["nickname"] == "小买家"

        cleared = await client.patch("/api/v1/me/profile", headers=headers, json={"nickname": None})
        assert cleared.status_code == 200
        assert cleared.json()["nickname"] is None
        assert cleared.json()["avatar_url"] == avatar_url

        invalid_avatar = await client.patch(
            "/api/v1/me/profile",
            headers=headers,
            json={"avatar_url": "https://evil.example/avatar.png"},
        )
        assert invalid_avatar.status_code == 422
        wrong_prefix = await client.patch(
            "/api/v1/me/profile",
            headers=headers,
            json={"avatar_url": "/uploads/products/" + "a" * 32 + ".png"},
        )
        assert wrong_prefix.status_code == 422
        empty_nickname = await client.patch(
            "/api/v1/me/profile", headers=headers, json={"nickname": ""}
        )
        assert empty_nickname.status_code == 422
        long_nickname = await client.patch(
            "/api/v1/me/profile", headers=headers, json={"nickname": "x" * 65}
        )
        assert long_nickname.status_code == 422

        final = await client.get("/api/v1/me", headers=headers)
        assert final.status_code == 200
        assert final.json()["nickname"] is None
        assert final.json()["avatar_url"] == avatar_url


async def test_jwt_token_version_legacy_default_deleted_user_and_mismatch(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    settings = _profile_settings(tmp_path)
    app = _build_profile_app(session_factory, settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, username="version_buyer")
        user_id = int(str(registered["user"]["user_id"]))
        username = str(registered["user"]["username"])
        token_v0 = str(registered["access_token"])
        headers_v0 = {"Authorization": "Bearer " + token_v0}
        assert (await client.get("/api/v1/me", headers=headers_v0)).status_code == 200

        missing = await client.get(
            "/api/v1/me",
            headers={
                "Authorization": "Bearer "
                + create_access_token(
                    user_id=999_999,
                    username="ghost",
                    role=UserRole.BUYER,
                    shop_number=None,
                    token_version=0,
                    settings=settings,
                )
            },
        )
        assert missing.status_code == 401

        now = datetime.now(tz=UTC)
        legacy_payload = {
            "sub": str(user_id),
            "username": username,
            "role": "BUYER",
            "shop_number": None,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        }
        legacy_token = jwt.encode(
            legacy_payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm
        )
        legacy_headers = {"Authorization": "Bearer " + legacy_token}
        assert (await client.get("/api/v1/me", headers=legacy_headers)).status_code == 200

        async with session_factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            user.token_version = 1
            await session.commit()
        assert (await client.get("/api/v1/me", headers=headers_v0)).status_code == 401
        assert (await client.get("/api/v1/me", headers=legacy_headers)).status_code == 401

        token_v1 = create_access_token(
            user_id=user_id,
            username=username,
            role=UserRole.BUYER,
            shop_number=None,
            token_version=1,
            settings=settings,
        )
        headers_v1 = {"Authorization": "Bearer " + token_v1}
        assert (await client.get("/api/v1/me", headers=headers_v1)).status_code == 200

        async with session_factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            await session.delete(user)
            await session.commit()
        assert (await client.get("/api/v1/me", headers=headers_v1)).status_code == 401


@pytest.mark.parametrize(
    ("filename", "content", "extension"),
    [
        ("avatar.png", PNG_BYTES, "png"),
        ("avatar.jpg", JPEG_BYTES, "jpg"),
        ("avatar.webp", WEBP_BYTES, "webp"),
    ],
)
async def test_avatar_upload_persists_real_png_jpeg_webp(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    filename: str,
    content: bytes,
    extension: str,
) -> None:
    settings = _profile_settings(tmp_path)
    app = _build_profile_app(session_factory, settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, username=f"avatar_{extension}")
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        response = await client.post(
            "/api/v1/me/avatar",
            headers=headers,
            files={"file": (filename, content, "application/octet-stream")},
        )
        assert response.status_code == 200
        avatar_url = response.json()["avatar_url"]
        assert re.fullmatch(rf"/uploads/avatars/[a-f0-9]{{32}}\.{extension}", avatar_url)
        stored = settings.upload_dir / "avatars" / avatar_url.rsplit("/", 1)[1]
        assert stored.exists()
        assert stored.read_bytes() == content
        me = await client.get("/api/v1/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["avatar_url"] == avatar_url


async def test_avatar_upload_rejects_forged_and_oversized_images(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    settings = _profile_settings(tmp_path, max_image_size_mb=1)
    app = _build_profile_app(session_factory, settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, username="avatar_guard")
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        forged = await client.post(
            "/api/v1/me/avatar",
            headers=headers,
            files={"file": ("evil.png", b"<script>alert(1)</script>", "image/png")},
        )
        assert forged.status_code == 422
        oversized = PNG_BYTES + b"\x00" * (1024 * 1024)
        too_big = await client.post(
            "/api/v1/me/avatar",
            headers=headers,
            files={"file": ("big.png", oversized, "image/png")},
        )
        assert too_big.status_code == 413
        me = await client.get("/api/v1/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["avatar_url"] is None
        avatars_dir = settings.upload_dir / "avatars"
        assert not avatars_dir.exists() or not any(avatars_dir.iterdir())


async def test_password_change_rejects_bad_or_same_password_and_rotates_token(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    settings = _profile_settings(tmp_path)
    app = _build_profile_app(session_factory, settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, username="password_buyer")
        old_token = str(registered["access_token"])
        user_id = int(str(registered["user"]["user_id"]))
        old_headers = {"Authorization": "Bearer " + old_token}

        wrong = await client.post(
            "/api/v1/me/password",
            headers=old_headers,
            json={"current_password": "not-my-password", "new_password": "newsecret456"},
        )
        assert wrong.status_code in (400, 401)
        assert (await client.get("/api/v1/me", headers=old_headers)).status_code == 200

        same = await client.post(
            "/api/v1/me/password",
            headers=old_headers,
            json={"current_password": "secret123", "new_password": "secret123"},
        )
        assert same.status_code == 422
        assert (await client.get("/api/v1/me", headers=old_headers)).status_code == 200

        too_short = await client.post(
            "/api/v1/me/password",
            headers=old_headers,
            json={"current_password": "secret123", "new_password": "12345"},
        )
        assert too_short.status_code == 422

        changed = await client.post(
            "/api/v1/me/password",
            headers=old_headers,
            json={"current_password": "secret123", "new_password": "newsecret456"},
        )
        assert changed.status_code == 200
        new_token = str(changed.json()["access_token"])
        assert new_token != old_token
        assert changed.json()["user"]["user_id"] == str(user_id)
        new_headers = {"Authorization": "Bearer " + new_token}
        assert (await client.get("/api/v1/me", headers=old_headers)).status_code == 401
        assert (await client.get("/api/v1/me", headers=new_headers)).status_code == 200

        old_login = await client.post(
            "/api/v1/auth/login",
            json={"username": "password_buyer", "password": "secret123"},
        )
        assert old_login.status_code == 401
        new_login = await client.post(
            "/api/v1/auth/login",
            json={"username": "password_buyer", "password": "newsecret456"},
        )
        assert new_login.status_code == 200
        login_headers = {"Authorization": "Bearer " + str(new_login.json()["access_token"])}
        assert (await client.get("/api/v1/me", headers=login_headers)).status_code == 200

        async with session_factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            assert user.token_version == 1
            assert verify_password("newsecret456", user.password_hash)
            assert not verify_password("secret123", user.password_hash)

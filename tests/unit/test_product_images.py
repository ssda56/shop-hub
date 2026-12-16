"""Product image upload, schema guardrail, and image_url persistence tests."""

import re
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.security import UserRole, create_access_token
from app.models import Product, User
from app.schemas import (
    ProductCreateRequest,
    ProductUpdateRequest,
)
from app.services.auth_service import AuthService
from app.services.catalog_service import CatalogService

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP_BYTES = b"RIFF" + (40).to_bytes(4, "little") + b"WEBP" + b"\x00" * 40
VALID_IMAGE_URL = "/uploads/products/" + "a" * 32 + ".webp"


@pytest.fixture
def image_settings(tmp_path: Path) -> Settings:
    return Settings(
        jwt_secret_key="unit-test-secret-key-with-at-least-32-bytes",
        upload_dir=tmp_path / "uploads",
        max_image_size_mb=1,
        enable_background_sweepers=False,
    )


@pytest.fixture(autouse=True)
async def _seed_image_auth_users(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add_all(
            [
                User(
                    id=9001,
                    username="image_merchant",
                    password_hash="x",
                    role="MERCHANT",
                    shop_number=10001,
                ),
                User(
                    id=1001,
                    username="image_buyer",
                    password_hash="x",
                    role="BUYER",
                ),
            ]
        )
        await session.commit()


def _merchant_token(settings: Settings) -> str:
    return create_access_token(
        user_id=9001,
        username="image_merchant",
        role=UserRole.MERCHANT,
        shop_number=10001,
        settings=settings,
    )


def _buyer_token(settings: Settings) -> str:
    return create_access_token(
        user_id=1001,
        username="image_buyer",
        role=UserRole.BUYER,
        shop_number=None,
        settings=settings,
    )


def _build_app(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.auth_service = AuthService(settings)
    app.state.catalog_service = CatalogService()

    async def override_session() -> AsyncSession:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    return app


@pytest.mark.parametrize(
    ("filename", "content", "extension"),
    [
        ("photo.png", PNG_BYTES, "png"),
        ("photo.jpg", JPEG_BYTES, "jpg"),
        ("photo.webp", WEBP_BYTES, "webp"),
    ],
)
async def test_merchant_uploads_supported_images(
    session_factory: async_sessionmaker[AsyncSession],
    image_settings: Settings,
    filename: str,
    content: bytes,
    extension: str,
) -> None:
    app = _build_app(session_factory, image_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/merchant/products/upload-image",
            headers={"Authorization": "Bearer " + _merchant_token(image_settings)},
            files={"file": (filename, content, "application/octet-stream")},
        )
    assert response.status_code == 200
    image_url = response.json()["image_url"]
    assert re.fullmatch(r"/uploads/products/[a-f0-9]{32}\.(png|jpg|webp)", image_url)
    assert image_url.endswith("." + extension)
    stored = image_settings.upload_dir / "products" / image_url.rsplit("/", 1)[1]
    assert stored.exists()
    assert stored.read_bytes() == content


async def test_forged_extension_non_image_is_rejected(
    session_factory: async_sessionmaker[AsyncSession], image_settings: Settings
) -> None:
    app = _build_app(session_factory, image_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/merchant/products/upload-image",
            headers={"Authorization": "Bearer " + _merchant_token(image_settings)},
            files={"file": ("evil.png", b"<script>alert(1)</script>", "image/png")},
        )
    assert response.status_code == 422
    products_dir = image_settings.upload_dir / "products"
    assert not products_dir.exists() or not any(products_dir.iterdir())


async def test_oversized_upload_is_rejected_with_413(
    session_factory: async_sessionmaker[AsyncSession], image_settings: Settings
) -> None:
    oversized = PNG_BYTES + b"\x00" * (1024 * 1024)
    app = _build_app(session_factory, image_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/merchant/products/upload-image",
            headers={"Authorization": "Bearer " + _merchant_token(image_settings)},
            files={"file": ("big.png", oversized, "image/png")},
        )
    assert response.status_code == 413
    products_dir = image_settings.upload_dir / "products"
    assert not products_dir.exists() or not any(products_dir.iterdir())


async def test_buyer_cannot_upload_image(
    session_factory: async_sessionmaker[AsyncSession], image_settings: Settings
) -> None:
    app = _build_app(session_factory, image_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/merchant/products/upload-image",
            headers={"Authorization": "Bearer " + _buyer_token(image_settings)},
            files={"file": ("photo.png", PNG_BYTES, "image/png")},
        )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "bad_image_url",
    [
        "javascript:alert(1)",
        "https://evil.example.net/uploads/products/" + "a" * 32 + ".png",
        "/uploads/products/../secret.png",
        "/uploads/products/not-a-uuid.png",
        "/uploads/products/" + "A" * 32 + ".png",
    ],
)
def test_product_schema_rejects_unsafe_image_urls(bad_image_url: str) -> None:
    with pytest.raises(ValidationError):
        ProductCreateRequest(
            title="安全校验",
            price=Decimal("1.00"),
            stock=1,
            image_url=bad_image_url,
        )
    with pytest.raises(ValidationError):
        ProductUpdateRequest(image_url=bad_image_url)


async def test_http_product_routes_reject_unsafe_image_url(
    session_factory: async_sessionmaker[AsyncSession], image_settings: Settings
) -> None:
    app = _build_app(session_factory, image_settings)
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer " + _merchant_token(image_settings)}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/merchant/products",
            headers=headers,
            json={
                "title": "非法外链",
                "description": "",
                "price": "10.00",
                "stock": 1,
                "status": 1,
                "image_url": "javascript:alert(1)",
            },
        )
    assert response.status_code == 422


async def test_product_image_url_create_read_and_clear(db_session: AsyncSession) -> None:
    service = CatalogService()
    created = await service.create_product(
        db_session,
        shop_number=10001,
        req=ProductCreateRequest(
            title="带图商品",
            description="",
            price=Decimal("99.00"),
            stock=3,
            image_url=VALID_IMAGE_URL,
        ),
    )
    assert created.image_url == VALID_IMAGE_URL
    listed = await service.list_products(db_session, shop_number=10001)
    assert [product.image_url for product in listed] == [VALID_IMAGE_URL]

    cleared = await service.update_product(
        db_session,
        product_id=int(created.id),
        shop_number=10001,
        req=ProductUpdateRequest(image_url=None),
    )
    assert cleared.image_url is None
    stored = await db_session.get(Product, int(created.id))
    assert stored is not None
    assert stored.image_url is None

    restored = await service.update_product(
        db_session,
        product_id=int(created.id),
        shop_number=10001,
        req=ProductUpdateRequest(image_url=VALID_IMAGE_URL),
    )
    assert restored.image_url == VALID_IMAGE_URL

    plain = await service.create_product(
        db_session,
        shop_number=10001,
        req=ProductCreateRequest(
            title="无图商品",
            description="",
            price=Decimal("19.00"),
            stock=1,
        ),
    )
    assert plain.image_url is None


async def test_http_product_create_and_patch_image_url(
    session_factory: async_sessionmaker[AsyncSession], image_settings: Settings
) -> None:
    app = _build_app(session_factory, image_settings)
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer " + _merchant_token(image_settings)}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/merchant/products",
            headers=headers,
            json={
                "title": "带图商品",
                "description": "",
                "price": "9.90",
                "stock": 2,
                "status": 1,
                "image_url": VALID_IMAGE_URL,
            },
        )
        assert created.status_code == 201
        assert created.json()["image_url"] == VALID_IMAGE_URL
        product_id = created.json()["id"]
        patched = await client.patch(
            "/api/v1/merchant/products/" + product_id,
            headers=headers,
            json={"image_url": None},
        )
        assert patched.status_code == 200
        assert patched.json()["image_url"] is None

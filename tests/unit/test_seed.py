"""Demo seed regressions: idempotency, account logins, catalog coverage, and protected fields."""

from collections import Counter
from decimal import Decimal

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import UserRole
from app.models import Product
from app.schemas import LoginRequest
from app.services.auth_service import AuthService
from app.services.catalog_service import CatalogService
from scripts.seed_demo_data import (
    DEMO_ADMIN_USERNAME,
    DEMO_BUYER_USERNAME,
    DEMO_MERCHANT_SHOP_NUMBER,
    DEMO_MERCHANT_USERNAME,
    DEMO_MERCHANTS,
    DEMO_PASSWORD,
    DEMO_PRODUCTS,
    DEMO_REVIEWS,
    seed_demo_data,
)

ORIGINAL_SHOP_TITLES = {
    "静音无线机械键盘": "PERIPHERALS",
    "人体工学垂直鼠标": "PERIPHERALS",
    "27 英寸 4K IPS 显示器": "DISPLAY",
    "氮化镓 65W 充电器": "CHARGING",
    "便携蓝牙音箱": "AUDIO",
    "主动降噪头戴耳机": "AUDIO",
    "铝合金笔记本支架": "ACCESSORIES",
    "USB-C 七合一扩展坞": "ACCESSORIES",
}
EXPECTED_SHOP_COUNTS = {10001: 8, 10002: 5, 10003: 5, 10004: 6}
EXPECTED_CATEGORY_COUNTS = {
    "PERIPHERALS": 5,
    "DISPLAY": 5,
    "AUDIO": 5,
    "CHARGING": 5,
    "ACCESSORIES": 4,
}


async def test_seed_demo_data_is_idempotent_and_logs_in_all_accounts(
    sqlite_engine: AsyncEngine, test_settings: Settings
) -> None:
    db = DatabaseManager(test_settings, engine=sqlite_engine)
    try:
        first = await seed_demo_data(db)
        second = await seed_demo_data(db)
        assert first == second
        assert second["users"] == 6
        assert second["merchants"] == 4
        assert second["products"] == 24
        assert second["addresses"] == 1
        assert 16 <= len(DEMO_REVIEWS) <= 20
        assert second["reviews"] == len(DEMO_REVIEWS)
        assert second["admin_user_id"] > 0

        expected_merchants = [
            (DEMO_MERCHANT_USERNAME, DEMO_MERCHANT_SHOP_NUMBER),
            ("merchant_display", 10002),
            ("merchant_audio", 10003),
            ("merchant_power", 10004),
        ]
        assert [(item.username, item.shop_number) for item in DEMO_MERCHANTS] == expected_merchants
        assert all(item.password == DEMO_PASSWORD for item in DEMO_MERCHANTS)
        assert all(item.role is UserRole.MERCHANT for item in DEMO_MERCHANTS)

        auth = AuthService(test_settings)
        async with db.sessionmaker() as session:
            buyer = await auth.login(
                session, LoginRequest(username=DEMO_BUYER_USERNAME, password=DEMO_PASSWORD)
            )
            admin = await auth.login(
                session, LoginRequest(username=DEMO_ADMIN_USERNAME, password=DEMO_PASSWORD)
            )
            merchants = [
                await auth.login(session, LoginRequest(username=username, password=DEMO_PASSWORD))
                for username, _shop_number in expected_merchants
            ]

        assert buyer.user.role is UserRole.BUYER
        assert buyer.user.shop_number is None
        assert admin.user.role is UserRole.ADMIN
        assert admin.user.shop_number is None
        assert int(admin.user.user_id) == second["admin_user_id"]
        for login, (_username, shop_number) in zip(merchants, expected_merchants, strict=True):
            assert login.access_token
            assert login.user.role is UserRole.MERCHANT
            assert login.user.shop_number == str(shop_number)
    finally:
        await db.close()


async def test_seed_populates_balanced_catalog_and_catalog_api_paginates(
    sqlite_engine: AsyncEngine, test_settings: Settings
) -> None:
    db = DatabaseManager(test_settings, engine=sqlite_engine)
    try:
        summary = await seed_demo_data(db)
        assert summary["products"] == 24
        assert len(DEMO_PRODUCTS) == 24
        assert dict(Counter(item.shop_number for item in DEMO_PRODUCTS)) == EXPECTED_SHOP_COUNTS
        assert dict(Counter(item.category for item in DEMO_PRODUCTS)) == EXPECTED_CATEGORY_COUNTS

        async with db.sessionmaker() as session:
            products = (
                await session.scalars(
                    select(Product).where(Product.shop_number.in_(EXPECTED_SHOP_COUNTS))
                )
            ).all()

        assert len(products) == 24
        assert all(product.status == 1 for product in products)
        assert dict(Counter(product.shop_number for product in products)) == EXPECTED_SHOP_COUNTS
        originals = {
            product.title: product.category for product in products if product.shop_number == 10001
        }
        assert originals == ORIGINAL_SHOP_TITLES
        categories = Counter(product.category for product in products)
        assert dict(categories) == EXPECTED_CATEGORY_COUNTS
        assert all(4 <= count <= 5 for count in categories.values())
        assert min(product.price for product in products) == Decimal("39.00")
        assert max(product.price for product in products) == Decimal("2899.00")

        sold_out_titles = {product.title for product in products if product.stock == 0}
        assert len(sold_out_titles) == 2
        assert sold_out_titles.isdisjoint(ORIGINAL_SHOP_TITLES)
        assert all(
            product.stock > 0 for product in products if product.title not in sold_out_titles
        )

        app = FastAPI()
        app.include_router(router)
        app.state.catalog_service = CatalogService()

        async def override_session():
            async with db.sessionmaker() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_session
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            pages = []
            for page in (1, 2, 3):
                response = await client.get(
                    "/api/v1/catalog/products", params={"page": page, "page_size": 8}
                )
                assert response.status_code == 200
                pages.append(response.json())

            assert [body["total"] for body in pages] == [24, 24, 24]
            assert [body["page"] for body in pages] == [1, 2, 3]
            assert [body["has_more"] for body in pages] == [True, True, False]
            assert [len(body["items"]) for body in pages] == [8, 8, 8]
            item_ids = [item["id"] for body in pages for item in body["items"]]
            assert len(set(item_ids)) == 24

            for shop_number, expected_count in EXPECTED_SHOP_COUNTS.items():
                response = await client.get(
                    "/api/v1/catalog/products",
                    params={"page": 1, "page_size": 8, "shop_number": str(shop_number)},
                )
                assert response.status_code == 200
                body = response.json()
                assert body["total"] == expected_count
                assert len(body["items"]) == expected_count
                assert body["has_more"] is False
                assert {item["shop_number"] for item in body["items"]} == {str(shop_number)}
    finally:
        await db.close()


async def test_seed_preserves_existing_product_fields_and_repairs_only_category(
    sqlite_engine: AsyncEngine, test_settings: Settings
) -> None:
    db = DatabaseManager(test_settings, engine=sqlite_engine)
    try:
        baseline = await seed_demo_data(db)
        async with db.sessionmaker() as session:
            originals = (
                await session.scalars(
                    select(Product).where(Product.shop_number == DEMO_MERCHANT_SHOP_NUMBER)
                )
            ).all()
            assert len(originals) == 8
            expected_originals: dict[str, tuple[object, ...]] = {}
            for index, product in enumerate(originals):
                product.image_url = f"/uploads/products/original-{index}.png"
                product.stock = 700 + index
                product.price = Decimal("41.00") + index
                product.sales_count = 80 + index
                expected_originals[product.title] = (
                    product.category,
                    product.image_url,
                    product.stock,
                    product.price,
                    product.sales_count,
                )

            display = await session.scalar(
                select(Product).where(
                    Product.shop_number == 10002,
                    Product.title == "32 英寸 4K 专业设计显示器",
                )
            )
            assert display is not None
            display.category = "AUDIO"
            display.image_url = "/uploads/products/preserved-display.webp"
            display.stock = 7
            display.price = Decimal("1999.00")
            display.sales_count = 23
            display_id = display.id
            expected_display: tuple[object, ...] = (
                display.image_url,
                display.stock,
                display.price,
                display.sales_count,
            )
            await session.commit()

        again = await seed_demo_data(db)
        assert again == baseline

        async with db.sessionmaker() as session:
            originals = (
                await session.scalars(
                    select(Product).where(Product.shop_number == DEMO_MERCHANT_SHOP_NUMBER)
                )
            ).all()
            assert {
                product.title: product.category for product in originals
            } == ORIGINAL_SHOP_TITLES
            for product in originals:
                assert (
                    product.category,
                    product.image_url,
                    product.stock,
                    product.price,
                    product.sales_count,
                ) == expected_originals[product.title]

            display = await session.get(Product, display_id)
            assert display is not None
            assert display.shop_number == 10002
            assert display.title == "32 英寸 4K 专业设计显示器"
            assert display.category == "DISPLAY"
            assert (
                display.image_url,
                display.stock,
                display.price,
                display.sales_count,
            ) == expected_display
    finally:
        await db.close()

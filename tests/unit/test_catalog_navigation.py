"""Catalog filters, migration 0006, and sales-count regression tests on aiosqlite."""

import importlib.util
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import UserRole, create_access_token
from app.core.snowflake import SnowflakeGenerator
from app.models import Address, CartItem, Order, Product, Refund, User
from app.schemas import (
    OrderCreateRequest,
    OrderResponse,
    PaymentCallbackRequest,
    PaymentCreateRequest,
    RefundCreateRequest,
    RefundDecisionRequest,
)
from app.services.auth_service import AuthService
from app.services.background_tasks import BackgroundSweepers
from app.services.catalog_service import CatalogService
from app.services.order_service import OrderConflictError, OrderService
from tests.unit.coupon_stub import CouponStub

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "alembic" / "versions"
MIGRATION_0006 = "0006_add_product_category_and_sales"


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


def _upgrade_to_0005(connection: Connection) -> None:
    for name in (
        "0001_initial_shop_schema",
        "0002_add_product_image_url",
        "0003_add_chat_tables",
        "0004_add_order_fulfillment_and_item_image",
        "0005_add_payment_records",
    ):
        _run_migration(connection, name, "upgrade")


def _upgrade_0006(connection: Connection) -> None:
    _run_migration(connection, MIGRATION_0006, "upgrade")


def _downgrade_0006(connection: Connection) -> None:
    _run_migration(connection, MIGRATION_0006, "downgrade")


def _repeat_0006_backfill(connection: Connection) -> None:
    module = _load_migration(MIGRATION_0006)
    migration_context = MigrationContext.configure(connection)
    with Operations.context(migration_context):
        module._backfill_product_metadata()


def _product_columns(connection: Connection) -> dict[str, tuple[object, ...]]:
    rows = connection.execute(text("PRAGMA table_info('t_product')")).all()
    return {str(row[1]): tuple(row) for row in rows}


def _product_indexes(connection: Connection) -> set[str]:
    rows = connection.execute(text("PRAGMA index_list('t_product')")).all()
    return {str(row[1]) for row in rows}


def _index_columns(connection: Connection, index_name: str) -> list[str]:
    rows = connection.execute(text(f"PRAGMA index_info('{index_name}')")).all()
    return [str(row[2]) for row in rows]


def _insert_history(connection: Connection) -> None:
    products = (
        (1, "静音无线机械键盘"),
        (2, "人体工学垂直鼠标"),
        (3, "27 英寸 4K IPS 显示器"),
        (4, "氮化镓 65W 充电器"),
        (5, "便携蓝牙音箱"),
        (6, "主动降噪头戴耳机"),
        (7, "铝合金笔记本支架"),
        (8, "USB-C 七合一扩展坞"),
        (9, "历史自定义配件"),
    )
    connection.execute(
        text(
            "INSERT INTO t_product "
            "(id, shop_number, title, description, price, stock, status, created_at, updated_at) "
            "VALUES (:id, 10001, :title, '', '99.00', 10, 1, :ts, :ts)"
        ),
        [
            {"id": product_id, "title": title, "ts": "2026-12-01 10:00:00"}
            for product_id, title in products
        ],
    )
    orders = (
        (101, "PAID"),
        (102, "SHIPPED"),
        (103, "COMPLETED"),
        (104, "CANCELLED"),
        (105, "REFUNDED"),
        (106, "REFUND_REQUESTED"),
        (107, "CREATED"),
    )
    connection.execute(
        text(
            "INSERT INTO t_order "
            "(id, user_id, shop_number, idempotency_key, status, original_amount, "
            "discount_amount, payable_amount, coupon_degraded, shipping_snapshot, "
            "expires_at, created_at, updated_at) "
            "VALUES (:id, 2001, 10001, :key, :status, '100.00', '0.00', '100.00', 0, "
            "'{}', '2026-12-30 10:00:00', :ts, :ts)"
        ),
        [
            {
                "id": order_id,
                "key": f"history-{order_id}",
                "status": status,
                "ts": "2026-12-01 10:00:00",
            }
            for order_id, status in orders
        ],
    )
    items = (
        (101, 1, 2),
        (102, 1, 3),
        (103, 1, 1),
        (104, 1, 5),
        (105, 1, 7),
        (106, 1, 11),
        (107, 1, 13),
        (102, 2, 2),
        (103, 2, 1),
        (103, 3, 4),
        (101, 5, 1),
    )
    for item_id, (order_id, product_id, quantity) in enumerate(items, start=1):
        connection.execute(
            text(
                "INSERT INTO t_order_item "
                "(id, order_id, product_id, title_snapshot, unit_price_snapshot, quantity, "
                "subtotal) VALUES (:id, :order_id, :product_id, '历史商品', '10.00', "
                ":quantity, :subtotal)"
            ),
            {
                "id": item_id,
                "order_id": order_id,
                "product_id": product_id,
                "quantity": quantity,
                "subtotal": f"{quantity * 10}.00",
            },
        )


async def test_migration_0006_upgrade_backfills_and_downgrade_removes_schema(
    tmp_path: Path,
) -> None:
    module = _load_migration(MIGRATION_0006)
    assert module.down_revision == "0005_add_payment_records"
    assert str(module.revision).startswith("0006_")
    assert len(str(module.revision)) <= 32

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration_0006.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to_0005)
            await connection.run_sync(_insert_history)

        async with engine.connect() as connection:
            before_columns = await connection.run_sync(_product_columns)
        assert "category" not in before_columns
        assert "sales_count" not in before_columns

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_0006)
            await connection.run_sync(_repeat_0006_backfill)
            await connection.run_sync(_repeat_0006_backfill)

        async with engine.connect() as connection:
            columns = await connection.run_sync(_product_columns)
            indexes = await connection.run_sync(_product_indexes)
            index_columns = {}
            for index_name in (
                "idx_product_status_category_price",
                "idx_product_status_sales",
            ):
                index_columns[index_name] = await connection.run_sync(_index_columns, index_name)
            rows = (
                await connection.execute(
                    text("SELECT id, category, sales_count FROM t_product ORDER BY id")
                )
            ).all()
        assert "category" in columns
        assert "sales_count" in columns
        assert columns["category"][3] == 1
        assert columns["sales_count"][3] == 1
        assert "ACCESSORIES" in str(columns["category"][4])
        assert str(columns["sales_count"][4]) == "0"
        assert "idx_product_status_category_price" in indexes
        assert "idx_product_status_sales" in indexes
        assert index_columns["idx_product_status_category_price"] == [
            "status",
            "category",
            "price",
        ]
        assert index_columns["idx_product_status_sales"] == ["status", "sales_count"]
        assert [(row[1], row[2]) for row in rows] == [
            ("PERIPHERALS", 6),
            ("PERIPHERALS", 3),
            ("DISPLAY", 4),
            ("CHARGING", 0),
            ("AUDIO", 1),
            ("AUDIO", 0),
            ("ACCESSORIES", 0),
            ("ACCESSORIES", 0),
            ("ACCESSORIES", 0),
        ]
        assert rows[2][1] == "DISPLAY"

        async with engine.begin() as connection:
            await connection.run_sync(_downgrade_0006)
        async with engine.connect() as connection:
            after_columns = await connection.run_sync(_product_columns)
            after_indexes = await connection.run_sync(_product_indexes)
            remaining = await connection.scalar(text("SELECT COUNT(*) FROM t_product"))
        assert "category" not in after_columns
        assert "sales_count" not in after_columns
        assert "idx_product_status_category_price" not in after_indexes
        assert "idx_product_status_sales" not in after_indexes
        assert remaining == 9
    finally:
        await engine.dispose()


async def _add_catalog_product(
    session: AsyncSession,
    *,
    title: str,
    price: str,
    category: str = "ACCESSORIES",
    stock: int = 5,
    sales_count: int = 0,
    status: int = 1,
    shop_number: int = 10001,
    description: str = "",
) -> Product:
    product = Product(
        shop_number=shop_number,
        title=title,
        description=description,
        price=Decimal(price),
        stock=stock,
        status=status,
        category=category,
        sales_count=sales_count,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)
    return product


async def test_catalog_filters_by_category_and_returns_global_facets(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    keyboard = await _add_catalog_product(
        db_session, title="机械键盘", price="199.00", category="PERIPHERALS", sales_count=10
    )
    display = await _add_catalog_product(
        db_session,
        title="4K 显示器",
        price="1599.00",
        category="DISPLAY",
        stock=0,
        sales_count=4,
        shop_number=20002,
    )
    await _add_catalog_product(
        db_session, title="降噪耳机", price="499.00", category="AUDIO", sales_count=6
    )
    await _add_catalog_product(
        db_session,
        title="下架耳机",
        price="99.00",
        category="AUDIO",
        status=0,
        sales_count=99,
    )

    result = await service.list_catalog_products(db_session, category="DISPLAY")
    assert [item.id for item in result.items] == [str(display.id)]
    assert result.total == 1
    assert result.page == 1
    assert result.page_size == 8
    assert result.has_more is False
    assert [(facet.code, facet.label, facet.count) for facet in result.categories] == [
        ("PERIPHERALS", "键鼠外设", 1),
        ("DISPLAY", "显示设备", 1),
        ("AUDIO", "音频耳机", 1),
        ("CHARGING", "充电配件", 0),
        ("ACCESSORIES", "桌面配件", 0),
    ]
    assert [(shop.shop_number, shop.product_count) for shop in result.shops] == [
        ("10001", 2),
        ("20002", 1),
    ]
    legacy_filtered = await service.list_products(db_session, category="AUDIO")
    assert [item.title for item in legacy_filtered] == ["降噪耳机"]
    assert keyboard.sales_count == 10


async def test_catalog_combines_keyword_category_price_stock_and_shop_filters(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    target = await _add_catalog_product(
        db_session,
        title="氮化镓 65W 充电器",
        description="双 Type-C 输出",
        price="99.00",
        category="CHARGING",
        stock=5,
    )
    blockers = [
        ("氮化镓充电配件套装", "99.00", "ACCESSORIES", 5, 10001),
        ("氮化镓 65W 充电器", "99.00", "CHARGING", 5, 20002),
        ("氮化镓迷你充电器", "20.00", "CHARGING", 5, 10001),
        ("氮化镓桌面充电器", "500.00", "CHARGING", 5, 10001),
        ("氮化镓 65W 充电器（缺货）", "99.00", "CHARGING", 0, 10001),
        ("静音无线机械键盘", "99.00", "CHARGING", 5, 10001),
    ]
    for title, price, category, stock, shop_number in blockers:
        await _add_catalog_product(
            db_session,
            title=title,
            price=price,
            category=category,
            stock=stock,
            shop_number=shop_number,
        )

    result = await service.list_catalog_products(
        db_session,
        keyword="充电头",
        category="CHARGING",
        min_price=Decimal("50.00"),
        max_price=Decimal("150.00"),
        in_stock_only=True,
        shop_number=10001,
    )
    assert [item.id for item in result.items] == [str(target.id)]
    assert result.total == 1
    assert result.has_more is False


async def test_catalog_comprehensive_sales_and_price_sorting_without_keyword(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    first = await _add_catalog_product(db_session, title="商品 A", price="100.00", sales_count=5)
    second = await _add_catalog_product(db_session, title="商品 B", price="50.00", sales_count=20)
    third = await _add_catalog_product(db_session, title="商品 C", price="300.00", sales_count=20)
    fourth = await _add_catalog_product(db_session, title="商品 D", price="50.00", sales_count=0)

    comprehensive = await service.list_catalog_products(db_session)
    assert [item.id for item in comprehensive.items] == [
        str(third.id),
        str(second.id),
        str(first.id),
        str(fourth.id),
    ]
    sales_desc = await service.list_catalog_products(db_session, sort="sales_desc")
    assert [item.id for item in sales_desc.items] == [
        str(third.id),
        str(second.id),
        str(first.id),
        str(fourth.id),
    ]
    price_asc = await service.list_catalog_products(db_session, sort="price_asc")
    assert [item.id for item in price_asc.items] == [
        str(fourth.id),
        str(second.id),
        str(first.id),
        str(third.id),
    ]
    price_desc = await service.list_catalog_products(db_session, sort="price_desc")
    assert [item.id for item in price_desc.items] == [
        str(third.id),
        str(first.id),
        str(fourth.id),
        str(second.id),
    ]


async def test_catalog_keyword_comprehensive_uses_relevance_then_sales_and_id(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    first = await _add_catalog_product(db_session, title="无线鼠标", price="89.00", sales_count=2)
    second = await _add_catalog_product(
        db_session,
        title="人体工学鼠标",
        description="可搭配无线鼠标使用",
        price="129.00",
        sales_count=999,
    )
    third = await _add_catalog_product(
        db_session, title="无线键盘", price="199.00", sales_count=999
    )
    fourth = await _add_catalog_product(
        db_session, title="无线鼠标套装", price="159.00", sales_count=10
    )

    comprehensive = await service.list_catalog_products(
        db_session, keyword="无线鼠标", sort="comprehensive"
    )
    assert [item.id for item in comprehensive.items] == [
        str(fourth.id),
        str(first.id),
        str(second.id),
        str(third.id),
    ]
    sales_desc = await service.list_catalog_products(
        db_session, keyword="无线鼠标", sort="sales_desc"
    )
    assert [item.id for item in sales_desc.items] == [
        str(third.id),
        str(second.id),
        str(fourth.id),
        str(first.id),
    ]


async def test_catalog_pagination_reports_total_page_and_has_more(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    products = []
    for index in range(10):
        products.append(
            await _add_catalog_product(
                db_session, title=f"分页商品 {index}", price="10.00", sales_count=0
            )
        )
    expected_ids = [str(product.id) for product in reversed(products)]

    first_page = await service.list_catalog_products(db_session, page=1, page_size=4)
    assert [item.id for item in first_page.items] == expected_ids[:4]
    assert (first_page.total, first_page.page, first_page.page_size) == (10, 1, 4)
    assert first_page.has_more is True

    second_page = await service.list_catalog_products(db_session, page=2, page_size=4)
    assert [item.id for item in second_page.items] == expected_ids[4:8]
    assert (second_page.total, second_page.page, second_page.page_size) == (10, 2, 4)
    assert second_page.has_more is True

    third_page = await service.list_catalog_products(db_session, page=3, page_size=4)
    assert [item.id for item in third_page.items] == expected_ids[8:]
    assert third_page.has_more is False

    beyond = await service.list_catalog_products(db_session, page=4, page_size=4)
    assert beyond.items == []
    assert beyond.total == 10
    assert beyond.has_more is False


def _build_app(
    session_factory: async_sessionmaker[AsyncSession],
    engine: AsyncEngine,
    settings: Settings,
    stub: CouponStub,
) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.auth_service = AuthService(settings)
    app.state.catalog_service = CatalogService()
    app.state.order_service = OrderService(stub.make_client(), SnowflakeGenerator(), settings)
    app.state.sweepers = BackgroundSweepers(
        DatabaseManager(settings, engine=engine), stub.make_client(), settings
    )

    async def override_session() -> AsyncSession:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    return app


async def _add_product_via_factory(
    session_factory: async_sessionmaker[AsyncSession], **kwargs: object
) -> Product:
    async with session_factory() as session:
        return await _add_catalog_product(session, **kwargs)  # type: ignore[arg-type]


async def test_catalog_routes_validate_ranges_and_products_stays_compatible(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    display = await _add_product_via_factory(
        session_factory,
        title="27 英寸 4K IPS 显示器",
        price="1599.00",
        category="DISPLAY",
        stock=4,
        sales_count=7,
    )
    keyboard = await _add_product_via_factory(
        session_factory,
        title="静音无线机械键盘",
        price="299.00",
        category="PERIPHERALS",
        stock=8,
        sales_count=3,
    )
    await _add_product_via_factory(
        session_factory,
        title="下架耳机",
        price="199.00",
        category="AUDIO",
        status=0,
    )
    app = _build_app(session_factory, sqlite_engine, test_settings, CouponStub())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        legacy = await client.get("/api/v1/products")
        assert legacy.status_code == 200
        legacy_body = legacy.json()
        assert isinstance(legacy_body, list)
        assert [item["id"] for item in legacy_body] == [
            str(keyboard.id),
            str(display.id),
        ]
        assert legacy_body[1]["category"] == "DISPLAY"
        assert legacy_body[1]["sales_count"] == 7
        legacy_display = await client.get("/api/v1/products", params={"category": "DISPLAY"})
        assert legacy_display.status_code == 200
        assert [item["id"] for item in legacy_display.json()] == [str(display.id)]

        catalog = await client.get("/api/v1/catalog/products")
        assert catalog.status_code == 200
        catalog_body = catalog.json()
        assert [item["id"] for item in catalog_body["items"]] == [
            str(display.id),
            str(keyboard.id),
        ]
        assert catalog_body["total"] == 2
        assert catalog_body["page"] == 1
        assert catalog_body["page_size"] == 8
        assert catalog_body["has_more"] is False
        assert {facet["code"]: facet["count"] for facet in catalog_body["categories"]} == {
            "PERIPHERALS": 1,
            "DISPLAY": 1,
            "AUDIO": 0,
            "CHARGING": 0,
            "ACCESSORIES": 0,
        }
        assert catalog_body["shops"] == [{"shop_number": "10001", "product_count": 2}]

        second_page = await client.get(
            "/api/v1/catalog/products", params={"page": 2, "page_size": 1}
        )
        assert second_page.status_code == 200
        second_body = second_page.json()
        assert [item["id"] for item in second_body["items"]] == [str(keyboard.id)]
        assert second_body["total"] == 2
        assert second_body["page"] == 2
        assert second_body["page_size"] == 1
        assert second_body["has_more"] is False

        invalid_range = await client.get(
            "/api/v1/catalog/products",
            params={"min_price": "100.00", "max_price": "50.00"},
        )
        assert invalid_range.status_code == 422
        assert "min_price" in invalid_range.json()["detail"]
        negative_price = await client.get("/api/v1/catalog/products", params={"min_price": "-0.01"})
        assert negative_price.status_code == 422
        invalid_sort = await client.get("/api/v1/catalog/products", params={"sort": "unknown"})
        assert invalid_sort.status_code == 422
        invalid_page_size = await client.get("/api/v1/catalog/products", params={"page_size": 51})
        assert invalid_page_size.status_code == 422
        invalid_category = await client.get(
            "/api/v1/catalog/products", params={"category": "UNKNOWN"}
        )
        assert invalid_category.status_code == 422


async def test_merchant_product_routes_create_and_update_category(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    async with session_factory() as session:
        session.add(
            User(
                id=9101,
                username="category_merchant",
                password_hash="x",
                role="MERCHANT",
                shop_number=10001,
            )
        )
        await session.commit()
    app = _build_app(session_factory, sqlite_engine, test_settings, CouponStub())
    token = create_access_token(
        user_id=9101,
        username="category_merchant",
        role=UserRole.MERCHANT,
        shop_number=10001,
        settings=test_settings,
    )
    headers = {"Authorization": f"Bearer {token}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/merchant/products",
            headers=headers,
            json={
                "title": "分类测试耳机",
                "description": "商家分类测试",
                "price": "199.00",
                "stock": 6,
                "status": 1,
                "category": "AUDIO",
            },
        )
        assert created.status_code == 201
        created_body = created.json()
        assert created_body["category"] == "AUDIO"
        assert created_body["sales_count"] == 0
        product_id = created_body["id"]

        updated = await client.patch(
            f"/api/v1/merchant/products/{product_id}",
            headers=headers,
            json={"category": "DISPLAY"},
        )
        assert updated.status_code == 200
        assert updated.json()["category"] == "DISPLAY"

        invalid_update = await client.patch(
            f"/api/v1/merchant/products/{product_id}",
            headers=headers,
            json={"category": "UNKNOWN"},
        )
        assert invalid_update.status_code == 422

        defaulted = await client.post(
            "/api/v1/merchant/products",
            headers=headers,
            json={
                "title": "默认分类商品",
                "description": "",
                "price": "59.00",
                "stock": 2,
                "status": 1,
            },
        )
        assert defaulted.status_code == 201
        assert defaulted.json()["category"] == "ACCESSORIES"
        assert defaulted.json()["sales_count"] == 0

        merchant_list = await client.get("/api/v1/merchant/products", headers=headers)
        assert merchant_list.status_code == 200
        categories = {item["id"]: item["category"] for item in merchant_list.json()}
        assert categories[product_id] == "DISPLAY"
        assert categories[defaulted.json()["id"]] == "ACCESSORIES"


def _sales_service(stub: CouponStub, settings: Settings) -> OrderService:
    return OrderService(stub.make_client(), SnowflakeGenerator(), settings)


async def _seed_buyer_with_products(
    session_factory: async_sessionmaker[AsyncSession],
    specs: list[dict[str, object]],
) -> tuple[int, int, list[int]]:
    async with session_factory() as session:
        buyer = User(username=f"sales_buyer_{uuid4().hex[:10]}", password_hash="x", role="BUYER")
        session.add(buyer)
        await session.flush()
        address = Address(
            user_id=buyer.id,
            receiver_name="张三",
            phone="13800001234",
            province="山东省",
            city="青岛市",
            detail="香港中路 88 号",
            is_default=True,
        )
        products: list[Product] = []
        for index, spec in enumerate(specs):
            product = Product(
                shop_number=10001,
                title=str(spec.get("title", f"销量商品 {index}")),
                description="desc",
                price=Decimal(str(spec.get("price", "100.00"))),
                stock=int(spec.get("stock", 20)),  # type: ignore[arg-type]
                status=1,
                category=str(spec.get("category", "ACCESSORIES")),
                sales_count=int(spec.get("sales_count", 0)),  # type: ignore[arg-type]
            )
            products.append(product)
            session.add(product)
        session.add(address)
        await session.flush()
        for product, spec in zip(products, specs, strict=True):
            session.add(
                CartItem(
                    user_id=buyer.id,
                    product_id=product.id,
                    shop_number=10001,
                    quantity=int(spec.get("quantity", 1)),  # type: ignore[arg-type]
                )
            )
        await session.commit()
        return buyer.id, address.id, [product.id for product in products]


async def _create_sales_order(
    service: OrderService,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    buyer_id: int,
    address_id: int,
    key: str,
) -> OrderResponse:
    async with session_factory() as session:
        return await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key=key,
            req=OrderCreateRequest(shop_number="10001", address_id=str(address_id)),
        )


async def _sales_counts(
    session_factory: async_sessionmaker[AsyncSession], product_ids: list[int]
) -> list[int]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Product).where(Product.id.in_(product_ids)).order_by(Product.id.asc())
            )
        ).all()
        by_id = {product.id: product.sales_count for product in rows}
        return [by_id[product_id] for product_id in product_ids]


async def _set_sales_counts(
    session_factory: async_sessionmaker[AsyncSession], updates: dict[int, int]
) -> None:
    async with session_factory() as session:
        for product_id, sales_count in updates.items():
            product = await session.get(Product, product_id)
            assert product is not None
            product.sales_count = sales_count
        await session.commit()


async def test_pay_order_adds_item_quantities_and_rejects_double_payment(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_ids = await _seed_buyer_with_products(
        session_factory,
        [
            {"title": "销量累加 A", "sales_count": 5, "quantity": 2},
            {"title": "销量累加 B", "sales_count": 0, "quantity": 3},
        ],
    )
    service = _sales_service(CouponStub(), test_settings)
    order = await _create_sales_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="sales-pay-order-001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        paid = await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    assert paid.status == "PAID"
    assert await _sales_counts(session_factory, product_ids) == [7, 3]
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    assert await _sales_counts(session_factory, product_ids) == [7, 3]


async def test_payment_callback_success_adds_sales_once_and_replay_is_idempotent(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_ids = await _seed_buyer_with_products(
        session_factory, [{"title": "回调销量商品", "sales_count": 2, "quantity": 2}]
    )
    service = _sales_service(CouponStub(), test_settings)
    order = await _create_sales_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="sales-callback-001",
    )
    async with session_factory() as session:
        payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    callback = PaymentCallbackRequest(callback_id=f"cb-{uuid4().hex}", outcome="SUCCESS")
    async with session_factory() as session:
        settled = await service.handle_payment_callback(
            session, user_id=buyer_id, payment_id=int(payment.payment_id), req=callback
        )
    assert settled.payment.status == "SUCCESS"
    assert settled.order.status == "PAID"
    assert settled.idempotent_replay is False
    assert await _sales_counts(session_factory, product_ids) == [4]
    async with session_factory() as session:
        replay = await service.handle_payment_callback(
            session, user_id=buyer_id, payment_id=int(payment.payment_id), req=callback
        )
    assert replay.idempotent_replay is True
    assert await _sales_counts(session_factory, product_ids) == [4]


async def test_cancel_paid_order_decrements_sales_and_clamps_at_zero(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_ids = await _seed_buyer_with_products(
        session_factory,
        [
            {"title": "取消销量钳位", "sales_count": 0, "quantity": 3},
            {"title": "取消销量正常扣减", "sales_count": 2, "quantity": 2},
        ],
    )
    service = _sales_service(CouponStub(), test_settings)
    order = await _create_sales_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="sales-cancel-paid-001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    assert await _sales_counts(session_factory, product_ids) == [3, 4]
    await _set_sales_counts(session_factory, {product_ids[0]: 1})
    async with session_factory() as session:
        cancelled = await service.cancel_order(session, user_id=buyer_id, order_id=order_id)
    assert cancelled.status == "CANCELLED"
    assert await _sales_counts(session_factory, product_ids) == [0, 2]
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.cancel_order(session, user_id=buyer_id, order_id=order_id)
    assert await _sales_counts(session_factory, product_ids) == [0, 2]


async def test_refund_approval_decrements_sales_and_clamps_at_zero(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_ids = await _seed_buyer_with_products(
        session_factory,
        [
            {"title": "退款销量正常扣减", "sales_count": 5, "quantity": 2},
            {"title": "退款销量钳位", "sales_count": 0, "quantity": 3},
        ],
    )
    service = _sales_service(CouponStub(), test_settings)
    order = await _create_sales_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="sales-refund-approve-001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    assert await _sales_counts(session_factory, product_ids) == [7, 3]
    await _set_sales_counts(session_factory, {product_ids[1]: 1})
    async with session_factory() as session:
        refund = await service.request_refund(
            session,
            user_id=buyer_id,
            order_id=order_id,
            req=RefundCreateRequest(reason="销量扣减退款测试"),
        )
    assert refund.status == "PENDING"
    assert await _sales_counts(session_factory, product_ids) == [7, 1]
    async with session_factory() as session:
        approved = await service.decide_refund(
            session,
            merchant_shop_number=10001,
            refund_id=int(refund.refund_id),
            req=RefundDecisionRequest(approve=True, merchant_note="同意退款"),
        )
    assert approved.status == "REFUNDED"
    assert await _sales_counts(session_factory, product_ids) == [5, 0]
    async with session_factory() as session:
        stored_refund = await session.get(Refund, int(refund.refund_id))
        stored_order = await session.get(Order, order_id)
        assert stored_refund is not None
        assert stored_order is not None
        assert stored_order.status == "REFUNDED"
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.decide_refund(
                session,
                merchant_shop_number=10001,
                refund_id=int(refund.refund_id),
                req=RefundDecisionRequest(approve=True, merchant_note="重复审批"),
            )
    assert await _sales_counts(session_factory, product_ids) == [5, 0]


def test_catalog_web_markup_and_script_hygiene() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        'id="catalog-category-nav"',
        'id="catalog-toolbar"',
        'id="catalog-min-price"',
        'id="catalog-max-price"',
        'id="catalog-in-stock-toggle"',
        'id="catalog-shop-filter"',
        'id="catalog-reset-btn"',
        'id="catalog-pagination-summary"',
        'id="catalog-pager"',
        'role="navigation" aria-label="商品分页"',
        'id="catalog-prev-btn"',
        'id="catalog-page-numbers"',
        'id="catalog-next-btn"',
        'id="catalog-page-size"',
        '<option value="8" selected>8 件</option>',
        '<option value="12">12 件</option>',
        '<option value="16">16 件</option>',
        'id="product-detail-spec-category"',
        'id="product-detail-spec-sales"',
        'id="product-category"',
        "/api/v1/catalog/products",
        "state.catalogRequestSeq",
        "键鼠外设",
        "显示设备",
        "音频耳机",
        "充电配件",
        "桌面配件",
        "销量优先",
        "价格升序",
        "价格降序",
        "仅看有货",
        "重置筛选",
        "已售 ",
        "state.products = items;",
        "const CATALOG_PAGE_SIZE_OPTIONS = [8, 12, 16];",
        "function buildCatalogPageEntries(currentPage, totalPages) {",
        "if (totalPages <= 7) {",
        'entries.push("ellipsis");',
        'button.setAttribute("aria-current", "page");',
        'anchor.scrollIntoView({ behavior: "smooth", block: "start" });',
        'url.searchParams.set("page", String(normalizedPage));',
        'url.searchParams.delete("page");',
    ):
        assert marker in html
    assert 'id="catalog-load-more-btn"' not in html
    assert "loadMoreCatalog" not in html
    assert "renderCatalogLoadMore" not in html

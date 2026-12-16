"""Phase 3: HTTP route smoke tests for new endpoints and removed 501 stubs."""

from datetime import timedelta
from decimal import Decimal

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import UserRole, create_access_token
from app.core.snowflake import SnowflakeGenerator
from app.models import CouponOutbox, Order, OrderItem, Product, Refund, User
from app.models.base import now_mysql_naive
from app.services.auth_service import AuthService
from app.services.background_tasks import BackgroundSweepers
from app.services.catalog_service import CatalogService
from app.services.order_service import OrderService
from tests.unit.coupon_stub import CouponStub


def _build_app(
    session_factory: async_sessionmaker[AsyncSession],
    engine: AsyncEngine,
    settings: Settings,
    stub: CouponStub | None = None,
) -> FastAPI:
    stub = stub or CouponStub()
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


async def test_order_refund_and_outbox_routes_return_seeded_rows(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    async with session_factory() as session:
        buyer = User(username="route_buyer", password_hash="x", role="BUYER")
        session.add(buyer)
        await session.flush()
        order = Order(
            id=SnowflakeGenerator().next_id(),
            user_id=buyer.id,
            shop_number=10001,
            idempotency_key="route-idem-1",
            status="PAID",
            original_amount=Decimal("200.00"),
            discount_amount=Decimal("0.00"),
            payable_amount=Decimal("200.00"),
            shipping_snapshot={"receiver_name": "张三"},
            expires_at=now_mysql_naive() + timedelta(minutes=15),
        )
        session.add(order)
        await session.flush()
        session.add(
            OrderItem(
                order_id=order.id,
                product_id=1,
                title_snapshot="演示商品",
                unit_price_snapshot=Decimal("200.00"),
                quantity=1,
                subtotal=Decimal("200.00"),
            )
        )
        refund = Refund(
            order_id=order.id,
            user_id=buyer.id,
            shop_number=10001,
            refund_amount=Decimal("200.00"),
            reason="测试退款",
            status="PENDING",
        )
        session.add(refund)
        session.add(
            CouponOutbox(
                order_id=order.id,
                user_id=buyer.id,
                coupon_id=5001,
                action="REDEEM",
                status="PENDING",
            )
        )
        await session.commit()
        buyer_id = buyer.id
        order_id = order.id
        refund_id = refund.id

    settings = test_settings
    app = _build_app(session_factory, sqlite_engine, settings)
    buyer_token = create_access_token(
        user_id=buyer_id,
        username="route_buyer",
        role=UserRole.BUYER,
        shop_number=None,
        settings=settings,
    )
    merchant_token = create_access_token(
        user_id=9001,
        username="route_merchant",
        role=UserRole.MERCHANT,
        shop_number=10001,
        settings=settings,
    )
    other_merchant_token = create_access_token(
        user_id=9002,
        username="route_other_merchant",
        role=UserRole.MERCHANT,
        shop_number=20002,
        settings=settings,
    )
    admin_token = create_access_token(
        user_id=9003,
        username="route_admin",
        role=UserRole.ADMIN,
        shop_number=None,
        settings=settings,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        orders_response = await client.get(
            "/api/v1/orders", headers={"Authorization": f"Bearer {buyer_token}"}
        )
        assert orders_response.status_code == 200
        orders_body = orders_response.json()
        assert [item["order_id"] for item in orders_body] == [str(order_id)]
        assert orders_body[0]["items"][0]["title_snapshot"] == "演示商品"

        refunds_response = await client.get(
            "/api/v1/merchant/refunds",
            headers={"Authorization": f"Bearer {merchant_token}"},
        )
        assert refunds_response.status_code == 200
        assert [item["refund_id"] for item in refunds_response.json()] == [str(refund_id)]

        other_response = await client.get(
            "/api/v1/merchant/refunds",
            headers={"Authorization": f"Bearer {other_merchant_token}"},
        )
        assert other_response.status_code == 200
        assert other_response.json() == []

        forbidden_response = await client.get(
            "/api/v1/merchant/refunds",
            headers={"Authorization": f"Bearer {buyer_token}"},
        )
        assert forbidden_response.status_code == 403

        outbox_response = await client.get(
            "/api/v1/ops/outbox", headers={"Authorization": f"Bearer {admin_token}"}
        )
        assert outbox_response.status_code == 200
        outbox_body = outbox_response.json()
        assert len(outbox_body) == 1
        assert outbox_body[0]["order_id"] == str(order_id)

        payload = {"username": "route_dup_user", "password": "secret123"}
        first = await client.post("/api/v1/auth/register", json=payload)
        second = await client.post("/api/v1/auth/register", json=payload)
        assert first.status_code == 201
        assert second.status_code == 409


def test_router_exposes_new_query_routes() -> None:
    paths = {route.path for route in router.routes}
    assert "/api/v1/orders" in paths
    assert "/api/v1/merchant/refunds" in paths
    assert "/api/v1/ops/outbox" in paths
    assert "/api/v1/config/public" in paths


async def test_merchant_products_route_includes_inactive_own_products(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    async with session_factory() as session:
        session.add_all(
            [
                Product(
                    shop_number=10001,
                    title="上架商品",
                    description="",
                    price=Decimal("10.00"),
                    stock=1,
                    status=1,
                ),
                Product(
                    shop_number=10001,
                    title="下架商品",
                    description="",
                    price=Decimal("5.00"),
                    stock=0,
                    status=0,
                ),
                Product(
                    shop_number=20002,
                    title="别人家商品",
                    description="",
                    price=Decimal("8.00"),
                    stock=2,
                    status=1,
                ),
            ]
        )
        await session.commit()
    app = _build_app(session_factory, sqlite_engine, test_settings)
    merchant_token = create_access_token(
        user_id=9001,
        username="route_merchant",
        role=UserRole.MERCHANT,
        shop_number=10001,
        settings=test_settings,
    )
    buyer_token = create_access_token(
        user_id=9002,
        username="route_buyer_two",
        role=UserRole.BUYER,
        shop_number=None,
        settings=test_settings,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/v1/merchant/products",
            headers={"Authorization": f"Bearer {merchant_token}"},
        )
        assert response.status_code == 200
        assert {item["title"] for item in response.json()} == {"上架商品", "下架商品"}
        forbidden = await client.get(
            "/api/v1/merchant/products",
            headers={"Authorization": f"Bearer {buyer_token}"},
        )
        assert forbidden.status_code == 403


async def test_public_product_detail_returns_active_and_404_for_inactive_or_missing(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    async with session_factory() as session:
        active = Product(
            shop_number=10001,
            title="详情页商品",
            description="可用于详情页展示",
            price=Decimal("39.90"),
            stock=7,
            status=1,
        )
        inactive = Product(
            shop_number=10001,
            title="已下架商品",
            description="",
            price=Decimal("19.90"),
            stock=0,
            status=0,
        )
        session.add_all([active, inactive])
        await session.flush()
        active_id = active.id
        inactive_id = inactive.id
        await session.commit()

    app = _build_app(session_factory, sqlite_engine, test_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        active_response = await client.get(f"/api/v1/products/{active_id}")
        assert active_response.status_code == 200
        body = active_response.json()
        assert body["id"] == str(active_id)
        assert body["shop_number"] == "10001"
        assert body["title"] == "详情页商品"
        assert body["description"] == "可用于详情页展示"
        assert body["stock"] == 7
        assert body["status"] == 1

        for product_id in (inactive_id, 999_999):
            missing_response = await client.get(f"/api/v1/products/{product_id}")
            assert missing_response.status_code == 404


async def test_ops_status_reports_health_and_degradation_counters(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    async with session_factory() as session:
        buyer = User(username="ops_buyer", password_hash="x", role="BUYER")
        session.add(buyer)
        await session.flush()
        order = Order(
            id=SnowflakeGenerator().next_id(),
            user_id=buyer.id,
            shop_number=10001,
            idempotency_key="ops-idem-1",
            status="CREATED",
            original_amount=Decimal("100.00"),
            discount_amount=Decimal("0.00"),
            payable_amount=Decimal("100.00"),
            coupon_degraded=True,
            shipping_snapshot={"receiver_name": "张三"},
            expires_at=now_mysql_naive() + timedelta(minutes=15),
        )
        session.add(order)
        await session.flush()
        base_order_id = order.id
        session.add_all(
            [
                CouponOutbox(
                    order_id=base_order_id,
                    user_id=buyer.id,
                    coupon_id=5001,
                    action="REDEEM",
                    status="PENDING",
                ),
                CouponOutbox(
                    order_id=base_order_id + 1,
                    user_id=buyer.id,
                    coupon_id=5002,
                    action="REDEEM",
                    status="DONE",
                ),
                CouponOutbox(
                    order_id=base_order_id + 2,
                    user_id=buyer.id,
                    coupon_id=5003,
                    action="RELEASE",
                    status="DEAD",
                ),
            ]
        )
        await session.commit()
    stub = CouponStub()
    app = _build_app(session_factory, sqlite_engine, test_settings, stub)
    admin_token = create_access_token(
        user_id=9003,
        username="route_admin",
        role=UserRole.ADMIN,
        shop_number=None,
        settings=test_settings,
    )
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/ops/status", headers=admin_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["coupon_hub_available"] is True
        assert body["coupon_service_available"] is True
        assert body["degraded_orders"] == 1
        assert body["outbox_counts"] == {"PENDING": 1, "DONE": 1, "DEAD": 1}
        assert body["coupon_public_url"] == "http://127.0.0.1:8001"

        stub.fail_paths.add("/health")
        degraded = await client.get("/api/v1/ops/status", headers=admin_headers)
        assert degraded.status_code == 200
        assert degraded.json()["coupon_hub_available"] is False
        assert degraded.json()["degraded_orders"] == 1


async def test_ops_status_exposes_configured_coupon_public_url(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    settings = test_settings.model_copy(
        update={"coupon_public_url": "https://coupon.thejobpolicy.dev"}
    )
    app = _build_app(session_factory, sqlite_engine, settings)
    admin_token = create_access_token(
        user_id=9003,
        username="route_admin",
        role=UserRole.ADMIN,
        shop_number=None,
        settings=settings,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/v1/ops/status",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["coupon_public_url"] == "https://coupon.thejobpolicy.dev"
        for legacy_field in (
            "coupon_hub_available",
            "coupon_service_available",
            "degraded_orders",
            "outbox_counts",
        ):
            assert legacy_field in body


async def test_public_config_and_admin_only_ops_routes(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    settings = test_settings.model_copy(
        update={"coupon_public_url": "https://coupon.thejobpolicy.dev"}
    )
    app = _build_app(session_factory, sqlite_engine, settings)
    buyer_token = create_access_token(
        user_id=9001,
        username="ops_rbac_buyer",
        role=UserRole.BUYER,
        shop_number=None,
        settings=settings,
    )
    merchant_token = create_access_token(
        user_id=9002,
        username="ops_rbac_merchant",
        role=UserRole.MERCHANT,
        shop_number=10001,
        settings=settings,
    )
    admin_token = create_access_token(
        user_id=9003,
        username="ops_rbac_admin",
        role=UserRole.ADMIN,
        shop_number=None,
        settings=settings,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        public_config = await client.get("/api/v1/config/public")
        assert public_config.status_code == 200
        assert public_config.json() == {"coupon_public_url": "https://coupon.thejobpolicy.dev"}

        admin_register = await client.post(
            "/api/v1/auth/register",
            json={"username": "admin_candidate", "password": "secret123", "role": "ADMIN"},
        )
        assert admin_register.status_code == 422

        ops_routes = (
            ("GET", "/api/v1/ops/status"),
            ("GET", "/api/v1/ops/outbox"),
            ("POST", "/api/v1/ops/sweep-now"),
        )
        for method, path in ops_routes:
            anonymous = await client.request(method, path)
            assert anonymous.status_code == 401, path
            for token in (buyer_token, merchant_token):
                denied = await client.request(
                    method, path, headers={"Authorization": f"Bearer {token}"}
                )
                assert denied.status_code == 403, path
            allowed = await client.request(
                method, path, headers={"Authorization": f"Bearer {admin_token}"}
            )
            assert allowed.status_code == 200, path

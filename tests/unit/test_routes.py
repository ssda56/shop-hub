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
from app.models import CouponOutbox, Order, OrderItem, Refund, User
from app.models.base import now_mysql_naive
from app.services.auth_service import AuthService
from app.services.background_tasks import BackgroundSweepers
from app.services.order_service import OrderService
from tests.unit.coupon_stub import CouponStub


def _build_app(
    session_factory: async_sessionmaker[AsyncSession],
    engine: AsyncEngine,
    settings: Settings,
) -> FastAPI:
    stub = CouponStub()
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.auth_service = AuthService(settings)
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

        outbox_response = await client.get("/api/v1/ops/outbox")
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

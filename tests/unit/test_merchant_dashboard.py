"""Offline regression tests for the tenant-isolated merchant dashboard."""

import importlib
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.security import UserRole, create_access_token
from app.core.snowflake import SnowflakeGenerator
from app.models import Order, OrderItem, Product, Refund, User
from app.services.order_service import OrderService
from tests.unit.coupon_stub import CouponStub

REPO_ROOT = Path(__file__).resolve().parents[2]
order_service_module = importlib.import_module("app.services.order_service")
FIXED_NOW = datetime(2026, 8, 15, 12, 30, 45, 123456)
TODAY_START = FIXED_NOW.replace(hour=0, minute=0, second=0, microsecond=0)
TOMORROW_START = TODAY_START + timedelta(days=1)

DASHBOARD_USERS = {
    "merchant_10001": (9101, UserRole.MERCHANT, 10001),
    "merchant_10002": (9102, UserRole.MERCHANT, 10002),
    "merchant_10003": (9103, UserRole.MERCHANT, 10003),
    "buyer": (9201, UserRole.BUYER, None),
    "admin": (9202, UserRole.ADMIN, None),
}


@pytest.fixture(autouse=True)
def _freeze_dashboard_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the service clock so day boundaries and server_time are deterministic."""
    monkeypatch.setattr(order_service_module, "now_mysql_naive", lambda: FIXED_NOW)


async def _seed_users(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with session_factory() as session:
        for role_key, (user_id, role, shop_number) in DASHBOARD_USERS.items():
            session.add(
                User(
                    id=user_id,
                    username=role_key,
                    password_hash="x",
                    role=role.value,
                    shop_number=shop_number,
                )
            )
        await session.commit()
    return {key: value[0] for key, value in DASHBOARD_USERS.items()}


def _auth_headers(settings: Settings, key: str) -> dict[str, str]:
    user_id, role, shop_number = DASHBOARD_USERS[key]
    token = create_access_token(
        user_id=user_id,
        username=key,
        role=role,
        shop_number=shop_number,
        settings=settings,
    )
    return {"Authorization": "Bearer " + token}


def _build_app(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.order_service = OrderService(
        CouponStub().make_client(), SnowflakeGenerator(), settings
    )

    async def override_session() -> AsyncSession:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    return app


def _order(
    order_id: int,
    *,
    shop_number: int = 10001,
    user_id: int = 9201,
    status: str = "PAID",
    amount: str = "100.00",
    paid_at: datetime | None = TODAY_START,
) -> Order:
    value = Decimal(amount)
    return Order(
        id=order_id,
        user_id=user_id,
        shop_number=shop_number,
        idempotency_key=f"dashboard-{shop_number}-{order_id}",
        status=status,
        original_amount=value,
        discount_amount=Decimal("0.00"),
        payable_amount=value,
        shipping_snapshot={"receiver_name": "演示买家"},
        expires_at=FIXED_NOW + timedelta(minutes=15),
        paid_at=paid_at,
    )


def _product(
    product_id: int,
    *,
    stock: int,
    title: str,
    status: int = 1,
    shop_number: int = 10001,
) -> Product:
    return Product(
        id=product_id,
        shop_number=shop_number,
        title=title,
        description="dashboard test product",
        price=Decimal("50.00"),
        stock=stock,
        status=status,
        category="ACCESSORIES",
        sales_count=5,
    )


def _item(order_id: int, product_id: int, *, quantity: int, unit_price: str = "50.00") -> OrderItem:
    price = Decimal(unit_price)
    return OrderItem(
        order_id=order_id,
        product_id=product_id,
        title_snapshot=f"商品 #{product_id}",
        unit_price_snapshot=price,
        quantity=quantity,
        subtotal=price * quantity,
    )


def _refund(
    order_id: int,
    *,
    shop_number: int = 10001,
    user_id: int = 9201,
    amount: str = "50.00",
    status: str = "PENDING",
) -> Refund:
    return Refund(
        order_id=order_id,
        user_id=user_id,
        shop_number=shop_number,
        refund_amount=Decimal(amount),
        reason="dashboard test refund",
        status=status,
    )


async def test_dashboard_requires_merchant_role(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _seed_users(session_factory)
    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        anonymous = await client.get("/api/v1/merchant/dashboard")
        assert anonymous.status_code == 401
        for key in ("buyer", "admin"):
            denied = await client.get(
                "/api/v1/merchant/dashboard", headers=_auth_headers(test_settings, key)
            )
            assert denied.status_code == 403


async def test_empty_shop_returns_zero_gmv_and_counts(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _seed_users(session_factory)
    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/v1/merchant/dashboard",
            headers=_auth_headers(test_settings, "merchant_10003"),
        )
    assert response.status_code == 200
    body = response.json()
    assert body["shop_number"] == "10003"
    assert body["today_gmv"] == "0.00"
    assert body["today_paid_order_count"] == 0
    assert body["pending_shipment_count"] == 0
    assert body["pending_refund_count"] == 0
    assert body["low_stock_threshold"] == 10
    assert body["low_stock_count"] == 0
    assert body["out_of_stock_count"] == 0
    assert body["low_stock_products"] == []
    assert body["server_time"] == "2026-08-15T12:30:45.123456"


async def test_dashboard_is_strictly_isolated_by_authenticated_shop(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _seed_users(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                _product(101, stock=0, title="店一售罄"),
                _product(102, stock=5, title="店一低库存"),
                _product(103, stock=15, title="店一健康"),
                _product(201, stock=0, title="店二零库存甲", shop_number=10002),
                _product(202, stock=0, title="店二零库存乙", shop_number=10002),
                _product(203, stock=1, title="店二低库存", shop_number=10002),
                _product(204, stock=5, title="店二预警", shop_number=10002),
                _product(205, stock=15, title="店二健康", shop_number=10002),
                _order(1001, amount="100.00"),
                _order(1002, status="REFUND_REQUESTED", amount="50.00"),
                _order(2001, shop_number=10002, status="PAID", amount="9999.99"),
                _order(2002, shop_number=10002, status="PAID", amount="777.77"),
                _order(2003, shop_number=10002, status="REFUND_REQUESTED", amount="1000.00"),
                _refund(1002, amount="50.00"),
                _refund(2003, shop_number=10002, amount="1000.00"),
            ]
        )
        await session.commit()

    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        own_response = await client.get(
            "/api/v1/merchant/dashboard",
            headers=_auth_headers(test_settings, "merchant_10001"),
        )
        forged_response = await client.get(
            "/api/v1/merchant/dashboard",
            params={"shop_number": "10002"},
            headers=_auth_headers(test_settings, "merchant_10001"),
        )
        other_response = await client.get(
            "/api/v1/merchant/dashboard",
            headers=_auth_headers(test_settings, "merchant_10002"),
        )

    assert own_response.status_code == forged_response.status_code == 200
    own = own_response.json()
    assert own_response.json() == forged_response.json()
    assert own["shop_number"] == "10001"
    assert own["today_gmv"] == "150.00"
    assert own["today_paid_order_count"] == 2
    assert own["pending_shipment_count"] == 1
    assert own["pending_refund_count"] == 1
    assert own["low_stock_count"] == 2
    assert own["out_of_stock_count"] == 1
    assert own["low_stock_products"] == [
        {"id": "101", "title": "店一售罄", "stock": 0},
        {"id": "102", "title": "店一低库存", "stock": 5},
    ]

    other = other_response.json()
    assert other["shop_number"] == "10002"
    assert other["today_gmv"] == "11777.76"
    assert other["today_paid_order_count"] == 3
    assert other["pending_shipment_count"] == 2
    assert other["pending_refund_count"] == 1
    assert other["low_stock_count"] == 4
    assert other["out_of_stock_count"] == 2
    assert other["low_stock_products"] == [
        {"id": "201", "title": "店二零库存甲", "stock": 0},
        {"id": "202", "title": "店二零库存乙", "stock": 0},
        {"id": "203", "title": "店二低库存", "stock": 1},
        {"id": "204", "title": "店二预警", "stock": 5},
    ]


async def test_today_gmv_uses_paid_time_window_and_exact_status_set(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _seed_users(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                # Included: the four documented statuses plus the workflow's persisted
                # REFUND_REQUESTED state, all paid inside today's half-open window.
                _order(4001, status="PAID", amount="100.10", paid_at=TODAY_START),
                _order(4002, status="SHIPPED", amount="200.20", paid_at=FIXED_NOW),
                _order(
                    4003,
                    status="COMPLETED",
                    amount="300.30",
                    paid_at=TODAY_START + timedelta(hours=1),
                ),
                _order(
                    4004,
                    status="REFUNDING",
                    amount="400.40",
                    paid_at=TODAY_START + timedelta(hours=2),
                ),
                _order(
                    4005,
                    status="REFUND_REQUESTED",
                    amount="50.50",
                    paid_at=FIXED_NOW - timedelta(hours=1),
                ),
                # Excluded statuses even when paid_at falls in today's window.
                _order(4010, status="CREATED", amount="999.00", paid_at=FIXED_NOW),
                _order(4011, status="CLOSED", amount="888.00", paid_at=FIXED_NOW),
                _order(4012, status="TIMEOUT_CLOSED", amount="777.00", paid_at=FIXED_NOW),
                _order(4013, status="CANCELLED", amount="666.00", paid_at=FIXED_NOW),
                _order(4014, status="REFUNDED", amount="555.00", paid_at=FIXED_NOW),
                # Excluded payment timestamps: just before today, exactly tomorrow, and absent.
                _order(
                    4015, status="PAID", amount="444.00", paid_at=TODAY_START - timedelta(seconds=1)
                ),
                _order(4016, status="SHIPPED", amount="333.00", paid_at=TOMORROW_START),
                _order(4017, status="PAID", amount="222.00", paid_at=None),
                _order(
                    4018,
                    status="COMPLETED",
                    amount="111.00",
                    paid_at=TODAY_START - timedelta(days=1),
                ),
                _order(
                    4019,
                    status="REFUNDING",
                    amount="123.45",
                    paid_at=TOMORROW_START + timedelta(days=1),
                ),
                # Another tenant's today-paid order must not leak into this aggregate.
                _order(4020, shop_number=10002, status="PAID", amount="5000.00", paid_at=FIXED_NOW),
            ]
        )
        await session.commit()

    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/v1/merchant/dashboard",
            headers=_auth_headers(test_settings, "merchant_10001"),
        )
    assert response.status_code == 200
    body = response.json()
    assert body["today_gmv"] == "1051.50"
    assert body["today_paid_order_count"] == 5
    # Pending shipment counts every PAID order regardless of payment day, including null paid_at.
    assert body["pending_shipment_count"] == 3


async def test_low_stock_alerts_only_cover_active_products_and_custom_threshold(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _seed_users(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                _product(101, stock=0, title="在售零库存"),
                _product(102, stock=3, title="在售三件"),
                _product(103, stock=5, title="在售五件甲"),
                _product(104, stock=5, title="在售五件乙"),
                _product(105, stock=8, title="在售八件"),
                _product(106, stock=10, title="在售十件"),
                _product(107, stock=12, title="在售十二件"),
                _product(108, stock=50, title="在售五十件"),
                _product(109, stock=0, title="下架零库存", status=0),
                _product(110, stock=5, title="下架五库存", status=0),
                _product(201, stock=0, title="其他店零库存", shop_number=10002),
                _product(202, stock=1, title="其他店低库存", shop_number=10002),
            ]
        )
        await session.commit()

    app = _build_app(session_factory, test_settings)
    headers = _auth_headers(test_settings, "merchant_10001")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        default_response = await client.get("/api/v1/merchant/dashboard", headers=headers)
        custom_response = await client.get(
            "/api/v1/merchant/dashboard",
            params={"low_stock_threshold": 3},
            headers=headers,
        )
        invalid_responses = [
            await client.get(
                "/api/v1/merchant/dashboard",
                params={"low_stock_threshold": value},
                headers=headers,
            )
            for value in (0, 101, "abc")
        ]

    assert default_response.status_code == 200
    default = default_response.json()
    assert default["low_stock_threshold"] == 10
    assert default["low_stock_count"] == 6
    assert default["out_of_stock_count"] == 1
    assert default["low_stock_products"] == [
        {"id": "101", "title": "在售零库存", "stock": 0},
        {"id": "102", "title": "在售三件", "stock": 3},
        {"id": "103", "title": "在售五件甲", "stock": 5},
        {"id": "104", "title": "在售五件乙", "stock": 5},
        {"id": "105", "title": "在售八件", "stock": 8},
    ]

    assert custom_response.status_code == 200
    custom = custom_response.json()
    assert custom["low_stock_threshold"] == 3
    assert custom["low_stock_count"] == 2
    assert custom["out_of_stock_count"] == 1
    assert custom["low_stock_products"] == [
        {"id": "101", "title": "在售零库存", "stock": 0},
        {"id": "102", "title": "在售三件", "stock": 3},
    ]
    assert all(response.status_code == 422 for response in invalid_responses)


async def test_pending_counts_and_gmv_follow_ship_refund_and_cancel_workflows(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _seed_users(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                _product(301, stock=10, title="发货退款商品"),
                _product(302, stock=10, title="取消订单商品"),
                _order(
                    5001, status="PAID", amount="100.00", paid_at=FIXED_NOW - timedelta(hours=1)
                ),
                _order(
                    5002,
                    status="REFUND_REQUESTED",
                    amount="60.00",
                    paid_at=FIXED_NOW - timedelta(hours=2),
                ),
                _order(
                    5003,
                    status="REFUND_REQUESTED",
                    amount="40.00",
                    paid_at=FIXED_NOW - timedelta(minutes=30),
                ),
                _order(
                    5004, status="PAID", amount="30.00", paid_at=FIXED_NOW - timedelta(minutes=10)
                ),
                _item(5001, 301, quantity=2),
                _item(5002, 301, quantity=1),
                _item(5003, 302, quantity=1),
                _item(5004, 302, quantity=1),
            ]
        )
        approve_refund = _refund(5002, amount="60.00")
        reject_refund = _refund(5003, amount="40.00")
        session.add_all([approve_refund, reject_refund])
        await session.flush()
        approve_refund_id = approve_refund.id
        reject_refund_id = reject_refund.id
        await session.commit()

    app = _build_app(session_factory, test_settings)
    merchant_headers = _auth_headers(test_settings, "merchant_10001")
    buyer_headers = _auth_headers(test_settings, "buyer")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def dashboard() -> dict[str, object]:
            response = await client.get("/api/v1/merchant/dashboard", headers=merchant_headers)
            assert response.status_code == 200
            return response.json()

        initial = await dashboard()
        assert initial["today_gmv"] == "230.00"
        assert initial["today_paid_order_count"] == 4
        assert initial["pending_shipment_count"] == 2
        assert initial["pending_refund_count"] == 2

        shipped = await client.post(
            "/api/v1/merchant/orders/5001/ship",
            json={"shipping_carrier": "顺丰速运", "tracking_no": "SF-DASH-001"},
            headers=merchant_headers,
        )
        assert shipped.status_code == 200
        assert shipped.json()["status"] == "SHIPPED"
        after_ship = await dashboard()
        assert after_ship["today_gmv"] == "230.00"
        assert after_ship["today_paid_order_count"] == 4
        assert after_ship["pending_shipment_count"] == 1
        assert after_ship["pending_refund_count"] == 2

        approved = await client.post(
            f"/api/v1/merchant/refunds/{approve_refund_id}/decide",
            json={"approve": True, "merchant_note": "同意退款"},
            headers=merchant_headers,
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "REFUNDED"
        after_approve = await dashboard()
        assert after_approve["today_gmv"] == "170.00"
        assert after_approve["today_paid_order_count"] == 3
        assert after_approve["pending_shipment_count"] == 1
        assert after_approve["pending_refund_count"] == 1
        async with session_factory() as session:
            assert await session.scalar(select(Product.stock).where(Product.id == 301)) == 11

        rejected = await client.post(
            f"/api/v1/merchant/refunds/{reject_refund_id}/decide",
            json={"approve": False, "merchant_note": "拒绝退款"},
            headers=merchant_headers,
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "REJECTED"
        after_reject = await dashboard()
        assert after_reject["today_gmv"] == "170.00"
        assert after_reject["today_paid_order_count"] == 3
        assert after_reject["pending_shipment_count"] == 2
        assert after_reject["pending_refund_count"] == 0

        cancelled = await client.post("/api/v1/orders/5004/cancel", headers=buyer_headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "CANCELLED"
        after_cancel = await dashboard()
        assert after_cancel["today_gmv"] == "140.00"
        assert after_cancel["today_paid_order_count"] == 2
        assert after_cancel["pending_shipment_count"] == 1
        assert after_cancel["pending_refund_count"] == 0

        async with session_factory() as session:
            assert await session.scalar(select(Product.stock).where(Product.id == 301)) == 11
            assert await session.scalar(select(Product.stock).where(Product.id == 302)) == 11
            order_statuses = dict(
                (
                    await session.execute(
                        select(Order.id, Order.status).where(Order.id.in_((5001, 5002, 5003, 5004)))
                    )
                ).all()
            )
        assert order_statuses == {
            5001: "SHIPPED",
            5002: "REFUNDED",
            5003: "PAID",
            5004: "CANCELLED",
        }


def test_merchant_dashboard_web_markup_hygiene() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        'id="merchant-workspace"',
        'id="merchant-dashboard"',
        'id="merchant-dashboard-refresh"',
        'id="merchant-dashboard-shop"',
        'id="merchant-kpi-gmv-card"',
        'id="merchant-kpi-gmv"',
        'id="merchant-kpi-gmv-sub"',
        'id="merchant-kpi-ship-card"',
        'id="merchant-kpi-ship"',
        'id="merchant-kpi-refund-card"',
        'id="merchant-kpi-refund"',
        'id="merchant-kpi-stock-card"',
        'id="merchant-kpi-stock"',
        'id="merchant-kpi-stock-sub"',
        'id="merchant-products-module"',
        'id="merchant-refunds-module"',
        'id="merchant-orders-module"',
        "店铺经营概览",
        "今日销售额（GMV）",
        "今日成交 ",
        "点击查看待发货",
        "点击前往审批",
        "低库存预警",
        "已售罄",
        "低库存",
        "/api/v1/merchant/dashboard",
        "loadMerchantDashboard",
        "merchantDashboardRequestSeq",
    ):
        assert marker in html

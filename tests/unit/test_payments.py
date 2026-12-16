"""Simulated payment cashier: payment creation, callbacks, idempotency, timeout linkage."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import UserRole, create_access_token
from app.core.snowflake import SnowflakeGenerator
from app.models import Address, CartItem, CouponOutbox, Order, PaymentRecord, Product, User
from app.models.base import now_mysql_naive
from app.schemas import (
    OrderCreateRequest,
    OrderResponse,
    PaymentCallbackRequest,
    PaymentCreateRequest,
)
from app.services.auth_service import AuthService
from app.services.background_tasks import BackgroundSweepers
from app.services.catalog_service import CatalogService
from app.services.order_service import OrderConflictError, OrderService
from tests.unit.coupon_stub import CouponStub

REPO_ROOT = Path(__file__).resolve().parents[2]


async def _seed_buyer_with_cart(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    stock: int = 5,
    quantity: int = 1,
    price: str = "200.00",
) -> tuple[int, int, int]:
    async with session_factory() as session:
        buyer = User(username=f"pay_buyer_{uuid4().hex[:10]}", password_hash="x", role="BUYER")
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
        product = Product(
            shop_number=10001,
            title="收银台测试商品",
            description="desc",
            price=Decimal(price),
            stock=stock,
            status=1,
        )
        session.add_all([address, product])
        await session.flush()
        session.add(
            CartItem(
                user_id=buyer.id,
                product_id=product.id,
                shop_number=10001,
                quantity=quantity,
            )
        )
        await session.commit()
        return buyer.id, address.id, product.id


async def _create_extra_buyer(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        buyer = User(username=f"pay_other_{uuid4().hex[:10]}", password_hash="x", role="BUYER")
        session.add(buyer)
        await session.commit()
        return buyer.id


def _order_req(address_id: int, *, coupon_id: str | None = None) -> OrderCreateRequest:
    return OrderCreateRequest(
        shop_number="10001",
        address_id=str(address_id),
        coupon_id=coupon_id,
    )


def _service(stub: CouponStub, settings: Settings) -> OrderService:
    return OrderService(stub.make_client(), SnowflakeGenerator(), settings)


async def _create_order(
    service: OrderService,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    buyer_id: int,
    address_id: int,
    key: str,
    coupon_id: str | None = None,
) -> OrderResponse:
    async with session_factory() as session:
        return await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key=key,
            req=_order_req(address_id, coupon_id=coupon_id),
        )


async def _add_cart_item(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    buyer_id: int,
    product_id: int,
    quantity: int = 1,
) -> None:
    async with session_factory() as session:
        session.add(
            CartItem(
                user_id=buyer_id,
                product_id=product_id,
                shop_number=10001,
                quantity=quantity,
            )
        )
        await session.commit()


async def _expire_order(session_factory: async_sessionmaker[AsyncSession], order_id: int) -> None:
    async with session_factory() as session:
        order = await session.get(Order, order_id)
        assert order is not None
        order.expires_at = now_mysql_naive() - timedelta(minutes=1)
        await session.commit()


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


def test_payment_request_validation_rejects_invalid_channel_and_callback_fields() -> None:
    with pytest.raises(ValidationError):
        PaymentCreateRequest(order_id="1", channel="CARD")
    with pytest.raises(ValidationError):
        PaymentCreateRequest(order_id="0", channel="ALIPAY")
    for channel in ("ALIPAY", "WECHAT", "MOCK_CARD"):
        assert PaymentCreateRequest(order_id="1", channel=channel).channel == channel
    with pytest.raises(ValidationError):
        PaymentCallbackRequest(callback_id="abc", outcome="SUCCESS")
    with pytest.raises(ValidationError):
        PaymentCallbackRequest(callback_id="cb-1234", outcome="UNKNOWN")
    req = PaymentCallbackRequest(callback_id="cb-1234", outcome="FAILED", failure_reason="余额不足")
    assert req.outcome == "FAILED"
    assert req.failure_reason == "余额不足"


async def test_create_payment_closes_old_pending_and_scopes_to_owner(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    other_buyer_id = await _create_extra_buyer(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service, session_factory, buyer_id=buyer_id, address_id=address_id, key="idem-pay-create"
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        first = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    assert first.payment_id.isdigit()
    assert first.order_id == order.order_id
    assert first.user_id == str(buyer_id)
    assert first.channel == "ALIPAY"
    assert first.amount == Decimal("200.00")
    assert first.status == "PENDING"
    assert first.callback_id is None
    assert first.failure_reason is None
    assert first.paid_at is None
    async with session_factory() as session:
        second = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="WECHAT"),
        )
    assert second.payment_id != first.payment_id
    assert second.channel == "WECHAT"
    assert second.status == "PENDING"
    async with session_factory() as session:
        attempts = await service.list_order_payments(session, user_id=buyer_id, order_id=order_id)
        assert [item.payment_id for item in attempts] == [
            second.payment_id,
            first.payment_id,
        ]
        assert [item.status for item in attempts] == ["PENDING", "CLOSED"]
        with pytest.raises(OrderConflictError):
            await service.create_payment(
                session,
                user_id=other_buyer_id,
                req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
            )
        with pytest.raises(OrderConflictError):
            await service.list_order_payments(session, user_id=other_buyer_id, order_id=order_id)


async def test_failed_callback_keeps_created_and_channel_retry_succeeds(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-fail-retry",
        coupon_id="5001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        first = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    failed_req = PaymentCallbackRequest(
        callback_id="cb-fail-0001",
        outcome="FAILED",
        failure_reason="模拟余额不足",
    )
    async with session_factory() as session:
        failed = await service.handle_payment_callback(
            session,
            user_id=buyer_id,
            payment_id=int(first.payment_id),
            req=failed_req,
        )
    assert failed.idempotent_replay is False
    assert failed.payment.status == "FAILED"
    assert failed.payment.callback_id == "cb-fail-0001"
    assert failed.payment.failure_reason == "模拟余额不足"
    assert failed.payment.paid_at is None
    assert failed.order.status == "CREATED"
    async with session_factory() as session:
        replay_failed = await service.handle_payment_callback(
            session,
            user_id=buyer_id,
            payment_id=int(first.payment_id),
            req=failed_req,
        )
    assert replay_failed.idempotent_replay is True
    assert replay_failed.payment.status == "FAILED"
    assert replay_failed.order.status == "CREATED"
    async with session_factory() as session:
        second = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="WECHAT"),
        )
    assert second.status == "PENDING"
    assert second.channel == "WECHAT"
    success_req = PaymentCallbackRequest(callback_id="cb-success-0001", outcome="SUCCESS")
    async with session_factory() as session:
        success = await service.handle_payment_callback(
            session,
            user_id=buyer_id,
            payment_id=int(second.payment_id),
            req=success_req,
        )
    assert success.idempotent_replay is False
    assert success.payment.status == "SUCCESS"
    assert success.payment.callback_id == "cb-success-0001"
    assert success.payment.failure_reason is None
    assert success.payment.paid_at is not None
    assert success.order.status == "PAID"
    assert success.order.paid_at is not None
    assert success.order.payable_amount == Decimal("180.00")
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 4
        stored_payments = (
            await session.scalars(select(PaymentRecord).where(PaymentRecord.order_id == order_id))
        ).all()
        assert {row.status for row in stored_payments} == {"FAILED", "SUCCESS"}
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].order_id == order_id
        assert events[0].coupon_id == 5001
        assert events[0].action == "REDEEM"
        assert events[0].status == "DONE"
    assert stub.paths().count("/api/v1/coupons/redeem") == 1
    async with session_factory() as session:
        replay_success = await service.handle_payment_callback(
            session,
            user_id=buyer_id,
            payment_id=int(second.payment_id),
            req=success_req,
        )
    assert replay_success.idempotent_replay is True
    assert replay_success.payment.status == "SUCCESS"
    assert replay_success.order.status == "PAID"
    async with session_factory() as session:
        different_id = await service.handle_payment_callback(
            session,
            user_id=buyer_id,
            payment_id=int(second.payment_id),
            req=PaymentCallbackRequest(callback_id="cb-success-other", outcome="SUCCESS"),
        )
        outbox_count = await session.scalar(select(func.count()).select_from(CouponOutbox))
    assert different_id.idempotent_replay is True
    assert outbox_count == 1
    assert stub.paths().count("/api/v1/coupons/redeem") == 1


async def test_callback_id_cannot_be_reused_by_another_payment_or_buyer(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    other_buyer_id = await _create_extra_buyer(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    first_order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-shared-first",
    )
    async with session_factory() as session:
        first_payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=first_order.order_id, channel="ALIPAY"),
        )
    async with session_factory() as session:
        await service.handle_payment_callback(
            session,
            user_id=buyer_id,
            payment_id=int(first_payment.payment_id),
            req=PaymentCallbackRequest(
                callback_id="cb-shared-0001", outcome="FAILED", failure_reason="模拟失败"
            ),
        )
    await _add_cart_item(session_factory, buyer_id=buyer_id, product_id=product_id)
    second_order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-shared-second",
    )
    async with session_factory() as session:
        second_payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=second_order.order_id, channel="ALIPAY"),
        )
    async with session_factory() as session:
        with pytest.raises(OrderConflictError, match="callback_id"):
            await service.handle_payment_callback(
                session,
                user_id=buyer_id,
                payment_id=int(second_payment.payment_id),
                req=PaymentCallbackRequest(
                    callback_id="cb-shared-0001", outcome="FAILED", failure_reason="x"
                ),
            )
    async with session_factory() as session:
        with pytest.raises(OrderConflictError):
            await service.handle_payment_callback(
                session,
                user_id=other_buyer_id,
                payment_id=int(second_payment.payment_id),
                req=PaymentCallbackRequest(callback_id="cb-owner-test", outcome="FAILED"),
            )
    async with session_factory() as session:
        stored = await session.get(PaymentRecord, int(second_payment.payment_id))
        assert stored is not None
        assert stored.status == "PENDING"
        second_row = await session.get(Order, int(second_order.order_id))
        assert second_row is not None
        assert second_row.status == "CREATED"


async def test_cancel_created_order_closes_pending_payments(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-cancel",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="MOCK_CARD"),
        )
    async with session_factory() as session:
        cancelled = await service.cancel_order(session, user_id=buyer_id, order_id=order_id)
    assert cancelled.status == "CANCELLED"
    async with session_factory() as session:
        stored_payment = await session.get(PaymentRecord, int(payment.payment_id))
        assert stored_payment is not None
        assert stored_payment.status == "CLOSED"
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5


async def test_get_order_closes_expired_order_stock_coupon_and_pending_payment(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-timeout-get",
        coupon_id="5001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    await _expire_order(session_factory, order_id)
    async with session_factory() as session:
        closed = await service.get_order(session, user_id=buyer_id, order_id=order_id)
    assert closed.status == "TIMEOUT_CLOSED"
    assert closed.closed_at is not None
    assert closed.paid_at is None
    assert closed.server_time is not None
    async with session_factory() as session:
        order_row = await session.get(Order, order_id, populate_existing=True)
        assert order_row is not None
        assert order_row.status == "TIMEOUT_CLOSED"
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5
        stored_payment = await session.get(PaymentRecord, int(payment.payment_id))
        assert stored_payment is not None
        assert stored_payment.status == "CLOSED"
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].order_id == order_id
        assert events[0].coupon_id == 5001
        assert events[0].action == "RELEASE"
        assert events[0].status == "DONE"
    assert stub.paths().count("/api/v1/coupons/release") == 1
    assert stub.paths().count("/api/v1/coupons/redeem") == 0
    async with session_factory() as session:
        again = await service.get_order(session, user_id=buyer_id, order_id=order_id)
        product = await session.get(Product, product_id)
        event_count = await session.scalar(select(func.count()).select_from(CouponOutbox))
    assert again.status == "TIMEOUT_CLOSED"
    assert product is not None
    assert product.stock == 5
    assert event_count == 1


async def test_create_payment_rejects_and_closes_expired_order(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-timeout-create",
        coupon_id="5001",
    )
    order_id = int(order.order_id)
    await _expire_order(session_factory, order_id)
    with pytest.raises(OrderConflictError, match="expired"):
        async with session_factory() as session:
            await service.create_payment(
                session,
                user_id=buyer_id,
                req=PaymentCreateRequest(order_id=order.order_id, channel="MOCK_CARD"),
            )
    async with session_factory() as session:
        order_row = await session.get(Order, order_id, populate_existing=True)
        assert order_row is not None
        assert order_row.status == "TIMEOUT_CLOSED"
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5
        payment_count = await session.scalar(select(func.count()).select_from(PaymentRecord))
        assert payment_count == 0
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].action == "RELEASE"
        assert events[0].status == "DONE"
    assert stub.paths().count("/api/v1/coupons/release") == 1


async def test_expired_success_callback_closes_order_and_payment(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-timeout-callback",
        coupon_id="5001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    await _expire_order(session_factory, order_id)
    with pytest.raises(OrderConflictError, match="expired"):
        async with session_factory() as session:
            await service.handle_payment_callback(
                session,
                user_id=buyer_id,
                payment_id=int(payment.payment_id),
                req=PaymentCallbackRequest(callback_id="cb-expired-0001", outcome="SUCCESS"),
            )
    async with session_factory() as session:
        order_row = await session.get(Order, order_id, populate_existing=True)
        assert order_row is not None
        assert order_row.status == "TIMEOUT_CLOSED"
        assert order_row.paid_at is None
        stored_payment = await session.get(PaymentRecord, int(payment.payment_id))
        assert stored_payment is not None
        assert stored_payment.status == "CLOSED"
        assert stored_payment.callback_id is None
        assert stored_payment.paid_at is None
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].action == "RELEASE"
        assert events[0].status == "DONE"
    assert stub.paths().count("/api/v1/coupons/release") == 1
    assert stub.paths().count("/api/v1/coupons/redeem") == 0


async def test_timeout_sweeper_closes_pending_payment_records(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-timeout-sweeper",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    await _expire_order(session_factory, order_id)
    sweepers = BackgroundSweepers(
        DatabaseManager(test_settings, engine=sqlite_engine),
        stub.make_client(),
        test_settings,
    )
    assert await sweepers.sweep_expired_orders_once() == 1
    async with session_factory() as session:
        order_row = await session.get(Order, order_id, populate_existing=True)
        assert order_row is not None
        assert order_row.status == "TIMEOUT_CLOSED"
        stored_payment = await session.get(PaymentRecord, int(payment.payment_id))
        assert stored_payment is not None
        assert stored_payment.status == "CLOSED"
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5


async def test_parallel_identical_success_callbacks_settle_once_and_replay(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-parallel-success",
        coupon_id="5001",
    )
    order_id = int(order.order_id)
    async with session_factory() as session:
        payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=order.order_id, channel="ALIPAY"),
        )
    req = PaymentCallbackRequest(callback_id="cb-parallel-0001", outcome="SUCCESS")

    async def invoke_once() -> object:
        async with session_factory() as session:
            return await service.handle_payment_callback(
                session,
                user_id=buyer_id,
                payment_id=int(payment.payment_id),
                req=req,
            )

    results = await asyncio.gather(invoke_once(), invoke_once())
    assert sorted(result.idempotent_replay for result in results) == [False, True]
    assert all(result.payment.status == "SUCCESS" for result in results)
    assert all(result.order.status == "PAID" for result in results)
    async with session_factory() as session:
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].order_id == order_id
        assert events[0].action == "REDEEM"
        stored_payment = await session.get(PaymentRecord, int(payment.payment_id))
        assert stored_payment is not None
        assert stored_payment.status == "SUCCESS"
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 4
    assert stub.paths().count("/api/v1/coupons/redeem") == 1


async def test_payment_routes_create_list_callback_and_authorization(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    other_buyer_id = await _create_extra_buyer(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-route",
    )
    order_id = int(order.order_id)
    app = _build_app(session_factory, sqlite_engine, test_settings, stub)
    buyer_token = create_access_token(
        user_id=buyer_id,
        username="pay_route_buyer",
        role=UserRole.BUYER,
        shop_number=None,
        settings=test_settings,
    )
    other_token = create_access_token(
        user_id=other_buyer_id,
        username="pay_route_other",
        role=UserRole.BUYER,
        shop_number=None,
        settings=test_settings,
    )
    buyer_headers = {"Authorization": f"Bearer {buyer_token}"}
    other_headers = {"Authorization": f"Bearer {other_token}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        invalid = await client.post(
            "/api/v1/payments",
            headers=buyer_headers,
            json={"order_id": str(order_id), "channel": "CARD"},
        )
        assert invalid.status_code == 422
        foreign_create = await client.post(
            "/api/v1/payments",
            headers=other_headers,
            json={"order_id": str(order_id), "channel": "ALIPAY"},
        )
        assert foreign_create.status_code == 409
        created = await client.post(
            "/api/v1/payments",
            headers=buyer_headers,
            json={"order_id": str(order_id), "channel": "ALIPAY"},
        )
        assert created.status_code == 201
        first_payment = created.json()
        assert first_payment["payment_id"].isdigit()
        assert first_payment["order_id"] == str(order_id)
        assert first_payment["user_id"] == str(buyer_id)
        assert first_payment["channel"] == "ALIPAY"
        assert Decimal(str(first_payment["amount"])) == Decimal("200.00")
        assert first_payment["status"] == "PENDING"
        assert first_payment["callback_id"] is None
        assert first_payment["failure_reason"] is None
        assert first_payment["paid_at"] is None
        assert first_payment["created_at"] is not None
        payments = await client.get(f"/api/v1/orders/{order_id}/payments", headers=buyer_headers)
        assert payments.status_code == 200
        assert [item["payment_id"] for item in payments.json()] == [first_payment["payment_id"]]
        assert (
            await client.get(f"/api/v1/orders/{order_id}/payments", headers=other_headers)
        ).status_code == 404
        assert (
            await client.get("/api/v1/orders/999999999/payments", headers=buyer_headers)
        ).status_code == 404
        assert (await client.get(f"/api/v1/orders/{order_id}/payments")).status_code == 401
        foreign_callback = await client.post(
            f"/api/v1/payments/{first_payment['payment_id']}/callback",
            headers=other_headers,
            json={"callback_id": "cb-route-foreign", "outcome": "FAILED"},
        )
        assert foreign_callback.status_code == 409
        failed_req = {
            "callback_id": "cb-route-fail-0001",
            "outcome": "FAILED",
            "failure_reason": "模拟支付失败",
        }
        failed = await client.post(
            f"/api/v1/payments/{first_payment['payment_id']}/callback",
            headers=buyer_headers,
            json=failed_req,
        )
        assert failed.status_code == 200
        failed_body = failed.json()
        assert failed_body["idempotent_replay"] is False
        assert failed_body["payment"]["status"] == "FAILED"
        assert failed_body["payment"]["failure_reason"] == "模拟支付失败"
        assert failed_body["order"]["status"] == "CREATED"
        replay_failed = await client.post(
            f"/api/v1/payments/{first_payment['payment_id']}/callback",
            headers=buyer_headers,
            json=failed_req,
        )
        assert replay_failed.status_code == 200
        assert replay_failed.json()["idempotent_replay"] is True
        second = await client.post(
            "/api/v1/payments",
            headers=buyer_headers,
            json={"order_id": str(order_id), "channel": "WECHAT"},
        )
        assert second.status_code == 201
        second_payment = second.json()
        success_req = {"callback_id": "cb-route-success-0001", "outcome": "SUCCESS"}
        success = await client.post(
            f"/api/v1/payments/{second_payment['payment_id']}/callback",
            headers=buyer_headers,
            json=success_req,
        )
        assert success.status_code == 200
        success_body = success.json()
        assert success_body["idempotent_replay"] is False
        assert success_body["payment"]["status"] == "SUCCESS"
        assert success_body["payment"]["channel"] == "WECHAT"
        assert success_body["order"]["status"] == "PAID"
        assert success_body["order"]["paid_at"] is not None
        replay_success = await client.post(
            f"/api/v1/payments/{second_payment['payment_id']}/callback",
            headers=buyer_headers,
            json=success_req,
        )
        assert replay_success.status_code == 200
        assert replay_success.json()["idempotent_replay"] is True
        attempts = await client.get(f"/api/v1/orders/{order_id}/payments", headers=buyer_headers)
        assert [item["status"] for item in attempts.json()] == ["SUCCESS", "FAILED"]
    await _add_cart_item(session_factory, buyer_id=buyer_id, product_id=product_id)
    expired_order = await _create_order(
        service,
        session_factory,
        buyer_id=buyer_id,
        address_id=address_id,
        key="idem-pay-route-expired",
    )
    expired_order_id = int(expired_order.order_id)
    async with session_factory() as session:
        expired_payment = await service.create_payment(
            session,
            user_id=buyer_id,
            req=PaymentCreateRequest(order_id=expired_order.order_id, channel="MOCK_CARD"),
        )
    await _expire_order(session_factory, expired_order_id)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        expired_callback = await client.post(
            f"/api/v1/payments/{expired_payment.payment_id}/callback",
            headers=buyer_headers,
            json={"callback_id": "cb-route-expired-0001", "outcome": "SUCCESS"},
        )
        assert expired_callback.status_code == 409
        expired_create = await client.post(
            "/api/v1/payments",
            headers=buyer_headers,
            json={"order_id": str(expired_order_id), "channel": "MOCK_CARD"},
        )
        assert expired_create.status_code == 409
        closed = await client.get(f"/api/v1/orders/{expired_order_id}", headers=buyer_headers)
        assert closed.status_code == 200
        assert closed.json()["status"] == "TIMEOUT_CLOSED"
        assert closed.json()["server_time"] is not None
        closed_payments = await client.get(
            f"/api/v1/orders/{expired_order_id}/payments", headers=buyer_headers
        )
        assert closed_payments.status_code == 200
        assert [item["status"] for item in closed_payments.json()] == ["CLOSED"]


def test_cashier_web_markup_and_script_hygiene() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        'id="view-cashier" data-view-panel="cashier"',
        "模拟支付收银台 · 仅用于交易流程演示，不涉及真实资金",
        "cashier_order_id",
        "模拟支付成功",
        "模拟支付失败",
        "重放本次回调（验证幂等）",
        "支付成功 · 待发货",
        "查看我的订单",
        "继续逛商城",
        "去收银台付款",
        "订单已超时关闭，库存与优惠券已自动释放",
        "ALIPAY",
        "WECHAT",
        "MOCK_CARD",
    ):
        assert marker in html

"""Phase 3: order orchestration, TCC outbox, and refund tests on real SQLite + MockTransport."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.snowflake import SnowflakeGenerator
from app.models import Address, CartItem, CouponOutbox, Order, Product, Refund, User
from app.models.base import now_mysql_naive
from app.schemas import (
    CheckoutPreviewRequest,
    OrderCreateRequest,
    OrderShipRequest,
    RefundCreateRequest,
    RefundDecisionRequest,
)
from app.services.background_tasks import BackgroundSweepers
from app.services.order_service import (
    CouponDegradeRequiredError,
    OrderConflictError,
    OrderService,
)
from tests.unit.coupon_stub import CouponStub


async def _seed_buyer_with_cart(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    stock: int = 5,
    quantity: int = 1,
    price: str = "200.00",
    image_url: str | None = None,
) -> tuple[int, int, int]:
    async with session_factory() as session:
        buyer = User(username=f"buyer_{uuid4().hex[:10]}", password_hash="x", role="BUYER")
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
            title="演示商品",
            description="desc",
            price=Decimal(price),
            stock=stock,
            status=1,
            image_url=image_url,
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


def _order_req(
    address_id: int,
    *,
    shop_number: str = "10001",
    coupon_id: str | None = None,
    allow_degrade: bool = False,
) -> OrderCreateRequest:
    return OrderCreateRequest(
        shop_number=shop_number,
        address_id=str(address_id),
        coupon_id=coupon_id,
        allow_coupon_degrade=allow_degrade,
    )


def _service(stub: CouponStub, settings: Settings) -> OrderService:
    return OrderService(stub.make_client(), SnowflakeGenerator(), settings)


async def test_preview_checkout_degrades_when_coupon_service_unavailable(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, _address_id, _product_id = await _seed_buyer_with_cart(
        session_factory, price="100.00", quantity=2
    )
    stub = CouponStub()
    stub.fail_paths.add("/preview")
    service = _service(stub, test_settings)
    async with session_factory() as session:
        preview = await service.preview_checkout(
            session, user_id=buyer_id, req=CheckoutPreviewRequest(shop_number="10001")
        )
    assert preview.original_amount == Decimal("200.00")
    assert preview.payable_amount == Decimal("200.00")
    assert preview.coupon_service_available is False
    assert preview.available_coupons == []
    assert preview.best_coupon_id is None
    assert preview.degraded_hint is not None


async def test_preview_checkout_returns_coupon_options(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, _address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        preview = await service.preview_checkout(
            session, user_id=buyer_id, req=CheckoutPreviewRequest(shop_number="10001")
        )
    assert preview.coupon_service_available is True
    assert preview.best_coupon_id == "5001"
    assert preview.payable_amount == Decimal("180.00")
    assert [coupon.coupon_id for coupon in preview.available_coupons] == ["5001"]
    assert preview.degraded_hint is None


async def test_create_order_locks_coupon_deducts_stock_and_clears_cart(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        order = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-coupon-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    assert order.status == "CREATED"
    assert order.original_amount == Decimal("400.00")
    assert order.discount_amount == Decimal("20.00")
    assert order.payable_amount == Decimal("380.00")
    assert order.coupon_id == "5001"
    assert order.coupon_degraded is False
    assert order.expires_at > now_mysql_naive()
    assert len(order.items) == 1
    item = order.items[0]
    assert item.product_id == str(product_id)
    assert item.title_snapshot == "演示商品"
    assert item.unit_price_snapshot == Decimal("200.00")
    assert item.subtotal == Decimal("400.00")
    assert order.shipping_snapshot["receiver_name"] == "张三"
    lock_body = stub.bodies_for("/lock")[0]
    assert lock_body["coupon_id"] == "5001"
    assert lock_body["order_id"] == order.order_id
    assert lock_body["order_amount"] == "400.00"
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 3
        assert (await session.scalars(select(CartItem))).all() == []


async def test_create_order_same_idempotency_key_returns_existing_order(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        first = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-replay-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        second = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-replay-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    assert second.order_id == first.order_id
    assert stub.paths().count("/api/v1/coupons/lock") == 1
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 4
        order_count = await session.scalar(select(func.count()).select_from(Order))
        assert order_count == 1


async def test_create_order_coupon_conflict_rolls_back(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory, stock=5)
    stub = CouponStub()
    stub.conflict_paths.add("/lock")
    service = _service(stub, test_settings)
    with pytest.raises(OrderConflictError, match="coupon"):
        async with session_factory() as session:
            await service.create_order(
                session,
                user_id=buyer_id,
                idempotency_key="idem-conflict-001",
                req=_order_req(address_id, coupon_id="5001"),
            )
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 5
        order_count = await session.scalar(select(func.count()).select_from(Order))
        assert order_count == 0
        assert len((await session.scalars(select(CartItem))).all()) == 1


async def test_create_order_degrades_to_full_price_when_allowed(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    stub.fail_paths.add("/lock")
    service = _service(stub, test_settings)
    async with session_factory() as session:
        order = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-degrade-001",
            req=_order_req(address_id, coupon_id="5001", allow_degrade=True),
        )
    assert order.coupon_degraded is True
    assert order.coupon_id is None
    assert order.discount_amount == Decimal("0.00")
    assert order.payable_amount == Decimal("200.00")
    assert "/api/v1/coupons/lock" in stub.paths()
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 4


async def test_create_order_raises_when_degrade_not_allowed(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    stub.fail_paths.add("/lock")
    service = _service(stub, test_settings)
    with pytest.raises(CouponDegradeRequiredError):
        async with session_factory() as session:
            await service.create_order(
                session,
                user_id=buyer_id,
                idempotency_key="idem-nodegrade-001",
                req=_order_req(address_id, coupon_id="5001", allow_degrade=False),
            )
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 5
        assert len((await session.scalars(select(CartItem))).all()) == 1


async def test_create_order_releases_locked_coupon_when_local_write_fails(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=1, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    with pytest.raises(OrderConflictError, match="stock"):
        async with session_factory() as session:
            await service.create_order(
                session,
                user_id=buyer_id,
                idempotency_key="idem-local-fail-001",
                req=_order_req(address_id, coupon_id="5001"),
            )
    lock_body = stub.bodies_for("/lock")[0]
    release_bodies = stub.bodies_for("/release")
    assert len(release_bodies) == 1
    assert release_bodies[0]["coupon_id"] == "5001"
    assert release_bodies[0]["order_id"] == lock_body["order_id"]
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 1
        order_count = await session.scalar(select(func.count()).select_from(Order))
        assert order_count == 0
        cart_items = (await session.scalars(select(CartItem))).all()
        assert len(cart_items) == 1
        assert cart_items[0].quantity == 2


async def test_second_buyer_cannot_oversell_last_unit(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    first_buyer, first_address, product_id = await _seed_buyer_with_cart(
        session_factory, stock=1, quantity=1
    )
    async with session_factory() as session:
        second_buyer = User(username=f"buyer2_{uuid4().hex[:10]}", password_hash="x", role="BUYER")
        session.add(second_buyer)
        await session.flush()
        second_address = Address(
            user_id=second_buyer.id,
            receiver_name="李四",
            phone="13900001234",
            province="山东省",
            city="青岛市",
            detail="香港中路 99 号",
            is_default=True,
        )
        session.add(second_address)
        await session.flush()
        session.add(
            CartItem(
                user_id=second_buyer.id,
                product_id=product_id,
                shop_number=10001,
                quantity=1,
            )
        )
        await session.commit()
        second_buyer_id = second_buyer.id
        second_address_id = second_address.id
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        first = await service.create_order(
            session,
            user_id=first_buyer,
            idempotency_key="idem-oversell-a",
            req=_order_req(first_address),
        )
    assert first.status == "CREATED"
    with pytest.raises(OrderConflictError, match="stock"):
        async with session_factory() as session:
            await service.create_order(
                session,
                user_id=second_buyer_id,
                idempotency_key="idem-oversell-b",
                req=_order_req(second_address_id),
            )
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 0
        order_count = await session.scalar(select(func.count()).select_from(Order))
        assert order_count == 1
        assert len((await session.scalars(select(CartItem))).all()) == 1


async def test_pay_order_redeems_coupon_and_marks_outbox_done(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-pay-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        paid = await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    assert paid.status == "PAID"
    assert paid.paid_at is not None
    assert "/api/v1/coupons/redeem" in stub.paths()
    async with session_factory() as session:
        events = (await session.scalars(select(CouponOutbox))).all()
    assert len(events) == 1
    event = events[0]
    assert event.order_id == int(created.order_id)
    assert event.action == "REDEEM"
    assert event.status == "DONE"
    assert event.retry_count == 0
    assert event.last_error is None
    assert event.next_retry_at > now_mysql_naive() + timedelta(seconds=5)


async def test_pay_order_rejects_expired_order(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-expired-001",
            req=_order_req(address_id),
        )
    async with session_factory() as session:
        row = await session.get(Order, int(created.order_id))
        row.expires_at = now_mysql_naive() - timedelta(minutes=1)
        await session.commit()
    with pytest.raises(OrderConflictError, match="expired"):
        async with session_factory() as session:
            await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    async with session_factory() as session:
        row = await session.get(Order, int(created.order_id))
        assert row.status == "CREATED"


async def test_failed_eager_redeem_is_retried_by_outbox_sweeper(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-retry-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    stub.fail_paths.add("/redeem")
    async with session_factory() as session:
        paid = await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    assert paid.status == "PAID"
    async with session_factory() as session:
        event = await session.scalar(select(CouponOutbox))
        event_id = event.id
        assert event.status == "PENDING"
        assert event.retry_count == 1
        assert event.last_error is not None
        assert event.next_retry_at > now_mysql_naive()
    stub.fail_paths.discard("/redeem")
    async with session_factory() as session:
        event = await session.get(CouponOutbox, event_id)
        event.next_retry_at = now_mysql_naive() - timedelta(seconds=1)
        await session.commit()
    sweepers = BackgroundSweepers(
        DatabaseManager(test_settings, engine=sqlite_engine),
        stub.make_client(),
        test_settings,
    )
    dispatched = await sweepers.dispatch_outbox_once()
    assert dispatched == 1
    async with session_factory() as session:
        event = await session.get(CouponOutbox, event_id)
        assert event.status == "DONE"
        assert event.retry_count == 1
        assert event.last_error is None


async def test_outbox_moves_to_dead_after_max_retries(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
) -> None:
    settings = Settings(
        jwt_secret_key="unit-test-secret-key-with-at-least-32-bytes",
        outbox_max_retries=2,
        enable_background_sweepers=False,
    )
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    stub.fail_paths.add("/redeem")
    service = _service(stub, settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-dead-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    async with session_factory() as session:
        event = await session.scalar(select(CouponOutbox))
        event_id = event.id
        event.next_retry_at = now_mysql_naive() - timedelta(seconds=1)
        await session.commit()
    sweepers = BackgroundSweepers(
        DatabaseManager(settings, engine=sqlite_engine), stub.make_client(), settings
    )
    dispatched = await sweepers.dispatch_outbox_once()
    assert dispatched == 0
    async with session_factory() as session:
        event = await session.get(CouponOutbox, event_id)
        assert event.status == "DEAD"
        assert event.retry_count == 2
        assert event.last_error is not None


async def test_cancel_order_restores_stock_and_releases_coupon(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-cancel-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        cancelled = await service.cancel_order(
            session, user_id=buyer_id, order_id=int(created.order_id)
        )
    assert cancelled.status == "CANCELLED"
    assert cancelled.closed_at is not None
    assert "/api/v1/coupons/release" in stub.paths()
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 5
        event = await session.scalar(select(CouponOutbox))
        assert event.action == "RELEASE"
        assert event.status == "DONE"


async def test_timeout_sweeper_closes_expired_orders_and_restores_stock(
    session_factory: async_sessionmaker[AsyncSession],
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        first = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-timeout-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        session.add(
            CartItem(
                user_id=buyer_id,
                product_id=product_id,
                shop_number=10001,
                quantity=1,
            )
        )
        await session.commit()
    async with session_factory() as session:
        second = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-timeout-002",
            req=_order_req(address_id),
        )
    async with session_factory() as session:
        for order_id in (int(first.order_id), int(second.order_id)):
            row = await session.get(Order, order_id)
            row.expires_at = now_mysql_naive() - timedelta(minutes=1)
        await session.commit()
    sweepers = BackgroundSweepers(
        DatabaseManager(test_settings, engine=sqlite_engine),
        stub.make_client(),
        test_settings,
    )
    closed = await sweepers.sweep_expired_orders_once()
    assert closed == 2
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 5
        orders = (await session.scalars(select(Order))).all()
        assert {row.status for row in orders} == {"TIMEOUT_CLOSED"}
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].order_id == int(first.order_id)
        assert events[0].action == "RELEASE"
        assert events[0].status == "DONE"
    assert "/api/v1/coupons/release" in stub.paths()


async def test_refund_flow_refunds_payable_amount_and_restores_stock(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-refund-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    async with session_factory() as session:
        refund = await service.request_refund(
            session,
            user_id=buyer_id,
            order_id=int(created.order_id),
            req=RefundCreateRequest(reason="不想要了"),
        )
    assert refund.refund_amount == Decimal("380.00")
    assert refund.status == "PENDING"
    assert refund.shop_number == "10001"
    with pytest.raises(OrderConflictError, match="merchant"):
        async with session_factory() as session:
            await service.decide_refund(
                session,
                merchant_shop_number=99999,
                refund_id=int(refund.refund_id),
                req=RefundDecisionRequest(approve=True, merchant_note="同意"),
            )
    async with session_factory() as session:
        decided = await service.decide_refund(
            session,
            merchant_shop_number=10001,
            refund_id=int(refund.refund_id),
            req=RefundDecisionRequest(approve=True, merchant_note="同意"),
        )
    assert decided.status == "REFUNDED"
    assert decided.merchant_note == "同意"
    async with session_factory() as session:
        order_row = await session.get(Order, int(created.order_id))
        assert order_row.status == "REFUNDED"
        product = await session.get(Product, product_id)
        assert product.stock == 5
        events = (await session.scalars(select(CouponOutbox))).all()
        assert [event.action for event in events] == ["REDEEM"]
        refund_count = await session.scalar(select(func.count()).select_from(Refund))
        assert refund_count == 1


async def test_refund_rejection_returns_order_to_paid(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-refund-reject-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    with pytest.raises(OrderConflictError, match="PAID"):
        async with session_factory() as session:
            await service.request_refund(
                session,
                user_id=buyer_id,
                order_id=int(created.order_id),
                req=RefundCreateRequest(reason="还没付款"),
            )
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    async with session_factory() as session:
        refund = await service.request_refund(
            session,
            user_id=buyer_id,
            order_id=int(created.order_id),
            req=RefundCreateRequest(reason="不想要了"),
        )
    async with session_factory() as session:
        rejected = await service.decide_refund(
            session,
            merchant_shop_number=10001,
            refund_id=int(refund.refund_id),
            req=RefundDecisionRequest(approve=False, merchant_note="已发货"),
        )
    assert rejected.status == "REJECTED"
    async with session_factory() as session:
        order_row = await session.get(Order, int(created.order_id))
        assert order_row.status == "PAID"
        product = await session.get(Product, product_id)
        assert product.stock == 4


async def test_list_orders_and_pending_merchant_refunds(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        first = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-list-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=int(first.order_id))
    async with session_factory() as session:
        await service.request_refund(
            session,
            user_id=buyer_id,
            order_id=int(first.order_id),
            req=RefundCreateRequest(reason="质量问题"),
        )
    async with session_factory() as session:
        session.add(
            CartItem(
                user_id=buyer_id,
                product_id=product_id,
                shop_number=10001,
                quantity=1,
            )
        )
        await session.commit()
    async with session_factory() as session:
        second = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-list-002",
            req=_order_req(address_id),
        )
    async with session_factory() as session:
        orders = await service.list_orders(session, user_id=buyer_id)
        assert [order.order_id for order in orders] == [second.order_id, first.order_id]
        assert all(len(order.items) == 1 for order in orders)
        pending = await service.list_merchant_refunds(session, merchant_shop_number=10001)
        assert [refund.order_id for refund in pending] == [first.order_id]
        assert await service.list_merchant_refunds(session, merchant_shop_number=99999) == []


async def test_parallel_cancel_restores_stock_only_once(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-race-cancel-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    order_id = int(created.order_id)

    async def cancel_once() -> str:
        async with session_factory() as session:
            result = await service.cancel_order(session, user_id=buyer_id, order_id=order_id)
            return result.status

    results = await asyncio.gather(cancel_once(), cancel_once(), return_exceptions=True)
    successes = [result for result in results if isinstance(result, str)]
    failures = [result for result in results if isinstance(result, Exception)]
    assert successes == ["CANCELLED"]
    assert len(failures) == 1
    assert isinstance(failures[0], OrderConflictError)
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product.stock == 5
        events = (await session.scalars(select(CouponOutbox))).all()
        assert len(events) == 1
        assert events[0].action == "RELEASE"
        assert events[0].status == "DONE"
    assert stub.paths().count("/api/v1/coupons/release") == 1


async def test_cancelled_order_cannot_be_paid(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-cancel-paid-001",
            req=_order_req(address_id),
        )
    async with session_factory() as session:
        await service.cancel_order(session, user_id=buyer_id, order_id=int(created.order_id))
    with pytest.raises(OrderConflictError, match="status"):
        async with session_factory() as session:
            await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    async with session_factory() as session:
        order = await session.get(Order, int(created.order_id))
        assert order.status == "CANCELLED"
        assert order.paid_at is None


async def test_permanent_coupon_conflict_marks_outbox_dead(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-dead-conflict-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    stub.conflict_paths.add("/redeem")
    async with session_factory() as session:
        paid = await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    assert paid.status == "PAID"
    async with session_factory() as session:
        event = await session.scalar(select(CouponOutbox))
        assert event is not None
        assert event.status == "DEAD"
        assert event.retry_count == 1
        assert event.last_error is not None


async def test_bad_request_coupon_error_marks_outbox_dead(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-dead-400-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    stub.permanent_paths.add("/redeem")
    async with session_factory() as session:
        paid = await service.pay_order(session, user_id=buyer_id, order_id=int(created.order_id))
    assert paid.status == "PAID"
    async with session_factory() as session:
        event = await session.scalar(select(CouponOutbox))
        assert event is not None
        assert event.status == "DEAD"
        assert event.retry_count == 1
        assert event.last_error is not None


async def test_create_order_marks_degraded_when_coupon_hub_offline_and_degrade_allowed(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    stub.fail_paths.add("/health")
    service = _service(stub, test_settings)
    async with session_factory() as session:
        order = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-preoffline-001",
            req=_order_req(address_id, allow_degrade=True),
        )
        assert order.coupon_degraded is True
        assert order.coupon_id is None
        assert order.payable_amount == Decimal("200.00")
        status = await service.ops_status(session)
        assert status.coupon_hub_available is False
        assert status.degraded_orders == 1


def test_order_ship_request_strips_and_validates_logistics_fields() -> None:
    req = OrderShipRequest(
        shipping_carrier="  顺丰速运  ",
        tracking_no="  SF123456789  ",
    )
    assert req.shipping_carrier == "顺丰速运"
    assert req.tracking_no == "SF123456789"
    invalid_payloads = (
        {"shipping_carrier": "   ", "tracking_no": "SF123456"},
        {"shipping_carrier": "顺丰速运", "tracking_no": "   "},
        {"shipping_carrier": "顺丰速运", "tracking_no": " ab "},
        {"shipping_carrier": "x" * 65, "tracking_no": "SF123456"},
        {"shipping_carrier": "顺丰速运", "tracking_no": "x" * 65},
    )
    for payload in invalid_payloads:
        with pytest.raises(ValidationError):
            OrderShipRequest(**payload)


async def test_create_order_freezes_image_snapshot_after_product_changes(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    original_image = "/uploads/products/" + "a" * 32 + ".png"
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, image_url=original_image
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-snapshot-001",
            req=_order_req(address_id),
        )
    assert created.created_at is not None
    assert created.shipping_carrier is None
    assert created.tracking_no is None
    assert created.shipped_at is None
    assert created.completed_at is None
    assert created.items[0].image_url_snapshot == original_image
    changed_image = "/uploads/products/" + "b" * 32 + ".jpg"
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product is not None
        product.title = "改名并改价后的商品"
        product.price = Decimal("999.00")
        product.image_url = changed_image
        await session.commit()
    async with session_factory() as session:
        fetched = await service.get_order(session, user_id=buyer_id, order_id=int(created.order_id))
        listed = await service.list_orders(session, user_id=buyer_id)
        merchant_listed = await service.list_merchant_orders(session, merchant_shop_number=10001)
        with pytest.raises(OrderConflictError):
            await service.get_order(
                session, user_id=buyer_id + 99999, order_id=int(created.order_id)
            )
        with pytest.raises(OrderConflictError):
            await service.get_order(session, user_id=buyer_id, order_id=999_999_999)
    for response in (fetched, listed[0], merchant_listed[0]):
        item = response.items[0]
        assert item.title_snapshot == "演示商品"
        assert item.unit_price_snapshot == Decimal("200.00")
        assert item.image_url_snapshot == original_image
        assert response.created_at is not None


async def test_list_merchant_orders_filters_status_and_isolates_shops(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        first = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-merchant-list-001",
            req=_order_req(address_id),
        )
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=int(first.order_id))
    async with session_factory() as session:
        session.add(
            CartItem(
                user_id=buyer_id,
                product_id=product_id,
                shop_number=10001,
                quantity=1,
            )
        )
        await session.commit()
    async with session_factory() as session:
        second = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-merchant-list-002",
            req=_order_req(address_id),
        )
    async with session_factory() as session:
        other_product = Product(
            shop_number=20002,
            title="其他店铺商品",
            description="",
            price=Decimal("88.00"),
            stock=4,
            status=1,
        )
        session.add(other_product)
        await session.flush()
        session.add(
            CartItem(
                user_id=buyer_id,
                product_id=other_product.id,
                shop_number=20002,
                quantity=1,
            )
        )
        await session.commit()
    async with session_factory() as session:
        other = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-merchant-list-other",
            req=_order_req(address_id, shop_number="20002"),
        )
    async with session_factory() as session:
        all_own = await service.list_merchant_orders(session, merchant_shop_number=10001)
        assert [order.order_id for order in all_own] == [second.order_id, first.order_id]
        assert all(len(order.items) == 1 for order in all_own)
        assert all(order.shop_number == "10001" for order in all_own)
        paid = await service.list_merchant_orders(
            session, merchant_shop_number=10001, status="PAID"
        )
        assert [order.order_id for order in paid] == [first.order_id]
        created_only = await service.list_merchant_orders(
            session, merchant_shop_number=10001, status="CREATED"
        )
        assert [order.order_id for order in created_only] == [second.order_id]
        assert (
            await service.list_merchant_orders(
                session, merchant_shop_number=10001, status="SHIPPED"
            )
            == []
        )
        limited = await service.list_merchant_orders(session, merchant_shop_number=10001, limit=1)
        assert [order.order_id for order in limited] == [second.order_id]
        other_orders = await service.list_merchant_orders(session, merchant_shop_number=20002)
        assert [order.order_id for order in other_orders] == [other.order_id]
        assert other_orders[0].shop_number == "20002"
        assert other_orders[0].items[0].title_snapshot == "其他店铺商品"
        assert await service.list_merchant_orders(session, merchant_shop_number=99999) == []


async def test_ship_order_updates_paid_order_and_rejects_wrong_shop_or_status(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-ship-001",
            req=_order_req(address_id),
        )
    order_id = int(created.order_id)
    req = OrderShipRequest(
        shipping_carrier=" 顺丰速运 ",
        tracking_no=" SF123456789 ",
    )
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.ship_order(
                session,
                merchant_shop_number=10001,
                order_id=order_id,
                req=req,
            )
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.ship_order(
                session,
                merchant_shop_number=99999,
                order_id=order_id,
                req=req,
            )
    async with session_factory() as session:
        untouched = await session.get(Order, order_id, populate_existing=True)
        assert untouched is not None
        assert untouched.status == "PAID"
        assert untouched.shipping_carrier is None
        assert untouched.tracking_no is None
        assert untouched.shipped_at is None
    async with session_factory() as session:
        shipped = await service.ship_order(
            session,
            merchant_shop_number=10001,
            order_id=order_id,
            req=req,
        )
    assert shipped.status == "SHIPPED"
    assert shipped.shipping_carrier == "顺丰速运"
    assert shipped.tracking_no == "SF123456789"
    assert shipped.shipped_at is not None
    assert shipped.completed_at is None
    assert shipped.paid_at is not None
    assert shipped.items[0].image_url_snapshot is None
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.ship_order(
                session,
                merchant_shop_number=10001,
                order_id=order_id,
                req=req,
            )


async def test_cancel_paid_order_restores_stock_without_release_and_rejects_shipped(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=2
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-cancel-paid-001",
            req=_order_req(address_id, coupon_id="5001"),
        )
    first_id = int(created.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=first_id)
    async with session_factory() as session:
        cancelled = await service.cancel_order(session, user_id=buyer_id, order_id=first_id)
    assert cancelled.status == "CANCELLED"
    assert cancelled.closed_at is not None
    assert cancelled.paid_at is not None
    assert stub.paths().count("/api/v1/coupons/release") == 0
    async with session_factory() as session:
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5
        events = (await session.scalars(select(CouponOutbox))).all()
        assert [event.action for event in events] == ["REDEEM"]
    async with session_factory() as session:
        session.add(
            CartItem(
                user_id=buyer_id,
                product_id=product_id,
                shop_number=10001,
                quantity=1,
            )
        )
        await session.commit()
    async with session_factory() as session:
        second = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-cancel-shipped-001",
            req=_order_req(address_id),
        )
    second_id = int(second.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=second_id)
    async with session_factory() as session:
        await service.ship_order(
            session,
            merchant_shop_number=10001,
            order_id=second_id,
            req=OrderShipRequest(shipping_carrier="中通快递", tracking_no="ZT987654321"),
        )
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.cancel_order(session, user_id=buyer_id, order_id=second_id)
    async with session_factory() as session:
        shipped_order = await session.get(Order, second_id, populate_existing=True)
        assert shipped_order is not None
        assert shipped_order.status == "SHIPPED"
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 4


async def test_confirm_receipt_requires_owner_and_shipped_order(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, _product_id = await _seed_buyer_with_cart(session_factory)
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-confirm-001",
            req=_order_req(address_id),
        )
    order_id = int(created.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    async with session_factory() as session:
        await service.ship_order(
            session,
            merchant_shop_number=10001,
            order_id=order_id,
            req=OrderShipRequest(shipping_carrier="京东物流", tracking_no="JD123456789"),
        )
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.confirm_receipt(session, user_id=buyer_id + 99999, order_id=order_id)
    async with session_factory() as session:
        still_shipped = await session.get(Order, order_id, populate_existing=True)
        assert still_shipped is not None
        assert still_shipped.status == "SHIPPED"
    async with session_factory() as session:
        completed = await service.confirm_receipt(session, user_id=buyer_id, order_id=order_id)
    assert completed.status == "COMPLETED"
    assert completed.completed_at is not None
    assert completed.shipped_at is not None
    assert completed.shipping_carrier == "京东物流"
    assert completed.tracking_no == "JD123456789"
    with pytest.raises(OrderConflictError):
        async with session_factory() as session:
            await service.confirm_receipt(session, user_id=buyer_id, order_id=order_id)


@pytest.mark.parametrize("target_status", ["SHIPPED", "COMPLETED"])
async def test_refund_rejection_restores_original_fulfillment_status(
    target_status: str,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=1
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key=f"idem-refund-reject-{target_status}",
            req=_order_req(address_id),
        )
    order_id = int(created.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    async with session_factory() as session:
        await service.ship_order(
            session,
            merchant_shop_number=10001,
            order_id=order_id,
            req=OrderShipRequest(shipping_carrier="顺丰速运", tracking_no="SF555555555"),
        )
    if target_status == "COMPLETED":
        async with session_factory() as session:
            await service.confirm_receipt(session, user_id=buyer_id, order_id=order_id)
    async with session_factory() as session:
        before = await session.get(Order, order_id, populate_existing=True)
        assert before is not None
        shipped_at = before.shipped_at
        completed_at = before.completed_at
        assert shipped_at is not None
        assert (completed_at is not None) == (target_status == "COMPLETED")
    async with session_factory() as session:
        refund = await service.request_refund(
            session,
            user_id=buyer_id,
            order_id=order_id,
            req=RefundCreateRequest(reason="售后退款测试"),
        )
    assert refund.status == "PENDING"
    async with session_factory() as session:
        requested = await session.get(Order, order_id, populate_existing=True)
        assert requested is not None
        assert requested.status == "REFUND_REQUESTED"
        assert requested.shipped_at == shipped_at
        assert requested.completed_at == completed_at
    async with session_factory() as session:
        rejected = await service.decide_refund(
            session,
            merchant_shop_number=10001,
            refund_id=int(refund.refund_id),
            req=RefundDecisionRequest(approve=False, merchant_note="不符合退款条件"),
        )
    assert rejected.status == "REJECTED"
    async with session_factory() as session:
        restored = await session.get(Order, order_id, populate_existing=True)
        assert restored is not None
        assert restored.status == target_status
        assert restored.shipped_at == shipped_at
        assert restored.completed_at == completed_at
        assert restored.shipping_carrier == "顺丰速运"
        assert restored.tracking_no == "SF555555555"
        assert restored.closed_at is None
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 4


async def test_refund_approval_for_shipped_order_refunds_and_restores_stock(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    buyer_id, address_id, product_id = await _seed_buyer_with_cart(
        session_factory, stock=5, quantity=1
    )
    stub = CouponStub()
    service = _service(stub, test_settings)
    async with session_factory() as session:
        created = await service.create_order(
            session,
            user_id=buyer_id,
            idempotency_key="idem-refund-approve-shipped",
            req=_order_req(address_id),
        )
    order_id = int(created.order_id)
    async with session_factory() as session:
        await service.pay_order(session, user_id=buyer_id, order_id=order_id)
    async with session_factory() as session:
        await service.ship_order(
            session,
            merchant_shop_number=10001,
            order_id=order_id,
            req=OrderShipRequest(shipping_carrier="中通快递", tracking_no="ZT111222333"),
        )
    async with session_factory() as session:
        refund = await service.request_refund(
            session,
            user_id=buyer_id,
            order_id=order_id,
            req=RefundCreateRequest(reason="发货后申请退款"),
        )
    async with session_factory() as session:
        decided = await service.decide_refund(
            session,
            merchant_shop_number=10001,
            refund_id=int(refund.refund_id),
            req=RefundDecisionRequest(approve=True, merchant_note="同意退款"),
        )
    assert decided.status == "REFUNDED"
    async with session_factory() as session:
        order = await session.get(Order, order_id, populate_existing=True)
        assert order is not None
        assert order.status == "REFUNDED"
        assert order.closed_at is not None
        assert order.shipped_at is not None
        product = await session.get(Product, product_id)
        assert product is not None
        assert product.stock == 5

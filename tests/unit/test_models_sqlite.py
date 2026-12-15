"""Real-SQL offline schema & unique-constraint tests on in-memory aiosqlite."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.snowflake import SnowflakeGenerator
from app.models import CouponOutbox, Order, Product
from app.models.base import now_mysql_naive


async def test_order_idempotency_unique_constraint(db_session: AsyncSession) -> None:
    id_gen = SnowflakeGenerator()
    now = now_mysql_naive()
    first = Order(
        id=id_gen.next_id(),
        user_id=1001,
        shop_number=10001,
        idempotency_key="idem-order-001",
        status="CREATED",
        original_amount=Decimal("100.00"),
        discount_amount=Decimal("20.00"),
        payable_amount=Decimal("80.00"),
        shipping_snapshot={"receiver_name": "Alice"},
        expires_at=now + timedelta(minutes=15),
    )
    db_session.add(first)
    await db_session.commit()

    duplicate = Order(
        id=id_gen.next_id(),
        user_id=1001,
        shop_number=10001,
        idempotency_key="idem-order-001",
        status="CREATED",
        original_amount=Decimal("100.00"),
        discount_amount=Decimal("20.00"),
        payable_amount=Decimal("80.00"),
        shipping_snapshot={"receiver_name": "Alice"},
        expires_at=now + timedelta(minutes=15),
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_outbox_unique_order_action_and_product_creation(db_session: AsyncSession) -> None:
    product = Product(
        shop_number=10001,
        title="机械键盘",
        description="热插拔 87 键",
        price=Decimal("299.00"),
        stock=50,
        status=1,
    )
    db_session.add(product)
    await db_session.flush()
    assert product.id > 0

    ev1 = CouponOutbox(order_id=999001, user_id=1001, coupon_id=888001, action="REDEEM")
    db_session.add(ev1)
    await db_session.commit()

    ev2 = CouponOutbox(order_id=999001, user_id=1001, coupon_id=888001, action="REDEEM")
    db_session.add(ev2)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

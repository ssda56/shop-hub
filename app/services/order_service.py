"""Order checkout, TCC coupon orchestration, deadlock-free stock deduction, and refunds."""

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import NoReturn, TypedDict, cast

import httpx
from coupon_sdk import AsyncCouponClient, CouponConflictError, CouponUnavailableError
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.snowflake import SnowflakeGenerator
from app.models import (
    Address,
    CartItem,
    CouponOutbox,
    Order,
    OrderItem,
    PaymentRecord,
    Product,
    ProductReview,
    Refund,
)
from app.models.base import now_mysql_naive
from app.schemas import (
    CheckoutCouponOption,
    CheckoutPreviewRequest,
    CheckoutPreviewResponse,
    LowStockProductSummary,
    MerchantDashboardResponse,
    OpsStatusResponse,
    OrderCreateRequest,
    OrderItemResponse,
    OrderResponse,
    OrderShipRequest,
    PaymentCallbackRequest,
    PaymentCallbackResponse,
    PaymentChannel,
    PaymentCreateRequest,
    PaymentRecordResponse,
    RefundCreateRequest,
    RefundDecisionRequest,
    RefundResponse,
)
from app.services.outbox import dispatch_outbox_event, outbox_initial_retry_at

logger = get_logger(__name__)
CENT = Decimal("0.01")
# The persisted pending-refund state is REFUND_REQUESTED; REFUNDING is kept as an
# accepted paid status for API compatibility with the documented GMV contract.
_GMV_ORDER_STATUSES: tuple[str, ...] = (
    "PAID",
    "SHIPPED",
    "COMPLETED",
    "REFUNDING",
    "REFUND_REQUESTED",
)


class OrderConflictError(RuntimeError):
    """Raised on stock exhaustion, invalid order state transition, or coupon conflict."""


class CouponDegradeRequiredError(RuntimeError):
    """Raised when coupon-hub is unavailable and `allow_coupon_degrade` is False."""


class _ItemSnapshot(TypedDict):
    product_id: int
    image_url_snapshot: str | None
    title: str
    unit_price: Decimal
    quantity: int
    subtotal: Decimal


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


async def close_expired_order_now(session: AsyncSession, order_id: int, now: datetime) -> bool:
    """Atomically close one expired CREATED order and release its reservations."""
    try:
        result = await session.execute(
            update(Order)
            .where(
                Order.id == order_id,
                Order.status == "CREATED",
                Order.expires_at <= now,
            )
            .values(status="TIMEOUT_CLOSED", closed_at=now, updated_at=now)
        )
        if getattr(result, "rowcount", 0) != 1:
            await session.rollback()
            return False
        row = (
            await session.execute(
                select(Order.user_id, Order.coupon_id).where(Order.id == order_id)
            )
        ).one_or_none()
        if row is None:
            raise RuntimeError(f"order {order_id} vanished after claim")
        user_id, coupon_id = row[0], row[1]
        items = (
            await session.scalars(
                select(OrderItem)
                .where(OrderItem.order_id == order_id)
                .order_by(OrderItem.product_id.asc())
            )
        ).all()
        for item in items:
            await session.execute(
                update(Product)
                .where(Product.id == item.product_id)
                .values(stock=Product.stock + item.quantity)
            )
        if coupon_id is not None:
            session.add(
                CouponOutbox(
                    order_id=order_id,
                    user_id=user_id,
                    coupon_id=coupon_id,
                    action="RELEASE",
                    next_retry_at=outbox_initial_retry_at(now),
                )
            )
        await session.execute(
            update(PaymentRecord)
            .where(
                PaymentRecord.order_id == order_id,
                PaymentRecord.status == "PENDING",
            )
            .values(status="CLOSED", updated_at=now)
        )
        await session.commit()
        return True
    except Exception:
        await session.rollback()
        raise


class OrderService:
    """Orchestrates checkout preview, TCC order creation, payment, cancellation, and refunds."""

    def __init__(
        self,
        coupon_client: AsyncCouponClient,
        id_gen: SnowflakeGenerator,
        settings: Settings | None = None,
    ) -> None:
        self._coupons = coupon_client
        self._id_gen = id_gen
        self._settings = settings or get_settings()

    async def preview_checkout(
        self, session: AsyncSession, *, user_id: int, req: CheckoutPreviewRequest
    ) -> CheckoutPreviewResponse:
        """Compute the live cart total for a shop and preview usable coupons."""
        shop_number = int(req.shop_number)
        rows = await self._load_cart_items(
            session, user_id=user_id, shop_number=shop_number, product_ids=req.product_ids
        )
        _snapshots, original_amount = self._snapshot_items(rows)
        try:
            preview = await self._coupons.preview(str(user_id), str(shop_number), original_amount)
        except CouponUnavailableError:
            logger.warning(
                "checkout_preview_coupon_unavailable",
                user_id=user_id,
                shop_number=shop_number,
            )
            return CheckoutPreviewResponse(
                shop_number=str(shop_number),
                original_amount=original_amount,
                coupon_service_available=False,
                degraded_hint="coupon service unavailable; checkout proceeds at original price",
                available_coupons=[],
                best_coupon_id=None,
                payable_amount=original_amount,
            )
        options = [
            CheckoutCouponOption(
                coupon_id=coupon.coupon_id,
                template_id=coupon.template_id,
                discount_amount=coupon.discount_amount,
                payable_amount=coupon.payable_amount,
            )
            for coupon in preview.available_coupons
        ]
        return CheckoutPreviewResponse(
            shop_number=str(shop_number),
            original_amount=original_amount,
            coupon_service_available=True,
            degraded_hint=None,
            available_coupons=options,
            best_coupon_id=preview.best_coupon_id,
            payable_amount=preview.payable_amount,
        )

    async def create_order(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        idempotency_key: str,
        req: OrderCreateRequest,
    ) -> OrderResponse:
        """Create an order with DB idempotency, TCC coupon lock, and optimistic stock deduction."""
        existing = await session.scalar(
            select(Order).where(Order.user_id == user_id, Order.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return await self._order_to_response(session, existing)
        shop_number = int(req.shop_number)
        rows = await self._load_cart_items(
            session, user_id=user_id, shop_number=shop_number, product_ids=req.product_ids
        )
        snapshots, original_amount = self._snapshot_items(rows)
        address = await session.get(Address, int(req.address_id))
        if address is None or address.user_id != user_id:
            raise OrderConflictError("shipping address not found")
        shipping_snapshot = {
            "address_id": str(address.id),
            "receiver_name": address.receiver_name,
            "phone": address.phone,
            "province": address.province,
            "city": address.city,
            "detail": address.detail,
        }
        order_id = self._id_gen.next_id()
        coupon_id = int(req.coupon_id) if req.coupon_id is not None else None
        discount_amount = Decimal("0.00")
        coupon_degraded = False
        coupon_locked = False
        if coupon_id is not None:
            try:
                preview = await self._coupons.preview(
                    str(user_id), str(shop_number), original_amount
                )
            except CouponUnavailableError as exc:
                if not req.allow_coupon_degrade:
                    raise CouponDegradeRequiredError(
                        "coupon service unavailable; retry or allow coupon degrade"
                    ) from exc
                coupon_degraded = True
                coupon_id = None
                logger.warning(
                    "order_create_coupon_preview_degraded",
                    user_id=user_id,
                    shop_number=shop_number,
                )
            else:
                option = next(
                    (
                        item
                        for item in preview.available_coupons
                        if item.coupon_id == str(coupon_id)
                    ),
                    None,
                )
                if option is None:
                    raise OrderConflictError("selected coupon is not usable for this order")
                discount_amount = _money(option.discount_amount)
                try:
                    await self._coupons.lock(
                        str(user_id), str(coupon_id), str(order_id), original_amount
                    )
                except CouponConflictError as exc:
                    raise OrderConflictError(f"coupon conflict: {exc}") from exc
                except CouponUnavailableError as exc:
                    if not req.allow_coupon_degrade:
                        raise CouponDegradeRequiredError(
                            "coupon service unavailable; retry or allow coupon degrade"
                        ) from exc
                    coupon_degraded = True
                    coupon_id = None
                    discount_amount = Decimal("0.00")
                    logger.warning(
                        "order_create_coupon_lock_degraded",
                        user_id=user_id,
                        shop_number=shop_number,
                    )
                else:
                    coupon_locked = True
        if (
            req.coupon_id is None
            and req.allow_coupon_degrade
            and not await self._probe_coupon_hub_health()
        ):
            coupon_degraded = True
        payable_amount = _money(original_amount - discount_amount)
        now = now_mysql_naive()
        expires_at = now + timedelta(minutes=self._settings.order_expire_minutes)
        purchased_ids = [snapshot["product_id"] for snapshot in snapshots]
        await session.rollback()
        try:
            for snapshot in sorted(snapshots, key=lambda item: item["product_id"]):
                result = await session.execute(
                    update(Product)
                    .where(
                        Product.id == snapshot["product_id"],
                        Product.shop_number == shop_number,
                        Product.status == 1,
                        Product.stock >= snapshot["quantity"],
                    )
                    .values(stock=Product.stock - snapshot["quantity"])
                )
                if getattr(result, "rowcount", 0) != 1:
                    raise OrderConflictError(
                        f"insufficient stock for product {snapshot['product_id']}"
                    )
            order = Order(
                id=order_id,
                user_id=user_id,
                shop_number=shop_number,
                idempotency_key=idempotency_key,
                status="CREATED",
                original_amount=original_amount,
                discount_amount=discount_amount,
                payable_amount=payable_amount,
                coupon_id=coupon_id,
                coupon_degraded=coupon_degraded,
                shipping_snapshot=shipping_snapshot,
                expires_at=expires_at,
            )
            session.add(order)
            session.add_all(
                [
                    OrderItem(
                        order_id=order_id,
                        product_id=snapshot["product_id"],
                        image_url_snapshot=snapshot["image_url_snapshot"],
                        title_snapshot=snapshot["title"],
                        unit_price_snapshot=snapshot["unit_price"],
                        quantity=snapshot["quantity"],
                        subtotal=snapshot["subtotal"],
                    )
                    for snapshot in snapshots
                ]
            )
            await session.execute(
                delete(CartItem).where(
                    CartItem.user_id == user_id, CartItem.product_id.in_(purchased_ids)
                )
            )
            await session.commit()
        except IntegrityError:
            await session.rollback()
            if coupon_locked and coupon_id is not None:
                await self._release_coupon_safely(
                    user_id=user_id, coupon_id=coupon_id, order_id=order_id
                )
            existing = await session.scalar(
                select(Order).where(
                    Order.user_id == user_id, Order.idempotency_key == idempotency_key
                )
            )
            if existing is not None:
                return await self._order_to_response(session, existing)
            raise OrderConflictError("order idempotency key already in use") from None
        except Exception:
            await session.rollback()
            if coupon_locked and coupon_id is not None:
                await self._release_coupon_safely(
                    user_id=user_id, coupon_id=coupon_id, order_id=order_id
                )
            raise
        persisted_order = await session.get(Order, order_id, populate_existing=True)
        if persisted_order is None:
            raise OrderConflictError("order was not persisted")
        logger.info(
            "order_created",
            order_id=order_id,
            user_id=user_id,
            shop_number=shop_number,
            coupon_degraded=coupon_degraded,
        )
        return await self._order_to_response(session, persisted_order)

    async def get_order(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> OrderResponse:
        """Return one owned order, closing it immediately when its countdown expired."""
        now = now_mysql_naive()
        order = await session.scalar(
            select(Order).where(Order.id == order_id, Order.user_id == user_id)
        )
        if order is None:
            raise OrderConflictError("order not found")
        if order.status == "CREATED" and order.expires_at <= now:
            owned_order_id = order.id
            closed = await close_expired_order_now(session, owned_order_id, now)
            if closed:
                await self._dispatch_release_outbox_for_order(session, owned_order_id)
            refreshed = await session.get(Order, owned_order_id, populate_existing=True)
            if refreshed is None:
                raise OrderConflictError("order not found")
            order = refreshed
        return await self._order_to_response(session, order)

    async def pay_order(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> OrderResponse:
        """Claim a `CREATED` order as `PAID` atomically, write REDEEM outbox, then dispatch."""
        now = now_mysql_naive()
        outbox_id: int | None = None
        try:
            result = await session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.user_id == user_id,
                    Order.status == "CREATED",
                    Order.expires_at > now,
                )
                .values(status="PAID", paid_at=now, updated_at=now)
            )
            if getattr(result, "rowcount", 0) != 1:
                await self._raise_pay_claim_error(
                    session, user_id=user_id, order_id=order_id, now=now
                )
            row = (
                await session.execute(select(Order.coupon_id).where(Order.id == order_id))
            ).one_or_none()
            if row is None:
                raise OrderConflictError("order not found")
            coupon_id = row[0]
            await self._increase_order_sales(session, order_id)
            if coupon_id is not None:
                outbox = CouponOutbox(
                    order_id=order_id,
                    user_id=user_id,
                    coupon_id=coupon_id,
                    action="REDEEM",
                    next_retry_at=outbox_initial_retry_at(now),
                )
                session.add(outbox)
                await session.flush()
                outbox_id = outbox.id
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        if outbox_id is not None:
            await self._dispatch_eagerly(session, outbox_id)
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None:
            raise OrderConflictError("order not found")
        logger.info("order_paid", order_id=order_id, user_id=user_id)
        return await self._order_to_response(session, order)

    async def create_payment(
        self, session: AsyncSession, *, user_id: int, req: PaymentCreateRequest
    ) -> PaymentRecordResponse:
        """Create a new PENDING payment attempt for an owned, unexpired CREATED order."""
        order_id = int(req.order_id)
        order = await session.scalar(
            select(Order).where(Order.id == order_id, Order.user_id == user_id).with_for_update()
        )
        if order is None:
            raise OrderConflictError("order not found")
        now = now_mysql_naive()
        if order.status == "CREATED" and order.expires_at <= now:
            closed = await close_expired_order_now(session, order_id, now)
            if closed:
                await self._dispatch_release_outbox_for_order(session, order_id)
            raise OrderConflictError("order has expired and has been closed")
        if order.status != "CREATED":
            raise OrderConflictError(f"order cannot be paid in status {order.status}")
        payment_id = self._id_gen.next_id()
        try:
            await session.execute(
                update(PaymentRecord)
                .where(
                    PaymentRecord.order_id == order_id,
                    PaymentRecord.status == "PENDING",
                )
                .values(status="CLOSED", updated_at=now)
            )
            session.add(
                PaymentRecord(
                    id=payment_id,
                    order_id=order_id,
                    user_id=user_id,
                    channel=req.channel,
                    amount=order.payable_amount,
                    status="PENDING",
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        persisted = await session.get(PaymentRecord, payment_id, populate_existing=True)
        if persisted is None:
            raise OrderConflictError("payment was not persisted")
        logger.info(
            "payment_created",
            payment_id=payment_id,
            order_id=order_id,
            channel=req.channel,
        )
        return self._build_payment_response(persisted)

    async def list_order_payments(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> list[PaymentRecordResponse]:
        """Return payment attempts for an owned order, newest first."""
        owned_order_id = await session.scalar(
            select(Order.id).where(Order.id == order_id, Order.user_id == user_id)
        )
        if owned_order_id is None:
            raise OrderConflictError("order not found")
        payments = (
            await session.scalars(
                select(PaymentRecord)
                .where(
                    PaymentRecord.order_id == order_id,
                    PaymentRecord.user_id == user_id,
                )
                .order_by(PaymentRecord.id.desc())
            )
        ).all()
        return [self._build_payment_response(payment) for payment in payments]

    async def handle_payment_callback(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        payment_id: int,
        req: PaymentCallbackRequest,
    ) -> PaymentCallbackResponse:
        """Apply a simulated payment callback with DB-backed idempotency and atomic settlement."""
        replay = await self._existing_callback_replay(
            session, payment_id=payment_id, user_id=user_id, callback_id=req.callback_id
        )
        if replay is not None:
            return replay
        payment = await session.get(PaymentRecord, payment_id, populate_existing=True)
        if payment is None or payment.user_id != user_id:
            raise OrderConflictError("payment not found")
        order = await session.get(Order, payment.order_id, populate_existing=True)
        if order is None or order.user_id != user_id:
            raise OrderConflictError("order not found")
        if payment.status != "PENDING":
            if payment.status == "SUCCESS" and order.status == "PAID" and req.outcome == "SUCCESS":
                return PaymentCallbackResponse(
                    payment=self._build_payment_response(payment),
                    order=await self._order_to_response(session, order),
                    idempotent_replay=True,
                )
            raise OrderConflictError(f"payment is already {payment.status}")

        now = now_mysql_naive()
        order_id = payment.order_id
        if req.outcome == "FAILED":
            try:
                result = await session.execute(
                    update(PaymentRecord)
                    .where(
                        PaymentRecord.id == payment_id,
                        PaymentRecord.user_id == user_id,
                        PaymentRecord.status == "PENDING",
                    )
                    .values(
                        status="FAILED",
                        callback_id=req.callback_id,
                        failure_reason=req.failure_reason,
                        updated_at=now,
                    )
                )
                if getattr(result, "rowcount", 0) != 1:
                    await session.rollback()
                    replay = await self._existing_callback_replay(
                        session,
                        payment_id=payment_id,
                        user_id=user_id,
                        callback_id=req.callback_id,
                    )
                    if replay is not None:
                        return replay
                    raise OrderConflictError("payment is no longer pending")
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                replay = await self._existing_callback_replay(
                    session,
                    payment_id=payment_id,
                    user_id=user_id,
                    callback_id=req.callback_id,
                )
                if replay is not None:
                    return replay
                raise OrderConflictError("callback_id is already in use") from exc
            except Exception:
                await session.rollback()
                raise
            updated_payment = await session.get(PaymentRecord, payment_id, populate_existing=True)
            updated_order = await session.get(Order, order_id, populate_existing=True)
            if updated_payment is None or updated_order is None:
                raise OrderConflictError("payment or order not found")
            logger.info("payment_failed", payment_id=payment_id, order_id=order_id)
            return PaymentCallbackResponse(
                payment=self._build_payment_response(updated_payment),
                order=await self._order_to_response(session, updated_order),
                idempotent_replay=False,
            )

        outbox_id: int | None = None
        try:
            order_result = await session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.user_id == user_id,
                    Order.status == "CREATED",
                    Order.expires_at > now,
                )
                .values(status="PAID", paid_at=now, updated_at=now)
            )
            if getattr(order_result, "rowcount", 0) == 1:
                payment_result = await session.execute(
                    update(PaymentRecord)
                    .where(
                        PaymentRecord.id == payment_id,
                        PaymentRecord.user_id == user_id,
                        PaymentRecord.status == "PENDING",
                    )
                    .values(
                        status="SUCCESS",
                        callback_id=req.callback_id,
                        paid_at=now,
                        updated_at=now,
                    )
                )
                if getattr(payment_result, "rowcount", 0) != 1:
                    raise OrderConflictError("payment is no longer pending")
                await session.execute(
                    update(PaymentRecord)
                    .where(
                        PaymentRecord.order_id == order_id,
                        PaymentRecord.id != payment_id,
                        PaymentRecord.status == "PENDING",
                    )
                    .values(status="CLOSED", updated_at=now)
                )
                await self._increase_order_sales(session, order_id)
                coupon_id = await session.scalar(
                    select(Order.coupon_id).where(Order.id == order_id)
                )
                if coupon_id is not None:
                    outbox = CouponOutbox(
                        order_id=order_id,
                        user_id=user_id,
                        coupon_id=coupon_id,
                        action="REDEEM",
                        next_retry_at=outbox_initial_retry_at(now),
                    )
                    session.add(outbox)
                    await session.flush()
                    outbox_id = outbox.id
                await session.commit()
            else:
                await session.rollback()
                return await self._handle_lost_success_claim(
                    session,
                    payment_id=payment_id,
                    order_id=order_id,
                    user_id=user_id,
                    now=now_mysql_naive(),
                )
        except IntegrityError as exc:
            await session.rollback()
            replay = await self._existing_callback_replay(
                session,
                payment_id=payment_id,
                user_id=user_id,
                callback_id=req.callback_id,
            )
            if replay is not None:
                return replay
            raise OrderConflictError("callback_id is already in use") from exc
        except Exception:
            await session.rollback()
            raise
        if outbox_id is not None:
            await self._dispatch_eagerly(session, outbox_id)
        persisted_payment = await session.get(PaymentRecord, payment_id, populate_existing=True)
        persisted_order = await session.get(Order, order_id, populate_existing=True)
        if persisted_payment is None or persisted_order is None:
            raise OrderConflictError("payment or order not found")
        logger.info("payment_succeeded", payment_id=payment_id, order_id=order_id)
        return PaymentCallbackResponse(
            payment=self._build_payment_response(persisted_payment),
            order=await self._order_to_response(session, persisted_order),
            idempotent_replay=False,
        )

    async def cancel_order(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> OrderResponse:
        """Cancel an unshipped order atomically and restore stock once.

        CREATED cancellations release a locked coupon through the outbox; PAID
        cancellations keep the already-redeemed coupon without a RELEASE event.
        """
        now = now_mysql_naive()
        outbox_id: int | None = None
        claimed_created = False
        try:
            result = await session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.user_id == user_id,
                    Order.status == "CREATED",
                )
                .values(status="CANCELLED", closed_at=now, updated_at=now)
            )
            claimed_created = getattr(result, "rowcount", 0) == 1
            if not claimed_created:
                paid_result = await session.execute(
                    update(Order)
                    .where(
                        Order.id == order_id,
                        Order.user_id == user_id,
                        Order.status == "PAID",
                    )
                    .values(status="CANCELLED", closed_at=now, updated_at=now)
                )
                if getattr(paid_result, "rowcount", 0) != 1:
                    await self._raise_cancel_claim_error(
                        session, user_id=user_id, order_id=order_id
                    )
            await self._restore_order_stock(session, order_id)
            if not claimed_created:
                await self._decrease_order_sales(session, order_id)
            if claimed_created:
                await session.execute(
                    update(PaymentRecord)
                    .where(
                        PaymentRecord.order_id == order_id,
                        PaymentRecord.status == "PENDING",
                    )
                    .values(status="CLOSED", updated_at=now)
                )
                row = (
                    await session.execute(select(Order.coupon_id).where(Order.id == order_id))
                ).one_or_none()
                if row is None:
                    raise OrderConflictError("order not found")
                coupon_id = row[0]
                if coupon_id is not None:
                    outbox = CouponOutbox(
                        order_id=order_id,
                        user_id=user_id,
                        coupon_id=coupon_id,
                        action="RELEASE",
                        next_retry_at=outbox_initial_retry_at(now),
                    )
                    session.add(outbox)
                    await session.flush()
                    outbox_id = outbox.id
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        if outbox_id is not None:
            await self._dispatch_eagerly(session, outbox_id)
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None:
            raise OrderConflictError("order not found")
        logger.info("order_cancelled", order_id=order_id, user_id=user_id)
        return await self._order_to_response(session, order)

    async def ship_order(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        order_id: int,
        req: OrderShipRequest,
    ) -> OrderResponse:
        """Ship one PAID order atomically, scoped to the merchant's own shop."""
        now = now_mysql_naive()
        try:
            result = await session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.shop_number == merchant_shop_number,
                    Order.status == "PAID",
                )
                .values(
                    status="SHIPPED",
                    shipping_carrier=req.shipping_carrier,
                    tracking_no=req.tracking_no,
                    shipped_at=now,
                    updated_at=now,
                )
            )
            if getattr(result, "rowcount", 0) != 1:
                raise OrderConflictError("order is not shippable in its current state")
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None:
            raise OrderConflictError("order not found")
        logger.info("order_shipped", order_id=order_id, shop_number=merchant_shop_number)
        return await self._order_to_response(session, order)

    async def confirm_receipt(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> OrderResponse:
        """Complete one SHIPPED order atomically when it belongs to the buyer."""
        now = now_mysql_naive()
        try:
            result = await session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.user_id == user_id,
                    Order.status == "SHIPPED",
                )
                .values(status="COMPLETED", completed_at=now, updated_at=now)
            )
            if getattr(result, "rowcount", 0) != 1:
                raise OrderConflictError("order is not deliverable in its current state")
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None:
            raise OrderConflictError("order not found")
        logger.info("order_completed", order_id=order_id, user_id=user_id)
        return await self._order_to_response(session, order)

    async def list_merchant_orders(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        status: str | None = None,
        limit: int = 50,
    ) -> list[OrderResponse]:
        """Return recent orders for one shop, optionally filtered by exact status."""
        stmt = select(Order).where(Order.shop_number == merchant_shop_number)
        if status is not None:
            if status in ("CLOSED", "TIMEOUT_CLOSED"):
                stmt = stmt.where(Order.status.in_(("CLOSED", "TIMEOUT_CLOSED")))
            else:
                stmt = stmt.where(Order.status == status)
        orders = (await session.scalars(stmt.order_by(Order.id.desc()).limit(limit))).all()
        if not orders:
            return []
        order_ids = [order.id for order in orders]
        items = (
            await session.scalars(
                select(OrderItem)
                .where(OrderItem.order_id.in_(order_ids))
                .order_by(OrderItem.id.asc())
            )
        ).all()
        grouped: dict[int, list[OrderItem]] = {}
        for item in items:
            grouped.setdefault(item.order_id, []).append(item)
        review_ratings = await self._review_ratings(session, order_ids)
        return [
            self._build_order_response(order, grouped.get(order.id, []), review_ratings)
            for order in orders
        ]

    async def request_refund(
        self, session: AsyncSession, *, user_id: int, order_id: int, req: RefundCreateRequest
    ) -> RefundResponse:
        """Claim a PAID, SHIPPED, or COMPLETED order for after-sales review."""
        now = now_mysql_naive()
        try:
            result = await session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.user_id == user_id,
                    Order.status.in_(("PAID", "SHIPPED", "COMPLETED")),
                )
                .values(status="REFUND_REQUESTED", updated_at=now)
            )
            if getattr(result, "rowcount", 0) != 1:
                await self._raise_refund_request_error(session, user_id=user_id, order_id=order_id)
            row = (
                await session.execute(
                    select(Order.shop_number, Order.payable_amount).where(Order.id == order_id)
                )
            ).one_or_none()
            if row is None:
                raise OrderConflictError("order not found")
            shop_number, payable_amount = row[0], row[1]
            existing = await session.scalar(select(Refund.id).where(Refund.order_id == order_id))
            if existing is not None:
                raise OrderConflictError("refund already requested for this order")
            refund = Refund(
                order_id=order_id,
                user_id=user_id,
                shop_number=shop_number,
                refund_amount=payable_amount,
                reason=req.reason,
                status="PENDING",
            )
            session.add(refund)
            await session.flush()
            refund_id = refund.id
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        persisted_refund = await session.get(Refund, refund_id, populate_existing=True)
        if persisted_refund is None:
            raise OrderConflictError("refund was not persisted")
        logger.info("refund_requested", refund_id=refund_id, order_id=order_id)
        return self._build_refund_response(persisted_refund)

    async def decide_refund(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        refund_id: int,
        req: RefundDecisionRequest,
    ) -> RefundResponse:
        """Claim a pending refund atomically, then transition its order and restore stock."""
        now = now_mysql_naive()
        refund_status = "REFUNDED" if req.approve else "REJECTED"
        try:
            result = await session.execute(
                update(Refund)
                .where(
                    Refund.id == refund_id,
                    Refund.shop_number == merchant_shop_number,
                    Refund.status == "PENDING",
                )
                .values(
                    status=refund_status,
                    merchant_note=req.merchant_note or None,
                    updated_at=now,
                )
            )
            if getattr(result, "rowcount", 0) != 1:
                await self._raise_refund_decision_error(
                    session, merchant_shop_number=merchant_shop_number, refund_id=refund_id
                )
            row = (
                await session.execute(select(Refund.order_id).where(Refund.id == refund_id))
            ).one_or_none()
            if row is None:
                raise OrderConflictError("refund not found")
            order_id = row[0]
            order_values: dict[str, object] = {"updated_at": now}
            if req.approve:
                order_values["status"] = "REFUNDED"
                order_values["closed_at"] = now
            else:
                order = await session.get(Order, order_id, populate_existing=True)
                if order is None:
                    raise OrderConflictError("order not found")
                if order.completed_at is not None:
                    order_values["status"] = "COMPLETED"
                elif order.shipped_at is not None:
                    order_values["status"] = "SHIPPED"
                else:
                    order_values["status"] = "PAID"
            order_result = await session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == "REFUND_REQUESTED")
                .values(**order_values)
            )
            if getattr(order_result, "rowcount", 0) != 1:
                raise OrderConflictError("order is not awaiting a refund decision")
            if req.approve:
                await self._restore_order_stock(session, order_id)
                await self._decrease_order_sales(session, order_id)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        persisted_refund = await session.get(Refund, refund_id, populate_existing=True)
        if persisted_refund is None:
            raise OrderConflictError("refund not found")
        logger.info(
            "refund_decided",
            refund_id=refund_id,
            approved=req.approve,
            shop_number=merchant_shop_number,
        )
        return self._build_refund_response(persisted_refund)

    async def list_orders(
        self, session: AsyncSession, *, user_id: int, limit: int = 50
    ) -> list[OrderResponse]:
        """Return the buyer's most recent orders with immutable line-item snapshots."""
        orders = (
            await session.scalars(
                select(Order).where(Order.user_id == user_id).order_by(Order.id.desc()).limit(limit)
            )
        ).all()
        if not orders:
            return []
        order_ids = [order.id for order in orders]
        items = (
            await session.scalars(
                select(OrderItem)
                .where(OrderItem.order_id.in_(order_ids))
                .order_by(OrderItem.id.asc())
            )
        ).all()
        grouped: dict[int, list[OrderItem]] = {}
        for item in items:
            grouped.setdefault(item.order_id, []).append(item)
        review_ratings = await self._review_ratings(session, order_ids)
        return [
            self._build_order_response(order, grouped.get(order.id, []), review_ratings)
            for order in orders
        ]

    async def list_merchant_refunds(
        self, session: AsyncSession, *, merchant_shop_number: int, limit: int = 50
    ) -> list[RefundResponse]:
        """Return pending refund requests scoped to the merchant's shop."""
        refunds = (
            await session.scalars(
                select(Refund)
                .where(
                    Refund.shop_number == merchant_shop_number,
                    Refund.status == "PENDING",
                )
                .order_by(Refund.id.desc())
                .limit(limit)
            )
        ).all()
        return [self._build_refund_response(refund) for refund in refunds]

    async def get_merchant_dashboard(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        low_stock_threshold: int = 10,
    ) -> MerchantDashboardResponse:
        """Aggregate one shop's daily GMV, pending work, and active low-stock alerts."""
        now = now_mysql_naive()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow_start = today_start + timedelta(days=1)

        gmv_sum, gmv_order_count = (
            await session.execute(
                select(func.sum(Order.payable_amount), func.count(Order.id)).where(
                    Order.shop_number == merchant_shop_number,
                    Order.paid_at >= today_start,
                    Order.paid_at < tomorrow_start,
                    Order.status.in_(_GMV_ORDER_STATUSES),
                )
            )
        ).one()
        today_gmv = _money(Decimal(str(gmv_sum))) if gmv_sum is not None else Decimal("0.00")

        pending_shipment_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Order)
                .where(
                    Order.shop_number == merchant_shop_number,
                    Order.status == "PAID",
                )
            )
            or 0
        )
        pending_refund_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Refund)
                .where(
                    Refund.shop_number == merchant_shop_number,
                    Refund.status == "PENDING",
                )
            )
            or 0
        )

        active_shop_products = (
            Product.shop_number == merchant_shop_number,
            Product.status == 1,
        )
        low_stock_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Product)
                .where(*active_shop_products, Product.stock <= low_stock_threshold)
            )
            or 0
        )
        out_of_stock_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Product)
                .where(*active_shop_products, Product.stock == 0)
            )
            or 0
        )
        low_stock_rows = (
            await session.execute(
                select(Product.id, Product.title, Product.stock)
                .where(*active_shop_products, Product.stock <= low_stock_threshold)
                .order_by(Product.stock.asc(), Product.id.asc())
                .limit(5)
            )
        ).all()
        return MerchantDashboardResponse(
            shop_number=str(merchant_shop_number),
            today_gmv=today_gmv,
            today_paid_order_count=int(gmv_order_count or 0),
            pending_shipment_count=pending_shipment_count,
            pending_refund_count=pending_refund_count,
            low_stock_threshold=low_stock_threshold,
            low_stock_count=low_stock_count,
            out_of_stock_count=out_of_stock_count,
            low_stock_products=[
                LowStockProductSummary(id=str(row[0]), title=str(row[1]), stock=int(row[2]))
                for row in low_stock_rows
            ],
            server_time=now,
        )

    async def ops_status(self, session: AsyncSession) -> OpsStatusResponse:
        """Probe coupon-hub health and aggregate degraded orders and outbox counters."""
        coupon_hub_available = await self._probe_coupon_hub_health()
        degraded_orders = int(
            await session.scalar(
                select(func.count()).select_from(Order).where(Order.coupon_degraded.is_(True))
            )
            or 0
        )
        rows = (
            await session.execute(
                select(CouponOutbox.status, func.count()).group_by(CouponOutbox.status)
            )
        ).all()
        outbox_counts = {"PENDING": 0, "DONE": 0, "DEAD": 0}
        for status, count in rows:
            outbox_counts[str(status)] = int(count)
        return OpsStatusResponse(
            coupon_hub_available=coupon_hub_available,
            coupon_service_available=coupon_hub_available,
            degraded_orders=degraded_orders,
            outbox_counts=outbox_counts,
            coupon_public_url=self._settings.resolved_coupon_public_url,
        )

    async def _probe_coupon_hub_health(self) -> bool:
        url = f"{self._coupons.base_url}/api/v1/health"
        try:
            response = await self._coupons.client.get(
                url, timeout=self._settings.coupon_timeout_seconds
            )
        except (httpx.HTTPError, RuntimeError):
            logger.warning("coupon_hub_health_probe_failed", url=url)
            return False
        return 200 <= response.status_code < 300

    async def _raise_pay_claim_error(
        self, session: AsyncSession, *, user_id: int, order_id: int, now: datetime
    ) -> NoReturn:
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None or order.user_id != user_id:
            raise OrderConflictError("order not found")
        if order.status != "CREATED":
            raise OrderConflictError(f"order cannot be paid in status {order.status}")
        if order.expires_at <= now:
            raise OrderConflictError("order has expired")
        raise OrderConflictError("order cannot be paid in its current state")

    async def _raise_cancel_claim_error(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> NoReturn:
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None or order.user_id != user_id:
            raise OrderConflictError("order not found")
        raise OrderConflictError(f"order cannot be cancelled in status {order.status}")

    async def _raise_refund_request_error(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> NoReturn:
        order = await session.get(Order, order_id, populate_existing=True)
        if order is None or order.user_id != user_id:
            raise OrderConflictError("order not found")
        existing = await session.scalar(select(Refund.id).where(Refund.order_id == order_id))
        if existing is not None:
            raise OrderConflictError("refund already requested for this order")
        raise OrderConflictError(
            "refund is only available for PAID, SHIPPED, or COMPLETED orders "
            f"(current: {order.status})"
        )

    async def _raise_refund_decision_error(
        self, session: AsyncSession, *, merchant_shop_number: int, refund_id: int
    ) -> NoReturn:
        refund = await session.get(Refund, refund_id, populate_existing=True)
        if refund is None:
            raise OrderConflictError("refund not found")
        if refund.shop_number != merchant_shop_number:
            raise OrderConflictError("refund does not belong to this merchant")
        raise OrderConflictError(f"refund already {refund.status}")

    async def _existing_callback_replay(
        self,
        session: AsyncSession,
        *,
        payment_id: int,
        user_id: int,
        callback_id: str,
    ) -> PaymentCallbackResponse | None:
        existing = await session.scalar(
            select(PaymentRecord)
            .where(PaymentRecord.callback_id == callback_id)
            .execution_options(populate_existing=True)
        )
        if existing is None:
            return None
        if existing.id != payment_id or existing.user_id != user_id:
            raise OrderConflictError("callback_id already belongs to another payment")
        order = await session.get(Order, existing.order_id, populate_existing=True)
        if order is None or order.user_id != user_id:
            raise OrderConflictError("order not found")
        return PaymentCallbackResponse(
            payment=self._build_payment_response(existing),
            order=await self._order_to_response(session, order),
            idempotent_replay=True,
        )

    async def _handle_lost_success_claim(
        self,
        session: AsyncSession,
        *,
        payment_id: int,
        order_id: int,
        user_id: int,
        now: datetime,
    ) -> PaymentCallbackResponse:
        payment = await session.get(PaymentRecord, payment_id, populate_existing=True)
        order = await session.get(Order, order_id, populate_existing=True)
        if (
            payment is not None
            and payment.user_id == user_id
            and payment.status == "SUCCESS"
            and order is not None
            and order.user_id == user_id
            and order.status == "PAID"
        ):
            return PaymentCallbackResponse(
                payment=self._build_payment_response(payment),
                order=await self._order_to_response(session, order),
                idempotent_replay=True,
            )
        if (
            order is not None
            and order.user_id == user_id
            and order.status == "CREATED"
            and order.expires_at <= now
        ):
            closed = await close_expired_order_now(session, order_id, now)
            if closed:
                await self._dispatch_release_outbox_for_order(session, order_id)
                raise OrderConflictError("order has expired and payment was closed")
            order = await session.get(Order, order_id, populate_existing=True)
        if order is None or order.user_id != user_id:
            raise OrderConflictError("order not found")
        await session.execute(
            update(PaymentRecord)
            .where(
                PaymentRecord.id == payment_id,
                PaymentRecord.status == "PENDING",
            )
            .values(status="CLOSED", updated_at=now)
        )
        await session.commit()
        if order.status == "PAID":
            raise OrderConflictError("order has already been paid by another payment")
        raise OrderConflictError(f"order cannot be paid in status {order.status}")

    async def _dispatch_release_outbox_for_order(
        self, session: AsyncSession, order_id: int
    ) -> None:
        event_id = await session.scalar(
            select(CouponOutbox.id).where(
                CouponOutbox.order_id == order_id,
                CouponOutbox.action == "RELEASE",
            )
        )
        if event_id is not None:
            await self._dispatch_eagerly(session, int(event_id))

    async def _restore_order_stock(self, session: AsyncSession, order_id: int) -> None:
        items = (
            await session.scalars(
                select(OrderItem)
                .where(OrderItem.order_id == order_id)
                .order_by(OrderItem.product_id.asc())
            )
        ).all()
        for item in items:
            await session.execute(
                update(Product)
                .where(Product.id == item.product_id)
                .values(stock=Product.stock + item.quantity)
            )

    async def _order_product_quantities(
        self, session: AsyncSession, order_id: int
    ) -> list[tuple[int, int]]:
        rows = (
            await session.execute(
                select(OrderItem.product_id, func.sum(OrderItem.quantity))
                .where(OrderItem.order_id == order_id)
                .group_by(OrderItem.product_id)
                .order_by(OrderItem.product_id.asc())
            )
        ).all()
        return [(int(product_id), int(quantity)) for product_id, quantity in rows if quantity]

    async def _increase_order_sales(self, session: AsyncSession, order_id: int) -> None:
        for product_id, quantity in await self._order_product_quantities(session, order_id):
            await session.execute(
                update(Product)
                .where(Product.id == product_id)
                .values(sales_count=Product.sales_count + quantity)
            )

    async def _decrease_order_sales(self, session: AsyncSession, order_id: int) -> None:
        for product_id, quantity in await self._order_product_quantities(session, order_id):
            await session.execute(
                update(Product)
                .where(Product.id == product_id)
                .values(
                    sales_count=case(
                        (Product.sales_count >= quantity, Product.sales_count - quantity),
                        else_=0,
                    )
                )
            )

    async def _load_cart_items(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        shop_number: int,
        product_ids: list[str] | None,
    ) -> list[tuple[CartItem, Product]]:
        stmt = (
            select(CartItem, Product)
            .join(Product, Product.id == CartItem.product_id)
            .where(
                CartItem.user_id == user_id,
                CartItem.shop_number == shop_number,
                Product.shop_number == shop_number,
                Product.status == 1,
            )
        )
        if product_ids:
            stmt = stmt.where(CartItem.product_id.in_([int(pid) for pid in product_ids]))
        stmt = stmt.order_by(Product.id.asc())
        rows = (await session.execute(stmt)).all()
        if not rows:
            raise OrderConflictError("no purchasable cart items for this shop")
        if product_ids:
            returned = {int(product.id) for _cart, product in rows}
            missing = [int(pid) for pid in product_ids if int(pid) not in returned]
            if missing:
                raise OrderConflictError(f"selected products are not in the cart: {missing}")
        return [(row[0], row[1]) for row in rows]

    def _snapshot_items(
        self, rows: list[tuple[CartItem, Product]]
    ) -> tuple[list[_ItemSnapshot], Decimal]:
        snapshots: list[_ItemSnapshot] = []
        original_amount = Decimal("0.00")
        for cart, product in rows:
            subtotal = _money(product.price * cart.quantity)
            original_amount += subtotal
            snapshots.append(
                _ItemSnapshot(
                    product_id=product.id,
                    image_url_snapshot=product.image_url,
                    title=product.title,
                    unit_price=product.price,
                    quantity=cart.quantity,
                    subtotal=subtotal,
                )
            )
        return snapshots, _money(original_amount)

    @staticmethod
    async def _review_ratings(
        session: AsyncSession, order_ids: list[int]
    ) -> dict[tuple[int, int], int]:
        """Load review ratings for many orders in one query keyed by (order, product)."""
        if not order_ids:
            return {}
        rows = (
            await session.execute(
                select(
                    ProductReview.order_id, ProductReview.product_id, ProductReview.rating
                ).where(ProductReview.order_id.in_(order_ids))
            )
        ).all()
        return {(int(row[0]), int(row[1])): int(row[2]) for row in rows}

    async def _order_to_response(self, session: AsyncSession, order: Order) -> OrderResponse:
        items = (
            await session.scalars(
                select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id.asc())
            )
        ).all()
        review_ratings = await self._review_ratings(session, [order.id])
        return self._build_order_response(order, list(items), review_ratings)

    @staticmethod
    def _build_order_response(
        order: Order,
        items: list[OrderItem],
        review_ratings: dict[tuple[int, int], int],
    ) -> OrderResponse:
        return OrderResponse(
            order_id=str(order.id),
            user_id=str(order.user_id),
            shop_number=str(order.shop_number),
            status=order.status,
            original_amount=order.original_amount,
            discount_amount=order.discount_amount,
            payable_amount=order.payable_amount,
            coupon_id=str(order.coupon_id) if order.coupon_id is not None else None,
            coupon_degraded=order.coupon_degraded,
            shipping_snapshot=order.shipping_snapshot,
            expires_at=order.expires_at,
            paid_at=order.paid_at,
            closed_at=order.closed_at,
            shipping_carrier=order.shipping_carrier,
            tracking_no=order.tracking_no,
            shipped_at=order.shipped_at,
            completed_at=order.completed_at,
            created_at=order.created_at,
            server_time=now_mysql_naive(),
            items=[
                OrderItemResponse(
                    product_id=str(item.product_id),
                    image_url_snapshot=item.image_url_snapshot,
                    title_snapshot=item.title_snapshot,
                    unit_price_snapshot=item.unit_price_snapshot,
                    quantity=item.quantity,
                    subtotal=item.subtotal,
                    reviewed=(order.id, item.product_id) in review_ratings,
                    review_rating=review_ratings.get((order.id, item.product_id)),
                )
                for item in items
            ],
        )

    @staticmethod
    def _build_payment_response(payment: PaymentRecord) -> PaymentRecordResponse:
        return PaymentRecordResponse(
            payment_id=str(payment.id),
            order_id=str(payment.order_id),
            user_id=str(payment.user_id),
            channel=cast(PaymentChannel, payment.channel),
            amount=payment.amount,
            status=payment.status,
            callback_id=payment.callback_id,
            failure_reason=payment.failure_reason,
            paid_at=payment.paid_at,
            created_at=payment.created_at,
        )

    @staticmethod
    def _build_refund_response(refund: Refund) -> RefundResponse:
        return RefundResponse(
            refund_id=str(refund.id),
            order_id=str(refund.order_id),
            user_id=str(refund.user_id),
            shop_number=str(refund.shop_number),
            refund_amount=refund.refund_amount,
            reason=refund.reason,
            status=refund.status,
            merchant_note=refund.merchant_note,
        )

    async def _dispatch_eagerly(self, session: AsyncSession, event_id: int) -> None:
        try:
            await dispatch_outbox_event(session, self._coupons, self._settings, event_id=event_id)
        except Exception:
            await session.rollback()
            logger.exception("coupon_outbox_eager_dispatch_failed", event_id=event_id)

    async def _release_coupon_safely(self, *, user_id: int, coupon_id: int, order_id: int) -> None:
        try:
            await self._coupons.release(str(user_id), str(coupon_id), str(order_id))
        except Exception:
            logger.exception(
                "coupon_release_after_local_failure_failed",
                user_id=user_id,
                coupon_id=coupon_id,
                order_id=order_id,
            )

"""Order checkout, TCC coupon orchestration, deadlock-free stock deduction, and refunds."""

from coupon_sdk import AsyncCouponClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.snowflake import SnowflakeGenerator
from app.schemas import (
    CheckoutPreviewRequest,
    CheckoutPreviewResponse,
    OrderCreateRequest,
    OrderResponse,
    RefundCreateRequest,
    RefundDecisionRequest,
    RefundResponse,
)

logger = get_logger(__name__)


class OrderConflictError(RuntimeError):
    """Raised on stock exhaustion, invalid order state transition, or coupon conflict."""


class CouponDegradeRequiredError(RuntimeError):
    """Raised when coupon-hub is unavailable and `allow_coupon_degrade` is False."""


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
        """Compute live cart total for `shop_number` and preview usable coupons via coupon-sdk.

        TODO(phase-3): Fetch selected cart items, compute original_amount, call
            `self._coupons.preview()`, and gracefully degrade on `CouponUnavailableError`.
        """
        logger.info("order_preview_skeleton", user_id=user_id, shop_number=req.shop_number)
        raise NotImplementedError("OrderService.preview_checkout() will be implemented in Phase 3")

    async def create_order(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        idempotency_key: str,
        req: OrderCreateRequest,
    ) -> OrderResponse:
        """Create an order with DB idempotency, TCC coupon lock, and deadlock-free stock deduction.

        TODO(phase-3):
            1. Check existing `(user_id, idempotency_key)` in `t_order`.
            2. Generate Snowflake `order_id`; lock coupon via `coupon_sdk.lock()` if requested
               (handle `CouponConflictError` -> 409, `CouponUnavailableError` -> degrade or 503).
            3. Inside one MySQL transaction: sort items by `product_id ASC`, run optimistic-lock
               `UPDATE t_product SET stock = stock - :qty WHERE id = :pid AND stock >= :qty`,
               insert `t_order` + `t_order_item` (with immutable snapshots), clear cart items.
            4. On local DB failure after remote lock: immediately call `coupon_sdk.release()`.
        """
        logger.info(
            "order_create_skeleton",
            user_id=user_id,
            shop_number=req.shop_number,
            idempotency_key=idempotency_key,
        )
        raise NotImplementedError("OrderService.create_order() will be implemented in Phase 3")

    async def pay_order(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> OrderResponse:
        """Mark a non-expired `CREATED` order as `PAID`, write REDEEM outbox, and eagerly dispatch.

        TODO(phase-3): Single ACID transaction updates `t_order` + inserts `t_coupon_outbox`
            (`action='REDEEM'`), then eagerly calls `coupon_sdk.redeem()`.
        """
        logger.info("order_pay_skeleton", user_id=user_id, order_id=order_id)
        raise NotImplementedError("OrderService.pay_order() will be implemented in Phase 3")

    async def cancel_order(
        self, session: AsyncSession, *, user_id: int, order_id: int
    ) -> OrderResponse:
        """Cancel a `CREATED` order, restore SKU stock, write RELEASE outbox, and eagerly dispatch.

        TODO(phase-3): Single ACID transaction updates `t_order` -> `CANCELLED`, restores
            `t_product.stock`, inserts `t_coupon_outbox(action='RELEASE')`, then eagerly releases.
        """
        logger.info("order_cancel_skeleton", user_id=user_id, order_id=order_id)
        raise NotImplementedError("OrderService.cancel_order() will be implemented in Phase 3")

    async def request_refund(
        self, session: AsyncSession, *, user_id: int, order_id: int, req: RefundCreateRequest
    ) -> RefundResponse:
        """Submit buyer refund for a `PAID` order (refunds `payable_amount`, coupon not returned).

        TODO(phase-3): Transition `t_order` `PAID -> REFUND_REQUESTED` and create `t_refund`.
        """
        logger.info("order_refund_request_skeleton", user_id=user_id, order_id=order_id)
        raise NotImplementedError("OrderService.request_refund() will be implemented in Phase 3")

    async def decide_refund(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        refund_id: int,
        req: RefundDecisionRequest,
    ) -> RefundResponse:
        """Merchant approves (restores stock, marks `REFUNDED`) or rejects (`PAID`) a refund.

        TODO(phase-3): Enforce `refund.shop_number == merchant_shop_number` and update atomically.
        """
        logger.info(
            "order_refund_decide_skeleton",
            shop_number=merchant_shop_number,
            refund_id=refund_id,
            approve=req.approve,
        )
        raise NotImplementedError("OrderService.decide_refund() will be implemented in Phase 3")

"""In-process asyncio sweepers for order timeout closing and Transactional Outbox dispatch."""

import asyncio
from contextlib import suppress
from datetime import datetime

from coupon_sdk import AsyncCouponClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import DatabaseManager
from app.core.logging import get_logger
from app.models import CouponOutbox, Order, OrderItem, Product
from app.models.base import now_mysql_naive
from app.schemas import OutboxEventResponse
from app.services.outbox import dispatch_outbox_event, outbox_initial_retry_at

logger = get_logger(__name__)
BATCH_SIZE = 100


class BackgroundSweepers:
    """Hosts the order-timeout sweeper and coupon outbox retry dispatcher inside FastAPI."""

    def __init__(
        self,
        db: DatabaseManager,
        coupon_client: AsyncCouponClient,
        settings: Settings | None = None,
    ) -> None:
        self._db = db
        self._coupons = coupon_client
        self._settings = settings or get_settings()
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """Start periodic sweepers when enabled by configuration."""
        if not self._settings.enable_background_sweepers:
            return
        self._stop_event.clear()
        self._tasks = [
            asyncio.create_task(self._timeout_loop(), name="shop_order_timeout_sweeper"),
            asyncio.create_task(self._outbox_loop(), name="shop_coupon_outbox_dispatcher"),
        ]
        logger.info("shop_background_sweepers_started")

    async def stop(self) -> None:
        """Gracefully cancel and await both sweeper tasks on application shutdown."""
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        logger.info("shop_background_sweepers_stopped")

    async def sweep_expired_orders_once(self) -> int:
        """Close expired `CREATED` orders, restore SKU stock, and write `RELEASE` outbox events."""
        now = now_mysql_naive()
        last_id = 0
        closed_count = 0
        while True:
            async with self._db.sessionmaker() as session:
                order_ids = list(
                    (
                        await session.scalars(
                            select(Order.id)
                            .where(
                                Order.id > last_id,
                                Order.status == "CREATED",
                                Order.expires_at <= now,
                            )
                            .order_by(Order.id.asc())
                            .limit(BATCH_SIZE)
                        )
                    ).all()
                )
            if not order_ids:
                break
            for order_id in order_ids:
                if await self._close_expired_order(order_id, now):
                    closed_count += 1
            last_id = order_ids[-1]
            if len(order_ids) < BATCH_SIZE:
                break
        if closed_count:
            logger.info("expired_orders_closed", count=closed_count)
        return closed_count

    async def dispatch_outbox_once(self) -> int:
        """Dispatch due `PENDING` outbox events with exponential backoff until DONE/DEAD."""
        dispatched = 0
        last_id = 0
        while True:
            now = now_mysql_naive()
            async with self._db.sessionmaker() as session:
                event_ids = list(
                    (
                        await session.scalars(
                            select(CouponOutbox.id)
                            .where(
                                CouponOutbox.id > last_id,
                                CouponOutbox.status == "PENDING",
                                CouponOutbox.next_retry_at <= now,
                            )
                            .order_by(CouponOutbox.id.asc())
                            .limit(BATCH_SIZE)
                        )
                    ).all()
                )
            if not event_ids:
                break
            for event_id in event_ids:
                async with self._db.sessionmaker() as session:
                    try:
                        if await dispatch_outbox_event(
                            session, self._coupons, self._settings, event_id=event_id
                        ):
                            dispatched += 1
                    except Exception:
                        await session.rollback()
                        logger.exception("outbox_event_dispatch_failed", event_id=event_id)
            last_id = event_ids[-1]
            if len(event_ids) < BATCH_SIZE:
                break
        return dispatched

    async def list_outbox_events(
        self, session: AsyncSession, *, limit: int = 50
    ) -> list[OutboxEventResponse]:
        """Return the most recent outbox events for the ops observability endpoint."""
        events = (
            await session.scalars(
                select(CouponOutbox).order_by(CouponOutbox.id.desc()).limit(limit)
            )
        ).all()
        return [
            OutboxEventResponse(
                id=str(event.id),
                order_id=str(event.order_id),
                user_id=str(event.user_id),
                coupon_id=str(event.coupon_id),
                action=event.action,
                status=event.status,
                retry_count=event.retry_count,
                next_retry_at=event.next_retry_at,
                last_error=event.last_error,
            )
            for event in events
        ]

    async def _close_expired_order(self, order_id: int, now: datetime) -> bool:
        async with self._db.sessionmaker() as session:
            outbox_id: int | None = None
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
                logger.exception("expired_order_close_failed", order_id=order_id)
                return False
            if outbox_id is not None:
                try:
                    await dispatch_outbox_event(
                        session, self._coupons, self._settings, event_id=outbox_id
                    )
                except Exception:
                    await session.rollback()
                    logger.exception("expired_order_outbox_dispatch_failed", order_id=order_id)
        return True

    async def _timeout_loop(self) -> None:
        interval = self._settings.timeout_sweep_interval_seconds
        while not self._stop_event.is_set():
            try:
                await self.sweep_expired_orders_once()
            except Exception:
                logger.exception("order_timeout_sweep_failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)

    async def _outbox_loop(self) -> None:
        interval = self._settings.outbox_sweep_interval_seconds
        while not self._stop_event.is_set():
            try:
                await self.dispatch_outbox_once()
            except Exception:
                logger.exception("outbox_dispatch_failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)

"""In-process asyncio sweepers for order timeout closing and Transactional Outbox dispatch."""

import asyncio
from contextlib import suppress

from coupon_sdk import AsyncCouponClient

from app.core.config import Settings, get_settings
from app.core.database import DatabaseManager
from app.core.logging import get_logger

logger = get_logger(__name__)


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
        """Close expired `CREATED` orders, restore SKU stock, and insert `RELEASE` outbox events.

        TODO(phase-3): Cursor-paginated batch scan (`status='CREATED' AND expires_at < NOW()`),
            atomic close + stock restore + `t_coupon_outbox` insert.
        """
        return 0

    async def dispatch_outbox_once(self) -> int:
        """Dispatch due `PENDING` outbox events via `AsyncCouponClient` with exponential backoff.

        TODO(phase-3): Scan `t_coupon_outbox WHERE status='PENDING' AND next_retry_at <= NOW()`,
            call `redeem`/`release`, mark `DONE` on success or backoff / `DEAD` after max_retries.
        """
        return 0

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

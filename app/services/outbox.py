"""Transactional outbox dispatch helper shared by OrderService and BackgroundSweepers."""

from datetime import timedelta

from coupon_sdk import AsyncCouponClient, CouponServiceError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.models import CouponOutbox
from app.models.base import now_mysql_naive

logger = get_logger(__name__)

OUTBOX_BACKOFF_BASE_SECONDS = 5
OUTBOX_BACKOFF_MAX_SECONDS = 600
OUTBOX_ERROR_MAX_LENGTH = 500


def outbox_backoff_seconds(retry_count: int) -> float:
    """Return the exponential backoff delay for a 1-based retry count."""
    exponent = max(retry_count - 1, 0)
    delay = OUTBOX_BACKOFF_BASE_SECONDS * (2**exponent)
    return float(min(delay, OUTBOX_BACKOFF_MAX_SECONDS))


async def dispatch_outbox_event(
    session: AsyncSession,
    coupon_client: AsyncCouponClient,
    settings: Settings,
    *,
    event_id: int,
) -> bool:
    """Attempt one pending outbox event; return True when it reaches DONE."""
    event = await session.get(CouponOutbox, event_id, populate_existing=True)
    if event is None or event.status != "PENDING":
        return False
    now = now_mysql_naive()
    try:
        if event.action == "REDEEM":
            await coupon_client.redeem(
                str(event.user_id), str(event.coupon_id), str(event.order_id)
            )
        else:
            await coupon_client.release(
                str(event.user_id), str(event.coupon_id), str(event.order_id)
            )
    except CouponServiceError as exc:
        event.retry_count += 1
        event.last_error = str(exc)[:OUTBOX_ERROR_MAX_LENGTH]
        event.updated_at = now
        if event.retry_count >= settings.outbox_max_retries:
            event.status = "DEAD"
        else:
            event.next_retry_at = now + timedelta(seconds=outbox_backoff_seconds(event.retry_count))
        await session.commit()
        logger.warning(
            "coupon_outbox_dispatch_failed",
            event_id=event_id,
            action=event.action,
            retry_count=event.retry_count,
            status=event.status,
        )
        return False
    event.status = "DONE"
    event.last_error = None
    event.updated_at = now
    await session.commit()
    logger.info("coupon_outbox_dispatched", event_id=event_id, action=event.action)
    return True

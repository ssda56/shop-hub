"""Transactional outbox dispatch helper shared by OrderService and BackgroundSweepers."""

from datetime import datetime, timedelta

from coupon_sdk import AsyncCouponClient, CouponServiceError, CouponUnavailableError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.models import CouponOutbox
from app.models.base import now_mysql_naive

logger = get_logger(__name__)

OUTBOX_INITIAL_DELAY_SECONDS = 10
OUTBOX_BACKOFF_BASE_SECONDS = 5
OUTBOX_BACKOFF_MAX_SECONDS = 600
OUTBOX_ERROR_MAX_LENGTH = 500


def outbox_backoff_seconds(retry_count: int) -> float:
    """Return the exponential backoff delay for a 1-based retry count."""
    exponent = max(retry_count - 1, 0)
    delay = OUTBOX_BACKOFF_BASE_SECONDS * (2**exponent)
    return float(min(delay, OUTBOX_BACKOFF_MAX_SECONDS))


def outbox_initial_retry_at(now: datetime | None = None) -> datetime:
    """Return the initial next_retry_at, delayed to avoid eager/sweeper collisions."""
    base = now if now is not None else now_mysql_naive()
    return base + timedelta(seconds=OUTBOX_INITIAL_DELAY_SECONDS)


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
    action = event.action
    user_id = event.user_id
    coupon_id = event.coupon_id
    order_id = event.order_id
    retry_count = event.retry_count
    pending_guard = (CouponOutbox.id == event_id, CouponOutbox.status == "PENDING")
    try:
        if action == "REDEEM":
            await coupon_client.redeem(str(user_id), str(coupon_id), str(order_id))
        else:
            await coupon_client.release(str(user_id), str(coupon_id), str(order_id))
    except CouponUnavailableError as exc:
        retry_count += 1
        is_dead = retry_count >= settings.outbox_max_retries
        values: dict[str, object] = {
            "status": "DEAD" if is_dead else "PENDING",
            "retry_count": retry_count,
            "last_error": str(exc)[:OUTBOX_ERROR_MAX_LENGTH],
            "updated_at": now,
        }
        if not is_dead:
            values["next_retry_at"] = now + timedelta(seconds=outbox_backoff_seconds(retry_count))
        result = await session.execute(update(CouponOutbox).where(*pending_guard).values(**values))
        await session.commit()
        if getattr(result, "rowcount", 0) == 1:
            logger.warning(
                "coupon_outbox_dispatch_failed",
                event_id=event_id,
                action=action,
                retry_count=retry_count,
                status="DEAD" if is_dead else "PENDING",
            )
        return False
    except CouponServiceError as exc:
        result = await session.execute(
            update(CouponOutbox)
            .where(*pending_guard)
            .values(
                status="DEAD",
                retry_count=retry_count + 1,
                last_error=str(exc)[:OUTBOX_ERROR_MAX_LENGTH],
                updated_at=now,
            )
        )
        await session.commit()
        if getattr(result, "rowcount", 0) == 1:
            logger.warning(
                "coupon_outbox_dead_lettered",
                event_id=event_id,
                action=action,
                retry_count=retry_count + 1,
                error=str(exc),
            )
        return False
    result = await session.execute(
        update(CouponOutbox)
        .where(*pending_guard)
        .values(status="DONE", last_error=None, updated_at=now)
    )
    await session.commit()
    if getattr(result, "rowcount", 0) != 1:
        return False
    logger.info("coupon_outbox_dispatched", event_id=event_id, action=action)
    return True

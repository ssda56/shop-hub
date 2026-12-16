"""Buyer profile data services: coupon wallet proxy, favorites, and browse history."""

from datetime import datetime

import httpx
from coupon_sdk import AsyncCouponClient
from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.models import BrowseHistory, Product, UserFavorite
from app.models.base import now_mysql_naive
from app.schemas import (
    BrowseHistoryItemResponse,
    CouponWalletCounts,
    CouponWalletItem,
    CouponWalletResponse,
    CouponWalletStatus,
    FavoriteItemResponse,
)
from app.services.catalog_service import ResourceNotFoundError, _product_response

logger = get_logger(__name__)
MAX_BROWSE_HISTORY = 50


class CouponWalletUnavailableError(RuntimeError):
    """Raised internally when coupon-hub cannot provide a valid wallet payload."""


class ProfileService:
    """Serves buyer-only favorites, browse history, and the coupon wallet proxy."""

    def __init__(
        self,
        settings: Settings | None = None,
        coupon_client: AsyncCouponClient | httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._coupon_client = coupon_client

    async def get_coupon_wallet(
        self,
        *,
        user_id: int,
        status: CouponWalletStatus = "ALL",
        shop_number: int | None = None,
    ) -> CouponWalletResponse:
        """Query coupon-hub only with the authenticated user ID and degrade gracefully."""
        center_url = self._settings.resolved_coupon_public_url
        try:
            items = await self._fetch_user_coupons(user_id=user_id)
        except (CouponWalletUnavailableError, httpx.HTTPError, RuntimeError, ValueError) as exc:
            logger.warning("coupon_wallet_degraded", user_id=user_id, error=str(exc))
            return CouponWalletResponse(
                items=[],
                counts=CouponWalletCounts(),
                degraded=True,
                error_message="优惠券服务暂时不可用，请稍后重试",
                coupon_center_url=center_url,
            )

        scoped_items = (
            [item for item in items if item.shop_number in {"0", str(shop_number)}]
            if shop_number is not None
            else items
        )
        counts = {"unused": 0, "locked": 0, "used": 0, "expired": 0}
        for item in scoped_items:
            counts[item.status.lower()] += 1
        filtered_items = (
            scoped_items
            if status == "ALL"
            else [item for item in scoped_items if item.status == status]
        )
        return CouponWalletResponse(
            items=filtered_items,
            counts=CouponWalletCounts(**counts),
            degraded=False,
            error_message=None,
            coupon_center_url=center_url,
        )

    async def _fetch_user_coupons(self, *, user_id: int) -> list[CouponWalletItem]:
        http_client, base_url = self._resolve_coupon_transport()
        url = f"{base_url}/api/v1/users/{user_id}/coupons"
        headers = {"Accept": "application/json"}
        timeout = self._settings.coupon_timeout_seconds
        try:
            if http_client is None:
                async with httpx.AsyncClient(timeout=timeout) as temporary_client:
                    response = await temporary_client.get(url, headers=headers)
            else:
                response = await http_client.get(url, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            raise CouponWalletUnavailableError(f"coupon service request failed: {exc}") from exc
        if not 200 <= response.status_code < 300:
            raise CouponWalletUnavailableError(
                f"coupon service returned HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise CouponWalletUnavailableError("coupon service returned invalid JSON") from exc
        if not isinstance(payload, list):
            raise CouponWalletUnavailableError("coupon service returned an invalid payload")
        try:
            return [CouponWalletItem.model_validate(item) for item in payload]
        except (ValidationError, TypeError) as exc:
            raise CouponWalletUnavailableError(
                "coupon service returned an invalid coupon item"
            ) from exc

    def _resolve_coupon_transport(self) -> tuple[httpx.AsyncClient | None, str]:
        client = self._coupon_client
        if isinstance(client, AsyncCouponClient):
            return client.client, client.base_url.rstrip("/")
        if isinstance(client, httpx.AsyncClient):
            base_url = str(client.base_url).rstrip("/")
            return client, base_url or self._settings.coupon_base_url.rstrip("/")
        return None, self._settings.coupon_base_url.rstrip("/")

    async def list_favorites(
        self, session: AsyncSession, *, user_id: int
    ) -> list[FavoriteItemResponse]:
        """Return favorites newest-first with live product status, pricing, and stock."""
        rows = (
            await session.execute(
                select(UserFavorite, Product)
                .join(Product, Product.id == UserFavorite.product_id)
                .where(UserFavorite.user_id == user_id)
                .order_by(UserFavorite.created_at.desc(), UserFavorite.id.desc())
            )
        ).all()
        return [_favorite_response(product, favorite.created_at) for favorite, product in rows]

    async def add_favorite(
        self, session: AsyncSession, *, user_id: int, product_id: int
    ) -> FavoriteItemResponse:
        """Idempotently favorite one existing product, tolerating unique-key races."""
        product = await session.get(Product, product_id)
        if product is None:
            raise ResourceNotFoundError("product not found")
        favorite = await session.scalar(
            select(UserFavorite).where(
                UserFavorite.user_id == user_id,
                UserFavorite.product_id == product_id,
            )
        )
        if favorite is None:
            favorite = UserFavorite(
                user_id=user_id,
                product_id=product_id,
                created_at=now_mysql_naive(),
            )
            session.add(favorite)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                favorite = await session.scalar(
                    select(UserFavorite).where(
                        UserFavorite.user_id == user_id,
                        UserFavorite.product_id == product_id,
                    )
                )
                if favorite is None:
                    raise ResourceNotFoundError("product not found") from None
            else:
                await session.refresh(favorite)
                logger.info("favorite_added", user_id=user_id, product_id=product_id)
        refreshed_product = await session.get(Product, product_id, populate_existing=True)
        if refreshed_product is None:
            raise ResourceNotFoundError("product not found")
        return _favorite_response(refreshed_product, favorite.created_at)

    async def remove_favorite(
        self, session: AsyncSession, *, user_id: int, product_id: int
    ) -> None:
        """Idempotently remove one favorite; missing rows are still successful."""
        try:
            await session.execute(
                delete(UserFavorite).where(
                    UserFavorite.user_id == user_id,
                    UserFavorite.product_id == product_id,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        logger.info("favorite_removed", user_id=user_id, product_id=product_id)

    async def list_browse_history(
        self, session: AsyncSession, *, user_id: int, limit: int = 30
    ) -> list[BrowseHistoryItemResponse]:
        """Return the most recently viewed products with live product metadata."""
        rows = (
            await session.execute(
                select(BrowseHistory, Product)
                .join(Product, Product.id == BrowseHistory.product_id)
                .where(BrowseHistory.user_id == user_id)
                .order_by(BrowseHistory.viewed_at.desc(), BrowseHistory.id.desc())
                .limit(limit)
            )
        ).all()
        return [_history_response(product, history.viewed_at) for history, product in rows]

    async def record_browse_history(
        self, session: AsyncSession, *, user_id: int, product_id: int
    ) -> BrowseHistoryItemResponse:
        """Upsert one view, bump it to the top, and retain only the newest 50 rows."""
        product = await session.get(Product, product_id)
        if product is None:
            raise ResourceNotFoundError("product not found")
        for attempt in range(2):
            now = now_mysql_naive()
            try:
                result = await session.execute(
                    update(BrowseHistory)
                    .where(
                        BrowseHistory.user_id == user_id,
                        BrowseHistory.product_id == product_id,
                    )
                    .values(viewed_at=now)
                )
                if getattr(result, "rowcount", 0) == 0:
                    session.add(
                        BrowseHistory(
                            user_id=user_id,
                            product_id=product_id,
                            viewed_at=now,
                        )
                    )
                    await session.flush()
                stale_ids = list(
                    (
                        await session.scalars(
                            select(BrowseHistory.id)
                            .where(BrowseHistory.user_id == user_id)
                            .order_by(BrowseHistory.viewed_at.desc(), BrowseHistory.id.desc())
                            .offset(MAX_BROWSE_HISTORY)
                        )
                    ).all()
                )
                if stale_ids:
                    await session.execute(
                        delete(BrowseHistory).where(BrowseHistory.id.in_(stale_ids))
                    )
                await session.commit()
                refreshed_product = await session.get(Product, product_id, populate_existing=True)
                if refreshed_product is None:
                    raise ResourceNotFoundError("product not found")
                return _history_response(refreshed_product, now)
            except IntegrityError:
                await session.rollback()
                if attempt == 1:
                    raise
        raise RuntimeError("browse history upsert failed")

    async def delete_browse_history_item(
        self, session: AsyncSession, *, user_id: int, product_id: int
    ) -> None:
        """Idempotently delete one browse-history row owned by the buyer."""
        try:
            await session.execute(
                delete(BrowseHistory).where(
                    BrowseHistory.user_id == user_id,
                    BrowseHistory.product_id == product_id,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    async def clear_browse_history(self, session: AsyncSession, *, user_id: int) -> None:
        """Clear every browse-history row owned by the buyer."""
        try:
            await session.execute(delete(BrowseHistory).where(BrowseHistory.user_id == user_id))
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def _favorite_response(product: Product, created_at: datetime) -> FavoriteItemResponse:
    return FavoriteItemResponse(
        **_product_response(product).model_dump(),
        favorite_created_at=created_at,
    )


def _history_response(product: Product, viewed_at: datetime) -> BrowseHistoryItemResponse:
    return BrowseHistoryItemResponse(
        **_product_response(product).model_dump(),
        viewed_at=viewed_at,
    )

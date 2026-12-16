"""Product review submission, public reputation, and merchant reply services."""

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models import Order, OrderItem, Product, ProductReview, User
from app.models.base import now_mysql_naive
from app.schemas import (
    MerchantReviewItem,
    MerchantReviewReplyRequest,
    MerchantReviewsResponse,
    ProductReviewItem,
    ProductReviewsResponse,
    ProductReviewSummary,
    ReviewCreateRequest,
)

_FILTERS = frozenset({"all", "positive", "neutral", "negative"})
_REPLY_STATUSES = frozenset({"all", "pending", "replied"})
_MAX_PAGE_SIZE = 50


class ReviewNotFoundError(RuntimeError):
    """Raised when a review, product, order, or ordered product cannot be found."""


class ReviewForbiddenError(RuntimeError):
    """Raised when a buyer or merchant tries to touch another tenant's review."""


class ReviewConflictError(RuntimeError):
    """Raised for review state conflicts or duplicate product reviews."""


class ReviewValidationError(RuntimeError):
    """Raised when a service-level pagination or filter value is invalid."""


class ReviewService:
    """Own review facts while keeping public and merchant queries tenant-scoped."""

    async def create_review(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        order_id: int,
        req: ReviewCreateRequest,
    ) -> ProductReviewItem:
        """Create one review for a product in the buyer's completed order."""
        order = await session.get(Order, order_id)
        if order is None:
            raise ReviewNotFoundError("order not found")
        if order.user_id != user_id:
            raise ReviewForbiddenError("order does not belong to current buyer")
        if order.status != "COMPLETED":
            raise ReviewConflictError("only completed orders can be reviewed")
        product_id = int(req.product_id)
        ordered_product_id = await session.scalar(
            select(OrderItem.id)
            .where(OrderItem.order_id == order_id, OrderItem.product_id == product_id)
            .limit(1)
        )
        if ordered_product_id is None:
            raise ReviewNotFoundError("product is not part of this order")
        existing_id = await session.scalar(
            select(ProductReview.id).where(
                ProductReview.order_id == order_id,
                ProductReview.product_id == product_id,
            )
        )
        if existing_id is not None:
            raise ReviewConflictError("product already reviewed for this order")
        review = ProductReview(
            order_id=order_id,
            product_id=product_id,
            shop_number=order.shop_number,
            user_id=user_id,
            reviewer_display_name=None,
            rating=req.rating,
            content=req.content,
            is_anonymous=req.is_anonymous,
        )
        session.add(review)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ReviewConflictError("product already reviewed for this order") from exc
        except Exception:
            await session.rollback()
            raise
        users = await self._load_users(session, [review])
        return self._build_public_item(review, users)

    async def list_product_reviews(
        self,
        session: AsyncSession,
        *,
        product_id: int,
        filter: str = "all",
        page: int = 1,
        page_size: int = 10,
    ) -> ProductReviewsResponse:
        """Return public reviews with a full-product summary independent of filters."""
        self._validate_page(filter, page, page_size, allowed=_FILTERS)
        product = await session.get(Product, product_id)
        if product is None:
            raise ReviewNotFoundError("product not found")
        summary = await self._product_summary(session, product_id)
        conditions = [ProductReview.product_id == product_id]
        conditions.extend(self._rating_conditions(filter))
        total = int(
            await session.scalar(select(func.count(ProductReview.id)).where(*conditions)) or 0
        )
        reviews = list(
            (
                await session.scalars(
                    select(ProductReview)
                    .where(*conditions)
                    .order_by(ProductReview.created_at.desc(), ProductReview.id.desc())
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            ).all()
        )
        users = await self._load_users(session, reviews)
        items = [self._build_public_item(review, users) for review in reviews]
        return ProductReviewsResponse(
            summary=summary,
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            has_more=page * page_size < total,
        )

    async def list_merchant_reviews(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        reply_status: str = "all",
        rating_filter: str = "all",
        page: int = 1,
        page_size: int = 10,
    ) -> MerchantReviewsResponse:
        """Return reviews for one merchant only, with a shop-wide pending reply count."""
        self._validate_page(rating_filter, page, page_size, allowed=_FILTERS)
        if reply_status not in _REPLY_STATUSES:
            raise ReviewValidationError("invalid review reply status")
        shop_conditions = [ProductReview.shop_number == merchant_shop_number]
        conditions = list(shop_conditions)
        if reply_status == "pending":
            conditions.append(ProductReview.merchant_reply.is_(None))
        elif reply_status == "replied":
            conditions.append(ProductReview.merchant_reply.is_not(None))
        conditions.extend(self._rating_conditions(rating_filter))
        pending_reply_count = int(
            await session.scalar(
                select(func.count(ProductReview.id)).where(
                    *shop_conditions,
                    ProductReview.merchant_reply.is_(None),
                )
            )
            or 0
        )
        total = int(
            await session.scalar(select(func.count(ProductReview.id)).where(*conditions)) or 0
        )
        rows = (
            await session.execute(
                select(ProductReview, Product.title, Product.image_url)
                .outerjoin(Product, Product.id == ProductReview.product_id)
                .where(*conditions)
                .order_by(ProductReview.created_at.desc(), ProductReview.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        reviews = [row[0] for row in rows]
        users = await self._load_users(session, reviews)
        items = [
            self._build_merchant_item(
                row[0],
                row[1] or "商品已下架",
                row[2],
                users,
            )
            for row in rows
        ]
        return MerchantReviewsResponse(
            pending_reply_count=pending_reply_count,
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            has_more=page * page_size < total,
        )

    async def reply_review(
        self,
        session: AsyncSession,
        *,
        merchant_shop_number: int,
        review_id: int,
        req: MerchantReviewReplyRequest,
    ) -> MerchantReviewItem:
        """Create or replace one reply only for a review owned by this shop."""
        review = await session.get(ProductReview, review_id)
        if review is None:
            raise ReviewNotFoundError("review not found")
        if review.shop_number != merchant_shop_number:
            raise ReviewForbiddenError("review does not belong to merchant shop")
        now = now_mysql_naive()
        review.merchant_reply = req.reply
        review.merchant_replied_at = now
        review.updated_at = now
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        product = await session.get(Product, review.product_id)
        users = await self._load_users(session, [review])
        return self._build_merchant_item(
            review,
            product.title if product is not None else "商品已下架",
            product.image_url if product is not None else None,
            users,
        )

    @staticmethod
    def _validate_page(
        filter_value: str,
        page: int,
        page_size: int,
        *,
        allowed: frozenset[str],
    ) -> None:
        if filter_value not in allowed:
            raise ReviewValidationError("invalid review filter")
        if page < 1:
            raise ReviewValidationError("page must be positive")
        if page_size < 1 or page_size > _MAX_PAGE_SIZE:
            raise ReviewValidationError("page_size is out of range")

    @staticmethod
    def _rating_conditions(filter_value: str) -> list[ColumnElement[bool]]:
        if filter_value == "positive":
            return [ProductReview.rating >= 4]
        if filter_value == "neutral":
            return [ProductReview.rating == 3]
        if filter_value == "negative":
            return [ProductReview.rating <= 2]
        return []

    @classmethod
    async def _product_summary(cls, session: AsyncSession, product_id: int) -> ProductReviewSummary:
        row = (
            await session.execute(
                select(
                    func.count(ProductReview.id),
                    func.avg(ProductReview.rating),
                    func.sum(case((ProductReview.rating >= 4, 1), else_=0)),
                    func.sum(case((ProductReview.rating == 5, 1), else_=0)),
                    func.sum(case((ProductReview.rating == 4, 1), else_=0)),
                    func.sum(case((ProductReview.rating == 3, 1), else_=0)),
                    func.sum(case((ProductReview.rating == 2, 1), else_=0)),
                    func.sum(case((ProductReview.rating == 1, 1), else_=0)),
                ).where(ProductReview.product_id == product_id)
            )
        ).one()
        count = int(row[0] or 0)
        avg_raw = row[1]
        positive_count = int(row[2] or 0)
        rating_counts = {
            "5": int(row[3] or 0),
            "4": int(row[4] or 0),
            "3": int(row[5] or 0),
            "2": int(row[6] or 0),
            "1": int(row[7] or 0),
        }
        if count == 0:
            return ProductReviewSummary(
                review_count=0,
                avg_rating=None,
                positive_rate=None,
                rating_counts=rating_counts,
            )
        positive_rate = int(
            (Decimal(positive_count) * Decimal(100) / Decimal(count)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        return ProductReviewSummary(
            review_count=count,
            avg_rating=round(float(avg_raw), 2) if avg_raw is not None else None,
            positive_rate=positive_rate,
            rating_counts=rating_counts,
        )

    @staticmethod
    async def _load_users(session: AsyncSession, reviews: list[ProductReview]) -> dict[int, User]:
        user_ids = {review.user_id for review in reviews if review.reviewer_display_name is None}
        if not user_ids:
            return {}
        users = (await session.scalars(select(User).where(User.id.in_(user_ids)))).all()
        return {user.id: user for user in users}

    @staticmethod
    def _mask_reviewer_name(name: str) -> str:
        chars = list(name.strip())
        if not chars:
            return "匿名用户"
        if len(chars) == 1:
            return "***"
        return chars[0] + "***" + chars[-1]

    @classmethod
    def _reviewer_identity(
        cls, review: ProductReview, users: dict[int, User]
    ) -> tuple[str, str | None]:
        user = users.get(review.user_id)
        if review.reviewer_display_name is not None:
            base_name = review.reviewer_display_name.strip() or "匿名用户"
            avatar_url: str | None = None
        elif user is not None:
            base_name = (user.nickname or user.username).strip() or user.username
            avatar_url = user.avatar_url
        else:
            base_name = "匿名用户"
            avatar_url = None
        if review.is_anonymous:
            return cls._mask_reviewer_name(base_name), None
        return base_name, avatar_url

    @classmethod
    def _build_public_item(cls, review: ProductReview, users: dict[int, User]) -> ProductReviewItem:
        reviewer_name, avatar_url = cls._reviewer_identity(review, users)
        return ProductReviewItem(
            review_id=str(review.id),
            product_id=str(review.product_id),
            rating=review.rating,
            content=review.content,
            is_anonymous=review.is_anonymous,
            reviewer_name=reviewer_name,
            reviewer_avatar_url=avatar_url,
            merchant_reply=review.merchant_reply,
            merchant_replied_at=review.merchant_replied_at,
            created_at=review.created_at,
        )

    @classmethod
    def _build_merchant_item(
        cls,
        review: ProductReview,
        product_title: str,
        product_image_url: str | None,
        users: dict[int, User],
    ) -> MerchantReviewItem:
        base = cls._build_public_item(review, users)
        return MerchantReviewItem(
            **base.model_dump(),
            order_id=str(review.order_id),
            shop_number=str(review.shop_number),
            product_title=product_title,
            product_image_url=product_image_url,
        )

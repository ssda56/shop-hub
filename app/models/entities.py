"""Core ORM models for `shop_db`."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import AutoBigInt, Base, now_mysql_naive


class User(Base):
    __tablename__ = "t_user"

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="BUYER")
    shop_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    nickname: Mapped[str | None] = mapped_column(String(64), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)


class UserFavorite(Base):
    __tablename__ = "t_user_favorite"
    __table_args__ = (
        UniqueConstraint("user_id", "product_id", name="uk_favorite_user_product"),
        Index("idx_favorite_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)


class BrowseHistory(Base):
    __tablename__ = "t_browse_history"
    __table_args__ = (
        UniqueConstraint("user_id", "product_id", name="uk_browse_user_product"),
        Index("idx_browse_user_viewed", "user_id", "viewed_at"),
    )

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    viewed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)


class Address(Base):
    __tablename__ = "t_address"

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    receiver_name: Mapped[str] = mapped_column(String(64), nullable=False)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    province: Mapped[str] = mapped_column(String(64), nullable=False)
    city: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[str] = mapped_column(String(255), nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)


class Product(Base):
    __tablename__ = "t_product"
    __table_args__ = (
        Index("idx_product_status_category_price", "status", "category", "price"),
        Index("idx_product_status_sales", "status", "sales_count"),
    )

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    shop_number: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    stock: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    category: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="ACCESSORIES",
        server_default=text("'ACCESSORIES'"),
    )
    sales_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    image_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class CartItem(Base):
    __tablename__ = "t_cart_item"
    __table_args__ = (UniqueConstraint("user_id", "product_id", name="uk_user_product"),)

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    shop_number: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class Order(Base):
    __tablename__ = "t_order"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uk_user_idem"),
        Index("idx_user_created", "user_id", "created_at"),
        Index("idx_status_expires", "status", "expires_at"),
        Index("idx_shop_status_created", "shop_number", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    shop_number: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="CREATED")
    original_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00")
    )
    payable_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    coupon_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    coupon_degraded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    shipping_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    shipping_carrier: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tracking_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class OrderItem(Base):
    __tablename__ = "t_order_item"

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    image_url_snapshot: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title_snapshot: Mapped[str] = mapped_column(String(128), nullable=False)
    unit_price_snapshot: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)


class Refund(Base):
    __tablename__ = "t_refund"

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    shop_number: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    refund_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    merchant_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class PaymentRecord(Base):
    __tablename__ = "t_payment_record"
    __table_args__ = (
        UniqueConstraint("callback_id", name="uk_payment_callback_id"),
        Index("idx_payment_order_created", "order_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    order_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    callback_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class CouponOutbox(Base):
    __tablename__ = "t_coupon_outbox"
    __table_args__ = (
        UniqueConstraint("order_id", "action", name="uk_order_action"),
        Index("idx_status_next_retry", "status", "next_retry_at"),
    )

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    coupon_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class ChatConversation(Base):
    __tablename__ = "t_chat_conversation"
    __table_args__ = (UniqueConstraint("buyer_id", "shop_number", name="uk_chat_buyer_shop"),)

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    buyer_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    shop_number: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    last_message_preview: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    buyer_unread_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    merchant_unread_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )


class ChatMessage(Base):
    __tablename__ = "t_chat_message"
    __table_args__ = (Index("idx_chat_conv_id", "conversation_id", "id"),)

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    sender_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sender_role: Mapped[str] = mapped_column(String(16), nullable=False)
    msg_type: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(String(1000), nullable=False)
    order_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    order_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)


class ProductReview(Base):
    __tablename__ = "t_product_review"
    __table_args__ = (
        UniqueConstraint("order_id", "product_id", name="uk_review_order_product"),
        Index("idx_review_product_created", "product_id", "created_at"),
        Index("idx_review_product_rating", "product_id", "rating"),
        Index("idx_review_shop_created", "shop_number", "created_at"),
    )

    id: Mapped[int] = mapped_column(AutoBigInt, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    product_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    shop_number: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    reviewer_display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    content: Mapped[str] = mapped_column(String(500), nullable=False)
    is_anonymous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    merchant_reply: Mapped[str | None] = mapped_column(String(500), nullable=True)
    merchant_replied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_mysql_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_mysql_naive, onupdate=now_mysql_naive
    )

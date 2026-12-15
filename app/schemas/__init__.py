"""Pydantic v2 API schemas (all 64-bit BIGINT/Snowflake IDs serialized as strings)."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from app.core.security import UserRole

POSITIVE_ID_PATTERN = r"^[1-9][0-9]*$"
PositiveId = Annotated[str, Field(pattern=POSITIVE_ID_PATTERN)]
PRODUCT_IMAGE_URL_PATTERN = r"^/uploads/products/[a-f0-9]{32}\.(png|jpg|webp)$"
ProductImageUrl = Annotated[str, Field(max_length=255, pattern=PRODUCT_IMAGE_URL_PATTERN)]


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    role: Literal[UserRole.BUYER, UserRole.MERCHANT] = UserRole.BUYER
    shop_number: PositiveId | None = None


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class UserProfile(BaseModel):
    user_id: str
    username: str
    role: UserRole
    shop_number: str | None = None


class AuthTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserProfile


class PublicConfigResponse(BaseModel):
    coupon_public_url: str


class AddressCreateRequest(BaseModel):
    receiver_name: str = Field(..., min_length=1, max_length=64)
    phone: str = Field(..., min_length=5, max_length=32)
    province: str = Field(..., min_length=1, max_length=64)
    city: str = Field(..., min_length=1, max_length=64)
    detail: str = Field(..., min_length=1, max_length=255)
    is_default: bool = False


class AddressResponse(BaseModel):
    id: str
    receiver_name: str
    phone: str
    province: str
    city: str
    detail: str
    is_default: bool


class ProductCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    price: Decimal = Field(..., gt=0)
    stock: int = Field(..., ge=0)
    status: Literal[0, 1] = 1
    image_url: ProductImageUrl | None = None


class ProductUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=2000)
    price: Decimal | None = Field(default=None, gt=0)
    stock: int | None = Field(default=None, ge=0)
    status: Literal[0, 1] | None = None
    image_url: ProductImageUrl | None = None


class ProductResponse(BaseModel):
    id: str
    shop_number: str
    title: str
    description: str
    price: Decimal
    stock: int
    status: int
    image_url: ProductImageUrl | None = None


class ProductImageUploadResponse(BaseModel):
    image_url: ProductImageUrl


class CartItemUpsertRequest(BaseModel):
    product_id: PositiveId
    quantity: int = Field(..., ge=1, le=999)


class CartItemResponse(BaseModel):
    id: str
    product_id: str
    shop_number: str
    title: str
    unit_price: Decimal
    quantity: int
    subtotal: Decimal


class CheckoutPreviewRequest(BaseModel):
    shop_number: PositiveId
    product_ids: list[PositiveId] | None = None


class CheckoutCouponOption(BaseModel):
    coupon_id: str
    template_id: str
    discount_amount: Decimal
    payable_amount: Decimal


class CheckoutPreviewResponse(BaseModel):
    shop_number: str
    original_amount: Decimal
    coupon_service_available: bool
    degraded_hint: str | None = None
    available_coupons: list[CheckoutCouponOption]
    best_coupon_id: str | None = None
    payable_amount: Decimal


class OrderCreateRequest(BaseModel):
    shop_number: PositiveId
    address_id: PositiveId
    product_ids: list[PositiveId] | None = None
    coupon_id: PositiveId | None = None
    allow_coupon_degrade: bool = False


class OrderItemResponse(BaseModel):
    product_id: str
    title_snapshot: str
    unit_price_snapshot: Decimal
    quantity: int
    subtotal: Decimal


class OrderResponse(BaseModel):
    order_id: str
    user_id: str
    shop_number: str
    status: str
    original_amount: Decimal
    discount_amount: Decimal
    payable_amount: Decimal
    coupon_id: str | None = None
    coupon_degraded: bool = False
    shipping_snapshot: dict[str, Any]
    expires_at: datetime
    paid_at: datetime | None = None
    closed_at: datetime | None = None
    items: list[OrderItemResponse] = Field(default_factory=list)


class RefundCreateRequest(BaseModel):
    reason: str = Field(..., min_length=2, max_length=255)


class RefundDecisionRequest(BaseModel):
    approve: bool
    merchant_note: str = Field(default="", max_length=255)


class RefundResponse(BaseModel):
    refund_id: str
    order_id: str
    user_id: str
    shop_number: str
    refund_amount: Decimal
    reason: str
    status: str
    merchant_note: str | None = None


class OutboxEventResponse(BaseModel):
    id: str
    order_id: str
    user_id: str
    coupon_id: str
    action: str
    status: str
    retry_count: int
    next_retry_at: datetime
    last_error: str | None = None


class OpsStatusResponse(BaseModel):
    coupon_hub_available: bool
    coupon_service_available: bool
    degraded_orders: int
    outbox_counts: dict[str, int]
    coupon_public_url: str

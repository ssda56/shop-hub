"""Pydantic v2 API schemas (all 64-bit BIGINT/Snowflake IDs serialized as strings)."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.security import UserRole
from app.models.base import now_mysql_naive

POSITIVE_ID_PATTERN = r"^[1-9][0-9]*$"
PositiveId = Annotated[str, Field(pattern=POSITIVE_ID_PATTERN)]
PRODUCT_IMAGE_URL_PATTERN = r"^/uploads/products/[a-f0-9]{32}\.(png|jpg|webp)$"
ProductImageUrl = Annotated[str, Field(max_length=255, pattern=PRODUCT_IMAGE_URL_PATTERN)]
AVATAR_IMAGE_URL_PATTERN = r"^/uploads/avatars/[a-f0-9]{32}\.(png|jpg|webp)$"
AvatarImageUrl = Annotated[str, Field(max_length=255, pattern=AVATAR_IMAGE_URL_PATTERN)]
PaymentChannel = Literal["ALIPAY", "WECHAT", "MOCK_CARD"]
ProductCategory = Literal["PERIPHERALS", "DISPLAY", "AUDIO", "CHARGING", "ACCESSORIES"]
ProductSort = Literal["comprehensive", "sales_desc", "price_asc", "price_desc"]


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
    nickname: str | None = None
    avatar_url: AvatarImageUrl | None = None


class AuthTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserProfile


class ProfileUpdateRequest(BaseModel):
    nickname: str | None = Field(default=None, min_length=1, max_length=64)
    avatar_url: AvatarImageUrl | None = None


class AvatarUploadResponse(BaseModel):
    avatar_url: AvatarImageUrl


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)

    @model_validator(mode="after")
    def validate_new_password_differs(self) -> Self:
        if self.new_password == self.current_password:
            raise ValueError("new password must differ from current password")
        return self


CouponWalletStatus = Literal["ALL", "UNUSED", "LOCKED", "USED", "EXPIRED"]
CouponItemStatus = Literal["UNUSED", "LOCKED", "USED", "EXPIRED"]


class CouponWalletItem(BaseModel):
    coupon_id: str
    template_id: str = ""
    shop_number: str = ""
    order_id: str = ""
    name: str = ""
    coupon_type: int | str | None = None
    threshold_amount: Decimal = Decimal("0.00")
    discount_amount: Decimal = Decimal("0.00")
    discount_rate: Decimal | None = None
    status: CouponItemStatus
    valid_start_time: datetime | None = None
    valid_end_time: datetime | None = None
    claimed_at: datetime | None = None


class CouponWalletCounts(BaseModel):
    unused: int = 0
    locked: int = 0
    used: int = 0
    expired: int = 0


class CouponWalletResponse(BaseModel):
    items: list[CouponWalletItem]
    counts: CouponWalletCounts
    degraded: bool = False
    error_message: str | None = None
    coupon_center_url: str


class PublicConfigResponse(BaseModel):
    coupon_public_url: str


class AddressCreateRequest(BaseModel):
    receiver_name: str = Field(..., min_length=1, max_length=64)
    phone: str = Field(..., min_length=5, max_length=32)
    province: str = Field(..., min_length=1, max_length=64)
    city: str = Field(..., min_length=1, max_length=64)
    detail: str = Field(..., min_length=1, max_length=255)
    is_default: bool = False


class AddressUpdateRequest(BaseModel):
    receiver_name: str | None = Field(default=None, min_length=1, max_length=64)
    phone: str | None = Field(default=None, min_length=5, max_length=32)
    province: str | None = Field(default=None, min_length=1, max_length=64)
    city: str | None = Field(default=None, min_length=1, max_length=64)
    detail: str | None = Field(default=None, min_length=1, max_length=255)
    is_default: bool | None = None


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
    category: ProductCategory = "ACCESSORIES"
    image_url: ProductImageUrl | None = None


class ProductUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=2000)
    price: Decimal | None = Field(default=None, gt=0)
    stock: int | None = Field(default=None, ge=0)
    status: Literal[0, 1] | None = None
    category: ProductCategory | None = None
    image_url: ProductImageUrl | None = None


class ProductResponse(BaseModel):
    id: str
    shop_number: str
    title: str
    description: str
    price: Decimal
    stock: int
    status: int
    category: ProductCategory
    sales_count: int
    image_url: ProductImageUrl | None = None


class CatalogCategoryFacet(BaseModel):
    code: ProductCategory
    label: str
    count: int


class CatalogShopOption(BaseModel):
    shop_number: str
    product_count: int


class CatalogProductsResponse(BaseModel):
    items: list[ProductResponse]
    total: int
    page: int
    page_size: int
    has_more: bool
    categories: list[CatalogCategoryFacet]
    shops: list[CatalogShopOption]


class ProductImageUploadResponse(BaseModel):
    image_url: ProductImageUrl


class FavoriteItemResponse(ProductResponse):
    favorite_created_at: datetime


class BrowseHistoryItemResponse(ProductResponse):
    viewed_at: datetime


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
    image_url_snapshot: str | None = None
    title_snapshot: str
    unit_price_snapshot: Decimal
    quantity: int
    subtotal: Decimal
    reviewed: bool = False
    review_rating: int | None = None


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
    shipping_carrier: str | None = None
    tracking_no: str | None = None
    shipped_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    server_time: datetime = Field(default_factory=now_mysql_naive)
    items: list[OrderItemResponse] = Field(default_factory=list)


class OrderShipRequest(BaseModel):
    shipping_carrier: str = Field(..., min_length=1, max_length=64)
    tracking_no: str = Field(..., min_length=3, max_length=64)

    @field_validator("shipping_carrier", "tracking_no", mode="before")
    @classmethod
    def strip_logistics_fields(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class PaymentCreateRequest(BaseModel):
    order_id: PositiveId
    channel: PaymentChannel


class PaymentCallbackRequest(BaseModel):
    callback_id: str = Field(..., min_length=4, max_length=64)
    outcome: Literal["SUCCESS", "FAILED"]
    failure_reason: str | None = Field(default=None, max_length=255)


class PaymentRecordResponse(BaseModel):
    payment_id: str
    order_id: str
    user_id: str
    channel: PaymentChannel
    amount: Decimal
    status: str
    callback_id: str | None = None
    failure_reason: str | None = None
    paid_at: datetime | None = None
    created_at: datetime


class PaymentCallbackResponse(BaseModel):
    payment: PaymentRecordResponse
    order: OrderResponse
    idempotent_replay: bool = False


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


ReviewSentiment = Literal["all", "positive", "neutral", "negative"]
ReviewReplyStatus = Literal["all", "pending", "replied"]


class ReviewCreateRequest(BaseModel):
    product_id: PositiveId
    rating: int = Field(..., ge=1, le=5)
    content: str = Field(..., min_length=1, max_length=500)
    is_anonymous: bool = False

    @field_validator("content", mode="before")
    @classmethod
    def strip_content(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class MerchantReviewReplyRequest(BaseModel):
    reply: str = Field(..., min_length=1, max_length=500)

    @field_validator("reply", mode="before")
    @classmethod
    def strip_reply(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class ProductReviewSummary(BaseModel):
    review_count: int
    avg_rating: float | None
    positive_rate: int | None
    rating_counts: dict[str, int]


class ProductReviewItem(BaseModel):
    review_id: str
    product_id: str
    rating: int
    content: str
    is_anonymous: bool
    reviewer_name: str
    reviewer_avatar_url: str | None = None
    merchant_reply: str | None = None
    merchant_replied_at: datetime | None = None
    created_at: datetime


class ProductReviewsResponse(BaseModel):
    summary: ProductReviewSummary
    items: list[ProductReviewItem]
    total: int
    page: int
    page_size: int
    has_more: bool


class MerchantReviewItem(ProductReviewItem):
    order_id: str
    shop_number: str
    product_title: str
    product_image_url: str | None = None


class MerchantReviewsResponse(BaseModel):
    pending_reply_count: int
    items: list[MerchantReviewItem]
    total: int
    page: int
    page_size: int
    has_more: bool


class LowStockProductSummary(BaseModel):
    id: str
    title: str
    stock: int


class MerchantDashboardResponse(BaseModel):
    shop_number: str
    today_gmv: Decimal
    today_paid_order_count: int
    pending_shipment_count: int
    pending_refund_count: int
    low_stock_threshold: int
    low_stock_count: int
    out_of_stock_count: int
    low_stock_products: list[LowStockProductSummary]
    server_time: datetime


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


class AiChatHistoryItem(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=1000)

    @field_validator("content", mode="before")
    @classmethod
    def strip_history_content(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class AiChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)
    history: list[AiChatHistoryItem] = Field(default_factory=list)

    @field_validator("message", mode="before")
    @classmethod
    def strip_message(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("history")
    @classmethod
    def keep_recent_history(cls, value: list[AiChatHistoryItem]) -> list[AiChatHistoryItem]:
        """Only pass the most recent 12 conversation turns to the assistant."""
        return value[-12:]


class AiAssistantStatusResponse(BaseModel):
    mode: Literal["llm", "fallback"]
    llm_configured: bool
    model: str | None


class AiRecommendedProduct(BaseModel):
    id: str
    shop_number: str
    title: str
    price: Decimal
    stock: int
    category: ProductCategory
    sales_count: int
    image_url: str | None = None
    avg_rating: float | None = None
    positive_rate: int | None = None
    review_count: int = 0


class ChatConversationCreateRequest(BaseModel):
    shop_number: PositiveId


class ChatMessageCreateRequest(BaseModel):
    msg_type: Literal["TEXT", "ORDER_CARD"] = "TEXT"
    content: str = Field(default="", max_length=1000)
    order_id: PositiveId | None = None

    @model_validator(mode="after")
    def validate_message_payload(self) -> Self:
        if self.msg_type == "TEXT" and not self.content.strip():
            raise ValueError("TEXT messages require non-empty content")
        if self.msg_type == "ORDER_CARD" and self.order_id is None:
            raise ValueError("ORDER_CARD messages require order_id")
        return self


class ChatMessageResponse(BaseModel):
    id: str
    conversation_id: str
    sender_id: str
    sender_role: str
    msg_type: str
    content: str
    order_id: str | None = None
    order_snapshot: dict[str, Any] | None = None
    created_at: datetime


class ChatConversationResponse(BaseModel):
    id: str
    buyer_id: str
    buyer_username: str
    shop_number: str
    last_message_preview: str
    last_message_at: datetime | None = None
    unread_count: int


class ChatWsTicketResponse(BaseModel):
    ticket: str
    expires_in: int

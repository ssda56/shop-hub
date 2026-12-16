"""REST API routes for Auth, Catalog, Cart, Addresses, Checkout/Orders, Merchant, and Ops."""

import asyncio
from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user,
    get_db_session,
    get_optional_current_user,
    require_admin,
    require_buyer,
    require_merchant,
)
from app.core.logging import get_logger
from app.core.security import AuthError, TokenPayload
from app.schemas import (
    POSITIVE_ID_PATTERN,
    AddressCreateRequest,
    AddressResponse,
    AddressUpdateRequest,
    AiAssistantStatusResponse,
    AiChatRequest,
    AuthTokenResponse,
    AvatarUploadResponse,
    BrowseHistoryItemResponse,
    CartItemResponse,
    CartItemUpsertRequest,
    CatalogProductsResponse,
    ChatConversationCreateRequest,
    ChatConversationResponse,
    ChatMessageCreateRequest,
    ChatMessageResponse,
    ChatWsTicketResponse,
    CheckoutPreviewRequest,
    CheckoutPreviewResponse,
    CouponWalletResponse,
    CouponWalletStatus,
    FavoriteItemResponse,
    LoginRequest,
    MerchantDashboardResponse,
    MerchantReviewItem,
    MerchantReviewReplyRequest,
    MerchantReviewsResponse,
    OpsStatusResponse,
    OrderCreateRequest,
    OrderResponse,
    OrderShipRequest,
    OutboxEventResponse,
    PasswordChangeRequest,
    PaymentCallbackRequest,
    PaymentCallbackResponse,
    PaymentCreateRequest,
    PaymentRecordResponse,
    ProductCategory,
    ProductCreateRequest,
    ProductImageUploadResponse,
    ProductResponse,
    ProductReviewItem,
    ProductReviewsResponse,
    ProductSort,
    ProductUpdateRequest,
    ProfileUpdateRequest,
    PublicConfigResponse,
    RefundCreateRequest,
    RefundDecisionRequest,
    RefundResponse,
    RegisterRequest,
    ReviewCreateRequest,
    ReviewReplyStatus,
    ReviewSentiment,
    UserProfile,
)
from app.services.ai_assistant_service import AiRateLimitError
from app.services.auth_service import AuthConflictError
from app.services.catalog_service import ForbiddenActionError, ResourceNotFoundError
from app.services.chat_service import (
    ChatForbiddenError,
    ChatNotFoundError,
    ChatValidationError,
)
from app.services.order_service import CouponDegradeRequiredError, OrderConflictError
from app.services.review_service import (
    ReviewConflictError,
    ReviewForbiddenError,
    ReviewNotFoundError,
    ReviewValidationError,
)

router = APIRouter(prefix="/api/v1", tags=["shop-hub"])
PositivePathId = Annotated[str, Path(pattern=POSITIVE_ID_PATTERN)]
logger = get_logger(__name__)
_CHAT_ERRORS = (ChatForbiddenError, ChatNotFoundError, ChatValidationError)

UPLOAD_CHUNK_SIZE = 64 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
WEBP_RIFF_MAGIC = b"RIFF"
WEBP_TAG = b"WEBP"


def _detect_image_extension(data: bytes) -> str | None:
    """Return the extension implied by verified file magic bytes, if supported."""
    if data.startswith(PNG_MAGIC):
        return "png"
    if data.startswith(JPEG_MAGIC):
        return "jpg"
    if len(data) >= 12 and data[:4] == WEBP_RIFF_MAGIC and data[8:12] == WEBP_TAG:
        return "webp"
    return None


async def _read_upload_limited(upload: UploadFile, max_bytes: int) -> bytes:
    """Read an upload in chunks while enforcing the configured byte limit."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="image exceeds the size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _chat_http_error(exc: Exception) -> HTTPException:
    """Map chat domain exceptions to their REST status codes."""
    if isinstance(exc, ChatForbiddenError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ChatNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ChatValidationError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok", "service": "shop-hub"}


@router.get("/config/public", response_model=PublicConfigResponse)
async def public_config(request: Request) -> PublicConfigResponse:
    """Expose only the browser-facing coupon-hub URL to public clients."""
    return PublicConfigResponse(
        coupon_public_url=request.app.state.settings.resolved_coupon_public_url
    )


@router.get("/ai/assistant/status", response_model=AiAssistantStatusResponse)
async def ai_assistant_status(request: Request) -> AiAssistantStatusResponse:
    """Report whether the optional LLM is configured without exposing credentials."""
    return request.app.state.ai_assistant_service.get_status()


@router.post("/ai/assistant/stream")
async def ai_assistant_stream(
    req: AiChatRequest,
    request: Request,
    user: Annotated[TokenPayload | None, Depends(get_optional_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> StreamingResponse:
    """Stream read-only shopping guidance; missing auth means guest, invalid auth is 401."""
    service = request.app.state.ai_assistant_service
    peer_host = request.client.host if request.client and request.client.host else "unknown"
    client_host = peer_host
    if peer_host in {"127.0.0.1", "::1"}:
        forwarded_for = request.headers.get("x-forwarded-for", "").strip()
        real_ip = request.headers.get("x-real-ip", "").strip()
        if forwarded_for:
            first_hop = forwarded_for.split(",", 1)[0].strip()
            if first_hop:
                client_host = first_hop
        elif real_ip:
            client_host = real_ip
    rate_key = f"user:{user.user_id}" if user is not None else f"ip:{client_host}"
    try:
        service.check_rate_limit(rate_key)
    except AiRateLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail="请求过于频繁，请稍后再试",
            headers={"Retry-After": "60"},
        ) from exc
    return StreamingResponse(
        service.stream_chat(
            message=req.message,
            history=req.history,
            user=user,
            session=session,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/auth/register", response_model=AuthTokenResponse, status_code=201)
async def register(
    req: RegisterRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthTokenResponse:
    try:
        return await request.app.state.auth_service.register(session, req)
    except AuthConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/auth/login", response_model=AuthTokenResponse)
async def login(
    req: LoginRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthTokenResponse:
    try:
        return await request.app.state.auth_service.login(session, req)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.get("/me", response_model=UserProfile)
async def get_me(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserProfile:
    try:
        return await request.app.state.auth_service.get_me(session, user_id=user.user_id)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.patch("/me/profile", response_model=UserProfile)
async def update_my_profile(
    req: ProfileUpdateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserProfile:
    try:
        return await request.app.state.auth_service.update_profile(
            session, user_id=user.user_id, req=req
        )
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.post("/me/avatar", response_model=AvatarUploadResponse)
async def upload_my_avatar(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AvatarUploadResponse:
    settings = request.app.state.settings
    max_bytes = settings.max_image_size_mb * 1024 * 1024
    try:
        data = await _read_upload_limited(file, max_bytes)
    finally:
        await file.close()
    extension = _detect_image_extension(data)
    if extension is None:
        raise HTTPException(status_code=422, detail="unsupported or invalid image content")
    avatars_dir = settings.upload_dir / "avatars"
    avatars_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid4().hex}.{extension}"
    await asyncio.to_thread((avatars_dir / filename).write_bytes, data)
    avatar_url = f"/uploads/avatars/{filename}"
    try:
        await request.app.state.auth_service.update_avatar(
            session, user_id=user.user_id, avatar_url=avatar_url
        )
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    logger.info(
        "avatar_uploaded",
        filename=filename,
        size=len(data),
        user_id=user.user_id,
    )
    return AvatarUploadResponse(avatar_url=avatar_url)


@router.post("/me/password", response_model=AuthTokenResponse)
async def change_my_password(
    req: PasswordChangeRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthTokenResponse:
    try:
        return await request.app.state.auth_service.change_password(
            session, user_id=user.user_id, req=req
        )
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/me/coupons", response_model=CouponWalletResponse)
async def get_my_coupons(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    status: CouponWalletStatus = "ALL",
    shop_number: Annotated[str | None, Query(pattern=POSITIVE_ID_PATTERN)] = None,
) -> CouponWalletResponse:
    shop_id = int(shop_number) if shop_number is not None else None
    return await request.app.state.profile_service.get_coupon_wallet(
        user_id=user.user_id, status=status, shop_number=shop_id
    )


@router.get("/me/favorites", response_model=list[FavoriteItemResponse])
async def list_my_favorites(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[FavoriteItemResponse]:
    return await request.app.state.profile_service.list_favorites(session, user_id=user.user_id)


@router.post("/me/favorites/{product_id}", response_model=FavoriteItemResponse)
async def add_my_favorite(
    product_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FavoriteItemResponse:
    try:
        return await request.app.state.profile_service.add_favorite(
            session, user_id=user.user_id, product_id=int(product_id)
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/me/favorites/{product_id}", status_code=204)
async def remove_my_favorite(
    product_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    await request.app.state.profile_service.remove_favorite(
        session, user_id=user.user_id, product_id=int(product_id)
    )


@router.get("/me/browse-history", response_model=list[BrowseHistoryItemResponse])
async def list_my_browse_history(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
) -> list[BrowseHistoryItemResponse]:
    return await request.app.state.profile_service.list_browse_history(
        session, user_id=user.user_id, limit=limit
    )


@router.post("/me/browse-history/{product_id}", response_model=BrowseHistoryItemResponse)
async def record_my_browse_history(
    product_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> BrowseHistoryItemResponse:
    try:
        return await request.app.state.profile_service.record_browse_history(
            session, user_id=user.user_id, product_id=int(product_id)
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/me/browse-history", status_code=204)
async def clear_my_browse_history(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    await request.app.state.profile_service.clear_browse_history(session, user_id=user.user_id)


@router.delete("/me/browse-history/{product_id}", status_code=204)
async def delete_my_browse_history(
    product_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    await request.app.state.profile_service.delete_browse_history_item(
        session, user_id=user.user_id, product_id=int(product_id)
    )


@router.get("/products", response_model=list[ProductResponse])
async def list_products(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    shop_number: Annotated[str | None, Query(pattern=POSITIVE_ID_PATTERN)] = None,
    keyword: str | None = Query(default=None, max_length=64),
    category: ProductCategory | None = None,
) -> list[ProductResponse]:
    shop_id = int(shop_number) if shop_number is not None else None
    return await request.app.state.catalog_service.list_products(
        session, shop_number=shop_id, keyword=keyword, category=category
    )


@router.get("/catalog/products", response_model=CatalogProductsResponse)
async def list_catalog_products(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    category: ProductCategory | None = None,
    keyword: str | None = Query(default=None, max_length=64),
    shop_number: Annotated[str | None, Query(pattern=POSITIVE_ID_PATTERN)] = None,
    min_price: Annotated[Decimal | None, Query(ge=Decimal("0"))] = None,
    max_price: Annotated[Decimal | None, Query(ge=Decimal("0"))] = None,
    in_stock_only: bool = False,
    sort: ProductSort = "comprehensive",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 8,
) -> CatalogProductsResponse:
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=422, detail="min_price cannot exceed max_price")
    shop_id = int(shop_number) if shop_number is not None else None
    return await request.app.state.catalog_service.list_catalog_products(
        session,
        category=category,
        keyword=keyword,
        shop_number=shop_id,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        sort=sort,
        page=page,
        page_size=page_size,
    )


@router.get("/products/{product_id}", response_model=ProductResponse)
async def get_product(
    product_id: PositivePathId,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProductResponse:
    try:
        return await request.app.state.catalog_service.get_product(session, int(product_id))
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/products/{product_id}/reviews", response_model=ProductReviewsResponse)
async def list_product_reviews(
    product_id: PositivePathId,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    filter: ReviewSentiment = "all",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ProductReviewsResponse:
    """Public product reputation and reviews; guests may read."""
    try:
        return await request.app.state.review_service.list_product_reviews(
            session,
            product_id=int(product_id),
            filter=filter,
            page=page,
            page_size=page_size,
        )
    except ReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/merchant/products", response_model=ProductResponse, status_code=201)
async def merchant_create_product(
    req: ProductCreateRequest,
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProductResponse:
    assert merchant.shop_number is not None
    return await request.app.state.catalog_service.create_product(
        session, shop_number=merchant.shop_number, req=req
    )


@router.get("/merchant/products", response_model=list[ProductResponse])
async def list_merchant_products(
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[ProductResponse]:
    assert merchant.shop_number is not None
    return await request.app.state.catalog_service.list_merchant_products(
        session, shop_number=merchant.shop_number
    )


@router.post("/merchant/products/upload-image", response_model=ProductImageUploadResponse)
async def upload_product_image(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
) -> ProductImageUploadResponse:
    settings = request.app.state.settings
    max_bytes = settings.max_image_size_mb * 1024 * 1024
    try:
        data = await _read_upload_limited(file, max_bytes)
    finally:
        await file.close()
    extension = _detect_image_extension(data)
    if extension is None:
        raise HTTPException(status_code=422, detail="unsupported or invalid image content")
    products_dir = settings.upload_dir / "products"
    products_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid4().hex}.{extension}"
    await asyncio.to_thread((products_dir / filename).write_bytes, data)
    image_url = f"/uploads/products/{filename}"
    logger.info(
        "product_image_uploaded",
        filename=filename,
        size=len(data),
        shop_number=merchant.shop_number,
    )
    return ProductImageUploadResponse(image_url=image_url)


@router.patch("/merchant/products/{product_id}", response_model=ProductResponse)
async def merchant_update_product(
    product_id: PositivePathId,
    req: ProductUpdateRequest,
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProductResponse:
    assert merchant.shop_number is not None
    try:
        return await request.app.state.catalog_service.update_product(
            session, product_id=int(product_id), shop_number=merchant.shop_number, req=req
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ForbiddenActionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/cart", response_model=list[CartItemResponse])
async def list_cart(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[CartItemResponse]:
    return await request.app.state.catalog_service.list_cart(session, user_id=user.user_id)


@router.put("/cart/items", response_model=CartItemResponse)
async def upsert_cart_item(
    req: CartItemUpsertRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CartItemResponse:
    try:
        return await request.app.state.catalog_service.upsert_cart_item(
            session, user_id=user.user_id, req=req
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/cart/items/{product_id}", status_code=204)
async def remove_cart_item(
    product_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    try:
        await request.app.state.catalog_service.remove_cart_item(
            session, user_id=user.user_id, product_id=int(product_id)
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/addresses", response_model=list[AddressResponse])
async def list_addresses(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[AddressResponse]:
    return await request.app.state.catalog_service.list_addresses(session, user_id=user.user_id)


@router.post("/addresses", response_model=AddressResponse, status_code=201)
async def create_address(
    req: AddressCreateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AddressResponse:
    return await request.app.state.catalog_service.create_address(
        session, user_id=user.user_id, req=req
    )


@router.put("/addresses/{address_id}/default", response_model=AddressResponse)
async def set_default_address(
    address_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AddressResponse:
    try:
        return await request.app.state.catalog_service.set_default_address(
            session, user_id=user.user_id, address_id=int(address_id)
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/addresses/{address_id}", response_model=AddressResponse)
async def update_address(
    address_id: PositivePathId,
    req: AddressUpdateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AddressResponse:
    try:
        return await request.app.state.catalog_service.update_address(
            session, user_id=user.user_id, address_id=int(address_id), req=req
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/addresses/{address_id}", status_code=204)
async def delete_address(
    address_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    try:
        await request.app.state.catalog_service.delete_address(
            session, user_id=user.user_id, address_id=int(address_id)
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/checkout/preview", response_model=CheckoutPreviewResponse)
async def preview_checkout(
    req: CheckoutPreviewRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CheckoutPreviewResponse:
    try:
        return await request.app.state.order_service.preview_checkout(
            session, user_id=user.user_id, req=req
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders", response_model=OrderResponse, status_code=201)
async def create_order(
    req: OrderCreateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=4, max_length=64)],
) -> OrderResponse:
    try:
        return await request.app.state.order_service.create_order(
            session, user_id=user.user_id, idempotency_key=idempotency_key, req=req
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CouponDegradeRequiredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/orders", response_model=list[OrderResponse])
async def list_orders(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[OrderResponse]:
    return await request.app.state.order_service.list_orders(
        session, user_id=user.user_id, limit=limit
    )


@router.post("/payments", response_model=PaymentRecordResponse, status_code=201)
async def create_payment(
    req: PaymentCreateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PaymentRecordResponse:
    try:
        return await request.app.state.order_service.create_payment(
            session, user_id=user.user_id, req=req
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/payments/{payment_id}/callback", response_model=PaymentCallbackResponse)
async def payment_callback(
    payment_id: PositivePathId,
    req: PaymentCallbackRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PaymentCallbackResponse:
    try:
        return await request.app.state.order_service.handle_payment_callback(
            session,
            user_id=user.user_id,
            payment_id=int(payment_id),
            req=req,
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/orders/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponse:
    try:
        return await request.app.state.order_service.get_order(
            session, user_id=user.user_id, order_id=int(order_id)
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/orders/{order_id}/payments", response_model=list[PaymentRecordResponse])
async def list_order_payments(
    order_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[PaymentRecordResponse]:
    try:
        return await request.app.state.order_service.list_order_payments(
            session, user_id=user.user_id, order_id=int(order_id)
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/orders/{order_id}/pay", response_model=OrderResponse)
async def pay_order(
    order_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponse:
    try:
        return await request.app.state.order_service.pay_order(
            session, user_id=user.user_id, order_id=int(order_id)
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/cancel", response_model=OrderResponse)
async def cancel_order(
    order_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponse:
    try:
        return await request.app.state.order_service.cancel_order(
            session, user_id=user.user_id, order_id=int(order_id)
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/confirm-receipt", response_model=OrderResponse)
async def confirm_receipt(
    order_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponse:
    try:
        return await request.app.state.order_service.confirm_receipt(
            session, user_id=user.user_id, order_id=int(order_id)
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/reviews", response_model=ProductReviewItem, status_code=201)
async def create_product_review(
    order_id: PositivePathId,
    req: ReviewCreateRequest,
    request: Request,
    buyer: Annotated[TokenPayload, Depends(require_buyer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProductReviewItem:
    """Submit a buyer review only after the owned order has been completed."""
    try:
        return await request.app.state.review_service.create_review(
            session, user_id=buyer.user_id, order_id=int(order_id), req=req
        )
    except ReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/refund", response_model=RefundResponse, status_code=201)
async def request_refund(
    order_id: PositivePathId,
    req: RefundCreateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RefundResponse:
    try:
        return await request.app.state.order_service.request_refund(
            session, user_id=user.user_id, order_id=int(order_id), req=req
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/merchant/dashboard", response_model=MerchantDashboardResponse)
async def merchant_dashboard(
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    low_stock_threshold: Annotated[int, Query(ge=1, le=100)] = 10,
) -> MerchantDashboardResponse:
    """Return live KPIs for the authenticated merchant's own shop only."""
    assert merchant.shop_number is not None
    return await request.app.state.order_service.get_merchant_dashboard(
        session,
        merchant_shop_number=merchant.shop_number,
        low_stock_threshold=low_stock_threshold,
    )


@router.get("/merchant/orders", response_model=list[OrderResponse])
async def list_merchant_orders(
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    status: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[OrderResponse]:
    assert merchant.shop_number is not None
    return await request.app.state.order_service.list_merchant_orders(
        session,
        merchant_shop_number=merchant.shop_number,
        status=status,
        limit=limit,
    )


@router.post("/merchant/orders/{order_id}/ship", response_model=OrderResponse)
async def ship_merchant_order(
    order_id: PositivePathId,
    req: OrderShipRequest,
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponse:
    assert merchant.shop_number is not None
    try:
        return await request.app.state.order_service.ship_order(
            session,
            merchant_shop_number=merchant.shop_number,
            order_id=int(order_id),
            req=req,
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/merchant/refunds", response_model=list[RefundResponse])
async def list_merchant_refunds(
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RefundResponse]:
    assert merchant.shop_number is not None
    return await request.app.state.order_service.list_merchant_refunds(
        session, merchant_shop_number=merchant.shop_number, limit=limit
    )


@router.post("/merchant/refunds/{refund_id}/decide", response_model=RefundResponse)
async def merchant_decide_refund(
    refund_id: PositivePathId,
    req: RefundDecisionRequest,
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RefundResponse:
    assert merchant.shop_number is not None
    try:
        return await request.app.state.order_service.decide_refund(
            session,
            merchant_shop_number=merchant.shop_number,
            refund_id=int(refund_id),
            req=req,
        )
    except OrderConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/merchant/reviews", response_model=MerchantReviewsResponse)
async def list_merchant_reviews(
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    reply_status: ReviewReplyStatus = "all",
    rating_filter: ReviewSentiment = "all",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> MerchantReviewsResponse:
    """List reviews owned by the authenticated merchant, with reply filters."""
    assert merchant.shop_number is not None
    try:
        return await request.app.state.review_service.list_merchant_reviews(
            session,
            merchant_shop_number=merchant.shop_number,
            reply_status=reply_status,
            rating_filter=rating_filter,
            page=page,
            page_size=page_size,
        )
    except ReviewValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/merchant/reviews/{review_id}/reply", response_model=MerchantReviewItem)
async def reply_to_product_review(
    review_id: PositivePathId,
    req: MerchantReviewReplyRequest,
    request: Request,
    merchant: Annotated[TokenPayload, Depends(require_merchant)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MerchantReviewItem:
    """Reply to or update a reply on a review in the merchant's own shop."""
    assert merchant.shop_number is not None
    try:
        return await request.app.state.review_service.reply_review(
            session,
            merchant_shop_number=merchant.shop_number,
            review_id=int(review_id),
            req=req,
        )
    except ReviewNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/chat/conversations", response_model=ChatConversationResponse)
async def create_chat_conversation(
    req: ChatConversationCreateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ChatConversationResponse:
    try:
        return await request.app.state.chat_service.get_or_create_conversation(
            session, user=user, shop_number=int(req.shop_number)
        )
    except _CHAT_ERRORS as exc:
        raise _chat_http_error(exc) from exc


@router.get("/chat/conversations", response_model=list[ChatConversationResponse])
async def list_chat_conversations(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[ChatConversationResponse]:
    try:
        return await request.app.state.chat_service.list_conversations(session, user=user)
    except _CHAT_ERRORS as exc:
        raise _chat_http_error(exc) from exc


@router.get(
    "/chat/conversations/{conversation_id}/messages",
    response_model=list[ChatMessageResponse],
)
async def list_chat_messages(
    conversation_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    after_id: Annotated[str | None, Query(pattern=POSITIVE_ID_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[ChatMessageResponse]:
    try:
        return await request.app.state.chat_service.list_messages(
            session,
            user=user,
            conversation_id=int(conversation_id),
            after_id=int(after_id) if after_id is not None else None,
            limit=limit,
        )
    except _CHAT_ERRORS as exc:
        raise _chat_http_error(exc) from exc


@router.post(
    "/chat/conversations/{conversation_id}/messages",
    response_model=ChatMessageResponse,
    status_code=201,
)
async def send_chat_message(
    conversation_id: PositivePathId,
    req: ChatMessageCreateRequest,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ChatMessageResponse:
    try:
        return await request.app.state.chat_service.send_message(
            session, user=user, conversation_id=int(conversation_id), req=req
        )
    except _CHAT_ERRORS as exc:
        raise _chat_http_error(exc) from exc


@router.post("/chat/conversations/{conversation_id}/read", status_code=204)
async def mark_chat_read(
    conversation_id: PositivePathId,
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    try:
        await request.app.state.chat_service.mark_read(
            session, user=user, conversation_id=int(conversation_id)
        )
    except _CHAT_ERRORS as exc:
        raise _chat_http_error(exc) from exc


@router.post("/chat/ws-ticket", response_model=ChatWsTicketResponse)
async def create_chat_ws_ticket(
    request: Request,
    user: Annotated[TokenPayload, Depends(get_current_user)],
) -> ChatWsTicketResponse:
    try:
        return await request.app.state.chat_service.issue_ws_ticket(user=user)
    except _CHAT_ERRORS as exc:
        raise _chat_http_error(exc) from exc


@router.websocket("/chat/ws")
async def chat_websocket(
    websocket: WebSocket,
    ticket: Annotated[str | None, Query(max_length=256)] = None,
) -> None:
    """Consume a one-time ticket and keep the socket alive for chat pushes."""
    broker = websocket.app.state.chat_broker
    await websocket.accept()
    try:
        identity = await broker.consume_ticket(ticket)
    except Exception:
        logger.exception("chat_ws_ticket_consume_failed")
        await websocket.close(code=1011, reason="chat ticket unavailable")
        return
    if identity is None:
        await websocket.close(code=4401, reason="invalid or expired ticket")
        return
    await broker.register(identity, websocket)
    try:
        while True:
            text = await websocket.receive_text()
            if text == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    finally:
        await broker.unregister(identity, websocket)


@router.get("/ops/status", response_model=OpsStatusResponse)
async def ops_status(
    request: Request,
    admin: Annotated[TokenPayload, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OpsStatusResponse:
    """Probe coupon-hub health and aggregate degraded orders and outbox counters."""
    return await request.app.state.order_service.ops_status(session)


@router.get("/ops/outbox", response_model=list[OutboxEventResponse])
async def list_outbox_events(
    request: Request,
    admin: Annotated[TokenPayload, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[OutboxEventResponse]:
    """Observability endpoint for the Transactional Outbox dashboard panel."""
    return await request.app.state.sweepers.list_outbox_events(session, limit=50)


@router.post("/ops/sweep-now")
async def trigger_sweep_now(
    request: Request,
    admin: Annotated[TokenPayload, Depends(require_admin)],
) -> dict[str, Any]:
    """Manually trigger one timeout-close and outbox-dispatch pass for live demo."""
    sweepers = request.app.state.sweepers
    closed = await sweepers.sweep_expired_orders_once()
    dispatched = await sweepers.dispatch_outbox_once()
    return {"closed_orders": closed, "dispatched_outbox": dispatched}

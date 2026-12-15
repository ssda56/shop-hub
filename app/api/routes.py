"""REST API routes for Auth, Catalog, Cart, Addresses, Checkout/Orders, Merchant, and Ops."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db_session, require_merchant
from app.core.security import AuthError, TokenPayload
from app.schemas import (
    POSITIVE_ID_PATTERN,
    AddressCreateRequest,
    AddressResponse,
    AuthTokenResponse,
    CartItemResponse,
    CartItemUpsertRequest,
    CheckoutPreviewRequest,
    CheckoutPreviewResponse,
    LoginRequest,
    OpsStatusResponse,
    OrderCreateRequest,
    OrderResponse,
    OutboxEventResponse,
    ProductCreateRequest,
    ProductResponse,
    ProductUpdateRequest,
    RefundCreateRequest,
    RefundDecisionRequest,
    RefundResponse,
    RegisterRequest,
)
from app.services.auth_service import AuthConflictError
from app.services.catalog_service import ForbiddenActionError, ResourceNotFoundError
from app.services.order_service import CouponDegradeRequiredError, OrderConflictError

router = APIRouter(prefix="/api/v1", tags=["shop-hub"])
PositivePathId = Annotated[str, Path(pattern=POSITIVE_ID_PATTERN)]


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok", "service": "shop-hub"}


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


@router.get("/products", response_model=list[ProductResponse])
async def list_products(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    shop_number: Annotated[str | None, Query(pattern=POSITIVE_ID_PATTERN)] = None,
    keyword: str | None = Query(default=None, max_length=64),
) -> list[ProductResponse]:
    shop_id = int(shop_number) if shop_number is not None else None
    return await request.app.state.catalog_service.list_products(
        session, shop_number=shop_id, keyword=keyword
    )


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


@router.get("/ops/status", response_model=OpsStatusResponse)
async def ops_status(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OpsStatusResponse:
    """Probe coupon-hub health and aggregate degraded orders and outbox counters."""
    return await request.app.state.order_service.ops_status(session)


@router.get("/ops/outbox", response_model=list[OutboxEventResponse])
async def list_outbox_events(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[OutboxEventResponse]:
    """Observability endpoint for the Transactional Outbox dashboard panel."""
    return await request.app.state.sweepers.list_outbox_events(session, limit=50)


@router.post("/ops/sweep-now")
async def trigger_sweep_now(request: Request) -> dict[str, Any]:
    """Manually trigger one timeout-close and outbox-dispatch pass for live demo."""
    sweepers = request.app.state.sweepers
    closed = await sweepers.sweep_expired_orders_once()
    dispatched = await sweepers.dispatch_outbox_once()
    return {"closed_orders": closed, "dispatched_outbox": dispatched}

"""Product catalog (merchant-isolated), shopping cart, and shipping address service."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.schemas import (
    AddressCreateRequest,
    AddressResponse,
    CartItemResponse,
    CartItemUpsertRequest,
    ProductCreateRequest,
    ProductResponse,
    ProductUpdateRequest,
)

logger = get_logger(__name__)


class ResourceNotFoundError(RuntimeError):
    """Raised when a requested product, address, or cart item does not exist."""


class ForbiddenActionError(RuntimeError):
    """Raised when a merchant/buyer attempts to mutate another tenant's resource."""


class CatalogService:
    """Handles products, merchant SKU management, buyer cart, and addresses."""

    async def list_products(
        self, session: AsyncSession, *, shop_number: int | None = None, keyword: str | None = None
    ) -> list[ProductResponse]:
        """List active (`status=1`) products with optional shop/keyword filters.

        TODO(phase-2): Query `t_product` with safe parameterized filters.
        """
        logger.info("catalog_list_products_skeleton", shop_number=shop_number, keyword=keyword)
        raise NotImplementedError("CatalogService.list_products() will be implemented in Phase 2")

    async def create_product(
        self, session: AsyncSession, *, shop_number: int, req: ProductCreateRequest
    ) -> ProductResponse:
        """Create a product bound strictly to the authenticated merchant's `shop_number`.

        TODO(phase-2): Insert `t_product` and commit.
        """
        logger.info("catalog_create_product_skeleton", shop_number=shop_number, title=req.title)
        raise NotImplementedError("CatalogService.create_product() will be implemented in Phase 2")

    async def update_product(
        self,
        session: AsyncSession,
        *,
        product_id: int,
        shop_number: int,
        req: ProductUpdateRequest,
    ) -> ProductResponse:
        """Update product fields after verifying `product.shop_number == shop_number`.

        TODO(phase-2): Enforce merchant ownership, update fields, and commit.
        """
        logger.info(
            "catalog_update_product_skeleton", product_id=product_id, shop_number=shop_number
        )
        raise NotImplementedError("CatalogService.update_product() will be implemented in Phase 2")

    async def upsert_cart_item(
        self, session: AsyncSession, *, user_id: int, req: CartItemUpsertRequest
    ) -> CartItemResponse:
        """Add or update a buyer's cart item for an active product.

        TODO(phase-2): Validate product exists & status=1, upsert `t_cart_item`.
        """
        logger.info("catalog_upsert_cart_skeleton", user_id=user_id, product_id=req.product_id)
        raise NotImplementedError(
            "CatalogService.upsert_cart_item() will be implemented in Phase 2"
        )

    async def list_cart(self, session: AsyncSession, *, user_id: int) -> list[CartItemResponse]:
        """Return buyer's cart items joined with live product pricing.

        TODO(phase-2): Query `t_cart_item` joined with `t_product`.
        """
        logger.info("catalog_list_cart_skeleton", user_id=user_id)
        raise NotImplementedError("CatalogService.list_cart() will be implemented in Phase 2")

    async def create_address(
        self, session: AsyncSession, *, user_id: int, req: AddressCreateRequest
    ) -> AddressResponse:
        """Create a shipping address and optionally flip `is_default`.

        TODO(phase-2): Insert `t_address`, clear old defaults if `req.is_default` is True.
        """
        logger.info("catalog_create_address_skeleton", user_id=user_id)
        raise NotImplementedError("CatalogService.create_address() will be implemented in Phase 2")

    async def list_addresses(self, session: AsyncSession, *, user_id: int) -> list[AddressResponse]:
        """List shipping addresses belonging to `user_id`.

        TODO(phase-2): Query `t_address` ordered by `is_default DESC, id DESC`.
        """
        logger.info("catalog_list_addresses_skeleton", user_id=user_id)
        raise NotImplementedError("CatalogService.list_addresses() will be implemented in Phase 2")

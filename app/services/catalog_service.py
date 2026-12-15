"""Product catalog (merchant-isolated), shopping cart, and shipping address service."""

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import Address, CartItem, Product
from app.models.base import now_mysql_naive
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
CENT = Decimal("0.01")


class ResourceNotFoundError(RuntimeError):
    """Raised when a requested product, address, or cart item does not exist."""


class ForbiddenActionError(RuntimeError):
    """Raised when a merchant/buyer attempts to mutate another tenant's resource."""


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _product_response(product: Product) -> ProductResponse:
    return ProductResponse(
        id=str(product.id),
        shop_number=str(product.shop_number),
        title=product.title,
        description=product.description,
        price=product.price,
        stock=product.stock,
        status=product.status,
        image_url=product.image_url,
    )


def _cart_response(item: CartItem, product: Product) -> CartItemResponse:
    return CartItemResponse(
        id=str(item.id),
        product_id=str(product.id),
        shop_number=str(product.shop_number),
        title=product.title,
        unit_price=product.price,
        quantity=item.quantity,
        subtotal=_money(product.price * item.quantity),
    )


def _address_response(address: Address) -> AddressResponse:
    return AddressResponse(
        id=str(address.id),
        receiver_name=address.receiver_name,
        phone=address.phone,
        province=address.province,
        city=address.city,
        detail=address.detail,
        is_default=address.is_default,
    )


class CatalogService:
    """Handles products, merchant SKU management, buyer cart, and addresses."""

    async def list_products(
        self, session: AsyncSession, *, shop_number: int | None = None, keyword: str | None = None
    ) -> list[ProductResponse]:
        """List active (`status=1`) products with optional shop/keyword filters."""
        stmt = select(Product).where(Product.status == 1)
        if shop_number is not None:
            stmt = stmt.where(Product.shop_number == shop_number)
        if keyword is not None and keyword.strip():
            pattern = f"%{_escape_like(keyword.strip())}%"
            stmt = stmt.where(
                or_(
                    Product.title.like(pattern, escape="\\"),
                    Product.description.like(pattern, escape="\\"),
                )
            )
        stmt = stmt.order_by(Product.id.desc())
        products = (await session.scalars(stmt)).all()
        return [_product_response(product) for product in products]

    async def list_merchant_products(
        self, session: AsyncSession, *, shop_number: int
    ) -> list[ProductResponse]:
        """List every product owned by the merchant, including inactive listings."""
        products = (
            await session.scalars(
                select(Product)
                .where(Product.shop_number == shop_number)
                .order_by(Product.id.desc())
            )
        ).all()
        return [_product_response(product) for product in products]

    async def create_product(
        self, session: AsyncSession, *, shop_number: int, req: ProductCreateRequest
    ) -> ProductResponse:
        """Create a product bound strictly to the authenticated merchant's `shop_number`."""
        product = Product(
            shop_number=shop_number,
            title=req.title,
            description=req.description,
            price=req.price,
            stock=req.stock,
            status=req.status,
            image_url=req.image_url,
        )
        session.add(product)
        await session.commit()
        await session.refresh(product)
        logger.info("catalog_product_created", product_id=product.id, shop_number=shop_number)
        return _product_response(product)

    async def update_product(
        self,
        session: AsyncSession,
        *,
        product_id: int,
        shop_number: int,
        req: ProductUpdateRequest,
    ) -> ProductResponse:
        """Update product fields after verifying `product.shop_number == shop_number`."""
        product = await session.get(Product, product_id)
        if product is None:
            raise ResourceNotFoundError("product not found")
        if product.shop_number != shop_number:
            raise ForbiddenActionError("product does not belong to this shop")
        updates = req.model_dump(exclude_unset=True, exclude_none=True)
        if "image_url" in req.model_fields_set and req.image_url is None:
            updates["image_url"] = None
        for field, value in updates.items():
            setattr(product, field, value)
        product.updated_at = now_mysql_naive()
        await session.commit()
        await session.refresh(product)
        logger.info("catalog_product_updated", product_id=product.id, shop_number=shop_number)
        return _product_response(product)

    async def upsert_cart_item(
        self, session: AsyncSession, *, user_id: int, req: CartItemUpsertRequest
    ) -> CartItemResponse:
        """Add or update a buyer's cart item for an active product (unique user/product)."""
        product_id = int(req.product_id)
        product = await session.get(Product, product_id)
        if product is None or product.status != 1:
            raise ResourceNotFoundError("product not found or inactive")
        item = await session.scalar(
            select(CartItem).where(CartItem.user_id == user_id, CartItem.product_id == product_id)
        )
        if item is None:
            item = CartItem(
                user_id=user_id,
                product_id=product_id,
                shop_number=product.shop_number,
                quantity=req.quantity,
            )
            session.add(item)
        else:
            item.quantity = req.quantity
            item.shop_number = product.shop_number
            item.updated_at = now_mysql_naive()
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            product = await session.get(Product, product_id)
            if product is None or product.status != 1:
                raise ResourceNotFoundError("product not found or inactive") from None
            item = await session.scalar(
                select(CartItem).where(
                    CartItem.user_id == user_id, CartItem.product_id == product_id
                )
            )
            if item is None:
                raise ResourceNotFoundError("cart item could not be saved") from None
            item.quantity = req.quantity
            item.shop_number = product.shop_number
            item.updated_at = now_mysql_naive()
            await session.commit()
        await session.refresh(item)
        await session.refresh(product)
        logger.info("catalog_cart_upserted", user_id=user_id, product_id=product_id)
        return _cart_response(item, product)

    async def list_cart(self, session: AsyncSession, *, user_id: int) -> list[CartItemResponse]:
        """Return buyer's cart items joined with live product pricing."""
        rows = (
            await session.execute(
                select(CartItem, Product)
                .join(Product, Product.id == CartItem.product_id)
                .where(CartItem.user_id == user_id)
                .order_by(CartItem.id.desc())
            )
        ).all()
        return [_cart_response(item, product) for item, product in rows]

    async def remove_cart_item(
        self, session: AsyncSession, *, user_id: int, product_id: int
    ) -> None:
        """Remove one product from the buyer's cart."""
        item = await session.scalar(
            select(CartItem).where(CartItem.user_id == user_id, CartItem.product_id == product_id)
        )
        if item is None:
            raise ResourceNotFoundError("cart item not found")
        await session.execute(
            delete(CartItem).where(CartItem.user_id == user_id, CartItem.product_id == product_id)
        )
        await session.commit()
        logger.info("catalog_cart_removed", user_id=user_id, product_id=product_id)

    async def create_address(
        self, session: AsyncSession, *, user_id: int, req: AddressCreateRequest
    ) -> AddressResponse:
        """Create a shipping address and atomically switch default when requested."""
        try:
            if req.is_default:
                await session.execute(
                    update(Address)
                    .where(Address.user_id == user_id, Address.is_default.is_(True))
                    .values(is_default=False)
                )
            address = Address(
                user_id=user_id,
                receiver_name=req.receiver_name,
                phone=req.phone,
                province=req.province,
                city=req.city,
                detail=req.detail,
                is_default=req.is_default,
            )
            session.add(address)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        await session.refresh(address)
        logger.info("catalog_address_created", user_id=user_id, address_id=address.id)
        return _address_response(address)

    async def list_addresses(self, session: AsyncSession, *, user_id: int) -> list[AddressResponse]:
        """List shipping addresses belonging to `user_id`, default first."""
        addresses = (
            await session.scalars(
                select(Address)
                .where(Address.user_id == user_id)
                .order_by(Address.is_default.desc(), Address.id.desc())
            )
        ).all()
        return [_address_response(address) for address in addresses]

    async def set_default_address(
        self, session: AsyncSession, *, user_id: int, address_id: int
    ) -> AddressResponse:
        """Atomically mark one owned address as the buyer's only default address."""
        address = await session.get(Address, address_id)
        if address is None or address.user_id != user_id:
            raise ResourceNotFoundError("address not found")
        try:
            await session.execute(
                update(Address).where(Address.user_id == user_id).values(is_default=False)
            )
            address.is_default = True
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        await session.refresh(address)
        logger.info("catalog_default_address_switched", user_id=user_id, address_id=address_id)
        return _address_response(address)

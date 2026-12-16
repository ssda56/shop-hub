"""Product catalog (merchant-isolated), shopping cart, and shipping address service."""

import re
from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple, cast

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import Address, CartItem, Product
from app.models.base import now_mysql_naive
from app.schemas import (
    AddressCreateRequest,
    AddressResponse,
    AddressUpdateRequest,
    CartItemResponse,
    CartItemUpsertRequest,
    CatalogCategoryFacet,
    CatalogProductsResponse,
    CatalogShopOption,
    ProductCategory,
    ProductCreateRequest,
    ProductResponse,
    ProductSort,
    ProductUpdateRequest,
)

logger = get_logger(__name__)
CENT = Decimal("0.01")
PRODUCT_CATEGORY_ORDER: tuple[ProductCategory, ...] = (
    "PERIPHERALS",
    "DISPLAY",
    "AUDIO",
    "CHARGING",
    "ACCESSORIES",
)
PRODUCT_CATEGORY_LABELS: dict[ProductCategory, str] = {
    "PERIPHERALS": "键鼠外设",
    "DISPLAY": "显示设备",
    "AUDIO": "音频耳机",
    "CHARGING": "充电配件",
    "ACCESSORIES": "桌面配件",
}
MAX_SEARCH_UNITS = 24
_MIN_ALNUM_TOKEN_LENGTH = 2
_CJK_RUN_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ALNUM_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")
_SEARCH_SYNONYMS: dict[str, tuple[str, ...]] = {
    "拓展": ("扩展",),
    "扩展": ("拓展",),
    "充电头": ("充电器",),
    "充电器": ("充电头",),
    "音响": ("音箱",),
    "音箱": ("音响",),
    "显示屏": ("显示器",),
    "显示器": ("显示屏",),
    "type-c": ("usb-c",),
    "usb-c": ("type-c",),
    "笔记本": ("电脑",),
    "电脑": ("笔记本",),
}


class ResourceNotFoundError(RuntimeError):
    """Raised when a requested product, address, or cart item does not exist."""


class ForbiddenActionError(RuntimeError):
    """Raised when a merchant/buyer attempts to mutate another tenant's resource."""


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class _SearchPlan(NamedTuple):
    phrase: str
    tokens: tuple[str, ...]
    bigrams: tuple[str, ...]
    chars: tuple[str, ...]
    synonyms: tuple[str, ...]
    units: tuple[str, ...]


def _unique_terms(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in values if value))


def _has_searchable_characters(value: str) -> bool:
    return bool(_CJK_RUN_PATTERN.search(value) or _ALNUM_TOKEN_PATTERN.search(value))


def _build_search_plan(keyword: str) -> _SearchPlan:
    """Split a keyword into runs, CJK chars/bigrams, alphanumeric tokens, and synonyms."""
    normalized = keyword.strip().lower()
    phrase = normalized if _has_searchable_characters(normalized) else ""
    tokens = _unique_terms(
        token
        for token in _ALNUM_TOKEN_PATTERN.findall(normalized)
        if len(token) >= _MIN_ALNUM_TOKEN_LENGTH
    )
    chars: list[str] = []
    bigrams: list[str] = []
    for run in _CJK_RUN_PATTERN.findall(normalized):
        chars.extend(run)
        bigrams.extend(run[index : index + 2] for index in range(len(run) - 1))
    unique_chars = _unique_terms(chars)
    unique_bigrams = _unique_terms(bigrams)
    base_terms = (phrase, *tokens, *unique_bigrams, *unique_chars)
    synonyms = _unique_terms(
        synonym
        for term in base_terms
        for synonym in _SEARCH_SYNONYMS.get(term, ())
        if synonym != term
    )
    units = _unique_terms((phrase, *synonyms, *tokens, *unique_bigrams, *unique_chars))
    return _SearchPlan(
        phrase=phrase,
        tokens=tokens,
        bigrams=unique_bigrams,
        chars=unique_chars,
        synonyms=synonyms,
        units=units[:MAX_SEARCH_UNITS],
    )


def _search_score(product: Product, plan: _SearchPlan) -> int:
    """Weight exact phrase, synonym, token, bigram, and single-character matches."""
    title = (product.title or "").lower()
    description = (product.description or "").lower()
    score = 0
    if plan.phrase:
        if plan.phrase in title:
            score += 100
        if plan.phrase in description:
            score += 45
    for synonym in plan.synonyms:
        if synonym in title:
            score += 70
        if synonym in description:
            score += 35
    for term in (*plan.tokens, *plan.bigrams):
        if term in title:
            score += 20
        if term in description:
            score += 8
    for char in plan.chars:
        if char in title:
            score += 10
        if char in description:
            score += 3
    return score


def _product_response(product: Product) -> ProductResponse:
    return ProductResponse(
        id=str(product.id),
        shop_number=str(product.shop_number),
        title=product.title,
        description=product.description,
        price=product.price,
        stock=product.stock,
        status=product.status,
        category=cast(ProductCategory, product.category),
        sales_count=product.sales_count,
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
        self,
        session: AsyncSession,
        *,
        shop_number: int | None = None,
        keyword: str | None = None,
        category: ProductCategory | None = None,
    ) -> list[ProductResponse]:
        """List active (`status=1`) products with optional shop/category/keyword filters."""
        stmt = select(Product).where(Product.status == 1)
        if shop_number is not None:
            stmt = stmt.where(Product.shop_number == shop_number)
        if category is not None:
            stmt = stmt.where(Product.category == category)
        if keyword is not None and keyword.strip():
            plan = _build_search_plan(keyword.strip())
            if not plan.units:
                return []
            conditions = [
                condition
                for unit in plan.units
                for condition in (
                    Product.title.like(f"%{_escape_like(unit)}%", escape="\\"),
                    Product.description.like(f"%{_escape_like(unit)}%", escape="\\"),
                )
            ]
            products = (await session.scalars(stmt.where(or_(*conditions)))).all()
            scored = [(product, _search_score(product, plan)) for product in products]
            ranked = sorted(
                (item for item in scored if item[1] > 0),
                key=lambda item: (-item[1], -item[0].id),
            )
            return [_product_response(product) for product, _score in ranked]
        products = (await session.scalars(stmt.order_by(Product.id.desc()))).all()
        return [_product_response(product) for product in products]

    async def list_catalog_products(
        self,
        session: AsyncSession,
        *,
        category: ProductCategory | None = None,
        keyword: str | None = None,
        shop_number: int | None = None,
        min_price: Decimal | None = None,
        max_price: Decimal | None = None,
        in_stock_only: bool = False,
        sort: ProductSort = "comprehensive",
        page: int = 1,
        page_size: int = 8,
    ) -> CatalogProductsResponse:
        """Query active products with filters, stable ranking, and global facets."""
        stmt = select(Product).where(Product.status == 1)
        if category is not None:
            stmt = stmt.where(Product.category == category)
        if shop_number is not None:
            stmt = stmt.where(Product.shop_number == shop_number)
        if min_price is not None:
            stmt = stmt.where(Product.price >= min_price)
        if max_price is not None:
            stmt = stmt.where(Product.price <= max_price)
        if in_stock_only:
            stmt = stmt.where(Product.stock > 0)

        keyword_text = keyword.strip() if keyword else ""
        start = (page - 1) * page_size
        page_products: list[Product]
        if keyword_text:
            plan = _build_search_plan(keyword_text)
            if not plan.units:
                ranked: list[tuple[Product, int]] = []
            else:
                conditions = [
                    condition
                    for unit in plan.units
                    for condition in (
                        Product.title.like(f"%{_escape_like(unit)}%", escape="\\"),
                        Product.description.like(f"%{_escape_like(unit)}%", escape="\\"),
                    )
                ]
                products = (await session.scalars(stmt.where(or_(*conditions)))).all()
                ranked = [
                    (product, score)
                    for product in products
                    if (score := _search_score(product, plan)) > 0
                ]
                if sort == "comprehensive":
                    ranked.sort(key=lambda item: (-item[1], -item[0].sales_count, -item[0].id))
                elif sort == "sales_desc":
                    ranked.sort(key=lambda item: (-item[0].sales_count, -item[0].id))
                elif sort == "price_asc":
                    ranked.sort(key=lambda item: (item[0].price, -item[0].id))
                else:
                    ranked.sort(key=lambda item: (-item[0].price, -item[0].id))
            total = len(ranked)
            page_products = [product for product, _score in ranked[start : start + page_size]]
        else:
            count_stmt = select(func.count()).select_from(stmt.subquery())
            total = int(await session.scalar(count_stmt) or 0)
            if sort == "price_asc":
                sorted_stmt = stmt.order_by(Product.price.asc(), Product.id.desc())
            elif sort == "price_desc":
                sorted_stmt = stmt.order_by(Product.price.desc(), Product.id.desc())
            else:
                sorted_stmt = stmt.order_by(Product.sales_count.desc(), Product.id.desc())
            page_products = list(
                (await session.scalars(sorted_stmt.offset(start).limit(page_size))).all()
            )

        category_rows = (
            await session.execute(
                select(Product.category, func.count())
                .where(Product.status == 1)
                .group_by(Product.category)
            )
        ).all()
        category_counts = {str(code): int(count) for code, count in category_rows}
        categories = [
            CatalogCategoryFacet(
                code=code,
                label=PRODUCT_CATEGORY_LABELS[code],
                count=category_counts.get(code, 0),
            )
            for code in PRODUCT_CATEGORY_ORDER
        ]
        shop_rows = (
            await session.execute(
                select(Product.shop_number, func.count())
                .where(Product.status == 1)
                .group_by(Product.shop_number)
                .order_by(Product.shop_number.asc())
            )
        ).all()
        shops = [
            CatalogShopOption(shop_number=str(shop_number_value), product_count=int(count))
            for shop_number_value, count in shop_rows
        ]
        return CatalogProductsResponse(
            items=[_product_response(product) for product in page_products],
            total=total,
            page=page,
            page_size=page_size,
            has_more=page * page_size < total,
            categories=categories,
            shops=shops,
        )

    async def get_product(self, session: AsyncSession, product_id: int) -> ProductResponse:
        """Return one active product by ID, or raise when it is missing or inactive."""
        product = await session.scalar(
            select(Product).where(Product.id == product_id, Product.status == 1)
        )
        if product is None:
            raise ResourceNotFoundError("product not found or inactive")
        return _product_response(product)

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
            category=req.category,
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

    async def update_address(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        address_id: int,
        req: AddressUpdateRequest,
    ) -> AddressResponse:
        """Patch one owned address; setting default clears the previous default atomically."""
        address = await session.get(Address, address_id)
        if address is None or address.user_id != user_id:
            raise ResourceNotFoundError("address not found")
        updates = req.model_dump(exclude_unset=True, exclude_none=True)
        try:
            if updates.get("is_default") is True:
                await session.execute(
                    update(Address)
                    .where(Address.user_id == user_id, Address.is_default.is_(True))
                    .values(is_default=False)
                )
            for field, value in updates.items():
                setattr(address, field, value)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        await session.refresh(address)
        logger.info("catalog_address_updated", user_id=user_id, address_id=address_id)
        return _address_response(address)

    async def delete_address(self, session: AsyncSession, *, user_id: int, address_id: int) -> None:
        """Delete one owned address idempotently."""
        address = await session.get(Address, address_id)
        if address is None or address.user_id != user_id:
            raise ResourceNotFoundError("address not found")
        try:
            await session.delete(address)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        logger.info("catalog_address_deleted", user_id=user_id, address_id=address_id)

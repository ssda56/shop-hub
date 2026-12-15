"""Phase 2: CatalogService product, cart, and address tests on real SQLite."""

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas import (
    AddressCreateRequest,
    CartItemUpsertRequest,
    ProductCreateRequest,
    ProductUpdateRequest,
)
from app.services.catalog_service import (
    CatalogService,
    ForbiddenActionError,
    ResourceNotFoundError,
)


def _product_req(title: str, price: str, stock: int, status: int = 1) -> ProductCreateRequest:
    return ProductCreateRequest(
        title=title,
        description=f"{title} 的描述",
        price=Decimal(price),
        stock=stock,
        status=status,  # type: ignore[arg-type]
    )


def _address_req(detail: str, *, is_default: bool = False) -> AddressCreateRequest:
    return AddressCreateRequest(
        receiver_name="张三",
        phone="13800001234",
        province="山东省",
        city="青岛市",
        detail=detail,
        is_default=is_default,
    )


async def test_merchant_products_enforce_shop_isolation(db_session: AsyncSession) -> None:
    service = CatalogService()
    created = await service.create_product(
        db_session, shop_number=10001, req=_product_req("静音键盘", "299.00", 5)
    )
    assert created.shop_number == "10001"
    assert created.price == Decimal("299.00")

    with pytest.raises(ForbiddenActionError):
        await service.update_product(
            db_session,
            product_id=int(created.id),
            shop_number=20002,
            req=ProductUpdateRequest(price=Decimal("199.00")),
        )
    with pytest.raises(ResourceNotFoundError):
        await service.update_product(
            db_session,
            product_id=999_999,
            shop_number=10001,
            req=ProductUpdateRequest(title="不存在"),
        )

    updated = await service.update_product(
        db_session,
        product_id=int(created.id),
        shop_number=10001,
        req=ProductUpdateRequest(title="静音机械键盘", stock=9, status=1),
    )
    assert updated.title == "静音机械键盘"
    assert updated.stock == 9
    assert updated.price == Decimal("299.00")


async def test_list_products_filters_active_shop_and_keyword(db_session: AsyncSession) -> None:
    service = CatalogService()
    await service.create_product(
        db_session, shop_number=10001, req=_product_req("机械键盘", "299.00", 5)
    )
    await service.create_product(
        db_session, shop_number=10001, req=_product_req("机械鼠标", "99.00", 8)
    )
    await service.create_product(
        db_session, shop_number=20002, req=_product_req("机械键盘", "199.00", 3)
    )
    await service.create_product(
        db_session, shop_number=10001, req=_product_req("下架键盘", "59.00", 1, status=0)
    )

    all_active = await service.list_products(db_session)
    assert len(all_active) == 3
    shop_only = await service.list_products(db_session, shop_number=10001)
    assert {item.title for item in shop_only} == {"机械键盘", "机械鼠标"}
    keyword = await service.list_products(db_session, keyword="键盘")
    assert {item.title for item in keyword} == {"机械键盘"}
    both = await service.list_products(db_session, shop_number=10001, keyword="鼠标")
    assert [item.title for item in both] == ["机械鼠标"]


async def test_cart_upsert_update_list_and_remove(db_session: AsyncSession) -> None:
    service = CatalogService()
    product = await service.create_product(
        db_session, shop_number=10001, req=_product_req("机械键盘", "299.00", 5)
    )
    inactive = await service.create_product(
        db_session, shop_number=10001, req=_product_req("下架键盘", "59.00", 1, status=0)
    )

    first = await service.upsert_cart_item(
        db_session,
        user_id=1001,
        req=CartItemUpsertRequest(product_id=product.id, quantity=1),
    )
    assert first.quantity == 1
    assert first.subtotal == Decimal("299.00")
    assert first.title == "机械键盘"

    second = await service.upsert_cart_item(
        db_session,
        user_id=1001,
        req=CartItemUpsertRequest(product_id=product.id, quantity=3),
    )
    assert second.id == first.id
    assert second.quantity == 3
    assert second.subtotal == Decimal("897.00")

    items = await service.list_cart(db_session, user_id=1001)
    assert [item.product_id for item in items] == [product.id]
    assert await service.list_cart(db_session, user_id=2002) == []

    with pytest.raises(ResourceNotFoundError):
        await service.upsert_cart_item(
            db_session,
            user_id=1001,
            req=CartItemUpsertRequest(product_id=inactive.id, quantity=1),
        )

    await service.remove_cart_item(db_session, user_id=1001, product_id=int(product.id))
    assert await service.list_cart(db_session, user_id=1001) == []
    with pytest.raises(ResourceNotFoundError):
        await service.remove_cart_item(db_session, user_id=1001, product_id=int(product.id))


async def test_default_address_switch_is_atomic_and_user_scoped(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    first = await service.create_address(
        db_session, user_id=1001, req=_address_req("地址一号店", is_default=True)
    )
    second = await service.create_address(db_session, user_id=1001, req=_address_req("地址二号店"))
    third = await service.create_address(
        db_session, user_id=1001, req=_address_req("地址三号店", is_default=True)
    )
    other = await service.create_address(
        db_session, user_id=2002, req=_address_req("另一个用户的默认地址", is_default=True)
    )

    addresses = await service.list_addresses(db_session, user_id=1001)
    defaults = [address for address in addresses if address.is_default]
    assert [address.id for address in defaults] == [third.id]
    assert first.id != second.id

    switched = await service.set_default_address(
        db_session, user_id=1001, address_id=int(second.id)
    )
    assert switched.is_default is True
    addresses = await service.list_addresses(db_session, user_id=1001)
    defaults = [address for address in addresses if address.is_default]
    assert [address.id for address in defaults] == [second.id]
    other_addresses = await service.list_addresses(db_session, user_id=2002)
    assert [address.id for address in other_addresses] == [other.id]
    assert other_addresses[0].is_default is True

    with pytest.raises(ResourceNotFoundError):
        await service.set_default_address(db_session, user_id=1001, address_id=int(other.id))

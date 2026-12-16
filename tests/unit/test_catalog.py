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


async def test_get_product_returns_active_and_rejects_inactive_or_missing(
    db_session: AsyncSession,
) -> None:
    service = CatalogService()
    active = await service.create_product(
        db_session, shop_number=10001, req=_product_req("上架键盘", "199.00", 4)
    )
    inactive = await service.create_product(
        db_session, shop_number=10001, req=_product_req("下架键盘", "99.00", 1, status=0)
    )

    fetched = await service.get_product(db_session, int(active.id))
    assert fetched.id == active.id
    assert fetched.title == "上架键盘"
    assert fetched.status == 1
    assert fetched.stock == 4

    with pytest.raises(ResourceNotFoundError):
        await service.get_product(db_session, int(inactive.id))
    with pytest.raises(ResourceNotFoundError):
        await service.get_product(db_session, 999_999)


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


_SEARCH_PRODUCTS: tuple[tuple[str, str], ...] = (
    ("静音无线机械键盘", "87 键热插拔轴体，蓝牙与 2.4G 双模连接，办公游戏两相宜。"),
    ("人体工学垂直鼠标", "57 度自然握姿，减轻手腕压力，支持多设备一键切换。"),
    (
        "27 英寸 4K IPS 显示器",
        "3840x2160 分辨率，98% DCI-P3 色域，支持 65W Type-C 反向充电。",
    ),
    ("氮化镓 65W 充电器", "双 Type-C 加 USB-A 三口输出，折叠插脚，出差旅行便携。"),
    ("便携蓝牙音箱", "IPX7 防水，12 小时续航，支持双音箱立体声串联。"),
    ("主动降噪头戴耳机", "混合主动降噪，40 小时续航，可折叠收纳，通勤优选。"),
    ("铝合金笔记本支架", "六档高度调节，镂空散热，承重 10kg，适配 11 至 17 英寸笔记本。"),
    ("USB-C 七合一扩展坞", "4K HDMI、千兆网口、SD 读卡器与 100W 供电，一线连接全部外设。"),
)


async def _seed_search_products(session: AsyncSession) -> None:
    service = CatalogService()
    for title, description in _SEARCH_PRODUCTS:
        await service.create_product(
            session,
            shop_number=10001,
            req=ProductCreateRequest(
                title=title,
                description=description,
                price=Decimal("10.00"),
                stock=5,
            ),
        )


async def test_keyword_search_matches_related_characters_and_synonyms(
    db_session: AsyncSession,
) -> None:
    await _seed_search_products(db_session)
    service = CatalogService()

    expanded = await service.list_products(db_session, keyword="拓展")
    assert expanded[0].title == "USB-C 七合一扩展坞"

    charger = await service.list_products(db_session, keyword="充电头")
    assert charger[0].title == "氮化镓 65W 充电器"

    headphones = await service.list_products(db_session, keyword="降噪耳机")
    assert headphones[0].title == "主动降噪头戴耳机"

    for keyword in ("扩展", "usb-c", "USB", "UsB-C"):
        titles = [item.title for item in await service.list_products(db_session, keyword=keyword)]
        assert "USB-C 七合一扩展坞" in titles
    assert (await service.list_products(db_session, keyword="扩展"))[0].title == (
        "USB-C 七合一扩展坞"
    )


async def test_keyword_search_ranks_partial_matches_by_relevance(
    db_session: AsyncSession,
) -> None:
    await _seed_search_products(db_session)
    service = CatalogService()

    results = await service.list_products(db_session, keyword="无线鼠标")
    titles = [item.title for item in results]
    assert titles[:2] == ["人体工学垂直鼠标", "静音无线机械键盘"]
    assert "USB-C 七合一扩展坞" in titles[2:]


async def test_keyword_search_returns_empty_for_unrelated_terms_and_wildcards(
    db_session: AsyncSession,
) -> None:
    await _seed_search_products(db_session)
    service = CatalogService()

    for keyword in ("火星飞船", "zzznotfound", "%", "_", "%%", "-"):
        assert await service.list_products(db_session, keyword=keyword) == []


async def test_keyword_search_keeps_active_and_shop_filters(db_session: AsyncSession) -> None:
    service = CatalogService()
    await service.create_product(
        db_session, shop_number=10001, req=_product_req("机械键盘", "299.00", 5)
    )
    await service.create_product(
        db_session, shop_number=20002, req=_product_req("机械键盘", "199.00", 5)
    )
    await service.create_product(
        db_session, shop_number=10001, req=_product_req("下架无线键盘", "59.00", 1, status=0)
    )

    scoped = await service.list_products(db_session, shop_number=10001, keyword="无线键盘")
    assert [item.title for item in scoped] == ["机械键盘"]
    unscoped = await service.list_products(db_session, keyword="无线键盘")
    assert {item.title for item in unscoped} == {"机械键盘"}
    assert len(unscoped) == 2

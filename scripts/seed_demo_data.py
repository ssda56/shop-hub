"""Seed deterministic demo buyer, merchant, admin, address, and sample products."""

import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.core.database import DatabaseManager
from app.core.security import UserRole, hash_password
from app.models import Address, Product, User
from app.schemas import ProductCategory

DEMO_BUYER_USERNAME: Final = "buyer_demo"
DEMO_MERCHANT_USERNAME: Final = "merchant_demo"
DEMO_ADMIN_USERNAME: Final = "admin_demo"
DEMO_PASSWORD: Final = "demo123456"
DEMO_MERCHANT_SHOP_NUMBER: Final = 10001
DEMO_ADDRESS: Final = {
    "receiver_name": "演示买家",
    "phone": "13800001234",
    "province": "山东省",
    "city": "青岛市",
    "detail": "市南区香港中路 88 号示例大厦 1203 室",
}
DEMO_PRODUCTS: Final[tuple[tuple[str, str, Decimal, int, ProductCategory], ...]] = (
    (
        "静音无线机械键盘",
        "87 键热插拔轴体，蓝牙与 2.4G 双模连接，办公游戏两相宜。",
        Decimal("299.00"),
        120,
        "PERIPHERALS",
    ),
    (
        "人体工学垂直鼠标",
        "57 度自然握姿，减轻手腕压力，支持多设备一键切换。",
        Decimal("129.00"),
        200,
        "PERIPHERALS",
    ),
    (
        "27 英寸 4K IPS 显示器",
        "3840x2160 分辨率，98% DCI-P3 色域，支持 65W Type-C 反向充电。",
        Decimal("1599.00"),
        40,
        "DISPLAY",
    ),
    (
        "氮化镓 65W 充电器",
        "双 Type-C 加 USB-A 三口输出，折叠插脚，出差旅行便携。",
        Decimal("99.00"),
        300,
        "CHARGING",
    ),
    (
        "便携蓝牙音箱",
        "IPX7 防水，12 小时续航，支持双音箱立体声串联。",
        Decimal("199.00"),
        150,
        "AUDIO",
    ),
    (
        "主动降噪头戴耳机",
        "混合主动降噪，40 小时续航，可折叠收纳，通勤优选。",
        Decimal("499.00"),
        80,
        "AUDIO",
    ),
    (
        "铝合金笔记本支架",
        "六档高度调节，镂空散热，承重 10kg，适配 11 至 17 英寸笔记本。",
        Decimal("89.00"),
        260,
        "ACCESSORIES",
    ),
    (
        "USB-C 七合一扩展坞",
        "4K HDMI、千兆网口、SD 读卡器与 100W 供电，一线连接全部外设。",
        Decimal("159.00"),
        180,
        "ACCESSORIES",
    ),
)


async def _ensure_user(
    session: AsyncSession,
    username: str,
    *,
    role: UserRole,
    shop_number: int | None = None,
) -> User:
    user = await session.scalar(select(User).where(User.username == username))
    if user is not None:
        return user
    user = User(
        username=username,
        password_hash=hash_password(DEMO_PASSWORD),
        role=role.value,
        shop_number=shop_number,
    )
    session.add(user)
    await session.flush()
    return user


async def _ensure_default_address(session: AsyncSession, user_id: int) -> Address:
    address = await session.scalar(
        select(Address)
        .where(Address.user_id == user_id)
        .order_by(Address.is_default.desc(), Address.id.asc())
        .limit(1)
    )
    if address is not None:
        return address
    address = Address(user_id=user_id, is_default=True, **DEMO_ADDRESS)
    session.add(address)
    await session.flush()
    return address


async def seed_demo_data(db: DatabaseManager | None = None) -> dict[str, int]:
    """Idempotently seed demo accounts, a default address, and sample products."""
    if db is not None:
        return await _seed_demo_data(db)
    own_db = DatabaseManager(get_settings())
    try:
        return await _seed_demo_data(own_db)
    finally:
        await own_db.close()


async def _seed_demo_data(db: DatabaseManager) -> dict[str, int]:
    async with db.sessionmaker() as session:
        buyer = await _ensure_user(session, DEMO_BUYER_USERNAME, role=UserRole.BUYER)
        await _ensure_user(
            session,
            DEMO_MERCHANT_USERNAME,
            role=UserRole.MERCHANT,
            shop_number=DEMO_MERCHANT_SHOP_NUMBER,
        )
        admin = await _ensure_user(session, DEMO_ADMIN_USERNAME, role=UserRole.ADMIN)
        await _ensure_default_address(session, buyer.id)
        titles = [title for title, _description, _price, _stock, _category in DEMO_PRODUCTS]
        existing_products = {
            product.title: product
            for product in (
                await session.scalars(
                    select(Product).where(
                        Product.shop_number == DEMO_MERCHANT_SHOP_NUMBER,
                        Product.title.in_(titles),
                    )
                )
            ).all()
        }
        for title, description, price, stock, category in DEMO_PRODUCTS:
            existing = existing_products.get(title)
            if existing is not None:
                existing.category = category
                continue
            session.add(
                Product(
                    shop_number=DEMO_MERCHANT_SHOP_NUMBER,
                    title=title,
                    description=description,
                    price=price,
                    stock=stock,
                    status=1,
                    category=category,
                )
            )
        await session.commit()
        users_count = int(await session.scalar(select(func.count()).select_from(User)) or 0)
        products_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Product)
                .where(Product.shop_number == DEMO_MERCHANT_SHOP_NUMBER)
            )
            or 0
        )
        addresses_count = int(
            await session.scalar(
                select(func.count()).select_from(Address).where(Address.user_id == buyer.id)
            )
            or 0
        )
    return {
        "users": users_count,
        "products": products_count,
        "addresses": addresses_count,
        "admin_user_id": admin.id,
    }


async def main() -> None:
    summary = await seed_demo_data()
    print(
        "Demo data ready: "
        f"users={summary['users']} "
        f"products={summary['products']} "
        f"addresses={summary['addresses']}"
    )
    print(f"Buyer login: {DEMO_BUYER_USERNAME} / {DEMO_PASSWORD}")
    print(
        f"Merchant login: {DEMO_MERCHANT_USERNAME} / {DEMO_PASSWORD} "
        f"(shop_number={DEMO_MERCHANT_SHOP_NUMBER})"
    )
    print(f"Admin login: {DEMO_ADMIN_USERNAME} / {DEMO_PASSWORD}")


if __name__ == "__main__":
    asyncio.run(main())

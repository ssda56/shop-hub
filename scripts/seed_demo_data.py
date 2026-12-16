"""Seed deterministic multi-merchant demo data without touching live catalog fields."""

import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from typing import Final, NamedTuple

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


class DemoMerchant(NamedTuple):
    """One deterministic merchant login bound to its own shop."""

    username: str
    password: str
    role: UserRole
    shop_number: int


class DemoProduct(NamedTuple):
    """One deterministic product definition for a demo merchant shop."""

    shop_number: int
    title: str
    description: str
    price: Decimal
    stock: int
    category: ProductCategory


DEMO_MERCHANTS: Final[tuple[DemoMerchant, ...]] = (
    DemoMerchant(
        username=DEMO_MERCHANT_USERNAME,
        password=DEMO_PASSWORD,
        role=UserRole.MERCHANT,
        shop_number=DEMO_MERCHANT_SHOP_NUMBER,
    ),
    DemoMerchant(
        username="merchant_display",
        password=DEMO_PASSWORD,
        role=UserRole.MERCHANT,
        shop_number=10002,
    ),
    DemoMerchant(
        username="merchant_audio",
        password=DEMO_PASSWORD,
        role=UserRole.MERCHANT,
        shop_number=10003,
    ),
    DemoMerchant(
        username="merchant_power",
        password=DEMO_PASSWORD,
        role=UserRole.MERCHANT,
        shop_number=10004,
    ),
)

DEMO_PRODUCTS: Final[tuple[DemoProduct, ...]] = (
    # Shop 10001 keeps the original eight demo titles, categories, and shop binding.
    DemoProduct(
        shop_number=10001,
        title="静音无线机械键盘",
        description="87 键热插拔轴体，蓝牙与 2.4G 双模连接，办公游戏两相宜。",
        price=Decimal("299.00"),
        stock=120,
        category="PERIPHERALS",
    ),
    DemoProduct(
        shop_number=10001,
        title="人体工学垂直鼠标",
        description="57 度自然握姿，减轻手腕压力，支持多设备一键切换。",
        price=Decimal("129.00"),
        stock=200,
        category="PERIPHERALS",
    ),
    DemoProduct(
        shop_number=10001,
        title="27 英寸 4K IPS 显示器",
        description="3840x2160 分辨率，98% DCI-P3 色域，支持 65W Type-C 反向充电。",
        price=Decimal("1599.00"),
        stock=40,
        category="DISPLAY",
    ),
    DemoProduct(
        shop_number=10001,
        title="氮化镓 65W 充电器",
        description="双 Type-C 加 USB-A 三口输出，折叠插脚，出差旅行便携。",
        price=Decimal("99.00"),
        stock=300,
        category="CHARGING",
    ),
    DemoProduct(
        shop_number=10001,
        title="便携蓝牙音箱",
        description="IPX7 防水，12 小时续航，支持双音箱立体声串联。",
        price=Decimal("199.00"),
        stock=150,
        category="AUDIO",
    ),
    DemoProduct(
        shop_number=10001,
        title="主动降噪头戴耳机",
        description="混合主动降噪，40 小时续航，可折叠收纳，通勤优选。",
        price=Decimal("499.00"),
        stock=80,
        category="AUDIO",
    ),
    DemoProduct(
        shop_number=10001,
        title="铝合金笔记本支架",
        description="六档高度调节，镂空散热，承重 10kg，适配 11 至 17 英寸笔记本。",
        price=Decimal("89.00"),
        stock=260,
        category="ACCESSORIES",
    ),
    DemoProduct(
        shop_number=10001,
        title="USB-C 七合一扩展坞",
        description="4K HDMI、千兆网口、SD 读卡器与 100W 供电，一线连接全部外设。",
        price=Decimal("159.00"),
        stock=180,
        category="ACCESSORIES",
    ),
    # Shop 10002: display devices and desktop peripherals.
    DemoProduct(
        shop_number=10002,
        title="32 英寸 4K 专业设计显示器",
        description="31.5 英寸 4K UHD 面板，98% DCI-P3 广色域，出厂校色，适合设计与影像工作。",
        price=Decimal("2899.00"),
        stock=18,
        category="DISPLAY",
    ),
    DemoProduct(
        shop_number=10002,
        title="27 英寸 2K 240Hz 电竞显示器",
        description="2560x1440 分辨率，240Hz 高刷新率与 1ms 响应，支持 Adaptive-Sync，竞技优选。",
        price=Decimal("1699.00"),
        stock=0,
        category="DISPLAY",
    ),
    DemoProduct(
        shop_number=10002,
        title="24 英寸 2K 高清办公显示器",
        description="2560x1440 IPS 面板，三边微边框，支持 75Hz 刷新率与低蓝光护眼，办公更省心。",
        price=Decimal("899.00"),
        stock=42,
        category="DISPLAY",
    ),
    DemoProduct(
        shop_number=10002,
        title="15.6 英寸便携式 IPS 副屏",
        description="1080P 全高清 IPS 雾面屏，双 Type-C 一线连接，轻薄便携，轻松扩展第二块屏幕。",
        price=Decimal("699.00"),
        stock=36,
        category="DISPLAY",
    ),
    DemoProduct(
        shop_number=10002,
        title="三模无线触控板",
        description="支持蓝牙、2.4G 与有线三模连接，大面积玻璃触控板，多指手势提升桌面效率。",
        price=Decimal("179.00"),
        stock=70,
        category="PERIPHERALS",
    ),
    # Shop 10003: audio headphones and keyboard/mouse peripherals.
    DemoProduct(
        shop_number=10003,
        title="开放式运动蓝牙耳机",
        description="耳挂式开放声场设计，IPX5 防汗，单次续航 8 小时，运动中也能感知环境音。",
        price=Decimal("259.00"),
        stock=120,
        category="AUDIO",
    ),
    DemoProduct(
        shop_number=10003,
        title="真无线主动降噪耳机",
        description="混合主动降噪与通透模式，入耳式舒适佩戴，搭配充电盒综合续航 30 小时。",
        price=Decimal("399.00"),
        stock=0,
        category="AUDIO",
    ),
    DemoProduct(
        shop_number=10003,
        title="桌面无线蓝牙回音壁",
        description="紧凑条形机身，双全频单元与被动低音辐射器，蓝牙 5.3 连接，提升桌面影音体验。",
        price=Decimal("599.00"),
        stock=28,
        category="AUDIO",
    ),
    DemoProduct(
        shop_number=10003,
        title="75% 配列三模机械键盘",
        description="75% 紧凑配列，支持蓝牙、2.4G 与有线连接，全键热插拔，南向 RGB 背光。",
        price=Decimal("459.00"),
        stock=55,
        category="PERIPHERALS",
    ),
    DemoProduct(
        shop_number=10003,
        title="轻量化双模无线游戏鼠标",
        description="约 65g 轻量化机身，原相传感器最高 26000 DPI，支持 2.4G 与有线双模连接。",
        price=Decimal("219.00"),
        stock=140,
        category="PERIPHERALS",
    ),
    # Shop 10004: charging accessories, docking stations, and desk accessories.
    DemoProduct(
        shop_number=10004,
        title="氮化镓 140W 四口桌面充电器",
        description="三个 Type-C 与一个 USB-A 输出，支持 PD 3.1 快充协议，同时为笔记本和手机供电。",
        price=Decimal("399.00"),
        stock=90,
        category="CHARGING",
    ),
    DemoProduct(
        shop_number=10004,
        title="20000mAh 自带线快充移动电源",
        description="内置 Type-C 快充线，支持 65W 双向快充，数显电量，可同时为多台设备补电。",
        price=Decimal("169.00"),
        stock=160,
        category="CHARGING",
    ),
    DemoProduct(
        shop_number=10004,
        title="95W 双向快充氮化镓充电器",
        description="95W 大功率输出，双 Type-C 接口，可折叠插脚，轻巧机身兼顾差旅与桌面使用。",
        price=Decimal("149.00"),
        stock=110,
        category="CHARGING",
    ),
    DemoProduct(
        shop_number=10004,
        title="100W 编织 USB-C 快充数据线",
        description="高密度尼龙编织线身，支持 100W 供电与 480Mbps 数据传输，1.5 米长度更灵活。",
        price=Decimal("39.00"),
        stock=220,
        category="CHARGING",
    ),
    DemoProduct(
        shop_number=10004,
        title="USB4 十一合一桌面扩展坞",
        description="双 4K 显示输出、2.5G 网口、USB4 与读卡器，支持 100W PD 供电，打造整洁工作区。",
        price=Decimal("699.00"),
        stock=40,
        category="ACCESSORIES",
    ),
    DemoProduct(
        shop_number=10004,
        title="桌面理线收纳套装",
        description="包含磁吸理线器、魔术贴扎带与桌面固线夹，让充电线和数据线各归其位。",
        price=Decimal("59.00"),
        stock=180,
        category="ACCESSORIES",
    ),
)


async def _ensure_user(
    session: AsyncSession,
    username: str,
    *,
    role: UserRole,
    password: str = DEMO_PASSWORD,
    shop_number: int | None = None,
) -> User:
    user = await session.scalar(select(User).where(User.username == username))
    if user is not None:
        return user
    user = User(
        username=username,
        password_hash=hash_password(password),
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
    """Idempotently seed demo accounts, one address, and four merchant catalogs."""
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
        for merchant in DEMO_MERCHANTS:
            await _ensure_user(
                session,
                merchant.username,
                role=merchant.role,
                password=merchant.password,
                shop_number=merchant.shop_number,
            )
        admin = await _ensure_user(session, DEMO_ADMIN_USERNAME, role=UserRole.ADMIN)
        await _ensure_default_address(session, buyer.id)

        shop_numbers = tuple(merchant.shop_number for merchant in DEMO_MERCHANTS)
        existing_products = {
            (product.shop_number, product.title): product
            for product in (
                await session.scalars(select(Product).where(Product.shop_number.in_(shop_numbers)))
            ).all()
        }
        for item in DEMO_PRODUCTS:
            existing = existing_products.get((item.shop_number, item.title))
            if existing is not None:
                # Existing catalog rows only get a category repair; live merchandising
                # fields such as image, price, stock, and sales stay untouched.
                if existing.category != item.category:
                    existing.category = item.category
                continue
            session.add(
                Product(
                    shop_number=item.shop_number,
                    title=item.title,
                    description=item.description,
                    price=item.price,
                    stock=item.stock,
                    status=1,
                    category=item.category,
                )
            )
        await session.commit()

        users_count = int(await session.scalar(select(func.count()).select_from(User)) or 0)
        merchant_usernames = tuple(merchant.username for merchant in DEMO_MERCHANTS)
        merchants_count = int(
            await session.scalar(
                select(func.count())
                .select_from(User)
                .where(
                    User.username.in_(merchant_usernames),
                    User.role == UserRole.MERCHANT.value,
                )
            )
            or 0
        )
        products_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Product)
                .where(Product.shop_number.in_(shop_numbers))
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
        "merchants": merchants_count,
        "products": products_count,
        "addresses": addresses_count,
        "admin_user_id": admin.id,
    }


async def main() -> None:
    summary = await seed_demo_data()
    print(
        "Demo data ready: "
        f"users={summary['users']} "
        f"merchants={summary['merchants']} "
        f"products={summary['products']} "
        f"addresses={summary['addresses']}"
    )
    print(f"Buyer login: {DEMO_BUYER_USERNAME} / {DEMO_PASSWORD} (shop_number=None)")
    for merchant in DEMO_MERCHANTS:
        print(
            f"Merchant login: {merchant.username} / {merchant.password} "
            f"(shop_number={merchant.shop_number})"
        )
    print(f"Admin login: {DEMO_ADMIN_USERNAME} / {DEMO_PASSWORD} (shop_number=None)")


if __name__ == "__main__":
    asyncio.run(main())

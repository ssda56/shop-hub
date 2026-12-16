"""Seed deterministic multi-merchant demo data without touching live catalog fields."""

import asyncio
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.core.database import DatabaseManager
from app.core.security import UserRole, hash_password
from app.models import Address, Product, ProductReview, User
from app.models.base import now_mysql_naive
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


class DemoReview(NamedTuple):
    """One deterministic seeded review with a synthetic historical order id."""

    order_id: int
    shop_number: int
    product_title: str
    reviewer_display_name: str
    rating: int
    content: str
    is_anonymous: bool
    merchant_reply: str | None
    age_days: int
    age_hours: int
    reply_delay_hours: int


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

DEMO_REVIEWS: Final[tuple[DemoReview, ...]] = (
    # Shop 10001: the keyboard spans 5/4/3/2 stars so filters and distribution are visible.
    DemoReview(
        order_id=900000000001,
        shop_number=10001,
        product_title="静音无线机械键盘",
        reviewer_display_name="林晓舟",
        rating=5,
        content="键帽手感很稳，晚上加班敲代码也不吵到室友。蓝牙切换笔记本很顺，第一次连上之后基本是秒连。",
        is_anonymous=False,
        merchant_reply="谢谢您的认可，键帽和轴体的手感我们也反复调过几轮，能得到您的喜欢很开心。后续使用中有任何问题，随时联系我们。",
        age_days=2,
        age_hours=3,
        reply_delay_hours=8,
    ),
    DemoReview(
        order_id=900000000002,
        shop_number=10001,
        product_title="静音无线机械键盘",
        reviewer_display_name="资深键盘收藏家",
        rating=4,
        content=(
            "87 键布局省地方，Mac 和 Windows 切换都正常。"
            "唯一想挑的是空格键声音比字母区稍微空一点，整体这个价位很值。"
        ),
        is_anonymous=False,
        merchant_reply=None,
        age_days=5,
        age_hours=2,
        reply_delay_hours=0,
    ),
    DemoReview(
        order_id=900000000003,
        shop_number=10001,
        product_title="静音无线机械键盘",
        reviewer_display_name="工位上的咖啡",
        rating=3,
        content=(
            "手感没得说，不过我拿到这把的右 Shift 有点晃，客服说可以寄回检测，暂时先用着。"
            "希望后续批次品控再稳一点。"
        ),
        is_anonymous=False,
        merchant_reply=(
            "很抱歉给您带来不好的体验，右 Shift 的晃动确实不该出现。"
            "您方便时联系店铺客服，我们安排寄回检测并承担运费，也会把这一批的抽检情况反馈给仓库。"
        ),
        age_days=7,
        age_hours=1,
        reply_delay_hours=10,
    ),
    DemoReview(
        order_id=900000000004,
        shop_number=10001,
        product_title="静音无线机械键盘",
        reviewer_display_name="海边的风",
        rating=2,
        content="连接我的旧笔记本偶尔会断连，重连要关开一次开关；键盘本身挺好看，但这几天用下来有点影响工作。已经按客服建议升级固件，还在观察。",
        is_anonymous=True,
        merchant_reply="抱歉给您添麻烦了，旧设备兼容问题我们已同步给技术同事。升级固件后如果仍有断连，请把系统版本和连接方式发给客服，我们继续帮您跟进，必要时为您换新。",
        age_days=9,
        age_hours=4,
        reply_delay_hours=17,
    ),
    DemoReview(
        order_id=900000000005,
        shop_number=10001,
        product_title="27 英寸 4K IPS 显示器",
        reviewer_display_name="摄影爱好者老陈",
        rating=5,
        content=(
            "修图时高光和暗部过渡很自然，Type-C 一线连笔记本也省了桌面空间。"
            "出厂亮度偏高，调完之后眼睛舒服很多。"
        ),
        is_anonymous=False,
        merchant_reply=None,
        age_days=3,
        age_hours=5,
        reply_delay_hours=0,
    ),
    # Shop 10002: display-focused reviews across the 32-inch and 24-inch monitors.
    DemoReview(
        order_id=900000000006,
        shop_number=10002,
        product_title="32 英寸 4K 专业设计显示器",
        reviewer_display_name="设计系小周",
        rating=5,
        content="做排版和修图都很稳，色温和公司那台校准过的显示器很接近。支架升降范围大，站着改稿也不用垫书。",
        is_anonymous=False,
        merchant_reply="感谢您的细致反馈，能成为您工作台上的主力屏我们很荣幸。后续若有色彩管理方面的问题，欢迎随时咨询。",
        age_days=4,
        age_hours=3,
        reply_delay_hours=9,
    ),
    DemoReview(
        order_id=900000000007,
        shop_number=10002,
        product_title="32 英寸 4K 专业设计显示器",
        reviewer_display_name="夜航船",
        rating=4,
        content=(
            "屏幕素质对得起价格，雾面屏在窗边办公也基本不反光。"
            "就是 OSD 摇杆的位置有点靠后，第一次设置找了半天。"
        ),
        is_anonymous=True,
        merchant_reply=None,
        age_days=6,
        age_hours=5,
        reply_delay_hours=0,
    ),
    DemoReview(
        order_id=900000000008,
        shop_number=10002,
        product_title="32 英寸 4K 专业设计显示器",
        reviewer_display_name="做视频的老王",
        rating=3,
        content="出厂校色确实省心，接剪辑主机颜色很稳。不过我这台的底座升降阻尼偏松，调整高度时会轻微回弹，希望品控再细一点。",
        is_anonymous=False,
        merchant_reply="很抱歉底座阻尼的问题影响了您的使用体验，这属于装配公差控制不到位。请私信店铺客服登记，我们为您更换底座，同时已提醒质检同事加强抽检。",
        age_days=8,
        age_hours=2,
        reply_delay_hours=19,
    ),
    DemoReview(
        order_id=900000000009,
        shop_number=10002,
        product_title="24 英寸 2K 高清办公显示器",
        reviewer_display_name="行政小夏",
        rating=5,
        content="公司给财务同事配了三台，字迹清晰，长时间看表格眼睛没那么累。接口够用，开箱插上就能干活。",
        is_anonymous=False,
        merchant_reply="感谢您为单位采购选择我们，批量使用中如果有任何设置或售后需求，可以直接联系店铺，我们会优先响应。",
        age_days=10,
        age_hours=1,
        reply_delay_hours=6,
    ),
    # Shop 10003: audio reviews plus a candid charging complaint on the earbuds.
    DemoReview(
        order_id=900000000010,
        shop_number=10003,
        product_title="开放式运动蓝牙耳机",
        reviewer_display_name="晨跑第五年",
        rating=5,
        content="晨跑戴了一周，开放声场让对方来车的声音听得见，出汗后也没滑。音质偏清亮，听播客和流行够用，跑步时安全感比入耳式好。",
        is_anonymous=False,
        merchant_reply="谢谢您坚持晨跑还抽空分享体验，开放式的安全感正是我们设计时最看重的。运动后记得用干布擦一下充电触点，能让耳机更耐用。",
        age_days=3,
        age_hours=1,
        reply_delay_hours=11,
    ),
    DemoReview(
        order_id=900000000011,
        shop_number=10003,
        product_title="真无线主动降噪耳机",
        reviewer_display_name="通勤一小时",
        rating=4,
        content="地铁上开降噪能隔掉大部分轰隆声，人声还留一点，报站反而更安心。触控有点灵敏，摘耳机时偶尔误触切歌，习惯之后好一些。",
        is_anonymous=False,
        merchant_reply=None,
        age_days=5,
        age_hours=6,
        reply_delay_hours=0,
    ),
    DemoReview(
        order_id=900000000012,
        shop_number=10003,
        product_title="真无线主动降噪耳机",
        reviewer_display_name="加班的阿远",
        rating=2,
        content="右耳偶尔充不进电，放回盒子要重新按一下才亮灯；联系客服换了一次，新耳机目前正常，但来回折腾了快一周，希望后续出厂检测再仔细些。",
        is_anonymous=True,
        merchant_reply="很抱歉因为充电问题让您多跑了一趟，也感谢您愿意再给换新后的耳机一次机会。您的反馈已转给品质同事，之后如有异常可以直接联系客服走快速处理。",
        age_days=7,
        age_hours=3,
        reply_delay_hours=20,
    ),
    DemoReview(
        order_id=900000000013,
        shop_number=10003,
        product_title="桌面无线蓝牙回音壁",
        reviewer_display_name="客厅电影夜",
        rating=5,
        content="放在电视柜上不占地方，看剧时人声很干净，低音比想象中扎实。蓝牙连手机放歌也稳，小客厅完全够用。",
        is_anonymous=False,
        merchant_reply=None,
        age_days=11,
        age_hours=2,
        reply_delay_hours=0,
    ),
    # Shop 10004: charging gear from several desk setups, including one anonymous 5-star.
    DemoReview(
        order_id=900000000014,
        shop_number=10004,
        product_title="氮化镓 140W 四口桌面充电器",
        reviewer_display_name="多设备打工人",
        rating=5,
        content="一个充电器同时带笔记本、平板和两台手机，桌面终于不用摆一排插头。连续用了一周没有明显发烫，出差少带两个充电头很省心。",
        is_anonymous=False,
        merchant_reply="感谢您的认可，能帮您把桌面和行李都减负，就是我们把四个口做进一个机身的意义。使用中如有任何疑问，随时找我们。",
        age_days=2,
        age_hours=6,
        reply_delay_hours=7,
    ),
    DemoReview(
        order_id=900000000015,
        shop_number=10004,
        product_title="氮化镓 140W 四口桌面充电器",
        reviewer_display_name="出差党小顾",
        rating=4,
        content="功率分配挺聪明，笔记本快满时手机会自动提速，出门带这一个就够了。满载时外壳还是有点温热，放在通风处会好很多。",
        is_anonymous=False,
        merchant_reply=None,
        age_days=4,
        age_hours=4,
        reply_delay_hours=0,
    ),
    DemoReview(
        order_id=900000000016,
        shop_number=10004,
        product_title="氮化镓 140W 四口桌面充电器",
        reviewer_display_name="桌面极简派",
        rating=5,
        content=(
            "桌面上少了好几个黑白充电头，只留这一块白色小方块，看着清爽多了。"
            "三个 C 口都标得很清楚，盲插也不会认错线。"
        ),
        is_anonymous=True,
        merchant_reply="谢谢您喜欢这套简洁的桌面方案，后面我们会继续把标识和接口布局做得更直观。祝您使用愉快！",
        age_days=6,
        age_hours=3,
        reply_delay_hours=12,
    ),
    DemoReview(
        order_id=900000000017,
        shop_number=10004,
        product_title="20000mAh 自带线快充移动电源",
        reviewer_display_name="高铁常客",
        rating=4,
        content="自重确实不轻，不过自带线很粗实，高铁上给手机补了两次电还剩不少。数显电量很实用，不用猜还剩多少。",
        is_anonymous=False,
        merchant_reply="您说得实在，大容量和便携之间我们做了取舍。很高兴自带线和数显帮上了忙，祝您每次出行都顺利。",
        age_days=8,
        age_hours=4,
        reply_delay_hours=15,
    ),
    DemoReview(
        order_id=900000000018,
        shop_number=10004,
        product_title="100W 编织 USB-C 快充数据线",
        reviewer_display_name="桌搭新手小满",
        rating=5,
        content="线身编织很密，弯折几次没有出现折痕，接头处也结实。拿来给笔记本充电能跑满功率，一米五的长度从桌下走线刚刚好。",
        is_anonymous=False,
        merchant_reply=None,
        age_days=12,
        age_hours=1,
        reply_delay_hours=0,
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
        await session.flush()
        seeded_products = {
            (product.shop_number, product.title): product
            for product in (
                await session.scalars(select(Product).where(Product.shop_number.in_(shop_numbers)))
            ).all()
        }
        seed_now = now_mysql_naive()
        review_order_ids = tuple(review.order_id for review in DEMO_REVIEWS)
        existing_review_keys = {
            (int(row[0]), int(row[1]))
            for row in (
                await session.execute(
                    select(ProductReview.order_id, ProductReview.product_id).where(
                        ProductReview.order_id.in_(review_order_ids)
                    )
                )
            ).all()
        }
        for item in DEMO_REVIEWS:
            product = seeded_products.get((item.shop_number, item.product_title))
            if product is None:
                raise RuntimeError(
                    f"demo product missing for review: {item.shop_number}/{item.product_title}"
                )
            review_key = (item.order_id, product.id)
            if review_key in existing_review_keys:
                # Seeded reviews are insert-only: never overwrite buyer edits or a
                # merchant reply that was already saved on a previous run.
                continue
            created_at = seed_now - timedelta(days=item.age_days, hours=item.age_hours)
            replied_at = (
                created_at + timedelta(hours=item.reply_delay_hours)
                if item.merchant_reply is not None
                else None
            )
            session.add(
                ProductReview(
                    order_id=item.order_id,
                    product_id=product.id,
                    shop_number=item.shop_number,
                    user_id=buyer.id,
                    reviewer_display_name=item.reviewer_display_name,
                    rating=item.rating,
                    content=item.content,
                    is_anonymous=item.is_anonymous,
                    merchant_reply=item.merchant_reply,
                    merchant_replied_at=replied_at,
                    created_at=created_at,
                    updated_at=replied_at or created_at,
                )
            )
            existing_review_keys.add(review_key)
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
        reviews_count = int(
            await session.scalar(select(func.count()).select_from(ProductReview)) or 0
        )
    return {
        "users": users_count,
        "merchants": merchants_count,
        "products": products_count,
        "addresses": addresses_count,
        "reviews": reviews_count,
        "admin_user_id": admin.id,
    }


async def main() -> None:
    summary = await seed_demo_data()
    print(
        "Demo data ready: "
        f"users={summary['users']} "
        f"merchants={summary['merchants']} "
        f"products={summary['products']} "
        f"addresses={summary['addresses']} "
        f"reviews={summary['reviews']}"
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

"""Offline review, rating, tenancy, reply, migration, and batch-serialization tests."""

import importlib
import importlib.util
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import event, func, select
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import UserRole, create_access_token
from app.core.snowflake import SnowflakeGenerator
from app.models import Base, Order, OrderItem, Product, ProductReview, User
from app.schemas import (
    MerchantReviewItem,
    MerchantReviewReplyRequest,
    MerchantReviewsResponse,
    ProductReviewItem,
    ProductReviewsResponse,
    ProductReviewSummary,
    ReviewCreateRequest,
)
from app.services.order_service import OrderService
from app.services.review_service import ReviewService
from tests.unit.coupon_stub import CouponStub

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "alembic" / "versions"
review_service_module = importlib.import_module("app.services.review_service")
NOW = datetime(2026, 8, 15, 12, 0, 0, 123456)
AVATAR_A = "/uploads/avatars/" + "a" * 32 + ".png"
AVATAR_B = "/uploads/avatars/" + "b" * 32 + ".jpg"
PRODUCT_IMAGE = "/uploads/products/" + "c" * 32 + ".webp"

REVIEW_USERS: dict[str, tuple[int, str, UserRole, int | None, str | None, str | None]] = {
    "buyer": (2001, "review_buyer", UserRole.BUYER, None, "清风", AVATAR_A),
    "other_buyer": (2002, "other_buyer", UserRole.BUYER, None, "明月", AVATAR_B),
    "merchant_10001": (3001, "rev_merchant_10001", UserRole.MERCHANT, 10001, None, None),
    "merchant_10002": (3002, "rev_merchant_10002", UserRole.MERCHANT, 10002, None, None),
    "admin": (4001, "rev_admin", UserRole.ADMIN, None, None, None),
}


@pytest.fixture(autouse=True)
async def _seed_review_users(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        for review_user in REVIEW_USERS.values():
            user_id, username, role, shop_number, nickname, avatar_url = review_user
            session.add(
                User(
                    id=user_id,
                    username=username,
                    password_hash="x",
                    role=role.value,
                    shop_number=shop_number,
                    nickname=nickname,
                    avatar_url=avatar_url,
                )
            )
        await session.commit()


def _headers(settings: Settings, key: str) -> dict[str, str]:
    user_id, username, role, shop_number, _nickname, _avatar = REVIEW_USERS[key]
    token = create_access_token(
        user_id=user_id,
        username=username,
        role=role,
        shop_number=shop_number,
        settings=settings,
    )
    return {"Authorization": "Bearer " + token}


def _build_app(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.review_service = ReviewService()
    app.state.order_service = OrderService(
        CouponStub().make_client(), SnowflakeGenerator(), settings
    )

    async def override_session() -> Iterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    return app


def _product(
    product_id: int,
    *,
    shop_number: int = 10001,
    title: str | None = None,
    image_url: str | None = None,
) -> Product:
    return Product(
        id=product_id,
        shop_number=shop_number,
        title=title or f"评价测试商品 {product_id}",
        description="review fixture product",
        price=Decimal("99.00"),
        stock=20,
        status=1,
        category="ACCESSORIES",
        sales_count=8,
        image_url=image_url,
    )


def _order(
    order_id: int,
    *,
    shop_number: int = 10001,
    user_id: int = 2001,
    status: str = "COMPLETED",
) -> Order:
    return Order(
        id=order_id,
        user_id=user_id,
        shop_number=shop_number,
        idempotency_key=f"review-order-{order_id}",
        status=status,
        original_amount=Decimal("99.00"),
        discount_amount=Decimal("0.00"),
        payable_amount=Decimal("99.00"),
        shipping_snapshot={"receiver_name": "评价测试买家"},
        expires_at=NOW + timedelta(minutes=15),
        paid_at=NOW,
        completed_at=NOW if status == "COMPLETED" else None,
    )


def _item(order_id: int, product_id: int, title: str | None = None) -> OrderItem:
    return OrderItem(
        order_id=order_id,
        product_id=product_id,
        title_snapshot=title or f"评价测试商品 {product_id}",
        unit_price_snapshot=Decimal("99.00"),
        quantity=1,
        subtotal=Decimal("99.00"),
    )


def _review(
    order_id: int,
    product_id: int,
    *,
    rating: int = 5,
    content: str = "真实使用后的评价内容",
    shop_number: int = 10001,
    user_id: int = 2001,
    reviewer_display_name: str | None = None,
    is_anonymous: bool = False,
    merchant_reply: str | None = None,
    merchant_replied_at: datetime | None = None,
    created_at: datetime | None = None,
) -> ProductReview:
    created = created_at or NOW
    return ProductReview(
        order_id=order_id,
        product_id=product_id,
        shop_number=shop_number,
        user_id=user_id,
        reviewer_display_name=reviewer_display_name,
        rating=rating,
        content=content,
        is_anonymous=is_anonymous,
        merchant_reply=merchant_reply,
        merchant_replied_at=merchant_replied_at,
        created_at=created,
        updated_at=merchant_replied_at or created,
    )


async def _add_products(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add_all(
            [
                _product(101, title="静音无线机械键盘", image_url=PRODUCT_IMAGE),
                _product(102, title="人体工学垂直鼠标"),
                _product(201, shop_number=10002, title="32 英寸 4K 专业设计显示器"),
            ]
        )
        await session.commit()


def _load_migration(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, MIGRATIONS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration(connection: Connection, name: str, action: str) -> None:
    module = _load_migration(name)
    migration_context = MigrationContext.configure(connection)
    with Operations.context(migration_context):
        getattr(module, action)()


def test_review_schemas_trim_validate_bounds_and_string_ids() -> None:
    request = ReviewCreateRequest(
        product_id="9007199254740993001",
        rating=5,
        content="  键盘手感很稳，连接也顺。  ",
        is_anonymous=True,
    )
    assert request.product_id == "9007199254740993001"
    assert request.content == "键盘手感很稳，连接也顺。"
    assert request.is_anonymous is True
    assert ReviewCreateRequest(product_id="101", rating=1, content="  好评  ").is_anonymous is False
    reply = MerchantReviewReplyRequest(reply="  感谢反馈，我们会继续改进。  ")
    assert reply.reply == "感谢反馈，我们会继续改进。"

    invalid_requests: list[dict[str, Any]] = [
        {"product_id": "0", "rating": 5, "content": "有效评价"},
        {"product_id": "-1", "rating": 5, "content": "有效评价"},
        {"product_id": "abc", "rating": 5, "content": "有效评价"},
        {"product_id": "101", "rating": 0, "content": "有效评价"},
        {"product_id": "101", "rating": 6, "content": "有效评价"},
        {"product_id": "101", "rating": 5, "content": "   "},
        {"product_id": "101", "rating": 5, "content": "好" * 501},
    ]
    for payload in invalid_requests:
        with pytest.raises(ValidationError):
            ReviewCreateRequest(**payload)
    for invalid_reply in ("   ", "回" * 501):
        with pytest.raises(ValidationError):
            MerchantReviewReplyRequest(reply=invalid_reply)

    summary = ProductReviewSummary(
        review_count=0, avg_rating=None, positive_rate=None, rating_counts={"5": 0}
    )
    public_item = ProductReviewItem(
        review_id="9007199254740993999",
        product_id="9007199254740993001",
        rating=5,
        content="有效评价",
        is_anonymous=False,
        reviewer_name="清风",
        reviewer_avatar_url=None,
        merchant_reply=None,
        merchant_replied_at=None,
        created_at=NOW,
    )
    merchant_item = MerchantReviewItem(
        **public_item.model_dump(),
        order_id="9007199254740993777",
        shop_number="10001",
        product_title="评价测试商品",
        product_image_url=None,
    )
    assert isinstance(public_item.review_id, str)
    assert isinstance(merchant_item.order_id, str)
    public_response = ProductReviewsResponse(
        summary=summary, items=[public_item], total=1, page=1, page_size=10, has_more=False
    )
    merchant_response = MerchantReviewsResponse(
        pending_reply_count=0,
        items=[merchant_item],
        total=1,
        page=1,
        page_size=10,
        has_more=False,
    )
    assert public_response.items[0].review_id == "9007199254740993999"
    assert merchant_response.items[0].order_id == "9007199254740993777"


def test_migration_0008_upgrade_and_downgrade_contract(tmp_path: Path) -> None:
    module = _load_migration("0008_add_product_reviews")
    assert module.revision == "0008_add_product_reviews"
    assert len(module.revision) <= 32
    assert module.down_revision == "0007_add_buyer_profile_tables"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'reviews_0008.db'}")

    def check_schema(connection: Connection) -> None:
        inspector = sa.inspect(connection)
        columns = {column["name"]: column for column in inspector.get_columns("t_product_review")}
        assert set(columns) == {
            "id",
            "order_id",
            "product_id",
            "shop_number",
            "user_id",
            "reviewer_display_name",
            "rating",
            "content",
            "is_anonymous",
            "merchant_reply",
            "merchant_replied_at",
            "created_at",
            "updated_at",
        }
        assert columns["id"]["primary_key"]
        assert columns["reviewer_display_name"]["nullable"] is True
        assert columns["merchant_reply"]["nullable"] is True
        assert columns["merchant_replied_at"]["nullable"] is True
        assert columns["is_anonymous"]["nullable"] is False
        indexes = {
            index["name"]: index["column_names"]
            for index in inspector.get_indexes("t_product_review")
        }
        assert indexes["idx_review_product_created"] == ["product_id", "created_at"]
        assert indexes["idx_review_product_rating"] == ["product_id", "rating"]
        assert indexes["idx_review_shop_created"] == ["shop_number", "created_at"]
        uniques = {
            item["name"]: item["column_names"]
            for item in inspector.get_unique_constraints("t_product_review")
        }
        assert uniques["uk_review_order_product"] == ["order_id", "product_id"]

    try:
        with engine.begin() as connection:
            _run_migration(connection, "0008_add_product_reviews", "upgrade")
            check_schema(connection)
        with engine.begin() as connection:
            _run_migration(connection, "0008_add_product_reviews", "downgrade")
            assert "t_product_review" not in sa.inspect(connection).get_table_names()
        with engine.begin() as connection:
            _run_migration(connection, "0008_add_product_reviews", "upgrade")
            check_schema(connection)
    finally:
        engine.dispose()


async def test_review_endpoints_enforce_role_boundaries(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        session.add(_order(9001))
        session.add(_item(9001, 101))
        await session.commit()
    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        valid_payload = {"product_id": "101", "rating": 5, "content": "确实好用"}
        anonymous_create = await client.post("/api/v1/orders/9001/reviews", json=valid_payload)
        assert anonymous_create.status_code == 401
        for key in ("merchant_10001", "admin"):
            denied = await client.post(
                "/api/v1/orders/9001/reviews",
                json=valid_payload,
                headers=_headers(test_settings, key),
            )
            assert denied.status_code == 403
        created = await client.post(
            "/api/v1/orders/9001/reviews",
            json=valid_payload,
            headers=_headers(test_settings, "buyer"),
        )
        assert created.status_code == 201
        review_id = created.json()["review_id"]

        public = await client.get("/api/v1/products/101/reviews")
        assert public.status_code == 200
        assert public.json()["total"] == 1
        merchant_get = await client.get("/api/v1/merchant/reviews")
        assert merchant_get.status_code == 401
        for key in ("buyer", "admin"):
            denied_get = await client.get(
                "/api/v1/merchant/reviews", headers=_headers(test_settings, key)
            )
            assert denied_get.status_code == 403
            denied_reply = await client.post(
                f"/api/v1/merchant/reviews/{review_id}/reply",
                json={"reply": "越权回复"},
                headers=_headers(test_settings, key),
            )
            assert denied_reply.status_code == 403
        for key in ("merchant_10001", "merchant_10002"):
            allowed = await client.get(
                "/api/v1/merchant/reviews", headers=_headers(test_settings, key)
            )
            assert allowed.status_code == 200


async def test_buyer_review_links_owned_completed_order_and_updates_flags(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        session.add(_order(9001))
        session.add_all([_item(9001, 101), _item(9001, 102)])
        await session.commit()
    app = _build_app(session_factory, test_settings)
    buyer_headers = _headers(test_settings, "buyer")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/orders/9001/reviews",
            json={
                "product_id": "101",
                "rating": 5,
                "content": "  键帽手感很稳，晚上打字也安静。  ",
            },
            headers=buyer_headers,
        )
        assert response.status_code == 201
        body = response.json()
        assert body["product_id"] == "101"
        assert isinstance(body["review_id"], str)
        assert body["rating"] == 5
        assert body["content"] == "键帽手感很稳，晚上打字也安静。"
        assert body["is_anonymous"] is False
        assert body["reviewer_name"] == "清风"
        assert body["reviewer_avatar_url"] == AVATAR_A
        assert body["merchant_reply"] is None
        assert body["merchant_replied_at"] is None
        assert body["created_at"]

        detail = await client.get("/api/v1/orders/9001", headers=buyer_headers)
        assert detail.status_code == 200
        items = {item["product_id"]: item for item in detail.json()["items"]}
        assert items["101"]["reviewed"] is True
        assert items["101"]["review_rating"] == 5
        assert items["102"]["reviewed"] is False
        assert items["102"]["review_rating"] is None
        buyer_list = await client.get("/api/v1/orders", headers=buyer_headers)
        assert buyer_list.status_code == 200
        assert buyer_list.json()[0]["items"] == detail.json()["items"]
        merchant_list = await client.get(
            "/api/v1/merchant/orders", headers=_headers(test_settings, "merchant_10001")
        )
        assert merchant_list.status_code == 200
        merchant_items = {item["product_id"]: item for item in merchant_list.json()[0]["items"]}
        assert merchant_items["101"]["reviewed"] is True
        assert merchant_items["101"]["review_rating"] == 5

    async with session_factory() as session:
        stored = await session.scalar(select(ProductReview).where(ProductReview.order_id == 9001))
        assert stored is not None
        assert stored.product_id == 101
        assert stored.shop_number == 10001
        assert stored.user_id == 2001
        assert stored.reviewer_display_name is None
        assert stored.is_anonymous is False


async def test_review_submission_rejects_bad_order_product_state_and_duplicates(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                _order(9001),
                _order(9002, user_id=2002),
                _order(9003, status="SHIPPED"),
                _order(9004, status="PAID"),
                _order(9005),
            ]
        )
        session.add_all(
            [
                _item(9001, 101),
                _item(9002, 101),
                _item(9003, 101),
                _item(9004, 101),
                _item(9005, 101),
            ]
        )
        await session.commit()
    app = _build_app(session_factory, test_settings)
    buyer_headers = _headers(test_settings, "buyer")
    payload_101 = {"product_id": "101", "rating": 5, "content": "真实评价"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        missing_order = await client.post(
            "/api/v1/orders/999999/reviews", json=payload_101, headers=buyer_headers
        )
        assert missing_order.status_code == 404
        foreign = await client.post(
            "/api/v1/orders/9002/reviews", json=payload_101, headers=buyer_headers
        )
        assert foreign.status_code == 403
        for non_completed_order in (9003, 9004):
            wrong_status = await client.post(
                f"/api/v1/orders/{non_completed_order}/reviews",
                json=payload_101,
                headers=buyer_headers,
            )
            assert wrong_status.status_code == 409
        not_ordered = await client.post(
            "/api/v1/orders/9001/reviews",
            json={"product_id": "102", "rating": 5, "content": "未购买商品"},
            headers=buyer_headers,
        )
        assert not_ordered.status_code in (404, 422)
        missing_product = await client.post(
            "/api/v1/orders/9001/reviews",
            json={"product_id": "999999", "rating": 5, "content": "不存在商品"},
            headers=buyer_headers,
        )
        assert missing_product.status_code in (404, 422)
        invalid_payloads = [
            {"product_id": "101", "rating": 0, "content": "评分过低"},
            {"product_id": "101", "rating": 6, "content": "评分过高"},
            {"product_id": "101", "rating": 5, "content": "   "},
            {"product_id": "0", "rating": 5, "content": "非法商品 ID"},
        ]
        for payload in invalid_payloads:
            invalid = await client.post(
                "/api/v1/orders/9001/reviews", json=payload, headers=buyer_headers
            )
            assert invalid.status_code == 422

        created = await client.post(
            "/api/v1/orders/9005/reviews", json=payload_101, headers=buyer_headers
        )
        assert created.status_code == 201
        duplicate = await client.post(
            "/api/v1/orders/9005/reviews",
            json={"product_id": "101", "rating": 1, "content": "重复评价不应覆盖"},
            headers=buyer_headers,
        )
        assert duplicate.status_code == 409
        malformed_path = await client.post(
            "/api/v1/orders/abc/reviews", json=payload_101, headers=buyer_headers
        )
        assert malformed_path.status_code == 422

    async with session_factory() as session:
        rows = (
            await session.scalars(select(ProductReview).where(ProductReview.order_id == 9005))
        ).all()
        assert len(rows) == 1
        assert rows[0].rating == 5
        assert rows[0].content == "真实评价"


async def test_reviewer_name_is_dynamic_masked_when_anonymous_and_seed_names_work(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        session.add_all([_order(9001), _order(9002, user_id=2002)])
        session.add_all([_item(9001, 101), _item(9001, 102), _item(9002, 101)])
        await session.commit()
    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post(
            "/api/v1/orders/9001/reviews",
            json={"product_id": "101", "rating": 5, "content": "公开昵称评价"},
            headers=_headers(test_settings, "buyer"),
        )
        assert created.status_code == 201
        assert created.json()["reviewer_name"] == "清风"
        assert created.json()["reviewer_avatar_url"] == AVATAR_A
        anonymous = await client.post(
            "/api/v1/orders/9001/reviews",
            json={"product_id": "102", "rating": 4, "content": "匿名评价", "is_anonymous": True},
            headers=_headers(test_settings, "buyer"),
        )
        assert anonymous.status_code == 201
        assert anonymous.json()["reviewer_name"] == "清***风"
        assert anonymous.json()["reviewer_avatar_url"] is None
        other = await client.post(
            "/api/v1/orders/9002/reviews",
            json={"product_id": "101", "rating": 5, "content": "另一位买家评价"},
            headers=_headers(test_settings, "other_buyer"),
        )
        assert other.status_code == 201

        async with session_factory() as session:
            buyer = await session.get(User, 2001)
            assert buyer is not None
            buyer.nickname = "山间清风"
            buyer.avatar_url = AVATAR_B
            session.add(
                _review(
                    990000000001,
                    101,
                    reviewer_display_name="海边的风",
                    is_anonymous=True,
                    content="种子匿名评价",
                    created_at=NOW - timedelta(days=2),
                )
            )
            session.add(
                _review(
                    990000000002,
                    101,
                    reviewer_display_name="林晓舟",
                    is_anonymous=False,
                    content="种子公开评价",
                    created_at=NOW - timedelta(days=3),
                )
            )
            await session.commit()
        public = await client.get("/api/v1/products/101/reviews", params={"page_size": 50})
        assert public.status_code == 200
        items = {item["content"]: item for item in public.json()["items"]}
        assert items["公开昵称评价"]["reviewer_name"] == "山间清风"
        assert items["公开昵称评价"]["reviewer_avatar_url"] == AVATAR_B
        assert items["另一位买家评价"]["reviewer_name"] == "明月"
        assert items["种子匿名评价"]["reviewer_name"] == "海***风"
        assert items["种子匿名评价"]["reviewer_avatar_url"] is None
        assert items["种子公开评价"]["reviewer_name"] == "林晓舟"
        assert items["种子公开评价"]["reviewer_avatar_url"] == AVATAR_B
        anonymous_list = await client.get("/api/v1/products/102/reviews")
        assert anonymous_list.status_code == 200
        anonymous_item = anonymous_list.json()["items"][0]
        assert anonymous_item["reviewer_name"] == "山***风"
        assert anonymous_item["reviewer_avatar_url"] is None

        async with session_factory() as session:
            stored = await session.scalar(
                select(ProductReview).where(
                    ProductReview.product_id == 102, ProductReview.content == "匿名评价"
                )
            )
            assert stored is not None
            assert stored.reviewer_display_name is None


async def test_product_review_summary_filters_sorting_and_pagination(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    app = _build_app(session_factory, test_settings)
    async with session_factory() as session:
        ratings = [4, 5, 5, 3, 2, 1]
        rows = []
        for index, rating in enumerate(ratings):
            created = NOW - timedelta(hours=1) if index < 2 else NOW - timedelta(hours=index)
            rows.append(
                _review(
                    9100 + index,
                    101,
                    rating=rating,
                    content=f"第 {index + 1} 条评价",
                    created_at=created,
                )
            )
        session.add_all(rows)
        await session.flush()
        first_id, second_id = rows[0].id, rows[1].id
        assert second_id > first_id
        # A second product exercises integer half-up rounding for positive_rate.
        for index, rating in enumerate([5, 3, 3, 3, 3, 3, 3, 3]):
            session.add(
                _review(
                    9200 + index,
                    102,
                    rating=rating,
                    content=f"口碑分布 {index + 1}",
                    created_at=NOW - timedelta(days=index + 1),
                )
            )
        await session.commit()
        expected_order = [
            str(second_id),
            str(first_id),
            str(rows[2].id),
            str(rows[3].id),
            str(rows[4].id),
            str(rows[5].id),
        ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        full = await client.get("/api/v1/products/101/reviews", params={"page_size": 50})
        assert full.status_code == 200
        body = full.json()
        assert body["summary"] == {
            "review_count": 6,
            "avg_rating": 3.33,
            "positive_rate": 50,
            "rating_counts": {"5": 2, "4": 1, "3": 1, "2": 1, "1": 1},
        }
        assert body["total"] == 6
        assert [item["review_id"] for item in body["items"]] == expected_order
        assert body["has_more"] is False

        pages = []
        for page in (1, 2, 3):
            response = await client.get(
                "/api/v1/products/101/reviews", params={"page": page, "page_size": 2}
            )
            assert response.status_code == 200
            pages.append(response.json())
        assert [len(body["items"]) for body in pages] == [2, 2, 2]
        assert [body["has_more"] for body in pages] == [True, True, False]
        assert [body["total"] for body in pages] == [6, 6, 6]
        assert [item["review_id"] for body in pages for item in body["items"]] == expected_order
        for page_body in pages:
            assert page_body["summary"] == pages[0]["summary"]

        expected_ratings = {
            "positive": [5, 4, 5],
            "neutral": [3],
            "negative": [2, 1],
        }
        expected_ids = {
            "positive": [str(second_id), str(first_id), str(rows[2].id)],
            "neutral": [str(rows[3].id)],
            "negative": [str(rows[4].id), str(rows[5].id)],
        }
        for filter_value, expected in expected_ratings.items():
            response = await client.get(
                "/api/v1/products/101/reviews",
                params={"filter": filter_value, "page_size": 2},
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["summary"] == body["summary"]
            assert payload["total"] == len(expected)
            assert [item["rating"] for item in payload["items"]] == expected[:2]
            assert payload["has_more"] is (len(expected) > 2)
            filtered_all = await client.get(
                "/api/v1/products/101/reviews",
                params={"filter": filter_value, "page_size": 50},
            )
            assert [item["review_id"] for item in filtered_all.json()["items"]] == expected_ids[
                filter_value
            ]

        rounding = await client.get("/api/v1/products/102/reviews")
        assert rounding.status_code == 200
        assert rounding.json()["summary"] == {
            "review_count": 8,
            "avg_rating": 3.25,
            "positive_rate": 13,
            "rating_counts": {"5": 1, "4": 0, "3": 7, "2": 0, "1": 0},
        }


async def test_empty_product_summary_public_access_and_query_validation(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/products/101/reviews", params={"page_size": 5})
        assert response.status_code == 200
        assert response.json() == {
            "summary": {
                "review_count": 0,
                "avg_rating": None,
                "positive_rate": None,
                "rating_counts": {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0},
            },
            "items": [],
            "total": 0,
            "page": 1,
            "page_size": 5,
            "has_more": False,
        }
        assert (await client.get("/api/v1/products/999999/reviews")).status_code == 404
        for params in (
            {"filter": "glowing"},
            {"page": 0},
            {"page_size": 0},
            {"page_size": 51},
        ):
            assert (
                await client.get("/api/v1/products/101/reviews", params=params)
            ).status_code == 422
        assert (await client.get("/api/v1/products/0/reviews")).status_code == 422


async def test_merchant_review_queries_are_shop_scoped_and_support_filters(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        rows = [
            _review(
                9301,
                101,
                rating=5,
                reviewer_display_name="用户甲",
                created_at=NOW - timedelta(hours=1),
            ),
            _review(
                9302,
                101,
                rating=4,
                reviewer_display_name="用户乙",
                merchant_reply="感谢支持",
                merchant_replied_at=NOW - timedelta(hours=2),
                created_at=NOW - timedelta(hours=2),
            ),
            _review(
                9303,
                102,
                rating=2,
                reviewer_display_name="加班的阿远",
                is_anonymous=True,
                created_at=NOW - timedelta(hours=3),
            ),
            _review(
                9304,
                201,
                rating=5,
                shop_number=10002,
                reviewer_display_name="显示店顾客",
                created_at=NOW - timedelta(hours=4),
            ),
            _review(
                9305,
                201,
                rating=3,
                shop_number=10002,
                reviewer_display_name="显示店中评",
                merchant_reply="已记录您的建议",
                merchant_replied_at=NOW - timedelta(hours=5),
                created_at=NOW - timedelta(hours=5),
            ),
        ]
        session.add_all(rows)
        await session.commit()
        ids = [row.id for row in rows]

    app = _build_app(session_factory, test_settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        own = await client.get(
            "/api/v1/merchant/reviews", headers=_headers(test_settings, "merchant_10001")
        )
        assert own.status_code == 200
        body = own.json()
        assert body["pending_reply_count"] == 2
        assert body["total"] == 3
        assert [item["review_id"] for item in body["items"]] == [
            str(ids[0]),
            str(ids[1]),
            str(ids[2]),
        ]
        assert all(item["shop_number"] == "10001" for item in body["items"])
        first = body["items"][0]
        assert first["order_id"] == "9301"
        assert first["product_title"] == "静音无线机械键盘"
        assert first["product_image_url"] == PRODUCT_IMAGE
        assert first["reviewer_name"] == "用户甲"
        reply = body["items"][1]
        assert reply["merchant_reply"] == "感谢支持"
        assert reply["merchant_replied_at"] is not None
        assert reply["product_title"] == "静音无线机械键盘"
        anonymous = body["items"][2]
        assert anonymous["reviewer_name"] == "加***远"
        assert anonymous["reviewer_avatar_url"] is None
        assert anonymous["product_title"] == "人体工学垂直鼠标"
        assert anonymous["product_image_url"] is None

        pending = await client.get(
            "/api/v1/merchant/reviews",
            params={"reply_status": "pending"},
            headers=_headers(test_settings, "merchant_10001"),
        )
        assert pending.status_code == 200
        assert pending.json()["pending_reply_count"] == 2
        assert pending.json()["total"] == 2
        assert [item["review_id"] for item in pending.json()["items"]] == [
            str(ids[0]),
            str(ids[2]),
        ]
        replied = await client.get(
            "/api/v1/merchant/reviews",
            params={"reply_status": "replied"},
            headers=_headers(test_settings, "merchant_10001"),
        )
        assert replied.json()["pending_reply_count"] == 2
        assert replied.json()["total"] == 1
        assert replied.json()["items"][0]["review_id"] == str(ids[1])

        expectations = {
            "positive": ([str(ids[0]), str(ids[1])], 2),
            "neutral": ([], 0),
            "negative": ([str(ids[2])], 1),
        }
        for rating_filter, (expected_ids, expected_total) in expectations.items():
            filtered = await client.get(
                "/api/v1/merchant/reviews",
                params={"rating_filter": rating_filter, "page_size": 50},
                headers=_headers(test_settings, "merchant_10001"),
            )
            assert filtered.status_code == 200
            payload = filtered.json()
            assert payload["pending_reply_count"] == 2
            assert payload["total"] == expected_total
            assert [item["review_id"] for item in payload["items"]] == expected_ids
        combined = await client.get(
            "/api/v1/merchant/reviews",
            params={"reply_status": "pending", "rating_filter": "positive"},
            headers=_headers(test_settings, "merchant_10001"),
        )
        assert combined.json()["total"] == 1
        assert combined.json()["items"][0]["review_id"] == str(ids[0])
        paged_one = await client.get(
            "/api/v1/merchant/reviews",
            params={"page": 1, "page_size": 2},
            headers=_headers(test_settings, "merchant_10001"),
        )
        paged_two = await client.get(
            "/api/v1/merchant/reviews",
            params={"page": 2, "page_size": 2},
            headers=_headers(test_settings, "merchant_10001"),
        )
        assert paged_one.json()["has_more"] is True
        assert [item["review_id"] for item in paged_one.json()["items"]] == [
            str(ids[0]),
            str(ids[1]),
        ]
        assert paged_two.json()["has_more"] is False
        assert [item["review_id"] for item in paged_two.json()["items"]] == [str(ids[2])]

        other = await client.get(
            "/api/v1/merchant/reviews", headers=_headers(test_settings, "merchant_10002")
        )
        assert other.status_code == 200
        assert other.json()["pending_reply_count"] == 1
        assert other.json()["total"] == 2
        assert [item["review_id"] for item in other.json()["items"]] == [str(ids[3]), str(ids[4])]
        assert all(item["shop_number"] == "10002" for item in other.json()["items"])
        other_positive = await client.get(
            "/api/v1/merchant/reviews",
            params={"rating_filter": "positive"},
            headers=_headers(test_settings, "merchant_10002"),
        )
        assert [item["review_id"] for item in other_positive.json()["items"]] == [str(ids[3])]
        other_neutral = await client.get(
            "/api/v1/merchant/reviews",
            params={"rating_filter": "neutral"},
            headers=_headers(test_settings, "merchant_10002"),
        )
        assert [item["review_id"] for item in other_neutral.json()["items"]] == [str(ids[4])]
        for params in (
            {"reply_status": "waiting"},
            {"rating_filter": "glowing"},
            {"page": 0},
            {"page_size": 51},
        ):
            invalid = await client.get(
                "/api/v1/merchant/reviews",
                params=params,
                headers=_headers(test_settings, "merchant_10001"),
            )
            assert invalid.status_code == 422


async def test_merchant_reply_is_tenant_scoped_creates_updates_and_refreshes_time(
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        first = _review(9401, 101, content="希望回复这条")
        other_shop = _review(9402, 201, shop_number=10002, content="别家的评价")
        session.add_all([first, other_shop])
        await session.commit()
        first_id, other_id = first.id, other_shop.id

    first_time = datetime(2026, 8, 16, 9, 0, 0)
    second_time = datetime(2026, 8, 16, 10, 30, 0)
    clock = iter([first_time, second_time])
    monkeypatch.setattr(review_service_module, "now_mysql_naive", lambda: next(clock))
    app = _build_app(session_factory, test_settings)
    owner_headers = _headers(test_settings, "merchant_10001")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post(
            f"/api/v1/merchant/reviews/{first_id}/reply",
            json={"reply": "  感谢反馈，我们会继续改进。"},
            headers=owner_headers,
        )
        assert created.status_code == 200
        body = created.json()
        assert body["review_id"] == str(first_id)
        assert body["merchant_reply"] == "感谢反馈，我们会继续改进。"
        assert body["merchant_replied_at"].startswith("2026-08-16T09:00:00")
        assert body["product_title"] == "静音无线机械键盘"
        updated = await client.post(
            f"/api/v1/merchant/reviews/{first_id}/reply",
            json={"reply": "已更新回复：感谢您的耐心反馈。"},
            headers=owner_headers,
        )
        assert updated.status_code == 200
        updated_body = updated.json()
        assert updated_body["merchant_reply"] == "已更新回复：感谢您的耐心反馈。"
        assert updated_body["merchant_replied_at"].startswith("2026-08-16T10:30:00")

        cross_shop = await client.post(
            f"/api/v1/merchant/reviews/{other_id}/reply",
            json={"reply": "跨店回复"},
            headers=owner_headers,
        )
        assert cross_shop.status_code == 403
        reverse_cross = await client.post(
            f"/api/v1/merchant/reviews/{first_id}/reply",
            json={"reply": "反向越权"},
            headers=_headers(test_settings, "merchant_10002"),
        )
        assert reverse_cross.status_code == 403
        missing = await client.post(
            "/api/v1/merchant/reviews/999999/reply",
            json={"reply": "不存在评价"},
            headers=owner_headers,
        )
        assert missing.status_code == 404
        for invalid_payload in ({"reply": "   "}, {"reply": "回" * 501}):
            invalid = await client.post(
                f"/api/v1/merchant/reviews/{first_id}/reply",
                json=invalid_payload,
                headers=owner_headers,
            )
            assert invalid.status_code == 422
        assert (
            await client.post(
                "/api/v1/merchant/reviews/0/reply", json={"reply": "ok"}, headers=owner_headers
            )
        ).status_code == 422

        after = await client.get("/api/v1/merchant/reviews", headers=owner_headers)
        assert after.status_code == 200
        assert after.json()["pending_reply_count"] == 0
        assert after.json()["items"][0]["merchant_reply"] == "已更新回复：感谢您的耐心反馈。"
        public = await client.get("/api/v1/products/101/reviews")
        assert public.json()["items"][0]["merchant_reply"] == "已更新回复：感谢您的耐心反馈。"
        other_public = await client.get("/api/v1/products/201/reviews")
        assert other_public.json()["items"][0]["merchant_reply"] is None

    async with session_factory() as session:
        stored = await session.get(ProductReview, first_id)
        assert stored is not None
        assert stored.merchant_reply == "已更新回复：感谢您的耐心反馈。"
        assert stored.merchant_replied_at == second_time
        assert stored.updated_at == second_time
        untouched = await session.get(ProductReview, other_id)
        assert untouched is not None
        assert untouched.merchant_reply is None
        assert untouched.merchant_replied_at is None


async def test_order_serialization_batches_review_queries(
    sqlite_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    await _add_products(session_factory)
    async with session_factory() as session:
        for offset in range(5):
            order_id = 9500 + offset
            session.add(_order(order_id, user_id=2001))
            session.add_all([_item(order_id, 101), _item(order_id, 102)])
        session.add_all(
            [
                _review(9500, 101, rating=5),
                _review(9501, 102, rating=4),
                _review(9503, 101, rating=3),
            ]
        )
        await session.commit()

    statements: list[str] = []

    def capture_review_queries(
        _conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _executemany: Any
    ) -> None:
        normalized = " ".join(statement.lower().split())
        if "select" in normalized and "from t_product_review" in normalized:
            statements.append(normalized)

    service = OrderService(CouponStub().make_client(), SnowflakeGenerator(), test_settings)
    event.listen(sqlite_engine.sync_engine, "before_cursor_execute", capture_review_queries)
    try:
        async with session_factory() as session:
            buyer_orders = await service.list_orders(session, user_id=2001, limit=50)
            assert len(buyer_orders) == 5
            assert len(statements) == 1
            flags = {
                order.order_id: {
                    item.product_id: (item.reviewed, item.review_rating) for item in order.items
                }
                for order in buyer_orders
            }
            assert flags["9500"] == {"101": (True, 5), "102": (False, None)}
            assert flags["9501"] == {"101": (False, None), "102": (True, 4)}
            assert flags["9502"] == {"101": (False, None), "102": (False, None)}
            assert flags["9503"] == {"101": (True, 3), "102": (False, None)}

            statements.clear()
            merchant_orders = await service.list_merchant_orders(
                session, merchant_shop_number=10001, limit=50
            )
            assert len(merchant_orders) == 5
            assert len(statements) == 1
            assert all(
                any(item.reviewed for item in order.items)
                for order in merchant_orders
                if order.order_id in ("9500", "9501", "9503")
            )

            statements.clear()
            detail = await service.get_order(session, user_id=2001, order_id=9500)
            assert len(statements) == 1
            assert {
                item.product_id: (item.reviewed, item.review_rating) for item in detail.items
            } == {
                "101": (True, 5),
                "102": (False, None),
            }
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", capture_review_queries)


async def test_review_summary_seed_counts_and_reply_preservation(
    tmp_path: Path, test_settings: Settings
) -> None:
    from scripts.seed_demo_data import DEMO_REVIEWS, seed_demo_data

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'review_seed.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    manager = DatabaseManager(test_settings, engine=engine)
    try:
        first = await seed_demo_data(manager)
        assert 16 <= len(DEMO_REVIEWS) <= 20
        assert first["reviews"] == len(DEMO_REVIEWS)
        assert first["users"] == 6
        async with manager.sessionmaker() as session:
            reviews = (await session.scalars(select(ProductReview))).all()
            assert len(reviews) == len(DEMO_REVIEWS)
            assert {review.order_id for review in reviews} == {
                900000000001 + index for index in range(len(DEMO_REVIEWS))
            }
            assert {review.shop_number for review in reviews} == {10001, 10002, 10003, 10004}
            assert len({review.product_id for review in reviews}) >= 10
            ratings = [review.rating for review in reviews]
            assert ratings.count(5) + ratings.count(4) > len(ratings) // 2
            assert ratings.count(3) >= 1 and ratings.count(2) >= 1
            assert sum(review.is_anonymous for review in reviews) >= 1
            buyer = await session.scalar(select(User).where(User.username == "buyer_demo"))
            assert buyer is not None
            assert all(review.user_id == buyer.id for review in reviews)
            assert all(review.reviewer_display_name for review in reviews)
            assert any(review.merchant_reply for review in reviews)
            assert any(review.merchant_reply is None for review in reviews)
            assert all(
                (review.merchant_replied_at is not None) == bool(review.merchant_reply)
                for review in reviews
            )
            assert int(await session.scalar(select(func.count()).select_from(Order)) or 0) == 0
            assert int(await session.scalar(select(func.count()).select_from(User)) or 0) == 6
            products = {
                (product.shop_number, product.title): product
                for product in (await session.scalars(select(Product))).all()
            }
            assert len(products) == 24
            before_catalog = {
                key: (product.price, product.stock, product.sales_count, product.image_url)
                for key, product in products.items()
            }
            replied = next(review for review in reviews if review.merchant_reply)
            replaced_at = NOW
            replied.merchant_reply = "商家自己改写后的回复"
            replied.merchant_replied_at = replaced_at
            replied.updated_at = replaced_at
            replied_id = replied.id
            await session.commit()

        second = await seed_demo_data(manager)
        assert second == first
        async with manager.sessionmaker() as session:
            stored = await session.get(ProductReview, replied_id)
            assert stored is not None
            assert stored.merchant_reply == "商家自己改写后的回复"
            assert stored.merchant_replied_at == replaced_at
            assert int(
                await session.scalar(select(func.count()).select_from(ProductReview)) or 0
            ) == len(DEMO_REVIEWS)
            after_products = {
                (product.shop_number, product.title): (
                    product.price,
                    product.stock,
                    product.sales_count,
                    product.image_url,
                )
                for product in (await session.scalars(select(Product))).all()
            }
            assert after_products == before_catalog
    finally:
        await manager.close()


def test_reviews_web_markup_uses_safe_dom_and_exposes_hooks() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    required_markup = (
        "product-detail-rating-summary",
        "product-detail-reviews",
        "product-detail-review-positive-rate",
        "product-detail-review-avg",
        "product-detail-review-distribution",
        "product-detail-review-list",
        "product-detail-reviews-prev",
        "product-detail-reviews-next",
        "data-product-review-filter",
        "review-modal",
        "review-form",
        "data-review-rating",
        "review-content",
        "review-anonymous",
        "review-submit-btn",
        "merchant-reviews-module",
        "merchant-reviews-pending-badge",
        "merchant-review-reply-filters",
        "merchant-review-rating-filter",
        "merchant-review-list",
        "merchant-review-empty",
        "merchant-reviews-prev",
        "merchant-reviews-next",
        "去评价",
        "已评价 ★",
        "商家回复",
        "商品评价与回复",
        "匿名评价",
        "/api/v1/products/",
        "/api/v1/merchant/reviews?",
        "/api/v1/merchant/reviews/",
        "/reviews?",
    )
    for marker in required_markup:
        assert marker in html
    assert "text-base sm:text-sm" in html
    assert "data-merchant-reply-input" in html
    assert "data-merchant-reply-submit" in html
    assert "loadProductDetailReviews" in html
    assert "loadMerchantReviews" in html
    assert "openReviewModal" in html
    assert "submitReviewForm" in html
    assert "submitMerchantReply" in html

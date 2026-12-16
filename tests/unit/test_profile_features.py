"""Coupon wallet, favorites, and browse-history tests on real aiosqlite."""

import asyncio
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from coupon_sdk import AsyncCouponClient
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.security import UserRole, create_access_token
from app.models import BrowseHistory, Product, User, UserFavorite
from app.services.auth_service import AuthService
from app.services.catalog_service import CatalogService
from app.services.profile_service import ProfileService


async def _no_sleep(_delay: float) -> None:
    return None


class WalletCouponStub:
    """MockTransport simulator for coupon-hub's GET user coupons endpoint."""

    def __init__(
        self,
        *,
        payload: list[dict[str, object]] | None = None,
        status_code: int = 200,
        connect_error: bool = False,
    ) -> None:
        self.payload = payload or []
        self.status_code = status_code
        self.connect_error = connect_error
        self.requests: list[httpx.Request] = []

    def make_client(self) -> AsyncCouponClient:
        return AsyncCouponClient(
            base_url="http://coupon.test",
            transport=httpx.MockTransport(self._handle),
            sleep=_no_sleep,
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.connect_error:
            raise httpx.ConnectError("coupon-hub unreachable", request=request)
        if self.status_code != 200:
            return httpx.Response(self.status_code, json={"detail": "downstream failure"})
        return httpx.Response(200, json=self.payload)


def _coupon(
    coupon_id: str,
    status: str,
    *,
    shop_number: str = "10001",
    discount_amount: str = "20.00",
    threshold_amount: str = "100.00",
    name: str = "满100减20",
) -> dict[str, object]:
    return {
        "coupon_id": coupon_id,
        "template_id": "9001",
        "shop_number": shop_number,
        "order_id": "",
        "name": name,
        "coupon_type": 2,
        "threshold_amount": threshold_amount,
        "discount_amount": discount_amount,
        "discount_rate": None,
        "status": status,
        "valid_start_time": "2026-12-01T00:00:00+00:00",
        "valid_end_time": "2027-01-01T00:00:00+00:00",
        "claimed_at": "2026-12-10T00:00:00+00:00",
    }


def _build_profile_app(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    coupon_client: AsyncCouponClient | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.auth_service = AuthService(settings)
    app.state.catalog_service = CatalogService()
    app.state.profile_service = ProfileService(settings, coupon_client)

    async def override_session() -> AsyncSession:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    return app


async def _register_buyer(
    client: httpx.AsyncClient, username: str = "feature_buyer"
) -> dict[str, object]:
    response = await client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": "secret123", "role": "BUYER"},
    )
    assert response.status_code == 201
    return response.json()


async def _insert_product(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    title: str,
    price: str = "199.00",
    stock: int = 5,
    status: int = 1,
    category: str = "AUDIO",
    sales_count: int = 7,
    image_url: str | None = None,
) -> Product:
    async with session_factory() as session:
        product = Product(
            shop_number=10001,
            title=title,
            description="feature test product",
            price=Decimal(price),
            stock=stock,
            status=status,
            category=category,
            sales_count=sales_count,
            image_url=image_url,
        )
        session.add(product)
        await session.commit()
        await session.refresh(product)
        return product


async def test_coupon_wallet_uses_authenticated_user_aggregates_and_filters(
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    payload = [
        _coupon("6001", "UNUSED", shop_number="10001"),
        _coupon("6002", "LOCKED", shop_number="10001", name="满200减30"),
        _coupon("6003", "USED", shop_number="20002"),
        _coupon("6004", "EXPIRED", shop_number="20002"),
        _coupon("6005", "UNUSED", shop_number="20002", discount_amount="10.00"),
    ]
    stub = WalletCouponStub(payload=payload)
    app = _build_profile_app(session_factory, test_settings, coupon_client=stub.make_client())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, "wallet_buyer")
        user_id = str(registered["user"]["user_id"])
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}

        all_response = await client.get("/api/v1/me/coupons?user_id=999999", headers=headers)
        assert all_response.status_code == 200
        body = all_response.json()
        assert body["degraded"] is False
        assert body["error_message"] is None
        assert body["coupon_center_url"]
        assert body["counts"] == {"unused": 2, "locked": 1, "used": 1, "expired": 1}
        assert [item["coupon_id"] for item in body["items"]] == [
            "6001",
            "6002",
            "6003",
            "6004",
            "6005",
        ]
        first = body["items"][0]
        assert first["name"] == "满100减20"
        assert first["discount_amount"] == "20.00"
        assert first["threshold_amount"] == "100.00"
        assert first["shop_number"] == "10001"
        assert first["valid_end_time"].startswith("2027-01-01")
        assert len(stub.requests) == 1
        assert stub.requests[0].method == "GET"
        assert stub.requests[0].url.path == f"/api/v1/users/{user_id}/coupons"
        assert "999999" not in str(stub.requests[0].url)

        unused_response = await client.get(
            "/api/v1/me/coupons", headers=headers, params={"status": "UNUSED"}
        )
        assert unused_response.status_code == 200
        unused_body = unused_response.json()
        assert [item["coupon_id"] for item in unused_body["items"]] == ["6001", "6005"]
        assert unused_body["counts"] == {
            "unused": 2,
            "locked": 1,
            "used": 1,
            "expired": 1,
        }

        scoped_response = await client.get(
            "/api/v1/me/coupons",
            headers=headers,
            params={"status": "LOCKED", "shop_number": "10001"},
        )
        assert scoped_response.status_code == 200
        scoped_body = scoped_response.json()
        assert [item["coupon_id"] for item in scoped_body["items"]] == ["6002"]
        assert scoped_body["counts"] == {
            "unused": 1,
            "locked": 1,
            "used": 0,
            "expired": 0,
        }

        invalid_status = await client.get(
            "/api/v1/me/coupons", headers=headers, params={"status": "BOGUS"}
        )
        assert invalid_status.status_code == 422
        invalid_shop = await client.get(
            "/api/v1/me/coupons", headers=headers, params={"shop_number": "not-a-shop"}
        )
        assert invalid_shop.status_code == 422


@pytest.mark.parametrize("failure_mode", ["503", "connect"])
async def test_coupon_wallet_degrades_with_http_200_on_downstream_failure(
    failure_mode: str,
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    stub = (
        WalletCouponStub(status_code=503)
        if failure_mode == "503"
        else WalletCouponStub(connect_error=True)
    )
    app = _build_profile_app(session_factory, test_settings, coupon_client=stub.make_client())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, f"degraded_{failure_mode}")
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        response = await client.get("/api/v1/me/coupons", headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert body["degraded"] is True
        assert body["items"] == []
        assert body["counts"] == {"unused": 0, "locked": 0, "used": 0, "expired": 0}
        assert body["error_message"]
        assert body["coupon_center_url"]


async def test_favorites_are_idempotent_ordered_scoped_and_include_inactive_products(
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    active_product = await _insert_product(
        session_factory,
        title="可收藏蓝牙耳机",
        price="299.00",
        stock=5,
        status=1,
        category="AUDIO",
        sales_count=12,
    )
    inactive_product = await _insert_product(
        session_factory,
        title="已下架键盘",
        price="99.00",
        stock=0,
        status=0,
        category="PERIPHERALS",
        sales_count=3,
    )
    app = _build_profile_app(session_factory, test_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, "favorite_buyer")
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        user_id = int(str(registered["user"]["user_id"]))

        assert (await client.get("/api/v1/me/favorites")).status_code == 401
        missing = await client.post("/api/v1/me/favorites/999999", headers=headers)
        assert missing.status_code == 404

        first = await client.post(f"/api/v1/me/favorites/{active_product.id}", headers=headers)
        assert first.status_code == 200
        first_body = first.json()
        assert first_body["id"] == str(active_product.id)
        assert first_body["title"] == "可收藏蓝牙耳机"
        assert first_body["price"] == "299.00"
        assert first_body["stock"] == 5
        assert first_body["status"] == 1
        assert first_body["category"] == "AUDIO"
        assert first_body["sales_count"] == 12
        assert first_body["favorite_created_at"]

        await asyncio.sleep(0.01)
        second = await client.post(f"/api/v1/me/favorites/{inactive_product.id}", headers=headers)
        assert second.status_code == 200
        assert second.json()["status"] == 0
        assert second.json()["stock"] == 0

        repeat = await client.post(f"/api/v1/me/favorites/{active_product.id}", headers=headers)
        assert repeat.status_code == 200
        assert repeat.json()["favorite_created_at"] == first_body["favorite_created_at"]
        async with session_factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(UserFavorite)
                .where(UserFavorite.user_id == user_id)
            )
        assert count == 2

        listing = await client.get("/api/v1/me/favorites", headers=headers)
        assert listing.status_code == 200
        items = listing.json()
        assert [item["id"] for item in items] == [
            str(inactive_product.id),
            str(active_product.id),
        ]
        assert items[0]["status"] == 0
        assert items[0]["category"] == "PERIPHERALS"
        assert items[0]["sales_count"] == 3
        assert items[1]["status"] == 1

        removed = await client.delete(f"/api/v1/me/favorites/{active_product.id}", headers=headers)
        assert removed.status_code == 204
        removed_again = await client.delete(
            f"/api/v1/me/favorites/{active_product.id}", headers=headers
        )
        assert removed_again.status_code == 204
        remaining = await client.get("/api/v1/me/favorites", headers=headers)
        assert [item["id"] for item in remaining.json()] == [str(inactive_product.id)]

        other = await _register_buyer(client, "favorite_other")
        other_headers = {"Authorization": "Bearer " + str(other["access_token"])}
        assert (await client.get("/api/v1/me/favorites", headers=other_headers)).json() == []


async def test_browse_history_upsert_moves_to_top_and_delete_clear_routes(
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    first_product = await _insert_product(session_factory, title="足迹商品一")
    second_product = await _insert_product(session_factory, title="足迹商品二")
    app = _build_profile_app(session_factory, test_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, "history_buyer")
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        user_id = int(str(registered["user"]["user_id"]))

        assert (await client.get("/api/v1/me/browse-history", headers=headers)).json() == []
        missing = await client.post("/api/v1/me/browse-history/999999", headers=headers)
        assert missing.status_code == 404

        first = await client.post(f"/api/v1/me/browse-history/{first_product.id}", headers=headers)
        assert first.status_code == 200
        assert first.json()["id"] == str(first_product.id)
        assert first.json()["viewed_at"]
        await asyncio.sleep(0.01)
        second = await client.post(
            f"/api/v1/me/browse-history/{second_product.id}", headers=headers
        )
        assert second.status_code == 200

        listing = await client.get("/api/v1/me/browse-history", headers=headers)
        assert [item["id"] for item in listing.json()] == [
            str(second_product.id),
            str(first_product.id),
        ]

        await asyncio.sleep(0.01)
        repeated = await client.post(
            f"/api/v1/me/browse-history/{first_product.id}", headers=headers
        )
        assert repeated.status_code == 200
        top = await client.get("/api/v1/me/browse-history", headers=headers)
        assert [item["id"] for item in top.json()] == [
            str(first_product.id),
            str(second_product.id),
        ]
        assert top.json()[0]["title"] == "足迹商品一"
        assert top.json()[0]["category"] == "AUDIO"
        assert top.json()[0]["sales_count"] == 7
        async with session_factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(BrowseHistory)
                .where(BrowseHistory.user_id == user_id)
            )
        assert count == 2

        limited = await client.get(
            "/api/v1/me/browse-history", headers=headers, params={"limit": 1}
        )
        assert [item["id"] for item in limited.json()] == [str(first_product.id)]
        assert (
            await client.get("/api/v1/me/browse-history", headers=headers, params={"limit": 0})
        ).status_code == 422
        assert (
            await client.get("/api/v1/me/browse-history", headers=headers, params={"limit": 51})
        ).status_code == 422

        deleted = await client.delete(
            f"/api/v1/me/browse-history/{first_product.id}", headers=headers
        )
        assert deleted.status_code == 204
        deleted_again = await client.delete(
            f"/api/v1/me/browse-history/{first_product.id}", headers=headers
        )
        assert deleted_again.status_code == 204
        remaining = await client.get("/api/v1/me/browse-history", headers=headers)
        assert [item["id"] for item in remaining.json()] == [str(second_product.id)]

        cleared = await client.delete("/api/v1/me/browse-history", headers=headers)
        assert cleared.status_code == 204
        assert (await client.get("/api/v1/me/browse-history", headers=headers)).json() == []
        cleared_again = await client.delete("/api/v1/me/browse-history", headers=headers)
        assert cleared_again.status_code == 204


async def test_browse_history_keeps_newest_50_and_default_route_limit_is_30(
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    async with session_factory() as session:
        user = User(username="history_limit_buyer", password_hash="x", role="BUYER")
        session.add(user)
        await session.flush()
        products = [
            Product(
                shop_number=10001,
                title=f"足迹上限商品 {index}",
                description="limit test",
                price=Decimal("10.00"),
                stock=1,
                status=1,
                category="ACCESSORIES",
                sales_count=0,
            )
            for index in range(52)
        ]
        session.add_all(products)
        await session.commit()
        user_id = user.id
        product_ids = [product.id for product in products]

    service = ProfileService(test_settings)
    async with session_factory() as session:
        for product_id in product_ids:
            await service.record_browse_history(session, user_id=user_id, product_id=product_id)
            await asyncio.sleep(0.002)

    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(BrowseHistory).where(BrowseHistory.user_id == user_id)
        )
        stored_ids = set(
            (
                await session.scalars(
                    select(BrowseHistory.product_id).where(BrowseHistory.user_id == user_id)
                )
            ).all()
        )
    assert count == 50
    assert stored_ids == set(product_ids[2:])

    token = create_access_token(
        user_id=user_id,
        username="history_limit_buyer",
        role=UserRole.BUYER,
        shop_number=None,
        token_version=0,
        settings=test_settings,
    )
    headers = {"Authorization": "Bearer " + token}
    app = _build_profile_app(session_factory, test_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        default_page = await client.get("/api/v1/me/browse-history", headers=headers)
        assert default_page.status_code == 200
        assert len(default_page.json()) == 30
        assert default_page.json()[0]["id"] == str(product_ids[-1])
        full_page = await client.get(
            "/api/v1/me/browse-history", headers=headers, params={"limit": 50}
        )
        assert full_page.status_code == 200
        full_items = full_page.json()
        assert len(full_items) == 50
        assert [item["id"] for item in full_items] == [
            str(product_id) for product_id in reversed(product_ids[-50:])
        ]


async def test_profile_addresses_can_be_created_edited_defaulted_and_deleted(
    session_factory: async_sessionmaker[AsyncSession],
    test_settings: Settings,
) -> None:
    app = _build_profile_app(session_factory, test_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        registered = await _register_buyer(client, "address_buyer")
        headers = {"Authorization": "Bearer " + str(registered["access_token"])}
        first_payload = {
            "receiver_name": "张三",
            "phone": "13800001234",
            "province": "山东省",
            "city": "青岛市",
            "detail": "香港中路 1 号",
            "is_default": True,
        }
        first = await client.post("/api/v1/addresses", headers=headers, json=first_payload)
        assert first.status_code == 201
        first_body = first.json()
        assert first_body["is_default"] is True
        second_payload = {
            "receiver_name": "李四",
            "phone": "13900005678",
            "province": "山东省",
            "city": "济南市",
            "detail": "泉城路 2 号",
            "is_default": False,
        }
        second = await client.post("/api/v1/addresses", headers=headers, json=second_payload)
        assert second.status_code == 201
        second_body = second.json()
        patched = await client.patch(
            f"/api/v1/addresses/{second_body['id']}",
            headers=headers,
            json={"receiver_name": "李四改", "detail": "新泉城路 22 号", "is_default": True},
        )
        assert patched.status_code == 200
        patched_body = patched.json()
        assert patched_body["receiver_name"] == "李四改"
        assert patched_body["detail"] == "新泉城路 22 号"
        assert patched_body["is_default"] is True
        listing = await client.get("/api/v1/addresses", headers=headers)
        assert listing.status_code == 200
        listed = listing.json()
        assert [item["id"] for item in listed] == [second_body["id"], first_body["id"]]
        assert listed[0]["is_default"] is True
        assert listed[1]["is_default"] is False
        deleted = await client.delete(f"/api/v1/addresses/{first_body['id']}", headers=headers)
        assert deleted.status_code == 204
        deleted_again = await client.delete(
            f"/api/v1/addresses/{first_body['id']}", headers=headers
        )
        assert deleted_again.status_code == 404
        final = await client.get("/api/v1/addresses", headers=headers)
        assert [item["id"] for item in final.json()] == [second_body["id"]]


def test_profile_web_markup_and_script_hygiene() -> None:
    html = (Path(__file__).resolve().parents[2] / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        'id="view-profile" data-view-panel="profile"',
        'id="profile-login-required"',
        'id="auth-status-avatar"',
        'id="auth-status-name"',
        'id="mobile-nav-profile"',
        'id="product-detail-favorite-btn"',
        'data-profile-tab="orders"',
        'data-profile-tab="coupons"',
        'data-profile-tab="favorites"',
        'data-profile-tab="history"',
        'data-profile-tab="addresses"',
        'data-profile-tab="account"',
        'data-profile-coupon-status="LOCKED"',
        'id="profile-coupon-center-btn"',
        'id="profile-coupon-retry-btn"',
        'id="profile-address-form"',
        'id="profile-avatar-input"',
        'id="profile-nickname-form"',
        'id="profile-password-form"',
        'id="profile-stat-orders"',
        'id="profile-stat-coupons"',
        'id="profile-stat-favorites"',
        'id="profile-stat-history"',
        "profile_tab",
        "/api/v1/me/profile",
        "/api/v1/me/avatar",
        "/api/v1/me/password",
        "/api/v1/me/coupons",
        "/api/v1/me/favorites",
        "/api/v1/me/browse-history",
        '"/api/v1/addresses/"',
        "使用中(锁定)",
        "未使用",
        "已使用",
        "已过期",
        "清空足迹",
        "取消收藏",
        "已下架",
        "修改密码",
        "保存昵称",
        "收藏于 ",
        "默认地址",
        "购物车",
        "我的",
    ):
        assert marker in html

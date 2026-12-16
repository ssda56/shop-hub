"""Offline regression tests for AI shopping assistant, fallback rules, SSE and security."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import structlog
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.routes import router
from app.core.config import Settings
from app.core.security import UserRole, create_access_token
from app.models import Order, OrderItem, Product, ProductReview, User
from app.schemas import AiChatHistoryItem, AiChatRequest, AiRecommendedProduct
from app.services.ai_assistant_service import (
    AiAssistantService,
    AiRateLimitError,
    SlidingWindowRateLimiter,
)
from app.services.profile_service import ProfileService

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 8, 15, 12, 0, 0)
AI_SECRET_KEY = "sk-offline-secret-key-must-never-leak-123456"
AI_BASE_URL = "http://llm.test/v1"
JWT_SECRET = "ai-assistant-unit-test-secret-at-least-32-bytes"

USERS: dict[str, tuple[int, str, UserRole, int | None]] = {
    "buyer": (2001, "ai_buyer", UserRole.BUYER, None),
    "other_buyer": (2002, "ai_other_buyer", UserRole.BUYER, None),
    "merchant": (3001, "ai_merchant", UserRole.MERCHANT, 10001),
    "admin": (4001, "ai_admin", UserRole.ADMIN, None),
}


@dataclass
class _Harness:
    client: httpx.AsyncClient
    service: AiAssistantService
    settings: Settings
    upstream_calls: list[dict[str, Any]]
    coupon_paths: list[str]


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "jwt_secret_key": JWT_SECRET,
        "order_expire_minutes": 15,
        "outbox_max_retries": 3,
        "enable_background_sweepers": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _configured_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "ai_base_url": AI_BASE_URL + "/",
        "ai_api_key": AI_SECRET_KEY,
        "ai_model": "offline-test-model",
    }
    values.update(overrides)
    return _settings(**values)


def _headers(settings: Settings, key: str, *, token_version: int = 0) -> dict[str, str]:
    user_id, username, role, shop_number = USERS[key]
    token = create_access_token(
        user_id=user_id,
        username=username,
        role=role,
        shop_number=shop_number,
        token_version=token_version,
        settings=settings,
    )
    return {"Authorization": "Bearer " + token}


def _parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        event = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event, json.loads("\n".join(data_lines))))
    return events


def _events(response: httpx.Response) -> list[tuple[str, dict[str, Any]]]:
    return _parse_sse(response.text)


def _named(events: list[tuple[str, dict[str, Any]]], name: str) -> list[dict[str, Any]]:
    return [data for event, data in events if event == name]


def _combined_delta(events: list[tuple[str, dict[str, Any]]]) -> str:
    return "".join(str(data.get("text") or "") for data in _named(events, "delta"))


def _sse_answer(parts: list[str]) -> bytes:
    blocks: list[str] = []
    for part in parts:
        chunk = {"choices": [{"delta": {"content": part}}]}
        blocks.append("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n")
    blocks.append("data: [DONE]\n\n")
    return "".join(blocks).encode()


def _json_completion(
    content: str | None, tool_calls: list[dict[str, Any]] | None = None
) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={"choices": [{"message": message}]})


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


@asynccontextmanager
async def _api(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings | None = None,
    upstream_handler: Callable[[dict[str, Any]], httpx.Response] | None = None,
    coupon_fail: bool = False,
    clock: Callable[[], float] | None = None,
) -> AsyncIterator[_Harness]:
    cfg = settings or _settings()
    upstream_calls: list[dict[str, Any]] = []
    coupon_paths: list[str] = []

    def record_upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8") or "{}")
        snapshot = {
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": body,
        }
        upstream_calls.append(snapshot)
        if upstream_handler is None:
            return httpx.Response(500, json={"error": {"message": "unexpected default failure"}})
        return upstream_handler(snapshot)

    def coupon_handler(request: httpx.Request) -> httpx.Response:
        coupon_paths.append(request.url.path)
        if coupon_fail:
            return httpx.Response(503, json={"detail": "coupon-hub offline"})
        if request.url.path.endswith("/api/v1/users/2001/coupons"):
            return httpx.Response(
                200,
                json=[
                    {
                        "coupon_id": "5001",
                        "template_id": "9001",
                        "shop_number": "10001",
                        "order_id": "",
                        "name": "满300减50办公券",
                        "coupon_type": 1,
                        "threshold_amount": "300.00",
                        "discount_amount": "50.00",
                        "status": "UNUSED",
                        "valid_start_time": "2026-08-01T00:00:00",
                        "valid_end_time": "2026-12-31T23:59:59",
                        "claimed_at": "2026-08-01T00:00:00",
                    },
                    {
                        "coupon_id": "5002",
                        "template_id": "9002",
                        "shop_number": "10001",
                        "order_id": "7001",
                        "name": "已经使用过的券",
                        "coupon_type": 1,
                        "threshold_amount": "100.00",
                        "discount_amount": "10.00",
                        "status": "USED",
                        "valid_start_time": "2026-08-01T00:00:00",
                        "valid_end_time": "2026-12-31T23:59:59",
                        "claimed_at": "2026-08-01T00:00:00",
                    },
                ],
            )
        if request.url.path.endswith("/api/v1/users/2002/coupons"):
            return httpx.Response(
                200,
                json=[
                    {
                        "coupon_id": "6001",
                        "template_id": "9101",
                        "shop_number": "10002",
                        "order_id": "",
                        "name": "买家二专属神券",
                        "coupon_type": 1,
                        "threshold_amount": "99.00",
                        "discount_amount": "20.00",
                        "status": "UNUSED",
                        "valid_start_time": "2026-08-01T00:00:00",
                        "valid_end_time": "2026-12-31T23:59:59",
                        "claimed_at": "2026-08-01T00:00:00",
                    }
                ],
            )
        return httpx.Response(404, json={"detail": "unknown user"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(record_upstream), timeout=1.0) as upstream,
        httpx.AsyncClient(
            transport=httpx.MockTransport(coupon_handler), base_url="http://coupon.test"
        ) as coupon_http,
    ):
        profile = ProfileService(cfg, coupon_http)
        service = AiAssistantService(
            cfg,
            http_client=upstream,
            profile_service=profile,
            session_factory=factory,
            clock=clock,
        )
        app = FastAPI()
        app.include_router(router)
        app.state.settings = cfg
        app.state.ai_assistant_service = service
        app.state.profile_service = profile

        async def override_session() -> AsyncIterator[AsyncSession]:
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_session
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield _Harness(client, service, cfg, upstream_calls, coupon_paths)
        finally:
            await service.aclose()


def _product(
    product_id: int,
    title: str,
    *,
    category: str,
    price: str,
    stock: int,
    description: str,
    status: int = 1,
    sales_count: int = 10,
) -> Product:
    return Product(
        id=product_id,
        shop_number=10001 if product_id != 109 else 10004,
        title=title,
        description=description,
        price=Decimal(price),
        stock=stock,
        status=status,
        category=category,
        sales_count=sales_count,
        image_url="/uploads/products/" + (f"{product_id:032x}") + ".webp",
    )


def _review(
    order_id: int,
    product_id: int,
    rating: int,
    content: str,
    *,
    days_ago: int = 0,
    reviewer: str = "评价买家",
) -> ProductReview:
    created = NOW - timedelta(days=days_ago)
    return ProductReview(
        order_id=order_id,
        product_id=product_id,
        shop_number=10001 if product_id != 109 else 10004,
        user_id=2001,
        reviewer_display_name=reviewer,
        rating=rating,
        content=content,
        is_anonymous=False,
        created_at=created,
        updated_at=created,
    )


def _order(order_id: int, user_id: int, title: str, tracking_no: str | None) -> Order:
    return Order(
        id=order_id,
        user_id=user_id,
        shop_number=10001,
        idempotency_key=f"ai-order-{order_id}",
        status="SHIPPED" if tracking_no else "PAID",
        original_amount=Decimal("199.00"),
        discount_amount=Decimal("0.00"),
        payable_amount=Decimal("199.00"),
        shipping_snapshot={"receiver_name": "AI 测试收货人", "phone": "13800000000"},
        expires_at=NOW + timedelta(minutes=15),
        paid_at=NOW,
        shipping_carrier="顺丰速运" if tracking_no else None,
        tracking_no=tracking_no,
        shipped_at=NOW if tracking_no else None,
        created_at=NOW - timedelta(hours=(7006 - order_id) if order_id < 8000 else 100),
    )


def _item(order_id: int, product_id: int, title: str) -> OrderItem:
    return OrderItem(
        order_id=order_id,
        product_id=product_id,
        title_snapshot=title,
        unit_price_snapshot=Decimal("299.00"),
        quantity=1,
        subtotal=Decimal("299.00"),
    )


async def _seed_ai_data(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        for user_id, username, role, shop_number in USERS.values():
            session.add(
                User(
                    id=user_id,
                    username=username,
                    password_hash="x",
                    role=role.value,
                    shop_number=shop_number,
                )
            )
        session.add_all(
            [
                _product(
                    101,
                    "静音无线机械键盘",
                    category="PERIPHERALS",
                    price="299.00",
                    stock=50,
                    description="87键机械键盘，办公游戏两相宜，支持蓝牙双模。",
                    sales_count=80,
                ),
                _product(
                    102,
                    "主动降噪头戴耳机",
                    category="AUDIO",
                    price="499.00",
                    stock=20,
                    description="混合主动降噪，40小时续航，通勤优选。",
                    sales_count=45,
                ),
                _product(
                    103,
                    "真无线主动降噪耳机",
                    category="AUDIO",
                    price="399.00",
                    stock=0,
                    description="入耳式混合主动降噪，搭配充电盒续航30小时。",
                    sales_count=60,
                ),
                _product(
                    104,
                    "27英寸4K办公显示器",
                    category="DISPLAY",
                    price="1599.00",
                    stock=10,
                    description="IPS面板，低蓝光护眼，适合办公设计。",
                    sales_count=30,
                ),
                _product(
                    105,
                    "已下架办公键盘",
                    category="PERIPHERALS",
                    price="199.00",
                    stock=50,
                    description="下架商品不应被搜索或查看详情。",
                    status=0,
                ),
                _product(
                    106,
                    "便携蓝牙音箱",
                    category="AUDIO",
                    price="199.00",
                    stock=30,
                    description="IPX7 防水便携蓝牙音箱。",
                    sales_count=75,
                ),
                _product(
                    107,
                    "人体工学垂直鼠标",
                    category="PERIPHERALS",
                    price="129.00",
                    stock=100,
                    description="57度自然握姿，办公长时间使用更轻松。",
                    sales_count=60,
                ),
                _product(
                    108,
                    "高端机械键盘 Pro",
                    category="PERIPHERALS",
                    price="699.00",
                    stock=15,
                    description="旗舰办公机械键盘，全键热插拔。",
                    sales_count=20,
                ),
                _product(
                    109,
                    "氮化镓 65W 充电器",
                    category="CHARGING",
                    price="99.00",
                    stock=60,
                    description="双 Type-C 输出，折叠插脚，出差便携快充。",
                    sales_count=110,
                ),
            ]
        )
        session.add_all(
            [
                _review(990101, 101, 5, "键盘手感稳定，办公很安静。", days_ago=1),
                _review(990102, 101, 4, "键位布局顺手，续航不错。", days_ago=2),
                _review(990103, 101, 3, "空格键声音略空，其他满意。", days_ago=3),
                _review(990104, 101, 2, "这把右 Shift 有点晃。", days_ago=4),
                _review(990105, 102, 5, "降噪效果明显，通勤很舒适。", days_ago=1),
                _review(990106, 102, 5, "佩戴不夹头，续航很扎实。", days_ago=2),
                _review(990107, 103, 4, "音质清晰，但这款暂时缺货。", days_ago=1),
                _review(990108, 104, 3, "色彩不错，文字显示略小。", days_ago=1),
                _review(990109, 107, 5, "手腕真的轻松不少。", days_ago=1),
                _review(990110, 107, 4, "多设备切换很方便。", days_ago=2),
                _review(990111, 108, 5, "高端手感，预算充足可入。", days_ago=1),
                _review(990112, 108, 5, "敲击反馈很高级。", days_ago=2),
                _review(990113, 108, 5, "旗舰做工很好。", days_ago=3),
                _review(990114, 109, 5, "充电很快，出差带着方便。", days_ago=1),
                _review(990115, 109, 4, "双口同时充也稳定。", days_ago=2),
                _review(990116, 109, 4, "体积小，发热控制不错。", days_ago=3),
            ]
        )
        for order_id in range(7001, 7007):
            session.add(
                _order(
                    order_id,
                    2001,
                    f"买家一专属商品 {order_id}",
                    f"SF-BUYER1-{order_id}" if order_id >= 7005 else None,
                )
            )
            session.add(_item(order_id, 101, f"买家一专属商品 {order_id}"))
        session.add(_order(8001, 2002, "买家二隐私商品", "YTO-BUYER2-SECRET"))
        session.add(_item(8001, 102, "买家二隐私商品"))
        await session.commit()


def test_ai_settings_validation_and_schema_contract() -> None:
    settings = _settings(
        ai_base_url="  HTTPS://Example.com/v1///  ",
        ai_api_key="  secret-key-value  ",
        ai_timeout_seconds=1.5,
        ai_rate_limit_per_minute=3,
        ai_max_tool_rounds=5,
    )
    assert settings.ai_base_url == "https://Example.com/v1"
    assert settings.ai_api_key == "secret-key-value"
    assert settings.ai_model == "gpt-4o-mini"
    assert settings.ai_timeout_seconds == 1.5
    assert settings.ai_rate_limit_per_minute == 3
    assert settings.ai_max_tool_rounds == 5
    blank = _settings(ai_base_url="   ", ai_api_key="")
    assert blank.ai_base_url is None
    assert blank.ai_api_key is None
    assert blank.ai_rate_limit_per_minute == 12
    for overrides in (
        {"ai_base_url": "ftp://example.com/v1"},
        {"ai_base_url": "example.com/v1"},
        {"ai_base_url": "http://"},
        {"ai_timeout_seconds": 0},
        {"ai_timeout_seconds": -1},
        {"ai_timeout_seconds": float("inf")},
        {"ai_rate_limit_per_minute": 0},
        {"ai_max_tool_rounds": 0},
        {"ai_max_tool_rounds": 6},
    ):
        with pytest.raises(ValidationError):
            _settings(**overrides)
    request = AiChatRequest.model_validate(
        {
            "message": "  帮我找耳机  ",
            "history": [
                {"role": "user" if index % 2 == 0 else "assistant", "content": f"  历史 {index}  "}
                for index in range(15)
            ],
        }
    )
    assert request.message == "帮我找耳机"
    assert len(request.history) == 12
    assert request.history[0].content == "历史 3"
    assert request.history[-1].content == "历史 14"
    assert all(isinstance(item, AiChatHistoryItem) for item in request.history)
    with pytest.raises(ValidationError):
        AiChatRequest(message="   ")
    with pytest.raises(ValidationError):
        AiChatRequest(message="x" * 501)
    with pytest.raises(ValidationError):
        AiChatHistoryItem(role="system", content="x")
    with pytest.raises(ValidationError):
        AiChatHistoryItem(role="user", content="   ")
    product = AiRecommendedProduct(
        id="101",
        shop_number="10001",
        title="测试商品",
        price=Decimal("99.00"),
        stock=5,
        category="PERIPHERALS",
        sales_count=3,
        avg_rating=4.5,
        positive_rate=100,
        review_count=2,
    )
    assert product.id == "101" and product.shop_number == "10001"


async def test_status_and_auth_header_contract_never_leak_key(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_ai_data(session_factory)
    async with _api(session_factory) as harness:
        response = await harness.client.get("/api/v1/ai/assistant/status")
        assert response.status_code == 200
        assert response.json() == {
            "mode": "fallback",
            "llm_configured": False,
            "model": None,
        }
        assert "api_key" not in response.text
    configured = _configured_settings()
    async with _api(session_factory, settings=configured) as harness:
        response = await harness.client.get("/api/v1/ai/assistant/status")
        assert response.status_code == 200
        payload = response.json()
        assert payload == {
            "mode": "llm",
            "llm_configured": True,
            "model": "offline-test-model",
        }
        assert AI_SECRET_KEY not in response.text
        assert not harness.upstream_calls
    for bad_headers in (
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": ""},
        _headers(configured, "buyer", token_version=9),
    ):
        async with _api(session_factory, settings=configured) as harness:
            response = await harness.client.post(
                "/api/v1/ai/assistant/stream",
                json={"message": "你好"},
                headers=bad_headers,
            )
            assert response.status_code == 401, bad_headers
            assert not harness.upstream_calls
            assert "fallback" not in response.text
    expired_token = jwt.encode(
        {
            "sub": "2001",
            "username": "ai_buyer",
            "role": "BUYER",
            "shop_number": None,
            "tv": 0,
            "iat": int((datetime.now(tz=UTC) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(tz=UTC) - timedelta(hours=1)).timestamp()),
        },
        JWT_SECRET,
        algorithm="HS256",
    )
    async with _api(session_factory, settings=configured) as harness:
        response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "你好"},
            headers={"Authorization": "Bearer " + expired_token},
        )
        assert response.status_code == 401
        assert not harness.upstream_calls
    async with _api(session_factory) as harness:
        guest = await harness.client.post("/api/v1/ai/assistant/stream", json={"message": "你好"})
        assert guest.status_code == 200
        assert guest.headers["content-type"].startswith("text/event-stream")
        assert guest.headers["cache-control"] == "no-cache"
        assert guest.headers["x-accel-buffering"] == "no"
        events = _events(guest)
        assert events[0][0] == "status"
        assert events[1][0] == "products"
        assert events[-1][0] == "done"
        assert all(event == "delta" for event, _data in events[2:-1])
        assert len(_named(events, "delta")) > 1
        assert _named(events, "done")[0] == {
            "mode": "fallback",
            "tools_used": [],
            "auth_required": False,
        }
        assert not harness.upstream_calls


async def test_local_fallback_budget_category_keyword_and_real_reviews(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    async with _api(session_factory) as harness:
        response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "预算500以内推荐好评高的办公键盘"},
        )
        assert response.status_code == 200
        assert not harness.upstream_calls
        events = _events(response)
        assert [data["tool"] for data in _named(events, "status")] == ["search_products"]
        product_events = _named(events, "products")
        assert len(product_events) == 1
        items = product_events[0]["items"]
        assert [item["id"] for item in items] == ["107", "101"]
        assert all(Decimal(str(item["price"])) <= Decimal("500") for item in items)
        assert all(item["category"] == "PERIPHERALS" for item in items)
        assert all(
            isinstance(item["id"], str) and isinstance(item["shop_number"], str) for item in items
        )
        by_id = {item["id"]: item for item in items}
        assert by_id["101"]["avg_rating"] == 3.5
        assert by_id["101"]["positive_rate"] == 50
        assert by_id["101"]["review_count"] == 4
        assert by_id["107"]["avg_rating"] == 4.5
        assert by_id["107"]["positive_rate"] == 100
        assert by_id["107"]["review_count"] == 2
        assert "105" not in by_id and "108" not in by_id
        deltas = _named(events, "delta")
        assert len(deltas) > 1
        combined = _combined_delta(events)
        assert "静音无线机械键盘" in combined
        assert "均分 3.50/5" in combined and "好评率 50%" in combined
        assert _named(events, "done")[0] == {
            "mode": "fallback",
            "tools_used": ["search_products"],
            "auth_required": False,
        }

        earphones = await harness.client.post(
            "/api/v1/ai/assistant/stream", json={"message": "想买降噪耳机，对比店里几款"}
        )
        items = _named(_events(earphones), "products")[0]["items"]
        assert {item["id"] for item in items} == {"102", "103"}
        by_id = {item["id"]: item for item in items}
        assert by_id["102"]["stock"] == 20 and by_id["102"]["avg_rating"] == 5.0
        assert by_id["103"]["stock"] == 0 and by_id["103"]["avg_rating"] == 4.0
        assert all(item["category"] == "AUDIO" for item in items)

        synonym = await harness.client.post(
            "/api/v1/ai/assistant/stream", json={"message": "推荐充电头"}
        )
        synonym_items = _named(_events(synonym), "products")[0]["items"]
        assert [item["id"] for item in synonym_items] == ["109"]
        assert synonym_items[0]["avg_rating"] == 4.33
        assert synonym_items[0]["positive_rate"] == 100
        assert synonym_items[0]["review_count"] == 3

        empty = await harness.client.post(
            "/api/v1/ai/assistant/stream", json={"message": "预算10以内推荐耳机"}
        )
        empty_events = _events(empty)
        assert _named(empty_events, "products")[0]["items"] == []
        assert "暂未找到符合条件" in _combined_delta(empty_events)


async def test_llm_multi_round_tool_calling_sse_and_coupon_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    settings = _configured_settings(ai_max_tool_rounds=3)
    final_parts = ["已根据真实工具数据整理：", "办公鼠标和键盘", "都适合你的预算。"]
    non_stream_responses = [
        _json_completion(
            None,
            [
                _tool_call(
                    "call_search",
                    "search_products",
                    {
                        "keyword": "办公",
                        "category": "PERIPHERALS",
                        "max_price": 500,
                        "in_stock_only": True,
                        "sort": "rating_desc",
                    },
                )
            ],
        ),
        _json_completion(None, [_tool_call("call_coupons", "get_my_coupons", {})]),
        _json_completion(""),
    ]
    state = {"decisions": 0}

    def handler(request: dict[str, Any]) -> httpx.Response:
        if request["body"].get("stream") is True:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                content=_sse_answer(final_parts),
            )
        index = state["decisions"]
        state["decisions"] += 1
        return non_stream_responses[index]

    async with _api(session_factory, settings=settings, upstream_handler=handler) as harness:
        response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "预算500以内推荐办公外设，顺便看看我的优惠券"},
            headers=_headers(settings, "buyer"),
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = _events(response)
        assert "error" not in [event for event, _data in events]
        assert [data["tool"] for data in _named(events, "status")] == [
            "search_products",
            "get_my_coupons",
        ]
        cards = _named(events, "products")[0]["items"]
        assert [item["id"] for item in cards] == ["107", "101"]
        assert "".join(data["text"] for data in _named(events, "delta")) == "".join(final_parts)
        assert _named(events, "done")[0] == {
            "mode": "llm",
            "tools_used": ["search_products", "get_my_coupons"],
            "auth_required": False,
        }
        assert AI_SECRET_KEY not in response.text
        assert len(harness.upstream_calls) == 4
        decision_calls = harness.upstream_calls[:3]
        final_call = harness.upstream_calls[3]
        assert final_call["body"]["stream"] is True
        assert "tools" not in final_call["body"]
        assert all(call["body"]["stream"] is False for call in decision_calls)
        assert all(
            call["url"] == AI_BASE_URL + "/chat/completions" for call in harness.upstream_calls
        )
        assert all(
            call["headers"]["authorization"] == "Bearer " + AI_SECRET_KEY
            for call in harness.upstream_calls
        )
        tool_defs = decision_calls[0]["body"]["tools"]
        assert {definition["function"]["name"] for definition in tool_defs} == {
            "search_products",
            "get_product_detail",
            "get_my_orders",
            "get_my_coupons",
        }
        for definition in tool_defs:
            properties = definition["function"]["parameters"].get("properties", {})
            assert "user_id" not in properties
        system_prompt = decision_calls[0]["body"]["messages"][0]
        assert system_prompt["role"] == "system"
        assert "严格来自本轮工具返回" in system_prompt["content"]
        assert "不得猜测" in system_prompt["content"]
        search_messages = decision_calls[1]["body"]["messages"]
        tool_message = search_messages[-1]
        assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "call_search"
        search_payload = json.loads(tool_message["content"])
        assert search_payload["ok"] is True
        assert {item["id"] for item in search_payload["items"]} == {"107", "101"}
        coupon_messages = decision_calls[2]["body"]["messages"]
        coupon_tool = coupon_messages[-1]
        assert coupon_tool["role"] == "tool" and coupon_tool["tool_call_id"] == "call_coupons"
        coupon_payload = json.loads(coupon_tool["content"])
        assert coupon_payload["ok"] is True
        assert [item["coupon_id"] for item in coupon_payload["items"]] == ["5001"]
        assert "5002" not in coupon_tool["content"] and "6001" not in coupon_tool["content"]
        assert "买家二专属神券" not in coupon_tool["content"]
        assert harness.coupon_paths == ["/api/v1/users/2001/coupons"]


async def test_llm_products_deduplicated_and_capped_at_four(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    settings = _configured_settings(ai_max_tool_rounds=3)
    search_args = {"in_stock_only": False, "sort": "sales_desc"}
    decisions = [
        _json_completion(None, [_tool_call("call_one", "search_products", search_args)]),
        _json_completion(None, [_tool_call("call_two", "search_products", search_args)]),
        _json_completion(""),
    ]
    state = {"index": 0}

    def handler(request: dict[str, Any]) -> httpx.Response:
        if request["body"].get("stream") is True:
            return httpx.Response(200, content=_sse_answer(["已为你筛选真实商品。"]))
        index = state["index"]
        state["index"] += 1
        return decisions[index]

    async with _api(session_factory, settings=settings, upstream_handler=handler) as harness:
        response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "推荐几款销量高的商品"},
            headers=_headers(settings, "buyer"),
        )
        events = _events(response)
        cards = _named(events, "products")[0]["items"]
        assert len(cards) == 4
        assert len({item["id"] for item in cards}) == 4
        assert "105" not in {item["id"] for item in cards}
        assert _named(events, "done")[0]["tools_used"] == ["search_products"]
        assert len(harness.upstream_calls) == 4


@pytest.mark.parametrize("failure", ["http500", "timeout"])
async def test_upstream_failure_degrades_to_local_rules_with_sanitized_log(
    session_factory: async_sessionmaker[AsyncSession],
    failure: str,
) -> None:
    await _seed_ai_data(session_factory)
    settings = _configured_settings()

    def handler(_request: dict[str, Any]) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("simulated upstream timeout")
        return httpx.Response(500, json={"error": {"message": "simulated outage"}})

    with structlog.testing.capture_logs() as logs:
        async with _api(session_factory, settings=settings, upstream_handler=handler) as harness:
            response = await harness.client.post(
                "/api/v1/ai/assistant/stream",
                json={"message": "预算500以内推荐好评高的办公键盘"},
                headers=_headers(settings, "buyer"),
            )
            events = _events(response)
            assert response.status_code == 200
            statuses = _named(events, "status")
            assert statuses[0]["tool"] == "fallback"
            assert any(status["tool"] == "search_products" for status in statuses[1:])
            cards = _named(events, "products")[0]["items"]
            assert [item["id"] for item in cards] == ["107", "101"]
            assert _named(events, "done")[0] == {
                "mode": "fallback",
                "tools_used": ["search_products"],
                "auth_required": False,
            }
            assert _combined_delta(events)
            assert AI_SECRET_KEY not in response.text
            assert len(harness.upstream_calls) == 1
    fallback_logs = [entry for entry in logs if entry.get("event") == "ai_assistant_fallback"]
    assert fallback_logs, logs
    expected_reason = "upstream_timeout" if failure == "timeout" else "upstream_http_error"
    assert fallback_logs[0]["reason"] == expected_reason
    assert AI_SECRET_KEY not in str(logs)
    if failure == "http500":
        assert fallback_logs[0]["status_code"] == 500


async def test_midstream_failure_emits_reset_then_complete_local_answer(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    settings = _configured_settings()
    broken_stream = (
        'data: {"choices":[{"delta":{"content":"这段上游半截文字"}}]}\n\ndata: {not-valid-json}\n\n'
    ).encode()
    state = {"decisions": 0}

    def handler(request: dict[str, Any]) -> httpx.Response:
        if request["body"].get("stream") is True:
            return httpx.Response(200, content=broken_stream)
        state["decisions"] += 1
        return _json_completion("")

    async with _api(session_factory, settings=settings, upstream_handler=handler) as harness:
        response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "预算500以内推荐办公键盘"},
            headers=_headers(settings, "buyer"),
        )
        events = _events(response)
        names = [event for event, _data in events]
        partial_index = next(
            index
            for index, (event, data) in enumerate(events)
            if event == "delta" and "半截" in data.get("text", "")
        )
        reset_index = next(
            index
            for index, (event, data) in enumerate(events)
            if event == "status" and data.get("tool") == "fallback"
        )
        assert partial_index < reset_index
        assert names.count("done") == 1
        assert names[-1] == "done"
        done = _named(events, "done")[0]
        assert done["mode"] == "fallback"
        assert done["tools_used"] == ["search_products"]
        cards = _named(events, "products")[-1]["items"]
        assert cards and all(Decimal(str(item["price"])) <= Decimal("500") for item in cards)
        fallback_delta = "".join(
            data["text"] for event, data in events[reset_index + 1 :] if event == "delta"
        )
        assert "半截" not in fallback_delta
        assert "静音无线机械键盘" in fallback_delta


async def test_guest_private_intents_require_login_and_never_leak_data(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    async with _api(session_factory) as harness:
        order_response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查一下我最近订单的物流状态"},
        )
        order_events = _events(order_response)
        order_text = _combined_delta(order_events)
        assert "登录" in order_text and "去登录" not in order_response.text
        assert _named(order_events, "done")[0] == {
            "mode": "fallback",
            "tools_used": ["get_my_orders"],
            "auth_required": True,
        }
        assert _named(order_events, "products")[0]["items"] == []
        for private_marker in (
            "SF-BUYER1-7006",
            "YTO-BUYER2-SECRET",
            "买家一专属商品",
            "买家二隐私商品",
            "7006",
            "8001",
        ):
            assert private_marker not in order_response.text

        coupon_response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查看我的可用优惠券并推荐凑单"},
        )
        coupon_events = _events(coupon_response)
        coupon_text = _combined_delta(coupon_events)
        assert "登录" in coupon_text
        assert _named(coupon_events, "done")[0] == {
            "mode": "fallback",
            "tools_used": ["get_my_coupons", "search_products"],
            "auth_required": True,
        }
        for private_marker in ("满300减50办公券", "5001", "6001", "买家二专属神券"):
            assert private_marker not in coupon_response.text
        cards = _named(coupon_events, "products")[0]["items"]
        assert cards and all(item["stock"] > 0 for item in cards)
        assert harness.coupon_paths == []


async def test_non_buyers_get_permission_hint_and_no_private_data(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    settings = _settings()
    await _seed_ai_data(session_factory)
    async with _api(session_factory, settings=settings) as harness:
        for role_key in ("merchant", "admin"):
            orders = await harness.client.post(
                "/api/v1/ai/assistant/stream",
                json={"message": "查一下我最近订单的物流状态"},
                headers=_headers(settings, role_key),
            )
            events = _events(orders)
            assert "没有买家权限" in _combined_delta(events)
            assert _named(events, "done")[0] == {
                "mode": "fallback",
                "tools_used": ["get_my_orders"],
                "auth_required": False,
            }
            assert "SF-BUYER1" not in orders.text and "买家一专属商品" not in orders.text
            coupons = await harness.client.post(
                "/api/v1/ai/assistant/stream",
                json={"message": "查看我的可用优惠券"},
                headers=_headers(settings, role_key),
            )
            coupon_events = _events(coupons)
            assert "没有买家权限" in _combined_delta(coupon_events)
            assert _named(coupon_events, "done")[0]["auth_required"] is False
            assert "5001" not in coupons.text and "6001" not in coupons.text
        assert harness.coupon_paths == []
        assert not harness.upstream_calls


async def test_buyer_orders_and_coupons_are_isolated_and_orders_limited_to_five(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    settings = _settings()
    async with _api(session_factory, settings=settings) as harness:
        buyer_orders = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查一下我最近订单的物流状态"},
            headers=_headers(settings, "buyer"),
        )
        events = _events(buyer_orders)
        text = _combined_delta(events)
        for order_id in range(7002, 7007):
            assert f"订单 {order_id}" in text
        assert "订单 7001" not in text
        assert "SF-BUYER1-7006" in text and "待收货（SHIPPED）" in text
        assert "买家一专属商品 7006" in text
        assert "YTO-BUYER2-SECRET" not in buyer_orders.text
        assert "8001" not in buyer_orders.text and "买家二隐私商品" not in buyer_orders.text
        assert _named(events, "done")[0] == {
            "mode": "fallback",
            "tools_used": ["get_my_orders"],
            "auth_required": False,
        }

        other_orders = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查一下我最近订单的物流状态"},
            headers=_headers(settings, "other_buyer"),
        )
        other_text = _combined_delta(_events(other_orders))
        assert "8001" in other_text and "YTO-BUYER2-SECRET" in other_text
        assert "SF-BUYER1" not in other_orders.text and "买家一专属商品" not in other_orders.text

        buyer_coupons = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查看我的可用优惠券"},
            headers=_headers(settings, "buyer"),
        )
        buyer_coupon_text = _combined_delta(_events(buyer_coupons))
        assert "满300减50办公券" in buyer_coupon_text and "未使用" in buyer_coupon_text
        assert "5002" not in buyer_coupons.text and "已经使用过的券" not in buyer_coupons.text
        assert "6001" not in buyer_coupons.text and "买家二专属神券" not in buyer_coupons.text
        assert harness.coupon_paths == ["/api/v1/users/2001/coupons"]

        other_coupons = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查看我的可用优惠券"},
            headers=_headers(settings, "other_buyer"),
        )
        other_coupon_text = _combined_delta(_events(other_coupons))
        assert "买家二专属神券" in other_coupon_text
        assert "满300减50办公券" not in other_coupons.text and "5001" not in other_coupons.text
        assert harness.coupon_paths[-1] == "/api/v1/users/2002/coupons"


async def test_coupon_outage_degrades_gracefully_while_product_guidance_works(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    settings = _settings()
    async with _api(session_factory, settings=settings, coupon_fail=True) as harness:
        response = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "查看我的可用优惠券"},
            headers=_headers(settings, "buyer"),
        )
        assert response.status_code == 200
        events = _events(response)
        assert "优惠券服务暂时不可用" in _combined_delta(events)
        assert _named(events, "done")[0] == {
            "mode": "fallback",
            "tools_used": ["get_my_coupons"],
            "auth_required": False,
        }
        assert harness.coupon_paths == ["/api/v1/users/2001/coupons"]
        products = await harness.client.post(
            "/api/v1/ai/assistant/stream", json={"message": "推荐办公鼠标"}
        )
        cards = _named(_events(products), "products")[0]["items"]
        assert cards and cards[0]["id"] == "107"
        assert all(item["category"] == "PERIPHERALS" for item in cards)


async def test_read_only_tools_review_detail_inactive_and_synonyms(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    async with _api(session_factory) as harness, session_factory() as session:
        keyboard = await harness.service.search_products(
            session, keyword="办公键盘", max_price=Decimal("500"), in_stock_only=True
        )
        assert keyboard["ok"] is True
        assert {item["id"] for item in keyboard["items"]} == {"107", "101"}
        charger = await harness.service.search_products(
            session, keyword="充电头", category="CHARGING"
        )
        assert [item["id"] for item in charger["items"]] == ["109"]
        detail = await harness.service.get_product_detail(session, 101)
        assert detail["ok"] is True
        assert detail["product"]["avg_rating"] == 3.5
        assert detail["product"]["positive_rate"] == 50
        assert detail["product"]["review_count"] == 4
        assert len(detail["reviews"]) == 3
        assert detail["reviews"][0]["content"] == "键盘手感稳定，办公很安静。"
        assert all(review["content"] != "这把右 Shift 有点晃。" for review in detail["reviews"])
        inactive = await harness.service.get_product_detail(session, 105)
        assert inactive["ok"] is False and inactive["error"] == "product_not_found"
        assert (await harness.service.search_products(session, keyword="办公键盘"))["total"] >= 2
        with pytest.raises(ValidationError):
            await harness.service.search_products(session, min_price=500, max_price=300)
        with pytest.raises(ValidationError):
            await harness.service.search_products(session, sort="drop_table")


def test_sliding_window_limiter_recovers_and_cleans_stale_keys() -> None:
    now = [1000.0]
    limiter = SlidingWindowRateLimiter(limit=2, clock=lambda: now[0])
    limiter.check("user:1")
    limiter.check("user:1")
    with pytest.raises(AiRateLimitError):
        limiter.check("user:1")
    limiter.check("ip:127.0.0.1")
    assert limiter.bucket_count == 2
    now[0] += 60.1
    removed = limiter.cleanup_expired()
    assert removed == 2 and limiter.bucket_count == 0
    limiter.check("user:1")
    limiter.check("user:1")
    with pytest.raises(AiRateLimitError):
        limiter.check("user:1")
    now[0] += 60.1
    limiter.check("ip:new")
    assert limiter.bucket_count == 1


async def test_sliding_window_rate_limit_returns_429_per_user_or_guest_ip(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    now = [5000.0]
    settings = _settings(ai_rate_limit_per_minute=2)

    def clock() -> float:
        return now[0]

    async with _api(session_factory, settings=settings, clock=clock) as harness:
        for _ in range(2):
            ok = await harness.client.post("/api/v1/ai/assistant/stream", json={"message": "你好"})
            assert ok.status_code == 200
        limited = await harness.client.post("/api/v1/ai/assistant/stream", json={"message": "你好"})
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "60"
        assert "请求过于频繁" in limited.text
        assert "text/event-stream" not in limited.headers.get("content-type", "")
        assert not harness.upstream_calls
        buyer_headers = _headers(settings, "buyer")
        for _ in range(2):
            buyer_ok = await harness.client.post(
                "/api/v1/ai/assistant/stream",
                json={"message": "你好"},
                headers=buyer_headers,
            )
            assert buyer_ok.status_code == 200
        buyer_limited = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "你好"},
            headers=buyer_headers,
        )
        assert buyer_limited.status_code == 429
        now[0] += 60.1
        recovered = await harness.client.post(
            "/api/v1/ai/assistant/stream", json={"message": "你好"}
        )
        assert recovered.status_code == 200
        assert harness.service.rate_limiter.bucket_count == 1


def test_ai_web_markup_is_safe_and_exposes_required_hooks() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        'id="ai-fab-btn"',
        'id="ai-overlay"',
        'id="ai-drawer"',
        'id="ai-mode-badge"',
        'id="ai-clear-btn"',
        'id="ai-close-btn"',
        'id="ai-input"',
        'id="ai-send-btn"',
        'id="ai-messages"',
        "/api/v1/ai/assistant/status",
        "/api/v1/ai/assistant/stream",
        "response.body.getReader()",
        "TextDecoder",
        "text-base sm:text-sm",
        "AI 大模型在线",
        "智能规则导购",
        "预算 500 以内推荐好评高的办公好物",
        "想买降噪耳机，对比店里几款",
        "查看我的可用优惠券并推荐凑单",
        "查一下我最近订单的物流状态",
        "去登录",
        "查看详情",
        "加入购物车",
    ):
        assert marker in html, marker
    for function_name in (
        "openAiDrawer",
        "closeAiDrawer",
        "sendAiMessage",
        "consumeAiSse",
        "renderAiProductCards",
        "resetAiConversation",
    ):
        assert "function " + function_name in html


def test_ai_settings_repr_redacts_api_key_and_daily_limit_validates() -> None:
    cfg = _configured_settings(ai_daily_llm_limit=500, ai_max_tokens=800)
    assert AI_SECRET_KEY not in repr(cfg)
    assert cfg.ai_daily_llm_limit == 500
    assert cfg.ai_max_tokens == 800
    with pytest.raises(ValidationError):
        _configured_settings(ai_daily_llm_limit=0)
    with pytest.raises(ValidationError):
        _configured_settings(ai_max_tokens=0)


async def test_ai_daily_llm_quota_circuit_breaks_and_resets_next_day(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from datetime import date as dt_date

    from app.services.ai_assistant_service import DailyQuotaLimiter

    await _seed_ai_data(session_factory)
    settings = _configured_settings(ai_daily_llm_limit=2)
    current_day = [dt_date(2026, 12, 16)]

    def handler(request: dict[str, Any]) -> httpx.Response:
        assert request["body"]["max_tokens"] == 800
        return _json_completion("直接来自模型的回复。")

    async with _api(session_factory, settings=settings, upstream_handler=handler) as harness:
        harness.service.daily_llm_quota = DailyQuotaLimiter(
            limit=2, today_fn=lambda: current_day[0]
        )
        for _ in range(2):
            ok = await harness.client.post("/api/v1/ai/assistant/stream", json={"message": "你好"})
            assert ok.status_code == 200
            events = _events(ok)
            assert _named(events, "done")[0]["mode"] == "llm"
            assert "".join(d["text"] for d in _named(events, "delta")) == "直接来自模型的回复。"
        assert len(harness.upstream_calls) == 2

        status_exhausted = await harness.client.get("/api/v1/ai/assistant/status")
        assert status_exhausted.status_code == 200
        assert status_exhausted.json() == {
            "mode": "fallback",
            "llm_configured": True,
            "model": "offline-test-model",
        }

        tripped = await harness.client.post("/api/v1/ai/assistant/stream", json={"message": "你好"})
        assert tripped.status_code == 200
        tripped_events = _events(tripped)
        assert _named(tripped_events, "done")[0]["mode"] == "fallback"
        assert len(harness.upstream_calls) == 2

        # Next calendar day automatically resets quota
        current_day[0] = dt_date(2026, 12, 17)
        next_day = await harness.client.post(
            "/api/v1/ai/assistant/stream", json={"message": "你好"}
        )
        assert next_day.status_code == 200
        assert _named(_events(next_day), "done")[0]["mode"] == "llm"
        assert len(harness.upstream_calls) == 3


def test_ai_fallback_formats_percentage_discount_universal_coupon() -> None:
    from app.services.ai_assistant_service import _format_coupons_text

    text = _format_coupons_text(
        {
            "ok": True,
            "degraded": False,
            "items": [
                {
                    "coupon_id": "9901",
                    "shop_number": "0",
                    "name": "全平台满99享9折",
                    "coupon_type": 3,
                    "threshold_amount": "99.00",
                    "discount_amount": "0.00",
                    "discount_rate": "0.90",
                    "status": "UNUSED",
                    "valid_end_time": "2027-06-01T00:00:00",
                }
            ],
        }
    )
    assert "全平台通用" in text
    assert "满 99.00 享 9 折" in text
    assert "减 0.00" not in text


async def test_ai_proxy_forwarded_ip_separates_guest_rate_buckets(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_ai_data(session_factory)
    settings = _settings(ai_rate_limit_per_minute=1)
    async with _api(session_factory, settings=settings) as harness:
        first_a = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "你好"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert first_a.status_code == 200
        second_a = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "你好"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert second_a.status_code == 429
        first_b = await harness.client.post(
            "/api/v1/ai/assistant/stream",
            json={"message": "你好"},
            headers={"X-Forwarded-For": "203.0.113.11"},
        )
        assert first_b.status_code == 200

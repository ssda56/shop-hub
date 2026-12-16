"""Chat service, REST RBAC, and WebSocket realtime tests on SQLite."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from starlette.websockets import WebSocketDisconnect

import app.services.chat_broker as chat_broker_module
from app.api.routes import router
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import TokenPayload, UserRole, create_access_token
from app.core.snowflake import SnowflakeGenerator
from app.models import Base, ChatConversation, Order, OrderItem, Refund, User
from app.models.base import now_mysql_naive
from app.schemas import ChatMessageCreateRequest
from app.services.auth_service import AuthService
from app.services.catalog_service import CatalogService
from app.services.chat_broker import ChatBroker, ChatIdentity
from app.services.chat_service import (
    ChatForbiddenError,
    ChatNotFoundError,
    ChatService,
)


async def _create_user(
    session: AsyncSession, username: str, role: UserRole, shop_number: int | None = None
) -> User:
    user = User(
        username=username,
        password_hash="x",
        role=role.value,
        shop_number=shop_number,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


def _claims(user: User) -> TokenPayload:
    return TokenPayload(
        user_id=user.id,
        username=user.username,
        role=UserRole(user.role),
        shop_number=user.shop_number,
    )


async def _seed_order(
    session: AsyncSession,
    *,
    order_id: int,
    user_id: int,
    shop_number: int,
    with_refund: bool = True,
) -> None:
    session.add(
        Order(
            id=order_id,
            user_id=user_id,
            shop_number=shop_number,
            idempotency_key=f"chat-order-{order_id}",
            status="PAID",
            original_amount=Decimal("200.00"),
            discount_amount=Decimal("0.00"),
            payable_amount=Decimal("200.00"),
            shipping_snapshot={"receiver_name": "张三"},
            expires_at=now_mysql_naive() + timedelta(minutes=15),
        )
    )
    await session.flush()
    session.add(
        OrderItem(
            order_id=order_id,
            product_id=1,
            title_snapshot="静音无线机械键盘",
            unit_price_snapshot=Decimal("199.00"),
            quantity=1,
            subtotal=Decimal("199.00"),
        )
    )
    if with_refund:
        session.add(
            Refund(
                order_id=order_id,
                user_id=user_id,
                shop_number=shop_number,
                refund_amount=Decimal("200.00"),
                reason="测试退款",
                status="PENDING",
            )
        )


async def test_conversation_creation_is_idempotent_and_role_scoped(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    async with session_factory() as session:
        buyer = await _create_user(session, "conv_buyer", UserRole.BUYER)
        merchant = await _create_user(session, "conv_merchant", UserRole.MERCHANT, 10001)
        other_buyer = await _create_user(session, "conv_other_buyer", UserRole.BUYER)
        buyer_user = _claims(buyer)
        merchant_user = _claims(merchant)
        other_buyer_user = _claims(other_buyer)
        admin_user = TokenPayload(
            user_id=9001, username="conv_admin", role=UserRole.ADMIN, shop_number=None
        )
    broker = ChatBroker(test_settings)
    service = ChatService(broker, test_settings)

    async with session_factory() as session:
        first = await service.get_or_create_conversation(
            session, user=buyer_user, shop_number=10001
        )
        second = await service.get_or_create_conversation(
            session, user=buyer_user, shop_number=10001
        )
    assert first.id == second.id
    assert first.unread_count == 0
    assert first.buyer_username == "conv_buyer"

    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(ChatConversation))
    assert count == 1

    async with session_factory() as session:
        with pytest.raises(ChatNotFoundError):
            await service.get_or_create_conversation(session, user=buyer_user, shop_number=99999)
        with pytest.raises(ChatForbiddenError):
            await service.get_or_create_conversation(session, user=merchant_user, shop_number=10001)
        with pytest.raises(ChatForbiddenError):
            await service.get_or_create_conversation(session, user=admin_user, shop_number=10001)

    async with session_factory() as session:
        buyer_list = await service.list_conversations(session, user=buyer_user)
        merchant_list = await service.list_conversations(session, user=merchant_user)
        other_list = await service.list_conversations(session, user=other_buyer_user)
    assert [item.id for item in buyer_list] == [first.id]
    assert [item.id for item in merchant_list] == [first.id]
    assert merchant_list[0].buyer_username == "conv_buyer"
    assert other_list == []

    async with session_factory() as session:
        with pytest.raises(ChatForbiddenError):
            await service.list_conversations(session, user=admin_user)
        with pytest.raises(ChatForbiddenError):
            await service.issue_ws_ticket(user=admin_user)


async def test_message_exchange_order_cards_unread_and_after_id(
    session_factory: async_sessionmaker[AsyncSession], test_settings: Settings
) -> None:
    order_generator = SnowflakeGenerator()
    order_id = order_generator.next_id()
    other_order_id = order_generator.next_id()
    async with session_factory() as session:
        buyer = await _create_user(session, "msg_buyer", UserRole.BUYER)
        merchant = await _create_user(session, "msg_merchant", UserRole.MERCHANT, 10001)
        other_buyer = await _create_user(session, "msg_other_buyer", UserRole.BUYER)
        other_merchant = await _create_user(session, "msg_other_merchant", UserRole.MERCHANT, 20002)
        await _seed_order(session, order_id=order_id, user_id=buyer.id, shop_number=10001)
        await _seed_order(
            session,
            order_id=other_order_id,
            user_id=other_buyer.id,
            shop_number=20002,
            with_refund=False,
        )
        await session.commit()
        buyer_user = _claims(buyer)
        merchant_user = _claims(merchant)
        other_buyer_user = _claims(other_buyer)
        other_merchant_user = _claims(other_merchant)
        admin_user = TokenPayload(
            user_id=9002, username="msg_admin", role=UserRole.ADMIN, shop_number=None
        )
    broker = ChatBroker(test_settings)
    service = ChatService(broker, test_settings)

    async with session_factory() as session:
        conversation = await service.get_or_create_conversation(
            session, user=buyer_user, shop_number=10001
        )
    conversation_id = int(conversation.id)

    async with session_factory() as session:
        first = await service.send_message(
            session,
            user=buyer_user,
            conversation_id=conversation_id,
            req=ChatMessageCreateRequest(msg_type="TEXT", content="你好，我想咨询订单"),
        )
    assert first.sender_role == "BUYER"
    assert first.msg_type == "TEXT"
    assert first.content == "你好，我想咨询订单"
    assert first.order_id is None

    async with session_factory() as session:
        buyer_list = await service.list_conversations(session, user=buyer_user)
        merchant_list = await service.list_conversations(session, user=merchant_user)
    assert buyer_list[0].unread_count == 0
    assert merchant_list[0].unread_count == 1
    assert merchant_list[0].last_message_preview == "你好，我想咨询订单"
    assert merchant_list[0].last_message_at is not None

    async with session_factory() as session:
        with pytest.raises(ChatForbiddenError):
            await service.send_message(
                session,
                user=merchant_user,
                conversation_id=conversation_id,
                req=ChatMessageCreateRequest(msg_type="ORDER_CARD", order_id=str(other_order_id)),
            )
        with pytest.raises(ChatNotFoundError):
            await service.send_message(
                session,
                user=merchant_user,
                conversation_id=conversation_id,
                req=ChatMessageCreateRequest(msg_type="ORDER_CARD", order_id="999999999"),
            )

    async with session_factory() as session:
        card = await service.send_message(
            session,
            user=merchant_user,
            conversation_id=conversation_id,
            req=ChatMessageCreateRequest(msg_type="ORDER_CARD", order_id=str(order_id)),
        )
    assert card.sender_role == "MERCHANT"
    assert card.msg_type == "ORDER_CARD"
    assert card.order_id == str(order_id)
    snapshot = card.order_snapshot
    assert snapshot is not None
    assert snapshot["order_id"] == str(order_id)
    assert snapshot["status"] == "PAID"
    assert snapshot["payable_amount"] == "200.00"
    assert snapshot["refund_status"] == "PENDING"
    assert snapshot["items_summary"] == [{"title": "静音无线机械键盘", "quantity": 1}]

    async with session_factory() as session:
        buyer_list = await service.list_conversations(session, user=buyer_user)
        merchant_list = await service.list_conversations(session, user=merchant_user)
    assert buyer_list[0].unread_count == 1
    assert merchant_list[0].unread_count == 1

    async with session_factory() as session:
        await service.mark_read(session, user=buyer_user, conversation_id=conversation_id)
    async with session_factory() as session:
        buyer_list = await service.list_conversations(session, user=buyer_user)
        merchant_list = await service.list_conversations(session, user=merchant_user)
    assert buyer_list[0].unread_count == 0
    assert merchant_list[0].unread_count == 1

    async with session_factory() as session:
        await service.mark_read(session, user=merchant_user, conversation_id=conversation_id)
    async with session_factory() as session:
        third = await service.send_message(
            session,
            user=buyer_user,
            conversation_id=conversation_id,
            req=ChatMessageCreateRequest(content="再补一条"),
        )
        messages = await service.list_messages(
            session,
            user=merchant_user,
            conversation_id=conversation_id,
            after_id=int(first.id),
        )
        ordered = await service.list_messages(
            session, user=buyer_user, conversation_id=conversation_id
        )
    assert [message.id for message in messages] == [card.id, third.id]
    assert [message.id for message in ordered] == [first.id, card.id, third.id]

    async with session_factory() as session:
        buyer_card = await service.send_message(
            session,
            user=buyer_user,
            conversation_id=conversation_id,
            req=ChatMessageCreateRequest(msg_type="ORDER_CARD", order_id=str(order_id)),
        )
    assert buyer_card.msg_type == "ORDER_CARD"
    assert buyer_card.sender_role == "BUYER"
    assert buyer_card.order_snapshot is not None
    assert buyer_card.order_snapshot["order_id"] == str(order_id)

    async with session_factory() as session:
        with pytest.raises(ChatForbiddenError):
            await service.list_messages(
                session, user=other_buyer_user, conversation_id=conversation_id
            )
        with pytest.raises(ChatForbiddenError):
            await service.send_message(
                session,
                user=other_buyer_user,
                conversation_id=conversation_id,
                req=ChatMessageCreateRequest(content="越权"),
            )
        with pytest.raises(ChatForbiddenError):
            await service.list_messages(
                session, user=other_merchant_user, conversation_id=conversation_id
            )
        with pytest.raises(ChatForbiddenError):
            await service.list_messages(session, user=admin_user, conversation_id=conversation_id)
        with pytest.raises(ChatNotFoundError):
            await service.list_messages(session, user=buyer_user, conversation_id=999999)


async def test_chat_broker_ticket_is_single_use(test_settings: Settings) -> None:
    broker = ChatBroker(test_settings)
    identity = ChatIdentity(role=UserRole.BUYER, user_id=1001, shop_number=None)
    ticket = await broker.issue_ticket(identity)
    assert await broker.consume_ticket(ticket) == identity
    assert await broker.consume_ticket(ticket) is None
    assert await broker.consume_ticket("not-a-real-ticket") is None


async def test_chat_broker_ticket_expires(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
) -> None:
    clock = {"now": 1000.0}

    class FakeTime:
        @staticmethod
        def monotonic() -> float:
            return clock["now"]

    monkeypatch.setattr(chat_broker_module, "time", FakeTime)
    broker = ChatBroker(test_settings)
    identity = ChatIdentity(role=UserRole.MERCHANT, user_id=2001, shop_number=10001)
    ticket = await broker.issue_ticket(identity)
    clock["now"] += test_settings.chat_ws_ticket_ttl_seconds + 1
    assert await broker.consume_ticket(ticket) is None


def test_chat_message_payload_validation() -> None:
    with pytest.raises(ValidationError):
        ChatMessageCreateRequest(msg_type="TEXT", content="   ")
    with pytest.raises(ValidationError):
        ChatMessageCreateRequest(msg_type="ORDER_CARD")
    with pytest.raises(ValidationError):
        ChatMessageCreateRequest(msg_type="TEXT", content="x" * 1001)
    assert ChatMessageCreateRequest(msg_type="TEXT", content="ok").msg_type == "TEXT"


def test_web_index_has_chat_ui_and_no_innerhtml() -> None:
    html = (Path(__file__).resolve().parents[2] / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        "buyer-chat-btn",
        "buyer-chat-unread-wrap",
        "chat-drawer",
        "merchant-chat-module",
        "buyer-chat-form",
        "merchant-chat-form",
        "联系客服",
    ):
        assert marker in html


def _build_chat_test_app(settings: Settings, db_path: Path) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30})
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        db = DatabaseManager(settings, engine=engine)
        async with db.sessionmaker() as session:
            session.add(
                User(
                    id=9003,
                    username="ws_admin",
                    password_hash="x",
                    role="ADMIN",
                )
            )
            await session.commit()
        broker = ChatBroker(settings)
        app.state.settings = settings
        app.state.db = db
        app.state.auth_service = AuthService(settings)
        app.state.catalog_service = CatalogService()
        app.state.chat_broker = broker
        app.state.chat_service = ChatService(broker, settings)
        await broker.start()
        try:
            yield
        finally:
            await broker.close()
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(router)
    return app


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_chat_rest_rbac_and_websocket_realtime(tmp_path: Path, test_settings: Settings) -> None:
    app = _build_chat_test_app(test_settings, tmp_path / "chat_ws.db")
    with TestClient(app) as client:
        buyer = client.post(
            "/api/v1/auth/register",
            json={"username": "ws_buyer", "password": "secret123", "role": "BUYER"},
        )
        merchant = client.post(
            "/api/v1/auth/register",
            json={
                "username": "ws_merchant",
                "password": "secret123",
                "role": "MERCHANT",
                "shop_number": "10001",
            },
        )
        other_buyer = client.post(
            "/api/v1/auth/register",
            json={"username": "ws_other_buyer", "password": "secret123", "role": "BUYER"},
        )
        other_merchant = client.post(
            "/api/v1/auth/register",
            json={
                "username": "ws_other_merchant",
                "password": "secret123",
                "role": "MERCHANT",
                "shop_number": "20002",
            },
        )
        assert buyer.status_code == 201
        assert merchant.status_code == 201
        assert other_buyer.status_code == 201
        assert other_merchant.status_code == 201
        buyer_headers = _auth_headers(buyer.json()["access_token"])
        merchant_headers = _auth_headers(merchant.json()["access_token"])
        other_buyer_headers = _auth_headers(other_buyer.json()["access_token"])
        other_merchant_headers = _auth_headers(other_merchant.json()["access_token"])
        admin_headers = _auth_headers(
            create_access_token(
                user_id=9003,
                username="ws_admin",
                role=UserRole.ADMIN,
                shop_number=None,
                settings=test_settings,
            )
        )

        assert client.get("/api/v1/chat/conversations").status_code == 401
        assert client.post("/api/v1/chat/ws-ticket").status_code == 401

        created = client.post(
            "/api/v1/chat/conversations",
            headers=buyer_headers,
            json={"shop_number": "10001"},
        )
        assert created.status_code == 200
        conversation_id = created.json()["id"]

        admin_checks = (
            ("GET", "/api/v1/chat/conversations", None),
            ("POST", "/api/v1/chat/conversations", {"shop_number": "10001"}),
            ("GET", f"/api/v1/chat/conversations/{conversation_id}/messages", None),
            ("POST", f"/api/v1/chat/conversations/{conversation_id}/messages", {"content": "x"}),
            ("POST", f"/api/v1/chat/conversations/{conversation_id}/read", None),
            ("POST", "/api/v1/chat/ws-ticket", None),
        )
        for method, path, payload in admin_checks:
            response = client.request(method, path, headers=admin_headers, json=payload)
            assert response.status_code == 403, (method, path)

        for headers in (other_buyer_headers, other_merchant_headers):
            denied = client.get(
                f"/api/v1/chat/conversations/{conversation_id}/messages", headers=headers
            )
            assert denied.status_code == 403

        merchant_ticket = client.post("/api/v1/chat/ws-ticket", headers=merchant_headers)
        assert merchant_ticket.status_code == 200
        ticket_payload = merchant_ticket.json()
        assert ticket_payload["expires_in"] == test_settings.chat_ws_ticket_ttl_seconds
        ws_url = f"/api/v1/chat/ws?ticket={ticket_payload['ticket']}"

        with client.websocket_connect(ws_url) as websocket:
            sent = client.post(
                f"/api/v1/chat/conversations/{conversation_id}/messages",
                headers=buyer_headers,
                json={"msg_type": "TEXT", "content": "你好，客服"},
            )
            assert sent.status_code == 201
            event = websocket.receive_json()
            assert event["type"] == "chat_message"
            assert event["conversation_id"] == conversation_id
            assert event["message"]["sender_role"] == "BUYER"
            assert event["message"]["content"] == "你好，客服"
            websocket.send_text("ping")
            assert websocket.receive_text() == "pong"

        with (
            pytest.raises(WebSocketDisconnect) as duplicate,
            client.websocket_connect(ws_url) as websocket,
        ):
            websocket.receive_json()
        assert duplicate.value.code == 4401

        with (
            pytest.raises(WebSocketDisconnect) as invalid_ticket,
            client.websocket_connect("/api/v1/chat/ws?ticket=invalid-ticket") as websocket,
        ):
            websocket.receive_json()
        assert invalid_ticket.value.code == 4401

        merchant_list = client.get("/api/v1/chat/conversations", headers=merchant_headers)
        assert merchant_list.status_code == 200
        assert merchant_list.json()[0]["unread_count"] == 1
        marked = client.post(
            f"/api/v1/chat/conversations/{conversation_id}/read", headers=merchant_headers
        )
        assert marked.status_code == 204
        assert (
            client.get("/api/v1/chat/conversations", headers=merchant_headers).json()[0][
                "unread_count"
            ]
            == 0
        )

        reply = client.post(
            f"/api/v1/chat/conversations/{conversation_id}/messages",
            headers=merchant_headers,
            json={"msg_type": "TEXT", "content": "您好，请稍等"},
        )
        assert reply.status_code == 201
        assert (
            client.get("/api/v1/chat/conversations", headers=buyer_headers).json()[0][
                "unread_count"
            ]
            == 1
        )

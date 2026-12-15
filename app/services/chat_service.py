"""Buyer/merchant chat conversations, order cards, unread counters, and tickets."""

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security import TokenPayload, UserRole
from app.models import ChatConversation, ChatMessage, Order, OrderItem, Refund, User
from app.models.base import now_mysql_naive
from app.schemas import (
    ChatConversationResponse,
    ChatMessageCreateRequest,
    ChatMessageResponse,
    ChatWsTicketResponse,
)
from app.services.chat_broker import ChatBroker, ChatIdentity

MAX_PREVIEW_LENGTH = 120
_CHAT_ROLES = (UserRole.BUYER, UserRole.MERCHANT)


class ChatForbiddenError(RuntimeError):
    """Raised when a caller is not allowed to use chat or touch a conversation."""


class ChatNotFoundError(RuntimeError):
    """Raised when a chat conversation, order, or merchant shop does not exist."""


class ChatValidationError(RuntimeError):
    """Raised when a chat message violates service-level validation."""


def _require_chat_role(user: TokenPayload) -> UserRole:
    if user.role not in _CHAT_ROLES:
        raise ChatForbiddenError("chat is only available to buyers and merchants")
    if user.role is UserRole.MERCHANT and user.shop_number is None:
        raise ChatForbiddenError("merchant account is not bound to a shop")
    return user.role


def _message_response(message: ChatMessage) -> ChatMessageResponse:
    return ChatMessageResponse(
        id=str(message.id),
        conversation_id=str(message.conversation_id),
        sender_id=str(message.sender_id),
        sender_role=message.sender_role,
        msg_type=message.msg_type,
        content=message.content,
        order_id=str(message.order_id) if message.order_id is not None else None,
        order_snapshot=message.order_snapshot,
        created_at=message.created_at,
    )


def _conversation_response(
    conversation: ChatConversation, *, buyer_username: str, unread_count: int
) -> ChatConversationResponse:
    return ChatConversationResponse(
        id=str(conversation.id),
        buyer_id=str(conversation.buyer_id),
        buyer_username=buyer_username,
        shop_number=str(conversation.shop_number),
        last_message_preview=conversation.last_message_preview,
        last_message_at=conversation.last_message_at,
        unread_count=unread_count,
    )


class ChatService:
    """Strict BUYER/MERCHANT chat service with SQLite/MySQL-compatible persistence."""

    def __init__(self, broker: ChatBroker, settings: Settings | None = None) -> None:
        self._broker = broker
        self._settings = settings or get_settings()

    async def get_or_create_conversation(
        self, session: AsyncSession, *, user: TokenPayload, shop_number: int
    ) -> ChatConversationResponse:
        """Idempotently open the buyer/shop conversation after verifying the merchant."""
        role = _require_chat_role(user)
        if role is not UserRole.BUYER:
            raise ChatForbiddenError("only buyers can start a chat conversation")
        merchant_id = await session.scalar(
            select(User.id)
            .where(
                User.role == UserRole.MERCHANT.value,
                User.shop_number == shop_number,
            )
            .limit(1)
        )
        if merchant_id is None:
            raise ChatNotFoundError("merchant shop not found")
        conversation = await self._find_conversation(
            session, buyer_id=user.user_id, shop_number=shop_number
        )
        if conversation is None:
            conversation = ChatConversation(
                buyer_id=user.user_id,
                shop_number=shop_number,
                last_message_preview="",
                buyer_unread_count=0,
                merchant_unread_count=0,
            )
            session.add(conversation)
            try:
                await session.commit()
                await session.refresh(conversation)
            except IntegrityError:
                await session.rollback()
                conversation = await self._find_conversation(
                    session, buyer_id=user.user_id, shop_number=shop_number
                )
                if conversation is None:
                    raise
        return _conversation_response(
            conversation,
            buyer_username=user.username,
            unread_count=conversation.buyer_unread_count,
        )

    async def list_conversations(
        self, session: AsyncSession, *, user: TokenPayload
    ) -> list[ChatConversationResponse]:
        """List only the caller's conversations, newest activity first."""
        role = _require_chat_role(user)
        stmt = select(ChatConversation, User.username).outerjoin(
            User, User.id == ChatConversation.buyer_id
        )
        if role is UserRole.BUYER:
            stmt = stmt.where(ChatConversation.buyer_id == user.user_id)
        else:
            if user.shop_number is None:
                raise ChatForbiddenError("merchant account is not bound to a shop")
            stmt = stmt.where(ChatConversation.shop_number == user.shop_number)
        stmt = stmt.order_by(ChatConversation.last_message_at.desc(), ChatConversation.id.desc())
        rows = (await session.execute(stmt)).all()
        return [
            _conversation_response(
                conversation,
                buyer_username=username or "未知买家",
                unread_count=self._unread_count(conversation, role),
            )
            for conversation, username in rows
        ]

    async def list_messages(
        self,
        session: AsyncSession,
        *,
        user: TokenPayload,
        conversation_id: int,
        after_id: int | None = None,
        limit: int = 50,
    ) -> list[ChatMessageResponse]:
        """Return an ascending slice, optionally only messages newer than `after_id`."""
        await self._authorize_conversation(session, user=user, conversation_id=conversation_id)
        stmt = select(ChatMessage).where(ChatMessage.conversation_id == conversation_id)
        if after_id is not None:
            stmt = stmt.where(ChatMessage.id > after_id)
        stmt = stmt.order_by(ChatMessage.id.asc()).limit(limit)
        messages = (await session.scalars(stmt)).all()
        return [_message_response(message) for message in messages]

    async def send_message(
        self,
        session: AsyncSession,
        *,
        user: TokenPayload,
        conversation_id: int,
        req: ChatMessageCreateRequest,
    ) -> ChatMessageResponse:
        """Persist a text/order-card message, bump the peer unread count, then broadcast."""
        role = _require_chat_role(user)
        conversation = await self._authorize_conversation(
            session, user=user, conversation_id=conversation_id
        )
        content = req.content
        if len(content) > self._settings.chat_max_message_length:
            raise ChatValidationError("message exceeds the maximum length")
        order_id_value: int | None = None
        order_snapshot: dict[str, Any] | None = None
        if req.msg_type == "ORDER_CARD":
            if req.order_id is None:
                raise ChatValidationError("ORDER_CARD messages require order_id")
            order_id_value = int(req.order_id)
            order = await session.get(Order, order_id_value)
            if order is None:
                raise ChatNotFoundError("order not found")
            if (
                order.user_id != conversation.buyer_id
                or order.shop_number != conversation.shop_number
            ):
                raise ChatForbiddenError("order does not belong to this conversation")
            order_snapshot = await self._build_order_snapshot(session, order=order)
        preview_source = content.strip()
        if not preview_source:
            if req.msg_type == "TEXT":
                raise ChatValidationError("TEXT messages require non-empty content")
            preview_source = f"[订单卡片] 订单 #{order_id_value}"
        preview = preview_source[:MAX_PREVIEW_LENGTH]
        now = now_mysql_naive()
        buyer_id = conversation.buyer_id
        shop_number = conversation.shop_number
        message = ChatMessage(
            conversation_id=conversation.id,
            sender_id=user.user_id,
            sender_role=role.value,
            msg_type=req.msg_type,
            content=content,
            order_id=order_id_value,
            order_snapshot=order_snapshot,
            created_at=now,
        )
        session.add(message)
        values: dict[str, Any] = {
            "last_message_preview": preview,
            "last_message_at": now,
            "updated_at": now,
        }
        if role is UserRole.BUYER:
            values["merchant_unread_count"] = ChatConversation.merchant_unread_count + 1
        else:
            values["buyer_unread_count"] = ChatConversation.buyer_unread_count + 1
        await session.execute(
            update(ChatConversation).where(ChatConversation.id == conversation.id).values(**values)
        )
        await session.commit()
        await session.refresh(message)
        response = _message_response(message)
        await self._broker.publish_chat_message(
            buyer_id=buyer_id,
            shop_number=shop_number,
            conversation_id=conversation_id,
            message=response.model_dump(mode="json"),
        )
        return response

    async def mark_read(
        self, session: AsyncSession, *, user: TokenPayload, conversation_id: int
    ) -> None:
        """Clear only the current caller's unread counter for a conversation."""
        role = _require_chat_role(user)
        conversation = await self._authorize_conversation(
            session, user=user, conversation_id=conversation_id
        )
        values: dict[str, Any] = (
            {"buyer_unread_count": 0} if role is UserRole.BUYER else {"merchant_unread_count": 0}
        )
        await session.execute(
            update(ChatConversation).where(ChatConversation.id == conversation.id).values(**values)
        )
        await session.commit()

    async def issue_ws_ticket(self, *, user: TokenPayload) -> ChatWsTicketResponse:
        """Issue a one-time WebSocket ticket for a buyer or merchant."""
        role = _require_chat_role(user)
        identity = ChatIdentity(
            role=role,
            user_id=user.user_id,
            shop_number=user.shop_number if role is UserRole.MERCHANT else None,
        )
        ticket = await self._broker.issue_ticket(identity)
        return ChatWsTicketResponse(
            ticket=ticket,
            expires_in=self._settings.chat_ws_ticket_ttl_seconds,
        )

    async def _authorize_conversation(
        self, session: AsyncSession, *, user: TokenPayload, conversation_id: int
    ) -> ChatConversation:
        role = _require_chat_role(user)
        conversation = await session.get(ChatConversation, conversation_id)
        if conversation is None:
            raise ChatNotFoundError("conversation not found")
        if role is UserRole.BUYER:
            if conversation.buyer_id != user.user_id:
                raise ChatForbiddenError("conversation does not belong to this buyer")
        elif conversation.shop_number != user.shop_number:
            raise ChatForbiddenError("conversation does not belong to this merchant")
        return conversation

    @staticmethod
    async def _find_conversation(
        session: AsyncSession, *, buyer_id: int, shop_number: int
    ) -> ChatConversation | None:
        return await session.scalar(
            select(ChatConversation).where(
                ChatConversation.buyer_id == buyer_id,
                ChatConversation.shop_number == shop_number,
            )
        )

    @staticmethod
    async def _build_order_snapshot(session: AsyncSession, *, order: Order) -> dict[str, Any]:
        items = (
            await session.scalars(
                select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id.asc())
            )
        ).all()
        refund = await session.scalar(select(Refund).where(Refund.order_id == order.id))
        return {
            "order_id": str(order.id),
            "status": order.status,
            "payable_amount": str(order.payable_amount),
            "refund_status": refund.status if refund is not None else None,
            "items_summary": [
                {"title": item.title_snapshot, "quantity": item.quantity} for item in items
            ],
        }

    @staticmethod
    def _unread_count(conversation: ChatConversation, role: UserRole) -> int:
        if role is UserRole.BUYER:
            return conversation.buyer_unread_count
        return conversation.merchant_unread_count

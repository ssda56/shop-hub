"""In-process WebSocket hub with optional Redis Pub/Sub fan-out and one-time tickets."""

import asyncio
import contextlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket
from redis.asyncio import Redis
from redis.asyncio.client import PubSub

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.security import UserRole

logger = get_logger(__name__)
CHAT_EVENT_CHANNEL = "shop:chat:events"
CHAT_TICKET_PREFIX = "shop:chat:ticket:"
_CONSUME_TICKET_LUA = (
    "local v = redis.call('GET', KEYS[1]); if v then redis.call('DEL', KEYS[1]) end; return v"
)


@dataclass(frozen=True, slots=True)
class ChatIdentity:
    """Identity derived from a one-time WebSocket ticket."""

    role: UserRole
    user_id: int
    shop_number: int | None


class ChatBroker:
    """Track local chat sockets, issue one-time tickets, and fan out chat events."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._connections: dict[tuple[str, int], set[WebSocket]] = {}
        self._tickets: dict[str, tuple[ChatIdentity, float]] = {}
        self._redis: Redis | None = None
        self._pubsub: PubSub | None = None
        self._subscriber_task: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> None:
        """Start the Redis subscriber when a Redis URL is configured."""
        if not self._settings.redis_url or self._subscriber_task is not None:
            return
        self._closed = False
        self._redis = Redis.from_url(self._settings.redis_url, decode_responses=True)
        self._subscriber_task = asyncio.create_task(self._listen())

    async def close(self) -> None:
        """Cancel the subscriber and release the Redis client."""
        self._closed = True
        task = self._subscriber_task
        self._subscriber_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._pubsub is not None:
            with contextlib.suppress(Exception):
                await self._pubsub.aclose()
            self._pubsub = None
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.aclose()
            self._redis = None

    async def _listen(self) -> None:
        while not self._closed:
            try:
                if self._redis is None:
                    return
                pubsub = self._redis.pubsub()
                self._pubsub = pubsub
                await pubsub.subscribe(CHAT_EVENT_CHANNEL)
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    data = message.get("data")
                    if isinstance(data, str):
                        await self._handle_redis_event(data)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("chat_broker_subscriber_failed")
                if self._pubsub is not None:
                    with contextlib.suppress(Exception):
                        await self._pubsub.aclose()
                    self._pubsub = None
                if self._closed:
                    return
                await asyncio.sleep(1.0)

    async def _handle_redis_event(self, raw: str) -> None:
        try:
            envelope = json.loads(raw)
            buyer_id = int(envelope["buyer_id"])
            shop_number = int(envelope["shop_number"])
            event = envelope["event"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            logger.warning("chat_broker_bad_redis_event")
            return
        if not isinstance(event, dict):
            logger.warning("chat_broker_bad_redis_event")
            return
        await self._dispatch_local(buyer_id=buyer_id, shop_number=shop_number, event=event)

    @staticmethod
    def _identity_key(identity: ChatIdentity) -> tuple[str, int]:
        if identity.role is UserRole.BUYER:
            return ("BUYER", identity.user_id)
        if identity.role is UserRole.MERCHANT and identity.shop_number is not None:
            return ("MERCHANT", identity.shop_number)
        raise ValueError("unsupported chat identity")

    async def register(self, identity: ChatIdentity, websocket: WebSocket) -> None:
        """Register a live socket under its buyer or merchant identity."""
        self._connections.setdefault(self._identity_key(identity), set()).add(websocket)

    async def unregister(self, identity: ChatIdentity, websocket: WebSocket) -> None:
        """Remove a socket and discard empty identity buckets."""
        key = self._identity_key(identity)
        sockets = self._connections.get(key)
        if sockets is None:
            return
        sockets.discard(websocket)
        if not sockets:
            self._connections.pop(key, None)

    async def issue_ticket(self, identity: ChatIdentity) -> str:
        """Issue a short-lived one-time WebSocket ticket."""
        ticket = secrets.token_urlsafe(32)
        payload = json.dumps(
            {
                "role": identity.role.value,
                "user_id": identity.user_id,
                "shop_number": identity.shop_number,
            }
        )
        ttl = self._settings.chat_ws_ticket_ttl_seconds
        if self._settings.redis_url and self._redis is not None:
            await self._redis.setex(self._ticket_key(ticket), ttl, payload)
            return ticket
        self._prune_tickets()
        self._tickets[ticket] = (identity, time.monotonic() + ttl)
        return ticket

    async def consume_ticket(self, ticket: str | None) -> ChatIdentity | None:
        """Atomically consume a ticket; expired, reused, or unknown tickets fail."""
        if not ticket:
            return None
        if self._settings.redis_url and self._redis is not None:
            raw = await self._redis.eval(_CONSUME_TICKET_LUA, 1, self._ticket_key(ticket))
            if raw is None:
                return None
            return self._decode_identity(raw)
        entry = self._tickets.pop(ticket, None)
        if entry is None:
            return None
        identity, expires_at = entry
        if expires_at <= time.monotonic():
            return None
        return identity

    async def publish_chat_message(
        self,
        *,
        buyer_id: int,
        shop_number: int,
        conversation_id: int,
        message: dict[str, Any],
    ) -> None:
        """Publish a chat_message event to local sockets or across Redis Pub/Sub."""
        event: dict[str, Any] = {
            "type": "chat_message",
            "conversation_id": str(conversation_id),
            "message": message,
        }
        if self._redis is not None:
            envelope = {"buyer_id": buyer_id, "shop_number": shop_number, "event": event}
            try:
                await self._redis.publish(
                    CHAT_EVENT_CHANNEL, json.dumps(envelope, ensure_ascii=False)
                )
                return
            except Exception:
                logger.exception("chat_broker_publish_failed", conversation_id=conversation_id)
        await self._dispatch_local(buyer_id=buyer_id, shop_number=shop_number, event=event)

    async def _dispatch_local(
        self, *, buyer_id: int, shop_number: int, event: dict[str, Any]
    ) -> None:
        payload = json.dumps(event, ensure_ascii=False)
        sockets = [
            *self._connections.get(("BUYER", buyer_id), ()),
            *self._connections.get(("MERCHANT", shop_number), ()),
        ]
        for socket in sockets:
            try:
                await socket.send_text(payload)
            except Exception:
                logger.warning(
                    "chat_broker_send_failed", buyer_id=buyer_id, shop_number=shop_number
                )
                self._drop_socket(socket)

    def _drop_socket(self, socket: WebSocket) -> None:
        for key, sockets in list(self._connections.items()):
            sockets.discard(socket)
            if not sockets:
                self._connections.pop(key, None)

    def _prune_tickets(self) -> None:
        deadline = time.monotonic()
        expired = [key for key, (_, expires_at) in self._tickets.items() if expires_at <= deadline]
        for key in expired:
            self._tickets.pop(key, None)

    @staticmethod
    def _ticket_key(ticket: str) -> str:
        return f"{CHAT_TICKET_PREFIX}{ticket}"

    @staticmethod
    def _decode_identity(raw: object) -> ChatIdentity | None:
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            if not isinstance(raw, str):
                return None
            payload = json.loads(raw)
            role = UserRole(str(payload["role"]))
            user_id = int(payload["user_id"])
            shop_raw = payload.get("shop_number")
            shop_number = int(shop_raw) if shop_raw is not None else None
        except (TypeError, ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if role not in (UserRole.BUYER, UserRole.MERCHANT):
            return None
        if role is UserRole.MERCHANT and shop_number is None:
            return None
        if role is UserRole.BUYER:
            shop_number = None
        return ChatIdentity(role=role, user_id=user_id, shop_number=shop_number)

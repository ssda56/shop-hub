"""Reusable FastAPI dependencies for DB sessions, JWT auth, and merchant RBAC."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthError, TokenPayload, UserRole, decode_access_token
from app.models import User

_bearer = HTTPBearer(auto_error=False)


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a scoped SQLAlchemy AsyncSession from `app.state.db`."""
    async for session in request.app.state.db.get_session():
        yield session


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TokenPayload:
    """Validate a Bearer JWT and reject deleted users or stale token versions."""
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="missing bearer token")
    try:
        payload = decode_access_token(credentials.credentials, settings=request.app.state.settings)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    row = (
        await session.execute(select(User.id, User.token_version).where(User.id == payload.user_id))
    ).one_or_none()
    if row is None or int(row[1]) != payload.token_version:
        raise HTTPException(status_code=401, detail="token is no longer valid")
    return payload


async def get_optional_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TokenPayload | None:
    """Allow guests only when the Authorization header is absent; never mask bad tokens."""
    authorization = request.headers.get("authorization")
    if authorization is None:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(status_code=401, detail="invalid authorization header")
    token = parts[1].strip()
    try:
        payload = decode_access_token(token, settings=request.app.state.settings)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    row = (
        await session.execute(select(User.id, User.token_version).where(User.id == payload.user_id))
    ).one_or_none()
    if row is None or int(row[1]) != payload.token_version:
        raise HTTPException(status_code=401, detail="token is no longer valid")
    return payload


def require_buyer(
    user: Annotated[TokenPayload, Depends(get_current_user)],
) -> TokenPayload:
    """Enforce that the caller is an authenticated BUYER."""
    if user.role is not UserRole.BUYER:
        raise HTTPException(status_code=403, detail="buyer role required")
    return user


def require_merchant(
    user: Annotated[TokenPayload, Depends(get_current_user)],
) -> TokenPayload:
    """Enforce that the caller is an authenticated MERCHANT bound to a shop_number."""
    if user.role is not UserRole.MERCHANT or user.shop_number is None:
        raise HTTPException(status_code=403, detail="merchant role required")
    return user


def require_admin(
    user: Annotated[TokenPayload, Depends(get_current_user)],
) -> TokenPayload:
    """Enforce that the caller is an authenticated ADMIN."""
    if user.role is not UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="admin role required")
    return user

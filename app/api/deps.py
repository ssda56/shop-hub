"""Reusable FastAPI dependencies for DB sessions, JWT auth, and merchant RBAC."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthError, TokenPayload, UserRole, decode_access_token

_bearer = HTTPBearer(auto_error=False)


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a scoped SQLAlchemy AsyncSession from `app.state.db`."""
    async for session in request.app.state.db.get_session():
        yield session


def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> TokenPayload:
    """Validate Bearer JWT token and return typed user claims."""
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="missing bearer token")
    try:
        return decode_access_token(credentials.credentials, settings=request.app.state.settings)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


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

"""Phase 1: AuthService registration, login, and RBAC token tests on real SQLite."""

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import AuthError, UserRole, decode_access_token
from app.models import User
from app.schemas import LoginRequest, RegisterRequest
from app.services.auth_service import AuthConflictError, AuthService


async def test_register_buyer_and_merchant_issue_signed_tokens(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    service = AuthService(test_settings)
    buyer = await service.register(
        db_session, RegisterRequest(username="buyer_a", password="secret123")
    )
    assert buyer.user.role is UserRole.BUYER
    assert buyer.user.shop_number is None
    buyer_claims = decode_access_token(buyer.access_token, settings=test_settings)
    assert buyer_claims.user_id == int(buyer.user.user_id)
    assert buyer_claims.role is UserRole.BUYER

    merchant = await service.register(
        db_session,
        RegisterRequest(
            username="merchant_a",
            password="secret123",
            role=UserRole.MERCHANT,
            shop_number="10001",
        ),
    )
    assert merchant.user.role is UserRole.MERCHANT
    assert merchant.user.shop_number == "10001"
    merchant_claims = decode_access_token(merchant.access_token, settings=test_settings)
    assert merchant_claims.role is UserRole.MERCHANT
    assert merchant_claims.shop_number == 10001

    count = await db_session.scalar(select(func.count()).select_from(User))
    assert count == 2


async def test_merchant_registration_requires_shop_number(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    service = AuthService(test_settings)
    with pytest.raises(AuthConflictError, match="shop_number"):
        await service.register(
            db_session,
            RegisterRequest(
                username="merchant_missing_shop",
                password="secret123",
                role=UserRole.MERCHANT,
            ),
        )
    count = await db_session.scalar(select(func.count()).select_from(User))
    assert count == 0


async def test_buyer_registration_forces_shop_number_none(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    service = AuthService(test_settings)
    response = await service.register(
        db_session,
        RegisterRequest(
            username="buyer_with_shop",
            password="secret123",
            role=UserRole.BUYER,
            shop_number="10001",
        ),
    )
    assert response.user.shop_number is None
    user = await db_session.scalar(select(User).where(User.username == "buyer_with_shop"))
    assert user is not None
    assert user.shop_number is None


async def test_duplicate_username_raises_conflict(db_session: AsyncSession) -> None:
    service = AuthService()
    req = RegisterRequest(username="buyer_dup", password="secret123")
    await service.register(db_session, req)
    with pytest.raises(AuthConflictError, match="already"):
        await service.register(db_session, req)
    count = await db_session.scalar(select(func.count()).select_from(User))
    assert count == 1


async def test_login_verifies_credentials(db_session: AsyncSession) -> None:
    service = AuthService()
    await service.register(
        db_session,
        RegisterRequest(
            username="merchant_login",
            password="secret123",
            role=UserRole.MERCHANT,
            shop_number="10001",
        ),
    )
    token = await service.login(
        db_session, LoginRequest(username="merchant_login", password="secret123")
    )
    assert token.user.shop_number == "10001"
    assert token.user.role is UserRole.MERCHANT

    with pytest.raises(AuthError):
        await service.login(
            db_session, LoginRequest(username="merchant_login", password="wrong-pass")
        )
    with pytest.raises(AuthError):
        await service.login(db_session, LoginRequest(username="unknown_user", password="secret123"))

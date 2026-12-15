"""User registration, login, and role validation service."""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.security import (
    AuthError,
    UserRole,
    create_access_token,
    hash_password,
    verify_password,
)
from app.models import User
from app.schemas import AuthTokenResponse, LoginRequest, RegisterRequest, UserProfile

logger = get_logger(__name__)


class AuthConflictError(RuntimeError):
    """Raised on duplicate username or invalid merchant shop binding."""


class AuthService:
    """Manages BUYER, MERCHANT, and ADMIN accounts with Argon2id + JWT."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def register(self, session: AsyncSession, req: RegisterRequest) -> AuthTokenResponse:
        """Create a buyer or merchant account and return a signed JWT."""
        if req.role is not UserRole.BUYER and req.role is not UserRole.MERCHANT:
            raise AuthConflictError("only buyer and merchant accounts can self-register")
        if req.role is UserRole.MERCHANT:
            if req.shop_number is None:
                raise AuthConflictError("merchant registration requires a positive shop_number")
            shop_number = int(req.shop_number)
        else:
            shop_number = None
        existing = await session.scalar(select(User.id).where(User.username == req.username))
        if existing is not None:
            raise AuthConflictError("username already registered")
        user = User(
            username=req.username,
            password_hash=hash_password(req.password),
            role=req.role.value,
            shop_number=shop_number,
        )
        session.add(user)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise AuthConflictError("username already registered") from None
        await session.refresh(user)
        logger.info("auth_registered", user_id=user.id, role=user.role)
        return self._token_response(user)

    async def login(self, session: AsyncSession, req: LoginRequest) -> AuthTokenResponse:
        """Verify credentials and issue a signed JWT access token."""
        user = await session.scalar(select(User).where(User.username == req.username))
        if user is None or not verify_password(req.password, user.password_hash):
            raise AuthError("invalid username or password")
        logger.info("auth_logged_in", user_id=user.id, role=user.role)
        return self._token_response(user)

    def _token_response(self, user: User) -> AuthTokenResponse:
        role = UserRole(user.role)
        token = create_access_token(
            user_id=user.id,
            username=user.username,
            role=role,
            shop_number=user.shop_number,
            settings=self._settings,
        )
        profile = UserProfile(
            user_id=str(user.id),
            username=user.username,
            role=role,
            shop_number=str(user.shop_number) if user.shop_number is not None else None,
        )
        return AuthTokenResponse(access_token=token, user=profile)

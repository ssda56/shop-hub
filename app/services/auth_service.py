"""User registration, login, and role validation service."""

from sqlalchemy import select, update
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
from app.schemas import (
    AuthTokenResponse,
    LoginRequest,
    PasswordChangeRequest,
    ProfileUpdateRequest,
    RegisterRequest,
    UserProfile,
)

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

    async def get_me(self, session: AsyncSession, *, user_id: int) -> UserProfile:
        """Return the current account profile with optional nickname and avatar."""
        user = await session.get(User, user_id)
        if user is None:
            raise AuthError("user not found")
        return self._profile_response(user)

    async def update_profile(
        self, session: AsyncSession, *, user_id: int, req: ProfileUpdateRequest
    ) -> UserProfile:
        """Patch nickname/avatar only when explicitly present, including explicit null."""
        user = await session.get(User, user_id)
        if user is None:
            raise AuthError("user not found")
        fields = req.model_fields_set
        if "nickname" in fields:
            user.nickname = req.nickname
        if "avatar_url" in fields:
            user.avatar_url = req.avatar_url
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        await session.refresh(user)
        logger.info("auth_profile_updated", user_id=user_id)
        return self._profile_response(user)

    async def update_avatar(
        self, session: AsyncSession, *, user_id: int, avatar_url: str
    ) -> UserProfile:
        """Persist an already validated uploaded avatar URL to the current user."""
        user = await session.get(User, user_id)
        if user is None:
            raise AuthError("user not found")
        user.avatar_url = avatar_url
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        await session.refresh(user)
        logger.info("auth_avatar_updated", user_id=user_id)
        return self._profile_response(user)

    async def change_password(
        self, session: AsyncSession, *, user_id: int, req: PasswordChangeRequest
    ) -> AuthTokenResponse:
        """Verify the old Argon2 hash, rotate password/version, and issue a fresh token."""
        user = await session.get(User, user_id)
        if user is None:
            raise AuthError("user not found")
        if not verify_password(req.current_password, user.password_hash):
            raise AuthError("current password is incorrect")
        try:
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(
                    password_hash=hash_password(req.new_password),
                    token_version=User.token_version + 1,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        refreshed = await session.get(User, user_id, populate_existing=True)
        if refreshed is None:
            raise AuthError("user not found")
        logger.info(
            "auth_password_changed",
            user_id=user_id,
            token_version=refreshed.token_version,
        )
        return self._token_response(refreshed)

    def _token_response(self, user: User) -> AuthTokenResponse:
        role = UserRole(user.role)
        token = create_access_token(
            user_id=user.id,
            username=user.username,
            role=role,
            shop_number=user.shop_number,
            token_version=user.token_version,
            settings=self._settings,
        )
        profile = self._profile_response(user)
        return AuthTokenResponse(access_token=token, user=profile)

    @staticmethod
    def _profile_response(user: User) -> UserProfile:
        return UserProfile(
            user_id=str(user.id),
            username=user.username,
            role=UserRole(user.role),
            shop_number=str(user.shop_number) if user.shop_number is not None else None,
            nickname=user.nickname,
            avatar_url=user.avatar_url,
        )

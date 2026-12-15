"""User registration, login, and role validation service."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.schemas import AuthTokenResponse, LoginRequest, RegisterRequest

logger = get_logger(__name__)


class AuthConflictError(RuntimeError):
    """Raised on duplicate username or invalid merchant shop binding."""


class AuthService:
    """Manages BUYER and MERCHANT accounts with Argon2id + JWT."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def register(self, session: AsyncSession, req: RegisterRequest) -> AuthTokenResponse:
        """Create a buyer or merchant account and return a signed JWT.

        TODO(phase-1): Validate merchant shop_number requirement, hash password with Argon2,
            insert `t_user`, handle duplicate username -> AuthConflictError, and mint token.
        """
        logger.info("auth_register_skeleton", username=req.username, role=req.role.value)
        raise NotImplementedError("AuthService.register() will be implemented in Phase 1")

    async def login(self, session: AsyncSession, req: LoginRequest) -> AuthTokenResponse:
        """Verify credentials and issue a signed JWT access token.

        TODO(phase-1): Query `t_user`, verify Argon2 hash, raise AuthError on mismatch.
        """
        logger.info("auth_login_skeleton", username=req.username)
        raise NotImplementedError("AuthService.login() will be implemented in Phase 1")

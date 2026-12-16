"""Argon2 password hashing and JWT access token utilities."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from app.core.config import Settings, get_settings

_hasher = PasswordHasher()


class UserRole(StrEnum):
    BUYER = "BUYER"
    MERCHANT = "MERCHANT"
    ADMIN = "ADMIN"


class AuthError(RuntimeError):
    """Raised when credentials or JWT tokens are invalid."""


@dataclass(frozen=True, slots=True)
class TokenPayload:
    user_id: int
    username: str
    role: UserRole
    shop_number: int | None
    token_version: int = 0


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash."""
    try:
        return bool(_hasher.verify(password_hash, plain_password))
    except (VerifyMismatchError, InvalidHashError):
        return False


def create_access_token(
    *,
    user_id: int,
    username: str,
    role: UserRole,
    shop_number: int | None,
    token_version: int = 0,
    settings: Settings | None = None,
) -> str:
    """Mint a signed HS256 JWT access token."""
    cfg = settings or get_settings()
    now = datetime.now(tz=UTC)
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role.value,
        "shop_number": str(shop_number) if shop_number is not None else None,
        "tv": int(token_version),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=cfg.jwt_expire_minutes)).timestamp()),
    }
    return str(jwt.encode(payload, cfg.jwt_secret_key, algorithm=cfg.jwt_algorithm))


def decode_access_token(token: str, settings: Settings | None = None) -> TokenPayload:
    """Decode and validate a signed JWT access token."""
    cfg = settings or get_settings()
    try:
        data = jwt.decode(token, cfg.jwt_secret_key, algorithms=[cfg.jwt_algorithm])
        shop_raw = data.get("shop_number")
        return TokenPayload(
            user_id=int(data["sub"]),
            username=str(data["username"]),
            role=UserRole(str(data["role"])),
            shop_number=int(shop_raw) if shop_raw is not None else None,
            token_version=int(data.get("tv", 0)),
        )
    except (jwt.PyJWTError, KeyError, TypeError, ValueError) as exc:
        raise AuthError("invalid or expired access token") from exc

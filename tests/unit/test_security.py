"""Unit tests for Argon2id password hashing and JWT token lifecycle."""

import pytest

from app.core.config import Settings
from app.core.security import (
    AuthError,
    UserRole,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)


def test_argon2_password_hash_and_verify() -> None:
    hashed = hash_password("s3cr3t-pass!")
    assert hashed != "s3cr3t-pass!"
    assert verify_password("s3cr3t-pass!", hashed) is True
    assert verify_password("wrong-pass", hashed) is False


def test_jwt_roundtrip_preserves_role_and_shop_number() -> None:
    cfg = Settings(jwt_secret_key="unit-test-secret-key-with-at-least-32-bytes")
    token = create_access_token(
        user_id=1001,
        username="merchant_demo",
        role=UserRole.MERCHANT,
        shop_number=10001,
        settings=cfg,
    )
    claims = decode_access_token(token, settings=cfg)
    assert claims.user_id == 1001
    assert claims.username == "merchant_demo"
    assert claims.role is UserRole.MERCHANT
    assert claims.shop_number == 10001

    with pytest.raises(AuthError):
        decode_access_token(token + "tampered", settings=cfg)

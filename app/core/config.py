"""Typed application settings loaded from `.env` via pydantic-settings."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

ALLOWED_DATABASES = frozenset({"shop_db"})


class Settings(BaseSettings):
    """Runtime settings for Shop Hub with fail-closed database isolation."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_env: str = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8002

    # Cloud MySQL 8.4 LTS (strictly isolated to shop_db)
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "root"
    db_password: str = ""
    db_name: str = "shop_db"
    db_use_ssl: bool = False

    # Upstream coupon-hub via coupon-sdk
    coupon_base_url: str = "http://127.0.0.1:8001"
    # Browser-facing address for the coupon-center jump; falls back to coupon_base_url
    coupon_public_url: str | None = None
    coupon_timeout_seconds: float = 3.0
    coupon_max_retries: int = 2

    # Auth
    jwt_secret_key: str = "dev-only-insecure-secret-change-in-env-min-32-chars"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440

    # Snowflake & Order sweepers
    snowflake_datacenter_id: int = 2
    snowflake_worker_id: int = 1
    order_expire_minutes: int = 15
    timeout_sweep_interval_seconds: int = 30
    outbox_sweep_interval_seconds: int = 10
    outbox_max_retries: int = 8
    enable_background_sweepers: bool = True

    # Product image uploads (local static hosting, no external OSS)
    upload_dir: Path = Path("./data/uploads")
    max_image_size_mb: int = 5

    # Chat (Redis Pub/Sub is optional; in-process broker fallback when unset)
    redis_url: str | None = None
    chat_ws_ticket_ttl_seconds: int = 30
    chat_max_message_length: int = 1000

    @field_validator("db_name")
    @classmethod
    def validate_db_name(cls, value: str) -> str:
        if value not in ALLOWED_DATABASES:
            raise ValueError("shop-hub may only target the 'shop_db' database")
        return value

    @field_validator("coupon_public_url", mode="before")
    @classmethod
    def validate_coupon_public_url(cls, value: object) -> str | None:
        """Normalize the browser-facing URL and reject non-HTTP protocols."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("coupon_public_url must be a string")
        candidate = value.strip().rstrip("/")
        if not candidate:
            return None
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("coupon_public_url must be an http:// or https:// URL")
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in candidate):
            raise ValueError("coupon_public_url must not contain control characters")
        remainder = candidate.split("://", 1)[1]
        return f"{parsed.scheme.lower()}://{remainder}"

    @field_validator("redis_url", mode="before")
    @classmethod
    def validate_redis_url(cls, value: object) -> str | None:
        """Normalize the optional Redis URL and reject non-Redis schemes."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("redis_url must be a string")
        candidate = value.strip()
        if not candidate:
            return None
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in {"redis", "rediss"} or not parsed.netloc:
            raise ValueError("redis_url must use redis:// or rediss://")
        remainder = candidate.split("://", 1)[1]
        return f"{parsed.scheme.lower()}://{remainder}"

    @field_validator(
        "order_expire_minutes",
        "timeout_sweep_interval_seconds",
        "outbox_sweep_interval_seconds",
        "outbox_max_retries",
        "jwt_expire_minutes",
        "max_image_size_mb",
        "chat_ws_ticket_ttl_seconds",
        "chat_max_message_length",
    )
    @classmethod
    def validate_positive_int(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("configuration intervals and limits must be positive")
        return value

    @property
    def resolved_coupon_public_url(self) -> str:
        """Return the browser-facing coupon URL, defaulting to the internal base URL."""
        if self.coupon_public_url:
            return self.coupon_public_url
        return self.coupon_base_url.rstrip("/")

    def build_mysql_url(self, db_name: str | None = None) -> URL:
        """Build an asyncmy SQLAlchemy URL safely without password interpolation."""
        target_db = self.db_name if db_name is None else db_name
        if target_db not in ALLOWED_DATABASES:
            raise ValueError("shop-hub may only target the 'shop_db' database")
        return URL.create(
            drivername="mysql+asyncmy",
            username=self.db_user,
            password=self.db_password,
            host=self.db_host,
            port=self.db_port,
            database=target_db,
            query={"charset": "utf8mb4"},
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton settings instance."""
    return Settings()

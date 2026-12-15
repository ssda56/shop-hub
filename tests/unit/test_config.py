"""Guardrail unit tests for fail-closed DB isolation and zero-XSS web hygiene."""

from pathlib import Path

import coupon_sdk
import pytest

from app.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_settings_allow_only_shop_db() -> None:
    cfg = Settings(db_name="shop_db")
    assert cfg.build_mysql_url().database == "shop_db"

    for forbidden in ("coupon_db_0", "coupon_db_1", "rag_hub_dev", "rag_hub_prod"):
        with pytest.raises(ValueError, match="shop_db"):
            Settings(db_name=forbidden)
        with pytest.raises(ValueError, match="shop_db"):
            cfg.build_mysql_url(forbidden)


def test_upload_settings_validation(tmp_path: Path) -> None:
    cfg = Settings(upload_dir=tmp_path / "uploads", max_image_size_mb=5)
    assert cfg.upload_dir == tmp_path / "uploads"
    assert cfg.max_image_size_mb == 5
    with pytest.raises(ValueError, match="positive"):
        Settings(max_image_size_mb=0)


def test_coupon_sdk_is_importable_and_isolated() -> None:
    assert hasattr(coupon_sdk, "AsyncCouponClient")
    assert hasattr(coupon_sdk, "CouponConflictError")
    assert hasattr(coupon_sdk, "CouponUnavailableError")


def test_web_index_forbids_innerhtml() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html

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


def test_web_index_coupon_center_link_targets_center_path() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "function buildCouponCenterUrl" in html
    assert '"/center"' in html
    assert "return_url=" in html
    assert "user_id=" in html


def test_web_index_removes_demo_shortcuts_and_has_guest_portal() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "demo-buyer-btn" not in html
    assert "demo-merchant-btn" not in html
    assert "guest-browse-btn" in html
    assert "shophub.guest" in html

    assert 'id="auth-demo-quickfill"' in html
    assert "演示账号快捷填入（不含管理员）" in html
    assert "点选后自动填入账号密码，点击上方“登录”即可体验" in html
    assert 'id="login-submit-btn"' in html
    assert html.count('data-demo-username="') == 5
    for username, label in (
        ("buyer_demo", "买家演示"),
        ("merchant_demo", "旗舰店 #10001"),
        ("merchant_display", "显示店 #10002"),
        ("merchant_audio", "音频店 #10003"),
        ("merchant_power", "快充店 #10004"),
    ):
        assert f'data-demo-quickfill data-demo-username="{username}"' in html
        assert f'data-demo-label="{label}"' in html
    assert "admin_demo" not in html

    assert 'byId("auth-demo-quickfill").classList.toggle("hidden", !isLogin);' in html
    assert 'const DEMO_QUICKFILL_PASSWORD = "demo123456";' in html
    assert 'byId("login-username").value = username;' in html
    assert 'byId("login-password").value = DEMO_QUICKFILL_PASSWORD;' in html
    assert 'byId("login-submit-btn").focus();' in html
    assert 'showToast("已填入 " + label + "，点击「登录」即可体验", "info");' in html


def test_web_index_has_mobile_search_and_guards_guest_coupon_access() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "mobile-search-overlay" in html
    assert "shophub.searchHistory" in html
    assert "游客模式仅支持浏览，领券请先登录或注册" in html
    assert "请使用买家账号领券" in html


def test_web_index_has_product_detail_and_product_chat_hooks() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "view-product-detail" in html
    assert "mobile-detail-bar" in html
    assert "buyer-chat-product-wrap" in html


def test_coupon_public_url_validation_and_normalization() -> None:
    https = Settings(coupon_public_url="  https://coupon.thejobpolicy.dev/  ")
    assert https.coupon_public_url == "https://coupon.thejobpolicy.dev"
    assert https.resolved_coupon_public_url == "https://coupon.thejobpolicy.dev"

    http = Settings(coupon_public_url="http://127.0.0.1:8001/")
    assert http.resolved_coupon_public_url == "http://127.0.0.1:8001"

    for invalid in (
        "javascript:alert(1)",
        "ftp://coupon.example.com",
        "coupon.example.com",
        "https://",
    ):
        with pytest.raises(ValueError, match="http"):
            Settings(coupon_public_url=invalid)

    for blank in ("", "   "):
        assert Settings(coupon_public_url=blank).coupon_public_url is None


def test_resolved_coupon_public_url_falls_back_to_base_url() -> None:
    cfg = Settings(coupon_public_url=None, coupon_base_url="http://127.0.0.1:8001/")
    assert cfg.resolved_coupon_public_url == "http://127.0.0.1:8001"


def test_redis_and_chat_settings_validation() -> None:
    assert Settings(redis_url="").redis_url is None
    assert Settings(redis_url="   ").redis_url is None
    assert Settings(redis_url=" redis://127.0.0.1:6379/1 ").redis_url == "redis://127.0.0.1:6379/1"
    assert (
        Settings(redis_url="rediss://redis.example.com/1").redis_url
        == "rediss://redis.example.com/1"
    )
    for invalid in ("http://127.0.0.1:6379/1", "redis://", "redis:///1"):
        with pytest.raises(ValueError, match="redis"):
            Settings(redis_url=invalid)
    with pytest.raises(ValueError, match="positive"):
        Settings(chat_ws_ticket_ttl_seconds=0)
    with pytest.raises(ValueError, match="positive"):
        Settings(chat_max_message_length=0)


def test_web_index_has_order_fulfillment_and_merchant_shipping_hooks() -> None:
    html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for marker in (
        "merchant-orders-module",
        "merchant-order-filters",
        "merchant-order-list",
        "merchant-orders-refresh",
        "merchant-ship-form",
        "merchant-ship-carrier",
        "merchant-ship-tracking",
        "merchant-carrier-options",
        "image_url_snapshot",
        "shipping_snapshot",
        "h-12 w-12 object-contain rounded-lg bg-surface",
        "待付款",
        "待发货",
        "待收货",
        "已完成",
        "售后中",
        "已退款",
        "已取消",
        "已关闭",
        "未发货可取消",
        "确认收货",
        "物流公司：",
        "运单号：",
        "发货时间：",
        "顺丰速运",
        "中通快递",
        "京东物流",
        "/api/v1/merchant/orders",
        "/confirm-receipt",
        "/ship",
        "loadMerchantOrders",
    ):
        assert marker in html

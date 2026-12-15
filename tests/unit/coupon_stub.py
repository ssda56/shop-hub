"""httpx.MockTransport-backed coupon-hub simulator for offline order tests."""

import json
from typing import Any

import httpx
from coupon_sdk import AsyncCouponClient


async def _no_sleep(_delay: float) -> None:
    return None


class CouponStub:
    """Simulated coupon-hub over httpx.MockTransport, recording every request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_paths: set[str] = set()
        self.conflict_paths: set[str] = set()
        self.permanent_paths: set[str] = set()
        self.preview_coupons: list[dict[str, str]] = [
            {
                "coupon_id": "5001",
                "template_id": "9001",
                "shop_number": "10001",
                "discount_amount": "20.00",
                "payable_amount": "180.00",
            }
        ]

    def make_client(self) -> AsyncCouponClient:
        return AsyncCouponClient(
            base_url="http://coupon.test",
            transport=httpx.MockTransport(self._handle),
            sleep=_no_sleep,
        )

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]

    def bodies_for(self, path_suffix: str) -> list[dict[str, Any]]:
        return [body for path, body in self.calls if path.endswith(path_suffix)]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content.decode() or "{}")
        self.calls.append((path, body))
        if any(path.endswith(suffix) for suffix in self.fail_paths):
            return httpx.Response(503, json={"detail": "coupon service unavailable"})
        if any(path.endswith(suffix) for suffix in self.conflict_paths):
            return httpx.Response(409, json={"detail": "coupon conflict"})
        if any(path.endswith(suffix) for suffix in self.permanent_paths):
            return httpx.Response(400, json={"detail": "coupon request rejected"})
        if path.endswith("/preview"):
            best = self.preview_coupons[0] if self.preview_coupons else None
            return httpx.Response(
                200,
                json={
                    "available_coupons": self.preview_coupons,
                    "best_coupon_id": best["coupon_id"] if best else None,
                    "payable_amount": best["payable_amount"] if best else body["order_amount"],
                },
            )
        if path.endswith("/lock"):
            return httpx.Response(
                200,
                json={
                    "coupon_id": body["coupon_id"],
                    "order_id": body["order_id"],
                    "status": "LOCKED",
                },
            )
        if path.endswith("/redeem"):
            return httpx.Response(
                200,
                json={
                    "coupon_id": body["coupon_id"],
                    "order_id": body["order_id"],
                    "status": "USED",
                },
            )
        if path.endswith("/health"):
            return httpx.Response(200, json={"status": "ok", "service": "coupon-hub"})
        if path.endswith("/release"):
            return httpx.Response(
                200,
                json={
                    "coupon_id": body["coupon_id"],
                    "order_id": body["order_id"],
                    "status": "UNUSED",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

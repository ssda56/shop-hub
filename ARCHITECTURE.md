# ARCHITECTURE.md

## 1. Overview & Boundaries

`shop-hub` is a standalone FastAPI e-commerce transaction service (`127.0.0.1:8002`) designed to pair with `coupon-hub` (`127.0.0.1:8001`) via the independent `coupon-sdk` package:

- **Database**: Single database `shop_db` on Hong Kong Cloud MySQL 8.4 LTS (`InnoDB`, `utf8mb4_0900_ai_ci`, `UTC+08:00`) via SQLAlchemy 2.0 Async + `asyncmy` + Alembic migrations.
- **No Redis, No Extra Worker**: Uses MySQL `UNIQUE KEY uk_user_idem` for order idempotency and 2 in-process `asyncio` sweepers in FastAPI `lifespan` for order timeout closing (15 min) and Transactional Outbox retry dispatch.
- **Microservice Integration**: Calls `coupon-hub` exclusively via `AsyncCouponClient` (`preview`, `lock`, `redeem`, `release`).

## 2. Schema Summary (`shop_db` — 8 Tables)

| Table | Purpose | Key Invariants |
| :--- | :--- | :--- |
| `t_user` | Buyer & Merchant accounts | Argon2id password hash, `role` (`BUYER`/`MERCHANT`), merchant `shop_number` |
| `t_address` | Buyer shipping addresses | Scoped to `user_id`; snapshotted into `t_order.shipping_snapshot` at checkout |
| `t_product` | Merchant SKU catalog | Scoped to `shop_number`; optimistic-lock `stock >= :qty` deduction |
| `t_cart_item` | Buyer shopping cart | `uk_user_product(user_id, product_id)`; checkout grouped by `shop_number` |
| `t_order` | Order header & state machine | Snowflake `id`, `uk_user_idem(user_id, idempotency_key)`, `idx_status_expires` |
| `t_order_item` | Immutable order line items | Price & title frozen at order creation |
| `t_refund` | After-sales refund workflow | `order_id` unique; refunds `payable_amount` only (used coupon not returned) |
| `t_coupon_outbox` | Transactional Outbox table | `uk_order_action(order_id, action)`, `idx_status_next_retry`, `PENDING/DONE/DEAD` |

## 3. Order Lifecycle & TCC Outbox

- `CREATED -> PAID`: single transaction updates `t_order` + inserts `t_coupon_outbox(action='REDEEM')` -> eager `coupon_sdk.redeem()` -> sweeper retries on transient failure.
- `CREATED -> CANCELLED / TIMEOUT_CLOSED`: single transaction closes order + restores `t_product.stock` + inserts `t_coupon_outbox(action='RELEASE')` -> eager `coupon_sdk.release()` -> sweeper retries on transient failure.
- `PAID -> REFUND_REQUESTED -> REFUNDED` (or rejected back to `PAID`): merchant approves -> restores `t_product.stock`, refunds `payable_amount`.

## 4. Implementation Phases

- **Phase 1**: Implement `AuthService` (register/login/RBAC) and `tests/unit/test_auth.py`.
- **Phase 2**: Implement `CatalogService` (merchant products, buyer cart, addresses), `scripts/seed_demo_data.py`, and `tests/unit/test_catalog.py`.
- **Phase 3**: Implement `OrderService` (checkout preview + degradation, TCC lock + deadlock-free stock deduction + rollback, pay/cancel/refund + Transactional Outbox) and `BackgroundSweepers` (`sweep_expired_orders_once`, `dispatch_outbox_once`) with full `aiosqlite` + `MockTransport` tests.
- **Phase 4**: Build the 3-view zero-build UI (`web/index.html`), `/api/v1/ops/outbox` observability route, and run end-to-end verification against live `coupon-hub`.

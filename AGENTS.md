# AGENTS.md

Standing operating orders for AI coding assistants in `shop-hub`. Keep changes scoped, preserve unrelated work, and load supporting docs only as needed:

- [README.md](README.md): project overview, local setup with `coupon-hub`, and run commands.
- [ARCHITECTURE.md](ARCHITECTURE.md): 8-table `shop_db` schema, order state machine, TCC checkout + Transactional Outbox design, and phased roadmap.

## Before Editing

1. Run `git status --short` and preserve unrelated working-tree changes.
2. Read the owning module before editing; use targeted searches instead of dumping the repository.
3. Keep `shop-hub` strictly decoupled from `coupon-hub`: communicate ONLY through `coupon-sdk` (`AsyncCouponClient`). Never import from `../coupon-hub/app` and never query `coupon_db_0` / `coupon_db_1`.

## Local Environment Baseline

- **Host OS & Shell**: Windows with PowerShell 7 (`pwsh.exe`) as primary shell and Windows PowerShell 5.1 as fallback. Write verification commands as standalone lines without POSIX-only syntax (`export`, `rm -rf`, `cat <<'EOF'`).
- **Python & `uv`**: Target Python `3.12` (`requires-python = ">=3.12,<3.13"`). Always invoke tools via `uv run ...` rather than bare `python`, `py`, or `pip`. `coupon-sdk` is linked via `[tool.uv.sources]` editable path `../coupon-hub/sdk`.
- **Minimal Infrastructure Policy**: Zero Redis dependency in `shop-hub`, zero Docker, zero extra worker processes. Production uses `shop_db` on the existing Hong Kong Cloud MySQL 8.4 LTS (`UTC+08:00`) + `coupon-hub` over `http://127.0.0.1:8001`.
- **Git & Line Endings**: Enforce `LF` line endings via `.gitattributes`.

## Core Rules

- **Database isolation**: ONLY target `shop_db` (enforced by `ALLOWED_DATABASES` in `app/core/config.py`). Never read, alter, or drop `coupon_db_*`, `rag_hub_*`, or `qingdao_policy_*`.
- **Secrets & config hygiene**: never hardcode DB passwords or JWT secrets in tracked files, tests, or docs—load all config via `app/core/config.py` using split `DB_*` fields + `URL.create()`, and keep `.env.example` synchronized.
- **No bare `print()` in `app/`**: enforced by `ruff` rule `T20`; always use `structlog` (`app/core/logging.py`).
- **64-bit ID precision**: serialize all `BIGINT` / Snowflake IDs (`order_id`, `user_id`, `coupon_id`, `product_id`, `shop_number`, `refund_id`) as strings in JSON APIs and validate path/body IDs with `PositiveId` (`^[1-9][0-9]*$`) so browsers never lose precision past `Number.MAX_SAFE_INTEGER`.
- **Real-SQL offline tests**: write unit tests against an in-memory `aiosqlite` database (using real SQLAlchemy queries, constraints, and transactions) plus `httpx.MockTransport` for `AsyncCouponClient`, rather than mocking raw `session.execute()` strings that hide SQL syntax errors.

## Subsystem Constraints

- **Auth & RBAC (`app/core/security.py`, `app/services/auth_service.py`, `app/api/deps.py`)**: hash passwords with Argon2id (`argon2-cffi`), sign JWTs with `PyJWT`, enforce `BUYER` vs `MERCHANT` authorization, and always scope merchant product/refund mutations to `merchant.shop_number`.
- **Inventory & Deadlock Prevention (`app/services/order_service.py`)**: sort order items by `product_id ASC` before running optimistic-lock `UPDATE t_product SET stock = stock - :qty WHERE id = :pid AND shop_number = :shop AND status = 1 AND stock >= :qty`. Always store immutable price/title/address snapshots in `t_order` and `t_order_item`.
- **Order Idempotency**: enforce idempotent order creation via `UNIQUE KEY uk_user_idem(user_id, idempotency_key)` inside the order transaction—never rely on Redis.
- **TCC Coupon Flow & Graceful Degradation (`app/services/order_service.py`, `app/services/background_tasks.py`)**:
  - `preview_checkout`: degrade gracefully on `CouponUnavailableError` (`coupon_service_available=False`, never crash checkout).
  - `create_order`: call `coupon_sdk.lock()` before committing the local order; if local stock deduction/DB fails after lock, immediately call `coupon_sdk.release()`. If `CouponUnavailableError` occurs and `allow_coupon_degrade=True`, create the order at full price with `coupon_degraded=True`.
  - `pay_order` / `cancel_order` / `sweep_expired_orders_once`: update `t_order` (+ restore stock on cancel/timeout) and insert `t_coupon_outbox` (`REDEEM` or `RELEASE`) **in the exact same DB transaction**, then eagerly dispatch via `coupon_sdk` and let `dispatch_outbox_once` retry failures with exponential backoff until `DONE` or `DEAD`.
  - `request_refund` / `decide_refund`: refund `order.payable_amount` only; never attempt to return an already-redeemed (`USED`) coupon.
- **Background Sweepers (`app/services/background_tasks.py`)**: use cursor pagination (`AND id > :last_id ORDER BY id ASC LIMIT N`) so malformed rows never starve later batches, and cleanly cancel/await tasks on FastAPI `lifespan` shutdown.
- **Frontend (`web/index.html`)**: zero-build single-page HTML with Tailwind CDN only (no `npm`/bundler). Never use `innerHTML` with untrusted content (enforced by static test).

## Verification

Run the narrowest check covering your change, then the full gate before handoff (run separately on PowerShell 5.1; `&&` requires PowerShell 7):

- Environment sync: `uv sync`
- Lint & format: `uv run ruff check .` and `uv run ruff format --check .`
- Type check: `uv run mypy app`
- Unit tests (offline): `uv run pytest tests/unit -q`
- Full gate (PowerShell 7): `uv run ruff check . && uv run ruff format --check . && uv run mypy app && uv run pytest -q`

Report explicitly if a relevant check cannot run; never silently skip it.

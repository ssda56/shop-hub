# Shop Hub

完整商城版 FastAPI 电商交易系统，通过轻量异步 SDK（`coupon-sdk`）与独立微服务 [coupon-hub](../coupon-hub) 集成，演示：

1. **微服务边界与 Database per Service**：独享单库 `shop_db`（SQLAlchemy 2.0 + Alembic），零 Redis 强依赖，仅通过 `coupon-sdk` 与 `coupon-hub` 通信。
2. **交易强一致性**：商品按 `product_id ASC` 排序 + MySQL 乐观锁扣库存防死锁防超卖；`uk_user_idem` 实现事务级下单幂等；冻结商品价格与收货地址快照。
3. **跨服务 TCC + Transactional Outbox**：下单 `lock` 锁券（失败即时 `release` 回滚）、支付 `REDEEM` / 取消与超时关单 `RELEASE` 与订单更新同事务写入 `t_coupon_outbox`，后台协程指数退避补发。
4. **优雅降级与完整商城闭环**：`coupon-hub` 不可用时支持按原价降级下单；覆盖 JWT+Argon2 鉴权、买家/商家 RBAC、购物车、收货地址、售后退款与三视图零构建演示台。

## 快速开始

### 1. 安装依赖（自动关联本地 `../coupon-hub/sdk`）

```powershell
cd d:\new\shop-hub
uv sync
```

### 2. 配置环境变量并初始化 `shop_db`

复制 `.env.example` 为 `.env`，填入香港云 MySQL 8.4 连接信息（`DB_NAME=shop_db`）与 `COUPON_BASE_URL=http://127.0.0.1:8001`，然后执行：

```powershell
uv run python scripts/init_shop_db.py
uv run alembic upgrade head
```

### 3. 启动服务（与 `coupon-hub` 联调）

```powershell
# 启动 shop-hub（访问 http://127.0.0.1:8002 与 Swagger /docs）
uv run uvicorn app.main:app --reload --port 8002
```

## 校验命令

```powershell
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest tests/unit -q
```

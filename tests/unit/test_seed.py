"""Phase 2: idempotent demo seed script tests on real SQLite."""

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.security import UserRole
from app.schemas import LoginRequest
from app.services.auth_service import AuthService
from scripts.seed_demo_data import (
    DEMO_ADMIN_USERNAME,
    DEMO_BUYER_USERNAME,
    DEMO_MERCHANT_USERNAME,
    DEMO_PASSWORD,
    seed_demo_data,
)


async def test_seed_demo_data_is_idempotent(
    sqlite_engine: AsyncEngine, test_settings: Settings
) -> None:
    db = DatabaseManager(test_settings, engine=sqlite_engine)
    first = await seed_demo_data(db)
    second = await seed_demo_data(db)
    assert first == second
    assert second["users"] == 3
    assert second["addresses"] == 1
    assert 6 <= second["products"] <= 8
    assert second["admin_user_id"] > 0

    auth = AuthService(test_settings)
    async with db.sessionmaker() as session:
        buyer = await auth.login(
            session, LoginRequest(username=DEMO_BUYER_USERNAME, password=DEMO_PASSWORD)
        )
        merchant = await auth.login(
            session, LoginRequest(username=DEMO_MERCHANT_USERNAME, password=DEMO_PASSWORD)
        )
        admin = await auth.login(
            session, LoginRequest(username=DEMO_ADMIN_USERNAME, password=DEMO_PASSWORD)
        )
    assert buyer.user.role is UserRole.BUYER
    assert merchant.user.role is UserRole.MERCHANT
    assert merchant.user.shop_number == "10001"
    assert admin.user.role is UserRole.ADMIN
    assert admin.user.shop_number is None
    assert int(admin.user.user_id) == second["admin_user_id"]
    await db.close()

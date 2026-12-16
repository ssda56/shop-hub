"""FastAPI application entrypoint and lifespan manager for Shop Hub."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from coupon_sdk import AsyncCouponClient
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as api_router
from app.core.config import get_settings
from app.core.database import DatabaseManager
from app.core.logging import configure_logging, get_logger
from app.core.snowflake import SnowflakeGenerator
from app.services.ai_assistant_service import AiAssistantService
from app.services.auth_service import AuthService
from app.services.background_tasks import BackgroundSweepers
from app.services.catalog_service import CatalogService
from app.services.chat_broker import ChatBroker
from app.services.chat_service import ChatService
from app.services.order_service import OrderService
from app.services.profile_service import ProfileService
from app.services.review_service import ReviewService

logger = get_logger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage DB pool, shared AsyncCouponClient, and in-process background sweepers."""
    configure_logging()
    settings = get_settings()

    db = DatabaseManager(settings)
    coupon_client = AsyncCouponClient(
        base_url=settings.coupon_base_url,
        timeout=settings.coupon_timeout_seconds,
        max_retries=settings.coupon_max_retries,
    )
    id_gen = SnowflakeGenerator(
        datacenter_id=settings.snowflake_datacenter_id,
        worker_id=settings.snowflake_worker_id,
    )
    sweepers = BackgroundSweepers(db, coupon_client, settings)
    chat_broker = ChatBroker(settings)

    app.state.settings = settings
    app.state.db = db
    app.state.coupon_client = coupon_client
    app.state.auth_service = AuthService(settings)
    app.state.catalog_service = CatalogService()
    app.state.review_service = ReviewService()
    app.state.order_service = OrderService(coupon_client, id_gen, settings)
    app.state.profile_service = ProfileService(settings, coupon_client)
    app.state.ai_assistant_service = AiAssistantService(
        settings=settings,
        profile_service=app.state.profile_service,
        session_factory=db.sessionmaker,
    )
    app.state.sweepers = sweepers
    app.state.chat_broker = chat_broker
    app.state.chat_service = ChatService(chat_broker, settings)

    await sweepers.start()
    await chat_broker.start()
    logger.info(
        "shop_hub_started",
        env=settings.app_env,
        coupon_base_url=settings.coupon_base_url,
    )
    yield

    await chat_broker.close()
    await sweepers.stop()
    await app.state.ai_assistant_service.aclose()
    await coupon_client.aclose()
    await db.close()
    logger.info("shop_hub_stopped")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Shop Hub",
        version="0.1.0",
        description=(
            "FastAPI E-Commerce Backend with TCC Coupon Integration (coupon-sdk) "
            "and Transactional Outbox"
        ),
        lifespan=lifespan,
    )
    app.include_router(api_router)

    settings = get_settings()
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    (settings.upload_dir / "products").mkdir(parents=True, exist_ok=True)
    (settings.upload_dir / "avatars").mkdir(parents=True, exist_ok=True)
    app.mount("/uploads", StaticFiles(directory=settings.upload_dir), name="uploads")

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def dashboard_index() -> FileResponse:
            return FileResponse(
                WEB_DIR / "index.html",
                headers={"Cache-Control": "no-cache"},
            )

    return app


app = create_app()

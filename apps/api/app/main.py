from .api.workspace_codes import router as workspace_codes_router
from .api.invitations import router as invitations_router
from apps.avatars import AvatarFetcher
from apps.credential_health import CredentialObserver
from apps.metrics import MetricRecorder, FrontendReportLimiter
from apps.api_metrics import ApiMetricsMiddleware
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.delivery_queue import RedisDeliveryQueue
from apps.telemetry import Telemetry
from apps.bot.telegram_api import TelegramApi
from apps.worker.media import MediaCache

from .api.credentials import router as credentials_router
from .api.avatars import router as avatars_router
from .api.platform_resources import router as platform_resources_router
from .api.metrics import router as metrics_router
from .api.overview import router as overview_router
from .api.credential_health import router as credential_health_router
from .api.channel_alerts import router as channel_alerts_router
from .api.x_usage import router as x_usage_router
from .api.privacy import router as privacy_router
from .api.platform_access import router as platform_access_router
from .api.test_deliveries import router as test_deliveries_router
from .api.admin import router as admin_router
from .api.management import router as management_router
from .api.auth import router as auth_router
from .api.deliveries import router as deliveries_router
from .api.resources import router as resources_router
from .api.workspaces import router as workspaces_router
from .config import Settings, get_settings
from .credentials import workspace_x_credentials_configured
from .db import Database, get_db


def create_app(settings: Settings | None = None, *, database: Database | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    database = database or Database(resolved_settings.database_url)
    metrics = MetricRecorder(database.session_factory)
    avatar_fetcher = AvatarFetcher(resolved_settings.telegram_bot_token, credential_observer=CredentialObserver(database.session_factory, "telegram", resolved_settings.telegram_bot_token) if resolved_settings.telegram_bot_token else None)
    delivery_queue = RedisDeliveryQueue(
        resolved_settings.redis_url, stream_name=resolved_settings.delivery_queue_stream
    )

    telemetry = Telemetry(resolved_settings.redis_url, stream_name=resolved_settings.delivery_queue_stream, group_name=resolved_settings.delivery_worker_group)

    def close_resources() -> None:
        avatar_fetcher.close()
        metrics.close()
        telemetry.close()
        delivery_queue.close()
        database.dispose()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            close_resources()

    app = FastAPI(title=resolved_settings.app_name, version="0.6.0", lifespan=lifespan)
    app.state.close_resources = close_resources
    app.state.avatar_fetcher = avatar_fetcher
    app.state.metrics = metrics
    app.state.frontend_report_limiter = FrontendReportLimiter()
    app.state.x_usage_api = None
    app.state.telemetry = telemetry
    app.state.settings = resolved_settings
    app.state.database = database
    app.state.delivery_enqueuer = DeliveryTaskEnqueuer(database.session_factory, delivery_queue)
    app.state.test_delivery_api = (
        TelegramApi(resolved_settings.telegram_bot_token, credential_observer=CredentialObserver(database.session_factory, "telegram", resolved_settings.telegram_bot_token), timeout_seconds=resolved_settings.delivery_worker_telegram_timeout_seconds)
        if resolved_settings.telegram_bot_token else None
    )
    app.state.test_media_cache = MediaCache(
        resolved_settings.media_cache_dir, ttl_seconds=resolved_settings.media_cache_ttl_seconds,
        max_bytes=resolved_settings.media_cache_max_bytes, download_timeout_seconds=resolved_settings.media_download_timeout_seconds,
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(ApiMetricsMiddleware, recorder=metrics)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "PUT", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Accept", "Content-Type"],
    )
    app.include_router(credentials_router)
    app.include_router(avatars_router)
    app.include_router(platform_resources_router)
    app.include_router(metrics_router)
    app.include_router(overview_router)
    app.include_router(credential_health_router)
    app.include_router(channel_alerts_router)
    app.include_router(admin_router)
    app.include_router(x_usage_router)
    app.include_router(management_router)
    app.include_router(auth_router)
    app.include_router(privacy_router)
    app.include_router(platform_access_router)
    app.include_router(invitations_router)
    app.include_router(workspace_codes_router)
    app.include_router(workspaces_router)
    app.include_router(resources_router)
    app.include_router(deliveries_router)
    app.include_router(test_deliveries_router)

    @app.exception_handler(RequestValidationError)
    async def sanitized_validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content={"detail": "请求格式无效"})

    @app.get("/health/live", tags=["health"])
    def live() -> dict[str, str]:
        return {"status": "alive", "service": "api"}

    @app.get("/health/ready", tags=["health"])
    def ready(request: Request) -> dict[str, object]:
        try:
            request.app.state.database.check_connection()
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"status": "not_ready", "service": "api", "checks": {"database": "unavailable"}},
            ) from exc
        return {"status": "ready", "service": "api", "checks": {"database": "ready"}}

    @app.get("/api/v1/system/status", tags=["system"])
    def system_status(request: Request, db: Session = Depends(get_db)) -> dict[str, object]:
        settings = request.app.state.settings
        x_credentials_required = settings.x_collector_provider == "x_api"
        x_ready = (not x_credentials_required) or workspace_x_credentials_configured(
            db, settings.credential_encryption_key
        )
        return {
            "service": "api",
            "status": "available",
            "mode": "authenticated_dashboard",
            "external_delivery": "available" if settings.telegram_bot_token and x_ready else "configuration_pending",
            "x_collector_provider": settings.x_collector_provider,
            "x_credentials_required": x_credentials_required,
        }

    return app


app = create_app()

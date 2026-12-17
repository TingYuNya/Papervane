from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from apps.credential_health import CredentialObserver
from apps.platform_policy import XRequestBudget
from apps.x_api import XApi
from apps.x_usage_service import XUsageService
from ..auth.origin import require_allowed_origin
from ..auth.session import get_current_session

router = APIRouter(prefix="/api/v1/admin/x-usage", tags=["platform administration"])


def service(request):
    settings = request.app.state.settings
    factory = request.app.state.database.session_factory
    def api_factory():
        if request.app.state.x_usage_api is not None:
            return request.app.state.x_usage_api
        return XApi(settings.x_api_bearer_token, credential_observer=CredentialObserver(factory, "x", settings.x_api_bearer_token), timeout_seconds=min(settings.x_api_timeout_seconds, 30),
                    observer=request.app.state.telemetry.observe, budget=XRequestBudget(factory))
    return XUsageService(factory, settings, api_factory)


def run(request, response, refresh=False):
    response.headers["Cache-Control"] = "no-store"
    try:
        usage = service(request)
        authenticate = lambda db: get_current_session(request, db).user
        return usage.refresh(authenticate) if refresh else usage.snapshot(authenticate)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "官方用量缓存暂不可用，请稍后重试") from exc


@router.get("")
def get_usage(request: Request, response: Response):
    return run(request, response)


@router.post("/refresh", dependencies=[Depends(require_allowed_origin)])
def refresh_usage(request: Request, response: Response):
    return run(request, response, True)

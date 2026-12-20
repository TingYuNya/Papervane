from fastapi.responses import RedirectResponse
from ..auth.telegram_oidc import COOKIE_NAME, CALLBACK_PATH, TTL, TelegramLoginError, start_login, finish_login

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.origin import local_demo_request, require_allowed_origin
from ..auth.service import DemoIdentityError, add_audit_log, ensure_personal_workspace, is_formal_user, upsert_telegram_user
from ..auth.session import SessionContext, create_web_session, get_current_session, workspace_scope
from ..auth.telegram import TelegramInitDataError, TelegramMiniAppUser, validate_telegram_init_data
from ..config import Settings
from ..db import TelegramUser, Workspace, WorkspaceMember, WorkspaceRole, get_db
from .schemas import AuthMeResponse, LoginResponse, MiniAppLoginRequest, UserResponse, WorkspaceResponse

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def workspace_responses(db: Session, user_id: str) -> list[WorkspaceResponse]:
    user = db.get(TelegramUser, user_id)
    if user is None:
        return []
    if user.is_platform_admin and user.telegram_id > 0:
        return [WorkspaceResponse(id=workspace.id, name=workspace.name, timezone=workspace.timezone,
                                  role=WorkspaceRole.owner)
                for workspace in db.scalars(select(Workspace).where(workspace_scope(user))
                                            .order_by(Workspace.created_at, Workspace.id))]
    rows = db.execute(
        select(Workspace, WorkspaceMember.role)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(WorkspaceMember.user_id == user_id, workspace_scope(user))
        .order_by(Workspace.created_at, Workspace.id)
    ).all()
    return [WorkspaceResponse(id=workspace.id, name=workspace.name, timezone=workspace.timezone, role=role) for workspace, role in rows]


def auth_response(db: Session, user: TelegramUser, *, workspace_id: str | None = None) -> AuthMeResponse:
    workspaces = workspace_responses(db, user.id)
    account_role = ("owner" if user.is_platform_admin else "admin" if any(
        workspace.role in {WorkspaceRole.owner, WorkspaceRole.admin} for workspace in workspaces
    ) else "member" if workspaces else "pending")
    user_response = UserResponse(
        id=user.id,
        telegram_id=user.telegram_id,
        first_name=user.first_name,
        last_name=user.last_name,
        username=user.username,
        photo_url=user.photo_url,
        is_platform_admin=user.is_platform_admin,
        is_platform_owner=user.is_platform_admin,
        account_role=account_role,
    )
    current_workspace = next((item for item in workspaces if item.id == workspace_id), workspaces[0] if workspaces else None)
    return AuthMeResponse(user=user_response, workspaces=workspaces, current_workspace=current_workspace)


def set_session_cookie(response: Response, raw_token: str, settings: Settings) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite=settings.session_cookie_samesite,
        path="/",
    )


def complete_login(
    *,
    request: Request,
    response: Response,
    db: Session,
    telegram_user: TelegramMiniAppUser,
    audit_action: str,
    is_demo: bool = False,
) -> LoginResponse:
    settings: Settings = request.app.state.settings
    try:
        user = upsert_telegram_user(db, telegram_user, is_demo=is_demo)
    except DemoIdentityError as exc:
        raise HTTPException(403, str(exc)) from exc
    if is_demo and user.is_platform_admin:
        db.rollback()
        raise HTTPException(403, "演示账号不能作为平台管理员使用")
    workspace = ensure_personal_workspace(db, user) if is_demo else None
    _, raw_token = create_web_session(db, user, settings, is_demo=is_demo)
    add_audit_log(
        db,
        action=audit_action,
        actor_user_id=user.id,
        workspace_id=workspace.id if workspace else None,
        target_type="web_session",
    )
    db.commit()
    set_session_cookie(response, raw_token, settings)
    request.scope["metric_login_outcome"] = "success"
    return LoginResponse(**auth_response(db, user).model_dump())


@router.post("/telegram/mini-app", response_model=LoginResponse, dependencies=[Depends(require_allowed_origin)])
def telegram_mini_app_login(
    payload: MiniAppLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> LoginResponse:
    settings: Settings = request.app.state.settings
    if not payload.init_data or len(payload.init_data) > 16384:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Telegram 登录数据格式错误")
    if not settings.telegram_bot_token:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Telegram 登录尚未配置")
    try:
        validated = validate_telegram_init_data(
            payload.init_data,
            settings.telegram_bot_token,
            max_age_seconds=settings.telegram_init_data_max_age_seconds,
        )
    except TelegramInitDataError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    return complete_login(
        request=request,
        response=response,
        db=db,
        telegram_user=validated.user,
        audit_action="auth.telegram_mini_app.login",
    )


@router.post("/demo", response_model=LoginResponse, dependencies=[Depends(require_allowed_origin)])
def demo_login(request: Request, response: Response, db: Session = Depends(get_db)) -> LoginResponse:
    settings: Settings = request.app.state.settings
    if not local_demo_request(request):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    demo_user = TelegramMiniAppUser(
        id=settings.demo_telegram_user_id,
        first_name=settings.demo_user_first_name,
        username=settings.demo_user_username,
    )
    return complete_login(
        request=request,
        response=response,
        db=db,
        telegram_user=demo_user,
        audit_action="auth.demo.login",
        is_demo=True,
    )


@router.get("/me", response_model=AuthMeResponse)
def me(context: SessionContext = Depends(get_current_session), db: Session = Depends(get_db)) -> AuthMeResponse:
    return auth_response(db, context.user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_allowed_origin)])
def logout(
    request: Request,
    response: Response,
    context: SessionContext = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> Response:
    from ..db.models import utc_now

    settings: Settings = request.app.state.settings
    context.session.revoked_at = utc_now()
    add_audit_log(db, action="auth.logout", actor_user_id=context.user.id, target_type="web_session", target_id=context.session.id)
    db.commit()
    response.delete_cookie(
        settings.session_cookie_name,
        path="/",
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite=settings.session_cookie_samesite,
    )
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/methods")
def login_methods(request: Request, response: Response) -> dict[str, bool]:
    response.headers["Cache-Control"] = "no-store"
    return {"telegram_browser": request.app.state.settings.telegram_login_available}


@router.post("/telegram/browser/start", dependencies=[Depends(require_allowed_origin)])
def telegram_browser_start(request: Request, response: Response) -> dict[str, str]:
    settings = request.app.state.settings
    if not settings.telegram_login_available:
        raise HTTPException(status_code=503, detail="浏览器 Telegram 登录尚未配置，请从 Mini App 打开")
    authorization_url, cookie = start_login(settings)
    response.set_cookie(COOKIE_NAME, cookie, max_age=TTL, secure=True, httponly=True, samesite="lax", path=CALLBACK_PATH)
    response.headers["Cache-Control"] = "no-store"
    return {"authorization_url": authorization_url}


@router.get("/telegram/browser/callback")
def telegram_browser_callback(request: Request, db: Session = Depends(get_db)) -> Response:
    request.scope["metric_login_outcome"] = "rejected"
    params = request.query_params
    # Uvicorn logs scope query_string after response; authorization codes must not be logged.
    request.scope["query_string"] = b""
    settings = request.app.state.settings
    response = RedirectResponse(url="/?telegram_login=failed", status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.delete_cookie(COOKIE_NAME, path=CALLBACK_PATH, secure=True, httponly=True, samesite="lax")
    if not settings.telegram_login_available:
        request.scope["metric_login_outcome"] = "unavailable"
        return response
    if any(len(params.getlist(key)) != 1 for key in ("state", "code")) or "error" in params:
        return response
    try:
        user = finish_login(settings, cookie=request.cookies.get(COOKIE_NAME, ""),
                            state=params["state"], code=params["code"])
    except TelegramLoginError:
        return response
    existing = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == user.id))
    if existing is not None:
        if not is_formal_user(db, existing):
            return response
        user.language_code = existing.language_code
    complete_login(request=request, response=response, db=db, telegram_user=user, audit_action="auth.telegram_browser.login")
    request.scope["metric_login_outcome"] = "success"
    response.headers["location"] = "/"
    return response

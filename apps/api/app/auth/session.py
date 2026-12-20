import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import Session, aliased

from ..config import Settings
from ..db import ForwardKey, TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole, get_db
from ..db.models import active_admin_grant
from .origin import local_demo_request
from .service import DEMO_ID_LIMIT, demo_history, formal_workspace


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def cap_admin_expiry(db: Session, user: TelegramUser, expiry: datetime) -> datetime:
    if user.native_platform_admin or user.telegram_id <= 0:
        return expiry
    bound = db.scalar(select(ForwardKey.expires_at).where(active_admin_grant(user.id, utc_now())))
    return min(expiry, normalized_utc(bound)) if bound else expiry


def current_authority(db: Session, user: TelegramUser, issued_at: datetime | None = None) -> str | None:
    """Identify the active grant. A later grant cannot revive earlier approvals."""
    if user.telegram_id <= 0:
        return None
    if user.native_platform_admin:
        return "native"
    query = select(ForwardKey.id).where(active_admin_grant(user.id, utc_now()))
    if issued_at is not None:
        query = query.where(ForwardKey.redeemed_at <= normalized_utc(issued_at))
    return db.scalar(query)


def create_web_session(db: Session, user: TelegramUser, settings: Settings, *, is_demo: bool = False) -> tuple[WebSession, str]:
    raw_token = secrets.token_urlsafe(48)
    session = WebSession(
        user_id=user.id,
        is_demo=is_demo,
        token_hash=hash_session_token(raw_token),
        expires_at=cap_admin_expiry(db, user, utc_now() + timedelta(seconds=settings.session_ttl_seconds)),
    )
    db.add(session)
    db.flush()
    return session, raw_token


def normalized_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@dataclass(frozen=True)
class SessionContext:
    session: WebSession
    user: TelegramUser


def get_current_session(
    request: Request,
    db: Session = Depends(get_db),
) -> SessionContext:
    settings: Settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")

    row = db.execute(
        select(WebSession, TelegramUser)
        .join(TelegramUser, TelegramUser.id == WebSession.user_id)
        .where(WebSession.token_hash == hash_session_token(token),
               or_(WebSession.is_demo.is_(True), ~demo_history(TelegramUser.id)))
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")
    web_session, user = row
    if (
        web_session.revoked_at is not None
        or normalized_utc(web_session.expires_at) <= utc_now()
        or (web_session.is_demo and (
            not local_demo_request(request)
            or user.is_platform_admin
            or not 0 < settings.demo_telegram_user_id < DEMO_ID_LIMIT
            or user.telegram_id != -settings.demo_telegram_user_id
        ))
        or (not web_session.is_demo and user.telegram_id <= 0)
        or (not user.native_platform_admin and user.is_platform_admin
            and not current_authority(db, user, web_session.created_at))
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")
    return SessionContext(session=web_session, user=user)


def get_current_user(context: SessionContext = Depends(get_current_session)) -> TelegramUser:
    return context.user


def require_formal_account(request: Request, db: Session) -> TelegramUser:
    context = get_current_session(request, db)
    if context.session.is_demo:
        raise HTTPException(403, "演示账号只能体验自己的空间，请使用 Telegram 登录后管理或使用邀请码和开通码")
    return context.user


def workspace_scope(user: TelegramUser):
    if user.telegram_id > 0:
        return formal_workspace()
    # Historical invites or grants must never make a demo a member of a
    # shared workspace, even if its pre-existing membership says "owner".
    other = aliased(WorkspaceMember)
    return and_(
        -DEMO_ID_LIMIT < user.telegram_id < 0,
        Workspace.personal_owner_user_id == user.id,
        WorkspaceMember.role == WorkspaceRole.owner,
        ~exists().where(other.workspace_id == Workspace.id, other.user_id != user.id).correlate(Workspace),
    )


@dataclass(frozen=True)
class WorkspaceAccess:
    user: TelegramUser
    membership: WorkspaceMember


def require_workspace_member(
    workspace_id: str,
    user: TelegramUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WorkspaceAccess:
    if user.is_platform_admin and user.telegram_id > 0:
        if db.scalar(select(Workspace.id).where(Workspace.id == workspace_id, formal_workspace())) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工作空间不存在")
        return WorkspaceAccess(user=user, membership=WorkspaceMember(
            workspace_id=workspace_id, user_id=user.id, role=WorkspaceRole.owner))
    membership = db.scalar(
        select(WorkspaceMember).join(Workspace, Workspace.id == WorkspaceMember.workspace_id).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user.id,
            workspace_scope(user),
        )
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工作空间不存在")
    return WorkspaceAccess(user=user, membership=membership)

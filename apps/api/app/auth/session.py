import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole, get_db


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_web_session(db: Session, user: TelegramUser, settings: Settings, *, is_demo: bool = False) -> tuple[WebSession, str]:
    raw_token = secrets.token_urlsafe(48)
    session = WebSession(
        user_id=user.id,
        is_demo=is_demo,
        token_hash=hash_session_token(raw_token),
        expires_at=utc_now() + timedelta(seconds=settings.session_ttl_seconds),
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
        .where(WebSession.token_hash == hash_session_token(token))
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")
    web_session, user = row
    if (
        web_session.revoked_at is not None
        or normalized_utc(web_session.expires_at) <= utc_now()
        or (web_session.is_demo and not settings.demo_auth_available)
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")
    return SessionContext(session=web_session, user=user)


def get_current_user(context: SessionContext = Depends(get_current_session)) -> TelegramUser:
    return context.user


@dataclass(frozen=True)
class WorkspaceAccess:
    user: TelegramUser
    membership: WorkspaceMember


def require_workspace_member(
    workspace_id: str,
    user: TelegramUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WorkspaceAccess:
    if user.is_platform_admin:
        if db.get(Workspace, workspace_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工作空间不存在")
        return WorkspaceAccess(user=user, membership=WorkspaceMember(
            workspace_id=workspace_id, user_id=user.id, role=WorkspaceRole.owner))
    membership = db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user.id,
        )
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工作空间不存在")
    return WorkspaceAccess(user=user, membership=membership)

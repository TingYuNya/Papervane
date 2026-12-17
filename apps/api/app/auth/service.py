from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import AuditLog, TelegramUser, Workspace, WorkspaceMember, WorkspaceRole
from .telegram import TelegramMiniAppUser


def personal_workspace_name(user: TelegramUser) -> str:
    display_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()
    return f"{display_name or user.username or 'Telegram 用户'}的工作空间"[:120]


def upsert_telegram_user(db: Session, payload: TelegramMiniAppUser) -> TelegramUser:
    user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == payload.id))
    if user is None:
        user = TelegramUser(telegram_id=payload.id, first_name=payload.first_name)
        db.add(user)

    user.first_name = payload.first_name
    user.last_name = payload.last_name
    user.username = payload.username
    user.language_code = payload.language_code
    user.photo_url = payload.photo_url
    db.flush()
    return user


def ensure_personal_workspace(db: Session, user: TelegramUser) -> Workspace:
    workspace = db.scalar(select(Workspace).where(Workspace.personal_owner_user_id == user.id))
    if workspace is not None:
        return workspace

    workspace = Workspace(name=personal_workspace_name(user), personal_owner_user_id=user.id)
    db.add(workspace)
    db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=WorkspaceRole.owner))
    db.flush()
    return workspace


def add_audit_log(
    db: Session,
    *,
    action: str,
    actor_user_id: str | None,
    workspace_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
) -> None:
    db.add(
        AuditLog(
            action=action,
            actor_user_id=actor_user_id,
            workspace_id=workspace_id,
            target_type=target_type,
            target_id=target_id,
        )
    )

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.dialects.postgresql import insert as insert_pg
from sqlalchemy.dialects.sqlite import insert as insert_sqlite
from sqlalchemy.orm import Session, aliased

from ..db import AuditLog, TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole
from ..db.models import utc_now
from .telegram import TelegramMiniAppUser


# Migration 0023 reserves the lower half of signed negative IDs for quarantine.
DEMO_ID_LIMIT = 2**62


class DemoIdentityError(ValueError):
    pass


def demo_history(user_id):
    # Session cleanup and old branches may leave only one source of evidence.
    return exists().where(
        WebSession.user_id == user_id, WebSession.is_demo.is_(True),
    ).correlate_except(WebSession) | exists().where(
        AuditLog.actor_user_id == user_id, AuditLog.action == "auth.demo.login",
    ).correlate_except(AuditLog)


def is_formal_user(db: Session, user: TelegramUser | None) -> bool:
    return user is not None and user.telegram_id > 0 and not db.scalar(select(demo_history(user.id)))


def formal_workspace():
    # Ownership transfers clear personal_owner_user_id. Check the actual
    # owner membership too, including mixed data restored before migration.
    owner = aliased(WorkspaceMember)
    demo = or_(TelegramUser.telegram_id <= 0, demo_history(TelegramUser.id))
    return and_(
        ~exists().where(TelegramUser.id == Workspace.personal_owner_user_id, demo).correlate(Workspace),
        ~exists().where(
            owner.workspace_id == Workspace.id, owner.role == WorkspaceRole.owner,
            owner.user_id == TelegramUser.id, demo,
        ).correlate(Workspace),
    )


def personal_workspace_name(user: TelegramUser) -> str:
    display_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()
    return f"{display_name or user.username or 'Telegram 用户'}的工作空间"[:120]


def upsert_telegram_user(db: Session, payload: TelegramMiniAppUser, *, is_demo: bool = False) -> TelegramUser:
    # Telegram users have positive IDs. Do not let a demo overwrite a real
    # account or let a real login inherit a demo workspace and permissions.
    if is_demo and payload.id >= DEMO_ID_LIMIT:
        raise DemoIdentityError("演示用户编号超出范围，请检查演示配置")
    # Also fail closed on a restored database that has not run migration 0023.
    if not is_demo and db.scalar(select(TelegramUser.id).where(
        TelegramUser.telegram_id == payload.id, demo_history(TelegramUser.id),
    )):
        raise DemoIdentityError("该账号有旧演示记录，请联系管理员完成身份隔离迁移后再登录")
    telegram_id = -payload.id if is_demo else payload.id
    fields = {
        "first_name": payload.first_name,
        "last_name": payload.last_name,
        "username": payload.username,
        "language_code": payload.language_code,
        "photo_url": payload.photo_url,
    }
    # A bot update and a sign-in can be the same account's first contact.
    # One atomic upsert keeps the UUID and never changes authorization fields.
    insert = insert_sqlite if db.get_bind().dialect.name == "sqlite" else insert_pg
    statement = insert(TelegramUser).values(telegram_id=telegram_id, **fields)
    statement = statement.on_conflict_do_update(
        index_elements=[TelegramUser.telegram_id], set_={**fields, "updated_at": utc_now()}
    ).returning(TelegramUser)
    return db.scalars(statement, execution_options={"populate_existing": True}).one()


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

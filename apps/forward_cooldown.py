"""One durable send slot per account across channels, processes and restarts."""
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db import (
    DeliveryTask, DeliveryTaskStatus, ForwardCooldown, Subscription, SubscriptionStatus,
    TelegramChannel, TelegramUser, TestDelivery, Workspace,
)

INTERVAL = timedelta(minutes=5)


def _subject(user_id: str | None, workspace_id: str) -> str:
    return "user:" + user_id if user_id else "workspace:" + workspace_id


def _admin(db: Session, user_id: str | None) -> bool:
    return bool(user_id and db.scalar(
        select(TelegramUser.is_platform_admin).where(TelegramUser.id == user_id, TelegramUser.telegram_id > 0)
    ))


def _reserve(db: Session, subject: str, token: str, now: datetime, *, refresh: bool = False) -> datetime | None:
    """The caller commits the claim and reservation together, before network I/O."""
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    values = dict(reserved_by=token, next_allowed_at=now + INTERVAL)
    available = ForwardCooldown.next_allowed_at <= now
    if refresh:
        available = or_(available, ForwardCooldown.reserved_by == token)
    claimed = db.scalar(insert(ForwardCooldown).values(subject=subject, **values).on_conflict_do_update(
        index_elements=[ForwardCooldown.subject], set_=values, where=available,
    ).returning(ForwardCooldown.subject))
    if claimed:
        return None
    current = db.scalar(select(ForwardCooldown.next_allowed_at).where(ForwardCooldown.subject == subject))
    return normalized_utc(current) if current else now + timedelta(seconds=2)


def _earlier(db: Session, task: DeliveryTask, user_id: str | None, now: datetime) -> bool:
    # Do not let a delayed network retry block newer content. Cooldown deferrals
    # keep their original position, including when Redis returns out of order.
    owner = func.coalesce(Subscription.created_by_user_id, Workspace.personal_owner_user_id)
    same = owner == user_id if user_id else and_(owner.is_(None), Workspace.id == task.workspace_id)
    return db.scalar(
        select(DeliveryTask.id).join(Subscription, Subscription.id == DeliveryTask.subscription_id)
        .join(Workspace, Workspace.id == DeliveryTask.workspace_id)
        .join(TelegramChannel, TelegramChannel.id == DeliveryTask.channel_id)
        .where(
            same, Subscription.status == SubscriptionStatus.active,
            or_(TelegramChannel.publish_retry_at.is_(None), TelegramChannel.publish_retry_at <= now),
            DeliveryTask.status.in_([DeliveryTaskStatus.queued, DeliveryTaskStatus.processing]),
            DeliveryTask.telegram_message_id.is_(None),
            or_(DeliveryTask.next_attempt_at.is_(None), DeliveryTask.next_attempt_at <= now,
                DeliveryTask.last_error_code == "forward_cooldown"),
            or_(DeliveryTask.created_at < task.created_at,
                and_(DeliveryTask.created_at == task.created_at, DeliveryTask.id < task.id)),
        ).limit(1)
    ) is not None


def defer_channel(db: Session, channel_id: str, until: datetime) -> None:
    # A concurrent shorter retry must never shorten Telegram's wait window.
    db.execute(update(TelegramChannel).where(
        TelegramChannel.id == channel_id,
        or_(TelegramChannel.publish_retry_at.is_(None), TelegramChannel.publish_retry_at < until),
    ).values(publish_retry_at=until, updated_at=TelegramChannel.updated_at).execution_options(synchronize_session=False))


def channel_deadline(db: Session, channel_id: str, now: datetime) -> datetime | None:
    until = db.scalar(select(TelegramChannel.publish_retry_at).where(TelegramChannel.id == channel_id))
    return normalized_utc(until) if until and normalized_utc(until) > now else None


def task_deadline(db: Session, task: DeliveryTask, now: datetime, *, reserve: bool = False) -> datetime | None:
    if retry := channel_deadline(db, task.channel_id, now):
        return retry
    user_id = task.subscription.created_by_user_id or task.workspace.personal_owner_user_id
    if _admin(db, user_id):
        return None
    subject = _subject(user_id, task.workspace_id)
    until = db.scalar(select(ForwardCooldown.next_allowed_at).where(ForwardCooldown.subject == subject))
    if until and normalized_utc(until) > now:
        return normalized_utc(until)
    if _earlier(db, task, user_id, now):
        return now + timedelta(seconds=5)
    if reserve:
        return _reserve(db, subject, f"post:{task.id}:{task.attempt_count}", now)
    return None


def release_task(db: Session, task: DeliveryTask) -> None:
    db.execute(delete(ForwardCooldown).where(
        ForwardCooldown.reserved_by == f"post:{task.id}:{task.attempt_count}"))


def trial_deadline(db: Session, record: TestDelivery, now: datetime) -> datetime | None:
    if retry := channel_deadline(db, record.channel_id, now):
        return retry
    if _admin(db, record.created_by_user_id):
        return None
    return _reserve(db, _subject(record.created_by_user_id, record.workspace_id),
                    f"trial:{record.id}", now, refresh=True)


def release_trial(db: Session, record: TestDelivery) -> None:
    db.execute(delete(ForwardCooldown).where(
        ForwardCooldown.subject == _subject(record.created_by_user_id, record.workspace_id),
        ForwardCooldown.reserved_by == f"trial:{record.id}"))

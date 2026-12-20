"""Real-time routes only. Writers hold the platform policy lock until commit."""
from collections.abc import Iterable
from datetime import timedelta
from itertools import batched
from math import ceil

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db import ForwardCooldown, Subscription, TelegramUser, Workspace
from apps.api.app.db.models import utc_now

LIMIT = 3
INTERVAL = timedelta(seconds=300)


def _owner():
    return func.coalesce(Subscription.created_by_user_id, Workspace.personal_owner_user_id)


def limited_ids(db: Session, candidates: Iterable[str]) -> set[str]:
    """Rank all bindings of the relevant users, including paused and other workspaces."""
    limited = set()
    for batch in batched(candidates, 400):
        # Keep two IN lists below SQLite's legacy parameter limit. Ownerless
        # legacy team rules have no corresponding individual account.
        owners = (select(_owner()).select_from(Subscription).join(Workspace)
                  .outerjoin(TelegramUser, TelegramUser.id == _owner())
                  .where(Subscription.id.in_(batch), or_(TelegramUser.id.is_(None),
                         TelegramUser.telegram_id <= 0, ~TelegramUser.is_platform_admin)))
        rank = func.row_number().over(partition_by=_owner(), order_by=(Subscription.created_at, Subscription.id))
        ranked = (select(Subscription.id, rank.label("position")).join(Workspace)
                  .where(_owner().in_(owners)).subquery())
        limited.update(db.scalars(select(ranked.c.id).where(ranked.c.position > LIMIT, ranked.c.id.in_(batch))))
    return limited


def release(db: Session, rule: Subscription) -> None:
    """Charge a replacement to the creator, even when a teammate deletes the rule."""
    owner = rule.created_by_user_id or rule.workspace.personal_owner_user_id
    if owner and (user := db.get(TelegramUser, owner)):
        reserve(db, user, releasing=True)


def reserve(db: Session, user: TelegramUser, *, releasing: bool = False) -> None:
    if user.telegram_id > 0 and user.is_platform_admin:
        return
    now = utc_now()
    count = len(db.scalars(select(Subscription.id).join(Workspace).where(_owner() == user.id).limit(LIMIT)).all())
    if not releasing and count >= LIMIT:
        raise ValueError("最多绑定 3 条线路，暂停仍占名额。请先删除一条规则，或联系平台管理员。")
    # Track the highest occupied slot even if multiple bindings are removed.
    # Use a separate namespace, never moving the delivery clock.
    subject = "routes:" + user.id
    state = db.get(ForwardCooldown, subject)
    if state is None:
        if not releasing:
            return
        state = ForwardCooldown(subject=subject, reserved_by=str(count), next_allowed_at=now)
        db.add(state)
    previous = max(int(state.reserved_by), count)
    if not releasing and count < previous:
        wait = ceil((normalized_utc(state.next_allowed_at) - now).total_seconds())
        if wait > 0:
            raise ValueError(f"每 5 分钟可换绑一次，请等 {wait} 秒再试。")
        state.next_allowed_at = now + INTERVAL
    state.reserved_by = str(max(previous, count if releasing else count + 1))

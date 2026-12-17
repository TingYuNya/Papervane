from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.app.db import Subscription, SubscriptionStatus, XSource, XSourceStatus
from apps.x_api import XUser

_X_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_NUMERIC_ID_RE = re.compile(r"^[0-9]{1,32}$")


def apply_verified_user(source: XSource, user: XUser) -> None:
    if not isinstance(user.username, str) or not _X_USERNAME_RE.fullmatch(user.username):
        raise ValueError("无效的 X 用户名")
    normalized_username = user.username.lower()
    if not isinstance(user.id, str) or not (
        _NUMERIC_ID_RE.fullmatch(user.id)
        or (user.id.startswith("rss:") and user.id[4:] == normalized_username)
    ):
        raise ValueError("无效的 X 用户 ID")
    source.x_user_id = user.id
    source.username = normalized_username
    source.display_name = user.name
    from apps.avatars import valid_x_avatar_url
    source.profile_image_url = user.profile_image_url if valid_x_avatar_url(user.profile_image_url) else None
    source.status = XSourceStatus.active


def mark_source_invalid(db: Session, source: XSource) -> None:
    source.status = XSourceStatus.invalid
    for subscription in db.scalars(
        select(Subscription).where(
            Subscription.x_source_id == source.id,
            Subscription.status == SubscriptionStatus.active,
        )
    ):
        subscription.status = SubscriptionStatus.paused

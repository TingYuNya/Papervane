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
    if source.status == XSourceStatus.disabled:
        raise ValueError("平台已停用该来源")
    if source.username and source.username.lower() != normalized_username:
        raise ValueError("返回的 X 用户名与待验证的来源不一致")
    current_id = source.x_user_id
    if current_id and _NUMERIC_ID_RE.fullmatch(current_id):
        if not user.id.startswith("rss:") and current_id != user.id:
            raise ValueError("该用户名对应的 X 账号已变更，已保留原来源")
    else:
        if current_id and current_id != f"rss:{normalized_username}":
            raise ValueError("待验证的来源与现有账号不一致")
        current_id = user.id
    if not isinstance(user.name, str):
        raise ValueError("无效的 X 显示名称")
    display_name = user.name.replace("\x00", "").strip().encode("utf-8", "replace").decode()
    source.x_user_id = current_id
    source.username = normalized_username
    source.display_name = display_name[:255] or normalized_username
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

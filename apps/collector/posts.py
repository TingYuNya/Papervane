from __future__ import annotations

from dataclasses import dataclass
from collections import Counter
from datetime import datetime, timezone
from typing import Any
import re
from urllib.parse import urlsplit

from sqlalchemy import and_, select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from apps.api.app.db import (
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XPost,
    XPostMedia,
    XSource,
    XSourceStatus,
)
from apps.x_api import XPostEnvelope
from apps.api.app.auth.session import normalized_utc

from .rules import source_id_from_tag


@dataclass(frozen=True)
class PostPersistResult:
    post_id: str | None
    created: bool
    delivery_task_ids: tuple[str, ...]
    filtered: int = 0
    workspace_counts: tuple[tuple[str, str, int], ...] = ()


def parse_x_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def managed_source_id(envelope: XPostEnvelope, workspace_id: str | None = None) -> str | None:
    for rule in envelope.matching_rules:
        if not isinstance(rule, dict):
            continue
        source_id = source_id_from_tag(rule.get("tag") if isinstance(rule.get("tag"), str) else None, workspace_id)
        if source_id:
            return source_id
    return None


def referenced_types(data: dict[str, Any]) -> set[str]:
    referenced = data.get("referenced_tweets")
    if not isinstance(referenced, list):
        return set()
    return {
        item["type"]
        for item in referenced
        if isinstance(item, dict) and isinstance(item.get("type"), str)
    }



def confirmed_media_short_urls(envelope: XPostEnvelope, text: str, entities: Any) -> list[str]:
    attachments = envelope.data.get("attachments")
    keys = attachments.get("media_keys") if isinstance(attachments, dict) else None
    media = envelope.includes.get("media")
    if not isinstance(keys, list) or not isinstance(media, list):
        return []
    verified_keys = {
        item["media_key"] for item in media
        if isinstance(item, dict) and isinstance(item.get("media_key"), str)
        and item["media_key"] in keys and item.get("type") in ("photo", "video", "animated_gif")
    }
    urls = entities.get("urls") if isinstance(entities, dict) else None
    if not verified_keys or not isinstance(urls, list):
        return []
    result = []
    for entity in urls:
        if not isinstance(entity, dict):
            continue
        short = entity.get("url")
        if not isinstance(short, str) or not re.fullmatch(r"https?://t\.co/[A-Za-z0-9]+", short) or not re.search(r"(?<![A-Za-z0-9_/:])" + re.escape(short) + r"(?![A-Za-z0-9_/?#=&])", text):
            continue
        key = entity.get("media_key")
        matched = isinstance(key, str) and key in verified_keys
        expanded = entity.get("expanded_url")
        if not matched and isinstance(expanded, str):
            try:
                parsed = urlsplit(expanded)
                path = re.fullmatch(r"/(?:[A-Za-z0-9_]+|i/web)/status/([0-9]+)/(?:photo|video)/[1-9][0-9]*", parsed.path)
                matched = (
                    parsed.scheme in {"http", "https"}
                    and parsed.netloc.lower() in {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com"}
                    and path is not None and path.group(1) == envelope.data.get("id")
                )
            except ValueError:
                matched = False
        if matched and short not in result:
            result.append(short)
    return result


def subscription_matches(subscription: Subscription, *, is_reply: bool, is_quote: bool, is_repost: bool, has_image: bool = False) -> bool:
    if subscription.require_image and not has_image:
        return False
    if is_repost:
        return subscription.include_reposts
    if is_reply:
        return subscription.include_replies
    if is_quote:
        return subscription.include_quotes
    return subscription.include_originals


_NUMERIC_ID_RE = re.compile(r"^[0-9]{1,32}$")


def is_valid_x_post_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_NUMERIC_ID_RE.fullmatch(value))


def newer_post_id(current: str | None, candidate: str) -> str:
    if current is None:
        return candidate
    try:
        return candidate if int(candidate) > int(current) else current
    except ValueError:
        return max(current, candidate)


class PostIngestor:
    def persist(self, db: Session, envelope: XPostEnvelope, *, source_id: str | None = None, workspace_id: str | None = None, credential_fingerprint: str | None = None, compensation: bool = False, expected_link_id: str | None = None, exclude_workspace_ids: set[str] | frozenset[str] | None = None) -> PostPersistResult:
        if workspace_id and (credential_fingerprint is not None or compensation):
            from apps.api.app.db import WorkspaceXCredential
            from apps.platform_policy import lock_policy
            # Match credential mutation/deletion lock order before channel locks.
            lock_policy(db)
            if credential_fingerprint is not None:
                credential = db.get(WorkspaceXCredential, workspace_id, populate_existing=True)
                if credential is None or credential.token_fingerprint != credential_fingerprint:
                    db.rollback()
                    return PostPersistResult(None, False, ())
        resolved_source_id = source_id or managed_source_id(envelope, workspace_id)
        if resolved_source_id is None:
            return PostPersistResult(None, False, ())
        source = db.get(XSource, resolved_source_id)
        if source is None or source.status != XSourceStatus.active:
            return PostPersistResult(None, False, ())

        link = None
        if workspace_id:
            link = db.scalar(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == workspace_id,
                WorkspaceXSource.x_source_id == source.id,
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled))
            if link is None or (compensation and link.id != expected_link_id):
                return PostPersistResult(None, False, ())

        data = envelope.data
        x_post_id = data.get("id")
        author_id = data.get("author_id")
        note_tweet = data.get("note_tweet")
        note_text = note_tweet.get("text") if isinstance(note_tweet, dict) else None
        text = note_text if isinstance(note_text, str) and note_text else data.get("text")
        created_at = parse_x_datetime(data.get("created_at"))
        if not is_valid_x_post_id(x_post_id) or not isinstance(author_id, str) or not author_id or not isinstance(text, str) or created_at is None:
            return PostPersistResult(None, False, ())
        if source.x_user_id and source.x_user_id != author_id:
            if not (source_id is not None and source.x_user_id.startswith("rss:") and is_valid_x_post_id(author_id)):
                return PostPersistResult(None, False, ())
            owner_id = db.scalar(select(XSource.id).where(XSource.x_user_id == author_id))
            if owner_id is not None and owner_id != source.id:
                return PostPersistResult(None, False, ())

        types = referenced_types(data)
        incoming_is_repost = "retweeted" in types
        existing = db.scalar(select(XPost).where(XPost.x_post_id == x_post_id))
        reclaimed_cross_source = False
        if existing is not None and existing.x_source_id != source.id:
            if existing.is_repost and not incoming_is_repost:
                existing.x_source_id = source.id
                existing.author_x_user_id = author_id
                existing.conversation_id = data.get("conversation_id") if isinstance(data.get("conversation_id"), str) else existing.conversation_id
                existing.text = text
                existing.media_short_urls = confirmed_media_short_urls(
                    envelope, text, note_tweet.get("entities") if isinstance(note_text, str) and note_text else data.get("entities")
                )
                existing.x_created_at = created_at
                existing.is_reply = "replied_to" in types
                existing.is_quote = "quoted" in types
                existing.is_repost = False
                if not existing.media:
                    self._add_media(db, existing, envelope)
                reclaimed_cross_source = True
            else:
                return PostPersistResult(None, False, ())

        if workspace_id is None:
            source.last_seen_post_id = newer_post_id(source.last_seen_post_id, x_post_id)
        if existing is not None and workspace_id is None and exclude_workspace_ids is None and not reclaimed_cross_source:
            pending_ids = tuple(db.scalars(select(DeliveryTask.id).where(
                DeliveryTask.post_id == existing.id,
                DeliveryTask.status == DeliveryTaskStatus.queued,
                DeliveryTask.enqueued_at.is_(None))))
            db.commit()
            return PostPersistResult(existing.id, False, pending_ids)

        created = False
        post = existing
        if post is None:
            post = XPost(x_post_id=x_post_id, x_source_id=source.id,
                author_x_user_id=author_id,
                conversation_id=data.get("conversation_id") if isinstance(data.get("conversation_id"), str) else None,
                text=text, media_short_urls=confirmed_media_short_urls(
                    envelope, text, note_tweet.get("entities") if isinstance(note_text, str) and note_text else data.get("entities")),
                x_created_at=created_at, is_reply="replied_to" in types,
                is_quote="quoted" in types, is_repost=incoming_is_repost)
            try:
                with db.begin_nested():
                    db.add(post)
                    db.flush()
                    self._add_media(db, post, envelope)
                    db.flush()
            except IntegrityError:
                post = db.scalar(select(XPost).where(XPost.x_post_id == x_post_id))
                if post is None:
                    raise
                if post.x_source_id != source.id:
                    return PostPersistResult(None, False, ())
            else:
                created = True

        db.flush()
        task_ids: list[str] = []
        if workspace_id:
            task_ids.extend(db.scalars(select(DeliveryTask.id).where(
                DeliveryTask.workspace_id == workspace_id, DeliveryTask.post_id == post.id,
                DeliveryTask.status == DeliveryTaskStatus.queued, DeliveryTask.enqueued_at.is_(None))))
        elif exclude_workspace_ids is not None and existing is not None:
            pending_query = select(DeliveryTask.id).where(
                DeliveryTask.post_id == post.id,
                DeliveryTask.status == DeliveryTaskStatus.queued,
                DeliveryTask.enqueued_at.is_(None),
            )
            if exclude_workspace_ids:
                pending_query = pending_query.where(DeliveryTask.workspace_id.notin_(exclude_workspace_ids))
            task_ids.extend(db.scalars(pending_query))
        filtered = 0
        workspace_counts = Counter()
        rows = db.execute(
            select(Subscription, TelegramChannel)
            .join(TelegramChannel, TelegramChannel.id == Subscription.channel_id)
            .join(
                WorkspaceXSource,
                and_(
                    WorkspaceXSource.workspace_id == Subscription.workspace_id,
                    WorkspaceXSource.x_source_id == Subscription.x_source_id,
                ),
            )
            .where(
                Subscription.x_source_id == source.id,
                *([Subscription.workspace_id == workspace_id] if workspace_id else []),
                *([Subscription.workspace_id.notin_(exclude_workspace_ids)] if (workspace_id is None and exclude_workspace_ids) else []),
                Subscription.status == SubscriptionStatus.active,
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                TelegramChannel.status == ChannelStatus.active,
                TelegramChannel.bot_can_post.is_(True),
            )
        ).all()
        from apps.channel_management import lock_channel
        for subscription, channel in sorted(rows, key=lambda row: row[1].id):
            channel = lock_channel(db, channel.id)
            db.refresh(subscription)
            if channel is None or channel.status != ChannelStatus.active or not channel.bot_can_post or subscription.status != SubscriptionStatus.active:
                continue
            link_now = db.scalar(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == subscription.workspace_id,
                WorkspaceXSource.x_source_id == source.id).execution_options(populate_existing=True))
            if link_now is None or link_now.status != WorkspaceSourceStatus.enabled:
                continue
            if compensation and created_at < max(normalized_utc(link_now.created_at), normalized_utc(subscription.updated_at)):
                continue
            if db.scalar(select(DeliveryTask.id).where(DeliveryTask.channel_id == channel.id,
                    DeliveryTask.post_id == post.id)) is not None:
                continue
            if not post.text and (not subscription.include_images or not any(
                    item.media_type in {"photo", "video", "animated_gif"} and item.url for item in post.media)):
                continue
            workspace_counts[(subscription.workspace_id, 'generated')] += 0
            workspace_counts[(subscription.workspace_id, 'filtered')] += 0
            if not subscription_matches(
                subscription,
                is_reply=post.is_reply,
                is_quote=post.is_quote,
                is_repost=post.is_repost,
                has_image=any(item.media_type == "photo" for item in post.media),
            ):
                filtered += 1
                workspace_counts[(subscription.workspace_id, 'filtered')] += 1
                continue
            task = DeliveryTask(
                workspace_id=subscription.workspace_id,
                subscription_id=subscription.id,
                channel_id=channel.id,
                post_id=post.id,
                include_images=subscription.include_images,
                template_layout=channel.template_layout or subscription.workspace.template_layout,
                status=DeliveryTaskStatus.queued,
            )
            db.add(task)
            db.flush()
            task_ids.append(task.id)
            workspace_counts[(subscription.workspace_id, "generated")] += 1
        if workspace_id:
            # Channel locks precede the link lock, matching unfollow's lock order.
            current_link = db.scalar(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == workspace_id,
                WorkspaceXSource.x_source_id == source.id).with_for_update().execution_options(populate_existing=True))
            if current_link is not None:
                current_link.last_seen_post_id = newer_post_id(current_link.last_seen_post_id, x_post_id)
        db.commit()
        return PostPersistResult(post.id, created, tuple(task_ids), filtered,
            tuple((workspace_id, metric, count) for (workspace_id, metric), count in workspace_counts.items()))

    @staticmethod
    def _media_url(item: dict[str, Any]) -> str | None:
        direct_url = item.get("url")
        if isinstance(direct_url, str) and direct_url:
            return direct_url
        variants = item.get("variants")
        if not isinstance(variants, list):
            return None
        playable = [
            variant
            for variant in variants
            if (
                isinstance(variant, dict)
                and isinstance(variant.get("url"), str)
                and (variant.get("content_type") == "video/mp4" or ".mp4" in variant["url"])
            )
        ]
        if not playable:
            return None
        best = max(
            playable,
            key=lambda variant: variant.get("bit_rate") if isinstance(variant.get("bit_rate"), int) else 0,
        )
        return str(best["url"])

    @staticmethod
    def _add_media(db: Session, post: XPost, envelope: XPostEnvelope) -> None:
        attachments = envelope.data.get("attachments")
        media_keys = attachments.get("media_keys") if isinstance(attachments, dict) else None
        if not isinstance(media_keys, list):
            return
        media_items = envelope.includes.get("media")
        if not isinstance(media_items, list):
            return
        by_key = {
            item.get("media_key"): item
            for item in media_items
            if isinstance(item, dict) and isinstance(item.get("media_key"), str)
        }
        for position, media_key in enumerate(media_keys):
            if not isinstance(media_key, str):
                continue
            item = by_key.get(media_key)
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                continue
            db.add(
                XPostMedia(
                    post_id=post.id,
                    media_key=media_key,
                    media_type=item["type"],
                    url=PostIngestor._media_url(item),
                    preview_image_url=(
                        item.get("preview_image_url") if isinstance(item.get("preview_image_url"), str) else None
                    ),
                    width=item.get("width") if isinstance(item.get("width"), int) else None,
                    height=item.get("height") if isinstance(item.get("height"), int) else None,
                    alt_text=item.get("alt_text") if isinstance(item.get("alt_text"), str) else None,
                    position=position,
                )
            )

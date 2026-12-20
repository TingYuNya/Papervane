from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apps.api.app.auth.session import normalized_utc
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
from apps.post_content import (
    MAX_MEDIA_PER_POST,
    PostContent,
    is_valid_x_post_id,
    normalize_post_content,
    post_permalink,
    referenced_types,
    repost_key,
    repost_original_id,
)
from apps.post_content import confirmed_media_short_urls as confirmed_media_short_urls
from apps.post_variants import load_variant, redact_variants, save_variant, variant_post
from apps.route_limits import limited_ids
from apps.runtime_guard import ReaderBusy, log_skip, run_bounded
from apps.x_api import XPostEnvelope

from .rules import source_id_from_tag

logger = logging.getLogger(__name__)
CONTENT_TIMEOUT = 5.0


@dataclass(frozen=True)
class PostPersistResult:
    post_id: str | None
    created: bool
    delivery_task_ids: tuple[str, ...]
    filtered: int = 0
    workspace_counts: tuple[tuple[str, str, int], ...] = ()
    skipped_content: bool = False


def parse_x_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError):
        return None


def managed_source_id(envelope: XPostEnvelope, workspace_id: str | None = None) -> str | None:
    for rule in envelope.matching_rules:
        if not isinstance(rule, dict):
            continue
        source_id = source_id_from_tag(rule.get("tag") if isinstance(rule.get("tag"), str) else None, workspace_id)
        if source_id:
            return source_id
    return None


def subscription_matches(
    subscription: Subscription, *, is_reply: bool, is_quote: bool, is_repost: bool,
    has_image: bool = False, has_video: bool = False,
) -> bool:
    if subscription.require_image and not has_image:
        return False
    if getattr(subscription, "require_video", False) and not has_video:
        return False
    if is_repost:
        return subscription.include_reposts
    if is_reply:
        return subscription.include_replies
    if is_quote:
        return subscription.include_quotes
    return subscription.include_originals


def matches_post(subscription: Subscription, post: XPost) -> bool:
    return subscription_matches(
        subscription, is_reply=post.is_reply, is_quote=post.is_quote, is_repost=post.is_repost,
        has_image=any(item.media_type == "photo" for item in post.media),
        has_video=any(item.media_type == "video" for item in post.media),
    )


def newer_post_id(current: str | None, candidate: str) -> str:
    if current is None:
        return candidate
    try:
        return candidate if int(candidate) > int(current) else current
    except ValueError:
        return max(current, candidate)


class PostIngestor:
    def persist(
        self, db: Session, envelope: XPostEnvelope, *, source_id: str | None = None,
        workspace_id: str | None = None, credential_fingerprint: str | None = None,
        compensation: bool = False, expected_link_id: str | None = None,
        exclude_workspace_ids: set[str] | frozenset[str] | None = None,
        advance_cursor: bool = True,
        allowed_link_ids: frozenset[str] | None = None,
        credential_epoch: str | None = None,
    ) -> PostPersistResult:
        scoped = credential_fingerprint is not None or credential_epoch is not None
        if workspace_id is not None and not workspace_id:
            return PostPersistResult(None, False, ())
        if scoped and (not workspace_id or not credential_fingerprint or not credential_epoch):
            return PostPersistResult(None, False, ())
        if workspace_id:
            from apps.api.app.db import WorkspaceXCredential
            from apps.platform_policy import lock_policy
            # Match credential mutation/deletion lock order before channel locks.
            if scoped or compensation:
                lock_policy(db)
            credential = db.get(WorkspaceXCredential, workspace_id, populate_existing=True)
            if ((credential is None and scoped) or (credential is not None and (
                    credential.token_fingerprint != credential_fingerprint or credential.epoch != credential_epoch))):
                db.rollback()
                return PostPersistResult(None, False, ())
        resolved_source_id = source_id or managed_source_id(envelope, workspace_id)
        if resolved_source_id is None:
            return PostPersistResult(None, False, ())
        source = db.get(XSource, resolved_source_id)
        if source is None or source.status != XSourceStatus.active:
            return PostPersistResult(None, False, ())

        eligible_links = None
        if allowed_link_ids is not None:
            eligible_links = select(WorkspaceXSource.workspace_id).where(
                WorkspaceXSource.x_source_id == source.id,
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                WorkspaceXSource.id.in_(allowed_link_ids),
            )
            if workspace_id:
                eligible_links = eligible_links.where(WorkspaceXSource.workspace_id == workspace_id)
            if exclude_workspace_ids:
                eligible_links = eligible_links.where(WorkspaceXSource.workspace_id.notin_(exclude_workspace_ids))
            if not allowed_link_ids or db.scalar(eligible_links.limit(1)) is None:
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
        if not isinstance(data, dict):
            log_skip(logger, "post.persist", "invalid_data", source_id=source.id)
            return PostPersistResult(None, False, ())
        x_post_id = data.get("id")
        author_id = data.get("author_id")
        created_at = parse_x_datetime(data.get("created_at"))
        if (not is_valid_x_post_id(x_post_id) or not isinstance(author_id, str)
                or not 0 < len(author_id) <= 32 or not author_id.isascii()
                or not author_id.isprintable() or created_at is None):
            log_skip(logger, "post.persist", "invalid_identity", source_id=source.id, post_id=x_post_id)
            return PostPersistResult(None, False, ())
        if source.x_user_id and source.x_user_id != author_id:
            if not (source_id is not None and source.x_user_id.startswith("rss:") and is_valid_x_post_id(author_id)):
                log_skip(logger, "post.persist", "wrong_author", source_id=source.id, post_id=x_post_id)
                return PostPersistResult(None, False, ())
            owner_id = db.scalar(select(XSource.id).where(XSource.x_user_id == author_id))
            if owner_id is not None and owner_id != source.id:
                log_skip(logger, "post.persist", "conflicting_author", source_id=source.id, post_id=x_post_id)
                return PostPersistResult(None, False, ())

        # The reader owns only the immutable-by-convention response. It cannot
        # write to the database even if it finishes after the caller gave up.
        try:
            content = run_bounded(lambda: normalize_post_content(envelope), CONTENT_TIMEOUT)
        except ReaderBusy:
            # A saturated read pool is temporary. Never mark unread items done.
            raise
        except Exception as exc:
            reason = "timeout" if isinstance(exc, TimeoutError) else "invalid_content"
            log_skip(logger, "post.normalize", reason, source_id=source.id, post_id=x_post_id)
            return PostPersistResult(None, False, (), skipped_content=True)
        usable_media = any(self._media_url(item) for item in content.media)
        capture = not content.restricted and not usable_media and (content.capture_required or bool(content.media))
        if not content.text and not usable_media:
            if not capture:
                log_skip(logger, "post.persist", "empty_post", source_id=source.id, post_id=x_post_id)
                return PostPersistResult(None, False, ())
            # A valid media-only post may have only a stream playlist or an
            # expired attachment. Preserve its permalink without fetching it.
            log_skip(logger, "post.media", "media_unavailable", source_id=source.id, post_id=x_post_id)
            content = PostContent("附件需在 X 查看 " + post_permalink("", x_post_id), [], [], capture_required=True)
        conversation_id = data.get("conversation_id")
        if not is_valid_x_post_id(conversation_id):
            conversation_id = None
        types = referenced_types(data)
        incoming_is_repost = "retweeted" in types
        original_id = repost_original_id(data)
        uses_original_id = data.get("repost_uses_original_id") is True
        # An original post ID is not a chronological event in the reposter's feed.
        advance_cursor = advance_cursor and not uses_original_id
        stored_id = repost_key(source.id, x_post_id) if uses_original_id else x_post_id
        if uses_original_id and not (stored_id and original_id == x_post_id):
            log_skip(logger, "post.persist", "invalid_repost_identity", source_id=source.id, post_id=x_post_id)
            return PostPersistResult(None, False, ())

        # Two simultaneous providers can both see an absent row at different
        # keys. Serialize those lookups on their shared, existing source row.
        # SQLite ignores FOR UPDATE on the identity row. Serialize its writers
        # before reading the restriction flag, even for non-reposts.
        if (original_id or db.get_bind().dialect.name == "sqlite") and not _lock_source(db, source):
            return PostPersistResult(None, False, ())

        # Older feeds used a single ID for the original and the repost. Move only
        # the storage key, leaving historical tasks, author, text and media intact.
        # Always acquire the original before the namespaced key.
        original = _locked_post(db, x_post_id)
        existing = _locked_post(db, stored_id) if uses_original_id else original
        if original is not None and original.is_repost and original.repost_original_id is None:
            recovering_repost = uses_original_id and original.x_source_id == source.id and existing is None
            recovering_original = not incoming_is_repost and original.x_source_id != source.id
            if recovering_repost or recovering_original:
                key = repost_key(original.x_source_id, x_post_id)
                if not key or _locked_post(db, key) is not None:
                    log_skip(logger, "post.persist", "ambiguous_repost", source_id=source.id, post_id=x_post_id)
                    return PostPersistResult(None, False, ())
                original.x_post_id = key
                original.repost_original_id = x_post_id
                db.flush()
                existing = original if recovering_repost else None

        if original_id and existing is None:
            if uses_original_id:
                # A public snapshot cannot distinguish multiple genuine repost
                # events. Only attach it to the latest known event for this actor.
                existing = db.scalar(select(XPost).where(
                    XPost.x_source_id == source.id, XPost.is_repost.is_(True),
                    XPost.repost_original_id == original_id,
                ).order_by(XPost.x_created_at.desc(), XPost.id.desc()).limit(1)
                    .with_for_update().execution_options(populate_existing=True))
            elif key := repost_key(source.id, original_id):
                # Distinct official event IDs are never folded together.
                existing = _locked_post(db, key)

        created = False
        post = existing
        if post is None:
            post = XPost(x_post_id=stored_id, x_source_id=source.id,
                author_x_user_id=author_id,
                conversation_id=conversation_id if workspace_id is None else None,
                repost_original_id=original_id, content_verified=False, text="",
                x_created_at=created_at, is_repost=incoming_is_repost)
            try:
                with db.begin_nested():
                    db.add(post)
                    db.flush()
            except IntegrityError:
                post = _locked_post(db, stored_id)
                if post is None:
                    raise
            else:
                created = True

        enriched = False
        if not created:
            if (not _same_actor(post, source, author_id)
                    or (post.is_repost != incoming_is_repost and not content.restricted)
                    or (original_id and post.repost_original_id not in (None, original_id))):
                log_skip(logger, "post.persist", "conflicting_identity", source_id=source.id, post_id=x_post_id)
                db.rollback()
                return PostPersistResult(None, False, ())
            if original_id:
                post.repost_original_id = original_id
                if not uses_original_id and post.x_post_id == repost_key(source.id, original_id):
                    # Upgrade the external permalink only. All existing tasks,
                    # including completed ones, remain bound to the same UUID.
                    post.x_post_id = x_post_id
                    post.x_created_at = created_at
            if workspace_id is None and conversation_id and (not post.conversation_id or post.conversation_id == x_post_id):
                post.conversation_id = conversation_id

        # Only the identity and an irreversible restriction cross authorization boundaries.
        variant = None
        if link is not None:
            variant = load_variant(db, post, workspace_id, link.id, credential_epoch or "unbound")
        if content.restricted or post.content_restricted:
            from apps.content_privacy import redact_test_snapshots
            if content.restricted:
                self._enrich(post, content, types)
            elif not post.content_verified:
                post.text = "内容可能敏感或受限，请在 X 查看 " + post_permalink("", x_post_id)
                post.media_short_urls = []
                post.media.clear()
            post.content_verified = True
            post.capture_required = False
            if not created:
                redact_variants(db, post.id)
                redact_test_snapshots(db, post.id)
            visible = post
        else:
            if variant is None and not post.content_verified:
                # A legacy row may contain content from an unknown private feed.
                # Replace it, including old short links and media keys, before any merge.
                if not created:
                    post.text = ""
                    post.media_short_urls = []
                    post.is_reply = post.is_quote = False
                    post.media.clear()
                    db.flush()
                post.content_verified = True
                enriched = True
            visible = variant_post(post, variant) if variant is not None else post
            enriched = self._enrich(visible, content, types) or enriched
            if any(item.url for item in visible.media):
                visible.capture_required = False
            elif enriched or visible.text == content.text:
                visible.capture_required = capture
            if variant is not None:
                save_variant(variant, visible)
        if advance_cursor and workspace_id is None:
            source.last_seen_post_id = newer_post_id(source.last_seen_post_id, x_post_id)

        db.flush()
        task_ids: list[str] = []
        if not created:
            pending_query = select(DeliveryTask.id).where(
                DeliveryTask.post_id == post.id,
                DeliveryTask.content_verified.is_(True),
                DeliveryTask.variant_id == (variant.id if variant is not None else None),
                DeliveryTask.status == DeliveryTaskStatus.queued,
                DeliveryTask.enqueued_at.is_(None),
            )
            if workspace_id:
                pending_query = pending_query.where(DeliveryTask.workspace_id == workspace_id)
            elif exclude_workspace_ids:
                pending_query = pending_query.where(DeliveryTask.workspace_id.notin_(exclude_workspace_ids))
            if eligible_links is not None:
                pending_query = pending_query.where(DeliveryTask.workspace_id.in_(eligible_links))
            task_ids.extend(db.scalars(pending_query))
            if not enriched and workspace_id is None and exclude_workspace_ids is None and eligible_links is None:
                db.commit()
                return PostPersistResult(post.id, False, tuple(task_ids))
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
                TelegramChannel.workspace_id == Subscription.workspace_id,
                *([WorkspaceXSource.id.in_(allowed_link_ids)] if allowed_link_ids is not None else []),
                *([Subscription.workspace_id == workspace_id] if workspace_id else []),
                *([Subscription.workspace_id.notin_(exclude_workspace_ids)] if (workspace_id is None and exclude_workspace_ids) else []),
                Subscription.status == SubscriptionStatus.active,
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                TelegramChannel.status == ChannelStatus.active,
                TelegramChannel.bot_can_post.is_(True),
            )
        ).all()
        from apps.channel_management import lock_channel
        limited = limited_ids(db, (rule.id for rule, _ in rows))
        for subscription, channel in sorted(rows, key=lambda row: row[1].id):
            if subscription.id in limited:
                filtered += 1
                workspace_counts[(subscription.workspace_id, "filtered")] += 1
                continue
            channel = lock_channel(db, channel.id)
            db.refresh(subscription)
            if (channel is None or channel.status != ChannelStatus.active or not channel.bot_can_post
                    or subscription.status != SubscriptionStatus.active or subscription.x_source_id != source.id
                    or subscription.channel_id != channel.id or subscription.workspace_id != channel.workspace_id):
                continue
            link_now = db.scalar(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == subscription.workspace_id,
                WorkspaceXSource.x_source_id == source.id).execution_options(populate_existing=True))
            if link_now is None or link_now.status != WorkspaceSourceStatus.enabled:
                continue
            if variant is not None and link_now.id != variant.link_id:
                continue
            if allowed_link_ids is not None and link_now.id not in allowed_link_ids:
                continue
            if compensation and created_at < max(normalized_utc(link_now.created_at),
                                                 normalized_utc(subscription.activated_at or subscription.updated_at)):
                continue
            prior = db.scalar(select(DeliveryTask).where(DeliveryTask.channel_id == channel.id,
                DeliveryTask.post_id == post.id).with_for_update().execution_options(populate_existing=True))
            if prior is not None and not _recoverable(prior, subscription, link_now):
                continue
            if not visible.text and (not subscription.include_images or not any(
                    item.media_type in {"photo", "video", "animated_gif"} and item.url for item in visible.media)):
                continue
            workspace_counts[(subscription.workspace_id, 'generated')] += 0
            workspace_counts[(subscription.workspace_id, 'filtered')] += 0
            if not matches_post(subscription, visible):
                filtered += 1
                workspace_counts[(subscription.workspace_id, 'filtered')] += 1
                continue
            task = prior or DeliveryTask(
                workspace_id=subscription.workspace_id,
                subscription_id=subscription.id,
                channel_id=channel.id,
                post_id=post.id,
            )
            task.content_verified = True
            task.variant = variant
            task.include_images = subscription.include_images
            task.template_layout = channel.template_layout or subscription.workspace.template_layout
            task.status = DeliveryTaskStatus.queued
            task.last_error_code = task.redis_message_id = task.enqueued_at = task.next_attempt_at = None
            db.add(task)
            db.flush()
            task_ids.append(task.id)
            workspace_counts[(subscription.workspace_id, "generated")] += 1
        if advance_cursor and workspace_id:
            # Channel locks precede the link lock, matching unfollow's lock order.
            current_link = db.scalar(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == workspace_id,
                WorkspaceXSource.x_source_id == source.id).with_for_update().execution_options(populate_existing=True))
            if (current_link is not None and current_link.status == WorkspaceSourceStatus.enabled
                    and current_link.id == link.id
                    and (allowed_link_ids is None or current_link.id in allowed_link_ids)
                    and (not compensation or current_link.id == expected_link_id)):
                current_link.last_seen_post_id = newer_post_id(current_link.last_seen_post_id, x_post_id)
        db.commit()
        return PostPersistResult(post.id, created, tuple(task_ids), filtered,
            tuple((workspace_id, metric, count) for (workspace_id, metric), count in workspace_counts.items()))

    @staticmethod
    def _media_url(item: dict[str, Any]) -> str | None:
        direct_url = _attachment_url(item.get("url"))
        if item.get("type") == "photo":
            return direct_url
        variants = item.get("variants")
        playable = []
        gif_url = None
        for variant in variants[:64] if isinstance(variants, list) else ():
            if not isinstance(variant, dict):
                continue
            url = _attachment_url(variant.get("url"))
            if not url:
                continue
            path = urlsplit(url).path.lower()
            mime = str(variant.get("content_type") or "").lower().partition(";")[0].strip()
            if path.endswith(".m3u8") or "mpegurl" in mime:
                continue
            if item.get("type") == "animated_gif" and (mime == "image/gif" or path.endswith(".gif")):
                gif_url = url
                continue
            if mime != "video/mp4" and not path.endswith(".mp4"):
                continue
            rate = variant.get("bit_rate")
            playable.append((rate if type(rate) is int and rate >= 0 else 0, url))
        if playable:
            return max(playable, key=lambda candidate: candidate[0])[1]
        if gif_url:
            return gif_url
        if direct_url and not urlsplit(direct_url).path.lower().endswith(".m3u8"):
            return direct_url
        return None

    @staticmethod
    def _enrich(post: XPost, content: PostContent, types: set[str]) -> bool:
        # Never allow a later, less restrictive feed to reconstruct the post.
        if content.restricted:
            post.content_restricted = True
            post.text = content.text
            post.media_short_urls = []
            post.media.clear()
            return False
        if post.content_restricted:
            return False
        changed = False
        previous = post.text.strip()
        if len(content.text.strip()) > len(previous) and (
            not previous or content.expanded_text or previous.rstrip("….") in content.text
        ):
            post.text = content.text
            post.media_short_urls = content.media_short_urls
            changed = True
        elif post.text == content.text and content.media_short_urls:
            known = post.media_short_urls or []
            post.media_short_urls = list(dict.fromkeys([*known, *content.media_short_urls]))[:64]
        if not post.is_reply and "replied_to" in types:
            post.is_reply = True
            changed = True
        if not post.is_quote and "quoted" in types:
            post.is_quote = True
            changed = True
        added = PostIngestor._add_media(post, content.media)
        return changed or added

    @staticmethod
    def _add_media(post: XPost, media: list[dict]) -> bool:
        if not media:
            return False
        by_key = {row.media_key: row for row in post.media}
        # Providers use different attachment keys and image size parameters.
        by_url = {_media_identity(row.url): row for row in post.media if _attachment_url(row.url)}
        position = max((row.position for row in post.media), default=-1) + 1
        changed = False
        for item in media:
            alt = item.get("alt_text")
            candidate = XPostMedia(
                media_key=item["media_key"],
                media_type=item["type"],
                url=PostIngestor._media_url(item),
                preview_image_url=_attachment_url(item.get("preview_image_url")),
                width=_dimension(item.get("width")),
                height=_dimension(item.get("height")),
                alt_text=alt[:4096].replace("\0", "").encode("utf-8", "replace").decode("utf-8")
                if isinstance(alt, str) else None,
                position=position,
            )
            identity = _media_identity(candidate.url) if candidate.url else None
            row = by_key.get(candidate.media_key) or by_url.get(identity)
            if row:
                if row.media_type != candidate.media_type:
                    continue
                if row.url and identity and _media_identity(row.url) != identity:
                    continue
                for attr in ("url", "preview_image_url", "width", "height", "alt_text"):
                    if not getattr(row, attr) and getattr(candidate, attr):
                        setattr(row, attr, getattr(candidate, attr))
                        changed = True
                if identity:
                    by_url[identity] = row
            elif len(by_key) < MAX_MEDIA_PER_POST:
                post.media.append(candidate)
                by_key[candidate.media_key] = candidate
                if identity:
                    by_url[identity] = candidate
                position += 1
                changed = True
        return changed


def _recoverable(task: DeliveryTask, subscription: Subscription, link: WorkspaceXSource) -> bool:
    return (
        not task.content_verified and task.status == DeliveryTaskStatus.skipped
        and task.last_error_code == "legacy_content_unverified" and task.variant_id is None
        and task.workspace_id == subscription.workspace_id and task.subscription_id == subscription.id
        and normalized_utc(task.created_at) >= normalized_utc(link.created_at)
        and (not subscription.activated_at or normalized_utc(task.created_at) >= normalized_utc(subscription.activated_at))
        and task.attempt_count == 0 and task.sent_at is None and not task.receipt_parts
        and task.telegram_message_id is None and task.previous_telegram_message_id is None
        and task.review_action is None
    )


def _media_identity(url: str) -> tuple[str, str]:
    parsed = urlsplit(_attachment_url(url) or "")
    return parsed.hostname or "", parsed.path


def _same_actor(post: XPost, source: XSource, author_id: str) -> bool:
    if post.x_source_id != source.id:
        return False
    if post.author_x_user_id == author_id:
        return True
    # An RSS-only source may subsequently have been verified by its public ID.
    return (post.author_x_user_id == f"rss:{source.username.lower()}"
            and source.x_user_id == author_id and is_valid_x_post_id(author_id))


def _lock_source(db: Session, source: XSource) -> bool:
    conditions = (XSource.id == source.id, XSource.x_user_id == source.x_user_id,
                  XSource.username == source.username, XSource.status == XSourceStatus.active)
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Match the normal channel-lock strategy.
        return db.execute(update(XSource).where(*conditions).values(updated_at=XSource.updated_at)).rowcount == 1
    return db.scalar(select(XSource.id).where(*conditions).with_for_update()) is not None


def _locked_post(db: Session, stored_id: str) -> XPost | None:
    return db.scalar(select(XPost).where(XPost.x_post_id == stored_id)
                     .with_for_update().execution_options(populate_existing=True))


def _attachment_url(value: Any) -> str | None:
    if (not isinstance(value, str) or len(value) > 4096 or not value.isascii()
            or not value.isprintable() or " " in value or "\\" in value or "#" in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname in {"pbs.twimg.com", "video.twimg.com"}
                and parsed.username is None and parsed.port in (None, 443)
                and not parsed.netloc.endswith(":") and len(parsed.path) > 1):
            return value
    except ValueError:
        pass
    return None


def _dimension(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= 2_147_483_647 else None

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from apps.api.app.auth.service import add_audit_log, formal_workspace
from apps.api.app.db import (
    ChannelAuthorization,
    ChannelStatus,
    ChannelVerificationStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    Workspace,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XPost,
    XSource,
    XSourceStatus,
)
from apps.bot.telegram_api import TelegramApi, TelegramApiError, TelegramPreflightError, TelegramPreflightTimeout
from apps.channel_alerts import PermissionNotice, permission_message, permission_notices
from apps.channel_management import lock_delivery_channel, lock_channel, pending_test_review
from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.collector.posts import matches_post
from apps.delivery_queue import DeliveryQueueConsumer, DeliveryQueueError, DeliveryQueueMessage
from apps.delivery_content import visible_post
from apps.forward_cooldown import defer_channel, release_task, task_deadline
from apps.post_content import post_permalink, public_post_id
from apps.runtime_guard import OperationTimeout, check_deadline, deadline, log_skip, suspend_interrupt
from apps.worker.media import MediaCache, MediaPreparationError
from apps.worker.post_capture import CaptureUnavailable
from apps.worker.sender import (
    DeliveryMedia, DeliveryPayload, MessageSender, TELEGRAM_TEXT_LIMIT,
    delivery_text, is_permission_error, prepare_media, publication_time, split_text,
)

LOGGER = logging.getLogger("delivery-worker")


def _active_source(db: Session, task: DeliveryTask) -> bool:
    # The rule and its source have separate lifecycles. A disabled or removed
    # source must not leak through an older queued task or a later album part.
    return db.scalar(
        select(WorkspaceXSource.id)
        .join(Workspace, Workspace.id == WorkspaceXSource.workspace_id)
        .join(XSource, XSource.id == WorkspaceXSource.x_source_id)
        .where(
            Workspace.id == task.workspace_id, formal_workspace(),
            WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
            XSource.id == task.post.x_source_id, XSource.status == XSourceStatus.active,
        )
    ) is not None


class _DeliveryWithdrawn(Exception):
    """The subscription, channel or claim changed during preparation."""


class _ForwardDeferred(Exception):
    """Another worker won the slot. The task is durably queued again."""


def _wait_for_slot(task: DeliveryTask, until: datetime) -> None:
    task.status = DeliveryTaskStatus.queued
    task.next_attempt_at = until
    retry = task.channel.publish_retry_at
    task.last_error_code = "telegram_429" if retry and normalized_utc(retry) == until else "forward_cooldown"
    task.enqueued_at = None
    task.redis_message_id = None


@dataclass(frozen=True)
class DeliveryWorkerResult:
    processed: int
    sent: int
    retried: int
    uncertain: int
    failed: int
    skipped: int
    ack_deferred: bool = False


@dataclass
class _Claim:
    message: DeliveryQueueMessage
    attempt: int
    updated_at: datetime
    task: DeliveryTask
    slot_checked: bool = False


@dataclass(frozen=True)
class _Outcome:
    status: DeliveryTaskStatus
    error: str | None
    message_id: int | None = None
    retry_after: int | None = None
    permission_lost: bool = False


class DeliveryWorkerService:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        queue: DeliveryQueueConsumer,
        api: TelegramApi,
        *,
        media_cache: MediaCache,
        metrics=None,
        enqueuer: DeliveryTaskEnqueuer | None = None,
        managed_channel_alerts: bool = False,
        max_attempts: int = 5,
        retry_base_seconds: int = 30,
        delivery_task_timeout_seconds: float = 180,
        bot_username: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._metrics = metrics
        self._session_factory = session_factory
        self._queue = queue
        self._api = api
        self._media_cache = media_cache
        self._enqueuer = enqueuer
        self._managed_channel_alerts = managed_channel_alerts
        self._max_attempts = max_attempts
        self._retry_base_seconds = retry_base_seconds
        self._task_timeout = delivery_task_timeout_seconds
        self._bot_username = bot_username
        self._prefer_new = False
        self._ack_deferred = False
        self._logger = logger or LOGGER

    def initialize(self) -> None:
        self._queue.ensure_group()

    def run_once(
        self,
        *,
        count: int,
        block_ms: int,
        reclaim_idle_ms: int,
    ) -> DeliveryWorkerResult:
        self._ack_deferred = False
        self._recover_abandoned(count, reclaim_idle_ms)
        if self._enqueuer:
            self._enqueuer.enqueue_pending(limit=count)
        # If stale work filled a batch, give fresh work the next turn even
        # when the caller requests only one item per cycle.
        messages = self._queue.read_new(count=count, block_ms=0) if self._prefer_new else []
        self._prefer_new = False
        if not messages:
            messages = self._queue.reclaim_stale(min_idle_ms=reclaim_idle_ms, count=count)
            self._prefer_new = bool(messages)
            if not messages:
                messages = self._queue.read_new(count=count, block_ms=block_ms)
        sent = retried = uncertain = failed = skipped = 0
        for message in messages:
            try:
                outcome = self.process_message(message, reclaim_idle_ms=reclaim_idle_ms, actions_only=True)
            except Exception:
                # An incomplete DB transaction is not an acknowledgement. The
                # pending entry and DB sweep together cover both crash windows.
                log_skip(self._logger, "worker.task", "transaction_deferred", task_id=message.task_id)
                skipped += 1
                continue
            if outcome == DeliveryTaskStatus.sent:
                sent += 1
            elif outcome == DeliveryTaskStatus.queued:
                retried += 1
            elif outcome == DeliveryTaskStatus.uncertain:
                uncertain += 1
            elif outcome == DeliveryTaskStatus.failed:
                failed += 1
            else:
                skipped += 1
        return DeliveryWorkerResult(
            processed=len(messages),
            sent=sent,
            retried=retried,
            uncertain=uncertain,
            failed=failed,
            skipped=skipped,
            ack_deferred=self._ack_deferred,
        )

    def _recover_abandoned(self, count: int, reclaim_idle_ms: int) -> None:
        # Recovery must work even after FLUSHDB. Never put processing tasks
        # back in the send queue: the other side may already have accepted them.
        cutoff = datetime.now(timezone.utc) - timedelta(milliseconds=reclaim_idle_ms)
        stale = (DeliveryTask.status == DeliveryTaskStatus.processing, DeliveryTask.updated_at <= cutoff)
        with self._session_factory() as db:
            ids = list(db.scalars(
                select(DeliveryTask.id).where(*stale)
                .order_by(DeliveryTask.updated_at, DeliveryTask.id).limit(count)
                .with_for_update(skip_locked=True)
            ))
            if not ids:
                return
            recovered = list(db.scalars(
                update(DeliveryTask).where(DeliveryTask.id.in_(ids), *stale)
                .values(status=DeliveryTaskStatus.uncertain, next_attempt_at=None,
                        last_error_code="worker_reclaimed_processing_task")
                .returning(DeliveryTask.id)
            ))
            db.commit()
        for task_id in recovered:
            log_skip(self._logger, "worker.recovery", "abandoned_processing", task_id=task_id)

    def process_message(
        self,
        message: DeliveryQueueMessage,
        *,
        reclaim_idle_ms: int = 600_000,
        actions_only: bool = False,
    ) -> DeliveryTaskStatus:
        claim = self._claim(message, reclaim_idle_ms, actions_only)
        if isinstance(claim, DeliveryTaskStatus):
            if claim != DeliveryTaskStatus.processing:
                self._ack(message)
            return claim
        # Redis idle time starts at batch read, possibly long before a task's
        # own claim. Only the DB claim timestamp can indicate abandonment.
        elapsed = (datetime.now(timezone.utc) - normalized_utc(claim.updated_at)).total_seconds()
        budget = min(self._task_timeout, reclaim_idle_ms / 1000 * 0.8) - max(elapsed, 0)
        try:
            outcome = self._deliver(claim, budget)
        except _ForwardDeferred:
            self._ack(message)
            return DeliveryTaskStatus.skipped if actions_only else DeliveryTaskStatus.queued
        if outcome.status == DeliveryTaskStatus.queued:
            return self._schedule_retry(
                message, message.task_id, claim.attempt, outcome.error,
                retry_after=outcome.retry_after, claim=claim,
            )
        return self._finish(claim, outcome, budget)

    def _claim(
        self, message: DeliveryQueueMessage, reclaim_idle_ms: int, actions_only: bool,
    ) -> _Claim | DeliveryTaskStatus:
        with self._session_factory() as db:
            lock_delivery_channel(db, message.task_id)
            task = db.scalar(
                select(DeliveryTask)
                .options(
                    selectinload(DeliveryTask.channel),
                    selectinload(DeliveryTask.subscription),
                    selectinload(DeliveryTask.post).selectinload(XPost.source),
                    selectinload(DeliveryTask.post).selectinload(XPost.media),
                )
                .where(DeliveryTask.id == message.task_id)
                .with_for_update()
            )
            if task is None or (task.redis_message_id and task.redis_message_id != message.message_id):
                return DeliveryTaskStatus.skipped
            now = datetime.now(timezone.utc)
            if task.status == DeliveryTaskStatus.processing:
                if normalized_utc(task.updated_at) > now - timedelta(milliseconds=reclaim_idle_ms):
                    return DeliveryTaskStatus.processing
                task.status = DeliveryTaskStatus.uncertain
                task.last_error_code = "worker_reclaimed_processing_task"
            elif task.status != DeliveryTaskStatus.queued:
                return DeliveryTaskStatus.skipped if actions_only else task.status
            elif task.telegram_message_id is not None or task.sent_at is not None:
                task.status = DeliveryTaskStatus.uncertain
                task.last_error_code = "delivery_result_uncertain"
            elif task.next_attempt_at and normalized_utc(task.next_attempt_at) > now:
                task.enqueued_at = None
                task.redis_message_id = None
                db.commit()
                return DeliveryTaskStatus.skipped if actions_only else DeliveryTaskStatus.queued
            elif task.subscription is None or task.subscription.status != SubscriptionStatus.active:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "subscription_not_active"
            elif (
                task.channel is None or task.post is None
                or task.channel.workspace_id != task.workspace_id
                or task.subscription.workspace_id != task.workspace_id
                or task.subscription.channel_id != task.channel_id
                or task.subscription.x_source_id != task.post.x_source_id
                or not _active_source(db, task)
            ):
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "delivery_scope_mismatch"
            elif task.channel.status != ChannelStatus.active or not task.channel.bot_can_post:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "channel_not_publishable"
            elif (content := visible_post(task)) is None:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "content_scope_unavailable"
            elif not matches_post(task.subscription, content):
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "delivery_rule_mismatch"
            elif pending_test_review(db, task.workspace_id, task.post_id, task.channel_id):
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "delivery_trial_pending"
            elif (until := task_deadline(db, task, now)) is not None:
                _wait_for_slot(task, until)
                db.commit()
                return DeliveryTaskStatus.skipped if actions_only else DeliveryTaskStatus.queued
            else:
                task.status = DeliveryTaskStatus.processing
                task.redis_message_id = message.message_id
                task.attempt_count += 1
                task.last_error_code = None
                task.next_attempt_at = None
                db.flush()
                claim = _Claim(message, task.attempt_count, task.updated_at, task)
                db.expunge_all()
                if task.variant_id:
                    # Only replace the detached projection. Never update XPost or its relationships.
                    from sqlalchemy.orm.attributes import set_committed_value
                    set_committed_value(task, "post", content)
                db.commit()
                return claim
            task.next_attempt_at = None
            status = task.status
            db.commit()
            log_skip(self._logger, "worker.claim", "ineligible_task", task_id=message.task_id)
            return status

    def _deliver(self, claim: _Claim, budget: float) -> _Outcome:
        task_id = claim.message.task_id
        sending = False
        try:
            with deadline(budget), ExitStack() as files:
                payload = self._build_payload(claim.task, bot_username=self._bot_username)
                try:
                    prepared = files.enter_context(prepare_media(
                        payload, self._media_cache,
                        allow_partial_on_transient=claim.attempt >= self._max_attempts,
                    ))
                    warning = None
                except MediaPreparationError as exc:
                    log_skip(self._logger, "worker.media", "preparation_failed", task_id=task_id)
                    if self._metrics is not None:
                        with suspend_interrupt():
                            self._metrics.record([("media_failure", 1)])
                    if exc.retryable and claim.attempt < self._max_attempts:
                        return _Outcome(DeliveryTaskStatus.queued, exc.code)
                    # A post containing only unavailable media needs a public
                    # capture. Text posts can still use their ordinary fallback.
                    prepared = replace(
                        payload, media=(), warning_code=None,
                        capture_required=payload.capture_allowed and (
                            payload.capture_required or not any(part.strip() for part in payload.text_chunks)
                        ),
                    )
                    warning = f"{exc.code}_fallback"
                check_deadline()
                sending = True
                result = MessageSender(
                    self._api, metrics=self._metrics, before_request=lambda: self._confirm_target(claim),
                    before_capture=lambda: self._confirm_target(claim, reserve=False),
                    on_receipts=lambda first, parts: self._record_receipts(claim, first, parts),
                ).send(prepared)
                return _Outcome(DeliveryTaskStatus.sent, result.warning_code or warning, result.message_id)
        except _ForwardDeferred:
            raise
        except CaptureUnavailable as exc:
            log_skip(self._logger, "worker.capture", exc.code, task_id=task_id)
            if exc.code == "capture_busy":
                return _Outcome(DeliveryTaskStatus.queued, exc.code)
            return _Outcome(DeliveryTaskStatus.skipped, exc.code)
        except _DeliveryWithdrawn:
            log_skip(self._logger, "worker.task", "permission_changed", task_id=task_id)
            return _Outcome(DeliveryTaskStatus.skipped, "delivery_scope_mismatch")
        except OperationTimeout as exc:
            before_send = not sending or isinstance(exc, TelegramPreflightTimeout)
            log_skip(self._logger, "worker.task", "timeout", task_id=task_id)
            if before_send:
                return _Outcome(DeliveryTaskStatus.skipped, "delivery_preflight_timeout")
            return _Outcome(DeliveryTaskStatus.uncertain, "delivery_timeout_uncertain")
        except TelegramPreflightError:
            log_skip(self._logger, "worker.task", "request_invalid", task_id=task_id)
            return _Outcome(DeliveryTaskStatus.failed, "delivery_invalid_payload")
        except TelegramApiError as exc:
            log_skip(self._logger, "worker.telegram", "request_failed", task_id=task_id)
            code = exc.error_code
            if type(code) is not int or not 400 <= code < 600:
                return _Outcome(DeliveryTaskStatus.uncertain, "telegram_network_uncertain")
            if code == 429:
                return _Outcome(DeliveryTaskStatus.queued, "telegram_429", retry_after=exc.retry_after)
            status = DeliveryTaskStatus.failed if code < 500 else DeliveryTaskStatus.uncertain
            return _Outcome(status, f"telegram_{code}", permission_lost=is_permission_error(exc))
        except Exception:
            log_skip(self._logger, "worker.task", "unexpected_failure", task_id=task_id)
            if not sending:
                return _Outcome(DeliveryTaskStatus.failed, "delivery_invalid_payload")
            return _Outcome(DeliveryTaskStatus.uncertain, "delivery_result_uncertain")

    @staticmethod
    def _owned_task(db: Session, claim: _Claim) -> DeliveryTask | None:
        # A reclaimed task may have been reviewed or retried by an operator.
        # Do not let a late success, 429 or exception replace that decision.
        lock_delivery_channel(db, claim.message.task_id)
        task = db.get(DeliveryTask, claim.message.task_id, with_for_update=True)
        if (
            task is None or task.status != DeliveryTaskStatus.processing
            or task.redis_message_id != claim.message.message_id
            or task.attempt_count != claim.attempt
            or normalized_utc(task.updated_at) != normalized_utc(claim.updated_at)
        ):
            return None
        return task

    def _confirm_target(self, claim: _Claim, *, reserve: bool = True) -> None:
        # A long download or an earlier part can outlive a permission grant.
        # Recheck just before each send without holding locks across the network.
        try:
            with suspend_interrupt(), self._session_factory() as db:
                task = self._owned_task(db, claim)
                if task is None:
                    raise _DeliveryWithdrawn()
                channel, rule = task.channel, task.subscription
                content = visible_post(task)
                if (
                    task.workspace_id != claim.task.workspace_id or task.post_id != claim.task.post_id
                    or task.variant_id != claim.task.variant_id or content is None
                    or task.subscription_id != claim.task.subscription_id or task.channel_id != claim.task.channel_id
                    or channel is None or channel.workspace_id != task.workspace_id
                    or channel.telegram_chat_id != claim.task.channel.telegram_chat_id
                    or channel.disconnected_at != claim.task.channel.disconnected_at
                    or channel.status != ChannelStatus.active or not channel.bot_can_post
                    or task.post is None or task.post.content_restricted != claim.task.post.content_restricted
                    or rule is None or rule.status != SubscriptionStatus.active
                    or rule.workspace_id != task.workspace_id or rule.channel_id != channel.id
                    or rule.x_source_id != claim.task.post.x_source_id
                    or not matches_post(rule, content)
                    or not _active_source(db, task)
                ):
                    raise _DeliveryWithdrawn()
                if task.telegram_message_id is not None:
                    return  # Further parts of this post share its first slot.
                if claim.slot_checked:
                    # The sender only retries before a receipt after a definite
                    # rejection. A fallback capture can take several seconds.
                    release_task(db, task)
                if reserve:
                    until = task_deadline(db, task, datetime.now(timezone.utc), reserve=True)
                    if until is not None:
                        # Keep even the final attempt available. Commit before
                        # the original Redis message is acknowledged.
                        task.attempt_count -= 1
                        _wait_for_slot(task, until)
                        db.commit()
                        raise _ForwardDeferred()
                if reserve or claim.slot_checked:
                    db.commit()
                    claim.slot_checked = reserve
        except OperationTimeout:
            raise TelegramPreflightTimeout() from None

    def _record_receipts(self, claim: _Claim, message_id: int | None, parts: list[dict]) -> None:
        # MessageSender suspends timer interruptions around this callback.
        with self._session_factory() as db:
            task = self._owned_task(db, claim)
            if task is None or task.telegram_message_id != (None if len(parts) == 1 else message_id):
                raise RuntimeError("delivery claim no longer held")
            task.telegram_message_id = message_id
            task.receipt_parts = parts
            db.flush()
            claim.updated_at = task.updated_at
            db.commit()

    def _schedule_retry(
        self,
        message: DeliveryQueueMessage,
        task_id: str,
        attempt_count: int,
        error_code: str,
        *,
        retry_after: int | None = None,
        claim: _Claim | None = None,
    ) -> DeliveryTaskStatus:
        if task_id != message.task_id:
            return DeliveryTaskStatus.skipped
        with self._session_factory() as db:
            if claim is not None:
                task = self._owned_task(db, claim)
            else:
                # Older callers may still report an interrupted claim without
                # an ownership timestamp. Honor revocation, never replay it.
                lock_delivery_channel(db, task_id)
                task = db.get(DeliveryTask, task_id, with_for_update=True)
                if task is not None and (
                    task.status != DeliveryTaskStatus.processing
                    or task.redis_message_id not in (None, message.message_id)
                    or task.attempt_count not in (0, attempt_count)
                ):
                    return DeliveryTaskStatus.skipped
            if task is None:
                log_skip(self._logger, "worker.retry", "claim_lost", task_id=task_id)
                return DeliveryTaskStatus.skipped
            task.next_attempt_at = None
            delay = retry_after
            if type(delay) is not int or not 0 < delay <= 86_400:
                delay = min(self._retry_base_seconds * 2 ** min(max(attempt_count - 1, 0), 12), 3600)
            due = datetime.now(timezone.utc) + timedelta(seconds=delay)
            if error_code == "telegram_429":
                defer_channel(db, task.channel_id, due)
            if task.telegram_message_id is not None or task.sent_at is not None:
                status, error_code = DeliveryTaskStatus.uncertain, "delivery_result_uncertain"
            elif task.channel.status == ChannelStatus.disabled:
                status, error_code = DeliveryTaskStatus.skipped, "channel_disconnected"
            elif task.subscription is None or task.subscription.status != SubscriptionStatus.active:
                status, error_code = DeliveryTaskStatus.skipped, "subscription_not_active"
            elif claim is None:
                return DeliveryTaskStatus.skipped
            elif attempt_count >= self._max_attempts:
                status = DeliveryTaskStatus.failed
            else:
                status = DeliveryTaskStatus.queued
                task.next_attempt_at = due
                task.enqueued_at = None
                task.redis_message_id = None
            task.status = status
            task.last_error_code = error_code
            if claim is not None and claim.slot_checked and status != DeliveryTaskStatus.uncertain:
                release_task(db, task)
            db.commit()
        self._ack(message)
        return status

    def _finish(self, claim: _Claim, outcome: _Outcome, budget: float) -> DeliveryTaskStatus:
        notifications: list[PermissionNotice] = []
        message = claim.message
        status = outcome.status
        error = outcome.error
        with self._session_factory() as db:
            task = self._owned_task(db, claim)
            if task is None:
                log_skip(self._logger, "worker.finish", "claim_lost", task_id=message.task_id)
                return DeliveryTaskStatus.skipped
            task.next_attempt_at = None
            if status == DeliveryTaskStatus.sent:
                task.sent_at = datetime.now(timezone.utc)
                task.telegram_message_id = outcome.message_id
            elif task.telegram_message_id is not None:
                status = DeliveryTaskStatus.uncertain
                if error in {"delivery_preflight_timeout", "delivery_invalid_payload", "delivery_scope_mismatch"}:
                    error = "delivery_result_uncertain"
            task.status = status
            task.last_error_code = error
            if claim.slot_checked and status in (DeliveryTaskStatus.failed, DeliveryTaskStatus.skipped):
                release_task(db, task)
            if outcome.permission_lost:
                notifications = self._mark_channel_permission_lost(db, task.channel)
            db.commit()
        self._ack(message)
        if status == DeliveryTaskStatus.sent:
            self._record_sent_metrics(message.task_id)
        if notifications:
            try:
                with deadline(min(budget, 5)):
                    for notice in notifications:
                        check_deadline()
                        try:
                            with suspend_interrupt(), self._session_factory() as db:
                                text = permission_message(db, notice)
                            if text:
                                self._api.call("sendMessage", chat_id=notice.telegram_id, text=text,
                                               protect_content=True, link_preview_options={"is_disabled": True})
                        except OperationTimeout:
                            raise
                        except Exception:
                            log_skip(self._logger, "worker.notification", "send_failed", task_id=message.task_id)
            except OperationTimeout:
                log_skip(self._logger, "worker.notification", "timeout", task_id=message.task_id)
        return status

    def _record_sent_metrics(self, task_id: str) -> None:
        if self._metrics is None:
            return
        try:
            with self._session_factory() as db:
                task = db.get(DeliveryTask, task_id)
                if task is None or task.sent_at is None or task.status != DeliveryTaskStatus.sent:
                    return
                from apps.metrics import utc
                latency = (utc(task.sent_at) - utc(task.post.created_at)).total_seconds() * 1000
                workspace_id = task.workspace_id
            self._metrics.record(
                workspace_values=[(workspace_id, "sent", 1)], latency={"delivery_latency": latency},
            )
        except Exception:
            log_skip(self._logger, "worker.metrics", "record_failed", task_id=task_id)

    @staticmethod
    def _build_payload(task: DeliveryTask, *, bot_username: str | None = None) -> DeliveryPayload:
        channel: TelegramChannel = task.channel
        post: XPost = task.post
        if not public_post_id(post.x_post_id):
            raise ValueError("invalid public post link")
        post_url = post_permalink(post.source.username, post.x_post_id)
        media = tuple(
            DeliveryMedia(
                media_type={"video": "video", "animated_gif": "animation"}.get(item.media_type, "photo"),
                url=item.url,
                preview_url=item.preview_image_url,
                alt_text=item.alt_text,
                width=item.width,
                height=item.height,
            )
            for item in sorted(post.media, key=lambda media_item: media_item.position)
            if task.include_images and item.media_type in {"photo", "video", "animated_gif"} and item.url
        )
        warning = None
        if task.include_images and len(media) < len(post.media):
            warning = "media_partial_fallback" if media else "media_url_invalid_fallback"
        capture_allowed = task.include_images and not post.content_restricted
        return DeliveryPayload(
            chat_id=int(channel.telegram_chat_id),
            cache_scope=task.variant_id,
            text_chunks=split_text(delivery_text(post.text, post.media_short_urls), TELEGRAM_TEXT_LIMIT),
            post_url=post_url,
            reply_markup={},
            published_label=publication_time(post.x_created_at),
            bot_username=bot_username,
            media=media,
            template_layout=task.template_layout,
            author_label=f"{post.source.display_name} · X / {post.source.username}",
            warning_code=warning,
            capture_allowed=capture_allowed,
            capture_required=capture_allowed and bool(getattr(post, "capture_required", False)),
        )

    def _mark_channel_permission_lost(self, db: Session, channel: TelegramChannel) -> list[PermissionNotice]:
        channel = lock_channel(db, channel.id)
        if channel is None or channel.status == ChannelStatus.disabled:
            return []
        was_active = channel.status == ChannelStatus.active and channel.bot_can_post
        channel.bot_can_post = False
        channel.status = ChannelStatus.permission_lost
        channel.permission_lost_at = channel.permission_lost_at or datetime.now(timezone.utc)
        for authorization in db.scalars(
            select(ChannelAuthorization).where(ChannelAuthorization.channel_id == channel.id)
        ):
            authorization.verification_status = ChannelVerificationStatus.permission_lost
            authorization.last_checked_at = datetime.now(timezone.utc)
        for subscription in db.scalars(
            select(Subscription).where(
                Subscription.channel_id == channel.id,
                Subscription.status == SubscriptionStatus.active,
            )
        ):
            subscription.status = SubscriptionStatus.paused
        if not was_active:
            return []
        add_audit_log(
            db,
            action="channel.permission_lost",
            actor_user_id=None,
            workspace_id=channel.workspace_id,
            target_type="telegram_channel",
            target_id=channel.id,
        )
        if self._managed_channel_alerts:
            return []
        return permission_notices(db, channel)

    def _ack(self, message: DeliveryQueueMessage) -> None:
        try:
            self._queue.ack(message)
        except DeliveryQueueError:
            self._ack_deferred = True
            log_skip(self._logger, "worker.ack", "deferred", task_id=message.task_id)


def normalized_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

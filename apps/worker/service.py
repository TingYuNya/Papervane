from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from apps.api.app.auth.service import add_audit_log
from apps.api.app.db import (
    ChannelAuthorization,
    ChannelStatus,
    ChannelVerificationStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
    XPost,
)
from apps.bot.telegram_api import TelegramApi, TelegramApiError
from apps.channel_management import lock_delivery_channel, lock_channel
from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.delivery_queue import DeliveryQueueConsumer, DeliveryQueueError, DeliveryQueueMessage
from apps.worker.media import MediaCache, MediaPreparationError
from apps.worker.sender import (
    DeliveryMedia, DeliveryPayload, MessageSender, SendResult, TELEGRAM_TEXT_LIMIT,
    delivery_text, is_permission_error, prepare_media, split_text,
)

LOGGER = logging.getLogger("delivery-worker")


@dataclass(frozen=True)
class DeliveryWorkerResult:
    processed: int
    sent: int
    retried: int
    uncertain: int
    failed: int
    skipped: int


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
        if self._enqueuer:
            self._enqueuer.enqueue_pending(limit=count)
        messages = self._queue.reclaim_stale(min_idle_ms=reclaim_idle_ms, count=count)
        if not messages:
            messages = self._queue.read_new(count=count, block_ms=block_ms)
        sent = retried = uncertain = failed = skipped = 0
        for message in messages:
            outcome = self.process_message(message)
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
        )

    def process_message(self, message: DeliveryQueueMessage) -> DeliveryTaskStatus:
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
            )
            if task is None:
                self._ack(message)
                return DeliveryTaskStatus.skipped
            if task.redis_message_id and task.redis_message_id != message.message_id:
                self._ack(message)
                return DeliveryTaskStatus.skipped
            if task.status in {
                DeliveryTaskStatus.sent,
                DeliveryTaskStatus.failed,
                DeliveryTaskStatus.skipped,
                DeliveryTaskStatus.uncertain,
            }:
                self._ack(message)
                return task.status
            if task.status == DeliveryTaskStatus.processing:
                if not message.reclaimed:
                    return task.status
                task.status = DeliveryTaskStatus.uncertain
                task.last_error_code = "worker_reclaimed_processing_task"
                task.next_attempt_at = None
                db.commit()
                self._ack(message)
                return task.status
            if task.next_attempt_at and normalized_utc(task.next_attempt_at) > datetime.now(timezone.utc):
                task.enqueued_at = None
                task.redis_message_id = None
                db.commit()
                self._ack(message)
                return DeliveryTaskStatus.queued
            if task.subscription is None or task.subscription.status != SubscriptionStatus.active:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "subscription_not_active"
                task.next_attempt_at = None
                db.commit()
                self._ack(message)
                return task.status
            if task.channel.status != ChannelStatus.active or not task.channel.bot_can_post:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "channel_not_publishable"
                task.next_attempt_at = None
                db.commit()
                self._ack(message)
                return task.status

            payload = self._build_payload(task)
            task.status = DeliveryTaskStatus.processing
            task.attempt_count += 1
            task.last_error_code = None
            task.next_attempt_at = None
            db.commit()
            task_id = task.id
            attempt_count = task.attempt_count

        try:
            with ExitStack() as files:
                try:
                    prepared = files.enter_context(prepare_media(payload, self._media_cache))
                except MediaPreparationError as exc:
                    if self._metrics is not None:
                        self._metrics.record([('media_failure',1)])
                    if exc.retryable and attempt_count < self._max_attempts:
                        return self._schedule_retry(message, task_id, attempt_count, exc.code)
                    if not payload.text_chunks:
                        return self._final_failure(message, task_id, exc.code)
                    # No Telegram request has started; a text fallback cannot duplicate media.
                    payload = replace(payload, media=())
                    text_result = self._send_text_only(task_id, payload)
                    result = SendResult(text_result.message_id, f"{exc.code}_fallback")
                else:
                    result = self._send(task_id, prepared)
        except TelegramApiError as exc:
            return self._handle_telegram_error(message, task_id, attempt_count, payload, exc)
        except Exception:
            self._logger.exception("delivery task result uncertain task_id=%s", task_id)
            return self._mark_uncertain(message, task_id, "delivery_result_uncertain")

        with self._session_factory() as db:
            task = db.get(DeliveryTask, task_id)
            if task is not None:
                task.status = DeliveryTaskStatus.sent
                task.sent_at = datetime.now(timezone.utc)
                task.telegram_message_id = result.message_id
                task.last_error_code = result.warning_code
                task.next_attempt_at = None
                db.commit()
        self._record_sent_metrics(task_id)
        self._ack(message)
        return DeliveryTaskStatus.sent

    def _handle_telegram_error(
        self,
        message: DeliveryQueueMessage,
        task_id: str,
        attempt_count: int,
        payload: DeliveryPayload,
        exc: TelegramApiError,
    ) -> DeliveryTaskStatus:
        error_code = self._error_code(exc)
        with self._session_factory() as db:
            task = db.get(DeliveryTask, task_id)
            partial_delivery = task is not None and task.telegram_message_id is not None
        if partial_delivery or exc.error_code is None or exc.error_code >= 500:
            return self._mark_uncertain(
                message,
                task_id,
                error_code,
                permission_lost=self._is_permission_error(exc),
            )
        if exc.error_code == 400 and payload.media and payload.text_chunks and not self._is_permission_error(exc):
            try:
                result = self._send_text_only(task_id, payload)
            except TelegramApiError as fallback_exc:
                with self._session_factory() as db:
                    task = db.get(DeliveryTask, task_id)
                    fallback_partial = task is not None and task.telegram_message_id is not None
                if (
                    fallback_partial
                    or fallback_exc.error_code is None
                    or fallback_exc.error_code >= 500
                ):
                    return self._mark_uncertain(
                        message,
                        task_id,
                        self._error_code(fallback_exc),
                        permission_lost=self._is_permission_error(fallback_exc),
                    )
                if fallback_exc.error_code == 429:
                    return self._schedule_retry(
                        message,
                        task_id,
                        attempt_count,
                        self._error_code(fallback_exc),
                        retry_after=fallback_exc.retry_after,
                    )
                return self._final_failure(message, task_id, self._error_code(fallback_exc), fallback_exc)
            with self._session_factory() as db:
                task = db.get(DeliveryTask, task_id)
                if task is not None:
                    task.status = DeliveryTaskStatus.sent
                    task.sent_at = datetime.now(timezone.utc)
                    task.telegram_message_id = result.message_id
                    task.last_error_code = "telegram_media_fallback"
                    task.next_attempt_at = None
                    db.commit()
            self._record_sent_metrics(task_id)
            self._ack(message)
            return DeliveryTaskStatus.sent
        if exc.error_code is not None and 400 <= exc.error_code < 500 and exc.error_code != 429:
            return self._final_failure(message, task_id, error_code, exc)
        return self._schedule_retry(
            message,
            task_id,
            attempt_count,
            error_code,
            retry_after=exc.retry_after,
        )

    def _final_failure(
        self,
        message: DeliveryQueueMessage,
        task_id: str,
        error_code: str,
        exc: TelegramApiError | None = None,
    ) -> DeliveryTaskStatus:
        notifications: list[tuple[int, str]] = []
        with self._session_factory() as db:
            lock_delivery_channel(db, task_id)
            task = db.get(DeliveryTask, task_id)
            if task is not None:
                task.status = DeliveryTaskStatus.failed
                task.last_error_code = error_code
                task.next_attempt_at = None
                if exc is not None and self._is_permission_error(exc):
                    notifications = self._mark_channel_permission_lost(db, task.channel)
                db.commit()
        self._ack(message)
        for telegram_user_id, text in notifications:
            try:
                self._api.call("sendMessage", chat_id=telegram_user_id, text=text)
            except TelegramApiError as notification_exc:
                self._logger.warning(
                    "delivery permission notification failed code=%s",
                    notification_exc.error_code,
                )
        return DeliveryTaskStatus.failed

    def _schedule_retry(
        self,
        message: DeliveryQueueMessage,
        task_id: str,
        attempt_count: int,
        error_code: str,
        *,
        retry_after: int | None = None,
    ) -> DeliveryTaskStatus:
        with self._session_factory() as db:
            lock_delivery_channel(db, task_id)
            task = db.get(DeliveryTask, task_id)
            if task is None:
                self._ack(message)
                return DeliveryTaskStatus.skipped
            if task.channel.status == ChannelStatus.disabled:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "channel_disconnected"
                task.next_attempt_at = None
                db.commit()
                self._ack(message)
                return DeliveryTaskStatus.skipped
            if task.subscription is None or task.subscription.status != SubscriptionStatus.active:
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "subscription_not_active"
                task.next_attempt_at = None
                db.commit()
                self._ack(message)
                return DeliveryTaskStatus.skipped
            if attempt_count >= self._max_attempts:
                task.status = DeliveryTaskStatus.failed
                task.last_error_code = error_code
                task.next_attempt_at = None
                db.commit()
                self._ack(message)
                return DeliveryTaskStatus.failed
            delay = retry_after or min(self._retry_base_seconds * (2 ** max(attempt_count - 1, 0)), 3600)
            task.status = DeliveryTaskStatus.queued
            task.last_error_code = error_code
            task.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
            task.enqueued_at = None
            task.redis_message_id = None
            db.commit()
        self._ack(message)
        return DeliveryTaskStatus.queued

    def _record_sent_metrics(self, task_id):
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
            self._metrics.record(workspace_values=[(workspace_id,'sent',1)],latency={'delivery_latency':latency})
        except Exception:
            pass

    def _send(self, task_id: str, payload: DeliveryPayload) -> SendResult:
        return MessageSender(self._api, metrics=self._metrics).send(payload, lambda message_id: self._record_primary_message(task_id, message_id))

    def _send_text_only(self, task_id: str, payload: DeliveryPayload) -> SendResult:
        return MessageSender(self._api, metrics=self._metrics).send_text_only(payload, lambda message_id: self._record_primary_message(task_id, message_id))

    def _record_primary_message(self, task_id: str, message_id: int) -> None:
        with self._session_factory() as db:
            task = db.get(DeliveryTask, task_id)
            if task is not None and task.telegram_message_id is None:
                task.telegram_message_id = message_id
                db.commit()

    @staticmethod
    def _build_payload(task: DeliveryTask) -> DeliveryPayload:
        channel: TelegramChannel = task.channel
        post: XPost = task.post
        post_url = f"https://x.com/{post.source.username}/status/{post.x_post_id}"
        media = tuple(
            DeliveryMedia(
                media_type={"video": "video", "animated_gif": "animation"}.get(item.media_type, "photo"),
                url=item.url,
            )
            for item in sorted(post.media, key=lambda media_item: media_item.position)
            if task.include_images and item.media_type in {"photo", "video", "animated_gif"} and item.url
        )
        return DeliveryPayload(
            chat_id=int(channel.telegram_chat_id),
            text_chunks=split_text(delivery_text(post.text, post.media_short_urls), TELEGRAM_TEXT_LIMIT),
            post_url=post_url,
            reply_markup={"inline_keyboard": [[{"text": "在 X 查看原帖", "url": post_url}]]},
            media=media,
            template_layout=task.template_layout,
            author_label=f"{post.source.display_name} · X / {post.source.username}",
        )

    def _mark_uncertain(
        self,
        message: DeliveryQueueMessage,
        task_id: str,
        error_code: str,
        *,
        permission_lost: bool = False,
    ) -> DeliveryTaskStatus:
        notifications: list[tuple[int, str]] = []
        with self._session_factory() as db:
            lock_delivery_channel(db, task_id)
            task = db.get(DeliveryTask, task_id)
            if task is not None:
                task.status = DeliveryTaskStatus.uncertain
                task.last_error_code = error_code
                task.next_attempt_at = None
                if permission_lost:
                    notifications = self._mark_channel_permission_lost(db, task.channel)
                db.commit()
        self._ack(message)
        for telegram_user_id, text in notifications:
            try:
                self._api.call("sendMessage", chat_id=telegram_user_id, text=text)
            except TelegramApiError as notification_exc:
                self._logger.warning(
                    "delivery permission notification failed code=%s",
                    notification_exc.error_code,
                )
        return DeliveryTaskStatus.uncertain

    @staticmethod
    def _is_permission_error(exc: TelegramApiError) -> bool:
        return is_permission_error(exc)

    def _mark_channel_permission_lost(self, db: Session, channel: TelegramChannel) -> list[tuple[int, str]]:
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
        text = f"频道“{channel.title}”的发布权限已丢失，相关规则已暂停。请重新授予 Bot 发布消息权限。"
        rows = db.execute(
            select(TelegramUser.telegram_id)
            .join(ChannelAuthorization, ChannelAuthorization.telegram_user_id == TelegramUser.id)
            .where(ChannelAuthorization.channel_id == channel.id)
        ).all()
        return [(int(row[0]), text) for row in rows]

    def _ack(self, message: DeliveryQueueMessage) -> None:
        try:
            self._queue.ack(message)
        except DeliveryQueueError:
            self._logger.warning("delivery queue ack deferred message_id=%s", message.message_id)

    @staticmethod
    def _error_code(exc: TelegramApiError) -> str:
        if exc.error_code is None:
            return "telegram_network_uncertain"
        return f"telegram_{exc.error_code}"


def normalized_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

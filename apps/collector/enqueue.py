from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus
from apps.delivery_queue import DeliveryQueue, DeliveryQueueError
from apps.runtime_guard import log_skip


class DeliveryTaskEnqueuer:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        queue: DeliveryQueue,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._queue = queue
        self._logger = logger or logging.getLogger("x-collector")
        self._repair_cursor: str | None = None

    def enqueue(self, task_ids: Iterable[str]) -> int:
        return self._enqueue(task_ids, repair=False)

    def _enqueue(self, task_ids: Iterable[str], *, repair: bool) -> int:
        enqueued = 0
        started = time.monotonic()
        for task_id in task_ids:
            try:
                enqueued += self._enqueue_one(task_id, repair=repair)
            except DeliveryQueueError:
                log_skip(self._logger, "queue.enqueue", "queue_unavailable", task_id=task_id)
                # A down Redis instance must not cost one socket timeout per row.
                if time.monotonic() - started >= 2:
                    break
            except Exception:
                log_skip(self._logger, "queue.enqueue", "enqueue_deferred", task_id=task_id)
        return enqueued

    @staticmethod
    def _due(now: datetime):
        return (
            DeliveryTask.status == DeliveryTaskStatus.queued,
            or_(DeliveryTask.next_attempt_at.is_(None), DeliveryTask.next_attempt_at <= now),
        )

    def _enqueue_one(self, task_id: str, *, repair: bool) -> int:
        # Never hold a transaction across Redis I/O. A fast consumer may finish,
        # change the retry window or release the dedupe key before this returns.
        with self._session_factory() as db:
            row = db.execute(
                select(
                    DeliveryTask.attempt_count, DeliveryTask.redis_message_id,
                    DeliveryTask.enqueued_at, DeliveryTask.reviewed_at,
                ).where(DeliveryTask.id == task_id, *self._due(datetime.now(timezone.utc)))
            ).one_or_none()
        if row is None or (row.enqueued_at is not None) != repair:
            return 0
        reconcile = getattr(self._queue, "reconcile", None)
        if repair and callable(reconcile):
            message_id = reconcile(task_id, row.redis_message_id)
            if message_id == row.redis_message_id:
                return 0
        else:
            message_id = self._queue.enqueue(task_id)
        now = datetime.now(timezone.utc)
        with self._session_factory() as db:
            changed = db.execute(
                update(DeliveryTask)
                .where(
                    DeliveryTask.id == task_id, *self._due(now),
                    DeliveryTask.attempt_count == row.attempt_count,
                    DeliveryTask.redis_message_id == row.redis_message_id,
                    DeliveryTask.reviewed_at == row.reviewed_at,
                    DeliveryTask.enqueued_at == row.enqueued_at,
                )
                .values(redis_message_id=message_id, enqueued_at=now)
            ).rowcount
            db.commit()
        return int(changed == 1)

    def enqueue_pending(self, *, limit: int = 200) -> int:
        now = datetime.now(timezone.utc)
        with self._session_factory() as db:
            due = select(DeliveryTask.id).where(*self._due(now))
            task_ids = list(
                db.scalars(
                    due.where(DeliveryTask.enqueued_at.is_(None))
                    .order_by(DeliveryTask.created_at, DeliveryTask.id)
                    .limit(limit)
                )
            )
            # Rotate independently of new arrivals. A healthy prefix of a long
            # stream must never keep a missing entry at the tail from repair.
            repair = due.where(DeliveryTask.enqueued_at.is_not(None))
            if not callable(getattr(self._queue, "reconcile", None)):
                repair = repair.where(DeliveryTask.enqueued_at <= now - timedelta(minutes=1))
            if self._repair_cursor:
                repair = repair.where(DeliveryTask.id > self._repair_cursor)
            old_ids = list(db.scalars(repair.order_by(DeliveryTask.id).limit(limit)))
            self._repair_cursor = old_ids[-1] if old_ids and len(old_ids) == limit else None
        return self.enqueue(task_ids) + self._enqueue(old_ids, repair=True)

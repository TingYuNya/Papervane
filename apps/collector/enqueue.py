from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus
from apps.delivery_queue import DeliveryQueue, DeliveryQueueError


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

    def enqueue(self, task_ids: Iterable[str]) -> int:
        enqueued = 0
        for task_id in task_ids:
            with self._session_factory() as db:
                task = db.get(DeliveryTask, task_id)
                if task is None or task.status != DeliveryTaskStatus.queued or task.enqueued_at is not None:
                    continue
                try:
                    message_id = self._queue.enqueue(task_id)
                except DeliveryQueueError:
                    self._logger.warning("delivery task enqueue deferred task_id=%s", task_id)
                    continue
                task.redis_message_id = message_id
                task.enqueued_at = datetime.now(timezone.utc)
                db.commit()
                enqueued += 1
        return enqueued

    def enqueue_pending(self, *, limit: int = 200) -> int:
        now = datetime.now(timezone.utc)
        with self._session_factory() as db:
            task_ids = list(
                db.scalars(
                    select(DeliveryTask.id)
                    .where(
                        DeliveryTask.status == DeliveryTaskStatus.queued,
                        DeliveryTask.enqueued_at.is_(None),
                        or_(DeliveryTask.next_attempt_at.is_(None), DeliveryTask.next_attempt_at <= now),
                    )
                    .order_by(DeliveryTask.created_at, DeliveryTask.id)
                    .limit(limit)
                )
            )
        return self.enqueue(task_ids)

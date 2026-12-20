from __future__ import annotations

from apps.credential_health import CredentialObserver
from apps.metrics import MetricRecorder

import logging
import signal
import socket
import time
from types import FrameType

from apps.api.app.config import Settings
from apps.api.app.db import Database
from apps.bot.telegram_api import TelegramApi
from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.delivery_queue import DeliveryQueueError, RedisDeliveryQueue, RedisDeliveryQueueConsumer
from apps.runtime_guard import log_skip
from apps.telemetry import Telemetry

from .service import DeliveryWorkerService
from apps.notifications.service import configuration_status
from .media import MediaCache


def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger = logging.getLogger("delivery-worker")
    settings = Settings()
    if not settings.telegram_bot_token:
        logger.info("delivery-worker started with state=configuration_pending")
        return
    database = Database(settings.database_url)
    metrics = MetricRecorder(database.session_factory)
    queue = RedisDeliveryQueueConsumer(
        settings.redis_url,
        stream_name=settings.delivery_queue_stream,
        group_name=settings.delivery_worker_group,
        consumer_name=settings.delivery_worker_consumer_name or socket.gethostname(),
        block_ms=settings.delivery_worker_block_ms,
    )
    producer = RedisDeliveryQueue(settings.redis_url, stream_name=settings.delivery_queue_stream)
    service = DeliveryWorkerService(
        database.session_factory,
        queue,
        TelegramApi(settings.telegram_bot_token, credential_observer=CredentialObserver(database.session_factory, "telegram", settings.telegram_bot_token), timeout_seconds=settings.delivery_worker_telegram_timeout_seconds),
        managed_channel_alerts=settings.channel_alerts_enabled and configuration_status(settings) == "ready",
        bot_username=settings.telegram_bot_username,
        metrics=metrics,
        media_cache=MediaCache(
            settings.media_cache_dir,
            ttl_seconds=settings.media_cache_ttl_seconds,
            max_bytes=settings.media_cache_max_bytes,
            download_timeout_seconds=settings.media_download_timeout_seconds,
        ),
        enqueuer=DeliveryTaskEnqueuer(database.session_factory, producer, logger=logger),
        max_attempts=settings.delivery_worker_max_attempts,
        retry_base_seconds=settings.delivery_worker_retry_base_seconds,
        delivery_task_timeout_seconds=settings.delivery_task_timeout_seconds,
        logger=logger,
    )
    running = True

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    telemetry = Telemetry(settings.redis_url, stream_name=settings.delivery_queue_stream, group_name=settings.delivery_worker_group)
    telemetry.start_worker()
    try:
        initialized = False
        while running:
            try:
                if not initialized:
                    service.initialize()
                    initialized = True
                    logger.info("delivery-worker ready")
                telemetry.phase('polling')
                result = service.run_once(
                    count=settings.delivery_worker_batch_size,
                    block_ms=settings.delivery_worker_block_ms,
                    reclaim_idle_ms=settings.delivery_worker_reclaim_idle_ms,
                )
                if getattr(result, "ack_deferred", False):
                    telemetry.worker_queue_error()
                else:
                    telemetry.worker_cycle_completed()
                if result.processed:
                    logger.info(
                        "delivery-worker cycle processed=%s sent=%s retried=%s uncertain=%s failed=%s skipped=%s",
                        result.processed,
                        result.sent,
                        result.retried,
                        result.uncertain,
                        result.failed,
                        result.skipped,
                    )
            except DeliveryQueueError:
                initialized = False
                telemetry.worker_queue_error()
                log_skip(logger, "worker.cycle", "queue_error")
                time.sleep(3)
            except Exception:
                log_skip(logger, "worker.cycle", "cycle_failed")
                time.sleep(3)
    finally:
        telemetry.close()
        queue.close()
        producer.close()
        metrics.close()
        database.dispose()
        logger.info("delivery-worker stopped")


if __name__ == "__main__":
    main()

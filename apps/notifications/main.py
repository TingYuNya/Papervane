from apps.credential_health import CredentialObserver
"""Independent operational alert scanner; disabled until explicitly configured."""
import logging
import signal
import threading
from types import FrameType

from apps.api.app.config import Settings
from apps.api.app.db import Database
from apps.bot.telegram_api import TelegramApi
from apps.telemetry import Telemetry

from .service import AlertNotificationService, configuration_status


def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger = logging.getLogger("operational-notifications")
    settings = Settings()
    status = configuration_status(settings)
    if status == "disabled":
        logger.info("operational-notifications state=disabled")
        return
    if status != "ready":
        logger.warning("operational-notifications state=configuration_pending")
        return
    stopping = threading.Event()

    def stop(_signum: int, _frame: FrameType | None) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    database = Database(settings.database_url)
    telemetry = Telemetry(settings.redis_url, stream_name=settings.delivery_queue_stream, group_name=settings.delivery_worker_group)
    service = AlertNotificationService(
        database.session_factory, telemetry,
        TelegramApi(settings.telegram_bot_token, credential_observer=CredentialObserver(database.session_factory, "telegram", settings.telegram_bot_token), timeout_seconds=settings.delivery_worker_telegram_timeout_seconds),
        enabled=settings.operational_alerts_enabled, channel_alerts_enabled=settings.channel_alerts_enabled, recipient_ids=settings.alert_recipient_ids,
        web_app_url=settings.telegram_web_app_url, batch_size=settings.operational_alerts_batch_size,
        should_stop=stopping.is_set, credential_settings=settings,
    )
    try:
        logger.info("operational-notifications state=started")
        while not stopping.is_set():
            try:
                service.run_once()
            except Exception:
                logger.warning("operational-notifications code=scan_failed")
            stopping.wait(settings.operational_alerts_interval_seconds)
    finally:
        telemetry.close()
        database.dispose()
        logger.info("operational-notifications state=stopped")


if __name__ == "__main__":
    main()

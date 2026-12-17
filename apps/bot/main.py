from apps.credential_health import CredentialObserver
import logging
import signal
import time
from types import FrameType

from apps.api.app.config import Settings
from apps.api.app.db import Database

from .service import BotService
from .telegram_api import TelegramApi, TelegramApiError


def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger = logging.getLogger("telegram-bot")
    settings = Settings()
    if not settings.telegram_bot_token:
        logger.info("telegram-bot started with state=configuration_pending")
        return
    database = Database(settings.database_url)
    api = TelegramApi(settings.telegram_bot_token, credential_observer=CredentialObserver(database.session_factory, "telegram", settings.telegram_bot_token), timeout_seconds=settings.telegram_poll_timeout_seconds + 10)
    service = BotService(settings, database, api)
    running = True

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    backoff_seconds = 1
    try:
        service.initialize()
        logger.info("telegram-bot started username=@%s", service.bot_username)
        while running:
            try:
                service.poll_once()
                backoff_seconds = 1
            except TelegramApiError as exc:
                delay = exc.retry_after or backoff_seconds
                logger.warning("poll failed method=%s code=%s backoff_seconds=%s", exc.method, exc.error_code, delay)
                time.sleep(delay)
                if exc.retry_after is None:
                    backoff_seconds = min(backoff_seconds * 2, 60)
            except Exception:
                logger.exception("bot loop failed")
                time.sleep(3)
    finally:
        database.dispose()
        logger.info("telegram-bot stopped")


if __name__ == "__main__":
    main()

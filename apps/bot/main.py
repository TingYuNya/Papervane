from apps.credential_health import CredentialObserver
import logging
import signal
import time
from types import FrameType

from apps.api.app.config import get_settings

from .service import BotService
from .telegram_api import TelegramApi, TelegramApiError


def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger = logging.getLogger("telegram-bot")
    try:
        run_bot(logger)
    except Exception as exc:
        logger.error("bot startup failed type=%s", type(exc).__name__)
        raise SystemExit(1) from None


def run_bot(logger: logging.Logger) -> None:
    settings = get_settings()
    if not settings.telegram_bot_token:
        logger.info("telegram-bot started with state=configuration_pending")
        return
    if not settings.telegram_required_channel_id or not settings.telegram_required_group_id:
        logger.error("缺少必加频道或群聊 ID，请配置 TELEGRAM_REQUIRED_CHANNEL_ID 和 TELEGRAM_REQUIRED_GROUP_ID")
        raise SystemExit(1)
    from apps.api.app.main import app
    database = app.state.database
    api = TelegramApi(settings.telegram_bot_token,
        credential_observer=CredentialObserver(database.session_factory, "telegram", settings.telegram_bot_token),
        timeout_seconds=settings.telegram_poll_timeout_seconds + 10, short_timeout_seconds=10)
    service = BotService(settings, database, api, application=app)
    running = True

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    backoff_seconds = 1
    try:
        service.initialize()
        service.configure_menu()
        service.console.start()
        logger.info("telegram-bot started")
        while running:
            try:
                service.poll_once()
                backoff_seconds = 1
            except TelegramApiError as exc:
                delay = exc.retry_after if type(exc.retry_after) is int and exc.retry_after > 0 else backoff_seconds
                logger.warning("poll failed code=%s backoff_seconds=%s",
                               exc.error_code if type(exc.error_code) is int else "network", delay)
                time.sleep(delay)
                if exc.retry_after is None:
                    backoff_seconds = min(backoff_seconds * 2, 60)
            except Exception as exc:
                logger.error("bot loop failed type=%s", type(exc).__name__)
                time.sleep(3)
    finally:
        service.console.close()
        app.state.close_resources()
        logger.info("telegram-bot stopped")


if __name__ == "__main__":
    main()

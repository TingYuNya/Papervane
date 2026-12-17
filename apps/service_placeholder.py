import logging
import os
import signal
import time
from types import FrameType


def run(service_name: str, required_env: str) -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger(service_name)
    running = True

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    configured = bool(os.getenv(required_env))
    state = "configured_not_verified" if configured else "configuration_pending"
    logger.info("%s started with state=%s", service_name, state)
    while running:
        time.sleep(5)
    logger.info("%s stopped", service_name)

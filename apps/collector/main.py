from __future__ import annotations

import hashlib
import hmac
import logging
import signal
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from functools import wraps

from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.app.auth.service import formal_workspace
from apps.api.app.config import Settings, get_settings
from apps.api.app.credentials import CredentialUnavailable, credential_cipher, resolve_workspace_x_token
from apps.api.app.db import Database, Workspace, WorkspaceXCredential
from apps.credential_health import CredentialObserver
from apps.delivery_queue import RedisDeliveryQueue
from apps.metrics import MetricRecorder
from apps.platform_policy import XRequestBudget
from apps.runtime_guard import log_skip
from apps.telemetry import Telemetry
from apps.x_api import XApi, XApiError

from .service import CollectorService


def build_public_x_provider(settings: Settings, *, observer=None, budget=None):
    from apps.x_providers import build_public_x_provider as _build_public_x_provider

    return _build_public_x_provider(settings, observer=observer, budget=budget)


def _valid_token(token, key, fingerprint):
    if (not key or not token or not token.isascii() or not token.isprintable()
            or any(c.isspace() for c in token)):
        return False
    expected = hmac.new(key.encode("ascii"), token.encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, fingerprint)


def valid_credentialed_workspace_ids(db: Session, encryption_key: str | None) -> set[str]:
    if not encryption_key:
        return set()
    try:
        cipher = credential_cipher(encryption_key)
    except CredentialUnavailable:
        return set()
    rows = db.execute(select(WorkspaceXCredential.workspace_id, WorkspaceXCredential.encrypted_token,
                             WorkspaceXCredential.token_fingerprint)).all()
    covered: set[str] = set()
    for workspace_id, encrypted_token, fingerprint in rows:
        try:
            token = cipher.decrypt(encrypted_token.encode("ascii")).decode("utf-8")
            if _valid_token(token, encryption_key, fingerprint):
                covered.add(workspace_id)
        except (InvalidToken, UnicodeError, TypeError, AttributeError):
            # Rechecked frequently, including between pages. Never log credentials.
            logging.getLogger("x-collector").debug("event=skip stage=credential reason=invalid_record")
    return covered


@dataclass
class WorkspaceWorker:
    fingerprint: str
    stop_event: threading.Event
    thread: threading.Thread
    epoch: str | None = None


def _join(thread: threading.Thread, timeout: float) -> None:
    if hasattr(thread, "is_alive"):
        thread.join(timeout=max(0.0, timeout))
    else:
        thread.join()


def _retry_delay(backoff: int, exc: XApiError) -> int:
    seconds = exc.retry_after if type(exc.retry_after) is int else 0
    return min(86400, max(backoff, seconds))


def _guard_thread(func):
    """Thread startup or cleanup can fail before the cycle logger is active."""
    @wraps(func)
    def guarded(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            log_skip(logging.getLogger("x-collector"), "collector.supervisor", "worker_failed")
            if threading.current_thread() is threading.main_thread():
                raise SystemExit(1) from None
    return guarded


@_guard_thread
def run_workspace(
    database: Database,
    settings: Settings,
    workspace_id: str | None,
    token: str,
    stopped: threading.Event,
    logger: logging.Logger,
    credential_fingerprint: str | None = None,
    credential_epoch: str | None = None,
) -> None:
    with ExitStack() as cleanup:
        queue = RedisDeliveryQueue(settings.redis_url, stream_name=settings.delivery_queue_stream)
        cleanup.callback(queue.close)
        metrics = MetricRecorder(database.session_factory)
        cleanup.callback(metrics.close)
        telemetry = Telemetry(settings.redis_url, stream_name=settings.delivery_queue_stream, group_name=settings.delivery_worker_group)
        cleanup.callback(telemetry.close)
        telemetry.start_collector(workspace_id=workspace_id)
        credential_observer = (CredentialObserver(
            database.session_factory, "x", token,
            credential_fingerprint=credential_fingerprint if workspace_id else None,
        ) if workspace_id is None or credential_fingerprint else None)
        if credential_observer is not None and credential_observer.engine is not None:
            cleanup.callback(credential_observer.engine.dispose)
        service = CollectorService(
            database.session_factory,
            XApi(token, timeout_seconds=settings.x_api_timeout_seconds, observer=telemetry.observe,
                credential_observer=credential_observer, budget=XRequestBudget(database.session_factory)),
            workspace_id=workspace_id,
            credential_fingerprint=credential_fingerprint if workspace_id else None,
            **({"credential_epoch": credential_epoch} if credential_epoch else {}),
            stop_event=stopped,
            queue=queue, metrics=metrics,
            compensation_max_pages=settings.x_compensation_max_pages,
            collector_source_timeout_seconds=getattr(settings, "collector_source_timeout_seconds", 75),
            enqueue_batch_size=settings.delivery_enqueue_batch_size,
            logger=logger,
        )
        backoff_seconds = 1
        while not stopped.is_set():
            try:
                telemetry.phase("maintenance")
                result = service.run_once()
                logger.info(
                    "x-collector maintenance sources_verified=%s sources_invalid=%s "
                    "sources_deferred=%s rules_desired=%s rules_created=%s rules_deleted=%s "
                    "rules_adopted=%s compensated_posts=%s tasks_enqueued=%s",
                    result.sources.verified,
                    result.sources.invalid,
                    result.sources.deferred,
                    result.rules.desired,
                    result.rules.created,
                    result.rules.deleted,
                    result.rules.adopted,
                    result.compensated_posts,
                    result.tasks_enqueued,
                )
                if result.rules.desired == 0:
                    backoff_seconds = 1
                    telemetry.phase("idle_no_rules")
                    stopped.wait(settings.x_stream_rule_sync_interval_seconds)
                    continue
                telemetry.phase("streaming")
                ingested = service.consume_stream(
                    stopped,
                    connection_seconds=settings.x_stream_connection_seconds,
                )
                logger.info("x-collector stream cycle completed ingested_posts=%s", ingested)
                backoff_seconds = 1
            except XApiError as exc:
                wait_seconds = _retry_delay(backoff_seconds, exc)
                telemetry.phase("backoff")
                reason = "credential_rejected" if exc.status_code == 401 else "upstream_failure"
                log_skip(logger, "collector.cycle", reason, source_id=workspace_id)
                stopped.wait(wait_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
            except Exception:
                telemetry.observe("collector_error")
                telemetry.phase("backoff")
                log_skip(logger, "collector.cycle", "cycle_failed", source_id=workspace_id)
                stopped.wait(backoff_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
    logger.info("x-collector workspace stopped")


class WorkspaceCollectorSupervisor:
    def __init__(self, database: Database, settings: Settings, logger: logging.Logger) -> None:
        self._database = database
        self._settings = settings
        self._logger = logger
        self._workers: dict[str | None, WorkspaceWorker] = {}
        self._unavailable: dict[str, tuple[str, float]] = {}

    def refresh(self) -> None:
        with self._database.session_factory() as db:
            credentials = {
                key: (fingerprint, epoch)
                for key, fingerprint, epoch in db.execute(select(
                    WorkspaceXCredential.workspace_id, WorkspaceXCredential.token_fingerprint, WorkspaceXCredential.epoch,
                ).where(WorkspaceXCredential.workspace_id.in_(select(Workspace.id).where(formal_workspace()))))
            }

        for workspace_id, worker in list(self._workers.items()):
            if credentials.get(workspace_id) != (worker.fingerprint, worker.epoch):
                worker.stop_event.set()
            if not worker.thread.is_alive():
                worker.thread.join()
                del self._workers[workspace_id]

        for workspace_id, (fingerprint, epoch) in credentials.items():
            if workspace_id in self._workers:
                continue
            failed = self._unavailable.get(workspace_id)
            if failed and failed[0] == epoch and time.monotonic() < failed[1]:
                continue
            try:
                with self._database.session_factory() as db:
                    row = db.get(WorkspaceXCredential, workspace_id)
                    if row is None or row.token_fingerprint != fingerprint or not epoch or row.epoch != epoch:
                        continue
                    token = resolve_workspace_x_token(db, workspace_id, self._settings.credential_encryption_key)
                    if not _valid_token(token, self._settings.credential_encryption_key, fingerprint):
                        raise CredentialUnavailable("凭据校验不匹配")
            except Exception:
                self._unavailable[workspace_id] = (epoch, time.monotonic() + 60)
                log_skip(self._logger, "collector.supervisor", "credential_unavailable", source_id=workspace_id)
                continue
            stopped = threading.Event()
            thread = threading.Thread(
                target=run_workspace,
                args=(self._database, self._settings, workspace_id, token, stopped, self._logger, fingerprint, epoch),
                name="x-collector-workspace",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                log_skip(self._logger, "collector.supervisor", "start_failed", source_id=workspace_id)
                continue
            self._workers[workspace_id] = WorkspaceWorker(fingerprint, stopped, thread, epoch)
            self._unavailable.pop(workspace_id, None)
            self._logger.info("x-collector workspace started")

        for workspace_id in list(self._unavailable):
            if workspace_id not in credentials or credentials[workspace_id] != self._unavailable[workspace_id][0]:
                del self._unavailable[workspace_id]

    def stop(self) -> None:
        for worker in self._workers.values():
            worker.stop_event.set()
        end = time.monotonic() + 5
        for workspace_id, worker in self._workers.items():
            _join(worker.thread, end - time.monotonic())
            if worker.thread.is_alive():
                log_skip(self._logger, "collector.supervisor", "stop_timeout", source_id=workspace_id)
        self._workers.clear()


@_guard_thread
def run_public_poller(
    database: Database,
    settings: Settings,
    stopped: threading.Event,
    logger: logging.Logger,
    *,
    exclude_credentialed_workspaces: bool = False,
) -> None:
    with ExitStack() as cleanup:
        queue = RedisDeliveryQueue(settings.redis_url, stream_name=settings.delivery_queue_stream)
        cleanup.callback(queue.close)
        metrics = MetricRecorder(database.session_factory)
        cleanup.callback(metrics.close)
        telemetry = Telemetry(settings.redis_url, stream_name=settings.delivery_queue_stream, group_name=settings.delivery_worker_group)
        cleanup.callback(telemetry.close)
        provider_name = getattr(settings, "x_collector_provider", "fxtwitter")
        poll_interval = getattr(settings, "x_poll_interval_seconds", 60)
        poll_delay = getattr(settings, "x_poll_source_delay_seconds", 0.5)
        backoff_seconds = 1
        telemetry.start_collector(mode="polling")
        provider = build_public_x_provider(
            settings,
            observer=telemetry.observe,
            budget=XRequestBudget(database.session_factory),
        )
        excluded_fn = (
            (lambda db: valid_credentialed_workspace_ids(db, settings.credential_encryption_key))
            if exclude_credentialed_workspaces
            else None
        )
        engine = getattr(database, "engine", None)
        service = CollectorService(
            database.session_factory,
            provider,
            workspace_id=None,
            stop_event=stopped,
            queue=queue,
            metrics=metrics,
            compensation_max_pages=settings.x_compensation_max_pages,
            collector_source_timeout_seconds=getattr(settings, "collector_source_timeout_seconds", 75),
            enqueue_batch_size=settings.delivery_enqueue_batch_size,
            poll_source_delay_seconds=poll_delay,
            poll_concurrency=4 if engine is not None and engine.dialect.name == "postgresql" else 1,
            excluded_workspaces_provider=excluded_fn,
            logger=logger,
        )
        while not stopped.is_set():
            try:
                telemetry.phase("polling")
                result = service.run_once()
                if getattr(result, "poll_completed", True):
                    telemetry.collector_poll_completed()
                else:
                    telemetry.observe("collector_error")
                    telemetry.phase("backoff")
                logger.info(
                    "x-collector poll cycle completed provider=%s sources_verified=%s sources_invalid=%s "
                    "sources_deferred=%s active_sources=%s ingested_posts=%s tasks_enqueued=%s",
                    provider_name,
                    result.sources.verified,
                    result.sources.invalid,
                    result.sources.deferred,
                    result.rules.desired,
                    result.compensated_posts,
                    result.tasks_enqueued,
                )
                backoff_seconds = 1
                stopped.wait(poll_interval)
            except XApiError as exc:
                wait_seconds = _retry_delay(backoff_seconds, exc)
                telemetry.phase("backoff")
                log_skip(logger, "collector.poll_cycle", "upstream_failure")
                stopped.wait(wait_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
            except Exception:
                telemetry.observe("collector_error")
                telemetry.phase("backoff")
                log_skip(logger, "collector.poll_cycle", "cycle_failed")
                stopped.wait(backoff_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
    logger.info("x-collector public poller stopped provider=%s", provider_name)


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("x-collector")
    database = Database(settings.database_url)
    stopped = threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    provider = settings.x_collector_provider
    logger.info("x-collector started provider=%s", provider)
    if provider in {"fxtwitter", "rss"}:
        try:
            run_public_poller(database, settings, stopped, logger, exclude_credentialed_workspaces=False)
        finally:
            database.dispose()
            logger.info("x-collector stopped")
        return

    supervisor = WorkspaceCollectorSupervisor(database, settings, logger)
    public_thread: threading.Thread | None = None
    try:
        while not stopped.is_set():
            if provider == "auto" and (public_thread is None or not public_thread.is_alive()):
                public_thread = threading.Thread(
                    target=run_public_poller,
                    args=(database, settings, stopped, logger),
                    kwargs={"exclude_credentialed_workspaces": True},
                    name="x-collector-public-poller",
                    daemon=True,
                )
                try:
                    public_thread.start()
                except Exception:
                    public_thread = None
                    log_skip(logger, "collector.supervisor", "public_start_failed")
            try:
                supervisor.refresh()
            except Exception:
                log_skip(logger, "collector.supervisor", "credential_scan_failed")
            stopped.wait(5)
    finally:
        stopped.set()
        supervisor.stop()
        if public_thread is not None:
            _join(public_thread, 5)
        database.dispose()
        logger.info("x-collector stopped")


if __name__ == "__main__":
    main()

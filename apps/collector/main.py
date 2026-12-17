from __future__ import annotations

import logging
import signal
import threading
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.app.config import Settings, get_settings
from apps.api.app.credentials import CredentialUnavailable, credential_cipher, resolve_workspace_x_token
from apps.api.app.db import Database, WorkspaceXCredential
from apps.credential_health import CredentialObserver
from apps.delivery_queue import RedisDeliveryQueue
from apps.metrics import MetricRecorder
from apps.platform_policy import XRequestBudget
from apps.telemetry import Telemetry
from apps.x_api import XApi, XApiError

from .service import CollectorService


def build_public_x_provider(settings: Settings, *, observer=None, budget=None):
    from apps.x_providers import build_public_x_provider as _build_public_x_provider

    return _build_public_x_provider(settings, observer=observer, budget=budget)


def valid_credentialed_workspace_ids(db: Session, encryption_key: str | None) -> set[str]:
    if not encryption_key:
        return set()
    try:
        cipher = credential_cipher(encryption_key)
    except CredentialUnavailable:
        return set()
    rows = db.execute(select(WorkspaceXCredential.workspace_id, WorkspaceXCredential.encrypted_token)).all()
    covered: set[str] = set()
    for workspace_id, encrypted_token in rows:
        try:
            token = cipher.decrypt(encrypted_token.encode("ascii")).decode("utf-8")
        except Exception:
            continue
        if token:
            covered.add(workspace_id)
    return covered


@dataclass
class WorkspaceWorker:
    fingerprint: str
    stop_event: threading.Event
    thread: threading.Thread


def run_workspace(
    database: Database,
    settings: Settings,
    workspace_id: str | None,
    token: str,
    stopped: threading.Event,
    logger: logging.Logger,
    credential_fingerprint: str | None = None,
) -> None:
    queue = RedisDeliveryQueue(settings.redis_url, stream_name=settings.delivery_queue_stream)
    metrics = MetricRecorder(database.session_factory)
    telemetry = Telemetry(settings.redis_url, stream_name=settings.delivery_queue_stream, group_name=settings.delivery_worker_group)
    telemetry.start_collector()
    credential_observer = (CredentialObserver(database.session_factory, "x", token)
        if workspace_id is None else None)
    service = CollectorService(
        database.session_factory,
        XApi(token, timeout_seconds=settings.x_api_timeout_seconds, observer=telemetry.observe,
            credential_observer=credential_observer, budget=XRequestBudget(database.session_factory)),
        workspace_id=workspace_id,
        credential_fingerprint=credential_fingerprint if workspace_id else None,
        stop_event=stopped,
        queue=queue, metrics=metrics,
        compensation_max_pages=settings.x_compensation_max_pages,
        enqueue_batch_size=settings.delivery_enqueue_batch_size,
        logger=logger,
    )
    backoff_seconds = 1
    try:
        while not stopped.is_set():
            try:
                telemetry.phase("maintenance")
                result = service.run_once()
                logger.info(
                    "x-collector maintenance workspace_id=%s sources_verified=%s sources_invalid=%s "
                    "sources_deferred=%s rules_desired=%s rules_created=%s rules_deleted=%s "
                    "rules_adopted=%s compensated_posts=%s tasks_enqueued=%s",
                    workspace_id,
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
                logger.info("x-collector stream cycle completed workspace_id=%s ingested_posts=%s", workspace_id, ingested)
                backoff_seconds = 1
            except XApiError as exc:
                wait_seconds = max(backoff_seconds, exc.retry_after or 0)
                telemetry.phase("backoff")
                logger.warning(
                    "x-collector cycle deferred workspace_id=%s status=%s title=%s backoff_seconds=%s",
                    workspace_id,
                    exc.status_code,
                    exc.title,
                    wait_seconds,
                )
                stopped.wait(wait_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
            except Exception:
                telemetry.observe("collector_error")
                telemetry.phase("backoff")
                logger.exception("x-collector cycle failed workspace_id=%s", workspace_id)
                stopped.wait(backoff_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
    finally:
        queue.close()
        metrics.close()
        telemetry.close()
        if credential_observer is not None and credential_observer.engine is not None:
            credential_observer.engine.dispose()
        logger.info("x-collector workspace stopped workspace_id=%s", workspace_id)


class WorkspaceCollectorSupervisor:
    def __init__(self, database: Database, settings: Settings, logger: logging.Logger) -> None:
        self._database = database
        self._settings = settings
        self._logger = logger
        self._workers: dict[str | None, WorkspaceWorker] = {}
        self._unavailable: dict[str | None, str] = {}

    def refresh(self) -> None:
        with self._database.session_factory() as db:
            credentials = dict(db.execute(select(WorkspaceXCredential.workspace_id, WorkspaceXCredential.token_fingerprint)).all())

        for workspace_id, worker in list(self._workers.items()):
            if credentials.get(workspace_id) != worker.fingerprint:
                worker.stop_event.set()
            if not worker.thread.is_alive():
                worker.thread.join()
                del self._workers[workspace_id]

        for workspace_id, fingerprint in credentials.items():
            if workspace_id in self._workers or any(
                old_id not in credentials for old_id in self._workers
            ):
                continue
            if self._unavailable.get(workspace_id) == fingerprint:
                continue
            try:
                with self._database.session_factory() as db:
                    token = resolve_workspace_x_token(db, workspace_id, self._settings.credential_encryption_key)
            except CredentialUnavailable as exc:
                self._unavailable[workspace_id] = fingerprint
                self._logger.warning("x-collector credential unavailable workspace_id=%s reason=%s", workspace_id, exc)
                continue
            if token is None:
                continue
            stopped = threading.Event()
            thread = threading.Thread(
                target=run_workspace,
                args=(self._database, self._settings, workspace_id, token, stopped, self._logger, fingerprint),
                name=f"x-collector-{workspace_id}",
                daemon=True,
            )
            self._workers[workspace_id] = WorkspaceWorker(fingerprint, stopped, thread)
            self._unavailable.pop(workspace_id, None)
            thread.start()
            self._logger.info("x-collector workspace started workspace_id=%s", workspace_id)

        for workspace_id in list(self._unavailable):
            if workspace_id not in credentials or credentials[workspace_id] != self._unavailable[workspace_id]:
                del self._unavailable[workspace_id]

    def stop(self) -> None:
        for worker in self._workers.values():
            worker.stop_event.set()
        for worker in self._workers.values():
            worker.thread.join()
        self._workers.clear()



def run_public_poller(
    database: Database,
    settings: Settings,
    stopped: threading.Event,
    logger: logging.Logger,
    *,
    exclude_credentialed_workspaces: bool = False,
) -> None:
    queue = RedisDeliveryQueue(settings.redis_url, stream_name=settings.delivery_queue_stream)
    metrics = MetricRecorder(database.session_factory)
    telemetry = Telemetry(settings.redis_url, stream_name=settings.delivery_queue_stream, group_name=settings.delivery_worker_group)
    provider_name = getattr(settings, "x_collector_provider", "fxtwitter")
    poll_interval = getattr(settings, "x_poll_interval_seconds", 60)
    poll_delay = getattr(settings, "x_poll_source_delay_seconds", 0.5)
    backoff_seconds = 1
    try:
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
        service = CollectorService(
            database.session_factory,
            provider,
            workspace_id=None,
            stop_event=stopped,
            queue=queue,
            metrics=metrics,
            compensation_max_pages=settings.x_compensation_max_pages,
            enqueue_batch_size=settings.delivery_enqueue_batch_size,
            poll_source_delay_seconds=poll_delay,
            excluded_workspaces_provider=excluded_fn,
            logger=logger,
        )
        while not stopped.is_set():
            try:
                telemetry.phase("polling")
                result = service.run_once()
                telemetry.collector_poll_completed()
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
                wait_seconds = max(backoff_seconds, exc.retry_after or 0)
                telemetry.phase("backoff")
                logger.warning(
                    "x-collector poll cycle deferred provider=%s status=%s title=%s backoff_seconds=%s",
                    provider_name,
                    exc.status_code,
                    exc.title,
                    wait_seconds,
                )
                stopped.wait(wait_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
            except Exception:
                telemetry.observe("collector_error")
                telemetry.phase("backoff")
                logger.exception("x-collector poll cycle failed provider=%s", provider_name)
                stopped.wait(backoff_seconds)
                backoff_seconds = min(backoff_seconds * 2, 60)
    finally:
        queue.close()
        metrics.close()
        telemetry.close()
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
    if provider == "auto":
        public_thread = threading.Thread(
            target=run_public_poller,
            args=(database, settings, stopped, logger),
            kwargs={"exclude_credentialed_workspaces": True},
            name="x-collector-public-poller",
            daemon=True,
        )
        public_thread.start()
    try:
        while not stopped.is_set():
            try:
                supervisor.refresh()
            except Exception:
                logger.exception("x-collector credential scan failed")
            stopped.wait(5)
    finally:
        stopped.set()
        supervisor.stop()
        if public_thread is not None:
            public_thread.join()
        database.dispose()
        logger.info("x-collector stopped")


if __name__ == "__main__":
    main()

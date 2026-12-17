from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from threading import Event

from sqlalchemy import and_, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apps.api.app.db import (ChannelStatus, Subscription, SubscriptionStatus, TelegramChannel,
                             WorkspaceSourceStatus, WorkspaceXSource, XSource, XSourceStatus)
from apps.api.app.auth.session import normalized_utc
from apps.delivery_queue import DeliveryQueue
from apps.x_api import XApi, XApiError, XPostEnvelope
from apps.x_sources import apply_verified_user, mark_source_invalid

from .enqueue import DeliveryTaskEnqueuer
from .posts import PostIngestor, is_valid_x_post_id, newer_post_id, parse_x_datetime
from .rules import StreamRuleSyncResult, StreamRuleSynchronizer


def _post_sort_key(item: XPostEnvelope) -> tuple[int, int, str]:
    raw_id = item.data.get("id")
    if isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdigit():
        return (0, int(raw_id), raw_id)
    return (1, 0, str(raw_id or ""))


@dataclass(frozen=True)
class SourceVerificationResult:
    verified: int
    invalid: int
    deferred: int


@dataclass(frozen=True)
class CollectorRunResult:
    sources: SourceVerificationResult
    rules: StreamRuleSyncResult
    compensated_posts: int
    tasks_enqueued: int


class CollectorService:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        api: XApi,
        *,
        workspace_id: str | None = None,
        credential_fingerprint: str | None = None,
        stop_event: Event | None = None,
        queue: DeliveryQueue | None = None,
        metrics=None,
        compensation_max_pages: int = 3,
        enqueue_batch_size: int = 200,
        poll_source_delay_seconds: float = 0.0,
        excluded_workspaces_provider: Callable[[Session], set[str]] | None = None,
        clock: Callable[[], float] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._metrics = metrics
        self._credential_fingerprint = credential_fingerprint
        self._stop_event = stop_event
        self._session_factory = session_factory
        self._api = api
        self._workspace_id = workspace_id
        self._rules = StreamRuleSynchronizer(api, workspace_id)
        self._posts = PostIngestor()
        self._logger = logger or logging.getLogger("x-collector")
        self._enqueuer = DeliveryTaskEnqueuer(session_factory, queue, logger=self._logger) if queue else None
        self._compensation_max_pages = compensation_max_pages
        self._enqueue_batch_size = enqueue_batch_size
        self._poll_source_delay_seconds = max(0.0, float(poll_source_delay_seconds))
        self._excluded_workspaces_provider = excluded_workspaces_provider
        self._clock = clock or time.monotonic
        self._source_backoff_until: dict[str, float] = {}
        self._source_429_strikes: dict[str, int] = {}

    def _supports_stream(self) -> bool:
        return bool(getattr(self._api, "supports_stream", True))

    def _sleep(self, seconds: float) -> bool:
        if seconds <= 0:
            return False
        if self._stop_event is not None:
            return self._stop_event.wait(seconds)
        time.sleep(seconds)
        return False

    def _excluded_workspaces(self, db: Session) -> set[str] | None:
        if self._workspace_id or self._excluded_workspaces_provider is None:
            return None
        return set(self._excluded_workspaces_provider(db))

    def run_once(self) -> CollectorRunResult:
        # Queue recovery remains available even when X request admission is closed.
        tasks_enqueued = self._enqueuer.enqueue_pending(limit=self._enqueue_batch_size) if self._enqueuer else 0
        source_result = self._verify_pending_sources()
        if self._supports_stream():
            with self._session_factory() as db:
                rule_result = self._rules.sync(db)
            compensated_posts = self.compensate()
        else:
            compensated_posts, active_count = self._poll_sources_with_count()
            rule_result = StreamRuleSyncResult(desired=active_count, created=0, deleted=0, adopted=0)
        tasks_enqueued += self._enqueuer.enqueue_pending(limit=self._enqueue_batch_size) if self._enqueuer else 0
        return CollectorRunResult(
            sources=source_result,
            rules=rule_result,
            compensated_posts=compensated_posts,
            tasks_enqueued=tasks_enqueued,
        )

    def consume_stream(self, stop_event: Event, *, connection_seconds: int) -> int:
        ingested = 0
        for envelope in self._api.iter_filtered_stream(
            stop_after_seconds=connection_seconds,
            should_stop=stop_event.is_set,
        ):
            if stop_event.is_set():
                break
            result = self.process_envelope(envelope)
            if result:
                ingested += 1
        return ingested

    def _active_poll_sources(
        self, db: Session
    ) -> tuple[list[tuple[str, str, str, str | None, str | None]], dict[str, datetime]]:
        excluded = self._excluded_workspaces(db)
        rows = db.execute(
            select(
                XSource.id,
                XSource.x_user_id,
                XSource.username,
                XSource.last_seen_post_id,
                WorkspaceXSource.id,
                WorkspaceXSource.last_seen_post_id,
                WorkspaceXSource.created_at,
                Subscription.updated_at,
            )
            .join(WorkspaceXSource, WorkspaceXSource.x_source_id == XSource.id)
            .join(
                Subscription,
                and_(
                    Subscription.workspace_id == WorkspaceXSource.workspace_id,
                    Subscription.x_source_id == XSource.id,
                ),
            )
            .join(TelegramChannel, TelegramChannel.id == Subscription.channel_id)
            .where(
                XSource.status == XSourceStatus.active,
                XSource.x_user_id.is_not(None),
                *([WorkspaceXSource.workspace_id == self._workspace_id] if self._workspace_id else []),
                *([WorkspaceXSource.workspace_id.notin_(excluded)] if excluded else []),
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                Subscription.status == SubscriptionStatus.active,
                TelegramChannel.status == ChannelStatus.active,
                TelegramChannel.bot_can_post.is_(True),
            )
            .order_by(XSource.id, WorkspaceXSource.id)
        ).all()

        by_source: dict[str, tuple[str, str, str, str | None, str | None]] = {}
        earliest_baseline: dict[str, datetime] = {}
        for source_id, x_user_id, username, source_last_seen, link_id, link_last_seen, linked_at, sub_updated in rows:
            since_id = link_last_seen if self._workspace_id else source_last_seen
            expected_link = link_id if self._workspace_id else None
            if source_id not in by_source:
                by_source[source_id] = (source_id, x_user_id, username, since_id, expected_link)
            baseline = max(normalized_utc(linked_at), normalized_utc(sub_updated))
            if source_id not in earliest_baseline or baseline < earliest_baseline[source_id]:
                earliest_baseline[source_id] = baseline

        bootstrap_starts = {
            source_id: earliest_baseline[source_id]
            for source_id, _, _, since_id, _ in by_source.values()
            if not since_id and source_id in earliest_baseline
        }
        return list(by_source.values()), bootstrap_starts

    def _advance_last_seen(self, source_id: str, link_id: str | None, candidate_post_id: str) -> None:
        if self._stop_event is not None and self._stop_event.is_set():
            return
        with self._session_factory() as db:
            if self._workspace_id:
                if not self._accept_verification(db):
                    return
                link = db.scalar(
                    select(WorkspaceXSource).where(
                        WorkspaceXSource.workspace_id == self._workspace_id,
                        WorkspaceXSource.x_source_id == source_id,
                    )
                )
                if link is None or (link_id is not None and link.id != link_id):
                    return
                updated = newer_post_id(link.last_seen_post_id, candidate_post_id)
                if updated != link.last_seen_post_id:
                    link.last_seen_post_id = updated
                    db.commit()
            else:
                source = db.get(XSource, source_id)
                if source is None or source.status != XSourceStatus.active:
                    return
                updated = newer_post_id(source.last_seen_post_id, candidate_post_id)
                if updated != source.last_seen_post_id:
                    source.last_seen_post_id = updated
                    db.commit()

    def poll_sources(self) -> int:
        ingested, _ = self._poll_sources_with_count()
        return ingested

    def _poll_sources_with_count(self) -> tuple[int, int]:
        with self._session_factory() as db:
            rows, bootstrap_starts = self._active_poll_sources(db)
        active_ids = {row[0] for row in rows}
        for stale_id in list(self._source_backoff_until):
            if stale_id not in active_ids:
                self._source_backoff_until.pop(stale_id, None)
                self._source_429_strikes.pop(stale_id, None)

        ingested = 0
        attempted = 0
        for source_id, x_user_id, username, since_id, link_id in rows:
            if self._stop_event is not None and self._stop_event.is_set():
                break
            now_mono = self._clock()
            backoff_until = self._source_backoff_until.get(source_id)
            if backoff_until is not None:
                if now_mono < backoff_until:
                    continue
                self._source_backoff_until.pop(source_id, None)
            start = bootstrap_starts.get(source_id)
            if not x_user_id or (not since_id and start is None):
                continue
            if attempted > 0 and self._poll_source_delay_seconds > 0:
                if self._sleep(self._poll_source_delay_seconds):
                    break
            attempted += 1
            cursor = (
                {"since_id": since_id}
                if since_id
                else {"start_time": start.replace(microsecond=0).isoformat().replace("+00:00", "Z")}
            )
            try:
                envelopes = self._api.fetch_user_posts(
                    x_user_id,
                    username=username,
                    **cursor,
                    max_pages=self._compensation_max_pages,
                )
            except XApiError as exc:
                if exc.title in {"local_request_limit", "local_budget_unavailable"}:
                    self._logger.warning(
                        "x-collector poll halted by local budget source_id=%s title=%s",
                        source_id,
                        exc.title,
                    )
                    break
                if exc.status_code == 404:
                    self._logger.warning(
                        "x-collector poll source not found source_id=%s username=%s",
                        source_id,
                        username,
                    )
                    continue
                if exc.status_code == 429:
                    strikes = self._source_429_strikes.get(source_id, 0) + 1
                    self._source_429_strikes[source_id] = strikes
                    delay = (
                        min(exc.retry_after, 86400)
                        if isinstance(exc.retry_after, int) and exc.retry_after > 0
                        else min(30 * (2 ** (strikes - 1)), 300)
                    )
                    self._source_backoff_until[source_id] = self._clock() + delay
                    self._logger.warning(
                        "x-collector poll source rate limited source_id=%s username=%s backoff_seconds=%s",
                        source_id,
                        username,
                        delay,
                    )
                    continue
                self._logger.warning(
                    "x-collector poll source deferred source_id=%s username=%s status=%s title=%s",
                    source_id,
                    username,
                    exc.status_code,
                    exc.title,
                )
                continue
            except Exception:
                self._logger.exception(
                    "x-collector poll source failed source_id=%s username=%s",
                    source_id,
                    username,
                )
                continue

            self._source_backoff_until.pop(source_id, None)
            self._source_429_strikes.pop(source_id, None)
            other_source_user_ids: set[str] = set()
            if x_user_id and x_user_id.startswith("rss:"):
                with self._session_factory() as db:
                    other_source_user_ids = set(
                        db.scalars(
                            select(XSource.x_user_id).where(XSource.id != source_id, XSource.x_user_id.is_not(None))
                        )
                    )
            envelopes.sort(key=_post_sort_key)
            max_seen_id: str | None = None
            completed_batch = True
            for envelope in envelopes:
                if self._stop_event is not None and self._stop_event.is_set():
                    completed_batch = False
                    break
                post_id = envelope.data.get("id")
                author_id = envelope.data.get("author_id")
                author_ok = (
                    not x_user_id
                    or author_id == x_user_id
                    or (
                        x_user_id.startswith("rss:")
                        and is_valid_x_post_id(author_id)
                        and author_id not in other_source_user_ids
                    )
                )
                if is_valid_x_post_id(post_id) and author_ok:
                    max_seen_id = newer_post_id(max_seen_id, post_id)
                if start is not None:
                    created = parse_x_datetime(envelope.data.get("created_at"))
                    if created is None or created < start:
                        continue
                if self.process_envelope(envelope, source_id=source_id, compensation=True, expected_link_id=link_id):
                    ingested += 1
            if completed_batch and max_seen_id is not None:
                self._advance_last_seen(source_id, link_id, max_seen_id)
        return ingested, len(rows)

    def compensate(self) -> int:
        if not self._supports_stream():
            return self.poll_sources()
        bootstrap_starts = {}
        with self._session_factory() as db:
            if self._workspace_id:
                query = select(XSource.id, XSource.x_user_id, WorkspaceXSource.last_seen_post_id, WorkspaceXSource.created_at, WorkspaceXSource.id).join(
                    WorkspaceXSource, WorkspaceXSource.x_source_id == XSource.id).where(
                    WorkspaceXSource.workspace_id == self._workspace_id,
                    WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                    WorkspaceXSource.stream_rule_id.is_not(None))
            else:
                query = select(XSource.id, XSource.x_user_id, XSource.last_seen_post_id, XSource.created_at, literal(None)).where(
                    XSource.stream_rule_id.is_not(None), XSource.last_seen_post_id.is_not(None))
            rows = db.execute(query.where(XSource.status == XSourceStatus.active,
                XSource.x_user_id.is_not(None)).order_by(XSource.id)).all()
            if self._workspace_id:
                for source_id, _, since_id, linked_at, _ in rows:
                    if since_id:
                        continue
                    activated = db.scalar(select(Subscription.updated_at).join(
                        TelegramChannel, TelegramChannel.id == Subscription.channel_id).where(
                        Subscription.workspace_id == self._workspace_id,
                        Subscription.x_source_id == source_id,
                        Subscription.status == SubscriptionStatus.active,
                        TelegramChannel.status == ChannelStatus.active,
                        TelegramChannel.bot_can_post.is_(True),
                    ).order_by(Subscription.updated_at).limit(1))
                    if activated is not None:
                        bootstrap_starts[source_id] = max(normalized_utc(linked_at), normalized_utc(activated))
        ingested = 0
        for source_id, x_user_id, since_id, _, link_id in rows:
            if self._stop_event is not None and self._stop_event.is_set():
                break
            start = bootstrap_starts.get(source_id)
            if not x_user_id or (not since_id and start is None):
                continue
            cursor = {"since_id": since_id} if since_id else {"start_time": start.replace(microsecond=0).isoformat().replace("+00:00", "Z")}
            envelopes = self._api.fetch_user_posts(
                x_user_id, **cursor, max_pages=self._compensation_max_pages,
            )
            envelopes.sort(key=_post_sort_key)
            for envelope in envelopes:
                if start is not None:
                    created = parse_x_datetime(envelope.data.get("created_at"))
                    if created is None or created < start:
                        continue
                if self.process_envelope(envelope, source_id=source_id, compensation=True, expected_link_id=link_id):
                    ingested += 1
        return ingested

    def process_envelope(self, envelope: XPostEnvelope, *, source_id: str | None = None, compensation: bool = False, expected_link_id: str | None = None) -> bool:
        if self._stop_event is not None and self._stop_event.is_set():
            return False
        try:
            with self._session_factory() as db:
                excluded = self._excluded_workspaces(db)
                result = self._posts.persist(
                    db,
                    envelope,
                    source_id=source_id,
                    workspace_id=self._workspace_id,
                    credential_fingerprint=self._credential_fingerprint,
                    compensation=compensation,
                    expected_link_id=expected_link_id,
                    exclude_workspace_ids=excluded,
                )
        except Exception as exc:
            if self._metrics is not None:
                values = [('received',1)]
                if isinstance(exc, IntegrityError):
                    constraint = getattr(getattr(exc.orig, 'diag', None), 'constraint_name', None)
                    if constraint == 'x_posts_x_post_id_key' or str(exc.orig) == 'UNIQUE constraint failed: x_posts.x_post_id':
                        values.append(('deduped',1))
                self._metrics.record(values)
            raise
        if self._metrics is not None:
            self._metrics.record([('received',1),('deduped',int(result.post_id is not None and not result.created)),
                ('filtered',result.filtered)], workspace_values=result.workspace_counts)
        if self._enqueuer and result.delivery_task_ids:
            self._enqueuer.enqueue(result.delivery_task_ids)
        return result.created

    def _verify_pending_sources(self) -> SourceVerificationResult:
        with self._session_factory() as db:
            excluded = self._excluded_workspaces(db)
            source_ids = list(
                db.scalars(
                    select(XSource.id)
                    .join(WorkspaceXSource, WorkspaceXSource.x_source_id == XSource.id)
                    .where(
                        XSource.status == XSourceStatus.pending_verification,
                        *([WorkspaceXSource.workspace_id == self._workspace_id] if self._workspace_id else []),
                        *([WorkspaceXSource.workspace_id.notin_(excluded)] if excluded else []),
                        WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                    )
                    .distinct()
                )
            )

        verified = 0
        invalid = 0
        deferred = 0
        for source_id in source_ids:
            with self._session_factory() as db:
                source = db.get(XSource, source_id)
                if source is None or source.status != XSourceStatus.pending_verification:
                    continue
                username = source.username
                db.rollback()
                try:
                    user = self._api.lookup_user(username)
                    if not self._accept_verification(db):
                        deferred += 1
                        continue
                    source = db.get(XSource, source_id, populate_existing=True)
                    if source is None or source.username != username or source.status != XSourceStatus.pending_verification:
                        continue
                    apply_verified_user(source, user)
                    db.commit()
                    verified += 1
                except XApiError as exc:
                    if exc.status_code == 404:
                        if not self._accept_verification(db):
                            deferred += 1
                            continue
                        source = db.get(XSource, source_id, populate_existing=True)
                        if source is None or source.username != username or source.status != XSourceStatus.pending_verification:
                            continue
                        mark_source_invalid(db, source)
                        db.commit()
                        invalid += 1
                    else:
                        db.rollback()
                        deferred += 1
                        self._logger.warning(
                            "X source verification deferred source_id=%s status=%s title=%s",
                            source_id,
                            exc.status_code,
                            exc.title,
                        )
                except (IntegrityError, ValueError):
                    db.rollback()
                    deferred += 1
                    self._logger.warning("X source verification conflicted or invalid source_id=%s", source_id)
        return SourceVerificationResult(verified=verified, invalid=invalid, deferred=deferred)

    def _accept_verification(self, db: Session) -> bool:
        if self._stop_event is not None and self._stop_event.is_set():
            return False
        if self._workspace_id and self._credential_fingerprint is not None:
            from apps.api.app.db import WorkspaceXCredential
            from apps.platform_policy import lock_policy
            lock_policy(db)
            credential = db.get(WorkspaceXCredential, self._workspace_id, populate_existing=True)
            if credential is None or credential.token_fingerprint != self._credential_fingerprint:
                db.rollback()
                return False
        return True

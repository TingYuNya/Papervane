from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from threading import Event

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apps.api.app.auth.service import formal_workspace
from apps.api.app.auth.session import normalized_utc
from apps.api.app.db import (
    ChannelStatus, Subscription, SubscriptionStatus, TelegramChannel,
    Workspace, WorkspaceSourceStatus, WorkspaceXCredential, WorkspaceXSource, XPost, XSource, XSourceStatus,
)
from apps.delivery_queue import DeliveryQueue
from apps.route_limits import limited_ids
from apps.runtime_guard import log_skip, run_bounded
from apps.x_api import XApi, XApiError, XPostEnvelope
from apps.x_sources import apply_verified_user

from .enqueue import DeliveryTaskEnqueuer
from .posts import PostIngestor, PostPersistResult, is_valid_x_post_id, newer_post_id, parse_x_datetime
from .rules import StreamRuleSyncResult, StreamRuleSynchronizer


def _post_id(envelope: object) -> str | None:
    data = getattr(envelope, "data", None)
    return data.get("id") if isinstance(data, dict) else None


@dataclass(frozen=True)
class _Link:
    id: str
    workspace_id: str
    since_id: str | None
    start: datetime


@dataclass(frozen=True)
class _Source:
    id: str
    user_id: str
    username: str
    since_id: str | None
    link_id: str | None
    start: datetime | None
    # Continuation tokens are valid only for the same set of recipients and
    # boundaries. A credential switch, re-follow or rule change restarts the scan.
    links: tuple[_Link, ...]


@dataclass(frozen=True)
class _Continuation:
    # Volatile only. On restart replay from the last fully persisted boundary.
    source: _Source
    token: str = field(repr=False)
    newest: str | None
    visited: frozenset[str] = field(repr=False)
    eligible: frozenset[str]
    failed_reads: int = 0
    check_head: bool = False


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
    poll_completed: bool = True


class CollectorService:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        api: XApi,
        *,
        workspace_id: str | None = None,
        credential_fingerprint: str | None = None,
        credential_epoch: str | None = None,
        stop_event: Event | None = None,
        queue: DeliveryQueue | None = None,
        metrics=None,
        compensation_max_pages: int = 3,
        enqueue_batch_size: int = 200,
        poll_source_delay_seconds: float = 0.0,
        poll_concurrency: int = 1,
        collector_source_timeout_seconds: float = 75,
        excluded_workspaces_provider: Callable[[Session], set[str]] | None = None,
        clock: Callable[[], float] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._metrics = metrics
        self._credential_fingerprint = credential_fingerprint
        self._check_credential = credential_fingerprint is not None or credential_epoch is not None
        if workspace_id and credential_fingerprint and credential_epoch is None:
            # Older callers supplied only a fingerprint. Pin the current grant
            # once, before any reads; reinstalling the same token is a new grant.
            with session_factory() as db:
                credential_epoch = db.scalar(select(WorkspaceXCredential.epoch).where(
                    WorkspaceXCredential.workspace_id == workspace_id,
                    WorkspaceXCredential.token_fingerprint == credential_fingerprint,
                ))
        self._credential_epoch = credential_epoch
        self._stop_event = stop_event
        self._session_factory = session_factory
        self._api = api
        self._workspace_id = workspace_id
        self._posts = PostIngestor()
        self._logger = logger or logging.getLogger("x-collector")
        self._source_timeout = collector_source_timeout_seconds
        self._rules = StreamRuleSynchronizer(
            api, workspace_id, accept=self._accept_verification,
            timeout_seconds=self._source_timeout, logger=self._logger,
        )
        self._enqueuer = DeliveryTaskEnqueuer(session_factory, queue, logger=self._logger) if queue else None
        self._compensation_max_pages = max(1, compensation_max_pages)
        self._enqueue_batch_size = enqueue_batch_size
        self._poll_source_delay_seconds = max(0.0, float(poll_source_delay_seconds))
        self._poll_concurrency = min(4, max(1, poll_concurrency))
        self._resume_source: str | None = None
        self._excluded_workspaces_provider = excluded_workspaces_provider
        self._clock = clock or time.monotonic
        self._source_backoff_until: dict[str, float] = {}
        self._source_429_strikes: dict[str, int] = {}
        self._continuations: dict[str, _Continuation] = {}
        self._poll_completed = False

    def _supports_stream(self) -> bool:
        return bool(getattr(self._api, "supports_stream", True))

    def _stopped(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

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

    def _enqueue_pending(self) -> int:
        if not self._enqueuer:
            return 0
        try:
            return self._enqueuer.enqueue_pending(limit=self._enqueue_batch_size)
        except Exception:
            log_skip(self._logger, "collector.queue", "recovery_failed")
            return 0

    def run_once(self) -> CollectorRunResult:
        # Queue recovery remains available even when X request admission is closed.
        tasks_enqueued = self._enqueue_pending()
        source_result = self._verify_pending_sources()
        if self._supports_stream():
            with self._session_factory() as db:
                rule_result = self._rules.sync(db)
            compensated_posts = self.compensate()
        else:
            compensated_posts, active_count = self._poll_sources_with_count()
            if active_count == 0 and source_result.deferred and not source_result.verified:
                self._poll_completed = False
            rule_result = StreamRuleSyncResult(desired=active_count, created=0, deleted=0, adopted=0)
        return CollectorRunResult(
            sources=source_result,
            rules=rule_result,
            compensated_posts=compensated_posts,
            tasks_enqueued=tasks_enqueued + self._enqueue_pending(),
            poll_completed=self._poll_completed,
        )

    def consume_stream(self, stop_event: Event, *, connection_seconds: int) -> int:
        ingested = 0
        if self._check_credential:
            with self._session_factory() as db:
                if not self._accept_verification(db):
                    return 0
        # The stream can arrive out of order. Only a completed timeline scan
        # may advance its recovery cursor, even after successful live delivery.
        for envelope in self._api.iter_filtered_stream(
            stop_after_seconds=connection_seconds,
            should_stop=stop_event.is_set,
        ):
            if stop_event.is_set() or self._stopped():
                break
            try:
                result = self._persist(envelope, advance_cursor=False)
                if result.post_id is None:
                    log_skip(self._logger, "collector.stream", "ignored_post", post_id=_post_id(envelope))
                ingested += int(result.created)
            except Exception:
                log_skip(self._logger, "collector.stream", "persist_failed", post_id=_post_id(envelope))
        return ingested

    def _active_poll_sources(self, db: Session, *, stream_only: bool) -> list[_Source]:
        excluded = self._excluded_workspaces(db)
        state = WorkspaceXSource if self._workspace_id else XSource
        # Include all links (even those currently using another provider) only
        # to recognise legacy sources that have never saved per-link progress.
        progress = select(WorkspaceXSource.x_source_id).where(
            WorkspaceXSource.last_seen_post_id.is_not(None),
        ).distinct().subquery()
        rows = db.execute(
            select(
                XSource.id, XSource.x_user_id, XSource.username, XSource.last_seen_post_id,
                XPost.x_created_at, progress.c.x_source_id, WorkspaceXSource.id, WorkspaceXSource.workspace_id,
                WorkspaceXSource.last_seen_post_id, WorkspaceXSource.created_at,
                func.coalesce(Subscription.activated_at, Subscription.updated_at), Subscription.id,
            )
            .select_from(XSource)
            .outerjoin(progress, progress.c.x_source_id == XSource.id)
            .outerjoin(XPost, and_(XPost.x_source_id == XSource.id, XPost.x_post_id == XSource.last_seen_post_id))
            .join(WorkspaceXSource, WorkspaceXSource.x_source_id == XSource.id)
            .join(
                Subscription,
                and_(
                    Subscription.workspace_id == WorkspaceXSource.workspace_id,
                    Subscription.x_source_id == XSource.id,
                ),
            )
            .join(TelegramChannel, and_(
                TelegramChannel.id == Subscription.channel_id,
                TelegramChannel.workspace_id == Subscription.workspace_id,
            ))
            .where(
                XSource.status == XSourceStatus.active,
                XSource.x_user_id.is_not(None),
                WorkspaceXSource.workspace_id.in_(select(Workspace.id).where(formal_workspace())),
                *([state.stream_rule_id.is_not(None)] if stream_only else []),
                *([WorkspaceXSource.workspace_id == self._workspace_id] if self._workspace_id else []),
                *([WorkspaceXSource.workspace_id.notin_(excluded)] if excluded else []),
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                Subscription.status == SubscriptionStatus.active,
                TelegramChannel.status == ChannelStatus.active,
                TelegramChannel.bot_can_post.is_(True),
            )
            .order_by(XSource.id, WorkspaceXSource.id)
        ).all()
        grouped: dict[tuple, dict[str, _Link]] = {}
        limited = limited_ids(db, (row[-1] for row in rows))
        for (source_id, user_id, username, global_id, global_at, progressed, link_id, workspace_id,
             link_cursor, linked_at, sub_updated, rule) in rows:
            if rule in limited or not user_id or (stream_only and user_id.startswith("rss:")):
                continue
            start = max(normalized_utc(linked_at), normalized_utc(sub_updated))
            links = grouped.setdefault((source_id, user_id, username, global_id, global_at, progressed), {})
            if link_id not in links or start < links[link_id].start:
                links[link_id] = _Link(link_id, workspace_id,
                                       link_cursor if is_valid_x_post_id(link_cursor) else None, start)

        sources = []
        for (source_id, user_id, username, global_id, global_at, progressed), by_id in grouped.items():
            links = tuple(by_id.values())
            positions = [link.since_id for link in links if link.since_id]
            missing = [link.start for link in links if not link.since_id]
            if missing:
                # A new link cannot inherit a newer workspace's watermark. It
                # can reuse a proven pre-activation boundary or an old installation's
                # only known cursor. Otherwise replay from activation and dedupe.
                prior = global_at and normalized_utc(global_at) < min(missing)
                if is_valid_x_post_id(global_id) and (prior or not progressed):
                    positions.append(global_id)
                else:
                    positions.clear()
            since_id = min(positions, key=int) if positions else None
            sources.append(_Source(source_id, user_id, username, since_id,
                                   links[0].id if self._workspace_id else None,
                                   None if since_id else min(link.start for link in links), links))
        return sources

    def _eligible_links(self, db: Session, source_id: str, link_ids: set[str], excluded: set[str] | None):
        active = select(Subscription.workspace_id).join(XSource, XSource.id == Subscription.x_source_id).join(TelegramChannel, and_(
            TelegramChannel.id == Subscription.channel_id,
            TelegramChannel.workspace_id == Subscription.workspace_id,
        )).where(
            Subscription.x_source_id == source_id,
            XSource.status == XSourceStatus.active,
            Subscription.status == SubscriptionStatus.active,
            TelegramChannel.status == ChannelStatus.active,
            TelegramChannel.bot_can_post.is_(True),
        )
        limited = limited_ids(db, db.scalars(active.with_only_columns(Subscription.id)))
        if limited:
            active = active.where(Subscription.id.notin_(limited))
        return (
            WorkspaceXSource.id.in_(link_ids),
            WorkspaceXSource.x_source_id == source_id,
            WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
            WorkspaceXSource.workspace_id.in_(active),
            WorkspaceXSource.workspace_id.in_(select(Workspace.id).where(formal_workspace())),
            *([WorkspaceXSource.workspace_id == self._workspace_id] if self._workspace_id else []),
            *([WorkspaceXSource.workspace_id.notin_(excluded)] if excluded else []),
        )

    def _retain_eligible(self, db: Session, source_id: str, eligible: set[str], excluded: set[str] | None) -> None:
        # Once a recipient loses access to any page, it must replay from its
        # own saved boundary, even if it rejoins before the last page.
        eligible.intersection_update(db.scalars(select(WorkspaceXSource.id).where(
            *self._eligible_links(db, source_id, eligible, excluded),
        )))

    def _advance_last_seen(self, source: _Source, candidate_post_id: str, eligible: set[str]) -> None:
        if not eligible:
            return
        with self._session_factory() as db:
            if not self._accept_verification(db):
                return
            excluded = self._excluded_workspaces(db)
            current = db.scalar(select(XSource).where(
                XSource.id == source.id,
                XSource.status == XSourceStatus.active,
                XSource.x_user_id == source.user_id,
                XSource.username == source.username,
            ).with_for_update())
            if current is None:
                return
            states = list(db.scalars(select(WorkspaceXSource).where(
                *self._eligible_links(db, source.id, eligible, excluded),
            ).order_by(WorkspaceXSource.id).with_for_update()))
            if not states:
                return
            if not self._workspace_id:
                states.append(current)  # Keep legacy public progress monotonic.
            for state in states:
                previous = state.last_seen_post_id
                if not is_valid_x_post_id(previous) or newer_post_id(previous, candidate_post_id) != previous:
                    state.last_seen_post_id = candidate_post_id
            db.commit()

    def poll_sources(self) -> int:
        return self._poll_sources_with_count()[0]

    def compensate(self) -> int:
        return self._poll_sources_with_count(stream_only=self._supports_stream())[0]

    def _backed_off(self, source_id: str) -> bool:
        return self._clock() < self._source_backoff_until.get(source_id, 0)

    def _clear_backoff(self, source_id: str) -> None:
        self._source_backoff_until.pop(source_id, None)
        self._source_429_strikes.pop(source_id, None)

    def _api_failure(self, stage: str, source_id: str, exc: XApiError) -> bool:
        """Return True only for errors that close admission across the provider."""
        if exc.title in {"local_request_limit", "local_budget_unavailable"}:
            log_skip(self._logger, stage, "budget_unavailable", source_id=source_id)
            return True
        if exc.status_code == 401 and self._workspace_id:
            log_skip(self._logger, stage, "credential_rejected", source_id=source_id)
            return True
        if exc.status_code == 429:
            if getattr(self._api, "manages_rate_limits", False) is True:
                # The provider can still admit an independent feed while the
                # primary timeline is cooling down. Local limits were handled above.
                log_skip(self._logger, stage, "rate_limited", source_id=source_id)
                return False
            strikes = min(5, self._source_429_strikes.get(source_id, 0) + 1)
            self._source_429_strikes[source_id] = strikes
            delay = (min(exc.retry_after, 86400) if type(exc.retry_after) is int and exc.retry_after > 0
                     else min(30 * (2 ** (strikes - 1)), 300))
            self._source_backoff_until[source_id] = self._clock() + delay
            reason = "rate_limited"
        elif exc.status_code == 404:
            reason = "not_found"
        else:
            reason = "upstream_failure"
        log_skip(self._logger, stage, reason, source_id=source_id)
        return False

    def _page_failure(self, source_id: str, exc: Exception, *, stream_only: bool) -> None:
        pending = self._continuations.get(source_id)
        if pending is None:
            return
        invalid = isinstance(exc, XApiError) and (
            exc.status_code in {400, 404} or exc.title == "invalid_response"
        )
        if stream_only or self._workspace_id:
            if invalid:
                self._continuations.pop(source_id, None)
            return
        limited = isinstance(exc, XApiError) and exc.status_code == 429
        if pending.check_head:
            # A failed head read says nothing about the older page. Give the
            # latter another turn once the provider admits timeline reads.
            self._continuations[source_id] = replace(pending, check_head=limited)
        elif limited:
            self._continuations[source_id] = replace(pending, check_head=True)
        elif invalid or pending.failed_reads:
            # A stale token can fail with a generic 5xx or timeout indefinitely.
            # Abandon its entire chain and replay from the durable boundary.
            self._continuations.pop(source_id, None)
        else:
            self._continuations[source_id] = replace(pending, failed_reads=1, check_head=True)

    def _poll_sources_with_count(self, *, stream_only: bool = False) -> tuple[int, int]:
        with self._session_factory() as db:
            rows = self._active_poll_sources(db, stream_only=stream_only)
        active_ids = {row.id for row in rows}
        for stale_id in self._continuations.keys() - active_ids:
            self._continuations.pop(stale_id)
        for key in list(self._source_backoff_until):
            if key not in active_ids and not self._backed_off(key):
                self._clear_backoff(key)
        self._poll_completed = not rows
        if self._resume_source in active_ids:
            index = next(i for i, row in enumerate(rows) if row.id == self._resume_source)
            rows = rows[index:] + rows[:index]
        self._resume_source = None
        stage = "collector.compensate" if stream_only else "collector.poll"
        ingested = 0
        closed = Event()
        blocked = []

        def collect(source):
            eligible = {link.id for link in source.links}
            previous = self._continuations.get(source.id)
            try:
                count, success, issue = self._collect_source(source, stage, eligible, stream_only=stream_only)
                self._link_health(source, eligible, issue)
                self._clear_backoff(source.id)
                return count, success, None
            except XApiError as exc:
                stop = self._api_failure(stage, source.id, exc)
                if stop:
                    closed.set()
                issue = "rate_limited" if exc.status_code == 429 else "source_unavailable"
                self._link_health(source, eligible, issue)
                if stop:
                    if stream_only:
                        raise
                    # Give the next account priority if this one spent the
                    # remaining budget on part of a multi-page timeline.
                    advanced = self._continuations.get(source.id) is not previous
                    return 0, False, int(advanced)
                self._page_failure(source.id, exc, stream_only=stream_only)
            except Exception as exc:
                self._page_failure(source.id, exc, stream_only=stream_only)
                reason = "timeout" if isinstance(exc, TimeoutError) else "source_failed"
                log_skip(self._logger, stage, reason, source_id=source.id)
                self._link_health(source, eligible, "source_unavailable")
            return 0, False, None

        def account(index, result):
            nonlocal ingested
            count, success, resume_offset = result
            ingested += count
            self._poll_completed |= success
            if resume_offset is not None:
                blocked.append(index + resume_offset)

        # Only public, stateless providers opt in. Keep sessions local to each
        # source, space out starts and never build up a queue of pending reads.
        workers = 1 if stream_only or self._workspace_id else self._poll_concurrency
        attempted = False
        pending = {}

        def drain():
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                account(pending.pop(future), future.result())

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="public-poll") as pool:
            for index, source in enumerate(rows):
                if len(pending) >= workers:
                    drain()
                if self._stopped() or closed.is_set():
                    break
                if self._backed_off(source.id):
                    continue
                if attempted and (self._sleep(self._poll_source_delay_seconds) or closed.is_set()):
                    break
                attempted = True
                if workers == 1:
                    account(index, collect(source))
                else:
                    pending[pool.submit(collect, source)] = index
            while pending:
                drain()
        if blocked:
            self._resume_source = rows[min(blocked) % len(rows)].id
            self._poll_completed = False
        return ingested, len(rows)

    def _link_health(self, source: _Source, eligible: set[str], issue: str | None) -> None:
        """Record a fixed status per active subscription scope, never upstream error text."""
        if not eligible or self._stopped():
            return
        try:
            with self._session_factory() as db:
                if not self._accept_verification(db):
                    return
                excluded = self._excluded_workspaces(db)
                criteria = [
                    *self._eligible_links(db, source.id, eligible, excluded),
                    WorkspaceXSource.collection_issue.is_distinct_from(issue),
                ]
                # Don't take SQLite's writer lock for normal, healthy polling.
                if not db.scalar(select(WorkspaceXSource.id).where(*criteria).limit(1)):
                    return
                db.execute(update(WorkspaceXSource).where(*criteria).values(
                    collection_issue=issue, collection_issue_since=datetime.now(timezone.utc) if issue else None,
                    updated_at=WorkspaceXSource.updated_at,
                ).execution_options(synchronize_session=False))
                db.commit()
        except Exception:
            log_skip(self._logger, "collector.health", "status_update_failed", source_id=source.id)

    def _collect_source(
        self, source: _Source, stage: str, eligible: set[str], *, stream_only: bool,
    ) -> tuple[int, bool, str | None]:
        pending = self._continuations.get(source.id)
        if pending is not None and pending.source != source:
            self._continuations.pop(source.id)
            pending = None
        cursor = ({"since_id": source.since_id} if source.since_id else
                  {"start_time": source.start.replace(microsecond=0).isoformat().replace("+00:00", "Z")})
        if not stream_only:
            cursor["username"] = source.username
        paged = getattr(self._api, "supports_pagination", False) is True
        check_head = pending is not None and pending.check_head
        token = pending.token if pending and not check_head else None
        visited = set(pending.visited) if pending else set()
        newest = pending.newest if pending else None
        if pending:
            eligible.intersection_update(pending.eligible)
        items: list[XPostEnvelope] = []
        truncated = False
        snapshot_only = False
        primary_limited = False
        fetch_error = None
        end = time.monotonic() + self._source_timeout
        for _ in range(self._compensation_max_pages):
            if self._stopped():
                return 0, False, None
            # No network call (including the next paid page) after revocation.
            # Release the database session before waiting on the upstream.
            with self._session_factory() as db:
                if not self._accept_verification(db):
                    return 0, False, None
                self._retain_eligible(db, source.id, eligible, self._excluded_workspaces(db))
                if not eligible:
                    self._continuations.pop(source.id, None)
                    return 0, False, None
            options = {"return_page": True, "pagination_token": token} if paged else {}
            fetch = partial(
                self._api.fetch_user_posts, source.user_id, **cursor, **options,
                max_pages=self._compensation_max_pages,
            )
            try:
                page = run_bounded(fetch, end - time.monotonic())
            except Exception as exc:
                if not items:
                    raise
                # Save completed pages even when the next read exhausts the
                # budget. Retry from its token, never from the newest post.
                fetch_error = exc
                break
            if not isinstance(page, (list, tuple)):
                raise XApiError(None, "invalid_response", "时间线格式异常")
            if check_head or getattr(page, "is_fallback", False) is True:
                # A snapshot is useful for delivery, never for proving coverage
                # of the primary timeline. It gets one read and no cursor.
                if items or token:
                    raise XApiError(None, "invalid_response", "续页来源发生变化")
                snapshot_only = True
                primary_limited = bool(getattr(page, "primary_retry_after", None))
                items.extend(page)
                break
            items.extend(page)
            token = getattr(page, "next_token", None)
            truncated = bool(getattr(page, "truncated", False))
            if not token:
                break
            if (not paged or not isinstance(token, str) or len(token) > 8192
                    or token in visited or len(visited) >= 256):
                token, truncated = None, True
                break
            visited.add(token)
        # A page limit is resumable. A provider gap without a token is not:
        # process available posts, but never claim the gap was covered.
        if truncated and not token:
            self._continuations.pop(source.id, None)
            log_skip(self._logger, stage, "incomplete_timeline", source_id=source.id)
        valid = []
        for item in items:
            post_id = _post_id(item)
            if not is_valid_x_post_id(post_id):
                log_skip(self._logger, stage, "invalid_post_id", source_id=source.id, post_id=post_id)
                continue
            valid.append((int(post_id), item))
        ingested = 0
        safe_prefix = None
        failed = False
        for _, envelope in sorted(valid, key=lambda pair: pair[0]):
            if self._stopped():
                return ingested, False, None
            post_id = envelope.data["id"]
            try:
                created = parse_x_datetime(envelope.data.get("created_at"))
                if created is None:
                    log_skip(self._logger, stage, "invalid_timestamp", source_id=source.id, post_id=post_id)
                    continue
                if source.start is not None and created < source.start:
                    # The first poll may contain only pre-subscription posts.
                    # Keep a real boundary only for the verified author.
                    if envelope.data.get("author_id") != source.user_id:
                        continue
                else:
                    allowed = frozenset(
                        link.id for link in source.links
                        if not link.since_id or int(post_id) > int(link.since_id)
                        or envelope.data.get("repost_uses_original_id") is True
                    )
                    if not allowed:
                        continue
                    result = self._persist(
                        envelope, source_id=source.id, compensation=True,
                        expected_link_id=source.link_id, advance_cursor=False,
                        allowed_link_ids=allowed, eligible=eligible,
                    )
                    if result.post_id is None and not result.skipped_content:
                        log_skip(self._logger, stage, "ignored_post", source_id=source.id, post_id=post_id)
                        continue
                    ingested += int(result.created)
                # RSS and some public timelines only know the original post's
                # ID for a repost. It is not a cursor for the repost event.
                if not snapshot_only and not failed and envelope.data.get("repost_uses_original_id") is not True:
                    safe_prefix = newer_post_id(safe_prefix, post_id)
            except Exception as exc:
                failed = True
                reason = "timeout" if isinstance(exc, TimeoutError) else "persist_failed"
                log_skip(self._logger, stage, reason, source_id=source.id, post_id=post_id)

        if snapshot_only:
            if pending:
                self._continuations[source.id] = replace(
                    pending, eligible=frozenset(eligible), check_head=primary_limited,
                )
            if failed:
                return ingested, False, "storage_error"
            if primary_limited:
                return ingested, False, "rate_limited"
            return ingested, False, "backfill" if pending else "history_gap"
        if token and not failed:
            if safe_prefix:
                newest = newer_post_id(newest, safe_prefix)
            self._continuations[source.id] = _Continuation(
                source, token, newest, frozenset(visited), frozenset(eligible),
            )
            log_skip(self._logger, stage, "more_pages", source_id=source.id)
        elif not token and not truncated:
            # A storage failure freezes the watermark at the last successful
            # prefix. Newer posts can still be delivered and deduped on replay.
            candidate = safe_prefix
            if newest and not failed:
                candidate = newer_post_id(candidate, newest)
            if not items and not candidate and not failed and any(not link.since_id for link in source.links):
                candidate = source.since_id  # An empty scan confirmed the legacy boundary.
            if candidate:
                self._advance_last_seen(source, candidate, eligible)
            if not failed:
                self._continuations.pop(source.id, None)
        if fetch_error is not None:
            raise fetch_error
        if failed:
            return ingested, False, "storage_error"
        if truncated and not token:
            return ingested, False, "history_gap"
        if items and not valid:
            return ingested, False, "source_unavailable"
        return ingested, True, "backfill" if token else None

    def process_envelope(
        self, envelope: XPostEnvelope, *, source_id: str | None = None,
        compensation: bool = False, expected_link_id: str | None = None,
    ) -> bool:
        return self._persist(
            envelope, source_id=source_id, compensation=compensation,
            expected_link_id=expected_link_id, advance_cursor=True,
        ).created

    def _record_metrics(self, values, **kwargs):
        if self._metrics is not None:
            try:
                self._metrics.record(values, **kwargs)
            except Exception:
                log_skip(self._logger, "collector.metrics", "record_failed")

    def _persist(
        self, envelope: XPostEnvelope, *, source_id: str | None = None,
        compensation: bool = False, expected_link_id: str | None = None,
        advance_cursor: bool, allowed_link_ids: frozenset[str] | None = None,
        eligible: set[str] | None = None,
    ) -> PostPersistResult:
        if self._stopped():
            return PostPersistResult(None, False, ())
        try:
            with self._session_factory() as db:
                if self._excluded_workspaces_provider and not self._workspace_id:
                    # Credential changes take the same policy lock. Do not let
                    # auto mode change ownership between routing and task creation.
                    from apps.platform_policy import lock_policy
                    lock_policy(db)
                excluded = self._excluded_workspaces(db)
                if eligible is not None and source_id and allowed_link_ids is not None:
                    if not self._workspace_id:
                        # The item can already exist via a different workspace.
                        excluded = excluded or set()
                    self._retain_eligible(db, source_id, eligible, excluded)
                    allowed_link_ids = allowed_link_ids.intersection(eligible)
                    if not allowed_link_ids:
                        return PostPersistResult(None, False, ())
                result = self._posts.persist(
                    db, envelope, source_id=source_id,
                    workspace_id=self._workspace_id,
                    credential_fingerprint=self._credential_fingerprint,
                    **({"credential_epoch": self._credential_epoch} if self._credential_epoch is not None else {}),
                    compensation=compensation,
                    expected_link_id=expected_link_id,
                    exclude_workspace_ids=excluded,
                    advance_cursor=advance_cursor,
                    allowed_link_ids=allowed_link_ids,
                )
        except Exception as exc:
            values = [('received', 1)]
            if isinstance(exc, IntegrityError):
                constraint = getattr(getattr(exc.orig, 'diag', None), 'constraint_name', None)
                if constraint == 'x_posts_x_post_id_key' or str(exc.orig) == 'UNIQUE constraint failed: x_posts.x_post_id':
                    values.append(('deduped', 1))
            self._record_metrics(values)
            raise
        self._record_metrics([
            ('received', 1), ('deduped', int(result.post_id is not None and not result.created)),
            ('filtered', result.filtered),
        ], workspace_values=result.workspace_counts)
        if self._enqueuer and result.delivery_task_ids:
            try:
                self._enqueuer.enqueue(result.delivery_task_ids)
            except Exception:
                # The task is durable. Retry queue handoff in the next maintenance pass.
                log_skip(self._logger, "collector.queue", "enqueue_failed", post_id=result.post_id)
        return result

    def _pending_query(self, db: Session):
        excluded = self._excluded_workspaces(db)
        pending = XSource.status == XSourceStatus.pending_verification
        if self._workspace_id and self._supports_stream():
            # An existing public RSS subscription may predate an official token.
            pending = or_(pending, and_(XSource.status == XSourceStatus.active,
                                       XSource.x_user_id.like("rss:%")))
        return (
            select(XSource.id, XSource.username, WorkspaceXSource.id)
            .join(WorkspaceXSource, WorkspaceXSource.x_source_id == XSource.id)
            .where(
                pending,
                WorkspaceXSource.workspace_id.in_(select(Workspace.id).where(formal_workspace())),
                *([WorkspaceXSource.workspace_id == self._workspace_id] if self._workspace_id else []),
                *([WorkspaceXSource.workspace_id.notin_(excluded)] if excluded else []),
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
            ).order_by(XSource.id, WorkspaceXSource.id)
        )

    def _verify_pending_sources(self) -> SourceVerificationResult:
        with self._session_factory() as db:
            pending = {}
            for source_id, username, link_id in db.execute(self._pending_query(db)):
                pending.setdefault(source_id, (username, link_id))

        verified = 0
        deferred = 0
        for source_id, (username, link_id) in pending.items():
            if self._stopped():
                break
            if self._backed_off(source_id):
                deferred += 1
                continue
            try:
                if self._check_credential:
                    with self._session_factory() as db:
                        if not self._accept_verification(db):
                            deferred += 1
                            continue
                user = run_bounded(partial(self._api.lookup_user, username), self._source_timeout)
                if not isinstance(user.username, str) or user.username.lower() != username.lower():
                    raise ValueError("账号校验结果不匹配")
                with self._session_factory() as db:
                    if not self._accept_verification(db):
                        deferred += 1
                        continue
                    match = db.execute(self._pending_query(db).where(
                        XSource.id == source_id, XSource.username == username, WorkspaceXSource.id == link_id,
                    ).with_for_update()).first()
                    if not match:
                        deferred += 1
                        continue
                    source = db.get(XSource, source_id)
                    if source.x_user_id and not source.x_user_id.startswith("rss:") and source.x_user_id != user.id:
                        raise ValueError("账号 ID 发生变化")
                    apply_verified_user(source, user)
                    db.commit()
                    self._clear_backoff(source_id)
                    verified += 1
            except XApiError as exc:
                # A 404 can be transient or specific to this workspace's token.
                # Never disable a shared account or pause other workspaces.
                if self._api_failure("collector.verify", source_id, exc):
                    raise
                if exc.status_code == 404:
                    self._source_backoff_until[source_id] = self._clock() + 300
                deferred += 1
            except Exception as exc:
                reason = "timeout" if isinstance(exc, TimeoutError) else "verification_failed"
                log_skip(self._logger, "collector.verify", reason, source_id=source_id)
                deferred += 1
        return SourceVerificationResult(verified=verified, invalid=0, deferred=deferred)

    def _accept_verification(self, db: Session) -> bool:
        if self._stop_event is not None and self._stop_event.is_set():
            return False
        if self._excluded_workspaces_provider or self._check_credential:
            from apps.platform_policy import lock_policy
            lock_policy(db)
        if self._check_credential:
            if not (self._workspace_id and self._credential_fingerprint and self._credential_epoch):
                return False
            credential = db.get(WorkspaceXCredential, self._workspace_id, populate_existing=True)
            if (credential is None
                    or credential.token_fingerprint != self._credential_fingerprint
                    or credential.epoch != self._credential_epoch):
                db.rollback()
                return False
        return True

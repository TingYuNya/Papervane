"""Per-endpoint cooldowns for public providers. No lock spans an upstream read."""
import time
from contextlib import contextmanager
from hashlib import sha256
from threading import Lock

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from apps.api.app.db.provider_cooldowns import PublicProviderCooldown as Cooldown
from apps.runtime_guard import check_deadline
from apps.x_api import XApiError

MAX_RETRY_AFTER_SECONDS = 86400
_PROBE_MS = 90_000
_DAY_MS = 86_400_000


def _remaining(row, now):
    return (max(row.until_ms, row.probe_until_ms) - now + 999) // 1000


def _wait(seconds):
    return XApiError(429, "rate_limited", "公开来源暂时限制访问频率", seconds)


class PublicRateLimits:
    def __init__(self, session_factory=None, *, clock=None):
        self._sessions = session_factory
        self._clock = clock or time.time
        # Standalone adapters without an application database keep local state.
        self._local = {}
        self._lock = Lock()

    def _now(self):
        return int(self._clock() * 1000)

    @contextmanager
    def _locked(self, scope, *, create=False):
        initial = {"scope": scope, "until_ms": 0, "probe_until_ms": 0, "strikes": 0}
        if self._sessions is None:
            with self._lock:
                if create:
                    stale = self._now() - _DAY_MS
                    for key in [k for k, v in self._local.items() if max(v.until_ms, v.probe_until_ms) < stale]:
                        self._local.pop(key)
                    self._local.setdefault(scope, Cooldown(**initial))
                row = self._local.get(scope)
                yield row
                if row and not row.strikes:
                    self._local.pop(scope, None)
            return

        with self._sessions() as db:
            sqlite = db.get_bind().dialect.name == "sqlite"
            if create:
                stale = self._now() - _DAY_MS
                db.execute(delete(Cooldown).where(Cooldown.until_ms < stale, Cooldown.probe_until_ms < stale))
                insert = sqlite_insert if sqlite else pg_insert
                db.execute(insert(Cooldown).values(**initial).on_conflict_do_nothing(index_elements=["scope"]))
            elif sqlite:
                # SQLite ignores FOR UPDATE. Only a probe takes this writer lock.
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = db.scalar(select(Cooldown).where(Cooldown.scope == scope).with_for_update())
            yield row
            if row and not row.strikes:
                db.delete(row)
            db.commit()

    def _admit(self, scope):
        if self._sessions is not None:
            # Healthy requests issue one read and never acquire a writer lock.
            with self._sessions() as db:
                row = db.get(Cooldown, scope)
                if row is None:
                    return None
                remaining = _remaining(row, self._now())
                if remaining > 0:
                    raise _wait(remaining)
        with self._locked(scope) as row:
            if row is None:
                return None
            now = self._now()
            remaining = _remaining(row, now)
            if remaining > 0:
                raise _wait(remaining)
            row.probe_until_ms = now + _PROBE_MS
            return row.probe_until_ms

    def _record(self, scope, retry_after):
        with self._locked(scope, create=True) as row:
            now = self._now()
            row.strikes = min(5, row.strikes + 1)
            seconds = (min(retry_after, MAX_RETRY_AFTER_SECONDS)
                       if type(retry_after) is int and retry_after > 0
                       else min(30 * 2 ** (row.strikes - 1), 300))
            row.until_ms = max(row.until_ms, now + seconds * 1000)
            row.probe_until_ms = 0
            return _remaining(row, now)

    def call(self, endpoint, operation, account, read):
        scope = sha256(f"{endpoint}\0{operation}\0{account.lower()}".encode()).hexdigest()
        check_deadline()
        try:
            probe = self._admit(scope)
            success = False
            try:
                check_deadline()
                result = read()
                success = True
                return result
            except XApiError as exc:
                if exc.status_code == 429 and exc.title not in {"local_request_limit", "local_budget_unavailable"}:
                    delay = self._record(scope, exc.retry_after)
                    probe = None
                    raise XApiError(429, exc.title, exc.detail, delay) from None
                raise
            finally:
                if probe is not None:
                    with self._locked(scope) as row:
                        # A delayed success must never clear a newer limit or lease.
                        if row and row.probe_until_ms == probe:
                            row.probe_until_ms = 0
                            if success:
                                row.strikes = 0
        except SQLAlchemyError:
            raise XApiError(None, "local_budget_unavailable", "公开来源限流记录暂不可用") from None

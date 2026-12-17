"""Fixed-cardinality daily observations. Missing observations are never invented zeroes."""
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from math import ceil, isfinite
from threading import Lock
import time

from sqlalchemy import create_engine, delete, event, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api.app.db.models import PlatformMetricDay, WorkspaceMetricDay

COUNTERS = ('received', 'deduped', 'filtered', 'worker_publish_started', 'worker_publish_success',
    'worker_publish_rejected', 'worker_publish_unknown', 'worker_publish_403', 'worker_publish_429',
    'media_failure', 'login_success', 'login_rejected', 'login_unavailable', 'frontend_runtime', 'frontend_unhandled_rejection')
WORKSPACE_COUNTERS = ('generated', 'sent', 'filtered')
HISTOGRAMS = ('api_latency', 'delivery_latency')
BUCKET_MS = (10,25,50,100,250,500,1000,2500,5000,10000,30000,60000,300000,900000,3600000,86400000)
PUBLISH_METHODS = frozenset(('sendMessage','sendPhoto','sendVideo','sendAnimation','sendMediaGroup'))


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def histogram_bucket(milliseconds):
    if not isfinite(milliseconds) or milliseconds < 0:
        return None
    return next((index for index, bound in enumerate(BUCKET_MS) if milliseconds <= bound), len(BUCKET_MS))


class MetricRecorder:
    def __init__(self, session_factory, *, clock=None):
        source = session_factory.kw['bind']
        connect_args = {'timeout': 0, 'check_same_thread': False} if source.dialect.name == 'sqlite' else {'connect_timeout': 2, 'options': '-c statement_timeout=500 -c lock_timeout=100'}
        memory = source.dialect.name == 'sqlite' and (source.url.database in (None, '', ':memory:') or source.url.query.get('mode') == 'memory')
        self.engine = None if memory else create_engine(source.url, connect_args=connect_args, pool_size=2, max_overflow=0, pool_timeout=.1)
        if self.engine is not None and source.dialect.name == 'sqlite':
            @event.listens_for(self.engine, 'connect')
            def foreign_keys(connection, _):
                connection.execute('PRAGMA foreign_keys=ON')
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._last_cleanup = 0.0

    def close(self):
        if self.engine is not None:
            self.engine.dispose()

    def record(self, values=(), *, workspace_values=(), latency=None):
        try:
            return self._record(values,workspace_values=workspace_values,latency=latency)
        except Exception:
            return False

    def _record(self, values=(), *, workspace_values=(), latency=None):
        if self.engine is None:
            return False
        now = utc(self.clock())
        day = now.date().isoformat()
        counts = Counter()
        for metric, amount in values:
            if metric in COUNTERS and type(amount) is int and 0 <= amount <= 1000000:
                counts[(metric, -1)] += amount
        for metric, milliseconds in (latency or {}).items():
            bucket = histogram_bucket(milliseconds)
            if metric in HISTOGRAMS and bucket is not None:
                counts[(metric, bucket)] += 1
        scopes = Counter()
        for workspace_id, metric, amount in workspace_values:
            if metric in WORKSPACE_COUNTERS and isinstance(workspace_id, str) and type(amount) is int and 0 <= amount <= 1000000:
                scopes[(workspace_id, metric)] += amount
        if not counts and not scopes:
            return False
        try:
            with self.engine.begin() as connection:
                if connection.dialect.name == 'postgresql':
                    connection.execute(text("SET LOCAL lock_timeout = '100ms'"))
                    connection.execute(text("SET LOCAL statement_timeout = '500ms'"))
                    insert = pg_insert
                else:
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                    insert = sqlite_insert
                for (metric, bucket), count in sorted(counts.items()):
                    statement = insert(PlatformMetricDay).values(day=day,metric=metric,bucket=bucket,count=count,
                        first_observed_at=now,last_observed_at=now)
                    connection.execute(statement.on_conflict_do_update(index_elements=['day','metric','bucket'],
                        set_={'count':PlatformMetricDay.count + count,'last_observed_at':now}))
                for (workspace_id, metric), count in sorted(scopes.items()):
                    statement = insert(WorkspaceMetricDay).values(workspace_id=workspace_id,day=day,metric=metric,count=count,
                        first_observed_at=now,last_observed_at=now)
                    connection.execute(statement.on_conflict_do_update(index_elements=['workspace_id','day','metric'],
                        set_={'count':WorkspaceMetricDay.count + count,'last_observed_at':now}))
                if time.monotonic() - self._last_cleanup >= 60:
                    cutoff = (now.date() - timedelta(days=29)).isoformat()
                    for model, columns in [(PlatformMetricDay, ('day','metric','bucket')), (WorkspaceMetricDay, ('workspace_id','day','metric'))]:
                        keys = [getattr(model, name) for name in columns]
                        old = select(*keys).where(model.day < cutoff).limit(100)
                        connection.execute(delete(model).where(tuple_(*keys).in_(old)))
                    self._last_cleanup = time.monotonic()
            return True
        except Exception:
            return False

    def publish_started(self, method):
        if method in PUBLISH_METHODS:
            self.record([('worker_publish_started',1)])

    def publish_finished(self, method, status=None, *, success=False):
        if method not in PUBLISH_METHODS:
            return
        result = 'success' if success else 'rejected' if type(status) is int and 400 <= status < 500 else 'unknown'
        values = [('worker_publish_' + key, int(key == result)) for key in ('success','rejected','unknown')]
        values += [('worker_publish_403',int(status == 403)),('worker_publish_429',int(status == 429))]
        self.record(values)


def _percentiles(rows):
    buckets = Counter()
    for row in rows:
        if 0 <= row.bucket <= len(BUCKET_MS):
            buckets[row.bucket] += row.count
    total = sum(buckets.values())
    result = {'samples':total or None,'approximate':True,'p50_upper_ms':None,'p95_upper_ms':None,'p50_overflow':False,'p95_overflow':False}
    if total:
        for percentile, fraction in [('p50',.5),('p95',.95)]:
            target, cumulative = ceil(total * fraction), 0
            for bucket, count in sorted(buckets.items()):
                cumulative += count
                if cumulative >= target:
                    result[percentile + '_overflow'] = bucket == len(BUCKET_MS)
                    result[percentile + '_upper_ms'] = BUCKET_MS[bucket] if bucket < len(BUCKET_MS) else None
                    break
    return result


def metrics_snapshot(db, *, days=7, workspace_id=None, now=None):
    now = utc(now or datetime.now(timezone.utc))
    start = now.date() - timedelta(days=days-1)
    model = WorkspaceMetricDay if workspace_id is not None else PlatformMetricDay
    query = select(model).where(model.day >= start.isoformat(), model.day <= now.date().isoformat())
    if workspace_id is not None:
        query = query.where(model.workspace_id == workspace_id)
    rows = db.scalars(query).all()
    names = WORKSPACE_COUNTERS if workspace_id is not None else COUNTERS
    totals = {name:None for name in names}
    daily = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).isoformat()
        values = {name:None for name in names}
        for row in rows:
            if row.day == day and row.metric in values:
                values[row.metric] = (values[row.metric] or 0) + row.count
        daily.append({'day':day,'counters':values})
    for row in rows:
        if row.metric in totals:
            totals[row.metric] = (totals[row.metric] or 0) + row.count
    result = dict(days=days,window_start=start.isoformat(),window_end=now.isoformat(),
        completeness='best_effort',status='observed' if rows else 'never',counters=totals,daily=daily,
        first_observed_at=min((utc(row.first_observed_at) for row in rows),default=None),
        last_observed_at=max((utc(row.last_observed_at) for row in rows),default=None))
    if workspace_id is None:
        result['latencies'] = {name:_percentiles([row for row in rows if row.metric == name]) for name in HISTOGRAMS}
        outcomes = [totals['worker_publish_' + key] for key in ('success','rejected','unknown')]
        completed = sum(outcomes) if all(value is not None for value in outcomes) else None
        result['worker_publish_success'] = dict(scope='formal_worker_requests',completed=completed,
            rate_percent=round(outcomes[0] * 100 / completed,2) if completed else None,
            success=outcomes[0],rejected=outcomes[1],unknown=outcomes[2])
        login = [totals['login_' + key] for key in ('success','rejected','unavailable')]
        attempts = sum(login) if all(value is not None for value in login) else None
        result['login_failure'] = dict(scope='completed_authentication_attempts',completed=attempts,
            rate_percent=round((login[1]+login[2]) * 100 / attempts,2) if attempts else None,
            success=login[0],rejected=login[1],unavailable=login[2])
    return result


class FrontendReportLimiter:
    def __init__(self):
        self._entries = OrderedDict()
        self._lock = Lock()

    def allow(self, session_id):
        now = time.monotonic()
        with self._lock:
            start, count = self._entries.pop(session_id, (now,0))
            if now-start >= 60:
                start,count = now,0
            allowed = count < 5
            self._entries[session_id] = (start,count+1 if allowed else count)
            while len(self._entries) > 1024:
                self._entries.popitem(last=False)
            return allowed

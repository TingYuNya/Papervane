"""Best-effort, bounded Redis observations; never stores upstream payloads."""
from datetime import datetime, timedelta, timezone
import threading
import uuid

from redis import Redis
from redis.exceptions import ResponseError
from redis.retry import Retry
from redis.backoff import NoBackoff


class Telemetry:
    def __init__(self, redis_url, *, stream_name, group_name, client=None, clock=None):
        self.client = client if client is not None else Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=0.3, socket_timeout=0.3, retry=Retry(NoBackoff(), 0))
        self.stream = stream_name
        self.group = group_name
        self.prefix = f"{stream_name}:telemetry"
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.instance_id = str(uuid.uuid4())
        self.kind = 'collector'
        self.state = {}
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def _write_state(self):
        with self.write_lock:
            now = self.clock()
            with self.lock:
                self.state['last_heartbeat_at'] = now.isoformat()
                snapshot = dict(self.state)
            try:
                pipe = self.client.pipeline()
                pipe.hset(f'{self.prefix}:{self.kind}:{self.instance_id}', mapping=snapshot)
                pipe.expire(f'{self.prefix}:{self.kind}:{self.instance_id}', 86400)
                pipe.zadd(f'{self.prefix}:{self.kind}s', {self.instance_id: now.timestamp()})
                pipe.zremrangebyscore(f'{self.prefix}:{self.kind}s', '-inf', now.timestamp() - 86400)
                pipe.expire(f'{self.prefix}:{self.kind}s', 86400)
                pipe.execute()
            except Exception:
                pass

    def start_collector(self, mode='stream', *, workspace_id=None):
        collector_mode = 'polling' if mode == 'polling' else 'stream'
        self._start('collector', {
            'workspace_id': workspace_id or '',
            'collector_mode': collector_mode,
            'last_poll_completed_at': '',
            'stream_status': 'disconnected',
            'stream_connected_at': '',
            'stream_disconnected_at': self.clock().isoformat(),
            'last_stream_activity_at': '',
            'last_keepalive_at': '',
        })

    def start_worker(self):
        self._start('worker', {'last_cycle_completed_at': ''})

    def _start(self, kind, fields):
        self.kind = kind
        self.state = {'started_at': self.clock().isoformat(), 'phase': 'starting', 'error_code': '', 'error_status': '', 'error_at': '', **fields}
        self._write_state()
        def heartbeat():
            while not self.stop_event.wait(10):
                self._write_state()
        self.thread = threading.Thread(target=heartbeat, name=f'{kind}-observation', daemon=True)
        self.thread.start()

    def collector_poll_completed(self):
        with self.lock:
            self.state.update(last_poll_completed_at=self.clock().isoformat(), phase='idle')
        self._write_state()

    def worker_cycle_completed(self):
        with self.lock:
            self.state.update(last_cycle_completed_at=self.clock().isoformat(), phase='idle')
        self._write_state()

    def worker_queue_error(self):
        with self.lock:
            self.state.update(phase='backoff', error_code='queue_error', error_at=self.clock().isoformat())
        self._write_state()

    def phase(self, value):
        with self.lock:
            self.state['phase'] = value
        self._write_state()

    def observe(self, event, status=None):
        try:
            if self.stop_event.is_set():
                return
            now = self.clock()
            if event in {'attempt', 'http_error', 'network_error'}:
                key = f'{self.prefix}:requests:{now.date().isoformat()}'
                try:
                    pipe = self.client.pipeline()
                    pipe.hincrby(key, event, 1)
                    pipe.expire(key, 7 * 86400)
                    pipe.execute()
                except Exception:
                    pass
            if not self.state:
                return
            with self.lock:
                if event == 'stream_connected':
                    self.state.update(stream_status='connected', stream_connected_at=now.isoformat(), last_stream_activity_at=now.isoformat(), stream_disconnected_at='')
                elif event == 'stream_activity':
                    self.state['last_stream_activity_at'] = now.isoformat()
                elif event == 'stream_keepalive':
                    self.state['last_keepalive_at'] = now.isoformat()
                elif event == 'stream_disconnected':
                    if self.state['stream_status'] != 'disconnected':
                        self.state['stream_disconnected_at'] = now.isoformat()
                    self.state['stream_status'] = 'disconnected'
                if event in {'http_error', 'network_error', 'invalid_response', 'stream_error', 'collector_error'}:
                    self.state.update(error_code=event, error_status=str(status) if isinstance(status, int) else '', error_at=now.isoformat())
            if event in {'stream_connected', 'stream_keepalive', 'stream_disconnected', 'stream_error', 'http_error', 'network_error', 'invalid_response', 'collector_error'}:
                self._write_state()
        except Exception:
            pass

    def snapshot(self):
        now = self.clock()
        stamp = now.isoformat()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        requests = {'status': 'unavailable', 'window_start': start.isoformat(), 'window_end': (start + timedelta(days=1)).isoformat(), 'observed_attempts': None, 'http_errors': None, 'network_errors': None, 'scope': 'instrumented_api_and_collector', 'completeness': 'best_effort', 'billing_usage': None}
        try:
            counts = self.client.hgetall(f'{self.prefix}:requests:{now.date().isoformat()}')
            requests.update(status='ok', observed_attempts=int(counts.get('attempt', 0)), http_errors=int(counts.get('http_error', 0)), network_errors=int(counts.get('network_error', 0)))
        except Exception:
            pass
        collector = self._instances('collector', now)
        worker = self._instances('worker', now)
        queue = {'status': 'unavailable', 'unread': None, 'pending': None, 'retained': None, 'observed_at': stamp}
        try:
            groups = self.client.xinfo_groups(self.stream)
            queue['retained'] = self.client.xlen(self.stream)
            group = next((item for item in groups if item['name'] == self.group), None)
            if group is None:
                queue['status'] = 'group_missing'
            else:
                queue.update(status='ok', unread=group.get('lag'), pending=group.get('pending'))
        except ResponseError as exc:
            if 'no such key' in str(exc).lower():
                queue['status'] = 'stream_missing'
        except Exception:
            pass
        return {'observed_at': stamp, 'collector': collector, 'worker': worker, 'x_requests': requests, 'queue': queue}

    def _hgetall_many(self, keys):
        if not keys:
            return []
        if len(keys) == 1:
            return [self.client.hgetall(keys[0])]
        pipeline_fn = getattr(self.client, 'pipeline', None)
        if callable(pipeline_fn):
            try:
                pipe = pipeline_fn(transaction=False)
            except TypeError:
                pipe = pipeline_fn()
            if pipe is not self.client:
                for key in keys:
                    pipe.hgetall(key)
                return list(pipe.execute())
        return [self.client.hgetall(key) for key in keys]

    @staticmethod
    def _valid_state(state, kind):
        # A corrupt timestamp in a single Redis hash must not break the whole
        # snapshot or the alert scanner that later parses optional timestamps.
        if not isinstance(state, dict) or not all(state.get(key) for key in (
                'phase', 'last_heartbeat_at', 'started_at')):
            return False
        if kind == 'collector' and state.get('stream_status') not in {'connected', 'disconnected'}:
            return False
        try:
            for key, value in state.items():
                if key.endswith('_at') and value and datetime.fromisoformat(value).tzinfo is None:
                    return False
            if state.get('error_status') and not 100 <= int(state['error_status']) <= 599:
                return False
            return not state.get('error_code') or bool(state.get('error_at'))
        except (ValueError, TypeError, OverflowError, AttributeError):
            return False

    def _instances(self, kind, now):
        result = {'availability': 'unavailable', 'instances': [], 'instances_truncated': False}
        try:
            ids = self.client.zrevrangebyscore(f'{self.prefix}:{kind}s', '+inf', now.timestamp() - 86400, start=0, num=21)
            result['instances_truncated'] = len(ids) > 20
            selected_ids = ids[:20]
            states = self._hgetall_many([f'{self.prefix}:{kind}:{instance_id}' for instance_id in selected_ids])
            fresh = False
            for instance_id, state in zip(selected_ids, states):
                if not self._valid_state(state, kind):
                    continue
                heartbeat_fresh = 0 <= (now - datetime.fromisoformat(state['last_heartbeat_at'])).total_seconds() <= 45
                heartbeat_status = 'stopped' if state['phase'] == 'stopped' else 'fresh' if heartbeat_fresh else 'stale'
                fresh = fresh or heartbeat_status == 'fresh'
                item = {'instance_id': instance_id, 'started_at': state['started_at'], 'last_heartbeat_at': state['last_heartbeat_at'], 'phase': state['phase'], 'last_error': {'code': state['error_code'], 'http_status': int(state['error_status']) if state.get('error_status') else None, 'at': state['error_at']} if state.get('error_code') else None}
                if kind == 'collector':
                    if state.get('workspace_id'):
                        item['workspace_id'] = state['workspace_id']
                    activity = state.get('last_stream_activity_at')
                    stream_status = state['stream_status']
                    if stream_status == 'connected' and (not heartbeat_fresh or not activity or (now - datetime.fromisoformat(activity)).total_seconds() > 45):
                        stream_status = 'stale'
                    item.update(
                        collector_mode=state.get('collector_mode') or 'stream',
                        last_poll_completed_at=state.get('last_poll_completed_at') or None,
                        stream_status=stream_status,
                        stream_connected_at=state.get('stream_connected_at') or None,
                        stream_disconnected_at=state.get('stream_disconnected_at') or None,
                        last_stream_activity_at=activity or None,
                        last_keepalive_at=state.get('last_keepalive_at') or None,
                    )
                else:
                    item.update(heartbeat_status=heartbeat_status, last_cycle_completed_at=state.get('last_cycle_completed_at') or None)
                result['instances'].append(item)
            result['availability'] = ('fresh' if fresh else 'stale' if result['instances']
                                      else 'unavailable' if selected_ids else 'never_observed')
        except Exception:
            return {'availability': 'unavailable', 'instances': [], 'instances_truncated': False}
        return result

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)
            with self.lock:
                self.state['phase'] = 'stopped'
                if self.kind == 'collector':
                    self.state.update(stream_status='disconnected', stream_disconnected_at=self.clock().isoformat())
            self._write_state()
        self.client.close()

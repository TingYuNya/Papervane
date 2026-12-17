from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.error import HTTPError, URLError

import pytest
from redis.exceptions import ResponseError

from apps.telemetry import Telemetry
from apps.x_api import XApi, XApiError
from apps.api.app.db import TelegramUser
from apps.api.tests.test_workspace_resources import login


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.members = {}
        self.ttls = {}
        self.groups = [{'name': 'workers', 'lag': 2, 'pending': 3}]
        self.commands = []

    def pipeline(self): return self
    def hset(self, key, mapping): self.hashes.setdefault(key, {}).update(mapping); return self
    def hincrby(self, key, field, amount):
        values = self.hashes.setdefault(key, {})
        values[field] = int(values.get(field, 0)) + amount
        return self
    def expire(self, key, value): self.ttls[key] = value; return self
    def zadd(self, key, mapping): self.members.setdefault(key, {}).update(mapping); return self
    def zremrangebyscore(self, key, minimum, maximum):
        self.members[key] = {k: v for k, v in self.members.get(key, {}).items() if v > maximum}
        return self
    def execute(self): return []
    def hgetall(self, key): return self.hashes.get(key, {}).copy()
    def zrevrangebyscore(self, key, maximum, minimum, start, num): return [k for k, v in sorted(self.members.get(key, {}).items(), key=lambda item: item[1], reverse=True) if v >= minimum][start:start + num]
    def xinfo_groups(self, key): self.commands.append('xinfo_groups'); return self.groups
    def xlen(self, key): self.commands.append('xlen'); return 7
    def close(self): pass


def monitor(client=None):
    clock = [datetime(2026, 10, 15, 12, tzinfo=timezone.utc)]
    return Telemetry('', stream_name='test', group_name='workers', client=client or FakeRedis(), clock=lambda: clock[0]), clock


def test_collector_lifecycle_stream_expiry_and_instances():
    telemetry, clock = monitor()
    assert telemetry.snapshot()['collector']['availability'] == 'never_observed'
    telemetry.start_collector()
    try:
        telemetry.phase('streaming')
        telemetry.observe('stream_connected')
        assert telemetry.snapshot()['collector']['instances'][0]['stream_status'] == 'connected'
        clock[0] += timedelta(seconds=46)
        assert telemetry.snapshot()['collector']['availability'] == 'stale'
        assert telemetry.snapshot()['collector']['instances'][0]['stream_status'] == 'stale'
        telemetry._write_state()
        assert telemetry.snapshot()['collector']['availability'] == 'fresh'
        assert telemetry.snapshot()['collector']['instances'][0]['stream_status'] == 'stale'
        telemetry.observe('stream_activity')
        telemetry._write_state()
        assert telemetry.snapshot()['collector']['instances'][0]['stream_status'] == 'connected'
        telemetry.observe('stream_disconnected')
        assert telemetry.snapshot()['collector']['instances'][0]['stream_status'] == 'disconnected'
        second, _ = monitor(telemetry.client)
        second.start_collector()
        second.close()
        assert len(telemetry.snapshot()['collector']['instances']) == 2
    finally:
        telemetry.close()
    assert not telemetry.thread.is_alive()
    assert telemetry.snapshot()['collector']['instances'][0]['phase'] == 'stopped'


def test_daily_best_effort_attempts_retention_and_queue_null():
    telemetry, clock = monitor()
    telemetry.observe('attempt'); telemetry.observe('attempt'); telemetry.observe('http_error', 429)
    snapshot = telemetry.snapshot()
    assert snapshot['x_requests']['observed_attempts'] == 2
    assert snapshot['x_requests']['http_errors'] == 1
    assert snapshot['x_requests']['billing_usage'] is None
    assert telemetry.client.ttls['test:telemetry:requests:2026-10-15'] == 604800
    assert snapshot['queue']['unread'] == 2
    assert snapshot['queue']['pending'] == 3
    telemetry.client.groups[0]['lag'] = None
    assert telemetry.snapshot()['queue']['unread'] is None
    telemetry.client.groups = []
    assert telemetry.snapshot()['queue']['status'] == 'group_missing'
    assert set(telemetry.client.commands) == {'xinfo_groups', 'xlen'}
    clock[0] += timedelta(days=1)
    assert telemetry.snapshot()['x_requests']['observed_attempts'] == 0


def test_missing_redis_is_unknown_and_observation_failures_do_not_escape():
    class BrokenRedis(FakeRedis):
        def pipeline(self): raise RuntimeError('secret URL')
        def zrevrangebyscore(self, *args, **kwargs): raise RuntimeError('secret URL')
        def hgetall(self, key): raise RuntimeError('secret URL')
        def xinfo_groups(self, key): raise RuntimeError('secret URL')
    telemetry, _ = monitor(BrokenRedis())
    telemetry.observe('attempt')
    snapshot = telemetry.snapshot()
    assert snapshot['x_requests']['observed_attempts'] is None
    assert snapshot['collector']['availability'] == 'unavailable'
    assert snapshot['queue']['status'] == 'unavailable'
    assert 'secret' not in str(snapshot)
    class MissingRedis(FakeRedis):
        def xinfo_groups(self, key): raise ResponseError('no such key')
    telemetry, _ = monitor(MissingRedis())
    assert telemetry.snapshot()['queue']['status'] == 'stream_missing'
    assert telemetry.snapshot()['queue']['retained'] is None


def test_x_api_counts_requests_and_blank_stream_heartbeats(monkeypatch):
    events = []
    api = XApi('secret', observer=lambda event, status: events.append((event, status)))
    monkeypatch.setattr('apps.x_api.urlopen', lambda *args, **kwargs: BytesIO(b'\r\n{"data":{"id":"1"}}\n'))
    with pytest.raises(XApiError):
        list(api.iter_filtered_stream(stop_after_seconds=10))
    assert events.count(('attempt', None)) == 1
    assert events.count(('stream_activity', None)) == 2
    assert events.count(('stream_keepalive', None)) == 1
    assert events[1] == ('stream_connected', None)
    assert events[-1] == ('stream_disconnected', None)
    assert ('stream_error', None) in events
    assert 'secret' not in str(events)


@pytest.mark.parametrize('error,event', [(HTTPError('https://secret', 429, 'secret', {}, BytesIO(b'{}')), 'http_error'), (URLError('secret'), 'network_error')])
def test_x_api_failures_observed_without_sensitive_payload(monkeypatch, error, event):
    events = []
    api = XApi('secret', observer=lambda name, status: events.append((name, status)))
    def fail(*args, **kwargs): raise error
    monkeypatch.setattr('apps.x_api.urlopen', fail)
    with pytest.raises(XApiError): api.lookup_user('private')
    assert events[0] == ('attempt', None)
    assert events[1][0] == event
    assert 'secret' not in str(events)


def test_broken_observer_does_not_change_http_business_result(monkeypatch):
    def fail(*args): raise RuntimeError('monitor failed')
    api = XApi('secret', observer=fail)
    monkeypatch.setattr('apps.x_api.urlopen', lambda *args, **kwargs: BytesIO(b'{"data":{"id":"1","username":"a","name":"A"}}'))
    assert api.lookup_user('a').id == '1'


def test_telemetry_admin_permission_and_safe_response(client, app, settings):
    auth = login(client, settings, 99110)
    telemetry, _ = monitor()
    app.state.telemetry = telemetry
    assert client.get('/api/v1/admin/telemetry').status_code == 403
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, auth['user']['id']).is_platform_admin = True
        db.commit()
    result = client.get('/api/v1/admin/telemetry')
    assert result.status_code == 200
    assert result.json()['x_requests']['completeness'] == 'best_effort'
    assert result.json()['queue']['pending'] == 3


def test_stream_normal_stop_and_invalid_json_always_disconnect(monkeypatch):
    events = []
    api = XApi('secret', observer=lambda event, status: events.append((event, status)))
    monkeypatch.setattr('apps.x_api.urlopen', lambda *args, **kwargs: BytesIO(b'{invalid\n'))
    assert list(api.iter_filtered_stream(stop_after_seconds=10, should_stop=lambda: True)) == []
    assert events == [('attempt', None), ('stream_connected', None), ('stream_disconnected', None)]
    events.clear()
    with pytest.raises(XApiError, match='invalid_response'):
        list(api.iter_filtered_stream(stop_after_seconds=10))
    assert ('stream_error', None) in events
    assert events[-1] == ('stream_disconnected', None)


def test_instance_history_expires_and_last_error_keeps_only_safe_fields():
    telemetry, clock = monitor()
    telemetry.start_collector()
    try:
        telemetry.observe('http_error', 403)
        state = telemetry.snapshot()['collector']['instances'][0]
        assert state['last_error'] == {'code': 'http_error', 'http_status': 403, 'at': clock[0].isoformat()}
        clock[0] += timedelta(days=2)
        assert telemetry.snapshot()['collector']['availability'] == 'never_observed'
    finally:
        telemetry.close()


def test_count_read_failure_does_not_hide_healthy_collector():
    class PartialRedis(FakeRedis):
        def hgetall(self, key):
            if ':requests:' in key: raise RuntimeError('counter unavailable')
            return super().hgetall(key)
    telemetry, _ = monitor(PartialRedis())
    telemetry.start_collector()
    try:
        snapshot = telemetry.snapshot()
        assert snapshot['x_requests']['status'] == 'unavailable'
        assert snapshot['collector']['availability'] == 'fresh'
        assert len(snapshot['collector']['instances']) == 1
    finally:
        telemetry.close()


def test_counter_write_failure_does_not_prevent_error_state():
    class PartialRedis(FakeRedis):
        def hincrby(self, *args): raise RuntimeError('counter unavailable')
    telemetry, clock = monitor(PartialRedis())
    telemetry.start_collector()
    try:
        telemetry.observe('http_error', 429)
        error = telemetry.snapshot()['collector']['instances'][0]['last_error']
        assert error == {'code': 'http_error', 'http_status': 429, 'at': clock[0].isoformat()}
    finally:
        telemetry.close()


def test_collector_snapshot_bounds_queries_and_returns_recent_instances_first():
    telemetry, clock = monitor()
    telemetry.state = {'started_at': clock[0].isoformat(), 'phase': 'maintenance', 'stream_status': 'disconnected'}
    for index in range(25):
        telemetry.instance_id = f'instance-{index}'
        clock[0] += timedelta(seconds=1)
        telemetry._write_state()
    reads = []
    original = telemetry.client.hgetall
    def record(key):
        reads.append(key)
        return original(key)
    telemetry.client.hgetall = record
    snapshot = telemetry.snapshot()['collector']
    assert snapshot['instances_truncated'] is True
    assert len(snapshot['instances']) == 20
    assert snapshot['instances'][0]['instance_id'] == 'instance-24'
    assert snapshot['instances'][-1]['instance_id'] == 'instance-5'
    assert sum(':collector:' in key for key in reads) == 20


def test_worker_heartbeat_is_separate_from_cycle_progress_and_stopped_state():
    telemetry, clock = monitor()
    telemetry.start_worker()
    try:
        telemetry.worker_cycle_completed()
        cycle = telemetry.snapshot()['worker']['instances'][0]['last_cycle_completed_at']
        clock[0] += timedelta(minutes=11)
        telemetry.phase('polling')
        worker = telemetry.snapshot()['worker']
        assert worker['availability'] == 'fresh'
        assert worker['instances'][0]['last_cycle_completed_at'] == cycle
        assert telemetry.snapshot()['collector']['availability'] == 'never_observed'
        clock[0] += timedelta(seconds=46)
        assert telemetry.snapshot()['worker']['instances'][0]['heartbeat_status'] == 'stale'
        telemetry.worker_queue_error()
        assert telemetry.snapshot()['worker']['instances'][0]['last_error']['code'] == 'queue_error'
    finally:
        telemetry.close()
    worker = telemetry.snapshot()['worker']
    assert worker['availability'] == 'stale'
    assert worker['instances'][0]['heartbeat_status'] == 'stopped'
    assert not telemetry.thread.is_alive()


def test_worker_storage_failure_isolated_from_collector_and_business_loop():
    class PartialRedis(FakeRedis):
        def zrevrangebyscore(self, key, *args, **kwargs):
            if key.endswith(':workers'):
                raise RuntimeError('private connection')
            return super().zrevrangebyscore(key, *args, **kwargs)
        def pipeline(self):
            raise RuntimeError('private connection')
    telemetry, _ = monitor(PartialRedis())
    telemetry.start_worker()
    try:
        telemetry.worker_cycle_completed()
        telemetry.worker_queue_error()
        snapshot = telemetry.snapshot()
        assert snapshot['worker']['availability'] == 'unavailable'
        assert snapshot['collector']['availability'] == 'never_observed'
        assert 'private' not in str(snapshot)
    finally:
        telemetry.close()


def test_keepalive_is_separate_from_post_activity_and_survives_snapshot():
    telemetry, clock = monitor()
    telemetry.start_collector()
    try:
        telemetry.observe('stream_connected')
        assert telemetry.snapshot()['collector']['instances'][0]['last_keepalive_at'] is None
        clock[0] += timedelta(seconds=10)
        telemetry.observe('stream_activity')
        telemetry._write_state()
        assert telemetry.snapshot()['collector']['instances'][0]['last_keepalive_at'] is None
        clock[0] += timedelta(seconds=5)
        telemetry.observe('stream_activity')
        telemetry.observe('stream_keepalive')
        expected = clock[0].isoformat()
        clock[0] += timedelta(seconds=10)
        telemetry.observe('stream_activity')
        telemetry._write_state()
        item = telemetry.snapshot()['collector']['instances'][0]
        assert item['last_keepalive_at'] == expected
        assert item['last_stream_activity_at'] == clock[0].isoformat()
        assert item['stream_status'] == 'connected'
    finally:
        telemetry.close()

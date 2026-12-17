import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from apps.collector import main
from apps.x_api import XApiError


class PlannedStop:
    def __init__(self, wait_count):
        self.wait_count = wait_count
        self.waits = []

    def is_set(self):
        return len(self.waits) >= self.wait_count

    def wait(self, timeout):
        self.waits.append(timeout)
        return self.is_set()


def configure_worker(monkeypatch, stream_results, desired=1):
    result = SimpleNamespace(sources=SimpleNamespace(verified=0, invalid=0, deferred=0),
        rules=SimpleNamespace(desired=desired, created=0, deleted=0, adopted=0),
        compensated_posts=0, tasks_enqueued=0)
    service = Mock()
    service.run_once.return_value = result
    service.consume_stream.side_effect = stream_results
    resources = {name: Mock() for name in ('RedisDeliveryQueue', 'MetricRecorder', 'Telemetry')}
    for name, resource in resources.items():
        monkeypatch.setattr(main, name, Mock(return_value=resource))
    monkeypatch.setattr(main, 'XApi', Mock())
    monkeypatch.setattr(main, 'XRequestBudget', Mock())
    monkeypatch.setattr(main, 'CollectorService', Mock(return_value=service))
    settings = SimpleNamespace(redis_url='unused', delivery_queue_stream='unused', delivery_worker_group='unused',
        x_api_timeout_seconds=30, x_compensation_max_pages=3, delivery_enqueue_batch_size=100,
        x_stream_rule_sync_interval_seconds=17, x_stream_connection_seconds=60)
    database = SimpleNamespace(session_factory=Mock())
    return database, settings, service, resources


def test_workspace_uses_upstream_retry_after_without_inflating_later_backoff(monkeypatch):
    database, settings, service, resources = configure_worker(monkeypatch, [
        XApiError(429, 'limited', 'synthetic', retry_after=900),
        XApiError(429, 'limited', 'synthetic'),
        0,
        XApiError(429, 'limited', 'synthetic'),
    ])
    stopped = PlannedStop(3)
    main.run_workspace(database, settings, 'workspace', 'synthetic', stopped, logging.getLogger('test'))
    assert stopped.waits == [900, 2, 1]
    assert service.run_once.call_count == 4
    assert service.consume_stream.call_count == 4
    for resource in resources.values():
        resource.close.assert_called_once()


def test_workspace_retry_wait_keeps_exponential_floor_and_cap(monkeypatch):
    errors = [XApiError(429, 'limited', 'synthetic', retry_after=value)
        for value in (0, -1, 1, None, None, None, None, None)]
    database, settings, service, _ = configure_worker(monkeypatch, errors)
    stopped = PlannedStop(len(errors))
    main.run_workspace(database, settings, 'workspace', 'synthetic', stopped, logging.getLogger('test'))
    assert stopped.waits == [1, 2, 4, 8, 16, 32, 60, 60]
    assert service.run_once.call_count == len(errors)


def test_workspace_retry_after_wait_is_interrupted_by_stop(monkeypatch):
    database, settings, service, resources = configure_worker(monkeypatch, [
        XApiError(429, 'limited', 'synthetic', retry_after=900),
    ])
    stopped = threading.Event()
    entered_wait = threading.Event()
    original_wait = stopped.wait
    waits = []

    def observe_wait(timeout):
        waits.append(timeout)
        entered_wait.set()
        return original_wait(timeout)

    stopped.wait = observe_wait
    worker = threading.Thread(target=main.run_workspace,
        args=(database, settings, 'workspace', 'synthetic', stopped, logging.getLogger('test')))
    worker.start()
    try:
        assert entered_wait.wait(1), 'worker did not enter the upstream backoff'
        assert waits == [900]
        assert service.run_once.call_count == 1
        stopped.set()
        worker.join(timeout=1)
        assert not worker.is_alive(), 'stop must interrupt a long retry-after wait'
    finally:
        stopped.set()
        worker.join(timeout=1)
    for resource in resources.values():
        resource.close.assert_called_once()


def test_successful_idle_maintenance_resets_backoff_without_waiting_extra(monkeypatch):
    database, settings, service, _ = configure_worker(monkeypatch, [], desired=0)
    idle_result = service.run_once.return_value
    service.run_once.side_effect = [
        XApiError(429, 'limited', 'synthetic', retry_after=120),
        idle_result,
        XApiError(429, 'limited', 'synthetic'),
    ]
    stopped = PlannedStop(3)
    main.run_workspace(database, settings, 'workspace', 'synthetic', stopped, logging.getLogger('test'))
    assert stopped.waits == [120, 17, 1]
    service.consume_stream.assert_not_called()

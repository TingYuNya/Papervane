from types import SimpleNamespace

import apps.worker.main as worker_main
from apps.api.app.config import Settings
from apps.delivery_queue import DeliveryQueueError
from apps.telemetry import Telemetry
from apps.api.tests.test_telemetry import FakeRedis


def test_worker_entrypoint_records_queue_failure_recovery_and_shutdown(monkeypatch, caplog):
    telemetry = Telemetry('', stream_name='test', group_name='workers', client=FakeRedis())
    handlers = {}
    snapshots = []
    starts = []
    settings = Settings(_env_file=None, telegram_bot_token='test-only', x_api_bearer_token='')
    class Queue:
        def __init__(self, *args, **kwargs): pass
        def close(self): pass
    class Service:
        def __init__(self, *args, **kwargs): self.cycles = 0
        def initialize(self):
            starts.append(True)
            if len(starts) == 1:
                raise DeliveryQueueError('synthetic private startup failure')
        def run_once(self, **kwargs):
            self.cycles += 1
            if self.cycles == 1:
                raise DeliveryQueueError('queue unavailable')
            if self.cycles == 2:
                raise RuntimeError('synthetic private database failure')
            handlers[worker_main.signal.SIGTERM](None, None)
            return SimpleNamespace(processed=0)
    monkeypatch.setattr(worker_main, 'Settings', lambda: settings)
    monkeypatch.setattr(worker_main, 'Database', lambda *_: SimpleNamespace(session_factory=None, dispose=lambda: None))
    monkeypatch.setattr(worker_main, 'RedisDeliveryQueueConsumer', Queue)
    monkeypatch.setattr(worker_main, 'RedisDeliveryQueue', Queue)
    monkeypatch.setattr(worker_main, 'DeliveryWorkerService', Service)
    monkeypatch.setattr(worker_main, 'TelegramApi', lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_main, 'CredentialObserver', lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_main, 'MetricRecorder', lambda *args, **kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(worker_main, 'Telemetry', lambda *args, **kwargs: telemetry)
    monkeypatch.setattr(worker_main.signal, 'signal', lambda name, handler: handlers.update({name: handler}))
    monkeypatch.setattr(worker_main.time, 'sleep', lambda _: snapshots.append(telemetry.snapshot()['worker']))
    worker_main.main()
    assert len(starts) == 3 and len(snapshots) == 3
    assert 'synthetic private' not in caplog.text
    assert snapshots[0]['instances'][0]['phase'] == 'backoff'
    assert snapshots[0]['instances'][0]['last_error']['code'] == 'queue_error'
    final = telemetry.snapshot()['worker']['instances'][0]
    assert final['heartbeat_status'] == 'stopped'
    assert final['last_cycle_completed_at'] is not None
    assert not telemetry.thread.is_alive()

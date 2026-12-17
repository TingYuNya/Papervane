from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from apps.alerts import operational_alerts
from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, Subscription, SubscriptionStatus
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_telemetry import monitor


def test_stream_threshold_recovery_no_rules_and_missing_observation(client, app, settings):
    _, _, _, rule = seed_history(client, app, settings, 0)
    telemetry, clock = monitor()
    with app.state.database.session_factory() as db:
        assert operational_alerts(db, telemetry.snapshot())['checks']['stream'] == 'unknown'
        telemetry.start_collector()
        try:
            clock[0] += timedelta(seconds=119)
            assert operational_alerts(db, telemetry.snapshot())['checks']['stream'] == 'ok'
            clock[0] += timedelta(seconds=1)
            alerts = operational_alerts(db, telemetry.snapshot())
            assert alerts['checks']['stream'] == 'alert'
            assert any(item['code'] == 'stream_inactive' for item in alerts['items'])
            telemetry.observe('stream_connected')
            assert operational_alerts(db, telemetry.snapshot())['checks']['stream'] == 'ok'
            db.get(Subscription, rule['id']).status = SubscriptionStatus.paused
            db.commit()
            clock[0] += timedelta(minutes=10)
            assert operational_alerts(db, telemetry.snapshot())['checks']['stream'] == 'not_required'
        finally:
            telemetry.close()


def test_worker_offline_and_slow_loop_are_different_and_recover(client, app, settings):
    seed_history(client, app, settings, 0)
    telemetry, clock = monitor()
    telemetry.start_worker()
    with app.state.database.session_factory() as db:
        try:
            telemetry.worker_cycle_completed()
            clock[0] += timedelta(seconds=46)
            assert any(item['code'] == 'worker_unresponsive' for item in operational_alerts(db, telemetry.snapshot())['items'])
            clock[0] += timedelta(minutes=10)
            telemetry.phase('polling')
            assert any(item['code'] == 'worker_cycle_slow' for item in operational_alerts(db, telemetry.snapshot())['items'])
            telemetry.worker_cycle_completed()
            assert operational_alerts(db, telemetry.snapshot())['checks']['worker'] == 'ok'
        finally:
            telemetry.close()
        assert operational_alerts(db, telemetry.snapshot())['checks']['worker'] == 'alert'


def test_backlog_uses_due_time_and_ignores_disabled_rules(client, app, settings):
    _, _, _, rule = seed_history(client, app, settings, 3)
    telemetry, clock = monitor()
    with app.state.database.session_factory() as db:
        tasks = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)).all()
        for task in tasks:
            task.status = DeliveryTaskStatus.queued
            task.created_at = clock[0] - timedelta(hours=2)
        tasks[0].next_attempt_at = clock[0] + timedelta(minutes=1)
        tasks[1].next_attempt_at = clock[0] - timedelta(seconds=299)
        tasks[2].next_attempt_at = clock[0] - timedelta(seconds=300)
        db.commit()
        alerts = operational_alerts(db, telemetry.snapshot())
        overdue = [item for item in alerts['items'] if item['code'] == 'queue_overdue']
        assert len(overdue) == 1 and overdue[0]['count'] == 1
        tasks[2].status = DeliveryTaskStatus.sent
        db.commit()
        assert operational_alerts(db, telemetry.snapshot())['checks']['queue'] == 'ok'
        clock[0] += timedelta(minutes=10)
        db.get(Subscription, rule['id']).status = SubscriptionStatus.paused
        db.commit()
        assert operational_alerts(db, telemetry.snapshot())['checks']['queue'] == 'ok'


@pytest.mark.parametrize('newest_status,expected', [('failed', 'alert'), ('sent', 'ok'), ('uncertain', 'ok')])
def test_only_three_consecutive_failed_outcomes_trigger(client, app, settings, newest_status, expected):
    seed_history(client, app, settings, 3)
    telemetry, clock = monitor()
    with app.state.database.session_factory() as db:
        tasks = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)).all()
        for index, task in enumerate(tasks):
            task.status = DeliveryTaskStatus.failed
            task.updated_at = clock[0] - timedelta(seconds=3 - index)
        tasks[-1].status = DeliveryTaskStatus(newest_status)
        db.commit()
        assert operational_alerts(db, telemetry.snapshot())['checks']['channel_failures'] == expected


def test_database_failure_is_unknown_without_leaking_error():
    class UnavailableDatabase:
        def scalar(self, _): raise OperationalError('private query', {}, Exception('credential'))
        def rollback(self): pass
    telemetry, _ = monitor()
    result = operational_alerts(UnavailableDatabase(), telemetry.snapshot())
    assert result['status'] == 'unavailable'
    assert result['items'] == []
    assert set(result['checks'].values()) == {'unknown'}
    assert 'credential' not in str(result)


def test_truncated_observations_do_not_claim_all_processes_are_down(client, app, settings):
    seed_history(client, app, settings, 0)
    telemetry, clock = monitor()
    telemetry.start_worker()
    try:
        clock[0] += timedelta(seconds=46)
        snapshot = telemetry.snapshot()
        snapshot['worker']['instances_truncated'] = True
        with app.state.database.session_factory() as db:
            result = operational_alerts(db, snapshot)
        assert result['checks']['worker'] == 'unknown'
        assert not any(item['code'] == 'worker_unresponsive' for item in result['items'])
    finally:
        telemetry.close()

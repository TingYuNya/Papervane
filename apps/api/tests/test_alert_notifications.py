from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api.app.db import AlertNotification, AlertScanState, Base, Database, OperationalAlert, TelegramUser
from apps.bot.telegram_api import TelegramApiError
from apps.notifications.service import AlertNotificationService, configuration_status, panel_url


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    database = Database(f"sqlite:///{tmp_path / 'notifications.db'}")
    Base.metadata.create_all(database.engine)
    with database.session_factory() as db:
        db.add(AlertScanState(id=1, last_scan_status='never'))
        db.add_all([TelegramUser(id='one', telegram_id=11, first_name='One', is_platform_admin=True),
                    TelegramUser(id='two', telegram_id=22, first_name='Two', is_platform_admin=True),
                    TelegramUser(id='other', telegram_id=33, first_name='Other', is_platform_admin=False)])
        db.commit()
    now = [datetime(2026, 10, 16, tzinfo=timezone.utc)]
    sample = {'worker': {'instances': [{'heartbeat_status': 'fresh'}], 'instances_truncated': False}}
    evaluation = {'status': 'ok', 'checks': {'queue': 'alert', 'channel_failures': 'ok', 'stream': 'ok', 'worker': 'ok'},
                  'items': [{'code': 'queue_overdue', 'channel_id': 'channel', 'channel_title': 'Safe\nTitle', 'count': 2}], 'truncated': False}
    monkeypatch.setattr('apps.notifications.service.operational_alerts', lambda db, snapshot, **kwargs: evaluation)
    calls = []
    def send(method, **params):
        calls.append(params)
        return {'message_id': len(calls)}
    api = SimpleNamespace(call=send)
    service = AlertNotificationService(database.session_factory, SimpleNamespace(snapshot=lambda: sample), api,
        enabled=True, recipient_ids=(11, 22, 33), web_app_url='https://example.test/base?secret=abc#fragment', clock=lambda: now[0])
    yield SimpleNamespace(database=database, now=now, sample=sample, evaluation=evaluation, calls=calls, api=api, service=service)
    database.dispose()


def records(scenario):
    with scenario.database.session_factory() as db:
        return db.scalars(select(AlertNotification).order_by(AlertNotification.created_at, AlertNotification.id)).all()


def test_once_per_episode_recovery_and_recurrence(scenario):
    s = scenario
    s.service.run_once()
    s.service.run_once()
    assert len(s.calls) == 2
    assert {call['chat_id'] for call in s.calls} == {11, 22}
    assert s.calls[0]['reply_markup']['inline_keyboard'][0][0]['callback_data'].startswith('notice:')
    assert 'SafeTitle' in s.calls[0]['text']
    original = s.evaluation['items']
    s.evaluation['items'], s.evaluation['checks']['queue'] = [], 'ok'
    s.service.run_once()
    assert len(s.calls) == 4
    assert '不代表历史任务成功' in s.calls[-1]['text']
    s.evaluation['items'], s.evaluation['checks']['queue'] = original, 'alert'
    s.service.run_once()
    assert len(s.calls) == 6
    assert sorted(item.episode for item in records(s)) == [1, 1, 1, 1, 2, 2]


@pytest.mark.parametrize('code,expected', [(403, 'failed'), (429, 'failed'), (500, 'uncertain'), (None, 'uncertain')])
def test_failed_recipient_does_not_block_or_retry(scenario, code, expected):
    s = scenario
    def send(method, **params):
        s.calls.append(params)
        if params['chat_id'] == 11:
            raise TelegramApiError(method, code, 'SECRET raw error')
        return {'message_id': 9}
    s.api.call = send
    s.service.run_once()
    s.service.run_once()
    assert len(s.calls) == 2
    states = {item.recipient_user_id: item for item in records(s)}
    assert states['one'].status == expected
    assert 'SECRET' not in str(states['one'].error_code)
    assert states['two'].status == 'sent'
    s.evaluation['items'], s.evaluation['checks']['queue'] = [], 'ok'
    s.service.run_once()
    assert len(s.calls) == (3 if expected == 'failed' else 4)


def test_unknown_and_truncated_do_not_resolve(scenario):
    s = scenario
    s.service.run_once()
    s.evaluation['items'], s.evaluation['checks']['queue'] = [], 'unknown'
    s.service.run_once()
    s.evaluation['checks']['queue'], s.evaluation['truncated'] = 'ok', True
    s.service.run_once()
    assert len(s.calls) == 2
    with s.database.session_factory() as db:
        assert db.scalar(select(OperationalAlert)).active


def test_pending_transition_and_revoked_recipient_skipped(scenario):
    s = scenario
    s.service.batch_size = 0
    s.service.run_once()
    with s.database.session_factory() as db:
        db.get(TelegramUser, 'one').is_platform_admin = False
        db.commit()
    s.service.batch_size = 20
    s.service.run_once()
    assert len(s.calls) == 1
    assert sorted(item.status for item in records(s)) == ['sent', 'skipped']


def test_disappeared_before_claim_is_skipped_without_recovery(scenario):
    s = scenario
    s.service.batch_size = 0
    s.service.run_once()
    s.evaluation['items'], s.evaluation['checks']['queue'] = [], 'ok'
    s.service.batch_size = 20
    s.service.run_once()
    assert not s.calls
    assert all(item.status == 'skipped' for item in records(s))


def test_concurrent_scans_claim_once(scenario):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: scenario.service.run_once(), range(2)))
    assert len(results) == 2
    assert len(scenario.calls) == 2
    assert len(records(scenario)) == 2


def test_interrupted_and_late_success_remains_uncertain(scenario):
    s = scenario
    def send(method, **params):
        s.calls.append(params)
        s.now[0] += timedelta(minutes=16)
        with s.database.session_factory() as db:
            item = db.scalar(select(AlertNotification).where(AlertNotification.status == 'sending'))
            item.status, item.error_code = 'uncertain', 'send_interrupted'
            db.commit()
        return {'message_id': 99}
    s.api.call = send
    s.service.run_once()
    assert all(item.status == 'uncertain' and item.telegram_message_id == 99 for item in records(s))
    s.service.run_once()
    assert len(s.calls) == 2


def test_stale_sending_reconciled_without_resend(scenario):
    s = scenario
    s.service.batch_size = 0
    s.service.run_once()
    with s.database.session_factory() as db:
        for item in db.scalars(select(AlertNotification)):
            item.status, item.started_at = 'sending', s.now[0] - timedelta(minutes=16)
        db.commit()
    s.service.batch_size = 20
    s.service.run_once()
    assert all(item.status == 'uncertain' and item.error_code == 'send_interrupted' for item in records(s))
    assert not s.calls


def test_disabled_and_invalid_configuration_no_scan_or_send(scenario):
    s = scenario
    s.service.enabled = False
    assert s.service.run_once()['status'] == 'disabled'
    assert not records(s)
    s.service.enabled = True
    assert s.service.run_once()['processed'] == 2
    assert panel_url('http://example.test') is None
    assert panel_url('https://user:secret@example.test') is None


def test_worker_recovery_requires_fresh_complete_evidence(scenario):
    s = scenario
    s.evaluation['items'] = [{'code': 'worker_cycle_slow', 'instance_id': 'a'}, {'code': 'worker_cycle_slow', 'instance_id': 'b'}]
    s.evaluation['checks']['worker'] = 'alert'
    s.service.run_once()
    assert len(s.calls) == 2
    s.evaluation['items'] = []
    s.evaluation['checks']['worker'] = 'ok'
    s.sample['worker']['instances_truncated'] = True
    s.service.run_once()
    assert len(s.calls) == 2
    s.sample['worker']['instances_truncated'] = False
    s.service.run_once()
    assert len(s.calls) == 4


def test_not_required_resolution_distinct(scenario):
    s = scenario
    s.evaluation['items'] = [{'code': 'stream_inactive'}]
    s.evaluation['checks']['stream'] = 'alert'
    s.service.run_once()
    s.evaluation['items'], s.evaluation['checks']['stream'] = [], 'not_required'
    s.service.run_once()
    assert '不再适用' in s.calls[-1]['text']
    assert {item.resolution for item in records(s) if item.phase == 'resolved'} == {'not_required'}


def test_batch_processes_backlog_without_starvation(scenario):
    s = scenario
    s.evaluation['items'] = [{'code': 'queue_overdue', 'channel_id': str(i)} for i in range(25)]
    s.service.batch_size = 20
    for _ in range(3):
        s.service.run_once()
    assert len(s.calls) == 50
    assert len(records(s)) == 50


def test_status_endpoint_admin_only_and_safe(client, app, settings):
    from apps.api.tests.test_workspace_resources import login
    auth = login(client, settings, 99110)
    assert client.get('/api/v1/admin/alert-notifications').status_code == 403
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, auth['user']['id']).is_platform_admin = True
        db.commit()
    response = client.get('/api/v1/admin/alert-notifications')
    assert response.status_code == 200
    data = response.json()
    assert data['configuration_status'] == 'disabled'
    assert data['last_scan_status'] == 'never'
    assert data['items'] == []
    assert settings.telegram_bot_token not in response.text


def test_stop_prevents_claim(scenario):
    s = scenario
    s.service.should_stop = lambda: True
    s.service.run_once()
    assert not s.calls
    assert all(item.status == 'pending' for item in records(s))


def test_configuration_status():
    settings = SimpleNamespace(channel_alerts_enabled=False, operational_alerts_enabled=True, telegram_bot_token=None, telegram_web_app_url=None, alert_recipient_ids=())
    assert configuration_status(settings) == 'missing_bot'
    settings.telegram_bot_token = 'synthetic'
    assert configuration_status(settings) == 'missing_recipients'
    settings.telegram_web_app_url = 'https://example.test'
    assert configuration_status(settings) == 'missing_recipients'
    settings.alert_recipient_ids = (11,)
    assert configuration_status(settings) == 'ready'


def test_invalid_response_uncertain(scenario):
    scenario.api.call = lambda *args, **kwargs: {'message_id': True}
    scenario.service.run_once()
    assert all(item.status == 'uncertain' and item.error_code == 'invalid_send_response' for item in records(scenario))


def test_full_evaluator_includes_channels_beyond_api_limit(client, app, settings):
    from apps.alerts import operational_alerts
    from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, TelegramChannel, ChannelStatus
    from apps.api.app.db import Subscription, SubscriptionStatus
    from apps.api.tests.test_delivery_pagination import seed_history
    from apps.api.tests.test_telemetry import monitor
    workspace, channel, source, rule = seed_history(client, app, settings, 25)
    telemetry, clock = monitor()
    with app.state.database.session_factory() as db:
        for index, task in enumerate(db.scalars(select(DeliveryTask)).all()):
            target = TelegramChannel(workspace_id=workspace, telegram_chat_id=-100000-index, title=f'Channel {index}', status=ChannelStatus.active, bot_can_post=True)
            db.add(target)
            db.flush()
            task.channel_id, task.status = target.id, DeliveryTaskStatus.queued
            # Each alert must refer to a real, active rule in that channel.
            subscription = Subscription(workspace_id=workspace, channel_id=target.id,
                                        x_source_id=source["id"], status=SubscriptionStatus.active)
            db.add(subscription)
            db.flush()
            task.subscription_id = subscription.id
            task.created_at = clock[0] - timedelta(minutes=6)
        db.commit()
        public = operational_alerts(db, telemetry.snapshot())
        internal = operational_alerts(db, telemetry.snapshot(), limit=None)
        assert len([item for item in public['items'] if item['code'] == 'queue_overdue']) == 20
        assert public['truncated']
        assert len([item for item in internal['items'] if item['code'] == 'queue_overdue']) == 25
        assert not internal['truncated']



def test_status_timestamps_explicit_utc(client, app, settings):
    from apps.api.tests.test_workspace_resources import login
    auth = login(client, settings, 99111)
    timestamp = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, auth['user']['id']).is_platform_admin = True
        db.add(AlertScanState(id=1, last_scan_status='ok', last_scan_at=timestamp))
        alert = OperationalAlert(fingerprint='stream_inactive:global', code='stream_inactive', detail={}, first_observed_at=timestamp, last_observed_at=timestamp)
        db.add(alert)
        db.flush()
        db.add(AlertNotification(alert_id=alert.id, episode=1, phase='firing', recipient_user_id=auth['user']['id'], status='sent', created_at=timestamp, finished_at=timestamp))
        db.commit()
    data = client.get('/api/v1/admin/alert-notifications').json()
    for value in (data['last_scan_at'], data['items'][0]['created_at'], data['items'][0]['finished_at']):
        assert value.endswith(('Z', '+00:00'))
        assert datetime.fromisoformat(value) == timestamp


@pytest.mark.parametrize('rejected', [False, True])
def test_recovery_waits_for_inflight_firing_and_skips_rejection(scenario, rejected):
    from threading import Event
    s = scenario
    s.service.recipient_ids = (11,)
    entered, release = Event(), Event()
    def send(method, **params):
        s.calls.append(params)
        if len(s.calls) == 1:
            entered.set()
            assert release.wait(5)
            if rejected:
                raise TelegramApiError(method, 403, 'synthetic rejection')
        return {'message_id': len(s.calls)}
    s.api.call = send
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(s.service.run_once)
        assert entered.wait(5)
        s.evaluation['items'], s.evaluation['checks']['queue'] = [], 'ok'
        s.service.run_once()
        assert len(s.calls) == 1
        assert any(item.phase == 'resolved' and item.status == 'pending' for item in records(s))
        release.set()
        future.result(timeout=5)
    s.service.run_once()
    assert len(s.calls) == (1 if rejected else 2)
    assert next(item for item in records(s) if item.phase == 'resolved').status == ('skipped' if rejected else 'sent')


def test_stream_restart_grace_does_not_clear_existing_alarm(scenario):
    s = scenario
    s.evaluation['items'] = [{'code': 'stream_inactive'}]
    s.evaluation['checks']['stream'] = 'alert'
    s.sample['collector'] = {'instances': [{'stream_status': 'disconnected', 'phase': 'starting'}]}
    s.service.run_once()
    s.evaluation['items'], s.evaluation['checks']['stream'] = [], 'ok'
    s.service.run_once()
    assert len(s.calls) == 2
    s.sample['collector']['instances'][0]['stream_status'] = 'connected'
    s.service.run_once()
    assert len(s.calls) == 4


def test_polling_collector_alert_fires_respects_restart_grace_and_auto_resolves(client, app, settings):
    from apps.api.tests.test_delivery_pagination import seed_history
    from apps.api.tests.test_telemetry import monitor

    seed_history(client, app, settings, 0)
    with app.state.database.session_factory() as db:
        db.add(AlertScanState(id=1, last_scan_status='never'))
        db.add(TelegramUser(id='admin-poll', telegram_id=77001, first_name='Admin', is_platform_admin=True))
        db.commit()

    poll_settings = settings.model_copy(update={'x_collector_provider': 'fxtwitter', 'x_poll_interval_seconds': 60})
    telemetry, clock = monitor()
    calls = []

    def send(method, **params):
        calls.append(params)
        return {'message_id': len(calls)}

    service = AlertNotificationService(
        app.state.database.session_factory,
        telemetry,
        SimpleNamespace(call=send),
        enabled=True,
        recipient_ids=(77001,),
        web_app_url='https://example.test/panel',
        clock=lambda: clock[0],
        credential_settings=poll_settings,
    )

    telemetry.start_collector(mode='polling')
    try:
        telemetry.collector_poll_completed()
        service.run_once()
        assert calls == []

        # Stall past max(120, 60*3)=180s with fresh heartbeat -> stream_inactive fires
        clock[0] += timedelta(seconds=181)
        telemetry._write_state()
        service.run_once()
        assert len(calls) == 1
        with app.state.database.session_factory() as db:
            alert = db.scalar(select(OperationalAlert).where(OperationalAlert.code == 'stream_inactive'))
            assert alert is not None and alert.active is True

        # Freshly restarted polling instance without a completed poll stays in grace -> does NOT clear alarm
        restarted, _ = monitor(telemetry.client)
        restarted.clock = lambda: clock[0]
        restarted.start_collector(mode='polling')
        try:
            service.run_once()
            assert len(calls) == 1
            with app.state.database.session_factory() as db:
                alert = db.scalar(select(OperationalAlert).where(OperationalAlert.code == 'stream_inactive'))
                assert alert is not None and alert.active is True

            # Completing a poll within window automatically resolves stream_inactive
            restarted.collector_poll_completed()
            service.run_once()
            assert len(calls) == 2
            with app.state.database.session_factory() as db:
                alert = db.scalar(select(OperationalAlert).where(OperationalAlert.code == 'stream_inactive'))
                assert alert is not None and alert.active is False and alert.resolution == 'condition_cleared'
                phases = list(db.scalars(select(AlertNotification.phase).order_by(AlertNotification.created_at)))
                assert phases == ['firing', 'resolved']
        finally:
            restarted.close()
    finally:
        telemetry.close()


def test_polling_collector_stale_poll_or_expired_heartbeat_does_not_resolve(scenario):
    s = scenario
    s.service.credential_settings = SimpleNamespace(x_poll_interval_seconds=60)
    s.evaluation['items'] = [{'code': 'stream_inactive'}]
    s.evaluation['checks']['stream'] = 'alert'
    s.sample['observed_at'] = s.now[0].isoformat()
    s.sample['collector'] = {
        'instances': [{
            'collector_mode': 'polling',
            'stream_status': 'disconnected',
            'phase': 'idle',
            'started_at': (s.now[0] - timedelta(minutes=5)).isoformat(),
            'last_heartbeat_at': (s.now[0] - timedelta(seconds=50)).isoformat(),
            'last_poll_completed_at': (s.now[0] - timedelta(seconds=10)).isoformat(),
        }],
        'instances_truncated': False,
    }
    s.service.run_once()
    assert len(s.calls) == 2

    # Even if evaluation switches to ok, stale heartbeat (>45s) or expired poll (>=180s) must not resolve
    s.evaluation['items'], s.evaluation['checks']['stream'] = [], 'ok'
    s.service.run_once()
    assert len(s.calls) == 2

    s.sample['collector']['instances'][0]['last_heartbeat_at'] = (s.now[0] - timedelta(seconds=10)).isoformat()
    s.sample['collector']['instances'][0]['last_poll_completed_at'] = (s.now[0] - timedelta(seconds=180)).isoformat()
    s.service.run_once()
    assert len(s.calls) == 2

    # Fresh heartbeat AND recent poll (<180s) resolves cleanly
    s.sample['collector']['instances'][0]['last_poll_completed_at'] = (s.now[0] - timedelta(seconds=30)).isoformat()
    s.service.run_once()
    assert len(s.calls) == 4

from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, delete

from apps.api.app.config import Settings
from apps.api.app.db import (AlertScanState, AlertNotification, OperationalAlert, TelegramUser, WorkspaceMember,
    WorkspaceRole, ChannelAuthorization, ChannelVerificationStatus, TelegramChannel, ChannelStatus,
    XSource, XSourceStatus, Subscription, SubscriptionStatus, WorkspaceXSource, WorkspaceSourceStatus)
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_telemetry import monitor
from apps.api.tests.test_workspace_resources import login
from apps.notifications.service import AlertNotificationService, configuration_status
from apps.alerts import operational_alerts


@pytest.fixture
def channel_scenario(client, app, settings):
    workspace, channel, source, rule = seed_history(client, app, settings, 0)
    telemetry, clock = monitor()
    calls = []
    def send(method, **kwargs):
        calls.append(kwargs)
        return {'message_id': len(calls)}
    service = AlertNotificationService(app.state.database.session_factory, telemetry,
        SimpleNamespace(call=send), enabled=True, channel_alerts_enabled=True,
        web_app_url='https://panel.example/base', clock=lambda: clock[0])
    with app.state.database.session_factory() as db:
        db.add(AlertScanState(id=1, last_scan_status='never'))
        db.get(TelegramChannel, channel['id']).status = ChannelStatus.permission_lost
        db.get(TelegramChannel, channel['id']).bot_can_post = False
        db.get(Subscription, rule['id']).status = SubscriptionStatus.paused
        user_id = db.scalar(select(TelegramUser.id).where(TelegramUser.telegram_id == 88001))
        db.add(ChannelAuthorization(channel_id=channel['id'], telegram_user_id=user_id, telegram_role='administrator', verification_status=ChannelVerificationStatus.permission_lost))
        db.commit()
    yield SimpleNamespace(workspace=workspace, channel=channel['id'], source=source['id'], rule=rule['id'],
        user_id=user_id, telemetry=telemetry, clock=clock, service=service, calls=calls,
        factory=app.state.database.session_factory)
    telemetry.close()


def event(s, code='channel_permission_lost'):
    with s.factory() as db:
        return db.scalar(select(OperationalAlert).where(OperationalAlert.code == code))


def test_channel_only_recipient_deep_link_and_safe_detail(channel_scenario, client):
    s = channel_scenario
    s.service.run_once()
    s.service.run_once()
    assert len(s.calls) == 1
    alert = event(s)
    button = s.calls[0]['reply_markup']['inline_keyboard'][0][0]
    assert 'web_app' not in button
    assert urlsplit(button['url']).path == '/base/alerts'
    assert parse_qs(urlsplit(button['url']).query) == {'workspace': [s.workspace], 'channel': [s.channel], 'event': [alert.id]}
    response = client.get(f'/api/v1/workspaces/{s.workspace}/channels/{s.channel}/alerts/{alert.id}')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['detail'] == {'count': None, 'since': None}
    assert data['active'] and data['resolution'] is None
    assert set(data) == {'id', 'code', 'episode', 'active', 'resolution', 'workspace_id', 'channel_id',
                         'channel_title', 'first_observed_at', 'last_observed_at', 'resolved_at', 'detail'}


@pytest.mark.parametrize('revoke', ['member', 'authorization', 'workspace_role', 'telegram_role'])
def test_revocation_blocks_detail_and_pending_send(channel_scenario, client, revoke):
    s = channel_scenario
    s.service.batch_size = 0
    s.service.run_once()
    alert = event(s)
    with s.factory() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == s.user_id, WorkspaceMember.workspace_id == s.workspace))
        auth = db.scalar(select(ChannelAuthorization).where(ChannelAuthorization.channel_id == s.channel))
        if revoke == 'member': db.delete(member)
        elif revoke == 'authorization': db.delete(auth)
        elif revoke == 'workspace_role': member.role = WorkspaceRole.operator
        else: auth.telegram_role = 'member'
        db.commit()
    assert client.get(f'/api/v1/workspaces/{s.workspace}/channels/{s.channel}/alerts/{alert.id}').status_code == 404
    s.service.batch_size = 20
    s.service.run_once()
    assert not s.calls
    with s.factory() as db:
        assert db.scalar(select(AlertNotification)).status == 'skipped'


def test_cross_scope_and_session_required(channel_scenario, client, settings):
    s = channel_scenario
    s.service.run_once()
    alert = event(s)
    path = f'/api/v1/workspaces/{s.workspace}/channels/{s.channel}/alerts/{alert.id}'
    assert client.get(path.replace(s.workspace, 'missing')).status_code == 404
    assert client.get(path.replace(s.channel, 'missing')).status_code == 404
    assert client.get(path.replace(alert.id, 'missing')).status_code == 404
    login(client, settings, 88002)
    assert client.get(path).status_code == 404
    client.cookies.clear()
    assert client.get(path).status_code == 401


def test_platform_and_channel_union_has_correct_destinations(channel_scenario):
    s = channel_scenario
    with s.factory() as db:
        user = db.get(TelegramUser, s.user_id)
        user.is_platform_admin = True
        db.add(TelegramUser(telegram_id=99001, first_name='platform-only', is_platform_admin=True))
        own_id = user.telegram_id
        db.commit()
    s.service.recipient_ids = (own_id, 99001)
    s.service.run_once()
    assert len(s.calls) == 2
    destinations = {item['chat_id']: item['reply_markup']['inline_keyboard'][0][0]['url'] for item in s.calls}
    assert '/alerts?' in destinations[own_id]
    assert destinations[99001] == 'https://panel.example/base/admin'


def test_source_invalid_survives_paused_rules_and_unknown_telemetry(channel_scenario):
    s = channel_scenario
    with s.factory() as db:
        db.get(XSource, s.source).status = XSourceStatus.invalid
        db.commit()
        evaluation = operational_alerts(db, s.telemetry.snapshot())
        assert any(item['code'] == 'source_invalid' for item in evaluation['items'])
    s.service.run_once()
    assert event(s, 'source_invalid').active
    with s.factory() as db:
        db.get(XSource, s.source).status = XSourceStatus.pending_verification
        db.commit()
    s.service.run_once()
    assert event(s, 'source_invalid').active
    with s.factory() as db:
        db.get(XSource, s.source).status = XSourceStatus.active
        db.commit()
    s.service.run_once()
    assert event(s, 'source_invalid').resolution == 'condition_cleared'


@pytest.mark.parametrize('change', ['unlink', 'disable_link', 'disable_source', 'delete_rule'])
def test_source_detached_is_not_recovery(channel_scenario, change):
    s = channel_scenario
    with s.factory() as db:
        db.get(XSource, s.source).status = XSourceStatus.invalid
        db.commit()
    s.service.run_once()
    with s.factory() as db:
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == s.workspace))
        if change == 'unlink': db.delete(link)
        elif change == 'disable_link': link.status = WorkspaceSourceStatus.disabled
        elif change == 'disable_source': db.get(XSource, s.source).status = XSourceStatus.disabled
        else: db.delete(db.get(Subscription, s.rule))
        db.commit()
    s.service.run_once()
    assert event(s, 'source_invalid').resolution == 'not_required'


def test_permission_recovery_requires_confirmed_publishability(channel_scenario):
    s = channel_scenario
    s.service.run_once()
    with s.factory() as db:
        db.get(TelegramChannel, s.channel).status = ChannelStatus.pending_verification
        db.commit()
    s.service.run_once()
    assert event(s).active
    with s.factory() as db:
        channel = db.get(TelegramChannel, s.channel)
        channel.status, channel.bot_can_post = ChannelStatus.active, True
        db.commit()
    s.service.run_once()
    assert event(s).resolution == 'condition_cleared'
    assert len(s.calls) == 2


def test_feature_disabled_preserves_active_and_skips_pending_even_platform(channel_scenario):
    s = channel_scenario
    with s.factory() as db:
        user = db.get(TelegramUser, s.user_id)
        user.is_platform_admin = True
        s.service.recipient_ids = (user.telegram_id,)
        db.commit()
    s.service.batch_size = 0
    s.service.run_once()
    s.service.channel_alerts_enabled = False
    s.service.batch_size = 20
    s.service.run_once()
    assert event(s).active
    assert not s.calls
    with s.factory() as db:
        assert db.scalar(select(AlertNotification)).status == 'skipped'


def test_concurrent_channel_scans_send_once(channel_scenario):
    s = channel_scenario
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: s.service.run_once(), range(2)))
    assert len(s.calls) == 1


def test_channel_configuration_default_off_and_channel_only_ready():
    assert not Settings(_env_file=None).channel_alerts_enabled
    settings = Settings(_env_file=None, operational_alerts_enabled=True, channel_alerts_enabled=True,
        telegram_bot_token='synthetic', telegram_web_app_url='https://panel.example')
    assert configuration_status(settings) == 'ready'


@pytest.mark.parametrize('managed', [False, True])
def test_worker_permission_notification_is_managed_only_when_enabled(channel_scenario, app, managed):
    from apps.api.tests.test_delivery_worker import build_worker, FakeDeliveryApi
    s = channel_scenario
    worker, _ = build_worker(app, FakeDeliveryApi())
    worker._managed_channel_alerts = managed
    with s.factory() as db:
        channel = db.get(TelegramChannel, s.channel)
        channel.status, channel.bot_can_post = ChannelStatus.active, True
        db.flush()
        recipients = worker._mark_channel_permission_lost(db, channel)
        assert len(recipients) == (0 if managed else 1)
        assert channel.status == ChannelStatus.permission_lost


def test_unknown_database_does_not_resolve_existing_channel_alert(channel_scenario, monkeypatch):
    s = channel_scenario
    s.service.run_once()
    monkeypatch.setattr('apps.notifications.service.operational_alerts', lambda *args, **kwargs:
        {'status': 'unavailable', 'checks': {}, 'items': [], 'truncated': False})
    assert s.service.run_once()['status'] == 'unavailable'
    assert event(s).active
    assert len(s.calls) == 1


def test_legacy_safe_ids_preserve_exact_link_scope(channel_scenario):
    from datetime import datetime, timezone
    s = channel_scenario
    with s.factory() as db:
        channel = TelegramChannel(id='Legacy_Channel-ABC', workspace_id=s.workspace, telegram_chat_id=-909099,
                                  title='Legacy', status=ChannelStatus.active, bot_can_post=True)
        db.add(channel)
        db.flush()
        db.add(ChannelAuthorization(channel_id=channel.id, telegram_user_id=s.user_id, telegram_role='administrator'))
        db.flush()
        alert = OperationalAlert(id='Legacy_Event-ABC', code='queue_overdue', fingerprint=f'queue_overdue:{channel.id}',
                                 detail={}, first_observed_at=datetime.now(timezone.utc), last_observed_at=datetime.now(timezone.utc))
        destination = s.service._destination(db, alert, db.get(TelegramUser, s.user_id))
        assert parse_qs(urlsplit(destination).query) == {'workspace': [s.workspace], 'channel': [channel.id], 'event': [alert.id]}


def test_reenable_does_not_resend_cancelled_transition(channel_scenario):
    s = channel_scenario
    s.service.batch_size = 0
    s.service.run_once()
    with s.factory() as db:
        notification_id = db.scalar(select(AlertNotification.id))
    s.service.channel_alerts_enabled = False
    s.service._send(notification_id)
    s.service.channel_alerts_enabled = True
    s.service.batch_size = 20
    s.service.run_once()
    assert not s.calls
    assert event(s).active

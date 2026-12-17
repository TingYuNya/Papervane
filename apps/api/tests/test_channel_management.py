from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, delete

from apps.api.app.db import (ChannelAuthorization, ChannelStatus, DeliveryTask, DeliveryTaskStatus,
    Subscription, SubscriptionStatus, TelegramChannel, TelegramUser, WorkspaceMember, WorkspaceRole,
    Workspace, OperationalAlert, AlertNotification, AlertScanState, XPost)
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login
from apps.api.tests.test_delivery_worker import build_worker, FakeDeliveryApi, prepare_task
from apps.api.tests.test_post_pipeline import envelope
from apps.notifications.service import AlertNotificationService
from apps.api.tests.test_telemetry import monitor
from apps.delivery_queue import DeliveryQueueMessage
from apps.bot.service import BotService
from apps.api.tests.test_bot_service import FakeTelegramApi


@pytest.fixture
def channel_setup(client, app, settings):
    workspace, channel, source, rule = seed_history(client, app, settings, 6)
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 88001))
        user_id = user.id
        db.add(ChannelAuthorization(channel_id=channel['id'], telegram_user_id=user.id, telegram_role='administrator'))
        db.commit()
    return SimpleNamespace(workspace=workspace, channel=channel['id'], source=source['id'], rule=rule['id'], user_id=user_id,
        path=f"/api/v1/workspaces/{workspace}/channels/{channel['id']}", factory=app.state.database.session_factory)


def test_detail_counts_scope_and_real_send_time(channel_setup, client, settings):
    s = channel_setup
    with s.factory() as db:
        tasks = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)).all()
        tasks[0].sent_at = datetime(2026, 10, 16, 1, tzinfo=timezone.utc)
        tasks[-1].updated_at = datetime(2026, 10, 16, 9, tzinfo=timezone.utc)
        db.commit()
    response = client.get(s.path + '/details')
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['subscription_count'] == data['active_subscription_count'] == 1
    assert len(data['recent_deliveries']) == 5
    assert datetime.fromisoformat(data['last_sent_at']) == datetime(2026, 10, 16, 1, tzinfo=timezone.utc)
    assert data['recent_deliveries'][0]['sent_at'] is None
    assert data['can_manage'] and data['alert_recipient_options'][0]['user_id'] == s.user_id
    login(client, settings, 991234)
    assert client.get(s.path + '/details').status_code == 404


def test_disconnect_preserves_history_and_inflight_and_is_idempotent(channel_setup, client):
    s = channel_setup
    states = [DeliveryTaskStatus.queued, DeliveryTaskStatus.processing, DeliveryTaskStatus.sent,
              DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain, DeliveryTaskStatus.skipped]
    with s.factory() as db:
        for task, status in zip(db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)), states): task.status = status
        db.commit()
    result = client.post(s.path + '/disconnect', json={'confirmed': True})
    assert result.status_code == 200
    assert result.json()['paused_subscriptions'] == result.json()['skipped_deliveries'] == 1
    assert result.json()['channel']['status'] == 'disabled'
    with s.factory() as db:
        assert db.get(Subscription, s.rule).status == SubscriptionStatus.paused
        assert [task.status for task in db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))] == [DeliveryTaskStatus.skipped, *states[1:]]
        assert db.get(TelegramChannel, s.channel).disconnected_at is not None
    repeat = client.post(s.path + '/disconnect', json={'confirmed': True})
    assert repeat.status_code == 200
    assert repeat.json()['paused_subscriptions'] == repeat.json()['skipped_deliveries'] == 0
    assert client.patch(s.path, json={'status': 'active'}).status_code == 422
    assert client.patch(f'/api/v1/workspaces/{s.workspace}/subscriptions/{s.rule}', json={'status': 'active'}).status_code == 409


@pytest.mark.parametrize('body', [{}, {'confirmed': False}, {'confirmed': 'true'}, {'confirmed': 1}])
def test_disconnect_requires_strict_confirmation(channel_setup, client, body):
    assert client.post(channel_setup.path + '/disconnect', json=body).status_code == 422


@pytest.mark.parametrize('revoke', ['membership', 'authorization', 'role', 'telegram_role'])
def test_settings_disconnect_require_current_channel_manager(channel_setup, client, revoke):
    s = channel_setup
    with s.factory() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == s.user_id))
        auth = db.scalar(select(ChannelAuthorization).where(ChannelAuthorization.channel_id == s.channel))
        if revoke == 'membership': db.delete(member)
        elif revoke == 'authorization': db.delete(auth)
        elif revoke == 'role': member.role = WorkspaceRole.viewer
        else: auth.telegram_role = 'member'
        db.commit()
    expected = 404 if revoke == 'membership' else 403
    assert client.patch(s.path, json={'timezone': 'UTC'}).status_code == expected
    assert client.post(s.path + '/disconnect', json={'confirmed': True}).status_code == expected
    if revoke != 'membership':
        data = client.get(s.path + '/details').json()
        assert not data['can_manage'] and data['alert_recipient_options'] == []


def test_preferences_validate_and_reset_to_inherited(channel_setup, client):
    s = channel_setup
    response = client.patch(s.path, json={'timezone': 'Europe/London', 'template_layout': 'text_first', 'alert_recipient_user_ids': [s.user_id]})
    assert response.status_code == 200
    assert response.json()['template_layout'] == 'text_first'
    for body in ({'timezone': None}, {'timezone': 'Invalid/Zone'}, {'template_layout': 'raw'},
                 {'alert_recipient_user_ids': ['other']}, {'alert_recipient_user_ids': [s.user_id, s.user_id]}):
        assert client.patch(s.path, json=body).status_code == 422
    data = client.patch(s.path, json={'template_layout': None, 'alert_recipient_user_ids': None}).json()
    assert data['template_layout'] is None and data['alert_recipient_user_ids'] is None


def test_queued_worker_never_sends_after_disconnect(channel_setup, client, app):
    s = channel_setup
    with s.factory() as db:
        task = db.scalar(select(DeliveryTask))
        task.status, task.redis_message_id = DeliveryTaskStatus.queued, '100-0'
        task_id = task.id
        db.commit()
    client.post(s.path + '/disconnect', json={'confirmed': True})
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    assert worker.process_message(DeliveryQueueMessage(message_id='100-0', task_id=task_id)) == DeliveryTaskStatus.skipped
    assert not api.calls


def test_late_permissions_and_retry_never_revive_disconnected(channel_setup, client, app, settings):
    s = channel_setup
    client.post(s.path + '/disconnect', json={'confirmed': True})
    bot = BotService(settings, app.state.database, FakeTelegramApi())
    bot._update_channels_for_permission(-10088001, True, source='test')
    worker, _ = build_worker(app, FakeDeliveryApi())
    with s.factory() as db:
        channel = db.get(TelegramChannel, s.channel)
        assert worker._mark_channel_permission_lost(db, channel) == []
        task = db.scalar(select(DeliveryTask))
        task.status = DeliveryTaskStatus.processing
        task_id = task.id
        db.commit()
    assert worker._schedule_retry(DeliveryQueueMessage(message_id='late-0', task_id=task_id), task_id, 1, 'telegram_429') == DeliveryTaskStatus.skipped
    with s.factory() as db: assert db.get(TelegramChannel, s.channel).status == ChannelStatus.disabled


def test_channel_notification_selection_and_revocation(channel_setup, client):
    s = channel_setup
    telemetry, _ = monitor()
    service = AlertNotificationService(s.factory, telemetry, None, enabled=True, channel_alerts_enabled=True)
    try:
        with s.factory() as db:
            alert = OperationalAlert(code='queue_overdue', fingerprint=f'queue_overdue:{s.channel}')
            assert [user.id for user in service._recipients(db, alert)] == [s.user_id]
        assert client.patch(s.path, json={'alert_recipient_user_ids': []}).status_code == 200
        with s.factory() as db: assert service._recipients(db, alert) == []
        client.patch(s.path, json={'alert_recipient_user_ids': [s.user_id]})
        with s.factory() as db:
            db.execute(delete(ChannelAuthorization).where(ChannelAuthorization.channel_id == s.channel)); db.commit()
            assert service._recipients(db, alert) == []
    finally:
        telemetry.close()


def test_template_override_snapshots_new_production_and_test_only(channel_setup, client, app):
    from apps.collector.service import CollectorService
    from apps.api.tests.test_post_pipeline import FakePostApi
    from apps.api.tests.test_test_deliveries import FakeApi, FakeCache
    from uuid import uuid4
    s = channel_setup
    client.patch(s.path, json={'template_layout': 'text_first'})
    collector = CollectorService(s.factory, FakePostApi())
    assert collector.process_envelope(envelope(s.source, post_id='9988001'))
    with s.factory() as db:
        fresh = db.scalar(select(DeliveryTask).join(XPost).where(XPost.x_post_id == '9988001'))
        assert fresh.template_layout == 'text_first'
        old = db.scalar(select(DeliveryTask).where(DeliveryTask.id != fresh.id))
        assert old.template_layout == 'auto'
        source_task_id = str(uuid4())
        old.id = source_task_id
        db.commit()
    app.state.test_delivery_api, app.state.test_media_cache = FakeApi(), FakeCache()
    preview = client.post(f'/api/v1/workspaces/{s.workspace}/test-deliveries', json={'source_delivery_id': source_task_id, 'channel_id': s.channel})
    assert preview.status_code == 200, preview.text
    assert preview.json()['template_layout'] == 'text_first'
    client.patch(s.path, json={'template_layout': None})
    assert client.get(f"/api/v1/workspaces/{s.workspace}/test-deliveries/{preview.json()['id']}").json()['template_layout'] == 'text_first'
    with s.factory() as db: assert db.get(DeliveryTask, fresh.id).template_layout == 'text_first'


def test_real_worker_success_sets_sent_at(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=88991, username='clocktest', post_id='9988002', include_images=False)
    worker, _ = build_worker(app, FakeDeliveryApi())
    before = datetime.now(timezone.utc)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    with app.state.database.session_factory() as db:
        sent_at = db.get(DeliveryTask, message.task_id).sent_at.replace(tzinfo=timezone.utc)
        assert before <= sent_at <= datetime.now(timezone.utc)


def test_old_binding_response_cannot_revive_but_new_request_can(channel_setup, client, app, settings):
    from apps.api.app.db import ChannelBindingRequest
    from apps.api.tests.test_bot_service import build_service
    s = channel_setup
    client.post(s.path + '/disconnect', json={'confirmed': True})
    api = FakeTelegramApi()
    with s.factory() as db:
        channel = db.get(TelegramChannel, s.channel)
        chat_id = channel.telegram_chat_id
        disconnected = channel.disconnected_at.replace(tzinfo=timezone.utc)
        for request_id, stamp in ((89001, disconnected - timedelta(seconds=1)), (89002, disconnected + timedelta(seconds=1))):
            db.add(ChannelBindingRequest(request_id=request_id, workspace_id=s.workspace, requested_by_user_id=s.user_id,
                created_at=stamp, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
        db.commit()
    api.chat['id'] = chat_id
    bot = build_service(app, settings, api)
    message = {'from': {'id': 88001}, 'chat': {'id': 88001}}
    bot._handle_chat_shared(message, {'request_id': 89001, 'chat_id': chat_id})
    with s.factory() as db: assert db.get(TelegramChannel, s.channel).status == ChannelStatus.disabled
    assert '重新发送 /connect' in api.calls[-1][1]['text']
    bot._handle_chat_shared(message, {'request_id': 89002, 'chat_id': chat_id})
    with s.factory() as db:
        assert db.get(TelegramChannel, s.channel).status == ChannelStatus.active
        assert db.get(Subscription, s.rule).status == SubscriptionStatus.paused

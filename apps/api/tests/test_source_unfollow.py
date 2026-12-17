from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from apps.api.app.db import (DeliveryTask, DeliveryTaskStatus, Subscription, SubscriptionStatus,
    WorkspaceXSource, XSource, XPost, TelegramChannel, WorkspaceMember, WorkspaceRole)
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login, create_channel, create_rule
from apps.api.tests.test_post_pipeline import FakePostApi, envelope
from apps.collector.service import CollectorService
from apps.api.tests.test_delivery_worker import build_worker, FakeDeliveryApi
from apps.delivery_queue import DeliveryQueueMessage


@pytest.fixture
def source_setup(client, app, settings):
    workspace, channel, source, rule = seed_history(client, app, settings, 6)
    return workspace, channel['id'], source['id'], rule['id']


def test_unfollow_keeps_rules_history_and_shared_global_source(source_setup, client, app, settings, monkeypatch):
    workspace, channel, source, rule = source_setup
    states = ['queued', 'processing', 'sent', 'failed', 'uncertain', 'skipped']
    with app.state.database.session_factory() as db:
        for task, state in zip(db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)), states): task.status = DeliveryTaskStatus(state)
        db.commit()
    other = login(client, settings, 88002)['current_workspace']['id']
    from apps.api.tests.test_x_integration import FakeXApi, configure_workspace_api
    from apps.x_api import XUser
    fake = FakeXApi()
    with app.state.database.session_factory() as db:
        record = db.get(XSource, source)
        fake.users['openai'] = XUser(record.x_user_id, 'openai', record.display_name)
    configure_workspace_api(client, app, other, fake, monkeypatch)
    added = client.post(f'/api/v1/workspaces/{other}/x-sources', json={'username': 'openai'})
    assert added.status_code == 201 and added.json()['id'] == source
    login(client, settings, 88001)
    result = client.post(f'/api/v1/workspaces/{workspace}/x-sources/{source}/unfollow', json={'confirmed': True})
    assert result.status_code == 200
    assert result.json() == {'source_id': source, 'removed': True, 'paused_subscriptions': 1, 'skipped_deliveries': 1}
    assert client.get(f'/api/v1/workspaces/{workspace}/x-sources').json() == []
    assert client.get(f'/api/v1/workspaces/{workspace}/subscriptions/{rule}').status_code == 200
    with app.state.database.session_factory() as db:
        assert db.get(XSource, source) is not None
        assert db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == other)) is not None
        assert [task.status.value for task in db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))] == ['skipped', *states[1:]]
        assert db.get(Subscription, rule).status == SubscriptionStatus.paused
    assert client.get(f'/api/v1/workspaces/{workspace}/deliveries/page').json()['items']


def test_edit_after_unfollow_then_readd_does_not_resume(source_setup, client, app, monkeypatch):
    workspace, channel, source, rule = source_setup
    base = f'/api/v1/workspaces/{workspace}'
    assert client.post(f'{base}/x-sources/{source}/unfollow', json={'confirmed': True}).status_code == 200
    response = client.patch(f'{base}/subscriptions/{rule}', json={'include_replies': True})
    assert response.status_code == 200 and response.json()['include_replies']
    response = client.patch(f'{base}/subscriptions/{rule}', json={'status': 'active'})
    assert response.status_code == 409 and '重新添加' in response.json()['detail']
    from apps.api.tests.test_x_integration import FakeXApi, configure_workspace_api
    from apps.x_api import XUser
    fake = FakeXApi()
    with app.state.database.session_factory() as db:
        record = db.get(XSource, source)
        fake.users['openai'] = XUser(record.x_user_id, 'openai', record.display_name)
    configure_workspace_api(client, app, workspace, fake, monkeypatch)
    assert client.post(f'{base}/x-sources', json={'username': 'openai'}).status_code == 201
    with app.state.database.session_factory() as db: assert db.get(Subscription, rule).status == SubscriptionStatus.paused
    assert client.patch(f'{base}/subscriptions/{rule}', json={'status': 'active'}).status_code == 200


@pytest.mark.parametrize('payload', [{}, {'confirmed': False}, {'confirmed': 1}, {'confirmed': 'true'}])
def test_unfollow_needs_explicit_bool(source_setup, client, payload):
    workspace, _, source, _ = source_setup
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources/{source}/unfollow', json=payload).status_code == 422


def test_other_workspace_cannot_unfollow_and_viewer_denied(source_setup, client, app, settings):
    workspace, _, source, _ = source_setup
    path = f'/api/v1/workspaces/{workspace}/x-sources/{source}/unfollow'
    login(client, settings, 88002)
    assert client.post(path, json={'confirmed': True}).status_code == 404
    login(client, settings, 88001)
    with app.state.database.session_factory() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace))
        member.role = WorkspaceRole.viewer
        db.commit()
    assert client.post(path, json={'confirmed': True}).status_code == 403


def test_unfollow_blocks_new_fanout_and_late_retry(source_setup, client, app):
    workspace, channel, source, rule = source_setup
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        task.status = DeliveryTaskStatus.processing
        task_id = task.id
        db.commit()
    client.post(f'/api/v1/workspaces/{workspace}/x-sources/{source}/unfollow', json={'confirmed': True})
    collector = CollectorService(app.state.database.session_factory, FakePostApi())
    assert collector.process_envelope(envelope(source, post_id='9988551'))
    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost).where(XPost.x_post_id == '9988551'))
        assert post is not None
        assert db.scalar(select(DeliveryTask).where(DeliveryTask.post_id == post.id)) is None
    worker, _ = build_worker(app, FakeDeliveryApi())
    result = worker._schedule_retry(DeliveryQueueMessage(message_id='retry-0', task_id=task_id), task_id, 1, 'telegram_429')
    assert result == DeliveryTaskStatus.skipped
    with app.state.database.session_factory() as db: assert db.get(DeliveryTask, task_id).last_error_code == 'subscription_not_active'


def test_late_verification_does_not_restore_removed_link(source_setup, client, app, monkeypatch):
    workspace, _, source, _ = source_setup
    path = f'/api/v1/workspaces/{workspace}/x-sources/{source}'
    class Api:
        def lookup_user(self, username):
            response = client.post(path + '/unfollow', json={'confirmed': True})
            assert response.status_code == 200
            from apps.x_api import XUser
            return XUser(id="44196397", username=username, name="Synthetic")
    from apps.api.tests.test_x_integration import configure_workspace_api
    configure_workspace_api(client, app, workspace, Api(), monkeypatch)
    response = client.post(path + '/verify')
    assert response.status_code == 404
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == workspace, WorkspaceXSource.x_source_id == source)) is None

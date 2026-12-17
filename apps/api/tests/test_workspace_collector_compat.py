from dataclasses import replace

from sqlalchemy import select

from apps.api.app.db import DeliveryTask, Subscription, WorkspaceXSource, XPost, XSource
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope, FakePostApi
from apps.api.tests.test_x_integration import FakeXApi
from apps.collector.rules import StreamRuleSynchronizer, source_id_from_tag, stream_rule_tag
from apps.collector.service import CollectorService
from apps.x_api import XStreamRule


def scoped_envelope(source_id, workspace_id, **kwargs):
    return replace(envelope(source_id, **kwargs), matching_rules=(
        {'id': 'workspace-rule', 'tag': stream_rule_tag(source_id, workspace_id)},))


def test_workspace_post_isolated_and_shared_post_fans_out(client, app, settings):
    w1, c1, source, _ = activate_pipeline(client, app, settings, telegram_id=78001)
    w2, c2, _, _ = activate_pipeline(client, app, settings, telegram_id=78002)
    first = CollectorService(app.state.database.session_factory, FakePostApi(), workspace_id=w1)
    second = CollectorService(app.state.database.session_factory, FakePostApi(), workspace_id=w2)
    assert first.process_envelope(scoped_envelope(source['id'], w2)) is False
    assert first.process_envelope(envelope(source['id'])) is False
    assert first.process_envelope(scoped_envelope(source['id'], w1)) is True
    with app.state.database.session_factory() as db:
        assert list(db.scalars(select(DeliveryTask.channel_id))) == [c1['id']]
        assert db.scalar(select(WorkspaceXSource.last_seen_post_id).where(WorkspaceXSource.workspace_id == w2)) is None
    second.process_envelope(scoped_envelope(source['id'], w2))
    second.process_envelope(scoped_envelope(source['id'], w2))
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(XPost)))) == 1
        assert set(db.scalars(select(DeliveryTask.channel_id))) == {c1['id'], c2['id']}
        assert set(db.scalars(select(WorkspaceXSource.last_seen_post_id).where(WorkspaceXSource.workspace_id.in_([w1, w2])))) == {'200'}
        assert db.get(XSource, source['id']).last_seen_post_id is None


def test_workspace_existing_post_respects_image_filter(client, app, settings):
    w1, _, source, _ = activate_pipeline(client, app, settings, telegram_id=78101)
    w2, _, _, rule = activate_pipeline(client, app, settings, telegram_id=78102)
    with app.state.database.session_factory() as db:
        db.get(Subscription, rule['id']).require_image = True
        db.commit()
    for workspace in (w1, w2):
        event = scoped_envelope(source['id'], workspace)
        event = replace(event, includes={})
        CollectorService(app.state.database.session_factory, FakePostApi(), workspace_id=workspace).process_envelope(event)
    with app.state.database.session_factory() as db:
        assert list(db.scalars(select(DeliveryTask.workspace_id))) == [w1]


def test_workspace_rules_keep_other_workspace_and_legacy_tags(client, app, settings):
    workspace, _, source, _ = activate_pipeline(client, app, settings, telegram_id=78201)
    api = FakeXApi()
    own = stream_rule_tag(source['id'], workspace)
    other = stream_rule_tag(source['id'], 'other-workspace')
    api.rules = [XStreamRule('own', 'from:openai', own),
        XStreamRule('other', 'from:openai', other),
        XStreamRule('legacy', 'from:openai', stream_rule_tag(source['id']))]
    with app.state.database.session_factory() as db:
        result = StreamRuleSynchronizer(api, workspace).sync(db)
        assert result.adopted == 1
        assert db.scalar(select(WorkspaceXSource.stream_rule_id).where(WorkspaceXSource.workspace_id == workspace)) == 'own'
        assert db.get(XSource, source['id']).stream_rule_id == 'rule-1'
    assert api.deleted == []
    assert source_id_from_tag(other, workspace) is None


def test_workspace_compensation_uses_link_cursor(client, app, settings):
    from datetime import datetime, timezone
    workspace, _, source, rule = activate_pipeline(client, app, settings, telegram_id=78301)
    with app.state.database.session_factory() as db:
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == workspace))
        link.last_seen_post_id = '100'
        link.stream_rule_id = 'workspace-rule'
        link.created_at = datetime(2026, 8, 26, 9, tzinfo=timezone.utc)
        db.get(Subscription, rule['id']).updated_at = link.created_at
        db.get(XSource, source['id']).last_seen_post_id = '999'
        db.commit()
    api = FakePostApi()
    api.posts = [envelope(source['id'])]
    assert CollectorService(app.state.database.session_factory, api, workspace_id=workspace).compensate() == 1
    assert api.fetch_calls == [('44196397', '100', 3)]
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(DeliveryTask)))) == 1


def test_supervisor_rotates_and_removes_workspace_worker(client, app, settings, monkeypatch):
    import logging
    from cryptography.fernet import Fernet
    from apps.api.app.credentials import encrypt_workspace_x_token
    from apps.api.app.db import WorkspaceXCredential
    from apps.collector import main

    workspace, _, _, _ = activate_pipeline(client, app, settings, telegram_id=78401)
    settings.x_api_bearer_token = 'synthetic-global-must-not-be-used'
    settings.credential_encryption_key = Fernet.generate_key().decode()
    ciphertext, fingerprint = encrypt_workspace_x_token('synthetic-first', settings.credential_encryption_key)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token=ciphertext, token_fingerprint=fingerprint))
        db.commit()
    threads = []

    class FakeThread:
        def __init__(self, **kwargs):
            self.args = kwargs['args']
            self.alive = False
            threads.append(self)
        def start(self):
            self.alive = True
        def is_alive(self):
            return self.alive
        def join(self):
            self.alive = False

    monkeypatch.setattr(main.threading, 'Thread', FakeThread)
    supervisor = main.WorkspaceCollectorSupervisor(app.state.database, settings, logging.getLogger('test'))
    supervisor.refresh()
    assert threads[0].args[2:4] == (workspace, 'synthetic-first')
    ciphertext, fingerprint = encrypt_workspace_x_token('synthetic-rotated', settings.credential_encryption_key)
    with app.state.database.session_factory() as db:
        row = db.get(WorkspaceXCredential, workspace)
        row.encrypted_token = ciphertext
        row.token_fingerprint = fingerprint
        db.commit()
    supervisor.refresh()
    assert threads[0].args[4].is_set()
    assert len(threads) == 1
    threads[0].alive = False
    supervisor.refresh()
    assert threads[1].args[3] == 'synthetic-rotated'
    with app.state.database.session_factory() as db:
        db.delete(db.get(WorkspaceXCredential, workspace))
        db.commit()
    supervisor.refresh()
    assert threads[1].args[4].is_set()
    threads[1].alive = False
    supervisor.refresh()
    supervisor.refresh()
    assert len(threads) == 2
    assert not supervisor._workers
    supervisor.stop()
    assert not supervisor._workers


import pytest


@pytest.mark.parametrize('change', ['rotate', 'delete', 'stop', 'unfollow', 'disconnect'])
def test_compensation_late_result_revalidates_authorization(client, app, settings, change):
    from threading import Event
    from apps.api.app.db import WorkspaceXCredential, ChannelStatus, TelegramChannel

    workspace, channel, source, _ = activate_pipeline(client, app, settings, telegram_id=78501)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token='synthetic', token_fingerprint='before'))
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == workspace))
        link.last_seen_post_id = '100'
        link.stream_rule_id = 'workspace-rule'
        db.commit()
    stopped = Event()

    class DelayedApi(FakePostApi):
        def fetch_user_posts(self, *args, **kwargs):
            if change == 'stop':
                stopped.set()
            elif change == 'unfollow':
                response = client.post(f'/api/v1/workspaces/{workspace}/x-sources/{source["id"]}/unfollow', json={'confirmed': True})
                assert response.status_code == 200
            else:
                with app.state.database.session_factory() as db:
                    credential = db.get(WorkspaceXCredential, workspace)
                    if change == 'rotate':
                        credential.token_fingerprint = 'after'
                    elif change == 'delete':
                        db.delete(credential)
                    else:
                        db.get(TelegramChannel, channel['id']).status = ChannelStatus.disabled
                    db.commit()
            return [envelope(source['id'])]

    service = CollectorService(app.state.database.session_factory, DelayedApi(), workspace_id=workspace,
        credential_fingerprint='before', stop_event=stopped)
    service.compensate()
    with app.state.database.session_factory() as db:
        assert list(db.scalars(select(DeliveryTask))) == []
        if change in {'rotate', 'delete', 'stop'}:
            assert list(db.scalars(select(XPost))) == []
            assert db.scalar(select(WorkspaceXSource.last_seen_post_id).where(WorkspaceXSource.workspace_id == workspace)) == '100'


@pytest.mark.parametrize('missing', [False, True])
def test_source_verification_late_credential_rotation_is_discarded(client, app, settings, missing):
    from apps.api.app.db import WorkspaceXCredential, XSourceStatus
    from apps.x_api import XApiError, XUser

    workspace, _, source, _ = activate_pipeline(client, app, settings, telegram_id=78601)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token='synthetic', token_fingerprint='before'))
        db.get(XSource, source['id']).status = XSourceStatus.pending_verification
        db.commit()

    class DelayedApi(FakeXApi):
        def lookup_user(self, username):
            with app.state.database.session_factory() as db:
                db.get(WorkspaceXCredential, workspace).token_fingerprint = 'after'
                db.commit()
            if missing:
                raise XApiError(404, 'missing', 'synthetic missing user')
            return XUser(id='44196397', username='openai', name='new name')

    result = CollectorService(app.state.database.session_factory, DelayedApi(), workspace_id=workspace,
        credential_fingerprint='before')._verify_pending_sources()
    assert result.deferred == 1
    assert result.verified == result.invalid == 0
    with app.state.database.session_factory() as db:
        assert db.get(XSource, source['id']).status == XSourceStatus.pending_verification


def test_supervisor_never_starts_global_collector_without_workspace_tokens(app, settings, monkeypatch):
    import logging
    from apps.collector import main

    settings.x_api_bearer_token = 'synthetic-global-must-not-be-used'
    def forbidden_thread(**kwargs):
        pytest.fail('A workspace without its own token must not start collection')
    monkeypatch.setattr(main.threading, 'Thread', forbidden_thread)
    supervisor = main.WorkspaceCollectorSupervisor(app.state.database, settings, logging.getLogger('test'))
    supervisor.refresh()
    assert not supervisor._workers

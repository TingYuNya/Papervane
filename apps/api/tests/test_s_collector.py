"""Offline collector regression cases. No external network, Redis or Telegram."""
import logging
from datetime import timedelta
from threading import Event
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from apps.alerts import operational_alerts
from apps.api.app.credentials import encrypt_workspace_x_token
from apps.api.app.db import (
    DeliveryTask, Subscription, SubscriptionStatus, WorkspaceXCredential, WorkspaceXSource,
    XPost, XSource, XSourceStatus,
)
from apps.api.tests.test_collector_bootstrap import Timeline, instant, post
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_telemetry import monitor
from apps.api.tests.test_workspace_collector_compat import scoped_envelope
from apps.api.tests.test_workspace_resources import create_rule, create_source
from apps.api.tests.test_x_integration import FakeXApi
from apps.collector import main
from apps.collector.rules import StreamRuleSynchronizer
from apps.collector.service import CollectorService
from apps.credential_health import CredentialObserver, workspace_x_credential_status
from apps.x_api import XApiError, XPostEnvelope, XPostPage, XUser


@pytest.fixture
def pipeline(client, app, settings):
    workspace, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=978001)
    factory = app.state.database.session_factory
    with factory() as db:
        link = db.scalar(select(WorkspaceXSource))
        link.stream_rule_id = 'workspace-rule'
        link.created_at = instant(10)
        db.get(Subscription, rule['id']).updated_at = instant(10)
        db.commit()
    return factory, workspace, channel, source


def second_source(client, pipeline):
    factory, workspace, channel, _ = pipeline
    source = create_source(client, workspace, "seconduser")
    rule = create_rule(client, workspace, channel["id"], source["id"])
    with factory() as db:
        row = db.get(XSource, source["id"])
        row.status = XSourceStatus.active
        row.x_user_id = "222"
        link = db.scalar(select(WorkspaceXSource).filter_by(x_source_id=source["id"]))
        link.stream_rule_id = 'second-rule'
        link.created_at = instant(10)
        subscription = db.get(Subscription, rule["id"])
        subscription.status = SubscriptionStatus.active
        subscription.updated_at = instant(10)
        db.commit()
    return source


def cursor(factory):
    with factory() as db:
        return db.scalar(select(WorkspaceXSource.last_seen_post_id))


def test_normalization_timeout_skips_verified_post_without_spinning_or_late_writes(pipeline, monkeypatch, caplog):
    from apps.collector import posts
    factory, workspace, _, source = pipeline
    release = Event()
    finished = Event()
    real = posts.normalize_post_content

    def stall(item):
        if item.data["id"] == "102":
            release.wait(10)
            finished.set()
        if item.data["id"] == "100":
            raise ValueError("fixture-sensitive-input")
        return real(item)

    monkeypatch.setattr(posts, "normalize_post_content", stall)
    monkeypatch.setattr(posts, "CONTENT_TIMEOUT", 0.3)
    api = Timeline([post(source, str(i), 12) for i in (100, 101, 102)])
    service = CollectorService(factory, api, workspace_id=workspace)
    try:
        assert service.compensate() == 1
        assert not finished.is_set()
        assert cursor(factory) == "102"
    finally:
        release.set()
    assert finished.wait(5)
    api.posts = [post(source, "103", 13)]
    assert service.compensate() == 1
    assert api.calls[-1][1]["since_id"] == "102"
    assert "post.normalize reason=timeout" in caplog.text
    assert "invalid_content" in caplog.text and "fixture-sensitive-input" not in caplog.text
    with factory() as db:
        assert set(db.scalars(select(XPost.x_post_id))) == {"101", "103"}


def test_resume_across_cycles_does_not_advance_over_missing_pages(pipeline):
    factory, workspace, _, source = pipeline

    class Paged(Timeline):
        supports_pagination = True

        def fetch_user_posts(self, user_id, **kwargs):
            self.calls.append(kwargs)
            assert kwargs['return_page'] is True
            if not kwargs['pagination_token']:
                return XPostPage([post(source, '102', 12)], next_token='next')
            return XPostPage([post(source, '101', 11)])

    api = Paged()
    service = CollectorService(factory, api, workspace_id=workspace, compensation_max_pages=1)
    assert service.compensate() == 1
    assert cursor(factory) is None
    assert service.compensate() == 1
    assert cursor(factory) == '102'
    assert [params['pagination_token'] for params in api.calls] == [None, 'next']
    assert api.calls[0]['start_time'] == api.calls[1]['start_time']
    with factory() as db:
        assert set(db.scalars(select(XPost.x_post_id))) == {'101', '102'}
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 2


@pytest.mark.parametrize('kind', ['cycle', 'gap', 'restart'])
def test_incomplete_timeline_replays_from_durable_cursor(pipeline, kind, caplog):
    factory, workspace, _, source = pipeline
    with factory() as db:
        db.scalar(select(WorkspaceXSource)).last_seen_post_id = '99'
        db.commit()
    api = Mock(supports_stream=True, supports_pagination=True)
    api.fetch_user_posts.return_value = XPostPage(
        [post(source, '102', 12)], truncated=kind == 'gap',
        next_token=None if kind == 'gap' else 'opaque-marker',
    )
    service = CollectorService(factory, api, workspace_id=workspace, compensation_max_pages=1 if kind == 'restart' else 3)
    assert service.compensate() == 1
    assert cursor(factory) == '99'
    with factory() as db:
        link = db.scalar(select(WorkspaceXSource))
        assert link.collection_issue == ('backfill' if kind == 'restart' else 'history_gap')
        assert link.collection_issue_since is not None
    assert 'opaque-marker' not in caplog.text
    if kind == 'restart':
        service = CollectorService(factory, api, workspace_id=workspace)
    api.fetch_user_posts.return_value = XPostPage([post(source, '101', 11), post(source, '102', 12)])
    assert service.compensate() == 1
    kwargs = api.fetch_user_posts.call_args.kwargs
    assert kwargs['since_id'] == '99' and kwargs['pagination_token'] is None
    assert cursor(factory) == '102'
    with factory() as db:
        assert db.scalar(select(WorkspaceXSource)).collection_issue is None
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 2


def test_unavailable_feed_warns_in_sources_and_clears_without_disabling(client, pipeline):
    factory, workspace, _, source = pipeline
    api = Mock(supports_stream=False, supports_pagination=False)
    api.fetch_user_posts.side_effect = TimeoutError("must never be visible")
    collector = CollectorService(factory, api)
    assert collector.run_once().poll_completed is False
    with factory() as db:
        link = db.scalar(select(WorkspaceXSource))
        assert link.collection_issue == "source_unavailable"
        assert db.scalar(select(Subscription)).status == SubscriptionStatus.active
        assert db.get(XSource, source["id"]).status == XSourceStatus.active
    response = client.get(f"/api/v1/workspaces/{workspace}/x-sources")
    assert response.status_code == 200
    assert response.json()[0]["collection_issue"] == "source_unavailable"
    assert "must never be visible" not in response.text
    api.fetch_user_posts.side_effect = None
    api.fetch_user_posts.return_value = [post(source, "701", 12)]
    assert collector.run_once().poll_completed is True
    with factory() as db:
        link = db.scalar(select(WorkspaceXSource))
        assert link.collection_issue is None and link.collection_issue_since is None


@pytest.mark.parametrize('error', ['hang', 'unexpected', '404', '429'])
@pytest.mark.parametrize('stream', [True, False])
def test_first_source_failure_does_not_block_another_or_log_details(pipeline, client, error, stream, caplog):
    factory, workspace, _, first = pipeline
    second = second_source(client, pipeline)
    posts = {'44196397': post(first, '102', 12), '222': post(second, '103', 12)}
    posts['222'].data['author_id'] = '222'
    stall = Event()
    calls = []

    class Provider:
        supports_stream = stream

        def fetch_user_posts(self, user_id, **kwargs):
            calls.append(user_id)
            if len(calls) == 1:
                if error == 'hang':
                    stall.wait(5)
                elif error == 'unexpected':
                    raise RuntimeError('synthetic-private-detail')
                else:
                    raise XApiError(int(error), 'synthetic-private-title', 'synthetic-private-detail')
            return [posts[user_id]]

    service = CollectorService(
        factory, Provider(), workspace_id=workspace if stream else None,
        # A busy runner can spend 150 ms scheduling the reader before the
        # synthetic failure even fires. Only the stalled provider needs a timer
        # shorter than stall.wait(), and one second is the supported minimum.
        collector_source_timeout_seconds=1 if error == 'hang' else 75,
    )
    try:
        assert service.compensate() == 1
    finally:
        stall.set()
    assert len(calls) == 2
    with factory() as db:
        assert list(db.scalars(select(XPost.x_post_id))) == [posts[calls[1]].data['id']]
        state = WorkspaceXSource if stream else XSource
        assert list(db.scalars(select(state.last_seen_post_id).where(state.last_seen_post_id.is_not(None)))) == [
            posts[calls[1]].data['id']
        ]
    assert 'event=skip' in caplog.text
    assert 'synthetic-private' not in caplog.text and 'Traceback' not in caplog.text
    assert 'seconduser' not in caplog.text and first['id'] not in caplog.text
    if error == 'hang':
        assert 'reason=timeout' in caplog.text
    elif error == 'unexpected':
        assert 'reason=source_failed' in caplog.text
        assert 'reason=timeout' not in caplog.text


def test_malformed_data_never_becomes_watermark(pipeline, caplog):
    factory, workspace, _, source = pipeline
    wrong = post(source, '998', 15)
    wrong.data['author_id'] = '222'
    bad_date = post(source, '997', 15)
    bad_date.data.pop('created_at')
    blank = XPostEnvelope({'id': '996', 'created_at': instant(15).isoformat(), 'author_id': '44196397'}, {})
    api = Timeline([wrong, bad_date, blank, None, post(source, '9' * 5000, 15), post(source, '101', 12)])
    service = CollectorService(factory, api, workspace_id=workspace)
    assert service.compensate() == 1
    assert cursor(factory) == '101'
    assert 'invalid_post_id' in caplog.text and 'invalid_timestamp' in caplog.text


def test_stream_storage_failure_replays_with_next_timeline_and_no_duplicate(pipeline, caplog):
    factory, workspace, _, source = pipeline
    api = Timeline([post(source, '100', 12), post(source, '101', 12)])
    api.iter_filtered_stream = lambda **kwargs: iter([
        scoped_envelope(source['id'], workspace, post_id=post_id) for post_id in ('100', '101')
    ])
    service = CollectorService(factory, api, workspace_id=workspace)
    original = service._posts.persist

    def broken(db, item, **kwargs):
        if item.data['id'] == '100':
            raise RuntimeError('synthetic-private-detail')
        return original(db, item, **kwargs)

    service._posts.persist = broken
    assert service.consume_stream(Event(), connection_seconds=30) == 1
    assert 'stage=collector.stream reason=persist_failed' in caplog.text
    assert 'synthetic-private' not in caplog.text
    assert cursor(factory) is None
    service._posts.persist = original
    assert service.compensate() == 1
    assert cursor(factory) == '101'
    with factory() as db:
        assert set(db.scalars(select(XPost.x_post_id))) == {'100', '101'}
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 2


def test_transient_404_never_disables_shared_account(pipeline, client, app, settings):
    factory, workspace, _, source = pipeline
    activate_pipeline(client, app, settings, telegram_id=978002)
    with factory() as db:
        db.get(XSource, source['id']).status = XSourceStatus.pending_verification
        db.commit()
    api = FakeXApi()
    api.users['openai'] = XApiError(404, 'missing', '')
    clock = [0.0]
    service = CollectorService(factory, api, workspace_id=workspace, clock=lambda: clock[0])
    assert service._verify_pending_sources().deferred == 1
    with factory() as db:
        assert db.get(XSource, source['id']).status == XSourceStatus.pending_verification
        assert list(db.scalars(select(Subscription.status))) == [SubscriptionStatus.active] * 2
    api.users['openai'] = XUser('44196397', 'other', 'mismatched')
    clock[0] += 301
    assert service._verify_pending_sources().deferred == 1
    api.users['openai'] = XUser('44196397', 'openai', 'synthetic')
    assert service._verify_pending_sources().verified == 1


def test_verification_budget_stops_at_first_error_but_queue_recovery_runs(pipeline, client):
    factory, workspace, _, _ = pipeline
    second_source(client, pipeline)
    with factory() as db:
        for row in db.scalars(select(XSource)):
            row.status = XSourceStatus.pending_verification
        db.commit()
    api = Mock(supports_stream=False)
    api.lookup_user.side_effect = XApiError(429, 'local_request_limit', '')
    service = CollectorService(factory, api, workspace_id=workspace)
    service._enqueuer = Mock()
    with pytest.raises(XApiError):
        service.run_once()
    service._enqueuer.enqueue_pending.assert_called_once()
    api.lookup_user.assert_called_once()
    api.fetch_user_posts.assert_not_called()


def test_workspace_rule_rotation_does_not_write_old_result(pipeline):
    factory, workspace, _, _ = pipeline
    with factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token='synthetic', token_fingerprint='old'))
        db.commit()

    class Rotating(FakeXApi):
        def add_stream_rules(self, rules):
            with factory() as db:
                db.get(WorkspaceXCredential, workspace).token_fingerprint = 'rotated'
                db.commit()
            return super().add_stream_rules(rules)

    service = CollectorService(factory, Rotating(), workspace_id=workspace, credential_fingerprint='old')
    with factory() as db:
        assert service._rules.sync(db).desired == 0
        assert db.scalar(select(WorkspaceXSource.stream_rule_id)) == 'workspace-rule'


def test_partial_rule_rejection_preserves_healthy_source(pipeline, client):
    factory, workspace, _, source = pipeline
    second_source(client, pipeline)

    class Partial(FakeXApi):
        def add_stream_rules(self, rules):
            if any(rule['value'] == 'from:seconduser' for rule in rules):
                raise XApiError(400, 'stream_rule_rejected', '')
            return super().add_stream_rules(rules)

    with factory() as db:
        result = StreamRuleSynchronizer(Partial(), workspace).sync(db)
        assert result.created == 1
        assert dict(db.execute(select(WorkspaceXSource.x_source_id, WorkspaceXSource.stream_rule_id)).all())[source['id']] == '100'


def test_closed_or_corrupt_collector_cannot_mask_live_instance():
    first, _ = monitor()
    second, _ = monitor(first.client)
    first.start_collector()
    second.start_collector()
    try:
        key = f'{first.prefix}:collector:{first.instance_id}'
        first.client.hashes[key]['last_heartbeat_at'] = 'not-a-timestamp'
        snapshot = second.snapshot()['collector']
        assert snapshot['availability'] == 'fresh'
        assert [item['instance_id'] for item in snapshot['instances']] == [second.instance_id]
    finally:
        first.close()
        second.close()
    assert second.snapshot()['collector']['availability'] == 'stale'


def test_public_poll_does_not_hide_workspace_stream_outage_or_401(pipeline, settings):
    factory, workspace, _, _ = pipeline
    settings.x_collector_provider = 'auto'
    with factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token='synthetic', token_fingerprint='internal-marker'))
        db.commit()
    official, clock = monitor()
    public, _ = monitor(official.client)
    public.clock = official.clock
    observer = CredentialObserver(factory, 'x', 'synthetic', credential_fingerprint='internal-marker')
    official.start_collector(workspace_id=workspace)
    public.start_collector(mode='polling')
    try:
        clock[0] += timedelta(minutes=3)
        public.collector_poll_completed()
        observer.finish(observer.begin(), 401)
        with factory() as db:
            alerts = operational_alerts(db, public.snapshot(), credential_settings=settings)
            assert alerts['checks']['stream'] == 'alert'
            assert alerts['checks']['x_credentials'] == 'alert'
            assert 'internal-marker' not in str(alerts)
            assert [item['workspace_id'] for item in alerts['items'] if item['code'] == 'x_authentication_rejected'] == [workspace]
            assert workspace_x_credential_status(db, workspace) == ('internal-marker', 'authentication_rejected')
            db.get(WorkspaceXCredential, workspace).token_fingerprint = 'rotated'
            db.commit()
            assert workspace_x_credential_status(db, workspace) == ('rotated', 'unknown')
            official.observe('stream_connected')
            recovered = operational_alerts(db, public.snapshot(), credential_settings=settings)
            assert recovered['checks']['stream'] == 'ok'
            assert all(item['code'] != 'x_authentication_rejected' for item in recovered['items'])
    finally:
        official.close()
        public.close()
        observer.engine.dispose()


def test_stuck_workspace_does_not_block_new_worker_or_shutdown(pipeline, app, settings, monkeypatch):
    factory, workspace, _, _ = pipeline
    settings.credential_encryption_key = Fernet.generate_key().decode()
    encrypted, fingerprint = encrypt_workspace_x_token('synthetic', settings.credential_encryption_key)
    with factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token=encrypted, token_fingerprint=fingerprint))
        db.commit()
    supervisor = main.WorkspaceCollectorSupervisor(app.state.database, settings, logging.getLogger('test'))
    stuck = Mock()
    stuck.is_alive.return_value = True
    stopped = Event()
    supervisor._workers['removed'] = main.WorkspaceWorker('old', stopped, stuck)
    new = Mock()
    new.start.side_effect = [RuntimeError('start error'), None]
    monkeypatch.setattr(main.threading, 'Thread', Mock(return_value=new))
    supervisor.refresh()
    assert stopped.is_set()
    assert workspace not in supervisor._workers
    supervisor.refresh()
    assert supervisor._workers[workspace].thread is new
    supervisor.stop()
    assert 0 <= stuck.join.call_args.kwargs['timeout'] <= 5
    assert 0 <= new.join.call_args.kwargs['timeout'] <= 5

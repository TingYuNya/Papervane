from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from threading import get_ident
import asyncio

import pytest
from sqlalchemy import select, delete
from apps.api.app.db import PlatformMetricDay, WorkspaceMetricDay, TelegramUser, Workspace, DeliveryTask, Subscription
from apps.api.tests.test_workspace_resources import login
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope, FakePostApi
from apps.api.tests.test_delivery_worker import prepare_task, build_worker, FakeDeliveryApi, FakeMediaCache
from apps.bot.telegram_api import TelegramApiError
from apps.collector.service import CollectorService
from apps.metrics import MetricRecorder, metrics_snapshot, BUCKET_MS
from apps.api_metrics import ApiMetricsMiddleware


@pytest.fixture
def recorder(app):
    value = MetricRecorder(app.state.database.session_factory)
    yield value
    value.close()


def snapshot(app, **kwargs):
    with app.state.database.session_factory() as db:
        return metrics_snapshot(db,**kwargs)


def test_missing_is_unknown_and_histogram_overflow_is_not_numeric(app, recorder):
    before = snapshot(app)
    assert before['status'] == 'never'
    assert before['counters']['received'] is None
    assert before['worker_publish_success']['rate_percent'] is None
    assert recorder.record([('received',1),('deduped',0)],latency={'api_latency':11})
    assert recorder.record(latency={'delivery_latency':BUCKET_MS[-1]+1})
    after = snapshot(app)
    assert after['counters']['received'] == 1 and after['counters']['deduped'] == 0
    assert after['latencies']['api_latency']['p95_upper_ms'] == 25
    assert after['latencies']['delivery_latency']['p95_overflow']
    assert after['latencies']['delivery_latency']['p95_upper_ms'] is None


def test_worker_rate_has_unknown_denominator_and_control_calls_are_excluded(app, recorder):
    recorder.publish_started('getMe')
    recorder.publish_finished('getMe',200,success=True)
    assert snapshot(app)['worker_publish_success']['completed'] is None
    for status, success in [(200,True),(403,False),(None,False),(429,False)]:
        recorder.publish_started('sendMessage')
        recorder.publish_finished('sendMessage',status,success=success)
    data = snapshot(app)
    assert data['worker_publish_success'] == dict(scope='formal_worker_requests',completed=4,rate_percent=25.0,success=1,rejected=2,unknown=1)
    assert data['counters']['worker_publish_403'] == 1
    assert data['counters']['worker_publish_429'] == 1


def test_metric_whitelists_and_lock_failure_are_safe(app, recorder):
    assert not recorder.record([('raw-secret-path',1)])
    with app.state.database.engine.connect() as connection:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        assert not recorder.record([('received',1)])
        connection.rollback()
    assert snapshot(app)['status'] == 'never'
    assert not recorder.record(latency={'api_latency':float('nan')})


def test_retention_and_utc_daily_group(app, recorder):
    now = datetime.now(timezone.utc)
    recorder.clock = lambda: now-timedelta(days=40)
    assert recorder.record([('received',1)])
    recorder.clock = lambda: now
    recorder._last_cleanup=0
    assert recorder.record([('received',2)])
    with app.state.database.session_factory() as db:
        rows = db.scalars(select(PlatformMetricDay)).all()
        assert len(rows) == 1 and rows[0].count == 2
        assert rows[0].day == now.date().isoformat()


def test_workspace_metrics_cascade_and_scope(client, app, settings, recorder):
    workspace = login(client,settings,100001)['current_workspace']['id']
    assert recorder.record(workspace_values=[(workspace,'generated',3)])
    path=f'/api/v1/workspaces/{workspace}/metrics'
    assert client.get(path).json()['counters']['generated'] == 3
    login(client,settings,100002)
    assert client.get(path).status_code == 404
    with app.state.database.session_factory() as db:
        db.execute(delete(Workspace).where(Workspace.id == workspace))
        db.commit()
        assert db.scalar(select(WorkspaceMetricDay)) is None


def test_platform_permissions_days_and_no_sensitive_payload(client,app,settings,recorder):
    path='/api/v1/admin/metrics'
    assert client.get(path).status_code == 401
    login(client,settings,100003)
    assert client.get(path).status_code == 403
    with app.state.database.session_factory() as db:
        db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 100003)).is_platform_admin=True
        db.commit()
    recorder.record([('received',4)])
    response=client.get(path+'?days=30')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert len(response.json()['daily']) == 30
    assert client.get(path+'?days=31').status_code == 422
    assert settings.telegram_bot_token not in response.text


def test_frontend_reports_require_session_origin_fixed_enum_and_rate_limit(client,app,settings):
    path='/api/v1/metrics/frontend-error'
    assert client.post(path,json={'kind':'runtime'}).status_code == 401
    login(client,settings,100004)
    assert client.post(path,json={'kind':'runtime'},headers={'Origin':'https://untrusted.invalid'}).status_code == 403
    assert client.post(path,json={'kind':'runtime','message':'sensitive'}).status_code == 422
    for _ in range(5):
        assert client.post(path,json={'kind':'runtime'}).status_code == 204
    assert client.post(path,json={'kind':'runtime'}).status_code == 429
    assert snapshot(app)['counters']['frontend_runtime'] == 5


def test_api_timing_recording_occurs_after_send_off_event_loop():
    main_thread=get_ident()
    messages=[]
    class Recorder:
        def record(self,*args,**kwargs):
            assert get_ident() != main_thread
            assert messages[-1]['type'] == 'http.response.body'
            assert kwargs['latency']['api_latency'] >= 0
    async def app(scope,receive,send):
        await send({'type':'http.response.start','status':200,'headers':[]})
        await send({'type':'http.response.body','body':b'{}'})
    async def run():
        async def receive(): return {}
        async def send(message): messages.append(message)
        await ApiMetricsMiddleware(app,Recorder())({'type':'http','path':'/api/v1/example'},receive,send)
    asyncio.run(run())


def test_collector_received_deduped_filtered_and_workspace_counts(client,app,settings,recorder):
    workspace,_,source,rule=activate_pipeline(client,app,settings,telegram_id=100005)
    collector=CollectorService(app.state.database.session_factory,FakePostApi(),metrics=recorder)
    assert collector.process_envelope(envelope(source['id'],post_id='991'))
    assert not collector.process_envelope(envelope(source['id'],post_id='991'))
    with app.state.database.session_factory() as db:
        db.get(Subscription,rule['id']).include_originals=False
        db.commit()
    assert collector.process_envelope(envelope(source['id'],post_id='992'))
    data=snapshot(app)
    assert [data['counters'][key] for key in ('received','deduped','filtered')] == [3,1,1]
    scoped=snapshot(app,workspace_id=workspace)
    assert scoped['counters']['generated'] == 1 and scoped['counters']['filtered'] == 1


def test_worker_media_fallback_sets_actual_sent_at_and_latency(client,app,settings,recorder):
    message,_,_=prepare_task(client,app,settings,telegram_id=100006,username='sample',post_id='993')
    api=FakeDeliveryApi()
    api.errors['sendMediaGroup'].append(TelegramApiError('sendMediaGroup',400,'invalid media'))
    worker,_=build_worker(app,api)
    worker._metrics=recorder
    with app.state.database.session_factory() as db:
        task=db.get(DeliveryTask,message.task_id)
        task.post.created_at=datetime.now(timezone.utc)-timedelta(seconds=2)
        workspace=task.workspace_id
        db.commit()
    worker.process_message(message)
    with app.state.database.session_factory() as db:
        task=db.get(DeliveryTask,message.task_id)
        assert task.status.value == 'sent' and task.sent_at is not None
    assert snapshot(app)['latencies']['delivery_latency']['samples'] == 1
    assert snapshot(app)['counters']['media_failure'] == 1
    assert snapshot(app,workspace_id=workspace)['counters']['sent'] == 1
    worker.process_message(message)
    assert snapshot(app)['latencies']['delivery_latency']['samples'] == 1


def test_browser_redirect_failure_counts_login_rejection_without_url_data(client,app,settings):
    # Disabled browser login is a configuration observation, not a rejected user credential.
    response=client.get('/api/v1/auth/telegram/browser/callback?code=sensitive&state=sensitive',follow_redirects=False)
    assert response.status_code == 303
    with app.state.database.session_factory() as db:
        names=[row.metric for row in db.scalars(select(PlatformMetricDay))]
        assert 'login_unavailable' in names or 'login_rejected' in names
        assert all('sensitive' not in name for name in names)


def test_failed_login_is_counted_without_storing_input(client,app):
    response=client.post('/api/v1/auth/telegram/mini-app',json={'init_data':'sensitive-invalid-auth'})
    assert response.status_code == 401
    data=snapshot(app)
    assert data['counters']['login_rejected'] == 1
    assert 'sensitive-invalid-auth' not in str(data)


def test_percentiles_use_buckets_and_reject_negative_latency(app,recorder):
    for value in [1,5,20,1000]:
        recorder.record(latency={'delivery_latency':value})
    recorder.record(latency={'delivery_latency':-1})
    histogram=snapshot(app)['latencies']['delivery_latency']
    assert histogram['samples'] == 4
    assert histogram['p50_upper_ms'] == 10 and histogram['p95_upper_ms'] == 1000


def test_metrics_failures_do_not_change_completed_api_response(client,app,monkeypatch):
    def broken(*args,**kwargs):
        raise RuntimeError('synthetic recorder failure')
    monkeypatch.setattr(app.state.metrics,'record',broken)
    assert client.get('/api/v1/system/status').status_code == 200


def test_only_confirmed_unique_post_collision_counts_as_deduped(app,recorder,monkeypatch):
    from sqlalchemy.exc import IntegrityError
    import sqlite3
    collector=CollectorService(app.state.database.session_factory,FakePostApi(),metrics=recorder)
    def duplicate(*args,**kwargs):
        raise IntegrityError('synthetic',{},sqlite3.IntegrityError('UNIQUE constraint failed: x_posts.x_post_id'))
    monkeypatch.setattr(collector._posts,'persist',duplicate)
    with pytest.raises(IntegrityError):
        collector.process_envelope(envelope('synthetic'))
    assert snapshot(app)['counters']['deduped'] == 1
    def other(*args,**kwargs):
        raise IntegrityError('synthetic',{},sqlite3.IntegrityError('FOREIGN KEY constraint failed'))
    monkeypatch.setattr(collector._posts,'persist',other)
    with pytest.raises(IntegrityError):
        collector.process_envelope(envelope('synthetic'))
    assert snapshot(app)['counters']['deduped'] == 1
    assert snapshot(app)['counters']['received'] == 2


def test_browser_303_rejected_outcome_is_recorded(client,app,settings,monkeypatch):
    from apps.api.app.auth.telegram_oidc import TelegramLoginError
    settings.telegram_login_client_id='123'
    settings.telegram_login_client_secret='synthetic'
    settings.telegram_login_redirect_uri='https://panel.invalid/api/v1/auth/telegram/browser/callback'
    def rejected(*args,**kwargs):
        raise TelegramLoginError('synthetic rejection')
    monkeypatch.setattr('apps.api.app.api.auth.finish_login',rejected)
    response=client.get('/api/v1/auth/telegram/browser/callback?code=sensitive&state=sensitive',follow_redirects=False)
    assert response.status_code == 303
    assert snapshot(app)['counters']['login_rejected'] == 1


def test_invalid_message_id_is_unknown_not_success_or_latency(client,app,settings,recorder):
    message,_,_=prepare_task(client,app,settings,telegram_id=100007,username='synthetic',post_id='994',include_images=False)
    worker,_=build_worker(app,SimpleNamespace(call=lambda *args,**kwargs:{'message_id':0}))
    worker._metrics=recorder
    assert worker.process_message(message).value == 'uncertain'
    data=snapshot(app)
    assert data['counters']['worker_publish_success'] == 0
    assert data['counters']['worker_publish_unknown'] == 1
    assert data['latencies']['delivery_latency']['samples'] is None


def test_login_failure_rate_counts_terminal_attempts_not_session_reads(client, app, settings):
    assert snapshot(app)['login_failure']['rate_percent'] is None
    login(client,settings,991120)
    for _ in range(3):
        assert client.get('/api/v1/auth/me').status_code == 200
    assert snapshot(app)['login_failure'] == dict(scope='completed_authentication_attempts',completed=1,rate_percent=0.0,success=1,rejected=0,unavailable=0)
    assert client.post('/api/v1/auth/telegram/mini-app',json={'init_data':'bad'}).status_code == 401
    assert client.post('/api/v1/auth/telegram/browser/start').status_code == 503
    assert snapshot(app)['login_failure'] == dict(scope='completed_authentication_attempts',completed=3,rate_percent=66.67,success=1,rejected=1,unavailable=1)


def test_browser_start_success_is_not_completed_login_but_callback_is(client, app, settings, monkeypatch):
    from apps.api.app.auth.telegram import TelegramMiniAppUser
    settings.telegram_login_client_id='123'
    settings.telegram_login_client_secret='synthetic'
    settings.telegram_login_redirect_uri='https://panel.invalid/api/v1/auth/telegram/browser/callback'
    settings.telegram_login_client_secret = 'synthetic-client-secret-at-least-32-characters'
    assert client.post('/api/v1/auth/telegram/browser/start').status_code == 200
    assert snapshot(app)['login_failure']['completed'] is None
    monkeypatch.setattr('apps.api.app.api.auth.finish_login',lambda *args,**kwargs:TelegramMiniAppUser(id=991121,first_name='Synthetic'))
    assert client.get('/api/v1/auth/telegram/browser/callback?state=synthetic&code=synthetic',follow_redirects=False).status_code == 303
    assert snapshot(app)['login_failure']['success'] == 1
    assert snapshot(app)['login_failure']['completed'] == 1


@pytest.mark.parametrize('url',['sqlite://','sqlite:///:memory:'])
def test_in_memory_application_starts_without_separate_observation_database(settings,url):
    from apps.api.app.main import create_app
    from apps.credential_health import CredentialObserver
    settings.database_url=url
    memory_app=create_app(settings)
    assert memory_app.state.metrics.engine is None
    assert memory_app.state.metrics.record([('received',1)]) is False
    observer=CredentialObserver(memory_app.state.database.session_factory,'telegram','synthetic')
    assert observer.engine is None and observer.begin() is None
    memory_app.state.metrics.close()
    memory_app.state.database.dispose()
    memory_app.state.delivery_enqueuer._queue.close()
    memory_app.state.telemetry.close()

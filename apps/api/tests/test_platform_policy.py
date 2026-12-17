from datetime import datetime, timezone, timedelta
from io import BytesIO
from urllib.error import URLError
from contextlib import contextmanager

import pytest
from sqlalchemy import select, delete
from apps.api.app.db import (PlatformPolicy, XRequestDay, TelegramUser, Subscription, SubscriptionStatus,
                            TelegramChannel, ChannelStatus, XSource, XSourceStatus, AuditLog)
from apps.platform_policy import XRequestBudget, RequestLimitReached, PolicyUnavailable
from apps.x_api import XApi, XApiError
from apps.api.tests.test_workspace_resources import login, create_channel, create_source, create_rule


def admin(client,app,settings):
    payload=login(client,settings,810001)
    with app.state.database.session_factory() as db:
        db.get(TelegramUser,payload['user']['id']).is_platform_admin=True;db.commit()
    return payload


def setup_rules(client,app,settings):
    payload=admin(client,app,settings);space=payload['current_workspace']['id']
    channel=create_channel(client,space); first=create_source(client,space,'SourceOne');second=create_source(client,space,'SourceTwo')
    rules=[create_rule(client,space,channel['id'],source['id']) for source in (first,second)]
    with app.state.database.session_factory() as db:
        c=db.get(TelegramChannel,channel['id']);c.bot_can_post=True;c.status=ChannelStatus.active
        for source in (first,second):db.get(XSource,source['id']).status=XSourceStatus.active
        db.commit()
    return space,channel,rules


def test_admin_policy_versions_origin_types_and_revocation(client,app,settings):
    login(client,settings,810001)
    assert client.get('/api/v1/admin/policy').status_code==403
    admin(client,app,settings)
    initial=client.get('/api/v1/admin/policy').json();assert initial['version']==1 and initial['x_requests']['remaining'] is None
    body=dict(expected_version=1,active_subscription_limit=2,x_daily_request_limit=3)
    assert client.patch('/api/v1/admin/policy',json=body,headers={'Origin':'https://evil.invalid'}).status_code==403
    for key,value in [('active_subscription_limit',True),('x_daily_request_limit','5'),('expected_version',0),('active_subscription_limit',-1),('x_daily_request_limit',2**31)]:
        assert client.patch('/api/v1/admin/policy',json={**body,key:value}).status_code==422
    response=client.patch('/api/v1/admin/policy',json=body);assert response.status_code==200
    assert response.json()['version']==2 and response.json()['x_requests']['remaining']==3
    assert client.patch('/api/v1/admin/policy',json=body).status_code==409
    with app.state.database.session_factory() as db:
        user=db.scalar(select(TelegramUser));user.is_platform_admin=False;db.commit()
    assert client.patch('/api/v1/admin/policy',json={**body,'expected_version':2}).status_code==403


def test_rule_quota_pause_audit_and_normal_resume(client,app,settings):
    space,channel,rules=setup_rules(client,app,settings)
    response=client.patch('/api/v1/admin/policy',json=dict(expected_version=1,active_subscription_limit=1,x_daily_request_limit=0));assert response.status_code==200
    urls=[f"/api/v1/workspaces/{space}/subscriptions/{r['id']}" for r in rules]
    assert client.patch(urls[0],json={'status':'active'}).status_code==200
    assert client.patch(urls[0],json={'status':'active'}).status_code==200
    assert client.patch(urls[1],json={'status':'active'}).status_code==409
    assert client.get('/api/v1/admin/policy').json()['active_subscriptions']==1
    body=dict(target_type='channel',target_id=channel['id'],confirmed=True)
    assert client.post('/api/v1/admin/pause-subscriptions',json={**body,'confirmed':'true'}).status_code==422
    assert client.post('/api/v1/admin/pause-subscriptions',json={**body,'confirmed':False}).status_code==400
    assert client.post('/api/v1/admin/pause-subscriptions',json=body).json()['paused_count']==1
    assert client.post('/api/v1/admin/pause-subscriptions',json=body).json()['paused_count']==0
    assert client.patch(urls[1],json={'status':'active'}).status_code==200
    assert client.post('/api/v1/admin/pause-subscriptions',json=dict(target_type='workspace',target_id=space,confirmed=True)).json()['paused_count']==1
    with app.state.database.session_factory() as db:
        actions=list(db.scalars(select(AuditLog.action)))
        assert 'platform.subscriptions.pause.count_1' in actions
        assert db.get(TelegramChannel,channel['id']).bot_can_post


def test_target_search_literal_and_truncation(client,app,settings):
    space,channel,_=setup_rules(client,app,settings)
    with app.state.database.session_factory() as db:
        db.get(TelegramChannel,channel['id']).title='literal_%'
        db.add(TelegramChannel(workspace_id=space,telegram_chat_id=-55556,title='other'));db.commit()
    found=client.get('/api/v1/admin/control-targets',params={'query':'_%'}).json()
    assert len(found['channels'])==1 and found['channels'][0]['title']=='literal_%'
    assert client.get('/api/v1/admin/control-targets?limit=1').json()['truncated']
    assert client.get('/api/v1/admin/control-targets',params={'query':'x'*121}).status_code==422
    assert client.get('/api/v1/admin/control-targets?limit=101').status_code==422


def test_budget_atomic_persistent_utc_and_limit_lowering(app):
    now=[datetime(2026,10,16,23,59,tzinfo=timezone.utc)]
    factory=app.state.database.session_factory
    with factory() as db:db.get(PlatformPolicy,1).x_daily_request_limit=2;db.commit()
    budget=XRequestBudget(factory,clock=lambda:now[0]);budget.reserve();XRequestBudget(factory,clock=lambda:now[0]).reserve()
    with pytest.raises(RequestLimitReached):budget.reserve()
    with pytest.raises(RequestLimitReached):budget.check_stream()
    now[0]+=timedelta(minutes=2);budget.reserve()
    with factory() as db:
        assert db.get(XRequestDay,'2026-10-16').attempts==2
        assert db.get(XRequestDay,'2026-10-17').attempts==1
        db.get(PlatformPolicy,1).x_daily_request_limit=0;db.commit()
    budget.reserve();budget.check_stream()
    with factory() as db:db.execute(delete(PlatformPolicy));db.commit()
    with pytest.raises(PolicyUnavailable):budget.reserve()
    with pytest.raises(PolicyUnavailable):budget.check_stream()


def test_network_failure_consumes_reservation_and_limit_blocks_network(app,monkeypatch):
    calls=[]
    def network(*args,**kwargs):calls.append(1);raise URLError('synthetic')
    monkeypatch.setattr('apps.x_api.urlopen',network)
    factory=app.state.database.session_factory
    with factory() as db:db.get(PlatformPolicy,1).x_daily_request_limit=1;db.commit()
    api=XApi('synthetic',budget=XRequestBudget(factory))
    with pytest.raises(XApiError,match='network_unavailable'):api.lookup_user('test')
    with pytest.raises(XApiError,match='local_request_limit'):api.lookup_user('test')
    assert calls==[1]


def test_stream_heartbeat_rechecks_budget_before_yield(app,monkeypatch):
    factory=app.state.database.session_factory;budget=XRequestBudget(factory)
    with factory() as db:db.get(PlatformPolicy,1).x_daily_request_limit=2;db.commit()
    class Response(BytesIO):
        def read1(self,*args):
            budget.reserve()
            return b'{"data":{"id":"1"}}\n'
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:Response())
    api=XApi('synthetic',budget=budget)
    with pytest.raises(XApiError,match='local_request_limit'):
        list(api.iter_filtered_stream(stop_after_seconds=10))
    with factory() as db:assert db.scalar(select(XRequestDay)).attempts==2


def test_x_error_survives_contextmanager():
    @contextmanager
    def context():yield
    with pytest.raises(XApiError,match='local_request_limit'):
        with context():raise XApiError(429,'local_request_limit','safe')


def test_collector_recovers_queue_before_x_budget_failure(app):
    from apps.collector.service import CollectorService
    class DeniedApi:
        def list_stream_rules(self):raise XApiError(429,'local_request_limit','safe')
    class Enqueuer:
        calls=0
        def enqueue_pending(self,**kwargs):self.calls+=1;return 2
    service=CollectorService(app.state.database.session_factory,DeniedApi())
    enqueuer=Enqueuer();service._enqueuer=enqueuer
    with pytest.raises(XApiError,match='local_request_limit'):service.run_once()
    assert enqueuer.calls==1


def test_x_network_redirect_and_response_limits(monkeypatch):
    from apps.x_api import NoRedirect
    assert NoRedirect().redirect_request(None,None,302,'',{},'https://evil.invalid') is None
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:BytesIO(b'x'*(8*1024*1024+1)))
    with pytest.raises(XApiError,match='invalid_response'):XApi('synthetic').lookup_user('test')


def test_live_api_budget_does_not_self_lock_sqlite_and_revoked_session_rechecked(client,app,settings,monkeypatch):
    from apps.api.app.db import WebSession
    from apps.api.app.db.models import utc_now
    payload=login(client,settings,810002);space=payload['current_workspace']['id']
    source=create_source(client,space,'VerifySource')
    factory=app.state.database.session_factory
    from cryptography.fernet import Fernet
    from apps.api.app.api import resources
    settings.x_collector_provider = 'x_api'
    settings.credential_encryption_key = Fernet.generate_key().decode()
    assert client.put(f'/api/v1/workspaces/{space}/x-credential',
                      json={'bearer_token': 'synthetic-workspace-budget-token'}).status_code == 200
    def workspace_api(token, **options):
        assert token == 'synthetic-workspace-budget-token'
        return XApi(token, **options)
    monkeypatch.setattr(resources, 'XApi', workspace_api)
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:BytesIO(b'{"data":{"id":"111","username":"VerifySource","name":"Test"}}'))
    url=f"/api/v1/workspaces/{space}/x-sources/{source['id']}/verify"
    assert client.post(url).status_code==200
    def revoke(*a,**k):
        with factory() as db:
            for session in db.scalars(select(WebSession)):session.revoked_at=utc_now()
            db.commit()
        return BytesIO(b'{"data":{"id":"111","username":"VerifySource","name":"Changed"}}')
    monkeypatch.setattr('apps.x_api.urlopen',revoke)
    assert client.post(url).status_code==401
    with factory() as db:
        assert db.get(XSource,source['id']).display_name=='Test'
        assert db.scalar(select(XRequestDay)).attempts==2


@pytest.mark.parametrize('retry',['9'*5000,'-1','１２３','Wed, 21 Oct 2026 07:28:00 GMT','60'])
def test_upstream_errors_are_sanitized_and_retry_bounded(retry):
    from urllib.error import HTTPError
    error=HTTPError('https://api.x.com',429,'sensitive-secret',{'Retry-After':retry},BytesIO(b'{"title":"secret-token\\nlog","detail":"secret"}'))
    value=XApi._http_error(error)
    assert value.title=='rate_limited' and value.detail=='X API 请求失败'
    assert 'secret' not in str(value)
    assert value.retry_after==(60 if retry=='60' else None)


def test_slow_drip_response_stops_at_total_deadline(monkeypatch):
    now=[0.0];calls=[]
    class Response(BytesIO):
        def read1(self,count):now[0]+=11;calls.append(1);return b' '
    monkeypatch.setattr('apps.x_api.time.monotonic',lambda:now[0])
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:Response())
    with pytest.raises(XApiError,match='network_unavailable'):XApi('synthetic').lookup_user('test')
    assert len(calls)==3

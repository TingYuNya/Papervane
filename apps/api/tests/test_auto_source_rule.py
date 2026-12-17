"""Automatic source verification and immediately active rule creation."""
import pytest
from sqlalchemy import func, select
from apps.api.app.db import (XSource, WorkspaceXSource, WorkspaceXCredential, Subscription,
                            TelegramChannel, ChannelStatus, PlatformPolicy, WorkspaceMember,
                            WorkspaceRole, WorkspaceSourceStatus)
from apps.api.tests.test_workspace_resources import login, create_channel, create_source
from apps.api.tests.test_x_integration import FakeXApi, configure_workspace_api
from apps.x_api import XUser, XApiError


def setup(client, app, settings, monkeypatch):
    session = login(client, settings, 991001)
    workspace = session['current_workspace']['id']
    fake = FakeXApi()
    fake.users['openai'] = XUser('1234', 'OpenAI', 'Official name')
    configure_workspace_api(client, app, workspace, fake, monkeypatch)
    return workspace, fake, session


def test_add_verifies_before_commit_and_duplicate_is_safe(client, app, settings, monkeypatch):
    workspace, fake, _ = setup(client, app, settings, monkeypatch)
    url = f'/api/v1/workspaces/{workspace}/x-sources'
    response = client.post(url, json={'username': '@OpenAI', 'display_name': 'untrusted'})
    assert response.status_code == 201
    assert response.json()['source_status'] == 'active'
    assert response.json()['display_name'] == 'Official name'
    assert response.json()['x_user_id'] == '1234'
    assert client.post(url, json={'username': 'OpenAI'}).status_code == 409
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XSource)) == 1
        assert db.scalar(select(func.count()).select_from(WorkspaceXSource)) == 1


@pytest.mark.parametrize('status,expected', [(404,422),(401,503),(403,503),(429,503),(None,503)])
def test_failed_lookup_leaves_no_source_or_link(client, app, settings, monkeypatch, status, expected):
    workspace, fake, _ = setup(client, app, settings, monkeypatch)
    fake.users['openai'] = XApiError(status, 'synthetic failure', '')
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).status_code == expected
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XSource)) == 0
        assert db.scalar(select(func.count()).select_from(WorkspaceXSource)) == 0


def test_add_requires_own_credential_even_for_global_active_source(client, app, settings, monkeypatch):
    workspace, fake, _ = setup(client, app, settings, monkeypatch)
    source = create_source(client, workspace)
    from apps.x_sources import apply_verified_user
    with app.state.database.session_factory() as db:
        apply_verified_user(db.get(XSource,source['id']),fake.users['openai'])
        db.delete(db.scalar(select(WorkspaceXSource)))
        db.commit()
    fake.users['openai'] = XApiError(401, 'invalid token', '')
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).status_code == 503
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WorkspaceXSource)) == 0
        assert db.get(XSource,source['id']).status.value == 'active'


@pytest.mark.parametrize('change,expected', [('credential',409),('role',403)])
def test_lookup_rechecks_access_and_credential_after_network(client, app, settings, monkeypatch, change, expected):
    workspace, fake, session = setup(client, app, settings, monkeypatch)
    def lookup(username):
        with app.state.database.session_factory() as db:
            if change == 'credential':
                db.get(WorkspaceXCredential,workspace).token_fingerprint = 'changed'
            else:
                db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace)).role=WorkspaceRole.viewer
            db.commit()
        return XUser('1234','openai','OpenAI')
    fake.lookup_user=lookup
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).status_code == expected
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WorkspaceXSource)) == 0


def test_pending_retry_keeps_disabled_link_disabled(client, app, settings, monkeypatch):
    workspace, _, _ = setup(client, app, settings, monkeypatch)
    source = create_source(client,workspace)
    with app.state.database.session_factory() as db:
        db.scalar(select(WorkspaceXSource)).status=WorkspaceSourceStatus.disabled
        db.commit()
    response=client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'})
    assert response.status_code==201
    assert response.json()['id']==source['id']
    assert response.json()['source_status']=='active'
    assert response.json()['workspace_status']=='disabled'


def test_rule_create_active_and_failed_readiness_leaves_no_rule(client, app, settings, monkeypatch):
    workspace, _, _ = setup(client, app, settings, monkeypatch)
    source=client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).json()
    channel=create_channel(client,workspace)
    url=f'/api/v1/workspaces/{workspace}/subscriptions'
    body={'channel_id':channel['id'],'x_source_id':source['id']}
    assert client.post(url,json=body).status_code==409
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Subscription))==0
        record=db.get(TelegramChannel,channel['id']);record.status=ChannelStatus.active;record.bot_can_post=True
        db.commit()
    response=client.post(url,json=body)
    assert response.status_code==201
    assert response.json()['status']=='active'
    duplicate=client.post(url,json=body)
    assert duplicate.status_code==409
    assert '已存在' in duplicate.json()['detail']
    assert client.patch(url+'/'+response.json()['id'],json={'status':'paused'}).status_code==200
    assert client.patch(url+'/'+response.json()['id'],json={'status':'active'}).status_code==200


@pytest.mark.parametrize('blocked', ['quota','credential','source','disabled'])
def test_rule_create_checks_quota_credential_source(client,app,settings,monkeypatch,blocked):
    workspace,_,_=setup(client,app,settings,monkeypatch)
    source=client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).json()
    channel=create_channel(client,workspace)
    with app.state.database.session_factory() as db:
        record=db.get(TelegramChannel,channel['id']);record.status=ChannelStatus.active;record.bot_can_post=True
        if blocked=='credential':db.delete(db.get(WorkspaceXCredential,workspace))
        if blocked=='source':
            from apps.api.app.db import XSourceStatus
            db.get(XSource,source['id']).status=XSourceStatus.invalid
        if blocked=='disabled':db.scalar(select(WorkspaceXSource)).status=WorkspaceSourceStatus.disabled
        if blocked=='quota':
            db.get(PlatformPolicy,1).active_subscription_limit=1
            monkeypatch.setattr('apps.platform_policy.active_count',lambda db:1)
        db.commit()
    response=client.post(f'/api/v1/workspaces/{workspace}/subscriptions',json={'channel_id':channel['id'],'x_source_id':source['id']})
    assert response.status_code==409
    with app.state.database.session_factory() as db:assert db.scalar(select(func.count()).select_from(Subscription))==0


def test_global_disabled_source_cannot_be_restored_by_add(client,app,settings,monkeypatch):
    from apps.api.app.db import XSourceStatus
    workspace,_,_=setup(client,app,settings,monkeypatch)
    source=create_source(client,workspace)
    with app.state.database.session_factory() as db:
        db.get(XSource,source['id']).status=XSourceStatus.disabled
        db.commit()
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).status_code==409
    with app.state.database.session_factory() as db:assert db.get(XSource,source['id']).status==XSourceStatus.disabled


def test_concurrent_adds_do_not_duplicate_source_or_link(client,app,settings,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from fastapi.testclient import TestClient
    workspace,fake,_=setup(client,app,settings,monkeypatch)
    barrier=Barrier(2)
    def lookup(username):
        barrier.wait(timeout=5)
        return XUser('1234','openai','OpenAI')
    fake.lookup_user=lookup
    def add():
        with TestClient(app,base_url='http://localhost',headers={'Origin':'http://localhost:5173'}) as other:
            other.cookies.update(client.cookies)
            return other.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).status_code
    with ThreadPoolExecutor(max_workers=2) as executor:
        results=list(executor.map(lambda _:add(),range(2)))
    assert sorted(results)==[201,409]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XSource))==1
        assert db.scalar(select(func.count()).select_from(WorkspaceXSource))==1


def test_concurrent_active_rule_creates_respect_quota(client,app,settings,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from fastapi.testclient import TestClient
    from apps.api.app.db import XSourceStatus
    workspace,_,_=setup(client,app,settings,monkeypatch)
    channel=create_channel(client,workspace)
    sources=[create_source(client,workspace,name) for name in ('one','two')]
    with app.state.database.session_factory() as db:
        record=db.get(TelegramChannel,channel['id']);record.status=ChannelStatus.active;record.bot_can_post=True
        for source in sources:db.get(XSource,source['id']).status=XSourceStatus.active
        db.get(PlatformPolicy,1).active_subscription_limit=1
        db.commit()
    barrier=Barrier(2)
    def add(source):
        with TestClient(app,base_url='http://localhost',headers={'Origin':'http://localhost:5173'}) as other:
            other.cookies.update(client.cookies)
            barrier.wait(timeout=5)
            return other.post(f'/api/v1/workspaces/{workspace}/subscriptions',json={'channel_id':channel['id'],'x_source_id':source['id']}).status_code
    with ThreadPoolExecutor(max_workers=2) as executor:results=list(executor.map(add,sources))
    assert sorted(results)==[201,409]
    with app.state.database.session_factory() as db:assert db.scalar(select(func.count()).select_from(Subscription))==1


def test_add_does_not_restore_link_removed_during_lookup(client,app,settings,monkeypatch):
    workspace,fake,_=setup(client,app,settings,monkeypatch)
    source=create_source(client,workspace)
    def lookup(username):
        with app.state.database.session_factory() as db:
            db.delete(db.scalar(select(WorkspaceXSource)))
            db.commit()
        return XUser('1234','openai','OpenAI')
    fake.lookup_user=lookup
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'}).status_code==409
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WorkspaceXSource))==0
        assert db.get(XSource,source['id']).status.value=='pending_verification'


def test_add_without_credential_fails_before_x(client,app,settings,monkeypatch):
    app.state.settings.x_collector_provider='x_api'
    workspace=login(client,settings,991009)['current_workspace']['id']
    monkeypatch.setattr('apps.api.app.api.resources.XApi',lambda *a,**kw:pytest.fail('must not contact X'))
    response=client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'openai'})
    assert response.status_code==503
    with app.state.database.session_factory() as db:assert db.scalar(select(func.count()).select_from(XSource))==0


@pytest.mark.parametrize('role', [WorkspaceRole.viewer,WorkspaceRole.operator])
def test_create_source_and_active_rule_deny_non_managers(client,app,settings,monkeypatch,role):
    workspace,fake,_=setup(client,app,settings,monkeypatch)
    source=create_source(client,workspace)
    channel=create_channel(client,workspace)
    with app.state.database.session_factory() as db:
        db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace)).role=role
        db.commit()
    fake.lookup_user=lambda username:pytest.fail('unauthorized lookup')
    assert client.post(f'/api/v1/workspaces/{workspace}/x-sources',json={'username':'other'}).status_code==403
    assert client.post(f'/api/v1/workspaces/{workspace}/subscriptions',json={'channel_id':channel['id'],'x_source_id':source['id']}).status_code==403

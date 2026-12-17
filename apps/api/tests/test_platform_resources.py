from datetime import datetime, timezone
import pytest
from sqlalchemy import select
from apps.api.app.db import (TelegramUser, Workspace, WorkspaceMember, WorkspaceRole, Subscription,
                            SubscriptionStatus, AuditLog)
from apps.api.app.db.models import WorkspaceMetricDay
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login


@pytest.fixture
def resources_setup(client,app,settings):
    workspace,channel,source,rule=seed_history(client,app,settings,1)
    with app.state.database.session_factory() as db:
        user=db.scalar(select(TelegramUser).where(TelegramUser.telegram_id==88001))
        user.is_platform_admin=True
        user_id=user.id
        db.commit()
    return workspace,channel,source,rule,user_id


@pytest.mark.parametrize('kind',['users','workspaces','channels','sources','subscriptions'])
def test_resource_lists_are_platform_only_and_safe(resources_setup,client,app,settings,kind):
    path=f'/api/v1/admin/resources/{kind}'
    result=client.get(path)
    assert result.status_code==200,result.text
    assert result.headers['cache-control']=='no-store'
    assert result.json()['items'] and result.json()['next_cursor'] is None
    assert not any(key in result.text for key in ('token','session','fingerprint','last_error','snapshot','photo_url'))
    login(client,settings,88002)
    assert client.get(path).status_code==403


def test_owner_spaces_include_team_exclude_member_and_recheck_before_pause(resources_setup,client,app):
    workspace,channel,source,rule,owner=resources_setup
    with app.state.database.session_factory() as db:
        team=Workspace(id='team-owned',name='Owned team')
        member=Workspace(id='team-member',name='Member only')
        db.add_all([team,member]);db.flush()
        db.add_all([WorkspaceMember(workspace_id=team.id,user_id=owner,role=WorkspaceRole.owner),
                    WorkspaceMember(workspace_id=member.id,user_id=owner,role=WorkspaceRole.admin)])
        db.commit()
    path='/api/v1/admin/resources/workspaces'
    result=client.get(path,params={'owner_user_id':owner}).json()
    assert {row['id'] for row in result['items']}=={workspace,'team-owned'}
    payload={'target_type':'workspace','target_id':workspace,'confirmed':True,'expected_owner_user_id':owner}
    assert client.post('/api/v1/admin/pause-subscriptions',json={**payload,'target_id':'team-member'}).status_code==409
    with app.state.database.session_factory() as db:
        db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace,WorkspaceMember.user_id==owner)).role=WorkspaceRole.admin
        db.commit()
    assert client.post('/api/v1/admin/pause-subscriptions',json=payload).status_code==409
    with app.state.database.session_factory() as db:
        assert db.get(Subscription,rule['id']).status==SubscriptionStatus.active
        db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace,WorkspaceMember.user_id==owner)).role=WorkspaceRole.owner
        db.commit()
    result=client.post('/api/v1/admin/pause-subscriptions',json=payload)
    assert result.json()['paused_count']==1
    with app.state.database.session_factory() as db:
        assert db.get(Subscription,rule['id']).status==SubscriptionStatus.paused
        assert db.scalar(select(AuditLog).where(AuditLog.action=='platform.subscriptions.pause.count_1')).target_id==workspace


def test_pagination_search_literal_scope_and_utc_unknown(resources_setup,client,app):
    workspace,channel,source,rule,owner=resources_setup
    with app.state.database.session_factory() as db:
        db.add_all([Workspace(id=f'w-{i:03d}',name=f'Extra {i}') for i in range(105)])
        db.get(Workspace,workspace).name='Literal %_ special'
        db.commit()
    path='/api/v1/admin/resources/workspaces'
    ids=[];cursor=None
    while True:
        page=client.get(path,params={'limit':25,**({'cursor':cursor} if cursor else {})}).json()
        ids.extend(row['id'] for row in page['items'])
        cursor=page['next_cursor']
        if not cursor:break
    assert len(ids)==106 and len(set(ids))==106
    result=client.get(path,params={'query':'%_'}).json()
    assert [row['id'] for row in result['items']]==[workspace]
    assert result['items'][0]['today_sent'] is None
    assert result['items'][0]['active_channels']==1 and result['items'][0]['active_subscriptions']==1
    assert client.get(path,params={'cursor':'w-000','query':'%_'}).status_code==404
    assert client.get(path,params={'cursor':'w-000','owner_user_id':owner}).status_code==404
    assert client.get(path,params={'limit':101}).status_code==422
    assert client.get('/api/v1/admin/resources/users',params={'workspace_id':workspace}).status_code==422
    for kind in ('channels','sources','subscriptions'):
        assert len(client.get(f'/api/v1/admin/resources/{kind}',params={'workspace_id':workspace}).json()['items'])==1
        assert client.get(f'/api/v1/admin/resources/{kind}',params={'workspace_id':'w-000'}).json()['items']==[]
    now=datetime.now(timezone.utc)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceMetricDay(workspace_id=workspace,day=now.date().isoformat(),metric='sent',count=0,first_observed_at=now,last_observed_at=now));db.commit()
    result=client.get(path,params={'query':'%_'}).json()
    assert result['day_utc']==now.date().isoformat() and result['items'][0]['today_sent']==0

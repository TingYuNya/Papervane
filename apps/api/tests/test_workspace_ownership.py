from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import AuditLog, TelegramUser, Workspace, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_workspace_resources import login


def setup_members(client, app, settings):
    owner = login(client, settings, 82001)
    wid = owner['current_workspace']['id']
    with TestClient(app, headers={'Origin': 'http://localhost:5173'}) as other:
        successor = login(other, settings, 82002)
        invitation = client.post(f'/api/v1/workspaces/{wid}/invitations', json={'role': 'viewer'})
        assert invitation.status_code == 201
        accepted = other.post('/api/v1/invitations/accept', json={'code': invitation.json()['code']})
        assert accepted.status_code == 200
    member = next(item for item in client.get(f'/api/v1/workspaces/{wid}/members').json()
                  if item['user_id'] == successor['user']['id'])
    return owner, successor, member


def test_transfer_preserves_team_and_new_owners_personal_space(client, app, settings):
    owner, successor, member = setup_members(client, app, settings)
    wid = owner['current_workspace']['id']
    base = f'/api/v1/workspaces/{wid}'
    result = client.post(base + '/ownership', json={'member_id': member['id'], 'confirmation': '转移所有权'})
    assert result.status_code == 200 and result.json()['role'] == 'owner'
    assert client.patch(base + '/settings', json={'name': 'old-owner'}).status_code == 403
    assert client.patch(base + f"/members/{member['id']}", json={'role': 'viewer', 'expected_role': 'admin'}).status_code == 403
    assert client.delete(base + f"/members/{member['id']}").status_code == 403
    assert client.post(base + '/ownership', json={'member_id': member['id'], 'confirmation': '转移所有权'}).status_code == 403
    assert client.patch(base + '/template', json={'layout': 'text_first'}).status_code == 200
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, wid).personal_owner_user_id is None
        assert db.get(Workspace, successor['current_workspace']['id']).personal_owner_user_id == successor['user']['id']
        members = list(db.scalars(select(WorkspaceMember).where(WorkspaceMember.workspace_id == wid)))
        assert {m.user_id: m.role for m in members} == {owner['user']['id']: WorkspaceRole.admin, successor['user']['id']: WorkspaceRole.owner}
        assert db.scalar(select(AuditLog).where(AuditLog.action == 'workspace.ownership.transferred')).target_id == member['id']
    with TestClient(app, headers={'Origin': 'http://localhost:5173'}) as other:
        login(other, settings, 82002)
        assert other.patch(base + '/settings', json={'name': 'new-owner'}).status_code == 200
        assert other.delete(base + f"/members/{member['id']}").status_code == 409
    # Former owner can delete their personal account without deleting the transferred workspace.
    preview = client.post('/api/v1/privacy/prepare').json()
    assert not any(item['code'] == 'shared_owner' for item in preview['blockers'])
    result = client.request('DELETE', '/api/v1/privacy', json={'token': preview['token'], 'confirmation': '删除我的数据'})
    assert result.status_code == 204
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, wid) is not None
        assert db.get(TelegramUser, successor['user']['id']) is not None
        assert db.get(TelegramUser, owner['user']['id']) is None


def test_transfer_origin_confirmation_self_and_foreign_member(client, app, settings):
    owner, successor, member = setup_members(client, app, settings)
    wid = owner['current_workspace']['id']
    base = f'/api/v1/workspaces/{wid}'
    own_member = next(item for item in client.get(base + '/members').json() if item['role'] == 'owner')
    payload = {'member_id': member['id'], 'confirmation': '转移所有权'}
    assert client.post(base + '/ownership', json=payload, headers={'Origin': 'https://evil.test'}).status_code == 403
    assert client.post(base + '/ownership', json={**payload, 'confirmation': 'yes'}).status_code == 422
    assert client.post(base + '/ownership', json={**payload, 'member_id': own_member['id']}).status_code == 409
    assert client.post(base + '/ownership', json={**payload, 'member_id': 'absent'}).status_code == 404
    with app.state.database.session_factory() as db:
        foreign = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == successor['current_workspace']['id']))
        foreign_id = foreign.id
    assert client.post(base + '/ownership', json={**payload, 'member_id': foreign_id}).status_code == 404
    with TestClient(app, headers={'Origin': 'http://localhost:5173'}) as other:
        login(other, settings, 82002)
        assert other.post(base + '/ownership', json=payload).status_code == 403


def test_owner_can_transfer_only_to_current_member(client, app, settings):
    owner, _, member = setup_members(client, app, settings)
    base = f"/api/v1/workspaces/{owner['current_workspace']['id']}"
    assert client.delete(base + f"/members/{member['id']}").status_code == 204
    assert client.post(base + '/ownership', json={'member_id': member['id'], 'confirmation': '转移所有权'}).status_code == 404


def test_concurrent_owner_transfers_have_one_winner(client, app, settings):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    owner, _, member = setup_members(client, app, settings)
    url = f"/api/v1/workspaces/{owner['current_workspace']['id']}/ownership"
    token = client.cookies.get(settings.session_cookie_name)
    barrier = Barrier(2)
    def transfer():
        with TestClient(app, headers={'Origin': 'http://localhost:5173'}) as contender:
            contender.cookies.set(settings.session_cookie_name, token)
            barrier.wait()
            return contender.post(url, json={'member_id': member['id'], 'confirmation': '转移所有权'}).status_code
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: transfer(), range(2)))
    assert sorted(results) == [200, 403]
    with app.state.database.session_factory() as db:
        members = list(db.scalars(select(WorkspaceMember).where(WorkspaceMember.workspace_id == owner['current_workspace']['id'])))
        assert sum(m.role == WorkspaceRole.owner for m in members) == 1
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.ownership.transferred')))) == 1

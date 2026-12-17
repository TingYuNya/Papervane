from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.auth.session import create_web_session
from apps.api.app.db import AuditLog, TelegramUser, Workspace, WorkspaceInvitation, WorkspaceMember, WorkspaceRole


def identity(app, settings, telegram_id, *, platform=False, workspace=False):
    with app.state.database.session_factory() as db:
        user = TelegramUser(telegram_id=telegram_id, first_name=str(telegram_id), is_platform_admin=platform)
        db.add(user)
        db.flush()
        space = None
        if workspace:
            space = Workspace(name='测试空间', personal_owner_user_id=user.id)
            db.add(space)
            db.flush()
            db.add(WorkspaceMember(workspace_id=space.id, user_id=user.id, role=WorkspaceRole.owner))
        _, token = create_web_session(db, user, settings)
        db.commit()
        return user.id, space.id if space else None, token


def session(app, settings, token):
    return TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost:5173'},
        cookies={settings.session_cookie_name: token})


def test_owner_provisions_isolated_workspace_and_retired_grant(app, settings):
    owner, _, token = identity(app, settings, 81001, platform=True)
    target, _, target_token = identity(app, settings, 81002)
    with session(app, settings, token) as client:
        result = client.post(f'/api/v1/admin/access/{target}/workspace', json={'name': '独立空间', 'confirmed': True})
        assert result.status_code == 201, result.text
        assert result.json()['user']['account_role'] == 'admin'
        assert client.post(f'/api/v1/admin/access/{target}/workspace', json={'name': '重复', 'confirmed': True}).status_code == 409
        assert client.patch(f'/api/v1/admin/access/{target}', json={'is_platform_admin': True}).status_code == 410
        listing = client.get('/api/v1/admin/access').json()
        assert listing['owner_count'] == 1
        assert {item['account_role'] for item in listing['items']} == {'owner', 'admin'}
    with session(app, settings, target_token) as client:
        assert client.get('/api/v1/admin/access').status_code == 403
        assert client.post(f'/api/v1/admin/access/{owner}/workspace', json={'name': '越权', 'confirmed': True}).status_code == 403
    with app.state.database.session_factory() as db:
        assert not db.get(TelegramUser, target).is_platform_admin


def test_invitation_accept_isolated_idempotent_and_no_plaintext_storage(app, settings):
    owner, space, token = identity(app, settings, 81101, workspace=True)
    member, _, member_token = identity(app, settings, 81102)
    other, _, other_token = identity(app, settings, 81103)
    with session(app, settings, token) as client:
        result = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'operator'})
        assert result.status_code == 201, result.text
        invitation = result.json()
        listing = client.get(f'/api/v1/workspaces/{space}/invitations')
        assert invitation['code'] not in listing.text
    with session(app, settings, member_token) as client:
        result = client.post('/api/v1/invitations/accept', json={'code': invitation['code']})
        assert result.status_code == 200, result.text
        assert result.json()['current_workspace']['id'] == space
        assert client.post('/api/v1/invitations/accept', json={'code': invitation['code']}).status_code == 200
        assert client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).status_code == 403
    with session(app, settings, other_token) as client:
        assert client.post('/api/v1/invitations/accept', json={'code': invitation['code']}).status_code == 409
        assert client.get(f'/api/v1/workspaces/{space}/invitations').status_code == 404
    with app.state.database.session_factory() as db:
        saved = db.get(WorkspaceInvitation, invitation['invitation']['id'])
        assert saved.token_hash != invitation['code']
        memberships = list(db.scalars(select(WorkspaceMember).where(WorkspaceMember.user_id == member)))
        assert len(memberships) == 1 and memberships[0].role == WorkspaceRole.operator
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.invitation.accepted')))) == 1


def test_invitation_revocation_creator_demotion_and_role_validation(app, settings):
    owner, space, token = identity(app, settings, 81201, workspace=True)
    member, _, member_token = identity(app, settings, 81202)
    with session(app, settings, token) as client:
        for role in ['owner', 'admin']:
            assert client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': role}).status_code == 422
        first = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).json()
        second = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).json()
        assert client.post(f"/api/v1/workspaces/{space}/invitations/{first['invitation']['id']}/revoke", json={'confirmed': True}).status_code == 200
        assert client.post(f'/api/v1/workspaces/{space}/members', json={'telegram_id': 81202, 'role': 'viewer'}).status_code == 410
    with app.state.database.session_factory() as db:
        db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == owner)).role = WorkspaceRole.viewer
        db.commit()
    with session(app, settings, member_token) as client:
        for code in [first['code'], second['code']]:
            assert client.post('/api/v1/invitations/accept', json={'code': code}).status_code == 409


def test_platform_owner_transfers_real_owner_and_invite_does_not_downgrade(app, settings):
    platform, _, token = identity(app, settings, 81301, platform=True)
    owner, space, _ = identity(app, settings, 81302, workspace=True)
    member, _, member_token = identity(app, settings, 81303)
    with app.state.database.session_factory() as db:
        membership = WorkspaceMember(workspace_id=space, user_id=member, role=WorkspaceRole.admin)
        db.add(membership)
        db.commit()
        membership_id = membership.id
    with session(app, settings, token) as client:
        invitation = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).json()
        result = client.post(f'/api/v1/workspaces/{space}/ownership', json={'member_id': membership_id, 'confirmation': '转移所有权'})
        assert result.status_code == 200, result.text
    with session(app, settings, member_token) as client:
        assert client.post('/api/v1/invitations/accept', json={'code': invitation['code']}).status_code == 200
    with app.state.database.session_factory() as db:
        rows = list(db.scalars(select(WorkspaceMember).where(WorkspaceMember.workspace_id == space)))
        assert [(row.user_id, row.role) for row in rows if row.role == WorkspaceRole.owner] == [(member, WorkspaceRole.owner)]
        assert next(row.role for row in rows if row.user_id == owner) == WorkspaceRole.admin
        assert all(row.user_id != platform for row in rows)


def test_single_invitation_concurrent_claim_has_one_winner(app, settings):
    _, space, token = identity(app, settings, 81401, workspace=True)
    _, _, first = identity(app, settings, 81402)
    _, _, second = identity(app, settings, 81403)
    with session(app, settings, token) as client:
        code = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).json()['code']
    def claim(token):
        with session(app, settings, token) as client:
            return client.post('/api/v1/invitations/accept', json={'code': code}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, [first, second])) == [200, 409]


def test_expired_invite_and_revoked_session_rejected(app, settings):
    from datetime import timedelta
    from apps.api.app.db import WebSession
    from apps.api.app.db.models import utc_now
    _, space, token = identity(app, settings, 81501, workspace=True)
    member, _, member_token = identity(app, settings, 81502)
    with session(app, settings, token) as client:
        invite = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).json()
        assert client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer', 'expires_in_days': 8}).status_code == 422
        assert client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    with app.state.database.session_factory() as db:
        db.get(WorkspaceInvitation, invite['invitation']['id']).expires_at = utc_now() - timedelta(seconds=1)
        db.commit()
    with session(app, settings, member_token) as client:
        assert client.post('/api/v1/invitations/accept', json={'code': invite['code']}).status_code == 409
        with app.state.database.session_factory() as db:
            db.scalar(select(WebSession).where(WebSession.user_id == member)).revoked_at = utc_now()
            db.commit()
        assert client.post('/api/v1/invitations/accept', json={'code': invite['code']}).status_code == 401


def test_revocation_and_claim_serialize_without_revoking_membership(app, settings):
    _, space, token = identity(app, settings, 81601, workspace=True)
    member, _, member_token = identity(app, settings, 81602)
    with session(app, settings, token) as client:
        invite = client.post(f'/api/v1/workspaces/{space}/invitations', json={'role': 'viewer'}).json()
    def operation(revoke):
        with session(app, settings, token if revoke else member_token) as client:
            if revoke:
                return client.post(f"/api/v1/workspaces/{space}/invitations/{invite['invitation']['id']}/revoke", json={'confirmed': True}).status_code
            return client.post('/api/v1/invitations/accept', json={'code': invite['code']}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(operation, [True, False])) == [200, 409]
    with app.state.database.session_factory() as db:
        saved = db.get(WorkspaceInvitation, invite['invitation']['id'])
        membership = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == space, WorkspaceMember.user_id == member))
        assert bool(saved.accepted_at) != bool(saved.revoked_at)
        assert (membership is not None) == bool(saved.accepted_at)


def test_invitation_migration_preserves_existing_rows(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect, text
    from apps.api.app.config import get_settings
    url = f"sqlite:///{tmp_path / 'invitations-migration.db'}"
    monkeypatch.setenv('DATABASE_URL', url)
    get_settings.cache_clear()
    config = Config('alembic.ini')
    engine = create_engine(url)
    try:
        command.upgrade(config, '20261016_0019')
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO telegram_users (id,telegram_id,first_name,is_platform_admin,created_at,updated_at) VALUES ('original',7,'Original',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        command.upgrade(config, 'head')
        assert 'workspace_invitations' in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT first_name,is_platform_admin FROM telegram_users WHERE id='original'")).one() == ('Original', 1)
        command.downgrade(config, '20261016_0019')
        assert 'workspace_invitations' not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_invitation_creation_request_is_idempotent_and_precisely_queryable(app, settings):
    from uuid import uuid4
    owner, space, token = identity(app, settings, 81701, workspace=True)
    _, _, super_token = identity(app, settings, 81702, platform=True)
    request_id = str(uuid4())
    payload = {'role': 'viewer', 'client_request_id': request_id, 'expires_in_days': 2}
    with session(app, settings, token) as client:
        first = client.post(f'/api/v1/workspaces/{space}/invitations', json=payload)
        assert first.status_code == 201
        record = first.json()['invitation']
        repeated = client.post(f'/api/v1/workspaces/{space}/invitations', json={**payload, 'expires_in_days': 7})
        assert repeated.status_code == 200
        assert repeated.json() == {'invitation': record, 'code': None}
        assert client.get(f'/api/v1/workspaces/{space}/invitations', params={'client_request_id': request_id}).json() == {'items': [record]}
        assert client.get(f'/api/v1/workspaces/{space}/invitations', params={'client_request_id': str(uuid4())}).json() == {'items': []}
        assert client.post(f'/api/v1/workspaces/{space}/invitations', json={**payload, 'role': 'operator'}).status_code == 409
        assert client.post(f"/api/v1/workspaces/{space}/invitations/{record['id']}/revoke", json={'confirmed': True}).status_code == 200
        revoked = client.post(f'/api/v1/workspaces/{space}/invitations', json=payload)
        assert revoked.status_code == 200 and revoked.json()['code'] is None
        assert revoked.json()['invitation']['status'] == 'revoked'
    with session(app, settings, super_token) as client:
        assert client.post(f'/api/v1/workspaces/{space}/invitations', json=payload).status_code == 409
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(WorkspaceInvitation)))) == 1
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.invitation.created')))) == 1


def test_concurrent_invitation_creation_with_same_request_makes_one_code(app, settings):
    from uuid import uuid4
    _, space, token = identity(app, settings, 81801, workspace=True)
    payload = {'role': 'viewer', 'client_request_id': str(uuid4())}
    def create(_):
        with session(app, settings, token) as client:
            response = client.post(f'/api/v1/workspaces/{space}/invitations', json=payload)
            return response.status_code, response.json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, range(2)))
    assert sorted(status for status, _ in results) == [200, 201]
    assert len({body['invitation']['id'] for _, body in results}) == 1
    assert sum(body['code'] is not None for _, body in results) == 1
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(WorkspaceInvitation)))) == 1
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.invitation.created')))) == 1

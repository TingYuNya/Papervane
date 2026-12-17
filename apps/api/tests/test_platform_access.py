from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import AuditLog, TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_workspace_resources import login

PATH = '/api/v1/admin/access'


@pytest.fixture
def access_setup(client, app, settings):
    actor = login(client, settings, 98001)['user']['id']
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, actor).is_platform_admin = True
        target = TelegramUser(telegram_id=98002, first_name='授权 %_ 用户', username='target')
        db.add(target)
        db.commit()
        target_id = target.id
    return actor, target_id


def change(client, target, **kwargs):
    return client.post(f'{PATH}/{target}/workspace', json={'name': '独立工作空间', 'confirmed': True}, **kwargs)


def test_access_provision_preserves_existing_roles_and_audits(access_setup, client, app):
    actor, target = access_setup
    with app.state.database.session_factory() as db:
        before = [(row.id, row.role) for row in db.scalars(select(WorkspaceMember))]
    response = change(client, target)
    assert response.status_code == 201, response.text
    assert response.headers['cache-control'] == 'no-store'
    assert response.json()['user']['account_role'] == 'admin'
    assert change(client, target).status_code == 409
    with app.state.database.session_factory() as db:
        assert all(db.get(WorkspaceMember, member_id).role == role for member_id, role in before)
        assert not db.get(TelegramUser, target).is_platform_admin
        entries = list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.provisioned')))
        assert len(entries) == 1
        assert entries[0].actor_user_id == actor and entries[0].target_id == target


def test_access_listing_pagination_literal_search_and_permissions(access_setup, client, app, settings):
    actor, target = access_setup
    first = client.get(PATH, params={'limit': 1})
    assert first.status_code == 200
    assert first.headers['cache-control'] == 'no-store'
    data = first.json()
    assert data['current_user_id'] == actor and data['owner_count'] == 1
    second = client.get(PATH, params={'limit': 1, 'cursor': data['next_cursor']}).json()
    assert {data['items'][0]['id'], second['items'][0]['id']} == {actor, target}
    assert second['next_cursor'] is None
    assert client.get(PATH, params={'query': '%_'}).json()['items'][0]['id'] == target
    assert client.get(PATH, params={'query': '98002'}).json()['items'][0]['telegram_id'] == '98002'
    assert client.get(PATH, params={'cursor': 'gone'}).status_code == 404
    assert client.get(PATH, params={'limit': 101}).status_code == 422
    assert not any(key in first.text for key in ['token', 'session', 'photo_url'])
    login(client, settings, 98002)
    assert client.get(PATH).status_code == 403
    assert change(client, actor).status_code == 403
    client.cookies.clear()
    assert client.get(PATH).status_code == 401
    assert change(client, target).status_code == 401


def test_access_rejects_invalid_payload_and_bad_origin(access_setup, client, app):
    actor, target = access_setup
    assert change(client, actor).status_code == 409
    assert change(client, 'missing').status_code == 404
    assert change(client, target, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    with TestClient(app, base_url='http://localhost', cookies=client.cookies) as no_origin:
        assert change(no_origin, target).status_code == 403
    for payload, status in [({'name': '测试', 'confirmed': False}, 400),
                            ({'name': '测试', 'confirmed': 'true'}, 422),
                            ({'name': '测试', 'confirmed': True, 'role': 'owner'}, 422),
                            ({'name': '   ', 'confirmed': True}, 422)]:
        assert client.post(f'{PATH}/{target}/workspace', json=payload).status_code == status
    with app.state.database.session_factory() as db:
        assert not db.get(TelegramUser, target).is_platform_admin
        assert not list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.provisioned')))


@pytest.mark.parametrize('mutation,status', [('revoke_actor', 403), ('revoke_session', 401), ('change_target', 409), ('delete_target', 404)])
def test_access_authentication_and_target_are_read_after_lock(access_setup, client, app, monkeypatch, mutation, status):
    actor, target = access_setup
    from apps.api.app.api import platform_access
    original = platform_access.lock_database
    def before_lock(db):
        with app.state.database.session_factory() as other:
            if mutation == 'revoke_actor':
                other.get(TelegramUser, actor).is_platform_admin = False
            elif mutation == 'revoke_session':
                from apps.api.app.db.models import utc_now
                for session in other.scalars(select(WebSession).where(WebSession.user_id == actor)):
                    session.revoked_at = utc_now()
            elif mutation == 'change_target':
                workspace = Workspace(name='已开通', personal_owner_user_id=target)
                other.add(workspace)
                other.flush()
                other.add(WorkspaceMember(workspace_id=workspace.id, user_id=target, role=WorkspaceRole.owner))
            else:
                other.delete(other.get(TelegramUser, target))
            other.commit()
        original(db)
    monkeypatch.setattr(platform_access, 'lock_database', before_lock)
    assert change(client, target).status_code == status
    with app.state.database.session_factory() as db:
        assert not list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.provisioned')))


def test_concurrent_provision_only_applies_once(access_setup, client, app):
    _, target = access_setup
    barrier = Barrier(2)
    def grant():
        with TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost:5173'}, cookies=client.cookies) as other:
            barrier.wait(timeout=5)
            return change(other, target).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: grant(), range(2)))
    assert sorted(results) == [201, 409]
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.action == 'workspace.provisioned')))) == 1


def test_platform_owner_cannot_delete(access_setup, client, app):
    actor, target = access_setup
    preview = client.post('/api/v1/privacy/prepare').json()
    assert preview['blockers']
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, target).is_platform_admin = True
        db.commit()
    preview = client.post('/api/v1/privacy/prepare').json()
    assert preview['blockers']
    result = client.request('DELETE', '/api/v1/privacy', json={'token': preview['token'], 'confirmation': '删除我的数据'})
    assert result.status_code == 409
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, actor).is_platform_admin


def test_old_global_grants_and_revocations_are_retired(access_setup, client, app):
    actor, target = access_setup
    for user_id, flag in [(actor, False), (target, True)]:
        assert client.patch(f'{PATH}/{user_id}', json={'is_platform_admin': flag,
            'expected_is_platform_admin': not flag, 'confirmed': True}).status_code == 410
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, actor).is_platform_admin
        assert not db.get(TelegramUser, target).is_platform_admin


@pytest.fixture
def scoped_access(access_setup, client):
    actor, target = access_setup
    result = change(client, target).json()
    space = result['workspace']['id']
    member_id = result['user']['workspaces'][0]['member_id']
    return actor, target, space, member_id


def access_mutation(client, target, space, member_id, *, role='viewer', expected='owner', revoke=False, **kwargs):
    path = f'{PATH}/{target}/workspaces/{space}'
    payload = dict(expected_role=expected, expected_member_id=member_id)
    if revoke:
        return client.post(path + '/revoke', json={**payload, 'confirmed': True}, **kwargs)
    return client.patch(path, json={**payload, 'role': role}, **kwargs)


@pytest.mark.parametrize('revoke', [False, True])
def test_owner_access_removal_preserves_space_data_and_privacy_scope(scoped_access, client, app, revoke):
    from apps.api.app.db import WorkspaceXCredential, TelegramChannel, XSource, XPost, DeliveryTask, DeliveryTaskStatus
    from apps.api.app.db.models import utc_now
    from apps.api.app.privacy import scope
    actor, target, space, member_id = scoped_access
    with app.state.database.session_factory() as db:
        extra = TelegramUser(telegram_id=98003, first_name='其他成员')
        db.add(extra); db.flush()
        other_member = WorkspaceMember(workspace_id=space, user_id=extra.id, role=WorkspaceRole.viewer)
        credential = WorkspaceXCredential(workspace_id=space, encrypted_token='unchanged-synthetic-ciphertext', token_fingerprint='synthetic-fingerprint')
        channel = TelegramChannel(workspace_id=space, telegram_chat_id=-10098001, title='历史频道')
        source = XSource(username='historical', display_name='历史来源')
        db.add_all([other_member, credential, channel, source]); db.flush()
        post = XPost(x_post_id='98001', x_source_id=source.id, author_x_user_id='98001', text='历史正文', x_created_at=utc_now())
        db.add(post); db.flush()
        delivery = DeliveryTask(workspace_id=space, channel_id=channel.id, post_id=post.id, status=DeliveryTaskStatus.uncertain)
        db.add(delivery); db.commit()
        other_id, channel_id, post_id, delivery_id = other_member.id, channel.id, post.id, delivery.id
    result = access_mutation(client, target, space, member_id, revoke=revoke)
    assert result.status_code == 200, result.text
    assert result.headers['cache-control'] == 'no-store'
    assert result.json()['user']['workspaces'] == ([] if revoke else [dict(id=space, name='独立工作空间', role='viewer', member_id=member_id)])
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, space).personal_owner_user_id is None
        assert space not in scope(db, target)[0]
        assert db.get(WorkspaceMember, other_id).role == WorkspaceRole.viewer
        assert db.get(WorkspaceXCredential, space).encrypted_token == 'unchanged-synthetic-ciphertext'
        assert db.get(TelegramChannel, channel_id).title == '历史频道'
        assert db.get(XPost, post_id).text == '历史正文'
        assert db.get(DeliveryTask, delivery_id).status == DeliveryTaskStatus.uncertain
        assert db.get(WorkspaceMember, member_id) is None if revoke else db.get(WorkspaceMember, member_id).role == WorkspaceRole.viewer
        logs = list(db.scalars(select(AuditLog).where(AuditLog.action.like('workspace.access.%'))))
        assert len(logs) == 1 and logs[0].actor_user_id == actor and logs[0].target_id == member_id
    assert client.get(f'/api/v1/workspaces/{space}').status_code == 200


@pytest.mark.parametrize('revoke', [False, True])
def test_access_mutation_origin_strict_payload_and_owner_protection(scoped_access, client, app, revoke):
    actor, target, space, member_id = scoped_access
    assert access_mutation(client, target, space, member_id, revoke=revoke,
                           headers={'Origin': 'https://evil.invalid'}).status_code == 403
    with TestClient(app, base_url='http://localhost', cookies=client.cookies) as no_origin:
        assert access_mutation(no_origin, target, space, member_id, revoke=revoke).status_code == 403
    path = f'{PATH}/{target}/workspaces/{space}' + ('/revoke' if revoke else '')
    method = client.post if revoke else client.patch
    payload = dict(expected_role='owner', expected_member_id=member_id, **({'confirmed': True} if revoke else {'role': 'admin'}))
    assert method(path, json={**payload, 'extra': True}).status_code == 422
    assert method(path, json={key: value for key, value in payload.items() if key != 'expected_member_id'}).status_code == 422
    assert method(path, json={**payload, 'expected_member_id': 123}).status_code == 422
    if revoke:
        assert method(path, json={**payload, 'confirmed': 'true'}).status_code == 422
        assert method(path, json={**payload, 'confirmed': False}).status_code == 400
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, target).is_platform_admin = True; db.commit()
    assert access_mutation(client, target, space, member_id, revoke=revoke).status_code == 409


@pytest.mark.parametrize('revoke', [False, True])
def test_only_platform_owner_can_change_access_and_other_sessions_survive(scoped_access, client, app, settings, revoke):
    actor, target, space, member_id = scoped_access
    with TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost:5173'}) as target_client:
        login(target_client, settings, 98002)
        with app.state.database.session_factory() as db:
            other_space = Workspace(name='另一空间')
            db.add(other_space); db.flush()
            db.add(WorkspaceMember(workspace_id=other_space.id, user_id=target, role=WorkspaceRole.admin)); db.commit()
            other_id = other_space.id
        assert access_mutation(target_client, target, space, member_id, revoke=revoke).status_code == 403
        assert access_mutation(target_client, actor, other_id, member_id, revoke=revoke).status_code == 403
        assert access_mutation(client, target, space, member_id, revoke=revoke).status_code == 200
        assert target_client.get('/api/v1/auth/me').status_code == 200
        assert target_client.get(f'/api/v1/workspaces/{other_id}').status_code == 200
        result = target_client.get(f'/api/v1/workspaces/{space}')
        assert result.status_code == (404 if revoke else 200)
        assert target_client.put(f'/api/v1/workspaces/{space}/x-credential', json={'bearer_token': 'synthetic'}).status_code == (404 if revoke else 403)


def test_access_stale_role_member_aba_and_owner_promotion(scoped_access, client, app):
    _, target, space, member_id = scoped_access
    assert access_mutation(client, target, space, member_id, expected='viewer').status_code == 409
    assert access_mutation(client, target, 'missing', member_id).status_code == 404
    assert access_mutation(client, 'missing', space, member_id).status_code == 404
    with app.state.database.session_factory() as db:
        db.delete(db.get(WorkspaceMember, member_id)); db.flush()
        member = WorkspaceMember(workspace_id=space, user_id=target, role=WorkspaceRole.owner)
        db.add(member); db.commit(); fresh_id = member.id
    assert access_mutation(client, target, space, member_id).status_code == 409
    assert access_mutation(client, target, space, member_id, revoke=True).status_code == 409
    assert access_mutation(client, target, space, fresh_id).status_code == 200
    with app.state.database.session_factory() as db:
        extra = TelegramUser(telegram_id=98004, first_name='新所有者'); db.add(extra); db.flush()
        other = WorkspaceMember(workspace_id=space, user_id=extra.id, role=WorkspaceRole.owner)
        db.add(other); db.commit(); other_id = other.id
    assert access_mutation(client, target, space, fresh_id, expected='viewer', role='owner').status_code == 409
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceMember, other_id).role == WorkspaceRole.owner
        db.delete(db.get(WorkspaceMember, other_id)); db.commit()
    assert access_mutation(client, target, space, fresh_id, expected='viewer', role='owner').status_code == 200
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, space).personal_owner_user_id is None
        assert db.get(WorkspaceMember, fresh_id).role == WorkspaceRole.owner


@pytest.mark.parametrize('revoke', [False, True])
def test_manager_loss_permanently_revokes_pending_invites_and_connect_requests(scoped_access, client, app, settings, revoke):
    from datetime import timedelta
    from apps.api.app.db import WorkspaceInvitation, ChannelBindingRequest
    from apps.api.app.db.models import utc_now
    from apps.api.app.auth.session import normalized_utc
    _, target, space, member_id = scoped_access
    with TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost:5173'}) as target_client:
        login(target_client, settings, 98002)
        path = f'/api/v1/workspaces/{space}/invitations'
        invitation = target_client.post(path, json={'role': 'viewer'}).json()
        consumed = target_client.post(path, json={'role': 'viewer'}).json()
        with app.state.database.session_factory() as db:
            db.get(WorkspaceInvitation, consumed['invitation']['id']).accepted_at = utc_now()
            db.add(ChannelBindingRequest(request_id=98001, workspace_id=space, requested_by_user_id=target,
                                         expires_at=utc_now() + timedelta(minutes=5)))
            db.commit()
        assert access_mutation(client, target, space, member_id, revoke=revoke).status_code == 200
        with app.state.database.session_factory() as db:
            pending = db.get(WorkspaceInvitation, invitation['invitation']['id'])
            used = db.get(WorkspaceInvitation, consumed['invitation']['id'])
            assert pending.revoked_at is not None
            assert used.accepted_at is not None and used.revoked_at is None
            binding = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == 98001))
            assert binding.completed_at is None and normalized_utc(binding.expires_at) <= utc_now()
            if revoke:
                member = WorkspaceMember(workspace_id=space, user_id=target, role=WorkspaceRole.viewer)
                db.add(member); db.commit(); member_id = member.id
        assert access_mutation(client, target, space, member_id, expected='viewer', role='admin').status_code == 200
        assert client.post('/api/v1/invitations/accept', json={'code': invitation['code']}).status_code == 409
        assert client.post('/api/v1/invitations/accept', json={'code': consumed['code']}).status_code == 409
        statuses = {row['id']: row['status'] for row in target_client.get(path).json()['items']}
        assert statuses[invitation['invitation']['id']] == 'revoked'
        assert statuses[consumed['invitation']['id']] == 'accepted'


@pytest.mark.parametrize('mutation,status', [('revoke_actor', 403), ('revoke_session', 401), ('change_member', 409), ('delete_target', 404)])
def test_workspace_access_rechecks_after_lock(scoped_access, client, app, monkeypatch, mutation, status):
    from apps.api.app.api import platform_access
    from apps.api.app.db.models import utc_now
    actor, target, space, member_id = scoped_access
    original = platform_access.lock_database
    def before_lock(db):
        with app.state.database.session_factory() as other:
            if mutation == 'revoke_actor':
                other.get(TelegramUser, actor).is_platform_admin = False
            elif mutation == 'revoke_session':
                for session in other.scalars(select(WebSession).where(WebSession.user_id == actor)):
                    session.revoked_at = utc_now()
            elif mutation == 'change_member':
                other.get(WorkspaceMember, member_id).role = WorkspaceRole.admin
            else:
                other.delete(other.get(TelegramUser, target))
            other.commit()
        original(db)
    monkeypatch.setattr(platform_access, 'lock_database', before_lock)
    assert access_mutation(client, target, space, member_id).status_code == status
    with app.state.database.session_factory() as db:
        assert not list(db.scalars(select(AuditLog).where(AuditLog.action.like('workspace.access.%'))))


def test_access_and_invitation_changes_rollback_together(scoped_access, client, app, monkeypatch):
    from datetime import timedelta
    from sqlalchemy.exc import SQLAlchemyError
    from apps.api.app.api import platform_access
    from apps.api.app.db import WorkspaceInvitation, ChannelBindingRequest
    from apps.api.app.db.models import utc_now
    _, target, space, member_id = scoped_access
    with app.state.database.session_factory() as db:
        invitation = WorkspaceInvitation(workspace_id=space, role='viewer', token_hash='synthetic-rollback',
                                         created_by_user_id=target, expires_at=utc_now() + timedelta(days=1))
        binding = ChannelBindingRequest(request_id=98005, workspace_id=space, requested_by_user_id=target,
                                        expires_at=utc_now() + timedelta(minutes=5))
        db.add_all([invitation, binding]); db.commit()
        invitation_id, binding_id, expires = invitation.id, binding.id, binding.expires_at
    def fail_response(db, user):
        raise SQLAlchemyError('synthetic response read failure')
    monkeypatch.setattr(platform_access, 'user_item', fail_response)
    assert access_mutation(client, target, space, member_id, revoke=True).status_code == 409
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceMember, member_id).role == WorkspaceRole.owner
        assert db.get(Workspace, space).personal_owner_user_id == target
        assert db.get(WorkspaceInvitation, invitation_id).revoked_at is None
        from apps.api.app.auth.session import normalized_utc
        assert normalized_utc(db.get(ChannelBindingRequest, binding_id).expires_at) == normalized_utc(expires)
        assert not list(db.scalars(select(AuditLog).where(AuditLog.action.like('workspace.access.%'))))


def test_concurrent_role_change_and_revoke_only_one_applies(scoped_access, client, app):
    _, target, space, member_id = scoped_access
    barrier = Barrier(2)
    def mutate(revoke):
        with TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost:5173'}, cookies=client.cookies) as other:
            barrier.wait(timeout=5)
            return access_mutation(other, target, space, member_id, revoke=revoke).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(mutate, [False, True]))
    assert sorted(results) == [200, 409]
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.action.like('workspace.access.%'))))) == 1


def test_unchanged_role_does_not_create_audit_or_clear_personal_owner(scoped_access, client, app):
    _, target, space, member_id = scoped_access
    assert access_mutation(client, target, space, member_id, role='owner').status_code == 200
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, space).personal_owner_user_id == target
        assert not list(db.scalars(select(AuditLog).where(AuditLog.action.like('workspace.access.%'))))

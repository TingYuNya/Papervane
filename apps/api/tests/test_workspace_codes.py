from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.api.app.db import (AuditLog, TelegramUser, Workspace, WorkspaceCodeRedemption,
                            WorkspaceCreationCode, WorkspaceMember, WorkspaceRole, WorkspaceXCredential)
from apps.api.app.db.models import utc_now
from apps.api.app.privacy import erase, lock_database, prepare
from apps.api.tests.test_workspace_invitations import identity, session


ROOT = '/api/v1/admin/workspace-codes'
REDEEM = '/api/v1/workspace-codes/redeem'


def create(app, settings, token, **options):
    with session(app, settings, token) as client:
        response = client.post(ROOT, json={'client_request_id': str(uuid4()), 'max_uses': 2, **options})
        assert response.status_code == 201, response.text
        return response.json()


def test_code_creates_separate_owner_workspaces_without_credentials(app, settings):
    _, _, owner = identity(app, settings, 91001, platform=True)
    first_id, _, first = identity(app, settings, 91002)
    second_id, _, second = identity(app, settings, 91003)
    third_id, _, third = identity(app, settings, 91004)
    code = create(app, settings, owner, label=' 新同事 ')
    spaces = []
    for token, name in [(first, '甲空间'), (second, '乙空间')]:
        with session(app, settings, token) as client:
            result = client.post(REDEEM, json={'code': code['code'], 'name': ' '+name+' '})
            assert result.status_code == 200, result.text
            body = result.json()
            assert body['user']['account_role'] == 'admin'
            assert not body['user']['is_platform_admin']
            assert body['current_workspace']['name'] == name
            assert body['current_workspace']['role'] == 'owner'
            spaces.append(body['current_workspace']['id'])
            assert len(body['workspaces']) == 1
    assert len(set(spaces)) == 2
    with session(app, settings, third) as client:
        assert client.post(REDEEM, json={'code': code['code'], 'name': '超额'}).status_code == 409
    with session(app, settings, owner) as client:
        listing = client.get(ROOT)
        assert listing.json()['items'][0]['status'] == 'exhausted'
        assert listing.json()['items'][0]['remaining_uses'] == 0
        assert code['code'] not in listing.text
    with app.state.database.session_factory() as db:
        saved = db.get(WorkspaceCreationCode, code['code_record']['id'])
        assert saved.label == '新同事' and saved.used_count == 2
        assert saved.token_hash != code['code']
        assert db.scalar(select(func.count()).select_from(WorkspaceXCredential)) == 0
        assert db.scalar(select(func.count()).select_from(WorkspaceMember).where(WorkspaceMember.user_id == third_id)) == 0
        assert {db.get(Workspace, key).personal_owner_user_id for key in spaces} == {first_id, second_id}


def test_code_creation_idempotence_and_payload_conflict(app, settings):
    _, _, owner = identity(app, settings, 91101, platform=True)
    _, _, other_owner = identity(app, settings, 91102, platform=True)
    request_id = str(uuid4())
    payload = {'max_uses': 3, 'label': '团队', 'expires_in_days': 10, 'client_request_id': request_id}
    def submit(_):
        with session(app, settings, owner) as client:
            result = client.post(ROOT, json=payload)
            return result.status_code, result.json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert sorted(status for status, _ in results) == [200, 201]
    assert sum(body['code'] is not None for _, body in results) == 1
    records = [body['code_record'] for _, body in results]
    assert records[0] == records[1]
    with session(app, settings, owner) as client:
        assert client.get(ROOT, params={'client_request_id': request_id}).json() == {'items': [records[0]]}
        for field, value in [('max_uses', 4), ('label', '另一团队'), ('expires_in_days', 11)]:
            assert client.post(ROOT, json={**payload, field: value}).status_code == 409
    with session(app, settings, other_owner) as client:
        assert client.post(ROOT, json=payload).status_code == 409
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WorkspaceCreationCode)) == 1
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'workspace.code.created')) == 1


@pytest.mark.parametrize('field,value', [('max_uses', 0), ('max_uses', 1001), ('max_uses', True),
    ('max_uses', '2'), ('max_uses', 2.5), ('expires_in_days', 0), ('expires_in_days', 31),
    ('expires_in_days', True), ('expires_in_days', '7'), ('label', 'x'*81)])
def test_code_creation_validation(app, settings, field, value):
    _, _, owner = identity(app, settings, 91201, platform=True)
    with session(app, settings, owner) as client:
        assert client.post(ROOT, json={'max_uses': 2, 'client_request_id': str(uuid4()), field: value}).status_code == 422


def test_code_auth_origin_and_existing_owner(app, settings):
    _, _, owner = identity(app, settings, 91301, platform=True)
    _, _, member = identity(app, settings, 91302, workspace=True)
    code = create(app, settings, owner)
    with session(app, settings, member) as client:
        assert client.get(ROOT).status_code == 403
        assert client.post(ROOT, json={'max_uses': 1, 'client_request_id': str(uuid4())}).status_code == 403
        assert client.post(ROOT+'/'+code['code_record']['id']+'/revoke', json={'confirmed': True}).status_code == 403
        assert client.post(REDEEM, json={'code': code['code'], 'name': '重复'}).status_code == 409
        assert client.post(REDEEM, json={'code': code['code'], 'name': '有效'}, headers={'Origin': 'https://evil.invalid'}).status_code == 403
        for name in ['', '   ', 'x'*121]:
            assert client.post(REDEEM, json={'code': code['code'], 'name': name}).status_code == 422
    with session(app, settings, 'missing') as client:
        assert client.post(REDEEM, json={'code': code['code'], 'name': '未登录'}).status_code == 401
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceCreationCode, code['code_record']['id']).used_count == 0


@pytest.mark.parametrize('state', ['revoked', 'expired', 'invalid'])
def test_unavailable_code_cannot_create_workspace(app, settings, state):
    owner_id, _, owner = identity(app, settings, 91401, platform=True)
    user_id, _, token = identity(app, settings, 91402)
    code = create(app, settings, owner)
    with app.state.database.session_factory() as db:
        row = db.get(WorkspaceCreationCode, code['code_record']['id'])
        if state == 'revoked':
            row.revoked_at = utc_now()
        elif state == 'expired':
            row.expires_at = utc_now()-timedelta(seconds=1)
        else:
            db.get(TelegramUser, owner_id).is_platform_admin = False
        db.commit()
    with session(app, settings, token) as client:
        assert client.post(REDEEM, json={'code': code['code'], 'name': '拒绝'}).status_code == 409
        assert client.post(REDEEM, json={'code': 'invalid-code-that-is-long-enough', 'name': '拒绝'}).status_code == 404
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == user_id)) is None
        assert db.get(WorkspaceCreationCode, code['code_record']['id']).used_count == 0


def test_redemption_retry_does_not_consume_or_restore_access(app, settings):
    _, _, owner = identity(app, settings, 91501, platform=True)
    user_id, _, token = identity(app, settings, 91502)
    code = create(app, settings, owner, max_uses=1)
    with session(app, settings, token) as client:
        first = client.post(REDEEM, json={'code': code['code'], 'name': '原名'}).json()
        again = client.post(REDEEM, json={'code': code['code'], 'name': '不能重命名'})
        assert again.json() == first
    with session(app, settings, owner) as client:
        revoke_url = ROOT+'/'+code['code_record']['id']+'/revoke'
        assert client.post(revoke_url, json={'confirmed': False}).status_code == 400
        assert client.post(revoke_url, json={'confirmed': True}).json()['code_record']['status'] == 'revoked'
        assert client.post(revoke_url, json={'confirmed': True}).status_code == 200
    with app.state.database.session_factory() as db:
        membership = db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == user_id))
        membership.role = WorkspaceRole.viewer
        db.commit()
    with session(app, settings, token) as client:
        repeated = client.post(REDEEM, json={'code': code['code'], 'name': '重试'})
        assert repeated.status_code == 200 and repeated.json()['current_workspace']['role'] == 'viewer'
    with app.state.database.session_factory() as db:
        db.delete(db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == user_id)))
        db.commit()
    with session(app, settings, token) as client:
        assert client.post(REDEEM, json={'code': code['code'], 'name': '不可复权'}).status_code == 409
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceCreationCode, code['code_record']['id']).used_count == 1
        assert db.scalar(select(func.count()).select_from(WorkspaceCodeRedemption)) == 1
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'workspace.code.redeemed')) == 1
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'workspace.code.revoked')) == 1


@pytest.mark.parametrize('same_user,same_code', [(False, True), (True, False), (True, True)])
def test_concurrent_redemption_never_duplicates_or_exceeds_capacity(app, settings, same_user, same_code):
    _, _, owner = identity(app, settings, 91601, platform=True)
    _, _, first = identity(app, settings, 91602)
    _, _, second = identity(app, settings, 91603)
    one = create(app, settings, owner, max_uses=1)
    two = one if same_code else create(app, settings, owner, max_uses=1)
    def redeem(args):
        token, code = args
        with session(app, settings, token) as client:
            return client.post(REDEEM, json={'code': code, 'name': '并发'}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(redeem, [(first, one['code']), (first if same_user else second, two['code'])]))
    assert sorted(results) == ([200, 200] if same_user and same_code else [200, 409])
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Workspace)) == 1
        assert db.scalar(select(func.sum(WorkspaceCreationCode.used_count))) == 1
        assert db.scalar(select(func.count()).select_from(WorkspaceCodeRedemption)) == 1


def test_revoke_race_preserves_successful_workspace(app, settings):
    _, _, owner = identity(app, settings, 91701, platform=True)
    user_id, _, token = identity(app, settings, 91702)
    code = create(app, settings, owner)
    def action(revoke):
        with session(app, settings, owner if revoke else token) as client:
            return (client.post(ROOT+'/'+code['code_record']['id']+'/revoke', json={'confirmed': True}) if revoke else
                client.post(REDEEM, json={'code': code['code'], 'name': '竞争'})).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(action, [True, False]))
    assert results[0] == 200 and results[1] in (200, 409)
    with app.state.database.session_factory() as db:
        row = db.get(WorkspaceCreationCode, code['code_record']['id'])
        assert row.revoked_at is not None
        assert row.used_count == (1 if results[1] == 200 else 0)
        assert (db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == user_id)) is not None) == (results[1] == 200)


def test_account_erasure_keeps_consumed_count_without_identity(app, settings):
    _, _, owner = identity(app, settings, 91801, platform=True)
    user_id, _, token = identity(app, settings, 91802)
    code = create(app, settings, owner, max_uses=1)
    with session(app, settings, token) as client:
        response = client.post(REDEEM, json={'code': code['code'], 'name': '待注销'})
        assert response.status_code == 200
    with app.state.database.session_factory() as db:
        lock_database(db)
        user = db.get(TelegramUser, user_id)
        prepared = prepare(db, user)
        erase(db, user, prepared['token'], '删除我的数据')
        db.commit()
    with app.state.database.session_factory() as db:
        redemption = db.scalar(select(WorkspaceCodeRedemption))
        assert redemption.user_id is None and redemption.workspace_id is None
        assert db.get(WorkspaceCreationCode, code['code_record']['id']).used_count == 1
        assert db.get(TelegramUser, user_id) is None
        assert db.scalar(select(func.count()).select_from(Workspace)) == 0
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'workspace.code.redeemed')) == 0


def test_creation_code_migration_preserves_existing_values(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect, text
    from apps.api.app.config import get_settings
    url = f"sqlite:///{tmp_path / 'codes.db'}"
    monkeypatch.setenv('DATABASE_URL', url)
    get_settings.cache_clear()
    config = Config('alembic.ini')
    engine = create_engine(url)
    try:
        command.upgrade(config, '20261017_0020')
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO telegram_users (id,telegram_id,first_name,is_platform_admin,created_at,updated_at) VALUES ('original',7,'Original',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
            before = connection.execute(text('SELECT * FROM telegram_users')).all()
        command.upgrade(config, 'head')
        assert {'workspace_creation_codes', 'workspace_code_redemptions'} <= set(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text('SELECT * FROM telegram_users')).all() == before
        command.downgrade(config, '20261017_0020')
        assert 'workspace_creation_codes' not in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.execute(text('SELECT * FROM telegram_users')).all() == before
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_failed_redemption_rolls_back_workspace_and_quota(app, settings, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    from apps.api.app.api import workspace_codes
    _, _, owner = identity(app, settings, 91901, platform=True)
    _, _, token = identity(app, settings, 91902)
    code = create(app, settings, owner)
    def fail(*args, **kwargs):
        raise SQLAlchemyError('synthetic audit failure')
    monkeypatch.setattr(workspace_codes, 'add_audit_log', fail)
    with session(app, settings, token) as client:
        assert client.post(REDEEM, json={'code': code['code'], 'name': '回滚'}).status_code == 409
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Workspace)) == 0
        assert db.scalar(select(func.count()).select_from(WorkspaceMember)) == 0
        assert db.scalar(select(func.count()).select_from(WorkspaceCodeRedemption)) == 0
        assert db.get(WorkspaceCreationCode, code['code_record']['id']).used_count == 0


def test_existing_member_keeps_access_and_other_space_credentials(app, settings):
    _, _, owner = identity(app, settings, 92001, platform=True)
    _, existing_space, _ = identity(app, settings, 92002, workspace=True)
    user_id, _, token = identity(app, settings, 92003)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceMember(workspace_id=existing_space, user_id=user_id, role=WorkspaceRole.viewer))
        db.add(WorkspaceXCredential(workspace_id=existing_space, encrypted_token='synthetic-unchanged', token_fingerprint='f'*64))
        db.commit()
    code = create(app, settings, owner)
    with session(app, settings, token) as client:
        result = client.post(REDEEM, json={'code': code['code'], 'name': '个人空间'})
        assert result.status_code == 200
        body = result.json()
        assert body['current_workspace']['id'] != existing_space
        assert {space['role'] for space in body['workspaces']} == {'owner', 'viewer'}
    with app.state.database.session_factory() as db:
        credential = db.get(WorkspaceXCredential, existing_space)
        assert credential.encrypted_token == 'synthetic-unchanged' and credential.token_fingerprint == 'f'*64
        assert db.get(WorkspaceXCredential, body['current_workspace']['id']) is None
        assert db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == existing_space,
            WorkspaceMember.user_id == user_id)).role == WorkspaceRole.viewer

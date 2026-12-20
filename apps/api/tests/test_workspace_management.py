from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import AuditLog, DeliveryTask, DeliveryTaskStatus, TelegramUser, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_workspace_resources import login
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope, FakeQueue, FakePostApi
from apps.api.tests.test_delivery_worker import FakeDeliveryApi, build_worker
from apps.collector.service import CollectorService
from apps.delivery_queue import DeliveryQueueMessage


def test_management_settings_and_validation(client, app, settings):
    session = login(client, settings, 81001)
    wid = session['current_workspace']['id']
    base = f'/api/v1/workspaces/{wid}'
    assert client.get(base + '/settings').json()['timezone'] == 'Asia/Shanghai'
    assert client.patch(base + '/settings', json={'name': '  新空间  ', 'timezone': 'UTC'}).json() == {'name': '新空间', 'timezone': 'UTC'}
    assert client.get('/api/v1/auth/me').json()['current_workspace']['timezone'] == 'UTC'
    for payload in ({}, {'name': '   '}, {'name': None}, {'timezone': None}, {'timezone': 'invalid'}, {'unexpected': True}):
        assert client.patch(base + '/settings', json=payload).status_code == 422
    assert client.patch(base + '/template', json={'layout': 'text_first'}).json() == {'layout': 'text_first'}
    assert client.patch(base + '/template', json={'layout': '{{author}}'}).status_code == 422
    assert client.patch(base + '/template', json={'layout': 'auto'}, headers={'Origin': 'https://evil.example'}).status_code == 403
    with app.state.database.session_factory() as db:
        assert len(db.scalars(select(AuditLog).where(AuditLog.action.like('workspace.%'))).all()) == 2


def test_member_lifecycle_permissions_and_isolation(client, app, settings):
    owner = login(client, settings, 81002)
    wid = owner['current_workspace']['id']
    base = f'/api/v1/workspaces/{wid}'
    with TestClient(app, headers={'Origin': 'http://localhost:5173'}) as other:
        newcomer = login(other, settings, 81003)
        other_wid = newcomer['current_workspace']['id']
        assert other.get(base + '/members').status_code == 404
        assert client.post(base + '/members', json={'telegram_id': 99999, 'role': 'viewer'}).status_code == 410
        assert client.post(base + '/members', json={'telegram_id': 81003, 'role': 'owner'}).status_code == 422
        invite = client.post(base + '/invitations', json={'role': 'viewer'}).json()
        assert other.post('/api/v1/invitations/accept', json={'code': invite['code']}).status_code == 200
        member_id = next(item['id'] for item in client.get(base + '/members').json() if item['telegram_id'] == 81003)
        assert client.patch(base + f'/members/{member_id}', json={'role': 'admin', 'expected_role': 'viewer'}).status_code == 200
        assert client.post(base + '/members', json={'telegram_id': 81003, 'role': 'viewer'}).status_code == 410
        assert other.get(base + '/members').status_code == 200
        assert other.patch(base + '/template', json={'layout': 'text_first'}).status_code == 200
        assert other.patch(base + '/settings', json={'name': 'Unauthorized'}).status_code == 403
        assert other.patch(base + f'/members/{member_id}', json={'role': 'viewer', 'expected_role': 'admin'}).status_code == 403
        assert client.patch(base + f'/members/{member_id}', json={'role': 'viewer', 'expected_role': 'admin'}).status_code == 200
        assert other.patch(base + '/template', json={'layout': 'auto'}).status_code == 403
        owner_id = next(item['id'] for item in client.get(base + '/members').json() if item['role'] == 'owner')
        assert client.delete(base + f'/members/{owner_id}').status_code == 409
        assert client.patch(base + f'/members/{owner_id}', json={'role': 'viewer', 'expected_role': 'admin'}).status_code == 409
        assert client.delete(f'/api/v1/workspaces/{other_wid}/members/{member_id}').status_code == 404
        assert client.delete(base + f'/members/{member_id}').status_code == 204
        assert other.get(base + '/settings').status_code == 404


def test_platform_overview_requires_independent_permission(client, app, settings):
    session = login(client, settings, 81004)
    assert client.get('/api/v1/admin/overview').status_code == 403
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, session['user']['id']).is_platform_admin = True
        db.commit()
    data = client.get('/api/v1/admin/overview').json()
    assert data['counts'] == {'users': 1, 'workspaces': 1, 'channels': 0, 'subscriptions': 0, 'x_sources': 0}
    assert data['deliveries']['queued'] == 0
    assert data['oldest_queued_at'] is None
    assert data['telemetry']['stream'] == 'not_instrumented'


def test_template_snapshot_drives_worker_without_changing_queued_tasks(client, app, settings):
    wid, _, source, _ = activate_pipeline(client, app, settings, telegram_id=81005)
    base = f'/api/v1/workspaces/{wid}'
    assert client.patch(base + '/template', json={'layout': 'text_first'}).status_code == 200
    collector = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())
    assert collector.process_envelope(envelope(source['id'], post_id='81005'))
    assert client.patch(base + '/template', json={'layout': 'auto'}).status_code == 200
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        assert task.template_layout == 'text_first'
        message = DeliveryQueueMessage(message_id=task.redis_message_id, task_id=task.id)
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    assert [method for method, _ in api.calls] == ['sendMessage', 'sendMediaGroup']
    assert api.calls[0][1]['text'] == 'post 81005\n\n— OpenAI · X / openai\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖'
    assert 'reply_markup' not in api.calls[0][1]
    assert api.calls[0][1]['entities'][1]['url'] == 'https://x.com/openai/status/81005'
    assert all('caption' not in media for media in api.calls[1][1]['media'])


def test_all_management_writes_require_origin_and_operator_cannot_manage(client, app, settings):
    session = login(client, settings, 81006)
    wid = session['current_workspace']['id']
    base = f'/api/v1/workspaces/{wid}'
    owner_member = client.get(base + '/members').json()[0]['id']
    requests = [
        ('PATCH', '/settings', {'name': 'changed'}),
        ('PATCH', '/template', {'layout': 'auto'}),
        ('POST', '/members', {'telegram_id': 81007, 'role': 'viewer'}),
        ('PATCH', f'/members/{owner_member}', {'role': 'viewer', 'expected_role': 'admin'}),
        ('DELETE', f'/members/{owner_member}', None),
    ]
    for method, path, payload in requests:
        assert client.request(method, base + path, json=payload, headers={'Origin': 'https://evil.example'}).status_code == 403
    with app.state.database.session_factory() as db:
        db.get(WorkspaceMember, owner_member).role = WorkspaceRole.operator
        db.commit()
    for method, path, payload in requests:
        assert client.request(method, base + path, json=payload).status_code == 403
    assert client.get(base + '/template').status_code == 200
    assert client.get(base + '/settings').status_code == 200


def test_platform_counts_errors_and_safe_error_codes(client, app, settings):
    wid, _, source, _ = activate_pipeline(client, app, settings, telegram_id=81008)
    collector = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())
    collector.process_envelope(envelope(source['id'], post_id='81008'))
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 81008))
        user.is_platform_admin = True
        task = db.scalar(select(DeliveryTask))
        task.status = DeliveryTaskStatus.failed
        task.last_error_code = 'untrusted_secret_payload'
        db.commit()
    response = client.get('/api/v1/admin/overview')
    assert response.status_code == 200
    data = response.json()
    assert data['counts']['subscriptions'] == 1
    assert data['deliveries']['failed'] == 1
    assert data['recent_errors'][0]['workspace_id'] == wid
    assert data['recent_errors'][0]['error_code'] is None
    assert 'untrusted_secret_payload' not in response.text


def test_workspace_management_migration_preserves_defaults(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from apps.api.app.config import get_settings
    url = f"sqlite:///{tmp_path / 'management-migration.db'}"
    monkeypatch.setenv('DATABASE_URL', url)
    get_settings.cache_clear()
    config = Config('alembic.ini')
    try:
        command.upgrade(config, '20260826_0006')
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO workspaces (id,name,created_at,updated_at) VALUES ('w','existing',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
            conn.execute(text("INSERT INTO delivery_tasks (id,workspace_id,channel_id,post_id,status,attempt_count,created_at,updated_at) VALUES ('d','w','c','p','queued',0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        command.upgrade(config, 'head')
        with engine.connect() as conn:
            assert conn.execute(text("SELECT timezone, template_layout FROM workspaces WHERE id='w'")).one() == ('Asia/Shanghai', 'auto')
            assert conn.execute(text("SELECT template_layout FROM delivery_tasks WHERE id='d'")).scalar_one() == 'auto'
        engine.dispose()
    finally:
        get_settings.cache_clear()


def test_member_role_changes_require_current_expected_role(client, app, settings):
    owner = login(client, settings, 81101)
    base = f"/api/v1/workspaces/{owner['current_workspace']['id']}/members"
    with TestClient(app, headers={'Origin': 'http://localhost:5173'}) as other:
        login(other, settings, 81102)
        invite = client.post(base.replace('/members', '/invitations'), json={'role': 'viewer'}).json()
        assert other.post('/api/v1/invitations/accept', json={'code': invite['code']}).status_code == 200
    member_id = next(item['id'] for item in client.get(base).json() if item['telegram_id'] == 81102)
    path = f'{base}/{member_id}'
    assert client.patch(path, json={'role': 'admin'}).status_code == 422
    assert client.patch(path, json={'role': 'admin', 'expected_role': 'viewer'}).status_code == 200
    with app.state.database.session_factory() as db:
        audit_before = list(db.scalars(select(AuditLog.id).where(AuditLog.target_id == member_id)))
    response = client.patch(path, json={'role': 'operator', 'expected_role': 'viewer'})
    assert response.status_code == 409
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceMember, member_id).role == WorkspaceRole.admin
        assert list(db.scalars(select(AuditLog.id).where(AuditLog.target_id == member_id))) == audit_before

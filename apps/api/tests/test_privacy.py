from datetime import timedelta

import pytest
from sqlalchemy import event, select, text

from apps.api.app.db import (AuditLog, DataDeletionRequest, DeliveryTask, TelegramChannel, TelegramUser,
    TestDelivery, WebSession, Workspace, WorkspaceMember, WorkspaceRole, WorkspaceXSource, Subscription, XSource, XPost)
from apps.api.app.db.models import utc_now
from apps.api.app.privacy import DeletionError, erase, lock_database, prepare
from apps.api.tests.test_bot_service import FakeTelegramApi, build_service, private_message


def login(client):
    result = client.post('/api/v1/auth/demo')
    assert result.status_code == 200
    return result.json()['user']['id'], result.json()['current_workspace']['id']


def confirm(client, token, **values):
    return client.request('DELETE', '/api/v1/privacy', json={'token': token, 'confirmation': '删除我的数据', **values})


def seed(db, user_id, workspace_id):
    channel = TelegramChannel(workspace_id=workspace_id, telegram_chat_id=-501, title='private')
    source = XSource(username='public', display_name='public')
    db.add_all([channel, source]); db.flush()
    link = WorkspaceXSource(workspace_id=workspace_id, x_source_id=source.id, created_by_user_id=user_id)
    sub = Subscription(workspace_id=workspace_id, channel_id=channel.id, x_source_id=source.id, created_by_user_id=user_id)
    post = XPost(x_post_id='123', x_source_id=source.id, author_x_user_id='99', text='public', x_created_at=utc_now())
    db.add_all([link, sub, post]); db.flush()
    task = DeliveryTask(workspace_id=workspace_id, channel_id=channel.id, subscription_id=sub.id, post_id=post.id)
    db.add(task); db.flush()
    test = TestDelivery(workspace_id=workspace_id, channel_id=channel.id, created_by_user_id=user_id,
                        source_delivery_id=task.id, snapshot={'chat_id': -501}, expires_at=utc_now()+timedelta(minutes=5))
    db.add(test); db.commit()
    return channel.id, sub.id, task.id, test.id


@pytest.mark.parametrize('foreign_keys', [False, True])
def test_private_erasure_cleans_relations_and_sessions(client, app, foreign_keys):
    if foreign_keys:
        app.state.database.engine.dispose()
        @event.listens_for(app.state.database.engine, 'connect')
        def enable(conn, _):
            conn.execute('PRAGMA foreign_keys=ON')
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as db:
        seed(db, user_id, workspace_id)
    preview = client.post('/api/v1/privacy/prepare').json()
    assert preview['summary']['channels'] == 1 and not preview['blockers']
    assert confirm(client, preview['token']).status_code == 204
    assert client.get('/api/v1/auth/me').status_code == 401
    with app.state.database.session_factory() as db:
        for model in (TelegramUser, Workspace, WorkspaceMember, WebSession, Subscription, WorkspaceXSource,
                      TelegramChannel, DeliveryTask, TestDelivery, AuditLog, DataDeletionRequest):
            assert list(db.scalars(select(model))) == []
        assert db.scalar(select(XSource)) is not None
        assert db.scalar(select(XPost)) is not None
        assert list(db.execute(text('PRAGMA foreign_key_check'))) == []


def test_shared_owner_rejected_and_confirmation_rechecks(client, app):
    user_id, workspace_id = login(client)
    token = client.post('/api/v1/privacy/prepare').json()['token']
    with app.state.database.session_factory() as db:
        other = TelegramUser(telegram_id=600, first_name='other'); db.add(other); db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=other.id, role=WorkspaceRole.viewer)); db.commit()
    assert confirm(client, token).status_code == 409
    assert client.get('/api/v1/auth/me').status_code == 200
    assert client.post('/api/v1/privacy/prepare').json()['blockers'][0]['code'] == 'shared_owner'


def test_shared_member_resources_are_preserved_anonymously(client, app):
    user_id, _ = login(client)
    with app.state.database.session_factory() as db:
        other = TelegramUser(telegram_id=600, first_name='owner'); db.add(other); db.flush()
        workspace = Workspace(name='shared', personal_owner_user_id=other.id); db.add(workspace); db.flush()
        db.add_all([WorkspaceMember(workspace_id=workspace.id, user_id=other.id, role=WorkspaceRole.owner),
                    WorkspaceMember(workspace_id=workspace.id, user_id=user_id, role=WorkspaceRole.admin)])
        db.flush()
        channel_id, sub_id, task_id, test_id = seed(db, user_id, workspace.id)
        db.get(TelegramChannel, channel_id).alert_recipient_user_ids = [user_id, other.id]
        remaining_id = other.id
        db.commit()
    token = client.post('/api/v1/privacy/prepare').json()['token']
    assert confirm(client, token).status_code == 204
    with app.state.database.session_factory() as db:
        assert db.get(Subscription, sub_id).created_by_user_id is None
        assert db.scalar(select(WorkspaceXSource)).created_by_user_id is None
        assert db.get(TelegramChannel, channel_id).alert_recipient_user_ids == [remaining_id]
        assert db.get(DeliveryTask, task_id) is not None
        assert db.get(TestDelivery, test_id) is None
        assert len(list(db.scalars(select(TelegramUser)))) == 1


@pytest.mark.parametrize('model_name,status', [('task','processing'), ('test','sending')])
def test_unresolved_send_blocks_deletion(client, app, model_name, status):
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as db:
        _, _, task_id, test_id = seed(db, user_id, workspace_id)
        record = db.get(DeliveryTask, task_id) if model_name == 'task' else db.get(TestDelivery, test_id)
        record.status = status; db.commit()
    preview = client.post('/api/v1/privacy/prepare').json()
    assert preview['blockers']
    assert confirm(client, preview['token']).status_code == 409


def test_confirmation_origin_expiry_and_replacement(client, app):
    user_id, _ = login(client)
    old = client.post('/api/v1/privacy/prepare').json()['token']
    fresh = client.post('/api/v1/privacy/prepare').json()['token']
    assert confirm(client, old).status_code == 400
    assert confirm(client, fresh, confirmation='yes').status_code == 400
    assert client.post('/api/v1/privacy/prepare', headers={'Origin': 'https://evil.invalid'}).status_code == 403
    with app.state.database.session_factory() as db:
        db.scalar(select(DataDeletionRequest)).expires_at = utc_now()-timedelta(seconds=1); db.commit()
    assert confirm(client, fresh).status_code == 400
    assert client.get('/api/v1/auth/me').status_code == 200


def test_failure_rolls_back_all_deletions(client, app):
    user_id, _ = login(client)
    token = client.post('/api/v1/privacy/prepare').json()['token']
    with app.state.database.engine.begin() as conn:
        conn.execute(text("CREATE TRIGGER reject_delete BEFORE DELETE ON telegram_users BEGIN SELECT RAISE(ABORT, 'synthetic'); END"))
    assert confirm(client, token).status_code == 409
    assert client.get('/api/v1/auth/me').status_code == 200
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, user_id) is not None
        assert db.scalar(select(Workspace)) is not None
        assert db.scalar(select(DataDeletionRequest)) is not None


def test_bot_confirmation_does_not_recreate_deleted_identity(app, settings):
    api = FakeTelegramApi(); service = build_service(app, settings, api)
    service.process_update(private_message('/start'))
    service.process_update(private_message('/delete_my_data'))
    token = api.calls[-1][1]['text'].split('/delete_my_data ')[-1]
    service.process_update(private_message('/delete_my_data '+token, user_id=502))
    assert '无需删除' in api.calls[-1][1]['text']
    service.process_update(private_message('/delete_my_data '+token))
    assert '资料已删除' in api.calls[-1][1]['text']
    service.process_update(private_message('/delete_my_data '+token))
    assert '无需删除' in api.calls[-1][1]['text']
    with app.state.database.session_factory() as db:
        assert list(db.scalars(select(TelegramUser))) == []


def test_foreign_confirmation_token_cannot_delete_other_user(client, app):
    user_id, _ = login(client)
    with app.state.database.session_factory() as db:
        other = TelegramUser(telegram_id=789, first_name='other'); db.add(other); db.flush()
        token = prepare(db, other)['token']; db.commit()
    assert confirm(client, token).status_code == 400
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, user_id)
        assert len(list(db.scalars(select(TelegramUser)))) == 2


def test_audit_targets_without_actor_are_removed(client, app):
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as db:
        session_id = db.scalar(select(WebSession.id))
        member_id = db.scalar(select(WorkspaceMember.id))
        db.add_all([AuditLog(action='changed', target_type=kind, target_id=ident)
                    for kind, ident in [('web_session', session_id), ('workspace_member', member_id), ('user', user_id), ('workspace', workspace_id)]])
        db.add(AuditLog(action='unrelated', target_type='user', target_id='someone-else')); db.commit()
    token = client.post('/api/v1/privacy/prepare').json()['token']
    assert confirm(client, token).status_code == 204
    with app.state.database.session_factory() as db:
        assert [entry.action for entry in db.scalars(select(AuditLog))] == ['unrelated']


@pytest.mark.parametrize('code', ['queue_overdue', 'channel_failures', 'source_invalid', 'channel_permission_lost'])
@pytest.mark.parametrize('status', ['pending', 'sending', 'uncertain', 'sent'])
def test_private_channel_alerts_are_erased_only_after_outcome_known(client, app, status, code):
    from apps.api.app.db import AlertNotification, OperationalAlert
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as db:
        channel_id, _, _, _ = seed(db, user_id, workspace_id)
        other = TelegramUser(telegram_id=789, first_name='recipient'); db.add(other); db.flush()
        alert = OperationalAlert(fingerprint=f'{code}:{channel_id}', code=code, detail={},
                                 channel_title='private', first_observed_at=utc_now(), last_observed_at=utc_now())
        db.add(alert); db.flush()
        db.add(AlertNotification(alert_id=alert.id, episode=1, phase='firing', recipient_user_id=other.id, status=status, created_at=utc_now())); db.commit()
    preview = client.post('/api/v1/privacy/prepare').json()
    result = confirm(client, preview['token'], acknowledge_uncertain=status == 'uncertain')
    if status == 'sending':
        assert result.status_code == 409
    else:
        assert result.status_code == 204
        with app.state.database.session_factory() as db:
            assert db.scalar(select(AlertNotification)) is None
            assert db.scalar(select(OperationalAlert)) is None
            assert db.scalar(select(TelegramUser)).telegram_id == 789


def test_prepare_requires_authentication(client):
    assert client.post('/api/v1/privacy/prepare').status_code == 401


def test_privacy_migration_roundtrip_and_anonymous_downgrade_guard(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, inspect
    from scripts.migrate_sqlite_to_database import _migration_config, _upgrade
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    _upgrade(engine, 'head')
    with engine.begin() as connection:
        cfg = _migration_config(); cfg.attributes['connection'] = connection
        command.downgrade(cfg, '20261016_0009')
    _upgrade(engine, 'head')
    for table in ('subscriptions', 'workspace_x_sources'):
        columns = {c['name']: c for c in inspect(engine).get_columns(table)}
        assert columns['created_by_user_id']['nullable']
        key = next(k for k in inspect(engine).get_foreign_keys(table) if k['constrained_columns'] == ['created_by_user_id'])
        assert key['options']['ondelete'] == 'SET NULL'
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO workspace_x_sources (id,workspace_id,x_source_id,status,created_at,updated_at) VALUES ('link','workspace','source','enabled',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
    with pytest.raises(RuntimeError, match='creator anonymization'):
        with engine.begin() as connection:
            cfg = _migration_config(); cfg.attributes['connection'] = connection
            command.downgrade(cfg, '20261016_0009')
    assert 'data_deletion_requests' in inspect(engine).get_table_names()
    engine.dispose()


@pytest.mark.parametrize('model_name', ['task', 'test', 'notification'])
def test_uncertain_requires_strict_acknowledgement(client, app, model_name):
    from apps.api.app.db import AlertNotification, OperationalAlert
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as db:
        _, _, task_id, test_id = seed(db, user_id, workspace_id)
        if model_name == 'notification':
            alert = OperationalAlert(fingerprint='worker:global', code='worker_unresponsive', detail={}, first_observed_at=utc_now(), last_observed_at=utc_now())
            db.add(alert); db.flush()
            db.add(AlertNotification(alert_id=alert.id, episode=1, phase='firing', recipient_user_id=user_id, status='uncertain', created_at=utc_now()))
        else:
            record = db.get(DeliveryTask, task_id) if model_name == 'task' else db.get(TestDelivery, test_id)
            record.status = 'uncertain'
        db.commit()
    preview_response = client.post('/api/v1/privacy/prepare')
    assert preview_response.headers['cache-control'] == 'no-store'
    preview = preview_response.json()
    assert not preview['blockers'] and preview['warnings']
    assert confirm(client, preview['token']).status_code == 400
    assert confirm(client, preview['token'], acknowledge_uncertain=False).status_code == 400
    assert confirm(client, preview['token'], acknowledge_uncertain='false').status_code == 422
    assert confirm(client, preview['token'], unexpected=True).status_code == 422
    assert confirm(client, preview['token'], acknowledge_uncertain=True).status_code == 204


@pytest.mark.parametrize('change', ['channel', 'uncertain'])
def test_scope_change_requires_fresh_preview(client, app, change):
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as db:
        _, _, task_id, _ = seed(db, user_id, workspace_id)
    token = client.post('/api/v1/privacy/prepare').json()['token']
    with app.state.database.session_factory() as db:
        if change == 'channel':
            db.add(TelegramChannel(workspace_id=workspace_id, telegram_chat_id=-999, title='new'))
        else:
            db.get(DeliveryTask, task_id).status = 'uncertain'
        db.commit()
    result = confirm(client, token, acknowledge_uncertain=True)
    assert result.status_code == 409 and '范围已变化' in result.json()['detail']
    token = client.post('/api/v1/privacy/prepare').json()['token']
    assert confirm(client, token, acknowledge_uncertain=True).status_code == 204


def test_stale_authenticated_write_cannot_recreate_deleted_relations(client, app):
    from sqlalchemy.exc import IntegrityError
    user_id, workspace_id = login(client)
    with app.state.database.session_factory() as stale:
        assert stale.get(TelegramUser, user_id)
        token = client.post('/api/v1/privacy/prepare').json()['token']
        assert confirm(client, token).status_code == 204
        stale.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=WorkspaceRole.viewer))
        with pytest.raises(IntegrityError):
            stale.commit()
        stale.rollback()


def test_bot_uncertain_needs_literal_acknowledgement(app, settings):
    from apps.api.tests.test_bot_service import seed_workspace_owner
    seed_workspace_owner(app)
    api = FakeTelegramApi(); service = build_service(app, settings, api)
    service.process_update(private_message('/start'))
    with app.state.database.session_factory() as db:
        user_id = db.scalar(select(TelegramUser.id)); workspace_id = db.scalar(select(Workspace.id))
        _, _, task_id, _ = seed(db, user_id, workspace_id)
        db.get(DeliveryTask, task_id).status = 'uncertain'; db.commit()
    service.process_update(private_message('/delete_my_data'))
    command = api.calls[-1][1]['text'].splitlines()[-1]
    assert command.endswith(' 确认放弃核对')
    service.process_update(private_message(command.rsplit(' ', 1)[0]))
    assert '明确确认' in api.calls[-1][1]['text']
    service.process_update(private_message(command))
    assert '资料已删除' in api.calls[-1][1]['text']


def test_invited_member_erasure_keeps_used_invitation_unusable(client, app, settings):
    from apps.api.app.db import WorkspaceInvitation
    from apps.api.tests.helpers import build_init_data
    owner, workspace = login(client)
    created = client.post(f'/api/v1/workspaces/{workspace}/invitations', json={'role': 'viewer'}).json()
    client.post('/api/v1/auth/logout')
    client.post('/api/v1/auth/telegram/mini-app', json={'init_data': build_init_data(settings.telegram_bot_token, telegram_id=6001)})
    assert client.post('/api/v1/invitations/accept', json={'code': created['code']}).status_code == 200
    preview = client.post('/api/v1/privacy/prepare').json()
    assert confirm(client, preview['token']).status_code == 204
    with app.state.database.session_factory() as db:
        invitation = db.get(WorkspaceInvitation, created['invitation']['id'])
        assert invitation.accepted_at is not None and invitation.accepted_by_user_id is None
        assert invitation.created_by_user_id == owner
        assert db.get(Workspace, workspace) is not None
        assert list(db.execute(text('PRAGMA foreign_key_check'))) == []
    client.post('/api/v1/auth/telegram/mini-app', json={'init_data': build_init_data(settings.telegram_bot_token, telegram_id=6001)})
    assert client.post('/api/v1/invitations/accept', json={'code': created['code']}).status_code == 409


def test_private_workspace_erasure_removes_its_invitations(client, app):
    from apps.api.app.db import WorkspaceInvitation
    _, workspace = login(client)
    created = client.post(f'/api/v1/workspaces/{workspace}/invitations', json={'role': 'viewer'}).json()
    preview = client.post('/api/v1/privacy/prepare').json()
    assert confirm(client, preview['token']).status_code == 204
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceInvitation, created['invitation']['id']) is None
        assert list(db.execute(text('PRAGMA foreign_key_check'))) == []

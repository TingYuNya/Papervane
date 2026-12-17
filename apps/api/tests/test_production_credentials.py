import secrets

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.credentials import resolve_workspace_x_token
from apps.api.app.db import AuditLog, WorkspaceMember, WorkspaceRole, WorkspaceXCredential
from apps.api.tests.test_workspace_resources import create_source, login


def enable_encryption(app, settings) -> str:
    key = Fernet.generate_key().decode("ascii")
    app.state.settings = settings.model_copy(update={"credential_encryption_key": key})
    return key


def test_owner_can_set_rotate_and_delete_encrypted_workspace_token(client, app, settings) -> None:
    key = enable_encryption(app, settings)
    workspace_id = login(client, settings, 81001)["current_workspace"]["id"]
    path = f"/api/v1/workspaces/{workspace_id}/x-credential"
    first_token = secrets.token_urlsafe(48)
    rotated_token = secrets.token_urlsafe(48)

    assert client.get(path).json() == {
        "configured": False,
        "updated_at": None,
        "provider": "fxtwitter",
        "required": False,
        "mode": "no_api_public",
    }
    first = client.put(path, json={"bearer_token": first_token})
    assert first.status_code == 200
    assert first.json()["configured"] is True
    assert first.json()["updated_at"] is not None
    assert first_token not in first.text
    assert first_token not in client.get(path).text

    with app.state.database.session_factory() as db:
        stored = db.get(WorkspaceXCredential, workspace_id)
        assert stored is not None
        assert first_token not in stored.encrypted_token
        assert first_token not in stored.token_fingerprint
        assert resolve_workspace_x_token(db, workspace_id, key) == first_token

    rotated = client.put(path, json={"bearer_token": rotated_token})
    assert rotated.status_code == 200
    assert rotated.json()["configured"] is True
    assert rotated_token not in rotated.text
    with app.state.database.session_factory() as db:
        assert resolve_workspace_x_token(db, workspace_id, key) == rotated_token

    deleted = client.delete(path)
    assert deleted.status_code == 200
    assert deleted.json() == {
        "configured": False,
        "updated_at": None,
        "provider": "fxtwitter",
        "required": False,
        "mode": "no_api_public",
    }
    with app.state.database.session_factory() as db:
        assert resolve_workspace_x_token(db, workspace_id, key) is None
        actions = list(db.scalars(select(AuditLog.action).where(AuditLog.workspace_id == workspace_id)))
    assert actions.count("workspace_x_credential.set") == 1
    assert actions.count("workspace_x_credential.rotate") == 1
    assert actions.count("workspace_x_credential.delete") == 1


def test_credential_access_is_workspace_scoped_and_only_managers_can_write(app, settings) -> None:
    enable_encryption(app, settings)
    headers = {"Origin": "http://localhost:5173"}
    with TestClient(app, base_url="http://localhost", headers=headers) as owner, TestClient(
        app, base_url="http://localhost", headers=headers
    ) as admin, TestClient(app, base_url="http://localhost", headers=headers) as member:
        workspace_id = login(owner, settings, 82001)["current_workspace"]["id"]
        other_workspace_id = login(admin, settings, 82002)["current_workspace"]["id"]
        member_session = login(member, settings, 82003)
        member_path = f"/api/v1/workspaces/{workspace_id}/members"
        for invited_client in (admin, member):
            invitation = owner.post(f"/api/v1/workspaces/{workspace_id}/invitations", json={"role": "viewer"})
            assert invitation.status_code == 201
            assert invited_client.post("/api/v1/invitations/accept", json={"code": invitation.json()["code"]}).status_code == 200
        members = owner.get(member_path).json()
        admin_member = next(item for item in members if item["telegram_id"] == 82002)
        assert owner.patch(f"{member_path}/{admin_member['id']}",
                           json={"role": "admin", "expected_role": "viewer"}).status_code == 200
        path = f"/api/v1/workspaces/{workspace_id}/x-credential"
        token = secrets.token_urlsafe(48)

        assert member.get(path).json() == {
            "configured": False,
            "updated_at": None,
            "provider": "fxtwitter",
            "required": False,
            "mode": "no_api_public",
        }
        assert member.put(path, json={"bearer_token": token}).status_code == 403
        assert member.delete(path).status_code == 403
        assert admin.put(path, json={"bearer_token": token}).status_code == 200
        assert member.get(path).json()["configured"] is True
        assert token not in member.get(path).text
        assert owner.get(f"/api/v1/workspaces/{other_workspace_id}/x-credential").status_code == 404
        assert owner.put(f"/api/v1/workspaces/{other_workspace_id}/x-credential", json={"bearer_token": token}).status_code == 404

        with app.state.database.session_factory() as db:
            legacy = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == member_session["user"]["id"]))
            assert legacy is not None
            legacy.role = WorkspaceRole.operator
            db.commit()
        assert member.put(path, json={"bearer_token": secrets.token_urlsafe(48)}).status_code == 403
        assert member.delete(path).status_code == 403


def test_duplicate_token_cannot_be_shared_across_workspaces(app, settings) -> None:
    enable_encryption(app, settings)
    headers = {"Origin": "http://localhost:5173"}
    with TestClient(app, base_url="http://localhost", headers=headers) as first, TestClient(
        app, base_url="http://localhost", headers=headers
    ) as second:
        first_workspace = login(first, settings, 83001)["current_workspace"]["id"]
        second_workspace = login(second, settings, 83002)["current_workspace"]["id"]
        token = secrets.token_urlsafe(48)
        assert first.put(f"/api/v1/workspaces/{first_workspace}/x-credential", json={"bearer_token": token}).status_code == 200
        response = second.put(f"/api/v1/workspaces/{second_workspace}/x-credential", json={"bearer_token": token})
        assert response.status_code == 409
        assert token not in response.text
        assert second.get(f"/api/v1/workspaces/{second_workspace}/x-credential").json()["configured"] is False


def test_credential_write_requires_key_and_allowed_origin(client, app, settings) -> None:
    workspace_id = login(client, settings, 84001)["current_workspace"]["id"]
    path = f"/api/v1/workspaces/{workspace_id}/x-credential"
    token = secrets.token_urlsafe(48)

    missing_key = client.put(path, json={"bearer_token": token})
    assert missing_key.status_code == 503
    assert token not in missing_key.text
    assert client.get(path).json() == {
        "configured": False,
        "updated_at": None,
        "provider": "fxtwitter",
        "required": False,
        "mode": "no_api_public",
    }

    enable_encryption(app, settings)
    assert client.put(path, headers={"Origin": "https://evil.example"}, json={"bearer_token": token}).status_code == 403
    assert client.delete(path, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.put(path, json={"bearer_token": " \n "}).status_code == 422
    assert token not in client.get(path).text


def test_credential_change_rechecks_revocation_at_lock(client, app, settings, monkeypatch):
    from apps.api.app.api import management
    from apps.api.app.db import WebSession
    enable_encryption(app, settings)
    workspace_id = login(client, settings, 85001)["current_workspace"]["id"]
    original = management.lock_database

    def revoke_before_lock(db):
        with app.state.database.session_factory() as other:
            session = other.scalar(select(WebSession))
            from apps.api.app.db.models import utc_now
            session.revoked_at = utc_now()
            other.commit()
        original(db)

    monkeypatch.setattr(management, "lock_database", revoke_before_lock)
    response = client.put(f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": "synthetic-secret"})
    assert response.status_code == 401
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceXCredential, workspace_id) is None


def test_credential_status_and_writes_are_no_store(client, app, settings):
    enable_encryption(app, settings)
    workspace_id = login(client, settings, 85002)["current_workspace"]["id"]
    path = f"/api/v1/workspaces/{workspace_id}/x-credential"
    for response in (client.get(path), client.put(path, json={"bearer_token": "synthetic-secret"}), client.delete(path)):
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"


def test_demo_session_disabled_without_rejecting_real_session(client, app, settings):
    from apps.api.app.db import WebSession
    assert client.post("/api/v1/auth/demo").status_code == 200
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WebSession)).is_demo is True
    app.state.settings = settings.model_copy(update={"demo_auth_enabled": False})
    assert client.get("/api/v1/auth/me").status_code == 401
    login(client, settings, 85003)
    assert client.get("/api/v1/auth/me").status_code == 200


def test_real_platform_admin_flag_preserved(client, app, settings):
    from apps.api.app.db import TelegramUser
    user_id = login(client, settings, 85004)["user"]["id"]
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, user_id).is_platform_admin = True
        db.commit()
    app.state.settings = settings.model_copy(update={"demo_auth_enabled": False})
    assert client.get("/api/v1/auth/me").json()["user"]["is_platform_admin"] is True
    assert client.get("/api/v1/admin/overview").status_code == 200


@pytest.mark.parametrize('outcome', ['success', 'not_found'])
def test_source_verify_rejects_rotated_credential_after_network(client, app, settings, monkeypatch, outcome):
    from apps.api.app.api import resources
    from apps.api.app.credentials import encrypt_workspace_x_token
    from apps.api.app.db import XSource, XSourceStatus
    from apps.x_api import XUser, XApiError
    key = enable_encryption(app, settings)
    app.state.settings.x_collector_provider = "x_api"
    workspace_id = login(client, settings, 86001)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "example")
    path = f"/api/v1/workspaces/{workspace_id}/x-credential"
    assert client.put(path, json={"bearer_token": "workspace-synthetic-token"}).status_code == 200
    calls = []

    class ScopedApi:
        def __init__(self, token, **options):
            calls.append(token)
            assert options['budget'] is not None
            assert options['observer'] is not None
            assert 'credential_observer' not in options

        def lookup_user(self, username):
            with app.state.database.session_factory() as db:
                credential = db.get(WorkspaceXCredential, workspace_id)
                credential.encrypted_token, credential.token_fingerprint = encrypt_workspace_x_token('rotated-token', key)
                db.commit()
            if outcome == 'not_found':
                raise XApiError(404, 'not_found', 'missing')
            return XUser(id='123', username=username, name='Verified')

    monkeypatch.setattr(resources, 'XApi', ScopedApi)
    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert response.status_code == 409
    assert calls == ['workspace-synthetic-token']
    with app.state.database.session_factory() as db:
        assert db.get(XSource, source['id']).status == XSourceStatus.pending_verification


def test_source_verify_unreadable_workspace_credential_never_uses_global(client, app, settings):
    from apps.api.tests.test_x_integration import FakeXApi
    enable_encryption(app, settings)
    app.state.settings.x_collector_provider = "x_api"
    workspace_id = login(client, settings, 86002)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "example")
    assert client.put(f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": "workspace-synthetic-token"}).status_code == 200
    app.state.settings = app.state.settings.model_copy(update={"credential_encryption_key": Fernet.generate_key().decode()})
    app.state.x_api = FakeXApi()
    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert response.status_code == 503
    assert 'workspace-synthetic-token' not in response.text


def test_source_verify_workspace_token_success(client, app, settings, monkeypatch):
    from apps.api.app.api import resources
    from apps.x_api import XUser
    enable_encryption(app, settings)
    app.state.settings.x_collector_provider = "x_api"
    workspace_id = login(client, settings, 86003)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "example")
    assert client.put(f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": "workspace-synthetic-token"}).status_code == 200

    class ScopedApi:
        def __init__(self, token, **options):
            assert token == 'workspace-synthetic-token'
        def lookup_user(self, username):
            return XUser(id='123', username=username, name='Verified')

    monkeypatch.setattr(resources, 'XApi', ScopedApi)
    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert response.status_code == 200
    assert response.json()['x_user_id'] == '123'


@pytest.mark.parametrize('foreign_keys', [False, True])
def test_privacy_deletes_private_credentials_preserves_shared(client, app, settings, foreign_keys):
    from sqlalchemy import event
    from apps.api.app.db import TelegramUser, Workspace
    from apps.api.app.credentials import encrypt_workspace_x_token
    from apps.api.tests.test_privacy import confirm
    app.state.database.engine.dispose()
    @event.listens_for(app.state.database.engine, 'connect')
    def configure_foreign_keys(conn, _):
        conn.execute('PRAGMA foreign_keys=' + ('ON' if foreign_keys else 'OFF'))
    key = enable_encryption(app, settings)
    identity = login(client, settings, 87001)
    user_id, private_id = identity['user']['id'], identity['current_workspace']['id']
    assert client.put(f'/api/v1/workspaces/{private_id}/x-credential', json={'bearer_token': 'private-synthetic'}).status_code == 200
    with app.state.database.session_factory() as db:
        other = TelegramUser(telegram_id=87002, first_name='Shared owner')
        db.add(other); db.flush()
        workspace = Workspace(name='Shared', personal_owner_user_id=other.id)
        db.add(workspace); db.flush()
        shared_id = workspace.id
        db.add_all([WorkspaceMember(workspace_id=shared_id, user_id=other.id, role=WorkspaceRole.owner),
                    WorkspaceMember(workspace_id=shared_id, user_id=user_id, role=WorkspaceRole.admin)])
        ciphertext, fingerprint = encrypt_workspace_x_token('shared-synthetic', key)
        db.add(WorkspaceXCredential(workspace_id=shared_id, encrypted_token=ciphertext, token_fingerprint=fingerprint))
        db.commit()
    preview = client.post('/api/v1/privacy/prepare')
    assert preview.status_code == 200
    assert confirm(client, preview.json()['token']).status_code == 204
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceXCredential, private_id) is None
        assert resolve_workspace_x_token(db, shared_id, key) == 'shared-synthetic'
        assert db.get(TelegramUser, user_id) is None


@pytest.mark.parametrize('key_state,expected', [('valid', 'available'), ('missing', 'configuration_pending'), ('invalid', 'configuration_pending')])
def test_workspace_credentials_system_configuration(client, app, settings, key_state, expected):
    enable_encryption(app, settings)
    app.state.settings.x_collector_provider = "x_api"
    identity = login(client, settings, 88001)
    workspace_id = identity['current_workspace']['id']
    assert client.put(f'/api/v1/workspaces/{workspace_id}/x-credential', json={'bearer_token': 'synthetic-token'}).status_code == 200
    if key_state != 'valid':
        app.state.settings.credential_encryption_key = None if key_state == 'missing' else 'invalid'
    response = client.get('/api/v1/system/status')
    assert response.status_code == 200
    assert response.json()['external_delivery'] == expected
    assert 'synthetic-token' not in response.text


def test_workspace_credentials_report_unknown_without_changing_global_monitor(client, app, settings):
    from apps.api.app.db import TelegramUser
    from apps.credential_health import credential_snapshot
    enable_encryption(app, settings)
    identity = login(client, settings, 88002)
    workspace_id = identity['current_workspace']['id']
    assert client.put(f'/api/v1/workspaces/{workspace_id}/x-credential', json={'bearer_token': 'synthetic-token'}).status_code == 200
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, identity['user']['id']).is_platform_admin = True
        db.commit()
        assert credential_snapshot(db, app.state.settings)['items'][0]['status'] == 'not_configured'
    response = client.get('/api/v1/admin/credential-health')
    assert response.status_code == 200
    item = next(item for item in response.json()['items'] if item['provider'] == 'x')
    assert item['status'] == 'unknown'
    assert item['scope'] == 'workspace_credentials'
    assert item['observation_status'] == 'never'
    assert item['last_success_at'] is None
    assert item['last_result'] is None
    assert 'synthetic-token' not in response.text


def test_source_verify_missing_workspace_token_never_uses_global(client, app, settings):
    app.state.settings.x_collector_provider = "x_api"
    workspace_id = login(client, settings, 86004)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "example")

    class ForbiddenGlobalApi:
        def lookup_user(self, username):
            pytest.fail('Missing workspace token must not use the platform token')

    app.state.x_api = ForbiddenGlobalApi()
    settings.x_api_bearer_token = 'synthetic-global-must-not-be-used'
    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert response.status_code == 503
    assert response.json()['detail'] == '请先在工作空间设置中配置 X API 凭证'

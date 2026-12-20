"""Synthetic identities only. Exercise a restored 0022 database and local preview."""
import secrets
from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text

from apps.api.app.auth.service import DEMO_ID_LIMIT
from apps.api.app.auth.session import create_web_session, hash_session_token, normalized_utc, utc_now
from apps.api.app.db import (
    AuditLog, ChannelBindingRequest, TelegramUser, WebSession, Workspace, WorkspaceCreationCode,
    WorkspaceInvitation, WorkspaceMember, WorkspaceRole,
)
from apps.api.tests.helpers import build_init_data
from apps.api.tests.test_workspace_codes import create
from apps.api.tests.test_workspace_invitations import identity, session
from scripts.bootstrap_owner import BootstrapError, BootstrapSettings, bootstrap_owner


def migrate(app):
    # The fixture schema matches 0022. The new revision changes only data.
    config = Config("alembic.ini")
    with app.state.database.engine.begin() as connection:
        config.attributes["connection"] = connection
        command.stamp(config, "20261217_0022")
        command.upgrade(config, "20261217_0023")


def telegram_login(client, settings, telegram_id):
    data = build_init_data(settings.telegram_bot_token, telegram_id=telegram_id)
    return client.post("/api/v1/auth/telegram/mini-app", json={"init_data": data})


@pytest.mark.parametrize("evidence", ["revoked_session", "audit_only"])
def test_legacy_mixed_identity_keeps_data_but_neither_login_inherits_access(app, settings, client, evidence):
    number = settings.demo_telegram_user_id
    uid, space, old_session = identity(app, settings, number, workspace=True)
    untouched, _, real_session = identity(app, settings, 62002)
    with app.state.database.session_factory.begin() as db:
        if evidence == "revoked_session":
            old_demo, _ = create_web_session(db, db.get(TelegramUser, uid), settings, is_demo=True)
            old_demo.revoked_at = utc_now()
        else:
            db.add(AuditLog(actor_user_id=uid, action="auth.demo.login", workspace_id=space))
        db.add(AuditLog(actor_user_id=uid, action="auth.telegram_mini_app.login"))
        expires = utc_now() + timedelta(days=1)
        invite = WorkspaceInvitation(workspace_id=space, created_by_user_id=uid, role="viewer",
                                     token_hash=hash_session_token(secrets.token_urlsafe()), expires_at=expires)
        request = ChannelBindingRequest(workspace_id=space, requested_by_user_id=uid,
                                        request_id=82001, expires_at=expires)
        db.add_all([invite, request])
    # The runtime also fails closed before a restored database finishes migrating.
    assert telegram_login(client, settings, number).status_code == 403
    with session(app, settings, old_session) as old:
        assert old.get("/api/v1/auth/me").status_code == 401
    bootstrap = BootstrapSettings(_env_file=None, database_url=settings.database_url,
                                  demo_auth_enabled=False, demo_telegram_user_id=62003,
                                  papervane_owner_telegram_id=str(number))
    with pytest.raises(BootstrapError, match="演示"), app.state.database.session_factory.begin() as db:
        bootstrap_owner(db, bootstrap)

    migrate(app)
    with app.state.database.session_factory() as db:
        saved = db.get(TelegramUser, uid)
        assert saved.telegram_id == -DEMO_ID_LIMIT - number
        assert saved.first_name == str(number)
        assert db.get(Workspace, space).personal_owner_user_id == uid
        assert db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == space)).user_id == uid
        assert all(row.revoked_at for row in db.scalars(select(WebSession).where(WebSession.user_id == uid)))
        assert db.get(WorkspaceInvitation, invite.id).revoked_at is not None
        assert normalized_utc(db.get(ChannelBindingRequest, request.id).expires_at) <= utc_now()
        assert db.execute(text("PRAGMA foreign_key_check")).all() == []
    with session(app, settings, real_session) as existing:
        assert existing.get("/api/v1/auth/me").json()["user"]["id"] == untouched
    real = telegram_login(client, settings, number).json()
    assert real["workspaces"] == [] and not real["user"]["is_platform_admin"]
    assert client.get(f"/api/v1/workspaces/{space}").status_code == 404
    demo = client.post("/api/v1/auth/demo").json()
    assert len({uid, real["user"]["id"], demo["user"]["id"]}) == 3
    assert demo["current_workspace"]["id"] != space
    assert client.get(f"/api/v1/workspaces/{space}").status_code == 404
    migrate(app)  # Reapplying after a rollback cannot merge identities.
    assert telegram_login(client, settings, number).json()["user"]["id"] == real["user"]["id"]


@pytest.mark.parametrize("obstacle", ["platform_owner", "collision", "out_of_range"])
def test_quarantine_preflight_never_partially_rewrites_records(app, settings, obstacle):
    first, _, _ = identity(app, settings, 63001)
    number = DEMO_ID_LIMIT if obstacle == "out_of_range" else 63002
    other, _, _ = identity(app, settings, number, platform=obstacle == "platform_owner")
    if obstacle == "collision":
        identity(app, settings, -DEMO_ID_LIMIT - number)
    with app.state.database.session_factory.begin() as db:
        db.add_all([AuditLog(actor_user_id=uid, action="auth.demo.login") for uid in (first, other)])
    with pytest.raises(RuntimeError, match="平台所有者" if obstacle == "platform_owner" else "隔离范围"):
        migrate(app)
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, first).telegram_id == 63001
        assert db.get(TelegramUser, other).telegram_id == number
        assert not any(row.revoked_at for row in db.scalars(select(WebSession)))


def test_demo_never_probes_or_consumes_real_invites_or_workspace_codes(app, settings, client):
    _, space, owner_token = identity(app, settings, 64001, platform=True, workspace=True)
    with session(app, settings, owner_token) as owner:
        invite = owner.post(f"/api/v1/workspaces/{space}/invitations", json={"role": "viewer"}).json()
    code = create(app, settings, owner_token)
    demo = client.post("/api/v1/auth/demo").json()
    uid, private = demo["user"]["id"], demo["current_workspace"]["id"]
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(user_id=uid, workspace_id=space, role=WorkspaceRole.admin))
    assert client.get("/api/v1/auth/me").json()["workspaces"] == [demo["current_workspace"]]
    assert client.get("/api/v1/workspaces").json() == [demo["current_workspace"]]
    assert client.get(f"/api/v1/workspaces/{space}").status_code == 404
    assert client.patch(f"/api/v1/workspaces/{private}/settings", json={"name": "本机预览"}).status_code == 200
    for target in (private, space):
        url = f"/api/v1/workspaces/{target}/invitations"
        assert client.get(url).status_code == 403
        assert client.post(url, json={"role": "viewer"}).status_code == 403
        assert client.post(f"{url}/{invite['invitation']['id']}/revoke", json={"confirmed": True}).status_code == 403
    for value in (invite["code"], secrets.token_urlsafe()):
        assert client.post("/api/v1/invitations/accept", json={"code": value}).status_code == 403
    for value in (code["code"], secrets.token_urlsafe()):
        assert client.post("/api/v1/workspace-codes/redeem", json={"code": value, "name": "空间"}).status_code == 403
    with app.state.database.session_factory() as db:
        original = db.get(WorkspaceInvitation, invite["invitation"]["id"])
        assert original.accepted_at is None and original.revoked_at is None
        assert db.get(WorkspaceCreationCode, code["code_record"]["id"]).used_count == 0
    with session(app, settings, owner_token) as owner:
        assert owner.get(f"/api/v1/workspaces/{private}").status_code == 404
        assert owner.post(f"/api/v1/workspaces/{private}/invitations", json={"role": "viewer"}).status_code == 404


def test_invitation_issued_before_demo_isolation_cannot_join_either_direction(app, settings, client):
    owner, space, _ = identity(app, settings, 65001, workspace=True)
    _, _, real_session = identity(app, settings, 65002)
    demo = client.post("/api/v1/auth/demo").json()
    uid, private = demo["user"]["id"], demo["current_workspace"]["id"]
    codes = [secrets.token_urlsafe() for _ in range(2)]
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(workspace_id=space, user_id=uid, role=WorkspaceRole.admin))
        db.add(WorkspaceMember(workspace_id=private, user_id=owner, role=WorkspaceRole.admin))
        for creator, target, code in [(uid, space, codes[0]), (owner, private, codes[1])]:
            db.add(WorkspaceInvitation(workspace_id=target, created_by_user_id=creator, role="viewer",
                                       token_hash=hash_session_token(code), expires_at=utc_now() + timedelta(days=1)))
    assert client.get("/api/v1/auth/me").json()["workspaces"] == []
    assert client.get(f"/api/v1/workspaces/{private}/members").status_code == 404
    with session(app, settings, real_session) as real:
        for code in codes:
            assert real.post("/api/v1/invitations/accept", json={"code": code}).status_code == 409
        assert real.get("/api/v1/workspaces").json() == []


def test_demo_owner_without_personal_marker_is_not_a_platform_bootstrap_space(app, settings, client):
    _, _, owner_token = identity(app, settings, 66001, platform=True)
    private = client.post("/api/v1/auth/demo").json()["current_workspace"]["id"]
    with app.state.database.session_factory.begin() as db:
        db.get(Workspace, private).personal_owner_user_id = None
    assert client.get(f"/api/v1/workspaces/{private}").status_code == 404
    with session(app, settings, owner_token) as owner:
        assert owner.get("/api/v1/workspaces").json() == []
        assert owner.get(f"/api/v1/workspaces/{private}").status_code == 404
        bootstrap = BootstrapSettings(_env_file=None, database_url=settings.database_url,
                                      demo_auth_enabled=False, papervane_owner_telegram_id="66001")
        with app.state.database.session_factory.begin() as db:
            assert bootstrap_owner(db, bootstrap) is True
        workspaces = owner.get("/api/v1/workspaces").json()
        assert len(workspaces) == 1 and workspaces[0]["id"] != private

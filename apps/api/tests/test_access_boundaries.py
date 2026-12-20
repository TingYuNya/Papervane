from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.app.auth.service import upsert_telegram_user
from apps.api.app.auth.session import hash_session_token, normalized_utc, utc_now
from apps.api.app.auth.telegram import TelegramMiniAppUser
from apps.api.app.db import (
    ChannelBindingRequest, TelegramUser, WorkspaceInvitation, WorkspaceMember, WorkspaceRole,
)
from apps.api.tests.test_workspace_invitations import identity, session
from apps.api.tests.test_workspace_resources import login


def test_local_demo_is_not_a_real_identity_or_an_owner_session(app, settings, client):
    actual = login(client, settings, settings.demo_telegram_user_id, "不应被覆盖")
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, actual["user"]["id"]).is_platform_admin = True
        db.commit()
    demo = client.post("/api/v1/auth/demo")
    assert demo.status_code == 200
    demo_id = demo.json()["user"]["id"]
    assert demo_id != actual["user"]["id"]
    assert demo.json()["current_workspace"]["id"] != actual["current_workspace"]["id"]
    assert client.get("/api/v1/admin/overview").status_code == 403
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, actual["user"]["id"]).first_name == "不应被覆盖"
        db.get(TelegramUser, demo_id).is_platform_admin = True
        db.commit()
    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.post("/api/v1/auth/demo").status_code == 403


@pytest.mark.parametrize("headers", [
    {"Host": "dashboard.example.test"}, {"X-Forwarded-For": "127.0.0.1"},
    {"Forwarded": "for=127.0.0.1"}, {"X-Real-IP": "192.0.2.1"},
])
def test_demo_rejects_foreign_host_or_forwarded_request(client, headers):
    assert client.post("/api/v1/auth/demo", headers=headers).status_code == 404
    assert client.post("/api/v1/auth/demo").status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401


def test_remote_client_cannot_spoof_local_host(app):
    with TestClient(app, base_url="http://localhost", client=("192.0.2.9", 5000),
                    headers={"Origin": "http://localhost:5173"}) as remote:
        assert remote.post("/api/v1/auth/demo").status_code == 404


def test_simultaneous_first_logins_keep_exactly_one_identity(app):
    barrier = Barrier(2, timeout=20)

    def first_contact(name):
        with app.state.database.session_factory() as db:
            barrier.wait()
            user = upsert_telegram_user(db, TelegramMiniAppUser(id=41203, first_name=name))
            db.commit()
            return user.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(set(pool.map(first_contact, ("one", "two")))) == 1
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(TelegramUser)) == 1
        assert db.scalar(select(TelegramUser)).is_platform_admin is False


@pytest.mark.parametrize("remove", [True, False])
def test_removal_or_demotion_invalidates_open_invites_and_channel_requests(app, settings, remove):
    _, space, token = identity(app, settings, 41011, workspace=True)
    manager, _, _ = identity(app, settings, 41012)
    with app.state.database.session_factory() as db:
        m = WorkspaceMember(user_id=manager, workspace_id=space, role=WorkspaceRole.admin)
        invite = WorkspaceInvitation(workspace_id=space, role="viewer", created_by_user_id=manager,
                                     token_hash=hash_session_token("draft"), expires_at=utc_now() + timedelta(days=1))
        binding = ChannelBindingRequest(request_id=12013, workspace_id=space, requested_by_user_id=manager,
                                        expires_at=utc_now() + timedelta(minutes=5))
        db.add_all([m, invite, binding])
        db.commit()
        endpoint = f"/api/v1/workspaces/{space}/members/{m.id}"
    with session(app, settings, token) as owner:
        if remove:
            assert owner.delete(endpoint).status_code == 204
        else:
            assert owner.patch(endpoint, json={"expected_role": "admin", "role": "viewer"}).status_code == 200
            assert owner.patch(endpoint, json={"expected_role": "viewer", "role": "admin"}).status_code == 200
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceInvitation)).revoked_at is not None
        assert normalized_utc(db.scalar(select(ChannelBindingRequest)).expires_at) <= utc_now()


def test_accepted_invite_cannot_be_replayed_after_removal(app, settings):
    _, space, token = identity(app, settings, 42011, workspace=True)
    invitation_user, _, member_token = identity(app, settings, 42012)
    with session(app, settings, token) as owner, session(app, settings, member_token) as member:
        creation = owner.post(f"/api/v1/workspaces/{space}/invitations", json={"role": "viewer"})
        request = {"code": creation.json()["code"]}
        assert member.post("/api/v1/invitations/accept", json=request).status_code == 200
        assert member.post("/api/v1/invitations/accept", json=request).status_code == 200
        with app.state.database.session_factory() as db:
            member_id = db.scalar(select(WorkspaceMember.id).where(WorkspaceMember.user_id == invitation_user))
        assert owner.delete(f"/api/v1/workspaces/{space}/members/{member_id}").status_code == 204
        assert member.post("/api/v1/invitations/accept", json=request).status_code == 409
        assert member.get(f"/api/v1/workspaces/{space}").status_code == 404

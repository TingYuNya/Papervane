from datetime import timedelta

from sqlalchemy import func, select

from apps.api.app.config import Settings
from apps.api.app.db import Base, TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole
from apps.api.app.db.models import utc_now
from apps.api.app.main import create_app
from apps.api.tests.helpers import build_init_data


def login_telegram(client, settings: Settings, telegram_id: int, first_name: str):
    return client.post(
        "/api/v1/auth/telegram/mini-app",
        json={"init_data": build_init_data(settings.telegram_bot_token or "", telegram_id=telegram_id, first_name=first_name)},
    )


def test_first_login_waits_for_invitation_and_repeat_login_never_creates_workspace(client, app, settings) -> None:
    first = login_telegram(client, settings, 11001, "第一位用户")
    assert first.status_code == 200
    assert first.json()["current_workspace"] is None
    assert first.json()["workspaces"] == []
    assert first.json()["user"]["account_role"] == "pending"
    assert first.json()["user"]["is_platform_owner"] is False

    second = login_telegram(client, settings, 11001, "第一位用户")
    assert second.status_code == 200
    assert second.json()["current_workspace"] is None

    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 11001))
        assert user is not None
        assert db.scalar(select(func.count()).select_from(Workspace).where(Workspace.personal_owner_user_id == user.id)) == 0
        assert db.scalar(select(func.count()).select_from(WorkspaceMember).where(WorkspaceMember.user_id == user.id)) == 0


def test_session_cookie_is_high_entropy_and_database_only_stores_hash(client, app, settings) -> None:
    response = login_telegram(client, settings, 12001, "会话用户")
    raw_token = client.cookies.get(settings.session_cookie_name)
    assert response.status_code == 200
    assert raw_token is not None and len(raw_token) >= 64
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]

    with app.state.database.session_factory() as db:
        session = db.scalar(select(WebSession))
        assert session is not None
        import hashlib

        assert session.token_hash != raw_token
        assert session.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
        assert len(session.token_hash) == 64
        assert raw_token not in session.token_hash


def test_logout_revokes_session_and_clears_cookie(client, app, settings) -> None:
    login_telegram(client, settings, 13001, "退出用户")
    response = client.post("/api/v1/auth/logout")
    assert response.status_code == 204
    assert client.get("/api/v1/auth/me").status_code == 401
    assert settings.session_cookie_name not in client.cookies
    with app.state.database.session_factory() as db:
        session = db.scalar(select(WebSession))
        assert session is not None and session.revoked_at is not None


def test_expired_session_is_rejected(client, app, settings) -> None:
    login_telegram(client, settings, 14001, "过期用户")
    with app.state.database.session_factory() as db:
        session = db.scalar(select(WebSession))
        assert session is not None
        session.expires_at = utc_now() - timedelta(seconds=1)
        db.commit()
    assert client.get("/api/v1/auth/me").status_code == 401


def test_two_users_cannot_read_each_others_workspace(app, settings) -> None:
    from fastapi.testclient import TestClient
    from apps.api.tests.test_workspace_resources import login

    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as first_client, TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as second_client:
        first_workspace = login(first_client, settings, 15001, "甲用户")["current_workspace"]
        second_workspace = login(second_client, settings, 15002, "乙用户")["current_workspace"]
        assert first_client.get(f"/api/v1/workspaces/{first_workspace['id']}").status_code == 200
        assert first_client.get(f"/api/v1/workspaces/{second_workspace['id']}").status_code == 404
        assert second_client.get(f"/api/v1/workspaces/{first_workspace['id']}").status_code == 404
        assert second_client.get(f"/api/v1/workspaces/{second_workspace['id']}").status_code == 200


def test_demo_auth_requires_development_and_explicit_flag(tmp_path) -> None:
    from fastapi.testclient import TestClient

    for app_env, enabled, expected in [("production", True, 404), ("development", False, 404), ("development", True, 200)]:
        settings = Settings(
            app_env=app_env,
            demo_auth_enabled=enabled,
            database_url=f"sqlite:///{tmp_path / f'{app_env}-{enabled}.db'}",
            cors_origins="http://localhost:5173",
            session_cookie_secure=app_env != "development",
        )
        app = create_app(settings)
        Base.metadata.create_all(app.state.database.engine)
        with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as local_client:
            response = local_client.post("/api/v1/auth/demo")
            assert response.status_code == expected
        app.state.database.dispose()


def test_demo_login_uses_database_workspace_and_session(client, app) -> None:
    response = client.post("/api/v1/auth/demo")
    assert response.status_code == 200
    assert response.json()["current_workspace"]["role"] == WorkspaceRole.owner.value
    assert client.get("/api/v1/auth/me").status_code == 200
    assert client.get("/api/v1/workspaces").json()[0]["id"] == response.json()["current_workspace"]["id"]


def test_auth_posts_require_explicit_allowed_origin(client) -> None:
    response = client.post("/api/v1/auth/demo", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert response.json() == {"detail": "请求来源无效"}


def test_invalid_login_body_does_not_echo_init_data(client) -> None:
    sensitive_value = "sensitive-init-data-that-must-not-be-reflected"
    response = client.post("/api/v1/auth/telegram/mini-app", json={"init_data": [sensitive_value]})
    assert response.status_code == 422
    assert response.json() == {"detail": "请求格式无效"}
    assert sensitive_value not in response.text

    oversized = client.post("/api/v1/auth/telegram/mini-app", json={"init_data": "x" * 16385})
    assert oversized.status_code == 400
    assert len(oversized.text) < 200


def test_session_cookie_security_and_ttl_follow_configuration(tmp_path) -> None:
    from fastapi.testclient import TestClient

    settings = Settings(
        app_env="development",
        demo_auth_enabled=True,
        database_url=f"sqlite:///{tmp_path / 'secure-cookie.db'}",
        cors_origins="https://app.example",
        session_cookie_secure=True,
        session_cookie_samesite="strict",
        session_ttl_seconds=1234,
    )
    app = create_app(settings)
    Base.metadata.create_all(app.state.database.engine)
    with TestClient(app, base_url="https://app.example", headers={"Origin": "https://app.example"}) as local_client:
        response = local_client.post("/api/v1/auth/demo")
        cookie = response.headers["set-cookie"]
        assert response.status_code == 200
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "SameSite=strict" in cookie
        assert "Max-Age=1234" in cookie
    app.state.database.dispose()


def test_owner_username_never_grants_platform_or_workspace_access(client, app, settings):
    response = client.post('/api/v1/auth/telegram/mini-app', json={'init_data': build_init_data(
        settings.telegram_bot_token, telegram_id=19001, username='example_owner')})
    assert response.status_code == 200
    assert response.json()['user']['is_platform_owner'] is False
    assert response.json()['user']['account_role'] == 'pending'
    assert client.get('/api/v1/workspaces').json() == []
    assert client.get('/api/v1/admin/access').status_code == 403
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Workspace)) == 0


def test_existing_member_relogin_keeps_only_the_invited_workspace(client, app, settings):
    from apps.api.app.auth.service import ensure_personal_workspace
    with app.state.database.session_factory() as db:
        owner = TelegramUser(telegram_id=19002, first_name='管理员')
        member = TelegramUser(telegram_id=19003, first_name='已有成员')
        db.add_all([owner, member]); db.flush()
        space = ensure_personal_workspace(db, owner)
        db.add(WorkspaceMember(workspace_id=space.id, user_id=member.id, role=WorkspaceRole.viewer))
        db.commit()
        space_id = space.id
    for _ in range(2):
        response = login_telegram(client, settings, 19003, '已有成员')
        assert response.json()['user']['account_role'] == 'member'
        assert [(item['id'], item['role']) for item in response.json()['workspaces']] == [(space_id, 'viewer')]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Workspace)) == 1
        db.query(WorkspaceMember).filter(WorkspaceMember.user_id == member.id).delete()
        db.commit()
    assert client.get('/api/v1/auth/me').json()['current_workspace'] is None
    assert client.get(f'/api/v1/workspaces/{space_id}').status_code == 404
    assert login_telegram(client, settings, 19003, '已有成员').json()['current_workspace'] is None


def test_platform_owner_lists_and_manages_all_workspaces_without_changing_memberships(client, app, settings):
    from apps.api.tests.test_workspace_resources import login
    first = login(client, settings, 19004)
    second = login(client, settings, 19005)
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, first['user']['id']).is_platform_admin = True
        before = [(m.id, m.user_id, m.workspace_id, m.role) for m in db.scalars(select(WorkspaceMember).order_by(WorkspaceMember.id))]
        db.commit()
    owner = login_telegram(client, settings, 19004, '平台所有者').json()
    assert owner['user']['account_role'] == 'owner'
    assert owner['user']['is_platform_owner'] is True
    assert {item['id'] for item in owner['workspaces']} == {first['current_workspace']['id'], second['current_workspace']['id']}
    other = second['current_workspace']['id']
    assert client.patch(f'/api/v1/workspaces/{other}/settings', json={'name': '由平台管理'}).status_code == 200
    with app.state.database.session_factory() as db:
        assert [(m.id, m.user_id, m.workspace_id, m.role) for m in db.scalars(select(WorkspaceMember).order_by(WorkspaceMember.id))] == before

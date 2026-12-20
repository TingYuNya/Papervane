from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import func, select

from apps.api.app.db import AuditLog, TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole
from apps.api.tests.helpers import build_init_data
from scripts import bootstrap_owner as bootstrap


@pytest.fixture
def environment(app, settings, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setenv("PAPERVANE_OWNER_TELEGRAM_ID", "97001")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    return app.state.database.session_factory


def telegram_login(client, settings, telegram_id):
    data = build_init_data(settings.telegram_bot_token, telegram_id=telegram_id, first_name="测试所有者")
    result = client.post("/api/v1/auth/telegram/mini-app", json={"init_data": data})
    assert result.status_code == 200
    return result.json()


def test_cli_is_explicit_and_cannot_be_claimed_by_first_login(environment, client, settings, capsys):
    assert bootstrap.main([]) == 2
    for telegram_id in [97002, 97001]:
        account = telegram_login(client, settings, telegram_id)
        assert not account["user"]["is_platform_admin"] and not account["workspaces"]
    assert bootstrap.main(["--confirm"]) == 0
    assert client.get("/api/v1/auth/me").status_code == 401
    account = telegram_login(client, settings, 97001)
    assert account["user"]["is_platform_owner"]
    assert account["current_workspace"]["role"] == "owner"
    assert client.get("/api/v1/admin/access").status_code == 200
    assert bootstrap.main(["--confirm"]) == 0
    assert client.get("/api/v1/auth/me").status_code == 200
    assert not telegram_login(client, settings, 97002)["workspaces"]
    captured = capsys.readouterr()
    assert "97001" not in captured.out + captured.err
    with environment() as db:
        assert db.scalar(select(func.count()).select_from(Workspace)) == 1
        assert db.scalar(select(WorkspaceMember)).role == WorkspaceRole.owner
        assert len(db.scalars(select(AuditLog).where(AuditLog.action == "platform.owner_bootstrapped")).all()) == 1


@pytest.mark.parametrize("bad_id", ["", "-123", "0", "1.0", "002", "９７００１", "someone", str(2**52)])
def test_rejects_invalid_owner_before_writing(environment, monkeypatch, bad_id):
    monkeypatch.setenv("PAPERVANE_OWNER_TELEGRAM_ID", bad_id)
    assert bootstrap.main(["--confirm"]) == 1
    with environment() as db:
        assert db.scalar(select(TelegramUser)) is None


def test_refuses_demo_settings_and_history(environment, client, settings, monkeypatch):
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "true")
    assert bootstrap.main(["--confirm"]) == 1
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    monkeypatch.setenv("DEMO_TELEGRAM_USER_ID", "97001")
    assert bootstrap.main(["--confirm"]) == 1
    monkeypatch.setenv("DEMO_TELEGRAM_USER_ID", "97002")
    telegram_login(client, settings, 97001)
    with environment.begin() as db:
        db.scalar(select(WebSession)).is_demo = True
    assert bootstrap.main(["--confirm"]) == 1
    with environment() as db:
        assert not db.scalar(select(TelegramUser)).is_platform_admin
        assert db.scalar(select(Workspace)) is None


def test_missing_or_invalid_database_does_not_disclose_configuration(environment, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL")
    assert bootstrap.main(["--confirm"]) == 1
    monkeypatch.setenv("DATABASE_URL", "invalid-scheme://private-database")
    assert bootstrap.main(["--confirm"]) == 1
    captured = capsys.readouterr()
    assert "private-database" not in captured.out + captured.err


def test_concurrent_owner_creation_stays_unique_and_cannot_replace_owner(environment, monkeypatch):
    barrier = Barrier(2)

    def run(telegram_id):
        settings = bootstrap.BootstrapSettings(papervane_owner_telegram_id=str(telegram_id))
        barrier.wait(timeout=5)
        try:
            with environment.begin() as db:
                return bootstrap.bootstrap_owner(db, settings)
        except bootstrap.BootstrapError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, [97001, 97002])) == [False, True]
    with environment() as db:
        accounts = db.scalars(select(TelegramUser)).all()
        assert len(accounts) == 1 and accounts[0].is_platform_admin
        assert db.scalar(select(Workspace)).personal_owner_user_id == accounts[0].id
    monkeypatch.setenv("PAPERVANE_OWNER_TELEGRAM_ID", "97003")
    assert bootstrap.main(["--confirm"]) == 1


def test_bootstrap_is_atomic_on_failure(environment, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(bootstrap, "add_audit_log", fail)
    assert bootstrap.main(["--confirm"]) == 1
    with environment() as db:
        assert db.scalar(select(TelegramUser)) is None
        assert db.scalar(select(Workspace)) is None

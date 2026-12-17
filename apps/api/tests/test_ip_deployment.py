from pathlib import Path

import pytest

from infra.deploy.validate_ip_env import validate


ROOT = Path(__file__).parents[3]


def test_ip_compose_exposes_only_loopback_web_port() -> None:
    compose = (ROOT / "docker-compose.ip.yml").read_text()

    assert '"${WEB_BIND_HOST:-127.0.0.1}:${WEB_PORT:-8080}:80"' in compose
    assert "--reload" not in compose
    assert compose.count("ports:") == 1
    assert "REDIS_PASSWORD" in compose
    assert "POSTGRES_PASSWORD" in compose
    assert '"http://127.0.0.1/"' in compose
    assert "TELEGRAM_SHARED_WORKSPACE_OWNER_ID" in compose


def test_ip_env_rejects_public_demo_login() -> None:
    with pytest.raises(ValueError, match="回环地址"):
        validate(
            {
                "WEB_BIND_HOST": "0.0.0.0",
                "DEMO_AUTH_ENABLED": "true",
                "VITE_DEMO_AUTH": "true",
                "SESSION_COOKIE_SECURE": "false",
                "POSTGRES_PASSWORD": "db_password_1234567890123456",
                "REDIS_PASSWORD": "redis_password_1234567890123",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "X_API_BEARER_TOKEN": "x-token",
                "CREDENTIAL_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            }
        )


def test_ip_env_requires_url_safe_database_passwords() -> None:
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        validate(
            {
                "WEB_BIND_HOST": "127.0.0.1",
                "DEMO_AUTH_ENABLED": "true",
                "VITE_DEMO_AUTH": "true",
                "SESSION_COOKIE_SECURE": "false",
                "POSTGRES_PASSWORD": "unsafe@password",
                "REDIS_PASSWORD": "redis_password_1234567890123",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "X_API_BEARER_TOKEN": "x-token",
                "CREDENTIAL_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            }
        )


def test_ip_env_requires_real_demo_telegram_user() -> None:
    with pytest.raises(ValueError, match="DEMO_TELEGRAM_USER_ID"):
        validate(
            {
                "WEB_BIND_HOST": "127.0.0.1",
                "DEMO_AUTH_ENABLED": "true",
                "VITE_DEMO_AUTH": "true",
                "SESSION_COOKIE_SECURE": "false",
                "POSTGRES_PASSWORD": "db_password_1234567890123456",
                "REDIS_PASSWORD": "redis_password_1234567890123",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "X_API_BEARER_TOKEN": "x-token",
                "CREDENTIAL_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            }
        )


def test_ip_env_rejects_invalid_shared_workspace_owner() -> None:
    with pytest.raises(ValueError, match="TELEGRAM_SHARED_WORKSPACE_OWNER_ID"):
        validate(
            {
                "WEB_BIND_HOST": "127.0.0.1",
                "DEMO_AUTH_ENABLED": "false",
                "VITE_DEMO_AUTH": "false",
                "SESSION_COOKIE_SECURE": "false",
                "POSTGRES_PASSWORD": "db_password_1234567890123456",
                "REDIS_PASSWORD": "redis_password_1234567890123",
                "TELEGRAM_BOT_TOKEN": "bot-token",
                "X_API_BEARER_TOKEN": "x-token",
                "CREDENTIAL_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                "TELEGRAM_SHARED_WORKSPACE_OWNER_ID": "not-a-telegram-id",
            }
        )


def test_sqlite_backup_creates_private_consistent_copy(tmp_path) -> None:
    import sqlite3

    from infra.deploy.backup_sqlite import backup

    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO records (value) VALUES ('ok')")
        connection.commit()

    backup(source, target)

    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT value FROM records").fetchone() == ("ok",)
    assert target.stat().st_mode & 0o777 == 0o600


def test_ip_env_requires_workspace_encryption_even_with_global_x_token():
    with pytest.raises(ValueError, match="CREDENTIAL_ENCRYPTION_KEY"):
        validate({"POSTGRES_PASSWORD": "db_password_1234567890123456",
                  "REDIS_PASSWORD": "redis_password_1234567890123",
                  "TELEGRAM_BOT_TOKEN": "bot-token", "X_API_BEARER_TOKEN": "x-token"})


def test_ip_env_accepts_workspace_credentials_without_global_x_token():
    validate({"POSTGRES_PASSWORD": "db_password_1234567890123456",
              "REDIS_PASSWORD": "redis_password_1234567890123",
              "TELEGRAM_BOT_TOKEN": "bot-token",
              "CREDENTIAL_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="})

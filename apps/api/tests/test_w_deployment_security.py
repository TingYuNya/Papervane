"""Offline deployment checks. All sensitive-shaped values are ephemeral."""
from pathlib import Path
import re
import secrets
import sqlite3
import sys

from cryptography.fernet import Fernet
from pydantic import ValidationError
import pytest
import yaml

from apps.api.app.config import Settings
from infra.deploy import backup_sqlite
from infra.deploy.validate_ip_env import _check_rendered, read_env, validate
from infra.docker.check_capture import check as check_capture


ROOT = Path(__file__).parents[3]


def _server():
    return {
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "REDIS_PASSWORD": secrets.token_urlsafe(32),
        "TELEGRAM_BOT_TOKEN": "123:" + secrets.token_urlsafe(24),
        "CREDENTIAL_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }


@pytest.mark.parametrize("example", [".env.example", ".env.ip.example"])
def test_empty_templates_apply_defaults_and_keep_demo_off(example):
    template = ROOT / example
    lines = template.read_text().splitlines()
    assert all(re.fullmatch("[A-Z][A-Z0-9_]*=", line) for line in lines)
    assert len(lines) == len(set(lines))
    assert {"COLLECTOR_SOURCE_TIMEOUT_SECONDS=", "DELIVERY_TASK_TIMEOUT_SECONDS=",
            "PAPERVANE_OWNER_TELEGRAM_ID="}.issubset(lines)
    settings = Settings(_env_file=template)
    assert settings == Settings(_env_file=None)
    assert not settings.demo_auth_available
    assert settings.api_host == "127.0.0.1"
    assert (settings.collector_source_timeout_seconds, settings.delivery_task_timeout_seconds) == (75, 180)
    if example == ".env.ip.example":
        validate({**read_env(template), **_server()})


@pytest.mark.parametrize("field,maximum", [
    ("delivery_task_timeout_seconds", 1800), ("collector_source_timeout_seconds", 600)
])
def test_operation_timeouts_are_bounded(field, maximum):
    for value in (0, maximum + 1):
        with pytest.raises(ValidationError):
            Settings(**{field: value})
    for value in (1, maximum):
        assert getattr(Settings(**{field: value}, delivery_worker_reclaim_idle_ms=1000), field) == value


def test_login_secret_does_not_appear_in_repr_or_configuration_trace():
    value = secrets.token_urlsafe()
    settings = Settings(telegram_bot_token=value, x_api_bearer_token=value, credential_encryption_key=value,
                        database_url=f"postgresql+psycopg://user:{value}@db/test", redis_url=f"redis://:{value}@redis/0",
                        x_rss_url_template="https://rss.example/{username}?k="+value)
    assert value not in repr(settings) and value not in str(settings)
    with pytest.raises(ValidationError) as exc:
        Settings(telegram_login_client_secret=value)
    assert value not in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        Settings(cors_origins="https://user:" + value + "@example.org")
    assert value not in str(exc.value)
    for field, raw in (("database_url", value), ("redis_url", "redis://host:" + value),
                       ("fxtwitter_api_base_url", "https://[" + value + "]/")):
        with pytest.raises(ValidationError) as exc:
            Settings(**{field: raw})
        assert value not in str(exc.value)


def test_origins_normalize_for_browser_and_callback():
    settings = Settings(
        app_env="production", session_cookie_secure=True, cors_origins="https://EXAMPLE.org:443/,https://example.org",
        telegram_login_client_id="123", telegram_login_client_secret=secrets.token_urlsafe(),
        telegram_login_redirect_uri="https://example.org/api/v1/auth/telegram/browser/callback",
    )
    assert settings.allowed_origins == ["https://example.org"]
    assert settings.telegram_login_available


@pytest.mark.parametrize("origin", [
    "https://user@example.org", "https://example.org:65536", "https://example.org:",
    "https://*.example.org", "http://example.org", "https://example.org/path",
    "https://example.org?a=b", "https://example.org#fragment", "https://127.1",
])
def test_production_rejects_ambiguous_or_insecure_origins(origin):
    with pytest.raises(ValidationError):
        Settings(app_env="production", session_cookie_secure=True, cors_origins=origin)


@pytest.mark.parametrize("options", [
    {"api_host": "0.0.0.0"}, {"api_host": "::"},
    {"cors_origins": "http://localhost:5173,https://example.org"},
    {"app_env": "production", "session_cookie_secure": True},
    {"app_env": "tunnel"},
])
def test_demo_requires_development_and_exclusively_loopback_hosts(options):
    assert not Settings(demo_auth_enabled=True, **options).demo_auth_available
    assert Settings(demo_auth_enabled=True, api_host="::1", cors_origins="http://[::1]:8080").demo_auth_available


@pytest.mark.parametrize("key", ["VITE_DEMO_AUTH", "DEMO_AUTH_ENABLED"])
@pytest.mark.parametrize("value", ["1", "on", "yes", "true", "TRUE", "unexpected"])
def test_server_refuses_any_demo_opt_in(key, value):
    with pytest.raises(ValueError, match=key):
        validate({**_server(), key: value, "DEMO_TELEGRAM_USER_ID": "12345"})


@pytest.mark.parametrize("value", ["", "example.org:80", "https://example.org", "127.0.0.1",
                                    "*.example.net", "example.com\nbad", "localhost"])
def test_tls_domain_must_be_explicit_dns_name(value):
    with pytest.raises(ValueError, match="SITE_DOMAIN"):
        validate({**_server(), "SITE_DOMAIN": value}, https=True)


def test_rendered_production_settings_and_shell_override_detection():
    values = {**_server(), "SITE_DOMAIN": "relay.example.org"}
    validate(values, https=True)
    services = {
        "bot": {"environment": dict(values)},
        "api": {"environment": {**values, "APP_ENV": "production", "SESSION_COOKIE_SECURE": "true",
                                "CORS_ORIGINS": "https://relay.example.org"}},
        "postgres": {"environment": {}}, "redis": {"environment": {}},
        "web": {"ports": [{"host_ip": "127.0.0.1", "published": "8080"}]},
        "caddy": {"environment": {"SITE_DOMAIN": values["SITE_DOMAIN"]}}
    }
    _check_rendered({"services": services}, values, True)
    services["api"]["environment"]["SESSION_COOKIE_SECURE"] = "false"
    with pytest.raises(ValueError, match="SESSION_COOKIE_SECURE"):
        _check_rendered({"services": services}, values, True)
    services["api"]["environment"]["SESSION_COOKIE_SECURE"] = "true"
    services["postgres"]["environment"]["POSTGRES_PASSWORD"] = secrets.token_urlsafe()
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        _check_rendered({"services": services}, values, True)


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.ip.yml"])
def test_compose_isolates_secrets_and_uses_consistent_queue(compose):
    services = yaml.safe_load((ROOT / compose).read_text())["services"]
    assert services["notifications"]["profiles"] == ["notifications"]
    assert services["notifications"]["restart"] == "unless-stopped"
    for name in ("web", "api"):
        assert services[name]["profiles"] == ["web"]
    for name, service in services.items():
        env = service.get("environment", {})
        if name in {"collector", "api", "worker", "notifications", "bot"}:
            for key in ("DELIVERY_QUEUE_STREAM", "DELIVERY_WORKER_GROUP", "REDIS_URL"):
                assert env[key] == services["worker"]["environment"][key]
        assert ("CREDENTIAL_ENCRYPTION_KEY" in env) == (name in {"collector", "api", "bot"})
        assert ("X_API_BEARER_TOKEN" in env) == (name in {"api", "notifications", "bot"})
        assert ("PAPERVANE_OWNER_TELEGRAM_ID" in env) == (name == "bootstrap")
        assert ("PAPERVANE_WORKSPACE_TOKENS" in env) == (name == "bot")
        for key in ("TELEGRAM_REQUIRED_CHANNEL_ID", "TELEGRAM_REQUIRED_GROUP_ID",
                    "TELEGRAM_REQUIRED_CHANNEL_URL", "TELEGRAM_REQUIRED_GROUP_URL"):
            assert (key in env) == (name == "bot")
        assert ("TELEGRAM_LOGIN_CLIENT_SECRET" in env) == (name == "api")
        assert ("TELEGRAM_BOT_TOKEN" in env) == (name in {"api", "bot", "worker", "notifications"})
        assert ("TELEGRAM_BOT_USERNAME" in env) == (name in {"api", "bot", "worker"})
        if "profiles" not in service:
            assert not service.get("ports")
    bot, api = services["bot"], services["api"]
    assert {"postgres", "redis"} <= bot["depends_on"].keys()
    for service in (bot, api, services["worker"]):
        assert "delivery_media_cache:/var/cache/relaydesk-media" in service["volumes"]
        assert service["environment"]["MEDIA_CACHE_DIR"] == "/var/cache/relaydesk-media/content"
    for key, value in api["environment"].items():
        if key.startswith(("TELEGRAM_LOGIN_", "TELEGRAM_WEB_APP_", "TELEGRAM_INIT_DATA_")):
            assert key not in bot["environment"]
        elif key not in {"APP_ENV", "CORS_ORIGINS", "SESSION_COOKIE_SECURE"}:
            assert bot["environment"][key] == value
    assert "COLLECTOR_SOURCE_TIMEOUT_SECONDS" in services["collector"]["environment"]
    assert "DELIVERY_TASK_TIMEOUT_SECONDS" in services["worker"]["environment"]
    assert "--no-access-log" in api["command"]
    assert api["environment"]["DEMO_AUTH_ENABLED"] == "false"
    assert services["web"]["ports"][0].startswith("127.0.0.1:")


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.ip.yml"])
def test_only_delivery_services_build_the_browser_and_keep_container_isolation(compose):
    config = yaml.safe_load((ROOT / compose).read_text())
    assert "delivery_media_cache" in config["volumes"]
    for name, service in config["services"].items():
        build = service.get("build", {})
        if name not in {"bot", "worker", "api"}:
            assert build.get("target") != "capture"
            continue
        assert build["dockerfile"] == "infra/docker/python.Dockerfile"
        assert build["target"] == "capture"
        assert service["init"] is True
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert not service.get("privileged") and not service.get("cap_add")
        assert not service.get("user") and service.get("ipc") != "host"
        assert not any("docker.sock" in volume for volume in service["volumes"])


def test_browser_image_has_private_writable_cache_and_non_root_user():
    dockerfile = (ROOT / "infra/docker/python.Dockerfile").read_text()
    base, capture = dockerfile.split("FROM dependencies AS capture")
    assert "playwright" not in (ROOT / "requirements.txt").read_text().lower()
    assert "pip install --no-cache-dir playwright" not in base
    assert re.search(r"playwright==\d+\.\d+\.\d+\s", capture)
    assert "playwright install --with-deps --only-shell chromium" in capture
    assert "fonts-noto-cjk" in capture
    assert "install -d -m 0700 -o delivery -g delivery /var/cache/relaydesk-media/content" in capture
    assert "useradd --uid 10001 --gid delivery" in capture
    assert "USER 10001:10001" in capture
    assert capture.rstrip().endswith("FROM application AS runtime")


def test_offline_browser_probe_rejects_root_missing_cache_and_missing_driver(tmp_path, monkeypatch):
    monkeypatch.setattr("os.geteuid", lambda: 0, raising=False)
    with pytest.raises(SystemExit, match="非 root"):
        check_capture(tmp_path)
    monkeypatch.setattr("os.geteuid", lambda: 10001)
    with pytest.raises(SystemExit, match="媒体缓存无法写入"):
        check_capture(tmp_path / "missing")
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(SystemExit, match="离线截图失败"):
        check_capture(tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("key,bad", [
    ("OPERATIONAL_ALERTS_RECIPIENT_IDS", "123,,456"), ("OPERATIONAL_ALERTS_RECIPIENT_IDS", "-1001"),
    ("OPERATIONAL_ALERTS_RECIPIENT_IDS", ",".join(str(i) for i in range(1, 102))),
    ("OPERATIONAL_ALERTS_ENABLED", "typo"), ("CHANNEL_ALERTS_ENABLED", "typo"),
    ("OPERATIONAL_ALERTS_INTERVAL_SECONDS", "4"), ("OPERATIONAL_ALERTS_BATCH_SIZE", "101"),
    ("TELEGRAM_POLL_TIMEOUT_SECONDS", "0"), ("X_POLL_INTERVAL_SECONDS", "0"),
    ("X_POLL_SOURCE_DELAY_SECONDS", "NaN"), ("X_USAGE_CREDIT_WARNING_USD", "-1"),
    ("X_USAGE_TWEET_WARNING_PERCENT", "101"), ("SESSION_COOKIE_NAME", "bad name"),
    ("FXTWITTER_API_BASE_URL", "http://example.org"), ("FXTWITTER_API_BASE_URL", "https://localhost"),
    ("FXTWITTER_API_BASE_URL", "https://10.0.0.1"), ("X_RSS_URL_TEMPLATE", "http://[invalid/{username}"),
    ("X_RSS_URL_TEMPLATE", "https://metadata.google.internal/{username}"),
    ("X_RSS_URL_TEMPLATE", "http://rss:70000/{username}"), ("X_RSS_URL_TEMPLATE", "http://rss/../{username}"),
])
def test_server_checks_reject_invalid_runtime_values_before_startup(key, bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{key.lower(): bad})
    with pytest.raises(ValueError, match=key):
        validate({**_server(), key: bad})


def test_preflight_missing_dependencies_and_invalid_provider_errors_hide_input():
    values = _server()
    with pytest.raises(ValueError, match="OPERATIONAL_ALERTS_RECIPIENT_IDS"):
        validate({**values, "OPERATIONAL_ALERTS_ENABLED": "true"})
    with pytest.raises(ValueError, match="X_API_BEARER_TOKEN"):
        validate({**values, "X_USAGE_ENABLED": "true"})
    validate({**values, "OPERATIONAL_ALERTS_ENABLED": "true", "CHANNEL_ALERTS_ENABLED": "true"})
    validate({**values, "OPERATIONAL_ALERTS_ENABLED": "yes", "OPERATIONAL_ALERTS_RECIPIENT_IDS": "51, 52"})
    secret = secrets.token_urlsafe()
    with pytest.raises(ValueError, match="FXTWITTER_API_BASE_URL") as exc:
        validate({**values, "FXTWITTER_API_BASE_URL": f"https://[{secret}]/"})
    assert secret not in str(exc.value)


def test_preflight_validates_worker_options_after_compose_substitution():
    values = _server()
    services = {"bot": {"environment": values}, "worker": {"environment": {"DELIVERY_WORKER_BLOCK_MS": "0"}},
                "postgres": {"environment": {}}, "redis": {"environment": {}}}
    with pytest.raises(ValueError, match="DELIVERY_WORKER_BLOCK_MS"):
        _check_rendered({"services": services}, values, False)
    services["worker"]["environment"] = {"CHANNEL_ALERTS_ENABLED": "true"}
    with pytest.raises(ValueError, match="CHANNEL_ALERTS_ENABLED"):
        _check_rendered({"services": services}, values, False)


def test_sqlite_backup_preserves_wal_and_never_replaces_target(tmp_path):
    source, target = tmp_path / "live.db", tmp_path / "copy.db"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE entries (name TEXT)")
        db.execute("INSERT INTO entries VALUES ('new')")
        db.commit()
        backup_sqlite.backup(source, target)
    with sqlite3.connect(target) as copied:
        assert copied.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert copied.execute("SELECT name FROM entries").fetchall() == [("new",)]
    link = tmp_path / "symlink.db"
    link.symlink_to(target)
    before = target.read_bytes()
    for existing in (source, target, link):
        with pytest.raises(FileExistsError):
            backup_sqlite.backup(source, existing)
    assert target.read_bytes() == before


def test_sqlite_snapshot_timeout_or_failure_does_not_publish(tmp_path, monkeypatch):
    source = tmp_path / "live.db"
    destination = tmp_path / "copy.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE entries (name TEXT)")
        with pytest.raises(TimeoutError):
            backup_sqlite.copy_snapshot(db, tmp_path / "scratch.db", timeout=0)
    def interrupted(source, target):
        raise OSError("interrupted")
    monkeypatch.setattr(backup_sqlite, "copy_snapshot", interrupted)
    with pytest.raises(OSError):
        backup_sqlite.backup(source, destination)
    assert not destination.exists()
    assert list(tmp_path.glob(".sqlite-backup-*")) == []

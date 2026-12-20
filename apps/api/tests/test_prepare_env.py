import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from infra.deploy.prepare_env import create_env
from infra.deploy.validate_ip_env import _check_rendered, parse_workspace_tokens, read_env, validate

pytestmark = pytest.mark.skipif(os.name != "posix", reason="server-side POSIX setup")


def template(root):
    shutil.copyfile(Path(__file__).parents[3] / ".env.ip.example", root / ".env.ip.example")
    return {"domain": "demo.example.org", "bot": "@sample_test_bot",
            "token": f"{secrets.randbelow(100000) + 1}:{secrets.token_urlsafe(32)}"}


@pytest.mark.parametrize(("key", "value"), [
    ("TELEGRAM_WEB_APP_URL", "https://other.example.org"),
    ("TELEGRAM_WEB_APP_URL", "http://demo.example.org"),
    ("X_COLLECTOR_PROVIDER", "other"),
    ("X_RSS_URL_TEMPLATE", "https://example.org/rss"),
    ("X_RSS_URL_TEMPLATE", "https://{username}.example.org/rss"),
    ("X_RSS_URL_TEMPLATE", "https://username@example.org/{username}"),
])
def test_server_refuses_unexpected_login_destination_or_source(tmp_path, key, value):
    create_env(tmp_path, **template(tmp_path))
    values = read_env(tmp_path / ".env.ip")
    with pytest.raises(ValueError, match=key):
        validate({**values, key: value}, https=True)
    validate({**values, "X_RSS_URL_TEMPLATE": "http://rss-bridge:8080/{username}/rss"}, https=True)


@pytest.mark.parametrize("key", ["PAPERVANE_OWNER_TELEGRAM_ID", "TELEGRAM_BOT_TOKEN", "X_COLLECTOR_PROVIDER",
                                 "PAPERVANE_WORKSPACE_TOKENS", "OPERATIONAL_ALERTS_ENABLED",
                                 "OPERATIONAL_ALERTS_RECIPIENT_IDS", "POSTGRES_DB", "X_USAGE_ENABLED"])
def test_parent_process_cannot_silently_change_the_owner_bot_or_billing(tmp_path, key):
    create_env(tmp_path, **template(tmp_path))
    variable = {"PAPERVANE_OWNER_TELEGRAM_ID": "50001",
                "PAPERVANE_WORKSPACE_TOKENS": json.dumps({str(uuid4()): secrets.token_urlsafe()}),
                "OPERATIONAL_ALERTS_ENABLED": "true", "OPERATIONAL_ALERTS_RECIPIENT_IDS": "80001",
                "POSTGRES_DB": "unexpected_database", "X_USAGE_ENABLED": "true",
                "TELEGRAM_BOT_TOKEN": "50001:" + secrets.token_urlsafe(32),
                "X_COLLECTOR_PROVIDER": "x_api"}[key]
    command = [sys.executable, "-m", "infra.deploy.validate_ip_env", str(tmp_path / ".env.ip"), "--https"]
    result = subprocess.run(command, capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], key: variable, "PYTHONUTF8": "1"}, timeout=20)
    assert result.returncode != 0 and key in result.stderr
    assert variable not in result.stderr + result.stdout


def test_server_setup_confidential_and_never_replaces_keys(tmp_path, capsys):
    fields = template(tmp_path)
    create_env(tmp_path, **fields)
    dest = tmp_path / ".env.ip"
    assert dest.stat().st_mode & 0o777 == 0o600
    values = read_env(dest)
    validate(values, https=True)
    assert values["TELEGRAM_WEB_APP_URL"] == "https://demo.example.org"
    assert values["TELEGRAM_BOT_USERNAME"] == "sample_test_bot"
    assert not values["X_API_BEARER_TOKEN"] and not values["PAPERVANE_OWNER_TELEGRAM_ID"]
    assert len({values[k] for k in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "CREDENTIAL_ENCRYPTION_KEY")}) == 3
    Fernet(values["CREDENTIAL_ENCRYPTION_KEY"])
    with pytest.raises(FileExistsError):
        create_env(tmp_path, **fields)
    assert read_env(dest) == values
    assert not any(capsys.readouterr())


@pytest.mark.parametrize("key,bad", [("domain", "http://example.org"), ("token", "invalid"),
                                     ("bot", "bad\nsetting"), ("owner", "-1")])
def test_rejects_unsafe_inputs_before_creating_configuration(tmp_path, key, bad):
    fields = template(tmp_path)
    fields[key] = bad
    with pytest.raises(ValueError) as exc:
        create_env(tmp_path, **fields)
    assert fields["token"] not in str(exc.value)
    assert not (tmp_path / ".env.ip").exists()


def test_setup_refuses_symlink_or_nonblank_template(tmp_path):
    fields = template(tmp_path)
    (tmp_path / ".env.ip").symlink_to(tmp_path / "wrong")
    with pytest.raises(FileExistsError):
        create_env(tmp_path, **fields)
    assert not (tmp_path / "wrong").exists()
    (tmp_path / ".env.ip.example").write_text("VAR=unexpected\n")
    with pytest.raises(ValueError, match="非空"):
        create_env(tmp_path, **fields)


def test_no_domain_is_required_and_bot_rejects_unexpected_web_or_secret_sharing(tmp_path):
    fields = template(tmp_path)
    del fields["domain"]
    create_env(tmp_path, **fields)
    values = read_env(tmp_path / ".env.ip")
    assert not values["TELEGRAM_WEB_APP_URL"] and not values["SITE_DOMAIN"]
    key = "PAPERVANE_WORKSPACE_TOKENS"
    assert values[key] == ""
    workspace, token = str(uuid4()), secrets.token_urlsafe(32)
    raw = json.dumps({workspace.upper(): token})
    assert parse_workspace_tokens(f"'{raw}'") == {workspace: token}
    values[key] = raw
    validate(values)
    bot = {k: values[k] for k in ("TELEGRAM_BOT_TOKEN", "CREDENTIAL_ENCRYPTION_KEY", key)}
    services = {
        "bot": {"environment": bot},
        "postgres": {"environment": {"POSTGRES_PASSWORD": values["POSTGRES_PASSWORD"]}},
        "redis": {"environment": {"REDIS_PASSWORD": values["REDIS_PASSWORD"]}},
    }
    _check_rendered({"services": services}, values, False)
    for override in ({"api": {}}, {"web": {}}, {"caddy": {}}, {"worker": {"ports": [{"published": "8080"}]}},
                     {"collector": {"environment": {key: raw}}},
                     {"bot": {"environment": {**bot, "TELEGRAM_LOGIN_CLIENT_SECRET": token}}},
                     {"bot": {"environment": {**bot, key: ""}}}):
        with pytest.raises(ValueError) as exc:
            _check_rendered({"services": {**services, **override}}, values, False)
        assert token not in str(exc.value)


def test_workspace_token_mapping_refuses_invalid_or_duplicate_keys_without_disclosing_values():
    workspace, token = str(uuid4()), secrets.token_urlsafe(32)
    assert parse_workspace_tokens(" ") == {}
    for raw in (
        token, "null", "[]", json.dumps({token: token}),
        json.dumps({workspace: token, str(uuid4()): token}),
        f'{{"{workspace}":"{token}","{workspace.upper()}":"{token}"}}',
        *(json.dumps({workspace: value}) for value in ("", " ", "a b", "a\nb", "非", "x" * 4097, 1, True, {})),
    ):
        with pytest.raises(ValueError, match="PAPERVANE_WORKSPACE_TOKENS") as exc:
            parse_workspace_tokens(raw)
        assert token not in str(exc.value)


@pytest.mark.parametrize("action,enabled", [("", False), ("--start", False), ("--start", True),
                                             ("--confirm-owner", True), ("--check", False)])
def test_deploy_requires_explicit_start_and_controls_only_notifications(tmp_path, action, enabled):
    fields = template(tmp_path)
    fields.pop("domain")
    create_env(tmp_path, **fields, owner="80101",
               requirements={"TELEGRAM_REQUIRED_CHANNEL_ID": "-100201", "TELEGRAM_REQUIRED_GROUP_ID": "-100202"})
    path = tmp_path / ".env.ip"
    if enabled:
        path.write_text(path.read_text().replace("OPERATIONAL_ALERTS_ENABLED=", "OPERATIONAL_ALERTS_ENABLED=true")
                        .replace("CHANNEL_ALERTS_ENABLED=", "CHANNEL_ALERTS_ENABLED=true"))
    # A local CLI double renders only the fields under test, never connects to Docker.
    docker = tmp_path / "docker"
    docker.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from infra.deploy.validate_ip_env import read_env
args = sys.argv[1:]
if args[-3:] == ["config", "--format", "json"]:
    env = read_env(Path(args[args.index("--env-file") + 1]))
    bot = {key: env[key] for key in ("TELEGRAM_BOT_TOKEN", "CREDENTIAL_ENCRYPTION_KEY",
                                     "OPERATIONAL_ALERTS_ENABLED", "CHANNEL_ALERTS_ENABLED")}
    required = {k: v for k, v in env.items() if k.startswith("TELEGRAM_REQUIRED_")}
    services = {"bot": {"environment": {**bot, **required}}, "notifications": {"environment": bot},
                "postgres": {"environment": {"POSTGRES_PASSWORD": env["POSTGRES_PASSWORD"]}},
                "redis": {"environment": {"REDIS_PASSWORD": env["REDIS_PASSWORD"]}}}
    print(json.dumps({"services": services}))
else:
    with open(os.environ["TRACE"], "a") as output:
        print(" ".join(args), file=output)
''')
    docker.chmod(0o700)
    trace = tmp_path / "calls"
    command = ["sh", "infra/deploy/deploy-ip.sh", str(path)] + ([action] if action else [])
    result = subprocess.run(command, env={
        "PATH": os.pathsep.join((str(tmp_path), str(Path(sys.executable).parent), os.environ["PATH"])),
        "PYTHONPATH": str(Path.cwd()), "START_RUNTIME": "true", "TRACE": str(trace),
    }, capture_output=True, text=True, timeout=20)
    assert fields["token"] not in result.stderr + result.stdout
    assert result.returncode == 0, result.stderr
    assert "服务器部署配置检查通过" in result.stdout
    calls = trace.read_text().splitlines() if trace.exists() else []
    started = [line.split(" up -d ")[-1] for line in calls if " up -d " in line]
    stopped = [line.split(" stop ")[-1] for line in calls if " stop " in line]
    if action == "--start":
        assert started == ["postgres redis", "bot collector worker" + (" notifications" if enabled else "")]
        assert stopped == ([] if enabled else ["notifications"])
    elif not action:
        assert started == ["postgres redis"] and not stopped
        assert any(line.endswith("alembic upgrade head") for line in calls)
    else:
        assert not started and not stopped
        assert len(calls) == int(action == "--confirm-owner")

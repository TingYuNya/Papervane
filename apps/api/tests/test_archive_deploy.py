"""Verify the standalone archive deployment without Docker or private configuration."""
from pathlib import Path

import yaml

from apps.archive.__main__ import DATA as ARCHIVE_DIR

ROOT = Path(__file__).resolve().parents[3]
DATA = "/var/cache/relaydesk-media/content"


def test_archive_compose_is_independent_and_has_no_inbound_ports():
    compose = yaml.safe_load((ROOT / "docker-compose.archive.yml").read_text())
    assert compose["name"] == "papervane-archive"
    assert set(compose["services"]) == {"archive"}
    service = compose["services"]["archive"]
    assert service["env_file"] == ".env.archive"
    assert not service.keys() & {
        "environment", "ports", "expose", "depends_on", "networks", "network_mode",
        "privileged", "cap_add", "entrypoint", "command",
    }
    assert service["user"] == "10001:10001"
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service["restart"] == "unless-stopped"
    assert str(ARCHIVE_DIR) == DATA
    assert service["volumes"] == [f"archive-data:{DATA}"]
    assert compose["volumes"] == {"archive-data": {}}


def test_archive_image_uses_writable_volume_and_module_entrypoint():
    compose = yaml.safe_load((ROOT / "docker-compose.archive.yml").read_text())
    build = compose["services"]["archive"]["build"]
    assert build == {
        "context": ".", "dockerfile": "infra/docker/python.Dockerfile", "target": "archive",
    }
    dockerfile = (ROOT / build["dockerfile"]).read_text()
    capture = dockerfile.split("FROM dependencies AS capture")[1].split("FROM capture AS archive")[0]
    assert f"install -d -m 0700 -o delivery -g delivery {DATA}" in capture
    assert "USER 10001:10001" in capture
    archive = dockerfile.split("FROM capture AS archive")[1].split("\nFROM ")[0]
    assert "COPY apps/archive ./apps/archive" in archive
    assert 'CMD ["python", "-m", "apps.archive"]' in archive
    assert "!apps/archive/*.py" in (ROOT / ".dockerignore").read_text().splitlines()


def test_archive_example_has_only_empty_fields_and_secrets_are_excluded():
    lines = (ROOT / ".env.archive.example").read_text().splitlines()
    assert sorted(lines) == sorted([
        "ARCHIVE_OWNER_ID=", "ARCHIVE_BOT_TOKENS=", "ARCHIVE_X_BEARER=", "ARCHIVE_PAID_PAGES=",
    ])
    ignores = (ROOT / ".gitignore").read_text().splitlines()
    assert ".env*" in ignores
    assert ignores.index("!/.env.archive.example") > ignores.index("*.env.*")
    assert not {"!.env.archive", "!/.env.archive"}.intersection(ignores)
    docker_ignores = (ROOT / ".dockerignore").read_text().splitlines()
    assert "**/.env*" in docker_ignores and "!.env.archive" not in docker_ignores

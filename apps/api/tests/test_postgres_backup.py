from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from infra.deploy import backup_postgres as module


NOW = datetime(2026, 10, 16, 12, tzinfo=timezone.utc)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if "sh" in command:
            kwargs["stdout"].write(b"PGDMP synthetic archive")
        else:
            assert kwargs["stdin"].read() == b"PGDMP synthetic archive"
        if "--list" in command:
            db = next((arg.split("=", 1)[1] for arg in command if arg.startswith("POSTGRES_DB=")), "test_db")
            return subprocess.CompletedProcess(command, 0, stdout=f";     dbname: {db}\n".encode())
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(module.subprocess, "run", run)
    args = dict(backup_dir=tmp_path / "backups", env_file=Path("unused.env"),
                compose_file=Path("unused.yml"), now=NOW)
    return args, calls, run


def test_atomic_complete_archive_permissions_and_manifest(harness):
    args, calls, _ = harness
    target = module.backup(**args)
    assert module._verified_time(target) == NOW
    metadata = json.loads((target / "manifest.json").read_text())
    assert metadata["sha256"] == hashlib.sha256((target / "database.dump").read_bytes()).hexdigest()
    assert target.stat().st_mode & 0o777 == 0o700
    assert target.parent.stat().st_mode & 0o777 == 0o700
    assert all((target / name).stat().st_mode & 0o777 == 0o600 for name in ("database.dump", "manifest.json"))
    assert len(calls) == 3
    assert calls[0][0][:8] == ["docker", "compose", "--env-file", "unused.env", "-f", "unused.yml", "exec", "-T"]
    assert '$POSTGRES_USER' in calls[0][0][-1]
    assert calls[1][0][-2:] == ["pg_restore", "--list"]
    assert calls[2][0][-3:] == ["pg_restore", "--exit-on-error", "--file=/dev/null"]
    assert not list(target.parent.glob(".pending-*"))


def test_explicit_active_database_overrides_container_initial_database(harness):
    args, calls, _ = harness
    module.backup(**args, database="relaydesk_release_20261016")
    for command, _ in calls:
        assert command[8:11] == ["-e", "POSTGRES_DB=relaydesk_release_20261016", "postgres"]


@pytest.mark.parametrize("database", ["", "postgres://secret", "name;drop", "a" * 64])
def test_database_override_rejects_non_identifiers(harness, database):
    args, calls, _ = harness
    with pytest.raises(module.BackupError, match="invalid_database"):
        module.backup(**args, database=database)
    assert calls == []


@pytest.mark.parametrize("step", ["dump", "list", "decode", "timeout", "hash", "metadata", "publish", "empty"])
def test_failure_never_publishes_or_prunes(harness, monkeypatch, step):
    args, calls, run = harness
    old = module.backup(**{**args, "now": NOW - timedelta(days=9)})
    calls.clear()

    def failed(command, **kwargs):
        if step == "timeout":
            raise subprocess.TimeoutExpired(command, 1, stderr=b"secret")
        if ((step == "dump" and "sh" in command) or (step == "list" and "--list" in command)
                or (step == "decode" and "--file=/dev/null" in command)):
            raise subprocess.CalledProcessError(1, command, stderr=b"secret")
        if step == "empty":
            return subprocess.CompletedProcess(command, 0)
        return run(command, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", failed)
    if step == "hash":
        monkeypatch.setattr(module, "_hash", lambda _: (_ for _ in ()).throw(OSError("hash failure")))
    if step == "metadata":
        monkeypatch.setattr(module.json, "dump", lambda *a, **kw: (_ for _ in ()).throw(OSError("metadata failure")))
    if step == "publish":
        monkeypatch.setattr(Path, "rename", lambda *a: (_ for _ in ()).throw(OSError("rename failure")))
    with pytest.raises(Exception):
        module.backup(**args)
    assert list(args["backup_dir"].glob("relaydesk-postgres-*")) == [old]
    assert not list(args["backup_dir"].glob(".pending-*"))


def test_retention_boundary_and_latest_backup(harness):
    args, _, _ = harness
    expired = module.backup(**{**args, "now": NOW - timedelta(days=7, microseconds=1)})
    boundary = module.backup(**{**args, "now": NOW - timedelta(days=7)})
    latest = module.backup(**args)
    assert not expired.exists()
    assert boundary.exists() and latest.exists()


@pytest.mark.parametrize("change", ["hash", "time", "extra", "symlink", "hardlink", "invalid_json"])
def test_cleanup_preserves_untrusted_archives(harness, tmp_path, change):
    args, _, _ = harness
    old = module.backup(**{**args, "now": NOW - timedelta(days=9)})
    manifest = old / "manifest.json"
    if change == "hash":
        (old / "database.dump").write_bytes(b"corrupt")
    elif change == "time":
        value = json.loads(manifest.read_text())
        value["completed_at"] = (NOW - timedelta(days=10)).isoformat()
        manifest.write_text(json.dumps(value))
    elif change == "extra":
        (old / "do-not-delete").write_text("keep")
    elif change == "symlink":
        outside = tmp_path / "external"
        manifest.rename(outside)
        manifest.symlink_to(outside)
    elif change == "hardlink":
        os.link(manifest, tmp_path / "external")
    else:
        manifest.write_text("[]")
    module.backup(**args)
    assert old.exists()


def test_cleanup_does_not_follow_directory_link_or_touch_unrelated(harness, tmp_path):
    args, _, _ = harness
    old = module.backup(**{**args, "now": NOW - timedelta(days=9)})
    external = tmp_path / "outside"
    old.rename(external)
    old.symlink_to(external, target_is_directory=True)
    unrelated = args["backup_dir"] / "important.txt"
    unrelated.write_text("keep")
    module.backup(**args)
    assert old.is_symlink() and external.is_dir()
    assert unrelated.read_text() == "keep"


def test_parallel_invocation_rejected_before_dump(harness):
    args, calls, _ = harness
    args["backup_dir"].mkdir()
    with (args["backup_dir"] / ".backup.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(module.BackupError, match="backup_in_progress"):
            module.backup(**args)
    assert calls == []


@pytest.mark.parametrize("kind", ["directory", "parent", "lock"])
def test_rejects_symlink_paths(harness, tmp_path, kind):
    args, calls, _ = harness
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "directory":
        args["backup_dir"].symlink_to(outside, target_is_directory=True)
    elif kind == "parent":
        args["backup_dir"].symlink_to(outside, target_is_directory=True)
        args["backup_dir"] = args["backup_dir"] / "nested"
    else:
        args["backup_dir"].mkdir()
        (args["backup_dir"] / ".backup.lock").symlink_to(outside / "target")
    with pytest.raises((module.BackupError, OSError)):
        module.backup(**args)
    assert calls == []
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("options", [{"retention_days": 6}, {"timeout": 0}, {"now": datetime(2026, 10, 16)}])
def test_invalid_configuration(harness, options):
    args, calls, _ = harness
    with pytest.raises(module.BackupError):
        module.backup(**{**args, **options})
    assert calls == []


def test_same_timestamp_has_unique_names(harness):
    args, _, _ = harness
    assert module.backup(**args) != module.backup(**args)


def test_cli_never_logs_raw_exception(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["backup_postgres.py"])
    monkeypatch.setattr(module, "backup", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("secret credential")))
    assert module.main() == 1
    assert "secret" not in capsys.readouterr().out


def test_publication_occurs_only_after_complete_manifest_and_validation(harness, monkeypatch):
    args, calls, _ = harness
    rename = Path.rename
    observations = []

    def observe(source, target):
        assert source.name.startswith(".pending-")
        assert not target.exists()
        assert len(calls) == 3
        assert set(p.name for p in source.iterdir()) == {"database.dump", "manifest.json"}
        value = json.loads((source / "manifest.json").read_text())
        assert value["sha256"] == module._hash(source / "database.dump")
        observations.append(True)
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", observe)
    module.backup(**args)
    assert observations == [True]


def test_fsync_failure_before_publish_keeps_old_backup(harness, monkeypatch):
    args, _, _ = harness
    old = module.backup(**{**args, "now": NOW - timedelta(days=9)})
    monkeypatch.setattr(module.os, "fsync", lambda _: (_ for _ in ()).throw(OSError("sync error")))
    with pytest.raises(OSError):
        module.backup(**args)
    assert list(args["backup_dir"].glob("relaydesk-postgres-*")) == [old]


def test_longer_retention_is_honored(harness):
    args, _, _ = harness
    old = module.backup(**{**args, "now": NOW - timedelta(days=10)})
    module.backup(**args, retention_days=14)
    assert old.exists()


def test_retention_never_crosses_database_boundaries_or_removes_legacy_archives(harness):
    args, _, _ = harness
    previous = {**args, "now": NOW - timedelta(days=9)}
    other = module.backup(**previous, database="unrelated_db")
    legacy = module.backup(**previous)
    manifest = legacy / "manifest.json"
    value = json.loads(manifest.read_text())
    value.pop("database_sha256")
    value["format_version"] = 1
    manifest.write_text(json.dumps(value))
    assert module._verified_time(legacy) == previous["now"]
    module.backup(**args)
    assert other.exists() and legacy.exists()


def test_restore_requires_confirmation_and_never_overwrites_an_existing_database(harness, monkeypatch):
    from infra.deploy.restore_postgres import restore
    args, calls, run = harness
    archive = module.backup(**args)
    calls.clear()
    options = dict(archive_dir=archive, database="preserved_restore",
                   env_file=args["env_file"], compose_file=args["compose_file"])
    with pytest.raises(module.BackupError):
        restore(**options)
    with pytest.raises(module.BackupError):
        restore(**{**options, "database": "db;invalid"}, confirm=True)
    assert calls == []

    def simulate(command, **kwargs):
        if "sh" not in command:
            return run(command, **kwargs)
        calls.append((command, kwargs))
        assert kwargs["stdin"].read() == b"PGDMP synthetic archive"
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert command[-1].startswith("createdb ")
        assert "&& exec pg_restore --single-transaction --exit-on-error" in command[-1]
        assert "--clean" not in command[-1] and "dropdb" not in command[-1]
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(module.subprocess, "run", simulate)
    with pytest.raises(subprocess.CalledProcessError):
        restore(**options, confirm=True)
    assert len(calls) == 3
    calls.clear()
    (archive / "database.dump").write_bytes(b"truncated")
    with pytest.raises(module.BackupError, match="invalid_archive"):
        restore(**options, confirm=True)
    assert calls == []

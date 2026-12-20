"""Private, atomic PostgreSQL archives with per-database retention."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import uuid


NAME = re.compile(r"relaydesk-postgres-(\d{8}T\d{12}Z)-[0-9a-f]{32}\Z")
MANIFEST_KEYS = {"format_version", "completed_at", "sha256", "size_bytes", "archive_format"}


class BackupError(Exception):
    """Contains only fixed, non-sensitive error codes."""


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prepare_directory(path: Path) -> None:
    for ancestor in (*reversed(path.parents), path):
        if ancestor.is_symlink():
            raise BackupError("unsafe_backup_path")
    if path == Path(path.anchor) or ".." in path.parts:
        raise BackupError("unsafe_backup_path")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o022:
        raise BackupError("unsafe_backup_permissions")


def _verified_time(path: Path, *, database_hash: str | None = None) -> datetime | None:
    match = NAME.fullmatch(path.name)
    if not match or path.is_symlink() or not path.is_dir():
        return None
    try:
        if {item.name for item in path.iterdir()} != {"database.dump", "manifest.json"}:
            return None
        for name in ("database.dump", "manifest.json"):
            info = (path / name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
        if (path / "manifest.json").stat().st_size > 4096:
            return None
        metadata = json.loads((path / "manifest.json").read_text())
        if not isinstance(metadata, dict) or type(metadata.get("format_version")) is not int:
            return None
        if metadata["format_version"] == 1:
            # Legacy manifests identify no database. They can be restored, never auto-pruned.
            if set(metadata) != MANIFEST_KEYS or database_hash is not None:
                return None
        elif metadata["format_version"] == 2:
            if set(metadata) != MANIFEST_KEYS | {"database_sha256"}:
                return None
            if not re.fullmatch("[a-f0-9]{64}", metadata["database_sha256"]):
                return None
            if database_hash is not None and metadata["database_sha256"] != database_hash:
                return None
        else:
            return None
        completed = datetime.fromisoformat(metadata["completed_at"])
        if completed.tzinfo is None or completed.utcoffset() != timedelta(0):
            return None
        if completed.strftime("%Y%m%dT%H%M%S%fZ") != match[1]:
            return None
        archive = path / "database.dump"
        if metadata["archive_format"] != "custom" or type(metadata["size_bytes"]) is not int:
            return None
        if metadata["size_bytes"] <= 0 or archive.stat().st_size != metadata["size_bytes"]:
            return None
        if metadata["sha256"] != _hash(archive):
            return None
        return completed
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _remove_archive(path: Path) -> None:
    # Only these two known files are ever removed; no recursive directory deletion.
    (path / "database.dump").unlink()
    (path / "manifest.json").unlink()
    path.rmdir()


def _inspect_archive(command: list[str], archive: Path, timeout: int) -> str:
    with archive.open("rb") as source:
        listing = subprocess.run(command + ["env", "LC_ALL=C", "pg_restore", "--list"], stdin=source,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=timeout)
    match = re.search(rb"^;[ \t]+dbname: ([a-zA-Z_][a-zA-Z0-9_]{0,62})\r?$", listing.stdout, re.M)
    if not match:
        raise BackupError("invalid_database_name")
    # A valid table of contents alone can hide truncated or corrupt data blocks.
    with archive.open("rb") as source:
        subprocess.run(command + ["pg_restore", "--exit-on-error", "--file=/dev/null"], stdin=source,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=timeout)
    return hashlib.sha256(match[1]).hexdigest()


def backup(*, backup_dir: Path, env_file: Path, compose_file: Path,
           retention_days: int = 7, timeout: int = 300,
           now: datetime | None = None, database: str | None = None) -> Path:
    if retention_days < 7 or timeout <= 0:
        raise BackupError("invalid_configuration")
    if now is not None and (now.tzinfo is None or now.utcoffset() != timedelta(0)):
        raise BackupError("invalid_clock")
    if database is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", database):
        raise BackupError("invalid_database")
    if ".." in backup_dir.parts:
        raise BackupError("unsafe_backup_path")
    backup_dir = Path(os.path.abspath(backup_dir))
    _prepare_directory(backup_dir)
    lock_fd = os.open(backup_dir / ".backup.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    temporary = None
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode) or os.fstat(lock_fd).st_nlink != 1:
            raise BackupError("unsafe_lock")
        os.fchmod(lock_fd, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("backup_in_progress") from None
        temporary = Path(tempfile.mkdtemp(prefix=".pending-", dir=backup_dir))
        command = ["docker", "compose", "--env-file", str(env_file), "-f", str(compose_file),
                   "exec", "-T"]
        if database is not None:
            command.extend(["-e", f"POSTGRES_DB={database}"])
        command.append("postgres")
        archive = temporary / "database.dump"
        with archive.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            subprocess.run(command + ["sh", "-c", 'exec pg_dump --format=custom --no-password --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"'],
                           stdout=output, stderr=subprocess.DEVNULL, check=True, timeout=timeout)
            output.flush()
            os.fsync(output.fileno())
        if archive.stat().st_size == 0:
            raise BackupError("empty_archive")
        database_hash = _inspect_archive(command, archive, timeout)
        if database and hashlib.sha256(database.encode()).hexdigest() != database_hash:
            raise BackupError("unexpected_database")
        digest = _hash(archive)
        completed = now or datetime.now(timezone.utc)
        metadata = {"format_version": 2, "database_sha256": database_hash,
                    "completed_at": completed.isoformat(), "sha256": digest,
                    "size_bytes": archive.stat().st_size, "archive_format": "custom"}
        with (temporary / "manifest.json").open("x") as output:
            os.fchmod(output.fileno(), 0o600)
            json.dump(metadata, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        directory_fd = os.open(temporary, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        target = backup_dir / f"relaydesk-postgres-{completed.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid.uuid4().hex}"
        temporary.rename(target)
        temporary = None
        directory_fd = os.open(backup_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        cutoff = completed - timedelta(days=retention_days)
        for candidate in backup_dir.iterdir():
            if candidate == target:
                continue
            candidate_time = _verified_time(candidate, database_hash=database_hash)
            if candidate_time is not None and candidate_time < cutoff:
                _remove_archive(candidate)
        return target
    finally:
        if temporary is not None:
            for name in ("database.dump", "manifest.json"):
                (temporary / name).unlink(missing_ok=True)
            temporary.rmdir()
        os.close(lock_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a private PostgreSQL backup using Docker Compose.")
    parser.add_argument("--backup-dir", type=Path, default=Path("backups/postgres"))
    parser.add_argument("--env-file", type=Path, default=Path(".env.ip"))
    parser.add_argument("--compose-file", type=Path, default=Path("docker-compose.ip.yml"))
    parser.add_argument("--retention-days", type=int, default=7)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--database", help="Explicit active database after a preserved-database cutover")
    args = parser.parse_args()
    try:
        backup(**vars(args))
    except Exception:
        print("PostgreSQL 备份失败，请检查本地配置、目录权限和数据库可用性")
        return 1
    print("PostgreSQL 备份完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

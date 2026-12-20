"""Restore only trusted Papervane archives, always into a newly created database."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess

if __package__:
    from .backup_postgres import BackupError, _inspect_archive, _verified_time
else:
    from backup_postgres import BackupError, _inspect_archive, _verified_time


def restore(*, archive_dir: Path, database: str, env_file: Path, compose_file: Path,
            confirm: bool = False, timeout: int = 300) -> None:
    if not confirm or timeout <= 0 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", database):
        raise BackupError("invalid_restore_configuration")
    archive_dir = archive_dir.absolute()
    if any(path.is_symlink() for path in archive_dir.parents):
        raise BackupError("unsafe_archive_path")
    if _verified_time(archive_dir) is None:
        raise BackupError("invalid_archive")
    command = ["docker", "compose", "--env-file", str(env_file), "-f", str(compose_file),
               "exec", "-T", "-e", f"RESTORE_DB={database}", "postgres"]
    archive = archive_dir / "database.dump"
    _inspect_archive(command, archive, timeout)

    # Do not create or reuse an existing destination on error. No --clean, --create or DROP.
    with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
        if not os.path.samestat(os.fstat(source.fileno()), archive.stat()) or _verified_time(archive_dir) is None:
            raise BackupError("archive_changed")
        subprocess.run(command + ["sh", "-ec", (
            'createdb --no-password --username="$POSTGRES_USER" --template=template0 "$RESTORE_DB" && '
            'exec pg_restore --single-transaction --exit-on-error --no-password --no-owner '
            '--no-privileges --username="$POSTGRES_USER" --dbname="$RESTORE_DB"'
        )], stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=timeout)


def main() -> int:
    parser = argparse.ArgumentParser(description="仅恢复可信备份到全新数据库，不切换线上服务")
    parser.add_argument("archive_dir", type=Path)
    parser.add_argument("--database", required=True, help="尚不存在的新数据库名称")
    parser.add_argument("--env-file", type=Path, default=Path(".env.ip"))
    parser.add_argument("--compose-file", type=Path, default=Path("docker-compose.ip.yml"))
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--confirm", action="store_true", help="确认归档来源可信，允许在数据库中执行归档内容")
    args = parser.parse_args()
    if not args.confirm:
        parser.error("备份可包含可执行 SQL，仅在确认来源可信后加 --confirm")
    try:
        restore(**vars(args))
    except Exception:
        print("恢复未确认成功，请核对备份校验、权限、新库名称和状态。未自动切换或清理数据库")
        return 1
    print("已恢复到新数据库，未切换线上服务。请先核对数据和加密密钥")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

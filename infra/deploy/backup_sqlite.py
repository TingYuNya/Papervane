"""Private SQLite snapshots, published without replacing any existing file."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic


def copy_snapshot(source: sqlite3.Connection, target_path: Path, *, timeout: float = 300) -> None:
    """Copy to a private scratch path; readers get a standalone file even for WAL sources."""
    deadline = monotonic() + timeout

    def progress(status: int, remaining: int, total: int) -> None:
        if monotonic() >= deadline:
            raise TimeoutError("SQLite 快照超时，请检查源库是否一直被占用")

    with closing(sqlite3.connect(target_path)) as target:
        source.backup(target, pages=256, progress=progress, sleep=0.05)
        target.execute("PRAGMA trusted_schema=OFF")
        target.execute("PRAGMA journal_mode=DELETE")
        if target.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise sqlite3.DatabaseError("SQLite 快照完整性检查失败")


def backup(source_path: Path, target_path: Path) -> None:
    if source_path.is_symlink() or not source_path.is_file() or source_path.stat().st_size == 0:
        raise FileNotFoundError("请提供有效的 SQLite 文件")
    if target_path.exists() or target_path.is_symlink() or target_path.parent.is_symlink():
        raise FileExistsError("目标已存在或为符号链接，请使用新的备份文件名")
    target_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".sqlite-backup-", dir=target_path.parent) as temporary:
        snapshot = Path(temporary) / "snapshot.db"
        snapshot.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            copy_snapshot(source, snapshot)
        with snapshot.open("rb") as handle:
            os.fsync(handle.fileno())
        # link() is atomic and fails closed if a competing writer created the target.
        os.link(snapshot, target_path)


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("用法：python3 infra/deploy/backup_sqlite.py SOURCE TARGET")
    try:
        backup(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, sqlite3.Error):
        raise SystemExit("SQLite 备份失败，请检查源库、目录权限和目标文件名是否已存在") from None
    print("SQLite 一致性备份完成")


if __name__ == "__main__":
    main()

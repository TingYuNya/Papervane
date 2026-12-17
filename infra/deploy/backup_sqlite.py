from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def backup(source_path: Path, target_path: Path) -> None:
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source_path) as source, sqlite3.connect(target_path) as target:
        source.backup(target)
    target_path.chmod(0o600)


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("用法：python3 infra/deploy/backup_sqlite.py SOURCE TARGET")
    backup(Path(sys.argv[1]), Path(sys.argv[2]))
    print("SQLite 一致性备份完成")


if __name__ == "__main__":
    main()

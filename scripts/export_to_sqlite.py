"""把旧版数据导出成一个独立文件，供新的 Rust 后端导入。只读旧库，不做任何修改。

先停掉旧版的全部服务，再运行：python -m scripts.export_to_sqlite 导出文件.db
数据库地址取自环境变量 DATABASE_URL，PostgreSQL 与 SQLite 都可以。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, func, insert, select, text

from apps.api.app.db.models import Base

REVISION = "20261221_0026"
SKIPPED = {"web_sessions"}
BATCH = 500


def utc(value: object) -> object:
    """时间一律换成不带时区的 UTC，与新后端的写法一致。"""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def export(database_url: str, target: Path) -> dict[str, int]:
    if target.exists():
        raise SystemExit("目标文件已存在，请换一个名字")
    # 先建成只有本人可读写的空文件，再往里写。
    target.touch(mode=0o600)
    source = create_engine(database_url, hide_parameters=True)
    output = create_engine(f"sqlite:///{target}", hide_parameters=True)
    counts = {}
    try:
        with source.connect() as old, output.begin() as new:
            if old.dialect.name == "postgresql":
                old = old.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            if old.scalar(text("SELECT version_num FROM alembic_version")) != REVISION:
                raise SystemExit("旧版数据库还没升到最新，请先按旧版说明升级")
            Base.metadata.create_all(new)
            new.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            new.execute(text("INSERT INTO alembic_version VALUES (:value)"), {"value": REVISION})
            for table in Base.metadata.sorted_tables:
                if table.name in SKIPPED:
                    continue
                rows = old.execution_options(stream_results=True).execute(select(table)).mappings()
                for batch in rows.partitions(BATCH):
                    new.execute(insert(table), [{key: utc(value) for key, value in row.items()} for row in batch])
                counts[table.name] = new.scalar(select(func.count()).select_from(table))
                if counts[table.name] != old.scalar(select(func.count()).select_from(table)):
                    raise SystemExit(f"条数对不上：{table.name}。请确认旧服务都已停止")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        source.dispose()
        output.dispose()
    return counts


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        raise SystemExit("请先设置环境变量 DATABASE_URL")
    counts = export(database_url, Path(sys.argv[1]))
    print(f"导出完成：{counts['subscriptions']} 条规则，{counts['x_sources']} 个账号，"
          f"{counts['telegram_channels']} 个频道，{counts['delivery_tasks']} 条记录")


if __name__ == "__main__":
    main()

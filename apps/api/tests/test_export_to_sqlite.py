"""旧数据导出：只读旧库，条数一致，登录状态不带走。"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from apps.api.app.db.models import Base, TelegramUser
from scripts.export_to_sqlite import REVISION, export, utc


def old_database(path, revision=REVISION):
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
        session.execute(text("INSERT INTO alembic_version VALUES (:value)"), {"value": revision})
        session.add(TelegramUser(telegram_id=42, first_name="小林"))
        session.commit()
    engine.dispose()
    return f"sqlite:///{path}"


def test_export_keeps_rows_and_leaves_source_untouched(tmp_path):
    source, target = tmp_path / "old.db", tmp_path / "new.db"
    url = old_database(source)
    before = source.read_bytes()
    counts = export(url, target)
    assert counts["telegram_users"] == 1 and "web_sessions" not in counts
    assert source.read_bytes() == before
    assert target.stat().st_mode & 0o077 == 0
    with pytest.raises(SystemExit, match="已存在"):
        export(url, target)


def test_export_refuses_outdated_database_without_leaving_a_file(tmp_path):
    target = tmp_path / "new.db"
    with pytest.raises(SystemExit, match="升级"):
        export(old_database(tmp_path / "old.db", "20250101_0001"), target)
    assert not target.exists()


def test_times_become_naive_utc():
    aware = datetime.fromisoformat("2026-01-01T08:00:00+08:00")
    assert utc(aware) == aware.astimezone(timezone.utc).replace(tzinfo=None)
    assert utc("原样") == "原样"

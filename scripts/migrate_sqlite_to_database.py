from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from sqlalchemy import DateTime, String, create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.sql.schema import Table

from apps.api.app.db.models import Base
from infra.deploy.backup_sqlite import copy_snapshot


class DatabaseCopyError(RuntimeError):
    pass


def _normalize_rows(
    tables: list[Table],
    rows_by_table: dict[str, list[dict[str, object]]],
) -> int:
    id_remaps: dict[tuple[str, str], dict[str, str]] = {}

    for table in tables:
        primary_keys = list(table.primary_key.columns)
        if len(primary_keys) != 1:
            continue
        column = primary_keys[0]
        if column.name != "id":
            continue
        if not isinstance(column.type, String) or column.type.length is None:
            continue

        existing = {row[column.name] for row in rows_by_table[table.name]}
        remap: dict[str, str] = {}
        for row in rows_by_table[table.name]:
            value = row[column.name]
            if not isinstance(value, str) or len(value) <= column.type.length:
                continue
            if column.type.length < 36:
                raise DatabaseCopyError(
                    f"源数据库字段超长且无法生成兼容 ID：{table.name}.{column.name}"
                )
            salt = 0
            while True:
                seed = f"relaydesk:{table.name}:{value}:{salt}"
                replacement = str(uuid5(NAMESPACE_URL, seed))
                if replacement not in existing and replacement not in remap.values():
                    break
                salt += 1
            remap[value] = replacement
        if remap:
            id_remaps[(table.name, column.name)] = remap

    audit_tables = {
        "delivery_task": "delivery_tasks", "test_delivery": "test_deliveries",
        "web_session": "web_sessions", "telegram_channel": "telegram_channels",
        "x_source": "x_sources", "subscription": "subscriptions",
        "workspace": "workspaces", "workspace_member": "workspace_members",
        "telegram_user": "telegram_users", "user": "telegram_users",
        "workspace_invitation": "workspace_invitations",
        "workspace_creation_code": "workspace_creation_codes",
        "forward_key": "forward_keys",
        "workspace_code_redemption": "workspace_code_redemptions",
        "workspace_x_source": "workspace_x_sources", "workspace_x_credential": "workspaces",
        "channel_binding_request": "channel_binding_requests", "delivery": "delivery_tasks",
    }
    # Delegation records retain the parent ID without a database foreign key.
    key_remap = id_remaps.get(("forward_keys", "id"), {})
    for row in rows_by_table.get("forward_keys", []):
        row["parent_key_id"] = key_remap.get(row["parent_key_id"], row["parent_key_id"])
    for row in rows_by_table.get("forward_cooldowns", []):
        # These references encode a namespace and, for a post, its attempt.
        kind, _, owner = row["subject"].partition(":")
        owner_table = {"user": "telegram_users", "routes": "telegram_users", "workspace": "workspaces"}.get(kind)
        replacement = id_remaps.get((owner_table, "id"), {}).get(owner)
        if replacement:
            row["subject"] = f"{kind}:{replacement}"
        kind, _, token = row["reserved_by"].partition(":")
        if kind == "post":
            task_id, _, attempt = token.rpartition(":")
            replacement = id_remaps.get(("delivery_tasks", "id"), {}).get(task_id)
            if replacement:
                row["reserved_by"] = f"post:{replacement}:{attempt}"
        elif kind == "trial":
            replacement = id_remaps.get(("test_deliveries", "id"), {}).get(token)
            if replacement:
                row["reserved_by"] = f"trial:{replacement}"
    for row in rows_by_table.get("audit_logs", []):
        remap = id_remaps.get((audit_tables.get(row["target_type"]), "id"), {})
        row["target_id"] = remap.get(row["target_id"], row["target_id"])
    for row in rows_by_table.get("x_post_variants", []):
        link = row["link_id"]
        row["link_id"] = id_remaps.get(("workspace_x_sources", "id"), {}).get(link, link)
    for row in rows_by_table.get("test_deliveries", []):
        snapshot = row["snapshot"]
        if isinstance(snapshot, dict) and isinstance(snapshot.get("variant_id"), str):
            value = snapshot["variant_id"]
            snapshot["variant_id"] = id_remaps.get(("x_post_variants", "id"), {}).get(value, value)
        if isinstance(snapshot, dict) and "source_delivery_id" in snapshot:
            value = snapshot["source_delivery_id"]
            snapshot["source_delivery_id"] = id_remaps.get(("delivery_tasks", "id"), {}).get(value, value)
    for row in rows_by_table.get("telegram_channels", []):
        values = row.get("alert_recipient_user_ids")
        if isinstance(values, list):
            remap = id_remaps.get(("telegram_users", "id"), {})
            row["alert_recipient_user_ids"] = [remap.get(value, value) if isinstance(value, str) else value for value in values]
    for row in rows_by_table.get("operational_alerts", []):
        if row["code"] == "source_invalid" and isinstance(row["detail"], dict):
            values = row["detail"].get("source_ids")
            if isinstance(values, list):
                remap = id_remaps.get(("x_sources", "id"), {})
                row["detail"]["source_ids"] = [remap.get(value, value) if isinstance(value, str) else value for value in values]
        if row["code"] in {"queue_overdue", "channel_failures", "source_invalid", "channel_permission_lost"}:
            prefix = row["code"] + ":"
            fingerprint = row["fingerprint"]
            if isinstance(fingerprint, str) and fingerprint.startswith(prefix):
                value = fingerprint[len(prefix):]
                row["fingerprint"] = prefix + id_remaps.get(("telegram_channels", "id"), {}).get(value, value)

    for table in tables:
        for row in rows_by_table[table.name]:
            for column in table.columns:
                value = row[column.name]
                if isinstance(column.type, DateTime) and column.type.timezone and isinstance(value, datetime) and value.tzinfo is None:
                    value = value.replace(tzinfo=timezone.utc)
                    row[column.name] = value
                own_remap = id_remaps.get((table.name, column.name))
                if own_remap and isinstance(value, str):
                    value = own_remap.get(value, value)
                    row[column.name] = value

                for foreign_key in column.foreign_keys:
                    referenced = foreign_key.column
                    foreign_remap = id_remaps.get((referenced.table.name, referenced.name))
                    if foreign_remap and isinstance(value, str):
                        value = foreign_remap.get(value, value)
                        row[column.name] = value

                if (
                    isinstance(column.type, String)
                    and column.type.length is not None
                    and isinstance(value, str)
                    and len(value) > column.type.length
                ):
                    raise DatabaseCopyError(
                        f"源数据库字段超过目标长度：{table.name}.{column.name} "
                        f"({len(value)} > {column.type.length})"
                    )

    return sum(len(remap) for remap in id_remaps.values())


def _migration_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    return config


def _upgrade(engine: Engine, revision: str) -> None:
    config = _migration_config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def _revision(connection) -> str:
    if not inspect(connection).has_table("alembic_version"):
        raise DatabaseCopyError("数据库缺少 Alembic 版本，拒绝导入")
    versions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if len(versions) != 1:
        raise DatabaseCopyError("数据库 Alembic 版本无效，拒绝导入")
    return versions[0]


def _default_signature(value, column_type) -> str | None:
    if value is None:
        return None
    value = re.sub(r"::(?:character varying|text|boolean|integer|bigint)$", "", str(value))
    if value.startswith("'") and value.endswith("'"):
        value = value[1:-1].replace("''", "'")
    if column_type._type_affinity.__name__ == "Boolean":
        return {"0": "false", "1": "true"}.get(value, value)
    return value


def _schema(connection) -> dict:
    inspector = inspect(connection)
    if inspector.get_view_names():
        raise DatabaseCopyError("数据库存在非项目视图，拒绝导入")
    if connection.dialect.name == "sqlite":
        if connection.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE type='trigger' LIMIT 1").first():
            raise DatabaseCopyError("数据库存在非项目触发器，拒绝导入")
    elif connection.exec_driver_sql(
        "SELECT 1 FROM information_schema.triggers WHERE trigger_schema = current_schema() LIMIT 1"
    ).first():
        raise DatabaseCopyError("数据库存在非项目触发器，拒绝导入")
    result = {}
    for name in inspector.get_table_names():
        if name == "alembic_version":
            continue
        columns = {
            column["name"]: (
                column["type"]._type_affinity.__name__,
                getattr(column["type"], "length", None),
                column["nullable"],
                bool(column.get("primary_key", False)),
                _default_signature(column.get("default"), column["type"]),
            )
            for column in inspector.get_columns(name)
        }
        # The migration's integer singleton PK becomes SERIAL only on PostgreSQL.
        if name == "alert_scan_states" and connection.dialect.name == "postgresql":
            value = columns.get("id")
            if value and value[4] == "nextval('alert_scan_states_id_seq'::regclass)":
                columns["id"] = (*value[:4], None)
        # PostgreSQL reflects primary keys separately from column metadata.
        pk = inspector.get_pk_constraint(name)["constrained_columns"]
        columns = {key: (*value[:3], key in pk, value[4]) for key, value in columns.items()}
        foreign_keys = sorted((
            tuple(item["constrained_columns"]), item["referred_table"],
            tuple(item["referred_columns"]), item.get("options", {}).get("ondelete"),
        ) for item in inspector.get_foreign_keys(name))
        unique = sorted(tuple(item["column_names"]) for item in inspector.get_unique_constraints(name))
        indexes = []
        for item in inspector.get_indexes(name):
            if item.get("duplicates_constraint"):
                continue
            predicate = item.get("dialect_options", {}).get(f"{connection.dialect.name}_where")
            predicate = str(predicate) if predicate is not None else ""
            # Match only the two predicate forms produced by the checked-in migrations.
            predicate = re.sub(r"::(?:character varying|text)(?:\[\])?", "", predicate)
            predicate = re.sub(r"\s+", "", predicate)
            predicates = {
                "statusIN('active','permission_lost')": "verified_channel",
                "((status)=ANY((ARRAY['active','permission_lost'])))": "verified_channel",
                "status='active'": "active_channel",
                "((status)='active')": "active_channel",
            }
            predicate = predicates.get(predicate, predicate)
            indexes.append((tuple(item["column_names"]), bool(item["unique"]), predicate))
        checks = sorted(
            (item["name"] or "", re.sub(r"[\s()]", "", item["sqltext"]))
            for item in inspector.get_check_constraints(name)
        )
        result[name] = (columns, foreign_keys, unique, sorted(indexes), checks)
    return result


def _copy_database(source_engine: Engine, target_engine: Engine) -> tuple[dict[str, int], int]:
    if source_engine.dialect.name != "sqlite":
        raise DatabaseCopyError("源数据库必须为 SQLite")
    if target_engine.dialect.name not in {"sqlite", "postgresql"}:
        raise DatabaseCopyError("目标数据库类型不受支持")
    if source_engine is target_engine:
        raise DatabaseCopyError("源数据库和目标数据库不能相同")
    source_path = source_engine.url.database
    target_path = target_engine.url.database
    if target_engine.dialect.name == "sqlite" and source_path and target_path:
        if source_path != ":memory:" and target_path != ":memory:":
            left, right = Path(source_path).resolve(), Path(target_path).resolve()
            if left == right or (left.exists() and right.exists() and left.samefile(right)):
                raise DatabaseCopyError("源数据库和目标数据库不能相同")
    scripts = ScriptDirectory.from_config(_migration_config())
    head = scripts.get_current_head()
    known = {revision.revision for revision in scripts.walk_revisions()}
    tables = list(Base.metadata.sorted_tables)
    with TemporaryDirectory(prefix="relaydesk-import-") as temporary:
        snapshot_path = Path(temporary) / "snapshot.db"
        snapshot_path.touch(mode=0o600)
        reference_path = Path(temporary) / "reference.db"
        reference_path.touch(mode=0o600)
        database = source_engine.url.database
        if database and database != ":memory:":
            with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as source_db:
                copy_snapshot(source_db, snapshot_path)
        else:
            with source_engine.connect() as source:
                copy_snapshot(source.connection.driver_connection, snapshot_path)
        snapshot = create_engine(f"sqlite:///{snapshot_path}")
        reference = create_engine(f"sqlite:///{reference_path}")
        try:
            with snapshot.connect() as connection:
                revision = _revision(connection)
                source_schema = _schema(connection)
            if revision not in known:
                raise DatabaseCopyError("源数据库版本未知，拒绝导入")
            _upgrade(reference, revision)
            with reference.connect() as connection:
                if source_schema != _schema(connection):
                    raise DatabaseCopyError("源数据库结构与声明版本不一致，拒绝导入")
            _upgrade(snapshot, head)
            _upgrade(reference, head)
            with reference.connect() as connection:
                expected_schema = _schema(connection)
            with snapshot.connect() as source:
                if _schema(source) != expected_schema:
                    raise DatabaseCopyError("源数据库快照升级后结构与目标不一致，拒绝导入")
                if source.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                    raise DatabaseCopyError("源数据库存在失效外键引用，拒绝导入")
                rows_by_table = {
                    table.name: [dict(row) for row in source.execute(select(table)).mappings()]
                    for table in tables
                }
            if [row["id"] for row in rows_by_table["alert_scan_states"]] != [1]:
                raise DatabaseCopyError("源数据库告警扫描状态缺失或不是唯一单例，拒绝导入")
            if [row["id"] for row in rows_by_table["platform_policies"]] != [1]:
                raise DatabaseCopyError("源数据库平台策略缺失或不是唯一单例，拒绝导入")
            normalized = _normalize_rows(tables, rows_by_table)
            counts = {}
            with target_engine.connect() as target:
                if target_engine.dialect.name == "sqlite":
                    target.exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    target.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
                    target.exec_driver_sql("SET LOCAL statement_timeout = '300s'")
                    names = ["alembic_version", *(table.name for table in tables)]
                    quoted = ", ".join(target.dialect.identifier_preparer.quote(name) for name in names)
                    target.exec_driver_sql(f"LOCK TABLE {quoted} IN ACCESS EXCLUSIVE MODE")
                try:
                    if _revision(target) != head or _schema(target) != expected_schema:
                        raise DatabaseCopyError("目标数据库结构不是当前 head；请先执行 Alembic upgrade head")
                    for table in tables:
                        existing = target.execute(select(table).limit(2)).mappings().all()
                        if table.name == "alert_scan_states":
                            if [dict(row) for row in existing] != [
                                {"id": 1, "last_scan_at": None, "last_scan_status": "never"}
                            ]:
                                raise DatabaseCopyError("目标数据库不是空库：告警扫描状态不是初始值")
                        elif table.name == "platform_policies":
                            if [dict(row) for row in existing] != [dict(id=1,version=1,active_subscription_limit=0,x_daily_request_limit=0,updated_at=None)]:
                                raise DatabaseCopyError("目标数据库不是空库：平台策略不是初始值")
                        elif existing:
                            raise DatabaseCopyError("目标数据库不是空库，拒绝导入")
                    target.execute(Base.metadata.tables["alert_scan_states"].delete())
                    target.execute(Base.metadata.tables["platform_policies"].delete())
                    for table in tables:
                        rows: list[Mapping[str, object]] = rows_by_table[table.name]
                        for offset in range(0, len(rows), 1000):
                            target.execute(table.insert(), rows[offset:offset + 1000])
                        if target.scalar(select(func.count()).select_from(table)) != len(rows):
                            raise DatabaseCopyError("导入行数核对失败")
                        counts[table.name] = len(rows)
                    target.commit()
                except Exception:
                    target.rollback()
                    raise
            return counts, normalized
        finally:
            snapshot.dispose()
            reference.dispose()


def copy_database(source_engine: Engine, target_engine: Engine) -> dict[str, int]:
    try:
        counts, normalized = _copy_database(source_engine, target_engine)
    except DatabaseCopyError:
        raise
    except Exception:
        raise DatabaseCopyError("数据库导入失败，请核对目标状态、数据库锁、结构和数据约束") from None
    if normalized:
        print(f"迁移时规范化了 {normalized} 个超长内部 ID")
    return counts


def main() -> None:
    source_url = os.environ.get("SOURCE_DATABASE_URL", "sqlite:///./relaydesk.db")
    target_url = os.environ.get("TARGET_DATABASE_URL")
    if not target_url:
        raise SystemExit("必须通过 TARGET_DATABASE_URL 提供目标数据库连接")
    if source_url == target_url:
        raise SystemExit("源数据库和目标数据库不能相同")

    source_engine = target_engine = None
    try:
        source_engine = create_engine(source_url, hide_parameters=True)
        target_engine = create_engine(target_url, hide_parameters=True)
        counts = copy_database(source_engine, target_engine)
    except DatabaseCopyError as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("数据库导入失败；请检查数据库版本、结构、空库状态和数据约束") from None
    finally:
        if source_engine is not None:
            source_engine.dispose()
        if target_engine is not None:
            target_engine.dispose()

    total = sum(counts.values())
    print(f"数据库迁移完成：{len(counts)} 张表，{total} 行")
    for table_name, count in counts.items():
        print(f"{table_name}={count}")


if __name__ == "__main__":
    main()

from datetime import datetime, timezone

import hashlib

import pytest
from sqlalchemy import create_engine, event, select, text

from apps.api.app.db.models import Base, TelegramUser, XPost, XPostMedia, XSource
from scripts.migrate_sqlite_to_database import copy_database, _upgrade


def test_copy_database_preserves_rows_and_rejects_nonempty_target(tmp_path) -> None:
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    _upgrade(source, "head")
    _upgrade(target, "head")
    try:
        with source.begin() as connection:
            connection.execute(
                TelegramUser.__table__.insert(),
                {
                    "id": "user-1",
                    "telegram_id": 123456,
                    "first_name": "迁移用户",
                    "is_platform_admin": False,
                },
            )

        counts = copy_database(source, target)

        assert counts["telegram_users"] == 1
        with target.connect() as connection:
            user = connection.execute(select(TelegramUser.__table__)).mappings().one()
        assert user["telegram_id"] == 123456
        assert user["first_name"] == "迁移用户"

        try:
            copy_database(source, target)
        except RuntimeError as exc:
            assert "目标数据库不是空库" in str(exc)
        else:
            raise AssertionError("nonempty target should be rejected")
    finally:
        source.dispose()
        target.dispose()


def test_copy_database_normalizes_oversized_internal_ids_and_foreign_keys(tmp_path) -> None:
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    _upgrade(source, "head")
    _upgrade(target, "head")
    oversized_post_id = "real-acceptance-post-20260826142028-1"
    now = datetime.now(timezone.utc)
    try:
        with source.begin() as connection:
            connection.execute(XSource.__table__.insert(), {"id": "source-1", "username": "synthetic", "display_name": "Synthetic"})
            connection.execute(
                XPost.__table__.insert(),
                {
                    "id": oversized_post_id,
                    "x_post_id": "2092535409612079228",
                    "x_source_id": "source-1",
                    "author_x_user_id": "1685499489493323776",
                    "conversation_id": "2092535409612079228",
                    "text": "迁移测试",
                    "x_created_at": now,
                    "is_reply": False,
                    "is_quote": False,
                    "is_repost": False,
                    "capture_required": True,
                    "created_at": now,
                },
            )
            connection.execute(
                XPostMedia.__table__.insert(),
                {
                    "id": "media-1",
                    "post_id": oversized_post_id,
                    "media_key": "media-key-1",
                    "media_type": "photo",
                    "position": 0,
                    "created_at": now,
                },
            )

        copy_database(source, target)

        with target.connect() as connection:
            post = connection.execute(select(XPost.__table__)).mappings().one()
            media = connection.execute(select(XPostMedia.__table__)).mappings().one()
        assert post["id"] != oversized_post_id
        assert len(post["id"]) == 36
        assert media["post_id"] == post["id"]
        assert post["capture_required"] is True
    finally:
        source.dispose()
        target.dispose()


@pytest.mark.parametrize("revision", [*(f"20260826_000{i}" for i in range(1, 7)), "20261015_0007", "20261015_0008", "20261016_0009", "20261016_0010", "20261016_0011", "20261217_0023", "head"])
def test_copy_upgrades_snapshot_and_preserves_original(tmp_path, revision):
    path = tmp_path / "source.db"
    source = create_engine(f"sqlite:///{path}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, revision)
        _upgrade(target, "head")
        with source.begin() as connection:
            connection.execute(TelegramUser.__table__.insert(), {
                "id": "owner", "telegram_id": 123, "first_name": "合成用户", "is_platform_admin": True,
            })
            connection.execute(text("INSERT INTO workspaces (id, name, personal_owner_user_id, created_at, updated_at) VALUES ('workspace', '合成空间', 'owner', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        counts = copy_database(source, target)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before
        assert counts["workspaces"] == 1
        with target.connect() as connection:
            row = connection.execute(text("SELECT timezone, template_layout FROM workspaces")).one()
            assert tuple(row) == ("Asia/Shanghai", "auto")
            assert connection.execute(text("SELECT last_scan_status FROM alert_scan_states")).scalar_one() == "never"
    finally:
        source.dispose()
        target.dispose()


def test_preserves_existing_source_scan_state(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, "head")
        _upgrade(target, "head")
        with source.begin() as connection:
            connection.execute(text("UPDATE alert_scan_states SET last_scan_status='partial', last_scan_at='2026-10-16 12:00:00'"))
        copy_database(source, target)
        with target.connect() as connection:
            state = connection.execute(text("SELECT last_scan_status, last_scan_at FROM alert_scan_states")).one()
            assert state[0] == "partial"
            assert state[1].startswith("2026-10-16 12:00:00")
    finally:
        source.dispose()
        target.dispose()


@pytest.mark.parametrize("mutation", [
    "UPDATE alembic_version SET version_num='future'",
    "DROP TABLE alembic_version",
    "DROP TABLE test_deliveries",
    "ALTER TABLE workspaces DROP COLUMN timezone",
    "ALTER TABLE workspaces ADD COLUMN unknown_data TEXT",
    "CREATE TABLE unknown_history (id INTEGER)",
    "DELETE FROM alert_scan_states",
    "INSERT INTO alert_scan_states VALUES (2,NULL,'never')",
])
def test_rejects_unknown_source_version_or_schema_without_target_changes(tmp_path, mutation):
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, "head")
        _upgrade(target, "head")
        with source.begin() as connection:
            connection.execute(text(mutation))
        with pytest.raises(RuntimeError):
            copy_database(source, target)
        with target.connect() as connection:
            assert connection.execute(text("SELECT last_scan_status FROM alert_scan_states")).scalar_one() == "never"
    finally:
        source.dispose()
        target.dispose()


@pytest.mark.parametrize("mutation", [
    "UPDATE alert_scan_states SET last_scan_status='ok'",
    "UPDATE alert_scan_states SET last_scan_at='2026-10-16 12:00:00'",
    "DELETE FROM alert_scan_states",
    "INSERT INTO alert_scan_states VALUES (2,NULL,'never')",
    "UPDATE alembic_version SET version_num='20261015_0008'",
])
def test_rejects_nonpristine_or_wrong_version_target(tmp_path, mutation):
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, "head")
        _upgrade(target, "head")
        with target.begin() as connection:
            connection.execute(text(mutation))
        with pytest.raises(RuntimeError):
            copy_database(source, target)
    finally:
        source.dispose()
        target.dispose()


def test_failed_insert_rolls_back_seed_and_prior_rows_and_hides_details(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, "head")
        _upgrade(target, "head")
        with source.begin() as connection:
            connection.execute(TelegramUser.__table__.insert(), {"id": "user", "telegram_id": 456, "first_name": "private fixture"})
            connection.execute(text("UPDATE alert_scan_states SET last_scan_status='partial'"))
        def fail_insert(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO telegram_users"):
                raise ValueError("private fixture secret")
        event.listen(target, "before_cursor_execute", fail_insert)
        with pytest.raises(RuntimeError) as exc:
            copy_database(source, target)
        assert "private fixture" not in str(exc.value)
        with target.connect() as connection:
            assert connection.execute(text("SELECT last_scan_status FROM alert_scan_states")).scalar_one() == "never"
            assert connection.execute(text("SELECT count(*) FROM telegram_users")).scalar_one() == 0
    finally:
        source.dispose()
        target.dispose()


def test_rejects_oversized_business_field(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, "head")
        _upgrade(target, "head")
        with source.begin() as connection:
            connection.execute(TelegramUser.__table__.insert(), {"id": "user", "telegram_id": 789, "first_name": "x" * 256})
        with pytest.raises(RuntimeError, match="超过目标长度"):
            copy_database(source, target)
    finally:
        source.dispose()
        target.dispose()


@pytest.mark.parametrize("mode", ["same_engine", "alias", "hardlink"])
def test_rejects_same_source_and_target(tmp_path, mode):
    path = tmp_path / "source.db"
    source = create_engine(f"sqlite:///{path}")
    _upgrade(source, "head")
    alias = tmp_path / "alias.db"
    if mode == "hardlink":
        alias.hardlink_to(path)
    else:
        alias = path
    target = source if mode == "same_engine" else create_engine(f"sqlite:///{alias}")
    before = path.read_bytes()
    try:
        with pytest.raises(RuntimeError, match="不能相同"):
            copy_database(source, target)
        assert path.read_bytes() == before
    finally:
        source.dispose()
        target.dispose()


def test_rejects_orphan_reference(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        _upgrade(source, "head")
        _upgrade(target, "head")
        with source.begin() as connection:
            connection.execute(text("INSERT INTO workspaces (id,name,personal_owner_user_id,created_at,updated_at) VALUES ('workspace','Synthetic','missing',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        with pytest.raises(RuntimeError, match="失效外键"):
            copy_database(source, target)
    finally:
        source.dispose()
        target.dispose()


def test_non_fk_references_follow_internal_id_mapping():
    from scripts.migrate_sqlite_to_database import _normalize_rows
    rows = {table.name: [] for table in Base.metadata.sorted_tables}
    long_id = "internal-" + "x" * 150
    rows["delivery_tasks"] = [{column.name: long_id if column.name == "id" else None for column in Base.metadata.tables["delivery_tasks"].columns}]
    rows["telegram_channels"] = [{column.name: long_id if column.name == "id" else None for column in Base.metadata.tables["telegram_channels"].columns}]
    rows["audit_logs"] = [{column.name: None for column in Base.metadata.tables["audit_logs"].columns}]
    rows["audit_logs"][0].update(id="audit", target_type="delivery_task", target_id=long_id)
    rows["test_deliveries"] = [{column.name: None for column in Base.metadata.tables["test_deliveries"].columns}]
    rows["test_deliveries"][0].update(id="test", source_delivery_id=long_id, snapshot={"source_delivery_id":long_id,"post_text":long_id})
    rows["operational_alerts"] = [{column.name: None for column in Base.metadata.tables["operational_alerts"].columns}]
    rows["operational_alerts"][0].update(id="alert",code="queue_overdue",fingerprint="queue_overdue:"+long_id)
    _normalize_rows(list(Base.metadata.sorted_tables), rows)
    delivery = rows["delivery_tasks"][0]["id"]
    assert delivery != long_id
    assert rows["audit_logs"][0]["target_id"] == delivery
    assert rows["test_deliveries"][0]["snapshot"]["source_delivery_id"] == delivery
    assert rows["test_deliveries"][0]["snapshot"]["post_text"] == long_id
    assert rows["operational_alerts"][0]["fingerprint"] == "queue_overdue:" + rows["telegram_channels"][0]["id"]


def test_cooldowns_follow_remapped_subject_and_reservation_ids():
    from scripts.migrate_sqlite_to_database import _normalize_rows

    rows = {table.name: [] for table in Base.metadata.sorted_tables}
    old = "synthetic:" + "a" * 40
    for name in ("telegram_users", "workspaces", "delivery_tasks", "test_deliveries"):
        row = dict.fromkeys(Base.metadata.tables[name].columns.keys())
        row["id"] = old
        rows[name].append(row)
    post = dict(subject=f"user:{old}", reserved_by=f"post:{old}:2", next_allowed_at=None)
    trial = dict(subject=f"workspace:{old}", reserved_by=f"trial:{old}", next_allowed_at=None)
    route = dict(subject=f"routes:{old}", reserved_by="3", next_allowed_at=None)
    rows["forward_cooldowns"] = [post, trial, route]
    _normalize_rows(list(Base.metadata.sorted_tables), rows)
    assert post["subject"] == f"user:{rows['telegram_users'][0]['id']}"
    assert route["subject"] == f"routes:{rows['telegram_users'][0]['id']}"
    assert route["reserved_by"] == "3"
    assert post["reserved_by"] == f"post:{rows['delivery_tasks'][0]['id']}:2"
    assert trial["subject"] == f"workspace:{rows['workspaces'][0]['id']}"
    assert trial["reserved_by"] == f"trial:{rows['test_deliveries'][0]['id']}"


def test_naive_sqlite_timestamps_are_explicit_utc():
    from scripts.migrate_sqlite_to_database import _normalize_rows
    rows = {table.name: [] for table in Base.metadata.sorted_tables}
    row = {column.name: None for column in TelegramUser.__table__.columns}
    timestamp = datetime(2026, 10, 16, 3, 15, 1, 123456)
    row.update(id="user", created_at=timestamp, updated_at=timestamp.replace(tzinfo=timezone.utc))
    rows["telegram_users"] = [row]
    _normalize_rows(list(Base.metadata.sorted_tables), rows)
    assert row["created_at"].tzinfo == timezone.utc
    assert row["created_at"] == timestamp.replace(tzinfo=timezone.utc)
    assert row["updated_at"] == timestamp.replace(tzinfo=timezone.utc)


def test_legacy_delivery_image_option_uses_historical_migration(tmp_path):
    from sqlalchemy import MetaData
    from apps.api.app.db.models import DeliveryTask, Subscription, TelegramChannel, Workspace
    source = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    now = datetime.now(timezone.utc)
    try:
        _upgrade(source, "20260826_0004")
        _upgrade(target, "head")
        metadata = MetaData()
        metadata.reflect(source)
        records = [
            (TelegramUser, {"id":"user", "telegram_id":123, "first_name":"Synthetic"}),
            (Workspace, {"id":"workspace", "name":"Synthetic"}),
            (TelegramChannel, {"id":"channel", "workspace_id":"workspace", "telegram_chat_id":-123, "title":"Synthetic"}),
            (XSource, {"id":"source", "username":"synthetic", "display_name":"Synthetic"}),
            (Subscription, {"id":"subscription", "workspace_id":"workspace", "created_by_user_id":"user", "channel_id":"channel", "x_source_id":"source", "include_images":False}),
            (XPost, {"id":"post", "x_post_id":"123", "x_source_id":"source", "author_x_user_id":"123", "text":"Synthetic", "x_created_at":now}),
            (DeliveryTask, {"id":"delivery", "workspace_id":"workspace", "subscription_id":"subscription", "channel_id":"channel", "post_id":"post"}),
        ]
        with source.begin() as connection:
            for model, values in records:
                table = metadata.tables[model.__tablename__]
                values["created_at"] = now
                if "updated_at" in table.c:
                    values["updated_at"] = now
                connection.execute(table.insert(), values)
        copy_database(source, target)
        with target.connect() as connection:
            assert connection.execute(select(DeliveryTask.include_images)).scalar_one() is False
            assert connection.execute(select(DeliveryTask.template_layout)).scalar_one() == "auto"
    finally:
        source.dispose()
        target.dispose()


@pytest.mark.parametrize('statement',[
    'DELETE FROM platform_policies',
    'UPDATE platform_policies SET version=2',
    'UPDATE platform_policies SET x_daily_request_limit=10',
])
def test_platform_seed_target_must_be_exactly_initial(tmp_path,statement):
    source=create_engine(f"sqlite:///{tmp_path/'source-policy.db'}")
    target=create_engine(f"sqlite:///{tmp_path/'target-policy.db'}")
    try:
        _upgrade(source,'head');_upgrade(target,'head')
        with target.begin() as c:c.execute(text(statement))
        with pytest.raises(RuntimeError,match='平台策略'):
            copy_database(source,target)
    finally:source.dispose();target.dispose()


def test_missing_source_platform_policy_rejected(tmp_path):
    source=create_engine(f"sqlite:///{tmp_path/'source-policy.db'}")
    target=create_engine(f"sqlite:///{tmp_path/'target-policy.db'}")
    try:
        _upgrade(source,'head');_upgrade(target,'head')
        with source.begin() as c:c.execute(text('DELETE FROM platform_policies'))
        with pytest.raises(RuntimeError,match='平台策略'):
            copy_database(source,target)
    finally:source.dispose();target.dispose()


def test_channel_alert_fingerprint_and_source_snapshot_remap(tmp_path):
    from apps.api.app.db import OperationalAlert, TelegramChannel, TelegramUser, Workspace
    source = create_engine(f"sqlite:///{tmp_path / 'channel-source.db'}")
    target = create_engine(f"sqlite:///{tmp_path / 'channel-target.db'}")
    _upgrade(source, 'head')
    _upgrade(target, 'head')
    source_id, channel_id = 'source-' + 'a' * 40, 'channel-' + 'b' * 40
    user_id = 'user-' + 'c' * 40
    now = datetime.now(timezone.utc)
    try:
        with source.begin() as db:
            db.execute(TelegramUser.__table__.insert(), {'id': user_id, 'telegram_id': 9090, 'first_name': 'Synthetic'})
            db.execute(Workspace.__table__.insert(), {'id': 'workspace', 'name': 'Synthetic', 'personal_owner_user_id': user_id})
            db.execute(TelegramChannel.__table__.insert(), {'id': channel_id, 'workspace_id': 'workspace', 'telegram_chat_id': -9090, 'title': 'Synthetic', 'alert_recipient_user_ids': [user_id]})
            db.execute(XSource.__table__.insert(), {'id': source_id, 'username': 'synthetic', 'display_name': 'Synthetic'})
            for code in ('source_invalid', 'channel_permission_lost'):
                db.execute(OperationalAlert.__table__.insert(), {'id': code, 'fingerprint': f'{code}:{channel_id}', 'code': code,
                    'detail': {'source_ids': [source_id]} if code == 'source_invalid' else {},
                    'first_observed_at': now, 'last_observed_at': now})
        copy_database(source, target)
        with target.connect() as db:
            mapped_source = db.scalar(select(XSource.id))
            mapped_channel = db.scalar(select(TelegramChannel.id))
            mapped_user = db.scalar(select(TelegramUser.id))
            assert db.scalar(select(TelegramChannel.alert_recipient_user_ids)) == [mapped_user]
            assert mapped_user != user_id
            rows = db.execute(select(OperationalAlert.__table__)).mappings().all()
        assert mapped_source != source_id and mapped_channel != channel_id
        for row in rows:
            assert row['fingerprint'] == f"{row['code']}:{mapped_channel}"
            if row['code'] == 'source_invalid': assert row['detail']['source_ids'] == [mapped_source]
    finally:
        source.dispose()
        target.dispose()


def test_audit_target_remap_keeps_private_references_attached():
    from scripts.migrate_sqlite_to_database import _normalize_rows
    tables = list(Base.metadata.sorted_tables)
    rows = {table.name: [] for table in tables}
    references = {
        "user": "telegram_users", "telegram_user": "telegram_users",
        "workspace_x_credential": "workspaces", "workspace_x_source": "workspace_x_sources",
        "workspace_creation_code": "workspace_creation_codes", "workspace_code_redemption": "workspace_code_redemptions",
        "workspace_invitation": "workspace_invitations", "channel_binding_request": "channel_binding_requests",
        "forward_key": "forward_keys",
    }
    old = "synthetic-" + "a" * 40
    for name in set(references.values()):
        row = dict.fromkeys(Base.metadata.tables[name].columns.keys())
        row["id"] = old
        rows[name].append(row)
    child = dict.fromkeys(Base.metadata.tables["forward_keys"].columns.keys())
    child.update(id="child", parent_key_id=old)
    rows["forward_keys"].append(child)
    for kind in references:
        audit = dict.fromkeys(Base.metadata.tables["audit_logs"].columns.keys())
        audit.update(id=kind, target_type=kind, target_id=old)
        rows["audit_logs"].append(audit)
    _normalize_rows(tables, rows)
    assert child["parent_key_id"] == rows["forward_keys"][0]["id"]
    for audit in rows["audit_logs"]:
        assert audit["target_id"] != old
        assert audit["target_id"] == rows[references[audit["target_type"]]][0]["id"]

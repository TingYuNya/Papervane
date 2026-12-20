import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def test_initial_migration_upgrades_temporary_sqlite_database(tmp_path: Path, monkeypatch, caplog) -> None:
    database_path = tmp_path / "migration.db"
    database_url = f"sqlite:///{database_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    from apps.api.app.config import get_settings

    get_settings.cache_clear()
    config = Config("alembic.ini")
    activity = logging.getLogger("papervane.migration_probe")
    command.upgrade(config, "head")

    activity.warning("after_upgrade")
    assert "after_upgrade" in caplog.text
    inspector = inspect(create_engine(database_url))
    tables = set(inspector.get_table_names())
    assert {
        "alembic_version",
        "telegram_users",
        "workspaces",
        "workspace_members",
        "web_sessions",
        "audit_logs",
        "telegram_channels",
        "x_sources",
        "workspace_x_sources",
        "subscriptions",
        "channel_authorizations",
        "channel_binding_requests",
        "bot_poll_states",
        "x_posts",
        "x_post_media",
        "delivery_tasks",
        "test_deliveries",
        "alert_scan_states",
        "operational_alerts",
        "alert_notifications",
        "data_deletion_requests",
        "platform_policies",
        "x_request_days",
        "forward_keys",
        "forward_cooldowns",
    } <= tables
    delivery_columns = {column["name"] for column in inspector.get_columns("delivery_tasks")}
    assert {
        "include_images",
        "previous_telegram_message_id",
        "reviewed_by_user_id",
        "review_action",
        "reviewed_at",
    } <= delivery_columns
    delivery_foreign_keys = {tuple(key["constrained_columns"]): key for key in inspector.get_foreign_keys("delivery_tasks")}
    review_foreign_key = delivery_foreign_keys[("reviewed_by_user_id",)]
    assert review_foreign_key["referred_table"] == "telegram_users"
    assert review_foreign_key["referred_columns"] == ["id"]
    assert review_foreign_key["options"].get("ondelete") == "SET NULL"
    get_settings.cache_clear()


def test_delivery_option_migration_backfills_subscription_setting(tmp_path: Path, monkeypatch) -> None:
    database_path = tmp_path / "delivery-option.db"
    database_url = f"sqlite:///{database_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    from apps.api.app.config import get_settings

    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20260826_0004")
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("PRAGMA foreign_keys=OFF"))
        connection.execute(
            text("""
                INSERT INTO subscriptions (
                    id, workspace_id, created_by_user_id, channel_id, x_source_id,
                    include_originals, include_quotes, include_replies, include_reposts,
                    include_images, status, created_at, updated_at
                ) VALUES (
                    'subscription-1', 'workspace-1', 'user-1', 'channel-1', 'source-1',
                    true, true, false, false, false, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
            """)
        )
        connection.execute(
            text("""
                INSERT INTO delivery_tasks (
                    id, workspace_id, subscription_id, channel_id, post_id,
                    status, attempt_count, created_at, updated_at
                ) VALUES (
                    'task-1', 'workspace-1', 'subscription-1', 'channel-1', 'post-1',
                    'queued', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
            """)
        )
    engine.dispose()

    command.upgrade(config, "head")

    engine = create_engine(database_url)
    with engine.connect() as connection:
        include_images = connection.execute(
            text("SELECT include_images FROM delivery_tasks WHERE id = 'task-1'")
        ).scalar_one()
    engine.dispose()
    assert include_images == 0
    get_settings.cache_clear()


def test_alert_migration_roundtrip_preserves_existing_tables(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'alerts.db'}"
    monkeypatch.setenv('DATABASE_URL', database_url)
    from apps.api.app.config import get_settings
    get_settings.cache_clear()
    config = Config('alembic.ini')
    command.upgrade(config, '20261015_0008')
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO telegram_users (id,telegram_id,first_name,is_platform_admin,created_at,updated_at) VALUES ('original',7,'Original',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT last_scan_status FROM alert_scan_states WHERE id=1')).scalar() == 'never'
    command.downgrade(config, '20261015_0008')
    assert 'alert_notifications' not in inspect(engine).get_table_names()
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.execute(text("SELECT first_name FROM telegram_users WHERE id='original'")).scalar() == 'Original'
    engine.dispose()
    get_settings.cache_clear()


def test_media_url_migration_preserves_all_legacy_post_values_and_unknown_metadata(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'media-urls.db'}"
    monkeypatch.setenv('DATABASE_URL', database_url)
    from apps.api.app.config import get_settings
    get_settings.cache_clear()
    config = Config('alembic.ini')
    command.upgrade(config, '20261016_0018')
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text('PRAGMA foreign_keys=OFF'))
        connection.execute(text("""INSERT INTO x_posts
            (id,x_post_id,x_source_id,author_x_user_id,conversation_id,text,x_created_at,is_reply,is_quote,is_repost,created_at)
            VALUES ('post','200','source','author','conversation','😀 原文 https://t.co/original',CURRENT_TIMESTAMP,0,1,0,CURRENT_TIMESTAMP)"""))
        columns = [col['name'] for col in inspect(connection).get_columns('x_posts')]
        before = connection.execute(text('SELECT '+','.join(columns)+' FROM x_posts')).all()
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT '+','.join(columns)+' FROM x_posts')).all() == before
        assert connection.execute(text('SELECT media_short_urls FROM x_posts')).scalar_one() is None
    command.upgrade(config, 'head')
    command.downgrade(config, '20261016_0018')
    assert {"forward_keys", "forward_cooldowns"}.isdisjoint(inspect(engine).get_table_names())
    assert "capture_required" not in {col["name"] for col in inspect(engine).get_columns("x_posts")}
    with engine.connect() as connection:
        assert connection.execute(text('SELECT '+','.join(columns)+' FROM x_posts')).all() == before
    engine.dispose()
    get_settings.cache_clear()

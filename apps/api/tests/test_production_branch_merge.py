from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, create_engine, select, text

from apps.api.app.db import Base


def upgrade_on_connection(connection, revision):
    config = Config('alembic.ini')
    config.attributes['connection'] = connection
    command.upgrade(config, revision)


def assert_branch_merge_preserves_data(engine, starting_revision):
    with engine.begin() as connection:
        upgrade_on_connection(connection, starting_revision)
    metadata = MetaData()
    metadata.reflect(engine)
    now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    samples = {
        'telegram_users': dict(id='user-1', telegram_id=12345, first_name='保留用户', created_at=now, updated_at=now),
        'workspaces': dict(id='workspace-1', name='保留工作空间', personal_owner_user_id='user-1', created_at=now, updated_at=now),
        'workspace_members': dict(id='member-1', workspace_id='workspace-1', user_id='user-1', role='operator', created_at=now),
        'web_sessions': dict(id='session-1', user_id='user-1', token_hash='synthetic-hash', expires_at=now, created_at=now),
        'x_sources': dict(id='source-1', username='synthetic', display_name='原始来源', stream_rule_id='global-rule', last_seen_post_id='123', created_at=now, updated_at=now),
        'workspace_x_sources': dict(id='link-1', workspace_id='workspace-1', x_source_id='source-1', created_by_user_id='user-1', created_at=now, updated_at=now),
        'telegram_channels': dict(id='channel-1', workspace_id='workspace-1', telegram_chat_id=-1234, title='原始频道', created_at=now, updated_at=now),
        'subscriptions': dict(id='subscription-1', workspace_id='workspace-1', x_source_id='source-1', channel_id='channel-1', created_by_user_id='user-1', created_at=now, updated_at=now),
        'x_posts': dict(id='post-1', x_post_id='123', x_source_id='source-1', author_x_user_id='author-1', text='原帖正文保持不变', x_created_at=now, created_at=now),
        'x_post_media': dict(id='media-1', post_id='post-1', media_key='photo-1', media_type='photo', url='https://example.com/original.jpg', created_at=now),
        'delivery_tasks': dict(id='delivery-1', workspace_id='workspace-1', subscription_id='subscription-1', channel_id='channel-1', post_id='post-1', status='sent', telegram_message_id=12345, redis_message_id='123-0', enqueued_at=now, created_at=now, updated_at=now),
        'bot_poll_states': dict(service_name='telegram-bot', next_update_id=98765, updated_at=now),
        'audit_logs': dict(id='audit-1', actor_user_id='user-1', workspace_id='workspace-1', action='synthetic.preserved', target_type='delivery', target_id='delivery-1', created_at=now),
    }
    if 'is_demo' in metadata.tables['web_sessions'].c:
        samples['web_sessions']['is_demo'] = False
    if 'workspace_x_credentials' in metadata.tables:
        samples['workspace_x_sources'].update(stream_rule_id='private-rule', last_seen_post_id='456')
        samples['workspace_x_credentials'] = dict(workspace_id='workspace-1', encrypted_token='synthetic-encrypted-value', token_fingerprint='f' * 64, created_at=now, updated_at=now)
    with engine.begin() as connection:
        for name, values in samples.items():
            connection.execute(metadata.tables[name].insert().values(**values))
        before = {
            table.name: connection.execute(select(table).order_by(*table.primary_key.columns)).all()
            for table in metadata.sorted_tables if table.name != 'alembic_version'
        }
    with engine.begin() as connection:
        upgrade_on_connection(connection, 'head')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT version_num FROM alembic_version')).scalars().all() == ['20261220_0025']
        assert connection.execute(text("SELECT capture_required FROM x_posts")).scalar_one() == 0
        assert connection.execute(text("SELECT require_video FROM subscriptions")).scalar_one() == 0
        for table in metadata.sorted_tables:
            if table.name != 'alembic_version':
                assert connection.execute(select(table).order_by(*table.primary_key.columns)).all() == before[table.name], table.name
        assert compare_metadata(MigrationContext.configure(connection, opts={'compare_type': True}), Base.metadata) == []
        assert connection.execute(text("SELECT role FROM workspace_members WHERE id='member-1'")).scalar_one() == 'operator'
        if starting_revision == '20261005_0008':
            assert connection.execute(text("SELECT last_seen_post_id FROM workspace_x_sources WHERE id='link-1'")).scalar_one() == '456'
        else:
            assert connection.execute(text("SELECT last_seen_post_id FROM workspace_x_sources WHERE id='link-1'")).scalar_one() == '123'
    with engine.begin() as connection:
        upgrade_on_connection(connection, 'head')


@pytest.mark.parametrize('starting_revision', ['20260826_0006', '20261016_0017', '20261005_0008'])
def test_both_migration_branches_preserve_every_existing_column(tmp_path, starting_revision):
    engine = create_engine(f"sqlite:///{tmp_path / 'merge.db'}")
    try:
        assert_branch_merge_preserves_data(engine, starting_revision)
    finally:
        engine.dispose()


def test_migration_graph_has_one_merged_head():
    script = ScriptDirectory.from_config(Config('alembic.ini'))
    assert script.get_heads() == ['20261220_0025']
    assert script.get_revision('20261220_0025').down_revision == '20261220_0024'
    assert script.get_revision('20261220_0024').down_revision == '20261217_0023'
    assert script.get_revision('20261217_0023').down_revision == '20261217_0022'
    assert script.get_revision('20261217_0022').down_revision == '20261018_0021'
    assert script.get_revision('20261018_0021').down_revision == '20261017_0020'
    assert script.get_revision('20261017_0020').down_revision == '20261016_0019'
    assert script.get_revision('20261016_0019').down_revision == '20261016_0018'
    assert set(script.get_revision('20261016_0018').down_revision) == {'20261016_0017', '20261005_0008'}

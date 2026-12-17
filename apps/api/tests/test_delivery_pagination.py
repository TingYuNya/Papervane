from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, XPost
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_workspace_resources import login


def seed_history(client, app, settings, count=105):
    workspace, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=88001)
    stamp = datetime(2026, 10, 15, tzinfo=timezone.utc)
    with app.state.database.session_factory() as db:
        for index in range(count):
            post = XPost(x_post_id=str(1000 + index), x_source_id=source['id'], author_x_user_id='44196397',
                         text='唯一历史内容 100%_匹配' if index == 0 else f'历史 {index}', x_created_at=stamp)
            db.add(post)
            db.flush()
            db.add(DeliveryTask(id=f'{index:036d}', workspace_id=workspace, channel_id=channel['id'],
                                subscription_id=rule['id'], post_id=post.id, status=DeliveryTaskStatus.sent,
                                created_at=stamp, updated_at=stamp))
        db.commit()
    return workspace, channel, source, rule


def test_cursor_reads_beyond_100_without_duplicates_when_new_rows_arrive(client, app, settings):
    workspace, channel, source, rule = seed_history(client, app, settings)
    path = f'/api/v1/workspaces/{workspace}/deliveries/page'
    first = client.get(path).json()
    assert len(first['items']) == 50
    with app.state.database.session_factory() as db:
        stamp = datetime(2026, 10, 16, tzinfo=timezone.utc)
        post = XPost(x_post_id='9999', x_source_id=source['id'], author_x_user_id='44196397', text='新到记录', x_created_at=stamp)
        db.add(post)
        db.flush()
        db.add(DeliveryTask(workspace_id=workspace, channel_id=channel['id'], subscription_id=rule['id'], post_id=post.id, created_at=stamp))
        db.commit()
    second = client.get(path, params={'cursor': first['next_cursor']}).json()
    third = client.get(path, params={'cursor': second['next_cursor']}).json()
    ids = [row['id'] for page in (first, second, third) for row in page['items']]
    assert ids == [f'{index:036d}' for index in reversed(range(105))]
    assert third['next_cursor'] is None
    assert client.get(path).json()['items'][0]['post_text'] == '新到记录'


def test_search_covers_old_history_and_escapes_like_wildcards(client, app, settings):
    workspace, _, _, _ = seed_history(client, app, settings)
    path = f'/api/v1/workspaces/{workspace}/deliveries/page'
    assert all(row['post_text'] != '唯一历史内容 100%_匹配' for row in client.get(path).json()['items'])
    for term in ('唯一历史内容', '%_', '1000'):
        result = client.get(path, params={'search': term, 'status': 'sent'}).json()
        assert [row['x_post_id'] for row in result['items']] == ['1000']
    assert client.get(path, params={'search': '唯一历史内容', 'status': 'failed'}).json()['items'] == []
    assert len(client.get(path, params={'search': 'OPENAI'}).json()['items']) == 50


def test_cursor_is_scoped_and_input_is_bounded(client, app, settings):
    workspace, _, _, _ = seed_history(client, app, settings, 3)
    own_path = f'/api/v1/workspaces/{workspace}/deliveries/page'
    assert client.get(own_path, params={'limit': 0}).status_code == 422
    assert client.get(own_path, params={'limit': 201}).status_code == 422
    assert client.get(own_path, params={'search': 'x' * 201}).status_code == 422
    other_workspace = login(client, settings, 88002)['current_workspace']['id']
    assert client.get(own_path).status_code == 404
    other_path = f'/api/v1/workspaces/{other_workspace}/deliveries/page'
    assert client.get(other_path, params={'cursor': f'{2:036d}'}).status_code == 404
    assert client.get(other_path).json() == {'items': [], 'next_cursor': None}


def test_status_change_of_anchor_does_not_break_remaining_page(client, app, settings):
    workspace, _, _, _ = seed_history(client, app, settings, 3)
    path = f'/api/v1/workspaces/{workspace}/deliveries/page'
    first = client.get(path, params={'status': 'sent', 'limit': 1}).json()
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, first['next_cursor'])
        task.status = DeliveryTaskStatus.failed
        task.updated_at += timedelta(seconds=1)
        db.commit()
    page = client.get(path, params={'status': 'sent', 'cursor': first['next_cursor']}).json()
    assert len(page['items']) == 2
    with app.state.database.session_factory() as db:
        assert len(db.scalars(select(DeliveryTask)).all()) == 3

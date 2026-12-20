import pytest
from sqlalchemy import select, func
from apps.api.app.db import DeliveryTask, TestDelivery, XPostMedia, Subscription, TelegramChannel, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login, create_source
from apps.api.tests.test_post_pipeline import envelope, FakePostApi
from apps.collector.service import CollectorService

@pytest.fixture
def preview_setup(client, app, settings):
    workspace, channel, source, rule = seed_history(client, app, settings, 1)
    return workspace, channel, source, rule


def body(channel, source, **changes):
    return dict(channel_id=channel['id'], x_source_id=source['id'], sample_delivery_id='0'*36, **changes)

@pytest.mark.parametrize('media_type,expected', [(None, False), ('photo', True), ('video', False), ('animated_gif', False)])
def test_photo_requirement_is_input_filter_and_preview_is_read_only(preview_setup, client, app, media_type, expected):
    workspace, channel, source, rule = preview_setup
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        if media_type:
            db.add(XPostMedia(post_id=task.post_id, media_key='media', media_type=media_type, url='https://example.com/image.jpg', position=0))
        db.get(TelegramChannel, channel['id']).template_layout = 'text_first'
        db.commit()
    app.state.test_delivery_api = None
    response = client.post(f'/api/v1/workspaces/{workspace}/subscriptions/preview', json=body(channel, source, require_image=True, include_images=False))
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['matched'] is expected
    assert data['reason'] == ('matched' if expected else 'image_required')
    assert data['template_layout'] == 'text_first' and data['media_types'] == []
    assert data['media'] == []
    assert bool(data['messages']) is expected
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count(TestDelivery.id))) == 0
        assert db.scalar(select(func.count(DeliveryTask.id))) == 1
        assert not db.get(Subscription, rule['id']).require_image


def test_preview_type_filter_and_origin_role_scope(preview_setup, client, app, settings):
    workspace, channel, source, _ = preview_setup
    path=f'/api/v1/workspaces/{workspace}/subscriptions/preview'
    result=client.post(path,json=body(channel,source,include_originals=False))
    assert result.json()['reason']=='post_type_filtered' and result.json()['messages']==[]
    assert client.post(path,json=body(channel,source),headers={'origin':'https://evil.example'}).status_code==403
    other_source=create_source(client,workspace,'otheraccount')
    assert client.post(path,json=body(channel,other_source)).status_code==404
    other=login(client,settings,88002)['current_workspace']['id']
    assert client.post(path,json=body(channel,source)).status_code==404
    assert client.post(f'/api/v1/workspaces/{other}/subscriptions/preview',json=body(channel,source)).status_code==404
    login(client,settings,88001)
    with app.state.database.session_factory() as db:
        db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace)).role=WorkspaceRole.viewer
        db.commit()
    assert client.post(path,json=body(channel,source)).status_code==403


@pytest.mark.parametrize('include_images', [True, False])
@pytest.mark.parametrize('media_count', [1, 2])
def test_preview_removes_only_confirmed_attachment_url_regardless_of_media_setting(preview_setup, client, app, include_images, media_count):
    app.state.settings.telegram_bot_username = 'sky_demo_bot'
    workspace, channel, source, _ = preview_setup
    original = '正文 https://t.co/article\nhttps://t.co/media'
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        task.post.text = original
        task.post.media_short_urls = ['https://t.co/media']
        for index in range(media_count):
            db.add(XPostMedia(post_id=task.post_id, media_key=f'media{index}', media_type='photo', url=f'https://pbs.twimg.com/media{index}.jpg', position=index))
        task.post.source.display_name = '作者😀'
        username = task.post.source.username
        post_url = f'https://x.com/{username}/status/{task.post.x_post_id}'
        db.commit()
    result = client.post(f'/api/v1/workspaces/{workspace}/subscriptions/preview',
                        json=body(channel, source, include_images=include_images))
    assert result.status_code == 200, result.text
    data = result.json()
    assert len(data['messages']) == 1
    assert data['post_text'] == original
    rendered = data['messages'][0]['text']
    assert 'https://t.co/media' not in rendered
    assert data['media_types'] == (['photo'] * media_count if include_images else [])
    assert len(data['media']) == (media_count if include_images else 0)
    if include_images:
        assert data['media'][0]['preview_url'] == data['media'][0]['url']
    assert 'https://t.co/article' in rendered
    assert ' · X / ' in rendered
    assert data['messages'][0]['original_link']
    assert data['messages'][0]['entities'][0]['type'] == 'italic'
    if include_images and media_count == 2:
        assert data['messages'][0]['kind'] == 'album'
    assert rendered == (f'正文 https://t.co/article\n\n— 作者😀 · X / {username}\n'
                        '发布于 2026-10-15 08:00 北京时间\n\n在 X 查看原帖  ·  @sky_demo_bot')
    assert [e['url'] for e in data['messages'][0]['entities'] if e['type'] == 'text_link'] == [
        post_url, 'https://t.me/sky_demo_bot',
    ]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(DeliveryTask)).post.text == original


def test_requirement_persists_and_controls_real_fanout(preview_setup, client, app):
    workspace, channel, source, rule=preview_setup
    path=f'/api/v1/workspaces/{workspace}/subscriptions/{rule["id"]}'
    assert client.patch(path,json={'require_image':True,'include_images':False}).json()['require_image'] is True
    collector=CollectorService(app.state.database.session_factory,FakePostApi())
    photo=envelope(source['id'],post_id='887711')
    assert collector.process_envelope(photo)
    no_photo=envelope(source['id'],post_id='887712')
    no_photo.includes['media'].clear()
    assert collector.process_envelope(no_photo)
    with app.state.database.session_factory() as db:
        tasks=db.scalars(select(DeliveryTask).where(DeliveryTask.id != '0'*36)).all()
        assert len(tasks)==1 and tasks[0].post.x_post_id=='887711' and not tasks[0].include_images
    assert client.patch(path,json={'require_image':None}).status_code==422


def test_create_requirement_and_preview_rejects_foreign_sample(preview_setup, client, app, settings, monkeypatch):
    workspace, channel, source, _ = preview_setup
    from apps.api.tests.test_workspace_resources import create_channel
    target = create_channel(client, workspace, -100998811)
    from apps.api.tests.test_x_integration import FakeXApi, configure_workspace_api
    from apps.api.app.db import ChannelStatus
    configure_workspace_api(client, app, workspace, FakeXApi(), monkeypatch)
    with app.state.database.session_factory() as db:
        record = db.get(TelegramChannel, target['id'])
        record.status = ChannelStatus.active
        record.bot_can_post = True
        db.commit()
    response = client.post(f'/api/v1/workspaces/{workspace}/subscriptions', json=dict(channel_id=target['id'], x_source_id=source['id'], require_image=True))
    assert response.status_code == 201 and response.json()['require_image'] is True
    assert client.get(f'/api/v1/workspaces/{workspace}/subscriptions/{response.json()["id"]}').json()['require_image'] is True
    other = login(client, settings, 88002)['current_workspace']['id']
    own_channel = create_channel(client, other, -100998812)
    own_source = create_source(client, other, 'openai')
    result = client.post(f'/api/v1/workspaces/{other}/subscriptions/preview', json=body(own_channel, own_source))
    assert result.status_code == 404


def test_requirement_migration_defaults_old_rules_to_false(tmp_path):
    from sqlalchemy import create_engine, text, inspect
    from alembic import command
    from alembic.config import Config
    from scripts.migrate_sqlite_to_database import _upgrade
    engine = create_engine(f'sqlite:///{tmp_path / "rules.db"}')
    _upgrade(engine, '20261016_0015')
    with engine.begin() as db:
        db.execute(text("INSERT INTO subscriptions (id,workspace_id,channel_id,x_source_id,include_originals,include_quotes,include_replies,include_reposts,include_images,status,created_at,updated_at) VALUES ('r','w','c','s',1,1,0,0,0,'paused',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
    _upgrade(engine, 'head')
    with engine.connect() as db:
        assert db.execute(text("SELECT require_image,include_images,status FROM subscriptions WHERE id='r'")).one() == (0,0,'paused')
    config = Config('alembic.ini')
    with engine.begin() as connection:
        config.attributes['connection'] = connection
        command.downgrade(config,'20261016_0015')
    assert 'require_image' not in {column['name'] for column in inspect(engine).get_columns('subscriptions')}
    _upgrade(engine,'head')
    engine.dispose()


@pytest.mark.parametrize("media_types,also_photo,expected", [
    ([], False, False),
    (["animated_gif"], False, False),
    (["photo"], False, False),
    (["video"], False, True),
    (["video"], True, False),
    (["photo", "video"], True, True),
])
def test_video_rule_is_independent_of_photo_and_delivery_layout(
    client, app, preview_setup, media_types, also_photo, expected
):
    workspace, channel, source, rule = preview_setup
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        for i, kind in enumerate(media_types):
            db.add(XPostMedia(post_id=task.post_id, media_key=str(i), media_type=kind,
                              url="https://example.test/preview", position=i))
        db.commit()
    path = f"/api/v1/workspaces/{workspace}/subscriptions"
    options = dict(require_image=also_photo, require_video=True, include_images=False)
    saved = client.patch(f"{path}/{rule['id']}", json=options)
    assert saved.status_code == 200 and saved.json()["require_video"] is True
    preview = client.post(path + "/preview", json=body(channel, source, **options))
    assert preview.status_code == 200
    assert preview.json()["matched"] is expected
    assert not preview.json()["media"]
    if not expected:
        assert preview.json()["reason"] == ("image_required" if also_photo else "video_required")
    assert client.patch(f"{path}/{rule['id']}", json={"require_video": None}).status_code == 422

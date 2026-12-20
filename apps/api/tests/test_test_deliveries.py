from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest
from sqlalchemy import select

from apps.api.app.db import AuditLog, DeliveryTask, TelegramChannel, TestDelivery, Workspace, WorkspaceMember, WorkspaceRole, XPost, XPostMedia
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login
from apps.bot.telegram_api import TelegramApiError, TelegramUpload
from apps.post_content import repost_key
from apps.runtime_guard import OperationTimeout
from apps.worker.media import MediaPreparationError


class FakeApi:
    def __init__(self, errors=()):
        self.calls = []
        self.errors = list(errors)
        self.on_call = None
        self.next_id = 101

    def call(self, method, **params):
        self.calls.append((method, params))
        if self.on_call:
            self.on_call(len(self.calls))
        error = self.errors.pop(0) if self.errors else None
        if error:
            self.next_id += 1
            raise error
        count = len(params['media']) if method == 'sendMediaGroup' else 1
        messages = [{'message_id': self.next_id + index, 'chat': {'id': params['chat_id']}} for index in range(count)]
        self.next_id += count
        return messages if method == 'sendMediaGroup' else messages[0]


class FakeCache:
    download_timeout_seconds = 60

    def __init__(self, error=None):
        self.error = error

    def prepare(self, url, media_type, *, deadline=None):
        if self.error:
            raise self.error
        return TelegramUpload(BytesIO(b'picture'), 'test.jpg', 'image/jpeg', 7)


def setup_test(client, app, settings):
    workspace, channel, _, _ = seed_history(client, app, settings, 1)
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, f'{0:036d}').id = '00000000-0000-0000-0000-000000000000'
        db.commit()
    app.state.test_delivery_api = FakeApi()
    app.state.test_media_cache = FakeCache()
    return f'/api/v1/workspaces/{workspace}/test-deliveries', channel['id']


def prepare(client, path, channel_id, **kwargs):
    return client.post(path, json={"source_delivery_id": '00000000-0000-0000-0000-000000000000', "channel_id": channel_id, **kwargs})


def test_uncertain_post_blocks_original_channel_even_via_another_sample(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        task.status = 'uncertain'
        other = TelegramChannel(workspace_id=task.workspace_id, telegram_chat_id=-1009912398,
                                title='另一频道', bot_can_post=True, status='active')
        db.add(other)
        db.flush()
        other_task = DeliveryTask(workspace_id=task.workspace_id, channel_id=other.id, post_id=task.post_id, status='sent')
        db.add(other_task)
        db.commit()
        other_id, sample_id = other.id, other_task.id
    for sample in (record['source_delivery_id'], sample_id):
        blocked = prepare(client, path, channel_id, source_delivery_id=sample)
        assert blocked.status_code == 409 and '待核对' in blocked.json()['detail']
    refreshed = client.get(f"{path}/{record['id']}").json()
    assert not refreshed['can_send'] and '待核对' in refreshed['error_message']
    assert send(client, path, record['id']).status_code == 409
    assert not app.state.test_delivery_api.calls
    independent = prepare(client, path, other_id).json()
    assert send(client, path, independent['id']).json()['status'] == 'sent'


def test_uncertainty_during_media_preparation_stops_trial(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app)
    record = prepare(client, path, channel_id).json()
    prepare_media = app.state.test_media_cache.prepare

    def change_status(*args, **kwargs):
        with app.state.database.session_factory() as db:
            db.scalar(select(DeliveryTask)).status = 'uncertain'
            db.commit()
        return prepare_media(*args, **kwargs)

    app.state.test_media_cache.prepare = change_status
    result = send(client, path, record['id']).json()
    assert result['status'] == 'failed' and not app.state.test_delivery_api.calls
    assert '待核对' in result['error_message']


def test_uncertainty_after_first_part_stops_remaining_messages(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text='长' * 5000, count=0)
    record = prepare(client, path, channel_id).json()
    assert len(record['messages']) > 1

    def change_status(_):
        with app.state.database.session_factory() as db:
            db.scalar(select(DeliveryTask)).status = 'uncertain'
            db.commit()

    app.state.test_delivery_api.on_call = change_status
    result = send(client, path, record['id']).json()
    assert result['status'] == 'uncertain'
    assert len(app.state.test_delivery_api.calls) == 1


def send(client, path, record_id):
    return client.post(f'{path}/{record_id}/send', json={"confirmed": True})


def add_media(app, text='测试正文', count=1):
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000')
        task.post.text = text
        for index in range(count):
            db.add(XPostMedia(post_id=task.post_id, media_key=str(index), media_type='photo', url=f'https://pbs.twimg.com/{index}.jpg', position=index))
        db.commit()


def test_preview_snapshot_and_idempotent_send_does_not_touch_production(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    with app.state.database.session_factory() as db:
        workspace = db.scalar(select(Workspace))
        workspace.template_layout = 'text_first'
        db.commit()
    result = prepare(client, path, channel_id)
    assert result.status_code == 200, result.text
    record = result.json()
    assert record['status'] == 'prepared' and record['can_send']
    assert record['template_layout'] == 'text_first'
    assert record['messages'][0]['original_link']
    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        post.text = '后来修改'
        db.commit()
    assert client.get(f"{path}/{record['id']}").json()['post_text'] == record['post_text']
    assert send(client, path, record['id']).json()['status'] == 'sent'
    assert send(client, path, record['id']).json()['status'] == 'sent'
    assert len(app.state.test_delivery_api.calls) == 1
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000')
        assert task.telegram_message_id is None and task.attempt_count == 0
        assert task.status.value == 'sent'
        actions = db.scalars(select(AuditLog.action).where(AuditLog.target_type == 'test_delivery')).all()
        assert actions == ['test_delivery.prepared', 'test_delivery.confirmed', 'test_delivery.sent']


def test_origin_confirmation_and_custom_payload_are_rejected(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    assert prepare(client, path, channel_id, post_text='arbitrary').status_code == 422
    assert prepare(client, path, channel_id, media_url='https://example.com').status_code == 422
    assert client.post(path, headers={'Origin': 'https://evil.invalid'}, json={'source_delivery_id': '00000000-0000-0000-0000-000000000000', 'channel_id': channel_id}).status_code == 403
    record = prepare(client, path, channel_id).json()
    assert client.post(f"{path}/{record['id']}/send", json={'confirmed': False}).status_code == 422
    assert client.post(f"{path}/{record['id']}/send", json={'confirmed': 1}).status_code == 422
    assert client.post(f"{path}/{record['id']}/send", json={'confirmed': True}, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert not app.state.test_delivery_api.calls


@pytest.mark.parametrize('include_images', [True, False])
@pytest.mark.parametrize('media_count', [1, 2])
def test_media_preview_freezes_clean_text_and_author_without_changing_original(client, app, settings, include_images, media_count):
    path, channel_id = setup_test(client, app, settings)
    app.state.settings.telegram_bot_username = 'sky_demo_bot'
    original = '正文😀 https://t.co/article\nhttps://t.co/media'
    add_media(app, text=original, count=media_count)
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000')
        task.post.media_short_urls = ['https://t.co/media']
        task.include_images = include_images
        task.post.source.display_name = '作者😀'
        username = task.post.source.username
        post_url = f'https://x.com/{username}/status/{task.post.x_post_id}'
        db.commit()
    record = prepare(client, path, channel_id).json()
    message = record['messages'][0]
    album = include_images and media_count == 2
    assert len(record['messages']) == 1
    assert record['post_text'] == original
    assert record['media_types'] == (['photo'] * media_count if include_images else [])
    assert len(record['media']) == (media_count if include_images else 0)
    if include_images:
        assert record['media'][0]['preview_url'] == record['media'][0]['url']
    assert message['kind'] == ('album' if album else 'photo' if include_images else 'text')
    assert message['text'] == (f'正文😀 https://t.co/article\n\n— 作者😀 · X / {username}\n'
                               '发布于 2026-10-15 08:00 北京时间\n\n在 X 查看原帖  ·  @sky_demo_bot')
    assert message['original_link']
    assert message['entities'][0]['type'] == 'italic'
    assert [e['url'] for e in message['entities'] if e['type'] == 'text_link'] == [
        post_url, 'https://t.me/sky_demo_bot',
    ]
    app.state.settings.telegram_bot_username = 'new_name_bot'
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000')
        assert task.post.text == original
        task.post.text = '之后修改正文'
        task.post.source.display_name = '之后修改'
        task.post.source.username = 'changed_author'
        task.post.media_short_urls = []
        db.commit()
    assert client.get(f"{path}/{record['id']}").json()['messages'] == record['messages']
    assert send(client, path, record['id']).json()['status'] == 'sent'
    assert len(app.state.test_delivery_api.calls) == 1
    sent = app.state.test_delivery_api.calls[0][1]
    assert 'reply_markup' not in sent
    if album:
        assert app.state.test_delivery_api.calls[0][0] == 'sendMediaGroup'
        assert len(sent['media']) == media_count
        assert 'caption' not in sent['media'][1]
        sent = sent['media'][0]
    assert sent['caption' if include_images else 'text'] == message['text']
    assert sent['caption_entities' if include_images else 'entities'] == message['entities']
    if not include_images:
        assert sent['link_preview_options'] == {'is_disabled': True}
        assert [method for method, _ in app.state.test_delivery_api.calls] == ['sendMessage']


@pytest.mark.parametrize('include_images', [True, False])
def test_legacy_test_snapshot_keeps_original_text_and_layout(client, app, settings, include_images):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text='旧正文 https://t.co/media')
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000').include_images = include_images
        db.commit()
    record = prepare(client, path, channel_id).json()
    with app.state.database.session_factory() as db:
        item = db.get(TestDelivery, record['id'])
        snapshot = dict(item.snapshot)
        snapshot.pop('author_label')
        snapshot.pop('published_label')
        snapshot.pop('bot_username')
        snapshot['reply_markup'] = {'inline_keyboard': [[{'text': '原帖', 'url': snapshot['post_url']}]]}
        item.snapshot = snapshot
        db.commit()
    message = client.get(f"{path}/{record['id']}").json()['messages'][0]
    assert message['text'] == '旧正文 https://t.co/media\n\n在 X 查看原帖'
    assert message['entities'][0]['url'] == snapshot['post_url']
    assert send(client, path, record['id']).json()['status'] == 'sent'
    sent = app.state.test_delivery_api.calls[0][1]
    assert sent['caption' if include_images else 'text'] == message['text']
    assert 'link_preview_options' not in sent
    assert 'reply_markup' not in sent


@pytest.mark.parametrize('role', [WorkspaceRole.operator, WorkspaceRole.viewer])
def test_role_downgrade_revokes_all_test_access(client, app, settings, role):
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    with app.state.database.session_factory() as db:
        member = db.scalar(select(WorkspaceMember))
        member.role = role
        db.commit()
    assert client.get(path).status_code == 403
    assert client.get(f"{path}/{record['id']}").status_code == 403
    assert prepare(client, path, channel_id).status_code == 403
    assert send(client, path, record['id']).status_code == 403
    assert not app.state.test_delivery_api.calls


def test_tenant_and_creator_isolation(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    other = login(client, settings, 88002)
    other_path = f"/api/v1/workspaces/{other['current_workspace']['id']}/test-deliveries"
    assert client.get(path).status_code == 404
    assert client.get(f"{other_path}/{record['id']}").status_code == 404
    assert prepare(client, other_path, channel_id).status_code == 404
    with app.state.database.session_factory() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == other['current_workspace']['id']))
        db.add(WorkspaceMember(workspace_id=record_workspace(path), user_id=member.user_id, role=WorkspaceRole.admin))
        db.commit()
    assert client.get(path).json() == []
    assert client.get(f"{path}/{record['id']}").status_code == 404
    assert send(client, path, record['id']).status_code == 404


def record_workspace(path):
    return path.split('/')[-2]


@pytest.mark.parametrize('change', ['expired', 'permission', 'chat', 'bot'])
def test_confirmation_revalidates_preconditions(client, app, settings, change):
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    with app.state.database.session_factory() as db:
        item = db.get(TestDelivery, record['id'])
        if change == 'expired':
            item.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        elif change == 'permission':
            item.channel.bot_can_post = False
        elif change == 'chat':
            item.channel.telegram_chat_id = -100909090
        db.commit()
    if change == 'bot':
        app.state.test_delivery_api = None
    result = send(client, path, record['id'])
    assert result.status_code == {'expired': 200, 'permission': 409, 'chat': 409, 'bot': 503}[change]
    if change == 'expired':
        assert result.json()['status'] == 'expired'
    if change != 'bot':
        assert not app.state.test_delivery_api.calls


def test_without_bot_preview_is_disabled(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    app.state.test_delivery_api = None
    assert prepare(client, path, channel_id).status_code == 503


def test_trial_rate_limit_applies_to_next_channel_send(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    ids = [prepare(client, path, channel_id).json()['id'] for _ in range(2)]
    app.state.test_delivery_api.errors.append(TelegramApiError("sendMessage", 429, "synthetic", 180))
    assert send(client, path, ids[0]).json()["status"] == "failed"
    response = send(client, path, ids[1])
    assert response.status_code == 429 and int(response.headers["retry-after"]) > 150
    assert len(app.state.test_delivery_api.calls) == 1


def test_channel_cooldown_and_recent_history_limit(client, app, settings):
    from apps.api.app.db import ForwardCooldown
    path, channel_id = setup_test(client, app, settings)
    ids = [prepare(client, path, channel_id).json()['id'] for _ in range(12)]
    assert len(client.get(path).json()) == 10
    assert send(client, path, ids[0]).json()['status'] == 'sent'
    assert send(client, path, ids[1]).status_code == 429
    with app.state.database.session_factory() as db:
        first = db.get(TestDelivery, ids[0])
        first.started_at = datetime.now(timezone.utc) - timedelta(seconds=61)
        first.status = "sending"
        db.commit()
    assert send(client, path, ids[1]).status_code == 429
    with app.state.database.session_factory() as db:
        db.get(TestDelivery, ids[0]).status = "sent"
        db.commit()
    assert send(client, path, ids[1]).status_code == 429
    with app.state.database.session_factory() as db:
        db.scalar(select(ForwardCooldown)).next_allowed_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    assert send(client, path, ids[1]).json()['status'] == 'sent'


@pytest.mark.parametrize('error_code, expected', [(400, 'failed'), (403, 'failed'), (429, 'failed'), (500, 'uncertain'), (None, 'uncertain')])
def test_telegram_error_classification_is_safe_and_never_retries(client, app, settings, error_code, expected):
    path, channel_id = setup_test(client, app, settings)
    app.state.test_delivery_api = FakeApi([TelegramApiError('sendMessage', error_code, 'sensitive_token')])
    record = prepare(client, path, channel_id).json()
    result = send(client, path, record['id'])
    assert result.json()['status'] == expected, result.text
    assert 'sensitive_token' not in result.text
    assert send(client, path, record['id']).json()['status'] == expected
    assert len(app.state.test_delivery_api.calls) == 1


def test_primary_receipt_persists_before_second_message_failure(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text='x' * 5000, count=0)
    def check_second(index):
        if index == 2:
            with app.state.database.session_factory() as db:
                row = db.scalar(select(TestDelivery))
                assert row.telegram_message_id == 101 and row.status == 'sending'
    app.state.test_delivery_api = FakeApi([None, TelegramApiError('sendMessage', 400, 'rejected')])
    app.state.test_delivery_api.on_call = check_second
    record = prepare(client, path, channel_id).json()
    result = send(client, path, record['id']).json()
    assert result['status'] == 'uncertain'
    assert result['telegram_message_url'].endswith('/101')


@pytest.mark.parametrize('text', ['正文', ''])
def test_media_preparation_failure_sends_body_or_screenshot_once(client, app, settings, text, monkeypatch):
    from apps.worker import post_capture
    monkeypatch.setattr(post_capture, 'capture_post', lambda url: TelegramUpload(
        BytesIO(b'capture'), 'capture.jpg', 'image/jpeg', 7))
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text=text)
    app.state.test_media_cache = FakeCache(MediaPreparationError('media_network_error', retryable=True))
    record = prepare(client, path, channel_id).json()
    result = send(client, path, record['id']).json()
    assert result['status'] == 'sent'
    assert result['error_code'] == ('media_network_error_fallback' if text else 'post_capture_sent')
    assert send(client, path, record['id']).json()['status'] == 'sent'
    [(method, params)] = app.state.test_delivery_api.calls
    assert method == ('sendMessage' if text else 'sendPhoto')
    assert params['text' if text else 'caption'].startswith(text or 'X 原帖截图')
    assert params['entities' if text else 'caption_entities'][1]['url'] == record['post_url']


def test_test_delivery_timeout_never_sends_or_retries(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app)
    app.state.test_media_cache = FakeCache(MediaPreparationError("media_timeout", retryable=True))
    record = prepare(client, path, channel_id).json()
    for _ in range(2):
        result = send(client, path, record["id"]).json()
        assert result["status"] == "failed" and result["error_code"] == "test_delivery_preflight_timeout"
    assert not app.state.test_delivery_api.calls


def test_telegram_media_400_fallback(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app)
    app.state.test_delivery_api = FakeApi([TelegramApiError('sendPhoto', 400, 'bad media')])
    record = prepare(client, path, channel_id).json()
    result = send(client, path, record['id']).json()
    assert result['status'] == 'sent' and result['error_code'] == 'telegram_media_fallback'
    assert [call[0] for call in app.state.test_delivery_api.calls] == ['sendPhoto', 'sendMessage']


def test_preview_and_send_repost_with_mixed_media_after_first_ten(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, count=13)
    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        post.x_post_id = repost_key(post.x_source_id, "87654")
        items = sorted(post.media, key=lambda item: item.position)
        items[10].media_type = "animated_gif"
        items[11].media_type = "video"
        db.commit()
    record = prepare(client, path, channel_id).json()
    assert record["post_url"] == "https://x.com/i/web/status/87654"
    assert len(record["media"]) == 13
    assert [item["kind"] for item in record["messages"]] == ["text", "album", "animation", "album"]
    assert [k for item in record["messages"] for k in item["media_types"]] == record["media_types"]
    assert sum(item["original_link"] for item in record["messages"]) == 1
    assert send(client, path, record["id"]).json()["status"] == "sent"
    calls = app.state.test_delivery_api.calls
    assert [method for method, _ in calls] == ["sendMessage", "sendMediaGroup", "sendAnimation", "sendMediaGroup"]
    assert calls[0][1]["entities"][1]["url"] == record["post_url"]
    assert [len(calls[i][1]["media"]) for i in (1, 3)] == [10, 2]


@pytest.mark.parametrize("phase", ["before", "during", "after_first"])
def test_trial_timeout_never_replays_an_unknown_or_partial_result(client, app, settings, phase, caplog):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text="正文" * 3000)
    if phase == "before":
        app.state.test_media_cache = FakeCache(OperationTimeout("sensitive-timeout"))
    else:
        errors = [None] if phase == "after_first" else []
        app.state.test_delivery_api = FakeApi([*errors, OperationTimeout("sensitive-timeout")])
    record = prepare(client, path, channel_id).json()
    expected = "failed" if phase == "before" else "uncertain"
    for _ in range(2):
        result = send(client, path, record["id"]).json()
        assert result["status"] == expected and not result["can_send"]
        if phase == "after_first":
            assert result["telegram_message_url"].endswith("/101")
    assert len(app.state.test_delivery_api.calls) == {"before": 0, "during": 1, "after_first": 2}[phase]
    assert "sensitive-timeout" not in caplog.text


def test_permission_change_while_preparing_prevents_first_request(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app)

    class RevokingCache(FakeCache):
        def prepare(self, *args, **kwargs):
            with app.state.database.session_factory() as db:
                db.get(TelegramChannel, channel_id).bot_can_post = False
                db.commit()
            return super().prepare(*args, **kwargs)

    app.state.test_media_cache = RevokingCache()
    record = prepare(client, path, channel_id).json()
    result = send(client, path, record["id"]).json()
    assert result["status"] == "failed" and result["error_code"] == "test_delivery_revoked"
    assert app.state.test_delivery_api.calls == []


def test_trial_first_text_rejection_does_not_retry_as_media_fallback(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text="长" * 1500)
    app.state.test_delivery_api = FakeApi([TelegramApiError("sendMessage", 400, "text rejected")])
    record = prepare(client, path, channel_id).json()
    result = send(client, path, record["id"]).json()
    assert result["status"] == "failed"
    assert [method for method, _ in app.state.test_delivery_api.calls] == ["sendMessage"]


def test_stale_sending_is_uncertain_and_late_completion_cannot_overwrite(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    def become_stale(_):
        with app.state.database.session_factory() as db:
            item = db.get(TestDelivery, record['id'])
            item.started_at = datetime.now(timezone.utc) - timedelta(minutes=16)
            db.commit()
        assert client.get(f"{path}/{record['id']}").json()['status'] == 'uncertain'
    app.state.test_delivery_api.on_call = become_stale
    result = send(client, path, record['id']).json()
    assert result['status'] == 'uncertain'
    assert result['error_code'] == 'test_delivery_interrupted'
    assert result['telegram_message_url'].endswith('/101')
    assert len(app.state.test_delivery_api.calls) == 1


@pytest.mark.parametrize('same_record', [True, False])
def test_database_serializes_concurrent_sends(client, app, settings, same_record):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from fastapi.testclient import TestClient

    path, channel_id = setup_test(client, app, settings)
    first = prepare(client, path, channel_id).json()['id']
    second = first if same_record else prepare(client, path, channel_id).json()['id']
    barrier = Barrier(2)
    def concurrent_send(record_id):
        with TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost:5173'}, cookies=client.cookies) as thread_client:
            barrier.wait(timeout=5)
            return send(thread_client, path, record_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(concurrent_send, record_id) for record_id in (first, second)]
        results = [future.result(timeout=10) for future in futures]
    assert sorted(result.status_code for result in results) == ([200, 200] if same_record else [200, 429])
    assert len(app.state.test_delivery_api.calls) == 1


def test_source_settings_and_target_workspace_are_enforced(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app)
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000').include_images = False
        db.commit()
    record = prepare(client, path, channel_id).json()
    assert record['media_types'] == []
    assert record['include_images'] is False
    other = login(client, settings, 88002)
    with app.state.database.session_factory() as db:
        channel = TelegramChannel(workspace_id=other['current_workspace']['id'], telegram_chat_id=-1009912331,
                                  title='其他空间', bot_can_post=True, status='active')
        db.add(channel)
        db.commit()
        other_channel = channel.id
    login(client, settings, 88001)
    assert prepare(client, path, other_channel).status_code == 404


def test_no_origin_is_rejected(client, app, settings):
    from fastapi.testclient import TestClient
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    with TestClient(app, base_url='http://localhost', cookies=client.cookies) as no_origin:
        assert prepare(no_origin, path, channel_id).status_code == 403
        assert send(no_origin, path, record['id']).status_code == 403
    assert not app.state.test_delivery_api.calls


def test_channel_permission_telegram_error_does_not_fallback_or_notify(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app)
    app.state.test_delivery_api = FakeApi([TelegramApiError('sendPhoto', 400, 'chat not found')])
    record = prepare(client, path, channel_id).json()
    assert send(client, path, record['id']).json()['status'] == 'failed'
    assert len(app.state.test_delivery_api.calls) == 1


def test_empty_preview_rejected_and_missing_attachment_requires_capture(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text='')
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000').include_images = False
        db.commit()
    assert prepare(client, path, channel_id).status_code == 422
    assert client.get(path).json() == []
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, '00000000-0000-0000-0000-000000000000')
        task.include_images = True
        task.post.media[0].url = None
        db.commit()
    record = prepare(client, path, channel_id).json()
    assert record['messages'][0]['original_link'] and record['messages'][0]['kind'] == 'photo'
    result = send(client, path, record['id']).json()
    assert result['status'] == 'failed' and result['error_code'] == 'capture_unavailable'
    assert not app.state.test_delivery_api.calls


def test_completely_empty_post_is_rejected_without_creating_snapshot(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text='', count=0)
    assert prepare(client, path, channel_id).status_code == 422
    assert client.get(path).json() == []


def test_channel_with_only_test_history_cannot_be_deleted(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    with app.state.database.session_factory() as db:
        channel = TelegramChannel(workspace_id=record_workspace(path), telegram_chat_id=-1009912331,
                                  title='测试目标', bot_can_post=True, status='active')
        db.add(channel)
        db.commit()
        target_id = channel.id
    record = prepare(client, path, target_id).json()
    result = client.delete(f'/api/v1/workspaces/{record_workspace(path)}/channels/{target_id}')
    assert result.status_code == 409, result.text
    assert '测试发送记录' in result.json()['detail']
    assert client.get(f"{path}/{record['id']}").status_code == 200


def test_membership_revocation_while_waiting_for_channel_lock(client, app, settings):
    from sqlalchemy import event
    from sqlalchemy.sql.dml import Update
    path, channel_id = setup_test(client, app, settings)
    record = prepare(client, path, channel_id).json()
    revoked = False
    def revoke_after_dependency(conn, clauseelement, multiparams, params, execution_options):
        nonlocal revoked
        if isinstance(clauseelement, Update) and clauseelement.table.name == 'telegram_channels' and not revoked:
            revoked = True
            with app.state.database.session_factory() as db:
                member = db.scalar(select(WorkspaceMember))
                member.role = WorkspaceRole.viewer
                db.commit()
    event.listen(app.state.database.engine, 'before_execute', revoke_after_dependency)
    try:
        assert send(client, path, record['id']).status_code == 403
        assert not app.state.test_delivery_api.calls
    finally:
        event.remove(app.state.database.engine, 'before_execute', revoke_after_dependency)


def rule_draft(app, **changes):
    with app.state.database.session_factory() as db:
        task=db.get(DeliveryTask,'00000000-0000-0000-0000-000000000000')
        draft=dict(x_source_id=task.post.x_source_id,include_originals=True,include_quotes=False,
            include_replies=False,include_reposts=False,include_images=True,require_image=False,require_video=False)
    return {**draft,**changes}


@pytest.mark.parametrize('include_images',[False,True])
def test_rule_draft_snapshot_uses_current_options_not_historical_delivery(client,app,settings,include_images):
    path,channel_id=setup_test(client,app,settings)
    add_media(app)
    draft=rule_draft(app,include_images=include_images,require_image=True)
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask,'00000000-0000-0000-0000-000000000000').include_images=not include_images
        db.get(TelegramChannel,channel_id).template_layout='text_first'
        db.commit()
    result=prepare(client,path,channel_id,rule_draft=draft)
    assert result.status_code==200,result.text
    record=result.json()
    assert record['rule_draft']==draft and record['include_images'] is include_images
    assert record['media_types']==(['photo'] if include_images else [])
    assert record['template_layout']=='text_first' and record['can_send']
    assert app.state.test_delivery_api.calls==[]
    with app.state.database.session_factory() as db:
        db.get(TelegramChannel,channel_id).template_layout='auto'
        db.scalar(select(XPost)).text='changed after snapshot'
        db.commit()
    recovered=client.get(f"{path}/{record['id']}").json()
    assert recovered['rule_draft']==draft and recovered['post_text']==record['post_text']
    assert recovered['template_layout']=='text_first'
    assert send(client,path,record['id']).json()['status']=='sent'
    assert app.state.test_delivery_api.calls


@pytest.mark.parametrize('change',[{'include_originals':False},{'require_image':True}])
def test_unmatched_rule_draft_creates_no_test_and_sends_nothing(client,app,settings,change):
    path,channel_id=setup_test(client,app,settings)
    result=prepare(client,path,channel_id,rule_draft=rule_draft(app,**change))
    assert result.status_code==422
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TestDelivery)) is None
    assert app.state.test_delivery_api.calls==[]


@pytest.mark.parametrize('field',['include_originals','include_quotes','include_replies','include_reposts','include_images','require_image','require_video'])
def test_rule_draft_booleans_are_strict(client,app,settings,field):
    path,channel_id=setup_test(client,app,settings)
    assert prepare(client,path,channel_id,rule_draft=rule_draft(app,**{field:'false'})).status_code==422
    assert app.state.test_delivery_api.calls==[]


def test_rule_draft_source_binding_and_current_follow_are_required(client,app,settings):
    from apps.api.app.db import WorkspaceXSource,WorkspaceSourceStatus,XSource,XSourceStatus
    path,channel_id=setup_test(client,app,settings)
    draft=rule_draft(app)
    assert prepare(client,path,channel_id,rule_draft={**draft,'x_source_id':'00000000-0000-0000-0000-000000000001'}).status_code==404
    record=prepare(client,path,channel_id,rule_draft=draft).json()
    with app.state.database.session_factory() as db:
        link = db.scalar(select(WorkspaceXSource))
        link.status = WorkspaceSourceStatus.disabled
        db.commit()
    assert prepare(client,path,channel_id,rule_draft=draft).status_code==409
    assert not client.get(f"{path}/{record['id']}").json()['can_send']
    assert send(client,path,record['id']).status_code==409
    with app.state.database.session_factory() as db:
        link = db.scalar(select(WorkspaceXSource))
        link.status = WorkspaceSourceStatus.enabled
        db.get(XSource, draft['x_source_id']).status = XSourceStatus.invalid
        db.commit()
    assert prepare(client,path,channel_id,rule_draft=draft).status_code==409
    assert app.state.test_delivery_api.calls==[]


def test_rule_draft_repost_precedence_uses_collector_matcher(client,app,settings):
    path,channel_id=setup_test(client,app,settings)
    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        post.is_reply = True
        post.is_repost = True
        db.commit()
    assert prepare(client,path,channel_id,rule_draft=rule_draft(app,include_replies=True)).status_code==422
    assert prepare(client,path,channel_id,rule_draft=rule_draft(app,include_reposts=True)).status_code==200
    assert app.state.test_delivery_api.calls==[]

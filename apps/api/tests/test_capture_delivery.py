from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    DeliveryTask,
    ForwardCooldown,
    TelegramChannel,
    TelegramUser,
    TestDelivery,
)
from apps.api.tests.test_message_sender import payload
from apps.api.tests.test_test_deliveries import (
    FakeApi,
    FakeCache,
    add_media,
    prepare,
    send,
    setup_test,
)
from apps.bot.telegram_api import TelegramApiError, TelegramUpload
from apps.runtime_guard import OperationTimeout
from apps.worker import post_capture
from apps.worker.media import MediaPreparationError
from apps.worker.sender import MessageSender, preview_messages


@pytest.fixture
def captures(monkeypatch):
    calls = []

    def capture(url):
        upload = TelegramUpload(BytesIO(b"synthetic"), "post.png", "image/png", 9)
        calls.append((url, upload))
        return upload

    monkeypatch.setattr(post_capture, "capture_post", capture)
    return calls


def mark_capture(app, *, restricted=False, images=True):
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        task.post.capture_required = True
        task.post.content_restricted = restricted
        task.include_images = images
        db.commit()


def test_busy_capture_is_deferred_without_sending(client, app, settings, monkeypatch):
    from apps.api.app.db import DeliveryTaskStatus
    from apps.api.tests.test_delivery_worker import (
        FakeDeliveryApi,
        build_worker,
        prepare_task,
    )

    message, _, _ = prepare_task(client, app, settings, telegram_id=79318, username="busy", post_id="700")
    mark_capture(app)

    def busy(_url):
        raise post_capture.CaptureUnavailable("capture_busy")

    monkeypatch.setattr(post_capture, "capture_post", busy)
    api = FakeDeliveryApi()
    worker, queue = build_worker(app, api)
    assert worker.process_message(message) == DeliveryTaskStatus.queued
    assert not api.calls and queue.acked == [message]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.next_attempt_at and task.last_error_code == "capture_busy"
        assert task.telegram_message_id is None and task.receipt_parts is None


def test_capture_preview_is_offline_and_matches_single_photo_with_footer(client, app, settings, captures):
    path, channel = setup_test(client, app, settings)
    add_media(app, count=2)
    mark_capture(app)
    app.state.test_media_cache = FakeCache(AssertionError("do not prepare original media"))
    record = prepare(client, path, channel).json()
    assert not captures and not app.state.test_delivery_api.calls
    assert record["media_types"] == ["photo"] and record["media"][0]["url"] is None
    [preview] = record["messages"]
    assert preview["kind"] == "photo" and preview["original_link"]
    assert "截图" in preview["text"] and "北京时间" in preview["text"]
    for _ in range(2):
        result = send(client, path, record["id"]).json()
        assert result["status"] == "sent" and result["error_code"] == "post_capture_sent"
        assert result["messages"] == record["messages"]
    [(url, photo)] = captures
    [(method, params)] = app.state.test_delivery_api.calls
    assert url == record["post_url"] and photo.file.closed
    assert method == "sendPhoto" and params["photo"] is photo
    assert params["caption"] == preview["text"] and params["caption_entities"] == preview["entities"]
    assert "reply_markup" not in params and "synthetic" not in str(result)


@pytest.mark.parametrize("restricted,images", [(True, True), (False, False)])
def test_restricted_or_text_only_never_captures(client, app, settings, captures, restricted, images):
    path, channel = setup_test(client, app, settings)
    mark_capture(app, restricted=restricted, images=images)
    record = prepare(client, path, channel).json()
    assert record["messages"][0]["kind"] == "text"
    app.state.test_delivery_api = FakeApi([TelegramApiError("sendMessage", 400, "content_rejected")])
    assert send(client, path, record["id"]).json()["status"] == "failed"
    assert not captures and len(app.state.test_delivery_api.calls) == 1


@pytest.mark.parametrize("code", ["capture_login_required", "capture_timeout", "capture_unavailable"])
def test_capture_unavailable_releases_trial_without_sending(client, app, settings, monkeypatch, code):
    path, channel = setup_test(client, app, settings)
    mark_capture(app)
    record = prepare(client, path, channel).json()

    def fail(url):
        raise post_capture.CaptureUnavailable(code)

    monkeypatch.setattr(post_capture, "capture_post", fail)
    result = send(client, path, record["id"]).json()
    assert result["status"] == "failed" and result["error_code"] == code
    assert "未" in result["error_message"] and not app.state.test_delivery_api.calls
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(ForwardCooldown))


def test_capture_rechecks_visibility_after_loading(client, app, settings, captures, monkeypatch):
    path, channel = setup_test(client, app, settings)
    mark_capture(app)
    record = prepare(client, path, channel).json()
    capture = post_capture.capture_post

    def withdraw(url):
        mark_capture(app, restricted=True)
        return capture(url)

    monkeypatch.setattr(post_capture, "capture_post", withdraw)
    result = send(client, path, record["id"]).json()
    assert result["status"] == "failed" and result["error_code"] == "test_delivery_revoked"
    assert not result["messages"] and not result["media"]
    assert not app.state.test_delivery_api.calls and captures[0][1].file.closed


@pytest.mark.parametrize("text,expected", [("", "sendPhoto"), ("有可用正文", "sendMessage")])
def test_failed_media_only_needs_capture_without_body(client, app, settings, captures, text, expected):
    path, channel = setup_test(client, app, settings)
    add_media(app, text=text)
    app.state.test_media_cache = FakeCache(MediaPreparationError("media_size_invalid", retryable=False))
    record = prepare(client, path, channel).json()
    result = send(client, path, record["id"]).json()
    assert result["status"] == "sent" and bool(captures) == (not text)
    [(method, _)] = app.state.test_delivery_api.calls
    assert method == expected


@pytest.mark.parametrize("text,kinds,error", [
    ("正文", (), TelegramApiError("sendMessage", 400, "content_rejected")),
    ("", ("photo",), TelegramApiError("sendPhoto", 400, "telegram_rejected")),
    ("", ("photo", "video"), TelegramApiError("sendMediaGroup", 413, "telegram_rejected")),
])
def test_first_definite_rejection_can_capture_once(captures, text, kinds, error):
    source = replace(payload(text, kinds), capture_allowed=True)
    api = FakeApi([error])
    primary = []
    result = MessageSender(api).send(source, primary.append)
    assert result.warning_code == "post_capture_sent" and primary == [102]
    assert [method for method, _ in api.calls] == [error.method, "sendPhoto"]
    assert len(captures) == 1 and captures[0][1].file.closed


@pytest.mark.parametrize("error", [
    TelegramApiError("sendPhoto", 400, "chat not found"),
    TelegramApiError("sendPhoto", 403, "forbidden"),
    TelegramApiError("sendPhoto", 429, "rate_limited"),
    TelegramApiError("sendPhoto", 500, "http_error"),
    TelegramApiError("sendPhoto", None, "invalid_response"),
    OperationTimeout(),
])
def test_never_replays_permission_limit_or_uncertain_request(captures, error):
    api = FakeApi([error])
    with pytest.raises(type(error)):
        MessageSender(api).send(replace(payload("", ("photo",)), capture_allowed=True), pytest.fail)
    assert not captures and len(api.calls) == 1


def test_partial_receipt_never_replays_whole_post(captures):
    source = replace(payload("长" * 5000, ()), capture_allowed=True)
    api = FakeApi([None, TelegramApiError("sendMessage", 400, "content_rejected")])
    primary = []
    with pytest.raises(TelegramApiError):
        MessageSender(api).send(source, primary.append)
    assert primary == [101] and not captures and len(api.calls) == 2


def test_rejected_capture_does_not_loop_or_send_text(captures):
    source = replace(payload("内容", ()), capture_allowed=True, capture_required=True)
    api = FakeApi([TelegramApiError("sendPhoto", 400, "telegram_rejected")])
    assert preview_messages(source)[0]["kind"] == "photo" and not captures
    with pytest.raises(TelegramApiError):
        MessageSender(api).send(source, pytest.fail)
    assert len(api.calls) == len(captures) == 1 and captures[0][1].file.closed


@pytest.mark.parametrize("accept_last", [True, False])
def test_media_only_waits_for_all_rejections_before_capture(captures, accept_last):
    source = replace(payload("", ("photo",) * 10 + ("animation",), "text_first"),
                     author_label="作者", capture_allowed=True)
    errors = [TelegramApiError("sendMediaGroup", 400, "telegram_rejected")]
    if not accept_last:
        errors.append(TelegramApiError("sendAnimation", 400, "telegram_rejected"))
    api = FakeApi(errors)
    result = MessageSender(api).send(source, lambda _: None)
    methods = ["sendMediaGroup", "sendAnimation"] + ([] if accept_last else ["sendPhoto"])
    assert [method for method, _ in api.calls] == methods
    assert "在 X 查看原帖" in api.calls[-1][1]["caption"]
    assert result.warning_code == ("media_partial_fallback" if accept_last else "post_capture_sent")
    assert bool(captures) == (not accept_last)


def test_unknown_capture_receipt_needs_review_and_keeps_slot(client, app, settings, captures):
    path, channel = setup_test(client, app, settings)
    mark_capture(app)
    record = prepare(client, path, channel).json()
    app.state.test_delivery_api = FakeApi([TelegramApiError("sendPhoto", None, "invalid_response")])
    for _ in range(2):
        assert send(client, path, record["id"]).json()["status"] == "uncertain"
    assert len(captures) == len(app.state.test_delivery_api.calls) == 1
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardCooldown))
    decision = client.post(f"{path}/{record['id']}/review", json={"action": "confirm_not_sent", "confirmed": True})
    assert decision.json()["status"] == "failed"
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(ForwardCooldown))


def test_slot_replaced_during_capture_prevents_send_and_preserves_new_owner(client, app, settings,
                                                                          captures, monkeypatch):
    path, channel = setup_test(client, app, settings)
    mark_capture(app)
    record = prepare(client, path, channel).json()
    capture = post_capture.capture_post

    def delayed_capture(url):
        with app.state.database.session_factory() as db:
            slot = db.scalar(select(ForwardCooldown))
            slot.reserved_by = "post:other:1"
            db.commit()
        return capture(url)

    monkeypatch.setattr(post_capture, "capture_post", delayed_capture)
    blocked = send(client, path, record["id"])
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
    assert captures[0][1].file.closed and not app.state.test_delivery_api.calls
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardCooldown)).reserved_by == "post:other:1"
        assert db.get(TestDelivery, record["id"]).error_code == "trial_cooldown"


def second_channel(app):
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        target = TelegramChannel(workspace_id=task.workspace_id, telegram_chat_id=-1001234567890,
                                 title="另一个频道", bot_can_post=True, status="active")
        db.add(target)
        db.commit()
        return target.id


def test_trial_reserves_per_user_across_channels_only_on_confirmation(client, app, settings, captures):
    path, channel = setup_test(client, app, settings)
    mark_capture(app)
    other = second_channel(app)
    one, two = [prepare(client, path, target).json() for target in (channel, other)]
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(ForwardCooldown))
    assert send(client, path, one["id"]).json()["status"] == "sent"
    same_channel = prepare(client, path, channel).json()
    same_block = send(client, path, same_channel["id"])
    assert same_block.status_code == 429 and 60 < int(same_block.headers["Retry-After"]) <= 300
    blocked = send(client, path, two["id"])
    assert blocked.status_code == 429 and 0 < int(blocked.headers["Retry-After"]) <= 300
    assert len(captures) == len(app.state.test_delivery_api.calls) == 1
    with app.state.database.session_factory() as db:
        assert db.get(TestDelivery, two["id"]).status == "prepared"
        db.scalar(select(ForwardCooldown)).next_allowed_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    assert send(client, path, two["id"]).json()["status"] == "sent"


def test_admin_bypasses_cooldown_but_not_same_channel_inflight(client, app, settings, captures):
    path, channel = setup_test(client, app, settings)
    with app.state.database.session_factory() as db:
        db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 88001)).is_platform_admin = True
        db.commit()
    first, second, third = [prepare(client, path, channel).json() for _ in range(3)]
    for item in (first, second):
        assert send(client, path, item["id"]).json()["status"] == "sent"
    with app.state.database.session_factory() as db:
        db.get(TestDelivery, second["id"]).status = "sending"
        db.commit()
    assert send(client, path, third["id"]).status_code == 429
    assert len(app.state.test_delivery_api.calls) == 2

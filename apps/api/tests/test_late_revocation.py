"""Change permissions or visibility after preparation but before external I/O."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    ChannelAuthorization, DeliveryTask, DeliveryTaskStatus, TelegramChannel, TelegramUser,
    WebSession, WorkspaceMember, WorkspaceRole, WorkspaceSourceStatus, WorkspaceXSource, XPost,
    XSource, XSourceStatus,
)
from apps.api.app.db import TestDelivery as PreviewRecord
from apps.api.tests.test_bot_service import FakeTelegramApi, build_service, private_message
from apps.api.tests.test_delivery_worker import FakeDeliveryApi, FakeMediaCache, build_worker, prepare_task
from apps.api.tests.test_test_deliveries import add_media, prepare, send, setup_test
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightTimeout
from apps.content_privacy import redact_test_snapshots


@pytest.mark.parametrize("change", ["rebound", "restricted"])
def test_preparation_cannot_cross_a_rebinding_or_new_restriction(client, app, settings, change):
    msg, channel, _ = prepare_task(client, app, settings, telegram_id=64141, username="safe_demo", post_id="75020")

    class LateChange(FakeMediaCache):
        def prepare(self, *args, **kwargs):
            with app.state.database.session_factory.begin() as db:
                if change == "rebound":
                    db.get(TelegramChannel, channel).disconnected_at = datetime.now(timezone.utc)
                else:
                    db.get(DeliveryTask, msg.task_id).post.content_restricted = True
            return super().prepare(*args, **kwargs)

    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api, media_cache=LateChange())
    assert worker.process_message(msg) == DeliveryTaskStatus.skipped
    assert not api.calls


@pytest.mark.parametrize("scope", ["workspace", "platform", "unfollow"])
@pytest.mark.parametrize("late", [False, True])
def test_disabled_source_stops_previously_queued_task(client, app, settings, late, scope):
    message, _, _ = prepare_task(client, app, settings, telegram_id=64149, username="orion", post_id="75021")

    def suspend():
        with app.state.database.session_factory.begin() as db:
            if scope == "workspace":
                db.scalar(select(WorkspaceXSource)).status = WorkspaceSourceStatus.disabled
            elif scope == "unfollow":
                link = db.scalar(select(WorkspaceXSource))
                if link is not None:
                    db.delete(link)
            else:
                db.scalar(select(XSource)).status = XSourceStatus.disabled

    class LateSuspend(FakeMediaCache):
        def prepare(self, *args, **kwargs):
            suspend()
            return super().prepare(*args, **kwargs)

    if not late:
        suspend()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api, media_cache=LateSuspend())
    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert not api.calls


@pytest.mark.parametrize("after_first", [False, True])
def test_logout_during_test_send_stops_remaining_parts(client, app, settings, after_first):
    path, channel = setup_test(client, app, settings)
    add_media(app, text="分段测试" * 1400, count=1)
    preview = prepare(client, path, channel).json()
    assert len(preview["messages"]) > 1

    def revoke(*_):
        with app.state.database.session_factory.begin() as db:
            for item in db.scalars(select(WebSession)):
                item.revoked_at = datetime.now(timezone.utc)

    class LoggingOutCache(FakeMediaCache):
        def prepare(self, *args, **kwargs):
            revoke()
            return super().prepare(*args, **kwargs)

    if after_first:
        app.state.test_delivery_api.on_call = revoke
    else:
        app.state.test_media_cache = LoggingOutCache()
    result = send(client, path, preview["id"]).json()
    assert len(app.state.test_delivery_api.calls) == int(after_first)
    assert result["status"] == ("uncertain" if after_first else "failed")
    assert result["error_code"] == "test_delivery_revoked"
    assert client.get("/api/v1/auth/me").status_code == 401


def test_reconnecting_same_channel_invalidates_prepared_confirmation(client, app, settings):
    path, channel = setup_test(client, app, settings)
    preview = prepare(client, path, channel).json()
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramChannel, channel).disconnected_at = datetime.now(timezone.utc)
    assert client.get(f"{path}/{preview['id']}").json()["can_send"] is False
    assert send(client, path, preview["id"]).status_code == 409
    assert not app.state.test_delivery_api.calls
    assert prepare(client, path, channel).json()["can_send"] is True


@pytest.mark.parametrize("legacy", [False, True])
def test_prepared_preview_is_erased_on_late_restriction(client, app, settings, legacy):
    path, channel = setup_test(client, app, settings)
    add_media(app, text="discard-this-private-sample", count=2)
    preview = prepare(client, path, channel).json()
    assert len(preview["media"]) == 2
    with app.state.database.session_factory.begin() as db:
        post = db.scalar(select(XPost))
        post.content_restricted = True
        if legacy:
            db.get(PreviewRecord, preview["id"]).snapshot = ["discard-this-private-sample"]
            db.flush()
        redact_test_snapshots(db, post.id)
        snapshot = db.get(PreviewRecord, preview["id"]).snapshot
        assert snapshot["media"] == [] and "discard-this-private-sample" not in str(snapshot)
    response = client.get(f"{path}/{preview['id']}")
    assert response.json()["status"] == "expired" and not response.json()["can_send"]
    assert "discard-this-private-sample" not in response.text and "pbs.twimg" not in response.text
    send(client, path, preview["id"])
    assert not app.state.test_delivery_api.calls


@pytest.mark.parametrize("sender", ["bot", "worker"])
@pytest.mark.parametrize("reason", ["preference", "membership", "authorization"])
def test_permission_notice_rechecks_each_recipient(client, app, settings, sender, reason):
    msg, channel_id, _ = prepare_task(client, app, settings, telegram_id=64321, username="revokes", post_id="75555")
    factory = app.state.database.session_factory
    with factory.begin() as db:
        channel = db.get(TelegramChannel, channel_id)
        chat_id = channel.telegram_chat_id
        for identity in (64323, 64324, -64325):
            user = TelegramUser(telegram_id=identity, first_name="测试")
            db.add(user)
            db.flush()
            db.add(WorkspaceMember(workspace_id=channel.workspace_id, user_id=user.id, role=WorkspaceRole.admin))
            db.add(ChannelAuthorization(channel_id=channel_id, telegram_user_id=user.id, telegram_role="administrator"))

    notified = []

    class ChangeOnFirstNotice(FakeDeliveryApi):
        def call(self, method, **params):
            if method == "sendMessage" and params["chat_id"] != chat_id:
                notified.append(params["chat_id"])
                if len(notified) == 1:
                    with factory.begin() as db:
                        channel = db.get(TelegramChannel, channel_id)
                        if reason == "preference":
                            channel.alert_recipient_user_ids = []
                        elif reason == "membership":
                            for member in db.scalars(select(WorkspaceMember)):
                                member.role = WorkspaceRole.viewer
                        else:
                            for auth in db.scalars(select(ChannelAuthorization)):
                                auth.telegram_role = "member"
            return super().call(method, **params)

    api = ChangeOnFirstNotice()
    if sender == "bot":
        bot = build_service(app, settings, api)
        bot._update_channels_for_permission(chat_id, False, source="test")
    else:
        api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 403, "Forbidden"))
        worker, _ = build_worker(app, api)
        assert worker.process_message(msg) == DeliveryTaskStatus.failed
    assert len(notified) == 1 and notified[0] > 0


def test_bot_reply_timeout_advances_cursor_and_does_not_expose_error(app, settings, caplog):
    class Offline(FakeTelegramApi):
        def call(self, method, **params):
            if method == "sendMessage" and params["chat_id"] == 101:
                raise TelegramPreflightTimeout("private sample")
            return super().call(method, **params)

    api = Offline()
    api.updates = [private_message("/id", user_id=i, update_id=i) for i in (101, 102)]
    bot = build_service(app, settings, api)
    bot.initialize()
    assert bot.poll_once() == 2 and bot.poll_once() == 0
    assert [(name, data["chat_id"]) for name, data in api.calls if name == "sendMessage"] == [("sendMessage", 102)]
    assert "reply_timeout" in caplog.text and "private sample" not in caplog.text

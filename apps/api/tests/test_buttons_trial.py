"""Exercise private-console trial buttons without sending to Telegram."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api.app.db import (
    AuditLog,
    ChannelStatus,
    DeliveryTask,
    TelegramChannel,
    TestDelivery,
    WebSession,
    WorkspaceMember,
    WorkspaceRole,
    XPost,
)
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_test_deliveries import add_media, prepare, send, setup_test
from apps.api.tests.test_workspace_resources import login
from apps.bot.telegram_api import TelegramApiError
from apps.content_privacy import redact_test_snapshots


def _prepare_preview(client, app, settings, *, text="按钮试发正文", media_count=0):
    setup_test(client, app, settings)
    if media_count or text != "按钮试发正文":
        add_media(app, text=text, count=media_count)
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    # Open the trial page, choose the only active channel, and choose the
    # newest delivery. The resulting page is a prepared preview.
    chat.press("trial", "trial", "trial")
    assert "尚未发送" in chat.last["text"]
    assert chat.key("trial.confirm")
    return chat


def test_trial_buttons_require_confirmation_and_reject_replay(client, app, settings):
    chat = _prepare_preview(client, app, settings, text="按钮试发正文", media_count=2)
    assert not app.state.test_delivery_api.calls

    chat.press("trial.confirm")
    send_key, send_message_id = chat.key("trial.send"), chat.view.message_id
    assert "确认后会在上述频道真实发布" in chat.last["text"]
    assert not app.state.test_delivery_api.calls

    chat.callback(send_key, send_message_id)
    assert "已发送" in chat.last["text"]
    calls_after_send = list(app.state.test_delivery_api.calls)
    assert calls_after_send

    # A callback captured from the confirmation page is one-time and must not
    # cause a second test-delivery send after the record has changed state.
    chat.callback(send_key, send_message_id)
    assert app.state.test_delivery_api.calls == calls_after_send


def test_trial_buttons_cancel_and_history_are_safe(client, app, settings):
    chat = _prepare_preview(client, app, settings)
    chat.press("trial.confirm")
    chat.press("home")
    assert not app.state.test_delivery_api.calls

    # Re-open the prepared record and send it through the explicit button.
    chat.say("/start")
    chat.press("trial", "trial", "trial", "trial.confirm", "trial.send")
    assert app.state.test_delivery_api.calls
    chat.press("trial.history")
    assert "我的试发记录" in chat.last["text"]
    assert chat.key("trial.view")


def test_trial_buttons_reject_changed_channel_and_hide_from_viewer(client, app, settings):
    _, channel_id = setup_test(client, app, settings)
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    workspace_id = chat.view.space_id
    chat.press("trial", "trial", "trial")
    chat.press("trial.confirm")
    send_key, send_message_id = chat.key("trial.send"), chat.view.message_id

    with app.state.database.session_factory.begin() as db:
        channel = db.get(TelegramChannel, channel_id)
        channel.status = ChannelStatus.disabled
        channel.bot_can_post = False

    chat.callback(send_key, send_message_id)
    assert "需要试发请重新生成预览" in chat.last["text"]
    assert not app.state.test_delivery_api.calls

    with app.state.database.session_factory.begin() as db:
        member = db.scalar(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        member.role = WorkspaceRole.viewer
    viewer = Chat(app, settings, 88001)
    viewer.say("/start")
    viewer.press("records")
    assert not any(button.action == "trial" for button in viewer.view.choices.values())


def test_trial_buttons_search_message_navigation_and_cancel(client, app, settings):
    setup_test(client, app, settings)
    add_media(app, text="长" * 5000, count=12)
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    chat.press("trial", "trial")
    chat.press("trial.search")
    chat.say("长")
    assert "搜索 长" in chat.last["text"]

    chat.press("trial")
    assert "预览 1/" in chat.last["text"]
    next_message = next(
        key for key, button in chat.view.choices.items()
        if button.action == "trial.view" and button.data.get("index") == 1
    )
    chat.callback(next_message, chat.view.message_id)
    assert "预览 2/" in chat.last["text"]

    chat.press("trial.confirm")
    cancel_key = next(
        key for key, button in chat.view.choices.items()
        if button.action == "trial.view" and button.label.startswith("取消")
    )
    chat.callback(cancel_key, chat.view.message_id)
    assert "试发 · 待确认" in chat.last["text"]
    assert not app.state.test_delivery_api.calls


def _alternate_samples(app):
    with app.state.database.session_factory.begin() as db:
        source = db.scalars(select(DeliveryTask)).one()
        other = TelegramChannel(workspace_id=source.workspace_id, telegram_chat_id=-1009912301,
                                title="备用频道", status="active", bot_can_post=True)
        post = XPost(x_source_id=source.post.x_source_id, x_post_id="12001", text="其他内容",
                     author_x_user_id=source.post.author_x_user_id, x_created_at=source.post.x_created_at)
        db.add_all([other, post])
        db.flush()
        same_post = DeliveryTask(workspace_id=source.workspace_id, post_id=source.post_id,
                                 channel_id=other.id, status="sent")
        other_post = DeliveryTask(workspace_id=source.workspace_id, post_id=post.id,
                                  channel_id=source.channel_id, status="sent")
        db.add_all([same_post, other_post])
        db.flush()
        return other.id, same_post.id, other_post.id


@pytest.mark.parametrize("state,age,expected", [
    ("uncertain", 61, 409), ("sending", 61, 429), ("sending", 16 * 60, 409),
])
def test_pending_trial_blocks_old_and_new_previews_across_samples(client, app, settings, state, age, expected):
    path, channel_id = setup_test(client, app, settings)
    other_id, same_post, other_post = _alternate_samples(app)
    first = prepare(client, path, channel_id).json()
    old = prepare(client, path, channel_id, source_delivery_id=same_post).json()
    with app.state.database.session_factory.begin() as db:
        trial = db.get(TestDelivery, first["id"])
        trial.status = state
        trial.started_at = datetime.now(UTC) - timedelta(seconds=age)
    for sample in (first["source_delivery_id"], same_post):
        blocked = prepare(client, path, channel_id, source_delivery_id=sample)
        assert blocked.status_code == 409 and "核对" in blocked.json()["detail"]
    refreshed = client.get(f"{path}/{old['id']}").json()
    assert not refreshed["can_send"] and "核对" in refreshed["error_message"]
    assert send(client, path, old["id"]).status_code == expected
    assert not app.state.test_delivery_api.calls
    assert prepare(client, path, channel_id, source_delivery_id=other_post).json()["can_send"]
    independent = prepare(client, path, other_id).json()
    assert send(client, path, independent["id"]).json()["status"] == "sent"


@pytest.mark.parametrize("state", ["queued", "processing"])
def test_active_delivery_blocks_trial_of_same_post_only(client, app, settings, state):
    path, channel_id = setup_test(client, app, settings)
    other, sample, _ = _alternate_samples(app)
    old = prepare(client, path, channel_id, source_delivery_id=sample).json()
    with app.state.database.session_factory.begin() as db:
        post_id = db.get(DeliveryTask, sample).post_id
        task = db.scalar(select(DeliveryTask).where(DeliveryTask.channel_id == channel_id,
                                                   DeliveryTask.post_id == post_id))
        task.status = state
    assert prepare(client, path, channel_id, source_delivery_id=sample).status_code == 409
    assert not client.get(f"{path}/{old['id']}").json()["can_send"]
    assert send(client, path, old["id"]).status_code == 409
    assert not app.state.test_delivery_api.calls
    assert prepare(client, path, other).json()["can_send"]


def test_trial_rechecks_duplicate_after_waiting_for_channel_lock(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    _, sample, _ = _alternate_samples(app)
    competing = prepare(client, path, channel_id, source_delivery_id=sample).json()
    current = prepare(client, path, channel_id).json()
    assert current["can_send"]
    changed = False

    def change_at_lock(conn, clause, multiparams, params, execution_options):
        nonlocal changed
        if (changed or not getattr(clause, "is_update", False)
                or clause.table.name != TelegramChannel.__tablename__):
            return
        changed = True
        with app.state.database.session_factory.begin() as db:
            trial = db.get(TestDelivery, competing["id"])
            trial.started_at = datetime.now(UTC) - timedelta(seconds=61)
            trial.status = "uncertain"

    engine = app.state.database.engine
    event.listen(engine, "before_execute", change_at_lock)
    try:
        result = send(client, path, current["id"])
    finally:
        event.remove(engine, "before_execute", change_at_lock)
    assert changed and result.status_code == 409
    assert "待核对" in result.json()["detail"] and not app.state.test_delivery_api.calls


def test_another_trial_becomes_uncertain_between_parts(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text="长文" * 2600, count=0)
    _, alternate, _ = _alternate_samples(app)
    older = prepare(client, path, channel_id, source_delivery_id=alternate).json()
    current = prepare(client, path, channel_id).json()

    def before_second_part(_):
        with app.state.database.session_factory.begin() as db:
            db.get(TestDelivery, older["id"]).status = "uncertain"

    app.state.test_delivery_api.on_call = before_second_part
    result = send(client, path, current["id"]).json()
    assert result["status"] == "uncertain" and "核对" in result["error_message"]
    assert not result["can_confirm_not_sent"]
    assert len(app.state.test_delivery_api.calls) == 1


@pytest.mark.parametrize("code,expected,reason", [
    (401, "failed", "凭据"), (404, "failed", "找不到目标"),
    (408, "failed", "超时"), (504, "uncertain", "网关超时"),
    (None, "uncertain", "无法确认"), (True, "uncertain", "无法确认"),
])
def test_trial_error_details_are_safe(client, app, settings, code, expected, reason):
    path, channel_id = setup_test(client, app, settings)
    trial = prepare(client, path, channel_id).json()
    app.state.test_delivery_api.errors = [TelegramApiError("sendMessage", code, "private-response")]
    result = send(client, path, trial["id"]).json()
    assert result["status"] == expected and reason in result["error_message"]
    assert result["error_code"] == (f"telegram_{code}" if type(code) is int else "telegram_network_uncertain")
    assert result["can_confirm_not_sent"] is (expected == "uncertain")
    assert "private-response" not in str(result)
    assert len(app.state.test_delivery_api.calls) == 1


def test_trial_history_reaches_older_pending_record(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    ids = [prepare(client, path, channel_id).json()["id"] for _ in range(12)]
    with app.state.database.session_factory.begin() as db:
        db.get(TestDelivery, ids[0]).status = "uncertain"
    assert len(client.get(path).json()) == 10
    pages = [client.get(path, params={"offset": n, "limit": 7}).json() for n in (0, 7)]
    assert [item["id"] for page in pages for item in page] == ids[::-1]
    assert pages[-1][-1]["can_confirm_not_sent"]
    for params in ({"offset": -1}, {"limit": 0}, {"limit": 11}):
        assert client.get(path, params=params).status_code == 422


def _unknown_trial(client, app, settings, *, partial=False):
    path, channel_id = setup_test(client, app, settings)
    if partial:
        add_media(app, text="分段" * 2600, count=0)
    item = prepare(client, path, channel_id).json()
    app.state.test_delivery_api.errors = [None] * int(partial) + [TelegramApiError("sendMessage", 504, "private-response")]
    result = send(client, path, item["id"]).json()
    assert result["status"] == "uncertain" and result["can_confirm_not_sent"] is not partial
    return path, result, f"{path}/{item['id']}/review"


@pytest.mark.parametrize("action,state", [("confirm_sent", "sent"), ("confirm_not_sent", "failed")])
def test_review_only_reconciles_and_keeps_cooldown_and_cause(client, app, settings, action, state):
    path, item, review = _unknown_trial(client, app, settings)
    assert prepare(client, path, item["channel_id"]).status_code == 409
    body = {"action": action, "confirmed": True}
    result = client.post(review, json=body).json()
    assert result["status"] == state and "人工核对" in result["error_message"]
    assert not result["can_send"] and not result["can_confirm_not_sent"]
    assert result["finished_at"] == item["finished_at"]
    assert client.get(f"{path}/{item['id']}").json() == result
    assert client.post(review, json=body).status_code == 409
    assert send(client, path, item["id"]).json() == result
    next_trial = prepare(client, path, item["channel_id"]).json()
    assert send(client, path, next_trial["id"]).status_code == 429
    assert len(app.state.test_delivery_api.calls) == 1
    with app.state.database.session_factory() as db:
        actions = db.scalars(select(AuditLog.action).where(AuditLog.target_id == item["id"])).all()
        assert actions.count(f"test_delivery.{action}") == 1
        assert "test_delivery.review_reason.telegram_504" in actions
        assert "private-response" not in str(actions)
        assert db.get(DeliveryTask, item["source_delivery_id"]).status.value == "sent"


def test_trial_review_never_claims_absence_after_partial_receipt(client, app, settings):
    _, item, review = _unknown_trial(client, app, settings, partial=True)
    assert item["telegram_message_url"].endswith("/101")
    rejected = client.post(review, json={"action": "confirm_not_sent", "confirmed": True})
    assert rejected.status_code == 409 and "回执" in rejected.json()["detail"]
    assert client.post(review, json={"action": "confirm_sent", "confirmed": True}).json()["status"] == "sent"
    assert len(app.state.test_delivery_api.calls) == 2


def test_trial_review_strict_confirmation_origin_and_creator(client, app, settings):
    path, _, review = _unknown_trial(client, app, settings)
    body = {"action": "confirm_not_sent", "confirmed": True}
    for invalid in ({"confirmed": 1}, {"confirmed": False}, {"action": "retry"}, {"other": True}):
        assert client.post(review, json={**body, **invalid}).status_code == 422
    assert client.post(review, json=body, headers={"Origin": "https://foreign.invalid"}).status_code == 403
    other_workspace = login(client, settings, 88002)["current_workspace"]["id"]
    with app.state.database.session_factory.begin() as db:
        uid = db.scalar(select(WorkspaceMember.user_id).where(WorkspaceMember.workspace_id == other_workspace))
        db.add(WorkspaceMember(workspace_id=path.split("/")[-2], user_id=uid, role=WorkspaceRole.admin))
    assert client.get(path).json() == []
    assert client.post(review, json=body).status_code == 404
    assert len(app.state.test_delivery_api.calls) == 1


@pytest.mark.parametrize("change,expected", [("logout", 401), ("demotion", 403), ("receipt", 409)])
def test_review_rechecks_authority_and_receipt_after_wait(client, app, settings, change, expected):
    _, item, review = _unknown_trial(client, app, settings)
    changed = False

    def change_before_lock(conn, clause, multiparams, params, execution_options):
        nonlocal changed
        if changed or getattr(clause, "text", "") != "BEGIN IMMEDIATE":
            return
        changed = True
        with app.state.database.session_factory.begin() as db:
            if change == "logout":
                db.scalar(select(WebSession)).revoked_at = datetime.now(UTC)
            elif change == "demotion":
                db.scalar(select(WorkspaceMember)).role = WorkspaceRole.operator
            else:
                db.get(TestDelivery, item["id"]).telegram_message_id = 233

    engine = app.state.database.engine
    event.listen(engine, "before_execute", change_before_lock)
    try:
        result = client.post(review, json={"action": "confirm_not_sent", "confirmed": True})
    finally:
        event.remove(engine, "before_execute", change_before_lock)
    assert changed and result.status_code == expected
    with app.state.database.session_factory() as db:
        assert db.get(TestDelivery, item["id"]).status == "uncertain"
    assert len(app.state.test_delivery_api.calls) == 1


def test_opposite_reviews_cannot_both_succeed(client, app, settings):
    _, _, review = _unknown_trial(client, app, settings)
    ready = Barrier(2)

    def submit(action):
        with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"},
                        cookies=client.cookies) as reviewer:
            ready.wait(timeout=5)
            return reviewer.post(review, json={"action": action, "confirmed": True}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(submit, action) for action in ("confirm_sent", "confirm_not_sent")]
        assert sorted(future.result(timeout=10) for future in results) == [200, 409]
    assert len(app.state.test_delivery_api.calls) == 1


def test_late_receipt_invalidates_manual_absence(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    trial_id = prepare(client, path, channel_id).json()["id"]
    detail = f"{path}/{trial_id}"

    def delayed_receipt(_):
        with app.state.database.session_factory.begin() as db:
            db.get(TestDelivery, trial_id).started_at = datetime.now(UTC) - timedelta(minutes=16)
        assert client.get(detail).json()["can_confirm_not_sent"]
        body = {"action": "confirm_not_sent", "confirmed": True}
        assert client.post(detail + "/review", json=body).json()["status"] == "failed"

    app.state.test_delivery_api.on_call = delayed_receipt
    result = send(client, path, trial_id).json()
    assert result["status"] == "uncertain" and not result["can_confirm_not_sent"]
    assert result["telegram_message_url"].endswith("/101") and "迟到" in result["error_message"]
    assert prepare(client, path, channel_id).status_code == 409
    assert len(app.state.test_delivery_api.calls) == 1


def test_late_visibility_change_cannot_persist_stale_preview(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text="过期的模拟正文")

    def revoke_before_insert(session, flush_context, instances):
        if not any(isinstance(row, TestDelivery) for row in session.new):
            return
        with app.state.database.session_factory.begin() as db:
            post = db.scalars(select(XPost)).one()
            post.content_restricted = True
            post.text = "仅限查看链接"
            post.media.clear()
            redact_test_snapshots(db, post.id)

    factory = app.state.database.session_factory
    event.listen(factory, "before_flush", revoke_before_insert)
    try:
        result = prepare(client, path, channel_id)
    finally:
        event.remove(factory, "before_flush", revoke_before_insert)
    assert result.status_code == 409 and "过期的模拟正文" not in result.text
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TestDelivery)) is None


def test_history_hides_legacy_snapshot_when_post_was_restricted(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    add_media(app, text="过期的模拟正文")
    trial = prepare(client, path, channel_id).json()
    with app.state.database.session_factory.begin() as db:
        db.scalars(select(XPost)).one().content_restricted = True
        db.get(TestDelivery, trial["id"]).status = "uncertain"
    detail = f"{path}/{trial['id']}"
    for response in (client.get(path), client.get(detail),
                     client.post(detail + "/review", json={"action": "confirm_sent", "confirmed": True})):
        assert response.status_code == 200
        assert "过期的模拟正文" not in response.text and "pbs.twimg.com" not in response.text

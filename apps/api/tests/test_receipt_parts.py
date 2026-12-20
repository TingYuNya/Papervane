"""Durable, ordered Telegram receipts, using local transports and databases only."""
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    DeliveryTask,
    ForwardCooldown,
)
from apps.api.app.db import DeliveryTaskStatus as Status
from apps.api.app.db import TestDelivery as Trial
from apps.api.tests import test_archive_workflow as archive
from apps.api.tests.test_delivery_worker import (
    FakeDeliveryApi,
    build_worker,
    prepare_task,
)
from apps.api.tests.test_message_sender import payload
from apps.api.tests.test_test_deliveries import add_media, prepare, send, setup_test
from apps.archive import engine
from apps.archive.store import Store
from apps.bot.telegram_api import TelegramApiError
from apps.worker.sender import MessageSender

ui = archive.ui


def text_part(number):
    return {"method": "sendMessage", "expected": 1, "message_ids": [number], "complete": True}


@pytest.mark.parametrize(("response", "expected"), [
    ([{}, {"message_id": 29}], [None, 29]),
    ([{"message_id": 18}], [18, None]),
    ([{"message_id": 18}, {"message_id": 18}], [18, None]),
    ([{"message_id": True}, {"message_id": 29, "chat": {"id": -900}}], [None, None]),
    ([{"message_id": 18, "chat": None}, {"message_id": 29}], [None, 29]),
    ([], [None, None]),
])
def test_incomplete_album_salvages_known_positions_and_stops(response, expected):
    api, records, primary = Mock(), [], []
    api.call.return_value = response
    content = payload("", ("photo", "photo", "animation"))
    with pytest.raises(ValueError, match="invalid_album_response"):
        MessageSender(api, on_receipts=lambda first, parts: records.append(parts)).send(content, primary.append)
    assert api.call.call_count == 1
    assert primary == [number for number in expected if number is not None][:1]
    assert records == [[{"method": "sendMediaGroup", "expected": 2, "message_ids": expected, "complete": False}]]


def test_cross_part_duplicate_is_incomplete_and_stops_before_next_part():
    api, records = Mock(), []
    api.call.return_value = {"message_id": 15, "chat": {"id": -1001}}
    with pytest.raises(ValueError, match="invalid_send_response"):
        MessageSender(api, on_receipts=lambda first, parts: records.append((first, parts))).send(
            payload("字" * 8100, ()))
    assert api.call.call_count == 2
    assert records == [(15, [text_part(15)]), (15, [text_part(15), {**text_part(None), "complete": False}])]


@pytest.mark.parametrize(("result", "ids"), [
    ({"message_id": 41}, [41]),
    ([{"message_id": 41}, {"message_id": 42}], [41, 42]),
    ([{"message_id": 41, "chat": {"id": -1001}}, {"message_id": 42}], [41, 42]),
])
def test_missing_chat_keeps_replay_evidence_but_never_confirms_delivery(result, ids):
    api, records = Mock(), []
    api.call.return_value = result
    content = payload("字" * 4200, ()) if len(ids) == 1 else payload("", ("photo", "photo", "animation"))
    with pytest.raises(ValueError, match="invalid_(send|album)_response"):
        MessageSender(api, on_receipts=lambda first, parts: records.append((first, parts))).send(content)
    assert api.call.call_count == 1
    [(first, [part])] = records
    assert first == 41 and part["message_ids"] == ids and part["complete"] is False


def long_task(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=75610, username="parts", post_id="7123")
    with app.state.database.session_factory.begin() as db:
        db.get(DeliveryTask, message.task_id).post.text = "字" * 4800
    return message


@pytest.mark.parametrize("limited", [False, True])
def test_worker_each_response_committed_before_next_request(client, app, settings, limited):
    message = long_task(client, app, settings)
    api, pending = FakeDeliveryApi(), []
    call = api.call

    def inspect(method, **params):
        with app.state.database.session_factory() as db:
            pending.append(db.get(DeliveryTask, message.task_id).receipt_parts)
        return call(method, **params)

    api.call = inspect
    if limited:
        api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 429, "limited", 30))
    worker, _ = build_worker(app, api)
    outcome = Status.uncertain if limited else Status.sent
    assert worker.process_message(message) == outcome
    assert worker.process_message(message) == outcome
    parts = [text_part(101), text_part(102)]
    assert pending == [None, parts[:1], parts]
    if not limited:
        parts.append({"method": "sendMediaGroup", "expected": 2, "message_ids": [103, 104], "complete": True})
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.telegram_message_id == 101 and task.receipt_parts == parts
        assert task.next_attempt_at is None
        assert (task.channel.publish_retry_at is not None) == limited
        assert len(db.scalars(select(ForwardCooldown)).all()) == 1


@pytest.mark.parametrize("after_commit", [False, True])
def test_worker_crash_during_second_receipt_never_replays(client, app, settings, monkeypatch, after_commit):
    message = long_task(client, app, settings)
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    record = worker._record_receipts

    def crash(claim, first, parts):
        if after_commit or len(parts) == 1:
            record(claim, first, parts)
        if len(parts) == 2:
            raise SystemExit()

    monkeypatch.setattr(worker, "_record_receipts", crash)
    with pytest.raises(SystemExit):
        worker.process_message(message)
    with app.state.database.session_factory.begin() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.status == Status.processing and task.telegram_message_id == 101
        assert task.receipt_parts == [text_part(101), text_part(102)][:2 if after_commit else 1]
        task.updated_at = datetime.now(UTC) - timedelta(minutes=11)
    restarted, _ = build_worker(app, api)
    assert restarted.process_message(replace(message, reclaimed=True)) == Status.uncertain
    assert len(api.calls) == 2


def test_worker_first_invalid_album_entry_still_prevents_manual_replay(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=75611, username="albums", post_id="7124")
    api = Mock()
    api.call.return_value = [{"message_id": False}, {"message_id": 71}]
    worker, _ = build_worker(app, api)
    assert worker.process_message(message) == Status.uncertain
    with app.state.database.session_factory() as db:
        workspace = db.get(DeliveryTask, message.task_id).workspace_id
    path = f"/api/v1/workspaces/{workspace}/deliveries/{message.task_id}"
    record = client.get(path).json()
    assert not record["can_retry"] and record["telegram_message_id"] == 71
    assert record["receipt_parts"] == [{"method": "sendMediaGroup", "expected": 2,
                                         "message_ids": [None, 71], "complete": False}]
    review = {"action": "retry", "confirm_original_not_sent": True, "expected_review_version": record["review_version"]}
    assert client.post(path + "/review", json=review).status_code == 409
    assert worker.process_message(message) == Status.uncertain
    assert api.call.call_count == 1


def test_worker_withdrawal_between_parts_keeps_previous_receipts(client, app, settings, monkeypatch):
    message = long_task(client, app, settings)
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    record = worker._record_receipts

    def revoke(claim, first, parts):
        record(claim, first, parts)
        if len(parts) == 2:
            with app.state.database.session_factory.begin() as db:
                db.get(DeliveryTask, message.task_id).channel.bot_can_post = False

    monkeypatch.setattr(worker, "_record_receipts", revoke)
    assert worker.process_message(message) == Status.uncertain
    assert worker.process_message(message) == Status.uncertain
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.receipt_parts == [text_part(101), text_part(102)]
        assert task.telegram_message_id == 101 and task.next_attempt_at is None
    assert len(api.calls) == 2


def test_trial_partial_album_blocks_absence_and_retry(client, app, settings):
    path, channel = setup_test(client, app, settings)
    add_media(app, count=2)
    trial_id = prepare(client, path, channel).json()["id"]
    api = app.state.test_delivery_api = Mock()
    api.call.return_value = [{}, {"message_id": 83}]
    result = send(client, path, trial_id).json()
    assert result["status"] == "uncertain" and not result["can_confirm_not_sent"]
    assert result["telegram_message_url"].endswith("/83")
    with app.state.database.session_factory() as db:
        record = db.get(Trial, trial_id)
        assert record.telegram_message_id == 83
        assert record.receipt_parts == [{"method": "sendMediaGroup", "expected": 2,
                                         "message_ids": [None, 83], "complete": False}]
        assert result["receipt_parts"] == record.receipt_parts
    review = {"action": "confirm_not_sent", "confirmed": True}
    assert client.post(f"{path}/{trial_id}/review", json=review).status_code == 409
    assert send(client, path, trial_id).json()["status"] == "uncertain"
    assert api.call.call_count == 1


def test_trial_late_429_keeps_all_accepted_text_parts(client, app, settings):
    path, channel = setup_test(client, app, settings)
    add_media(app, text="长" * 8100, count=0)
    trial_id = prepare(client, path, channel).json()["id"]
    app.state.test_delivery_api.errors = [None, None, TelegramApiError("sendMessage", 429, "limited", 95)]
    assert send(client, path, trial_id).json()["status"] == "uncertain"
    with app.state.database.session_factory() as db:
        record = db.get(Trial, trial_id)
        assert record.telegram_message_id == 101 and record.receipt_parts == [text_part(101), text_part(102)]
        assert record.channel.publish_retry_at is not None
        assert len(db.scalars(select(ForwardCooldown)).all()) == 1


@pytest.mark.parametrize("write_failure", [False, True])
def test_archive_preserves_committed_parts_after_restart(ui, tmp_path, monkeypatch, write_failure):
    monkeypatch.setattr(engine.source, "fetch_page", lambda *a, **kw: ([archive.post(1, "字" * 8100)], None, "5011"))
    key = archive.ready(ui)
    if write_failure:
        original = ui.store.receipt

        def fail_second(job, number, first, parts):
            if len(parts) == 2:
                raise sqlite3.OperationalError("busy")
            original(job, number, first, parts)

        monkeypatch.setattr(ui.store, "receipt", fail_second)
    else:
        ui.bot.api.errors = [None, None, TelegramApiError("sendMessage", 429, "limited", 60)]
    archive.advance(ui)
    stats, logs = Store(tmp_path, archive.OWNER).describe(key)
    assert stats == {"unknown": 1}
    assert logs[0]["receipt"] == 2 and logs[0]["body"] is None
    assert logs[0]["receipt_parts"] == [text_part(2), text_part(3)][:1 if write_failure else 2]
    ui.detail(key)
    page = ui.bot.api.pages[-1]["text"]
    assert ("已收 1 条回执 · #2" if write_failure else "已收 2 条回执 · #2、#3") in page
    assert "待核对" in page
    archive.advance(ui)
    assert len(ui.bot.api.sent) == (2 if write_failure else 3)


def test_archive_upgrade_keeps_old_single_receipt_unknown(tmp_path):
    with sqlite3.connect(tmp_path / "archive.sqlite") as db:
        db.execute("CREATE TABLE item(job INTEGER, post TEXT, stamp TEXT, body TEXT, state TEXT, "
                   "receipt INTEGER, note TEXT, PRIMARY KEY(job,post))")
        db.execute("INSERT INTO item VALUES (1,'1','stamp','body','sending',51,'')")
    for _ in range(2):
        stats, logs = Store(tmp_path, archive.OWNER).describe(1)
        assert stats == {"unknown": 1}
        assert logs[0]["receipt"] == 51 and logs[0]["receipt_parts"] is None
        assert archive.menu.receipt_summary(logs[0]) == "首条回执 #51 · 总数未知"


def test_archive_receipt_summary_is_bounded_and_ignores_invalid_entries():
    part = {"message_ids": [1, 2, 3, None, 4, 5, 6, True, "private"], "complete": False}
    assert archive.menu.receipt_summary({"receipt": 1, "receipt_parts": [part]}) == (
        "已收 6 条回执 · #1、#2、#3、#4、#5… · 回执不全")

"""A confirmation applies only to the revision the operator saw."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

from sqlalchemy import func, select

from apps.api.app.db import AuditLog, DeliveryTask, DeliveryTaskStatus, TelegramChannel
from apps.api.tests.test_channel_management import channel_setup as _channel_setup
from apps.api.tests.test_workspace_resources import create_channel, create_source

channel_setup = _channel_setup


def revision(item):
    return {"expected_updated_at": item["updated_at"]}


def test_channel_conflict_preserves_settings_rules_and_queue(client, channel_setup):
    s = channel_setup
    with s.factory() as db:
        task = db.scalar(select(DeliveryTask))
        task.status = DeliveryTaskStatus.queued
        task_id = task.id
        db.commit()
    original = client.get(s.path + "/details").json()["channel"]
    saved = client.patch(s.path, params=revision(original), json={"timezone": "UTC"})
    assert saved.status_code == 200
    assert client.patch(s.path, params=revision(original), json={"timezone": "Europe/London"}).status_code == 409
    assert client.post(s.path + "/disconnect", params=revision(original), json={"confirmed": True}).status_code == 409
    assert client.get(s.path).json()["timezone"] == "UTC"
    rule = f"/api/v1/workspaces/{s.workspace}/subscriptions/{s.rule}"
    assert client.get(rule).json()["status"] == "active"
    with s.factory() as db:
        assert db.get(DeliveryTask, task_id).status == DeliveryTaskStatus.queued
    result = client.post(s.path + "/disconnect", params=revision(saved.json()), json={"confirmed": True})
    assert result.status_code == 200
    assert result.json()["paused_subscriptions"] == result.json()["skipped_deliveries"] == 1


def test_remove_pending_channel_rechecks_revision(client, channel_setup):
    s = channel_setup
    original = create_channel(client, s.workspace)
    path = f"/api/v1/workspaces/{s.workspace}/channels/{original['id']}"
    with s.factory() as db:
        db.get(TelegramChannel, original["id"]).title = "已修改"
        db.commit()
    assert client.delete(path, params=revision(original)).status_code == 409
    current = client.get(path).json()
    assert current["title"] == "已修改"
    assert client.delete(path, params=revision(current)).status_code == 204


def test_rule_conflict_and_equivalent_utc_offsets(client, channel_setup):
    s = channel_setup
    path = f"/api/v1/workspaces/{s.workspace}/subscriptions/{s.rule}"
    original = client.get(path).json()
    stamp = datetime.fromisoformat(original["updated_at"])
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    local_time = stamp.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    saved = client.patch(path, params={"expected_updated_at": local_time}, json={"include_images": False})
    assert saved.status_code == 200
    assert client.patch(path, params=revision(original), json={"status": "paused"}).status_code == 409
    assert client.delete(path, params=revision(original)).status_code == 409
    current = client.get(path).json()
    assert current["status"] == "active" and not current["include_images"]
    assert client.delete(path, params=revision(saved.json())).status_code == 204


def test_invalid_version_cannot_bypass_confirmation(client, channel_setup):
    path = channel_setup.path
    before = client.get(path).json()
    for value in ("", "invalid", "0001-01-01T00:00:00+08:00"):
        result = client.patch(path, params={"expected_updated_at": value}, json={"timezone": "UTC"})
        assert result.status_code == 422
    assert client.get(path).json() == before


def test_old_source_confirmation_cannot_change_readded_link(client, channel_setup):
    s = channel_setup
    path = f"/api/v1/workspaces/{s.workspace}/x-sources/{s.source}"
    original = client.get(path).json()
    disabled = client.patch(path, params=revision(original), json={"enabled": False})
    assert disabled.status_code == 200
    assert client.post(path + "/unfollow", params=revision(disabled.json()), json={"confirmed": True}).status_code == 200
    new_link = create_source(client, s.workspace, original["username"])
    assert new_link["id"] == original["id"]
    assert client.patch(path, params=revision(original), json={"enabled": False}).status_code == 409
    assert client.post(path + "/unfollow", params=revision(original), json={"confirmed": True}).status_code == 409
    assert client.get(path).json()["workspace_status"] == "enabled"


def test_two_concurrent_rule_edits_can_only_commit_once(client, channel_setup):
    s = channel_setup
    path = f"/api/v1/workspaces/{s.workspace}/subscriptions/{s.rule}"
    params = revision(client.get(path).json())
    ready = Barrier(2, timeout=5)

    def edit(field):
        ready.wait()
        return client.patch(path, params=params, json={field: True}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(edit, ["include_replies", "include_reposts"])) == [200, 409]
    result = client.get(path).json()
    assert result["include_replies"] != result["include_reposts"]
    with s.factory() as db:
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.action == "subscription.update", AuditLog.target_id == s.rule
        )) == 1

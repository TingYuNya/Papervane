from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api.app.api import resources
from apps.api.app.db import (
    AuditLog, DeliveryTask, Subscription, SubscriptionStatus, WorkspaceMember, WorkspaceRole,
    XPostMedia, XSource, XSourceStatus,
)
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_workspace_resources import create_source, login
from apps.post_content import repost_key
from apps.x_api import XApiError, XUser


def public_lookup(monkeypatch, lookup):
    monkeypatch.setattr(resources, "build_public_x_provider",
                        lambda *args, **kwargs: SimpleNamespace(lookup_user=lookup))


def test_shared_source_404_or_account_reuse_never_pauses_other_spaces(client, app, settings, monkeypatch, caplog):
    first, _, source, rule = activate_pipeline(client, app, settings, telegram_id=75001)
    second, _, same, other = activate_pipeline(client, app, settings, telegram_id=75002)
    assert same["id"] == source["id"] and first != second

    def missing(username):
        raise XApiError(404, "not_found", "private-description")

    public_lookup(monkeypatch, missing)
    path = f"/api/v1/workspaces/{second}/x-sources/{source['id']}/verify"
    response = client.post(path)
    assert response.status_code == 422 and "未变" in response.json()["detail"]
    assert "private-description" not in response.text + caplog.text
    public_lookup(monkeypatch, lambda username: XUser("999999", username, "另一个用户"))
    assert client.post(path).status_code == 409
    with app.state.database.session_factory() as db:
        current = db.get(XSource, source["id"])
        assert current.status == XSourceStatus.active and current.x_user_id == "44196397"
        assert db.get(Subscription, rule["id"]).status == SubscriptionStatus.active
        assert db.get(Subscription, other["id"]).status == SubscriptionStatus.active
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "x_source.verification_failed"))
        assert audit.workspace_id == second


def test_read_can_timeout_without_writing_late_result(client, app, settings, monkeypatch, caplog):
    space = login(client, settings, 75003)["current_workspace"]["id"]
    pending = create_source(client, space, "privateexample")
    release = Event()
    finished = Event()

    def delayed(username):
        release.wait(timeout=30)
        finished.set()
        return XUser("112233", username, "late response")

    app.state.settings.x_api_timeout_seconds = 1
    public_lookup(monkeypatch, delayed)
    try:
        response = client.post(f"/api/v1/workspaces/{space}/x-sources/{pending['id']}/verify")
        assert response.status_code == 503 and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(timeout=15)
    assert "reason=timeout" in caplog.text and "privateexample" not in caplog.text
    with app.state.database.session_factory() as db:
        assert db.get(XSource, pending["id"]).status == XSourceStatus.pending_verification


def test_preview_keeps_all_attachments_and_links_public_repost(client, app, settings):
    space, channel, source, _ = seed_history(client, app, settings, 1)
    with app.state.database.session_factory.begin() as db:
        task = db.scalar(select(DeliveryTask))
        task.post.is_repost = True
        task.post.x_post_id = repost_key(source["id"], "123456")
        for index in range(12):
            db.add(XPostMedia(post_id=task.post_id, media_key=f"media{index}", media_type="photo",
                              url=f"https://pbs.twimg.com/media/{index}.jpg", position=index))
    response = client.post(f"/api/v1/workspaces/{space}/subscriptions/preview", json={
        "sample_delivery_id": task.id, "channel_id": channel["id"], "x_source_id": source["id"],
        "include_reposts": True,
    })
    assert response.status_code == 200
    preview = response.json()
    assert preview["post_url"] == "https://x.com/i/web/status/123456"
    assert len(preview["media"]) == len(preview["media_types"]) == 12
    assert preview["matched"] and len(preview["messages"]) >= 2


def test_official_mode_cannot_resume_after_credential_removed(client, app, settings):
    space, _, _, rule = activate_pipeline(client, app, settings, telegram_id=75004)
    path = f"/api/v1/workspaces/{space}/subscriptions/{rule['id']}"
    assert client.patch(path, json={"status": "paused"}).status_code == 200
    app.state.settings.x_collector_provider = "x_api"
    assert client.patch(path, json={"status": "active"}).status_code == 409
    assert client.get(path).json()["status"] == "paused"


@pytest.mark.parametrize("resource", ["channels", "subscriptions", "x-sources"])
def test_delete_rechecks_manager_after_waiting_for_lock(client, app, settings, resource, monkeypatch):
    from apps import platform_policy
    space, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=75005)
    target = {"channels": channel, "subscriptions": rule, "x-sources": source}[resource]
    original = platform_policy.lock_policy

    def before_lock(db):
        with app.state.database.session_factory.begin() as other:
            other.scalar(select(WorkspaceMember)).role = WorkspaceRole.viewer
        return original(db)

    monkeypatch.setattr(platform_policy, "lock_policy", before_lock)
    path = f"/api/v1/workspaces/{space}/{resource}/{target['id']}"
    assert client.delete(path).status_code == 403
    assert client.get(path).status_code == 200

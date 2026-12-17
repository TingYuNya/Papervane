import pytest
from fastapi.testclient import TestClient

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_delivery_worker import FakeDeliveryApi, build_worker, prepare_task
from apps.api.tests.test_workspace_resources import create_channel, create_rule, create_source, login


@pytest.mark.parametrize("field", [
    "include_originals", "include_quotes", "include_replies", "include_reposts", "include_images", "status",
])
def test_subscription_patch_rejects_explicit_null(client, settings, field) -> None:
    workspace_id = login(client, settings, 71001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id)
    source = create_source(client, workspace_id)
    rule = create_rule(client, workspace_id, channel["id"], source["id"])
    url = f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}"
    before = client.get(url).json()

    assert client.patch(url, json={field: None}).status_code == 422
    assert client.get(url).json() == before
    updated = client.patch(url, json={"include_images": False})
    assert updated.status_code == 200
    assert updated.json()["include_images"] is False
    assert updated.json()["include_originals"] is True


def test_subscription_patch_rejects_cross_workspace_id(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as owner, TestClient(
        app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}
    ) as other:
        workspace_id = login(owner, settings, 71002)["current_workspace"]["id"]
        other_workspace = login(other, settings, 71003)["current_workspace"]["id"]
        channel = create_channel(owner, workspace_id)
        source = create_source(owner, workspace_id)
        rule = create_rule(owner, workspace_id, channel["id"], source["id"])
        before = owner.get(f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}").json()
        assert other.patch(
            f"/api/v1/workspaces/{other_workspace}/subscriptions/{rule['id']}", json={"include_images": False}
        ).status_code == 404
        assert other.patch(
            f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}", json={"include_images": False}
        ).status_code == 404
        assert owner.get(f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}").json() == before


@pytest.mark.parametrize("role", [WorkspaceRole.operator, WorkspaceRole.viewer])
def test_subscription_mutations_respect_workspace_role(app, settings, role) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as owner, TestClient(
        app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}
    ) as member:
        workspace_id = login(owner, settings, 71004)["current_workspace"]["id"]
        member_session = login(member, settings, 71005)
        with app.state.database.session_factory() as db:
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=member_session["user"]["id"], role=role))
            db.commit()
        channel = create_channel(owner, workspace_id)
        source = create_source(owner, workspace_id)
        rule = create_rule(owner, workspace_id, channel["id"], source["id"])
        url = f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}"
        assert member.patch(url, json={"status": "active"}).status_code == 403
        assert member.patch(url, json={"include_images": False}).status_code == 403
        assert member.delete(url).status_code == 403
        assert member.patch(url, json={"status": "paused"}).status_code == (200 if role == WorkspaceRole.operator else 403)
        assert owner.get(url).json()["include_images"] is True


def test_deleted_subscription_task_is_skipped_without_send(client, app, settings) -> None:
    message, _, rule_id = prepare_task(client, app, settings, telegram_id=71006, username="openai", post_id="71006")
    with app.state.database.session_factory() as db:
        workspace_id = db.get(DeliveryTask, message.task_id).workspace_id
    assert client.delete(f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule_id}").status_code == 204
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert api.calls == []
    assert consumer.acked == [message]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.subscription_id is None
        assert task.status == DeliveryTaskStatus.skipped
        assert task.last_error_code == "subscription_not_active"


def test_resuming_subscription_does_not_replay_task_skipped_while_paused(client, app, settings) -> None:
    message, _, rule_id = prepare_task(client, app, settings, telegram_id=71007, username="openai", post_id="71007")
    with app.state.database.session_factory() as db:
        workspace_id = db.get(DeliveryTask, message.task_id).workspace_id
    url = f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule_id}"
    assert client.patch(url, json={"status": "paused"}).status_code == 200
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert client.patch(url, json={"status": "active"}).status_code == 200
    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert api.calls == []
    assert consumer.acked == [message, message]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.status == DeliveryTaskStatus.skipped
        assert task.attempt_count == 0

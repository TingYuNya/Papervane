from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import AuditLog, DeliveryTask, DeliveryTaskStatus, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_post_pipeline import FakePostApi, activate_pipeline, envelope
from apps.api.tests.test_workspace_resources import login
from apps.collector.service import CollectorService


class FakeEnqueuer:
    def __init__(self) -> None:
        self.task_ids: list[str] = []

    def enqueue(self, task_ids) -> int:
        ids = list(task_ids)
        self.task_ids.extend(ids)
        return len(ids)


def create_delivery(client, app, settings, *, telegram_id: int, username: str, post_id: str):
    workspace_id, channel, source, _ = activate_pipeline(
        client,
        app,
        settings,
        telegram_id=telegram_id,
        username=username,
    )
    collector = CollectorService(app.state.database.session_factory, FakePostApi())
    assert collector.process_envelope(envelope(source["id"], post_id=post_id)) is True
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        assert task is not None
        task.updated_at = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        db.commit()
        task_id = task.id
    return workspace_id, channel, source, task_id


def test_delivery_list_and_detail_expose_workspace_scoped_record(client, app, settings) -> None:
    workspace_id, channel, source, task_id = create_delivery(
        client,
        app,
        settings,
        telegram_id=71001,
        username="openai",
        post_id="1000",
    )
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task is not None
        task.status = DeliveryTaskStatus.sent
        task.telegram_message_id = 77
        db.commit()

    response = client.get(f"/api/v1/workspaces/{workspace_id}/deliveries")
    detail = client.get(f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}")

    assert response.status_code == 200
    assert detail.status_code == 200
    record = response.json()[0]
    assert detail.json() == record
    assert record["id"] == task_id
    assert record["status"] == "sent"
    assert record["channel_title"] == channel["title"]
    assert record["x_source_username"] == source["username"]
    assert record["x_post_id"] == "1000"
    assert record["media_count"] == 2
    assert [item["type"] for item in record["media"]] == ["photo", "photo"]
    assert record["media"][0]["preview_url"] == record["media"][0]["url"]
    assert record["x_post_url"].endswith("/openai/status/1000")
    assert record["telegram_message_url"].endswith("/relay_test_channel/77")
    assert record["can_confirm_sent"] is False
    assert record["can_retry"] is False


def test_delivery_status_filter_and_cross_tenant_404(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as first, TestClient(
        app,
        base_url="http://localhost",
        headers={"Origin": "http://localhost:5173"},
    ) as second:
        workspace_id, _, _, task_id = create_delivery(
            first,
            app,
            settings,
            telegram_id=72001,
            username="github",
            post_id="1001",
        )
        second_workspace_id = login(second, settings, 72002)["current_workspace"]["id"]
        with app.state.database.session_factory() as db:
            task = db.get(DeliveryTask, task_id)
            assert task is not None
            task.status = DeliveryTaskStatus.failed
            task.last_error_code = "telegram_400"
            db.commit()

        assert first.get(f"/api/v1/workspaces/{workspace_id}/deliveries?status=sent").json() == []
        failed = first.get(f"/api/v1/workspaces/{workspace_id}/deliveries?status=failed")
        assert failed.status_code == 200 and failed.json()[0]["error_message"] == "Telegram 拒绝了消息内容"
        assert second.get(f"/api/v1/workspaces/{second_workspace_id}/deliveries/{task_id}").status_code == 404


def test_owner_can_confirm_uncertain_delivery_as_sent(client, app, settings) -> None:
    workspace_id, _, _, task_id = create_delivery(
        client,
        app,
        settings,
        telegram_id=73001,
        username="telegram",
        post_id="1002",
    )
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task is not None
        task.status = DeliveryTaskStatus.uncertain
        task.last_error_code = "telegram_network_uncertain"
        db.commit()

    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "confirm_sent"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "sent"
    assert response.json()["review_action"] == "confirm_sent"
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task is not None and task.reviewed_by_user_id is not None and task.reviewed_at is not None
        assert db.scalar(select(AuditLog).where(AuditLog.action == "delivery.confirm_sent")) is not None


def test_retry_requires_explicit_confirmation_and_requeues_failed_task(client, app, settings) -> None:
    workspace_id, _, _, task_id = create_delivery(
        client,
        app,
        settings,
        telegram_id=74001,
        username="mozilla",
        post_id="1003",
    )
    fake = FakeEnqueuer()
    app.state.delivery_enqueuer = fake
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task is not None
        task.status = DeliveryTaskStatus.failed
        task.attempt_count = 4
        task.last_error_code = "telegram_400"
        db.commit()

    rejected = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "retry", "confirm_original_not_sent": False},
    )
    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "retry", "confirm_original_not_sent": True},
    )

    assert rejected.status_code == 422
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert response.json()["attempt_count"] == 0
    assert response.json()["review_action"] == "retry"
    assert fake.task_ids == [task_id]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "delivery.retry_requested")) is not None


def test_uncertain_with_message_id_cannot_be_retried(client, app, settings) -> None:
    workspace_id, _, _, task_id = create_delivery(
        client,
        app,
        settings,
        telegram_id=75001,
        username="cloudflare",
        post_id="1004",
    )
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task is not None
        task.status = DeliveryTaskStatus.uncertain
        task.telegram_message_id = 88
        db.commit()

    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "retry", "confirm_original_not_sent": True},
    )

    assert response.status_code == 409
    assert "Message ID" in response.json()["detail"]


def test_operator_can_retry_failed_but_cannot_decide_uncertain(client, app, settings) -> None:
    workspace_id, _, _, task_id = create_delivery(
        client,
        app,
        settings,
        telegram_id=76001,
        username="gitlab",
        post_id="1005",
    )
    fake = FakeEnqueuer()
    app.state.delivery_enqueuer = fake
    with app.state.database.session_factory() as db:
        membership = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id))
        task = db.get(DeliveryTask, task_id)
        assert membership is not None and task is not None
        membership.role = WorkspaceRole.operator
        task.status = DeliveryTaskStatus.failed
        db.commit()

    retry = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "retry", "confirm_original_not_sent": True},
    )
    assert retry.status_code == 200

    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task is not None
        task.status = DeliveryTaskStatus.uncertain
        task.redis_message_id = None
        task.enqueued_at = None
        db.commit()
    confirm = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "confirm_sent"},
    )
    uncertain_retry = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "retry", "confirm_original_not_sent": True},
    )
    assert confirm.status_code == 403
    assert uncertain_retry.status_code == 403


def test_viewer_can_read_but_cannot_review_delivery(client, app, settings) -> None:
    workspace_id, _, _, task_id = create_delivery(
        client,
        app,
        settings,
        telegram_id=77001,
        username="notionhq",
        post_id="1006",
    )
    with app.state.database.session_factory() as db:
        membership = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id))
        task = db.get(DeliveryTask, task_id)
        assert membership is not None and task is not None
        membership.role = WorkspaceRole.viewer
        task.status = DeliveryTaskStatus.uncertain
        db.commit()

    assert client.get(f"/api/v1/workspaces/{workspace_id}/deliveries").status_code == 200
    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}/review",
        json={"action": "confirm_sent"},
    )
    assert response.status_code == 403

"""Formal workers must ignore a legacy demo even if its data looks complete."""

import pytest
from sqlalchemy import select

from apps.api.app.db import AuditLog, DeliveryTask, DeliveryTaskStatus, TelegramUser, WorkspaceXCredential
from apps.api.tests.test_delivery_worker import FakeDeliveryApi, build_worker, prepare_task
from apps.api.tests.test_post_pipeline import FakePostApi
from apps.api.tests.test_workspace_resources import login
from apps.bot.service import BotService
from apps.collector.rules import StreamRuleSynchronizer
from apps.collector.service import CollectorService


@pytest.mark.parametrize("legacy", [False, True])
def test_live_services_never_dispatch_demo_tasks(app, client, settings, legacy):
    message, _, _ = prepare_task(client, app, settings, telegram_id=624111,
                                 username="orion", post_id="624112")
    collector = CollectorService(app.state.database.session_factory, FakePostApi())
    rules = StreamRuleSynchronizer(FakePostApi())
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 624111))
        assert db.scalar(BotService._workspaces(user)) is not None
        assert collector._active_poll_sources(db, stream_only=False)
        assert rules._desired(db)
        if legacy:
            db.add(AuditLog(actor_user_id=user.id, action="auth.demo.login"))
        else:
            user.telegram_id = -624111
        db.commit()
        assert db.scalar(BotService._workspaces(user)) is None
        assert not collector._active_poll_sources(db, stream_only=False)
        assert not rules._desired(db)
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)
    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert api.calls == [] and consumer.acked == [message]
    with app.state.database.session_factory() as db:
        assert db.get(DeliveryTask, message.task_id).last_error_code == "delivery_scope_mismatch"


def test_demo_cannot_use_live_sender_or_credentials_and_is_not_an_admin_target(app, client, settings):
    response = client.post("/api/v1/auth/demo")
    assert response.status_code == 200
    data = response.json()
    demo = data["user"]["id"]
    prefix = "/api/v1/workspaces/" + data["current_workspace"]["id"]
    assert client.put(prefix + "/x-credential", json={"bearer_token": "simulation"}).status_code == 403
    assert client.delete(prefix + "/x-credential").status_code == 403
    assert client.get(prefix + "/test-deliveries").status_code == 403
    assert client.post(prefix + "/test-deliveries", json={}).status_code == 403
    assert client.post(prefix + "/x-sources", json={"username": "example"}).status_code == 403
    assert client.post(prefix + "/x-sources/absent/verify").status_code == 403
    assert client.get(prefix + "/channel-connection").json() == {"bot_url": None}
    assert client.post(prefix + "/channels", json={
        "telegram_chat_id": -1000011, "title": "模拟", "timezone": "Asia/Shanghai",
    }).status_code == 403

    real = login(client, settings, 624122)["user"]["id"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceXCredential)) is None
        db.get(TelegramUser, real).is_platform_admin = True
        db.commit()
    access = client.get("/api/v1/admin/access")
    assert access.status_code == 200
    assert [item["id"] for item in access.json()["items"]] == [real]
    response = client.post(f"/api/v1/admin/access/{demo}/workspace",
                           json={"confirmed": True, "name": "模拟成员"})
    assert response.status_code == 409

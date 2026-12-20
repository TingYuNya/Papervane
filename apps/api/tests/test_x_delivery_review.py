from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api.app.db import (
    AuditLog, DeliveryTask, DeliveryTaskStatus, WebSession, WorkspaceMember, WorkspaceRole,
)
from apps.api.tests.test_deliveries_api import FakeEnqueuer, create_delivery


@pytest.fixture
def review_case(client, app, settings):
    workspace_id, _, _, task_id = create_delivery(
        client, app, settings, telegram_id=78711, username="example", post_id="12030",
    )
    app.state.delivery_enqueuer = FakeEnqueuer()
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        task.status = DeliveryTaskStatus.uncertain
        task.last_error_code = "telegram_network_uncertain"
        task.attempt_count = 1
        db.commit()
    path = f"/api/v1/workspaces/{workspace_id}/deliveries/{task_id}"
    return path, task_id, client.get(path).json()["review_version"]


def retry(version):
    return {"action": "retry", "confirm_original_not_sent": True, "expected_review_version": version}


def test_stale_review_cannot_authorize_another_uncertain_attempt(client, app, review_case):
    path, task_id, original = review_case
    with app.state.database.session_factory() as db:
        stamp = db.get(DeliveryTask, task_id).updated_at
    versions = [original]
    for _ in range(2):
        result = client.post(path + "/review", json=retry(versions[-1]))
        assert result.status_code == 200 and result.json()["status"] == "queued"
        with app.state.database.session_factory() as db:
            task = db.get(DeliveryTask, task_id)
            task.status = DeliveryTaskStatus.uncertain
            task.last_error_code = "telegram_network_uncertain"
            task.attempt_count = 1
            # A clock with coarse resolution could also repeat updated_at.
            task.updated_at = stamp
            db.commit()
        latest = client.get(path).json()["review_version"]
        assert latest not in versions
        for stale in [*versions, None]:
            for body in [retry(stale), {"action": "confirm_sent", "expected_review_version": stale}]:
                assert client.post(path + "/review", json=body).status_code == 409
        assert client.post(path + "/review", json={"action": "retry", "confirm_original_not_sent": True}).status_code == 409
        assert client.post(path + "/review", json={"action": "confirm_sent"}).status_code == 409
        assert client.get(path).json()["status"] == "uncertain"
        versions.append(latest)
    confirmed = client.post(path + "/review", json={"action": "confirm_sent", "expected_review_version": versions[-1]})
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "sent"
    assert app.state.delivery_enqueuer.task_ids == [task_id, task_id]
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(AuditLog).where(AuditLog.target_id == task_id)))) == 3


def test_concurrent_confirmations_can_only_enqueue_once(client, app, review_case):
    path, task_id, version = review_case
    ready = Barrier(2)

    def submit():
        with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"},
                        cookies=client.cookies) as reviewer:
            ready.wait(timeout=5)
            return reviewer.post(path + "/review", json=retry(version)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(submit) for _ in range(2)]
        assert sorted(call.result(timeout=10) for call in calls) == [200, 409]
    assert app.state.delivery_enqueuer.task_ids == [task_id]


@pytest.mark.parametrize("change,expected", [
    ("role", 403), ("revoked", 404), ("new_membership", 403), ("logout", 401),
])
def test_review_rechecks_session_and_membership_after_lock(client, app, review_case, change, expected):
    path, task_id, version = review_case
    altered = False

    def revoke_before_write(conn, clause, multiparams, params, execution_options):
        nonlocal altered
        if altered or getattr(clause, "text", "") != "BEGIN IMMEDIATE":
            return
        altered = True
        with app.state.database.session_factory() as db:
            task = db.get(DeliveryTask, task_id)
            membership = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == task.workspace_id))
            if change == "logout":
                db.scalar(select(WebSession).where(WebSession.user_id == membership.user_id)).revoked_at = datetime.now(timezone.utc)
            elif change == "role":
                membership.role = WorkspaceRole.operator
            else:
                db.delete(membership)
                if change == "new_membership":
                    db.flush()
                    db.add(WorkspaceMember(workspace_id=task.workspace_id, user_id=membership.user_id, role=WorkspaceRole.owner))
            db.commit()

    engine = app.state.database.engine
    event.listen(engine, "before_execute", revoke_before_write)
    try:
        response = client.post(path + "/review", json=retry(version))
    finally:
        event.remove(engine, "before_execute", revoke_before_write)
    assert altered and response.status_code == expected
    assert not app.state.delivery_enqueuer.task_ids
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task.status == DeliveryTaskStatus.uncertain and task.reviewed_at is None

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi.testclient import TestClient

from apps.api.app.db import (
    DeliveryTask,
    DeliveryTaskStatus,
    Workspace,
    XPost,
)
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_workspace_resources import login


def _seed_log(
    app,
    workspace_id: str,
    channel: dict,
    source: dict,
    rule: dict,
    *,
    statuses: list[DeliveryTaskStatus],
    start: datetime = datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
    step: timedelta = timedelta(minutes=1),
    prefix: str = "log",
) -> list[str]:
    """Insert deterministic delivery rows without invoking Telegram or Redis."""
    ids: list[str] = []
    with app.state.database.session_factory() as db:
        for index, state in enumerate(statuses):
            stamp = start - index * step
            post = XPost(
                x_post_id=f"{prefix}-{index}",
                x_source_id=source["id"],
                author_x_user_id="44196397",
                text=f"日志样本 {prefix} {index}",
                x_created_at=stamp,
            )
            db.add(post)
            db.flush()
            # The endpoint's IDs are UUID-like strings. A deterministic
            # prefix keeps fixtures unique when two workspaces share a DB.
            task_id = f"{sha256(prefix.encode('utf-8')).hexdigest()[:18]}{index + 1:018d}"
            task = DeliveryTask(
                id=task_id,
                workspace_id=workspace_id,
                channel_id=channel["id"],
                subscription_id=rule["id"],
                post_id=post.id,
                status=state,
                created_at=stamp,
                updated_at=stamp,
                sent_at=stamp if state is DeliveryTaskStatus.sent else None,
                telegram_message_id=1000 + index if state is DeliveryTaskStatus.sent else None,
            )
            if state is DeliveryTaskStatus.failed:
                task.last_error_code = "media_timeout_fallback"
            elif state is DeliveryTaskStatus.uncertain:
                task.last_error_code = "telegram_network_uncertain"
            db.add(task)
            ids.append(task_id)
        db.commit()
    return ids


def test_log_reports_all_six_states_counts_filters_and_fallback_message(client, app, settings):
    workspace, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=93101)
    _seed_log(
        app,
        workspace,
        channel,
        source,
        rule,
        statuses=list(DeliveryTaskStatus),
    )

    path = f"/api/v1/workspaces/{workspace}/deliveries/log"
    response = client.get(path, params={"limit": 50})

    assert response.status_code == 200
    body = response.json()
    assert body["counts"] == {state.value: 1 for state in DeliveryTaskStatus}
    assert {item["status"] for item in body["items"]} == {state.value for state in DeliveryTaskStatus}
    failed = next(item for item in body["items"] if item["status"] == "failed")
    assert "已降级" in failed["error_message"]
    assert failed["last_error_code"] == "media_timeout_fallback"

    sent = client.get(path, params={"status": "sent", "channel_id": channel["id"], "source_id": source["id"]})
    assert sent.status_code == 200
    assert len(sent.json()["items"]) == 1
    assert sent.json()["items"][0]["status"] == "sent"
    assert sent.json()["counts"]["sent"] == 1
    assert sum(sent.json()["counts"].values()) == 6

    searched = client.get(path, params={"search": "日志样本 log 3"})
    assert searched.status_code == 200
    assert [item["status"] for item in searched.json()["items"]] == ["failed"]


def test_log_updated_day_uses_workspace_timezone_and_includes_unposted_tasks(client, app, settings):
    workspace, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=93102)
    with app.state.database.session_factory() as db:
        db.get(Workspace, workspace).timezone = "Asia/Shanghai"
        db.commit()
    start = datetime(2026, 12, 17, 15, 59, 59, tzinfo=UTC)
    _seed_log(
        app,
        workspace,
        channel,
        source,
        rule,
        statuses=[DeliveryTaskStatus.failed, DeliveryTaskStatus.queued, DeliveryTaskStatus.sent],
        start=start,
        step=-timedelta(seconds=1),
        prefix="timezone",
    )
    path = f"/api/v1/workspaces/{workspace}/deliveries/log"

    before_midnight = client.get(path, params={"updated_day": "2026-12-17", "limit": 50})
    shanghai_day = client.get(path, params={"updated_day": "2026-12-18", "limit": 50})
    assert before_midnight.status_code == 200
    assert shanghai_day.status_code == 200
    assert [item["status"] for item in before_midnight.json()["items"]] == ["failed"]
    # 2026-12-18 00:00 Asia/Shanghai is 2026-12-17 16:00 UTC. The latter
    # two rows are queued and sent and must be visible despite having no sent_at.
    assert [item["status"] for item in shanghai_day.json()["items"]] == ["sent", "queued"]


def test_log_accepts_supported_date_boundaries(client, app, settings):
    workspace, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=93106)
    with app.state.database.session_factory() as db:
        db.get(Workspace, workspace).timezone = "UTC"
        db.commit()
    _seed_log(
        app,
        workspace,
        channel,
        source,
        rule,
        statuses=[DeliveryTaskStatus.sent],
        start=datetime(1970, 1, 1, tzinfo=UTC),
        prefix="date-min",
    )
    _seed_log(
        app,
        workspace,
        channel,
        source,
        rule,
        statuses=[DeliveryTaskStatus.failed],
        start=datetime(9998, 12, 31, 23, 59, 59, tzinfo=UTC),
        prefix="date-max",
    )
    path = f"/api/v1/workspaces/{workspace}/deliveries/log"

    minimum = client.get(path, params={"updated_day": "1970-01-01", "limit": 50})
    maximum = client.get(path, params={"updated_day": "9998-12-31", "limit": 50})
    assert minimum.status_code == 200
    assert maximum.status_code == 200
    assert [item["status"] for item in minimum.json()["items"]] == ["sent"]
    assert [item["status"] for item in maximum.json()["items"]] == ["failed"]

    assert client.get(path, params={"updated_day": "1969-12-31"}).status_code == 422
    assert client.get(path, params={"updated_day": "9999-01-01"}).status_code == 422


def test_log_cursor_requires_matching_boundary_and_survives_anchor_status_change(client, app, settings):
    workspace, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=93103)
    _seed_log(
        app,
        workspace,
        channel,
        source,
        rule,
        statuses=[DeliveryTaskStatus.sent] * 8,
        prefix="cursor",
    )
    path = f"/api/v1/workspaces/{workspace}/deliveries/log"
    first = client.get(path, params={"limit": 3})
    assert first.status_code == 200
    page = first.json()
    assert len(page["items"]) == 3
    assert page["next_cursor"] == page["items"][-1]["id"]
    assert datetime.fromisoformat(page["next_before"]) == datetime.fromisoformat(
        page["items"][-1]["updated_at"]
    ).replace(tzinfo=UTC)

    anchor_id = page["next_cursor"]
    with app.state.database.session_factory() as db:
        anchor = db.get(DeliveryTask, anchor_id)
        anchor.status = DeliveryTaskStatus.failed
        anchor.updated_at = anchor.updated_at + timedelta(seconds=1)
        db.commit()
    second = client.get(path, params={"cursor": anchor_id, "before": page["next_before"], "limit": 3})
    assert second.status_code == 200
    assert not ({item["id"] for item in page["items"]} & {item["id"] for item in second.json()["items"]})

    assert client.get(path, params={"cursor": anchor_id}).status_code == 422
    assert client.get(path, params={"before": page["next_before"]}).status_code == 422
    assert client.get(path, params={"cursor": "f" * 36, "before": page["next_before"]}).status_code == 404
    assert client.get(path, params={"limit": 0}).status_code == 422
    assert client.get(path, params={"limit": 51}).status_code == 422
    assert client.get(path, params={"updated_day": "not-a-date"}).status_code == 422
    assert client.get(path, params={"before": "not-a-datetime"}).status_code == 422


def test_log_isolated_between_workspaces_and_channel_source_filters(client, app, settings):
    first_workspace, first_channel, first_source, first_rule = activate_pipeline(
        client, app, settings, telegram_id=93104, username="first_source"
    )
    first_ids = _seed_log(
        app,
        first_workspace,
        first_channel,
        first_source,
        first_rule,
        statuses=[DeliveryTaskStatus.sent, DeliveryTaskStatus.failed],
        prefix="first-space",
    )
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as other_client:
        second_workspace = login(other_client, settings, 93105)["current_workspace"]["id"]
        # A separate channel and source ensure filtering cannot accidentally
        # pass through a global channel/source row.
        from apps.api.tests.test_workspace_resources import (
            create_channel,
            create_rule,
            create_source,
        )

        second_channel = create_channel(other_client, second_workspace, -10093105)
        second_source = create_source(other_client, second_workspace, "second_source")
        second_rule = create_rule(other_client, second_workspace, second_channel["id"], second_source["id"])
        second_ids = _seed_log(
            app,
            second_workspace,
            second_channel,
            second_source,
            second_rule,
            statuses=[DeliveryTaskStatus.queued],
            prefix="second-space",
        )

        second_path = f"/api/v1/workspaces/{second_workspace}/deliveries/log"
        result = other_client.get(second_path, params={"channel_id": first_channel["id"], "source_id": first_source["id"]})
        assert result.status_code == 200
        assert result.json()["items"] == []
        assert sum(result.json()["counts"].values()) == 0

        own = other_client.get(second_path)
        assert [item["id"] for item in own.json()["items"]] == second_ids
        assert not set(first_ids) & {item["id"] for item in own.json()["items"]}

    # The first session remains scoped to its own workspace after the second
    # TestClient exits, and the API never exposes the other workspace's rows.
    first = client.get(f"/api/v1/workspaces/{first_workspace}/deliveries/log")
    assert first.status_code == 200
    assert {item["id"] for item in first.json()["items"]} == set(first_ids)

    # Inconsistent historical data must not expose a different workspace's channel.
    invalid = first_ids[1]
    with app.state.database.session_factory.begin() as db:
        db.get(DeliveryTask, invalid).channel_id = second_channel["id"]
    base = f"/api/v1/workspaces/{first_workspace}"
    overview = client.get(base + "/overview").json()
    assert overview["delivery_counts"]["failed"] == 0
    assert [row["id"] for row in overview["recent_deliveries"]] == first_ids[:1]
    assert overview["attention_deliveries"] == []
    assert client.get(base + "/deliveries/" + invalid).status_code == 404
    assert client.get(base + "/deliveries/page", params={"cursor": invalid}).status_code == 404
    assert client.get(base + "/deliveries/log").json()["counts"]["failed"] == 0

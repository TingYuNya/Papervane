from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import event, select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, WebSession
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_telemetry import FakeRedis
from apps.api.tests.test_workspace_resources import create_channel, login
from apps.telemetry import Telemetry


def _record_sql(engine):
    statements: list[str] = []

    def listener(_conn, _cursor, statement, _params, _ctx, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    return statements, listener


def test_overview_merges_aggregates_and_bounds_sql_queries(client, app, settings, monkeypatch) -> None:
    workspace, _, _, _ = seed_history(client, app, settings, 6)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    monkeypatch.setattr(
        app.state.telemetry,
        "snapshot",
        lambda: {
            "observed_at": now_iso,
            "collector": {"availability": "fresh", "instances": [{"collector_mode": "polling", "phase": "idle", "last_heartbeat_at": now_iso}]},
            "worker": {"availability": "fresh", "instances": []},
        },
    )

    with app.state.database.session_factory() as db:
        tasks = list(db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)))
        tasks[0].status = DeliveryTaskStatus.uncertain
        tasks[1].status = DeliveryTaskStatus.failed
        tasks[2].sent_at = None
        for task in tasks[3:]:
            task.sent_at = now
        db.commit()

    statements, listener = _record_sql(app.state.database.engine)
    try:
        # Case 1: workspace with attention items (was 22 SQL queries, now <= 10)
        statements.clear()
        resp = client.get(f"/api/v1/workspaces/{workspace}/overview")
        assert resp.status_code == 200
        body = resp.json()
        assert body["delivery_counts"]["uncertain"] == 1
        assert body["delivery_counts"]["failed"] == 1
        assert body["delivery_counts"]["sent"] == 4
        assert body["sent_today"] == 3
        assert body["sent_without_time"] == 1
        assert len(body["recent_deliveries"]) == 5
        assert len(body["attention_deliveries"]) == 2
        assert body["services"]["collector"] == "polling"
        assert len(statements) <= 10

        # Case 2: healthy workspace (no failed/uncertain) skips attention query entirely (<= 8)
        with app.state.database.session_factory() as db:
            for task in db.scalars(select(DeliveryTask)):
                task.status = DeliveryTaskStatus.sent
            db.commit()
        statements.clear()
        healthy = client.get(f"/api/v1/workspaces/{workspace}/overview")
        assert healthy.status_code == 200
        assert healthy.json()["attention_deliveries"] == []
        assert len(statements) <= 8

        # Case 3: empty workspace skips both recent and attention queries (<= 6)
        empty_ws = login(client, settings, 79002)["current_workspace"]["id"]
        statements.clear()
        empty_resp = client.get(f"/api/v1/workspaces/{empty_ws}/overview")
        assert empty_resp.status_code == 200
        assert empty_resp.json()["recent_deliveries"] == []
        assert empty_resp.json()["attention_deliveries"] == []
        assert len(statements) <= 6
    finally:
        event.remove(app.state.database.engine, "before_cursor_execute", listener)


def test_channel_details_and_channels_list_eliminate_n_plus_one(client, app, settings) -> None:
    workspace, channel, _, _ = seed_history(client, app, settings, 8)
    empty_channel = create_channel(client, workspace, -10079099)

    statements, listener = _record_sql(app.state.database.engine)
    try:
        # 5 recent deliveries should NOT trigger N+1 lazy loads (was 22 SQL queries, now <= 9)
        statements.clear()
        details = client.get(f"/api/v1/workspaces/{workspace}/channels/{channel['id']}/details")
        assert details.status_code == 200
        payload = details.json()
        assert len(payload["recent_deliveries"]) == 5
        assert payload["subscription_count"] == 1
        assert payload["active_subscription_count"] == 1
        assert len(statements) <= 9

        # Empty channel skips last_sent and failure streak window query (<= 6)
        statements.clear()
        empty_details = client.get(f"/api/v1/workspaces/{workspace}/channels/{empty_channel['id']}/details")
        assert empty_details.status_code == 200
        assert empty_details.json()["recent_deliveries"] == []
        assert empty_details.json()["consecutive_failures"] == 0
        assert len(statements) <= 6

        # Empty workspace channel list short-circuits aggregate queries (<= 3)
        empty_ws = login(client, settings, 79003)["current_workspace"]["id"]
        statements.clear()
        listed = client.get(f"/api/v1/workspaces/{empty_ws}/channels")
        assert listed.status_code == 200
        assert listed.json() == []
        assert len(statements) <= 3
    finally:
        event.remove(app.state.database.engine, "before_cursor_execute", listener)


def test_deliveries_page_bounds_queries_and_supports_combined_source_and_search(client, app, settings) -> None:
    workspace, channel, source, _ = seed_history(client, app, settings, 8)

    statements, listener = _record_sql(app.state.database.engine)
    try:
        statements.clear()
        page = client.get(f"/api/v1/workspaces/{workspace}/deliveries/page")
        assert page.status_code == 200
        assert len(page.json()["items"]) == 8
        assert len(statements) <= 4

        # Combined source_id + search + channel_id + status must not duplicate joins
        filtered = client.get(
            f"/api/v1/workspaces/{workspace}/deliveries/page",
            params={
                "source_id": source["id"],
                "channel_id": channel["id"],
                "status": "sent",
                "search": "历史",
            },
        )
        assert filtered.status_code == 200
        assert len(filtered.json()["items"]) == 8
    finally:
        event.remove(app.state.database.engine, "before_cursor_execute", listener)


def test_session_join_preserves_revocation_and_tenant_isolation(client, app, settings) -> None:
    ws1 = login(client, settings, 79010)["current_workspace"]["id"]
    ws2 = login(client, settings, 79011)["current_workspace"]["id"]
    assert client.get(f"/api/v1/workspaces/{ws1}/channels").status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws2}/channels").status_code == 200

    with app.state.database.session_factory() as db:
        for session in db.scalars(select(WebSession)):
            session.revoked_at = datetime.now(timezone.utc)
        db.commit()
    assert client.get(f"/api/v1/workspaces/{ws2}/channels").status_code == 401


def test_telemetry_snapshot_batches_instance_reads_with_redis_pipeline() -> None:
    class BatchPipeline:
        def __init__(self, parent: PipelinedRedis) -> None:
            self._parent = parent
            self._commands: list[tuple[str, tuple]] = []

        def hgetall(self, key: str) -> BatchPipeline:
            self._commands.append(("hgetall", (key,)))
            return self

        def hset(self, key: str, mapping: dict) -> BatchPipeline:
            self._commands.append(("hset", (key, mapping)))
            return self

        def expire(self, key: str, value: int) -> BatchPipeline:
            self._commands.append(("expire", (key, value)))
            return self

        def zadd(self, key: str, mapping: dict) -> BatchPipeline:
            self._commands.append(("zadd", (key, mapping)))
            return self

        def zremrangebyscore(self, key: str, minimum, maximum) -> BatchPipeline:
            self._commands.append(("zremrangebyscore", (key, minimum, maximum)))
            return self

        def execute(self) -> list:
            self._parent.pipeline_executes += 1
            results = []
            for name, args in self._commands:
                if name == "hgetall":
                    results.append(self._parent.hashes.get(args[0], {}).copy())
                elif name == "hset":
                    self._parent.hashes.setdefault(args[0], {}).update(args[1])
                    results.append(True)
                elif name == "expire":
                    self._parent.ttls[args[0]] = args[1]
                    results.append(True)
                elif name == "zadd":
                    self._parent.members.setdefault(args[0], {}).update(args[1])
                    results.append(1)
                elif name == "zremrangebyscore":
                    self._parent.members[args[0]] = {
                        k: v for k, v in self._parent.members.get(args[0], {}).items() if v > args[2]
                    }
                    results.append(0)
            self._commands.clear()
            return results

    class PipelinedRedis(FakeRedis):
        def __init__(self) -> None:
            super().__init__()
            self.pipeline_executes = 0
            self.direct_hgetall_keys: list[str] = []

        def pipeline(self, transaction: bool = True) -> BatchPipeline:
            return BatchPipeline(self)

        def hgetall(self, key: str) -> dict:
            self.direct_hgetall_keys.append(key)
            return super().hgetall(key)

    redis_client = PipelinedRedis()
    clock = [datetime(2026, 10, 20, 12, tzinfo=timezone.utc)]
    telemetry = Telemetry("", stream_name="perf", group_name="workers", client=redis_client, clock=lambda: clock[0])

    # Seed 25 collector instances and 10 worker instances
    for kind, total in (("collector", 25), ("worker", 10)):
        telemetry.kind = kind
        telemetry.state = (
            {"started_at": clock[0].isoformat(), "phase": "idle", "collector_mode": "polling", "stream_status": "disconnected"}
            if kind == "collector"
            else {"started_at": clock[0].isoformat(), "phase": "idle", "last_cycle_completed_at": clock[0].isoformat()}
        )
        for index in range(total):
            telemetry.instance_id = f"{kind}-{index}"
            clock[0] += timedelta(seconds=1)
            telemetry._write_state()

    redis_client.pipeline_executes = 0
    redis_client.direct_hgetall_keys.clear()
    snap = telemetry.snapshot()

    assert snap["collector"]["instances_truncated"] is True
    assert len(snap["collector"]["instances"]) == 20
    assert snap["collector"]["instances"][0]["instance_id"] == "collector-24"
    assert len(snap["worker"]["instances"]) == 10
    # Exactly 2 pipeline batches (1 for 20 collectors + 1 for 10 workers), 0 per-instance direct hgetall!
    assert redis_client.pipeline_executes == 2
    assert not any(":collector:" in k or ":worker:" in k for k in redis_client.direct_hgetall_keys)


def test_gzip_compresses_large_responses_and_preserves_small_no_store_headers(client, app, settings) -> None:
    workspace, _, _, _ = seed_history(client, app, settings, 15)

    large = client.get(
        f"/api/v1/workspaces/{workspace}/deliveries/page",
        headers={"Accept-Encoding": "gzip"},
    )
    assert large.status_code == 200
    assert large.headers.get("content-encoding") == "gzip"
    assert len(large.json()["items"]) == 15

    small = client.get(
        f"/api/v1/workspaces/{workspace}/x-credential",
        headers={"Accept-Encoding": "gzip"},
    )
    assert small.status_code == 200
    assert small.headers.get("cache-control") == "no-store"
    assert "content-encoding" not in small.headers


def test_options_preflight_does_not_record_api_latency_metrics(client, app) -> None:
    from apps.metrics import metrics_snapshot

    resp = client.options(
        "/api/v1/auth/me",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert resp.status_code == 200
    with app.state.database.session_factory() as db:
        snap = metrics_snapshot(db)
    assert snap["latencies"]["api_latency"]["samples"] is None

    assert client.get("/api/v1/system/status").status_code == 200
    with app.state.database.session_factory() as db:
        snap = metrics_snapshot(db)
    assert snap["latencies"]["api_latency"]["samples"] == 1

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select

from apps.alerts import operational_alerts
from apps.api.app.api import resources
from apps.api.app.config import Settings
from apps.api.app.credentials import encrypt_workspace_x_token
from apps.api.app.db import (
    ChannelStatus,
    DeliveryTask,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    WorkspaceXCredential,
    WorkspaceXSource,
    XPost,
    XSource,
    XSourceStatus,
)
from apps.api.app.main import create_app
from apps.api.tests.test_collector_retry import PlannedStop
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope
from apps.api.tests.test_telemetry import monitor
from apps.api.tests.test_workspace_resources import create_channel, create_rule, create_source, login
from apps.collector import main as collector_main
from apps.collector.service import CollectorService
from apps.x_api import XApiError, XPostEnvelope, XUser


ROOT = Path(__file__).parents[3]


class FakePublicProvider:
    provider_name = "fxtwitter"
    supports_stream = False

    def __init__(self) -> None:
        self.users: dict[str, XUser | Exception] = {}
        self.posts_by_user: dict[str, list[XPostEnvelope] | Exception] = {}
        self.lookup_calls: list[str] = []
        self.fetch_calls: list[tuple[str, dict[str, object]]] = []

    def lookup_user(self, username: str) -> XUser:
        self.lookup_calls.append(username)
        result = self.users[username]
        if isinstance(result, Exception):
            raise result
        return result

    def fetch_user_posts(
        self,
        x_user_id: str,
        *,
        username: str | None = None,
        since_id: str | None = None,
        start_time: str | None = None,
        max_pages: int = 3,
    ) -> list[XPostEnvelope]:
        self.fetch_calls.append(
            (x_user_id, {"username": username, "since_id": since_id, "start_time": start_time, "max_pages": max_pages})
        )
        result = self.posts_by_user.get(x_user_id, [])
        if isinstance(result, Exception):
            raise result
        return list(result)

    def list_stream_rules(self):
        raise AssertionError("Polling provider must never call list_stream_rules")

    def add_stream_rules(self, _rules):
        raise AssertionError("Polling provider must never call add_stream_rules")

    def delete_stream_rules(self, _rule_ids):
        raise AssertionError("Polling provider must never call delete_stream_rules")


def instant(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 10, 20, hour, minute, tzinfo=timezone.utc)


def timed_post(source_id: str, post_id: str, when: datetime, *, author_id: str = "44196397") -> XPostEnvelope:
    item = envelope(source_id, post_id=post_id)
    item.data["author_id"] = author_id
    item.data["created_at"] = when.isoformat().replace("+00:00", "Z")
    return item


def test_settings_defaults_and_validation() -> None:
    default = Settings(_env_file=None)
    assert default.x_collector_provider == "fxtwitter"
    assert default.fxtwitter_api_base_url == "https://api.fxtwitter.com"
    assert default.x_rss_url_template is None
    assert default.x_poll_interval_seconds == 60
    assert default.x_poll_source_delay_seconds == 0.5
    assert default.x_credentials_required is False

    normalized = Settings(
        _env_file=None,
        fxtwitter_api_base_url="  https://fx.example.com/proxy///  ",
        x_rss_url_template="   ",
        x_poll_interval_seconds=15,
        x_poll_source_delay_seconds=0.0,
    )
    assert normalized.fxtwitter_api_base_url == "https://fx.example.com/proxy"
    assert normalized.x_rss_url_template is None

    valid_rss = Settings(_env_file=None, x_rss_url_template="http://rsshub:1200/twitter/user/{username}?limit=20")
    assert valid_rss.x_rss_url_template == "http://rsshub:1200/twitter/user/{username}?limit=20"

    for bad_fx in [
        "http://api.fxtwitter.com",
        "https://user:pass@api.fxtwitter.com",
        "https://@api.fxtwitter.com",
        "https://api.fxtwitter.com?foo=bar",
        "https://api.fxtwitter.com#frag",
        "https://",
        "https://api.fxtwitter.com:99999",
        "https://api.fxtwitter.com\r\nX-Inject: 1",
        "https://api.fxtwitter.com/a/../b",
        "https://api.fxtwitter.com/.",
        "https://api.fxtwitter.com\\evil",
    ]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, fxtwitter_api_base_url=bad_fx)

    for bad_rss in [
        "https://rss.example.com/feed.xml",
        "ftp://rss.example.com/{username}",
        "https://user:pass@rss.example.com/{username}",
        "https://rss.example.com/{username}#frag",
        "https://{username}.example.com/feed.xml",
        "https://rss.example.com/{username}\nheader",
        "https://rss.example.com\\/{username}",
    ]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, x_rss_url_template=bad_rss)

    for bad_interval in [0, -5]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, x_poll_interval_seconds=bad_interval)

    for bad_delay in [-0.1, 30.1, float("nan"), float("inf")]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, x_poll_source_delay_seconds=bad_delay)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, x_collector_provider="unsupported")


@pytest.mark.parametrize(
    ("provider", "expected_required", "expected_mode", "expected_delivery"),
    [
        ("fxtwitter", False, "no_api_public", "available"),
        ("rss", False, "no_api_rss", "available"),
        ("auto", False, "hybrid", "available"),
        ("x_api", True, "official_api", "configuration_pending"),
    ],
)
def test_system_status_and_workspace_credential_metadata_for_all_providers(
    settings, provider, expected_required, expected_mode, expected_delivery
) -> None:
    configured = settings.model_copy(update={"x_collector_provider": provider})
    app = create_app(configured)
    from apps.api.app.db import Base, PlatformPolicy

    Base.metadata.create_all(app.state.database.engine)
    with app.state.database.session_factory() as db:
        db.add(PlatformPolicy(id=1))
        db.commit()
    try:
        with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as client:
            status_resp = client.get("/api/v1/system/status")
            assert status_resp.status_code == 200
            assert status_resp.json() == {
                "service": "api",
                "status": "available",
                "mode": "authenticated_dashboard",
                "external_delivery": expected_delivery,
                "x_collector_provider": provider,
                "x_credentials_required": expected_required,
            }

            workspace_id = login(client, configured, 71001)["current_workspace"]["id"]
            cred_resp = client.get(f"/api/v1/workspaces/{workspace_id}/x-credential")
            assert cred_resp.status_code == 200
            assert cred_resp.json() == {
                "configured": False,
                "updated_at": None,
                "provider": provider,
                "required": expected_required,
                "mode": expected_mode,
            }
    finally:
        app.state.database.dispose()


def test_system_status_pending_without_telegram_bot_even_in_no_api_mode(settings) -> None:
    configured = settings.model_copy(update={"telegram_bot_token": None, "x_collector_provider": "fxtwitter"})
    app = create_app(configured)
    try:
        with TestClient(app) as client:
            body = client.get("/api/v1/system/status").json()
            assert body["external_delivery"] == "configuration_pending"
            assert body["x_collector_provider"] == "fxtwitter"
            assert body["x_credentials_required"] is False
    finally:
        app.state.database.dispose()


def test_default_fxtwitter_mode_adds_verifies_and_subscribes_without_x_credentials(
    client, app, settings, monkeypatch
) -> None:
    assert app.state.settings.x_collector_provider == "fxtwitter"
    workspace_id = login(client, settings, 71101)["current_workspace"]["id"]
    provider = FakePublicProvider()
    provider.users["openai"] = XUser(id="44196397", username="OpenAI", name="OpenAI Official")
    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: provider)
    monkeypatch.setattr(resources, "XApi", lambda *_a, **_kw: pytest.fail("no-API mode must not instantiate XApi"))

    created = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "@OpenAI"})
    assert created.status_code == 201
    source = created.json()
    assert source["x_user_id"] == "44196397"
    assert source["source_status"] == "active"

    # Verify works without any WorkspaceXCredential and ignores unrelated credential mutations
    verified = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert verified.status_code == 200
    assert verified.json()["display_name"] == "OpenAI Official"

    # Creating an active subscription does NOT require WorkspaceXCredential in no-API mode
    channel = create_channel(client, workspace_id, -10071101)
    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_channel.status = ChannelStatus.active
        db_channel.bot_can_post = True
        db.commit()

    sub = client.post(
        f"/api/v1/workspaces/{workspace_id}/subscriptions",
        json={"channel_id": channel["id"], "x_source_id": source["id"]},
    )
    assert sub.status_code == 201
    assert sub.json()["status"] == "active"


@pytest.mark.parametrize("status_code", [401, 403, 429, 502, None])
def test_no_api_mode_errors_never_claim_x_api_credentials_unavailable(
    client, app, settings, monkeypatch, status_code
) -> None:
    workspace_id = login(client, settings, 71102)["current_workspace"]["id"]
    provider = FakePublicProvider()
    provider.users["openai"] = XApiError(status_code, "upstream_error", "raw upstream")
    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: provider)

    resp = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "openai"})
    assert resp.status_code == 503
    assert "凭证" not in resp.json()["detail"]
    assert "X API" not in resp.json()["detail"]


def test_auto_mode_uses_official_api_when_configured_and_falls_back_to_public(
    client, app, settings, monkeypatch
) -> None:
    key = Fernet.generate_key().decode("ascii")
    app.state.settings = settings.model_copy(update={"x_collector_provider": "auto", "credential_encryption_key": key})

    workspace_id = login(client, settings, 71201)["current_workspace"]["id"]
    public_provider = FakePublicProvider()
    public_provider.users["publicuser"] = XUser(id="10001", username="publicuser", name="Public User")
    official_calls: list[str] = []

    class FakeOfficialApi:
        def __init__(self, token, **_kwargs):
            official_calls.append(token)

        def lookup_user(self, username: str) -> XUser:
            return XUser(id="20002", username=username, name="Official User")

    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: public_provider)
    monkeypatch.setattr(resources, "XApi", FakeOfficialApi)

    # Without workspace credential -> falls back to public provider
    first = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "publicuser"})
    assert first.status_code == 201
    assert first.json()["display_name"] == "Public User"
    assert public_provider.lookup_calls == ["publicuser"]
    assert official_calls == []

    # Configure workspace credential -> uses official XApi
    assert client.put(
        f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": "workspace-auto-token"}
    ).status_code == 200
    second = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "officialuser"})
    assert second.status_code == 201
    assert second.json()["display_name"] == "Official User"
    assert official_calls == ["workspace-auto-token"]

    # Unreadable workspace credential -> falls back to public provider in auto mode
    app.state.settings = app.state.settings.model_copy(
        update={"credential_encryption_key": Fernet.generate_key().decode("ascii")}
    )
    public_provider.users["fallbackuser"] = XUser(id="30003", username="fallbackuser", name="Fallback User")
    third = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "fallbackuser"})
    assert third.status_code == 201
    assert third.json()["display_name"] == "Fallback User"
    assert public_provider.lookup_calls == ["publicuser", "fallbackuser"]


def test_polling_global_single_fetch_fans_out_and_enforces_per_workspace_baselines(client, app, settings) -> None:
    w1, c1, source, r1 = activate_pipeline(client, app, settings, telegram_id=71301, username="openai")
    w2, c2, _, r2 = activate_pipeline(client, app, settings, telegram_id=71302, username="openai")
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        db_source.stream_rule_id = None
        db_source.last_seen_post_id = None
        for ws, sub_id, when in [(w1, r1["id"], instant(10)), (w2, r2["id"], instant(12))]:
            link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == ws))
            link.created_at = when
            db.get(Subscription, sub_id).updated_at = when
        db.commit()

    provider = FakePublicProvider()
    provider.posts_by_user["44196397"] = [
        timed_post(source["id"], "100", instant(9)),   # older than both baselines
        timed_post(source["id"], "101", instant(11)),  # >= w1 (10:00), < w2 (12:00)
        timed_post(source["id"], "102", instant(13)),  # >= both baselines
    ]
    service = CollectorService(app.state.database.session_factory, provider)
    result = service.run_once()

    assert result.rules.desired == 1
    assert result.rules.created == 0
    assert result.rules.deleted == 0
    assert result.compensated_posts == 2
    assert len(provider.fetch_calls) == 1
    assert provider.fetch_calls[0][0] == "44196397"
    assert provider.fetch_calls[0][1]["username"] == "openai"
    assert provider.fetch_calls[0][1]["start_time"] == "2026-10-20T10:00:00Z"
    assert provider.fetch_calls[0][1]["since_id"] is None

    with app.state.database.session_factory() as db:
        assert db.get(XSource, source["id"]).last_seen_post_id == "102"
        assert sorted(db.scalars(select(XPost.x_post_id))) == ["101", "102"]
        w1_posts = sorted(
            db.scalars(select(XPost.x_post_id).join(DeliveryTask).where(DeliveryTask.channel_id == c1["id"]))
        )
        w2_posts = sorted(
            db.scalars(select(XPost.x_post_id).join(DeliveryTask).where(DeliveryTask.channel_id == c2["id"]))
        )
        assert w1_posts == ["101", "102"]
        assert w2_posts == ["102"]

    # Newly joined w3 at 14:00 must NOT get post #103 posted at 13:30, only #104 at 14:30
    w3, c3, _, r3 = activate_pipeline(client, app, settings, telegram_id=71303, username="openai")
    with app.state.database.session_factory() as db:
        link3 = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == w3))
        link3.created_at = instant(14)
        db.get(Subscription, r3["id"]).updated_at = instant(14)
        db.commit()

    provider.posts_by_user["44196397"] = [
        timed_post(source["id"], "103", instant(13, 30)),
        timed_post(source["id"], "104", instant(14, 30)),
    ]
    assert service.poll_sources() == 2
    assert provider.fetch_calls[-1][1]["since_id"] == "102"
    with app.state.database.session_factory() as db:
        w3_posts = sorted(
            db.scalars(select(XPost.x_post_id).join(DeliveryTask).where(DeliveryTask.channel_id == c3["id"]))
        )
        assert w3_posts == ["104"]
        assert db.get(XSource, source["id"]).last_seen_post_id == "104"


def test_polling_first_batch_all_before_baseline_advances_last_seen_without_flooding(client, app, settings) -> None:
    w1, _, source, r1 = activate_pipeline(client, app, settings, telegram_id=71310, username="openai")
    with app.state.database.session_factory() as db:
        db.get(XSource, source["id"]).last_seen_post_id = None
        db.get(XSource, source["id"]).stream_rule_id = None
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == w1))
        link.created_at = instant(10)
        db.get(Subscription, r1["id"]).updated_at = instant(10)
        db.commit()

    provider = FakePublicProvider()
    provider.posts_by_user["44196397"] = [
        timed_post(source["id"], "90", instant(8)),
        timed_post(source["id"], "95", instant(9, 30)),
    ]
    service = CollectorService(app.state.database.session_factory, provider)
    assert service.poll_sources() == 0

    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XPost)) == 0
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 0
        assert db.get(XSource, source["id"]).last_seen_post_id == "95"

    # Next poll uses since_id="95" instead of start_time
    provider.posts_by_user["44196397"] = []
    service.poll_sources()
    assert provider.fetch_calls[-1][1]["since_id"] == "95"
    assert provider.fetch_calls[-1][1]["start_time"] is None


def test_edit_preserves_unpolled_posts_but_resume_excludes_pause(client, app, settings):
    space, _, source, rule = activate_pipeline(client, app, settings, telegram_id=71345)
    path = f"/api/v1/workspaces/{space}/subscriptions/{rule['id']}"
    session = app.state.database.session_factory
    with session.begin() as db:
        db.get(Subscription, rule["id"]).updated_at = instant(9)
        db.scalar(select(WorkspaceXSource)).created_at = instant(8)
    assert client.patch(path, json={"include_replies": True}).status_code == 200
    provider = FakePublicProvider()
    provider.posts_by_user["44196397"] = [timed_post(source["id"], "101", instant(10))]
    service = CollectorService(session, provider)
    assert service.poll_sources() == 1
    assert provider.fetch_calls[0][1]["start_time"] == "2026-10-20T09:00:00Z"
    assert client.patch(path, json={"status": "paused"}).status_code == 200
    paused = datetime.now(timezone.utc)
    assert client.patch(path, json={"status": "active"}).status_code == 200
    provider.posts_by_user["44196397"] = [timed_post(source["id"], "102", paused)]
    service.poll_sources()
    with session() as db:
        tasks = list(db.scalars(select(DeliveryTask)))
        assert [task.post.x_post_id for task in tasks] == ["101"]


@pytest.fixture
def four_sources(app, client, settings):
    space, channel, first, rule = activate_pipeline(client, app, settings, telegram_id=71346)
    session = app.state.database.session_factory
    with session.begin() as db:
        owner = db.get(Subscription, rule["id"]).created_by_user_id
        for index in range(2, 5):
            source = XSource(username=f"account{index}", x_user_id=str(index), display_name="test",
                             status=XSourceStatus.active)
            db.add(source)
            db.flush()
            db.add(WorkspaceXSource(workspace_id=space, x_source_id=source.id))
            db.add(Subscription(channel_id=channel["id"], workspace_id=space, x_source_id=source.id,
                                created_by_user_id=owner, status=SubscriptionStatus.active,
                                created_at=datetime.now(timezone.utc) + timedelta(seconds=index)))
    return session


def test_excess_route_never_polled_and_daily_budget_rotates(four_sources):
    class Budget(FakePublicProvider):
        def fetch_user_posts(self, uid, **kwargs):
            if len(self.fetch_calls) >= 2:
                raise XApiError(None, "local_request_limit", "")
            self.fetch_calls.append(uid)
            return []

    provider = Budget()
    service = CollectorService(four_sources, provider)
    with four_sources() as db:
        desired = service._rules._desired(db)
        assert {v[0] for v in desired.values()} == {"openai", "account2", "account3"}
    served = []
    for _ in range(3):
        provider.fetch_calls.clear()
        assert service.poll_sources() == 0 and not service._poll_completed
        assert len(provider.fetch_calls) == 2
        served.extend(provider.fetch_calls)
        provider.fetch_calls.extend(["full"])
        service.poll_sources()
    assert sorted(served) == sorted(["44196397", "2", "3"] * 2)


def test_slow_public_source_cannot_hold_up_next_reads(four_sources):
    from threading import Event, Lock
    entered, progressed, lock = Event(), Event(), Lock()
    class Slow(FakePublicProvider):
        def fetch_user_posts(self, uid, **kwargs):
            with lock:
                first = not entered.is_set()
                entered.set()
            if first:
                if progressed.wait(4):
                    self.fetch_calls.append(uid)
            else:
                self.fetch_calls.append(uid)
                progressed.set()
            return []
    provider = Slow()
    CollectorService(four_sources, provider, poll_concurrency=2).poll_sources()
    assert sorted(provider.fetch_calls) == ["2", "3", "44196397"]


def test_polling_isolates_source_errors_respects_429_backoff_and_source_delay(client, app, settings) -> None:
    workspace, channel, s1, r1 = activate_pipeline(client, app, settings, telegram_id=71320, username="acc_one")
    s2 = create_source(client, workspace, "acc_two")
    s3 = create_source(client, workspace, "acc_three")
    r2 = create_rule(client, workspace, channel["id"], s2["id"])
    r3 = create_rule(client, workspace, channel["id"], s3["id"])
    with app.state.database.session_factory() as db:
        for sid, uid, rid in [(s1["id"], "111", r1["id"]), (s2["id"], "222", r2["id"]), (s3["id"], "333", r3["id"])]:
            src = db.get(XSource, sid)
            src.x_user_id = uid
            src.status = XSourceStatus.active
            src.stream_rule_id = None
            src.last_seen_post_id = "10"
            db.get(Subscription, rid).status = SubscriptionStatus.active
            db.get(Subscription, rid).updated_at = instant(9)
            link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.x_source_id == sid))
            link.created_at = instant(9)
        db.commit()

    provider = FakePublicProvider()
    provider.posts_by_user["111"] = XApiError(404, "not_found", "gone")
    provider.posts_by_user["222"] = XApiError(429, "rate_limited", "slow down", retry_after=120)
    provider.posts_by_user["333"] = [timed_post(s3["id"], "20", instant(10), author_id="333")]

    now = [1000.0]
    waits: list[float] = []

    class RecordingEvent:
        def is_set(self) -> bool:
            return False

        def wait(self, timeout: float) -> bool:
            waits.append(timeout)
            return False

    service = CollectorService(
        app.state.database.session_factory,
        provider,
        stop_event=RecordingEvent(),
        poll_source_delay_seconds=0.5,
        clock=lambda: now[0],
    )
    assert service.poll_sources() == 1
    assert waits == [0.5, 0.5]
    with app.state.database.session_factory() as db:
        assert list(db.scalars(select(XPost.x_post_id))) == ["20"]

    # Immediate second poll (only +10s) skips rate-limited "222" while polling "111" and "333"
    provider.fetch_calls.clear()
    now[0] += 10.0
    service.poll_sources()
    polled_ids = {uid for uid, _ in provider.fetch_calls}
    assert "222" not in polled_ids
    assert polled_ids == {"111", "333"}

    # After Retry-After (120s) expires, "222" is polled again
    provider.fetch_calls.clear()
    provider.posts_by_user["222"] = [timed_post(s2["id"], "30", instant(11), author_id="222")]
    now[0] += 120.0
    assert service.poll_sources() == 1
    assert "222" in {uid for uid, _ in provider.fetch_calls}


def test_polling_rss_to_fxtwitter_author_id_recovery(client, app, settings) -> None:
    w1, _, source, r1 = activate_pipeline(client, app, settings, telegram_id=71330, username="openai")
    with app.state.database.session_factory() as db:
        src = db.get(XSource, source["id"])
        src.x_user_id = "rss:openai"
        src.last_seen_post_id = "10"
        db.get(Subscription, r1["id"]).updated_at = instant(9)
        db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == w1)).created_at = instant(9)
        db.commit()

    provider = FakePublicProvider()
    provider.posts_by_user["rss:openai"] = [timed_post(source["id"], "15", instant(10), author_id="44196397")]
    service = CollectorService(app.state.database.session_factory, provider)
    assert service.poll_sources() == 1
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 1


def test_auto_mode_public_poller_skips_credentialed_only_sources_and_fans_out_shared_posts(client, app, settings) -> None:
    key = Fernet.generate_key().decode("ascii")
    w1, c1, shared_source, r1 = activate_pipeline(client, app, settings, telegram_id=71340, username="shared_acc")
    w2, c2, _, r2 = activate_pipeline(client, app, settings, telegram_id=71341, username="shared_acc")
    private_source = create_source(client, w1, "private_acc")
    r_priv = create_rule(client, w1, c1["id"], private_source["id"])

    ciphertext, fingerprint = encrypt_workspace_x_token("official-w1-token", key)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceXCredential(workspace_id=w1, encrypted_token=ciphertext, token_fingerprint=fingerprint))
        priv = db.get(XSource, private_source["id"])
        priv.x_user_id = "999000"
        priv.status = XSourceStatus.active
        priv.last_seen_post_id = "10"
        db.get(Subscription, r_priv["id"]).status = SubscriptionStatus.active
        db.get(Subscription, r_priv["id"]).updated_at = instant(9)

        shared = db.get(XSource, shared_source["id"])
        shared.last_seen_post_id = "10"
        for sub_id in (r1["id"], r2["id"]):
            db.get(Subscription, sub_id).updated_at = instant(9)
        for link in db.scalars(select(WorkspaceXSource)):
            link.created_at = instant(9)
        db.commit()

    # Official worker for w1 ingests post "500" first into XPost
    official_service = CollectorService(app.state.database.session_factory, FakePublicProvider(),
                                        workspace_id=w1, credential_fingerprint=fingerprint)
    post_500 = timed_post(shared_source["id"], "500", instant(10))
    assert official_service.process_envelope(post_500, source_id=shared_source["id"]) is True

    # Global auto poller excludes credentialed workspaces (w1)
    public_provider = FakePublicProvider()
    public_provider.posts_by_user["44196397"] = [post_500]
    public_provider.posts_by_user["999000"] = [timed_post(private_source["id"], "600", instant(10), author_id="999000")]

    auto_poller = CollectorService(
        app.state.database.session_factory,
        public_provider,
        workspace_id=None,
        excluded_workspaces_provider=lambda db: collector_main.valid_credentialed_workspace_ids(db, key),
    )
    auto_poller.poll_sources()

    # Private source belonging only to credentialed w1 is NEVER polled by public poller
    assert [uid for uid, _ in public_provider.fetch_calls] == ["44196397"]
    # Shared post "500" already in XPost is STILL fanned out to uncredentialed w2, with no duplicate for w1!
    with app.state.database.session_factory() as db:
        tasks = list(db.scalars(select(DeliveryTask).order_by(DeliveryTask.channel_id)))
        assert sorted(t.channel_id for t in tasks) == sorted([c1["id"], c2["id"]])


def test_run_public_poller_reports_polling_telemetry_and_waits_interval(monkeypatch) -> None:
    result = SimpleNamespace(
        sources=SimpleNamespace(verified=0, invalid=0, deferred=0),
        rules=SimpleNamespace(desired=2, created=0, deleted=0, adopted=0),
        compensated_posts=1,
        tasks_enqueued=1,
    )
    service = Mock()
    service.run_once.return_value = result
    telemetry = Mock()
    queue = Mock()
    metrics = Mock()
    monkeypatch.setattr(collector_main, "RedisDeliveryQueue", Mock(return_value=queue))
    monkeypatch.setattr(collector_main, "MetricRecorder", Mock(return_value=metrics))
    monkeypatch.setattr(collector_main, "Telemetry", Mock(return_value=telemetry))
    monkeypatch.setattr(collector_main, "XRequestBudget", Mock())
    monkeypatch.setattr(collector_main, "build_public_x_provider", Mock(return_value=FakePublicProvider()))
    monkeypatch.setattr(collector_main, "CollectorService", Mock(return_value=service))

    settings = Settings(_env_file=None, x_collector_provider="fxtwitter", x_poll_interval_seconds=45, x_poll_source_delay_seconds=0.25)
    stopped = PlannedStop(2)
    collector_main.run_public_poller(SimpleNamespace(session_factory=Mock()), settings, stopped, logging.getLogger("test"))

    telemetry.start_collector.assert_called_once_with(mode="polling")
    assert telemetry.collector_poll_completed.call_count == 2
    assert stopped.waits == [45, 45]
    telemetry.close.assert_called_once()
    queue.close.assert_called_once()
    metrics.close.assert_called_once()


def test_polling_telemetry_alerts_and_overview_status(client, app, settings, monkeypatch) -> None:
    workspace, _, _, _ = seed_history(client, app, settings, 1)
    telemetry, clock = monitor()
    telemetry.start_collector(mode="polling")
    poll_settings = settings.model_copy(update={"x_collector_provider": "fxtwitter", "x_poll_interval_seconds": 60})
    try:
        telemetry.collector_poll_completed()
        snap = telemetry.snapshot()
        instance = snap["collector"]["instances"][0]
        assert instance["collector_mode"] == "polling"
        assert instance["last_poll_completed_at"] == clock[0].isoformat()

        # Overview shows "polling" for healthy active polling collector
        monkeypatch.setattr(app.state.telemetry, "snapshot", telemetry.snapshot)
        overview_resp = client.get(f"/api/v1/workspaces/{workspace}/overview")
        assert overview_resp.status_code == 200
        assert overview_resp.json()["services"]["collector"] == "polling"

        # Operational alerts treat healthy polling collector as ok (no stream_inactive)
        with app.state.database.session_factory() as db:
            clock[0] += timedelta(seconds=30)
            alerts = operational_alerts(db, telemetry.snapshot(), credential_settings=poll_settings)
            assert alerts["checks"]["stream"] == "ok"
            assert not any(item["code"] == "stream_inactive" for item in alerts["items"])

            # Heartbeat expires (> 45s) -> alert
            clock[0] += timedelta(seconds=20)
            alerts = operational_alerts(db, telemetry.snapshot(), credential_settings=poll_settings)
            assert alerts["checks"]["stream"] == "alert"
            assert any(item["code"] == "stream_inactive" for item in alerts["items"])

            # Refresh heartbeat without completing poll past max(120, 60*3)=180s -> alert
            clock[0] += timedelta(seconds=150)
            telemetry._write_state()
            alerts = operational_alerts(db, telemetry.snapshot(), credential_settings=poll_settings)
            assert alerts["checks"]["stream"] == "alert"
            assert any(item["code"] == "stream_inactive" for item in alerts["items"])

            # Completing a poll recovers back to ok
            telemetry.collector_poll_completed()
            alerts = operational_alerts(db, telemetry.snapshot(), credential_settings=poll_settings)
            assert alerts["checks"]["stream"] == "ok"
    finally:
        telemetry.close()

    # After close(), phase == "stopped" -> overview reports "disconnected"
    overview_after_stop = client.get(f"/api/v1/workspaces/{workspace}/overview")
    assert overview_after_stop.json()["services"]["collector"] == "disconnected"


def test_deploy_templates_expose_no_api_collector_env_vars() -> None:
    required_vars = (
        "X_COLLECTOR_PROVIDER",
        "FXTWITTER_API_BASE_URL",
        "X_RSS_URL_TEMPLATE",
        "X_POLL_INTERVAL_SECONDS",
        "X_POLL_SOURCE_DELAY_SECONDS",
    )
    for filename in (".env.example", ".env.ip.example", "docker-compose.yml", "docker-compose.ip.yml"):
        content = (ROOT / filename).read_text()
        for var in required_vars:
            assert var in content, f"{filename} missing {var}"


def test_no_api_verify_ignores_credential_changes_and_handles_404_and_rss_numeric_id(
    client, app, settings, monkeypatch
) -> None:
    key = Fernet.generate_key().decode("ascii")
    app.state.settings = settings.model_copy(update={"x_collector_provider": "rss", "credential_encryption_key": key})
    workspace_id = login(client, settings, 71401)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "openai")
    with app.state.database.session_factory() as db:
        src = db.get(XSource, source["id"])
        src.x_user_id = "44196397"
        src.status = XSourceStatus.active
        db.commit()

    class MutatingRssProvider(FakePublicProvider):
        def lookup_user(self, username: str) -> XUser:
            ciphertext, fingerprint = encrypt_workspace_x_token("unrelated-token", key)
            with app.state.database.session_factory() as db:
                db.add(WorkspaceXCredential(workspace_id=workspace_id, encrypted_token=ciphertext, token_fingerprint=fingerprint))
                db.commit()
            return XUser(id=f"rss:{username}", username=username, name="RSS OpenAI")

    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: MutatingRssProvider())
    resp = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert resp.status_code == 200
    assert resp.json()["x_user_id"] == "44196397"
    assert resp.json()["display_name"] == "RSS OpenAI"

    # A transient upstream 404 must not disable a shared source.
    not_found_provider = FakePublicProvider()
    not_found_provider.users["openai"] = XApiError(404, "not_found", "missing")
    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: not_found_provider)
    missing = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert missing.status_code == 422
    with app.state.database.session_factory() as db:
        preserved = db.get(XSource, source["id"])
        assert preserved.status == XSourceStatus.active
        assert preserved.x_user_id == "44196397"
        assert preserved.display_name == "RSS OpenAI"


def test_auto_mode_enforces_credential_rotation_when_official_api_was_used(client, app, settings, monkeypatch) -> None:
    key = Fernet.generate_key().decode("ascii")
    app.state.settings = settings.model_copy(update={"x_collector_provider": "auto", "credential_encryption_key": key})
    workspace_id = login(client, settings, 71402)["current_workspace"]["id"]
    assert client.put(
        f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": "initial-auto-token"}
    ).status_code == 200

    class RotatingOfficialApi:
        def __init__(self, _token, **_kwargs):
            pass

        def lookup_user(self, username: str) -> XUser:
            ciphertext, fingerprint = encrypt_workspace_x_token("rotated-auto-token", key)
            with app.state.database.session_factory() as db:
                row = db.get(WorkspaceXCredential, workspace_id)
                row.encrypted_token = ciphertext
                row.token_fingerprint = fingerprint
                db.commit()
            return XUser(id="5555", username=username, name="Rotated")

    monkeypatch.setattr(resources, "XApi", RotatingOfficialApi)
    resp = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "rotated_user"})
    assert resp.status_code == 409


def test_polling_interruptible_delay_and_local_budget_halt(client, app, settings) -> None:
    workspace, channel, s1, r1 = activate_pipeline(client, app, settings, telegram_id=71410, username="first_acc")
    s2 = create_source(client, workspace, "second_acc")
    r2 = create_rule(client, workspace, channel["id"], s2["id"])
    with app.state.database.session_factory() as db:
        for sid, uid, rid in [(s1["id"], "1001", r1["id"]), (s2["id"], "1002", r2["id"])]:
            src = db.get(XSource, sid)
            src.x_user_id = uid
            src.status = XSourceStatus.active
            src.last_seen_post_id = "10"
            db.get(Subscription, rid).status = SubscriptionStatus.active
            db.get(Subscription, rid).updated_at = instant(9)
            db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.x_source_id == sid)).created_at = instant(9)
        db.commit()

    # Interrupt during inter-source delay -> second source is NOT polled
    provider = FakePublicProvider()
    provider.posts_by_user["1001"] = []
    provider.posts_by_user["1002"] = []

    class InterruptOnWait:
        def __init__(self):
            self.stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, _timeout):
            self.stopped = True
            return True

    service = CollectorService(
        app.state.database.session_factory,
        provider,
        stop_event=InterruptOnWait(),
        poll_source_delay_seconds=1.0,
    )
    service.poll_sources()
    assert len(provider.fetch_calls) == 1

    # Local daily budget halt stops current poll cycle immediately without crashing
    provider2 = FakePublicProvider()
    provider2.posts_by_user["1001"] = XApiError(429, "local_request_limit", "budget exhausted")
    provider2.posts_by_user["1002"] = XApiError(429, "local_request_limit", "budget exhausted")
    CollectorService(app.state.database.session_factory, provider2).poll_sources()
    assert len(provider2.fetch_calls) == 1


@pytest.mark.parametrize("provider", ["fxtwitter", "rss", "x_api", "auto"])
def test_collector_main_dispatches_each_provider_mode(monkeypatch, provider) -> None:
    events: list[str] = []
    settings = Settings(_env_file=None, x_collector_provider=provider)
    fake_db = Mock()

    class FakeStopEvent:
        def __init__(self):
            self.set_called = False
            self.waits = 0

        def is_set(self):
            return self.set_called or self.waits >= 1

        def set(self):
            self.set_called = True

        def wait(self, _timeout):
            self.waits += 1
            return True

    class FakeSupervisor:
        def __init__(self, *_args):
            events.append("supervisor_init")

        def refresh(self):
            events.append("supervisor_refresh")

        def stop(self):
            events.append("supervisor_stop")

    class FakeThread:
        def __init__(self, *, target, args, kwargs, **_rest):
            self._target = target
            self._args = args
            self._kwargs = kwargs

        def start(self):
            events.append(f"thread_start:exclude={self._kwargs.get('exclude_credentialed_workspaces')}")

        def join(self):
            events.append("thread_join")

    def fake_public_poller(_db, _settings, _stopped, _logger, *, exclude_credentialed_workspaces=False):
        events.append(f"public_poller:exclude={exclude_credentialed_workspaces}")

    monkeypatch.setattr(collector_main, "get_settings", lambda: settings)
    monkeypatch.setattr(collector_main, "Database", lambda _url: fake_db)
    monkeypatch.setattr(collector_main.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(collector_main.threading, "Event", FakeStopEvent)
    monkeypatch.setattr(collector_main.threading, "Thread", FakeThread)
    monkeypatch.setattr(collector_main, "WorkspaceCollectorSupervisor", FakeSupervisor)
    monkeypatch.setattr(collector_main, "run_public_poller", fake_public_poller)

    collector_main.main()

    fake_db.dispose.assert_called_once()
    if provider in {"fxtwitter", "rss"}:
        assert events == ["public_poller:exclude=False"]
    elif provider == "x_api":
        assert events == ["supervisor_init", "supervisor_refresh", "supervisor_stop"]
    else:
        assert events == [
            "supervisor_init",
            "thread_start:exclude=True",
            "supervisor_refresh",
            "supervisor_stop",
            "thread_join",
        ]


def test_config_rejects_ssrf_metadata_port_zero_non_ascii_and_loopback() -> None:
    for bad_fx in [
        "https://api.fxtwitter.com:0",
        "https://api.fxtwitter.com/中文",
        "https://localhost/api",
        "https://sub.localhost/api",
        "https://127.0.0.1/api",
        "https://[::1]/api",
        "https://10.0.0.1/api",
        "https://192.168.1.1/api",
        "https://[fc00::1]/api",
        "https://169.254.169.254/latest",
        "https://[::ffff:169.254.169.254]/latest",
        "https://metadata.google.internal/computeMetadata",
        "https://[fe80::1]/api",
        "https://[fe80::1%25eth0]/api",
        "https://[fd00:ec2::254]/api",
        "https://0.0.0.0/api",
        "https://[::]/api",
    ]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, fxtwitter_api_base_url=bad_fx)

    for bad_rss in [
        "https://rss.example.com:0/{username}",
        "https://rss.example.com/中文/{username}",
        "https://rss.example.com/a/../{username}",
        "http://169.254.169.254/{username}",
        "http://[::ffff:169.254.169.254]/{username}",
        "http://metadata.google.internal/{username}",
        "http://[fe80::1]/{username}",
        "http://[fd00:ec2::254]/{username}",
        "http://0.0.0.0/{username}",
        "http://[::]/{username}",
    ]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, x_rss_url_template=bad_rss)

    # Self-hosted loopback/RFC1918 RSSHub remains allowed for RSS templates
    assert Settings(_env_file=None, x_rss_url_template="http://127.0.0.1:1200/twitter/user/{username}").x_rss_url_template
    assert Settings(_env_file=None, x_rss_url_template="http://10.0.0.5:1200/twitter/user/{username}").x_rss_url_template


def test_no_api_mode_enforces_tenant_isolation_roles_origin_and_subscription_readiness(
    client, app, settings, monkeypatch
) -> None:
    from apps.api.app.db import WorkspaceMember, WorkspaceRole, WorkspaceSourceStatus

    provider = FakePublicProvider()
    provider.users["openai"] = XUser(id="44196397", username="OpenAI", name="OpenAI")
    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: provider)

    owner_session = login(client, settings, 71501)
    ws1 = owner_session["current_workspace"]["id"]
    source = client.post(f"/api/v1/workspaces/{ws1}/x-sources", json={"username": "openai"}).json()
    channel = create_channel(client, ws1, -10071501)

    # ensure_subscription_ready in no-API mode still blocks unverified channel
    assert client.post(
        f"/api/v1/workspaces/{ws1}/subscriptions",
        json={"channel_id": channel["id"], "x_source_id": source["id"]},
    ).status_code == 409

    # Activate channel, then verify disabled link and invalid source still return 409
    with app.state.database.session_factory() as db:
        ch = db.get(TelegramChannel, channel["id"])
        ch.status = ChannelStatus.active
        ch.bot_can_post = True
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == ws1))
        link.status = WorkspaceSourceStatus.disabled
        db.commit()
    assert client.post(
        f"/api/v1/workspaces/{ws1}/subscriptions",
        json={"channel_id": channel["id"], "x_source_id": source["id"]},
    ).status_code == 409

    with app.state.database.session_factory() as db:
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == ws1))
        link.status = WorkspaceSourceStatus.enabled
        db.get(XSource, source["id"]).status = XSourceStatus.invalid
        db.commit()
    assert client.post(
        f"/api/v1/workspaces/{ws1}/subscriptions",
        json={"channel_id": channel["id"], "x_source_id": source["id"]},
    ).status_code == 409

    # Evil / missing Origin rejected with 403
    assert client.post(
        f"/api/v1/workspaces/{ws1}/x-sources",
        headers={"Origin": "https://evil.example"},
        json={"username": "openai"},
    ).status_code == 403
    assert client.post(
        f"/api/v1/workspaces/{ws1}/x-sources/{source['id']}/verify",
        headers={"Origin": "https://evil.example"},
    ).status_code == 403

    # Non-manager roles (viewer / operator) rejected with 403
    for role in (WorkspaceRole.viewer, WorkspaceRole.operator):
        with app.state.database.session_factory() as db:
            member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == ws1))
            member.role = role
            db.commit()
        assert client.post(f"/api/v1/workspaces/{ws1}/x-sources", json={"username": "openai"}).status_code == 403
        assert client.post(f"/api/v1/workspaces/{ws1}/x-sources/{source['id']}/verify").status_code == 403
        assert client.post(
            f"/api/v1/workspaces/{ws1}/subscriptions",
            json={"channel_id": channel["id"], "x_source_id": source["id"]},
        ).status_code == 403

    # Cross-workspace isolation strictly returns 404
    login(client, settings, 71502)
    assert client.get(f"/api/v1/workspaces/{ws1}/x-sources").status_code == 404
    assert client.post(f"/api/v1/workspaces/{ws1}/x-sources", json={"username": "openai"}).status_code == 404
    assert client.post(f"/api/v1/workspaces/{ws1}/x-sources/{source['id']}/verify").status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws1}/x-credential").status_code == 404


def test_verify_x_source_cannot_unban_platform_disabled_source_before_or_during_lookup(
    client, app, settings, monkeypatch
) -> None:
    workspace_id = login(client, settings, 71510)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "disabled_acc")
    with app.state.database.session_factory() as db:
        db.get(XSource, source["id"]).status = XSourceStatus.disabled
        db.commit()

    called = []

    class ForbiddenProvider(FakePublicProvider):
        def lookup_user(self, username: str) -> XUser:
            called.append(username)
            return XUser(id="9001", username=username, name="Should Not Unban")

    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: ForbiddenProvider())
    resp = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert resp.status_code == 409
    assert called == []
    with app.state.database.session_factory() as db:
        assert db.get(XSource, source["id"]).status == XSourceStatus.disabled

    # Concurrent platform disable during upstream lookup must also be rejected with 409
    with app.state.database.session_factory() as db:
        db.get(XSource, source["id"]).status = XSourceStatus.pending_verification
        db.commit()

    class DisablingDuringLookupProvider(FakePublicProvider):
        def lookup_user(self, username: str) -> XUser:
            with app.state.database.session_factory() as db:
                db.get(XSource, source["id"]).status = XSourceStatus.disabled
                db.commit()
            return XUser(id="9001", username=username, name="Race Unban")

    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: DisablingDuringLookupProvider())
    race_resp = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert race_resp.status_code == 409
    with app.state.database.session_factory() as db:
        assert db.get(XSource, source["id"]).status == XSourceStatus.disabled


def test_apply_verified_user_and_api_reject_malformed_upstream_user_fields(client, app, settings, monkeypatch) -> None:
    from apps.x_sources import apply_verified_user

    dummy = XSource(username="openai", display_name="OpenAI")
    for bad_user in [
        XUser(id="12345", username="a OR from:victim", name="Injected"),
        XUser(id="12345", username="../admin", name="Traversal"),
        XUser(id="not-numeric", username="openai", name="Bad ID"),
        XUser(id="rss:victim", username="openai", name="Mismatched RSS ID"),
        XUser(id="1" * 33, username="openai", name="Too Long ID"),
    ]:
        with pytest.raises(ValueError):
            apply_verified_user(dummy, bad_user)

    workspace_id = login(client, settings, 71520)["current_workspace"]["id"]
    malicious_provider = FakePublicProvider()
    malicious_provider.users["openai"] = XUser(id="12345", username="a OR from:victim", name="Injected")
    monkeypatch.setattr(resources, "build_public_x_provider", lambda *_a, **_kw: malicious_provider)

    resp = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources", json={"username": "openai"})
    assert resp.status_code == 503
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XSource)) == 0


def test_posts_rejects_non_numeric_post_id_and_rss_cross_source_author_id_hijack(client, app, settings) -> None:
    w1, _, alice, r1 = activate_pipeline(client, app, settings, telegram_id=71530, username="alice")
    with app.state.database.session_factory() as db:
        db_alice = db.get(XSource, alice["id"])
        db_alice.x_user_id = "rss:alice"
        db_alice.last_seen_post_id = "100"
        db.commit()
    w2, _, bob, r2 = activate_pipeline(client, app, settings, telegram_id=71531, username="bob")
    with app.state.database.session_factory() as db:
        db_bob = db.get(XSource, bob["id"])
        db_bob.x_user_id = "2002"
        db_bob.last_seen_post_id = "100"
        for sub_id in (r1["id"], r2["id"]):
            db.get(Subscription, sub_id).updated_at = instant(9)
        for link in db.scalars(select(WorkspaceXSource)):
            link.created_at = instant(9)
        db.commit()

    provider = FakePublicProvider()
    # Non-numeric x_post_id AND hijacked author_id owned by bob ("2002")
    provider.posts_by_user["rss:alice"] = [
        timed_post(alice["id"], "bad-id-999", instant(10), author_id="rss:alice"),
        timed_post(alice["id"], "200", instant(10), author_id="2002"),
    ]
    provider.posts_by_user["2002"] = []

    service = CollectorService(app.state.database.session_factory, provider)
    assert service.poll_sources() == 0
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XPost)) == 0
        assert db.get(XSource, alice["id"]).last_seen_post_id == "100"


def test_cross_source_x_post_id_collision_does_not_drop_original_or_misattribute_repost(client, app, settings) -> None:
    w1, c1, alice, r1 = activate_pipeline(client, app, settings, telegram_id=71540, username="alice")
    with app.state.database.session_factory() as db:
        db.get(XSource, alice["id"]).x_user_id = "1001"
        db.get(XSource, alice["id"]).last_seen_post_id = "10"
        db.commit()
    w2, c2, bob, r2 = activate_pipeline(client, app, settings, telegram_id=71541, username="bob")
    with app.state.database.session_factory() as db:
        db.get(XSource, bob["id"]).x_user_id = "2002"
        db.get(XSource, bob["id"]).last_seen_post_id = "10"
        sub1 = db.get(Subscription, r1["id"])
        sub1.include_reposts = True
        sub1.updated_at = instant(9)
        sub2 = db.get(Subscription, r2["id"])
        sub2.include_originals = True
        sub2.include_reposts = False
        sub2.updated_at = instant(9)
        for link in db.scalars(select(WorkspaceXSource)):
            link.created_at = instant(9)
        db.commit()

    service = CollectorService(app.state.database.session_factory, FakePublicProvider())

    # Order A: alice reposts tweet 999 first, then bob's original 999 arrives -> bob reclaims and fans out to w2
    alice_repost = timed_post(alice["id"], "999", instant(10), author_id="1001")
    alice_repost.data["referenced_tweets"] = [{"type": "retweeted", "id": "999"}]
    bob_original = timed_post(bob["id"], "999", instant(10), author_id="2002")

    assert service.process_envelope(alice_repost, source_id=alice["id"], compensation=True) is True
    service.process_envelope(bob_original, source_id=bob["id"], compensation=True)

    with app.state.database.session_factory() as db:
        post_999 = db.scalar(select(XPost).where(XPost.x_post_id == "999"))
        assert post_999 is not None
        assert post_999.x_source_id == bob["id"]
        assert post_999.is_repost is False
        w2_tasks = list(db.scalars(select(DeliveryTask).where(DeliveryTask.channel_id == c2["id"], DeliveryTask.post_id == post_999.id)))
        assert len(w2_tasks) == 1

    # Order B: bob's original 888 arrives first, then alice's repost 888 collides -> bob stays owner, no misattributed w1 delivery
    bob_orig_888 = timed_post(bob["id"], "888", instant(10), author_id="2002")
    alice_repost_888 = timed_post(alice["id"], "888", instant(10), author_id="1001")
    alice_repost_888.data["referenced_tweets"] = [{"type": "retweeted", "id": "888"}]

    assert service.process_envelope(bob_orig_888, source_id=bob["id"], compensation=True) is True
    assert service.process_envelope(alice_repost_888, source_id=alice["id"], compensation=True) is False

    with app.state.database.session_factory() as db:
        post_888 = db.scalar(select(XPost).where(XPost.x_post_id == "888"))
        assert post_888 is not None
        assert post_888.x_source_id == bob["id"]
        assert post_888.is_repost is False
        w1_tasks_888 = list(db.scalars(select(DeliveryTask).where(DeliveryTask.channel_id == c1["id"], DeliveryTask.post_id == post_888.id)))
        assert w1_tasks_888 == []


@pytest.mark.parametrize("bad_token", ["tok\x00en", "tok\x7fen", "tok\ren", "tok\nen", "token中文"])
def test_x_credential_rejects_control_chars_and_non_ascii_tokens(client, app, settings, bad_token) -> None:
    app.state.settings = settings.model_copy(update={"credential_encryption_key": Fernet.generate_key().decode("ascii")})
    workspace_id = login(client, settings, 71550)["current_workspace"]["id"]
    resp = client.put(f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": bad_token})
    assert resp.status_code == 422

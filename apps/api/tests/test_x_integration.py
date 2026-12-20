from __future__ import annotations

import json
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import (
    AuditLog,
    ChannelStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    XSource,
    XSourceStatus,
)
from apps.api.tests.test_workspace_resources import create_channel, create_rule, create_source, login
from apps.collector.rules import StreamRuleSynchronizer, stream_rule_tag
from apps.collector.service import CollectorService
from apps.x_api import XApi, XApiError, XStreamRule, XUser


class FakeXApi:
    def __init__(self) -> None:
        self.users: dict[str, XUser | XApiError] = {}
        self.rules: list[XStreamRule] = []
        self.next_rule_id = 100
        self.added: list[dict[str, str]] = []
        self.deleted: list[str] = []

    def lookup_user(self, username: str) -> XUser:
        result = self.users[username]
        if isinstance(result, XApiError):
            raise result
        return result

    def list_stream_rules(self) -> list[XStreamRule]:
        return list(self.rules)

    def add_stream_rules(self, rules: list[dict[str, str]]) -> list[XStreamRule]:
        self.added.extend(rules)
        created = []
        for payload in rules:
            rule = XStreamRule(id=str(self.next_rule_id), value=payload["value"], tag=payload.get("tag"))
            self.next_rule_id += 1
            self.rules.append(rule)
            created.append(rule)
        return created

    def delete_stream_rules(self, rule_ids: list[str]) -> None:
        self.deleted.extend(rule_ids)
        self.rules = [rule for rule in self.rules if rule.id not in rule_ids]


def configure_workspace_api(client, app, workspace_id, fake, monkeypatch):
    from cryptography.fernet import Fernet
    from apps.api.app.api import resources

    app.state.settings.x_collector_provider = "x_api"
    app.state.settings.credential_encryption_key = Fernet.generate_key().decode()
    token = f"synthetic-workspace-token-{workspace_id}"
    response = client.put(f"/api/v1/workspaces/{workspace_id}/x-credential", json={"bearer_token": token})
    assert response.status_code == 200

    def api_factory(actual_token, **kwargs):
        assert actual_token == token
        return fake

    monkeypatch.setattr(resources, "XApi", api_factory)


def test_verify_x_source_updates_shared_source(client: TestClient, app, settings, monkeypatch) -> None:
    workspace_id = login(client, settings, 31001)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "OpenAI")
    fake = FakeXApi()
    fake.users["openai"] = XUser(id="44196397", username="OpenAI", name="OpenAI")
    configure_workspace_api(client, app, workspace_id, fake, monkeypatch)

    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")

    assert response.status_code == 200
    payload = response.json()
    assert payload["x_user_id"] == "44196397"
    assert payload["username"] == "openai"
    assert payload["display_name"] == "OpenAI"
    assert payload["source_status"] == "active"
    with app.state.database.session_factory() as db:
        record = db.get(XSource, source["id"])
        assert record is not None and record.status == XSourceStatus.active
        assert "x_source.verify" in set(db.scalars(select(AuditLog.action)))


def test_verify_x_source_requires_configuration(client: TestClient, app, settings) -> None:
    app.state.settings.x_collector_provider = "x_api"
    workspace_id = login(client, settings, 32001)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "OpenAI")
    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")
    assert response.status_code == 503
    assert response.json()["detail"] == "请先在工作空间设置中配置 X API 凭证"


@pytest.mark.parametrize("initial_status", [XSourceStatus.pending_verification, XSourceStatus.active])
def test_missing_x_user_audited_without_changing_shared_source_or_rules(
    client: TestClient, app, settings, monkeypatch, initial_status,
) -> None:
    workspace_id = login(client, settings, 33001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10033001)
    source = create_source(client, workspace_id, "missing_user")
    rule = create_rule(client, workspace_id, channel["id"], source["id"])
    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_channel is not None and db_rule is not None
        db.get(XSource, source["id"]).status = initial_status
        db_channel.bot_can_post = True
        db_channel.status = ChannelStatus.active
        db_rule.status = SubscriptionStatus.active
        db.commit()
    fake = FakeXApi()
    fake.users["missing_user"] = XApiError(404, "not_found", "X 用户不存在")
    configure_workspace_api(client, app, workspace_id, fake, monkeypatch)

    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")

    assert response.status_code == 422
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_source is not None and db_source.status == initial_status
        assert db_rule is not None and db_rule.status == SubscriptionStatus.active
        assert db.scalar(select(AuditLog.id).where(
            AuditLog.action == "x_source.verification_failed", AuditLog.workspace_id == workspace_id,
            AuditLog.target_id == source["id"],
        )) is not None


def test_stream_rule_sync_manages_only_active_relaydesk_sources(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as client:
        workspace_id = login(client, settings, 34001)["current_workspace"]["id"]
        channel = create_channel(client, workspace_id, -10034001)
        source = create_source(client, workspace_id, "OpenAI")
        rule = create_rule(client, workspace_id, channel["id"], source["id"])
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_source is not None and db_rule is not None
        db_source.x_user_id = "44196397"
        db_source.status = XSourceStatus.active
        db_rule.status = SubscriptionStatus.active
        db.commit()

        fake = FakeXApi()
        fake.rules = [
            XStreamRule(id="external", value="from:someone", tag="other-system"),
            XStreamRule(id="stale", value="from:oldname", tag=stream_rule_tag(source["id"])),
        ]
        result = StreamRuleSynchronizer(fake).sync(db)

        assert result.created == 1
        assert result.deleted == 1
        assert fake.deleted == ["stale"]
        assert fake.added == [{"value": "from:openai", "tag": stream_rule_tag(source["id"])}]
        assert any(rule.id == "external" for rule in fake.rules)
        db_source = db.get(XSource, source["id"])
        assert db_source is not None and db_source.stream_rule_id == "100"


def test_collector_verifies_pending_sources_before_rule_sync(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as client:
        workspace_id = login(client, settings, 35001)["current_workspace"]["id"]
        channel = create_channel(client, workspace_id, -10035001)
        source = create_source(client, workspace_id, "XDevelopers")
        rule = create_rule(client, workspace_id, channel["id"], source["id"])
    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_channel is not None and db_rule is not None
        db_channel.bot_can_post = True
        db_channel.status = ChannelStatus.active
        db_rule.status = SubscriptionStatus.active
        db.commit()

    fake = FakeXApi()
    fake.users["xdevelopers"] = XUser(id="2244994945", username="XDevelopers", name="X Developers")
    service = CollectorService(app.state.database.session_factory, fake)
    result = service.run_once()

    assert result.sources.verified == 1
    assert result.rules.created == 1
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        assert db_source is not None
        assert db_source.status == XSourceStatus.active
        assert db_source.stream_rule_id == "100"


class JsonResponse(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def test_x_api_lookup_treats_not_found_error_payload_as_404(monkeypatch) -> None:
    payload = {"errors": [{"title": "Not Found Error", "detail": "missing"}]}
    monkeypatch.setattr("apps.x_api.urlopen", lambda *_args, **_kwargs: JsonResponse(json.dumps(payload).encode()))

    try:
        XApi("token").lookup_user("missing")
    except XApiError as exc:
        assert exc.status_code == 404
        assert exc.title == "not_found"
    else:
        raise AssertionError("missing user should raise XApiError")


def test_transient_verification_error_does_not_invalidate_active_source(client: TestClient, app, settings, monkeypatch) -> None:
    workspace_id = login(client, settings, 36001)["current_workspace"]["id"]
    source = create_source(client, workspace_id, "OpenAI")
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        assert db_source is not None
        db_source.x_user_id = "44196397"
        db_source.status = XSourceStatus.active
        db.commit()
    fake = FakeXApi()
    fake.users["openai"] = XApiError(429, "Too Many Requests", "rate limited", retry_after=60)
    configure_workspace_api(client, app, workspace_id, fake, monkeypatch)

    response = client.post(f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}/verify")

    assert response.status_code == 503
    assert "稍后重试" in response.json()["detail"]
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        assert db_source is not None
        assert db_source.status == XSourceStatus.active
        assert db_source.x_user_id == "44196397"


def test_stream_rule_sync_removes_stale_managed_rules_without_touching_external_rules(app) -> None:
    fake = FakeXApi()
    fake.rules = [
        XStreamRule(id="external", value="from:someone", tag="other-system"),
        XStreamRule(id="stale", value="from:old", tag="relaydesk:x-source:missing"),
    ]
    with app.state.database.session_factory() as db:
        result = StreamRuleSynchronizer(fake).sync(db)

    assert result.desired == 0
    assert result.deleted == 1
    assert fake.deleted == ["stale"]
    assert fake.rules == [XStreamRule(id="external", value="from:someone", tag="other-system")]


def test_x_api_filtered_stream_parses_matching_rules_and_media(monkeypatch) -> None:
    event = {
        "data": {
            "id": "700",
            "author_id": "44196397",
            "text": "hello",
            "created_at": "2026-08-26T10:00:00.000Z",
        },
        "includes": {"media": [{"media_key": "3_a", "type": "photo", "url": "https://pbs.twimg.com/a.jpg"}]},
        "matching_rules": [{"id": "rule-1", "tag": "relaydesk:x-source:source-1"}],
    }
    response = JsonResponse(("\n" + json.dumps(event) + "\n").encode())
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["authorization"] = request.headers.get("Authorization")
        captured["timeout"] = timeout
        return response

    monkeypatch.setattr("apps.x_api.urlopen", fake_urlopen)
    iterator = XApi("secret", timeout_seconds=10).iter_filtered_stream(stop_after_seconds=60)
    result = next(iterator)
    iterator.close()

    assert result.data["id"] == "700"
    assert result.includes["media"][0]["media_key"] == "3_a"
    assert result.matching_rules[0]["tag"] == "relaydesk:x-source:source-1"
    assert "tweet.fields=" in str(captured["url"])
    assert "entities" in str(captured["url"])
    assert "media.fields=" in str(captured["url"])
    assert "variants" in str(captured["url"])
    assert captured["authorization"] == "Bearer secret"
    assert captured["timeout"] == 30


def test_x_api_compensation_paginates_user_timeline(monkeypatch) -> None:
    responses = iter([
        JsonResponse(json.dumps({
            "data": [{"id": "702", "author_id": "44196397", "text": "second", "created_at": "2026-08-26T10:02:00Z"}],
            "meta": {"next_token": "next-page"},
        }).encode()),
        JsonResponse(json.dumps({
            "data": [{"id": "701", "author_id": "44196397", "text": "first", "created_at": "2026-08-26T10:01:00Z"}],
            "meta": {},
        }).encode()),
    ])
    urls: list[str] = []

    def fake_urlopen(request, timeout):
        urls.append(request.full_url)
        return next(responses)

    monkeypatch.setattr("apps.x_api.urlopen", fake_urlopen)
    posts = XApi("secret").fetch_user_posts("44196397", since_id="700", max_pages=3)

    assert [post.data["id"] for post in posts] == ["702", "701"]
    assert "entities" in urls[0]
    assert "since_id=700" in urls[0]
    assert "max_results=100" in urls[0]
    assert "pagination_token=next-page" in urls[1]

def test_x_api_compensation_rejects_truncated_timeline(monkeypatch) -> None:
    response = JsonResponse(json.dumps({
        "data": [{"id": "702", "author_id": "44196397", "text": "second", "created_at": "2026-08-26T10:02:00Z"}],
        "meta": {"next_token": "still-more"},
    }).encode())

    monkeypatch.setattr("apps.x_api.urlopen", lambda request, timeout: response)

    with pytest.raises(XApiError) as exc_info:
        XApi("secret").fetch_user_posts("44196397", since_id="700", max_pages=1)

    assert exc_info.value.title == "compensation_page_limit"

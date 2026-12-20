"""Real API and collector against temporary SQLite, with no outbound requests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from apps import route_limits
from apps.api.app.auth.session import normalized_utc
from apps.api.app.db import (
    ChannelStatus, DeliveryTask, DeliveryTaskStatus, ForwardCooldown, ForwardKey, Subscription,
    TelegramChannel, TelegramUser, Workspace, WorkspaceMember, WorkspaceRole, WorkspaceXSource,
    XSource, XSourceStatus,
)
from apps.api.app.db.models import utc_now
from apps.api.tests.test_post_pipeline import envelope
from apps.api.tests.test_privacy import confirm
from apps.api.tests.test_workspace_resources import login
from apps.collector.posts import PostIngestor


@pytest.fixture
def routes(app, client, settings):
    identity = login(client, settings, 69110)
    user = identity["user"]["id"]
    personal = identity["current_workspace"]["id"]
    with app.state.database.session_factory.begin() as db:
        source = XSource(username="openai", display_name="OpenAI", x_user_id="44196397", status=XSourceStatus.active)
        team = Workspace(name="第二空间")
        db.add_all([source, team])
        db.flush()
        db.add(WorkspaceMember(workspace_id=team.id, user_id=user, role=WorkspaceRole.owner))
        for space in (personal, team.id):
            db.add(WorkspaceXSource(workspace_id=space, x_source_id=source.id, created_by_user_id=user))
        targets = []
        for i, space in enumerate([personal, personal, team.id, team.id, personal, team.id]):
            channel = TelegramChannel(workspace_id=space, telegram_chat_id=-10069110 - i,
                                      title=f"线路{i}", status=ChannelStatus.active, bot_can_post=True)
            db.add(channel)
            db.flush()
            targets.append((f"/api/v1/workspaces/{space}/subscriptions",
                            {"channel_id": channel.id, "x_source_id": source.id}))
        return user, source.id, targets


def bind(client, target, status=201):
    path, payload = target
    response = client.post(path, json=payload)
    assert response.status_code == status, response.text
    if status == 201:
        return path + "/" + response.json()["id"]
    return response.json()["detail"]


def test_multiple_deletions_and_replacements_keep_independent_clocks(app, client, routes, monkeypatch):
    user, _, targets = routes
    start = utc_now()
    elapsed = 0
    monkeypatch.setattr(route_limits, "utc_now", lambda: start + timedelta(seconds=elapsed))
    with app.state.database.session_factory.begin() as db:
        db.add(ForwardCooldown(subject="user:" + user, reserved_by="trial:fixture",
                              next_allowed_at=start + timedelta(hours=1)))
    a, b, c = [bind(client, target) for target in targets[:3]]
    assert client.patch(a, json={"status": "paused"}).status_code == 200
    assert "3 条线路" in bind(client, targets[3], 409)
    assert client.delete(a).status_code == 204
    assert client.delete(a).status_code == 404
    assert client.delete(b).status_code == 204
    # A duplicate insert rolls back its reservation.
    assert "已存在" in bind(client, targets[2], 409)
    bind(client, targets[3])
    assert "300 秒" in bind(client, targets[4], 409)
    elapsed = 299.999
    assert client.delete(c).status_code == 204
    assert "等 1 秒" in bind(client, targets[4], 409)
    elapsed = 300
    bind(client, targets[4])
    assert "300 秒" in bind(client, targets[5], 409)
    elapsed = 600
    bind(client, targets[5])
    with app.state.database.session_factory() as db:
        sent = db.get(ForwardCooldown, "user:" + user)
        assert sent.reserved_by == "trial:fixture"
        assert normalized_utc(sent.next_allowed_at) == start + timedelta(hours=1)
        assert db.get(ForwardCooldown, "routes:" + user) is not None
    assert confirm(client, client.post("/api/v1/privacy/prepare").json()["token"]).status_code == 204
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardCooldown)) is None


def test_unused_slots_do_not_inherit_replacement_delay(client, routes):
    _, _, targets = routes
    first = bind(client, targets[0])
    assert client.delete(first).status_code == 204
    for target in targets[1:4]:
        bind(client, target)
    assert "3 条线路" in bind(client, targets[4], 409)


def test_two_simultaneous_creates_cannot_take_the_last_slot_twice(client, routes):
    _, _, targets = routes
    for target in targets[:2]:
        bind(client, target)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(client.post, path, json=payload) for path, payload in targets[2:4]]
        assert sorted(f.result().status_code for f in attempts) == [201, 409]


def test_teammate_deletion_tracks_original_creator_and_preserves_separate_quota(app, client, settings, routes):
    creator, _, targets = routes
    for target in targets[:2]:
        bind(client, target)
    third = bind(client, targets[2])
    teammate = login(client, settings, 69111)["user"]["id"]
    with app.state.database.session_factory.begin() as db:
        workspace = db.get(Subscription, third.rsplit("/", 1)[-1]).workspace_id
        db.add(WorkspaceMember(workspace_id=workspace, user_id=teammate, role=WorkspaceRole.admin))
    bind(client, targets[3])
    assert client.delete(third).status_code == 204
    with app.state.database.session_factory() as db:
        assert db.get(ForwardCooldown, "routes:" + creator).reserved_by == "3"
        assert db.get(ForwardCooldown, "routes:" + teammate) is None
    login(client, settings, 69110)
    bind(client, targets[2])
    assert "3 条线路" in bind(client, targets[4], 409)


@pytest.mark.parametrize("grant", ["native", "expired", "revoked"])
def test_admin_overage_and_loss_of_authority_preserve_backlog(app, client, routes, grant):
    user, source, targets = routes
    now = utc_now()
    with app.state.database.session_factory.begin() as db:
        if grant == "native":
            db.get(TelegramUser, user).is_platform_admin = True
        else:
            db.add(ForwardKey(token_hash=uuid4().hex, client_request_id=str(uuid4()),
                              redeemed_by_user_id=user, redeemed_at=now - timedelta(days=1),
                              expires_at=now + timedelta(days=1)))
    urls = [bind(client, target) for target in targets]
    for url, target in zip(urls[-2:], targets[-2:]):
        assert client.delete(url).status_code == 204
        bind(client, target)
    with app.state.database.session_factory() as db:
        before = PostIngestor().persist(db, envelope(source, post_id="901"))
        assert len(before.delivery_task_ids) == 6
        if grant == "native":
            db.get(TelegramUser, user).is_platform_admin = False
        elif grant == "expired":
            db.scalar(select(ForwardKey)).expires_at = now - timedelta(seconds=1)
        else:
            db.scalar(select(ForwardKey)).revoked_at = now
        db.commit()
        after = PostIngestor().persist(db, envelope(source, post_id="902"))
        assert after.filtered == 3
        assert set(db.scalars(select(DeliveryTask.channel_id).where(DeliveryTask.post_id == after.post_id))) == {
            payload["channel_id"] for _, payload in targets[:3]}
        assert set(db.scalars(select(DeliveryTask.id).where(
            DeliveryTask.status == DeliveryTaskStatus.queued, DeliveryTask.post_id == before.post_id
        ))) == set(before.delivery_task_ids)
    assert client.get(urls[3]).json()["route_limited"]
    assert [item["route_limited"] for item in client.get(targets[2][0]).json()] == [False, True, True]
    assert client.patch(urls[0], json={"status": "paused"}).status_code == 200
    assert client.get(urls[3]).json()["route_limited"]
    assert client.delete(urls[0]).status_code == 204
    assert not client.get(urls[3]).json()["route_limited"]


def test_legacy_personal_rules_and_batch_ranking(app, client, routes):
    _, _, targets = routes
    first = bind(client, targets[0])
    with app.state.database.session_factory.begin() as db:
        db.get(Subscription, first.rsplit("/", 1)[-1]).created_by_user_id = None
    for target in targets[1:3]:
        bind(client, target)
    assert "3 条线路" in bind(client, targets[3], 409)
    with app.state.database.session_factory() as db:
        ids = list(db.scalars(select(Subscription.id)))
        queries = []
        event.listen(db.connection(), "before_cursor_execute", lambda *_: queries.append(1))
        assert not route_limits.limited_ids(db, ids)
        assert len(queries) == 1

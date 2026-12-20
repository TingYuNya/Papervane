from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.app.db import (
    AuditLog,
    ChannelStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    WorkspaceMember,
    WorkspaceRole,
    WorkspaceXSource,
    XSource,
    XSourceStatus,
)
from apps.api.tests.helpers import build_init_data
from apps.api.app.auth.service import ensure_personal_workspace
from apps.api.app.db import TelegramUser


def login(client, settings, telegram_id: int, name: str = "资源用户") -> dict:
    with client.app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == telegram_id))
        if user is None:
            user = TelegramUser(telegram_id=telegram_id, first_name=name)
            db.add(user)
            db.flush()
            ensure_personal_workspace(db, user)
            db.commit()
    response = client.post(
        "/api/v1/auth/telegram/mini-app",
        json={"init_data": build_init_data(settings.telegram_bot_token or "", telegram_id=telegram_id, first_name=name)},
    )
    assert response.status_code == 200
    return response.json()


def create_channel(client: TestClient, workspace_id: str, chat_id: int = -10010001) -> dict:
    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/channels",
        json={
            "telegram_chat_id": chat_id,
            "title": "测试频道",
            "username": "@relay_test_channel",
            "timezone": "Asia/Shanghai",
        },
    )
    assert response.status_code == 201
    return response.json()


def create_source(client: TestClient, workspace_id: str, username: str = "OpenAI") -> dict:
    # Seed legacy pending resources so downstream tests still exercise their original states.
    from apps.api.app.api.resources import source_response
    username = username.lower().removeprefix("@")
    with client.app.state.database.session_factory() as db:
        source = db.scalar(select(XSource).where(XSource.username == username))
        if source is None:
            source = XSource(username=username, display_name="OpenAI", status=XSourceStatus.pending_verification)
            db.add(source)
            db.flush()
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id,
                                                        WorkspaceMember.role == WorkspaceRole.owner))
        link = WorkspaceXSource(workspace_id=workspace_id, x_source_id=source.id, created_by_user_id=member.user_id)
        db.add(link)
        db.commit()
        return source_response(link, source).model_dump(mode="json")


def create_rule(client: TestClient, workspace_id: str, channel_id: str, source_id: str) -> dict:
    # Existing paused-rule fixtures are retained to test pause/resume and old installations.
    from apps.api.app.api.resources import subscription_response
    with client.app.state.database.session_factory() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id,
                                                        WorkspaceMember.role == WorkspaceRole.owner))
        rule = Subscription(workspace_id=workspace_id, channel_id=channel_id, x_source_id=source_id,
                            created_by_user_id=member.user_id, status=SubscriptionStatus.paused)
        db.add(rule)
        db.commit()
        return subscription_response(rule, db.get(TelegramChannel, channel_id), db.get(XSource, source_id)).model_dump(mode="json")


def test_channel_crud_stays_pending_until_external_verification(client, app, settings) -> None:
    workspace_id = login(client, settings, 21001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id)

    assert channel["status"] == "pending_verification"
    assert channel["bot_can_post"] is False
    assert client.get(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}").status_code == 200

    updated = client.patch(
        f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}",
        json={"title": "更新后的频道", "timezone": "UTC"},
    )
    assert updated.status_code == 403
    assert "管理员身份" in updated.json()["detail"]

    deleted = client.delete(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}").status_code == 404

    with app.state.database.session_factory() as db:
        actions = set(db.scalars(select(AuditLog.action)))
        assert {"channel.create_pending_verification", "channel.delete"} <= actions


def test_pending_channel_claim_does_not_block_another_workspace(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as first, TestClient(
        app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}
    ) as second:
        first_workspace = login(first, settings, 22001, "甲")["current_workspace"]["id"]
        second_workspace = login(second, settings, 22002, "乙")["current_workspace"]["id"]
        first_channel = create_channel(first, first_workspace, -10022000)
        second_channel = create_channel(second, second_workspace, -10022000)
        assert first_channel["id"] != second_channel["id"]
        duplicate_in_same_workspace = first.post(
            f"/api/v1/workspaces/{first_workspace}/channels",
            json={"telegram_chat_id": -10022000, "title": "重复频道"},
        )
        assert duplicate_in_same_workspace.status_code == 409

        with app.state.database.session_factory() as db:
            first_record = db.get(TelegramChannel, first_channel["id"])
            second_record = db.get(TelegramChannel, second_channel["id"])
            assert first_record is not None and second_record is not None
            first_record.bot_can_post = True
            first_record.status = ChannelStatus.active
            db.commit()
            second_record.bot_can_post = True
            second_record.status = ChannelStatus.active
            from sqlalchemy.exc import IntegrityError

            try:
                db.commit()
            except IntegrityError:
                db.rollback()
            else:
                raise AssertionError("同一 Telegram Chat ID 不应同时属于两个 active 工作空间")


def test_x_source_is_shared_globally_but_scoped_by_workspace(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as first, TestClient(
        app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}
    ) as second:
        first_workspace = login(first, settings, 23001, "甲")["current_workspace"]["id"]
        second_workspace = login(second, settings, 23002, "乙")["current_workspace"]["id"]
        first_source = create_source(first, first_workspace, "OpenAI")
        second_source = create_source(second, second_workspace, "openai")

        assert first_source["id"] == second_source["id"]
        assert first_source["source_status"] == "pending_verification"
        assert first.get(f"/api/v1/workspaces/{second_workspace}/x-sources").status_code == 404

        with app.state.database.session_factory() as db:
            assert db.scalar(select(func.count()).select_from(XSource)) == 1
            assert db.scalar(select(func.count()).select_from(WorkspaceXSource)) == 2


def test_legacy_paused_subscription_cannot_activate_before_verification(client, app, settings) -> None:
    workspace_id = login(client, settings, 24001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10024001)
    source = create_source(client, workspace_id, "telegram")
    rule = create_rule(client, workspace_id, channel["id"], source["id"])

    assert rule["status"] == "paused"
    blocked = client.patch(
        f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}", json={"status": "active"}
    )
    assert blocked.status_code == 409
    assert "频道发布权限尚未验证" in blocked.json()["detail"]

    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_source = db.get(XSource, source["id"])
        assert db_channel is not None and db_source is not None
        db_channel.bot_can_post = True
        db_channel.status = ChannelStatus.active
        db_source.x_user_id = "783214"
        db_source.status = XSourceStatus.active
        db.commit()

    activated = client.patch(
        f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}", json={"status": "active"}
    )
    assert activated.status_code == 200
    assert activated.json()["status"] == "active"

    cannot_delete_channel = client.delete(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}")
    assert cannot_delete_channel.status_code == 409
    assert client.delete(f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}").status_code == 204
    assert client.delete(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}").status_code == 403
    from apps.api.app.db import ChannelAuthorization
    with app.state.database.session_factory.begin() as db:
        owner = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 24001))
        db.add(ChannelAuthorization(channel_id=channel["id"], telegram_user_id=owner.id, telegram_role="creator"))
    assert client.delete(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}").status_code == 204


def test_duplicate_subscription_returns_conflict(client, settings) -> None:
    workspace_id = login(client, settings, 25001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10025001)
    source = create_source(client, workspace_id, "github")
    create_rule(client, workspace_id, channel["id"], source["id"])
    duplicate = client.post(
        f"/api/v1/workspaces/{workspace_id}/subscriptions",
        json={"channel_id": channel["id"], "x_source_id": source["id"]},
    )
    assert duplicate.status_code == 409


def test_cross_workspace_resource_ids_are_not_visible(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as first, TestClient(
        app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}
    ) as second:
        first_workspace = login(first, settings, 26001, "甲")["current_workspace"]["id"]
        second_workspace = login(second, settings, 26002, "乙")["current_workspace"]["id"]
        channel = create_channel(first, first_workspace, -10026001)
        source = create_source(first, first_workspace, "vercel")
        rule = create_rule(first, first_workspace, channel["id"], source["id"])

        for resource, resource_id in [("channels", channel["id"]), ("x-sources", source["id"]), ("subscriptions", rule["id"])]:
            assert second.get(f"/api/v1/workspaces/{second_workspace}/{resource}/{resource_id}").status_code == 404
            assert second.delete(f"/api/v1/workspaces/{second_workspace}/{resource}/{resource_id}").status_code == 404


def test_role_permissions_are_enforced_on_server(app, settings) -> None:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as owner, TestClient(
        app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}
    ) as operator:
        owner_session = login(owner, settings, 27001, "所有者")
        operator_session = login(operator, settings, 27002, "操作员")
        workspace_id = owner_session["current_workspace"]["id"]
        operator_user_id = operator_session["user"]["id"]
        with app.state.database.session_factory() as db:
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=operator_user_id, role=WorkspaceRole.operator))
            db.commit()

        channel = create_channel(owner, workspace_id, -10027001)
        source = create_source(owner, workspace_id, "cloudflare")
        rule = create_rule(owner, workspace_id, channel["id"], source["id"])

        assert operator.get(f"/api/v1/workspaces/{workspace_id}/channels").status_code == 200
        assert operator.post(
            f"/api/v1/workspaces/{workspace_id}/channels", json={"telegram_chat_id": -10027002, "title": "禁止创建"}
        ).status_code == 403
        assert operator.patch(
            f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}", json={"include_replies": True}
        ).status_code == 403
        paused = operator.patch(
            f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}", json={"status": "paused"}
        )
        assert paused.status_code == 200
        assert paused.json()["status"] == SubscriptionStatus.paused.value


def test_resource_writes_require_allowed_origin(client, settings) -> None:
    workspace_id = login(client, settings, 28001)["current_workspace"]["id"]
    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/channels",
        headers={"Origin": "https://evil.example"},
        json={"telegram_chat_id": -10028001, "title": "恶意来源"},
    )
    assert response.status_code == 403


def test_rule_requires_at_least_one_post_type_and_empty_patch_is_rejected(client, settings) -> None:
    workspace_id = login(client, settings, 29001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10029001)
    source = create_source(client, workspace_id, "anthropicai")
    invalid_create = client.post(
        f"/api/v1/workspaces/{workspace_id}/subscriptions",
        json={
            "channel_id": channel["id"],
            "x_source_id": source["id"],
            "include_originals": False,
            "include_quotes": False,
            "include_replies": False,
            "include_reposts": False,
        },
    )
    assert invalid_create.status_code == 422

    rule = create_rule(client, workspace_id, channel["id"], source["id"])
    invalid_update = client.patch(
        f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}",
        json={"include_originals": False, "include_quotes": False},
    )
    assert invalid_update.status_code == 422
    assert client.patch(f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}", json={}).status_code == 422
    assert client.patch(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}", json={}).status_code == 422


def test_disabling_workspace_source_pauses_active_rules(client, app, settings) -> None:
    workspace_id = login(client, settings, 30001)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10030001)
    source = create_source(client, workspace_id, "mozilla")
    rule = create_rule(client, workspace_id, channel["id"], source["id"])
    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_source = db.get(XSource, source["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_channel is not None and db_source is not None and db_rule is not None
        db_channel.bot_can_post = True
        db_channel.status = ChannelStatus.active
        db_source.x_user_id = "1319287761048723456"
        db_source.status = XSourceStatus.active
        db_rule.status = SubscriptionStatus.active
        db.commit()

    disabled = client.patch(
        f"/api/v1/workspaces/{workspace_id}/x-sources/{source['id']}", json={"enabled": False}
    )
    assert disabled.status_code == 200
    assert disabled.json()["workspace_status"] == "disabled"
    rules = client.get(f"/api/v1/workspaces/{workspace_id}/subscriptions").json()
    assert rules[0]["status"] == "paused"

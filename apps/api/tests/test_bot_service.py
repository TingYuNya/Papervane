from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from sqlalchemy import select

from apps.api.app.db import (
    AuditLog,
    BotPollState,
    ChannelAuthorization,
    ChannelBindingRequest,
    ChannelStatus,
    ChannelVerificationStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XSource,
    XSourceStatus,
)
from apps.api.app.db.models import utc_now
from apps.bot.service import BotService, channel_admin_rights


class FakeTelegramApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[dict[str, Any]] = []
        self.chat = {"id": -10050001, "type": "channel", "title": "测试频道", "username": "relay_test"}
        self.actor_member = {"status": "creator"}
        self.bot_member = {"status": "administrator", "can_post_messages": True}
        self.administrators = [{"status": "creator", "user": {"id": 501}}]

    def call(self, method: str, **params: Any) -> Any:
        self.calls.append((method, params))
        if method == "getMe":
            return {"id": 999001, "is_bot": True, "username": "relay_test_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "getUpdates":
            offset = int(params.get("offset", 0))
            return [update for update in self.updates if int(update["update_id"]) >= offset]
        if method == "getChat":
            return dict(self.chat)
        if method == "getChatMember":
            member = self.bot_member if int(params["user_id"]) == 999001 else self.actor_member
            return {"user": {"id": params["user_id"]}, **member}
        if method == "getChatAdministrators":
            return self.administrators
        if method == "answerCallbackQuery":
            return True
        if method == "sendMessage":
            return {"message_id": len(self.calls), "chat": {"id": params["chat_id"]}}
        raise AssertionError(f"Unexpected Telegram method: {method}")


def private_message(text: str, *, user_id: int = 501, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id, "is_bot": False, "first_name": "测试用户", "username": f"user{user_id}"},
            "chat": {"id": user_id, "type": "private"},
            "text": text,
        },
    }


def build_service(app, settings, api: FakeTelegramApi, *, request_id: int = 7001) -> BotService:
    service = BotService(settings, app.state.database, api, request_id_factory=lambda: request_id)
    service.bot_user_id = 999001
    service.bot_username = "relay_test_bot"
    return service


def seed_workspace_owner(app, telegram_id=501):
    from apps.api.app.auth.service import ensure_personal_workspace

    with app.state.database.session_factory() as db:
        user = TelegramUser(telegram_id=telegram_id, first_name="已获授权用户")
        db.add(user)
        db.flush()
        workspace = ensure_personal_workspace(db, user)
        db.commit()
        return user.id, workspace.id


def test_start_returns_existing_workspace_summary(app, settings) -> None:
    seed_workspace_owner(app, 501)
    api = FakeTelegramApi()
    service = build_service(app, settings, api)

    service.process_update(private_message("/start"))

    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 501))
        assert user is not None
        assert user.memberships[0].role.value == "owner"
    method, payload = api.calls[-1]
    assert method == "sendMessage"
    assert "先绑定" in payload["text"]
    assert payload["reply_markup"]["inline_keyboard"][0][0]["text"] == "绑定频道"


@pytest.mark.parametrize("workspace_rule", [False, True])
def test_status_reports_active_real_x_collection(app, settings, workspace_rule) -> None:
    seed_workspace_owner(app, 507)
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message("/start", user_id=507))
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 507))
        assert user is not None
        workspace = user.memberships[0].workspace
        channel = TelegramChannel(
            workspace_id=workspace.id,
            telegram_chat_id=-10050007,
            title="采集状态频道",
            status=ChannelStatus.active,
            bot_can_post=True,
        )
        source = XSource(
            x_user_id="50701",
            username="collector_status",
            display_name="Collector Status",
            status=XSourceStatus.active,
            stream_rule_id=None if workspace_rule else "rule-507",
        )
        db.add_all([channel, source])
        db.flush()
        db.add_all([
            WorkspaceXSource(
                workspace_id=workspace.id,
                x_source_id=source.id,
                created_by_user_id=user.id,
                status=WorkspaceSourceStatus.enabled,
                stream_rule_id="workspace-rule-507" if workspace_rule else None,
            ),
            Subscription(
                workspace_id=workspace.id,
                created_by_user_id=user.id,
                channel_id=channel.id,
                x_source_id=source.id,
                status=SubscriptionStatus.active,
            ),
        ])
        db.commit()

    service.process_update(private_message("/status", user_id=507, update_id=2))

    method, payload = api.calls[-1]
    assert method == "sendMessage"
    assert "已关联采集规则的启用转发规则：1 条" in payload["text"]


def test_connect_creates_expiring_request_chat_challenge(app, settings) -> None:
    seed_workspace_owner(app, 501)
    api = FakeTelegramApi()
    service = build_service(app, settings, api, request_id=7123)

    service.process_update(private_message("/connect"))

    with app.state.database.session_factory() as db:
        request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == 7123))
        assert request is not None and request.completed_at is None
        assert request.expires_at > request.created_at
        assert db.scalar(select(AuditLog).where(AuditLog.action == "channel.binding_requested")) is not None
    method, payload = api.calls[-1]
    request_chat = payload["reply_markup"]["keyboard"][0][0]["request_chat"]
    assert method == "sendMessage"
    assert request_chat["request_id"] == 7123
    assert request_chat["chat_is_channel"] is True
    assert request_chat["bot_administrator_rights"]["can_post_messages"] is True
    assert request_chat["user_administrator_rights"]["can_promote_members"] is False


def test_chat_shared_reverifies_permissions_and_binds_active_channel(app, settings) -> None:
    seed_workspace_owner(app, 502)
    api = FakeTelegramApi()
    service = build_service(app, settings, api, request_id=7222)
    service.process_update(private_message("/connect", user_id=502))

    service.process_update(
        {
            "update_id": 2,
            "message": {
                "message_id": 2,
                "from": {"id": 502, "is_bot": False, "first_name": "绑定用户", "username": "binder"},
                "chat": {"id": 502, "type": "private"},
                "chat_shared": {"request_id": 7222, "chat_id": -10050001, "title": "客户端标题"},
            },
        }
    )

    with app.state.database.session_factory() as db:
        channel = db.scalar(select(TelegramChannel))
        authorization = db.scalar(select(ChannelAuthorization))
        request = db.scalar(select(ChannelBindingRequest))
        assert channel is not None
        assert channel.title == "测试频道"
        assert channel.username == "relay_test"
        assert channel.status == ChannelStatus.active
        assert channel.bot_can_post is True
        assert channel.last_permission_checked_at is not None
        assert authorization is not None
        assert authorization.telegram_role == "creator"
        assert authorization.verification_status == ChannelVerificationStatus.verified
        assert request is not None and request.completed_at is not None
        assert db.scalar(select(AuditLog).where(AuditLog.action == "channel.telegram_bound")) is not None
    assert "已连接" in api.calls[-1][1]["text"]
    assert api.calls[-1][1]["reply_markup"]["is_persistent"] is True


def test_chat_shared_rejects_missing_bot_post_permission(app, settings) -> None:
    seed_workspace_owner(app, 503)
    api = FakeTelegramApi()
    api.bot_member = {"status": "administrator", "can_post_messages": False}
    service = build_service(app, settings, api, request_id=7333)
    service.process_update(private_message("/connect", user_id=503))

    service.process_update(
        {
            "update_id": 2,
            "message": {
                "message_id": 2,
                "from": {"id": 503, "is_bot": False, "first_name": "无权限用户"},
                "chat": {"id": 503, "type": "private"},
                "chat_shared": {"request_id": 7333, "chat_id": -10050001},
            },
        }
    )

    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramChannel)) is None
        request = db.scalar(select(ChannelBindingRequest))
        assert request is not None and request.completed_at is None
    assert "发布消息权限" in api.calls[-1][1]["text"]


def test_expired_binding_request_is_rejected_without_telegram_lookup(app, settings) -> None:
    seed_workspace_owner(app, 504)
    api = FakeTelegramApi()
    service = build_service(app, settings, api, request_id=7444)
    service.process_update(private_message("/connect", user_id=504))
    with app.state.database.session_factory() as db:
        request = db.scalar(select(ChannelBindingRequest))
        assert request is not None
        request.expires_at = utc_now() - timedelta(seconds=1)
        db.commit()
    api.calls.clear()

    service.process_update(
        {
            "update_id": 2,
            "message": {
                "message_id": 2,
                "from": {"id": 504, "is_bot": False, "first_name": "过期用户"},
                "chat": {"id": 504, "type": "private"},
                "chat_shared": {"request_id": 7444, "chat_id": -10050001},
            },
        }
    )

    assert [method for method, _ in api.calls] == ["sendMessage"]
    assert "已失效" in api.calls[-1][1]["text"]


def test_admin_without_personal_workspace_can_bind_to_joined_workspace(app, settings) -> None:
    seed_workspace_owner(app, 601)
    shared_settings = settings.model_copy(update={"telegram_shared_workspace_owner_id": 601})
    api = FakeTelegramApi()
    service = build_service(app, shared_settings, api, request_id=7555)

    service.process_update(private_message("/start", user_id=601))
    service.process_update(private_message("/start", user_id=602, update_id=2))
    with app.state.database.session_factory() as db:
        owner = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 601))
        requester = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 602))
        assert owner is not None and requester is not None
        db.add(WorkspaceMember(workspace_id=owner.memberships[0].workspace_id, user_id=requester.id, role=WorkspaceRole.admin))
        db.commit()
    service.process_update(private_message("/connect", user_id=602, update_id=3))

    with app.state.database.session_factory() as db:
        owner = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 601))
        requester = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 602))
        request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == 7555))
        assert owner is not None and requester is not None and request is not None
        assert request.workspace_id == owner.memberships[0].workspace_id
        assert len(requester.memberships) == 1
        assert requester.memberships[0].role == WorkspaceRole.admin

    shared_update = private_message("", user_id=602, update_id=4)
    shared_update["message"].pop("text")
    shared_update["message"]["chat_shared"] = {"request_id": 7555, "chat_id": -10050001}
    service.process_update(shared_update)
    service.process_update(private_message("/status", user_id=602, update_id=5))

    with app.state.database.session_factory() as db:
        owner = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 601))
        requester = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 602))
        channel = db.scalar(select(TelegramChannel).where(TelegramChannel.telegram_chat_id == -10050001))
        authorization = db.scalar(select(ChannelAuthorization).where(ChannelAuthorization.channel_id == channel.id))
        assert owner is not None and requester is not None and channel is not None and authorization is not None
        assert channel.workspace_id == owner.memberships[0].workspace_id
        assert authorization.telegram_user_id == requester.id
    assert "频道：1 个（正常 1 个）" in api.calls[-1][1]["text"]


def test_legacy_shared_owner_setting_does_not_admit_uninvited_user(app, settings) -> None:
    shared_settings = settings.model_copy(update={"telegram_shared_workspace_owner_id": 611})
    api = FakeTelegramApi()
    service = build_service(app, shared_settings, api, request_id=7666)

    service.process_update(private_message("/connect", user_id=612))

    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest)) is None
    assert "请向管理员获取邀请码" in api.calls[-1][1]["text"]


@pytest.mark.parametrize("managed", [False, True])
def test_permission_loss_pauses_active_rules_and_restore_does_not_resume(app, settings, managed) -> None:
    seed_workspace_owner(app, 505)
    api = FakeTelegramApi()
    api.administrators = [{"status": "creator", "user": {"id": 505}}]
    service = build_service(app, settings, api)
    if managed:
        service.settings = settings.model_copy(update={"channel_alerts_enabled": True, "operational_alerts_enabled": True, "telegram_web_app_url": "https://panel.example"})
    service.process_update(private_message("/start", user_id=505))
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 505))
        assert user is not None
        workspace = user.memberships[0].workspace
        channel = TelegramChannel(
            workspace_id=workspace.id,
            telegram_chat_id=-10050001,
            title="权限频道",
            status=ChannelStatus.active,
            bot_can_post=True,
        )
        source = XSource(x_user_id="12345", username="source", display_name="Source", status=XSourceStatus.active)
        db.add_all([channel, source])
        db.flush()
        db.add_all(
            [
                ChannelAuthorization(
                    channel_id=channel.id,
                    telegram_user_id=user.id,
                    telegram_role="creator",
                    verification_status=ChannelVerificationStatus.verified,
                ),
                WorkspaceXSource(
                    workspace_id=workspace.id,
                    x_source_id=source.id,
                    created_by_user_id=user.id,
                    status=WorkspaceSourceStatus.enabled,
                ),
                Subscription(
                    workspace_id=workspace.id,
                    created_by_user_id=user.id,
                    channel_id=channel.id,
                    x_source_id=source.id,
                    status=SubscriptionStatus.active,
                ),
            ]
        )
        db.commit()

    api.calls.clear()
    api.bot_member = {"status": "member"}
    service.check_all_channel_permissions()
    assert len([call for call in api.calls if call[0] == "sendMessage"]) == (0 if managed else 1)
    with app.state.database.session_factory() as db:
        channel = db.scalar(select(TelegramChannel))
        rule = db.scalar(select(Subscription))
        authorization = db.scalar(select(ChannelAuthorization))
        assert channel is not None and channel.status == ChannelStatus.permission_lost
        assert channel.bot_can_post is False and channel.permission_lost_at is not None
        assert rule is not None and rule.status == SubscriptionStatus.paused
        assert authorization is not None
        assert authorization.verification_status == ChannelVerificationStatus.permission_lost
        assert db.scalar(select(AuditLog).where(AuditLog.action == "channel.permission_lost")) is not None

    api.bot_member = {"status": "administrator", "can_post_messages": True}
    service.check_all_channel_permissions()
    with app.state.database.session_factory() as db:
        channel = db.scalar(select(TelegramChannel))
        rule = db.scalar(select(Subscription))
        assert channel is not None and channel.status == ChannelStatus.active
        assert channel.permission_lost_at is None
        assert rule is not None and rule.status == SubscriptionStatus.paused
        assert db.scalar(select(AuditLog).where(AuditLog.action == "channel.permission_restored")) is not None


def test_poll_offset_is_persisted_and_prevents_reprocessing(app, settings) -> None:
    api = FakeTelegramApi()
    api.updates = [private_message("/help", user_id=506, update_id=900)]
    service = BotService(settings, app.state.database, api)
    service.initialize()

    assert service.poll_once() == 1
    assert service.poll_once() == 0

    offsets = [params["offset"] for method, params in api.calls if method == "getUpdates"]
    assert offsets == [0, 901]
    with app.state.database.session_factory() as db:
        state = db.get(BotPollState, "telegram-bot")
        assert state is not None and state.next_update_id == 901
    help_messages = [params for method, params in api.calls if method == "sendMessage" and "Papervane · 使用帮助" in params["text"]]
    assert len(help_messages) == 1


def test_minimal_channel_admin_rights_only_require_posting() -> None:
    rights = channel_admin_rights(can_post_messages=True)
    assert rights["can_post_messages"] is True
    assert rights["can_promote_members"] is False
    assert rights["can_change_info"] is False
    assert rights["can_invite_users"] is False
    assert rights["can_manage_direct_messages"] is False
    assert rights["can_send_welcome_messages"] is False


@pytest.mark.parametrize("text, expected", [
    ("连接频道", "请选择要连接的频道"),
    ("查看状态", "当前工作空间："),
    ("待处理问题", "当前没有需要处理的频道权限问题"),
    ("使用帮助", "三步上手"),
    ("返回首页", "Papervane · 自动转发"),
    ("/start@relay_test_bot welcome", "Papervane · 自动转发"),
])
def test_chinese_shortcuts_and_existing_commands(app, settings, text, expected) -> None:
    seed_workspace_owner(app, 501)
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message(text))
    assert expected in api.calls[-1][1]["text"]


@pytest.mark.parametrize("text", ["请连接频道", "查看状态 123", "删除我的数据", "hello"])
def test_shortcuts_do_not_handle_unrelated_text(app, settings, text) -> None:
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message(text))
    assert api.calls == []
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramUser)) is None


@pytest.mark.parametrize("command", ["/start", "/help", "/status", "/problems"])
def test_navigation_stays_inside_the_bot(app, settings, command) -> None:
    seed_workspace_owner(app, 501)
    settings.telegram_web_app_url = "https://relay.example.test"
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message(command))
    markup = api.calls[-1][1]["reply_markup"]
    if command == "/start":
        assert all("callback_data" in button for row in markup["inline_keyboard"] for button in row)
        return
    assert markup["is_persistent"] is True
    assert markup["keyboard"][0] == [{"text": "🏠 主菜单"}, {"text": "X 账号"}, {"text": "频道管理"}]
    assert all("web_app" not in button for row in markup["keyboard"] for button in row)
    assert [button["text"] for row in markup["keyboard"][1:] for button in row] == [
        "工作空间", "运行检查", "更多功能"]


def test_navigation_without_miniapp_url_and_failed_connect_restore_menu(app, settings) -> None:
    seed_workspace_owner(app, 501)
    settings.telegram_web_app_url = None
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message("/connect"))
    assert api.calls[-1][1]["reply_markup"]["keyboard"][-1] == [{"text": "返回首页"}]
    update = private_message("")
    update["message"]["chat_shared"] = {"request_id": 9999, "chat_id": -10050001}
    service.process_update(update)
    markup = api.calls[-1][1]["reply_markup"]
    assert markup["is_persistent"] is True
    assert all("web_app" not in button for row in markup["keyboard"] for button in row)


@pytest.mark.parametrize("command", ["/panel", "打开面板", "/panel@relay_test_bot"])
def test_legacy_panel_shortcut_opens_private_bot(app, settings, command) -> None:
    settings.telegram_web_app_url = "https://relay.example.test"
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message(command))
    keyboard = api.calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert all("callback_data" in btn and "web_app" not in btn for row in keyboard for btn in row)


def test_panel_works_without_url(app, settings) -> None:
    settings.telegram_web_app_url = None
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message("/panel"))
    assert "开通码" in api.calls[-1][1]["text"]
    assert "inline_keyboard" in api.calls[-1][1]["reply_markup"]


@pytest.mark.parametrize("command", ["/start", "/connect"])
def test_uninvited_user_cannot_create_workspace_or_binding(app, settings, command):
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message(command, user_id=680))
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 680))
        assert user is not None
        assert not user.memberships
        assert db.scalar(select(Workspace)) is None
        assert db.scalar(select(ChannelBindingRequest)) is None
    assert "请向管理员获取邀请码" in api.calls[-1][1]["text"]
    assert all(method == "sendMessage" for method, _ in api.calls)


def test_admins_own_workspace_is_first_choice_despite_legacy_shared_setting(app, settings):
    _, first_workspace = seed_workspace_owner(app, 681)
    second_user, second_workspace = seed_workspace_owner(app, 682)
    with app.state.database.session_factory() as db:
        db.add(WorkspaceMember(workspace_id=first_workspace, user_id=second_user, role=WorkspaceRole.admin))
        db.commit()
    shared_settings = settings.model_copy(update={"telegram_shared_workspace_owner_id": 681})
    first = build_service(app, shared_settings, FakeTelegramApi(), request_id=8101)
    second = build_service(app, shared_settings, FakeTelegramApi(), request_id=8102)
    first.process_update(private_message("/connect", user_id=681))
    second.process_update(private_message("/connect", user_id=682))
    choices = second.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
    actions = second.console.views[682].choices
    assert actions[choices[0][0]["callback_data"]].data["target"] == second_workspace
    assert actions[choices[1][0]["callback_data"]].data["target"] == first_workspace
    assert first_workspace not in str(choices) and second_workspace not in str(choices)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == 8102)) is None
    second.process_update(private_message(f"/connect {second_workspace}", user_id=682))
    with app.state.database.session_factory() as db:
        rows = dict(db.execute(select(ChannelBindingRequest.request_id, ChannelBindingRequest.workspace_id)).all())
        assert rows == {8101: first_workspace, 8102: second_workspace}
        assert len(list(db.scalars(select(Workspace)))) == 2


@pytest.mark.parametrize("role", [WorkspaceRole.viewer, WorkspaceRole.operator])
def test_non_manager_cannot_connect_channel(app, settings, role):
    _, workspace_id = seed_workspace_owner(app, 683)
    with app.state.database.session_factory() as db:
        user = TelegramUser(telegram_id=684, first_name="普通成员")
        db.add(user)
        db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user.id, role=role))
        db.commit()
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    service.process_update(private_message("/connect", user_id=684))
    assert "只有工作空间管理员" in api.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest)) is None
        assert db.scalar(select(TelegramChannel)) is None


def test_platform_owner_can_complete_binding_in_another_workspace(app, settings):
    owner_id, _ = seed_workspace_owner(app, 685)
    _, other_workspace = seed_workspace_owner(app, 686)
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, owner_id).is_platform_admin = True
        db.add(ChannelBindingRequest(request_id=8201, workspace_id=other_workspace,
                                    requested_by_user_id=owner_id,
                                    expires_at=utc_now() + timedelta(minutes=5)))
        db.commit()
    api = FakeTelegramApi()
    service = build_service(app, settings, api)
    update = private_message("", user_id=685)
    update["message"].pop("text")
    update["message"]["chat_shared"] = {"request_id": 8201, "chat_id": -10050001}
    service.process_update(update)
    with app.state.database.session_factory() as db:
        channel = db.scalar(select(TelegramChannel))
        assert channel is not None and channel.workspace_id == other_workspace
        assert db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == other_workspace,
                                                      WorkspaceMember.user_id == owner_id)) is None
        request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == 8201))
        assert request.completed_at is not None
    assert "已连接" in api.calls[-1][1]["text"]

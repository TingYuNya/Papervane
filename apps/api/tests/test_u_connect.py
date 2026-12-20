from itertools import count

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    BotPollState, ChannelAuthorization, ChannelBindingRequest, ChannelStatus, ChannelVerificationStatus,
    TelegramChannel, TelegramUser, Workspace, WorkspaceMember, WorkspaceRole,
)
from apps.api.tests.test_bot_service import FakeTelegramApi, build_service, private_message, seed_workspace_owner
from apps.api.tests.test_workspace_resources import login
from apps.bot.service import WORKSPACE_PAGE_SIZE
from apps.bot.telegram_api import TelegramApiError


def choose(data, *, user_id=501, mid=1):
    message = private_message("", user_id=user_id, update_id=mid)["message"]
    return {"callback_query": {"id": "test-choice", "data": data, "from": message["from"],
                               "message": {**message, "from": {"id": 999001, "is_bot": True}}}}


def share(request_id=7001, *, user_id=501):
    update = private_message("", user_id=user_id)
    update["message"]["chat_shared"] = {"request_id": request_id, "chat_id": -10050001}
    return update


def test_multispace_page_and_callback_bind_same_name_to_chosen_space(app, settings):
    user_id, personal = seed_workspace_owner(app)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, user_id).is_platform_admin = True
        db.get(Workspace, personal).name = "相同名称"
        for _ in range(WORKSPACE_PAGE_SIZE):
            space = Workspace(name="相同名称")
            db.add(space)
            db.flush()
        last_id = space.id
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    bot.process_update(private_message("/connect"))
    keyboard = api.calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert personal[:8] in keyboard[0][0]["text"]
    assert keyboard[-1][0]["text"] == "下一页"
    bot.process_update(choose(keyboard[-1][0]["callback_data"]))
    keyboard = api.calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert keyboard[-1][0]["text"] == "上一页"
    assert last_id[:8] in keyboard[0][0]["text"]
    assert last_id not in str(keyboard)
    bot.process_update(choose(keyboard[0][0]["callback_data"], mid=bot.console.views[501].message_id))
    assert last_id[:8] in api.calls[-1][1]["text"]
    bot.process_update(share())
    assert last_id[:8] in api.calls[-1][1]["text"]
    assert "立即启用" in api.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramChannel)).workspace_id == last_id
    bot.process_update(private_message(f"/status {last_id}"))
    assert "频道：1 个" in api.calls[-1][1]["text"]


def test_only_manageable_space_is_used_and_hidden_spaces_stay_hidden(app, settings):
    _, first = seed_workspace_owner(app, 502)
    _, second = seed_workspace_owner(app, 503)
    _, hidden = seed_workspace_owner(app, 504)
    with app.state.database.session_factory.begin() as db:
        actor = TelegramUser(telegram_id=501, first_name="多空间成员")
        db.add(actor)
        db.flush()
        db.add_all([WorkspaceMember(user_id=actor.id, workspace_id=first, role=WorkspaceRole.viewer),
                    WorkspaceMember(user_id=actor.id, workspace_id=second, role=WorkspaceRole.admin)])
        db.get(Workspace, hidden).name = "不可见空间"
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    for command in (f"/connect {first}", f"/start connect_{hidden}", "/start connect_", "/connect bad id",
                    f"/status {hidden}", f"/problems {hidden}"):
        bot.process_update(private_message(command))
        assert "不可见空间" not in api.calls[-1][1]["text"]
    bot.process_update(choose(f"connect:{hidden}"))
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest)) is None
    bot.process_update(private_message("/connect"))
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest)).workspace_id == second


def test_switching_space_invalidates_old_challenge_and_rechecks_role(app, settings):
    user_id, personal = seed_workspace_owner(app)
    _, shared = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        grant = WorkspaceMember(user_id=user_id, workspace_id=shared, role=WorkspaceRole.admin)
        db.add(grant)
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    bot.request_id_factory = count(7001).__next__
    bot.process_update(private_message(f"/connect {personal}"))
    bot.process_update(private_message(f"/start connect_{shared}"))
    bot.process_update(share(7001))
    assert "失效" in api.calls[-1][1]["text"] and not any(name == "getChat" for name, _ in api.calls)
    with app.state.database.session_factory.begin() as db:
        db.get(WorkspaceMember, grant.id).role = WorkspaceRole.viewer
    bot.process_update(share(7002))
    assert "已无" in api.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramChannel)) is None


@pytest.mark.parametrize("wrong", ["user", "chat", "bot", "posting", "sender"])
def test_chat_shared_checks_all_identities_and_publication_rights(app, settings, wrong):
    seed_workspace_owner(app)
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    bot.process_update(private_message("/connect"))
    if wrong == "user":
        api.actor_member["user"] = {"id": 502}
    elif wrong == "chat":
        api.chat["id"] = -10050002
    elif wrong == "bot":
        api.bot_member["user"] = {"id": 502}
    elif wrong == "posting":
        api.actor_member = {"status": "administrator", "can_post_messages": False}
    bot.process_update(share(user_id=502 if wrong == "sender" else 501))
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramChannel)) is None
        assert db.scalar(select(ChannelBindingRequest)).completed_at is None


@pytest.mark.parametrize("delegated", [False, True])
def test_platform_owner_needs_telegram_verification_but_no_redundant_membership(app, client, settings, delegated):
    owner_id, _ = seed_workspace_owner(app)
    other_id, other = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, other_id if delegated else owner_id).is_platform_admin = True
    if delegated:
        from uuid import uuid4
        from apps.forward_keys import create_key, redeem_key
        with app.state.database.session_factory() as db:
            key = create_key(db, other_id, 1, str(uuid4()))
            redeem_key(db, owner_id, key["code"])
    login(client, settings, 501)
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    bot.process_update(private_message(f"/start connect_{other}"))
    bot.process_update(share())
    assert bot.console.views[501].platform
    with app.state.database.session_factory() as db:
        channel_id = db.scalar(select(TelegramChannel.id))
    path = f"/api/v1/workspaces/{other}/channels/{channel_id}"
    assert client.get(path + "/details").json()["can_manage"]
    assert client.patch(path, json={"timezone": "UTC"}).status_code == 200
    api.administrators = [{"status": "creator", "user": {"id": 502}}]
    bot.check_all_channel_permissions()
    assert client.patch(path, json={"timezone": "Asia/Shanghai"}).status_code == 403
    with app.state.database.session_factory() as db:
        auth = db.scalar(select(ChannelAuthorization))
        assert auth.telegram_role == "member" and auth.verification_status == ChannelVerificationStatus.permission_lost
        assert db.get(TelegramChannel, channel_id).status == ChannelStatus.active


@pytest.mark.parametrize("change", ["removed", "downgraded", "muted"])
def test_fallback_permission_notice_excludes_former_or_muted_administrators(app, settings, change):
    seed_workspace_owner(app)
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    bot.process_update(private_message("/connect"))
    bot.process_update(share())
    with app.state.database.session_factory.begin() as db:
        grant = db.scalar(select(WorkspaceMember))
        if change == "removed":
            db.delete(grant)
        elif change == "downgraded":
            grant.role = WorkspaceRole.viewer
        else:
            db.scalar(select(TelegramChannel)).alert_recipient_user_ids = []
    api.calls.clear()
    api.bot_member = {"status": "member"}
    bot.check_all_channel_permissions()
    api.bot_member = {"status": "administrator", "can_post_messages": True}
    bot.check_all_channel_permissions()
    assert not any(name == "sendMessage" for name, _ in api.calls)


def test_private_id_command_never_creates_user_or_responds_in_other_chats(app, settings):
    api = FakeTelegramApi()
    bot = build_service(app, settings, api)
    update = private_message("/id")
    bot.process_update(update)
    assert "501" in api.calls[-1][1]["text"]
    update["message"]["chat"]["id"] = 502
    bot.process_update(update)
    update["message"]["chat"] = {"id": 501, "type": "group"}
    bot.process_update(update)
    assert len(api.calls) == 1
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramUser)) is None


def test_one_failed_reply_does_not_stall_updates_or_log_private_text(app, settings, caplog):
    class BlockedChat(FakeTelegramApi):
        def call(self, method, **params):
            if method == "sendMessage" and params["chat_id"] == 501:
                raise TelegramApiError(method, 403, "private-description")
            return super().call(method, **params)

    api = BlockedChat()
    api.updates = [private_message("/id", update_id=10), private_message("/help", user_id=502, update_id=11)]
    bot = build_service(app, settings, api)
    bot.initialize()
    assert bot.poll_once() == 2 and bot.poll_once() == 0
    assert len([name for name, _ in api.calls if name == "sendMessage"]) == 1
    assert "private-description" not in caplog.text and "code=403" in caplog.text
    with app.state.database.session_factory() as db:
        assert db.get(BotPollState, "telegram-bot").next_update_id == 12


@pytest.mark.parametrize("provider", ["x_api", "fxtwitter", "rss", "auto"])
def test_help_explains_real_provider_requirements_and_activation(app, settings, provider):
    api = FakeTelegramApi()
    bot = build_service(app, settings.model_copy(update={"x_collector_provider": provider}), api)
    bot.process_update(private_message("/help"))
    text = api.calls[-1][1]["text"]
    assert ("无需 X API 凭证" in text) == (provider != "x_api")
    assert "立即启用" in text and "默认暂停" not in text

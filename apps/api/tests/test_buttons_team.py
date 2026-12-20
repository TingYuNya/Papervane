"""Button-by-button team controls through BotService and the local ASGI API."""

from datetime import timedelta

from sqlalchemy import select

from apps.api.app.db import (
    TelegramUser,
    Workspace,
    WorkspaceInvitation,
    WorkspaceMember,
    WorkspaceRole,
)
from apps.api.app.db.models import utc_now
from apps.api.tests.test_bot_service import seed_workspace_owner
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_workspace_codes import create as create_workspace_code
from apps.api.tests.test_workspace_invitations import identity, session


def _choice(chat: Chat, action: str, **expected):
    for key, choice in chat.view.choices.items():
        if choice.action == action and all(choice.data.get(k) == v for k, v in expected.items()):
            return key, choice
    raise AssertionError(
        f"missing {action} {expected}; got {[ (b.action, b.data) for b in chat.view.choices.values() ]}"
    )


def _press(chat: Chat, action: str, **expected):
    key, _ = _choice(chat, action, **expected)
    chat.callback(key, chat.view.message_id)


def _invite(owner: Chat, *, role: str = "operator", days: int = 3) -> str:
    owner.say("/start")
    owner.press("team", "team.new")
    _press(owner, "team.days", role=role)
    _press(owner, "team.confirm_invite", role=role, days=days)
    _press(owner, "team.create", role=role, days=days)
    return owner.last["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"]


def _join(owner: Chat, guest: Chat, *, role: str = "operator") -> str:
    code = _invite(owner, role=role)
    guest.say("/join")
    guest.press("join.invitation", "join.ready")
    guest.say(code)
    assert "已进入" in guest.last["text"]
    assert guest.view.space_id == owner.view.space_id
    return code


def _member_id(chat: Chat, telegram_id: int) -> str:
    with chat.bot.database.session_factory() as db:
        member_id = db.scalar(
            select(WorkspaceMember.id)
            .join(TelegramUser, TelegramUser.id == WorkspaceMember.user_id)
            .where(WorkspaceMember.workspace_id == chat.view.space_id,
                   TelegramUser.telegram_id == telegram_id)
        )
    assert member_id
    key, choice = _choice(chat, "team.member", member=member_id)
    chat.callback(key, chat.view.message_id)
    return choice.data["member"]


def _member_role(app, space_id: str, telegram_id: int) -> str | None:
    with app.state.database.session_factory() as db:
        return db.scalar(
            select(WorkspaceMember.role)
            .join(TelegramUser, TelegramUser.id == WorkspaceMember.user_id)
            .where(WorkspaceMember.workspace_id == space_id, TelegramUser.telegram_id == telegram_id)
        )


def test_join_invite_open_code_and_cancel_buttons(app, settings):
    _, space_id = seed_workspace_owner(app, 60101)
    owner = Chat(app, settings, 60101)
    guest = Chat(app, settings, 60102)

    invite_code = _join(owner, guest)
    assert _member_role(app, space_id, 60102) == WorkspaceRole.operator
    guest.press("spaces")
    _choice(guest, "switch")

    # An invitation can be opened and cancelled before its secret is entered.
    guest.say("/join")
    guest.press("join.invitation", "join", "join.name")
    guest.say("尚未开通的空间")
    guest.press("join.name")
    assert guest.view.prompt.action == "join.review"
    guest.say("/join")
    guest.press("join.invitation")
    guest.press("home")
    assert guest.view.space_id == space_id
    assert guest.view.prompt is None

    # The owner can see the accepted invitation, while the one-time code is absent.
    owner.say("/start")
    owner.press("team", "team.invites")
    assert "已加入" in owner.last["text"]
    assert invite_code not in owner.last["text"]
    assert invite_code not in repr(owner.last["reply_markup"])
    owner.press("team.new", "team.invites", "team", "join")
    _choice(owner, "join.invitation")

    # A platform-issued opening code follows the same button flow and creates a workspace.
    _, _, platform_token = identity(app, settings, 60103, platform=True)
    code = create_workspace_code(app, settings, platform_token)["code"]
    opener = Chat(app, settings, 60103)
    opener.say("/join")
    opener.press("join.name")
    opener.say("按钮开通空间")
    opener.press("join.ready")
    opener.say(code)
    assert "已进入" in opener.last["text"]
    assert "按钮开通空间" in opener.last["text"]
    assert code not in repr(opener.calls)
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 60103))
        assert db.scalar(select(Workspace).where(Workspace.personal_owner_user_id == user.id)) is not None


def test_invite_revoke_confirm_and_cancel_buttons(app, settings):
    seed_workspace_owner(app, 60201)
    owner = Chat(app, settings, 60201)
    guest = Chat(app, settings, 60202)
    code = _invite(owner, role="viewer", days=7)

    owner.say("/start")
    owner.press("team", "team.invites")
    _press(owner, "team.revoke")
    owner.press("home")
    with app.state.database.session_factory() as db:
        invitation = db.scalar(select(WorkspaceInvitation).order_by(WorkspaceInvitation.created_at.desc()))
        assert invitation.revoked_at is None

    owner.say("/start")
    owner.press("team", "team.invites")
    _press(owner, "team.revoke")
    _press(owner, "team.confirm_revoke")
    with app.state.database.session_factory() as db:
        invitation = db.get(WorkspaceInvitation, invitation.id)
        assert invitation.revoked_at is not None

    guest.say("/join")
    guest.press("join.invitation", "join.ready")
    guest.say(code)
    assert "已失效" in guest.last["text"]
    assert guest.view.space_id is None


def test_member_role_remove_and_ownership_buttons_with_cancel_and_stale_role(app, settings):
    _, space_id = seed_workspace_owner(app, 60301)
    owner = Chat(app, settings, 60301)
    guest = Chat(app, settings, 60302)
    _join(owner, guest, role="viewer")

    # Role change is a two-step action. Cancelling leaves the member unchanged.
    owner.say("/start")
    owner.press("team")
    _member_id(owner, 60302)
    _press(owner, "team.review", target="admin")
    owner.press("home")
    assert _member_role(app, space_id, 60302) == WorkspaceRole.viewer

    owner.say("/start")
    owner.press("team")
    _member_id(owner, 60302)
    _press(owner, "team.review", target="admin")
    _press(owner, "team.commit", target="admin")
    assert _member_role(app, space_id, 60302) == WorkspaceRole.admin

    # A stale role in an old confirmation cannot remove the newly promoted member.
    owner.say("/start")
    owner.press("team")
    _member_id(owner, 60302)
    _press(owner, "team.review", target="remove")
    stale_key, stale_button = _choice(owner, "team.commit", target="remove")
    assert stale_button.data["expected"] == "admin"
    with app.state.database.session_factory.begin() as db:
        member = db.scalar(
            select(WorkspaceMember)
            .join(TelegramUser)
            .where(WorkspaceMember.workspace_id == space_id, TelegramUser.telegram_id == 60302)
        )
        member.role = WorkspaceRole.operator
    owner.callback(stale_key, owner.view.message_id)
    assert "角色已变化" in owner.last["text"] or "状态" in owner.last["text"]
    assert _member_role(app, space_id, 60302) == WorkspaceRole.operator

    # Remove is independently cancellable, then succeeds with a fresh role snapshot.
    owner.say("/start")
    owner.press("team")
    _member_id(owner, 60302)
    _press(owner, "team.review", target="remove")
    owner.press("home")
    assert _member_role(app, space_id, 60302) == WorkspaceRole.operator
    owner.say("/start")
    owner.press("team")
    _member_id(owner, 60302)
    _press(owner, "team.review", target="remove")
    _press(owner, "team.commit", target="remove")
    assert _member_role(app, space_id, 60302) is None


def test_ownership_transfer_button_updates_both_sessions(app, settings):
    _, space_id = seed_workspace_owner(app, 60401)
    owner = Chat(app, settings, 60401)
    guest = Chat(app, settings, 60402)
    _join(owner, guest, role="viewer")

    owner.say("/start")
    owner.press("team")
    _member_id(owner, 60402)
    _press(owner, "team.review", target="owner")
    assert "变为管理员" in owner.last["text"]
    _press(owner, "team.commit", target="owner")
    assert _member_role(app, space_id, 60401) == WorkspaceRole.admin
    assert _member_role(app, space_id, 60402) == WorkspaceRole.owner

    owner.say("/start")
    assert "管理员" in owner.last["text"]
    guest.say("/start")
    assert "所有者" in guest.last["text"]


def test_settings_template_and_viewer_permission_buttons(app, settings):
    _, space_id = seed_workspace_owner(app, 60501)
    owner = Chat(app, settings, 60501)
    guest = Chat(app, settings, 60502)
    _join(owner, guest, role="viewer")
    with app.state.database.session_factory() as db:
        original_name = db.get(Workspace, space_id).name

    owner.say("🏠 主菜单")
    owner.press("team", "settings")
    _press(owner, "settings.edit", field="name")
    owner.press("settings", "diagnostics")
    assert owner.view.prompt is None
    owner.say("🏠 主菜单")
    owner.press("settings", "join")
    _choice(owner, "join.name")

    # Name prompt can be cancelled, then saved through the review button.
    owner.say("/start")
    owner.press("settings")
    _press(owner, "settings.edit", field="name")
    owner.say("临时名称")
    owner.press("home")
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, space_id).name == original_name

    owner.say("/start")
    owner.press("settings")
    _press(owner, "settings.edit", field="name")
    owner.say("正式团队")
    _press(owner, "settings.save", field="name")

    owner.say("/start")
    owner.press("settings")
    _press(owner, "settings.edit", field="timezone")
    _press(owner, "settings.review", field="timezone", value="Asia/Tokyo")
    _press(owner, "settings.save", field="timezone")

    owner.say("/start")
    owner.press("settings")
    _press(owner, "settings.edit", field="layout")
    _press(owner, "settings.review", field="layout", value="text_first")
    _press(owner, "settings.save", field="layout")
    assert "正文优先" in owner.last["text"]
    with app.state.database.session_factory() as db:
        workspace = db.get(Workspace, space_id)
        assert workspace.name == "正式团队"
        assert workspace.timezone == "Asia/Tokyo"
        assert workspace.template_layout == "text_first"

    # Viewer sees the page and member list, but no write buttons or invitation page.
    guest.say("/start")
    guest.press("settings")
    assert not any(button.action == "settings.edit" for button in guest.view.choices.values())
    guest.press("team")
    assert not any(button.action in {"team.new", "team.invites"} for button in guest.view.choices.values())
    _press(guest, "team.member")
    assert not any(button.action == "team.review" for button in guest.view.choices.values())


def test_team_inputs_reject_invalid_values_before_api_write(app, settings):
    _, space_id = seed_workspace_owner(app, 60601)
    owner = Chat(app, settings, 60601)

    owner.say("/start")
    owner.press("settings")
    _press(owner, "settings.edit", field="timezone")
    owner.say("../secret")
    assert "时区无效" in owner.last["text"]
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, space_id).timezone == "Asia/Shanghai"

    owner.say("/start")
    owner.press("team")
    owner.press("team.search")
    owner.say("\x00")
    assert "搜索内容" in owner.last["text"]


def test_invites_beyond_fifty_can_be_reviewed_and_revoked_on_the_same_page(app, settings):
    uid, space, token = identity(app, settings, 60701, workspace=True)
    _, other, other_token = identity(app, settings, 60702, workspace=True)
    now = utc_now()
    with app.state.database.session_factory.begin() as db:
        # Equal timestamps exercise the secondary ordering key on every page.
        db.add_all(WorkspaceInvitation(
            workspace_id=space, created_by_user_id=uid, role="viewer",
            token_hash=str(n), created_at=now, expires_at=now + timedelta(days=1),
        ) for n in range(55))
        db.flush()
        ids = list(db.scalars(select(WorkspaceInvitation.id).order_by(WorkspaceInvitation.id.desc())))
    owner = Chat(app, settings, 60701)
    owner.say("/start")
    owner.press("team", "team.invites")
    with session(app, settings, token) as client:
        base = f"/api/v1/workspaces/{space}/invitations"
        assert len(client.get(base).json()["items"]) == 50
        assert client.get(base, params={"limit": 0}).status_code == 422
        assert client.get(base, params={"limit": 51}).status_code == 422
        foreign = f"/api/v1/workspaces/{other}/invitations"
        with session(app, settings, other_token) as other_client:
            assert other_client.get(foreign, params={"cursor": ids[0]}).status_code == 404
        # A new invitation must not shift the next page or displace a pending confirmation.
        assert client.post(base, json={"role": "viewer"}).status_code == 201
        seen = []
        for page in range(10):
            seen.extend(b.data["invitation"] for b in owner.view.choices.values() if b.action == "team.revoke")
            if page < 9:
                key = next(k for k, b in owner.view.choices.items() if b.label == "下一页")
                owner.callback(key, owner.view.message_id)
        assert seen == ids
        owner.press("team.revoke", "team.invites")
        _press(owner, "team.revoke", invitation=ids[-1])
        assert client.post(base, json={"role": "viewer"}).status_code == 201
        owner.press("team.confirm_revoke", "team.invites")
        assert "已撤销" in owner.last["text"] and ids[-1][:8] in owner.last["text"]
        owner.press("team.invites")
        _choice(owner, "team.revoke", invitation=ids[-2])
    with app.state.database.session_factory() as db:
        revoked = select(WorkspaceInvitation.id).where(WorkspaceInvitation.revoked_at.is_not(None))
        assert list(db.scalars(revoked)) == [ids[-1]]


def test_direct_revoke_button_rechecks_invitation_after_acceptance(app, settings):
    _, space = seed_workspace_owner(app, 60711)
    owner = Chat(app, settings, 60711)
    guest = Chat(app, settings, 60712)
    code = _invite(owner)
    owner.press("team.revoke")
    assert code not in repr(owner.last) and code not in repr(owner.view.choices)
    guest.say("/join")
    guest.press("join.invitation", "join.ready")
    guest.say(code)
    owner.press("team.confirm_revoke")
    assert "邀请状态已变化" in owner.last["text"]
    assert _member_role(app, space, 60712) == WorkspaceRole.operator
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceInvitation)).revoked_at is None


def test_member_search_page_survives_details_review_and_role_change(app, settings):
    _, space = seed_workspace_owner(app, 60801)
    with app.state.database.session_factory.begin() as db:
        users = [TelegramUser(telegram_id=60802 + n, first_name=f"编辑{n}") for n in range(7)]
        db.add_all(WorkspaceMember(workspace_id=space, user=u, role=WorkspaceRole.viewer) for u in users)
    owner = Chat(app, settings, 60801)
    owner.say("/start")
    owner.press("team", "team.search")
    owner.say("编辑")
    _press(owner, "team", page=1, query="编辑")
    selected = _choice(owner, "team.member")[1].data["member"]
    owner.press("team.member", "team")
    _press(owner, "team.member", member=selected)
    _press(owner, "team.review", target="admin")
    owner.press("team")
    _press(owner, "team.member", member=selected)
    _press(owner, "team.review", target="operator")
    owner.press("team.commit", "team")
    assert "匹配成员 7 人" in owner.last["text"]
    assert "操作员" in _choice(owner, "team.member", member=selected)[1].label
    _press(owner, "team", page=0, query="编辑")
    assert "匹配成员 7 人" in owner.last["text"]
    clear = next(key for key, button in owner.view.choices.items() if button.label == "全部成员")
    owner.callback(clear, owner.view.message_id)
    assert "团队成员 8 人" in owner.last["text"]


def test_platform_owner_cannot_consume_an_invite_but_can_still_open_spaces(app, settings):
    platform_id, _, token = identity(app, settings, 60902, platform=True)
    platform = Chat(app, settings, 60902)
    platform.say("/join")
    assert all(b.action not in {"join.invitation", "spaces"} for b in platform.view.choices.values())
    _choice(platform, "join.name")
    _, space = seed_workspace_owner(app, 60901)
    code = _invite(Chat(app, settings, 60901))
    platform.say("/join")
    assert "平台所有者" in platform.last["text"]
    assert all(b.action != "join.invitation" for b in platform.view.choices.values())
    _choice(platform, "join.name")
    platform.press("spaces")
    _choice(platform, "switch")
    with session(app, settings, token) as client:
        result = client.post("/api/v1/invitations/accept", json={"code": code})
        assert result.status_code == 409 and "平台所有者" in result.json()["detail"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceInvitation)).accepted_at is None
        assert db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == platform_id)) is None
    guest = Chat(app, settings, 60903)
    guest.say("/join")
    guest.press("join.invitation", "join.ready")
    guest.say(code)
    assert _member_role(app, space, 60903) == WorkspaceRole.operator


def test_legacy_platform_member_protected_after_promotion_and_can_transfer_to_regular_member(app, settings):
    _, space, token = identity(app, settings, 61001, workspace=True)
    uid, _, _ = identity(app, settings, 61002)
    successor, _, _ = identity(app, settings, 61003)
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(workspace_id=space, user_id=uid, role=WorkspaceRole.viewer))
        db.add(WorkspaceMember(workspace_id=space, user_id=successor, role=WorkspaceRole.operator))
    owner = Chat(app, settings, 61001)
    owner.say("/start")
    owner.press("team")
    member_id = _member_id(owner, 61002)
    _press(owner, "team.review", target="remove")
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, uid).is_platform_admin = True
    owner.press("team.commit")
    assert "未执行" in owner.last["text"]
    assert _member_role(app, space, 61002) == WorkspaceRole.viewer
    owner.say("/start")
    owner.press("team")
    assert "平台所有者" in _choice(owner, "team.member", member=member_id)[1].label
    _member_id(owner, 61002)
    assert "平台所有者" in owner.last["text"] and "只读成员" in owner.last["text"]
    assert all(b.action != "team.review" for b in owner.view.choices.values())
    with session(app, settings, token) as client:
        base = f"/api/v1/workspaces/{space}"
        path = f"{base}/members/{member_id}"
        members = client.get(f"{base}/members").json()
        assert [m["id"] for m in members if m["is_platform_admin"]] == [member_id]
        assert client.patch(path, json={"role": "admin", "expected_role": "viewer"}).status_code == 409
        assert client.delete(path).status_code == 409
        transfer = {"member_id": member_id, "confirmation": "转移所有权"}
        assert client.post(f"{base}/ownership", json=transfer).status_code == 409
    platform = Chat(app, settings, 61002)
    platform.say("/start")
    platform.press("team")
    assert "平台所有者" in platform.last["text"]
    platform.press("spaces")
    _choice(platform, "switch")
    platform.say("🏠 主菜单")
    platform.press("team")
    _member_id(platform, 61003)
    _press(platform, "team.review", target="owner")
    _press(platform, "team.commit", target="owner")
    assert platform.view.role == "owner"
    assert _member_role(app, space, 61001) == WorkspaceRole.admin
    assert _member_role(app, space, 61002) == WorkspaceRole.viewer
    assert _member_role(app, space, 61003) == WorkspaceRole.owner

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps import forward_keys as keys
from apps.api.app.auth.session import (
    create_web_session,
    hash_session_token,
    normalized_utc,
)
from apps.api.app.db import (
    AuditLog,
    ChannelBindingRequest,
    DeliveryTask,
    ForwardKey,
    TelegramUser,
    WebSession,
    Workspace,
    WorkspaceCreationCode,
    WorkspaceInvitation,
    models,
)
from apps.api.tests.test_delivery_worker import prepare_task
from apps.api.tests.test_workspace_invitations import identity, session


@pytest.fixture
def actors(app):
    with app.state.database.session_factory() as db:
        users = [TelegramUser(telegram_id=99100 + i, first_name=str(i), is_platform_admin=i == 0) for i in range(5)]
        db.add_all(users)
        db.commit()
        yield db, [u.id for u in users]


def issue(db, owner, days=7):
    return keys.create_key(db, owner, days, str(uuid4()))


@pytest.mark.parametrize("mode", ["revoke", "legacy-renewal"])
def test_delegated_codes_and_invites_do_not_outlive_the_grant(actors, settings, app, mode):
    db, (owner, *_) = actors
    actor, own, _ = identity(app, settings, 98002, workspace=True)
    _, other, _ = identity(app, settings, 98003, workspace=True)
    _, _, visitor = identity(app, settings, 98004)
    grant = keys.redeem_key(db, actor, issue(db, owner, 1)["code"])
    _, login = create_web_session(db, db.get(TelegramUser, actor), settings)
    db.commit()
    with session(app, settings, login) as client:
        def invite(space):
            response = client.post(f"/api/v1/workspaces/{space}/invitations", json={"role": "viewer"})
            assert response.status_code == 201
            return response.json()

        delegated, personal = invite(other), invite(own)
        response = client.post("/api/v1/admin/workspace-codes",
                               json={"max_uses": 1, "client_request_id": str(uuid4()), "expires_in_days": 30})
        assert response.status_code == 201
        code = response.json()
    remote = db.get(WorkspaceInvitation, delegated["invitation"]["id"])
    creation = db.get(WorkspaceCreationCode, code["code_record"]["id"])
    assert normalized_utc(creation.expires_at) == normalized_utc(remote.expires_at) == grant["expires_at"]
    own_invite = db.get(WorkspaceInvitation, personal["invitation"]["id"])
    assert normalized_utc(own_invite.expires_at) > grant["expires_at"]
    if mode == "revoke":
        keys.revoke_key(db, owner, grant["id"])
        assert remote.revoked_at and creation.revoked_at and not own_invite.revoked_at
    else:
        # Simulate outstanding, uncapped 0024 records predating this release.
        db.get(ForwardKey, grant["id"]).expires_at = models.utc_now() - timedelta(seconds=1)
        db.commit()
    keys.redeem_key(db, actor, issue(db, owner, 7)["code"])
    with session(app, settings, visitor) as client:
        assert client.post("/api/v1/workspace-codes/redeem", json={
            "name": "不可开通", "code": code["code"]}).status_code == 409
        assert client.post("/api/v1/invitations/accept", json={"code": delegated["code"]}).status_code == 409
        assert client.post("/api/v1/invitations/accept", json={"code": personal["code"]}).status_code == 200


def test_old_grant_and_pre_grant_session_cannot_inherit_new_authority(app, settings, actors):
    db, (owner, recipient, *_) = actors
    original = keys.redeem_key(db, recipient, issue(db, owner)["code"])
    keys.revoke_key(db, owner, original["id"])
    current = keys.redeem_key(db, recipient, issue(db, owner)["code"])
    with pytest.raises(keys.ForwardKeyError, match="授权已变化"):
        keys.create_key(db, recipient, 1, str(uuid4()), expected_grant=original["id"])
    # Delayed old session creation must not confer the newly issued privilege.
    stale, token = create_web_session(db, db.get(TelegramUser, recipient), settings)
    stale.created_at = current["redeemed_at"] - timedelta(seconds=1)
    db.commit()
    with session(app, settings, token) as client:
        assert client.get("/api/v1/admin/access").status_code == 401
    assert db.scalar(select(WebSession.id).where(WebSession.id == stale.id))


@pytest.mark.parametrize("invalid", [0, True, "99101", 2**52, -1, 99100])
def test_invalid_target_is_never_an_untargeted_grant(actors, invalid):
    db, (owner, *_) = actors
    with pytest.raises(keys.ForwardKeyError):
        keys.create_key(db, owner, 1, str(uuid4()), recipient=invalid)
    assert db.scalar(select(ForwardKey.id)) is None


def test_target_binding_is_not_a_plaintext_identifier(actors):
    db, (owner, first, second, *_) = actors
    result = keys.create_key(db, owner, 1, str(uuid4()), recipient=99101)
    raw = result["code"]
    row = db.get(ForwardKey, result["record"]["id"])
    assert row.token_hash != hash_session_token(raw) and raw not in repr(vars(row))
    for value in (raw, raw.replace("user.", "")):
        with pytest.raises(keys.ForwardKeyError, match="无效"):
            keys.redeem_key(db, second, value)
    assert keys.redeem_key(db, first, raw)["status"] == "active"


@pytest.mark.parametrize("scenario", ["own", "personal", "other", "retry"])
def test_only_own_cooldown_posts_resume_on_redemption(app, settings, client, actors, scenario):
    db, (owner, first, *_) = actors
    message, _, _ = prepare_task(client, app, settings, telegram_id=99300, username="example", post_id="8001")
    task = db.get(DeliveryTask, message.task_id)
    creator = task.subscription.created_by_user_id
    if scenario == "personal":
        task.subscription.created_by_user_id = None
        task.workspace.personal_owner_user_id = creator
    task.last_error_code = "telegram_retry" if scenario == "retry" else "forward_cooldown"
    task.next_attempt_at = models.utc_now() + timedelta(minutes=4)
    db.commit()
    keys.redeem_key(db, first if scenario == "other" else creator, issue(db, owner)["code"])
    assert (task.next_attempt_at is None) == (scenario in {"own", "personal"})
    assert (task.last_error_code is None) == (scenario in {"own", "personal"})


def test_admin_permission_is_dynamic_and_replaces_old_sessions_and_selections(app, settings, actors):
    db, (owner, *_) = actors
    user, workspace_id, old_token = identity(app, settings, 99200, workspace=True)
    key = issue(db, owner, None)

    def start_selection(number):
        request = ChannelBindingRequest(request_id=number, workspace_id=workspace_id,
                                        requested_by_user_id=user, expires_at=models.utc_now() + timedelta(minutes=5))
        db.add(request)
        db.commit()
        return request.id

    def check_no_access(token, selection_id):
        with session(app, settings, token) as client:
            assert client.get("/api/v1/admin/access").status_code == 401
        assert normalized_utc(db.get(ChannelBindingRequest, selection_id).expires_at) <= models.utc_now()

    selection = start_selection(1)
    grant = keys.redeem_key(db, user, " " + key["code"] + "\n")
    assert grant["status"] == "active" and grant["expires_at"] is None
    assert keys.forward_status(db, user) == {"admin": True, "native": False, "expires_at": None}
    check_no_access(old_token, selection)
    member = db.get(TelegramUser, user)
    assert member.is_platform_admin and not member.native_platform_admin
    assert set(db.scalars(select(TelegramUser.id).where(TelegramUser.is_platform_admin))) == {owner, user}
    _, new_token = create_web_session(db, member, settings)
    selection = start_selection(2)
    with session(app, settings, new_token) as client:
        assert client.get("/api/v1/admin/access").status_code == 200
    keys.revoke_key(db, owner, grant["id"], expected_status="active")
    check_no_access(new_token, selection)
    assert not member.is_platform_admin
    assert db.get(Workspace, workspace_id).personal_owner_user_id == user


def test_recursive_revoke_is_scoped_and_includes_pending_descendants(actors):
    db, (owner, first, second, third, outsider) = actors
    original = keys.redeem_key(db, first, issue(db, owner, None)["code"])
    child = keys.redeem_key(db, second, issue(db, first, None)["code"])
    grandchild = keys.redeem_key(db, third, issue(db, second)["code"])
    pending = issue(db, third)
    sibling = issue(db, owner, None)
    records = keys.list_keys(db, first)["items"]
    assert {row["id"] for row in records} == {child["id"], grandchild["id"], pending["record"]["id"]}
    assert {row["redeemed_by_telegram_id"] for row in records} == {99102, 99103, None}
    for blocked in [original, child, sibling["record"]]:
        with pytest.raises(keys.ForwardKeyError, match="无权"):
            keys.revoke_key(db, second, blocked["id"])
    with pytest.raises(keys.ForwardKeyError, match="状态已变化"):
        keys.revoke_key(db, first, child["id"], expected_status="pending")
    assert keys.revoke_key(db, first, child["id"], expected_status="active")["status"] == "revoked"
    assert keys.revoke_key(db, first, child["id"])["status"] == "revoked"
    assert {row["status"] for row in keys.list_keys(db, first)["items"]} == {"revoked"}
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "platform.key.revoked")) == 1
    assert keys.forward_status(db, first)["admin"]
    assert not any(keys.forward_status(db, user)["admin"] for user in [second, third])
    with pytest.raises(keys.ForwardKeyError, match="无效"):
        keys.redeem_key(db, outsider, pending["code"])
    keys.redeem_key(db, second, sibling["code"])
    assert keys.list_keys(db, second)["items"] == []
    assert not keys.forward_status(db, third)["admin"]
    keys.revoke_key(db, owner, original["id"])
    assert keys.forward_status(db, second)["admin"]


def test_expiry_starts_on_redemption_and_children_never_outlive_parent(actors, monkeypatch):
    db, (owner, first, second, third, _) = actors
    now = models.utc_now()
    monkeypatch.setattr(keys, "utc_now", lambda: now)
    monkeypatch.setattr(models, "utc_now", lambda: now)
    parent = issue(db, owner, 1)
    unused = issue(db, owner, None)
    assert unused["record"]["redeem_before"] == now + timedelta(days=7)
    now += timedelta(days=6)
    expiry = now + timedelta(days=1)
    assert keys.redeem_key(db, first, parent["code"])["expires_at"] == expiry
    with pytest.raises(keys.ForwardKeyError, match="临时"):
        issue(db, first, None)
    child = issue(db, first, 90)
    assert child["record"]["redeem_before"] == expiry
    now += timedelta(hours=23)
    assert keys.redeem_key(db, second, child["code"])["expires_at"] == expiry
    pending = issue(db, second, 30)
    now = expiry
    for user in [first, second]:
        assert not keys.forward_status(db, user)["admin"]
        assert not db.get(TelegramUser, user).is_platform_admin
        with pytest.raises(keys.ForwardKeyError):
            issue(db, user)
    assert set(db.scalars(select(TelegramUser.id).where(TelegramUser.is_platform_admin))) == {owner}
    assert {x["status"] for x in keys.list_keys(db, owner)["items"]} == {"expired"}
    keys.redeem_key(db, second, issue(db, owner)["code"])
    for code in [unused["code"], pending["code"], child["code"]]:
        with pytest.raises(keys.ForwardKeyError, match="无效"):
            keys.redeem_key(db, third, code)


def test_redemption_failure_rate_is_durable_per_actor_and_hides_input(actors, monkeypatch, caplog):
    db, (owner, first, second, *_) = actors
    now = models.utc_now()
    monkeypatch.setattr(keys, "utc_now", lambda: now)
    pending = issue(db, owner)
    invalid = keys.KEY_PREFIX + uuid4().hex
    for value in [invalid, "", None, "x" * 200, invalid]:
        with pytest.raises(keys.ForwardKeyError, match="无效") as failure:
            keys.redeem_key(db, first, value)
        assert invalid not in str(failure.value)
    with pytest.raises(keys.ForwardKeyError, match="10 分钟"):
        keys.redeem_key(db, first, pending["code"])
    keys.redeem_key(db, second, issue(db, owner)["code"])
    now += timedelta(minutes=10)
    keys.redeem_key(db, first, pending["code"])
    stored = db.get(ForwardKey, pending["record"]["id"])
    assert stored.token_hash == hash_session_token(pending["code"])
    listing = str(keys.list_keys(db, owner))
    assert stored.token_hash not in listing
    audit = str([vars(row) for row in db.scalars(select(AuditLog))])
    for raw in [invalid, pending["code"]]:
        assert raw not in listing + audit + caplog.text


def test_reject_bad_inputs_role_changes_and_demo_history(actors):
    db, (owner, first, second, third, _) = actors
    for bad in [0, -1, 2, True, "7", 1.0]:
        with pytest.raises(keys.ForwardKeyError):
            issue(db, owner, bad)
    with pytest.raises(keys.ForwardKeyError):
        keys.create_key(db, owner, 1, "invalid")
    with pytest.raises(keys.ForwardKeyError):
        issue(db, first)
    with pytest.raises(keys.ForwardKeyError):
        keys.list_keys(db, first)
    pending = issue(db, owner)
    for user in [owner, first]:
        if user == first:
            keys.redeem_key(db, first, issue(db, owner)["code"])
        with pytest.raises(keys.ForwardKeyError, match="已有"):
            keys.redeem_key(db, user, pending["code"])
    db.add(AuditLog(actor_user_id=second, action="auth.demo.login"))
    db.commit()
    with pytest.raises(keys.ForwardKeyError, match="正式"):
        keys.redeem_key(db, second, pending["code"])
    db.get(TelegramUser, owner).native_platform_admin = False
    db.commit()
    with pytest.raises(keys.ForwardKeyError, match="无效"):
        keys.redeem_key(db, third, pending["code"])
    assert db.get(ForwardKey, pending["record"]["id"]).redeemed_at is None


def race(factory, *operations):
    def run(operation):
        with factory() as db:
            try:
                return operation(db)
            except keys.ForwardKeyError:
                return None
    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(run, operations))


def test_concurrent_replays_never_duplicate_keys_or_reveal_plaintext_twice(app, actors):
    db, (owner, first, second, *_) = actors
    factory = app.state.database.session_factory
    request = str(uuid4())

    def generate(connection):
        return keys.create_key(connection, owner, 7, request)

    records = race(factory, generate, generate)
    assert records[0]["record"] == records[1]["record"]
    codes = [row["code"] for row in records if row["code"]]
    assert len(codes) == 1
    with pytest.raises(keys.ForwardKeyError, match="已使用"):
        keys.create_key(db, owner, None, request)
    results = race(factory, lambda c: keys.redeem_key(c, first, codes[0]), lambda c: keys.redeem_key(c, second, codes[0]))
    assert results.count(None) == 1
    assert sum(keys.forward_status(db, user)["admin"] for user in [first, second]) == 1
    assert db.scalar(select(func.count()).select_from(ForwardKey)) == 1


def test_cached_pending_record_cannot_overwrite_a_committed_redemption(app, actors):
    db, (owner, first, second, *_) = actors
    pending = issue(db, owner)
    cached = db.get(ForwardKey, pending["record"]["id"])
    db.commit()
    with app.state.database.session_factory() as other:
        keys.redeem_key(other, first, pending["code"])
    assert cached.redeemed_at is None
    with pytest.raises(keys.ForwardKeyError, match="无效"):
        keys.redeem_key(db, second, pending["code"])
    assert cached.redeemed_by_user_id == first


def test_concurrent_user_cannot_stack_two_grants_and_revoke_cannot_orphan_child(app, actors):
    db, (owner, first, second, *_) = actors
    factory = app.state.database.session_factory
    a, b = issue(db, owner), issue(db, owner)
    results = race(factory, lambda c: keys.redeem_key(c, first, a["code"]), lambda c: keys.redeem_key(c, first, b["code"]))
    assert results.count(None) == 1
    root = next(row["id"] for row in results if row)
    child = issue(db, first)
    _, _, revoked = race(factory, lambda c: keys.redeem_key(c, second, child["code"]),
                         lambda c: issue(c, first), lambda c: keys.revoke_key(c, owner, root))
    assert revoked["status"] == "revoked"
    assert not keys.forward_status(db, second)["admin"]
    assert db.scalar(select(func.count()).select_from(ForwardKey).where(
        ForwardKey.parent_key_id == root, ForwardKey.revoked_at.is_(None))) == 0
    assert db.scalar(select(func.count()).select_from(ForwardKey).where(ForwardKey.redeemed_at.is_(None),
                                                                        ForwardKey.revoked_at.is_(None))) == 1

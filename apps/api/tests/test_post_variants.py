"""Offline checks for content ownership, with no provider or messaging client."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from secrets import token_urlsafe
from threading import Barrier

import pytest
from sqlalchemy import inspect, select

from apps.api.app.db import Database
from apps.api.app.db.models import (
    Base,
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    PlatformPolicy,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
    TestDelivery,
    Workspace,
    WorkspaceXCredential,
    WorkspaceXSource,
    XPost,
    XPostVariant,
    XSource,
    XSourceStatus,
)
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope
from apps.api.tests.test_production_credentials import enable_encryption
from apps.api.tests.test_repost_merge import event, persist, tasks
from apps.collector.posts import PostIngestor
from apps.post_variants import variant_post


def add_workspace(db, key):
    db.add_all([
        Workspace(id=key, name=key),
        WorkspaceXSource(id=key, workspace_id=key, x_source_id="source"),
        WorkspaceXCredential(workspace_id=key, encrypted_token="fixture", token_fingerprint=f"test-{key}"),
        TelegramChannel(id=key, workspace_id=key, title="Channel", telegram_chat_id=-int(key),
                        status=ChannelStatus.active, bot_can_post=True),
        Subscription(id=key, workspace_id=key, x_source_id="source", channel_id=key,
                     status=SubscriptionStatus.active),
    ])


@pytest.fixture
def db(tmp_path):
    database = Database("sqlite:///" + str(tmp_path / "content.sqlite"))
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session:
        session.add(PlatformPolicy(id=1))
        session.add(XSource(id="source", x_user_id="101", username="writer", display_name="Writer",
                            status=XSourceStatus.active))
        for key in ("1", "2"):
            add_workspace(session, key)
        session.commit()
        yield session
    database.dispose()


def grant(db, key):
    credential = db.get(WorkspaceXCredential, key)
    return {"workspace_id": key, "credential_epoch": credential.epoch,
            "credential_fingerprint": credential.token_fingerprint}


def rich(key):
    entry = event(photo=True, note_tweet={"text": f"private {key}"})
    entry.includes["media"][0].update(url=f"https://pbs.twimg.com/media/{key}.jpg", alt_text=f"alt {key}")
    return entry


def test_hundred_workspaces_share_identity_but_never_share_payload(db):
    for key in range(3, 101):
        add_workspace(db, str(key))
    db.commit()
    for index in range(1, 101):
        key = str(index)
        result = persist(db, rich(key), **grant(db, key))
        assert len(result.delivery_task_ids) == 1
    identity, = db.scalars(select(XPost))
    assert not identity.content_verified and not identity.text and not identity.media
    records = tasks(db)
    assert len(records) == len({task.variant_id for task in records}) == 100
    for task in records:
        key = task.workspace_id
        assert key == task.variant.workspace_id == task.variant.link_id
        view = variant_post(identity, task.variant)
        assert view.id == identity.id and view.created_at == identity.created_at
        assert inspect(view).transient and view.source is identity.source
        assert view.text == f"private {key}"
        media, = view.media
        assert media.url == f"https://pbs.twimg.com/media/{key}.jpg" and media.alt_text == f"alt {key}"
    assert identity.source.posts == [identity] and not db.new and not db.dirty


@pytest.mark.parametrize("private_first", [True, False])
def test_public_history_and_image_filter_do_not_inherit_private_content(db, private_first):
    db.get(Subscription, "2").require_image = True
    db.commit()

    def private():
        return persist(db, rich("1"), **grant(db, "1"))

    def public():
        return persist(db, event(), exclude_workspace_ids={"1"})

    first, second = (private, public) if private_first else (public, private)
    assert first().post_id == second().post_id
    private_task, = tasks(db)
    assert private_task.workspace_id == "1"
    assert private_task.post.text == "摘要" and not private_task.post.media
    assert private_task.variant.text == "private 1" and private_task.variant.media_data
    assert not persist(db, event(), **grant(db, "2")).delivery_task_ids
    assert persist(db, rich("2"), **grant(db, "2")).delivery_task_ids
    assert tasks(db)[1].variant.text == "private 2"
    assert not public().delivery_task_ids


def test_public_task_never_receives_later_private_enrichment_and_restriction_is_global(db):
    first = persist(db, event(), exclude_workspace_ids={"2"})
    private = persist(db, rich("2"), **grant(db, "2"))
    assert first.post_id == private.post_id
    public_task, private_task = tasks(db)
    public_task.status = DeliveryTaskStatus.sent
    db.commit()
    assert not public_task.variant_id and not public_task.post.media and public_task.post.text == "摘要"
    assert private_task.variant.text == "private 2"
    persist(db, event(withheld={"country_codes": ["XX"]}), **grant(db, "1"))
    persist(db, rich("2"), **grant(db, "2"))
    db.expire_all()
    assert public_task.post.content_restricted and not public_task.post.media
    assert all(not v.text and not v.media_data for v in db.scalars(select(XPostVariant)))


def test_concurrent_authorizations_do_not_merge_private_payloads(db):
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(db.get_bind(), autoflush=False, expire_on_commit=False)
    barrier = Barrier(2)

    def collect(key):
        with factory() as conn:
            auth = grant(conn, key)
            barrier.wait(timeout=5)
            return persist(conn, rich(key), **auth)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = pool.map(collect, ("1", "2"))
    assert one.post_id == two.post_id and one.delivery_task_ids != two.delivery_task_ids
    assert [t.variant.text for t in tasks(db)] == ["private 1", "private 2"]


@pytest.mark.parametrize("marker", [None, "receipt_parts", "telegram_message_id", "previous_telegram_message_id",
                                    "sent_at", "attempt_count", "review_action"])
def test_legacy_row_is_replaced_and_only_never_attempted_task_recovers(db, marker):
    first = persist(db, rich("legacy"), exclude_workspace_ids={"2"})
    old = db.get(DeliveryTask, first.delivery_task_ids[0])
    old.post.content_verified = old.content_verified = False
    old.status = DeliveryTaskStatus.skipped
    old.last_error_code = "legacy_content_unverified"
    if marker:
        setattr(old, marker, {"receipt_parts": [{"id": 123}], "review_action": "confirm_sent",
                              "sent_at": datetime.now(UTC)}.get(marker, 1))
    db.commit()
    result = persist(db, event(), exclude_workspace_ids={"2"})
    db.expire_all()
    assert old.post.content_verified and old.post.text == "摘要" and not old.post.media
    assert bool(result.delivery_task_ids) == (marker is None)
    assert old.content_verified == (marker is None) and (old.status == DeliveryTaskStatus.queued) == (marker is None)
    assert len(tasks(db)) == 1


def test_untrusted_or_partial_grant_cannot_write_as_public_or_join_another_grant(db):
    auth = grant(db, "1")
    for change in ({"workspace_id": None}, {"workspace_id": ""}, {"credential_epoch": None},
                   {"credential_epoch": "stale"}, {"credential_fingerprint": None}, {"workspace_id": "2"}):
        assert not persist(db, rich("bad"), **{**auth, **change}).post_id
    assert not persist(db, rich("bad"), workspace_id="1").post_id
    assert not db.scalar(select(XPost.id))


def test_refollow_does_not_reuse_earlier_media_or_revive_older_task(db):
    auth = grant(db, "1")
    first = persist(db, rich("before"), **auth)
    db.delete(db.get(WorkspaceXSource, "1"))
    db.commit()
    db.add(WorkspaceXSource(id="replacement", workspace_id="1", x_source_id="source"))
    db.commit()
    assert not persist(db, event(), **auth).delivery_task_ids
    old, = tasks(db)
    assert old.id == first.delivery_task_ids[0] and old.variant.link_id == "1"
    new = db.scalar(select(XPostVariant).where(XPostVariant.link_id == "replacement"))
    assert new.text == "摘要" and not new.media_data


@pytest.mark.parametrize("remove", [False, True])
def test_identical_token_reinstall_rejects_old_grant_and_redacts_only_its_preview(client, app, settings, remove):
    enable_encryption(app, settings)
    workspace, channel, source, _ = activate_pipeline(client, app, settings, telegram_id=932101)
    path = f"/api/v1/workspaces/{workspace}/x-credential"
    token = token_urlsafe(36)

    def install():
        response = client.put(path, json={"bearer_token": token})
        assert response.status_code == 200
        with app.state.database.session_factory() as db:
            return grant(db, workspace)

    old = install()
    with app.state.database.session_factory() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 932101))
        for kind, auth in (("private", old), ("public", {})):
            item = envelope(source["id"], post_id="801" if auth else "802")
            result = PostIngestor().persist(db, item, source_id=source["id"], **auth)
            db.add(TestDelivery(id=kind, workspace_id=workspace, channel_id=channel["id"],
                                created_by_user_id=user.id, source_delivery_id=result.delivery_task_ids[0],
                                expires_at=datetime(2030, 1, 1, tzinfo=UTC),
                                snapshot={"post_text": kind, "media": [kind]}))
            db.commit()
    if remove:
        assert client.delete(path).status_code == 200
    new = install()
    assert old["credential_epoch"] != new["credential_epoch"]
    assert old["credential_fingerprint"] == new["credential_fingerprint"]
    with app.state.database.session_factory() as db:
        assert db.get(TestDelivery, "public").snapshot["post_text"] == "public"
        hidden = db.get(TestDelivery, "private")
        assert hidden.status == "expired" and hidden.snapshot["snapshot_redacted"] and not hidden.snapshot["media"]
        item = envelope(source["id"], post_id="803")
        assert not PostIngestor().persist(db, item, source_id=source["id"], **old).post_id
        assert PostIngestor().persist(db, item, source_id=source["id"], **new).delivery_task_ids

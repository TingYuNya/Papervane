"""Shared-source content upgrades and cross-provider repost identity."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from apps.api.app.db.models import (
    Base, ChannelStatus, DeliveryTask, DeliveryTaskStatus, Subscription, SubscriptionStatus,
    TelegramChannel, TelegramUser, TestDelivery, Workspace, WorkspaceXSource, XPost, XSource, XSourceStatus,
)
from apps.collector.posts import PostIngestor
from apps.post_content import repost_key
from apps.x_api import XPostEnvelope


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as session:
        session.add(XSource(id="source", x_user_id="101", username="writer", display_name="Writer",
                            status=XSourceStatus.active))
        for key in ("1", "2"):
            session.add(Workspace(id=key, name=key))
            session.add(WorkspaceXSource(id=key, workspace_id=key, x_source_id="source"))
            session.add(TelegramChannel(id=key, workspace_id=key, title="Channel", telegram_chat_id=-int(key),
                                        status=ChannelStatus.active, bot_can_post=True))
            session.add(Subscription(id=key, workspace_id=key, x_source_id="source", channel_id=key,
                                     status=SubscriptionStatus.active, include_reposts=True, require_image=key == "2"))
        session.commit()
        yield session
    engine.dispose()


def event(post_id="601", *, text="摘要", repost=None, anonymous=False, photo=False, **extra):
    data = {"id": post_id, "author_id": "101", "text": text, "created_at": "2026-12-01T10:00:00Z", **extra}
    includes = {}
    if repost:
        data["referenced_tweets"] = [{"type": "retweeted", "id": repost}]
    if anonymous:
        data["repost_uses_original_id"] = True
    if photo:
        data["attachments"] = {"media_keys": ["photo"]}
        includes["media"] = [{"media_key": "photo", "type": "photo", "url": "https://pbs.twimg.com/media/a.jpg"}]
    return XPostEnvelope(data, includes)


def persist(db, post, **kwargs):
    return PostIngestor().persist(db, post, source_id="source", **kwargs)


def tasks(db):
    return list(db.scalars(select(DeliveryTask).order_by(DeliveryTask.channel_id)))


@pytest.mark.parametrize("official_first", [True, False])
def test_dual_repost_identity_keeps_original_task_and_promotes_event_id(db, official_first):
    public = event(repost="601", anonymous=True)
    official = event("701", repost="601")
    first, last = (official, public) if official_first else (public, official)
    original = persist(db, first)
    record, = tasks(db)
    record.status = DeliveryTaskStatus.sent
    record.telegram_message_id = 987
    db.commit()
    for incoming in (last, public, official):
        repeat = persist(db, incoming)
        assert repeat.post_id == original.post_id and not repeat.created and not repeat.delivery_task_ids
    saved, = tasks(db)
    assert saved.id == record.id and saved.post_id == original.post_id
    assert saved.status == DeliveryTaskStatus.sent and saved.telegram_message_id == 987
    assert saved.post.x_post_id == "701" and saved.post.repost_original_id == "601"
    assert db.get(XSource, "source").last_seen_post_id == "701"
    assert len(list(db.scalars(select(XPost)))) == 1
    # A distinct official event is possible after an un-repost and a new repost.
    assert persist(db, event("702", repost="601")).created
    assert not persist(db, public).created and len(tasks(db)) == 2


def test_original_and_its_self_repost_remain_distinct(db):
    source = persist(db, event())
    repost = persist(db, event(repost="601", anonymous=True))
    assert repost.created and repost.post_id != source.post_id
    assert db.get(XPost, repost.post_id).x_post_id == repost_key("source", "601")
    assert persist(db, event("703", repost="601")).post_id == repost.post_id
    assert db.get(XPost, source.post_id).x_post_id == "601"
    assert len(tasks(db)) == 2


def test_ambiguous_or_conflicting_repost_evidence_cannot_merge(db):
    first = persist(db, event("701", repost="601"))
    assert not persist(db, event("701", repost="600", photo=True)).post_id
    ambiguous = event(repost="601", anonymous=True, photo=True)
    ambiguous.data["referenced_tweets"].append({"type": "retweeted", "id": "600"})
    assert not persist(db, ambiguous).post_id
    saved = db.get(XPost, first.post_id)
    assert not saved.media and saved.repost_original_id == "601" and len(tasks(db)) == 1


@pytest.mark.parametrize("scoped", [True, False])
def test_late_full_post_supplies_text_and_media_for_previously_filtered_channel(db, scoped):
    public_args = {"exclude_workspace_ids": {"2"}} if scoped else {}
    full_args = {"workspace_id": "2"} if scoped else {}
    first = persist(db, event(), **public_args)
    record, = tasks(db)
    record.status = DeliveryTaskStatus.sent
    db.commit()
    rich = event(photo=True, note_tweet={"text": "更完整的长文正文"})
    more = persist(db, rich, **full_args)
    assert more.post_id == first.post_id and len(more.delivery_task_ids) == 1
    assert {item.channel_id for item in tasks(db)} == {"1", "2"}
    assert tasks(db)[0].status == DeliveryTaskStatus.sent
    persist(db, event())
    persist(db, rich)
    saved = db.get(XPost, first.post_id)
    assert saved.text == "更完整的长文正文" and len(saved.media) == 1
    assert len(tasks(db)) == 2


def test_partial_media_enrichment_avoids_duplicate_keys_and_size_variants(db):
    first = persist(db, event(photo=True))
    more = event(photo=True, text="摘要以及后续内容")
    more.data["attachments"]["media_keys"] = ["fx_photo", "movie"]
    more.includes["media"] = [
        {"media_key": "fx_photo", "type": "photo", "url": "https://pbs.twimg.com/media/a.jpg?name=large", "width": 640},
        {"media_key": "movie", "type": "video", "url": "https://video.twimg.com/clip.mp4"},
    ]
    for item in (more, more, event(text="无关联且更长的另一段普通文字")):
        persist(db, item)
    post = db.get(XPost, first.post_id)
    assert post.text == "摘要以及后续内容"
    assert sorted((m.position, m.media_key, m.width) for m in post.media) == [(0, "photo", 640), (1, "movie", None)]


@pytest.mark.parametrize("restricted_first", [True, False])
def test_restricted_record_can_never_be_enriched_by_a_later_unrestricted_feed(db, restricted_first):
    public = event(photo=True, note_tweet={"text": "机密" * 100})
    restricted = event(possibly_sensitive=True)
    hidden = persist(db, restricted if restricted_first else public, workspace_id="1")
    for item in (restricted, public, public):
        result = persist(db, item, workspace_id="2")
        assert result.post_id == hidden.post_id and not result.delivery_task_ids
    saved = db.get(XPost, hidden.post_id)
    assert saved.content_restricted and "机密" not in saved.text and not saved.media
    assert not saved.media_short_urls and len(tasks(db)) == 1


def test_allowed_link_set_controls_both_fanout_and_pending_task_recovery(db):
    rich = event(photo=True)
    assert not persist(db, rich, allowed_link_ids=frozenset({"gone"})).post_id
    first = persist(db, rich, allowed_link_ids=frozenset({"1"}))
    assert len(first.delivery_task_ids) == 1
    second = persist(db, rich, allowed_link_ids=frozenset({"2"}))
    assert len(second.delivery_task_ids) == 1
    assert first.delivery_task_ids != second.delivery_task_ids
    assert persist(db, rich, allowed_link_ids=frozenset({"2"})).delivery_task_ids == second.delivery_task_ids


def test_different_numeric_actor_cannot_enrich_old_record(db):
    old = persist(db, event())
    db.get(XSource, "source").x_user_id = "999"
    db.commit()
    changed = event(photo=True, author_id="999", text="摘要和新内容")
    assert not persist(db, changed).post_id
    assert db.get(XPost, old.post_id).text == "摘要" and len(tasks(db)) == 1


def test_restricted_repost_with_incomplete_metadata_clears_prepared_snapshot(db):
    early = event("701", repost="601", photo=True, text="公开原文")
    first = persist(db, early, workspace_id="1")
    db.add(TelegramUser(id="user", telegram_id=1, first_name="Test"))
    db.add(TestDelivery(
        id="prepared", workspace_id="1", channel_id="1", created_by_user_id="user",
        source_delivery_id=first.delivery_task_ids[0], expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        snapshot={"post_text": "公开原文", "post_url": "https://x.com/writer/status/701", "media": ["private"]},
    ))
    db.commit()
    # A later withheld response may no longer contain the original reference.
    persist(db, event("701", withheld={"country_codes": ["XX"]}), workspace_id="1")
    persist(db, event(repost="601", anonymous=True, photo=True), workspace_id="1")
    snapshot = db.get(TestDelivery, "prepared")
    assert snapshot.status == "expired" and snapshot.snapshot["snapshot_redacted"]
    assert not snapshot.snapshot["media"] and "公开原文" not in snapshot.snapshot["post_text"]
    post = db.get(XPost, first.post_id)
    assert post.is_repost and post.content_restricted and not post.media
    assert post.x_post_id == "701" and post.repost_original_id == "601"


def test_parallel_repost_providers_share_one_identity(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "concurrent.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory() as session:
        session.add(XSource(id="source", x_user_id="101", username="writer", display_name="Writer",
                            status=XSourceStatus.active))
        session.commit()
    barrier = Barrier(2)

    def ingest(item):
        with factory() as session:
            barrier.wait(timeout=10)
            return persist(session, item)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            public, official = pool.map(ingest, (event(repost="601", anonymous=True), event("701", repost="601")))
        assert public.created != official.created and public.post_id == official.post_id
        with factory() as session:
            row, = session.scalars(select(XPost))
            assert row.x_post_id == "701" and row.repost_original_id == "601"
    finally:
        engine.dispose()

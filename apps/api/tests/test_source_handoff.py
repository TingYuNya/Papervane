"""Cross-provider handoff using in-memory responses and disposable SQLite sessions."""
from dataclasses import dataclass

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    DeliveryTask, Subscription, TelegramChannel, WorkspaceXCredential, WorkspaceXSource, XPost, XSource,
)
from apps.api.tests.test_collector_bootstrap import instant, post
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.collector.service import CollectorService
from apps.x_api import XPostPage


class Feed:
    supports_pagination = True

    def __init__(self, data, *, stream=False):
        self.supports_stream = stream
        self.data = data
        self.calls = []
        self.on_fetch = None
        self.next_token = None

    def fetch_user_posts(self, user_id, **kwargs):
        self.calls.append(kwargs)
        if self.on_fetch:
            self.on_fetch()
        after = int(kwargs.get("since_id", "0"))
        return XPostPage(
            [post(self.data.source, str(i), hour) for i, hour in self.data.posts if i > after],
            next_token=self.next_token,
        )


def credentialed(db):
    return set(db.scalars(select(WorkspaceXCredential.workspace_id)))


@dataclass
class Shared:
    factory: object
    first: str
    second: str
    source: dict
    posts: tuple = ()

    def link(self, db, workspace):
        return db.scalar(select(WorkspaceXSource).filter_by(workspace_id=workspace))

    def set_progress(self, public, first, second):
        with self.factory() as db:
            db.get(XSource, self.source["id"]).last_seen_post_id = public
            self.link(db, self.first).last_seen_post_id = first
            self.link(db, self.second).last_seen_post_id = second
            db.commit()

    def progress(self):
        with self.factory() as db:
            return (db.get(XSource, self.source["id"]).last_seen_post_id,
                    self.link(db, self.first).last_seen_post_id,
                    self.link(db, self.second).last_seen_post_id)

    def delivered(self, workspace):
        with self.factory() as db:
            return sorted(int(value) for value in db.scalars(select(XPost.x_post_id).join(DeliveryTask)
                                                            .where(DeliveryTask.workspace_id == workspace)))

    def set_credential(self, installed):
        with self.factory() as db:
            if installed:
                db.add(WorkspaceXCredential(workspace_id=self.first, encrypted_token="fixture", token_fingerprint="v1"))
            else:
                db.delete(db.get(WorkspaceXCredential, self.first))
            db.commit()


@pytest.fixture
def shared(client, app, settings):
    first, _, source, _ = activate_pipeline(client, app, settings, telegram_id=977001)
    second, *_ = activate_pipeline(client, app, settings, telegram_id=977002)
    data = Shared(app.state.database.session_factory, first, second, source)
    with data.factory() as db:
        for link in db.scalars(select(WorkspaceXSource)):
            link.created_at = instant(10)
            link.stream_rule_id = "fixture-rule"
        for rule in db.scalars(select(Subscription)):
            rule.updated_at = instant(10)
        db.commit()
    return data


def test_public_uses_lowest_numeric_link_and_never_rewinds_another(shared):
    shared.set_progress("300", "90", "300")
    shared.posts = ((101, 11), (200, 13))
    api = Feed(shared)
    service = CollectorService(shared.factory, api)
    assert service.poll_sources() == 2
    assert [call["since_id"] for call in api.calls] == ["90"]
    assert shared.progress() == ("300", "200", "300")
    assert shared.delivered(shared.first) == [101, 200]
    assert shared.delivered(shared.second) == []


def test_public_to_explicit_official_then_back_to_public(shared):
    public = Feed(shared)
    official = Feed(shared, stream=True)
    service = CollectorService(shared.factory, public, excluded_workspaces_provider=credentialed)
    shared.posts = ((100, 11),)
    assert service.poll_sources() == 1
    assert shared.progress() == ("100", "100", "100")
    shared.set_credential(True)
    shared.posts += ((200, 12),)
    worker = CollectorService(shared.factory, official, workspace_id=shared.first, credential_fingerprint="v1")
    assert worker.compensate() == 1
    assert official.calls[0]["since_id"] == "100"
    assert shared.progress() == ("100", "200", "100")
    shared.posts += ((300, 13),)
    assert service.poll_sources() == 1
    assert shared.progress() == ("300", "200", "300")
    shared.set_credential(False)
    shared.posts += ((400, 14),)
    assert worker.compensate() == 0
    assert len(official.calls) == 1
    assert service.poll_sources() == 1
    assert public.calls[-1]["since_id"] == "200"
    assert shared.progress() == ("400", "400", "400")
    for workspace in (shared.first, shared.second):
        assert shared.delivered(workspace) == [100, 200, 300, 400]


@pytest.mark.parametrize("official", [False, True])
@pytest.mark.parametrize("stored_post", [False, True])
def test_legacy_global_cursor_only_and_empty_scan(shared, official, stored_post):
    if stored_post:
        CollectorService(shared.factory, Feed(shared)).process_envelope(
            post(shared.source, "100", 11), source_id=shared.source["id"],
        )
    else:
        shared.set_progress("100", None, None)
    assert shared.progress() == ("100", None, None)
    feed = Feed(shared, stream=official)
    service = CollectorService(shared.factory, feed, workspace_id=shared.first if official else None)
    assert service.compensate() == 0
    assert feed.calls[0]["since_id"] == "100"
    assert shared.progress() == ("100", "100", None if official else "100")


def test_missing_new_follow_cannot_borrow_an_unproven_cursor(shared):
    shared.set_progress("300", "300", None)
    with shared.factory() as db:
        shared.link(db, shared.second).created_at = instant(13)
        db.commit()
    shared.posts = ((100, 11), (200, 14), (301, 15))
    api = Feed(shared)
    CollectorService(shared.factory, api).poll_sources()
    assert "start_time" in api.calls[0] and "since_id" not in api.calls[0]
    assert shared.delivered(shared.first) == [301]
    assert shared.delivered(shared.second) == [200, 301]
    assert shared.progress() == ("301", "301", "301")


@pytest.mark.parametrize("change", ["install", "remove", "relink", "revoke_channel"])
def test_public_inflight_results_only_reach_original_still_eligible_links(shared, change):
    if change == "remove":
        shared.set_credential(True)
    shared.set_progress("300", "100", "300")
    shared.posts = ((301, 14),)

    def change_while_fetching():
        if change in {"install", "remove"}:
            shared.set_credential(change == "install")
        else:
            with shared.factory() as db:
                if change == "relink":
                    db.delete(shared.link(db, shared.first))
                    db.flush()
                    db.add(WorkspaceXSource(workspace_id=shared.first, x_source_id=shared.source["id"],
                                            created_at=instant(12), collection_issue="history_gap"))
                else:
                    db.scalar(select(TelegramChannel).filter_by(workspace_id=shared.first)).bot_can_post = False
                db.commit()

    feed = Feed(shared)
    feed.on_fetch = change_while_fetching
    assert CollectorService(shared.factory, feed, excluded_workspaces_provider=credentialed).poll_sources() == 1
    assert shared.delivered(shared.first) == []
    assert shared.delivered(shared.second) == [301]
    assert shared.progress() == ("301", None if change == "relink" else "100", "301")
    if change == "relink":
        with shared.factory() as db:
            assert shared.link(db, shared.first).collection_issue == "history_gap"


def test_switching_during_public_backfill_drops_invalid_continuation(shared):
    shared.set_progress("300", "100", "300")
    shared.posts = ((400, 14),)
    api = Feed(shared)
    api.next_token = "unfinished-page"
    service = CollectorService(shared.factory, api, excluded_workspaces_provider=credentialed, compensation_max_pages=1)
    service.poll_sources()
    assert shared.progress() == ("300", "100", "300")
    shared.set_credential(True)
    api.next_token = None
    shared.posts += ((200, 12), (301, 13))
    service.poll_sources()
    assert api.calls[-1]["pagination_token"] is None
    assert api.calls[-1]["since_id"] == "300"
    assert shared.progress() == ("400", "100", "400")
    with shared.factory() as db:
        assert shared.link(db, shared.first).collection_issue == "backfill"
    shared.set_credential(False)
    service.poll_sources()
    assert api.calls[-1]["since_id"] == "100"
    assert shared.progress() == ("400", "400", "400")
    assert shared.delivered(shared.first) == [200, 301, 400]
    assert shared.delivered(shared.second) == [301, 400]


def test_revocation_stops_next_official_page_without_advancing(shared):
    shared.set_progress("300", "100", "300")
    shared.set_credential(True)
    shared.posts = ((400, 14),)
    feed = Feed(shared, stream=True)
    feed.next_token = "next"
    feed.on_fetch = lambda: shared.set_credential(False)
    worker = CollectorService(shared.factory, feed, workspace_id=shared.first, credential_fingerprint="v1")
    assert worker.compensate() == 0
    assert len(feed.calls) == 1
    assert shared.progress() == ("300", "100", "300")
    assert shared.delivered(shared.first) == []


def test_temporarily_rerouted_link_keeps_its_gap_and_replays_from_own_position(shared):
    shared.set_progress("300", "100", "300")
    with shared.factory() as db:
        shared.link(db, shared.first).collection_issue = "history_gap"
        db.commit()
    excluded = set()

    class ChangingRoute(Feed):
        def fetch_user_posts(self, user_id, **kwargs):
            if kwargs["pagination_token"] is None:
                excluded.add(shared.first)
                return XPostPage([post(shared.source, "400", 14)], next_token="more")
            excluded.clear()
            return XPostPage([post(shared.source, "200", 11)])

    service = CollectorService(shared.factory, ChangingRoute(shared), excluded_workspaces_provider=lambda db: excluded)
    service.poll_sources()
    assert shared.progress() == ("400", "100", "400")
    assert shared.delivered(shared.first) == []
    with shared.factory() as db:
        assert shared.link(db, shared.first).collection_issue == "history_gap"
    shared.posts = ((200, 11), (400, 14))
    CollectorService(shared.factory, Feed(shared)).poll_sources()
    assert shared.progress() == ("400", "400", "400")
    assert shared.delivered(shared.first) == [200, 400]
    with shared.factory() as db:
        assert shared.link(db, shared.first).collection_issue is None

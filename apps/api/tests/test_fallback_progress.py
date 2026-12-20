"""Offline checks for public timeline progress across RSS failover and restart."""
from unittest.mock import Mock

import pytest

from apps.api.tests import test_source_handoff
from apps.api.tests.test_collector_bootstrap import instant, post
from apps.api.tests.test_r_public_feeds import DATE, FEED, feed, row
from apps.collector.service import CollectorService
from apps.x_api import XApiError, XPostPage
from apps.x_providers import FallbackXProvider, FxTwitterProvider, RssXProvider

accounts = test_source_handoff.shared


def snapshot(*ids):
    entries = []
    for number in ids:
        entry = row(str(number), username="openai")
        timestamp = instant(9 if number <= 100 else 11).isoformat()
        entries.append(entry.replace(DATE, timestamp))
    return feed(*entries, channel="<title>@openai</title>")


@pytest.fixture
def routes():
    primary = FxTwitterProvider()
    primary.fetch_user_posts = Mock(side_effect=XApiError(503, "unavailable", ""))
    rss = RssXProvider(url_template=FEED)
    rss._fetch_bytes = Mock(return_value=snapshot(103, 100))
    return FallbackXProvider(primary, rss)


@pytest.mark.parametrize("initial", [("100", "100", "100"), (None, None, None), ("102", "100", "102")])
def test_recovery_replays_missing_posts_from_each_saved_boundary(accounts, routes, initial):
    accounts.set_progress(*initial)
    service = CollectorService(accounts.factory, routes)
    # Seeing 100 in RSS proves nothing about whether 101 and 102 were visible.
    assert service.poll_sources() == 1
    assert service.poll_sources() == 0
    assert accounts.progress() == initial
    with accounts.factory() as db:
        for workspace in (accounts.first, accounts.second):
            assert accounts.link(db, workspace).collection_issue == "history_gap"
    assert accounts.delivered(accounts.first) == accounts.delivered(accounts.second) == [103]
    original = routes.primary.fetch_user_posts.call_args.kwargs
    if initial[1]:
        assert original["since_id"] == "100"
    else:
        assert original["start_time"] == "2026-10-18T10:00:00Z"

    # A fresh collector has no continuation or knowledge of the fallback page.
    routes.primary.fetch_user_posts.side_effect = None
    routes.primary.fetch_user_posts.return_value = XPostPage(
        post(accounts.source, str(number), 11) for number in (103, 102, 101)
    )
    assert CollectorService(accounts.factory, routes).poll_sources() == 2
    assert routes.primary.fetch_user_posts.call_args.kwargs == original
    assert accounts.progress() == ("103", "103", "103")
    assert accounts.delivered(accounts.first) == [101, 102, 103]
    assert accounts.delivered(accounts.second) == ([103] if initial[2] == "102" else [101, 102, 103])
    with accounts.factory() as db:
        for workspace in (accounts.first, accounts.second):
            assert accounts.link(db, workspace).collection_issue is None


def test_empty_fallback_does_not_confirm_legacy_global_progress(accounts, routes):
    accounts.set_progress("100", None, None)
    routes.fallback._fetch_bytes.return_value = snapshot(100)
    assert CollectorService(accounts.factory, routes).poll_sources() == 0
    assert routes.primary.fetch_user_posts.call_args.kwargs["since_id"] == "100"
    assert accounts.progress() == ("100", None, None)


def test_incomplete_rss_during_primary_cooldown_stays_a_snapshot(accounts, routes):
    accounts.set_progress("100", "100", "100")
    routes.primary.fetch_user_posts.side_effect = XApiError(429, "rate_limited", "", retry_after=60)
    routes.fallback._fetch_bytes.return_value = snapshot(103)
    backup = routes.fetch_user_posts("44196397", username="openai", since_id="100")
    assert backup.is_fallback and backup.truncated and backup.primary_retry_after == 60
    assert CollectorService(accounts.factory, routes).poll_sources() == 1
    assert routes.primary.fetch_user_posts.call_count == 1
    assert accounts.progress() == ("100", "100", "100")
    with accounts.factory() as db:
        for workspace in (accounts.first, accounts.second):
            assert accounts.link(db, workspace).collection_issue == "rate_limited"


def test_rss_as_primary_can_confirm_its_own_boundary(accounts, routes):
    accounts.set_progress("100", "100", "100")
    service = CollectorService(accounts.factory, routes.fallback)
    assert service.poll_sources() == 1
    assert accounts.progress() == ("103", "103", "103")
    assert service.poll_sources() == 0
    assert accounts.delivered(accounts.first) == accounts.delivered(accounts.second) == [103]
    routes.primary.fetch_user_posts.assert_not_called()


def test_duplicate_feed_batches_only_reach_current_public_workspaces(accounts, routes):
    accounts.set_progress("100", "100", "100")
    accounts.set_credential(True)
    service = CollectorService(
        accounts.factory, routes, excluded_workspaces_provider=test_source_handoff.credentialed,
    )
    # Ten batches of one new entry plus 1,000 duplicates, with real RSS parsing and SQL.
    routes.fallback._fetch_bytes.return_value = snapshot(*([103] * 1001), 100)
    for batch in range(10):
        if batch == 5:
            accounts.set_credential(False)
        assert service.poll_sources() == (1 if batch == 0 else 0)
        assert accounts.delivered(accounts.first) == ([] if batch < 5 else [103])
        assert accounts.delivered(accounts.second) == [103]
        assert accounts.progress() == ("100", "100", "100")
    assert routes.fallback._fetch_bytes.call_count == 10


def test_repeated_failovers_do_not_relabel_primary_pages(routes):
    # 1,000 primary outages and recoveries without HTTP or SQL.
    recovered = XPostPage(next_token="next")
    fetch = routes.primary.fetch_user_posts
    fetch.side_effect = (
        response for _ in range(1000)
        for response in (XApiError(503, "unavailable", ""), recovered)
    )
    for _ in range(1000):
        backup = routes.fetch_user_posts("44196397", username="openai", since_id="100", return_page=True)
        assert backup.is_fallback and not backup.truncated and backup.next_token is None
        assert [item.data["id"] for item in backup] == ["103"]
        primary = routes.fetch_user_posts("44196397", username="openai", since_id="100", return_page=True)
        assert not primary.is_fallback and primary.next_token == "next"
    assert fetch.call_count == 2000
    assert routes.fallback._fetch_bytes.call_count == 1000

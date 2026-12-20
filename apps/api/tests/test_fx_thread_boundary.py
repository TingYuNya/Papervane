"""Fx timeline pagination must use chronological rows, not conversation context."""
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.x_providers import FxTwitterProvider


OWNER = {"id": "1", "screen_name": "alice"}
OTHER = {"id": "2", "screen_name": "bob"}
OLD = "2026-01-01T00:00:00Z"
NEW = "2026-01-02T00:00:00Z"


def post(number, **fields):
    return {"id": str(number), "author": OWNER, "text": "fixture-body", "created_at": NEW, **fields}


def timeline(monkeypatch, first, second):
    provider = FxTwitterProvider()
    requests = []

    def fetch(path):
        cursor = parse_qs(urlsplit(path).query).get("cursor")
        requests.append(cursor)
        if cursor is None:
            return {"results": first, "cursor": {"bottom": "fixture-cursor"}}
        assert cursor == ["fixture-cursor"]
        return {"results": second, "cursor": {"bottom": "should-stop-here"}}

    monkeypatch.setattr(provider, "_get_json", fetch)
    return provider, requests


@pytest.mark.parametrize("boundary", [{"since_id": "100"}, {"start_time": NEW}])
def test_thread_parent_cannot_hide_newer_posts_on_following_page(monkeypatch, boundary, caplog):
    thread = {"type": "thread", "statuses": [
        post(250), post(95, created_at=OLD), post(245, author=OTHER), post(220, author={}), None,
    ]}
    provider, requests = timeline(
        monkeypatch, [post(300), thread], [post(250), post(206), post(105), post(99, created_at=OLD)],
    )
    page = provider.fetch_user_posts("1", username="alice", **boundary)
    assert requests == [None, ["fixture-cursor"]]
    assert [p.data["id"] for p in page] == ["300", "250", "206", "105"]
    assert not page.next_token and not page.truncated
    assert "unverified_author" in caplog.text and "invalid_post" in caplog.text
    assert "fixture-" not in caplog.text and "alice" not in caplog.text


@pytest.mark.parametrize("extra", [
    {"pinned": True}, {"is_pinned": True}, {"pinned_tweet": True},
    {"retweet": {"id": "8"}}, {"retweeted_status": {"id": "8"}},
    {"retweeted_tweet": {"id": "8"}}, {"retweeted_status_id": "8"},
    {"referenced_tweets": [{"type": "retweeted", "id": "8"}]},
    {"is_retweet": True}, {"text": "RT @bob: earlier post"},
])
def test_pins_and_reposts_do_not_signal_end_of_timeline(monkeypatch, extra):
    provider, _ = timeline(monkeypatch, [post(300), post(95, **extra)], [post(105), post(100)])
    page = provider.fetch_user_posts("1", since_id="100", return_page=True)
    assert [p.data["id"] for p in page] == ["300"]
    assert page.next_token == "fixture-cursor" and not page.truncated


def test_old_repost_in_context_is_not_a_new_repost_event(monkeypatch):
    shared = post(75, author=OTHER, reposted_by=OWNER)
    thread = {"type": "thread", "statuses": [post(250), shared]}
    provider, _ = timeline(monkeypatch, [thread, {**shared, "pinned": True}], [shared, post(90)])
    first = provider.fetch_user_posts("1", since_id="100", return_page=True)
    assert [p.data["id"] for p in first] == ["250"]
    second = provider.fetch_user_posts("1", since_id="100", return_page=True, pagination_token=first.next_token)
    assert [p.data["id"] for p in second] == ["75"]
    assert second[0].data["repost_uses_original_id"] is True
    assert not second.next_token

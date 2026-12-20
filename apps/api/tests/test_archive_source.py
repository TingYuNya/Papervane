"""历史采集只使用离线响应，检查实际请求路径、账号绑定与翻页。"""
import io
import json
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.archive.source import fetch_page
from apps.x_api import XApiError, XPostEnvelope
from apps.x_providers import FxTwitterProvider


JOB = dict(username="Alice", author=None, mode="paid", cursor=None,
           start="2026-01-01T00:00:00Z", end="2026-01-02T00:00:00Z")
USER = {"id": "11", "username": "alice", "protected": False}
POST = {"author_id": "11", "id": "21", "created_at": "2026-01-01T12:00:00.000Z", "text": "test"}


@pytest.fixture
def offline(monkeypatch):
    paid = Mock(side_effect=AssertionError("Unexpected X request"))
    free = Mock(side_effect=AssertionError("Unexpected Fx request"))
    monkeypatch.setattr("apps.x_api.urlopen", paid)
    monkeypatch.setattr(FxTwitterProvider, "_fetch_bytes", free)

    def stub(*responses, mode="paid"):
        transport = paid if mode == "paid" else free
        def encode(response):
            if isinstance(response, Exception):
                return response
            raw = json.dumps(response).encode()
            return io.BytesIO(raw) if mode == "paid" else raw

        transport.side_effect = [encode(response) for response in responses]
        return transport

    return stub


def test_paid_only_requested_page_and_full_fields(offline):
    includes = {"users": [USER, {"id": "22", "username": "bob"}], "posts": [{"id": "99"}]}
    post = POST | {"note_post": {"text": "long"}, "referenced_posts": [{"id": "99", "type": "quoted"}]}
    transport = offline({"data": USER}, {"data": [post], "includes": includes,
                                        "meta": {"next_token": "next", "result_count": 1}})
    job = JOB | {"cursor": "a+b", "author": "11"}
    assert fetch_page(job, "fixture") == ([XPostEnvelope(post, includes)], "next", "11")
    profile, search = [urlsplit(call.args[0].full_url) for call in transport.call_args_list]
    assert profile.path == "/2/users/by/username/Alice"
    assert "protected" in parse_qs(profile.query)["user.fields"][0]
    assert search.path == "/2/tweets/search/all"
    params = parse_qs(search.query)
    assert params["query"] == ["from:Alice"]
    assert params["start_time"] == [JOB["start"]] and params["end_time"] == [JOB["end"]]
    assert params["next_token"] == ["a+b"] and "pagination_token" not in params
    assert "note_post" in params["post.fields"][0] and "author_id" in params["expansions"][0]
    assert {"media.fields", "user.fields", "poll.fields"} <= params.keys()


def test_free_id_only_filters_other_authors_and_handles_reposts(offline):
    item = {"id": "1", "author": USER, "text": "test", "created_at": POST["created_at"]}
    other = {"id": "22", "username": "bob"}
    rows = [item, item | {"id": "2", "author": {"username": "Alice"}},
            item | {"id": "3", "author": USER | {"id": "33"}},
            item | {"id": "4", "author": other, "reposted_by": USER}]
    transport = offline({"user": USER}, {"statuses": rows, "cursor": {"bottom": "next"}}, mode="free")
    posts, cursor, author = fetch_page(JOB | {"mode": "free", "cursor": "a+b", "author": "11"}, "")
    assert [row.data["id"] for row in posts] == ["1", "4"]
    assert cursor == "next" and author == "11"
    assert all(row.data["author_id"] == author for row in posts)
    profile, page = [urlsplit(call.args[0]) for call in transport.call_args_list]
    assert profile.path == "/2/profile/Alice" and page.path == "/2/profile/id:11/statuses"
    assert parse_qs(page.query) == {"cursor": ["a+b"], "with_replies": ["1"]}


@pytest.mark.parametrize("mode", ["free", "paid"])
@pytest.mark.parametrize("change", [{"id": "12"}, {"protected": True}, {"id": "abc"}, {"username": "other"}])
def test_stop_before_scan_for_changed_or_protected_user(offline, mode, change):
    transport = offline({"data" if mode == "paid" else "user": USER | change}, mode=mode)
    with pytest.raises(XApiError):
        fetch_page(JOB | {"mode": mode, "author": "11"}, "fixture")
    assert transport.call_count == 1


@pytest.mark.parametrize("problem", [
    {"data": [POST | {"author_id": "12"}]}, {"data": [POST | {"author_id": None}]},
    {"data": [POST | {"created_at": "bad"}]}, {"data": [None]}, {"meta": None},
    {"data": [POST | {"id": "0"}]}, {"meta": {"result_count": True}},
    {"meta": {"next_token": "repeat"}}, {"meta": {"next_token": 1}},
    {"meta": {"next_token": "a\nb"}}, {"includes": {"users": [USER | {"protected": True}]}},
    {"includes": {"users": [USER | {"username": "other"}]}}, {"data": [], "errors": [{}]},
])
def test_bad_paid_page_is_not_end_of_history(offline, problem):
    offline({"data": USER}, {"data": [POST], "meta": {"result_count": 1}} | problem)
    with pytest.raises(XApiError):
        fetch_page(JOB | {"cursor": "repeat", "author": "11"}, "fixture")


def test_mixed_paid_page_preserves_verified_posts_and_cursor(offline):
    rows = [None, POST, POST | {"created_at": "bad"}, POST | {"author_id": "22"}]
    transport = offline({"data": USER}, {"data": rows, "meta": {"result_count": 4, "next_token": "next"}})
    posts, token, author = fetch_page(JOB, "fixture")
    assert (posts.skipped, token, author, transport.call_count) == (3, "next", "11", 2)
    assert [p.data for p in posts] == [POST]


def test_malformed_last_row_after_verified_pages_still_allows_preview(offline):
    offline({"data": USER}, {"data": [None], "meta": {"result_count": 1}})
    posts, token, _ = fetch_page(JOB | {"pages": 2, "author": "11", "cursor": "next"}, "fixture")
    assert not posts and posts.skipped == 1 and token is None


def test_free_truncated_cursor_is_not_end_of_history(offline):
    offline({"user": USER}, {"statuses": [], "cursor": {"bottom": "repeat"}}, mode="free")
    with pytest.raises(XApiError, match="invalid_cursor"):
        fetch_page(JOB | {"mode": "free", "cursor": "repeat", "author": "11"}, "")


def test_paid_empty_page(offline):
    offline({"data": USER}, {"meta": {"result_count": 0}})
    assert fetch_page(JOB, "fixture") == ([], None, "11")


@pytest.mark.parametrize("status", [400, 429])
def test_paid_errors_no_retry_or_downgrade(offline, status):
    request = offline({"data": USER}, HTTPError("", status, "", {"Retry-After": "35"}, None))
    with pytest.raises(XApiError) as error:
        fetch_page(JOB, "fixture")
    assert error.value.status_code == status and error.value.retry_after == 35
    assert request.call_count == 2


def test_free_rate_limit(offline):
    offline({"user": USER}, {"code": 429}, mode="free")
    with pytest.raises(XApiError) as error:
        fetch_page(JOB | {"mode": "free"}, "")
    assert error.value.status_code == 429


@pytest.mark.parametrize("change", [
    {"mode": "other"}, {"username": "x OR y"}, {"start": JOB["end"]}, {"cursor": ""},
    {"mode": "free", "cursor": "a" * 1025}, {"cursor": "unbound"}, {"author": "broken"},
])
def test_bad_inputs_before_network(offline, change):
    with pytest.raises(XApiError):
        fetch_page(JOB | change, "fixture")


def test_missing_paid_credential(offline):
    with pytest.raises(XApiError, match="invalid_credential"):
        fetch_page(JOB, "")

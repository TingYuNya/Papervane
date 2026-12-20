from __future__ import annotations

from datetime import datetime, timezone
import gzip
import http.client
from io import BytesIO
import json
import ssl
import time
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import (
    ChannelStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    XPost,
    XPostMedia,
    XSource,
)
from apps.api.tests.test_workspace_resources import create_channel, create_rule, create_source, login
from apps.collector.posts import PostIngestor
from apps.platform_policy import PolicyUnavailable, RequestLimitReached
from apps.worker.media import _validate_url as validate_worker_media_url
from apps.x_api import XApi, XApiError, XPostEnvelope, XUser
from apps.x_providers import (
    FallbackXProvider,
    FxTwitterProvider,
    RssXProvider,
    XSourceProvider,
    build_public_x_provider,
)
from apps.x_sources import apply_verified_user


class FakeResponse(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _http_error(code: int, url: str = "https://api.fxtwitter.com/2/profile/openai", headers: dict[str, str] | None = None) -> HTTPError:
    return HTTPError(url, code, f"HTTP {code}", hdrs=headers or {}, fp=BytesIO(b""))


class FakeBudget:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.reserved = 0

    def reserve(self) -> None:
        self.reserved += 1
        if self.error is not None:
            raise self.error


def _activate_source(
    client: TestClient,
    app,
    settings,
    *,
    telegram_id: int,
    user: XUser,
    include_replies: bool = True,
    include_reposts: bool = True,
    include_quotes: bool = True,
) -> tuple[str, dict, dict]:
    workspace_id = login(client, settings, telegram_id)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10090000 - telegram_id)
    source = create_source(client, workspace_id, user.username)
    rule = create_rule(client, workspace_id, channel["id"], source["id"])
    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_source = db.get(XSource, source["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_channel is not None and db_source is not None and db_rule is not None
        apply_verified_user(db_source, user)
        db_channel.bot_can_post = True
        db_channel.status = ChannelStatus.active
        db_rule.status = SubscriptionStatus.active
        db_rule.include_replies = include_replies
        db_rule.include_reposts = include_reposts
        db_rule.include_quotes = include_quotes
        db.commit()
    return workspace_id, channel, source


# ---------------------------------------------------------------------------
# 1. XApi backward-compatible protocol extensions
# ---------------------------------------------------------------------------


def test_x_api_exposes_provider_attributes_and_accepts_optional_username(monkeypatch) -> None:
    assert XApi.provider_name == "x_api"
    assert XApi.supports_stream is True
    api = XApi("secret-token")
    assert isinstance(api, XSourceProvider)

    captured_urls: list[str] = []

    def fake_urlopen(request, timeout):
        captured_urls.append(request.full_url)
        return FakeResponse(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "901",
                            "author_id": "44196397",
                            "text": "hello",
                            "created_at": "2026-08-26T10:00:00Z",
                        }
                    ],
                    "meta": {},
                }
            ).encode()
        )

    monkeypatch.setattr("apps.x_api.urlopen", fake_urlopen)
    posts = api.fetch_user_posts("44196397", username="openai", since_id="900", max_pages=2)
    assert [p.data["id"] for p in posts] == ["901"]
    assert "/2/users/44196397/tweets?" in captured_urls[0]
    assert "since_id=900" in captured_urls[0]


# ---------------------------------------------------------------------------
# 2. FxTwitterProvider validation, lookup_user, error handling, budget/observer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_base_url",
    [
        "",
        "http://api.fxtwitter.com",
        "ftp://api.fxtwitter.com",
        "file:///etc/passwd",
        "https://user:pass@api.fxtwitter.com",
        "https://api.fxtwitter.com#fragment",
        "https://api.fxtwitter.com?query=1",
        "https://api.fxtwitter.com/\r\nX-Inject: 1",
        "https://api.fxtwitter.com/ path",
        "https://api.fxtwitter.com\\@evil.com",
        "https://",
    ],
)
def test_fxtwitter_rejects_unsafe_base_url(bad_base_url: str) -> None:
    with pytest.raises(ValueError):
        FxTwitterProvider(base_url=bad_base_url)


@pytest.mark.parametrize(
    "bad_username",
    [
        "",
        "../admin",
        "user/status",
        "user@evil.com",
        "user?x=1",
        "user#frag",
        "bad name",
        "user\r\n",
        "a" * 16,
    ],
)
def test_fxtwitter_rejects_invalid_username_without_network(monkeypatch, bad_username: str) -> None:
    called = False

    def fail_urlopen(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("network must not be called for invalid username")

    monkeypatch.setattr("apps.x_providers.urlopen", fail_urlopen)
    provider = FxTwitterProvider()
    with pytest.raises(ValueError):
        provider.lookup_user(bad_username)
    assert called is False


def test_fxtwitter_lookup_user_success_and_headers(monkeypatch) -> None:
    captured: dict[str, object] = {}
    events: list[tuple[str, int | None]] = []
    budget = FakeBudget()

    payload = {
        "code": 200,
        "message": "OK",
        "user": {
            "id": "44196397",
            "screen_name": "OpenAI",
            "name": "OpenAI",
            "avatar_url": "http://pbs.twimg.com/profile_images/12345/avatar_normal.jpg",
        },
    }

    def fake_urlopen(request, *, timeout):
        captured["url"] = request.full_url
        captured["user_agent"] = request.headers.get("User-agent")
        captured["accept"] = request.headers.get("Accept")
        captured["timeout"] = timeout
        return FakeResponse(json.dumps(payload).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen)
    provider = FxTwitterProvider(
        base_url="https://api.fxtwitter.com/",
        timeout_seconds=15,
        observer=lambda event, status=None: events.append((event, status)),
        budget=budget,
    )
    assert provider.provider_name == "fxtwitter"
    assert provider.supports_stream is False
    assert isinstance(provider, XSourceProvider)

    user = provider.lookup_user("OpenAI")
    assert user == XUser(
        id="44196397",
        username="OpenAI",
        name="OpenAI",
        profile_image_url="https://pbs.twimg.com/profile_images/12345/avatar_normal.jpg",
    )
    assert captured["url"] == "https://api.fxtwitter.com/2/profile/OpenAI"
    assert captured["user_agent"] == "RelayDesk/0.6"
    assert captured["accept"] == "application/json"
    assert captured["timeout"] == 15
    assert budget.reserved == 1
    assert events == [("attempt", None)]


def test_fxtwitter_lookup_user_handles_404_429_network_json_and_oversize(monkeypatch) -> None:
    events: list[tuple[str, int | None]] = []
    provider = FxTwitterProvider(observer=lambda event, status=None: events.append((event, status)))

    # HTTP 404
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(404)))
    with pytest.raises(XApiError) as exc_404:
        provider.lookup_user("missing")
    assert exc_404.value.status_code == 404
    assert exc_404.value.title == "not_found"

    # Embedded code 404 in 200 payload
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: FakeResponse(json.dumps({"code": 404, "message": "USER_NOT_FOUND"}).encode()),
    )
    with pytest.raises(XApiError) as exc_body_404:
        provider.lookup_user("missing")
    assert exc_body_404.value.status_code == 404
    assert exc_body_404.value.title == "not_found"

    # HTTP 429 with Retry-After
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(429, headers={"Retry-After": "120"})),
    )
    with pytest.raises(XApiError) as exc_429:
        provider.lookup_user("openai")
    assert exc_429.value.status_code == 429
    assert exc_429.value.title == "rate_limited"
    assert exc_429.value.retry_after == 120

    # Network failure
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(URLError("offline")))
    with pytest.raises(XApiError) as exc_net:
        provider.lookup_user("openai")
    assert exc_net.value.status_code is None
    assert exc_net.value.title == "network_unavailable"

    # Invalid JSON
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(b"not-json"))
    with pytest.raises(XApiError) as exc_json:
        provider.lookup_user("openai")
    assert exc_json.value.status_code is None
    assert exc_json.value.title == "invalid_response"

    # Response exceeds 8MB limit
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: FakeResponse(b"{" + b" " * (8 * 1024 * 1024 + 32) + b"}"),
    )
    with pytest.raises(XApiError) as exc_big:
        provider.lookup_user("openai")
    assert exc_big.value.status_code is None
    assert exc_big.value.title == "invalid_response"

    assert ("http_error", 404) in events
    assert ("http_error", 429) in events
    assert ("network_error", None) in events
    assert ("invalid_response", None) in events

    # 302 redirect (rejected by NoRedirect) -> XApiError(302, "http_error")
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(302, headers={"Location": "http://169.254.169.254/"})),
    )
    with pytest.raises(XApiError) as exc_302:
        provider.lookup_user("openai")
    assert exc_302.value.status_code == 302
    assert exc_302.value.title == "http_error"

    # Alternative keys (username, profile_image_url) + unsafe avatar filtered out
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: FakeResponse(
            json.dumps(
                {
                    "code": 200,
                    "user": {
                        "id": 44196397,
                        "username": "openai",
                        "name": "OpenAI",
                        "profile_image_url": "https://evil.example/avatar.jpg",
                    },
                }
            ).encode()
        ),
    )
    alt_user = provider.lookup_user("openai")
    assert alt_user == XUser(id="44196397", username="openai", name="OpenAI", profile_image_url=None)


def test_fxtwitter_budget_limit_blocks_before_network(monkeypatch) -> None:
    def fail_urlopen(*_a, **_kw):
        raise AssertionError("network must not be called when budget is exhausted")

    monkeypatch.setattr("apps.x_providers.urlopen", fail_urlopen)

    p1 = FxTwitterProvider(budget=FakeBudget(error=RequestLimitReached("local_request_limit")))
    with pytest.raises(XApiError) as exc_limit:
        p1.lookup_user("openai")
    assert exc_limit.value.status_code == 429
    assert exc_limit.value.title == "local_request_limit"

    p2 = FxTwitterProvider(budget=FakeBudget(error=PolicyUnavailable("db_down")))
    with pytest.raises(XApiError) as exc_unavail:
        p2.lookup_user("openai")
    assert exc_unavail.value.status_code is None
    assert exc_unavail.value.title == "local_budget_unavailable"


# ---------------------------------------------------------------------------
# 3. FxTwitterProvider.fetch_user_posts — timeline conversion & pagination
# ---------------------------------------------------------------------------


def test_fxtwitter_fetch_user_posts_converts_all_media_and_reference_types(monkeypatch) -> None:
    payload = {
        "code": 200,
        "statuses": [
            # 1. Plain + long raw_text + multiple photos (including webp normalization & proxy filtering & t.co)
            {
                "id": "1005",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "Short preview",
                "raw_text": {
                    "text": "Full long tweet body with photos https://t.co/abc123",
                    "facets": [{"type": "media", "original": "https://t.co/abc123"}],
                },
                "created_timestamp": 1787738700,
                "conversation_id": "1005",
                "media": {
                    "all": [
                        {
                            "type": "photo",
                            "url": "https://pbs.twimg.com/media/photo1?format=webp&name=large",
                            "width": 1200,
                            "height": 800,
                            "altText": "First image",
                        },
                        {
                            "type": "photo",
                            "url": "https://pbs.twimg.com/media/photo2.png",
                            "width": 800,
                            "height": 600,
                            "alt_text": "Second image",
                        },
                        {
                            "type": "mosaic",
                            "url": "https://mosaic.fxtwitter.com/jpeg/1005/a/b",
                        },
                    ]
                },
            },
            # 2. Video (picks highest bitrate mp4, ignores m3u8) + quoted
            {
                "id": "1004",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "Watch this demo",
                "created_at": "Wed Aug 26 10:04:00 +0000 2026",
                "quote": {"id": "888", "text": "Original quoted"},
                "media": {
                    "videos": [
                        {
                            "type": "video",
                            "url": "https://video.twimg.com/ext_tw_video/1004/pl/master.m3u8",
                            "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1004/pu/img/thumb.jpg",
                            "width": 1920,
                            "height": 1080,
                            "formats": [
                                {"url": "https://video.twimg.com/ext_tw_video/1004/pl/master.m3u8", "container": "m3u8"},
                                {
                                    "url": "https://video.twimg.com/ext_tw_video/1004/pu/vid/480x270/low.mp4",
                                    "container": "mp4",
                                    "bitrate": 256000,
                                },
                                {
                                    "url": "https://video.twimg.com/ext_tw_video/1004/pu/vid/1280x720/high.mp4",
                                    "container": "mp4",
                                    "bitrate": 2176000,
                                },
                            ],
                        }
                    ]
                },
            },
            # 3. Animated GIF ("gif" -> "animated_gif") + reply
            {
                "id": "1003",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "@someone thanks!",
                "created_at": "2026-08-26T10:03:00Z",
                "replying_to": "someone",
                "replying_to_status": "777",
                "media": {
                    "videos": [
                        {
                            "type": "gif",
                            "url": "https://video.twimg.com/tweet_video/gif1003.mp4",
                            "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/gif1003.jpg",
                            "width": 480,
                            "height": 320,
                        }
                    ]
                },
            },
            # 4. Retweet (author_id must remain source's author, not original tweet's author)
            {
                "id": "1002",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "RT @partner: Big announcement",
                "created_at": "2026-08-26T10:02:00Z",
                "retweet": {"id": "555", "author": {"id": "99999", "screen_name": "partner"}},
            },
            # 5. Missing author.id (but matching screen_name) falls back to x_user_id
            {
                "id": "1001",
                "author": {"screen_name": "openai"},
                "text": "Minimal tweet without author id",
                "created_at": "2026-08-26T10:01:00Z",
            },
        ],
    }

    captured_urls: list[str] = []

    def fake_urlopen(request, *, timeout):
        captured_urls.append(request.full_url)
        return FakeResponse(json.dumps(payload).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen)
    provider = FxTwitterProvider()
    envelopes = provider.fetch_user_posts("44196397", username="openai", since_id="1000", max_pages=3)

    assert captured_urls == ["https://api.fxtwitter.com/2/profile/openai/statuses?with_replies=1"]
    assert [env.data["id"] for env in envelopes] == ["1005", "1004", "1003", "1002", "1001"]

    # 1005: long text + 2 photos (mosaic dropped, webp -> jpg) + t.co entity
    e5 = envelopes[0]
    assert e5.data["text"] == "Full long tweet body with photos https://t.co/abc123"
    assert e5.data["author_id"] == "44196397"
    assert e5.data["created_at"] == "2026-08-26T10:05:00Z"
    assert len(e5.data["attachments"]["media_keys"]) == 2
    media5 = e5.includes["media"]
    assert len(media5) == 2
    assert media5[0]["type"] == "photo"
    assert "format=jpg" in media5[0]["url"]
    assert media5[0]["alt_text"] == "First image"
    assert media5[1]["url"] == "https://pbs.twimg.com/media/photo2.png"
    assert media5[1]["alt_text"] == "Second image"
    assert e5.data["entities"]["urls"][0]["url"] == "https://t.co/abc123"
    assert e5.data["entities"]["urls"][0]["media_key"] == media5[0]["media_key"]

    # 1004: highest bitrate video mp4 + quote
    e4 = envelopes[1]
    assert e4.data["referenced_tweets"] == [{"type": "quoted", "id": "888"}]
    media4 = e4.includes["media"]
    assert len(media4) == 1
    assert media4[0]["type"] == "video"
    assert media4[0]["url"] == "https://video.twimg.com/ext_tw_video/1004/pu/vid/1280x720/high.mp4"
    assert media4[0]["preview_image_url"] == "https://pbs.twimg.com/ext_tw_video_thumb/1004/pu/img/thumb.jpg"

    # 1003: animated_gif + reply
    e3 = envelopes[2]
    assert e3.data["referenced_tweets"] == [{"type": "replied_to", "id": "777"}]
    assert e3.includes["media"][0]["type"] == "animated_gif"
    assert e3.includes["media"][0]["url"] == "https://video.twimg.com/tweet_video/gif1003.mp4"

    # 1002: retweet
    e2 = envelopes[3]
    assert e2.data["author_id"] == "44196397"
    assert e2.data["referenced_tweets"] == [{"type": "retweeted", "id": "555"}]

    # 1001: fallback author_id
    e1 = envelopes[4]
    assert e1.data["author_id"] == "44196397"


def test_fxtwitter_fetch_user_posts_falls_back_to_id_handle_and_preserves_rss_author_id(monkeypatch) -> None:
    captured_urls: list[str] = []

    def fake_urlopen(request, *, timeout):
        captured_urls.append(request.full_url)
        return FakeResponse(
            json.dumps(
                {
                    "code": 200,
                    "tweets": [
                        {
                            "id": "2001",
                            "author": {"id": "44196397", "screen_name": "openai"},
                            "text": "hello",
                            "created_at": "2026-08-26T10:00:00Z",
                        }
                    ],
                }
            ).encode()
        )

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen)
    provider = FxTwitterProvider()

    # Without username -> id:{x_user_id}
    posts_by_id = provider.fetch_user_posts("44196397", since_id="2000")
    assert captured_urls[0] == "https://api.fxtwitter.com/2/profile/id:44196397/statuses?with_replies=1"
    assert posts_by_id[0].data["author_id"] == "44196397"

    # With rss: x_user_id (after RSS fallback lookup_user) -> keeps author_id == "rss:openai"
    posts_rss_id = provider.fetch_user_posts("rss:openai", username="openai", since_id="2000")
    assert captured_urls[1] == "https://api.fxtwitter.com/2/profile/openai/statuses?with_replies=1"
    assert posts_rss_id[0].data["author_id"] == "rss:openai"


def test_fxtwitter_skips_pinned_old_tweet_and_other_author_and_stops_early_at_boundary(monkeypatch) -> None:
    pages = [
        {
            "code": 200,
            "results": [
                # Pinned old tweet (explicit pinned=True) — must NOT trigger early stop!
                {
                    "id": "100",
                    "pinned": True,
                    "author": {"id": "44196397", "screen_name": "openai"},
                    "text": "Pinned announcement from last year",
                    "created_at": "2025-01-01T00:00:00Z",
                },
                # Foreign author tweet — must be skipped and NOT trigger early stop!
                {
                    "id": "50",
                    "author": {"id": "999999", "screen_name": "someone_else"},
                    "text": "Someone else's old post",
                    "created_at": "2024-01-01T00:00:00Z",
                },
                {
                    "id": "502",
                    "author": {"id": "44196397", "screen_name": "openai"},
                    "text": "New post 502",
                    "created_at": "2026-08-26T10:02:00Z",
                },
            ],
            "cursor": {"bottom": "cursor-page-2"},
        },
        {
            "code": 200,
            "results": [
                {
                    "id": "501",
                    "author": {"id": "44196397", "screen_name": "openai"},
                    "text": "New post 501",
                    "created_at": "2026-08-26T10:01:00Z",
                },
                {
                    "id": "500",
                    "author": {"id": "44196397", "screen_name": "openai"},
                    "text": "Boundary post 500",
                    "created_at": "2026-08-26T10:00:00Z",
                },
            ],
            "cursor": {"bottom": "cursor-page-3"},
        },
        {
            "code": 200,
            "results": [
                {
                    "id": "499",
                    "author": {"id": "44196397", "screen_name": "openai"},
                    "text": "Should never be fetched",
                    "created_at": "2026-08-26T09:59:00Z",
                }
            ],
        },
    ]

    requested_urls: list[str] = []

    def fake_urlopen(request, *, timeout):
        requested_urls.append(request.full_url)
        return FakeResponse(json.dumps(pages[len(requested_urls) - 1]).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen)
    provider = FxTwitterProvider()
    envelopes = provider.fetch_user_posts("44196397", username="openai", since_id="500", max_pages=3)

    assert [e.data["id"] for e in envelopes] == ["502", "501"]
    assert len(requested_urls) == 2
    assert "cursor=cursor-page-2" in requested_urls[1]


def test_fxtwitter_implicit_pinned_old_tweet_does_not_halt_pagination(monkeypatch) -> None:
    # Even without explicit pinned=True, an old first tweet followed by newer tweets on page 1 is pinned.
    payload = {
        "code": 200,
        "statuses": [
            {"id": "100", "author": {"id": "44196397"}, "text": "Old pinned", "created_at": "2025-01-01T00:00:00Z"},
            {"id": "505", "author": {"id": "44196397"}, "text": "Fresh 505", "created_at": "2026-08-26T10:05:00Z"},
            {"id": "504", "author": {"id": "44196397"}, "text": "Fresh 504", "created_at": "2026-08-26T10:04:00Z"},
        ],
        "cursor": {"bottom": "c2"},
    }
    page2 = {
        "code": 200,
        "statuses": [
            {"id": "503", "author": {"id": "44196397"}, "text": "Fresh 503", "created_at": "2026-08-26T10:03:00Z"},
            {"id": "499", "author": {"id": "44196397"}, "text": "Older", "created_at": "2026-08-26T09:59:00Z"},
        ],
        "cursor": {"bottom": "c3"},
    }
    responses = iter([payload, page2])
    calls = 0

    def fake_urlopen(request, *, timeout):
        nonlocal calls
        calls += 1
        return FakeResponse(json.dumps(next(responses)).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen)
    envelopes = FxTwitterProvider().fetch_user_posts("44196397", username="openai", since_id="500", max_pages=3)
    assert [e.data["id"] for e in envelopes] == ["505", "504", "503"]
    assert calls == 2


def test_fxtwitter_pagination_truncates_cleanly_at_max_pages_and_respects_start_time(monkeypatch) -> None:
    pages = [
        {
            "code": 200,
            "statuses": [
                {"id": "604", "author": {"id": "44196397"}, "text": "p1a", "created_at": "2026-08-26T10:04:00Z"},
                {"id": "603", "author": {"id": "44196397"}, "text": "p1b", "created_at": "2026-08-26T10:03:00Z"},
            ],
            "cursor": {"bottom": "c2"},
        },
        {
            "code": 200,
            "statuses": [
                {"id": "602", "author": {"id": "44196397"}, "text": "p2a", "created_at": "2026-08-26T10:02:00Z"},
                {"id": "601", "author": {"id": "44196397"}, "text": "p2b", "created_at": "2026-08-26T10:01:00Z"},
            ],
            "cursor": {"bottom": "c3"},
        },
        {
            "code": 200,
            "statuses": [
                {"id": "600", "author": {"id": "44196397"}, "text": "p3a", "created_at": "2026-08-26T10:00:00Z"},
            ],
            "cursor": {"bottom": "c4"},
        },
    ]

    # Case 1: max_pages=2 truncates after 2 requests even though cursor.bottom="c3" exists
    calls = 0

    def fake_urlopen_trunc(request, *, timeout):
        nonlocal calls
        calls += 1
        return FakeResponse(json.dumps(pages[calls - 1]).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen_trunc)
    envelopes = FxTwitterProvider().fetch_user_posts("44196397", username="openai", since_id="500", max_pages=2)
    assert calls == 2
    assert [e.data["id"] for e in envelopes] == ["604", "603", "602", "601"]

    # Case 2: start_time stops early on page 1 when 603 < start_time
    calls2 = 0

    def fake_urlopen_start(request, *, timeout):
        nonlocal calls2
        calls2 += 1
        return FakeResponse(json.dumps(pages[calls2 - 1]).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen_start)
    envelopes2 = FxTwitterProvider().fetch_user_posts(
        "44196397",
        username="openai",
        start_time="2026-08-26T10:03:30Z",
        max_pages=3,
    )
    assert calls2 == 1
    assert [e.data["id"] for e in envelopes2] == ["604"]


# ---------------------------------------------------------------------------
# 4. RssXProvider — SSRF, XXE, RSS 2.0, Atom
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_template",
    [
        "",
        "https://rss.example.com/static.xml",
        "https://{username}.evil.com/feed.xml",
        "https://user:pass@rss.example.com/{username}/rss",
        "https://rss.example.com/{username}/rss#frag",
        "file:///etc/{username}",
        "ftp://rss.example.com/{username}",
        "https://rss.example.com/{username}\r\nX-Inject: 1",
        "https://rss.example.com/{username} space",
        "https://evil.com\\@{username}/rss",
    ],
)
def test_rss_provider_rejects_unsafe_url_template(bad_template: str) -> None:
    with pytest.raises(ValueError):
        RssXProvider(url_template=bad_template)


@pytest.mark.parametrize(
    "bad_username",
    [
        "",
        "../etc/passwd",
        "foo@evil.com",
        "foo/bar",
        "foo?bar=1",
        "foo#bar",
        "foo bar",
        "a" * 16,
    ],
)
def test_rss_provider_rejects_invalid_username_before_network(monkeypatch, bad_username: str) -> None:
    def fail_urlopen(*_a, **_kw):
        raise AssertionError("network must not be called for invalid username")

    monkeypatch.setattr("apps.x_providers.urlopen", fail_urlopen)
    provider = RssXProvider(url_template="https://rss.example.com/{username}/rss")
    with pytest.raises(ValueError):
        provider.lookup_user(bad_username)
    with pytest.raises(ValueError):
        provider.fetch_user_posts("rss:openai", username=bad_username)


@pytest.mark.parametrize(
    "xxe_payload",
    [
        b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel><title>&xxe;</title></channel></rss>',
        b'<?xml version="1.0"?><!dOcTyPe rss SYSTEM "http://169.254.169.254/latest/meta-data"><rss><channel/></rss>',
        b'<?xml version="1.0"?><!ENTITY xxe SYSTEM "http://evil.example/dtd"><rss><channel/></rss>',
        b'<?xml version="1.0"?><!   DOCTYPE foo><rss><channel/></rss>',
        '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE foo><rss><channel/></rss>'.encode("utf-16"),
    ],
)
def test_rss_provider_rejects_xxe_doctype_and_entity_payloads(monkeypatch, xxe_payload: bytes) -> None:
    events: list[tuple[str, int | None]] = []
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(xxe_payload))
    provider = RssXProvider(
        url_template="https://rss.example.com/{username}/feed.xml",
        observer=lambda event, status=None: events.append((event, status)),
    )
    with pytest.raises(XApiError) as exc_info:
        provider.lookup_user("openai")
    assert exc_info.value.status_code is None
    assert exc_info.value.title == "invalid_response"
    assert ("invalid_response", None) in events


def test_rss_provider_parses_rss2_lookup_and_posts(monkeypatch) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel>
    <title>OpenAI (@OpenAI)</title>
    <image>
      <url>http://pbs.twimg.com/profile_images/999/avatar_normal.jpg</url>
    </image>
    <item>
      <title>New release &amp; details</title>
      <link>https://x.com/openai/status/2005</link>
      <guid>https://x.com/openai/status/2005</guid>
      <pubDate>Wed, 26 Aug 2026 10:05:00 +0000</pubDate>
      <description><![CDATA[
        <p>Hello &amp; welcome!<br/>Line 2 &quot;quoted&quot;.</p>
        <img src="https://pbs.twimg.com/profile_images/999/avatar_normal.jpg" alt="avatar" />
        <img src="https://pbs.twimg.com/media/img1?format=webp&amp;name=large" alt="Chart" />
        <img src="https://evil.example.com/tracker.png" />
      ]]></description>
      <enclosure url="https://pbs.twimg.com/media/img2.jpg" type="image/jpeg" />
      <media:group>
        <media:content url="https://video.twimg.com/ext_tw_video/2005/vid.mp4" type="video/mp4" width="1280" height="720">caption</media:content>
        <media:thumbnail url="https://pbs.twimg.com/ext_tw_video_thumb/2005/thumb.jpg" />
      </media:group>
    </item>
    <item>
      <title>RT @partner: Shared news</title>
      <link>https://twitter.com/openai/status/2004</link>
      <pubDate>Wed, 26 Aug 2026 10:04:00 +0000</pubDate>
      <description><![CDATA[RT @partner: Shared news]]></description>
    </item>
    <item>
      <title>R to @someone: Thanks for the feedback</title>
      <link>https://x.com/openai/status/2003</link>
      <pubDate>Wed, 26 Aug 2026 10:03:00 +0000</pubDate>
      <description><![CDATA[Replying to @someone Thanks!]]></description>
    </item>
    <item>
      <title>Older post filtered by since_id</title>
      <link>https://x.com/openai/status/2000</link>
      <pubDate>Wed, 26 Aug 2026 10:00:00 +0000</pubDate>
      <description>Old post</description>
    </item>
  </channel>
</rss>"""

    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(rss_xml))
    provider = RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml")
    assert provider.provider_name == "rss"
    assert provider.supports_stream is False
    assert isinstance(provider, XSourceProvider)

    user = provider.lookup_user("OpenAI")
    assert user == XUser(
        id="rss:openai",
        username="openai",
        name="OpenAI (@OpenAI)",
        profile_image_url="https://pbs.twimg.com/profile_images/999/avatar_normal.jpg",
    )

    posts = provider.fetch_user_posts("44196397", username="OpenAI", since_id="2000")
    assert [p.data["id"] for p in posts] == ["2005", "2004", "2003"]

    p5 = posts[0]
    assert p5.data["author_id"] == "44196397"
    assert p5.data["created_at"] == "2026-08-26T10:05:00Z"
    assert "Hello & welcome!" in p5.data["text"]
    assert 'Line 2 "quoted".' in p5.data["text"]
    assert "<p>" not in p5.data["text"]
    media_urls = [m["url"] for m in p5.includes["media"]]
    assert "https://evil.example.com/tracker.png" not in media_urls
    assert "https://pbs.twimg.com/profile_images/999/avatar_normal.jpg" not in media_urls
    assert any("pbs.twimg.com/media/img1" in u and "format=jpg" in u for u in media_urls)
    assert "https://pbs.twimg.com/media/img2.jpg" in media_urls
    assert "https://video.twimg.com/ext_tw_video/2005/vid.mp4" in media_urls
    assert [m["type"] for m in p5.includes["media"]].count("video") == 1
    assert [m["type"] for m in p5.includes["media"]].count("photo") == 2
    video_item = next(m for m in p5.includes["media"] if m["type"] == "video")
    assert video_item["preview_image_url"] == "https://pbs.twimg.com/ext_tw_video_thumb/2005/thumb.jpg"

    p4 = posts[1]
    assert any(ref["type"] == "retweeted" for ref in p4.data.get("referenced_tweets", []))
    p3 = posts[2]
    assert any(ref["type"] == "replied_to" for ref in p3.data.get("referenced_tweets", []))


def test_rss_provider_parses_atom_and_handles_404_and_start_time(monkeypatch) -> None:
    atom_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Anthropic</title>
  <icon>https://evil.example.com/not-twimg.png</icon>
  <entry>
    <id>https://x.com/anthropicai/status/3002</id>
    <title>New Atom Post</title>
    <link rel="alternate" href="https://x.com/anthropicai/status/3002" />
    <published>2026-08-26T12:00:00Z</published>
    <content type="html">&lt;p&gt;Atom body &amp;amp; gif&lt;/p&gt;&lt;video poster=&quot;https://pbs.twimg.com/tweet_video_thumb/g1.jpg&quot;&gt;&lt;source src=&quot;https://video.twimg.com/tweet_video/g1.mp4&quot; type=&quot;video/mp4&quot;/&gt;&lt;/video&gt;</content>
  </entry>
  <entry>
    <id>https://x.com/anthropicai/status/3001</id>
    <title>Old Atom Post</title>
    <link rel="alternate" href="https://x.com/anthropicai/status/3001" />
    <published>2026-08-26T11:00:00Z</published>
    <content type="text">Earlier entry</content>
  </entry>
</feed>"""

    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(atom_xml))
    provider = RssXProvider(url_template="http://rss-bridge.internal:8080/twitter?user={username}")

    user = provider.lookup_user("AnthropicAI")
    assert user == XUser(
        id="rss:anthropicai",
        username="anthropicai",
        name="Anthropic",
        profile_image_url=None,
    )

    posts = provider.fetch_user_posts("rss:anthropicai", start_time="2026-08-26T11:30:00Z")
    assert len(posts) == 1
    assert posts[0].data["id"] == "3002"
    assert posts[0].data["author_id"] == "rss:anthropicai"
    assert "Atom body & gif" in posts[0].data["text"]
    assert posts[0].includes["media"][0]["type"] == "animated_gif"
    assert posts[0].includes["media"][0]["url"] == "https://video.twimg.com/tweet_video/g1.mp4"
    assert posts[0].includes["media"][0]["preview_image_url"] == "https://pbs.twimg.com/tweet_video_thumb/g1.jpg"

    # 404 -> not_found
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(404)))
    with pytest.raises(XApiError) as exc_404:
        provider.lookup_user("missing")
    assert exc_404.value.status_code == 404
    assert exc_404.value.title == "not_found"


# ---------------------------------------------------------------------------
# 5. FallbackXProvider & build_public_x_provider
# ---------------------------------------------------------------------------


class StubProvider:
    def __init__(self, name: str, *, user_result=None, posts_result=None) -> None:
        self.provider_name = name
        self.supports_stream = False
        self.user_result = user_result
        self.posts_result = posts_result
        self.lookup_calls = 0
        self.fetch_calls = 0

    def lookup_user(self, username: str) -> XUser:
        self.lookup_calls += 1
        if isinstance(self.user_result, Exception):
            raise self.user_result
        return self.user_result

    def fetch_user_posts(self, x_user_id: str, *, username=None, since_id=None, start_time=None, max_pages=3) -> list[XPostEnvelope]:
        self.fetch_calls += 1
        if isinstance(self.posts_result, Exception):
            raise self.posts_result
        return list(self.posts_result)


@pytest.mark.parametrize(
    "recoverable_error",
    [
        XApiError(None, "network_unavailable", "down"),
        XApiError(502, "http_error", "bad gateway"),
        XApiError(503, "http_error", "unavailable"),
        XApiError(429, "rate_limited", "slow down", retry_after=30),
        XApiError(None, "invalid_response", "bad json"),
    ],
)
def test_fallback_provider_falls_back_on_transient_and_upstream_errors(recoverable_error: XApiError) -> None:
    expected_user = XUser(id="rss:openai", username="openai", name="OpenAI")
    expected_posts = [XPostEnvelope(data={"id": "1"}, includes={})]
    primary = StubProvider("fxtwitter", user_result=recoverable_error, posts_result=recoverable_error)
    fallback = StubProvider("rss", user_result=expected_user, posts_result=expected_posts)
    provider = FallbackXProvider(primary, fallback)

    assert provider.provider_name == "fxtwitter"
    assert provider.supports_stream is False
    assert provider.lookup_user("openai") == expected_user
    assert provider.fetch_user_posts("44196397", username="openai", since_id="0") == expected_posts
    assert primary.lookup_calls == 1 and fallback.lookup_calls == 1
    assert primary.fetch_calls == 1 and fallback.fetch_calls == 1


@pytest.mark.parametrize(
    "non_fallback_error",
    [
        XApiError(404, "not_found", "X 用户不存在"),
        XApiError(429, "local_request_limit", "本地 UTC 日请求上限已达到"),
        XApiError(None, "local_budget_unavailable", "本地请求预算暂不可用"),
    ],
)
def test_fallback_provider_does_not_fallback_on_404_or_local_budget_errors(non_fallback_error: XApiError) -> None:
    primary = StubProvider("fxtwitter", user_result=non_fallback_error, posts_result=non_fallback_error)
    fallback = StubProvider("rss", user_result=XUser(id="rss:x", username="x", name="X"), posts_result=[])
    provider = FallbackXProvider(primary, fallback)

    with pytest.raises(XApiError) as exc1:
        provider.lookup_user("openai")
    assert exc1.value is non_fallback_error
    assert fallback.lookup_calls == 0

    with pytest.raises(XApiError) as exc2:
        provider.fetch_user_posts("44196397", username="openai", since_id="0")
    assert exc2.value is non_fallback_error
    assert fallback.fetch_calls == 0


def test_build_public_x_provider_selects_expected_provider() -> None:
    observer = lambda *_a: None
    budget = FakeBudget()

    fx_only = build_public_x_provider(
        SimpleNamespace(
            x_collector_provider="fxtwitter",
            fxtwitter_api_base_url="https://api.fxtwitter.com",
            x_rss_url_template=None,
            x_api_timeout_seconds=12,
        ),
        observer=observer,
        budget=budget,
    )
    assert isinstance(fx_only, FxTwitterProvider)
    assert fx_only.provider_name == "fxtwitter"

    fx_with_fallback = build_public_x_provider(
        SimpleNamespace(
            x_collector_provider="auto",
            fxtwitter_api_base_url="https://api.fxtwitter.com",
            x_rss_url_template="https://rss.example.com/{username}/feed.xml",
            x_api_timeout_seconds=12,
        ),
        observer=observer,
        budget=budget,
    )
    assert isinstance(fx_with_fallback, FallbackXProvider)
    assert fx_with_fallback.provider_name == "fxtwitter"
    assert isinstance(fx_with_fallback.primary, FxTwitterProvider)
    assert isinstance(fx_with_fallback.fallback, RssXProvider)

    rss_default = build_public_x_provider(
        SimpleNamespace(
            x_collector_provider="rss",
            x_rss_url_template=None,
            x_api_timeout_seconds=15,
        ),
        observer=observer,
        budget=budget,
    )
    assert isinstance(rss_default, RssXProvider)
    assert rss_default.provider_name == "rss"
    assert rss_default._url_template == "https://fxtwitter.com/{username}/feed.xml"


# ---------------------------------------------------------------------------
# 6. End-to-end PostIngestor integration (real DB XPost + XPostMedia)
# ---------------------------------------------------------------------------


def test_fxtwitter_envelopes_persist_cleanly_via_post_ingestor(client: TestClient, app, settings, monkeypatch) -> None:
    user = XUser(
        id="44196397",
        username="openai",
        name="OpenAI",
        profile_image_url="https://pbs.twimg.com/profile_images/1/a_normal.jpg",
    )
    _, _, source = _activate_source(client, app, settings, telegram_id=71001, user=user)

    fx_payload = {
        "code": 200,
        "statuses": [
            {
                "id": "9001",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "Photo + video launch https://t.co/media9001",
                "raw_text": {
                    "text": "Photo + video launch https://t.co/media9001",
                    "facets": [{"type": "media", "original": "https://t.co/media9001"}],
                },
                "created_timestamp": 1787738400,
                "media": {
                    "all": [
                        {
                            "type": "photo",
                            "url": "https://pbs.twimg.com/media/launch1?format=webp&name=large",
                            "width": 1200,
                            "height": 900,
                            "altText": "Launch graphic",
                        },
                        {
                            "type": "video",
                            "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/9001/thumb.jpg",
                            "width": 1920,
                            "height": 1080,
                            "formats": [
                                {"url": "https://video.twimg.com/ext_tw_video/9001/low.mp4", "container": "mp4", "bitrate": 400000},
                                {"url": "https://video.twimg.com/ext_tw_video/9001/high.mp4", "container": "mp4", "bitrate": 2500000},
                            ],
                        },
                        {
                            "type": "gif",
                            "url": "https://video.twimg.com/tweet_video/9001.mp4",
                            "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/9001.jpg",
                        },
                    ]
                },
            },
            {
                "id": "9002",
                "author": {"id": "77777", "screen_name": "other"},
                "retweeted_by": {"id": "44196397", "screen_name": "openai"},
                "text": "RT @other: Partner release",
                "created_timestamp": 1787738460,
            },
            {
                "id": "9003",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "@someone reply with quote",
                "created_timestamp": 1787738520,
                "replying_to_status": "8001",
                "quote": {"id": "8002"},
            },
        ],
    }
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(json.dumps(fx_payload).encode()))

    envelopes = FxTwitterProvider().fetch_user_posts("44196397", username="openai", since_id="9000")
    assert len(envelopes) == 3

    ingestor = PostIngestor()
    with app.state.database.session_factory() as db:
        for env in envelopes:
            result = ingestor.persist(db, env, source_id=source["id"])
            assert result.created is True
            assert len(result.delivery_task_ids) == 1

        post = db.scalar(select(XPost).where(XPost.x_post_id == "9001"))
        assert post is not None
        assert post.author_x_user_id == "44196397"
        assert post.media_short_urls == ["https://t.co/media9001"]
        assert post.x_created_at.replace(tzinfo=timezone.utc) == datetime(2026, 8, 26, 10, 0, 0, tzinfo=timezone.utc)

        media_rows = list(db.scalars(select(XPostMedia).where(XPostMedia.post_id == post.id).order_by(XPostMedia.position)))
        assert len(media_rows) == 3
        assert media_rows[0].media_type == "photo"
        assert media_rows[0].alt_text == "Launch graphic"
        assert media_rows[1].media_type == "video"
        assert media_rows[1].url == "https://video.twimg.com/ext_tw_video/9001/high.mp4"
        assert media_rows[1].preview_image_url == "https://pbs.twimg.com/ext_tw_video_thumb/9001/thumb.jpg"
        assert media_rows[2].media_type == "animated_gif"
        assert media_rows[2].url == "https://video.twimg.com/tweet_video/9001.mp4"
        for row in media_rows:
            assert row.url is not None
            validate_worker_media_url(row.url)

        from apps.post_content import public_post_id
        repost = db.scalars(select(XPost).where(XPost.is_repost.is_(True), XPost.author_x_user_id == "44196397")).one()
        assert repost.x_source_id == source["id"]
        assert public_post_id(repost.x_post_id) == "9002"
        assert repost.x_post_id != "9002"  # the original's public ID remains available to its owner

        reply_quote = db.scalar(select(XPost).where(XPost.x_post_id == "9003"))
        assert reply_quote is not None and reply_quote.is_reply is True and reply_quote.is_quote is True


def test_rss_envelopes_persist_cleanly_via_post_ingestor(client: TestClient, app, settings, monkeypatch) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>OpenAI</title>
    <image><url>https://pbs.twimg.com/profile_images/2/icon_normal.jpg</url></image>
    <item>
      <title>RSS post</title>
      <link>https://x.com/openai/status/9101</link>
      <pubDate>Wed, 26 Aug 2026 11:00:00 +0000</pubDate>
      <description><![CDATA[<p>From RSS feed</p><img src="https://pbs.twimg.com/media/rss_photo.jpg" alt="RSS img"/>]]></description>
    </item>
  </channel>
</rss>"""

    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(rss_xml))
    provider = RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml")
    user = provider.lookup_user("openai")
    _, _, source = _activate_source(client, app, settings, telegram_id=71002, user=user)

    envelopes = provider.fetch_user_posts(user.id, username="openai", since_id="9100")
    assert len(envelopes) == 1

    ingestor = PostIngestor()
    with app.state.database.session_factory() as db:
        result = ingestor.persist(db, envelopes[0], source_id=source["id"])
        assert result.created is True
        assert len(result.delivery_task_ids) == 1

        post = db.scalar(select(XPost).where(XPost.x_post_id == "9101"))
        assert post is not None
        assert post.author_x_user_id == "rss:openai"
        assert post.text == "From RSS feed"
        media_rows = list(db.scalars(select(XPostMedia).where(XPostMedia.post_id == post.id)))
        assert len(media_rows) == 1
        assert media_rows[0].media_type == "photo"
        assert media_rows[0].url == "https://pbs.twimg.com/media/rss_photo.jpg"
        validate_worker_media_url(media_rows[0].url)


# ---------------------------------------------------------------------------
# 7. Wave 2: Adversarial Security Hardening (SSRF, Header Injection,
#    XML/JSON Bombs, ReDoS, Zip Bomb, Slowloris) & Connection Pool Reuse
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_base_url",
    [
        "https://api.fxtwitter.com:0",
        "https://api.fxtwitter.com:70000",
        "https://169.254.169.254",
        "https://[::ffff:169.254.169.254]",
        "https://[fe80::1%25eth0]",
        "https://[fe80::1]",
        "https://0.0.0.0",
        "https://[::]",
        "https://127.0.0.1",
        "https://[::1]",
        "https://localhost",
        "https://api.localhost",
        "https://metadata.google.internal",
        "https://api.fxtwitter.com/a/../b",
        "https://api.fxtwitter.com/./v2",
        "https://api.fxtwitter.com\u2028",
        "https://api.fxtwitter.com\u3002evil.com",
    ],
)
def test_fxtwitter_rejects_ssrf_ipv6_metadata_dot_and_non_ascii_base_url(bad_base_url: str) -> None:
    with pytest.raises(ValueError):
        FxTwitterProvider(base_url=bad_base_url)


@pytest.mark.parametrize(
    "bad_template",
    [
        "https://169.254.169.254/{username}/feed.xml",
        "http://[::ffff:169.254.169.254]/{username}/feed.xml",
        "http://[fe80::1%25en0]/{username}/feed.xml",
        "http://[fe80::1]/{username}/feed.xml",
        "http://0.0.0.0/{username}/feed.xml",
        "http://[::]/{username}/feed.xml",
        "http://metadata.google.internal/{username}",
        "https://rss.example.com:0/{username}",
        "https://rss.example.com:99999/{username}",
        "https://rss.example.com/{username}\u2028",
        "https://rss.example.com/a/../{username}",
    ],
)
def test_rss_provider_rejects_ssrf_ipv6_metadata_and_port_variants(bad_template: str) -> None:
    with pytest.raises(ValueError):
        RssXProvider(url_template=bad_template)


def test_providers_accept_valid_public_ipv6_literal_url() -> None:
    fx = FxTwitterProvider(base_url="https://[2606:4700::1]:8443")
    assert fx._base_url == "https://[2606:4700::1]:8443"
    rss = RssXProvider(url_template="https://[2606:4700::1]/{username}/feed.xml")
    assert rss._build_feed_url("openai") == "https://[2606:4700::1]/openai/feed.xml"


@pytest.mark.parametrize(
    "bad_ua",
    [
        "",
        "   ",
        "RelayDesk/0.6\r\nX-Injected: evil",
        "RelayDesk/0.6\nEvil: 1",
        "RelayDesk/0.6\x00null",
        "RelayDesk/0.6\x7fdel",
        "RelayDesk/0.6\u2028line-sep",
        "A" * 257,
    ],
)
def test_providers_reject_unsafe_user_agent_header_injection(bad_ua: str) -> None:
    with pytest.raises(ValueError):
        FxTwitterProvider(user_agent=bad_ua)
    with pytest.raises(ValueError):
        RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml", user_agent=bad_ua)


def test_rss_provider_rejects_deeply_nested_and_element_bomb_xml(monkeypatch) -> None:
    deep_xml = b"<rss><channel>" + b"<a>" * 120 + b"x" + b"</a>" * 120 + b"</channel></rss>"
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(deep_xml))
    provider = RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml")
    with pytest.raises(XApiError) as exc_depth:
        provider.lookup_user("openai")
    assert exc_depth.value.status_code is None
    assert exc_depth.value.title == "invalid_response"

    many_elements_xml = b"<rss><channel>" + b"<x/>" * 25000 + b"</channel></rss>"
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(many_elements_xml))
    with pytest.raises(XApiError) as exc_count:
        provider.lookup_user("openai")
    assert exc_count.value.status_code is None
    assert exc_count.value.title == "invalid_response"


def test_fxtwitter_rejects_deeply_nested_json_bomb(monkeypatch) -> None:
    deep_json = b"[" * 5000 + b"]" * 5000
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(deep_json))
    provider = FxTwitterProvider()
    with pytest.raises(XApiError) as exc_info:
        provider.lookup_user("openai")
    assert exc_info.value.status_code is None
    assert exc_info.value.title == "invalid_response"


def test_rss_and_fxtwitter_regexes_and_html_cleaning_are_redos_resistant(monkeypatch) -> None:
    from apps.x_providers import REPLY_PREFIX_RE, RT_PREFIX_RE, XXE_FORBIDDEN_TEXT_RE, _RssHtmlExtractor

    start = time.monotonic()
    assert RT_PREFIX_RE.match("RT" + " " * 100_000 + "x") is None
    assert REPLY_PREFIX_RE.match("R to" + " " * 100_000 + "x") is None
    assert XXE_FORBIDDEN_TEXT_RE.search("<!" + " " * 100_000 + "x") is None

    extractor = _RssHtmlExtractor()
    extractor.feed("<div>" * 4000 + "hello &amp; world" + "</div>" * 4000 + "<" * 20_000)
    extractor.close()
    assert "hello & world" in extractor.cleaned_text()
    elapsed = time.monotonic() - start
    assert elapsed < 0.5


def test_rss_html_quote_div_closes_cleanly_without_misclassifying_following_links(monkeypatch) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>OpenAI</title>
    <item>
      <title>Post with link</title>
      <link>https://x.com/openai/status/5500</link>
      <pubDate>Wed, 26 Aug 2026 10:00:00 +0000</pubDate>
      <description><![CDATA[
        <div class="quote">Empty quote box</div>
        <p>Regular link <a href="https://x.com/other/status/4444">see thread</a></p>
      ]]></description>
    </item>
  </channel>
</rss>"""
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(rss_xml))
    posts = RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml").fetch_user_posts(
        "rss:openai", username="openai"
    )
    assert len(posts) == 1
    assert "referenced_tweets" not in posts[0].data


def test_gzip_response_decompresses_and_blocks_zip_bomb(monkeypatch) -> None:
    class HeaderResponse(FakeResponse):
        def __init__(self, data: bytes, headers: dict[str, str]) -> None:
            super().__init__(data)
            self.headers = headers

    valid_payload = json.dumps(
        {"code": 200, "user": {"id": "44196397", "screen_name": "openai", "name": "OpenAI"}}
    ).encode()
    gz_valid = gzip.compress(valid_payload)
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: HeaderResponse(gz_valid, {"Content-Encoding": "gzip"}),
    )
    user = FxTwitterProvider().lookup_user("openai")
    assert user.id == "44196397"

    # Zip bomb: tiny compressed payload (~10KB) expanding to 9MB (> 8MB cap)
    bomb_bytes = gzip.compress(b"{" + b" " * (9 * 1024 * 1024) + b"}")
    assert len(bomb_bytes) < 200_000
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: HeaderResponse(bomb_bytes, {"Content-Encoding": "gzip"}),
    )
    with pytest.raises(XApiError) as exc_bomb:
        FxTwitterProvider().lookup_user("openai")
    assert exc_bomb.value.status_code is None
    assert exc_bomb.value.title == "invalid_response"


def test_slowloris_deadline_tightens_socket_timeout_per_chunk(monkeypatch) -> None:
    observed_timeouts: list[float] = []

    class SlowResponse:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self._calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def set_socket_timeout(self, timeout: float) -> None:
            observed_timeouts.append(timeout)

        def read1(self, _size: int) -> bytes:
            self._calls += 1
            if self._calls == 1:
                return b'{"code": 200,'
            raise TimeoutError("deadline tightened")

    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: SlowResponse())
    with pytest.raises(XApiError) as exc_info:
        FxTwitterProvider(timeout_seconds=5).lookup_user("openai")
    assert exc_info.value.status_code is None
    assert exc_info.value.title == "network_unavailable"
    assert len(observed_timeouts) >= 2
    assert all(0 < t <= 5.0 for t in observed_timeouts)


def test_safe_http_connection_pool_reuses_tls_connections_blocks_redirects_and_retries_stale(monkeypatch) -> None:
    from apps.x_providers import _SafeHttpConnectionPool

    created_connections: list["FakeConn"] = []

    class FakeHttpResp:
        def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None, will_close: bool = False):
            self.status = status
            self.reason = "OK" if status == 200 else "ERR"
            self._buf = BytesIO(body)
            self.headers = headers or {}
            self.will_close = will_close

        def read1(self, n: int = -1) -> bytes:
            return self._buf.read1(n)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def close(self) -> None:
            self._buf.close()

    class FakeSock:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, value: float) -> None:
            self.timeouts.append(value)

    class FakeConn:
        def __init__(self, host: str, port: int, timeout: float, context: ssl.SSLContext | None = None):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.context = context
            self.sock = FakeSock()
            self.closed = False
            self.requests: list[tuple[str, str, dict[str, str]]] = []
            self._script: list[object] = []
            created_connections.append(self)

        def request(self, method: str, target: str, headers: dict[str, str]):
            self.requests.append((method, target, headers))

        def getresponse(self):
            outcome = self._script.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def close(self) -> None:
            self.closed = True

    scripts: list[list[object]] = [
        # First connection: serves 2 keep-alive requests, then goes stale on 3rd
        [
            FakeHttpResp(200, b'{"ok":1}'),
            FakeHttpResp(200, b'{"ok":2}'),
            http.client.RemoteDisconnected("peer closed idle keep-alive"),
        ],
        # Second connection (opened after stale retry): serves 200 then 302 redirect
        [
            FakeHttpResp(200, b'{"ok":3}'),
            FakeHttpResp(302, b"", headers={"Location": "http://169.254.169.254/"}),
        ],
    ]

    def factory(scheme: str, host: str, port: int, timeout: float, context: ssl.SSLContext | None):
        assert scheme == "https"
        assert context is not None
        assert context.check_hostname is True
        assert context.verify_mode == ssl.CERT_REQUIRED
        conn = FakeConn(host, port, timeout, context)
        conn._script = scripts.pop(0)
        return conn

    pool = _SafeHttpConnectionPool(connection_factory=factory)
    req = Request("https://api.fxtwitter.com/2/profile/openai", headers={"Accept": "application/json"}, method="GET")

    # Request 1 opens connection #1
    with pool.open(req, timeout=10) as r1:
        assert r1.read() == b'{"ok":1}'
    assert len(created_connections) == 1
    assert created_connections[0].closed is False

    # Request 2 reuses connection #1 (zero extra TCP/TLS handshake!)
    with pool.open(req, timeout=10) as r2:
        assert r2.read() == b'{"ok":2}'
    assert len(created_connections) == 1

    # Request 3 hits stale RemoteDisconnected on conn #1, transparently opens conn #2 once
    with pool.open(req, timeout=10) as r3:
        assert r3.read() == b'{"ok":3}'
    assert len(created_connections) == 2
    assert created_connections[0].closed is True

    # Request 4 receives 302 -> MUST NOT follow redirect, raises HTTPError(302), closes conn #2
    with pytest.raises(HTTPError) as exc_redir:
        pool.open(req, timeout=10)
    assert exc_redir.value.code == 302
    assert created_connections[1].closed is True
    pool.close_all()


def test_fxtwitter_early_stop_skips_parsing_items_after_boundary_on_same_page(monkeypatch) -> None:
    parsed_dates: list[object] = []
    from apps import x_providers

    original_parse = x_providers._parse_datetime

    def spy_parse(value):
        parsed_dates.append(value)
        return original_parse(value)

    monkeypatch.setattr(x_providers, "_parse_datetime", spy_parse)
    payload = {
        "code": 200,
        "statuses": [
            {"id": "502", "author": {"id": "44196397"}, "text": "new", "created_at": "2026-08-26T10:02:00Z"},
            {"id": "500", "author": {"id": "44196397"}, "text": "boundary", "created_at": "2026-08-26T10:00:00Z"},
            {"id": "499", "author": {"id": "44196397"}, "text": "old1", "created_at": "2026-08-26T09:59:00Z"},
            {"id": "498", "author": {"id": "44196397"}, "text": "old2", "created_at": "2026-08-26T09:58:00Z"},
        ],
        "cursor": {"bottom": "c2"},
    }
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(json.dumps(payload).encode()))
    posts = FxTwitterProvider().fetch_user_posts("44196397", username="openai", since_id="500", max_pages=3)
    assert [p.data["id"] for p in posts] == ["502"]
    # Neither the boundary tweet nor the older tweets below it needed date parsing!
    assert parsed_dates == ["2026-08-26T10:02:00Z"]


# ---------------------------------------------------------------------------
# 8. Security Audit Round 1 (#26) Adversarial Regression Tests (H1, M1, M2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malicious_user",
    [
        {"id": "rss:victim", "screen_name": "openai", "name": "OpenAI"},
        {"id": "../admin", "screen_name": "openai", "name": "OpenAI"},
        {"id": "44196397", "screen_name": "a OR from:victim", "name": "OpenAI"},
        {"id": "44196397", "screen_name": "evil.com/phish#", "name": "OpenAI"},
        {"id": "44196397", "screen_name": "other_handle", "name": "Other"},
    ],
)
def test_fxtwitter_lookup_user_rejects_malicious_id_or_mismatched_screen_name(monkeypatch, malicious_user: dict) -> None:
    events: list[tuple[str, int | None]] = []
    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: FakeResponse(json.dumps({"code": 200, "user": malicious_user}).encode()),
    )
    provider = FxTwitterProvider(observer=lambda event, status=None: events.append((event, status)))
    with pytest.raises(XApiError) as exc_info:
        provider.lookup_user("OpenAI")
    assert exc_info.value.status_code is None
    assert exc_info.value.title == "invalid_response"
    assert ("invalid_response", None) in events


def test_fxtwitter_belongs_to_source_is_fail_closed_when_author_missing(monkeypatch) -> None:
    payload = {
        "code": 200,
        "statuses": [
            {"id": "7003", "text": "No author block at all", "created_at": "2026-08-26T10:03:00Z"},
            {"id": "7002", "author": {}, "text": "Empty author block", "created_at": "2026-08-26T10:02:00Z"},
            {
                "id": "7001",
                "author": {"id": "44196397", "screen_name": "openai"},
                "text": "Verified author post",
                "created_at": "2026-08-26T10:01:00Z",
            },
        ],
    }
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(json.dumps(payload).encode()))
    posts = FxTwitterProvider().fetch_user_posts("44196397", username="openai", since_id="7000")
    assert [p.data["id"] for p in posts] == ["7001"]


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "c" * 1025,
        "cursor\r\nX-Inject: 1",
        "cursor with space",
        "cursor\x00null",
    ],
)
def test_fxtwitter_ignores_oversized_or_control_char_cursor(monkeypatch, bad_cursor: str) -> None:
    calls = 0

    def fake_urlopen(_request, *, timeout):
        nonlocal calls
        calls += 1
        return FakeResponse(
            json.dumps(
                {
                    "code": 200,
                    "statuses": [
                        {
                            "id": "8001",
                            "author": {"id": "44196397", "screen_name": "openai"},
                            "text": "hello",
                            "created_at": "2026-08-26T10:01:00Z",
                        }
                    ],
                    "cursor": {"bottom": bad_cursor},
                }
            ).encode()
        )

    monkeypatch.setattr("apps.x_providers.urlopen", fake_urlopen)
    posts = FxTwitterProvider().fetch_user_posts("44196397", username="openai", since_id="8000", max_pages=3)
    assert [p.data["id"] for p in posts] == ["8001"]
    assert calls == 1


@pytest.mark.parametrize("redirect_code", [301, 302, 303, 307, 308])
def test_real_no_redirect_blocks_all_redirect_status_codes(redirect_code: int) -> None:
    from apps.x_api import NoRedirect
    from apps.x_providers import _SafeHttpConnectionPool

    req = Request("https://api.fxtwitter.com/2/profile/openai", method="GET")
    assert NoRedirect().redirect_request(req, None, redirect_code, "Redirect", {}, "http://169.254.169.254/") is None

    class RedirectResp:
        def __init__(self, code: int) -> None:
            self.status = code
            self.reason = "Redirect"
            self.headers = {"Location": "http://169.254.169.254/"}

        def close(self) -> None:
            pass

    class RedirectConn:
        def __init__(self) -> None:
            self.closed = False

        def request(self, *_a, **_kw) -> None:
            pass

        def getresponse(self):
            return RedirectResp(redirect_code)

        def close(self) -> None:
            self.closed = True

    conn = RedirectConn()
    pool = _SafeHttpConnectionPool(connection_factory=lambda *_a: conn)
    with pytest.raises(HTTPError) as exc_info:
        pool.open(req, timeout=5)
    assert exc_info.value.code == redirect_code
    assert conn.closed is True


def test_http_and_network_errors_do_not_leak_secret_url_in_exception_cause(monkeypatch) -> None:
    secret_url = "https://rss.example.com/openai/feed.xml?key=SUPER_SECRET_TOKEN"
    provider = RssXProvider(url_template="https://rss.example.com/{username}/feed.xml?key=SUPER_SECRET_TOKEN")

    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(500, url=secret_url)),
    )
    with pytest.raises(XApiError) as exc_http:
        provider.lookup_user("openai")
    assert exc_http.value.__cause__ is None
    assert "SUPER_SECRET_TOKEN" not in str(exc_http.value)
    assert "SUPER_SECRET_TOKEN" not in exc_http.value.detail

    monkeypatch.setattr(
        "apps.x_providers.urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(URLError(f"failed connecting to {secret_url}")),
    )
    with pytest.raises(XApiError) as exc_net:
        provider.lookup_user("openai")
    assert exc_net.value.__cause__ is None
    assert "SUPER_SECRET_TOKEN" not in str(exc_net.value)
    assert "SUPER_SECRET_TOKEN" not in exc_net.value.detail


@pytest.mark.parametrize("bad_ip", ["169.254.169.254", "127.0.0.1", "10.0.0.5", "::1", "fe80::1", "::ffff:169.254.169.254"])
def test_dns_rebinding_blocked_for_fxtwitter_and_metadata_blocked_for_rss(bad_ip: str) -> None:
    from apps.x_providers import _SafeHttpConnectionPool

    def fake_resolver(_host, _port, type=0):
        family = 30 if ":" in bad_ip else 2
        return [(family, type, 0, "", (bad_ip, 443))]

    pool = _SafeHttpConnectionPool(resolver=fake_resolver)
    fx_req = Request("https://api.fxtwitter.com/2/profile/openai", method="GET")
    setattr(fx_req, "_relaydesk_allow_private_ip", False)
    with pytest.raises(URLError):
        pool.open(fx_req, timeout=5)

    # For RSS: RFC1918 private LAN (10.0.0.5) & loopback (127.0.0.1) are allowed for self-hosted bridges,
    # while metadata / link-local (169.254.169.254, fe80::1, ::ffff:169.254.169.254) MUST be blocked!
    if bad_ip in {"169.254.169.254", "fe80::1", "::ffff:169.254.169.254"}:
        rss_req = Request("http://rss-bridge.internal:8080/openai/feed.xml", method="GET")
        setattr(rss_req, "_relaydesk_allow_private_ip", True)
        with pytest.raises(URLError):
            pool.open(rss_req, timeout=5)


def test_blocked_public_resolution_is_actionable_and_redacted(monkeypatch, caplog):
    from apps.api.app.api.resources import x_lookup_error
    from apps.x_providers import _SafeHttpConnectionPool

    address = "198.18.1.42"
    pool = _SafeHttpConnectionPool(resolver=lambda *args, **kwargs: [(2, 1, 0, "", (address, 443))])
    monkeypatch.setattr("apps.x_providers._HTTP_POOL", pool)
    with pytest.raises(XApiError) as caught:
        FxTwitterProvider().lookup_user("hidden_handle")
    failure = caught.value
    assert failure.title == "address_blocked"
    reason = x_lookup_error(failure, official_api=False)
    assert reason.status_code == 503 and "DNS" in reason.detail
    assert "reason=address_blocked" in caplog.text
    for value in (address, "hidden_handle"):
        assert value not in str(failure) + failure.detail + reason.detail + caplog.text


def test_pinned_https_connection_dials_validated_ip_and_preserves_sni(monkeypatch) -> None:
    import socket as socket_mod
    from apps.x_providers import _PinnedHTTPSConnection

    dialed: list[tuple[str, int]] = []
    wrapped_sni: list[str | None] = []

    class FakeSock:
        def settimeout(self, _t: float) -> None:
            pass

        def connect(self, addr: tuple[str, int]) -> None:
            dialed.append(addr)

        def close(self) -> None:
            pass

    class FakeContext:
        def wrap_socket(self, sock, *, server_hostname: str | None = None):
            wrapped_sni.append(server_hostname)
            return sock

    monkeypatch.setattr(socket_mod, "socket", lambda *_a, **_kw: FakeSock())
    conn = _PinnedHTTPSConnection("api.fxtwitter.com", 443, pinned_ip="104.21.1.1", timeout=5.0, context=FakeContext())
    conn.connect()
    assert dialed == [("104.21.1.1", 443)]
    assert wrapped_sni == ["api.fxtwitter.com"]


def test_fxtwitter_rejects_private_ip_literal_base_url() -> None:
    for private_url in ("https://10.0.0.1", "https://192.168.1.10", "https://172.16.0.2", "https://100.64.0.1"):
        with pytest.raises(ValueError):
            FxTwitterProvider(base_url=private_url)


def test_rss_skips_foreign_handle_non_retweet_item_and_allows_cdata_doctype_text(monkeypatch) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>OpenAI</title>
    <item>
      <title>HTML5 tip</title>
      <link>https://x.com/openai/status/6101</link>
      <pubDate>Wed, 26 Aug 2026 10:01:00 +0000</pubDate>
      <description><![CDATA[<p>Always start pages with &lt;!DOCTYPE html&gt; or <!DOCTYPE html>!</p>]]></description>
    </item>
    <item>
      <title>Injected foreign post without RT marker</title>
      <link>https://x.com/victim_account/status/6102</link>
      <pubDate>Wed, 26 Aug 2026 10:02:00 +0000</pubDate>
      <description>Pretending to be original</description>
    </item>
    <item>
      <title>RT by @openai: Real retweet pointing to original author link</title>
      <link>https://x.com/partner/status/6103</link>
      <pubDate>Wed, 26 Aug 2026 10:03:00 +0000</pubDate>
      <description>RT @partner: Valid retweet</description>
    </item>
    <item>
      <title>Canonical i/web status link</title>
      <link>https://x.com/i/web/status/6104</link>
      <pubDate>Wed, 26 Aug 2026 10:04:00 +0000</pubDate>
      <description>Canonical link</description>
    </item>
  </channel>
</rss>"""
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(rss_xml))
    posts = RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml").fetch_user_posts(
        "rss:openai", username="openai"
    )
    assert [p.data["id"] for p in posts] == ["6101", "6103", "6104"]
    assert "DOCTYPE html" in posts[0].data["text"]
    assert any(r["type"] == "retweeted" for r in posts[1].data.get("referenced_tweets", []))


def test_rss_rejects_deeply_nested_media_group_and_description_xml_and_empty_media_path(monkeypatch) -> None:
    from apps.x_providers import _normalize_twimg_media_url

    assert _normalize_twimg_media_url("https://pbs.twimg.com") is None
    assert _normalize_twimg_media_url("https://pbs.twimg.com/") is None
    assert _normalize_twimg_media_url("https://video.twimg.com/") is None
    assert _normalize_twimg_media_url("https://pbs.twimg.com/media/valid.jpg") == "https://pbs.twimg.com/media/valid.jpg"

    deep_mrss = (
        b'<rss xmlns:media="http://search.yahoo.com/mrss/"><channel><item>'
        b"<link>https://x.com/openai/status/6201</link><pubDate>Wed, 26 Aug 2026 10:00:00 +0000</pubDate>"
        + b"<media:group>" * 70
        + b'<media:content url="https://pbs.twimg.com/media/a.jpg"/>'
        + b"</media:group>" * 70
        + b"</item></channel></rss>"
    )
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(deep_mrss))
    with pytest.raises(XApiError) as exc_mrss:
        RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml").fetch_user_posts("rss:openai", username="openai")
    assert exc_mrss.value.title == "invalid_response"

    deep_desc = (
        b"<rss><channel><item><link>https://x.com/openai/status/6202</link>"
        b"<pubDate>Wed, 26 Aug 2026 10:00:00 +0000</pubDate><description>"
        + b"<div>" * 70
        + b"hi"
        + b"</div>" * 70
        + b"</description></item></channel></rss>"
    )
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *_a, **_kw: FakeResponse(deep_desc))
    with pytest.raises(XApiError) as exc_desc:
        RssXProvider(url_template="https://fxtwitter.com/{username}/feed.xml").fetch_user_posts("rss:openai", username="openai")
    assert exc_desc.value.title == "invalid_response"

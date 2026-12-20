"""Offline coverage of the public Fx v2 and feed adapters and their hand-off to the renderer."""
from __future__ import annotations

import gzip
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.api.app.db import XSource, XSourceStatus
from apps.post_content import normalize_post_content
from apps.runtime_guard import OperationTimeout, deadline
from apps.x_api import XApiError, XPostPage, XUser
from apps.x_providers import (
    FxTwitterProvider,
    RssXProvider,
    _normalize_twimg_media_url,
    build_public_x_provider,
)
from apps.x_sources import apply_verified_user


FEED = "https://feed.example/{username}/rss"
ACTOR = {"id": "123", "screen_name": "alice"}
DATE = "2026-08-26T12:00:00Z"


def fx(post_id="100", **fields):
    return {"id": post_id, "author": ACTOR, "text": "公告", "created_at": DATE, **fields}


def feed(*rows, channel=""):
    return f"<rss><channel>{channel}{''.join(rows)}</channel></rss>".encode()


def row(post_id="100", username="alice", title="公告", more=""):
    return (
        f"<item><title>{title}</title><link>https://x.com/{username}/status/{post_id}</link>"
        f"<pubDate>{DATE}</pubDate>{more}</item>"
    )


def stub(monkeypatch, *responses):
    queue = iter(responses)
    requests = []

    def open_response(request, *, timeout):
        requests.append((request.full_url, timeout))
        body = next(queue)
        if isinstance(body, int):
            headers = {"Retry-After": "34"} if body == 429 else {}
            raise HTTPError(request.full_url, body, "fake", headers, BytesIO())
        return BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())

    monkeypatch.setattr("apps.x_providers.urlopen", open_response)
    return requests


def test_fx_v2_thread_reply_quote_and_poll(monkeypatch):
    quote = fx("90", author={"id": "765", "screen_name": "bob"}, text="原文")
    post = fx(
        replying_to={"screen_name": "chris", "status": "89"},
        quote=quote,
        poll={"choices": [{"label": "甲", "count": 0}, "malformed", {"label": "乙", "count": 5}],
              "ends_at": "2020-01-01T00:00:00Z"},
    )
    calls = stub(monkeypatch, {"results": [{"type": "thread", "statuses": [post, quote]}, post]})
    posts = FxTwitterProvider().fetch_user_posts("123", username="Alice")
    assert parse_qs(urlsplit(calls[0][0]).query) == {"with_replies": ["1"]}
    assert [e.data["id"] for e in posts] == ["100"]
    assert posts[0].data["referenced_tweets"] == [
        {"type": "replied_to", "id": "89"}, {"type": "quoted", "id": "90"},
    ]
    text = normalize_post_content(posts[0]).text
    for fragment in ("回复 @chris", "引用 @bob", "原文", "甲 · 0 票", "乙 · 5 票", "已结束",
                     "https://x.com/i/web/status/100", "https://x.com/i/web/status/90"):
        assert fragment in text


def test_fx_unknown_attachment_community_and_subscription_privacy(monkeypatch, caplog):
    post = fx(text="", media={"audio": [{"url": "https://example.com/private"}]},
              paid_partnership=True, community_id="8123")
    hidden = fx("99", text="付费全文", subscribers_only=True)
    stub(monkeypatch, {"results": [post, hidden]})
    first, second = FxTwitterProvider().fetch_user_posts("123", username="alice")
    public = normalize_post_content(first)
    assert "付费合作" in public.text and "/communities/8123" in public.text
    assert public.text.endswith("/status/100") and not public.media
    assert "unsupported_attachment" in caplog.text and "private" not in caplog.text + public.text
    private = normalize_post_content(second)
    assert private.restricted and "付费全文" not in private.text


def test_fx_community_note_preserves_attribution_and_visibility(monkeypatch, caplog):
    note = {"text": "  核对过的补充说明\0 https://example.org/context  ", "facets": []}
    rows = [
        fx("109", community_note=note),
        fx("108", quote=fx("80", text="引文", community_note=note)),
        fx("107", community_note=note, subscribers_only=True),
        fx("106", community_note=note, possibly_sensitive=True),
        fx("105", community_note={"text": 23}),
        fx("104", community_note={"text": "注" * 5200}),
    ]
    stub(monkeypatch, {"results": rows})
    posts = [normalize_post_content(p) for p in FxTwitterProvider().fetch_user_posts("123", username="alice")]
    visible = "社区注释\n核对过的补充说明 https://example.org/context"
    assert posts[0].text == "公告\n\n" + visible
    assert "引文\n\n" + visible in posts[1].text
    for post in posts[2:4]:
        assert post.restricted and "补充说明" not in post.text and "example.org" not in post.text
    assert posts[4].text == "公告"
    assert posts[5].text.count("注") < 4200 and posts[5].text.endswith("/status/104")
    assert "community_note_limit" in caplog.text and "注注" not in caplog.text


@pytest.mark.parametrize("part", [
    {"audio": [{"url": "https://example.org/private"}]},
    {"all": [{"type": "future_type", "url": "https://example.org/private"}]},
    {"videos": [{"type": "video", "url": "https://video.twimg.com/private.m3u8"}]},
    {"all": ["private"]},
])
def test_fx_mix_keeps_photos_and_reports_unusable_attachments(monkeypatch, caplog, part):
    photo = {"type": "photo", "url": "https://pbs.twimg.com/media/ok.jpg"}
    stub(monkeypatch, {"results": [
        fx("61", media={"photos": [photo], **part}),
        fx("62", media={"all": [photo], "photos": [photo]}),
    ]})
    damaged, normal = [
        normalize_post_content(p) for p in FxTwitterProvider().fetch_user_posts("123", username="alice")
    ]
    assert [item["url"] for item in damaged.media] == [photo["url"]]
    assert damaged.text.endswith("/status/61") and "private" not in damaged.text + caplog.text
    assert "unsupported_attachment" in caplog.text
    assert len(normal.media) == 1 and normal.text == "公告"


@pytest.mark.parametrize("restriction", [{"protected": True}, {"author": {**ACTOR, "withheld": {"country_codes": ["ZZ"]}}}])
def test_fx_nested_restriction_cannot_leak_in_repost_or_comment(monkeypatch, restriction):
    original = fx("70", text="保密", community_note={"text": "保密注释"}, **restriction)
    stub(monkeypatch, {"results": [
        fx("101", text="保密的转帖预览", retweet=original),
        fx("102", text="评论", quote=original),
    ]})
    repost, comment = [normalize_post_content(p) for p in FxTwitterProvider().fetch_user_posts("123", username="alice")]
    assert repost.restricted and "保密" not in repost.text
    assert "评论" in comment.text and "保密" not in comment.text


def test_fx_reposts_keep_original_author_and_nested_media_isolated(monkeypatch):
    original = fx("90", author={"id": "765", "screen_name": "bob"}, text="原帖",
                  media={"all": [{"type": "photo", "url": "https://pbs.twimg.com/media/x.jpg", "media_key": "3_a"}]})
    posts = [
        {**original, "reposted_by": {"screen_name": "alice"}},
        fx("91", reposted_by={"id": "456", "screen_name": "chris"}),
        fx("92", author={"id": "123", "screen_name": "bob"}),
        fx("93", retweet=original, text="RT @bob: preview"),
        fx("94", quote=original, media={"photos": [{"url": "https://pbs.twimg.com/media/y.jpg", "media_key": "3_a"}]}),
        fx("95", retweet={**original, "author": {"protected": True}}, text="不可直接公开的转帖"),
    ]
    stub(monkeypatch, {"results": posts})
    batch = FxTwitterProvider().fetch_user_posts("123", username="alice")
    assert [e.data["id"] for e in batch] == ["90", "93", "94", "95"]
    assert batch[0].data["author_id"] == "123"
    assert batch[0].data["repost_uses_original_id"] is True
    assert "转帖 @bob" in normalize_post_content(batch[0]).text
    nested = normalize_post_content(batch[1])
    assert "原帖" in nested.text and "preview" not in nested.text
    assert [m["url"] for m in nested.media] == ["https://pbs.twimg.com/media/x.jpg"]
    assert [m["url"] for m in normalize_post_content(batch[2]).media] == ["https://pbs.twimg.com/media/y.jpg"]
    assert normalize_post_content(batch[3]).restricted


def test_fx_article_card_links_and_partial_mixed_media(monkeypatch):
    pic = "https://pbs.twimg.com/media/sample.jpg"
    image = {"media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg"}}
    post = fx(
        text="预览",
        note_tweet={"text": "长帖正文 https://t.co/s1 https://t.co/t2"},
        article={"title": "标题", "preview_text": "截断", "content": {"blocks": [{"text": "第一段"}, {"text": "第二段"}]},
                 "cover_media": image, "media_entities": [image]},
        media={"all": [{"type": "photo", "url": pic}],
               "photos": [{"url": pic}], "videos": [{"url": "https://video.twimg.com/vid/test.mp4"}],
               "gifs": [{"url": "https://video.twimg.com/tweet_video/sample.mp4"}]},
        entities={"urls": [{"url": "https://t.co/s1", "expanded_url": "https://public.example/a"},
                           {"url": "https://t.co/t2", "media_key": "3_100_0"}]},
        card={"title": "站点", "url": "https://public.example/a", "description": "链接说明"},
    )
    broadcast = fx("101", media={"broadcast": {"title": "活动", "state": "LIVE", "url": "https://x.com/i/broadcasts/demo"}})
    stub(monkeypatch, {"results": [post, broadcast]})
    first, second = FxTwitterProvider().fetch_user_posts("123")
    rendered = normalize_post_content(first)
    assert rendered.media_short_urls == ["https://t.co/t2"]
    assert [m["type"] for m in rendered.media] == ["photo", "video", "animated_gif", "photo"]
    assert "长帖正文" in rendered.text and "第一段\n第二段" in rendered.text and "截断" not in rendered.text
    assert "站点" in rendered.text and "链接说明" in rendered.text
    assert "直播中" in normalize_post_content(second).text


def test_fx_pagination_resumes_after_empty_page_and_out_of_order_items(monkeypatch):
    calls = stub(monkeypatch,
                 {"results": [fx("503"), fx("499"), fx("502")], "cursor": {"bottom": "go+1"}},
                 {"results": [], "cursor": {"bottom": "go+2"}},
                 {"results": [fx("501"), fx("500")], "cursor": {"bottom": "go+3"}})
    provider = FxTwitterProvider()
    first = provider.fetch_user_posts("123", since_id="500", max_pages=2)
    assert isinstance(first, XPostPage) and first.truncated and first.next_token == "go+2"
    assert [item.data["id"] for item in first] == ["503", "502"]
    last = provider.fetch_user_posts("123", since_id="500", pagination_token=first.next_token, return_page=True)
    assert not last.truncated and not last.next_token and [item.data["id"] for item in last] == ["501"]
    assert parse_qs(urlsplit(calls[-1][0]).query) == {"cursor": ["go+2"], "with_replies": ["1"]}


def test_fx_bad_item_and_cycle_leave_redacted_skip(monkeypatch, caplog):
    broken = fx("101", created_at="private-text")
    requests = stub(monkeypatch, {"results": [None, broken, fx("101"), fx("100", referenced_tweets=[{"type": []}])],
                                  "cursor": {"bottom": "private-cursor"}})
    batch = FxTwitterProvider().fetch_user_posts("123", username="alice", return_page=True, pagination_token="private-cursor")
    assert batch.truncated and batch.next_token is None
    assert [p.data["id"] for p in batch] == ["101", "100"]
    assert "invalid_post" in caplog.text and "invalid_cursor" in caplog.text
    assert len(requests) == 1 and "private-" not in caplog.text and "alice" not in caplog.text


def test_old_original_of_new_repost_does_not_end_fresh_timeline(monkeypatch):
    shared = fx("80", author={"id": "321", "screen_name": "bob"}, reposted_by=ACTOR)
    stub(monkeypatch, {"results": [fx("110"), shared], "cursor": {"bottom": "page2"}},
         {"results": [fx("103"), fx("100")]}, feed(row("80", "bob", title="RT by @alice: 转帖"), row("100")))
    batch = FxTwitterProvider().fetch_user_posts("123", username="alice", since_id="100")
    assert [p.data["id"] for p in batch] == ["110", "80", "103"]
    rss = RssXProvider(url_template=FEED).fetch_user_posts("rss:alice", since_id="100")
    assert not rss.truncated and [p.data["id"] for p in rss] == ["80"]


@pytest.mark.parametrize("user_id", ["rss:bob", "name", "", "x" * 500])
def test_invalid_source_is_refused_before_any_network(monkeypatch, user_id):
    calls = stub(monkeypatch)
    for provider in (FxTwitterProvider(), RssXProvider(url_template=FEED)):
        with pytest.raises(ValueError):
            provider.fetch_user_posts(user_id, username="alice")
    assert not calls


def test_verified_source_identity_does_not_change_on_handle_reuse():
    source = XSource(username="alice", display_name="Alice", x_user_id="123", status=XSourceStatus.active)
    for candidate in (XUser("456", "alice", "Other"), XUser("123", "bob", "Other")):
        with pytest.raises(ValueError):
            apply_verified_user(source, candidate)
        assert source.x_user_id == "123" and source.username == "alice" and source.display_name == "Alice"
    apply_verified_user(source, XUser("rss:alice", "Alice", "RSS"))
    assert source.x_user_id == "123" and source.display_name == "RSS"
    source.status = XSourceStatus.disabled
    with pytest.raises(ValueError):
        apply_verified_user(source, XUser("123", "alice", "Alice"))
    assert source.status == XSourceStatus.disabled


def test_atom_xml_body_and_dates(monkeypatch):
    xml = """<?xml version="1.0" encoding="UTF-16"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:thr="http://purl.org/syndication/thread/1.0">
      <entry><id>https://x.com/alice/status/13</id><published>2026-01-01T00:00:00Z</published>
        <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">首句<b>中间</b>末句<br/>
          <a href="https://public.example/url">详情</a><img src="https://pbs.twimg.com/media/x.jpg"/></div></content>
        <thr:in-reply-to href="https://x.com/bob/status/9"/>
      </entry>
      <entry><id>https://x.com/alice/status/12</id><published>2026-01-01T00:00:00Z</published>
        <content type="text">&lt;draft&gt;文本&lt;/draft&gt;</content></entry>
      <entry><id>https://x.com/alice/status/11</id><updated>2026-01-01T00:00:00Z</updated>
        <published>2024-01-01T00:00:00Z</published><title>旧帖</title></entry>
    </feed>"""
    stub(monkeypatch, xml.encode("utf-16"))
    batch = RssXProvider(url_template=FEED).fetch_user_posts("rss:alice", start_time="2025-01-01T00:00:00Z")
    assert len(batch) == 2 and not batch.truncated
    assert batch[0].data["text"] == "首句中间末句\n详情 (https://public.example/url)"
    assert batch[0].data["replying_to"] == "bob"
    assert batch[0].includes["media"][0]["type"] == "photo"
    assert batch[1].data["text"] == "<draft>文本</draft>"


def test_rss_foreign_guids_domains_and_unrelated_retweeters_are_ignored(monkeypatch):
    rows = [
        row("12", "bob", title="RT by @alice: 转载"),
        row("13", "bob", title="RT @bob: 模拟普通标记"),
        row("14", "bob", title="RT by @eve: 其他来源"),
        row("15", more="<guid>https://x.com/alice/status/88</guid>"),
        row("16", more="<guid>https://x.com/bob/status/16</guid>"),
        row("17").replace("x.com", "evil.example"),
        row("18").replace("x.com/", "x.com/?redirect=/"),
        row("19", more="<author>@bob</author>"),
        row("20", more="<description><![CDATA[<p>来自订阅</p>]]></description>"),
        row("21", "i/web"),
    ]
    stub(monkeypatch, feed(*rows), feed(row(), channel="<link>https://x.com/bob</link>"))
    provider = RssXProvider(url_template=FEED)
    batch = provider.fetch_user_posts("rss:alice", since_id="10")
    assert batch.truncated and [p.data["id"] for p in batch] == ["12", "20", "21"]
    assert batch[0].data["repost_uses_original_id"] and batch[0].data["retweeted_from"] == "bob"
    with pytest.raises(XApiError, match="invalid_response"):
        provider.lookup_user("alice")


def test_rss_metadata_only_without_identity_is_not_a_verified_account(monkeypatch):
    stub(monkeypatch, feed(channel="<title>Unknown account</title>"),
         b'<?xml version="1.0" encoding="unsupported"?><rss><channel/></rss>')
    provider = RssXProvider(url_template=FEED)
    for _ in range(2):
        with pytest.raises(XApiError, match="invalid_response"):
            provider.lookup_user("alice")


def test_rss_bad_entry_does_not_block_quote_or_summary_media(monkeypatch, caplog):
    malformed = row("1").replace(DATE, "invalid-date")
    mixed = row("2", more="""
        <content><![CDATA[<img src="https://pbs.twimg.com/media/own.jpg"/>]]></content>
        <description><![CDATA[说明<blockquote><a href="https://x.com/bob/status/500">引用</a>
        <img src="https://pbs.twimg.com/media/quoted.jpg"/></blockquote>]]></description>""")
    stub(monkeypatch, feed(malformed, mixed))
    batch = RssXProvider(url_template=FEED).fetch_user_posts("rss:alice")
    assert "invalid_post" in caplog.text
    assert len(batch) == 1 and "说明" in batch[0].data["text"]
    assert [m["url"] for m in batch[0].includes["media"]] == ["https://pbs.twimg.com/media/own.jpg"]
    assert batch[0].data["referenced_tweets"] == [{"type": "quoted", "id": "500"}]


def test_restricted_account_never_triggers_rss(monkeypatch):
    provider = build_public_x_provider(SimpleNamespace(x_collector_provider="fxtwitter", x_rss_url_template=FEED))
    calls = stub(monkeypatch, {"code": 404, "reason": "suspended"}, {"user": {**ACTOR, "protected": True}})
    for _ in range(2):
        with pytest.raises(XApiError, match="access_denied"):
            provider.lookup_user("alice")
    assert [urlsplit(url).hostname for url, _ in calls] == ["api.fxtwitter.com"] * 2


def test_configured_fallback_verified_404_unavailable_backoff_and_continuation(monkeypatch):
    provider = build_public_x_provider(SimpleNamespace(x_collector_provider="fxtwitter", x_rss_url_template=FEED))
    now = [1000]
    monkeypatch.setattr(provider._limits, "_clock", lambda: now[0])
    calls = stub(monkeypatch, 404, feed(row()), 404, feed(row()), 429, 404, 503)
    assert provider.lookup_user("alice").id == "rss:alice"
    assert provider.fetch_user_posts("123", username="alice", return_page=True)[0].data["id"] == "100"
    with pytest.raises(XApiError) as rate:
        provider.fetch_user_posts("123", username="alice")
    assert rate.value.status_code == 429 and rate.value.retry_after == 34
    now[0] += 33
    with pytest.raises(XApiError) as cooling:
        provider.fetch_user_posts("123", username="alice", pagination_token="resume", return_page=True)
    assert cooling.value.retry_after == 1 and len(calls) == 6
    now[0] += 1
    with pytest.raises(XApiError) as continued:
        provider.fetch_user_posts("123", username="alice", pagination_token="resume", return_page=True)
    assert continued.value.status_code == 503 and len(calls) == 7
    assert not any(urlsplit(url).hostname == "api.x.com" for url, _ in calls)


def test_expired_budget_skips_network_and_caps_timeout(monkeypatch):
    calls = stub(monkeypatch, {"results": [fx()]})
    provider = FxTwitterProvider(timeout_seconds=20)
    with deadline(2):
        assert provider.fetch_user_posts("123")
    assert 0 < calls[0][1] <= 2

    def expired():
        raise OperationTimeout()

    monkeypatch.setattr("apps.x_providers.check_deadline", expired)
    with pytest.raises(OperationTimeout):
        provider.lookup_user("alice")
    assert len(calls) == 1


def test_corrupted_compressed_payload_rejected_and_unsafe_media_never_rewritten(monkeypatch):
    broken = BytesIO(gzip.compress(b'{"results":[]}')[:-4])
    broken.headers = {"Content-Encoding": "gzip"}
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *a, **kw: broken)
    with pytest.raises(XApiError, match="invalid_response"):
        FxTwitterProvider().fetch_user_posts("123")
    assert _normalize_twimg_media_url("http://guest@pbs.twimg.com/media/photo.png") is None

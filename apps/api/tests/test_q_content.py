from __future__ import annotations

from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, Subscription, XPost, XSource
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope
from apps.collector.posts import PostIngestor, subscription_matches
from apps.post_content import (
    normalize_post_content, post_permalink, public_post_id, referenced_types, repost_key,
)
from apps.x_api import XApi, XApiError, XPostEnvelope, XPostPage


def render(data, **includes):
    return normalize_post_content(XPostEnvelope({"id": "500", **data}, includes))


def photo(key):
    return {"media_key": key, "type": "photo", "url": f"https://pbs.twimg.com/media/{key}.jpg"}


@pytest.mark.parametrize("field", ["note_tweet", "note_post"])
def test_note_and_article_long_text_and_entity_pairs(field):
    data = {
        "text": "  原文 https://t.co/short  ", field: {"text": " \t\n"},
        "attachments": {"media_keys": ["a"]},
        "entities": {"urls": [{"url": "https://t.co/short", "media_key": "a"}]},
    }
    result = render(data, media=[photo("a")])
    assert result.text == data["text"]
    assert result.media_short_urls == ["https://t.co/short"]
    data[field] = {"text": "长文" * 160 + " https://t.co/short"}
    data["article"] = {"title": "文章标题", "preview_text": "摘要", "plain_text": "文章全文", "cover_media": "b"}
    result = render(data, media=[photo("b"), photo("a"), photo("unrelated")])
    assert result.text.startswith(data[field]["text"])
    assert "文章标题" in result.text and "文章全文" in result.text and "摘要" not in result.text
    assert not result.media_short_urls and [m["media_key"] for m in result.media] == ["a", "b"]
    assert render({"article": {"title": "文章标题", "preview_text": "摘要"}}).text == "文章\n文章标题\n\n摘要"


def test_poll_is_an_id_matched_static_snapshot():
    poll = {
        "id": "12", "voting_status": "closed", "end_datetime": "2026-01-01T08:00:00+08:00",
        "options": [
            {"position": 3, "label": "丙", "votes": 8}, {"position": 2, "label": "乙"},
            {"position": 1, "label": "甲", "votes": 0},
        ],
    }
    result = render({"attachments": {"poll_ids": ["12"]}}, polls=[
        {"id": "21", "options": [{"label": "无关"}]}, poll,
    ])
    assert "甲 · 0 票\n• 乙\n• 丙 · 8 票" in result.text
    assert "已结束" in result.text and "2026-01-01 00:00 UTC" in result.text
    assert "无关" not in result.text and result.text.endswith("/status/500")
    assert render({"poll": poll}).text == result.text
    missing = render({"attachments": {"poll_ids": ["13"]}}, polls=[poll])
    assert "甲" not in missing.text and missing.text.endswith("/status/500")


def test_quote_and_reply_match_only_linked_parent_posts_and_never_inherit_parent_photos():
    data = {"text": "回复正文", "referenced_posts": [
        {"type": "replied_to", "id": "301"}, {"type": "quoted", "id": "201"}]}
    content = render(data, posts=[
        {"id": "999", "text": "无关"},
        {"id": "201", "text": "被引帖", "attachments": {"media_keys": ["photo"]}},
        {"id": "301", "author_id": "11", "text": "父帖"},
    ], users=[{"id": "11", "username": "writer"}], media=[photo("photo")])
    assert "回复 @writer https://x.com/i/web/status/301\n父帖" in content.text
    assert "引用 https://x.com/i/web/status/201\n被引帖" in content.text
    assert "无关" not in content.text and not content.media
    assert referenced_types(data) == {"replied_to", "quoted"}
    assert referenced_types({"in_reply_to_user_id": "123"}) == {"replied_to"}
    assert referenced_types({"text": "@alice hello"}) == set()
    assert "https://x.com/i/web/status/301" in render(data).text
    rule = Subscription(include_reposts=True, include_replies=False, include_quotes=True)
    assert not subscription_matches(rule, is_repost=False, is_quote=True, is_reply=True)
    assert subscription_matches(rule, is_repost=True, is_quote=True, is_reply=True)


def test_reshare_of_long_quote_keeps_attribution_and_bounds_cycles():
    data = {"text": "RT @alice: 截断", "referenced_tweets": [{"type": "retweeted", "id": "30"}]}
    result = render(data, tweets=[
        {"id": "30", "author_id": "1", "note_tweet": {"text": "完整正文"},
         "attachments": {"media_keys": ["x", "x", "y"]}, "referenced_tweets": [{"type": "quoted", "id": "20"}]},
        {"id": "20", "text": "原文", "referenced_tweets": [{"type": "quoted", "id": "30"}]},
    ], users=[{"id": "1", "username": "alice"}], media=[photo("y"), photo("z"), photo("x")])
    assert "截断" not in result.text and result.text.count("完整正文") == 1 and "原文" in result.text
    assert "转帖 @alice" in result.text
    assert [m["media_key"] for m in result.media] == ["x", "y"]
    assert referenced_types(data) == {"retweeted"}


@pytest.mark.parametrize("hidden", [{"possibly_sensitive": True}, {"withheld": {"country_codes": ["XX"]}}])
def test_restrictions_prevent_body_media_and_repost_preview_leaks(hidden):
    secret = {"text": "正文不可见", "attachments": {"media_keys": ["hidden"]}, "author_id": "9"}
    data = {**secret, **hidden}
    for result in (
        render(data, media=[photo("hidden")]),
        render(secret, users=[{"id": "9", "protected": True}], media=[photo("hidden")]),
        render({**secret, "referenced_tweets": [{"type": "retweeted", "id": "100"}]},
               tweets=[{**data, "id": "100"}], media=[photo("hidden")]),
    ):
        assert result.restricted and "正文不可见" not in result.text and "/status/" in result.text
        assert result.media == result.media_short_urls == []
    quote = render({"text": "仍可见", "referenced_tweets": [{"type": "quoted", "id": "100"}]},
                   tweets=[{**data, "id": "100"}])
    assert "仍可见" in quote.text and "正文不可见" not in quote.text and "/status/100" in quote.text


def test_cards_spaces_and_broadcast_labels_require_real_host_and_do_not_imply_live_status():
    content = render({"text": "链接", "entities": {"urls": [
        {"expanded_url": "https://x.com/i/spaces/abc123"},
        {"expanded_url": "https://twitter.com/i/broadcasts/abc"},
        {"expanded_url": "https://x.com.invalid/i/spaces/fake"},
        {"expanded_url": "https://user@example.org/hidden", "title": "私密"},
        {"expanded_url": "https://example.org/story", "title": "标题", "description": "说明"},
    ]}})
    assert "X Spaces\nhttps://x.com/i/spaces/abc123" in content.text and "X 直播" in content.text
    assert "标题\n说明\nhttps://example.org/story" in content.text
    assert "直播中" not in content.text and "私密" not in content.text and "fake" not in content.text
    assert "电影" in render({"card": {"title": "电影"}}).text
    story = "https://example.org/news"
    linked = render({"entities": {"urls": [{"expanded_url": story}]},
                     "card": {"title": "新闻标题", "description": "新闻简介", "url": story}})
    assert "新闻标题\n新闻简介" in linked.text and linked.text.count(story) == 1


def test_edit_history_validation_and_content_bounds(caplog):
    assert "初版 https://x.com/i/web/status/301" in render({"edit_history_tweet_ids": ["301", "500"]}).text
    for values in (["501", "500"], ["500", "500"], ["bad", "500"], ["301", "302"]):
        assert not render({"edit_history_tweet_ids": values}).text
    keys = [str(i) for i in range(45)]
    result = render({"text": "私密内容" * 40000, "attachments": {"media_keys": keys}}, media=list(map(photo, keys)))
    assert len(result.text) == 120000 and result.text.endswith("/status/500")
    assert len(result.media) == 40 and "私密内容" not in caplog.text
    assert "text_truncated" in caplog.text and "media_limit" in caplog.text


def test_disclosures_community_direct_events_and_repost_spelling():
    disclosure = render({
        "paid_partnership": True, "community_id": "12345",
        "text": "直播链接 https://x.com/i/broadcasts/stream123",
    })
    assert disclosure.text.startswith("作者已标注付费合作")
    assert "社区帖 https://x.com/i/communities/12345" in disclosure.text
    assert "X 直播" in disclosure.text and disclosure.text.count("https://x.com/i/broadcasts/") == 1
    assert not render({"paid_partnership": "false", "community_id": "../12"}).text
    link = {"referenced_posts": [{"type": "reposted", "id": "118"}]}
    assert referenced_types(link) == {"retweeted"}
    assert "转帖" in render(link, posts=[{"id": "118", "text": "原文"}]).text


@pytest.mark.parametrize("flag", ["subscribers_only", "is_subscriber_only", "super_followers_only", "deleted"])
def test_access_flags_and_ambiguous_expansions_fail_closed(flag):
    item = {"text": "不可转发", "author_id": "100", "paid_partnership": True, "community_id": "555"}
    for result in (render({**item, flag: True}),
                   render(item, users=[{"id": "100", "protected": True}, {"id": "100"}])):
        assert result.restricted and result.text.endswith("/status/500")
        assert "不可转发" not in result.text and "付费合作" not in result.text
    result = render({"text": "转帖受限", "referenced_posts": [{"type": "retweeted", "id": "84"}]},
                    tweets=[{"id": "84", "withheld": True}], posts=[{"id": "84", **item}])
    assert result.restricted and "不可转发" not in result.text


@pytest.mark.parametrize("kind", ["audio", "future_type", "video", "missing"])
def test_unsupported_or_missing_attachment_keeps_only_a_safe_link(client, app, settings, kind, caplog):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=99112)
    item = envelope(source["id"], post_id="701")
    item.data.update(text="", attachments={"media_keys": ["one"]})
    item.includes["media"] = [] if kind == "missing" else [{
        "media_key": "one", "type": kind, "url": "https://video.twimg.com/vid/private.m3u8",
    }]
    with app.state.database.session_factory() as db:
        result = PostIngestor().persist(db, item, source_id=source["id"])
        assert len(result.delivery_task_ids) == 1
        post = db.get(XPost, result.post_id)
        assert post.text.endswith("https://x.com/i/web/status/701") and not post.media
        assert "private.m3u8" not in post.text + caplog.text
        assert "stage=post.media" in caplog.text


def test_permalink_does_not_expose_internal_namespace_or_untrusted_username():
    key = repost_key("one", "123")
    assert public_post_id(key) == "123" and key != repost_key("two", "123")
    assert post_permalink("first", key) == "https://x.com/i/web/status/123"
    assert post_permalink("first", "123") == "https://x.com/first/status/123"
    assert post_permalink("../test", "123") == "https://x.com/i/web/status/123"
    assert repost_key("one", "1" * 21) == ""
    for invalid in ("", "rwrong:123", "rabcdefghij:bad", "rabcdefghij:" + "1" * 21, "１２", "1\n", None):
        assert public_post_id(invalid) == post_permalink("first", invalid) == ""


@pytest.mark.parametrize("legacy", [True, False])
def test_original_and_repost_same_id_have_independent_history_and_media(client, app, settings, legacy):
    _, _, first, rule = activate_pipeline(client, app, settings, telegram_id=91701, username="first")
    with app.state.database.session_factory() as db:
        db.get(XSource, first["id"]).x_user_id = "777"
        db.get(Subscription, rule["id"]).include_reposts = True
        db.commit()
    _, _, second, _ = activate_pipeline(client, app, settings, telegram_id=91702, username="second")
    rt = envelope(first["id"], referenced_type="retweeted")
    rt.data.update(author_id="777", text="独立转帖", attachments={"media_keys": ["a", "a"]},
                   referenced_tweets=[{"type": "retweeted", "id": "200"}], repost_uses_original_id=not legacy)
    rt.includes["media"] = [photo("a")]
    original = envelope(second["id"])
    ingestor = PostIngestor()
    with app.state.database.session_factory() as db:
        if not legacy:
            assert ingestor.persist(db, original).created
        result = ingestor.persist(db, rt)
        assert len(result.delivery_task_ids) == 1
        first_task = db.get(DeliveryTask, result.delivery_task_ids[0])
        first_task.status = DeliveryTaskStatus.sent
        db.commit()
        if legacy:
            assert ingestor.persist(db, original).created
        rt.data["repost_uses_original_id"] = True
        assert not ingestor.persist(db, rt).created
        assert not ingestor.persist(db, original).created
        db.expire_all()
        assert len(list(db.scalars(select(DeliveryTask)))) == 2
        assert first_task.post.text == "独立转帖" and first_task.post.x_source_id == first["id"]
        assert first_task.post.x_post_id == repost_key(first["id"], "200")
        assert [m.media_key for m in first_task.post.media] == ["a"]
        other = db.scalar(select(XPost).where(XPost.x_post_id == "200"))
        assert other.x_source_id == second["id"] and len(other.media) == 2
        if not legacy:
            assert db.get(XSource, first["id"]).last_seen_post_id is None


def test_poll_persists_without_text_or_media_and_cursor_can_be_deferred(client, app, settings):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=91703)
    event = envelope(source["id"])
    event.data.pop("text")
    event.data.update(attachments={"poll_ids": ["314"]}, conversation_id="7" * 35)
    event.includes["polls"] = [{"id": "314", "options": [{"label": "甲"}, {"label": "乙"}]}]
    with app.state.database.session_factory() as db:
        result = PostIngestor().persist(db, event, advance_cursor=False)
        assert len(result.delivery_task_ids) == 1
        assert db.get(XSource, source["id"]).last_seen_post_id is None
        saved = db.get(XPost, result.post_id)
        assert saved.conversation_id is None and "甲" in saved.text and not saved.media


def test_stream_bad_frames_are_isolated_and_query_expands_post_content(monkeypatch, caplog):
    captured = []
    def open_stream(request, timeout):
        captured.append(parse_qs(urlsplit(request.full_url).query))
        return BytesIO(b'{"data":{"id":"100"}}\n{"private"\n[]\n{"data":{"id":"200"}}\n')
    monkeypatch.setattr("apps.x_api.urlopen", open_stream)
    stream = XApi("synthetic").iter_filtered_stream(stop_after_seconds=60)
    assert [next(stream).data["id"] for _ in range(2)] == ["100", "200"]
    stream.close()
    query = captured[0]
    assert {"article", "in_reply_to_user_id", "withheld", "possibly_sensitive",
            "paid_partnership", "community_id"} <= set(query["tweet.fields"][0].split(","))
    assert {"attachments.poll_ids", "referenced_tweets.id", "referenced_tweets.id.attachments.media_keys"} <= set(
        query["expansions"][0].split(","))
    assert "options" in query["poll.fields"][0]
    assert caplog.text.count("invalid_frame") == 2 and "private" not in caplog.text


def test_stream_stalled_partial_frame_expires_before_connection(monkeypatch):
    now = [0]
    class Drip(BytesIO):
        def read1(self, size):
            now[0] += 8
            return b"x"
    monkeypatch.setattr("apps.x_api.time.monotonic", lambda: now[0])
    monkeypatch.setattr("apps.x_api.urlopen", lambda request, timeout: Drip())
    with pytest.raises(XApiError, match="network_unavailable"):
        list(XApi("synthetic").iter_filtered_stream(stop_after_seconds=600))
    assert now[0] == 32


def test_timeline_single_page_and_compatible_field_names(monkeypatch, caplog):
    pages = []
    def request(method, path):
        query = parse_qs(urlsplit(path).query)
        pages.append(query)
        if "tweet.fields" in query:
            raise XApiError(400, "http_error", "")
        if query.get("pagination_token") == ["older"]:
            return {"data": [{"id": "100"}]}
        return {"data": [{"id": "200"}, "private"], "meta": {"next_token": "older"}}
    api = XApi("synthetic")
    monkeypatch.setattr(api, "_request", request)
    page = api.fetch_user_posts("1", since_id="99", return_page=True)
    assert isinstance(page, XPostPage) and page.next_token == "older" and len(page) == 1
    second = api.fetch_user_posts("1", since_id="99", pagination_token=page.next_token, return_page=True)
    assert second.next_token is None and second[0].data["id"] == "100"
    assert len(pages) == 3 and all("poll.fields" in query for query in pages)
    assert "note_post" in pages[1]["post.fields"][0]
    assert "edit_history_post_ids" in pages[1]["expansions"][0]
    assert "private" not in caplog.text and "invalid_post" in caplog.text

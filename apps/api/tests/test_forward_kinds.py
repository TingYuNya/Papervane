"""Public post rendering and screenshot decisions, with synthetic data only."""

import pytest

from apps.api.app.db import XPost
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope
from apps.api.tests.test_r_public_feeds import FEED, feed, fx, row, stub
from apps.collector.posts import PostIngestor
from apps.post_content import normalize_post_content
from apps.x_api import XPostEnvelope
from apps.x_providers import FxTwitterProvider, RssXProvider


def render(data, **includes):
    return normalize_post_content(XPostEnvelope({"id": "500", **data}, includes))


@pytest.mark.parametrize("data", [
    {"unsupported_media": True},
    {"attachments": {"media_keys": ["absent"]}},
    {"attachments": {"poll_ids": ["9"]}},
    {"poll": {"options": [{"label": "  "}, None]}},
    {"article": {"id": "1"}},
    {"card_uri": "card://123"},
    {"card": {"type": "interactive"}},
])
def test_missing_public_content_is_marked_from_its_fields_only(data):
    result = render(data)
    assert result.capture_required and not result.restricted
    assert result.text.endswith("https://x.com/i/web/status/500")
    assert not render({"text": result.text}).capture_required
    assert not render({"text": result.text, "possibly_sensitive": True, **data}).capture_required


def test_article_blocks_and_note_survive_a_repost_with_a_poll_and_community():
    data = {"text": "短预览", "referenced_posts": [{"type": "reposted", "id": "80"}]}
    original = {
        "id": "80", "author_id": "12", "note_post": {"text": "完整长文"},
        "article_title": "文章标题", "community_id": "72",
        "article": {"preview_text": "不完整", "content": {"blocks": [
            {"text": "第一段"}, None, {"text": "第二段"},
        ]}},
        "attachments": {"poll_ids": ["4", "4", "5"]},
        "poll": {"id": "5", "options": [{"label": "蓝色"}]},
    }
    result = render(data, posts=[original], users=[{"id": "12", "username": "writer"}],
                    polls=[{"id": "4", "options": [{"label": "绿色", "votes": 0}]},
                           {"id": "7", "options": [{"label": "无关"}]}])
    assert "转帖 @writer" in result.text and "完整长文" in result.text
    assert "文章标题\n\n第一段\n第二段" in result.text
    assert "社区帖 https://x.com/i/communities/72" in result.text
    assert result.text.count("绿色 · 0 票") == 1 and "• 蓝色" in result.text
    assert not any(term in result.text for term in ("预览", "不完整", "无关"))
    assert result.expanded_text and not result.capture_required


@pytest.mark.parametrize("kind", ["quoted", "replied_to"])
def test_parent_media_has_context_but_does_not_become_an_outer_attachment(kind):
    data = {"text": "公开评论", "referenced_tweets": [{"type": kind, "id": "60"}]}
    parent = {"id": "60", "attachments": {"media_keys": ["1", "2", "3"]}}
    media = [
        {"media_key": "1", "type": "photo", "alt_text": "山顶日出"},
        {"media_key": "2", "type": "video"},
        {"media_key": "3", "type": "animated_gif"},
        {"media_key": "4", "type": "photo", "alt_text": "无关"},
    ]
    result = render(data, tweets=[parent], media=media)
    assert "〔图片 1〕山顶日出\n〔视频 2〕\n〔动图 3〕" in result.text
    assert "无关" not in result.text and not result.media and not result.capture_required
    media[0]["possibly_sensitive"] = True
    result = render(data, tweets=[parent], media=media)
    assert "公开评论" in result.text and "山顶日出" not in result.text
    assert not result.capture_required and not result.restricted


@pytest.mark.parametrize("kind,expected", [("reposted", True), ("replied_to", False), ("quoted", False)])
def test_only_repost_inherits_original_capture_requirement(kind, expected):
    data = {"text": "预览", "referenced_posts": [{"type": kind, "id": "90"}]}
    child = {"id": "90", "attachments": {"media_keys": ["audio"]}}
    result = render(data, posts=[child], media=[{"media_key": "audio", "type": "audio", "url": "不应回显"}])
    assert result.capture_required is expected and "不应回显" not in result.text
    assert result.text.endswith("/status/90")


@pytest.mark.parametrize("restriction", [
    {"type": "tombstone"}, {"scopes": {"followers": True}}, {"article": {"subscribers_only": True}},
    {"note_post": {"protected": True}}, {"card": {"withheld": True}}, {"poll": {"deleted": True}},
])
def test_hidden_content_never_requests_capture_even_on_repost(restriction):
    child = {"id": "20", "text": "不可见内容", "unsupported_media": True, **restriction}
    data = {"text": "不可见摘要", "referenced_posts": [{"type": "retweeted", "id": "20"}]}
    result = render(data, posts=[child])
    assert result.restricted and not result.media and not result.capture_required
    assert "不可见" not in result.text


def test_metadata_only_card_with_opaque_uri_and_spaces_with_a_media_key():
    result = render({
        "card_uri": "card://456", "card": {"title": "公开卡片", "description": "摘要"},
        "entities": {"urls": [
            {"expanded_url": "https://x.com/i/spaces/ab12", "media_key": "1", "title": "公开讨论"},
            {"expanded_url": "https://x.com/test/status/99/photo/1", "media_key": "2", "title": "隐藏"},
        ]},
    })
    assert "公开卡片\n摘要" in result.text and "card://" not in result.text
    assert "X Spaces\n公开讨论" in result.text and "隐藏" not in result.text
    assert not result.capture_required


def test_direct_x_links_only_use_known_hosts_and_do_not_duplicate_urls():
    result = render({"text": "https://m.twitter.com/i/lists/123 https://x.com/i/events/90 "
                              "https://x.com.example.org/i/spaces/abc"})
    assert "X 列表" in result.text and "X 活动" in result.text and "X Spaces" not in result.text
    assert result.text.count("/i/events/90") == 1 and not result.capture_required


def test_truncation_does_not_drop_attachment_decision_or_expose_log_text(caplog):
    data = {"text": "长文秘密" * 40_000, "attachments": {"media_keys": ["a", "b"]}}
    result = render(data, media=[{"media_key": "a", "type": "photo"}])
    assert len(result.text) == 120_000 and result.capture_required and len(result.media) == 1
    assert "长文秘密" not in caplog.text


def test_reference_limit_cannot_hide_a_restricted_repost_source():
    references = [{"type": "quoted", "id": str(i)} for i in range(8)]
    references.append({"type": "retweeted", "id": "99"})
    result = render({"text": "受限预览", "unsupported_media": True, "referenced_posts": references},
                    posts=[{"id": "99", "protected": True}])
    assert result.restricted and not result.capture_required and "受限预览" not in result.text


@pytest.mark.parametrize("fields", [
    {"article": {"id": "234"}}, {"poll": {"choices": []}}, {"card_uri": "card://123"},
    {"card": {"type": "interactive"}}, {"media": {"external": {"type": "video"}}},
])
def test_fx_empty_text_keeps_missing_attachment_evidence(monkeypatch, fields):
    stub(monkeypatch, {"results": [fx(text="", **fields), fx("99", text="")]})
    post, empty = FxTwitterProvider().fetch_user_posts("123", username="alice")
    result = normalize_post_content(post)
    assert result.capture_required and result.text.endswith("/status/100")
    assert not normalize_post_content(empty).capture_required


@pytest.mark.parametrize("fields", [
    {"media": {"audio": [{"protected": True}]}},
    {"poll": {"possibly_sensitive": True, "choices": []}},
    {"article": {"cover_media": {"withheld": True}}},
    {"card": {"type": "tombstone"}},
])
def test_fx_hidden_attachment_is_not_a_capture_candidate(monkeypatch, fields):
    stub(monkeypatch, {"results": [fx(text="不可转发", **fields)]})
    post, = FxTwitterProvider().fetch_user_posts("123", username="alice")
    result = normalize_post_content(post)
    assert result.restricted and not result.capture_required and "不可转发" not in result.text


@pytest.mark.parametrize("element", [
    '<enclosure type="audio/mpeg" url="https://video.twimg.com/private.mp3"/>',
    '<enclosure type="video/mp4" url="https://video.twimg.com/private.m3u8"/>',
    '<description><![CDATA[<audio src="https://video.twimg.com/private"></audio>]]></description>',
    '<description><![CDATA[<audio><source src="https://video.twimg.com/private"/></audio>]]></description>',
])
def test_rss_audio_and_stream_only_posts_keep_evidence_without_faking_a_video(monkeypatch, element):
    stub(monkeypatch, feed(
        row(title="", more=element), row("99", title="", more=element + "<protected>true</protected>"),
        row("98", title="", more='<description><![CDATA[<img src="https://example.org/pixel"/>]]></description>'),
    ))
    public, hidden, empty = [
        normalize_post_content(post) for post in RssXProvider(url_template=FEED).fetch_user_posts("rss:alice")
    ]
    assert public.capture_required and not public.media and "private" not in public.text
    assert hidden.restricted and not hidden.capture_required
    assert not empty.text and not empty.capture_required


def test_collector_keeps_capture_only_until_a_photo_arrives_or_access_is_revoked(client, app, settings):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=99115)
    ingest = PostIngestor()
    with app.state.database.session_factory() as db:
        item = envelope(source["id"])
        item.data.update(text="", unsupported_media=True)
        media = item.includes.pop("media")
        saved = ingest.persist(db, item, source_id=source["id"])
        post = db.get(XPost, saved.post_id)
        assert post.capture_required and len(saved.delivery_task_ids) == 1
        item.includes["media"] = media[:1]
        ingest.persist(db, item, source_id=source["id"])
        assert not post.capture_required and len(post.media) == 1
        item.data["possibly_sensitive"] = True
        ingest.persist(db, item, source_id=source["id"])
        assert post.content_restricted and not post.capture_required and not post.media

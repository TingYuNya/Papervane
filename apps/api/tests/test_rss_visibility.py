"""Offline RSS/Atom visibility and GIF classification across public providers."""

from io import BytesIO

import pytest

from apps.api.app.db import XPost
from apps.api.tests.test_x_providers import _activate_source
from apps.collector.posts import PostIngestor
from apps.post_content import normalize_post_content
from apps.x_api import XUser
from apps.x_providers import FxTwitterProvider, RssXProvider


def _entry(metadata="", *, attrs="", body="原文", handle="alice", atom=False):
    tag = "entry" if atom else "item"
    return (
        f'<{tag} {attrs}><id>https://x.com/{handle}/status/700</id>'
        '<published>2026-08-26T12:00:00Z</published><title>原标题</title>'
        f'<content type="html"><![CDATA[{body}]]></content>{metadata}</{tag}>'
    )


def _read(monkeypatch, *entries, atom=False):
    ns = 'xmlns:x="urn:example:x" xmlns:media="http://search.yahoo.com/mrss/"'
    rows = "".join(entries)
    if atom:
        xml = f'<feed xmlns="http://www.w3.org/2005/Atom" {ns}>{rows}</feed>'
    else:
        xml = f'<rss {ns}><channel>{rows}</channel></rss>'
    monkeypatch.setattr("apps.x_providers.urlopen", lambda *a, **kw: BytesIO(xml.encode()))
    return RssXProvider(url_template="https://feed.example/{username}").fetch_user_posts("rss:alice")


@pytest.mark.parametrize("flag", [
    "restricted", "withheld", "protected", "deleted", "possibly_sensitive", "sensitive",
    "subscribers_only", "is_subscriber_only", "super_followers_only",
])
def test_rss_restriction_redacts_before_rendering(monkeypatch, flag):
    row = _entry(
        '<enclosure type="video/mp4" url="https://video.twimg.com/vid/hidden.mp4"/>'
        f'<x:{flag}> True </x:{flag}>',
        body='原文<img src="https://pbs.twimg.com/media/hidden.jpg"/>',
    )
    post, = _read(monkeypatch, row)
    assert post.data["text"] == "" and "attachments" not in post.data and not post.includes
    rendered = normalize_post_content(post)
    assert rendered.restricted and not rendered.media and rendered.text.endswith("/status/700")
    assert "原文" not in rendered.text and "原标题" not in rendered.text


@pytest.mark.parametrize(("attrs", "metadata"), [
    ('x:possiblySensitive="1"', ""),
    ("", '<author x:protected="yes"><name>@alice</name></author>'),
    ("", "<author><x:withheld>1</x:withheld></author>"),
    ('protected="false"', "<x:subscribers-only>True</x:subscribers-only>"),
])
def test_atom_explicit_entry_or_author_restrictions(monkeypatch, attrs, metadata):
    post, = _read(monkeypatch, _entry(metadata, attrs=attrs, atom=True), atom=True)
    assert normalize_post_content(post).restricted


def test_rss_body_and_unconfirmed_flags_do_not_set_restrictions(monkeypatch):
    row = _entry(
        "<possibly_sensitive>0</possibly_sensitive><deleted>no</deleted><protected/>"
        "<category>restricted</category><x:withheld>false</x:withheld>",
        attrs='x:subscribers_only="false"',
        body='restricted <span protected="true">deleted</span><img src="https://pbs.twimg.com/media/a.jpg"/>',
    )
    post, = _read(monkeypatch, row, _entry("<restricted>true</restricted>", handle="other"))
    rendered = normalize_post_content(post)
    assert not rendered.restricted and rendered.text == "restricted deleted"
    assert [m["type"] for m in rendered.media] == ["photo"]


@pytest.mark.parametrize("restricted_first", [True, False])
def test_restriction_wins_with_duplicate_feed_entries(monkeypatch, restricted_first):
    rows = [_entry("<withheld>true</withheld>"), _entry()]
    post, = _read(monkeypatch, *(rows if restricted_first else rows[::-1]))
    assert normalize_post_content(post).restricted


def test_rss_restricted_repost_retains_verified_routing_only(monkeypatch):
    row = _entry("<protected>true</protected>", handle="bob", body="RT by @alice: 原文")
    post, = _read(monkeypatch, row)
    assert post.data["repost_uses_original_id"]
    assert post.data["referenced_tweets"] == [{"type": "retweeted", "id": "700"}]
    assert normalize_post_content(post).restricted and not post.data["text"]


def test_rss_restriction_clears_saved_body_and_media_and_blocks_reconstruction(
    client, app, settings, monkeypatch,
):
    user = XUser(id="rss:alice", username="alice", name="Alice")
    _, _, source = _activate_source(client, app, settings, telegram_id=71003, user=user)
    public, = _read(monkeypatch, _entry('<enclosure url="https://pbs.twimg.com/media/demo.jpg"/>'))
    restricted, = _read(monkeypatch, _entry("<protected>true</protected>"))
    ingestor = PostIngestor()
    with app.state.database.session_factory() as db:
        saved = ingestor.persist(db, public, source_id=source["id"])
        post = db.get(XPost, saved.post_id)
        assert post.text == "原文" and len(post.media) == 1
        for envelope in (restricted, public):
            result = ingestor.persist(db, envelope, source_id=source["id"])
            assert result.post_id == saved.post_id
            assert post.content_restricted and not post.media and "原文" not in post.text


def test_rss_gif_evidence_preserves_order_and_deduplicates_between_html_and_enclosures(monkeypatch):
    row = _entry(
        '<enclosure type="IMAGE/GIF; charset=binary" url="https://pbs.twimg.com/media/first"/>'
        '<media:group><media:content medium="image" url="https://pbs.twimg.com/media/test?format=gif"/>'
        '<media:content type="image/gif" url="https://video.twimg.com/live.m3u8"/></media:group>'
        '<enclosure type="image/gif" url="https://other.example/unsafe.gif"/>',
        body='<img src="https://pbs.twimg.com/media/first" alt="首张"/>'
             '<img src="https://pbs.twimg.com/media/still.jpg?label=gif" alt="gif"/>'
             '<img src="https://pbs.twimg.com/media/photo.GIF?name=orig"/>'
             '<video src="https://video.twimg.com/vid/gif.mp4"></video>',
    )
    post, = _read(monkeypatch, row)
    media = normalize_post_content(post).media
    assert [m["type"] for m in media] == ["animated_gif", "photo", "animated_gif", "video", "animated_gif"]
    assert media[0]["alt_text"] == "首张"
    assert [m["media_key"].split("_")[0] for m in media] == ["16", "3", "16", "7", "16"]


def test_atom_gif_enclosure_without_file_extension(monkeypatch):
    row = _entry('<link rel="enclosure" type="image/gif" href="https://pbs.twimg.com/media/a"/>', atom=True)
    post, = _read(monkeypatch, row, atom=True)
    assert [m["type"] for m in post.includes["media"]] == ["animated_gif"]


@pytest.mark.parametrize("entry", [
    {"url": "https://pbs.twimg.com/media/test.gif"},
    {"url": "https://pbs.twimg.com/media/test?format=gif"},
    {"variants": [{"url": "https://pbs.twimg.com/media/test", "content_type": "image/gif"}]},
    {"formats": [{"url": "https://pbs.twimg.com/media/test.gif"}]},
])
def test_fx_native_gif_sources(entry):
    keys, media, unsupported = FxTwitterProvider()._extract_media({"media": {"gifs": [entry]}}, post_id="700")
    assert not unsupported and len(keys) == 1 and keys[0].startswith("16_")
    assert media[0]["type"] == "animated_gif" and media[0]["url"].startswith("https://pbs.twimg.com/media/test")


def test_fx_image_and_untyped_media_need_precise_gif_evidence():
    items = [
        {"type": "image", "url": "https://pbs.twimg.com/media/first", "mime_type": "image/gif"},
        {"url": "https://pbs.twimg.com/media/loop.gif?name=orig"},
        {"url": "https://pbs.twimg.com/media/third.jpg?label=/tweet_video/"},
    ]
    _, media, unsupported = FxTwitterProvider()._extract_media({"media": items}, post_id="700")
    assert not unsupported
    assert [m["type"] for m in media] == ["animated_gif", "animated_gif", "photo"]


def test_fx_native_gif_fallback_respects_mp4_preference_and_url_restrictions():
    mp4 = "https://video.twimg.com/tweet_video/test.mp4"
    gifs = [
        {"url": "https://pbs.twimg.com/media/test.gif", "variants": [{"url": mp4}]},
        {"url": "https://other.example/test.gif"},
        {"url": "https://pbs.twimg.com/media/preview.jpg"},
        {"url": "https://video.twimg.com/live.gif", "container": "m3u8"},
        {"variants": [{"url": "https://video.twimg.com/live.m3u8", "content_type": "image/gif"}]},
    ]
    _, media, unsupported = FxTwitterProvider()._extract_media({"media": {"gifs": gifs}}, post_id="700")
    assert unsupported and [m["url"] for m in media] == [mp4]

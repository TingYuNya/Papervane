"""Bounded rendering of X v2 and provider-normalized public posts.

Expansions belong to an entire page. Only follow IDs linked from this post.
Keep the outer post's identity and filtering flags even when displaying a repost.
"""

from __future__ import annotations

import logging
import re
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from apps.runtime_guard import log_skip

if TYPE_CHECKING:
    from apps.x_api import XPostEnvelope

logger = logging.getLogger(__name__)
_MAX_CHARS = 120_000
MAX_MEDIA_PER_POST = 40
_MAX_DEPTH = 3
_MAX_REFERENCES = 8
_REFERENCE_LABELS = {"replied_to": "回复", "quoted": "引用", "retweeted": "转帖"}
_X_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com",
    "mobile.twitter.com", "m.twitter.com",
}
_SHORT_URL = re.compile(r"https?://t\.co/[A-Za-z0-9]{1,64}")
_X_EVENT = re.compile(
    r"(?<![\w/@.])https?://(?:(?:www|mobile|m)\.)?(?:x|twitter)\.com/i/"
    r"(?:spaces|broadcasts|article|communities|events|lists)/[A-Za-z0-9_-]{1,128}/?(?![A-Za-z0-9_/-])",
    re.ASCII | re.IGNORECASE,
)
_MEDIA_PATH = re.compile(r"/(?:[A-Za-z0-9_]+|i/web)/status/([0-9]{1,32})/(?:photo|video)/[1-9][0-9]*")
_HANDLE = re.compile(r"@?([A-Za-z0-9_]{1,15})")
_REPOST_ID = re.compile(r"r[A-Za-z0-9_-]{10}:([0-9]{1,20})")


def is_valid_x_post_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,32}", value) is not None


def public_post_id(value: str) -> str:
    """An internal repost key is never an X post ID or a timeline cursor."""
    if is_valid_x_post_id(value):
        return value
    match = _REPOST_ID.fullmatch(value) if isinstance(value, str) else None
    return match.group(1) if match else ""


def repost_key(source_id: str, original_id: str) -> str:
    if not is_valid_x_post_id(original_id) or len(original_id) > 20:
        return ""
    digest = urlsafe_b64encode(sha256(source_id.encode()).digest())[:10].decode("ascii")
    return f"r{digest}:{original_id}"


def post_permalink(username: str, stored_id: str) -> str:
    post_id = public_post_id(stored_id)
    if not post_id:
        return ""
    handle = _name(username)
    if post_id == stored_id and handle:
        return f"https://x.com/{handle[1:]}/status/{post_id}"
    return _link(post_id)


def _link(post_id: Any) -> str:
    return f"https://x.com/i/web/status/{post_id}" if is_valid_x_post_id(post_id) else ""


def _text(value: Any, limit: int = _MAX_CHARS + 1) -> str:
    if not isinstance(value, str):
        return ""
    # PostgreSQL text rejects NUL. JSON escapes can also contain lone surrogates.
    value = value[:limit].replace("\0", "").encode("utf-8", "replace").decode("utf-8")
    return value if value.strip() else ""


def _name(value: Any) -> str:
    match = _HANDLE.fullmatch(value) if isinstance(value, str) else None
    return "@" + match.group(1) if match else ""


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: Any, limit: int) -> list:
    return value[:limit] if isinstance(value, list) else []


def _index(value: Any, field: str = "id") -> dict[str, dict]:
    # Do not silently choose an author or attachment from conflicting expansions.
    result = {}
    for row in _items(value, 1024):
        key = _obj(row).get(field)
        if isinstance(key, str) and 0 < len(key) <= 64:
            # Conflicting identities must never undo a privacy restriction.
            if key in result:
                result[key] = {"withheld": True, field: key}
            else:
                result[key] = row
    return result


def _refs(data: dict) -> list[tuple[str, str]]:
    results = []
    for field in ("referenced_tweets", "referenced_posts"):
        for ref in _items(data.get(field), 16):
            kind = _obj(ref).get("type")
            if kind == "reposted":
                kind = "retweeted"
            if not isinstance(kind, str) or kind not in _REFERENCE_LABELS:
                continue
            post_id = ref.get("id")
            pair = kind, post_id if is_valid_x_post_id(post_id) else ""
            if pair not in results:
                results.append(pair)
    if not any(kind == "replied_to" for kind, _ in results) and (
        is_valid_x_post_id(data.get("in_reply_to_user_id")) or _name(data.get("replying_to"))
    ):
        results.append(("replied_to", ""))
    return results


def referenced_types(data: dict[str, Any]) -> set[str]:
    return {kind for kind, _ in _refs(data)}


def repost_original_id(data: dict[str, Any]) -> str | None:
    """Use a single unambiguous, typed reference, never text or an RT prefix."""
    ids = {target for kind, target in _refs(data) if kind == "retweeted"}
    if len(ids) != 1:
        return None
    target = ids.pop()
    if not target or (target == data.get("id") and data.get("repost_uses_original_id") is not True):
        return None
    return target


def _body(data: dict) -> tuple[str, dict]:
    for field in ("note_tweet", "note_post", None):
        node = _obj(data.get(field)) if field else data
        body = _text(node.get("text"))
        if body:
            return body, _obj(node.get("entities"))
    return "", _obj(data.get("entities"))


def _http_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 4096 or not value.isprintable() or " " in value or "\\" in value:
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None and parsed.port in (None, 80, 443):
            return value
    except ValueError:
        pass
    return ""


def _media_keys(data: dict) -> list[str]:
    attachments = _obj(data.get("attachments"))
    article = _obj(data.get("article"))
    keys = _items(attachments.get("media_keys"), MAX_MEDIA_PER_POST * 2)
    for item in [article.get("cover_media"), *_items(article.get("media_entities"), MAX_MEDIA_PER_POST * 2)]:
        keys.append(item.get("media_key") if isinstance(item, dict) else item)
    return list(dict.fromkeys(
        key for key in keys if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key)
    ))


def _media(data: dict, media_index: dict) -> list[dict]:
    results = []
    for key in _media_keys(data):
        item = media_index.get(key)
        if item and item.get("type") in ("photo", "video", "animated_gif"):
            results.append(item)
    if len(results) > MAX_MEDIA_PER_POST:
        log_skip(logger, "post.media", "media_limit", post_id=data.get("id"))
    return results[:MAX_MEDIA_PER_POST]


def _referenced_media(media: list[dict]) -> str:
    # Preserve the context of a media-only quote or reply without making the
    # parent's files count toward the outer post's image filter.
    labels = {"photo": "图片", "video": "视频", "animated_gif": "动图"}
    lines = []
    for index, item in enumerate(media[:4], 1):
        label = labels[item["type"]]
        alt = _text(item.get("alt_text"), 513).strip()
        if len(alt) > 512:
            alt = alt[:512] + "…"
        lines.append(f"〔{label} {index}〕" + alt)
    if len(media) > 4:
        lines.append(f"另有 {len(media) - 4} 个附件，可在原帖查看")
    return "\n".join(lines)


def _confirmed_urls(data: dict, media: list[dict], text: str, entities: dict) -> list[str]:
    verified = {item["media_key"] for item in media}
    if not verified:
        return []
    result = []
    for entity in _items(entities.get("urls"), 64):
        short = _obj(entity).get("url")
        if not isinstance(short, str) or not _SHORT_URL.fullmatch(short):
            continue
        key = entity.get("media_key")
        matched = isinstance(key, str) and key in verified
        if not matched:
            expanded = urlsplit(_http_url(entity.get("expanded_url")))
            path = _MEDIA_PATH.fullmatch(expanded.path)
            matched = bool(expanded.netloc.lower() in _X_HOSTS and path and path.group(1) == data.get("id"))
        if matched and short not in result and re.search(
            r"(?<![A-Za-z0-9_/:?=&%#])" + re.escape(short) + r"(?![A-Za-z0-9_/?#=&%])", text
        ):
            result.append(short)
    return result


def confirmed_media_short_urls(envelope: XPostEnvelope, text: str, entities: Any) -> list[str]:
    media = _media(envelope.data, _index(_obj(envelope.includes).get("media"), "media_key"))
    return _confirmed_urls(envelope.data, media, text, _obj(entities))


def _poll_text(poll: dict, post_id: str) -> tuple[str, bool]:
    # The channel can display the snapshot. Voting and current totals belong on X.
    status = poll.get("voting_status")
    heading = "投票快照" + (" · 已结束" if status == "closed" else " · 进行中" if status == "open" else "")
    lines = [heading]
    options = [_obj(option) for option in _items(poll.get("options"), 8)]
    if all(type(option.get("position")) is int for option in options):
        options.sort(key=lambda option: option["position"])
    for option in options:
        label = _text(option.get("label"), 256).strip()
        if not label:
            continue
        votes = option.get("votes")
        count = f" · {votes} 票" if type(votes) is int and 0 <= votes < 10**18 else ""
        lines.append(f"• {label}{count}")
    has_options = len(lines) > 1
    end = _text(poll.get("end_datetime"), 64)
    try:
        at = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if at.tzinfo:
            lines.append(at.astimezone(timezone.utc).strftime("截止时间 %Y-%m-%d %H:%M UTC"))
    except (ValueError, OverflowError):
        pass
    lines.append(("在 X 查看投票 " if has_options else "投票选项需在 X 查看 ") + _link(post_id))
    return "\n".join(lines), not has_options


def _article_body(article: dict) -> str:
    content = article.get("content")
    plain = _text(article.get("plain_text")) or _text(article.get("text")) or _text(content)
    if plain:
        return plain
    paragraphs = []
    remaining = _MAX_CHARS + 1
    for block in _items(_obj(content).get("blocks"), 2048):
        paragraph = _text(_obj(block).get("text"), remaining)
        if paragraph:
            paragraphs.append(paragraph)
            remaining -= len(paragraph) + 1
            if remaining <= 0:
                break
    return "\n".join(paragraphs) or _text(article.get("preview_text"))


def _article_text(data: dict, text: str) -> tuple[str, bool]:
    article = _obj(data.get("article"))
    title = _text(article.get("title"), 512) or _text(data.get("article_title"), 512)
    body = _article_body(article)
    parts = []
    if title and title not in text and not body.startswith(title):
        parts.append(title)
    if body and body not in text:
        parts.append(body)
    if parts:
        return "文章\n" + "\n\n".join(parts), False
    if isinstance(data.get("article"), dict) and not title and not body:
        return "在 X 查看文章 " + _link(data.get("id")), True
    return "", False


def _cards(data: dict, text: str, entities: dict) -> tuple[list[str], bool]:
    cards = []
    urls = _items(entities.get("urls"), 32)
    # Some feeds expand links directly in the text and omit entities.
    for match in _X_EVENT.finditer(text):
        if len(urls) >= 36:
            break
        urls.append({"expanded_url": match.group()})
    direct = _obj(data.get("card"))
    uri = data.get("card_uri")
    direct_url = _http_url(direct.get("expanded_url")) or _http_url(direct.get("url")) or _http_url(uri)
    if direct_url:
        # The equivalent entities.urls record may only carry the short link.
        urls.insert(0, {**direct, "expanded_url": direct_url})
    seen = set()
    for item in urls:
        if not isinstance(item, dict):
            continue
        target = _http_url(item.get("expanded_url")) or _http_url(item.get("unwound_url")) or _http_url(item.get("url"))
        if not target or target in seen:
            continue
        parsed = urlsplit(target)
        label = ""
        if parsed.netloc.lower() in _X_HOSTS:
            if re.fullmatch(r"/i/spaces/[A-Za-z0-9_-]+/?", parsed.path):
                label = "X Spaces"
            elif re.fullmatch(r"/i/broadcasts/[A-Za-z0-9_-]+/?", parsed.path):
                label = "X 直播"
            elif re.fullmatch(r"/i/article/[0-9]+/?", parsed.path):
                label = "X 文章"
            elif re.fullmatch(r"/i/communities/[0-9]+/?", parsed.path):
                label = "X 社区"
            elif re.fullmatch(r"/i/events/[0-9]+/?", parsed.path):
                label = "X 活动"
            elif re.fullmatch(r"/i/lists/[0-9]+/?", parsed.path):
                label = "X 列表"
            elif "/status/" in parsed.path:
                # Quotes and attached media have separate attribution and safety checks.
                continue
        if item.get("media_key") and not label:
            continue
        title = _text(item.get("title"), 256).strip()
        description = _text(item.get("description"), 512).strip()
        if not (label or title or description or target == direct_url):
            continue
        parts = [label or "链接卡片"]
        parts.extend(value for value in (title, description, target) if value and value not in text and value not in parts)
        if len(parts) > 1 or label:
            cards.append("\n".join(parts))
            seen.add(target)
        if len(cards) >= 4:
            break
    if len(cards) < 4 and direct and not direct.get("url") and not direct.get("expanded_url") and not direct_url:
        title = _text(direct.get("title"), 256).strip()
        description = _text(direct.get("description"), 512).strip()
        if title or description:
            cards.append("\n".join(part for part in ("链接卡片", title, description, _link(data.get("id"))) if part))
    if not cards and not direct_url and (direct or (isinstance(uri, str) and uri.startswith("card://"))):
        cards.append("在 X 查看卡片 " + _link(data.get("id")))
        return cards, True
    return cards, False


@dataclass(frozen=True)
class PostContent:
    text: str
    media: list[dict]
    media_short_urls: list[str]
    restricted: bool = False
    expanded_text: bool = False
    # Derived from typed attachments only. Body text cannot request a capture.
    capture_required: bool = False


class _Renderer:
    def __init__(self, includes: dict):
        self.posts = _index(_items(includes.get("posts"), 512) + _items(includes.get("tweets"), 512))
        self.users = _index(includes.get("users"))
        self.polls = _index(includes.get("polls"))
        self.media = _index(includes.get("media"), "media_key")
        self.remaining = _MAX_REFERENCES
        self.visited: set[str] = set()

    def _user(self, user_id: Any) -> dict:
        return self.users.get(user_id, {}) if is_valid_x_post_id(user_id) else {}

    def _hidden(self, data: dict) -> bool:
        user = self._user(data.get("author_id"))
        return bool(data.get("possibly_sensitive") or data.get("withheld") or data.get("protected")
                    or data.get("type") == "tombstone" or _obj(data.get("scopes")).get("followers") is True
                    or any(data.get(flag) is True for flag in (
                        "subscribers_only", "is_subscriber_only", "super_followers_only", "deleted",
                    ))
                    or user.get("protected") or user.get("withheld"))

    def _polls(self, data: dict) -> list[dict]:
        ids = _items(_obj(data.get("attachments")).get("poll_ids"), 4)
        poll = _obj(data.get("poll"))
        if not ids:
            return [poll] if poll else []
        keys = dict.fromkeys(key for key in ids if isinstance(key, str) and 0 < len(key) <= 64)
        return [self.polls.get(key, poll if poll.get("id") == key else {}) for key in keys]

    def _restricted(self, data: dict) -> bool:
        # Never expose a restricted attachment's description through a quote.
        if self._hidden(data) or any(self._hidden(_obj(data.get(key))) for key in (
            "article", "note_post", "note_tweet", "poll", "card", "community_note",
        )):
            return True
        return (any(self._hidden(self.media.get(key, {})) for key in _media_keys(data))
                or any(self._hidden(item) for item in self._polls(data)))

    def _extras(self, data: dict, text: str, entities: dict) -> tuple[list[str], bool]:
        post_id = data["id"]
        extras = []
        community = data.get("community_id")
        if is_valid_x_post_id(community):
            target = f"https://x.com/i/communities/{community}"
            if target not in text:
                extras.append("社区帖 " + target)
        history = data.get("edit_history_tweet_ids") or data.get("edit_history_post_ids")
        if (isinstance(history, list) and 1 < len(history) <= 16 and history[-1] == post_id
                and all(is_valid_x_post_id(key) for key in history)
                and all(int(a) < int(b) for a, b in zip(history, history[1:]))):
            extras.append("已编辑 · 初版 " + _link(history[0]))
        article, capture_required = _article_text(data, text)
        if article:
            extras.append(article)
        note = _text(_obj(data.get("community_note")).get("text"), 4097)
        if note:
            if len(note) > 4096:
                log_skip(logger, "post.content", "community_note_limit", post_id=post_id)
                note = note[:4096].rstrip() + "…\n在 X 查看完整注释 " + _link(post_id)
            extras.append("社区注释\n" + note.strip())
        for item in self._polls(data):
            snapshot, missing = _poll_text(item, post_id)
            extras.append(snapshot)
            capture_required |= missing
        cards, missing = _cards(data, text, entities)
        extras.extend(cards)
        return extras, capture_required or missing

    def render(self, data: dict, depth: int = 0) -> PostContent:
        post_id = data["id"]
        self.visited.add(post_id)
        if self._restricted(data):
            return PostContent("内容可能敏感或受限，请在 X 查看 " + _link(post_id), [], [], True)
        refs = _refs(data)
        # An RT preview can mirror a restricted original. Check before the
        # display budget or a cycle can prevent rendering that reference.
        for kind, target in refs:
            if kind == "retweeted" and target in self.posts and self._restricted(self.posts[target]):
                return PostContent("转帖内容可能敏感或受限，请在 X 查看 " + _link(target), [], [], True)
        text, entities = _body(data)
        expanded = any(_text(_obj(data.get(field)).get("text")) for field in ("note_tweet", "note_post"))
        article = _obj(data.get("article"))
        expanded |= bool(article.get("plain_text") or article.get("text") or article.get("content"))
        media = _media(data, self.media)
        short_urls = _confirmed_urls(data, media, text, entities)
        parts = [text] if text else []
        if data.get("paid_partnership") is True:
            parts.insert(0, "作者已标注付费合作")
        extras, capture_required = self._extras(data, text, entities)
        parts.extend(extras)
        if data.get("unsupported_media") is True or len(media) < len(_media_keys(data)):
            log_skip(logger, "post.media", "unsupported_attachment", post_id=post_id)
            parts.append("部分附件需在 X 查看 " + _link(post_id))
            capture_required = True
        for kind, target in refs:
            if self.remaining <= 0:
                break
            self.remaining -= 1
            child = self.posts.get(target) if target else None
            name = ""
            if child and not self._restricted(child):
                name = _name(self._user(child.get("author_id")).get("username")) or _name(child.get("username"))
            elif not child and kind == "replied_to":
                name = _name(self._user(data.get("in_reply_to_user_id")).get("username")) or _name(data.get("replying_to"))
            elif not child and kind == "retweeted":
                name = _name(data.get("retweeted_from"))
            label = " ".join(part for part in (_REFERENCE_LABELS[kind], name, _link(target)) if part)
            if target == post_id:
                if kind == "retweeted" and name:
                    parts.insert(0, label)
                continue
            if child and target not in self.visited and depth < _MAX_DEPTH:
                nested = self.render(child, depth + 1)
                if kind == "retweeted" and (nested.text or nested.media):
                    # A repost has no commentary. Prefer the original's note, poll and attachments.
                    parts = [label, nested.text]
                    if nested.restricted:
                        return nested
                    if nested.media:
                        media = nested.media
                    expanded = nested.expanded_text or bool(nested.text)
                    short_urls = nested.media_short_urls
                    capture_required = nested.capture_required
                    continue
                if nested.restricted:
                    label += "（内容可能敏感或受限）"
                else:
                    if nested.text:
                        label += "\n" + nested.text
                    if nested.media:
                        label += "\n" + _referenced_media(nested.media)
            if target or name:
                parts.append(label)
        return PostContent("\n\n".join(part for part in parts if part), media, short_urls,
                           expanded_text=expanded, capture_required=capture_required)


def normalize_post_content(envelope: XPostEnvelope) -> PostContent:
    """Resolve only explicitly attached content. Never fetch links or guess missing vote counts."""
    rendered = _Renderer(_obj(envelope.includes)).render(envelope.data)
    if len(rendered.text) <= _MAX_CHARS:
        return rendered
    post_id = envelope.data.get("id")
    log_skip(logger, "post.content", "text_truncated", post_id=post_id)
    tail = "\n\n内容过长，请在 X 查看全文 " + _link(post_id)
    return PostContent(rendered.text[:_MAX_CHARS - len(tail)] + tail, rendered.media, rendered.media_short_urls,
                       expanded_text=rendered.expanded_text, capture_required=rendered.capture_required)

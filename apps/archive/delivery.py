"""Offline archive snapshots use the same rendering and sending rules as live posts."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime

from apps.api.app.db import XPost
from apps.bot.telegram_api import TelegramApi
from apps.collector.posts import PostIngestor, parse_x_datetime
from apps.post_content import (
    MAX_MEDIA_PER_POST, is_valid_x_post_id, normalize_post_content, post_permalink, repost_original_id,
)
from apps.runtime_guard import check_deadline
from apps.worker.media import MediaCache, MediaPreparationError
from apps.worker.sender import (
    DeliveryMedia, DeliveryPayload, MessageSender, ReceiptCallback, SendResult, delivery_text, prepare_media, publication_time,
)
from apps.x_api import XPostEnvelope
from apps.x_providers import X_USERNAME_RE

_FIELDS = {"id", "username", "created_at", "text", "media", "capture_required", "partial", "repost_uses_original_id"}
_KINDS = {"photo": "photo", "video": "video", "animated_gif": "animation"}


def _identity(data: dict, username: str) -> datetime:
    stamp = parse_x_datetime(data.get("created_at"))
    if (not isinstance(username, str) or not X_USERNAME_RE.fullmatch(username)
            or not is_valid_x_post_id(data.get("id")) or not int(data["id"])
            or stamp is None or stamp.year == 9999):
        raise ValueError("invalid_archive_identity")
    return stamp


def encode(envelope: XPostEnvelope, username: str) -> dict:
    """Store only the rendered post and usable files, never the source page or account metadata."""
    if (not isinstance(envelope, XPostEnvelope) or not isinstance(envelope.data, dict)
            or not isinstance(envelope.includes, dict)):
        raise ValueError("invalid_archive_post")
    data = envelope.data
    stamp = _identity(data, username)
    original = data.get("repost_uses_original_id", False)
    if (not is_valid_x_post_id(data.get("author_id")) or not int(data["author_id"])
            or type(original) is not bool or (original and repost_original_id(data) != data["id"])):
        raise ValueError("invalid_archive_identity")
    content = normalize_post_content(envelope)
    if content.restricted:
        raise ValueError("restricted_archive_post")

    # Transient only. Reuse the collector's URL allowlist, bitrate selection and deduplication.
    post = XPost()
    PostIngestor._add_media(post, content.media)
    media = [{"type": item.media_type, "url": item.url, "width": item.width, "height": item.height}
             for item in post.media if item.url]
    text = delivery_text(content.text, content.media_short_urls)
    capture = not media and (content.capture_required or bool(content.media))
    if not text.strip() and not media and not capture:
        raise ValueError("empty_archive_post")
    return {
        "id": data["id"], "username": username, "created_at": stamp.isoformat(), "text": text,
        "media": media, "capture_required": capture, "repost_uses_original_id": original,
        "partial": bool(media) and (len(media) < len(post.media) or content.capture_required),
    }


def _media(item: dict) -> DeliveryMedia:
    if (not isinstance(item, dict) or item.keys() != {"type", "url", "width", "height"}
            or not isinstance(item["type"], str) or item["type"] not in _KINDS
            or not item["url"] or PostIngestor._media_url(item) != item["url"]
            or any(n is not None and (type(n) is not int or not 0 < n <= 2_147_483_647)
                   for n in (item["width"], item["height"]))):
        raise ValueError("invalid_archive_media")
    return DeliveryMedia(_KINDS[item["type"]], item["url"], width=item["width"], height=item["height"])


def _payload(data: dict, chat_id: int, bot_username: str) -> DeliveryPayload:
    if (not isinstance(data, dict) or data.keys() != _FIELDS
            or any(type(data[key]) is not bool for key in ("capture_required", "partial", "repost_uses_original_id"))
            or not isinstance(data["text"], str) or len(data["text"]) > 120_000 or "\0" in data["text"]
            or not isinstance(data["media"], list) or len(data["media"]) > MAX_MEDIA_PER_POST
            or (data["capture_required"] and data["media"])
            or not (data["text"].strip() or data["media"] or data["capture_required"])):
        raise ValueError("invalid_archive_snapshot")
    username = data["username"]
    stamp = _identity(data, username)
    url = post_permalink("" if data["repost_uses_original_id"] else username, data["id"])
    return DeliveryPayload(
        chat_id=chat_id, text_chunks=(data["text"],), post_url=url, reply_markup={},
        media=tuple(_media(item) for item in data["media"]), author_label=f"X / {username}",
        published_label=publication_time(stamp), bot_username=bot_username,
        capture_allowed=True, capture_required=data["capture_required"],
        warning_code="media_partial_fallback" if data["partial"] else None,
    )


def send(data: dict, chat_id: int, bot_username: str, api: TelegramApi, cache: MediaCache,
         before_request: Callable[[], None], on_primary: Callable[[int], None] | None,
         on_receipts: ReceiptCallback | None = None) -> SendResult:
    payload = _payload(data, chat_id, bot_username)
    # A failed capture never starts a Telegram request or reserves a delivery slot.
    sender = MessageSender(api, before_request=before_request, before_capture=check_deadline,
                           on_receipts=on_receipts)
    with ExitStack() as files:
        try:
            prepared = files.enter_context(prepare_media(payload, cache, allow_partial_on_transient=True))
        except MediaPreparationError as exc:
            # Only a preparation failure can fall back here. Never replay a failed send.
            prepared = replace(payload, media=(), warning_code=f"{exc.code}_fallback",
                               capture_required=not data["text"].strip())
        return sender.send(prepared, on_primary)

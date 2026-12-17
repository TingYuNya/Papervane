from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import Any

from apps.bot.telegram_api import TelegramApi, TelegramApiError, TelegramUpload
from apps.worker.media import MediaCache

TELEGRAM_TEXT_LIMIT = 4000
TELEGRAM_CAPTION_LIMIT = 1000
TELEGRAM_MEDIA_GROUP_LIMIT = 10


@dataclass(frozen=True)
class DeliveryMedia:
    media_type: str
    url: str
    upload: TelegramUpload | None = None
    preview_url: str | None = None
    alt_text: str | None = None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class DeliveryPayload:
    chat_id: int
    text_chunks: tuple[str, ...]
    post_url: str
    reply_markup: dict[str, object]
    media: tuple[DeliveryMedia, ...]
    template_layout: str = "auto"
    author_label: str | None = None


@dataclass(frozen=True)
class SendResult:
    message_id: int
    warning_code: str | None = None


@dataclass(frozen=True)
class PlannedMessage:
    method: str
    params: dict[str, Any]


def is_permission_error(exc: TelegramApiError) -> bool:
    return exc.error_code == 403 or any(
        marker in exc.description.lower()
        for marker in ("not enough rights", "chat not found", "bot is not a member", "forbidden")
    )


def split_text(text: str, limit: int) -> tuple[str, ...]:
    if not text:
        return ()
    chunks = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, limit + 1)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
        if remaining.startswith(("\n", " ")):
            remaining = remaining[1:]
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


def delivery_text(text: str, media_short_urls: list[str] | None) -> str:
    if not media_short_urls:
        return text
    cleaned = text
    for short in set(media_short_urls):
        if re.fullmatch(r"https?://t\.co/[A-Za-z0-9]+", short):
            cleaned = re.sub(r"(?<![A-Za-z0-9_/:])" + re.escape(short) + r"(?![A-Za-z0-9_/?#=&])", "", cleaned)
    if cleaned == text:
        return text
    return "\n".join(line.rstrip() for line in cleaned.split("\n")).rstrip()


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _attributed_messages(payload: DeliveryPayload) -> tuple[PlannedMessage, ...]:
    footer = f"— {payload.author_label}"
    footer_size = _utf16_length(footer)
    if footer_size > TELEGRAM_TEXT_LIMIT:
        raise ValueError("delivery_author_too_long")
    chunks = []
    for original in payload.text_chunks:
        chunk = ""
        size = 0
        for character in original:
            width = _utf16_length(character)
            if size + width > TELEGRAM_TEXT_LIMIT:
                chunks.append(chunk)
                chunk, size = "", 0
            chunk += character
            size += width
        if chunk:
            chunks.append(chunk)
    media = payload.media[:TELEGRAM_MEDIA_GROUP_LIMIT]
    album = len(media) >= 2 and all(item.media_type in {"photo", "video"} for item in media)
    body = chunks[0] if len(chunks) == 1 else ""
    combined_text = f"{body}\n\n{footer}" if body else footer
    original_link = "在 X 查看原帖"
    album_caption = f"{combined_text}\n\n{original_link}"
    combine = payload.template_layout == "auto" and len(chunks) <= 1 and (
        (len(media) == 1 and _utf16_length(combined_text) <= TELEGRAM_CAPTION_LIMIT)
        or (album and _utf16_length(album_caption) <= TELEGRAM_CAPTION_LIMIT)
    )
    if not combine:
        if chunks and _utf16_length(chunks[-1]) + 2 + footer_size <= TELEGRAM_TEXT_LIMIT:
            chunks[-1] += f"\n\n{footer}"
        else:
            chunks.append(footer)
    messages = []
    if not combine:
        for index, chunk in enumerate(chunks):
            params = {"chat_id": payload.chat_id, "text": chunk, "link_preview_options": {"is_disabled": True}}
            if index == len(chunks) - 1:
                params.update(reply_markup=payload.reply_markup, entities=[{
                    "type": "italic", "offset": _utf16_length(chunk) - footer_size, "length": footer_size,
                }])
            messages.append(PlannedMessage("sendMessage", params))
    if album:
        items = [{"type": item.media_type, "media": item.upload or item.url,
                  **({"caption": album_caption, "caption_entities": [
                      {"type": "italic", "offset": _utf16_length(combined_text) - footer_size, "length": footer_size},
                      {"type": "text_link", "offset": _utf16_length(combined_text) + 2,
                       "length": _utf16_length(original_link), "url": payload.post_url},
                  ]} if index == 0 and combine else {})}
                 for index, item in enumerate(media)]
        messages.append(PlannedMessage("sendMediaGroup", {"chat_id": payload.chat_id, "media": items}))
    else:
        for item in media:
            method, field = {"photo": ("sendPhoto", "photo"), "video": ("sendVideo", "video"),
                             "animation": ("sendAnimation", "animation")}[item.media_type]
            params = {"chat_id": payload.chat_id, field: item.upload or item.url}
            if combine:
                params.update(caption=combined_text, reply_markup=payload.reply_markup, caption_entities=[{
                    "type": "italic", "offset": _utf16_length(combined_text) - footer_size, "length": footer_size,
                }])
            messages.append(PlannedMessage(method, params))
    return tuple(messages)


def plan_messages(payload: DeliveryPayload) -> tuple[PlannedMessage, ...]:
    if payload.author_label:
        return _attributed_messages(payload)
    media = payload.media[:TELEGRAM_MEDIA_GROUP_LIMIT]
    album = len(media) >= 2 and all(item.media_type in {"photo", "video"} for item in media)
    caption = payload.text_chunks[0] if len(payload.text_chunks) == 1 else ""
    album_caption = f"{caption}\n\n原帖：{payload.post_url}" if caption else f"原帖：{payload.post_url}"
    combine = payload.template_layout == "auto" and len(payload.text_chunks) <= 1 and (
        (len(media) == 1 and len(caption) <= TELEGRAM_CAPTION_LIMIT)
        or (album and len(album_caption) <= TELEGRAM_CAPTION_LIMIT)
    )
    messages: list[PlannedMessage] = []
    if not combine:
        for index, chunk in enumerate(payload.text_chunks):
            messages.append(PlannedMessage("sendMessage", {
                "chat_id": payload.chat_id, "text": chunk,
                "reply_markup": payload.reply_markup if index == len(payload.text_chunks) - 1 else None,
            }))
    if media:
        link_on_media = combine or not payload.text_chunks
        if album:
            items = [{"type": item.media_type, "media": item.upload or item.url,
                      **({"caption": album_caption} if index == 0 and link_on_media else {})}
                     for index, item in enumerate(media)]
            messages.append(PlannedMessage("sendMediaGroup", {"chat_id": payload.chat_id, "media": items}))
        else:
            for index, item in enumerate(media):
                method, field = {"photo": ("sendPhoto", "photo"), "video": ("sendVideo", "video"),
                                 "animation": ("sendAnimation", "animation")}[item.media_type]
                params: dict[str, Any] = {"chat_id": payload.chat_id, field: item.upload or item.url}
                if combine and caption:
                    params["caption"] = caption
                if link_on_media and index == 0:
                    params["reply_markup"] = payload.reply_markup
                messages.append(PlannedMessage(method, params))
    if not messages:
        raise ValueError("delivery_content_empty")
    return tuple(messages)


def preview_messages(payload: DeliveryPayload) -> list[dict[str, Any]]:
    messages = []
    kinds = {"sendMessage": "text", "sendPhoto": "photo", "sendVideo": "video",
             "sendAnimation": "animation", "sendMediaGroup": "album"}
    for item in plan_messages(payload):
        params = item.params
        kind = kinds[item.method]
        media = params.get("media", [])
        text = str(media[0].get("caption", "")) if kind == "album" else str(params.get("text", params.get("caption", "")))
        entities = media[0].get("caption_entities", []) if kind == "album" else params.get("entities", params.get("caption_entities", []))
        messages.append({
            "kind": kind, "text": text,
            "media_types": [entry["type"] for entry in media] if kind == "album" else ([] if kind == "text" else [kind]),
            "original_link": bool(params.get("reply_markup")) or (not payload.author_label and kind == "album" and bool(text))
                             or any(entity.get("type") == "text_link" and entity.get("url") == payload.post_url for entity in entities),
            **({"entities": entities} if payload.author_label else {}),
        })
    return messages


@contextmanager
def prepare_media(payload: DeliveryPayload, cache: MediaCache) -> Iterator[DeliveryPayload]:
    with ExitStack() as files:
        deadline = time.monotonic() + cache.download_timeout_seconds
        prepared = []
        for item in payload.media[:TELEGRAM_MEDIA_GROUP_LIMIT]:
            upload = cache.prepare(item.url, item.media_type, deadline=deadline)
            files.enter_context(upload.file)
            prepared.append(replace(item, upload=upload))
        yield replace(payload, media=tuple(prepared))


class MessageSender:
    def __init__(self, api: TelegramApi, metrics=None):
        self._api = api
        self._metrics = metrics

    def send(self, payload: DeliveryPayload, on_primary_message: Callable[[int], None]) -> SendResult:
        if any(item.upload is None for item in payload.media[:TELEGRAM_MEDIA_GROUP_LIMIT]):
            raise ValueError("delivery_media_not_prepared")
        first_id: int | None = None
        text_sent = False
        for item in plan_messages(payload):
            if self._metrics is not None:
                self._metrics.publish_started(item.method)
            try:
                result = self._api.call(item.method, **item.params)
                message_id = result[0]["message_id"] if item.method == "sendMediaGroup" else result["message_id"]
                if type(message_id) is not int or message_id <= 0:
                    raise ValueError("invalid_send_response")
            except TelegramApiError as exc:
                if self._metrics is not None:
                    self._metrics.publish_finished(item.method, exc.error_code)
                    if item.method != 'sendMessage':
                        self._metrics.record([('media_failure',1)])
                if text_sent and item.method != "sendMessage" and exc.error_code == 400 and not is_permission_error(exc):
                    return SendResult(first_id, "telegram_media_fallback")
                raise
            except Exception:
                if self._metrics is not None:
                    self._metrics.publish_finished(item.method)
                raise
            if self._metrics is not None:
                self._metrics.publish_finished(item.method, 200, success=True)
            if first_id is None:
                first_id = message_id
                on_primary_message(message_id)
            text_sent = text_sent or item.method == "sendMessage"
        return SendResult(first_id)

    def send_text_only(self, payload: DeliveryPayload, on_primary_message: Callable[[int], None]) -> SendResult:
        return self.send(replace(payload, media=()), on_primary_message)

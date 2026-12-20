from __future__ import annotations

import logging
import re
import time
import unicodedata
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from apps.bot.telegram_api import (
    TelegramApi, TelegramApiError, TelegramPreflightError, TelegramPreflightTimeout, TelegramUpload,
    permission_denied,
)
from apps.runtime_guard import OperationTimeout, check_deadline, log_skip, suspend_interrupt
from apps.worker import post_capture
from apps.worker.media import MediaCache, MediaPreparationError

LOGGER = logging.getLogger("delivery-worker")
TELEGRAM_TEXT_LIMIT = 4000
TELEGRAM_CAPTION_LIMIT = 1000
TELEGRAM_MEDIA_GROUP_LIMIT = 10
ReceiptCallback = Callable[[int | None, list[dict[str, Any]]], None]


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
    reply_markup: dict[str, object]  # Older callers supply this field. Never forward a keyboard.
    media: tuple[DeliveryMedia, ...]
    template_layout: str = "auto"
    author_label: str | None = None
    warning_code: str | None = None
    published_label: str | None = None
    bot_username: str | None = None
    capture_allowed: bool = False
    capture_required: bool = False
    cache_scope: str | None = None

    @property
    def needs_capture(self) -> bool:
        return self.capture_allowed and (
            self.capture_required or (
                self.warning_code == "media_url_invalid_fallback" and not self.media
                and not any(chunk.strip() for chunk in self.text_chunks)
            )
        )


@dataclass(frozen=True)
class SendResult:
    message_id: int
    warning_code: str | None = None


@dataclass(frozen=True)
class PlannedMessage:
    method: str
    params: dict[str, Any]


def is_permission_error(exc: TelegramApiError) -> bool:
    return permission_denied(exc)


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _cluster_boundary(text: str, end: int, start: int) -> int:
    """Avoid tearing a combining mark, flag, skin tone or joined emoji across messages."""
    boundary = end
    while boundary > start:
        left, right = text[boundary - 1], text[boundary]
        if (unicodedata.category(right).startswith("M") or "\u200d" in (left, right)
                or "\U0001f3fb" <= right <= "\U0001f3ff" or (left == "\r" and right == "\n")):
            boundary -= 1
            continue
        if "\U0001f1e6" <= right <= "\U0001f1ff":
            first = boundary
            while first > start and "\U0001f1e6" <= text[first - 1] <= "\U0001f1ff":
                first -= 1
            boundary -= (boundary - first) % 2
        break
    return boundary if boundary > start else end


def split_text(text: str, limit: int) -> tuple[str, ...]:
    """Keep all original separators. Telegram entity offsets use UTF-16 units."""
    if type(limit) is not int or limit <= 0:
        raise ValueError("invalid_text_limit")
    if not text:
        return ()
    if _utf16_length(text) <= limit:
        return (text,)
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + (2 if ord(char) > 0xffff else 1))
    links = re.finditer(r"https?://[^\s<>]+", text, re.IGNORECASE)
    link = next(links, None)
    chunks = []
    start = 0
    while start < len(text):
        end = bisect_right(offsets, offsets[start] + limit) - 1
        if end <= start:
            raise ValueError("text_limit_too_small")
        if end < len(text):
            while link and link.end() <= end:
                link = next(links, None)
            if link and start < link.start() < end and offsets[link.end()] - offsets[link.start()] <= limit:
                end = link.start()
            else:
                # Prefer a nearby natural break without emitting tiny fragments.
                near = (start + end) // 2
                space = text.rfind("\n", near, end)
                if space < 0:
                    space = text.rfind(" ", near, end)
                if space >= 0:
                    end = space + 1
            end = _cluster_boundary(text, end, start)
        chunks.append(text[start:end])
        start = end
    return tuple(chunks)


def delivery_text(text: str, media_short_urls: list[str] | None) -> str:
    if not media_short_urls:
        return text
    confirmed = {url for url in media_short_urls if isinstance(url, str)}
    url_pattern = r"(?<![A-Za-z0-9_:/?%#=&.+-])https?://t\.co/[A-Za-z0-9]+(?![A-Za-z0-9_/?#=%&+-]|\.[A-Za-z0-9])"
    cleaned = re.sub(url_pattern, lambda match: "" if match[0] in confirmed else match[0], text)
    if cleaned == text:
        return text
    return "\n".join(line.rstrip() for line in cleaned.split("\n")).rstrip()


def _media_batches(media: tuple[DeliveryMedia, ...]) -> Iterator[list[DeliveryMedia]]:
    batch: list[DeliveryMedia] = []
    for item in media:
        if item.media_type not in {"photo", "video", "animation"}:
            raise ValueError("unsupported_media_type")
        if batch and (len(batch) == TELEGRAM_MEDIA_GROUP_LIMIT or item.media_type == "animation"):
            yield batch
            batch = []
        if item.media_type == "animation":
            yield [item]
        else:
            batch.append(item)
    if batch:
        yield batch


def publication_time(stamp: datetime) -> str:
    """Use Beijing time for all post footers. SQLite returns naive UTC."""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    beijing = stamp.astimezone(ZoneInfo("Asia/Shanghai"))
    return f"发布于 {beijing:%Y-%m-%d %H:%M} 北京时间"


def _footer(payload: DeliveryPayload) -> tuple[str, list[dict[str, Any]]]:
    """Build one footer with offsets relative to its start, never by searching user text."""
    author = f"— {payload.author_label}" if payload.author_label else ""
    text = "\n".join(filter(None, (author, payload.published_label)))
    entities = []
    if author:
        entities.append({"type": "italic", "offset": 0, "length": _utf16_length(author)})
    if payload.post_url:
        if not re.fullmatch(r"https://x\.com/(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+", payload.post_url):
            raise ValueError("invalid public post link")
        if text:
            text += "\n\n"
        label = "在 X 查看原帖"
        entities.append({"type": "text_link", "offset": _utf16_length(text),
                         "length": _utf16_length(label), "url": payload.post_url})
        text += label
        username = (payload.bot_username or "").removeprefix("@")
        if re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username):
            text += "  ·  "
            entities.append({"type": "text_link", "offset": _utf16_length(text),
                             "length": len(username) + 1, "url": f"https://t.me/{username}"})
            text += f"@{username}"
    return text, entities


def plan_messages(payload: DeliveryPayload) -> tuple[PlannedMessage, ...]:
    footer, entities = _footer(payload)
    footer_size = _utf16_length(footer)
    if footer_size > TELEGRAM_TEXT_LIMIT:
        raise ValueError("delivery_author_too_long")

    def positioned(text: str) -> list[dict[str, Any]]:
        start = _utf16_length(text) - footer_size
        return [{**entity, "offset": start + entity["offset"]} for entity in entities]

    chunks = [part for original in payload.text_chunks for part in split_text(original, TELEGRAM_TEXT_LIMIT)
              if part.strip()]
    batches = list(_media_batches(payload.media))
    body = chunks[0] if len(chunks) == 1 else ""
    combined = "\n\n".join(filter(None, (body, footer)))
    mixed = len(batches) > 1 and any(item.media_type == "animation" for item in payload.media)
    on_media = bool(batches) and _utf16_length(combined) <= TELEGRAM_CAPTION_LIMIT and (
        (payload.template_layout == "auto" and len(chunks) <= 1 and not mixed)
        # A standalone footer would commit a media-only post before we
        # know if any attachment is accepted, preventing a safe capture.
        or (not chunks and (not payload.author_label or payload.capture_allowed))
    )
    messages: list[PlannedMessage] = []
    if not on_media:
        if footer:
            if chunks and _utf16_length(chunks[-1]) + 2 + footer_size <= TELEGRAM_TEXT_LIMIT:
                chunks[-1] += f"\n\n{footer}"
            else:
                chunks.append(footer)
        for index, chunk in enumerate(chunks):
            params: dict[str, Any] = {"chat_id": payload.chat_id, "text": chunk}
            if payload.author_label:
                params["link_preview_options"] = {"is_disabled": True}
            if index == len(chunks) - 1 and entities:
                params["entities"] = positioned(chunk)
            messages.append(PlannedMessage("sendMessage", params))

    for index, batch in enumerate(batches):
        fields: dict[str, Any] = {}
        if on_media and index == 0 and combined:
            fields["caption"] = combined
            if entities:
                fields["caption_entities"] = positioned(combined)
        if len(batch) > 1:
            items = [{"type": item.media_type, "media": item.upload or item.url} for item in batch]
            items[0].update(fields)
            messages.append(PlannedMessage("sendMediaGroup", {"chat_id": payload.chat_id, "media": items}))
        else:
            item = batch[0]
            method = {"photo": "sendPhoto", "video": "sendVideo", "animation": "sendAnimation"}[item.media_type]
            messages.append(PlannedMessage(method, {
                "chat_id": payload.chat_id, item.media_type: item.upload or item.url, **fields,
            }))
    if not messages:
        raise ValueError("delivery_content_empty")
    return tuple(messages)


def _capture_payload(payload: DeliveryPayload, upload: TelegramUpload | None = None) -> DeliveryPayload:
    # A preview describes the single photo without fetching X or storing an image.
    return replace(payload, text_chunks=("X 原帖截图",), template_layout="auto",
                   media=(DeliveryMedia("photo", "", upload),), warning_code="post_capture_sent",
                   capture_allowed=False, capture_required=False)


def preview_messages(payload: DeliveryPayload) -> list[dict[str, Any]]:
    if payload.needs_capture:
        payload = _capture_payload(payload)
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
            "original_link": any(entity.get("type") == "text_link" and entity.get("url") == payload.post_url
                                 for entity in entities),
            "entities": entities,
        })
    return messages


@contextmanager
def prepare_media(payload: DeliveryPayload, cache: MediaCache, *,
                  allow_partial_on_transient: bool = False) -> Iterator[DeliveryPayload]:
    if payload.needs_capture:
        yield payload
        return
    with ExitStack() as files:
        try:
            check_deadline()
            deadline = time.monotonic() + cache.download_timeout_seconds
            prepared = []
            failure = None
            for item in payload.media:
                check_deadline()
                try:
                    if (item.media_type == "photo" and item.width and item.height
                            and (item.width + item.height > 10_000
                                 or max(item.width, item.height) > 20 * min(item.width, item.height))):
                        raise MediaPreparationError("media_size_invalid", retryable=False)
                    scope = {"scope": payload.cache_scope} if payload.cache_scope else {}
                    upload = cache.prepare(item.url, item.media_type, deadline=deadline, **scope)
                except MediaPreparationError as exc:
                    if exc.code == "media_timeout":
                        log_skip(LOGGER, "media.prepare", "timeout", post_id=payload.post_url)
                        raise TelegramPreflightTimeout() from None
                    log_skip(LOGGER, "media.prepare", "attachment_unavailable", post_id=payload.post_url)
                    if exc.retryable and not allow_partial_on_transient:
                        raise
                    failure = exc
                    continue
                files.enter_context(upload.file)
                prepared.append(replace(item, upload=upload))
            check_deadline()
            if failure and not prepared:
                raise failure
        except OperationTimeout:
            raise TelegramPreflightTimeout() from None
        # Keep the caller's send outside the preflight exception handler.
        yield replace(payload, media=tuple(prepared),
                      warning_code="media_partial_fallback" if failure else payload.warning_code)


def _text_fallback(payload: DeliveryPayload) -> DeliveryPayload:
    if not any(chunk.strip() for chunk in payload.text_chunks):
        if not re.fullmatch(r"https://x\.com/(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+", payload.post_url):
            raise ValueError("delivery_content_empty")
    return replace(payload, media=())


def _receipt_id(result: Any, chat_id: int) -> int:
    if not isinstance(result, dict):
        raise ValueError("invalid_send_response")
    message_id = result.get("message_id")
    chat = result.get("chat")
    if (type(message_id) is not int or not 0 < message_id <= 2**63 - 1
            or ("chat" in result and (not isinstance(chat, dict) or type(chat.get("id")) is not int
                                      or chat["id"] != chat_id))):
        raise ValueError("invalid_send_response")
    return message_id


def _receipt_part(item: PlannedMessage, result: Any, seen: set[int]) -> dict[str, Any]:
    """Salvage valid IDs even when the first album entry is missing or malformed."""
    album = item.method == "sendMediaGroup"
    expected = len(item.params["media"]) if album else 1
    entries = result if isinstance(result, list) else [result]
    ids: list[int | None] = []
    # A malformed response must not turn the receipt log into unbounded storage.
    for entry in entries[:TELEGRAM_MEDIA_GROUP_LIMIT]:
        try:
            number = _receipt_id(entry, item.params["chat_id"])
        except ValueError:
            ids.append(None)
            continue
        ids.append(None if number in seen else number)
        seen.add(number)
    ids.extend([None] * (expected - len(ids)))
    # A bare ID can prevent a replay but cannot prove which channel received it.
    complete = (isinstance(result, list) == album and len(entries) == expected
                and None not in ids and all("chat" in entry for entry in entries))
    return {"method": item.method, "expected": expected, "message_ids": ids, "complete": complete}


class MessageSender:
    def __init__(self, api: TelegramApi, metrics=None, *, before_request: Callable[[], None] | None = None,
                 before_capture: Callable[[], None] | None = None, on_receipts: ReceiptCallback | None = None):
        self._api = api
        self._metrics = metrics
        self._before_request = before_request
        self._before_capture = before_capture or before_request
        self._on_receipts = on_receipts

    def _request(self, item: PlannedMessage) -> Any:
        if self._before_request:
            self._before_request()
        if self._metrics is not None:
            self._metrics.publish_started(item.method)
        try:
            try:
                check_deadline()
            except OperationTimeout:
                raise TelegramPreflightTimeout() from None
            return self._api.call(item.method, **item.params)
        except TelegramApiError as exc:
            if self._metrics is not None:
                self._metrics.publish_finished(item.method, exc.error_code)
                if item.method != "sendMessage":
                    self._metrics.record([("media_failure", 1)])
            raise
        except Exception:
            if self._metrics is not None:
                self._metrics.publish_finished(item.method)
            raise

    def send(self, payload: DeliveryPayload, on_primary_message: Callable[[int], None] | None = None) -> SendResult:
        if on_primary_message is None and self._on_receipts is None:
            raise ValueError("missing_receipt_callback")
        if payload.needs_capture:
            return self._capture(payload, on_primary_message)
        return self._send(payload, on_primary_message)

    def _capture(self, payload: DeliveryPayload, on_primary_message: Callable[[int], None] | None) -> SendResult:
        if not payload.capture_allowed or not payload.post_url:
            raise ValueError("capture_not_allowed")
        # Validate the link and caption before opening a browser. Recheck the
        # live permissions again in _request after the page has loaded.
        plan = plan_messages(_capture_payload(payload))
        if len(plan) != 1 or plan[0].method != "sendPhoto":
            raise ValueError("invalid_capture_caption")
        if self._before_capture:
            self._before_capture()
        try:
            check_deadline()
            upload = post_capture.capture_post(payload.post_url)
        except OperationTimeout:
            raise TelegramPreflightTimeout() from None
        with upload.file:
            return self._send(_capture_payload(payload, upload), on_primary_message, capturing=True)

    def _send(self, payload: DeliveryPayload, on_primary_message: Callable[[int], None] | None, *,
              capturing: bool = False) -> SendResult:
        try:
            check_deadline()
            if any(item.upload is None for item in payload.media):
                raise ValueError("delivery_media_not_prepared")
            pending = deque(plan_messages(payload))
        except OperationTimeout:
            raise TelegramPreflightTimeout() from None
        first_id: int | None = None
        parts: list[dict[str, Any]] = []
        seen: set[int] = set()
        media_sent = False
        rejected = False
        while pending:
            item = pending.popleft()
            try:
                result = self._request(item)
            except TelegramPreflightTimeout:
                if first_id is not None:
                    raise OperationTimeout("partial delivery interrupted") from None
                raise
            except TelegramApiError as exc:
                # Never replace a partial delivery, an ambiguous result, or
                # a rejected screenshot with another screenshot.
                if (capturing or is_permission_error(exc) or exc.description == "invalid_response"
                        or (exc.error_code not in {400, 413} and not isinstance(exc, TelegramPreflightError))):
                    raise
                if item.method == "sendMessage":
                    if first_id is None and payload.capture_allowed and exc.description == "content_rejected":
                        return self._capture(payload, on_primary_message)
                    raise
                log_skip(LOGGER, "telegram.media", "attachment_rejected", post_id=payload.post_url)
                rejected = True
                if first_id is None:
                    if payload.capture_allowed and not any(part.strip() for part in payload.text_chunks):
                        if not pending:
                            return self._capture(payload, on_primary_message)
                        # Carry the sole caption forward to the next batch.
                        count = len(item.params["media"]) if item.method == "sendMediaGroup" else 1
                        payload = replace(payload, media=payload.media[count:])
                        pending = deque(plan_messages(payload))
                        continue
                    fallback = plan_messages(_text_fallback(payload))
                    pending.extendleft(reversed(fallback))
                continue

            try:
                with suspend_interrupt():
                    part = _receipt_part(item, result, seen)
                    parts.append(part)
                    if first_id is None:
                        first_id = next((value for value in part["message_ids"] if value is not None), None)
                    # The durable callbacks write the legacy ID and every known
                    # part atomically before another network request may start.
                    if self._on_receipts:
                        self._on_receipts(first_id, parts.copy())
                    if len(parts) == 1 and first_id is not None and on_primary_message:
                        on_primary_message(first_id)
                if not part["complete"]:
                    raise ValueError("invalid_album_response" if item.method == "sendMediaGroup"
                                     else "invalid_send_response")
            except Exception:
                if self._metrics is not None:
                    self._metrics.publish_finished(item.method)
                raise
            if self._metrics is not None:
                self._metrics.publish_finished(item.method, 200, success=True)
            media_sent |= item.method != "sendMessage"
        if first_id is None:
            raise ValueError("delivery_content_empty")
        warning = payload.warning_code
        if rejected:
            warning = "media_partial_fallback" if media_sent else "telegram_media_fallback"
        return SendResult(first_id, warning)

    def send_text_only(self, payload: DeliveryPayload, on_primary_message: Callable[[int], None]) -> SendResult:
        return self.send(_text_fallback(payload), on_primary_message)

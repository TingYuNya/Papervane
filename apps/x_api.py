from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import logging
import math
from decimal import Decimal
import socket
import time
from dataclasses import dataclass
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, HTTPRedirectHandler, build_opener

from apps.credential_health import begin_observation, finish_observation
from apps.network_deadline import SocketDeadline, TimedHandler, TimedProxy, remaining
from apps.runtime_guard import OperationTimeout, check_deadline, log_skip, remaining_timeout

logger = logging.getLogger(__name__)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def urlopen(request, *, timeout):
    stream_end = getattr(request, "stream_end", None)
    end = time.monotonic() + remaining_timeout(timeout)
    guard = request.guard = SocketDeadline(min(end, stream_end) if stream_end is not None else end)
    try:
        opener = build_opener(NoRedirect, TimedHandler(), TimedProxy())
        try:
            response = opener.open(request, timeout=remaining(guard.end))
        except HTTPError as exc:
            exc.close()  # Only status and headers are used, never a remote error body.
            remaining(guard.end)
            raise
        with response:
            remaining(guard.end)
            if stream_end is not None:
                guard.set_end(stream_end)
                response.stream_guard = guard
                response.stream_end = stream_end
            yield response
            if stream_end is None:
                remaining(guard.end)
    finally:
        guard.stop()


@dataclass
class XApiError(RuntimeError):
    status_code: int | None
    title: str
    detail: str
    retry_after: int | None = None

    def __str__(self) -> str:
        return f"X API failed ({self.status_code or 'network'}): {self.title}"


@dataclass(frozen=True)
class XUser:
    id: str
    username: str
    name: str
    profile_image_url: str | None = None


@dataclass(frozen=True)
class XStreamRule:
    id: str
    value: str
    tag: str | None


@dataclass(frozen=True)
class XPostEnvelope:
    data: dict[str, Any]
    includes: dict[str, Any]
    matching_rules: tuple[dict[str, Any], ...] = ()


class XPostPage(list[XPostEnvelope]):
    """A list for legacy consumers, with an optional continuation for the collector."""

    def __init__(self, items: Iterable[XPostEnvelope] = (), *, next_token: str | None = None,
                 truncated: bool = False, is_fallback: bool = False,
                 primary_retry_after: int | None = None) -> None:
        super().__init__(items)
        self.next_token = next_token
        self.truncated = truncated
        # Even a complete fallback snapshot cannot confirm the primary cursor.
        self.is_fallback = is_fallback
        self.primary_retry_after = primary_retry_after


_COMMON_FIELDS = (
    "id,text,article,attachments,card_uri,community_id,conversation_id,created_at,"
    "entities,paid_partnership,possibly_sensitive,withheld"
)
_COMMON_EXPANSIONS = (
    "attachments.media_keys,attachments.poll_ids,author_id,in_reply_to_user_id,"
    "article.cover_media,article.media_entities"
)
POST_FIELDS = _COMMON_FIELDS + ",author_id,edit_history_tweet_ids,in_reply_to_user_id,note_tweet,referenced_tweets"
POST_EXPANSIONS = (
    _COMMON_EXPANSIONS + ",referenced_tweets.id,referenced_tweets.id.attachments.media_keys,"
    "referenced_tweets.id.author_id"
)
MEDIA_FIELDS = "alt_text,height,media_key,preview_image_url,type,url,variants,width"


def _post_query(*, post_names: bool = False) -> dict[str, str]:
    # The stream and legacy timeline use tweet.fields. Newer timeline deployments
    # document post.fields with a different expansion vocabulary.
    query = {
        "media.fields": MEDIA_FIELDS,
        "poll.fields": "id,options,end_datetime,voting_status,duration_minutes",
        "user.fields": "id,username,protected,withheld",
    }
    if post_names:
        query["post.fields"] = _COMMON_FIELDS + ",note_post,article_title"
        query["expansions"] = _COMMON_EXPANSIONS + ",referenced_posts,edit_history_post_ids"
    else:
        query["tweet.fields"] = POST_FIELDS
        query["expansions"] = POST_EXPANSIONS
    return query


def _read_chunk(response: Any, size: int, timeout: float) -> bytes:
    """Tighten urllib's socket timeout as a response or stream frame ages."""
    timeout = remaining_timeout(timeout)
    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    if isinstance(sock, socket.socket):
        sock.settimeout(timeout)
    guard = getattr(response, "stream_guard", None)
    if guard is not None:
        guard.set_end(min(response.stream_end, time.monotonic() + timeout))
    chunk = response.read1(size)
    if guard is not None and time.monotonic() < response.stream_end:
        guard.set_end(response.stream_end)
    check_deadline()
    return chunk


class XApi:
    provider_name = "x_api"
    supports_stream = True
    supports_pagination = True

    def __init__(self, bearer_token: str, *, timeout_seconds: int = 20, observer=None, budget=None, credential_observer=None) -> None:
        self._credential_observer = credential_observer
        self._budget = budget
        self._bearer_token = bearer_token
        self._timeout_seconds = timeout_seconds
        self._base_url = "https://api.x.com"
        self._observer = observer
        self._timeline_post_names = False

    def _check_budget(self, *, stream=False):
        if self._budget is None:
            return
        from apps.platform_policy import RequestLimitReached, PolicyUnavailable
        try:
            self._budget.check_stream() if stream else self._budget.reserve()
        except RequestLimitReached as exc:
            raise XApiError(429, 'local_request_limit', '本地 UTC 日请求上限已达到') from exc
        except PolicyUnavailable as exc:
            raise XApiError(None, 'local_budget_unavailable', '本地请求预算暂不可用') from exc

    def _observe(self, event, status=None):
        if self._observer:
            try:
                self._observer(event, status)
            except Exception:
                pass

    def get_tweet_usage(self):
        return self._request("GET", "/2/usage/tweets?days=7&usage.fields=project_id,project_usage,project_cap,cap_reset_day,daily_project_usage", usage_response=True)

    def get_credit_usage(self):
        return self._request("GET", "/2/usage/credits", usage_response=True)

    def lookup_user(self, username: str) -> XUser:
        payload = self._request(
            "GET",
            f"/2/users/by/username/{quote(username, safe='')}?user.fields=id,name,username,profile_image_url",
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and any(
                isinstance(error, dict) and error.get("title") == "Not Found Error" for error in errors
            ):
                raise XApiError(404, "not_found", "X 用户不存在")
            raise XApiError(None, "invalid_response", "X API 用户响应缺少 data")
        user_id = data.get("id")
        resolved_username = data.get("username")
        name = data.get("name")
        if not all(isinstance(value, str) and value for value in (user_id, resolved_username, name)):
            raise XApiError(None, "invalid_response", "X API 用户响应字段无效")
        return XUser(id=user_id, username=resolved_username, name=name, profile_image_url=data.get("profile_image_url") if isinstance(data.get("profile_image_url"), str) else None)

    def iter_filtered_stream(
        self,
        *,
        stop_after_seconds: int,
        should_stop: Callable[[], bool] | None = None,
    ) -> Iterator[XPostEnvelope]:
        query = urlencode(_post_query())
        request = Request(
            f"{self._base_url}/2/tweets/search/stream?{query}",
            headers={
                "Authorization": f"Bearer {self._bearer_token}",
                "Accept": "application/json",
                "User-Agent": "RelayDesk/0.5",
            },
            method="GET",
        )
        started_at = time.monotonic()
        request.stream_end = started_at + stop_after_seconds
        check_deadline()
        self._check_budget()
        self._observe("attempt")
        credential_ticket = begin_observation(self._credential_observer)
        try:
            with urlopen(request, timeout=remaining_timeout(30)) as response:
                finish_observation(self._credential_observer, credential_ticket, 200, success=True)
                self._observe("stream_connected")
                pending = bytearray()
                frame_limit = 8 * 1024 * 1024
                frame_end = None
                invalid_frames = 0
                while time.monotonic() - started_at < stop_after_seconds and not (should_stop and should_stop()):
                    check_deadline()
                    self._check_budget(stream=True)
                    if time.monotonic() - started_at >= stop_after_seconds or (should_stop and should_stop()):
                        break
                    newline = pending.find(b"\n")
                    if newline < 0:
                        if len(pending) > frame_limit:
                            log_skip(logger, "x.stream", "frame_too_large")
                            raise XApiError(None, "invalid_response", "X Stream 单帧超过大小限制")
                        now = time.monotonic()
                        if frame_end is None:
                            frame_end = now + 30
                        left = min(started_at + stop_after_seconds, frame_end) - now
                        if left <= 0:
                            raise TimeoutError("stream frame exceeded deadline")
                        chunk = _read_chunk(response, min(65536, frame_limit + 1 - len(pending)), left)
                        if time.monotonic() - started_at >= stop_after_seconds or (should_stop and should_stop()):
                            break
                        if time.monotonic() >= frame_end:
                            raise TimeoutError("stream frame exceeded deadline")
                        self._check_budget(stream=True)
                        if chunk:
                            pending.extend(chunk)
                            continue
                        if not pending:
                            if invalid_frames:
                                raise XApiError(None, "invalid_response", "X Stream 返回了无效事件")
                            raise XApiError(None, "stream_disconnected", "X Filtered Stream 连接已关闭")
                        line = bytes(pending)
                        pending.clear()
                    else:
                        line = bytes(pending[:newline])
                        del pending[:newline + 1]
                    frame_end = None
                    self._observe("stream_activity")
                    if not line.strip():
                        self._observe("stream_keepalive")
                        continue
                    try:
                        payload = json.loads(line)
                    except (ValueError, RecursionError):
                        payload = None
                    data = payload.get("data") if isinstance(payload, dict) else None
                    if isinstance(data, dict):
                        invalid_frames = 0
                        if time.monotonic() - started_at >= stop_after_seconds or (should_stop and should_stop()):
                            break
                        includes = payload.get("includes")
                        matching_rules = payload.get("matching_rules")
                        yield XPostEnvelope(
                            data=data,
                            includes=includes if isinstance(includes, dict) else {},
                            matching_rules=tuple(
                                item for item in matching_rules if isinstance(item, dict)
                            ) if isinstance(matching_rules, list) else (),
                        )
                    elif isinstance(payload, dict) and payload.get("errors"):
                        raise XApiError(400, "stream_event_error", "X Stream 返回错误事件")
                    else:
                        invalid_frames += 1
                        log_skip(logger, "x.stream", "invalid_frame")
                        if invalid_frames >= 8:
                            raise XApiError(None, "invalid_response", "X Stream 连续返回无效事件")
        except OperationTimeout:
            log_skip(logger, "x.stream", "deadline")
            raise
        except HTTPError as exc:
            finish_observation(self._credential_observer, credential_ticket, exc.code)
            self._observe("http_error", exc.code)
            raise self._http_error(exc) from None
        except (URLError, OSError, http.client.HTTPException):
            finish_observation(self._credential_observer, credential_ticket)
            if time.monotonic() >= request.stream_end:
                return
            self._observe("network_error")
            log_skip(logger, "x.stream", "network_or_timeout")
            raise XApiError(None, "network_unavailable", "X Filtered Stream 网络不可用") from None

        except XApiError:
            self._observe("stream_error")
            raise
        finally:
            self._observe("stream_disconnected")

    def fetch_user_posts(
        self, x_user_id: str, *, username: str | None = None, since_id: str | None = None,
        start_time: str | None = None, max_pages: int = 3, pagination_token: str | None = None,
        return_page: bool = False,
    ) -> list[XPostEnvelope]:
        if bool(since_id) == bool(start_time):
            raise ValueError("Exactly one timeline boundary is required")
        envelopes: list[XPostEnvelope] = []
        previous_tokens: set[str] = set()
        for _ in range(max_pages):
            params = {"max_results": "100"}
            params["since_id" if since_id else "start_time"] = since_id or start_time
            if pagination_token:
                previous_tokens.add(pagination_token)
                params["pagination_token"] = pagination_token
            path = f"/2/users/{quote(x_user_id, safe='')}/tweets?"
            post_names = self._timeline_post_names
            try:
                payload = self._request("GET", path + urlencode(params | _post_query(post_names=post_names)))
            except XApiError as exc:
                if exc.status_code != 400 or post_names or pagination_token:
                    raise
                payload = self._request("GET", path + urlencode(params | _post_query(post_names=True)))
                self._timeline_post_names = True
            data = payload.get("data", [])
            if not data and payload.get("errors"):
                raise XApiError(None, "invalid_response", "X 用户时间线返回错误")
            if not isinstance(data, list) or len(data) > 100:
                raise XApiError(None, "invalid_response", "X 用户时间线响应字段无效")
            includes = payload.get("includes")
            safe_includes = includes if isinstance(includes, dict) else {}
            for item in data:
                if isinstance(item, dict):
                    envelopes.append(XPostEnvelope(data=item, includes=safe_includes))
                else:
                    log_skip(logger, "x.timeline", "invalid_post", source_id=x_user_id)
            meta = payload.get("meta")
            pagination_token = meta.get("next_token") if isinstance(meta, dict) else None
            if pagination_token is not None and (
                not isinstance(pagination_token, str) or len(pagination_token) > 4096
                or not pagination_token.isprintable() or pagination_token in previous_tokens
            ):
                raise XApiError(None, "invalid_response", "X 用户时间线分页信息无效")
            if return_page:
                return XPostPage(envelopes, next_token=pagination_token or None)
            if not pagination_token:
                return envelopes
        raise XApiError(
            None,
            "compensation_page_limit",
            "X 用户时间线补偿超过分页上限；请提高 X_COMPENSATION_MAX_PAGES 后重试",
        )

    def list_stream_rules(self) -> list[XStreamRule]:
        payload = self._request("GET", "/2/tweets/search/stream/rules")
        data = payload.get("data") or []
        if not isinstance(data, list):
            raise XApiError(None, "invalid_response", "X API 流规则响应字段无效")
        return [self._parse_stream_rule(item) for item in data]

    def add_stream_rules(self, rules: list[dict[str, str]]) -> list[XStreamRule]:
        if not rules:
            return []
        payload = self._request("POST", "/2/tweets/search/stream/rules", {"add": rules})
        self._raise_rule_errors(payload)
        data = payload.get("data") or []
        if not isinstance(data, list):
            raise XApiError(None, "invalid_response", "X API 新增流规则响应字段无效")
        return [self._parse_stream_rule(item) for item in data]

    def delete_stream_rules(self, rule_ids: list[str]) -> None:
        if not rule_ids:
            return
        payload = self._request("POST", "/2/tweets/search/stream/rules", {"delete": {"ids": rule_ids}})
        self._raise_rule_errors(payload)

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None, *, usage_response=False) -> dict[str, Any]:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self._bearer_token}",
            "Accept": "application/json",
            "User-Agent": "RelayDesk/0.5",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self._base_url + path, data=data, headers=headers, method=method)
        check_deadline()
        self._check_budget()
        self._observe("attempt")
        credential_ticket = begin_observation(self._credential_observer)
        try:
            deadline = time.monotonic() + 30
            limit = (1 if usage_response else 8) * 1024 * 1024
            with urlopen(request, timeout=remaining_timeout(min(self._timeout_seconds, 30))) as response:
                raw = bytearray()
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("X response deadline")
                    chunk = _read_chunk(response, min(65536, limit + 1 - len(raw)), min(left, self._timeout_seconds))
                    if time.monotonic() >= deadline:
                        raise TimeoutError("X response deadline")
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > limit:
                        raise XApiError(None, "invalid_response", "X API 响应超过大小限制")
                result = json.loads(raw, parse_float=Decimal) if usage_response else json.loads(raw)
        except OperationTimeout:
            finish_observation(self._credential_observer, credential_ticket)
            log_skip(logger, "x.request", "deadline")
            raise
        except HTTPError as exc:
            finish_observation(self._credential_observer, credential_ticket, exc.code)
            self._observe("http_error", exc.code)
            raise self._http_error(exc) from None
        except (URLError, OSError, http.client.HTTPException):
            finish_observation(self._credential_observer, credential_ticket)
            self._observe("network_error")
            raise XApiError(None, "network_unavailable", "无法连接 X API") from None
        except XApiError:
            finish_observation(self._credential_observer, credential_ticket)
            raise
        except (ValueError, UnicodeDecodeError, RecursionError):
            finish_observation(self._credential_observer, credential_ticket)
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "X API 返回了无效 JSON") from None
        if not isinstance(result, dict):
            finish_observation(self._credential_observer, credential_ticket)
            raise XApiError(None, "invalid_response", "X API 返回格式无效")
        finish_observation(self._credential_observer, credential_ticket, 200, success=True)
        return result

    @staticmethod
    def _http_error(exc: HTTPError) -> XApiError:
        title = "credential_rejected" if exc.code == 401 else "access_denied" if exc.code == 403 else "rate_limited" if exc.code == 429 else "http_error"
        retry_after_value = exc.headers.get("Retry-After")
        retry_after = (min(int(retry_after_value), 86400) if isinstance(retry_after_value, str)
                       and retry_after_value.isascii() and retry_after_value.isdecimal()
                       and len(retry_after_value) <= 8 else None)
        reset = exc.headers.get("x-rate-limit-reset")
        remaining_requests = exc.headers.get("x-rate-limit-remaining")
        if (exc.code == 429 and remaining_requests in (None, "0") and isinstance(reset, str) and reset.isascii()
                and reset.isdecimal() and len(reset) <= 12):
            remaining = math.ceil(int(reset) - time.time())
            if remaining > 0:
                retry_after = max(retry_after or 0, min(remaining, 86400))
        return XApiError(exc.code, title, "X API 请求失败", retry_after)

    @staticmethod
    def _parse_stream_rule(payload: Any) -> XStreamRule:
        if not isinstance(payload, dict):
            raise XApiError(None, "invalid_response", "X API 流规则格式无效")
        rule_id = payload.get("id")
        value = payload.get("value")
        tag = payload.get("tag")
        if not isinstance(rule_id, str) or not rule_id or not isinstance(value, str) or not value:
            raise XApiError(None, "invalid_response", "X API 流规则字段无效")
        return XStreamRule(id=rule_id, value=value, tag=tag if isinstance(tag, str) else None)

    @staticmethod
    def _raise_rule_errors(payload: dict[str, Any]) -> None:
        errors = payload.get("errors")
        if errors:
            detail = "X API 流规则返回错误"
            raise XApiError(400, "stream_rule_rejected", detail)

"""历史任务每次仅查验账号并读取指定的一页，不切换来源或自动重试。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TypeGuard
from urllib.parse import urlencode

from apps.x_api import XApi, XApiError, XPostEnvelope, XPostPage, _post_query
from apps.x_providers import MAX_CURSOR_LENGTH, NUMERIC_ID_RE, X_USERNAME_RE, FxTwitterProvider


def _utc(value: object) -> datetime:
    if isinstance(value, str) and len(value) <= 64:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() == timedelta(0):
                return parsed
        except ValueError:
            pass
    raise XApiError(None, "invalid_time", "需要带 UTC 时区的 ISO 日期时间")


def _check_cursor(token: object, mode: str, previous: str | None = None) -> None:
    if token is None:
        return
    limit = MAX_CURSOR_LENGTH if mode == "free" else 4096
    if (not isinstance(token, str) or not 0 < len(token) <= limit or token == previous
            or not token.isascii() or not token.isprintable() or " " in token or "\\" in token):
        raise XApiError(None, "invalid_cursor", "历史分页标记无效或重复")


def _valid_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and NUMERIC_ID_RE.fullmatch(value) is not None and int(value) > 0


def _check_author(job: dict, author: object, username: object) -> str:
    if (not _valid_id(author)
            or not isinstance(username, str) or not X_USERNAME_RE.fullmatch(username)
            or username.lower() != job["username"].lower() or job.get("author") not in (None, author)):
        raise XApiError(None, "author_mismatch", "账号身份与任务不符，请核对用户名和数字 ID")
    return author


def _paid_page(job: dict, bearer: str, before_request) -> tuple[list[XPostEnvelope], str | None, str]:
    if (not isinstance(bearer, str) or not bearer or not bearer.isascii()
            or not bearer.isprintable() or " " in bearer):
        raise XApiError(None, "invalid_credential", "请配置有效的 X Bearer Token")
    api = XApi(bearer)
    username = job["username"]
    # 常规 lookup_user 未请求账号保护状态，历史采集需单独核验。
    before_request()
    profile = api._request("GET", f"/2/users/by/username/{username}?user.fields=id,username,protected,withheld")
    user = profile.get("data")
    if not isinstance(user, dict) or profile.get("errors"):
        raise XApiError(None, "invalid_response", "无法确认 X 账号身份")
    if user.get("protected") is not False or user.get("withheld"):
        raise XApiError(403, "access_denied", "无法确认该账号公开可见")
    author = _check_author(job, user.get("id"), user.get("username"))

    params = _post_query(post_names=True)
    params.update(query=f"from:{username}", start_time=job["start"], end_time=job["end"],
                  max_results="100", sort_order="recency")
    if job.get("cursor"):
        params["next_token"] = job["cursor"]
    before_request()
    payload = api._request("GET", "/2/tweets/search/all?" + urlencode(params))
    meta = payload.get("meta")
    data = payload.get("data", [])
    includes = payload.get("includes", {})
    if (not isinstance(meta, dict) or not isinstance(includes, dict)
            or not isinstance(data, list) or len(data) > 100
            or type(meta.get("result_count", 0)) is not int
            or meta.get("result_count", len(data)) != len(data)
            or (not data and (payload.get("errors") or meta.get("result_count") != 0))):
        raise XApiError(None, "invalid_response", "X 历史搜索结果或分页信息无效")
    users = includes.get("users", [])
    if not isinstance(users, list):
        raise XApiError(None, "invalid_response", "X 历史搜索账号信息无效")
    for actor in users:
        if isinstance(actor, dict) and actor.get("id") == author:
            if actor.get("protected") or actor.get("withheld"):
                raise XApiError(403, "access_denied", "账号已受限")
            _check_author(job, author, actor.get("username"))
    return [XPostEnvelope(post if isinstance(post, dict) else {}, includes) for post in data], meta.get("next_token"), author


class ArchivePage(list[XPostEnvelope]):
    skipped = 0


def fetch_page(job: dict, bearer: str, *, before_request=lambda: None) -> tuple[list[XPostEnvelope], str | None, str]:
    mode, username, cursor = job.get("mode"), job.get("username"), job.get("cursor")
    if mode not in ("free", "paid") or not isinstance(username, str) or not X_USERNAME_RE.fullmatch(username):
        raise XApiError(None, "invalid_job", "请核对采集模式和 X 用户名")
    if _utc(job.get("start")) >= _utc(job.get("end")):
        raise XApiError(None, "invalid_time", "开始时间必须早于结束时间")
    _check_cursor(cursor, mode)
    if (job.get("author") is not None or cursor is not None) and not _valid_id(job.get("author")):
        raise XApiError(None, "author_mismatch", "无法核对原账号，请重新创建任务")
    if mode == "paid":
        posts, token, author = _paid_page(job, bearer, before_request)
    else:
        provider = FxTwitterProvider()
        before_request()
        user = provider.lookup_user(username)
        author = _check_author(job, user.id, user.username)
        # 仅传数字 ID，避免时间线按用户名接受缺少作者 ID 的同名帖子。
        before_request()
        page = provider.fetch_user_posts(author, start_time=job["start"], max_pages=1,
                                         pagination_token=cursor, return_page=True)
        if not isinstance(page, XPostPage) or page.truncated:
            raise XApiError(None, "invalid_cursor", "FxTwitter 分页中断")
        posts, token = list(page), page.next_token
    _check_cursor(token, mode, cursor)
    valid = ArchivePage()
    for post in posts:
        try:
            if post.data.get("author_id") != author or not _valid_id(post.data.get("id")):
                raise XApiError(None, "invalid_response", "帖子身份无效")
            _utc(post.data.get("created_at"))
        except XApiError:
            valid.skipped += 1
        else:
            valid.append(post)
    if posts and not valid and not token and not job.get("pages"):
        raise XApiError(None, "invalid_response", "末页没有可核对的帖子")
    return valid, token, author

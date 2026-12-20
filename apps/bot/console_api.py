"""Run existing HTTP handlers in process. Never mint a public Bot login endpoint."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import timedelta
import logging
import re

import httpx
from sqlalchemy import delete

from apps.api.app.auth.service import is_formal_user
from apps.api.app.auth.session import create_web_session, current_authority
from apps.api.app.db import TelegramUser, WebSession
from apps.api.app.db.models import utc_now
from apps.runtime_guard import log_skip
from .console_ui import MenuError

LOGGER = logging.getLogger("telegram-bot")
UNCONFIRMED = "未能确认操作结果，请先查看最新记录，勿直接重复提交。"


class LocalAPI:
    def __init__(self, application):
        self.app = application

    @contextmanager
    def as_user(self, user: dict, *, authority: str | None = None):
        """One short, unshared session per interaction, created only if a route is used."""
        state = self.app.state
        settings = state.settings
        raw = session_id = None

        def request(method, path, payload=None, *, params=None):
            nonlocal raw, session_id
            # Paths are selected by page code. Queries and user inputs are always encoded separately.
            if not re.fullmatch(r"/[a-zA-Z0-9_/-]+", path) or "//" in path:
                raise MenuError("目标编号有误，请重新选择。")
            if not raw:
                with state.database.session_factory() as db:
                    account = db.get(TelegramUser, user["id"])
                    if not is_formal_user(db, account) or account.telegram_id != user["telegram_id"]:
                        raise MenuError("账户已发生变化，请点下方「主菜单」。")
                    if account.is_platform_admin != bool(user.get("is_platform_admin")) or (
                            account.is_platform_admin and current_authority(db, account) != authority):
                        raise MenuError("管理员授权已变化，请点下方「主菜单」。")
                    session, raw = create_web_session(db, account, settings)
                    session.expires_at = min(session.expires_at, utc_now() + timedelta(minutes=15))
                    session_id = session.id
                    db.commit()
            req = httpx.Request(
                method, "https://papervane.invalid/api/v1" + path, params=params, json=payload,
                headers={"origin": settings.allowed_origins[0]},
                cookies={settings.session_cookie_name: raw},
            )
            try:
                response = asyncio.run(self._dispatch(req))
                if response.is_success:
                    return response.json() if response.content else None
                if 400 <= response.status_code < 500 or (
                    response.status_code == 503 and ("/x-sources" in path or path.endswith("/x-credential"))
                ):
                    detail = response.json().get("detail")
                    if isinstance(detail, dict):
                        detail = detail.get("message")
                    if detail == "请先在工作空间设置中配置 X API 凭证":
                        raise MenuError("请在「运行检查」→「采集与诊断」→「X 凭据」载入服务器预设的凭据，再添加账号。")
                    # Only short first-party explanations. No validation payloads, URLs or secrets.
                    if (isinstance(detail, str) and len(detail) <= 240 and re.search(r"[\u4e00-\u9fff]", detail)
                            and not re.search(r"https?://|[A-Za-z0-9_=-]{30,}|[\n\r]", detail)):
                        raise MenuError(detail)
                    raise MenuError("操作未通过，请检查输入、当前权限和最新状态。")
            except MenuError:
                raise
            except Exception:
                log_skip(LOGGER, "bot", "local_request_error")
                raise MenuError(UNCONFIRMED) from None
            log_skip(LOGGER, "bot", "local_response_error")
            raise MenuError(UNCONFIRMED if method != "GET" else "暂时无法读取状态，请稍后再试。")

        try:
            yield request
        finally:
            if session_id is not None:
                with state.database.session_factory() as db:
                    db.execute(delete(WebSession).where(WebSession.id == session_id))
                    db.commit()

    async def _dispatch(self, request):
        # ASGITransport cannot open a network connection or follow redirects.
        # Direct dispatch also avoids HTTP client URL/query access logs.
        async with httpx.ASGITransport(app=self.app) as transport:
            response = await transport.handle_async_request(request)
            await response.aread()
            return response

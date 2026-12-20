"""Local preview. The launcher starts this module in a clean, disposable process."""

from __future__ import annotations

import argparse
import os
import secrets
import socket
import sys
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from apps.api.app.auth.service import ensure_personal_workspace, upsert_telegram_user
from apps.api.app.auth.telegram import TelegramMiniAppUser
from apps.api.app.config import Settings
from apps.api.app.db import (
    Base, ChannelAuthorization, ChannelStatus, DeliveryTask, DeliveryTaskStatus, PlatformPolicy, Subscription,
    SubscriptionStatus, TelegramChannel, WorkspaceXSource, XSource, XSourceStatus,
)
from apps.api.app.main import create_app
from apps.collector.posts import PostIngestor
from scripts.sample_posts import PreviewMedia, PreviewTelegram, examples


def seed(app) -> None:
    database = app.state.database
    settings = app.state.settings
    Base.metadata.create_all(database.engine)
    with database.session_factory() as db:
        db.add(PlatformPolicy(id=1))
        user = upsert_telegram_user(db, TelegramMiniAppUser(
            id=settings.demo_telegram_user_id, first_name=settings.demo_user_first_name,
            username=settings.demo_user_username,
        ), is_demo=True)
        space = ensure_personal_workspace(db, user)
        space.name = "星空观察室 · 本机体验"
        channels = [TelegramChannel(workspace_id=space.id, telegram_chat_id=-8001 - i, title=title,
                                    status=ChannelStatus.active, bot_can_post=True)
                    for i, title in enumerate(("观星日记 · 模拟频道", "活动预告 · 模拟频道"))]
        source = XSource(username="sky_notes_demo", display_name="星空笔记", x_user_id="70001",
                         status=XSourceStatus.active)
        db.add_all([*channels, source])
        db.flush()
        for channel in channels:
            db.add(ChannelAuthorization(channel_id=channel.id, telegram_user_id=user.id,
                                        telegram_role="administrator"))
        db.add(WorkspaceXSource(workspace_id=space.id, x_source_id=source.id, created_by_user_id=user.id))
        db.add(Subscription(workspace_id=space.id, channel_id=channels[0].id, x_source_id=source.id,
                            created_by_user_id=user.id, status=SubscriptionStatus.active,
                            include_reposts=True, include_replies=True))
        db.flush()
        now = datetime.now(timezone.utc)
        for index, (label, envelope) in enumerate(examples(now)):
            task_ids = PostIngestor().persist(db, envelope, source_id=source.id).delivery_task_ids
            if len(task_ids) != 1:
                raise RuntimeError("preview fixture did not produce one delivery")
            task = db.get(DeliveryTask, task_ids[0])
            task.created_at = now - timedelta(minutes=18 - index)
            task.attempt_count = 1
            if label == "异常跳过":
                task.status = DeliveryTaskStatus.skipped
                task.last_error_code = "delivery_preflight_timeout"
            else:
                task.status = DeliveryTaskStatus.sent
                task.sent_at = task.created_at + timedelta(seconds=1)
                task.telegram_message_id = index + 1
        db.commit()


class PreviewFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or path.startswith(("api/", "health/", "assets/", "fonts/")):
                raise
            return await super().get_response("index.html", scope)


def preview_app(data_dir: Path, dist: Path, port: int):
    # A fresh name prevents reopening a previous session after an unclean exit.
    database_file = data_dir / f"preview-{secrets.token_hex(8)}.sqlite"
    settings = Settings(
        _env_file=None, database_url=f"sqlite:///{database_file.as_posix()}",
        cors_origins=f"http://127.0.0.1:{port}", api_host="127.0.0.1", api_port=port,
        app_env="development", demo_auth_enabled=True, session_cookie_secure=False,
        session_cookie_name=f"preview_{secrets.token_hex(6)}", session_cookie_samesite="strict",
        telegram_bot_token=None, telegram_web_app_url=None, credential_encryption_key=None,
        x_api_bearer_token=None, redis_url="redis://127.0.0.1:1/0",
    )
    application = create_app(settings)
    seed(application)
    application.state.test_delivery_api = PreviewTelegram()
    application.state.test_media_cache = PreviewMedia()
    application.state.isolated_preview = True

    def simulated_status():
        now = datetime.now(timezone.utc).isoformat()
        return {
            "observed_at": now,
            "collector": {"availability": "fresh", "instances": [
                {"collector_mode": "polling", "phase": "idle", "last_heartbeat_at": now,
                 "last_poll_completed_at": now},
            ]},
            "worker": {"availability": "fresh", "instances": [{"heartbeat_status": "fresh"}]},
        }

    application.state.telemetry.snapshot = simulated_status

    @application.middleware("http")
    async def offline(request: Request, call_next):
        path = request.url.path.lower()
        if ("/auth/telegram/" in path or (
            request.method not in {"GET", "HEAD"} and
            any(token in path for token in ("/credentials", "/x-credential", "/verify"))
        )):
            return JSONResponse({"detail": "本机体验关闭了真实账号和外部连接，请使用示例数据。"}, 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self'; img-src 'self' data: blob:; "
            "style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'"
        )
        return response

    application.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    application.mount("/", PreviewFiles(directory=dist, html=True))
    return application


def prevent_outbound(event, _args):
    # Applied to this process only, including request threads and DNS lookups.
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                 "socket.gethostbyaddr", "socket.sendto", "socket.sendmsg"}:
        raise PermissionError("external access disabled in preview")


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", required=True, type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("本机端口无效")
    if os.environ.get("PAPERVANE_PREVIEW_CHILD") != "1":
        parser.error("请使用项目根目录下的本机体验入口")
    sys.addaudithook(prevent_outbound)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", args.port))
        port = listener.getsockname()[1]
        app = preview_app(Path.cwd(), args.dist, port)
        url = f"http://127.0.0.1:{port}/"
        print(f"Papervane 本机体验已就绪，打开 {url}", flush=True)
        print("选择「进入本机体验」。关闭窗口或按 Ctrl+C 结束，数据不会发到 Telegram。", flush=True)
        if not args.no_browser:
            opener = threading.Timer(1.0, webbrowser.open, args=(url,))
            opener.daemon = True
            opener.start()
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, loop="asyncio", access_log=False,
            log_level="warning", proxy_headers=False, ws="none",
        ))
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()

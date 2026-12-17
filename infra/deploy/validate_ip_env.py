from __future__ import annotations

import sys
import re
import base64
from pathlib import Path


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def validate(values: dict[str, str]) -> None:
    required = ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "TELEGRAM_BOT_TOKEN")
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise ValueError(f"缺少必要配置：{', '.join(missing)}")
    encryption_key = values.get("CREDENTIAL_ENCRYPTION_KEY", "")
    if not encryption_key:
        raise ValueError("需要工作空间凭证的 CREDENTIAL_ENCRYPTION_KEY")
    if encryption_key and (not re.fullmatch(r"[A-Za-z0-9_-]{43}=", encryption_key) or len(base64.urlsafe_b64decode(encryption_key)) != 32):
        raise ValueError("CREDENTIAL_ENCRYPTION_KEY 必须是 32 字节随机数据的 URL 安全 Base64 编码")
    for key in ("POSTGRES_PASSWORD", "REDIS_PASSWORD"):
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", values[key]):
            raise ValueError(f"{key} 必须是至少 24 位的 URL 安全随机字符串")
    if values.get("DEMO_AUTH_ENABLED", "false").lower() == "true" or values.get("VITE_DEMO_AUTH", "false").lower() == "true":
        if values.get("WEB_BIND_HOST", "127.0.0.1") not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("Demo 登录开启时 WEB_BIND_HOST 必须保持回环地址；请通过 SSH 隧道访问")
        if not re.fullmatch(r"[1-9][0-9]{4,19}", values.get("DEMO_TELEGRAM_USER_ID", "")):
            raise ValueError("Demo 登录开启时必须填写实际使用 Bot 的 DEMO_TELEGRAM_USER_ID，确保 Web 与 Bot 使用同一 Workspace")
    shared_owner_id = values.get("TELEGRAM_SHARED_WORKSPACE_OWNER_ID", "")
    if shared_owner_id and not re.fullmatch(r"[1-9][0-9]{4,19}", shared_owner_id):
        raise ValueError("TELEGRAM_SHARED_WORKSPACE_OWNER_ID 必须是有效的 Telegram 数字用户 ID")
    if values.get("SESSION_COOKIE_SECURE", "false").lower() == "true":
        raise ValueError("当前 IP/HTTP 方案不能启用 Secure Cookie；配置 HTTPS 后再设为 true")


def main() -> None:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else ".env.production")
    if not path.is_file():
        raise SystemExit(f"配置文件不存在：{path}")
    values = read_env(path)
    try:
        validate(values)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print("IP/SSH 隧道部署配置检查通过")


if __name__ == "__main__":
    main()

"""Validate server configuration without printing credentials or invoking a shell."""
from __future__ import annotations

import argparse
import base64
from decimal import Decimal, InvalidOperation
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from uuid import UUID


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for index, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) or key in values:
            raise ValueError(f"配置第 {index} 行变量名无效或重复")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[0] != value[-1]:
                raise ValueError(f"配置第 {index} 行引号不匹配")
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        values[key] = value
    return values


JOIN_KEYS = ("TELEGRAM_REQUIRED_CHANNEL_ID", "TELEGRAM_REQUIRED_GROUP_ID",
             "TELEGRAM_REQUIRED_CHANNEL_URL", "TELEGRAM_REQUIRED_GROUP_URL")


def validate_join(values: dict[str, str], *, required: bool = False) -> None:
    if not required and not any(values.get(key) for key in JOIN_KEYS):
        return
    for key in JOIN_KEYS[:2]:
        raw = values.get(key, "")
        if not re.fullmatch(r"-[1-9][0-9]{0,15}", raw) or int(raw) <= -(2**52):
            raise ValueError(f"{key} 请填写 Telegram 频道或群聊的负数 ID")
    if values[JOIN_KEYS[0]] == values[JOIN_KEYS[1]]:
        raise ValueError("必加频道和群聊必须是两个不同的会话")
    for key in JOIN_KEYS[2:]:
        raw = values.get(key, "")
        if raw and not re.fullmatch(r"https://t\.me/\+[a-zA-Z0-9_-]{5,128}", raw):
            raise ValueError(f"{key} 私有邀请链接需为 https://t.me/+ 开头，公开会话请留空")
    if values.get(JOIN_KEYS[2]) and values.get(JOIN_KEYS[2]) == values.get(JOIN_KEYS[3]):
        raise ValueError("必加频道与群聊不能使用相同的邀请链接")


def _positive_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) < 2**63)


def _domain(value: str) -> bool:
    labels = value.split(".")
    return (
        1 < len(labels) and len(value) <= 253 and not labels[-1].isdigit()
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", item) for item in labels)
    )


def parse_workspace_tokens(raw: str) -> dict[str, str]:
    raw = raw.strip()
    if not raw:
        return {}
    if raw.startswith("'") and raw.endswith("'"):
        raw = raw[1:-1]

    def as_tokens(pairs):
        result = {}
        for key, value in pairs:
            workspace = str(UUID(key))
            if (workspace != key.lower() or workspace in result or not isinstance(value, str)
                    or not re.fullmatch(r"[!-~]{1,4096}", value)):
                raise ValueError
            result[workspace] = value
        return result

    try:
        tokens = json.loads(raw, object_pairs_hook=as_tokens)
        if not isinstance(tokens, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("PAPERVANE_WORKSPACE_TOKENS 需为 JSON 对象，每个空间 UUID 只能对应一个 1 至 4096 位的可见 ASCII 令牌") from None
    if len(set(tokens.values())) != len(tokens):
        raise ValueError("PAPERVANE_WORKSPACE_TOKENS 的令牌不能跨空间重复，请为每个空间填写独立令牌")
    return tokens


def _enabled(values, key):
    value = (values.get(key) or "false").lower()
    if value in {"true", "on", "yes", "1", "t", "y"}:
        return True
    if value in {"false", "off", "no", "0", "f", "n"}:
        return False
    raise ValueError(f"{key} 请填 true 或 false，留空为关闭")


def _check_source(key, raw):
    """Match the server's URL constraints without installing the application on the host."""
    feed = key == "X_RSS_URL_TEMPLATE"
    try:
        if not re.fullmatch(r"[!-~]+", raw) or "\\" in raw:
            raise ValueError
        url = urlsplit(raw)
        host = url.hostname or ""
        if (not host or "@" in url.netloc or url.port == 0 or "%" in host or url.fragment
                or any(segment in {".", ".."} for segment in url.path.split("/"))):
            raise ValueError
        if feed:
            if (url.scheme not in {"https", "http"} or "{username}" not in url.path + "?" + url.query
                    or "{username}" in url.netloc):
                raise ValueError
        elif url.scheme != "https" or url.query:
            raise ValueError
        host = host.rstrip(".")
        if host in {"metadata.google.internal", "metadata.goog", "instance-data"}:
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if (not host or len(host) > 253 or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", host.split(".")[-1])
                    or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                               for label in host.split("."))
                    or not feed and (host == "localhost" or host.endswith(".localhost"))):
                raise ValueError
        else:
            if address.version == 6 and address.ipv4_mapped:
                address = address.ipv4_mapped
            if (address.is_unspecified or address.is_link_local or address.is_multicast or address.is_reserved
                    or str(address) == "fd00:ec2::254" or not feed and not address.is_global):
                raise ValueError
    except ValueError:
        if feed:
            raise ValueError(f"{key} 请填不含凭据的 HTTP 或 HTTPS 订阅地址，路径或参数须含 {{username}}") from None
        raise ValueError(f"{key} 请填公开 HTTPS 地址，不含凭据、查询参数或片段，留空使用默认值") from None


def _runtime_options(values):
    # The setup host only has Python's standard library. Keep these ranges in sync with Settings.
    ranges = {
        "WEB_PORT": (1, 65535), "COLLECTOR_SOURCE_TIMEOUT_SECONDS": (1, 600),
        "DELIVERY_TASK_TIMEOUT_SECONDS": (1, 1800), "OPERATIONAL_ALERTS_INTERVAL_SECONDS": (5, 3600),
        "OPERATIONAL_ALERTS_BATCH_SIZE": (1, 100), "X_USAGE_TWEET_WARNING_PERCENT": (1, 100),
    }
    positive = (
        "SESSION_TTL_SECONDS", "TELEGRAM_INIT_DATA_MAX_AGE_SECONDS", "TELEGRAM_POLL_TIMEOUT_SECONDS",
        "TELEGRAM_BINDING_REQUEST_TTL_SECONDS", "TELEGRAM_PERMISSION_CHECK_INTERVAL_SECONDS",
        "X_API_TIMEOUT_SECONDS", "X_POLL_INTERVAL_SECONDS", "X_STREAM_RULE_SYNC_INTERVAL_SECONDS",
        "X_STREAM_CONNECTION_SECONDS", "X_COMPENSATION_MAX_PAGES", "DELIVERY_ENQUEUE_BATCH_SIZE",
        "DELIVERY_WORKER_BATCH_SIZE", "DELIVERY_WORKER_BLOCK_MS", "DELIVERY_WORKER_RECLAIM_IDLE_MS",
        "DELIVERY_WORKER_MAX_ATTEMPTS", "DELIVERY_WORKER_RETRY_BASE_SECONDS",
        "DELIVERY_WORKER_TELEGRAM_TIMEOUT_SECONDS", "MEDIA_CACHE_TTL_SECONDS", "MEDIA_CACHE_MAX_BYTES",
        "MEDIA_DOWNLOAD_TIMEOUT_SECONDS",
    )
    for key in (*positive, *ranges):
        if key not in values:
            continue
        raw = values[key]
        if not re.fullmatch(r"[0-9]{1,19}", raw) or int(raw) < 1:
            raise ValueError(f"{key} 需填写正整数，留空使用默认值")
        if key in ranges:
            lower, upper = ranges[key]
            if not lower <= int(raw) <= upper or raw.startswith("0"):
                raise ValueError(f"{key} 必须为 {lower} 至 {upper} 的整数，不加前导零")
    for key, limit in (("X_POLL_SOURCE_DELAY_SECONDS", 30), ("X_USAGE_CREDIT_WARNING_USD", 10**20)):
        if key in values:
            try:
                number = Decimal(values[key])
                if not number.is_finite() or not 0 <= number <= limit:
                    raise InvalidOperation
            except InvalidOperation:
                raise ValueError(f"{key} 需填写 0 至 {limit} 的数字") from None
    if "SESSION_COOKIE_NAME" in values and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", values["SESSION_COOKIE_NAME"]):
        raise ValueError("SESSION_COOKIE_NAME 仅可使用 1 至 128 位字母、数字、点、下划线或短横线")
    if values.get("SESSION_COOKIE_SAMESITE", "lax") not in {"lax", "strict", "none"}:
        raise ValueError("SESSION_COOKIE_SAMESITE 请填 lax、strict 或 none")
    if "X_API_BEARER_TOKEN" in values and not re.fullmatch(r"[!-~]+", values["X_API_BEARER_TOKEN"]):
        raise ValueError("X_API_BEARER_TOKEN 只能包含可见英文符号，请去掉空格和 Bearer 前缀")
    if _enabled(values, "X_USAGE_ENABLED") and not values.get("X_API_BEARER_TOKEN"):
        raise ValueError("查询 X 官方用量需配置 X_API_BEARER_TOKEN，暂不使用请关闭 X_USAGE_ENABLED")
    for key in ("X_RSS_URL_TEMPLATE", "FXTWITTER_API_BASE_URL"):
        if key in values:
            _check_source(key, values[key])


def _notifications_enabled(values):
    enabled = _enabled(values, "OPERATIONAL_ALERTS_ENABLED")
    channels = _enabled(values, "CHANNEL_ALERTS_ENABLED")
    recipients = values.get("OPERATIONAL_ALERTS_RECIPIENT_IDS", "").strip()
    if recipients:
        ids = [item.strip() for item in recipients.split(",")]
        if len(ids) > 100 or any(not re.fullmatch(r"[0-9]{1,19}", item) or not 0 < int(item) < 2**63 for item in ids):
            raise ValueError("OPERATIONAL_ALERTS_RECIPIENT_IDS 请填最多 100 个正整数 Telegram 用户 ID，用英文逗号分隔")
    if enabled and not (recipients or channels):
        raise ValueError("启用主动提醒后，请填写 OPERATIONAL_ALERTS_RECIPIENT_IDS 或启用 CHANNEL_ALERTS_ENABLED")
    return enabled


def validate(values: dict[str, str], *, https: bool = False, web: bool = False) -> None:
    values = {k: v for k, v in values.items() if v}
    required = ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "TELEGRAM_BOT_TOKEN", "CREDENTIAL_ENCRYPTION_KEY")
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise ValueError(f"缺少必要配置：{', '.join(missing)}")
    encryption_key = values["CREDENTIAL_ENCRYPTION_KEY"]
    if (not re.fullmatch(r"[A-Za-z0-9_-]{43}=", encryption_key)
            or base64.urlsafe_b64encode(base64.urlsafe_b64decode(encryption_key)).decode() != encryption_key):
        raise ValueError("CREDENTIAL_ENCRYPTION_KEY 必须是 32 字节随机数据的 URL 安全 Base64 编码")
    for key in ("POSTGRES_PASSWORD", "REDIS_PASSWORD"):
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", values[key]):
            raise ValueError(f"{key} 必须是 24 至 128 位的 URL 安全随机字符串")
    for key in ("POSTGRES_DB", "POSTGRES_USER"):
        if key in values and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", values[key]):
            raise ValueError(f"{key} 只能使用字母、数字、下划线，不能以数字开头")
    if values.get("WEB_BIND_HOST", "127.0.0.1") != "127.0.0.1":
        raise ValueError("WEB_BIND_HOST 必须保持回环地址 127.0.0.1")
    for key in ("DEMO_AUTH_ENABLED", "VITE_DEMO_AUTH"):
        if values.get(key, "false").strip().lower() not in {"false", "0", "off", "no"}:
            raise ValueError(f"容器禁止演示登录，请关闭 {key}，不要用 DEMO_TELEGRAM_USER_ID 代替登录")
    for key in ("TELEGRAM_SHARED_WORKSPACE_OWNER_ID", "PAPERVANE_OWNER_TELEGRAM_ID", "DEMO_TELEGRAM_USER_ID"):
        if key in values and not _positive_id(values[key]):
            raise ValueError(f"{key} 必须是有效的 Telegram 数字用户 ID")
    owner = values.get("PAPERVANE_OWNER_TELEGRAM_ID")
    if owner and (int(owner) >= 2**52 or owner == values.get("DEMO_TELEGRAM_USER_ID", "900000001")):
        raise ValueError("PAPERVANE_OWNER_TELEGRAM_ID 必须是有效且与演示账号不同的真实用户 ID")
    if not re.fullmatch(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,128}", values["TELEGRAM_BOT_TOKEN"]):
        raise ValueError("TELEGRAM_BOT_TOKEN 格式无效，请重新复制 BotFather 提供的完整令牌")
    if "TELEGRAM_BOT_USERNAME" in values and not re.fullmatch(r"@?[A-Za-z0-9_]{5,32}", values["TELEGRAM_BOT_USERNAME"]):
        raise ValueError("TELEGRAM_BOT_USERNAME 请填写机器人用户名")
    parse_workspace_tokens(values.get("PAPERVANE_WORKSPACE_TOKENS", ""))
    validate_join(values)
    _runtime_options(values)
    _notifications_enabled(values)
    domain = values.get("SITE_DOMAIN")
    if https:
        if not domain or not _domain(domain):
            raise ValueError("SITE_DOMAIN 请填写小写域名，不含协议、路径或端口")
        if ("TELEGRAM_WEB_APP_URL" in values
                and values["TELEGRAM_WEB_APP_URL"] not in (f"https://{domain}", f"https://{domain}/")):
            raise ValueError("TELEGRAM_WEB_APP_URL 应是本站 HTTPS 首页，请核对域名")
    elif domain or "TELEGRAM_WEB_APP_URL" in values:
        raise ValueError("请清空 SITE_DOMAIN 和 TELEGRAM_WEB_APP_URL，只有旧版 HTTPS 网页需要这些设置")
    if values.get("X_COLLECTOR_PROVIDER", "fxtwitter") not in {"fxtwitter", "rss", "auto", "x_api"}:
        raise ValueError("X_COLLECTOR_PROVIDER 仅支持 fxtwitter、rss、auto 或 x_api")
    mode = "tunnel" if web and not https else "production"
    if mode == "tunnel" and values.get("SESSION_COOKIE_SAMESITE") == "none":
        raise ValueError("本机网页请将 SESSION_COOKIE_SAMESITE 设为 lax 或 strict")
    if values.get("APP_ENV", mode) != mode:
        raise ValueError(f"请将 APP_ENV 留空或设为 {mode}")
    expected_secure = "false" if mode == "tunnel" else "true"
    if values.get("SESSION_COOKIE_SECURE", expected_secure).lower() != expected_secure:
        raise ValueError(f"请将 SESSION_COOKIE_SECURE 留空或设为 {expected_secure}")
    port = values.get("WEB_PORT", "8080")
    allowed = {f"https://{domain}"} if https else {"https://127.0.0.1"}
    if mode == "tunnel":
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    if "CORS_ORIGINS" in values:
        origins = {item.strip().rstrip("/") for item in values["CORS_ORIGINS"].split(",")}
        if not origins <= allowed:
            raise ValueError("CORS_ORIGINS 与部署模式不一致，留空即可自动设置")
    login_fields = ("TELEGRAM_LOGIN_CLIENT_ID", "TELEGRAM_LOGIN_CLIENT_SECRET", "TELEGRAM_LOGIN_REDIRECT_URI")
    if any(key in values for key in login_fields):
        if (not https or not all(key in values for key in login_fields)
                or not re.fullmatch("[0-9]+", values[login_fields[0]])
                or values[login_fields[2]] != f"https://{domain}/api/v1/auth/telegram/browser/callback"):
            raise ValueError("Telegram 浏览器登录需要 HTTPS、数字 Client ID、Secret 和同域固定回调地址")


def _check_rendered(config: dict, values: dict[str, str], https: bool, web: bool = False) -> None:
    # Inspect Compose's actual substitution result in memory, including shell overrides.
    services = config["services"]
    if not (https or web) and ({"api", "web", "caddy"} & services.keys()
                              or any(s.get("ports") for s in services.values())):
        raise ValueError("纯 Bot 模式禁止网页和端口映射，请检查 COMPOSE_PROFILES 和编排文件")
    bot = services["bot"]["environment"]
    for service in ("bot", "collector", "worker", "notifications", "api"):
        if service not in services:
            continue
        rendered = {k: v for k, v in services[service]["environment"].items() if v}
        try:
            _runtime_options(rendered)
            if service in {"bot", "notifications", "worker", "api"}:
                for key in ("OPERATIONAL_ALERTS_ENABLED", "CHANNEL_ALERTS_ENABLED"):
                    if _enabled(rendered, key) != _enabled(values, key):
                        raise ValueError(f"{key} 和本机配置不一致，请检查编排文件")
            if service in {"bot", "notifications", "api"}:
                recipients = "OPERATIONAL_ALERTS_RECIPIENT_IDS"
                if rendered.get(recipients, "") != values.get(recipients, ""):
                    raise ValueError(f"{recipients} 和本机配置不一致，请检查编排文件")
        except ValueError as exc:
            raise ValueError(f"请核对 {service} 服务配置。{exc}") from None
    if _notifications_enabled(values) and "notifications" not in services:
        raise ValueError("已开启主动提醒，但编排中缺少 notifications 服务")
    if "TELEGRAM_WEB_APP_URL" in bot or any(key.startswith("TELEGRAM_LOGIN_") for key in bot):
        raise ValueError("Bot 不应接收网页登录配置")
    token_key = "PAPERVANE_WORKSPACE_TOKENS"
    for key in JOIN_KEYS:
        if (bot.get(key, "") != values.get(key, "") or
                any(key in s.get("environment", {}) for name, s in services.items() if name != "bot")):
            raise ValueError(f"{key} 必须与本机文件一致，且只能传给 Bot")
    if (bot.get(token_key, "") != values.get(token_key, "") or
            any(token_key in s.get("environment", {}) for name, s in services.items() if name != "bot")):
        raise ValueError("PAPERVANE_WORKSPACE_TOKENS 必须与本机文件一致，且只能传给 Bot")
    effective = dict(services["api"]["environment"] if https or web else bot)
    effective.update(services["postgres"]["environment"])
    effective.update(services["redis"]["environment"])
    if "bootstrap" in services:
        owner = services["bootstrap"]["environment"].get("PAPERVANE_OWNER_TELEGRAM_ID", "")
        if owner != values.get("PAPERVANE_OWNER_TELEGRAM_ID", ""):
            raise ValueError("PAPERVANE_OWNER_TELEGRAM_ID 与本机文件不一致，请重新核对")
    if https:
        effective["SITE_DOMAIN"] = services["caddy"]["environment"]["SITE_DOMAIN"]
    if https or web:
        ports = services["web"]["ports"]
        if (len(ports) != 1 or ports[0].get("host_ip") != "127.0.0.1"
                or any(s.get("ports") for name, s in services.items() if name not in {"web", "caddy"})):
            raise ValueError("容器端口映射不安全，请检查编排文件")
        effective["WEB_PORT"] = str(ports[0]["published"])
    validate(effective, https=https, web=web)
    for key in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "TELEGRAM_BOT_TOKEN", "CREDENTIAL_ENCRYPTION_KEY"):
        if effective[key] != values[key]:
            raise ValueError(f"{key} 被编排替换，请检查变量引用和引号")
    for key in ("TELEGRAM_BOT_TOKEN", "CREDENTIAL_ENCRYPTION_KEY", "X_API_BEARER_TOKEN"):
        if bot.get(key, "") != values.get(key, ""):
            raise ValueError(f"Bot 的 {key} 与配置文件不一致")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("env_file", nargs="?", type=Path, default=Path(".env.ip"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--https", action="store_true")
    mode.add_argument("--web", action="store_true")
    parser.add_argument("--rendered", action="store_true", help="验证标准输入中的 Compose JSON")
    parser.add_argument("--notification-mode", action="store_true", help="仅输出已核对的通知服务启停选择")
    args = parser.parse_args()
    try:
        path = args.env_file
        if not path.is_file() or path.is_symlink():
            raise ValueError("请提供有效的本地环境文件")
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise ValueError("环境文件含敏感信息，请用 chmod 600 限制为仅本人可读写")
        values = read_env(path)
        for key in read_env(Path(__file__).resolve().parents[2] / ".env.ip.example"):
            if key in os.environ:
                if (key in {*JOIN_KEYS, "PAPERVANE_OWNER_TELEGRAM_ID", "PAPERVANE_WORKSPACE_TOKENS", "TELEGRAM_BOT_TOKEN",
                            "TELEGRAM_BOT_USERNAME", "SITE_DOMAIN",
                            "POSTGRES_PASSWORD", "POSTGRES_DB", "POSTGRES_USER", "REDIS_PASSWORD", "CREDENTIAL_ENCRYPTION_KEY",
                            "OPERATIONAL_ALERTS_ENABLED", "CHANNEL_ALERTS_ENABLED", "OPERATIONAL_ALERTS_RECIPIENT_IDS",
                            "X_USAGE_ENABLED", "TELEGRAM_SHARED_WORKSPACE_OWNER_ID",
                            "TELEGRAM_WEB_APP_URL", "X_COLLECTOR_PROVIDER", "X_RSS_URL_TEMPLATE",
                            "FXTWITTER_API_BASE_URL", "X_API_BEARER_TOKEN", "TELEGRAM_LOGIN_CLIENT_SECRET"}
                        and os.environ[key] != values.get(key, "")):
                    raise ValueError(f"{key} 和配置文件不一致，请先取消终端中的同名设置")
                values[key] = os.environ[key]
        validate(values, https=args.https, web=args.web)
        validate_join(values, required=True)
        if args.rendered:
            _check_rendered(json.load(sys.stdin), values, args.https, args.web)
    except json.JSONDecodeError:
        raise SystemExit("未收到有效的编排结果，请确认已安装 Docker Compose，核对环境文件引号及编排文件") from None
    except (OSError, UnicodeError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
        raise SystemExit("无法解析部署配置，请检查环境文件和 Docker Compose 设置") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.notification_mode:
        print("enabled" if _notifications_enabled(values) else "disabled")
    else:
        print("服务器部署配置检查通过")


if __name__ == "__main__":
    main()

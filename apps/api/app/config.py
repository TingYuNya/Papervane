from functools import lru_cache
from decimal import Decimal
import ipaddress
from typing import Literal
from urllib.parse import urlsplit
import re

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_BLOCKED_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog", "instance-data"})
_AWS_IPV6_METADATA_IP = ipaddress.ip_address("fd00:ec2::254")


def _validate_provider_host(hostname: str, *, allow_private: bool) -> None:
    if not hostname or "%" in hostname:
        raise ValueError("上游地址主机名无效")
    lower = hostname.rstrip(".").lower()
    if not lower or lower in _BLOCKED_METADATA_HOSTS:
        raise ValueError("不允许使用云元数据主机地址")
    if not allow_private and (lower == "localhost" or lower.endswith(".localhost")):
        raise ValueError("不允许使用回环主机地址")
    try:
        ip = ipaddress.ip_address(lower)
    except ValueError:
        return
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_unspecified
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip == _AWS_IPV6_METADATA_IP
    ):
        raise ValueError("不允许使用受限或元数据 IP 地址")
    if not allow_private and (ip.is_loopback or ip.is_private or not ip.is_global):
        raise ValueError("不允许使用私网或回环 IP 地址")


class Settings(BaseSettings):
    app_name: str = "Papervane API"
    app_env: str = "development"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    database_url: str = "sqlite:///./relaydesk.db"
    redis_url: str = "redis://localhost:6379/0"
    telegram_bot_token: str | None = None
    telegram_bot_username: str | None = None
    telegram_login_client_id: str | None = None
    telegram_login_client_secret: str | None = None
    telegram_login_redirect_uri: str | None = None
    telegram_init_data_max_age_seconds: int = 3600
    telegram_poll_timeout_seconds: int = 25
    telegram_binding_request_ttl_seconds: int = 600
    telegram_permission_check_interval_seconds: int = 300
    telegram_web_app_url: str | None = None
    telegram_shared_workspace_owner_id: int | None = None
    credential_encryption_key: str | None = None
    x_api_bearer_token: str | None = None
    x_api_timeout_seconds: int = 20
    x_collector_provider: Literal["fxtwitter", "rss", "x_api", "auto"] = "fxtwitter"
    fxtwitter_api_base_url: str = "https://api.fxtwitter.com"
    x_rss_url_template: str | None = None
    x_poll_interval_seconds: int = 60
    x_poll_source_delay_seconds: float = Field(default=0.5, ge=0.0, le=30.0, allow_inf_nan=False)
    x_usage_enabled: bool = False
    x_usage_tweet_warning_percent: int | None = Field(default=None, ge=1, le=100)
    x_usage_credit_warning_usd: Decimal | None = Field(default=None, ge=0, le=Decimal("1e20"), allow_inf_nan=False)
    x_stream_rule_sync_interval_seconds: int = 300
    x_stream_connection_seconds: int = 300
    x_compensation_max_pages: int = 3
    delivery_enqueue_batch_size: int = 200
    delivery_queue_stream: str = "relaydesk:delivery-tasks"
    delivery_worker_group: str = "relaydesk:delivery-workers"
    delivery_worker_consumer_name: str | None = None
    delivery_worker_batch_size: int = 10
    delivery_worker_block_ms: int = 5000
    delivery_worker_reclaim_idle_ms: int = 600000
    delivery_worker_max_attempts: int = 5
    delivery_worker_retry_base_seconds: int = 30
    delivery_worker_telegram_timeout_seconds: int = 35
    media_cache_dir: str = ".cache/relaydesk-media"
    media_cache_ttl_seconds: int = 86400
    media_cache_max_bytes: int = 536870912
    media_download_timeout_seconds: int = 60
    operational_alerts_enabled: bool = False
    channel_alerts_enabled: bool = False
    operational_alerts_recipient_ids: str = ""
    operational_alerts_interval_seconds: int = Field(default=30, ge=5, le=3600)
    operational_alerts_batch_size: int = Field(default=20, ge=1, le=100)
    session_cookie_name: str = "relaydesk_session"
    session_ttl_seconds: int = 60 * 60 * 24 * 30
    session_cookie_secure: bool = False
    session_cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    demo_auth_enabled: bool = False
    demo_telegram_user_id: int = 900000001
    demo_user_first_name: str = "本地演示用户"
    demo_user_username: str = "relaydesk_demo"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("telegram_bot_username")
    @classmethod
    def public_bot_username(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        name = value.strip().removeprefix('@')
        if not re.fullmatch(r'[A-Za-z0-9_]{5,32}', name):
            raise ValueError('TELEGRAM_BOT_USERNAME 必须为公开 Bot 用户名，不包含链接或凭证')
        return name

    @field_validator("x_usage_tweet_warning_percent", "x_usage_credit_warning_usd", mode="before")
    @classmethod
    def empty_usage_threshold(cls, value):
        return None if value == "" else value

    @field_validator("cors_origins")
    @classmethod
    def reject_wildcard_origin(cls, value: str) -> str:
        origins = [origin.strip() for origin in value.split(",") if origin.strip()]
        if "*" in origins:
            raise ValueError("CORS_ORIGINS 不允许使用通配符")
        if not origins:
            raise ValueError("CORS_ORIGINS 至少需要一个明确 Origin")
        for origin in origins:
            parsed = urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError("CORS_ORIGINS 必须是明确的 http/https Origin，不得包含路径、查询或片段")
        return value

    @field_validator(
        "session_ttl_seconds",
        "telegram_init_data_max_age_seconds",
        "telegram_poll_timeout_seconds",
        "telegram_binding_request_ttl_seconds",
        "telegram_permission_check_interval_seconds",
        "x_api_timeout_seconds",
        "x_poll_interval_seconds",
        "x_stream_rule_sync_interval_seconds",
        "x_stream_connection_seconds",
        "x_compensation_max_pages",
        "delivery_enqueue_batch_size",
        "delivery_worker_batch_size",
        "delivery_worker_block_ms",
        "delivery_worker_reclaim_idle_ms",
        "delivery_worker_max_attempts",
        "delivery_worker_retry_base_seconds",
        "delivery_worker_telegram_timeout_seconds",
        "media_cache_ttl_seconds",
        "media_cache_max_bytes",
        "media_download_timeout_seconds",
    )
    @classmethod
    def require_positive_ttl(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("TTL 必须大于 0")
        return value

    @field_validator("x_rss_url_template", mode="before")
    @classmethod
    def empty_x_rss_url_template(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("fxtwitter_api_base_url")
    @classmethod
    def validate_fxtwitter_api_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ord(ch) < 33 or ord(ch) >= 127 or ch == "\\" for ch in cleaned):
            raise ValueError("FXTWITTER_API_BASE_URL 必须是仅含可见 ASCII 的合法 HTTPS URL")
        parsed = urlsplit(cleaned)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("FXTWITTER_API_BASE_URL 端口无效") from exc
        if port is not None and not (1 <= port <= 65535):
            raise ValueError("FXTWITTER_API_BASE_URL 端口无效")
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("FXTWITTER_API_BASE_URL 必须是合法 HTTPS URL，不能包含认证信息、查询参数或片段")
        _validate_provider_host(parsed.hostname, allow_private=False)
        if any(segment in {".", ".."} for segment in parsed.path.split("/") if segment):
            raise ValueError("FXTWITTER_API_BASE_URL 路径不能包含 . 或 .. 片段")
        return cleaned.rstrip("/")

    @field_validator("x_rss_url_template")
    @classmethod
    def validate_x_rss_url_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if any(ord(ch) < 33 or ord(ch) >= 127 or ch == "\\" for ch in cleaned):
            raise ValueError("X_RSS_URL_TEMPLATE 必须仅含可见 ASCII 字符且不包含反斜杠")
        if "{username}" not in cleaned:
            raise ValueError("X_RSS_URL_TEMPLATE 必须包含 {username} 占位符")
        scheme_sep = cleaned.find("://")
        if scheme_sep <= 0:
            raise ValueError("X_RSS_URL_TEMPLATE 必须是完整的 http/https URL")
        raw_scheme = cleaned[:scheme_sep]
        after_scheme = cleaned[scheme_sep + 3:]
        authority_end = len(after_scheme)
        for delim in ("/", "?", "#"):
            idx = after_scheme.find(delim)
            if idx != -1 and idx < authority_end:
                authority_end = idx
        raw_authority = after_scheme[:authority_end]
        if "{username}" in raw_scheme or "{username}" in raw_authority:
            raise ValueError("X_RSS_URL_TEMPLATE 中的 {username} 只能位于路径或查询参数中")
        sample = cleaned.replace("{username}", "relaydesk_user")
        parsed = urlsplit(sample)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("X_RSS_URL_TEMPLATE 端口无效") from exc
        if port is not None and not (1 <= port <= 65535):
            raise ValueError("X_RSS_URL_TEMPLATE 端口无效")
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("X_RSS_URL_TEMPLATE 必须是合法 http/https URL，且不能包含认证信息或片段")
        _validate_provider_host(parsed.hostname, allow_private=True)
        if any(segment in {".", ".."} for segment in parsed.path.split("/") if segment):
            raise ValueError("X_RSS_URL_TEMPLATE 路径不能包含 . 或 .. 片段")
        return cleaned

    @field_validator("telegram_shared_workspace_owner_id", mode="before")
    @classmethod
    def empty_shared_workspace_owner_id(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("telegram_web_app_url")
    @classmethod
    def validate_telegram_web_app_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        parsed = urlsplit(value.strip())
        if parsed.scheme != "https" or not parsed.netloc or parsed.fragment:
            raise ValueError("TELEGRAM_WEB_APP_URL 必须是明确的 HTTPS URL")
        return value.strip()

    @field_validator("operational_alerts_recipient_ids")
    @classmethod
    def validate_alert_recipient_ids(cls, value: str) -> str:
        if not value.strip():
            return ""
        parts = [item.strip() for item in value.split(",")]
        if len(parts) > 100 or any(not item.isascii() or not item.isdecimal() or not 0 < int(item) < 2**63 for item in parts):
            raise ValueError("告警收件人必须为最多100个逗号分隔的正整数 Telegram 用户 ID")
        return ",".join(dict.fromkeys(str(int(item)) for item in parts))

    @property
    def alert_recipient_ids(self) -> tuple[int, ...]:
        return tuple(int(item) for item in self.operational_alerts_recipient_ids.split(",") if item)

    @model_validator(mode="after")
    def validate_cookie_security(self) -> "Settings":
        if self.session_cookie_samesite == "none" and not self.session_cookie_secure:
            raise ValueError("SameSite=None 必须同时启用 Secure Cookie")
        if self.app_env != "development" and not self.session_cookie_secure:
            raise ValueError("非开发环境必须启用 Secure Cookie")
        return self

    @model_validator(mode="after")
    def validate_telegram_login(self) -> "Settings":
        fields = (self.telegram_login_client_id, self.telegram_login_client_secret, self.telegram_login_redirect_uri)
        if any(fields) and not all(fields):
            raise ValueError("Telegram Login 必须同时配置 Client ID、Secret 和回调地址")
        if all(fields):
            parsed = urlsplit(self.telegram_login_redirect_uri)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path != "/api/v1/auth/telegram/browser/callback" or origin not in self.allowed_origins):
                raise ValueError("Telegram Login 回调必须为 CORS_ORIGINS 内的 HTTPS 同源固定回调地址")
            if not self.telegram_login_client_id.isascii() or not self.telegram_login_client_id.isdecimal():
                raise ValueError("Telegram Login Client ID 必须为数字")
            if not self.session_cookie_secure:
                raise ValueError("Telegram Login 必须启用 Secure Cookie")
        return self

    @property
    def telegram_login_available(self) -> bool:
        return bool(self.telegram_login_client_id and self.telegram_login_client_secret and self.telegram_login_redirect_uri)

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def x_credentials_required(self) -> bool:
        return self.x_collector_provider == "x_api"

    @property
    def demo_auth_available(self) -> bool:
        return self.app_env == "development" and self.demo_auth_enabled


@lru_cache
def get_settings() -> Settings:
    return Settings()

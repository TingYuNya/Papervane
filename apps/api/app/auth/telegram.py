import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator


class TelegramInitDataError(ValueError):
    pass


class TelegramMiniAppUser(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    id: int
    first_name: str
    last_name: str | None = None
    username: str | None = None
    language_code: str | None = None
    photo_url: str | None = None

    @field_validator("id")
    @classmethod
    def require_positive_id(cls, value: int) -> int:
        if not 0 < value < 2**63:
            raise ValueError("Telegram user id 无效")
        return value

    @field_validator("first_name")
    @classmethod
    def require_first_name(cls, value: str) -> str:
        if not value.strip() or len(value) > 255 or "\x00" in value:
            raise ValueError("Telegram first_name 不能为空")
        return value

    @field_validator("last_name", "username", "language_code", "photo_url")
    @classmethod
    def safe_profile_field(cls, value, info):
        limit = {"last_name": 255, "username": 64, "language_code": 16, "photo_url": 4096}
        if value is not None and ("\x00" in value or len(value) > limit[info.field_name]):
            raise ValueError("Telegram 资料格式无效")
        return value


@dataclass(frozen=True)
class ValidatedTelegramInitData:
    user: TelegramMiniAppUser
    auth_date: int


def validate_telegram_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int,
    now: int | None = None,
) -> ValidatedTelegramInitData:
    if not init_data or not bot_token:
        raise TelegramInitDataError("Telegram 登录数据无效")

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise TelegramInitDataError("Telegram 登录数据格式错误") from exc

    if not pairs:
        raise TelegramInitDataError("Telegram 登录数据为空")

    values: dict[str, str] = {}
    for key, value in pairs:
        if not key or key in values:
            raise TelegramInitDataError("Telegram 登录数据包含重复或空字段")
        values[key] = value

    received_hash = values.get("hash")
    auth_date_raw = values.get("auth_date")
    user_raw = values.get("user")
    if not received_hash or not auth_date_raw or not user_raw:
        raise TelegramInitDataError("Telegram 登录数据缺少必要字段")
    if re.fullmatch(r"[0-9a-fA-F]{64}", received_hash) is None:
        raise TelegramInitDataError("Telegram 登录签名格式错误")

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(values.items()) if key != "hash"
    )
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash.lower()):
        raise TelegramInitDataError("Telegram 登录签名无效")

    try:
        auth_date = int(auth_date_raw)
    except ValueError as exc:
        raise TelegramInitDataError("Telegram auth_date 格式错误") from exc

    current_time = int(time.time()) if now is None else now
    age = current_time - auth_date
    if age < 0 or age > max_age_seconds:
        raise TelegramInitDataError("Telegram 登录数据已过期")

    try:
        user_payload = json.loads(user_raw)
        if not isinstance(user_payload, dict):
            raise TelegramInitDataError("Telegram user 格式错误")
        user = TelegramMiniAppUser.model_validate(user_payload)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise TelegramInitDataError("Telegram user 格式错误") from exc

    return ValidatedTelegramInitData(user=user, auth_date=auth_date)

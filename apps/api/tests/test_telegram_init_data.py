import hashlib
import hmac
import time
from urllib.parse import parse_qsl, urlencode

import pytest

from apps.api.app.auth.telegram import TelegramInitDataError, validate_telegram_init_data
from apps.api.tests.helpers import build_init_data

BOT_TOKEN = "test-bot-token-not-a-real-secret"


def test_valid_init_data() -> None:
    now = int(time.time())
    result = validate_telegram_init_data(build_init_data(BOT_TOKEN, auth_date=now), BOT_TOKEN, max_age_seconds=300, now=now)
    assert result.user.id == 10001
    assert result.user.first_name == "测试用户"
    assert result.auth_date == now


def test_wrong_hash_is_rejected() -> None:
    init_data = build_init_data(BOT_TOKEN)
    tampered = init_data.rsplit("hash=", 1)[0] + "hash=" + "0" * 64
    with pytest.raises(TelegramInitDataError, match="签名无效"):
        validate_telegram_init_data(tampered, BOT_TOKEN, max_age_seconds=300)


def test_expired_init_data_is_rejected() -> None:
    now = int(time.time())
    with pytest.raises(TelegramInitDataError, match="已过期"):
        validate_telegram_init_data(build_init_data(BOT_TOKEN, auth_date=now - 301), BOT_TOKEN, max_age_seconds=300, now=now)


@pytest.mark.parametrize("duplicate_key", ["hash", "auth_date", "user"])
def test_duplicate_critical_field_is_rejected(duplicate_key: str) -> None:
    valid = build_init_data(BOT_TOKEN)
    pairs = parse_qsl(valid, keep_blank_values=True)
    duplicate_value = next(value for key, value in pairs if key == duplicate_key)
    duplicate = urlencode([*pairs, (duplicate_key, duplicate_value)])
    with pytest.raises(TelegramInitDataError, match="重复"):
        validate_telegram_init_data(duplicate, BOT_TOKEN, max_age_seconds=300)


def test_missing_user_is_rejected_even_with_valid_hash() -> None:
    init_data = build_init_data(BOT_TOKEN, include_user=False)
    with pytest.raises(TelegramInitDataError, match="缺少必要字段"):
        validate_telegram_init_data(init_data, BOT_TOKEN, max_age_seconds=300)


def test_invalid_auth_date_format_is_rejected_after_valid_signature() -> None:
    pairs = [("auth_date", "not-a-number"), ("query_id", "AAExampleQuery"), ("user", '{"id":1,"first_name":"A"}')]
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    with pytest.raises(TelegramInitDataError, match="auth_date 格式错误"):
        validate_telegram_init_data(urlencode([*pairs, ("hash", digest)]), BOT_TOKEN, max_age_seconds=300)


def test_non_hex_hash_is_rejected_as_bad_format() -> None:
    init_data = build_init_data(BOT_TOKEN)
    malformed = init_data.rsplit("hash=", 1)[0] + "hash=" + "%E4%B8%AD" * 64
    with pytest.raises(TelegramInitDataError, match="签名格式错误"):
        validate_telegram_init_data(malformed, BOT_TOKEN, max_age_seconds=300)

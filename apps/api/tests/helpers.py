import hashlib
import hmac
import json
import time
from urllib.parse import urlencode


def build_init_data(
    bot_token: str,
    *,
    telegram_id: int = 10001,
    first_name: str = "测试用户",
    username: str = "test_user",
    auth_date: int | None = None,
    include_user: bool = True,
    extra_pairs: list[tuple[str, str]] | None = None,
) -> str:
    pairs: list[tuple[str, str]] = [("auth_date", str(auth_date or int(time.time()))), ("query_id", "AAExampleQuery")]
    if include_user:
        pairs.append(
            (
                "user",
                json.dumps(
                    {"id": telegram_id, "first_name": first_name, "username": username, "language_code": "zh-hans"},
                    separators=(",", ":"),
                    ensure_ascii=False,
                ),
            )
        )
    if extra_pairs:
        pairs.extend(extra_pairs)
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode([*pairs, ("hash", digest)])

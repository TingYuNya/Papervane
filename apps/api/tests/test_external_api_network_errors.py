from http.client import RemoteDisconnected

import pytest

from apps.bot.telegram_api import TelegramApi, TelegramApiError
from apps.x_api import XApi, XApiError


def raise_remote_disconnect(*_args, **_kwargs):
    raise RemoteDisconnected("remote closed connection")


def test_telegram_api_wraps_remote_disconnect(monkeypatch) -> None:
    monkeypatch.setattr("apps.bot.telegram_api.urlopen", raise_remote_disconnect)

    with pytest.raises(TelegramApiError) as exc_info:
        TelegramApi("test-token").call("getMe")

    assert exc_info.value.error_code is None
    assert exc_info.value.description == "network_unavailable"


def test_x_api_wraps_remote_disconnect(monkeypatch) -> None:
    monkeypatch.setattr("apps.x_api.urlopen", raise_remote_disconnect)

    with pytest.raises(XApiError) as exc_info:
        XApi("test-token").list_stream_rules()

    assert exc_info.value.status_code is None
    assert exc_info.value.title == "network_unavailable"

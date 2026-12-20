import io
import json
import threading
import traceback
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.error import HTTPError

import pytest

from apps.bot.telegram_api import TelegramApi, TelegramApiError, TelegramPreflightError, TelegramPreflightTimeout, TelegramUpload
from apps.runtime_guard import OperationTimeout


def upload(data=b"image", filename="photo.jpg", content_type="image/jpeg"):
    return TelegramUpload(io.BytesIO(data), filename, content_type, len(data))


def capture(monkeypatch):
    requests = []

    def open_request(request, **kwargs):
        body = request.data if isinstance(request.data, bytes) else b"".join(request.data)
        requests.append((request, body))
        return io.BytesIO(b'{"ok":true,"result":{"message_id":12}}')

    monkeypatch.setattr("apps.bot.telegram_api.urlopen", open_request)
    return requests


def parts(request, body):
    message = BytesParser(policy=default).parsebytes(
        f"Content-Type: {request.get_header('Content-type')}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    )
    return {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}


def test_single_upload_streams_from_start_without_closing(monkeypatch):
    requests = capture(monkeypatch)
    photo = upload()
    photo.file.seek(3)
    result = TelegramApi("secret").call("sendPhoto", chat_id=-123, photo=photo, caption="中文说明")
    request, body = requests[0]
    fields = parts(request, body)
    assert result == {"message_id": 12}
    assert int(request.get_header("Content-length")) == len(body)
    assert fields["photo"].get_payload(decode=True) == b"attach://upload_0"
    assert fields["upload_0"].get_payload(decode=True) == b"image"
    assert fields["upload_0"].get_content_type() == "image/jpeg"
    assert fields["caption"].get_payload(decode=True).decode() == "中文说明"
    assert not photo.file.closed


def test_mixed_album_and_keyboard_preserve_json_and_attachments(monkeypatch):
    requests = capture(monkeypatch)
    media = [{"type": "photo", "media": upload(b"first"), "caption": "中文"},
             {"type": "video", "media": upload(b"second", "clip.mp4", "video/mp4"), "thumbnail": upload(b"third")},
             {"type": "photo", "media": "existing-file-id"}]
    keyboard = {"inline_keyboard": [[{"text": "原文", "url": "https://example.com"}]]}
    TelegramApi("secret").call("sendMediaGroup", media=media, reply_markup=keyboard)
    request, body = requests[0]
    fields = parts(request, body)
    converted = json.loads(fields["media"].get_payload(decode=True))
    assert converted[0]["media"] == "attach://upload_0"
    assert converted[1]["media"] == "attach://upload_1"
    assert converted[1]["thumbnail"] == "attach://upload_2"
    assert converted[2]["media"] == "existing-file-id"
    assert converted[0]["caption"] == "中文"
    assert [fields[f"upload_{i}"].get_payload(decode=True) for i in range(3)] == [b"first", b"second", b"third"]
    assert json.loads(fields["reply_markup"].get_payload(decode=True)) == keyboard
    assert isinstance(media[0]["media"], TelegramUpload)


def test_no_upload_keeps_urlencoding(monkeypatch):
    requests = capture(monkeypatch)
    TelegramApi("secret").call("sendMessage", text="中文 &+", chat_id=123, disable_notification=True, unused=None, reply_markup={"text": "按钮"})
    request, body = requests[0]
    assert request.get_header("Content-type") == "application/x-www-form-urlencoded"
    assert parse_qs(body.decode()) == {"text": ["中文 &+"], "chat_id": ["123"], "disable_notification": ["true"], "reply_markup": ['{"text":"按钮"}']}


@pytest.mark.parametrize("size", [-1, 2, 6])
def test_invalid_sizes_are_safe_and_do_not_send(monkeypatch, size):
    requests = capture(monkeypatch)
    with pytest.raises(TelegramApiError) as caught:
        TelegramApi("private-token").call("sendPhoto", photo=TelegramUpload(io.BytesIO(b"image"), "photo.jpg", "image/jpeg", size))
    assert caught.value.error_code is None
    assert isinstance(caught.value, TelegramPreflightError)
    assert not requests
    assert "private-token" not in str(caught.value)


def test_stream_read_error_is_safe_and_reads_bounded_chunks(monkeypatch):
    capture(monkeypatch)

    class BrokenFile(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 65536
            raise RuntimeError("private-token secret-file")

    with pytest.raises(TelegramApiError) as caught:
        TelegramApi("private-token").call("sendPhoto", photo=TelegramUpload(BrokenFile(b"x" * 100000), "photo.jpg", "image/jpeg", 100000))
    assert caught.value.error_code is None
    assert caught.value.description == "network_unavailable"
    rendered = "".join(traceback.format_exception(caught.value))
    assert "private-token secret-file" not in rendered


@pytest.fixture
def local_receiver():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.requestline, self.headers, body))
            if self.path.endswith("redirect"):
                self.send_response(307)
                self.send_header("Location", "/leaked")
                self.end_headers()
                return
            response = b'{"ok":true,"result":42}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    api = TelegramApi("local-test-only")
    api._base_url = f"http://127.0.0.1:{server.server_port}/botlocal-test-only/"
    yield api, received
    server.shutdown()
    server.server_close()
    thread.join()


def test_real_http_stream_has_exact_length_without_chunked(local_receiver):
    api, received = local_receiver

    class BoundedFile(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 65536
            return super().read(size)

    content = b"binary\x00\xff" * 40000
    assert api.call("sendPhoto", photo=TelegramUpload(BoundedFile(content), "photo.jpg", "image/jpeg", len(content))) == 42
    line, headers, body = received[0]
    assert line == "POST /botlocal-test-only/sendPhoto HTTP/1.1"
    assert headers.get("Transfer-Encoding") is None
    assert int(headers["Content-Length"]) == len(body)
    assert content in body


def test_real_http_redirect_is_not_followed(local_receiver):
    api, received = local_receiver
    with pytest.raises(TelegramApiError, match="redirect_rejected"):
        api.call("redirect", photo=upload())
    assert len(received) == 1


@pytest.mark.parametrize("mode", ["short", "long", "seek"])
def test_file_changes_or_seek_failure_are_safe(monkeypatch, mode):
    capture(monkeypatch)

    class ChangedFile(io.BytesIO):
        def seek(self, offset, whence=0):
            if mode == "seek":
                raise OSError("private-token")
            return super().seek(offset, whence)

        def read(self, size=-1):
            if mode == "short":
                return b""
            if mode == "long" and self.tell() == 5:
                return b"extra"
            return super().read(size)

    with pytest.raises(TelegramApiError) as caught:
        TelegramApi("private-token").call("sendPhoto", photo=TelegramUpload(ChangedFile(b"image"), "photo.jpg", "image/jpeg", 5))
    assert caught.value.error_code is None
    assert caught.value.description == "network_unavailable"
    assert "private-token" not in str(caught.value)


def test_partial_reads_complete_and_reused_file_is_rewound(monkeypatch):
    requests = capture(monkeypatch)

    class PartialFile(io.BytesIO):
        def read(self, size=-1):
            return super().read(min(size, 2))

    photo = TelegramUpload(PartialFile(b"image"), "photo.jpg", "image/jpeg", 5)
    TelegramApi("secret").call("sendMediaGroup", media=[{"media": photo}, {"media": photo}])
    request, body = requests[0]
    fields = parts(request, body)
    assert fields["upload_0"].get_payload(decode=True) == b"image"
    assert fields["upload_1"].get_payload(decode=True) == b"image"


@pytest.mark.parametrize("http,body,expected", [
    (502, {"ok": False, "error_code": 429}, 502),
    (503, {"ok": False, "error_code": 400}, 503),
    (400, {"ok": False, "error_code": 429}, None),
    (400, {"ok": True, "result": {"message_id": 1}}, None),
    (200, {"ok": False, "error_code": "429"}, None),
    (200, {"error_code": 400}, None),
    (200, {"ok": False, "error_code": 400, "result": {"message_id": 1}}, None),
    (200, {"ok": 1, "result": 1}, None),
])
def test_untrusted_error_body_never_authorizes_fallback_or_retry(monkeypatch, http, body, expected):
    def respond(*args, **kwargs):
        response = io.BytesIO(json.dumps(body).encode())
        if http != 200:
            raise HTTPError("https://example.invalid", http, "gateway", {}, response)
        return response

    monkeypatch.setattr("apps.bot.telegram_api.urlopen", respond)
    with pytest.raises(TelegramApiError) as caught:
        TelegramApi("test").call("sendPhoto", photo=upload())
    assert caught.value.error_code == expected


@pytest.mark.parametrize("value,expected", [(0, None), (-1, None), (True, None), ("60", None),
                                            (10**40, None), (60, 60)])
def test_rate_limit_and_body_sanitization(monkeypatch, value, expected):
    def fail(*args, **kwargs):
        body = {"ok": False, "error_code": 429, "description": "sensitive-response",
                "parameters": {"retry_after": value}}
        raise HTTPError("https://example.invalid", 429, "sensitive-transport", {}, io.BytesIO(json.dumps(body).encode()))

    monkeypatch.setattr("apps.bot.telegram_api.urlopen", fail)
    with pytest.raises(TelegramApiError) as caught:
        TelegramApi("test").call("sendMessage", text="hello")
    assert caught.value.error_code == 429 and caught.value.retry_after == expected
    assert "sensitive-" not in "".join(traceback.format_exception(caught.value))


def test_short_budget_excludes_long_poll_and_file_upload(monkeypatch):
    budgets = []

    def respond(request, timeout):
        budgets.append(timeout)
        return io.BytesIO(b'{"ok":true,"result":42}')

    monkeypatch.setattr("apps.bot.telegram_api.urlopen", respond)
    api = TelegramApi("test", timeout_seconds=35, short_timeout_seconds=8)
    api.call("getMe")
    api.call("getUpdates")
    api.call("sendPhoto", photo=upload())
    assert budgets == [8, 35, 35]


def test_short_request_timeout_preserves_the_telegram_api_contract(monkeypatch):
    def stall(*args, **kwargs):
        from apps.runtime_guard import remaining_timeout
        assert 0 < remaining_timeout(30) <= 8
        raise OperationTimeout("sensitive")

    monkeypatch.setattr("apps.bot.telegram_api.urlopen", stall)
    with pytest.raises(TelegramApiError) as caught:
        TelegramApi("test", short_timeout_seconds=8).call("getMe")
    assert caught.value.error_code is None and caught.value.description == "network_unavailable"


def test_upload_timeout_before_and_after_first_request_are_distinct(monkeypatch):
    requests = []

    def expire():
        raise OperationTimeout()

    def respond(request, timeout):
        requests.append(request)
        monkeypatch.setattr("apps.bot.telegram_api.check_deadline", expire)
        bytes().join(request.data)

    monkeypatch.setattr("apps.bot.telegram_api.urlopen", respond)
    api = TelegramApi("test")
    with pytest.raises(OperationTimeout) as during:
        api.call("sendPhoto", photo=upload())
    assert type(during.value) is OperationTimeout
    with pytest.raises(TelegramPreflightTimeout):
        api.call("sendPhoto", photo=upload())
    assert len(requests) == 1

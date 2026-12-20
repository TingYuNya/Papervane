import json
import socket
import ssl
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from apps.bot import telegram_api as tg
from apps.runtime_guard import OperationTimeout, deadline


def error_response(monkeypatch, status, body):
    def reject(*args, **kwargs):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        raise HTTPError("https://gateway.invalid", status, "private-proxy-error", {}, BytesIO(data))
    monkeypatch.setattr(tg, "urlopen", reject)


@pytest.mark.parametrize("method", ["sendMessage", "sendMediaGroup", "getChatMember"])
@pytest.mark.parametrize("body", [
    b"<h1>Access denied</h1>",
    {"ok": True, "error_code": 403, "description": "Forbidden"},
    {"ok": False, "error_code": 400, "description": "chat not found"},
    {"ok": False, "error_code": 403, "description": "blocked by gateway"},
    {"ok": False, "error_code": 403, "description": "Forbidden by proxy"},
    {"ok": False, "error_code": 403},
    {"ok": False, "error_code": 403, "description": "Forbidden", "result": {}},
])
def test_ambiguous_gateway_403_cannot_disable_a_channel_or_confirm_a_send(monkeypatch, method, body):
    error_response(monkeypatch, 403, body)
    with pytest.raises(tg.TelegramApiError) as exc:
        tg.TelegramApi("test").call(method)
    assert exc.value.http_status == 403
    assert exc.value.error_code is None
    assert not tg.permission_denied(exc.value)
    assert "private-proxy-error" not in "".join(traceback.format_exception(exc.value))


@pytest.mark.parametrize("status,description", [
    (403, "Forbidden: bot was kicked from the channel chat"),
    (400, "Bad Request: chat not found"),
])
def test_consistent_telegram_response_classifies_permission_loss(monkeypatch, status, description):
    error_response(monkeypatch, status, {"ok": False, "error_code": status, "description": description})
    with pytest.raises(tg.TelegramApiError) as exc:
        tg.TelegramApi("test").call("sendMessage")
    assert exc.value.http_status == exc.value.error_code == status
    assert tg.permission_denied(exc.value)


def test_proxy_route_has_no_bot_path_and_preserves_tunnel(monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://proxy.invalid:8080"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    request = Request("https://api.telegram.org/botexample/sendPhoto", data=b"body")
    request.timeout = 3
    tg._TimedProxy().https_open(request)
    assert request.host == "proxy.invalid:8080" and request._tunnel_host == "api.telegram.org"
    assert request.selector == "/botexample/sendPhoto"
    assert tg._TimedHandler()._context.check_hostname


def test_only_encrypted_tunnel_carries_the_bot_path(monkeypatch):
    writes = []
    handshakes = []

    class Socket:
        def setsockopt(self, *args):
            pass

        def settimeout(self, timeout):
            assert timeout > 0

        def sendall(self, data):
            writes.append((bool(handshakes), data))

        def makefile(self, mode):
            if not handshakes:
                return BytesIO(b"HTTP/1.1 200 Connection established\r\n\r\n")
            return BytesIO(b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{"ok":true,"result":true}')

        def close(self):
            pass

    def connect(self, address, *args):
        assert address == ("proxy.invalid", 8080)
        return Socket()

    def handshake(context, sock, *, server_hostname):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        handshakes.append(server_hostname)
        return sock

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://proxy.invalid:8080"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(tg._Transport, "connect", connect)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", handshake)
    assert tg.TelegramApi("test").call("getMe") is True
    assert handshakes == ["api.telegram.org"]
    assert writes[0][1].startswith(b"CONNECT api.telegram.org:443 ")
    assert all(encrypted for encrypted, data in writes if b"/bottest" in data)
    assert writes[1][1].startswith(b"POST /bottest/getMe ")


@pytest.fixture
def local_api(monkeypatch):
    # No system proxy resolution and no external requests, even if the machine
    # has configured a proxy for its loopback interface.
    monkeypatch.setattr(tg, "_proxy_route", lambda scheme, host: Request(f"{scheme}://{host}/"))
    api = tg.TelegramApi("test", timeout_seconds=5)
    api._base_url = "http://127.0.0.1:1/bottest/"
    return api


def test_dns_timeout_never_resumes_a_send_in_a_background_thread(local_api, monkeypatch):
    release = threading.Event()
    started = threading.Event()
    returned = threading.Event()
    writes = []

    def resolve(*args, **kwargs):
        started.set()
        release.wait(5)
        returned.set()
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 1))]

    def send():
        with deadline(1):
            local_api.call("sendMessage", text="test")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: writes.append(address))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(send)
        try:
            assert started.wait(2)
            with pytest.raises(tg.TelegramPreflightTimeout):
                future.result(timeout=3)
        finally:
            release.set()
        assert returned.wait(2)
    assert writes == []


def test_deadline_checked_again_after_connect_before_first_write(local_api, monkeypatch):
    writes = []
    connected = threading.Event()

    class Socket:
        def setsockopt(self, *args):
            pass

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            writes.append(data)

        def close(self):
            pass

    def connect(*args):
        connected.set()
        return Socket()

    def check():
        if connected.is_set():
            raise OperationTimeout()

    monkeypatch.setattr(tg._Transport, "connect", connect)
    monkeypatch.setattr(tg, "check_deadline", check)
    with pytest.raises(tg.TelegramPreflightTimeout):
        local_api.call("sendMessage", text="test")
    assert connected.is_set() and writes == []


@pytest.mark.parametrize("mode", ["headers", "body", "redirect"])
def test_non_main_thread_slow_response_and_redirect_stop_after_one_request(local_api, mode):
    requests = []
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            if mode == "redirect":
                self.send_response(307)
                self.send_header("Location", "/do-not-follow")
                self.end_headers()
                return
            if mode == "headers":
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Drip: ")
            else:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
            try:
                while not stop.wait(0.04):
                    self.wfile.write(b" ")
            except OSError:
                pass

        def log_message(self, *args):
            pass

    def send():
        with deadline(1):
            local_api.call("sendMessage", text="test")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        local_api._base_url = f"http://127.0.0.1:{server.server_port}/bottest/"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                start = time.monotonic()
                future = pool.submit(send)
                try:
                    if mode == "redirect":
                        with pytest.raises(tg.TelegramApiError, match="redirect_rejected"):
                            future.result(timeout=3)
                    else:
                        with pytest.raises(OperationTimeout) as exc:
                            future.result(timeout=3)
                        assert type(exc.value) is OperationTimeout
                        assert time.monotonic() - start < 3
                finally:
                    stop.set()
        finally:
            server.shutdown()
            thread.join()
    assert requests == ["/bottest/sendMessage"]

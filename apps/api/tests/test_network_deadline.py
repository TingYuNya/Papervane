"""Offline transport checks with socket pairs and a loopback-only HTTP peer."""
import http.client
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request

import pytest

from apps import network_deadline, runtime_guard
from apps.archive import engine
from apps.archive.store import Store
from apps.bot import telegram_api as telegram
from apps.worker import media
from apps.x_api import XApi, XApiError
from apps.x_providers import _SafeHttpConnectionPool


def test_resolution_limit_is_five_seconds_or_tighter(monkeypatch):
    observed = []

    def lookup(resolve, end):
        observed.append(end - time.monotonic())
        return []

    assert network_deadline.DNS_TIMEOUT_SECONDS == 5
    monkeypatch.setattr(network_deadline, "lookup", lookup)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])
    network_deadline.addresses("fixture.invalid", 443, time.monotonic() + 90)
    network_deadline.addresses("fixture.invalid", 443, time.monotonic() + 2)
    with runtime_guard.deadline(1):
        network_deadline.addresses("fixture.invalid", 443, time.monotonic() + 90)
    assert 4 < observed[0] <= 5 and 1 < observed[1] <= 2 and 0 < observed[2] <= 1


@pytest.mark.parametrize("error", [True, False])
def test_telegram_and_media_resolver_fail_before_connect(monkeypatch, error):
    monkeypatch.setattr(telegram, "_proxy_route", lambda scheme, host: Request(f"{scheme}://{host}/"))
    command = network_deadline._DNS_COMMAND
    program = "raise OSError('private-dns')" if error else "import time; time.sleep(10)"
    monkeypatch.setattr(network_deadline, "_DNS_COMMAND", (*command[:-1], program))
    monkeypatch.setattr(network_deadline, "DNS_TIMEOUT_SECONDS", 0.5 if error else 0.05)
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("unexpected connect"))
    api = telegram.TelegramApi("synthetic")
    with pytest.raises(telegram.TelegramPreflightTimeout):
        api.call("sendPhoto", photo="fixture")
    with pytest.raises(telegram.TelegramApiError, match="network_unavailable") as caught:
        api.call("getMe")
    assert "private-dns" not in str(caught.value)
    reason = "media_network_error" if error else "media_timeout"
    with pytest.raises(media.MediaPreparationError, match=reason) as caught:
        media._resolve("pbs.twimg.com", time.monotonic() + 1)
    assert caught.value.retryable


def test_thirteen_stuck_system_resolvers_are_reaped_and_sanitized(monkeypatch):
    launched = []
    spawn = subprocess.Popen
    command = network_deadline._DNS_COMMAND
    monkeypatch.setenv("PAPERVANE_MUST_STAY_LOCAL", "fixture")

    def tracked_spawn(args, **kwargs):
        assert "PAPERVANE_MUST_STAY_LOCAL" not in kwargs["env"]
        assert set(kwargs["env"]) <= {"SystemRoot"}
        assert kwargs["close_fds"]
        process = spawn(args, **kwargs)
        launched.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", tracked_spawn)
    hanging = (*command[:-1], "import time; time.sleep(10)")
    monkeypatch.setattr(network_deadline, "_DNS_COMMAND", hanging)
    for _ in range(13):
        with pytest.raises(TimeoutError):
            network_deadline.addresses("fixture.invalid", 80, time.monotonic() + 0.035)
        assert launched[-1].returncode is not None
    assert len(launched) == 13
    monkeypatch.setattr(network_deadline, "_DNS_COMMAND", command)
    addresses = network_deadline.addresses("127.0.0.1", 80, time.monotonic() + 2)
    assert addresses[0][4] == ("127.0.0.1", 80)
    assert launched[-1].returncode == 0


def test_stopped_watcher_cannot_interrupt_reused_socket():
    first = network_deadline.SocketDeadline(time.monotonic() + 0.04)
    second = network_deadline.SocketDeadline(time.monotonic() + 1)
    client, server = socket.socketpair()
    with client, server:
        first.attach(client)
        assert first.stop()
        try:
            second.attach(client)
            time.sleep(0.08)
            server.sendall(b"ok")
            assert client.recv(2) == b"ok"
        finally:
            second.stop()


def test_route_probe_excludes_bearer_path_and_payload(monkeypatch):
    def probe(scheme, host):
        assert (scheme, host) == ("https", "fixture.invalid")
        route = Request("https://fixture.invalid/")
        route.set_proxy("proxy.invalid:8123", "http")
        return route

    monkeypatch.setattr(network_deadline, "_proxy_route", probe)
    request = Request("https://fixture.invalid/private", data=b"private", headers={"Authorization": "fixture"})
    request.guard = network_deadline.SocketDeadline(time.monotonic() + 2)
    network_deadline.TimedProxy().https_open(request)
    assert request.host == "proxy.invalid:8123"
    assert request._tunnel_host == "fixture.invalid"


def test_one_hundred_stalls_interrupt_and_release_connections():
    """Hold the header or chunk line open, with idle timeouts deliberately longer."""
    peer = None

    def factory(*args):
        nonlocal peer
        conn = http.client.HTTPConnection("fixture.invalid")
        conn.sock, peer = socket.socketpair()
        original = conn.request

        def send(*args, **kwargs):
            original(*args, **kwargs)
            peer.recv(2048)
            conn.sock.settimeout(1)
            peer.sendall(reply)

        conn.request = send
        return conn

    pool = _SafeHttpConnectionPool(connection_factory=factory)
    request = Request("http://fixture.invalid/")
    for i in range(100):
        reply = b"HTTP/1.1 200 OK\r\n"
        reply += (b"X-Partial: pending" if i % 2 else
                  b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n1;pending")
        start = time.monotonic()
        try:
            with (
                pytest.raises((OSError, http.client.HTTPException)),
                pool.open(request, timeout=0.015) as response,
            ):
                response.read1(16)
            assert time.monotonic() - start < 0.8
            peer.settimeout(0.5)
            assert peer.recv(1) == b""
            assert not pool._idle
        finally:
            peer.close()

    reply = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    with pool.open(request, timeout=1) as response:
        assert response.read() == b"ok"
    assert pool._idle
    pool.close_all()
    peer.close()


def test_late_dns_only_releases_its_own_slot(monkeypatch):
    release, returned = threading.Event(), threading.Event()
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(network_deadline, "_lookup_slots", slots)
    monkeypatch.setattr(runtime_guard, "_slots", threading.BoundedSemaphore(0))

    def resolve(*args, **kwargs):
        release.wait(2)
        returned.set()
        return [(2, 1, 0, "", ("127.0.0.1", 80))]

    pool = _SafeHttpConnectionPool(resolver=resolve)
    request = Request("http://fixture.invalid/")
    request._relaydesk_allow_private_ip = True
    connections = []
    monkeypatch.setattr(socket, "socket", lambda *args: connections.append(args))
    try:
        with pytest.raises(TimeoutError):
            pool.open(request, timeout=0.1)
        with pytest.raises(TimeoutError, match="capacity"):
            pool.open(request, timeout=1)
    finally:
        release.set()
    assert returned.wait(1)
    assert slots.acquire(timeout=1)
    slots.release()
    assert not connections
    assert network_deadline.lookup(lambda: "ready", time.monotonic() + 1) == "ready"


@pytest.fixture
def peer(monkeypatch):
    paths = []
    disconnected = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            paths.append(self.path.split("?")[0])
            try:
                if self.path.startswith("/ok"):
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                    return
                if self.path.startswith("/2/tweets/search/stream?"):
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                                     b'14\r\n{"data":{"id":"1"}}\n\r\n1;pending')
                else:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Partial: ")
                for _ in range(500):
                    self.wfile.write(b"a")
                    time.sleep(0.005)
            except OSError:
                disconnected.set()

    monkeypatch.setattr(network_deadline, "_proxy_route", lambda scheme, host: Request(f"{scheme}://{host}/"))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        api = XApi("synthetic", timeout_seconds=0.15)
        api._base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            yield api, paths, disconnected
        finally:
            server.shutdown()
            worker.join(2)


def test_official_api_stops_drip_and_stream_keeps_its_own_budget(peer):
    api, paths, disconnected = peer
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(XApiError, match="network_unavailable"):
            pool.submit(api.lookup_user, "example").result(timeout=1)
        assert disconnected.wait(1)
        assert api._request("GET", "/ok") == {}
        disconnected.clear()
        stream = api.iter_filtered_stream(stop_after_seconds=0.4)
        assert next(stream).data == {"id": "1"}
        assert pool.submit(list, stream).result(timeout=1) == []
        assert disconnected.wait(1)
        assert len(paths) == 3


def test_paid_scan_timeout_keeps_cursor_and_never_replays(tmp_path, monkeypatch, peer):
    api, paths, disconnected = peer
    api._timeout_seconds = 20
    store = Store(tmp_path, 1)
    key = store.create({"bot": 2, "username": "example", "channel": -123, "mode": "paid", "kind": "all",
                            "start": "2025-01-01T00:00:00Z", "end": "2025-01-02T00:00:00Z"}, 2)
    store.append(store.get(key), "123", "cursor", [], 0)
    monkeypatch.setattr(engine, "target", lambda *args: -123)
    monkeypatch.setattr(engine.source, "XApi", lambda *args: api)
    monkeypatch.setattr(engine, "deadline", lambda seconds: runtime_guard.deadline(0.15))
    runner = engine.Engine(store, 1, {2: engine.Bot(2, "fixture", None)}, "synthetic", None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(runner.tick, key).result(timeout=1)
        assert disconnected.wait(1)
        pool.submit(runner.tick, key).result(timeout=1)
    job = store.get(key)
    assert job["paused"] and job["cursor"] == "cursor" and job["pages"] == 1
    assert job["budget"] == 1 and paths == ["/2/users/by/username/example"]
    assert store.describe(key)[0] == {}

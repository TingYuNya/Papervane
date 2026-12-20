"""Isolated system DNS for outbound requests and absolute I/O limits for X."""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from queue import Empty, Queue
from typing import TypeVar
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request

from apps.runtime_guard import remaining_timeout

_T = TypeVar("_T")
DNS_TIMEOUT_SECONDS = 5
# Do not borrow a second public-read slot while a collector already owns one.
_lookup_slots = threading.BoundedSemaphore(12)
_dns_slots = threading.BoundedSemaphore(12)
_system_resolver = socket.getaddrinfo
_DNS_COMMAND = (
    sys.executable, "-I", "-S", "-B", "-c",
    (
        "import json, socket, sys\n"
        "host, port = json.load(sys.stdin)\n"
        "records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)\n"
        "json.dump(records, sys.stdout)\n"
    ),
)


def remaining(end: float) -> float:
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("request deadline exceeded")
    return remaining_timeout(left)


def lookup(resolve: Callable[[], _T], end: float) -> _T:
    """Bound proxy probes and injected test doubles. Neither receives a request body."""
    result = Queue(maxsize=1)
    slots = _lookup_slots
    if not slots.acquire(blocking=False):
        raise TimeoutError("resolver capacity exhausted")

    def invoke():
        try:
            remaining(end)
            result.put_nowait((True, resolve()))
        except BaseException as exc:  # noqa: BLE001 - propagate even cancellation to the waiting thread
            result.put_nowait((False, exc))
        finally:
            slots.release()

    try:
        threading.Thread(target=invoke, daemon=True, name="x-lookup").start()
    except BaseException:
        slots.release()
        raise
    try:
        ok, value = result.get(timeout=remaining(end))
    except Empty:
        raise TimeoutError("lookup deadline exceeded") from None
    remaining(end)
    if not ok:
        raise value
    return value


def addresses(host: str, port: int, end: float, *, resolver=None):
    """Kill and reap a stuck system resolver before releasing its capacity."""
    end = min(end, time.monotonic() + remaining_timeout(DNS_TIMEOUT_SECONDS))
    resolver = resolver or socket.getaddrinfo
    if resolver is not _system_resolver:
        return lookup(partial(resolver, host, port, type=socket.SOCK_STREAM), end)
    # Preserve the parent's offline audit hooks before dispatch to the isolated interpreter.
    sys.audit("socket.getaddrinfo", host, port, 0, socket.SOCK_STREAM, 0)
    if not _dns_slots.acquire(blocking=False):
        raise TimeoutError("DNS capacity exhausted")
    try:
        remaining(end)
        env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
        message = json.dumps((host, port)).encode("ascii")
        with subprocess.Popen(
            _DNS_COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, close_fds=True,
        ) as process:
            try:
                data, _ = process.communicate(message, timeout=remaining(end))
            except subprocess.TimeoutExpired:
                raise TimeoutError("DNS deadline exceeded") from None
            finally:
                if process.returncode is None:
                    process.kill()
                    process.wait()
        remaining(end)
        if process.returncode:
            raise OSError("DNS resolution failed")
        return [(family, kind, proto, canon, tuple(endpoint))
                for family, kind, proto, canon, endpoint in json.loads(data)]
    finally:
        _dns_slots.release()


class SocketDeadline:
    """Own the socket even when HTTPResponse takes it away from HTTPConnection."""

    def __init__(self, end: float):
        self.end = end
        self._lock = threading.Condition()
        self._sock: socket.socket | None = None
        self._expired = False

    def attach(self, sock: socket.socket) -> None:
        with self._lock:
            sock.settimeout(remaining(self.end))
            if self._sock is None:
                threading.Thread(target=self._watch, daemon=True, name="x-deadline").start()
            self._sock = sock

    def set_end(self, end: float) -> None:
        """A long-lived stream has a separate limit for each incomplete frame."""
        with self._lock:
            remaining(self.end)
            self.end = end
            self._lock.notify()

    def _watch(self):
        with self._lock:
            while self._sock is not None:
                left = self.end - time.monotonic()
                if left > 0:
                    self._lock.wait(left)
                    continue
                self._expired = True
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    def stop(self) -> bool:
        # Synchronize shutdown with pool check-in. No late timer can hit a new request.
        with self._lock:
            self._sock = None
            self._lock.notify()
            return not self._expired and time.monotonic() < self.end


class _Connection:
    """Keep urllib's standard proxy tunnel, certificate and hostname verification."""

    def __init__(self, *args, guard: SocketDeadline, **kwargs):
        super().__init__(*args, **kwargs)
        self.guard = guard
        self._create_connection = self._dial

    def _dial(self, address, timeout, source_address):
        records = addresses(*address, self.guard.end)
        for family, kind, proto, _, endpoint in records:
            sock = socket.socket(family, kind, proto)
            try:
                self.guard.attach(sock)
                if source_address:
                    sock.bind(source_address)
                sock.connect(endpoint)
                sock.settimeout(remaining(self.guard.end))
                return sock
            except BaseException as exc:
                sock.close()
                if not isinstance(exc, OSError) or isinstance(exc, TimeoutError):
                    raise
        raise OSError("connection failed")

    def _tunnel(self):
        super()._tunnel()
        self.sock.settimeout(remaining(self.guard.end))

    def send(self, data):
        if self.sock is None:
            self.connect()
        self.guard.attach(self.sock)
        super().send(data)


class _HTTPConnection(_Connection, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_Connection, http.client.HTTPSConnection):
    pass


class TimedHandler(HTTPHandler, HTTPSHandler):
    def http_open(self, req):
        return self.do_open(partial(_HTTPConnection, guard=req.guard), req)

    def https_open(self, req):
        return self.do_open(partial(_HTTPSConnection, guard=req.guard), req, context=self._context)


def _proxy_route(scheme: str, host: str) -> Request:
    # Proxy bypass checks can call DNS. Never pass the request's headers or path.
    probe = Request(f"{scheme}://{host}/")
    handler = getattr(ProxyHandler(), f"{scheme}_open", None)
    if handler is not None:
        handler(probe)
    return probe


class TimedProxy(ProxyHandler):
    def __init__(self):
        super().__init__({})

    def _route(self, req):
        probe = lookup(partial(_proxy_route, req.type, req.host), req.guard.end)
        if probe.host != req.host or probe.has_proxy():
            req.set_proxy(probe.host, probe.type)
            for name, value in probe.header_items():
                req.add_header(name, value)

    http_open = https_open = _route

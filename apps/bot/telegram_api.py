from __future__ import annotations

import http.client
import json
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, BinaryIO, Iterator
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from apps.credential_health import begin_observation, finish_observation
from apps.network_deadline import addresses
from apps.runtime_guard import OperationTimeout, check_deadline, deadline, remaining_timeout, run_bounded


class TelegramPreflightTimeout(OperationTimeout):
    """Time expired before the first Telegram request write."""


@dataclass(frozen=True)
class TelegramUpload:
    file: BinaryIO
    filename: str
    content_type: str
    size: int


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Transport:
    """Only lookups run in a pool. All writes remain on the caller's thread."""

    def __init__(self, timeout: float):
        self.timeout = timeout
        self.active = False
        self.written = False
        self.expired = False
        self.socket: socket.socket | None = None
        self.timer: threading.Timer | None = None

    def _interrupt(self) -> None:
        self.expired = True
        # HTTPResponse may already own the socket via makefile(). Keep the
        # original reference until the entire response (including errors) ends.
        sock = self.socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def stop(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        self.socket = None

    def limit(self, sock: socket.socket) -> None:
        self.socket = sock
        if self.expired:
            raise OperationTimeout()
        sock.settimeout(remaining_timeout(self.timeout))

    def connect(self, address, timeout, source_address):
        # Resolve once and connect to a numeric address. A DNS result that
        # arrives after expiry has no socket or request to resume.
        try:
            records = addresses(*address, time.monotonic() + remaining_timeout(self.timeout))
            if not records:
                raise OSError("no_telegram_address")
        except OSError:
            # A failed resolver cannot have sent anything. Use the existing
            # pre-write interruption path, never the media-rejection fallback.
            raise OperationTimeout("DNS unavailable") from None
        self.timer = threading.Timer(remaining_timeout(self.timeout), self._interrupt)
        self.timer.daemon = True
        self.timer.start()
        last_error = None
        for family, kind, proto, _, endpoint in records:
            check_deadline()
            sock = socket.socket(family, kind, proto)
            try:
                self.limit(sock)
                if source_address:
                    sock.bind(source_address)
                sock.connect(endpoint)
                self.limit(sock)
                return sock
            except BaseException as exc:
                sock.close()
                if not isinstance(exc, OSError) or isinstance(exc, TimeoutError):
                    raise
                last_error = exc
        raise last_error or OSError("no_telegram_address")


class _TimedConnection:
    def __init__(self, *args, transport: _Transport, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = transport.connect
        self._transport = transport
        self._connecting = False

    def connect(self):
        self._connecting = True
        try:
            # Retain the standard HTTPS certificate and hostname checks and
            # CONNECT tunnel handling. TLS replaces the plain socket.
            super().connect()
            self._transport.limit(self.sock)
        finally:
            self._connecting = False

    def _tunnel(self):
        super()._tunnel()
        self._transport.limit(self.sock)

    def send(self, data):
        if self.sock is None:
            self.connect()
        self._transport.limit(self.sock)
        check_deadline()
        if not self._connecting:  # A proxy CONNECT is not a Telegram request.
            self._transport.written = True
        super().send(data)


class _HTTPConnection(_TimedConnection, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_TimedConnection, http.client.HTTPSConnection):
    pass


class _TimedHandler(HTTPHandler, HTTPSHandler):
    def http_open(self, req):
        return self.do_open(partial(_HTTPConnection, transport=req.transport), req)

    def https_open(self, req):
        return self.do_open(partial(_HTTPSConnection, transport=req.transport), req, context=self._context)


def _proxy_route(scheme: str, host: str) -> Request:
    # System proxy bypass lists may perform DNS on macOS. Resolve the route
    # using a host-only probe without the Bot path, body or an attached opener.
    probe = Request(f"{scheme}://{host}/")
    handler = getattr(ProxyHandler(), f"{scheme}_open", None)
    if handler is not None:
        handler(probe)
    return probe


class _TimedProxy(ProxyHandler):
    def __init__(self):
        super().__init__({})

    def _route(self, req):
        probe = run_bounded(partial(_proxy_route, req.type, req.host), remaining_timeout(req.timeout))
        if probe.host != req.host or probe.has_proxy():
            req.set_proxy(probe.host, probe.type)
            for name, value in probe.header_items():
                req.add_header(name, value)

    http_open = https_open = _route


def urlopen(request: Request, *, timeout: float):
    request.transport.active = True
    return build_opener(_TimedProxy(), _TimedHandler(), _NoRedirect()).open(request, timeout=timeout)


@dataclass
class TelegramApiError(RuntimeError):
    method: str
    error_code: int | None
    description: str
    retry_after: int | None = None
    http_status: int | None = None

    def __str__(self) -> str:
        return f"Telegram API {self.method} failed ({self.error_code or 'network'}): {self.description}"


class TelegramPreflightError(TelegramApiError):
    """Encoding or local file validation failed before opening the connection."""


_PERMISSION_ERRORS = (
    "not enough rights", "chat not found", "bot is not a member",
    "chat_write_forbidden", "bot was kicked", "need administrator rights", "channel_private",
    "chat_admin_required", "bot is not an administrator", "have no rights to send",
    "forbidden: bot", "forbidden: user",
)


def permission_denied(error: TelegramApiError) -> bool:
    if error.description == "invalid_response":
        return False
    return error.error_code == 403 or (
        error.error_code == 400 and any(marker in error.description.lower() for marker in _PERMISSION_ERRORS)
    )


class _Multipart:
    def __init__(self, params: dict[str, Any]) -> None:
        self.boundary = "telegram-" + secrets.token_hex(24)
        self.parts: list[bytes | TelegramUpload] = []
        uploads: list[tuple[str, TelegramUpload]] = []

        def attach(value: Any) -> Any:
            if isinstance(value, TelegramUpload):
                name = f"upload_{len(uploads)}"
                uploads.append((name, value))
                return f"attach://{name}"
            if isinstance(value, dict):
                return {key: attach(item) for key, item in value.items()}
            if isinstance(value, list):
                return [attach(item) for item in value]
            return value

        for name, value in params.items():
            if value is None:
                continue
            value = attach(value)
            self.parts.append(self._header(name) + _encode_value(value).encode("utf-8") + b"\r\n")
        for name, upload in uploads:
            check_deadline()
            if type(upload.size) is not int or upload.size <= 0:
                raise ValueError("invalid_upload_size")
            if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", upload.content_type):
                raise ValueError("invalid_upload_content_type")
            upload.file.seek(0, 2)
            if upload.file.tell() != upload.size:
                raise ValueError("upload_size_mismatch")
            upload.file.seek(0)
            self.parts.extend([self._header(name, upload), upload, b"\r\n"])
        self.parts.append(f"--{self.boundary}--\r\n".encode("ascii"))
        self.size = sum(part.size if isinstance(part, TelegramUpload) else len(part) for part in self.parts)

    def _header(self, name: str, upload: TelegramUpload | None = None) -> bytes:
        header = f'--{self.boundary}\r\nContent-Disposition: form-data; name="{quote(name, safe="")}"'
        if upload is not None:
            header += f'; filename="{quote(upload.filename, safe="")}"\r\nContent-Type: {upload.content_type}'
        return (header + "\r\n\r\n").encode("ascii")

    def __iter__(self) -> Iterator[bytes]:
        for part in self.parts:
            check_deadline()
            if isinstance(part, bytes):
                yield part
                continue
            part.file.seek(0)
            remaining = part.size
            while remaining:
                check_deadline()
                chunk = part.file.read(min(64 * 1024, remaining))
                check_deadline()
                if not isinstance(chunk, bytes) or not chunk or len(chunk) > remaining:
                    raise ValueError("upload_size_mismatch")
                remaining -= len(chunk)
                yield chunk
            if part.file.read(1):
                raise ValueError("upload_size_mismatch")


def _encode_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _has_upload(value: Any) -> bool:
    if isinstance(value, TelegramUpload):
        return True
    if isinstance(value, dict):
        return any(_has_upload(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_upload(item) for item in value)
    return False


def _read_response(response) -> dict[str, Any]:
    # Use one socket read per iteration so a slow trickle cannot silently
    # extend a multi-part delivery's deadline. getUpdates may contain 100 updates.
    maximum = 16 * 1024 * 1024
    data = bytearray()
    read = getattr(response, "read1", None) or response.read
    while True:
        check_deadline()
        chunk = read(min(65536, maximum - len(data) + 1))
        check_deadline()
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > maximum:
            raise ValueError("telegram_response_too_large")
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("invalid_response")
    return payload


class TelegramApi:
    def __init__(self, token: str, *, timeout_seconds: int = 35, credential_observer=None,
                 short_timeout_seconds: int | None = None) -> None:
        self._credential_observer = credential_observer
        self._base_url = f"https://api.telegram.org/bot{token}/"
        self._timeout_seconds = timeout_seconds
        self._short_timeout_seconds = short_timeout_seconds

    def call(self, method: str, **params: Any) -> Any:
        ticket = begin_observation(self._credential_observer)
        try:
            result = self._call(method, **params)
        except TelegramApiError as exc:
            finish_observation(self._credential_observer, ticket, exc.http_status or exc.error_code)
            raise
        finish_observation(self._credential_observer, ticket, 200, success=True)
        return result

    def _call(self, method: str, **params: Any) -> Any:
        try:
            check_deadline()
            budget = self._timeout_seconds
            if _has_upload(params):
                body = _Multipart(params)
                data = body
                headers = {
                    "Content-Type": f"multipart/form-data; boundary={body.boundary}",
                    "Content-Length": str(body.size),
                }
            else:
                if method != "getUpdates" and self._short_timeout_seconds is not None:
                    budget = min(budget, self._short_timeout_seconds)
                data = urlencode({key: _encode_value(value) for key, value in params.items() if value is not None}).encode("utf-8")
                headers = {"Content-Type": "application/x-www-form-urlencoded"}
            request = Request(self._base_url + method, data=data, headers=headers, method="POST")
            timeout = remaining_timeout(budget)
        except OperationTimeout:
            raise TelegramPreflightTimeout() from None
        except Exception:
            raise TelegramPreflightError(method, None, "network_unavailable") from None
        request.transport = _Transport(timeout)
        try:
            with deadline(timeout):
                return self._exchange(method, request, timeout)
        except OperationTimeout:
            if method.startswith("send") and request.transport.active and not request.transport.written:
                raise TelegramPreflightTimeout() from None
            # A worker's outer deadline must remain distinguishable from
            # a network timeout in a standalone Bot request.
            check_deadline()
            raise TelegramApiError(method, None, "network_unavailable") from None
        finally:
            request.transport.stop()

    def _exchange(self, method: str, request: Request, timeout: float) -> Any:
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = _read_response(response)
        except OperationTimeout:
            raise
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                raise TelegramApiError(method, None, "redirect_rejected", http_status=exc.code) from None
            try:
                payload = _read_response(exc)
            except OperationTimeout:
                raise
            except Exception:
                payload = {}
            finally:
                exc.close()
            # A gateway failure must never look like a retryable or fallback
            # rejection merely because of a conflicting error in its body.
            if exc.code >= 500:
                raise TelegramApiError(method, exc.code, "http_error", http_status=exc.code) from None
            if (payload.get("ok") is not False or type(payload.get("error_code")) is not int
                    or payload["error_code"] != exc.code or "result" in payload
                    or not isinstance(payload.get("description"), str) or not payload["description"].strip()):
                # getMe has a legacy diagnostic contract for HTTP auth status.
                # A malformed 403 must never pause a channel or authorize retry.
                diagnostic = exc.code if method == "getMe" and exc.code in {401, 403} else None
                raise TelegramApiError(method, diagnostic, "invalid_response", http_status=exc.code) from None
            self._raise_api_error(method, payload, http_status=exc.code)
        except Exception as exc:
            # urllib wraps socket errors (including TimeoutError) in URLError.
            if request.transport.expired or isinstance(getattr(exc, "reason", exc), TimeoutError):
                raise OperationTimeout() from None
            check_deadline()
            raise TelegramApiError(method, None, "network_unavailable") from None
        if payload.get("ok") is not True or "result" not in payload or "error_code" in payload:
            raise TelegramApiError(method, None, "invalid_response", http_status=200)
        return payload["result"]

    @staticmethod
    def _raise_api_error(method: str, payload: dict[str, Any], *, http_status: int) -> None:
        parameters = payload.get("parameters") if isinstance(payload.get("parameters"), dict) else {}
        code = payload.get("error_code")
        if not 400 <= code < 500:
            raise TelegramApiError(method, None, "invalid_response", http_status=http_status) from None
        retry = parameters.get("retry_after")
        description = payload.get("description")
        text = description.lower() if isinstance(description, str) else ""
        reason = next((marker for marker in _PERMISSION_ERRORS if marker in text), None)
        if not reason and method == "sendMessage" and code == 400 and any(marker in text for marker in (
            "message is too long", "can't parse entities", "message text is empty", "entities too long",
        )):
            reason = "content_rejected"
        if reason is None and (code == 403 or (method == "getChatMember" and code == 400)):
            raise TelegramApiError(method, None, "invalid_response", http_status=http_status) from None
        raise TelegramApiError(
            method=method,
            error_code=code,
            description=reason or "telegram_rejected",
            retry_after=retry if type(retry) is int and 1 <= retry <= 86400 else None,
            http_status=http_status,
        ) from None

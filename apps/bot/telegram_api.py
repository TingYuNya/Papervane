from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from typing import Any, BinaryIO, Iterator
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True)
class TelegramUpload:
    file: BinaryIO
    filename: str
    content_type: str
    size: int


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request: Request, *, timeout: int):
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


@dataclass
class TelegramApiError(RuntimeError):
    method: str
    error_code: int | None
    description: str
    retry_after: int | None = None

    def __str__(self) -> str:
        return f"Telegram API {self.method} failed ({self.error_code or 'network'}): {self.description}"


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
            if type(upload.size) is not int or upload.size < 0:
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
            if isinstance(part, bytes):
                yield part
                continue
            part.file.seek(0)
            remaining = part.size
            while remaining:
                chunk = part.file.read(min(64 * 1024, remaining))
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


from apps.credential_health import begin_observation, finish_observation


class TelegramApi:
    def __init__(self, token: str, *, timeout_seconds: int = 35, credential_observer=None) -> None:
        self._credential_observer = credential_observer
        self._base_url = f"https://api.telegram.org/bot{token}/"
        self._timeout_seconds = timeout_seconds

    def call(self, method: str, **params: Any) -> Any:
        ticket = begin_observation(self._credential_observer)
        try:
            result = self._call(method, **params)
        except TelegramApiError as exc:
            finish_observation(self._credential_observer, ticket, exc.error_code)
            raise
        finish_observation(self._credential_observer, ticket, 200, success=True)
        return result

    def _call(self, method: str, **params: Any) -> Any:
        try:
            if _has_upload(params):
                body = _Multipart(params)
                data = body
                headers = {
                    "Content-Type": f"multipart/form-data; boundary={body.boundary}",
                    "Content-Length": str(body.size),
                }
            else:
                data = urlencode({key: _encode_value(value) for key, value in params.items() if value is not None}).encode("utf-8")
                headers = {"Content-Type": "application/x-www-form-urlencoded"}
            request = Request(self._base_url + method, data=data, headers=headers, method="POST")
            with urlopen(request, timeout=self._timeout_seconds) as response:
                payload = json.load(response)
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                raise TelegramApiError(method, None, "redirect_rejected") from None
            try:
                payload = self._read_http_error(exc)
            except Exception:
                raise TelegramApiError(method, exc.code, "http_error") from None
            finally:
                exc.close()
            if exc.code in {401, 403}:
                payload["error_code"] = exc.code
            self._raise_api_error(method, payload, fallback_code=exc.code)
        except Exception:
            raise TelegramApiError(method, None, "network_unavailable") from None
        if not isinstance(payload, dict):
            raise TelegramApiError(method, None, "invalid_response")
        if not payload.get("ok"):
            self._raise_api_error(method, payload)
        return payload.get("result")

    @staticmethod
    def _read_http_error(exc: HTTPError) -> dict[str, Any]:
        try:
            payload = json.load(exc)
            return payload if isinstance(payload, dict) else {"ok": False, "error_code": exc.code, "description": "http_error"}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"ok": False, "error_code": exc.code, "description": "http_error"}

    @staticmethod
    def _raise_api_error(method: str, payload: dict[str, Any], fallback_code: int | None = None) -> None:
        parameters = payload.get("parameters") if isinstance(payload.get("parameters"), dict) else {}
        raise TelegramApiError(
            method=method,
            error_code=payload.get("error_code", fallback_code),
            description=str(payload.get("description") or "unknown_error")[:300],
            retry_after=parameters.get("retry_after"),
        )

"""Telegram's authorization-code flow; only fixed Telegram endpoints are contacted."""
import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt
from pydantic import ValidationError

from ..config import Settings
from .telegram import TelegramMiniAppUser

ISSUER = "https://oauth.telegram.org"
CALLBACK_PATH = "/api/v1/auth/telegram/browser/callback"
COOKIE_NAME = "relaydesk_telegram_login"
TTL = 600


class TelegramLoginError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_json(url: str, *, data: bytes | None = None, headers: dict | None = None) -> dict:
    try:
        with build_opener(NoRedirect).open(Request(url, data=data, headers=headers or {}), timeout=10) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError()
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except Exception as exc:
        raise TelegramLoginError("Telegram 登录服务暂不可用，请重试") from exc


def start_login(settings: Settings) -> tuple[str, str]:
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    payload = {"state": state, "nonce": nonce, "verifier": verifier, "exp": int(time.time()) + TTL}
    cookie = jwt.encode(payload, "relaydesk-oidc:" + settings.telegram_login_client_secret, algorithm="HS256")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = ISSUER + "/auth?" + urlencode({"client_id": settings.telegram_login_client_id,
        "redirect_uri": settings.telegram_login_redirect_uri, "response_type": "code",
        "scope": "openid profile", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    return url, cookie


def finish_login(settings: Settings, *, cookie: str, state: str, code: str) -> TelegramMiniAppUser:
    try:
        if not cookie or len(cookie) > 4096 or not state or len(state) > 128 or not code or len(code) > 4096:
            raise ValueError()
        pending = jwt.decode(cookie, "relaydesk-oidc:" + settings.telegram_login_client_secret,
                             algorithms=["HS256"], options={"require": ["exp", "state", "nonce", "verifier"]})
        if not hmac.compare_digest(pending["state"], state):
            raise ValueError()
        credentials = base64.b64encode(f"{settings.telegram_login_client_id}:{settings.telegram_login_client_secret}".encode()).decode()
        tokens = fetch_json(ISSUER + "/token", data=urlencode({"grant_type": "authorization_code", "code": code,
            "redirect_uri": settings.telegram_login_redirect_uri, "client_id": settings.telegram_login_client_id,
            "code_verifier": pending["verifier"]}).encode(), headers={"Authorization": "Basic " + credentials,
            "Content-Type": "application/x-www-form-urlencoded"})
        token = tokens.get("id_token")
        if not isinstance(token, str) or len(token) > 16384:
            raise ValueError()
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise ValueError()
        keys = fetch_json(ISSUER + "/.well-known/jwks.json").get("keys", [])
        matching = [key for key in keys if isinstance(key, dict) and key.get("kid") == header["kid"]
                    and key.get("kty") == "RSA" and key.get("use", "sig") == "sig" and key.get("alg", "RS256") == "RS256"]
        if len(matching) != 1:
            raise ValueError()
        verification_key = jwt.PyJWK.from_dict(matching[0], algorithm="RS256").key
        if verification_key.key_size < 2048:
            raise ValueError()
        claims = jwt.decode(token, verification_key,
            algorithms=["RS256"], audience=settings.telegram_login_client_id, issuer=ISSUER,
            options={"require": ["iss", "aud", "sub", "iat", "exp", "nonce", "id"], "strict_aud": True})
        if not isinstance(claims["nonce"], str) or not hmac.compare_digest(claims["nonce"], pending["nonce"]):
            raise ValueError()
        if type(claims["iat"]) is not int or type(claims["exp"]) is not int or int(time.time()) - claims["iat"] > TTL:
            raise ValueError()
        if type(claims["id"]) is not int or not 0 < claims["id"] < 2**63:
            raise ValueError()
        if any(value is not None and not isinstance(value, str)
               for value in (claims.get("given_name"), claims.get("family_name"), claims.get("name"))):
            raise ValueError()
        name = claims.get("given_name") or claims.get("name")
        if not isinstance(name, str) or len(name) > 255:
            raise ValueError()
        last_name = claims.get("family_name") if claims.get("given_name") else None
        username, picture = claims.get("preferred_username"), claims.get("picture")
        if any(value is not None and (not isinstance(value, str) or len(value) > limit)
               for value, limit in [(last_name, 255), (username, 64), (picture, 2048)]):
            raise ValueError()
        return TelegramMiniAppUser(id=claims["id"], first_name=name, last_name=last_name, username=username, photo_url=picture)
    except TelegramLoginError:
        raise
    except (ValueError, TypeError, KeyError, jwt.PyJWTError, ValidationError) as exc:
        raise TelegramLoginError("Telegram 登录验证失败，请重新登录") from exc

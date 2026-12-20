import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select

from apps.api.app.auth import telegram_oidc as oidc
from apps.api.app.config import Settings
from apps.api.app.db import TelegramUser, WebSession, Workspace


@pytest.fixture
def oidc_settings(settings):
    settings.cors_origins = "https://relaydesk.test"
    settings.session_cookie_secure = True
    settings.telegram_login_client_id = "123456"
    settings.telegram_login_client_secret = "synthetic-client-secret-with-enough-entropy"
    settings.telegram_login_redirect_uri = "https://relaydesk.test" + oidc.CALLBACK_PATH
    return settings


@pytest.fixture
def browser_client(app, oidc_settings):
    with TestClient(app, base_url="https://relaydesk.test", headers={"Origin": "https://relaydesk.test"}, follow_redirects=False) as client:
        yield client


@pytest.fixture
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def start(client):
    response = client.post("/api/v1/auth/telegram/browser/start")
    assert response.status_code == 200
    return response, {key: value[0] for key, value in parse_qs(urlsplit(response.json()["authorization_url"]).query).items()}


def mock_provider(monkeypatch, signing_key, params, **changes):
    now = int(time.time())
    claims = {"iss": oidc.ISSUER, "aud": "123456", "sub": "opaque-sub-not-telegram-id", "id": 900000001,
              "name": "Browser User", "given_name": "Browser", "family_name": "User", "preferred_username": "browser_user",
              "iat": now, "exp": now + 300, "nonce": params["nonce"]}
    claims.update(changes)
    key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    key.update({"kid": "test-key", "use": "sig", "alg": "RS256"})
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/token"):
            return {"id_token": jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test-key"})}
        assert url == oidc.ISSUER + "/.well-known/jwks.json"
        return {"keys": [key]}
    monkeypatch.setattr(oidc, "fetch_json", fake_fetch)
    return calls


def callback(client, params, suffix=""):
    return client.get(oidc.CALLBACK_PATH, params={"state": params["state"] + suffix, "code": "synthetic-code"})


def test_browser_success_reuses_identity_and_sets_secure_cookie(browser_client, signing_key, monkeypatch, app):
    # Browser login must reuse a verified identity, never a demo identity.
    from apps.api.tests.test_workspace_resources import login
    demo = login(browser_client, app.state.settings, 900000001)
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, demo["user"]["id"]).language_code = "zh-hans"
        db.commit()
    response, params = start(browser_client)
    assert params["scope"] == "openid profile"
    assert params["code_challenge_method"] == "S256"
    assert "secret" not in response.text
    assert "HttpOnly" in response.headers["set-cookie"] and "Secure" in response.headers["set-cookie"]
    calls = mock_provider(monkeypatch, signing_key, params)
    result = callback(browser_client, params)
    assert result.status_code == 303 and result.headers["location"] == "/"
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["referrer-policy"] == "no-referrer"
    assert oidc.COOKIE_NAME not in browser_client.cookies
    session = browser_client.get("/api/v1/auth/me").json()
    assert session["user"]["id"] == demo["user"]["id"]
    assert session["current_workspace"]["id"] == demo["current_workspace"]["id"]
    assert session["user"]["telegram_id"] == 900000001
    token_request = calls[0][1]
    body = parse_qs(token_request["data"].decode())
    verifier = body["code_verifier"][0]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == params["code_challenge"]
    assert token_request["headers"]["Authorization"].startswith("Basic ")
    assert callback(browser_client, params).headers["location"] == "/?telegram_login=failed"
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramUser)).language_code == "zh-hans"
        assert db.scalar(select(func.count()).select_from(TelegramUser)) == 1
        assert db.scalar(select(func.count()).select_from(Workspace)) == 1


@pytest.mark.parametrize("changes", [
    {"iss": "https://evil.test"}, {"aud": "wrong"}, {"aud": ["123456", "evil"]},
    {"nonce": "wrong"}, {"nonce": None}, {"exp": 1}, {"iat": 1}, {"iat": 9999999999},
    {"id": True}, {"id": "900000001"}, {"id": -1}, {"id": 2**63},
    {"given_name": "", "name": ""}, {"given_name": []}, {"preferred_username": {}},
])
def test_bad_claims_no_session(browser_client, signing_key, monkeypatch, app, changes):
    _, params = start(browser_client)
    mock_provider(monkeypatch, signing_key, params, **changes)
    result = callback(browser_client, params)
    assert result.headers["location"] == "/?telegram_login=failed"
    assert browser_client.get("/api/v1/auth/me").status_code == 401
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WebSession)) == 0
        assert db.scalar(select(func.count()).select_from(TelegramUser)) == 0


@pytest.mark.parametrize("mode", ["state", "missing", "tamper", "duplicate", "error", "expired"])
def test_bad_callback_never_contacts_provider(browser_client, monkeypatch, oidc_settings, mode):
    _, params = start(browser_client)
    monkeypatch.setattr(oidc, "fetch_json", lambda *a, **kw: pytest.fail("must not contact provider"))
    if mode == "missing":
        browser_client.cookies.clear()
    if mode in {"tamper", "expired"}:
        cookie = browser_client.cookies.get(oidc.COOKIE_NAME)
        browser_client.cookies.clear()
        if mode == "tamper":
            cookie = "invalid-cookie"
        else:
            payload = jwt.decode(cookie, options={"verify_signature": False})
            payload["exp"] = 1
            cookie = jwt.encode(payload, "relaydesk-oidc:" + oidc_settings.telegram_login_client_secret, algorithm="HS256")
        browser_client.cookies.set(oidc.COOKIE_NAME, cookie, domain="relaydesk.test", path=oidc.CALLBACK_PATH)
    pairs = [("state", params["state"] + ("wrong" if mode == "state" else "")), ("code", "test")]
    if mode == "duplicate": pairs.append(("code", "evil"))
    if mode == "error": pairs.append(("error", "access_denied"))
    response = browser_client.get(oidc.CALLBACK_PATH, params=pairs)
    assert response.headers["location"] == "/?telegram_login=failed"
    assert oidc.COOKIE_NAME not in browser_client.cookies


def test_origin_and_not_configured(client, browser_client):
    assert browser_client.post("/api/v1/auth/telegram/browser/start", headers={"Origin": "https://evil.test"}).status_code == 403
    browser_client.headers.pop("Origin")
    assert browser_client.post("/api/v1/auth/telegram/browser/start").status_code == 403


def test_unconfigured(client):
    assert client.get("/api/v1/auth/methods").json() == {"telegram_browser": False}
    assert client.post("/api/v1/auth/telegram/browser/start").status_code == 503


def test_provider_failure_is_safe(browser_client, monkeypatch):
    _, params = start(browser_client)
    def fail(*args, **kwargs):
        raise oidc.TelegramLoginError("sensitive upstream data")
    monkeypatch.setattr(oidc, "fetch_json", fail)
    result = callback(browser_client, params)
    assert result.headers["location"] == "/?telegram_login=failed"
    assert "sensitive" not in result.text


@pytest.mark.parametrize("redirect", ["http://relaydesk.test" + oidc.CALLBACK_PATH,
    "https://evil.test" + oidc.CALLBACK_PATH, "https://relaydesk.test/other",
    "https://relaydesk.test" + oidc.CALLBACK_PATH + "?next=https://evil.test"])
def test_config_rejects_unsafe_redirect(redirect):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, session_cookie_secure=True, cors_origins="https://relaydesk.test",
            telegram_login_client_id="123", telegram_login_client_secret="synthetic-secret",
            telegram_login_redirect_uri=redirect)


@pytest.mark.parametrize("mode", ["wrong-key", "hs256", "missing-kid", "unknown-kid", "bad-jwks", "missing-token", "missing-nonce"])
def test_bad_signatures_and_provider_shapes(browser_client, signing_key, monkeypatch, mode):
    _, params = start(browser_client)
    now = int(time.time())
    claims = {"iss": oidc.ISSUER, "aud": "123456", "sub": "opaque", "id": 42,
              "name": "Test", "iat": now, "exp": now + 300, "nonce": params["nonce"]}
    if mode == "missing-nonce": del claims["nonce"]
    headers = {} if mode == "missing-kid" else {"kid": "unknown" if mode == "unknown-kid" else "test-key"}
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if mode == "wrong-key" else signing_key
    token = jwt.encode(claims, "synthetic-hmac-secret-that-is-long-enough" if mode == "hs256" else key,
                       algorithm="HS256" if mode == "hs256" else "RS256", headers=headers)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    jwk["kid"] = "test-key"
    def fake(url, **kwargs):
        if url.endswith("/token"):
            return {} if mode == "missing-token" else {"id_token": token}
        return {"keys": None} if mode == "bad-jwks" else {"keys": [jwk]}
    monkeypatch.setattr(oidc, "fetch_json", fake)
    assert callback(browser_client, params).headers["location"] == "/?telegram_login=failed"


def test_long_display_name_respects_database_limits(browser_client, signing_key, monkeypatch):
    _, params = start(browser_client)
    mock_provider(monkeypatch, signing_key, params, given_name="名" * 255, family_name="姓" * 255)
    assert callback(browser_client, params).headers["location"] == "/"
    session = browser_client.get('/api/v1/auth/me').json()
    assert len(session['user']['first_name']) == 255
    assert len(session['user']['last_name']) == 255
    assert session['current_workspace'] is None
    assert session['user']['account_role'] == 'pending'


@pytest.mark.parametrize("mode", ["timeout", "oversized", "not-json", "not-object"])
def test_bounded_network_response_errors_are_safe(monkeypatch, mode):
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, count):
            assert count == 65537
            if mode == "oversized": return b"x" * count
            return b"[]" if mode == "not-object" else b"private-provider-error"
    class Opener:
        def open(self, request, timeout):
            assert timeout == 10
            if mode == "timeout": raise TimeoutError("sensitive-timeout")
            return Response()
    monkeypatch.setattr(oidc, "build_opener", lambda *args: Opener())
    with pytest.raises(oidc.TelegramLoginError, match="服务暂不可用"):
        oidc.fetch_json(oidc.ISSUER + "/token")


def test_network_redirects_are_not_followed():
    assert oidc.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test") is None


def test_callback_removes_sensitive_query_from_access_log_scope(app):
    from starlette.requests import Request
    from apps.api.app.api.auth import telegram_browser_callback
    scope = {"type": "http", "app": app, "method": "GET", "path": oidc.CALLBACK_PATH,
             "query_string": b"code=sensitive-code&state=sensitive-state", "headers": []}
    with app.state.database.session_factory() as db:
        response = telegram_browser_callback(Request(scope), db)
    assert response.status_code == 303
    assert scope["query_string"] == b""

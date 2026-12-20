import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from apps.runtime_guard import deadline
from apps.worker import post_capture as capture

POST = "https://x.com/example/status/123"


def check_failure(url, code):
    with pytest.raises(capture.CaptureUnavailable) as caught:
        capture.capture_post(url)
    assert caught.value.code == str(caught.value) == code


@pytest.mark.parametrize("url", [
    None, "", "http://x.com/a/status/1", "https://x.com.evil/a/status/1",
    "https://x.com@localhost/a/status/1", "https://x.com:443/a/status/1",
    "https://x.com/i/flow/login", "https://x.com/a/status/１２３", POST + "/photo/1",
    POST + "#fragment", POST + "?target=localhost", POST + "\n",
])
def test_reject_noncanonical_post_before_startup(monkeypatch, url):
    monkeypatch.setattr(capture, "run_bounded", lambda *_: pytest.fail("unexpected browser"))
    check_failure(url, "capture_unavailable")


def test_deadline_and_failure_codes_are_safe(monkeypatch):
    render = AsyncMock(side_effect=[TimeoutError(), RuntimeError("local path and secret"), b"bad"])
    monkeypatch.setattr(capture, "_capture", render)
    with deadline(3):
        check_failure("https://x.com/i/web/status/42", "capture_timeout")
    assert render.await_args.args[1] == "42"
    assert 0 < render.await_args.args[2] < 3
    check_failure(POST, "capture_unavailable")
    check_failure(POST, "capture_unavailable")


def request(url, kind="document", method="GET", **kwargs):
    return SimpleNamespace(
        url=url, method=method, resource_type=kind, frame=SimpleNamespace(parent_frame=None),
        redirected_from=None, post_data_buffer=None, all_headers=AsyncMock(return_value={}), **kwargs,
    )


@pytest.mark.parametrize(("url", "kind", "method", "allowed"), [
    (POST, "document", "GET", True),
    (POST + "4", "document", "GET", False),
    ("https://pbs.twimg.com/media/1", "image", "GET", True),
    ("https://abs.twimg.com/a.js", "script", "GET", True),
    ("https://pbs.twimg.com/a.js", "script", "GET", False),
    ("https://api.x.com/1.1/guest/activate.json", "xhr", "POST", True),
    ("https://x.com/i/api/graphql/abc/TweetResultByRestId", "fetch", "GET", True),
    ("https://x.com/i/api/graphql/abc/CreateTweet", "fetch", "POST", False),
    ("https://api.x.com/1.1/other.json", "xhr", "POST", False),
    ("https://x.com/analytics", "fetch", "GET", False),
    ("https://127.0.0.1/favicon.ico", "image", "GET", False),
    ("https://pbs.twimg.com@localhost/foo", "image", "GET", False),
    ("https://evil.test/x", "image", "GET", False),
])
def test_request_policy(url, kind, method, allowed):
    assert capture._allowed(request(url, kind, method), POST) is allowed


def test_no_frames_or_redirects():
    doc = request(POST)
    doc.frame.parent_frame = object()
    assert not capture._allowed(doc, POST)
    doc.frame.parent_frame = None
    doc.redirected_from = object()
    assert not capture._allowed(doc, POST)


@pytest.mark.parametrize("ip", ["127.0.0.1", "192.168.0.5", "169.254.169.254", "::1", "::ffff:10.1.0.1"])
def test_mixed_private_dns_never_reaches_transport(monkeypatch, ip):
    async def run():
        resolver = AsyncMock(return_value=[(0, ("1.1.1.1", 443)), (0, (ip, 443))])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
        transport = AsyncMock()
        route = AsyncMock(request=request(POST))
        public = capture._PublicPage(POST, transport)
        await public.route(route)
        transport.handle_async_request.assert_not_awaited()
        route.abort.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize(("status", "location", "code"), [
    (302, "https://x.com/i/flow/login", "capture_login_required"),
    (401, "", "capture_login_required"),
    (302, "https://127.0.0.1", "capture_unavailable"),
    (302, POST + "4", "capture_unavailable"),
    (403, "", "capture_unavailable"),
])
def test_transport_pins_ip_with_tls_and_never_follows(monkeypatch, status, location, code):
    monkeypatch.setattr(capture, "_address", AsyncMock(return_value="1.1.1.1"))
    transport = AsyncMock()
    transport.handle_async_request.return_value = httpx.Response(status, headers={"location": location})
    public = capture._PublicPage(POST, transport)
    route = AsyncMock(request=request(POST))
    asyncio.run(public.route(route))
    transport.handle_async_request.assert_awaited_once()
    sent = transport.handle_async_request.await_args.args[0]
    assert sent.url.host == "1.1.1.1"
    assert sent.headers["host"] == sent.extensions["sni_hostname"] == "x.com"
    assert public.error == code
    route.abort.assert_awaited_once()
    route.fulfill.assert_not_awaited()


ARTICLE = """
<article data-testid="tweet" style="width:500px;height:180px">
<a href="/example/status/123"><time datetime="2026-01-01">January 1</time></a>
<div data-testid="tweetText">Public post</div>
</article>
"""


@pytest.fixture
def chromium(monkeypatch):
    """Optional local browser test. Both the resolver and the HTTP transport are mock-only."""
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        try:
            driver.chromium.launch(chromium_sandbox=True).close()
        except playwright.Error:
            pytest.skip("sandboxed Chromium unavailable")

    class Page(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield self.html.encode()

    async def serve(self, req):
        assert req.url.path == "/example/status/123"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Page())

    monkeypatch.setattr(capture, "_address", AsyncMock(return_value="1.1.1.1"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", serve)
    return Page


def test_offline_browser_crops_only_matching_post(chromium):
    reply = ARTICLE.replace("/123", "/1234").replace("500px", "600px")
    chromium.html = reply + ARTICLE + reply
    photo = capture.capture_post(POST)
    with photo.file as stream:
        data = stream.read()
    assert len(data) == photo.size < 10_000_000 and photo.content_type == "image/jpeg"
    start = data.index(b"\xff\xc0")
    assert struct.unpack_from(">HH", data, start + 5) == (360, 1000)


@pytest.mark.parametrize("login", [True, False])
def test_collector_to_sandboxed_capture_to_fake_channel(chromium, client, app, settings, login):
    from sqlalchemy import select
    from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, ForwardCooldown
    from apps.api.tests.test_delivery_worker import FakeDeliveryApi, build_worker
    from apps.api.tests.test_post_pipeline import FakePostApi, FakeQueue, activate_pipeline, envelope
    from apps.collector.service import CollectorService
    from apps.delivery_queue import DeliveryQueueMessage

    chromium.html = ('<div role="dialog">Log in to X</div>' if login else '') + ARTICLE
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=90173, username="example")
    factory = app.state.database.session_factory
    event = envelope(source["id"], post_id="123")
    event.data.update(text="", attachments={"poll_ids": ["404"]})
    collector = CollectorService(factory, FakePostApi(), queue=FakeQueue())
    assert collector.process_envelope(event)
    with factory() as db:
        task = db.scalars(select(DeliveryTask)).one()
        assert task.post.capture_required
        msg = DeliveryQueueMessage(task.redis_message_id, task.id)
    app.state.settings.telegram_bot_username = "example_bot"
    api = FakeDeliveryApi()
    worker, queue = build_worker(app, api, bot_username="example_bot")
    status = worker.process_message(msg)
    assert queue.acked == [msg]
    with factory() as db:
        task = db.get(DeliveryTask, msg.task_id)
        if login:
            assert task.last_error_code == "capture_login_required"
            assert status == DeliveryTaskStatus.skipped and not api.calls
            assert not db.scalar(select(ForwardCooldown))
        else:
            assert task.last_error_code == "post_capture_sent"
            assert status == DeliveryTaskStatus.sent and db.scalar(select(ForwardCooldown))
            [(method, params)] = api.calls
            assert method == "sendPhoto" and params["photo"].file.closed
            assert params["photo"].size > 100 and "北京时间" in params["caption"]
            assert [e["url"] for e in params["caption_entities"] if e["type"] == "text_link"] == [
                POST, "https://t.me/example_bot",
            ]


def test_offline_browser_rejects_login_and_restrictions(chromium):
    chromium.html = '<div role="dialog">Log in to X</div>' + ARTICLE
    check_failure(POST, "capture_login_required")
    chromium.html = ARTICLE.replace("Public post", "Sensitive content")
    check_failure(POST, "capture_unavailable")
    chromium.html = ARTICLE + '<div style="position:fixed;inset:0;background:white">Overlay</div>'
    check_failure(POST, "capture_unavailable")
    chromium.html = ARTICLE.replace("180px", "3800px")
    check_failure(POST, "capture_unavailable")


def test_offline_browser_will_not_use_quote_or_unloaded_media(monkeypatch, chromium):
    monkeypatch.setattr(capture, "_TIMEOUT", 2)
    chromium.html = ARTICLE.replace("/123", "/1234").replace(
        "Public post", '<a href="/example/status/123"><time datetime="today">quote</time></a>',
    )
    check_failure(POST, "capture_timeout")
    chromium.html = ARTICLE.replace("Public post", '<img src="https://blocked.invalid/image">')
    check_failure(POST, "capture_timeout")

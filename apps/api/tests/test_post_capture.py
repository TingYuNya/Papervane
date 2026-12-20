import asyncio
import os
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from apps import runtime_guard
from apps.runtime_guard import deadline, run_bounded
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
    render = Mock(side_effect=[TimeoutError(), RuntimeError("local path and secret"), b"bad"])
    monkeypatch.setattr(capture.capture_process, "render", render)
    with deadline(3):
        check_failure("https://x.com/i/web/status/42", "capture_timeout")
    assert render.call_args.args[0] == "https://x.com/i/web/status/42"
    assert 0 < render.call_args.args[1] - time.monotonic() < 3
    check_failure(POST, "capture_unavailable")
    check_failure(POST, "capture_unavailable")


def test_capture_has_independent_capacity_and_recovers(monkeypatch):
    monkeypatch.setattr(runtime_guard, "_slots", threading.BoundedSemaphore(1))
    started = threading.Barrier(3)
    resume = threading.Event()

    def render(url, end):
        started.wait(5)
        assert resume.wait(5)
        return b"\xff\xd8\xff"

    monkeypatch.setattr(capture.capture_process, "render", render)
    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [executor.submit(capture.capture_post, POST) for _ in range(2)]
        try:
            started.wait(5)
            check_failure(POST, "capture_busy")
            assert run_bounded(lambda: "ordinary read", 1) == "ordinary read"
        finally:
            resume.set()
        for job in jobs:
            job.result().file.close()


def test_one_hundred_timeouts_reap_children_and_next_capture_works(monkeypatch):
    renderer = capture.capture_process
    render = renderer.render
    launch = subprocess.Popen
    processes = []
    directories = []

    def track(*args, **kwargs):
        assert POST not in str(args) and "TEST_RENDERER_SECRET" not in kwargs["env"]
        directories.append(Path(kwargs["env"]["TMPDIR"]))
        proc = launch(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setenv("TEST_RENDERER_SECRET", "dummy")
    monkeypatch.setattr(subprocess, "Popen", track)
    monkeypatch.setattr(renderer, "_COMMAND", (sys.executable, "-B", "-S", "-c", "import time;time.sleep(30)"))
    # Shorten only the renderer clock. The caller must wait for cleanup so
    # capacity rejection cannot masquerade as one of the 100 actual timeouts.
    monkeypatch.setattr(capture, "_TIMEOUT", 3)
    monkeypatch.setattr(renderer, "render", lambda url, end: render(url, min(end, time.monotonic() + .06)))
    for _ in range(100):
        check_failure(POST, "capture_timeout")
    monkeypatch.setattr(renderer, "render", render)
    monkeypatch.setattr(renderer, "_COMMAND", (
        sys.executable, "-B", "-S", "-c",
        "import sys;sys.stdin.buffer.read();sys.stdout.buffer.write(b'\\xff\\xd8\\xff')",
    ))
    capture.capture_post(POST).file.close()
    assert len(processes) == 101
    assert all(p.returncode is not None and p.stdin.closed and p.stdout.closed for p in processes)
    assert all(not directory.exists() for directory in directories)


def assert_gone(pid):
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(.02)
    pytest.fail("renderer descendant survived timeout")


@pytest.mark.skipif(os.name == "nt", reason="POSIX session isolation")
def test_timeout_kills_detached_grandchild_but_not_unrelated_process(monkeypatch, tmp_path):
    marker = tmp_path / "ids"
    script = f"""
import os, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-S", "-c", "import time;time.sleep(30)"], start_new_session=True)
Path({str(marker)!r}).write_text(f"{{os.getpid()}} {{child.pid}}")
time.sleep(30)
"""
    command = (sys.executable, "-B", "-S", "-c", script)
    monkeypatch.setattr(capture.capture_process, "_COMMAND", command)
    monkeypatch.setattr(capture, "_TIMEOUT", 1)
    other = subprocess.Popen([sys.executable, "-S", "-c", "import time;time.sleep(30)"], start_new_session=True)
    try:
        check_failure(POST, "capture_timeout")
        for pid in map(int, marker.read_text().split()):
            assert_gone(pid)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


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

    def page(html, stall_marker=""):
        # A new interpreter cannot inherit parent monkeypatches.
        command = (sys.executable, "-B", "-m", "apps.api.tests.test_post_capture",
                   str(Path(playwright.__file__).resolve().parents[2]), html, str(stall_marker))
        monkeypatch.setattr(capture.capture_process, "_COMMAND", command)

    return page


def offline_renderer(playwright_dir, html, stall_marker):
    """Install both mock transports before the renderer sees the URL."""
    sys.path.append(playwright_dir)

    class Page(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield html.encode()

    async def serve(self, req):
        assert req.url.path == "/example/status/123"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Page())

    capture._address = AsyncMock(return_value="1.1.1.1")
    httpx.AsyncHTTPTransport.handle_async_request = serve
    if stall_marker:
        from playwright.async_api import Browser

        async def blocked(*args, **kwargs):
            drivers = capture.capture_process._children(os.getpid())
            browsers = {pid for driver in drivers for pid in capture.capture_process._children(driver)}
            assert drivers and browsers
            pids = drivers | browsers | {os.getpid()}
            Path(stall_marker).write_text(" ".join(map(str, pids)))
            time.sleep(30)  # noqa: ASYNC251 - deliberately wedge the browser event loop

        Browser.close = blocked
    return capture.capture_process._main()


def test_offline_browser_crops_only_matching_post(chromium):
    reply = ARTICLE.replace("/123", "/1234").replace("500px", "600px")
    chromium(reply + ARTICLE + reply)
    photo = capture.capture_post(POST)
    with photo.file as stream:
        data = stream.read()
    assert len(data) == photo.size < 10_000_000 and photo.content_type == "image/jpeg"
    start = data.index(b"\xff\xc0")
    assert struct.unpack_from(">HH", data, start + 5) == (360, 1000)


@pytest.mark.skipif(os.name == "nt", reason="POSIX PID verification")
def test_stuck_browser_close_reaps_real_sandboxed_chromium(monkeypatch, chromium, tmp_path):
    marker = tmp_path / "browser"
    chromium(ARTICLE, marker)
    monkeypatch.setattr(capture, "_TIMEOUT", 4)
    check_failure(POST, "capture_timeout")
    for pid in map(int, marker.read_text().split()):
        assert_gone(pid)


@pytest.mark.parametrize("login", [True, False])
def test_collector_to_sandboxed_capture_to_fake_channel(chromium, client, app, settings, login):
    from sqlalchemy import select
    from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, ForwardCooldown
    from apps.api.tests.test_delivery_worker import FakeDeliveryApi, build_worker
    from apps.api.tests.test_post_pipeline import FakePostApi, FakeQueue, activate_pipeline, envelope
    from apps.collector.service import CollectorService
    from apps.delivery_queue import DeliveryQueueMessage

    chromium(('<div role="dialog">Log in to X</div>' if login else '') + ARTICLE)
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
    chromium('<div role="dialog">Log in to X</div>' + ARTICLE)
    check_failure(POST, "capture_login_required")
    chromium(ARTICLE.replace("Public post", "Sensitive content"))
    check_failure(POST, "capture_unavailable")
    chromium(ARTICLE + '<div style="position:fixed;inset:0;background:white">Overlay</div>')
    check_failure(POST, "capture_unavailable")
    chromium(ARTICLE.replace("180px", "3800px"))
    check_failure(POST, "capture_unavailable")


def test_offline_browser_will_not_use_quote_or_unloaded_media(monkeypatch, chromium):
    monkeypatch.setattr(capture, "_TIMEOUT", 2)
    chromium(ARTICLE.replace("/123", "/1234").replace(
        "Public post", '<a href="/example/status/123"><time datetime="today">quote</time></a>',
    ))
    check_failure(POST, "capture_timeout")
    chromium(ARTICLE.replace("Public post", '<img src="https://blocked.invalid/image">'))
    check_failure(POST, "capture_timeout")


if __name__ == "__main__":
    sys.exit(offline_renderer(*sys.argv[1:]))

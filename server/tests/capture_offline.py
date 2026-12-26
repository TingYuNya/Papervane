"""Optional offline tests. Run with the capture Python and PLAYWRIGHT_BROWSERS_PATH set."""
import asyncio
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "delivery"))
import capture

TARGET = "https://x.com/example/status/123"
ARTICLE = """
<article data-testid="tweet" style="width:500px;height:180px">
<a href="/Example/status/123"><time datetime="2026-01-01">January 1</time></a>
<div data-testid="tweetText">Public post</div></article>
"""


def request(url=TARGET, kind="document", method="GET"):
    return SimpleNamespace(
        url=url, resource_type=kind, method=method, frame=SimpleNamespace(parent_frame=None),
        redirected_from=None, post_data_buffer=None,
        all_headers=AsyncMock(return_value={"cookie": "blocked", "authorization": "blocked"}),
    )


class Policy(unittest.IsolatedAsyncioTestCase):
    def test_only_requested_status(self):
        self.assertTrue(capture.allowed(request(), TARGET))
        doc = request()
        doc.frame.parent_frame = object()
        self.assertFalse(capture.allowed(doc, TARGET))
        doc = request()
        doc.redirected_from = object()
        self.assertFalse(capture.allowed(doc, TARGET))
        api = "https://x.com/i/api/graphql/abcd/TweetDetail?variables=%7B%22focalTweetId%22%3A%22123%22%7D"
        self.assertTrue(capture.allowed(request(api, "fetch"), TARGET))
        for item in [
            request(TARGET + "4"), request(TARGET + "?a=1"), request(TARGET, method="POST"),
            request(api.replace("123", "124"), "fetch"),
            request("https://api.x.com/1.1/account/settings.json", "xhr"),
            request("https://pbs.twimg.com@localhost/test.jpg", "image"),
            request("https://pbs.twimg.com/test.js", "script"),
            request("https://x.com/i/flow/login"), request("file:///etc/hosts"),
        ]:
            self.assertFalse(capture.allowed(item, TARGET))

    async def test_private_and_mixed_dns_rejected(self):
        for ip in ["127.0.0.1", "169.254.169.254", "10.0.0.1", "100.64.0.1", "::1", "::ffff:127.0.0.1"]:
            with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=[
                (0, ("1.1.1.1", 443)), (0, (ip, 443)),
            ]), self.assertRaises(ValueError):
                await capture.address("x.com")

    async def test_pinned_tls_no_session_or_redirect(self):
        transport = AsyncMock()
        transport.handle_async_request.return_value = httpx.Response(302, headers={"location": TARGET + "4"})
        route = SimpleNamespace(request=request(), fulfill=AsyncMock(), abort=AsyncMock())
        with patch.object(capture, "address", return_value="1.1.1.1"):
            await capture.PublicPage(TARGET, transport).route(route)
        sent = transport.handle_async_request.await_args.args[0]
        self.assertEqual(sent.url.host, "1.1.1.1")
        self.assertEqual(sent.headers["host"], "x.com")
        self.assertEqual(sent.extensions["sni_hostname"], "x.com")
        self.assertNotIn("cookie", sent.headers)
        self.assertNotIn("authorization", sent.headers)
        route.abort.assert_awaited_once()
        route.fulfill.assert_not_awaited()


# Both processes run isolated, just like capture.rs. Install fakes before starting Playwright.
OFFLINE = """
import sys
sys.path.extend(PATHS)
import capture
import httpx
from playwright.async_api import Page
async def address(host):
    return '1.1.1.1'
async def serve(self, req):
    assert req.url.host == '1.1.1.1' and req.url.path == '/example/status/123'
    return httpx.Response(200, headers={'content-type': 'text/html; charset=utf-8'}, stream=httpx.ByteStream(HTML.encode()))
wait = Page.wait_for_function
async def quick(self, *args, **kwargs):
    return await wait(self, *args, **kwargs, timeout=1400)
Page.wait_for_function = quick
capture.address = address
httpx.AsyncHTTPTransport.handle_async_request = serve
sys.exit(capture.main())
"""
BLOCK_CLOSE = """
import os, time
from playwright.async_api import Browser
async def blocked(*args):
    drivers = capture.children(os.getpid())
    browsers = {pid for driver in drivers for pid in capture.children(driver)}
    assert drivers and browsers
    with open('started', 'w') as mark:
        mark.write(' '.join(map(str, drivers | browsers | {os.getpid()})))
    time.sleep(30)
Browser.close = blocked
"""
STUCK = """
import sys, os, time, subprocess
sys.path.extend(PATHS)
import capture
if sys.argv[1:]:
    child = subprocess.Popen([sys.executable, '-IB', '-c', 'import time; time.sleep(30)'], start_new_session=True)
    with open('started', 'w') as mark:
        mark.write(f'{os.getpid()} {child.pid}')
    time.sleep(30)
else:
    sys.exit(capture.supervise(sys.stdin.buffer.readline(), sys.orig_argv[-1], budget=1))
"""


class Browser(unittest.TestCase):
    def invoke(self, script, cancel=False):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryFile() as output:
            env = {"HOME": temp, "TMPDIR": temp, "PATH": "/usr/bin:/bin",
                   "PLAYWRIGHT_BROWSERS_PATH": os.environ["PLAYWRIGHT_BROWSERS_PATH"]}
            with subprocess.Popen(
                [sys.executable, "-IB", "-c", script.replace("PATHS", repr(sys.path))],
                stdin=subprocess.PIPE, stdout=output, cwd=temp, env=env,
            ) as proc:
                proc.stdin.write(f"{TARGET}\n".encode())
                proc.stdin.flush()
                marker = Path(temp, "started")
                if cancel:
                    wait_until(marker.exists)
                    proc.stdin.close()
                code = proc.wait(timeout=20)
                if script == STUCK or cancel:
                    pids = list(map(int, marker.read_text().split()))
                    self.assertGreaterEqual(len(pids), 2)
                    for pid in pids:
                        wait_until(lambda pid=pid: stopped(pid))
                output.seek(0)
                return code, output.read()

    def test_exact_article(self):
        reply = ARTICLE.replace("123", "1234").replace("500px", "600px")
        code, image = self.invoke(OFFLINE.replace("HTML", repr(reply + ARTICLE + reply)))
        self.assertEqual(code, 0)
        self.assertTrue(image.startswith(b"\xff\xd8\xff") and image.endswith(b"\xff\xd9"))
        self.assertEqual(struct.unpack_from(">HH", image, image.index(b"\xff\xc0") + 5), (360, 1000))

    def test_login_protection_and_wrong_author(self):
        for html, code in [
            ('<div role="dialog">Log in to X</div>' + ARTICLE, capture.LOGIN),
            (ARTICLE.replace("Public post", "Sensitive content"), capture.SKIP),
            (ARTICLE.replace("Public post", "Posts are protected"), capture.SKIP),
            ('<div data-testid="error-detail">Error</div>' + ARTICLE, capture.SKIP),
            ('<article data-testid="tweet">' + ARTICLE + '</article>', capture.SKIP),
            (ARTICLE.replace("Example", "another"), capture.SKIP),
            (ARTICLE.replace("/123", "/1234").replace(
                "Public post", '<a href="/example/status/123"><time datetime="today">quote</time></a>',
            ), capture.SKIP),
        ]:
            with self.subTest(code=code):
                self.assertEqual(self.invoke(OFFLINE.replace("HTML", repr(html))), (code, b""))

    def test_deadline_and_cancel_kill_detached_descendants(self):
        for cancel in (False, True):
            self.assertEqual(self.invoke(STUCK, cancel=cancel), (capture.TIMEOUT, b""))

    def test_cancel_stalled_browser_close(self):
        command = OFFLINE.replace("HTML", repr(ARTICLE)).replace("sys.exit", BLOCK_CLOSE + "\nsys.exit")
        self.assertEqual(self.invoke(command, cancel=True), (capture.TIMEOUT, b""))


def wait_until(condition):
    end = time.monotonic() + 3
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("process cleanup timed out")
        time.sleep(0.02)


def stopped(pid):
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True


if __name__ == "__main__":
    unittest.main()

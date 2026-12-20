"""Capture one public X status in an anonymous, short-lived Chromium context."""
from __future__ import annotations

import asyncio
import io
import ipaddress
import re
import socket
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from apps.runtime_guard import ReaderBusy, remaining_timeout, run_bounded
from apps.worker import capture_process

if TYPE_CHECKING:
    from apps.bot.telegram_api import TelegramUpload

_STATUS = re.compile(r"https://x\.com/(?:[a-zA-Z0-9_]{1,15}|i/web)/status/([0-9]{1,32})")
_TIMEOUT = 18
_CAPTURE_SLOTS = threading.BoundedSemaphore(2)
_LOGIN = "capture_login_required"
_UNAVAILABLE = "capture_unavailable"
_TIMEOUT_CODE = "capture_timeout"


class CaptureUnavailable(RuntimeError):
    def __init__(self, code: str = _UNAVAILABLE):
        self.code = code if code in (_LOGIN, _TIMEOUT_CODE, "capture_busy") else _UNAVAILABLE
        super().__init__(self.code)


def _allowed(request, post_url: str) -> bool:
    url = request.url
    if (len(url) > 8192 or not url.isascii() or "\\" in url or "#" in url
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        return False
    parsed = urlsplit(url)
    if parsed.scheme != "https" or request.redirected_from is not None:
        return False
    host, kind = parsed.netloc, request.resource_type
    if kind == "document":
        return request.method == "GET" and url == post_url and request.frame.parent_frame is None
    if kind in {"xhr", "fetch"} and host in {"x.com", "api.x.com"}:
        path = parsed.path.removeprefix("/i/api")
        if path == "/1.1/guest/activate.json":
            return request.method == "POST"
        return request.method == "GET" and path.startswith(("/graphql/", "/1.1/", "/2/"))
    if request.method != "GET":
        return False
    return ((host == "abs.twimg.com" and kind in {"script", "stylesheet", "font", "image"})
            or (host == "pbs.twimg.com" and kind == "image"))


async def _address(host: str) -> str:
    answers = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for *_, endpoint in answers:
        address = ipaddress.ip_address(endpoint[0])
        if not address.is_global or address.is_multicast or address.is_reserved or "%" in endpoint[0]:
            raise CaptureUnavailable()
    if not answers:
        raise CaptureUnavailable()
    return next((row[-1][0] for row in answers if row[0] == socket.AF_INET), answers[0][-1][0])


class _PublicPage:
    """Chromium is offline. Relay only allowlisted requests, pinning DNS through TLS."""

    def __init__(self, url: str, transport: httpx.AsyncHTTPTransport, browser_error=RuntimeError):
        self.url = url
        self.transport = transport
        self.error = _UNAVAILABLE
        self.browser_error = browser_error
        self.requests_left = 180
        self.bytes_left = 32_000_000
        self.addresses = {}

    async def route(self, route):
        request = route.request
        try:
            if self.requests_left > 0 and self.bytes_left > 0 and _allowed(request, self.url):
                self.requests_left -= 1
                if await self._relay(route, request):
                    return
        except (TimeoutError, httpx.TimeoutException):
            self.error = _TIMEOUT_CODE
        except (CaptureUnavailable, OSError, ValueError, httpx.HTTPError, self.browser_error):
            if request.resource_type == "document":
                self.error = _UNAVAILABLE
        with suppress(self.browser_error):  # Closed browser or tab.
            await route.abort()

    async def _relay(self, route, request):
        url = httpx.URL(request.url)
        host = url.host
        if host not in self.addresses:
            self.addresses[host] = await _address(host)
        headers = await request.all_headers()
        headers.update({"host": host, "accept-encoding": "identity"})
        # Direct transport: no redirect, cookie jar, proxy or client URL log.
        outgoing = httpx.Request(
            request.method, url.copy_with(host=self.addresses[host]), headers=headers,
            content=request.post_data_buffer,
            extensions={"sni_hostname": host, "timeout": httpx.Timeout(5).as_dict()},
        )
        response = await self.transport.handle_async_request(outgoing)
        try:
            if not response.is_success:
                if request.resource_type == "document" and (
                    response.status_code == 401
                    or re.match(r"^(?:https://x\.com)?/(?:i/flow/)?login\b", response.headers.get("location", ""))
                ):
                    self.error = _LOGIN
                return False
            data = bytearray()
            async for chunk in response.aiter_raw():
                self.bytes_left -= len(chunk)
                if self.bytes_left < 0 or len(data) + len(chunk) > 8_000_000:
                    return False
                data.extend(chunk)
            headers = {k: v for k, v in response.headers.items()
                       if k not in {"connection", "transfer-encoding", "content-length", "location", "refresh"}}
            await route.fulfill(status=response.status_code, headers=headers, body=bytes(data))
            return True
        finally:
            await response.aclose()


# Only the outer timestamp permalink identifies the post. A link in a quote,
# reply body or analytics button is insufficient, even if it contains the ID.
_READY = r"""
id => {
    const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const dialog = [...document.querySelectorAll('[aria-modal=true], [role=dialog], [data-testid=sheetDialog], input[autocomplete=username]')]
        .find(visible);
    const login = /log in|sign in|登录|登入/i;
    if (dialog) return login.test(dialog.innerText) || dialog.tagName === 'INPUT' ?
        'capture_login_required' : 'capture_unavailable';
    const articles = [...document.querySelectorAll('article[data-testid=tweet]')].filter(visible);
    if (!articles.length && /^(?:Log in to X|Sign in to X|登录 X|登入 X)/i.test(document.body.innerText.trim()))
        return 'capture_login_required';
    for (const article of articles) {
        const stamp = [...article.querySelectorAll('a[href] time[datetime]')].find(time => {
            const a = time.closest('a');
            return visible(time) && a.closest('article') === article &&
                !a.parentElement.closest('[role=link], [data-testid=tweetText], [data-testid=quoteTweet]');
        });
        if (!stamp) continue;
        const a = stamp.closest('a');
        const m = a.pathname.match(/^\/(?:[a-zA-Z0-9_]{1,15}|i\/web)\/status\/([0-9]{1,32})$/);
        if (a.origin !== 'https://x.com' || !m || m[1] !== id) continue;
        if (/log in to (?:see|view)|登录后(?:才)?可(?:见|查看)/i.test(article.innerText))
            return 'capture_login_required';
        if (article.querySelector('[data-testid=tombstone], [data-testid=sensitiveMediaWarning], article') ||
            /sensitive (?:media|content)|subscribers only|only subscribers|post is unavailable|敏感内容|敏感媒体|仅限订阅者|此帖子不可用/i.test(article.innerText))
            return 'capture_unavailable';
        if ([...article.querySelectorAll('img')].some(img => visible(img) && (!img.complete || !img.naturalWidth)))
            return false;
        if (article.querySelector('[role=progressbar]')) return false;
        const content = '[data-testid=tweetText], [data-testid=tweetPhoto], [data-testid="card.wrapper"], ' +
            '[data-testid=cardPoll], [data-testid=twitterArticleReadView], [data-testid=twitterArticleRichTextView]';
        if ([...article.querySelectorAll(content)]
            .some(el => visible(el) && (el.innerText.trim() || el.querySelector('img')))) return article;
    }
    return false;
}
"""


async def _screenshot(page, public: _PublicPage, post_id: str) -> bytes:
    response = await page.goto(public.url, wait_until="domcontentloaded")
    if response is None or not response.ok or page.url != public.url:
        raise CaptureUnavailable(public.error)
    element = await page.wait_for_function(_READY, arg=post_id)
    if not element.as_element():
        raise CaptureUnavailable(await element.json_value())
    await element.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
    box = await element.bounding_box()
    if not box or not 240 <= box["width"] <= 900 or not 60 <= box["height"] <= 3600:
        raise CaptureUnavailable()
    image = await element.screenshot(type="jpeg", quality=88, animations="disabled")
    after = await element.bounding_box()
    if not after or any(after[k] != box[k] for k in ("width", "height")):
        raise CaptureUnavailable()
    if page.url != public.url or not await element.evaluate(
        """(el, id) => {
            const box = el.getBoundingClientRect();
            const top = Math.max(0, box.top), bottom = Math.min(innerHeight, box.bottom);
            return top < bottom && el.contains(document.elementFromPoint(
                box.left + box.width / 2, (top + bottom) / 2
            )) && (""" + _READY + ")(id) === el; }", post_id
    ):
        raise CaptureUnavailable()
    return image


async def _capture(url: str, post_id: str, timeout: float) -> bytes:
    from playwright.async_api import Error, async_playwright
    from playwright.async_api import TimeoutError as BrowserTimeout

    env = capture_process.environment()
    limits = httpx.Limits(max_connections=12, max_keepalive_connections=0)
    async with httpx.AsyncHTTPTransport(trust_env=False, limits=limits) as transport:
        public = _PublicPage(url, transport, Error)
        try:
            async with asyncio.timeout(timeout), async_playwright() as driver:
                browser = await driver.chromium.launch(
                    headless=True, chromium_sandbox=True, env=env,
                    args=["--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server"],
                )
                try:
                    context = await browser.new_context(
                        offline=True, service_workers="block", accept_downloads=False,
                        viewport={"width": 900, "height": 1200}, device_scale_factor=2, locale="zh-CN",
                    )
                    await context.route("**/*", public.route)
                    await context.route_web_socket("**/*", lambda ws: ws.close())
                    return await _screenshot(await context.new_page(), public, post_id)
                finally:
                    await browser.close()
        except BrowserTimeout:
            raise CaptureUnavailable(_TIMEOUT_CODE) from None
        except Error:
            raise CaptureUnavailable(public.error) from None


def capture_post(post_url: str) -> TelegramUpload:
    """Return a caller-owned, in-memory photo. No accounts, retries or alternative renderers."""
    match = _STATUS.fullmatch(post_url) if isinstance(post_url, str) else None
    if not match:
        raise CaptureUnavailable()
    try:
        budget = remaining_timeout(_TIMEOUT)
        end = time.monotonic() + budget
        # The supervisor keeps its own deadline even if a caller's alarm interrupts the wait.
        data = run_bounded(lambda: capture_process.render(post_url, end), budget, pool=_CAPTURE_SLOTS)
    except CaptureUnavailable:
        raise
    except ReaderBusy:
        raise CaptureUnavailable("capture_busy") from None
    except TimeoutError:
        raise CaptureUnavailable(_TIMEOUT_CODE) from None
    except (ImportError, OSError, RuntimeError, ValueError, httpx.HTTPError):
        raise CaptureUnavailable() from None
    if not data.startswith(b"\xff\xd8\xff") or len(data) > capture_process.MAX_IMAGE:
        raise CaptureUnavailable()
    from apps.bot.telegram_api import TelegramUpload

    return TelegramUpload(io.BytesIO(data), "post.jpg", "image/jpeg", len(data))

"""Embedded by capture.rs. Derived from apps/worker/{post_capture,capture_process}.py.

The browser stays offline. Only a pinned, anonymous transport can serve it.
The supervisor reads the status URL from a pipe and watches for cancellation.
"""
import ctypes
import os
import re
import select
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

LOGIN, TIMEOUT, SKIP = 10, 11, 12
STATUS = re.compile(r"https://x\.com/([a-zA-Z0-9_]{1,15})/status/([1-9][0-9]{0,31})")


def children(pid):
    if sys.platform == "darwin":
        list_children = ctypes.CDLL("/usr/lib/libproc.dylib").proc_listchildpids
        size = 32
        while True:
            ids = (ctypes.c_int * size)()
            count = list_children(pid, ids, ctypes.sizeof(ids))
            if count < 0:
                raise OSError()
            if count < size:
                return set(ids[:count])
            size *= 2
    ids = set()
    for task in Path(f"/proc/{pid}/task").iterdir():
        with suppress(FileNotFoundError):
            ids.update(map(int, (task / "children").read_text().split()))
    return ids


def stop(pid):
    # Chromium starts a separate session. Freeze each parent before looking up its children.
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGSTOP)
        try:
            for child in children(pid):
                with suppress(OSError):
                    stop(child)
        finally:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)


def supervise(message, script, budget=16):
    children(os.getpid())  # Require process tree inspection before launching anything.
    if select.select([sys.stdin], [], [], 0)[0]:
        return TIMEOUT
    end = time.monotonic() + budget
    proc = subprocess.Popen(
        [sys.executable, "-IB", "-c", script, "render"],
        stdin=subprocess.PIPE, start_new_session=True,
    )
    try:
        with proc.stdin:
            proc.stdin.write(message)
        while proc.poll() is None:
            if time.monotonic() >= end or select.select([sys.stdin], [], [], 0.04)[0]:
                return TIMEOUT
        return proc.returncode if proc.returncode in (0, LOGIN, TIMEOUT) else SKIP
    finally:
        if proc.returncode is None:
            try:
                stop(proc.pid)
            finally:
                proc.kill()
                proc.wait()


def allowed(request, target):
    import json

    url = request.url
    if (len(url) > 8192 or not url.isascii() or "\\" in url or "#" in url
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        return False
    parsed = urlsplit(url)
    if parsed.scheme != "https" or request.redirected_from is not None:
        return False
    host, kind = parsed.netloc, request.resource_type
    if kind == "document":
        return request.method == "GET" and url == target and request.frame.parent_frame is None
    if kind in {"xhr", "fetch"} and host in {"x.com", "api.x.com"}:
        path = parsed.path.removeprefix("/i/api")
        if path == "/1.1/guest/activate.json":
            return request.method == "POST" and not parsed.query and not request.post_data_buffer
        if request.method != "GET" or not re.fullmatch(
            r"/graphql/[a-zA-Z0-9_-]+/(?:TweetDetail|TweetResultByRestId)", path
        ):
            return False
        variables = parse_qs(parsed.query).get("variables", [])
        if len(variables) != 1:
            return False
        try:
            args = json.loads(variables[0])
        except (ValueError, RecursionError):
            return False
        key = "tweetId" if path.endswith("/TweetResultByRestId") else "focalTweetId"
        return isinstance(args, dict) and args.get(key) == target.rsplit("/", 1)[1]
    return request.method == "GET" and (
        (host == "abs.twimg.com" and kind in {"script", "stylesheet", "font", "image"})
        or (host == "pbs.twimg.com" and kind == "image")
    )


async def address(host):
    import asyncio
    import ipaddress
    import socket

    # Only direct public IPv4 endpoints. Reject mixed, private and transition answers.
    answers = await asyncio.get_running_loop().getaddrinfo(
        host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM,
    )
    if not answers:
        raise ValueError()
    for *_, endpoint in answers:
        ip = ipaddress.IPv4Address(endpoint[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip in ipaddress.IPv4Network("192.0.0.0/24"):
            raise ValueError()
    return answers[0][-1][0]


class PublicPage:
    def __init__(self, url, transport):
        self.url = url
        self.transport = transport
        self.ips = {}
        self.requests_left = 180
        self.bytes_left = 32_000_000

    async def route(self, route):
        import httpx
        from playwright.async_api import Error

        try:
            if self.requests_left > 0 and self.bytes_left > 0 and allowed(route.request, self.url):
                self.requests_left -= 1
                if await self.relay(route):
                    return
        except (OSError, ValueError, httpx.HTTPError, Error):
            pass
        with suppress(Error):
            await route.abort()

    async def relay(self, route):
        import httpx

        request = route.request
        url = httpx.URL(request.url)
        host = url.host
        if host not in self.ips:
            self.ips[host] = await address(host)
        # No incoming cookies, session headers, proxies, redirects or shared client state.
        keep = {"accept", "accept-language", "content-type", "user-agent"}
        if request.resource_type in {"xhr", "fetch"}:
            keep.update({"authorization", "x-guest-token", "x-client-transaction-id", "x-twitter-client-language"})
        headers = {k: v for k, v in (await request.all_headers()).items() if k in keep}
        headers.update({"host": host, "accept-encoding": "identity"})
        response = await self.transport.handle_async_request(httpx.Request(
            request.method, url.copy_with(host=self.ips[host]), headers=headers,
            extensions={"sni_hostname": host, "timeout": httpx.Timeout(5).as_dict()},
        ))
        try:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                return False
            data = bytearray()
            async for chunk in response.aiter_raw():
                self.bytes_left -= len(chunk)
                if self.bytes_left < 0 or len(data) + len(chunk) > 8_000_000:
                    return False
                data.extend(chunk)
            headers = {k: v for k, v in response.headers.items() if k not in {
                "connection", "transfer-encoding", "content-length", "location", "refresh", "set-cookie",
            }}
            await route.fulfill(status=200, headers=headers, body=bytes(data))
            return True
        finally:
            await response.aclose()


# Require the outer timestamp permalink, never a link from a quote, reply body or analytics button.
READY = r"""
url => {
    const visible = el => el && !el.closest('[hidden], [aria-hidden=true]') &&
        el.checkVisibility({opacityProperty: true, visibilityProperty: true});
    const dialog = [...document.querySelectorAll(
        '[aria-modal=true], [role=dialog], [data-testid=sheetDialog], input[autocomplete=username]'
    )].find(visible);
    if (dialog) return /log in|sign in|登录|登入/i.test(dialog.innerText) || dialog.tagName === 'INPUT' ? 10 : 12;
    if ([...document.querySelectorAll('[data-testid=error-detail], [data-testid=emptyState]')].some(visible))
        return 12;
    const articles = [...document.querySelectorAll('article[data-testid=tweet]')].filter(visible);
    if (!articles.length && /^(?:Log in to X|Sign in to X|登录 X|登入 X)/i.test(document.body.innerText.trim()))
        return 10;
    for (const article of articles) {
        if (article.parentElement.closest('article, [role=link], [data-testid=quoteTweet]')) continue;
        const stamp = [...article.querySelectorAll('a[href] time[datetime]')].find(time => {
            const a = time.closest('a');
            return visible(time) && a.closest('article') === article &&
                !a.parentElement.closest('[role=link], [data-testid=tweetText], [data-testid=quoteTweet]');
        });
        if (!stamp || stamp.closest('a').href.toLowerCase() !== url.toLowerCase()) continue;
        if (/log in to (?:see|view)|登录后(?:才)?可(?:见|查看)/i.test(article.innerText)) return 10;
        const blocked = /sensitive (?:media|content)|subscribers only|only subscribers|post is unavailable|protected (?:posts|account)|(?:posts are|post is|account is) (?:protected|private)|something went wrong|敏感内容|敏感媒体|仅限订阅者|此帖子不可用|受保护|内容不可用|出错了/i;
        if (blocked.test(article.innerText) || article.querySelector(
            '[data-testid=tombstone], [data-testid=sensitiveMediaWarning], [data-testid=icon-lock], ' +
            '[data-testid=UserProtected], [data-testid=tweetUnavailable], article'
        )) return 12;
        if (article.querySelector('[role=progressbar]') || [...article.querySelectorAll('img')]
            .some(img => visible(img) && (!img.complete || !img.naturalWidth))) return false;
        const content = '[data-testid=tweetText], [data-testid=tweetPhoto], [data-testid="card.wrapper"], ' +
            '[data-testid=cardPoll], [data-testid=twitterArticleReadView], [data-testid=twitterArticleRichTextView]';
        if ([...article.querySelectorAll(content)]
            .some(el => visible(el) && (el.innerText.trim() || el.querySelector('img')))) return article;
    }
    return false;
}
"""


async def screenshot(page, url):
    response = await page.goto(url, wait_until="domcontentloaded")
    if response is None or not response.ok or page.url != url:
        return SKIP
    element = await page.wait_for_function(READY, arg=url)
    if not element.as_element():
        return LOGIN if await element.json_value() == LOGIN else SKIP
    await element.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
    box = await element.bounding_box()
    if not box or not 240 <= box["width"] <= 900 or not 60 <= box["height"] <= 3600:
        return SKIP
    image = await element.screenshot(type="jpeg", quality=88, animations="disabled")
    after = await element.bounding_box()
    if not after or any(after[k] != box[k] for k in ("width", "height")):
        return SKIP
    if page.url != url or not await element.evaluate(
        """(el, url) => {
            const box = el.getBoundingClientRect();
            const top = Math.max(0, box.top), bottom = Math.min(innerHeight, box.bottom);
            return top < bottom && el.contains(document.elementFromPoint(
                box.left + box.width / 2, (top + bottom) / 2
            )) && (""" + READY + ")(url) === el; }", url
    ):
        return SKIP
    return image


async def render(url):
    import asyncio

    import httpx
    from playwright.async_api import Error, async_playwright

    limits = httpx.Limits(max_connections=12, max_keepalive_connections=0)
    try:
        async with (
            asyncio.timeout(14),
            httpx.AsyncHTTPTransport(trust_env=False, limits=limits) as transport,
            async_playwright() as driver,
        ):
            browser = await driver.chromium.launch(
                headless=True, chromium_sandbox=True,
                args=["--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server"],
            )
            try:
                context = await browser.new_context(
                    offline=True, service_workers="block", accept_downloads=False,
                    viewport={"width": 900, "height": 1200}, device_scale_factor=2, locale="zh-CN",
                )
                await context.route("**/*", PublicPage(url, transport).route)
                await context.route_web_socket("**/*", lambda ws: ws.close())
                return await screenshot(await context.new_page(), url)
            finally:
                await browser.close()
    except (Error, httpx.HTTPError):
        return SKIP


def main():
    message = sys.stdin.buffer.readline(128)
    url = message.removesuffix(b"\n").decode("ascii")
    if not STATUS.fullmatch(url):
        return SKIP
    if not sys.argv[1:]:
        return supervise(message, sys.orig_argv[-1])
    import asyncio

    result = asyncio.run(render(url))
    if isinstance(result, int):
        return result
    if not result.startswith(b"\xff\xd8\xff") or len(result) > 10_000_000:
        return SKIP
    sys.stdout.buffer.write(result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except TimeoutError:
        sys.exit(TIMEOUT)
    except (OSError, ImportError, ValueError, RuntimeError):
        # Never include a URL, a local path or Playwright diagnostics in a caller-visible failure.
        sys.exit(SKIP)

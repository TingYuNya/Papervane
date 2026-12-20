"""Offline smoke check on the deployment host, from the repository root.

docker build --target capture -f infra/docker/python.Dockerfile -t papervane-capture-check .
docker run --rm -i --init --network none --cap-drop ALL --security-opt no-new-privileges:true \
    --shm-size 256m -v /var/cache/relaydesk-media papervane-capture-check python - < infra/docker/check_capture.py

No service credentials or existing cache volumes are mounted.
"""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def check(cache: Path) -> None:
    if os.geteuid() == 0:
        raise SystemExit("截图检查需要非 root 用户。")
    try:
        with NamedTemporaryFile(dir=cache) as probe:
            probe.write(b"ok")
            probe.flush()
    except OSError:
        raise SystemExit("媒体缓存无法写入，请检查新缓存卷及其目录属主。") from None

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as driver:
            browser = driver.chromium.launch(chromium_sandbox=True, headless=True, timeout=15000)
            try:
                page = browser.new_page(offline=True, service_workers="block")
                page.set_content("<article>离线截图检查</article>")
                data = page.locator("article").screenshot(type="jpeg", timeout=5000)
            finally:
                browser.close()
    except Exception:
        raise SystemExit(
            "离线截图失败，请核对浏览器安装和容器的用户命名空间策略，保持 Chromium 沙箱开启。"
        ) from None
    if not data.startswith(b"\xff\xd8\xff"):
        raise SystemExit("截图输出格式异常。")
    print("非 root 缓存写入和 Chromium 沙箱离线截图通过。")


if __name__ == "__main__":
    check(Path("/var/cache/relaydesk-media/content"))

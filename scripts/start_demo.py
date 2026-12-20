"""Prepare isolated preview dependencies once, then start a loopback-only dashboard."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps" / "web"
CACHE = ROOT / ".local" / "preview"


def execute(args, *, env, cwd=ROOT):
    subprocess.run([str(value) for value in args], check=True, cwd=cwd, env=env)


def fingerprint(paths):
    digest = hashlib.sha256()
    for item in sorted(paths):
        if item.is_file():
            digest.update(str(item.relative_to(ROOT)).encode())
            digest.update(item.read_bytes())
    return digest.hexdigest()


def prepare_python(env):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    folder = CACHE / ("python-" + version)
    python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    stamp = folder / "dependencies.sha256"
    required = fingerprint([ROOT / "requirements.txt"])
    if not python.is_file():
        execute([sys.executable, "-m", "venv", folder], env=env)
    if not stamp.is_file() or stamp.read_text() != required:
        print("首次准备 Python 组件，需要联网。", flush=True)
        execute([python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                 "--quiet", "-r", "requirements.txt"], env=env)
        stamp.write_text(required)
    return python


def prepare_web(env):
    dist = CACHE / "site"
    stamp = CACHE / "site.sha256"
    files = [WEB / name for name in ("package.json", "package-lock.json", "vite.config.ts", "index.html")]
    files.extend(WEB.glob("tsconfig*.json"))
    for part in ("src", "public"):
        files.extend((WEB / part).rglob("*"))
    desired = fingerprint(files)
    if (dist / "index.html").is_file() and stamp.is_file() and stamp.read_text() == desired:
        return dist
    node = shutil.which("node")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not node or not npm:
        raise RuntimeError("首次启动需要 Node.js 22.12 或以上版本。请安装后重新打开。")
    version = subprocess.check_output([node, "-v"], env=env, text=True).strip().removeprefix("v")
    if tuple(map(int, version.split(".")[:2])) < (22, 12):
        raise RuntimeError("Node.js 版本过旧。请安装 22.12 或更新的长期支持版。")
    # Do not update the working copy's node_modules or its lockfile.
    build = CACHE / "web"
    build.mkdir(parents=True, exist_ok=True)
    web_env = {**env, "VITE_LOCAL_PREVIEW": "true", "VITE_DEMO_AUTH": "true"}
    print("正在准备本机体验页面，首次安装需要联网。", flush=True)
    for item in files:
        if not item.is_file() or item.is_symlink() or item.name.startswith(".env"):
            continue
        target = build / item.relative_to(WEB)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
    vite = build / "node_modules" / "vite" / "bin" / "vite.js"
    node_stamp = CACHE / "packages.sha256"
    dep_hash = fingerprint([WEB / "package.json", WEB / "package-lock.json"])
    if not vite.is_file() or not node_stamp.exists() or node_stamp.read_text() != dep_hash:
        execute([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"],
                env=web_env, cwd=build)
        node_stamp.write_text(dep_hash)
    execute([node, vite, "build", "--outDir", dist, "--emptyOutDir", "--logLevel", "warn"],
            env=web_env, cwd=build)
    stamp.write_text(desired)
    return dist


def main() -> int:
    parser = argparse.ArgumentParser(description="开启不会外发消息的本机体验")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    if not (0 <= args.port <= 65535):
        parser.error("端口必须在 0 到 65535 之间")
    if sys.version_info < (3, 12):
        print("请先安装 Python 3.12，再打开体验入口。")
        return 1
    if not (ROOT / "requirements.txt").is_file():
        print("请将完整项目解压后再试。")
        return 1
    os.umask(0o077)
    if CACHE.parent.is_symlink() or CACHE.is_symlink():
        raise RuntimeError("体验缓存不能使用符号链接。")
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    keys = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP", "SystemRoot",
            "USERPROFILE", "LOCALAPPDATA", "APPDATA", "COMSPEC", "PATHEXT", "WINDIR", "DISPLAY",
            "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(PYTHONUTF8="1", PYTHONNOUSERSITE="1")
    python = prepare_python(env)
    dist = prepare_web(env)
    if args.prepare_only:
        print("本机体验组件已就绪。")
        return 0
    env.update(PYTHONPATH=str(ROOT), PAPERVANE_PREVIEW_CHILD="1")
    with tempfile.TemporaryDirectory(prefix="session-", dir=CACHE) as session:
        command = [python, "-m", "scripts.demo_runtime", "--dist", dist, "--port", str(args.port)]
        if args.no_browser:
            command.append("--no-browser")
        return subprocess.call(command, cwd=session, env=env)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n本机体验已结束。")
    except RuntimeError as error:
        sys.exit(str(error))
    except (OSError, subprocess.CalledProcessError):
        sys.exit("本机体验未能启动。请检查网络、磁盘空间和 Python、Node.js 安装后重试。")

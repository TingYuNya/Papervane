"""One disposable renderer per capture. Only a deadline, a URL and a JPEG cross the pipes."""
from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

MAX_IMAGE = 10_000_000
_LOGIN = 10
_TIMEOUT = 11
_FAILED = 12
_COMMAND = (sys.executable, "-B", "-m", "apps.worker.capture_process")


def environment() -> dict[str, str]:
    keys = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "PLAYWRIGHT_BROWSERS_PATH")
    return {key: os.environ[key] for key in keys if key in os.environ}


def _children(pid: int) -> set[int]:
    if sys.platform == "darwin":
        # libproc returns a count of PIDs, not bytes. Retry a full buffer.
        list_children = ctypes.CDLL("/usr/lib/libproc.dylib").proc_listchildpids
        capacity = 32
        while True:
            children = (ctypes.c_int * capacity)()
            count = list_children(pid, children, ctypes.sizeof(children))
            if count < capacity:
                return set(children[:max(count, 0)])
            capacity *= 2
    if sys.platform == "linux":
        children = set()
        for task in Path(f"/proc/{pid}/task").iterdir():
            with suppress(FileNotFoundError):  # A thread exited.
                children.update(map(int, (task / "children").read_text().split()))
        return children
    raise OSError("unsupported capture supervisor")


def _stop_tree(pid: int) -> None:
    # Playwright launches Chromium in another session. Freeze each parent before
    # inspecting its children so a driver cannot spawn a replacement during cleanup.
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGSTOP)
        try:
            for child in _children(pid):
                _stop_tree(child)
        finally:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)


class _WindowsJob:
    """Attach before sending any input. Descendants inherit membership."""
    def __init__(self, proc: subprocess.Popen):
        from ctypes import wintypes

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError()
        if not self.kernel.AssignProcessToJobObject(self.handle, int(proc._handle)):
            error = ctypes.WinError()
            self.kernel.CloseHandle(self.handle)
            raise error

    def close(self):
        try:
            if not self.kernel.TerminateJobObject(self.handle, 1):
                raise ctypes.WinError()
        finally:
            self.kernel.CloseHandle(self.handle)


def render(url: str, end: float) -> bytes:
    from apps.worker.post_capture import CaptureUnavailable

    # Reserve time to kill and reap the renderer before the caller's deadline.
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError()
    hard_stop = end - min(.5, left * .1)
    soft_stop = hard_stop - min(1.0, left * .1)
    if os.name != "nt":
        _children(os.getpid())  # Fail closed if child inspection is unavailable.
    with tempfile.TemporaryDirectory(prefix="capture-", ignore_cleanup_errors=True) as temp:
        env = dict(environment(), TMPDIR=temp, TEMP=temp, TMP=temp)
        proc = subprocess.Popen(
            _COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd=Path(__file__).resolve().parents[2], start_new_session=os.name != "nt",
        )
        job = None
        try:
            if os.name == "nt":
                job = _WindowsJob(proc)
            message = f"{soft_stop} {url}".encode("ascii")
            data, _ = proc.communicate(message, timeout=max(0, hard_stop - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise TimeoutError() from None
        finally:
            try:
                if job is not None:
                    job.close()
                elif proc.returncode is None and os.name != "nt":
                    _stop_tree(proc.pid)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    proc.wait()
                proc.stdin.close()
                proc.stdout.close()
    if proc.returncode == _TIMEOUT:
        raise TimeoutError()
    if proc.returncode == _LOGIN:
        raise CaptureUnavailable("capture_login_required")
    if proc.returncode or len(data) > MAX_IMAGE:
        raise CaptureUnavailable()
    return data


def _main() -> int:
    from apps.worker.post_capture import _STATUS, CaptureUnavailable, _capture

    try:
        limit, url = sys.stdin.buffer.read(256).decode("ascii").split(" ", 1)
        match = _STATUS.fullmatch(url)
        if not match:
            return _FAILED
        left = float(limit) - time.monotonic()
        if left <= 0:
            return _TIMEOUT
        data = asyncio.run(_capture(url, match[1], left))
        if not data.startswith(b"\xff\xd8\xff") or len(data) > MAX_IMAGE:
            return _FAILED
        sys.stdout.buffer.write(data)
        return 0
    except TimeoutError:
        return _TIMEOUT
    except CaptureUnavailable as exc:
        return {"capture_timeout": _TIMEOUT, "capture_login_required": _LOGIN}.get(exc.code, _FAILED)
    except (ImportError, OSError, RuntimeError, ValueError):
        # No URLs, Playwright errors or tracebacks cross the process boundary.
        return _FAILED


if __name__ == "__main__":
    sys.exit(_main())

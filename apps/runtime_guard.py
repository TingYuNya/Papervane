"""Runtime limits for public reads and deliveries. Never log a post or URL here."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from queue import Empty, Queue
from typing import TypeVar

_T = TypeVar("_T")
_until: ContextVar[float | None] = ContextVar("operation_deadline", default=None)
_slots = threading.BoundedSemaphore(12)
_tag_key = os.urandom(32)
_label = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")


class OperationTimeout(TimeoutError):
    """An operation missed its wall clock budget or the read pool is full."""


class ReaderBusy(OperationTimeout):
    """No work started. A later poll can safely try the same item."""


def _tag(value: object) -> str:
    if type(value) not in (str, int):
        return "-"
    try:
        identifier = str(value)[:256].encode("utf-8", "replace")
    except ValueError:
        return "-"
    return hashlib.blake2s(identifier, key=_tag_key, digest_size=8).hexdigest()


def log_skip(
    logger: logging.Logger,
    stage: str,
    reason: str,
    *,
    source_id: object = None,
    post_id: object = None,
    task_id: object = None,
) -> None:
    """Use fixed code labels and correlation tags that rotate on restart."""
    logger.warning(
        "event=skip stage=%s reason=%s source=%s post=%s task=%s",
        stage if isinstance(stage, str) and _label.fullmatch(stage) else "unknown",
        reason if isinstance(reason, str) and _label.fullmatch(reason) else "other",
        _tag(source_id),
        _tag(post_id),
        _tag(task_id),
    )


def check_deadline() -> None:
    limit = _until.get()
    if limit is not None and time.monotonic() >= limit:
        raise OperationTimeout("operation deadline exceeded")


def remaining_timeout(seconds: float) -> float:
    """Cap a socket or wait timeout at the parent's absolute deadline."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise OperationTimeout("invalid operation budget")
    limit = _until.get()
    if limit is None:
        return seconds
    left = limit - time.monotonic()
    if left <= 0:
        raise OperationTimeout("operation deadline exceeded")
    return min(left, seconds)


def _expire(_signum: int, _frame: object) -> None:
    raise OperationTimeout("operation deadline exceeded")


def _supports_alarm() -> bool:
    return hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()


@contextmanager
def suspend_interrupt() -> Iterator[None]:
    """Let a short receipt transaction finish even if the delivery timer expires."""
    owns_alarm = _supports_alarm() and signal.getsignal(signal.SIGALRM) is _expire
    previous = signal.setitimer(signal.ITIMER_REAL, 0) if owns_alarm else (0.0, 0.0)
    try:
        yield
    finally:
        if previous[0]:
            remaining = (_until.get() or 0) - time.monotonic()
            if remaining > 0:
                signal.setitimer(signal.ITIMER_REAL, remaining)
    check_deadline()


@contextmanager
def deadline(seconds: float) -> Iterator[None]:
    """Interrupt a stalled POSIX worker. Elsewhere use bounded I/O and checkpoints.

    Only install a timer in a dedicated, otherwise idle main thread. Never
    replace another component's alarm. Nested scopes inherit the shortest limit.
    """
    duration = remaining_timeout(seconds)
    end = time.monotonic() + duration
    parent = _until.get()
    token = _until.set(min(parent, end) if parent is not None else end)
    installed = nested = False
    try:
        if _supports_alarm():
            handler = signal.getsignal(signal.SIGALRM)
            timer = signal.getitimer(signal.ITIMER_REAL)
            if handler == signal.SIG_DFL and timer == (0.0, 0.0):
                signal.signal(signal.SIGALRM, _expire)
                installed = True
                signal.setitimer(signal.ITIMER_REAL, remaining_timeout(duration))
            elif handler is _expire and timer[0] > 0 and parent is not None and end < parent:
                # A receipt transaction may have explicitly suspended this timer.
                nested = True
                signal.setitimer(signal.ITIMER_REAL, remaining_timeout(duration))
        yield
        check_deadline()
    finally:
        if installed or nested:
            signal.setitimer(signal.ITIMER_REAL, 0)
        if installed:
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
        _until.reset(token)
        if nested and parent is not None:
            signal.setitimer(signal.ITIMER_REAL, max(0.0, parent - time.monotonic()))


def run_bounded(func: Callable[[], _T], timeout_seconds: float, *,
                pool: threading.BoundedSemaphore | None = None) -> _T:
    """Wait for one read only. Never wrap a DB transaction or Telegram send.

    A stalled DNS lookup cannot be cancelled portably. A timed out reader
    retains its slot until it really exits and its eventual result is discarded.
    No unbounded backlog or blocked process shutdown is possible.
    """
    end = time.monotonic() + remaining_timeout(timeout_seconds)
    # Timed-out readers can outlive the caller and its pool configuration.
    slots = _slots if pool is None else pool
    if not slots.acquire(blocking=False):
        raise ReaderBusy("read capacity exhausted")
    result: Queue[tuple[bool, object]] = Queue(maxsize=1)
    context = copy_context()

    def invoke() -> None:
        token = _until.set(end)
        try:
            check_deadline()
            value = func()
            check_deadline()
        except BaseException as exc:
            result.put_nowait((False, exc))
        else:
            result.put_nowait((True, value))
        finally:
            _until.reset(token)
            slots.release()

    try:
        threading.Thread(target=context.run, args=(invoke,), daemon=True, name="public-read").start()
    except BaseException:
        slots.release()
        raise
    try:
        ok, output = result.get(timeout=max(0.0, end - time.monotonic()))
    except Empty:
        raise OperationTimeout("read deadline exceeded") from None
    if not ok:
        if not isinstance(output, BaseException):
            raise RuntimeError("invalid reader response")
        raise output
    return output  # type: ignore[return-value]

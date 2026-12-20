import logging
import signal
import threading
import time

import pytest

from apps import runtime_guard as guard


def test_skip_log_contains_correlatable_non_reversible_tags(caplog):
    logger = logging.getLogger("test.guard")
    args = dict(source_id="sensitive-source", post_id=135791357913579, task_id="sensitive-task")
    guard.log_skip(logger, "collector.poll", "invalid_post", **args)
    guard.log_skip(logger, "collector.poll", "invalid_post", **args)
    assert caplog.messages[0] == caplog.messages[1]
    assert "stage=collector.poll reason=invalid_post" in caplog.text
    assert "sensitive" not in caplog.text and str(args["post_id"]) not in caplog.text
    guard.log_skip(logger, "bot\nfake=ok", "https://example.test/?q=private", post_id={"body": "raw"})
    assert "private" not in caplog.text and "raw" not in caplog.text and "fake" not in caplog.text


def test_bounded_reader_skips_slow_source_and_next_one_succeeds():
    release = threading.Event()
    try:
        with pytest.raises(guard.OperationTimeout):
            guard.run_bounded(lambda: release.wait(10), 0.03)
        assert guard.run_bounded(lambda: "next", 5) == "next"
    finally:
        release.set()


def test_read_pool_full_fails_closed(monkeypatch):
    monkeypatch.setattr(guard, "_slots", threading.BoundedSemaphore(0))
    with pytest.raises(guard.OperationTimeout, match="capacity"):
        guard.run_bounded(lambda: pytest.fail("excess read started"), 1)


def test_inflight_reader_returns_only_its_original_slot(monkeypatch):
    original = threading.BoundedSemaphore(1)
    replacement = threading.BoundedSemaphore(1)
    assert replacement.acquire(blocking=False)
    monkeypatch.setattr(guard, "_slots", original)

    def swap_while_reading():
        monkeypatch.setattr(guard, "_slots", replacement)
        return threading.current_thread()

    reader = guard.run_bounded(swap_while_reading, 5)
    reader.join(timeout=5)
    assert not reader.is_alive()
    assert original.acquire(blocking=False)
    assert not replacement.acquire(blocking=False)


def test_bounded_read_propagates_regular_errors_and_releases_slot():
    def read():
        raise LookupError("no such post")

    with pytest.raises(LookupError):
        guard.run_bounded(read, 5)
    assert guard.run_bounded(lambda: None, 5) is None


@pytest.mark.parametrize("budget", [0, -1, float("inf"), float("nan")])
def test_invalid_budget_does_not_execute(budget):
    with pytest.raises(guard.OperationTimeout):
        guard.run_bounded(lambda: pytest.fail("unbounded call"), budget)


def test_nested_deadline_and_thread_see_the_tighter_limit():
    with guard.deadline(30):
        with guard.deadline(10):
            assert 0 < guard.run_bounded(lambda: guard.remaining_timeout(500), 20) <= 10
        assert 10 < guard.remaining_timeout(60) <= 30
    assert guard.remaining_timeout(42) == 42


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX only")
def test_worker_deadline_interrupts_and_restores_alarm():
    before = signal.getsignal(signal.SIGALRM)
    if before != signal.SIG_DFL or signal.getitimer(signal.ITIMER_REAL) != (0, 0):
        pytest.skip("an external profiler has its own alarm")
    after_blocked_call = []
    with pytest.raises(guard.OperationTimeout):
        with guard.deadline(0.05):
            time.sleep(5)
            after_blocked_call.append(True)
    assert not after_blocked_call
    assert signal.getsignal(signal.SIGALRM) == before
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)
    guard.check_deadline()


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX only")
def test_inner_budget_interrupts_blocked_read_and_preserves_parent_alarm():
    if signal.getsignal(signal.SIGALRM) != signal.SIG_DFL or signal.getitimer(signal.ITIMER_REAL) != (0, 0):
        pytest.skip("an external profiler has its own alarm")
    with guard.deadline(15):
        with pytest.raises(guard.OperationTimeout):
            with guard.deadline(0.05):
                time.sleep(5)
                pytest.fail("shorter budget did not interrupt the blocked call")
        assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 15
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_receipt_transaction_finishes_before_timeout_is_raised():
    actions = []
    with pytest.raises(guard.OperationTimeout):
        with guard.deadline(0.2):
            with guard.suspend_interrupt():
                time.sleep(0.25)
                actions.append("committed")
            actions.append("another request")
    assert actions == ["committed"]


def test_other_threads_inherit_cooperative_budget_without_replacing_signal():
    with guard.deadline(30):
        def read():
            with guard.deadline(0.01):
                time.sleep(0.02)
                guard.check_deadline()
        with pytest.raises(guard.OperationTimeout):
            guard.run_bounded(read, 5)
        guard.check_deadline()

"""The contract of ``close_store_on_worker`` and the wait in ``await_store_write`` (#1695).

A teardown closes the feedback store after the writes queued before it, off
the event loop, and waits for that for a bounded time. Each test here pins one
clause of that:

- ``close`` runs once, never twice;
- a failure nobody waits for any more is logged once, as its summary, by this
  module, and never reaches the event loop's exception handler;
- a cancelled caller still gets its close done, in its turn;
- an overlapping teardown neither strands the close nor retires an executor
  that a later write created;
- the close never runs on the event loop; once its slot on the worker is
  reached, it runs after the jobs queued before it and before those queued
  after it.

Synchronization waits on signals the code under test produces, with a
watchdog that fails the test. A short sleep appears only where a test gives a
wrong implementation the chance to do something it must not.
"""

from __future__ import annotations

import asyncio
import gc
import io
import logging
import os
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from memtomem_stm.surfacing import store_io
from memtomem_stm.surfacing.store_io import (
    await_store_write,
    close_store_on_worker,
    shutdown_worker,
    submit_store_write,
    worker_started,
)

CANARY = "SECRET-canary-1695"
LOGGER = "memtomem_stm.surfacing.store_io"
CLOSE_THREAD = f"{store_io._EXECUTOR_THREAD_PREFIX}-close"
FAILED = "Feedback store close failed: RuntimeError"
WATCHDOG = 10.0
"""Upper bound on any wait in these tests; reaching it fails the test."""


@pytest.fixture(autouse=True)
def _fresh_worker() -> Iterator[None]:
    shutdown_worker()
    yield
    shutdown_worker()


@pytest.fixture
def close_threads(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """Every close thread started during the test, captured at start."""
    started: list[threading.Thread] = []
    original = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if self.name == CLOSE_THREAD:
            started.append(self)
        original(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    return started


@pytest.fixture
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every call ``ThreadPoolExecutor.submit`` accepted, recorded once it returned.

    The admission signal the old close (``run_in_executor``) and the new one
    share: both go through ``submit``.
    """
    accepted: list[Any] = []
    original = ThreadPoolExecutor.submit

    def submit(self: ThreadPoolExecutor, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        future = original(self, fn, *args, **kwargs)
        accepted.append(fn)
        return future

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submit)
    return accepted


class _Close:
    """A close that records each run, optionally blocking and then raising."""

    def __init__(
        self,
        *,
        release: threading.Event | None = None,
        raise_first: BaseException | None = None,
        before: Callable[[], None] | None = None,
        order: list[str] | None = None,
    ) -> None:
        self.release = release
        self.raise_first = raise_first
        self.before = before
        self.order = order
        self.threads: list[threading.Thread] = []
        self.entered = threading.Event()
        self.finished = threading.Event()
        self._lock = threading.Lock()

    @property
    def runs(self) -> int:
        with self._lock:
            return len(self.threads)

    def __call__(self) -> None:
        with self._lock:
            self.threads.append(threading.current_thread())
            first = len(self.threads) == 1
        self.entered.set()
        try:
            if self.before is not None:
                self.before()
            if self.release is not None:
                assert self.release.wait(timeout=WATCHDOG)
            if self.order is not None:
                self.order.append("close")
            if first and self.raise_first is not None:
                raise self.raise_first
        finally:
            self.finished.set()


class _Interrupt(BaseException):
    """An interruption that is not ``KeyboardInterrupt``: asyncio re-raises that
    one out of the loop from any task, which would abort the test run on the
    code before #1695 instead of failing the test."""


def _start_worker() -> None:
    """Run one write so a worker exists."""
    submit_store_write(lambda: None).result(timeout=WATCHDOG)
    assert worker_started()


def _block_worker() -> threading.Event:
    """Occupy the worker with a write that runs until the returned event is set."""
    entered = threading.Event()
    release = threading.Event()

    def blocked() -> None:
        entered.set()
        release.wait(timeout=WATCHDOG)

    submit_store_write(blocked)
    assert entered.wait(timeout=WATCHDOG)
    return release


async def _until(predicate: Callable[[], bool], what: str) -> None:
    deadline = asyncio.get_running_loop().time() + WATCHDOG
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.005)


async def _until_submitted(submitted: list[Any], count: int) -> None:
    await _until(lambda: len(submitted) >= count, f"{count} submission(s)")


class _DeadlineAfterStart:
    """``store_io``'s view of ``asyncio``, whose waits start their deadline
    only once *started* is set.

    Pins the "still running at the deadline" path whatever the scheduler does.
    Both ``wait`` (this version) and ``wait_for`` (the one before #1695) are
    gated, so the unchanged code takes that path too.
    """

    def __init__(self, started: threading.Event, timeout: float) -> None:
        self._started = started
        self._timeout = timeout

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def wait(self, fs: Any, *, timeout: float | None = None) -> Any:
        await _until(self._started.is_set, "the close to start")
        return await asyncio.wait(fs, timeout=self._timeout)

    async def wait_for(self, fut: Any, timeout: float | None = None) -> Any:
        await _until(self._started.is_set, "the close to start")
        return await asyncio.wait_for(fut, timeout=self._timeout)


def _join(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(timeout=WATCHDOG)
        assert not thread.is_alive()


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]


def _leaks(caplog: pytest.LogCaptureFixture) -> bool:
    return any(
        CANARY in r.getMessage() or r.exc_info is not None
        for r in caplog.records
        if r.name == LOGGER
    )


def _record_loop_handler() -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: calls.append(ctx))
    return calls


async def _settle() -> None:
    """Let pending loop callbacks run and unreachable futures be collected."""
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)


# ── one run of close ──────────────────────────────────────────────────────


async def test_a_close_still_running_at_the_deadline_is_not_run_again(
    close_threads: list[threading.Thread], monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_worker()
    release = threading.Event()
    close = _Close(release=release)
    monkeypatch.setattr(store_io, "asyncio", _DeadlineAfterStart(close.entered, 0.05))
    try:
        await close_store_on_worker(close, timeout=WATCHDOG)
    finally:
        release.set()
    assert close.finished.wait(timeout=WATCHDOG)
    _join(close_threads)

    assert close.runs == 1


async def test_a_close_that_raises_timeout_error_is_reported_not_rerun(
    close_threads: list[threading.Thread],
) -> None:
    # Its own TimeoutError is a failure of the close, not the wait running out.
    _start_worker()
    close = _Close(raise_first=TimeoutError(CANARY))

    with pytest.raises(TimeoutError):
        await close_store_on_worker(close, timeout=WATCHDOG)
    _join(close_threads)

    assert close.runs == 1


# ── failures nobody waits for ────────────────────────────────────────────


async def test_a_late_close_failure_is_logged_once_in_helper_owned_logs(
    caplog: pytest.LogCaptureFixture,
    close_threads: list[threading.Thread],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler_calls = _record_loop_handler()
    _start_worker()
    release = threading.Event()
    close = _Close(release=release, raise_first=RuntimeError(CANARY))
    monkeypatch.setattr(store_io, "asyncio", _DeadlineAfterStart(close.entered, 0.05))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        try:
            await close_store_on_worker(close, timeout=WATCHDOG)
        finally:
            release.set()
        assert close.finished.wait(timeout=WATCHDOG)
        _join(close_threads)
        await _until(lambda: _warnings(caplog), "the late failure's warning")
        await _settle()

    assert [r.getMessage() for r in _warnings(caplog)] == [FAILED]
    assert not _leaks(caplog)
    assert handler_calls == []
    assert close.runs == 1


@pytest.mark.skipif(sys.version_info < (3, 14), reason="the shield report is new in 3.14")
async def test_an_abandoned_write_failure_does_not_reach_the_loop_handler() -> None:
    handler_calls = _record_loop_handler()
    release = threading.Event()
    failed = asyncio.Event()

    def write() -> None:
        release.wait(timeout=WATCHDOG)
        raise RuntimeError(CANARY)

    try:
        with pytest.raises(TimeoutError):
            await await_store_write(write, timeout=0.2, on_abandoned_failure=failed.set)
    finally:
        release.set()
    await asyncio.wait_for(failed.wait(), timeout=WATCHDOG)
    await _settle()

    assert handler_calls == []


# ── a cancelled caller ───────────────────────────────────────────────────


async def test_a_caller_cancelled_while_the_close_is_queued_gets_it_done_in_turn(
    caplog: pytest.LogCaptureFixture,
    close_threads: list[threading.Thread],
    submitted: list[Any],
) -> None:
    # Cancellation ends the wait and nothing else: the close keeps its place
    # behind the write in flight, and its failure is logged rather than left
    # for nobody to retrieve.
    handler_calls = _record_loop_handler()
    _start_worker()
    blocker = _block_worker()
    close = _Close(raise_first=RuntimeError(CANARY))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        try:
            executor = store_io._executor
            before = len(submitted)
            task = asyncio.create_task(close_store_on_worker(close, timeout=WATCHDOG))
            await _until_submitted(submitted, before + 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert store_io._executor is executor, "cancellation retired nothing"
            assert not close.entered.is_set(), "still behind the write in flight"
        finally:
            blocker.set()
        assert close.finished.wait(timeout=WATCHDOG)
        _join(close_threads)
        await _until(lambda: _warnings(caplog), "the failure's warning")
        await _settle()

    assert [r.getMessage() for r in _warnings(caplog)] == [FAILED]
    assert not _leaks(caplog)
    assert handler_calls == []
    assert close.runs == 1


async def test_a_caller_cancelled_while_the_close_runs_gets_its_failure_logged(
    caplog: pytest.LogCaptureFixture, close_threads: list[threading.Thread]
) -> None:
    handler_calls = _record_loop_handler()
    _start_worker()
    release = threading.Event()
    close = _Close(release=release, raise_first=RuntimeError(CANARY))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        try:
            task = asyncio.create_task(close_store_on_worker(close, timeout=WATCHDOG))
            await _until(close.entered.is_set, "the close to start")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert close.finished.wait(timeout=WATCHDOG)
        _join(close_threads)
        await _until(lambda: _warnings(caplog), "the failure's warning")
        await _settle()

    assert [r.getMessage() for r in _warnings(caplog)] == [FAILED]
    assert not _leaks(caplog)
    assert handler_calls == []
    assert close.runs == 1


def _wait_for_warning(caplog: pytest.LogCaptureFixture) -> None:
    pause = threading.Event()
    for _ in range(int(WATCHDOG / 0.01)):
        if _warnings(caplog):
            return
        pause.wait(0.01)


def test_a_failure_landing_after_asyncio_run_closed_its_loop_is_still_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # asyncio.run() cancels the waiting teardown and closes its loop without
    # joining the worker; the close's failure lands after that.
    release = threading.Event()
    close = _Close(release=release, raise_first=RuntimeError(CANARY))

    async def teardown() -> None:
        _start_worker()
        asyncio.get_running_loop().create_task(close_store_on_worker(close, timeout=WATCHDOG))
        await _until(close.entered.is_set, "the close to start")

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        try:
            asyncio.run(teardown())
        finally:
            release.set()
        assert close.finished.wait(timeout=WATCHDOG)
        _wait_for_warning(caplog)

    assert [r.getMessage() for r in _warnings(caplog)] == [FAILED]
    assert not _leaks(caplog)


def test_a_close_dropped_after_its_loop_closed_uncancelled_still_runs_and_reports(
    caplog: pytest.LogCaptureFixture, close_threads: list[threading.Thread], submitted: list[Any]
) -> None:
    # A host that closes its loop without cancelling the teardown never lets it
    # run again. Another teardown then drops the queued close: it still runs,
    # and with no loop to report to, its failure is logged by its thread.
    close = _Close(raise_first=RuntimeError(CANARY))
    loop = asyncio.new_event_loop()
    blocker: threading.Event | None = None
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        try:

            async def start_teardown() -> None:
                nonlocal blocker
                _start_worker()
                blocker = _block_worker()
                before = len(submitted)
                loop.create_task(close_store_on_worker(close, timeout=WATCHDOG))
                await _until_submitted(submitted, before + 1)

            loop.run_until_complete(start_teardown())
        finally:
            loop.close()
        try:
            shutdown_worker()  # the other teardown
            assert close.finished.wait(timeout=WATCHDOG), "the close ran"
        finally:
            if blocker is not None:
                blocker.set()
        _join(close_threads)
        _wait_for_warning(caplog)

    assert close.runs == 1
    assert close.threads[0].name == CLOSE_THREAD
    assert [r.getMessage() for r in _warnings(caplog)] == [FAILED]
    assert not _leaks(caplog)


# ── overlapping teardowns ────────────────────────────────────────────────


async def test_a_close_dropped_by_another_teardown_is_still_done(
    close_threads: list[threading.Thread], submitted: list[Any]
) -> None:
    _start_worker()
    blocker = _block_worker()
    close = _Close()
    try:
        before = len(submitted)
        task = asyncio.create_task(close_store_on_worker(close, timeout=WATCHDOG))
        await _until_submitted(submitted, before + 1)
        shutdown_worker()  # the other teardown
        await task
        assert close.finished.wait(timeout=WATCHDOG / 2), "done while the job still runs"
    finally:
        blocker.set()
    _join(close_threads)

    assert close.runs == 1


async def test_a_teardown_does_not_retire_an_executor_a_later_write_created() -> None:
    _start_worker()
    release_close = threading.Event()
    close = _Close(release=release_close)
    task = asyncio.create_task(close_store_on_worker(close, timeout=WATCHDOG))
    replacement_blocker: threading.Event | None = None
    try:
        await _until(close.entered.is_set, "the close to start")
        shutdown_worker()  # another teardown retires the first executor
        replacement_blocker = _block_worker()  # a later write creates a replacement
        replacement = store_io._executor
        queued = submit_store_write(lambda: None)
        release_close.set()
        await task

        assert store_io._executor is replacement
        assert not queued.cancelled()
        replacement_blocker.set()
        queued.result(timeout=WATCHDOG)
    finally:
        release_close.set()
        if replacement_blocker is not None:
            replacement_blocker.set()


# ── where and when the close runs ────────────────────────────────────────


async def test_the_close_never_runs_on_the_event_loop(
    close_threads: list[threading.Thread],
) -> None:
    # A retired executor can still be running a write that holds the store's
    # in-process lock; with no executor installed, the close must still go off
    # the loop. The teardown has to return while that lock is still held. The
    # watchdog timer only exists so the unchanged code, which closed inline,
    # fails this test instead of hanging it.
    store_lock = threading.Lock()
    holding = threading.Event()
    release_write = threading.Event()

    def write() -> None:
        with store_lock:
            holding.set()
            release_write.wait(timeout=WATCHDOG)

    submit_store_write(write)
    assert holding.wait(timeout=WATCHDOG)
    shutdown_worker()  # another teardown; the write keeps running
    watchdog = threading.Timer(WATCHDOG / 2, release_write.set)
    watchdog.start()

    def take_lock() -> None:
        with store_lock:
            pass

    close = _Close(before=take_lock)
    try:
        await close_store_on_worker(close, timeout=0.2)
        returned_while_held = not release_write.is_set()
    finally:
        release_write.set()
        watchdog.cancel()
    assert close.finished.wait(timeout=WATCHDOG)
    _join(close_threads)

    assert returned_while_held, "the teardown waited for the store lock"
    assert close.threads[0] is not threading.main_thread()
    assert close.runs == 1


async def test_a_job_queued_before_the_teardown_is_not_split_by_the_close(
    close_threads: list[threading.Thread], submitted: list[Any]
) -> None:
    # A delivery write is two statements in one job. The close must come after
    # both, and a write queued after the teardown must not run before it.
    order: list[str] = []
    between = threading.Event()
    finish_job = threading.Event()

    def two_statement_job() -> None:
        order.append("first")
        between.set()
        finish_job.wait(timeout=WATCHDOG)
        order.append("second")

    _start_worker()
    submit_store_write(two_statement_job)
    assert between.wait(timeout=WATCHDOG)
    hold_close = threading.Event()
    close = _Close(order=order, release=hold_close)
    before = len(submitted)
    task = asyncio.create_task(close_store_on_worker(close, timeout=WATCHDOG))
    try:
        await _until_submitted(submitted, before + 1)
        later = submit_store_write(lambda: order.append("later"))
        # Give a close that does not wait for the job every chance to cut in.
        await asyncio.sleep(0.1)
        assert not close.entered.is_set(), "the close waited for the job"
        finish_job.set()
        await _until(close.entered.is_set, "the close to start")
        # And a later write every chance to slip in while the close is held.
        await asyncio.sleep(0.1)
        assert "later" not in order, "a later write ran while the close was open"
    finally:
        finish_job.set()
        hold_close.set()
    await task
    try:
        later.result(timeout=WATCHDOG)
    except CancelledError:
        pass
    _join(close_threads)

    assert order[:3] == ["first", "second", "close"]
    assert later.cancelled() or order == ["first", "second", "close", "later"]


class _InterruptedWait:
    """``store_io``'s view of ``asyncio``, whose ``wait`` is interrupted once
    the close has started."""

    def __init__(self, started: threading.Event) -> None:
        self._started = started

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def wait(self, fs: Any, *, timeout: float | None = None) -> Any:
        await _until(self._started.is_set, "the close to start")
        raise _Interrupt


async def test_a_wait_interrupted_by_something_other_than_cancellation_still_reports(
    caplog: pytest.LogCaptureFixture,
    close_threads: list[threading.Thread],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _start_worker()
    release = threading.Event()
    close = _Close(release=release, raise_first=RuntimeError(CANARY))
    with monkeypatch.context() as patch, caplog.at_level(logging.DEBUG, logger=LOGGER):
        patch.setattr(store_io, "asyncio", _InterruptedWait(close.entered))
        try:
            with pytest.raises(_Interrupt):
                await close_store_on_worker(close, timeout=WATCHDOG)
        finally:
            release.set()
        assert close.finished.wait(timeout=WATCHDOG)
        _join(close_threads)
        await _until(lambda: _warnings(caplog), "the failure's warning")

    assert [r.getMessage() for r in _warnings(caplog)] == [FAILED]
    assert not _leaks(caplog)


async def test_an_interrupted_submit_still_lets_the_close_run(
    monkeypatch: pytest.MonkeyPatch, close_threads: list[threading.Thread]
) -> None:
    _start_worker()
    executor = store_io._executor
    assert executor is not None

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise _Interrupt

    monkeypatch.setattr(executor, "submit", interrupted)
    close = _Close()

    with pytest.raises(_Interrupt):
        await close_store_on_worker(close, timeout=WATCHDOG)
    _join(close_threads)

    assert close.runs == 1


# ── edges ────────────────────────────────────────────────────────────────


async def test_a_close_that_cannot_be_queued_still_runs(
    monkeypatch: pytest.MonkeyPatch, close_threads: list[threading.Thread]
) -> None:
    _start_worker()
    executor = store_io._executor
    assert executor is not None

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(executor, "submit", refuse)
    close = _Close()

    await close_store_on_worker(close, timeout=WATCHDOG)
    _join(close_threads)

    assert close.runs == 1
    assert close.threads[0].name == CLOSE_THREAD
    assert not worker_started()


async def test_a_close_thread_that_cannot_start_is_raised_and_retires_the_worker(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if self.name == CLOSE_THREAD:
            raise RuntimeError("can't start new thread")
        original(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    _start_worker()
    close = _Close()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        with pytest.raises(RuntimeError):
            await close_store_on_worker(close, timeout=WATCHDOG)

    assert close.runs == 0
    assert not worker_started()
    assert _warnings(caplog) == []


async def test_a_close_thread_interrupted_after_launch_still_runs_the_close(
    monkeypatch: pytest.MonkeyPatch, close_threads: list[threading.Thread]
) -> None:
    original = threading.Thread.start

    def start(self: threading.Thread) -> None:
        original(self)
        if self.name == CLOSE_THREAD:
            raise _Interrupt

    monkeypatch.setattr(threading.Thread, "start", start)
    _start_worker()
    close = _Close()

    with pytest.raises(_Interrupt):
        await close_store_on_worker(close, timeout=WATCHDOG)
    assert close.finished.wait(timeout=WATCHDOG)
    _join(close_threads)

    assert close.runs == 1
    assert not worker_started()


async def test_a_close_that_fails_in_time_leaves_queued_writes_alone(
    submitted: list[Any],
) -> None:
    # As before #1695: only a close that succeeded retires the worker. A write
    # queued behind a failing close — possibly for another store — still runs.
    _start_worker()
    blocker = _block_worker()
    close = _Close(raise_first=RuntimeError(CANARY))
    try:
        before = len(submitted)
        task = asyncio.create_task(close_store_on_worker(close, timeout=WATCHDOG))
        await _until_submitted(submitted, before + 1)
        later = submit_store_write(lambda: "other store")
    finally:
        blocker.set()
    with pytest.raises(RuntimeError):
        await task

    assert later.result(timeout=WATCHDOG) == "other store"
    assert worker_started()


def _mixed_group() -> BaseException:
    # asyncio's CancelledError, spelled out: this module imports the
    # concurrent.futures one, an Exception, with which the constructor would
    # build an ExceptionGroup instead.
    return BaseExceptionGroup("close", [asyncio.CancelledError(), RuntimeError(CANARY)])


class _PosesAsException(BaseException):
    """Not an Exception, though ``isinstance`` says it is: it reports another
    class through ``__class__``. ``except Exception`` goes by the real type."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return RuntimeError


@pytest.mark.parametrize(
    "make_exc",
    [
        _mixed_group,
        lambda: asyncio.CancelledError(CANARY),
        lambda: _PosesAsException(CANARY),
    ],
    ids=["group-with-cancellation", "cancellation", "poses-as-exception"],
)
async def test_a_close_that_fails_in_time_with_a_base_exception_is_logged_not_raised(
    make_exc: Callable[[], BaseException],
    caplog: pytest.LogCaptureFixture,
    close_threads: list[threading.Thread],
) -> None:
    # #1713: the close ran on its own thread, so neither a group holding a
    # cancellation nor a bare one is this caller's. Raising it would pass the
    # teardown callers' ``except Exception``; it is logged here instead.
    exc = make_exc()
    assert not issubclass(type(exc), Exception)
    _start_worker()
    close = _Close(raise_first=exc)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await close_store_on_worker(close, timeout=WATCHDOG)
    _join(close_threads)

    assert close.runs == 1
    # In time: only a close that succeeded, or the deadline, retires the worker.
    assert worker_started()
    assert [r.getMessage() for r in _warnings(caplog)] == [
        f"Feedback store close failed: {store_io._summary(exc)}"
    ]
    assert not _leaks(caplog)


async def test_a_zero_budget_write_still_pending_times_out() -> None:
    # The basic case wait_for also had: a budget of zero against a held worker.
    _start_worker()
    blocker = _block_worker()
    try:
        with pytest.raises(TimeoutError):
            await await_store_write(lambda: None, timeout=0)
    finally:
        blocker.set()


# ── the teardown callers ─────────────────────────────────────────────────
#
# A close that raises an Exception in time — TimeoutError included, which
# used to be handed off and run again — reaches the two teardown paths. They
# log it the way store_io logs its own: the summary, never the exception's
# text, not even through the error a failing sink prints; and logging never
# stops the rest of the teardown. Any other BaseException from the close is
# logged by store_io and never reaches them (#1713).


class _FailingStream(io.StringIO):
    def write(self, s: str) -> int:
        raise OSError("disk full")


def _broken_summary(exc: BaseException) -> str:
    raise RuntimeError(CANARY)


class _Teardown:
    """What a teardown helper ran against, for the test to check afterwards."""

    def __init__(self, tracker: Any, stopped: Any) -> None:
        self.tracker = tracker
        self.stopped = stopped
        """The step after the tracker close that shows the teardown went on."""
        self.handshake_removals: list[tuple[Any, dict[str, Any]]] = []


async def _daemon_teardown(
    monkeypatch: pytest.MonkeyPatch, *, tracker_close_raises: BaseException | None = None
) -> _Teardown:
    """Run the daemon's teardown with a close that raises.

    By default ``close_store_on_worker`` itself is replaced by one raising
    ``TimeoutError``. With *tracker_close_raises*, the real one runs and the
    tracker's ``close`` raises that instead; the daemon is marked as having
    written a handshake, and ``discovery``'s path and removal are replaced by
    recorders, so the test can check the removal's path, pid and token.
    """
    from unittest.mock import AsyncMock, MagicMock

    from memtomem_stm.daemon import server as daemon_server

    tracker = MagicMock()
    daemon = daemon_server.DaemonServer.__new__(daemon_server.DaemonServer)
    daemon._engine = None
    daemon._tracker = tracker
    daemon._adapter = MagicMock()
    daemon._handshake_written = False
    stop_adapter = AsyncMock()
    monkeypatch.setattr(daemon, "_stop_adapter", stop_adapter)
    run = _Teardown(tracker, stop_adapter)
    if tracker_close_raises is None:

        async def failing_close(_close: Any, **_kwargs: Any) -> None:
            raise TimeoutError(CANARY)

        monkeypatch.setattr(daemon_server, "close_store_on_worker", failing_close)
    else:
        tracker.close.side_effect = tracker_close_raises
        daemon._handshake_written = True
        daemon._config = MagicMock()
        daemon._config.data_dir = Path("/nonexistent/data")
        daemon._fingerprint = "fp-1713"
        daemon._token = "token-1713"
        monkeypatch.setattr(
            daemon_server.discovery,
            "handshake_path",
            lambda data_dir, fingerprint: (data_dir, fingerprint),
        )
        monkeypatch.setattr(
            daemon_server.discovery,
            "remove_handshake_if_owner",
            lambda path, **kwargs: run.handshake_removals.append((path, kwargs)),
        )
    await daemon._teardown()
    return run


async def _server_teardown(*, tracker_close_raises: BaseException | None = None) -> _Teardown:
    """Run ``app_lifespan`` through its teardown with a close that raises.

    By default ``close_store_on_worker`` itself is replaced by one raising
    ``TimeoutError``; with *tracker_close_raises*, the real one runs and the
    tracker's ``close`` raises that instead.
    """
    import contextlib
    from unittest.mock import AsyncMock, MagicMock, patch

    from memtomem_stm import server as stm_server

    manager = MagicMock()
    manager.start = AsyncMock()
    manager.stop = AsyncMock()
    manager.get_proxy_tools.return_value = []
    adapter = MagicMock()
    adapter.start = AsyncMock()
    adapter.stop = AsyncMock()
    engine = MagicMock()
    engine.stop = AsyncMock()
    tracker = MagicMock()
    if tracker_close_raises is None:
        close_patch: Any = patch(
            "memtomem_stm.server.close_store_on_worker",
            AsyncMock(side_effect=TimeoutError(CANARY)),
        )
    else:
        tracker.close.side_effect = tracker_close_raises
        close_patch = contextlib.nullcontext()

    with (
        patch("memtomem_stm.server.STMConfig") as config_cls,
        patch("memtomem_stm.server.ProxyManager", return_value=manager),
        patch("memtomem_stm.surfacing.mcp_client.McpClientSearchAdapter", return_value=adapter),
        patch("memtomem_stm.server.FeedbackTracker", return_value=tracker),
        patch("memtomem_stm.server.SurfacingEngine", return_value=engine),
        close_patch,
    ):
        cfg = config_cls.return_value
        cfg.proxy = MagicMock()
        cfg.proxy.enabled = True
        cfg.proxy.config_path = Path("/tmp/proxy.json")
        cfg.proxy.metrics.enabled = False
        cfg.proxy.compression_feedback.enabled = False
        cfg.proxy.progressive_reads.enabled = False
        cfg.proxy.selection_telemetry.enabled = False
        cfg.proxy.cache.enabled = False
        cfg.surfacing = MagicMock()
        cfg.surfacing.enabled = True
        cfg.surfacing.feedback_enabled = True
        cfg.surfacing.warmup_enabled = False
        cfg.surfacing.holdout_rate = 0.0
        cfg.surfacing.holdout_rate_requested = None
        cfg.langfuse = MagicMock()
        cfg.langfuse.enabled = False
        cfg.otlp = MagicMock()
        cfg.otlp.enabled = False
        cfg.parent_liveness_poll_seconds = 0.0
        cfg.parent_liveness_grace_seconds = 900.0

        async with stm_server.app_lifespan(stm_server.mcp) as ctx:
            assert ctx.feedback_tracker is not None
    # The MCP adapter is stopped after the tracker is closed: teardown went on.
    adapter.stop.assert_awaited_once()
    return _Teardown(tracker, adapter.stop)


DAEMON_LOGGER = "memtomem_stm.daemon.server"
SERVER_LOGGER = "memtomem_stm.server"


def _caller_lines(caplog: pytest.LogCaptureFixture, name: str, needle: str) -> list[str]:
    records = [r for r in caplog.records if r.name == name and needle in r.getMessage()]
    assert all(r.exc_info is None and CANARY not in r.getMessage() for r in records)
    return [r.getMessage() for r in records]


async def test_the_daemon_teardown_logs_a_close_failure_as_its_summary(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    with caplog.at_level(logging.DEBUG, logger=DAEMON_LOGGER):
        run = await _daemon_teardown(monkeypatch)

    assert _caller_lines(caplog, DAEMON_LOGGER, "tracker close") == [
        "tracker close failed: TimeoutError"
    ]
    run.stopped.assert_awaited_once()


async def test_the_server_teardown_logs_a_close_failure_as_its_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger=SERVER_LOGGER):
        await _server_teardown()

    assert _caller_lines(caplog, SERVER_LOGGER, "feedback_tracker") == [
        "Failed to close feedback_tracker: TimeoutError"
    ]


async def test_a_summary_that_fails_does_not_stop_the_daemon_teardown(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_io, "exception_summary", _broken_summary)
    with caplog.at_level(logging.DEBUG, logger=DAEMON_LOGGER):
        run = await _daemon_teardown(monkeypatch)

    assert _caller_lines(caplog, DAEMON_LOGGER, "tracker close") == [
        f"tracker close failed: {store_io._UNSUMMARIZED}"
    ]
    run.stopped.assert_awaited_once()


async def test_a_summary_that_fails_does_not_stop_the_server_teardown(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_io, "exception_summary", _broken_summary)
    with caplog.at_level(logging.DEBUG, logger=SERVER_LOGGER):
        await _server_teardown()

    assert _caller_lines(caplog, SERVER_LOGGER, "feedback_tracker") == [
        f"Failed to close feedback_tracker: {store_io._UNSUMMARIZED}"
    ]


@pytest.mark.parametrize("which", ["daemon", "server"])
async def test_a_failing_sink_prints_no_text_of_a_teardown_close_failure(
    which: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sink that fails makes logging.Handler.handleError print its error with
    # whatever exception is being handled chained to it — and the teardown logs
    # from inside the except that caught the close's failure.
    monkeypatch.setattr(logging, "raiseExceptions", True)
    name = DAEMON_LOGGER if which == "daemon" else SERVER_LOGGER
    caller_logger = logging.getLogger(name)
    sink = logging.StreamHandler(_FailingStream())
    caller_logger.addHandler(sink)
    previous = caller_logger.level
    caller_logger.setLevel(logging.DEBUG)
    try:
        if which == "daemon":
            await _daemon_teardown(monkeypatch)
        else:
            await _server_teardown()
    finally:
        caller_logger.removeHandler(sink)
        caller_logger.setLevel(previous)

    err = capsys.readouterr().err
    assert "OSError: disk full" in err  # the sink did fail, and said so
    assert CANARY not in err


# ── a close failure that is not an Exception, through each caller (#1713) ──


@pytest.mark.parametrize("which", ["daemon", "server"])
async def test_a_teardown_close_that_raises_a_mixed_group_in_time_lets_teardown_finish(
    which: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    close_threads: list[threading.Thread],
) -> None:
    # The real close_store_on_worker, with the tracker's close raising a group
    # that mixes a cancellation with a failure: not an Exception, so before
    # #1713 it passed both callers' ``except Exception`` and cut the teardown.
    exc = _mixed_group()
    assert not isinstance(exc, Exception)
    with caplog.at_level(logging.DEBUG):
        if which == "daemon":
            run = await _daemon_teardown(monkeypatch, tracker_close_raises=exc)
        else:
            run = await _server_teardown(tracker_close_raises=exc)
    _join(close_threads)

    run.tracker.close.assert_called_once_with()
    close_lines = [
        (r.name, r.levelno, r.getMessage())
        for r in caplog.records
        if "close failed" in r.getMessage() or "close feedback_tracker" in r.getMessage()
    ]
    # Once, by store_io; neither caller logs it again.
    assert close_lines == [(LOGGER, logging.WARNING, "Feedback store close failed: CancelledError")]
    # In time, not by the deadline: that path would retire the worker and also
    # let the teardown go on.
    assert worker_started()
    run.stopped.assert_awaited_once()
    if which == "daemon":
        assert run.handshake_removals == [
            (
                (Path("/nonexistent/data"), "fp-1713"),
                {"pid": os.getpid(), "token": "token-1713"},
            )
        ]
    assert not any(CANARY in r.getMessage() or r.exc_info is not None for r in caplog.records)
    captured = capsys.readouterr()
    assert CANARY not in captured.out + captured.err

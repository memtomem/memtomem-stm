"""Feedback-store I/O failures are reported without the exception's text (#1678).

An exception's message can quote what the failing statement carried — a row's
values, a path — or whatever a wrapped closer put there. The worker's two
reporting paths that run where nobody awaits the result log the fixed-vocabulary
summary instead: a write the caller stopped waiting for, and a store close
handed to a daemon thread at teardown. The daemon thread is the sharper one:
an exception escaping it reaches ``threading.excepthook``, which prints the
whole traceback, messages included, to stderr.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from memtomem_stm.surfacing import store_io
from memtomem_stm.surfacing.store_io import (
    await_store_write,
    close_store_on_worker,
    shutdown_worker,
    submit_store_write,
)

CANARY = "SECRET-canary-1678"
LOGGER = "memtomem_stm.surfacing.store_io"
CLOSE_THREAD = f"{store_io._EXECUTOR_THREAD_PREFIX}-close"


@pytest.fixture(autouse=True)
def _fresh_worker() -> Iterator[None]:
    shutdown_worker()
    yield
    shutdown_worker()


def _store_io_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER]


def _leaks(records: list[logging.LogRecord]) -> bool:
    return any(CANARY in r.getMessage() or r.exc_info is not None for r in records)


# ── a write the caller stopped waiting for ───────────────────────────────


async def _abandon_a_failing_write(on_failure: Any) -> None:
    release = threading.Event()

    def write() -> None:
        release.wait()
        raise RuntimeError(CANARY)

    try:
        # Shielded: a write still queued at the timeout runs later and fails
        # the same way, so how far the worker got by then does not matter.
        with pytest.raises(TimeoutError):
            await await_store_write(write, timeout=0.2, on_abandoned_failure=on_failure)
    finally:
        release.set()


async def test_an_abandoned_write_failure_is_logged_as_its_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failed = asyncio.Event()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _abandon_a_failing_write(failed.set)
        await asyncio.wait_for(failed.wait(), timeout=5.0)

    records = _store_io_records(caplog)
    lines = [r.getMessage() for r in records if "Abandoned feedback-store write" in r.getMessage()]
    assert lines == ["Abandoned feedback-store write failed: RuntimeError"]
    assert not _leaks(records)


async def test_a_raising_failure_callback_is_logged_as_its_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    called = asyncio.Event()

    def on_failure() -> None:
        called.set()
        raise ValueError(CANARY)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _abandon_a_failing_write(on_failure)
        await asyncio.wait_for(called.wait(), timeout=5.0)

    records = _store_io_records(caplog)
    lines = [r.getMessage() for r in records if "callback raised" in r.getMessage()]
    assert lines == ["Abandoned-write failure callback raised: ValueError"]
    assert not _leaks(records)


# ── a close handed to the fallback thread ────────────────────────────────


async def _hand_off_a_failing_close(
    exc: BaseException, monkeypatch: pytest.MonkeyPatch
) -> list[Any]:
    """Queue a close behind a blocked write so it is handed to the daemon
    thread, let it raise *exc* there, and return what reached the thread hook."""
    hook_calls: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", hook_calls.append)
    entered = threading.Event()
    blocker = threading.Event()
    raise_now = threading.Event()

    def blocked_write() -> None:
        entered.set()
        blocker.wait()

    def close() -> None:
        raise_now.wait()
        raise exc

    submit_store_write(blocked_write)
    try:
        assert entered.wait(timeout=5.0)
        await close_store_on_worker(close, timeout=0.2)
        handed = [t for t in threading.enumerate() if t.name == CLOSE_THREAD]
        assert len(handed) == 1, "the close went to the fallback thread"
        raise_now.set()
        handed[0].join(timeout=5.0)
        assert not handed[0].is_alive()
    finally:
        raise_now.set()
        blocker.set()
    return hook_calls


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError(CANARY),
        # Not an Exception: the cancellation makes the group a BaseExceptionGroup.
        BaseExceptionGroup("close", [asyncio.CancelledError(), RuntimeError(CANARY)]),
    ],
    ids=["exception", "group-with-cancellation"],
)
async def test_a_failed_fallback_close_reaches_neither_the_thread_hook_nor_the_log_text(
    exc: BaseException, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        hook_calls = await _hand_off_a_failing_close(exc, monkeypatch)

    assert hook_calls == []
    records = _store_io_records(caplog)
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage().startswith("Feedback store close failed on its fallback thread")
    assert not _leaks(records)


async def test_a_summary_that_fails_leaves_a_fixed_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_summary(exc: BaseException) -> str:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(store_io, "exception_summary", broken_summary, raising=False)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        hook_calls = await _hand_off_a_failing_close(RuntimeError(CANARY), monkeypatch)

    assert hook_calls == []
    warnings = [r for r in _store_io_records(caplog) if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [
        f"Feedback store close failed on its fallback thread: {store_io._UNSUMMARIZED}"
    ]


class _FailingStream(io.StringIO):
    def write(self, s: str) -> int:
        raise OSError("disk full")


async def test_a_failing_sink_prints_no_text_of_the_close_failure(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sink that fails makes ``logging.Handler.handleError`` print its error
    with whatever exception is being handled chained to it, and the summary is
    logged from inside the ``except`` that caught the close's failure."""
    monkeypatch.setattr(logging, "raiseExceptions", True)
    store_logger = logging.getLogger(LOGGER)
    sink = logging.StreamHandler(_FailingStream())
    store_logger.addHandler(sink)
    try:
        await _hand_off_a_failing_close(RuntimeError(CANARY), monkeypatch)
    finally:
        store_logger.removeHandler(sink)

    err = capsys.readouterr().err
    assert "OSError: disk full" in err  # the sink did fail, and said so
    assert CANARY not in err

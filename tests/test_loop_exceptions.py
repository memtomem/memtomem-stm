"""The redacting event-loop exception handler and the loops that get it (#1663).

The canary stands in for upstream text an exception can carry — a URL query,
an argument, part of a header. asyncio's default handler puts it in the log
through the message (a task's repr ends in ``exception=<repr>``), so each
channel test also runs the same body on a default loop and asserts the canary
DOES appear there: without that the "absent" assertion could pass because the
path never fired.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import io
import logging
import sys
from collections.abc import Iterator
from typing import Any

import pytest

from memtomem_stm.utils import loop_exceptions
from memtomem_stm.utils.loop_exceptions import (
    FALLBACK_LINE,
    UNCLASSIFIED,
    new_redacting_loop,
    redacting_exception_handler,
)

CANARY = "CANARY-7f3a-token=s3cr3t"
HANDLER_LOGGER = "memtomem_stm.utils.loop_exceptions"


def _record_text(record: logging.LogRecord) -> str:
    parts = [record.getMessage()]
    if record.exc_info:
        parts.append(logging.Formatter().formatException(record.exc_info))
    if record.exc_text:
        parts.append(record.exc_text)
    return "\n".join(parts)


def _leaks(records: list[logging.LogRecord]) -> bool:
    return any(CANARY in _record_text(r) for r in records)


def _handler_lines(records: list[logging.LogRecord]) -> list[str]:
    return [r.getMessage() for r in records if r.name == HANDLER_LOGGER]


@pytest.fixture
def capture(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    caplog.set_level(logging.DEBUG)
    yield caplog


class _TaskLike:
    def __repr__(self) -> str:
        return f"<Task finished exception=RuntimeError({CANARY!r})>"


# ── the handler on its own ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("message", "category"),
    [
        ("Task exception was never retrieved", "exception was never retrieved"),
        ("_GatheringFuture exception was never retrieved", "exception was never retrieved"),
        ("RuntimeError exception in shielded future", "exception in shielded future"),
        (f"Exception in callback Foo.bar({CANARY!r})", "Exception in callback"),
        ("unhandled exception during asyncio.run() shutdown", None),
        ("Fatal error on transport", None),
        (f"a library's own words about {CANARY}", UNCLASSIFIED),
        (None, UNCLASSIFIED),
    ],
)
def test_the_record_carries_a_category_and_the_summary_only(capture, message, category):
    loop = asyncio.new_event_loop()
    try:
        context: dict[str, Any] = {
            "exception": RuntimeError(CANARY),
            "future": _TaskLike(),
            "task": _TaskLike(),
            "handle": _TaskLike(),
        }
        if message is not None:
            context["message"] = message
        redacting_exception_handler(loop, context)
    finally:
        loop.close()

    [record] = [r for r in capture.records if r.name == HANDLER_LOGGER]
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert not _leaks(capture.records)
    assert record.getMessage() == f"{category or message}: RuntimeError"


def test_a_context_without_an_exception_logs_the_category(capture):
    loop = asyncio.new_event_loop()
    try:
        redacting_exception_handler(loop, {"message": "Task was destroyed but it is pending!"})
    finally:
        loop.close()
    assert _handler_lines(capture.records) == ["Task was destroyed but it is pending!"]


class _Escape(BaseException):
    """Not an ``Exception``: the guards must hold for every ``BaseException``."""


class _RaisingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise _Escape("sink failed")


def test_a_failing_summary_and_a_failing_sink_reach_neither_the_default_handler_nor_stderr(
    capture, capsys, monkeypatch
):
    def boom(exc: BaseException) -> str:
        raise _Escape("summary failed")

    monkeypatch.setattr(loop_exceptions, "exception_summary", boom)
    defaults: list[dict[str, Any]] = []
    loop = new_redacting_loop()
    monkeypatch.setattr(loop, "default_exception_handler", defaults.append)
    sink = _RaisingHandler()
    # On the root, after caplog's handler, so the record is captured first.
    handler_logger = logging.getLogger()
    handler_logger.addHandler(sink)
    try:
        # Nothing escapes: asyncio would otherwise log the raw context itself.
        loop.call_exception_handler(
            {"message": "Task exception was never retrieved", "exception": RuntimeError(CANARY)}
        )
    finally:
        handler_logger.removeHandler(sink)
        loop.close()

    assert defaults == []
    assert not _leaks(capture.records)
    assert CANARY not in capsys.readouterr().err
    # The summary failed, so the fixed fallback line is what was attempted.
    assert _handler_lines(capture.records) == [FALLBACK_LINE]


class _UnreadableContext(dict):
    def get(self, *_a: Any, **_k: Any) -> Any:
        raise RuntimeError(CANARY)


def test_the_fallback_survives_an_unreadable_context_after_the_handler_is_reset(capture, capsys):
    """With the custom handler reset, asyncio sends every report to the loop's
    ``default_exception_handler``, and logs an exception escaping it with its
    traceback — here, one whose message is the canary."""
    loop = new_redacting_loop()
    loop.set_exception_handler(None)
    try:
        loop.call_exception_handler(_UnreadableContext(message="x"))
    finally:
        loop.close()

    assert _handler_lines(capture.records) == [FALLBACK_LINE]
    assert not _leaks(capture.records)
    assert CANARY not in capsys.readouterr().err


class _FailingStream(io.StringIO):
    def write(self, s: str) -> int:
        raise OSError("disk full")


def _callback_fails() -> None:
    async def main() -> None:
        def failing_callback() -> None:
            raise RuntimeError(CANARY)

        asyncio.get_running_loop().call_soon(failing_callback)
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(main(), loop_factory=new_redacting_loop)


def _run_inside_a_callers_except() -> None:
    try:
        raise RuntimeError(CANARY)
    except RuntimeError:
        asyncio.run(_drop_a_failed_future(canary="other"), loop_factory=new_redacting_loop)


@pytest.mark.parametrize(
    "scenario",
    [_callback_fails, _run_inside_a_callers_except],
)
def test_a_failing_sink_prints_no_canary_from_the_exception_being_handled(capsys, scenario):
    """A sink that fails makes ``logging.Handler.handleError`` print its error,
    with whatever exception is being handled chained to it. asyncio calls the
    handler inside the ``except`` that caught the failure, and the runner may
    itself be inside a caller's ``except``."""
    handler_logger = logging.getLogger(HANDLER_LOGGER)
    sink = logging.StreamHandler(_FailingStream())
    handler_logger.addHandler(sink)
    saved_raise = logging.raiseExceptions
    logging.raiseExceptions = True
    try:
        scenario()
        gc.collect()
    finally:
        logging.raiseExceptions = saved_raise
        handler_logger.removeHandler(sink)

    err = capsys.readouterr().err
    assert "OSError: disk full" in err  # the sink did fail, and said so
    assert CANARY not in err


class _Lookalike(str):
    """Equal to an allowlisted message, rendering as something else."""

    def __eq__(self, other: object) -> bool:
        return True

    def __hash__(self) -> int:
        return hash("Task was destroyed but it is pending!")

    def endswith(self, *_a: Any) -> bool:
        return True

    def startswith(self, *_a: Any) -> bool:
        return True

    def __str__(self) -> str:
        return CANARY

    def __format__(self, spec: str) -> str:
        return CANARY


def test_a_str_subclass_message_cannot_choose_the_logged_text(capture):
    loop = asyncio.new_event_loop()
    try:
        redacting_exception_handler(loop, {"message": _Lookalike(CANARY)})
    finally:
        loop.close()
    assert _handler_lines(capture.records) == [UNCLASSIFIED]
    assert not _leaks(capture.records)


# ── the channel, end to end ──────────────────────────────────────────────


async def _drop_a_failed_future(canary: str = CANARY) -> None:
    fut = asyncio.get_running_loop().create_future()
    fut.set_exception(RuntimeError(canary))
    del fut
    gc.collect()
    for _ in range(3):
        await asyncio.sleep(0)


async def _leave_a_task_that_fails_on_cancel() -> None:
    started = asyncio.Event()

    async def stubborn() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise RuntimeError(CANARY) from None

    asyncio.get_running_loop().create_task(stubborn())
    await started.wait()


async def _fail_after_a_shield_gave_up() -> None:
    release = asyncio.Event()

    async def inner() -> None:
        await release.wait()
        raise RuntimeError(CANARY)

    task = asyncio.ensure_future(inner())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), 0.01)
    release.set()
    for _ in range(5):
        await asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        task.result()  # retrieved: 3.14 reports it anyway


async def _drop_a_failed_task_inside_its_own_context() -> None:
    # asyncio runs the custom handler inside the task's context; that context is
    # already entered here, so entering it fails and asyncio falls back to the
    # loop's default handler with the original report attached.
    async def victim() -> None:
        raise RuntimeError(CANARY)

    ctx = contextvars.copy_context()
    task: asyncio.Task[None] | None = asyncio.get_running_loop().create_task(victim(), context=ctx)
    for _ in range(2):
        await asyncio.sleep(0)

    def drop() -> None:
        nonlocal task
        task = None
        gc.collect()

    ctx.run(drop)
    for _ in range(3):
        await asyncio.sleep(0)


_CHANNELS = [
    pytest.param(_drop_a_failed_future, "exception was never retrieved", id="never-retrieved"),
    pytest.param(
        _drop_a_failed_task_inside_its_own_context,
        "exception was never retrieved",
        id="handler-context-already-entered",
    ),
    pytest.param(
        _leave_a_task_that_fails_on_cancel,
        "unhandled exception during asyncio.run() shutdown",
        id="runner-shutdown",
    ),
    pytest.param(
        _fail_after_a_shield_gave_up,
        "exception in shielded future",
        id="shield-3.14",
        marks=pytest.mark.skipif(
            sys.version_info < (3, 14), reason="only 3.14's shield reports a late failure"
        ),
    ),
]


@pytest.mark.parametrize(("body", "category"), _CHANNELS)
def test_the_default_loop_leaks_the_canary(capture, body, category):
    asyncio.run(body())
    gc.collect()
    assert _leaks(capture.records)


@pytest.mark.parametrize(("body", "category"), _CHANNELS)
def test_a_redacting_loop_reports_without_the_canary(capture, body, category):
    asyncio.run(body(), loop_factory=new_redacting_loop)
    gc.collect()
    assert not _leaks(capture.records)
    assert f"{category}: RuntimeError" in _handler_lines(capture.records)


# ── the loops STM owns ───────────────────────────────────────────────────


def _handler_seen() -> Any:
    return asyncio.get_running_loop().get_exception_handler()


def test_the_stdio_server_runs_on_a_redacting_loop(monkeypatch):
    from memtomem_stm import server

    seen: list[Any] = []

    async def serve() -> None:
        seen.append(_handler_seen())

    # Through ``main()``, so a return to ``mcp.run()`` there fails this test.
    monkeypatch.setattr(server, "configure_server_logging", lambda _config: None)
    monkeypatch.setattr(server.mcp, "run_stdio_async", serve)
    server.main()
    assert seen == [redacting_exception_handler]


def test_the_daemon_runs_on_a_redacting_loop(monkeypatch, tmp_path):
    from memtomem_stm.config import STMConfig
    from memtomem_stm.daemon import server as daemon_server

    seen: list[Any] = []

    class _Server:
        def __init__(self, config: STMConfig) -> None:
            pass

        async def serve(self) -> int:
            seen.append(_handler_seen())
            return 0

    monkeypatch.setattr(daemon_server, "DaemonServer", _Server)
    assert daemon_server.run(STMConfig(data_dir=tmp_path)) == 0
    assert seen == [redacting_exception_handler]

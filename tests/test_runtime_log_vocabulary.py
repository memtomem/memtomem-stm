"""Runtime log message lines carry no URL query, argument or header echo (#1082 part 2).

The log-side twin of ``test_runtime_value_audit.py``. Every site below logs an
exception from an upstream, the LTM server, an LLM or embedding endpoint, a
webhook, or the tool-graph provider — text that can quote STM's request back —
or a configured URL. Each case drives the real code path with an exception
that echoes the canary URL (query and fragment included), an ``--opt=value``
argument and a header token, captures every record at DEBUG, and asserts:

* no canary in any record's rendered message (``getMessage()``), and
* the fixed vocabulary is there — the positive control that the site ran.

Categories, so a new site has a place to go:

* LTM client (``surfacing/mcp_client.py``): every ``_scrub_exc`` line and the
  two ``_target_display`` lines;
* surfacing engine: abandoned op, compose degraded, LTM unreachable, webhook;
* proxy manager: LLM destination warning, tool-graph risk enrichment and
  consult failure (including the ``fail_start`` exception), background task,
  extractor unavailable;
* LLM compression / extraction, auto-index / fact indexing, embedding scorer.

Tracebacks (``exc_info``) are out of scope here (#1086): only the message —
except for the detached background-task callbacks, whose whole rendered record,
traceback included, is checked (#1644).
"""

from __future__ import annotations

import asyncio
import gc
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

_URL = "http://cnryUser:cnryPass@127.0.0.1:9/mcp?token=cnryQueryTok#cnryFrag"
_CANARIES = ("cnryUser", "cnryPass", "cnryQueryTok", "cnryFrag", "cnryArgVal", "cnryHdrVal")


def _http_error() -> httpx.HTTPStatusError:
    """An HTTP 401 whose message quotes the URL, an argument and a header token."""
    request = httpx.Request("POST", _URL)
    response = httpx.Response(401, request=request)
    return httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url '{_URL}': "
        "rejected --api-key=cnryArgVal (token cnryHdrVal)",
        request=request,
        response=response,
    )


def _echo() -> RuntimeError:
    return RuntimeError(f"rejected --api-key=cnryArgVal (token cnryHdrVal) for {_URL}")


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _assert_clean(text: str, expected: str) -> None:
    leaked = [c for c in _CANARIES if c in text]
    assert leaked == [], f"canaries in log: {leaked}\n{text}"
    assert expected in text, text


# ── LTM client ────────────────────────────────────────────────────────────


def _ltm_config(**overrides: Any):
    from memtomem_stm.surfacing.config import SurfacingConfig

    return SurfacingConfig(**{"ltm_mcp_transport": "sse", "ltm_mcp_url": _URL, **overrides})


async def test_ltm_lazy_start_failure_line(caplog):
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    adapter = McpClientSearchAdapter(_ltm_config())

    async def _boom() -> None:
        raise _http_error()

    adapter.start = _boom  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.mcp_client"):
        assert await adapter._heal_if_needed() is False
    text = _messages(caplog)
    assert "surfacing disabled" in text
    _assert_clean(text, "HTTP 401 (HTTPStatusError)")


async def test_ltm_search_call_error_line(caplog):
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    adapter = McpClientSearchAdapter(_ltm_config())
    session = AsyncMock()
    session.call_tool = AsyncMock(side_effect=_echo())
    adapter._session = session
    adapter._reconnect = AsyncMock()  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.mcp_client"):
        _results, _hints, outcome = await adapter.search("q")
    assert outcome == "call_error"
    _assert_clean(_messages(caplog), "MCP mem_search failed: RuntimeError")


async def test_ltm_version_negotiation_failure_line(caplog):
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    adapter = McpClientSearchAdapter(_ltm_config())
    session = AsyncMock()
    session.call_tool = AsyncMock(side_effect=_echo())
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.mcp_client"):
        await adapter._negotiate_format(session)
    _assert_clean(_messages(caplog), "Version negotiation failed (older core?): RuntimeError")


async def test_ltm_scratch_get_failure_line(caplog):
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    adapter = McpClientSearchAdapter(_ltm_config())
    adapter._session = AsyncMock()
    adapter._heal_if_needed = AsyncMock(return_value=True)  # type: ignore[method-assign]
    adapter._rpc = AsyncMock(side_effect=ValueError(str(_echo())))  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.mcp_client"):
        assert await adapter.scratch_list() == []
    _assert_clean(_messages(caplog), "MCP mem_do(scratch_get) failed: ValueError")


@pytest.mark.parametrize("transport", ["sse", "stdio"])
async def test_ltm_reconnect_target_line(caplog, transport):
    """The INFO line naming the reconnect target: ``diagnostic_url`` for a
    network LTM, the bare command for stdio — never its args."""
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    adapter = McpClientSearchAdapter(
        _ltm_config(
            ltm_mcp_transport=transport,
            ltm_mcp_command="memtomem-server",
            ltm_mcp_args=["--api-key=cnryArgVal"],
        )
    )
    adapter._submit = AsyncMock()  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.mcp_client"):
        await adapter._reconnect()
    expected = "http://***@127.0.0.1:9/mcp" if transport == "sse" else "to memtomem-server"
    _assert_clean(_messages(caplog), expected)


def test_ltm_target_display_network_drops_query():
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    shown = McpClientSearchAdapter(_ltm_config())._target_display()
    assert shown == "http://***@127.0.0.1:9/mcp"


def test_ltm_target_display_stdio_shows_command_not_args():
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    adapter = McpClientSearchAdapter(
        _ltm_config(
            ltm_mcp_transport="stdio",
            ltm_mcp_command="memtomem-server",
            ltm_mcp_args=["--api-key=cnryArgVal"],
        )
    )
    shown = adapter._target_display()
    assert shown == "memtomem-server"
    assert "cnryArgVal" not in shown


# ── surfacing engine ──────────────────────────────────────────────────────


def _engine(adapter: Any, **config: Any):
    from memtomem_stm.surfacing.config import SurfacingConfig
    from memtomem_stm.surfacing.engine import SurfacingEngine

    defaults: dict[str, Any] = {
        "enabled": True,
        "min_response_chars": 10,
        "timeout_seconds": 5.0,
        "min_score": 0.02,
        "max_results": 3,
        "cooldown_seconds": 0.0,
        "max_surfacings_per_minute": 1000,
        "auto_tune_enabled": False,
        "include_session_context": False,
        "fire_webhook": False,
        "query_retention_days": 0,
        "stats_retention_days": 0,
        "ltm_mcp_transport": "sse",
        "ltm_mcp_url": _URL,
    }
    defaults.update(config)
    return SurfacingEngine(config=SurfacingConfig(**defaults), mcp_adapter=adapter)


_ARGS = {"path": "src/app.py", "_context_query": "Flask web framework architecture"}
_RESPONSE = "x" * 200


async def test_engine_compose_degraded_line(caplog):
    from memtomem_stm.surfacing.mcp_client import LtmCapabilities

    adapter = AsyncMock()
    adapter.capabilities = LtmCapabilities(context_compose_schema=4)
    adapter.context_compose = AsyncMock(side_effect=_echo())
    engine = _engine(adapter)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
        await engine.surface("s", "read_file", _ARGS, _RESPONSE)
    text = _messages(caplog)
    assert "Surfacing degraded" in text
    _assert_clean(text, "call failed (RuntimeError)")


async def test_engine_ltm_unreachable_line(caplog):
    adapter = AsyncMock()
    adapter.search = AsyncMock(return_value=([], [], "no_session"))
    engine = _engine(adapter)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
        await engine.surface("s", "read_file", _ARGS, _RESPONSE)
    _assert_clean(_messages(caplog), "'http://***@127.0.0.1:9/mcp' is not reachable")


async def test_engine_webhook_failure_line(caplog):
    from memtomem_stm.surfacing.config import SurfacingConfig
    from memtomem_stm.surfacing.engine import SurfacingEngine

    class _Chunk:
        content = "mem"
        metadata = SimpleNamespace(source_file=Path("/m.md"), namespace="default", tags=())
        id = "c1"

    result = SimpleNamespace(chunk=_Chunk(), score=0.5, score_scale=None, reranker=None)
    adapter = AsyncMock()
    adapter.search = AsyncMock(return_value=([result], [], "ok"))
    webhooks = SimpleNamespace(fire=AsyncMock(side_effect=_http_error()))
    engine = SurfacingEngine(
        config=SurfacingConfig(
            enabled=True,
            min_response_chars=10,
            min_score=0.02,
            cooldown_seconds=0.0,
            max_surfacings_per_minute=1000,
            auto_tune_enabled=False,
            include_session_context=False,
            fire_webhook=True,
            query_retention_days=0,
            stats_retention_days=0,
        ),
        mcp_adapter=adapter,
        webhook_manager=webhooks,
    )
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
        await engine.surface("s", "read_file", _ARGS, _RESPONSE)
        await asyncio.gather(*list(engine._background_tasks), return_exceptions=True)
    text = _messages(caplog)
    assert "Webhook fire-and-forget task failed" in text
    _assert_clean(text, "HTTP 401 (HTTPStatusError)")


async def test_engine_abandoned_op_line(caplog):
    engine = _engine(AsyncMock())

    async def _fail() -> None:
        raise _echo()

    task = asyncio.ensure_future(_fail())
    await asyncio.gather(task, return_exceptions=True)
    engine._abandoned_ops.add(task)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
        engine._on_abandoned_op_done(task)
    _assert_clean(_messages(caplog), "failed while unwinding: RuntimeError")


_HINT_CANARIES = ("cnryWarnA", "cnryWarnB", "cnryBlock")


async def test_engine_compose_hints_line_counts_only(caplog):
    """Core's compose ``warnings`` and omitted block ids are its own text (#1082)."""
    from memtomem_stm.surfacing.mcp_client import ContextComposeResult, LtmCapabilities

    adapter = AsyncMock()
    adapter.capabilities = LtmCapabilities(context_compose_schema=4)
    adapter.context_compose = AsyncMock(
        return_value=ContextComposeResult(
            pinned=(),
            retrieved=(),
            warnings=("cnryWarnA quoted", "cnryWarnB"),
            omitted_block_ids=("cnryBlock",),
        )
    )
    engine = _engine(adapter)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
        await engine.surface("s", "read_file", _ARGS, _RESPONSE)
    text = _messages(caplog)
    leaked = [c for c in _HINT_CANARIES if c in text]
    assert leaked == [], text
    assert "LTM hints for s/read_file: 3 hint(s)" in text, text


async def test_engine_search_hints_line_counts_only(caplog):
    adapter = AsyncMock()
    adapter.search = AsyncMock(return_value=([], ["cnryWarnA", "cnryWarnB"], "ok"))
    engine = _engine(adapter)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
        await engine.surface("s", "read_file", _ARGS, _RESPONSE)
    text = _messages(caplog)
    leaked = [c for c in _HINT_CANARIES if c in text]
    assert leaked == [], text
    assert "LTM hints for s/read_file: 2 hint(s)" in text, text


# ── proxy manager ─────────────────────────────────────────────────────────


def test_llm_destination_drops_query_and_userinfo():
    from memtomem_stm.proxy.config import LLMCompressorConfig, LLMProvider
    from memtomem_stm.proxy.manager import _describe_llm_destination

    shown = _describe_llm_destination(
        LLMCompressorConfig(provider=LLMProvider.OLLAMA, base_url=_URL)
    )
    _assert_clean(shown, "ollama (http://***@127.0.0.1:9/mcp)")


@pytest.mark.parametrize("stage", ["compression", "extraction"])
async def test_llm_destination_warning_line(tmp_path, caplog, stage):
    """The startup warning that raw responses go UNSCANNED to an LLM names the
    destination through ``diagnostic_url``."""
    from memtomem_stm.proxy.config import (
        CompressionStrategy,
        ExtractionConfig,
        ExtractionStrategy,
        LLMCompressorConfig,
        LLMProvider,
        ProxyConfig,
        UpstreamServerConfig,
    )
    from memtomem_stm.proxy.manager import ProxyManager
    from memtomem_stm.proxy.metrics import TokenTracker

    external = "https://cnryUser:cnryPass@llm.example/v1?token=cnryQueryTok#cnryFrag"
    llm = LLMCompressorConfig(
        provider=LLMProvider.ANTHROPIC,
        api_key="ant-test",
        base_url=external,
        privacy_scan_enabled=False,
    )
    if stage == "extraction":
        config = ProxyConfig(
            enabled=True,
            config_path=tmp_path / "missing-proxy.json",
            extraction=ExtractionConfig(enabled=True, strategy=ExtractionStrategy.LLM, llm=llm),
        )
    else:
        config = ProxyConfig(
            enabled=True,
            config_path=tmp_path / "missing-proxy.json",
            upstream_servers={
                "docs": UpstreamServerConfig(
                    prefix="docs", compression=CompressionStrategy.LLM_SUMMARY, llm=llm
                )
            },
        )
    mgr = ProxyManager(config, TokenTracker(), index_engine=object())
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"):
        await mgr.start()
    try:
        text = _messages(caplog)
        assert "UNSCANNED" in text
        _assert_clean(text, "anthropic (https://***@llm.example/v1)")
    finally:
        await mgr.stop()


def _manager(tmp_path: Path, **proxy: Any):
    from memtomem_stm.proxy.config import ProxyConfig
    from memtomem_stm.proxy.manager import ProxyManager
    from memtomem_stm.proxy.metrics import TokenTracker

    return ProxyManager(ProxyConfig(config_path=tmp_path / "proxy.json", **proxy), TokenTracker())


async def test_background_task_failure_line(tmp_path, caplog):
    mgr = _manager(tmp_path)

    async def _fail() -> None:
        raise _http_error()

    task = asyncio.ensure_future(_fail())
    await asyncio.gather(task, return_exceptions=True)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"):
        mgr._on_background_task_done("auto_index", "srv", "tool", task)
    text = _messages(caplog)
    assert "Background auto_index task failed for srv/tool" in text
    _assert_clean(text, "HTTP 401 (HTTPStatusError)")
    # A detached task has no caller to hand the exception to, so this line is
    # its only report — and a traceback would repeat the message (#1644).
    _assert_clean(_rendered(caplog), "HTTP 401 (HTTPStatusError)")


async def test_background_task_failure_keeps_stm_text(tmp_path, caplog):
    """The line shows a failure as the awaited paths do: STM's own text, capped.

    ``exception_summary`` alone would reduce it to ``RuntimeError`` (#1644).
    """
    from memtomem_stm.proxy.manager import MAX_ERROR_MESSAGE_CHARS, _mark_safe_upstream_error

    mgr = _manager(tmp_path)
    pinned = "Upstream 'srv' deadline reached " + "x" * MAX_ERROR_MESSAGE_CHARS
    error = RuntimeError(_URL)
    _mark_safe_upstream_error(error, pinned)

    async def _fail() -> None:
        raise error

    task = asyncio.ensure_future(_fail())
    await asyncio.gather(task, return_exceptions=True)
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"):
        mgr._on_background_task_done("auto_index", "srv", "tool", task)
    (message,) = [r.getMessage() for r in caplog.records]
    assert message == (
        f"Background auto_index task failed for srv/tool: {pinned[:MAX_ERROR_MESSAGE_CHARS]}"
    )
    _assert_clean(_rendered(caplog), "deadline reached")


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    """Every record as a handler prints it: message plus any traceback."""
    formatter = logging.Formatter()
    return "\n".join(formatter.format(r) for r in caplog.records)


def _exit_group() -> BaseExceptionGroup:
    """A process exit beside a transport error that quotes the canaries.

    The shape ``_UpstreamConnectionOwner.close()`` lets through: a group that
    carries a ``KeyboardInterrupt`` passes every ``except Exception`` (#1617).
    """
    return BaseExceptionGroup("unwind", [KeyboardInterrupt(), _http_error()])


async def test_detached_reconnect_exit_group_is_redacted(tmp_path, caplog):
    """A recovery task ending in a process-exit group is reported once, redacted.

    Both done-callbacks see the task: the background one logs it, the recovery
    one must not raise it into the loop's exception handler, whose default
    logs the whole group with its traceback (#1644).
    """
    from memtomem_stm.proxy.config import UpstreamServerConfig
    from memtomem_stm.proxy.manager import UpstreamConnection

    cfg = UpstreamServerConfig(prefix="s")
    mgr = _manager(tmp_path, upstream_servers={"s": cfg})
    conn = UpstreamConnection(name="s", config=cfg, session=AsyncMock(), tools=[])
    mgr._connections["s"] = conn
    failed_generation = conn.reconnect_generation
    conn.unavailable_generation = failed_generation
    group = _exit_group()

    loop = asyncio.get_running_loop()
    handled: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: handled.append(context))
    try:
        with (
            patch.object(mgr, "_reconnect_server", AsyncMock(side_effect=group)),
            caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"),
        ):
            task = mgr._schedule_reconnect_for_next_call("s", cfg, "terminal failure")
            assert task is not None
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)

    assert handled == [], [c.get("message") for c in handled]
    # An awaiting caller still receives the failure itself.
    assert outcome is group
    reports = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Background ")]
    assert reports == ["Background upstream_reconnect task failed for s/*: KeyboardInterrupt"]
    _assert_clean(_rendered(caplog), "KeyboardInterrupt")
    assert conn.recovery_task is None
    assert conn.recovery_generation is None
    assert conn.unavailable_generation == failed_generation


async def test_recovery_callback_does_not_redeliver_a_bare_exit():
    """A bare exit left the loop from the task's own step; the callback is quiet.

    Raising it again from the callback would deliver it a second time when the
    loop resumes for shutdown, and its context chain carries the transport
    error. The stored exception stays on the task for awaiting callers (#1644).
    """
    from memtomem_stm.proxy.config import UpstreamServerConfig
    from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection

    cfg = UpstreamServerConfig(prefix="s")
    conn = UpstreamConnection(name="s", config=cfg, session=AsyncMock(), tools=[])
    try:
        try:
            raise _http_error()
        except httpx.HTTPStatusError:
            raise KeyboardInterrupt  # noqa: B904 - the implicit context is the point
    except KeyboardInterrupt as caught:
        exit_exc = caught
    assert isinstance(exit_exc.__context__, httpx.HTTPStatusError)

    future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    future.set_exception(exit_exc)
    conn.recovery_task = future  # type: ignore[assignment]
    conn.recovery_generation = 0
    conn.unavailable_generation = 0

    try:
        ProxyManager._on_recovery_task_done(conn, 0, future)  # type: ignore[arg-type]
    except KeyboardInterrupt:
        # Fail as an assertion: an escaping KeyboardInterrupt would stop pytest.
        pytest.fail("the recovery callback re-raised the stored exit")

    assert conn.recovery_task is None
    assert conn.recovery_generation is None
    assert conn.unavailable_generation == 0
    assert future.exception() is exit_exc


def _recovery_wait_setup(tmp_path: Path):
    """A manager whose next dispatch must first wait on a recovery that fails late.

    The recovery sets ``entered`` once it runs, blocks on ``gate`` and then
    raises ``_exit_group()``.
    """
    from memtomem_stm.proxy.config import UpstreamServerConfig
    from memtomem_stm.proxy.manager import UpstreamConnection

    cfg = UpstreamServerConfig(prefix="s", call_timeout_seconds=0.05, overall_deadline_seconds=0.05)
    mgr = _manager(tmp_path, upstream_servers={"s": cfg})
    conn = UpstreamConnection(name="s", config=cfg, session=AsyncMock(), tools=[])
    mgr._connections["s"] = conn
    conn.unavailable_generation = conn.reconnect_generation
    entered = asyncio.Event()
    gate = asyncio.Event()
    group = _exit_group()

    async def reconnect_server(name: str, reconnect_cfg: Any) -> None:
        entered.set()
        await gate.wait()
        raise group

    return mgr, cfg, conn, entered, gate, group, reconnect_server


async def _fetch_until_deadline(mgr: Any) -> None:
    """Run the real dispatch path until it fails on its deadline.

    Nothing of the failure is kept: its traceback holds the frames, and with
    them whatever the wait left behind, which ``gc`` must be free to collect.
    """
    try:
        await mgr._fetch_upstream("s", "t", {}, trace_id=None, cfg_snap=mgr._config)
    except TimeoutError:
        return
    pytest.fail("the dispatch did not fail on its deadline")


async def _settle(task: asyncio.Task[Any]) -> None:
    await asyncio.gather(task, return_exceptions=True)
    for _ in range(3):
        await asyncio.sleep(0)
    gc.collect()
    for _ in range(3):
        await asyncio.sleep(0)


_REQUIRED = "required before next dispatch"


@pytest.mark.parametrize("case", ["during-wait", "on-entry", "older-generation"])
async def test_recovery_wait_past_deadline_reports_nothing(tmp_path, caplog, deadline_clock, case):
    """A dispatch that gives up on a shared recovery leaves nothing to report it.

    The recovery keeps running for the next caller and later fails with a
    process-exit group. No wait that the deadline cut short, that began with
    the deadline already spent, or that drained an older generation's
    recovery may leave a future or callback that hands the group to the loop's
    exception handler, which logs it with the transport error's text (#1644).
    ``deadline_clock`` keeps the call's deadline from moving on its own, so
    the real ``asyncio.timeout`` expires inside the wait.
    """
    mgr, cfg, conn, entered, gate, group, reconnect_server = _recovery_wait_setup(tmp_path)
    loop = asyncio.get_running_loop()
    handled: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: handled.append(context))
    schedule = mgr._schedule_reconnect_for_next_call
    scheduled: list[tuple[str, Any]] = []

    def record_schedule(*args: Any, **kwargs: Any) -> Any:
        task = schedule(*args, **kwargs)
        scheduled.append((args[2], task))
        if case == "on-entry" and args[2] == _REQUIRED:
            # Spend the deadline while the recovery is scheduled, so it has
            # already passed when the dispatch reaches the wait for it.
            deadline_clock.advance(1_000.0)
        return task

    try:
        with (
            patch.object(mgr, "_reconnect_server", side_effect=reconnect_server),
            patch.object(mgr, "_schedule_reconnect_for_next_call", side_effect=record_schedule),
            caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"),
        ):
            async with asyncio.timeout(5):
                outcome = await _drive_recovery_wait(mgr, cfg, conn, entered, gate, case, scheduled)
    finally:
        # Never leave the recovery blocked: a failed assertion above would
        # otherwise carry a pending task into the loop's teardown.
        gate.set()
        await asyncio.gather(*mgr._background_tasks, return_exceptions=True)
        loop.set_exception_handler(previous)

    assert handled == [], [repr(c) for c in handled]
    assert outcome is group
    _assert_clean(_rendered(caplog), "Background upstream_reconnect task failed for s/*")
    assert conn.unavailable_generation is not None


async def _drive_recovery_wait(
    mgr: Any,
    cfg: Any,
    conn: Any,
    entered: asyncio.Event,
    gate: asyncio.Event,
    case: str,
    scheduled: list[tuple[str, Any]],
) -> Any:
    """Make one dispatch give up on the shared recovery; return what a later waiter gets."""
    from memtomem_stm.proxy.manager import _await_shared

    if case == "older-generation":
        # A recovery for generation 0 is still running when generation
        # 1, published since, fails too: the dispatch drains the older
        # task before it may schedule one for generation 1.
        older = mgr._schedule_reconnect_for_next_call("s", cfg, "terminal failure")
        assert older is not None
        await entered.wait()
        conn.reconnect_generation += 1
        conn.unavailable_generation = conn.reconnect_generation
    await _fetch_until_deadline(mgr)
    # Positive control: the dispatch reached the wait it is meant to
    # exercise, not an earlier deadline check.
    reasons = [reason for reason, _ in scheduled]
    if case == "older-generation":
        assert _REQUIRED not in reasons, reasons
        task = older
    else:
        assert reasons and reasons[0] == _REQUIRED, reasons
        task = scheduled[0][1]
    assert task is not None
    # The recovery the waiter gave up on is still the shared one and
    # still running: a waiter that cancelled it would leave a new task
    # in its place.
    assert conn.recovery_task is task
    assert not task.done()
    # The next caller that waits on the shared task gets the failure.
    survivor = asyncio.ensure_future(_await_shared(task))
    await asyncio.sleep(0)
    assert not survivor.done()
    gate.set()
    (outcome,) = await asyncio.gather(survivor, return_exceptions=True)
    await _settle(task)
    return outcome


async def test_extractor_unavailable_line(tmp_path, caplog):
    mgr = _manager(tmp_path)
    with (
        patch.object(mgr, "_get_extractor", AsyncMock(side_effect=_echo())),
        caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"),
    ):
        await mgr._extract_and_store("srv", "tool", {}, "body", cfg_snap=mgr._config)
    _assert_clean(_messages(caplog), "Extraction unavailable for srv/tool: RuntimeError")


def _failing_adapter(kind: str) -> type:
    from memtomem_stm.proxy.toolgraph_provider import (
        ToolgraphProtocolError,
        ToolgraphUnreachableError,
    )

    error = ToolgraphUnreachableError if kind == "unreachable" else ToolgraphProtocolError

    class _Adapter:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        async def start(self) -> None:
            raise error(f"tool-graph at {_URL} said --api-key=cnryArgVal (token cnryHdrVal)")

        async def stop(self) -> None:
            pass

    return _Adapter


def _tg_manager(tmp_path: Path, **knobs: str):
    from memtomem_stm.proxy.config import ToolgraphConfig, UpstreamServerConfig
    from memtomem_stm.proxy.manager import UpstreamConnection

    mgr = _manager(
        tmp_path,
        upstream_servers={"srv": UpstreamServerConfig(prefix="srv")},
        toolgraph=ToolgraphConfig(
            enabled=True,
            command=sys.executable,
            **knobs,
            consult_cache_path=tmp_path / "tg.db",
        ),
    )
    tools = [SimpleNamespace(name="read_file", description="d", input_schema={"type": "object"})]
    mgr._connections["srv"] = UpstreamConnection(
        name="srv", config=UpstreamServerConfig(prefix="srv"), session=AsyncMock(), tools=tools
    )
    return mgr


async def test_toolgraph_risk_enrichment_failure_line(tmp_path, caplog):
    from memtomem_stm.proxy.toolgraph_provider import ToolgraphConsultError

    mgr = _manager(tmp_path)
    adapter = SimpleNamespace(
        rank_features=AsyncMock(side_effect=ToolgraphConsultError(str(_echo())))
    )
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"):
        facts, scores, ok = await mgr._fetch_graph_facts(adapter, ["srv::t"])  # type: ignore[arg-type]
    assert (facts, scores, ok) == ({}, {}, False)
    _assert_clean(_messages(caplog), "(rank_features) failed (ToolgraphConsultError)")


@pytest.mark.parametrize("knob", ["open", "closed"])
async def test_toolgraph_consult_failure_line(tmp_path, caplog, knob):
    mgr = _tg_manager(tmp_path, on_unreachable=knob)
    with (
        patch(
            "memtomem_stm.proxy.manager.ToolgraphConsultAdapter", _failing_adapter("unreachable")
        ),
        caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.manager"),
    ):
        await mgr._consult_toolgraph()
    text = _messages(caplog)
    assert "Tool-graph consult failed" in text
    _assert_clean(text, "ToolgraphUnreachableError")


async def test_toolgraph_fail_start_exception_text(tmp_path):
    """``fail_start`` raises before any warning, so the exception is the surface."""
    from memtomem_stm.proxy.manager import ToolgraphStartupError

    mgr = _tg_manager(tmp_path, on_protocol_error="fail_start")
    with (
        patch("memtomem_stm.proxy.manager.ToolgraphConsultAdapter", _failing_adapter("protocol")),
        pytest.raises(ToolgraphStartupError) as raised,
    ):
        await mgr._consult_toolgraph()
    _assert_clean(str(raised.value), "ToolgraphProtocolError")


# ── LLM, indexing, embedding ──────────────────────────────────────────────


async def test_llm_compression_failure_line(caplog):
    from memtomem_stm.proxy.compression import LLMCompressor
    from memtomem_stm.proxy.config import LLMCompressorConfig, LLMProvider

    comp = LLMCompressor(LLMCompressorConfig(provider=LLMProvider.OLLAMA, base_url=_URL))
    with (
        patch.object(comp, "_call_api", AsyncMock(side_effect=_http_error())),
        caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.compression"),
    ):
        result = await comp.compress("word " * 2000, max_chars=100)
    assert result.fallback_reason is not None
    text = _messages(caplog)
    assert "LLM compression failed" in text
    _assert_clean(text, "HTTP 401 (HTTPStatusError)")


async def test_llm_extraction_failure_line(caplog):
    from memtomem_stm.proxy.config import ExtractionConfig
    from memtomem_stm.proxy.extraction import FactExtractor

    extractor = FactExtractor(ExtractionConfig(enabled=True, min_response_chars=10))
    with (
        patch.object(extractor, "_call_api", AsyncMock(side_effect=_http_error())),
        caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.extraction"),
    ):
        await extractor.extract("Decision: it works. " * 20, server="s", tool="t")
    text = _messages(caplog)
    assert "LLM extraction failed" in text
    _assert_clean(text, "HTTP 401 (HTTPStatusError)")


class _RaisingIndexer:
    async def index_file(self, path: Path, namespace: str | None = None) -> Any:
        raise _http_error()


async def test_auto_index_failure_line(tmp_path, caplog):
    from memtomem_stm.proxy.config import AutoIndexConfig
    from memtomem_stm.proxy.memory_ops import auto_index_response

    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.memory_ops"):
        await auto_index_response(
            _RaisingIndexer(),  # type: ignore[arg-type]
            AutoIndexConfig(enabled=True, memory_dir=tmp_path / "idx"),
            server="srv",
            tool="tool",
            arguments={},
            text="body",
            agent_summary="summary",
        )
    _assert_clean(_messages(caplog), "Auto-index failed for srv/tool: HTTP 401 (HTTPStatusError)")


async def test_fact_indexing_failure_line(tmp_path, caplog):
    from memtomem_stm.proxy.config import ExtractionConfig
    from memtomem_stm.proxy.extraction import ExtractedFact
    from memtomem_stm.proxy.memory_ops import extract_and_store

    extractor = SimpleNamespace(
        extract=AsyncMock(
            return_value=[ExtractedFact(content="a fact", category="decision", confidence=0.9)]
        )
    )
    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.memory_ops"):
        await extract_and_store(
            _RaisingIndexer(),  # type: ignore[arg-type]
            extractor,  # type: ignore[arg-type]
            ExtractionConfig(enabled=True, memory_dir=tmp_path / "facts"),
            server="srv",
            tool="tool",
            arguments={},
            text="body",
        )
    _assert_clean(_messages(caplog), "Fact indexing failed: HTTP 401 (HTTPStatusError)")


def test_embedding_scorer_fallback_line(caplog):
    from memtomem_stm.proxy.relevance import EmbeddingScorer

    scorer = EmbeddingScorer(provider="ollama", base_url=_URL, timeout=0.5)
    with (
        patch.object(scorer, "_score_via_embedding", side_effect=_http_error()),
        caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.relevance"),
    ):
        scorer.score_sections("query", [("## t", "body")])
    _assert_clean(
        _messages(caplog),
        "EmbeddingScorer failed, falling back to BM25: HTTP 401 (HTTPStatusError)",
    )


# ── what the vocabulary deliberately keeps ────────────────────────────────


def test_response_shape_errors_keep_their_stm_written_message():
    """STM's own shape checks on a core or provider reply say which side drifted;
    the message carries no request data, so it survives (#1082). Driven through
    the real checks, not a hand-built exception."""
    from memtomem_stm.proxy.relevance import _payload_list
    from memtomem_stm.surfacing.mcp_client import require_context_compose_lists
    from memtomem_stm.utils.redact import exception_summary

    with pytest.raises(ValueError) as compose:
        require_context_compose_lists({"retrieved": []}, origin="core context_compose", schema=3)
    assert exception_summary(compose.value) == (
        "ResponseShapeError: core context_compose (schema 3) is missing required key(s): pinned"
    )

    with pytest.raises(ValueError) as embedding:
        _payload_list({"error": "nope"}, key="embeddings", provider="ollama")
    assert exception_summary(embedding.value) == (
        "ResponseShapeError: ollama embedding response has no 'embeddings' field; it holds: error"
    )


@pytest.mark.parametrize(
    ("schema", "label"), [(3, "schema 3"), (4, "schema 4"), (846219073351, "schema above 4")]
)
def test_compose_shape_errors_name_only_schemas_stm_knows(schema, label):
    """The schema is what the core advertised in its capabilities; a number
    above what STM speaks is described, not quoted (#1206)."""
    from memtomem_stm.surfacing.mcp_client import require_context_compose_lists
    from memtomem_stm.utils.redact import exception_summary

    with pytest.raises(ValueError) as missing:
        require_context_compose_lists(
            {"retrieved": []}, origin="core context_compose", schema=schema
        )
    assert exception_summary(missing.value) == (
        f"ResponseShapeError: core context_compose ({label}) is missing required key(s): pinned"
    )
    with pytest.raises(ValueError) as not_list:
        require_context_compose_lists(
            {"retrieved": [], "pinned": {}}, origin="core context_compose", schema=schema
        )
    assert f"({label}) key 'pinned' is not an array" in str(not_list.value)


def test_a_plain_value_error_is_still_reduced_to_its_type():
    from memtomem_stm.utils.redact import exception_summary

    assert exception_summary(ValueError(f"bad value in {_URL}")) == "ValueError"


def test_embedding_shape_error_counts_unknown_reply_keys():
    """A key STM does not know is the provider's text: counted, never shown."""
    from memtomem_stm.proxy.relevance import _payload_list

    with pytest.raises(ValueError) as raised:
        _payload_list({"error": "x", "cnryQueryTok": []}, key="embeddings", provider="ollama")
    assert str(raised.value) == (
        "ollama embedding response has no 'embeddings' field; it holds: error (+1 other)"
    )


def test_embedding_shape_errors_describe_provider_values_without_quoting_them(monkeypatch):
    """The ``data[].index`` values and a non-finite component are what the
    provider sent; the message says what is wrong with them, not what they
    were (#1206)."""
    from unittest.mock import MagicMock, patch

    from memtomem_stm.proxy.relevance import EmbeddingScorer, _require_vector
    from memtomem_stm.utils.redact import ResponseShapeError, exception_summary

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    resp = MagicMock()
    resp.json = MagicMock(
        return_value={
            "data": [
                {"index": 846219073351, "embedding": [0.0]},
                {"index": 0, "embedding": [1.0]},
            ]
        }
    )
    scorer = EmbeddingScorer(provider="openai", model="m", base_url="https://api.openai.com")
    with patch("httpx.post", return_value=resp), pytest.raises(ResponseShapeError) as perm:
        scorer._embed_openai(None, ["a", "b"])
    assert exception_summary(perm.value) == (
        "ResponseShapeError: openai embedding response: 'data[].index' is not a permutation of 0..1"
    )

    with pytest.raises(ResponseShapeError) as finite:
        _require_vector([1.0, float("inf")], provider="ollama", where="embeddings[0]")
    assert str(finite.value) == (
        "ollama embedding response: 'embeddings[0][1]' is not a finite number"
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (503, "HTTP 503 (HTTPStatusError)"),
        (100, "HTTP 100 (HTTPStatusError)"),
        (599, "HTTP 599 (HTTPStatusError)"),
        (99, "HTTPStatusError"),
        (600, "HTTPStatusError"),
        (846219073351, "HTTPStatusError"),
    ],
)
def test_http_status_outside_the_status_line_range_is_only_the_type(status, expected):
    """A real response's status comes off the status line; any other number
    is not vocabulary STM can vouch for (#1206)."""
    import httpx2

    from memtomem_stm.utils.redact import exception_summary

    class Response:
        status_code = status

    exc = httpx2.HTTPStatusError("x", request=None, response=Response())  # type: ignore[arg-type]
    assert exception_summary(exc) == expected


def test_validation_error_types_from_stm_models_are_shown():
    """Error types are strings the validator's code chose, shown as is; a
    pydantic type outside pydantic-core's own list, such as ``path_type`` from
    STM's ``Path`` fields, must survive (#1206 review)."""
    from pydantic import ValidationError

    from memtomem_stm.proxy.config import CacheConfig
    from memtomem_stm.utils.redact import exception_summary

    with pytest.raises(ValidationError) as raised:
        CacheConfig(db_path=123)  # type: ignore[arg-type]
    assert exception_summary(raised.value) == "ValidationError: path_type"


def _sqlite_error(tmp_path: Path, kind: str) -> Exception:
    """A real SQLite exception; ``sqlite_errorcode`` is set by SQLite itself."""
    import sqlite3

    target = tmp_path / kind
    try:
        if kind == "missing":
            sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)
        elif kind == "notadb":
            target.write_bytes(b"cnryNotDb " * 200)
            sqlite3.connect(target).execute("SELECT name FROM sqlite_master").fetchall()
        elif kind == "syntax":
            sqlite3.connect(":memory:").execute("SELECT * FROM cnrySql")
    except sqlite3.Error as exc:
        return exc
    raise AssertionError(f"no sqlite error for {kind}")


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("missing", "OperationalError (SQLITE_CANTOPEN)"),
        ("notadb", "DatabaseError (SQLITE_NOTADB)"),
        ("syntax", "OperationalError (SQLITE_ERROR)"),
    ],
)
def test_sqlite_error_is_its_type_and_primary_code(tmp_path, kind, expected):
    from memtomem_stm.utils.redact import exception_summary

    exc = _sqlite_error(tmp_path, kind)
    if kind == "syntax":
        assert "cnrySql" in str(exc)  # the message echoes the statement
    assert exception_summary(exc) == expected


def test_sqlite_extended_code_maps_to_its_primary_name():
    import sqlite3

    from memtomem_stm.utils.redact import exception_summary

    exc = sqlite3.OperationalError("disk I/O error cnryPath")
    exc.sqlite_errorcode = 266  # SQLITE_IOERR_READ
    assert exception_summary(exc) == "OperationalError (SQLITE_IOERR)"


@pytest.mark.parametrize("code", [None, 999, "14", True])
def test_sqlite_error_without_a_known_code_is_its_type(code):
    import sqlite3

    from memtomem_stm.utils.redact import exception_summary

    exc = sqlite3.OperationalError("cnryMessage")
    if code is not None:
        exc.sqlite_errorcode = code
    assert exception_summary(exc) == "OperationalError"


def test_rendering_imports_nothing():
    """These helpers run in ``except`` blocks, often on the event loop. A cold
    ``mcp.shared.exceptions`` import there cost ~240 ms and stalled the daemon's
    loop on Windows CI (#1082); an unimportable library raised anew. They look
    the classes up in ``sys.modules`` instead — an exception can only be an
    instance of a loaded class. A fresh interpreter, so other tests' imports
    cannot hide a regression."""
    import subprocess

    code = (
        "import sys\n"
        "import memtomem_stm.utils.redact as r\n"
        "before = set(sys.modules)\n"
        "r.exception_summary(RuntimeError('x'))\n"
        "r.exception_summary(ExceptionGroup('g', [ValueError('y')]))\n"
        "r.http_status_code(RuntimeError('x'))\n"
        "new = sorted(m for m in set(sys.modules) - before"
        " if m.split('.')[0] in {'mcp', 'httpx', 'httpx2', 'sqlite3', '_sqlite3'})\n"
        "print(new)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "[]", out

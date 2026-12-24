"""Tests for SurfacingEngine — the core proactive memory surfacing orchestrator."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, call
from uuid import uuid4

import pytest

from memtomem_stm.surfacing import engine as engine_module
from memtomem_stm.surfacing.config import SurfacingConfig, ToolSurfacingConfig
from memtomem_stm.surfacing.engine import SurfacingEngine, _TimerScope
from memtomem_stm.surfacing.feedback_store import DIAGNOSTIC_KINDS
from memtomem_stm.utils.digest import framed_digest


# ── Helpers ──────────────────────────────────────────────────────────────


@dataclass
class FakeChunkMeta:
    source_file: Path = Path("/notes/test.md")
    namespace: str = "default"


@dataclass
class FakeChunk:
    id: str = ""
    content: str = "some memory content"
    metadata: FakeChunkMeta | None = None

    def __post_init__(self):
        if not self.id:
            self.id = str(uuid4())
        if self.metadata is None:
            self.metadata = FakeChunkMeta()


@dataclass
class FakeSearchResult:
    chunk: FakeChunk
    score: float
    rank: int = 1
    # Core-reported scale stamp (#1781). Defaults mirror the unstamped paths
    # (compact format, compose bundles, pre-#1781 cores).
    score_scale: str | None = None
    reranker: str | None = None
    # Relevance-bucket ceiling the adapter stamps on rrf results (#1034).
    score_ceiling: float | None = None


async def test_cancelled_scratch_lookup_does_not_reserve_undelivered_memory():
    memory = FakeSearchResult(FakeChunk(id="cancelled-memory", content="remember this design"), 0.9)
    adapter = _make_mcp_adapter([memory])
    entered = asyncio.Event()

    async def blocked_scratch(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    adapter.scratch_list = AsyncMock(side_effect=blocked_scratch)
    engine = SurfacingEngine(_make_config(include_session_context=True), mcp_adapter=adapter)
    task = asyncio.create_task(
        engine.surface(
            "srv",
            "read_file",
            {"path": "src/app.py"},
            "x" * 1000,
            context_query="application design overview",
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*engine._abandoned_ops, return_exceptions=True)
        assert "cancelled-memory" not in engine._surfaced_ids
        adapter.scratch_list = AsyncMock(return_value=[])
        followup = await engine.surface(
            "srv",
            "read_file",
            {"path": "src/app.py"},
            "x" * 1000,
            context_query="application implementation details",
        )
        assert "remember this design" in followup
        assert adapter.search.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.stop()


def _make_config(**overrides) -> SurfacingConfig:
    defaults = {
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
        "cache_ttl_seconds": 60.0,
        # #352 part 2: default off in tests so the cleanup loop's new
        # retention branch only fires when a test opts in. Production
        # default is 30 days (set in SurfacingConfig).
        "query_retention_days": 0,
        # #584: same convention — default the row-deletion retention off in
        # tests so it only fires when a test opts in. Production default is
        # 90 days (set in SurfacingConfig).
        "stats_retention_days": 0,
    }
    defaults.update(overrides)
    return SurfacingConfig(**defaults)


def _make_mcp_adapter(
    results: list[FakeSearchResult] | None = None,
    *,
    hints: list[str] | None = None,
    outcome: str | None = None,
):
    """Build a mock McpClientSearchAdapter that returns the given results.

    ``outcome`` defaults to ``"ok"`` when results are non-empty and
    ``"empty_results"`` when they are — the two fall-through paths that
    keep the existing engine flow intact (#295). Pass it explicitly to
    drive the new failure-outcome dispatch (``no_session``,
    ``transport_error``, ``call_error``, ``empty_content``).
    """
    res_list = results or []
    if outcome is None:
        outcome = "ok" if res_list else "empty_results"
    adapter = AsyncMock()
    adapter.search = AsyncMock(return_value=(res_list, hints or [], outcome))
    return adapter


def _make_compose_adapter(retrieved, *, pinned=(), score_scale=None, reranker=None):
    """Build an adapter the engine drives through its compose branch.

    The engine only prefers compose when ``capabilities`` is a real
    :class:`LtmCapabilities` advertising schema >= 2 (an ``AsyncMock``'s
    auto-generated attribute fails that ``isinstance`` check, which is why the
    default ``_make_mcp_adapter`` exercises the ``search`` path). ``search`` is
    wired to explode so a test proves the compose leg actually ran.
    """
    from memtomem_stm.surfacing.mcp_client import ContextComposeResult, LtmCapabilities

    adapter = AsyncMock()
    adapter.capabilities = LtmCapabilities(context_compose_schema=4)
    adapter.context_compose = AsyncMock(
        return_value=ContextComposeResult(
            tuple(pinned), tuple(retrieved), (), (), score_scale, reranker
        )
    )
    adapter.search = AsyncMock(
        side_effect=AssertionError("compose path must not fall back to search")
    )
    return adapter


def _remote_result(content, score, *, source="memory.md", score_scale=None, reranker=None):
    from memtomem_stm.surfacing.mcp_client import RemoteSearchResult

    return RemoteSearchResult(
        content, score, source=source, score_scale=score_scale, reranker=reranker
    )


LONG_RESPONSE = "x" * 200  # above min_response_chars=10

# Arguments that produce a valid query for ContextExtractor
VALID_ARGS = {"path": "src/app.py", "_context_query": "Flask web framework architecture"}


# ── Tests ────────────────────────────────────────────────────────────────


class TestSurfacingBasic:
    async def test_normal_surfacing_injects_memories(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="Flask chosen"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(results),
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "Relevant Memories" in output
        assert "Flask chosen" in output

    async def test_empty_results_returns_original(self):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([]),
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert output == LONG_RESPONSE

    async def test_no_feedback_prompt_without_tracker(self):
        # With no feedback tracker (mms-hook path / feedback-disabled server),
        # the engine must not advertise a surfacing_id / stm_surfacing_feedback
        # prompt — the event was never recorded, so the ID is unresolvable.
        results = [FakeSearchResult(chunk=FakeChunk(content="Flask chosen"), score=0.5)]
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=_make_mcp_adapter(results))
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "Flask chosen" in output
        assert "stm_surfacing_feedback" not in output
        assert "surfacing_id" not in output

    async def test_disabled_returns_original(self):
        engine = SurfacingEngine(
            config=_make_config(enabled=False),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(FakeChunk(), 0.9)]),
        )
        output = await engine.surface("gh", "tool", {}, LONG_RESPONSE)
        assert output == LONG_RESPONSE

    async def test_undisplayable_id_memory_still_surfaces_and_dedups(self):
        """A memory whose ID fails the formatter's display gate renders as an
        id-less bullet — it still reached the agent, so the injection must not
        be dropped and the ID must stay committed to session dedup (the
        substring-probe manifest treated it as undelivered: block dropped when
        alone, re-surfaced forever when mixed)."""
        results = [FakeSearchResult(chunk=FakeChunk(id="!bad id", content="odd-id hit"), score=0.5)]
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=_make_mcp_adapter(results))
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "Relevant Memories" in output
        assert "odd-id hit" in output
        assert "`!bad id`" not in output  # display gate still applies
        assert "!bad id" in engine._surfaced_ids  # dedup committed, not popped back


class TestExplicitContextQueryKwarg:
    """``surface(context_query=...)`` threads through to the LTM query.

    Behavioral pin — the proxy forwards the agent-provided ``_context_query``
    via this kwarg instead of leaving it in ``arguments``. The query reaching
    ``adapter.search`` must be the explicit value, not the heuristic.
    """

    async def test_explicit_kwarg_drives_adapter_search_query(self):
        adapter = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.5)])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        await engine.surface(
            "gh",
            "read_file",
            {"path": "/unrelated/path.py"},
            LONG_RESPONSE,
            context_query="find authentication code",
        )
        assert adapter.search.await_args is not None
        kwargs = adapter.search.await_args.kwargs
        assert kwargs["query"] == "find authentication code"

    async def test_explicit_kwarg_wins_over_legacy_in_arguments(self):
        adapter = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.5)])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        await engine.surface(
            "gh",
            "read_file",
            {"path": "/x.py", "_context_query": "loser"},
            LONG_RESPONSE,
            context_query="winner explicit query",
        )
        assert adapter.search.await_args.kwargs["query"] == "winner explicit query"

    async def test_per_tool_template_still_wins_over_kwarg(self):
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        adapter = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.5)])
        engine = SurfacingEngine(
            config=_make_config(
                context_tools={
                    "read_file": ToolSurfacingConfig(query_template="file path {arg.path}")
                }
            ),
            mcp_adapter=adapter,
        )
        await engine.surface(
            "gh",
            "read_file",
            {"path": "/src/main.py"},
            LONG_RESPONSE,
            context_query="ignored because template wins",
        )
        assert adapter.search.await_args.kwargs["query"] == "file path /src/main.py"


class TestSurfacingGating:
    async def test_short_response_skipped(self):
        engine = SurfacingEngine(
            config=_make_config(min_response_chars=1000),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(FakeChunk(), 0.9)]),
        )
        output = await engine.surface("gh", "tool", {}, "short")
        assert output == "short"

    async def test_explicit_context_query_bypasses_short_response_gate(self):
        """docs/surfacing.md pin (#676): an explicit agent query is an
        intentional retrieval, so it surfaces even when the response is below
        ``min_response_chars``. Per-tool templates and heuristics do NOT get
        this bypass — the gate runs before query extraction."""
        adapter = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.9)])
        engine = SurfacingEngine(config=_make_config(min_response_chars=1000), mcp_adapter=adapter)
        output = await engine.surface(
            "gh", "tool", {}, "short", context_query="find authentication code"
        )
        assert "hit" in output
        assert adapter.search.await_args.kwargs["query"] == "find authentication code"

    async def test_query_template_does_not_bypass_short_response_gate(self):
        """The counterpart pin: a per-tool ``query_template`` is resolved during
        extraction, which runs AFTER the response-size gate, so it cannot rescue
        a short response the way an explicit ``context_query`` does. The LTM
        search must never be reached (gate skips first). A regression that moved
        extraction ahead of the gate would surface here and fail this test.

        The template ``"file path {arg.path}"`` renders to three tokens so it
        clears ``min_query_tokens`` — the control test below proves it DOES
        reach ``adapter.search`` on a long response, so the short-response skip
        here is attributable to the size gate, not to token-floor validation."""
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        cfg = _make_config(
            min_response_chars=1000,
            context_tools={"read_file": ToolSurfacingConfig(query_template="file path {arg.path}")},
        )
        adapter = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.9)])
        engine = SurfacingEngine(config=cfg, mcp_adapter=adapter)
        output = await engine.surface("gh", "read_file", {"path": "/x.py"}, "short")
        assert output == "short"
        adapter.search.assert_not_awaited()

        # Control: the SAME template on a long-enough response DOES reach search,
        # proving the query is valid and the skip above was the size gate alone.
        adapter2 = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.9)])
        engine2 = SurfacingEngine(config=cfg, mcp_adapter=adapter2)
        output2 = await engine2.surface("gh", "read_file", {"path": "/x.py"}, "x" * 1000)
        assert "hit" in output2
        assert adapter2.search.await_args.kwargs["query"] == "file path /x.py"

    async def test_source_response_chars_drives_short_response_gate(self):
        """docs/surfacing.md pin (#676): the gate measures the pre-compression
        upstream size when the proxy provides it, not the (possibly heavily
        compressed) text handed to the engine — in both directions."""
        adapter = _make_mcp_adapter([FakeSearchResult(FakeChunk(content="hit"), 0.9)])
        engine = SurfacingEngine(config=_make_config(min_response_chars=1000), mcp_adapter=adapter)
        # Large upstream compressed to a short text → still surfaces.
        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, "short", source_response_chars=5000
        )
        assert "hit" in output
        # Small upstream behind a long engine text → still skipped.
        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, source_response_chars=5
        )
        assert output == LONG_RESPONSE

    async def test_write_tool_skipped(self):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(FakeChunk(), 0.9)]),
        )
        output = await engine.surface(
            "fs", "write_file", {"path": "x", "_context_query": "test"}, LONG_RESPONSE
        )
        assert output == LONG_RESPONSE

    async def test_delete_tool_skipped(self):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(FakeChunk(), 0.9)]),
        )
        output = await engine.surface(
            "fs", "delete_file", {"path": "x", "_context_query": "test"}, LONG_RESPONSE
        )
        assert output == LONG_RESPONSE


class TestSurfacingScoreFilter:
    async def test_below_min_score_filtered(self):
        results = [FakeSearchResult(chunk=FakeChunk(), score=0.01)]
        engine = SurfacingEngine(
            config=_make_config(min_score=0.02),
            mcp_adapter=_make_mcp_adapter(results),
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert output == LONG_RESPONSE  # filtered, no injection

    async def test_at_min_score_included(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="exactly at threshold"), score=0.02)]
        engine = SurfacingEngine(
            config=_make_config(min_score=0.02),
            mcp_adapter=_make_mcp_adapter(results),
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "exactly at threshold" in output

    async def test_max_results_limit(self):
        results = [
            FakeSearchResult(chunk=FakeChunk(content=f"result-{i}"), score=0.5 - i * 0.01)
            for i in range(10)
        ]
        engine = SurfacingEngine(
            config=_make_config(max_results=2),
            mcp_adapter=_make_mcp_adapter(results),
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "result-0" in output
        assert "result-1" in output
        assert "result-5" not in output


class TestSurfacingCircuitBreaker:
    async def test_circuit_breaker_opens_after_failures(self):
        failing_adapter = AsyncMock()
        failing_adapter.search = AsyncMock(side_effect=RuntimeError("boom"))

        engine = SurfacingEngine(
            config=_make_config(circuit_max_failures=2, circuit_reset_seconds=60),
            mcp_adapter=failing_adapter,
        )

        # First 2 failures should still return original (caught by except)
        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.surface("gh", "read_file", {"path": "y"}, LONG_RESPONSE)

        # Circuit should now be open — adapter.search NOT called
        failing_adapter.search.reset_mock()
        output = await engine.surface("gh", "read_file", {"path": "z"}, LONG_RESPONSE)
        assert output == LONG_RESPONSE
        failing_adapter.search.assert_not_called()


class TestSurfacingTimeout:
    async def test_timeout_returns_original(self):
        async def slow_search(*args, **kwargs):
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = AsyncMock()
        adapter.search = slow_search

        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.1),
            mcp_adapter=adapter,
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert output == LONG_RESPONSE

    async def test_timeout_records_circuit_breaker_failure(self):
        # A hung LTM times out (not errors); it must still count as a breaker
        # failure, otherwise the breaker never opens and every call pays the
        # full timeout indefinitely (#579).
        async def slow_search(*args, **kwargs):
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = AsyncMock()
        adapter.search = slow_search

        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
        )
        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert engine._circuit_breaker.failure_count == 1

    async def test_circuit_breaker_opens_after_repeated_timeouts(self):
        # Mirror TestSurfacingCircuitBreaker for a *hung* dependency: repeated
        # timeouts must open the breaker so surfacing is skipped rather than
        # taxed forever (#579).
        call_count = 0

        async def slow_search(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = AsyncMock()
        adapter.search = slow_search

        engine = SurfacingEngine(
            config=_make_config(
                circuit_max_failures=2, circuit_reset_seconds=60, timeout_seconds=0.05
            ),
            mcp_adapter=adapter,
        )

        # First 2 timeouts still return original (caught by except) and open the breaker.
        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.surface("gh", "read_file", {"path": "y"}, LONG_RESPONSE)
        assert call_count == 2

        # Circuit now open — the third call skips surfacing without touching the adapter.
        output = await engine.surface("gh", "read_file", {"path": "z"}, LONG_RESPONSE)
        assert output == LONG_RESPONSE
        assert call_count == 2


class TestSurfacingDeadline:
    """``deadline_monotonic`` — a deadline-bounded caller capping this call's abort point.

    The daemon's client gives up after ``hook.daemon_timeout_seconds``; without a
    propagated deadline it cancels ``surface()`` from outside, which skips the
    fault/log/breaker bookkeeping that only the internal TimeoutError path does
    (#719). The deadline is absolute so the engine's own pre-timeout work debits
    the engine's window, and a lost abort race is booked by the CancelledError
    path instead of relying on the caller's response margin to prevent it (#720).
    """

    async def test_deadline_below_config_shortens_the_attempt(self):
        # The engine must abort at the caller's deadline, not run to the
        # (much larger) configured ceiling.
        async def slow_search(*args, **kwargs):
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = AsyncMock()
        adapter.search = slow_search

        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=adapter,
        )
        started = time.monotonic()
        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=started + 0.05
        )
        elapsed = time.monotonic() - started

        assert output == LONG_RESPONSE
        # The ceiling is 600x the window, so one absolute bound already tells the
        # two apart — an abort at the ceiling would take ~30s.
        assert elapsed < 1.0

    async def test_deadline_abort_still_counts_toward_the_breaker(self):
        # The whole point of propagating the deadline instead of cancelling from
        # outside: the timeout stays *inside* surface(), so #579's bookkeeping
        # (fault + breaker) still runs and the breaker eventually opens.
        async def slow_search(*args, **kwargs):
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = AsyncMock()
        adapter.search = slow_search

        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=adapter,
        )
        await engine.surface(
            "gh",
            "read_file",
            VALID_ARGS,
            LONG_RESPONSE,
            deadline_monotonic=time.monotonic() + 0.05,
        )
        assert engine._circuit_breaker.failure_count == 1

    async def test_deadline_never_raises_the_configured_ceiling(self):
        # An over-generous deadline must not extend timeout_seconds — the
        # operator ceiling stays authoritative.
        async def slow_search(*args, **kwargs):
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = AsyncMock()
        adapter.search = slow_search

        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
        )
        started = time.monotonic()
        await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=started + 30.0
        )
        elapsed = time.monotonic() - started

        assert elapsed < 1.0
        assert engine._circuit_breaker.failure_count == 1

    @pytest.mark.parametrize("deadline", [None, 0.0, -1.0, float("nan"), float("inf")])
    async def test_unusable_deadline_falls_back_to_the_configured_timeout(self, deadline):
        # A non-positive/non-finite deadline is a caller bug, not elapsed time
        # (time.monotonic() readings are positive and finite). It must not
        # become an instant timeout: that would persist a fault and open the
        # breaker on a *healthy* LTM.
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=7.0),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(chunk=FakeChunk(), score=0.5)]),
        )
        assert engine._effective_timeout(deadline) == 7.0

        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=deadline
        )
        assert "Relevant Memories" in output
        assert engine._circuit_breaker.failure_count == 0

    @staticmethod
    def _hangs_unwinding(entered: asyncio.Event, cancel_started: asyncio.Event):
        """Adapter whose cancellation outlives whoever cancelled it — a stdio
        LTM child that is slow to give up.

        ``entered`` fires once the LTM call is genuinely in flight, so a test
        cancelling "inside the window" cannot instead be cancelling before the
        attempt started — a pass for the wrong reason. ``cancel_started`` fires
        the instant the adapter is cancelled, pinning *when* the abort began
        independently of when the caller learned about it.
        """

        async def search(*args, **kwargs):
            entered.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancel_started.set()
                await asyncio.sleep(10)  # unwind outlives the canceller
                raise

        return search

    async def test_slow_unwind_does_not_delay_the_timeout_booking(self):
        # #720 acceptance: an adapter whose cancellation outlives the caller's
        # backstop must not be able to make the engine miss its own abort. The
        # operation is shielded, so the engine's TimeoutError — and the fault
        # row, log, and breaker increment with it — lands the moment its timer
        # fires, while the adapter is still unwinding. Awaiting that unwind was
        # what let a caller's backstop cancel surface() from outside first and
        # skip the bookkeeping entirely.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        entered = asyncio.Event()
        cancel_started = asyncio.Event()
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=self._hangs_unwinding(entered, cancel_started))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=adapter,
            observability=obs,
        )

        started = time.monotonic()
        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=started + 0.05
        )
        elapsed = time.monotonic() - started

        assert output == LONG_RESPONSE
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}
        assert engine._circuit_breaker.failure_count == 1
        # Booked without waiting on the adapter's 10s unwind at all.
        assert elapsed < 1.0
        await asyncio.sleep(0)  # hand the abandoned operation a turn
        assert cancel_started.is_set()  # it was cancelled, not left running

    async def test_a_backstop_cannot_beat_the_engines_own_timer(self):
        # The daemon wraps surface() in `asyncio.timeout_at` a response margin
        # behind the engine's deadline (#719). The engine must reach its own
        # abort first, so the call returns a booked, well-formed empty result
        # rather than blowing up the caller's scope — even when the adapter's
        # unwind outlives the backstop.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        entered = asyncio.Event()
        cancel_started = asyncio.Event()
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=self._hangs_unwinding(entered, cancel_started))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=adapter,
            observability=obs,
        )

        async with asyncio.timeout(0.3):  # stands in for the daemon backstop
            output = await engine.surface(
                "gh",
                "read_file",
                VALID_ARGS,
                LONG_RESPONSE,
                deadline_monotonic=time.monotonic() + 0.05,
            )

        assert output == LONG_RESPONSE
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}
        assert engine._circuit_breaker.failure_count == 1

    # ``None`` covers the cold in-process path, which has no deadline at all.
    @pytest.mark.parametrize("deadline_offset", [None, 30.0], ids=["no_deadline", "far_deadline"])
    async def test_timeout_at_the_config_ceiling_books(self, deadline_offset):
        # The window can end at the configured ceiling rather than the caller's
        # deadline, and that abort is just as much a timeout — the attempt blew
        # the window it was given.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        deadline = None if deadline_offset is None else time.monotonic() + deadline_offset
        entered = asyncio.Event()
        cancel_started = asyncio.Event()
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=self._hangs_unwinding(entered, cancel_started))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),  # ceiling binds, not the deadline
            mcp_adapter=adapter,
            observability=obs,
        )

        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=deadline
        )

        assert output == LONG_RESPONSE
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}
        assert engine._circuit_breaker.failure_count == 1

    async def test_cancelling_the_call_mid_unwind_books_nothing(self):
        # The reverse of the acceptance test: an external cancellation arrives
        # first, inside the window, and the adapter's unwind survives past the
        # point the engine's own timer would have fired. Neither elapsed time
        # nor the timeout's own expiry flag can tell that apart from a real
        # timeout — both read as "expired" and would charge a healthy LTM.
        # Shielding the operation makes it structural: a CancelledError here is
        # always someone cancelling *us*, never our own timer.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        entered = asyncio.Event()
        cancel_started = asyncio.Event()
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=self._hangs_unwinding(entered, cancel_started))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
            observability=obs,
        )

        task = asyncio.create_task(
            engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=None)
        )
        await asyncio.wait_for(entered.wait(), timeout=5.0)  # in flight, inside the window
        task.cancel()  # a real cancellation, requested while still healthy
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancel_started.is_set()  # the adapter really was aborted mid-call
        await asyncio.sleep(0.1)  # past the point the engine's timer would have fired

        assert obs.snapshot()["outcomes"] == {}
        assert engine._circuit_breaker.failure_count == 0

    async def test_starved_loop_does_not_charge_an_unrelated_cancellation(self):
        # The mirror of test_starvation_past_both_deadlines_still_books: here
        # the cancellation was requested while the attempt was healthy and only
        # *delivered* past the window, because the loop stalled. The wakeup was
        # queued before this call's timer came due, so the timer never fires
        # first and nothing books — where reading elapsed time off the clock
        # would charge a healthy LTM a breaker failure.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        entered = asyncio.Event()
        cancel_started = asyncio.Event()
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=self._hangs_unwinding(entered, cancel_started))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
            observability=obs,
        )

        task = asyncio.create_task(
            engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=None)
        )
        await asyncio.wait_for(entered.wait(), timeout=5.0)  # in flight, inside the window
        task.cancel()  # a real cancellation, requested while still healthy
        time.sleep(0.15)  # starve the loop well past the 0.05s window
        with pytest.raises(asyncio.CancelledError):
            await task

        assert obs.snapshot()["outcomes"] == {}
        assert engine._circuit_breaker.failure_count == 0

    async def test_starvation_past_both_deadlines_still_books(self):
        # The mirror case, and the one that makes the booking flag load-bearing:
        # the loop stalls past the engine's timer AND the caller's backstop, so
        # both come due on the same iteration. The engine's timer is scheduled
        # first and so runs first, but it can only *schedule* surface() to
        # resume — the backstop's callback then cancels surface() before that
        # resume happens, and the engine learns of its own timeout as a
        # CancelledError. Reading the clock, the deadline, or a timeout scope's
        # expiry here all skip the bookkeeping, which is the #719/#720 gap.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        entered = asyncio.Event()
        cancel_started = asyncio.Event()
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=self._hangs_unwinding(entered, cancel_started))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),  # the engine's timer
            mcp_adapter=adapter,
            observability=obs,
        )

        async def admitted() -> str:
            async with asyncio.timeout(0.1):  # the daemon's backstop, scheduled later
                return await engine.surface(
                    "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=None
                )

        task = asyncio.create_task(admitted())
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        time.sleep(0.2)  # stall past BOTH timers
        output = await task

        assert output == LONG_RESPONSE  # the engine's own timeout won, and fail-open
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}
        assert engine._circuit_breaker.failure_count == 1

    async def test_a_finished_operation_is_not_booked_by_a_timer_in_the_same_batch(
        self, monkeypatch
    ):
        # A shield resolves its wrapper from a queued callback, so there is one
        # loop batch where the operation is done but the wrapper is not. A timer
        # firing in exactly that batch must not book: the LTM answered inside
        # its window, and charging it would open the breaker on a healthy one.
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=_make_mcp_adapter(),
        )
        loop = asyncio.get_running_loop()
        fire: dict[str, Any] = {}
        real_call_later = loop.call_later

        def spy_call_later(delay, callback, *args):
            fire["callback"] = callback
            return real_call_later(delay, callback, *args)

        monkeypatch.setattr(loop, "call_later", spy_call_later)

        async def answers() -> str:
            return "answered in time"

        task = asyncio.create_task(engine._run_within(answers(), 30.0, _TimerScope(seconds=30.0)))
        await asyncio.sleep(0)  # arm the timer, suspend on the shield
        await asyncio.sleep(0)  # the operation finishes; the wrapper is only queued to resolve
        fire["callback"]()  # the timer, landing in exactly that batch

        assert await task == "answered in time"

    async def test_stop_does_not_abort_the_cleanup_it_is_draining(self):
        # `_abandon` already cancelled these; what they are doing now IS the
        # cleanup that cancellation asked for (the adapter marks its session
        # for lazy reconnect, locks unwind). Cancelling a second time in stop()
        # lands inside that cleanup and kills it — the opposite of draining.
        # An unwind that merely absorbs repeated cancellation would hide this,
        # so this one awaits normally, the way real cleanup does.
        cleanup_started = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def cleans_up_on_cancel(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cleanup_started.set()
                await asyncio.sleep(0.05)  # cleanup that yields, e.g. an async close
                cleaned_up.set()
                raise

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=cleans_up_on_cancel)
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
        )

        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=None)
        assert engine._abandoned_ops

        # Wait for the cleanup to actually be in flight. Without this the test
        # is worthless: a re-cancel delivered before the task has been stepped
        # at all collapses into the first one and the cleanup survives anyway,
        # so the bug would go unseen. In the daemon plenty of turns pass here —
        # the response is written long before stop() runs.
        await asyncio.wait_for(cleanup_started.wait(), timeout=5.0)
        await engine.stop()

        assert cleaned_up.is_set()  # the drain let it finish, rather than cutting it short
        assert not engine._abandoned_ops

    async def test_abandoned_operations_do_not_accumulate_without_bound(self):
        # Each timed-out attempt against an LTM that never lets go leaves an
        # operation behind, still holding what it holds. The breaker throttles
        # that but cannot stop it — every reset admits another probe — so the
        # engine declines new attempts once enough are outstanding, rather than
        # evicting references to operations that are still running.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        async def never_lets_go(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(10)  # unwind that outlives everything
                raise

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=never_lets_go)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.02, circuit_max_failures=1000),
            mcp_adapter=adapter,
            observability=obs,
        )

        # Distinct queries per call: a repeated one would queue behind the
        # first attempt's per-key lock and be cancelled there, never reaching
        # the adapter — so it would never leave an operation behind and the
        # pile-up this guards against would not appear.
        for i in range(engine_module._MAX_ABANDONED_OPS + 3):
            await engine.surface(
                "gh",
                "read_file",
                {
                    "path": f"src/app{i}.py",
                    "_context_query": f"distinct Flask routing architecture {i}",
                },
                LONG_RESPONSE,
                deadline_monotonic=None,
            )

        assert len(engine._abandoned_ops) == engine_module._MAX_ABANDONED_OPS
        outcomes = obs.snapshot()
        assert outcomes["skip_reasons"]["read_file"]["ltm_draining"] == 3
        # The declined calls are not charged as LTM timeouts.
        assert (
            outcomes["outcomes"]["read_file"]["error_timeout"] == engine_module._MAX_ABANDONED_OPS
        )

    async def test_a_burst_overshoots_but_nothing_starts_after_it(self):
        # The bound counts operations known to be stuck, so a burst already in
        # flight when the LTM wedges can exceed it — every one of them read the
        # count before any had timed out. What must hold is that the pile stops
        # growing: once they land, further attempts are refused. Reserving per
        # attempt instead would cap this hard, but nothing at admission knows
        # which attempts get stuck, so it would cap healthy concurrency too.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        async def never_lets_go(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(10)
                raise

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=never_lets_go)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05, circuit_max_failures=1000),
            mcp_adapter=adapter,
            observability=obs,
        )

        burst = engine_module._MAX_ABANDONED_OPS + 4
        await asyncio.gather(
            *(
                engine.surface(
                    "gh",
                    "read_file",
                    {"path": f"src/app{i}.py", "_context_query": f"burst Flask routing query {i}"},
                    LONG_RESPONSE,
                    deadline_monotonic=None,
                )
                for i in range(burst)
            )
        )
        assert len(engine._abandoned_ops) == burst  # the overshoot, acknowledged
        assert obs.snapshot()["skip_reasons"].get("read_file", {}).get("ltm_draining") is None

        # Nothing new starts while they are stuck.
        adapter.search.reset_mock()
        for i in range(3):
            await engine.surface(
                "gh",
                "read_file",
                {"path": f"src/late{i}.py", "_context_query": f"later Flask routing query {i}"},
                LONG_RESPONSE,
                deadline_monotonic=None,
            )
        assert len(engine._abandoned_ops) == burst  # no growth
        adapter.search.assert_not_awaited()
        assert obs.snapshot()["skip_reasons"]["read_file"]["ltm_draining"] == 3

    async def test_a_refusal_does_not_spend_a_rate_limit_slot(self):
        # The cap counts *attempts* because an attempt has already spent LTM
        # resources — the gate's own contract. A call turned away before
        # starting any work has not made an attempt, so keeping its eagerly
        # claimed slot would let a run of refusals exhaust the budget and go on
        # blocking surfacing after the LTM recovers.
        release = asyncio.Event()

        async def wedges_until_released(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await release.wait()
                raise

        adapter = _make_mcp_adapter([FakeSearchResult(chunk=FakeChunk(content="hit"), score=0.9)])
        wedged = AsyncMock(side_effect=wedges_until_released)
        healthy = adapter.search
        adapter.search = wedged
        # 4 wedged attempts + 3 refusals + 1 recovered call = 8 without the
        # release, but only 5 real attempts with it.
        engine = SurfacingEngine(
            config=_make_config(
                timeout_seconds=0.05, circuit_max_failures=1000, max_surfacings_per_minute=6
            ),
            mcp_adapter=adapter,
        )

        for i in range(engine_module._MAX_ABANDONED_OPS):
            await engine.surface(
                "gh",
                "read_file",
                {"path": f"src/w{i}.py", "_context_query": f"wedge Flask routing query {i}"},
                LONG_RESPONSE,
                deadline_monotonic=None,
            )
        for i in range(3):
            await engine.surface(
                "gh",
                "read_file",
                {"path": f"src/r{i}.py", "_context_query": f"refused Flask routing query {i}"},
                LONG_RESPONSE,
                deadline_monotonic=None,
            )
        assert len(engine._abandoned_ops) == engine_module._MAX_ABANDONED_OPS

        # Let the stuck unwinds finish, so admission reopens.
        release.set()
        await asyncio.wait(set(engine._abandoned_ops), timeout=5.0)
        assert not engine._abandoned_ops

        adapter.search = healthy
        out = await engine.surface(
            "gh",
            "read_file",
            {"path": "src/ok.py", "_context_query": "recovered Flask routing query"},
            LONG_RESPONSE,
            deadline_monotonic=None,
        )
        # The refusals gave their slots back, so the budget still has room.
        assert "Relevant Memories" in out

    async def test_a_window_consumed_by_pre_work_does_not_spend_a_rate_limit_slot(self):
        # The window-fully-consumed branch books a timeout but starts no LTM
        # work — by the rate limiter's own definition ("an attempt has already
        # spent LTM/MCP resources") it is not an attempt, so it refunds its
        # claim exactly like an ltm_draining refusal. Keeping the slot would
        # let a run of too-tight deadlines exhaust the budget and go on
        # rate-limiting the LTM after the deadlines recover. The timeout and
        # breaker booking still stand: real time did pass.
        adapter = _make_mcp_adapter([FakeSearchResult(chunk=FakeChunk(content="hit"), score=0.9)])
        engine = SurfacingEngine(
            config=_make_config(
                timeout_seconds=30.0, circuit_max_failures=1000, max_surfacings_per_minute=3
            ),
            mcp_adapter=adapter,
        )
        engine._maybe_cleanup_expired = lambda: time.sleep(0.05)  # stand-in pre-work

        for i in range(3):  # would exhaust the 3-per-minute budget if kept
            await engine.surface(
                "gh",
                "read_file",
                {"path": f"src/p{i}.py", "_context_query": f"prework Flask routing query {i}"},
                LONG_RESPONSE,
                deadline_monotonic=time.monotonic() + 0.01,
            )
        assert engine._circuit_breaker.failure_count == 3  # still booked as timeouts

        # A healthy call (no deadline pressure) still has budget: the consumed
        # windows gave their slots back.
        out = await engine.surface(
            "gh",
            "read_file",
            {"path": "src/ok.py", "_context_query": "recovered healthy Django ORM query"},
            LONG_RESPONSE,
            deadline_monotonic=None,
        )
        assert "Relevant Memories" in out

    async def test_draining_warns_once_per_episode(self, caplog):
        # ltm_draining has no natural throttle behind it: a refusal records
        # neither breaker success nor failure, so once the breaker's reset
        # window elapses every eligible call reaches admission, is refused,
        # and would warn — at call rate, for as long as the LTM stays wedged.
        # The warning is therefore latched to the first refusal of a draining
        # episode and re-armed by the next admission. The skip counter and
        # fault row stay per-call (like ``circuit_open``): they ARE the count.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        release = asyncio.Event()

        async def wedges_until_released(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await release.wait()
                raise

        adapter = _make_mcp_adapter()
        wedged = AsyncMock(side_effect=wedges_until_released)
        healthy = adapter.search
        adapter.search = wedged
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05, circuit_max_failures=1000),
            mcp_adapter=adapter,
            observability=obs,
        )

        def draining_warnings() -> list[logging.LogRecord]:
            return [
                r
                for r in caplog.records
                if r.levelno == logging.WARNING and "still unwinding" in r.getMessage()
            ]

        with caplog.at_level(logging.DEBUG, logger="memtomem_stm.surfacing.engine"):
            for i in range(engine_module._MAX_ABANDONED_OPS):
                await engine.surface(
                    "gh",
                    "read_file",
                    {"path": f"src/w{i}.py", "_context_query": f"wedge Flask routing query {i}"},
                    LONG_RESPONSE,
                    deadline_monotonic=None,
                )
            for i in range(3):
                await engine.surface(
                    "gh",
                    "read_file",
                    {"path": f"src/r{i}.py", "_context_query": f"refused Flask routing query {i}"},
                    LONG_RESPONSE,
                    deadline_monotonic=None,
                )
            # Three refusals, one warning — but every refusal is still counted.
            assert len(draining_warnings()) == 1
            assert obs.snapshot()["skip_reasons"]["read_file"]["ltm_draining"] == 3

            # Drain the pile and let one call be admitted: the episode is over.
            release.set()
            await asyncio.wait(set(engine._abandoned_ops), timeout=5.0)
            assert not engine._abandoned_ops
            adapter.search = healthy
            await engine.surface(
                "gh",
                "read_file",
                {"path": "src/ok.py", "_context_query": "recovered Flask routing query"},
                LONG_RESPONSE,
                deadline_monotonic=None,
            )

            # A second wedge is a new episode and earns its own warning.
            release.clear()
            adapter.search = wedged
            for i in range(engine_module._MAX_ABANDONED_OPS):
                await engine.surface(
                    "gh",
                    "read_file",
                    {"path": f"src/w2{i}.py", "_context_query": f"rewedged Django ORM query {i}"},
                    LONG_RESPONSE,
                    deadline_monotonic=None,
                )
            await engine.surface(
                "gh",
                "read_file",
                {"path": "src/r2.py", "_context_query": "rewedged refused Django ORM query"},
                LONG_RESPONSE,
                deadline_monotonic=None,
            )
            assert len(draining_warnings()) == 2
            assert obs.snapshot()["skip_reasons"]["read_file"]["ltm_draining"] == 4

        release.set()  # let the second pile unwind before the loop closes
        await asyncio.wait(set(engine._abandoned_ops), timeout=5.0)

    async def test_draining_does_not_refuse_cache_hits(self):
        # The gate belongs on the path that starts LTM work, not at the top of
        # surface(). A cache hit needs no LTM at all, so stuck unwinds must not
        # disable it — and eligibility classifications (no_query, gate
        # rejections) must keep their own names rather than becoming
        # ltm_draining.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        hit_args = {"path": "src/cached.py", "_context_query": "cached Flask routing architecture"}

        async def answers_then_wedges(*args, **kwargs):
            if not wedge["armed"]:
                return [FakeSearchResult(chunk=FakeChunk(content="hit"), score=0.9)], [], "ok"
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(10)
                raise

        wedge = {"armed": False}
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=answers_then_wedges)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05, circuit_max_failures=1000),
            mcp_adapter=adapter,
            observability=obs,
        )

        # Populate the cache for this key while the LTM is healthy.
        assert "Relevant Memories" in await engine.surface(
            "gh", "read_file", hit_args, LONG_RESPONSE, deadline_monotonic=None
        )

        # Now wedge it and burn the whole admission budget on other keys.
        wedge["armed"] = True
        for i in range(engine_module._MAX_ABANDONED_OPS):
            await engine.surface(
                "gh",
                "read_file",
                {
                    "path": f"src/other{i}.py",
                    "_context_query": f"other Flask routing architecture {i}",
                },
                LONG_RESPONSE,
                deadline_monotonic=None,
            )

        # The cached key still surfaces: it never touches the LTM.
        assert "Relevant Memories" in await engine.surface(
            "gh", "read_file", hit_args, LONG_RESPONSE, deadline_monotonic=None
        )
        # And an ineligible call keeps its own classification rather than
        # being relabelled by the gate.
        await engine.surface("gh", "read_file", {}, LONG_RESPONSE)
        assert obs.snapshot()["skip_reasons"]["read_file"].get("no_query") == 1
        assert obs.snapshot()["skip_reasons"]["read_file"].get("ltm_draining") is None

    async def test_stop_is_not_held_open_by_a_cancellation_resistant_unwind(self, monkeypatch):
        # `_run_within` abandons the LTM operation precisely because its unwind
        # is not known to be bounded. stop() therefore must not wait on it the
        # way it waits on webhooks: the daemon calls stop() before the adapter's
        # own bounded teardown, so one unwind that ignores cancellation would
        # hold shutdown open indefinitely.
        monkeypatch.setattr(engine_module, "_ABANDONED_DRAIN_SECONDS", 0.05)

        async def resists_cancellation(*args, **kwargs):
            # Absorbs repeated cancellation for far longer than the drain
            # allows, then gives up — an unwind that never finished at all
            # would wedge the test loop's own teardown rather than stop().
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                deadline = time.monotonic() + 0.4
                while time.monotonic() < deadline:
                    try:
                        await asyncio.sleep(0.02)
                    except asyncio.CancelledError:
                        pass  # a stubborn unwind, ignoring what it is told
                raise

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=resists_cancellation)
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
        )

        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=None)
        assert engine._abandoned_ops  # parked, still unwinding

        started = time.monotonic()
        await engine.stop()
        elapsed = time.monotonic() - started

        # Bounded by the drain, and well short of the 0.4s the unwind resists.
        assert elapsed < 0.3
        # Still referenced: giving up waiting is not the same as it having
        # finished, and the set is what keeps it from being collected
        # mid-unwind. It retires itself once it genuinely ends.
        assert engine._abandoned_ops
        straggler = next(iter(engine._abandoned_ops))
        assert not straggler.done()
        await asyncio.wait({straggler}, timeout=2.0)
        assert not engine._abandoned_ops

    async def test_cancellation_inside_the_window_books_nothing(self):
        # A cancellation while the LTM is still inside its window is a real one
        # (daemon shutdown, client gone) — not a timeout. Booking it would
        # count breaker failures against a healthy LTM.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        async def slow_search(*args, **kwargs):
            await asyncio.sleep(10)
            return [], [], "empty_results"

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=slow_search)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=adapter,
            observability=obs,
        )

        task = asyncio.create_task(
            engine.surface(
                "gh",
                "read_file",
                VALID_ARGS,
                LONG_RESPONSE,
                deadline_monotonic=time.monotonic() + 30.0,
            )
        )
        await asyncio.sleep(0.05)  # let it reach the adapter await
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert obs.snapshot()["outcomes"] == {}
        assert engine._circuit_breaker.failure_count == 0

    async def test_pre_timeout_work_debits_the_engines_window(self, monkeypatch):
        # #720 race source 1: the window is derived *after* the gate, query
        # extraction, and privacy scan, so pre-timeout work shrinks the LTM
        # attempt instead of pushing the abort past the caller's margin. Assert
        # on the window actually opened rather than on elapsed wall clock: a
        # relative budget captured before the pre-work would hand over the full
        # 0.5s, the absolute deadline hands over what is left.
        captured: list[float] = []
        engine_cls = SurfacingEngine
        real_run_within = engine_cls._run_within

        async def spy_run_within(self, coro, timeout, scope):
            captured.append(timeout)
            return await real_run_within(self, coro, timeout, scope)

        monkeypatch.setattr(engine_cls, "_run_within", spy_run_within)

        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=_make_mcp_adapter(),
        )
        engine._maybe_cleanup_expired = lambda: time.sleep(0.2)  # stand-in pre-work

        await engine.surface(
            "gh",
            "read_file",
            VALID_ARGS,
            LONG_RESPONSE,
            deadline_monotonic=time.monotonic() + 0.5,
        )

        assert len(captured) == 1
        # ~0.3s (0.5 window − 0.2 pre-work). The 0.4 bound only trips if the
        # pre-work were not debited at all (0.5) — it holds for any pre-work
        # overrun, which can only shrink the number further.
        assert 0 < captured[0] < 0.4

    async def test_window_fully_consumed_books_without_starting_an_rpc(self):
        # Pre-work ate the entire window: starting an LTM round trip now would
        # only cancel the adapter mid-RPC (stdio child respawn, #290/#296).
        # The abort is still booked as a timeout — real time did pass.
        from memtomem_stm.surfacing.observability import SurfacingObservability

        adapter = _make_mcp_adapter()
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=30.0),
            mcp_adapter=adapter,
            observability=obs,
        )
        engine._maybe_cleanup_expired = lambda: time.sleep(0.1)  # stand-in pre-work

        output = await engine.surface(
            "gh", "read_file", VALID_ARGS, LONG_RESPONSE, deadline_monotonic=time.monotonic() + 0.05
        )

        assert output == LONG_RESPONSE
        adapter.search.assert_not_awaited()
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}
        assert engine._circuit_breaker.failure_count == 1


class TestLedgerRpcMark:
    """The per-call ledger learns about a round trip from the adapter (#994).

    Real engine over the real ``McpClientSearchAdapter`` with only the session
    faked, under the same ``attribute_call`` block the daemon opens: the
    ``retrieval_attempted`` the daemon gates its latency sample on must be
    ``True`` exactly when a request was handed to the transport.
    """

    _COMPACT_HIT = "[1] 0.90 | [default] note.md\nsurfaced through a real rpc"

    def _adapter_with_session(self, call_tool: AsyncMock):
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        session = AsyncMock()
        session.call_tool = call_tool

        async def fake_start():
            adapter._session = session

        adapter.start = AsyncMock(side_effect=fake_start)  # type: ignore[method-assign]
        return adapter

    def _hit(self):
        content = MagicMock()
        content.type = "text"
        content.text = self._COMPACT_HIT
        result = MagicMock()
        result.content = [content]
        return result

    async def test_a_completed_search_is_marked(self):
        from memtomem_stm.surfacing.observability import (
            SurfacingObservability,
            attribute_call,
        )

        call_tool = AsyncMock(return_value=self._hit())
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=self._adapter_with_session(call_tool),
            observability=obs,
        )
        with attribute_call() as ledger:
            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "surfaced through a real rpc" in output
        call_tool.assert_awaited_once()
        assert ledger.outcomes == ["surfaced_cache_miss"]
        assert ledger.retrieval_attempted is True
        assert ledger.timed_out is False

    async def test_pre_work_exhausting_the_window_is_not_marked(self):
        # ``effective_timeout <= 0``: the engine books ``error_timeout`` itself
        # and never calls the adapter (#720). The daemon used to infer a round
        # trip from that terminal and file the duration as a timeout sample.
        from memtomem_stm.surfacing.observability import (
            SurfacingObservability,
            attribute_call,
        )

        call_tool = AsyncMock(return_value=self._hit())
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=self._adapter_with_session(call_tool),
            observability=obs,
        )
        with attribute_call() as ledger:
            output = await engine.surface(
                "gh",
                "read_file",
                VALID_ARGS,
                LONG_RESPONSE,
                deadline_monotonic=time.monotonic() - 1.0,
            )

        assert output == LONG_RESPONSE
        call_tool.assert_not_awaited()
        assert ledger.outcomes == ["error_timeout"]
        assert ledger.timed_out is True
        assert ledger.retrieval_attempted is False

    async def test_failed_session_healing_is_not_marked(self):
        # ``_heal_if_needed`` fails → the adapter answers ``no_session`` before
        # ``_rpc`` → the engine records ``ltm_unavailable``. Nothing was sent.
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.observability import (
            SurfacingObservability,
            attribute_call,
        )

        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        adapter.start = AsyncMock(  # type: ignore[method-assign]
            side_effect=ConnectionError("LTM unreachable"),
        )
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            observability=obs,
        )
        with attribute_call() as ledger:
            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert output == LONG_RESPONSE
        assert ledger.skip_reasons == ["ltm_unavailable"]
        assert ledger.retrieval_attempted is False

    async def test_the_real_lifecycle_exchanges_do_not_mark(self):
        # The adapter's own lifecycle calls -- the ``mem_do action=version``
        # probe in ``_negotiate_format`` and the ``list_tools`` rerank check in
        # ``_probe_rerank_support`` -- go to the session directly, not through
        # ``_rpc``, so they do not mark even when a request's lazy start ran
        # them inside its ledger.
        #
        # Drives the REAL methods, not a hand-rolled imitation of what they do:
        # an implementation that started routing either of them through ``_rpc``
        # has to fail this, which is the whole point of pinning the boundary.
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.observability import attribute_call

        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured", rerank=False))
        session = AsyncMock()
        version = MagicMock()
        version_text = MagicMock()
        version_text.type = "text"
        version_text.text = '{"capabilities": {"search_formats": ["structured"]}}'
        version.content = [version_text]
        session.call_tool = AsyncMock(return_value=version)
        listing = MagicMock()
        listing.tools = []
        session.list_tools = AsyncMock(return_value=listing)

        with attribute_call() as ledger:
            await adapter._negotiate_format(session)
            await adapter._probe_rerank_support(session)

        # Both really ran -- an inert session would make the assertion below
        # true for the wrong reason.
        session.call_tool.assert_awaited_once()
        session.list_tools.assert_awaited_once()
        assert ledger.retrieval_attempted is False

        # And the search RPC through that same session does mark, so what is
        # being pinned is the call path and not a session too quiet to mark.
        adapter._session = session
        session.call_tool = AsyncMock(return_value=self._hit())
        with attribute_call() as searched:
            await adapter.search("q")
        assert searched.retrieval_attempted is True

    async def test_a_bookkeeping_rpc_does_not_mark(self):
        # ``_rpc`` also carries the scratch / proposal / access-boost mutations
        # a surfacing call makes around its search. Marking one would make a
        # request whose search never went out look like one that did, purely
        # because some later bookkeeping call did -- and the only reason that
        # is not already wrong is that today's call graph happens to search
        # first. The marker names the two search actions instead of trusting
        # the order.
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.observability import attribute_call

        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=self._hit())

        with attribute_call() as bookkeeping:
            await adapter._rpc(session, 1, "mem_do", {"action": "increment_access", "params": {}})
        assert bookkeeping.retrieval_attempted is False

        with attribute_call() as composed:
            await adapter._rpc(session, 1, "mem_do", {"action": "context_compose", "params": {}})
        assert composed.retrieval_attempted is True

        with attribute_call() as searched:
            await adapter._rpc(session, 1, "mem_search", {"query": "q"})
        assert searched.retrieval_attempted is True

    async def test_the_public_compose_path_marks(self):
        # The predicate test above calls ``_rpc`` directly. This drives the
        # path a capable core actually takes -- ``context_compose()`` ->
        # ``_call_mem_do()`` -> ``_rpc()`` -- so a refactor that stopped
        # routing compose through ``_rpc``, or that changed the action name the
        # predicate matches on, fails here rather than silently dropping every
        # compose-route request out of the percentiles.
        from memtomem_stm.surfacing.mcp_client import LtmCapabilities, McpClientSearchAdapter
        from memtomem_stm.surfacing.observability import attribute_call

        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        session = AsyncMock()
        bundle = MagicMock()
        bundle.type = "text"
        bundle.text = '{"pinned": [], "retrieved": [], "warnings": []}'
        result = MagicMock()
        result.content = [bundle]
        session.call_tool = AsyncMock(return_value=result)
        adapter._session = session
        adapter._capabilities = LtmCapabilities(context_compose_schema=2)

        with attribute_call() as ledger:
            await adapter.context_compose("q", max_chars=1000, top_k=4)

        sent = session.call_tool.await_args.args
        assert sent[0] == "mem_do"
        assert sent[1]["action"] == "context_compose"
        assert ledger.retrieval_attempted is True

    async def test_a_round_trip_that_times_out_is_still_marked(self):
        # The positive control for the two negatives above: the same
        # ``error_timeout`` terminal, but this time a request did go out and
        # the duration is a real (censored) measurement of the LTM.
        from memtomem_stm.surfacing.observability import (
            SurfacingObservability,
            attribute_call,
        )

        async def hangs(*_args, **_kwargs):
            await asyncio.sleep(10)

        call_tool = AsyncMock(side_effect=hangs)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=self._adapter_with_session(call_tool),
            observability=obs,
        )
        with attribute_call() as ledger:
            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert output == LONG_RESPONSE
        call_tool.assert_awaited_once()
        assert ledger.outcomes == ["error_timeout"]
        assert ledger.timed_out is True
        assert ledger.retrieval_attempted is True


class TestSessionDedup:
    """Verify same memory isn't surfaced twice in one session."""

    async def test_same_memory_not_repeated(self):
        """Second surfacing call should skip already-seen memories."""
        chunk1 = FakeChunk(content="memory A")
        chunk2 = FakeChunk(content="memory B")
        results = [
            FakeSearchResult(chunk=chunk1, score=0.5),
            FakeSearchResult(chunk=chunk2, score=0.4),
        ]
        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=_make_mcp_adapter(results),
        )

        out1 = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "memory A" in out1
        assert "memory B" in out1

        # Clear cache to force re-search, but dedup should filter
        engine._cache.clear()
        out2 = await engine.surface(
            "s",
            "read_file",
            {"path": "/other", "_context_query": "different query for search"},
            LONG_RESPONSE,
        )
        # Both memories already surfaced → should not appear again
        assert "memory A" not in out2
        assert "memory B" not in out2


class TestSurfacingCache:
    async def test_cache_hit_skips_search(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="cached memory"), score=0.5)]
        adapter = _make_mcp_adapter(results)

        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=adapter,
        )

        # First call — searches
        out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "cached memory" in out1
        assert adapter.search.call_count == 1

        # Second call — cache hit, no search
        out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "cached memory" in out2
        assert adapter.search.call_count == 1  # not called again

    async def test_cache_key_component_boundaries_do_not_collide(self):
        async def search(**kwargs):
            query = kwargs["query"]
            result = FakeSearchResult(
                chunk=FakeChunk(content=f"memory for {query}"),
                score=0.5,
            )
            return [result], [], "ok"

        adapter = AsyncMock()
        adapter.search = AsyncMock(side_effect=search)
        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=adapter,
        )

        # These tuples both rendered as
        # ``a/b/c/long distinct query`` under the old slash join.
        first = await engine.surface(
            "a", "b", {}, LONG_RESPONSE, context_query="c/long distinct query"
        )
        second = await engine.surface(
            "a", "b/c", {}, LONG_RESPONSE, context_query="long distinct query"
        )

        assert "memory for c/long distinct query" in first
        assert "memory for long distinct query" in second
        assert adapter.search.await_count == 2

    async def test_cache_hit_neither_spends_rate_slot_nor_resets_breaker(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="cached memory"), score=0.5)]
        adapter = _make_mcp_adapter(results)
        engine = SurfacingEngine(
            config=_make_config(
                cooldown_seconds=0,
                max_surfacings_per_minute=1,
                circuit_max_failures=3,
            ),
            mcp_adapter=adapter,
        )

        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        # Isolate cache-hit accounting from the one real LTM attempt above.
        engine._gate._surfacing_timestamps.clear()
        engine._circuit_breaker.record_failure()

        for _ in range(2):
            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "cached memory" in output

        assert adapter.search.await_count == 1
        assert list(engine._gate._surfacing_timestamps) == []
        assert engine._circuit_breaker.failure_count == 1


class TestCancelledCallReleasesRateSlot:
    """``RelevanceGate.should_surface`` claims a rate slot eagerly and hands
    back a token so a caller that starts no LTM work can give exactly its own
    slot back. Every exit that bails without an attempt does — except a
    cancellation, which propagates deliberately unbooked and used to carry the
    slot out with it, holding a slot in the 60-second window for a call that
    spent nothing (#1000). The daemon is where it bites: it cancels surfacing
    requests whose clients already gave up, and those are the calls most
    likely to be queued behind another.
    """

    QUERY = "distinct Flask routing architecture"

    @staticmethod
    async def _wait_until_queued(engine) -> None:
        """Block until a second holder is waiting on the key lock.

        A real deadline, not a fixed number of ``sleep(0)`` yields: how many
        loop iterations ``surface()`` needs to reach the lock is a guess, and
        a guess that comes up short would silently cancel a call that had not
        claimed anything yet.
        """
        deadline = time.monotonic() + 5.0
        while engine._key_locks.total_refs() < 2:
            if time.monotonic() > deadline:
                raise AssertionError("surface() never queued behind the key lock")
            await asyncio.sleep(0.01)

    async def test_cancelled_while_queued_gives_the_rate_slot_back(self):
        adapter = _make_mcp_adapter(
            [FakeSearchResult(chunk=FakeChunk(content="memory"), score=0.5)]
        )
        engine = SurfacingEngine(
            config=_make_config(max_surfacings_per_minute=1),
            mcp_adapter=adapter,
        )
        cache_key = framed_digest(("gh", "read_file", self.QUERY, ""))

        async with engine._key_locks.hold(cache_key):
            task = asyncio.create_task(
                engine.surface(
                    "gh", "read_file", VALID_ARGS, LONG_RESPONSE, context_query=self.QUERY
                )
            )
            await self._wait_until_queued(engine)
            assert len(engine._gate._surfacing_timestamps) == 1, (
                "Positive control: the gate must have claimed a slot before the "
                "cancellation, or an always-empty deque would pass this test"
            )
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert list(engine._gate._surfacing_timestamps) == [], (
            "Cancelled before any LTM request went out, so the call made no "
            "attempt — its rate slot must not stay claimed for the window"
        )
        adapter.search.assert_not_awaited()

    async def test_completed_call_keeps_the_rate_slot_it_spent(self):
        """The other half of the control: releasing on the way out must be the
        cancellation's doing, not something the engine does to every call that
        queues behind the lock."""
        adapter = _make_mcp_adapter(
            [FakeSearchResult(chunk=FakeChunk(content="memory"), score=0.5)]
        )
        engine = SurfacingEngine(
            config=_make_config(max_surfacings_per_minute=1),
            mcp_adapter=adapter,
        )
        cache_key = framed_digest(("gh", "read_file", self.QUERY, ""))

        async with engine._key_locks.hold(cache_key):
            task = asyncio.create_task(
                engine.surface(
                    "gh", "read_file", VALID_ARGS, LONG_RESPONSE, context_query=self.QUERY
                )
            )
            await self._wait_until_queued(engine)

        assert "memory" in await task
        assert adapter.search.await_count == 1
        assert len(engine._gate._surfacing_timestamps) == 1


class TestSurfacingCacheStampede:
    """Two concurrent ``surface()`` calls for the same ``{server}/{tool}/{query}``
    cache key should trigger a single LTM search, not one per caller. The
    cache exists specifically to avoid redundant LTM searches; under the
    current check-then-await-then-set pattern (engine.py:209 get, L248 await
    search, L267 set), the ``await`` window lets both coroutines observe a
    miss before either writes back, so both hit LTM."""

    async def test_concurrent_identical_queries_share_single_search(self):
        """Three observable symptoms of the stampede, in order of severity:

        1. Duplicate LTM search (wasted upstream load).
        2. Second caller fails to receive the surfaced memory because the
           session dedup (``_surfaced_ids``) was claimed by the first caller
           between the two searches completing.
        3. Cache poisoning: the second caller's ``cache.set(key, [])``
           overwrites the first caller's ``cache.set(key, [memory])``, so
           every subsequent call for the same query inside the TTL window
           sees an empty-hit and skips surfacing entirely.

        Of these, (3) is the most impactful — a transient race permanently
        (for the TTL) suppresses surfacing for a query across future
        requests."""
        chunk = FakeChunk(id="mem-shared", content="shared result")
        results = [FakeSearchResult(chunk=chunk, score=0.5)]
        adapter = AsyncMock()

        async def slow_search(**_kwargs):
            await asyncio.sleep(0.01)
            return (results, [], "ok")

        adapter.search = AsyncMock(side_effect=slow_search)

        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
        )

        out_a, out_b = await asyncio.gather(
            engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE),
            engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE),
        )

        # Symptom 1: duplicate LTM search
        assert adapter.search.call_count == 1, (
            f"Stampede: {adapter.search.call_count} LTM searches for the "
            "same {server}/{tool}/{query} cache key (expected 1)"
        )

        # Symptom 2: both callers should see the memory.
        assert "shared result" in out_a
        assert "shared result" in out_b, (
            "Second concurrent caller did not receive the shared memory — "
            "the in-flight first caller claimed the _surfaced_ids slot "
            "before the second caller's filter ran"
        )

        # Symptom 3: cache entry reflects the populated result, not the
        # poisoned empty list. A subsequent call for the same query must
        # still hit the memory, not bypass surfacing on an empty-hit.
        cache_key = framed_digest(("gh", "read_file", VALID_ARGS["_context_query"], ""))
        cached = engine._cache.get(cache_key)
        assert cached, (
            "Cache poisoned with empty list — stampede's losing writer "
            "overwrote the winning writer's populated cache entry"
        )
        assert any(r.chunk.id == "mem-shared" for r in cached), (
            "Cache entry exists but is missing the shared memory"
        )

    async def test_late_arrival_cannot_run_beside_a_queued_waiter(self):
        """A three-call handoff on one key (C arrives after A returns, so
        the three are not simultaneous) where the FIRST caller caches
        nothing — its LTM search raises, so ``_do_surface_miss`` never
        reaches ``cache.set``. The naive pop-in-finally guard drops the
        entry while B is still queued, so C installs a fresh lock and
        searches LTM alongside B — two concurrent searches on one key,
        three in total, and the losing writer can still overwrite the
        winner's populated entry.

        With the refcounted registry C queues behind B and is collapsed by
        B's cached result: two searches, one at a time."""
        async with asyncio.timeout(5.0):
            chunk = FakeChunk(id="mem-shared", content="shared result")
            results = [FakeSearchResult(chunk=chunk, score=0.5)]
            adapter = AsyncMock()

            in_flight = 0
            max_in_flight = 0
            calls = 0
            entered = asyncio.Event()
            release_a = asyncio.Event()
            release_b = asyncio.Event()

            async def gated_search(**_kwargs):
                nonlocal in_flight, max_in_flight, calls
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                calls += 1
                n = calls
                entered.set()
                await (release_a if n == 1 else release_b).wait()
                in_flight -= 1
                if n == 1:
                    # The winner fails before any cache write, so the cache stays
                    # cold. The waiter behind it is NOT collapsed — it runs its own
                    # search — but the lock must keep that from overlapping.
                    raise RuntimeError("LTM search failed")
                return (results, [], "ok")

            adapter.search = AsyncMock(side_effect=gated_search)

            engine = SurfacingEngine(
                config=_make_config(cooldown_seconds=0),
                mcp_adapter=adapter,
            )

            async def _wait_for_refs(n: int, what: str) -> None:
                # Wait on the observable reference count rather than assuming a
                # fixed number of yields gets a task queued — asyncio promises no
                # such thing. Bounded by wall clock, so it reports instead of
                # spinning if the count never arrives.
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 2.0
                while engine._key_locks.total_refs() != n:
                    if loop.time() >= deadline:
                        raise AssertionError(f"timed out waiting for {what}")
                    await asyncio.sleep(0)

            a = asyncio.create_task(engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE))
            await entered.wait()
            b = asyncio.create_task(engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE))
            # B must be QUEUED on the key lock before A finishes — the whole
            # scenario rests on that precondition.
            await _wait_for_refs(2, "B to queue on the stampede lock")
            entered.clear()
            release_a.set()
            await a

            # A has released, which already WOKE B: B is either scheduled to
            # resume or already inside the critical section — never still
            # queued. Either way it still REFERENCES the entry, and that
            # reference must have survived A's departure. The defect stated
            # directly: the rejected shape drops the whole entry here,
            # orphaning B onto a lock the next arrival never sees.
            assert engine._key_locks.total_refs() == 1, (
                "the former waiter's reference did not survive the first caller's "
                "release — its entry was removed from the registry"
            )

            # A is done and cached nothing. C arrives now — the window the naive
            # guard gets wrong.
            c = asyncio.create_task(engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE))
            await _wait_for_refs(2, "C to register on the stampede lock")
            release_b.set()
            await asyncio.gather(b, c)

            assert max_in_flight == 1, (
                f"{max_in_flight} concurrent LTM searches for one cache key — a "
                "late arrival was handed a second stampede lock"
            )
            assert adapter.search.call_count == 2, (
                "Expected the failed A + B only; C should have been collapsed onto "
                f"B's cached result (got {adapter.search.call_count} searches)"
            )
            cached = engine._cache.get(
                framed_digest(("gh", "read_file", VALID_ARGS["_context_query"], ""))
            )
            assert cached and any(r.chunk.id == "mem-shared" for r in cached), (
                "Cache entry missing or poisoned — the second searcher's empty "
                "result overwrote the populated one"
            )


class TestKeyLockWaitIsNotAnLtmTimeout:
    """#998: the timer bounds one LTM round trip, not a queue for the key lock.

    ``_do_surface`` serializes identical concurrent queries on ``_key_locks``.
    A caller that spends the window queued behind another has issued no LTM
    request of its own, so an abort while it waits is not the LTM's fault:
    booking it as ``error_timeout`` plus a breaker failure opens the breaker
    on a core that answered every request it was given.

    Both tests hold the key lock from the test body rather than from a second
    ``surface()`` call. A second caller would arm its own timer within
    microseconds of the follower's, and the assertions would then turn on
    which of two equal timers the loop happened to run first; here the hold is
    three windows long, so the queued caller is unambiguously past its old
    deadline when it acquires the lock.
    """

    @staticmethod
    def _count_breaker_charges(engine) -> list[int]:
        """Count charges rather than read ``failure_count``: a later success
        resets the counter, which would hide a spurious charge."""
        charges = [0]
        real_record_failure = engine._circuit_breaker.record_failure

        def counting_record_failure():
            charges[0] += 1
            real_record_failure()

        engine._circuit_breaker.record_failure = counting_record_failure
        return charges

    async def test_queued_caller_gets_its_own_window_for_its_own_search(self):
        """Released by the lock onto a cache MISS, the caller runs its own LTM
        search under a fresh window instead of inheriting an expired one."""
        from memtomem_stm.surfacing.observability import SurfacingObservability

        chunk = FakeChunk(id="mem-shared", content="shared result")
        results = [FakeSearchResult(chunk=chunk, score=0.5)]
        adapter = _make_mcp_adapter(results)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.1),
            mcp_adapter=adapter,
            observability=obs,
        )
        charges = self._count_breaker_charges(engine)
        cache_key = framed_digest(("gh", "read_file", VALID_ARGS["_context_query"], ""))

        async def hold_the_key(hold_for: float) -> None:
            async with engine._key_locks.hold(cache_key):
                await asyncio.sleep(hold_for)

        # Three windows: whatever the scheduler does, the queued call is well
        # past ``timeout_seconds`` by the time it acquires the lock.
        holder = asyncio.create_task(hold_the_key(0.3))
        while engine._key_locks.total_refs() != 1:
            await asyncio.sleep(0)

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        await holder

        assert "shared result" in out, "the queued call was aborted before it ever reached the LTM"
        assert adapter.search.call_count == 1
        outcomes = obs.snapshot()["outcomes"].get("read_file", {})
        assert "error_timeout" not in outcomes, (
            f"the wait on the key lock was booked as an LTM timeout ({outcomes})"
        )
        assert charges[0] == 0, "the breaker was charged for time spent queued, not for the LTM"

    async def test_queued_caller_released_onto_a_populated_cache_renders_it(self):
        """Released onto a cache HIT the caller needs no LTM at all, so an
        expired ``deadline_monotonic`` must not turn the hit into a timeout."""
        from memtomem_stm.surfacing.observability import SurfacingObservability

        chunk = FakeChunk(id="mem-shared", content="shared result")
        results = [FakeSearchResult(chunk=chunk, score=0.5)]
        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=AssertionError("a cache hit must not reach the LTM"))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=5.0),
            mcp_adapter=adapter,
            observability=obs,
        )
        charges = self._count_breaker_charges(engine)
        cache_key = framed_digest(("gh", "read_file", VALID_ARGS["_context_query"], ""))

        async def hold_then_populate() -> None:
            async with engine._key_locks.hold(cache_key):
                await asyncio.sleep(0.3)
                engine._cache.set(cache_key, results)

        holder = asyncio.create_task(hold_then_populate())
        while engine._key_locks.total_refs() != 1:
            await asyncio.sleep(0)

        # A daemon-style caller whose own deadline expires while it is queued.
        out = await engine.surface(
            "gh",
            "read_file",
            VALID_ARGS,
            LONG_RESPONSE,
            deadline_monotonic=time.monotonic() + 0.1,
        )
        await holder

        assert "shared result" in out, "the post-lock cache hit was not rendered"
        outcomes = obs.snapshot()["outcomes"].get("read_file", {})
        assert "error_timeout" not in outcomes, (
            f"a cache hit that needed no LTM was booked as an LTM timeout ({outcomes})"
        )
        assert charges[0] == 0

    async def test_expired_deadline_on_a_post_lock_miss_still_books(self):
        """The boundary this change deliberately does NOT move (#720).

        A caller that supplied a ``deadline_monotonic`` the wait consumed, and
        whose post-lock re-check then misses, is still booked as a timeout —
        real time did pass, and reversing that is #720's decision to revisit,
        not this one's to contradict. Pinned so a later change cannot flip it
        by accident: the cheap alternative in #998 is exactly this branch."""
        from memtomem_stm.surfacing.observability import SurfacingObservability

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(
            side_effect=AssertionError("a spent window must start no LTM work")
        )
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=5.0),
            mcp_adapter=adapter,
            observability=obs,
        )
        charges = self._count_breaker_charges(engine)
        cache_key = framed_digest(("gh", "read_file", VALID_ARGS["_context_query"], ""))

        async def hold_the_key() -> None:
            # Released without populating the cache, so the re-check misses.
            async with engine._key_locks.hold(cache_key):
                await asyncio.sleep(0.3)

        holder = asyncio.create_task(hold_the_key())
        while engine._key_locks.total_refs() != 1:
            await asyncio.sleep(0)

        out = await engine.surface(
            "gh",
            "read_file",
            VALID_ARGS,
            LONG_RESPONSE,
            deadline_monotonic=time.monotonic() + 0.1,
        )
        await holder

        assert out == LONG_RESPONSE
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}
        assert charges[0] == 1


class TestRelevanceGateConcurrency:
    """``RelevanceGate.should_surface`` is called at ``surface()`` entry and
    ``record_surfacing`` is called later inside ``_do_surface_miss`` (after
    the LTM search ``await``). Concurrent ``surface()`` calls can all pass
    ``should_surface`` (rate limit + cooldown check) before any of them
    reaches ``record_surfacing``, so the configured rate limit is bypassed
    by up to the concurrency level."""

    async def test_concurrent_surface_calls_bypass_rate_limit(self):
        # Rate-limit config = 1 surfacing per minute. Under the race,
        # N concurrent calls all observe an empty ``_surfacing_timestamps``
        # before any writes back, so all N pass the gate.
        adapter = AsyncMock()

        async def slow_search(**_kwargs):
            await asyncio.sleep(0.01)
            return ([FakeSearchResult(chunk=FakeChunk(content="hit"), score=0.5)], [], "ok")

        adapter.search = AsyncMock(side_effect=slow_search)

        engine = SurfacingEngine(
            config=_make_config(max_surfacings_per_minute=1),
            mcp_adapter=adapter,
        )

        # 5 distinct cache keys so the cache stampede fix doesn't mask the
        # race (each query has its own ``_do_surface`` miss path).
        await asyncio.gather(
            *(
                engine.surface(
                    "gh",
                    "read_file",
                    {
                        "path": f"src/f{i}.py",
                        "_context_query": f"distinct Flask routing architecture {i}",
                    },
                    LONG_RESPONSE,
                )
                for i in range(5)
            )
        )

        assert adapter.search.call_count == 1, (
            "Rate limit bypassed under concurrency: "
            f"{adapter.search.call_count} LTM searches fired with "
            "max_surfacings_per_minute=1 — all should_surface checks "
            "passed before any record_surfacing wrote back"
        )


class TestSessionContextInjection:
    """Verify include_session_context wires the scratchpad through the MCP adapter."""

    async def test_scratch_items_injected_when_enabled(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="LTM hit content"), score=0.5)]
        adapter = _make_mcp_adapter(results)
        adapter.scratch_list = AsyncMock(
            return_value=[{"key": "current_task", "value": "running follow-up 4"}]
        )
        engine = SurfacingEngine(
            config=_make_config(include_session_context=True),
            mcp_adapter=adapter,
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "LTM hit content" in output
        assert "Working Memory" in output
        assert "current_task" in output
        adapter.scratch_list.assert_awaited_once()

    async def test_scratch_not_fetched_when_disabled(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="LTM hit content"), score=0.5)]
        adapter = _make_mcp_adapter(results)
        adapter.scratch_list = AsyncMock(return_value=[])
        engine = SurfacingEngine(
            config=_make_config(include_session_context=False),
            mcp_adapter=adapter,
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "LTM hit content" in output
        assert "Working Memory" not in output
        adapter.scratch_list.assert_not_called()

    async def test_scratch_failure_silent_fallback(self):
        """LTM injection still happens even if scratch_list raises."""
        results = [FakeSearchResult(chunk=FakeChunk(content="LTM hit content"), score=0.5)]
        adapter = _make_mcp_adapter(results)
        adapter.scratch_list = AsyncMock(side_effect=RuntimeError("scratch broke"))
        engine = SurfacingEngine(
            config=_make_config(include_session_context=True),
            mcp_adapter=adapter,
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "LTM hit content" in output
        assert "Working Memory" not in output
        adapter.scratch_list.assert_awaited_once()


class TestCachedSurfacingFeedback:
    """Cached surfacing hits must record a surfacing event so that agent
    feedback submitted with the rendered surfacing_id can be resolved by
    the feedback store."""

    async def test_cache_hit_records_surfacing_event(self):
        """record_surfacing must be called for both the miss AND the cache hit."""
        results = [FakeSearchResult(chunk=FakeChunk(id="m1", content="mem"), score=0.7)]
        adapter = _make_mcp_adapter(results)
        tracker = MagicMock()
        tracker.record_surfacing = MagicMock()
        tracker.store = MagicMock()
        tracker.store.mark_surfaced = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=[])

        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        # First call — cache miss
        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert tracker.record_surfacing.call_count == 1

        # Second call — cache hit
        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert tracker.record_surfacing.call_count == 2

        # Both calls should produce distinct surfacing_ids
        id1 = tracker.record_surfacing.call_args_list[0].kwargs["surfacing_id"]
        id2 = tracker.record_surfacing.call_args_list[1].kwargs["surfacing_id"]
        assert id1 != id2

    async def test_cache_hit_feedback_resolvable(self):
        """End-to-end: feedback on a cached surfacing_id must succeed."""
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        results = [FakeSearchResult(chunk=FakeChunk(id="m2", content="cached mem"), score=0.6)]
        adapter = _make_mcp_adapter(results)

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fb.db"
            tracker = FeedbackTracker(config=_make_config(), db_path=db_path)

            engine = SurfacingEngine(
                config=_make_config(cooldown_seconds=0),
                mcp_adapter=adapter,
                feedback_tracker=tracker,
            )

            # Miss → populates cache
            out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "surfacing_id" in out1

            # Cache hit → new surfacing_id recorded
            out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "surfacing_id" in out2

            # Extract the surfacing_id from the second (cached) output
            import re

            match = re.search(r"surfacing_id[:=]\s*\"?([a-f0-9]{16})", out2)
            assert match, "surfacing_id not found in cached output"
            cached_sid = match.group(1)

            # Feedback for the cached surfacing_id must succeed
            result = await engine.handle_feedback(cached_sid, "helpful")
            assert "Error" not in result

            tracker.close()

    async def test_record_failure_omits_surfacing_id(self, caplog):
        """When record_surfacing() raises, memories are still injected but
        the surfacing_id feedback prompt is omitted — untracked IDs must
        never be shown to the agent."""
        results = [FakeSearchResult(chunk=FakeChunk(id="m3", content="mem content"), score=0.7)]
        adapter = _make_mcp_adapter(results)
        tracker = MagicMock()
        tracker.record_surfacing = MagicMock(side_effect=RuntimeError("DB locked"))
        tracker.store = MagicMock()
        tracker.store.mark_surfaced = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=[])

        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        # Cache miss path — record_surfacing raises
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "mem content" in out
        assert "surfacing_id" not in out
        assert "Failed to record surfacing event" in caplog.text

        # Cache hit path — same behavior
        caplog.clear()
        out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "mem content" in out2
        assert "surfacing_id" not in out2
        assert "Failed to record cached surfacing event" in caplog.text

    async def test_empty_scratch_list_omits_section(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="LTM hit content"), score=0.5)]
        adapter = _make_mcp_adapter(results)
        adapter.scratch_list = AsyncMock(return_value=[])
        engine = SurfacingEngine(
            config=_make_config(include_session_context=True),
            mcp_adapter=adapter,
        )
        output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "LTM hit content" in output
        assert "Working Memory" not in output


class TestFeedbackBoost:
    """Verify handle_feedback boosts access_count via the MCP adapter on 'helpful'."""

    def _make_tracker(self, memory_ids: list[str]):
        """Build a fake FeedbackTracker the engine can call."""
        tracker = MagicMock()
        tracker.record_feedback = MagicMock(return_value="Feedback recorded: helpful")
        tracker.store = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=set())
        tracker.store.get_memory_ids_for_surfacing = MagicMock(return_value=list(memory_ids))
        return tracker

    async def test_helpful_with_explicit_memory_id_boosts_only_that_id(self):
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(["mid-A", "mid-B"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback("sid-1", "helpful", memory_id="mid-X")

        assert "Feedback recorded" in result
        adapter.increment_access.assert_awaited_once_with(["mid-X"])
        tracker.store.get_memory_ids_for_surfacing.assert_not_called()
        assert "sid-1" in engine._boosted_event_ids

    async def test_helpful_without_memory_id_boosts_all_event_ids(self):
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(["mid-A", "mid-B", "mid-C"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-2", "helpful")

        tracker.store.get_memory_ids_for_surfacing.assert_called_once_with("sid-2")
        adapter.increment_access.assert_awaited_once_with(["mid-A", "mid-B", "mid-C"])

    async def test_non_helpful_ratings_skip_boost(self):
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-3", "not_relevant", memory_id="mid-A")
        await engine.handle_feedback("sid-3", "already_known", memory_id="mid-A")

        adapter.increment_access.assert_not_called()

    async def test_boost_guard_caps_per_event(self):
        """Repeat 'helpful' for the same surfacing_id only triggers one boost."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-4", "helpful", memory_id="mid-A")
        await engine.handle_feedback("sid-4", "helpful", memory_id="mid-A")
        await engine.handle_feedback("sid-4", "helpful", memory_id="mid-A")

        assert adapter.increment_access.await_count == 1

    async def test_boost_failure_does_not_break_feedback(self):
        """If increment_access raises, record_feedback still returns success."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock(side_effect=RuntimeError("MCP gone"))
        tracker = self._make_tracker(["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback("sid-5", "helpful", memory_id="mid-A")

        assert "Feedback recorded" in result
        adapter.increment_access.assert_awaited_once()
        # The boost failed mid-flight — guard set should NOT mark this event
        # so a future call can retry the boost.
        assert "sid-5" not in engine._boosted_event_ids

    async def test_boost_timeout_does_not_break_feedback(self):
        """A stalled LTM boost must not stall feedback recording indefinitely."""
        adapter = _make_mcp_adapter([])

        async def stalled_increment(_ids):
            await asyncio.sleep(60)

        adapter.increment_access = AsyncMock(side_effect=stalled_increment)
        tracker = self._make_tracker(["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.01),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback("sid-timeout", "helpful", memory_id="mid-A")

        assert "Feedback recorded" in result
        adapter.increment_access.assert_awaited_once_with(["mid-A"])
        # Timeout is treated like any other failed best-effort boost: release
        # the guard so a later feedback call can retry.
        assert "sid-timeout" not in engine._boosted_event_ids

    async def test_no_boost_when_event_has_no_memories(self):
        """When the surfacing event has no memories, skip the call entirely."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker([])  # store returns []
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-6", "helpful")

        adapter.increment_access.assert_not_called()

    async def test_concurrent_helpful_for_same_surfacing_id_boosts_once(self):
        """Two concurrent ``handle_feedback`` calls for the same ``surfacing_id``
        must fire a single ``increment_access`` RPC — the class docstring and
        ``_boosted_event_ids`` guard promise "at most one per surfacing event"
        even under concurrency. Without claiming the guard before the await,
        both coroutines observe an empty guard, both await ``increment_access``,
        and the boost is double-counted in core."""
        adapter = _make_mcp_adapter([])

        async def slow_increment(_ids):
            await asyncio.sleep(0.01)

        adapter.increment_access = AsyncMock(side_effect=slow_increment)
        tracker = self._make_tracker(["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await asyncio.gather(
            engine.handle_feedback("sid-concurrent", "helpful", memory_id="mid-A"),
            engine.handle_feedback("sid-concurrent", "helpful", memory_id="mid-A"),
        )

        assert adapter.increment_access.await_count == 1, (
            "Dedup guard violated under concurrency: "
            f"increment_access awaited {adapter.increment_access.await_count} times"
        )

    async def test_boosted_event_ids_fifo_cap_evicts_oldest(self):
        """When ``_boosted_event_ids`` exceeds its cap, oldest entries evict first."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )
        engine._boosted_event_ids_max = 10  # shrink for test speed

        for i in range(15):
            await engine.handle_feedback(f"sid-cap-{i}", "helpful", memory_id="mid-A")

        # Overflow triggers bulk prune to half the cap (~5 entries remain).
        assert len(engine._boosted_event_ids) <= 10
        # Oldest (first-inserted) entries should be gone; newest retained.
        assert "sid-cap-0" not in engine._boosted_event_ids
        assert "sid-cap-14" in engine._boosted_event_ids

    async def test_no_tracker_returns_disabled_message(self):
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=None,
        )

        result = await engine.handle_feedback("sid-7", "helpful")

        assert "not enabled" in result
        adapter.increment_access.assert_not_called()


class TestFeedbackDemotion:
    async def test_repeated_negative_feedback_filters_future_surfacing(self, tmp_path: Path):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        tracker = FeedbackTracker(
            config=_make_config(),
            db_path=tmp_path / "fb.db",
        )
        try:
            for i in range(3):
                sid = f"sid-neg-{i}"
                tracker.record_surfacing(sid, "gh", "read_file", "q", ["demoted"], [0.9])
                tracker.record_feedback(sid, "not_relevant", "demoted")

            results = [
                FakeSearchResult(
                    chunk=FakeChunk(id="demoted", content="memory that should be hidden"),
                    score=0.9,
                ),
                FakeSearchResult(
                    chunk=FakeChunk(id="fresh", content="memory that should remain"),
                    score=0.8,
                ),
            ]
            engine = SurfacingEngine(
                config=_make_config(feedback_demotion_negative_threshold=3),
                mcp_adapter=_make_mcp_adapter(results),
                feedback_tracker=tracker,
            )

            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

            assert "memory that should be hidden" not in output
            assert "memory that should remain" in output
        finally:
            tracker.close()

    async def test_feedback_demotion_can_be_disabled(self, tmp_path: Path):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        tracker = FeedbackTracker(
            config=_make_config(),
            db_path=tmp_path / "fb.db",
        )
        try:
            for i in range(3):
                sid = f"sid-neg-{i}"
                tracker.record_surfacing(sid, "gh", "read_file", "q", ["demoted"], [0.9])
                tracker.record_feedback(sid, "already_known", "demoted")

            results = [
                FakeSearchResult(
                    chunk=FakeChunk(id="demoted", content="memory that should still show"),
                    score=0.9,
                )
            ]
            engine = SurfacingEngine(
                config=_make_config(feedback_demotion_enabled=False),
                mcp_adapter=_make_mcp_adapter(results),
                feedback_tracker=tracker,
            )

            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

            assert "memory that should still show" in output
        finally:
            tracker.close()

    async def test_feedback_demotion_skipped_for_dedup_only_engine(self, tmp_path: Path):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        tracker = FeedbackTracker(
            config=_make_config(),
            db_path=tmp_path / "fb.db",
        )
        try:
            for i in range(3):
                sid = f"sid-neg-{i}"
                tracker.record_surfacing(sid, "gh", "read_file", "q", ["demoted"], [0.9])
                tracker.record_feedback(sid, "not_relevant", "demoted")

            results = [
                FakeSearchResult(
                    chunk=FakeChunk(
                        id="demoted",
                        content="memory that should show in dedup-only mode",
                    ),
                    score=0.9,
                )
            ]
            engine = SurfacingEngine(
                config=_make_config(feedback_demotion_negative_threshold=3),
                mcp_adapter=_make_mcp_adapter(results),
                feedback_tracker=tracker,
                record_feedback_events=False,
            )

            output = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

            assert "memory that should show in dedup-only mode" in output
        finally:
            tracker.close()

    async def test_cache_hit_filters_durably_demoted_memory(self, tmp_path: Path):
        """#404 applies the demotion filter only on the cache-MISS path. A
        memory that crosses the durable negative-feedback threshold while a
        cache entry is warm — e.g. feedback recorded by a different process
        sharing ``stm_feedback.db``, which never touches this engine's
        in-memory ``_invalidated_ids`` — must not resurface from the cache
        hit for the rest of the TTL."""
        from memtomem_stm.surfacing.feedback import FeedbackTracker
        from memtomem_stm.surfacing.observability import SurfacingObservability

        tracker = FeedbackTracker(config=_make_config(), db_path=tmp_path / "fb.db")
        try:
            results = [
                FakeSearchResult(
                    chunk=FakeChunk(id="late-demoted", content="memory that crossed mid-TTL"),
                    score=0.9,
                )
            ]
            obs = SurfacingObservability()
            engine = SurfacingEngine(
                config=_make_config(feedback_demotion_negative_threshold=3),
                mcp_adapter=_make_mcp_adapter(results),
                feedback_tracker=tracker,
                observability=obs,
            )
            args = {"_context_query": "stable cache key for late demotion"}

            # Miss path: zero negatives — the memory surfaces and is cached.
            first = await engine.surface("gh", "read_file", args, LONG_RESPONSE)
            assert "memory that crossed mid-TTL" in first

            # Cross the threshold OUT of band — directly on the shared store,
            # as another process would. ``_invalidated_ids`` stays empty.
            for i in range(3):
                sid = f"sid-ext-{i}"
                tracker.record_surfacing(sid, "gh", "read_file", "q", ["late-demoted"], [0.9])
                tracker.record_feedback(sid, "not_relevant", "late-demoted")

            second = await engine.surface("gh", "read_file", args, LONG_RESPONSE)
            assert "memory that crossed mid-TTL" not in second
            snap = obs.snapshot()
            assert snap["cache"] == {"miss": 1, "hit": 1}
            # Same label the miss path records for an all-demoted result, so
            # the operator sees demotion (not dedup / score) suppressing it.
            assert snap["skip_reasons"]["read_file"] == {"no_results_demoted": 1}
        finally:
            tracker.close()

    async def test_cache_hit_keeps_non_demoted_memories(self, tmp_path: Path):
        """Partial demotion on the hit path filters only the offending
        memory — the remaining cached results still render as a normal
        cache-hit injection."""
        from memtomem_stm.surfacing.feedback import FeedbackTracker
        from memtomem_stm.surfacing.observability import SurfacingObservability

        tracker = FeedbackTracker(config=_make_config(), db_path=tmp_path / "fb.db")
        try:
            results = [
                FakeSearchResult(
                    chunk=FakeChunk(id="bad", content="memory demoted mid-TTL"),
                    score=0.9,
                ),
                FakeSearchResult(
                    chunk=FakeChunk(id="good", content="memory that stays useful"),
                    score=0.8,
                ),
            ]
            obs = SurfacingObservability()
            engine = SurfacingEngine(
                config=_make_config(feedback_demotion_negative_threshold=3),
                mcp_adapter=_make_mcp_adapter(results),
                feedback_tracker=tracker,
                observability=obs,
            )
            args = {"_context_query": "stable cache key for partial demotion"}

            first = await engine.surface("gh", "read_file", args, LONG_RESPONSE)
            assert "memory demoted mid-TTL" in first
            assert "memory that stays useful" in first

            for i in range(3):
                sid = f"sid-ext-{i}"
                tracker.record_surfacing(sid, "gh", "read_file", "q", ["bad"], [0.9])
                tracker.record_feedback(sid, "not_relevant", "bad")

            second = await engine.surface("gh", "read_file", args, LONG_RESPONSE)
            assert "memory demoted mid-TTL" not in second
            assert "memory that stays useful" in second
            snap = obs.snapshot()
            assert snap["outcomes"]["read_file"] == {
                "surfaced_cache_miss": 1,
                "surfaced_cache_hit": 1,
            }
        finally:
            tracker.close()


class TestHandleFeedbackBatch:
    """Batched per-memory ratings (#353 part 1).

    ``handle_feedback_batch`` fans out to the same record / invalidate /
    boost routines as the single-call path. Boosts across the helpful
    subset collapse into one ``increment_access`` RPC.
    """

    def _make_tracker(
        self,
        server: str = "gh",
        tool: str = "read_file",
        memory_ids: list[str] | None = None,
    ):
        tracker = MagicMock()
        # Per-call success is the default; specific tests can override.
        tracker.record_feedback = MagicMock(
            side_effect=lambda _sid, rat, _mid: f"Feedback recorded: {rat}"
        )
        tracker.store = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=set())
        tracker.store.get_memory_ids_for_surfacing = MagicMock(return_value=list(memory_ids or []))
        tracker.store.get_surfacing_event = MagicMock(
            return_value={
                "server": server,
                "tool": tool,
                "memory_ids": list(memory_ids or []),
            }
        )
        return tracker

    async def test_mixed_ratings_record_each_and_collapse_boost(self):
        """3 entries with mixed ratings → 3 record_feedback calls, 1 boost RPC."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(memory_ids=["mid-A", "mid-B", "mid-C"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback_batch(
            "sid-batch",
            [
                {"memory_id": "mid-A", "rating": "helpful"},
                {"memory_id": "mid-B", "rating": "not_relevant"},
                {"memory_id": "mid-C", "rating": "already_known"},
            ],
        )

        assert "3/3 entries" in result
        assert tracker.record_feedback.call_count == 3
        adapter.increment_access.assert_awaited_once_with(["mid-A"])
        # Both negatives invalidated.
        assert ("gh", "read_file", "mid-B") in engine._invalidated_ids
        assert ("gh", "read_file", "mid-C") in engine._invalidated_ids
        # The helpful entry did NOT land in the invalidation set.
        assert ("gh", "read_file", "mid-A") not in engine._invalidated_ids

    async def test_rendered_bullet_id_roundtrips_through_batch_feedback(self, tmp_path: Path):
        """EN-2/3 end-to-end: the ``memory_id`` the formatter renders in a
        bullet is exactly the token ``handle_feedback_batch`` needs to
        invalidate that memory. Surface → read the backticked id out of the
        injected block (as an agent would) → batch-rate it ``not_relevant``
        → the next cache hit drops it. Proves the rendered id is actionable
        via the batched path; the single-call path is covered by
        ``TestCacheInvalidationOnNegativeFeedback``."""
        import re

        from memtomem_stm.surfacing.feedback import FeedbackTracker

        chunk_a = FakeChunk(id="mid-A", content="apple memory")
        chunk_b = FakeChunk(id="mid-B", content="banana memory")
        adapter = _make_mcp_adapter(
            [
                FakeSearchResult(chunk=chunk_a, score=0.5),
                FakeSearchResult(chunk=chunk_b, score=0.4),
            ]
        )

        tracker = FeedbackTracker(config=_make_config(), db_path=tmp_path / "fb.db")
        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )
        try:
            out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            # The formatter renders each memory id as a backticked token the
            # agent can lift straight into the batched ``ratings`` shape.
            assert "`mid-A`" in out1
            assert "`mid-B`" in out1

            sid_match = re.search(r"surfacing_id[:=]\s*\"?([a-f0-9]{16})", out1)
            assert sid_match, "surfacing_id not found in first output"
            sid = sid_match.group(1)

            # Close the loop: lift the id off the "apple memory" bullet itself
            # (as an agent would) and feed THAT back. A formatter that ever
            # rendered a token other than the ``str(chunk.id)`` invalidation key
            # would fail here, rather than passing on a shared hardcoded literal.
            apple_line = next(ln for ln in out1.splitlines() if "apple memory" in ln)
            apple_id_match = re.search(r"`([^`]+)`", apple_line)
            assert apple_id_match, f"no backticked id on the apple bullet: {apple_line!r}"
            apple_id = apple_id_match.group(1)
            assert apple_id == "mid-A"

            result = await engine.handle_feedback_batch(
                sid, [{"memory_id": apple_id, "rating": "not_relevant"}]
            )
            assert "1/1 entries" in result

            # Next cache hit drops mid-A, keeps mid-B.
            out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "apple memory" not in out2
            assert "banana memory" in out2
            assert "`mid-A`" not in out2
        finally:
            tracker.close()

    async def test_multiple_helpful_collapse_to_single_boost_with_set(self):
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(memory_ids=["mid-A", "mid-B"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback_batch(
            "sid-batch",
            [
                {"memory_id": "mid-A", "rating": "helpful"},
                {"memory_id": "mid-B", "rating": "helpful"},
                {"memory_id": "mid-A", "rating": "helpful"},  # duplicate id
            ],
        )

        adapter.increment_access.assert_awaited_once_with(["mid-A", "mid-B"])

    async def test_batched_boost_timeout_does_not_break_feedback(self):
        adapter = _make_mcp_adapter([])

        async def stalled_increment(_ids):
            await asyncio.sleep(60)

        adapter.increment_access = AsyncMock(side_effect=stalled_increment)
        tracker = self._make_tracker(memory_ids=["mid-A", "mid-B"])
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.01),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback_batch(
            "sid-batch-timeout",
            [
                {"memory_id": "mid-A", "rating": "helpful"},
                {"memory_id": "mid-B", "rating": "helpful"},
            ],
        )

        assert "2/2 entries" in result
        adapter.increment_access.assert_awaited_once_with(["mid-A", "mid-B"])
        assert "sid-batch-timeout" not in engine._boosted_event_ids

    async def test_per_event_boost_guard_blocks_batched_after_single(self):
        """A single-call ``helpful`` first claims the guard; a subsequent
        batched call with helpful entries for the same surfacing_id must
        not double-boost."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(memory_ids=["mid-A", "mid-B"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-shared", "helpful", memory_id="mid-A")
        await engine.handle_feedback_batch(
            "sid-shared",
            [{"memory_id": "mid-B", "rating": "helpful"}],
        )

        assert adapter.increment_access.await_count == 1

    async def test_empty_ratings_returns_error(self):
        adapter = _make_mcp_adapter([])
        tracker = self._make_tracker(memory_ids=["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback_batch("sid-x", [])
        assert result.startswith("Error:")
        tracker.record_feedback.assert_not_called()

    async def test_malformed_entry_short_circuits_no_partial_writes(self):
        """A bad entry shape rejects the whole call before any record happens."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(memory_ids=["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback_batch(
            "sid-x",
            [
                {"memory_id": "mid-A", "rating": "helpful"},
                {"memory_id": "mid-B"},  # missing rating — fail-fast
            ],
        )
        assert result.startswith("Error:")
        tracker.record_feedback.assert_not_called()
        adapter.increment_access.assert_not_called()

    async def test_invalid_rating_value_persists_others(self):
        """A rejected rating value (per VALID_RATINGS) fails its own entry but
        does not block the surrounding helpful/negative side effects."""
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(memory_ids=["mid-A", "mid-B"])

        def fake_record(_sid, rat, _mid):
            if rat == "bogus":
                return "Error: rating must be one of ['helpful', 'not_relevant', 'already_known']"
            return f"Feedback recorded: {rat}"

        tracker.record_feedback.side_effect = fake_record
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        result = await engine.handle_feedback_batch(
            "sid-x",
            [
                {"memory_id": "mid-A", "rating": "helpful"},
                {"memory_id": "mid-B", "rating": "bogus"},
            ],
        )

        assert "1/2 entries" in result
        assert "ratings[1]" in result
        adapter.increment_access.assert_awaited_once_with(["mid-A"])

    async def test_no_tracker_returns_disabled_message(self):
        adapter = _make_mcp_adapter([])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=None,
        )

        result = await engine.handle_feedback_batch(
            "sid-x", [{"memory_id": "mid-A", "rating": "helpful"}]
        )
        assert "not enabled" in result


class TestCacheInvalidationOnNegativeFeedback:
    """Negative feedback (``not_relevant`` / ``already_known``) must populate
    ``_invalidated_ids`` so subsequent cache hits for the same
    ``server/tool/query`` filter out the rejected memory. Without this,
    repeat queries inside the ``SurfacingCache`` TTL window keep resurfacing
    memories the agent just rejected (issue #146)."""

    def _make_tracker(
        self,
        server: str = "gh",
        tool: str = "read_file",
        memory_ids: list[str] | None = None,
        rating_response: str = "Feedback recorded: not_relevant",
    ):
        tracker = MagicMock()
        tracker.record_feedback = MagicMock(return_value=rating_response)
        tracker.store = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=set())
        tracker.store.get_surfacing_event = MagicMock(
            return_value={
                "server": server,
                "tool": tool,
                "memory_ids": list(memory_ids or []),
            }
        )
        tracker.store.mark_surfaced = MagicMock()
        return tracker

    async def test_not_relevant_adds_tuple_to_invalidation_set(self):
        adapter = _make_mcp_adapter([])
        tracker = self._make_tracker(memory_ids=["mid-A"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-1", "not_relevant", memory_id="mid-A")

        assert ("gh", "read_file", "mid-A") in engine._invalidated_ids

    async def test_already_known_adds_tuple_to_invalidation_set(self):
        adapter = _make_mcp_adapter([])
        tracker = self._make_tracker(
            memory_ids=["mid-A"],
            rating_response="Feedback recorded: already_known",
        )
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-1", "already_known", memory_id="mid-A")

        assert ("gh", "read_file", "mid-A") in engine._invalidated_ids

    async def test_helpful_does_not_add_to_invalidation_set(self):
        adapter = _make_mcp_adapter([])
        adapter.increment_access = AsyncMock()
        tracker = self._make_tracker(
            memory_ids=["mid-A"],
            rating_response="Feedback recorded: helpful",
        )
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-1", "helpful", memory_id="mid-A")

        assert engine._invalidated_ids == {}

    async def test_blanket_invalidation_adds_all_event_memory_ids(self):
        """handle_feedback with no memory_id invalidates every memory in the event."""
        adapter = _make_mcp_adapter([])
        tracker = self._make_tracker(memory_ids=["mid-A", "mid-B", "mid-C"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-1", "not_relevant")

        assert ("gh", "read_file", "mid-A") in engine._invalidated_ids
        assert ("gh", "read_file", "mid-B") in engine._invalidated_ids
        assert ("gh", "read_file", "mid-C") in engine._invalidated_ids

    async def test_cache_hit_filters_invalidated_memory_from_output(self):
        """After rating a memory not_relevant, the next cache hit for the same
        query returns the cached results minus that memory. Uses a real
        ``FeedbackTracker`` so the end-to-end event lookup runs."""
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        chunk_a = FakeChunk(id="mid-A", content="apple memory")
        chunk_b = FakeChunk(id="mid-B", content="banana memory")
        results = [
            FakeSearchResult(chunk=chunk_a, score=0.5),
            FakeSearchResult(chunk=chunk_b, score=0.4),
        ]
        adapter = _make_mcp_adapter(results)

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fb.db"
            tracker = FeedbackTracker(config=_make_config(), db_path=db_path)
            engine = SurfacingEngine(
                config=_make_config(cooldown_seconds=0),
                mcp_adapter=adapter,
                feedback_tracker=tracker,
            )

            # First surface — populates cache with [mid-A, mid-B].
            out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "apple memory" in out1
            assert "banana memory" in out1

            import re

            match = re.search(r"surfacing_id[:=]\s*\"?([a-f0-9]{16})", out1)
            assert match, "surfacing_id not found in first output"
            first_sid = match.group(1)

            # Rate mid-A as not_relevant.
            await engine.handle_feedback(first_sid, "not_relevant", memory_id="mid-A")

            # Second surface hits the cache; mid-A must be filtered out.
            out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "apple memory" not in out2
            assert "banana memory" in out2

            tracker.close()

    async def test_cache_hit_filtered_to_empty_passes_response_through(self):
        """If every cached memory is invalidated, ``_render_cached`` returns
        the original response unchanged (no injection, no orphan event)."""
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        chunk_a = FakeChunk(id="mid-A", content="apple memory")
        results = [FakeSearchResult(chunk=chunk_a, score=0.5)]
        adapter = _make_mcp_adapter(results)

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fb.db"
            tracker = FeedbackTracker(config=_make_config(), db_path=db_path)
            engine = SurfacingEngine(
                config=_make_config(cooldown_seconds=0),
                mcp_adapter=adapter,
                feedback_tracker=tracker,
            )

            out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            import re

            match = re.search(r"surfacing_id[:=]\s*\"?([a-f0-9]{16})", out1)
            assert match
            first_sid = match.group(1)

            await engine.handle_feedback(first_sid, "not_relevant", memory_id="mid-A")

            out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            # Fully filtered — response unchanged (no surfacing block injected).
            assert out2 == LONG_RESPONSE
            assert "apple memory" not in out2

            tracker.close()

    async def test_invalidation_keyed_by_server_tool_not_global(self):
        """Invalidating (srv-A, tool-X, mid) must not affect (srv-B, tool-X, mid)
        or (srv-A, tool-Y, mid) — the key is the full triple."""
        adapter = _make_mcp_adapter([])
        tracker = self._make_tracker(server="srv-A", tool="tool-X", memory_ids=["mid-1"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-1", "not_relevant", memory_id="mid-1")

        assert ("srv-A", "tool-X", "mid-1") in engine._invalidated_ids
        assert ("srv-B", "tool-X", "mid-1") not in engine._invalidated_ids
        assert ("srv-A", "tool-Y", "mid-1") not in engine._invalidated_ids

    async def test_invalidated_ids_fifo_cap_evicts_oldest(self):
        """When ``_invalidated_ids`` exceeds its cap, oldest entries evict first."""
        adapter = _make_mcp_adapter([])
        tracker = self._make_tracker(memory_ids=["mid-X"])
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )
        engine._invalidated_ids_max = 10  # shrink for test speed

        for i in range(15):
            tracker.store.get_surfacing_event = MagicMock(
                return_value={
                    "server": "gh",
                    "tool": "read_file",
                    "memory_ids": [f"mid-{i}"],
                }
            )
            await engine.handle_feedback(f"sid-{i}", "not_relevant", memory_id=f"mid-{i}")

        # Overflow triggers bulk prune to half the cap.
        assert len(engine._invalidated_ids) <= 10
        # Oldest entries evicted; newest retained.
        assert ("gh", "read_file", "mid-0") not in engine._invalidated_ids
        assert ("gh", "read_file", "mid-14") in engine._invalidated_ids

    async def test_missing_event_skips_invalidation(self):
        """If ``get_surfacing_event`` returns None, handle_feedback does not crash
        and does not pollute ``_invalidated_ids`` with a phantom tuple."""
        adapter = _make_mcp_adapter([])
        tracker = MagicMock()
        tracker.record_feedback = MagicMock(
            return_value="Error: surfacing event 'sid-ghost' not found"
        )
        tracker.store = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=set())
        tracker.store.get_surfacing_event = MagicMock(return_value=None)
        tracker.store.mark_surfaced = MagicMock()

        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        await engine.handle_feedback("sid-ghost", "not_relevant", memory_id="mid-A")

        assert engine._invalidated_ids == {}


class TestConcurrentSurfacedIdsDedup:
    """Dedup invariant: each memory surfaced at most once per session, even
    under concurrency (engine.py:62 / L256 / docstring).

    The final dedup check and ID reservation must have no await between them.
    Scratchpad I/O happens before both, so concurrent queries must recheck
    the IDs after that I/O before deciding what to deliver."""

    def _make_tracker(self):
        tracker = MagicMock()
        tracker.record_feedback = MagicMock(return_value="ok")
        tracker.store = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=set())
        tracker.store.mark_surfaced = MagicMock()
        tracker.record_surfacing = MagicMock()
        return tracker

    async def test_concurrent_surface_same_memory_dedups(self):
        shared_chunk = FakeChunk(id="mem-shared", content="the shared memory content")
        results = [FakeSearchResult(chunk=shared_chunk, score=0.9)]
        adapter = _make_mcp_adapter(results)

        async def slow_scratch(**_kwargs):
            await asyncio.sleep(0.01)
            return []

        adapter.scratch_list = AsyncMock(side_effect=slow_scratch)
        adapter.increment_access = AsyncMock()

        tracker = self._make_tracker()
        engine = SurfacingEngine(
            config=_make_config(include_session_context=True),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        out_a, out_b = await asyncio.gather(
            engine.surface(
                "gh",
                "read_file",
                {"path": "src/a.py", "_context_query": "Flask application architecture"},
                LONG_RESPONSE,
            ),
            engine.surface(
                "gh",
                "search",
                {"path": "src/b.py", "_context_query": "Django application routes"},
                LONG_RESPONSE,
            ),
        )

        appears_in_a = "the shared memory content" in out_a
        appears_in_b = "the shared memory content" in out_b
        assert adapter.search.await_count == 2
        assert adapter.scratch_list.await_count == 2
        assert appears_in_a or appears_in_b, "one caller must receive the eligible memory"
        assert not (appears_in_a and appears_in_b), (
            "Session dedup violated under concurrency: shared memory surfaced "
            "in both concurrent responses"
        )


class TestMaybeCleanupExpired:
    """Integration: _maybe_cleanup_expired() scheduling from surface()."""

    def _make_tracker(self):
        tracker = MagicMock()
        tracker.store = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=set())
        tracker.store.mark_surfaced = MagicMock()
        tracker.store.cleanup_expired = MagicMock(return_value=0)
        tracker.store.cleanup_expired_queries = MagicMock(return_value=0)
        tracker.store.delete_events_older_than = MagicMock(return_value=0)
        tracker.store.record_surfacing_event = MagicMock()
        return tracker

    async def test_cleanup_called_once_per_interval(self):
        """Two surface() calls within the interval → cleanup runs only once."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        # Set last_cleanup to the past so first call triggers cleanup
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        assert tracker.store.cleanup_expired.call_count == 1

        # Second call within interval — should NOT trigger cleanup again
        engine._cache.clear()
        await engine.surface(
            "s",
            "read_file",
            {"path": "/other", "_context_query": "different query for testing"},
            LONG_RESPONSE,
        )
        await engine.drain_store_writes()
        assert tracker.store.cleanup_expired.call_count == 1

    async def test_cleanup_fires_again_after_interval(self):
        """Advance the clock past the interval → cleanup runs again."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        assert tracker.store.cleanup_expired.call_count == 1

        # Simulate clock advancing past the 1-hour interval
        engine._last_cleanup = time.monotonic() - 7200
        engine._cache.clear()
        await engine.surface(
            "s",
            "read_file",
            {"path": "/z", "_context_query": "another query for clock test"},
            LONG_RESPONSE,
        )
        await engine.drain_store_writes()
        assert tracker.store.cleanup_expired.call_count == 2

    async def test_cleanup_skipped_when_ttl_zero(self):
        """dedup_ttl_seconds=0 disables cleanup entirely."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        tracker.store.cleanup_expired.assert_not_called()

    async def test_cleanup_skipped_when_no_tracker(self):
        """No feedback_tracker → cleanup never fires."""
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=None,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        # No tracker → no cleanup call possible

    async def test_cleanup_exception_does_not_break_surface(self):
        """cleanup_expired() raising should be caught, surface() continues."""
        tracker = self._make_tracker()
        tracker.store.cleanup_expired = MagicMock(side_effect=RuntimeError("DB locked"))
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        output = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        # Should not crash — cleanup error is swallowed
        assert "mem" in output
        await engine.drain_store_writes()
        tracker.store.cleanup_expired.assert_called_once()

    # ── #352 part 2: query retention branch ────────────────────────────

    async def test_query_retention_runs_when_enabled(self):
        """``query_retention_days > 0`` triggers ``cleanup_expired_queries``
        with the configured window in seconds."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600, query_retention_days=30),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        tracker.store.cleanup_expired_queries.assert_called_once_with(30 * 86400.0)

    async def test_query_retention_skipped_when_zero(self):
        """``query_retention_days=0`` disables the retention branch even
        when dedup cleanup is on — operators who want indefinite query
        retention keep the column populated."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600, query_retention_days=0),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        tracker.store.cleanup_expired_queries.assert_not_called()

    async def test_retention_runs_even_when_dedup_disabled(self):
        """Retention is independent of dedup — ``dedup_ttl_seconds=0`` must
        not suppress query-column nulling. The old guard short-circuited
        on ``dedup_ttl_seconds <= 0`` and would have skipped retention
        entirely; this test pins the independent-sub-tasks contract."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, query_retention_days=7),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        tracker.store.cleanup_expired.assert_not_called()
        tracker.store.cleanup_expired_queries.assert_called_once_with(7 * 86400.0)

    async def test_retention_exception_is_swallowed(self):
        """A misbehaving ``cleanup_expired_queries`` must not break
        surface() — symmetric to the dedup-cleanup exception path."""
        tracker = self._make_tracker()
        tracker.store.cleanup_expired_queries = MagicMock(side_effect=RuntimeError("locked"))
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, query_retention_days=7),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "mem" in out
        await engine.drain_store_writes()
        tracker.store.cleanup_expired_queries.assert_called_once()

    # ── #584: row-deletion retention branch ────────────────────────────

    async def test_stats_retention_runs_when_enabled(self):
        """``stats_retention_days > 0`` triggers ``delete_events_older_than``
        with the configured window in seconds, independent of dedup."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, stats_retention_days=90),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        # Construction runs a startup retention pass (#584); reset so this test
        # asserts only the surface()-triggered call.
        tracker.store.delete_events_older_than.reset_mock()
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        tracker.store.delete_events_older_than.assert_called_once_with(90 * 86400.0)

    async def test_stats_retention_skipped_when_zero(self):
        """``stats_retention_days=0`` disables the row-deletion branch."""
        tracker = self._make_tracker()
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=3600, stats_retention_days=0),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        engine._last_cleanup = time.monotonic() - 7200

        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        await engine.drain_store_writes()
        tracker.store.delete_events_older_than.assert_not_called()

    async def test_stats_retention_exception_is_swallowed(self):
        """A misbehaving ``delete_events_older_than`` must not break surface()."""
        tracker = self._make_tracker()
        tracker.store.delete_events_older_than = MagicMock(side_effect=RuntimeError("locked"))
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, stats_retention_days=90),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        # The startup retention pass (#584) also hits the raising mock and must
        # itself be swallowed (construction did not raise); reset so the assert
        # below counts only the surface()-triggered call.
        tracker.store.delete_events_older_than.reset_mock()
        engine._last_cleanup = time.monotonic() - 7200

        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "mem" in out
        await engine.drain_store_writes()
        tracker.store.delete_events_older_than.assert_called_once()

    async def test_stats_retention_runs_at_startup(self):
        """#584: retention runs once at engine construction, so a
        ``stm_surfacing_stats`` read before the first ``surface()`` fires after
        a restart still sees a bounded table."""
        tracker = self._make_tracker()
        # Still inline, deliberately: the startup sweep runs while the engine
        # is being constructed, before any request can be served, so there is
        # no loop to protect and nothing to drain (#996).
        SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, stats_retention_days=90),
            mcp_adapter=_make_mcp_adapter([]),
            feedback_tracker=tracker,
        )
        tracker.store.delete_events_older_than.assert_called_once_with(90 * 86400.0)

    def test_no_startup_retention_when_disabled(self):
        """``stats_retention_days=0`` skips the startup pass as well."""
        tracker = self._make_tracker()
        SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, stats_retention_days=0),
            mcp_adapter=_make_mcp_adapter([]),
            feedback_tracker=tracker,
        )
        tracker.store.delete_events_older_than.assert_not_called()

    async def test_startup_retention_failure_does_not_break_construction(self):
        """A raising ``delete_events_older_than`` at startup is swallowed so the
        engine still constructs."""
        tracker = self._make_tracker()
        tracker.store.delete_events_older_than = MagicMock(side_effect=RuntimeError("locked"))
        engine = SurfacingEngine(
            config=_make_config(dedup_ttl_seconds=0, stats_retention_days=90),
            mcp_adapter=_make_mcp_adapter([]),
            feedback_tracker=tracker,
        )
        assert engine is not None
        await engine.drain_store_writes()
        tracker.store.delete_events_older_than.assert_called_once()


class TestSurfacingEngineStop:
    """Verify stop() drains background webhook tasks cleanly."""

    async def test_stop_cancels_pending_background_tasks(self):
        """Pending tasks are cancelled and drained."""
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([]),
        )

        async def never_completes():
            await asyncio.sleep(100)

        t1 = asyncio.create_task(never_completes())
        t2 = asyncio.create_task(never_completes())
        engine._background_tasks.add(t1)
        engine._background_tasks.add(t2)

        await engine.stop()

        assert t1.cancelled()
        assert t2.cancelled()
        assert len(engine._background_tasks) == 0

    async def test_stop_is_idempotent_with_no_tasks(self):
        """stop() with no pending tasks is a no-op and does not raise."""
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([]),
        )

        await engine.stop()
        await engine.stop()  # second call should also be safe


class TestWebhookExceptionPaths:
    """Verify `_on_webhook_done` handles failures without re-raising or leaking tasks.

    `_background_tasks` are fire-and-forget: a failing webhook must not (a) crash
    the caller of `surface()`, (b) leave a dangling task in the set, or (c)
    vanish silently — the warning log is the only operator signal.
    """

    async def _run_surface_with_webhook(self, fire_mock):
        results = [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
        webhook_manager = MagicMock()
        webhook_manager.fire = fire_mock
        engine = SurfacingEngine(
            config=_make_config(fire_webhook=True),
            mcp_adapter=_make_mcp_adapter(results),
            webhook_manager=webhook_manager,
        )
        output = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        # Drain the fire-and-forget task so `_on_webhook_done` gets a chance to run.
        pending = list(engine._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return engine, output

    async def test_webhook_payload_folds_a_label_stm_does_not_know(self):
        """#1090: the payload leaves the process, so Core's label is sent only
        when STM knows it."""
        captured: dict = {}

        async def capture_fire(event, payload):
            captured.update(payload)

        results = [
            FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5, score_scale="evil\x1b[31m")
        ]
        webhook_manager = MagicMock()
        webhook_manager.fire = capture_fire
        engine = SurfacingEngine(
            config=_make_config(fire_webhook=True),
            mcp_adapter=_make_mcp_adapter(results),
            webhook_manager=webhook_manager,
        )
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        pending = list(engine._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        assert captured["score_scale"] == "unrecognized"

    async def test_webhook_payload_carries_score_scale(self):
        """#1781: the surface webhook payload names the core-reported scale."""
        captured: dict = {}

        async def capture_fire(event, payload):
            captured.update(payload)

        results = [
            FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5, score_scale="rerank")
        ]
        webhook_manager = MagicMock()
        webhook_manager.fire = capture_fire
        engine = SurfacingEngine(
            config=_make_config(fire_webhook=True),
            mcp_adapter=_make_mcp_adapter(results),
            webhook_manager=webhook_manager,
        )
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        pending = list(engine._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        assert captured["score_scale"] == "rerank"

    @pytest.mark.parametrize("persist", [True, False])
    async def test_webhook_query_follows_persist_query_text(self, persist):
        """The webhook carries the query in the form that is persisted: the raw
        text by default, the ``hmac-sha256:`` digest when ``persist_query_text`` is off."""
        captured: dict = {}

        async def capture_fire(event, payload):
            captured.update(payload)

        webhook_manager = MagicMock()
        webhook_manager.fire = capture_fire
        engine = SurfacingEngine(
            config=_make_config(fire_webhook=True, persist_query_text=persist),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(content="mem"), score=0.5)]
            ),
            webhook_manager=webhook_manager,
        )
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        pending = list(engine._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        raw = engine._mcp_adapter.search.call_args.kwargs["query"]
        assert raw and not raw.startswith("hmac-sha256:")
        assert captured["query"] == (raw if persist else engine._persistable_query(raw))
        assert captured["query"].startswith("hmac-sha256:") is (not persist)

    async def test_webhook_http_error_is_logged_not_raised(self, caplog):
        """fire() raising (simulating HTTP 500) → warning logged, caller unaffected."""

        async def failing_fire(*args, **kwargs):
            raise RuntimeError("simulated 500 Internal Server Error")

        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            engine, output = await self._run_surface_with_webhook(failing_fire)

        assert "Relevant Memories" in output  # surface() returned normally
        assert len(engine._background_tasks) == 0  # task cleaned up
        assert any(
            "Webhook fire-and-forget task failed" in rec.message for rec in caplog.records
        ), "webhook failure must be logged as a warning"

    async def test_webhook_timeout_is_logged_not_raised(self, caplog):
        """fire() raising TimeoutError is treated the same as any other exception."""

        async def timeout_fire(*args, **kwargs):
            raise TimeoutError("webhook POST timed out")

        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            engine, _ = await self._run_surface_with_webhook(timeout_fire)

        assert len(engine._background_tasks) == 0
        assert any("Webhook fire-and-forget task failed" in rec.message for rec in caplog.records)

    async def test_webhook_success_no_warning_logged(self, caplog):
        """Happy path: fire() returns cleanly, no warning produced."""

        async def ok_fire(*args, **kwargs):
            return None

        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            engine, _ = await self._run_surface_with_webhook(ok_fire)

        assert len(engine._background_tasks) == 0
        assert not any(
            "Webhook fire-and-forget task failed" in rec.message for rec in caplog.records
        )

    async def test_webhook_cancelled_does_not_log_failure(self, caplog):
        """A cancelled task must NOT be logged as a failure — cancellation is
        an expected shutdown path, not an error."""
        webhook_manager = MagicMock()

        # fire() blocks forever so we can cancel it mid-flight.
        async def blocking_fire(*args, **kwargs):
            await asyncio.sleep(100)

        webhook_manager.fire = blocking_fire
        engine = SurfacingEngine(
            config=_make_config(fire_webhook=True),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(chunk=FakeChunk(), score=0.5)]),
            webhook_manager=webhook_manager,
        )

        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
            await engine.stop()  # cancels and drains

        assert len(engine._background_tasks) == 0
        assert not any(
            "Webhook fire-and-forget task failed" in rec.message for rec in caplog.records
        ), "cancelled tasks must not be logged as failures"
        assert len(engine._background_tasks) == 0


class TestLtmHintsObservability:
    """B3 — parent trust-UX hints are surfaced to operators via INFO log and
    optional TokenTracker snapshot; they are NOT forwarded to the downstream
    agent (prepend body is unchanged). See B3 plan § 'forward hints'."""

    async def test_hints_logged_at_info_when_non_empty(self, caplog):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(), score=0.5)],
                hints=["2 results filtered by namespace"],
            ),
        )
        with caplog.at_level("INFO", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        matching = [r for r in caplog.records if "LTM hints for" in r.message]
        assert len(matching) == 1
        assert matching[0].levelname == "INFO"
        # A count, not Core's text (#1082).
        assert matching[0].message == "LTM hints for s/read_file: 1 hint(s)"

    async def test_no_log_when_hints_empty(self, caplog):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(), score=0.5)],
                hints=[],
            ),
        )
        with caplog.at_level("INFO", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert not any("LTM hints for" in r.message for r in caplog.records)

    async def test_hints_logged_even_when_results_empty(self, caplog):
        """Operator-observability fires independently of result filtering —
        a "3 filtered before you got here" hint matters even when SURFACE
        ultimately injects nothing."""
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                results=[],
                hints=["All 5 candidates below min_score"],
            ),
        )
        with caplog.at_level("INFO", logger="memtomem_stm.surfacing.engine"):
            out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        # Prepend body unchanged — hints are not forwarded to downstream.
        assert out == LONG_RESPONSE
        assert any(r.message == "LTM hints for s/read_file: 1 hint(s)" for r in caplog.records)

    async def test_hints_forwarded_to_token_tracker_when_provided(self):
        tracker = MagicMock()
        tracker.record_hints = MagicMock()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(), score=0.5)],
                hints=["notice A", "notice B"],
            ),
            token_tracker=tracker,
        )
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        tracker.record_hints.assert_called_once_with(["notice A", "notice B"])

    async def test_token_tracker_absent_is_not_fatal(self, caplog):
        """Engine must log INFO even when no tracker is wired — observability
        path degrades open, never crashes a proxy response."""
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(), score=0.5)],
                hints=["standalone notice"],
            ),
            token_tracker=None,
        )
        with caplog.at_level("INFO", logger="memtomem_stm.surfacing.engine"):
            out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        # Response still normal, log still fired.
        assert "Relevant Memories" in out or out == LONG_RESPONSE
        assert any("LTM hints for" in r.message for r in caplog.records)

    async def test_token_tracker_failure_is_swallowed(self, caplog):
        """A misbehaving tracker must not break the proxy response path."""
        tracker = MagicMock()
        tracker.record_hints = MagicMock(side_effect=RuntimeError("tracker boom"))
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(), score=0.5)],
                hints=["notice"],
            ),
            token_tracker=tracker,
        )
        # Must not raise
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out is not None


class TestPerToolMinScoreOverride:
    """Per-tool `ToolSurfacingConfig.min_score` must win over the auto-tuner
    and over the falsy-check trap on 0.0. Precedence: tool_cfg.min_score >
    auto-tuned value > global default."""

    def _make_tracker(self, tmp_path: Path, config: SurfacingConfig):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        return FeedbackTracker(config=config, db_path=tmp_path / "fb.db")

    async def test_per_tool_override_wins_when_auto_tune_enabled(self, tmp_path: Path):
        """tool_cfg.min_score=0.1 must filter results with score=0.05 even
        though global default is 0.02 and auto-tune default min would accept."""
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        config = _make_config(
            auto_tune_enabled=True,
            min_score=0.02,
            context_tools={"read_file": ToolSurfacingConfig(min_score=0.1)},
        )
        tracker = self._make_tracker(tmp_path, config)
        try:
            engine = SurfacingEngine(
                config=config,
                mcp_adapter=_make_mcp_adapter(
                    [FakeSearchResult(chunk=FakeChunk(content="below override"), score=0.05)]
                ),
                feedback_tracker=tracker,
            )
            out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert out == LONG_RESPONSE, (
                "per-tool min_score=0.1 must filter score=0.05; got injection"
            )
        finally:
            tracker.close()

    async def test_per_tool_override_skips_auto_tune_learning(self, tmp_path: Path):
        """When a per-tool override is set, the auto-tuner must not learn
        (write to _adjustments) for that tool, even if feedback would
        otherwise trigger an adjustment. A control tool without override
        still gets adjusted."""
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        config = _make_config(
            auto_tune_enabled=True,
            auto_tune_min_samples=3,
            min_score=0.02,
            context_tools={"read_file": ToolSurfacingConfig(min_score=0.1)},
        )
        tracker = self._make_tracker(tmp_path, config)
        try:
            # Seed feedback that would trigger an auto-tune raise (>60%
            # not_relevant) for BOTH the overridden tool and a control tool.
            for i, tool_name in enumerate(["read_file", "list_dir"]):
                sid = f"seed-{i}"
                tracker.store.record_surfacing(sid, "gh", tool_name, "q", ["m1"], [0.5])
                for _ in range(5):
                    tracker.store.record_feedback(sid, "not_relevant")

            engine = SurfacingEngine(
                config=config,
                mcp_adapter=_make_mcp_adapter([FakeSearchResult(chunk=FakeChunk(), score=0.5)]),
                feedback_tracker=tracker,
            )
            # Exercise the overridden tool — should NOT invoke maybe_adjust.
            await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "read_file" not in engine._auto_tuner._adjustments, (
                "auto-tuner must not learn for a tool with a per-tool override"
            )

            # Control: a tool WITHOUT override still gets adjusted.
            await engine.surface(
                "gh",
                "list_dir",
                {"path": "src/", "_context_query": "Flask application architecture"},
                LONG_RESPONSE,
            )
            assert engine._auto_tuner._adjustments.get("list_dir", 0) > 0.02, (
                "control tool should have been raised above global default"
            )
        finally:
            tracker.close()

    async def test_per_tool_override_zero_respected(self, tmp_path: Path):
        """Regression for the falsy-check trap: tool_cfg.min_score=0.0 is a
        valid explicit override (Field ge=0.0). Must NOT fall through to
        global default."""
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        config = _make_config(
            auto_tune_enabled=False,
            min_score=0.5,  # high global; tool_cfg should lower it to 0.0
            context_tools={"read_file": ToolSurfacingConfig(min_score=0.0)},
        )
        engine = SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(content="barely any score"), score=0.01)]
            ),
        )
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "barely any score" in out, (
            "per-tool min_score=0.0 must be respected (is-not-None, not truthy)"
        )

    async def test_per_tool_override_drives_bucket_floor(self):
        """Bucket labels must use the same per-tool floor that filtered results."""
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        config = _make_config(
            auto_tune_enabled=False,
            min_score=0.03,
            context_tools={"read_file": ToolSurfacingConfig(min_score=0.6)},
        )
        engine = SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(content="near override floor"), score=0.70)]
            ),
        )

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "[weak]: near override floor" in out
        assert "[strong]: near override floor" not in out

    async def test_auto_tuned_min_score_drives_bucket_floor(self, tmp_path: Path):
        """Bucket labels must use the adjusted AutoTuner floor, not the global default."""
        config = _make_config(
            auto_tune_enabled=True,
            auto_tune_min_samples=3,
            auto_tune_score_ceiling=0.6,
            auto_tune_score_increment=0.57,
            min_score=0.03,
        )
        tracker = self._make_tracker(tmp_path, config)
        try:
            tracker.store.record_surfacing("seed-auto", "gh", "read_file", "q", ["m1"], [0.5])
            for _ in range(5):
                tracker.store.record_feedback("seed-auto", "not_relevant")

            engine = SurfacingEngine(
                config=config,
                # Stamped ceiling 1.0 keeps the synthetic 0.6 raise legal
                # (#1062 caps raises at the batch's RRF reference ceiling) and
                # leaves the bucket band at [floor, 1.0].
                mcp_adapter=_make_mcp_adapter(
                    [
                        FakeSearchResult(
                            chunk=FakeChunk(content="near tuned floor"),
                            score=0.70,
                            score_scale="rrf",
                            score_ceiling=1.0,
                        )
                    ]
                ),
                feedback_tracker=tracker,
            )

            out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

            assert engine._auto_tuner.get_effective_min_score("read_file") == 0.6
            assert "[weak]: near tuned floor" in out
            assert "[strong]: near tuned floor" not in out
        finally:
            tracker.close()


class TestDefaultMinScoreOnRrfScale:
    """#875 — the default floor admits two-leg agreement, rejects single-leg.

    Drives the real ``surface()`` path with RRF-shaped scores rather than
    inspecting the constant, so the filter at the end of the pipeline is what
    gets pinned. ``_make_config`` overrides ``min_score`` for every other test
    in this module, so these build the config from the production default.
    """

    RRF_K = 60
    CANDIDATES = 50

    @classmethod
    def _default_config(cls, **overrides):
        cfg = _make_config(**overrides)
        return cfg.model_copy(update={"min_score": SurfacingConfig().min_score})

    @classmethod
    def _engine(cls, score: float, *, min_score: float | None = None):
        result = FakeSearchResult(
            chunk=FakeChunk(content="rrf shaped candidate"),
            score=score,
            score_scale="rrf",
        )
        config = cls._default_config() if min_score is None else _make_config(min_score=min_score)
        return SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter([result]),
        )

    async def test_worst_two_leg_agreement_surfaces(self):
        """Last place in both legs: 2/(k+C) still clears the default floor."""
        engine = self._engine(2 / (self.RRF_K + self.CANDIDATES))
        out = await engine.surface(
            "gh", "read_file", {"_context_query": "two leg agreement query"}, LONG_RESPONSE
        )
        assert "rrf shaped candidate" in out

    async def test_best_single_leg_hit_is_filtered(self):
        """Rank 1 in one leg only: 1/(k+1) stays below the default floor.

        Same query as the surfacing case above, so the only difference
        between the two outcomes is the score.
        """
        engine = self._engine(1 / (self.RRF_K + 1))
        out = await engine.surface(
            "gh", "read_file", {"_context_query": "two leg agreement query"}, LONG_RESPONSE
        )
        assert out == LONG_RESPONSE

    async def test_positive_control_old_default_filtered_the_agreement(self):
        """The same two-leg batch under the pre-#875 default surfaced nothing,
        so the test above is pinning the new default and not the pipeline."""
        engine = self._engine(2 / (self.RRF_K + self.CANDIDATES), min_score=0.03)
        out = await engine.surface(
            "gh", "read_file", {"_context_query": "two leg agreement query"}, LONG_RESPONSE
        )
        assert out == LONG_RESPONSE


class TestScoreScaleDiagnostic:
    @staticmethod
    def _engine(*, score: float = 0.016, tracker=None, min_score: float = 0.03):
        result = FakeSearchResult(chunk=FakeChunk(content="low-score candidate"), score=score)
        config = _make_config(
            min_score=min_score,
            dedup_ttl_seconds=0,
            stats_retention_days=0,
        )
        return SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter([result]),
            feedback_tracker=tracker,
        )

    async def test_fifth_search_warns_once_and_persists_every_saturated_search(self, caplog):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)

        with caplog.at_level(logging.WARNING):
            for i in range(6):
                await engine.surface(
                    "gh",
                    "read_file",
                    {"_context_query": f"distinct low score query {i}"},
                    LONG_RESPONSE,
                )

        warnings = [r.message for r in caplog.records if "score-scale mismatch" in r.message]
        assert len(warnings) == 1
        assert "observed ceiling=0.0160" in warnings[0]
        assert "min_score=0.0300" in warnings[0]
        # Searches 5 and 6 are both saturated, and each writes: the durable
        # row is shared with peer processes, so persistence cannot be latched
        # to the once-per-episode WARNING (#944).
        await engine.drain_store_writes()
        assert (
            tracker.record_diagnostic.call_args_list
            == [call("gh", "read_file", "score_ceiling_below_min", at=ANY)] * 2
        )

    async def test_empty_recovery_and_threshold_change_reset_episode(self, caplog):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = [FakeSearchResult(chunk=FakeChunk(), score=0.016)]
        equal = [FakeSearchResult(chunk=FakeChunk(), score=0.03)]

        with caplog.at_level(logging.WARNING):
            for _ in range(4):
                engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", [], 0.03)
            for _ in range(4):
                engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", equal, 0.03)
            for _ in range(4):
                engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", low, 0.04)

        assert not [r for r in caplog.records if "score-scale mismatch" in r.message]
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_not_called()
        assert engine._score_scale_streaks[("gh", "read_file")].count == 1
        assert engine._score_scale_streaks[("gh", "read_file")].threshold == 0.04

    async def test_streak_isolated_by_server_and_tool_and_rearms(self):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = [FakeSearchResult(chunk=FakeChunk(), score=0.016)]
        healthy = [FakeSearchResult(chunk=FakeChunk(), score=0.03)]

        for _ in range(5):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
        for _ in range(4):
            engine._observe_score_scale("gitlab", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "search", low, 0.03)
        engine._observe_score_scale("gh", "read_file", healthy, 0.03)
        for _ in range(5):
            engine._observe_score_scale("gh", "read_file", low, 0.03)

        await engine.drain_store_writes()
        assert tracker.record_diagnostic.call_count == 2
        assert engine._score_scale_streaks[("gitlab", "read_file")].count == 4
        assert engine._score_scale_streaks[("gh", "search")].count == 4

    async def test_every_healthy_observation_closes_both_kinds(self):
        """Unlatched by design (#944): a peer process can reopen the episode
        between two healthy observations, so this process must keep writing.
        The store's WHERE guard makes the repeat inert."""
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        healthy = [FakeSearchResult(chunk=FakeChunk(), score=0.03)]
        low = [FakeSearchResult(chunk=FakeChunk(), score=0.016)]

        engine._observe_score_scale("gh", "read_file", healthy, 0.03)
        engine._observe_score_scale("gh", "read_file", healthy, 0.03)
        await engine.drain_store_writes()
        assert tracker.record_diagnostic_recoveries.call_count == 2
        assert tracker.record_diagnostic_recoveries.call_args == call(
            "gh", "read_file", DIAGNOSTIC_KINDS, recovered_at=ANY
        )

        engine._observe_score_scale("gh", "read_file", low, 0.03)
        engine._observe_score_scale("gh", "read_file", healthy, 0.03)
        await engine.drain_store_writes()
        assert tracker.record_diagnostic_recoveries.call_count == 3

    async def test_non_finite_score_resets_without_warning(self):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = [FakeSearchResult(chunk=FakeChunk(), score=0.016)]
        invalid = [FakeSearchResult(chunk=FakeChunk(), score=float("nan"))]

        for _ in range(4):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
        engine._observe_score_scale("gh", "read_file", invalid, 0.03)

        assert ("gh", "read_file") not in engine._score_scale_streaks
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_not_called()

    async def test_cache_hit_does_not_advance_streak(self):
        engine = self._engine()
        args = {"_context_query": "same low score query"}

        await engine.surface("gh", "read_file", args, LONG_RESPONSE)
        await engine.surface("gh", "read_file", args, LONG_RESPONSE)

        assert engine._score_scale_streaks[("gh", "read_file")].count == 1

    async def test_dependency_outcome_resets_streak(self):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low_result = [FakeSearchResult(chunk=FakeChunk(), score=0.016)]
        engine._mcp_adapter.search.side_effect = (
            [(low_result, [], "ok")] * 4
            + [([], [], "transport_error")]
            + [(low_result, [], "ok")] * 5
        )

        for i in range(10):
            await engine.surface(
                "gh",
                "read_file",
                {"_context_query": f"dependency reset query {i}"},
                LONG_RESPONSE,
            )

        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_ceiling_below_min", at=ANY
        )

    async def test_without_tracker_still_logs_safely(self, caplog):
        engine = self._engine()
        with caplog.at_level(logging.WARNING):
            for i in range(5):
                await engine.surface(
                    "gh",
                    "read_file",
                    {"_context_query": f"no tracker low query {i}"},
                    LONG_RESPONSE,
                )
        assert sum("score-scale mismatch" in r.message for r in caplog.records) == 1

    async def test_diagnostic_persistence_failure_keeps_passthrough(self):
        tracker = MagicMock()
        tracker.record_diagnostic.side_effect = RuntimeError("sqlite unavailable")
        engine = self._engine(tracker=tracker)

        outputs = []
        for i in range(5):
            outputs.append(
                await engine.surface(
                    "gh",
                    "read_file",
                    {"_context_query": f"persistence failure query {i}"},
                    LONG_RESPONSE,
                )
            )

        assert outputs == [LONG_RESPONSE] * 5
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once()


class TestReportedScoreScale:
    """Core-reported ``score_scale`` (#1781): definitive mismatch diagnostic,
    telemetry threading, and the stats snapshot. These call
    ``_observe_score_scale`` directly with the default
    ``filter_suspended=False`` — i.e. the filter-applies path (gate disabled
    or per-tool pin); the scale gate itself is covered by
    ``TestScaleGatedMinScore``."""

    @staticmethod
    def _low(scale: str | None, *, reranker: str | None = None, score: float = -0.17):
        return [
            FakeSearchResult(chunk=FakeChunk(), score=score, score_scale=scale, reranker=reranker)
        ]

    @staticmethod
    def _engine(tracker=None, results=None):
        config = _make_config(min_score=0.03, dedup_ttl_seconds=0, stats_retention_days=0)
        return SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter(results or []),
            feedback_tracker=tracker,
        )

    async def test_known_non_rrf_scale_fires_mismatch_immediately(self, caplog):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = self._low("rerank", reranker="BAAI/bge-reranker-v2-m3")

        with caplog.at_level(logging.WARNING):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", low, 0.03)

        warnings = [r.message for r in caplog.records if "score-scale mismatch" in r.message]
        assert len(warnings) == 1  # once per episode, no streak of 5 needed
        assert "score_scale='rerank'" in warnings[0]
        # Presence only: the model ID is Core's text, not STM's (#1090).
        assert "(reranker reported)" in warnings[0]
        assert "BAAI" not in caplog.text
        # WARNS once, PERSISTS twice: the durable row is shared, so each
        # mismatched observation must reopen it (#944).
        await engine.drain_store_writes()
        assert (
            tracker.record_diagnostic.call_args_list
            == [call("gh", "read_file", "score_scale_mismatch", at=ANY)] * 2
        )
        # The named scale supersedes streak evidence entirely.
        assert ("gh", "read_file") not in engine._score_scale_streaks

    async def test_all_non_rrf_labels_fire_definitively(self):
        for scale in ("rerank", "bm25", "dense", "none"):
            tracker = MagicMock()
            engine = self._engine(tracker=tracker)
            engine._observe_score_scale("gh", "read_file", self._low(scale), 0.03)
            await engine.drain_store_writes()
            tracker.record_diagnostic.assert_called_once_with(
                "gh", "read_file", "score_scale_mismatch", at=ANY
            )

    async def test_rrf_confirmed_scale_keeps_streak_of_five(self, caplog):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = self._low("rrf", score=0.016)

        with caplog.at_level(logging.WARNING):
            for _ in range(4):
                engine._observe_score_scale("gh", "read_file", low, 0.03)
            await engine.drain_store_writes()
            tracker.record_diagnostic.assert_not_called()
            engine._observe_score_scale("gh", "read_file", low, 0.03)

        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_ceiling_below_min", at=ANY
        )
        warnings = [r.message for r in caplog.records if "score-scale mismatch" in r.message]
        assert "Core confirms score_scale=rrf" in warnings[0]

    async def test_unrecognized_label_stays_on_heuristic_tier(self, caplog):
        """A renamed core label must not fire the definitive diagnostic."""
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = self._low("rrf2", score=0.016)

        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                engine._observe_score_scale("gh", "read_file", low, 0.03)

        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_ceiling_below_min", at=ANY
        )
        warnings = [r.message for r in caplog.records if "score-scale mismatch" in r.message]
        assert "may be running single-leg/BM25-only" in warnings[0]

    async def test_mismatch_recovers_on_healthy_observation_and_rearms(self):
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = self._low("rerank")
        healthy = self._low("rerank", score=0.5)

        engine._observe_score_scale("gh", "read_file", low, 0.03)
        engine._observe_score_scale("gh", "read_file", healthy, 0.03)
        # One batched call closes both kinds for the key.
        await engine.drain_store_writes()
        tracker.record_diagnostic_recoveries.assert_called_once_with(
            "gh", "read_file", DIAGNOSTIC_KINDS, recovered_at=ANY
        )
        # Re-arm: a fresh below-threshold observation opens a new episode.
        engine._observe_score_scale("gh", "read_file", low, 0.03)
        await engine.drain_store_writes()
        assert tracker.record_diagnostic.call_count == 2

    async def test_recovery_write_failure_does_not_block_the_next_write(self, caplog):
        """A transient store failure must not poison the path (#944).

        The old design retried through a pending map; unlatched, the retry is
        simply the next healthy observation — but only if the failure neither
        raises out nor suppresses the log re-arm.
        """
        tracker = MagicMock()
        tracker.record_diagnostic_recoveries.side_effect = [RuntimeError("sqlite down"), None]
        engine = self._engine(tracker=tracker)
        low = self._low("rerank")
        healthy = self._low("rerank", score=0.5)

        with caplog.at_level(logging.WARNING):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", healthy, 0.03)
            # Log re-armed despite the failed write.
            assert ("gh", "read_file") not in engine._score_scale_mismatch_active
            engine._observe_score_scale("gh", "read_file", healthy, 0.03)

        await engine.drain_store_writes()
        assert tracker.record_diagnostic_recoveries.call_count == 2
        assert len([r for r in caplog.records if "score-scale mismatch" in r.message]) == 1

    async def test_diagnostic_write_failure_does_not_break_later_observations(self, caplog):
        tracker = MagicMock()
        tracker.record_diagnostic.side_effect = [RuntimeError("sqlite down"), None]
        engine = self._engine(tracker=tracker)
        low = self._low("rerank")

        with caplog.at_level(logging.WARNING):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", low, 0.03)

        await engine.drain_store_writes()
        assert tracker.record_diagnostic.call_count == 2
        assert len([r for r in caplog.records if "score-scale mismatch" in r.message]) == 1

    def test_mismatch_rearms_without_tracker(self, caplog):
        """Finding #3: with no feedback tracker (mms hook / feedback off),
        nothing is persisted at all, but a healthy observation must STILL
        re-arm the definitive-tier log — otherwise the mismatch warns at most
        once per process while the streak tier re-warns."""
        engine = self._engine(tracker=None)
        low = self._low("rerank")
        healthy = self._low("rerank", score=0.5)

        with caplog.at_level(logging.WARNING):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", healthy, 0.03)
            # Latch cleared on the healthy observation despite no persistence.
            assert ("gh", "read_file") not in engine._score_scale_mismatch_active
            engine._observe_score_scale("gh", "read_file", low, 0.03)

        warnings = [r.message for r in caplog.records if "score-scale mismatch" in r.message]
        assert len(warnings) == 2  # fired, recovered, fired again

    def test_mismatch_remedy_is_scale_specific(self, caplog):
        """A 'rerank' label points at surfacing.rerank; other non-RRF labels
        don't mention it (rerank bypass is irrelevant to bm25/dense/none).
        Neither prescribes a core upgrade (score_scale only exists on
        already-bypass-capable cores) nor a per-tool pin (the pin is clamped
        to [0, 1] and cannot express e.g. a logit scale) — with no pin
        present the remedy is the scale gate."""
        with caplog.at_level(logging.WARNING):
            self._engine(tracker=MagicMock())._observe_score_scale(
                "gh", "read_file", self._low("rerank"), 0.03
            )
            self._engine(tracker=MagicMock())._observe_score_scale(
                "gh", "read_file", self._low("bm25"), 0.03
            )
        msgs = {
            "rerank" if "score_scale='rerank'" in r.message else "bm25": r.message
            for r in caplog.records
            if "score-scale mismatch" in r.message
        }
        assert "check surfacing.rerank" in msgs["rerank"]
        assert "check surfacing.rerank" not in msgs["bm25"]
        assert "scale_gated_min_score" in msgs["bm25"]
        assert not any("pin context_tools" in m for m in msgs.values())
        assert not any("upgrade" in m for m in msgs.values())

    def test_mismatch_remedy_names_the_pin_when_pinned(self, caplog):
        """With a per-tool pin keeping the filter active on a foreign scale,
        the remedy names the pin (adjust/remove) instead of suggesting the
        gate — the gate would not apply while the pin exists."""
        config = _make_config(
            min_score=0.03,
            dedup_ttl_seconds=0,
            stats_retention_days=0,
            context_tools={"read_file": {"min_score": 0.5}},
        )
        engine = SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter([]),
            feedback_tracker=MagicMock(),
        )
        with caplog.at_level(logging.WARNING):
            engine._observe_score_scale("gh", "read_file", self._low("bm25"), 0.5)
        warnings = [r.message for r in caplog.records if "score-scale mismatch" in r.message]
        assert len(warnings) == 1
        assert "context_tools.read_file.min_score pin" in warnings[0]
        assert "adjust or remove the pin" in warnings[0]
        assert "scale_gated_min_score=true" not in warnings[0]

    async def test_mismatch_latch_survives_empty_results(self, caplog):
        """Alternating empty/below-threshold searches must not re-WARN."""
        tracker = MagicMock()
        engine = self._engine(tracker=tracker)
        low = self._low("rerank")

        with caplog.at_level(logging.WARNING):
            engine._observe_score_scale("gh", "read_file", low, 0.03)
            engine._observe_score_scale("gh", "read_file", [], 0.03)
            engine._observe_score_scale("gh", "read_file", low, 0.03)

        # The LOG latch is what survives the empty batch; the durable counter
        # tracks observations, so it advances on both low batches (#944).
        assert len([r for r in caplog.records if "score-scale mismatch" in r.message]) == 1
        await engine.drain_store_writes()
        assert tracker.record_diagnostic.call_count == 2

    async def test_record_surfacing_carries_score_scale_on_miss_and_cache_hit(self):
        tracker = MagicMock()
        surfaced = [
            FakeSearchResult(
                chunk=FakeChunk(content="stamped memory"),
                score=0.5,
                score_scale="rerank",
                reranker="fake-rr",
            )
        ]
        engine = self._engine(tracker=tracker, results=surfaced)
        args = {"_context_query": "stamped score scale query"}

        await engine.surface("gh", "read_file", args, LONG_RESPONSE)
        assert tracker.record_surfacing.call_args.kwargs["score_scale"] == "rerank"

        # Second identical query is a cache hit; the stamp rode the cache.
        await engine.surface("gh", "read_file", args, LONG_RESPONSE)
        assert tracker.record_surfacing.call_count == 2
        assert tracker.record_surfacing.call_args.kwargs["score_scale"] == "rerank"

    async def test_snapshot_exposes_last_reported_scale(self):
        surfaced = [
            FakeSearchResult(
                chunk=FakeChunk(content="stamped memory"),
                score=0.5,
                score_scale="rerank",
                reranker="fake-rr",
            )
        ]
        engine = self._engine(results=surfaced)
        snap = engine.get_min_score_snapshot()
        assert snap["score_scale"] == {
            "last_reported": None,
            "reranker": None,
            "gate_enabled": True,
            "filter_suspended": False,
        }

        await engine.surface(
            "gh", "read_file", {"_context_query": "snapshot scale query"}, LONG_RESPONSE
        )
        snap = engine.get_min_score_snapshot()
        assert snap["score_scale"] == {
            "last_reported": "rerank",
            "reranker": "fake-rr",
            "gate_enabled": True,
            "filter_suspended": True,
        }

    async def test_unstamped_search_keeps_last_reported_scale(self):
        """Compose/compact traffic (no stamp) must not flip the line to unknown."""
        tracker = MagicMock()
        surfaced = [
            FakeSearchResult(
                chunk=FakeChunk(content="stamped memory"), score=0.5, score_scale="rrf"
            )
        ]
        engine = self._engine(tracker=tracker, results=surfaced)
        await engine.surface(
            "gh", "read_file", {"_context_query": "first stamped query"}, LONG_RESPONSE
        )

        engine._mcp_adapter.search = AsyncMock(
            return_value=(
                [FakeSearchResult(chunk=FakeChunk(content="unstamped memory"), score=0.5)],
                [],
                "ok",
            )
        )
        await engine.surface(
            "gh", "read_file", {"_context_query": "second unstamped query"}, LONG_RESPONSE
        )
        snap = engine.get_min_score_snapshot()
        assert snap["score_scale"]["last_reported"] == "rrf"
        # The unstamped row still records honestly: its own scale is unknown.
        assert tracker.record_surfacing.call_args.kwargs["score_scale"] is None


class TestScoreScaleMapsAreBounded:
    """#880 — the five score-scale tripwire maps are FIFO-capped.

    Their keys are ``(server, tool)`` pairs built from the upstream-advertised
    tool catalogue (rebuilt on every reconnect since #917) or, on the
    hook/daemon path, from the client-supplied host-native tool name — not
    from any configured tool set. Three of them shed a key only when a durable
    recovery UPDATE succeeds, which a trackerless engine can never do, so
    without a cap they grow for the life of the process.
    """

    @staticmethod
    def _engine(*, tracker=None, **cfg_overrides):
        return SurfacingEngine(
            config=_make_config(**cfg_overrides),
            mcp_adapter=_make_mcp_adapter([]),
            feedback_tracker=tracker,
        )

    @staticmethod
    def _drive(engine, results, *, count=20, **kwargs):
        """Observe *count* distinct tool keys, newest last."""
        for i in range(count):
            engine._observe_score_scale("gh", f"tool{i}", results, 0.03, **kwargs)

    def _assert_capped(self, mapping, cap=10, count=20):
        assert len(mapping) <= cap, f"grew to {len(mapping)} past the {cap} cap"
        assert ("gh", f"tool{count - 1}") in mapping, "newest key must survive"
        assert ("gh", "tool0") not in mapping, "oldest key must evict"

    def test_streaks_are_capped(self):
        engine = self._engine(min_score=0.03)
        engine._score_scale_keys_max = 10
        low = [FakeSearchResult(chunk=FakeChunk(), score=0.001)]
        self._drive(engine, low)
        self._assert_capped(engine._score_scale_streaks)

    def test_mismatch_active_is_capped(self):
        engine = self._engine(min_score=0.03)
        engine._score_scale_keys_max = 10
        # A core-NAMED non-RRF scale with the gate off fires the definitive
        # tier, which latches the key in ``_score_scale_mismatch_active``.
        named_low = [FakeSearchResult(chunk=FakeChunk(), score=0.001, score_scale="bm25")]
        self._drive(engine, named_low)
        self._assert_capped(engine._score_scale_mismatch_active)


class TestScaleGatedMinScore:
    """Scale gate (``scale_gated_min_score``, the #1781-adoption follow-up):
    a core-named non-RRF scale suspends the RRF-calibrated global/auto-tuned
    ``min_score`` filter (pass-all, bounded by ``max_results``) and pauses
    auto-tune learning. Per-tool pins always keep the filter active;
    absent/unrecognized labels and the escape hatch keep today's
    unconditional filtering."""

    @staticmethod
    def _engine(results, *, tracker=None, observability=None, **cfg_overrides):
        return SurfacingEngine(
            config=_make_config(**cfg_overrides),
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
            observability=observability,
        )

    @pytest.mark.parametrize("scale", ["rerank", "bm25", "dense", "none"])
    async def test_known_nonrrf_scale_suspends_min_score_filter(self, scale):
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="below rrf floor"), score=0.001, score_scale=scale
            )
        ]
        engine = self._engine(results, min_score=0.02)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "below rrf floor" in out

    async def test_negative_logit_scores_pass_when_suspended(self):
        """Rerank logits have a NEGATIVE median (−0.17); the gate must not
        reintroduce any floor a logit could sit under."""
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="negative logit"), score=-0.17, score_scale="rerank"
            )
        ]
        engine = self._engine(results, min_score=0.02)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "negative logit" in out

    async def test_suspended_filter_still_caps_at_max_results(self):
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content=f"gatecap{i}"), score=-1.0 - i, score_scale="rerank"
            )
            for i in range(6)
        ]
        engine = self._engine(results, min_score=0.02, max_results=3)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert sum(f"gatecap{i}" in out for i in range(6)) == 3

    async def test_nonfinite_scores_dropped_even_when_suspended(self):
        """Pass-all must keep the finite guard the ``>=`` comparison used to
        provide: a NaN score is never injected."""
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="nan scored"), score=float("nan"), score_scale="rerank"
            ),
            FakeSearchResult(
                chunk=FakeChunk(content="finite scored"), score=-0.5, score_scale="rerank"
            ),
        ]
        engine = self._engine(results, min_score=0.02)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "finite scored" in out
        assert "nan scored" not in out

    async def test_pinned_tool_min_score_still_filters_nonrrf_scale(self):
        """A per-tool pin is explicit operator intent: the filter stays
        active on a foreign scale, and the definitive mismatch diagnostic
        still fires (the filter genuinely applies)."""
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        tracker = MagicMock()
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="under the pin"), score=0.1, score_scale="rerank"
            )
        ]
        engine = self._engine(
            results,
            tracker=tracker,
            min_score=0.02,
            context_tools={"read_file": ToolSurfacingConfig(min_score=0.5)},
        )
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_scale_mismatch", at=ANY
        )

    async def test_escape_hatch_off_restores_filtering(self):
        tracker = MagicMock()
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="foreign scale"), score=0.001, score_scale="bm25"
            )
        ]
        engine = self._engine(results, tracker=tracker, min_score=0.02, scale_gated_min_score=False)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_scale_mismatch", at=ANY
        )

    async def test_absent_scale_behavior_unchanged(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="unstamped"), score=0.001)]
        engine = self._engine(results, min_score=0.02)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE

    async def test_rrf_scale_behavior_unchanged(self):
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="rrf below floor"), score=0.001, score_scale="rrf"
            )
        ]
        engine = self._engine(results, min_score=0.02)
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE

    async def test_unrecognized_scale_behavior_unchanged(self):
        """An unrecognized label keeps unconditional filtering AND stays on
        the heuristic streak tier — the gate never guesses."""
        tracker = MagicMock()
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="future scale"), score=0.001, score_scale="cosine9000"
            )
        ]
        engine = self._engine(results, tracker=tracker, min_score=0.02)
        for i in range(5):
            out = await engine.surface(
                "gh",
                "read_file",
                {"_context_query": f"unrecognized scale query {i}"},
                LONG_RESPONSE,
            )
            assert out == LONG_RESPONSE
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_ceiling_below_min", at=ANY
        )

    async def test_auto_tune_learning_skipped_on_suspended_batch(self):
        """``maybe_adjust`` must not learn on a suspended batch (the tuner is
        RRF-calibrated); an rrf-stamped batch still learns."""
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="suspended batch"), score=0.5, score_scale="rerank"
            )
        ]
        engine = self._engine(results, min_score=0.02)
        tuner = MagicMock()
        tuner.get_effective_min_score = MagicMock(return_value=0.02)
        engine._auto_tuner = tuner

        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        tuner.maybe_adjust.assert_not_called()

        engine._mcp_adapter.search = AsyncMock(
            return_value=(
                [
                    FakeSearchResult(
                        chunk=FakeChunk(content="rrf batch"), score=0.5, score_scale="rrf"
                    )
                ],
                [],
                "ok",
            )
        )
        await engine.surface(
            "gh", "read_file", {"_context_query": "rrf control query"}, LONG_RESPONSE
        )
        # rrf batch without a stamp → the 2/61 baseline at 4 places (#1062).
        tuner.maybe_adjust.assert_called_once_with("read_file", score_ceiling=0.0327)

    async def test_suspended_batch_resets_streak_and_closes_both_kinds(self):
        tracker = MagicMock()
        engine = self._engine([], tracker=tracker, min_score=0.03)
        low = [FakeSearchResult(chunk=FakeChunk(), score=-0.17, score_scale="rerank")]

        # Open an episode via the filter-applies path (gate off / pin).
        engine._observe_score_scale("gh", "read_file", low, 0.03)
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once()

        # Every suspended batch closes both kinds — unlatched, because a peer
        # process can reopen the episode between two of them (#944).
        engine._observe_score_scale("gh", "read_file", low, 0.03, filter_suspended=True)
        engine._observe_score_scale("gh", "read_file", low, 0.03, filter_suspended=True)
        await engine.drain_store_writes()
        assert (
            tracker.record_diagnostic_recoveries.call_args_list
            == [call("gh", "read_file", DIAGNOSTIC_KINDS, recovered_at=ANY)] * 2
        )
        assert ("gh", "read_file") not in engine._score_scale_mismatch_active
        assert ("gh", "read_file") not in engine._score_scale_streaks

    async def test_suspend_recovers_an_episode_reopened_after_an_earlier_suspend(self):
        """A tool alternating rerank (suspend) and rrf/unstamped low-score
        (streak) batches must not leave the re-opened episode stuck FAILing in
        mms doctor. Previously guarded by re-arming a once-per-key latch;
        since #944 there is no latch to go stale, so this pins the outcome."""
        tracker = MagicMock()
        engine = self._engine([], tracker=tracker, min_score=0.03)
        rerank_low = [FakeSearchResult(chunk=FakeChunk(), score=-0.17, score_scale="rerank")]
        unstamped_low = [FakeSearchResult(chunk=FakeChunk(), score=0.001)]

        engine._observe_score_scale("gh", "read_file", rerank_low, 0.03, filter_suspended=True)
        await engine.drain_store_writes()
        assert tracker.record_diagnostic_recoveries.call_count == 1

        # Five unstamped below-floor batches open a fresh
        # score_ceiling_below_min episode.
        for _ in range(5):
            engine._observe_score_scale("gh", "read_file", unstamped_low, 0.03)
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_ceiling_below_min", at=ANY
        )

        # A later suspended batch closes the re-opened episode.
        tracker.record_diagnostic_recoveries.reset_mock()
        engine._observe_score_scale("gh", "read_file", rerank_low, 0.03, filter_suspended=True)
        await engine.drain_store_writes()
        tracker.record_diagnostic_recoveries.assert_called_once_with(
            "gh", "read_file", DIAGNOSTIC_KINDS, recovered_at=ANY
        )

    async def test_no_results_dedup_label_when_suspended_and_all_deduped(self):
        """With the filter suspended an empty outcome cannot be score-caused;
        session dedup must classify as ``no_results_dedup``."""
        from memtomem_stm.surfacing.observability import SurfacingObservability

        obs = SurfacingObservability()
        chunk = FakeChunk(content="dup memory")
        results = [FakeSearchResult(chunk=chunk, score=-0.5, score_scale="rerank")]
        engine = self._engine(results, observability=obs, min_score=0.02)

        out1 = await engine.surface(
            "gh", "read_file", {"_context_query": "first dedup query"}, LONG_RESPONSE
        )
        assert "dup memory" in out1
        out2 = await engine.surface(
            "gh", "read_file", {"_context_query": "second dedup query"}, LONG_RESPONSE
        )
        assert out2 == LONG_RESPONSE
        skips = obs.snapshot()["skip_reasons"]["read_file"]
        assert skips.get("no_results_dedup") == 1
        assert "no_results_score" not in skips

    async def test_suspension_logs_info_once(self, caplog):
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="logged memory"), score=-0.5, score_scale="rerank"
            )
        ]
        engine = self._engine(results, min_score=0.02)
        with caplog.at_level(logging.INFO):
            await engine.surface(
                "gh", "read_file", {"_context_query": "first log query"}, LONG_RESPONSE
            )
            await engine.surface(
                "gh", "read_file", {"_context_query": "second log query"}, LONG_RESPONSE
            )
        suspended_infos = [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and "min_score filter suspended" in r.message
        ]
        assert len(suspended_infos) == 1

    async def test_snapshot_reports_gate_disabled(self):
        results = [
            FakeSearchResult(chunk=FakeChunk(content="gate off"), score=0.5, score_scale="rerank")
        ]
        engine = self._engine(results, min_score=0.02, scale_gated_min_score=False)
        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        snap = engine.get_min_score_snapshot()
        assert snap["score_scale"]["gate_enabled"] is False
        assert snap["score_scale"]["filter_suspended"] is False

    async def test_cache_hit_stays_suspended_and_bucket_free(self):
        """Cached results retain their scale stamps, so the hit render is
        identical to the miss: injected, and bucket tags suppressed."""
        results = [
            FakeSearchResult(
                chunk=FakeChunk(content="logit memory"), score=-0.5, score_scale="rerank"
            )
        ]
        adapter = _make_mcp_adapter(results)
        engine = SurfacingEngine(config=_make_config(min_score=0.02), mcp_adapter=adapter)

        out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert adapter.search.call_count == 1
        for out in (out1, out2):
            assert "logit memory" in out
            for tag in ("[weak]", "[related]", "[strong]"):
                assert tag not in out


class TestScaleGateComposePath:
    """The scale gate and definitive diagnostic key off per-result stamps, so
    a compose schema-4 core (#1796) that names a non-RRF scale on the bundle
    envelope drives the same machinery as the ``mem_search`` path — verified
    over the engine's compose branch, not the search branch."""

    async def test_compose_nonrrf_scale_suspends_filter_and_renders_pinned(self):
        retrieved = [
            _remote_result("compose logit hit", -0.17, score_scale="rerank", reranker="jina-v2")
        ]
        pinned = [_remote_result("pinned block", 1.0, source="pin.md")]
        pinned[0].pinned = True
        adapter = _make_compose_adapter(
            retrieved, pinned=pinned, score_scale="rerank", reranker="jina-v2"
        )
        engine = SurfacingEngine(config=_make_config(min_score=0.02), mcp_adapter=adapter)

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        adapter.context_compose.assert_awaited_once()
        # A below-floor logit result surfaces (filter suspended) alongside the
        # pinned block, and no RRF-band bucket tag leaks onto the foreign scale.
        assert "compose logit hit" in out
        assert "pinned block" in out
        for tag in ("[weak]", "[related]", "[strong]"):
            assert tag not in out

    async def test_compose_pinned_tool_min_score_filters_and_fires_mismatch(self):
        from memtomem_stm.surfacing.config import ToolSurfacingConfig

        tracker = MagicMock()
        retrieved = [_remote_result("under the pin", 0.1, score_scale="rerank")]
        adapter = _make_compose_adapter(retrieved, score_scale="rerank")
        engine = SurfacingEngine(
            config=_make_config(
                min_score=0.02,
                context_tools={"read_file": ToolSurfacingConfig(min_score=0.5)},
            ),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        # A per-tool pin keeps the filter active, so the below-pin compose
        # result is dropped and the definitive mismatch diagnostic fires.
        assert out == LONG_RESPONSE
        await engine.drain_store_writes()
        tracker.record_diagnostic.assert_called_once_with(
            "gh", "read_file", "score_scale_mismatch", at=ANY
        )

    async def test_compose_absent_scale_behavior_unchanged(self):
        retrieved = [_remote_result("unstamped compose", 0.001)]
        adapter = _make_compose_adapter(retrieved)
        engine = SurfacingEngine(config=_make_config(min_score=0.02), mcp_adapter=adapter)

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        # A pre-#1796 compose bundle stamps nothing, so the RRF-calibrated
        # filter applies exactly as before and drops the below-floor hit.
        assert out == LONG_RESPONSE

    async def test_compose_cache_hit_stays_suspended_and_bucket_free(self):
        retrieved = [_remote_result("compose logit", -0.5, score_scale="rerank")]
        adapter = _make_compose_adapter(retrieved, score_scale="rerank")
        engine = SurfacingEngine(config=_make_config(min_score=0.02), mcp_adapter=adapter)

        out1 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        out2 = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert adapter.context_compose.await_count == 1
        for out in (out1, out2):
            assert "compose logit" in out
            for tag in ("[weak]", "[related]", "[strong]"):
                assert tag not in out


class TestSurfacingEngineObservability:
    """Engine-level skip/outcome counter wiring.

    Gate-level skip reasons (5 of 9) are covered in
    ``test_relevance_gate.py::TestRelevanceGateObservability``. This class
    covers the engine's 4 skip reasons + 4 outcomes + cache hit/miss
    counters, plus the rule that exactly one skip OR one outcome is
    recorded per ``surface()`` call (no double-counting).
    """

    def _engine_with_obs(self, **cfg_overrides):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        results = cfg_overrides.pop("_results", None)
        if results is None:
            results = [FakeSearchResult(chunk=FakeChunk(content="m"), score=0.5)]
        adapter = _make_mcp_adapter(results)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(**cfg_overrides),
            mcp_adapter=adapter,
            observability=obs,
        )
        return engine, obs, adapter

    async def test_disabled_records_skip(self):
        engine, obs, _ = self._engine_with_obs(enabled=False)
        await engine.surface("s", "tool", VALID_ARGS, LONG_RESPONSE)
        assert obs.snapshot()["skip_reasons"]["tool"] == {"disabled": 1}

    async def test_response_too_short_records_skip(self):
        engine, obs, _ = self._engine_with_obs(min_response_chars=10000)
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"response_too_short": 1}

    async def test_circuit_open_records_skip(self):
        engine, obs, _ = self._engine_with_obs()
        # Force the breaker open by directly calling its failure recorder.
        for _ in range(engine._circuit_breaker._max_failures):
            engine._circuit_breaker.record_failure()
        assert engine._circuit_breaker.is_open
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"circuit_open": 1}

    async def test_no_results_score_records_skip_and_cache_miss(self):
        results = [FakeSearchResult(chunk=FakeChunk(), score=0.001)]
        engine, obs, _ = self._engine_with_obs(min_score=0.5, _results=results)
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        snap = obs.snapshot()
        assert snap["skip_reasons"]["read_file"] == {"no_results_score": 1}
        # First call goes through the miss path, so cache.miss == 1
        assert snap["cache"] == {"miss": 1}

    async def test_surfaced_cache_miss_then_hit(self):
        results = [FakeSearchResult(chunk=FakeChunk(content="hit me"), score=0.5)]
        engine, obs, _ = self._engine_with_obs(_results=results)
        # Use a query stable across calls so the cache key matches; the
        # in-memory ``_surfaced_ids`` would normally dedup the second call,
        # but the cache short-circuits before dedup runs.
        args = {"_context_query": "stable query for cache hit test"}
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        snap = obs.snapshot()
        assert snap["outcomes"]["read_file"] == {
            "surfaced_cache_miss": 1,
            "surfaced_cache_hit": 1,
        }
        assert snap["cache"] == {"miss": 1, "hit": 1}

    async def test_no_results_empty_cache_skip_on_repeat(self):
        """An empty result populates the cache with []; the second identical
        query is a cache hit but renders nothing — that's the
        ``no_results_empty_cache`` bucket."""
        engine, obs, _ = self._engine_with_obs(_results=[])
        args = {"_context_query": "query that returns nothing"}
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        snap = obs.snapshot()
        # First call: miss path → no LTM results → no_results_score
        # Second call: cache hit (empty) → no_results_empty_cache
        assert snap["skip_reasons"]["read_file"]["no_results_score"] == 1
        assert snap["skip_reasons"]["read_file"]["no_results_empty_cache"] == 1
        assert snap["cache"] == {"miss": 1, "hit": 1}

    async def test_error_other_records_outcome(self):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=RuntimeError("boom"))
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            observability=obs,
        )
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_other": 1}

    async def test_error_timeout_records_outcome(self):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        async def slow_search(*a, **kw):
            await asyncio.sleep(1.0)
            return ([], [], "empty_results")

        adapter = _make_mcp_adapter()
        adapter.search = AsyncMock(side_effect=slow_search)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(timeout_seconds=0.05),
            mcp_adapter=adapter,
            observability=obs,
        )
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        assert obs.snapshot()["outcomes"]["read_file"] == {"error_timeout": 1}

    async def test_no_double_counting_per_call(self):
        """Each surface() invocation records exactly one skip OR one outcome."""
        engine, obs, _ = self._engine_with_obs()
        for _ in range(5):
            await engine.surface(
                "s",
                "read_file",
                {"_context_query": f"q {time.time()}"},  # unique to bypass cooldown+cache
                LONG_RESPONSE,
            )
        snap = obs.snapshot()
        total_skips = sum(snap["skip_reasons"].get("read_file", {}).values())
        total_outcomes = sum(snap["outcomes"].get("read_file", {}).values())
        # 5 unique queries, score=0.5 default, default min_score=0.02 → all
        # surface successfully; the gate's eager rate-limit claim still
        # counts in the engine's outcome (surfaced_cache_miss).
        assert total_skips + total_outcomes == 5

    async def test_observability_omitted_keeps_engine_working(self):
        """Default ``observability=None`` (existing callers) must not break
        anything — the engine just doesn't record."""
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter(
                [FakeSearchResult(chunk=FakeChunk(content="ok"), score=0.5)]
            ),
        )
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "ok" in out
        assert engine.observability is None

    async def test_no_query_records_skip(self):
        """When ``ContextExtractor.extract_query`` returns None — the
        fallback tool-name token count below ``min_query_tokens`` — the
        engine records ``no_query``. Force the None return by raising
        ``min_query_tokens`` above any fallback's token count rather than
        relying on the default value, so a future default change cannot
        silently push the test onto a different path."""
        engine, obs, _ = self._engine_with_obs(min_query_tokens=999)
        await engine.surface("s", "read_file", {}, LONG_RESPONSE)
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"no_query": 1}

    async def test_no_results_dedup_records_skip(self):
        """Results pass the score filter but every memory id is already in
        ``_surfaced_ids`` from an earlier surface — distinct from
        ``no_results_score`` so an operator can tell whether to lower
        ``min_score`` (former) or whether session-dedup is over-aggressive
        on long sessions (latter)."""
        chunk = FakeChunk(id="dup-id", content="m")
        results = [FakeSearchResult(chunk=chunk, score=0.5)]
        engine, obs, _ = self._engine_with_obs(_results=results)
        engine._surfaced_ids["dup-id"] = None
        await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        snap = obs.snapshot()
        assert snap["skip_reasons"]["read_file"] == {"no_results_dedup": 1}
        assert snap["cache"] == {"miss": 1}

    async def test_no_results_demoted_records_skip(self, tmp_path: Path):
        """Results pass the score filter but durable negative feedback
        demotes every candidate — distinct from ``no_results_dedup`` /
        ``no_results_score`` (#404) so an operator can tell that feedback
        demotion, not the score threshold or session-dedup, is suppressing
        surfacing. Needs a real ``FeedbackTracker`` because the demotion
        filter reads persisted negative-feedback counts."""
        from memtomem_stm.surfacing.feedback import FeedbackTracker
        from memtomem_stm.surfacing.observability import SurfacingObservability

        tracker = FeedbackTracker(config=_make_config(), db_path=tmp_path / "fb.db")
        try:
            for i in range(3):
                sid = f"sid-neg-{i}"
                tracker.record_surfacing(sid, "gh", "read_file", "q", ["demoted"], [0.9])
                tracker.record_feedback(sid, "not_relevant", "demoted")
            results = [FakeSearchResult(chunk=FakeChunk(id="demoted", content="m"), score=0.9)]
            obs = SurfacingObservability()
            engine = SurfacingEngine(
                config=_make_config(feedback_demotion_negative_threshold=3),
                mcp_adapter=_make_mcp_adapter(results),
                feedback_tracker=tracker,
                observability=obs,
            )
            await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            snap = obs.snapshot()
            assert snap["skip_reasons"]["read_file"] == {"no_results_demoted": 1}
            assert snap["cache"] == {"miss": 1}
        finally:
            tracker.close()

    async def test_no_results_invalidated_records_skip(self):
        """Cache hit returns results but all are in ``_invalidated_ids``
        (rated ``not_relevant`` / ``already_known`` within the cache TTL) —
        distinct from ``no_results_empty_cache`` so an operator can tell
        whether the cache was deliberately seeded empty (LTM had nothing)
        or whether feedback invalidated everything since."""
        chunk = FakeChunk(id="inv-id", content="m")
        results = [FakeSearchResult(chunk=chunk, score=0.5)]
        engine, obs, _ = self._engine_with_obs(_results=results)
        args = {"_context_query": "stable cache key for invalidation test"}
        # First call: miss path populates cache with [chunk inv-id].
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        # Mark the surfaced memory invalidated for this server/tool. The
        # second call hits the cache, runs the invalidation filter, and
        # falls through to the "had results, all rejected" branch.
        engine._invalidated_ids[("s", "read_file", "inv-id")] = None
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        snap = obs.snapshot()
        assert snap["outcomes"]["read_file"] == {"surfaced_cache_miss": 1}
        assert snap["skip_reasons"]["read_file"] == {"no_results_invalidated": 1}
        assert snap["cache"] == {"miss": 1, "hit": 1}


class TestSurfacingLtmOutcomeDispatch:
    """#295: adapter ``SearchOutcome`` → distinct engine skip label.

    Five different failure modes used to collapse to ``([], [])`` and look
    identical to a healthy empty namespace. The engine now reads the
    adapter's outcome and records ``ltm_unavailable`` / ``ltm_call_failed``
    / ``ltm_parse_empty`` so an operator looking at the surfacing stats
    table can tell which of "session never opened", "core raised
    mid-call", "core returned no text content", and "core returned no
    rows" is happening. ``ok`` / ``empty_results`` still fall through to
    the existing min_score / dedup path so the no_results_score signal an
    operator uses to tune min_score is preserved.
    """

    def _engine(self, *, outcome: str, results: list | None = None):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        adapter = _make_mcp_adapter(results, outcome=outcome)
        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=adapter,
            observability=obs,
        )
        return engine, obs

    async def test_no_session_outcome_records_ltm_unavailable(self):
        engine, obs = self._engine(outcome="no_session")
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"ltm_unavailable": 1}

    async def test_transport_error_outcome_records_ltm_unavailable(self):
        engine, obs = self._engine(outcome="transport_error")
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        # Same bucket as ``no_session`` — both indicate "LTM not currently
        # answering"; an operator just needs to know to look at LTM, not
        # which of the two specific causes it was.
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"ltm_unavailable": 1}

    async def test_call_error_outcome_records_ltm_call_failed(self):
        engine, obs = self._engine(outcome="call_error")
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"ltm_call_failed": 1}

    async def test_empty_content_outcome_records_ltm_parse_empty(self):
        engine, obs = self._engine(outcome="empty_content")
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"ltm_parse_empty": 1}

    async def test_empty_results_outcome_falls_through_to_no_results_score(self):
        """A genuine empty-namespace ``mem_search`` still records
        ``no_results_score`` so operators tuning min_score see the same
        signal they did before the outcome refactor."""
        engine, obs = self._engine(outcome="empty_results", results=[])
        out = await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        skips = obs.snapshot()["skip_reasons"]["read_file"]
        assert "ltm_unavailable" not in skips
        assert "ltm_call_failed" not in skips
        assert "ltm_parse_empty" not in skips
        assert skips == {"no_results_score": 1}

    async def test_failure_outcomes_do_not_populate_cache(self):
        """An ``ltm_unavailable`` early return must NOT poison the cache
        with an empty entry — the next call should retry LTM rather than
        silently serving the empty cached result."""
        engine, obs = self._engine(outcome="transport_error")
        args = {"_context_query": "transport-error retry probe"}
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        await engine.surface("s", "read_file", args, LONG_RESPONSE)
        snap = obs.snapshot()
        # Two LTM attempts, two ``ltm_unavailable`` skips, no cache hits.
        assert snap["skip_reasons"]["read_file"] == {"ltm_unavailable": 2}
        assert snap["cache"].get("hit", 0) == 0

    @pytest.mark.parametrize("outcome", ["no_session", "transport_error"])
    async def test_first_ltm_unavailable_logs_warning_once(self, outcome, caplog):
        """#349: the operator-visible signal for "LTM unreachable" was
        previously only a counter in ``stm_surfacing_stats`` that operators
        had to know to read. The first ``no_session`` / ``transport_error``
        outcome now logs a single WARNING naming the configured
        ``ltm_mcp_command`` so the operator can grep their logs and so
        ``mms health`` becomes a discoverable next step. Subsequent skips
        increment the counter only — the WARNING must not repeat per call,
        matching the prepend-on-progressive WARNING-once pattern (#348).

        Parametrized across both outcomes that map to ``ltm_unavailable``:
        a single-outcome test would silently pass if the engine condition
        were narrowed to ``if outcome == "no_session"`` only — the
        ``transport_error`` branch would lose its warning with no
        regression signal."""
        engine, obs = self._engine(outcome=outcome)
        args = {"_context_query": "ltm unreachable warning probe"}

        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", args, LONG_RESPONSE)
            await engine.surface("s", "read_file", args, LONG_RESPONSE)
            await engine.surface("s", "another_tool", args, LONG_RESPONSE)

        warnings = [
            r
            for r in caplog.records
            if "is not reachable" in r.message and r.levelname == "WARNING"
        ]
        assert len(warnings) == 1, (
            f"ltm-unavailable WARNING must fire exactly once across N skips, got {len(warnings)}"
        )
        # The WARNING must name the configured command so operators can map
        # the log line back to the misconfigured path.
        assert "memtomem-server" in warnings[0].message
        # All three calls still record the skip — the WARNING is in addition
        # to, not in place of, the counter signal.
        snap = obs.snapshot()
        assert snap["skip_reasons"]["read_file"]["ltm_unavailable"] == 2
        assert snap["skip_reasons"]["another_tool"]["ltm_unavailable"] == 1

    async def test_unavailable_warning_redacts_url_credentials(self, caplog):
        """The one-time unreachable-LTM WARNING renders a network target
        through diagnostic_url — a basic-auth ``ltm_mcp_url`` must not
        leak credentials into operator logs."""
        from memtomem_stm.surfacing.observability import SurfacingObservability

        engine = SurfacingEngine(
            config=_make_config(
                ltm_mcp_transport="sse",
                ltm_mcp_url="https://alice:s3cret@ltm.example/sse",
            ),
            mcp_adapter=_make_mcp_adapter(None, outcome="no_session"),
            observability=SurfacingObservability(),
        )
        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        warnings = [r for r in caplog.records if "is not reachable" in r.message]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "s3cret" not in message
        assert "***@ltm.example" in message

    async def test_call_error_outcome_does_not_log_unavailable_warning(self, caplog):
        """The WARNING is scoped to the no-session / transport-error bucket
        (LTM not reachable). A mid-call ``call_error`` means the session
        opened fine and the operator's diagnostic path is different — that
        skip stays counter-only."""
        engine, _ = self._engine(outcome="call_error")
        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        warnings = [r for r in caplog.records if "is not reachable" in r.message]
        assert warnings == []


class TestSurfacingQueryPrivacyAtInfo:
    """Issue #352 part 1 — the surfacing hot path must not emit user-derived
    query text at INFO. The extracted query routinely contains internal file
    paths, partial commit messages, or ticket first-sentences; operators who
    need it for tracing can flip the engine logger to DEBUG."""

    async def test_happy_path_info_log_omits_query_preview(self, caplog):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(FakeChunk(), 0.9)]),
        )
        with caplog.at_level("INFO", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        # `VALID_ARGS["_context_query"]` is 'Flask web framework architecture',
        # well under 50 chars so it would fully fit in any historical
        # `query[:50]` slice. Assert no INFO record leaks it.
        query = VALID_ARGS["_context_query"]
        info_records = [r for r in caplog.records if r.levelname == "INFO"]
        assert info_records, "expected at least one INFO record for the surfacing path"
        assert not any(query in r.getMessage() for r in info_records)

    async def test_query_preview_still_available_at_debug(self, caplog):
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([FakeSearchResult(FakeChunk(), 0.9)]),
        )
        with caplog.at_level("DEBUG", logger="memtomem_stm.surfacing.engine"):
            await engine.surface("s", "read_file", VALID_ARGS, LONG_RESPONSE)
        query = VALID_ARGS["_context_query"]
        debug_with_query = [
            r
            for r in caplog.records
            if r.levelname == "DEBUG" and query in r.getMessage() and "Surfacing" in r.getMessage()
        ]
        assert debug_with_query, (
            "operators flipping the surfacing logger to DEBUG must still see the "
            "query preview for tracing — only the default INFO level is sanitized"
        )


# ── _fifo_prune helper — shared eviction for the bounded guard maps ────────


class TestFifoPruneHelper:
    """The bounded insertion-ordered guard maps (boost dedup single/batch,
    cache invalidation, surfaced-id dedup) share one eviction helper so the
    policy can't drift per site."""

    def test_prunes_oldest_down_to_half_cap(self):
        from memtomem_stm.surfacing.engine import _fifo_prune

        d: dict[str, None] = {f"k{i}": None for i in range(15)}
        _fifo_prune(d, 10)
        # excess = 15 - 10 // 2 → the 10 oldest evict, newest 5 remain.
        assert list(d) == [f"k{i}" for i in range(10, 15)]

    def test_no_op_at_or_below_cap(self):
        from memtomem_stm.surfacing.engine import _fifo_prune

        d: dict[str, None] = {f"k{i}": None for i in range(10)}
        _fifo_prune(d, 10)
        assert list(d) == [f"k{i}" for i in range(10)]

    def test_prune_idiom_lives_only_in_the_helper(self):
        """Source-inspection drift pin: a new guard map re-introducing the
        inline prune idiom would silently fork the eviction policy. Every
        cap prune must route through ``_fifo_prune`` — a deliberate new
        call site should bump the expected count here."""
        import inspect
        import re

        from memtomem_stm.surfacing import engine

        source = inspect.getsource(engine)
        assert len(re.findall(r"excess = len\(", source)) == 1, (
            "inline FIFO-prune idiom found outside _fifo_prune — route it "
            "through the helper instead"
        )
        # 1 def + 5 call sites: boost single/batch, invalidation, surfaced,
        # and one loop in ``_prune_score_scale_maps`` covering all five
        # score-scale tripwire maps (#880).
        assert len(re.findall(r"_fifo_prune\(", source)) == 6


class TestRrfBucketCeiling:
    """#1034: the bucket ceiling travels on the result, not through the engine."""

    @staticmethod
    def _engine(result):
        adapter = _make_mcp_adapter([result])
        config = _make_config(min_score=0.017, dedup_ttl_seconds=0, cooldown_seconds=0)
        return SurfacingEngine(config=config, mcp_adapter=adapter)

    async def test_stamped_ceiling_reaches_miss_and_cache_hit(self):
        # 0.05 is above the default ceiling 2/61 (strong) but in the bottom
        # third of [0.017, 2/11] (weak) — the two readings disagree.
        result = FakeSearchResult(
            chunk=FakeChunk(content="ceiling probe"),
            score=0.05,
            score_scale="rrf",
            score_ceiling=2 / 11,
        )
        engine = self._engine(result)
        # A profile on the adapter must not matter: the stamp is authoritative.
        engine._mcp_adapter.runtime_profile = None
        args = ("gh", "read_file", {"_context_query": "ceiling probe query"}, LONG_RESPONSE)
        miss = await engine.surface(*args)
        assert "[weak]: ceiling probe" in miss
        # The cache hit re-renders the cached result, stamp included.
        hit = await engine.surface(*args)
        assert "[weak]: ceiling probe" in hit
        assert engine._mcp_adapter.search.await_count == 1

    async def test_unstamped_rrf_result_uses_default_ceiling(self):
        result = FakeSearchResult(
            chunk=FakeChunk(content="ceiling probe"), score=0.05, score_scale="rrf"
        )
        engine = self._engine(result)
        out = await engine.surface(
            "gh", "read_file", {"_context_query": "ceiling probe query"}, LONG_RESPONSE
        )
        assert "[strong]: ceiling probe" in out


class TestAutoTuneRrfReferenceCeiling:
    """#1062: a tuned ``min_score`` above the highest score a batch can
    deliver filters out every unboosted two-leg result, so the tool surfaces
    nothing and draws no ratings to walk it back. The engine caps the filter
    at the batch's reference, rounded down to the precision Core delivers
    scores at; the stored value is left as learned."""

    def _make_tracker(self, tmp_path: Path, config: SurfacingConfig):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        return FeedbackTracker(config=config, db_path=tmp_path / "fb.db")

    async def _surface_with_stuck_tool(self, tmp_path: Path, results, stuck: float = 0.04):
        config = _make_config(auto_tune_enabled=True, min_score=0.017)
        tracker = self._make_tracker(tmp_path, config)
        tracker.store.save_adjustment("read_file", stuck)
        engine = SurfacingEngine(
            config=config,
            mcp_adapter=_make_mcp_adapter(results),
            feedback_tracker=tracker,
        )
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        return engine, tracker, out

    async def test_stamped_batch_delivers_top_result(self, tmp_path: Path):
        # Core's structured JSON rounds to 4 places: 2/61 arrives as 0.0328.
        top = FakeSearchResult(
            chunk=FakeChunk(content="both legs rank first"),
            score=0.0328,
            score_scale="rrf",
            score_ceiling=2 / 61,
        )
        engine, tracker, out = await self._surface_with_stuck_tool(tmp_path, [top])
        try:
            assert "both legs rank first" in out
            assert engine._active_min_score("read_file", 0.0327) == 0.0327
            # The cap may be a guess, so the learned value is not rewritten.
            assert tracker.store.load_adjustments()["read_file"] == 0.04
        finally:
            tracker.close()

    async def test_rounded_down_score_still_passes_under_non_unit_weights(self, tmp_path: Path):
        # rrf_weights [0.8, 1.0]: reference 0.029508..., delivered as 0.0295,
        # which is BELOW the exact reference. The cap must be attainable.
        top = FakeSearchResult(
            chunk=FakeChunk(content="rounded down"),
            score=0.0295,
            score_scale="rrf",
            score_ceiling=1.8 / 61,
        )
        _, tracker, out = await self._surface_with_stuck_tool(tmp_path, [top])
        try:
            assert "rounded down" in out
        finally:
            tracker.close()

    async def test_unstamped_batch_delivers_compact_top_score(self, tmp_path: Path):
        # Compact text rounds to 2 places: 2/61 arrives as 0.03, below 2/61.
        top = FakeSearchResult(chunk=FakeChunk(content="compact top"), score=0.03)
        _, tracker, out = await self._surface_with_stuck_tool(tmp_path, [top])
        try:
            assert "compact top" in out
        finally:
            tracker.close()

    async def test_unstamped_batch_does_not_rewrite_the_stored_value(self, tmp_path: Path):
        # The cap applies to this call's filter only; the learned value survives.
        top = FakeSearchResult(chunk=FakeChunk(content="compact"), score=0.03)
        engine, tracker, _ = await self._surface_with_stuck_tool(tmp_path, [top], stuck=0.045)
        try:
            assert engine._auto_tuner.get_effective_min_score("read_file") == 0.045
            assert tracker.store.load_adjustments()["read_file"] == 0.045
        finally:
            tracker.close()

    async def test_empty_batch_leaves_the_stored_value(self, tmp_path: Path):
        engine, tracker, _ = await self._surface_with_stuck_tool(tmp_path, [])
        try:
            assert engine._auto_tuner.get_effective_min_score("read_file") == 0.04
            assert tracker.store.load_adjustments()["read_file"] == 0.04
        finally:
            tracker.close()


class TestAutoTuneSkipsBatchesWithNothingRetrieved:
    """#1346: a batch with no retrieved result has no RRF reference, so the
    tuner would fall back to the configured ceiling (0.05, above the 2/61
    reference) and spend fresh feedback under it. Feedback must wait for the
    next non-empty batch that tunes."""

    STAMPED_TOP = 2 / 61

    def _setup(self, tmp_path: Path, rating: str, stuck: float, adapter=None):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        config = _make_config(auto_tune_enabled=True, auto_tune_min_samples=3, min_score=0.017)
        tracker = FeedbackTracker(config=config, db_path=tmp_path / "fb.db")
        tracker.store.save_adjustment("read_file", stuck)
        tracker.store.record_surfacing("seed", "gh", "read_file", "q", ["m1"], [0.03])
        for _ in range(5):
            tracker.store.record_feedback("seed", rating)
        if adapter is None:
            adapter = _make_mcp_adapter([])
        engine = SurfacingEngine(config=config, mcp_adapter=adapter, feedback_tracker=tracker)
        return engine, tracker, adapter

    def _stamped(self) -> list[FakeSearchResult]:
        return [
            FakeSearchResult(
                chunk=FakeChunk(content="both legs rank first"),
                score=0.0328,
                score_scale="rrf",
                score_ceiling=self.STAMPED_TOP,
            )
        ]

    async def test_helpful_feedback_waits_for_a_known_cap(self, tmp_path: Path):
        engine, tracker, adapter = self._setup(tmp_path, "helpful", stuck=0.05)
        try:
            await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            # Nothing retrieved: no step under the configured 0.05 ceiling.
            assert tracker.store.load_adjustments()["read_file"] == 0.05

            adapter.search.return_value = (self._stamped(), [], "ok")
            args = {**VALID_ARGS, "_context_query": "a different query for the stamped batch"}
            await engine.surface("gh", "read_file", args, LONG_RESPONSE)
            # The same feedback now steps down from the applied 0.0327, so the
            # stored value lands below the reference instead of at 0.048.
            stored = tracker.store.load_adjustments()["read_file"]
            assert stored == pytest.approx(0.0327 - 0.002)
            assert stored < self.STAMPED_TOP
        finally:
            tracker.close()

    async def test_negative_feedback_does_not_raise_on_an_empty_batch(self, tmp_path: Path):
        engine, tracker, _ = self._setup(tmp_path, "not_relevant", stuck=0.04)
        try:
            await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            # Under the configured 0.05 ceiling this would store 0.042.
            assert tracker.store.load_adjustments()["read_file"] == 0.04
        finally:
            tracker.close()

    async def test_pinned_only_batch_is_also_skipped(self, tmp_path: Path):
        engine, tracker, adapter = self._setup(tmp_path, "not_relevant", stuck=0.04)
        pinned = FakeSearchResult(chunk=FakeChunk(content="pinned"), score=0.9)
        pinned.pinned = True  # type: ignore[attr-defined]
        adapter.search.return_value = ([pinned], [], "ok")
        try:
            await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert tracker.store.load_adjustments()["read_file"] == 0.04
        finally:
            tracker.close()

    async def test_pinned_only_compose_answer_is_also_skipped(self, tmp_path: Path):
        pinned = _remote_result("pinned block", 1.0, source="pin.md")
        pinned.pinned = True
        adapter = _make_compose_adapter([], pinned=[pinned])
        engine, tracker, _ = self._setup(tmp_path, "not_relevant", stuck=0.04, adapter=adapter)
        try:
            out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            adapter.context_compose.assert_awaited_once()
            assert "pinned block" in out
            assert tracker.store.load_adjustments()["read_file"] == 0.04
        finally:
            tracker.close()

    async def test_known_non_rrf_batch_still_tunes_with_the_gate_off(self, tmp_path: Path):
        # ``None`` ceiling from a named non-RRF scale is not "nothing
        # retrieved": with ``scale_gated_min_score`` off it keeps tuning.
        engine, tracker, adapter = self._setup(tmp_path, "not_relevant", stuck=0.04)
        engine._config.scale_gated_min_score = False
        adapter.search.return_value = (
            [
                FakeSearchResult(
                    chunk=FakeChunk(content="reranked"), score=0.9, score_scale="rerank"
                )
            ],
            [],
            "ok",
        )
        try:
            await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert tracker.store.load_adjustments()["read_file"] == pytest.approx(0.042)
        finally:
            tracker.close()


class TestBatchScoreCeiling:
    """Which batches hand the tuner and the filter a cap, and at what
    precision (#1062)."""

    @staticmethod
    def _r(**kw):
        return FakeSearchResult(chunk=FakeChunk(), score=0.02, **kw)

    def test_valid_rrf_stamp_is_floored_to_four_places(self):
        batch = [self._r(score_scale="rrf", score_ceiling=1.8 / 61)]
        assert SurfacingEngine._batch_score_ceiling(batch) == 0.0295

    @pytest.mark.parametrize("stamp", [None, 0.0, -1.0, float("nan"), float("inf"), True, "0.05"])
    def test_invalid_rrf_stamp_falls_back_to_baseline(self, stamp):
        batch = [self._r(score_scale="rrf", score_ceiling=stamp)]
        assert SurfacingEngine._batch_score_ceiling(batch) == 0.0327

    @pytest.mark.parametrize("scale", [None, "", "some_future_scale"])
    def test_unstamped_or_unknown_scale_gets_compact_precision(self, scale):
        assert SurfacingEngine._batch_score_ceiling([self._r(score_scale=scale)]) == 0.03

    @pytest.mark.parametrize("scale", ["rerank", "bm25", "dense", "none"])
    def test_named_non_rrf_scale_gives_no_ceiling(self, scale):
        assert SurfacingEngine._batch_score_ceiling([self._r(score_scale=scale)]) is None

    def test_empty_and_pinned_only_give_no_ceiling(self):
        pinned = self._r(score_scale="rrf", score_ceiling=0.05)
        pinned.pinned = True  # type: ignore[attr-defined]
        assert SurfacingEngine._batch_score_ceiling([]) is None
        assert SurfacingEngine._batch_score_ceiling([pinned]) is None

    def test_first_retrieved_result_decides(self):
        pinned = self._r(score_scale="rerank")
        pinned.pinned = True  # type: ignore[attr-defined]
        batch = [pinned, self._r(score_scale="rrf", score_ceiling=0.04), self._r()]
        assert SurfacingEngine._batch_score_ceiling(batch) == 0.04


class TestAutoTuneConcurrentCeiling:
    """#1062: the tuner's value is shared per tool, but the ceiling is per
    batch. A concurrent call whose batch carried a higher ceiling (an
    in-flight request across a reconnect with changed fusion settings) can
    raise the shared value between this call's tuner pass and its filter
    read; the filter must still respect this batch's own ceiling."""

    async def test_filter_uses_this_batch_ceiling_after_a_concurrent_raise(self, tmp_path: Path):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        config = _make_config(auto_tune_enabled=True, min_score=0.017)
        tracker = FeedbackTracker(config=config, db_path=tmp_path / "fb.db")
        top = FakeSearchResult(
            chunk=FakeChunk(content="rank first on both legs"),
            score=2 / 61,
            score_scale="rrf",
            score_ceiling=2 / 61,
        )
        try:
            engine = SurfacingEngine(
                config=config,
                mcp_adapter=_make_mcp_adapter([top]),
                feedback_tracker=tracker,
            )
            tuner = engine._auto_tuner
            original = tuner.maybe_adjust

            peer_raised = []

            def adjust_then_peer_raises(tool, *args, **kwargs):
                result = original(tool, *args, **kwargs)
                # A peer call under a 0.06 ceiling raised the shared value.
                tuner._adjustments[tool] = 0.045
                peer_raised.append(tool)
                return result

            tuner.maybe_adjust = adjust_then_peer_raises
            out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            # The fake must actually run: a signature mismatch is swallowed by
            # ``_maybe_auto_tune`` and would leave this test vacuous.
            assert peer_raised == ["read_file"]
            assert tuner.get_effective_min_score("read_file") == 0.045
            assert "rank first on both legs" in out
        finally:
            tracker.close()


class TestCacheHitFloorMatchesMiss:
    """#1062: a cache hit must render relevance labels with the same capped
    floor the miss used, or a stored adjustment above the batch cap relabels
    the same result on the hit."""

    async def test_hit_and_miss_label_the_same_result_alike(self, tmp_path: Path):
        from memtomem_stm.surfacing.feedback import FeedbackTracker

        config = _make_config(auto_tune_enabled=True, min_score=0.017)
        tracker = FeedbackTracker(config=config, db_path=tmp_path / "fb.db")
        tracker.store.save_adjustment("read_file", 0.04)
        top = FakeSearchResult(
            # Exactly the capped floor 0.0327: bottom third of [0.0327, 2/61]
            # (weak). Under the uncapped 0.04 the floor sits above the
            # ceiling and every result renders strong.
            chunk=FakeChunk(content="labelled result"),
            score=0.0327,
            score_scale="rrf",
            score_ceiling=2 / 61,
        )
        adapter = _make_mcp_adapter([top])
        try:
            engine = SurfacingEngine(config=config, mcp_adapter=adapter, feedback_tracker=tracker)
            miss = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            hit = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert adapter.search.call_count == 1  # the second call is a cache hit

            def label(out: str) -> str:
                line = next(ln for ln in out.splitlines() if "labelled result" in ln)
                return line.split("]:")[0].rsplit("[", 1)[1]

            assert label(miss) == label(hit) == "weak"
        finally:
            tracker.close()


# ── Repository scope and namespace exclusion for hook calls ─────────────────


class _StubScopes:
    """Stands in for ``ProjectScopeCache``: fixed answers, records each cwd asked."""

    def __init__(self, answers: dict[str, Any] | None = None, *, wait: asyncio.Event | None = None):
        self.answers = answers or {}
        self.asked: list[str] = []
        self.wait = wait

    async def get(self, cwd: str):
        from memtomem_stm.surfacing.project_scope import INACTIVE

        self.asked.append(cwd)
        if self.wait is not None:
            await self.wait.wait()
        return self.answers.get(cwd, INACTIVE)


def _scope(*namespaces: str):
    from memtomem_stm.surfacing.project_scope import ProjectScope

    return ProjectScope(namespaces=tuple(sorted(namespaces)))


_REPO_SCOPE = ("claude:-r", "default", "shared:r")
_READ_ARGS = {"file_path": "/r/src/auth/jwt_handler.py"}


def _ns_result(content: str, namespace: str, score: float = 0.5) -> FakeSearchResult:
    return FakeSearchResult(
        chunk=FakeChunk(content=content, metadata=FakeChunkMeta(namespace=namespace)), score=score
    )


class TestRepositoryScope:
    async def test_hook_call_sends_the_include_list_to_search(self):
        root = "/Users/u/Work/repo"
        adapter = _make_mcp_adapter([_ns_result("scoped memory", "claude:-r")])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        engine._project_scopes = _StubScopes({root: _scope(*_REPO_SCOPE)})

        out = await engine.surface(
            "builtin",
            "Read",
            {"file_path": f"{root}/src/auth/jwt_handler.py"},
            LONG_RESPONSE,
            cwd=root,
        )

        assert "scoped memory" in out
        kwargs = adapter.search.await_args.kwargs
        assert kwargs["namespace"] == sorted(_REPO_SCOPE)
        # The extractor saw the cwd too: without it the query would keep
        # ``Work repo`` from the absolute path.
        assert kwargs["query"] == "auth jwt handler"

    async def test_hook_call_sends_the_include_list_to_compose(self):
        adapter = _make_compose_adapter([_remote_result("composed memory", 0.5)])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        engine._project_scopes = _StubScopes({"/r": _scope(*_REPO_SCOPE)})

        await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")

        assert adapter.context_compose.await_args.kwargs["namespace"] == sorted(_REPO_SCOPE)

    async def test_no_cwd_means_no_resolution_and_unscoped_search(self):
        adapter = _make_mcp_adapter([_ns_result("m", "default")])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        stub = engine._project_scopes = _StubScopes()

        await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert stub.asked == []
        assert adapter.search.await_args.kwargs["namespace"] is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"default_namespace": "pinned"},
            {"context_tools": {"Read": {"namespace": "pinned"}}},
        ],
    )
    async def test_a_pinned_namespace_wins_and_nothing_is_resolved(self, overrides):
        adapter = _make_mcp_adapter([_ns_result("m", "pinned")])
        engine = SurfacingEngine(config=_make_config(**overrides), mcp_adapter=adapter)
        stub = engine._project_scopes = _StubScopes({"/r": _scope(*_REPO_SCOPE)})

        await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")

        assert stub.asked == []
        assert adapter.search.await_args.kwargs["namespace"] == "pinned"

    async def test_scoping_can_be_switched_off(self):
        adapter = _make_mcp_adapter([_ns_result("m", "default")])
        engine = SurfacingEngine(
            config=_make_config(project_scope_from_cwd=False), mcp_adapter=adapter
        )
        stub = engine._project_scopes = _StubScopes({"/r": _scope(*_REPO_SCOPE)})

        await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")

        assert stub.asked == []
        assert adapter.search.await_args.kwargs["namespace"] is None

    async def test_two_repositories_do_not_share_a_cached_answer(self):
        adapter = _make_mcp_adapter([_ns_result("m", "default")])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        engine._project_scopes = _StubScopes(
            {"/r": _scope("claude:-r", "default"), "/s": _scope("claude:-s", "default")}
        )
        args = {"file_path": "src/auth/jwt_handler.py"}

        await engine.surface("builtin", "Read", args, LONG_RESPONSE, cwd="/r")
        await engine.surface("builtin", "Read", args, LONG_RESPONSE, cwd="/r")
        assert adapter.search.await_count == 1  # positive control: same repo hits the cache
        await engine.surface("builtin", "Read", args, LONG_RESPONSE, cwd="/s")
        assert adapter.search.await_count == 2

    async def test_cancel_during_resolution_gives_the_rate_slot_back(self):
        adapter = _make_mcp_adapter([_ns_result("m", "default")])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        never = asyncio.Event()
        stub = engine._project_scopes = _StubScopes(wait=never)
        task = asyncio.create_task(
            engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")
        )
        for _ in range(50):
            await asyncio.sleep(0)
            if stub.asked:
                break
        assert stub.asked == ["/r"]
        assert len(engine._gate._surfacing_timestamps) == 1  # the slot was claimed

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert list(engine._gate._surfacing_timestamps) == []
        adapter.search.assert_not_awaited()

    @pytest.mark.skipif(__import__("shutil").which("git") is None, reason="git not installed")
    async def test_real_resolution_from_a_git_repository(self, tmp_path):
        import os
        import subprocess

        from memtomem_stm.surfacing.project_scope import ProjectScopeCache, slugify

        repo = tmp_path / "repo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
        root = str(repo.resolve())
        home = tmp_path / "claude-home"
        (home / "projects" / slugify(root)).mkdir(parents=True)
        adapter = _make_mcp_adapter([_ns_result("m", f"claude:{slugify(root)}")])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        engine._project_scopes = ProjectScopeCache(claude_config_dir=home)

        await engine.surface(
            "builtin",
            "Read",
            {"file_path": f"{root}/src/auth/jwt_handler.py"},
            LONG_RESPONSE,
            cwd=root,
        )

        assert adapter.search.await_args.kwargs["namespace"] == sorted(
            [f"claude:{slugify(root)}", "default", "shared:repo"]
        )


class TestNamespaceExclusion:
    async def test_excluded_namespaces_are_dropped_on_a_proxied_call(self):
        adapter = _make_mcp_adapter(
            [
                _ns_result("old plan", "claude-plans", 0.9),
                _ns_result("codex index", "codex", 0.8),
                _ns_result("kept memory", "default", 0.5),
            ]
        )
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "kept memory" in out
        assert "old plan" not in out and "codex index" not in out

    async def test_patterns_are_fnmatch_and_can_be_cleared(self):
        results = [
            _ns_result("archived", "archive:2025", 0.9),
            _ns_result("old plan", "claude-plans"),
        ]
        engine = SurfacingEngine(
            config=_make_config(exclude_namespaces=["archive:*"]),
            mcp_adapter=_make_mcp_adapter(results),
        )
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert "archived" not in out and "old plan" in out

    async def test_pinned_context_is_never_excluded(self):
        from memtomem_stm.surfacing.mcp_client import RemoteSearchResult

        pinned = RemoteSearchResult(
            "operator pin", 1.0, source="pin.md", namespace="codex", pinned=True
        )
        adapter = _make_compose_adapter([_remote_result("retrieved", 0.5)], pinned=[pinned])
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "operator pin" in out

    async def test_a_batch_emptied_by_exclusion_keeps_the_score_label(self):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        obs = SurfacingObservability()
        engine = SurfacingEngine(
            config=_make_config(),
            mcp_adapter=_make_mcp_adapter([_ns_result("old plan", "claude-plans", 0.9)]),
            observability=obs,
        )
        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert out == LONG_RESPONSE
        assert obs.snapshot()["skip_reasons"]["read_file"] == {"no_results_score": 1}


class TestExcludedNeighbours:
    async def test_an_excluded_context_window_neighbour_is_not_injected(self):
        from memtomem_stm.surfacing.mcp_client import (
            RemoteContextChunk,
            RemoteContextInfo,
            RemoteSearchResult,
        )

        hit = RemoteSearchResult(
            "allowed hit body",
            0.5,
            source="a.md",
            namespace="default",
            context=RemoteContextInfo(
                window_before=(RemoteContextChunk("n1", "codex neighbour text", "c.md", "codex"),),
                window_after=(
                    RemoteContextChunk("n2", "default neighbour text", "a.md", "default"),
                ),
            ),
        )
        adapter = _make_compose_adapter([hit])
        engine = SurfacingEngine(config=_make_config(context_window_size=1), mcp_adapter=adapter)

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert "allowed hit body" in out
        assert "default neighbour text" in out  # positive control: neighbours do render
        assert "codex neighbour text" not in out


_SPLIT_LABEL = ". Check the database. password"
_SPLIT_VALUE = "=demo_secret_value"


class TestBuiltinQueryPrivacy:
    """A query that looks sensitive is not sent to the LTM in any form (#1344):
    not as text, and not as its digest either, which carries none of the
    original query's meaning."""

    _SECRET = "curl 'https://api.example.invalid/?api_key=demo_secret_value'"
    _CLEAN = {"command": "curl 'https://api.example.invalid/status'"}

    @pytest.mark.parametrize(
        ("server", "tool", "args"),
        [
            ("builtin", "Bash", {"command": _SECRET, "description": "Probe the API"}),
            ("builtin", "Bash", {"description": "Probe the API", "command": _SECRET}),
            (
                "builtin",
                "shell",
                {
                    "command": [
                        "curl",
                        "-H",
                        "api_key: demo_secret_value",
                        "https://api.example.invalid/status",
                    ]
                },
            ),
            ("lc", "search_docs", {"query": "why does api_key=demo_secret_value fail"}),
            # A label and its value in separate arguments: the earliest-end
            # cut (#1749) would drop the label, so the earlier query is kept.
            ("srv", "do", {"text": _SPLIT_LABEL, "value": _SPLIT_VALUE}),
            ("builtin", "WebSearch", {"query": _SPLIT_LABEL, "value": _SPLIT_VALUE}),
            (
                "builtin",
                "Bash",
                {"command": "psql", "description": _SPLIT_LABEL, "a": _SPLIT_VALUE},
            ),
            (
                "builtin",
                "Bash",
                {
                    "command": "git status",
                    "description": "Run the tests! Then deploy it. Done.",
                    "query": _SPLIT_LABEL,
                    "value": _SPLIT_VALUE,
                },
            ),
        ],
    )
    async def test_a_sensitive_query_is_skipped_before_the_ltm(self, server, tool, args):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        adapter = _make_mcp_adapter([_ns_result("m", "default")])
        obs = SurfacingObservability()
        # One surfacing per minute: the clean call below can only reach the
        # LTM if the sensitive call left the slot untouched.
        engine = SurfacingEngine(
            config=_make_config(max_surfacings_per_minute=1),
            mcp_adapter=adapter,
            observability=obs,
        )
        should_surface = MagicMock(wraps=engine._gate.should_surface)
        engine._gate.should_surface = should_surface

        out = await engine.surface(server, tool, args, LONG_RESPONSE)

        assert out == LONG_RESPONSE
        adapter.search.assert_not_awaited()
        assert obs.snapshot()["skip_reasons"][tool] == {"sensitive_query": 1}
        should_surface.assert_not_called()

        # Positive control on the same engine.
        out = await engine.surface("builtin", "Bash", self._CLEAN, LONG_RESPONSE)

        assert out != LONG_RESPONSE
        adapter.search.assert_awaited_once()
        assert not adapter.search.await_args.kwargs["query"].startswith("hmac-sha256:")

    async def test_the_compose_path_is_skipped_too_pinned_context_included(self):
        """With ``context_compose`` available the skip covers the whole bundle:
        pinned blocks are not composed for a sensitive call either."""
        adapter = _make_compose_adapter(
            [_remote_result("retrieved", 0.9)], pinned=[_remote_result("pinned", 1.0)]
        )
        from memtomem_stm.surfacing.observability import SurfacingObservability

        obs = SurfacingObservability()
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter, observability=obs)
        args = {"command": self._SECRET, "description": "Probe the API"}

        out = await engine.surface("builtin", "Bash", args, LONG_RESPONSE)

        assert out == LONG_RESPONSE
        # Reached the engine's check, not an earlier ``no_query``.
        assert obs.snapshot()["skip_reasons"]["Bash"] == {"sensitive_query": 1}
        adapter.context_compose.assert_not_awaited()
        adapter.search.assert_not_awaited()

        # Positive control on the same engine: a clean call composes and
        # delivers the pinned block.
        out = await engine.surface("builtin", "Bash", self._CLEAN, LONG_RESPONSE)

        adapter.context_compose.assert_awaited_once()
        assert "pinned" in out


class TestProxiedQueryPrivacy:
    """#1344: a credential that a proxied tool's path, pattern or template
    route would split apart is still recognized, so the call is skipped
    before the LTM instead of searching for the tokenized words."""

    @pytest.mark.parametrize(
        ("tool", "args", "tools"),
        [
            ("search_files", {"path": "/srv/cfg/api_key=demo_secret_value/x.txt"}, {}),
            ("search_files", {"pattern": "api_key=demo_secret_value"}, {}),
            (
                "lookup",
                {"q": "{arg.email}_log", "email": "alice@example.com"},
                {"lookup": ToolSurfacingConfig(query_template="lookup {arg.q} entries")},
            ),
        ],
    )
    async def test_secret_bearing_argument_is_skipped_before_the_ltm(self, tool, args, tools):
        from memtomem_stm.surfacing.observability import SurfacingObservability

        obs = SurfacingObservability()
        adapter = _make_mcp_adapter([_ns_result("m", "default")])
        engine = SurfacingEngine(
            config=_make_config(context_tools=tools), mcp_adapter=adapter, observability=obs
        )

        out = await engine.surface("fs", tool, args, LONG_RESPONSE)

        assert out == LONG_RESPONSE
        adapter.search.assert_not_awaited()
        assert obs.snapshot()["skip_reasons"][tool] == {"sensitive_query": 1}

        # Positive control on the same engine: a clean call is searched.
        await engine.surface(
            "fs", "search_files", {"path": "/srv/cfg/settings.json"}, LONG_RESPONSE
        )
        adapter.search.assert_awaited_once()


class TestSurfaceCarriesTheBoundary:
    """``surface()`` returns the formatter's ``SurfacedText`` unchanged (#1669)."""

    @staticmethod
    def _check(out: str) -> None:
        from memtomem_stm.surfacing.surfaced_text import SurfacedText

        assert isinstance(out, SurfacedText)
        assert out.response == LONG_RESPONSE
        assert out.before == ""
        assert out.after.startswith("<surfaced-memories>\n")
        assert str.__str__(out) == f"{LONG_RESPONSE}\n\n{out.after}"

    @pytest.mark.parametrize("record_fails", [False, True], ids=["recorded", "record-fails"])
    async def test_miss_and_hit_return_the_carrier(self, record_fails):
        results = [FakeSearchResult(chunk=FakeChunk(id="m1", content="mem content"), score=0.7)]
        adapter = _make_mcp_adapter(results)
        tracker = MagicMock()
        tracker.store = MagicMock()
        tracker.store.mark_surfaced = MagicMock()
        tracker.store.get_seen_ids = MagicMock(return_value=[])
        if record_fails:
            # The failed-event-write exits re-render without the feedback id.
            tracker.record_surfacing = MagicMock(side_effect=RuntimeError("DB locked"))
        engine = SurfacingEngine(
            config=_make_config(cooldown_seconds=0),
            mcp_adapter=adapter,
            feedback_tracker=tracker,
        )
        miss = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        hit = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        assert adapter.search.await_count == 1  # the second call was a surfacing-cache hit
        for out in (miss, hit):
            self._check(out)
            assert "mem content" in out
            assert ("surfacing_id" in out) is not record_fails


# ── Compact block style: the namespace badge follows the repository scope ────

_INSIDE_UNBADGED = "- **notes/test.md** [related]: inside memory"
_INSIDE_BADGED = "- **notes/test.md** [ns:claude:-r] [related]: inside memory"
_OUTSIDE_BADGED = "- **notes/test.md** [ns:claude:-elsewhere] [related]: outside memory"


def _compact_engine(adapter, **engine_kwargs) -> SurfacingEngine:
    config = _make_config(block_style="compact", **engine_kwargs.pop("config", {}))
    engine = SurfacingEngine(config=config, mcp_adapter=adapter, **engine_kwargs)
    engine._project_scopes = _StubScopes({"/r": _scope(*_REPO_SCOPE)})
    return engine


def _inside_and_outside() -> list[FakeSearchResult]:
    """One memory from a namespace the ``/r`` scope searches, one from outside it."""
    return [
        _ns_result("inside memory", "claude:-r"),
        _ns_result("outside memory", "claude:-elsewhere"),
    ]


def _failing_tracker() -> MagicMock:
    tracker = MagicMock()
    tracker.record_surfacing = MagicMock(side_effect=RuntimeError("DB locked"))
    tracker.store = MagicMock()
    tracker.store.mark_surfaced = MagicMock()
    tracker.store.get_seen_ids = MagicMock(return_value=[])
    return tracker


class TestCompactBlockFollowsTheRepositoryScope:
    """Every render the engine makes for a scoped hook call leaves the badge
    off a memory the scope searched and keeps it on one it did not."""

    @staticmethod
    def _check_scoped(out: str) -> None:
        assert _INSIDE_UNBADGED in out
        assert _OUTSIDE_BADGED in out
        assert "claude:-r]" not in out

    async def test_miss_and_cache_hit(self):
        adapter = _make_mcp_adapter(_inside_and_outside())
        engine = _compact_engine(adapter)

        miss = await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")
        hit = await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")

        assert adapter.search.await_count == 1  # the second call was a cache hit
        self._check_scoped(miss)
        assert hit == miss  # no tracker, so no event id differs between the two

    async def test_renders_made_after_a_failed_event_write(self, caplog):
        """A failed event write renders the block again without the rating
        handle, on the miss and on the hit."""
        adapter = _make_mcp_adapter(_inside_and_outside())
        engine = _compact_engine(adapter, feedback_tracker=_failing_tracker())

        miss = await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")
        assert "Failed to record surfacing event" in caplog.text
        caplog.clear()
        hit = await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")
        assert "Failed to record cached surfacing event" in caplog.text

        assert adapter.search.await_count == 1
        for out in (miss, hit):
            assert "surfacing_id" not in out  # this is the second render
            self._check_scoped(out)

    async def test_hit_found_while_waiting_for_the_same_query(self):
        """Two identical calls at once: the second finds the first one's
        answer only after waiting for it, through the second cache lookup."""
        results = _inside_and_outside()
        adapter = AsyncMock()
        searching, release = asyncio.Event(), asyncio.Event()

        async def held_search(**_kwargs):
            searching.set()
            await release.wait()
            return (results, [], "ok")

        adapter.search = AsyncMock(side_effect=held_search)
        engine = _compact_engine(adapter)
        lookups: list[bool] = []
        cache_get = engine._cache.get

        def recording_get(key):
            found = cache_get(key)
            lookups.append(found is not None)
            return found

        engine._cache.get = recording_get

        tasks: list[asyncio.Task[str]] = []

        def call() -> asyncio.Task[str]:
            tasks.append(
                asyncio.create_task(
                    engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")
                )
            )
            return tasks[-1]

        try:
            async with asyncio.timeout(5.0):  # a regression fails here instead of hanging
                call()
                await searching.wait()
                call()
                while len(lookups) < 3:  # first: two misses; second: its miss before the lock
                    await asyncio.sleep(0)
                release.set()
                outs = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        assert lookups == [False, False, False, True]  # the hit is the lookup under the lock

        assert adapter.search.await_count == 1  # one of the two was served from the cache
        for out in outs:
            self._check_scoped(out)

    @pytest.mark.parametrize(
        ("config", "server", "tool", "args", "cwd"),
        [
            ({}, "gh", "read_file", VALID_ARGS, None),  # a proxied call carries no cwd
            ({}, "builtin", "Read", _READ_ARGS, "/elsewhere"),  # no scope for this cwd
            ({"project_scope_from_cwd": False}, "builtin", "Read", _READ_ARGS, "/r"),
        ],
    )
    async def test_a_call_without_a_scope_keeps_every_badge(self, config, server, tool, args, cwd):
        adapter = _make_mcp_adapter(_inside_and_outside())
        engine = _compact_engine(adapter, config=config)

        out = await engine.surface(server, tool, args, LONG_RESPONSE, cwd=cwd)

        assert _INSIDE_BADGED in out
        assert _OUTSIDE_BADGED in out

    async def test_a_pinned_namespace_hides_only_its_own_badge(self):
        """A pinned namespace switches the repository scope off, and the
        existing rule for ``default_namespace`` still applies."""
        results = [*_inside_and_outside(), _ns_result("shared memory", "shared:r")]
        adapter = _make_mcp_adapter(results)
        engine = _compact_engine(adapter, config={"default_namespace": "claude:-r"})
        stub = engine._project_scopes

        out = await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")

        assert stub.asked == []
        assert _INSIDE_UNBADGED in out
        assert _OUTSIDE_BADGED in out
        # ``shared:r`` is in the ``/r`` scope, which this call did not use.
        assert "- **notes/test.md** [ns:shared:r] [related]: shared memory" in out

    async def test_full_style_ignores_the_scope(self):
        adapter = _make_mcp_adapter(_inside_and_outside())
        engine = SurfacingEngine(config=_make_config(), mcp_adapter=adapter)
        engine._project_scopes = _StubScopes({"/r": _scope(*_REPO_SCOPE)})

        out = await engine.surface("builtin", "Read", _READ_ARGS, LONG_RESPONSE, cwd="/r")

        assert "[claude:-r] `" in out
        assert "[claude:-elsewhere] `" in out


# ── A failed event write: the second render holds what the first delivered ──

_FIRST_MEMORY = "first memory " + "a" * 87
_SECOND_MEMORY = "second memory " + "b" * 86
_SHORT_MEMORIES = ("alpha memory aaaaaaa", "beta memory bbbbbbbb", "gamma memory ccccccc")
_CUT = "\n... (memory block truncated)\n</surfaced-memories>"


def _working_tracker() -> MagicMock:
    tracker = MagicMock()
    tracker.store = MagicMock()
    tracker.store.mark_surfaced = MagicMock()
    tracker.store.get_seen_ids = MagicMock(return_value=[])
    return tracker


def _plain_memories(*contents: str) -> list[FakeSearchResult]:
    """Memories ``m1``, ``m2``, … scored 0.7, 0.6, 0.5."""
    return [
        FakeSearchResult(chunk=FakeChunk(id=f"m{n}", content=content), score=score)
        for n, (content, score) in enumerate(zip(contents, (0.7, 0.6, 0.5), strict=False), start=1)
    ]


# Each cap holds every bullet of its fixture without the rating lines and only
# some of them with the lines: ``cap`` one of the two long memories,
# ``pinned_cap`` the pinned bullet and the first of two retrieved ones,
# ``short_cap`` one of the three short memories.
# ``test_the_caps_separate_the_two_renders`` checks all three.
@pytest.mark.parametrize(
    ("style", "cap", "pinned_cap", "short_cap"),
    [("full", 700, 900, 590), ("compact", 450, 580, 350)],
)
class TestFailedEventWriteKeepsTheFirstRender:
    """After a failed event write the block is rendered again without the
    rating handle. The room that frees must not bring back a memory the first
    render dropped: the session claims, the cross-session rows and the webhook
    payload were all taken from the first render (#1825)."""

    @staticmethod
    def _engine(style: str, cap: int, adapter: Any = None, **kwargs: Any):
        if adapter is None:
            adapter = _make_mcp_adapter(_plain_memories(_FIRST_MEMORY, _SECOND_MEMORY))
        config = _make_config(
            block_style=style, max_injection_chars=cap, **kwargs.pop("config", {})
        )
        return SurfacingEngine(config=config, mcp_adapter=adapter, **kwargs), adapter

    @staticmethod
    def _pinned_and_two():
        from memtomem_stm.surfacing.mcp_client import RemoteSearchResult

        pinned = RemoteSearchResult(
            "operator pin " + "p" * 87, 1.0, source="pin.md", namespace="codex", pinned=True
        )
        first = _remote_result(_FIRST_MEMORY, 0.9)
        second = _remote_result(_SECOND_MEMORY, 0.8)
        return _make_compose_adapter([first, second], pinned=[pinned]), first

    async def test_the_caps_separate_the_two_renders(self, style, cap, pinned_cap, short_cap):
        """What the other tests rest on: without the rating lines every bullet
        fits, with them only the first ones do."""
        pinned_adapter, first = self._pinned_and_two()
        short_adapter = _make_mcp_adapter(_plain_memories(*_SHORT_MEMORIES))
        for adapter, limit, shown, cut, claimed in (
            (None, cap, [_FIRST_MEMORY], [_SECOND_MEMORY], ["m1"]),
            (
                pinned_adapter,
                pinned_cap,
                ["operator pin", _FIRST_MEMORY],
                [_SECOND_MEMORY],
                [first.chunk.id],
            ),
            (short_adapter, short_cap, _SHORT_MEMORIES[:1], _SHORT_MEMORIES[1:], ["m1"]),
        ):
            engine, adapter = self._engine(style, limit, adapter)
            out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "surfacing_id" not in out
            assert all(text in out for text in (*shown, *cut))
            assert not out.endswith(_CUT)

            tracker = _working_tracker()
            engine, _ = self._engine(style, limit, adapter, feedback_tracker=tracker)
            out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
            assert "surfacing_id" in out
            assert all(text in out for text in shown)
            assert not any(text in out for text in cut)
            assert out.endswith(_CUT)
            assert list(engine._surfaced_ids) == claimed
            tracker.store.mark_surfaced.assert_called_once_with(claimed)

    async def test_miss_and_hit(self, style, cap, pinned_cap, short_cap):
        tracker = _failing_tracker()
        engine, adapter = self._engine(style, cap, feedback_tracker=tracker)

        miss = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        hit = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert adapter.search.await_count == 1  # the second call was a surfacing-cache hit
        for out in (miss, hit):
            assert "surfacing_id" not in out  # this is the second render
            assert _FIRST_MEMORY in out
            assert _SECOND_MEMORY not in out
            assert out.endswith(_CUT)  # and it still says a memory was left out
        assert list(engine._surfaced_ids) == ["m1"]
        # Cross-session rows are written on the miss only.
        tracker.store.mark_surfaced.assert_called_once_with(["m1"])

    async def test_every_memory_the_first_render_dropped_stays_out(
        self, style, cap, pinned_cap, short_cap
    ):
        """Two memories were dropped and both would fit again: leaving out
        only the last one is not enough."""
        adapter = _make_mcp_adapter(_plain_memories(*_SHORT_MEMORIES))
        tracker = _failing_tracker()
        engine, _ = self._engine(style, short_cap, adapter, feedback_tracker=tracker)

        miss = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        hit = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert adapter.search.await_count == 1
        for out in (miss, hit):
            assert "surfacing_id" not in out
            assert _SHORT_MEMORIES[0] in out
            assert _SHORT_MEMORIES[1] not in out and _SHORT_MEMORIES[2] not in out
            assert out.endswith(_CUT)
        assert list(engine._surfaced_ids) == ["m1"]
        tracker.store.mark_surfaced.assert_called_once_with(["m1"])

    async def test_a_pinned_bullet_is_counted_with_the_delivered_ones(
        self, style, cap, pinned_cap, short_cap
    ):
        """The first render delivers the pinned bullet and the first retrieved
        one. A pinned bullet has no id, so the count to keep is the bullets
        rendered, not the ids delivered."""
        adapter, first = self._pinned_and_two()
        tracker = _failing_tracker()
        engine, _ = self._engine(style, pinned_cap, adapter, feedback_tracker=tracker)

        miss = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        hit = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)

        assert adapter.context_compose.await_count == 1
        for out in (miss, hit):
            assert "surfacing_id" not in out
            assert "operator pin" in out
            assert _FIRST_MEMORY in out
            assert _SECOND_MEMORY not in out
            assert out.endswith(_CUT)
        assert list(engine._surfaced_ids) == [first.chunk.id]
        tracker.store.mark_surfaced.assert_called_once_with([first.chunk.id])

    async def test_webhook_names_the_memories_the_agent_was_shown(
        self, style, cap, pinned_cap, short_cap
    ):
        captured: dict = {}

        async def capture_fire(event, payload):
            captured.update(payload)

        webhook_manager = MagicMock()
        webhook_manager.fire = capture_fire
        engine, _ = self._engine(
            style,
            cap,
            config={"fire_webhook": True},
            feedback_tracker=_failing_tracker(),
            webhook_manager=webhook_manager,
        )

        out = await engine.surface("gh", "read_file", VALID_ARGS, LONG_RESPONSE)
        await asyncio.gather(*engine._background_tasks, return_exceptions=True)

        assert _FIRST_MEMORY in out and _SECOND_MEMORY not in out
        assert captured["memory_ids"] == ["m1"]
        assert captured["scores"] == [0.7]
        assert captured["surfacing_id"] is None

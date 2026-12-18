"""Tests for observability foundation (Phase 4 of gateway improvements)."""

from __future__ import annotations

import json
import re
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from memtomem_stm.proxy.compression import PendingSelection
from memtomem_stm.proxy.config import (
    CompressionStrategy,
    ProgressiveConfig,
    ProxyConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import CallMetrics, RPSTracker, TokenTracker
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.proxy.progressive import ProgressiveChunker
from memtomem_stm.utils.trace_meta import TRACE_META_KEY


# ── RPSTracker ───────────────────────────────────────────────────────────


class TestRPSTracker:
    def test_empty_returns_zero(self):
        t = RPSTracker(window_seconds=60.0)
        assert t.rps() == 0.0

    def test_single_record(self):
        t = RPSTracker(window_seconds=60.0)
        t.record()
        assert t.rps() > 0
        assert t.rps() <= 1.0  # 1 / 60 ≈ 0.017

    def test_burst(self):
        t = RPSTracker(window_seconds=60.0)
        for _ in range(100):
            t.record()
        rps = t.rps()
        # 100 / 60 ≈ 1.67
        assert 1.0 < rps < 2.0

    def test_window_expiry(self):
        t = RPSTracker(window_seconds=1.0)
        t.record()
        assert t.rps() > 0
        # Simulate time passing
        t._timestamps[0] = time.monotonic() - 2.0
        assert t.rps() == 0.0

    def test_reset(self):
        t = RPSTracker()
        for _ in range(50):
            t.record()
        t.reset()
        assert t.rps() == 0.0

    def test_small_window(self):
        t = RPSTracker(window_seconds=1.0)
        for _ in range(10):
            t.record()
        rps = t.rps()
        assert rps == 10.0  # 10 / 1


# ── TokenTracker RPS integration ─────────────────────────────────────────


class TestTokenTrackerRPS:
    def test_summary_includes_current_rps(self):
        tracker = TokenTracker()
        s = tracker.get_summary()
        assert "current_rps" in s
        assert s["current_rps"] == 0.0

    def test_record_increments_rps(self):
        tracker = TokenTracker()
        for _ in range(5):
            tracker.record(
                CallMetrics(server="s", tool="t", original_chars=100, compressed_chars=50)
            )
        s = tracker.get_summary()
        assert s["current_rps"] > 0

    def test_record_error_increments_rps(self):
        tracker = TokenTracker()
        tracker.record_error(
            CallMetrics(
                server="s",
                tool="t",
                original_chars=0,
                compressed_chars=0,
                is_error=True,
            )
        )
        s = tracker.get_summary()
        assert s["current_rps"] > 0


# ── trace_id generation and propagation ──────────────────────────────────


def _text_content(text: str):
    return SimpleNamespace(type="text", text=text)


def _make_result(text: str, is_error: bool = False):
    return SimpleNamespace(content=[_text_content(text)], is_error=is_error)


def _make_manager() -> ProxyManager:
    server_cfg = UpstreamServerConfig(
        prefix="test",
        compression=CompressionStrategy.NONE,
        max_result_chars=50000,
        max_retries=0,
        reconnect_delay_seconds=0.0,
    )
    proxy_cfg = ProxyConfig(
        config_path=Path("/tmp/proxy.json"),
        upstream_servers={"srv": server_cfg},
    )
    mgr = ProxyManager(proxy_cfg, TokenTracker())
    session = AsyncMock()
    mgr._connections["srv"] = UpstreamConnection(
        name="srv",
        config=server_cfg,
        session=session,
        tools=[],
    )
    return mgr


class TestTraceIdPropagation:
    async def test_success_path_has_trace_id(self):
        mgr = _make_manager()
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")

        recorded: list[CallMetrics] = []
        original_record = mgr.tracker.record

        def capture(m):
            recorded.append(m)
            original_record(m)

        mgr.tracker.record = capture
        await mgr.call_tool("srv", "tool", {})

        assert len(recorded) == 1
        assert recorded[0].trace_id is not None
        assert len(recorded[0].trace_id) == 16

    async def test_error_path_has_trace_id(self):
        mgr = _make_manager()
        mgr._connections["srv"].session.call_tool.side_effect = ConnectionError("down")

        recorded_errors: list[CallMetrics] = []
        original_record_error = mgr.tracker.record_error

        def capture(m):
            recorded_errors.append(m)
            original_record_error(m)

        mgr.tracker.record_error = capture
        with patch.object(mgr, "_reconnect_server", new_callable=AsyncMock):
            with pytest.raises(ConnectionError):
                await mgr.call_tool("srv", "tool", {})

        assert len(recorded_errors) == 1
        assert recorded_errors[0].trace_id is not None
        assert len(recorded_errors[0].trace_id) == 16

    async def test_trace_ids_unique_per_call(self):
        mgr = _make_manager()
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")

        trace_ids: list[str] = []
        original_record = mgr.tracker.record

        def capture(m):
            trace_ids.append(m.trace_id)
            original_record(m)

        mgr.tracker.record = capture
        await mgr.call_tool("srv", "tool", {})
        await mgr.call_tool("srv", "tool", {})

        assert len(trace_ids) == 2
        assert trace_ids[0] != trace_ids[1]

    async def test_caller_supplied_trace_id_is_used_verbatim(self):
        mgr = _make_manager()
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")

        recorded: list[CallMetrics] = []
        original_record = mgr.tracker.record

        def capture(m):
            recorded.append(m)
            original_record(m)

        mgr.tracker.record = capture
        # bench_qa uses "bench-<sha256[:16]>" — longer than 16, arbitrary string.
        fixed = "bench-0123456789abcdef"
        await mgr.call_tool("srv", "tool", {}, trace_id=fixed)
        await mgr.call_tool("srv", "tool", {}, trace_id=fixed)

        assert [m.trace_id for m in recorded] == [fixed, fixed]


# ── Progressive delivery trace_id propagation ────────────────────────────


_KEY_RE = re.compile(r'key="(?P<key>[^"]+)"')


def _extract_key(footer_text: str) -> str:
    m = _KEY_RE.search(footer_text)
    assert m is not None, f"no key in footer: {footer_text!r}"
    return m.group("key")


class TestProgressiveTraceIdPropagation:
    def test_trace_id_reaches_progressive_response(self):
        mgr = _make_manager()
        pcfg = ProgressiveConfig(chunk_size=100)
        text = "x" * 5000

        rendered = mgr._apply_progressive(
            text, pcfg, "srv", "my-tool", trace_id="tid-deadbeef", cfg_snap=mgr._config
        )
        key = _extract_key(rendered)

        resp = mgr._get_progressive_store().get(key)
        assert resp is not None
        assert resp.trace_id == "tid-deadbeef"
        assert resp.server == "srv"
        assert resp.tool == "my-tool"

    def test_read_more_span_uses_original_trace_id(self):
        mgr = _make_manager()
        pcfg = ProgressiveConfig(chunk_size=100)
        text = "x" * 5000

        rendered = mgr._apply_progressive(
            text, pcfg, "srv", "my-tool", trace_id="tid-deadbeef", cfg_snap=mgr._config
        )
        key = _extract_key(rendered)

        recorded: list[tuple[str, dict]] = []

        def recording_traced(name, **kwargs):
            recorded.append((name, kwargs.get("metadata", {})))
            return nullcontext()

        with patch("memtomem_stm.proxy.manager.traced", recording_traced):
            mgr.read_more(key, 0)

        assert len(recorded) == 1
        name, metadata = recorded[0]
        assert name == "proxy_call_read_more"
        assert metadata == {
            "server": "srv",
            "tool": "my-tool",
            "trace_id": "tid-deadbeef",
            "key": key,
        }

    def test_read_more_backwards_compat_old_row(self):
        mgr = _make_manager()
        store = mgr._get_progressive_store()

        # Simulate a row written by a pre-PR version: no server/tool/trace_id
        # in __meta__. ProgressiveStoreAdapter.get must deserialize this
        # cleanly via dict.get(..., default), not raise KeyError.
        legacy_meta = json.dumps(
            {
                "total_lines": 1,
                "content_type": "text",
                "structure_hint": "",
                "access_count": 0,
                "ttl_seconds": 1800.0,
            }
        )
        content = "legacy-" * 100
        legacy_key = "legacy-key-12345"
        store._store.put(
            legacy_key,
            PendingSelection(
                chunks={"__content__": content, "__meta__": legacy_meta},
                format="progressive",
                created_at=time.monotonic(),
                total_chars=len(content),
            ),
        )

        resp = store.get(legacy_key)
        assert resp is not None
        assert resp.server == ""
        assert resp.tool == ""
        assert resp.trace_id is None

        # read_more on a legacy row returns a chunk (not the not-found error)
        # and emits a span with the empty/None defaults rather than crashing.
        out = mgr.read_more(legacy_key, 0, 100)
        assert "not found or expired" not in out
        assert out.startswith("legacy-")

    def test_all_apply_progressive_call_sites_pass_trace_id_kwarg(self):
        # Normal delivery, retention fallback, and structured-budget fallback
        # must preserve trace correlation. AST inspection also handles nested
        # argument expressions without prematurely ending at an inner ')'.
        import ast
        import inspect
        import textwrap

        from memtomem_stm.proxy import manager as manager_module

        src = inspect.getsource(manager_module.ProxyManager._compress_and_surface)
        calls = [
            node
            for node in ast.walk(ast.parse(textwrap.dedent(src)))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_apply_progressive"
        ]
        assert len(calls) == 3
        assert all(any(kw.arg == "trace_id" for kw in call.keywords) for call in calls)

    def test_read_more_behavior_byte_identical_on_success(self):
        # Pin the chunker construction params (chunk_size=<limit or 4000>,
        # include_hint=True) that read_more uses. If a future edit inside
        # read_more silently flips include_hint to False or swaps the
        # chunker impl, this test fires. If ProgressiveChunker internals
        # legitimately evolve, both sides move together — no fixture churn.
        mgr = _make_manager()
        pcfg = ProgressiveConfig(chunk_size=100)
        text = "abcdefghij" * 600  # 6000 chars, plenty for multiple chunks

        rendered = mgr._apply_progressive(
            text, pcfg, "srv", "tool", trace_id="tid-snapshot", cfg_snap=mgr._config
        )
        key = _extract_key(rendered)
        resp = mgr._get_progressive_store().get(key)
        assert resp is not None

        actual = mgr.read_more(key, 100, 100)

        expected = ProgressiveChunker(chunk_size=100, include_hint=True).read_chunk(
            resp.content, 100, 100, key=key, ttl_seconds=resp.ttl_seconds
        )
        assert actual == expected


# ── MetricsStore trace_id ────────────────────────────────────────────────


class TestMetricsStoreTraceId:
    def test_trace_id_column_exists(self, tmp_path):
        store = MetricsStore(tmp_path / "test.db")
        store.initialize()
        cols = {row[1] for row in store._db.execute("PRAGMA table_info(proxy_metrics)")}
        assert "trace_id" in cols
        store.close()

    def test_trace_id_stored(self, tmp_path):
        store = MetricsStore(tmp_path / "test.db")
        store.initialize()
        store.record(
            CallMetrics(
                server="srv",
                tool="tool",
                original_chars=100,
                compressed_chars=50,
                trace_id="abc123def456gh",
            )
        )
        row = store._db.execute("SELECT trace_id FROM proxy_metrics").fetchone()
        assert row[0] == "abc123def456gh"
        store.close()


# ── get_upstream_health ──────────────────────────────────────────────────


class TestUpstreamHealth:
    def test_single_connected_server(self):
        mgr = _make_manager()
        health = mgr.get_upstream_health()
        assert "srv" in health
        assert health["srv"]["connected"] is True
        assert health["srv"]["tools"] == 0

    def test_server_with_tools(self):
        mgr = _make_manager()
        fake_tools = [SimpleNamespace(name=f"t{i}") for i in range(5)]
        mgr._connections["srv"].tools = fake_tools
        health = mgr.get_upstream_health()
        assert health["srv"]["tools"] == 5

    def test_empty_connections(self):
        mgr = _make_manager()
        mgr._connections.clear()
        health = mgr.get_upstream_health()
        assert health == {}


# ── Langfuse tracing integration ─────────────────────────────────────────


class TestLangfuseTracing:
    """MVP wiring: call_tool() wraps the pipeline in a Langfuse observation.

    These tests patch the module-level ``_langfuse_client`` singleton in
    ``memtomem_stm.observability.tracing``. They also pin the OTLP emitter to
    ``None`` (the autouse fixture below): with no client *and* no emitter,
    ``traced()`` returns ``nullcontext()`` — the path every other test in this
    file already exercises implicitly. Stating that as "no client means
    nullcontext" would be false since the fan-out gained a second consumer.
    """

    @pytest.fixture(autouse=True)
    def _no_otlp_emitter(self, monkeypatch):
        """Isolate these Langfuse-only assertions from the OTLP consumer."""
        monkeypatch.setattr("memtomem_stm.observability.otlp._emitter", None)

    def test_traced_no_client_returns_nullcontext(self, monkeypatch):
        """With neither consumer producing a leg, traced() is a no-op."""
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", None)
        from memtomem_stm.observability.tracing import traced

        with traced("proxy_call", metadata={"server": "srv"}) as span:
            assert span is None  # nullcontext yields None

    def test_traced_with_client_delegates_to_sdk(self, monkeypatch):
        """With a client set, traced() forwards name+kwargs to start_as_current_observation."""
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)
        from memtomem_stm.observability.tracing import traced

        traced("proxy_call", metadata={"server": "srv", "tool": "t"})

        mock_client.start_as_current_observation.assert_called_once_with(
            name="proxy_call",
            metadata={"server": "srv", "tool": "t"},
        )

    async def test_call_tool_wraps_pipeline_in_span(self, monkeypatch):
        """ProxyManager.call_tool creates a Langfuse observation per invocation
        with nested sub-spans for each pipeline stage."""
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)

        mgr = _make_manager()
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")

        result = await mgr.call_tool("srv", "tool", {})

        # Top-level span + nested sub-spans for clean, compress, surface
        calls = mock_client.start_as_current_observation.call_args_list
        span_names = [c.kwargs["name"] for c in calls]
        assert span_names[0] == "proxy_call"
        assert "proxy_call_clean" in span_names
        assert "proxy_call_compress" in span_names
        assert "proxy_call_surface" in span_names

        # Top-level span has correct metadata
        top_call = calls[0]
        metadata = top_call.kwargs["metadata"]
        assert metadata["server"] == "srv"
        assert metadata["tool"] == "tool"
        assert isinstance(metadata["trace_id"], str)
        assert len(metadata["trace_id"]) == 16

        # Return value still flows through
        assert result == "ok"

    def test_sampling_skips_tracing(self, monkeypatch):
        """When sampling_rate < 1.0 and the roll misses, traced() returns nullcontext."""
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)
        monkeypatch.setattr("memtomem_stm.observability.tracing._sampling_rate", 0.0)
        from memtomem_stm.observability.tracing import traced

        ctx = traced("proxy_call", metadata={})
        # With rate=0.0, every call should be sampled out → nullcontext
        assert type(ctx).__name__ == "nullcontext"
        mock_client.start_as_current_observation.assert_not_called()

    def test_sampling_rate_one_always_traces(self, monkeypatch):
        """sampling_rate=1.0 means every call is traced."""
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)
        monkeypatch.setattr("memtomem_stm.observability.tracing._sampling_rate", 1.0)
        from memtomem_stm.observability.tracing import traced

        traced("proxy_call", metadata={})
        mock_client.start_as_current_observation.assert_called_once()

    async def test_call_tool_span_wraps_error_path(self, monkeypatch):
        """On upstream failure, the span is still created and the exception propagates."""
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)

        mgr = _make_manager()
        mgr._connections["srv"].session.call_tool.side_effect = ConnectionError("down")

        with patch.object(mgr, "_reconnect_server", new_callable=AsyncMock):
            with pytest.raises(ConnectionError):
                await mgr.call_tool("srv", "tool", {})

        # The outer proxy_call span is still opened first, and the upstream
        # RPC gets its own nested span even on the failure path (#789) —
        # upstream-vs-pipeline time is exactly what a failure is worth
        # attributing.
        calls = mock_client.start_as_current_observation.call_args_list
        span_names = [c.kwargs["name"] for c in calls]
        assert span_names[0] == "proxy_call"
        assert "upstream_rpc" in span_names
        assert calls[0].kwargs["metadata"]["server"] == "srv"


# ── Surfacing tool spans ─────────────────────────────────────────────────


class TestSurfacingToolSpans:
    """Verify that stm_surfacing_feedback/stats create Langfuse observations."""

    async def test_surfacing_feedback_creates_span(self, monkeypatch):
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)

        mock_engine = AsyncMock()
        mock_engine.handle_feedback.return_value = "ok"

        from memtomem_stm.server import STMContext, stm_surfacing_feedback
        from memtomem_stm.config import STMConfig

        cfg = ProxyConfig(config_path="/tmp/p.json", upstream_servers={})
        app = STMContext(
            config=STMConfig(),
            proxy_manager=ProxyManager(cfg, TokenTracker()),
            tracker=TokenTracker(),
            surfacing_engine=mock_engine,
            feedback_tracker=None,
            compression_feedback_tracker=None,
            progressive_reads_tracker=None,
        )
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))

        await stm_surfacing_feedback(surfacing_id="s1", rating="helpful", memory_id="m1", ctx=ctx)

        calls = mock_client.start_as_current_observation.call_args_list
        span_names = [c.kwargs["name"] for c in calls]
        assert "stm_surfacing_feedback" in span_names

        fb_call = next(c for c in calls if c.kwargs["name"] == "stm_surfacing_feedback")
        meta = fb_call.kwargs["metadata"]
        assert meta["surfacing_id"] == "s1"
        assert meta["rating"] == "helpful"
        assert meta["memory_id"] == "m1"

    async def test_surfacing_stats_creates_span(self, monkeypatch):
        mock_client = MagicMock()
        monkeypatch.setattr("memtomem_stm.observability.tracing._langfuse_client", mock_client)

        mock_tracker = MagicMock()
        mock_tracker.get_stats.return_value = {
            "events_total": 5,
            "distinct_tools": 1,
            "date_range": {"first": None, "last": None},
            "per_tool_breakdown": [],
            "rating_distribution": {"helpful": 2},
            "total_feedback": 2,
            "recent": [],
        }

        from memtomem_stm.server import STMContext, stm_surfacing_stats
        from memtomem_stm.config import STMConfig

        cfg = ProxyConfig(config_path="/tmp/p.json", upstream_servers={})
        app = STMContext(
            config=STMConfig(),
            proxy_manager=ProxyManager(cfg, TokenTracker()),
            tracker=TokenTracker(),
            surfacing_engine=None,
            feedback_tracker=mock_tracker,
            compression_feedback_tracker=None,
            progressive_reads_tracker=None,
        )
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))

        await stm_surfacing_stats(tool="t", ctx=ctx)

        calls = mock_client.start_as_current_observation.call_args_list
        span_names = [c.kwargs["name"] for c in calls]
        assert "stm_surfacing_stats" in span_names

        stats_call = next(c for c in calls if c.kwargs["name"] == "stm_surfacing_stats")
        assert stats_call.kwargs["metadata"]["tool"] == "t"


# ── Trace ID propagation to upstream ──────────────────────────────────────


class TestTraceIdUpstreamPropagation:
    """STM's trace id reaches the upstream and the LTM in the request ``_meta``,
    never in the tool's arguments (#1813; it used to be a ``_trace_id`` argument,
    which strict upstreams reject)."""

    async def test_trace_id_propagated_to_upstream_meta(self):
        """call_tool sends the trace id in session.call_tool's ``meta``."""
        mgr = _make_manager()
        session = mgr._connections["srv"].session
        session.call_tool.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="ok")], is_error=False
        )

        await mgr.call_tool("srv", "tool", {"q": "test"})

        call_args = session.call_tool.call_args
        upstream_args = call_args.args[1]  # second positional arg is the dict
        assert "_trace_id" not in upstream_args
        assert len(call_args.kwargs["meta"][TRACE_META_KEY]) == 16

    async def test_mcp_client_search_includes_trace_id(self):
        """McpClientSearchAdapter.search() sends the trace id in ``meta``."""
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.config import SurfacingConfig

        adapter = McpClientSearchAdapter(SurfacingConfig())
        mock_session = AsyncMock()
        mock_session.call_tool.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="No results")]
        )
        adapter._session = mock_session

        await adapter.search("test query", trace_id="abc123")

        call_args = mock_session.call_tool.call_args
        assert "_trace_id" not in call_args.args[1]
        assert call_args.kwargs["meta"] == {TRACE_META_KEY: "abc123"}

    async def test_mcp_client_search_no_trace_id(self):
        """Without trace_id, neither args nor ``meta`` carry one."""
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.config import SurfacingConfig

        adapter = McpClientSearchAdapter(SurfacingConfig())
        mock_session = AsyncMock()
        mock_session.call_tool.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="No results")]
        )
        adapter._session = mock_session

        await adapter.search("test query")

        call_args = mock_session.call_tool.call_args
        assert "_trace_id" not in call_args.args[1]
        assert "meta" not in call_args.kwargs

    async def test_mcp_client_increment_access_includes_trace_id(self):
        """increment_access sends the trace id in ``meta``."""
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.config import SurfacingConfig

        adapter = McpClientSearchAdapter(SurfacingConfig())
        mock_session = AsyncMock()
        adapter._session = mock_session

        await adapter.increment_access(["chunk1"], trace_id="xyz789")

        call_args = mock_session.call_tool.call_args
        assert "_trace_id" not in call_args.args[1]
        assert call_args.kwargs["meta"] == {TRACE_META_KEY: "xyz789"}

    async def test_mcp_client_scratch_list_includes_trace_id(self):
        """scratch_list sends the trace id in ``meta``."""
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
        from memtomem_stm.surfacing.config import SurfacingConfig

        adapter = McpClientSearchAdapter(SurfacingConfig())
        mock_session = AsyncMock()
        mock_session.call_tool.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="")]
        )
        adapter._session = mock_session

        await adapter.scratch_list(trace_id="trace456")

        call_args = mock_session.call_tool.call_args
        assert "_trace_id" not in call_args.args[1]
        assert call_args.kwargs["meta"] == {TRACE_META_KEY: "trace456"}

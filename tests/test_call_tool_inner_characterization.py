"""Characterization net for the ``ProxyManager._call_tool_inner`` refactor (A1).

These tests pin the cross-stage invariants that the staged extract-method
refactor (PR1 → PR4b) must preserve byte-for-byte. They intentionally target the
ORCHESTRATION seams the refactor touches, which the per-stage unit tests do not
exercise end-to-end:

- **R1**  ``compressed_chars`` is the initial ``len(compressed)`` on both
  branches (the former dual basis was corrected by #1039).
- **R3**  the cache stores the PRE-surfacing ``compressed`` — not ``cleaned`` and
  not ``surfaced``.
- **R5**  the cache key uses the unmutated ``cache_args`` (no ``_trace_id``).
- **R6**  progressive paths surface via ``_apply_surfacing_on_progressive`` while
  non-progressive paths use ``_apply_surfacing`` — and the recorded
  ``surfacing_on_progressive_ok`` / ``surface_error`` match the engine outcome.
- **R8**  a non-text-only response records a ``0/0`` metric and returns the list;
  an empty response records the same ``0/0`` metric and returns the sentinel
  string. (Amended by #558 — through the A1 refactor the empty branch recorded
  NOTHING; it now records so ``total_invocations = total_calls + cache_hits +
  total_errors`` reconciles for eligible empty responses whose miss/unstorable
  were counted.)
- **R10** every internal consumer (surfacing, auto-index, extract) receives the
  mutated ``upstream_args`` (with ``_trace_id``); ``cache.set`` and the upstream
  call receive the unmutated ``cache_args``. (Amended by #1813 — the upstream used
  to receive ``_trace_id`` as an argument; it now gets the id in ``_meta``.)
- ``scorer_fallback`` reflects a relevance-scorer fallback during compression.

These contracts originally protected PR1-PR4b from behavior changes. Subsequent
intentional fixes are identified alongside their amended assertions.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from memtomem_stm.proxy.cache import ProxyCache
from memtomem_stm.proxy.config import (
    AutoIndexConfig,
    CompressionStrategy,
    ExtractionConfig,
    ProgressiveConfig,
    ProxyConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import ProxyManager
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.utils.trace_meta import TRACE_META_KEY
from helpers import FakeSurfacingEngine, fake_tool_result, wire_proxy_manager


# ── fixtures / helpers ───────────────────────────────────────────────────


def _build_mgr(
    tmp_path: Path,
    *,
    compression: CompressionStrategy = CompressionStrategy.TRUNCATE,
    max_result_chars: int = 50000,
    min_retention: float = 0.65,
    progressive: ProgressiveConfig | None = None,
    with_cache: bool = False,
    index_engine: object | None = None,
    auto_index: AutoIndexConfig | None = None,
    extraction: ExtractionConfig | None = None,
) -> tuple[ProxyManager, MetricsStore, ProxyCache | None]:
    """ProxyManager wired to a real MetricsStore (and optionally a real
    ProxyCache) with a mocked upstream session — the same seam the existing
    pipeline tests use."""
    server_cfg = UpstreamServerConfig(
        prefix="test",
        compression=compression,
        max_result_chars=max_result_chars,
        max_retries=0,
        reconnect_delay_seconds=0.0,
        progressive=progressive,
    )
    cfg_kwargs: dict = {
        "config_path": tmp_path / "proxy.json",
        "upstream_servers": {"srv": server_cfg},
        "min_result_retention": min_retention,
    }
    if auto_index is not None:
        cfg_kwargs["auto_index"] = auto_index
    if extraction is not None:
        cfg_kwargs["extraction"] = extraction
    proxy_cfg = ProxyConfig(**cfg_kwargs)
    return wire_proxy_manager(
        proxy_cfg,
        server_cfg,
        tmp_path,
        index_engine=index_engine,
        with_cache=with_cache,
    )


@pytest.fixture
def make_mgr(tmp_path):
    """Factory wrapping ``_build_mgr`` that closes every SQLite handle it opens
    at teardown (avoids leaked MetricsStore / ProxyCache connections)."""
    opened: list[tuple[MetricsStore, ProxyCache | None]] = []

    def _factory(**kwargs):
        mgr, store, cache = _build_mgr(tmp_path, **kwargs)
        opened.append((store, cache))
        return mgr, store, cache

    yield _factory

    for store, cache in opened:
        try:
            store.close()
        except Exception:
            pass
        if cache is not None:
            try:
                cache.close()
            except Exception:
                pass


def _latest(store: MetricsStore, *cols: str) -> dict | None:
    row = store._db.execute(
        f"SELECT {', '.join(cols)} FROM proxy_metrics ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(zip(cols, row)) if row is not None else None


def _row_count(store: MetricsStore) -> int:
    return store._db.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()[0]


# ── R1: compressed_chars differs by branch ───────────────────────────────


@pytest.mark.asyncio
class TestCompressedCharsInitialResponse:
    async def test_compress_branch_records_len_of_returned_compressed(self, make_mgr):
        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.TRUNCATE,
            max_result_chars=500,
            min_retention=0.0,  # disable the ratio-guard ladder
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result("word " * 1000)
        # No surfacing engine and no index → the returned value IS `compressed`.
        result = await mgr.call_tool("srv", "tool", {})
        row = _latest(store, "compressed_chars", "cleaned_chars", "compression_strategy")
        assert row["compression_strategy"] == "truncate"
        assert row["compressed_chars"] == len(result)  # metric == len(compressed)
        assert row["compressed_chars"] < row["cleaned_chars"]

    async def test_progressive_branch_records_initial_response_length(self, make_mgr):
        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        # Pin cleaned == upstream so both metric columns are anchored to a known
        # length, not merely compared to each other.
        mgr._clean_shaped_text = lambda shaped, cfg: shaped.original_text
        text = "content paragraph. " * 200  # 3800 chars, single line → no cleaning collapse
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(text)
        result = await mgr.call_tool("srv", "tool", {})
        assert "stm_proxy_read_more" in result
        row = _latest(store, "compressed_chars", "cleaned_chars", "compression_strategy")
        assert row["compression_strategy"] == "progressive"
        assert row["cleaned_chars"] == len(text)
        assert row["compressed_chars"] == len(result) < len(text)


# ── R3 / R5: cache stores pre-surfacing compressed, keyed on cache_args ───


@pytest.mark.asyncio
class TestCacheStoresPreSurfacing:
    async def test_cache_stores_compressed_not_cleaned_or_surfaced(self, make_mgr):
        """Three distinct values — cleaned (upstream), compressed (sentinel),
        surfaced (sentinel+marker) — so the cache must hold exactly the
        pre-surfacing compressed payload, never the cleaned source or the
        surfaced output."""
        mgr, store, cache = make_mgr(
            compression=CompressionStrategy.TRUNCATE, min_retention=0.0, with_cache=True
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "CLEANED-SOURCE-TEXT " * 50
        )

        async def fake_compress(*args, **kwargs):
            return "COMPRESSED-SENTINEL", None

        async def fake_surface(
            server, tool, arguments, text, *, trace_id=None, context_query=None, cfg_snap=None
        ):
            return text + " [[SURFACED]]"

        mgr._apply_compression = fake_compress
        mgr._apply_surfacing = fake_surface

        result = await mgr.call_tool("srv", "tool", {})
        assert result == "COMPRESSED-SENTINEL [[SURFACED]]"  # compressed, then surfaced
        cached = cache.get(
            "srv",
            "tool",
            {},
            config_fingerprint=mgr._cache_key_fingerprint("srv", "tool", cfg_snap=mgr._config),
        )
        assert cached == "COMPRESSED-SENTINEL"  # pre-surfacing compressed only

    async def test_cache_key_args_exclude_trace_id(self, make_mgr):
        mgr, store, cache = make_mgr(with_cache=True)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result("payload")

        captured: dict = {}
        real_set = cache.set

        def spy_set(server, tool, args, value, **kwargs):
            captured["args"] = dict(args)
            captured["value"] = value
            return real_set(server, tool, args, value, **kwargs)

        cache.set = spy_set
        await mgr.call_tool("srv", "tool", {"q": "x"})
        assert captured["args"] == {"q": "x"}  # the unmutated snapshot
        assert "_trace_id" not in captured["args"]


# ── R10: which arg dict each consumer receives ───────────────────────────


@pytest.mark.asyncio
class TestArgsRouting:
    async def test_surfacing_gets_mutated_args_upstream_and_cache_get_snapshot(self, make_mgr):
        mgr, store, cache = make_mgr(with_cache=True)
        session = mgr._connections["srv"].session
        session.call_tool.return_value = fake_tool_result("data")

        surf_spy = AsyncMock(wraps=mgr._apply_surfacing)
        mgr._apply_surfacing = surf_spy

        captured: dict = {}
        real_set = cache.set

        def spy_set(server, tool, args, value, **kwargs):
            captured["args"] = dict(args)
            return real_set(server, tool, args, value, **kwargs)

        cache.set = spy_set
        await mgr.call_tool("srv", "tool", {"q": "x"})

        # The upstream call receives the trace-free args and the id in ``_meta``
        # (#1813); surfacing receives the MUTATED upstream_args.
        assert session.call_tool.await_args.args[1] == {"q": "x"}
        assert TRACE_META_KEY in session.call_tool.await_args.kwargs["meta"]
        assert "_trace_id" in surf_spy.await_args.args[2]  # arguments is positional #3
        # cache.set receives the UNMUTATED snapshot
        assert "_trace_id" not in captured["args"]
        assert captured["args"] == {"q": "x"}

    async def test_index_and_extract_get_mutated_args(self, make_mgr):
        """Stage-4 consumers (auto-index, extract) must also receive the mutated
        `upstream_args` — a refactor that handed them `cache_args` would drop
        trace propagation silently."""
        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.TRUNCATE,
            index_engine=object(),
            auto_index=AutoIndexConfig(enabled=True, background=False, min_chars=1),
            extraction=ExtractionConfig(enabled=True, background=False, min_response_chars=1),
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "some upstream text body"
        )

        captured: dict = {}

        async def fake_index(server, tool, arguments, cleaned, **kwargs):
            captured["index"] = arguments
            return SimpleNamespace(summary=cleaned, ok=True, error=None, chunks_indexed=0)

        async def fake_extract(server, tool, arguments, cleaned, **kwargs):
            captured["extract"] = arguments
            return SimpleNamespace(ok=True, error=None)

        mgr._auto_index_response = fake_index
        mgr._extract_and_store = fake_extract

        await mgr.call_tool("srv", "tool", {"q": "x"})
        assert "_trace_id" in captured["index"]
        assert "_trace_id" in captured["extract"]


# ── R6: surfacing-helper selection per path ──────────────────────────────


@pytest.mark.asyncio
class TestSurfacingHelperSelection:
    @staticmethod
    def _spy_both(mgr):
        plain = AsyncMock(wraps=mgr._apply_surfacing)
        prog = AsyncMock(wraps=mgr._apply_surfacing_on_progressive)
        mgr._apply_surfacing = plain
        mgr._apply_surfacing_on_progressive = prog
        return plain, prog

    async def test_non_progressive_uses_plain_surfacing(self, make_mgr):
        mgr, store, _ = make_mgr(compression=CompressionStrategy.TRUNCATE)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result("small text")
        plain, prog = self._spy_both(mgr)
        await mgr.call_tool("srv", "tool", {})
        plain.assert_awaited_once()
        prog.assert_not_awaited()

    async def test_primary_progressive_uses_progressive_surfacing(self, make_mgr):
        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "content paragraph. " * 200
        )
        plain, prog = self._spy_both(mgr)
        await mgr.call_tool("srv", "tool", {})
        prog.assert_awaited_once()
        plain.assert_not_awaited()

    async def test_progressive_fallback_uses_progressive_surfacing(self, make_mgr):
        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.TRUNCATE,
            min_retention=0.65,
            max_result_chars=500,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "content paragraph. " * 800  # enough content for progressive delivery
        )
        # Exercise a materially undersized result, not the boundary-rounding
        # shortfall corrected by #1038; this test owns surfacing routing.
        mgr._apply_compression = AsyncMock(return_value=("short output", None))
        plain, prog = self._spy_both(mgr)
        await mgr.call_tool("srv", "tool", {})
        row = _latest(store, "compression_strategy")
        assert row["compression_strategy"] == "truncate→progressive_fallback"
        prog.assert_awaited_once()
        plain.assert_not_awaited()


# ── R6 (codex M3): surfacing_on_progressive_ok / surface_error metrics ────


@pytest.mark.asyncio
class TestSurfacingOnProgressiveMetric:
    @staticmethod
    def _progressive_mgr(make_mgr):
        return make_mgr(
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )

    async def test_append_mode_records_ok_true(self, make_mgr):
        mgr, store, _ = self._progressive_mgr(make_mgr)
        mgr._surfacing_engine = FakeSurfacingEngine("append", suffix=" [mem]")
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "content paragraph. " * 200
        )
        result = await mgr.call_tool("srv", "tool", {})
        # append must keep the progressive protocol intact (footer survives)
        assert "stm_proxy_read_more" in result
        assert result.endswith(" [mem]")
        row = _latest(store, "surfacing_on_progressive_ok", "surface_error", "compression_strategy")
        assert row["compression_strategy"] == "progressive"
        assert row["surfacing_on_progressive_ok"] == 1
        assert row["surface_error"] is None

    async def test_prepend_mode_records_ok_none(self, make_mgr):
        mgr, store, _ = self._progressive_mgr(make_mgr)
        mgr._surfacing_engine = FakeSurfacingEngine("prepend")
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "content paragraph. " * 200
        )
        result = await mgr.call_tool("srv", "tool", {})
        assert "stm_proxy_read_more" in result  # prepend skips surfacing → footer intact
        assert not result.endswith(" [mem]")
        row = _latest(store, "surfacing_on_progressive_ok", "surface_error")
        assert row["surfacing_on_progressive_ok"] is None
        assert row["surface_error"] is None

    async def test_surface_exception_records_ok_false_and_error(self, make_mgr):
        mgr, store, _ = self._progressive_mgr(make_mgr)
        mgr._surfacing_engine = FakeSurfacingEngine("append", raises=RuntimeError("boom"))
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            "content paragraph. " * 200
        )
        result = await mgr.call_tool("srv", "tool", {})
        assert "stm_proxy_read_more" in result  # failure → original chunk returned
        row = _latest(store, "surfacing_on_progressive_ok", "surface_error")
        assert row["surfacing_on_progressive_ok"] == 0
        assert row["surface_error"] == "RuntimeError"

    async def test_non_progressive_records_ok_none(self, make_mgr):
        mgr, store, _ = make_mgr(compression=CompressionStrategy.TRUNCATE)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result("small text")
        await mgr.call_tool("srv", "tool", {})
        row = _latest(store, "surfacing_on_progressive_ok")
        assert row["surfacing_on_progressive_ok"] is None


# ── source_response_chars forwarding (#676/#679 docs pin) ─────────────────


class _CapturingSurfacingEngine:
    """Records each ``surface(...)`` call. Its signature INCLUDES
    ``source_response_chars`` so the manager's ``inspect.signature`` capability
    check forwards the value (a bare AsyncMock/``_FakeSurfacingEngine`` lacks
    the param and would take the legacy no-forward branch instead)."""

    def __init__(self, mode: str = "append", *, suffix: str = " [mem]"):
        self.injection_mode = mode
        self.observability = None
        self._suffix = suffix
        self.calls: list[dict] = []

    async def surface(
        self,
        *,
        server: str,
        tool: str,
        arguments: dict,
        response_text: str,
        trace_id=None,
        context_query=None,
        source_response_chars=None,
    ) -> str:
        self.calls.append(
            {
                "arguments": dict(arguments),
                "response_text": response_text,
                "source_response_chars": source_response_chars,
            }
        )
        return response_text + self._suffix


@pytest.mark.asyncio
class TestSourceResponseCharsForwarding:
    """docs/surfacing.md (#676/#679) claims the proxy threads
    ``source_response_chars = len(cleaned)`` — the post-CLEAN, PRE-compression
    size — into surfacing, so a large response compressed below the gate still
    surfaces. Pin the manager side of that contract on both the compress and
    progressive paths (the engine side is pinned in test_surfacing_engine.py)."""

    async def test_compress_branch_forwards_len_cleaned(self, make_mgr):
        mgr, _store, _ = make_mgr(
            compression=CompressionStrategy.TRUNCATE,
            max_result_chars=500,
            min_retention=0.0,
        )
        # pin cleaned == upstream
        mgr._clean_shaped_text = lambda shaped, cfg: shaped.original_text
        engine = _CapturingSurfacingEngine()
        mgr._surfacing_engine = engine
        text = "word " * 1000  # 5000 chars, TRUNCATEd well below 500
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(text)

        result = await mgr.call_tool("srv", "tool", {})

        assert engine.calls, "surface() was not invoked"
        call = engine.calls[-1]
        # Forwarded value is the pre-compression cleaned length, not the tiny
        # compressed text the engine actually receives.
        assert call["source_response_chars"] == len(text)
        assert len(call["response_text"]) < len(text)
        # The private carrier key is stripped before reaching the engine.
        assert "_stm_source_response_chars" not in call["arguments"]
        assert result.endswith(" [mem]")

    async def test_cache_hit_keeps_precompression_size_for_real_surfacing(self, make_mgr):
        from memtomem_stm.surfacing.engine import SurfacingEngine
        from test_surfacing_engine import (
            FakeChunk,
            FakeSearchResult,
            _make_config,
            _make_mcp_adapter,
        )

        mgr, _, cache = make_mgr(
            compression=CompressionStrategy.TRUNCATE,
            max_result_chars=500,
            min_retention=0.0,
            with_cache=True,
        )
        adapter = _make_mcp_adapter(
            [
                FakeSearchResult(
                    FakeChunk(id="memory-size", content="Remember this application design"), 0.9
                ),
            ]
        )
        engine = SurfacingEngine(_make_config(min_response_chars=1000), mcp_adapter=adapter)
        mgr._surfacing_engine = engine
        mgr._clean_shaped_text = lambda shaped, cfg: shaped.original_text
        session = mgr._connections["srv"].session
        session.call_tool.return_value = fake_tool_result("word " * 1000)
        try:
            cold = await mgr.call_tool("srv", "read_file", {"path": "src/app.py"})
            cache.close()
            cache.initialize()
            warm = await mgr.call_tool("srv", "read_file", {"path": "src/app.py"})
            assert "Remember this application design" in cold
            assert "Remember this application design" in warm
            assert session.call_tool.await_count == adapter.search.await_count == 1
        finally:
            await engine.stop()

    async def test_progressive_branch_forwards_len_cleaned(self, make_mgr):
        mgr, _store, _ = make_mgr(
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        mgr._clean_shaped_text = lambda shaped, cfg: shaped.original_text
        engine = _CapturingSurfacingEngine()
        mgr._surfacing_engine = engine
        text = "content paragraph. " * 200  # 3800 chars, first chunk = 500
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(text)

        result = await mgr.call_tool("srv", "tool", {})

        assert "stm_proxy_read_more" in result  # progressive footer intact
        assert engine.calls, "surface() was not invoked"
        call = engine.calls[-1]
        assert call["source_response_chars"] == len(text)
        assert "_stm_source_response_chars" not in call["arguments"]


# ── R8: early-return metric ownership ────────────────────────────────────


@pytest.mark.asyncio
class TestEarlyReturnMetrics:
    async def test_non_text_only_records_zero_metric(self, make_mgr):
        mgr, store, _ = make_mgr()
        img = SimpleNamespace(type="image", data="x", mimeType="image/png")
        mgr._connections["srv"].session.call_tool.return_value = SimpleNamespace(
            content=[img], is_error=False
        )
        result = await mgr.call_tool("srv", "tool", {})
        assert isinstance(result, list)
        assert len(result) == 1
        assert _row_count(store) == 1
        row = _latest(store, "original_chars", "compressed_chars")
        assert row["original_chars"] == 0
        assert row["compressed_chars"] == 0

    async def test_empty_response_records_zero_metric(self, make_mgr):
        # Amended by #558 (was: records NOTHING): an empty response is a live
        # upstream call, so it records the same 0/0 metric as the non-text
        # branch — otherwise its recorded miss/unstorable would have no
        # matching call and the invocation reconciliation would be false.
        mgr, store, _ = make_mgr()
        mgr._connections["srv"].session.call_tool.return_value = SimpleNamespace(
            content=[], is_error=False
        )
        result = await mgr.call_tool("srv", "tool", {})
        assert result == "[empty response]"
        assert _row_count(store) == 1
        row = _latest(store, "original_chars", "compressed_chars")
        assert row["original_chars"] == 0
        assert row["compressed_chars"] == 0


# ── scorer_fallback recorded per compression operation ───────────────────


@pytest.mark.asyncio
class TestScorerFallbackRecorded:
    async def test_true_when_scorer_falls_back_during_compression(self, make_mgr):
        from memtomem_stm.proxy.relevance import note_scorer_fallback

        mgr, store, _ = make_mgr(compression=CompressionStrategy.TRUNCATE, min_retention=0.0)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result("some text")

        async def bump(*args, **kwargs):
            note_scorer_fallback()
            return "compressed-out", None

        mgr._apply_compression = bump
        await mgr.call_tool("srv", "tool", {})
        row = _latest(store, "scorer_fallback")
        assert row["scorer_fallback"] == 1

    async def test_false_when_scorer_count_stable(self, make_mgr):
        mgr, store, _ = make_mgr(compression=CompressionStrategy.TRUNCATE, min_retention=0.0)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result("some text")

        async def no_bump(*args, **kwargs):
            return "compressed-out", None

        mgr._apply_compression = no_bump
        await mgr.call_tool("srv", "tool", {})
        row = _latest(store, "scorer_fallback")
        assert row["scorer_fallback"] == 0

    async def test_concurrent_calls_isolate_scorer_fallback(self, make_mgr):
        """A concurrent request's embedding fallback must not taint a peer call."""
        import asyncio
        import threading
        from memtomem_stm.proxy.relevance import EmbeddingScorer

        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.TRUNCATE,
            max_result_chars=300,
            min_retention=0.0,
        )
        scorer = EmbeddingScorer(provider="ollama", model="m", base_url="http://127.0.0.1:9")
        b_entered = threading.Event()
        release_a = threading.Event()

        def fake_score_via_embedding(query: str, sections: list[tuple[str, str]]) -> list[float]:
            if query == "fail-query":
                b_entered.set()
                raise RuntimeError("embedding backend down")
            b_entered.wait(timeout=2.0)
            release_a.wait(timeout=2.0)
            return [1.0] * len(sections)

        scorer._score_via_embedding = fake_score_via_embedding  # type: ignore[method-assign]
        mgr._relevance_scorer_instance = scorer
        body = (
            "# Alpha\nfirst line\n"
            + ("alpha detail line\n" * 30)
            + "\n# Beta\nfirst line\n"
            + ("beta detail line\n" * 30)
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(body)

        async def run_b():
            try:
                await mgr.call_tool("srv", "tool_b", {"_context_query": "fail-query"})
            finally:
                release_a.set()

        await asyncio.gather(
            mgr.call_tool("srv", "tool_a", {"_context_query": "ok-query"}),
            run_b(),
        )
        rows = {
            tool: fb
            for tool, fb in store._db.execute(
                "SELECT tool, scorer_fallback FROM proxy_metrics"
            ).fetchall()
        }
        assert rows["tool_a"] == 0
        assert rows["tool_b"] == 1

    async def test_selective_cached_scorer_fallback_recorded(self, make_mgr):
        """SELECTIVE's cached compressor scorer fallback is recorded even when
        the manager's live scorer slot holds a different instance."""
        from memtomem_stm.proxy.relevance import BM25Scorer, EmbeddingScorer

        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.SELECTIVE,
            max_result_chars=200,
            min_retention=0.0,
        )
        failing_scorer = EmbeddingScorer(
            provider="ollama", model="m", base_url="http://127.0.0.1:9"
        )

        def fail_embed(query: str, sections: list[tuple[str, str]]) -> list[float]:
            raise RuntimeError("ollama offline")

        failing_scorer._score_via_embedding = fail_embed  # type: ignore[method-assign]
        _give_selective_views(mgr, failing_scorer)
        # Live manager scorer is a healthy BM25Scorer — old delta check missed
        # the selective compressor's failing EmbeddingScorer.
        mgr._relevance_scorer_instance = BM25Scorer()
        md = "\n\n".join(f"## Section {i}\nlead line\n" + ("word line\n" * 30) for i in range(6))
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(md)

        await mgr.call_tool("srv", "tool_sel", {"_context_query": "section 2"})
        row = _latest(store, "scorer_fallback")
        assert row["scorer_fallback"] == 1

    async def test_ratio_guard_ladder_scorer_fallback_recorded(self, make_mgr):
        """A scorer fallback inside the ratio-guard Tier-3 truncate fallback is recorded."""
        from memtomem_stm.proxy.relevance import EmbeddingScorer

        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.EXTRACT_FIELDS,
            max_result_chars=300,
            min_retention=0.80,
        )
        failing_scorer = EmbeddingScorer(
            provider="ollama", model="m", base_url="http://127.0.0.1:9"
        )

        def fail_embed(query: str, sections: list[tuple[str, str]]) -> list[float]:
            raise RuntimeError("ollama offline")

        failing_scorer._score_via_embedding = fail_embed  # type: ignore[method-assign]
        mgr._relevance_scorer_instance = failing_scorer
        # >10 lines of plain markdown with 2 headings (<3 headings skips hybrid
        # Tier 2, <chunk_size skips progressive Tier 1). FieldExtractCompressor's
        # text branch keeps only 5 head + 5 tail lines (violating the 0.80 floor),
        # so the ratio guard falls back to Tier 3 TruncateCompressor, which scores
        # the 2 sections against context_query.
        body = (
            "# Alpha\nlead a\n"
            + ("detail line a\n" * 40)
            + "\n# Beta\nlead b\n"
            + ("detail line b\n" * 40)
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(body)

        await mgr.call_tool("srv", "tool_ladder", {"_context_query": "beta"})
        row = _latest(store, "compression_strategy", "scorer_fallback")
        assert row["compression_strategy"] == "extract_fields→truncate_fallback"
        assert row["scorer_fallback"] == 1

    async def test_ratio_guard_hybrid_store_error_preserves_scorer_fallback(self, make_mgr):
        """If Tier-2 hybrid's cached scorer falls back and its pending-store
        write then raises, falling through to a healthy Tier-3 truncate must
        still preserve scorer_fallback=1."""
        import sqlite3
        from memtomem_stm.proxy.relevance import BM25Scorer, EmbeddingScorer

        mgr, store, _ = make_mgr(
            compression=CompressionStrategy.EXTRACT_FIELDS,
            max_result_chars=300,
            min_retention=0.80,
        )
        failing_scorer = EmbeddingScorer(
            provider="ollama", model="m", base_url="http://127.0.0.1:9"
        )

        def fail_embed(query: str, sections: list[tuple[str, str]]) -> list[float]:
            raise RuntimeError("ollama offline")

        failing_scorer._score_via_embedding = fail_embed  # type: ignore[method-assign]

        def failing_put(*args, **kwargs):
            raise sqlite3.OperationalError("pending store write failed")

        _give_selective_views(mgr, failing_scorer, put=failing_put)
        # Healthy Tier-3 scorer: only Tier-2 hybrid's selective scorer falls back.
        mgr._relevance_scorer_instance = BM25Scorer()

        # 4 headings (>=3 triggers Tier 2 hybrid; <chunk_size skips Tier 1).
        body = "\n\n".join(
            f"## Heading {i}\nlead {i}\n" + (f"detail line {i}\n" * 20) for i in range(4)
        )
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(body)

        await mgr.call_tool("srv", "tool_hybrid_err", {"_context_query": "heading 2"})
        row = _latest(store, "compression_strategy", "scorer_fallback")
        assert row["compression_strategy"] == "extract_fields→truncate_fallback"
        assert row["scorer_fallback"] == 1


def _give_selective_views(mgr, scorer, *, put=None) -> None:
    """Every SELECTIVE/HYBRID view *mgr* builds scores with *scorer* (and, when
    given, writes through *put*), while the manager's own scorer slot keeps
    whatever the test put there."""
    real = mgr._selective_view

    def view_with(*args, **kwargs):
        owner, view = real(*args, **kwargs)
        view._scorer = scorer
        if put is not None:
            view._store.put = put
        return owner, view

    mgr._selective_view = view_with


# ── #761: lone surrogates in upstream content ────────────────────────────


@pytest.mark.asyncio
class TestUpstreamSurrogateScrub:
    """A lone surrogate in an upstream response is *undeliverable*: the MCP
    SDK's ``TextContent(...).model_dump_json()`` raises
    ``PydanticSerializationError`` on it, so the alternative to escaping is
    losing an otherwise-successful response entirely.

    It arrives without anything hostile on this machine: the SDK's own JSON
    parsing decodes a legal ``"\\ud800"`` escape in the upstream's wire JSON
    into a raw code unit before STM sees the text (#761).
    """

    SURROGATE = "\ud800"

    async def test_response_text_is_deliverable(self, make_mgr):
        from mcp.types import TextContent

        mgr, _, _ = make_mgr(compression=CompressionStrategy.NONE)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            f"before{self.SURROGATE}after"
        )
        result = await mgr.call_tool("srv", "tool", {})

        text = result if isinstance(result, str) else result.content[0].text
        assert "\\ud800" in text
        # The serialization that used to raise, run bare as the real assertion.
        TextContent(type="text", text=text).model_dump_json()

    async def test_clean_text_is_returned_unchanged(self, make_mgr):
        mgr, _, _ = make_mgr(compression=CompressionStrategy.NONE)
        payload = "ordinary 서버 🚀 text"
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(payload)
        result = await mgr.call_tool("srv", "tool", {})

        assert (result if isinstance(result, str) else result.content[0].text) == payload

    async def test_structured_content_and_meta_are_scrubbed(self, make_mgr):
        """Both envelope fields reach the client verbatim and are serialized by
        the same model, so escaping only ``content`` would move the raise."""
        mgr, _, _ = make_mgr(compression=CompressionStrategy.NONE)
        upstream = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="plain")],
            is_error=False,
            structured_content={f"k{self.SURROGATE}": f"v{self.SURROGATE}"},
            meta={"note": f"m{self.SURROGATE}"},
        )
        mgr._connections["srv"].session.call_tool.return_value = upstream
        result = await mgr.call_tool("srv", "tool", {})

        assert result.structured_content == {"k\\ud800": "v\\ud800"}
        assert result.meta == {"note": "m\\ud800"}
        result.model_dump_json()

    async def test_error_echo_path_is_scrubbed(self, make_mgr):
        """The ``isError`` branch re-reads ``result.content`` itself and echoes
        it back as an error result, so a scrub placed inside ``_shape_response``
        would miss it — which is why this one is placed before shaping."""
        mgr, _, _ = make_mgr(compression=CompressionStrategy.NONE)
        mgr._connections["srv"].session.call_tool.return_value = fake_tool_result(
            f"boom{self.SURROGATE}", is_error=True
        )
        result = await mgr.call_tool("srv", "tool", {})

        assert result.is_error is True
        assert result.content[0].text == "boom\\ud800"
        # An error result is serialized by the same model a success is.
        result.model_dump_json()

    async def test_the_json_escape_route_is_closed_at_ingest(self, make_mgr):
        """The other entry path: upstream sends the six-character escape
        ``\\ud800`` inside its JSON *text*, and ``_mm_json_loads`` decodes it
        into a raw code unit that every compression tier then re-dumps.

        Asserted on the parser directly, because that is the choke point the
        26 ``json.dumps`` sites in ``compression.py`` all sit behind — routing
        them individually would leave this decode still producing the code
        unit, and would make the budget probes measure a different string than
        the one delivered.
        """
        from memtomem_stm.proxy.compression import _mm_json_loads

        decoded = _mm_json_loads('{"k": "a\\ud800b"}')

        assert decoded == {"k": "a\\ud800b"}
        # Whatever a tier re-dumps from this is now encodable.
        import json as _json

        _json.dumps(decoded, ensure_ascii=False).encode("utf-8")

    async def test_a_clean_parse_returns_the_same_object(self, make_mgr):
        """The no-copy fast path ``_sanitize_nonfinite`` documents, extended to
        strings: scrubbing must not start allocating a copy of every upstream
        payload."""
        from memtomem_stm.proxy.compression import _sanitize_nonfinite

        tree = {"a": ["x", {"b": "서버 🚀"}], "n": 1}
        assert _sanitize_nonfinite(tree) is tree


# ── #1101: lone surrogates outside block text ────────────────────────────

_BAD = "bad\ud800"
_BAD_ESCAPED = "bad\\ud800"


def _wire_result(payload: dict):
    """A ``CallToolResult`` built the way the SDK builds one: validated from the
    decoded wire JSON, so every field the upstream sent is in ``model_fields_set``."""
    from mcp.types import CallToolResult

    return CallToolResult.model_validate(payload)


def _assert_delivered(result) -> str:
    """Serialize the way the client-facing layer does, and check the escape
    landed in the output rather than a U+FFFD replacement."""
    dumped = result.model_dump_json(by_alias=True, exclude_none=True)
    assert _BAD_ESCAPED.replace("\\", "\\\\") in dumped
    assert "�" not in dumped
    return dumped


# One representative per block variant and envelope field. Each of these raised
# ``PydanticSerializationError`` after the text-only scrub (#1101).
_EVERY_STRING_CASES = {
    "text _meta value": {"content": [{"type": "text", "text": "x", "_meta": {"k": _BAD}}]},
    "text annotations": {
        "content": [{"type": "text", "text": "x", "annotations": {"lastModified": _BAD}}]
    },
    "image mimeType": {"content": [{"type": "image", "data": "AA==", "mimeType": _BAD}]},
    "audio data": {"content": [{"type": "audio", "data": _BAD, "mimeType": "audio/wav"}]},
    "resource_link description": {
        "content": [{"type": "resource_link", "name": "n", "uri": "u", "description": _BAD}]
    },
    "resource_link icon src": {
        "content": [{"type": "resource_link", "name": "n", "uri": "u", "icons": [{"src": _BAD}]}]
    },
    "embedded text resource": {
        "content": [{"type": "resource", "resource": {"uri": "u", "text": _BAD}}]
    },
    "embedded blob resource": {
        "content": [{"type": "resource", "resource": {"uri": "u", "blob": _BAD}}]
    },
    "structuredContent string": {"content": [], "structuredContent": _BAD},
    "structuredContent list": {"content": [], "structuredContent": [_BAD]},
    "resultType": {"content": [], "resultType": _BAD},
}


class TestWholeResultSurrogateScrub:
    """#1101: the scrub covers every string the result serializes, not a list
    of fields. The earlier docstring's premise — non-text blocks carry base64
    or a URI and cannot hold a surrogate — was false for every string field
    of those blocks, and for the text block's own ``_meta``/``annotations``."""

    @pytest.mark.parametrize("payload", _EVERY_STRING_CASES.values(), ids=_EVERY_STRING_CASES)
    def test_every_string_field_is_escaped(self, payload):
        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        result = _wire_result(payload)
        _scrub_result_surrogates(result)

        _assert_delivered(result)

    def test_a_dict_key_is_escaped_not_replaced(self):
        """Pydantic does not raise on a surrogate in a key: it writes U+FFFD,
        silently corrupting the key. The escape keeps it recognisable."""
        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        result = _wire_result({"content": [{"type": "text", "text": "x", "_meta": {_BAD: "v"}}]})
        _scrub_result_surrogates(result)

        assert result.content[0].meta == {_BAD_ESCAPED: "v"}
        _assert_delivered(result)

    def test_blocks_keep_their_class_and_identity(self):
        """Rebuilding the model is the rejected design: an ``AudioContent``
        whose ``type`` was never set (in-process construction) re-validates as
        ``ImageContent``, the two having the same shape."""
        from mcp.types import AudioContent, CallToolResult

        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        block = AudioContent(data=_BAD, mimeType="audio/wav")
        assert "type" not in block.model_fields_set
        result = CallToolResult(content=[block])
        _scrub_result_surrogates(result)

        assert result.content[0] is block
        assert block.data == _BAD_ESCAPED

    def test_a_clean_result_is_not_written_to(self):
        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        result = _wire_result(
            {
                "content": [
                    {"type": "text", "text": "서버 🚀", "_meta": {"k": "v"}},
                    {"type": "image", "data": "AA==", "mimeType": "image/png"},
                ],
                "structuredContent": {"rows": [{"a": "b"}]},
                "_meta": {"m": "n"},
            }
        )
        content, blocks = result.content, list(result.content)
        structured, meta = result.structured_content, result.meta
        block_meta = result.content[0].meta
        fields_set = set(result.model_fields_set)

        _scrub_result_surrogates(result)

        assert result.content is content
        assert all(a is b for a, b in zip(result.content, blocks))
        assert result.structured_content is structured
        assert result.meta is meta
        assert result.content[0].meta is block_meta
        assert result.model_fields_set == fields_set

    def test_only_the_dirty_field_is_reassigned(self):
        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        result = _wire_result({"content": [{"type": "text", "text": "ok"}], "_meta": {"k": _BAD}})
        content = result.content
        fields_set = set(result.model_fields_set)

        _scrub_result_surrogates(result)

        assert result.content is content
        assert result.meta == {"k": _BAD_ESCAPED}
        assert result.model_fields_set == fields_set

    def test_a_magicmock_result_is_left_alone(self):
        """``MagicMock`` fabricates every attribute; the duck-typed fallback
        must neither raise on it nor write fabricated values back."""
        from unittest.mock import MagicMock

        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        result = MagicMock()
        result.content = []
        structured = result.structured_content
        _scrub_result_surrogates(result)

        assert result.structured_content is structured

    def test_a_duck_typed_result_with_model_blocks(self):
        """A fake result can still carry real blocks: those get the full walk,
        and a spec-backed mock block (``isinstance`` says model, its class has
        no ``model_fields``) must not raise."""
        from unittest.mock import MagicMock

        from mcp.types import ImageContent, TextContent

        from memtomem_stm.proxy.manager import _scrub_result_surrogates

        image = ImageContent(type="image", data="AA==", mimeType=_BAD)
        spec_block = MagicMock(spec=TextContent)
        spec_block.text = _BAD
        result = SimpleNamespace(
            content=[image, spec_block], is_error=False, structured_content=None, meta=None
        )
        _scrub_result_surrogates(result)

        assert image.mime_type == _BAD_ESCAPED
        image.model_dump_json()
        assert spec_block.text == _BAD_ESCAPED

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_envelope", [False, True], ids=["bare", "envelope"])
    async def test_success_path_through_the_pipeline(self, make_mgr, with_envelope):
        """Non-text blocks pass through shaping verbatim and the first text
        block keeps its ``_meta`` through ``model_copy``, so both reach the
        client on a SUCCESS, not only on ``isError``. Without a result-level
        envelope the manager returns a bare block list; with one, a
        ``CallToolResult``."""
        mgr, _, _ = make_mgr(compression=CompressionStrategy.NONE)
        payload: dict = {
            "content": [
                {"type": "text", "text": "plain", "_meta": {"k": _BAD}},
                {"type": "resource_link", "name": "n", "uri": "u", "description": _BAD},
                {"type": "image", "data": "AA==", "mimeType": _BAD},
            ]
        }
        if with_envelope:
            payload["_meta"] = {"note": "clean"}
        mgr._connections["srv"].session.call_tool.return_value = _wire_result(payload)

        returned = await mgr.call_tool("srv", "tool", {})

        blocks = returned.content if with_envelope else returned
        assert isinstance(blocks, list) and len(blocks) == 3
        dumped = [block.model_dump_json(by_alias=True) for block in blocks]
        assert all("�" not in d for d in dumped)
        assert sum(_BAD_ESCAPED.replace("\\", "\\\\") in d for d in dumped) == 3
        if with_envelope:
            _assert_delivered(returned)

    @pytest.mark.asyncio
    async def test_error_path_returns_a_serializable_upstream_object(self, make_mgr):
        """The ``isError`` branch returns the upstream ``CallToolResult``
        itself, so every field of it reaches the client — including the
        non-dict ``structuredContent`` and ``resultType`` the success path's
        reconstruction does not carry."""
        mgr, _, _ = make_mgr(compression=CompressionStrategy.NONE)
        upstream = _wire_result(
            {
                "content": [{"type": "resource", "resource": {"uri": _BAD, "text": "t"}}],
                "structuredContent": [_BAD],
                "resultType": _BAD,
                "isError": True,
            }
        )
        mgr._connections["srv"].session.call_tool.return_value = upstream

        returned = await mgr.call_tool("srv", "tool", {})

        assert returned is upstream
        dumped = _assert_delivered(returned)
        assert dumped.count(_BAD_ESCAPED.replace("\\", "\\\\")) == 3

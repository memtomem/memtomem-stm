"""Tests for the compression ratio guard (P0-2).

Covers:
- CallMetrics defaults for the new compression_strategy / ratio_violation fields
- MetricsStore schema migration for the two new columns (fresh + legacy DB)
- MetricsStore.record persistence of the new fields
- ProxyManager.call_tool integration: AUTO resolution is recorded, and the
  ratio guard flags calls where the compressor cut below the dynamic
  min_result_retention floor.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from memtomem_stm.proxy import cache as cache_module
from memtomem_stm.proxy.cache import ProxyCache
from memtomem_stm.proxy.config import (
    CleaningConfig,
    CompressionStrategy,
    LLMCompressorConfig,
    LLMProvider,
    ProgressiveConfig,
    ProxyConfig,
    SelectiveConfig,
    ToolOverrideConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import CallMetrics, TokenTracker
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.proxy.pending_store import SQLitePendingStore
from memtomem_stm.proxy.progressive import PROGRESSIVE_FOOTER_TOKEN, ProgressiveChunker


_CREATED_MANAGERS: list[ProxyManager] = []


@pytest.fixture(autouse=True)
async def _close_created_managers():
    """Close lazy SQLite stores opened by managers built in each test."""
    first = len(_CREATED_MANAGERS)
    try:
        yield
    finally:
        created = _CREATED_MANAGERS[first:]
        for manager in reversed(created):
            await manager.stop()
        del _CREATED_MANAGERS[first:]


# ── CallMetrics compression fields ───────────────────────────────────────


class TestCallMetricsCompressionFields:
    def test_defaults(self):
        m = CallMetrics(server="s", tool="t", original_chars=100, compressed_chars=50)
        assert m.compression_strategy is None
        assert m.ratio_violation is False

    def test_explicit_values(self):
        m = CallMetrics(
            server="s",
            tool="t",
            original_chars=100,
            compressed_chars=50,
            compression_strategy="truncate",
            ratio_violation=True,
        )
        assert m.compression_strategy == "truncate"
        assert m.ratio_violation is True


# ── MetricsStore migration ───────────────────────────────────────────────


class TestMetricsStoreCompressionMigration:
    def test_fresh_db_has_compression_columns(self, tmp_path):
        store = MetricsStore(tmp_path / "fresh.db")
        store.initialize()
        cols = {row[1] for row in store._db.execute("PRAGMA table_info(proxy_metrics)")}
        assert "compression_strategy" in cols
        assert "strategy_auto_selected" in cols
        assert "ratio_violation" in cols
        store.close()

    def test_legacy_db_gets_migrated(self, tmp_path):
        """Pre-existing DB without the new columns should be upgraded."""
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE proxy_metrics ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "server TEXT NOT NULL, tool TEXT NOT NULL, "
            "original_chars INTEGER NOT NULL, compressed_chars INTEGER NOT NULL, "
            "cleaned_chars INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)"
        )
        conn.commit()
        conn.close()

        store = MetricsStore(db_path)
        store.initialize()
        cols = {row[1] for row in store._db.execute("PRAGMA table_info(proxy_metrics)")}
        assert "compression_strategy" in cols
        assert "strategy_auto_selected" in cols
        assert "ratio_violation" in cols
        store.close()

    def test_migration_is_idempotent(self, tmp_path):
        """Running initialize twice must not fail or duplicate columns."""
        db_path = tmp_path / "idempotent.db"
        store = MetricsStore(db_path)
        store.initialize()
        store.close()

        # Second open on the already-migrated DB should be a no-op.
        store2 = MetricsStore(db_path)
        store2.initialize()
        cols = {row[1] for row in store2._db.execute("PRAGMA table_info(proxy_metrics)")}
        assert "compression_strategy" in cols
        assert "strategy_auto_selected" in cols
        assert "ratio_violation" in cols
        store2.close()

    def test_record_persists_compression_fields(self, tmp_path):
        store = MetricsStore(tmp_path / "record.db")
        store.initialize()
        store.record(
            CallMetrics(
                server="srv",
                tool="tool",
                original_chars=10000,
                compressed_chars=500,
                cleaned_chars=10000,
                compression_strategy="truncate",
                strategy_auto_selected=True,
                ratio_violation=True,
            )
        )
        row = store._db.execute(
            "SELECT compression_strategy, ratio_violation, strategy_auto_selected "
            "FROM proxy_metrics"
        ).fetchone()
        assert row == ("truncate", 1, 1)
        store.close()

    def test_record_success_defaults(self, tmp_path):
        """A call recorded without the new fields should default to NULL / 0."""
        store = MetricsStore(tmp_path / "defaults.db")
        store.initialize()
        store.record(
            CallMetrics(
                server="srv",
                tool="tool",
                original_chars=100,
                compressed_chars=100,
                cleaned_chars=100,
            )
        )
        row = store._db.execute(
            "SELECT compression_strategy, ratio_violation, strategy_auto_selected "
            "FROM proxy_metrics"
        ).fetchone()
        # The provenance flag is tri-state: an unrecorded strategy has no
        # provenance either, and NULL must not read as "not AUTO" (#933).
        assert row == (None, 0, None)
        store.close()


# ── ProxyManager ratio guard ─────────────────────────────────────────────


def _text_content(text: str):
    return SimpleNamespace(type="text", text=text)


def _make_result(text: str):
    return SimpleNamespace(content=[_text_content(text)], is_error=False)


def _make_manager_with_store(
    tmp_path: Path,
    *,
    min_retention: float = 0.65,
    compression: CompressionStrategy = CompressionStrategy.TRUNCATE,
    max_result_chars: int = 50000,
    progressive: ProgressiveConfig | None = None,
    selective: SelectiveConfig | None = None,
    max_result_tokens: int | None = None,
    token_estimation_mode: str | None = None,
) -> tuple[ProxyManager, MetricsStore]:
    """Build a ProxyManager wired to a real MetricsStore so tests can read
    persisted rows directly — closer to production than summary dicts."""
    store = MetricsStore(tmp_path / "metrics.db")
    store.initialize()
    extra: dict = {}
    if max_result_tokens is not None:
        extra["max_result_tokens"] = max_result_tokens
    if token_estimation_mode is not None:
        extra["token_estimation_mode"] = token_estimation_mode
    server_cfg = UpstreamServerConfig(
        prefix="test",
        compression=compression,
        max_result_chars=max_result_chars,
        max_retries=0,
        reconnect_delay_seconds=0.0,
        progressive=progressive,
        selective=selective,
        **extra,
    )
    proxy_cfg = ProxyConfig(
        config_path=tmp_path / "proxy.json",
        upstream_servers={"srv": server_cfg},
        min_result_retention=min_retention,
    )
    tracker = TokenTracker(metrics_store=store)
    mgr = ProxyManager(proxy_cfg, tracker)
    _CREATED_MANAGERS.append(mgr)
    session = AsyncMock()
    mgr._connections["srv"] = UpstreamConnection(
        name="srv",
        config=server_cfg,
        session=session,
        tools=[],
    )
    return mgr, store


def _latest_row(store: MetricsStore) -> dict:
    row = store._db.execute(
        "SELECT server, tool, cleaned_chars, compressed_chars, "
        "compression_strategy, ratio_violation, strategy_auto_selected "
        "FROM proxy_metrics ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {
        "server": row[0],
        "tool": row[1],
        "cleaned_chars": row[2],
        "compressed_chars": row[3],
        "compression_strategy": row[4],
        "ratio_violation": row[5],
        "strategy_auto_selected": row[6],
    }


@pytest.mark.asyncio
class TestProxyManagerRatioGuard:
    async def test_records_effective_strategy(self, tmp_path):
        """Calls that pass compression should record the concrete strategy."""
        mgr, store = _make_manager_with_store(tmp_path)
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")
        await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["compression_strategy"] == "truncate"
        assert row["ratio_violation"] == 0
        store.close()

    async def test_a_pinned_strategy_is_not_recorded_as_auto_selected(self, tmp_path):
        """The label alone cannot say who chose it (#933).

        `truncate` is written identically whether AUTO landed on it or the
        config named it, so the provenance flag is the only thing that keeps
        a pinned call out of AUTO's observed behavior.
        """
        mgr, store = _make_manager_with_store(tmp_path)
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")
        await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["compression_strategy"] == "truncate"
        assert row["strategy_auto_selected"] == 0
        store.close()

    async def test_auto_resolution_is_recorded_as_auto_selected(self, tmp_path):
        """A call the selector resolved records that it did (#933)."""
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.AUTO,
            max_result_chars=100,
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result("x" * 5000)
        await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        # Which strategy AUTO picked is `auto_select_strategy`'s business; what
        # this pins is that the row says AUTO picked it, and that the recorded
        # label is a concrete strategy rather than "auto".
        assert row["compression_strategy"] != "auto"
        assert row["strategy_auto_selected"] == 1
        store.close()

    async def test_a_budget_short_circuit_under_auto_is_not_a_resolution(self, tmp_path):
        """The token gate can settle the strategy before the selector runs.

        With a unicode token budget the response fits, the branch sets NONE
        and the AUTO check below never fires. The config said `auto`, so a
        flag meaning "AUTO was configured" would read True here; it means
        "the selector ran", which it did not (#933).
        """
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.AUTO,
            max_result_chars=10,
            max_result_tokens=100000,
            token_estimation_mode="unicode",
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result("short body")
        await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["compression_strategy"] == "none"
        assert row["strategy_auto_selected"] == 0
        store.close()

        # Positive control: the same call without the gate reaches the
        # selector, which also answers "none" — so the label proves nothing
        # and only the flag separates the two paths.
        mgr2, store2 = _make_manager_with_store(
            tmp_path / "control",
            compression=CompressionStrategy.AUTO,
            max_result_chars=10,
        )
        mgr2._connections["srv"].session.call_tool.return_value = _make_result("short body")
        await mgr2.call_tool("srv", "tool", {})
        control = _latest_row(store2)
        assert control["compression_strategy"] == "none"
        assert control["strategy_auto_selected"] == 1
        store2.close()

    async def test_a_degraded_auto_call_still_records_the_resolution(self, tmp_path):
        """The ladder rewrites the label; it does not undo the resolution.

        AUTO resolved this call, then the ratio guard degraded it and the
        label became `X→…_fallback`. The provenance flag tracks the selector,
        not the final label, so the call stays in AUTO's population (#933).
        """
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.AUTO,
            max_result_chars=500,
        )
        text = "No heading content. " * 150
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        mgr._apply_compression = AsyncMock(return_value=("x" * 50, None))
        await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["ratio_violation"] == 1
        assert "_fallback" in row["compression_strategy"]
        assert row["strategy_auto_selected"] == 1
        store.close()

    async def test_pinning_what_auto_chose_leaves_the_degradation_unchanged(self, tmp_path):
        """H3's advice rests on this: a pin skips detection, not the ladder (#937).

        The tuner now recommends pinning a base strategy even for a tool whose
        calls always degrade, on the argument that the pin skips the detection
        step and not the ladder — the ratio guard still runs underneath and
        still degrades, so the pinned tool's compression outcome is what it is
        today. That argument is what makes the advice safe, so it is measured
        here rather than asserted: one response goes through AUTO, the same
        response goes through a manager pinned to whatever AUTO resolved, and
        the recorded compression outcome must match.

        The scope of "unchanged" is the compression outcome. The provenance
        flag is the field that necessarily differs — the pinned call did not
        run the selector, which is the whole point — and it is asserted
        differing so the equality above cannot quietly cover it. (Pinning also
        changes the compression cache fingerprint, which reads
        ``tc.compression.value``, so it can cost a one-time miss — which
        re-invokes the upstream, and a volatile upstream may then answer
        differently. What the pin does not change is the path taken for a given
        response, which is what this test measures.)

        No compressor is stubbed here: a stubbed ``_apply_compression``
        returning constant bytes would compare the ladder against itself and
        prove nothing about the strategy. The input is chosen so the guard
        trips with room to spare rather than at a boundary. Note the budget is
        not what decides that: the retention floor widens a small
        ``max_result_chars`` up to the floor itself, so a plain body truncates
        to almost exactly the floor and trips it by a character. Sectioned
        markdown does not — the compressor AUTO picks for it lands at 0.291 of
        ~22200 cleaned chars against a 0.65 floor, less than half. The
        violation is asserted rather than only compared between the arms, since
        two runs that both skipped the ladder would agree just as well.
        """
        text = "".join(f"\n## Section {i}\n\n{'Detail text paragraph. ' * 120}" for i in range(8))
        (tmp_path / "auto").mkdir()
        (tmp_path / "pinned").mkdir()

        auto_mgr, auto_store = _make_manager_with_store(
            tmp_path / "auto",
            compression=CompressionStrategy.AUTO,
            max_result_chars=500,
        )
        auto_mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        auto_result = await auto_mgr.call_tool("srv", "tool", {})
        auto_row = _latest_row(auto_store)
        auto_store.close()

        # What the tuner would recommend: the label's pre-arrow base.
        resolved = auto_row["compression_strategy"].split("→")[0]
        assert resolved in {s.value for s in CompressionStrategy}
        assert auto_row["ratio_violation"] == 1, "the AUTO call must have tripped the guard"
        assert "→" in auto_row["compression_strategy"], "the AUTO call must have degraded"

        pinned_mgr, pinned_store = _make_manager_with_store(
            tmp_path / "pinned",
            compression=CompressionStrategy(resolved),
            max_result_chars=500,
        )
        pinned_mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        pinned_result = await pinned_mgr.call_tool("srv", "tool", {})
        pinned_row = _latest_row(pinned_store)
        pinned_store.close()

        assert pinned_row["compression_strategy"] == auto_row["compression_strategy"]
        assert pinned_row["ratio_violation"] == auto_row["ratio_violation"]
        assert pinned_row["compressed_chars"] == auto_row["compressed_chars"]
        assert pinned_row["cleaned_chars"] == auto_row["cleaned_chars"]
        # The delivered text too, once the progressive store key — freshly
        # generated per call, and per call under AUTO as well — is normalised.
        key = re.compile(r'key="[0-9a-f]+"')
        # One key per arm: a normalisation that matched nothing, or that
        # swallowed part of the body, would make the comparison weaker than it
        # reads.
        assert len(key.findall(auto_result)) == 1
        assert len(key.findall(pinned_result)) == 1
        assert key.sub('key="<k>"', pinned_result) == key.sub('key="<k>"', auto_result)
        # The only compression field that differs, and the reason the two rows
        # are distinguishable as AUTO and pinned at all. The full records also
        # differ in the per-call bookkeeping ``_latest_row`` does not project —
        # ``trace_id`` and ``created_at`` — which no two calls share anyway.
        assert auto_row["strategy_auto_selected"] == 1
        assert pinned_row["strategy_auto_selected"] == 0

    async def test_progressive_strategy_call_completes_and_records_metric(self, tmp_path):
        """End-to-end PROGRESSIVE-strategy call returns a first chunk and
        records ``"progressive"`` in the metrics row.

        Pre-fix the PROGRESSIVE branch never assigned ``metrics_strategy``,
        so every call configured with this strategy died with
        UnboundLocalError at the metrics record — no end-to-end test drove
        the branch until now.
        """
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        large_text = "content paragraph. " * 200  # > chunk_size → chunked
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)

        result = await mgr.call_tool("srv", "tool", {})

        assert "stm_proxy_read_more" in result
        row = _latest_row(store)
        assert row["compression_strategy"] == "progressive"
        assert row["ratio_violation"] == 0
        # The PROGRESSIVE branch returns before the AUTO check, so no
        # resolution happened and the row must not claim one (#933).
        assert row["strategy_auto_selected"] == 0
        store.close()

    async def test_primary_progressive_store_failure_falls_back_to_passthrough(self, tmp_path):
        """When the *primary* PROGRESSIVE strategy fails to build/store its
        first chunk (e.g. a SQLite pending/reads-store I/O error inside
        ``_apply_progressive``), the call must degrade to a zero-loss
        passthrough of the full cleaned upstream content — not let the
        exception escape ``_call_tool_inner`` and discard an otherwise
        successful upstream response.

        Pre-fix only the ratio-guard *fallback* progressive call (Tier 1) was
        wrapped in try/except; the primary PROGRESSIVE branch was unguarded,
        so a store error there was recorded as INTERNAL_ERROR and the upstream
        response was thrown away. This regresses that asymmetry.
        """
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        large_text = "content paragraph. " * 200  # > chunk_size → would be chunked
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        # Force the primary progressive build/store to fail.
        mgr._apply_progressive = lambda *a, **kw: (_ for _ in ()).throw(
            RuntimeError("pending store full")
        )

        # Must NOT raise — the successful upstream response is preserved.
        result = await mgr.call_tool("srv", "tool", {})

        # Zero-loss passthrough: full content returned, and crucially NO
        # progressive footer (nothing was stored, so there is no key to read).
        assert "content paragraph." in result
        assert len(result) > 3000
        assert "stm_proxy_read_more" not in result

        row = _latest_row(store)
        assert row["compression_strategy"] == "progressive→passthrough_on_error"
        assert row["ratio_violation"] == 0
        # passthrough keeps the full cleaned content (compressed == cleaned)
        assert row["compressed_chars"] == row["cleaned_chars"]
        store.close()

    async def test_progressive_passthrough_on_error_is_not_cached(self, tmp_path):
        """A passthrough triggered by a *transient* progressive store failure
        must NOT be cached. Caching it would pin the degraded (non-chunked)
        full response for the cache TTL and suppress progressive delivery on
        identical calls even after the store recovers — so the next identical
        call must miss the cache, re-run the pipeline, and re-attempt
        progressive delivery.
        """
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=500),
        )
        mgr._cache = cache
        large_text = "content paragraph. " * 200  # > chunk_size → would be chunked
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(large_text)

        # Call 1: the primary progressive store fails → passthrough degradation.
        mgr._apply_progressive = lambda *a, **kw: (_ for _ in ()).throw(
            RuntimeError("pending store full")
        )
        first = await mgr.call_tool("srv", "tool", {})
        assert "stm_proxy_read_more" not in first  # passthrough, no footer
        # The degraded passthrough must not have entered the cache.
        assert cache.stats()["total_entries"] == 0  # nothing stored under ANY key

        # Call 2: store recovered (real method restored). It must be a cache
        # MISS that re-runs upstream + progressive — not a replay of the
        # cached passthrough.
        del mgr._apply_progressive  # restore the real bound method
        second = await mgr.call_tool("srv", "tool", {})
        assert session.call_tool.call_count == 2  # cache miss → upstream re-called
        assert "stm_proxy_read_more" in second  # progressive delivery re-attempted
        cache.close()
        store.close()

    async def test_single_chunk_progressive_passthrough_is_still_cached(self, tmp_path):
        """The cache skip must apply ONLY to the error-degraded passthrough. A
        normal single-chunk passthrough (content fits one chunk) is a complete,
        key-free response and stays cacheable, so an identical second call is a
        cache hit that does not re-call upstream.
        """
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=5000),
        )
        mgr._cache = cache
        small_text = "fits in one chunk. " * 10  # < chunk_size → single-chunk passthrough
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(small_text)

        first = await mgr.call_tool("srv", "tool", {})
        assert "stm_proxy_read_more" not in first  # single chunk, no footer
        await mgr.call_tool("srv", "tool", {})  # identical call → should hit cache
        assert session.call_tool.call_count == 1  # cache hit → upstream NOT re-called
        cache.close()
        store.close()

    async def test_response_quoting_progressive_footer_is_cached(self, tmp_path):
        """A footer token alone does not mark a response as carrying a key
        (#1046). Keys this manager minted are flagged where they are minted, and
        upstream text counts only with its ``stm_proxy_read_more(key=...)`` call.
        An upstream body that merely quotes the token is neither, so an identical
        second call is a cache hit."""
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(tmp_path, max_result_chars=50000)
        mgr._cache = cache
        quoting = (
            "doc quoting" + PROGRESSIVE_FOOTER_TOKEN + "0-1/2]\n" + "a normal response line\n" * 20
        )
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(quoting)

        first = await mgr.call_tool("srv", "tool", {})
        assert PROGRESSIVE_FOOTER_TOKEN in first  # the quotation reaches the agent intact
        second = await mgr.call_tool("srv", "tool", {})
        assert session.call_tool.call_count == 1  # cache hit → upstream NOT re-called
        assert second == first
        cache.close()
        store.close()

    @pytest.mark.parametrize("path", ["progressive_strategy", "ratio_guard_fallback"])
    async def test_own_progressive_key_stays_uncached_without_text_match(
        self, tmp_path, monkeypatch, path
    ):
        """Keys this manager mints are gated by ``progressive_key_issued``, not by
        the footer text, so rewording the footer cannot let them into the cache
        (#1046). Disabling the text marker leaves the flag as the only guard, at
        each of the two ``_apply_progressive`` call sites."""
        monkeypatch.setattr(cache_module, "_READ_MORE_KEY_MARKER", "\x00never-matches\x00")
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        if path == "progressive_strategy":
            mgr, store = _make_manager_with_store(
                tmp_path,
                compression=CompressionStrategy.PROGRESSIVE,
                progressive=ProgressiveConfig(chunk_size=500),
            )
        else:
            mgr, store = _make_manager_with_store(
                tmp_path, min_retention=0.65, max_result_chars=500
            )
            mgr._apply_compression = AsyncMock(return_value=("x" * 100, None))
        mgr._cache = cache
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result("content paragraph. " * 800)

        first = await mgr.call_tool("srv", "tool", {})
        assert "stm_proxy_read_more" in first
        assert not cache_module.response_carries_transient_key(first)  # text check is off
        assert cache.stats()["total_entries"] == 0
        cache.close()
        store.close()

    async def test_upstream_progressive_continuation_is_not_cached(self, tmp_path):
        """An upstream that is itself an STM proxy returns a first chunk naming a
        key in ITS progressive store. This manager minted nothing, but caching the
        chunk would replay that key after the upstream expires it, so the text
        check still refuses a footer that carries a read_more key call (#1046)."""
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(tmp_path, max_result_chars=50000)
        mgr._cache = cache
        upstream_chunk = ProgressiveChunker(chunk_size=500).first_chunk(
            "paragraph sentence here. " * 200, "0123456789abcdef", ttl_seconds=1800
        )
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(upstream_chunk)

        first = await mgr.call_tool("srv", "tool", {})
        assert 'stm_proxy_read_more(key="0123456789abcdef"' in first  # passed through
        assert cache.stats()["total_entries"] == 0
        await mgr.call_tool("srv", "tool", {})
        assert session.call_tool.call_count == 2  # cache miss → upstream re-called
        cache.close()
        store.close()

    async def test_progressive_fallback_first_chunk_is_not_cached(self, tmp_path):
        """The ratio guard's Tier-1 progressive fallback mints a key too, so its
        first chunk must stay out of the cache exactly like the PROGRESSIVE
        strategy's."""
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.65, max_result_chars=500)
        mgr._cache = cache
        large_text = "content paragraph. " * 800
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(large_text)
        mgr._apply_compression = AsyncMock(return_value=("x" * 100, None))

        first = await mgr.call_tool("srv", "tool", {})
        assert "→progressive_fallback" in _latest_row(store)["compression_strategy"]
        assert "stm_proxy_read_more" in first
        assert cache.stats()["total_entries"] == 0  # nothing stored under ANY key
        await mgr.call_tool("srv", "tool", {})
        assert session.call_tool.call_count == 2  # cache miss → upstream re-called
        cache.close()
        store.close()

    async def test_selective_store_failure_falls_back_to_truncate(self, tmp_path):
        """A SELECTIVE/HYBRID pending-store write failure — a raw ``sqlite3``
        error out of ``SQLitePendingStore.put`` (the store has no error
        handling) — must degrade to a boundary-aware truncation, not escape
        ``_call_tool_inner`` and discard the successful upstream response as
        INTERNAL_ERROR (mirrors the PROGRESSIVE passthrough guard).
        """
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.SELECTIVE,
            max_result_chars=600,
        )
        large_text = "# Doc\n\n" + "\n\n".join(
            f"## Section {i}\n" + ("word " * 40) for i in range(12)
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        # The pending-store write raises a raw sqlite error (lock past busy
        # timeout / disk-full / corrupt DB) from inside the real SELECTIVE path.
        mgr._apply_compression = AsyncMock(
            side_effect=sqlite3.OperationalError("database is locked")
        )

        result = await mgr.call_tool("srv", "tool", {})  # must NOT raise

        # Degraded to plain truncation — no chunk-TOC selection key.
        assert '"selection_key"' not in result
        row = _latest_row(store)
        assert row["compression_strategy"] == "selective→truncate_on_store_error"
        store.close()

    async def test_selective_store_error_is_not_cached(self, tmp_path):
        """The truncate degradation from a *transient* store failure must NOT
        be cached: caching the lossy truncation would pin it for the TTL and
        suppress the chunk-TOC protocol on identical calls after the store
        recovers. The next identical call must miss, re-run upstream, and
        re-attempt the real SELECTIVE TOC.
        """
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.SELECTIVE,
            max_result_chars=600,
        )
        mgr._cache = cache
        large_text = "# Doc\n\n" + "\n\n".join(
            f"## Section {i}\n" + ("word " * 40) for i in range(12)
        )
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(large_text)

        # Call 1: the pending-store write fails → truncate degradation.
        mgr._apply_compression = AsyncMock(
            side_effect=sqlite3.OperationalError("database is locked")
        )
        first = await mgr.call_tool("srv", "tool", {})
        assert '"selection_key"' not in first  # truncated, no TOC key
        assert cache.stats()["total_entries"] == 0  # degradation not cached under ANY key

        # Call 2: store recovered (real method restored). Cache MISS that
        # re-runs upstream + the real SELECTIVE TOC — not a cached truncation.
        del mgr._apply_compression  # restore the real bound method
        second = await mgr.call_tool("srv", "tool", {})
        assert session.call_tool.call_count == 2  # miss → upstream re-called
        assert '"selection_key"' in second  # real SELECTIVE TOC re-attempted
        cache.close()
        store.close()

    async def test_selective_sqlite_store_real_put_failure_degrades(self, tmp_path, monkeypatch):
        """End-to-end with the REAL sqlite pending backend: a raw sqlite3
        error out of ``SQLitePendingStore.put`` degrades to truncation.

        Unlike the mocked tests above, this drives the real
        ``_create_selective`` → ``SelectiveCompressor.compress`` →
        ``SQLitePendingStore.put`` path, proving the store fault actually
        surfaces as the ``sqlite3.Error`` the guard catches (the store has no
        error handling of its own).
        """
        sel = SelectiveConfig(
            pending_store="sqlite",
            pending_store_path=tmp_path / "pending.db",
        )
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.SELECTIVE,
            max_result_chars=600,
            selective=sel,
        )
        large_text = "# Doc\n\n" + "\n\n".join(
            f"## Section {i}\n" + ("word " * 40) for i in range(12)
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)

        def _boom(self, key, selection):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(SQLitePendingStore, "put", _boom)

        result = await mgr.call_tool("srv", "tool", {})  # must NOT raise

        assert '"selection_key"' not in result  # degraded to plain truncation
        row = _latest_row(store)
        assert row["compression_strategy"] == "selective→truncate_on_store_error"
        store.close()

    async def test_non_selective_sqlite_error_is_not_converted(self, tmp_path):
        """The store-fault degrade is scoped to SELECTIVE/HYBRID. A
        ``sqlite3.Error`` escaping any other strategy's compression must NOT be
        relabeled as a store degradation — it propagates to the INTERNAL_ERROR
        path unchanged (``call_tool`` records then re-raises). Guards against
        the over-broad ``except`` codex flagged.
        """
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.TRUNCATE,
            max_result_chars=600,
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result("x" * 5000)
        mgr._apply_compression = AsyncMock(
            side_effect=sqlite3.OperationalError("database is locked")
        )

        with pytest.raises(sqlite3.OperationalError):
            await mgr.call_tool("srv", "tool", {})
        # Not degraded: no truncate_on_store_error row was recorded as success.
        row = _latest_row(store)
        assert row["compression_strategy"] != "selective→truncate_on_store_error"
        store.close()

    async def test_auto_is_resolved_before_metrics(self, tmp_path):
        """AUTO should be resolved to a concrete strategy before recording.

        A tiny response fits the budget, so auto_select_strategy returns
        NONE — that is what the metrics row should reflect, not 'auto'.
        """
        mgr, store = _make_manager_with_store(tmp_path, compression=CompressionStrategy.AUTO)
        mgr._connections["srv"].session.call_tool.return_value = _make_result("small response")
        await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["compression_strategy"] == "none"
        assert row["ratio_violation"] == 0
        store.close()

    async def test_violation_triggers_progressive_fallback(self, tmp_path):
        """When the compressor overshoots, the ratio guard falls back to
        progressive delivery (zero-loss, Tier 1).  The strategy should
        record ``"{original}→progressive_fallback"``."""
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.65, max_result_chars=500)
        # ~15KB upstream → cleaned length >= 10000 → dynamic = 0.65
        large_text = "content paragraph. " * 800  # ~15200 chars
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        # Return something far below the retention floor
        mgr._apply_compression = AsyncMock(return_value=("x" * 100, None))

        result = await mgr.call_tool("srv", "tool", {})

        row = _latest_row(store)
        assert row["cleaned_chars"] > 10000
        assert row["ratio_violation"] == 1
        assert "→progressive_fallback" in row["compression_strategy"]
        # Progressive first chunk includes footer with read_more instruction
        assert "stm_proxy_read_more" in result
        assert "has_more=True" in result
        store.close()

    async def test_progressive_fallback_includes_ttl(self, tmp_path):
        """Progressive fallback footer must expose TTL so the agent knows
        how long the stored content remains available."""
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.65, max_result_chars=500)
        large_text = "content paragraph. " * 800
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        mgr._apply_compression = AsyncMock(return_value=("x" * 100, None))

        result = await mgr.call_tool("srv", "tool", {})

        # Default ProgressiveConfig.ttl_seconds = 1800
        assert "ttl=1800s" in result
        store.close()

    async def test_progressive_fallback_failure_falls_to_truncate(self, tmp_path):
        """When progressive fallback fails (Tier 1), the ratio guard must
        fall through to TruncateCompressor (Tier 2, guaranteed floor)."""
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.65, max_result_chars=500)
        large_text = "content paragraph. " * 800
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        mgr._apply_compression = AsyncMock(return_value=("x" * 100, None))
        # Force progressive to fail — truncate must catch it
        mgr._apply_progressive = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("store full"))

        await mgr.call_tool("srv", "tool", {})

        row = _latest_row(store)
        assert row["ratio_violation"] == 1
        assert "→truncate_fallback" in row["compression_strategy"]
        assert row["compressed_chars"] > 5000  # truncate keeps ~65% budget
        store.close()

    async def test_truncate_fallback_preserves_heading_boundaries(self, tmp_path):
        """Tier 2 truncate fallback should cut at heading boundaries
        rather than mid-sentence when the input is markdown."""
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.65, max_result_chars=500)
        sections = []
        for i in range(20):
            sections.append(f"\n## Section {i}\n\n{'Detail text paragraph. ' * 30}")
        markdown_text = "".join(sections)  # ~14K chars, 20 headings
        mgr._connections["srv"].session.call_tool.return_value = _make_result(markdown_text)
        mgr._apply_compression = AsyncMock(return_value=("x" * 50, None))
        # Force progressive to fail so truncate tier runs
        mgr._apply_progressive = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))

        result = await mgr.call_tool("srv", "tool", {})

        assert "## Section" in result
        row = _latest_row(store)
        assert "→truncate_fallback" in row["compression_strategy"]
        assert row["ratio_violation"] == 1
        store.close()

    async def test_no_violation_when_compressor_respects_budget(self, tmp_path):
        """Compressor staying within the dynamic floor should not trip
        the guard."""
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.65, max_result_chars=50000)
        large_text = "content paragraph. " * 800  # ~15200 chars
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        # Simulate a compressor that keeps ~80% of the content — above the
        # 0.65 floor, so no violation should fire.
        kept = int(len(large_text) * 0.8)
        mgr._apply_compression = AsyncMock(return_value=(large_text[:kept], None))

        await mgr.call_tool("srv", "tool", {})

        row = _latest_row(store)
        assert row["ratio_violation"] == 0
        store.close()

    async def test_min_retention_zero_disables_guard(self, tmp_path):
        """min_result_retention=0 means the operator opted out of the floor;
        the guard must not flag anything, even for extreme compression."""
        mgr, store = _make_manager_with_store(tmp_path, min_retention=0.0, max_result_chars=500)
        large_text = "content paragraph. " * 800
        mgr._connections["srv"].session.call_tool.return_value = _make_result(large_text)
        mgr._apply_compression = AsyncMock(return_value=("x" * 10, None))

        await mgr.call_tool("srv", "tool", {})

        row = _latest_row(store)
        assert row["ratio_violation"] == 0
        store.close()


# ── MetricsStore.get_tool_profiles ──────────────────────────────────────


class TestGetToolProfiles:
    def test_empty_store(self, tmp_path):
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        assert store.get_tool_profiles() == []
        store.close()

    def test_basic_aggregation(self, tmp_path):
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        for i in range(10):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="t1",
                    original_chars=5000 + i * 100,
                    compressed_chars=3000,
                    cleaned_chars=5000 + i * 100,
                    compression_strategy="hybrid",
                    compression_accounting="initial_response_v1",
                    strategy_auto_selected=True,
                    ratio_violation=(i < 2),
                )
            )
        profiles = store.get_tool_profiles(since_seconds=3600.0)
        assert len(profiles) == 1
        p = profiles[0]
        assert p["server"] == "srv"
        assert p["tool"] == "t1"
        assert p["call_count"] == 10
        assert p["violation_count"] == 2
        assert p["auto_dominant_strategy"] == "hybrid"
        assert p["auto_dominant_strategy_count"] == 10
        assert p["auto_strategy_count"] == 10
        assert p["avg_ratio"] is not None
        assert 0 < p["avg_ratio"] < 1
        assert p["ratio_count"] == 10
        assert p["p95_original_chars"] >= 5800
        store.close()

    def test_ratio_count_counts_only_the_rows_avg_ratio_reads(self, tmp_path):
        """`avg_ratio`'s population is narrower than `call_count` (#934).

        The average is taken over classified rows with `cleaned_chars > 0 AND
        is_error = 0`; error rows and rows that recorded no cleaned length
        contribute nothing to it, so the tuner cannot label an average over
        one response from a count of twenty-five.
        """
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        store.record(
            CallMetrics(
                server="srv",
                tool="mixed",
                original_chars=2000,
                compressed_chars=1990,
                cleaned_chars=2000,
                compression_strategy="truncate",
                compression_accounting="initial_response_v1",
            )
        )
        for _ in range(3):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="mixed",
                    original_chars=2000,
                    compressed_chars=2000,
                    cleaned_chars=2000,
                    compression_strategy=None,
                    compression_accounting="initial_response_v1",
                    is_error=True,
                )
            )
        for _ in range(2):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="mixed",
                    original_chars=2000,
                    compressed_chars=2000,
                    cleaned_chars=0,
                    compression_strategy="truncate",
                    compression_accounting="initial_response_v1",
                )
            )
        for _ in range(3):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="errors_only",
                    original_chars=1000,
                    compressed_chars=1000,
                    cleaned_chars=1000,
                    compression_strategy=None,
                    compression_accounting="initial_response_v1",
                    is_error=True,
                )
            )
        by_tool = {p["tool"]: p for p in store.get_tool_profiles(since_seconds=3600.0)}

        mixed = by_tool["mixed"]
        assert mixed["call_count"] == 6
        assert mixed["ratio_count"] == 1
        assert mixed["avg_ratio"] == 0.995

        errors_only = by_tool["errors_only"]
        assert errors_only["call_count"] == 3
        assert errors_only["ratio_count"] == 0
        assert errors_only["avg_ratio"] is None
        store.close()

    def test_strategy_counts_exclude_calls_with_no_recorded_strategy(self, tmp_path):
        """The dominant count and its denominator share one population (#928).

        Both count only AUTO-resolved rows carrying a strategy, so their ratio
        is a share; `call_count` also includes the NULL-strategy rows error
        paths write.
        """
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        seeds = [("hybrid", 6), ("truncate", 4), (None, 2)]
        for strategy, count in seeds:
            for _ in range(count):
                store.record(
                    CallMetrics(
                        server="srv",
                        tool="mixed",
                        original_chars=1000,
                        compressed_chars=500,
                        cleaned_chars=1000,
                        compression_strategy=strategy,
                        strategy_auto_selected=strategy is not None,
                    )
                )
        for _ in range(3):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="errors_only",
                    original_chars=1000,
                    compressed_chars=1000,
                    cleaned_chars=1000,
                    compression_strategy=None,
                )
            )
        by_tool = {p["tool"]: p for p in store.get_tool_profiles(since_seconds=3600.0)}

        mixed = by_tool["mixed"]
        assert mixed["call_count"] == 12
        assert mixed["auto_strategy_count"] == 10
        assert mixed["auto_dominant_strategy"] == "hybrid"
        assert mixed["auto_dominant_strategy_count"] == 6

        errors_only = by_tool["errors_only"]
        assert errors_only["call_count"] == 3
        assert errors_only["auto_strategy_count"] == 0
        assert errors_only["auto_dominant_strategy"] is None
        assert errors_only["auto_dominant_strategy_count"] == 0
        store.close()

    def test_an_auto_call_that_resolved_none_stays_in_the_denominator(self, tmp_path):
        """Resolving to `none` is a resolution, unlike recording no strategy.

        AUTO answering "this already fits" records the label `"none"` with
        provenance, so the call belongs in the population AUTO's consistency
        is measured over — a NULL strategy, which records no resolution at
        all, does not. The tuner declines to recommend `none` as a pin
        separately; that is a different gate from this count.
        """
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        for strategy, count in (("hybrid", 7), ("none", 3)):
            for _ in range(count):
                store.record(
                    CallMetrics(
                        server="srv",
                        tool="t1",
                        original_chars=1000,
                        compressed_chars=500,
                        cleaned_chars=1000,
                        compression_strategy=strategy,
                        strategy_auto_selected=True,
                    )
                )
        p = store.get_tool_profiles(since_seconds=3600.0)[0]
        assert p["auto_strategy_count"] == 10
        assert p["auto_dominant_strategy"] == "hybrid"
        assert p["auto_dominant_strategy_count"] == 7
        store.close()

    def test_auto_counts_exclude_pinned_and_unprovenanced_calls(self, tmp_path):
        """Only calls AUTO resolved can speak for what AUTO does (#933).

        The issue's input: nine calls made while the tool was pinned to
        `hybrid`, then one AUTO call resolving `truncate`. Counting the nine
        reports `hybrid` at 90% and pins a strategy AUTO has never chosen.
        A row written before the provenance column existed is unknown, not
        "not AUTO", and is excluded the same way.
        """
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        for _ in range(9):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="switched",
                    original_chars=1000,
                    compressed_chars=500,
                    cleaned_chars=1000,
                    compression_strategy="hybrid",
                    strategy_auto_selected=False,
                )
            )
        store.record(
            CallMetrics(
                server="srv",
                tool="switched",
                original_chars=1000,
                compressed_chars=500,
                cleaned_chars=1000,
                compression_strategy="truncate",
                strategy_auto_selected=True,
            )
        )
        for _ in range(5):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="legacy",
                    original_chars=1000,
                    compressed_chars=500,
                    cleaned_chars=1000,
                    compression_strategy="hybrid",
                )
            )
        by_tool = {p["tool"]: p for p in store.get_tool_profiles(since_seconds=3600.0)}

        switched = by_tool["switched"]
        assert switched["call_count"] == 10
        assert switched["auto_strategy_count"] == 1
        assert switched["auto_dominant_strategy"] == "truncate"
        assert switched["auto_dominant_strategy_count"] == 1

        legacy = by_tool["legacy"]
        assert legacy["call_count"] == 5
        assert legacy["auto_strategy_count"] == 0
        assert legacy["auto_dominant_strategy"] is None
        assert legacy["auto_dominant_strategy_count"] == 0
        store.close()

    def test_a_degraded_call_counts_for_the_strategy_it_started_on(self, tmp_path):
        """The label a call ended with is not the strategy AUTO chose (#937).

        The ratio-guard ladder rewrites `compression_strategy` on degradation,
        so grouping by the raw label splits one selection across several keys:
        ten `hybrid` resolutions, four of which degraded, read as 6/10 and the
        tuner stays silent for a tool AUTO decided identically every time. The
        aggregate groups by the pre-arrow base, which is what AUTO picked.

        `mixed_suffixes` carries a row from each of the six write sites in
        `ProxyManager`, not only `progressive_fallback`. One of them, the LLM
        site, builds its suffix from a reason code and so has more spellings
        than are seeded here — which is the point: the fold is pinned as a rule
        over the shape, so a suffix nobody listed folds the same way.
        """
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        seeds = {
            "degrading": (("hybrid", 6), ("hybrid→progressive_fallback", 4)),
            "mixed_suffixes": (
                ("llm_summary", 2),
                ("llm_summary→timeout_fallback", 2),
                ("llm_summary→progressive_fallback", 2),
                ("llm_summary→hybrid_fallback", 1),
                ("llm_summary→truncate_fallback", 1),
                ("llm_summary→passthrough_on_error", 1),
                ("llm_summary→truncate_on_store_error", 1),
            ),
            # Negative control: folding must not merge two different bases.
            "genuinely_mixed": (("hybrid", 6), ("truncate", 4)),
        }
        for tool, groups in seeds.items():
            for strategy, count in groups:
                for _ in range(count):
                    store.record(
                        CallMetrics(
                            server="srv",
                            tool=tool,
                            original_chars=1000,
                            compressed_chars=500,
                            cleaned_chars=1000,
                            compression_strategy=strategy,
                            strategy_auto_selected=True,
                        )
                    )
        by_tool = {p["tool"]: p for p in store.get_tool_profiles(since_seconds=3600.0)}

        degrading = by_tool["degrading"]
        assert degrading["auto_dominant_strategy"] == "hybrid"
        assert degrading["auto_dominant_strategy_count"] == 10
        assert degrading["auto_strategy_count"] == 10

        suffixes = by_tool["mixed_suffixes"]
        assert suffixes["auto_dominant_strategy"] == "llm_summary"
        assert suffixes["auto_dominant_strategy_count"] == 10
        assert suffixes["auto_strategy_count"] == 10

        mixed = by_tool["genuinely_mixed"]
        assert mixed["auto_dominant_strategy"] == "hybrid"
        assert mixed["auto_dominant_strategy_count"] == 6
        assert mixed["auto_strategy_count"] == 10
        store.close()

    def test_every_profile_field_comes_from_one_snapshot(self, tmp_path):
        """A concurrent writer cannot make one profile's fields disagree.

        The instance lock does not span processes, so a second proxy writing
        between two statements could leave ``call_count`` counted before the
        write and the strategy counts after it (#1348).  The whole profile now
        comes from one statement.  The injected write stands in for that other
        process: it lands right after that statement started.
        """
        import sqlite3 as _sq
        import time as _t

        db_path = tmp_path / "metrics.db"
        store = MetricsStore(db_path)
        store.initialize()
        for _ in range(3):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="t1",
                    original_chars=1000,
                    compressed_chars=500,
                    cleaned_chars=1000,
                    compression_strategy="hybrid",
                    strategy_auto_selected=True,
                )
            )

        real_conn = store._db
        state = {"injected": False}

        class _InjectingConnection:
            """Delegates to the real connection, writing once from another one."""

            def __getattr__(self, name):
                return getattr(real_conn, name)

            def execute(self, sql, *args, **kwargs):
                cursor = real_conn.execute(sql, *args, **kwargs)
                if not state["injected"] and "GROUP BY server, tool" in sql:
                    state["injected"] = True
                    other = _sq.connect(str(db_path))
                    other.executemany(
                        "INSERT INTO proxy_metrics "
                        "(server, tool, original_chars, compressed_chars, cleaned_chars, "
                        " compression_strategy, strategy_auto_selected, source, "
                        " created_at, is_error, ratio_violation) "
                        "VALUES ('srv', 't1', 1000, 500, 1000, 'hybrid', 1, 'mcp', ?, 0, 0)",
                        [(_t.time(),) for _ in range(3)],
                    )
                    other.commit()
                    other.close()
                return cursor

        store._db = _InjectingConnection()  # type: ignore[assignment]
        try:
            p = store.get_tool_profiles(since_seconds=3600.0)[0]
        finally:
            store._db = real_conn

        assert state["injected"], "the probe never ran; the query shape changed"
        assert p["call_count"] == 3
        assert p["auto_dominant_strategy_count"] == 3
        assert p["auto_strategy_count"] == 3
        # Positive control: the write really landed, so the agreement above is
        # one snapshot, not a write that never happened.
        after = store.get_tool_profiles(since_seconds=3600.0)[0]
        assert (after["call_count"], after["auto_strategy_count"]) == (6, 6)
        store.close()

    def test_groups_by_server_tool(self, tmp_path):
        store = MetricsStore(tmp_path / "metrics.db")
        store.initialize()
        for tool in ("t1", "t2"):
            store.record(
                CallMetrics(
                    server="srv",
                    tool=tool,
                    original_chars=1000,
                    compressed_chars=500,
                    cleaned_chars=1000,
                    compression_strategy="truncate",
                )
            )
        profiles = store.get_tool_profiles(since_seconds=3600.0)
        tools = {p["tool"] for p in profiles}
        assert tools == {"t1", "t2"}
        store.close()

    def test_respects_time_window(self, tmp_path):
        """Rows outside the time window should be excluded."""
        import sqlite3 as _sq
        import time as _t

        db_path = tmp_path / "metrics.db"
        store = MetricsStore(db_path)
        store.initialize()
        store.record(
            CallMetrics(
                server="srv",
                tool="t1",
                original_chars=1000,
                compressed_chars=500,
                cleaned_chars=1000,
                compression_strategy="truncate",
            )
        )
        # Push the row 2 hours into the past
        conn = _sq.connect(str(db_path))
        conn.execute(
            "UPDATE proxy_metrics SET created_at = ?",
            (_t.time() - 7200,),
        )
        conn.commit()
        conn.close()
        # 1-hour window should miss the row
        assert store.get_tool_profiles(since_seconds=3600.0) == []
        store.close()


@pytest.mark.parametrize(
    ("compression", "expected_strategy"),
    [
        (CompressionStrategy.AUTO, "truncate"),
        (CompressionStrategy.TRUNCATE, "truncate"),
        (CompressionStrategy.SKELETON, "skeleton"),
        (CompressionStrategy.SCHEMA_PRUNING, "schema_pruning"),
        (CompressionStrategy.LLM_SUMMARY, "llm_summary→no_config_fallback"),
    ],
)
@pytest.mark.parametrize(
    "text",
    ["word " * 6000, "This sentence has useful context. " * 1000, "x" * 30001],
    ids=["word-boundary", "sentence-boundary", "fractional-floor"],
)
async def test_truncation_boundary_does_not_trigger_progressive(
    tmp_path, compression, expected_strategy, text
):
    """Real boundary cuts must honor retention without changing the read protocol (#1038)."""
    mgr, store = _make_manager_with_store(tmp_path, compression=compression, max_result_chars=1000)
    mgr._config.upstream_servers["srv"].cleaning = CleaningConfig(enabled=False)
    mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
    try:
        result = await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["compression_strategy"] == expected_strategy
        assert row["ratio_violation"] == 0
        assert row["compressed_chars"] >= math.ceil(len(text) * 0.65)
        assert row["compressed_chars"] < len(text)
        assert isinstance(result, str)
        assert "stm_proxy_read_more" not in result
    finally:
        store.close()


async def test_progressive_paths_measure_the_same_initial_response(tmp_path):
    import json

    text = json.dumps([{"id": i, "body": "alpha beta gamma " * 20} for i in range(60)])
    lengths = []
    for strategy in (CompressionStrategy.PROGRESSIVE, CompressionStrategy.AUTO):
        directory = tmp_path / strategy.value
        directory.mkdir()
        mgr, store = _make_manager_with_store(
            directory, compression=strategy, max_result_chars=1000
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        try:
            result = await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
            assert "stm_proxy_read_more" in result
            assert row["compressed_chars"] == len(result) < len(text)
            basis = store._db.execute("SELECT compression_accounting FROM proxy_metrics").fetchone()
            assert basis == ("initial_response_v1",)
            lengths.append(row["compressed_chars"])
        finally:
            store.close()
    assert lengths[0] == lengths[1]


# ── #1039: progressive delivery accounting ───────────────────────────────

_FOOTER_RANGE = re.compile(r"\[progressive: chars=(\d+)-(\d+)/(\d+)")


def _served_range(response: str) -> tuple[int, int, int]:
    """The ``start-end/total`` the response's own (final) footer declares."""
    start, end, total = _FOOTER_RANGE.findall(response)[-1]
    return int(start), int(end), int(total)


def _progressive_key(response: str) -> str:
    return re.findall(r'stm_proxy_read_more\(key="([^"]+)"', response)[-1]


def _attach_reads_tracker(mgr: ProxyManager, tmp_path: Path):
    from memtomem_stm.proxy.progressive_reads import ProgressiveReadsTracker

    tracker = ProgressiveReadsTracker(tmp_path / "reads.db", retention_days=0)
    mgr._progressive_reads_tracker = tracker
    return tracker


@pytest.mark.asyncio
class TestProgressiveDeliveryAccounting:
    """One accounting basis for both progressive paths, and payload volumes
    that neither parse the rendered text nor skip repeated reads (#1039)."""

    @pytest.mark.parametrize(
        "strategy", [CompressionStrategy.PROGRESSIVE, CompressionStrategy.AUTO]
    )
    async def test_payload_counts_survive_the_footer_token_inside_content(self, tmp_path, strategy):
        from memtomem_stm.proxy.progressive import PROGRESSIVE_FOOTER_TOKEN

        # The token sits inside the first chunk's content and again later, so
        # splitting the rendered text on it undercounts both reads.
        body = "prose line with words\n" * 30
        text = body + PROGRESSIVE_FOOTER_TOKEN + "0-1/2]\n" + body * 3 + PROGRESSIVE_FOOTER_TOKEN
        text += body * 2
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=strategy,
            max_result_chars=len(text) // 4,
            progressive=ProgressiveConfig(chunk_size=1200),
        )
        mgr._config.upstream_servers["srv"].cleaning = CleaningConfig(enabled=False)
        tracker = _attach_reads_tracker(mgr, tmp_path)
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        try:
            first = await mgr.call_tool("srv", "tool", {})
            assert "progressive" in _latest_row(store)["compression_strategy"]
            start, end, total = _served_range(first)
            assert (start, total) == (0, len(text))
            assert first.index(PROGRESSIVE_FOOTER_TOKEN) < end, "token not inside the chunk"
            key = _progressive_key(first)

            delivered_follow_up = 0
            offset = end
            while offset < total:
                chunk = mgr.read_more(key, offset)
                s, e, _ = _served_range(chunk)
                assert s == offset
                delivered_follow_up += e - s
                offset = e
            assert delivered_follow_up == total - end

            stats = tracker.get_stats("tool")
            assert stats["initial_payload_chars"] == end
            assert stats["follow_up_payload_chars"] == delivered_follow_up
            assert stats["unclassified_reads"] == 0
        finally:
            tracker.close()

    async def test_repeated_overlapping_and_offset_zero_reads_count_again(self, tmp_path):
        text = "alpha beta gamma delta\n" * 400
        mgr, store = _make_manager_with_store(
            tmp_path,
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=1000),
        )
        mgr._config.upstream_servers["srv"].cleaning = CleaningConfig(enabled=False)
        tracker = _attach_reads_tracker(mgr, tmp_path)
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        try:
            first = await mgr.call_tool("srv", "tool", {})
            key = _progressive_key(first)
            _, initial_end, total = _served_range(first)
            expected_follow_up = 0
            for offset in (initial_end, initial_end, initial_end // 2, 0):
                s, e, _ = _served_range(mgr.read_more(key, offset))
                expected_follow_up += e - s
            # EOF and an unknown key deliver nothing and record nothing.
            assert "no more content" in mgr.read_more(key, total)
            assert "not found" in mgr.read_more("missing-key", 0)

            stats = tracker.get_stats("tool")
            assert stats["initial_payload_chars"] == initial_end
            assert stats["follow_up_payload_chars"] == expected_follow_up
            assert stats["total_reads"] == 5
            assert stats["unclassified_reads"] == 0
        finally:
            tracker.close()

    @pytest.mark.parametrize("failure", ["disabled", "write_fails"])
    async def test_missing_read_telemetry_leaves_the_response_intact(self, tmp_path, failure):
        text = "alpha beta gamma delta\n" * 400
        responses = []
        for arm in ("baseline", failure):
            directory = tmp_path / arm
            directory.mkdir()
            mgr, store = _make_manager_with_store(
                directory,
                compression=CompressionStrategy.PROGRESSIVE,
                progressive=ProgressiveConfig(chunk_size=1000),
            )
            mgr._config.upstream_servers["srv"].cleaning = CleaningConfig(enabled=False)
            tracker = None
            if arm != "disabled":
                tracker = _attach_reads_tracker(mgr, directory)
            if arm == "write_fails":
                assert tracker is not None

                def _boom(*_args, **_kwargs):
                    raise sqlite3.OperationalError("disk I/O error")

                tracker.store.record = _boom  # type: ignore[method-assign]
            mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
            try:
                first = await mgr.call_tool("srv", "tool", {})
                key = _progressive_key(first)
                second = mgr.read_more(key, _served_range(first)[1])
                # Keys are random per call; compare everything else.
                responses.append(
                    (first.replace(key, "KEY"), second.replace(key, "KEY"), _latest_row(store))
                )
                if arm == "write_fails":
                    assert tracker is not None
                    tracker.store.record = type(tracker.store).record.__get__(tracker.store)
                    assert tracker.get_stats()["total_reads"] == 0
            finally:
                if tracker is not None:
                    tracker.close()
        assert responses[0] == responses[1]

    @pytest.mark.parametrize(
        ("text", "chunked"),
        [
            (json.dumps([{"id": i, "b": "alpha beta " * 10} for i in range(20)]), False),
            (json.dumps([{"id": i, "b": "alpha beta gamma " * 20} for i in range(60)]), True),
        ],
        ids=["fits-one-chunk", "chunked"],
    )
    async def test_explicit_progressive_ratio_and_budget_advice(self, tmp_path, text, chunked):
        """The measured transition the changelog states.

        Main recorded ``len(cleaned)`` for explicit progressive, a 1.00 ratio
        that satisfied H2 and advised shrinking a ``max_result_chars`` this
        path never reads. A chunked response now records its first delivery;
        a response that fits one chunk still records 1.00.
        """
        from memtomem_stm.proxy.tuner import CompressionTuner

        mgr, store = _make_manager_with_store(
            tmp_path, compression=CompressionStrategy.PROGRESSIVE, max_result_chars=50000
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        responses = [await mgr.call_tool("srv", "tool", {"i": i}) for i in range(6)]
        assert all(("stm_proxy_read_more" in r) is chunked for r in responses)
        tuner = CompressionTuner(store, config=mgr._config)
        (profile,) = tuner.get_profiles()
        assert profile.ratio_count == 6
        assert profile.avg_ratio is not None
        budget_advice = [
            a for rec in tuner.analyze() for a in rec.actions if a.field == "max_result_chars"
        ]
        rows = store._db.execute("SELECT cleaned_chars, compressed_chars FROM proxy_metrics")
        if chunked:
            # The example the changelog quotes.
            assert set(rows.fetchall()) == {(21650, 4142)}
            assert profile.avg_ratio < 0.95
            assert budget_advice == []
        else:
            assert profile.avg_ratio == 1.0
            # The 1.00 ratio still reads as "the budget always fits", but the
            # advice is gone: #1042 suppresses budget actions for a strategy
            # that never consults ``max_result_chars``. The accounting gap
            # #1039 pinned here is closed at the recommendation, not the ratio.
            assert budget_advice == []

    async def test_cache_hit_adds_no_persisted_call_row(self, tmp_path):
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(tmp_path)
        mgr._cache = cache
        mgr._connections["srv"].session.call_tool.return_value = _make_result("ok " * 50)
        try:
            await mgr.call_tool("srv", "tool", {})
            rows = store._db.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()[0]
            await mgr.call_tool("srv", "tool", {})
            assert mgr._connections["srv"].session.call_tool.await_count == 1
            assert store._db.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()[0] == rows
        finally:
            cache.close()


def _big_json() -> str:
    return json.dumps([{"id": i, "body": "alpha beta gamma " * 20} for i in range(60)])


async def _scenario_truncate(mgr):
    mgr._connections["srv"].session.call_tool.return_value = _make_result("word " * 20000)
    await mgr.call_tool("srv", "tool", {})


async def _scenario_passthrough(mgr):
    mgr._connections["srv"].session.call_tool.return_value = _make_result("ok")
    await mgr.call_tool("srv", "tool", {})


async def _scenario_explicit_progressive(mgr):
    mgr._config.upstream_servers["srv"].compression = CompressionStrategy.PROGRESSIVE
    mgr._connections["srv"].config.compression = CompressionStrategy.PROGRESSIVE
    mgr._connections["srv"].session.call_tool.return_value = _make_result(_big_json())
    await mgr.call_tool("srv", "tool", {})


async def _scenario_progressive_fallback(mgr):
    mgr._config.upstream_servers["srv"].compression = CompressionStrategy.AUTO
    mgr._connections["srv"].config.compression = CompressionStrategy.AUTO
    mgr._config.upstream_servers["srv"].max_result_chars = 1000
    mgr._connections["srv"].config.max_result_chars = 1000
    mgr._connections["srv"].session.call_tool.return_value = _make_result(_big_json())
    await mgr.call_tool("srv", "tool", {})


async def _scenario_empty(mgr):
    mgr._connections["srv"].session.call_tool.return_value = SimpleNamespace(
        content=[], is_error=False
    )
    await mgr.call_tool("srv", "tool", {})


async def _scenario_non_text(mgr):
    img = SimpleNamespace(type="image", data="x", mimeType="image/png")
    mgr._connections["srv"].session.call_tool.return_value = SimpleNamespace(
        content=[img], is_error=False
    )
    await mgr.call_tool("srv", "tool", {})


async def _scenario_upstream_is_error(mgr):
    mgr._connections["srv"].session.call_tool.return_value = SimpleNamespace(
        content=[_text_content("upstream says no " * 20)], is_error=True
    )
    await mgr.call_tool("srv", "tool", {})


async def _scenario_lock_timeout(mgr):
    from memtomem_stm.proxy._locks import LockTimeoutError

    async def _stuck(*_args, **_kwargs):
        raise LockTimeoutError("stuck", 0.01)

    mgr._compress_and_surface = _stuck
    mgr._connections["srv"].session.call_tool.return_value = _make_result("word " * 2000)
    with pytest.raises(LockTimeoutError):
        await mgr.call_tool("srv", "tool", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "sized_success", "label"),
    [
        (_scenario_truncate, True, "truncate"),
        (_scenario_passthrough, True, None),
        (_scenario_explicit_progressive, True, "progressive"),
        (_scenario_progressive_fallback, True, "progressive_fallback"),
        (_scenario_empty, False, None),
        (_scenario_non_text, None, None),
        (_scenario_upstream_is_error, False, None),
        (_scenario_lock_timeout, False, None),
    ],
    ids=lambda v: getattr(v, "__name__", str(v)).removeprefix("_scenario_"),
)
async def test_current_writers_never_read_as_legacy_accounting(
    tmp_path, scenario, sized_success, label
):
    """Rows written by current code must not trigger the legacy warning (#1039).

    Covers only the scenarios listed: a writer branch no scenario executes is
    not protected here. ``sized_success`` says whether the scenario must write a
    stamped successful row (``None``: not asserted either way).
    """
    from memtomem_stm.proxy.metrics_store import read_compression_summary

    mgr, store = _make_manager_with_store(tmp_path)
    await scenario(mgr)
    rows = store._db.execute(
        "SELECT is_error, original_chars, compressed_chars, compression_accounting, "
        "compression_strategy FROM proxy_metrics"
    ).fetchall()
    assert rows, "the scenario wrote no metrics row"
    if label is not None:
        # The scenario reached the path it is named for.
        assert any(r[4] is not None and r[4].endswith(label) for r in rows), rows
    for is_error, original, compressed, accounting, _ in rows:
        if not is_error and (original or compressed):
            assert accounting == "initial_response_v1", rows
    stamped = [r for r in rows if r[3] == "initial_response_v1"]
    if sized_success is True:
        assert stamped, rows
    elif sized_success is False:
        assert not stamped, rows
    summary = read_compression_summary(tmp_path / "metrics.db")
    assert summary["unclassified_mcp_calls"] == 0
    assert "unclassified" not in summary["measurement"]


@pytest.mark.parametrize(
    "global_floor,server_floor,tool_floor,preserve_all",
    [
        (0.0, None, 1.0, True),
        (0.0, 1.0, None, True),
        (0.0, 0.5, 1.0, True),
        (0.0, 1.0, 0.0, False),
        (0.65, 1.0, 0.0, False),
        (0.0, None, None, False),
    ],
)
async def test_explicit_retention_overrides_disabled_global(
    tmp_path, global_floor, server_floor, tool_floor, preserve_all
):
    mgr, store = _make_manager_with_store(
        tmp_path, min_retention=global_floor, max_result_chars=100
    )
    srv = mgr._config.upstream_servers["srv"]
    srv.retention_floor = server_floor
    srv.tool_overrides = {"tool": ToolOverrideConfig(retention_floor=tool_floor)}
    srv.cleaning = CleaningConfig(enabled=False)
    text = "word " * 1000
    mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
    try:
        result = await mgr.call_tool("srv", "tool", {})
        row = _latest_row(store)
        assert row["ratio_violation"] == 0
        if preserve_all:
            assert result == text
            assert row["compressed_chars"] == len(text)
        else:
            assert row["compressed_chars"] <= 100
    finally:
        store.close()


# ── Empty LLM summary through the whole pipeline (#67 follow-up) ──────


@pytest.mark.asyncio
class TestEmptyLLMSummaryThroughPipeline:
    """What an empty completion costs depends on the retention floor, so the
    compressor-level defect and the delivered response are two questions.

    Measured on both sides of the fix, same 5,599-char response:

    | floor | max_chars | before                         | after                          |
    |-------|-----------|--------------------------------|--------------------------------|
    | 0.65  | 200       | progressive_fallback, 4139     | progressive_fallback, 4139     |
    | 0.65  | 5000      | progressive_fallback, 4139     | llm_empty_fallback,   4993     |
    | 0.0   | 200       | `llm_summary`,           0     | llm_empty_fallback,    191     |

    The guard fires when the compressed result is below the floor, so whether
    anything changes depends on the BUDGET, not merely on having a floor: a
    small `max_result_chars` leaves the fallback below the floor and the ladder
    still replaces it, while a large one lets the fallback clear the floor and
    the row keeps the real cause. The disabled-floor row
    (`min_result_retention: 0` with no per-tool floor, supported since #1041) is
    where the response was actually destroyed with no `→*_fallback` suffix to
    find it by.
    """

    def _mgr(self, tmp_path: Path, *, min_retention: float, max_result_chars: int = 200):
        mgr, store = _make_manager_with_store(
            tmp_path,
            min_retention=min_retention,
            compression=CompressionStrategy.LLM_SUMMARY,
            max_result_chars=max_result_chars,
        )
        mgr._connections["srv"].config.llm = LLMCompressorConfig(
            provider=LLMProvider.OLLAMA, base_url="http://localhost:11434"
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(
            "Long content. " * 400
        )
        return mgr, store

    async def test_disabled_floor_no_longer_delivers_an_empty_response(self, tmp_path):
        """The case the fix exists for: nothing downstream was left to catch it."""
        from memtomem_stm.proxy.compression import LLMCompressor

        mgr, store = self._mgr(tmp_path, min_retention=0.0)
        try:
            with patch.object(LLMCompressor, "_call_api", new=AsyncMock(return_value="")):
                await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
            assert row["compressed_chars"] > 0, "an empty summary must not be delivered as-is"
            assert row["compression_strategy"] == "llm_summary→llm_empty_fallback"
        finally:
            store.close()

    async def test_default_floor_with_a_large_budget_reports_the_real_cause(self, tmp_path):
        """Counterexample to "a floor means no change": at `max_result_chars`
        5000 the 4,993-character fallback clears the 0.65 floor, so the guard
        does not fire and the row keeps `llm_empty` — 854 more characters
        preserved than the ladder's progressive replacement, and the cause
        named. Nothing about the guard's ordering changed; the budget did."""
        from memtomem_stm.proxy.compression import LLMCompressor

        mgr, store = self._mgr(tmp_path, min_retention=0.65, max_result_chars=5000)
        try:
            with patch.object(LLMCompressor, "_call_api", new=AsyncMock(return_value="")):
                await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
            assert row["compression_strategy"] == "llm_summary→llm_empty_fallback"
            assert row["ratio_violation"] == 0
            assert row["compressed_chars"] > 4000
        finally:
            store.close()

    async def test_default_floor_with_a_small_budget_is_unchanged(self, tmp_path):
        """With the floor on AND a budget small enough that the truncated
        fallback stays under it, the ratio ladder still replaces the result, so
        this path is untouched by the fix. Pinned so the changelog's "no change"
        claim keeps naming the configuration it is actually true for."""
        from memtomem_stm.proxy.compression import LLMCompressor

        mgr, store = self._mgr(tmp_path, min_retention=0.65)
        try:
            with patch.object(LLMCompressor, "_call_api", new=AsyncMock(return_value="")):
                await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
            assert row["ratio_violation"] == 1
            assert row["compression_strategy"] == "llm_summary→progressive_fallback"
            assert row["compressed_chars"] > 1000
        finally:
            store.close()


# ── Complete JSON below the floor (#1868) ────────────────────────────────

_KO = "캐시 적중률과 지연 시간을 비교하고 기록을 남겼다. "

# ``json.dumps`` escapes non-ASCII by default, so one Korean character takes six
# in the source and one in a strategy's re-written output.
_FOUR_OBJECTS = {f"part{i}": {"body": _KO * 20} for i in range(4)}
_COMPLETE_CASES = {
    # name: (upstream text, budget, strategy AUTO picks)
    "escaped": (json.dumps(_FOUR_OBJECTS), 3700, "extract_fields"),
    "indented": (
        json.dumps(
            {f"k{i}": {"rows": [[j, j + 1] for j in range(18)]} for i in range(6)}, indent=8
        ),
        3700,
        "extract_fields",
    ),
    # TruncateCompressor's own path for an object of objects.
    "truncate_two_objects": (json.dumps({c: {"body": _KO * 60} for c in "ab"}), 3700, "truncate"),
    # No longer than one progressive chunk, so the ladder goes to truncate. The
    # string beside the objects keeps truncate off its object-of-objects path,
    # which can return this much text complete.
    "under_one_chunk": (
        json.dumps({**{f"part{i}": {"body": _KO * 6} for i in range(3)}, "note": _KO * 5}),
        1500,
        "extract_fields",
    ),
}
# ``extract_fields`` also writes a JSON string again; AUTO never sends it one.
_COMPLETE_STRING = json.dumps(_KO * 60)


def _with_member(member: str) -> str:
    """``_FOUR_OBJECTS`` as JSON text with ``member`` spliced in as written.

    Built by hand: ``json.dumps`` would normalize the very spelling under test.
    """
    return "{" + member + ", " + json.dumps(_FOUR_OBJECTS)[1:]


@pytest.mark.asyncio
class TestCompleteJsonBelowTheFloor:
    """The guard measures length, but a JSON strategy can shorten a response
    without leaving anything out. Such output is delivered as it is (#1868)."""

    @pytest.mark.parametrize("case", list(_COMPLETE_CASES))
    async def test_a_complete_result_is_delivered(self, tmp_path, case):
        text, budget, strategy = _COMPLETE_CASES[case]
        mgr, store = _make_manager_with_store(
            tmp_path, compression=CompressionStrategy.AUTO, max_result_chars=budget
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        try:
            result = await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
        finally:
            store.close()

        assert json.loads(result) == json.loads(text)
        assert row["cleaned_chars"] == len(text)
        assert row["compressed_chars"] == len(result) < 0.65 * len(text)
        assert row["compression_strategy"] == strategy
        assert row["ratio_violation"] == 0
        assert "stm_proxy_read_more" not in result

    async def test_a_complete_json_string_is_delivered(self, tmp_path):
        mgr, store = _make_manager_with_store(
            tmp_path, compression=CompressionStrategy.EXTRACT_FIELDS, max_result_chars=3700
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(_COMPLETE_STRING)
        try:
            result = await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
        finally:
            store.close()

        assert json.loads(result) == json.loads(_COMPLETE_STRING)
        assert len(result) < 0.65 * len(_COMPLETE_STRING)
        assert row["compression_strategy"] == "extract_fields"
        assert row["ratio_violation"] == 0

    @pytest.mark.parametrize(
        "member",
        [
            # Equal to the rewritten value once both are Python floats / dicts.
            '"n": 9007199254740993.0',
            '"n": 1e-400',
            '"n": {"a": "x", "a": "y"}',
            # Equal to the rewritten ``null`` once the compressors' own parser
            # has replaced non-finite numbers.
            '"n": 1e400',
            '"n": NaN',
        ],
        ids=["precision", "underflow", "duplicate_key", "overflow", "nan"],
    )
    async def test_a_changed_value_still_goes_to_the_ladder(self, tmp_path, member):
        text = _with_member(member)
        mgr, store = _make_manager_with_store(
            tmp_path, compression=CompressionStrategy.AUTO, max_result_chars=3700
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        try:
            result = await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
        finally:
            store.close()

        assert row["compression_strategy"] == "extract_fields→progressive_fallback"
        assert row["ratio_violation"] == 1
        assert result.startswith("{" + member)  # the source text, as written
        assert "stm_proxy_read_more" in result
        assert row["compressed_chars"] == len(result)

    @pytest.mark.parametrize("lost", ["nothing", "member", "string", "array_item", "array_order"])
    async def test_valid_json_that_lost_something_goes_to_the_ladder(self, tmp_path, lost):
        source = {**_FOUR_OBJECTS, "steps": ["build", "test", "ship"]}
        output = json.loads(json.dumps(source))
        if lost == "member":
            del output["part3"]
        elif lost == "string":
            output["part3"]["body"] = output["part3"]["body"][:-1]
        elif lost == "array_item":
            output["steps"].pop()
        elif lost == "array_order":
            output["steps"].reverse()
        mgr, store = _make_manager_with_store(tmp_path, max_result_chars=3700)
        text = json.dumps(source)
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        compact = json.dumps(output, ensure_ascii=False)
        mgr._apply_compression = AsyncMock(return_value=(compact, None))
        try:
            result = await mgr.call_tool("srv", "tool", {})
            row = _latest_row(store)
        finally:
            store.close()

        if lost == "nothing":  # the control: the same stand-in output, complete
            assert result == compact
            assert row["ratio_violation"] == 0
            assert row["compression_strategy"] == "truncate"
        else:
            assert result.startswith(text[:3000])  # the source, not the output that lost it
            assert "stm_proxy_read_more" in result
            assert row["ratio_violation"] == 1
            assert row["compression_strategy"] == "truncate→progressive_fallback"
        assert row["compressed_chars"] == len(result)

    async def test_a_complete_result_is_served_from_the_cache(self, tmp_path):
        text, budget, _ = _COMPLETE_CASES["escaped"]
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr, store = _make_manager_with_store(
            tmp_path, compression=CompressionStrategy.AUTO, max_result_chars=budget
        )
        mgr._cache = cache
        session = mgr._connections["srv"].session
        session.call_tool.return_value = _make_result(text)
        try:
            first = await mgr.call_tool("srv", "tool", {})
            second = await mgr.call_tool("srv", "tool", {})
        finally:
            cache.close()
            store.close()

        assert session.call_tool.call_count == 1
        assert second == first
        assert json.loads(second) == json.loads(text)
        assert len(first) < 0.65 * len(text)  # the compact result, not the source


class TestSameJson:
    @pytest.mark.parametrize(
        ("source", "output", "same"),
        [
            ('{"a": "\\uac00", "b": [1, 2.5]}', '{"a":"가","b":[1,2.5]}', True),
            ('{"a": 1, "b": 2}', '{"b": 2, "a": 1}', True),
            (" [1, 2]\n", "[1,2]", True),
            ('"\\uac00"', '"가"', True),
            ('"\\uac00\\uac01"', '"가"', False),
            ('{"a": true}', '{"a": 1}', False),
            ('{"a": "1"}', '{"a": 1}', False),
            ('{"a": 1}', '{"a": ["number", "1"]}', False),
            ('{"a": 1.00}', '{"a": 1.0}', False),
            ('{"a": 1, "a": 1}', '{"a": 1}', False),
            ('{"a": 1}', '{"a": 1, "a": 1}', False),
            ('{"a": NaN}', '{"a": NaN}', False),
            ("[1, 2]", "[1, 2", False),
            ("1", "1", False),
            # Whitespace to Python but not to JSON, so something was dropped.
            ('\x1e{"a": "x"}\n', '{"a": "x"}', False),
            ('\u00a0["x"]', '["x"]', False),
            ("", "", False),
        ],
    )
    def test_verdict(self, source, output, same):
        from memtomem_stm.proxy.compression import same_json

        assert same_json(source, output) is same

    def test_input_too_deep_to_decode_is_not_the_same(self, monkeypatch):
        """The depth that raises differs between interpreters, so it is injected."""
        from memtomem_stm.proxy import compression

        assert compression.same_json("[1]", "[1]") is True

        def too_deep(*_args, **_kwargs):
            raise RecursionError

        monkeypatch.setattr(compression.json, "loads", too_deep)
        assert compression.same_json("[1]", "[1]") is False

    def test_a_cut_numeric_array_is_refused_without_decoding_it_all(self, monkeypatch):
        """Each number costs a tuple, which for a 40 MB array came to over a
        gigabyte. The source is refused at the first number the output lacks."""
        from memtomem_stm.proxy import compression

        decoded = []
        real_loads = json.loads

        def counting(text, *, parse_int, **kwargs):
            def count(literal):
                decoded.append(literal)
                return parse_int(literal)

            return real_loads(text, parse_int=count, **kwargs)

        monkeypatch.setattr(compression.json, "loads", counting)
        assert compression.same_json(json.dumps(list(range(10_000))), "[0, 1, 2]") is False
        assert len(decoded) == 3 + 4


class TestTruncateKeepsTheKeysOfAJsonObject:
    """``truncate`` on a JSON object with long strings, through ``call_tool`` (#1846, #1879)."""

    async def _call(self, tmp_path, text, *, strategy=CompressionStrategy.AUTO, budget=3700):
        mgr, store = _make_manager_with_store(
            tmp_path, compression=strategy, max_result_chars=budget
        )
        mgr._connections["srv"].session.call_tool.return_value = _make_result(text)
        try:
            return await mgr.call_tool("srv", "tool", {}), _latest_row(store)
        finally:
            store.close()

    @pytest.mark.parametrize("indent", [None, 2])
    @pytest.mark.parametrize("strategy", [CompressionStrategy.AUTO, CompressionStrategy.TRUNCATE])
    async def test_the_result_after_a_long_log_reaches_the_client(self, tmp_path, strategy, indent):
        data = {"stdout": "building target\n" * 600, "exit_code": 1, "error": "test_x failed"}
        result, row = await self._call(tmp_path, json.dumps(data, indent=indent), strategy=strategy)

        assert row["compression_strategy"] == "truncate"
        kept = json.loads(result)
        assert (kept["exit_code"], kept["error"]) == (1, "test_x failed")
        assert len(kept["stdout"]) > 1000

    @pytest.mark.parametrize(("lines", "budget"), [(195, 1000), (255, 2672)])
    async def test_a_cut_before_an_escape_is_not_over_compression(self, tmp_path, lines, budget):
        """The cut has to stop one character short of the floor. The guard replaced
        the result with cut text, or past 4,000 characters with a longer first
        chunk."""
        text = json.dumps({"stdout": "line for build\n" * lines, "exit_code": 1})
        result, row = await self._call(tmp_path, text, budget=budget)

        assert row["compression_strategy"] == "truncate"
        assert row["ratio_violation"] == 0
        assert json.loads(result)["exit_code"] == 1
        assert len(result) == max(budget, math.ceil(0.65 * len(text)))

    @pytest.mark.parametrize("strategy", [CompressionStrategy.AUTO, CompressionStrategy.TRUNCATE])
    async def test_nested_values_reach_the_client_whole(self, tmp_path, strategy):
        """An issue-shaped object: the keys after the body used to be lost (#1879)."""
        data = {
            "number": 7,
            "body": "Steps to reproduce\n\n" * 400,
            "labels": [{"name": "bug", "color": "d73a4a"}],
            "user": {"login": "octocat", "type": "User"},
            "state": "open",
        }
        result, row = await self._call(tmp_path, json.dumps(data), strategy=strategy)

        assert row["compression_strategy"] == "truncate"
        assert row["ratio_violation"] == 0
        kept = json.loads(result)
        assert {**kept, "body": data["body"]} == data
        assert data["body"].startswith(kept["body"].removesuffix("..."))
        assert len(kept["body"]) > 3000

    async def test_repeated_lines_still_hand_over_a_key_to_the_rest(self, tmp_path):
        data = {f"test_{i:03d}": "passed" for i in range(100)}
        data["error"] = "actual failure:" + "x" * 2400 + " Fatal"
        result, row = await self._call(tmp_path, json.dumps(data, indent=2))

        assert row["compression_strategy"] == "truncate→progressive_fallback"
        assert "stm_proxy_read_more" in result

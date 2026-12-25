"""MCP result-envelope preservation through the proxy call path.

Pins the envelope contract introduced with the ⑥ first-user fixes:

- results carrying ``structuredContent`` / result-level ``_meta`` return a
  full ``CallToolResult`` with those fields verbatim (text still compressed);
- the isError check runs BEFORE the no-text passthrough early-return, so a
  non-text-only error surfaces as an error instead of a passthrough success;
- content-block order is preserved: the processed text is reinserted at the
  upstream's first-text position;
- the cache stores text-only successful envelopes and reconstructs them on a
  hit, while mixed/non-text and error envelopes remain uncached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import Annotations, CallToolResult, ImageContent, TextContent
from pydantic import computed_field

from memtomem_stm.proxy.cache import ProxyCache
from memtomem_stm.proxy.config import (
    CacheConfig,
    CleaningConfig,
    CompressionStrategy,
    ProxyConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import _NON_TEXT_ERROR_TEXT, ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import STRUCTURED_BYPASS_STRATEGY, TokenTracker
from memtomem_stm.proxy.metrics_store import MetricsStore, read_compression_summary
from memtomem_stm.server import _continuation_result

# ── fixtures / helpers (style mirrors test_call_tool_inner_characterization) ─


def _text_content(text: str):
    return SimpleNamespace(type="text", text=text)


def _image_content() -> ImageContent:
    # A REAL content block: the envelope return path embeds non-text blocks in
    # a pydantic-validated CallToolResult, where a SimpleNamespace would fail.
    return ImageContent(type="image", data="aGVsbG8=", mimeType="image/png")


def _result(
    text: str | None = None,
    *,
    blocks: list | None = None,
    is_error: bool = False,
    structured: dict | None = None,
    meta: dict | None = None,
):
    """Mock upstream call_tool result with optional envelope fields."""
    if blocks is None:
        blocks = [_text_content(text)] if text is not None else []
    return SimpleNamespace(
        content=blocks, is_error=is_error, structured_content=structured, meta=meta
    )


def _build_mgr(
    tmp_path: Path,
    *,
    with_cache: bool = False,
    max_upstream_bytes: int = 41_943_040,
) -> tuple[ProxyManager, MetricsStore, ProxyCache | None]:
    store = MetricsStore(tmp_path / "metrics.db")
    store.initialize()
    server_cfg = UpstreamServerConfig(
        prefix="test",
        compression=CompressionStrategy.TRUNCATE,
        max_result_chars=50000,
        max_retries=0,
        reconnect_delay_seconds=0.0,
    )
    proxy_cfg = ProxyConfig(
        config_path=tmp_path / "proxy.json",
        upstream_servers={"srv": server_cfg},
        cache=CacheConfig(db_path=tmp_path / "cache.db"),
        max_upstream_bytes=max_upstream_bytes,
    )
    mgr = ProxyManager(proxy_cfg, TokenTracker(metrics_store=store))
    mgr._connections["srv"] = UpstreamConnection(
        name="srv", config=server_cfg, session=AsyncMock(), tools=[]
    )
    cache: ProxyCache | None = None
    if with_cache:
        cache = ProxyCache(tmp_path / "cache.db", max_entries=100)
        cache.initialize()
        mgr._cache = cache
    return mgr, store, cache


@pytest.fixture
def make_mgr(tmp_path):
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


def _set_upstream(mgr: ProxyManager, result) -> AsyncMock:
    session = mgr._connections["srv"].session
    session.call_tool = AsyncMock(return_value=result)
    return session


def _text_total(result: CallToolResult) -> int:
    return sum(len(block.text) for block in result.content if block.type == "text")


# What an annotated multi-block row records besides its sizes (#1122):
# strategy label, AUTO provenance, accounting basis.
_BYPASS_LABEL = ("none→metadata_bypass", 0, "initial_response_v1")


def _latest_bypass_row(store: MetricsStore) -> tuple:
    row = store._db.execute(
        "SELECT original_chars, compressed_chars, cleaned_chars, compression_strategy, "
        "strategy_auto_selected, compression_accounting "
        "FROM proxy_metrics ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return tuple(row)


def _latest_error(store: MetricsStore) -> dict | None:
    row = store._db.execute(
        "SELECT is_error, error_message FROM proxy_metrics ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {"is_error": row[0], "error_message": row[1]} if row else None


# ── envelope preservation on the call path ───────────────────────────────


class TestEnvelopePreservation:
    @pytest.mark.parametrize("result_meta", [None, {"result": "meta"}])
    async def test_text_block_metadata_survives_compression_cache_and_sdk(
        self, make_mgr, result_meta
    ):
        from memtomem_stm.proxy._fastmcp_compat import to_call_tool_result

        mgr, _, cache = make_mgr(with_cache=True)
        cfg = mgr._config.model_copy(deep=True)
        cfg.min_result_retention = 0.0
        cfg.upstream_servers["srv"].max_result_chars = 500
        mgr._config_loader.seed(cfg)
        text = TextContent(
            type="text",
            text="word " * 1000,
            annotations=Annotations(audience=["user"], priority=0.5),
            _meta={"tag": "source-block", "custom_extension": {"kept": True}},
        )
        session = _set_upstream(mgr, CallToolResult(content=[text], _meta=result_meta))
        cold = to_call_tool_result(await mgr.call_tool("srv", "tool", {}))
        cache.close()
        cache.initialize()
        warm = to_call_tool_result(await mgr.call_tool("srv", "tool", {}))
        assert session.call_tool.await_count == 1
        for res in (cold, warm):
            block = res.content[0]
            assert len(block.text) < len(text.text)
            assert block.annotations == text.annotations
            assert block.meta == text.meta
            assert block.meta["custom_extension"] == {"kept": True}
            assert res.meta == result_meta
        assert cold.model_dump() == warm.model_dump()

    async def test_multiple_annotated_blocks_preserve_boundaries_and_bypass_pipeline(
        self, make_mgr
    ):
        mgr, store, cache = make_mgr(with_cache=True)
        cfg = mgr._config.model_copy(update={"max_upstream_chars": 1000})
        mgr._config_loader.seed(cfg)
        first = TextContent(type="text", text="a" * 600, annotations=Annotations(audience=["user"]))
        second = TextContent(type="text", text="b" * 600, _meta={"block": "two"})
        image = _image_content()
        session = _set_upstream(
            mgr,
            CallToolResult(
                content=[first, image, second],
                structured_content={"answer": 42},
                _meta={"kept": True},
            ),
        )
        mgr._compress_and_surface = AsyncMock(side_effect=AssertionError("must preserve blocks"))
        mgr._run_index_stage = AsyncMock(side_effect=AssertionError("must not index merged text"))
        for _ in range(2):
            res = await mgr.call_tool("srv", "tool", {})
            assert isinstance(res, CallToolResult)
            assert res.content[0].text == "a" * 600
            assert res.content[0].annotations == first.annotations
            assert res.content[1] is image
            assert res.content[2].text == "b" * 400
            assert res.content[2].meta == second.meta
            assert "max_upstream_chars guard" in res.content[3].text
            assert res.structured_content == {"answer": 42}
            assert res.meta == {"kept": True}
        assert session.call_tool.await_count == 2
        assert cache.stats()["total_entries"] == 0
        assert store._db.execute("SELECT count(*) FROM proxy_metrics").fetchone()[0] == 2

    @pytest.mark.parametrize("identical", [True, False])
    async def test_annotated_blocks_are_capped_at_the_compression_budget(self, make_mgr, identical):
        mgr, store, cache = make_mgr(with_cache=True)
        cfg = mgr._config.model_copy(deep=True)
        cfg.min_result_retention = 0.0
        cfg.upstream_servers["srv"].max_result_chars = 500
        mgr._config_loader.seed(cfg)
        # Identical annotations alone are merged (#1120); identical block _meta
        # still keeps the boundaries.
        audiences = ("assistant", "assistant") if identical else ("assistant", "user")
        block_meta = {"span": [0, 5]} if identical else None
        blocks = [
            TextContent(
                type="text",
                text=char * 200_000,
                annotations=Annotations(audience=[audience]),
                _meta=block_meta,
            )
            for char, audience in zip(("a", "b"), audiences)
        ]
        session = _set_upstream(mgr, CallToolResult(content=blocks))
        mgr._compress_and_surface = AsyncMock(side_effect=AssertionError("preserve boundaries"))
        mgr._run_index_stage = AsyncMock(side_effect=AssertionError("preserve boundaries"))
        for _ in range(2):
            result = await mgr.call_tool("srv", "tool", {"_context_query": "explicit memory query"})
            first, second, notice = result.content
            assert _text_total(result) == 500
            assert first.text == "a" * (500 - len(notice.text))
            assert second.text == ""
            assert (first.annotations, second.annotations) == (
                blocks[0].annotations,
                blocks[1].annotations,
            )
            assert (first.meta, second.meta) == (blocks[0].meta, blocks[1].meta)
            assert notice.text.startswith("[response truncated to 500 chars: text blocks")
            assert "raise max_result_chars" in notice.text
        assert session.call_tool.await_count == 2
        assert cache.stats()["total_entries"] == 0
        mgr._compress_and_surface.assert_not_awaited()
        mgr._run_index_stage.assert_not_awaited()
        assert _latest_bypass_row(store) == (400_000, 500, 400_000, *_BYPASS_LABEL)

    async def test_annotated_cap_follows_tool_override_budget(self, make_mgr):
        from memtomem_stm.proxy.config import ToolOverrideConfig

        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].tool_overrides = {
            "tool": ToolOverrideConfig(max_result_chars=300)
        }
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text=c * 1000, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        notice = res.content[2].text
        assert notice.startswith("[response truncated to 300 chars")
        assert [len(b.text) for b in res.content[:2]] == [300 - len(notice), 0]
        assert [b.meta for b in res.content[:2]] == [{"id": "a"}, {"id": "b"}]
        assert _text_total(res) == 300

    async def test_budget_left_after_a_short_block_fills_the_next_one(self, make_mgr):
        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].max_result_chars = 500
        mgr._config_loader.seed(cfg)
        blocks = [
            TextContent(type="text", text="a" * 50, _meta={"id": "a"}),
            TextContent(type="text", text="b" * 2000, _meta={"id": "b"}),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        first, second, notice = res.content
        assert first.text == "a" * 50
        assert second.text == "b" * (500 - 50 - len(notice.text))
        assert [first.meta, second.meta] == [{"id": "a"}, {"id": "b"}]
        assert _text_total(res) == 500

    async def test_annotated_cap_follows_model_scaled_global_budget(self, make_mgr):
        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.consumer_model = "claude-opus-4"
        cfg.context_budget_ratio = 0.001
        cfg.upstream_servers["srv"] = UpstreamServerConfig(
            prefix="test", max_retries=0, reconnect_delay_seconds=0.0
        )
        mgr._connections["srv"].config = cfg.upstream_servers["srv"]
        mgr._config_loader.seed(cfg)
        budget = cfg.effective_max_result_chars()
        assert 0 < budget < cfg.default_max_result_chars
        blocks = [TextContent(type="text", text=c * 5000, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert _text_total(res) == budget
        assert res.content[2].text.startswith(f"[response truncated to {budget} chars")

    async def test_annotated_cap_uses_nominal_chars_in_unicode_token_mode(self, make_mgr):
        from memtomem_stm.proxy.config import TokenEstimationMode

        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        srv = cfg.upstream_servers["srv"]
        srv.max_result_tokens = 100
        srv.chars_per_token = 3.5
        srv.token_estimation_mode = TokenEstimationMode.UNICODE
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text="가" * 1000, _meta={"id": n}) for n in (1, 2)]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert _text_total(res) == 350
        assert res.content[1].text == ""
        assert "raise max_result_tokens" in res.content[2].text

    @pytest.mark.parametrize("budget", [1, 5])
    async def test_annotated_budget_below_notice_uses_one_char_marker(self, make_mgr, budget):
        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].max_result_chars = budget
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text=c * 600, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert [b.text for b in res.content] == ["a" * (budget - 1), "", "…"]
        assert [b.meta for b in res.content[:2]] == [{"id": "a"}, {"id": "b"}]

    async def test_annotated_upstream_cap_below_budget_keeps_guard_notice(self, make_mgr):
        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(update={"max_upstream_chars": 700})
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text=c * 600, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert [len(b.text) for b in res.content[:2]] == [600, 100]
        assert "max_upstream_chars guard" in res.content[2].text

    async def test_annotated_blocks_exactly_at_budget_get_no_notice(self, make_mgr):
        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].max_result_chars = 1000
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text=c * 500, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert res.content == blocks

    async def test_capped_annotated_bypass_still_invalidates_disabled_cache(self, make_mgr):
        from memtomem_stm.proxy.config import ToolOverrideConfig

        mgr, _, cache = make_mgr(with_cache=True)
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].max_result_chars = 100
        mgr._config_loader.seed(cfg)
        _set_upstream(mgr, _result("plain text " * 50))
        await mgr.call_tool("srv", "tool", {})
        assert cache.stats()["total_entries"] == 1

        disabled = cfg.model_copy(deep=True)
        disabled.upstream_servers["srv"].tool_overrides = {
            "tool": ToolOverrideConfig(cache_ttl_seconds=0)
        }
        mgr._config_loader.seed(disabled)
        blocks = [TextContent(type="text", text=c * 600, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert _text_total(res) == 100
        assert cache.stats()["total_entries"] == 0

    async def test_multiple_blocks_keep_later_metadata_without_truncation(self, make_mgr):
        mgr, store, _ = make_mgr()
        blocks = [
            TextContent(type="text", text="first"),
            TextContent(type="text", text="second", _meta={"id": 2}),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert res.content == blocks
        assert _latest_bypass_row(store) == (11, 11, 11, *_BYPASS_LABEL)

    async def test_annotated_rows_are_classified_and_left_out_of_tuner_profiles(
        self, make_mgr, tmp_path
    ):
        mgr, store, _ = make_mgr()
        _set_upstream(mgr, _result("x" * 60_000))
        await mgr.call_tool("srv", "tool", {})
        blocks = [
            TextContent(
                type="text",
                text=c * 200_000,
                annotations=Annotations(priority=0.5),
                _meta={"chunk": "same"},
            )
            for c in "ab"
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert [block.meta for block in res.content[:2]] == [{"chunk": "same"}] * 2

        summary = read_compression_summary(tmp_path / "metrics.db")
        assert (summary["total_calls"], summary["unclassified_mcp_calls"]) == (2, 0)
        assert summary["initial_response_calls"] == 2
        [profile] = store.get_tool_profiles(since_seconds=3600.0)
        assert (profile["call_count"], profile["p95_original_chars"]) == (1, 60_000)

    async def test_merged_annotated_rows_enter_tuner_profiles(self, make_mgr):
        # Blocks sharing annotations-only metadata go through the compressor
        # (#1120), so their rows describe the settings the tuner adjusts.
        mgr, store, _ = make_mgr()
        _set_upstream(mgr, _result("x" * 60_000))
        await mgr.call_tool("srv", "tool", {})
        blocks = [
            TextContent(type="text", text=c * 200_000, annotations=Annotations(priority=0.5))
            for c in "ab"
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        await mgr.call_tool("srv", "tool", {})
        assert _latest_bypass_row(store)[3] == "truncate"
        [profile] = store.get_tool_profiles(since_seconds=3600.0)
        assert profile["call_count"] == 2

    async def test_annotated_blocks_are_cleaned_one_by_one(self, make_mgr):
        mgr, store, _ = make_mgr()
        markup = '<div class="x">' * 2000 + "body" + "</div>" * 2000
        blocks = [
            TextContent(type="text", text=markup, annotations=Annotations(audience=["user"])),
            TextContent(type="text", text="<div><span></span></div>\n\n  ", _meta={"id": 2}),
            TextContent(type="text", text="plain", _meta={"id": 3}),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert [b.text for b in res.content] == ["body", "", "plain"]
        assert [(b.annotations, b.meta) for b in res.content] == [
            (blocks[0].annotations, None),
            (None, {"id": 2}),
            (None, {"id": 3}),
        ]
        original = len(markup) + 28 + 5
        assert _latest_bypass_row(store) == (original, 9, 9, *_BYPASS_LABEL)

    async def test_paragraph_repeated_in_another_block_is_kept(self, make_mgr):
        mgr, _, _ = make_mgr()
        blocks = [
            TextContent(
                type="text",
                text="same para\n\nsame para\n\nother",
                annotations=Annotations(audience=["user"]),
            ),
            TextContent(
                type="text", text="same para", annotations=Annotations(audience=["assistant"])
            ),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert [b.text for b in res.content] == ["same para\n\nother", "same para"]

    async def test_unannotated_blocks_keep_markup_from_pairing_across_them(self, make_mgr):
        # The normal path delivers one merged block, but an element that opens
        # in one upstream block and closes in a later one is not removed as one
        # element: that deleted text from both blocks (#1531).
        mgr, store, _ = make_mgr()
        blocks = [
            TextContent(type="text", text="Intro <style>Release notes"),
            TextContent(type="text", text="Rollback instructions</style> end"),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert res == "Intro Release notes\nRollback instructions end"
        row = store._db.execute(
            "SELECT original_chars, cleaned_chars FROM proxy_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert tuple(row) == (60, len(res))

    async def test_disabled_cleaning_returns_the_joined_text_without_a_copy(self, make_mgr):
        mgr, _, _ = make_mgr()
        blocks = [TextContent(type="text", text=t) for t in ("<b>a</b>", "b")]
        shaped = mgr._shape_response(
            CallToolResult(content=blocks), "srv", "tool", cfg_snap=mgr._config
        )
        assert shaped.text_part_lengths == (8, 1)
        assert mgr._clean_shaped_text(shaped, CleaningConfig(enabled=False)) is (
            shaped.original_text
        )
        assert mgr._clean_shaped_text(shaped, CleaningConfig()) == "a\nb"

    async def test_annotated_cap_applies_to_cleaned_text(self, make_mgr):
        mgr, store, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].max_result_chars = 1000
        mgr._config_loader.seed(cfg)
        markup = "<p>" * 1000
        fits = [TextContent(type="text", text=markup + c * 400, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=fits))
        res = await mgr.call_tool("srv", "tool", {})
        assert [b.text for b in res.content] == ["a" * 400, "b" * 400]
        assert _latest_bypass_row(store) == (6800, 800, 800, *_BYPASS_LABEL)

        over = [TextContent(type="text", text=markup + c * 600, _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=over))
        res = await mgr.call_tool("srv", "tool", {})
        first, second, notice = res.content
        assert first.text == "a" * 600
        assert second.text == "b" * (400 - len(notice.text))
        assert notice.text.startswith("[response truncated to 1000 chars: text blocks")
        assert _latest_bypass_row(store) == (7200, 1000, 1200, *_BYPASS_LABEL)

    async def test_upstream_guard_bounds_raw_text_before_cleaning(self, make_mgr):
        mgr, store, _ = make_mgr()
        cfg = mgr._config.model_copy(update={"max_upstream_chars": 100})
        mgr._config_loader.seed(cfg)
        blocks = [
            TextContent(type="text", text="<p>" * 40 + "tail", _meta={"id": 1}),
            TextContent(type="text", text="never read", _meta={"id": 2}),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        first, second, notice = res.content
        assert (first.text, second.text) == ("<", "")
        assert [first.meta, second.meta] == [{"id": 1}, {"id": 2}]
        assert notice.text.startswith("[response truncated to 100 chars at max_upstream_chars")
        assert _latest_bypass_row(store) == (134, 1 + len(notice.text), 1, *_BYPASS_LABEL)

    async def test_annotated_blocks_follow_disabled_cleaning(self, make_mgr):
        from memtomem_stm.proxy.config import CleaningConfig

        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(deep=True)
        cfg.upstream_servers["srv"].cleaning = CleaningConfig(enabled=False)
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text=f"<b>{c}</b>\n\n", _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert res.content == blocks

    @pytest.mark.parametrize(
        ("upstream", "budget", "lengths", "notice"),
        [
            (700, 50000, [600, 100], "guard"),
            (700, 700, [600, 100], "guard"),
            (580, 50000, [580, 0], "guard"),
            (50000, 500, None, "budget"),
            (900, 500, None, "budget"),
            (50000, 5, [4, 0], "…"),
            (50000, 1199, None, "budget"),
            (50000, 1200, [600, 600], None),
        ],
    )
    async def test_disabled_cleaning_keeps_the_raw_caps(
        self, make_mgr, upstream, budget, lengths, notice
    ):
        from memtomem_stm.proxy.config import CleaningConfig

        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(update={"max_upstream_chars": upstream}, deep=True)
        cfg.upstream_servers["srv"].cleaning = CleaningConfig(enabled=False)
        cfg.upstream_servers["srv"].max_result_chars = budget
        mgr._config_loader.seed(cfg)
        raw = {c: "<b>" + c * 597 for c in "ab"}
        blocks = [TextContent(type="text", text=raw[c], _meta={"id": c}) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        texts = [b.text for b in res.content]
        if notice == "budget":
            assert texts[2].startswith(f"[response truncated to {budget} chars: text blocks")
            fill = budget - len(texts[2])
            lengths = [min(600, fill), max(0, fill - 600)]
        elif notice == "guard":
            assert texts[2].startswith(f"[response truncated to {upstream} chars at max_upstream")
        elif notice == "…":
            assert texts[2] == "…"
        else:
            assert len(texts) == 2
        assert texts[:2] == [raw[c][:n] for c, n in zip("ab", lengths)]
        assert [b.meta for b in res.content[:2]] == [{"id": "a"}, {"id": "b"}]

    async def test_text_with_structured_and_meta_returns_envelope(self, make_mgr):
        mgr, _, _ = make_mgr()
        _set_upstream(mgr, _result("payload text", structured={"a": 1}, meta={"trace": "x"}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"a": 1}
        assert res.meta == {"trace": "x"}
        assert res.is_error is False
        assert len(res.content) == 1
        assert isinstance(res.content[0], TextContent)
        assert "payload text" in res.content[0].text

    async def test_meta_only_result_preserves_meta(self, make_mgr):
        mgr, _, _ = make_mgr()
        _set_upstream(mgr, _result("payload", meta={"m": 2}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.meta == {"m": 2}
        assert res.structured_content is None

    async def test_structured_only_empty_content_returns_envelope_not_sentinel(self, make_mgr):
        mgr, store, _ = make_mgr()
        _set_upstream(mgr, _result(blocks=[], structured={"only": "structured"}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"only": "structured"}
        assert res.content == []  # no "[empty response]" fabricated into the envelope
        row = store._db.execute(
            "SELECT original_chars, compressed_chars FROM proxy_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert tuple(row) == (0, 0)  # passthrough 0/0 metric still recorded (#558)

    async def test_non_text_with_structured_preserves_block_order(self, make_mgr):
        mgr, _, _ = make_mgr()
        img = _image_content()
        _set_upstream(mgr, _result(blocks=[img, _text_content("txt")], structured={"a": 1}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"a": 1}
        assert res.content[0] is img  # leading image stays leading
        assert isinstance(res.content[1], TextContent)
        assert "txt" in res.content[1].text

    async def test_text_only_no_envelope_stays_plain_str(self, make_mgr):
        mgr, _, _ = make_mgr()
        _set_upstream(mgr, _result("plain"))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, str)
        assert "plain" in res

    async def test_mixed_no_envelope_preserves_order_as_list(self, make_mgr):
        mgr, _, _ = make_mgr()
        img = _image_content()
        _set_upstream(mgr, _result(blocks=[img, _text_content("txt")]))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, list)
        assert res[0] is img
        assert isinstance(res[1], TextContent)

    async def test_mixed_text_first_keeps_text_first(self, make_mgr):
        mgr, _, _ = make_mgr()
        img = _image_content()
        _set_upstream(mgr, _result(blocks=[_text_content("txt"), img]))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, list)
        assert isinstance(res[0], TextContent)
        assert res[1] is img


# ── identically annotated text blocks (#1120) ─────────────────────────────


def _seed_budget(mgr: ProxyManager, budget: int, **server_fields) -> None:
    cfg = mgr._config.model_copy(deep=True)
    cfg.min_result_retention = 0.0
    server = cfg.upstream_servers["srv"]
    server.max_result_chars = budget
    for name, value in server_fields.items():
        setattr(server, name, value)
    mgr._config_loader.seed(cfg)


def _first_row(store: MetricsStore) -> tuple:
    return tuple(
        store._db.execute(
            "SELECT original_chars, cleaned_chars, compressed_chars, compression_strategy "
            "FROM proxy_metrics ORDER BY id ASC LIMIT 1"
        ).fetchone()
    )


_SHARED = Annotations(audience=["assistant"])
_SHARED_FULL = Annotations(
    audience=["assistant"], priority=0.5, lastModified="2026-11-01T00:00:00Z"
)


def _ann(**fields) -> Annotations:
    # model_construct skips SDK validation, so raw values (True for a priority,
    # a tuple audience, NaN) reach the predicate as the upstream could not send
    # them but a buggy producer could.
    return Annotations.model_construct(**fields)


def _block(annotations=None, **fields) -> TextContent:
    return TextContent.model_construct(type="text", text="x", annotations=annotations, **fields)


class _WiderBlock(TextContent):
    title: str | None = None


class _ComputedBlock(TextContent):
    @computed_field  # type: ignore[prop-decorator]
    @property
    def title(self) -> str:
        return "emitted by the dump, absent from model_fields"


class _WiderAnnotations(Annotations):
    title: str | None = None


class _DuckBlock:
    type = "text"
    text = "x"
    meta = None
    annotations = None


def _retained_extra_block() -> TextContent:
    # An exact SDK block whose instance retained keys, one of them named like
    # a field. ``extra="allow"`` at validation, not a subclass.
    block = TextContent.model_validate(
        {"type": "text", "text": "x", "_meta": None, "meta": {"span": [0, 1]}, "foo": 1},
        extra="allow",
    )
    assert block.model_extra
    return block


def _retained_extra_annotations() -> TextContent:
    block = TextContent.model_validate(
        {"type": "text", "text": "x", "annotations": {"audience": ["user"], "foo": 1}},
        extra="allow",
    )
    assert type(block.annotations) is Annotations
    assert block.annotations.model_extra
    return block


class TestSharedMetadataPredicate:
    """The gate reads SDK objects; ``model_construct`` supplies raw values."""

    @pytest.mark.parametrize(
        "blocks",
        [
            # Python ``==`` calls each of these pairs equal.
            [_block(_ann(priority=True)), _block(_ann(priority=1))],
            [_block(_ann(priority=1)), _block(_ann(priority=1.0))],
            [_block(_ann(audience=[False])), _block(_ann(audience=[0]))],
            # Order is part of the value.
            [
                _block(_ann(audience=["user", "assistant"])),
                _block(_ann(audience=["assistant", "user"])),
            ],
            # One block tagged, one not, in either order.
            [_block(_ann(audience=["user"])), _block()],
            [_block(), _block(_ann(audience=["user"]))],
            # Present-but-empty annotations are not "no annotations".
            [_block(), _block(_ann())],
            [_block(_ann()), _block()],
            # Each allowlisted field decides on its own: the other two are equal.
            [
                _block(_ann(audience=["user"], priority=0.5, last_modified="2026-01")),
                _block(_ann(audience=["user"], priority=0.5, last_modified="2026-02")),
            ],
            [
                _block(_ann(audience=["user"], priority=0.5, last_modified="2026")),
                _block(_ann(audience=["user"], priority=0.6, last_modified="2026")),
            ],
            [
                _block(_ann(audience=["user"], priority=0.5, last_modified="2026")),
                _block(_ann(audience=["assistant"], priority=0.5, last_modified="2026")),
            ],
            [_block(_ann(last_modified="2026")), _block(_ann())],
            # Block _meta, equal or not, empty or not.
            [_block(_ann(audience=["user"]), meta={})] * 2,
            [_block(_ann(audience=["user"]), meta={"span": [0, 5]})] * 2,
        ],
    )
    def test_not_shared(self, blocks):
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        assert _shared_block_independent_metadata(blocks) is False

    @pytest.mark.parametrize(
        "make",
        [
            lambda: _block(_ann(audience=["user"], priority=0.5, last_modified="2026")),
            lambda: _block(_ann()),
            lambda: _block(),
        ],
        ids=["full", "empty-annotations", "unannotated"],
    )
    def test_shared(self, make):
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        assert _shared_block_independent_metadata([make(), make(), make()]) is True

    def test_real_sdk_blocks_are_shared_and_the_shape_is_known(self):
        # The positive control for every refusal below: the SDK's own validated
        # blocks with equal values share, so a refusal is the cause of a bypass
        # and the feature is not silently off on the installed SDK.
        from memtomem_stm.proxy import manager as manager_module

        assert manager_module._SDK_BLOCK_SHAPE_KNOWN is True
        blocks = [TextContent(type="text", text=t, annotations=_SHARED_FULL) for t in "abc"]
        assert manager_module._shared_block_independent_metadata(blocks) is True

    def test_stops_at_the_first_mismatch(self):
        # Blocks after the first that differs are never read.
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        def blocks():
            yield _block(_ann(priority=0.1))
            yield _block(_ann(priority=0.2))
            raise AssertionError("read past the first mismatch")

        assert _shared_block_independent_metadata(blocks()) is False

    def test_dumps_nothing_on_either_outcome(self, monkeypatch):
        # Neither a shared nor a differing list is dumped or serialized to be
        # compared (#1686, and #1675 review for the serialization).
        import json as json_module

        from pydantic import BaseModel

        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        def refuse(*args, **kwargs):
            raise AssertionError("dumped or serialized to compare")

        monkeypatch.setattr(json_module, "dumps", refuse)
        monkeypatch.setattr(BaseModel, "model_dump", refuse)
        monkeypatch.setattr(BaseModel, "model_dump_json", refuse)
        big = "é" * 100_000
        user = Annotations(audience=["user"], lastModified=big)
        other = Annotations(audience=["assistant"], lastModified=big)

        def mk(annotations):
            return TextContent(type="text", text="x", annotations=annotations)

        assert _shared_block_independent_metadata([mk(user), mk(user), mk(user)]) is True
        assert _shared_block_independent_metadata([mk(user), mk(user), mk(other)]) is False

    @pytest.mark.parametrize(
        ("a", "b", "shared"),
        [
            (_ann(priority=float("nan")), _ann(priority=float("nan")), False),
            (_ann(audience=["user", 1]), _ann(audience=["user", 1.0]), False),
            (_ann(audience=["user"]), _ann(audience=("user",)), False),
            (_ann(audience=[], priority=0.5), _ann(priority=0.5, audience=[]), True),
        ],
    )
    def test_type_strict_cases(self, a, b, shared):
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        assert _shared_block_independent_metadata([_block(a), _block(b)]) is shared

    def test_no_blocks_is_not_shared(self):
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        assert _shared_block_independent_metadata([]) is False

    @pytest.mark.parametrize(
        "make",
        [
            # A modeled field beyond the SDK's, set or unset: class-level.
            lambda: _WiderBlock.model_construct(
                type="text", text="x", annotations=_SHARED, title="t"
            ),
            lambda: _WiderBlock.model_construct(type="text", text="x", annotations=_SHARED),
            lambda: _ComputedBlock.model_construct(type="text", text="x", annotations=_SHARED),
            lambda: _block(_WiderAnnotations.model_construct(audience=["assistant"], title="t")),
            # An exact SDK instance that retained keys, at either level.
            _retained_extra_block,
            _retained_extra_annotations,
            # Annotations that are not the SDK's class at all.
            lambda: _block({"audience": ["assistant"]}),
        ],
        ids=[
            "modeled-field-set",
            "modeled-field-unset",
            "computed-field",
            "annotations-subclass",
            "retained-extra-block",
            "retained-extra-annotations",
            "raw-dict-annotations",
        ],
    )
    def test_anything_beyond_the_sdk_shape_keeps_the_bypass(self, make):
        # Each pair carries equal allowlisted values (or none), so only the
        # refusal can make it bypass.
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        assert _shared_block_independent_metadata([make(), make()]) is False

    def test_a_block_that_is_not_a_text_content_carries_no_metadata(self):
        # As ``_text_block_metadata`` takes it ({}), so a duck-typed upstream
        # double keeps merging with its own kind and still differs from an
        # annotated SDK block.
        from memtomem_stm.proxy.manager import _shared_block_independent_metadata

        assert _shared_block_independent_metadata([_DuckBlock(), _DuckBlock()]) is True
        assert _shared_block_independent_metadata([_DuckBlock(), _block(_SHARED)]) is False
        assert _shared_block_independent_metadata([_block(_SHARED), _DuckBlock()]) is False

    @pytest.mark.parametrize(
        ("block_cls", "annotations_cls", "known"),
        [
            (TextContent, Annotations, True),
            (_WiderBlock, Annotations, False),
            (_ComputedBlock, Annotations, False),
            (TextContent, _WiderAnnotations, False),
        ],
        ids=["installed-sdk", "block-field", "block-computed-field", "annotations-field"],
    )
    def test_shape_is_known_only_for_the_fields_the_gate_reads(
        self, block_cls, annotations_cls, known
    ):
        # The import-time constant is this calculation on the installed
        # classes; a class with a field the gate does not read is not known.
        from memtomem_stm.proxy.manager import _block_shape_is_known

        assert _block_shape_is_known(block_cls, annotations_cls) is known

    def test_a_changed_sdk_shape_turns_the_merge_off(self, monkeypatch):
        from memtomem_stm.proxy import manager as manager_module

        blocks = [TextContent(type="text", text=t, annotations=_SHARED) for t in "ab"]
        assert manager_module._shared_block_independent_metadata(blocks) is True
        monkeypatch.setattr(manager_module, "_SDK_BLOCK_SHAPE_KNOWN", False)
        assert manager_module._shared_block_independent_metadata(blocks) is False

    def test_sdk_shape_matches_what_the_gate_reads(self):
        # Drift guard, run in CI instead of on every request: this populated
        # block of the installed SDK serializes to exactly its values under
        # exactly the keys the gate reads, so an SDK that adds an alias or a
        # field, or rewrites one of these values, fails here. A serializer that
        # only acts on other values is outside what one example can show.
        block = TextContent(
            type="text",
            text="x",
            annotations=Annotations(audience=["user"], priority=0.5, lastModified="2026"),
            _meta={},
        )
        dumped = block.model_dump(by_alias=True, exclude={"type", "text"}, exclude_none=True)
        assert dumped == {
            "annotations": {"audience": ["user"], "priority": 0.5, "lastModified": "2026"},
            "_meta": {},
        }


class TestIdenticalAnnotationMerge:
    @pytest.mark.parametrize("annotations", [_SHARED, _SHARED_FULL])
    async def test_identically_annotated_blocks_compress_and_replay_as_one_block(
        self, make_mgr, annotations
    ):
        mgr, store, cache = make_mgr(with_cache=True)
        _seed_budget(mgr, 500)
        blocks = [
            TextContent(type="text", text="MARKER_A first block", annotations=annotations),
            TextContent(type="text", text="MARKER_B " + "word " * 2000, annotations=annotations),
        ]
        session = _set_upstream(mgr, CallToolResult(content=blocks))
        cold = await mgr.call_tool("srv", "tool", {})
        cache.close()
        cache.initialize()
        warm = await mgr.call_tool("srv", "tool", {})
        assert session.call_tool.await_count == 1
        for res in (cold, warm):
            assert isinstance(res, CallToolResult)
            [block] = res.content
            assert block.annotations == annotations
            assert block.meta is None
            # Text from both upstream blocks, in order: the second was not dropped.
            assert block.text.startswith("MARKER_A first block\nMARKER_B word")
        assert cold.model_dump() == warm.model_dump()
        original, cleaned, compressed, strategy = _first_row(store)
        assert strategy == "truncate"
        assert compressed < cleaned
        assert original == sum(len(b.text) for b in blocks) + 1  # the "\n" join

    @pytest.mark.parametrize(
        "order",
        [
            ("cap", "img", "cap", "img"),
            ("img", "cap", "cap", "img"),
        ],
        ids=["interleaved", "contiguous"],
    )
    async def test_non_text_block_keeps_the_boundaries(self, make_mgr, order):
        # Gate 3: a merge would move a caption away from its image (#1120). A
        # contiguous run of captions is no exception: the image after them
        # still loses the caption that sat before it.
        mgr, store, _ = make_mgr()
        texts = iter(("alpha", "beta"))
        images = iter(
            (
                _image_content(),
                ImageContent(type="image", data="d29ybGQ=", mimeType="image/png"),
            )
        )
        blocks = [
            TextContent(type="text", text=next(texts), annotations=_SHARED)
            if kind == "cap"
            else next(images)
            for kind in order
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        content = res.content if isinstance(res, CallToolResult) else res
        assert content == blocks
        assert _latest_bypass_row(store)[3] == "none→metadata_bypass"

    async def test_structured_delivery_keeps_the_boundaries(self, make_mgr):
        # Gate 2: plain text only (no image, no structuredContent), so the
        # native structured bypass cannot be what keeps the boundaries. A
        # merged structured frame would count the annotations against the
        # initial frame and could refuse a small budget; the bypass delivers
        # the text bounded instead.
        mgr, store, _ = make_mgr()
        _seed_budget(mgr, 300, delivery_format="structured")
        blocks = [TextContent(type="text", text=c * 5000, annotations=_SHARED_FULL) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert isinstance(res, CallToolResult)
        assert not res.is_error
        assert [b.annotations for b in res.content[:2]] == [_SHARED_FULL] * 2
        assert _text_total(res) <= 300
        assert "response truncated to 300 chars: text blocks" in res.content[-1].text
        assert _latest_bypass_row(store)[3] == "none→metadata_bypass"

    @pytest.mark.parametrize(
        "envelope",
        [
            {"meta": {"citations": [{"contentIndex": 1}]}},
            {"structured_content": {"citations": [{"contentIndex": 1}]}},
            # Not a dict, so the pipeline does not forward it; it still keeps
            # the boundaries, since the gate reads the raw field.
            {"structured_content": [{"contentIndex": 1}]},
        ],
        ids=["result-meta", "structured-content", "structured-content-list"],
    )
    async def test_result_envelope_keeps_the_boundaries(self, make_mgr, envelope):
        # Gate 5: result-level fields are opaque and can point at a block
        # position the merge would remove.
        mgr, store, cache = make_mgr(with_cache=True)
        blocks = [TextContent(type="text", text=f"block {c}", annotations=_SHARED) for c in "AB"]
        result = SimpleNamespace(
            content=blocks,
            is_error=False,
            structured_content=envelope.get("structured_content"),
            meta=envelope.get("meta"),
        )
        session = _set_upstream(mgr, result)
        for _ in range(2):
            res = await mgr.call_tool("srv", "tool", {})
            content = res.content if isinstance(res, CallToolResult) else res
            assert content == blocks
            if isinstance(envelope.get("structured_content"), dict):
                assert res.structured_content == envelope["structured_content"]
            if "meta" in envelope:
                assert res.meta == envelope["meta"]
        assert session.call_tool.await_count == 2
        assert cache.stats()["total_entries"] == 0
        rows = store._db.execute(
            "SELECT compression_strategy FROM proxy_metrics ORDER BY id"
        ).fetchall()
        assert [r[0] for r in rows] == ["none→metadata_bypass"] * 2

    async def test_markup_across_the_merged_boundary_is_kept(self, make_mgr):
        # Merged blocks are cleaned as one text with the block lengths (#1531):
        # an element opening in one block and closing in the next is not
        # removed as one match. One block comes back, so this is the merged
        # path's cleaner, not the bypass cleaning each block on its own.
        mgr, _, _ = make_mgr()
        _seed_budget(mgr, 5000, cleaning=CleaningConfig(enabled=True))
        blocks = [
            TextContent(type="text", text="Intro <style>Release notes", annotations=_SHARED),
            TextContent(type="text", text="Rollback instructions</style> end", annotations=_SHARED),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert isinstance(res, CallToolResult)
        [block] = res.content
        assert block.annotations == _SHARED
        assert "Release notes" in block.text
        assert "Rollback instructions" in block.text

    @pytest.mark.parametrize("native", ["structured_content", "image"])
    async def test_native_structured_bypass_wins_over_shared_annotations(self, make_mgr, native):
        mgr, store, _ = make_mgr()
        _seed_budget(mgr, 5000, delivery_format="structured")
        blocks: list = [
            TextContent(type="text", text=f"block {c}", annotations=_SHARED) for c in "AB"
        ]
        if native == "image":
            blocks.insert(1, _image_content())
        structured = {"answer": 42} if native == "structured_content" else None
        _set_upstream(mgr, CallToolResult(content=blocks, structured_content=structured))
        res = await mgr.call_tool("srv", "tool", {})
        assert isinstance(res, CallToolResult)
        assert res.content == blocks
        assert res.structured_content == structured
        assert _first_row(store)[3] == STRUCTURED_BYPASS_STRATEGY

    async def test_progressive_first_chunk_carries_the_annotations(self, make_mgr):
        mgr, _, _ = make_mgr()
        _seed_budget(mgr, 1500, compression=CompressionStrategy.PROGRESSIVE)
        blocks = [
            TextContent(type="text", text="MARKER_A " + "alpha " * 400, annotations=_SHARED),
            TextContent(type="text", text="MARKER_B " + "beta " * 400, annotations=_SHARED),
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert isinstance(res, CallToolResult)
        [block] = res.content
        assert block.annotations == _SHARED
        assert block.text.startswith("MARKER_A alpha")
        footer = re.compile(r'stm_proxy_read_more\(key="([^"]+)", offset=(\d+)\)')
        delivered, text = [block.text], block.text
        last_offset = 0
        while match := footer.findall(text):
            key, offset = match[-1]
            # Each read must move forward, or this loop would never end.
            assert int(offset) > last_offset
            last_offset = int(offset)
            # What stm_proxy_read_more returns: the rest of the same block, with
            # its annotations (#1529).
            [continuation] = _continuation_result(mgr.read_more(key, int(offset)), None).content
            assert continuation.annotations == _SHARED
            text = continuation.text
            delivered.append(text)
        assert len(delivered) > 1
        assert "MARKER_B beta" in "".join(delivered)

    async def test_upstream_guard_notice_is_part_of_the_merged_block(self, make_mgr):
        mgr, _, _ = make_mgr()
        cfg = mgr._config.model_copy(update={"max_upstream_chars": 1000})
        mgr._config_loader.seed(cfg)
        blocks = [TextContent(type="text", text=c * 600, annotations=_SHARED) for c in "ab"]
        _set_upstream(mgr, CallToolResult(content=blocks))
        cleaned_inputs: list[str] = []
        clean = mgr._clean_shaped_text

        def spy(shaped, cfg):
            cleaned_inputs.append(shaped.original_text)
            return clean(shaped, cfg)

        mgr._clean_shaped_text = spy
        res = await mgr.call_tool("srv", "tool", {})
        assert isinstance(res, CallToolResult)
        [block] = res.content
        assert block.annotations == _SHARED
        assert block.text.startswith("a" * 600 + "\n" + "b" * 400)
        assert "max_upstream_chars guard" in block.text
        # The notice is in the text the pipeline cleans and compresses.
        [cleaned_input] = cleaned_inputs
        assert "max_upstream_chars guard" in cleaned_input

    @pytest.mark.parametrize(
        "metas",
        [
            # Equal opaque block _meta may be block-relative (offsets, spans).
            [{"annotations": _SHARED, "_meta": {"span": [0, 5]}}] * 2,
            # Values Python ``==`` calls equal, as the upstream sent them.
            [{"_meta": {"flag": True}}, {"_meta": {"flag": 1}}],
            [{"_meta": {"values": [False]}}, {"_meta": {"values": [0]}}],
            [{"annotations": _SHARED}, {}],
            [
                {"annotations": Annotations(audience=["user", "assistant"])},
                {"annotations": Annotations(audience=["assistant", "user"])},
            ],
        ],
    )
    async def test_other_metadata_keeps_the_boundaries(self, make_mgr, metas):
        mgr, store, cache = make_mgr(with_cache=True)
        blocks = [
            TextContent(type="text", text=f"block {i}", **meta) for i, meta in enumerate(metas)
        ]
        session = _set_upstream(mgr, CallToolResult(content=blocks))
        for _ in range(2):
            res = await mgr.call_tool("srv", "tool", {})
            assert isinstance(res, CallToolResult)
            assert res.content == blocks
            for got, meta in zip(res.content, metas):
                if "_meta" in meta:
                    # JSON text tells True from 1 and [False] from [0].
                    assert json.dumps(got.meta) == json.dumps(meta["_meta"])
        assert session.call_tool.await_count == 2
        assert cache.stats()["total_entries"] == 0
        assert _latest_bypass_row(store)[3] == "none→metadata_bypass"

    @pytest.mark.parametrize("meta_at", [0, 1])
    async def test_block_meta_bypasses_without_being_dumped(self, make_mgr, monkeypatch, meta_at):
        # A block carrying _meta decides the bypass on its own, so the gate
        # never copies that _meta (which max_upstream_chars does not bound).
        from memtomem_stm.proxy import manager as manager_module

        dumped: list = []
        real = manager_module._text_block_metadata

        def spy(block):
            dumped.append(block)
            return real(block)

        monkeypatch.setattr(manager_module, "_text_block_metadata", spy)
        mgr, store, _ = make_mgr()
        blocks = [TextContent(type="text", text=f"block {i}", annotations=_SHARED) for i in "AB"]
        blocks[meta_at] = blocks[meta_at].model_copy(update={"meta": {"blob": "z" * 1000}})
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert res.content == blocks
        assert _latest_bypass_row(store)[3] == "none→metadata_bypass"
        assert not [b for b in dumped if b.meta is not None]

    @pytest.mark.parametrize(
        ("audiences", "merged"),
        [
            (["user", "assistant"], False),
            (["user"] * 4 + ["assistant"], False),
            (["user"] * 5, True),
        ],
        ids=["differs-at-second", "differs-at-fifth", "all-equal"],
    )
    async def test_gate_dumps_no_block_on_either_outcome(
        self, make_mgr, monkeypatch, audiences, merged
    ):
        # #1686: before it, every block up to and including the first that
        # differed was dumped (2, 5 and 5 dumps for these shapes). The log
        # starts before the call, so a dump inside the gate and one made
        # eagerly at the call site before it both land ahead of "gate-end".
        # Dumps after the gate (the merged block's template) are not its.
        from mcp.types import TextContent as SdkTextContent

        from memtomem_stm.proxy import manager as manager_module

        events: list[str] = []
        real_dump = SdkTextContent.model_dump
        real_meta = manager_module._text_block_metadata
        real_gate = manager_module._shared_block_independent_metadata

        def dump_spy(self, *args, **kwargs):
            events.append("dump")
            return real_dump(self, *args, **kwargs)

        def meta_spy(block):
            events.append("dump")
            return real_meta(block)

        def gate_spy(blocks):
            events.append("gate-start")
            try:
                return real_gate(blocks)
            finally:
                events.append("gate-end")

        mgr, store, _ = make_mgr()
        _seed_budget(mgr, 500)
        blocks = [
            TextContent(
                type="text",
                text=f"block {i} " + "word " * 500,
                annotations=Annotations(audience=[audience]),
            )
            for i, audience in enumerate(audiences)
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        monkeypatch.setattr(SdkTextContent, "model_dump", dump_spy)
        monkeypatch.setattr(manager_module, "_text_block_metadata", meta_spy)
        monkeypatch.setattr(manager_module, "_shared_block_independent_metadata", gate_spy)
        res = await mgr.call_tool("srv", "tool", {})

        assert isinstance(res, CallToolResult)
        assert events[:1] == ["gate-start"], events
        assert "dump" not in events[: events.index("gate-end")], events
        if merged:
            # Dumps after the gate (the merged block's template) are not its.
            assert len(res.content) == 1
            assert res.content[0].annotations == Annotations(audience=["user"])
        else:
            # The boundaries are kept: one block per upstream block, each with
            # its own annotations (the text is bounded by the budget above).
            assert [b.annotations.audience for b in res.content[: len(blocks)]] == [
                [audience] for audience in audiences
            ]
            assert _latest_bypass_row(store)[3] == "none→metadata_bypass"

    async def test_large_differing_annotations_keep_the_boundaries(self, make_mgr):
        mgr, store, _ = make_mgr()
        big = "z" * 200_000
        blocks = [
            TextContent(
                type="text",
                text=f"block {aud}",
                annotations=Annotations(audience=[aud], lastModified=big),
            )
            for aud in ("user", "assistant")
        ]
        _set_upstream(mgr, CallToolResult(content=blocks))
        res = await mgr.call_tool("srv", "tool", {})
        assert res.content == blocks
        assert _latest_bypass_row(store)[3] == "none→metadata_bypass"


class TestMaxUpstreamBytes:
    @pytest.mark.parametrize(
        "result",
        [
            _result(blocks=[ImageContent(type="image", data="x" * 500, mimeType="image/png")]),
            _result(structured={"blob": "x" * 500}),
            _result(meta={"blob": "x" * 500}),
            _result("x", is_error=True, structured={"blob": "x" * 500}),
        ],
        ids=["image", "structured", "meta", "is-error-envelope"],
    )
    async def test_non_text_and_envelope_fields_cannot_bypass_byte_cap(self, make_mgr, result):
        from mcp.server.mcpserver.exceptions import ToolError

        mgr, store, cache = make_mgr(with_cache=True, max_upstream_bytes=200)
        _set_upstream(mgr, result)

        with pytest.raises(ToolError, match="max_upstream_bytes=200"):
            await mgr.call_tool("srv", "tool", {})

        row = store._db.execute(
            "SELECT error_category, error_message FROM proxy_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row[0] == "oversize"
        assert "max_upstream_bytes=200" in row[1]
        assert cache.stats()["total_entries"] == 0


# ── isError ordering ─────────────────────────────────────────────────────


class TestIsErrorOrdering:
    async def test_non_text_only_error_preserves_envelope(self, make_mgr):
        mgr, store, _ = make_mgr()
        _set_upstream(mgr, _result(blocks=[_image_content()], is_error=True))
        result = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert result.is_error is True
        assert result.content[0].type == "image"
        err = _latest_error(store)
        assert err is not None
        assert err["is_error"] == 1
        assert err["error_message"] == _NON_TEXT_ERROR_TEXT

    async def test_empty_content_error_preserves_error_flag(self, make_mgr):
        mgr, _, _ = make_mgr()
        _set_upstream(mgr, _result(blocks=[], is_error=True))
        result = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert result.is_error is True
        assert result.content == []

    async def test_error_with_text_and_structured_preserves_both(self, make_mgr):
        mgr, _, _ = make_mgr()
        _set_upstream(mgr, _result("boom", is_error=True, structured={"detail": 1}))
        result = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert result.is_error is True
        assert result.content[0].text == "boom"
        assert result.structured_content == {"detail": 1}

    async def test_error_never_becomes_success_after_compression(self, make_mgr):
        mgr, _, _ = make_mgr()
        _set_upstream(mgr, _result("x" * 5000, is_error=True))
        result = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert result.is_error is True
        assert len(result.content[0].text) == 5000


# ── cache store bypass for envelope-bearing responses ────────────────────


class TestEnvelopeCache:
    @pytest.mark.parametrize(
        ("structured", "meta"),
        [({"a": 1}, None), (None, {"m": 1}), ({"a": 1}, {"m": 1})],
        ids=["structured-only", "meta-only", "both"],
    )
    async def test_text_envelope_is_stored_and_reconstructed(self, make_mgr, structured, meta):
        mgr, _, cache = make_mgr(with_cache=True)
        session = _set_upstream(mgr, _result("cacheable text", structured=structured, meta=meta))
        first = await mgr.call_tool("srv", "tool", {"a": 1})
        second = await mgr.call_tool("srv", "tool", {"a": 1})
        assert cache.stats()["total_entries"] == 1
        assert session.call_tool.await_count == 1
        assert isinstance(first, CallToolResult)
        assert isinstance(second, CallToolResult)
        assert second.structured_content == structured
        assert second.meta == meta
        assert second.content[0].text == first.content[0].text

    async def test_envelope_response_invalidates_stale_row_when_cache_disabled(self, make_mgr):
        """Mirror of the #541 non-text invalidation for the envelope gate: an
        envelope response under a disabled cache (resolved ttl<=0) must drop a
        stale prior text row for the same key instead of leaving it live."""
        mgr, _, cache = make_mgr(with_cache=True)
        fp = mgr._cache_key_fingerprint("srv", "tool", cfg_snap=mgr._config)
        cache.set("srv", "tool", {"a": 1}, "stale text", ttl_seconds=60.0, config_fingerprint=fp)
        assert cache.stats()["total_entries"] == 1
        mgr._config.cache.default_ttl_seconds = 0
        _set_upstream(mgr, _result("fresh", structured={"a": 1}))
        res = await mgr._call_tool_inner("srv", "tool", {"a": 1}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert cache.stats()["total_entries"] == 0

    async def test_text_only_still_stores_and_hit_equals_miss(self, make_mgr):
        mgr, _, cache = make_mgr(with_cache=True)
        session = _set_upstream(mgr, _result("cacheable text"))
        miss = await mgr.call_tool("srv", "tool", {"a": 1})
        hit = await mgr.call_tool("srv", "tool", {"a": 1})
        assert session.call_tool.await_count == 1  # second call served from cache
        assert cache.stats()["total_entries"] == 1
        assert isinstance(miss, str)
        assert hit == miss  # hit == miss text contract


# ── #957: the result-level byte check defers to the wire measurement ─────


class TestResultSizeMeasurementGate:
    """``max_upstream_bytes`` caps the inbound MCP envelope, and for a response
    the bounded stream measured, those are the bytes the cap is about. The
    parsed result is NOT a stand-in for them — validation fills in defaults the
    wire may omit, per content block — so the skip is granted per response, on
    the strength of a measurement correlated to this very call, never inferred
    from the connection it arrived on."""

    @staticmethod
    def _probe(monkeypatch) -> list[int]:
        """Record the limit each result-level measurement was given."""
        limits: list[int] = []

        async def measured(value, *, limit):
            limits.append(limit)
            return 0

        monkeypatch.setattr("memtomem_stm.proxy.manager.json_utf8_size_async", measured)
        return limits

    @staticmethod
    def _fill_slot_on_call(mgr, *, envelope_bytes: int, result):
        """Answer the upstream the way a bounded stream would: with the reply
        AND the measurement of the envelope that carried it."""
        from memtomem_stm.utils.mcp_transport import current_response_size

        async def answer(*args, **kwargs):
            slot = current_response_size()
            assert slot is not None, "the call path opened no measurement slot"
            slot.envelope_bytes = envelope_bytes
            slot.limit_applied = envelope_bytes
            return result

        mgr._connections["srv"].session.call_tool = AsyncMock(side_effect=answer)

    async def test_a_measured_envelope_is_not_measured_again(self, make_mgr, monkeypatch):
        mgr, _, _ = make_mgr(max_upstream_bytes=10_000)
        limits = self._probe(monkeypatch)
        self._fill_slot_on_call(mgr, envelope_bytes=500, result=_result("payload text"))

        assert await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config) is not None
        assert limits == []

    async def test_an_unmeasured_response_is_still_measured(self, make_mgr, monkeypatch):
        """An injected or legacy session never went through the bounded stream,
        so nothing measured its envelope and the fallback has to run."""
        mgr, _, _ = make_mgr(max_upstream_bytes=10_000)
        limits = self._probe(monkeypatch)
        _set_upstream(mgr, _result("payload text"))

        assert await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config) is not None
        assert limits == [10_000]

    async def test_an_envelope_over_this_call_s_snapshot_is_rejected(self, make_mgr):
        """The stream applies the LIVE limit; a reload can raise it mid-call.
        The verdict belongs to the limit this call pinned, and the envelope size
        it holds is a fact no reload changes."""
        from mcp.server.mcpserver.exceptions import ToolError

        mgr, store, _ = make_mgr(max_upstream_bytes=200)
        self._fill_slot_on_call(mgr, envelope_bytes=5_000, result=_result("payload text"))

        with pytest.raises(ToolError, match="max_upstream_bytes=200"):
            await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)

        row = store._db.execute(
            "SELECT error_category FROM proxy_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row[0] == "oversize"

    async def test_a_retry_does_not_inherit_the_previous_attempt_s_measurement(
        self, make_mgr, monkeypatch
    ):
        """A measurement describes one reply. The attempt that produced it
        failed, so the attempt that succeeds must stand on its own."""
        from memtomem_stm.utils.mcp_transport import current_response_size

        mgr, _, _ = make_mgr(max_upstream_bytes=10_000)
        conn = mgr._connections["srv"]
        conn.config.max_retries = 1
        # A retry only happens for a replay-safe tool: the boundary fails closed
        # on an ambiguous transport failure otherwise (#958).
        conn.tools = [
            SimpleNamespace(
                name="tool",
                annotations=SimpleNamespace(read_only_hint=True, destructive_hint=False),
            )
        ]
        limits = self._probe(monkeypatch)
        attempts: list[int] = []

        async def answer(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                slot = current_response_size()
                assert slot is not None
                slot.envelope_bytes = 500  # measured, then the attempt fails
                raise ConnectionError("transport went away")
            return _result("payload text")  # second attempt: nothing measured it

        conn.session.call_tool = AsyncMock(side_effect=answer)
        monkeypatch.setattr(mgr, "_reconnect_server", AsyncMock())

        assert await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config) is not None
        assert len(attempts) == 2
        assert limits == [10_000], "the second attempt reused the first's measurement"


# ── #1756: the SDK's text wrapper follows the compressed text when permitted ─

# What the Python MCP SDK advertises for a tool annotated ``-> str`` (measured
# on mcp 2.3.0: an ``MCPServer`` tool ``def big() -> str``), and what it sends
# beside the text block: ``structuredContent: {"result": <the same text>}``.
_SDK_WRAPPER_SCHEMA = {
    "properties": {"result": {"title": "Result", "type": "string"}},
    "required": ["result"],
    "title": "toolOutput",
    "type": "object",
}
# The SDK's schema with a constraint on ``result``: the rewrite leaves it alone.
_CONSTRAINED_SCHEMA = {
    **_SDK_WRAPPER_SCHEMA,
    "properties": {"result": {"title": "Result", "type": "string", "minLength": 1}},
}
_LONG_BODY = "\n\n".join(f"## Section {i}\n" + ("word " * 200) for i in range(30))
_MEMORY_BLOCK = "<surfaced-memories>\n- remembered fact\n</surfaced-memories>"


def _wrapper_mgr(make_mgr, *, schema=_SDK_WRAPPER_SCHEMA, budget=2000, **kwargs):
    mgr, store, cache = make_mgr(**kwargs)
    conn = mgr._connections["srv"]
    conn.config.max_result_chars = budget
    conn.tools = [SimpleNamespace(name="tool", annotations=None, output_schema=schema)]
    mgr._note_tool_listing(conn.config.prefix, conn.tools)  # as connect does
    return mgr, store, cache


def _listing(schema) -> SimpleNamespace:
    """A ``list_tools`` result advertising ``tool`` under ``schema``."""
    return SimpleNamespace(
        tools=[SimpleNamespace(name="tool", annotations=None, output_schema=schema)]
    )


def _sdk_result(text: str = _LONG_BODY, *, structured=None, blocks=None):
    return _result(
        text,
        blocks=blocks,
        structured={"result": text} if structured is None else structured,
    )


class _AppendingEngine:
    """Puts a memory block after the response text, as ``append`` mode does."""

    observability = None
    injection_mode = "append"

    async def surface(self, *, response_text: str, **_kwargs) -> str:
        return f"{response_text}\n\n{_MEMORY_BLOCK}"


class _GatedEngine:
    """Holds the call after its upstream fetch until ``release`` is set."""

    observability = None
    injection_mode = "append"

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def surface(self, *, response_text: str, **_kwargs) -> str:
        self.entered.set()
        await self.release.wait()
        return response_text


def _replace_connection(mgr: ProxyManager, *, prefix: str) -> None:
    """Put a new connection for ``srv`` in the registry, listing ``tool``
    under the SDK's schema, as a restart with ``prefix`` would."""
    old = mgr._connections["srv"]
    cfg = old.config.model_copy(update={"prefix": prefix})
    tools = _listing(_SDK_WRAPPER_SCHEMA).tools
    mgr._connections["srv"] = UpstreamConnection(
        name="srv", config=cfg, session=old.session, tools=tools
    )
    mgr._note_tool_listing(prefix, tools)


class TestSdkTextWrapperMirror:
    @pytest.mark.parametrize(
        "strategy", [CompressionStrategy.TRUNCATE, CompressionStrategy.SELECTIVE]
    )
    async def test_compressed_text_replaces_the_full_body(self, make_mgr, strategy):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        mgr._connections["srv"].config.compression = strategy
        _set_upstream(mgr, _sdk_result())
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        delivered = res.content[0].text
        assert len(delivered) < len(_LONG_BODY)
        assert res.structured_content == {"result": delivered}

    async def test_complete_json_below_the_floor_replaces_the_full_body(self, make_mgr):
        """A strategy can shorten JSON without leaving anything out; the copy then
        holds the compact form, and the response is not cached (#1868)."""
        text = json.dumps({f"part{i}": {"body": "캐시 적중률을 비교했다. " * 40} for i in range(4)})
        mgr, _, _ = _wrapper_mgr(make_mgr, budget=3700, with_cache=True)
        mgr._connections["srv"].config.compression = CompressionStrategy.AUTO
        _set_upstream(mgr, _sdk_result(text))
        for calls in (1, 2):
            res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
            assert isinstance(res, CallToolResult)
            copy = res.structured_content["result"]
            assert copy == res.content[0].text != text
            assert json.loads(copy) == json.loads(text)
            assert mgr._connections["srv"].session.call_tool.await_count == calls

    @pytest.mark.parametrize(
        "structured",
        [
            # As long as the body, so only the equality check can keep it.
            {"result": "z" * len(_LONG_BODY)},
            {"result": _LONG_BODY, "extra": 1},
            {"result": 5},
            {"a": 1},
        ],
        ids=["other-string", "extra-key", "not-a-string", "other-key"],
    )
    async def test_anything_but_the_exact_wrapper_is_forwarded(self, make_mgr, structured):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        _set_upstream(mgr, _sdk_result(structured=structured))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)  # the text was compressed
        assert res.structured_content == structured

    async def test_two_text_blocks_are_forwarded(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        blocks = [_text_content(_LONG_BODY), _text_content("tail")]
        _set_upstream(mgr, _sdk_result(blocks=blocks, structured={"result": _LONG_BODY}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_text_beside_an_image_is_forwarded(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        blocks = [_text_content(_LONG_BODY), _image_content()]
        _set_upstream(mgr, _sdk_result(blocks=blocks, structured={"result": _LONG_BODY}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"result": _LONG_BODY}

    @pytest.mark.parametrize(
        "schema",
        [
            None,
            {
                **_SDK_WRAPPER_SCHEMA,
                "properties": {"result": {"type": "string", "minLength": 10_000}},
            },
            {
                **_SDK_WRAPPER_SCHEMA,
                "properties": {**_SDK_WRAPPER_SCHEMA["properties"], "more": {"type": "string"}},
            },
            {**_SDK_WRAPPER_SCHEMA, "additionalProperties": False},
            {**_SDK_WRAPPER_SCHEMA, "title": None},
            {
                **_SDK_WRAPPER_SCHEMA,
                "properties": {"result": {"title": 5, "type": "string"}},
            },
        ],
        ids=[
            "no-schema",
            "constrained-result",
            "extra-property",
            "extra-keyword",
            "non-string-title",
            "non-string-result-title",
        ],
    )
    async def test_a_schema_other_than_the_sdk_default_keeps_the_value(self, make_mgr, schema):
        mgr, _, _ = _wrapper_mgr(make_mgr, schema=schema)
        _set_upstream(mgr, _sdk_result())
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_an_unknown_tool_keeps_the_value(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        mgr._connections["srv"].tools = []
        _set_upstream(mgr, _sdk_result())
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_compression_none_keeps_the_value_after_a_shape_cut(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        mgr._connections["srv"].config.compression = CompressionStrategy.NONE
        mgr._config.max_upstream_chars = 5000
        _set_upstream(mgr, _sdk_result())
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)  # the SHAPE guard cut it
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_a_replacement_that_is_not_shorter_keeps_the_value(self, make_mgr):
        # Below the budget, with nothing for the cleaner to remove, the
        # delivered text is the upstream text: there is nothing to save. A
        # rewrite would carry the same value, so the cache shows whether one
        # happened — a rewritten response is never stored.
        mgr, _, cache = _wrapper_mgr(make_mgr, budget=50_000, with_cache=True)
        assert cache is not None
        body = " ".join(["word"] * 2000)
        session = _set_upstream(mgr, _sdk_result(body))
        await mgr.call_tool("srv", "tool", {"a": 1})
        res = await mgr.call_tool("srv", "tool", {"a": 1})
        assert session.call_tool.await_count == 1
        assert cache.stats()["total_entries"] == 1
        summary = mgr.tracker.get_summary()
        assert (summary["cache_misses"], summary["cache_unstorable"]) == (1, 0)
        assert isinstance(res, CallToolResult)
        assert res.content[0].text == body
        assert res.structured_content == {"result": body}

    async def test_a_text_only_cleaning_shortened_keeps_the_value(self, make_mgr):
        # Below the budget the cleaner still trims the trailing space, so the
        # delivered text is shorter than the upstream one; compression did
        # nothing, and the value stays as the upstream sent it.
        mgr, _, _ = _wrapper_mgr(make_mgr, budget=50_000)
        _set_upstream(mgr, _sdk_result())
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_a_progressive_frame_longer_than_the_body_keeps_the_value(self, make_mgr):
        # One character over the default chunk size (4000), with no boundary
        # to cut at: the first chunk plus its footer is longer than the body.
        mgr, _, _ = _wrapper_mgr(make_mgr, budget=1000)
        conn = mgr._connections["srv"]
        conn.config.compression = CompressionStrategy.PROGRESSIVE
        body = "x" * 4001
        _set_upstream(mgr, _sdk_result(body))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) > len(body)
        assert res.structured_content == {"result": body}

    async def test_a_surrogate_the_scrub_turns_into_a_match_is_not_a_match(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        text = "\ud800" + _LONG_BODY
        literal = "\\ud800" + _LONG_BODY  # what the ingest scrub writes for it
        _set_upstream(mgr, _sdk_result(text, structured={"result": literal}))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        assert res.content[0].text.startswith("\\ud800")
        assert res.structured_content == {"result": literal}

    async def test_the_same_surrogate_in_both_fields_is_a_match(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        _set_upstream(mgr, _sdk_result("\ud800" + _LONG_BODY))
        res = await mgr._call_tool_inner("srv", "tool", {}, cfg_snap=mgr._config)
        assert isinstance(res, CallToolResult)
        delivered = res.content[0].text
        assert delivered.startswith("\\ud800")
        assert len(delivered) < len(_LONG_BODY)
        assert res.structured_content == {"result": delivered}

    async def test_surfaced_memories_stay_out_of_the_value(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        mgr._surfacing_engine = _AppendingEngine()
        _set_upstream(mgr, _sdk_result())
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert isinstance(res, CallToolResult)
        delivered = res.content[0].text
        suffix = f"\n\n{_MEMORY_BLOCK}"
        assert delivered.endswith(suffix)
        assert res.structured_content == {"result": delivered[: -len(suffix)]}
        assert len(delivered) < len(_LONG_BODY)

    # The two cache tests use a budget the truncation keeps above the
    # retention floor, so the result carries no read-more key (a keyed result
    # is never cached anyway, and could not tell the two cases apart).
    async def test_a_rewritten_response_is_not_cached(self, make_mgr):
        mgr, _, cache = _wrapper_mgr(make_mgr, budget=25_000, with_cache=True)
        assert cache is not None
        session = _set_upstream(mgr, _sdk_result())
        first = await mgr.call_tool("srv", "tool", {"a": 1})
        second = await mgr.call_tool("srv", "tool", {"a": 1})
        assert session.call_tool.await_count == 2
        assert cache.stats()["total_entries"] == 0
        summary = mgr.tracker.get_summary()
        assert (summary["cache_misses"], summary["cache_unstorable"]) == (2, 2)
        for res in (first, second):
            assert isinstance(res, CallToolResult)
            assert len(res.content[0].text) < len(_LONG_BODY)
            assert res.structured_content == {"result": res.content[0].text}

    async def test_a_kept_copy_of_a_shortened_text_is_not_cached(self, make_mgr):
        # Under a schema the rewrite leaves alone the full copy is kept. A hit
        # never re-checks the schema, so the copy is not stored either.
        mgr, _, cache = _wrapper_mgr(make_mgr, schema=None, budget=25_000, with_cache=True)
        assert cache is not None
        session = _set_upstream(mgr, _sdk_result())
        for _ in range(2):
            kept = await mgr.call_tool("srv", "tool", {"a": 1})
            assert isinstance(kept, CallToolResult)
            assert len(kept.content[0].text) < len(_LONG_BODY)
            assert kept.structured_content == {"result": _LONG_BODY}
        assert session.call_tool.await_count == 2
        assert cache.stats()["total_entries"] == 0
        summary = mgr.tracker.get_summary()
        assert (summary["cache_misses"], summary["cache_unstorable"]) == (2, 2)

    async def test_a_copy_of_an_unshortened_text_is_still_cached(self, make_mgr):
        # The control for the test above: a wrapper response that fits the
        # budget is not shortened, keeps its copy, and is stored as before.
        short = "a short answer"
        mgr, _, cache = _wrapper_mgr(make_mgr, budget=25_000, with_cache=True)
        assert cache is not None
        session = _set_upstream(mgr, _sdk_result(short))
        await mgr.call_tool("srv", "tool", {"a": 1})
        hit = await mgr.call_tool("srv", "tool", {"a": 1})
        assert session.call_tool.await_count == 1
        assert cache.stats()["total_entries"] == 1
        assert isinstance(hit, CallToolResult)
        assert hit.structured_content == {"result": short}

    @pytest.mark.parametrize(
        ("dispatched", "listings", "in_flight"),
        [
            (_CONSTRAINED_SCHEMA, [_SDK_WRAPPER_SCHEMA], False),
            (None, [_SDK_WRAPPER_SCHEMA], False),
            (_CONSTRAINED_SCHEMA, [_SDK_WRAPPER_SCHEMA], True),
            (_SDK_WRAPPER_SCHEMA, [_CONSTRAINED_SCHEMA], True),
            (_SDK_WRAPPER_SCHEMA, [_CONSTRAINED_SCHEMA, _SDK_WRAPPER_SCHEMA], False),
            (_SDK_WRAPPER_SCHEMA, [_CONSTRAINED_SCHEMA, _SDK_WRAPPER_SCHEMA], True),
        ],
        ids=[
            "gained-before-the-call",
            "gained-from-no-schema",
            "gained-in-flight",
            "lost-in-flight",
            "changed-and-restored",
            "changed-and-restored-in-flight",
        ],
    )
    async def test_a_tool_once_listed_under_another_schema_keeps_the_value(
        self, make_mgr, dispatched, listings, in_flight
    ):
        # A client validates against whichever listing it holds, which may be
        # any listing STM advertised, so a tool that any listing gave another
        # schema keeps the upstream value: even once the SDK's schema is back,
        # and whether the refreshes land before or during the call.
        mgr, _, cache = _wrapper_mgr(make_mgr, schema=dispatched, budget=25_000, with_cache=True)
        assert cache is not None
        session = mgr._connections["srv"].session
        session.list_tools = AsyncMock(side_effect=[_listing(s) for s in listings])

        async def refresh_all() -> None:
            for _ in listings:
                await mgr._refresh_server_tools("srv")

        async def answer(*_args, **_kwargs):
            if in_flight:
                await refresh_all()
            return _sdk_result()

        if not in_flight:
            await refresh_all()
        session.call_tool = AsyncMock(side_effect=answer)
        res = await mgr.call_tool("srv", "tool", {"a": 1})
        assert session.list_tools.await_count == len(listings)
        assert mgr._tool_output_schema("srv", "tool") == listings[-1]
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}
        assert cache.stats()["total_entries"] == 0

    async def test_a_refresh_that_keeps_the_sdk_schema_keeps_the_rewrite(self, make_mgr):
        # The control for the test above: listings that only ever give the
        # SDK's schema leave the rewrite on.
        mgr, _, _ = _wrapper_mgr(make_mgr, budget=25_000)
        session = mgr._connections["srv"].session
        session.list_tools = AsyncMock(return_value=_listing(_SDK_WRAPPER_SCHEMA))
        await mgr._refresh_server_tools("srv")
        session.call_tool = AsyncMock(return_value=_sdk_result())
        res = await mgr.call_tool("srv", "tool", {"a": 1})
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": res.content[0].text}

    @pytest.mark.parametrize("path", ["connect", "reconnect"])
    async def test_a_connect_or_reconnect_listing_is_recorded(self, make_mgr, path):
        # The other two doors that install a listing: one that gives another
        # schema keeps the value even after a refresh restores the SDK's.
        mgr, _, _ = _wrapper_mgr(make_mgr, budget=25_000)
        cfg = mgr._connections["srv"].config
        new_session = AsyncMock()
        new_session.list_tools = AsyncMock(return_value=_listing(_SDK_WRAPPER_SCHEMA))

        async def establish(_name, _cfg):
            return new_session, None, _listing(_CONSTRAINED_SCHEMA).tools

        mgr._establish_connection = establish  # type: ignore[method-assign]
        async with contextlib.AsyncExitStack() as stack:
            mgr._stack = stack
            if path == "connect":
                await mgr._connect_server("srv", cfg)
            else:
                await mgr._reconnect_server("srv", cfg)
            assert mgr._connections["srv"].session is new_session
            await mgr._refresh_server_tools("srv")
            assert mgr._tool_output_schema("srv", "tool") == _SDK_WRAPPER_SCHEMA
            new_session.call_tool = AsyncMock(return_value=_sdk_result())
            res = await mgr.call_tool("srv", "tool", {"a": 1})
            mgr._stack = None
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_the_record_outlives_stop(self, make_mgr):
        # A client keeps the listing it was given across a stop()/start() of
        # the manager, so the record does too.
        mgr, _, _ = _wrapper_mgr(make_mgr, schema=_CONSTRAINED_SCHEMA, budget=25_000)
        cfg = mgr._connections["srv"].config
        await mgr.stop()
        assert mgr._connections == {}
        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=_sdk_result())
        tools = _listing(_SDK_WRAPPER_SCHEMA).tools
        mgr._connections["srv"] = UpstreamConnection(
            name="srv", config=cfg, session=session, tools=tools
        )
        mgr._note_tool_listing(cfg.prefix, tools)
        res = await mgr.call_tool("srv", "tool", {"a": 1})
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_the_record_follows_the_client_visible_name(self, make_mgr):
        # ``test`` + ``a__b`` and ``test__a`` + ``b`` both reach the client as
        # ``test__a__b``. A client holding the first tool's listing validates
        # the second tool's result against it.
        mgr, _, _ = _wrapper_mgr(make_mgr, budget=25_000)
        cfg = mgr._connections["srv"].config
        mgr._note_tool_listing(
            cfg.prefix,
            [SimpleNamespace(name="a__b", annotations=None, output_schema=_CONSTRAINED_SCHEMA)],
        )
        other_cfg = cfg.model_copy(update={"prefix": "test__a"})
        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=_sdk_result())
        tools = [SimpleNamespace(name="b", annotations=None, output_schema=_SDK_WRAPPER_SCHEMA)]
        mgr._connections["other"] = UpstreamConnection(
            name="other", config=other_cfg, session=session, tools=tools
        )
        mgr._note_tool_listing(other_cfg.prefix, tools)
        assert not mgr._sdk_rewrite_allowed("other", "b")
        assert mgr._sdk_rewrite_allowed("srv", "tool")

    # #1766: a call keeps the name and connection it was dispatched on. The
    # replacement is an assignment during the pause, as a completed
    # stop()/start() leaves the registry; a real stop() would close stores the
    # paused call still uses.
    async def test_a_renamed_prefix_keeps_the_dispatched_name(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr, schema=_CONSTRAINED_SCHEMA)
        _set_upstream(mgr, _sdk_result())
        engine = _GatedEngine()
        mgr._surfacing_engine = engine
        call = asyncio.create_task(mgr.call_tool("srv", "tool", {"q": 1}))
        await asyncio.wait_for(engine.entered.wait(), 5)
        _replace_connection(mgr, prefix="renamed")
        engine.release.set()
        res = await asyncio.wait_for(call, 5)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_a_replaced_connection_keeps_the_upstream_value(self, make_mgr):
        # The SDK's schema under one prefix throughout, so no name is tainted:
        # only the connection identity can keep the value.
        mgr, _, _ = _wrapper_mgr(make_mgr)
        _set_upstream(mgr, _sdk_result())
        engine = _GatedEngine()
        mgr._surfacing_engine = engine
        call = asyncio.create_task(mgr.call_tool("srv", "tool", {"q": 1}))
        await asyncio.wait_for(engine.entered.wait(), 5)
        _replace_connection(mgr, prefix=mgr._connections["srv"].config.prefix)
        engine.release.set()
        res = await asyncio.wait_for(call, 5)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_a_call_queued_on_the_cache_lock_keeps_the_dispatched_name(self, make_mgr):
        # The pin is taken in call_tool: a restart can land while an eligible
        # miss waits on the per-key lock, before _call_tool_inner runs.
        mgr, _, _ = _wrapper_mgr(make_mgr, schema=_CONSTRAINED_SCHEMA, with_cache=True)
        assert mgr._cache is not None
        _set_upstream(mgr, _sdk_result())
        fp = mgr._cache_key_fingerprint("srv", "tool", cfg_snap=mgr._config)
        key = mgr._cache.key_for("srv", "tool", {"a": 1}, config_fingerprint=fp)
        async with mgr._key_locks.hold(key):
            call = asyncio.create_task(mgr.call_tool("srv", "tool", {"a": 1}))
            for _ in range(1000):
                if mgr._key_locks.total_refs() == 2:
                    break
                await asyncio.sleep(0)
            # One key, two references: the call waits behind us on our key.
            assert len(mgr._key_locks) == 1
            assert mgr._key_locks.total_refs() == 2
            _replace_connection(mgr, prefix="renamed")
        res = await asyncio.wait_for(call, 5)
        assert isinstance(res, CallToolResult)
        assert len(res.content[0].text) < len(_LONG_BODY)
        assert res.structured_content == {"result": _LONG_BODY}

    async def test_an_unreplaced_connection_is_still_rewritten(self, make_mgr):
        mgr, _, _ = _wrapper_mgr(make_mgr)
        _set_upstream(mgr, _sdk_result())
        engine = _GatedEngine()
        mgr._surfacing_engine = engine
        call = asyncio.create_task(mgr.call_tool("srv", "tool", {"q": 1}))
        await asyncio.wait_for(engine.entered.wait(), 5)
        engine.release.set()
        res = await asyncio.wait_for(call, 5)
        assert isinstance(res, CallToolResult)
        delivered = res.content[0].text
        assert len(delivered) < len(_LONG_BODY)
        assert res.structured_content == {"result": delivered}

    def test_the_pin_decides_name_and_connection(self, make_mgr):
        from memtomem_stm.proxy.manager import _SdkRewritePin

        mgr, _, _ = _wrapper_mgr(make_mgr)
        conn = mgr._connections["srv"]
        mgr._note_tool_listing(
            "old",
            [SimpleNamespace(name="tool", annotations=None, output_schema=_CONSTRAINED_SCHEMA)],
        )
        assert mgr._sdk_rewrite_allowed("srv", "tool")
        assert mgr._sdk_rewrite_allowed(
            "srv", "tool", pinned=_SdkRewritePin(conn=conn, name="test__tool")
        )
        assert not mgr._sdk_rewrite_allowed(
            "srv", "tool", pinned=_SdkRewritePin(conn=conn, name="old__tool")
        )
        stale = UpstreamConnection(name="srv", config=conn.config, session=AsyncMock(), tools=[])
        assert not mgr._sdk_rewrite_allowed(
            "srv", "tool", pinned=_SdkRewritePin(conn=stale, name="test__tool")
        )

    def test_past_the_cap_the_rewrite_is_off_for_every_tool(self, make_mgr, monkeypatch):
        import memtomem_stm.proxy.manager as manager_mod

        monkeypatch.setattr(manager_mod, "_SDK_SCHEMA_TAINT_CAP", 2)
        mgr, _, _ = _wrapper_mgr(make_mgr)
        prefix = mgr._connections["srv"].config.prefix
        others = [SimpleNamespace(name=f"t{i}", output_schema=None) for i in range(2)]
        mgr._note_tool_listing(prefix, others)
        assert mgr._sdk_rewrite_allowed("srv", "tool")
        # A name already recorded is not a new one, even at the cap.
        mgr._note_tool_listing(prefix, others)
        assert mgr._sdk_rewrite_allowed("srv", "tool")
        mgr._note_tool_listing(prefix, [SimpleNamespace(name="t2", output_schema=None)])
        assert mgr._sdk_schema_tainted == set()
        assert not mgr._sdk_rewrite_allowed("srv", "tool")

    async def test_a_rewritten_response_drops_a_stale_row_when_cache_is_off(self, make_mgr):
        mgr, _, cache = _wrapper_mgr(make_mgr, with_cache=True)
        assert cache is not None
        fp = mgr._cache_key_fingerprint("srv", "tool", cfg_snap=mgr._config)
        cache.set("srv", "tool", {"a": 1}, "stale text", ttl_seconds=60.0, config_fingerprint=fp)
        assert cache.stats()["total_entries"] == 1
        mgr._config.cache.default_ttl_seconds = 0
        _set_upstream(mgr, _sdk_result())
        res = await mgr.call_tool("srv", "tool", {"a": 1})
        assert isinstance(res, CallToolResult)
        assert res.structured_content == {"result": res.content[0].text}
        assert cache.stats()["total_entries"] == 0
        # A disabled cache is neither looked up nor refused: no miss to count.
        summary = mgr.tracker.get_summary()
        assert (summary["cache_misses"], summary["cache_unstorable"]) == (0, 0)

    async def test_a_real_client_accepts_the_rewritten_value(self, make_mgr):
        """The SDK client validates ``structuredContent`` against the schema
        STM advertises (dropping the wrapper fails that check); a shortened
        value of the same shape passes it."""
        from mcp import ClientSession
        from mcp.client._memory import InMemoryTransport
        from mcp.server.mcpserver import MCPServer

        from memtomem_stm.proxy._fastmcp_compat import register_proxy_tool, to_call_tool_result
        from memtomem_stm.proxy.manager import ProxyToolInfo

        mgr, _, _ = _wrapper_mgr(make_mgr)
        _set_upstream(mgr, _sdk_result())

        async def handler(proxied_arguments: dict[str, object]) -> CallToolResult:
            return to_call_tool_result(await mgr.call_tool("srv", "tool", proxied_arguments))

        server = MCPServer("wire-test")
        register_proxy_tool(
            server,
            handler,
            ProxyToolInfo(
                prefixed_name="srv__tool",
                description="desc",
                input_schema={"type": "object", "properties": {}},
                server="srv",
                original_name="tool",
                output_schema=_SDK_WRAPPER_SCHEMA,
            ),
        )
        async with InMemoryTransport(server) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                listed = await session.list_tools()
                (tool,) = [t for t in listed.tools if t.name == "srv__tool"]
                assert tool.output_schema == _SDK_WRAPPER_SCHEMA
                result = await session.call_tool("srv__tool", {})

        assert result.is_error is not True
        delivered = result.content[0].text
        assert len(delivered) < len(_LONG_BODY)
        assert result.structured_content == {"result": delivered}

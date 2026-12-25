"""Tests for tool metadata optimization (Phase 2 of gateway improvements)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from memtomem_stm.proxy.config import (
    DEFAULT_DESCRIPTION_CHARS,
    MIN_DESCRIPTION_CHARS,
    CompressionStrategy,
    HybridConfig,
    ProxyConfig,
    TailMode,
    ToolOverrideConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.proxy.tool_metadata import (
    RECOVERY_SUFFIX,
    PROXIED_PREFIX,
    DescriptionBudget,
    advertised_source_text,
    compose_description,
    convention_suffix,
    truncate_description,
)

SELECTIVE_SUFFIX = " | TOC response: use stm_proxy_select_chunks"


# ── _truncate_description ────────────────────────────────────────────────


class TestTruncateDescription:
    def test_empty_string(self):
        assert ProxyManager._truncate_description("", 100) == ""

    def test_under_limit(self):
        assert ProxyManager._truncate_description("Short desc.", 100) == "Short desc."

    def test_at_limit(self):
        text = "x" * 200
        assert ProxyManager._truncate_description(text, 200) == text

    def test_sentence_boundary(self):
        text = "First sentence. Second sentence. Third sentence that is long."
        result = ProxyManager._truncate_description(text, 35)
        assert result == "First sentence. Second sentence."

    def test_word_boundary_fallback(self):
        text = "one two three four five six seven eight nine ten"
        result = ProxyManager._truncate_description(text, 25)
        assert result.endswith("...")
        # The ellipsis is inside the budget, not added on top of it (#893).
        assert len(result) <= 25

    def test_no_space_fallback(self):
        text = "a" * 300
        result = ProxyManager._truncate_description(text, 100)
        assert result == "a" * 97 + "..."
        assert len(result) == 100

    def test_question_mark_boundary(self):
        """A boundary that keeps only 65% of the budget no longer wins.

        Re-pinned for #1016: the sentence branch used to accept any boundary
        past a third of the budget, so this returned an unmarked 13 characters
        of a 20-character budget. It now falls through to the word-boundary
        branch, which keeps more and marks the cut."""
        text = "What is this? This is a tool. It does things."
        result = ProxyManager._truncate_description(text, 20)
        assert result == "What is this?..."

    def test_budget_too_small_for_an_ellipsis(self):
        """Under four chars there is no room for text plus ``...``, so the
        result is a hard slice rather than an over-budget ellipsis (#893)."""
        for max_chars in (0, 1, 3):
            result = ProxyManager._truncate_description("hello world", max_chars)
            assert result == "hello world"[:max_chars]
            assert "..." not in result

    def test_a_far_sentence_retreat_falls_through_to_a_marked_cut(self):
        """The #1016 case: text whose tail is a bullet list has no sentence
        separator near the cap, so the last one sits far back. Accepting it
        would discard a quarter of the budget and leave nothing to show for
        it. The marked word-boundary cut is used instead."""
        prose = (
            "Runs shell-like queries over the documentation tree, "
            "returning file contents and search results. "
            "Every call is stateless and starts from the root. "
        )
        text = prose + "\n".join(f"- command {i} <path>" for i in range(12))
        budget = 200
        # Preconditions that make this the #1016 shape rather than a tautology:
        # a sentence boundary exists inside the budget, and it is the last one.
        assert text[:budget].rfind(". ") == len(prose) - 2
        assert len(prose) - 1 < budget

        result = ProxyManager._truncate_description(text, budget)

        assert len(result) <= budget
        assert result.endswith("...")
        assert len(result) >= (budget * 90) // 100

    def test_a_sentence_cut_that_costs_almost_nothing_stays_unmarked(self):
        """The other side of the same threshold: a boundary that keeps at
        least 90% of the budget is still preferred, and still appends
        nothing, because it costs the budget almost nothing (#1016)."""
        text = "First sentence. Second sentence. Third sentence that is long."
        result = ProxyManager._truncate_description(text, 35)
        assert result == "First sentence. Second sentence."
        assert not result.endswith("...")
        assert len(result) >= (35 * 90) // 100

    def test_the_latest_boundary_wins_over_terminator_order(self):
        """The boundary is chosen by position, not by which terminator the
        implementation happens to check first (#1016). Both boundaries here
        clear the retention floor; the later one keeps seven more characters."""
        text = "a" * 90 + ". " + "b" * 5 + "? " + "c" * 20
        result = ProxyManager._truncate_description(text, 100)
        assert result.endswith("?")
        assert len(result) == 98

    def test_an_unmarked_cut_keeps_nine_tenths_of_the_budget(self):
        """The guarantee the reference documents (#1016): text shortened
        without an ellipsis kept at least 90% of the budget, so an unmarked
        description is never a drastic retreat. A cut that gives up more than
        that carries the ellipsis instead. Text beyond the budget is a
        different question, and this says nothing about it.

        The budgets are chosen so the guarantee is actually exercised rather
        than skipped past: several pairs below produce an accepted, unmarked
        sentence cut, and ``asserted`` fails the test if a future change makes
        every pair fall into one of the two exempt shapes."""
        texts = [
            "First sentence. Second sentence. Third sentence that runs long.",
            "What is this? This is a tool. It does things and more things.",
            "Prose leading in. Then a list with no terminator:\n"
            + "\n".join(f"- item {i}" for i in range(20)),
            "one two three four five six seven eight nine ten eleven twelve",
            "no-spaces-at-all-in-this-quite-long-hyphenated-description-here",
            "a" * 300,
        ]
        asserted = 0
        for max_chars in (4, 10, 16, 18, 25, 30, 35, 100, 250):
            for text in texts:
                result = ProxyManager._truncate_description(text, max_chars)
                if len(result) == len(text) or result.endswith("..."):
                    continue
                asserted += 1
                # Exact, not floor-rounded: the code rounds the floor up, and a
                # floor-rounded comparison here would accept 88.6% at cap 35.
                assert len(result) * 100 >= max_chars * 90, (max_chars, result)
        assert asserted >= 4, f"guarantee never exercised ({asserted} unmarked cuts)"

    def test_negative_budget_yields_empty(self):
        """A negative budget must not slice from the end of the string."""
        assert ProxyManager._truncate_description("hello world", -5) == ""

    def test_never_exceeds_budget(self):
        """The cap holds for every input shape and every branch (#893)."""
        texts = [
            "one two three four five six seven eight nine ten eleven twelve",
            "a" * 300,
            "First sentence. Second sentence. Third sentence that runs long.",
            "What is this? This is a tool. It does things and more things.",
            "no-spaces-at-all-in-this-quite-long-hyphenated-description-here",
        ]
        for max_chars in (4, 10, 25, 100):
            for text in texts:
                result = ProxyManager._truncate_description(text, max_chars)
                assert len(result) <= max_chars, (max_chars, text, result)


# ── _distill_schema ──────────────────────────────────────────────────────


class TestDistillSchema:
    def test_no_strip(self):
        schema = {"type": "object", "description": "A schema"}
        result = ProxyManager._distill_schema(schema, strip_descriptions=False)
        assert result == schema  # unchanged

    def test_strip_top_level_description(self):
        schema = {"type": "object", "description": "Remove me"}
        result = ProxyManager._distill_schema(schema, strip_descriptions=True)
        assert "description" not in result
        assert result["type"] == "object"

    def test_strip_nested_descriptions(self):
        schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The name"},
                "age": {"type": "integer", "description": "The age"},
            },
        }
        result = ProxyManager._distill_schema(schema, strip_descriptions=True)
        assert "description" not in result["properties"]["name"]
        assert "description" not in result["properties"]["age"]
        assert result["properties"]["name"]["type"] == "string"

    def test_strip_examples(self):
        schema = {
            "type": "object",
            "examples": [{"name": "foo"}],
            "properties": {"x": {"type": "string", "examples": ["a", "b"]}},
        }
        result = ProxyManager._distill_schema(schema, strip_descriptions=True)
        assert "examples" not in result
        assert "examples" not in result["properties"]["x"]

    def test_preserves_non_description_keys(self):
        schema = {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "enum": ["a", "b"]},
            },
        }
        result = ProxyManager._distill_schema(schema, strip_descriptions=True)
        assert result["required"] == ["name"]
        assert result["properties"]["name"]["enum"] == ["a", "b"]

    def test_list_of_schemas(self):
        schema = {
            "oneOf": [
                {"type": "string", "description": "A string"},
                {"type": "integer", "description": "An int"},
            ],
        }
        result = ProxyManager._distill_schema(schema, strip_descriptions=True)
        assert len(result["oneOf"]) == 2
        assert "description" not in result["oneOf"][0]
        assert "description" not in result["oneOf"][1]


# ── get_proxy_tools integration ──────────────────────────────────────────


def _fake_tool(name: str, description: str = "", schema: dict | None = None):
    return SimpleNamespace(
        name=name,
        description=description,
        input_schema=schema or {"type": "object"},
        annotations=None,
    )


def _make_manager_with_tools(
    tools: list,
    tool_overrides: dict | None = None,
    max_description_chars: int = 200,
    strip_schema_descriptions: bool = False,
    server_max_desc: int = 200,
    server_strip: bool = False,
    compression: CompressionStrategy | None = CompressionStrategy.AUTO,
    hybrid: HybridConfig | None = None,
    advertise_context_query: bool = False,
    default_compression: CompressionStrategy | None = None,
) -> ProxyManager:
    # ``compression=None`` leaves the per-server key OUT of ``model_fields_set``
    # — the configuration that hands resolution to the global default (#924) —
    # as distinct from an operator explicitly typing ``compression: auto``.
    server_kwargs: dict = {
        "prefix": "test",
        "tool_overrides": tool_overrides or {},
        "max_description_chars": server_max_desc,
        "strip_schema_descriptions": server_strip,
        "hybrid": hybrid,
    }
    if compression is not None:
        server_kwargs["compression"] = compression
    server_cfg = UpstreamServerConfig(**server_kwargs)
    proxy_kwargs: dict = {
        "config_path": Path("/tmp/proxy.json"),
        "upstream_servers": {"srv": server_cfg},
        "max_description_chars": max_description_chars,
        "strip_schema_descriptions": strip_schema_descriptions,
        "advertise_context_query": advertise_context_query,
    }
    if default_compression is not None:
        proxy_kwargs["default_compression"] = default_compression
    proxy_cfg = ProxyConfig(**proxy_kwargs)
    mgr = ProxyManager(proxy_cfg, TokenTracker())
    conn = UpstreamConnection(
        name="srv",
        config=server_cfg,
        session=AsyncMock(),
        tools=tools,
    )
    mgr._connections["srv"] = conn
    return mgr


class TestGetProxyToolsFiltering:
    def test_hidden_tool_excluded(self):
        tools = [_fake_tool("visible"), _fake_tool("secret")]
        mgr = _make_manager_with_tools(
            tools,
            tool_overrides={"secret": ToolOverrideConfig(hidden=True)},
        )
        proxy_tools = mgr.get_proxy_tools()
        names = [t.original_name for t in proxy_tools]
        assert "visible" in names
        assert "secret" not in names

    def test_all_tools_visible_by_default(self):
        tools = [_fake_tool("a"), _fake_tool("b"), _fake_tool("c")]
        mgr = _make_manager_with_tools(tools)
        assert len(mgr.get_proxy_tools()) == 3


class TestGetProxyToolsDescription:
    def test_description_truncated(self):
        long_desc = "This is a very detailed description. " * 20
        tools = [_fake_tool("tool", description=long_desc)]
        mgr = _make_manager_with_tools(tools, max_description_chars=50)
        proxy_tools = mgr.get_proxy_tools()
        # The budget the manager hands the client reserves the registration
        # prefix, so what it stores is the cap minus that prefix (#893).
        assert len(proxy_tools[0].description) <= 50 - len(PROXIED_PREFIX)

    def test_description_override(self):
        tools = [_fake_tool("tool", description="Original long description.")]
        mgr = _make_manager_with_tools(
            tools,
            tool_overrides={"tool": ToolOverrideConfig(description_override="Custom desc.")},
        )
        proxy_tools = mgr.get_proxy_tools()
        assert proxy_tools[0].description == "Custom desc."

    def test_server_max_desc_used(self):
        long_desc = "x" * 500
        tools = [_fake_tool("tool", description=long_desc)]
        mgr = _make_manager_with_tools(tools, server_max_desc=100, max_description_chars=300)
        proxy_tools = mgr.get_proxy_tools()
        # min(server=100, global=300) = 100
        assert len(proxy_tools[0].description) <= 100 - len(PROXIED_PREFIX)

    def test_global_max_desc_used_when_it_is_the_stricter(self):
        """The other direction of the ``min`` composition (#893)."""
        tools = [_fake_tool("tool", description="x" * 500)]
        mgr = _make_manager_with_tools(tools, server_max_desc=300, max_description_chars=100)
        assert len(mgr.get_proxy_tools()[0].description) <= 100 - len(PROXIED_PREFIX)

    def test_raising_only_the_global_does_not_widen_the_server_budget(self):
        """``min`` composition, not override: the stricter side still binds."""
        tools = [_fake_tool("tool", description="x" * 500)]
        tight = _make_manager_with_tools(tools, server_max_desc=100, max_description_chars=100)
        raised = _make_manager_with_tools(tools, server_max_desc=100, max_description_chars=500)
        assert (
            len(raised.get_proxy_tools()[0].description)
            == len(tight.get_proxy_tools()[0].description)
            <= 100 - len(PROXIED_PREFIX)
        )


class TestGetProxyToolsSchema:
    def test_context_query_not_advertised_by_default(self):
        mgr = _make_manager_with_tools([_fake_tool("tool")])
        assert "_context_query" not in mgr.get_proxy_tools()[0].input_schema.get("properties", {})

    def test_context_query_advertised_when_opted_in_without_mutating_upstream(self):
        schema = {
            "type": "object",
            "properties": {"q": {"type": "string"}},
            "additionalProperties": False,
        }
        mgr = _make_manager_with_tools(
            [_fake_tool("tool", schema=schema)], advertise_context_query=True
        )
        exposed = mgr.get_proxy_tools()[0].input_schema
        assert exposed["properties"]["_context_query"]["type"] == "string"
        assert exposed["additionalProperties"] is False
        assert "_context_query" not in schema["properties"]

    def test_existing_context_query_contract_is_preserved(self):
        existing = {"type": "integer", "description": "upstream owns this"}
        schema = {"type": "object", "properties": {"_context_query": existing}}
        mgr = _make_manager_with_tools(
            [_fake_tool("tool", schema=schema)], advertise_context_query=True
        )
        assert mgr.get_proxy_tools()[0].input_schema["properties"]["_context_query"] == existing

    def test_schema_distilled_global(self):
        schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The name"},
            },
        }
        tools = [_fake_tool("tool", schema=schema)]
        mgr = _make_manager_with_tools(tools, strip_schema_descriptions=True)
        proxy_tools = mgr.get_proxy_tools()
        assert "description" not in proxy_tools[0].input_schema["properties"]["name"]

    def test_schema_distilled_server(self):
        schema = {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "Query"},
            },
        }
        tools = [_fake_tool("tool", schema=schema)]
        mgr = _make_manager_with_tools(tools, server_strip=True)
        proxy_tools = mgr.get_proxy_tools()
        assert "description" not in proxy_tools[0].input_schema["properties"]["q"]

    def test_schema_not_distilled_by_default(self):
        schema = {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "Query"},
            },
        }
        tools = [_fake_tool("tool", schema=schema)]
        mgr = _make_manager_with_tools(tools)
        proxy_tools = mgr.get_proxy_tools()
        assert proxy_tools[0].input_schema["properties"]["q"]["description"] == "Query"


class TestGetProxyToolsDisplayMetadata:
    """Top-level ``Tool.title`` and ``Tool.icons`` reach the advertisement
    record UNTAGGED (#895).

    Registration applies the ``[server]`` tag, and the credential scan reads
    it back through the same function, so storing a pre-tagged value here
    would tag it twice on one path or leave the two paths disagreeing.
    """

    def test_title_and_icons_are_carried_from_the_upstream_tool(self):
        from mcp.types import Icon

        icons = [Icon(src="https://example.test/icon.svg")]
        tool = _fake_tool("tool")
        tool.title = "Close browser"
        tool.icons = icons
        info = _make_manager_with_tools([tool]).get_proxy_tools()[0]
        assert info.title == "Close browser"
        assert info.icons == icons

    def test_an_upstream_without_them_carries_none(self):
        # ``_fake_tool`` has neither attribute, which is also the shape of a
        # pre-2025-11-25 SDK's Tool model.
        info = _make_manager_with_tools([_fake_tool("tool")]).get_proxy_tools()[0]
        assert info.title is None
        assert info.icons is None


class TestTokenSavings:
    def test_50_tools_description_savings(self):
        """50 tools with 500-char descriptions → truncated to 200 saves >50%."""
        tools = [_fake_tool(f"tool_{i}", description="d" * 500) for i in range(50)]
        mgr = _make_manager_with_tools(tools, max_description_chars=200)
        proxy_tools = mgr.get_proxy_tools()
        total_chars = sum(len(t.description) for t in proxy_tools)
        original_chars = 50 * 500
        savings_pct = (1 - total_chars / original_chars) * 100
        assert savings_pct > 50


# ── Convention suffix ──────────────────────────────────────────────────


class TestConventionSuffix:
    def test_selective_suffix(self):
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.SELECTIVE)
        desc = mgr.get_proxy_tools()[0].description
        assert desc.endswith(" | TOC response: use stm_proxy_select_chunks")

    def test_progressive_suffix(self):
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.PROGRESSIVE)
        desc = mgr.get_proxy_tools()[0].description
        assert desc.endswith(" | Chunked: use stm_proxy_read_more for more")

    def test_hybrid_toc_suffix(self):
        """hybrid + default HybridConfig (tail_mode=TOC) → suffix appended."""
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.HYBRID)
        desc = mgr.get_proxy_tools()[0].description
        assert desc.endswith(" | Head+TOC: use stm_proxy_select_chunks")

    def test_hybrid_truncate_no_suffix(self):
        """hybrid + tail_mode=TRUNCATE → no suffix."""
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.HYBRID,
            hybrid=HybridConfig(tail_mode=TailMode.TRUNCATE),
        )
        desc = mgr.get_proxy_tools()[0].description
        assert "stm_proxy_select_chunks" not in desc
        assert "stm_proxy_read_more" not in desc

    def test_auto_no_suffix(self):
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.AUTO)
        desc = mgr.get_proxy_tools()[0].description
        assert desc == "Fetches a document."

    def test_none_no_suffix(self):
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.NONE)
        desc = mgr.get_proxy_tools()[0].description
        assert desc == "Fetches a document."

    def test_truncate_no_suffix(self):
        tools = [_fake_tool("t", description="Fetches a document.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.TRUNCATE)
        desc = mgr.get_proxy_tools()[0].description
        assert desc == "Fetches a document."

    def test_per_tool_override_suffix(self):
        """Server uses AUTO, but one tool overridden to selective → suffix on that tool."""
        tools = [_fake_tool("normal"), _fake_tool("special")]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.AUTO,
            tool_overrides={
                "special": ToolOverrideConfig(compression=CompressionStrategy.SELECTIVE),
            },
        )
        proxy_tools = {t.original_name: t for t in mgr.get_proxy_tools()}
        assert "stm_proxy_select_chunks" not in proxy_tools["normal"].description
        assert proxy_tools["special"].description.endswith(
            " | TOC response: use stm_proxy_select_chunks"
        )


class TestGlobalDefaultCompressionSuffix:
    """An upstream configured only by ``default_compression`` advertises the
    same suffix it would with the per-server key set (#924).

    The call path resolves compression through the global default whenever the
    operator omitted the per-server key; advertisement read ``cfg.compression``
    directly, so these configurations compressed responses while advertising
    nothing about how to retrieve the rest.
    """

    @pytest.mark.parametrize(
        "strategy,expected_suffix",
        [
            (CompressionStrategy.SELECTIVE, " | TOC response: use stm_proxy_select_chunks"),
            (CompressionStrategy.PROGRESSIVE, " | Chunked: use stm_proxy_read_more for more"),
            (CompressionStrategy.HYBRID, " | Head+TOC: use stm_proxy_select_chunks"),
        ],
    )
    def test_global_default_advertises_the_same_suffix(self, strategy, expected_suffix):
        """Global-only configuration pairs with the per-server form exactly."""
        tools = [_fake_tool("t", description="Reads a file.")]
        global_only = _make_manager_with_tools(
            tools, compression=None, default_compression=strategy
        )
        per_server = _make_manager_with_tools(tools, compression=strategy)
        advertised = global_only.get_proxy_tools()[0].description
        assert advertised.endswith(expected_suffix)
        assert advertised == per_server.get_proxy_tools()[0].description

    def test_explicit_server_auto_beats_the_global_default(self):
        """``compression: auto`` typed by the operator is a choice, not an omission.

        The call path honours it over the global default, so advertisement must
        emit no suffix — matching the response the client will actually get.
        """
        tools = [_fake_tool("t", description="Reads a file.")]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.AUTO,
            default_compression=CompressionStrategy.PROGRESSIVE,
        )
        assert mgr.get_proxy_tools()[0].description == "Reads a file."

    def test_per_tool_override_beats_the_global_default(self):
        tools = [_fake_tool("normal"), _fake_tool("special")]
        mgr = _make_manager_with_tools(
            tools,
            compression=None,
            default_compression=CompressionStrategy.PROGRESSIVE,
            tool_overrides={
                "special": ToolOverrideConfig(compression=CompressionStrategy.SELECTIVE),
            },
        )
        proxy_tools = {t.original_name: t for t in mgr.get_proxy_tools()}
        assert proxy_tools["normal"].description.endswith(
            " | Chunked: use stm_proxy_read_more for more"
        )
        assert proxy_tools["special"].description.endswith(
            " | TOC response: use stm_proxy_select_chunks"
        )

    def test_omitted_everywhere_stays_auto(self):
        """Both keys omitted → AUTO on both paths → no suffix, as before."""
        tools = [_fake_tool("t", description="Reads a file.")]
        mgr = _make_manager_with_tools(tools, compression=None)
        assert mgr.get_proxy_tools()[0].description == "Reads a file."

    def test_a_rebuild_after_hot_reload_advertises_what_calls_resolve(self):
        """A rebuild resolves the suffix live, not off the connect-time config.

        ``tools/list_changed`` re-advertises without refreshing ``conn.config``,
        so a suffix built from the connect-time server config could name a
        follow-up tool the call would never use: connect with ``compression``
        omitted, then have the operator add an explicit ``compression:
        selective`` while the global default says ``progressive``. Resolving the
        connect-time omission against the live global advertises
        ``stm_proxy_read_more`` while calls resolve ``selective``.
        """
        tools = [_fake_tool("t", description="Reads a file.")]
        mgr = _make_manager_with_tools(
            tools, compression=None, default_compression=CompressionStrategy.PROGRESSIVE
        )
        edited_server = UpstreamServerConfig(
            prefix="test", compression=CompressionStrategy.SELECTIVE
        )
        mgr._config_loader.seed(
            mgr._config.model_copy(update={"upstream_servers": {"srv": edited_server}})
        )

        advertised = mgr.get_proxy_tools()[0].description
        resolved = mgr._resolve_tool_config("srv", "t").compression

        assert resolved == CompressionStrategy.SELECTIVE
        assert advertised.endswith(SELECTIVE_SUFFIX)

    def test_a_rebuild_honours_a_hot_reloaded_per_tool_override(self):
        """The per-tool override feeding the suffix is read live too."""
        tools = [_fake_tool("t", description="Reads a file.")]
        mgr = _make_manager_with_tools(tools, compression=CompressionStrategy.PROGRESSIVE)
        edited_server = UpstreamServerConfig(
            prefix="test",
            compression=CompressionStrategy.PROGRESSIVE,
            tool_overrides={"t": ToolOverrideConfig(compression=CompressionStrategy.SELECTIVE)},
        )
        mgr._config_loader.seed(
            mgr._config.model_copy(update={"upstream_servers": {"srv": edited_server}})
        )

        assert mgr._resolve_tool_config("srv", "t").compression == CompressionStrategy.SELECTIVE
        assert mgr.get_proxy_tools()[0].description.endswith(SELECTIVE_SUFFIX)

    def test_description_override_stays_connect_time(self):
        """Only the suffix goes live — advertised TEXT keeps its lifetime.

        Guards the boundary the fix draws: a hot-reloaded
        ``description_override`` must NOT reach the client without a reconnect,
        which is what docs/configuration.md promises for advertised metadata.
        """
        tools = [_fake_tool("t", description="Reads a file.")]
        mgr = _make_manager_with_tools(tools, compression=None)
        edited_server = UpstreamServerConfig(
            prefix="test",
            tool_overrides={"t": ToolOverrideConfig(description_override="Edited after connect.")},
        )
        mgr._config_loader.seed(
            mgr._config.model_copy(update={"upstream_servers": {"srv": edited_server}})
        )

        assert mgr.get_proxy_tools()[0].description == "Reads a file."


class TestDescriptionBudget:
    """The budget arithmetic the advertisement and ``mms doctor`` share (#1015)."""

    def test_neither_level_overrides_the_other(self):
        assert DescriptionBudget(100, 4000).cap == 100
        assert DescriptionBudget(4000, 100).cap == 100
        assert DescriptionBudget(100, 100).cap == 100

    def test_binding_names_the_level_an_edit_has_to_land_on(self):
        assert DescriptionBudget(100, 4000).binding == "server"
        assert DescriptionBudget(4000, 100).binding == "global"
        # A tie is "both", because raising either one alone moves nothing.
        assert DescriptionBudget(100, 100).binding == "both"

    def test_the_prefix_comes_out_of_the_cap(self):
        assert DescriptionBudget(100, 100).total == 100 - len(PROXIED_PREFIX)

    def test_suffix_fit_boundary_matches_the_advertisement(self):
        boundary = len(SELECTIVE_SUFFIX) + len(PROXIED_PREFIX)  # 54
        assert DescriptionBudget(boundary, 9000, SELECTIVE_SUFFIX).suffix_fits
        assert not DescriptionBudget(boundary - 1, 9000, SELECTIVE_SUFFIX).suffix_fits

    def test_a_fitting_suffix_takes_its_chars_from_the_body(self):
        plain = DescriptionBudget(200, 200)
        suffixed = DescriptionBudget(200, 200, SELECTIVE_SUFFIX)
        assert plain.body == plain.total
        assert suffixed.body == suffixed.total - len(SELECTIVE_SUFFIX)
        # A suffix that cannot fit is dropped, so it costs the body nothing.
        unfit = DescriptionBudget(32, 200, SELECTIVE_SUFFIX)
        assert unfit.body == unfit.total

    def test_overflow_is_zero_exactly_at_the_body_edge(self):
        budget = DescriptionBudget(200, 200, SELECTIVE_SUFFIX)
        assert budget.overflow(budget.body) == 0
        assert budget.overflow(budget.body + 1) == 1
        assert budget.overflow(0) == 0

    def test_cap_to_fit_is_the_smallest_cap_that_loses_nothing(self):
        """At the returned cap the whole advertisement fits; one char less loses
        something.

        "Something" is deliberately either half: one char below the cap a
        zero-length source does not overflow, because what falls off is the
        suffix instead. A cap-to-fit that only counted body chars would call
        that a fit while the client loses the follow-up-tool hint.
        """
        for suffix in ("", SELECTIVE_SUFFIX):
            for chars in (0, 1, 500):
                need = DescriptionBudget(9000, 9000, suffix).cap_to_fit(chars)
                fits = DescriptionBudget(need, need, suffix)
                assert fits.overflow(chars) == 0
                assert fits.suffix_fits == bool(suffix)

                short = DescriptionBudget(need - 1, need - 1, suffix)
                assert short.overflow(chars) > 0 or (bool(suffix) and not short.suffix_fits)

    @pytest.mark.parametrize("cap", [200, 60, 54, 53, 32])
    def test_compose_agrees_with_the_advertisement(self, cap):
        """One rule, two readers: the helper must reproduce what is advertised."""
        source = "A" * 100
        mgr = _make_manager_with_tools(
            [_fake_tool("t", description=source)],
            compression=CompressionStrategy.SELECTIVE,
            max_description_chars=cap,
            server_max_desc=cap,
        )
        composed = compose_description(
            source, DescriptionBudget(cap, cap, SELECTIVE_SUFFIX).for_source(len(source))
        )
        assert composed.text == mgr.get_proxy_tools()[0].description

    def test_compose_reports_what_it_gave_up(self):
        fits = compose_description("A" * 10, DescriptionBudget(200, 200))
        assert fits.chars_cut == 0
        assert fits.suffix_dropped is False

        cut = compose_description("A" * 500, DescriptionBudget(200, 200))
        assert cut.chars_cut == 500 - len(cut.text)

        dropped = compose_description("A" * 100, DescriptionBudget(32, 200, SELECTIVE_SUFFIX))
        assert dropped.suffix_dropped is True
        assert "stm_proxy_select_chunks" not in dropped.text

    def test_an_empty_body_still_carries_the_suffix_without_a_doubled_space(self):
        boundary = len(SELECTIVE_SUFFIX) + len(PROXIED_PREFIX)
        composed = compose_description(
            "A" * 100, DescriptionBudget(boundary, 9000, SELECTIVE_SUFFIX)
        )
        assert composed.text == SELECTIVE_SUFFIX.lstrip()

    def test_source_text_precedence(self):
        assert advertised_source_text("upstream", "override", "srv__t") == "override"
        assert advertised_source_text("upstream", None, "srv__t") == "upstream"
        assert advertised_source_text("  padded  ", None, "srv__t") == "padded"
        # Whitespace is not text, so both sources fall through to the name.
        assert advertised_source_text("   ", None, "srv__t") == "srv__t"
        assert advertised_source_text("upstream", "  ", "srv__t") == "srv__t"
        assert advertised_source_text(None, None, "srv__t") == "srv__t"


class TestSuffixBudget:
    def test_suffix_within_budget(self):
        """description + suffix stays within max_description_chars."""
        long_desc = "A" * 300
        tools = [_fake_tool("t", description=long_desc)]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.SELECTIVE,
            max_description_chars=200,
        )
        desc = mgr.get_proxy_tools()[0].description
        assert len(desc) <= 200 - len(PROXIED_PREFIX)
        assert desc.endswith(SELECTIVE_SUFFIX + RECOVERY_SUFFIX)

    def test_tight_budget_keeps_the_suffix_and_starves_the_body(self):
        """The suffix is functional — it names the follow-up tool — so it wins
        over upstream text whenever it fits inside the cap (#893)."""
        tools = [_fake_tool("t", description="A" * 100)]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.SELECTIVE,
            max_description_chars=60,
        )
        desc = mgr.get_proxy_tools()[0].description
        assert desc.endswith(SELECTIVE_SUFFIX)
        assert len(desc) <= 60 - len(PROXIED_PREFIX)

    def test_budget_too_small_for_the_suffix_drops_it_whole(self):
        """A suffix that cannot fit is dropped, never truncated — a cut hint is
        incomplete, and may not name its tool at all (#893)."""
        tools = [_fake_tool("t", description="A" * 100)]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.SELECTIVE,
            max_description_chars=32,
        )
        desc = mgr.get_proxy_tools()[0].description
        # Equality, not absence of the tool name: a regression that cut the
        # suffix mid-string would still hide "stm_proxy_select_chunks" and stay
        # within budget, so only the exact no-suffix result rules it out.
        assert desc == truncate_description("A" * 100, 32 - len(PROXIED_PREFIX))
        assert len(desc) <= 32 - len(PROXIED_PREFIX)

    def test_the_suffix_fits_exactly_at_its_own_boundary(self):
        """The cap that fits the suffix and nothing else keeps it, and one
        character less drops it.

        Straddling caps alone would pass a ``<``-for-``<=`` mutation of the fit
        test; these two pin the boundary itself (#893).
        """
        boundary = len(SELECTIVE_SUFFIX) + len(PROXIED_PREFIX)  # 54
        tools = [_fake_tool("t", description="A" * 100)]

        fits = _make_manager_with_tools(
            tools, compression=CompressionStrategy.SELECTIVE, max_description_chars=boundary
        ).get_proxy_tools()[0]
        # Whole suffix, zero body — and without its leading space, which the
        # prefix's trailing one supplies once registration prepends it (#922).
        assert fits.description == SELECTIVE_SUFFIX.lstrip()

        just_short = _make_manager_with_tools(
            tools, compression=CompressionStrategy.SELECTIVE, max_description_chars=boundary - 1
        ).get_proxy_tools()[0]
        assert "stm_proxy_select_chunks" not in just_short.description

    def test_description_override_is_capped_like_upstream_text(self):
        """An explicit override is budgeted on the same path (#893)."""
        tools = [_fake_tool("t", description="short")]
        mgr = _make_manager_with_tools(
            tools,
            compression=CompressionStrategy.SELECTIVE,
            max_description_chars=60,
            tool_overrides={"t": ToolOverrideConfig(description_override="B" * 300)},
        )
        desc = mgr.get_proxy_tools()[0].description
        # The retained body must come from the override, not from the short
        # upstream text — otherwise a length-only assertion passes either way.
        body = desc[: -len(SELECTIVE_SUFFIX)]
        assert body.startswith("B")
        assert "short" not in desc
        assert len(desc) <= 60 - len(PROXIED_PREFIX)

    def test_empty_description_falls_back_to_the_prefixed_name(self):
        """An upstream that sets no description advertises its own name (#922).

        Before, nothing survived to be truncated and the client saw the bare
        ``[proxied] `` prefix once registration added it. The prefixed name is
        the only text the proxy can supply without inventing a claim about what
        the tool does, and it is what the client would have to call anyway.
        """
        bare = _make_manager_with_tools([_fake_tool("t", description="")])
        assert bare.get_proxy_tools()[0].description == "test__t"

        suffixed = _make_manager_with_tools(
            [_fake_tool("t", description="")],
            compression=CompressionStrategy.SELECTIVE,
        )
        assert suffixed.get_proxy_tools()[0].description == "test__t" + SELECTIVE_SUFFIX

    def test_whitespace_only_description_counts_as_empty(self):
        """Whitespace is not text, so it takes the fallback too (#922).

        The override case is the one worth pinning: an operator who types a
        blank ``description_override`` does not thereby silence the fallback and
        get a bare prefix back.
        """
        upstream = _make_manager_with_tools([_fake_tool("t", description="  \n ")])
        assert upstream.get_proxy_tools()[0].description == "test__t"

        overridden = _make_manager_with_tools(
            [_fake_tool("t", description="Reads a file.")],
            tool_overrides={"t": ToolOverrideConfig(description_override="   ")},
        )
        assert overridden.get_proxy_tools()[0].description == "test__t"

    def test_surrounding_whitespace_is_stripped_from_source_text(self):
        """Source text is stripped before budgeting, from either source (#922).

        Leading whitespace lands against the prefix's own trailing space, and
        trailing whitespace against the suffix's leading one.
        """
        upstream = _make_manager_with_tools([_fake_tool("t", description="  Reads a file. ")])
        assert upstream.get_proxy_tools()[0].description == "Reads a file."

        overridden = _make_manager_with_tools(
            [_fake_tool("t", description="")],
            tool_overrides={"t": ToolOverrideConfig(description_override=" Custom desc. ")},
        )
        assert overridden.get_proxy_tools()[0].description == "Custom desc."

    def test_fallback_is_budgeted_like_upstream_text(self):
        """The fallback competes for the same budget, and loses to the suffix.

        It is text like any other: truncated to what is left after the prefix
        and the suffix, never exempted from the cap (#922).
        """
        # Long enough that both caps below must truncate it, short enough that
        # the eligibility filter's own name-length rule does not withhold it.
        long_name = "a" * 20
        tools = [_fake_tool(long_name, description="")]

        suffixed = _make_manager_with_tools(
            tools, compression=CompressionStrategy.SELECTIVE, max_description_chars=60
        ).get_proxy_tools()[0]
        assert suffixed.description.endswith(SELECTIVE_SUFFIX)
        assert len(suffixed.description) <= 60 - len(PROXIED_PREFIX)
        # Equality against the same truncation upstream text would get: the
        # suffix still takes its budget first, and what is left of the name is
        # cut exactly as any text would be — six characters here.
        assert suffixed.description == (
            truncate_description(
                f"test__{long_name}", 60 - len(PROXIED_PREFIX) - len(SELECTIVE_SUFFIX)
            )
            + SELECTIVE_SUFFIX
        )

        # At the floor the suffix cannot fit and is dropped whole; the fallback
        # is then truncated exactly as upstream text would be. Equality, so a
        # regression that exempted the fallback from the cap cannot pass.
        dropped = _make_manager_with_tools(
            tools, compression=CompressionStrategy.SELECTIVE, max_description_chars=32
        ).get_proxy_tools()[0]
        assert dropped.description == truncate_description(
            f"test__{long_name}", 32 - len(PROXIED_PREFIX)
        )

    def test_empty_body_drops_the_suffix_separator(self):
        """A suffix with no body keeps one space, not two (#922).

        The suffix opens with `` | ``; the prefix registration prepends closes
        with a space. With a body between them both are needed, and with none
        the client used to see ``[proxied]  | …``. Any source text can be
        budgeted to zero this way, not just a fallback or an override: the cap
        here is the suffix's own boundary, where the suffix wins the whole
        budget and leaves nothing for the upstream text below.
        """
        boundary = len(SELECTIVE_SUFFIX) + len(PROXIED_PREFIX)  # 54
        mgr = _make_manager_with_tools(
            [_fake_tool("t", description="A" * 100)],
            compression=CompressionStrategy.SELECTIVE,
            max_description_chars=boundary,
        )
        assert mgr.get_proxy_tools()[0].description == SELECTIVE_SUFFIX.lstrip()


# ── Client-visible cap, end to end ─────────────────────────────────────


class TestClientVisibleCap:
    """``max_description_chars`` is an exact cap on what the client receives.

    The manager's own budgeting is only half the story: registration prepends
    ``[proxied] `` afterwards, so the invariant is only real when measured on
    the description a ``ClientSession`` decodes from ``tools/list`` (#893).
    """

    @pytest.mark.parametrize("cap", [32, 53, 54, 60, 200])
    @pytest.mark.parametrize(
        "compression",
        [
            CompressionStrategy.NONE,
            CompressionStrategy.SELECTIVE,
            CompressionStrategy.PROGRESSIVE,
            CompressionStrategy.HYBRID,
        ],
    )
    async def test_listed_description_never_exceeds_the_cap(self, cap, compression):
        from mcp import ClientSession
        from mcp.client._memory import InMemoryTransport
        from mcp.server.mcpserver import MCPServer

        from memtomem_stm.proxy._fastmcp_compat import register_proxy_tool

        # Four shapes, so that across the cap range every composition the
        # advertisement can produce is measured: a sentence-boundary cut, an
        # unbroken run that spends an ellipsis, an override, and an upstream
        # that supplies no description at all. Which branch a given shape takes
        # varies with the cap — that is the point of sweeping caps.
        tools = [
            _fake_tool("sentences", description="A long upstream description. " * 20),
            _fake_tool("unbroken", description="A" * 500),
            _fake_tool("overridden", description="short upstream text"),
            _fake_tool("empty", description=""),
        ]
        mgr = _make_manager_with_tools(
            tools,
            compression=compression,
            max_description_chars=cap,
            server_max_desc=cap,
            tool_overrides={"overridden": ToolOverrideConfig(description_override="B" * 300)},
        )
        server = MCPServer("description-cap-test")
        for info in mgr.get_proxy_tools():

            async def proxy_tool(proxied_arguments: dict[str, object]) -> str:
                return "ok"

            register_proxy_tool(server, proxy_tool, info)

        async with InMemoryTransport(server) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                listed = await session.list_tools()

        assert len(listed.tools) == 4
        suffix = convention_suffix(compression, None)
        for tool in listed.tools:
            assert tool.description is not None
            assert tool.description.startswith(PROXIED_PREFIX)
            assert len(tool.description) <= cap, (tool.name, tool.description)
            # No cap produces a prefix and nothing else, and none doubles the
            # space between the prefix and what follows it (#922).
            assert tool.description != PROXIED_PREFIX.rstrip()
            assert tool.description != PROXIED_PREFIX
            assert not tool.description.startswith(PROXIED_PREFIX + " ")
            if suffix and len(suffix) <= cap - len(PROXIED_PREFIX):
                # Holds in the zero-body case too: the suffix is stored without
                # its leading space, and the prefix's trailing one supplies it.
                assert tool.description.endswith((suffix, suffix + RECOVERY_SUFFIX))
            elif suffix:
                # Dropped whole: not one fragment of the suffix may survive,
                # which absence of "stm_proxy_" alone would not catch. Only the
                # one-character fragment is excluded — it is a bare space, and
                # a raw mid-word slice may legitimately end on one.
                fragments = [suffix[:n] for n in range(2, len(suffix) + 1)]
                assert not any(tool.description.endswith(f) for f in fragments)
            if tool.name.endswith("overridden"):
                # The override, not the short upstream text, supplied the body.
                assert "short upstream text" not in tool.description


# ── Config validation ──────────────────────────────────────────────────


class TestMaxDescriptionCharsValidation:
    """The cap must leave room for the fixed prefix plus real text (#893)."""

    def test_global_rejects_a_budget_below_the_floor(self):
        with pytest.raises(ValidationError):
            ProxyConfig(
                config_path=Path("/tmp/proxy.json"),
                max_description_chars=MIN_DESCRIPTION_CHARS - 1,
            )

    def test_server_rejects_a_budget_below_the_floor(self):
        with pytest.raises(ValidationError):
            UpstreamServerConfig(prefix="test", max_description_chars=MIN_DESCRIPTION_CHARS - 1)

    def test_floor_itself_is_accepted(self):
        server = UpstreamServerConfig(prefix="test", max_description_chars=MIN_DESCRIPTION_CHARS)
        proxy = ProxyConfig(
            config_path=Path("/tmp/proxy.json"), max_description_chars=MIN_DESCRIPTION_CHARS
        )
        # Assert the stored value, not the model's truthiness: a constructed
        # pydantic model is always truthy, so ``assert Model(...)`` would pass
        # even against a field that silently coerced the value away.
        assert server.max_description_chars == MIN_DESCRIPTION_CHARS
        assert proxy.max_description_chars == MIN_DESCRIPTION_CHARS

    def test_the_floor_leaves_room_for_the_prefix_and_an_ellipsis(self):
        """The floor is a usability choice, but it must at least clear the
        costs the budget charges before any upstream text survives."""
        assert MIN_DESCRIPTION_CHARS > len(PROXIED_PREFIX) + len("...")


class TestDefaultDescriptionBudget:
    """The default budget is a sanity bound above measured description lengths,
    applied at both levels and reaching the client-visible description
    (#1015)."""

    def test_both_levels_default_to_the_sanity_bound(self):
        proxy = ProxyConfig(config_path=Path("/tmp/proxy.json"))
        server = UpstreamServerConfig(prefix="test")
        assert DEFAULT_DESCRIPTION_CHARS == 4000
        assert proxy.max_description_chars == DEFAULT_DESCRIPTION_CHARS
        assert server.max_description_chars == DEFAULT_DESCRIPTION_CHARS

    def test_an_unconfigured_proxy_advertises_a_long_description_whole(self):
        """The behaviour the default change buys: text an upstream actually
        ships survives to the client. The body is ~1100 chars: past the old
        default of 200 and inside the new one, so this fails against that
        default rather than merely restating the constant above. It is also
        past a 1014-char budget, the level at which four of the eighteen
        descriptions measured for #1015 were still being cut.

        ``get_proxy_tools`` returns the budgeted BODY; registration prepends
        ``[proxied] `` afterwards, which is why the budget reserves it."""
        body = ". ".join(f"sentence {i} about the tool" for i in range(40))
        assert 200 < len(body) < DEFAULT_DESCRIPTION_CHARS - len(PROXIED_PREFIX)
        tools = [_fake_tool("t", description=body)]
        # Defaults at both levels: no ``max_description_chars`` anywhere.
        server_cfg = UpstreamServerConfig(prefix="test", compression=CompressionStrategy.NONE)
        proxy_cfg = ProxyConfig(
            config_path=Path("/tmp/proxy.json"),
            upstream_servers={"srv": server_cfg},
        )
        mgr = ProxyManager(proxy_cfg, TokenTracker())
        mgr._connections = {
            "srv": UpstreamConnection(
                name="srv", config=server_cfg, session=AsyncMock(), tools=tools
            )
        }
        desc = mgr.get_proxy_tools()[0].description
        assert desc == body

    def test_the_default_still_bounds_a_longer_upstream_text(self):
        """Raising the default is not the same as removing the cap.

        Pinned to the exact expected body, not just an upper bound: a bound
        alone passes against the old default and against an implementation
        that returns nothing at all."""
        body = "x" * (DEFAULT_DESCRIPTION_CHARS * 2)
        tools = [_fake_tool("t", description=body)]
        server_cfg = UpstreamServerConfig(prefix="test", compression=CompressionStrategy.NONE)
        proxy_cfg = ProxyConfig(
            config_path=Path("/tmp/proxy.json"),
            upstream_servers={"srv": server_cfg},
        )
        mgr = ProxyManager(proxy_cfg, TokenTracker())
        mgr._connections = {
            "srv": UpstreamConnection(
                name="srv", config=server_cfg, session=AsyncMock(), tools=tools
            )
        }
        desc = mgr.get_proxy_tools()[0].description
        budget = DEFAULT_DESCRIPTION_CHARS - len(PROXIED_PREFIX)
        # No sentence separator and no space in the body, so truncation falls
        # through to the hard slice, which spends the ellipsis from the budget.
        assert desc == "x" * (budget - 3 - len(RECOVERY_SUFFIX)) + "..." + RECOVERY_SUFFIX
        assert len(desc) == budget

    def test_one_explicit_level_now_composes_against_the_new_default(self):
        """``min(server, global)`` means a config that sets only one level is
        not insulated from the default change: the omitted level supplies the
        other operand."""
        server_cfg = UpstreamServerConfig(prefix="test", compression=CompressionStrategy.NONE)
        proxy_cfg = ProxyConfig(
            config_path=Path("/tmp/proxy.json"),
            upstream_servers={"srv": server_cfg},
            max_description_chars=1000,
        )
        # The explicit field keeps its value; the omitted one is the default.
        assert proxy_cfg.max_description_chars == 1000
        assert server_cfg.max_description_chars == DEFAULT_DESCRIPTION_CHARS
        # ...and an explicit value already below the old default is unmoved by
        # the change, since it stays the smaller operand.
        assert min(100, DEFAULT_DESCRIPTION_CHARS) == min(100, 200) == 100

        body = "y" * 2000
        mgr = ProxyManager(proxy_cfg, TokenTracker())
        mgr._connections = {
            "srv": UpstreamConnection(
                name="srv", config=server_cfg, session=AsyncMock(), tools=[_fake_tool("t", body)]
            )
        }
        # Effective budget is min(1000, 4000) = 1000, not the old min(1000, 200).
        assert len(mgr.get_proxy_tools()[0].description) == 1000 - len(PROXIED_PREFIX)

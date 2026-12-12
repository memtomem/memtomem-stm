"""Text STM adds stays out of the upstream text block's metadata (#1666).

Surfaced memories and the auto-index notice used to be written into the one
block copied from the first upstream text block, so they carried that block's
``annotations`` (``audience``, ``priority``) and block ``_meta``. When the
response is delivered as plain text they now arrive as separate plain text
blocks around the upstream block; a response whose text block has no metadata
is unchanged.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import Annotations, CallToolResult, ImageContent, TextContent

from helpers import wire_proxy_manager
from memtomem_stm.proxy.config import (
    AutoIndexConfig,
    CompressionStrategy,
    ProgressiveConfig,
    ProxyConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy import manager as _manager
from memtomem_stm.proxy.progressive import PROGRESSIVE_FOOTER_TOKEN
from memtomem_stm.surfacing.surfaced_text import SurfacedText

_ANN = Annotations(audience=["user"], priority=0.2)
_MEM = "<surfaced-memories>\n- remembered fact\n</surfaced-memories>"


class _ModeFaithfulEngine:
    """Renders like ``SurfacingFormatter.render``: block before or after the text,
    reported with the result as a ``SurfacedText``.

    The shared ``FakeSurfacingEngine`` appends whatever its mode says, so it
    cannot exercise a prepended block.
    """

    observability = None

    def __init__(self, mode: str) -> None:
        self.injection_mode = mode

    async def surface(self, *, response_text: str, **_: Any) -> str:
        if self.injection_mode == "prepend":
            return SurfacedText(response_text, before=_MEM)
        return SurfacedText(response_text, after=_MEM)


class _FormatterEngine:
    """Renders through the real ``SurfacingFormatter``, so a change to its
    placement or joiner reaches these tests instead of a copy of the rule."""

    observability = None

    def __init__(self, mode: str) -> None:
        from memtomem_stm.surfacing.config import SurfacingConfig
        from memtomem_stm.surfacing.formatter import SurfacingFormatter

        self.injection_mode = mode
        self._formatter = SurfacingFormatter(SurfacingConfig(injection_mode=mode))

    async def surface(self, *, response_text: str, **_: Any) -> str:
        chunk = SimpleNamespace(
            id="mem-1",
            content="remembered fact",
            metadata=SimpleNamespace(source_file=Path("/notes/a.md"), namespace="default"),
        )
        result = SimpleNamespace(chunk=chunk, score=0.9, score_scale=None, score_ceiling=None)
        return self._formatter.inject(response_text, [result], "query")


class _OffContractEngine:
    """Claims ``append`` but returns text that does not start with the response."""

    injection_mode = "append"
    observability = None

    async def surface(self, *, response_text: str, **_: Any) -> str:
        return f"rewritten: {response_text}"


class _RaisingEngine:
    injection_mode = "append"
    observability = None

    async def surface(self, **_: Any) -> str:
        raise RuntimeError("boom")


def _build(
    tmp_path: Path,
    *,
    compression: CompressionStrategy = CompressionStrategy.TRUNCATE,
    progressive: ProgressiveConfig | None = None,
    auto_index: AutoIndexConfig | None = None,
    index_engine: object | None = None,
    delivery_format: str | None = None,
):
    server_cfg = UpstreamServerConfig(
        prefix="test",
        compression=compression,
        max_result_chars=50_000,
        max_retries=0,
        reconnect_delay_seconds=0.0,
        progressive=progressive,
        delivery_format=delivery_format,
    )
    kwargs: dict[str, Any] = {
        "config_path": tmp_path / "proxy.json",
        "upstream_servers": {"srv": server_cfg},
    }
    if auto_index is not None:
        kwargs["auto_index"] = auto_index
    return wire_proxy_manager(
        ProxyConfig(**kwargs), server_cfg, tmp_path, index_engine=index_engine, with_cache=True
    )


@pytest.fixture
def build(tmp_path):
    opened = []

    def _factory(**kwargs):
        mgr, store, cache = _build(tmp_path, **kwargs)
        opened.append((store, cache))
        return mgr, store, cache

    yield _factory
    for store, cache in opened:
        store.close()
        if cache is not None:
            cache.close()


def _upstream(mgr, *blocks) -> AsyncMock:
    session = mgr._connections["srv"].session
    session.call_tool = AsyncMock(return_value=CallToolResult(content=list(blocks)))
    return session


def _annotated(text: str, **kw: Any) -> TextContent:
    return TextContent(type="text", text=text, annotations=_ANN, **kw)


def _shape(res) -> list[tuple[str, Any, Any, str]]:
    return [
        (b.type, getattr(b, "annotations", None), getattr(b, "meta", None), getattr(b, "text", ""))
        for b in res.content
    ]


def _index_engine():
    engine = AsyncMock()
    engine.index_file.return_value = SimpleNamespace(indexed_chunks=1, skipped_chunks=0)
    return engine


_BODY = "Plain upstream report body that the cleaner leaves exactly as it is."


# ── cold and warm, append ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("mode", ["append", "section"])
@pytest.mark.parametrize(
    ("annotations", "block_meta"),
    [(_ANN, None), (_ANN, {"chunk": 1}), (None, {"chunk": 1})],
    ids=["annotations", "annotations+meta", "meta-only"],
)
async def test_appended_memories_get_their_own_plain_block(
    build, warm, mode, annotations, block_meta
):
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine(mode)
    upstream = TextContent(type="text", text=_BODY, annotations=annotations, _meta=block_meta)
    session = _upstream(mgr, upstream)
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1  # the second call was a hit
    assert _shape(res) == [
        ("text", annotations, block_meta, _BODY),
        ("text", None, None, _MEM),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_prepended_memories_come_first_in_a_plain_block(build, warm):
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine("prepend")
    session = _upstream(mgr, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert _shape(res) == [("text", None, None, _MEM), ("text", _ANN, None, _BODY)]


# ── the boundary comes from the engine's result (#1669) ──────────────────


class _BothSidesEngine:
    """Reports text on both sides, which no single-end string split produces."""

    injection_mode = "append"
    observability = None

    async def surface(self, *, response_text: str, **_: Any) -> str:
        return SurfacedText(response_text, before="<pre>", after="<post>")


class _PlainLayoutEngine:
    """Returns the formatter's ``append`` layout as a plain ``str``."""

    injection_mode = "append"
    observability = None

    async def surface(self, *, response_text: str, **_: Any) -> str:
        return f"{response_text}\n\n{_MEM}"


class _OtherResponseEngine:
    """Reports a boundary around text that is not the response it was given."""

    injection_mode = "append"
    observability = None

    async def surface(self, *, response_text: str, **_: Any) -> str:
        return SurfacedText("other text", after=_MEM)


def _texts(res) -> list:
    return [res] if isinstance(res, str) else [b.text for b in res.content]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_both_reported_parts_get_their_own_blocks(build, warm):
    mgr, _, _ = build()
    mgr._surfacing_engine = _BothSidesEngine()
    session = _upstream(mgr, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert _shape(res) == [
        ("text", None, None, "<pre>"),
        ("text", _ANN, None, _BODY),
        ("text", None, None, "<post>"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_plain_str_in_the_formatter_layout_stays_whole(build, warm):
    # Behavior change: the layout is no longer read back from the string.
    mgr, _, _ = build()
    mgr._surfacing_engine = _PlainLayoutEngine()
    session = _upstream(mgr, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert _shape(res) == [("text", _ANN, None, f"{_BODY}\n\n{_MEM}")]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_boundary_around_other_text_stays_whole(build, warm):
    mgr, _, _ = build()
    mgr._surfacing_engine = _OtherResponseEngine()
    session = _upstream(mgr, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert _shape(res) == [("text", _ANN, None, f"other text\n\n{_MEM}")]
    assert [type(t) for t in _texts(res)] == [str]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("annotated", [False, True])
async def test_assembly_emits_plain_str_not_the_carrier(build, warm, annotated):
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    upstream = _annotated(_BODY) if annotated else TextContent(type="text", text=_BODY)
    session = _upstream(mgr, upstream)
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    texts = _texts(res)
    assert texts == ([_BODY, _MEM] if annotated else [f"{_BODY}\n\n{_MEM}"])
    assert not any(isinstance(t, SurfacedText) for t in texts)
    if not annotated:
        assert type(res) is str


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("annotated", [False, True])
async def test_whole_text_is_converted_only_when_emitted_whole(build, monkeypatch, warm, annotated):
    # Converting the carrier copies the whole response. A split emits the
    # parts, so it never needs that copy; a bare response needs it once.
    converted: list[int] = []
    real = _manager._plain_text

    def counting(value: str) -> str:
        if isinstance(value, SurfacedText):
            converted.append(len(value))
        return real(value)

    monkeypatch.setattr(_manager, "_plain_text", counting)
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    upstream = _annotated(_BODY) if annotated else TextContent(type="text", text=_BODY)
    session = _upstream(mgr, upstream)
    await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        converted.clear()
        await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert converted == ([] if annotated else [len(f"{_BODY}\n\n{_MEM}")])


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_unsplit_sdk_block_gets_plain_str(build, warm):
    # A result envelope keeps a CallToolResult while the unannotated block is
    # not split, so the joined text goes into an SDK block as one piece.
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    session = mgr._connections["srv"].session
    session.call_tool = AsyncMock(
        return_value=CallToolResult(
            content=[TextContent(type="text", text=_BODY)], _meta={"trace": "t-1"}
        )
    )
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert isinstance(res, CallToolResult)
    [block] = res.content
    assert block.text == f"{_BODY}\n\n{_MEM}"
    assert type(block.text) is str


# Each of these matches both ends of the injected string, so a split that
# read the boundary back from the string could cut in the wrong place; the
# carried parts place it exactly.
@pytest.mark.parametrize(
    ("mode", "base"),
    [("prepend", "<"), ("append", ">"), ("append", ""), ("prepend", "")],
)
def test_parts_place_ambiguous_bases_exactly(mode, base):
    if mode == "prepend":
        surfaced = SurfacedText(base, before=_MEM)
    else:
        surfaced = SurfacedText(base, after=_MEM)
    before, kept, after = _manager._stm_text_parts(surfaced, surfaced, base)  # type: ignore[misc]
    assert kept == base
    assert (before, after) == ((_MEM, "") if mode == "prepend" else ("", _MEM))


def test_parts_cases():
    base = "body"
    # nothing added
    assert _manager._stm_text_parts(base, base, base) == ("", base, "")
    # a notice in front, no memories, no engine
    assert _manager._stm_text_parts("[Indexed] x.\n\nbody", base, base) == (
        "[Indexed] x.",
        base,
        "",
    )
    # notice and appended memories
    appended = SurfacedText(base, after=_MEM)
    assert _manager._stm_text_parts(f"[Indexed] x.\n\n{appended}", appended, base) == (
        "[Indexed] x.",
        base,
        _MEM,
    )
    # notice and prepended memories share the leading part
    prepended = SurfacedText(base, before=_MEM)
    assert _manager._stm_text_parts(f"[Indexed] x.\n\n{prepended}", prepended, base) == (
        f"[Indexed] x.\n\n{_MEM}",
        base,
        "",
    )
    # surfaced text that reports no boundary: the notice is still split off,
    # the surfaced body stays one piece under the upstream block
    odd = "something else entirely"
    assert _manager._stm_text_parts(f"[Indexed] x.\n\n{odd}", odd, base) == (
        "[Indexed] x.",
        odd,
        "",
    )
    # plain text in the formatter's layout is not read back from the string
    layout = f"body\n\n{_MEM}"
    assert _manager._stm_text_parts(layout, layout, base) == ("", layout, "")
    # a carrier placed around some other text is plain text here, as a str
    other = SurfacedText("other", after=_MEM)
    parts = _manager._stm_text_parts(other, other, base)
    assert parts == ("", f"other\n\n{_MEM}", "")
    assert type(parts[1]) is str
    # final does not end with surfaced: nothing recognised
    assert _manager._stm_text_parts("unrelated", appended, base) is None


# ── auto-index notice ────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("engine", ["none", "append", "prepend", "raises", "off_contract"])
async def test_index_notice_gets_its_own_plain_block(build, background, engine):
    mgr, _, _ = build(
        auto_index=AutoIndexConfig(enabled=True, background=background, min_chars=1),
        index_engine=_index_engine(),
    )
    if engine in ("append", "prepend"):
        mgr._surfacing_engine = _ModeFaithfulEngine(engine)
    elif engine == "raises":
        mgr._surfacing_engine = _RaisingEngine()
    elif engine == "off_contract":
        mgr._surfacing_engine = _OffContractEngine()
    _upstream(mgr, _annotated(_BODY))
    try:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
    finally:
        # A background run is scheduled off the request path; stop() cancels
        # it and drains it before the fixture closes the stores.
        await mgr.stop()
    shape = _shape(res)
    notice = shape[0]
    assert notice[1:3] == (None, None)
    assert re.match(
        r"\[Index(ed|ing…)\] `srv/tool` \([^)]*\) · [^\n]*\.$", notice[3].split("\n\n")[0]
    )
    if engine == "prepend":
        # The notice and the prepended memories share the leading plain block.
        assert notice[3].endswith(f"\n\n{_MEM}")
        assert shape[1:] == [("text", _ANN, None, _BODY)]
    elif engine == "append":
        assert "\n\n" not in notice[3]
        assert shape[1:] == [("text", _ANN, None, _BODY), ("text", None, None, _MEM)]
    elif engine == "off_contract":
        # Surfaced text that reports no boundary stays whole under the
        # upstream block; the notice is still split off.
        assert "\n\n" not in notice[3]
        assert shape[1:] == [("text", _ANN, None, f"rewritten: {_BODY}")]
    else:
        assert "\n\n" not in notice[3]
        assert shape[1:] == [("text", _ANN, None, _BODY)]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("mode", ["append", "section", "prepend"])
async def test_real_formatter_output_is_split(build, warm, mode):
    mgr, _, _ = build()
    mgr._surfacing_engine = _FormatterEngine(mode)
    session = _upstream(mgr, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    shape = _shape(res)
    upstream = ("text", _ANN, None, _BODY)
    [memories] = [b for b in shape if b != upstream]
    assert shape == ([memories, upstream] if mode == "prepend" else [upstream, memories])
    assert memories[1:3] == (None, None)
    assert memories[3].startswith("<surfaced-memories>\n")
    assert memories[3].endswith("\n</surfaced-memories>")
    assert "remembered fact" in memories[3]


# ── ordering with non-text blocks; unannotated responses unchanged ───────


@pytest.mark.asyncio
async def test_non_text_block_keeps_its_place(build):
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    image = ImageContent(type="image", data="aGVsbG8=", mimeType="image/png")
    _upstream(mgr, image, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {})
    content = res if isinstance(res, list) else res.content
    assert [b.type for b in content] == ["image", "text", "text"]
    assert (content[1].annotations, content[1].text) == (_ANN, _BODY)
    assert (content[2].annotations, content[2].text) == (None, _MEM)


@pytest.mark.asyncio
async def test_unannotated_block_still_one_string(build):
    mgr, _, _ = build()
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    _upstream(mgr, TextContent(type="text", text=_BODY))
    res = await mgr.call_tool("srv", "tool", {})
    assert res == f"{_BODY}\n\n{_MEM}"


# ── progressive ──────────────────────────────────────────────────────────

_LONG = "".join(f"Line {i} of the long upstream report.\n" for i in range(400))


def mgr_cleaned(mgr, text: str) -> str:
    return mgr._clean_content(text, mgr._resolve_tool_config("srv", "tool").cleaning)


def _reassemble(mgr, first: str) -> str:
    """The source text, rebuilt from the first chunk and each continuation as
    the client receives it; every continuation must repeat the upstream block's
    annotations and nothing else."""
    from memtomem_stm.server import _continuation_result

    parts = []
    text = first
    while True:
        body, sep, footer = text.partition(PROGRESSIVE_FOOTER_TOKEN)
        parts.append(body)
        found = re.search(r'stm_proxy_read_more\(key="([^"]+)", offset=(\d+)\)', footer)
        if not sep or not found:
            return "".join(parts)
        wire = _continuation_result(mgr.read_more(found.group(1), int(found.group(2))), None)
        [block] = wire.content
        assert (block.annotations, block.meta) == (_ANN, None)
        text = block.text


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [False, True])
async def test_progressive_first_chunk_stays_in_the_upstream_block(build, indexed):
    kwargs: dict[str, Any] = {}
    if indexed:
        kwargs = {
            "auto_index": AutoIndexConfig(enabled=True, background=False, min_chars=1),
            "index_engine": _index_engine(),
        }
    mgr, _, _ = build(
        compression=CompressionStrategy.PROGRESSIVE,
        progressive=ProgressiveConfig(chunk_size=2000),
        **kwargs,
    )
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    _upstream(mgr, _annotated(_LONG))
    res = await mgr.call_tool("srv", "tool", {})
    shape = _shape(res)
    if indexed:
        assert shape[0][1:3] == (None, None) and shape[0][3].startswith("[Indexed]")
        shape = shape[1:]
    assert [s[1:3] for s in shape] == [(_ANN, None), (None, None)]
    first, memories = shape[0][3], shape[1][3]
    assert PROGRESSIVE_FOOTER_TOKEN in first
    assert memories == _MEM
    assert _reassemble(mgr, first) == mgr_cleaned(mgr, _LONG)


@pytest.mark.asyncio
async def test_progressive_surfaced_value_copies_and_keeps_offsets(build):
    """The legacy progressive path hands the formatter a ``DeliveryText``; the
    value it returns must copy and pickle like the plain ``str`` it replaced,
    and the first chunk's footer offsets must still reassemble the source."""
    import copy
    import pickle

    from memtomem_stm.proxy.delivery import DeliveryText

    class _Recording(_FormatterEngine):
        def __init__(self) -> None:
            super().__init__("append")
            self.calls: list[tuple[str, str]] = []

        async def surface(self, *, response_text: str, **kw: Any) -> str:
            out = await super().surface(response_text=response_text, **kw)
            self.calls.append((response_text, out))
            return out

    mgr, _, _ = build(
        compression=CompressionStrategy.PROGRESSIVE,
        progressive=ProgressiveConfig(chunk_size=2000),
    )
    engine = _Recording()
    mgr._surfacing_engine = engine
    _upstream(mgr, _annotated(_LONG))
    res = await mgr.call_tool("srv", "tool", {})
    [(given, out)] = engine.calls
    assert isinstance(given, DeliveryText)
    assert isinstance(out, SurfacedText)
    for copied in (copy.deepcopy(out), pickle.loads(pickle.dumps(out))):
        assert type(copied) is SurfacedText
        assert str.__str__(copied) == str.__str__(out)
        assert (copied.before, copied.response, copied.after) == (
            out.before,
            out.response,
            out.after,
        )
    first = _shape(res)[0][3]
    assert first == given
    assert _reassemble(mgr, first) == mgr_cleaned(mgr, _LONG)


@pytest.mark.asyncio
async def test_one_chunk_progressive_prepend_skipped_cold_split_warm(build):
    """The PROGRESSIVE strategy skips prepend even when the response fits one
    chunk (cold); the cached one-chunk response is surfaced like any hit
    (warm), which prepends, and that block must not carry the metadata."""
    mgr, _, _ = build(
        compression=CompressionStrategy.PROGRESSIVE,
        progressive=ProgressiveConfig(chunk_size=5000),
    )
    mgr._surfacing_engine = _ModeFaithfulEngine("prepend")
    session = _upstream(mgr, _annotated(_BODY))
    cold = await mgr.call_tool("srv", "tool", {"q": 1})
    warm = await mgr.call_tool("srv", "tool", {"q": 1})
    assert session.call_tool.await_count == 1
    assert _shape(cold) == [("text", _ANN, None, _BODY)]
    assert _shape(warm) == [("text", None, None, _MEM), ("text", _ANN, None, _BODY)]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_structured_config_plain_text_output_is_split_too(build, warm):
    """A structured-delivery tool whose response comes out as plain text (one
    progressive chunk that fits) goes through the same assembly."""
    mgr, _, _ = build(
        compression=CompressionStrategy.PROGRESSIVE,
        progressive=ProgressiveConfig(chunk_size=5000),
        delivery_format="structured",
    )
    mgr._surfacing_engine = _ModeFaithfulEngine("append")
    session = _upstream(mgr, _annotated(_BODY))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1
    assert _shape(res) == [("text", _ANN, None, _BODY), ("text", None, None, _MEM)]


# ── merged annotated blocks (#1120) ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_merged_blocks_keep_memories_in_their_own_plain_block(build, warm):
    # Two blocks sharing annotations-only metadata merge into one upstream
    # block; the memories surfaced for it still stay out of its annotations.
    mgr, _, _ = build()
    mgr._surfacing_engine = _FormatterEngine("append")
    session = _upstream(mgr, _annotated("first part."), _annotated("second part."))
    res = await mgr.call_tool("srv", "tool", {"q": 1})
    if warm:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
        assert session.call_tool.await_count == 1  # the merged response was stored
    shape = _shape(res)
    assert shape[0] == ("text", _ANN, None, "first part.\nsecond part.")
    assert len(shape) == 2
    assert shape[1][1:3] == (None, None)
    assert "remembered fact" in shape[1][3]


@pytest.mark.asyncio
async def test_merged_blocks_get_the_index_notice_in_a_plain_block(build):
    mgr, _, _ = build(
        auto_index=AutoIndexConfig(enabled=True, background=False, min_chars=1),
        index_engine=_index_engine(),
    )
    _upstream(mgr, _annotated("first part."), _annotated("second part."))
    try:
        res = await mgr.call_tool("srv", "tool", {"q": 1})
    finally:
        await mgr.stop()
    shape = _shape(res)
    assert shape[0][1:3] == (None, None)
    assert shape[0][3].startswith("[Indexed] `srv/tool`")
    assert shape[1:] == [("text", _ANN, None, "first part.\nsecond part.")]

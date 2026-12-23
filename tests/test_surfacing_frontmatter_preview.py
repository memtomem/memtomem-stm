"""#1827: under ``block_style="compact"`` a preview starts past the frontmatter."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from memtomem_stm.surfacing.config import SurfacingConfig
from memtomem_stm.surfacing.formatter import SurfacingFormatter
from memtomem_stm.surfacing.mcp_client import (
    LtmCapabilities,
    McpClientSearchAdapter,
    get_parser,
    skip_leading_frontmatter,
)

# Longer than ``result_content_max_chars`` (500), so skipping after the cut
# would find no closing line.
_LONG = (
    "---\nname: note\ndescription: Short summary.\nmetadata:\n"
    f"  origin: {'x' * 600}\n---\n\nBody text.\n"
)
# Closed within the cap, so a skip applied after the cut would show too.
_SHORT = "---\nname: note\ndescription: Short summary.\n---\n\nBody text.\n"
_SKIPPED = "description: Short summary.\nBody text.\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("---\nname: a\ndescription: D\n---\n\n\nBody\n", "description: D\nBody\n"),
        ('---\ndescription: "a: b"\n---\nBody', 'description: "a: b"\nBody'),
        ("---\nname: a\n---\nBody", "Body"),
        ("---\nname: a\n--- \t\nBody", "Body"),
        ("---\nname: a\n---\n \n    code\nmore", "    code\nmore"),
        # A nested key is not the block's description.
        ("---\nname: a\nmeta:\n  description: inner\n---\nBody", "Body"),
        ("---\ndescription: one\ndescription: two\n---\nBody", "description: one\nBody"),
        # A key that only starts with the word is another key.
        ("---\nname: a\ndescription:fr: X\ndescription: Y\n---\nBody", "description: Y\nBody"),
        # A later rule in the body is not the closing line.
        ("---\nname: a\n---\nBody\n---\nMore", "Body\n---\nMore"),
    ],
)
def test_skips_a_closed_block(text: str, expected: str) -> None:
    assert skip_leading_frontmatter(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Body only",
        "---",
        "---\n",
        "---\n---\nBody",
        "---\nname: a\ndescription: cut off",
        "---\nname: a\n---",
        "---\nname: a\n---\n \n\t\n",
        # The core's rule: the first candidate decides, and these are not closers.
        "---\nname: a\n----\n---\nBody",
        "---\nname: a\n--- x\n---\nBody",
        "---\nProse between rules.\n---\nBody",
        "---\nhttps://example.com\n---\nBody",
        "---\nR\u00e9sum\u00e9: important\n---\nBody",
        "---\r\nname: a\r\n---\r\nBody",
        "\n---\nname: a\n---\nBody",
        "Intro\n---\nname: a\n---\nBody",
    ],
)
def test_leaves_other_text_unchanged(text: str) -> None:
    assert skip_leading_frontmatter(text) == text


def _adapter(style: str, payload: dict, **config: int) -> McpClientSearchAdapter:
    adapter = McpClientSearchAdapter(SurfacingConfig(block_style=style, **config))
    reply = MagicMock(is_error=False)
    reply.content = [SimpleNamespace(type="text", text=json.dumps(payload))]
    adapter._session = MagicMock(call_tool=AsyncMock(return_value=reply))
    adapter._capabilities = LtmCapabilities(context_compose_schema=4)
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(("style", "expected"), [("full", _LONG[:500]), ("compact", _SKIPPED)])
async def test_search_result_content(style: str, expected: str) -> None:
    adapter = _adapter(
        style, {"results": [{"content": _LONG, "score": 0.03, "source": "a.md", "chunk_id": "id1"}]}
    )
    results, _, outcome = await adapter.search("q")
    assert outcome == "ok"
    assert [(r.chunk.id, r.chunk.content) for r in results] == [("id1", expected)]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [_LONG, _SHORT])
@pytest.mark.parametrize("style", ["full", "compact"])
async def test_compose_changes_retrieved_items_only(style: str, content: str) -> None:
    expected = _SKIPPED if style == "compact" else content[:500]
    neighbour = {"id": "n", "content": content, "source": "a.md"}
    adapter = _adapter(
        style,
        {
            "pinned": [{"content": content, "block_id": "pin-1"}],
            "retrieved": [
                {
                    "id": "id1",
                    "content": content,
                    "source": "a.md",
                    "score": 0.03,
                    "context": {"before": [neighbour], "after": [neighbour]},
                }
            ],
            "score_scale": "rrf",
        },
    )
    bundle = await adapter.context_compose("q", context_window=1)
    assert bundle is not None
    (hit,) = bundle.retrieved
    assert (hit.chunk.id, hit.chunk.content) == ("id1", expected)
    assert bundle.pinned[0].chunk.content == content[:500]
    assert hit.context is not None
    assert hit.context.window_before[0].content == content[:500]
    assert hit.context.window_after[0].content == content[:500]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [120, 500])
async def test_the_content_cap_applies_after_the_skip(cap: int) -> None:
    # The two items differ only past the cap, so their surrogate ids are equal
    # under ``full`` and must stay equal under ``compact``.
    items = [
        {"content": f"---\nname: a\n---\n{'b' * 600}{n}", "source": "a.md", "score": 0.03}
        for n in ("one", "two")
    ]
    ids = {}
    for style in ("full", "compact"):
        found, _, _ = await _adapter(
            style, {"results": items}, result_content_max_chars=cap
        ).search("q")
        bundle = await _adapter(
            style, {"pinned": [], "retrieved": items}, result_content_max_chars=cap
        ).context_compose("q")
        assert bundle is not None
        ids[style] = [r.chunk.id for r in (*found, *bundle.retrieved)]
        if style == "compact":
            assert {r.chunk.content for r in (*found, *bundle.retrieved)} == {"b" * cap}
    assert ids["compact"] == ids["full"]
    assert len(set(ids["compact"])) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [{}, {"chunk_id": "", "id": ""}])
async def test_items_without_an_id_keep_the_surrogate_of_the_original_text(missing: dict) -> None:
    # Same body, different frontmatter: two memories, not one.
    items = [
        {"content": f"---\nname: {n}\n---\nBody", "source": "a.md", "score": 0.03, **missing}
        for n in ("one", "two")
    ]
    ids = {}
    for style in ("full", "compact"):
        found, _, _ = await _adapter(style, {"results": items}).search("q")
        bundle = await _adapter(style, {"pinned": [], "retrieved": items}).context_compose("q")
        assert bundle is not None
        ids[style] = [[r.chunk.id for r in rs] for rs in (found, bundle.retrieved)]
        if style == "compact":
            assert {r.chunk.content for r in (*found, *bundle.retrieved)} == {"Body"}
    assert ids["compact"] == ids["full"]
    assert all(len(set(group)) == 2 for group in ids["compact"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("style", "shown"), [("full", False), ("compact", True)])
async def test_rendered_bullet_shows_the_body(style: str, shown: bool) -> None:
    adapter = _adapter(style, {"results": [{"content": _LONG, "score": 0.03, "source": "a.md"}]})
    results, _, _ = await adapter.search("q")
    text = SurfacingFormatter(SurfacingConfig(block_style=style)).inject("response", results, "q")
    assert "Short summary." in text
    assert ("Body text." in text) is shown
    assert ("metadata:" in text) is not shown


@pytest.mark.asyncio
async def test_full_style_block_is_the_one_rendered_before() -> None:
    payload = {"results": [{"content": _SHORT, "score": 0.03, "source": "a.md", "chunk_id": "id1"}]}
    results, _, _ = await _adapter("full", payload).search("q")
    text = SurfacingFormatter(SurfacingConfig()).inject("response", results, "q")
    (bullet,) = [line for line in text.splitlines() if line.startswith("- **")]
    assert bullet == (
        "- **a.md** [default] `id1` [weak]: --- name: note description: Short summary. --- Body text."
    )


def test_compact_result_format_is_untouched() -> None:
    text = "[1] 0.03 | a.md\n---\nname: a\n---\nBody"
    (plain,), _ = get_parser("compact").parse(text)
    (flagged,), _ = get_parser("compact", skip_frontmatter=True).parse(text)
    assert flagged.chunk.content == plain.chunk.content == "---\nname: a\n---\nBody"
    assert flagged.chunk.id == plain.chunk.id

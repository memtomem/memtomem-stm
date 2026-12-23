"""Tiny stdio MCP server used by integration tests.

Stands in for `memtomem-server` so that STM's McpClientSearchAdapter can be
exercised end-to-end without depending on a real memtomem installation. It
exposes the two tools the adapter actually calls — ``mem_search`` and the
``mem_do`` meta-tool routing the ``scratch_get`` and ``increment_access``
actions. ``mem_search`` honors the ``output_format`` argument like real
core: ``"structured"`` returns the JSON format (``{"results": [...]}``,
the adapter default since #560) and the default returns **core's real
compact format** (``[rank] score | source > hierarchy``) — so integration
tests validate the same parsing paths used in production. The ``mem_do``
``version`` action advertises both formats, matching what the fake
actually serves.

**Default mode — hits must differ per call.** STM's cross-session dedup
keys on the memory id. These hits carry no ``chunk_id``, so that id is the
adapter's surrogate, a digest of namespace, source and content (see
``RemoteSearchResult`` in ``src/memtomem_stm/surfacing/mcp_client.py``). A
fixture returning the same source and content across calls is silently
suppressed after the first run when the runs share a feedback DB inside the
dedup window and the test exercises the ``FeedbackTracker`` path. The current
integration tests pass ``feedback_enabled=False`` and dodge this, but we
embed per-call UUIDs anyway so the fixture stays safe to drop into a
future test that *does* hit the dedup path. Assertions here are all
substring checks (``"JWT authentication"``, ``"current_task"``) so the
UUID suffixes are invisible to callers.

**bench_qa mode (``--seeds <path>``)** loads a JSON array of search
results and emits them from ``mem_search`` verbatim — *without* the
per-call UUID suffix — so the surrogate id is deterministic and tests
can assert against pre-computed chunk IDs. The dedup concern does not
apply here because bench_qa scenarios use an isolated ``tmp_path``
``stm_feedback.db`` and make a single ``call_tool`` per test.

Run with: ``python <path-to-this-file>`` (default canned hits) or
``python <path-to-this-file> --seeds <path>`` (fixture-driven).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("fake-memtomem")

# Populated once at startup when ``--seeds`` is passed. Reads like a
# constant after that — ``mem_search`` branches on ``is not None``.
_SEEDS: list[dict] | None = None

# Populated once at startup when ``--score-scale`` / ``--reranker-id`` are
# passed. The default (None) keeps the structured payload byte-compatible
# with cores older than #1781 — no top-level ``score_scale``/``reranker``
# keys — so existing tests keep pinning the old-core degradation path.
_SCORE_SCALE: str | None = None
_RERANKER_ID: str | None = None

# Populated once at startup when ``--compose-schema`` is passed. The default
# (None) advertises no ``context_compose`` capability and refuses the action,
# standing in for a core that only exposes legacy ``mem_search``. The
# score-scale keys are added to the bundle envelope only at schema 4 (core
# #1796), mirroring the additive envelope contract.
_COMPOSE_SCHEMA: int | None = None
_RUNTIME_PROFILE: dict | None = None

# What ``mem_do(version)`` reports. A valid PEP 440 version with a local label:
# STM shows only the public part (#1082).
_VERSION: str = "0.3.0+fake"

_SEARCH_DELAY: float = 0.0
"""Seconds each ``mem_search`` takes, standing in for a real core's latency.

``await``ed, not slept: the SDK runs each inbound request in its own task, so a
core with parallel capacity is what a caller sees. ``--search-delay-blocking``
picks the other shape — a handler that holds the event loop — which is how a
serial core makes concurrent callers queue inside the child instead.
"""

_SEARCH_DELAY_BLOCKS: bool = False

# Deterministic retrieved leg for ``context_compose`` when no ``--seeds`` file
# is given — fixed content (no per-call UUID) so a single compose round-trip
# is enough to assert stamping.
_CANNED_COMPOSE_HITS: list[dict] = [
    {
        "rank": 1,
        "score": 0.42,
        "source": "compose-auth.md",
        "namespace": "default",
        "content": "Composed: JWT auth uses HS256 with rotating secrets.",
        "chunk_id": "compose-auth-1",
    },
    {
        "rank": 2,
        "score": -0.17,
        "source": "compose-api.md",
        "namespace": "default",
        "content": "Composed: API responses include X-RateLimit-* headers.",
        "chunk_id": "compose-api-1",
    },
]


def _load_seeds(path: str) -> list[dict]:
    """Load bench_qa seed array from *path*.

    Each entry must have ``rank``, ``score``, ``source``, and ``content``
    keys; extras are ignored. Schema validation is owned by the harness
    that wrote the file, not by this helper.
    """
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError(f"--seeds file must contain a JSON array, got {type(data).__name__}")
    return data


def _emit_seeds(seeds: list[dict]) -> str:
    """Format *seeds* as core's compact ``mem_search`` output.

    Matches the default-mode format (``[rank] score | source > Section``
    header, content on the next line) but omits the per-call UUID suffix
    — bench_qa callers require the surrogate id to be deterministic so
    pre-computed chunk IDs line up with ``surfacing_events.memory_ids``.
    """
    blocks = [f"Found {len(seeds)} results:", ""]
    for seed in seeds:
        blocks.append(f"[{seed['rank']}] {seed['score']} | {seed['source']} > Memory")
        blocks.append(str(seed["content"]))
        blocks.append("")
    return "\n".join(blocks).rstrip() + "\n"


def _emit_structured(items: list[dict]) -> str:
    """Format *items* as core's structured ``mem_search`` output.

    Mirrors ``memtomem.server.formatters``' structured JSON shape. No
    ``chunk_id`` key is emitted unless the seed carries one, so the
    adapter falls back to its surrogate (a digest of namespace, source and
    content). For the current bench_qa fixtures that is the ID
    ``compact_seed_id`` computes, in either format.

    When ``--score-scale`` is set, the top-level ``score_scale`` (and
    ``reranker``, if ``--reranker-id`` is set) keys are added — but only
    for non-empty results, mirroring core #1781's omission rule.
    """
    results = []
    for item in items:
        entry = {
            "rank": item["rank"],
            "score": item["score"],
            "source": item["source"],
            "hierarchy": item.get("hierarchy", "Memory"),
            "namespace": item.get("namespace", "default"),
            "content": str(item["content"]),
        }
        if "chunk_id" in item:
            entry["chunk_id"] = item["chunk_id"]
        results.append(entry)
    payload: dict = {"results": results}
    if results and _SCORE_SCALE is not None:
        payload["score_scale"] = _SCORE_SCALE
        if _RERANKER_ID is not None:
            payload["reranker"] = _RERANKER_ID
    return json.dumps(payload)


def _emit_compose(items: list[dict], schema: int) -> str:
    """Format *items* as core's ``context_compose`` structured bundle.

    Mirrors the core envelope STM's compose decoders read: ``pinned`` and
    ``retrieved`` arrays, plus ``warnings``/``omitted_block_ids``. Schema 3+
    attaches an adjacent ``context`` window to each retrieved item; schema 4+
    names the base ``score_scale`` (and ``reranker``, if ``--reranker-id`` is
    set) on the envelope — but only for non-empty ``retrieved``, mirroring
    core #1796's omission rule. Pinned blocks never carry a scale.
    """
    retrieved = []
    for item in items:
        entry: dict = {
            "content": str(item["content"]),
            "score": item["score"],
            "source": item["source"],
            "namespace": item.get("namespace", "default"),
        }
        if "chunk_id" in item:
            entry["chunk_id"] = item["chunk_id"]
        if schema >= 3:
            entry["context"] = {
                "before": [],
                "after": [],
                "chunk_position": 0,
                "total_chunks_in_file": 1,
            }
        retrieved.append(entry)
    payload: dict = {
        "pinned": [],
        "retrieved": retrieved,
        "warnings": [],
        "omitted_block_ids": [],
    }
    if schema >= 4 and retrieved and _SCORE_SCALE is not None:
        payload["score_scale"] = _SCORE_SCALE
        if _RERANKER_ID is not None:
            payload["reranker"] = _RERANKER_ID
    return json.dumps(payload)


async def _search_delay() -> None:
    """Spend ``--search-delay`` seconds the way the chosen core shape would."""
    if _SEARCH_DELAY <= 0:
        return
    if _SEARCH_DELAY_BLOCKS:
        time.sleep(_SEARCH_DELAY)
    else:
        await asyncio.sleep(_SEARCH_DELAY)


async def mem_search(
    query: str,
    top_k: int | None = None,
    namespace: str | list[str] | None = None,
    context_window: int = 0,
    output_format: str = "compact",
) -> str:
    """Return canned search hits, or fixture seeds if ``--seeds`` was given.

    Honors ``output_format`` the way real core does: ``"structured"``
    returns the JSON format, anything else the compact text format —
    both built from the same result set, so integration tests validate
    whichever real parsing path the adapter negotiated. In the default
    (no-seeds) mode each call embeds a fresh UUID in both the source path
    and the body text so dedup on the surrogate id never collapses repeated
    calls. See the module docstring for the full rationale.

    Registered in ``__main__`` rather than via a module-level decorator:
    the default registration is this legacy signature — deliberately
    **without** the per-call ``rerank`` parameter, standing in for cores
    older than #1766 so integration tests prove the adapter withholds the
    key — while ``--rerank-capable`` swaps in the variant below.
    """
    await _search_delay()
    if _SEEDS is not None:
        if output_format == "structured":
            return _emit_structured(_SEEDS)
        return _emit_seeds(_SEEDS)

    auth_tag = uuid.uuid4().hex[:8]
    api_tag = uuid.uuid4().hex[:8]
    hits = [
        {
            "rank": 1,
            "score": 0.92,
            "source": f"auth-{auth_tag}.md",
            "hierarchy": "Authentication",
            "content": (
                f"JWT authentication uses HS256 with rotating secrets every 24 hours. "
                f"[run={auth_tag}]"
            ),
        },
        {
            "rank": 2,
            "score": 0.87,
            "source": f"api-{api_tag}.md",
            "hierarchy": "Rate Limiting",
            "content": f"All API responses include rate limit headers (X-RateLimit-*). [run={api_tag}]",
        },
    ]
    if output_format == "structured":
        return _emit_structured(hits)
    blocks = [f"Found {len(hits)} results:", ""]
    for hit in hits:
        blocks.append(f"[{hit['rank']}] {hit['score']} | {hit['source']} > {hit['hierarchy']}")
        blocks.append(str(hit["content"]))
        blocks.append("")
    return "\n".join(blocks).rstrip()


async def mem_search_rerank_capable(
    query: str,
    top_k: int | None = None,
    namespace: str | list[str] | None = None,
    context_window: int = 0,
    output_format: str = "compact",
    rerank: bool | None = None,
) -> str:
    """``--rerank-capable`` variant: core after #1766.

    FastMCP derives the tool schema from this signature, so the ``rerank``
    parameter shows up in the advertised ``mem_search`` inputSchema — the
    exact signal the adapter's schema probe keys on. The received value is
    echoed into every hit's content as ``[rerank=<value>]`` so an e2e test
    can prove the argument crossed the real MCP boundary, not just that the
    client meant to send it.
    """
    base = await mem_search(query, top_k, namespace, context_window, output_format)
    marker = f"[rerank={rerank}]"
    if output_format == "structured":
        payload = json.loads(base)
        for entry in payload["results"]:
            entry["content"] = f"{entry['content']} {marker}"
        return json.dumps(payload)
    return f"{base}\n{marker}"


@mcp.tool()
async def mem_do(action: str, params: dict | None = None) -> str:
    """Stand-in for the core ``mem_do`` meta-tool.

    Only the actions STM actually calls are implemented; everything else
    returns an unknown-action error matching real core's response.
    """
    if action == "scratch_get":
        return (
            "Working memory: 2 entries\n"
            "\n"
            "  current_task: drafting follow-up 4 implementation plan...\n"
            "  recent_branch: feat/stm-session-context-restore..."
        )
    if action == "increment_access":
        chunk_ids = list((params or {}).get("chunk_ids") or [])
        return f"Incremented access_count for {len(chunk_ids)} chunk(s)."
    if action == "context_compose":
        if _COMPOSE_SCHEMA is None:
            return f"Error: unknown action '{action}'."
        hits = _SEEDS if _SEEDS is not None else _CANNED_COMPOSE_HITS
        return _emit_compose(hits, _COMPOSE_SCHEMA)
    if action == "version":
        capabilities: dict = {"search_formats": ["compact", "structured"]}
        if _COMPOSE_SCHEMA is not None:
            capabilities["context_compose"] = {"schema_version": _COMPOSE_SCHEMA}
        payload = {"version": _VERSION, "capabilities": capabilities}
        if _RUNTIME_PROFILE is not None:
            capabilities["runtime_profile"] = {"schema_version": 1}
            payload["runtime_profile"] = _RUNTIME_PROFILE
        return json.dumps(payload)
    return f"Error: unknown action '{action}'."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fake memtomem MCP server.")
    parser.add_argument("--runtime-profile", help="Optional runtime-profile JSON fixture")
    parser.add_argument(
        "--version",
        dest="core_version",
        default=_VERSION,
        help="The version string mem_do(version) reports.",
    )
    parser.add_argument(
        "--seeds",
        metavar="PATH",
        default=None,
        help="Optional JSON array of mem_search seeds (bench_qa mode).",
    )
    parser.add_argument(
        "--startup-delay",
        metavar="SECONDS",
        type=float,
        default=0.0,
        help=(
            "Sleep before serving (process/transport startup delay). Models the real "
            "LTM cold start — child spawn + embedding-model load before the server "
            "answers initialize (#664)."
        ),
    )
    parser.add_argument(
        "--rerank-capable",
        action="store_true",
        help=(
            "Advertise and accept the per-call rerank parameter on mem_search "
            "(core #1766); the default registration stands in for older cores."
        ),
    )
    parser.add_argument(
        "--score-scale",
        choices=sorted(("rrf", "bm25", "dense", "none", "rerank")),
        default=None,
        help=(
            "Emit the top-level score_scale key in structured mem_search output "
            "(core #1781); the default omits it, standing in for older cores."
        ),
    )
    parser.add_argument(
        "--reranker-id",
        metavar="ID",
        default=None,
        help="Emit the top-level reranker model-ID key alongside --score-scale.",
    )
    parser.add_argument(
        "--compose-schema",
        type=int,
        choices=(2, 3, 4),
        default=None,
        help=(
            "Advertise context_compose at this schema and serve the action "
            "(core: 2=0.3.9, 3=0.3.10, 4=#1796). Schema 4 carries the "
            "envelope score_scale/reranker from --score-scale. The default "
            "advertises no compose capability, standing in for older cores."
        ),
    )
    parser.add_argument(
        "--search-delay",
        type=float,
        metavar="SECONDS",
        default=0.0,
        help="Make every mem_search take this long, standing in for core latency.",
    )
    parser.add_argument(
        "--search-delay-blocking",
        action="store_true",
        help=(
            "Spend --search-delay blocking the event loop instead of awaiting "
            "it, standing in for a core that serves searches serially."
        ),
    )
    args = parser.parse_args()
    if args.seeds is not None:
        _SEEDS = _load_seeds(args.seeds)
    _SCORE_SCALE = args.score_scale
    _RERANKER_ID = args.reranker_id
    _COMPOSE_SCHEMA = args.compose_schema
    _VERSION = args.core_version
    if args.runtime_profile:
        with open(args.runtime_profile, encoding="utf-8") as profile_file:
            _RUNTIME_PROFILE = json.load(profile_file)
    _SEARCH_DELAY = args.search_delay
    _SEARCH_DELAY_BLOCKS = args.search_delay_blocking
    if args.rerank_capable:
        mcp.tool(name="mem_search")(mem_search_rerank_capable)
    else:
        mcp.tool(name="mem_search")(mem_search)
    if args.startup_delay > 0:
        time.sleep(args.startup_delay)
    mcp.run()

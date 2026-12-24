"""MCP Client adapter for surfacing — connects to a remote memtomem server."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import httpx
import httpx2
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, TextContent

from memtomem_stm.daemon.protocol import MAX_CONTEXT_COMPOSE_SCHEMA
from memtomem_stm.surfacing.config import SurfacingConfig
from memtomem_stm.surfacing.observability import record_search_rpc
from memtomem_stm.surfacing.rrf_profile import is_schema_one, rrf_score_ceiling
from memtomem_stm.utils.digest import framed_digest
from memtomem_stm.utils.json_out import (
    escape_lone_surrogates,
    has_lone_surrogate,
    scrub_content_preserving_identity,
)
from memtomem_stm.utils.mcp_transport import streamable_http_transport
from memtomem_stm.utils.numeric import safe_float
from memtomem_stm.utils.redact import ResponseShapeError, diagnostic_url, exception_summary
from memtomem_stm.utils.tool_listing import list_all_tools
from memtomem_stm.utils.trace_meta import trace_request_meta

logger = logging.getLogger(__name__)
# Match core's protocol ceiling while retaining the negotiated context for
# consumers beyond the compact formatter, which renders only the nearest one.
_MAX_CONTEXT_WINDOW_CHUNKS = 10
# Top-level arrays every negotiated ``context_compose`` schema (>= 2) carries.
_REQUIRED_COMPOSE_KEYS = ("pinned", "retrieved")

# #295: outcome typing for ``McpClientSearchAdapter.search`` — five
# different failure modes used to collapse to ``([], [])`` and looked
# identical to a healthy empty namespace at the engine's observability
# layer. The engine consumes this enum to record distinct skip labels
# (``ltm_unavailable`` / ``ltm_call_failed`` / ``ltm_parse_empty``) so
# operators can tell why surfacing is not firing.
SearchOutcome = Literal[
    "ok",
    "no_session",
    "transport_error",
    "call_error",
    "empty_content",
    "empty_results",
    "upstream_error",
    "parse_error",
    "daemon_starting",
    "daemon_busy",
]


@dataclass(frozen=True, slots=True)
class LtmCapabilities:
    """Version-negotiated optional memtomem core surfaces."""

    context_compose_schema: int = 0
    candidate_propose_schema: int = 0
    structured_scratch: bool = False
    increment_access: bool = False


class _LtmConnectionClosed(ConnectionError):
    """The MCP peer is gone — the SDK's ``CONNECTION_CLOSED`` in a shape the
    adapter's transport classification recognizes. See ``_rpc``."""


class _OwnerStoppedUnserved(RuntimeError):
    """A queued lifecycle request failed because its owner ended before
    serving it: no connection was attempted for it (#1720)."""


class LtmTransportError(RuntimeError):
    """A compose RPC still failed after the adapter's reconnect attempt."""


class LtmOperationalSkip(RuntimeError):
    """A compose RPC was not served because the LTM is starting or shedding load.

    The compose counterpart of the ``daemon_starting`` / ``daemon_busy``
    outcomes that ``search`` returns: the engine books it as that skip, without
    a breaker failure or a fault row, and does not retry with ``search``.
    """

    def __init__(self, outcome: Literal["daemon_starting", "daemon_busy"]) -> None:
        super().__init__(outcome)
        self.outcome: Literal["daemon_starting", "daemon_busy"] = outcome


@dataclass(frozen=True, slots=True)
class RemoteContextChunk:
    """One adjacent chunk carried by context-compose schema 3."""

    id: str
    content: str
    source: str
    namespace: str


@dataclass(frozen=True, slots=True)
class RemoteContextInfo:
    """Adjacent chunks associated with one matched result."""

    window_before: tuple[RemoteContextChunk, ...] = ()
    window_after: tuple[RemoteContextChunk, ...] = ()
    chunk_position: int = 0
    total_chunks_in_file: int = 0


@dataclass(frozen=True, slots=True)
class ContextComposeResult:
    """Structured pinned-first bundle returned by a compatible core."""

    pinned: tuple[RemoteSearchResult, ...]
    retrieved: tuple[RemoteSearchResult, ...]
    warnings: tuple[str, ...] = ()
    omitted_block_ids: tuple[str, ...] = ()
    # Envelope mirror of the core's compose-bundle score scale (core #1796,
    # context_compose schema 4): the BASE scale of the ``retrieved`` scores
    # and the rerank model ID, or ``None`` when the core omitted them (empty
    # ``retrieved``, or a pre-#1796 core). Carried on the bundle so the daemon
    # can re-encode the wire from the decoded bundle alone; also stamped onto
    # each retrieved result (never pinned) so downstream keys off per-result
    # stamps exactly as the ``mem_search`` path does.
    score_scale: str | None = None
    reranker: str | None = None
    # Relevance-bucket ceiling for an ``rrf`` bundle (#1034), mirrored like
    # ``score_scale`` so the daemon can re-encode it; see
    # ``RemoteSearchResult.score_ceiling``.
    score_ceiling: float | None = None


@dataclass
class RemoteSearchResult:
    """Lightweight search result parsed from mem_search text output."""

    class _FakeMeta:
        def __init__(self, source: str, namespace: str):
            self.source_file = Path(source)
            self.namespace = namespace

    class _FakeChunk:
        def __init__(self, content: str, source: str, namespace: str):
            self.content = content
            self.metadata = RemoteSearchResult._FakeMeta(source, namespace)
            # Every result starts with a stable surrogate derived from its
            # namespace, source and content: the compact format carries no
            # chunk id. The structured parser and the compose decoders replace
            # it with the id the core sent, when it sent one. The surrogate
            # is good enough for STM-side invalidation but cannot drive the
            # LTM ``increment_access`` boost — see
            # ``SurfacingConfig.result_format``.
            self.id = "stm:compact:v2:" + framed_digest((namespace, source, content))

    def __init__(
        self,
        content: str,
        score: float,
        source: str = "",
        namespace: str = "default",
        *,
        pinned: bool = False,
        context: RemoteContextInfo | None = None,
        score_scale: str | None = None,
        reranker: str | None = None,
        score_ceiling: float | None = None,
    ):
        self.chunk = self._FakeChunk(content, source, namespace)
        self.score = score
        self.pinned = pinned
        self.context = context
        # Core-reported scale of ``score`` (#1781): stamped by the structured
        # parser when the core names it, and — on a compose schema-4 core
        # (#1796) — by the compose decoders onto retrieved results. ``None``
        # everywhere else (compact format, pinned compose blocks, pre-#1781
        # cores). Stamped per result so cached entries keep their scale and no
        # shared mutable state is needed across concurrent surfacing calls.
        self.score_scale = score_scale
        self.reranker = reranker
        # Top of the relevance-bucket band for an ``rrf`` score (#1034):
        # ``sum(w)/(k+1)`` from the runtime profile of the Core session that
        # produced this score, stamped when the reply is parsed (or forwarded by
        # the daemon); an unusable profile stamps the 2/61 fallback. ``None`` on
        # every other scale and wherever nothing stamped it (compact format,
        # an older daemon); the formatter then uses 2/61. Per result for the
        # same reason as the scale.
        self.score_ceiling = score_ceiling


def require_context_compose_lists(
    payload: dict[str, Any],
    *,
    origin: str,
    schema: int,
) -> tuple[list[Any], list[Any]]:
    """Return the required top-level compose arrays, or raise ``ValueError``.

    Both compose consumers used to read these keys with a ``[]`` default, so a
    core that renamed a top-level key produced an empty bundle that the engine
    could not tell apart from an empty namespace. Absence is a contract
    violation, not an empty result: name the negotiated schema in the error so
    the operator-facing WARNING says which side drifted.
    """
    # The schema is the number the core advertised: named only when it is one
    # STM knows, so the message carries no value the core chose (#1206).
    label = (
        f"schema {schema}"
        if 0 <= schema <= MAX_CONTEXT_COMPOSE_SCHEMA
        else f"schema above {MAX_CONTEXT_COMPOSE_SCHEMA}"
    )
    missing = [key for key in _REQUIRED_COMPOSE_KEYS if key not in payload]
    if missing:
        raise ResponseShapeError(
            f"{origin} ({label}) is missing required key(s): {', '.join(missing)}"
        )
    for key in _REQUIRED_COMPOSE_KEYS:
        if not isinstance(payload[key], list):
            raise ResponseShapeError(f"{origin} ({label}) key {key!r} is not an array")
    return payload["pinned"], payload["retrieved"]


def validate_compose_item(item: Any, *, pinned: bool) -> None:
    """Validate shared direct/daemon item fields without coercing identities."""
    if not isinstance(item, dict) or not isinstance(item.get("content"), str):
        raise ResponseShapeError("context compose item has invalid shape")
    for field in ("source", "source_path", "namespace", "scope", "id", "chunk_id", "block_id"):
        if field in item and item[field] is not None and not isinstance(item[field], str):
            raise ResponseShapeError("context compose item has invalid string field")
    if not pinned:
        score = item.get("score", 0.0)
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise ResponseShapeError("context compose score must be a finite number")
        try:
            finite = math.isfinite(score)
        except OverflowError:
            finite = False
        if not finite:
            raise ResponseShapeError("context compose score must be a finite number")


def decode_context_compose_context(
    raw: Any,
    *,
    max_content_chars: int,
    context_window: int | None,
) -> RemoteContextInfo:
    """Strictly decode the bounded portion of a schema-3 context object."""
    if not isinstance(raw, dict):
        raise ResponseShapeError("context compose context must be an object")
    before = raw.get("before", [])
    after = raw.get("after", [])
    if not isinstance(before, list) or not isinstance(after, list):
        raise ResponseShapeError("context compose context windows must be arrays")

    limit = (
        _MAX_CONTEXT_WINDOW_CHUNKS
        if context_window is None
        else min(max(context_window, 0), _MAX_CONTEXT_WINDOW_CHUNKS)
    )
    # Core orders ``before`` from oldest to nearest and ``after`` from
    # nearest to farthest. Slice before strict decoding so an oversized
    # response cannot allocate or invalidate context that STM will not use.
    bounded_before = before[-limit:] if limit else []
    bounded_after = after[:limit] if limit else []

    def decode_chunk(item: Any) -> RemoteContextChunk | None:
        if not isinstance(item, dict):
            raise ResponseShapeError("context compose adjacent chunk must be an object")
        if not all(isinstance(item.get(field), str) for field in ("id", "content", "source")):
            raise ResponseShapeError("context compose adjacent chunk has invalid shape")
        if not item["id"] or has_lone_surrogate(item["id"]):
            logger.warning("Dropping a core context_compose adjacent chunk with invalid identity")
            return None
        namespace = item.get("namespace", "default")
        if not isinstance(namespace, str):
            raise ResponseShapeError("context compose adjacent chunk namespace must be a string")
        return RemoteContextChunk(
            id=item["id"],
            content=item["content"][:max_content_chars],
            source=item["source"],
            namespace=namespace,
        )

    chunk_position = raw.get("chunk_position", 0)
    total_chunks = raw.get("total_chunks_in_file", 0)
    if (
        isinstance(chunk_position, bool)
        or not isinstance(chunk_position, int)
        or chunk_position < 0
        or isinstance(total_chunks, bool)
        or not isinstance(total_chunks, int)
        or total_chunks < 0
    ):
        raise ResponseShapeError("context compose chunk positions must be non-negative integers")
    return RemoteContextInfo(
        window_before=tuple(
            chunk for item in bounded_before if (chunk := decode_chunk(item)) is not None
        ),
        window_after=tuple(
            chunk for item in bounded_after if (chunk := decode_chunk(item)) is not None
        ),
        chunk_position=chunk_position,
        total_chunks_in_file=total_chunks,
    )


class SurfacingLtmAdapter(Protocol):
    """Structural contract consumed by :class:`SurfacingEngine`."""

    async def warm_up(self) -> None: ...

    async def stop(self) -> None: ...

    async def search(
        self,
        query: str,
        top_k: int | None = None,
        namespace: str | list[str] | None = None,
        context_window: int | None = None,
        *,
        trace_id: str | None = None,
        **kwargs: Any,
    ) -> tuple[list[RemoteSearchResult], list[str], SearchOutcome]: ...

    async def increment_access(
        self, chunk_ids: list[str], *, trace_id: str | None = None
    ) -> None: ...

    async def scratch_list(self, *, trace_id: str | None = None) -> list[dict]: ...

    @property
    def capabilities(self) -> LtmCapabilities: ...

    async def context_compose(
        self,
        query: str,
        *,
        agent_id: str | None = None,
        max_chars: int = 3000,
        top_k: int = 10,
        namespace: str | list[str] | None = None,
        context_window: int | None = None,
        trace_id: str | None = None,
    ) -> ContextComposeResult | None: ...

    async def candidate_propose(
        self,
        content: str,
        *,
        source: str,
        source_ref: str,
        idempotency_key: str,
        trace_id: str | None = None,
    ) -> dict[str, Any] | None: ...


def _core_json_loads(text: str) -> Any:
    """``json.loads`` for the JSON Core nests *inside* its text replies (#761).

    Escaping :meth:`_result_text` is not enough on its own, and the reason is
    worth stating: the six ASCII characters ``\\ud800`` sitting in Core's nested
    document are a legal JSON escape, not a surrogate, so they survive any
    text-level escaping untouched — and then this parse decodes them into a
    fresh code unit, after the point where we escaped. Scrubbing the parsed
    result closes that second route.

    Identity-keyed values are exempt from the scrub and arrive RAW (#783). A
    blanket scrub here rewrote them *before* the identifier boundaries could
    refuse them, so a chunk whose id Core sent as a real lone surrogate and one
    whose id is the six literal characters both reached the engine as the same
    string — aliased onto each other for demotion, dedup/invalidation,
    persistence and ``increment_access``. Every site below that assigns such a
    value to a chunk id therefore checks it and drops the item; see
    :func:`scrub_content_preserving_identity`.

    Raises exactly what ``json.loads`` raises: every call site distinguishes a
    decode error from an empty result, so this must not swallow or re-type one.
    """
    return scrub_content_preserving_identity(json.loads(text))


def _has_unencodable_identity(item: dict[str, Any], *keys: str) -> bool:
    """True when the identity this item would contribute cannot encode to UTF-8.

    ``keys`` must be the caller's OWN precedence order, because pinned and
    retrieved items disagree on it (``block_id`` first vs. ``id`` first).
    Resolving a different key than the caller will would either drop an item
    over a field nobody reads, or clear one whose actual id is unencodable.
    """
    identity: Any = None
    for key in keys:
        identity = item.get(key)
        if identity:
            break
    return isinstance(identity, str) and has_lone_surrogate(identity)


class ResultParser:
    """Strategy interface for parsing mem_search text output.

    Returns a ``(results, hints)`` tuple. ``hints`` carries parent-side
    trust-UX annotations (parent commit ``7d184f1``, PR #231) when the
    structured format is in use; compact format always returns ``[]``.
    The hints list is opportunistic — parent is alpha, the field may be
    renamed or removed, so callers must tolerate an empty list silently.
    """

    def parse(
        self,
        text: str,
        *,
        max_content_chars: int = 500,
    ) -> tuple[list[RemoteSearchResult], list[str]]:
        raise NotImplementedError


KNOWN_SCORE_SCALES: frozenset[str] = frozenset({"rrf", "bm25", "dense", "none", "rerank"})
"""Score-scale labels core names in structured search output (core #1781).

Labels describe the BASE scale of the pipeline branch that produced the
scores — RRF fusion (~0.033 ceiling), single-retriever bm25/dense
passthrough, filter-only enumeration (``"none"``, no relevance scale), or
cross-encoder rerank (model-dependent; raw logits locally — hence the
sibling ``reranker`` model-ID key). Enabled decay/access/importance
modifiers multiply on top. The ``"rerank"`` label is derived by core from
the returned results, not its decision flag, so silent rerank fallbacks
still report the fused scale truthfully. Unknown labels are kept verbatim
in what STM stores (telemetry reports what core said); this set gates the
scale-conditional diagnostics and every place a label is *rendered* — a log
line, an MCP response, the webhook — where anything outside it shows as
``unrecognized`` (:func:`render_score_scale`, #1090).
"""


def render_score_scale(label: object) -> str | None:
    """The form of a stored ``score_scale`` that may be shown (#1090).

    ``None`` (Core did not report one) stays ``None``; a label in
    :data:`KNOWN_SCORE_SCALES` is itself; anything else Core sent is
    ``"unrecognized"``, since it is text STM did not write and cannot vouch
    for. The reranker ID has no known set, so it is rendered by presence only.
    """
    if label is None:
        return None
    return label if isinstance(label, str) and label in KNOWN_SCORE_SCALES else "unrecognized"


def read_score_scale_hint(raw: Any) -> str | None:
    """Read a core-reported ``score_scale`` / ``reranker`` value defensively.

    The opportunistic contract shared by every scale-reading site (structured
    ``mem_search`` parser and both compose decoders, cores #1781 / #1796): a
    non-empty string is kept verbatim (telemetry wants the label the core sent,
    even an unrecognized one); anything else — absent key, non-string, empty
    string — degrades to ``None``.
    """
    return raw if isinstance(raw, str) and raw else None


_BLOCK_SPLIT_RE = re.compile(r"^(?=\[\d+\]\s+\d+\.?\d*\s*\|)", flags=re.MULTILINE)
_HEADER_RE = re.compile(r"\[(\d+)\]\s+(\d+\.?\d*)\s*\|(.+)")
_NS_RE = re.compile(r"\[([^\]]+)\]\s*(.*)")
_RANK_SUFFIX_RE = re.compile(r"\s*\[\d+/\d+\]\s*$")
_FIRST_TOKEN_RE = re.compile(r"(\S+)")


class CompactResultParser(ResultParser):
    """Parse core's compact format: ``[rank] score | source > hierarchy``.

    The compact format carries no hints channel; the second tuple slot is
    always an empty list.
    """

    def parse(
        self,
        text: str,
        *,
        max_content_chars: int = 500,
    ) -> tuple[list[RemoteSearchResult], list[str]]:
        results: list[RemoteSearchResult] = []
        if not text or not text.strip():
            return results, []

        blocks = _BLOCK_SPLIT_RE.split(text)

        for block in blocks:
            block = block.strip()
            if not block:
                continue

            first_line, _, rest = block.partition("\n")

            header_match = _HEADER_RE.match(first_line)
            if not header_match:
                continue

            score = float(header_match.group(2))
            remainder = header_match.group(3).strip()

            ns_match = _NS_RE.match(remainder)
            if ns_match:
                namespace = ns_match.group(1)
                remainder = ns_match.group(2)
            else:
                namespace = "default"

            remainder = _RANK_SUFFIX_RE.sub("", remainder)

            source_match = _FIRST_TOKEN_RE.match(remainder)
            source = source_match.group(1) if source_match else "unknown"

            content = rest.strip() if rest else ""
            if content:
                if len(content) > max_content_chars:
                    logger.debug(
                        "Truncating search result content from %d to %d chars (source=%s)",
                        len(content),
                        max_content_chars,
                        source,
                    )
                results.append(
                    RemoteSearchResult(
                        content=content[:max_content_chars],
                        score=score,
                        source=source,
                        namespace=namespace,
                    )
                )

        return results, []


_FRONTMATTER_KEY_RE = re.compile(r"[A-Za-z_][\w.-]*:(?:[ \t]|$)", re.ASCII)
_FRONTMATTER_DESCRIPTION_RE = re.compile(r"description:(?:[ \t]|$)")
_FRONTMATTER_CLOSE_REST_RE = re.compile(r"[ \t]*(?:\n|\Z)")


def skip_leading_frontmatter(text: str) -> str:
    """Drop a leading YAML frontmatter block, keeping its ``description:`` line.

    Call this on whole chunk content, before any length cut: a cut block has
    no closing line to find. Nothing is parsed as YAML. The first
    ``description:`` line is copied as written, quotes included; a value
    continued on later lines loses those lines.

    *text* is returned unchanged when the block has no closing line, when only
    whitespace follows it, or when its first line is not ``key:``. The last
    rule keeps prose between two ``---`` rules; prose whose first line itself
    reads as ``key: value`` cannot be told apart from frontmatter here.
    """
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 3)
    if end == -1:
        return text
    rest = _FRONTMATTER_CLOSE_REST_RE.match(text, end + 4)
    lines = text[4:end].split("\n")
    if rest is None or not _FRONTMATTER_KEY_RE.match(lines[0]):
        return text
    body = text[rest.end() :]
    indent = len(body) - len(body.lstrip())
    if indent == len(body):
        return text
    # Leading blank lines go; the first line's own indentation stays.
    body = body[body.rfind("\n", 0, indent) + 1 :]
    description = next((line for line in lines if _FRONTMATTER_DESCRIPTION_RE.match(line)), None)
    return body if description is None else f"{description}\n{body}"


class StructuredResultParser(ResultParser):
    """Parse core's structured JSON format: ``{"results": [...]}``.

    Each ``results`` element contains ``rank``, ``score``, ``source``,
    ``hierarchy``, ``namespace``, ``chunk_id``, and ``content`` fields.
    An optional top-level ``hints`` list carries parent-side trust-UX
    annotations (parent commit ``7d184f1``, PR #231). Hints are read
    opportunistically via ``data.get("hints", [])`` — the field is not
    asserted on and its absence degrades silently to an empty list.

    Cores after #1781 also name the scale their ``score`` values are on via
    optional top-level ``score_scale`` / ``reranker`` keys (omitted when
    ``results`` is empty). Both are read with the same opportunistic
    contract as ``hints`` and stamped onto every parsed result.

    ``skip_frontmatter`` applies ``skip_leading_frontmatter`` to each result's
    content before it is cut to ``max_content_chars``.
    """

    def __init__(self, *, skip_frontmatter: bool = False) -> None:
        self._skip_frontmatter = skip_frontmatter

    def _from_data(
        self, data: Any, max_content_chars: int
    ) -> tuple[list[RemoteSearchResult], list[str]]:
        if (
            not isinstance(data, dict)
            or "results" not in data
            or not isinstance(data["results"], list)
        ):
            raise ValueError("Invalid search result envelope")
        raw_hints = data.get("hints", [])
        hints = [h for h in raw_hints if isinstance(h, str)] if isinstance(raw_hints, list) else []
        scale = read_score_scale_hint(data.get("score_scale"))
        reranker = read_score_scale_hint(data.get("reranker"))
        if scale is not None and scale not in KNOWN_SCORE_SCALES:
            logger.debug("StructuredResultParser: unrecognized score_scale label")
        results = []
        for item in data["results"]:
            if not isinstance(item, dict) or not isinstance(item.get("content"), str):
                raise ValueError("Invalid search result item")
            content = item["content"]
            source, namespace = item.get("source", "unknown"), item.get("namespace", "default")
            chunk_id, score = item.get("chunk_id"), item.get("score", 0.0)
            if (
                not isinstance(source, str)
                or not isinstance(namespace, str)
                or isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not math.isfinite(score)
                or (chunk_id is not None and not isinstance(chunk_id, str))
            ):
                raise ValueError("Invalid search result fields")
            if isinstance(chunk_id, str) and has_lone_surrogate(chunk_id):
                logger.warning(
                    "Dropping a core search result whose chunk_id is not UTF-8-encodable"
                )
                continue
            if not content:
                continue
            if len(content) > max_content_chars:
                logger.debug(
                    "Truncating search result content from %d to %d chars (source=%s)",
                    len(content),
                    max_content_chars,
                    source,
                )
            result = RemoteSearchResult(
                content[:max_content_chars],
                score,
                source,
                namespace,
                score_scale=scale,
                reranker=reranker,
            )
            if self._skip_frontmatter:
                # After construction, so that an item without an id keeps the
                # surrogate of the text the core sent.
                result.chunk.content = skip_leading_frontmatter(content)[:max_content_chars]
            if chunk_id:
                result.chunk.id = chunk_id
            results.append(result)
        return results, hints

    def parse(
        self, text: str, *, max_content_chars: int = 500
    ) -> tuple[list[RemoteSearchResult], list[str]]:
        results, hints, _ = self.parse_checked(text, max_content_chars=max_content_chars)
        return results, hints

    def parse_checked(
        self, text: str, *, max_content_chars: int = 500
    ) -> tuple[list[RemoteSearchResult], list[str], bool]:
        if not text or not text.strip():
            return [], [], False
        try:
            results, hints = self._from_data(_core_json_loads(text), max_content_chars)
        except (ValueError, TypeError, RecursionError, OverflowError):
            logger.warning("StructuredResultParser: invalid JSON or result shape")
            return [], [], False
        return results, hints, True


def get_parser(fmt: str = "compact", *, skip_frontmatter: bool = False) -> ResultParser:
    """Return a ``ResultParser`` for the given format name.

    ``skip_frontmatter`` has no effect on the compact format: the core has
    already clipped that text, and its surrogate ids are digests of it.
    """
    if fmt == "structured":
        return StructuredResultParser(skip_frontmatter=skip_frontmatter)
    return CompactResultParser()


_compact_parser = CompactResultParser()


@dataclass
class _OwnerRequest:
    """A lifecycle op marshalled to the adapter's owner task (#663).

    ``fut`` mirrors the op's outcome back to the submitting caller.
    ``cancel_requested`` marks a request whose caller was cancelled while
    the request was still queued — the owner skips it instead of running
    an op nobody is waiting for.
    """

    op: Literal["start", "reconnect", "close"]
    fut: asyncio.Future[None]
    cancel_requested: bool = False
    expected_generation: int | None = None


def _discard_future_result(fut: asyncio.Future[None]) -> None:
    """Retrieve a resolved future's result/exception so asyncio never warns
    it went unobserved.

    Used when the submitting caller was cancelled and left while the owner
    task may still resolve ``req.fut`` afterward (the abandoned op finishes
    with a result or an exception, or a queued-skip cancels it). A cancelled
    future has nothing to retrieve.
    """
    if fut.cancelled():
        return
    try:
        fut.exception()
    except asyncio.CancelledError:  # pragma: no cover - resolved-cancelled race
        pass


class McpClientSearchAdapter:
    """Connects to a memtomem MCP server and calls mem_search.

    Implements enough of the SearchPipeline interface for SurfacingEngine.
    """

    def __init__(self, config: SurfacingConfig) -> None:
        self._config = config
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._skip_frontmatter = getattr(config, "block_style", "full") == "compact"
        self._parser = get_parser(
            getattr(config, "result_format", "compact"),
            skip_frontmatter=self._skip_frontmatter,
        )
        self._capabilities = LtmCapabilities()
        self._runtime_profile: dict[str, Any] | None = None
        # Whether the connected core's mem_search schema advertises the
        # per-call ``rerank`` parameter (core #1766). Session-scoped like the
        # parser negotiation; see ``_probe_rerank_support``.
        self._rerank_param_supported = False
        # #290: SurfacingEngine bounds adapter calls with its own timeout
        # (``_run_within``); that abort interrupts ``call_tool`` mid-RPC and
        # leaves the MCP session in a mid-message state. ``_TRANSPORT_ERRORS``
        # below intentionally does not catch ``CancelledError`` (cooperative
        # cancellation must propagate), so we mark the session here and let
        # the next caller heal the connection lazily before issuing an RPC.
        self._needs_reconnect = False
        self._generation = 0
        self._dirty_generation: int | None = None
        self._reconnect_lock = asyncio.Lock()
        self._reconnect_flights: dict[int, asyncio.Task[None]] = {}
        # Lazy MCP client start: the LTM subprocess used to be spawned
        # eagerly from app_lifespan, but its initialize+version_negotiate
        # round trip blocked the proxy's own MCP startup long enough for
        # hosts (e.g. codex with a 60s startup_timeout) to time out and
        # respawn the proxy — creating two parallel LTM children. Defer
        # the start to the first RPC. The lock serializes concurrent
        # first-callers; the flag prevents retrying a permanently failing
        # start on every subsequent RPC (matches the prior single-shot
        # lifespan behavior).
        self._start_attempted = False
        self._start_lock = asyncio.Lock()
        # #663: anyio cancel scopes are task-affine — the transport/session
        # contexts entered by ``_do_start`` MUST be exited by the same task.
        # Under lazy start (#338) the first RPC arrives in a short-lived
        # request-handler task of the lowlevel MCP server; entering the
        # contexts there corrupted that task's scope stack when it exited
        # (killing the whole STM server right after the first successful
        # surfacing) and made a later ``stop()`` from the lifespan task raise
        # "Attempted to exit cancel scope in a different task than it was
        # entered in". All lifecycle ops (start / reconnect / close) are
        # therefore marshalled through a single long-lived owner task that
        # both enters and exits every context. ``call_tool`` itself rides
        # anyio memory-object streams and is task-agnostic, so the RPC
        # bodies (``search`` / ``increment_access`` / ``scratch_list``) keep
        # running in their caller tasks. A per-op ``anyio.CancelScope`` in
        # the owner would NOT work instead: the transport scopes entered
        # inside the op outlive the op (until close), so wrapping them would
        # violate LIFO scope exit — the very RuntimeError being fixed here.
        self._requests: asyncio.Queue[_OwnerRequest] = asyncio.Queue()
        self._owner_task: asyncio.Task[None] | None = None
        self._current_req: _OwnerRequest | None = None
        self._stopped = False
        # Set while a cancelled owner closes its contexts in-task (#1571):
        # it will serve nothing more, so new lifecycle ops fail at once
        # instead of queueing behind the close.
        self._owner_retiring = False
        # The rollback failure of a start whose body was cancelled while the
        # adapter was not stopping. The case it exists for: over streamable
        # HTTP the transport's task group cancels the owner when a request
        # fails, and the error itself surfaces only from the unwind (#1132).
        # An outside cancellation whose unwind also failed is kept the same
        # way; nothing here tells the two apart. The owner hands it to the
        # waiting caller (#1136).
        self._cancelled_start_failure: BaseException | None = None

    async def start(self) -> None:
        """Connect to the memtomem MCP server.

        The actual context setup runs in the adapter's owner task (#663);
        this wrapper only marshals the request and mirrors its outcome —
        exceptions included — back to the caller. Cancelling the caller does
        NOT cancel the op: an in-flight start is abandoned to finish in the
        owner task so the LTM child keeps warming (#664).
        """
        await self._submit("start")

    async def warm_up(self) -> None:
        """Best-effort, single-shot background warm-up of the LTM child (#664).

        Awaits ``start()`` and swallows every failure (including the
        ``RuntimeError`` ``_submit`` raises when the adapter is already
        stopped — a normal shutdown race). Deliberately never touches
        ``_start_attempted``: a failed warm-up leaves the lazy-start gate
        armed, so ``_heal_if_needed`` still performs its one lazy retry on
        the first real call. Racing that first lazy start is safe — the
        owner task serializes ops and the second start no-ops on
        ``_do_start``'s live-session guard.
        """
        try:
            await self.start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info(
                "LTM warm-up failed — lazy start will retry on first use: %s",
                self._scrub_exc(exc),
            )

    @property
    def warming(self) -> bool:
        """True while a start/reconnect op is in flight and no session is
        published yet — the "child is warming" window a warm-up task or an
        abandoned start (#664) leaves behind. Cheap read for status probes
        (daemon ``_ltm_warmth``)."""
        req = self._current_req
        return self._session is None and req is not None and req.op in ("start", "reconnect")

    async def _do_start(self) -> None:
        """Enter the transport/session contexts. Owner-task only (#663)."""
        self._cancelled_start_failure = None
        if self._stopped:
            # ``stop()`` may already have returned while this owner unwinds
            # (#1612): a transport entered now would spawn a child after the
            # leaked-child sweep looked. Checked before the live-session
            # return, which would read the ``None`` ``stop()`` wrote.
            raise RuntimeError("MCP adapter is stopped")
        if self._session is not None:
            # An abandoned start (#664) already warmed the session while this
            # op sat in the queue; starting again would overwrite _stack and
            # leak the live transport/child.
            return
        stack = AsyncExitStack()
        self._stack = stack
        try:
            transport = self._open_transport()
            streams = await stack.enter_async_context(transport)
            session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
            await session.initialize()
            logger.info(
                "MCP client connected to memtomem server via %s: %s",
                self._config.ltm_mcp_transport,
                self._target_display(),
            )
            await self._negotiate_format(session)
            await self._probe_rerank_support(session)
            if self._stopped:
                # ``stop()`` began during the start: roll back (below, in
                # this task) instead of publishing a session nobody may use.
                raise RuntimeError("MCP adapter is stopped")
            # Publish only after initialize + negotiation succeed: `_session`
            # is the readiness signal `_heal_if_needed`'s fast path trusts
            # without taking `_start_lock`, and an abandoned start (#664) runs
            # concurrently with later callers — publishing earlier would hand
            # them a session that never completed the MCP handshake.
            self._session = session
            self._generation += 1
        except BaseException as exc:
            # Roll back any contexts we entered (transport subprocess, session
            # streams) so a failed start — common during reconnect storms —
            # doesn't leak file descriptors and child processes across retries.
            try:
                await stack.aclose()
            except Exception as cleanup_exc:
                if isinstance(exc, asyncio.CancelledError) and not self._stopped:
                    self._cancelled_start_failure = cleanup_exc
                logger.debug("Error during MCP client start() cleanup", exc_info=True)
            finally:
                # Also when the rollback itself is cancelled: an exit stack
                # calls every exit before re-raising, so nothing is left to
                # close (though the exit that raised may have been cut short),
                # and leaving it set would hand the owner's cancellation path
                # an emptied stack to report as closed.
                self._stack = None
                self._session = None
            raise

    def _open_transport(self):  # noqa: ANN201
        match self._config.ltm_mcp_transport:
            case "sse":
                return sse_client(
                    self._config.ltm_mcp_url,
                    headers=self._config.ltm_mcp_headers,
                )
            case "streamable_http":
                # No ``timeout=``: keeps the SDK's own defaults, as before.
                return streamable_http_transport(
                    self._config.ltm_mcp_url,
                    headers=self._config.ltm_mcp_headers,
                )
            case _:
                params = StdioServerParameters(
                    command=self._config.ltm_mcp_command,
                    args=self._config.ltm_mcp_args,
                )
                return stdio_client(params)

    def _target_display(self) -> str:
        """Loggable connection target: the stdio command, or ``diagnostic_url``.

        ``ltm_mcp_url`` may carry ``user:password@`` credentials (basic-auth
        proxies in front of a network LTM, #398) or a token in its query, and
        this string goes to INFO logs in ``start()`` and ``_reconnect()``.
        ``diagnostic_url`` masks the userinfo and drops query and fragment
        (#1082); stdio ``args`` are never shown. The transport itself receives
        the configured values verbatim.
        """
        if self._config.ltm_mcp_transport == "stdio":
            return self._config.ltm_mcp_command
        return diagnostic_url(self._config.ltm_mcp_url)

    def _scrub_exc(self, exc: BaseException) -> str:
        """Render *exc* for logging as ``exception_summary``, never its message.

        httpx exceptions embed the full request URL, query included, and the
        server's errors can quote an argument or header back (#1082), so every
        log line in this module that interpolates an exception goes through
        here rather than passing ``exc`` to the logger raw.
        """
        return exception_summary(exc)

    async def _negotiate_format(self, session: ClientSession | None = None) -> None:
        """Negotiate additive core capabilities and the search result format.

        Called at the end of ``_do_start`` with the not-yet-published session
        (``self._session`` only becomes visible after negotiation succeeds,
        #664). When ``result_format`` is ``"structured"``, asks the remote
        server for its capabilities via ``mem_do(action="version")``.  If the
        response doesn't list ``"structured"`` in
        ``capabilities.search_formats`` — or if the call fails (older core
        versions don't implement this action) — the parser is silently
        downgraded to ``CompactResultParser``.
        """
        # Capabilities belong to one negotiated session.  Clear them before
        # every attempt so reconnects cannot retain features from a previous
        # core (including a structured -> compact downgrade).
        self._capabilities = LtmCapabilities()
        self._runtime_profile = None
        if session is None:
            session = self._session
        if session is None:
            return
        data: dict[str, Any] = {}
        try:
            result = await session.call_tool("mem_do", {"action": "version"})
            text_parts = [c.text or "" for c in result.content if c.type == "text"]
            if text_parts:
                parsed = _core_json_loads(text_parts[0])
                if isinstance(parsed, dict):
                    data = parsed
        except Exception as exc:
            logger.debug("Version negotiation failed (older core?): %s", self._scrub_exc(exc))

        raw_caps = data.get("capabilities", {})
        caps = raw_caps if isinstance(raw_caps, dict) else {}
        profile = data.get("runtime_profile")
        if is_schema_one(profile):
            self._runtime_profile = profile

        def schema_version(name: str) -> int:
            value = caps.get(name)
            if value is True:
                return 1
            if isinstance(value, int) and not isinstance(value, bool):
                return max(0, value)
            if isinstance(value, dict):
                raw = value.get("schema_version", value.get("schema", 0))
                return max(0, raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0
            return 0

        formats = caps.get("search_formats", [])
        if not isinstance(self._parser, StructuredResultParser):
            return
        if isinstance(formats, list) and "structured" in formats:
            scratch_formats = caps.get("scratch_formats", [])
            self._capabilities = LtmCapabilities(
                context_compose_schema=schema_version("context_compose"),
                candidate_propose_schema=schema_version("candidate_propose"),
                structured_scratch=(
                    isinstance(scratch_formats, list) and "structured" in scratch_formats
                ),
                increment_access=bool(caps.get("increment_access", False)),
            )
            logger.info("Core supports structured format — keeping StructuredResultParser")
        else:
            logger.info("Core does not advertise structured format — falling back to compact")
            self._parser = CompactResultParser()

    async def _probe_rerank_support(self, session: ClientSession | None = None) -> None:
        """Detect whether the core accepts a per-call ``rerank`` argument.

        Runs next to ``_negotiate_format`` in ``_do_start`` (so reconnects
        re-evaluate it per session) but stays a separate step: the format
        negotiation early-returns for compact parsers, and rerank support is
        orthogonal to the result format. Core #1766 shipped no
        ``mem_do(action="version")`` capability bit, so the only automatic
        signal is the ``mem_search`` tool schema — FastMCP derives it from
        the tool signature, so a bypass-capable core advertises a ``rerank``
        property. The same probe gates the compose-side key: core shipped
        ``mem_search`` and ``context_compose`` threading together, and
        ``mem_do``'s own schema (``action`` + opaque ``params``) can't
        advertise it.

        Reset-first and failure-proof: any probe error degrades to "key
        withheld" — it must never fail ``_do_start``, or a healthy old
        server would flip from working surfacing to ``no_session`` skips
        plus circuit-breaker charges.
        """
        self._rerank_param_supported = False
        if self._config.rerank is None:
            return
        if session is None:
            session = self._session
        if session is None:
            return
        try:
            for tool in (await list_all_tools(session, server="LTM")).tools:
                if tool.name != "mem_search":
                    continue
                schema = tool.input_schema
                properties = schema.get("properties") if isinstance(schema, dict) else None
                if isinstance(properties, dict) and "rerank" in properties:
                    self._rerank_param_supported = True
                break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("rerank support probe failed (older core?): %s", self._scrub_exc(exc))
        if not self._rerank_param_supported:
            logger.info(
                "Core does not advertise per-call rerank — surfacing.rerank=%s is withheld",
                self._config.rerank,
            )

    def _refresh_rerank_arg(self, target: dict[str, Any]) -> None:
        """Re-derive the per-call ``rerank`` key from the CURRENT latch.

        Must run immediately before every ``call_tool`` send, not at
        args-build time: transport-error retries reuse the dict built for
        the pre-reconnect session, and the reconnect re-probes the
        replacement core — which may be *older* (rollback) and reject the
        key its predecessor advertised. Strip-then-inject keeps the dict
        consistent in both directions across a mid-call up/downgrade.
        """
        target.pop("rerank", None)
        if self._config.rerank is not None and self._rerank_param_supported:
            target["rerank"] = self._config.rerank

    @property
    def capabilities(self) -> LtmCapabilities:
        return self._capabilities

    @property
    def capabilities_ready(self) -> bool:
        """Whether a live session has completed capability negotiation."""
        return self._session is not None

    async def ensure_ready(self) -> bool:
        """Start or heal the session so ``capabilities`` describes the live core.

        Callers that branch on ``capabilities`` before an RPC await this while
        ``capabilities_ready`` is False; the RPC methods heal on their own, but
        only after the caller has already chosen which one to make (#1257).
        Same contract as ``_heal_if_needed``: False means unavailable.
        """
        return await self._heal_if_needed()

    @property
    def runtime_profile(self) -> dict[str, Any] | None:
        return self._runtime_profile

    @property
    def effective_result_format(self) -> str:
        """The parser actually used by this adapter, including downgrades."""
        return "structured" if isinstance(self._parser, StructuredResultParser) else "compact"

    # How long ``stop()`` waits for the owner before cancelling it. Generous:
    # a healthy owner only has to finish (or roll back) the current lifecycle
    # op and aclose the exit stack.
    _STOP_TIMEOUT_SECONDS = 5.0
    # How long ``stop()`` then waits for the cancelled owner to unwind. The
    # mcp stdio client gives its child 2s to exit after closing its stdin, so
    # a graceful exit fits.
    _STOP_CANCEL_GRACE_SECONDS = 2.0

    async def stop(self) -> None:
        """Disconnect from the memtomem MCP server.

        Safe to call from any task: the context teardown runs in the owner
        task that entered the contexts (#663). Idempotent, safe before any
        start, and terminal: afterwards ``start()`` raises and searches get
        ``no_session``. Returns within ``_STOP_TIMEOUT_SECONDS`` plus
        ``_STOP_CANCEL_GRACE_SECONDS`` (#1612). After the first, it cancels
        the owner: the cancel lands in the current op (an abandoned start,
        #664, rolls its contexts back in-task) or in the in-task close of an
        owner already cancelled from outside (#1571). An owner still unwinding
        after the grace is left to finish on its own — it keeps the stack and
        the queued close, which only it can exit — and a child it has not
        reaped yet is left to the hosts' leaked-child sweep.

        From its first line no session is published: new RPCs get none (one
        already holding the session keeps it), and the owner enters no new
        transport (``_do_start``).
        """
        self._stopped = True
        # ``_session`` only: the owner closes by ``_stack``.
        self._session = None
        owner = self._owner_task
        if owner is None or owner.done():
            # Never started, or the owner already exited — an owner cancelled
            # from outside has closed its contexts itself (#1571). A stack
            # still set here belongs to an owner that ended without reaching
            # that close; no task can exit those scopes safely anymore, so
            # abandon them (the leaked-child sweep covers the child process)
            # instead of tripping the cross-task cancel-scope RuntimeError.
            if self._stack is not None:
                logger.warning(
                    "LTM adapter owner task already gone — abandoning open MCP client contexts"
                )
            self._stack = None
            self._session = None
            return
        req = _OwnerRequest("close", asyncio.get_running_loop().create_future())
        self._requests.put_nowait(req)
        # ``asyncio.wait``, not ``wait_for``: after a timeout ``wait_for``
        # cancels the owner and then waits for it to finish, with no bound, so
        # an exit that keeps joining after the cancel held ``stop()`` — and the
        # sweep after it — until the teardown watchdog fired (#1612). A
        # cancellation of this caller is kept and raised at the end, once the
        # owner has been cancelled too, as ``wait_for`` passed it on.
        caller_cancelled = False
        try:
            await asyncio.wait({owner}, timeout=self._STOP_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            caller_cancelled = True
        if not owner.done():
            if not caller_cancelled:
                logger.warning("LTM adapter owner task did not stop within timeout — cancelling")
            owner.cancel()
            try:
                await asyncio.wait({owner}, timeout=self._STOP_CANCEL_GRACE_SECONDS)
            except asyncio.CancelledError:
                # Cancelled again: stop waiting at once.
                caller_cancelled = True
        if owner.done():
            # The close future may have been failed by the owner's drain
            # (close queued behind a stuck op) — consume it so it never
            # surfaces as an "exception was never retrieved" warning.
            if not req.fut.done():
                req.fut.cancel()
            elif not req.fut.cancelled():
                req.fut.exception()
            self._stack = None
            self._session = None
        else:
            # Still unwinding. The stack and the queued close stay the owner's:
            # it closes by ``_stack``, and it would skip a cancelled request.
            # Its drain resolves the close later; observe that outcome then.
            logger.warning(
                "LTM adapter owner task still unwinding after cancel — leaving it to finish; "
                "a child it has not reaped is left to the leaked-child sweep"
            )
            req.fut.add_done_callback(_discard_future_result)
        # Reconnect flights are not awaited. Each one either fails
        # ``_submit``'s stopped check or waits on a request this owner holds or
        # has queued. The op settles a held request, once it has finished or
        # unwound; the owner's drain settles a queued one as the owner ends.
        # The flight's done callback consumes the outcome. Awaiting them could
        # only add to the bound, and gathering them would pass a cancellation
        # of this caller on to every search waiting on a flight. An owner
        # cancelled before its first step never reaches that drain; its done
        # callback fails what was queued for it instead (#1720).
        self._reconnect_flights.clear()
        if caller_cancelled:
            raise asyncio.CancelledError

    async def _do_close(self, *, swallow_errors: bool = False) -> None:
        """Exit the transport/session contexts. Owner-task only (#663)."""
        if self._stack:
            try:
                await self._stack.aclose()
            except Exception:
                if not swallow_errors:
                    raise
                logger.debug("Error closing MCP client stack during reconnect", exc_info=True)
            finally:
                self._stack = None
                self._session = None

    def _ensure_owner(self) -> asyncio.Task[None]:
        """Return the live owner task, (re)creating it if needed.

        Created lazily on the first lifecycle op so constructing the adapter
        in ``app_lifespan`` stays I/O-free (#338). If a previous owner died
        without ``stop()`` (external cancellation), recreate it so the
        adapter degrades to "start can be retried" instead of hanging every
        subsequent caller; the sticky ``_start_attempted`` flag still governs
        whether a retry actually happens.
        """
        owner = self._owner_task
        if owner is None or owner.done():
            if owner is not None and not self._stopped:
                # Stays a WARNING even with a recovered start failure: an
                # outside cancellation whose unwind also failed looks the same.
                failure = self._cancelled_start_failure
                self._cancelled_start_failure = None
                if failure is not None:
                    logger.warning(
                        "LTM adapter owner task exited unexpectedly after a failed start "
                        "(%s) — recreating",
                        self._scrub_exc(failure),
                    )
                else:
                    logger.warning("LTM adapter owner task exited unexpectedly — recreating")
                if self._stack is not None:
                    # Not the usual exit: a cancelled owner closes its own
                    # contexts (#1571), so a stack still set means it ended
                    # without reaching that close. It entered these; their anyio
                    # cancel scopes are affine to that (now-gone) task, so a
                    # replacement owner must NEVER aclose them — doing so
                    # would re-raise the very cross-task cancel-scope error
                    # this design fixes (and ``reconnect`` would swallow it,
                    # leaking the LTM child). Abandon them unclosed instead;
                    # the daemon leak sweep / process exit reaps the child.
                    logger.warning("abandoning MCP client contexts entered by the dead owner task")
                    self._stack = None
                    self._session = None
            if owner is not None:
                # Requests queued for the dead owner are failed, never served
                # by its replacement — as an owner's own exit does (#1720).
                self._on_owner_done(owner)
            owner = asyncio.create_task(self._owner_loop(), name="ltm-adapter-owner")
            owner.add_done_callback(self._on_owner_done)
            self._owner_task = owner
        return owner

    async def _submit(
        self, op: Literal["start", "reconnect"], *, expected_generation: int | None = None
    ) -> None:
        """Marshal a lifecycle op to the owner task and await its outcome."""
        if self._stopped:
            raise RuntimeError("MCP adapter is stopped")
        if self._owner_retiring:
            # A connection that is closing: callers on the reconnect path
            # treat it as the transport failure it is, not a call error.
            raise _LtmConnectionClosed("LTM adapter owner task is closing")
        self._ensure_owner()
        req = _OwnerRequest(
            op, asyncio.get_running_loop().create_future(), expected_generation=expected_generation
        )
        self._requests.put_nowait(req)
        try:
            # ``shield`` so that cancelling the *caller* (SurfacingEngine's
            # timeout) does NOT cancel ``req.fut`` — the
            # owner keeps running the op after the caller leaves, and it must
            # be able to resolve the future (success or failure) so the
            # discard callback below can observe the outcome.
            await asyncio.shield(req.fut)
        except asyncio.CancelledError:
            # The caller was cancelled while the op was queued or in flight.
            # A queued op is flagged so the owner skips it (nobody is waiting
            # for it). An in-flight op is deliberately ABANDONED — left
            # running in the owner task — so a slow LTM start (~9s ONNX model
            # load vs the 3s surfacing timeout, #664) completes and warms
            # ``_session`` for the next caller; cancelling the owner here
            # used to roll back the half-warmed child on every timeout, so
            # the LTM never reached a warm state.
            req.cancel_requested = True
            # The caller is leaving, but the owner may still resolve req.fut
            # (the abandoned op sets a result or an exception, or the
            # queued-skip cancels it). Retrieve that result so it is never
            # reported as unobserved.
            if req.fut.done():
                _discard_future_result(req.fut)
            else:
                req.fut.add_done_callback(_discard_future_result)
            raise

    async def _owner_loop(self) -> None:
        """Serve lifecycle ops in one task so scope enter/exit match (#663)."""
        try:
            while True:
                try:
                    req = await self._requests.get()
                    if req.cancel_requested or req.fut.cancelled():
                        # Caller gave up while queued. Resolve the (shielded,
                        # still-pending) future so it is not left dangling.
                        if not req.fut.done():
                            req.fut.cancel()
                        continue
                    self._current_req = req
                    try:
                        if req.op == "close":
                            await self._do_close()
                            if not req.fut.done():
                                req.fut.set_result(None)
                            return
                        if req.op == "reconnect":
                            # Close-then-start as one atomic op so another
                            # queued op can never interleave between them.
                            await self._do_close(swallow_errors=True)
                        await self._do_start()
                        if req.op == "reconnect":
                            # Clear the flag owner-side: a caller cancelled
                            # mid-reconnect never reaches the clear in
                            # ``_heal_if_needed``, and without this the next
                            # call would run a redundant close+start cycle
                            # against the fresh session just built here.
                            self._needs_reconnect = False
                            if self._dirty_generation == req.expected_generation:
                                self._dirty_generation = None
                        if not req.fut.done():
                            req.fut.set_result(None)
                    except asyncio.CancelledError:
                        # If the cancel did NOT come from this op's caller
                        # (its future would already be cancelled), the caller
                        # is still awaiting — fail its future so it degrades
                        # to ``no_session`` instead of hanging forever. When
                        # the start's rollback kept a failure, the caller gets
                        # that instead; when a streamable HTTP request failed,
                        # it is the request's real error (#1136).
                        if not req.fut.done():
                            req.fut.set_exception(
                                self._cancelled_start_failure
                                or RuntimeError("LTM adapter owner task stopped")
                            )
                        raise
                    except BaseException as exc:
                        if not req.fut.done():
                            req.fut.set_exception(exc)
                        else:
                            # Caller already left (cancelled future) — log
                            # instead of losing the failure entirely.
                            logger.debug(
                                "LTM lifecycle op %s failed after caller left: %s",
                                req.op,
                                self._scrub_exc(exc),
                            )
                        if req.op == "close":
                            # Terminal whatever its outcome: ``stop()`` may have
                            # returned already (#1612), and nothing else would
                            # end an owner left waiting on an empty queue.
                            return
                    finally:
                        self._current_req = None
                except asyncio.CancelledError:
                    # A cancellation inside an op already rolled that op's
                    # stack back in this task. One that arrived between ops
                    # (a signalled shutdown cancels every task, #1571) left
                    # the published session's contexts open, and only this
                    # task can exit them.
                    had_session = await self._close_in_task_after_cancel()
                    if self._stopped:
                        # ``stop()`` cancelled the owner, or began while the
                        # close above ran (a caller timeout never cancels the
                        # owner — it abandons the op, #664). Shutting down, so
                        # end here: ``uncancel``-ing rather than re-raising
                        # lets the owner finish normally, as it does after a
                        # served close.
                        task = asyncio.current_task()
                        if task is not None:
                            while task.uncancel() > 0:
                                pass
                        return
                    if had_session:
                        # Re-arm the single lazy start, now that the session
                        # that spent it is closed; otherwise every later call
                        # would get ``no_session`` for the adapter's lifetime.
                        # Last, so no caller can spend it on this owner.
                        self._start_attempted = False
                    raise
        finally:
            self._owner_retiring = False
            self._current_req = None
            self._fail_queued_requests()

    def _fail_queued_requests(self) -> None:
        """Fail everything still queued with ``_OwnerStoppedUnserved`` so no
        caller hangs on an abandoned future. An explicit ``start()`` raises it;
        a search still preparing its session gets ``no_session`` through
        ``_heal_if_needed``. A future already done is left alone."""
        while not self._requests.empty():
            leftover = self._requests.get_nowait()
            if not leftover.fut.done():
                leftover.fut.set_exception(_OwnerStoppedUnserved("LTM adapter owner task stopped"))

    def _on_owner_done(self, owner: asyncio.Task[None]) -> None:
        """Fail the requests queued for ``owner`` once it has ended (#1720).

        An owner cancelled before its first step never runs its ``finally``,
        so its queue is drained here instead. Only while ``owner`` is still the
        current one: once a replacement exists, the queue holds its requests,
        and ``_ensure_owner`` already drained the dead owner's before creating
        it.
        """
        if self._owner_task is owner:
            self._fail_queued_requests()

    async def _close_in_task_after_cancel(self) -> bool:
        """Exit the contexts a cancelled owner still holds. Owner-task only.

        Returns whether a session was published when the cancellation landed.
        The session is unpublished and the owner marked retiring before the
        first await, so no RPC picks up a connection that is being closed and
        no lifecycle op is queued on an owner that will not serve it. A second
        cancellation cuts the close short; the stack is dropped either way,
        and the leaked-child sweep is what remains for a child it left behind.
        """
        self._owner_retiring = True
        stack, session = self._stack, self._session
        self._stack = None
        self._session = None
        if stack is None:
            return False
        # The cancellation being handled is still counted on this task, and
        # anyio (since 4.16) re-raises a counted native cancellation from the
        # first cancel scope the close exits, cutting the close short (the
        # same unwind #1568 met in the upstream owner). Clear that one request
        # so the close runs to its end; the caller re-raises the original
        # cancellation afterwards. Only that one: any further ``cancel()`` —
        # one that arrived with it, or during the close — still cuts the
        # close short, as a second cancellation should.
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            task.uncancel()
        try:
            await stack.aclose()
        except asyncio.CancelledError:
            logger.warning(
                "LTM adapter owner cancelled again while closing its MCP client contexts"
            )
        except Exception as exc:
            logger.warning(
                "LTM adapter owner could not close its MCP client contexts: %s",
                self._scrub_exc(exc),
            )
        else:
            logger.info("LTM adapter owner cancelled — closed its MCP client contexts in-task")
        return session is not None

    # Transient failure modes that warrant tearing down and rebuilding the
    # connection. stdio pipe failures surface as OSError / EOFError /
    # BrokenPipeError; the sse and streamable_http clients (#398) raise
    # TransportError subclasses (ConnectError, ReadTimeout,
    # RemoteProtocolError, ...) whose MRO has no OSError ancestor — without
    # a transport entry a network blip fell through to the generic handler,
    # which never reconnects, leaving surfacing dead until restart.
    # HTTPStatusError / DecodingError stay OUT: the server answered, so the
    # transport is healthy and reconnecting would mask real errors.
    #
    # BOTH client libraries are listed. The mcp 2.0 SDK issues its requests
    # through ``httpx2``, so that is what a live upstream failure raises now;
    # ``httpx`` stays because this package's own HTTP calls still use it and
    # the two exception hierarchies are unrelated classes.
    _TRANSPORT_ERRORS = (
        OSError,
        ConnectionError,
        EOFError,
        BrokenPipeError,
        asyncio.TimeoutError,
        httpx.TransportError,
        httpx2.TransportError,
    )
    """Exceptions that mean *the connection failed*, so the session must heal.

    ``_LtmConnectionClosed`` is a ``ConnectionError`` and so is already
    covered; it exists because the SDK does not raise one. See ``_rpc``.
    """

    async def _reconnect(self, expected_generation: int | None = None) -> None:
        """Tear down and re-establish the MCP connection.

        Runs close-then-start as one atomic op in the owner task (#663);
        close errors are swallowed there, matching the old stop-then-start
        behavior.
        """
        logger.info(
            "Attempting MCP adapter reconnect via %s to %s",
            self._config.ltm_mcp_transport,
            self._target_display(),
        )
        await self._submit("reconnect", expected_generation=expected_generation)
        logger.info("MCP adapter reconnected successfully")

    def _mark_dirty(self, session: ClientSession, generation: int) -> None:
        """Mark only the currently published session generation as dirty."""
        if self._session is session and self._generation == generation:
            self._dirty_generation = generation
            self._needs_reconnect = True

    def _session_after_reconnect(self) -> ClientSession:
        """The session a reconnect left published, for an RPC's one retry.

        A reconnect can return with none: a cancelled owner unpublished the
        session while the RPC was on it (#1571), so ``_mark_dirty`` ignored
        the failure and no reconnect ran. That is a closed connection, and
        raising it as one sends the caller down its transport-error path.
        """
        session = self._session
        if session is None:
            raise _LtmConnectionClosed("LTM session closed before the retry")
        return session

    def _finish_reconnect_flight(self, generation: int, completed: asyncio.Future[None]) -> None:
        """Observe and evict one completed reconnect flight.

        A failed flight can be replaced for the same generation before its
        callback runs, so remove the mapping only when it still points at the
        completed task.
        """
        _discard_future_result(completed)
        if self._reconnect_flights.get(generation) is completed:
            self._reconnect_flights.pop(generation, None)

    async def _shared_reconnect(self, generation: int) -> None:
        """Join the single reconnect flight for a dirty generation."""
        async with self._reconnect_lock:
            flight = self._reconnect_flights.get(generation)
            if flight is None or flight.done():
                flight = asyncio.create_task(
                    self._reconnect_generation(generation),
                    name=f"ltm-reconnect-generation-{generation}",
                )

                def finish(completed: asyncio.Future[None]) -> None:
                    self._finish_reconnect_flight(generation, completed)

                flight.add_done_callback(finish)
                self._reconnect_flights[generation] = flight
        await asyncio.shield(flight)

    async def _reconnect_generation(self, generation: int) -> None:
        if self._dirty_generation != generation:
            return
        await self._reconnect(generation)
        # Normally the owner clears these atomically with publishing the new
        # session. Keep this idempotent fallback for injected/test lifecycle
        # implementations that replace ``_reconnect`` itself.
        if self._dirty_generation == generation:
            self._dirty_generation = None
            self._needs_reconnect = False

    async def _rpc(
        self,
        session: ClientSession,
        generation: int,
        tool: str,
        args: dict[str, Any],
        *,
        trace_id: str | None = None,
    ) -> Any:
        """Run one RPC. An ordinary caller cancellation leaves the session usable.

        This used to retire the session generation when a call was cancelled
        mid-flight, on the assumption that an abandoned request leaves the
        stdio stream in an unknown state. Under the ``mcp>=2.0`` floor that is
        no longer true, and once callers overlap it is actively harmful.

        The SDK's dispatcher owns request-id correlation: on caller
        cancellation it sends the peer a courtesy ``cancelled`` notification
        and pops **only this request's** waiter, so a late reply is dropped
        rather than mistaken for someone else's. Nothing about the framing or
        the other in-flight requests changes.

        Retiring the generation, by contrast, makes the next caller reconnect
        — which closes the transport out from under every sibling RPC still
        using it. While the daemon serialized surfacing there was never a
        sibling, so the cost was invisible; with
        ``daemon.max_concurrent_ltm_ops`` above 1 (#874) one request's timeout
        would fail unrelated requests with "Connection closed".

        A session that really is broken still heals: every RPC call site marks
        the generation dirty on a transport error and reconnects there. That is
        the signal to act on — an error from the transport, not the caller
        changing its mind.

        This is also where a surfacing call is marked as having reached the
        LTM (#994): the caller's per-request ledger, if one is open, learns
        that a round trip was issued here and not at any earlier stage, so a
        heal that failed before this point leaves no mark.

        Only a *search* marks. The daemon's percentiles answer "how long does a
        warm search take", and this method also carries the scratch, proposal
        and access-boost mutations a surfacing call makes around the search --
        marking those would make a request whose search never went out look
        like one that did, purely because some later bookkeeping RPC did. The
        current call graph happens to search first, so the wrong version is
        right by accident today; naming the two actions here is what keeps it
        right when the order changes.

        ``trace_id`` travels in the request ``_meta`` (``utils/trace_meta.py``),
        never in ``args``: those are the tool's input, and a strict server
        rejects keys its schema does not declare (#1813). An untraced call keeps
        the two-argument shape.
        """
        if tool == "mem_search" or (tool == "mem_do" and args.get("action") == "context_compose"):
            record_search_rpc()
        try:
            meta = trace_request_meta(trace_id)
            if meta is None:
                return await session.call_tool(tool, args)
            return await session.call_tool(tool, args, meta=meta)
        except MCPError as exc:
            # A dead peer reaches us as ``MCPError(CONNECTION_CLOSED)``, which
            # inherits from ``Exception`` and not from ``OSError`` — so
            # ``_TRANSPORT_ERRORS`` never saw it and every call site fell
            # through to its generic handler, returning ``call_error`` without
            # marking the session for reconnect. The adapter then stayed
            # attached to a closed session for the life of the process: a
            # daemon whose LTM child died served ``call_error`` forever.
            #
            # Translated here rather than added to ``_TRANSPORT_ERRORS``,
            # because only this code means the connection failed. Every other
            # ``MCPError`` is the peer answering — a protocol or tool error —
            # and reconnecting over one would rebuild a healthy session.
            if getattr(exc, "code", None) == CONNECTION_CLOSED:
                raise _LtmConnectionClosed(str(exc)) from exc
            raise

    async def _heal_if_needed(self) -> bool:
        """Ready the session for the next RPC.

        Three transitions:

        * No session yet → lazy-start the LTM client. First concurrent
          caller wins; a failed connection attempt is sticky for this
          adapter's lifetime to avoid respawning the LTM subprocess on every
          cycle (matches the prior single-shot ``app_lifespan`` behavior).
          A start its owner never served leaves the gate armed (#1720).
        * Session marked for reconnect (#290) → tear down and rebuild
          before the RPC.
        * Healthy session → fast path, no I/O.

        Returns ``True`` when the session is ready, ``False`` when
        callers should treat the adapter as unavailable.
        """
        if self._stopped:
            # Not even a wait on ``_start_lock``: its holder may be waiting on
            # an owner that outlives ``stop()`` (#1612).
            return False
        if self._owner_retiring:
            # The owner is closing the session after a cancellation (#1571).
            # Report unavailable without queueing on it or spending the lazy
            # start; the owner re-arms that start once it is gone.
            return False
        # Heal a dirty generation before considering the session-less lazy
        # start path. A failed reconnect may have closed the old session; the
        # dirty marker must remain retryable instead of becoming sticky-off.
        if self._needs_reconnect and self._dirty_generation is None:
            # Compatibility for state restored by older callers/tests; all
            # new dirty writes go through ``_mark_dirty``.
            self._dirty_generation = self._generation
        dirty_generation = self._dirty_generation
        if dirty_generation is not None:
            try:
                await self._shared_reconnect(dirty_generation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Lazy reconnect failed: %s", self._scrub_exc(exc))
                return False
            return self._session is not None

        if self._session is None:
            async with self._start_lock:
                # Re-check under lock: another coroutine may have raced
                # us through start() while we were waiting on the lock.
                if self._session is not None:
                    return True
                if self._start_attempted or self._owner_retiring:
                    # Retiring: this waiter queued on the lock before a
                    # cancelled owner began closing (#1571); spending the
                    # start on that owner would only have it refused.
                    return False
                self._start_attempted = True
                try:
                    await self.start()
                except asyncio.CancelledError:
                    # The caller's timeout cancelled us mid-init
                    # (SurfacingEngine bounds adapter calls with its
                    # own timeout). The in-flight start keeps
                    # running abandoned in the owner task (#664); reset
                    # the sticky flag so the next call re-enters this
                    # path instead of short-circuiting — its start op
                    # then either no-ops on ``_do_start``'s session
                    # guard (the abandoned start succeeded) or genuinely
                    # retries (it failed). Propagate per the cooperative
                    # cancellation contract (#290).
                    self._start_attempted = False
                    raise
                except _OwnerStoppedUnserved:
                    # The owner ended before it served this start, so the
                    # single lazy start was never spent: re-arm it, as the
                    # cancelled caller above does (#1720). A stopped adapter
                    # refuses the next submit anyway.
                    self._start_attempted = False
                    logger.info("Lazy MCP adapter start not served: owner task stopped")
                    return False
                except Exception as exc:
                    logger.warning(
                        "Lazy MCP adapter start failed — surfacing disabled: %s",
                        self._scrub_exc(exc),
                    )
                    return False
                # Re-read, not assumed: the owner can publish, resolve the
                # start, and be cancelled (unpublishing again, #1571) before
                # this caller resumes.
                return self._session is not None
        return True

    async def search(
        self,
        query: str,
        top_k: int | None = None,
        namespace: str | list[str] | None = None,
        context_window: int | None = None,
        *,
        trace_id: str | None = None,
        **kwargs: Any,
    ) -> tuple[list[RemoteSearchResult], list[str], SearchOutcome]:
        """Call mem_search on the remote server and parse results.

        Returns ``(results, hints, outcome)``. ``hints`` carries parent-side
        trust-UX annotations from the structured format (parent PR #231)
        and is always ``[]`` for the compact format or when the call
        fails. ``outcome`` lets the engine distinguish "LTM unavailable"
        from "LTM call failed" from "parser hit an empty response" from
        "call OK, zero hits" (#295) — every failure path used to collapse
        to ``([], [])`` and looked identical to a healthy empty
        namespace. Callers that don't care about hints/outcome should
        still accept the tuple to stay compatible with mypy's inferred
        signature.
        """
        if not await self._heal_if_needed():
            return [], [], "no_session"
        # ``_heal_if_needed`` guarantees a live session on True; the asserts
        # make that invariant visible to mypy (``self._session`` is typed
        # ``ClientSession | None``).
        assert self._session is not None
        session = self._session
        generation = self._generation

        args: dict[str, Any] = {"query": query}
        if top_k is not None:
            args["top_k"] = top_k
        if namespace is not None:
            # Core's mem_search accepts str|None; normalize lists to
            # comma-separated strings which NamespaceFilter.parse() handles.
            args["namespace"] = ",".join(namespace) if isinstance(namespace, list) else namespace
        if context_window is not None and context_window > 0:
            args["context_window"] = context_window
        # Pinned, not re-read after the await: ``_negotiate_format`` replaces
        # this on every (re)connect, and a reconnect can now run while this RPC
        # is in flight (#874). Reading it again below would let a reply that was
        # requested as structured be parsed as compact, or the reverse — a
        # parse error on a perfectly good answer.
        parser = self._parser
        # Pinned with the parser for the same reason: the bucket ceiling must
        # come from the profile of the session that scores this request, and
        # ``_negotiate_format`` rewrites the profile on every (re)connect.
        score_ceiling = rrf_score_ceiling(self._runtime_profile)
        if isinstance(parser, StructuredResultParser):
            args["output_format"] = "structured"
        self._refresh_rerank_arg(args)

        try:
            result = await self._rpc(session, generation, "mem_search", args, trace_id=trace_id)
        except self._TRANSPORT_ERRORS as exc:
            logger.warning("MCP transport error, attempting reconnect: %s", self._scrub_exc(exc))
            self._mark_dirty(session, generation)
            retry_session = session
            retry_generation = generation
            try:
                await self._shared_reconnect(generation)
                retry_session = self._session_after_reconnect()
                retry_generation = self._generation
                # The retry is a fresh request under whatever the reconnect
                # negotiated, so re-pin — and re-shape the format argument with
                # it, since a downgrade to compact must not leave the old
                # ``output_format`` on the retried call.
                parser = self._parser
                score_ceiling = rrf_score_ceiling(self._runtime_profile)
                if isinstance(parser, StructuredResultParser):
                    args["output_format"] = "structured"
                else:
                    args.pop("output_format", None)
                self._refresh_rerank_arg(args)
                result = await self._rpc(
                    retry_session, retry_generation, "mem_search", args, trace_id=trace_id
                )
            except asyncio.CancelledError:
                raise
            except self._TRANSPORT_ERRORS as retry_exc:
                self._mark_dirty(retry_session, retry_generation)
                logger.warning(
                    "MCP mem_search failed after reconnect: %s", self._scrub_exc(retry_exc)
                )
                return [], [], "transport_error"
            except Exception as retry_exc:
                # Upstream LTM is unreachable; surfacing will return empty.
                logger.warning(
                    "MCP mem_search failed after reconnect: %s", self._scrub_exc(retry_exc)
                )
                return [], [], "transport_error"
        except Exception as exc:
            logger.warning("MCP mem_search failed: %s", self._scrub_exc(exc))
            return [], [], "call_error"

        # MagicMock/fake results often omit the optional field and fabricate a
        # truthy attribute on access. Only the protocol's literal boolean true
        # is an error envelope.
        if getattr(result, "is_error", False) is True:
            logger.warning("MCP mem_search returned isError=true")
            return [], [], "upstream_error"

        # Parse text response into results
        # ``result.content or []`` tolerates spec-noncompliant upstreams that
        # return ``None`` instead of an empty list (mirrors PR #114 in proxy).
        # ``c.text or ""`` further tolerates ``TextContent.text=None`` from
        # spec-noncompliant servers (mirrors manager.py:1042). The ``cast``
        # narrows the call_tool union (TextContent | Image | Audio | …) to
        # the branch the ``c.type == "text"`` filter already selects.
        text_parts = [
            cast(TextContent, c).text or "" for c in (result.content or []) if c.type == "text"
        ]
        if not text_parts:
            return [], [], "empty_content"

        text = "\n".join(text_parts)
        if not text.strip():
            return [], [], "empty_content"
        if isinstance(parser, StructuredResultParser):
            results, hints, valid = parser.parse_checked(
                text, max_content_chars=self._config.result_content_max_chars
            )
            if not valid:
                return [], [], "parse_error"
        else:
            results, hints = parser.parse(
                text, max_content_chars=self._config.result_content_max_chars
            )
        for r in results:
            if r.score_scale == "rrf":
                r.score_ceiling = score_ceiling
        outcome: SearchOutcome = "ok" if results else "empty_results"
        return results, hints, outcome

    async def _call_mem_do(
        self,
        action: str,
        params: dict[str, Any],
        *,
        trace_id: str | None = None,
        refresh_params: Callable[[dict[str, Any]], None] | None = None,
    ) -> Any:
        """Call a negotiated core action with the standard reconnect contract.

        ``refresh_params`` re-derives session-dependent keys in *params*
        right before each send: the retry below reuses the caller's dict
        after a reconnect that may have re-negotiated against a different
        core (see ``_refresh_rerank_arg``).
        """
        if not await self._heal_if_needed():
            raise RuntimeError("LTM session unavailable")
        assert self._session is not None
        session = self._session
        generation = self._generation
        args: dict[str, Any] = {"action": action, "params": params}
        if refresh_params is not None:
            refresh_params(params)
        try:
            return await self._rpc(session, generation, "mem_do", args, trace_id=trace_id)
        except self._TRANSPORT_ERRORS:
            self._mark_dirty(session, generation)
            await self._shared_reconnect(generation)
            retry_session = self._session_after_reconnect()
            retry_generation = self._generation
            if refresh_params is not None:
                refresh_params(params)
            try:
                return await self._rpc(
                    retry_session, retry_generation, "mem_do", args, trace_id=trace_id
                )
            except self._TRANSPORT_ERRORS:
                self._mark_dirty(retry_session, retry_generation)
                raise

    @staticmethod
    def _result_text(result: Any) -> str:
        """Join Core's text blocks, escaping any lone surrogate they carry.

        The MCP SDK decodes a ``"\\ud800"`` escape off the wire into a raw code
        unit, so Core's reply can hand us text that raises at the next encode —
        including the one ``TextContent`` performs when this text is forwarded
        into an STM tool response. Escaping on the way in makes every consumer
        of this string total (#761). Clean text is returned unchanged.
        """
        parts = [
            escape_lone_surrogates(cast(TextContent, item).text or "")
            for item in (getattr(result, "content", None) or [])
            if item.type == "text"
        ]
        return "\n".join(parts)

    async def context_compose(
        self,
        query: str,
        *,
        agent_id: str | None = None,
        max_chars: int = 3000,
        top_k: int = 10,
        namespace: str | list[str] | None = None,
        context_window: int | None = None,
        trace_id: str | None = None,
    ) -> ContextComposeResult | None:
        """Return a pinned-first structured bundle when core advertises it.

        ``None`` means only "core has no compose surface"; the caller then asks
        ``search``. A session that cannot be readied raises instead: returning
        ``None`` there sent the engine to ``search``, whose own heal retried
        the failed reconnect a second time inside the same call.
        """
        if not await self._heal_if_needed():
            raise LtmTransportError("core context_compose has no ready session")
        # Pinned for the same reason as ``search``'s parser: a reconnect can
        # renegotiate this while the RPC is in flight (#874), and the reply must
        # be read under the schema that asked for it.
        compose_schema = self._capabilities.context_compose_schema
        if compose_schema < 2:
            return None
        params: dict[str, Any] = {
            "query": query,
            "max_chars": max_chars,
            "top_k": top_k,
            "namespace": namespace,
            "context_window": context_window,
        }
        if agent_id:
            params["agent_id"] = agent_id
        # ``_call_mem_do`` calls ``refresh_params`` right before each send,
        # including the retry on a new session, so the ceiling recorded here is
        # the one of the session that served the reply (see ``search``).
        score_ceiling = rrf_score_ceiling(None)

        def refresh(send_params: dict[str, Any]) -> None:
            nonlocal score_ceiling
            self._refresh_rerank_arg(send_params)
            score_ceiling = rrf_score_ceiling(self._runtime_profile)

        try:
            result = await self._call_mem_do(
                "context_compose",
                params,
                trace_id=trace_id,
                refresh_params=refresh,
            )
        except self._TRANSPORT_ERRORS as exc:
            raise LtmTransportError("core context_compose transport unavailable") from exc
        if getattr(result, "is_error", False) is True:
            raise RuntimeError("core context_compose returned isError=true")
        try:
            payload = _core_json_loads(self._result_text(result))
        except (ValueError, TypeError, RecursionError) as exc:
            raise ResponseShapeError("core context_compose returned malformed JSON") from exc
        if not isinstance(payload, dict):
            raise ResponseShapeError("core context_compose result is not an object")
        raw_pinned, raw_retrieved = require_context_compose_lists(
            payload,
            origin="core context_compose",
            schema=compose_schema,
        )

        # Compose schema 4 (core #1796) names the base scale of the retrieved
        # scores on the bundle envelope, omitting both keys when ``retrieved``
        # is empty. Read opportunistically (no schema gate — a pre-#1796 core
        # never emits them, matching the ``mem_search`` structured parser).
        score_scale = read_score_scale_hint(payload.get("score_scale"))
        reranker = read_score_scale_hint(payload.get("reranker"))
        bundle_ceiling = score_ceiling if score_scale == "rrf" else None

        pinned: list[RemoteSearchResult] = []
        for item in raw_pinned:
            validate_compose_item(item, pinned=True)
            if _has_unencodable_identity(item, "block_id", "id"):
                logger.warning(
                    "Dropping a core context_compose pinned item whose id is not UTF-8-encodable"
                )
                continue
            entry = RemoteSearchResult(
                item["content"][: self._config.result_content_max_chars],
                1.0,
                source=item.get("source_path") or item.get("block_id") or "pinned",
                namespace=item.get("scope") or "default",
                pinned=True,
            )
            block_id = item.get("block_id") or item.get("id")
            if isinstance(block_id, str) and block_id:
                entry.chunk.id = block_id
            pinned.append(entry)

        retrieved: list[RemoteSearchResult] = []
        for item in raw_retrieved:
            validate_compose_item(item, pinned=False)
            if _has_unencodable_identity(item, "id", "chunk_id"):
                logger.warning(
                    "Dropping a core context_compose retrieved item whose id is not UTF-8-encodable"
                )
                continue
            context = None
            if compose_schema >= 3 and "context" in item:
                context = decode_context_compose_context(
                    item["context"],
                    max_content_chars=self._config.result_content_max_chars,
                    context_window=context_window,
                )
            content_cap = self._config.result_content_max_chars
            entry = RemoteSearchResult(
                item["content"][:content_cap],
                safe_float(item.get("score"), 0.0),
                source=item.get("source") or "unknown",
                namespace=item.get("namespace") or "default",
                context=context,
                score_scale=score_scale,
                reranker=reranker,
                score_ceiling=bundle_ceiling,
            )
            if self._skip_frontmatter:
                # After construction, as in ``StructuredResultParser``.
                entry.chunk.content = skip_leading_frontmatter(item["content"])[:content_cap]
            memory_id = item.get("id") or item.get("chunk_id")
            if isinstance(memory_id, str) and memory_id:
                entry.chunk.id = memory_id
            retrieved.append(entry)

        raw_warnings = payload.get("warnings", [])
        raw_omitted = payload.get("omitted_block_ids", [])
        warnings = tuple(str(v) for v in raw_warnings) if isinstance(raw_warnings, list) else ()
        omitted = tuple(str(v) for v in raw_omitted) if isinstance(raw_omitted, list) else ()
        return ContextComposeResult(
            pinned=tuple(pinned),
            retrieved=tuple(retrieved),
            warnings=warnings,
            omitted_block_ids=omitted,
            score_scale=score_scale,
            reranker=reranker,
            score_ceiling=bundle_ceiling,
        )

    async def candidate_propose(
        self,
        content: str,
        *,
        source: str,
        source_ref: str,
        idempotency_key: str,
        trace_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Submit a pending review candidate; never fall back to direct mem_add."""
        if not await self._heal_if_needed():
            raise RuntimeError("LTM session unavailable")
        if self._capabilities.candidate_propose_schema < 1:
            return None
        result = await self._call_mem_do(
            "candidate_propose",
            {
                "content": content,
                "source": source,
                "source_ref": source_ref,
                "idempotency_key": idempotency_key,
            },
            trace_id=trace_id,
        )
        if getattr(result, "is_error", False) is True:
            raise RuntimeError("core candidate_propose returned isError=true")
        try:
            payload = _core_json_loads(self._result_text(result))
        except (ValueError, TypeError, RecursionError) as exc:
            raise ResponseShapeError("core candidate_propose returned malformed JSON") from exc
        if not isinstance(payload, dict):
            raise ResponseShapeError("core candidate_propose result is not an object")
        return payload

    async def increment_access(self, chunk_ids: list[str], *, trace_id: str | None = None) -> None:
        """Boost the access_count of the given chunks via mem_do(increment_access).

        Used by ``SurfacingEngine.handle_feedback`` when an agent rates a
        surfaced memory as ``helpful``. Failures are silent (debug log
        only) — feedback recording itself must never depend on the boost
        round trip succeeding.
        """
        if not chunk_ids:
            return
        if not await self._heal_if_needed():
            return
        assert self._session is not None  # ``_heal_if_needed`` guarantees live session
        session = self._session
        generation = self._generation

        call_args: dict[str, Any] = {
            "action": "increment_access",
            "params": {"chunk_ids": chunk_ids},
        }

        try:
            await self._rpc(session, generation, "mem_do", call_args, trace_id=trace_id)
        except self._TRANSPORT_ERRORS as exc:
            logger.warning(
                "MCP transport error in increment_access; not replaying the additive "
                "mutation, reconnecting for the next call: %s",
                self._scrub_exc(exc),
            )
            self._mark_dirty(session, generation)
            try:
                await self._shared_reconnect(generation)
            except asyncio.CancelledError:
                raise
            except Exception as reconnect_exc:
                logger.debug(
                    "MCP reconnect after increment_access failure failed: %s",
                    self._scrub_exc(reconnect_exc),
                )
        except Exception as exc:
            logger.debug("MCP mem_do(increment_access) failed: %s", self._scrub_exc(exc))

    async def scratch_list(self, *, trace_id: str | None = None) -> list[dict]:
        """Fetch working memory entries via mem_do(action="scratch_get").

        The remote core's ``mem_scratch_get`` returns a human-readable
        listing when called with no key. We parse it back into the
        ``[{"key": ..., "value": ...}, ...]`` shape that
        :class:`SurfacingFormatter` expects.

        Returns an empty list if the session is not started, the call
        fails, or working memory is empty — surfacing must always be
        able to silently skip session-context injection without losing
        the LTM hits.
        """
        if not await self._heal_if_needed():
            return []
        assert self._session is not None  # ``_heal_if_needed`` guarantees live session
        session = self._session
        generation = self._generation

        call_args: dict[str, Any] = {"action": "scratch_get", "params": {}}

        try:
            result = await self._rpc(session, generation, "mem_do", call_args, trace_id=trace_id)
        except self._TRANSPORT_ERRORS as exc:
            logger.warning(
                "MCP transport error in scratch_list, reconnecting: %s", self._scrub_exc(exc)
            )
            self._mark_dirty(session, generation)
            retry_session = session
            retry_generation = generation
            try:
                await self._shared_reconnect(generation)
                retry_session = self._session_after_reconnect()
                retry_generation = self._generation
                result = await self._rpc(
                    retry_session, retry_generation, "mem_do", call_args, trace_id=trace_id
                )
            except asyncio.CancelledError:
                raise
            except self._TRANSPORT_ERRORS:
                self._mark_dirty(retry_session, retry_generation)
                return []
            except Exception:
                return []
        except Exception as exc:
            logger.debug("MCP mem_do(scratch_get) failed: %s", self._scrub_exc(exc))
            return []

        # ``result.content or []`` tolerates spec-noncompliant upstreams that
        # return ``None`` instead of an empty list (mirrors PR #114 in proxy).
        # ``c.text or ""`` further tolerates ``TextContent.text=None`` from
        # spec-noncompliant servers; see ``search()`` for the full rationale.
        text_parts = [
            cast(TextContent, c).text or "" for c in (result.content or []) if c.type == "text"
        ]
        if not text_parts:
            return []

        return self._parse_scratch_list("\n".join(text_parts))

    @staticmethod
    def _parse_scratch_list(text: str) -> list[dict]:
        """Parse ``mem_scratch_get`` listing output into entry dicts.

        Expected format from core (mem_scratch_get with key=None)::

            Working memory: 2 entries

              key1: value preview... (expires: 2026-04-09T12:00:00) [promoted]
              key2: another value...

        Each entry line starts with two leading spaces. The trailing
        ``...`` marker is stripped (core always appends it after the
        truncated preview); ``(expires: ...)`` and ``[promoted]`` are
        captured into optional fields.

        Keys may contain ``: `` (e.g., ``db: config``).  Core always
        appends ``...`` after the value preview, so we split from the
        right at the *last* ``: `` that precedes a value ending in
        ``...`` (or metadata).  If the text has no trailing ``...``,
        fall back to the first ``: `` split (best-effort).
        """
        if not text or "Working memory is empty" in text:
            return []

        entries: list[dict] = []
        for line in text.splitlines():
            if not line.startswith("  "):
                continue
            body = line[2:]

            # Best-effort key/value split.  Core always appends "..."
            # after the value preview, so look for the last ": " that
            # sits before trailing markers.  Fall back to first ": ".
            if "..." in body:
                # Find the ": " closest to the trailing "..." marker
                trail_pos = body.rfind("...")
                sep_pos = body.rfind(": ", 0, trail_pos)
                if sep_pos < 0:
                    sep_pos = body.find(": ")
            else:
                sep_pos = body.find(": ")

            if sep_pos < 0:
                continue
            key = body[:sep_pos]
            rest = body[sep_pos + 2 :]

            value_part = rest
            promoted = False
            if value_part.endswith(" [promoted]"):
                value_part = value_part[: -len(" [promoted]")]
                promoted = True

            expires_at: str | None = None
            expires_match = re.search(r"\s*\(expires:\s*([^)]+)\)\s*$", value_part)
            if expires_match:
                expires_at = expires_match.group(1)
                value_part = value_part[: expires_match.start()]

            if value_part.endswith("..."):
                value_part = value_part[:-3]

            entry: dict = {"key": key, "value": value_part}
            if expires_at is not None:
                entry["expires_at"] = expires_at
            if promoted:
                entry["promoted"] = True
            entries.append(entry)

        return entries

    @staticmethod
    def _parse_results(text: str) -> list[RemoteSearchResult]:
        """Parse mem_search formatted output into RemoteSearchResult objects.

        Delegates to :class:`CompactResultParser`. Kept as a static method
        for backward compatibility with existing tests and callers.
        Compact parser never emits hints; this helper drops the second
        tuple slot and returns only the results list.
        """
        results, _ = _compact_parser.parse(text)
        return results

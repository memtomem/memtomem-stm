"""Proxy manager — upstream MCP server connection, tool discovery, and forwarding."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import inspect
import json
import logging
import math
import sqlite3
import threading
import time as _time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterable, Mapping
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from pathlib import Path

    from mcp.types import CallToolResult

    from memtomem_stm.proxy.cache import ProxyCache
    from memtomem_stm.proxy.pending_store import PendingStore
    from memtomem_stm.proxy.protocols import FileIndexer
    from memtomem_stm.proxy.relevance import RelevanceScorer
    from memtomem_stm.proxy.selection_log import SelectionTelemetryLog
    from memtomem_stm.surfacing.engine import SurfacingEngine
    from memtomem_stm.surfacing.observability import SkipReason

import httpx2
from mcp import ClientSession
from mcp import types as mcp_types
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import BaseModel, ValidationError

from memtomem_stm.observability.tracing import traced
from memtomem_stm.proxy import tool_name_budget
from memtomem_stm.proxy._locks import LockTimeoutError, bounded_lock
from memtomem_stm.proxy.cache import response_carries_transient_key
from memtomem_stm.proxy.cleaning import DefaultContentCleaner
from memtomem_stm.proxy.compression import (
    HybridCompressor,
    LLMCompressor,
    SchemaPruningCompressor,
    SelectiveCompressor,
    SensitivePayloadNotStored,
    SkeletonCompressor,
    TruncateCompressor,
    auto_select_strategy,
    count_markdown_headings,
    get_compressor,
    payload_has_credentials,
    same_json,
    text_block_has_credentials,
)
from memtomem_stm.proxy.config import (
    CleaningConfig,
    CompressionStrategy,
    ConfigFileStamp,
    EnvOverlayResult,
    ExposureProfile,
    ExtractionConfig,
    ExtractionStrategy,
    HybridConfig,
    LLMCompressorConfig,
    ProgressiveConfig,
    ProxyConfig,
    ProxyConfigLoader,
    RelevanceScorerConfig,
    SelectiveConfig,
    TailMode,
    TokenEstimationMode,
    ToolgraphConfig,
    TransportType,
    UpstreamServerConfig,
    effective_compression_pair,
    effective_delivery_format,
    effective_max_result_chars,
    effective_token_estimation_mode,
)
from memtomem_stm.proxy.delivery import (
    DeliveryBudgetExceeded,
    DeliveryError,
    DeliveryFormat,
    DeliveryText,
    continuation_budget,
    delivery_budget,
    delivery_format,
    delivery_json,
    delivery_result,
    delivery_scope,
    delivery_size,
    error_result,
    fit_progressive,
    plain_result_fits,
    progressive_envelope,
    require_progressive_continuation,
    apply_text_block,
    text_block_metadata,
    text_block_overhead,
    wire_json,
    with_text_block,
)
from memtomem_stm.proxy.extraction import FactExtractor
from memtomem_stm.proxy.index_observability import IndexObservability
from memtomem_stm.proxy.memory_ops import (
    AutoIndexOutcome,
    ExtractOutcome,
    auto_index_response,
    compose_index_footer,
    extract_and_store,
    format_fact_md,
    index_content_matches_privacy,
)
from memtomem_stm.proxy.metadata_recovery import (
    DEFAULT_RECOVERY_PAGE_CHARS,
    RecoveryPage,
    RecoveryPart,
    RecoverySnapshot,
    metadata_page,
)
from memtomem_stm.proxy.metrics import (
    MAX_ERROR_MESSAGE_CHARS,
    METADATA_BYPASS_STRATEGY,
    STRUCTURED_BYPASS_STRATEGY,
    CallMetrics,
    ErrorCategory,
    TokenTracker,
    context_query_source,
    format_error_message_from_exc,
)
from memtomem_stm.proxy.pipeline_stages import (
    CompressionResult,
    ExtractResult,
    FetchResult,
    IndexResult,
    ShapedResponse,
    ShapePassthrough,
)
from memtomem_stm.proxy.privacy import CREDENTIAL_PATTERNS as PRIVACY_CREDENTIAL_PATTERNS
from memtomem_stm.proxy.progressive import (
    ProgressiveChunker,
    ProgressiveResponse,
    ProgressiveStoreAdapter,
)
from memtomem_stm.proxy.progressive_reads import ProgressiveReadsTracker
from memtomem_stm.proxy.relevance import MemoizedScorer, scorer_fallback_scope
from memtomem_stm.proxy.token_estimate import approx_tokens
from memtomem_stm.proxy.tool_eligibility import (
    REASON_CONFIG_HIDDEN,
    REASON_PROFILE_EXCLUDED,
    REASON_REGISTRATION_DECLINED,
    REASON_TOOLGRAPH_AGENT_NOT_FOUND,
    REASON_TOOLGRAPH_DRIFTED,
    REASON_TOOLGRAPH_PROTOCOL_ERROR,
    REASON_TOOLGRAPH_UNCONSULTED,
    REASON_TOOLGRAPH_UNMAPPED,
    REASON_TOOLGRAPH_UNREACHABLE,
    ExposureCandidate,
    InterpretedVerdict,
    compute_health_flags,
    filter_tools,
    interpret_verdict,
    parse_graph_features,
    sanitize_graph_facts_row,
)
from memtomem_stm.proxy.tool_metadata import (
    DescriptionBudget,
    advertised_source_text,
    compose_description,
    convention_suffix,
    distill_schema,
    hint_text,
    truncate_description,
)
from memtomem_stm.proxy.tool_relevance import (
    build_candidate_features,
    compose_risk_penalty,
    derive_query,
    make_ranker,
    penalty_source,
)
from memtomem_stm.proxy.toolgraph_bundle import (
    PolicyBundleError,
    PolicySnapshot,
    bundle_provenance_warnings,
    load_policy_bundle,
    tool_contract_digest,
)
from memtomem_stm.proxy.toolgraph_cache import GraphConsultCache
from memtomem_stm.proxy.toolgraph_provider import (
    TRANSPORT_ERRORS as TOOLGRAPH_TRANSPORT_ERRORS,
)
from memtomem_stm.proxy.toolgraph_provider import (
    ToolgraphConsultAdapter,
    ToolgraphConsultError,
    ToolgraphProtocolError,
    ToolgraphUnreachableError,
    validate_toolgraph_identifier,
)
from memtomem_stm.surfacing.surfaced_text import SurfacedText, added_chars
from memtomem_stm.utils.anyio_shutdown import is_only_cancellation
from memtomem_stm.utils.circuit_breaker import CircuitBreaker
from memtomem_stm.utils.display import _disp
from memtomem_stm.utils.local_key import LocalKeyError
from memtomem_stm.utils.json_out import escape_lone_surrogates, scrub_lone_surrogates
from memtomem_stm.utils.json_size import json_utf8_size, json_utf8_size_async
from memtomem_stm.utils.keyed_locks import KeyedLocks
from memtomem_stm.utils.tool_listing import list_all_tools
from memtomem_stm.utils.trace_meta import trace_request_meta
from memtomem_stm.utils.mcp_transport import (
    SSE_READ_TIMEOUT_SECONDS,
    BoundedReadStream,
    CorrelatingWriteStream,
    ResponseCorrelator,
    current_response_size,
    is_inbound_message_too_large_error,
    measured_response,
    streamable_http_transport,
)
from memtomem_stm.utils.redact import (
    diagnostic_url,
    exception_summary,
    root_cause_exc,
)

# JSON-RPC error codes that indicate bad input, not connection problems.
# Retrying these wastes time and can damage the connection.
_NO_RETRY_CODES = {-32600, -32601, -32602, -32603}  # INVALID_REQUEST/METHOD/PARAMS/INTERNAL

# ToolError message for an upstream isError result whose content carries no
# text at all (non-text-only or empty). ToolError is text-only, so this
# placeholder is the best signal we can propagate; the non-text blocks and any
# structuredContent/_meta on the errored result are dropped (structured-error
# propagation is deferred with structured-result caching).
_NON_TEXT_ERROR_TEXT = "[upstream error: non-text error content]"


def _upstream_error_row_text(result: Any) -> str:
    """The ``proxy_metrics.error_message`` text for an upstream ``isError`` result.

    The upstream wrote that text and it can quote STM's request back — a URL
    query token, an ``args`` value, part of a header. What the client receives
    is unchanged by this (the MCP channel for correcting a call); the persisted
    copy, which outlives the conversation, keeps only its length, or the
    non-text placeholder when there is no text (#1084).

    The count is over the result's own text blocks, which is what the client
    receives — not the shaped ``original_text``, which the ``max_upstream_chars``
    guard may cut and extend with its notice.
    """
    chars = sum(
        len(getattr(block, "text", None) or "")
        for block in result.content or []
        if getattr(block, "type", None) == "text"
    )
    if not chars:
        return _NON_TEXT_ERROR_TEXT
    return f"upstream isError ({chars} chars)"


logger = logging.getLogger(__name__)

#: ``(server, tool, resolved_ttl, config_fingerprint)`` that a call on the
#: disabled-cache path (resolved TTL ``<= 0``) pinned before its first await,
#: for ``ProxyManager._invalidate_disabled_cache`` (#1773). Both values read
#: ``ProxyManager._connections``; once ``stop()`` clears it mid-call, resolving
#: them again falls back to the global TTL and an empty fingerprint, so the
#: delete would be skipped or would target a key no row is stored under.
_DISABLED_CACHE_PIN: contextvars.ContextVar[tuple[str, str, float | None, str] | None] = (
    contextvars.ContextVar("stm_disabled_cache_pin", default=None)
)


def _describe_llm_destination(llm: LLMCompressorConfig) -> str:
    """Human-readable provider + endpoint for the #610 startup warning."""
    if llm.base_url:
        return f"{llm.provider.value} ({diagnostic_url(llm.base_url)})"
    return llm.provider.value


def _llm_compression_leaks(
    compression: CompressionStrategy, llm: LLMCompressorConfig | None
) -> bool:
    """True when an LLM_SUMMARY path will send raw text UNSCANNED off-machine.

    Requires an explicit ``llm_summary`` strategy (``auto`` resolves at runtime
    and would produce noisy static false positives), an attached LLM config
    with the privacy scan disabled, and an external destination (#610).
    """
    return (
        compression == CompressionStrategy.LLM_SUMMARY
        and llm is not None
        and not llm.privacy_scan_enabled
        and llm.is_external_destination()
    )


# Errors the tool-graph consult treats as "graph unreachable" → on_unreachable.
# ``eligible_tools()`` already wraps transport failures into
# ``ToolgraphUnreachableError``; ``start()`` re-raises them RAW, so the manager
# catches both. Built here (not inline in the ``except``) so mypy sees a typed
# exception tuple rather than a star-unpack.
_TOOLGRAPH_UNREACHABLE_ERRORS: tuple[type[BaseException], ...] = (
    ToolgraphUnreachableError,
    *TOOLGRAPH_TRANSPORT_ERRORS,
)


# Ceiling on fire-and-forget index/extract tasks in flight at once (#868).
# These are spawned per response with ``background=True``, so without a bound
# the set tracks the request rate: memory grows, and stop() has more to drain
# than it can. Past the cap the stage is SHED — dropping one background
# enrichment is strictly better than unbounded growth, and the synchronous
# path is unaffected.
MAX_BACKGROUND_TASKS = 64

# Total wall-clock stop() spends draining background tasks (#868). ``cancel()``
# only REQUESTS cancellation, so a task that delays or suppresses it must not
# be able to hold shutdown open — per-round grace multiplied by rounds would.
# One budget for the whole phase keeps stop() bounded no matter how the tasks
# behave, and whatever has not unwound by then stays tracked rather than being
# cleared away.
BACKGROUND_DRAIN_BUDGET_SECONDS = 5.0

# How long one drain round waits before re-issuing cancellation. ``asyncio.wait``
# defaults to ALL_COMPLETED, so waiting the whole budget in one call would let a
# task that ignores only its FIRST cancellation consume the entire window and
# never be asked again (#868).
BACKGROUND_DRAIN_POLL_SECONDS = 0.25


class ToolgraphStartupError(RuntimeError):
    """A ``fail_start`` tool-graph failure aborts proxy startup (#465).

    Raised from ``ProxyManager.start()`` when an enabled provider's consult
    fails (unreachable / agent-not-found / protocol error) and the matching
    ``on_*`` knob is ``fail_start`` (the default for the contract-class
    failures). Propagates out of ``start()`` so the lifespan refuses to bring
    the proxy up — loud and recoverable, never a silent fail-open. The operator
    sets the knob to ``open`` (degrade) or ``closed`` (withhold all) to choose
    a different posture.
    """


class ManagerStoppingError(RuntimeError):
    """A long-lived component could not be obtained because teardown owns it (#890).

    ``stop()`` owns the manager's cached components from the moment it starts.
    A request still running then can find the slot already cleared, and building
    a replacement there would be an object no teardown pass is guaranteed to
    close, since ``stop()`` may already have made its last one.
    Refusing is the honest answer, and the pipeline turns it into a recorded
    per-stage failure rather than a broken response (mirroring how #868 sheds
    background work once teardown starts).
    """


@dataclass(frozen=True, slots=True)
class ProxyToolInfo:
    prefixed_name: str
    description: str
    input_schema: dict[str, Any]
    server: str
    original_name: str
    annotations: Any = None  # MCP ToolAnnotations (readOnlyHint, destructiveHint, etc.)
    # Upstream tools/list envelope fields, advertised verbatim (description
    # budgeting and schema distillation apply to the INPUT side only).
    output_schema: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None  # tool-level ``_meta``
    # Display metadata (#895), stored as the upstream sent it. ``title`` is
    # tagged with the source server at REGISTRATION, not here, so this field
    # and ``annotations`` reach ``tag_title`` by the same route and the
    # credential scan can ask for the tagged form without re-deriving it.
    # ``icons`` are forwarded with no rewrite at all: an MCP ``Icon`` is a
    # ``src`` URL the client fetches itself plus mime type, sizes and theme —
    # nothing the proxy could budget or shorten without breaking it.
    title: str | None = None  # top-level ``Tool.title`` (MCP ``BaseMetadata``)
    icons: list[Any] | None = None  # MCP ``Icon`` list (SEP-973)
    # Full, detached metadata for the same advertisement generation. Never
    # forwarded in tools/list; exposed only by the registered recovery tool.
    #
    # It IS part of this dataclass's ``__eq__``, and deliberately so: the
    # re-advertisement reconcile (``server.app_lifespan``) re-registers a
    # surviving tool when its info stops comparing equal, and that is the only
    # thing keeping recovery from serving a stale generation -- the claim loop
    # skips names already registered. The cost is that an upstream edit the
    # CLIENT cannot see (a description tail past the cap; a nested schema
    # description under ``strip_schema_descriptions``) now costs a
    # remove/re-register and a ``tools/list_changed`` (#1014).
    description_details: dict[str, Any] | None = None
    # Deliberately NOT carried: ``execution`` (MCP 2025-11-25 task support).
    # The proxy's call path is synchronous-only, so forwarding it would
    # advertise task support nothing here can bridge. ``taskSupport:
    # "required"`` tools are withheld instead (``task_required``, #892) and
    # ``optional`` ones are advertised as plain synchronous tools — the
    # downgrade is structural, since this type has no field to fill.


@dataclass(frozen=True, slots=True)
class ToolConfig:
    """Resolved per-tool configuration for compression/indexing/extraction."""

    compression: CompressionStrategy
    max_chars: int
    llm: LLMCompressorConfig | None
    auto_index_enabled: bool
    selective: SelectiveConfig | None
    cleaning: CleaningConfig
    hybrid: HybridConfig | None
    extraction_enabled: bool = False
    progressive: ProgressiveConfig | None = None
    retention_floor: float | None = None
    token_budget: int | None = None
    token_estimation_mode: TokenEstimationMode = TokenEstimationMode.STATIC
    delivery_format: DeliveryFormat = "legacy"


def _structured_key_publisher(strategy: CompressionStrategy, tc: ToolConfig) -> bool:
    """Whether *strategy* publishes a retrieval key under structured delivery.

    SELECTIVE, and HYBRID with a TOC tail, hold their result to the serialized
    frame budget; a truncate tail is ordinary lossy compression and keeps its
    character budget. PROGRESSIVE has its own branch.
    """
    return tc.delivery_format == "structured" and (
        strategy == CompressionStrategy.SELECTIVE
        or (
            strategy == CompressionStrategy.HYBRID
            and (tc.hybrid is None or tc.hybrid.tail_mode == TailMode.TOC)
        )
    )


def _response_budget(cleaned: str, tc: ToolConfig) -> tuple[int, int | None]:
    """Resolve the pre-retention char cap and optional Unicode token estimate.

    The same cap drives compression and structured frames, including stored
    continuation budgets. Legacy progressive keeps its chunk-only size policy.
    """
    chars, estimated_tokens = tc.max_chars, None
    if (
        tc.token_budget is not None
        and tc.token_estimation_mode == TokenEstimationMode.UNICODE
        and (
            tc.compression != CompressionStrategy.PROGRESSIVE or tc.delivery_format == "structured"
        )
    ):
        estimated_tokens = approx_tokens(cleaned)
        if estimated_tokens > tc.token_budget:
            chars = max(1, int(len(cleaned) * tc.token_budget / estimated_tokens))
    if tc.delivery_format == "structured":
        chars = min(chars, tc.max_chars)
    return chars, estimated_tokens


# Field classification for ``compression_fingerprint``. Every ``ToolConfig``
# field must appear in exactly one of these sets (pinned by a test), so adding
# a field forces the author to decide whether it can change the compressed
# bytes stored in the response cache.
#   - Fingerprinted: settings that change what COMPRESS (or Stage-1 CLEAN)
#     writes into ``comp.compressed``, or that gate whether a full body may be
#     stored/served at all (``progressive.chunk_size``).
#   - Excluded: Stage-4 side-band stages (auto-index / extraction) consume the
#     pipeline output but never alter the cached payload; keying on them would
#     invalidate the cache on unrelated toggles.
_FINGERPRINT_FIELDS = frozenset(
    {
        "compression",
        "max_chars",
        "retention_floor",
        "cleaning",
        "hybrid",
        "selective",
        "progressive",
        "llm",
        "token_budget",
        "token_estimation_mode",
        "delivery_format",
    }
)
_FINGERPRINT_EXCLUDED_FIELDS = frozenset({"auto_index_enabled", "extraction_enabled"})


def compression_fingerprint(
    tc: ToolConfig,
    min_result_retention: float,
    max_upstream_chars: int,
    max_upstream_bytes: int,
    relevance_scorer: RelevanceScorerConfig,
) -> str:
    """SHA-256 fingerprint of the settings that shape the cached response body.

    Folded into the response-cache key so a body produced under one
    configuration is never served after the configuration changes (hot reload
    included). Fingerprints the RESOLVED ``ToolConfig`` — post
    default/server/tool-override merge and token→char budget conversion — so
    the fingerprint changes exactly when the effective settings do, plus the
    ``ProxyConfig`` globals that alter the cached bytes but live outside
    ``ToolConfig``:

    - ``min_result_retention`` — the global floor of the compression ratio
      guard (``manager.py`` Stage 2).
    - ``max_upstream_chars`` — the Stage-3 SHAPE truncation applied to
      ``original_text`` BEFORE cleaning/compression (``_shape_response``); an
      oversized response is cut to this budget, and that cut text is what gets
      compressed and cached, so lowering the limit must rotate the key.
    - ``max_upstream_bytes`` — the whole MCP envelope rejection limit. A row
      cached under a wider limit must not bypass a newly tightened limit.
    - ``relevance_scorer`` — the query-aware compressors (TRUNCATE,
      SCHEMA_PRUNING, SKELETON) allocate budget with this scorer, so switching
      bm25↔embedding or changing the embedding model changes the cached bytes
      for a query-bearing call. Those compressors are rebuilt per call from the
      current scorer (``self._relevance_scorer``), so the bytes track the live
      scorer; keying on ``cfg_snap.relevance_scorer`` rotates the key on the
      same change. (The cached SELECTIVE/HYBRID compressor lifecycle does NOT
      reach cached bytes: their cacheable paths are the query-blind truncate
      fallbacks, while the scorer-driven TOC paths carry a transient retrieval
      key and are never stored.)

    Secret / environment-injected fields are excluded so the fingerprint stays
    machine-independent: ``llm.api_key`` (validator injects from env), and the
    scorer's OpenAI embedding key is likewise read from ``OPENAI_API_KEY`` and
    never lives in ``RelevanceScorerConfig``.
    """
    payload: dict[str, Any] = {
        "compression": tc.compression.value,
        "delivery_format": tc.delivery_format,
        "max_chars": tc.max_chars,
        "token_budget": tc.token_budget,
        "token_estimation_mode": tc.token_estimation_mode.value,
        "retention_floor": tc.retention_floor,
        "cleaning": tc.cleaning.model_dump(mode="json"),
        "hybrid": tc.hybrid.model_dump(mode="json") if tc.hybrid is not None else None,
        "selective": tc.selective.model_dump(mode="json") if tc.selective is not None else None,
        "progressive": (
            tc.progressive.model_dump(mode="json") if tc.progressive is not None else None
        ),
        "llm": (
            tc.llm.model_dump(mode="json", exclude={"api_key"}) if tc.llm is not None else None
        ),
        "min_result_retention": min_result_retention,
        "max_upstream_chars": max_upstream_chars,
        "max_upstream_bytes": max_upstream_bytes,
        "relevance_scorer": relevance_scorer.model_dump(mode="json"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class _UpstreamConnectionOwner:
    """Own one upstream transport/session context stack in one task.

    AnyIO cancel scopes are task-affine.  A connection may be used by many
    request tasks, but the MCP SDK transport and ``ClientSession`` async
    contexts must be entered and exited by the same long-lived task.  The
    owner publishes a fully initialized session through ``ready``, then parks
    until ``close_requested`` is set.  Callers never close ``stack`` directly.
    """

    ready: asyncio.Future[tuple[ClientSession, list[Any]]]
    close_requested: asyncio.Event
    task: asyncio.Task[None] | None = None
    cleanup_error: BaseException | None = None
    # Until the session is published, a ``tools/list_changed`` from it has no
    # connection to refresh, so it is kept here (see ``_mark_published``).
    published: bool = False
    tools_changed: bool = False

    async def close(self) -> None:
        """Ask the owner to unwind its contexts and surface cleanup failure."""
        self.close_requested.set()
        if self.task is not None:
            # A caller cancellation must not strand the owner half-closed: the
            # task keeps running its in-task unwind, and the cancellation is
            # raised here to the caller. An owner that ended cancelled is not
            # the caller's cancellation: an SDK task group it entered cancels
            # it when the connection fails (#1132), and a signalled shutdown
            # cancels it directly (#1568). The connection is already unwound;
            # report how the unwind went rather than cancelling the caller.
            await _join_owner(self.task)
        failure = self.cleanup_error
        if failure is None:
            return
        wrapper = _unwind_failure_wrapper(failure)
        if wrapper is None:
            raise failure
        raise wrapper from failure


def _unwind_failure_wrapper(failure: BaseException) -> ConnectionError | None:
    """The failed close to raise for an unwind *failure*, or None to raise it as is.

    An ``Exception`` is already what the caller's teardown catches, and a
    ``KeyboardInterrupt`` or ``SystemExit`` (``_carries_process_exit``) must
    reach the process. Any other ``BaseException`` — the unwind's own
    cancellation, raised out of it when a signalled shutdown cancels the task
    running it (#1568), or a group mixing that cancellation with a real error
    (#1572) — is not the caller's: re-raised as is it would pass every
    ``except Exception`` in the caller's teardown and cut it short. It is
    reported as the failed close it is, as the cancelled-``ready`` branch of
    ``_establish_connection`` does with a cleanup error. The owner's unwind and
    an injected connection's stack unwind are read by this same rule (#1618).
    """
    if isinstance(failure, Exception) or _carries_process_exit(failure):
        return None
    if is_only_cancellation(failure):
        return ConnectionError("upstream connection unwind was cancelled")
    return ConnectionError("upstream connection unwind failed")


def _carries_process_exit(exc: BaseException) -> bool:
    """True when *exc* is, or groups, a ``KeyboardInterrupt`` or ``SystemExit``.

    Those ask the process to stop, so a teardown must not absorb them as a
    failed close, even inside a group.
    """
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return exc.subgroup((KeyboardInterrupt, SystemExit)) is not None
    return False


@dataclass
class _RetiredConnectionResources:
    owner: _UpstreamConnectionOwner | None
    stack: AsyncExitStack | None
    config: UpstreamServerConfig
    # The one task that unwinds ``stack``. ``AsyncExitStack.aclose()`` pops
    # each callback off the stack *before* awaiting it, so a caller cancelled
    # mid-unwind leaves a callback that is gone from the stack and never
    # finished; re-entering ``aclose()`` then unwinds an empty stack and
    # returns cleanly, reporting a close that never happened (#963).
    stack_close: asyncio.Task[None] | None = None


@dataclass
class UpstreamConnection:
    name: str
    config: UpstreamServerConfig
    session: ClientSession
    tools: list[Any]
    stack: AsyncExitStack | None = None
    # Real MCP connections are lifecycle-owned by a dedicated task. ``stack``
    # remains for injected/legacy connections used by library callers and
    # tests; exactly one of ``owner`` and ``stack`` should be populated.
    owner: _UpstreamConnectionOwner | None = None
    # The one task that unwinds ``stack``; see ``_RetiredConnectionResources``
    # for why the unwind may not be re-entered after a cancellation (#963).
    stack_close: asyncio.Task[None] | None = None
    # Serialize concurrent ``_reconnect_server`` calls for this server (#586).
    # Four unserialized retry-loop sites can reconnect the same connection at
    # once; without this, two interleaving reconnects each build a fresh
    # ``AsyncExitStack`` and the last writer wins — orphaning the loser's stack
    # (a leaked stdio child + fds per race). The generation counter lets a
    # waiter that wakes after another reconnect already completed skip its own,
    # collapsing a reconnect storm into one transport spawn.
    reconnect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reconnect_generation: int = 0
    # A tool call leases the generation it dispatched on. Reconnect publishes
    # a replacement immediately but cannot close a retired transport until
    # every call that captured its session has returned.
    active_calls: dict[int, int] = field(default_factory=dict)
    retired_resources: dict[int, _RetiredConnectionResources] = field(default_factory=dict)
    # Keyed by generation, valued by the close task that owns it: the entry is
    # what defers a second close of the same resources, so it is meaningful
    # only while that task is alive. A task cancelled before its first step
    # never runs its ``finally``, so teardown must judge the entry by its task
    # rather than by its presence (#952).
    retiring_tasks: dict[int, asyncio.Task[None]] = field(default_factory=dict)
    # A timeout/transport failure makes only the generation that carried that
    # RPC unavailable. One shared recovery task per server reconnects it;
    # subsequent calls await that task instead of dispatching onto the known-
    # broken session. A successful reconnect advances ``reconnect_generation``,
    # which makes this marker stale and safe to clear.
    unavailable_generation: int | None = None
    recovery_generation: int | None = None
    recovery_task: asyncio.Task[bool] | None = None
    # Per-upstream circuit breaker (#608). Lives on the connection because
    # ``_reconnect_server`` mutates the connection in place (never replaces
    # it), so breaker state survives reconnects. ``None`` when the upstream's
    # ``circuit_max_failures`` is 0 (breaker disabled).
    breaker: CircuitBreaker | None = None
    # Damper for config-change reconnects: the ``_connection_fingerprint`` of
    # the last hot-reloaded connection config that FAILED to connect. While
    # the file still carries this exact config, calls keep serving on the old
    # connection instead of re-attempting the broken edit on every request;
    # any further edit (different fingerprint) or any successful reconnect
    # clears it. Lives on the connection for the same stable-identity reason
    # as the lock/generation/breaker.
    last_failed_connection_fp: tuple[Any, ...] | None = None
    # How many tools the upstream's latest ``tools/list`` named outside the MCP
    # tool-name grammar (#1090). They never enter ``tools``; the count is what
    # lets health tell a refused tool from one the upstream never listed.
    nonconforming_tools: int = 0


def _connection_fingerprint(cfg: UpstreamServerConfig) -> tuple[Any, ...]:
    """Frozen view of the fields that define the live transport's identity.

    A change in any of these requires re-establishing the connection to take
    effect (hot-reload classification, PR ⑦); everything else on
    ``UpstreamServerConfig`` is read per call and needs no reconnect. Only the
    fields the ACTIVE transport actually consumes are included, so editing an
    inactive field (a ``command`` on an SSE server, a ``url`` on a stdio one)
    does not churn the connection. ``transport`` itself is always present, so
    switching transport type reconnects. ``connect_timeout_seconds`` counts
    only for network transports, where it is baked into the SDK client factory
    as the httpx connect budget; for stdio it is consumed per connection
    attempt, so an edit simply applies to the next reconnect. The tuple doubles
    as the damping key for failed config-change reconnects.
    """
    if cfg.transport == TransportType.STDIO:
        return (
            cfg.transport,
            cfg.command,
            tuple(cfg.args),
            tuple(sorted((cfg.env or {}).items())),
        )
    return (
        cfg.transport,
        cfg.url,
        tuple(sorted((cfg.headers or {}).items())),
        cfg.connect_timeout_seconds,
    )


def _connection_cache_identity(cfg: UpstreamServerConfig) -> str:
    """Hash active connection fields, including credentials, without persisting them."""
    payload = json.dumps(_connection_fingerprint(cfg), ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _text_block_metadata(block: Any) -> dict[str, Any]:
    if not isinstance(block, mcp_types.TextContent):
        return {}
    return block.model_dump(by_alias=True, exclude={"type", "text"}, exclude_none=True)


# Annotation fields that describe a block's text as a whole, so one value can
# describe the joined text of blocks that all carry it. Opaque block ``_meta``
# is never shared: equal values may still be block-relative (offsets, spans).
# Python field names, in the order a block's annotations are compared.
_BLOCK_INDEPENDENT_ANNOTATIONS = ("audience", "priority", "last_modified")


def _block_shape_is_known(block_cls: Any, annotations_cls: Any) -> bool:
    """Whether the two classes model exactly the fields the gate reads."""
    return (
        frozenset(block_cls.model_fields) == {"type", "text", "annotations", "meta"}
        and frozenset(annotations_cls.model_fields) == set(_BLOCK_INDEPENDENT_ANNOTATIONS)
        and not block_cls.model_computed_fields
        and not annotations_cls.model_computed_fields
    )


# The same for the installed SDK, evaluated once at import from attribute reads
# only: nothing is serialized, so the gate never dumps a block, cold or warm. A
# field the SDK adds to either class (or computes on it) turns the merge off
# until the allowlist is updated, instead of letting the gate join blocks that
# differ in a field it does not read.
_SDK_BLOCK_SHAPE_KNOWN = _block_shape_is_known(mcp_types.TextContent, mcp_types.Annotations)


def _strictly_equal(a: Any, b: Any) -> bool:
    """``a == b`` that also requires the same type at every level.

    Python ``==`` conflates ``True`` and ``1``, ``1`` and ``1.0``, and
    ``[False]`` and ``[0]``; this does not. Lists compare in order, dicts by
    key regardless of order. Nothing is serialized or copied, and the first
    difference ends the walk.
    """
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_strictly_equal, a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strictly_equal(a[k], b[k]) for k in a)
    return bool(a == b)


_NOT_INDEPENDENT: Any = object()
_UNSET: Any = object()


def _independent_annotations(block: Any) -> Any:
    """What ``block`` carries that one value could describe for a joined text.

    ``None`` for a block with no annotations, a list of the allowlisted values
    (``None`` for an unset one) for an annotated block, or ``_NOT_INDEPENDENT``
    for anything the gate does not read: a subclass of the SDK's ``TextContent``
    or ``Annotations`` (it can alias, compute, hide or serialize a field
    differently), a block ``_meta``, or a field the instance retained beyond
    the modeled ones. Nothing is copied or serialized.

    A block that is not a ``TextContent`` at all carries no metadata, as
    ``_text_block_metadata`` and every other reader in this module take it.
    """
    if not isinstance(block, mcp_types.TextContent):
        return None
    if type(block) is not mcp_types.TextContent or block.meta is not None or block.model_extra:
        return _NOT_INDEPENDENT
    annotations = block.annotations
    if annotations is None:
        return None
    if type(annotations) is not mcp_types.Annotations or annotations.model_extra:
        return _NOT_INDEPENDENT
    return [getattr(annotations, name) for name in _BLOCK_INDEPENDENT_ANNOTATIONS]


def _shared_block_independent_metadata(blocks: Iterable[Any]) -> bool:
    """Whether every text block carries the same annotations and nothing else.

    Reads the SDK objects and dumps nothing, so a very large ``audience`` is
    walked, not copied. Values must be equal in type as well as value
    (``_strictly_equal``), so ``True`` and ``1``, or ``1`` and ``1.0``, stay
    distinct; list order counts. They are the SDK's validated values, not the
    upstream's bytes: the SDK has already dropped annotation keys it does not
    model and coerced the ones it does. An unannotated block is a value of its
    own, distinct from one whose ``Annotations`` has every field unset.

    The first mismatch ends the check, so a lazy iterable leaves the blocks
    after it unread. A subclass of the SDK's classes, a retained extra, a block
    ``_meta`` or an SDK shape other than the one read here
    (``_independent_annotations``, ``_SDK_BLOCK_SHAPE_KNOWN``) is not shared,
    which can only move a response from merged to bypassed. Blocks that pass
    those checks and all carry no annotations compare equal and count as
    shared, and so do blocks that are not ``TextContent`` at all (upstream
    doubles): they carry no metadata, as everywhere else in this module.
    """
    if not _SDK_BLOCK_SHAPE_KNOWN:
        return False
    first: Any = _UNSET
    for block in blocks:
        signature = _independent_annotations(block)
        if signature is _NOT_INDEPENDENT:
            return False
        if first is _UNSET:
            first = signature
        elif not _strictly_equal(signature, first):
            return False
    return first is not _UNSET


# Approximate largest text block metadata a pending entry keeps for its
# continuations, in UTF-8 JSON bytes. The stores bound entries by count only,
# and ``_meta`` is not under ``max_upstream_chars``, so without this one entry
# could hold tens of MiB beyond its text for its whole TTL. It is a bound on
# memory, not an exact wire limit: the bounded walk below counts the raw fields
# with Python's JSON spellings, which can differ from the SDK's serialization
# by a few percent either way near the cap (a float such as ``1e-05`` is
# shorter than the SDK's ``0.00001``; unset annotation fields are counted). The
# rows are written with ``ensure_ascii=True``, which can hold up to three times
# this.
_MAX_CONTINUED_TEXT_BLOCK_BYTES = 64 * 1024


def _continued_text_block(block: Any) -> dict[str, Any] | None:
    """The metadata a pending entry stores for its continuations (#1529).

    In JSON form, as the client receives the first chunk: a Python-mode dump
    keeps a non-finite float in ``_meta``, which the selective row's
    ``allow_nan=False`` serialization would refuse. Metadata larger than
    ``_MAX_CONTINUED_TEXT_BLOCK_BYTES`` serialized is not stored: the first
    response still carries it, and its continuations go out without it, as
    they did before.
    """
    if not isinstance(block, mcp_types.TextContent):
        return None
    # Measured before anything is dumped, and only as far as the cap: the raw
    # ``_meta`` mapping and the annotation fields are walked, never a model.
    # (The SDK's ``TextContent`` keeps no extra fields.)
    annotations = block.annotations
    parts: list[Any] = [block.meta]
    if annotations is not None:
        parts.append(
            {
                **{name: getattr(annotations, name) for name in type(annotations).model_fields},
                **(annotations.__pydantic_extra__ or {}),
            }
        )
    size = json_utf8_size(parts, limit=_MAX_CONTINUED_TEXT_BLOCK_BYTES)
    if size > _MAX_CONTINUED_TEXT_BLOCK_BYTES:
        logger.debug(
            "Text block metadata exceeds %d bytes; continuations will not repeat it",
            _MAX_CONTINUED_TEXT_BLOCK_BYTES,
        )
        return None
    return (
        block.model_dump(mode="json", by_alias=True, exclude={"type", "text"}, exclude_none=True)
        or None
    )


def _scrub_surrogates_in(value: Any) -> Any:
    """``value`` with lone surrogates escaped, or ``value`` itself if it has none.

    A pydantic model is scrubbed in place and returned as is; a list is copied
    only when an item changed; anything else goes to ``scrub_lone_surrogates``,
    which handles the JSON the SDK decoded into ``Any``-typed fields (dicts,
    keys included, lists, strings). A model or tuple nested *inside* such a
    JSON subtree is not walked: none can arrive from an upstream's wire JSON.

    ``issubclass(type(...))`` rather than ``isinstance``: a
    ``MagicMock(spec=SomeModel)`` passes ``isinstance`` but its class has no
    ``model_fields``.
    """
    if issubclass(type(value), BaseModel):
        _scrub_model_surrogates(value)
        return value
    if isinstance(value, list):
        replaced: list[Any] | None = None
        for index, item in enumerate(value):
            new_item = _scrub_surrogates_in(item)
            if new_item is not item:
                if replaced is None:
                    replaced = list(value)
                replaced[index] = new_item
        return replaced if replaced is not None else value
    return scrub_lone_surrogates(value)


def _scrub_model_surrogates(model: BaseModel) -> None:
    """Escape lone surrogates in every field of ``model``, recursively, in place.

    Walks the fields pydantic itself declares, so a new field or block kind is
    covered without being named here. A field is reassigned only when its value
    changed, so a clean model is not written to, and a dirty field was already
    in ``model_fields_set`` (a surrogate cannot be a default).
    """
    for name in type(model).model_fields:
        current = getattr(model, name, None)
        scrubbed = _scrub_surrogates_in(current)
        if scrubbed is not current:
            try:
                setattr(model, name, scrubbed)
            except (AttributeError, TypeError, ValueError):
                # A frozen or read-only model: leave it. The response is then
                # no worse off than before this scrub existed.
                logger.debug("Could not scrub %s.%s", type(model).__name__, name, exc_info=True)


def _scrub_result_surrogates(result: Any) -> None:
    """Escape lone surrogates in an upstream ``CallToolResult``, in place (#761, #1101).

    Its output reaches the response cache: a change to it that alters a stored
    row needs a ``cache._KEY_SCHEMA_VERSION`` bump (rule above that constant).

    Every string the result serializes is escaped, dict keys included: each
    content block of every kind with its ``_meta`` and ``annotations``,
    ``structuredContent`` of any JSON type, the result's ``_meta`` and
    ``resultType``. A surrogate left anywhere makes the whole response fail to
    serialize, and one in a dict key is silently written as U+FFFD instead. An
    earlier version covered only text, dict ``structuredContent`` and dict
    ``_meta``, on the premise that non-text blocks cannot hold a surrogate; it
    was false for every string field of those blocks (#1101). Keys follow
    ``scrub_lone_surrogates``: a rewritten key that collides with one already
    holding the same literal text merges with it, last one winning.

    In place rather than rebuilt, because the caller holds this object and
    several later stages read attributes off it directly; and because
    re-validating a rebuilt model is not faithful — an ``AudioContent`` whose
    ``type`` was never set comes back as ``ImageContent``, the two being the
    same shape. Every write is skipped when the value is unchanged, so a clean
    response — the overwhelming majority — is not touched at all.

    Upstream results are duck-typed here (tests and spec-noncompliant servers
    pass objects modelling only ``content``). Anything that is not a pydantic
    model gets the narrower walk: each block's ``text``, or the whole block if
    it is a model, plus ``structured_content`` and ``meta``.
    """
    if issubclass(type(result), BaseModel):
        _scrub_model_surrogates(result)
        return
    for block in getattr(result, "content", None) or ():
        if issubclass(type(block), BaseModel):
            _scrub_model_surrogates(block)
            continue
        text = getattr(block, "text", None)
        if isinstance(text, str):
            escaped = escape_lone_surrogates(text)
            if escaped is not text:
                try:
                    block.text = escaped
                except (AttributeError, TypeError, ValueError):
                    logger.debug("Could not scrub a read-only content block", exc_info=True)
    for envelope_field in ("structured_content", "meta"):
        value = getattr(result, envelope_field, None)
        scrubbed = scrub_lone_surrogates(value)
        if scrubbed is not value:
            try:
                setattr(result, envelope_field, scrubbed)
            except (AttributeError, TypeError, ValueError):
                logger.debug("Could not scrub result.%s", envelope_field, exc_info=True)


def _mark_recorded(exc: BaseException) -> None:
    """Tag *exc* so the outer ``call_tool`` wrapper does not double-record it.

    The pipeline records its own typed metrics rows for upstream / transport /
    timeout / protocol errors. The ``call_tool`` outer wrapper catches anything
    else as ``INTERNAL_ERROR``; this marker keeps the two paths from racing.
    """
    try:
        exc._stm_metrics_recorded = True  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        pass


def _mark_safe_upstream_error(exc: BaseException, message: str) -> None:
    """Pin the text of a failure STM composed itself, to be shown verbatim.

    Only for messages that interpolate no upstream string. ``_safe_error_text``
    returns the pinned text instead of reducing the exception to its type, so
    the detail STM wrote (a deadline, a server name) survives.
    """
    try:
        exc._stm_safe_upstream_error = message  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        # Most Python exceptions carry ``__dict__``. An unusual slotted one
        # falls back to ``exception_summary`` — its type name, nothing leaked.
        pass


def _stm_composed_text(exc: BaseException) -> str | None:
    """The text of a failure STM composed itself, else ``None``.

    Pinned text first (``_mark_safe_upstream_error``); then the classes only
    STM raises, whose messages interpolate no upstream exception text: the
    server-side ``ToolError`` (the MCP client never raises it — policy denial,
    open circuit, oversize), ``LockTimeoutError`` and ``ManagerStoppingError``.
    Upstream-supplied names such as a tool's are already published to the same
    client by ``tools/list``.
    """
    pinned = getattr(exc, "_stm_safe_upstream_error", None)
    if isinstance(pinned, str):
        return pinned
    from mcp.server.mcpserver.exceptions import ToolError

    root = root_cause_exc(exc)
    if isinstance(root, ToolError | LockTimeoutError | ManagerStoppingError):
        return f"{type(root).__name__}: {root}"
    return None


def _safe_error_text(exc: BaseException) -> str:
    """An upstream or pipeline failure as logs, health and metrics rows show it.

    STM-composed text is kept (``_stm_composed_text``); anything else is the
    fixed vocabulary of ``exception_summary`` — never the exception's message,
    which can quote a URL query, an argument, or part of a header in forms no
    list of configured values anticipates (#1082).
    """
    text = _stm_composed_text(exc) or exception_summary(exc)
    return text[:MAX_ERROR_MESSAGE_CHARS]


async def _await_shared[T](task: asyncio.Future[T]) -> T:
    """The outcome of *task*, which other callers share; never cancels it.

    What ``asyncio.shield`` is used for, without what it leaves behind: a
    shield's outer future that is never awaited (a deadline that has already
    passed) hands the task's later failure to the loop's exception handler,
    and so, on Python versions whose ``shield`` logs a failure after its outer
    future is cancelled (3.14), does a deadline reached during the wait. The
    handler can log the exception's text (#1644). A waiter
    cancelled inside ``asyncio.wait`` leaves *task* running and attaches
    nothing to it. A task already done is read without yielding, so a result
    that is there is not lost to a deadline.
    """
    if not task.done():
        await asyncio.wait((task,))
    return task.result()


def _mark_outcome_retrieved(future: asyncio.Future[Any]) -> None:
    """Mark *future*'s failure as read.

    A close reports an unwind's failure through redaction (#1082). One that no
    caller is left to read is then, once the loop runs this callback, not
    reported to the loop's exception handler as never retrieved, nor (as a
    ``shield`` join was on Python 3.14.7) as a shielded future's exception;
    that handler logs the exception's text. Still reported: an unwind that
    ``asyncio.run()`` itself cancels at shutdown and that then fails, and one
    that fails as a manually run loop stops, if the loop is closed before it
    runs this callback.
    """
    if not future.cancelled():
        future.exception()


async def _join_unwind(future: asyncio.Future[Any]) -> None:
    """Wait until *future* is done, without cancelling it or reading its outcome.

    A ``CancelledError`` raised here is always this caller's own (#1570). The
    future awaited is private to this call, so only a ``cancel()`` of the
    caller cancels it. ``asyncio.shield(future)`` cannot say as much: its outer
    future is cancelled both when the caller is and when *future* itself ends
    cancelled, and a caller's ``cancelling()`` count only says how many
    requests are outstanding, not whether one was delivered here.

    What these joins used ``shield`` for is kept. A future already done
    returns without yielding, so a cancellation pending on the caller lands at
    its next await rather than here. A future still pending on another loop is
    refused at once (``RuntimeError``) rather than waited on forever, before
    any of its callbacks is touched: that loop may run in another thread, and
    the callbacks a caller that left earlier attached must stay in place. A
    caller that leaves early, cancelled or closed, leaves one shared callback
    behind that marks the outcome read, whatever the number of such callers,
    and it holds no caller's context. Not kept: on Python 3.14, ``shield``
    also records the caller as awaiting *future* for
    ``asyncio.capture_call_graph()``; this wait does not.
    """
    if future.done():
        return
    loop = asyncio.get_running_loop()
    if future.get_loop() is not loop:
        raise RuntimeError("the awaited unwind is pending on another event loop")
    finished = loop.create_future()

    def wake(done: asyncio.Future[Any]) -> None:
        _mark_outcome_retrieved(done)
        if not finished.done():
            finished.set_result(None)

    future.add_done_callback(wake, context=contextvars.Context())
    try:
        await finished
    finally:
        if not future.done():
            future.remove_done_callback(wake)
            future.remove_done_callback(_mark_outcome_retrieved)
            future.add_done_callback(_mark_outcome_retrieved, context=contextvars.Context())


async def _join_owner(task: asyncio.Task[None]) -> None:
    """Join a connection owner's *task* by ``_join_unwind``.

    An owner that ended cancelled returns: that is the owner's cancellation,
    never the caller's. Any other failure the task raised itself is raised, as
    joining it with ``shield`` raised it.
    """
    await _join_unwind(task)
    if not task.cancelled():
        task.result()


# ``ClientSession.call_tool`` validates the ``tools/call`` reply twice: against
# the negotiated version's wire schema (the error is titled after the result
# model) and then through its result adapter (titled after the union it tries).
# Request construction and the SDK's own ``tools/list`` refresh raise
# ``ValidationError`` too, titled ``CallToolRequestParams`` / ``ListToolsResult``,
# and are deliberately not matched: the first sent nothing, the second is not
# the invoked tool's reply.
_REJECTED_RESULT_TITLE = "CallToolResult"
_REJECTED_RESULT_UNION_PREFIX = "union[CallToolResult,"

# Messages the SDK raises as a bare ``RuntimeError`` for a reply it rejects:
# an ``InputRequiredResult`` STM did not ask for (2026-07-28 connections), and a
# result that breaks the tool's own declared ``outputSchema``.
_REJECTED_RESULT_RUNTIME_PREFIXES = (
    "Server returned InputRequiredResult",
    "Invalid structured content returned by tool ",
    "Invalid schema for tool ",
)
_REJECTED_RESULT_RUNTIME_SUFFIX = " has an output schema but did not return structured content"


def _is_upstream_result_rejection(exc: BaseException) -> bool:
    """Whether ``exc`` is the SDK refusing the upstream's ``tools/call`` reply.

    Such a failure is not an STM bug, so it is recorded as ``protocol``: the
    category for results the SDK rejects. Most break the protocol or the
    tool's own ``outputSchema``; an ``InputRequiredResult`` is valid on a
    2026-07-28 connection, and is rejected only because STM cannot relay it
    and leaves ``allow_input_required`` off.

    The match is on the SDK's own titles and messages, so an SDK release that
    rewords them makes this return ``False`` and the call keeps the
    ``programming`` category it had before; the tests built from the real SDK
    then fail.
    """
    if isinstance(exc, ValidationError):
        title = exc.title
        return title == _REJECTED_RESULT_TITLE or title.startswith(_REJECTED_RESULT_UNION_PREFIX)
    if type(exc) is RuntimeError:
        message = str(exc)
        return message.startswith(_REJECTED_RESULT_RUNTIME_PREFIXES) or (
            message.startswith("Tool ") and message.endswith(_REJECTED_RESULT_RUNTIME_SUFFIX)
        )
    return False


def _mark_cache_invalidated(exc: BaseException) -> None:
    """Tag *exc* as having already run the disabled-cache invalidation.

    The ``isError`` branch in ``_call_tool_inner`` invalidates a stale row
    (#541) and then raises; the raised-failure backstop in
    ``_call_tool_guarded`` invalidates on any OTHER raise. This marker keeps
    the two from issuing a second DELETE for the same call (same idiom as
    ``_mark_recorded``).
    """
    try:
        exc._stm_cache_invalidated = True  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        pass


class _PinHandoff:
    """Decides once whether the worker or the event loop releases a store pin.

    An off-thread SELECTIVE/HYBRID compress holds its store's pin (``begin_use``)
    until the work is over (#1369). The awaiting coroutine can be cancelled at
    any time, but a worker thread that already started cannot be stopped, and a
    job still queued in the executor may never start. So the release belongs to
    whichever side leaves ``pending`` first: the worker, by claiming the job
    before compressing (it then releases in its own ``finally``), or the loop,
    by aborting a job that has not started (it releases at once, and the
    worker, if it ever runs, skips the compress).
    """

    def __init__(self, release: Callable[[], None]) -> None:
        self._lock = threading.Lock()
        self._state = "pending"
        self._release = release

    def claim_run(self) -> bool:
        """Worker side: True if this job may compress (and must release)."""
        with self._lock:
            if self._state != "pending":
                return False
            self._state = "running"
            return True

    def abort(self) -> None:
        """Loop side: release now unless the worker has claimed the job."""
        with self._lock:
            if self._state != "pending":
                return
            self._state = "aborted"
        self._release()


def _toolgraph_bind_inputs(cfg: ToolgraphConfig) -> tuple[dict[str, str], float]:
    """The config values ``_apply_toolgraph_policy_snapshot`` reads (#1586).

    Uncopied, so the per-call comparison neither copies nor sorts the map; the
    bind stores a copy, so an in-place edit of the live map still compares
    unequal."""
    return cfg.server_name_map, cfg.risk_penalty_scale


def _pending_backend_key(sel_cfg: SelectiveConfig | None) -> tuple[str, str]:
    """The physical pending store *sel_cfg* resolves to (#1362).

    No selective config and ``pending_store="memory"`` are the same in-memory
    default; a SQLite store is identified by its resolved path, so two
    spellings of one file (``a/../x.db``, a symlinked directory) share one
    store rather than two connections that each expire the file's rows by
    their own TTL (#1365). Nothing else in ``SelectiveConfig`` changes where a
    row lands, so it is not part of the key.
    """
    if sel_cfg is None or sel_cfg.pending_store != "sqlite":
        return ("memory", "")
    path = sel_cfg.pending_store_path.expanduser()
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        # A symlink loop or an unreadable parent: the store fails to open
        # anyway, so the expanded spelling is as good a key as any.
        path = path.absolute()
    return ("sqlite", str(path))


class ProxyManager:
    def __init__(
        self,
        config: ProxyConfig,
        tracker: TokenTracker,
        index_engine: FileIndexer | None = None,
        surfacing_engine: SurfacingEngine | None = None,
        cache: ProxyCache | None = None,
        env_overrides: EnvOverlayResult | dict[str, Any] | None = None,
        progressive_reads_tracker: ProgressiveReadsTracker | None = None,
        selection_log: SelectionTelemetryLog | None = None,
        config_file_stamp: ConfigFileStamp | None = None,
    ) -> None:
        self._config_loader = ProxyConfigLoader(config.config_path, env_overrides=env_overrides)
        # The state of the file *config* was loaded from, when the caller took
        # it around that load; without it the file is stat()ed here (#1652).
        self._config_loader.seed(config, stamp=config_file_stamp)
        self.tracker = tracker
        self._index_engine = index_engine
        self._surfacing_engine = surfacing_engine
        self._cache = cache
        self._progressive_reads_tracker = progressive_reads_tracker
        self._selection_log = selection_log
        # Snapshots of the advertisement last returned by
        # ``get_proxy_tools()``, narrowed by
        # ``retain_registered_advertisement()`` to the names the server
        # actually registered (#908): names go into selection telemetry
        # (#467), the full infos feed tool-relevance ranking (#466), and
        # the reject reasons carry the hard filter's verdict (#465) plus any
        # registration decline (#908), alongside review-profile risk
        # penalties. Empty until the first advertisement.
        self._advertised_tools: list[str] = []
        self._advertised_infos: list[ProxyToolInfo] = []
        self._registered_description_infos: dict[str, ProxyToolInfo] = {}
        self._registered_recovery_snapshots: dict[str, RecoverySnapshot] = {}
        self._advertised_reject_reasons: dict[str, str] = {}
        # Called after an upstream replaces its tool catalogue mid-session so
        # the owner of the downstream registry can re-derive the verdict and
        # reconcile what it registered (#917). The manager deliberately knows
        # nothing about the MCP server object — registration lives in
        # ``server.py`` — so this is the whole seam. ``None`` (a library caller
        # that never sets it, or the CLI paths) keeps the pre-#917 behavior:
        # the catalogue moves, the advertisement does not.
        self._advertisement_listener: Callable[[], Awaitable[None]] | None = None
        # Composed ranking demotions for the advertised set (#466), keyed by
        # prefixed name: the #465 review demotion stacked with the #493 graph
        # risk penalty (``compose_risk_penalty``). ``_sources`` records each
        # one's provenance for #468 replay attribution. Both sparse (penalized
        # tools only) and rebuilt every get_proxy_tools() pass.
        self._advertised_risk_penalties: dict[str, float] = {}
        self._advertised_risk_penalty_sources: dict[str, str] = {}
        # #469 graph facts for the advertised set, keyed by prefixed name.
        # Recorded into each ranked candidate; never scored.
        self._advertised_graph_facts: dict[str, dict[str, Any]] = {}
        # Health flags for the #465 filter, computed ONCE per start() from
        # the persisted metrics store and held for the session — a tool must
        # not slide in and out of the advertisement as calls fail (what the
        # upstream declares IS re-read when it changes, #917), or telemetry
        # would
        # lie about the candidate set the client saw.
        self._unhealthy_tools: frozenset[tuple[str, str]] = frozenset()
        # #465 optional external tool-graph eligibility provider. Consulted
        # ONCE per start(), beside the health-flag precompute; the snapshots
        # below feed every get_proxy_tools() pass, including one a catalogue
        # change triggers (#917) — which is why the consult also records what
        # it covered, so a tool it never saw is not read as approved (#918). ``_toolgraph_external_rejects`` are
        # per-candidate verdicts (profile-gated in filter_tools);
        # ``_toolgraph_withhold_all`` is the whole-call fail-closed code (a
        # ``closed`` knob fired); ``_graph_generation`` pins selection
        # telemetry to the graph state (#468); ``_toolgraph_degraded`` records
        # that a failure resolved to ``open`` so the external rule family was
        # SKIPPED — surfaced loudly so a one-time ``open`` cannot silently
        # become a permanent enforcement blind spot.
        self._toolgraph_external_rejects: dict[tuple[str, str], str] = {}
        # ``(server, tool)`` keys the stdio consult covered, or ``None`` when no
        # stdio consult has run (disabled, bundle source, or a failure that took
        # the whole-call path). ``None`` means "do not judge coverage"; a set
        # means anything outside it is unconsulted (#918).
        self._toolgraph_consulted_keys: frozenset[tuple[str, str]] | None = None
        # #493 per-candidate graph ``risk_score`` mapped to a relevance
        # ``risk_penalty`` (scaled by ``risk_penalty_scale``), keyed by
        # ``(server, original_name)``. A best-effort enrichment of the consult:
        # ranking telemetry only, never exposure — so a rank_features failure
        # leaves this empty rather than touching the on_* knobs.
        self._toolgraph_risk_penalties: dict[tuple[str, str], float] = {}
        # #469 the sanitized per-candidate ``rank_features`` row each risk
        # score was derived from, same key. Denser than the penalty map above:
        # it keeps the clean (score ``0.0``) and unresolved (``None``) rows,
        # because a learned ranker must be able to tell "the graph looked and
        # found nothing wrong" from "the graph could not look" — the penalty
        # map, which is sparse by design, renders both as an absent key.
        self._toolgraph_graph_facts: dict[tuple[str, str], dict[str, Any]] = {}
        self._toolgraph_withhold_all: str | None = None
        self._graph_generation: int | None = None
        self._toolgraph_degraded: bool = False
        self._toolgraph_degraded_reason: str | None = None
        # #494 consult disk cache (lazy-opened per session, closed on stop() and
        # in the double-start guard so a reconfigured path reopens). ``from_cache``
        # records whether THIS session's verdict was served from a cache hit.
        self._toolgraph_cache: GraphConsultCache | None = None
        self._toolgraph_from_cache: bool = False
        # Portable bundle state.  A complete PolicySnapshot is built before
        # this reference is swapped, so tools/list and tools/call never observe
        # a half-parsed artifact during an atomic producer update.
        self._toolgraph_policy_snapshot: PolicySnapshot | None = None
        self._toolgraph_bundle_stamp: tuple[int, int, int] | None = None
        # The config values the adopted snapshot was validated against (#1586):
        # (bundle path, agent, query profile, exposure profile). The stamp is
        # only the file's identity, and the config reloads live, so an edit of
        # any of these must force the same full reload startup does.
        self._toolgraph_bundle_inputs: tuple[str, str, str, str] | None = None
        # WHICH source produced the current verdict fields — ``"bundle"``,
        # ``"stdio"`` or ``None``. Both sources write the same fields, so
        # retirement needs an explicit owner rather than inferring one from
        # which fields happen to be set, and it must be able to retire a
        # stdio-owned verdict too when Toolgraph is switched off.
        self._toolgraph_state_owner: str | None = None
        self._toolgraph_bundle_digest: str | None = None
        self._graph_instance_id: str | None = None
        self._toolgraph_would_block_calls: int = 0
        # Bundle-binding outcome split by ORIGIN, which the final reject codes
        # cannot express: the producer may itself declare ``DRIFTED`` /
        # ``UNMAPPED`` in the bundle, and ``_TOOLGRAPH_REASON_MAP`` collapses
        # those onto the very same codes STM emits when it computes a digest
        # mismatch or finds no decision. Counting the codes would therefore
        # blame the producer's own verdicts on a contract mismatch. Only the
        # STM-computed branches feed the all-fail diagnostic below.
        self._toolgraph_bind_stats: dict[str, int] = {}
        # The diagnosed cause of an ongoing all-fail episode, and a latch kept
        # SEPARATE from it: the episode is "the whole catalog is failing", so a
        # cause that shifts (unmapped → mixed as the catalog changes) is the
        # same episode and must not re-warn. Both clear on a healthy bind, so a
        # recurrence warns again.
        self._toolgraph_all_fail_cause: str | None = None
        self._toolgraph_all_fail_warned: bool = False
        # Findings of the last provenance advisory, so republishing into the
        # same insecure directory doesn't re-warn. ``None`` = never checked,
        # which is distinct from ``()`` = checked and clean.
        self._toolgraph_provenance_warned: tuple[str, ...] | None = None
        # Monotonic within a start/stop lifecycle. Portable policy decisions
        # are rebound only when this revision changes, avoiding O(catalog)
        # contract hashing on every tools/call hot path.
        self._tool_catalog_revision: int = 0
        # Client-visible tool names (``<prefix>__<tool>``) that some listing
        # this manager installed gave an ``outputSchema`` other than the SDK's
        # ``-> str`` one (#1756). A client may validate against any listing it
        # was given, for as long as it keeps it, and it knows a tool only by
        # that name, so a name in this set never has its text copy rewritten
        # again, whichever upstream tool later answers to it. Kept for this
        # manager's lifetime, across its stop()/start() cycles: a client's
        # cached listing outlives them. A new manager starts empty. A call is
        # checked under the name it was dispatched with, and keeps the value
        # when its connection was replaced before assembly (#1766).
        # Bounded: past the cap the rewrite is turned off for every
        # tool instead (``_sdk_rewrite_disabled``), which keeps every recorded
        # restriction in force without growing.
        self._sdk_schema_tainted: set[str] = set()
        self._sdk_rewrite_disabled = False
        self._toolgraph_bound_catalog_revision: int | None = None
        # The config values the current bind read (#1586): the catalog revision
        # alone missed a live ``server_name_map`` or ``risk_penalty_scale`` edit.
        self._toolgraph_bound_inputs: tuple[dict[str, str], float] | None = None
        self._connections: dict[str, UpstreamConnection] = {}
        # Configured servers whose startup connect FAILED (#580). Entries never
        # land in ``_connections`` (created only on a successful connect), so
        # without this map a startup-failed upstream is invisible in
        # ``stm_proxy_health`` — an operator sees only healthy servers and no
        # anomaly. name → short error summary; an entry is cleared if the
        # server later connects (e.g. via reconnect).
        self._failed_servers: dict[str, str] = {}
        self._stack: AsyncExitStack | None = None
        # One selective pending store per pending-store backend (#1365), keyed
        # by ``_pending_backend_key`` and held by an "owner" compressor that
        # only ``stop()`` closes. A call compresses through a ``with_policy``
        # view of its backend's owner, so servers on different backends — or on
        # one backend with different policies — never close each other's store.
        self._selective_owners: dict[tuple[str, str], SelectiveCompressor] = {}
        # The newest view decided per (server, tool), and the generation every
        # route was resolved under. An off-thread compress resolves its
        # (server, tool) route at write time (#898), so a write that started
        # under a superseded generation lands where, and evicts as, that tool's
        # current configuration says. See ``_decide_selective``.
        self._selective_routes: dict[tuple[str, str], SelectiveCompressor] = {}
        self._selective_routes_cfg: ProxyConfig | None = None
        self._selective_lock = asyncio.Lock()
        # Publication barrier for the off-thread selective write (#898). A
        # WORKER THREAD holds this while it resolves its route and writes its
        # selection key into that store; the event loop holds it while it
        # installs routes and while ``stop()`` clears them and closes the
        # owners, so the target cannot be retired underneath a write in
        # progress. Not the asyncio ``_selective_lock``: this one is taken from
        # a non-loop thread. See ``SelectiveCompressor._publish`` for why
        # resolving under the lock and writing outside it is not equivalent.
        self._selective_publish_mu = threading.Lock()
        self._extractor: FactExtractor | None = None
        self._extractor_cfg: ExtractionConfig | None = None
        self._extractor_lock = asyncio.Lock()
        # Extractors replaced by a rebuild and not yet confirmed closed. The
        # rebuilding task awaits the close itself, but that await can be
        # cancelled or raise, and once the instance is out of the slot no other
        # reference to it exists — it would leak its httpx client with nothing
        # left to retry the teardown. ``stop()`` closes whatever is still here.
        self._retiring_extractors: set[FactExtractor] = set()
        # Entries a teardown pass has claimed and is awaiting the close of.
        # Marking them here rather than removing them from the set above is what
        # keeps a claim from making its instance invisible for the length of a
        # close — which is how a ``stop()`` landing in that window used to walk
        # past one, leaving its late hand-back with no retry point (#904).
        self._retiring_inflight: set[FactExtractor] = set()
        # Entries a pass wanted to close but had to skip because they were
        # claimed. The skipping pass spends its trigger without an attempt, so
        # the request carries that attempt forward to whoever releases the
        # claim without having closed it.
        self._retiring_retry_requested: set[FactExtractor] = set()
        # In-memory counters for both INDEX-pipeline write paths
        # (auto_index_response + extract_and_store). Always instantiated for
        # library callers that inspect ``index_observability.snapshot()``.
        # See ``proxy/index_observability.py`` for the counter contract.
        self.index_observability = IndexObservability()
        # One progressive store per pending-store backend (#1362), keyed by
        # ``_pending_backend_key``. Stores are never swapped out from under a
        # key they hold: a publication on another backend opens its own store,
        # and only ``stop()`` closes them.
        self._progressive_stores: dict[tuple[str, str], ProgressiveStoreAdapter] = {}
        self._llm_compressor: LLMCompressor | None = None
        self._llm_compressor_cfg: LLMCompressorConfig | None = None
        self._llm_compressor_lock = asyncio.Lock()
        self._relevance_scorer_instance = self._create_scorer(config)
        self._relevance_scorer_cfg = config.relevance_scorer
        self._warn_if_scorer_unscanned(config.relevance_scorer)
        self._background_tasks: set[asyncio.Task] = set()
        # #868 shed bookkeeping. The latch keeps a sustained overload to one
        # warning, and re-arms once the set drains well below the cap so a
        # LATER burst is reported too (a one-shot latch would make every
        # subsequent overload invisible).
        self._background_shed_total: int = 0
        self._background_shed_warned: bool = False
        # True while stop() runs (#868): the drain loop must not race a
        # producer this manager creates itself, and the teardown that follows
        # must not gain new work either. Cleared when stop() finishes, so a
        # stop -> start reuse — and the documented "notification after stop
        # reschedules" contract — keep working.
        self._background_closed: bool = False
        # Set when stop() begins and kept until the next start() (#1125, #1128).
        # Unlike ``_background_closed`` it survives the end of teardown, so a
        # request that runs across or after stop() can still tell it happened,
        # and a manager never started (direct dispatch, tests) reads as running.
        self._stopped: bool = False
        # #557 ``tools/list_changed`` refresh bookkeeping. ``dirty`` marks
        # servers whose advertised tool list is known-stale; ``running`` holds
        # servers with a drain task in flight so notification bursts coalesce
        # into one refresh chain. See ``_schedule_tools_refresh``.
        self._tools_refresh_dirty: set[str] = set()
        self._tools_refresh_running: set[str] = set()
        # server -> its in-flight refresh task, so stop() can tell a straggler
        # from a stale ``running`` claim (#868).
        self._tools_refresh_tasks: dict[str, asyncio.Task] = {}
        # Writes buffered cache counts every CACHE_FLUSH_INTERVAL_SECONDS while
        # the manager runs (#1329); started by ``start()``, ended by ``stop()``.
        self._cache_flush_task: asyncio.Task[None] | None = None
        # Per-key stampede guard — identical concurrent ``call_tool``
        # invocations serialize on the same lock — the cache-eligible ones
        # that actually MISS. A disabled cache, a non-positive TTL and an
        # ineligible tool bypass the guard entirely, and a readable
        # lock-free fast-path hit returns before reaching it (see the shell's
        # docstring). What it buys for the rest is mutual exclusion per key
        # plus cache-mediated collapse: each entrant re-checks the cache under
        # the lock, so whoever stored a row that is still readable collapses
        # the ones behind it. It is NOT result coalescing — a caller whose
        # double-check still misses runs its own miss path, which may or may
        # not reach upstream.
        # ``KeyedLocks`` refcounts each entry (holders + waiters) so it
        # survives exactly as long as someone references it and the dict stays
        # bounded by the number of in-flight unique keys. Shared with
        # ``SurfacingEngine``, which guards its LTM search the same way.
        self._key_locks = KeyedLocks()
        # F6: one WARNING on first progressive call when ``injection_mode`` is
        # ``"prepend"`` — that mode still skips surfacing on progressive to
        # preserve the ``stm_proxy_read_more`` offset invariant.
        self._warned_prepend_on_progressive = False

    async def start(self) -> None:
        """Connect to all upstream servers, discover their tools."""
        self._stopped = False
        # Guard against double start — close previous stack to avoid leaking connections
        if self._stack is not None:
            for conn in self._connections.values():
                if conn.owner is not None or conn.stack is not None:
                    try:
                        await self._close_connection_resources(conn)
                    except Exception as cleanup_exc:
                        # Redact + no exc_info (#605): these resources wrap a
                        # transport opened with the credentialed
                        # ``conn.config.url``, so a close failure's traceback
                        # tail could leak the token even at DEBUG. Route
                        # through the #593 choke point.
                        logger.debug(
                            "Failed to close connection stack for '%s' in double-start guard: %s",
                            conn.name,
                            _safe_error_text(cleanup_exc),
                        )
            try:
                await self._stack.aclose()
            except Exception:
                logger.debug("Failed to close previous stack in double-start guard", exc_info=True)
            self._connections.clear()
            self._tool_catalog_revision = 0
            self._toolgraph_bound_catalog_revision = None
            self._toolgraph_bound_inputs = None
            # Drop stale startup-failure records (#580): a manager reused across
            # ``start()`` calls (new config, or a server removed) must not keep
            # reporting a previous session's failed upstream in
            # ``stm_proxy_health``. The next connect pass repopulates from the
            # current config.
            self._failed_servers.clear()
            # Reset the #557 refresh bookkeeping alongside the connections it
            # tracks (same rationale as in ``stop()``): a ``running`` entry
            # orphaned by a never-started drain task would silently drop every
            # ``list_changed`` notification for that server this session.
            self._tools_refresh_dirty.clear()
            # Cancel live refresh tasks rather than only dropping their claims
            # (#868): a survivor would keep running against the connections
            # being replaced, and the next notification would schedule a
            # second cap-exempt refresh for the same server beside it.
            #
            # cancel() is only a REQUEST, so wait for the unwind before
            # deciding what to forget. Clearing the map on the request alone
            # would orphan a task that delays cancellation: alive, unclaimed,
            # and joined by a fresh cap-exempt refresh on the next
            # notification — one more per start cycle. A task that does not
            # unwind in time keeps its entry and its claim, exactly as in
            # ``stop()``.
            live_refreshes = list(self._tools_refresh_tasks.values())
            for refresh_task in live_refreshes:
                refresh_task.cancel()
            if live_refreshes:
                await asyncio.wait(live_refreshes, timeout=BACKGROUND_DRAIN_BUDGET_SECONDS)
            self._tools_refresh_tasks = {
                name: task for name, task in self._tools_refresh_tasks.items() if not task.done()
            }
            self._tools_refresh_running.intersection_update(self._tools_refresh_tasks)
            # Close the consult cache too so a re-entry that changed
            # ``toolgraph.consult_cache_path`` reopens the right DB (#494). Mirror
            # the stack-close try/except above: always null the handle so a failed
            # close cannot leave a stale closed connection for the next start.
            if self._toolgraph_cache is not None:
                try:
                    self._toolgraph_cache.close()
                except Exception:
                    logger.debug(
                        "Failed to close tool-graph consult cache in double-start guard",
                        exc_info=True,
                    )
                self._toolgraph_cache = None
        self._reset_toolgraph_session_state()
        self._stack = AsyncExitStack()

        # ONE loader read for everything this startup path derives. ``_config``
        # is a property over the hot-reload loader, so each access can return a
        # newer generation than the last; taking the snapshot here is what lets
        # the servers, the global compression default and the extraction config
        # below describe the same file.
        cfg_snap = self._config
        servers = cfg_snap.upstream_servers
        if not servers:
            # Fallback re-load of a file the server startup path typically
            # already loaded (env-enabled proxy, upstreams only in the file).
            # log_warnings=False so the advisory permissive-mode /
            # unknown-key warnings don't fire twice per startup (#611);
            # a parse *failure* still logs.
            loaded = ProxyConfig.load_from_file(cfg_snap.config_path, log_warnings=False)
            servers = loaded.upstream_servers if loaded else {}

        ext_cfg = cfg_snap.extraction

        # #610: warn loudly when an LLM path will send raw upstream responses
        # UNSCANNED to an external provider (privacy_scan_enabled=false). The
        # scan is default-on; an operator who flips it off otherwise gets no
        # signal that credential redaction (#289) is now off. Scoped to
        # *external* destinations — a local Ollama endpoint never leaves the
        # machine, so a scan-off local path is not flagged.
        #
        # Compression (Stage 2) runs in every deployment, so its warning is
        # unconditional. Extraction (Stage 4b) only fires when an index engine
        # is wired (gated at the call site, manager.py ~L3768); the standalone
        # ``mms`` server has none, so extraction never reaches the provider
        # there — its warning is gated on the same condition to stay accurate.
        comp_leak_paths: list[str] = []
        comp_dests: set[str] = set()
        # Resolved against the snapshot taken above, so every server in the
        # sweep is judged under one global default — reading ``self._config``
        # per server would let a reload land mid-loop and warn about the first
        # servers under the old default and the rest under the new one. (When
        # ``servers`` came from the fallback file re-load above, its entries
        # and this default are still two reads of the same path; that pairing
        # predates #924 and is untouched here.)
        for srv_name, srv_cfg in servers.items():
            srv_comp, _ = effective_compression_pair(srv_cfg, None, cfg_snap)
            srv_llm = srv_cfg.llm
            srv_leaks = _llm_compression_leaks(srv_comp, srv_llm)
            if srv_leaks and srv_llm is not None:
                comp_leak_paths.append(f"server '{srv_name}'")
                comp_dests.add(_describe_llm_destination(srv_llm))
            for tool_name, override in srv_cfg.tool_overrides.items():
                tool_comp, _ = effective_compression_pair(srv_cfg, override, cfg_snap)
                tool_llm = override.llm or srv_llm
                # A tool that inherits both strategy and llm from the server is
                # already covered by the server-level entry — don't double-list.
                inherits = override.compression is None and override.llm is None
                if (
                    _llm_compression_leaks(tool_comp, tool_llm)
                    and tool_llm is not None
                    and not (srv_leaks and inherits)
                ):
                    comp_leak_paths.append(f"server '{srv_name}' tool '{tool_name}'")
                    comp_dests.add(_describe_llm_destination(tool_llm))
        if comp_leak_paths:
            logger.warning(
                "LLM compression enabled (%s) with privacy_scan_enabled=false — raw "
                "upstream responses will be sent UNSCANNED to %s; credential "
                "redaction (#289) is off",
                ", ".join(comp_leak_paths),
                ", ".join(sorted(comp_dests)),
            )

        if self._index_engine is not None:
            ext_llm = ext_cfg.effective_llm()
            if (
                ext_cfg.strategy in (ExtractionStrategy.LLM, ExtractionStrategy.HYBRID)
                and not ext_llm.privacy_scan_enabled
                and ext_llm.is_external_destination()
            ):
                ext_leak_paths: list[str] = []
                if ext_cfg.enabled:
                    ext_leak_paths.append("extraction.enabled")
                for srv_name, srv_cfg in servers.items():
                    if srv_cfg.extraction is True:
                        ext_leak_paths.append(f"server '{srv_name}'")
                    for tool_name, override in srv_cfg.tool_overrides.items():
                        if override.extraction is True:
                            ext_leak_paths.append(f"server '{srv_name}' tool '{tool_name}'")
                if ext_leak_paths:
                    logger.warning(
                        "LLM extraction enabled (%s) with privacy_scan_enabled=false — "
                        "raw upstream responses will be sent UNSCANNED to %s; credential "
                        "redaction (#289) is off",
                        ", ".join(ext_leak_paths),
                        _describe_llm_destination(ext_llm),
                    )

        # Composed-name uniqueness (prefix uniqueness is validated in
        # ``ProxyConfig._check_unique_upstream_prefixes``; ``model_construct()``
        # or a future config source could bypass it) and the 64-char overflow
        # rule are enforced at EXPOSURE time by the #465 eligibility filter
        # in ``get_proxy_tools()`` — the single choke point, so the verdicts
        # reach telemetry and the reconnect path gets the same treatment.
        # Registration iterates the filter's output, so two handlers can
        # never race for one composed name. ``_connect_server`` keeps every
        # discovered tool and only logs guidance.
        for name, cfg in servers.items():
            try:
                await self._connect_server(name, cfg)
            except Exception as exc:
                # Redact the exception text ONCE, then reuse it for both the
                # operator log and the health record (#580). httpx transport
                # exceptions embed the credentialed request URL, so an unredacted
                # path would leak the token — via ``stm_proxy_health`` to the MCP
                # client/model, or via the log. Do NOT use ``logger.exception``:
                # its traceback tail repeats the raw, unredacted exception string.
                redacted = _safe_error_text(exc)
                logger.error("Failed to connect to upstream server '%s': %s", name, redacted)
                # Record the failure so ``get_upstream_health`` can report the
                # configured-but-dead server — otherwise it is absent from
                # ``stm_proxy_health`` entirely (no ``_connections`` entry is
                # created on a failed connect) and the degradation is
                # undiagnosable from inside the session.
                self._failed_servers[name] = redacted

        # #465: evaluate per-tool health once per session, before the first
        # advertisement. get_proxy_tools() applies this cached snapshot, so a
        # tool does not slide in and out as calls fail; the next start()
        # re-evaluates (startup-grained half-open probing — see
        # proxy/tool_eligibility.py). Without a metrics store (metrics
        # disabled) there is no health signal and the filter runs on
        # config/structural rules alone.
        # ONE read for the whole startup enforcement decision (#871). Reading
        # ``enabled`` and ``source`` separately let a reload land between them:
        # the gate could see enforcement ON from one generation and pick a
        # source from another, and the refresh would then return at its own
        # gate — leaving a strict profile enabled with no verdict at all.
        cfg_start = self._config
        exposure_cfg = cfg_start.exposure
        self._unhealthy_tools = compute_health_flags(self.tracker.metrics_store, exposure_cfg)
        if (
            self.tracker.metrics_store is None
            and exposure_cfg.profile is not ExposureProfile.EXPLORE
        ):
            logger.info(
                "Exposure profile '%s' active without a metrics store — "
                "health-based eligibility signals unavailable",
                exposure_cfg.profile.value,
            )

        # #465: consult the optional external tool-graph eligibility provider
        # once, beside the health-flag precompute, so its verdict joins the
        # exposure filter for the rest of the session. A ``fail_start`` knob
        # raises here — before any tool is advertised — which is the intended
        # loud failure (a broken/typo'd provider must not silently disable
        # enforcement).
        if cfg_start.toolgraph.enabled:
            if cfg_start.toolgraph.source == "bundle":
                self._refresh_toolgraph_bundle(force=True, startup=True, cfg_live=cfg_start)
            else:
                await self._consult_toolgraph(cfg_start.toolgraph)

        self._start_cache_flush()

    def _start_cache_flush(self) -> None:
        """Start the periodic cache-count flush, replacing any earlier one.

        Only with a metrics store: without one the tracker buffers nothing."""
        self._cancel_cache_flush()
        if self.tracker.metrics_store is not None:
            self._cache_flush_task = asyncio.create_task(
                self.tracker.run_cache_flush_loop(), name="cache-count-flush"
            )

    def _cancel_cache_flush(self) -> asyncio.Task[None] | None:
        """Request the periodic flush to stop; synchronous, so a teardown
        cancelled at its first await has still ended the timer. Returns the
        task for a caller that wants to wait for it."""
        task, self._cache_flush_task = self._cache_flush_task, None
        if task is not None and not task.done():
            task.cancel()
        return task

    def _reject_toolgraph_bundle(
        self, exc: Exception, *, startup: bool, cfg_live: ProxyConfig | None = None
    ) -> None:
        """Shared rejection semantics for a failed bundle reload.

        ``cfg_live`` is the generation the CALLER is deciding on. Enforcement
        passes its own read so the withhold state recorded here and the verdict
        that consults it cannot come from two different profiles (#871); other
        callers pass nothing and this takes its own live read, which is what
        they did before the parameter existed.

        OSError/PolicyBundleError are the expected rejection classes; any
        other exception escaping the reload — a malformed bundle, or an
        internal loader/stat/config error inside the reload regions — must
        ride the SAME semantics rather than escape (#866): at startup an
        escape aborted the whole MCP server, and at runtime it crashed the
        in-flight tools/call (or advertisement rebuild) that triggered the
        reload. Strict still fails closed (and, at startup, loudly via
        :class:`ToolgraphStartupError`); review degrades. Only the *reload*
        rides this barrier — snapshot rebinding is deliberately outside it, so
        an internal binding bug stays a loud programming error instead of
        masquerading as an invalid bundle.
        """
        # Drop the stored stamp: after a transient failure the path can come
        # back stamp-identical, and the unchanged-stamp early return would
        # then skip the full reload that clears this degraded/withhold state —
        # leaving strict withholding forever. Forcing the next refresh through
        # a full re-adopt makes recovery automatic.
        self._toolgraph_bundle_stamp = None
        self._toolgraph_bundle_inputs = None
        # A bundle failure must not INHERIT a stdio consult's verdicts by
        # relabelling them: under review the stale stdio rejects would keep
        # enforcing while health reports bundle enforcement as degraded, and
        # the last-known-good rebind below would rebind a snapshot that source
        # never produced. Only genuinely bundle-owned state is kept.
        if self._toolgraph_state_owner == "stdio":
            self._retire_toolgraph_state(owners=("stdio",))
        self._toolgraph_state_owner = "bundle"
        expected = isinstance(exc, (OSError, PolicyBundleError))
        self._toolgraph_degraded = True
        self._toolgraph_degraded_reason = REASON_TOOLGRAPH_PROTOCOL_ERROR
        # Live, like the binding below: ``_toolgraph_withhold_all`` persists.
        cfg_live = cfg_live if cfg_live is not None else self._config
        if cfg_live.exposure.profile is ExposureProfile.STRICT:
            self._toolgraph_withhold_all = REASON_TOOLGRAPH_PROTOCOL_ERROR
            # Fail-closed supersedes binding: nothing is withheld *because*
            # it failed to bind any more, it is withheld because the reload
            # produced no trusted snapshot. Keeping the old snapshot's
            # diagnosis would pair a live protocol error with a stale
            # mapping/digest cause and send the operator after the wrong thing.
            self._toolgraph_bind_stats = {}
            self._toolgraph_all_fail_cause = None
            self._toolgraph_all_fail_warned = False
            # The diagnostics the bind produced are gone, so the bind no longer
            # describes current state: a later relaxed rejection must rebind
            # the kept snapshot even when the catalog and bind inputs are equal.
            self._toolgraph_bound_inputs = None
            if startup:
                # The split is by exception family, not by proven cause:
                # OSError/PolicyBundleError are the two the reload raises
                # deliberately, so "invalid bundle" is a fair summary of them;
                # anything else is a fault nobody classified, and calling that
                # an invalid bundle can send the operator to republish a file
                # that was never the problem. Neither family *proves* the
                # artifact's state — a stat() OSError can be transient, and a
                # ~nosuchuser RuntimeError really is bad configuration — so the
                # exception is carried through as the cause either way.
                summary = (
                    "Invalid Toolgraph policy bundle"
                    if expected
                    else "Toolgraph policy bundle reload failed"
                )
                raise ToolgraphStartupError(f"{summary}: {exc}") from exc
        else:
            # Fail-closed is STRICT's rule alone, and ``_toolgraph_withhold_all``
            # is read profile-independently by ``filter_tools``. A withhold
            # recorded under an earlier strict generation must therefore be
            # cleared when a later failure is judged under review/explore —
            # otherwise the relaxed profile keeps advertising nothing and
            # reporting a strict verdict nothing live agrees with.
            self._toolgraph_withhold_all = None
            if self._toolgraph_policy_snapshot is not None and self._toolgraph_needs_rebind(
                cfg_live
            ):
                # Review mode keeps serving the last-known-good policy, but a
                # changed catalog or bind input must still be rebound once so
                # newly added, drifted or remapped tools are counted as
                # would-block instead of escaping the stale snapshot.
                self._apply_toolgraph_policy_snapshot(
                    self._toolgraph_policy_snapshot, cfg_live=cfg_live
                )
        # Unexpected classes keep their traceback: the message alone names
        # neither the raise site nor the class family the next fix should
        # widen to expect.
        logger.warning("Toolgraph policy bundle reload rejected: %s", exc, exc_info=not expected)

    def _retire_toolgraph_state(self, *, owners: tuple[str, ...]) -> None:
        """Drop enforcement state once live config stops backing it.

        Verdicts outlive the request that produced them by design, so nothing
        retired them when the config that produced them went away: a reload
        that sets ``toolgraph.enabled: false`` (or moves ``source`` off
        ``bundle``) used to return from the refresh with the maps intact, and
        ``get_proxy_tools`` kept feeding those stale rejects to the exposure
        filter — a tool still withheld by a feature the operator turned off.

        *owners* names which producers this retirement is entitled to clear.
        Turning Toolgraph off retires whoever owns the state, including the
        startup stdio consult; moving ``source`` between the two retires only
        the source being left, so the incoming one starts clean. Ownership is
        explicit rather than inferred from which fields are populated: both
        sources write the SAME fields and this runs on every advertisement
        build, so an inferred owner would let the bundle gate wipe a stdio
        consult's verdict once per rebuild.

        A stdio verdict retired here is NOT re-consulted: that consult is
        startup-only by design (nothing holds the adapter past ``start()``), so
        enabling stdio at runtime stays restart-bound. Retiring is still the
        right half to do — serving a verdict from a source the operator turned
        off is worse than serving none.
        """
        if self._toolgraph_state_owner not in owners:
            return
        self._reset_toolgraph_verdict_state()
        self._toolgraph_policy_snapshot = None
        self._toolgraph_bundle_stamp = None
        self._toolgraph_bundle_inputs = None
        self._toolgraph_bundle_digest = None
        self._graph_instance_id = None
        self._toolgraph_bind_stats = {}
        self._toolgraph_all_fail_cause = None
        self._toolgraph_all_fail_warned = False
        self._toolgraph_bound_catalog_revision = None
        self._toolgraph_bound_inputs = None
        # Re-advise if the same path is adopted again later: the finding is
        # about a directory this manager is no longer watching.
        self._toolgraph_provenance_warned = None
        retired = self._toolgraph_state_owner
        self._toolgraph_state_owner = None
        logger.info(
            "Toolgraph %s enforcement is no longer configured — retired its policy "
            "state and every verdict derived from it",
            retired,
        )

    def _refresh_toolgraph_bundle(
        self,
        *,
        force: bool = False,
        startup: bool = False,
        cfg_live: ProxyConfig | None = None,
    ) -> None:
        """Reload a changed portable policy artifact with atomic swap semantics.

        Reads LIVE config: what it adopts — the policy snapshot, the bind maps,
        the withhold state — outlives the request that triggered the refresh.
        ``cfg_live`` lets a caller that is already deciding on one live
        generation hand it down instead of taking a second read that could
        straddle a reload (#871); omitting it takes a fresh live read, which is
        what every caller did before the parameter existed.
        """
        cfg_live = cfg_live if cfg_live is not None else self._config
        cfg = cfg_live.toolgraph
        if not cfg.enabled:
            # Off means off, whichever source produced what is still in force.
            self._retire_toolgraph_state(owners=("bundle", "stdio"))
            return
        if cfg.source != "bundle":
            # Still enabled, just not by this source: retire only the bundle's
            # own state so a live stdio verdict survives the advertisement
            # rebuilds that call through here.
            self._retire_toolgraph_state(owners=("bundle",))
            return
        try:
            # ``expanduser`` is inside the barrier too: a ``~nosuchuser`` path
            # raises RuntimeError, not OSError, and must reject, not escape.
            path = cfg.bundle_path.expanduser()
            # Deliberate O(1) syscall on every proxied tools/call and each
            # advertisement build (startup, call-time enforcement,
            # get_proxy_tools): a
            # freshly published denial must take effect before cache lookup or
            # upstream dispatch. Catalog hashing remains revision-gated, so
            # freshness does not become O(tool count).
            stat = path.stat()
            stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except Exception as exc:
            self._reject_toolgraph_bundle(exc, startup=startup, cfg_live=cfg_live)
            return
        # What the validation below reads from config (#1586). The stamp says
        # only that the FILE is unchanged; the config reloads live, so an edit
        # of the agent, either profile, or the path (a hardlink or symlink
        # target has the old file's stamp) must re-run the checks startup runs.
        inputs = (str(path), cfg.agent_id, cfg.query_profile, cfg_live.exposure.profile.value)
        if (
            not force
            and stamp == self._toolgraph_bundle_stamp
            and inputs == self._toolgraph_bundle_inputs
        ):
            # tools/list_changed may have altered the live catalog, or a live
            # edit the bind inputs, while the artifact itself stayed unchanged.
            # Rebind the immutable decisions so new/mutated/remapped tools
            # become UNMAPPED/DRIFTED before either advertisement or a direct
            # call. Deliberately OUTSIDE the
            # reject barrier (like the post-load apply below): a bug in
            # binding is not an invalid bundle, and reporting it as one would
            # send the operator after the artifact instead of the code. It
            # stays loud so the bug is fixed, not degraded around.
            if self._toolgraph_policy_snapshot is not None and self._toolgraph_needs_rebind(
                cfg_live
            ):
                self._apply_toolgraph_policy_snapshot(
                    self._toolgraph_policy_snapshot, cfg_live=cfg_live
                )
            return
        try:
            active_profile = cfg_live.exposure.profile.value
            if cfg.query_profile != active_profile:
                raise PolicyBundleError(
                    "toolgraph.query_profile must match exposure.profile in bundle mode "
                    f"({cfg.query_profile!r} != {active_profile!r})"
                )
            snapshot = load_policy_bundle(
                path,
                expected_agent=cfg.agent_id,
                expected_profile=active_profile,
            )
            # Re-stat after reading. If a non-atomic writer changed the file in
            # between, do not adopt bytes whose identity we cannot pin.
            after = path.stat()
            after_stamp = (after.st_ino, after.st_size, after.st_mtime_ns)
            if after_stamp != stamp:
                raise PolicyBundleError("policy bundle changed while it was being read")
        except Exception as exc:
            self._reject_toolgraph_bundle(exc, startup=startup, cfg_live=cfg_live)
            return

        # Bind FIRST, publish the bundle's identity second (#940). Binding is
        # deliberately outside the reject barrier — a bug here is not an
        # invalid artifact — but it can still raise, and
        # ``_apply_toolgraph_policy_snapshot`` builds its maps in locals and
        # publishes them only once it has finished. Assigning the metadata
        # ahead of it would leave a failure reporting the NEW bundle's
        # snapshot, digest and generation over the OLD bundle's decisions, and
        # settle there: the stamp would already match, so no later refresh
        # would re-enter this path. With the order below a failed bind changes
        # nothing at all, and the unchanged stamp makes the next refresh retry.
        # The two halves are separated by no await, so nothing observes the
        # manager between them.
        self._apply_toolgraph_policy_snapshot(snapshot, cfg_live=cfg_live)
        self._toolgraph_policy_snapshot = snapshot
        self._toolgraph_bundle_stamp = after_stamp
        self._toolgraph_bundle_inputs = inputs
        self._toolgraph_state_owner = "bundle"
        self._toolgraph_bundle_digest = snapshot.bundle_digest
        self._graph_instance_id = snapshot.instance_id
        self._graph_generation = snapshot.generation
        self._toolgraph_degraded = False
        self._toolgraph_degraded_reason = None
        self._toolgraph_withhold_all = None
        # Adoption is an owner transition, so the retired source's provenance
        # goes with it: a bundle read from disk just now is not "from cache",
        # whatever the stdio consult it replaced was served from (#919). Like
        # the metadata above, it stays on the far side of the bind.
        self._clear_toolgraph_source_provenance()
        self._warn_on_bundle_provenance(path)
        logger.info(
            "Toolgraph policy bundle active: instance %s generation %d digest %s",
            snapshot.instance_id,
            snapshot.generation,
            snapshot.bundle_digest[:12],
        )

    def _warn_on_bundle_provenance(self, path: Path) -> None:
        """Advisory: report mode/ownership signs that others could substitute it.

        Called only where a bundle is actually adopted, so it costs a handful of
        stats per republish rather than one per tools/call. Latched on the
        findings themselves: republishing into the same insecure directory is
        the same unfixed problem, not news, but a newly-introduced one is.
        """
        findings = bundle_provenance_warnings(path)
        if tuple(findings) == self._toolgraph_provenance_warned:
            return
        self._toolgraph_provenance_warned = tuple(findings)
        if not findings:
            return
        logger.warning(
            "Toolgraph policy bundle is not protected from substitution — it is the "
            "gateway's only enforcement authority and is unsigned, so anyone who can "
            "write it decides what this proxy exposes: %s",
            "; ".join(findings),
        )

    def _apply_toolgraph_policy_snapshot(
        self, snapshot: PolicySnapshot, *, cfg_live: ProxyConfig | None = None
    ) -> None:
        """Bind portable qualified decisions to the current live MCP catalog.

        Reads LIVE config, not a request snapshot: the maps built here
        (``_toolgraph_external_rejects``, ``_toolgraph_risk_penalties``)
        persist across requests and are the enforcement authority for every
        later call, so binding them from a snapshot pinned before an upstream
        call would let a stale ``server_name_map`` keep allowing a tool the
        current mapping denies. Same rule as ``_get_extractor``: a value that
        outlives the call reads live. ``cfg_live`` carries the caller's own
        live read down so one refresh decision uses one generation (#871).
        """
        cfg = (cfg_live if cfg_live is not None else self._config).toolgraph
        rejects: dict[tuple[str, str], str] = {}
        penalties: dict[tuple[str, str], float] = {}
        facts: dict[tuple[str, str], dict[str, Any]] = {}
        catalog_total = 0
        stm_unmapped = 0
        stm_drifted = 0
        for conn in self._connections.values():
            graph_server = cfg.server_name_map.get(conn.name, conn.name)
            for tool in conn.tools:
                catalog_total += 1
                key = (conn.name, tool.name)
                qualified = f"{graph_server}::{tool.name}"
                decision = snapshot.decisions.get(qualified)
                if decision is None:
                    rejects[key] = REASON_TOOLGRAPH_UNMAPPED
                    stm_unmapped += 1
                    continue
                digest = tool_contract_digest(
                    server=graph_server,
                    name=tool.name,
                    description=tool.description,
                    input_schema=tool.input_schema,
                    annotations=getattr(tool, "annotations", None),
                )
                if digest != decision.contract_digest:
                    rejects[key] = REASON_TOOLGRAPH_DRIFTED
                    stm_drifted += 1
                    continue
                if decision.reject_code is not None:
                    rejects[key] = decision.reject_code
                if decision.risk_score is not None and decision.risk_score > 0:
                    # ``> 0`` after scaling, like the stdio path: with
                    # ``risk_penalty_scale: 0`` every penalty is 0.0, and
                    # storing those would make ``risk_penalty_count`` report
                    # demotions in the configuration that turned them off.
                    penalty = min(decision.risk_score * cfg.risk_penalty_scale, 1.0)
                    if penalty > 0:
                        penalties[key] = penalty
                # A portable bundle carries the compiled decision and its
                # ``risk_score``, NOT the ``rank_features`` row behind it, so
                # this path can only ever populate that one fact (#469). The
                # row is still emitted with its full key set and the rest
                # ``None``: "bound to a graph decision, facts unavailable" is a
                # different state from "no graph at all" (which records no row),
                # and a reader must not have to infer which one it is looking
                # at from a missing key. Richer bundle facts need a bundle
                # format change upstream.
                facts[key] = sanitize_graph_facts_row({"risk_score": decision.risk_score})
        self._toolgraph_external_rejects = rejects
        # Bundle decisions are rebound against the LIVE catalog every time this
        # runs, so a bundle covers whatever exists now — there is no such thing
        # as an unconsulted candidate here. Any coverage a previous stdio
        # consult recorded must go with the owner change, or a live
        # stdio → bundle switch would keep rejecting bundle-APPROVED tools as
        # ``toolgraph_unconsulted`` (#918).
        self._toolgraph_consulted_keys = None
        self._toolgraph_risk_penalties = penalties
        self._toolgraph_graph_facts = facts
        self._toolgraph_bind_stats = {
            "catalog_total": catalog_total,
            "stm_unmapped": stm_unmapped,
            "stm_drifted": stm_drifted,
        }
        self._warn_on_total_bind_failure(catalog_total, stm_unmapped, stm_drifted)
        self._toolgraph_bound_catalog_revision = self._tool_catalog_revision
        bound_map, bound_scale = _toolgraph_bind_inputs(cfg)
        self._toolgraph_bound_inputs = (dict(bound_map), bound_scale)

    def _toolgraph_needs_rebind(self, cfg_live: ProxyConfig) -> bool:
        """Whether the bound maps no longer describe the live catalog or config.

        The bind reads the live catalog and two config values; a change to any
        of them leaves the maps stale even when the bundle file is unchanged."""
        return (
            self._toolgraph_bound_catalog_revision != self._tool_catalog_revision
            or self._toolgraph_bound_inputs != _toolgraph_bind_inputs(cfg_live.toolgraph)
        )

    def _warn_on_total_bind_failure(self, total: int, unmapped: int, drifted: int) -> None:
        """Name the likely cause when binding rejects the WHOLE live catalog.

        A catalog-wide bind failure is nearly always one misconfiguration, not
        N independent ones: either the producer's ``tool_contract_digest``
        algorithm no longer agrees with ours (every tool drifts), or
        ``server_name_map`` does not match the crawl (nothing maps). Under
        ``strict`` both withhold every tool, and the reject codes alone give an
        operator no way to tell a mass mismatch from a deliberate deny. A
        partial failure is deliberately NOT warned: some drift is normal and
        routine noise would train operators to ignore this line.
        """
        cause: str | None = None
        if total > 0:
            if unmapped == total:
                cause = "unmapped"
            elif drifted == total:
                cause = "drifted"
            elif unmapped + drifted == total:
                cause = "mixed"
        self._toolgraph_all_fail_cause = cause
        if cause is None:
            self._toolgraph_all_fail_warned = False
            return
        if self._toolgraph_all_fail_warned:
            return
        self._toolgraph_all_fail_warned = True
        if cause == "unmapped":
            logger.warning(
                "Toolgraph policy bundle maps none of the %d live tools — check that "
                "toolgraph.server_name_map matches the server names Toolgraph crawled "
                "(every tool is withheld under the strict profile)",
                total,
            )
        elif cause == "drifted":
            logger.warning(
                "Toolgraph contract digests disagree for all %d live tools — the bundle "
                "is likely built from a stale catalog, or its producer's digest algorithm "
                "no longer matches this STM version (every tool is withheld under the "
                "strict profile)",
                total,
            )
        else:
            logger.warning(
                "Toolgraph policy bundle binds none of the %d live tools (%d unmapped, "
                "%d drifted) — check toolgraph.server_name_map and republish the bundle "
                "from the current catalog (every tool is withheld under the strict profile)",
                total,
                unmapped,
                drifted,
            )

    def _enforce_toolgraph_call_policy(self, server: str, tool: str) -> None:
        """Apply the same policy snapshot at call time, before cache/upstream.

        Reads LIVE config throughout, deliberately excluded from the
        per-request snapshot (#871). The withhold state this consults is
        derived from live config in ``_reject_toolgraph_bundle`` and persists
        across requests, so evaluating the verdict against a pinned profile
        would split ONE decision across two generations: a request that pinned
        ``strict`` while live config moved to ``review`` would find
        ``_toolgraph_withhold_all`` unset — the reject never recorded one,
        because live said review — and return early, allowing a call it
        believed it was enforcing strictly. Enforcement reads one generation
        end to end; the loader read it costs is the price of that.
        """
        # ONE live read for the whole decision, threaded down: the gate, the
        # refresh it triggers, the rejection that refresh may record, and the
        # verdict below all evaluate the SAME generation. Letting the refresh
        # take its own read reopened the split from the other side — a
        # review→strict edit landing between the two reads let
        # ``_reject_toolgraph_bundle`` withhold under live strict while the
        # verdict here still read the pinned review and allowed the call.
        cfg_live = self._config
        cfg = cfg_live.toolgraph
        if not cfg.enabled or cfg.source != "bundle":
            return
        self._refresh_toolgraph_bundle(cfg_live=cfg_live)
        reason = self._toolgraph_withhold_all or self._toolgraph_external_rejects.get(
            (server, tool)
        )
        if reason is None:
            return
        if cfg_live.exposure.profile is ExposureProfile.STRICT:
            from mcp.server.mcpserver.exceptions import ToolError

            raise ToolError(
                f"Policy denied tool call '{server}/{tool}' ({reason}); "
                "refresh the Toolgraph policy bundle after review"
            )
        if cfg_live.exposure.profile is ExposureProfile.REVIEW:
            self._toolgraph_would_block_calls += 1
            logger.warning("Toolgraph review mode would block %s/%s (%s)", server, tool, reason)

    def _build_toolgraph_candidates(
        self, cfg: ToolgraphConfig
    ) -> tuple[dict[str, list[tuple[str, str]]], list[str]]:
        """Map every discovered upstream tool to its graph candidate ref.

        A ref is ``"<graph-server>::<tool>"`` where ``<graph-server>`` is the
        tool-graph's CRAWLED server name — an independent string from STM's own
        connection key, hence the ``server_name_map`` translation (identity
        when unmapped). Bare names risk ``AMBIGUOUS_TOOL``, so refs are always
        server-qualified. Refs are deduplicated for the batch consult; the
        returned map fans one ref's verdict back to EVERY STM
        ``(server, original_name)`` key that shares it (two upstreams mapped to
        one graph server with a same-named tool both inherit that verdict).

        Takes the consult's pinned config: the refs sent, the verdict stored
        for the session, and the mismatch diagnostic must all describe ONE
        generation, or a startup-time edit produces verdicts computed from an
        old agent/profile and a new mapping (#871).
        """
        name_map = cfg.server_name_map
        ref_to_keys: dict[str, list[tuple[str, str]]] = {}
        for conn in self._connections.values():
            graph_server = name_map.get(conn.name, conn.name)
            for t in conn.tools:
                ref = f"{graph_server}::{t.name}"
                ref_to_keys.setdefault(ref, []).append((conn.name, t.name))
        return ref_to_keys, list(ref_to_keys.keys())

    async def _consult_toolgraph(self, cfg: ToolgraphConfig | None = None) -> None:
        """Run the one-shot startup consult and cache its verdict (#465).

        Mirrors :func:`compute_health_flags`: consult once, hold the snapshot
        for the session. Since #917 the advertisement can be rebuilt when an
        upstream replaces its catalogue, so the snapshot also records WHICH
        candidates it covered (``_toolgraph_consulted_keys``) — a tool that
        appears later was never put to the graph and takes a
        ``toolgraph_unconsulted`` reason rather than being read as approved —
        profile-gated, so ``strict`` withholds it while ``review`` demotes and
        ``explore`` ignores (#918). The adapter is
        started, consulted, and stopped here — there is no per-request lazy
        start, so nothing holds the stdio child past startup. Failures are
        classified onto the configured ``on_*`` knobs; ``fail_start`` raises
        :class:`ToolgraphStartupError` (out of ``start()``) before any tool is
        advertised.
        """
        cfg = cfg if cfg is not None else self._config.toolgraph
        self._reset_toolgraph_verdict_state()
        self._toolgraph_state_owner = "stdio"

        ref_to_keys, refs = self._build_toolgraph_candidates(cfg)
        if not refs:
            logger.info(
                "Tool-graph provider enabled but no grammar-conforming upstream tools "
                "were discovered — consult skipped"
            )
            # A successful consult of nothing still covers nothing, which is a
            # different statement from "no consult happened" (#918). Leaving
            # coverage unknown here would fail OPEN for the upstream that comes
            # up with an empty catalogue and grows its first tool later.
            self._toolgraph_consulted_keys = frozenset()
            return

        adapter = ToolgraphConsultAdapter(cfg)
        graph_facts: dict[str, dict[str, Any]] = {}
        graph_scores: dict[str, float] = {}
        try:
            try:
                # ``start()`` re-raises raw transport errors (caught below as
                # unreachable); the consult itself is bounded by the adapter's
                # ``timeout_seconds`` (the realistic hang is a slow Neo4j query,
                # which happens during the consult, not during initialize()).
                await adapter.start()
                # #494: probe-then-hit/miss. The probe + any full consult run
                # INSIDE this try, so their transport/protocol faults still ride
                # the on_* knobs below — the disk cache can never mask a degraded
                # graph. Returns the same ``(interp, graph_facts)`` the rest of
                # this method already expects.
                interp, graph_facts, graph_scores = await self._run_consult(adapter, cfg, refs)
            finally:
                try:
                    await adapter.stop()
                except Exception:
                    logger.debug("Tool-graph adapter stop() failed", exc_info=True)
        except _TOOLGRAPH_UNREACHABLE_ERRORS as exc:
            self._tg_whole_call(
                cfg.on_unreachable, REASON_TOOLGRAPH_UNREACHABLE, exception_summary(exc)
            )
            return
        except ToolgraphProtocolError as exc:
            self._tg_whole_call(
                cfg.on_protocol_error, REASON_TOOLGRAPH_PROTOCOL_ERROR, exception_summary(exc)
            )
            return

        # Reachable + well-formed. Pin the generation even on an abort — the
        # graph responded, so it is a meaningful telemetry key.
        self._graph_generation = interp.graph_generation

        if not interp.agent_found:
            self._tg_whole_call(
                cfg.on_agent_not_found,
                REASON_TOOLGRAPH_AGENT_NOT_FOUND,
                f"agent_id {cfg.agent_id!r} is not registered in the tool-graph",
            )
            return

        # Per-candidate verdicts. TOOL_NOT_FOUND (the graph's blind spot) obeys
        # ``on_tool_not_found``: ``open`` keeps the working tool advertised,
        # ``closed`` rejects the uncrawled candidate.
        rejects = dict(interp.rejects)
        if cfg.on_tool_not_found == "open":
            for ref in interp.tool_not_found_refs:
                rejects.pop(ref, None)
        self._toolgraph_external_rejects = {
            key: code for ref, code in rejects.items() for key in ref_to_keys.get(ref, ())
        }
        # Every candidate this consult actually covered. The stdio consult runs
        # once per session, so a tool an upstream adds afterwards was never put
        # to the graph — and since #917 re-advertises, it would otherwise be
        # exposed with no verdict at all. Recorded here so ``get_proxy_tools``
        # can withhold what the graph has not seen instead of defaulting it to
        # allowed (#918).
        self._toolgraph_consulted_keys = frozenset(
            key for keys in ref_to_keys.values() for key in keys
        )
        if self._toolgraph_external_rejects:
            logger.info(
                "Tool-graph consult: %d candidate(s) rejected by the graph (generation %s)",
                len(self._toolgraph_external_rejects),
                self._graph_generation,
            )

        # #493 map each positive ``risk_score`` to a relevance ``risk_penalty``,
        # scaled by ``risk_penalty_scale`` and clamped to the ranker's [0,1]
        # range, fanned to every STM key sharing the ref. Ranking telemetry
        # only — never an exposure input, so a rejected-but-risky ref simply
        # never reaches the ranker (it is outside ``eligible``).
        scale = cfg.risk_penalty_scale
        # ``> 0`` keeps the map's meaning — penalized tools only. Since #469 the
        # enrichment also runs with ``risk_penalty_scale == 0`` (feature logging
        # wants the facts), and without this guard every scored candidate would
        # enter the map at ``0.0``: no score changes, but the "N candidate(s)
        # carry a graph risk penalty" line below would report demotions that do
        # not exist, in the exact configuration that turned them off.
        self._toolgraph_risk_penalties = {
            key: penalty
            for ref, score in graph_scores.items()
            if (penalty := min(score * scale, 1.0)) > 0.0
            for key in ref_to_keys.get(ref, ())
        }
        # #469: the facts behind those scores, fanned to the same STM keys and
        # kept whole — including the rows that produced no penalty at all.
        self._toolgraph_graph_facts = {
            key: row for ref, row in graph_facts.items() for key in ref_to_keys.get(ref, ())
        }
        if self._toolgraph_risk_penalties:
            logger.info(
                "Tool-graph consult: %d candidate(s) carry a graph risk penalty (generation %s)",
                len(self._toolgraph_risk_penalties),
                self._graph_generation,
            )
        self._warn_server_name_mismatch(interp.tool_not_found_refs, ref_to_keys, cfg)

    def _reset_toolgraph_verdict_state(self) -> None:
        """Clear the shared stdio/bundle verdict fields before a consult."""
        self._toolgraph_external_rejects = {}
        # Coverage is part of the verdict, not a fact about the catalogue: a
        # retired source, a switch to bundle mode, or a reused manager must not
        # leave a previous stdio consult judging candidates it never saw — in
        # either direction (stale approvals, or `toolgraph_unconsulted` from a
        # provider that is now off) (#918).
        self._toolgraph_consulted_keys = None
        self._toolgraph_risk_penalties = {}
        self._toolgraph_graph_facts = {}
        self._toolgraph_withhold_all = None
        self._graph_generation = None
        self._toolgraph_degraded = False
        self._toolgraph_degraded_reason = None
        self._clear_toolgraph_source_provenance()

    def _clear_toolgraph_source_provenance(self) -> None:
        """Drop what the CURRENT verdict's source says about its own freshness.

        Split out so the two paths that retire a source share one enumeration:
        the verdict reset above, and bundle adoption, which cannot use the
        reset itself without opening a fail-open window (see the call site).
        A field added here is picked up by both.
        """
        self._toolgraph_from_cache = False

    def _reset_toolgraph_session_state(self) -> None:
        """Drop every enforcement snapshot before a new start lifecycle."""
        self._reset_toolgraph_verdict_state()
        self._toolgraph_policy_snapshot = None
        self._toolgraph_bundle_stamp = None
        self._toolgraph_bundle_inputs = None
        self._toolgraph_state_owner = None
        self._toolgraph_bundle_digest = None
        self._graph_instance_id = None
        self._toolgraph_would_block_calls = 0
        self._tool_catalog_revision = 0
        self._toolgraph_bound_catalog_revision = None
        self._toolgraph_bound_inputs = None
        # The binding diagnostic describes a catalog this lifecycle destroyed.
        # Reset here, not in the double-start guard: the guard only fires when
        # a stack is still open, so a stop() → start() would otherwise carry a
        # dead catalog's stats into a startup that degrades before binding.
        self._toolgraph_bind_stats = {}
        self._toolgraph_all_fail_cause = None
        self._toolgraph_all_fail_warned = False
        # A new lifecycle may point at a different bundle_path; re-advise there.
        self._toolgraph_provenance_warned = None

    def _open_consult_cache(self, cfg: ToolgraphConfig) -> GraphConsultCache | None:
        """Lazily open the #494 consult disk cache; ``None`` when disabled.

        Best-effort: a cache that cannot be opened (bad path / perms / disk)
        degrades to no-cache for the session rather than failing startup — the
        consult itself is unaffected. Re-used across the session; the
        double-start guard closes it so a reconfigured path reopens.
        """
        if not cfg.consult_cache_enabled:
            return None
        if self._toolgraph_cache is None:
            try:
                cache = GraphConsultCache(
                    cfg.consult_cache_path.expanduser(),
                    max_scopes=cfg.consult_cache_max_scopes,
                )
                cache.initialize()
            except LocalKeyError as exc:
                # In the message, not the traceback: the default log formatter
                # withholds exception text, and the file name is what to fix.
                # Escaped here: the formatter leaves a message's own values to
                # the call site, and the path comes from configuration.
                logger.warning(
                    "Tool-graph consult cache disabled this session: %s — consulting "
                    "without the disk cache.",
                    _disp(str(exc)),
                )
                return None
            except Exception:
                logger.warning(
                    "Tool-graph consult cache could not be opened at %s — consulting "
                    "without the disk cache this session.",
                    _disp(str(cfg.consult_cache_path)),
                    exc_info=True,
                )
                return None
            self._toolgraph_cache = cache
        return self._toolgraph_cache

    async def _run_consult(
        self, adapter: ToolgraphConsultAdapter, cfg: ToolgraphConfig, refs: list[str]
    ) -> tuple[InterpretedVerdict, dict[str, dict[str, Any]], dict[str, float]]:
        """Probe-then-hit/miss consult (#494). Returns ``(interp, facts, scores)``.

        The penalty map travels with the facts instead of being re-derived from
        them: the live parser applies a duplicate-ref rule a deduplicated map
        cannot express, so a warm start that re-derived could disagree with the
        cold start whose row it is reading.

        Model A (strictly-fresh): with the cache enabled, a cheap
        ``eligible_tools([])`` probe reads the live ``graph_generation`` on EVERY
        start; the expensive ``eligible_tools(refs)`` + ``rank_features(refs)``
        evaluation is skipped only when the probed generation (plus provider,
        agent, profile, and candidate set) matches a cached row. Because the
        probe always contacts the graph, a degraded/unreachable graph is always
        re-detected (its fault propagates to the caller's ``on_*`` knobs) and
        never masked by the cache. Sets ``self._toolgraph_from_cache``.

        Only an agent-found full consult is written; a degraded / agent-not-found
        verdict is never cached. ``had_risk_scores`` records whether enrichment
        actually succeeded (not merely that it was wanted), so a transient
        ``rank_features`` failure is not cached as "no penalties".

        The enrichment runs when EITHER consumer wants it: the #493 risk
        penalty (``risk_penalty_scale > 0``) or #469 feature logging (the
        selection log exists). Gating it on the penalty scale alone would make
        an operator who turned penalties off also lose the facts, which are a
        separate product of the same call.
        """
        # Validate before the cache branch: a warm hit otherwise bypasses the
        # provider's request validation and can diverge from the cold path.
        validate_toolgraph_identifier(cfg.agent_id, "eligible_tools request agent")
        validate_toolgraph_identifier(cfg.query_profile, "eligible_tools request profile")
        for index, ref in enumerate(refs):
            validate_toolgraph_identifier(ref, f"eligible_tools request candidates[{index}]")

        want_features = cfg.risk_penalty_scale > 0.0 or self._selection_log is not None
        cache = self._open_consult_cache(cfg)
        if cache is None:
            # Cache disabled / unavailable — the pre-#494 path, verbatim.
            interp = interpret_verdict(await adapter.eligible_tools(refs))
            facts: dict[str, dict[str, Any]] = {}
            scores: dict[str, float] = {}
            if interp.agent_found and want_features:
                facts, scores, _ = await self._fetch_graph_facts(adapter, refs)
            return interp, facts, scores

        probe = interpret_verdict(await adapter.eligible_tools([]))
        if not probe.agent_found:
            # Agent unknown — no full consult; the caller maps this onto
            # ``on_agent_not_found`` exactly as the full-verdict abort would.
            return probe, {}, {}

        cand_hash = GraphConsultCache.candidate_hash(refs)
        prov_fp = cache.provider_fingerprint(cfg)
        row = cache.get(prov_fp, cfg.agent_id, cfg.query_profile, cand_hash, probe.graph_generation)
        if row is not None and (row["had_risk_scores"] or not want_features):
            self._toolgraph_from_cache = True
            interp = InterpretedVerdict(
                agent_found=True,
                rejects=dict(row["rejects"]),
                tool_not_found_refs=frozenset(row["tool_not_found_refs"]),
                graph_generation=probe.graph_generation,
            )
            # Re-sanitized on read (``GraphConsultCache.get``), so a hit and a
            # live consult produce the same row shape and the same closed
            # vocabularies even if the file was written by another version.
            facts = dict(row["graph_facts"]) if want_features else {}
            scores = dict(row["risk_scores"]) if want_features else {}
            return interp, facts, scores

        # Miss — full consult, then cache the raw facts on agent-found success.
        interp = interpret_verdict(await adapter.eligible_tools(refs))
        facts, scores, facts_ok = ({}, {}, False)
        if interp.agent_found and want_features:
            facts, scores, facts_ok = await self._fetch_graph_facts(adapter, refs)
        if interp.agent_found:
            cache.put(
                prov_fp,
                cfg.agent_id,
                cfg.query_profile,
                cand_hash,
                interp.graph_generation,
                rejects=interp.rejects,
                tool_not_found_refs=interp.tool_not_found_refs,
                graph_facts=facts,
                risk_scores=scores,
                had_risk_scores=facts_ok,
            )
        return interp, facts, scores

    async def _fetch_graph_facts(
        self, adapter: ToolgraphConsultAdapter, refs: list[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, float], bool]:
        """Best-effort ``rank_features`` enrichment: ``(facts, scores, ok)``.

        One call, two products: the #493 ``risk_score`` the ranker turns into a
        penalty, and the #469 per-candidate facts it was derived from. Both are
        ranking-telemetry signals only — never exposure, never a startup gate —
        so unlike the ``eligible_tools`` verdict (whose failures ride the
        ``on_*`` knobs) any fault here degrades silently to "no facts, no
        penalties", logged once at WARNING.

        Returns ``(facts, scores, ok)`` where ``ok`` is ``False`` only on a consult
        error. The flag lets the #494 disk cache distinguish a *successful empty*
        enrichment (cacheable as "risk facts captured") from a *transient
        failure* (must not be cached as success, else a later same-generation
        start would skip enrichment and serve no penalties forever).
        """
        try:
            verdict = await adapter.rank_features(refs)
        except ToolgraphConsultError as exc:
            logger.warning(
                "Tool-graph risk enrichment (rank_features) failed (%s) — ranking "
                "proceeds without graph risk penalties or candidate facts this "
                "session.",
                exception_summary(exc),
            )
            return {}, {}, False
        # A non-error response whose ``features`` is not a list is a *malformed*
        # enrichment: ``parse_graph_facts`` leniently yields no facts, but it
        # must NOT be cached as a successful "no risk facts" capture (#494) — else
        # a later same-generation start would skip ``rank_features`` and serve no
        # penalties forever. Report ``ok=False`` so the cache re-tries (the active
        # session degrades to no penalties either way).
        if not isinstance(verdict.get("features"), list):
            logger.warning(
                "Tool-graph risk enrichment (rank_features) returned a malformed "
                "payload (no 'features' list) — ranking proceeds without graph risk "
                "penalties or candidate facts this session."
            )
            return {}, {}, False
        return (*parse_graph_features(verdict), True)

    def _tg_whole_call(self, knob: str, code: str, detail: str) -> None:
        """Apply a whole-call tool-graph failure per its ``on_*`` knob.

        ``fail_start`` raises (aborts startup); ``closed`` withholds every tool
        under ``code`` (profile-independent); ``open`` degrades to STM-native
        rules and records the skip loudly so the lost enforcement is never
        silent (a one-time ``open`` must not quietly become a permanent blind
        spot — see ``stm_proxy_health``).
        """
        if knob == "fail_start":
            raise ToolgraphStartupError(
                f"tool-graph consult failed ({code}: {detail}); the matching on_* knob "
                f"is 'fail_start'. Fix the provider, or set the knob to 'open' (degrade "
                f"to STM-native rules) or 'closed' (withhold all tools)."
            )
        if knob == "closed":
            self._toolgraph_withhold_all = code
            logger.warning(
                "Tool-graph consult failed (%s: %s) — knob is 'closed': withholding "
                "ALL tools this session.",
                code,
                detail,
            )
            return
        # "open" — degrade.
        self._toolgraph_degraded = True
        self._toolgraph_degraded_reason = code
        logger.warning(
            "Tool-graph consult failed (%s: %s) — knob is 'open': DEGRADED. The "
            "external eligibility rule family is SKIPPED this session; tools are "
            "advertised per STM-native rules only. Tool-graph enforcement is NOT active.",
            code,
            detail,
        )

    def _warn_server_name_mismatch(
        self,
        tool_not_found_refs: frozenset[str],
        ref_to_keys: dict[str, list[tuple[str, str]]],
        cfg: ToolgraphConfig,
    ) -> None:
        """Heuristic: warn when an entire upstream's tools are unknown to the graph.

        STM cannot precisely verify its connection key against the graph's
        crawled server name (they are independent strings and no ``list_servers``
        MCP tool exists to reconcile them), so it infers a likely
        ``server_name_map`` gap: if EVERY candidate from one
        upstream came back ``TOOL_NOT_FOUND`` and that upstream has no map
        entry, the names probably don't line up. Conservative by design (fires
        only at a 100% miss for an unmapped server) so a partially-crawled
        server never trips a false positive. Reads the consult's pinned
        config, so the advice names the mapping the refs were actually built
        from rather than one a mid-startup edit installed afterwards.
        """
        name_map = cfg.server_name_map
        sent: Counter[str] = Counter()
        missed: Counter[str] = Counter()
        for ref, keys in ref_to_keys.items():
            for server, _tool in keys:
                sent[server] += 1
                if ref in tool_not_found_refs:
                    missed[server] += 1
        for server, n in sent.items():
            if n > 0 and missed[server] == n and server not in name_map:
                logger.warning(
                    "All %d tool(s) from upstream '%s' are unknown to the tool-graph. "
                    "If '%s' is crawled under a different name, add a "
                    "toolgraph.server_name_map['%s'] entry; otherwise these tools are "
                    "simply not in the graph.",
                    n,
                    server,
                    server,
                    server,
                )

    def _open_transport(self, cfg: UpstreamServerConfig):  # noqa: ANN201
        # The connect budget is the transport-socket leg of the timeout
        # contract; the read leg is deliberately left at the SDK's long
        # default — long-lived streams must not inherit the connect budget or
        # legitimately slow tool calls (bounded separately by
        # ``call_timeout_seconds``) would be killed mid-read.
        match cfg.transport:
            case TransportType.SSE:
                return sse_client(cfg.url, headers=cfg.headers, timeout=cfg.connect_timeout_seconds)
            case TransportType.STREAMABLE_HTTP:
                return streamable_http_transport(
                    cfg.url,
                    headers=cfg.headers,
                    timeout=httpx2.Timeout(
                        cfg.connect_timeout_seconds, read=SSE_READ_TIMEOUT_SECONDS
                    ),
                )
            case _:
                return stdio_client(
                    StdioServerParameters(
                        command=cfg.command,
                        args=cfg.args,
                        env=cfg.env,
                        cwd=cfg.cwd,
                    )
                )

    def safe_upstream_error(self, server: str, exc: BaseException) -> str:
        """Credential-safe error text for the client-facing MCP boundary.

        The same rendering as every other surface (``_safe_error_text``),
        including for an upstream JSON-RPC error: its message can quote STM's
        request back — a URL query, an argument, part of a header — and no scrub
        list catches every form of that echo (#1082). *server* is kept for the
        call site's signature.
        """
        del server
        return _safe_error_text(exc)

    async def _run_connection_owner(
        self,
        name: str,
        cfg: UpstreamServerConfig,
        owner: _UpstreamConnectionOwner,
    ) -> None:
        """Enter, hold, and exit one MCP connection in this task.

        The single ``timeout_at`` scope preserves the end-to-end connection
        deadline without ``asyncio.wait_for`` moving a context ``__aenter__``
        into a child task on Python 3.12.  Once discovery succeeds, request
        tasks may call the published ``ClientSession``; only async-context
        lifecycle operations stay affine to this owner task.
        """
        stack = AsyncExitStack()
        try:
            deadline = asyncio.get_running_loop().time() + cfg.connect_timeout_seconds
            async with asyncio.timeout_at(deadline):
                streams = await stack.enter_async_context(self._open_transport(cfg))
                # One correlator per connection, shared by the two wrappers: the
                # write side records the id of each request sent inside an open
                # ``measured_response`` slot, the read side fills that slot with
                # what it measured for the reply (#957). ``BoundedReadStream``
                # keeps the RAW write stream for its oversize rejections — those
                # are replies, never requests, so they register nothing.
                correlator = ResponseCorrelator()
                session = await stack.enter_async_context(
                    ClientSession(
                        BoundedReadStream(
                            streams[0],
                            self._live_max_upstream_bytes,
                            write_stream=streams[1],
                            correlator=correlator,
                        ),
                        CorrelatingWriteStream(streams[1], correlator),
                        message_handler=self._make_message_handler(name, owner),
                    )
                )
                await session.initialize()
                listing = await list_all_tools(session, server=name, deadline=deadline)

            owner.ready.set_result((session, listing.tools))
            await owner.close_requested.wait()
        except asyncio.CancelledError:
            if not owner.ready.done():
                owner.ready.cancel()
            raise
        except BaseException as exc:
            # Setup errors travel through ``ready`` to the caller while this
            # task continues into its own in-task rollback below.
            if not owner.ready.done():
                owner.ready.set_exception(exc)
        finally:
            try:
                await stack.aclose()
            except BaseException as cleanup_exc:
                # Store, rather than log, so the caller can redact against the
                # exact config whose transport is being closed.
                owner.cleanup_error = cleanup_exc

    async def _establish_connection(
        self, name: str, cfg: UpstreamServerConfig
    ) -> tuple[ClientSession, _UpstreamConnectionOwner, list[Any]]:
        """Prepare a fully discovered owner-managed upstream connection.

        The owner task remains alive after this method returns so it can later
        exit the MCP transport and session contexts in the same task that
        entered them.  Cancellation or setup failure drains the owner before
        propagating, leaving the caller's existing connection untouched.
        """
        loop = asyncio.get_running_loop()
        owner = _UpstreamConnectionOwner(
            ready=loop.create_future(),
            close_requested=asyncio.Event(),
        )
        owner.task = asyncio.create_task(
            self._run_connection_owner(name, cfg, owner),
            name=f"proxy-upstream-{name}-owner",
        )
        try:
            # A ``CancelledError`` from this join is this caller's own (#1570);
            # ``ready`` itself ending cancelled is read below.
            await _join_unwind(owner.ready)
            if not owner.ready.cancelled():
                session, tools = owner.ready.result()
                return session, owner, tools
        except asyncio.CancelledError:
            if owner.ready.cancelled():
                # The owner gave up before this caller resumed and is already
                # unwinding on its own (see below): let that unwind finish
                # rather than cancel it, then raise the caller's cancellation.
                await _join_owner(owner.task)
                raise
            # The replacement was not published, so cancellation must tear it
            # down.  The task itself performs the context unwind in-task.
            owner.task.cancel()
            try:
                await owner.task
            except asyncio.CancelledError:
                pass
            if owner.cleanup_error is not None:
                logger.debug(
                    "Error during connection cleanup for '%s': %s",
                    name,
                    _safe_error_text(owner.cleanup_error),
                )
            raise
        except BaseException:
            # ``ready`` is resolved before the owner's finally block finishes;
            # join it so partial transport/session contexts are fully rolled
            # back before the setup failure escapes.
            await owner.task
            if owner.cleanup_error is not None:
                logger.debug(
                    "Error during connection cleanup for '%s': %s",
                    name,
                    _safe_error_text(owner.cleanup_error),
                )
            raise
        # The owner cancelled ``ready`` because its own task was cancelled, and
        # before ``ready`` resolves only the SDK task groups it entered do
        # that: the streamable HTTP transport's group cancels the owner when a
        # request fails, and the failure itself surfaces from the owner's
        # unwind. Once the unwind finishes, raise that failure as the setup
        # failure it is, so ``start()`` records this server and keeps going
        # (#1132) — except a ``KeyboardInterrupt`` / ``SystemExit``, bare or in
        # a group, which is raised as is, as ``_UpstreamConnectionOwner.close()``
        # does (#1617). A caller cancelled during this join gets its
        # cancellation; the owner always ends cancelled here, which is not one.
        await _join_owner(owner.task)
        failure = owner.cleanup_error
        owner.cleanup_error = None
        if failure is not None and (
            isinstance(failure, Exception) or _carries_process_exit(failure)
        ):
            raise failure
        raise ConnectionError(
            f"upstream '{name}' transport cancelled the connection setup"
        ) from failure

    @staticmethod
    async def _close_connection_resources(
        resources: UpstreamConnection | _RetiredConnectionResources,
    ) -> None:
        """Close owner-managed or legacy/injected connection resources.

        Both paths track the unwind through a task rather than through the
        caller's return, so a cancelled caller cannot report a close that
        never finished. ``_UpstreamConnectionOwner.close`` already joins its
        owner task without cancelling it; the legacy/injected stack gets the
        same treatment here, because ``AsyncExitStack.aclose()`` pops a callback before
        awaiting it and a retry would otherwise unwind an emptied stack (#963).
        Both paths report a failed unwind through ``_unwind_failure_wrapper``,
        an unwind's own cancellation as ``ConnectionError``. Two differences:
        an owner task that ended cancelled closes cleanly when its unwind
        recorded no failure (the cancellation is the owner's, not an unwind
        failure), and a ``GeneratorExit`` the stack unwind raises is passed
        through unclassified, where the owner's is wrapped.
        """
        if resources.owner is not None:
            await resources.owner.close()
            return
        if resources.stack is None:
            return
        task = resources.stack_close
        if task is None:
            # Deliberately NOT registered in ``_background_tasks``: ``stop()``
            # cancels those, and this task exists to survive exactly that
            # cancellation and finish the unwind.
            task = asyncio.create_task(resources.stack.aclose())
            resources.stack_close = task
        # A caller being cancelled or closed while it waits gets its own
        # ``CancelledError`` or ``GeneratorExit`` from this join (#1570); only
        # once the unwind is done is its outcome read, below.
        await _join_unwind(task)
        # A failure stays failed: a done task re-raises its exception on every
        # read, so every retry sees the same outcome instead of a fresh empty
        # unwind.
        try:
            task.result()
        except asyncio.CancelledError as cancelled:
            # An unwind that itself ended cancelled (a signalled shutdown can
            # cancel the task running it) is a failed close (#1618), as the
            # owner's unwind is when its cleanup error is that cancellation.
            raise ConnectionError("upstream connection unwind was cancelled") from cancelled
        except GeneratorExit:
            # Passed through unclassified, as before #1570.
            raise
        except BaseException as failure:
            wrapper = _unwind_failure_wrapper(failure)
            if wrapper is None:
                raise
            raise wrapper from failure

    @staticmethod
    def _ingest_tool_listing(name: str, tools: Iterable[Any]) -> tuple[list[Any], int]:
        """Keep only the listed tools whose names match the MCP tool-name grammar.

        Every catalogue STM publishes into ``conn.tools`` — connect, reconnect
        and ``tools/list_changed`` — passes through here, so a tool name read
        out of the catalogue (into log lines, MCP responses, LTM frontmatter,
        telemetry, the SDK's own registration warning) is a conforming one
        (#1090). That does not reach text an upstream puts in a tool *result*,
        or names an older STM already persisted. A refused tool is counted,
        never named: its name is exactly the untrusted text the check keeps
        out of the output.
        """
        kept, refused = tool_name_budget.conforming_tools(tools)
        if refused:
            logger.warning(
                "Upstream '%s' listed %d tool(s) whose names are outside the MCP "
                "tool-name grammar ([A-Za-z0-9._-], 1-128 chars); they are not proxied",
                name,
                refused,
            )
        return kept, refused

    async def _connect_server(self, name: str, cfg: UpstreamServerConfig) -> None:
        if self._stack is None:
            raise RuntimeError("ProxyManager.start() not called")

        if cfg.transport != TransportType.STDIO and not cfg.url:
            logger.warning("Skipping server '%s': transport=%s requires url", name, cfg.transport)
            # Record the misconfiguration (#580) instead of returning silently:
            # this early return raises nothing, so ``start()``'s except never
            # fires and the configured-but-unconnected server would otherwise
            # stay invisible in ``stm_proxy_health`` — the exact false-green
            # this surfacing is meant to close. Static message (no url), so
            # nothing to redact.
            self._failed_servers[name] = (
                f"configuration error: transport={cfg.transport.value} requires a url"
            )
            return

        session, owner, tools = await self._establish_connection(name, cfg)
        tools, nonconforming = self._ingest_tool_listing(name, tools)

        # #261 operator guidance, logged at discovery where the config
        # context is at hand. The tool itself stays in ``conn.tools``: the
        # actual exclusion happens at exposure time in ``get_proxy_tools()``
        # (eligibility filter, reason ``name_overflow``), so the verdict is
        # one choke point and reaches telemetry. Clients (Claude Code,
        # Antigravity, Anthropic SDK) silently drop tools whose composed
        # name overflows the 64-char regex — better one withheld tool than
        # a mystery-missing one.
        for t in tools:
            if tool_name_budget.overflows(cfg.prefix, t.name):
                logger.warning(
                    "Tool '%s' from upstream '%s' will not be advertised: "
                    "composed client name 'mcp__%s__%s__%s' is %d chars, "
                    "exceeds the %d-char MCP limit. Shorten the '%s' prefix "
                    "in stm_proxy.json, or register STM under 'mms' (3 chars) "
                    "in your MCP client config to save 9 chars of overhead.",
                    t.name,
                    name,
                    tool_name_budget.client_server_name(),
                    cfg.prefix,
                    t.name,
                    tool_name_budget.composed_length(cfg.prefix, t.name),
                    tool_name_budget.TOOL_NAME_LIMIT,
                    cfg.prefix,
                )

        breaker = (
            CircuitBreaker(
                max_failures=cfg.circuit_max_failures,
                reset_timeout=cfg.circuit_reset_seconds,
                name=f"upstream-{name}",
            )
            if cfg.circuit_max_failures > 0
            else None
        )
        self._connections[name] = UpstreamConnection(
            name=name,
            config=cfg,
            session=session,
            tools=tools,
            owner=owner,
            breaker=breaker,
            nonconforming_tools=nonconforming,
        )
        self._tool_catalog_revision += 1
        self._note_tool_listing(cfg.prefix, tools)
        self._mark_published(name, owner)
        # A successful connect clears any prior startup-failure record (#580).
        self._failed_servers.pop(name, None)
        logger.info("Connected to '%s' (%s tools discovered)", name, len(tools))

    @staticmethod
    def _acquire_connection_session(conn: UpstreamConnection) -> tuple[ClientSession, int]:
        """Lease the currently published session generation for one RPC."""
        generation = conn.reconnect_generation
        conn.active_calls[generation] = conn.active_calls.get(generation, 0) + 1
        return conn.session, generation

    def _release_connection_session(self, conn: UpstreamConnection, generation: int) -> None:
        """Release an RPC lease and asynchronously drain retired resources."""
        remaining = conn.active_calls.get(generation, 0) - 1
        if remaining > 0:
            conn.active_calls[generation] = remaining
            return
        conn.active_calls.pop(generation, None)
        if (
            generation not in conn.retired_resources
            or generation in conn.retiring_tasks
            or self._background_closed
        ):
            return
        task = asyncio.create_task(self._close_retired_generation(conn, generation))
        # Registering after the spawn is what keeps the entry and its task in
        # step under the default factory (the coroutine cannot run before this
        # line). An eager task factory can run it to completion first, though,
        # and its ``finally`` would then pop nothing — so a task that already
        # finished is never registered, rather than left behind as an entry no
        # ``finally`` will ever clear.
        if not task.done():
            conn.retiring_tasks[generation] = task
        self._background_tasks.add(task)
        task.add_done_callback(
            functools.partial(
                self._on_background_task_done,
                "connection_retire",
                conn.name,
                "*",
            )
        )

    async def _close_retired_generation(self, conn: UpstreamConnection, generation: int) -> None:
        resources = conn.retired_resources.get(generation)
        if resources is None:
            conn.retiring_tasks.pop(generation, None)
            return
        try:
            await self._close_connection_resources(resources)
        except Exception as exc:
            logger.debug(
                "Failed to close retired generation %d for '%s': %s",
                generation,
                conn.name,
                _safe_error_text(exc),
            )
        else:
            conn.retired_resources.pop(generation, None)
        finally:
            conn.retiring_tasks.pop(generation, None)

    async def _reconnect_for_next_call(
        self,
        server: str,
        cfg: UpstreamServerConfig,
        reason: str,
        failed_generation: int,
    ) -> bool:
        """Reconnect one failed generation, coalesced outside the caller deadline."""
        conn = self._connections.get(server)
        if conn is None or conn.reconnect_generation != failed_generation:
            return True
        try:
            await self._reconnect_server(server, cfg)
        except Exception as exc:
            logger.debug(
                "Background reconnect after %s failed for '%s': %s",
                reason,
                server,
                _safe_error_text(exc),
            )
            return False
        return conn.reconnect_generation != failed_generation

    @staticmethod
    def _mark_generation_unavailable(conn: UpstreamConnection, generation: int) -> None:
        """Block new dispatches only if the failed generation is still current."""
        if conn.reconnect_generation == generation:
            conn.unavailable_generation = generation

    @staticmethod
    def _on_recovery_task_done(
        conn: UpstreamConnection,
        generation: int,
        task: asyncio.Task[bool],
    ) -> None:
        if conn.recovery_task is not task:
            return
        conn.recovery_task = None
        conn.recovery_generation = None
        if task.cancelled():
            return
        # Expected reconnect failures are contained and return False. Keep the
        # unavailable marker on an unexpected escape too, and raise nothing of
        # any class: what escapes a done-callback goes to the loop's exception
        # handler, which logs it with its traceback — a group that holds a
        # process exit beside a transport error would print that error's text
        # (#1644). ``_on_background_task_done``, registered on every task
        # ``_spawn_required_background`` starts, already reports the failure; a
        # bare process exit already left the loop from the task's own step.
        # Awaiting callers still receive the exception from the task.
        if task.exception() is not None:
            return
        recovered = task.result()
        if (
            recovered
            and conn.unavailable_generation == generation
            and conn.reconnect_generation != generation
        ):
            conn.unavailable_generation = None

    def _schedule_reconnect_for_next_call(
        self,
        server: str,
        cfg: UpstreamServerConfig,
        reason: str,
        *,
        failed_generation: int | None = None,
    ) -> asyncio.Task[bool] | None:
        # Recovery is required connection maintenance, not shed-able response
        # enrichment. It shares stop() tracking with background work but
        # bypasses the enrichment cap. Coalescing here is equally important:
        # failed reconnects do not advance the generation, so reconnect_lock
        # alone would serialize an unbounded queue of duplicate respawns.
        conn = self._connections.get(server)
        if conn is None:
            return None
        generation = conn.reconnect_generation if failed_generation is None else failed_generation
        if conn.reconnect_generation != generation:
            if conn.unavailable_generation == generation:
                conn.unavailable_generation = None
            return None
        existing = conn.recovery_task
        if existing is not None and not existing.done():
            return existing
        task = self._spawn_required_background(
            self._reconnect_for_next_call(server, cfg, reason, generation),
            stage="upstream_reconnect",
            server=server,
            tool="*",
        )
        if task is None:
            return None
        conn.recovery_generation = generation
        conn.recovery_task = task
        task.add_done_callback(functools.partial(self._on_recovery_task_done, conn, generation))
        return task

    async def _reconnect_server(self, name: str, cfg: UpstreamServerConfig | None = None) -> None:
        conn = self._connections[name]

        # A reconnect applies the config the CALLER resolved and will damp /
        # redact against — passed in so the fingerprint recorded on failure and
        # the url used to scrub the error both match the config actually
        # attempted (a re-read of ``self._config`` here could diverge from the
        # caller's snapshot mid-race, damping the wrong fingerprint and
        # redacting with the wrong token). ``None`` (direct callers / tests)
        # falls back to the current snapshot, and to the connect-time config if
        # the server key vanished from the file — adding/removing servers stays
        # restart-only.
        if cfg is None:
            cfg = self._config.upstream_servers.get(name) or conn.config

        # Serialize concurrent reconnects for this server (#586). Capture the
        # generation BEFORE acquiring: if it advanced while we waited, another
        # caller already reconnected this connection, so we skip — no redundant
        # transport spawn, and no stack to orphan. The lock lives on ``conn``,
        # which is mutated in place (never replaced), so its identity is stable.
        generation_at_entry = conn.reconnect_generation
        async with conn.reconnect_lock:
            if conn.reconnect_generation != generation_at_entry:
                # "Another reconnect completed" is not yet "the connection now
                # matches the config I was asked to install" (#959). A recovery
                # reconnect reinstalls the OLD fingerprint, so a racing
                # hot-reload edit that loses the lock would be swallowed: the
                # config-change wrapper reads a clean return as success and
                # damps nothing, leaving the edit unapplied until some later
                # detection pass. Proceed when the winner installed a different
                # identity than the one requested.
                #
                # Gated on the current snapshot as well, for the reverse race:
                # a recovery reconnect pins its cfg BEFORE a reload, and
                # without this it would "restore" the pre-edit identity over
                # the newly installed one. A request the file no longer wants
                # skips instead, and the next call's detection applies the
                # newest config. The re-read decides only whether to skip —
                # the config attempted below stays the caller's ``cfg``, so
                # the damping and redaction divergence the comment above guards
                # against cannot happen.
                installed_fp = _connection_fingerprint(conn.config)
                requested_fp = _connection_fingerprint(cfg)
                desired = self._config.upstream_servers.get(name) or conn.config
                if requested_fp == installed_fp or requested_fp != _connection_fingerprint(desired):
                    logger.debug(
                        "Skipping reconnect for '%s' — another reconnect already completed", name
                    )
                    return
                logger.debug(
                    "Proceeding with reconnect for '%s' — the completed reconnect installed "
                    "a different connection identity than the one requested",
                    name,
                )

            # Prepare-first: build the replacement connection while the old one
            # stays untouched. If _establish_connection raises, ``conn`` still
            # holds the previous session/stack/config — for a config-change
            # reconnect the old (healthy) connection keeps serving, and for a
            # failure-triggered reconnect the caller's raise/skip semantics are
            # unchanged.
            #
            # ``_establish_connection`` prepares a replacement in its own
            # long-lived lifecycle owner.  That owner remains alive after the
            # swap and later unwinds its contexts itself; no completed request
            # task leaves an AnyIO cancel scope for another task to close.
            session, owner, tools = await self._establish_connection(name, cfg)
            tools, nonconforming = self._ingest_tool_listing(name, tools)

            old_owner = conn.owner
            old_stack = conn.stack
            # Carry any in-flight unwind of the outgoing stack with it, so a
            # close already started on the live connection is joined rather
            # than re-entered once the resources are retired (#963).
            old_stack_close = conn.stack_close
            old_generation = conn.reconnect_generation
            # The old stack wraps a transport opened with the OLD credentialed
            # url — capture it before the swap so the cleanup log redacts the
            # right token.
            old_cfg = conn.config
            conn.session = session
            conn.owner = owner
            conn.stack = None
            conn.stack_close = None
            conn.tools = tools
            conn.nonconforming_tools = nonconforming
            self._tool_catalog_revision += 1
            # The connect-time prefix, which the swap below carries forward.
            self._note_tool_listing(conn.config.prefix, tools)
            # ``prefix`` composes the client-visible tool name, which is the
            # handle registration ownership is keyed on (#891/#908) and which
            # the hot-reload contract promises is restart-only. Now that a
            # reconnect can re-advertise (#917), installing the caller's fresh
            # config wholesale would let a pending prefix edit rename every
            # tool of this upstream mid-session — silently, for a client that
            # never re-lists. Carry the connect-time prefix forward so the
            # advertisement's identity is still decided once. Only a prefix
            # edit is neutralized: every other field is installed as the caller
            # resolved it. With no prefix edit the caller's object is installed
            # as-is, so a config it holds stays identical to the connection's;
            # an edit copies, replacing that one field.
            conn.config = (
                cfg
                if cfg.prefix == conn.config.prefix
                else cfg.model_copy(update={"prefix": conn.config.prefix})
            )
            # Any successful reconnect proves the current config connects —
            # clear the config-change damper so detection resumes normally.
            conn.last_failed_connection_fp = None
            # Bump the generation only on a successful reconnect so a waiter
            # skips its own; a failed attempt leaves it unchanged so the next
            # caller retries rather than silently skipping.
            conn.reconnect_generation += 1
            self._mark_published(name, owner)

            if old_owner is not None or old_stack is not None:
                retired = _RetiredConnectionResources(
                    owner=old_owner,
                    stack=old_stack,
                    config=old_cfg,
                    stack_close=old_stack_close,
                )
                if conn.active_calls.get(old_generation, 0) > 0:
                    conn.retired_resources[old_generation] = retired
                else:
                    try:
                        await self._close_connection_resources(retired)
                    except Exception as cleanup_exc:
                        # Redact + no exc_info (#605): a close failure's traceback
                        # tail could leak the token at DEBUG.
                        logger.debug(
                            "Failed to close previous stack for '%s': %s",
                            name,
                            _safe_error_text(cleanup_exc),
                        )
            logger.info("Reconnected to '%s' (%s tools discovered)", name, len(conn.tools))
            # The reconnect replaced the catalogue this upstream advertises, so
            # the exposure verdict standing downstream was decided against tools
            # that may no longer exist — or may now break a rule (#917). Announce
            # after the old resources are closed: the listener re-derives from
            # ``conn.tools``, which is already the new snapshot, and nothing
            # below depends on it.
            await self._announce_catalogue_change(name)

    def _make_message_handler(
        self, name: str, owner: _UpstreamConnectionOwner | None = None
    ) -> Any:
        """Per-upstream MCP message handler wired into ``ClientSession``.

        The only message acted on is ``notifications/tools/list_changed``. The
        cache-eligibility gate (``_tool_cache_eligible``) reads tool annotations
        from the ``conn.tools`` snapshot, which is otherwise populated only at
        connect/reconnect — so an upstream that re-declares a tool from
        read-only to may-mutate at runtime would keep replaying the pre-flip
        cached response until the next error-driven reconnect (#557). The same
        snapshot is what exposure was decided from, so the refresh also
        announces the change for re-advertisement (#917). Every
        other message (server->client requests, other notifications, stream
        exceptions) falls through untouched, matching the SDK's default
        handler behavior.
        """

        async def _handler(message: Any) -> None:
            # mcp 2.0 turned ``ServerNotification`` from a RootModel into a
            # plain union, so a notification arrives as the member type itself
            # — there is no ``.root`` to unwrap any more, and reaching for one
            # would silently drop every notification. Requests arrive as
            # ``RequestResponder`` and stream errors as ``Exception``; both
            # fail the isinstance check and fall through.
            if isinstance(message, mcp_types.ToolListChangedNotification):
                if owner is not None and not owner.published:
                    owner.tools_changed = True
                else:
                    self._schedule_tools_refresh(name)

        return _handler

    def _mark_published(self, name: str, owner: _UpstreamConnectionOwner | None) -> None:
        """Let *owner*'s notifications refresh the server, starting with one it kept.

        Call it right after the connection's session and tools are installed. A
        refresh started earlier finds no connection, or on a reconnect lists the
        outgoing session, and the notification is spent either way (#1869).
        """
        if owner is None:
            return
        owner.published = True
        if owner.tools_changed:
            self._schedule_tools_refresh(name)

    def _schedule_tools_refresh(self, name: str) -> None:
        """Coalesce ``tools/list_changed`` notifications into at most one
        in-flight refresh per server.

        A notification only says "the list changed, re-fetch it", so a burst
        collapses to a single ``list_tools`` as long as that call starts after
        the last notification arrived. Single-threaded event loop: the
        dirty/running bookkeeping here and in ``_drain_tools_refresh`` runs
        without an intervening ``await``, so the handler and the drain task
        cannot interleave mid-decision.
        """
        self._tools_refresh_dirty.add(name)
        if name in self._tools_refresh_running:
            return
        if self._background_closed:
            # Cap exemption and SHUTDOWN exemption are separate decisions
            # (#868): a refresh spawned mid-drain lands in a set stop() has
            # already passed over, so nothing cancels it. This notification is
            # REFUSED, not deferred — ``stop()`` clears ``dirty`` on its way
            # out, so nothing replays it. What matters is that ``running`` is
            # not claimed: a claim without a task would block every later
            # notification for this server, whereas a refusal only costs this
            # one, and the next notification (or the reconnect's re-list)
            # heals the advertised set.
            logger.debug("tools/list_changed for '%s' refused: stop() is draining", name)
            return
        self._tools_refresh_running.add(name)
        # Deliberately NOT shed at the cap: a dropped refresh would leave the
        # advertised tool list permanently stale for this server (the dirty
        # flag is already set, and nothing re-triggers it), unlike an index or
        # extract stage whose loss costs only that one enrichment. Refreshes
        # coalesce per server, so their count is bounded by upstream count.
        task = asyncio.create_task(self._drain_tools_refresh(name))
        self._background_tasks.add(task)
        self._tools_refresh_tasks[name] = task
        task.add_done_callback(
            functools.partial(self._on_background_task_done, "tools_refresh", name, "*")
        )

    async def _drain_tools_refresh(self, name: str) -> None:
        """Refresh until no notification arrived during the previous pass.

        If a refresh raises (upstream torn down mid-call, transport error) the
        loop exits and the failure is logged by ``_on_background_task_done``;
        the next notification — or the error-driven reconnect, which re-lists
        on the new session — heals it. The exception is a notification that
        arrived during the failed pass: it may come from that new session, so
        it gets one more pass. Only one in a row, or an upstream that notifies
        and then fails on every ``tools/list`` would keep this loop running.
        """
        try:
            retrying = False
            while name in self._tools_refresh_dirty:
                self._tools_refresh_dirty.discard(name)
                try:
                    await self._refresh_server_tools(name)
                    retrying = False
                except Exception as exc:
                    if retrying or name not in self._tools_refresh_dirty:
                        raise
                    retrying = True
                    logger.warning(
                        "Refresh of '%s' failed; running it again for a newer notification: %s",
                        name,
                        _safe_error_text(exc),
                    )
        finally:
            # Identity guard (#868): a double-start can leave an older task
            # for this server alive while a newer one is registered. The older
            # one finishing must not release the NEWER task's claim — that
            # would let a third be scheduled beside them, and cap-exempt
            # refreshes would stack one per cycle.
            if self._tools_refresh_tasks.get(name) is asyncio.current_task():
                self._tools_refresh_tasks.pop(name, None)
                self._tools_refresh_running.discard(name)

    async def _refresh_server_tools(self, name: str) -> None:
        """Re-list an upstream's tools and invalidate cache rows the change
        made unsafe.

        After ``conn.tools`` is reassigned the eligibility gate already refuses
        lookups for a tool that now self-declares as a writer; the row deletion
        on top of that is deliberate — a pre-flip row would otherwise outlive
        the flip and could be served again if the annotations (or a ``cache``
        override) later move the verdict back to eligible (#557). Rows for
        tools that disappeared from the list are also dropped: they could only
        ever serve calls the upstream no longer answers, masking the removal.
        """
        conn = self._connections.get(name)
        if conn is None:
            return
        session = conn.session
        listing = await list_all_tools(session, server=name)
        if self._connections.get(name) is not conn or conn.session is not session:
            # A reconnect replaced the session mid-refresh. Its ``list_tools``
            # ran against the new session; applying this (possibly older)
            # snapshot over it would clobber fresher state.
            return
        cfg_snap = self._config
        old_names = {n for t in conn.tools if (n := getattr(t, "name", None)) is not None}
        new_tools, nonconforming = self._ingest_tool_listing(name, listing.tools)
        new_names = {t.name for t in new_tools}
        if not listing.complete:
            # Absence from a listing that stopped early is not a removal, and no
            # later notification is owed that would bring the tool back.
            new_tools += [t for t in conn.tools if getattr(t, "name", None) not in new_names]
            new_names |= old_names
            nonconforming = max(nonconforming, conn.nonconforming_tools)
        all_names = old_names | new_names
        was_eligible = {t: self._tool_cache_eligible(name, t, cfg_snap=cfg_snap) for t in all_names}
        conn.tools = new_tools
        conn.nonconforming_tools = nonconforming
        self._tool_catalog_revision += 1
        self._note_tool_listing(conn.config.prefix, new_tools)
        stale = [
            t
            for t in sorted(all_names)
            if (was_eligible[t] and not self._tool_cache_eligible(name, t, cfg_snap=cfg_snap))
            or t not in new_names
        ]
        invalidated = 0
        if self._cache is not None:
            for t in stale:
                try:
                    invalidated += self._cache.clear(server=name, tool=t)
                except Exception:
                    logger.warning(
                        "Cache invalidation failed for %s/%s after tools/list_changed",
                        name,
                        t,
                        exc_info=True,
                    )
        logger.info(
            "Refreshed tools for '%s' after tools/list_changed "
            "(%d tools advertised, %d cache rows invalidated across %d tools)",
            name,
            len(new_tools),
            invalidated,
            len(stale),
        )
        # Cache rows are only half of what the old catalogue decided; the other
        # half is the exposure verdict standing downstream (#917).
        await self._announce_catalogue_change(name)

    def _spawn_background(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        stage: str,
        server: str,
        tool: str,
    ) -> asyncio.Task | None:
        """Spawn a tracked fire-and-forget task, or shed it at the cap (#868).

        One choke point for every background stage, so the cap, the tracking
        set, and the done-callback cannot drift apart between call sites.
        Returns ``None`` when the task was shed. Callers record that refusal
        — an attempt, a ``shed`` outcome, and ``False`` / ``background_shed``
        on the metrics row — rather than leaving the row with no outcome.
        """
        if self._background_closed:
            coro.close()
            logger.debug(
                "Background %s for %s/%s skipped: manager is stopping", stage, server, tool
            )
            return None
        if len(self._background_tasks) >= MAX_BACKGROUND_TASKS:
            # Close the coroutine we are not going to await, or Python reports
            # it as "coroutine was never awaited" at collection time, pinning
            # the blame on a line that did the right thing.
            coro.close()
            self._background_shed_total += 1
            if not self._background_shed_warned:
                self._background_shed_warned = True
                logger.warning(
                    "Background %s for %s/%s shed: %d tasks already in flight (cap %d). "
                    "Responses are unaffected; this enrichment is skipped while the "
                    "backlog drains.",
                    stage,
                    server,
                    tool,
                    len(self._background_tasks),
                    MAX_BACKGROUND_TASKS,
                )
            return None
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(
            functools.partial(self._on_background_task_done, stage, server, tool)
        )
        return task

    def _spawn_required_background(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        stage: str,
        server: str,
        tool: str,
    ) -> asyncio.Task | None:
        """Spawn non-shed-able maintenance while retaining bounded shutdown.

        Connection recovery must remain schedulable when the enrichment pool
        is saturated. Required tasks are still refused once stop() closes the
        producer path and are tracked in the same set so shutdown cancels and
        drains them with every other manager-owned task.
        """
        if self._background_closed:
            coro.close()
            logger.debug(
                "Required background %s for %s/%s skipped: manager is stopping",
                stage,
                server,
                tool,
            )
            return None
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(
            functools.partial(self._on_background_task_done, stage, server, tool)
        )
        return task

    def _on_background_task_done(
        self,
        stage: str,
        server: str,
        tool: str,
        task: asyncio.Task,
    ) -> None:
        """Done-callback for background index/extract tasks.

        Drops the finished task from the tracking set and surfaces any
        exception that escaped the coroutine's own inner handling. The inner
        ``auto_index_response`` / ``extract_and_store`` handlers already capture
        expected failures into their outcome (and log them); this guard catches
        the residual escapes (mkdir / atomic-write / genuinely unexpected
        errors) that would otherwise show up only as a non-deterministic,
        unstructured "Task exception was never retrieved" warning at
        garbage-collection time. Cancellation during ``stop()`` is expected and
        is not logged.

        The failure is logged as ``_safe_error_text`` gives it, with no
        traceback: a traceback can include ``Type: <message>`` for the exception
        and for the members of an exception group, and that message can quote a
        credentialed upstream URL (#1082, #1644).
        """
        self._background_tasks.discard(task)
        if stage == "tools_refresh" and self._tools_refresh_tasks.get(server) is task:
            # A task cancelled before its first step never enters the
            # coroutine's ``finally``, so prune here too — identity-guarded for
            # the same reason (#868).
            self._tools_refresh_tasks.pop(server, None)
            self._tools_refresh_running.discard(server)
        if (
            self._background_shed_warned
            and len(self._background_tasks) <= MAX_BACKGROUND_TASKS // 2
        ):
            # Pressure is off (at or below half the cap) — re-arm so the next
            # overload is reported.
            self._background_shed_warned = False
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Background %s task failed for %s/%s: %s",
                stage,
                server,
                tool,
                _safe_error_text(exc),
            )

    async def stop(self) -> None:
        self._stopped = True
        # Before the first await: a teardown cut short there must not leave
        # the timer writing into a store that is about to close. Only
        # cancelled, never awaited: it is asleep between ticks and ends on
        # the next loop iteration, and waiting for it would put a new await
        # (a cancellation point) ahead of the shutdown steps below.
        self._cancel_cache_flush()
        self._registered_description_infos.clear()
        self._registered_recovery_snapshots.clear()
        # Close the spawn path first: a stage that schedules its replacement
        # while unwinding would otherwise outrun the drain loop forever (#868).
        self._background_closed = True
        # Cancel and drain background tasks (extraction, etc.). Loop until
        # the set is empty — a concurrent call_tool may schedule a new
        # extraction task during our gather await (``call_tool`` adds to
        # ``_background_tasks`` after ``asyncio.create_task(...)``), and
        # ``asyncio.gather(*snapshot)`` only awaits the snapshot, leaving
        # a late task pending. A second iteration catches and cancels it.
        # Bound the loop so a pathological task that keeps scheduling
        # replacements can't spin forever.
        deadline = asyncio.get_running_loop().time() + BACKGROUND_DRAIN_BUDGET_SECONDS
        cancelled: set[asyncio.Task] = set()
        while True:
            pending = [task for task in self._background_tasks if not task.done()]
            if not pending:
                break
            remaining_budget = deadline - asyncio.get_running_loop().time()
            if remaining_budget <= 0:
                break
            # Re-cancel every pending task each round, including ones cancelled
            # in an earlier round that have not unwound: excluding them is how
            # they used to end up abandoned. A concurrent producer's late
            # arrival is picked up by the same snapshot.
            for task in pending:
                task.cancel()
            cancelled.update(pending)
            await asyncio.wait(
                pending, timeout=min(remaining_budget, BACKGROUND_DRAIN_POLL_SECONDS)
            )
        for task in list(self._background_tasks):
            if task.done():
                self._background_tasks.discard(task)
        if self._background_tasks:
            logger.warning(
                "ProxyManager.stop(): %d background task(s) did not finish unwinding "
                "within %.1fs; cancellation was requested for all %d drained task(s) "
                "and the stragglers stay tracked",
                len(self._background_tasks),
                BACKGROUND_DRAIN_BUDGET_SECONDS,
                len(cancelled),
            )
        # Reset the #557 refresh bookkeeping. A drain task cancelled before its
        # first step never enters its ``finally`` (the coroutine body never
        # runs), so ``running`` can retain the server name — and a stop→start
        # reuse of this manager would then drop every later ``list_changed``
        # notification for that server ("running" but no task). ``dirty`` is
        # cleared for symmetry; a stale entry there is merely unconsumed.
        #
        # Servers whose refresh task is STILL ALIVE keep their ``running``
        # claim (#868): clearing it would let the next notification schedule a
        # second cap-exempt refresh for the same server beside the straggler,
        # and repeated stop/start cycles would then stack one per cycle —
        # unbounded despite the fixed upstream count.
        self._tools_refresh_dirty.clear()
        live_refreshes = {
            name for name, task in self._tools_refresh_tasks.items() if not task.done()
        }
        self._tools_refresh_tasks = {
            name: task for name, task in self._tools_refresh_tasks.items() if not task.done()
        }
        self._tools_refresh_running.intersection_update(live_refreshes)
        # Close httpx clients
        if self._llm_compressor is not None:
            await self._llm_compressor.close()
            self._llm_compressor = None
        # DETACH under the lock, DRAIN outside it. The lock exists to keep the
        # slot and its cfg stamp consistent, and every operation that needs it —
        # here and in every rebuild — is synchronous, so no caller ever waits on
        # this lock across an await. Holding it across the drain instead is what
        # made an ordinary request time out on an orderly shutdown, and what the
        # epoch-and-translation machinery that grew around that was for.
        #
        # Transferring the instance into the retirement set before releasing is
        # what makes detaching enough: teardown owns it from that moment, and
        # ``_background_closed`` is already set, so a rebuild taking the lock
        # from here on refuses rather than publishing into a slot teardown has
        # claimed.
        async with self._extractor_lock:
            if self._extractor is not None:
                # Null it like _llm_compressor above: _get_extractor() rebuilds
                # on None, so a stop->start cycle gets a fresh httpx client
                # instead of a closed instance (whose extract() would take the
                # heuristic path forever). The cfg stamp goes with it — left
                # behind it would be a claim about an instance that is gone.
                self._retiring_extractors.add(self._extractor)
                self._extractor = None
                self._extractor_cfg = None
        # The detached instance, plus any whose own close never completed — a
        # rebuilding task cancelled mid-drain, or a close that raised. Entries
        # are dropped INDIVIDUALLY on success: one that fails again keeps its
        # owner, since clearing wholesale would drop the manager's last
        # reference to a transport that is still open.
        # An instance another pass has claimed is skipped, but stays in the set
        # and leaves a retry request behind, so teardown neither waits on that
        # close nor loses the instance the way it used to when a claim removed
        # it from the set entirely (#904). Not waiting is deliberate: that is
        # the coupling detaching-then-draining exists to avoid, and it would put
        # someone else's unbounded close on the shutdown path.
        await self._close_retiring_extractors()
        # Close the #494 consult disk cache (re-opened lazily on the next start).
        # Always null the handle so a failed close cannot leave a stale closed
        # connection that the next start() would reuse.
        if self._toolgraph_cache is not None:
            try:
                self._toolgraph_cache.close()
            except Exception:
                logger.debug("Failed to close tool-graph consult cache", exc_info=True)
            self._toolgraph_cache = None
        for conn in self._connections.values():
            for generation, resources in list(conn.retired_resources.items()):
                # Yield the close only to a retire task that is STILL RUNNING
                # (#952). The entry's presence is not enough: a retire task
                # cancelled before its first step never runs its coroutine
                # body, so its ``finally`` never pops the entry, and skipping
                # on presence alone left that transport open for good —
                # ``_connections`` is cleared just below, taking the last
                # reference to the stdio child and its fds with it. A task that
                # finished has either popped its own entry or, having closed
                # nothing, left the resources here for this loop. A retire task
                # cancelled *mid-unwind* also lands here, and the close below
                # joins the unwind it already started rather than re-entering
                # an emptied stack (#963).
                retiring = conn.retiring_tasks.get(generation)
                if retiring is not None and not retiring.done():
                    continue
                try:
                    await self._close_connection_resources(resources)
                except Exception as cleanup_exc:
                    logger.debug(
                        "Failed to close retired generation %d for '%s' during stop: %s",
                        generation,
                        conn.name,
                        _safe_error_text(cleanup_exc),
                    )
                else:
                    conn.retired_resources.pop(generation, None)
            if conn.owner is not None or conn.stack is not None:
                try:
                    await self._close_connection_resources(conn)
                except Exception as cleanup_exc:
                    # Redact + no exc_info (#605): these resources wrap a
                    # transport opened with the credentialed
                    # ``conn.config.url``, so a close failure's traceback tail
                    # could leak the token at DEBUG.
                    logger.debug(
                        "Failed to close connection stack for '%s': %s",
                        conn.name,
                        _safe_error_text(cleanup_exc),
                    )
        if self._stack:
            await self._stack.aclose()
            self._stack = None
        self._connections.clear()
        self._tool_catalog_revision = 0
        self._toolgraph_bound_catalog_revision = None
        self._toolgraph_bound_inputs = None
        # Close the lazily-built selective/progressive stores (#583): a restart
        # recovery or a SELECTIVE/HYBRID/progressive call may have opened a
        # SQLite-backed store that ``_connections`` cleanup never touches, so
        # without this the connection leaks across stop()/reuse.
        # Under the publish mutex (#898): a worker mid-publish completes its
        # write before the routes clear, and one that arrives after falls back
        # to its own view — whose store is still open, since the compress path
        # pins that view's owner and ``close()`` defers to the last ``end_use``.
        with self._selective_publish_mu:
            self._selective_routes.clear()
            self._selective_routes_cfg = None
            owners = list(self._selective_owners.values())
            self._selective_owners.clear()
            for owner in owners:
                try:
                    owner.close()
                except Exception:
                    logger.debug("Failed to close selective store on stop", exc_info=True)
        progressive_stores = list(self._progressive_stores.values())
        self._progressive_stores.clear()
        for adapter in progressive_stores:
            try:
                adapter.close()
            except Exception:
                logger.debug("Failed to close progressive store on stop", exc_info=True)
        # Clear startup-failure records too (#580) so a stopped manager reports
        # no upstreams — mirrors the double-start reset in ``start()``.
        self._failed_servers.clear()
        # Reopen the spawn path (#868). The closure exists to keep the drain
        # loop from racing a producer this manager creates itself; it stays
        # set through the rest of teardown too, since spawning against
        # half-closed resources is no better. It is cleared HERE, at the end,
        # so a later notification can schedule again — which is what
        # ``stop()``'s refresh-bookkeeping reset above is for. Anything
        # scheduled after this point is drained by the next stop().
        self._background_closed = False

    @property
    def _config(self) -> ProxyConfig:
        return self._config_loader.get()

    @property
    def config_file_reloaded(self) -> bool:
        """Whether the config file has been loaded since this manager was seeded.

        The manager seeds its loader with the startup config, so this says
        whether a hot reload has adopted a valid file since startup (#1691).
        Reads no file: it reports what the last config read left behind.
        """
        return self._config_loader.loaded_since_seed

    def _live_max_upstream_bytes(self) -> int:
        """Current successfully loaded inbound limit for live stream wrappers.

        Every public call pins ``self._config`` before reaching the upstream,
        which advances ``current`` when a valid file reload lands. Reading the
        already-loaded generation here avoids synchronous stat/parse work in
        the dispatcher while allowing an existing stdio/SSE/HTTP connection to
        honor both upward and downward changes immediately.
        """
        current = self._config_loader.current
        return (current if current is not None else self._config).max_upstream_bytes

    @property
    def _relevance_scorer(self) -> "RelevanceScorer":
        """Return the cached scorer, recreating if config changed via hot-reload."""
        return self._relevance_scorer_for(self._config)

    def _pin_is_live_generation(self, cfg: ProxyConfig) -> bool:
        """Whether *cfg* is still the newest config this loader has produced.

        The question every shared, longer-lived component has to ask before it
        REPLACES itself from a request's pinned config: a request that pinned
        generation 1 and resumed after generation 2 already rebuilt the shared
        instance would otherwise publish generation 1 back over it. Answered
        without a ``stat()`` — the callers are the ones avoiding those (#871) —
        and ``True`` when the loader has no generation to compare against, so
        an unseeded loader keeps the pre-existing build-on-demand behavior
        rather than freezing the component forever.
        """
        latest = self._config_loader.current
        return latest is None or cfg is latest

    def _publication_pair(
        self,
        server: str,
        tool: str,
        sel_cfg: SelectiveConfig | None,
        cfg_snap: ProxyConfig,
    ) -> tuple[ProxyConfig, SelectiveConfig | None]:
        """The generation a fill publishes under, and its selective config.

        Both come from ONE object on purpose. A superseded pin must not publish
        its own generation into a shared slot: refusing to overwrite a
        populated slot is only half the guard, because on an EMPTY slot the
        stale value would be published and the next live request — finding a
        config it disagrees with — replaces and closes that store, taking the
        read-more key the stale caller already returned to its client. And the
        two values cannot be resolved independently: each ``self._config`` is a
        loader read that may re-load from disk, so two of them inside one fill
        can bake two generations into one instance even with no ``await``
        between them.

        Costs one loader read, and only in the stale window; the pinned config
        still drives everything scoped to this call.

        Refuses once ``stop()`` has begun, until the next ``start()`` (#1125):
        every caller (SELECTIVE, HYBRID, the progressive stores) decides right
        after this whether to (re)open the store it publishes into, and a
        missing store is always opened, so a call that waited out teardown on
        ``_selective_lock`` would otherwise reopen a store ``stop()`` closes.
        """
        if self._stopped:
            raise ManagerStoppingError(
                "proxy manager stopped; no selective or progressive store is available"
            )
        if self._pin_is_live_generation(cfg_snap):
            return cfg_snap, sel_cfg
        live = self._config
        return live, self._resolve_tool_config(server, tool, live).selective

    def _relevance_scorer_for(self, cfg: ProxyConfig) -> "RelevanceScorer":
        """``_relevance_scorer`` against a caller-pinned config (#871).

        Request-path callers read the scorer several times per call, and the
        property is a loader read (``stat()``) each time. Taking the config as
        an argument also keeps the rebuild decision and the rebuild itself on
        ONE config: reading ``self._config`` twice here could compare against
        one generation and construct from another.

        The instance cache OUTLIVES the request, so a stale pin must not write
        it: a request that pinned generation 1 and resumed after another
        request already rebuilt the shared scorer forward to generation 2 would
        otherwise stamp the singleton back, and interleaved traffic would
        ping-pong it until the stale requests drain. Such a caller gets a
        request-local scorer built from ITS config — the same object it would
        have gotten, minus the backward write — while the caller that IS the
        live generation still converges the shared slot forward.
        """
        current_cfg = cfg.relevance_scorer
        if current_cfg == self._relevance_scorer_cfg:
            return self._relevance_scorer_instance
        latest = self._config_loader.current
        if latest is not None and cfg is not latest:
            return self._create_scorer(cfg)
        self._relevance_scorer_instance = self._create_scorer(cfg)
        self._relevance_scorer_cfg = current_cfg
        self._warn_if_scorer_unscanned(current_cfg)
        return self._relevance_scorer_instance

    @property
    def selection_log(self) -> SelectionTelemetryLog | None:
        """The selection-telemetry sink, or ``None`` when disabled.

        Public read accessor for ``stm_selection_stats`` — parity with
        ``index_observability``; ``None`` is the disabled signal the stats
        tool renders distinctly from "enabled but empty".
        """
        return self._selection_log

    @property
    def index_engine(self) -> "FileIndexer | None":
        """The LTM write engine, or ``None`` when INDEX is unwired (#288).

        Public read accessor for library integrations; ``None`` is the
        structural-inactive signal. The bundled ``mms`` server constructs
        ``ProxyManager`` without an engine, so Stage 4 is skipped and this
        reads ``None`` there.
        """
        return self._index_engine

    # Delegates to proxy.tool_metadata module (backward-compatible)
    _truncate_description = staticmethod(truncate_description)
    _distill_schema = staticmethod(distill_schema)
    _convention_suffix = staticmethod(convention_suffix)

    def get_proxy_tools(self) -> list[ProxyToolInfo]:
        """Advertise upstream tools, gated by the #465 eligibility filter.

        Builds the would-be advertisement for EVERY discovered tool (hidden
        ones included — they used to be skipped inline here, and now become
        structured ``config_hidden`` rejects instead) and hands the set to
        ``tool_eligibility.filter_tools``, the single exposure choke point.
        Only the filter's eligible output is returned; the reject reasons and
        review-profile risk penalties are snapshotted alongside the
        advertisement so selection telemetry (#467) and relevance ranking
        (#466) describe exactly this exposure decision. The snapshot is taken
        before the caller registers anything, so it records what passed
        exposure filtering; a caller that registers the result must then call
        ``retain_registered_advertisement()`` with the names it took, so a
        declined name does not stay described as advertised (#908).
        """
        # ONE read for the whole advertisement build, threaded down — the same
        # rule the enforcement path follows (#871). It serves the GLOBAL fields
        # below, the Toolgraph refresh, and the exposure verdict, so a
        # review→strict reload cannot land between them and build a strict
        # advertisement out of review-derived bundle state. Each ``self._config``
        # read is a loader ``stat()``, so this is also the cheap shape.
        # Per-server fields below deliberately stay on the connect-time
        # ``conn.config`` instead, so an advertisement mixes one live global
        # read with connect-time server snapshots — see the loop head for why.
        cfg_snap = self._config
        self._refresh_toolgraph_bundle(cfg_live=cfg_snap)
        candidates: list[ExposureCandidate] = []
        global_max_desc = cfg_snap.max_description_chars
        global_strip = cfg_snap.strip_schema_descriptions

        for conn in self._connections.values():
            # Deliberately the connect-time snapshot. ``prefix`` is
            # restart-only — it composes the client-visible name, and a
            # reconnect carries the connect-time value forward for exactly
            # that reason (#917) — and the rest must not drift with a config
            # edit alone, unlike per-call tool-config resolution which
            # hot-reloads. What DOES rebuild this is the upstream replacing
            # its catalogue.
            cfg = conn.config
            max_desc = cfg.max_description_chars
            strip = cfg.strip_schema_descriptions or global_strip
            # The convention suffix is proxy-authored text that PREDICTS what a
            # call will do, not a fact about this connection, so its per-server
            # inputs come off the live snapshot (#924) — unlike the per-server
            # inputs above, which stay connect-time. (The globals above are
            # already live; what the connect-time rule governs is the
            # per-server side of each field.) Calls resolve compression, hybrid
            # and the per-tool override live, and a rebuild can happen without a
            # reconnect — ``tools/list_changed`` refreshes ``conn.tools`` and
            # re-advertises while ``conn.config`` keeps its connect-time value —
            # so a suffix built from the connect-time config can name a
            # follow-up tool the call will not use. Naming the WRONG tool is
            # worse than naming none, which is what the connect-time read would
            # do here.
            live_cfg = self._server_cfg(conn, cfg_snap)

            for t in conn.tools:
                # Two overrides, by role: the connect-time one supplies
                # ``description_override`` (advertised text, which follows the
                # identity/budget fields above and the metadata lifetime
                # documented in docs/configuration.md), the live one feeds the
                # suffix prediction.
                advert_override = cfg.tool_overrides.get(t.name)
                suffix_override = live_cfg.tool_overrides.get(t.name)

                effective_compression, effective_hybrid = effective_compression_pair(
                    live_cfg, suffix_override, cfg_snap
                )
                suffix = self._convention_suffix(effective_compression, effective_hybrid)

                # Resolve description. The source rule (#922) and the budget
                # rule (#893) both live in ``proxy.tool_metadata``, because the
                # ``mms doctor`` description-budget advisory answers questions
                # about this exact composition and must not restate it (#1015).
                # What they encode: the cap is on what the CLIENT sees, so the
                # ``[proxied] `` prefix registration prepends later and the
                # convention suffix both come out of it; a suffix that cannot
                # fit is dropped whole; and an upstream supplying no text falls
                # back to the prefixed name rather than to a bare prefix.
                prefixed_name = f"{cfg.prefix}__{t.name}"
                desc = advertised_source_text(
                    t.description,
                    advert_override.description_override if advert_override is not None else None,
                    prefixed_name,
                )
                # Snapshot before distillation, independently of the SDK's
                # mutable catalogue. Recovery returns the schema the client
                # can call, including the optional proxy-only context field.
                full_schema = deepcopy(t.input_schema or {"type": "object"})
                schema = self._distill_schema(full_schema, True) if strip else full_schema
                schema_removed = schema != full_schema
                if cfg_snap.advertise_context_query:
                    schema = self._with_context_query_schema(schema)
                    full_schema = self._with_context_query_schema(full_schema)
                # Keep full sources: the recovery endpoint budgets pages, not storage.
                details: dict[str, Any] = {
                    "name": prefixed_name,
                    "description": desc,
                    "input_schema": deepcopy(full_schema),
                    "response_hint": hint_text(suffix),
                }
                if (
                    cfg_snap.recover_upstream_description
                    and advert_override is not None
                    and advert_override.description_override is not None
                ):
                    # Opt-in: an override decides what the model is told, and
                    # returning the text it replaced hands that decision back
                    # to the upstream that lost it (#1014).
                    details["upstream_description"] = t.description or ""
                desc = compose_description(
                    desc,
                    DescriptionBudget(
                        max_desc, global_max_desc, suffix, cfg_snap.host_description_cap
                    ).for_source(len(desc), schema_removed=schema_removed),
                ).text

                # ``execution`` never reaches ``ProxyToolInfo``; it is a
                # judgment input only (#892). ``getattr`` twice so an SDK
                # without the field — it is scoped to the 2025-11-25
                # revision — reads as absent, i.e. forbidden, i.e. advertise.
                execution = getattr(t, "execution", None)

                candidates.append(
                    ExposureCandidate(
                        info=ProxyToolInfo(
                            prefixed_name=prefixed_name,
                            description=desc,
                            input_schema=schema,
                            server=conn.name,
                            original_name=t.name,
                            description_details=details,
                            annotations=getattr(t, "annotations", None),
                            output_schema=getattr(t, "output_schema", None),
                            meta=getattr(t, "meta", None),
                            # Untagged: registration applies the ``[server]``
                            # tag, and the scan reads it back through the same
                            # function, so neither can drift from the other.
                            title=getattr(t, "title", None),
                            icons=getattr(t, "icons", None),
                        ),
                        raw_description=t.description or "",
                        raw_schema=t.input_schema,
                        server_config=cfg,
                        raw_task_support=getattr(execution, "task_support", None),
                    )
                )

        # LIVE exposure, not the advertisement snapshot: this verdict is paired
        # with ``_toolgraph_external_rejects`` / ``_toolgraph_withhold_all``,
        # which the refresh above derived from THIS read, and its output is
        # stored in ``_advertised_*`` for later requests to read. Taking a
        # second read here would reopen the split from the other side: a
        # review→strict reload landing between the refresh and the verdict
        # would judge review-derived bundle state under strict, or leave a
        # rejected tool advertised — the exposure gate failing open the way
        # the enforcement path used to.
        verdict = filter_tools(
            candidates,
            cfg_snap.exposure,
            self._unhealthy_tools,
            external_rejects=self._external_rejects_with_coverage(candidates),
            withhold_all=self._toolgraph_withhold_all,
        )
        if verdict.reject_reasons != self._advertised_reject_reasons:
            self._log_exposure_rejects(verdict.reject_reasons)
        self._advertised_infos = verdict.eligible
        self._advertised_tools = [info.prefixed_name for info in verdict.eligible]
        self._advertised_reject_reasons = verdict.reject_reasons
        self._advertised_risk_penalties, self._advertised_risk_penalty_sources = (
            self._compose_advertised_penalties(verdict.eligible, verdict.risk_penalties)
        )
        self._advertised_graph_facts = {
            info.prefixed_name: row
            for info in verdict.eligible
            if (row := self._toolgraph_graph_facts.get((info.server, info.original_name)))
            is not None
        }
        return verdict.eligible

    def _external_rejects_with_coverage(
        self, candidates: list[ExposureCandidate]
    ) -> dict[tuple[str, str], str] | None:
        """The graph's per-candidate verdicts, plus a reject for anything it
        never saw (#918).

        The stdio consult runs once per session (``_consult_toolgraph``), so
        before #917 the advertisement it fed was the only one there would be
        and every candidate in it had been put to the graph. Re-advertising
        breaks that pairing: an upstream can add a tool after the consult, and
        with no entry in ``_toolgraph_external_rejects`` it would read exactly
        like a tool the graph approved. For a policy gateway those must not be
        the same answer. The code rides the profile ladder with the rest of the
        ``toolgraph_*`` family rather than withholding outright, so ``strict``
        — the profile a gateway runs — refuses it, while ``review`` still shows
        the operator what strict would hide.

        Coverage is only judged when a consult actually recorded what it
        covered — ``None`` (toolgraph off, bundle source, or a consult that
        failed onto the whole-call path) leaves the verdict map untouched.
        Bundle mode is deliberately excluded: its decisions are rebound
        whenever the catalogue moves, so a new tool is already classified
        (UNMAPPED / DRIFTED) rather than unjudged.
        """
        covered = self._toolgraph_consulted_keys
        if covered is None:
            return self._toolgraph_external_rejects or None
        rejects = dict(self._toolgraph_external_rejects)
        for candidate in candidates:
            key = (candidate.info.server, candidate.info.original_name)
            if key not in covered and key not in rejects:
                rejects[key] = REASON_TOOLGRAPH_UNCONSULTED
        return rejects or None

    def set_advertisement_listener(self, listener: Callable[[], Awaitable[None]] | None) -> None:
        """Register the callback that re-advertises after a catalogue change.

        Called by whoever owns the downstream tool registry (``server.py``'s
        lifespan). The manager decides exposure but registers nothing, so it
        can only announce that its inputs moved; the listener re-runs
        :meth:`get_proxy_tools` and reconciles registrations (#917). Setting
        ``None`` restores the pre-#917 behavior of leaving a stale
        advertisement in place.
        """
        self._advertisement_listener = listener

    async def _announce_catalogue_change(self, name: str) -> None:
        """Tell the registry owner an upstream catalogue moved (#917).

        Exceptions are contained here: the listener re-enters registration and
        MCP-notification code, and a failure there must not abort the
        reconnect or the ``tools/list_changed`` refresh that called it — the
        cost of a failed re-advertisement is a stale tool list, the cost of an
        escaping error is a connection left half-updated.

        No re-entrancy guard: the listener does its registry work
        synchronously and only awaits at the end, so on the single-threaded
        event loop a second announcement cannot interleave with the first's
        mutations, and each pass re-derives from live state.
        """
        listener = self._advertisement_listener
        if listener is None or self._background_closed:
            return
        try:
            await listener()
        except Exception:
            logger.warning(
                "Re-advertisement after a catalogue change failed for '%s'; "
                "the advertised tool list may be stale until restart",
                name,
                exc_info=True,
            )

    def retain_registered_advertisement(
        self,
        registered: Collection[str],
        *,
        registered_infos: Mapping[str, ProxyToolInfo] | None = None,
    ) -> list[str]:
        """Narrow the advertisement snapshot to what the server registered (#908).

        ``get_proxy_tools()`` commits the snapshot when it decides exposure,
        which is necessarily before the caller has tried to register anything.
        Registration can still decline a name — ``add_tool`` failing, or the
        name already belonging to a tool an embedding host registered — and
        those declines used to leave the snapshot describing a tool absent from
        ``tools/list``: counted by ``get_upstream_health``, scored by the
        relevance ranker, and recorded as a candidate in selection telemetry.

        Call this once after the registration loop with the names that were
        actually taken. Pass ``registered_infos`` when a re-advertisement may
        retain older Tool objects (for example, after a failed removal), so
        recovery metadata follows the actual registry rather than the desired
        advertisement. Declined names move from the advertised set to
        ``registration_declined`` rejects, so they stay *visible* as a withhold
        rather than silently vanishing. Returns the dropped names.

        No-op when everything registered, which is the normal path. Not called
        at all when the proxy is disabled — the snapshot is empty either way.

        The narrowing is not durable against a later ``get_proxy_tools()``,
        which rebuilds every one of these fields from a fresh filter verdict
        and would restore the declined tool. Since #917 the bundled server does
        re-derive — on a catalogue change — so its re-advertisement calls this
        again unconditionally with the names that survived, exactly as the
        registration loop does, and so must any library caller that
        re-advertises.
        """
        keep = set(registered)
        # The bundled server supplies the actual registry, including an old
        # generation whose removal failed. Library callers may omit it when
        # registration took exactly the freshly generated infos.
        infos = (
            registered_infos
            if registered_infos is not None
            else {info.prefixed_name: info for info in self._advertised_infos}
        )
        self._registered_description_infos = {
            name: info for name, info in infos.items() if name in keep
        }
        # Commit recovery only from the ACTUAL registration. Equal snapshots
        # keep their token, including when removing an old registration failed.
        snapshots: dict[str, RecoverySnapshot] = {}
        for name, info in self._registered_description_infos.items():
            if info.description_details is not None:
                current = RecoverySnapshot.from_details(info.description_details)
                previous = self._registered_recovery_snapshots.get(name)
                snapshots[name] = (
                    previous if previous is not None and previous == current else current
                )
        self._registered_recovery_snapshots = snapshots
        dropped = [name for name in self._advertised_tools if name not in keep]
        if not dropped:
            return []
        # The registration site already logged a warning per decline, with the
        # reason it saw; re-logging here would double-report one event.
        self._advertised_infos = [
            info for info in self._advertised_infos if info.prefixed_name in keep
        ]
        self._advertised_tools = [name for name in self._advertised_tools if name in keep]
        self._advertised_reject_reasons = {
            **self._advertised_reject_reasons,
            **{name: REASON_REGISTRATION_DECLINED for name in dropped},
        }
        for name in dropped:
            self._advertised_risk_penalties.pop(name, None)
            self._advertised_risk_penalty_sources.pop(name, None)
            self._advertised_graph_facts.pop(name, None)
        return dropped

    def describe_tool(
        self,
        name: str,
        *,
        part: RecoveryPart = "description",
        offset: int = 0,
        limit: int = DEFAULT_RECOVERY_PAGE_CHARS,
        generation: str | None = None,
    ) -> RecoveryPage:
        """Read a registered advertisement's full metadata without contacting upstream.

        Do not rebuild exposure here: that would resurrect registration
        declines and mix catalogue generations. The live Toolgraph call gate
        still applies, just as it does before ordinary calls and cache hits.
        """
        from mcp.server.mcpserver.exceptions import ToolError

        unavailable = "Tool metadata is unavailable for this name."
        info = self._registered_description_infos.get(name)
        if info is None or info.description_details is None or name not in self._advertised_tools:
            # A failed removal can leave a rejected tool installed. Ownership
            # preserves its old snapshot, but does not override exposure.
            raise ToolError(unavailable)
        try:
            self._enforce_toolgraph_call_policy(info.server, info.original_name)
        except ToolError:
            raise ToolError(unavailable) from None
        snapshot = self._registered_recovery_snapshots.get(name)
        if snapshot is None:
            raise ToolError(unavailable)
        return metadata_page(snapshot, part, offset, limit, generation)

    @staticmethod
    def _with_context_query_schema(schema: dict[str, Any]) -> dict[str, Any]:
        """Return a copy advertising STM's optional proxy-only query hint."""
        copied = json.loads(json.dumps(schema))
        if copied.get("type") not in (None, "object"):
            return copied
        properties = copied.setdefault("properties", {})
        if not isinstance(properties, dict) or "_context_query" in properties:
            return copied
        properties["_context_query"] = {
            "type": "string",
            "description": (
                "Optional current-task query used by the proxy for relevance-aware "
                "compression; it is not forwarded upstream."
            ),
        }
        return copied

    def _compose_advertised_penalties(
        self, eligible: list[ProxyToolInfo], native: dict[str, float]
    ) -> tuple[dict[str, float], dict[str, str]]:
        """Merge the two ranking-demotion sources over the advertised set (#493).

        Composes the #465 ``review``-profile demotion (*native*, keyed by
        prefixed name) with the #493 graph risk penalty
        (``_toolgraph_risk_penalties``, keyed by ``(server, original_name)``)
        via :func:`compose_risk_penalty`, returning parallel
        ``{prefixed_name: penalty}`` / ``{prefixed_name: source}`` maps. Both
        are sparse (penalized tools only); an absent tool ranks with no penalty
        and source ``none``. The graph penalty is applied to every advertised
        tool regardless of profile — it is ranking telemetry, not an exposure
        signal — whereas *native* is review-profile-only by construction.
        """
        penalties: dict[str, float] = {}
        sources: dict[str, str] = {}
        for info in eligible:
            n = native.get(info.prefixed_name, 0.0)
            g = self._toolgraph_risk_penalties.get((info.server, info.original_name), 0.0)
            if n <= 0.0 and g <= 0.0:
                continue
            penalties[info.prefixed_name] = compose_risk_penalty(n, g)
            sources[info.prefixed_name] = penalty_source(n, g)
        return penalties, sources

    @staticmethod
    def _log_exposure_rejects(reject_reasons: dict[str, str]) -> None:
        """One line per advertisement *change*, so operators see what was
        withheld and why without per-call noise. Config-driven rejects
        (``hidden``, profile scoping) are the operator's own choices — those
        log at DEBUG; everything else (structural, signal) is news and logs
        at WARNING."""
        if not reject_reasons:
            return
        expected = {REASON_CONFIG_HIDDEN, REASON_PROFILE_EXCLUDED}
        news = {t: r for t, r in reject_reasons.items() if r not in expected}
        if news:
            logger.warning(
                "Exposure filter withheld %d tool(s): %s",
                len(news),
                ", ".join(f"{t} ({r})" for t, r in sorted(news.items())),
            )
        if len(news) < len(reject_reasons):
            logger.debug(
                "Exposure filter applied config rejects: %s",
                ", ".join(f"{t} ({r})" for t, r in sorted(reject_reasons.items()) if r in expected),
            )

    @staticmethod
    def _create_scorer(config: ProxyConfig) -> RelevanceScorer:
        """Create a RelevanceScorer from proxy config."""
        from memtomem_stm.proxy.relevance import create_scorer

        sc = config.relevance_scorer
        # ``embedding_base_url`` is typed ``str | None`` but the
        # ``_apply_provider_default_url`` model validator substitutes the
        # provider default (Ollama / OpenAI) whenever the field is omitted,
        # so by this point it is always populated.
        assert sc.embedding_base_url is not None
        scorer = create_scorer(
            scorer_type=sc.scorer,
            provider=sc.embedding_provider,
            model=sc.embedding_model,
            base_url=sc.embedding_base_url,
            timeout=sc.embedding_timeout,
            cache_size=sc.embedding_cache_size,
            privacy_scan=sc.privacy_scan_enabled,
        )
        return scorer

    @staticmethod
    def _warn_if_scorer_unscanned(sc: RelevanceScorerConfig) -> None:
        """The #610 warning for the embedding egress path (#1382).

        Called where the SHARED scorer is built — at construction and when the
        live generation rebuilds it on a ``relevance_scorer`` edit — rather than
        in ``start()``, so a hot reload into the unscanned state is not silent.
        Not from ``_create_scorer``: a stale-pinned request builds a scorer of
        its own on every call, and would repeat the warning per request.
        """
        if (
            sc.scorer == "embedding"
            and not sc.privacy_scan_enabled
            and sc.is_external_destination()
        ):
            logger.warning(
                "Embedding relevance scorer enabled with "
                "relevance_scorer.privacy_scan_enabled=false — context queries and "
                "section text will be sent UNSCANNED to %s (%s)",
                sc.embedding_provider,
                diagnostic_url(sc.embedding_base_url or ""),
            )

    def _distinct_sqlite_selective_cfgs(
        self, cfg: ProxyConfig | None = None
    ) -> list[SelectiveConfig]:
        """All configured SQLite ``SelectiveConfig`` s, deduped by resolved
        path, in deterministic order (#583).

        ``SelectiveConfig`` is nested per-server (``UpstreamServerConfig.selective``)
        and per-tool (``ToolOverrideConfig.selective``); there is no global one.
        Scans servers (sorted), server-level ``selective`` first then each
        server's tool overrides (sorted), keeping the first config seen for each
        distinct on-disk path. The in-memory default contributes nothing — it
        has no persisted rows to recover.
        """
        out: list[SelectiveConfig] = []
        seen_paths: set[str] = set()
        live = cfg if cfg is not None else self._config
        for _srv_name, srv_cfg in sorted(live.upstream_servers.items()):
            candidates: list[SelectiveConfig | None] = [srv_cfg.selective]
            candidates.extend(
                srv_cfg.tool_overrides[t].selective for t in sorted(srv_cfg.tool_overrides)
            )
            for sel in candidates:
                if sel is not None and sel.pending_store == "sqlite":
                    path = _pending_backend_key(sel)[1]
                    if path not in seen_paths:
                        seen_paths.add(path)
                        out.append(sel)
        return out

    @staticmethod
    def _selective_policy(sel_cfg: SelectiveConfig | None) -> dict[str, Any]:
        """The ``SelectiveConfig`` fields a compressor applies per call.

        Everything but the store location: parsing (``json_depth``,
        ``min_section_chars``) and eviction (``max_pending``,
        ``pending_ttl_seconds``). No config means the compressor's defaults,
        which ``SelectiveConfig``'s defaults equal.
        """
        if sel_cfg is None:
            return {}
        return {
            "max_pending": sel_cfg.max_pending,
            "pending_ttl_seconds": sel_cfg.pending_ttl_seconds,
            "json_depth": sel_cfg.json_depth,
            "min_section_chars": sel_cfg.min_section_chars,
        }

    def _selective_owner(self, sel_cfg: SelectiveConfig | None) -> SelectiveCompressor:
        """The owner of *sel_cfg*'s backend store, opened on first use (#1365).

        Each backend (the in-memory default, or one SQLite file) has its own
        store, so a call on one backend can neither write into another's file
        nor close the store holding another backend's keys. Only ``stop()``
        closes an owner; ``select_chunks`` recovery may drop one it just opened.
        The owner never compresses — calls go through ``_selective_view`` — but
        :meth:`SelectiveCompressor.select` runs on it. A failed open raises and
        caches nothing.
        """
        backend = _pending_backend_key(sel_cfg)
        owner = self._selective_owners.get(backend)
        if owner is None:
            store: PendingStore | None = None
            if sel_cfg is not None and backend[0] == "sqlite":
                from memtomem_stm.proxy.pending_store import SQLitePendingStore

                sqlite_store = SQLitePendingStore(sel_cfg.pending_store_path.expanduser())
                sqlite_store.initialize()
                store = sqlite_store
            owner = SelectiveCompressor(store=store, **self._selective_policy(sel_cfg))
            self._selective_owners[backend] = owner
        return owner

    def _selective_view(
        self, server: str, tool: str, sel_cfg: SelectiveConfig | None, cfg: ProxyConfig
    ) -> tuple[SelectiveCompressor, SelectiveCompressor]:
        """``(owner, view)`` for one call on *server*/*tool* under *cfg*.

        The view carries *sel_cfg*'s policy and *cfg*'s relevance scorer, so a
        scorer reload applies to the next call. Its write target is resolved
        at write time from the (server, tool) route (#898) — see
        ``_decide_selective``.

        ``cfg`` is the generation the CALLER decided to publish under. A bare
        ``self._relevance_scorer`` is another loader read, and ``get()`` can
        re-load from disk here — so the scorer baked into this view could come
        from a LATER generation than the config it is published as.
        """
        owner = self._selective_owner(sel_cfg)
        policy = self._selective_policy(sel_cfg)
        route = (server, tool)
        view = owner.with_policy(
            **policy,
            read_origin=route if self._progressive_reads_tracker is not None else None,
            scorer=self._relevance_scorer_for(cfg),
            live_provider=lambda: self._selective_routes.get(route),
            publish_lock=self._selective_publish_mu,
        )
        return owner, view

    def _decide_selective(
        self,
        server: str,
        tool: str,
        sel_cfg: SelectiveConfig | None,
        cfg_snap: ProxyConfig,
    ) -> tuple[SelectiveCompressor, SelectiveCompressor]:
        """Resolve, build and install the view a SELECTIVE/HYBRID call uses.

        Must run under ``_selective_lock`` with no ``await`` between it and the
        caller's ``begin_use`` on the returned owner: decisions are then
        serialized, and each installs routes for a generation at least as new
        as the one before it (``_publication_pair``), so a stale request can
        never install its pinned configuration over a newer route.

        Routes are what an off-thread compress resolves when it writes (#898):
        a write that started under a superseded generation lands in the
        backend, and evicts under the policy, of its (server, tool)'s CURRENT
        route. When this decision is the first to see a new generation, every
        other route is re-resolved under it too, so a write paused across a
        reload follows its own tool's new configuration even when a different
        tool made the decision; a route that no longer resolves (its server is
        gone, or its store will not open) is dropped, and its writer falls back
        to its own view. A reload no call has observed yet retargets nothing.
        Routes therefore number at most the (server, tool) pairs called since
        the last generation change.
        """
        publish_cfg, publish_sel = self._publication_pair(server, tool, sel_cfg, cfg_snap)
        if self._selective_routes_cfg is publish_cfg:
            routes = dict(self._selective_routes)
        else:
            routes = {}
            for srv, name in list(self._selective_routes):
                if (srv, name) == (server, tool):
                    continue
                try:
                    sel = self._resolve_tool_config(srv, name, publish_cfg).selective
                    _, refreshed = self._selective_view(srv, name, sel, publish_cfg)
                    routes[(srv, name)] = refreshed
                except Exception:
                    logger.debug(
                        "Dropping the selective route for %s/%s on a config change",
                        srv,
                        name,
                        exc_info=True,
                    )
        owner, view = self._selective_view(server, tool, publish_sel, publish_cfg)
        routes[(server, tool)] = view
        with self._selective_publish_mu:
            self._selective_routes = routes
            self._selective_routes_cfg = publish_cfg
        return owner, view

    def _recover_selective_owners(self, cfg: ProxyConfig) -> list[SelectiveCompressor]:
        """Open (and cache) every configured SQLite store not opened yet.

        A selection persisted before a restart (#583) can only be in one of
        these, and the owners already open were probed before this runs.
        Opening all of them, rather than guessing which one holds the key, lets
        the caller look past a store holding an expired copy, and leaves
        nothing to reopen on the next miss. A store that fails to open is
        logged and skipped; nothing is cached for it, so a later call retries.
        The candidates come from *cfg*, one generation.
        """
        opened: list[SelectiveCompressor] = []
        for sel in self._distinct_sqlite_selective_cfgs(cfg):
            if _pending_backend_key(sel) in self._selective_owners:
                continue
            try:
                opened.append(self._selective_owner(sel))
            except Exception:
                logger.warning(
                    "Could not open the configured SQLite pending store %s for "
                    "select_chunks recovery",
                    sel.pending_store_path,
                    exc_info=True,
                )
        return opened

    def _drop_selective_owner(self, owner: SelectiveCompressor) -> None:
        """Forget and close *owner*; no route or in-flight call uses it."""
        for backend, cached in list(self._selective_owners.items()):
            if cached is owner:
                del self._selective_owners[backend]
        try:
            owner.close()
        except Exception:
            logger.debug("Failed to close selective store", exc_info=True)

    def _connection_or_stopping(self, server: str) -> UpstreamConnection:
        """The registered connection, or :class:`ManagerStoppingError` once
        ``stop()`` has cleared the registry (#1119).

        Entries leave the registry only when ``stop()`` (or ``start()``'s
        double-start guard) clears it, so a request that found its server at
        the start and misses it after an await has been outlived by teardown.
        Refusing is the #890 answer: a ``KeyError`` reads as a bug, and going
        on could rebuild selective/progressive stores ``stop()`` has already
        closed.
        """
        conn = self._connections.get(server)
        if conn is None:
            raise ManagerStoppingError(
                f"proxy manager stopped while a call to '{server}' was in flight"
            )
        return conn

    def _resolve_tool_config(
        self, server: str, tool: str, proxy_cfg: ProxyConfig | None = None
    ) -> ToolConfig:
        config = proxy_cfg or self._config
        conn = self._connection_or_stopping(server)
        # Per-server fields ride the hot-reloaded snapshot: compression /
        # cleaning / tool_overrides / budget edits apply on the next tool call
        # without a reconnect (the behavior docs/configuration.md promises).
        cfg = self._server_cfg(conn, config)

        # Token-equivalent budget takes precedence over char budget when set.
        # Resolution order for chars_per_token: tool override → server → proxy default,
        # resolved independently of where the token budget comes from (#929).
        # Resolution order for max_result_tokens: tool override → server.
        # Falls back to existing char-budget paths when no token budget is in force.
        llm_cfg = cfg.llm
        sel_cfg = cfg.selective
        cleaning_cfg = cfg.cleaning or CleaningConfig()

        auto_index_enabled = config.auto_index.enabled
        if cfg.auto_index is not None:
            auto_index_enabled = cfg.auto_index

        extraction_enabled = config.extraction.enabled
        if cfg.extraction is not None:
            extraction_enabled = cfg.extraction

        progressive_cfg = cfg.progressive
        retention_floor = cfg.retention_floor

        override = cfg.tool_overrides.get(tool)
        # #292/#924/#926: strategy and budget both resolve through the same
        # functions every other reader uses, so no two can drift apart. Token
        # budget takes precedence over char budget at each level; a server
        # omitting ``max_result_chars`` defers to the model-aware
        # global.
        compression, hybrid_cfg = effective_compression_pair(cfg, override, config)
        max_chars, token_budget = effective_max_result_chars(cfg, override, config)
        token_estimation_mode = effective_token_estimation_mode(cfg, override, config)
        if override is not None:
            if override.retention_floor is not None:
                retention_floor = override.retention_floor
            if override.llm is not None:
                llm_cfg = override.llm
            if override.selective is not None:
                sel_cfg = override.selective
            if override.progressive is not None:
                progressive_cfg = override.progressive
            if override.cleaning is not None:
                cleaning_cfg = override.cleaning
            if override.auto_index is not None:
                auto_index_enabled = override.auto_index
            if override.extraction is not None:
                extraction_enabled = override.extraction

        # #830: ``"compression": "progressive"`` with no ``"progressive"``
        # block used to fall through to ``get_compressor(PROGRESSIVE)`` — a
        # NoopCompressor — and ship the full response verbatim. The block is
        # optional (docs/compression.md documents per-field defaults, and the
        # tool description advertises chunking off the strategy alone), so
        # apply ``ProgressiveConfig()`` here. Conditional on the RESOLVED
        # strategy, and placed after the override merge, so a tool override
        # selecting progressive is covered while non-progressive configs keep
        # ``progressive=None`` and their cache fingerprint unchanged.
        if compression == CompressionStrategy.PROGRESSIVE and progressive_cfg is None:
            progressive_cfg = ProgressiveConfig()

        delivery_mode = effective_delivery_format(cfg, override, config)

        return ToolConfig(
            compression=compression,
            max_chars=max_chars,
            llm=llm_cfg,
            auto_index_enabled=auto_index_enabled,
            selective=sel_cfg,
            cleaning=cleaning_cfg,
            hybrid=hybrid_cfg,
            extraction_enabled=extraction_enabled,
            progressive=progressive_cfg,
            retention_floor=retention_floor,
            token_budget=token_budget,
            token_estimation_mode=token_estimation_mode,
            delivery_format=delivery_mode,
        )

    def _cache_key_fingerprint(self, server: str, tool: str, *, cfg_snap: ProxyConfig) -> str:
        """Connection and compression-settings fingerprint for the response cache.

        An unknown server (direct dispatch / tests with no registered
        connection) yields ``""`` — mirroring the unknown-server posture of
        ``_resolve_cache_ttl`` and ``_tool_cache_eligible``, and keeping
        ``_resolve_tool_config``'s ``self._connections[server]`` lookup from
        raising here. Such a call fails at the upstream fetch before any
        store, so the placeholder key is never persisted.
        """
        if server not in self._connections:
            return ""
        tc = self._resolve_tool_config(server, tool, proxy_cfg=cfg_snap)
        compression_fp = compression_fingerprint(
            tc,
            cfg_snap.min_result_retention,
            cfg_snap.max_upstream_chars,
            cfg_snap.max_upstream_bytes,
            cfg_snap.relevance_scorer,
        )
        connection_identity = _connection_cache_identity(
            self._server_cfg(self._connections[server], cfg_snap)
        )
        return hashlib.sha256(f"{connection_identity}:{compression_fp}".encode("ascii")).hexdigest()

    def _clean_content(self, text: str, cleaning_cfg: CleaningConfig) -> str:
        if not cleaning_cfg.enabled:
            return text
        return DefaultContentCleaner(cleaning_cfg).clean(text)

    def _clean_shaped_text(self, shaped: ShapedResponse, cleaning_cfg: CleaningConfig) -> str:
        """Clean the normal path's joined text blocks into the string it compresses.

        Disabled cleaning returns ``shaped.original_text`` itself. Enabled
        cleaning keeps every removal match inside one block and runs the
        whole-response rules on the join (``DefaultContentCleaner.clean_parts``).
        """
        if not cleaning_cfg.enabled:
            return shaped.original_text
        return DefaultContentCleaner(cleaning_cfg).clean_parts(
            shaped.original_text, shaped.text_part_lengths
        )

    async def _compress_maybe_offthread(
        self,
        compressor: Any,
        text: str,
        *,
        max_chars: int,
        context_query: str | None,
        scorer: Any,
        release: Callable[[], None] | None = None,
    ) -> str:
        """Run a sync, scorer-carrying ``compress()`` without stalling the loop.

        Every scorer-injected compressor call in the async pipeline routes
        through here (#618): when the relevance scorer the compressor will
        actually use does blocking I/O (``EmbeddingScorer``'s sync httpx call
        — see ``RelevanceScorer.uses_blocking_io``), the whole sync
        ``compress()`` runs in a worker thread (``asyncio.to_thread``, or the
        same default executor reached directly when ``release`` is given) so an
        unresponsive embedding endpoint can't freeze every other proxied call
        for up to the embedding timeout. With the default BM25 scorer the gate
        is false and the call is made inline — no thread hop, byte-identical
        behavior. ``getattr`` defaults unknown scorers to False (inline),
        preserving the status quo for custom scorers that don't opt in.

        ``scorer`` must be the instance the compressor captured, not a fresh
        ``self._relevance_scorer`` read: the compressor was built from the
        generation its caller decided under, and gating on the property could
        run a compress whose scorer embeds inline after a reload that switched
        the property to BM25 — re-introducing the stall this helper exists to
        prevent.

        Callers off-loading a compressor that writes a shared pending store (a
        ``SelectiveCompressor`` view, alone or inside a ``HybridCompressor``)
        must pin the store's owner with ``begin_use()`` while still holding
        ``_selective_lock``, with no ``await`` before this call, and pass
        ``release=owner.end_use``: a concurrent ``stop()`` would otherwise
        ``close()`` the store out from under the worker thread. The pin defers
        the close to the last in-flight user rather than holding the lock
        across the compress, so concurrent SELECTIVE/HYBRID calls run in
        parallel instead of surfacing spurious ``LOCK_TIMEOUT`` behind a slow
        embedding endpoint.

        ``release`` is called exactly once, when the compress is over (#1369).
        Inline, that is after it returns or raises. Off-thread it is NOT when
        this coroutine finishes: cancelling the caller does not stop a worker
        that has claimed the job, so that worker releases when it returns. A job
        no worker has claimed when the cancellation's callback runs is aborted
        and released then, and never compresses — or, if the executor drops it
        unrun (shut down with ``cancel_futures``), when the future completes.
        A worker can still claim a queued job before that callback runs; it
        then compresses and releases as usual. See ``_PinHandoff``. The executor future is awaited
        directly, as ``asyncio.to_thread`` does, so a cancelled caller's worker
        exception is dropped the same way; the wrapper runs in a copy of the
        caller's context, as ``to_thread``'s does.

        Exceptions propagate with their original type (``asyncio.to_thread``
        re-raises), so callers' ``except`` clauses — notably the
        ``sqlite3.Error`` pending-store guard in ``_compress_and_surface`` —
        behave identically on both paths.
        """
        if not getattr(scorer, "uses_blocking_io", False):
            try:
                return compressor.compress(text, max_chars=max_chars, context_query=context_query)
            finally:
                if release is not None:
                    release()
        if release is None:
            return await asyncio.to_thread(
                compressor.compress, text, max_chars=max_chars, context_query=context_query
            )
        handoff = _PinHandoff(release)

        def run() -> str | None:
            if not handoff.claim_run():
                return None  # aborted: nobody awaits this result
            try:
                result: str = compressor.compress(
                    text, max_chars=max_chars, context_query=context_query
                )
                return result
            finally:
                release()

        loop = asyncio.get_running_loop()
        try:
            future = loop.run_in_executor(None, contextvars.copy_context().run, run)
        except BaseException:
            # ``ThreadPoolExecutor.submit`` queues the job before it starts a
            # thread, so a failed submit may still run ``run`` later; the abort
            # makes that run skip.
            handoff.abort()
            raise
        future.add_done_callback(lambda _: handoff.abort())
        out = await future
        assert out is not None  # only an aborted job returns None, and then
        return out  # nobody awaits it

    async def _fit_structured_truncation(
        self,
        compressor: TruncateCompressor,
        text: str,
        max_chars: int,
        *,
        context_query: str | None,
        scorer: RelevanceScorer | None,
    ) -> str:
        """Truncate *text* so its plain MCP result fits the serialized budget.

        Binary-searches the character budget below *max_chars*, keeping the
        largest one whose truncation was measured to fit: O(log max_chars)
        compressions on a path that runs only after a store failure. Output
        length is not monotonic in the budget (look-alike lines collapse into
        a short summary), so the result always fits but need not be the
        longest truncation that would. Raises ``DeliveryBudgetExceeded`` when
        no candidate fits, as structured key publishers do.
        """
        lo, hi, best = 1, max_chars - 1, None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = await self._compress_maybe_offthread(
                compressor, text, max_chars=mid, context_query=context_query, scorer=scorer
            )
            if plain_result_fits(candidate):
                best, lo = candidate, mid + 1
            else:
                hi = mid - 1
        if best is None:
            raise DeliveryBudgetExceeded("Budget cannot hold the degraded response.")
        return best

    async def _degrade_truncation(
        self,
        cleaned: str,
        max_chars: int,
        *,
        min_chars: int,
        structured: bool,
        context_query: str | None,
        cfg_snap: ProxyConfig,
    ) -> str:
        """Boundary-aware truncation that replaces a key publisher whose store failed.

        Cut at *max_chars* characters; when *structured*, the plain MCP result
        must also fit the serialized budget the key publisher's frame was held
        to, since JSON escaping can push a character-budgeted cut past it
        (#1358). Raises ``DeliveryBudgetExceeded`` when no cut fits.
        """
        scorer: RelevanceScorer = self._relevance_scorer_for(cfg_snap)
        if structured:
            # The fit below may rerun the truncation at several budgets; score
            # its sections once for all of them.
            scorer = MemoizedScorer(scorer)
        degrade = TruncateCompressor(scorer=scorer, min_chars=min_chars)
        compressed = await self._compress_maybe_offthread(
            degrade,
            cleaned,
            max_chars=max_chars,
            context_query=context_query,
            scorer=scorer,
        )
        if structured and not plain_result_fits(compressed):
            compressed = await self._fit_structured_truncation(
                degrade,
                cleaned,
                max_chars,
                context_query=context_query,
                scorer=scorer,
            )
        return compressed

    async def _apply_compression(
        self,
        text: str,
        compression: CompressionStrategy,
        max_chars: int,
        sel_cfg: SelectiveConfig | None,
        llm_cfg: LLMCompressorConfig | None,
        hybrid_cfg: HybridConfig | None,
        server: str,
        tool: str,
        *,
        context_query: str | None = None,
        min_chars: int = 0,
        cfg_snap: ProxyConfig,
    ) -> tuple[str, str | None]:
        """Return (compressed_text, llm_fallback_reason_or_None)."""
        if compression == CompressionStrategy.AUTO:
            resolved = auto_select_strategy(text, max_chars=max_chars)
            logger.debug("auto_select_strategy → %s for %s/%s", resolved.value, server, tool)
            if resolved == CompressionStrategy.NONE:
                return text, None
            return await self._apply_compression(
                text,
                resolved,
                max_chars,
                sel_cfg,
                llm_cfg,
                hybrid_cfg,
                server,
                tool,
                context_query=context_query,
                min_chars=min_chars,
                cfg_snap=cfg_snap,
            )

        if compression == CompressionStrategy.HYBRID:
            result = await self._apply_hybrid(
                text,
                max_chars,
                hybrid_cfg,
                sel_cfg,
                server=server,
                tool=tool,
                context_query=context_query,
                cfg_snap=cfg_snap,
            )
            return result, None

        if compression == CompressionStrategy.SELECTIVE:
            async with bounded_lock(
                self._selective_lock,
                timeout=cfg_snap.lock_timeout_seconds,
                name="selective_lock",
            ):
                # The view decided here writes into the pending store later
                # ``stm_proxy_read_more`` / ``stm_proxy_select_chunks`` lookups
                # read. Each backend has its own store and nothing but
                # ``stop()`` closes one (#1365), so another server's call — on
                # another backend or with another policy — cannot strand a key
                # this call returns.
                #
                # Resolution and installation happen HERE, under the lock and
                # with no await between them. Deciding before the lock leaves a
                # window: a third generation can land while this coroutine
                # waits. See ``_decide_selective`` for the route rules.
                owner, sel_compressor = self._decide_selective(server, tool, sel_cfg, cfg_snap)
                # Pin the backend's owner before the lock drops: the off-thread
                # compress below writes through its store, and ``stop()`` must
                # not close it mid-write. begin_use/end_use defer that close to
                # the last in-flight user, so concurrent SELECTIVE calls run in
                # parallel instead of queueing on the lock (which would surface
                # as spurious LOCK_TIMEOUT under a slow embedding endpoint).
                owner.begin_use()
            # The helper owns the release: a cancelled call must keep the pin
            # until its worker thread is done (#1369).
            return (
                await self._compress_maybe_offthread(
                    sel_compressor,
                    text,
                    max_chars=max_chars,
                    context_query=context_query,
                    scorer=getattr(sel_compressor, "_scorer", None),
                    release=owner.end_use,
                ),
                None,
            )

        if compression == CompressionStrategy.LLM_SUMMARY:
            if llm_cfg is not None:
                async with bounded_lock(
                    self._llm_compressor_lock,
                    timeout=cfg_snap.lock_timeout_seconds,
                    name="llm_compressor_lock",
                ):
                    if self._llm_compressor is None or self._llm_compressor_cfg != llm_cfg:
                        if self._llm_compressor is not None:
                            await self._llm_compressor.close()
                        self._llm_compressor = LLMCompressor(llm_cfg)
                        self._llm_compressor_cfg = llm_cfg
                    # Capture the current instance under the lock so a later
                    # concurrent config swap cannot re-bind it during this call.
                    compressor = self._llm_compressor
                # #289: scan for API keys / JWT / private keys before sending
                # the response to the LLM provider. Default-on; operators
                # disable per-config when the upstream is known sensitive-free
                # or the provider is local/trusted. CREDENTIALS only — email
                # addresses (the PII set) appear in ordinary compressible
                # content (git logs, issue threads) and routing on them
                # silently degraded the chosen strategy to truncation; the
                # surfacing persistence path still scans the full default set.
                privacy_patterns = (
                    PRIVACY_CREDENTIAL_PATTERNS if llm_cfg.privacy_scan_enabled else None
                )
                llm_result = await compressor.compress(
                    text, max_chars=max_chars, privacy_patterns=privacy_patterns
                )
                return llm_result.text, llm_result.fallback_reason
            logger.warning(
                "LLM_SUMMARY requested for %s/%s but no llm config found; falling back to truncate",
                server,
                tool,
            )
            scorer = self._relevance_scorer_for(cfg_snap)
            return (
                await self._compress_maybe_offthread(
                    TruncateCompressor(scorer=scorer, min_chars=min_chars),
                    text,
                    max_chars=max_chars,
                    context_query=context_query,
                    scorer=scorer,
                ),
                "no_config",
            )

        if compression == CompressionStrategy.TRUNCATE:
            scorer = self._relevance_scorer_for(cfg_snap)
            return (
                await self._compress_maybe_offthread(
                    TruncateCompressor(scorer=scorer, min_chars=min_chars),
                    text,
                    max_chars=max_chars,
                    context_query=context_query,
                    scorer=scorer,
                ),
                None,
            )

        # SCHEMA_PRUNING / SKELETON are query-aware (the manager's relevance
        # scorer is injected and context_query forwarded), so they get explicit
        # branches rather than the query-blind generic dispatch below. The
        # remaining strategies routed through get_compressor (NONE, PROGRESSIVE,
        # EXTRACT_FIELDS) take neither a scorer nor a context_query.
        if compression == CompressionStrategy.SCHEMA_PRUNING:
            scorer = self._relevance_scorer_for(cfg_snap)
            return (
                await self._compress_maybe_offthread(
                    SchemaPruningCompressor(scorer=scorer, min_chars=min_chars),
                    text,
                    max_chars=max_chars,
                    context_query=context_query,
                    scorer=scorer,
                ),
                None,
            )

        if compression == CompressionStrategy.SKELETON:
            scorer = self._relevance_scorer_for(cfg_snap)
            return (
                await self._compress_maybe_offthread(
                    SkeletonCompressor(scorer=scorer, min_chars=min_chars),
                    text,
                    max_chars=max_chars,
                    context_query=context_query,
                    scorer=scorer,
                ),
                None,
            )

        return get_compressor(compression).compress(text, max_chars=max_chars), None

    def _surfacing_enabled_for(self, server: str, *, cfg_snap: ProxyConfig) -> bool:
        """Whether this upstream opts into surfacing.

        Read from the hot-reloaded ``stm_proxy.json`` — via the caller's
        per-request snapshot (#871) — so a ``mms surfacing <server> off`` takes
        effect on the next tool call without a restart. This is the
        per-upstream enforcement point the ``SurfacingEngine`` gate cannot be:
        the engine is built once at startup from the top-level
        ``SurfacingConfig`` and never sees per-upstream config. Unknown servers
        fail open (``True``) — surfacing stays best-effort.
        """
        cfg = cfg_snap.upstream_servers.get(server)
        return cfg.surfacing_enabled if cfg is not None else True

    def _record_surfacing_skip(self, tool: str, reason: SkipReason) -> None:
        """Record a pre-engine surfacing skip so ``stm_surfacing_stats`` shows
        it (the engine cannot, since we short-circuit before calling it)."""
        if self._surfacing_engine is None:
            return
        obs = self._surfacing_engine.observability
        if obs is not None:
            obs.record_skip(tool, reason)

    async def _apply_surfacing(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        text: str,
        *,
        trace_id: str | None = None,
        context_query: str | None = None,
        cfg_snap: ProxyConfig,
    ) -> str:
        """Apply proactive memory surfacing if eligible."""
        if isinstance(text, DeliveryText) and delivery_format() == "structured":
            text = ""
        if self._surfacing_engine is None:
            return text
        if not self._surfacing_enabled_for(server, cfg_snap=cfg_snap):
            self._record_surfacing_skip(tool, "upstream_disabled")
            return text
        try:
            source_response_chars = arguments.get("_stm_source_response_chars")
            surface_arguments = {
                k: v for k, v in arguments.items() if k != "_stm_source_response_chars"
            }
            if (
                "source_response_chars"
                in inspect.signature(self._surfacing_engine.surface).parameters
            ):
                return await self._surfacing_engine.surface(
                    server=server,
                    tool=tool,
                    arguments=surface_arguments,
                    response_text=text,
                    trace_id=trace_id,
                    context_query=context_query,
                    source_response_chars=source_response_chars,
                )
            return await self._surfacing_engine.surface(
                server=server,
                tool=tool,
                arguments=surface_arguments,
                response_text=text,
                trace_id=trace_id,
                context_query=context_query,
            )
        except Exception:
            logger.warning(
                "Surfacing failed for %s/%s, using compressed response",
                server,
                tool,
                exc_info=True,
            )
            return text

    async def _apply_surfacing_on_progressive(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        text: str,
        *,
        trace_id: str | None = None,
        context_query: str | None = None,
        cfg_snap: ProxyConfig,
    ) -> tuple[str, bool | None, str | None]:
        """Surface on a progressive first-chunk when the formatter mode keeps
        the ``PROGRESSIVE_FOOTER_TOKEN`` concat invariant intact.

        Returns ``(text, ok, error)``:

        - ``ok=None`` — engine missing/disabled, or legacy delivery with
          ``injection_mode == "prepend"`` which would shift read offsets.
        - ``ok=True`` — surfacing injected successfully.
        - ``ok=False`` — surfacing raised; ``error`` carries the exception
          class name. The call still returns the compressed response.

        Structured delivery returns only the separate supplement text; its
        source envelope stays unchanged and supports every injection mode.
        Legacy ``"prepend"`` users keep pre-F6 behavior. See
        ``tests/test_progressive.py::TestProgressiveContentIntegrity::
        test_concat_invariant_under_surfacing`` for the empirical proof of
        which modes are safe.
        """
        structured = isinstance(text, DeliveryText) and delivery_format() == "structured"
        if structured:
            # The envelope remains in comp.compressed. Surface only the separate
            # supplement, while retaining the same tri-state outcome handling.
            text = ""
        if self._surfacing_engine is None:
            return text, None, None
        if not self._surfacing_enabled_for(server, cfg_snap=cfg_snap):
            self._record_surfacing_skip(tool, "upstream_disabled")
            return text, None, None
        if not structured and self._surfacing_engine.injection_mode == "prepend":
            if not self._warned_prepend_on_progressive:
                logger.warning(
                    "Progressive surfacing skipped: injection_mode='prepend' "
                    "would shift offsets for stm_proxy_read_more. Set "
                    "injection_mode to 'append' or 'section' to enable it."
                )
                self._warned_prepend_on_progressive = True
            # #348: counter so ``stm_surfacing_stats`` reflects the skip
            # instead of operators relying on the one-shot WARNING above.
            obs = self._surfacing_engine.observability
            if obs is not None:
                obs.record_skip(tool, "progressive_mode_conflict")
            return text, None, None
        try:
            source_response_chars = arguments.get("_stm_source_response_chars")
            surface_arguments = {
                k: v for k, v in arguments.items() if k != "_stm_source_response_chars"
            }
            if (
                "source_response_chars"
                in inspect.signature(self._surfacing_engine.surface).parameters
            ):
                surfaced = await self._surfacing_engine.surface(
                    server=server,
                    tool=tool,
                    arguments=surface_arguments,
                    response_text=text,
                    trace_id=trace_id,
                    context_query=context_query,
                    source_response_chars=source_response_chars,
                )
            else:
                surfaced = await self._surfacing_engine.surface(
                    server=server,
                    tool=tool,
                    arguments=surface_arguments,
                    response_text=text,
                    trace_id=trace_id,
                    context_query=context_query,
                )
            return surfaced, True, None
        except Exception as exc:
            logger.warning(
                "Surfacing failed for %s/%s on progressive path, using compressed response",
                server,
                tool,
                exc_info=True,
            )
            return text, False, type(exc).__name__

    async def _apply_hybrid(
        self,
        text: str,
        max_chars: int,
        hybrid_cfg: HybridConfig | None,
        sel_cfg: SelectiveConfig | None,
        *,
        server: str,
        tool: str,
        context_query: str | None = None,
        cfg_snap: ProxyConfig,
    ) -> str:
        cfg = hybrid_cfg or HybridConfig()
        async with bounded_lock(
            self._selective_lock,
            timeout=cfg_snap.lock_timeout_seconds,
            name="selective_lock",
        ):
            # Same rules as the SELECTIVE branch, decided in the same place and
            # for the same reason: the TOC tail writes through the same view.
            owner, sel_compressor = self._decide_selective(server, tool, sel_cfg, cfg_snap)
            compressor = HybridCompressor(
                head_chars=cfg.head_chars,
                tail_mode=cfg.tail_mode,
                min_toc_budget=cfg.min_toc_budget,
                min_head_chars=cfg.min_head_chars,
                head_ratio=cfg.head_ratio,
                selective_compressor=sel_compressor,
            )
            # Pin the owner before the lock drops — same stop()/close race as
            # the SELECTIVE branch. The scorer gate reads the view's scorer
            # (HybridCompressor has no scorer of its own; its truncate tail
            # mode is query-blind).
            owner.begin_use()
        return await self._compress_maybe_offthread(
            compressor,
            text,
            max_chars=max_chars,
            context_query=context_query,
            scorer=getattr(sel_compressor, "_scorer", None),
            release=owner.end_use,
        )

    async def _auto_index_response(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        text: str,
        agent_summary: str,
        compression_strategy: str | None = None,
        original_chars: int | None = None,
        compressed_chars: int | None = None,
        context_query: str | None = None,
        *,
        cfg_snap: ProxyConfig,
    ) -> AutoIndexOutcome:
        if self._index_engine is None:
            raise RuntimeError("index_engine not available")
        return await auto_index_response(
            index_engine=self._index_engine,
            ai_cfg=cfg_snap.auto_index,
            server=server,
            tool=tool,
            arguments=arguments,
            text=text,
            agent_summary=agent_summary,
            compression_strategy=compression_strategy,
            original_chars=original_chars,
            compressed_chars=compressed_chars,
            context_query=context_query,
            observability=self.index_observability,
        )

    async def _get_extractor(self, *, cfg_snap: ProxyConfig) -> FactExtractor:
        """The cached ``FactExtractor``, rebuilt when ``extraction`` changes.

        Split by LIFETIME, the rule this class applies throughout: the lock
        timeout is a decision scoped to THIS acquisition, so it rides the
        request snapshot; the extractor outlives every request, so both the
        rebuild predicate and the construction read LIVE config. Pinning it to
        a snapshot captured before the upstream call would freeze the PRE-edit
        generation whenever a reload lands mid-call, trading one call's
        internal consistency for a staler singleton.

        That live read happens INSIDE the lock, which is why this needs none of
        ``_relevance_scorer_for``'s stale-pin guard: every rebuild decision
        therefore sees a generation at or after the one the previous rebuild
        used, so a caller cannot stamp the shared slot backward. Reading live
        before the lock would reintroduce exactly that race.

        Build before publish, close after releasing: a construction failure
        leaves the working instance installed, open, and stamped with its own
        cfg, so the next call retries instead of fast-pathing onto a broken
        state (#890). The superseded close drains in-flight LLM calls, so it is
        awaited OUTSIDE the lock — inside, that drain would hold the lock for
        as long as the in-flight calls run, so any concurrent caller whose
        ``lock_timeout_seconds`` is shorter than the drain would fail rather
        than take the replacement that is already published. The task that
        triggers the rebuild absorbs that wait; with ``extraction.background=
        True`` (the default) it is a background task rather than the response
        path. A caller still holding the old reference keeps working: its gate
        is closed, so ``extract()`` takes the local heuristic (#867).

        Because the drain runs unlocked, a SECOND rebuild can retire the
        instance this call published while this call is still draining the
        first — so the return value is re-read from the slot afterwards rather
        than handed back from the local capture. That narrows the window but
        does not close it: without a lease, any reference can be retired the
        moment its holder stops looking, which is exactly the case the gate's
        heuristic fallback covers.

        ``stop()`` sets ``_background_closed`` before taking the same lock, so
        from the moment teardown begins the slot belongs to it: a rebuild that
        takes the lock while the flag is set publishes nothing. It serves the
        installed instance while there still is one, and raises
        :class:`ManagerStoppingError` once teardown has cleared it. Building a
        replacement there instead would produce an object no teardown pass is
        guaranteed to close — ``stop()`` may already have made its last one —
        and the caller turns the refusal into a recorded per-stage failure.

        Every holder of this lock — teardown included — does only synchronous
        work under it, so no caller ever waits on it across an await and a
        timeout here means what it says. Teardown detaches the installed
        instance into the retirement set and drains it after releasing.
        """
        old: FactExtractor | None = None
        published = False
        async with bounded_lock(
            self._extractor_lock,
            timeout=cfg_snap.lock_timeout_seconds,
            name="extractor_lock",
        ):
            # One loader read: the property stats the config file per access,
            # and the predicate must judge the same generation it builds from.
            ext_live = self._config.extraction
            installed = self._extractor
            if installed is not None and self._extractor_cfg == ext_live:
                current = installed
            elif self._background_closed:
                # Teardown owns the slot: an instance published here is one
                # stop() has already walked past, and the config it would track
                # stops mattering the moment teardown finishes. A stale
                # installed instance is still served — its gate sends the work
                # to the local heuristic — but once teardown has cleared the
                # slot there is nothing to hand back. Building one anyway is
                # what this refuses: no pass would be guaranteed to close it,
                # since stop() may already have made its last one.
                if installed is None:
                    raise ManagerStoppingError(
                        "proxy manager is stopping; no fact extractor is available"
                    )
                current = installed
            else:
                replacement = FactExtractor(ext_live)
                old = self._extractor
                self._extractor = replacement
                self._extractor_cfg = ext_live
                if old is not None:
                    self._retiring_extractors.add(old)
                current = replacement
                published = True
        if published and self._retiring_extractors:
            # Retries the whole retiring set, not just this call's own
            # displaced instance: a close that failed or was cancelled has no
            # other retry point before stop(), so without this the set — and
            # the transports it holds open — would grow one entry per rebuild.
            # Gated on publication rather than on displacing something, since a
            # COLD publication after a stop() (slot None, set non-empty) is the
            # case where a failed teardown close has been waiting longest.
            await self._close_retiring_extractors()
            # Re-read: another rebuild may have retired ``current`` while this
            # task was draining, and handing back a closed instance would send
            # the caller to the heuristic for a reason it cannot see.
            current = self._extractor or current
        return current

    async def _close_retiring_extractors(self) -> None:
        """Close every extractor awaiting teardown, dropping the ones that make it.

        A failure keeps its entry: the set is the manager's only remaining
        reference to that instance, so discarding it wholesale would strand an
        open transport with nothing left to retry it. The next rebuild — or
        ``stop()`` — tries again.

        Both the rebuild path and ``stop()`` call this, so two passes can
        overlap, and neither may await ``close()`` on an instance the other is
        already tearing down. A claim says so in ``_retiring_inflight`` and
        LEAVES THE ENTRY IN THE SET; an entry is dropped only by the close that
        succeeds. Claiming by removal instead — the shape this replaced — made
        the entry invisible to every other pass for the length of a close,
        including ``stop()``'s, so a ``stop()`` landing in that window walked
        past it and its late hand-back had no retry point left (#904).

        Keeping it in the set is necessary but not sufficient, because a pass
        that finds an entry claimed cannot close it — it can only skip. Drains
        run on triggers (a publication, or ``stop()``), and the trigger is spent
        whether or not an attempt was possible, so a skip RECORDS a retry
        request. Before returning, a pass honours the requests whose claims have
        since been released, which is normally the pass that just failed its own
        close — it gives the entry the attempt its trigger paid for instead of
        leaving the failure to land after every trigger that would have retried
        it (#904).

        The catch-up makes at most ONE attempt per instance, so a pass does not
        chase a request that keeps being re-recorded; with instances arriving
        continuously the loop can still keep finding new ones, which is the same
        bound the main loop has. Two cases are deliberately left owed to the
        next trigger: a request recorded while this pass was already retrying
        that same instance, and any request outstanding when the task holding
        the claim is CANCELLED, since a cancelled task cannot go on to honour
        it — the entry keeps both its owner and its request there.

        Each state transition is synchronous, so no other task observes a
        half-applied claim.
        """
        for retiring in list(self._retiring_extractors):
            if retiring in self._retiring_inflight:
                # Claimed by an overlapping pass. Record the attempt this pass
                # could not make: the claim may still FAIL, and that failure
                # lands after every trigger that would have retried it (#904).
                self._retiring_retry_requested.add(retiring)
                continue
            if retiring not in self._retiring_extractors:
                continue  # dropped by an overlapping pass that closed it
            await self._attempt_retiring_close(retiring)
        # Requests whose claim has since been released. Re-scanned rather than
        # snapshotted: a claim released while this loop awaits an earlier entry
        # becomes honourable only after that await. ``retried`` is what bounds
        # the loop — one attempt per instance — and every membership test is
        # re-done immediately before the call, with no await in between, since
        # an overlapping pass may have closed, claimed, or already honoured the
        # entry meanwhile. The request test is what keeps a stale candidate from
        # being retried a second time on this pass's behalf.
        retried: set[FactExtractor] = set()
        while True:
            pending = [
                retiring
                for retiring in self._retiring_retry_requested & self._retiring_extractors
                if retiring not in self._retiring_inflight and retiring not in retried
            ]
            if not pending:
                break
            for retiring in pending:
                retried.add(retiring)
                if retiring in self._retiring_inflight:
                    continue
                if retiring not in self._retiring_retry_requested:
                    continue  # honoured by another pass while this one awaited
                if retiring not in self._retiring_extractors:
                    self._retiring_retry_requested.discard(retiring)
                    continue
                await self._attempt_retiring_close(retiring)
        # A request outlives its instance if the entry was closed by an
        # overlapping pass — nothing owes an attempt to something already gone,
        # and holding the key here would keep a closed extractor referenced.
        self._retiring_retry_requested &= self._retiring_extractors

    async def _attempt_retiring_close(self, retiring: FactExtractor) -> None:
        """Claim ``retiring``, close it, and drop it from the set if that works.

        Callers must have checked that it is neither already claimed nor
        already gone; the check and the claim below must stay in one
        await-free window, or two passes could claim the same instance.

        An outstanding retry request is spent by the ATTEMPT, not by its
        outcome: this close satisfies whatever skip recorded it. A request
        recorded WHILE the close is in flight is a new one, and outlives this
        attempt only if it fails or is cancelled — a success drops the entry
        and every request against it, since nothing is owed to an instance that
        is closed. Cancellation restores the spent request too, as a cancelled
        attempt satisfies nothing and cannot make another.
        """
        owed = retiring in self._retiring_retry_requested
        self._retiring_retry_requested.discard(retiring)
        self._retiring_inflight.add(retiring)
        try:
            await retiring.close()
        except Exception:
            logger.debug("Failed to close retiring fact extractor", exc_info=True)
        except BaseException:
            if owed:
                self._retiring_retry_requested.add(retiring)
            raise
        else:
            self._retiring_extractors.discard(retiring)
            self._retiring_retry_requested.discard(retiring)
        finally:
            # A ``finally``, so CANCELLATION releases the claim too: it is a
            # BaseException and would otherwise unwind past an
            # ``except Exception`` leaving the entry marked in flight forever,
            # which no later pass would then ever retry.
            self._retiring_inflight.discard(retiring)

    async def _extract_and_store(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        text: str,
        *,
        context_query: str | None = None,
        cfg_snap: ProxyConfig,
    ) -> ExtractOutcome:
        """Extract facts from response and store as individual memory entries.

        Acquiring the extractor is inside the stage's failure contract, not in
        front of it. ``extract_and_store`` already turns every failure past this
        point into ``ok=False``; the lookup used to be the one step that could
        raise instead, and with a per-config rebuild (#890) it can now fail on
        any request rather than only the first. Discarding an upstream response
        that already succeeded because the extraction that follows it could not
        start is the wrong trade — this stage is an enrichment.

        Two recorded shapes: teardown refuses with ``manager_stopping`` and the
        ``shed`` outcome, mirroring what #868 records for background work
        refused at the spawn point (the same situation through the inline
        route); anything else is an ``error``, and the next request retries
        against the still-installed instance. A lock timeout is neither: it
        means a genuinely stuck holder, so it propagates.
        """
        try:
            extractor = await self._get_extractor(cfg_snap=cfg_snap)
        except ManagerStoppingError:
            logger.info("Extraction skipped for %s/%s: proxy manager is stopping", server, tool)
            self.index_observability.record_attempt(tool, "extract")
            self.index_observability.record_outcome(tool, "shed")
            return ExtractOutcome(ok=False, facts_stored=0, error="manager_stopping")
        except LockTimeoutError:
            # The one failure here that is NOT this stage's to absorb: ``_locks``
            # propagates it so a stuck holder stays visible, and ``call_tool``
            # has a LOCK_TIMEOUT classifier that only runs if it arrives.
            # Swallowing it would turn the diagnostic the lock exists for into a
            # quiet degraded outcome. Nothing holds this lock across an await,
            # so a timeout here is a real stuck holder rather than shutdown.
            raise
        except Exception as exc:
            logger.warning(
                "Extraction unavailable for %s/%s: %s",
                server,
                tool,
                exception_summary(exc),
            )
            self.index_observability.record_attempt(tool, "extract")
            self.index_observability.record_outcome(tool, "error")
            return ExtractOutcome(ok=False, facts_stored=0, error=_safe_error_text(exc))
        return await extract_and_store(
            index_engine=self._index_engine,
            extractor=extractor,
            ext_cfg=cfg_snap.extraction,
            server=server,
            tool=tool,
            arguments=arguments,
            text=text,
            context_query=context_query,
            observability=self.index_observability,
        )

    # Backward-compatible delegate
    _format_fact_md = staticmethod(format_fact_md)

    def select_chunks(
        self, key: str, sections: list[str], response_format: DeliveryFormat | None = None
    ) -> str:
        """Serve *sections* of selection *key* from whichever store holds it.

        Every open backend store is probed first (#1365). On a miss, a
        configured SQLite store not opened yet this process may still hold the
        key from before a restart (#583); ``_recover_selective_owners`` opens
        those, one generation. A store holding the key ends the search, with a
        selection, a section mismatch, or the structured error it raises.
        """

        def inactive() -> str:
            message = "Selective compression not active — no pending TOC selections."
            if response_format == "structured":
                raise DeliveryError(message, code="unavailable")
            return message

        fmt: dict[str, Any] = (
            {"response_format": response_format} if response_format is not None else {}
        )

        def observed(result: str) -> str:
            if (
                isinstance(result, DeliveryText)
                and result.read_origin is not None
                and self._progressive_reads_tracker is not None
            ):
                self._progressive_reads_tracker.record_selection(*result.read_origin)
            return result

        for owner in list(self._selective_owners.values()):
            result = owner.select_if_present(key, sections, **fmt)
            if result is not None:
                return observed(result)
        # After stop() has begun (#1128) — including the window before it
        # clears the owners — a miss opens nothing.
        if not self._stopped:
            for recovered in self._recover_selective_owners(self._config):
                try:
                    result = recovered.select_if_present(key, sections, **fmt)
                except DeliveryError:
                    # The store holds the key; the selection itself was refused.
                    raise
                except Exception:
                    # e.g. a corrupt row: do not keep a reader open on a store
                    # this call just opened for nothing.
                    self._drop_selective_owner(recovered)
                    raise
                if result is not None:
                    return observed(result)
        if not self._selective_owners:
            return inactive()
        return f"Selection key '{key}' not found or expired."

    def _open_progressive_adapter(self, sel_cfg: SelectiveConfig | None) -> ProgressiveStoreAdapter:
        """Build (do NOT cache) a ProgressiveStoreAdapter for *sel_cfg* —
        SQLite-backed when configured, else in-memory. Only
        ``_get_progressive_store`` calls it; that is where caching happens."""
        store: PendingStore
        if sel_cfg is not None and sel_cfg.pending_store == "sqlite":
            from memtomem_stm.proxy.pending_store import SQLitePendingStore

            sqlite_store = SQLitePendingStore(sel_cfg.pending_store_path.expanduser())
            sqlite_store.initialize()
            store = sqlite_store
        else:
            from memtomem_stm.proxy.pending_store import InMemoryPendingStore

            store = InMemoryPendingStore()
        return ProgressiveStoreAdapter(store)

    def _get_progressive_store(
        self, sel_cfg: SelectiveConfig | None = None
    ) -> ProgressiveStoreAdapter:
        """The progressive store for *sel_cfg*'s backend, opened on first use.

        ``None`` is the in-memory default, never "whatever is cached" (#1362):
        each backend has its own store, so a publication on one backend can
        neither write into another's file nor close the store holding another
        backend's keys. A failed open raises and caches nothing.
        """
        backend = _pending_backend_key(sel_cfg)
        adapter = self._progressive_stores.get(backend)
        if adapter is None:
            adapter = self._open_progressive_adapter(sel_cfg)
            self._progressive_stores[backend] = adapter
        return adapter

    def _recover_progressive_stores(self, cfg: ProxyConfig) -> list[ProgressiveStoreAdapter]:
        """Open (and cache) every configured SQLite store not opened yet.

        A key persisted before a restart (#583) can only be in one of these,
        and the stores already open were probed before this runs. Opening all
        of them, rather than guessing which one holds the key, lets the caller
        look past a store holding an expired copy, and leaves nothing to reopen
        on the next miss. A store that fails to open is logged and skipped;
        nothing is cached for it, so a later call retries. The candidates come
        from *cfg*, one generation.
        """
        opened: list[ProgressiveStoreAdapter] = []
        for sel in self._distinct_sqlite_selective_cfgs(cfg):
            if _pending_backend_key(sel) in self._progressive_stores:
                continue
            try:
                opened.append(self._get_progressive_store(sel))
            except Exception:
                logger.warning(
                    "Could not open the configured SQLite pending store %s for read_more recovery",
                    sel.pending_store_path,
                    exc_info=True,
                )
        return opened

    def _drop_progressive_store(self, adapter: ProgressiveStoreAdapter) -> None:
        """Forget and close *adapter*; it holds no key anyone was handed."""
        for backend, cached in list(self._progressive_stores.items()):
            if cached is adapter:
                del self._progressive_stores[backend]
        try:
            adapter.close()
        except Exception:
            logger.debug("Failed to close progressive store", exc_info=True)

    def _apply_progressive(
        self,
        text: str,
        cfg: ProgressiveConfig,
        server: str,
        tool: str,
        sel_cfg: SelectiveConfig | None = None,
        *,
        trace_id: str | None = None,
        cfg_snap: ProxyConfig,
    ) -> str:
        # The key minted below lands in the store of the NEWEST generation's
        # backend (``_publication_pair``): a superseded pin still naming a
        # SQLite file that a reload removed must not keep writing into it.
        # Decision and fill are one synchronous run — no await between them —
        # so nothing can move the generation in between.
        structured = delivery_format() == "structured"
        key = uuid.uuid4().hex[:16]
        resp = ProgressiveResponse(
            content=text,
            total_chars=len(text),
            total_lines=text.count("\n") + 1 if structured else 0,
            content_type=ProgressiveChunker.detect_content_type(text) if structured else "text",
            structure_hint=ProgressiveChunker.structure_hint(text)
            if structured and cfg.include_structure_hint
            else "",
            created_at=_time.monotonic(),
            ttl_seconds=cfg.ttl_seconds,
            server=server,
            tool=tool,
            trace_id=trace_id,
            chunk_size=cfg.chunk_size,
            include_structure_hint=cfg.include_structure_hint,
            delivery_format=delivery_format(),
            delivery_budget=continuation_budget(),
            text_block=text_block_metadata(),
        )
        descriptor = None
        if delivery_format() == "structured":
            descriptor = fit_progressive(
                text,
                key=key,
                offset=0,
                limit=cfg.chunk_size,
                source_format=resp.content_type,
                ttl=cfg.ttl_seconds,
                budget=delivery_budget(),
                owned=False,
            )
            if descriptor["payload"]["has_more"]:
                require_progressive_continuation(
                    text,
                    key=key,
                    source_format=resp.content_type,
                    ttl=cfg.ttl_seconds,
                    budget=max(1, resp.delivery_budget - text_block_overhead(resp.text_block)),
                )
        pin_is_live = self._pin_is_live_generation(cfg_snap)
        _publish_cfg, publish_sel = self._publication_pair(server, tool, sel_cfg, cfg_snap)
        store = self._get_progressive_store(publish_sel)
        # A refusal (#1148) must leave the store as it was, so neither check may
        # follow the eviction. This is the response side, which the row's JSON
        # escaping can hide (a quoted label inside the content is written with
        # escaped quotes); the adapter has the store check the row itself
        # before it runs ``evict`` below.
        if store.persists_to_disk and (
            payload_has_credentials(text) or text_block_has_credentials(resp.text_block)
        ):
            raise SensitivePayloadNotStored(
                "credential-bearing response not written to the persistent pending store"
            )

        def evict() -> None:
            # Eviction is STORE-WIDE, so it must never run on a superseded
            # policy: a stale pin carrying a smaller ``max_stored`` would delete keys
            # the CURRENT generation just handed to its clients. The pinned
            # config still describes this response's own chunking below —
            # that part is scoped to this call and rides the snapshot.
            store.evict(cfg.ttl_seconds, cfg.max_stored)

        store.put(key, resp, before_write=evict if pin_is_live else None)

        chunker = ProgressiveChunker(
            chunk_size=cfg.chunk_size,
            include_hint=cfg.include_structure_hint,
            heading_index=resp.heading_index,
        )
        first = chunker.first_chunk_result(text, key, ttl_seconds=cfg.ttl_seconds)
        if self._progressive_reads_tracker is not None:
            # The chunker reports the payload length directly; parsing the
            # rendered text would miscount content containing the footer token.
            self._progressive_reads_tracker.record_initial(
                key=key,
                trace_id=trace_id,
                server=server,
                tool=tool,
                initial_chars=len(descriptor["payload"]["content"])
                if descriptor
                else first.payload_chars,
                total_chars=len(text),
            )
        if descriptor is None:
            descriptor = progressive_envelope(
                text,
                key=key,
                offset=0,
                end=first.payload_chars,
                source_format=resp.content_type,
                ttl=cfg.ttl_seconds,
            )
        return DeliveryText(
            delivery_json(descriptor) if delivery_format() == "structured" else first.text,
            descriptor,
        )

    def read_more(
        self,
        key: str,
        offset: int,
        limit: int | None = None,
        response_format: DeliveryFormat | None = None,
    ) -> str:
        """Return next chunk from a progressive delivery response.

        Wrapped in a ``proxy_call_read_more`` span (when Langfuse is
        configured) so that the revisit is filterable in the Langfuse UI
        as a cohort with the original ``proxy_call``. Correlation is
        metadata-tag based (both spans carry the same ``trace_id``
        attribute), not trace-tree merging — the two MCP turns run in
        separate OTel contexts, so this span is always a root. Other
        ``stm_proxy_*`` tools lack spans because they are local reads;
        ``read_more`` is the exception because it is a revisit of a prior
        upstream call and otherwise loses its link to the originating
        trace_id.
        """
        # Every open store is probed first. On a miss, a configured SQLite store
        # not opened yet this process may still hold the key from before a
        # restart (#583); ``_recover_progressive_stores`` opens those.
        invalid = (
            "offset must be >= 0"
            if offset < 0
            else "limit must be >= 1"
            if limit is not None and limit < 1
            else None
        )

        def invalid_result(mode: DeliveryFormat) -> str:
            if mode == "structured":
                raise DeliveryError(str(invalid), code="invalid_request")
            return f"Error: {invalid}"

        if invalid and response_format is not None:
            return invalid_result(response_format)
        missing = (
            f"Error: {invalid}"
            if invalid
            else f"Progressive delivery key '{key}' not found or expired."
        )
        renew = invalid is None
        fmt: dict[str, Any] = (
            {"response_format": response_format} if response_format is not None else {}
        )
        resp = None
        for candidate in list(self._progressive_stores.values()):
            resp = candidate.get(key, renew=renew, **fmt)
            if resp is not None:
                break
        # After stop() has begun (#1128) — including the window before it
        # clears the stores — a miss opens nothing.
        if resp is None and not self._stopped:
            for recovered in self._recover_progressive_stores(self._config):
                try:
                    resp = recovered.get(key, renew=renew, **fmt)
                except Exception:
                    # e.g. unknown delivery metadata: do not keep a reader open
                    # on a store this call just opened for nothing.
                    self._drop_progressive_store(recovered)
                    raise
                if resp is not None:
                    break
        if resp is None:
            return missing
        if invalid:
            return invalid_result(resp.delivery_format)
        with traced(
            "proxy_call_read_more",
            metadata={
                "server": resp.server,
                "tool": resp.tool,
                "trace_id": resp.trace_id,
                "key": key,
            },
        ):
            # A read at or past the end serves no upstream text, so it repeats no
            # upstream metadata, in either format.
            text_block = resp.text_block if offset < len(resp.content) else None
            if getattr(resp, "delivery_format", "legacy") == "structured":
                descriptor = fit_progressive(
                    resp.content,
                    key=key,
                    offset=min(offset, len(resp.content)),
                    limit=limit or resp.chunk_size,
                    source_format=resp.content_type,
                    ttl=resp.ttl_seconds,
                    # Each frame repeats the text block's metadata (#1529).
                    budget=max(1, resp.delivery_budget - text_block_overhead(text_block)),
                    owned=True,
                )
                chars = len(descriptor["payload"]["content"])
                if self._progressive_reads_tracker is not None and chars:
                    self._progressive_reads_tracker.record_follow_up(
                        key=key,
                        trace_id=resp.trace_id,
                        server=resp.server,
                        tool=resp.tool,
                        offset=offset,
                        chars=chars,
                        total_chars=resp.total_chars,
                    )
                response = DeliveryText(delivery_json(descriptor), descriptor)
                response.response_format = "structured"
                if self._progressive_reads_tracker is not None and chars:
                    wire_result = apply_text_block(delivery_result(descriptor), text_block)
                    self._progressive_reads_tracker.record_wire(
                        key,
                        len(wire_json(wire_result).encode("utf-8")),
                        initial=False,
                        offset=offset,
                    )
                return with_text_block(response, text_block)
            # Continue with the chunking the first chunk used (persisted on
            # the ProgressiveResponse) — an explicit ``limit`` from the agent
            # still wins. Hardcoding ``4000`` here made follow-ups diverge
            # from a tuned ``progressive.chunk_size`` / hint preference.
            chunk_size = limit or resp.chunk_size
            chunker = ProgressiveChunker(
                chunk_size=chunk_size,
                include_hint=resp.include_structure_hint,
                heading_index=resp.heading_index,
            )
            output = chunker.read_chunk_result(
                resp.content, offset, limit, key=key, ttl_seconds=resp.ttl_seconds
            )
            # Skip telemetry when ``read_chunk`` short-circuits with the
            # ``(no more content)`` sentinel (offset >= len(content)) —
            # that response delivers no payload, so logging it would
            # inflate ``follow_up_rate`` with calls that served zero new
            # bytes and push ``avg_chars_served`` above ``total_chars``.
            if self._progressive_reads_tracker is not None and output.payload_chars > 0:
                self._progressive_reads_tracker.record_follow_up(
                    key=key,
                    trace_id=resp.trace_id,
                    server=resp.server,
                    tool=resp.tool,
                    offset=offset,
                    chars=output.payload_chars,
                    total_chars=resp.total_chars,
                )
            if self._progressive_reads_tracker is not None and output.payload_chars > 0:
                from mcp.types import CallToolResult, TextContent

                wire = apply_text_block(
                    CallToolResult(
                        content=[TextContent(type="text", text=output.text)],
                        structured_content={"result": output.text},
                    ),
                    text_block,
                )
                try:
                    wire_bytes = len(wire_json(wire).encode("utf-8"))
                except (ValueError, TypeError):
                    wire_bytes = None
                if wire_bytes is not None:
                    self._progressive_reads_tracker.record_wire(
                        key, wire_bytes, initial=False, offset=offset
                    )
            return with_text_block(output.text, text_block)

    def get_upstream_health(self) -> dict[str, dict]:
        """Return per-server health: connection status, tool counts.

        ``tools`` counts the DISCOVERED catalogue (everything the upstream
        listed whose name matches the MCP tool-name grammar — #465 removed the
        connect-time exposure skip, and only the grammar check of #1090 sits in
        front of ``conn.tools``); ``nonconforming_tools`` counts the listed
        tools that check refused, so the full listing is ``tools +
        nonconforming_tools``. ``advertised_tools`` counts how many of ``tools``
        are exposed, so operators can tell a withheld tool from a missing one. It
        reflects the most recent ``get_proxy_tools()`` pass — in the server that
        is startup registration, plus any re-advertisement a catalogue change
        triggered (#917), so both counts move together instead of ``tools``
        tracking a live catalogue while ``advertised_tools`` describes the one
        that existed at startup — narrowed to the names registration actually
        took (#908), so a tool the registration layer declined reads as
        withheld rather than as advertised.

        A configured server that FAILED to connect at startup (#580) has no
        ``_connections`` entry, so it is reported here from ``_failed_servers``
        with ``connected: False`` and an ``error`` summary — making the
        existing ``DISCONNECTED`` rendering reachable instead of the server
        vanishing from health entirely.
        """
        health: dict[str, dict] = {}
        for name, conn in self._connections.items():
            health[name] = {
                "connected": conn.session is not None,
                "tools": len(conn.tools),
                "nonconforming_tools": conn.nonconforming_tools,
                "advertised_tools": sum(
                    1 for info in self._advertised_infos if info.server == name
                ),
            }
            # Per-upstream breaker (#608) — pure reads (#600). Absent when
            # the breaker is disabled (circuit_max_failures=0), so renderers
            # can distinguish "disabled" from "closed".
            if conn.breaker is not None:
                health[name]["circuit_state"] = conn.breaker.state
                health[name]["circuit_failures"] = conn.breaker.failure_count
                health[name]["circuit_reset_in"] = conn.breaker.time_until_reset
        for name, error in self._failed_servers.items():
            # A server can't be both connected and in the failed map (the
            # success path pops it), but guard against a stale entry anyway.
            if name in health:
                continue
            health[name] = {
                "connected": False,
                "tools": 0,
                "nonconforming_tools": 0,
                "advertised_tools": 0,
                "error": error,
            }
        return health

    def get_toolgraph_status(self) -> dict[str, Any] | None:
        """External tool-graph eligibility provider status (#465), or ``None``
        when the block is disabled.

        Surfaces the once-per-startup consult outcome so an operator can
        confirm whether external enforcement is actually ACTIVE this session.
        This is load-bearing, not cosmetic: a failure that resolved to ``open``
        silently skips the rule family, and a one-time ``on_*: open`` must
        never become an unnoticed permanent enforcement blind spot. ``degraded``
        means the family was skipped (advertising per STM-native rules only);
        ``withholding_all`` means a ``closed`` knob withheld every tool;
        otherwise the consult succeeded and ``external_reject_count`` reflects
        the per-candidate verdicts in force. ``risk_penalty_count`` is the
        number of candidates the graph assigned a positive ``risk_score`` that
        STM mapped to a relevance demotion (#493) — ranking telemetry only,
        ``0`` when ``risk_penalty_scale`` is ``0`` or the enrichment degraded.
        ``graph_facts_count`` is how many candidates carry a recorded
        ``rank_features`` row (#469); it is the only way to tell an enrichment
        that ran and found everything clean from one that never ran, which
        ``risk_penalty_count`` alone renders identically as ``0``.
        """
        if not self._config.toolgraph.enabled:
            return None
        status: dict[str, Any] = {
            "enabled": True,
            "degraded": self._toolgraph_degraded,
            "degraded_reason": self._toolgraph_degraded_reason,
            "withholding_all": self._toolgraph_withhold_all,
            "graph_generation": self._graph_generation,
            "from_cache": self._toolgraph_from_cache,
            "external_reject_count": len(self._toolgraph_external_rejects),
            "risk_penalty_count": len(self._toolgraph_risk_penalties),
            "graph_facts_count": len(self._toolgraph_graph_facts),
        }
        if self._config.toolgraph.source == "bundle":
            status.update(
                {
                    "source": "bundle",
                    "graph_instance_id": self._graph_instance_id,
                    "bundle_digest": self._toolgraph_bundle_digest,
                    "would_block_calls": self._toolgraph_would_block_calls,
                    "using_last_known_good": (
                        self._toolgraph_degraded
                        and self._toolgraph_policy_snapshot is not None
                        and self._toolgraph_withhold_all is None
                    ),
                    # STM-computed binding outcome only — a producer-declared
                    # DRIFTED/UNMAPPED verdict shares the final reject code but
                    # is NOT a contract mismatch, so it must not inflate these.
                    "bind_stats": dict(self._toolgraph_bind_stats),
                    "all_bind_failure": self._toolgraph_all_fail_cause,
                }
            )
        return status

    async def _on_cache_hit(
        self,
        cached: str,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        trace_id: str,
        *,
        cfg_snap: ProxyConfig,
    ) -> str | CallToolResult:
        """Shared hit path: record metric, trace span, re-apply surfacing.

        Called from both the stampede guard's fast-path check and its
        post-lock double-check so concurrent duplicate requests return
        through the same hit pipeline as a single call would.
        """
        # Counted before the await, so a hit cancelled while surfacing still
        # counts; what surfacing added is credited to the same bucket after it.
        hit_bucket = self.tracker.record_cache_hit(chars=len(cached), server=server, tool=tool)
        context_query = arguments.get("_context_query") if arguments else None
        with traced("proxy_call_cache_hit", metadata={"server": server, "tool": tool}):
            surfaced = await self._apply_surfacing(
                server,
                tool,
                {
                    **arguments,
                    "_stm_source_response_chars": getattr(
                        cached, "source_response_chars", len(cached)
                    ),
                },
                cached,
                trace_id=trace_id,
                context_query=context_query if isinstance(context_query, str) else None,
                cfg_snap=cfg_snap,
            )
            self.tracker.record_cache_hit_surfacing(hit_bucket, added_chars(surfaced, cached))
            structured_content = getattr(cached, "structured_content", None)
            result_meta = getattr(cached, "meta", None)
            block_metadata = getattr(cached, "text_block_metadata", None)
            if structured_content is not None or result_meta is not None or block_metadata:
                from mcp.types import TextContent

                template = TextContent.model_validate(
                    {**(block_metadata or {}), "type": "text", "text": ""}
                )
                return mcp_types.CallToolResult(
                    content=_text_blocks_for(template, surfaced, surfaced, cached),
                    structured_content=structured_content,
                    _meta=result_meta,
                )
            return _plain_text(surfaced)

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        trace_id: str | None = None,
    ) -> str | list | CallToolResult:
        """Forward a tool call to upstream, compress, surface, and return.

        Return shape: ``str`` (text-only response, or a cache hit), ``list``
        of content blocks (mixed/non-text response), or a full
        ``CallToolResult`` when the upstream result carries envelope fields
        (``structuredContent`` / result-level ``_meta``) that a bare
        text/list return would drop.

        Wraps the entire call pipeline in a tracing span for whichever
        consumers are configured (Langfuse, OTLP export, or both). The span
        carries ``server``, ``tool``, and ``trace_id`` metadata so it can be
        correlated with the matching row in ``proxy_metrics.db``. When no
        consumer produced a leg, ``traced()`` returns ``nullcontext()`` and
        the wrapper is a no-op — no perf cost, no behavior change for users
        who don't opt in.

        ``trace_id`` is keyword-only and defaults to a fresh
        ``uuid.uuid4().hex[:16]``. Callers (e.g. the bench_qa harness) may
        pass a deterministic value so two runs produce identical
        ``proxy_metrics``/``surfacing_events`` rows under the same trace,
        enabling determinism diffs across runs.
        """
        if server not in self._connections:
            unknown = KeyError(f"Unknown upstream server: '{server}'")
            _mark_safe_upstream_error(unknown, f"KeyError: Unknown upstream server: '{server}'")
            raise unknown
        # ONE config snapshot for the whole request PIPELINE (#871).
        # ``self._config`` is a property over the hot-reload loader, so each
        # textual read is a ``stat()`` — and worse, two reads can land on
        # either side of a reload. Pinning here (rather than inside
        # ``_call_tool_guarded``) puts the ranker, the cache key, and every
        # pipeline stage on one reload generation, so the fast-path get key
        # cannot split from the stampede-lock key. Hot reload still lands — at
        # the next request boundary.
        #
        # Toolgraph enforcement below is deliberately NOT on this snapshot: it
        # reads live config, because its verdict has to agree with withhold
        # state the reject path derives from live config.
        cfg_snap = self._config
        # Bundle enforcement is deliberately before selection telemetry,
        # response-cache lookup, and upstream dispatch. A stale cached result
        # can never bypass a newly published denial.
        self._enforce_toolgraph_call_policy(server, tool)
        if trace_id is None:
            trace_id = uuid.uuid4().hex[:16]
        # Selection telemetry (#467): the prefixed name shares the
        # ``candidate_tools`` vocabulary, so replay tooling can match the
        # selected tool against the advertised set verbatim. Connect-time
        # snapshot on purpose — ``prefix`` is restart-only, like the
        # advertisement it must match.
        # The same read pins the name and connection the #1756 rewrite checks
        # at assembly (#1766): before the first await, since a restart can
        # land while the call waits on the cache lock or a pipeline stage.
        dispatch_conn = self._connections[server]
        selected_tool = f"{dispatch_conn.config.prefix}__{tool}"
        dispatch_pin = _SdkRewritePin(conn=dispatch_conn, name=selected_tool)
        candidate_features, ranker_version = self._rank_candidates(arguments, cfg_snap=cfg_snap)
        selection_id = self._log_selection(
            server, selected_tool, arguments, trace_id, candidate_features, ranker_version
        )
        started = _time.perf_counter()
        with traced(
            "proxy_call",
            metadata={"server": server, "tool": tool, "trace_id": trace_id},
        ):
            try:
                result, cache_hit = await self._call_tool_guarded(
                    server,
                    tool,
                    arguments,
                    trace_id=trace_id,
                    cfg_snap=cfg_snap,
                    dispatch_pin=dispatch_pin,
                )
            except Exception as exc:
                # Upstream/transport/timeout/protocol errors are already
                # recorded inside _call_tool_inner via record_error(); a raise
                # that escapes to here means a CLEAN/COMPRESS/SURFACE/INDEX
                # stage threw after the upstream call had already returned.
                # Without this guard the metrics row was silently skipped,
                # leaving operators blind to in-pipeline failures.
                if not getattr(exc, "_stm_metrics_recorded", False):
                    # LockTimeoutError (#208) is a subclass of asyncio.TimeoutError
                    # but distinct from upstream TIMEOUT (#206) — an internal
                    # lock hang indicates a bug, not a slow dependency.
                    pipeline_category = (
                        ErrorCategory.LOCK_TIMEOUT
                        if isinstance(exc, LockTimeoutError)
                        else ErrorCategory.INTERNAL_ERROR
                    )
                    try:
                        self.tracker.record_error(
                            CallMetrics(
                                server=server,
                                tool=tool,
                                original_chars=0,
                                compressed_chars=0,
                                trace_id=trace_id,
                                # ``record_error`` persists this object as-is;
                                # without the flag the row reads as a success
                                # to every store reader (#1045).
                                is_error=True,
                                error_category=pipeline_category,
                                # LOCK_TIMEOUT bubbles out of ``bounded_lock``
                                # before the per-stage ``index_error`` /
                                # ``extract_error`` / ``surface_error`` columns
                                # get populated, so without this the row is
                                # all-NULL across diagnostic text — same gap
                                # the rest of #253 closes for upstream errors.
                                error_message=_safe_error_text(exc),
                            )
                        )
                    except Exception:
                        logger.debug(
                            "Failed to record %s metrics row",
                            pipeline_category.value,
                            exc_info=True,
                        )
                self._log_execution(
                    selection_id,
                    server,
                    selected_tool,
                    trace_id,
                    started,
                    ok=False,
                    error_type=type(exc).__name__,
                    ranker_version=ranker_version,
                )
                raise
            self._log_execution(
                selection_id,
                server,
                selected_tool,
                trace_id,
                started,
                ok=not (isinstance(result, mcp_types.CallToolResult) and result.is_error is True),
                error_type=(
                    "UpstreamToolError"
                    if isinstance(result, mcp_types.CallToolResult) and result.is_error is True
                    else None
                ),
                ranker_version=ranker_version,
                cache_hit=cache_hit,
            )
            return result

    def _rank_candidates(
        self, arguments: dict[str, Any], *, cfg_snap: ProxyConfig
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Tool-relevance ranking for one call (#466 v0) — telemetry input only.

        Returns ``(candidate_features, ranker_version)`` for the selection
        event, or ``(None, None)`` when ranking did not run: telemetry off,
        ranking disabled, nothing advertised yet, no query signal in the
        call, or the ranker failed — the event then keeps the
        unranked-baseline ``ranker_version`` so replay can split cohorts.
        Runs before the sink's sampling decision, so a sampled-out call
        wastes one cheap BM25 pass rather than leaking the sampling
        decision out of the sink.
        """
        if self._selection_log is None:
            return None, None
        trc = cfg_snap.tool_relevance
        if not trc.enabled or not self._advertised_infos:
            return None, None
        try:
            derived = derive_query(arguments)
            if derived is None:
                return None, None
            query, source = derived
            penalties = self._advertised_risk_penalties
            penalty_sources = self._advertised_risk_penalty_sources
            ranker = make_ranker(trc.ranker, top_n=trc.top_n)
            ranked = ranker.rank(
                query,
                self._advertised_infos,
                penalties,
                penalty_sources,
                self._advertised_graph_facts,
            )
            if not ranked:
                return None, None
            # The implementation owns its cohort stamp: the scoring function
            # (and so the cohort) can change with the penalty maps.
            version = ranker.cohort_version(penalties, penalty_sources)
            return build_candidate_features(query, source, ranked), version
        except Exception:
            logger.debug("Tool-relevance ranking failed", exc_info=True)
            return None, None

    def _log_selection(
        self,
        server: str,
        selected_tool: str,
        arguments: dict[str, Any],
        trace_id: str,
        candidate_features: dict[str, Any] | None = None,
        ranker_version: str | None = None,
    ) -> str | None:
        """Emit the selection-telemetry event for one proxied call (#467).

        Returns ``None`` when telemetry is disabled, the call was sampled
        out, or the write failed — the caller then skips the paired
        execution event so the log never contains orphan halves. A
        telemetry failure must never affect the proxied call.
        """
        if self._selection_log is None:
            return None
        try:
            return self._selection_log.log_selection(
                server=server,
                selected_tool=selected_tool,
                candidate_tools=self._advertised_tools,
                arguments=arguments,
                trace_id=trace_id,
                candidate_features=candidate_features,
                ranker_version=ranker_version,
                reject_reasons=self._advertised_reject_reasons,
                graph_generation=self._graph_generation,
            )
        except Exception:
            logger.debug("Selection telemetry write failed", exc_info=True)
            return None

    def _log_execution(
        self,
        selection_id: str | None,
        server: str,
        selected_tool: str,
        trace_id: str,
        started: float,
        *,
        ok: bool,
        error_type: str | None = None,
        ranker_version: str | None = None,
        cache_hit: bool | None = None,
    ) -> None:
        """Emit the execution-outcome event paired to ``selection_id``.

        ``error_type`` is the exception class name only; the typed error
        category and message live in ``proxy_metrics.db``, joinable via
        ``trace_id`` — telemetry never duplicates (or leaks) error text.
        ``ranker_version`` mirrors the paired selection so replay groups
        both halves under the same cohort. ``cache_hit`` is ``True``/``False``
        on a completed call (served from the response cache vs a live
        upstream call) and left ``None`` when a raise escaped before the
        hit/miss was attributable.
        """
        if self._selection_log is None or selection_id is None:
            return
        try:
            self._selection_log.log_execution(
                selection_id=selection_id,
                trace_id=trace_id,
                server=server,
                selected_tool=selected_tool,
                ok=ok,
                latency_ms=(_time.perf_counter() - started) * 1000.0,
                error_type=error_type,
                ranker_version=ranker_version,
                cache_hit=cache_hit,
            )
        except Exception:
            logger.debug("Execution telemetry write failed", exc_info=True)

    async def _call_tool_guarded(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        trace_id: str,
        cfg_snap: ProxyConfig,
        dispatch_pin: _SdkRewritePin | None = None,
    ) -> tuple[str | list | CallToolResult, bool]:
        """Cache stampede guard: serialize identical concurrent ``call_tool``
        invocations on a per-key lock, so a cold cache + duplicate requests
        do not fan out into overlapping upstream calls.

        Structure: fast-path check (lock-free for cache hits) → per-key
        ``asyncio.Lock`` with double-check (another coroutine may have
        populated while we waited) → delegate to ``_call_tool_inner`` on
        confirmed miss. ``KeyedLocks`` keeps the entry alive while any
        holder or waiter references it, so a caller arriving after a
        non-final release joins the queue on the SAME lock instead of
        creating a second one and racing a waiter (#878). Collapse is
        cache-mediated, not coalescing: each entrant re-checks the cache
        under the lock, so whoever stored a readable row collapses the ones
        behind it, while a caller that still sees a miss runs its own miss
        path — which may fail before it reaches upstream at all.

        Returns ``(result, cache_hit)`` so ``call_tool`` can stamp the
        selection-telemetry execution event (#467): ``True`` on either
        cache-hit return path, ``False`` on a live ``_call_tool_inner``
        call (including the no-cache configuration and cache-ineligible tools)."""
        upstream_args = (
            {k: v for k, v in arguments.items() if k != "_context_query"} if arguments else {}
        )
        # Same isinstance-str coercion as ``_call_tool_inner`` so the key the
        # lookup computes here matches the key the store computes there.
        raw_context_query = arguments.get("_context_query") if arguments else None
        context_query = raw_context_query if isinstance(raw_context_query, str) else None
        # ``call_tool`` pins the request's snapshot and passes it in, so the
        # fast-path get key cannot split from the stampede-lock key and the
        # same snapshot reaches ``_call_tool_inner`` — a confirmed miss stores
        # under the fingerprint this lookup missed on.

        # No cache configured, OR a non-positive configured TTL disables it: go
        # straight through (no lookup, no store, no stampede lock). The TTL check
        # is on the LOOKUP path on purpose — a row cached earlier under a positive
        # TTL is still "live" on disk after the TTL is lowered to 0 (per-row TTL is
        # frozen at write time), so without bypassing the lookup that stale row
        # would keep serving. Skipping the lookup makes ttl<=0 behave like
        # ``cache.enabled=false``; the store-side ``ProxyCache.set`` short-circuit
        # additionally deletes such a row when the forced upstream call re-stores.
        # The resolved TTL honors any per-tool/server ``cache_ttl_seconds``
        # override, so a tool whose override is 0 bypasses the lookup for THAT
        # tool exactly as the global ttl<=0 does (per-row TTL is frozen at write).
        cache_ttl = self._resolve_cache_ttl(server, tool, cfg_snap=cfg_snap)
        if self._cache is None or (cache_ttl is not None and cache_ttl <= 0):
            # Pin the disabled-cache decision and the key fingerprint before the
            # first await, while the connection is still registered: a ``stop()``
            # during the call clears ``_connections``, and every invalidation
            # this call makes must still target the row it would have read
            # (#1773). Without a cache there is nothing to invalidate.
            pin_token = (
                _DISABLED_CACHE_PIN.set(
                    (
                        server,
                        tool,
                        cache_ttl,
                        self._cache_key_fingerprint(server, tool, cfg_snap=cfg_snap),
                    )
                )
                if self._cache is not None
                else None
            )
            try:
                return (
                    await self._call_tool_inner(
                        server,
                        tool,
                        arguments,
                        trace_id=trace_id,
                        cfg_snap=cfg_snap,
                        dispatch_pin=dispatch_pin,
                    ),
                    False,
                )
            except (Exception, asyncio.CancelledError) as exc:
                # A raise (upstream fetch failure or a pipeline-stage error)
                # exits ``_call_tool_inner`` BEFORE any Stage-5 store, so under
                # a disabled (``ttl<=0``) cache a row frozen at an earlier
                # positive TTL would survive the call and resurface once the
                # TTL is raised back within its window — the same hole #548/
                # #550 closed for every *returned* response shape. Invalidate
                # (best-effort, gated on ttl<=0 inside the helper) so raised
                # failures behave like returned ones. The ``isError`` branch
                # already invalidated and marked its ToolError; skip its
                # second DELETE. A cancellation (a ``BaseException``) while
                # awaiting the upstream or a pipeline stage leaves the same
                # row behind, so it takes the same backstop (#1772). The
                # helper is synchronous: nothing here awaits before the
                # re-raise, so the cancellation propagates unchanged.
                if not getattr(exc, "_stm_cache_invalidated", False):
                    self._invalidate_disabled_cache(
                        server, tool, upstream_args, cfg_snap=cfg_snap, context_query=context_query
                    )
                raise
            finally:
                if pin_token is not None:
                    _DISABLED_CACHE_PIN.reset(pin_token)

        # Cache-eligibility gate (MCP annotations / per-tool|server ``cache``
        # override): a tool the policy deems non-cacheable — e.g. a self-declared
        # writer under the default conservative policy — is never served from nor
        # stored in the cache. Behave as if no cache exists: straight through with
        # NO stampede lock, so every call re-runs and its side effect re-executes.
        # Gating the lookup (not just the store in ``_store_cache``) also refuses
        # to serve any row cached before this gate existed.
        if not self._tool_cache_eligible(server, tool, cfg_snap=cfg_snap):
            return (
                await self._call_tool_inner(
                    server,
                    tool,
                    arguments,
                    trace_id=trace_id,
                    cfg_snap=cfg_snap,
                    dispatch_pin=dispatch_pin,
                ),
                False,
            )

        # Computed once (after the zero-cost bypass paths above) and shared by
        # the fast-path get, the stampede-lock key, and the in-lock double-check
        # so all three derive from the same config snapshot.
        config_fp = self._cache_key_fingerprint(server, tool, cfg_snap=cfg_snap)

        # Fast-path: cache hit without lock contention.
        cached = self._cache.get(
            server, tool, upstream_args, context_query=context_query, config_fingerprint=config_fp
        )
        if cached is not None:
            return (
                await self._on_cache_hit(
                    cached, server, tool, arguments, trace_id, cfg_snap=cfg_snap
                ),
                True,
            )

        # ``context_query`` is part of the lock key on purpose: two concurrent
        # calls that differ only in query context store DIFFERENT rows, so
        # collapsing them would serve one caller a body compressed for the
        # other's query — the collision the key exists to prevent.
        cache_key = self._cache.key_for(
            server, tool, upstream_args, context_query=context_query, config_fingerprint=config_fp
        )
        async with self._key_locks.hold(cache_key):
            # Double-check inside the lock: a coroutine that held the
            # lock ahead of us may have populated the cache already.
            cached = self._cache.get(
                server,
                tool,
                upstream_args,
                context_query=context_query,
                config_fingerprint=config_fp,
            )
            if cached is not None:
                return (
                    await self._on_cache_hit(
                        cached, server, tool, arguments, trace_id, cfg_snap=cfg_snap
                    ),
                    True,
                )
            # Eligible cache lookup confirmed missing (the lock-free fast-path
            # AND this in-lock double-check). This is the SINGLE eligible-miss
            # exit, so account the miss here. The ineligible and no-cache paths
            # above deliberately record NOTHING — no lookup was attempted, and
            # counting a forced-forward writer (or a ``cache: false`` tool) as a
            # miss would skew the hit-rate diagnostics. Whether this call
            # counted a miss is passed on, not decided again at completion,
            # where eligibility can read differently (#1473).
            self.tracker.record_cache_miss(server=server, tool=tool)
            return await self._call_tool_inner(
                server,
                tool,
                arguments,
                trace_id=trace_id,
                cfg_snap=cfg_snap,
                config_fp=config_fp,
                cache_miss_recorded=True,
                dispatch_pin=dispatch_pin,
            ), False

    def _server_cfg(self, conn: UpstreamConnection, cfg_snap: ProxyConfig) -> UpstreamServerConfig:
        """Latest per-server config from the hot-reloaded snapshot.

        Falls back to the connect-time snapshot when the key is absent (server
        removed from the file mid-session — adding/removing servers stays
        restart-only). Callers pass their per-request ``cfg_snap`` so one
        request never mixes two reload generations.
        """
        fresh = cfg_snap.upstream_servers.get(conn.name)
        return conn.config if fresh is None else fresh

    async def _maybe_reconnect_for_config_change(
        self, conn: UpstreamConnection, fresh_cfg: UpstreamServerConfig
    ) -> None:
        """Apply a hot-reloaded connection-affecting edit via live reconnect.

        Prepare-first semantics come from ``_reconnect_server``: the replacement
        is fully established before the swap, so on failure the OLD connection
        keeps serving — this wrapper swallows the failure, damps the exact
        failed fingerprint (no per-call retry storm against a broken edit), and
        lets the call proceed on the old connection. ``fresh_cfg`` is passed
        straight into ``_reconnect_server`` so the config attempted is exactly
        the one whose fingerprint we damp and whose url we redact against — no
        re-read can slip a different generation in between. Failure-TRIGGERED
        reconnects are deliberately not damped: they are driven by call
        failures with their own backoff and breaker accounting.
        """
        new_fp = _connection_fingerprint(fresh_cfg)
        if new_fp == _connection_fingerprint(conn.config):
            return
        if new_fp == conn.last_failed_connection_fp:
            return
        logger.info("Connection config for '%s' changed; applying via live reconnect", conn.name)
        try:
            await self._reconnect_server(conn.name, fresh_cfg)
        except Exception as exc:
            conn.last_failed_connection_fp = new_fp
            # Redact + no exc_info (#605): the attempt opened a transport with
            # the NEW credentialed url.
            logger.warning(
                "Live reconnect for changed config of '%s' failed; keeping the "
                "existing connection (won't retry until the config changes "
                "again): %s",
                conn.name,
                _safe_error_text(exc),
            )
        else:
            # A successful initialize + tools/list is a completed round-trip:
            # close the breaker so a config fix isn't fast-failed for up to
            # ``circuit_reset_seconds`` by the OLD config's failure streak.
            if conn.breaker is not None:
                conn.breaker.record_success()

    async def _fetch_upstream(
        self,
        server: str,
        tool: str,
        upstream_args: dict[str, Any],
        *,
        trace_id: str | None,
        cfg_snap: ProxyConfig,
    ) -> FetchResult:
        """Stage 1: fetch the upstream tool result with bounded retry + reconnect.

        Owns the connection handle, the per-attempt and overall deadlines, and the
        failure taxonomy (timeout / transport / protocol / programming). Returns the
        upstream result with its actual connection identity. On failure it records the error
        metric, marks the exception via ``_mark_recorded`` (so the outer
        ``call_tool`` does not double-record), best-effort reconnects, and re-raises.
        ``upstream_args`` are sent as the tool's arguments, exactly as given; the
        caller passes them without STM's injected ``_trace_id`` (a client's own
        ``_trace_id`` stays). ``trace_id`` travels in the request
        ``_meta`` (``utils/trace_meta.py``), never as an argument: an upstream that
        validates arguments strictly rejects any key its schema does not declare
        (#1813).

        ``cfg_snap`` is the caller's per-request config snapshot, used by the
        timeout-replay guard (#578) and the per-server knobs below.
        """
        conn = self._connections[server]
        # Per-server retry/deadline knobs come from the hot-reloaded snapshot
        # (edits apply on the next call), pinned once per call — a reload
        # mid-request can't move the deadline under a running retry loop.
        cfg = self._server_cfg(conn, cfg_snap)
        call_started_at = _time.monotonic()
        last_failed_generation: int | None = None

        def remaining_deadline() -> float:
            return cfg.overall_deadline_seconds - (_time.monotonic() - call_started_at)

        def deadline_failure(attempts: int) -> asyncio.TimeoutError:
            exc = asyncio.TimeoutError(
                f"{server}/{tool} exceeded overall_deadline_seconds "
                f"({cfg.overall_deadline_seconds}s) after {attempts} attempt(s)"
            )
            self.tracker.record_error(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=0,
                    compressed_chars=0,
                    is_error=True,
                    error_category=ErrorCategory.TIMEOUT,
                    error_message=format_error_message_from_exc(exc),
                    trace_id=trace_id,
                )
            )
            _mark_recorded(exc)
            _mark_safe_upstream_error(exc, format_error_message_from_exc(exc))
            failed_generation = last_failed_generation
            if failed_generation is None:
                failed_generation = conn.unavailable_generation
            if failed_generation is not None:
                # A deadline spent trying a hot-edited replacement says
                # nothing about the still-published generation. Only charge
                # dependency health when an RPC/recovery has identified the
                # generation that actually failed; otherwise a single hanging
                # edit could open the old connection's breaker and defeat the
                # damping fallback below.
                if conn.breaker is not None:
                    conn.breaker.record_failure()
                self._mark_generation_unavailable(conn, failed_generation)
                self._schedule_reconnect_for_next_call(
                    server,
                    cfg,
                    "overall deadline",
                    failed_generation=failed_generation,
                )
            return exc

        async def await_before_deadline(
            awaitable: Awaitable[Any],
            attempts: int,
            *,
            on_deadline: Callable[[], None] | None = None,
        ) -> Any:
            remaining = remaining_deadline()
            if remaining <= 0:
                if inspect.iscoroutine(awaitable):
                    awaitable.close()
                if on_deadline is not None:
                    on_deadline()
                raise deadline_failure(attempts)
            timeout = asyncio.timeout(remaining)
            try:
                async with timeout:
                    return await awaitable
            except asyncio.TimeoutError:
                if timeout.expired():
                    if on_deadline is not None:
                        on_deadline()
                    raise deadline_failure(attempts) from None
                raise

        # Connection-affecting edits (url/headers/transport/command/args/env)
        # are applied here via live reconnect — BEFORE the breaker check, so a
        # config fix isn't fast-failed by the old config's failure streak. The
        # cache fast-path in ``_call_tool_guarded`` intentionally bypasses
        # this: a cache hit never touches the connection.
        changed_connection_fp = _connection_fingerprint(cfg)
        config_reconnect_pending = (
            changed_connection_fp != _connection_fingerprint(conn.config)
            and changed_connection_fp != conn.last_failed_connection_fp
        )

        def damp_timed_out_config_reconnect() -> None:
            if not config_reconnect_pending:
                return
            conn.last_failed_connection_fp = changed_connection_fp
            logger.warning(
                "Live reconnect for changed config of '%s' reached the call deadline; "
                "keeping the existing connection (won't retry until the config changes again)",
                conn.name,
            )

        await await_before_deadline(
            self._maybe_reconnect_for_config_change(conn, cfg),
            0,
            on_deadline=damp_timed_out_config_reconnect,
        )
        delay = cfg.reconnect_delay_seconds
        breaker = conn.breaker

        async def await_required_recovery() -> None:
            """Keep a new RPC off a generation already known to be broken."""
            failed_generation = conn.unavailable_generation
            if failed_generation is None:
                return
            if conn.reconnect_generation != failed_generation:
                conn.unavailable_generation = None
                return
            task = conn.recovery_task
            if task is not None and conn.recovery_generation != failed_generation:
                # A recovery for an older generation may still be finishing
                # after a newer session was published and then failed. Keep
                # the one-task-per-server invariant: drain that task first,
                # then schedule the current generation below if it is still
                # unavailable.
                await await_before_deadline(_await_shared(task), 0)
                if conn.reconnect_generation != failed_generation:
                    conn.unavailable_generation = None
                    return
                task = None
            if task is None or task.done():
                task = self._schedule_reconnect_for_next_call(
                    server,
                    cfg,
                    "required before next dispatch",
                    failed_generation=failed_generation,
                )
            recovered = (
                await await_before_deadline(_await_shared(task), 0) if task is not None else False
            )
            if recovered and conn.reconnect_generation != failed_generation:
                conn.unavailable_generation = None
                return

            exc = ConnectionError(
                f"Upstream '{server}' connection recovery failed; tool call was not dispatched"
            )
            self.tracker.record_error(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=0,
                    compressed_chars=0,
                    is_error=True,
                    error_category=ErrorCategory.TRANSPORT,
                    error_message=str(exc)[:MAX_ERROR_MESSAGE_CHARS],
                    trace_id=trace_id,
                )
            )
            _mark_recorded(exc)
            _mark_safe_upstream_error(exc, f"ConnectionError: {exc}")
            if breaker is not None:
                breaker.record_failure()
            raise exc

        # Per-upstream circuit breaker fast-fail (#608). Checked here — after
        # the cache fast-path in ``_call_tool_guarded`` — so cached responses
        # keep serving while the upstream is down. ``is_open`` is a pure read
        # (#600): once ``circuit_reset_seconds`` elapses it returns False and
        # this call proceeds as the half-open probe (a probe may burn up to
        # ``max_retries + 1`` attempts, matching the surfacing breaker's
        # non-single-probe posture).
        if breaker is not None and breaker.is_open:
            remaining = breaker.time_until_reset or 0.0
            msg = (
                f"Upstream '{server}' temporarily unavailable: circuit breaker "
                f"open after {breaker.failure_count} consecutive failures; "
                f"retry in ~{remaining:.0f}s"
            )
            self.tracker.record_error(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=0,
                    compressed_chars=0,
                    is_error=True,
                    error_category=ErrorCategory.CIRCUIT_OPEN,
                    error_message=msg[:MAX_ERROR_MESSAGE_CHARS],
                    trace_id=trace_id,
                )
            )
            from mcp.server.mcpserver.exceptions import ToolError

            tool_err = ToolError(msg)
            _mark_recorded(tool_err)
            raise tool_err

        # A terminal failure marks its exact session generation unavailable
        # before it schedules recovery. Every subsequent caller that would
        # actually dispatch shares and awaits that per-server task here; a
        # breaker fast-fail above performs no dispatch and need not wait.
        await await_required_recovery()

        # Overall-deadline policy: each attempt uses
        # ``min(call_timeout_seconds, remaining_deadline)`` as its effective
        # timeout. ``asyncio.wait_for`` cancels the inner ``call_tool`` on
        # timeout; the existing TimeoutError handler below runs
        # ``_reconnect_server``, which tears down the old ``ClientSession``
        # and its transport. That drops any orphaned ``request_id`` so a late
        # upstream response from the cancelled attempt cannot be delivered to
        # a subsequent caller.
        for attempt in range(cfg.max_retries + 1):
            remaining = remaining_deadline()
            if remaining <= 0:
                raise deadline_failure(attempt)
            per_attempt_timeout = min(cfg.call_timeout_seconds, remaining)
            # Each attempt measures its own reply. A slot filled by an earlier
            # attempt describes a response this one is not returning, so clear
            # it before dispatching. A timeout already tears the session down
            # and drops the orphaned id, so this is belt-and-braces — but the
            # cost of being wrong here is a skipped size check.
            size_slot = current_response_size()
            if size_slot is not None:
                size_slot.rearm()
            try:
                session, generation = self._acquire_connection_session(conn)
                # Capture before the await: a reconnect can replace conn.config
                # while this RPC is still returning from the retired session.
                connection_identity = _connection_cache_identity(conn.config)
                try:
                    # An untraced call keeps the two-argument shape it always had.
                    meta = trace_request_meta(trace_id)
                    result = await asyncio.wait_for(
                        session.call_tool(tool, upstream_args)
                        if meta is None
                        else session.call_tool(tool, upstream_args, meta=meta),
                        timeout=per_attempt_timeout,
                    )
                finally:
                    self._release_connection_session(conn, generation)
                # Any completed round-trip proves the upstream is alive — an
                # ``isError`` result (classified UPSTREAM_ERROR downstream) is
                # a tool-level failure, not a dependency-health signal, so it
                # still closes the breaker.
                if breaker is not None:
                    breaker.record_success()
                return FetchResult(result=result, connection_identity=connection_identity)
            except Exception as exc:
                err_code = getattr(getattr(exc, "error", None), "code", None)
                if is_inbound_message_too_large_error(exc):
                    # BoundedReadStream preserved the response id through the
                    # SDK dispatcher, so this is a completed but unusable
                    # upstream response. Never replay it, even for an
                    # idempotent tool: another attempt would download and parse
                    # the same over-budget envelope again.
                    self.tracker.record_error(
                        CallMetrics(
                            server=server,
                            tool=tool,
                            original_chars=0,
                            compressed_chars=0,
                            is_error=True,
                            error_category=ErrorCategory.OVERSIZE,
                            error_code=err_code,
                            error_message=_safe_error_text(exc),
                            trace_id=trace_id,
                        )
                    )
                    _mark_recorded(exc)
                    # A response arrived and was correlated — the round trip
                    # completed, it was only unusable. Same signal as the
                    # success path above: leaving the breaker's prior failures
                    # standing as "consecutive" would let an unrelated later
                    # failure trip it.
                    if breaker is not None:
                        breaker.record_success()
                    raise
                if _is_upstream_result_rejection(exc):
                    # The upstream replied with a result the SDK rejects for
                    # this connection, which is not an STM bug (see
                    # ``_is_upstream_result_rejection``). Replaying would
                    # fetch the same reply, and the connection itself is
                    # fine, so no retry and no reconnect.
                    # The round trip completed, which closes the breaker as
                    # the oversize branch above does.
                    self.tracker.record_error(
                        CallMetrics(
                            server=server,
                            tool=tool,
                            original_chars=0,
                            compressed_chars=0,
                            is_error=True,
                            error_category=ErrorCategory.PROTOCOL,
                            error_message=_safe_error_text(exc),
                            trace_id=trace_id,
                        )
                    )
                    _mark_recorded(exc)
                    if breaker is not None:
                        breaker.record_success()
                    raise
                # Only retry transport/connection errors and MCP errors.
                # Programming errors (TypeError, AttributeError, etc.)
                # propagate immediately to avoid masking bugs.
                if (
                    not isinstance(exc, (OSError, ConnectionError, asyncio.TimeoutError, EOFError))
                    and err_code is None
                ):
                    self.tracker.record_error(
                        CallMetrics(
                            server=server,
                            tool=tool,
                            original_chars=0,
                            compressed_chars=0,
                            is_error=True,
                            error_category=ErrorCategory.PROGRAMMING,
                            error_message=_safe_error_text(exc),
                            trace_id=trace_id,
                        )
                    )
                    _mark_recorded(exc)
                    raise

                # Protocol errors (bad params, unknown method) — don't retry,
                # reconnect to keep the connection healthy for the next call.
                if err_code in _NO_RETRY_CODES:
                    logger.debug(
                        "Protocol error %s for %s/%s, skipping retry", err_code, server, tool
                    )
                    # A JSON-RPC error response is a completed round-trip: the
                    # upstream received the request and replied, so the
                    # transport is healthy. Like an ``isError`` result, it
                    # closes the breaker — otherwise transport/timeout failures
                    # separated by a proven-alive protocol reply would still
                    # accumulate as "consecutive" and spuriously open it.
                    if breaker is not None:
                        breaker.record_success()
                    self.tracker.record_error(
                        CallMetrics(
                            server=server,
                            tool=tool,
                            original_chars=0,
                            compressed_chars=0,
                            is_error=True,
                            error_category=ErrorCategory.PROTOCOL,
                            error_code=err_code,
                            error_message=_safe_error_text(exc),
                            trace_id=trace_id,
                        )
                    )
                    _mark_recorded(exc)
                    self._schedule_reconnect_for_next_call(server, cfg, "protocol error")
                    raise

                # Once ``session.call_tool`` has been entered, every failure is
                # ambiguous: the upstream may have committed the side effect
                # before the transport reset, EOF, timeout, or retryable MCP
                # error reached us. Replay only calls with an affirmative
                # idempotency signal; availability must not manufacture a
                # duplicate write.
                last_failed_generation = generation
                replay_unsafe = not self._tool_idempotent_for_retry(server, tool, cfg_snap=cfg_snap)
                if attempt >= cfg.max_retries or replay_unsafe:
                    if replay_unsafe and attempt < cfg.max_retries:
                        logger.warning(
                            "Ambiguous failure on replay-unsafe tool %s/%s — not retrying; "
                            "reconnecting for the next call",
                            server,
                            tool,
                        )
                    cat = (
                        ErrorCategory.TIMEOUT
                        if isinstance(exc, asyncio.TimeoutError)
                        else ErrorCategory.TRANSPORT
                    )
                    self.tracker.record_error(
                        CallMetrics(
                            server=server,
                            tool=tool,
                            original_chars=0,
                            compressed_chars=0,
                            is_error=True,
                            error_category=cat,
                            error_message=_safe_error_text(exc),
                            trace_id=trace_id,
                        )
                    )
                    _mark_recorded(exc)
                    # One breaker count per *call* (this terminal site), not
                    # per attempt — the retry-continue path below records
                    # nothing on the breaker.
                    if breaker is not None:
                        breaker.record_failure()
                    if cat is not ErrorCategory.TIMEOUT:
                        # A per-attempt timeout is not evidence that the
                        # session is broken: a slow-but-healthy tool exceeding
                        # ``call_timeout_seconds`` looks identical here. Gating
                        # every OTHER tool on that server behind a full
                        # reconnect (and hard-failing them with "was not
                        # dispatched" when the respawn is slow) trades one slow
                        # tool for a dead upstream. The reconnect below still
                        # replaces the session so the cancelled attempt's
                        # orphaned request id cannot outlive it; it just stays
                        # best-effort, as it was before the fail-closed change.
                        self._mark_generation_unavailable(conn, generation)
                    self._schedule_reconnect_for_next_call(
                        server,
                        cfg,
                        "terminal call failure",
                        failed_generation=generation,
                    )
                    raise
                logger.warning(
                    "Tool call %s/%s failed (attempt %d/%d): %s",
                    server,
                    tool,
                    attempt + 1,
                    cfg.max_retries,
                    _safe_error_text(exc),
                )
                await await_before_deadline(asyncio.sleep(delay), attempt + 1)
                delay = min(max(delay * 2, 0.1), cfg.max_reconnect_delay_seconds)
                self.tracker.record_reconnect()
                try:
                    await await_before_deadline(self._reconnect_server(server, cfg), attempt + 1)
                    conn = self._connections[server]
                except Exception as reconnect_exc:
                    if getattr(reconnect_exc, "_stm_metrics_recorded", False):
                        raise
                    # Redact (#622, #605/#606 family): the reconnect reopens a
                    # transport with the credentialed ``cfg.url``, so an httpx
                    # error here embeds the token — the three sibling
                    # reconnect-failure sites in this loop already scrub it.
                    logger.error(
                        "Reconnect to '%s' failed: %s",
                        server,
                        _safe_error_text(reconnect_exc),
                    )
                    # Third terminal exit (#608): a mid-loop reconnect failure
                    # means the upstream is unreachable — count it, or a dead
                    # stdio upstream whose respawns fail escapes the breaker.
                    if breaker is not None:
                        breaker.record_failure()
                    self._mark_generation_unavailable(conn, generation)
                    self._schedule_reconnect_for_next_call(
                        server,
                        cfg,
                        "failed retry reconnect",
                        failed_generation=generation,
                    )
                    raise

        # The loop always returns on success or raises on every failure path;
        # this is unreachable but satisfies the type checker.
        raise RuntimeError("unreachable: upstream retry loop exited without a result")

    def _shape_response(
        self,
        result: "CallToolResult",
        server: str,
        tool: str,
        *,
        cfg_snap: ProxyConfig,
    ) -> ShapedResponse:
        """Stage 3: split upstream content into text vs non-text under the
        ``max_upstream_chars`` OOM guard.

        ``max_upstream_chars`` is a hard guard against (mis-)behaving upstreams
        returning huge payloads — without it, a 100 MB ``ls -R /`` response would
        be loaded fully into memory and walk through the entire compression
        pipeline before any ``max_chars`` truncation could apply. ``result.content
        or []`` tolerates spec-noncompliant upstreams that return ``None`` instead
        of an empty list.

        Records no metrics and performs no early return: when no text remains it
        returns a ``ShapedResponse`` whose ``passthrough`` tells the caller to
        record the 0/0 passthrough metric and return either the non-text list or
        the ``"[empty response]"`` sentinel (#558). The caller stays the single
        owner of metric writes and return shapes (R8).

        What this returns feeds the response cache: a change to it that alters a
        stored row, or whether a response is stored, for unchanged settings
        needs a ``cache._KEY_SCHEMA_VERSION`` bump (rule above that constant).
        """
        max_upstream = cfg_snap.max_upstream_chars
        text_parts: list[str] = []
        non_text_content: list = []
        non_text_before_first_text = 0
        first_text_content = None
        total_chars = 0
        oversize = False
        for content in result.content or []:
            if content.type == "text":
                if oversize:
                    continue
                if not text_parts:
                    # Anchor for the final return shape: the processed text is
                    # reinserted where the upstream's FIRST text block sat, so
                    # non-text blocks keep their relative positions.
                    non_text_before_first_text = len(non_text_content)
                    first_text_content = content
                # ``content.text or ""`` tolerates spec-noncompliant upstreams
                # that return ``None`` for a TextContent's ``text`` field.
                # MCP spec requires ``text: str`` but mirrors the same gap
                # that PR #114 fixed for ``result.content`` itself.
                text = content.text or ""
                remaining = max_upstream - total_chars
                if remaining <= 0:
                    # A block that exactly filled the cap leaves no room, but
                    # only a block with text loses anything. An empty one is
                    # kept, as it is below the cap: it adds no characters, and
                    # the separator it brings must not depend on whether the
                    # earlier blocks landed exactly on the cap.
                    if text:
                        oversize = True
                    else:
                        text_parts.append(text)
                    continue
                if len(text) > remaining:
                    text_parts.append(text[:remaining])
                    total_chars += remaining
                    oversize = True
                    continue
                text_parts.append(text)
                total_chars += len(text)
            else:
                non_text_content.append(content)
        if oversize:
            notice = (
                f"\n\n[response truncated to {max_upstream} chars at "
                f"max_upstream_chars guard — upstream returned an oversized payload]"
            )
            text_parts.append(notice)
            logger.warning(
                "Upstream %s/%s exceeded max_upstream_chars=%d — truncating",
                server,
                tool,
                max_upstream,
            )

        if not text_parts:
            return ShapedResponse(
                original_text="",
                text_part_lengths=(),
                non_text_content=non_text_content,
                passthrough=ShapePassthrough(has_non_text=bool(non_text_content)),
            )
        return ShapedResponse(
            original_text="\n".join(text_parts),
            text_part_lengths=tuple(len(part) for part in text_parts),
            non_text_content=non_text_content,
            non_text_before_first_text=non_text_before_first_text,
            first_text_content=first_text_content,
        )

    async def _compress_and_surface(
        self,
        *,
        server: str,
        tool: str,
        upstream_args: dict[str, Any],
        cleaned: str,
        tc: ToolConfig,
        cfg_snap: ProxyConfig,
        context_query: str | None,
        trace_id: str | None,
        response_budget: tuple[int, int | None] | None = None,
    ) -> CompressionResult:
        """Stages 2+3: compress (or build a progressive first chunk), then surface.

        Kept atomic on purpose (R6): the PROGRESSIVE branch surfaces *before* the
        compress branch runs, and ``progressive_fallback`` (set only in the
        compress branch's ratio-guard ladder) selects which surfacing helper runs
        — splitting compress from surface would re-introduce the implicit flag
        threading this refactor removes.

        Returns a ``CompressionResult`` carrying both ``compressed`` (pre-surfacing,
        the cache payload) and ``surfaced`` (post-surfacing, the return/index
        input), the initial-response ``compressed_chars_for_metrics``, the
        fully-mutated ``metrics_strategy`` label, the surfacing outcome, and the
        per-operation ``scorer_fallback`` flag captured via ``scorer_fallback_scope``.
        """
        # ``effective_compression`` is the strategy actually used (with AUTO
        # already resolved). ``ratio_violation`` is set by the post-compression
        # guard below when the compressor cut more than ``min_result_retention``
        # allows — it feeds into metrics for auditing R4 after the fact.
        effective_compression: CompressionStrategy = tc.compression
        # Set True only where the selector actually runs (the compress branch
        # below). Resolving AUTO overwrites ``effective_compression``, so this
        # is the only place the distinction survives, and the metrics row it
        # reaches is what lets the tuner tell AUTO's behavior from a pin's
        # (#933). The PROGRESSIVE branch never reaches the selector, and a call
        # whose budget gate short-circuits to NONE never ran detection either —
        # both leave it False.
        strategy_auto_selected = False
        ratio_violation = False
        # F6: populated only when the call runs the progressive surfacing path.
        # ``None`` elsewhere (non-progressive path, or ``injection_mode='prepend'``
        # which skips for offset-invariant reasons).
        surfacing_on_progressive_ok: bool | None = None
        surface_error: str | None = None
        # Set True when the primary PROGRESSIVE path degrades to a full-content
        # passthrough after a store failure (below). Read at the cache-store
        # gate to keep that transient-failure-degraded response out of the cache.
        progressive_passthrough_on_error = False
        # Set True when the SELECTIVE/HYBRID path degrades to a boundary-aware
        # truncation after a pending-store write failure (below). Defined here
        # (not only in the else-branch) because the shared CompressionResult
        # construction at the end reads it on the PROGRESSIVE path too.
        selective_store_error = False
        # The two degrades above were a credential-bearing response refused by
        # a persistent pending store (#1148), not a store fault. They keep the
        # flags' cache and ratio-ladder effects; only the label differs.
        progressive_sensitive = False
        selective_sensitive = False
        # The same refusal inside the ratio-guard ladder (Tier 1 progressive or
        # Tier 2 hybrid). The ladder falls through as for any tier failure; this
        # only keeps its result out of the cache.
        ladder_sensitive = False
        # Set True right after either ``_apply_progressive`` call below returns:
        # the response now names a live progressive key and must not be cached.
        # Carried out of band so this manager's own keys stay out of the cache
        # regardless of how the footer is worded (#1046).
        progressive_key_issued = False
        base_max_chars, estimated_tokens = response_budget or _response_budget(cleaned, tc)
        # Structured progressive frames also use the density-derived cap;
        # legacy progressive retains its historical chunk-only policy.
        unicode_token_gate = estimated_tokens is not None
        scorer_fallback = False
        progressive_fallback = False
        if tc.compression == CompressionStrategy.PROGRESSIVE:
            # ``_resolve_tool_config`` already defaults the block on this
            # strategy (#830); the fallback keeps a directly-constructed
            # ToolConfig off the silent-passthrough path, and mirrors the
            # ratio-guard Tier-1 call below.
            pcfg = tc.progressive or ProgressiveConfig()
            _compress_ms = 0.0
            if len(cleaned) <= pcfg.chunk_size and (
                tc.delivery_format != "structured" or plain_result_fits(cleaned)
            ):
                # Content fits in one chunk — passthrough
                compressed = cleaned
            else:
                try:
                    compressed = self._apply_progressive(
                        cleaned,
                        pcfg,
                        server,
                        tool,
                        sel_cfg=tc.selective,
                        trace_id=trace_id,
                        cfg_snap=cfg_snap,
                    )
                    progressive_key_issued = True
                except DeliveryBudgetExceeded:
                    raise
                except Exception as exc:
                    # Progressive build/store failed (e.g. a SQLite-backed
                    # pending/reads store I/O error inside ``_apply_progressive``).
                    # Degrade to a passthrough of the cleaned upstream content
                    # instead of letting the exception escape
                    # ``_call_tool_inner`` — an escape here is recorded as
                    # INTERNAL_ERROR and DISCARDS an otherwise-successful upstream
                    # response. The ratio-guard fallback already wraps its Tier-1
                    # progressive call below; the primary PROGRESSIVE path now
                    # mirrors that best-effort handling, and stays zero-loss
                    # (passthrough, not lossy hybrid/truncate) because the
                    # PROGRESSIVE strategy has no retention floor to satisfy —
                    # except in structured delivery, where a passthrough over the
                    # serialized budget degrades to the same fitted truncation as
                    # the SELECTIVE/HYBRID degrade below (#1368).
                    # A credential-bearing response refused by a persistent
                    # store (#1148) takes the same passthrough, but it is a
                    # policy outcome rather than a fault: no traceback, and its
                    # own label below.
                    fit = tc.delivery_format == "structured" and not plain_result_fits(cleaned)
                    # Logged before the fit, which may still end in budget_exceeded.
                    fallback = (
                        "falling back to a truncation fitted to the structured budget"
                        if fit
                        else "returning full cleaned content (passthrough)"
                    )
                    if isinstance(exc, SensitivePayloadNotStored):
                        logger.info(
                            "Credential-bearing response from %s/%s not written to the "
                            "persistent pending store; %s",
                            server,
                            tool,
                            fallback,
                        )
                    else:
                        logger.warning(
                            "Progressive delivery failed for %s/%s; %s",
                            server,
                            tool,
                            fallback,
                            exc_info=True,
                        )
                    compressed = cleaned
                    if fit:
                        _t0 = _time.monotonic()
                        with scorer_fallback_scope() as _degrade_scorer_fb:
                            compressed = await self._degrade_truncation(
                                cleaned,
                                base_max_chars,
                                min_chars=0,
                                structured=True,
                                context_query=context_query,
                                cfg_snap=cfg_snap,
                            )
                        _compress_ms = (_time.monotonic() - _t0) * 1000
                        scorer_fallback = _degrade_scorer_fb[0]
                    progressive_passthrough_on_error = True
                    progressive_sensitive = isinstance(exc, SensitivePayloadNotStored)
            compressed_chars_for_metrics = len(compressed)
            # The metrics record at the bottom reads ``metrics_strategy`` on
            # every path; mirror the assignment at the top of the compression
            # branch (pre-fix this branch left it unbound and every
            # PROGRESSIVE-strategy call died with UnboundLocalError).
            metrics_strategy = effective_compression.value
            if progressive_sensitive:
                # Not ``→passthrough_on_error``: the degraded-store counter
                # matches that suffix, and nothing failed here (#1148).
                metrics_strategy = f"{effective_compression.value}→passthrough_on_sensitive"
            elif progressive_passthrough_on_error:
                # Surface the degradation in telemetry, consistent with the
                # ``X→Y_fallback`` labels the ratio-guard ladder records below.
                metrics_strategy = f"{effective_compression.value}→passthrough_on_error"
            # F6: surface on progressive when ``injection_mode`` is append/section.
            # ``prepend`` stays skipped (offset-shift); helper returns ``ok=None``
            # in that case and logs a one-time WARNING.
            _t0 = _time.monotonic()
            (
                surfaced,
                surfacing_on_progressive_ok,
                surface_error,
            ) = await self._apply_surfacing_on_progressive(
                server,
                tool,
                {**upstream_args, "_stm_source_response_chars": len(cleaned)},
                compressed,
                trace_id=trace_id,
                context_query=context_query,
                cfg_snap=cfg_snap,
            )
            _surface_ms = (_time.monotonic() - _t0) * 1000
        else:
            # Enforce minimum retention: budget must preserve at least N% of cleaned content.
            # Dynamic scaling: shorter content → higher retention (less to gain from cutting).
            # This is the SINGLE place where retention is enforced — compressors trust max_chars.
            effective_max_chars = base_max_chars
            if (
                estimated_tokens is not None
                and tc.token_budget is not None
                and estimated_tokens <= tc.token_budget
                # A structured key publisher's intact response is still a
                # serialized MCP result held to the frame budget; when it does
                # not fit, the configured strategy fits it instead (#1359).
                and not (
                    _structured_key_publisher(effective_compression, tc)
                    and not plain_result_fits(cleaned)
                )
            ):
                # A response already within the token budget stays intact,
                # even if it crossed the operator's static char conversion.
                effective_compression = CompressionStrategy.NONE
            min_retention = getattr(cfg_snap, "min_result_retention", 0.65)
            min_budget = 0
            dynamic = 0.0  # effective retention floor applied to this call (0 = unset)
            # An explicit server/tool floor overrides even a disabled global
            # floor. None inherits; zero explicitly opts this tool out (#1041).
            if tc.retention_floor is not None or min_retention > 0:
                n = len(cleaned)
                if tc.retention_floor is not None:
                    # Per-tool override from config (set by operator or auto-tuner).
                    dynamic = tc.retention_floor
                elif n < 1000:
                    dynamic = max(min_retention, 0.9)
                elif n < 3000:
                    dynamic = max(min_retention, 0.75)
                elif n < 10000:
                    dynamic = max(min_retention, 0.65)
                else:
                    dynamic = min_retention  # use config value for very large content
                min_budget = math.ceil(n * dynamic)
                if effective_max_chars < min_budget:
                    effective_max_chars = min_budget

            # Resolve AUTO early so downstream metrics know which strategy ran.
            if effective_compression == CompressionStrategy.AUTO:
                effective_compression = auto_select_strategy(cleaned, max_chars=effective_max_chars)
                # Recorded next to the label, because the label alone cannot be
                # attributed to AUTO afterwards (#933).
                strategy_auto_selected = True

            if _structured_key_publisher(effective_compression, tc):
                # Recoverable keys retain the source in full. A lossy-content
                # retention floor must not widen their serialized result limit.
                effective_max_chars, min_budget, dynamic = base_max_chars, 0, 0.0

            with (
                traced(
                    "proxy_call_compress",
                    metadata={
                        "server": server,
                        "tool": tool,
                        "strategy": effective_compression.value,
                        "max_chars": effective_max_chars,
                    },
                ),
                scorer_fallback_scope() as _primary_scorer_fb,
            ):
                _t0 = _time.monotonic()
                try:
                    try:
                        compressed, llm_fallback = await self._apply_compression(
                            cleaned,
                            effective_compression,
                            effective_max_chars,
                            tc.selective,
                            tc.llm,
                            tc.hybrid,
                            server,
                            tool,
                            context_query=context_query,
                            min_chars=min_budget,
                            cfg_snap=cfg_snap,
                        )
                    except DeliveryBudgetExceeded:
                        compressed = self._apply_progressive(
                            cleaned,
                            tc.progressive or ProgressiveConfig(),
                            server,
                            tool,
                            sel_cfg=tc.selective,
                            trace_id=trace_id,
                            cfg_snap=cfg_snap,
                        )
                        progressive_key_issued = True
                        progressive_fallback = True
                        llm_fallback = None
                except (sqlite3.Error, SensitivePayloadNotStored) as exc:
                    # sqlite is reachable in this path ONLY via the
                    # SELECTIVE/HYBRID chunk-TOC pending-store write
                    # (``SQLitePendingStore``, opt-in). Scope the degrade to
                    # those two strategies: a sqlite error surfacing from any
                    # other path (a future sqlite-touching compressor, a mocked
                    # store in a test) is not this fault and must not be
                    # relabeled as a store degradation — re-raise it to the
                    # INTERNAL_ERROR path, exactly its behavior before this guard.
                    if effective_compression not in (
                        CompressionStrategy.SELECTIVE,
                        CompressionStrategy.HYBRID,
                    ):
                        raise
                    # SELECTIVE / HYBRID persist a chunk TOC to the (opt-in)
                    # sqlite pending store; a store fault there — a writer
                    # holding the lock past the busy timeout, disk-full, a
                    # corrupt DB — would otherwise escape ``_call_tool_inner``
                    # and DISCARD this otherwise-successful upstream response as
                    # INTERNAL_ERROR. Degrade to a lossy-but-immediate
                    # boundary-aware truncation at the retention budget (the
                    # same terminal tier the ratio-guard ladder falls back to),
                    # mirroring the PROGRESSIVE passthrough guard above.
                    # A credential-bearing response the persistent store
                    # refused (#1148) degrades the same way, logged as the
                    # policy outcome it is.
                    selective_sensitive = isinstance(exc, SensitivePayloadNotStored)
                    if selective_sensitive:
                        logger.info(
                            "Credential-bearing response from %s/%s not written to the "
                            "persistent pending store; returning boundary-aware truncation",
                            server,
                            tool,
                        )
                    else:
                        logger.warning(
                            "Selective/hybrid pending-store write failed for %s/%s; "
                            "returning boundary-aware truncation (degraded)",
                            server,
                            tool,
                            exc_info=True,
                        )
                    compressed = await self._degrade_truncation(
                        cleaned,
                        effective_max_chars,
                        min_chars=min_budget,
                        structured=tc.delivery_format == "structured",
                        context_query=context_query,
                        cfg_snap=cfg_snap,
                    )
                    llm_fallback = None
                    selective_store_error = True
                _compress_ms = (_time.monotonic() - _t0) * 1000
            scorer_fallback = _primary_scorer_fb[0]

            # ── Compression ratio guard (R4 defense + fallback ladder) ──
            # When the compressor cuts below the dynamic retention floor,
            # try progressive delivery first (zero-loss, agent retrieves via
            # stm_proxy_read_more).  If progressive fails (store error, etc.),
            # fall back to boundary-aware TruncateCompressor at the effective
            # budget — lossy but immediate and guaranteed.
            # PROGRESSIVE is excluded above — it is zero-loss by construction.
            # JSON written again without escapes or indentation can be this short
            # with nothing left out; that is no violation and is delivered (#1868).
            cleaned_len = len(cleaned)
            metrics_strategy = effective_compression.value
            if selective_store_error:
                # Terminal truncation already applied above — surface the
                # degradation in telemetry and skip the ratio-guard ladder
                # (truncate is the ladder's own terminal tier).
                metrics_strategy = (
                    f"{effective_compression.value}→truncate_on_sensitive"
                    if selective_sensitive
                    else f"{effective_compression.value}→truncate_on_store_error"
                )
            if llm_fallback:
                metrics_strategy = f"llm_summary→{llm_fallback}_fallback"
            if progressive_fallback:
                metrics_strategy = f"{effective_compression.value}→progressive_fallback"
            if (
                cleaned_len > 0
                and dynamic > 0
                and not selective_store_error
                and not (
                    tc.delivery_format == "structured" and isinstance(compressed, DeliveryText)
                )
            ):
                compressed_ratio = len(compressed) / cleaned_len
                if compressed_ratio < dynamic and not same_json(cleaned, compressed):
                    ratio_violation = True
                    # SELECTIVE returns a compact TOC by design — the agent
                    # retrieves full content via stm_proxy_select_chunks.
                    # Replacing the TOC would break the two-phase protocol.
                    if effective_compression == CompressionStrategy.SELECTIVE:
                        logger.warning(
                            "Compression ratio below floor for %s/%s: %.3f < %.3f "
                            "(strategy=selective — no fallback, TOC is intentionally compact)",
                            server,
                            tool,
                            compressed_ratio,
                            dynamic,
                        )
                    else:
                        original_strategy = effective_compression.value
                        pcfg = tc.progressive or ProgressiveConfig()
                        hybrid_fallback = False
                        # Tier 1: progressive (zero-loss, best-effort).
                        # Skip when content fits in a single chunk —
                        # progressive adds footer overhead without benefit
                        # (has_more=False, nothing to read_more).
                        if cleaned_len > pcfg.chunk_size:
                            try:
                                compressed = self._apply_progressive(
                                    cleaned,
                                    pcfg,
                                    server,
                                    tool,
                                    sel_cfg=tc.selective,
                                    trace_id=trace_id,
                                    cfg_snap=cfg_snap,
                                )
                                metrics_strategy = f"{original_strategy}→progressive_fallback"
                                progressive_fallback = True
                                progressive_key_issued = True
                                logger.info(
                                    "Progressive fallback for %s/%s: %s "
                                    "(ratio %.3f < %.3f, ttl=%ds)",
                                    server,
                                    tool,
                                    metrics_strategy,
                                    compressed_ratio,
                                    dynamic,
                                    int(pcfg.ttl_seconds),
                                )
                            except Exception as exc:
                                if isinstance(exc, SensitivePayloadNotStored):
                                    ladder_sensitive = True
                                logger.debug(
                                    "Progressive fallback failed for %s/%s, "
                                    "falling through to hybrid/truncate",
                                    server,
                                    tool,
                                    exc_info=True,
                                )
                        # Tier 2: hybrid (structure-preserving, best-effort).
                        # Fires when progressive didn't run or failed, AND the
                        # content has enough heading structure for head+TOC to
                        # be meaningful.  Minimum 3 headings — below that,
                        # truncate loses little structural information.
                        _MIN_HEADINGS_FOR_HYBRID = 3
                        if (
                            not progressive_fallback
                            and tc.delivery_format != "structured"
                            and effective_compression != CompressionStrategy.HYBRID
                        ):
                            # Canonical heading count (shared with
                            # auto_select_strategy) — the old ``count("\n#")``
                            # missed a heading at offset 0 and over-counted any
                            # ``#`` not followed by whitespace, so the ladder and
                            # AUTO could disagree on whether content is "markdown".
                            heading_count = count_markdown_headings(cleaned)
                            if heading_count >= _MIN_HEADINGS_FOR_HYBRID:
                                with scorer_fallback_scope() as _hybrid_scorer_fb:
                                    try:
                                        compressed = await self._apply_hybrid(
                                            cleaned,
                                            effective_max_chars,
                                            tc.hybrid,
                                            tc.selective,
                                            server=server,
                                            tool=tool,
                                            context_query=context_query,
                                            cfg_snap=cfg_snap,
                                        )
                                        if len(compressed) / cleaned_len >= dynamic:
                                            metrics_strategy = (
                                                f"{original_strategy}→hybrid_fallback"
                                            )
                                            hybrid_fallback = True
                                            logger.info(
                                                "Hybrid fallback for %s/%s: %s (ratio %.3f→%.3f)",
                                                server,
                                                tool,
                                                metrics_strategy,
                                                compressed_ratio,
                                                len(compressed) / cleaned_len,
                                            )
                                    except Exception as exc:
                                        if isinstance(exc, SensitivePayloadNotStored):
                                            ladder_sensitive = True
                                        logger.debug(
                                            "Hybrid fallback failed for %s/%s, "
                                            "falling through to truncate",
                                            server,
                                            tool,
                                            exc_info=True,
                                        )
                                    finally:
                                        scorer_fallback = scorer_fallback or _hybrid_scorer_fb[0]
                        # Tier 3: truncate (guaranteed floor) — also the
                        # direct path when content is too small for progressive
                        # and lacks structure for hybrid.
                        if not progressive_fallback and not hybrid_fallback:
                            _fb_scorer = self._relevance_scorer_for(cfg_snap)
                            with scorer_fallback_scope() as _trunc_scorer_fb:
                                compressed = await self._compress_maybe_offthread(
                                    TruncateCompressor(scorer=_fb_scorer, min_chars=min_budget),
                                    cleaned,
                                    max_chars=effective_max_chars,
                                    context_query=context_query,
                                    scorer=_fb_scorer,
                                )
                            scorer_fallback = scorer_fallback or _trunc_scorer_fb[0]
                            metrics_strategy = f"{original_strategy}→truncate_fallback"
                            # Re-check the ratio symmetrically with the hybrid
                            # tier (which gates on the floor): truncate is the
                            # terminal tier, so we only record the outcome — but
                            # an operator still needs to see when even the
                            # "guaranteed floor" tier landed below it (e.g.
                            # tail-anomaly content that fills far less than the
                            # budget). Pre-fix this path logged unconditionally
                            # without comparing against the floor.
                            truncate_ratio = len(compressed) / cleaned_len if cleaned_len else 0
                            if truncate_ratio >= dynamic:
                                logger.info(
                                    "Ratio guard truncate fallback for %s/%s: %s "
                                    "(ratio %.3f→%.3f, budget=%d)",
                                    server,
                                    tool,
                                    metrics_strategy,
                                    compressed_ratio,
                                    truncate_ratio,
                                    effective_max_chars,
                                )
                            else:
                                logger.warning(
                                    "Ratio guard truncate fallback for %s/%s still below floor: %s "
                                    "(ratio %.3f→%.3f < %.3f, budget=%d)",
                                    server,
                                    tool,
                                    metrics_strategy,
                                    compressed_ratio,
                                    truncate_ratio,
                                    dynamic,
                                    effective_max_chars,
                                )

            # Record metrics BEFORE surfacing (surfacing adds content, not compresses)
            compressed_chars_for_metrics = len(compressed)

            # ── Stage 3: SURFACE (proactive memory injection) ──
            # F6: progressive_fallback now routes through the same
            # mode-aware helper the PROGRESSIVE branch uses — append/section
            # surfaces, prepend still skips to preserve offset arithmetic for
            # ``stm_proxy_read_more``.
            if progressive_fallback:
                with traced(
                    "proxy_call_surface",
                    metadata={"server": server, "tool": tool, "path": "progressive_fallback"},
                ):
                    _t0 = _time.monotonic()
                    (
                        surfaced,
                        surfacing_on_progressive_ok,
                        surface_error,
                    ) = await self._apply_surfacing_on_progressive(
                        server,
                        tool,
                        {**upstream_args, "_stm_source_response_chars": len(cleaned)},
                        compressed,
                        trace_id=trace_id,
                        context_query=context_query,
                        cfg_snap=cfg_snap,
                    )
                    _surface_ms = (_time.monotonic() - _t0) * 1000
            else:
                with traced(
                    "proxy_call_surface",
                    metadata={"server": server, "tool": tool},
                ):
                    _t0 = _time.monotonic()
                    surfaced = await self._apply_surfacing(
                        server,
                        tool,
                        {**upstream_args, "_stm_source_response_chars": len(cleaned)},
                        compressed,
                        trace_id=trace_id,
                        context_query=context_query,
                        cfg_snap=cfg_snap,
                    )
                    _surface_ms = (_time.monotonic() - _t0) * 1000

        return CompressionResult(
            compressed=compressed,
            surfaced=surfaced,
            compressed_chars_for_metrics=compressed_chars_for_metrics,
            metrics_strategy=metrics_strategy,
            strategy_auto_selected=strategy_auto_selected,
            ratio_violation=ratio_violation,
            effective_compression=effective_compression,
            progressive_passthrough_on_error=progressive_passthrough_on_error,
            surfacing_on_progressive_ok=surfacing_on_progressive_ok,
            surface_error=surface_error,
            compress_ms=_compress_ms,
            surface_ms=_surface_ms,
            selective_store_error=selective_store_error,
            credential_store_refused=(
                progressive_sensitive or selective_sensitive or ladder_sensitive
            ),
            progressive_key_issued=progressive_key_issued,
            transient_key_issued=isinstance(compressed, DeliveryText),
            unicode_token_gate=unicode_token_gate,
            scorer_fallback=scorer_fallback,
        )

    async def _run_index_stage(
        self,
        *,
        server: str,
        tool: str,
        upstream_args: dict[str, Any],
        tc: ToolConfig,
        cfg_snap: ProxyConfig,
        cleaned: str,
        original_text: str,
        surfaced: str,
        compressed_chars_for_metrics: int,
        context_query: str | None,
    ) -> IndexResult:
        """Stage 4: optional auto-indexing (privacy-skip / background-footer /
        sync / disabled). Returns the response body to continue with plus the
        tri-state index outcome. Gate and inner ``_auto_index_response`` both
        read the request's ``cfg_snap`` snapshot (#871), so the enable decision
        and the ``auto_index`` config it runs under cannot come from two
        different reload generations.
        """
        # Track outcome for CallMetrics below.
        index_ok: bool | None = None
        index_error: str | None = None
        chunks_indexed = 0
        notice = None
        ai_cfg = cfg_snap.auto_index
        if (
            tc.auto_index_enabled
            and self._index_engine is not None
            and len(cleaned) >= ai_cfg.min_chars
        ):
            if ai_cfg.background and index_content_matches_privacy(
                server, tool, upstream_args, cleaned, context_query=context_query
            ):
                # #453: the ``[Indexing…] · scheduled`` placeholder below
                # would promise an indexing run that the task's own privacy
                # gate is about to decline — pre-check with the SAME
                # predicate and return the un-footered response instead of
                # scheduling. Records what the skipped task would have
                # recorded, and mirrors the sync skip's metrics shape
                # (ok=True / 0 chunks).
                logger.info(
                    "Auto-index skipped for %s/%s: content matches a privacy pattern",
                    server,
                    tool,
                )
                self.index_observability.record_attempt(tool, "auto_index")
                self.index_observability.record_outcome(tool, "privacy_skip")
                final_result = surfaced
                index_ok = True
            elif ai_cfg.background:
                # F4: schedule indexing off the request path. The placeholder
                # footer ([Indexing…] … · scheduled, namespace dropped) ships
                # to the agent synchronously while the indexing task runs in
                # the background. Trade-off: response no longer guarantees
                # read-your-own-writes for the next tool call — opt-in only
                # (default ai_cfg.background = False preserves sync contract).
                ns = ai_cfg.namespace.format(server=server, tool=tool)
                # Schedule FIRST, footer second (#868). The ``[Indexing…] ·
                # scheduled`` placeholder promises a run, so it must not ship
                # when the spawn was shed at the cap or refused during
                # shutdown — the same contract the #453 privacy pre-check
                # already enforces one branch up.
                index_task = self._spawn_background(
                    self._auto_index_response(
                        server,
                        tool,
                        upstream_args,
                        cleaned,
                        agent_summary=surfaced,
                        compression_strategy=tc.compression.value,
                        original_chars=len(original_text),
                        compressed_chars=compressed_chars_for_metrics,
                        context_query=context_query,
                        cfg_snap=cfg_snap,
                    ),
                    stage="auto_index",
                    server=server,
                    tool=tool,
                )
                if index_task is None:
                    # Shed: no task, so no promise. Ship the un-footered
                    # response and record the refusal instead of leaving the
                    # row with no outcome.
                    logger.info(
                        "Auto-index shed for %s/%s: background backlog at capacity "
                        "or manager stopping",
                        server,
                        tool,
                    )
                    self.index_observability.record_attempt(tool, "auto_index")
                    self.index_observability.record_outcome(tool, "shed")
                    final_result = surfaced
                    index_ok = False
                    index_error = "background_shed"
                else:
                    notice = compose_index_footer(
                        server,
                        tool,
                        len(original_text),
                        compressed_chars_for_metrics,
                        cleaned,
                        "",
                        ns,
                        None,
                    ).rstrip()
                    final_result = compose_index_footer(
                        server=server,
                        tool=tool,
                        original_chars=len(original_text),
                        compressed_chars=compressed_chars_for_metrics,
                        text=cleaned,
                        agent_summary=surfaced,
                        ns=ns,
                        chunks=None,
                    )
                    # index_ok / index_error / chunks_indexed stay None / None
                    # / 0 — tri-state matches background extraction.
                    # Dashboards filter background rows with
                    # WHERE index_ok IS NULL.
            else:
                with traced(
                    "proxy_call_index",
                    metadata={"server": server, "tool": tool},
                ):
                    try:
                        # A1 fix: pre-surfacing ``compressed_chars_for_metrics``
                        # matches what we record in the metrics row below, so the
                        # indexed frontmatter and the dashboards agree on what
                        # "compressed_chars" means for this call. Pre-A1 the
                        # frontmatter recorded ``len(surfaced)`` (post-surfacing),
                        # which drifted from the metrics value whenever surfacing
                        # added content.
                        outcome = await self._auto_index_response(
                            server,
                            tool,
                            upstream_args,
                            cleaned,
                            agent_summary=surfaced,
                            compression_strategy=tc.compression.value,
                            original_chars=len(original_text),
                            compressed_chars=compressed_chars_for_metrics,
                            context_query=context_query,
                            cfg_snap=cfg_snap,
                        )
                        final_result = outcome.summary
                        notice = getattr(outcome, "notice", None)
                        index_ok = outcome.ok
                        index_error = outcome.error
                        chunks_indexed = outcome.chunks_indexed
                    except Exception as exc:
                        # Reaches here only for failures outside the inner
                        # ``index_file`` try/except in ``auto_index_response``
                        # (mkdir / atomic write / unexpected errors). The inner
                        # indexing failure is already captured in the outcome.
                        logger.warning(
                            "Auto-index failed for %s/%s — returning unindexed response",
                            server,
                            tool,
                            exc_info=True,
                        )
                        final_result = surfaced
                        index_ok = False
                        index_error = _safe_error_text(exc)
        else:
            final_result = surfaced

        return IndexResult(
            final_result=final_result,
            index_ok=index_ok,
            index_error=index_error,
            chunks_indexed=chunks_indexed,
            notice=notice,
        )

    async def _run_extract_stage(
        self,
        *,
        server: str,
        tool: str,
        upstream_args: dict[str, Any],
        tc: ToolConfig,
        cfg_snap: ProxyConfig,
        cleaned: str,
        context_query: str | None,
    ) -> ExtractResult:
        """Stage 4b: optional fact extraction (background by default). Sync path
        populates ``ok`` / ``error``; a SCHEDULED background run leaves them
        ``None`` (the outcome arrives after the metrics row is committed;
        background failures stay visible via ``memory_ops.extract_and_store``'s
        WARNING log). A background run that was never scheduled — shed at the
        cap or during ``stop()`` — reports ``False`` / ``background_shed``
        instead (#868). Like the index stage, gate and ``_extract_and_store``
        both read the request's ``cfg_snap`` snapshot for ``ext_cfg`` (#871).
        The ``FactExtractor`` itself is built from LIVE config (#890), so the
        two can still split on the call that constructs or rebuilds it — a
        reload landing mid-call gives the extractor the NEW generation while
        storage keeps the snapshot. That split now lasts one call rather than
        until restart: the next ``_get_extractor`` sees the changed block and
        rebuilds.
        """
        extract_ok: bool | None = None
        extract_error: str | None = None
        ext_cfg = cfg_snap.extraction
        if (
            tc.extraction_enabled
            and self._index_engine is not None
            and len(cleaned) >= ext_cfg.min_response_chars
        ):
            if ext_cfg.background:
                extract_task = self._spawn_background(
                    self._extract_and_store(
                        server,
                        tool,
                        upstream_args,
                        cleaned,
                        context_query=context_query,
                        cfg_snap=cfg_snap,
                    ),
                    stage="extract",
                    server=server,
                    tool=tool,
                )
                if extract_task is None:
                    # Shed: record the refusal rather than leaving the row
                    # with no outcome. The coroutine was closed before it
                    # could record its attempt, so the attempt is recorded on
                    # its behalf.
                    logger.info(
                        "Background extraction shed for %s/%s: backlog at capacity "
                        "or stop() is draining",
                        server,
                        tool,
                    )
                    self.index_observability.record_attempt(tool, "extract")
                    self.index_observability.record_outcome(tool, "shed")
                    extract_ok = False
                    extract_error = "background_shed"
            else:
                extract_outcome = await self._extract_and_store(
                    server,
                    tool,
                    upstream_args,
                    cleaned,
                    context_query=context_query,
                    cfg_snap=cfg_snap,
                )
                extract_ok = extract_outcome.ok
                extract_error = extract_outcome.error

        return ExtractResult(ok=extract_ok, error=extract_error)

    @staticmethod
    def _tool_annotations(conn: UpstreamConnection, tool: str) -> Any:
        """Raw MCP ``ToolAnnotations`` for ``tool`` on ``conn`` (``None`` if the
        tool is unknown or carries no annotations). The objects in ``conn.tools``
        are the upstream ``Tool`` records from ``session.list_tools()``, each
        retaining ``.name`` and ``.annotations`` (populated at connect/reconnect)."""
        for t in conn.tools:
            if getattr(t, "name", None) == tool:
                return getattr(t, "annotations", None)
        return None

    def _note_tool_listing(self, prefix: str, tools: Iterable[Any]) -> None:
        """Record each listed tool whose ``outputSchema`` is not the SDK's (#1756).

        Called wherever ``conn.tools`` is replaced (connect, reconnect,
        ``tools/list_changed``), in the same synchronous step, so no call can
        read the new listing before its taint is recorded. ``prefix`` is the
        connection's restart-only prefix, which composes the client's name.
        """
        if self._sdk_rewrite_disabled:
            return
        for t in tools:
            name = getattr(t, "name", None)
            if name is None or _is_sdk_text_wrapper_schema(getattr(t, "output_schema", None)):
                continue
            key = f"{prefix}__{name}"
            if key in self._sdk_schema_tainted:
                continue
            if len(self._sdk_schema_tainted) >= _SDK_SCHEMA_TAINT_CAP:
                self._sdk_rewrite_disabled = True
                self._sdk_schema_tainted.clear()
                logger.info(
                    "More than %d proxied tools have advertised an outputSchema other "
                    "than the SDK's text wrapper; the #1756 structuredContent rewrite "
                    "is off until restart",
                    _SDK_SCHEMA_TAINT_CAP,
                )
                return
            self._sdk_schema_tainted.add(key)

    def _sdk_rewrite_allowed(
        self, server: str, tool: str, *, pinned: _SdkRewritePin | None = None
    ) -> bool:
        """Whether ``tool``'s text copy may follow the compressed text (#1756).

        ``pinned`` is what the call was dispatched on (#1766). When the
        connection it names is no longer the one registered for ``server``, the
        client may know the tool by another name, so the value is kept; and the
        name checked is the one the call was dispatched under.
        """
        conn = self._connections.get(server)
        if conn is None or self._sdk_rewrite_disabled:
            return False
        if pinned is not None and pinned.conn is not conn:
            return False
        name = pinned.name if pinned is not None else f"{conn.config.prefix}__{tool}"
        if name in self._sdk_schema_tainted:
            return False
        return _is_sdk_text_wrapper_schema(self._tool_output_schema(server, tool))

    def _tool_output_schema(self, server: str, tool: str) -> Any:
        """The upstream ``outputSchema`` of ``tool`` in the ``conn.tools`` snapshot
        (``None`` for an unknown server or tool, or a tool that declares none)."""
        conn = self._connections.get(server)
        if conn is None:
            return None
        for t in conn.tools:
            if getattr(t, "name", None) == tool:
                return getattr(t, "output_schema", None)
        return None

    def _resolve_cache_ttl(self, server: str, tool: str, *, cfg_snap: ProxyConfig) -> float | None:
        """Effective response-cache TTL (seconds) for a ``(server, tool)`` call.

        Precedence mirrors ``_tool_cache_eligible``'s ``cache`` on/off override:

          1. explicit per-tool ``cache_ttl_seconds`` (``ToolOverrideConfig``),
          2. explicit per-server ``cache_ttl_seconds`` (``UpstreamServerConfig``),
          3. the global ``CacheConfig.default_ttl_seconds``.

        At levels 1-2, ``None`` means *inherit the next level* (NOT never-expires);
        only the global default's ``None`` means never-expires. Every level —
        per-tool, per-server, and the global default — is read from the caller's
        hot-reloaded ``cfg_snap``, so a TTL edit applies on the next call without
        a reconnect. An unknown server (direct dispatch / tests with no
        registered connection) falls back to the global, mirroring
        ``_tool_cache_eligible`` returning ``True`` on that path."""
        global_ttl = cfg_snap.cache.default_ttl_seconds
        conn = self._connections.get(server)
        if conn is None:
            return global_ttl
        srv_cfg = self._server_cfg(conn, cfg_snap)
        override = srv_cfg.tool_overrides.get(tool)
        if override is not None and override.cache_ttl_seconds is not None:
            return override.cache_ttl_seconds
        if srv_cfg.cache_ttl_seconds is not None:
            return srv_cfg.cache_ttl_seconds
        return global_ttl

    def _tool_cache_eligible(self, server: str, tool: str, *, cfg_snap: ProxyConfig) -> bool:
        """Whether a ``(server, tool)`` response may enter / be served from the
        response cache.

        Orthogonal to the privacy and transient-key store guards, which always
        apply in ``_store_cache`` regardless of this verdict. Resolution order:

          1. explicit per-tool ``cache`` override (``ToolOverrideConfig.cache``),
          2. explicit per-server ``cache`` override (``UpstreamServerConfig.cache``),
          3. the global ``CacheConfig.tool_annotation_policy`` applied to the
             upstream tool's ``readOnlyHint`` / ``destructiveHint``.

        An unknown server (direct dispatch / tests with no registered connection)
        is treated as eligible, preserving the pre-gate behavior on that path."""
        conn = self._connections.get(server)
        if conn is None:
            return True
        # Per-tool / per-server ``cache`` overrides ride the hot-reloaded
        # ``cfg_snap``, mirroring ``_resolve_tool_config`` — an override edited
        # after startup applies on the next call, same as the annotation POLICY
        # below. Tool *annotations*, by contrast, still come from the
        # ``conn.tools`` snapshot, refreshed only at connect/reconnect or on a
        # ``tools/list_changed`` notification (#557).
        srv_cfg = self._server_cfg(conn, cfg_snap)
        override = srv_cfg.tool_overrides.get(tool)
        if override is not None and override.cache is not None:
            return override.cache
        if srv_cfg.cache is not None:
            return srv_cfg.cache

        policy = cfg_snap.cache.tool_annotation_policy
        if policy == "ignore":
            return True
        ann = self._tool_annotations(conn, tool)
        read_only = getattr(ann, "read_only_hint", None)
        destructive = getattr(ann, "destructive_hint", None)
        if policy == "strict":
            # Only an explicit read-only declaration qualifies; a missing
            # readOnlyHint defaults to may-mutate per the MCP spec.
            return read_only is True
        # conservative: cache unless the tool self-declares as a writer.
        # NOTE — contradictory annotations (readOnlyHint=True AND
        # destructiveHint=True) are treated as a writer ON PURPOSE, deviating
        # from the spec-literal reading (the MCP spec scopes destructiveHint to
        # readOnlyHint=false tools, under which an explicit read-only claim
        # would win). A tool contradicting itself is a mis-annotation signal,
        # and the failure directions are asymmetric: trusting the read-only
        # claim on a sloppily-annotated writer replays its side effect from
        # cache, while distrusting it merely costs one tool a cache slot — an
        # operator who knows better can force it back with a per-tool
        # ``cache: true``. Pinned by test_destructive_wins_over_read_only_claim.
        return not (read_only is False or destructive is True)

    def _tool_idempotent_for_retry(self, server: str, tool: str, *, cfg_snap: ProxyConfig) -> bool:
        """Whether an ambiguously failed call may be re-invoked safely.

        A per-attempt timeout cancels OUR wait, not the upstream execution — the
        request may already have committed its side effect, so re-invoking a
        non-read-only tool manufactures duplicate writes the client never asked
        for. This gate is deliberately NOT ``_tool_cache_eligible``:

        - An explicit ``cache: true`` override still counts as the operator's
          "effectively read-only" assertion (a coherent replay-safety claim),
          but ``cache: false`` — documented for *volatile read* tools — says
          nothing about replay safety and falls through to the annotations
          instead of needlessly killing their timeout-retry.
        - Under BOTH ``strict`` and ``conservative`` annotation policies only an
          explicit ``readOnlyHint=True`` (without a contradicting
          ``destructiveHint=True``) qualifies. ``conservative`` is
          strict-shaped here on purpose: a conservative *cache* verdict serves
          a stored response (no re-execution), while a conservative *retry*
          verdict would RE-EXECUTE an unknown tool's side effect — the failure
          directions are not symmetric, so unknown means don't replay.
        - ``policy == "ignore"`` is unsafe by default. Ignoring annotations is
          not an affirmative idempotency statement; operators can opt a tool
          in with ``cache: true`` when they know replay is safe.

        Unknown servers are unsafe: absence of evidence never authorizes a
        side-effecting retry.
        """
        conn = self._connections.get(server)
        if conn is None:
            return False
        # Overrides ride the hot-reloaded ``cfg_snap`` (same as
        # ``_tool_cache_eligible``): an operator's replay-safety assertion
        # applies on the next call, not the next reconnect.
        srv_cfg = self._server_cfg(conn, cfg_snap)
        override = srv_cfg.tool_overrides.get(tool)
        if override is not None and override.cache is not None:
            if override.cache is True:
                return True
            # ``cache: false`` set per-tool: fall through to annotations, and
            # skip the per-server override (the per-tool setting shadows it,
            # mirroring the cache-eligibility precedence).
        elif srv_cfg.cache is True:
            return True

        policy = cfg_snap.cache.tool_annotation_policy
        if policy == "ignore":
            return False
        ann = self._tool_annotations(conn, tool)
        read_only = getattr(ann, "read_only_hint", None)
        destructive = getattr(ann, "destructive_hint", None)
        return read_only is True and destructive is not True

    def _invalidate_disabled_cache(
        self,
        server: str,
        tool: str,
        cache_args: dict[str, Any],
        *,
        cfg_snap: ProxyConfig,
        context_query: str | None = None,
    ) -> None:
        """Best-effort delete of any cached row for ``(server, tool, cache_args)``
        when the resolved TTL is ``<= 0`` (caching disabled), for a non-text /
        mixed response.

        The store-side ``ttl<=0`` self-heal in ``ProxyCache.set`` only runs on the
        TEXT store path (the store is gated text-only). A non-text / mixed response
        never reaches it, so a row left behind by an EARLIER text response for the
        same key survives — and once the TTL is raised back within that row's frozen
        window the lookup serves the stale text (#541). Resolving the TTL is a
        config read (no I/O); the DELETE runs only on the ``ttl<=0`` path, bounded
        to the non-text calls that actually occur — preserving #536's zero-I/O
        posture for the steady-state text / no-row disabled-cache path.

        The key fingerprint is computed HERE (cold path only) rather than by
        callers, keeping the steady-state paths free of the resolve. The DELETE
        therefore targets the current query+fingerprint row only; rows stored
        under other fingerprints are unreachable by any current lookup anyway.
        """
        if self._cache is None:
            return
        # A call on the disabled-cache path pinned both values before its
        # first await (#1773); anything else resolves them here, as before.
        pin = _DISABLED_CACHE_PIN.get()
        pinned_fp: str | None = None
        if pin is not None and pin[0] == server and pin[1] == tool:
            ttl, pinned_fp = pin[2], pin[3]
        else:
            ttl = self._resolve_cache_ttl(server, tool, cfg_snap=cfg_snap)
        if ttl is not None and ttl <= 0:
            try:
                self._cache.invalidate(
                    server,
                    tool,
                    cache_args,
                    context_query=context_query,
                    config_fingerprint=(
                        pinned_fp
                        if pinned_fp is not None
                        else self._cache_key_fingerprint(server, tool, cfg_snap=cfg_snap)
                    ),
                )
            except Exception:
                logger.warning(
                    "Cache invalidation failed for %s/%s — response unaffected",
                    server,
                    tool,
                    exc_info=True,
                )

    def _record_unstorable_response(
        self, server: str, tool: str, *, cache_miss_recorded: bool
    ) -> None:
        """Count a cache miss whose response the store refuses, against the
        miss this call recorded.

        ``cache_miss_recorded`` is ``True`` only when ``_call_tool_guarded``
        counted a miss for this call at lookup. Force-forwarded calls (no
        cache, ttl<=0, cache-ineligible) and direct ``_call_tool_inner``
        callers count no miss, so they count no unstorable outcome either.
        The lookup gate is not evaluated again here: tool annotations (and,
        when the snapshot lacks the server, its config) can change while the
        call is in flight, and a gate read at completion would then count an
        unstorable outcome with no miss, or drop the outcome of one (#1473).
        """
        if cache_miss_recorded:
            self.tracker.record_cache_unstorable(server=server, tool=tool)

    def _store_cache(
        self,
        *,
        server: str,
        tool: str,
        cache_args: dict[str, Any],
        comp: CompressionResult,
        non_text_content: list,
        structured_content: dict[str, Any] | None,
        result_meta: dict[str, Any] | None,
        cfg_snap: ProxyConfig,
        context_query: str | None,
        config_fingerprint: str,
        connection_identity_matches: bool,
        source_response_chars: int,
        text_block_metadata: dict[str, Any] | None,
        cache_miss_recorded: bool,
        postprocess_retry_required: bool = False,
        sdk_text_copy_shortened: bool = False,
    ) -> Callable[[], None] | None:
        """Stage 5: best-effort cache store of the PRE-surfacing ``comp.compressed``
        (so memories stay fresh and surfacing re-runs on a hit).

        A change to what may be stored here — these gates and the INDEX/EXTRACT
        outcomes behind ``postprocess_retry_required`` — or to what a stored row
        holds, for unchanged settings, needs a ``cache._KEY_SCHEMA_VERSION``
        bump (rule above that constant).

        Split in two (#1329): the decision runs here and counts an unstorable
        outcome at once, so the call's metrics write, which runs next, carries
        it with the miss; the cache write or invalidation it decided on is
        returned, for the caller to run after that metrics write, so the entry's
        TTL still starts when the response is complete. ``None`` when there is
        nothing to write. Once a branch below refuses the store, it counts an
        unstorable outcome only when ``cache_miss_recorded`` says this call
        counted a miss at lookup (#1473). The completion-time ttl and
        eligibility checks are not used for that count, but they still come
        before the five branches that follow them (credential refused,
        progressive passthrough, selective store error, transient key,
        rewritten SDK text copy): a response they skip reaches none of those
        and counts nothing.

        Successful text responses may include JSON-safe result-level
        ``structuredContent``/``_meta``; cache v6 stores and reconstructs that
        envelope. Non-text/mixed content remains unstorable. Rows written here
        are marked ``envelope_safe`` by ``ProxyCache.set``.

        Cache writes are an optional fast-path: a SQLite lock timeout, disk full,
        or any other store error must NOT propagate to the agent and discard a
        successful upstream response — log and continue.

        A response from a tool the cache-eligibility gate rejects
        (``_tool_cache_eligible``: a self-declared writer under the conservative/
        strict annotation policy, or an explicit ``cache: false`` override) is
        skipped too — the lookup path in ``_call_tool_guarded`` mirrors this so the
        tool is neither stored nor served. Beyond that, these responses are
        deliberately NOT cached even for an eligible tool:

        - ``comp.progressive_passthrough_on_error`` — a transient-store-failure
          passthrough. Caching it would pin the degraded (non-chunked) response
          for the cache TTL and suppress progressive delivery on identical calls
          even after the store recovers.
        - ``comp.selective_store_error`` — the SELECTIVE/HYBRID analogue: a
          pending-store write failed and the response degraded to a boundary-aware
          truncation. Caching the lossy truncation would pin it for the TTL and
          suppress the chunk-TOC protocol on identical calls after recovery.
        - one embedding a TRANSIENT retrieval key (progressive first-chunk,
          SELECTIVE/HYBRID TOC): ``compressed`` is a pointer into the process-local
          pending store, whose key dies on restart/eviction or its shorter TTL
          (progressive 1800s / selective 300s) well before the cache TTL (3600s).
          A later cache hit would hand back a dead ``stm_proxy_read_more`` /
          ``stm_proxy_select_chunks`` key.
        - ``sdk_text_copy_shortened`` — the response carries the SDK's
          ``{"result": <text>}`` copy and compression shortened the text
          (#1756), whether the copy was rewritten or kept. A rewritten row's
          privacy scan would no longer see the upstream value; a kept row would
          hand the full body beside the compressed text to a later call made
          after the tool gained the SDK's schema. A hit re-checks neither, so
          neither is stored.

        Skipping the store makes the next identical call re-run the pipeline;
        for a response that carried a transient key, that mints a fresh, live one. A progressive first chunk this manager produced is
        recognized by ``comp.progressive_key_issued``, set where the key is minted.
        Text from upstream is checked by ``response_carries_transient_key``, shared
        with the startup legacy purge in ``ProxyCache.initialize``: a progressive
        footer counts only together with its ``stm_proxy_read_more(key=...)`` call,
        so content that merely quotes the footer is cached, while a continuation
        from another STM proxy upstream is not (#1046). A false positive only costs
        one un-cached response, never correctness.

        The key uses ``cache_args`` — the call's arguments as the client sent them,
        taken before STM injects its own ``_trace_id`` for the internal consumers —
        never that injected copy; otherwise every entry is keyed on a per-request
        hex and is unreachable by any future lookup (hit rate structurally 0%).
        """
        cache = self._cache
        if cache is None:
            return None
        if not connection_identity_matches:
            # A failed hot edit can deliberately serve the previous connection.
            # That response must not become a cache hit for the requested one.
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            return lambda: self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
        if postprocess_retry_required:
            # Cache hits bypass INDEX/EXTRACT. Keep failed sync work and
            # not-yet-resolved background work retryable on the next call.
            # Under a disabled cache, still delete a stale row from an earlier
            # positive TTL, like the other refusing branches (#541, #1767).
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            return lambda: self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
        if non_text_content:
            # A non-text / mixed response is never stored because the cache row
            # contract cannot reproduce arbitrary content blocks and ordering.
            # Text-only result envelopes are handled below.
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            return lambda: self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
        cache_ttl = self._resolve_cache_ttl(server, tool, cfg_snap=cfg_snap)
        if cache_ttl is not None and cache_ttl <= 0:
            # Caching is disabled (resolved ttl<=0): a text response is never
            # stored either — every branch below would either skip the store or
            # call ``set(ttl<=0)`` (which only deletes). Collapse them here so a
            # stale prior positive-TTL row is invalidated regardless of the skip
            # reason (cache-ineligible / progressive passthrough / transient key),
            # not only on the path that happens to reach ``set`` (#541; surfaced
            # by the codex review of #550).
            return lambda: self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
        if not self._tool_cache_eligible(server, tool, cfg_snap=cfg_snap):
            logger.debug(
                "Skipping cache store for %s/%s: tool is not cache-eligible "
                "(mutating tool under the annotation policy, or cache override=false)",
                server,
                tool,
            )
        elif comp.credential_store_refused:
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            logger.debug(
                "Skipping cache store for %s/%s: a persistent pending store "
                "refused this credential-bearing response",
                server,
                tool,
            )
        elif comp.progressive_passthrough_on_error:
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            logger.debug(
                "Skipping cache store for %s/%s: progressive passthrough "
                "degradation (transient store failure)",
                server,
                tool,
            )
        elif comp.selective_store_error:
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            logger.debug(
                "Skipping cache store for %s/%s: selective/hybrid truncate "
                "degradation (transient store failure)",
                server,
                tool,
            )
        elif (
            comp.transient_key_issued
            or comp.progressive_key_issued
            or response_carries_transient_key(comp.compressed)
        ):
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            logger.debug(
                "Skipping cache store for %s/%s: response carries a transient "
                "retrieval key (progressive/selective TOC)",
                server,
                tool,
            )
        elif sdk_text_copy_shortened:
            # See ``sdk_text_copy_shortened`` above (#1756).
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            logger.debug(
                "Skipping cache store for %s/%s: the response carries the SDK's "
                "text copy of a shortened text",
                server,
                tool,
            )
        else:

            def _write() -> None:
                try:
                    cache.set(
                        server,
                        tool,
                        cache_args,
                        comp.compressed,
                        ttl_seconds=cache_ttl,
                        context_query=context_query,
                        config_fingerprint=config_fingerprint,
                        structured_content=structured_content,
                        meta=result_meta,
                        source_response_chars=source_response_chars,
                        text_block_metadata=text_block_metadata,
                    )
                except Exception:
                    logger.warning(
                        "Cache store failed for %s/%s — response unaffected",
                        server,
                        tool,
                        exc_info=True,
                    )

            return _write
        return None

    async def _call_tool_inner(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        trace_id: str | None = None,
        cfg_snap: ProxyConfig,
        config_fp: str | None = None,
        cache_miss_recorded: bool = False,
        dispatch_pin: _SdkRewritePin | None = None,
    ) -> str | list | CallToolResult:
        # Public entry point ``call_tool`` generates the trace_id and passes
        # it in so it can match the enclosing Langfuse span. Direct callers
        # (tests and internal dispatch) that don't care about tracing omit
        # the argument and we generate one here.
        if trace_id is None:
            trace_id = uuid.uuid4().hex[:16]
        logger.debug("trace_id=%s server=%s tool=%s", trace_id, server, tool)

        # Snapshot config once to avoid intra-request inconsistency from
        # hot-reload changing the config between accesses.
        # ``_call_tool_guarded`` passes ITS snapshot in so the Stage-5 store
        # keys on the same fingerprint the (missed) lookup used — otherwise a
        # hot reload landing between the two reads would store under a key the
        # stampede lock isn't holding. Required, not defaulted: an omitted
        # snapshot is exactly the #871 split, and a silent live-read fallback
        # would make that indistinguishable from correct code at the call site.

        # Extract _context_query before forwarding. Coerce non-str values to
        # None at the single extraction point — the cache-hit path already
        # sanitizes this way, and without the mirror here the same malformed
        # argument reaches scorers/compressors raw on a miss but is dropped on
        # a hit, so whether it raises depends on cache state.
        raw_context_query = arguments.get("_context_query") if arguments else None
        context_query = raw_context_query if isinstance(raw_context_query, str) else None
        upstream_args = (
            {k: v for k, v in arguments.items() if k != "_context_query"} if arguments else {}
        )
        # Cache-key fingerprint of the resolved compression settings, paired
        # with ``context_query`` everywhere a key is derived below (store +
        # disabled-cache invalidations).
        if config_fp is None:
            config_fp = self._cache_key_fingerprint(server, tool, cfg_snap=cfg_snap)

        # Cache lookup, hit path, and miss accounting are all owned by
        # ``_call_tool_guarded``: a hit returns there, an ELIGIBLE miss is
        # recorded there, and the ineligible / no-cache paths intentionally
        # record nothing. By the time we reach here the call is already past that
        # gate, so we just proceed with the upstream fetch. Direct callers (tests)
        # that invoke ``_call_tool_inner`` bypass the lookup and therefore the
        # miss counter too, matching the no-lookup semantics. An unstorable
        # outcome is counted only against that miss: ``cache_miss_recorded``
        # carries it from the lookup (``True`` only at the guarded eligible-miss
        # exit), so no count here re-reads the lookup gate (#1473).

        # Pin the identity paired with the lookup key before any await. The
        # connection may be replaced (or cleared by stop()) before storage.
        cache_identity = _connection_cache_identity(
            self._server_cfg(self._connections[server], cfg_snap)
        )
        # ``call_tool`` pins the #1756 rewrite's name and connection at
        # dispatch (#1766); a direct caller is pinned here, before any await.
        if dispatch_pin is None:
            dispatch_conn = self._connections[server]
            dispatch_pin = _SdkRewritePin(
                conn=dispatch_conn, name=f"{dispatch_conn.config.prefix}__{tool}"
            )

        # Snapshot the args BEFORE STM injects its ``_trace_id`` below. This
        # snapshot is both what the upstream receives and the cache key: the
        # client's arguments as sent, a ``_trace_id`` of the client's own
        # included. The cache lookup used those same args; if cache.set used the
        # injected copy, every stored entry would be keyed on a per-request
        # random hex and unreachable by any future lookup (hit rate structurally
        # 0%). The upstream gets STM's trace id in the request ``_meta`` instead
        # (``_fetch_upstream``), never as an argument (#1813).
        cache_args = {**upstream_args}

        # The internal stage-4 consumers (surfacing, auto-index, extraction)
        # receive STM's trace id in their argument dict, replacing a client's
        # own ``_trace_id`` there; this copy does not go on the wire.
        if trace_id is not None:
            upstream_args["_trace_id"] = trace_id

        # ── Stage 1: UPSTREAM FETCH ──
        # Bounded retry + reconnect with per-attempt and overall deadlines.
        # Returns the upstream result or raises after recording the failure
        # metric (and ``_mark_recorded``-ing the exception so the outer
        # ``call_tool`` does not double-record). ``conn``/``cfg``/``delay`` are
        # owned entirely by the helper — nothing after the fetch reads them.
        # Traced here at the call site rather than inside the helper: the span
        # must cover the whole retry/reconnect loop, and this is the one place
        # that is true regardless of how the helper returns or raises. It is
        # the split a call-graph consumer cares about — upstream time versus
        # STM pipeline time.
        with traced("upstream_rpc", metadata={"server": server, "tool": tool}):
            # The slot is filled by the bounded stream when it delivers the
            # reply to the request sent inside this block, correlated by
            # request id (#957). It stays empty for a session that was never
            # wrapped, which is what keeps the measurement below alive there.
            with measured_response() as response_size:
                fetched = await self._fetch_upstream(
                    server, tool, cache_args, trace_id=trace_id, cfg_snap=cfg_snap
                )
                result = fetched.result

        # A reply that lands after stop() is refused here, for every response
        # shape alike, rather than at whichever later stage first reads the
        # cleared registry.
        self._connection_or_stopping(server)

        # ``max_upstream_bytes`` caps the inbound MCP envelope (docs/configuration.md),
        # and for a correlated response the wire check already measured exactly
        # those bytes. Compare that measurement against THIS call's pinned
        # snapshot rather than trusting the limit the stream happened to apply:
        # a hot reload can move the live limit mid-call, but the number held
        # here is the envelope's own size, which no reload changes. Measure the
        # parsed result only when there is no such measurement to compare —
        # note the two differ slightly, since validation fills in defaults the
        # wire may omit, so this branch is a fallback and not a second opinion.
        envelope_bytes = response_size.envelope_bytes
        if envelope_bytes is None or envelope_bytes > cfg_snap.max_upstream_bytes:
            result_bytes = (
                envelope_bytes
                if envelope_bytes is not None
                else await json_utf8_size_async(result, limit=cfg_snap.max_upstream_bytes)
            )
            if result_bytes > cfg_snap.max_upstream_bytes:
                msg = (
                    f"Upstream '{server}/{tool}' response exceeded "
                    f"max_upstream_bytes={cfg_snap.max_upstream_bytes}"
                )
                logger.warning(msg)
                self.tracker.record_error(
                    CallMetrics(
                        server=server,
                        tool=tool,
                        original_chars=0,
                        compressed_chars=0,
                        is_error=True,
                        error_category=ErrorCategory.OVERSIZE,
                        error_message=msg[:MAX_ERROR_MESSAGE_CHARS],
                        trace_id=trace_id,
                    )
                )
                self._invalidate_disabled_cache(
                    server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
                )
                from mcp.server.mcpserver.exceptions import ToolError

                exc = ToolError(msg)
                _mark_recorded(exc)
                _mark_cache_invalidated(exc)
                raise exc

        # ── Stage 2: INGEST SCRUB (lone surrogates) ──
        # Escape here, once, rather than at each place the text is later
        # serialized. The MCP SDK decodes a legal ``"\ud800"`` escape out of the
        # upstream's wire JSON into a raw code unit, in whichever string field
        # it appears, and the model's ``model_dump_json()`` then refuses to
        # serialize it — so the alternative to escaping is discarding a
        # successful response. Placed BEFORE ``_shape_response`` because several
        # consumers never go through it: the ``isError`` branch returns the
        # upstream object itself, non-text blocks pass through verbatim, the
        # first text block's ``_meta``/``annotations`` survive via
        # ``model_copy``, and ``structuredContent``/``meta`` bypass shaping on
        # their way to the client and to the cache envelope (#761, #1101) —
        # except the SDK's text copy, which follows the compressed text when the
        # rewrite is allowed (#1756).
        # That match is read here, before the scrub, so the scrub cannot make
        # two fields equal that the upstream sent different.
        sdk_text_wrapper = _is_sdk_text_wrapper(result)
        _scrub_result_surrogates(result)

        # ── Stage 3: SHAPE (text/non-text split + max_upstream_chars guard) ──
        # The helper records no metrics and performs no return; when no text
        # remains it signals the early-exit via ``shaped.passthrough`` and the
        # orchestrator owns the metric write + return shape (R8).
        shaped = self._shape_response(result, server, tool, cfg_snap=cfg_snap)
        non_text_content = shaped.non_text_content
        original_text = shaped.original_text
        # Result-level envelope fields (MCP: ``structuredContent`` and
        # ``_meta``, exposed as ``meta`` on the pydantic model). Both are
        # ``dict | None`` per spec; the isinstance narrowing tolerates fakes
        # that model only ``content``/``isError`` (SimpleNamespace misses the
        # attribute, MagicMock fabricates a truthy non-dict) as well as
        # spec-noncompliant upstreams. When either field is present the
        # return shape below is a full ``CallToolResult`` so the fields reach
        # the client verbatim, the SDK's text copy aside (#1756, after
        # COMPRESS). Cache v6 reproduces them for successful text-only
        # results; mixed/non-text envelopes remain live-call-only.
        raw_structured = getattr(result, "structured_content", None)
        raw_meta = getattr(result, "meta", None)
        structured_content: dict[str, Any] | None = (
            raw_structured if isinstance(raw_structured, dict) else None
        )
        result_meta: dict[str, Any] | None = raw_meta if isinstance(raw_meta, dict) else None
        has_result_envelope = structured_content is not None or result_meta is not None

        # The isError check runs BEFORE the no-text passthrough early-return:
        # a non-text-only (or empty-content) error must surface as an error,
        # not as a passthrough success (previously it leaked as one).
        if result.is_error:
            self.tracker.record_error(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=len(original_text),
                    compressed_chars=len(original_text),
                    is_error=True,
                    error_category=ErrorCategory.UPSTREAM_ERROR,
                    error_message=_upstream_error_row_text(result),
                    trace_id=trace_id,
                )
            )
            # The error returns before the Stage-5 store, so an error under a
            # disabled cache (ttl<=0) would otherwise leave a prior cached
            # text row for this key live. Invalidate every error shape.
            self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
            # Preserve the complete MCP error envelope. Raising FastMCP's
            # ToolError would collapse it to one text block and discard
            # images/resources, annotations, structuredContent, and _meta.
            if isinstance(result, mcp_types.CallToolResult):
                return result
            content: list[dict[str, Any]] = []
            for block in result.content or []:
                dumped = block.model_dump(by_alias=True) if hasattr(block, "model_dump") else None
                if isinstance(dumped, dict):
                    content.append(dumped)
                elif getattr(block, "type", None) == "text":
                    content.append({"type": "text", "text": getattr(block, "text", "")})
                else:
                    content.append(vars(block))
            return mcp_types.CallToolResult(
                content=content,
                structured_content=structured_content,
                _meta=result_meta,
                is_error=True,
            )

        tc = self._resolve_tool_config(server, tool, proxy_cfg=cfg_snap)
        text_blocks = [block for block in result.content or [] if block.type == "text"]
        native_bypass = tc.delivery_format == "structured" and (
            structured_content is not None or bool(non_text_content)
        )
        metadata_bypass = False
        if not native_bypass and len(text_blocks) > 1:
            # Blocks that all carry the same annotations and no block _meta
            # are joined like one annotated block (#1120), but only where the
            # join moves nothing else: a legacy delivery (a structured frame
            # would count the copied annotations against the initial budget),
            # text-only content (an image keeps the caption beside it), and no
            # result-level structuredContent or _meta, read before any
            # narrowing (either may point at a block position the join
            # removes). A block carrying _meta decides the bypass before any
            # annotation is read, so its _meta is never copied; the other
            # gates are checked next, and the comparison reads each block's
            # annotation fields without dumping or copying anything and stops
            # at the first block that differs. A mismatch means some block
            # carries annotations the others do not, or a shape the gate does
            # not read (a subclass, a retained extra); blocks that pass the
            # gate's shape checks and all carry none compare equal and take the
            # normal path as before.
            if any(
                isinstance(block, mcp_types.TextContent) and block.meta is not None
                for block in text_blocks
            ):
                metadata_bypass = True
            elif (
                tc.delivery_format == "legacy"
                and len(text_blocks) == len(result.content or [])
                and raw_structured is None
                and raw_meta is None
            ):
                metadata_bypass = not _shared_block_independent_metadata(text_blocks)
            else:
                metadata_bypass = any(_text_block_metadata(block) for block in text_blocks)
        if text_blocks and (native_bypass or metadata_bypass):
            # Combining blocks can assign one block's audience or metadata to
            # another's text. Preserve this response's boundaries instead of
            # compressing/surfacing/indexing it as a single string. Cleaning
            # rewrites one string without moving text between strings, so each
            # block is cleaned on its own: markup and repeats inside a block
            # go, and a paragraph repeated in another block stays, since that
            # block may be addressed to another audience. As on the normal
            # path, max_upstream_chars bounds the raw text before the cleaner
            # reads it.
            # Native structured/non-text bodies likewise keep their upstream
            # schema and blocks. Share the bounded-text path and cache accounting
            # instead of maintaining a second unbounded early-return branch.
            upstream_left = cfg_snap.max_upstream_chars
            upstream_cut = False
            original_chars = 0
            cleaned_blocks: list[str] = []
            with traced(
                "proxy_call_clean",
                metadata={"server": server, "tool": tool},
            ):
                _t0 = _time.monotonic()
                for text_block in text_blocks:
                    text = text_block.text or ""
                    original_chars += len(text)
                    if len(text) > upstream_left:
                        text = text[:upstream_left]
                        upstream_cut = True
                    upstream_left -= len(text)
                    cleaned_blocks.append(self._clean_content(text, tc.cleaning))
                _clean_ms = (_time.monotonic() - _t0) * 1000
            cleaned_chars = sum(len(text) for text in cleaned_blocks)
            # Nothing compresses this path, so the tool's char budget caps the
            # cleaned text instead; a token budget applies through its nominal
            # char conversion, even in unicode estimation mode. A budget cut's
            # notice counts against the budget, as TRUNCATE's suffix does; the
            # guard's notice follows the text, as it does on the normal path.
            cap = tc.max_chars
            remaining = cap
            notice = None
            if cleaned_chars > cap:
                budget_field = (
                    "max_result_tokens" if tc.token_budget is not None else "max_result_chars"
                )
                reason = (
                    "upstream structured/non-text payloads"
                    if native_bypass
                    else "text blocks with metadata"
                )
                notice = (
                    f"[response truncated to {cap} chars: {reason} "
                    f"are not compressed; raise {budget_field} for this tool to "
                    "receive more]"
                )
                if len(notice) >= cap:
                    notice = "…"
                remaining = cap - len(notice)
            elif upstream_cut:
                notice = (
                    f"[response truncated to {cfg_snap.max_upstream_chars} chars at "
                    "max_upstream_chars guard — upstream returned an oversized payload]"
                )
            preserved: list = []
            delivered_chars = 0
            cleaned_iter = iter(cleaned_blocks)
            for block in result.content or []:
                if block.type != "text":
                    preserved.append(block)
                    continue
                bounded = next(cleaned_iter)[:remaining]
                remaining -= len(bounded)
                delivered_chars += len(bounded)
                if hasattr(block, "model_copy"):
                    preserved.append(block.model_copy(update={"text": bounded}))
                else:
                    preserved.append(mcp_types.TextContent(type="text", text=bounded))
            if notice is not None:
                preserved.append(mcp_types.TextContent(type="text", text=notice))
                delivered_chars += len(notice)
            # Labelled so readers can tell this path apart (#1122): the tuner
            # drops it, since no compressor or retention floor ran. The row is
            # on the initial-response basis — ``delivered_chars`` is the text
            # this one response carried, notice included, and nothing is
            # surfaced or read further — so stats count it as classified.
            # The unstorable count goes first, so this call's metrics write
            # carries it together with the miss (#1329).
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            self.tracker.record(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=original_chars,
                    compressed_chars=delivered_chars,
                    cleaned_chars=cleaned_chars,
                    original_tokens=max(1, int(original_chars / 3.5)) if original_chars > 0 else 0,
                    compressed_tokens=(
                        max(1, int(delivered_chars / 3.5)) if delivered_chars > 0 else 0
                    ),
                    clean_ms=_clean_ms,
                    trace_id=trace_id,
                    compression_strategy=(
                        STRUCTURED_BYPASS_STRATEGY if native_bypass else METADATA_BYPASS_STRATEGY
                    ),
                    strategy_auto_selected=False,
                    compression_accounting="initial_response_v1",
                    context_query_source=context_query_source(context_query),
                    surfacing_added_chars=0,
                )
            )
            self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
            return mcp_types.CallToolResult(
                content=preserved,
                structured_content=structured_content,
                _meta=result_meta,
            )

        if shaped.passthrough is not None:
            # Both passthrough shapes are live upstream calls, so both record the
            # 0/0 metric — otherwise an eligible empty response would carry a
            # recorded miss + unstorable count with no matching call, breaking
            # the ``total_invocations = total_calls + cache_hits + total_errors``
            # reconciliation (#558; deliberately supersedes the R8 "empty
            # records nothing" pin).
            #
            # Neither shape is ever stored; count the store refusal against the
            # miss already recorded (#558) — before the metrics write, so that
            # write carries both (#1329) — and mirror the mixed-branch
            # invalidation in ``_store_cache`` so a stale prior text row for
            # this key is dropped while caching is disabled (#541).
            self._record_unstorable_response(server, tool, cache_miss_recorded=cache_miss_recorded)
            self.tracker.record(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=0,
                    compressed_chars=0,
                    trace_id=trace_id,
                    surfacing_added_chars=0,
                )
            )
            self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
            if has_result_envelope:
                # A structured-only / meta-only response is a real result, not
                # an empty one — return the envelope (content preserved as-is,
                # possibly []) instead of the sentinel or a bare list that
                # would drop the fields. ``_meta=`` is the pydantic alias
                # (``populate_by_name`` is unset on mcp types).
                return mcp_types.CallToolResult(
                    content=list(non_text_content),
                    structured_content=structured_content,
                    _meta=result_meta,
                )
            if shaped.passthrough.has_non_text:
                return non_text_content
            return "[empty response]"

        # ── Stage 1: CLEAN ──
        # The cleaner gets the block lengths with ``original_text``, so markup
        # removal matches stay within one block: an element that opens in one
        # block and closes in a later one is no longer removed as one match
        # with the text of both blocks between its tags (#1531). Fence/generic protection,
        # paragraph dedup, link-flood collapse and whitespace normalization
        # still read the joined text — several text blocks reach this stage
        # only when none carries metadata or all share the same annotations
        # (the gate above, #1120), and they leave as one merged block.
        with traced(
            "proxy_call_clean",
            metadata={"server": server, "tool": tool},
        ):
            _t0 = _time.monotonic()
            cleaned = self._clean_shaped_text(shaped, tc.cleaning)
            _clean_ms = (_time.monotonic() - _t0) * 1000

        # ── Stages 2+3: COMPRESS (or PROGRESSIVE) + SURFACE ──
        # ``comp.scorer_fallback`` is captured inside ``_compress_and_surface`` via
        # ``scorer_fallback_scope``, isolating attribution to this request's own
        # compression work (including cached SELECTIVE/HYBRID scorers and
        # ratio-guard fallback tiers) without process-shared counter cross-talk.
        try:
            response_budget = _response_budget(cleaned, tc)
            frame_budget = (
                response_budget[0] if tc.delivery_format == "structured" else tc.max_chars
            )
            # The fitter serializes a plain TextContent/CallToolResult. Reserve
            # any extra upstream text/result metadata retained by final assembly.
            # Owned continuations repeat only the text block's metadata, and
            # their reader subtracts its size from the stored full limit.
            metadata_overhead = 0
            if tc.delivery_format == "structured":
                empty_base = mcp_types.CallToolResult(
                    content=[mcp_types.TextContent(type="text", text="")]
                )
                template = shaped.first_text_content
                empty_preserved = mcp_types.CallToolResult(
                    content=[
                        template.model_copy(update={"text": ""})
                        if isinstance(template, mcp_types.TextContent)
                        else mcp_types.TextContent(type="text", text="")
                    ],
                    _meta=result_meta,
                )
                metadata_overhead = max(
                    0,
                    len(wire_json(empty_preserved)) - len(wire_json(empty_base)),
                )
            with delivery_scope(
                tc.delivery_format,
                max(1, frame_budget - metadata_overhead),
                continuation_budget=frame_budget,
                text_block=functools.partial(_continued_text_block, shaped.first_text_content),
            ):
                comp = await self._compress_and_surface(
                    server=server,
                    tool=tool,
                    upstream_args=upstream_args,
                    cleaned=cleaned,
                    tc=tc,
                    cfg_snap=cfg_snap,
                    context_query=context_query,
                    trace_id=trace_id,
                    response_budget=response_budget,
                )
        except DeliveryError as exc:
            self.tracker.record_error(
                CallMetrics(
                    server=server,
                    tool=tool,
                    original_chars=len(original_text),
                    compressed_chars=0,
                    is_error=True,
                    error_category=ErrorCategory.DELIVERY,
                    error_message=exc.code,
                    trace_id=trace_id,
                )
            )
            self._invalidate_disabled_cache(
                server, tool, cache_args, cfg_snap=cfg_snap, context_query=context_query
            )
            # Proxied tools advertise the upstream outputSchema. STM-owned
            # errors must not supply a different structuredContent under it.
            return error_result(exc.code, str(exc), owned=False)

        # Unpack the fields the metrics record and the INDEX stage read. The
        # cache store reads ``comp`` directly (compressed + the cache-skip flag),
        # so those two are not unpacked here.
        surfaced = comp.surfaced
        compressed_chars_for_metrics = comp.compressed_chars_for_metrics
        metrics_strategy = comp.metrics_strategy
        ratio_violation = comp.ratio_violation
        surfacing_on_progressive_ok = comp.surfacing_on_progressive_ok
        surface_error = comp.surface_error
        _compress_ms = comp.compress_ms
        _surface_ms = comp.surface_ms

        structured_delivery = tc.delivery_format == "structured" and isinstance(
            comp.compressed, DeliveryText
        )
        if structured_delivery:
            assert isinstance(comp.compressed, DeliveryText)
            # Index frontmatter/notices and metrics share the same serialized
            # base-result basis, including retained upstream metadata.
            compressed_chars_for_metrics = (
                delivery_size(comp.compressed.descriptor, owned=False) + metadata_overhead
            )

        # ── Stage 4: INDEX (optional) + Stage 4b: EXTRACT (optional) ──
        idx = await self._run_index_stage(
            server=server,
            tool=tool,
            upstream_args=upstream_args,
            tc=tc,
            cfg_snap=cfg_snap,
            cleaned=cleaned,
            original_text=original_text,
            surfaced=surfaced,
            compressed_chars_for_metrics=compressed_chars_for_metrics,
            context_query=context_query,
        )
        final_result = idx.final_result
        index_ok = idx.index_ok
        index_error = idx.index_error
        chunks_indexed = idx.chunks_indexed

        ext = await self._run_extract_stage(
            server=server,
            tool=tool,
            upstream_args=upstream_args,
            tc=tc,
            cfg_snap=cfg_snap,
            cleaned=cleaned,
            context_query=context_query,
        )
        extract_ok = ext.ok
        extract_error = ext.error

        prepared_output: str | list | mcp_types.CallToolResult
        sdk_text_copy_shortened = False
        if structured_delivery:
            assert isinstance(comp.compressed, DeliveryText)
            descriptor = dict(comp.compressed.descriptor)
            supplements = {
                k: v for k, v in {"surfacing": comp.surfaced, "indexing": idx.notice}.items() if v
            }
            if supplements:
                descriptor["supplements"] = supplements
            prepared_output = delivery_result(descriptor, owned=False)
            prepared_output.meta = result_meta
            template = shaped.first_text_content
            if template is not None and hasattr(template, "model_copy"):
                prepared_output.content[0] = template.model_copy(
                    update={"text": delivery_json(descriptor)}
                )
        else:
            # The SDK's ``{"result": <text>}`` copy would hand the client the
            # full body beside the compressed text (#1756). Dropping it fails a
            # client that validates against the advertised outputSchema, so it
            # carries the compressed upstream text instead — without STM's
            # surfaced memories or index notice, which stay out of upstream
            # fields (#1666). Only when compression made the cleaned text
            # shorter: a response that fit, that cleaning or the SHAPE guard
            # alone shortened, or that a tool's ``compression: none`` passed
            # through keeps the upstream value, and so does a progressive first
            # chunk whose footer makes it longer than the text. Only under the
            # SDK's own unconstrained schema, and only for a tool every listing
            # this process received gave that schema: the client validates
            # against whichever listing it holds, which may be an older one.
            # The name is the one the call was dispatched under, and a call
            # whose connection was replaced meanwhile keeps the value (#1766).
            compressed_text = str(comp.compressed)
            if sdk_text_wrapper and len(compressed_text) < len(cleaned):
                sdk_text_copy_shortened = True
                if self._sdk_rewrite_allowed(server, tool, pinned=dispatch_pin):
                    structured_content = {"result": compressed_text}
            prepared_output = _assemble_result(
                final_result,
                shaped,
                structured_content,
                result_meta,
                surfaced=surfaced,
                base=comp.compressed,
            )
        from memtomem_stm.proxy._fastmcp_compat import to_call_tool_result

        wire_bytes = None
        if structured_delivery or (
            comp.progressive_key_issued and self._progressive_reads_tracker is not None
        ):
            try:
                wire_bytes = len(wire_json(to_call_tool_result(prepared_output)).encode("utf-8"))
            except (ValueError, TypeError):
                # Duck-typed adapters or an unsupported SDK projector must not
                # discard a successful legacy response for optional telemetry.
                pass

        if (
            isinstance(comp.compressed, DeliveryText)
            and comp.compressed.descriptor["kind"] == "progressive"
            and self._progressive_reads_tracker is not None
            and wire_bytes is not None
        ):
            self._progressive_reads_tracker.record_wire(
                comp.compressed.descriptor["payload"]["key"], wire_bytes, initial=True
            )

        # ── Stage 5: CACHE STORE (pre-surfacing content, keyed on cache_args) ──
        # Decided before the metrics write below, so an unstorable outcome it
        # counts rides that write with this call's miss (#1329); the cache
        # write itself runs after it, so the entry's TTL starts at completion.
        pending_cache_write = self._store_cache(
            server=server,
            tool=tool,
            cache_args=cache_args,
            comp=comp,
            non_text_content=non_text_content,
            structured_content=structured_content,
            sdk_text_copy_shortened=sdk_text_copy_shortened,
            result_meta=result_meta,
            cfg_snap=cfg_snap,
            context_query=context_query,
            config_fingerprint=config_fp,
            connection_identity_matches=fetched.connection_identity == cache_identity,
            source_response_chars=len(cleaned),
            text_block_metadata=_text_block_metadata(shaped.first_text_content) or None,
            postprocess_retry_required=(
                index_ok is False
                or extract_ok is False
                or (
                    tc.auto_index_enabled
                    and self._index_engine is not None
                    and len(cleaned) >= cfg_snap.auto_index.min_chars
                    and cfg_snap.auto_index.background
                    and index_ok is None
                )
                or (
                    tc.extraction_enabled
                    and self._index_engine is not None
                    and len(cleaned) >= cfg_snap.extraction.min_response_chars
                    and cfg_snap.extraction.background
                    and extract_ok is None
                )
            ),
            cache_miss_recorded=cache_miss_recorded,
        )

        # Record metrics (using pre-surfacing compressed size)
        # When the unicode gate evaluated THIS response, report token counts
        # from the same estimator so the recorded decision and the counts
        # reconcile. Without a token budget, or for legacy progressive's
        # chunk-only policy, keep static accounting. Structured progressive
        # frames share the density-derived cap with the other strategies.
        if comp.unicode_token_gate:
            _orig_tokens = max(1, approx_tokens(original_text))
            _comp_tokens = max(1, approx_tokens(comp.compressed))
        else:
            _orig_tokens = max(1, int(len(original_text) / 3.5))
            _comp_tokens = max(1, int(compressed_chars_for_metrics / 3.5))

        self.tracker.record(
            CallMetrics(
                server=server,
                tool=tool,
                original_chars=len(original_text),
                compressed_chars=compressed_chars_for_metrics,
                cleaned_chars=len(cleaned),
                original_tokens=_orig_tokens,
                compressed_tokens=_comp_tokens,
                trace_id=trace_id,
                clean_ms=_clean_ms,
                compress_ms=_compress_ms,
                surface_ms=_surface_ms,
                surfaced_chars=len(surfaced),
                compression_strategy=metrics_strategy,
                compression_accounting=(
                    "initial_structured_v1"
                    if tc.delivery_format == "structured"
                    and isinstance(comp.compressed, DeliveryText)
                    else "initial_response_v1"
                ),
                delivery_format=tc.delivery_format
                if isinstance(comp.compressed, DeliveryText)
                else "legacy",
                wire_bytes=wire_bytes,
                strategy_auto_selected=comp.strategy_auto_selected,
                ratio_violation=ratio_violation,
                scorer_fallback=comp.scorer_fallback,
                index_ok=index_ok,
                index_error=index_error,
                chunks_indexed=chunks_indexed,
                extract_ok=extract_ok,
                extract_error=extract_error,
                surfacing_on_progressive_ok=surfacing_on_progressive_ok,
                surface_error=surface_error,
                context_query_source=context_query_source(context_query),
                # Structured delivery surfaces around ``""``; the envelope
                # stays in ``comp.compressed``.
                surfacing_added_chars=added_chars(
                    surfaced, "" if structured_delivery else comp.compressed
                ),
            )
        )
        if pending_cache_write is not None:
            pending_cache_write()

        return prepared_output


_STM_TEXT_JOINER = "\n\n"


def _plain_text(value: str) -> str:
    """``value`` as the plain ``str`` the SDK and the wire received before #1669.

    Only the surfacing carrier is converted: it is read here and goes no
    further. A ``DeliveryText`` or ``CachedResponse`` passes through as before.
    """
    return str.__str__(value) if isinstance(value, SurfacedText) else value


def _stm_text_parts(final: str, surfaced: str, base: str) -> tuple[str, str, str] | None:
    """``final`` as ``(before, middle, after)``: STM-added text around the upstream text.

    The index stage puts its notice in front of the surfaced text
    (``compose_index_footer``); that notice is the part of ``final`` before
    ``surfaced``, with the joiner between them dropped. Where the surfacing
    engine put the memory text is read from its result, never from the string:
    a ``SurfacedText`` around ``base`` reports its ``before`` and ``after``
    parts. Surfaced text that reports no boundary around ``base`` (a plain
    ``str`` from a custom engine, or a ``SurfacedText`` around other text) is
    the whole ``middle``. When ``final`` does not end with ``surfaced``,
    nothing is recognised: ``None``.
    """
    if not final.endswith(surfaced):
        return None
    notice = final[: len(final) - len(surfaced)]
    if notice.endswith(_STM_TEXT_JOINER):
        notice = notice[: -len(_STM_TEXT_JOINER)]
    if isinstance(surfaced, SurfacedText) and surfaced.response == base:
        before, middle, after = surfaced.before, base, surfaced.after
    else:
        before, middle, after = "", _plain_text(surfaced), ""
    if notice and before:
        before = f"{notice}{_STM_TEXT_JOINER}{before}"
    else:
        before = notice or before
    return before, middle, after


def _text_blocks_for(
    template: Any,
    final: str,
    surfaced: str,
    base: str,
    *,
    whole_text: Callable[[], str] | None = None,
) -> list:
    """The text blocks for ``final`` under the upstream text block ``template``.

    When the upstream block carries ``annotations`` or block ``_meta``, the
    text STM added — the index notice and surfaced memories — goes into plain
    blocks of its own, so the upstream ``audience``/``priority`` and ``_meta``
    stay on the upstream text only (#1666). Otherwise ``final`` goes into one
    block as a plain ``str``, taken from ``whole_text`` when the caller
    shares that conversion.
    """
    split = _stm_text_parts(final, surfaced, base) if _text_block_metadata(template) else None
    if split is None:
        text = whole_text() if whole_text is not None else _plain_text(final)
        if template is not None and hasattr(template, "model_copy"):
            return [template.model_copy(update={"text": text})]
        return [mcp_types.TextContent(type="text", text=text)]
    before, middle, after = split
    blocks: list = []
    if before:
        blocks.append(mcp_types.TextContent(type="text", text=before))
    blocks.append(template.model_copy(update={"text": middle}))
    if after:
        blocks.append(mcp_types.TextContent(type="text", text=after))
    return blocks


def _is_sdk_text_wrapper(result: Any) -> bool:
    """Whether ``result`` is one text block plus the SDK's copy of it (#1756).

    The Python MCP SDK gives a tool annotated ``-> str`` a ``structuredContent``
    of ``{"result": <the text>}`` beside the text block. This reads the fields
    as the upstream sent them: the caller runs it before the ingest scrub, which
    would otherwise make a lone surrogate in one field equal to its escaped
    spelling written literally in the other.
    """
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict) or list(structured) != ["result"]:
        return False
    value = structured["result"]
    blocks = list(getattr(result, "content", None) or [])
    if type(value) is not str or len(blocks) != 1:
        return False
    block = blocks[0]
    text = getattr(block, "text", None)
    return getattr(block, "type", None) == "text" and type(text) is str and text == value


# How many client-visible names ``ProxyManager._sdk_schema_tainted`` holds
# before the #1756 rewrite is turned off for every tool instead.
_SDK_SCHEMA_TAINT_CAP = 4096


class _SdkRewritePin(NamedTuple):
    """The connection a call was dispatched on and the client-visible name it
    had then (#1766). ``prefix`` is restart-only, so a stop()/start() can give
    the same server key another name while a call is in flight."""

    conn: UpstreamConnection
    name: str


def _is_sdk_text_wrapper_schema(schema: Any) -> bool:
    """Whether ``schema`` is exactly the ``outputSchema`` the SDK writes for ``-> str``.

    Any other keyword, on the object or on ``result``, may constrain the value
    (``minLength``, ``pattern``, …) or say it is something other than a copy of
    the text, so it keeps the upstream value as it is. A ``title``, where
    present, must be a string, as JSON Schema defines it.
    """
    if not isinstance(schema, dict) or set(schema) - {"type", "properties", "required", "title"}:
        return False
    if not isinstance(schema.get("title", ""), str):
        return False
    if schema.get("type") != "object" or schema.get("required") != ["result"]:
        return False
    properties = schema.get("properties")
    if not isinstance(properties, dict) or list(properties) != ["result"]:
        return False
    field_schema = properties["result"]
    return (
        isinstance(field_schema, dict)
        and field_schema.get("type") == "string"
        and not set(field_schema) - {"type", "title"}
        and isinstance(field_schema.get("title", ""), str)
    )


def _assemble_result(
    final_result: str,
    shaped: ShapedResponse,
    structured_content: dict[str, Any] | None,
    result_meta: dict[str, Any] | None,
    *,
    surfaced: str | None = None,
    base: str | None = None,
) -> str | list | mcp_types.CallToolResult:
    non_text_content = shaped.non_text_content
    has_result_envelope = structured_content is not None or result_meta is not None
    template = shaped.first_text_content
    # The joined text is converted from the surfacing carrier only when it is
    # emitted whole, and at most once for the block and the bare return: a
    # split emits the parts and never copies the whole response.
    plain: list[str] = []

    def plain_result() -> str:
        if not plain:
            plain.append(_plain_text(final_result))
        return plain[0]

    text_blocks = _text_blocks_for(
        template,
        final_result,
        final_result if surfaced is None else surfaced,
        final_result if base is None else base,
        whole_text=plain_result,
    )
    if non_text_content:
        k = shaped.non_text_before_first_text
        content_blocks: list = [
            *non_text_content[:k],
            *text_blocks,
            *non_text_content[k:],
        ]
        if has_result_envelope:
            return mcp_types.CallToolResult(
                content=content_blocks,
                structured_content=structured_content,
                _meta=result_meta,
            )
        return content_blocks

    if has_result_envelope or _text_block_metadata(template):
        return mcp_types.CallToolResult(
            content=text_blocks,
            structured_content=structured_content,
            _meta=result_meta,
        )
    return plain_result()

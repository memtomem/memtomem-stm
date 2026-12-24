"""Proactive memory surfacing engine."""

from __future__ import annotations

import asyncio
import fnmatch
import functools
import hashlib
import hmac
import logging
import math
import random
import secrets
import time
import uuid
from concurrent.futures import Future
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from memtomem_stm.observability.tracing import traced
from memtomem_stm.proxy.privacy import contains_sensitive_content
from memtomem_stm.surfacing.arg_shape import arg_shape_json
from memtomem_stm.surfacing.cache import SurfacingCache
from memtomem_stm.surfacing.config import SurfacingConfig
from memtomem_stm.surfacing.context_extractor import ContextExtractor
from memtomem_stm.surfacing.feedback import (
    FEEDBACK_STORE_BUSY,
    FEEDBACK_STORE_UNAVAILABLE,
    rating_error,
    record_feedback_batch,
)
from memtomem_stm.surfacing.feedback_store import (
    DIAGNOSTIC_KINDS,
    FAULT_KINDS,
    EventProvenance,
    MemoryPathInput,
    OpportunityRow,
)
from memtomem_stm.surfacing.formatter import RenderManifest, SurfacingFormatter
from memtomem_stm.surfacing.grams import KEY_BYTES, eligible_source
from memtomem_stm.surfacing.mcp_client import (
    KNOWN_SCORE_SCALES,
    render_score_scale,
    LtmCapabilities,
    LtmOperationalSkip,
    LtmTransportError,
    RemoteContextInfo,
    SearchOutcome,
)
from memtomem_stm.surfacing.project_scope import INACTIVE, ProjectScope, ProjectScopeCache
from memtomem_stm.surfacing.observability import (
    _NOOP_OBSERVABILITY,
    Outcome,
    SkipReason,
    SurfacingObservability,
)
from memtomem_stm.surfacing.relevance import RateClaim, RelevanceGate
from memtomem_stm.surfacing.rrf_profile import (
    COMPACT_SCORE_DECIMALS,
    RRF_BASELINE_CEILING,
    STRUCTURED_SCORE_DECIMALS,
    floor_to_decimals,
    read_score_ceiling_hint,
)
from memtomem_stm.surfacing.store_io import (
    StoreWriteQueueFull,
    await_store_write,
    run_off_loop,
    submit_store_write,
    worker_started,
)
from memtomem_stm.utils.circuit_breaker import CircuitBreaker
from memtomem_stm.utils.digest import framed_digest
from memtomem_stm.utils.keyed_locks import KeyedLocks
from memtomem_stm.utils.redact import diagnostic_url, exception_summary

logger = logging.getLogger(__name__)


def _fifo_prune(d: dict[Any, Any], cap: int) -> None:
    """Evict oldest (first-inserted) entries once *cap* is exceeded.

    Prunes down to roughly half the cap so steady-state inserts don't
    re-trip the prune on every call. Shared by the engine's bounded
    insertion-ordered guard maps (boost dedup, cache invalidation,
    surfaced-id dedup, and the two score-scale log latches) so the
    eviction policy can't drift per site. Values are ignored — callers
    pass ``None``-valued ordered sets or real payloads alike.
    """
    if len(d) <= cap:
        return
    excess = len(d) - cap // 2
    for k in list(d)[:excess]:
        del d[k]


_QUERY_HASH_PREFIX = "hmac-sha256:"
"""Marker prefixed to the query digest written to ``surfacing_events.query``
when ``SurfacingConfig.persist_query_text`` is ``False`` (#352 part 3), to
``surfacing_opportunities.query_digest``, and to the surface webhook's
``query``. Lets the stats formatter recognize the hashed-form row without
re-reading config and lets ad-hoc DB inspection tell user-derived text apart
from an opaque ID. The full value is ``"hmac-sha256:" + 16 hex chars`` → 28
chars total. Rows written before the digest was keyed carry ``"sha256:"`` +
16 hex instead; the two are not comparable."""

_QUERY_DIGEST_HEX = 16
"""Hex chars kept from the query HMAC (8 bytes): enough to tell queries apart
in a stats listing, and the same length the unkeyed form used."""

_QUERY_DIGEST_LABEL = b"stm-query-digest-v1"
"""Domain-separation label for the query-digest subkey. The feedback DB's key
also hashes memory-path 4-grams (``grams.keyed_hash``); deriving a subkey under
this label keeps a query digest from ever equalling a gram hash of the same
text."""


def _query_digest_key(feedback_tracker: Any | None) -> bytes:
    """The subkey this engine digests queries under.

    Derived from the feedback DB's committed HMAC key when a tracker is
    attached, so the proxy and the hook daemon — which share that DB — write
    the same digest for the same query. That key lives in the same DB file as
    the digests, so keying protects copies that leave it (stats output, a
    webhook payload, an exported row), not a reader of the file itself.

    Without a tracker (the one-shot hook path) there is nothing to persist
    into, and the parent key is random and lives as long as this engine: the
    digest is stable only within it, and reaches at most a webhook an
    embedder wired. A tracker whose store exposes no valid key falls back the
    same way.
    """
    store_key = None
    if feedback_tracker is not None:
        store_key = getattr(feedback_tracker.store, "hmac_key", None)
    if not isinstance(store_key, bytes) or len(store_key) != KEY_BYTES:
        store_key = secrets.token_bytes(KEY_BYTES)
    return hmac.new(store_key, _QUERY_DIGEST_LABEL, hashlib.sha256).digest()


def query_digest(query: str, subkey: bytes) -> str:
    """``hmac-sha256:`` + the first 16 hex chars of HMAC-SHA256(*subkey*, *query*)."""
    mac = hmac.new(subkey, query.encode("utf-8", errors="surrogatepass"), hashlib.sha256)
    return f"{_QUERY_HASH_PREFIX}{mac.hexdigest()[:_QUERY_DIGEST_HEX]}"


_CIRCUIT_OPEN_KIND: frozenset[str] = frozenset({"circuit_open"})
"""Recovery scope for keys this engine's breaker turned away: the success that
closes the breaker disproves the ``circuit_open`` episode on those keys' rows,
but no other kind — their timeouts are not evidence a probe elsewhere touched."""

_MAX_ABANDONED_OPS = 4
"""How many cancelled LTM operations may still be unwinding before this engine
stops starting new ones.

``_run_within`` abandons an operation rather than waiting out an unwind it
cannot bound, so an LTM that never lets go leaves one behind per attempt, each
still holding whatever it held (its session; not the per-key lock, which the
caller took outside the timed scope and releases as the timeout propagates —
#998). The circuit breaker throttles but does not stop that: every reset lets
another probe through. Rather than evict the references — the point of keeping them is that
the operation is still running — refuse the *next* attempt while this many are
stuck, which is also the honest reading of a dependency that will not let go.
Small on purpose: past one or two, the LTM is not answering anyway.

Counts only *abandoned* operations, not every one in flight. Reserving on every
attempt would give a hard instantaneous cap, but nothing at admission time
knows which attempts will get stuck, so it would equally cap healthy
concurrency (neither caller serializes surfacing: ``ProxyManager`` never did,
and the daemon admits ``daemon.max_concurrent_ltm_ops`` at once since #874 —
so one wedged LTM can fill this cap in a single burst rather than over four
sequential timeouts, which is the intended reading and not a new failure). The cost is that a burst
already in flight when the LTM wedges can overshoot — each of those read the
count before any of them had timed out. That is bounded, since everything after
they land is refused, and it errs toward letting a healthy LTM work.
"""

_ABANDONED_DRAIN_SECONDS = 1.0
"""How long :meth:`SurfacingEngine.stop` waits on LTM operations abandoned at
timeout before giving up on them.

Not a tuning knob: an abandoned operation is already cancelled and its result
discarded, so this only buys a tidy unwind (the adapter's session marking) on
the way out. It is bounded because that unwind is not — the reason
``_run_within`` stopped waiting on it in the first place — and the daemon's
teardown calls this before the adapter's own bounded stop.
"""

_UNSET: Any = object()
"""Sentinel distinguishing "caller did not pass a derived score scale" from a
genuine ``None`` (core reported no scale). Lets ``_observe_score_scale`` accept
the surface hot path's already-derived pair while test/hook callers omit it."""

_SCORE_SCALE_WARNING_STREAK = 5
"""Fresh LTM searches required before warning about a score-scale mismatch.

This is an advisory tripwire rather than a tuning knob: exposing it as config
would imply that operators should calibrate the detector instead of fixing the
embedding/search path or intentionally choosing a lower ``min_score``.
"""


@dataclass
class _ScoreScaleStreak:
    threshold: float
    count: int
    observed_max: float


class _DependencyFault(RuntimeError):
    """Internal signal: return passthrough but count the dependency failure."""


def _noop_store_write() -> None:
    """FIFO marker for :meth:`SurfacingEngine.drain_store_writes`."""


def _persist_surfacing(tracker: Any, record_event: Any, delivered_ids: list[str]) -> None:
    """Write both of a delivered surfacing's rows in one worker hop.

    The event row first, then the cross-session dedup rows — and the dedup
    write runs even when the event row raised, as it did when these were two
    inline calls. The caller withdraws the feedback handle on that failure,
    but the memories were still delivered and must still be deduped against
    later sessions. A dedup failure stays a warning here: the caller's error
    path is about the event ID it advertised, not about dedup.

    One hop rather than two so the pair costs one queue wait, and so a
    cancellation cannot land the event row without the dedup rows that keep
    those memories from being surfaced again.
    """
    try:
        if record_event() is False:
            # Only a store that closed under us answers this way (teardown
            # racing an in-flight call). Raising routes it to the caller's
            # existing "withdraw the advertised ID" path — the agent must not
            # be handed a handle for a row that was never written.
            raise RuntimeError("feedback store closed before the surfacing event was written")
    finally:
        try:
            tracker.store.mark_surfaced(delivered_ids)
        except Exception:
            logger.warning("Failed to persist seen memory IDs", exc_info=True)


def _record_or_raise(record_event: Any) -> None:
    """Write one event row on the worker, raising if the store had closed.

    The store answers ``False`` rather than raising when it closed under the
    call. Raising here, on the worker, makes that a failure the awaiting
    caller and an abandoned write's failure callback both see; a ``False``
    returned to a caller that has stopped waiting would go unseen.
    """
    if record_event() is False:
        raise RuntimeError("feedback store closed before the event was written")


@dataclass(frozen=True)
class _HostCall:
    """The host's own identifiers for the call being surfaced on.

    Only the hook path has them (PR #1063); the proxy path passes none. The
    three ids are stored on the event row; ``cwd`` travels with them but is
    never stored. ``host_tag`` names the hook host (``claude``, ``codex``, ...);
    only it decides whether a holdout draw can happen, and it is not stored.
    """

    session_id: str | None = None
    cwd: str | None = None
    tool_use_id: str | None = None
    agent_id: str | None = None
    host_tag: str | None = None


_NO_HOST_CALL = _HostCall()


_HOLDOUT_HOST = "claude"
"""The only host whose transcripts the holdout trial can read."""

_WITHHELD = "withheld"
_SHOWN = "shown"


def _event_provenance(
    manifest: RenderManifest,
    advertised_id: str | None,
    host: _HostCall,
    arm: str | None = None,
    holdout_rate: float | None = None,
) -> EventProvenance:
    """Collection-time facts about the block as rendered when its row is queued.

    ``injected_chars`` is the ``<surfaced-memories>`` block's own length —
    exactly what the hook delivers as ``additionalContext``; the proxy path
    adds the two separator newlines on top. ``header_digest`` hashes the block's first line inside
    the ``<surfaced-memories>`` wrapper, which is what a transcript reader sees
    first, rather than the configured ``section_header`` (which may span
    lines).

    A ``withheld`` call injects nothing, so its ``injected_chars`` is 0; every
    other field is what the same call would record as ``shown``.
    """
    header = manifest.header_line.encode("utf-8", errors="surrogatepass")
    return EventProvenance(
        injected_chars=0 if arm == _WITHHELD else manifest.block_chars,
        tool_use_id=host.tool_use_id,
        host_session_id=host.session_id,
        host_agent_id=host.agent_id,
        id_advertised=advertised_id is not None,
        header_digest=hashlib.sha256(header).hexdigest(),
        arm=arm,
        holdout_rate=holdout_rate,
    )


def _memory_path_inputs(manifest: RenderManifest, results: Sequence[Any]) -> list[MemoryPathInput]:
    """One input per delivered memory, with its eligibility fixed from strings.

    Pinned results never carry a delivered id, so every delivered id maps to a
    retrieved result. Eligibility is decided here, at render time, from the
    ``source_file`` string alone; the store worker only hashes.
    """
    sources: dict[str, str | None] = {}
    for r in results:
        if getattr(r, "pinned", False):
            continue
        memory_id = str(r.chunk.id)
        if memory_id in sources:
            continue
        source = getattr(getattr(r.chunk, "metadata", None), "source_file", None)
        sources[memory_id] = None if source is None else str(source)
    inputs: list[MemoryPathInput] = []
    seen: set[str] = set()
    for memory_id, preview in zip(manifest.delivered_ids, manifest.delivered_previews, strict=True):
        if memory_id in seen:
            continue
        seen.add(memory_id)
        source = sources.get(memory_id)
        inputs.append(
            MemoryPathInput(
                memory_id=memory_id,
                source_file=source,
                preview=preview,
                eligible=eligible_source(source),
            )
        )
    return inputs


_OUTCOME_LABELS: dict[str, str] = {
    "surfaced_cache_hit": "surfaced",
    "surfaced_cache_miss": "surfaced",
    "error_timeout": "error:timeout",
    "error_other": "error:other",
    "held_out": "held_out",
}
"""``gate_decision`` for each :data:`Outcome`: a delivery is ``surfaced``
whichever cache bucket served it."""


def _skip_label(reason: SkipReason) -> str:
    """``gate_decision`` for a skip. ``empty_render`` stands bare: it is not a
    decision to decline but a render that came out empty."""
    return "empty_render" if reason == "empty_render" else f"skip:{reason}"


@dataclass
class _Opportunity:
    """What one ``surface()`` call decided, for its ``surfacing_opportunities`` row.

    Filled in wherever the call's decision is made — the early exits in
    :meth:`SurfacingEngine.surface`, the gate, and the hit and miss paths
    below it — and read once, in ``surface()``'s ``finally``, which builds the
    row from a snapshot. A decision recorded later (by an LTM operation
    abandoned at timeout) lands in an object nobody reads again.
    """

    decision: str | None = None
    surfacing_id: str | None = None
    """The event this call minted and tried to write — set when the write is
    queued, kept if it then fails, so a row can name an event that never
    landed."""
    score_scale: str | None = None
    query_digest: str | None = None
    query_tokens: int | None = None
    arm: str | None = None
    """``shown`` / ``withheld`` once a holdout draw happened. Set at the draw,
    so it survives whatever ends the call after it (a cancelled write leaves
    ``skip:cancelled`` with the arm), and exempts the row from sampling."""
    holdout_rate: float | None = None


@dataclass
class _TimerScope:
    """One surfacing call's timer: the window it armed, and whether that
    timer's job is already over.

    :meth:`SurfacingEngine._run_within`'s timer exists to abort a hung LTM
    round trip and book it against the breaker. Everything after the round
    trip — rendering, and the feedback-store writes that now wait on a worker
    thread — is not the LTM, and a contended store write must never be
    reported as an LTM timeout that opens the breaker on a healthy core
    (#996). The call flips ``past_ltm`` once it is out of that territory and
    the timer stops firing; the caller's own backstop (the daemon deadline)
    still bounds what is left. What comes *before* the round trip is kept out
    the other way, by arming nothing until the call is past it (#998).

    ``ltm_attempted`` answers the neighbouring question for the rate limiter:
    did this call actually spend LTM resources? ``max_surfacings_per_minute``
    counts attempts, so every exit that made none — a cache hit, an admission
    refusal, a window already spent, or a cancellation that unwound before the
    call reached the path that issues the request — must give its eagerly
    claimed slot back (#1000). What it marks is entry to that path, not a
    request observed on the wire: past the marker the adapter still heals its
    session before the RPC, and a call cancelled in there has spent LTM/MCP
    resources under the same definition the cap is written in. It is
    a field on the scope rather than a local so the single ``finally`` in
    :meth:`SurfacingEngine.surface` can read it no matter how deep the call
    left from, including on a path that never returns a value.
    """

    seconds: float
    """The window this call actually armed.

    Derived deep inside :meth:`SurfacingEngine._do_surface` — after the
    per-key lock is held (#998) — but logged by :meth:`SurfacingEngine.surface`
    on the timeout path, which a call can also reach without deriving one at
    all (a :class:`asyncio.TimeoutError` raised by the operation itself, or a
    cache hit that armed no timer). So it starts at the configured ceiling,
    the honest reading of "the limit" for a call that never narrowed it, and
    the derivation overwrites it."""

    past_ltm: bool = False
    ltm_attempted: bool = False
    opportunity: _Opportunity = field(default_factory=_Opportunity)
    """This call's decision, carried here because the scope already reaches
    every path that makes one."""


class _OperationalSkip(RuntimeError):
    """Internal signal for daemon startup/load shedding without breaker mutation."""


class SurfacingEngine:
    """Core proactive memory surfacing engine.

    On each proxied tool call, extracts context, searches LTM via the
    MCP client adapter, and injects relevant memories into the response.

    LTM access is always remote-only via the MCP protocol (no in-process
    SearchPipeline coupling). The adapter is responsible for talking to a
    memtomem MCP server, whether spawned as a child process or addressed
    over an existing transport.
    """

    def __init__(
        self,
        config: SurfacingConfig,
        *,
        mcp_adapter: Any,
        webhook_manager: Any | None = None,
        feedback_tracker: Any | None = None,
        token_tracker: Any | None = None,
        observability: SurfacingObservability | None = None,
        record_feedback_events: bool = True,
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        # Draws the opportunity sample and the holdout arm; injectable so a
        # test can fix it.
        self._rng = rng if rng is not None else random.Random()
        self._mcp_adapter = mcp_adapter
        self._webhook_manager = webhook_manager
        self._feedback_tracker = feedback_tracker
        self._token_tracker = token_tracker
        self._query_digest_key = _query_digest_key(feedback_tracker)
        # Feedback-loop enablement, not event persistence. When a tracker is
        # attached, telemetry writes (``surfacing_events`` rows, ``seen_memories``
        # dedup, fault counters) gate on tracker presence alone — so paths like
        # the hook daemon stay visible in ``stm_surfacing_stats`` / ``mms stats``.
        # This flag gates only the feedback loop on top of that telemetry: the
        # advertised ``stm_surfacing_feedback(surfacing_id=...)`` rating prompt
        # and the durable-demotion read. The hook daemon path sets it ``False``
        # because it has no in-band channel for the model to return a rating
        # (the prompt would be unresolvable). Raw-query privacy is
        # ``persist_query_text``'s job (``_persistable_query`` digests the
        # query), not this flag's.
        self._record_feedback_events = record_feedback_events
        # Public ``observability`` property still returns the original
        # ``SurfacingObservability | None`` so consumers (server.py) can
        # short-circuit on absence; ``_observability`` is the internal
        # recording sink and never None — the no-op stand-in lets the call
        # sites stay unconditional. Same shape inside RelevanceGate.
        self._observability_public = observability
        self._observability = observability if observability is not None else _NOOP_OBSERVABILITY
        self._auto_tuner = None
        if config.auto_tune_enabled and feedback_tracker is not None:
            from memtomem_stm.surfacing.feedback import AutoTuner

            self._auto_tuner = AutoTuner(config, feedback_tracker.store)
        self._extractor = ContextExtractor()
        # cwd → repository namespace include-list for native-tool hook calls.
        self._project_scopes = ProjectScopeCache()
        self._gate = RelevanceGate(config, observability=observability)
        self._formatter = SurfacingFormatter(config)
        self._cache = SurfacingCache(ttl=config.cache_ttl_seconds)
        self._circuit_breaker = CircuitBreaker(
            max_failures=config.circuit_max_failures,
            reset_timeout=config.circuit_reset_seconds,
        )
        # Track memory IDs surfaced — insertion-ordered dict for FIFO eviction.
        # Seeded from persistent store for cross-session dedup.
        # Cap at 10k entries to prevent unbounded growth in long sessions.
        self._surfaced_ids: dict[str, None] = {}
        self._surfaced_ids_max = 10000
        if feedback_tracker is not None and config.dedup_ttl_seconds > 0:
            try:
                self._surfaced_ids = dict.fromkeys(
                    feedback_tracker.store.get_seen_ids(config.dedup_ttl_seconds)
                )
                if self._surfaced_ids:
                    logger.debug(
                        "Loaded %d seen memory IDs for cross-session dedup",
                        len(self._surfaced_ids),
                    )
            except Exception:
                logger.warning("Failed to load cross-session seen IDs", exc_info=True)
        # Bound surfacing_events once at startup (#584): stm_surfacing_stats
        # reads get_stats directly and can be called before the first surface()
        # fires this session, so the opportunistic _maybe_cleanup_expired path
        # alone would leave that first read scanning an unbounded table after a
        # restart. Runs after the store is known to be open (seed block above
        # already read from it).
        if feedback_tracker is not None:
            self._run_stats_retention(feedback_tracker.store)
        # per surfacing event, even if the agent fires multiple "helpful"
        # ratings for it. Insertion-ordered dict for FIFO eviction; cap at
        # 10k matches the sibling _surfaced_ids bound.
        self._boosted_event_ids: dict[str, None] = {}
        self._boosted_event_ids_max = 10000
        # Cache invalidation set — (server, tool, memory_id) tuples the agent
        # rated ``not_relevant`` or ``already_known``. ``_render_cached``
        # filters cache hits through this set so a cached query does not
        # resurface memories the agent already rejected within the cache TTL
        # window. Scoped in-memory per session (matching ``SurfacingCache``
        # lifetime); bounded by the same 10k FIFO cap as sibling sets since
        # invalidations are a strict subset of surfacings.
        self._invalidated_ids: dict[tuple[str, str, str], None] = {}
        self._invalidated_ids_max = 10000
        self._background_tasks: set[asyncio.Task] = set()
        # LTM operations abandoned at timeout/cancellation, kept apart from
        # ``_background_tasks`` because they are the one thing here whose
        # unwind is *not* known to be bounded — that is why ``_run_within``
        # stops waiting on them — so ``stop()`` must not block on them the way
        # it does on webhooks.
        self._abandoned_ops: set[asyncio.Task] = set()
        # Latch for the ``ltm_draining`` warning: one per draining episode,
        # re-armed by the next admission. A refusal records neither breaker
        # success nor failure, so once the breaker's reset window elapses
        # every eligible call reaches admission and is refused — warning on
        # each would flood the log at call rate for as long as the LTM stays
        # wedged. The skip counter and fault row stay per-call: they are the
        # count.
        self._draining_warning_latched = False

        # Per-key stampede guard — identical concurrent ``_do_surface`` calls
        # serialize on the same lock. What that buys is mutual exclusion per
        # key plus cache-mediated collapse: each entrant re-checks the cache
        # under the lock, so whoever stores first collapses the ones behind it
        # and no losing coroutine can overwrite a populated entry with its own
        # (empty due to session dedup) result. Collapse needs a row that is
        # still READABLE on the follower's double-check — a zero-TTL or expired
        # row is a miss like any other. It is NOT result coalescing: a caller
        # whose double-check still misses runs its own miss path, which may be
        # refused admission before it ever searches LTM.
        # ``KeyedLocks`` refcounts each entry (holders + waiters) so a caller
        # arriving after a NON-FINAL release joins the queue on the SAME lock
        # instead of creating a second one and racing a waiter (#878); after
        # the final release the entry is deliberately gone and the next
        # arrival correctly starts a new one.
        # Shared with ``ProxyManager``, which guards its cache the same way.
        self._key_locks = KeyedLocks()
        # Opportunistic cleanup: run cleanup_expired at most once per hour
        self._cleanup_interval = 3600.0
        self._last_cleanup: float = time.monotonic()
        # #349: one-shot WARNING when the LTM adapter reports
        # ``no_session`` / ``transport_error`` for the first time. The
        # ``ltm_unavailable`` skip counter is the durable signal, but
        # operators easily miss a counter — symmetric to the #348
        # prepend-on-progressive WARNING-once pattern.
        self._warned_ltm_unavailable: bool = False
        # One-shot WARNING when a declared compose surface raises. The
        # ``ltm_call_failed`` counter already records it, but a compose
        # contract break (e.g. core renamed a top-level key) is silent to an
        # operator who is not reading counters — same rationale as #349.
        self._warned_compose_failed: bool = False
        # Per-upstream-tool score-scale tripwire (#672), keyed by
        # ``(server, tool)``. Only real LTM searches update this state; cache
        # hits have no raw scores and are deliberately neutral.
        #
        # Both maps below are LOG latches only (#944). Persistence does not
        # route through them: a mismatched observation always increments the
        # durable row and a healthy or scale-suspended batch always issues the
        # recovery UPDATE, exactly as the fault path does — see
        # ``_persist_fault_recovery``'s "Deliberately unlatched" rationale.
        # That is what a shared ``surfacing_faults`` row demands: any
        # per-process "already recorded / already recovered" state goes stale
        # the moment a PEER process writes the same key, and every STM process
        # on the machine points at the same user-wide feedback DB by default.
        #
        # Both are FIFO-capped at ``_score_scale_keys_max`` (#880) because
        # their keys come from the upstream-advertised ``tools/list``
        # catalogue, which #917 rebuilds on every reconnect, and on the
        # hook/daemon path from the client-supplied host-native tool name —
        # there is no configured tool set bounding them. Eviction now costs at
        # most one repeated WARNING or a restarted 5-observation window, never
        # a wrong durable row.
        self._score_scale_keys_max = 10000
        self._score_scale_streaks: dict[tuple[str, str], _ScoreScaleStreak] = {}
        # Keys with an open ``score_scale_mismatch`` episode (#1781): the core
        # NAMED a non-RRF scale while the ceiling sat below min_score, so the
        # diagnostic fired without streak evidence. WARNS once per episode;
        # cleared unconditionally on a healthy observation so a later mismatch
        # can warn again. Deliberately NOT cleared on empty results —
        # alternating empty/below-threshold searches must not re-fire the
        # WARNING.
        self._score_scale_mismatch_active: dict[tuple[str, str], None] = {}
        # Last core-reported score scale / reranker model ID (#1781), fed to
        # ``get_min_score_snapshot`` for stm_surfacing_stats. ``None`` until a
        # capable core names one this process; kept at the last REPORTED value
        # across unstamped paths (compose bundles, compact format) so a mixed
        # compose/search flow doesn't flip the stats line to "unknown".
        self._last_score_scale: str | None = None
        self._last_reranker: str | None = None
        # Warn-once INFO latch for the first suspended batch this process.
        self._scale_gate_logged: bool = False
        # Keys THIS engine turned away while its breaker was open (#869). The
        # breaker is engine-global but the ``circuit_open`` row is per key, so
        # the key that finally probes the half-open breaker is often not the
        # key that was blocked — closing only the prober's episode would leave
        # the others reading broken until each happens to surface again. A
        # success proves this engine's breaker closed, so it closes the
        # ``circuit_open`` episodes on the rows of every key this engine
        # blocked — no other kind, and no key this engine never blocked. Those
        # rows are shared day-aggregates, so a peer's ``circuit_open`` on the
        # SAME key closes with them; that is the granularity the table has, and
        # the peer's next fault reopens it. Bounded by the upstream tool set
        # and emptied on the next success.
        self._breaker_blocked_keys: dict[tuple[str, str], int] = {}
        # Monotonic claim number, so the recovery write that lands on a worker
        # thread releases the claim it was queued for and not a newer one for
        # the same key. Without it a key blocked again while the recovery is in
        # flight loses its claim, and the ``circuit_open`` row it just queued
        # is left for its own next success to close.
        self._breaker_claim_seq = 0

    @property
    def observability(self) -> SurfacingObservability | None:
        """Return the observability counter, if wired. Read by
        ``server.py::stm_surfacing_stats`` to extend its output with
        per-tool skip/outcome/cache aggregates. Always the value the
        engine was constructed with — the internal no-op stand-in used
        for unconditional recording is not exposed here."""
        return self._observability_public

    async def propose_candidate(
        self,
        content: str,
        *,
        source: str,
        source_ref: str,
        idempotency_key: str,
        trace_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Delegate a pending candidate to core without durable-write fallback."""
        capabilities = getattr(self._mcp_adapter, "capabilities", None)
        if not isinstance(capabilities, LtmCapabilities):
            return None
        propose = getattr(self._mcp_adapter, "candidate_propose", None)
        if not callable(propose):
            return None
        return await propose(
            content,
            source=source,
            source_ref=source_ref,
            idempotency_key=idempotency_key,
            trace_id=trace_id,
        )

    def clear_cache(self) -> int:
        """Flush the in-memory surfacing result cache (operator flush, reached
        from ``server.py::stm_proxy_cache_clear``). Returns the number of cached
        query entries dropped.

        Scoped to the result cache ONLY. The cross-session ``_surfaced_ids``
        dedup set and the ``_invalidated_ids`` feedback set are left intact:
        clearing the former would resurface memories already shown this session,
        and the latter is a strict subset of surfacings that is inert once the
        result cache is empty (it only filters cache hits)."""
        return self._cache.clear()

    def _skip(self, scope: _TimerScope, tool: str, reason: SkipReason) -> None:
        """Count a skip and make it this call's opportunity decision."""
        self._observability.record_skip(tool, reason)
        scope.opportunity.decision = _skip_label(reason)

    def _outcome(self, scope: _TimerScope, tool: str, outcome: Outcome) -> None:
        """Count an outcome and make it this call's opportunity decision."""
        self._observability.record_outcome(tool, outcome)
        scope.opportunity.decision = _OUTCOME_LABELS[outcome]

    def _queue_opportunity(
        self,
        server: str,
        tool: str,
        arguments: Any,
        response_len: int,
        session_id: str | None,
        opportunity: _Opportunity,
    ) -> None:
        """Queue this call's ``surfacing_opportunities`` row, fire-and-forget.

        Runs in :meth:`surface`'s ``finally``, so it must never raise: an
        exception here would replace the call's own result or its propagating
        exception with a telemetry failure. Engines without a feedback tracker
        write nothing — the cold hook, and a proxy with feedback off — the same
        engines that write no event rows. A sample rate of ``1.0`` keeps every
        row without touching the RNG, so the draw sequence stays the caller's.
        A call where a holdout draw happened is never sampled out: its row is
        the second, best-effort record of that draw.
        """
        try:
            tracker = self._feedback_tracker
            if (
                tracker is None
                or not self._config.opportunities_enabled
                or opportunity.decision is None
            ):
                return
            rate = self._config.opportunities_sample_rate
            if (
                opportunity.arm is None
                and rate < 1.0
                and (rate <= 0.0 or self._rng.random() >= rate)
            ):
                self._observability.record_opportunity_sampled_out(tool)
                return
            row = OpportunityRow(
                id=uuid.uuid4().hex,
                server=server,
                tool=tool,
                arg_shape_json=arg_shape_json(arguments, opportunity.query_tokens),
                response_len=response_len,
                gate_decision=opportunity.decision,
                host_session_id=session_id,
                query_digest=opportunity.query_digest,
                surfacing_id=opportunity.surfacing_id,
                # The label comes from the LTM's response; an unknown one is
                # stored as ``other`` rather than copied.
                score_scale=(
                    opportunity.score_scale
                    if opportunity.score_scale is None
                    or opportunity.score_scale in KNOWN_SCORE_SCALES
                    else "other"
                ),
                arm=opportunity.arm,
                holdout_rate=opportunity.holdout_rate,
            )
            self._submit_store_write(
                functools.partial(tracker.record_opportunity, row),
                what="surfacing opportunity",
            )
        except Exception:
            logger.debug("Failed to queue surfacing opportunity row", exc_info=True)

    def _submit_store_write(
        self,
        fn: Any,
        *,
        what: str,
        on_success: Any = None,
    ) -> None:
        """Queue a best-effort feedback-store write on the shared worker.

        For the durable telemetry no caller reads back: fault counters, the
        score-scale diagnostics, the retention sweeps. Queued rather than
        awaited, for two reasons. The response does not depend on the row, so
        making an agent wait out a locked DB for a counter would spend the
        thing that matters on the thing that does not. And an await is a
        cancellation point that lands exactly on these failure branches, where
        the in-memory bookkeeping beside the write (breaker, latches, claims)
        has already run — a cancelled write there would lose its row while the
        rest of the branch stands.

        A failure that escapes the queued call logs at debug, matching what
        these callers' own ``except`` blocks did inline; the sweeps that
        logged a warning per failed statement still do so from inside the
        call. *on_success* runs after a write that landed, scheduled back onto
        the event loop so it can retire in-memory state without racing the
        loop's own writes to it.
        """
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        try:
            future = submit_store_write(fn)
        except (StoreWriteQueueFull, RuntimeError):
            # The worker is that far behind, or the executor is already shut
            # down at interpreter teardown. Telemetry is the right thing to
            # drop either way: the response never depended on it, and the
            # counters it feeds are advisory.
            logger.debug("Could not queue %s write", what, exc_info=True)
            return

        def _done(f: Future[Any]) -> None:
            if f.cancelled():
                return
            exc = f.exception()
            if exc is not None:
                logger.debug("Failed to persist %s", what, exc_info=exc)
                return
            if on_success is None:
                return
            # Back on the loop to run it. ``on_success`` retires state the
            # loop also writes (the breaker claims), and a read-then-delete
            # from this thread could drop a claim the loop added between the
            # two operations.
            if loop is None or loop.is_closed():
                on_success()
                return
            try:
                loop.call_soon_threadsafe(on_success)
            except RuntimeError:
                # Loop closed between the check and the call; nothing is
                # reading this state any more.
                logger.debug("Could not retire state after the %s write", what, exc_info=True)

        future.add_done_callback(_done)

    async def _await_store_write(
        self, fn: Any, *args: Any, on_abandoned_failure: Callable[[], None] | None = None
    ) -> Any:
        """Await one store write on the worker under the store's own ceiling.

        Every such write — the surfacing event row whose ID the caller may
        have to withdraw, the feedback row whose result it returns, the
        tuner's pass — is bounded by ``STORE_WRITE_BUDGET_SECONDS``, because a
        single FIFO worker makes the wait depend on what other calls queued.
        Once :class:`_TimerScope` has disarmed the surfacing timer, and on the
        proxy path where no caller deadline exists at all, this is the only
        thing bounding it. Deliberately not ``timeout_seconds``: that is the
        budget for an LTM round trip, and an operator tightening it should not
        start seeing "store busy" answers from a healthy database a neighbour
        happens to be writing.

        *on_abandoned_failure* is forwarded to :func:`await_store_write`.
        """
        return await await_store_write(fn, *args, on_abandoned_failure=on_abandoned_failure)

    def _draw_arm(
        self, host: _HostCall, memory_paths: Sequence[MemoryPathInput]
    ) -> tuple[str | None, float | None]:
        """The holdout arm for one delivery about to be recorded, or ``(None, None)``.

        A draw needs everything the trial needs to resolve the unit later: a
        feedback tracker (the event row is the assignment record), a Claude
        Code hook call carrying both its ``tool_use_id`` and ``session_id``,
        and at least one eligible delivered memory. Every condition is fixed
        before the draw, and a rate of 0 never touches the RNG. The rate
        returned is the clamped one the draw used.
        """
        rate = self._config.holdout_rate
        if (
            rate <= 0.0
            or self._feedback_tracker is None
            or host.host_tag != _HOLDOUT_HOST
            or not host.tool_use_id
            or not host.session_id
            or not any(path.eligible for path in memory_paths)
        ):
            return None, None
        return (_WITHHELD if self._rng.random() < rate else _SHOWN), rate

    def _holdout_write_lost(self, arm: str | None) -> Callable[[], None] | None:
        """Counter hook for a drawn call's event write that is known lost."""
        if arm is None:
            return None
        return functools.partial(self._observability.record_holdout_unrecorded, arm)

    async def drain_store_writes(self) -> None:
        """Wait for every feedback-store write queued so far to finish.

        The worker is a single FIFO thread, so a call that returns after this
        one was queued proves its predecessors are done. Exists for tests and
        for :meth:`stop`, which needs the rows on disk before the store closes.
        No-op when nothing was ever queued, so a process that never surfaced
        does not start a thread just to watch it exit.
        """
        if not worker_started():
            return
        await run_off_loop(_noop_store_write)

    def _persist_fault(self, server: str, tool: str, kind: str) -> None:
        """Best-effort durable counterpart to the in-memory fault counters.

        The ``SurfacingObservability`` counters answer "why isn't surfacing
        firing" only for the *current* process; the daemon idle-exits and MCP
        session servers restart, so a timeout/breaker loop that spans hours is
        invisible to ``mms stats`` (which reads on-disk stores only). Persist
        the degraded-dependency subset — never healthy skips — through the
        feedback store's day-aggregated upsert. Recording sits on failure
        branches already returning the original response, so any store error
        degrades to a missing counter, never a raised exception.
        """
        if self._feedback_tracker is None:
            # Nothing durable to recover, and the recovery path never spends
            # the set — so a trackerless engine must not fill it up.
            return
        # Remember whom this engine's breaker turned away, so the success that
        # closes the breaker can close their episodes too (see the field's
        # comment). Claimed BEFORE the write and released only if the write
        # fails: claiming afterwards leaves a window where the row is on disk
        # but unowned, and a process that dies there needs that exact key to
        # succeed on its own before the episode can close. A claim whose row
        # never landed is harmless — its recovery UPDATE matches nothing.
        if kind == "circuit_open":
            self._breaker_claim_seq += 1
            self._breaker_blocked_keys[(server, tool)] = self._breaker_claim_seq
        # The claim is kept whatever the write does. The two mistakes are not
        # symmetric: a claim whose row never landed is inert — its recovery
        # UPDATE matches nothing — while dropping a claim whose row DID land
        # leaves that key's episode open until it happens to surface on its
        # own. So this must not depend on the write succeeding, which is also
        # why the queued write's failure is only logged.
        #
        # The observation time is taken HERE, not when the write runs: a
        # recovery queued behind this one carries the timestamp of the round
        # trip that disproved it, and a fault stamped later than that could no
        # longer be closed by it (``record_fault``).
        self._submit_store_write(
            functools.partial(
                self._feedback_tracker.record_fault, server, tool, kind, at=time.time()
            ),
            what="surfacing fault counter",
        )

    def _persist_diagnostic(self, server: str, tool: str, kind: str) -> None:
        """Best-effort durable counter for advisory pipeline diagnostics.

        Written on EVERY mismatched observation, not once per episode: the
        row is shared with every other process on this feedback DB, and the
        write is what reopens an episode a peer closed (``record_diagnostic``
        resets ``last_recovered_at``). The WARNING is what stays once per
        episode. Same rule as ``_persist_fault``.
        """
        if self._feedback_tracker is None:
            return
        self._submit_store_write(
            functools.partial(
                self._feedback_tracker.record_diagnostic, server, tool, kind, at=time.time()
            ),
            what="surfacing diagnostic counter",
        )

    def _persist_diagnostic_recovery(self, server: str, tool: str, recovered_at: float) -> None:
        """Close both score-scale episodes for one key.

        Deliberately unlatched, for ``_persist_fault_recovery``'s reason: a
        "recovered once per key per process" latch goes stale the moment a
        PEER process reopens the episode by recording its own mismatch, and
        this process would then skip the UPDATE that closes an episode it
        never saw open — leaving ``mms doctor`` FAILing on a recovered tool
        (#944). Each write is one WHERE-guarded statement that matches nothing
        once the episode is closed, on a path that just paid a full LTM round
        trip, and a transient failure simply retries on the next healthy
        observation.

        *recovered_at* is the moment the healthy batch was observed; rows
        stamped after it stay active, so a mismatch a peer records during this
        call is not swallowed.

        The row has no process column, so under peers configured differently
        — one with the scale gate suspending its batches, one with the filter
        pinned active — it tracks the NEWEST observation and oscillates. That
        is the granularity ``surfacing_faults`` has (see
        ``record_fault_recovery``), and the trade is deliberate, not free:
        the gated peer can now read a FAIL its own suspended filter does not
        justify, where before it read a PASS. What that buys is the end of the
        unbounded failure — a mismatching process silenced for the whole
        retention window once a peer closed the episode (#944). Making both
        verdicts right at once needs per-process ownership in the schema.
        """
        if self._feedback_tracker is None:
            return
        self._submit_store_write(
            functools.partial(
                self._feedback_tracker.record_diagnostic_recoveries,
                server,
                tool,
                DIAGNOSTIC_KINDS,
                recovered_at=recovered_at,
            ),
            what="surfacing diagnostic recovery",
        )

    def _persist_fault_recovery(self, server: str, tool: str, succeeded_at: float) -> None:
        """Close the durable fault episodes a successful round trip disproved.

        Without this the ``surfacing_faults`` rows for every degraded-dependency
        kind stayed unrecovered forever, so ``mms stats`` reported a breaker
        loop that ended days ago as ongoing breakage (#869).

        Closes every kind for the calling key, plus the ``circuit_open``
        episodes of the keys this engine's breaker turned away — the prober
        that closes a half-open breaker is usually not the key that was
        blocked. *succeeded_at* is when the round trip completed, so a fault
        recorded after it (here or in a peer process) stays active.

        Ownership is per key, not per process: rows are day-aggregates shared
        by everything writing this DB, so closing a key this engine blocked
        also closes what a peer recorded for that same key. Keys only a peer
        blocked are never touched, which is the isolation the table's
        granularity actually supports.

        The whole batch goes in one store transaction — a mid-batch failure
        that committed the earlier keys would leave the rest reading broken
        with the breaker long closed.

        Deliberately unlatched. A "close it once per key per process" latch
        would go stale the moment ANOTHER process wrote a fault for the same
        key — the rows are shared, so this process would skip the UPDATE that
        closes an episode it never saw open. Each write is one WHERE-guarded
        UPDATE that matches nothing once the episode is closed, on a path that
        just paid a full LTM round trip, and a transient failure simply retries
        on the next success.

        The claims are released against the SNAPSHOT this write carries, not
        by clearing the set: the write lands on a worker thread while other
        surfacing calls keep running, and a key blocked after it was queued
        has no recovery row of its own yet.
        """
        if self._feedback_tracker is None:
            return
        blocked = set(self._breaker_blocked_keys) - {(server, tool)}
        entries = [(server, tool, FAULT_KINDS)]
        entries.extend(
            (blocked_server, blocked_tool, _CIRCUIT_OPEN_KIND)
            for blocked_server, blocked_tool in sorted(blocked)
        )
        released = {key: self._breaker_blocked_keys.get(key) for key in blocked | {(server, tool)}}
        self._submit_store_write(
            functools.partial(
                self._feedback_tracker.record_fault_recoveries, entries, recovered_at=succeeded_at
            ),
            what="surfacing fault recovery",
            on_success=functools.partial(self._release_breaker_claims, released),
        )

    def _release_breaker_claims(self, released: dict[tuple[str, str], int | None]) -> None:
        """Drop the claims this recovery closed, and only those.

        Scheduled back onto the event loop once the UPDATE landed, so the
        check below cannot straddle a claim the loop records. Each key is
        checked
        against the claim number it carried when the write was queued: a key
        blocked again in the meantime holds a newer claim, whose own
        ``circuit_open`` row this recovery did not close, so it stays.
        """
        for key, generation in released.items():
            if self._breaker_blocked_keys.get(key) == generation:
                self._breaker_blocked_keys.pop(key, None)

    def _reset_score_scale_streak(self, server: str, tool: str) -> None:
        self._score_scale_streaks.pop((server, tool), None)

    @staticmethod
    def _result_score_scale(results: list[Any]) -> tuple[str | None, str | None]:
        """Return the core-reported ``(score_scale, reranker)`` stamped on *results*.

        Reads the first non-pinned result via ``getattr`` — engine tests use
        lightweight result stubs (same precedent as the ``pinned`` reads).
        Both the structured ``mem_search`` path and a compose schema-4 core
        (#1796) stamp retrieved results; compact parses, pinned compose
        blocks, and pre-#1781 cores stamp nothing, so those paths structurally
        yield ``(None, None)``. Core labels one scale per response; a
        hypothetical mixed payload reads as its first retrieved element.
        """
        for r in results:
            if getattr(r, "pinned", False):
                continue
            scale = getattr(r, "score_scale", None)
            reranker = getattr(r, "reranker", None)
            return (
                scale if isinstance(scale, str) and scale else None,
                reranker if isinstance(reranker, str) and reranker else None,
            )
        return None, None

    @staticmethod
    def _batch_score_ceiling(results: list[Any]) -> float | None:
        """Return the cap the auto-tuner and the filter use for *results*.

        The ceiling is the RRF reference (the score of a result both legs rank
        first) rounded DOWN to the precision Core delivers scores at, because
        a threshold between the rounded and the exact reference rejects that
        result anyway (#1062):

        - ``rrf`` with a valid ``score_ceiling`` stamp: the stamp at
          :data:`STRUCTURED_SCORE_DECIMALS`. The adapter stamps the baseline
          when the session has no usable profile, so a stamp is not proof
          of the fusion weights — nothing here persists on its strength.
        - ``rrf`` without a valid stamp: :data:`RRF_BASELINE_CEILING` at the
          structured precision (stamps only exist on structured results).
        - no scale (compact format, older cores) or an unrecognized label:
          the baseline at :data:`COMPACT_SCORE_DECIMALS` — compact scores top
          out at ``0.03``, and a structured one is never lower than that.

        ``None`` when the batch says nothing about the RRF scale: nothing was
        retrieved (the engine does not tune on such a batch, #1346), or the
        first retrieved result carries a core-named non-RRF scale (such a
        batch reaches the tuner only with ``scale_gated_min_score`` off). A
        cap set too low costs a little noise where one set too high silences
        the tool for good. Same
        first-retrieved-result rule as :meth:`_result_score_scale`.
        """
        for r in results:
            if getattr(r, "pinned", False):
                continue
            scale = getattr(r, "score_scale", None)
            if scale == "rrf":
                stamped = read_score_ceiling_hint(getattr(r, "score_ceiling", None))
                if stamped is not None:
                    return floor_to_decimals(stamped, STRUCTURED_SCORE_DECIMALS)
                return floor_to_decimals(RRF_BASELINE_CEILING, STRUCTURED_SCORE_DECIMALS)
            if isinstance(scale, str) and scale in KNOWN_SCORE_SCALES:
                return None
            return floor_to_decimals(RRF_BASELINE_CEILING, COMPACT_SCORE_DECIMALS)
        return None

    async def _run_within(self, coro: Any, timeout: float, scope: _TimerScope) -> Any:
        """Run *coro* under *timeout*, turning an abort *this* call's timer
        started into :class:`asyncio.TimeoutError` (#720).

        (A :class:`asyncio.TimeoutError` raised by *coro* itself also reaches
        the caller, and :meth:`surface` books it the same way. That predates
        this and is not what the machinery below is about.)

        Telling that apart from a cancellation of the call itself is the whole
        job here, because only the timeout books the fault, the log, and the
        breaker failure (#579) — and charging a *cancelled* call would open the
        breaker on a healthy LTM. It cannot be decided after the fact: neither
        elapsed time, nor the caller's deadline, nor a timeout scope's own
        ``expired()`` distinguishes "my timer fired first" from "my timer also
        fired, later, while something else was cancelling me". So the flag is
        set inside the timer callback itself. The loop runs due callbacks in
        scheduled order, and this timer is always scheduled ahead of a caller's
        backstop, so it cannot be preempted even when a stall makes both come
        due on the same iteration — which is exactly how the backstop used to
        cancel :meth:`surface` from outside and skip the bookkeeping entirely.

        *scope* is how the call says the timer's job is over: once the LTM
        round trip has returned, an abort here would be booking STM's own
        work — rendering, or a feedback-store write waiting out a peer
        process — as an LTM timeout, and three of those open the breaker on a
        core that answered every time (#996).

        The ``shield`` is what keeps that prompt: cancelling it wakes us
        immediately instead of after the cancelled LTM adapter has finished
        unwinding, which is unbounded — a stdio child can be slow to give up.
        The abandoned operation is cancelled but not awaited. The MCP adapter
        already expects a caller to leave mid-RPC — it shields its own owner
        request precisely so the op can outlive the caller (#664) — and marks
        the session for lazy reconnect while unwinding (#290/#296). Parking the
        task keeps it from being garbage-collected mid-unwind and lets
        :meth:`stop` drain what it can at shutdown.
        """
        op = asyncio.ensure_future(coro)
        shielded = asyncio.shield(op)
        timed_out = False

        def _fire() -> None:
            nonlocal timed_out
            # ``op`` first: a shield resolves its wrapper from a queued
            # callback, so there is one loop batch where the operation has
            # finished but ``shielded`` has not caught up. Firing on the
            # wrapper alone would charge an LTM that answered inside its
            # window. ``past_ltm`` is the same judgment for work that comes
            # after the round trip rather than after the whole call.
            if scope.past_ltm or op.done() or shielded.done():
                return
            timed_out = True
            # Only the wrapper: ``op`` keeps unwinding on its own time.
            shielded.cancel()

        handle = asyncio.get_running_loop().call_later(timeout, _fire)
        try:
            return await shielded
        except asyncio.CancelledError:
            self._abandon(op)
            if timed_out:
                raise asyncio.TimeoutError from None
            raise
        except BaseException:
            self._abandon(op)
            raise
        finally:
            handle.cancel()

    def _abandon(self, op: asyncio.Future) -> None:
        """Cancel an operation we are no longer waiting on and park it so it is
        not garbage-collected mid-unwind."""
        op.cancel()
        if isinstance(op, asyncio.Task) and not op.done():
            self._abandoned_ops.add(op)
            op.add_done_callback(self._on_abandoned_op_done)

    def _on_abandoned_op_done(self, task: asyncio.Task) -> None:
        """Retire an operation abandoned at timeout/cancellation, consuming
        any exception it raised on the way out so asyncio does not report it
        as never retrieved."""
        self._abandoned_ops.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.debug(
                "Abandoned surfacing operation failed while unwinding: %s", exception_summary(exc)
            )

    def _effective_timeout(self, deadline_monotonic: float | None) -> float:
        """This call's LTM window: the configured ceiling, lowered to what is
        left of a deadline-bounded caller's absolute deadline.

        Read after the gate, query extraction, privacy scan, the cache
        lookup, and the wait for the per-key lock (#720/#998), so the
        engine's own pre-timeout work debits its own window instead of the
        caller's response margin — and so a call queued behind an identical
        one arms its timer for its own LTM round trip rather than for the
        queue; a relative budget captured before that work silently spent the
        margin. The deadline only ever shrinks the window — an operator's
        ``timeout_seconds`` stays the upper bound. ``None``, non-finite, or
        non-positive values (a ``time.monotonic()`` reading is always
        positive, so those are caller bugs, not elapsed time) are ignored
        rather than turned into an instant timeout: a bad value must not
        silently open the breaker on a healthy LTM. A *plausible* deadline
        that pre-work has already consumed returns a non-positive remainder —
        real time did pass, so :meth:`surface` books the timeout without
        starting an LTM round trip it would have to cancel mid-RPC.
        """
        ceiling = self._config.timeout_seconds
        if (
            deadline_monotonic is None
            or not math.isfinite(deadline_monotonic)
            or deadline_monotonic <= 0
        ):
            return ceiling
        return min(ceiling, deadline_monotonic - time.monotonic())

    def _observe_score_scale(
        self,
        server: str,
        tool: str,
        results: list[Any],
        min_score: float,
        scale: str | None | object = _UNSET,
        reranker: str | None = None,
        *,
        filter_suspended: bool = False,
    ) -> None:
        """Observe one batch, then bound the log latches (#880).

        The prune lives here rather than at each insert so every early
        ``return`` inside the body is still followed by it, and so the two
        maps share one eviction policy with the other guard maps. See the
        ``__init__`` comment for why they are not bounded by anything else.
        """
        try:
            self._observe_score_scale_inner(
                server,
                tool,
                results,
                min_score,
                scale,
                reranker,
                filter_suspended=filter_suspended,
            )
        finally:
            self._prune_score_scale_maps()

    def _prune_score_scale_maps(self) -> None:
        """Bound the two score-scale LOG latches (#880).

        Nothing durable depends on them (#944), so eviction costs at most one
        repeated WARNING or a restarted 5-observation streak window.
        """
        cap = self._score_scale_keys_max
        for m in (self._score_scale_streaks, self._score_scale_mismatch_active):
            _fifo_prune(m, cap)

    def _observe_score_scale_inner(
        self,
        server: str,
        tool: str,
        results: list[Any],
        min_score: float,
        scale: str | None | object = _UNSET,
        reranker: str | None = None,
        *,
        filter_suspended: bool = False,
    ) -> None:
        """Warn once per episode when healthy search scores stay below floor;
        persist on every observation.

        The WARNING is latched per episode in memory; the durable counter is
        not (#944). ``surfacing_faults`` rows are shared by every process on
        this feedback DB, so a "already recorded / already recovered" latch
        around the writes goes stale the moment a peer touches the same key —
        see :meth:`_persist_diagnostic_recovery`.

        ``scale``/``reranker`` may be passed as the caller's already-derived
        :meth:`_result_score_scale` pair for *results*, so the surface hot
        path derives it once; omitted (``_UNSET``) they are derived here.

        Empty results and a candidate at/above the active threshold reset the
        episode. A threshold change also resets it so evidence gathered under
        one operator/auto-tuned policy is never combined with another.

        Two evidence tiers share this tripwire (#1781): when the core NAMES a
        non-RRF scale on the results, a below-threshold ceiling is a definitive
        calibration mismatch — ``min_score`` is drawn on the RRF scale — and
        the ``score_scale_mismatch`` diagnostic fires on first observation.
        Both the structured ``mem_search`` path and a compose schema-4 core
        (#1796) report the scale, so the definitive tier now covers the
        compose path too. Without a reported scale (compact format, pre-#1781
        cores, compose on a pre-#1796 core) the streak-of-
        ``_SCORE_SCALE_WARNING_STREAK`` heuristic and its
        ``score_ceiling_below_min`` diagnostic behave exactly as before.

        ``filter_suspended=True`` means the scale gate did not apply
        ``min_score`` to this batch (:meth:`_scale_gate_suspends`): "below the
        threshold" carries no evidence when the threshold isn't enforced, and
        the ``max >= min_score`` healthy comparison is meaningless on e.g. a
        logit scale — so the batch resets the streak, closes any open episode
        (the gate itself is the healthy state), and returns. The definitive
        tier therefore fires exactly when the filter actually applies to a
        core-named non-RRF scale: gate disabled, or a per-tool pin present.
        """
        if scale is _UNSET:
            scale, reranker = self._result_score_scale(results)

        key = (server, tool)
        if not results:
            self._score_scale_streaks.pop(key, None)
            return

        if filter_suspended:
            self._score_scale_streaks.pop(key, None)
            # Re-arm the WARNING: the gate itself is the healthy state, so a
            # later genuine mismatch must be free to warn again.
            self._score_scale_mismatch_active.pop(key, None)
            # Unconditional: this clears a stale pre-gate episode — including
            # one only a peer process recorded — so ``mms doctor`` recovers on
            # the first suspended batch instead of FAILing for the full 7-day
            # window on a setup the gate just fixed.
            self._persist_diagnostic_recovery(server, tool, time.time())
            return

        scores = [float(r.score) for r in results]
        if not all(math.isfinite(score) for score in scores):
            self._score_scale_streaks.pop(key, None)
            return
        result_max = max(scores)
        if result_max >= min_score:
            self._score_scale_streaks.pop(key, None)
            # Re-arm the definitive-tier WARNING so a later mismatch warns
            # again; the durable close below does not depend on this.
            self._score_scale_mismatch_active.pop(key, None)
            self._persist_diagnostic_recovery(server, tool, time.time())
            return

        if scale is not None and scale in KNOWN_SCORE_SCALES and scale != "rrf":
            # Definitive tier: no streak needed — the core itself says the
            # scores are not on the scale min_score is drawn on.
            # Unrecognized labels stay on the heuristic tier: a renamed core
            # label must not fire a diagnostic whose wording it may not match.
            if key not in self._score_scale_mismatch_active:
                # Fix guidance names why the filter still applied: with the
                # scale gate shipped, this tier only fires when a per-tool
                # pin keeps the filter active or the gate is disabled — and
                # a "rerank" label under the default rerank=false also means
                # the per-call bypass isn't taking (surfacing.rerank forcing
                # it, or the core not honoring the param). Deliberately NOT
                # "pin context_tools.<tool>.min_score to this scale": the pin
                # is clamped to [0, 1] and e.g. rerank logits are unbounded
                # with a negative median, so a pin cannot express a foreign
                # scale. And NOT "upgrade the core": score_scale only exists
                # on cores that already ship the bypass, so an upgrade can
                # never be the fix for this fire.
                pin_cfg = self._config.context_tools.get(tool)
                if pin_cfg is not None and pin_cfg.min_score is not None:
                    scale_fix = (
                        f"the context_tools.{tool}.min_score pin keeps the "
                        "RRF-scale filter active on this scale; adjust "
                        "or remove the pin"
                    )
                else:
                    scale_fix = (
                        "set surfacing.scale_gated_min_score=true to suspend "
                        "the filter on core-named non-RRF scales"
                    )
                if scale == "rerank":
                    remedy = (
                        "check surfacing.rerank (default false should return "
                        "RRF scores; the core may not honor the bypass param) "
                        "or " + scale_fix
                    )
                else:
                    remedy = scale_fix
                logger.warning(
                    "Surfacing score-scale mismatch for %s/%s: core reports "
                    "score_scale=%r%s but min_score=%.4f is drawn on the "
                    "RRF scale (observed ceiling=%.4f). Every result is being "
                    "filtered out; %s. STM did not change the threshold.",
                    server,
                    tool,
                    scale,
                    # Presence only: the model ID is Core's text (#1090).
                    " (reranker reported)" if reranker else "",
                    min_score,
                    result_max,
                    remedy,
                )
                self._score_scale_mismatch_active[key] = None
            # Outside the WARNING latch: every mismatched observation
            # increments the durable row, which is also what reopens an
            # episode a peer process closed (#944).
            self._persist_diagnostic(server, tool, "score_scale_mismatch")
            # The named scale supersedes streak evidence: keep the heuristic
            # counter out of a window the definitive diagnostic already covers.
            self._score_scale_streaks.pop(key, None)
            return

        previous = self._score_scale_streaks.get(key)
        if previous is None or previous.threshold != min_score:
            streak = _ScoreScaleStreak(
                threshold=min_score,
                count=1,
                observed_max=result_max,
            )
        else:
            streak = _ScoreScaleStreak(
                threshold=min_score,
                count=min(previous.count + 1, _SCORE_SCALE_WARNING_STREAK),
                observed_max=max(previous.observed_max, result_max),
            )
        self._score_scale_streaks[key] = streak

        if streak.count < _SCORE_SCALE_WARNING_STREAK:
            return

        # Saturated: WARN on the edge only, persist on every observation from
        # here on — the durable row is shared with peer processes and each
        # write reopens an episode one of them may have closed (#944).
        if previous is None or previous.count < _SCORE_SCALE_WARNING_STREAK:
            if scale == "rrf":
                # Core confirmed the scale, which narrows the causes but does
                # not pin one: the label survives Core's post-fusion score
                # modifiers (time decay, access boost) and non-baseline fusion
                # settings, either of which can push a genuine two-leg
                # agreement under the floor. So this stays a list of
                # possibilities, not an inference (#875).
                cause = (
                    "Core confirms score_scale=rrf; possible causes include "
                    "the fusion running single-leg (one retriever "
                    "contributing), the legs returning disjoint candidates, "
                    "Core's post-fusion score modifiers or non-baseline "
                    "fusion settings lowering the fused scores, or min_score "
                    "being intentionally high; check embedding extras, the "
                    "Core search settings and the LTM logs"
                )
            else:
                cause = (
                    "LTM may be running single-leg/BM25-only or min_score may "
                    "be intentionally high; check embedding extras and LTM logs"
                )
            logger.warning(
                "Surfacing score-scale mismatch for %s/%s: %d consecutive "
                "non-empty LTM searches had max score below active min_score "
                "(observed ceiling=%.4f, min_score=%.4f). %s. "
                "STM did not lower the threshold.",
                server,
                tool,
                _SCORE_SCALE_WARNING_STREAK,
                streak.observed_max,
                min_score,
                cause,
            )
        self._persist_diagnostic(server, tool, "score_ceiling_below_min")

    def _persistable_query(self, query: str) -> str:
        """Return the form of ``query`` that gets written to
        ``surfacing_events.query`` (#352 part 3).

        When ``persist_query_text=True`` (default, backward-compatible)
        this is just ``query``. When ``False``, the engine substitutes a
        keyed digest with an ``hmac-sha256:`` prefix (``_hashed_query``) so
        the persisted value is an opaque ID rather than user-derived text. The
        in-memory ``RelevanceGate.record_surfacing(query)`` cooldown
        signal (and the in-flight ``query`` argument used for similarity
        comparison, dedup, formatter rendering, etc.) intentionally keeps
        the raw text of a non-sensitive query — this knob only governs **two output fields**: the
        persisted row and the surface webhook's ``query``. The LTM search
        still receives the raw text; a query that matches a sensitive
        pattern is never searched for at all, regardless of this knob
        (``surface()`` skips it as ``sensitive_query``).

        Secret guard: regardless of ``persist_query_text``, a query whose
        text matches a known sensitive pattern (API key, bearer token, JWT,
        ``password=``/``api_key=`` assignment, private-key header, email
        address) is hashed here too. ``surface()`` stops such a query before
        a surfacing event is persisted or a webhook fires (its opportunity row
        keeps only the digest), so this is a second line for any writer that
        does not pass through it. This deliberately scans the FULL default set
        — credentials *and* PII — unlike the LLM compression routing gate,
        which scans ``CREDENTIAL_PATTERNS`` only: an email is fine to show
        an external summarizer but not fine to persist. Only the persisted
        value and the webhook ``query`` are affected — a non-sensitive
        in-flight ``query`` keeps its raw text as described above.
        """
        if not self._config.persist_query_text:
            return self._hashed_query(query)
        if contains_sensitive_content(query):
            return self._hashed_query(query)
        return query

    def _hashed_query(self, query: str) -> str:
        """Return the keyed ``hmac-sha256:`` + 16-hex-char digest form of *query*.

        Keyed so a stored or webhook-delivered digest of a short or guessable
        query cannot be confirmed by hashing candidates offline (#1381).
        """
        return query_digest(query, self._query_digest_key)

    def _active_min_score(self, tool: str, score_ceiling: float | None = None) -> float:
        """Return the score floor currently used for surfacing decisions.

        Pure read. Moving the threshold is :meth:`_maybe_auto_tune`'s job,
        which has to await a worker thread — the tuner reads four feedback
        aggregates and may write one row, and that is not work to do on the
        event loop while other calls are in flight (#996).

        *score_ceiling* caps the tuned value at this batch's cap
        (:meth:`AutoTuner.effective_ceiling`). This is what keeps the filter
        attainable (#1062): the tuner never rewrites a stored value on a cap
        that may be a guess, so the stored value (what
        ``stm_surfacing_stats`` shows) can be higher than the one applied —
        for a value learned before this cap existed, one learned under a
        higher reference, or a concurrent call for the same tool raising it
        under its own batch's higher cap. Pins and the configured default are
        never capped.
        """
        tool_cfg = self._config.context_tools.get(tool)
        if tool_cfg is not None and tool_cfg.min_score is not None:
            return tool_cfg.min_score
        if self._auto_tuner is not None:
            tuned = self._auto_tuner.get_effective_min_score(tool)
            if score_ceiling is None:
                return tuned
            return min(tuned, self._auto_tuner.effective_ceiling(score_ceiling))
        return self._config.min_score

    async def _maybe_auto_tune(self, tool: str, score_ceiling: float | None = None) -> None:
        """Let the AutoTuner re-read feedback and move ``min_score``, off-loop.

        Skipped for a pinned tool: :meth:`_active_min_score` returns the pin
        before consulting the tuner, so learning for that tool would move a
        threshold nothing reads — the pre-existing "pinned tools don't learn"
        behavior, kept explicit now that the call is no longer nested inside
        the score lookup.

        *score_ceiling* is the batch's cap (:meth:`_batch_score_ceiling`);
        both directions are bounded by it (:meth:`AutoTuner.maybe_adjust`,
        #1062).

        A failure here is not the caller's problem: the tuner reads feedback
        aggregates on a database a peer process may hold, and a locked read
        must leave surfacing on the current threshold, not fault the call.
        """
        if self._auto_tuner is None:
            return
        tool_cfg = self._config.context_tools.get(tool)
        if tool_cfg is not None and tool_cfg.min_score is not None:
            return
        try:
            await self._await_store_write(
                functools.partial(self._auto_tuner.maybe_adjust, tool, score_ceiling=score_ceiling)
            )
        except Exception:
            # Includes the queue ceiling: a tuner pass that cannot be afforded
            # leaves surfacing on the threshold it already had.
            logger.debug("AutoTuner adjustment failed for %s", tool, exc_info=True)

    def _scale_gate_suspends(self, tool: str, score_scale: str | None) -> bool:
        """Return True when this batch's core-reported scale suspends the
        global/auto-tuned ``min_score`` filter (see
        ``SurfacingConfig.scale_gated_min_score``).

        Only a KNOWN non-RRF label suspends: an absent scale (compact format,
        pre-#1781 cores, compose on a pre-#1796 core) or an unrecognized label
        keeps unconditional filtering — the gate never guesses. A compose
        schema-4 core (#1796) reports the scale, so the compose path is now
        gated too. A per-tool ``context_tools.<tool>.min_score`` pin is
        explicit operator intent and always keeps the filter active.
        """
        if not self._config.scale_gated_min_score:
            return False
        if score_scale is None or score_scale not in KNOWN_SCORE_SCALES or score_scale == "rrf":
            return False
        tool_cfg = self._config.context_tools.get(tool)
        return tool_cfg is None or tool_cfg.min_score is None

    @property
    def injection_mode(self) -> str:
        """Formatter injection mode — ``"prepend"``, ``"append"``, or ``"section"``.

        Read by ``ProxyManager`` to decide whether progressive-path surfacing
        is safe: only ``append``/``section`` keep the
        ``PROGRESSIVE_FOOTER_TOKEN`` concat invariant that
        ``stm_proxy_read_more`` depends on.
        """
        return self._config.injection_mode

    def get_min_score_snapshot(self) -> dict:
        """Return the current min_score state for observability.

        Read by ``server.py::stm_surfacing_stats`` to render which tools
        have been auto-tuned away from the default and which are still
        accumulating samples. ``adjusted`` only contains tools whose
        ``AutoTuner.maybe_adjust`` has fired this process; an empty dict
        with ``enabled=True`` means auto-tuning is on but no tool has
        moved off the default yet (either insufficient samples, or ratios
        inside the tuner's no-op region: negative ratio at or below 0.6
        *and* helpful ratio at or below 0.8).

        ``overrides`` maps tool name → pinned ``min_score`` from
        ``context_tools.<tool>.min_score``. These tools bypass the
        auto-tuner entirely (see ``_do_surface`` — tool_cfg override
        takes precedence over ``maybe_adjust``), so the formatter must
        suppress readiness labels for them or it implies the tuner
        could change a threshold the operator has explicitly pinned.
        """
        adjusted: dict[str, float] = (
            self._auto_tuner.adjustments if self._auto_tuner is not None else {}
        )
        overrides: dict[str, float] = {
            tool: tcfg.min_score
            for tool, tcfg in self._config.context_tools.items()
            if tcfg.min_score is not None
        }
        return {
            "default": self._config.min_score,
            "auto_tune_enabled": self._config.auto_tune_enabled and self._auto_tuner is not None,
            "auto_tune_min_samples": self._config.auto_tune_min_samples,
            "adjusted": adjusted,
            "overrides": overrides,
            # Last core-REPORTED scale (#1781/#1796): ``None`` means no
            # structured search or compose bundle this process carried the key
            # (pre-#1781 core, compact format, or compose on a pre-#1796 core)
            # — not that scores are RRF.
            # ``filter_suspended`` is the process-level summary — "the last
            # reported scale suspends the filter for unpinned tools" — not a
            # per-tool verdict (pinned tools always keep the filter).
            "score_scale": {
                "last_reported": self._last_score_scale,
                "reranker": self._last_reranker,
                "gate_enabled": self._config.scale_gated_min_score,
                "filter_suspended": (
                    self._config.scale_gated_min_score
                    and self._last_score_scale is not None
                    and self._last_score_scale in KNOWN_SCORE_SCALES
                    and self._last_score_scale != "rrf"
                ),
            },
        }

    async def surface(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        response_text: str,
        *,
        trace_id: str | None = None,
        context_query: str | None = None,
        source_response_chars: int | None = None,
        deadline_monotonic: float | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
        tool_use_id: str | None = None,
        agent_id: str | None = None,
        host: str | None = None,
    ) -> str:
        """Surface relevant memories and inject into response_text.

        When memories are injected, the result is the formatter's
        ``SurfacedText``, returned unchanged: it reports the memory block as a
        part beside the joined text, which is where the proxy reads it from.

        Returns the original response_text unmodified if:
        - surfacing is disabled
        - circuit breaker is open
        - relevance gate rejects the call
        - timeout exceeded

        ``deadline_monotonic`` — an absolute ``time.monotonic()`` point — lets
        a caller that is itself deadline-bounded (the daemon, whose client
        gives up after ``hook.daemon_timeout_seconds``) shrink this call's
        timeout below ``timeout_seconds``. It never *raises* the configured
        ceiling. Passing it keeps the abort inside :meth:`surface` instead of
        letting the caller cancel it from outside: the
        :class:`asyncio.TimeoutError` path below records the fault, logs, and
        counts the failure toward the breaker (#579), and an outside
        cancellation skips all three, so the breaker never opens and every
        subsequent call pays the full timeout again.
        :meth:`_run_within` is what makes that abort reliably ours to raise
        rather than a race against the caller's backstop (#720). What it
        covers is one LTM operation — the adapter's ``search``/compose call,
        including any reconnect and retry it makes inside it: the cache
        lookup and the per-key
        stampede lock sit outside it, so no timer of this call's is armed
        while it waits for an identical one (#998). One case still books
        without an LTM request — a caller that supplied a ``deadline_monotonic``
        which the wait consumed, and whose post-lock cache re-check then
        misses. That is #720's standing decision that pre-work timeouts are
        booked, not a second version of #998, and revisiting it is its own
        change. A cancellation that reaches here
        is therefore one this call did not start — a shutdown, a client
        hanging up — and propagates unbooked rather than charging a healthy
        LTM. Unbooked on the breaker, that is: it still gives back the
        rate-limit slot the gate claimed for it, because a call cancelled
        before it reached the LTM path spent nothing (#1000).

        ``session_id`` / ``cwd`` / ``tool_use_id`` / ``agent_id`` are the host's
        identifiers for a native-tool hook call (``mms hook``); proxied MCP calls
        pass none. ``session_id`` / ``tool_use_id`` / ``agent_id`` are stored on
        the surfacing event row (``host_session_id`` / ``tool_use_id`` /
        ``host_agent_id``) so the row names the host transcript the call was
        written to; none of them is logged, and ``cwd`` is never stored.
        ``host`` is the hook host's tag; only a ``claude`` call can be drawn
        for the holdout (``holdout_rate``), which the proxy path never is.

        Every call past the ``disabled`` check leaves one
        ``surfacing_opportunities`` row behind (engines with a feedback tracker
        only, subject to ``opportunities_enabled`` / ``opportunities_sample_rate``),
        labelled with how it ended — including a cancellation or an exception,
        which still propagate unchanged. The row is queued fire-and-forget from
        the ``finally`` below; nothing here waits on it.
        """
        if not self._config.enabled:
            self._observability.record_skip(tool, "disabled")
            return response_text

        # The window is armed inside ``_do_surface``, once the cache lookup
        # and the per-key lock are behind us (#998); the scope carries back
        # what was armed so the timeout log reports the real limit, and carries
        # this call's decision to the ``finally`` below from wherever it is made.
        scope = _TimerScope(seconds=self._config.timeout_seconds)
        gate_chars = len(response_text) if source_response_chars is None else source_response_chars
        try:
            return await self._surface_entered(
                server,
                tool,
                arguments,
                response_text,
                gate_chars=gate_chars,
                scope=scope,
                trace_id=trace_id,
                context_query=context_query,
                deadline_monotonic=deadline_monotonic,
                host=_HostCall(
                    session_id=session_id,
                    cwd=cwd,
                    tool_use_id=tool_use_id,
                    agent_id=agent_id,
                    host_tag=host,
                ),
            )
        except asyncio.CancelledError:
            if scope.opportunity.decision is None:
                self._skip(scope, tool, "cancelled")
            raise
        except BaseException as exc:
            # Only reachable from work outside ``_surface_entered``'s own
            # handlers — query extraction, the gate, a handler that itself
            # raised — or an interpreter-level exit. Labelled for the row, not
            # counted: the observability counters keep their existing meaning.
            if scope.opportunity.decision is None:
                scope.opportunity.decision = f"error:{type(exc).__name__}"
            raise
        finally:
            self._queue_opportunity(
                server, tool, arguments, gate_chars, session_id, scope.opportunity
            )

    async def _surface_entered(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        response_text: str,
        *,
        gate_chars: int,
        scope: _TimerScope,
        trace_id: str | None,
        context_query: str | None,
        deadline_monotonic: float | None,
        host: _HostCall,
    ) -> str:
        """:meth:`surface` past its ``disabled`` check; every exit records its
        decision on ``scope.opportunity`` as well as on the counters."""
        self._maybe_cleanup_expired()

        # An explicit caller query is an intentional retrieval request and may
        # override the automatic response-size heuristic.
        if gate_chars < self._config.min_response_chars and not context_query:
            self._skip(scope, tool, "response_too_short")
            return response_text

        if self._circuit_breaker.is_open:
            self._skip(scope, tool, "circuit_open")
            self._persist_fault(server, tool, "circuit_open")
            logger.debug("Surfacing skipped: circuit breaker open for %s/%s", server, tool)
            return response_text

        query = self._extractor.extract_query(
            server, tool, arguments, self._config, context_query=context_query, cwd=host.cwd
        )
        if query is None:
            self._skip(scope, tool, "no_query")
            logger.debug("Surfacing skipped: no query extracted for %s/%s", server, tool)
            return response_text
        scope.opportunity.query_digest = self._hashed_query(query)
        scope.opportunity.query_tokens = len(query.split())
        if contains_sensitive_content(query):
            # Never send raw credentials/PII to a remote LTM. Its digest is no
            # query either — it carries none of the original's meaning — so
            # the call ends here, before it claims a rate-limit slot or starts
            # an LTM round trip.
            self._skip(scope, tool, "sensitive_query")
            logger.debug("Surfacing skipped: sensitive query for %s/%s", server, tool)
            return response_text
        # On pass the gate eagerly claims a rate-limit slot; the claim token
        # rides along so a path that ends up starting no LTM work can give
        # back exactly its own slot (``release_claim``).
        rate_claim = self._gate.should_surface(server, tool, query)
        if not isinstance(rate_claim, RateClaim):
            # Gate has already counted the specific reason internally. Avoid
            # double-counting by only labelling the call here.
            scope.opportunity.decision = _skip_label(rate_claim.reason)
            logger.debug(
                "Surfacing skipped: gate rejected %s/%s (query=%s)",
                server,
                tool,
                query[:50],
            )
            return response_text

        try:
            # Inside the ``try`` on purpose: resolution awaits an executor, and
            # a cancellation or failure there must unwind through the same
            # handlers and the rate-claim release below as any other pre-work.
            project_scope = await self._project_scope_for(tool, host)
            return await self._do_surface(
                server,
                tool,
                arguments,
                response_text,
                query,
                trace_id=trace_id,
                deadline_monotonic=deadline_monotonic,
                scope=scope,
                host=host,
                project_scope=project_scope,
            )
        except asyncio.TimeoutError:
            self._outcome(scope, tool, "error_timeout")
            self._persist_fault(server, tool, "error_timeout")
            logger.warning(
                "Surfacing timed out for %s/%s (%.1fs limit)",
                server,
                tool,
                # Clamped: the pre-work branch in ``_do_surface`` reaches
                # here with a window already spent, and a negative "limit"
                # reads as a bug.
                max(scope.seconds, 0.0),
            )
            # A hung LTM must open the breaker like an erroring one (#579): a
            # timeout is a degraded dependency. Without counting it, every
            # eligible call pays the full timeout indefinitely and the breaker
            # never opens.
            self._circuit_breaker.record_failure()
            return response_text
        except _DependencyFault:
            self._circuit_breaker.record_failure()
            return response_text
        except _OperationalSkip:
            return response_text
        except Exception:
            self._outcome(scope, tool, "error_other")
            self._persist_fault(server, tool, "error_other")
            logger.warning("Surfacing failed for %s/%s", server, tool, exc_info=True)
            self._circuit_breaker.record_failure()
            return response_text
        finally:
            # One place decides whether the eager claim was spent, because a
            # cancellation is not one of the exits that can decide for itself:
            # it can arrive at any await between the claim and the LTM path —
            # today the queue for the per-key stampede lock — and by then the
            # unwinding code no longer knows which side of the line it is on
            # (#1000). Releasing on ``not ltm_attempted`` covers those exits
            # and any await added later in that same stretch, instead of
            # leaving the next one to leak a slot silently. An await added
            # *past* the marker is on the spent side by construction — which is
            # why the marker sits where the spending starts.
            if not scope.ltm_attempted:
                self._gate.release_claim(rate_claim)

    def _pinned_namespace(self, tool: str) -> str | None:
        tool_cfg = self._config.context_tools.get(tool)
        if tool_cfg and tool_cfg.namespace:
            return tool_cfg.namespace
        return self._config.default_namespace

    async def _project_scope_for(self, tool: str, host: _HostCall) -> ProjectScope:
        """The repository scope for a hook call, or :data:`INACTIVE`.

        Spawns nothing unless the call carries ``cwd``, scoping is enabled and
        no namespace is pinned for the tool.
        """
        if (
            host.cwd is None
            or not self._config.project_scope_from_cwd
            or self._pinned_namespace(tool) is not None
        ):
            return INACTIVE
        return await self._project_scopes.get(host.cwd)

    def _excluded(self, namespace: object) -> bool:
        if not isinstance(namespace, str):
            return False
        return any(
            fnmatch.fnmatchcase(namespace, pattern) for pattern in self._config.exclude_namespaces
        )

    def _namespace_excluded(self, result: Any) -> bool:
        meta = getattr(getattr(result, "chunk", None), "metadata", None)
        return self._excluded(getattr(meta, "namespace", None))

    def _drop_excluded_neighbours(self, result: Any) -> None:
        """Remove excluded context-window neighbours; the formatter renders
        them next to the hit, so they would otherwise inject the namespace
        the hit itself was allowed past."""
        ctx = getattr(result, "context", None)
        if not isinstance(ctx, RemoteContextInfo):
            return
        before = tuple(c for c in ctx.window_before if not self._excluded(c.namespace))
        after = tuple(c for c in ctx.window_after if not self._excluded(c.namespace))
        if len(before) != len(ctx.window_before) or len(after) != len(ctx.window_after):
            result.context = replace(ctx, window_before=before, window_after=after)

    async def handle_feedback(
        self,
        surfacing_id: str,
        rating: str,
        memory_id: str | None = None,
    ) -> str:
        """Record feedback for a surfaced memory.

        On a ``helpful`` rating, also boosts the chunk's ``access_count`` in
        core via ``mem_do(action="increment_access")`` so the search pipeline
        can rank it higher next time. The boost is guarded with an in-memory
        per-event set so multiple "helpful" ratings for the same surfacing
        event only trigger one increment.

        On a ``not_relevant`` or ``already_known`` rating, adds the
        ``(server, tool, memory_id)`` tuples to ``_invalidated_ids`` so
        subsequent cache hits for the same ``server/tool/query`` filter
        them out. Without this, a repeat query inside the ``SurfacingCache``
        TTL window would resurface the memory the agent just rejected.
        """
        if self._feedback_tracker is None:
            return "Feedback tracking is not enabled."
        # Checked here, not only inside the write: an unusable rating has no
        # store answer to wait for, and a queue would otherwise turn a plain
        # refusal into "busy, it may still be recorded".
        invalid = rating_error(rating)
        if invalid is not None:
            return invalid

        try:
            result = await self._await_store_write(
                self._feedback_tracker.record_feedback, surfacing_id, rating, memory_id
            )
        except StoreWriteQueueFull:
            # Refused before it was queued, so nothing is on its way and the
            # rating has no in-memory consequence either.
            logger.debug("Feedback store queue full; rating refused", exc_info=True)
            return FEEDBACK_STORE_UNAVAILABLE
        except asyncio.CancelledError:
            # The write is queued and shielded, so the rejection is durable
            # even though this call is going away. Apply its filter for the
            # same reason the timeout path does.
            self._invalidate_negative_ratings(surfacing_id, [(memory_id, rating)])
            raise
        except asyncio.TimeoutError:
            # The write is queued behind a busy store and still shielded, so it
            # will land — this call just cannot confirm it. The negative
            # rating's cache filter is applied anyway: it is in-memory, it is
            # what stops the memory the agent just rejected from coming
            # straight back out of a warm entry, and applying it for a rating
            # that somehow never landed costs one memory not resurfacing this
            # session. The access boost is not: that writes to the LTM, and an
            # unconfirmed rating is no basis for it.
            self._invalidate_negative_ratings(surfacing_id, [(memory_id, rating)])
            return FEEDBACK_STORE_BUSY

        if isinstance(result, str) and result.startswith("Error"):
            return result

        if rating in ("not_relevant", "already_known"):
            self._invalidate_cache_for_feedback(surfacing_id, memory_id)

        if rating == "helpful" and surfacing_id not in self._boosted_event_ids:
            # Claim the guard optimistically BEFORE the increment_access
            # await so a concurrent "helpful" for the same surfacing_id
            # observes the claim and short-circuits. Rolled back on failure
            # so the documented "retry on failure" behavior is preserved.
            self._boosted_event_ids[surfacing_id] = None
            try:
                if memory_id:
                    target_ids: list[str] = [memory_id]
                else:
                    target_ids = self._feedback_tracker.store.get_memory_ids_for_surfacing(
                        surfacing_id
                    )
                if target_ids:
                    with traced(
                        "surfacing_feedback_boost",
                        metadata={
                            "surfacing_id": surfacing_id,
                            "chunk_count": len(target_ids),
                        },
                    ):
                        await self._increment_access_with_timeout(target_ids)
                    _fifo_prune(self._boosted_event_ids, self._boosted_event_ids_max)
                else:
                    # No memories to boost — release the guard so a later
                    # call with a resolvable memory_id can retry.
                    self._boosted_event_ids.pop(surfacing_id, None)
            except Exception:
                self._boosted_event_ids.pop(surfacing_id, None)
                logger.debug(
                    "Failed to boost access_count for surfacing %s",
                    surfacing_id,
                    exc_info=True,
                )

        return result

    async def handle_feedback_batch(
        self,
        surfacing_id: str,
        ratings: list[dict],
    ) -> str:
        """Record feedback for multiple memories from one surfacing event.

        Each entry is ``{"memory_id": str, "rating": str}``; unknown keys
        (e.g. a future ``note``) are ignored. Fans out to the same
        record / invalidation / boost routines as :meth:`handle_feedback`
        so the single-call and batched paths share side-effect semantics.
        ``helpful`` boosts collapse to one ``increment_access`` call
        covering every helpful memory id, keeping the per-event guard
        enforceable when single and batched calls interleave for the
        same surfacing event.
        """
        if self._feedback_tracker is None:
            return "Feedback tracking is not enabled."
        if not ratings:
            return "Error: `ratings` must contain at least one entry."

        parsed: list[tuple[str, str]] = []
        for i, entry in enumerate(ratings):
            if not isinstance(entry, dict):
                return f"Error: ratings[{i}] must be an object."
            mid = entry.get("memory_id")
            rat = entry.get("rating")
            if not isinstance(mid, str) or not mid:
                return f"Error: ratings[{i}] missing string `memory_id`."
            if not isinstance(rat, str):
                return f"Error: ratings[{i}] missing string `rating`."
            # Deliberately NOT pre-checked against ``VALID_RATINGS`` the way
            # the single-rating path is: a batch fails only the entry whose
            # value is unusable and records the rest, so the verdict has to
            # come back per entry from the write itself.
            parsed.append((mid, rat))

        # Every row in one worker hop, then the in-memory side effects on the
        # loop. Recording moved off-loop wholesale (#996); doing it per entry
        # would pay the queue wait N times and let a cancellation land a
        # partial batch.
        try:
            results = await self._await_store_write(
                record_feedback_batch, self._feedback_tracker, surfacing_id, parsed
            )
        except StoreWriteQueueFull:
            logger.debug("Feedback store queue full; batch refused", exc_info=True)
            return FEEDBACK_STORE_UNAVAILABLE
        except asyncio.CancelledError:
            self._invalidate_negative_ratings(surfacing_id, parsed)
            raise
        except asyncio.TimeoutError:
            # Same rule as the single-rating path: apply the in-memory filter
            # for every negative in the batch, skip the LTM-facing boost.
            self._invalidate_negative_ratings(surfacing_id, parsed)
            return FEEDBACK_STORE_BUSY
        recorded = 0
        errors: list[str] = []
        helpful_ids: list[str] = []
        seen_helpful: set[str] = set()
        for i, (mid, rat) in enumerate(parsed):
            result = results[i]
            if isinstance(result, str) and result.startswith("Error"):
                errors.append(f"ratings[{i}]: {result}")
                continue
            recorded += 1
            if rat in ("not_relevant", "already_known"):
                self._invalidate_cache_for_feedback(surfacing_id, mid)
            elif rat == "helpful" and mid not in seen_helpful:
                seen_helpful.add(mid)
                helpful_ids.append(mid)

        if helpful_ids and surfacing_id not in self._boosted_event_ids:
            # Claim the guard before the await so a concurrent helpful
            # rating for the same surfacing_id short-circuits — same shape
            # as the single-rating path.
            self._boosted_event_ids[surfacing_id] = None
            try:
                with traced(
                    "surfacing_feedback_boost",
                    metadata={
                        "surfacing_id": surfacing_id,
                        "chunk_count": len(helpful_ids),
                    },
                ):
                    await self._increment_access_with_timeout(helpful_ids)
                _fifo_prune(self._boosted_event_ids, self._boosted_event_ids_max)
            except Exception:
                self._boosted_event_ids.pop(surfacing_id, None)
                logger.debug(
                    "Failed to boost access_count for surfacing %s",
                    surfacing_id,
                    exc_info=True,
                )

        summary = f"Feedback recorded: {recorded}/{len(parsed)} entries"
        if errors:
            summary += " — " + "; ".join(errors)
        return summary

    async def _increment_access_with_timeout(self, chunk_ids: list[str]) -> None:
        """Best-effort LTM boost for helpful feedback.

        Feedback recording must not block behind LTM startup or a stalled
        network transport. Bound the whole adapter call, including lazy
        connection setup, with the same surfacing timeout budget.
        """
        await asyncio.wait_for(
            self._mcp_adapter.increment_access(chunk_ids),
            timeout=self._config.timeout_seconds,
        )

    def _invalidate_negative_ratings(
        self, surfacing_id: str, ratings: Sequence[tuple[str | None, str]]
    ) -> None:
        """Apply the cache filter for every negative rating in *ratings*.

        Used where a rating's write is durable but this call cannot see its
        result — it timed out, or the caller was cancelled while the shielded
        write was still on its way. The filter is in-memory and conservative:
        applying it for a rating that somehow never landed costs one memory
        not resurfacing this session, while skipping it lets the memory the
        agent just rejected come straight back out of a warm entry.
        """
        for memory_id, rating in ratings:
            if rating in ("not_relevant", "already_known"):
                self._invalidate_cache_for_feedback(surfacing_id, memory_id)

    def _invalidate_cache_for_feedback(self, surfacing_id: str, memory_id: str | None) -> None:
        """Populate ``_invalidated_ids`` from a surfacing event.

        Looks up the event's ``(server, tool, memory_ids)`` and adds one
        tuple per memory id to the filter set. When ``memory_id`` is given
        only that id is invalidated; otherwise every memory recorded for
        the surfacing event is invalidated (i.e. a blanket rejection).
        """
        if self._feedback_tracker is None:
            return
        try:
            event = self._feedback_tracker.store.get_surfacing_event(surfacing_id)
        except Exception:
            logger.debug(
                "Failed to look up surfacing event for invalidation of %s",
                surfacing_id,
                exc_info=True,
            )
            return
        if event is None:
            return
        server = event["server"]
        tool = event["tool"]
        if memory_id is not None and memory_id not in event["memory_ids"]:
            # The store refuses a rating for a memory this event never
            # carried, and the filter must refuse it for the same reason: the
            # paths that call this before knowing the write's result would
            # otherwise let a foreign ID suppress unrelated cached results.
            return
        target_ids = [memory_id] if memory_id else event["memory_ids"]
        for mid in target_ids:
            self._invalidated_ids[(server, tool, mid)] = None
        _fifo_prune(self._invalidated_ids, self._invalidated_ids_max)

    def _feedback_demoted_ids(self, memory_ids: list[str]) -> set[str]:
        """Return IDs that accumulated enough durable negative feedback.

        This is STM-side shadow demotion for memories the LTM still ranks
        above ``min_score`` after repeated ``not_relevant`` / ``already_known``
        ratings. It deliberately filters only the current candidate set and
        leaves the LTM rank untouched until core grows a symmetric demotion
        action.
        """
        if (
            self._feedback_tracker is None
            or not self._record_feedback_events
            or not self._config.feedback_demotion_enabled
            or not memory_ids
        ):
            return set()
        try:
            counts = self._feedback_tracker.store.get_negative_feedback_counts(memory_ids)
        except Exception:
            logger.debug("Failed to load negative feedback counts", exc_info=True)
            return set()
        threshold = self._config.feedback_demotion_negative_threshold
        return {mid for mid, count in counts.items() if count >= threshold}

    def _claim_surfaced_ids(self, ids: list[str]) -> list[str]:
        """Record memory IDs as surfaced this session, FIFO-pruning to
        ``_surfaced_ids_max``. Shared by the miss path and the cache-hit path so
        a memory injected either way is deduped against later misses (evicting
        the oldest half once the cap is exceeded).

        Returns the IDs this call actually introduced. A cache hit deliberately
        re-claims IDs the miss that filled the entry already holds, so only
        that subset is this call's to give back if it ends up delivering
        nothing.
        """
        introduced = [mid for mid in ids if mid not in self._surfaced_ids]
        for mid in ids:
            self._surfaced_ids[mid] = None
        _fifo_prune(self._surfaced_ids, self._surfaced_ids_max)
        return introduced

    def _release_surfaced_ids(self, ids: list[str]) -> None:
        """Give back session-dedup reservations a cancelled call never used.

        Only the ones it introduced: another call may be delivering the same
        memory right now, and dropping its claim would let a later miss
        surface that memory a second time.
        """
        for mid in ids:
            self._surfaced_ids.pop(mid, None)

    async def _render_cached(
        self,
        cached: list[Any],
        response_text: str,
        query: str,
        server: str,
        tool: str,
        *,
        scope: _TimerScope,
        host: _HostCall = _NO_HOST_CALL,
        project_scope: ProjectScope = INACTIVE,
    ) -> str:
        """Render a cached surfacing result into the response_text, or pass
        the response through unchanged if the cache entry is an empty list
        (the deliberate "no results for this query" case).

        Registers a new surfacing event in the feedback tracker so the agent
        can submit ``stm_surfacing_feedback`` for the rendered surfacing_id.
        Without this, cached hits generate orphan IDs that the feedback store
        cannot resolve, silently breaking the feedback learning loop.

        Filters out memory IDs in ``_invalidated_ids`` — memories the agent
        already rated ``not_relevant`` or ``already_known`` within the cache
        TTL window — and re-applies the durable feedback-demotion filter,
        symmetric with the miss path: a memory that crossed the
        negative-feedback threshold after this entry was cached (e.g.
        feedback recorded by another process sharing ``stm_feedback.db``,
        which never reaches this engine's in-memory sets) must not keep
        resurfacing from a warm entry for the rest of the TTL. A
        filtered-empty result pass-throughs like the natural empty case.
        """
        # Track whether the entry started non-empty so we can distinguish a
        # ``no_results_invalidated`` outcome (had results, all rejected) from
        # ``no_results_empty_cache`` (the deliberate "no results" cache entry
        # written by ``_do_surface_miss`` when LTM returned nothing relevant).
        was_empty = not cached
        # Entries keep the scale they were stamped with at miss time.
        scope.opportunity.score_scale = self._result_score_scale(cached)[0]
        if cached and self._invalidated_ids:
            original_count = len(cached)
            cached = [
                r
                for r in cached
                if getattr(r, "pinned", False)
                or (server, tool, str(r.chunk.id)) not in self._invalidated_ids
            ]
            if len(cached) < original_count:
                logger.debug(
                    "Surfacing cache filter: %s/%s %d→%d (invalidated)",
                    server,
                    tool,
                    original_count,
                    len(cached),
                )
        # ``_feedback_demoted_ids`` gates itself on the tracker /
        # ``record_feedback_events`` / ``feedback_demotion_enabled``, so the
        # dedup-only daemon path and no-tracker engines skip the DB read.
        demoted_all = False
        if cached:
            demoted_ids = self._feedback_demoted_ids(
                [str(r.chunk.id) for r in cached if not getattr(r, "pinned", False)]
            )
            if demoted_ids:
                original_count = len(cached)
                cached = [
                    r
                    for r in cached
                    if getattr(r, "pinned", False) or str(r.chunk.id) not in demoted_ids
                ]
                demoted_all = not cached
                logger.debug(
                    "Surfacing cache filter: %s/%s %d→%d (demoted)",
                    server,
                    tool,
                    original_count,
                    len(cached),
                )
        if not cached:
            if was_empty:
                self._skip(scope, tool, "no_results_empty_cache")
            elif demoted_all:
                # Same label as the miss path's all-demoted branch: the
                # operator sees demotion (not invalidation) suppressing the
                # cached result.
                self._skip(scope, tool, "no_results_demoted")
            else:
                self._skip(scope, tool, "no_results_invalidated")
            logger.debug("Surfacing cache hit (empty) for %s/%s", server, tool)
            return response_text
        logger.debug("Surfacing cache hit (%d results) for %s/%s", len(cached), server, tool)
        # Reclaim the injected IDs into the session-dedup set, symmetric with
        # the miss path, so a memory re-shown from cache is deduped against
        # later misses (e.g. one FIFO-evicted from _surfaced_ids but still in a
        # cache entry). We deliberately do NOT *filter* the cached list against
        # _surfaced_ids: the miss already claimed these IDs, so filtering would
        # empty a normal repeated-query cache hit and break the
        # concurrent-identical-query contract. Cooldown refresh
        # (record_surfacing) and cross-session mark_surfaced stay miss-only by
        # design.
        # See the miss path: the event row is tracker-gated telemetry;
        # ``record_feedback_events`` gates only whether the ID is advertised
        # as a rating prompt, so a no-tracker path skips the row and a
        # feedback-loop-off path records it prompt-free.
        surfacing_id: str | None = None
        if self._feedback_tracker is not None:
            surfacing_id = uuid.uuid4().hex[:16]
        advertised_id = surfacing_id if self._record_feedback_events else None
        # Same floor the miss path rendered with: the tuned value capped at the
        # cached batch's own cap (#1062), so a hit does not relabel a result.
        score_floor = self._active_min_score(tool, self._batch_score_ceiling(cached))
        manifest = self._formatter.render(
            response_text,
            cached,
            query,
            surfacing_id=advertised_id,
            score_floor=score_floor,
            home_namespaces=project_scope.namespaces,
        )
        delivered_ids = list(manifest.delivered_ids)
        delivered_set = set(delivered_ids)
        # Gate on rendered bullets, not delivered IDs: a bullet whose ID fails
        # the formatter's display gate is still delivered content and must not
        # drop the whole injection (the id-less degradation contract).
        if manifest.rendered_bullets == 0:
            self._skip(scope, tool, "empty_render")
            return response_text
        claimed = self._claim_surfaced_ids(delivered_ids)
        arm: str | None = None
        if surfacing_id is not None:
            assert self._feedback_tracker is not None
            # Named on the opportunity before the write can fail: the row
            # then points at the event this call attempted, landed or not.
            scope.opportunity.surfacing_id = surfacing_id
            memory_paths = _memory_path_inputs(manifest, cached)
            # Same draw as the miss path. The daemon runs with the cache off,
            # but a zero TTL still lets a lookup on the same clock tick hit.
            arm, holdout_rate = self._draw_arm(host, memory_paths)
            scope.opportunity.arm = arm
            scope.opportunity.holdout_rate = holdout_rate
            try:
                # The row does not exist when the store closed under this
                # call; ``_record_or_raise`` turns that into a failure, so the
                # ID is withdrawn below and a lost draw is counted.
                await self._await_store_write(
                    _record_or_raise,
                    functools.partial(
                        self._feedback_tracker.record_surfacing,
                        surfacing_id=surfacing_id,
                        server=server,
                        tool=tool,
                        query=self._persistable_query(query),
                        memory_ids=delivered_ids,
                        scores=[
                            r.score
                            for r in cached
                            if not getattr(r, "pinned", False) and str(r.chunk.id) in delivered_set
                        ],
                        # Cached entries keep the scale they were stamped with
                        # at miss time, so the hit-path row carries it too.
                        score_scale=self._result_score_scale(cached)[0],
                        provenance=_event_provenance(
                            manifest, advertised_id, host, arm, holdout_rate
                        ),
                        memory_paths=memory_paths,
                    ),
                    on_abandoned_failure=self._holdout_write_lost(arm),
                )
            except asyncio.CancelledError:
                # Same as the miss path: an undelivered render keeps no claim.
                self._release_surfaced_ids(claimed)
                raise
            except Exception as exc:
                logger.warning("Failed to record cached surfacing event", exc_info=True)
                if arm is not None and not isinstance(exc, TimeoutError):
                    self._observability.record_holdout_unrecorded(arm)
                # Kept symmetric with the miss path; the cached path fires no
                # webhook, so this reset has no consumer here — it just states
                # "no row was written" for the next reader.
                surfacing_id = None
                if advertised_id is not None and arm != _WITHHELD:
                    # Same contract as the miss path: withdraw the dead
                    # feedback handle; a prompt-free render stands as-is.
                    # And the same bound: no more bullets than the first
                    # render delivered, whose ids are the ones claimed above.
                    advertised_id = None
                    manifest = self._formatter.render(
                        response_text,
                        cached,
                        query,
                        score_floor=score_floor,
                        home_namespaces=project_scope.namespaces,
                        max_bullets=manifest.rendered_bullets,
                    )
        # Counted once the call is past the point it can be cancelled at: a
        # hit whose event write was still queued when the client hung up
        # delivered nothing, and counting it there would report a surfacing
        # that never reached anyone.
        if arm == _WITHHELD:
            self._outcome(scope, tool, "held_out")
            return response_text
        self._outcome(scope, tool, "surfaced_cache_hit")
        return manifest.text

    async def _do_surface(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        response_text: str,
        query: str,
        *,
        trace_id: str | None = None,
        deadline_monotonic: float | None = None,
        scope: _TimerScope,
        host: _HostCall = _NO_HOST_CALL,
        project_scope: ProjectScope = INACTIVE,
    ) -> str:
        """Cache lookup, per-key stampede lock, then the timed LTM window.

        The full miss path lives in ``_do_surface_miss``; this shell handles
        the cache-check fast path, per-key stampede lock, and post-lock
        double-check, so identical concurrent queries do not run overlapping
        LTM searches and the losing coroutine cannot poison the cache with an
        empty result. Collapse is cache-mediated, not coalescing (see
        ``_key_locks`` init docstring).

        One boundary on "do not overlap", and it is deliberate: a call
        abandoned at timeout *or cancellation* is cancelled but not awaited,
        and the adapter shields its own in-flight request (#664), so the next
        holder of the key can start a search while the abandoned one is still
        unwinding upstream. The alternative is what this change exists to
        remove — making the next caller wait out an unwind nobody bounds —
        and the pile of abandoned ops is what ``_MAX_ABANDONED_OPS`` bounds.

        What keeps the abandoned call from coming back and writing the cache
        behind the new holder is that it stays cancelled: the cache write and
        the session-dedup claim live past its next ``await``, which raises
        :class:`asyncio.CancelledError` instead of returning. That is #290's
        cooperative cancellation contract, which the bundled adapter honours
        on every caller-facing path. An adapter that swallowed a cancellation
        and returned normally would break this guarantee — it would resume
        outside the lock and could overwrite a populated entry with its own
        (empty, by session dedup) result. It would equally break the timeout
        accounting, since its caller has already been told the call aborted.

        None of that is timed, and that is the point (#998). The timer bounds
        one LTM operation and makes its abort bookable as the dependency's
        fault (#579/#720); a wait for the key lock is neither. Timing it made
        a follower raise :class:`asyncio.TimeoutError` without ever having
        called the LTM, and :meth:`surface` charged the core —
        ``error_timeout``, a fault row, a breaker failure — for time the
        follower spent queued behind another call's work. Three of those open the breaker on a core
        that answered every request it was given. So the window is derived
        here, under the lock, by the same reasoning #720 used to derive it
        after the gate and query extraction: whatever pre-work the engine does
        on its own account debits its own time, not the LTM's record.
        """
        # The scope is part of the key: the same query from two repositories
        # searches different namespaces and must not share a cached answer.
        cache_key = framed_digest((server, tool, query, project_scope.key))
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._observability.record_cache("hit")
            # A hit does no LTM work at all, and since #998 nothing here is
            # inside a timed scope to begin with — no timer is armed until the
            # miss branch below derives one. This caller claimed a rate slot
            # before it knew the cache could answer; a hit starts no LTM work,
            # so ``ltm_attempted`` stays false and ``surface()`` gives the slot
            # back (#1000).
            return await self._render_cached(
                cached,
                response_text,
                query,
                server,
                tool,
                scope=scope,
                host=host,
                project_scope=project_scope,
            )

        async with self._key_locks.hold(cache_key):
            # Double-check inside the lock: a coroutine that held the
            # lock ahead of us may have populated the cache already.
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._observability.record_cache("hit")
                return await self._render_cached(
                    cached,
                    response_text,
                    query,
                    server,
                    tool,
                    scope=scope,
                    host=host,
                    project_scope=project_scope,
                )
            self._observability.record_cache("miss")
            # Recorded before the window check below: the lookup happened
            # and missed, whatever the clock then says. (A miss already does
            # not imply an LTM attempt — admission can still refuse one.)
            scope.seconds = effective_timeout = self._effective_timeout(deadline_monotonic)
            if effective_timeout <= 0:
                # Pre-timeout work — gate, query extraction, privacy scan, and
                # now the cache lookup and the queue for the key lock —
                # consumed a deadline-bounded caller's whole window (#720).
                # Book the abort through :meth:`surface`'s timeout branch
                # without starting an LTM round trip that would only be
                # cancelled mid-RPC, spending the LTM's time on an answer
                # nobody reads. No LTM work started also means no rate-limit
                # attempt was made (the cap counts attempts because an attempt
                # spent LTM resources — see ``release_claim``), so
                # :meth:`surface`'s ``finally`` hands the slot back (#1000);
                # the timeout/breaker booking still stands, since real time did
                # pass. Only a caller that supplied a deadline can land
                # here: without one the window is the configured ceiling, so a
                # call released by the lock always gets a full one. With one,
                # this is the one remaining way to book a timeout having sent
                # nothing — kept, rather than quietly reversed, because it is
                # #720's decision and not this change's to make.
                raise asyncio.TimeoutError
            return await self._run_within(
                self._do_surface_miss(
                    server,
                    tool,
                    arguments,
                    response_text,
                    query,
                    cache_key,
                    trace_id=trace_id,
                    scope=scope,
                    host=host,
                    project_scope=project_scope,
                ),
                effective_timeout,
                scope,
            )

    async def _do_surface_miss(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        response_text: str,
        query: str,
        cache_key: str,
        *,
        trace_id: str | None = None,
        scope: _TimerScope,
        host: _HostCall = _NO_HOST_CALL,
        project_scope: ProjectScope = INACTIVE,
    ) -> str:
        """Admission for the one path that starts LTM work, then the work.

        Deliberately not at the top of :meth:`surface`: gating there would also
        refuse cache hits, which need no LTM at all, and would relabel every
        ``no_query`` or gate rejection as ``ltm_draining``.
        """
        if len(self._abandoned_ops) >= _MAX_ABANDONED_OPS:
            # No LTM work started, so this is not an "attempt" by the rate
            # limiter's own definition — ``ltm_attempted`` stays false and
            # ``surface()`` gives the slot back rather than let a run of
            # refusals spend the throttle on nothing.
            self._skip(scope, tool, "ltm_draining")
            self._persist_fault(server, tool, "ltm_draining")
            # Warn once per draining episode (see the latch's init comment):
            # refusals record nothing on the breaker, so with the reset window
            # elapsed every call lands here and per-call warnings would flood
            # the log for as long as the LTM stays wedged.
            if self._draining_warning_latched:
                logger.debug(
                    "Surfacing skipped for %s/%s: %d cancelled LTM operation(s) still unwinding",
                    server,
                    tool,
                    len(self._abandoned_ops),
                )
            else:
                self._draining_warning_latched = True
                logger.warning(
                    "Surfacing skipped for %s/%s: %d cancelled LTM operation(s) still "
                    "unwinding — the LTM is not releasing cancelled calls (further "
                    "refusals log at debug until the pile drains)",
                    server,
                    tool,
                    len(self._abandoned_ops),
                )
            raise _OperationalSkip("ltm_draining")

        # Admission passed: the pile drained below the bound, so the episode
        # is over and the next one deserves its own warning.
        self._draining_warning_latched = False
        return await self._do_surface_miss_admitted(
            server,
            tool,
            arguments,
            response_text,
            query,
            cache_key,
            trace_id=trace_id,
            scope=scope,
            host=host,
            project_scope=project_scope,
        )

    async def _do_surface_miss_admitted(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        response_text: str,
        query: str,
        cache_key: str,
        *,
        trace_id: str | None = None,
        scope: _TimerScope,
        host: _HostCall = _NO_HOST_CALL,
        project_scope: ProjectScope = INACTIVE,
    ) -> str:
        # Past admission, this call takes the LTM path on every branch below
        # — compose or legacy search — so its rate-limit slot is spent whatever
        # the request answers, or fails to (#1000). Marked here rather than
        # around the request itself: the adapter heals its session before the
        # RPC, and a call cancelled in there has already spent LTM/MCP
        # resources, which is exactly what the cap counts. This is the line
        # where spending starts; everything after it, the round trip included,
        # keeps its slot when cancelled.
        scope.ltm_attempted = True
        tool_cfg = self._config.context_tools.get(tool)
        max_results = (
            tool_cfg.max_results
            if tool_cfg and tool_cfg.max_results
            else self._config.effective_max_results()
        )
        # A pinned namespace always wins; otherwise a hook call's repository
        # scope is sent as an exact-name include-list (Core applies it to
        # context-window neighbours too); otherwise search is unscoped.
        namespace: str | list[str] | None = self._pinned_namespace(tool)
        if namespace is None and project_scope.active:
            namespace = list(project_scope.namespaces)

        # Ask a capable core to compose Pinned Context + retrieval under one
        # budget. Capability absence alone falls back to legacy mem_search;
        # a declared compose surface that fails is a dependency fault and is
        # deliberately not hidden by a second legacy request.
        ctx_win = self._config.context_window_size or None
        search_kwargs: dict[str, Any] = {}
        if ctx_win:
            search_kwargs["context_window"] = ctx_win
        compose_failed = False
        compose_transport_failed = False
        compose_skip: SearchOutcome | None = None
        ltm_unready = False
        try:
            # Until the session negotiates, ``capabilities`` holds the schema-0
            # default, which reads as "core has no compose" and would send a
            # call made during LTM start-up to legacy search (#1257). Wait for
            # negotiation first, inside this call's surfacing timeout. A failed
            # wait is answered here as ``search`` would answer it: a failed
            # reconnect is not sticky, and ``search``'s own heal would retry
            # it within the same call.
            if getattr(self._mcp_adapter, "capabilities_ready", True) is False:
                ensure_ready = getattr(self._mcp_adapter, "ensure_ready", None)
                if callable(ensure_ready) and not await ensure_ready():
                    ltm_unready = True
            capabilities = getattr(self._mcp_adapter, "capabilities", None)
            compose = getattr(self._mcp_adapter, "context_compose", None)
            bundle = None
            if (
                not ltm_unready
                and isinstance(capabilities, LtmCapabilities)
                and capabilities.context_compose_schema >= 2
                and callable(compose)
            ):
                try:
                    compose_max_chars = self._config.effective_max_injection_chars()
                    if capabilities.context_compose_schema >= 3 and ctx_win:
                        # Schema 3 carries whole adjacent chunks on the wire.
                        # Give each requested before/after distance one base
                        # budget while the formatter still enforces the
                        # original injection cap. Core clamps windows at 10.
                        compose_max_chars *= 1 + 2 * min(ctx_win, 10)
                    bundle = await compose(
                        query,
                        max_chars=compose_max_chars,
                        top_k=max_results * 2,
                        namespace=namespace,
                        context_window=ctx_win,
                        trace_id=trace_id,
                    )
                except LtmOperationalSkip as skip:
                    # Starting or shedding load: the skip ``search`` would have
                    # reported, booked by the outcome branch below.
                    compose_skip = skip.outcome
                except LtmTransportError:
                    logger.debug("Core context composition transport failed", exc_info=True)
                    compose_transport_failed = True
                except (RuntimeError, ValueError) as exc:
                    # A declared compose surface is authoritative: classify
                    # its failure like a legacy upstream call failure, but do
                    # not hide it with a second search request.
                    logger.debug("Core context composition failed", exc_info=True)
                    if not self._warned_compose_failed:
                        logger.warning(
                            "Surfacing degraded: LTM declared context_compose "
                            "schema %s but the call failed (%s). Subsequent "
                            "failures counted as 'ltm_call_failed' in "
                            "stm_admin(action='surfacing_stats').",
                            capabilities.context_compose_schema,
                            exception_summary(exc),
                        )
                        self._warned_compose_failed = True
                    compose_failed = True
            if bundle is not None:
                results = [*bundle.pinned, *bundle.retrieved]
                hints = [*bundle.warnings]
                if bundle.omitted_block_ids:
                    hints.append(
                        "Pinned Context omitted by budget: "
                        + ", ".join(bundle.omitted_block_ids[:5])
                    )
                outcome: SearchOutcome = "ok" if results else "empty_results"
            elif compose_skip is not None:
                results, hints, outcome = [], [], compose_skip
            elif compose_transport_failed:
                results, hints, outcome = [], [], "transport_error"
            elif compose_failed:
                results, hints, outcome = [], [], "call_error"
            elif ltm_unready:
                results, hints, outcome = [], [], "no_session"
            else:
                results, hints, outcome = await self._mcp_adapter.search(
                    query=query,
                    top_k=max_results * 2,
                    namespace=namespace,
                    trace_id=trace_id,
                    **search_kwargs,
                )
        except asyncio.CancelledError:
            self._reset_score_scale_streak(server, tool)
            raise
        except Exception:
            self._reset_score_scale_streak(server, tool)
            raise

        # The LTM has answered — well or badly, but it answered. Everything
        # below is STM's own work, and the surfacing timer must stop being
        # able to call it an LTM timeout (#996). What remains is still bounded
        # by whatever backstop the caller brought.
        scope.past_ltm = True

        # #295: branch on the adapter outcome before doing any further work
        # so the operator-facing skip label distinguishes "LTM unavailable"
        # (``no_session``/``transport_error``) from "LTM call raised"
        # (``call_error``) from "core returned no text" (``empty_content``).
        # ``ok`` and ``empty_results`` both fall through to the existing
        # min_score / dedup / ``no_results_score`` path so that operators
        # tuning min_score keep seeing the same signal for the genuine
        # empty-namespace case.
        if outcome in ("daemon_starting", "daemon_busy"):
            self._reset_score_scale_streak(server, tool)
            self._skip(scope, tool, outcome)
            raise _OperationalSkip(outcome)
        if outcome in ("no_session", "transport_error"):
            self._reset_score_scale_streak(server, tool)
            if not self._warned_ltm_unavailable:
                if self._config.use_daemon:
                    ltm_transport = "shared daemon"
                    ltm_target = "mms daemon status"
                elif self._config.ltm_mcp_transport == "stdio":
                    ltm_transport = self._config.ltm_mcp_transport
                    ltm_target = self._config.ltm_mcp_command
                else:
                    ltm_transport = self._config.ltm_mcp_transport
                    # Display-only: a network URL may carry basic-auth
                    # credentials that must not reach the WARNING line.
                    ltm_target = diagnostic_url(self._config.ltm_mcp_url)
                logger.warning(
                    "Surfacing skipped: LTM MCP %s target %r is not reachable "
                    "(outcome=%s). Subsequent skips counted as 'ltm_unavailable' "
                    "in stm_admin(action='surfacing_stats'). Run `mms health` to diagnose or "
                    "set `surfacing.enabled=false` to silence.",
                    ltm_transport,
                    ltm_target,
                    outcome,
                )
                self._warned_ltm_unavailable = True
            self._skip(scope, tool, "ltm_unavailable")
            self._persist_fault(server, tool, "ltm_unavailable")
            raise _DependencyFault(outcome)
        if outcome in ("call_error", "upstream_error"):
            self._reset_score_scale_streak(server, tool)
            self._skip(scope, tool, "ltm_call_failed")
            self._persist_fault(server, tool, "ltm_call_failed")
            raise _DependencyFault(outcome)
        if outcome in ("empty_content", "parse_error"):
            self._reset_score_scale_streak(server, tool)
            self._skip(scope, tool, "ltm_parse_empty")
            self._persist_fault(server, tool, "ltm_parse_empty")
            raise _DependencyFault(outcome)

        # Past the last fault guard: a full LTM round trip completed, which is
        # the only evidence that closes the durable fault episodes (#869). An
        # "ok" outcome carrying zero results still counts — an empty search is
        # healthy, not degraded. Deliberately not on the ``surface`` success
        # path: that also fires for cache hits, which are served without
        # touching LTM and so prove nothing about its current health. The
        # timestamp is taken here, not at write time, so a fault recorded
        # after this instant stays active.
        self._circuit_breaker.record_success()
        self._persist_fault_recovery(server, tool, time.time())

        retrieved_results = [r for r in results if not getattr(r, "pinned", False)]
        score_scale, reranker_id = self._result_score_scale(retrieved_results)
        scope.opportunity.score_scale = score_scale
        # min_score precedence: tool_cfg override > scale gate > auto-tune >
        # global default — resolved AFTER retrieval so the gate can see the
        # batch's core-reported scale (nothing upstream consumes min_score).
        # maybe_adjust is skipped on a suspended batch so the RRF-scale
        # tuner doesn't move on evidence from a foreign scale; on a pinned
        # tool ``_active_min_score`` returns the pin before the tuner runs,
        # so the pre-existing "pinned tools don't learn" behavior holds. A
        # batch with nothing retrieved (empty, or pinned-only) is skipped too:
        # it carries no RRF reference, so the tuner would spend fresh feedback
        # under the configured ceiling, above the reference (#1346). The
        # feedback waits for the next non-empty batch that tunes.
        filter_suspended = self._scale_gate_suspends(tool, score_scale)
        batch_ceiling = self._batch_score_ceiling(retrieved_results)
        if retrieved_results and not filter_suspended:
            await self._maybe_auto_tune(tool, batch_ceiling)
        min_score = self._active_min_score(tool, batch_ceiling)
        self._observe_score_scale(
            server,
            tool,
            retrieved_results,
            min_score,
            score_scale,
            reranker_id,
            filter_suspended=filter_suspended,
        )
        if score_scale is not None:
            self._last_score_scale = score_scale
            self._last_reranker = reranker_id

        # Parent trust-UX hints (parent PR #231): log at INFO even when results
        # are empty or get filtered out below, since an operator may want to
        # see "3 results found before filtering" notices regardless of whether
        # SURFACE ultimately injects anything. Hints are NOT forwarded to the
        # downstream agent — that is a prepend-body policy change, out of
        # scope here. See B3 plan § "forward hints to downstream". Only their
        # number is logged or recorded: they are Core's own text (#1082).
        if hints:
            logger.info("LTM hints for %s/%s: %d hint(s)", server, tool, len(hints))
            if self._token_tracker is not None:
                try:
                    self._token_tracker.record_hints(hints)
                except Exception:
                    logger.debug("token_tracker.record_hints failed", exc_info=True)

        # Filter by score, then locally demote memories with repeated durable
        # negative feedback, then exclude already-surfaced memories in this
        # session. Demotion sits before cache write so a rejected memory does
        # not keep reappearing from a cached query after process restart;
        # ``_render_cached`` re-applies it on the hit path for entries whose
        # memories cross the threshold mid-TTL (e.g. via another process).
        pinned_results = [r for r in results if getattr(r, "pinned", False)]
        if filter_suspended:
            # Core-named non-RRF scale: the RRF-scale floor does not
            # apply. Keep the finite guard the ``>=`` comparison used to
            # provide — a NaN score must not be injected or persisted into
            # ``surfacing_events.scores``. Volume stays bounded by the
            # ``max_results`` cap below.
            scored = [r for r in retrieved_results if math.isfinite(float(r.score))]
            if not self._scale_gate_logged:
                self._scale_gate_logged = True
                logger.info(
                    "Surfacing min_score filter suspended for %s/%s: core "
                    "reports score_scale=%r and min_score=%.4f is drawn on "
                    "the RRF scale. Results stay bounded by max_results; "
                    "per-tool context_tools.<tool>.min_score pins still "
                    "apply; set surfacing.scale_gated_min_score=false to "
                    "restore unconditional filtering.",
                    server,
                    tool,
                    score_scale,
                    min_score,
                )
            else:
                logger.debug(
                    "Scale gate active for %s/%s (score_scale=%r): min_score not applied",
                    server,
                    tool,
                    score_scale,
                )
        else:
            scored = [r for r in retrieved_results if r.score >= min_score]
        if self._config.exclude_namespaces:
            # After the scale/auto-tune bookkeeping above, which should keep
            # seeing the batch the LTM returned; before anything is claimed,
            # cached or injected. Pinned results are not in ``scored``.
            scored = [r for r in scored if not self._namespace_excluded(r)]
            for r in scored:
                self._drop_excluded_neighbours(r)
        demoted_ids = self._feedback_demoted_ids([str(r.chunk.id) for r in scored])
        if demoted_ids:
            logger.debug(
                "Surfacing demotion filter: %s/%s skipped %d memory IDs",
                server,
                tool,
                len(demoted_ids),
            )
        # Do optional I/O BEFORE the final dedup check and reservations. A
        # cancellation here has delivered nothing and must reserve nothing;
        # concurrent calls may claim these IDs while scratch_list is pending.
        scratch_items: list[dict] | None = None
        has_candidates = bool(pinned_results) or any(
            str(r.chunk.id) not in demoted_ids and str(r.chunk.id) not in self._surfaced_ids
            for r in scored
        )
        if self._config.include_session_context and has_candidates:
            try:
                scratch_items = await asyncio.wait_for(
                    self._mcp_adapter.scratch_list(trace_id=trace_id),
                    timeout=max(0.05, min(0.5, self._config.timeout_seconds / 3)),
                )
            except Exception:
                logger.debug("Failed to fetch session scratch items", exc_info=True)

        # ``seen`` dedups WITHIN this single result set. ``_surfaced_ids`` only
        # excludes IDs claimed by *prior* surfacings — it is populated by
        # ``_claim_surfaced_ids`` AFTER this loop, so it cannot catch a duplicate
        # appearing twice in the same ``scored`` list. A result the core sent
        # no id for (every compact-format result) carries a digest of its
        # namespace, source and content (``RemoteSearchResult``), so two results
        # that agree on all three collide on one id and would otherwise render
        # as two bullets for the same text (they also share a ``memory_id``, so
        # feedback already treats them as one).
        relevant = list(pinned_results)
        # Treat core output as untrusted: a retrieved item reusing a pinned
        # block ID must not render the same memory twice.
        seen: set[str] = {str(r.chunk.id) for r in pinned_results}
        retrieved_count = 0
        for r in scored:
            mid = str(r.chunk.id)
            if mid in demoted_ids or mid in self._surfaced_ids or mid in seen:
                continue
            relevant.append(r)
            seen.add(mid)
            retrieved_count += 1
            if retrieved_count >= max_results:
                break

        # Cache result (even empty, to avoid repeated searches)
        self._cache.set(cache_key, relevant)

        if not relevant:
            # Distinguish "score filter killed everything" from "score filter
            # passed but session-dedup killed everything" so an operator can
            # tell whether to lower min_score (former) or whether the dedup
            # is over-aggressive on long sessions (latter).
            if demoted_ids and all(str(r.chunk.id) in demoted_ids for r in scored):
                self._skip(scope, tool, "no_results_demoted")
            elif scored:
                self._skip(scope, tool, "no_results_dedup")
            else:
                self._skip(scope, tool, "no_results_score")
            if filter_suspended:
                logger.debug(
                    "Surfacing: no results after dedup/demotion for %s/%s "
                    "(min_score suspended, score_scale=%r)",
                    server,
                    tool,
                    score_scale,
                )
            else:
                logger.debug(
                    "Surfacing: no results above min_score=%.2f for %s/%s",
                    min_score,
                    server,
                    tool,
                )
            return response_text

        # No await between the final dedup check and this claim: a concurrent
        # query must see the reservation before it can deliver the same ID.
        new_ids = [str(r.chunk.id) for r in relevant if not getattr(r, "pinned", False)]
        claimed = self._claim_surfaced_ids(new_ids)

        logger.info("Surfacing %d memories for %s/%s", len(relevant), server, tool)
        logger.debug(
            "Surfacing %d memories for %s/%s (query=%s)", len(relevant), server, tool, query[:50]
        )

        # Mint an event ID whenever a tracker is attached: the
        # ``surfacing_events`` row is telemetry (stm_surfacing_stats /
        # mms stats / mms doctor), written like ``seen_memories`` and the fault
        # counters regardless of the feedback loop. ``record_feedback_events``
        # gates only whether the ID is ADVERTISED as a
        # ``stm_surfacing_feedback(...)`` rating prompt — the hook daemon path
        # has no in-band channel to resolve one, so it records the row (query
        # already digest-substituted via ``persist_query_text=False``) but
        # renders no prompt. Only the no-tracker ``mms hook`` /
        # feedback-disabled server paths skip the row entirely.
        surfacing_id: str | None = None
        if self._feedback_tracker is not None:
            surfacing_id = uuid.uuid4().hex[:16]
        advertised_id = surfacing_id if self._record_feedback_events else None

        # Inject memories into response
        manifest = self._formatter.render(
            response_text,
            relevant,
            query,
            surfacing_id=advertised_id,
            scratch_items=scratch_items,
            score_floor=min_score,
            home_namespaces=project_scope.namespaces,
        )
        delivered_ids = list(manifest.delivered_ids)
        delivered_set = set(delivered_ids)
        # Reservations close the concurrent window, but only rendered IDs are
        # committed to session/cross-session dedup.
        for mid in new_ids:
            if mid not in delivered_set:
                self._surfaced_ids.pop(mid, None)
        # Gate on rendered bullets, not delivered IDs: a bullet whose ID fails
        # the formatter's display gate is still delivered content and must not
        # drop the whole injection (the id-less degradation contract).
        if manifest.rendered_bullets == 0:
            self._skip(scope, tool, "empty_render")
            return response_text

        self._gate.record_surfacing(query)
        arm: str | None = None
        if surfacing_id is not None:
            assert self._feedback_tracker is not None
            # See the cache-hit path: the attempted event, landed or not.
            scope.opportunity.surfacing_id = surfacing_id
            memory_paths = _memory_path_inputs(manifest, relevant)
            # The holdout draw: everything above and the durable write below
            # are identical in both arms (claim, cooldown, event row, dedup
            # rows, memory paths); only what reaches the agent differs.
            arm, holdout_rate = self._draw_arm(host, memory_paths)
            scope.opportunity.arm = arm
            scope.opportunity.holdout_rate = holdout_rate
            delivered_results = [
                r
                for r in relevant
                if not getattr(r, "pinned", False) and str(r.chunk.id) in delivered_set
            ]
            record_event = functools.partial(
                self._feedback_tracker.record_surfacing,
                surfacing_id=surfacing_id,
                server=server,
                tool=tool,
                query=self._persistable_query(query),
                memory_ids=delivered_ids,
                scores=[r.score for r in delivered_results],
                score_scale=score_scale,
                provenance=_event_provenance(manifest, advertised_id, host, arm, holdout_rate),
                memory_paths=memory_paths,
            )
            try:
                await self._await_store_write(
                    _persist_surfacing,
                    self._feedback_tracker,
                    record_event,
                    delivered_ids,
                    on_abandoned_failure=self._holdout_write_lost(arm),
                )
            except asyncio.CancelledError:
                # Nothing about this call reaches the client — not the
                # manifest, not the feedback ID — so the IDs it reserved must
                # go back, or this session suppresses memories nobody saw.
                # The durable rows still land (the write is shielded), which
                # keeps the event row and its dedup rows consistent with each
                # other; a later session may therefore skip these once inside
                # ``dedup_ttl_seconds``, the same window a client that hangs
                # up mid-write already costs.
                self._release_surfaced_ids([mid for mid in claimed if mid in delivered_set])
                raise
            except Exception as exc:
                logger.warning("Failed to record surfacing event", exc_info=True)
                if arm is not None and not isinstance(exc, TimeoutError):
                    # Failed outright (queue full, store error or closed). A
                    # timed-out write can still land, so it is counted only if
                    # it then fails, by the callback passed above.
                    self._observability.record_holdout_unrecorded(arm)
                # This call cannot resolve the ID it advertised — the write
                # failed outright, or outran its ceiling and is still queued —
                # so the webhook payload carries None and the prompt is
                # withdrawn. A write that lands later leaves a row nobody was
                # told about, which is the same orphan a cancelled call makes.
                surfacing_id = None
                if advertised_id is not None and arm != _WITHHELD:
                    # The rendered prompt references an unresolvable event ID.
                    # Re-render without it instead of handing the agent a dead
                    # feedback handle. When nothing was advertised (feedback
                    # loop off) the rendered text carries no ID, so the output
                    # stands as-is.
                    # This render keeps no more bullets than the first one
                    # delivered. Under a tight ``max_injection_chars`` the
                    # lines it leaves out make room for bullets that render
                    # dropped, while the session claims, the cross-session
                    # rows and the webhook payload below all describe the
                    # first render. The bound counts bullets, pinned ones
                    # included, not the ids delivered. Where it cuts a bullet
                    # no ``scratch_items`` line is kept either, as in the
                    # first render. Where every bullet was delivered, more of
                    # those lines can fit than fitted before: no claim or row
                    # describes them.
                    advertised_id = None
                    manifest = self._formatter.render(
                        response_text,
                        relevant,
                        query,
                        scratch_items=scratch_items,
                        score_floor=min_score,
                        home_namespaces=project_scope.namespaces,
                        max_bullets=manifest.rendered_bullets,
                    )

        if arm == _WITHHELD:
            # Nothing reaches the agent, so no webhook either: a subscriber
            # would count a surfacing that never happened.
            self._outcome(scope, tool, "held_out")
            return response_text

        self._outcome(scope, tool, "surfaced_cache_miss")

        # Fire webhook (fire-and-forget)
        if self._webhook_manager and self._config.fire_webhook:
            task = asyncio.create_task(
                self._webhook_manager.fire(
                    "surface",
                    {
                        "server": server,
                        "tool": tool,
                        "query": self._persistable_query(query),
                        "memory_ids": delivered_ids,
                        "scores": [r.score for r in relevant if str(r.chunk.id) in delivered_set],
                        "score_scale": render_score_scale(score_scale),
                        "surfacing_id": surfacing_id,
                    },
                )
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._on_webhook_done)

        return manifest.text

    def _on_webhook_done(self, task: asyncio.Task) -> None:
        """Log exceptions from fire-and-forget webhook tasks."""
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("Webhook fire-and-forget task failed: %s", exception_summary(exc))

    async def stop(self) -> None:
        """Cancel and drain pending background tasks (webhooks), then give
        abandoned LTM operations a bounded chance to finish unwinding.

        The two are drained differently on purpose. A webhook POST is bounded
        by its own client timeout, so waiting for it is safe. An abandoned LTM
        operation is not — ``_run_within`` stopped waiting on it precisely
        because a stdio child can be slow, or refuse, to give up — so waiting
        without a bound would let one such unwind hold the daemon's shutdown
        open, and this runs before the adapter's own bounded stop. They only
        get ``_ABANDONED_DRAIN_SECONDS``; anything still in flight is left to
        the loop's teardown rather than blocking it.

        They are also *not* re-cancelled here. ``_abandon`` already cancelled
        each one, and what they are doing now is the cleanup that cancellation
        asked for — the adapter marking its session for lazy reconnect, locks
        unwinding. A second cancellation lands inside that cleanup and aborts
        it, which is the opposite of draining.
        """
        for task in self._background_tasks:
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()

        try:
            # Bounded, and bounded by the same budget as the abandoned ops: the
            # queued rows should land before the tracker closes the store, but
            # a peer process holding the DB must not hold shutdown open. What
            # is still queued after this runs against a closing store and
            # degrades to the store's documented no-op.
            await asyncio.wait_for(self.drain_store_writes(), timeout=_ABANDONED_DRAIN_SECONDS)
        except (asyncio.TimeoutError, RuntimeError):
            logger.debug("Feedback-store writes still draining at stop", exc_info=True)

        stragglers = {task for task in self._abandoned_ops if not task.done()}
        if stragglers:
            _, pending = await asyncio.wait(stragglers, timeout=_ABANDONED_DRAIN_SECONDS)
            if pending:
                # Deliberately still referenced: the set exists to keep an
                # unwinding op from being collected mid-flight, and giving up
                # waiting is not the same as it having finished. Each one
                # retires itself through ``_on_abandoned_op_done``.
                logger.debug(
                    "%d abandoned surfacing operation(s) still unwinding at stop", len(pending)
                )

    def _run_stats_retention(self, store: Any) -> None:
        """Delete ``surfacing_events`` rows past the stats-retention window so
        ``get_stats`` cannot full-scan an unbounded history (#584).

        Called both opportunistically from ``surface()`` (via
        ``_maybe_cleanup_expired``) and once at startup: ``stm_surfacing_stats``
        reads ``get_stats`` directly and an operator can call it before the
        first ``surface()`` fires after a restart, so relying on the surface()
        path alone would leave that first stats read scanning the whole table.
        ``stats_retention_days <= 0`` disables it.
        """
        stats_retention_days = self._config.stats_retention_days
        if stats_retention_days <= 0:
            return
        try:
            deleted = store.delete_events_older_than(stats_retention_days * 86400.0)
            if deleted:
                logger.info(
                    "Deleted %d surfacing_events rows older than %d days (#584)",
                    deleted,
                    stats_retention_days,
                )
        except Exception:
            logger.warning("Failed to delete expired surfacing_events", exc_info=True)
        # Fault counters share the stats-retention knob: they are read by the
        # same stats surfaces and one day-aggregated row per (day, server,
        # tool, kind) never grows fast enough to deserve its own setting.
        try:
            deleted = store.delete_faults_older_than(stats_retention_days * 86400.0)
            if deleted:
                logger.info(
                    "Deleted %d surfacing_faults rows older than %d days",
                    deleted,
                    stats_retention_days,
                )
        except Exception:
            logger.warning("Failed to delete expired surfacing_faults", exc_info=True)

    def _maybe_cleanup_expired(self) -> None:
        """Run periodic store maintenance at most once per cleanup interval.

        Called opportunistically from surface() — no separate timer thread
        needed. The sweeps themselves are queued on the feedback-I/O worker
        (see :meth:`_run_store_maintenance`); what stays here is the interval
        bookkeeping. Sub-tasks are independent: an operator
        can disable cross-session dedup (``dedup_ttl_seconds=0``) while
        keeping query retention on, and vice versa. The interval check
        is shared so the loop fires once and visits both.
        """
        if self._feedback_tracker is None:
            return
        dedup_ttl = self._config.dedup_ttl_seconds
        retention_days = self._config.query_retention_days
        stats_retention_days = self._config.stats_retention_days
        if dedup_ttl <= 0 and retention_days <= 0 and stats_retention_days <= 0:
            return
        now = time.monotonic()
        if now - self._last_cleanup < self._cleanup_interval:
            return
        self._last_cleanup = now
        self._submit_store_write(
            functools.partial(
                self._run_store_maintenance,
                self._feedback_tracker.store,
                dedup_ttl,
                retention_days,
            ),
            what="surfacing store maintenance",
        )

    def _run_store_maintenance(self, store: Any, dedup_ttl: float, retention_days: float) -> None:
        """The periodic sweeps themselves, run on the feedback-I/O worker.

        Queued rather than run inline: these are the store's widest writes
        (two DELETEs and an UPDATE over aged rows), they fire from
        :meth:`surface` before the call's own budget is even computed, and
        nothing in the response depends on them.
        """
        if dedup_ttl > 0:
            try:
                deleted = store.cleanup_expired(dedup_ttl)
                if deleted:
                    logger.info("Cleaned up %d expired seen_memories entries", deleted)
            except Exception:
                logger.warning("Failed to clean up expired seen_memories", exc_info=True)
        # Delete aged-out event rows BEFORE nulling queries: a row past the
        # stats window is gone entirely, so nulling its query first would be
        # wasted work. Bounds the table get_stats scans (#584).
        self._run_stats_retention(store)
        if retention_days > 0:
            try:
                nulled = store.cleanup_expired_queries(retention_days * 86400.0)
                if nulled:
                    logger.info(
                        "Nulled query column on %d surfacing_events rows older than %d days (#352)",
                        nulled,
                        retention_days,
                    )
            except Exception:
                logger.warning("Failed to clean up expired surfacing queries", exc_info=True)

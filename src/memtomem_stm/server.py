"""STM MCP server — proxy gateway with proactive memory surfacing."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, cast

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata, func_metadata

# Module-level on purpose: the proxy handler's ``-> CallToolResult`` return
# annotation is a STRING under ``from __future__ import annotations``, and
# the SDK's ``func_metadata`` resolves it against this module's globals at
# ``add_tool`` time — a function-local import would NameError there and send
# every proxied tool down the registration degradation path.
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr, ValidationError

from memtomem_stm import __version__ as _stm_version
from memtomem_stm.cli.host_runtime import (
    SERVER_FLAGS_CHANNEL_ENV,
    HookFlagsChannelError,
    decode_server_flags_channel,
    hook_flags_scope,
)
from memtomem_stm.config import STMConfig, server_flags_hint
from memtomem_stm.logging_setup import configure_server_logging, configure_stderr_logging
from memtomem_stm.observability.tracing import traced
from memtomem_stm.proxy._fastmcp_compat import install_delivery_wire_context
from memtomem_stm.proxy.compression_feedback import CompressionFeedbackTracker
from memtomem_stm.proxy.config import (
    ConfigFileStamp,
    ConfigLoadResult,
    EnvOverlayResult,
    ProxyConfig,
    ProxyConfigLoader,
    collect_proxy_env_overrides,
    env_var_hint_for_validation_error,
    model_upstream_inert_state,
    validation_error_summary,
    warn_if_upstreams_inert,
)
from memtomem_stm.proxy.delivery import (
    DeliveryError,
    DeliveryFormat,
    DeliveryText,
    apply_text_block,
    delivery_result,
    error_result,
)
from memtomem_stm.proxy.manager import ProxyManager, ProxyToolInfo
from memtomem_stm.proxy.metadata_recovery import (
    DEFAULT_RECOVERY_PAGE_CHARS,
    RecoveryPart,
    recovery_result,
)
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.proxy.progressive_reads import ProgressiveReadsTracker
from memtomem_stm.proxy.selection_log import aggregate_selection_log, rotation_lock
from memtomem_stm.proxy.tool_name_budget import is_conforming_tool_name
from memtomem_stm.surfacing.config import holdout_startup_warnings
from memtomem_stm.surfacing.engine import SurfacingEngine
from memtomem_stm.surfacing.feedback import (
    FEEDBACK_STORE_BUSY,
    FEEDBACK_STORE_UNAVAILABLE,
    FeedbackTracker,
    record_feedback_batch,
)
from memtomem_stm.surfacing.mcp_client import render_score_scale
from memtomem_stm.surfacing.observability import (
    COMPLETED_OUTCOMES,
    FAULT_OUTCOMES,
    FAULT_SKIP_REASONS,
    HEALTHY_SKIP_REASONS,
    SEARCH_COMPLETED_SKIP_REASONS,
    SurfacingObservability,
)
from memtomem_stm.surfacing.store_io import (
    StoreWriteQueueFull,
    await_store_write,
    close_store_on_worker,
    log_close_failure,
)
from memtomem_stm.utils import child_reaper
from memtomem_stm.utils.anyio_shutdown import await_or_warn, is_clean_cancel_scope_shutdown
from memtomem_stm.utils.display import _disp
from memtomem_stm.utils.json_out import escape_lone_surrogates, require_utf8_identifier
from memtomem_stm.utils.locking import NotARegularFileError
from memtomem_stm.utils.loop_exceptions import new_redacting_loop
from memtomem_stm.utils.parent_liveness import ParentLivenessWatcher
from memtomem_stm.utils.redact import exception_summary
from memtomem_stm.utils.signal_shutdown import (
    ShutdownSignals,
    exit_after_signal_shutdown,
    shutdown_was_signalled,
    teardown_completed,
    was_signal_shutdown,
)
from memtomem_stm.utils.teardown_watchdog import TeardownWatchdog


class ContinuationOutput(BaseModel):
    result: StrictStr
    stm: dict[str, Any] | None = None


# Named, not ``__name__``: under ``python -m memtomem_stm.server`` that is
# ``__main__``, and the handlers pass records below WARNING only from the
# ``memtomem_stm`` tree (#1086).
logger = logging.getLogger("memtomem_stm.server")

# Per-step ceilings on the teardown. Each is far above a healthy stop() and far
# below ``teardown_watchdog_seconds``, so the watchdog stays what it is meant to
# be — the backstop for a wedge these did not recover, not the first thing to
# fire. Bounding the wait does not stop the work, and for a stop() that swallows
# cancellation it does not even bound the wait, so what these buy is a shutdown
# that continues and a named line saying which stop() to look at; the
# leaked-child sweep collects whatever the abandoned step left behind.
_PROXY_STOP_BUDGET_SECONDS = 10.0
_ENGINE_STOP_BUDGET_SECONDS = 5.0
_WARMUP_JOIN_BUDGET_SECONDS = 5.0
# The parent-liveness watcher is a poll loop with nothing to flush, so its join
# only has to outlast one wake-up.
_PARENT_LIVENESS_JOIN_BUDGET_SECONDS = 2.0

_HASHED_QUERY_PREVIEW_RE = re.compile(r"(?:hmac-)?sha256:[0-9a-f]{16}")
"""Exact shape of the opaque ID `FeedbackStore.get_stats` passes through
verbatim for rows persisted under ``persist_query_text=False`` (#352
part 3): ``hmac-sha256:`` + 16 hex, or ``sha256:`` + 16 hex on a row written
before the digest was keyed (#1381). Used by ``stm_surfacing_stats`` to
decide whether to emit the hash-legend line. A raw query starting with
either prefix (e.g. a user-typed checksum search) would be 80-char-clipped
by the store but still carry the literal prefix; matching the full digest
shape keeps the legend from misfiring on those rows."""

_FLAT_SCORE_WARNING_MIN_SAMPLES = 10
"""Minimum recorded scores before ``stm_surfacing_stats`` warns about a
zero-variance score distribution (#560 step 3). A handful of identical
scores is expected noise (a single query surfaced twice, a tiny window);
ten identical values with zero spread is not — the compact-format
rounding artifact this tripwire exists to catch produced *months* of a
single constant. Deliberately a constant, not config: the warning is
advisory text, and a knob would imply operators should tune it."""

_VERDICT_MIN_ATTEMPTS = 10
"""Minimum LTM attempts before ``stm_surfacing_stats`` renders a verdict word
(#363). Below this the ratio is dominated by a single fault — one timeout in
three attempts is 33%, which would read as ``DEGRADED`` on no evidence. An
advisory that misfires is worse than no advisory, so a thin sample renders
``insufficient data`` with the count instead of a verdict."""

_VERDICT_DEGRADED_RATIO = 0.25
_VERDICT_FAULTY_RATIO = 0.75
"""Fault-ratio bands for the verdict word (#363, #351 part 1).

Anchored on the dogfood ``surfacing_faults`` distribution (2026-08-22, 44 days,
2061 faults over 844 events): daily ``faults / (faults + events)`` is bimodal —
every LTM-outage day sits at 75.9-100%, every ordinary day at or below 62.8%
with most under 15%, and the 30-63% middle is breaker flapping. ``0.75`` is
therefore the floor of the observed outage cluster and ``0.25`` sits in the gap
above ordinary-day noise. Constants rather than config: the bands are the
meaning of the words, and a knob would let a deployment redefine ``HEALTHY``
into a false all-clear. Revisit with a wider deployment sample, not by tuning."""


@dataclass
class STMContext:
    """Dependency container for STM services."""

    config: STMConfig
    proxy_manager: ProxyManager
    tracker: TokenTracker
    surfacing_engine: SurfacingEngine | None
    feedback_tracker: FeedbackTracker | None
    compression_feedback_tracker: CompressionFeedbackTracker | None
    progressive_reads_tracker: ProgressiveReadsTracker | None
    proxy_config_error: str | None = None
    """Set when the proxy config path could not be examined, or the file could
    not be read, parsed or validated, by the full load at startup (#611,
    #1638) — typically leaving the proxy off. The error is kept for the life
    of the process so ``stm_proxy_health`` can show it from inside the
    client, next to whether a valid file has been loaded since (#1691);
    otherwise only a stderr warning would say why."""
    registered_proxy_tools: Mapping[str, ProxyToolInfo] = field(default_factory=dict)
    """The lifespan's own registry of proxied tools it registered, keyed by
    advertised name (a live view, not a copy). It is the set a client can call:
    re-advertisement removes an entry only once the tool is gone. Compression
    feedback is accepted only for a tool listed here (#1192)."""


# mcp 2.0 reordered the parameters: 1.x was ``Context[ServerSessionT,
# LifespanContextT]``, 2.0 is ``Context[LifespanContextT, RequestT]`` —
# ``RequestT`` being the transport request object, which no handler here
# touches.
CtxType = Context[STMContext, Any]


def _apply_proxy_file_config(
    config: STMConfig, proxy_env_overrides: EnvOverlayResult
) -> ConfigLoadResult:
    """Load the JSON config file and overlay env vars on top of it, in place.

    Returns the load's result. Its ``error`` is set when the path could not be
    examined or the file could not be read, parsed or validated (``None``
    otherwise — including the deliberate missing-file no-swap), so the lifespan
    can pin it on ``STMContext.proxy_config_error`` instead of the failure
    living only in a stderr warning (#611); its ``file_state`` is what the
    lifespan compares with its path stamps to decide whether the hot-reload
    loader is seeded as loaded (#1692).

    The documented precedence (env > file > defaults) is enforced by
    ``load_from_file``'s deep-merge: every ``MEMTOMEM_STM_PROXY__*`` var —
    including ``ENABLED`` — wins over its file counterpart, while file-only
    fields (notably ``upstream_servers``) survive. The load used to be
    skipped entirely whenever ``MEMTOMEM_STM_PROXY__ENABLED`` was set, which
    started the proxy enabled but with zero upstreams — proxying nothing.

    This is not the only place the file and the environment meet: a per-field
    override of a file-declared upstream server is completed from the file
    during ``STMConfig()`` itself, by ``UpstreamServerCompletionSource``, or
    validation would reject the env fragment before reaching here (#835). That
    source supplies only the server names the environment mentions, so the
    file's own upstreams still arrive through this load — with the warnings a
    settings source has no way to emit.

    When the file is MISSING, ``config.proxy`` is deliberately left as
    constructed: ``STMConfig()``'s pydantic-settings parse already applied
    every env var, so rebuilding from the overlay can only add failure modes
    — a validation failure in that rebuild would silently collapse a working
    env-only setup to defaults. (The overlay now decodes JSON-encoded complex
    values the same way settings does (#834), so the two agree on content;
    this stays the authoritative parse regardless.) ``missing_ok=False``
    makes that decision inside the single ``load_from_file`` call (missing →
    ``None`` → no swap), so there is no separate existence pre-check to race
    with file deletion.

    Replacing ``config.proxy`` happens after ``STMConfig.model_post_init``
    already ran, so its ``consumer_model`` propagation is re-applied here —
    otherwise a consumer_model set only in the file reaches ``config.proxy``
    but never surfacing's model-aware budgets
    (``effective_max_injection_chars`` / ``effective_max_results``).
    """
    result = ProxyConfig.load_from_file_with_status(
        config.proxy.config_path, env_overrides=proxy_env_overrides, missing_ok=False
    )
    if result.config is not None:
        config.proxy = result.config
    else:
        # No swap: either the file is missing (the env-only startup described
        # above) or it failed to load. `load_from_file` warned in every case it
        # inspected a file, but the no-swap path leaves `config.proxy` as
        # pydantic-settings built it — so the inert-upstream advisory (#831)
        # has to be raised here, against the config that will actually run.
        warn_if_upstreams_inert(
            model_upstream_inert_state(config.proxy),
            len(config.proxy.upstream_servers),
            config.proxy.config_path,
            logger_=logger,
        )
    if config.proxy.consumer_model and not config.surfacing.consumer_model:
        config.surfacing.consumer_model = config.proxy.consumer_model
    return result


def _daemon_basis_config(config: STMConfig) -> STMConfig:
    """Snapshot of *config* for daemon discovery, taken before the file load.

    Everything is deep-copied except ``proxy``, which the copy shares (the memo
    maps it to itself). The daemon side — ``DaemonLtmAdapter``,
    ``config_fingerprint``, ``request_spawn`` — reads ``surfacing``, ``hook``,
    ``daemon`` and ``data_dir``, never ``proxy``; and the file load replaces
    ``config.proxy`` rather than changing it in place. Copying ``proxy`` is
    what failed: an upstream's ``origin.original`` is free-form, any depth
    validates, and ``copy.deepcopy`` raised ``RecursionError`` on a deep one
    that reached ``STMConfig()`` — set in the environment, or in the file when
    the environment overrides another field of that server (#1621).
    ``copy.deepcopy`` rather than ``model_copy(update=…)``
    so the snapshot keeps ``model_fields_set`` as the full copy did.
    """
    return copy.deepcopy(config, {id(config.proxy): config.proxy})


def _build_ltm_adapter(config: STMConfig, daemon_config: STMConfig) -> Any:
    """Select the standalone surfacing route before lifespan warm-up."""
    if config.surfacing.use_daemon is True:
        from memtomem_stm.surfacing.daemon_adapter import DaemonLtmAdapter

        return DaemonLtmAdapter(daemon_config)
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

    return McpClientSearchAdapter(config.surfacing)


def _make_proxy_handler(pm: ProxyManager, server_name: str, tool_name: str):  # noqa: ANN202
    from memtomem_stm.proxy._fastmcp_compat import to_call_tool_result

    # The bare ``-> CallToolResult`` annotation matters: the SDK's
    # ``func_metadata`` special-cases it (return without output
    # validation) but REJECTS a Union containing it, and the
    # returned envelope passes through ``convert_result`` and the
    # lowlevel handler verbatim — preserving structuredContent,
    # result-level _meta, isError, and content order end to end.
    async def proxy_tool(proxied_arguments: dict[str, object]) -> CallToolResult:
        try:
            result = await pm.call_tool(server_name, tool_name, proxied_arguments)
        except Exception as exc:
            raise ToolError(pm.safe_upstream_error(server_name, exc)) from None
        return to_call_tool_result(result)

    return proxy_tool


@asynccontextmanager
async def app_lifespan(server: MCPServer) -> AsyncIterator[STMContext]:
    # Children that predate us are somebody else's — this lifespan does not
    # always own the process it runs in. The teardown sweep (#906) subtracts
    # them, and ``None`` (the probe failed) makes it sweep nothing rather than
    # treat every pre-existing child as a leak. A host that spawns its own
    # subprocesses *after* mounting us cannot be told apart from a leak by this
    # probe, and should claim them with ``child_reaper.spawn_claimed``.
    children_at_startup = child_reaper.probe_child_pids()
    config = STMConfig()

    def sweep() -> None:
        child_reaper.sweep_leaked_children(baseline=children_at_startup)

    watchdog = TeardownWatchdog(config.teardown_watchdog_seconds, before_exit=sweep)
    # Without these, SIGTERM kills the process where it stands: the teardown
    # below never runs and every stdio child is reparented — #906's end state,
    # reached by the first command an operator reaches for. They route the
    # signal into the same EOF shutdown a departing client produces, with the
    # watchdog as the guarantee when closing stdin does not wake the read
    # (#906). Installed after the config so the watchdog they arm is the
    # configured one.
    shutdown_signals = ShutdownSignals(arm_watchdog=watchdog.arm, hard_exit_cleanup=sweep)
    shutdown_signals.install()
    # The one shape none of the above reaches: a client that exits having leaked
    # the stdin pipe's write end into a surviving descendant sends no EOF and no
    # signal, so nothing here is ever entered (#906 branch (b), #914). Off unless
    # configured, because unlike the others this infers rather than observes.
    # Created after ``install()`` on purpose — the snapshot it takes there is
    # what the shutdown spares, and this task must be cancellable by the very
    # shutdown it asks for.
    parent_watcher: ParentLivenessWatcher | None = None
    parent_watcher_task: asyncio.Task[None] | None = None
    if config.parent_liveness_poll_seconds > 0:
        parent_watcher = ParentLivenessWatcher(
            poll_seconds=config.parent_liveness_poll_seconds,
            grace_seconds=config.parent_liveness_grace_seconds,
            on_parent_gone=shutdown_signals.trigger,
        )
        observed = _instrument_client_activity(server, parent_watcher)
        if observed or config.parent_liveness_grace_seconds <= 0:
            parent_watcher_task = asyncio.create_task(parent_watcher.run(), name="parent-liveness")
        else:
            # Without the activity feed the veto has nothing to weigh, so the
            # watcher would end a live session a grace period after startup on
            # any reparent. A missed leak costs what it cost before this feature
            # existed; a wrong shutdown costs a working session. So it does not
            # start — except under a zero grace, which asks for the reparent
            # alone and never consults activity.
            parent_watcher = None
    # Daemon discovery/spawn must use the same env/default-only basis the
    # detached daemon loads. The proxy file may later propagate a file-only
    # consumer_model into surfacing; using that mutated config for discovery
    # would create a fingerprint the detached process can never publish.
    daemon_config = _daemon_basis_config(config)
    proxy_env_overrides = collect_proxy_env_overrides()
    # The file's state around the load, for the hot-reload loader seeded far
    # below: it must see an edit made after this read, not record it as loaded
    # (#1652), nor a file switched in for the read and back before the second
    # stamp (#1692) — which only the read's own descriptor state shows. The
    # path is the one the load reads, taken before it can be swapped.
    loaded_path = config.proxy.config_path
    stamp_before_load = ProxyConfigLoader.stamp(loaded_path)
    proxy_file_load = _apply_proxy_file_config(config, proxy_env_overrides)
    proxy_config_error = proxy_file_load.error
    config_file_stamp = ConfigFileStamp.bracket(
        stamp_before_load, ProxyConfigLoader.stamp(loaded_path), proxy_file_load.file_state
    )

    # Shared state — populated only when proxy is enabled
    from memtomem_stm.proxy.cache import ProxyCache
    from memtomem_stm.utils.local_key import LocalKeyError
    from memtomem_stm.proxy.metrics_store import MetricsStore
    from memtomem_stm.proxy.selection_log import SelectionTelemetryLog

    metrics_store: MetricsStore | None = None
    selection_log: SelectionTelemetryLog | None = None
    proxy_cache: ProxyCache | None = None
    surfacing_engine: SurfacingEngine | None = None
    mcp_adapter: Any = None
    feedback_tracker: FeedbackTracker | None = None
    compression_feedback_tracker: CompressionFeedbackTracker | None = None
    progressive_reads_tracker: ProgressiveReadsTracker | None = None
    langfuse_client = None
    otlp_emitter: Any = None
    tracker = TokenTracker()
    proxy_manager: ProxyManager | None = None
    warmup_task: asyncio.Task[None] | None = None
    # Prefixed names this lifespan actually registered, mapped to the info each
    # was registered from. Teardown removes exactly these keys rather than a
    # fresh derivation (#891); the values let re-advertisement tell a tool whose
    # advertised metadata moved from one that did not (#917).
    registered_proxy_tools: dict[str, ProxyToolInfo] = {}

    # Wrap init + yield in a single try/finally so a failure between
    # resource acquisition and yield (e.g. proxy_cache.initialize() or
    # proxy_manager.start() raising after mcp_adapter.start() succeeded)
    # still runs the cleanup block. Without this, partial init leaks the
    # mcp_adapter stdio subprocess, open sqlite handles, etc.
    try:
        if config.proxy.enabled:
            # Metrics store
            if config.proxy.metrics.enabled:
                try:
                    metrics_store = MetricsStore(
                        config.proxy.metrics.db_path.expanduser().resolve(),
                        max_history=config.proxy.metrics.max_history,
                    )
                    metrics_store.initialize()
                except Exception:
                    # A corrupt/locked metrics DB (or a lost migration race)
                    # must not take down every proxied tool — telemetry is
                    # optional. Degrade to no metrics, like the sibling
                    # trackers below. ``initialize`` closes its own handle on
                    # failure, so dropping the object leaks nothing.
                    logger.warning(
                        "Metrics store init failed — proxy metrics disabled",
                        exc_info=True,
                    )
                    metrics_store = None
            tracker = TokenTracker(metrics_store=metrics_store)

            # Compression feedback tracker — learning loop for agent-reported
            # information loss. Reads ``metrics_store`` read-only for
            # best-effort trace_id correlation when the caller omits it.
            if config.proxy.compression_feedback.enabled:
                try:
                    compression_feedback_tracker = CompressionFeedbackTracker(
                        config.proxy.compression_feedback.db_path,
                        metrics_store=metrics_store,
                        retention_days=config.proxy.compression_feedback.retention_days,
                    )
                except Exception:
                    logger.warning(
                        "Compression feedback tracker init failed — tool will be disabled",
                        exc_info=True,
                    )
                    compression_feedback_tracker = None

            # Progressive reads telemetry — records one row per
            # ``_apply_progressive`` initial chunk plus one per
            # ``stm_proxy_read_more`` follow-up into ``progressive_reads``.
            # Surfaces via ``stm_progressive_stats``.
            if config.proxy.progressive_reads.enabled:
                try:
                    progressive_reads_tracker = ProgressiveReadsTracker(
                        config.proxy.progressive_reads.db_path,
                        retention_days=config.proxy.progressive_reads.retention_days,
                    )
                except Exception:
                    logger.warning(
                        "Progressive reads tracker init failed — tool will be disabled",
                        exc_info=True,
                    )
                    progressive_reads_tracker = None

            # Selection/execution telemetry (#467) — append-only JSONL log
            # of which tool the client picked from the advertised set and
            # how the call went. Opt-in; read at startup like
            # ``metrics.enabled`` (no hot-reload).
            if config.proxy.selection_telemetry.enabled:
                try:
                    st_cfg = config.proxy.selection_telemetry
                    selection_log = SelectionTelemetryLog(
                        st_cfg.path,
                        max_bytes=st_cfg.max_bytes,
                        max_backups=st_cfg.max_backups,
                        sample_rate=st_cfg.sample_rate,
                    )
                    selection_log.initialize()
                except Exception:
                    logger.warning(
                        "Selection telemetry init failed — telemetry disabled",
                        exc_info=True,
                    )
                    selection_log = None

            # Surfacing engine — LTM access is always remote-only via the
            # MCP client adapter. The adapter spawns (or connects to) a
            # memtomem MCP server using
            # config.surfacing.ltm_mcp_command / ltm_mcp_args.
            # The adapter's MCP connection is deferred to the first
            # surfacing RPC (see ``McpClientSearchAdapter._heal_if_needed``);
            # eagerly awaiting ``start()`` here used to block the proxy's
            # own MCP initialize handshake long enough for hosts (e.g.
            # codex with a 60s startup_timeout) to time out and respawn
            # the proxy, leaving two parallel LTM children. The adapter
            # runs its lifecycle ops in an internal owner task (#663), so
            # the deferred start no longer ties anyio cancel scopes to the
            # request-handler task that happens to trigger it, and the
            # lifespan ``stop()`` below is task-safe. The warm-up spawned
            # below (#664) pre-pays the ~9s LTM cold start in a background
            # task — initialize is still never blocked, and the lazy start
            # remains the fallback when warm-up is disabled or fails.
            if config.surfacing.enabled:
                try:
                    mcp_adapter = _build_ltm_adapter(config, daemon_config)
                    logger.info(
                        "Surfacing LTM route configured for lazy start: %s",
                        "shared daemon"
                        if config.surfacing.use_daemon is True
                        else config.surfacing.ltm_mcp_command,
                    )
                except Exception:
                    logger.warning(
                        "MCP client surfacing initialization failed — surfacing disabled",
                        exc_info=True,
                    )
                    mcp_adapter = None

                if mcp_adapter is not None:
                    if config.surfacing.feedback_enabled:
                        try:
                            feedback_tracker = FeedbackTracker(config.surfacing)
                        except Exception:
                            logger.warning(
                                "FeedbackTracker init failed — surfacing feedback disabled",
                                exc_info=True,
                            )
                            feedback_tracker = None

                    surfacing_engine = SurfacingEngine(
                        config.surfacing,
                        mcp_adapter=mcp_adapter,
                        feedback_tracker=feedback_tracker,
                        token_tracker=tracker,
                        observability=SurfacingObservability(),
                    )
                    feedback_db = "disabled"
                    feedback_tables = "disabled"
                    if feedback_tracker is not None:
                        db_status = feedback_tracker.bootstrap_status()
                        feedback_db = str(db_status["path"])
                        feedback_tables = (
                            "ready"
                            if db_status["initialized"]
                            else "missing " + ", ".join(str(t) for t in db_status["missing_tables"])
                        )
                    logger.info(
                        "Surfacing path wired: engine=enabled feedback=%s "
                        "feedback_db=%s feedback_tables=%s",
                        "enabled" if feedback_tracker is not None else "disabled",
                        feedback_db,
                        feedback_tables,
                    )
                    for message in holdout_startup_warnings(
                        config.surfacing,
                        proxy_path=True,
                        has_tracker=feedback_tracker is not None,
                    ):
                        logger.warning(message)
                    if config.surfacing.warmup_enabled:
                        warmup_task = asyncio.create_task(mcp_adapter.warm_up(), name="ltm-warmup")

            # Response cache
            if config.proxy.cache.enabled:
                try:
                    proxy_cache = ProxyCache(
                        config.proxy.cache.db_path.expanduser().resolve(),
                        max_entries=config.proxy.cache.max_entries,
                    )
                    proxy_cache.initialize()
                except LocalKeyError as exc:
                    # Stated in the message rather than left to the traceback:
                    # the default log formatter withholds exception text, and
                    # the operator needs the file name to act on it. Escaped
                    # here because the formatter leaves the message's own
                    # values to the call site, and the path is configuration.
                    logger.warning("Response cache disabled: %s", _disp(str(exc)))
                    proxy_cache = None
                except Exception:
                    # A corrupt/locked cache DB must not take down every
                    # proxied call — the cache is an optional optimization.
                    # Degrade to cache-disabled (ProxyManager already handles
                    # cache=None). ``initialize`` closes its own handle on
                    # failure, so dropping the object leaks nothing.
                    logger.warning(
                        "Response cache init failed — proxy cache disabled",
                        exc_info=True,
                    )
                    proxy_cache = None

            # Langfuse (optional)
            try:
                from memtomem_stm.observability.tracing import init_langfuse

                langfuse_client = init_langfuse(config.langfuse)
            except ImportError:
                pass
            except Exception:
                logger.warning("Langfuse init failed, continuing without tracing", exc_info=True)
        else:
            logger.info("Proxy disabled (enabled=false) — only STM control tools available")
            if config.surfacing.enabled and "enabled" in config.surfacing.model_fields_set:
                # Mirror the #288 "enabled but inert" pattern: the surfacing
                # engine only initializes inside the proxy branch above, so a
                # surfacing-enabled config silently does nothing here —
                # otherwise visible only on demand via stm_proxy_health.
                # Gated on model_fields_set because surfacing.enabled defaults
                # to True: only an EXPLICIT enablement (env/config) is a
                # config-says-enabled mismatch; the plain control-only default
                # startup must stay warning-free.
                logger.warning(
                    "surfacing explicitly enabled but the proxy is disabled — "
                    "config is enabled but inert; no memories will be surfaced. "
                    "Enable the proxy or set surfacing.enabled=false to silence."
                )

        # OTLP span export (optional, #789). Deliberately OUTSIDE the
        # ``config.proxy.enabled`` branch above: ``traced()`` also wraps the
        # STM control tools (e.g. stm_surfacing_feedback), so gating this on
        # the proxy would make ``otlp.enabled=true`` silently inert in
        # control-only mode.
        #
        # Initialization failures are NOT degraded away when export is
        # enabled. Degrade-open covers export failures *after* a working
        # exporter exists; swallowing a construction error instead would leave
        # explicitly-enabled telemetry silently inert — the exact failure the
        # fail-fast config contract exists to prevent. (An invalid standard
        # `OTEL_EXPORTER_OTLP_*` value, e.g. a bad compression setting, raises
        # here rather than at config validation, so this is reachable.)
        from memtomem_stm.observability.otlp import init_otlp

        otlp_emitter = init_otlp(config.otlp)

        # Initialize proxy manager (always created for STM control tools like stm_proxy_stats)
        proxy_manager = ProxyManager(
            config.proxy,
            tracker,
            surfacing_engine=surfacing_engine,
            cache=proxy_cache,
            env_overrides=proxy_env_overrides,
            progressive_reads_tracker=progressive_reads_tracker,
            selection_log=selection_log,
            config_file_stamp=config_file_stamp,
        )

        if config.proxy.enabled:
            await proxy_manager.start()

            # Register proxy tools with upstream schema + annotations
            from memtomem_stm.proxy._fastmcp_compat import register_proxy_tool

            manager = proxy_manager

            def _register_advertisement(pm: ProxyManager, infos: list[ProxyToolInfo]) -> None:
                """Claim every name in *infos* this lifespan does not hold yet."""
                for info in infos:
                    if info.prefixed_name in registered_proxy_tools:
                        continue
                    if register_proxy_tool(
                        server,
                        _make_proxy_handler(pm, info.server, info.original_name),
                        info,
                    ):
                        registered_proxy_tools[info.prefixed_name] = info

            _register_advertisement(proxy_manager, proxy_manager.get_proxy_tools())

            # The advertisement snapshot was committed when exposure was
            # decided, before any of the above could decline a name. Narrow it
            # to what actually registered so health counts, relevance ranking
            # and selection telemetry describe the tools a client can call
            # (#908).
            proxy_manager.retain_registered_advertisement(
                list(registered_proxy_tools), registered_infos=registered_proxy_tools
            )

            # Proxied tools are now in front; re-insert STM utility tools at
            # the end so ``tools/list`` yields domain tools first (#228).
            _move_stm_tools_to_end(server)

            async def _readvertise_proxy_tools() -> None:
                """Re-decide exposure and reconcile the registry (#917).

                The verdict used to be registered once, here, while an upstream
                can replace its catalogue at any time — on a reconnect, or by
                sending ``tools/list_changed``. A tool that only then earned a
                rejection stayed advertised and callable, which for a
                ``task_required`` upstream (#892) means a tool the client can
                see and can never successfully call.

                Ownership is the constraint (#891/#908): only names this
                lifespan actually claimed may be removed, and a name an
                embedding host owns must go on being declined rather than
                stolen — so removal reads ``registered_proxy_tools`` and every
                claim goes back through ``register_proxy_tool``'s own probe.
                A surviving tool whose metadata moved is re-registered too,
                because ``get_proxy_tools`` has already rewritten the snapshot
                that ranking and telemetry read and the registry would
                otherwise describe a different tool than they do. "Metadata"
                here reaches past what ``tools/list`` carries: recovery details
                are compared as well (see ``ProxyToolInfo``), so a change only
                ``stm_proxy_describe_tool`` would show still re-registers and
                still announces -- the claim loop below skips names already
                held, so nothing else would refresh the recovery snapshot.
                """
                desired = {info.prefixed_name: info for info in manager.get_proxy_tools()}
                changed = False
                for name, registered in list(registered_proxy_tools.items()):
                    if desired.get(name) == registered:
                        continue
                    try:
                        server.remove_tool(name)
                    except Exception:
                        # Ownership follows the registry, not the attempt. The
                        # stock SDK raises here only when the name is already
                        # gone, but an embedding subclass or SDK drift can fail
                        # with the tool still installed — and dropping the entry
                        # then would strand it: the re-registration probe sees
                        # the name occupied and declines, while teardown no
                        # longer knows it is ours to remove.
                        if _is_registered(server, name):
                            logger.warning(
                                "Could not remove proxy tool '%s' while re-advertising; "
                                "keeping ownership of it so teardown still removes it",
                                name,
                                exc_info=True,
                            )
                            continue
                        logger.debug(
                            "Proxy tool '%s' was already absent while re-advertising",
                            name,
                            exc_info=True,
                        )
                    del registered_proxy_tools[name]
                    changed = True
                before = len(registered_proxy_tools)
                _register_advertisement(manager, list(desired.values()))
                changed = changed or len(registered_proxy_tools) != before
                # Unconditional: ``get_proxy_tools`` rebuilt every ``_advertised_*``
                # field from scratch, so a name the registry declined is back in
                # the snapshot until this narrows it out again.
                manager.retain_registered_advertisement(
                    list(registered_proxy_tools), registered_infos=registered_proxy_tools
                )
                if not changed:
                    return
                _move_stm_tools_to_end(server)
                await _publish_tools_list_changed(server)

            proxy_manager.set_advertisement_listener(_readvertise_proxy_tools)

        ctx = STMContext(
            config=config,
            proxy_manager=proxy_manager,
            tracker=tracker,
            surfacing_engine=surfacing_engine,
            feedback_tracker=feedback_tracker,
            compression_feedback_tracker=compression_feedback_tracker,
            progressive_reads_tracker=progressive_reads_tracker,
            proxy_config_error=proxy_config_error,
            registered_proxy_tools=registered_proxy_tools,
        )
        yield ctx
    finally:
        # Each component below owns stdio children that its ``stop()`` kills
        # *if the context is actually exited*. A stop() that returns while
        # abandoning one — a bounded join that gave up, an owner whose in-task
        # close failed or was cut short (see ``McpClientSearchAdapter.stop``,
        # which names the sweep as its backstop) — leaves a live child of a process about to
        # exit, which then outlives us as an orphan (#906). The sweep is that
        # backstop, so it runs in a ``finally`` of its own: a ``CancelledError``
        # from any step below propagates past their ``except Exception`` guards,
        # and the leak is exactly what a cancelled teardown leaves behind.
        #
        # The watchdog outranks both. The ceilings below cancel the *wait*, not
        # the work, and a stop() that swallows cancellation outlives even the
        # wait — so a wedged one can still park a process that has nothing left
        # to do but exit. Armed only for this window, it cannot fire during
        # normal operation.
        # ``arm`` never raises: thread exhaustion is exactly the state a wedged
        # process reaches, and the answer there is a shutdown with no backstop,
        # not no shutdown. Idempotent, so a signal that already armed it (see
        # ``ShutdownSignals``) simply keeps its countdown.
        watchdog_armed = watchdog.arm()
        # The SDK hosts this lifespan inside ``stdio_server``'s task group. When
        # that group's scope is cancelled during teardown, AnyIO delivers the
        # cancellation into the close sequence; measured after a SIGINT sent
        # right after the handshake, it reached ``ProxyManager.stop()`` and
        # every close after it was skipped (#1468). A deliberate shutdown (a
        # signal, or the parent-liveness backstop) shields the sequence from
        # enclosing scopes, but only while the watchdog is armed: nothing outside
        # the loop guarantees the exit otherwise. Without a deliberate shutdown,
        # cancelling an embedded lifespan is its host's call. The shield does
        # not block a direct ``Task.cancel()``, so the per-step ceilings still
        # cancel their waits (a step that resists that still outlives its
        # ceiling, as before); a second signal still exits from its loop
        # callback while the loop runs; and the watchdog, on its own thread, is
        # the hard deadline.
        close_scope: AbstractContextManager[object] = (
            anyio.CancelScope(shield=True)
            if watchdog_armed and shutdown_was_signalled()
            else nullcontext()
        )
        # Set as the body's last statement, so it is true only when the close
        # sequence reached its end. A ``BaseException`` that escapes a step — a
        # ``CancelledError`` passes every ``except Exception`` guard below —
        # skips the steps after it and leaves this false. Completion is then
        # recorded only if the sweep also returns, and the exit status after a
        # signal reports it (#1459). A step that fails inside its own guard
        # does not cut the sequence short.
        teardown_ran_to_end = False
        try:
            with close_scope:
                # Not a ``remove()``: handing the signals back would put the
                # default disposition in charge for the whole of teardown, which is
                # the window this exists to survive. From here a signal means
                # "stop waiting" and takes the immediate-exit path.
                shutdown_signals.entering_teardown()
                # Cache counts buffered so far go out before the first await of
                # teardown, which a cancelled scope can cut short (#1458). The
                # short lock budget of the periodic flush keeps a locked shared DB
                # from delaying the stop; the final flush below retries in full.
                try:
                    tracker.flush_cache_counts(periodic=True)
                except Exception:
                    logger.warning("Failed to flush cache counts", exc_info=True)
                # Remove exactly what registration took ownership of (#891). Re-deriving
                # the set with ``get_proxy_tools()`` here would remove whatever the
                # session advertises *now*. Re-advertisement (#917) keeps the owned
                # set current for the changes it handles, but not for the ones it
                # cannot — a republished toolgraph bundle moves the verdict with no
                # catalogue change to announce, and a re-advertisement that failed
                # or was never wired leaves the set behind — so a fresh derivation
                # here would still ask for removals of names never registered, and
                # the pass rewrites the
                # advertisement snapshot that health and ranking read during shutdown.
                # It was also the one call in this block outside a guard, so anything it
                # raised skipped ``stop()`` and every cleanup below.
                #
                # Detach the re-advertisement listener first (#917): a catalogue
                # change racing teardown would otherwise re-register names into a
                # server being dismantled, after this loop has read the set to
                # remove. ``stop()`` below also closes the background paths that
                # announce, but this is the cheap half and it runs first.
                if proxy_manager is not None:
                    proxy_manager.set_advertisement_listener(None)
                for name in registered_proxy_tools:
                    try:
                        server.remove_tool(name)
                    except Exception:
                        logger.debug("Failed to remove proxy tool '%s'", name, exc_info=True)
                if proxy_manager is not None:
                    try:
                        await await_or_warn(
                            proxy_manager.stop(),
                            timeout=_PROXY_STOP_BUDGET_SECONDS,
                            what="Proxy manager stop",
                        )
                    except Exception:
                        logger.warning("Failed to stop proxy manager", exc_info=True)
                if surfacing_engine is not None:
                    try:
                        await await_or_warn(
                            surfacing_engine.stop(),
                            timeout=_ENGINE_STOP_BUDGET_SECONDS,
                            what="Surfacing engine stop",
                        )
                    except Exception:
                        logger.warning("Failed to stop surfacing engine", exc_info=True)
                if feedback_tracker is not None:
                    try:
                        # Queued on the feedback-I/O worker rather than called
                        # here: closing from the loop takes the store's writer
                        # lock, which an in-flight write holds for as long as its
                        # statement runs (#996).
                        await close_store_on_worker(feedback_tracker.close)
                    except Exception as exc:
                        # The summary, not the traceback: a close that failed
                        # in time with an Exception reaches here (#1695), and
                        # its message can quote a path. Any other BaseException
                        # from the close is logged by store_io (#1713).
                        log_close_failure(
                            logger, logging.WARNING, "Failed to close feedback_tracker: %s", exc
                        )
                # Cache counts buffered since the last recorded call go out before
                # the store closes (#1329). The manager has stopped, so no call is
                # still adding to them. One synchronous write; failure is logged.
                try:
                    tracker.flush_cache_counts()
                except Exception:
                    logger.warning("Failed to flush cache counts", exc_info=True)
                for resource, name in [
                    (proxy_cache, "proxy_cache"),
                    (metrics_store, "metrics_store"),
                    (compression_feedback_tracker, "compression_feedback_tracker"),
                    (progressive_reads_tracker, "progressive_reads_tracker"),
                    (selection_log, "selection_log"),
                ]:
                    if resource is not None:
                        try:
                            resource.close()
                        except Exception:
                            logger.warning("Failed to close %s", name, exc_info=True)
                if parent_watcher_task is not None and parent_watcher is not None:
                    # A teardown is under way, so there is nothing left for the
                    # watcher to notice — and if it started this one, it is already
                    # cancelled and this join just collects it.
                    parent_watcher.stop()
                    parent_watcher_task.cancel()
                    try:
                        await await_or_warn(
                            parent_watcher_task,
                            timeout=_PARENT_LIVENESS_JOIN_BUDGET_SECONDS,
                            what="Parent-liveness watcher join",
                        )
                    except (asyncio.CancelledError, Exception):
                        pass
                if warmup_task is not None:
                    # Cancelling mid-start abandons the op (#664) — it finishes in
                    # the adapter's owner task, and ``stop()``'s bounded join below
                    # closes or cancels it in-task.
                    warmup_task.cancel()
                    try:
                        await await_or_warn(
                            warmup_task,
                            timeout=_WARMUP_JOIN_BUDGET_SECONDS,
                            what="Warm-up task join",
                        )
                    except (asyncio.CancelledError, Exception):
                        pass
                if mcp_adapter is not None:
                    try:
                        await mcp_adapter.stop()
                    except Exception:
                        logger.warning("Failed to stop MCP adapter", exc_info=True)
                if langfuse_client is not None:
                    try:
                        from memtomem_stm.observability.tracing import shutdown_langfuse

                        shutdown_langfuse(langfuse_client)
                    except Exception:
                        pass
                if otlp_emitter is not None:
                    # Last: every span-producing component above has stopped, so the
                    # drain has a finite set to wait on. Bounded by its own config —
                    # a hung collector delays shutdown by at most that budget.
                    try:
                        from memtomem_stm.observability.otlp import shutdown_otlp

                        shutdown_otlp(
                            otlp_emitter, timeout_seconds=config.otlp.flush_timeout_seconds
                        )
                    except Exception:
                        logger.warning("Failed to shut down OTLP export", exc_info=True)
                teardown_ran_to_end = True
        finally:
            try:
                child_reaper.sweep_leaked_children(baseline=children_at_startup)
                if teardown_ran_to_end:
                    teardown_completed()
            finally:
                watchdog.disarm()
                if shutdown_was_signalled():
                    # Here, not in ``main``: cancelling the lifespan does not
                    # make ``_run_stdio()`` return — the SDK's ``anyio.run`` is
                    # still waiting on the stdin reader, blocked on a pipe the
                    # client (alive; it only signalled us) still holds open. So
                    # this is the last line of ours that runs, whether or not
                    # the teardown completed. Status 0 needs the close sequence
                    # to reach its end and the sweep to return. Does not return.
                    exit_after_signal_shutdown()


# ``version=`` pins ``serverInfo.version`` in the ``initialize`` response to
# this package's version. It has never been right without it: 1.x substituted
# ``importlib.metadata.version("mcp")``, so handshakes advertised the MCP SDK
# version as ours, and 2.0 substitutes an empty string. Mirrors the fix core
# made in memtomem#383.
mcp = MCPServer(
    "memtomem-stm",
    instructions=(
        "Short-term memory proxy gateway with proactive memory surfacing. "
        "Proxies upstream MCP servers with response compression and caching, "
        "and automatically surfaces relevant memories from memtomem LTM."
    ),
    version=_stm_version,
    lifespan=app_lifespan,
)


install_delivery_wire_context(mcp)


def _should_advertise_obs_tools() -> bool:
    """Read the ``MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS`` env-var flag.

    Factored out so tests can monkeypatch this function directly instead of
    juggling env vars and module reloads. The env read is the source of
    truth; the matching ``STMConfig`` field exists for documentation and
    type-checking but is not consulted here — registration happens at
    module import, before ``app_lifespan`` loads the JSON config file.
    """
    return os.environ.get(
        "MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS", "false"
    ).strip().lower() not in ("false", "0", "no")


class _LiteralTextMetadata(FuncMetadata):
    """The SDK's metadata, with a string sent to a ``str | None`` parameter kept.

    Before 2.4, mcp decodes such a string as JSON: ``"null"`` became ``None``,
    so ``proxy_cache_clear`` with ``tool="null"`` cleared the whole response
    cache and the surfacing cache (#1833).
    mcp 2.4 leaves it as text, which makes this override a no-op there; delete
    it when the ``mcp`` floor reaches 2.4.
    """

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        parsed = super().pre_parse_json(data)
        for name in _optional_text_fields(self):
            if isinstance(data.get(name), str):
                parsed[name] = data[name]
        return parsed


def _optional_text_fields(meta: FuncMetadata) -> list[str]:
    """Names of the parameters annotated exactly ``str | None``."""
    return [
        name
        for name, info in meta.arg_model.model_fields.items()
        if info.annotation == (str | None)
    ]


def _literal_text(meta: FuncMetadata) -> FuncMetadata:
    """*meta* as a ``_LiteralTextMetadata``, or itself when no parameter needs it."""
    if not _optional_text_fields(meta):
        return meta
    return _LiteralTextMetadata(**{name: getattr(meta, name) for name in FuncMetadata.model_fields})


@dataclass(frozen=True)
class _ObsAction:
    """One ``stm_admin`` action: the function and the SDK's argument model for it."""

    fn: Callable[..., Awaitable[str]]
    meta: FuncMetadata


_OBSERVABILITY_ACTIONS: dict[str, _ObsAction] = {}
"""Action name (tool name minus ``stm_``) → action, filled by ``@_obs_action``."""


def _obs_action(fn):
    """Record ``fn`` as an ``stm_admin`` action; never register it as its own tool.

    The eight observability functions used to be separate MCP tools. On an
    eager-loading client each one's schema was paid on every request for calls
    that are rarely made, so they are reached through one dispatcher instead and
    advertised only as that. The functions stay importable and directly callable.

    The argument model comes from the SDK's own ``func_metadata`` — the same
    validation the individual tools had — so a dispatched call coerces as an
    individually registered MCP tool would on the installed SDK (JSON-string
    pre-parse, pydantic coercion), where a per-parameter ``TypeAdapter`` would
    differ wherever the SDK pre-parses. ``_literal_text`` makes the one
    exception: a string sent to a ``str | None`` parameter stays that string
    on every SDK, so ``tool="null"`` filters on the name "null".
    """
    name = fn.__name__.removeprefix("stm_")
    meta = _literal_text(func_metadata(fn, skip_names=["ctx"]))
    _OBSERVABILITY_ACTIONS[name] = _ObsAction(fn=fn, meta=meta)
    return fn


def _should_advertise_formation_tool() -> bool:
    """Formation is opt-in and import-time gated like observability tools."""
    return os.environ.get("MEMTOMEM_STM_FORMATION__ENABLED", "false").strip().lower() not in (
        "false",
        "0",
        "no",
    )


def _formation_tool(fn):
    if _should_advertise_formation_tool():
        return mcp.tool()(fn)
    return fn


# The observability functions reached through ``stm_admin`` (``@_obs_action``);
# their action names are these minus ``stm_``. Source of truth for the
# "N observability actions hidden" hint (#613) and for the docs; a regression
# test pins this tuple against the populated action registry.
_OBSERVABILITY_TOOL_NAMES: tuple[str, ...] = (
    "stm_proxy_stats",
    "stm_proxy_cache_clear",
    "stm_proxy_health",
    "stm_surfacing_stats",
    "stm_selection_stats",
    "stm_compression_stats",
    "stm_progressive_stats",
    "stm_tuning_recommendations",
)


def _hidden_obs_tools_hint() -> str | None:
    """One-line hint that the observability actions are hidden, or ``None`` (#613).

    Returns ``None`` when ``stm_admin`` is advertised. Driven off
    ``_should_advertise_obs_tools()`` — the same signal that actually gates
    registration — so the hint never claims the actions are hidden when they
    aren't (or vice versa).

    Consumed by the ``mms health`` CLI, not by the ``proxy_health`` action:
    that action is reachable only through the gated dispatcher, so it is
    unreachable over MCP in the exact state (flag off) where the hint applies.
    The CLI command is always available, so it is the reachable operator surface.
    """
    if _should_advertise_obs_tools():
        return None
    return (
        f"{len(_OBSERVABILITY_TOOL_NAMES)} observability actions hidden; "
        "set MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true to advertise the stm_admin tool"
    )


# STM utility tools exposed over MCP. Kept as an explicit tuple (not a
# ``stm_*`` prefix sweep) so the set is a deliberate choice and the
# advertise-order regression test can pin the exact membership. Order
# inside this tuple does not matter — only position *relative to proxied
# tools* matters; see ``_move_stm_tools_to_end``.
_STM_UTILITY_TOOL_NAMES: tuple[str, ...] = (
    "stm_proxy_describe_tool",
    "stm_proxy_select_chunks",
    "stm_proxy_read_more",
    "stm_surfacing_feedback",
    "stm_compression_feedback",
    "stm_admin",
) + (("stm_memory_propose",) if _should_advertise_formation_tool() else ())


def _instrument_client_activity(server: MCPServer, watcher: ParentLivenessWatcher) -> bool:
    """Stamp *note* on every inbound request and notification (#914).

    The parent-liveness backstop needs to know the client is still there, and
    the pipe cannot tell it: in the leak this guards against, and in the
    wrapper-launcher shape it must not act on, somebody still holds the write
    end. What separates them is that one of them still speaks MCP. This is where
    that shows up, and it has to be *every* frame rather than every handled one.
    A registered handler is not the same set: ``initialize`` is dispatched
    inline and never reaches the request registry, a notification with no
    registered handler is dropped before one (this server registers none), and
    an unknown method is answered ``METHOD_NOT_FOUND`` without a handler. All of
    those are a client that is demonstrably still there, and a veto that missed
    them could shut a live session down.

    So this registers a ``ServerMiddleware`` — the SDK's documented seam for
    exactly this, composed by both ``_on_request`` and ``_on_notify`` above
    validation, lookup and the handshake. It holds the veto open for the whole of
    the frame rather than stamping its arrival, so a single call that outlasts
    the grace does not read as silence; and it never swallows, since a
    middleware sees a failing request as a raised ``MCPError`` and the frame
    arriving is evidence either way.

    Returns whether it worked. The low-level server is reached through a private
    attribute, the same surface the proxy already uses (``_fastmcp_compat.py``);
    an SDK that moved it leaves the backstop with no way to tell a live client
    from a departed one, which the caller answers by not starting it at all.

    What this still cannot see, because it is above ``ServerRunner`` rather than
    inside it: frames arriving before the client's first request (the SDK's
    era-peeker holds at most eight and dispatches none until an opening request
    arrives), protocol-era rejections, malformed frames the dispatcher drops,
    and responses to server-initiated requests. Each is a live client this would
    miss; each is also traffic that no real client produces *exclusively* for a
    whole grace period, which is why the answer is a documented boundary rather
    than a lower-level hook.
    """
    try:
        middleware = server._lowlevel_server.middleware
    except AttributeError:
        logger.warning(
            "Cannot observe client activity — MCPServer internal API changed. The "
            "parent-liveness backstop (#914) falls back to timing from startup, so a "
            "quiet-but-live client is likelier to be shut down; set "
            "MEMTOMEM_STM_PARENT_LIVENESS_POLL_SECONDS=0 to turn it off."
        )
        return False

    async def _stamp_activity(ctx: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        with watcher.serving():
            return await call_next(ctx)

    # Outermost, not appended. The list runs outermost-first, and the SDK
    # already installs middleware that can answer a frame without delegating —
    # ``RequestStateBoundary`` raises "Invalid or expired requestState" before
    # its ``call_next``. A client retrying such a call is demonstrably there,
    # and from behind those layers this would not see it. Observation belongs
    # above everything that can reject.
    middleware.insert(0, _stamp_activity)
    return True


def _is_registered(server: MCPServer, name: str) -> bool:
    """Whether *name* is currently installed in the SDK's tool registry.

    Reads the same private ``_tool_manager._tools`` the proxy already depends
    on. An SDK that moves it answers ``True`` — the conservative direction for
    the one caller: keeping ownership of a name that turns out to be gone costs
    a failed removal at teardown, which is already guarded, while giving it up
    while the tool is still installed strands it for the life of the process.
    """
    try:
        return name in server._tool_manager._tools
    except AttributeError:
        return True


async def _publish_tools_list_changed(server: MCPServer) -> None:
    """Tell connected clients the tool list moved (#917).

    A re-advertisement the client is never told about is half a fix: MCP
    clients are not required to poll ``tools/list``, so without this the model
    goes on offering a tool that is no longer registered (and stops being
    offered one that now is) until it reconnects.

    Reaches clients that negotiated the 2026-07-28 revision and opened a
    ``subscriptions/listen`` stream — the bus feeds those, and that is also
    where the SDK derives ``tools.listChanged`` from. A client on the legacy
    protocol is told nothing (``MCPServer.run`` exposes no
    ``NotificationOptions``, so the capability is not advertised there either)
    and keeps its list until it re-lists or reconnects; what it CANNOT do any
    more is call a tool the reconcile actually removed, because the registry is
    already correct by the time this runs.

    The bus is the seam that works from a background task —
    ``ServerSession.send_tool_list_changed`` needs a live session and
    ``Context.notify_tools_changed`` needs a Context, while a catalogue change
    arrives on the upstream's message handler with neither.
    The bus is a private attribute, so it is guarded like every other SDK
    internal this server reaches into: an SDK that moves it costs the
    notification, not the re-advertisement that already happened.
    """
    try:
        from mcp.server.subscriptions import ToolsListChanged

        bus = server._subscriptions
    except (AttributeError, ImportError):
        logger.warning(
            "Cannot notify clients that the tool list changed — MCPServer "
            "internal API changed. Tools were re-advertised, but clients keep "
            "the previous list until they re-list (#917)."
        )
        return
    await bus.publish(ToolsListChanged())


def _move_stm_tools_to_end(server: MCPServer) -> None:
    """Re-insert STM utility tools so proxied tools advertise first (#228).

    STM utility tools are registered at module import via ``@mcp.tool()``
    (and ``stm_admin`` via the flag gate), before ``app_lifespan`` runs; proxied tools
    are registered inside the lifespan once upstream servers are reachable.
    The SDK's ``_tool_manager._tools`` is an insertion-ordered dict, so
    without this step ``tools/list`` yields STM utility tools before the
    domain tools users are actually reaching for — a picker-UX papercut
    reported in #228.

    This pops each STM utility entry and reinserts it, moving them to the
    end of the insertion order without changing their attributes. Missing
    entries (e.g. observability tools hidden by
    ``MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=false``) are skipped
    silently. Touches the same private ``_tool_manager._tools`` the proxy
    already reaches into in ``_fastmcp_compat.py``; any SDK API shift
    surfaces as a ``AttributeError`` and the reorder is skipped with a
    warning rather than breaking server startup.
    """
    try:
        tools_dict = server._tool_manager._tools
    except AttributeError:
        logger.warning(
            "Cannot reorder advertise list — MCPServer internal API changed. "
            "Tools are registered, but STM utility tools may appear before "
            "proxied tools in the picker (#228)."
        )
        return
    for name in _STM_UTILITY_TOOL_NAMES:
        tool = tools_dict.pop(name, None)
        if tool is not None:
            tools_dict[name] = tool


def _get_ctx(ctx: CtxType) -> STMContext:
    return ctx.request_context.lifespan_context


# ---------------------------------------------------------------------------
# Tool: stm_proxy_stats
# ---------------------------------------------------------------------------


@_obs_action
async def stm_proxy_stats(
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Show token savings and cache statistics for proxied MCP tool calls."""
    app = _get_ctx(ctx)
    summary = app.tracker.get_summary()

    cache_hits = summary["cache_hits"]
    cache_misses = summary["cache_misses"]
    cache_lookups = cache_hits + cache_misses
    cache_hit_rate = (cache_hits / cache_lookups * 100) if cache_lookups else 0.0

    # Every rendered number reconciles (#558): ``Total calls`` counts
    # successful live pipeline calls only (the denominator of the savings/
    # latency figures) — cache hits and failed calls never enter it — and the
    # ``Total calls`` line states the sum explicitly so "live + failed +
    # cache-served = invocations" needs no operator arithmetic. The failed
    # component is rendered only when non-zero, matching the Errors section.
    total_errors = summary.get("total_errors", 0)
    total_invocations = summary.get(
        "total_invocations", summary["total_calls"] + cache_hits + total_errors
    )
    failed_component = f" + {total_errors} failed" if total_errors else ""
    hits_suffix = (
        f"  ({summary.get('cache_hit_chars', 0):,} chars served from cache, no upstream I/O)"
        if cache_hits
        else ""
    )

    lines = [
        "STM Proxy Stats",
        "===============",
        f"Total calls:     {summary['total_calls']} live{failed_component}"
        f" + {cache_hits} cache-served = {total_invocations} invocations",
        f"Original chars:  {summary['total_original_chars']}",
        f"Compressed:      {summary['total_compressed_chars']}",
        f"Savings:         {summary['total_savings_pct']:.1f}%  (compression of live calls)",
        f"Token savings:   {summary.get('total_token_savings_pct', 0):.1f}%",
        f"Cache hits:      {cache_hits}{hits_suffix}",
        f"Cache misses:    {cache_misses}",
    ]

    # Misses the cache can never convert to hits (mixed/non-text/empty
    # responses, transient retrieval keys). Quiet when zero so the common
    # all-text deployment keeps its familiar output. When present, the hit-rate
    # line also shows the rate over STORABLE lookups — otherwise a workload
    # heavy in never-cacheable responses reads as a depressed hit rate, which
    # is exactly the operator confusion the counter exists to resolve (#558).
    cache_unstorable = summary.get("cache_unstorable", 0)
    hit_rate_line = f"Cache hit rate:  {cache_hit_rate:.1f}%"
    if cache_unstorable > 0:
        lines.append(
            f"Unstorable:      {cache_unstorable}  (of misses; response shape is never cacheable)"
        )
        storable_lookups = cache_hits + max(cache_misses - cache_unstorable, 0)
        if storable_lookups > 0:
            effective_rate = cache_hits / storable_lookups * 100
            hit_rate_line += f"  ({effective_rate:.1f}% of storable lookups)"
        else:
            hit_rate_line += "  (no storable lookups)"

    lines += [
        hit_rate_line,
        f"Reconnects:      {summary.get('reconnects', 0)}",
    ]

    # Cache occupancy / eviction visibility (size vs max_entries, expired backlog,
    # lifetime evictions) — distinct from the per-call hit/miss counters above and
    # only available when the response cache is wired. Read inside this
    # operator-invoked tool, so the synchronous sqlite COUNT stays off the hot path.
    pm = getattr(app, "proxy_manager", None)
    response_cache = getattr(pm, "_cache", None) if pm is not None else None
    if response_cache is not None:
        cstats = response_cache.stats()
        lines.append(
            f"Cache entries:   {cstats['total_entries']} "
            f"(expired {cstats['expired_entries']}, evicted {cstats['evictions']})"
        )

    # Error summary. ``error_rate``'s denominator is live upstream attempts
    # (successful + failed calls) — cache hits can't error, so folding them in
    # would only dilute the diagnostic. Label it so the percentage doesn't read
    # as inconsistent next to the hits-inclusive invocation total (#558).
    if total_errors > 0:
        lines.append(
            f"\nErrors: {total_errors} ({summary.get('error_rate', 0):.1f}% of live attempts)"
        )
        errors_by_cat = summary.get("errors_by_category", {})
        for cat, count in sorted(errors_by_cat.items()):
            lines.append(f"  {cat}: {count}")

    # Stage latency percentiles. ``total_ms`` is the sum of the recorded clean,
    # compress and surface timers, which all start after the upstream response
    # has arrived — so it is not tool latency, but surfacing's LTM round-trip is
    # in it. Gated on the sample count: an empty window still reports a truthy
    # all-zero dict, and a live call can legitimately record zero on every stage.
    latency_samples = summary.get("latency_samples", 0)
    if latency_samples > 0:
        t = summary["latency_percentiles"]["total_ms"]
        window = (
            f"; last {latency_samples} calls" if summary["total_calls"] > latency_samples else ""
        )
        lines.append(f"\nStage latency:   p50={t['p50']}  p95={t['p95']}  p99={t['p99']} ms")
        lines.append(
            "  (clean+compress+surface per live call, LTM lookup included;"
            f" upstream fetch excluded{window})"
        )

    # RPS
    rps = summary.get("current_rps", 0)
    if rps > 0:
        lines.append(f"Current RPS:     {rps:.1f}")

    # Progressive delivery
    prog_first = summary.get("progressive_first_chunks", 0)
    prog_cont = summary.get("progressive_continuations", 0)
    if prog_first > 0:
        lines.append(f"\nProgressive:     {prog_first} first chunks, {prog_cont} continuations")

    # LTM trust-UX hints (parent PR #231). Quiet when the parent never sent any.
    hint_events = summary.get("total_hint_events", 0)
    if hint_events > 0:
        lines.append(f"\nLTM hints:       {hint_events} event(s)")
        lines.append(f"  last: {summary.get('last_hint_count', 0)} hint(s)")

    if summary["by_server"]:
        lines.append("\nBy server:")
        for name, s in summary["by_server"].items():
            lines.append(
                f"  {name}: {s['calls']} calls, "
                f"{s['original_chars']} → {s['compressed_chars']} chars "
                f"({s['savings_pct']:.1f}% saved)"
            )

    surfacing = app.surfacing_engine
    if surfacing is not None:
        lines.append(f"\nSurfacing: enabled (min_score={app.config.surfacing.min_score})")
    else:
        lines.append("\nSurfacing: disabled")

    return "\n".join(lines)


@mcp.tool()
async def stm_proxy_describe_tool(
    name: str,
    ctx: CtxType = None,  # type: ignore[assignment]
    *,
    part: RecoveryPart = "description",
    offset: StrictInt = 0,
    limit: StrictInt = DEFAULT_RECOVERY_PAGE_CHARS,
    generation: str | None = None,
) -> CallToolResult:
    """Read bounded pages of a registered tool's full metadata.

    Pass STM's prefix__tool name WITHOUT a host-added mcp__server__ prefix.
    part defaults to description (effective instructions respecting overrides).
    Choose input_schema explicitly to recover its descriptions and examples;
    concatenate the pages' text, then parse the JSON. upstream_description is
    available only when the operator opted in and configured an override.
    Every page contains text, format, total_chars, generation and next_offset.
    Continue with the same name, part and generation, using next_offset as
    offset; null next_offset means complete. A changed generation requires a
    restart at offset 0 without generation. Offsets and limit count characters;
    limit is 1..16000 (default 4000), but the 16384-byte whole-result budget can
    shorten a page. response_hint explains the tool's compression follow-ups.
    This reads registered metadata without executing the upstream tool.
    """
    page = _get_ctx(ctx).proxy_manager.describe_tool(
        name, part=part, offset=offset, limit=limit, generation=generation
    )
    return recovery_result(page)


# ---------------------------------------------------------------------------
# Tool: stm_proxy_select_chunks
# ---------------------------------------------------------------------------


def _continuation_result(value: str, requested: DeliveryFormat | None) -> CallToolResult:
    """The MCP result of a continuation, repeating its text block's metadata (#1529)."""
    from mcp.types import TextContent

    block = getattr(value, "text_block", None)
    if isinstance(value, DeliveryText) and value.response_format == "structured":
        return apply_text_block(delivery_result(value.descriptor), block)
    if requested == "structured":
        return error_result("missing_or_expired", "Requested key was not found or expired.")
    return apply_text_block(
        CallToolResult(
            content=[TextContent(type="text", text=str(value))],
            structured_content={"result": str(value)},
        ),
        block,
    )


@mcp.tool()
async def stm_proxy_select_chunks(
    key: str,
    sections: list[str],
    ctx: CtxType = None,  # type: ignore[assignment]
    *,
    response_format: DeliveryFormat | None = None,
) -> Annotated[CallToolResult, ContinuationOutput]:
    """Retrieve selected sections from a TOC response.

    When a proxied tool returns a TOC (selective compression), use this tool
    to fetch only the sections you need.

    Args:
        key: The selection_key from the TOC response.
        sections: Exact TOC entry keys, never internal chunk IDs or display labels.
        response_format: Omit to follow the stored key; legacy or structured overrides it.
    """
    app = _get_ctx(ctx)
    try:
        result = app.proxy_manager.select_chunks(
            key,
            sections,
            **({"response_format": response_format} if response_format is not None else {}),
        )
        return _continuation_result(result, response_format)
    except DeliveryError as exc:
        return error_result(exc.code, str(exc))


# ---------------------------------------------------------------------------
# Tool: stm_proxy_read_more
# ---------------------------------------------------------------------------


@mcp.tool()
async def stm_proxy_read_more(
    key: str,
    offset: int = 0,
    limit: int | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
    *,
    response_format: DeliveryFormat | None = None,
) -> Annotated[CallToolResult, ContinuationOutput]:
    """Read more content from a progressive delivery response.

    When a proxied tool response includes progressive delivery metadata
    (has_more=true), use this tool to fetch the next chunk of content.

    Args:
        key: The continuation key from the progressive response footer.
        offset: Character offset to start reading from (use next_offset from footer).
        limit: Max Unicode code points to return, subject to the serialized result budget.
        response_format: Omit to follow the stored key; legacy or structured overrides it.
    """
    app = _get_ctx(ctx)
    try:
        result = app.proxy_manager.read_more(
            key,
            offset,
            limit,
            **({"response_format": response_format} if response_format is not None else {}),
        )
        return _continuation_result(result, response_format)
    except DeliveryError as exc:
        return error_result(exc.code, str(exc))


# ---------------------------------------------------------------------------
# Tool: stm_proxy_cache_clear
# ---------------------------------------------------------------------------


@_obs_action
async def stm_proxy_cache_clear(
    server: str | None = None,
    tool: str | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Clear the proxy caches.

    An unfiltered call flushes BOTH the SQLite response cache and the in-memory
    surfacing result cache. A filtered call (``server`` and/or ``tool``) targets
    only the response cache — the surfacing cache is keyed by query hash and has
    no server/tool axis, so it cannot be selectively cleared. The startup-only
    tool-graph consult disk cache is not touched (it only affects the next
    restart).

    Args:
        server: If given, only clear response-cache entries for this upstream server name (the name used in mms add, not the prefix).
        tool: If given, only clear response-cache entries for this tool (across all servers, or scoped to server if both provided).
    """
    app = _get_ctx(ctx)
    pm = app.proxy_manager
    proxy_cache = getattr(pm, "_cache", None)
    engine = app.surfacing_engine

    # Filtered: response cache only (surfacing has no server/tool dimension).
    # Preserve the original proxy-only behavior and messages exactly. A filter is
    # present when it is not None, the same test ``ResponseCache.clear`` applies:
    # an empty string matches no rows, where truthiness made it clear everything.
    if server is not None or tool is not None:
        if proxy_cache is None:
            return "Cache not enabled. Set proxy.cache.enabled = true in stm_proxy.json."
        removed = proxy_cache.clear(server=server, tool=tool)
        # Escaped for the reply only. These are echoed back to the client, and
        # the SDK's serialization of a ``TextContent`` refuses a lone
        # surrogate — so guarding the SQLite bind alone would just move the
        # failure one step further out (#781).
        shown_server = escape_lone_surrogates(server or "")
        shown_tool = escape_lone_surrogates(tool or "")
        if server is not None and tool is not None:
            return f"Cleared {removed} cache entries for {shown_server}/{shown_tool}."
        elif server is not None:
            return f"Cleared {removed} cache entries for server '{shown_server}'."
        else:
            return f"Cleared {removed} cache entries for tool '{shown_tool}'."

    # Unfiltered "clear all": flush each enabled cache independently.
    parts: list[str] = []
    if proxy_cache is not None:
        parts.append(f"{proxy_cache.clear()} response-cache")
    if engine is not None:
        parts.append(f"{engine.clear_cache()} surfacing-cache")
    if not parts:
        return (
            "No caches enabled (response cache and surfacing are both not enabled). "
            "Set proxy.cache.enabled = true and/or surfacing.enabled = true in stm_proxy.json."
        )
    return "Cleared all caches: " + ", ".join(parts) + " entries."


# ---------------------------------------------------------------------------
# Tool: stm_proxy_health
# ---------------------------------------------------------------------------

# Shared by the surfacing breaker line and the per-upstream breaker lines
# (#608) so both render identical state labels.
_CB_STATE_LABELS = {
    "open": "open (failing)",
    "half-open": "half-open (probe eligible)",
    "closed": "closed (healthy)",
}


@_obs_action
async def stm_proxy_health(
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Check upstream server connectivity and proxy health status."""
    app = _get_ctx(ctx)
    pm = app.proxy_manager

    bootstrap_lines = _surfacing_bootstrap_lines(app)

    # NB: the observability-tools discoverability hint (#613) is intentionally
    # NOT emitted here. This function is reachable over MCP only as the
    # ``proxy_health`` action of the flag-gated ``stm_admin`` tool, so in the only
    # state where the hint applies (flag off) an MCP client cannot reach it; with the flag on there
    # is nothing to hint. The reachable operator surface is ``mms health`` (a
    # CLI command, always available), which carries the hint instead.
    # OTLP export state belongs in BOTH branches: it is independent of the
    # proxy block, so a control-only server with export enabled must still
    # show it here rather than appearing to have no telemetry at all.
    otlp_lines = _otlp_health_lines()

    # A broken config file is the likeliest cause of the "No upstream
    # servers configured." symptom below — lead with it in both branches. The
    # line is built last: a config read in a branch (the tool-graph status
    # reads the live config) can adopt a repaired file, and the line must
    # describe the state after it.
    health = pm.get_upstream_health()
    if not health:
        head = "No upstream servers configured."
        return "\n".join([*_proxy_config_warning(app), head, *bootstrap_lines, *otlp_lines])

    lines = ["Upstream Server Health", "====================="]
    for name, info in health.items():
        status = "connected" if info["connected"] else "DISCONNECTED"
        # "Discovered" stays the whole listing; the tools the grammar check
        # refused (#1090) are part of it and get their own line, by count only.
        nonconforming = info.get("nonconforming_tools", 0)
        lines.append(
            f"  {name}: {status} ({info['tools'] + nonconforming} tools discovered, "
            f"{info['advertised_tools']} advertised)"
        )
        if nonconforming:
            lines.append(
                f"      {nonconforming} tool(s) not proxied: name outside the MCP tool-name grammar"
            )
        # A startup-failed upstream (#580) carries the connect error so the
        # DISCONNECTED status is actionable, not just visible.
        error = info.get("error")
        if error:
            lines.append(f"      startup connect failed: {error}")
        # Per-upstream circuit breaker (#608). Key absent = breaker disabled
        # (circuit_max_failures=0) or startup-failed server (no connection) —
        # render nothing rather than a misleading "closed (healthy)".
        circuit_state = info.get("circuit_state")
        if circuit_state is not None:
            cb_label = _CB_STATE_LABELS.get(circuit_state, circuit_state)
            reset_in = info.get("circuit_reset_in")
            suffix = f", retry in ~{reset_in:.0f}s" if reset_in is not None else ""
            lines.append(f"      circuit breaker: {cb_label}{suffix}")

    surfacing = app.surfacing_engine
    if surfacing is not None:
        cb = surfacing._circuit_breaker
        # Render all three states from the pure ``cb.state`` (#600), not just
        # the open/closed split off ``is_open``: once the reset window elapses
        # an open breaker reads as ``half-open`` with ``is_open == False``, so
        # an ``is_open``-only check would report ``closed (healthy)`` before any
        # probe has actually succeeded — hiding a still-degraded dependency.
        cb_state = _CB_STATE_LABELS.get(cb.state, cb.state)
        lines.append(f"\nSurfacing circuit breaker: {cb_state}")

    lines.extend(_toolgraph_health_lines(pm.get_toolgraph_status()))

    lines.extend(bootstrap_lines)
    lines.extend(otlp_lines)
    return "\n".join([*_proxy_config_warning(app), *lines])


def _proxy_config_warning(app: STMContext) -> list[str]:
    """The startup config load error, as facts about startup (#611, #1691).

    Nothing here says where the running settings came from: the startup
    config may hold file values even though the file's full load failed
    (#835), and a valid file adopted since replaces only what is re-read on
    reload — settings read only at startup keep their startup values.
    """
    error = app.proxy_config_error
    if not error:
        return []
    if app.proxy_manager.config_file_reloaded:
        return [
            "WARNING: proxy config file could not be loaded at startup; "
            "a valid file has been loaded since, but settings read only at startup "
            f"keep their startup values: {error}"
        ]
    return [
        "WARNING: proxy config file could not be loaded at startup, "
        f"and no valid file has been loaded since: {error}"
    ]


def _toolgraph_health_lines(status: dict | None) -> list[str]:
    """Render the external tool-graph eligibility provider status (#465).

    Empty when the provider is disabled. When enabled, the line makes a
    DEGRADED or withhold-all posture loud so an operator never mistakes a
    skipped external rule family for active enforcement.
    """
    if status is None:
        return []
    lines = ["", "Tool-graph eligibility provider", "=============================="]
    if status["withholding_all"]:
        lines.append(
            f"  WITHHOLDING ALL tools — consult failed ({status['withholding_all']}), "
            "knob is 'closed'"
        )
    elif status["degraded"] and status.get("using_last_known_good"):
        lines.append(
            f"  DEGRADED — bundle reload failed ({status['degraded_reason']}); "
            "last-known-good policy remains active"
        )
    elif status["degraded"]:
        lines.append(
            f"  DEGRADED — external enforcement NOT active ({status['degraded_reason']}); "
            "advertising per STM-native rules only"
        )
    elif status["graph_generation"] is None:
        # Enabled, no failure, but no usable generation → the consult was
        # skipped (no upstream tools discovered — a tool refused by the
        # grammar check of #1090 is not one). Not "active" enforcement.
        lines.append("  enabled, not consulted (no grammar-conforming upstream tools discovered)")
    else:
        cache_note = ", from cache" if status.get("from_cache") else ""
        source_note = ", portable bundle" if status.get("source") == "bundle" else ""
        line = (
            f"  active (graph generation {status['graph_generation']}{cache_note}{source_note}, "
            f"{status['external_reject_count']} tool(s) rejected by the graph"
        )
        risk_count = status.get("risk_penalty_count", 0)
        if risk_count:
            line += f"; {risk_count} carry a graph risk penalty"
        facts_count = status.get("graph_facts_count", 0)
        if facts_count:
            line += f"; {facts_count} with recorded graph facts"
        lines.append(line + ")")
        if status.get("source") == "bundle":
            lines.append(
                f"  graph instance: {status.get('graph_instance_id')}; "
                f"bundle digest: {status.get('bundle_digest')}"
            )
            lines.append(f"  review would-block calls: {status.get('would_block_calls', 0)}")
    if not status["withholding_all"]:
        # Also render under review-mode DEGRADED: the last-known-good snapshot
        # is still enforcing and still rebinds against a changing catalog, so
        # an all-bind failure there is live, not history. Fail-closed is the one
        # state to skip — nothing is withheld for a binding reason (the manager
        # clears the diagnosis when that supersedes binding, so this is belt and
        # braces).
        lines.extend(_toolgraph_bind_failure_lines(status))
    return lines


# Cause → the one thing an operator should go check. A catalog-wide bind
# failure is almost never N independent problems; naming the likely single
# cause is the whole point of surfacing this at all.
_BIND_FAILURE_HINTS: dict[str, str] = {
    "unmapped": (
        "the bundle maps none of them — check that toolgraph.server_name_map "
        "matches the server names Toolgraph crawled"
    ),
    "drifted": (
        "every contract digest disagrees — the bundle is likely built from a "
        "stale catalog, or its producer's digest algorithm no longer matches "
        "this STM version"
    ),
    "mixed": (
        "none of them bind — check toolgraph.server_name_map and republish the "
        "bundle from the current catalog"
    ),
}


def _toolgraph_bind_failure_lines(status: dict) -> list[str]:
    """Name the likely cause when policy binding rejected the WHOLE catalog.

    Without this the posture reads as ordinary enforcement: under ``strict``
    every tool is withheld, and ``external_reject_count`` alone cannot tell a
    mass misconfiguration from a catalog of deliberate denials.
    """
    cause = status.get("all_bind_failure")
    if not cause:
        return []
    stats = status.get("bind_stats") or {}
    total = stats.get("catalog_total", 0)
    hint = _BIND_FAILURE_HINTS.get(cause, "check toolgraph.server_name_map and the bundle")
    lines = [f"  ALL {total} live tool(s) failed to bind: {hint}"]
    if cause == "mixed":
        lines.append(
            f"  ({stats.get('stm_unmapped', 0)} unmapped, {stats.get('stm_drifted', 0)} drifted)"
        )
    return lines


def _otlp_health_lines() -> list[str]:
    """Render the OTLP exporter's counters, or nothing when export is off.

    ``export_failures`` counts failed export attempts, not lost spans — the
    batch processor's own queue-overflow drops are logged by the SDK and are
    deliberately not folded in here.
    """
    try:
        from memtomem_stm.observability.otlp import get_otlp

        emitter = get_otlp()
        if emitter is None:
            return []
        counters = emitter.snapshot()
    except Exception:
        return []
    return [
        "",
        "OTLP Span Export",
        "================",
        f"  spans: {counters['spans_started']} started, {counters['spans_ended']} ended",
        f"  export failures: {counters['export_failures']}",
        f"  attributes redacted: {counters['attributes_redacted']}",
        f"  logs redacted: {counters['logs_redacted']}",
        f"  shutdown flush timeouts: {counters['shutdown_flush_timeout']}",
    ]


def _surfacing_bootstrap_lines(app: STMContext) -> list[str]:
    # Mirrors mms health's bootstrap section: lets agents see surfacing
    # readiness via MCP without shelling out to the CLI.
    surfacing_cfg = app.config.surfacing
    if not surfacing_cfg.enabled:
        return []

    lines = ["", "Surfacing Bootstrap", "==================="]
    # app_lifespan skips the entire surfacing init block when
    # proxy.enabled=false (the default control-only mode), so a None
    # tracker there is expected — not a runtime failure.
    if not app.config.proxy.enabled:
        lines.append("  feedback tracking: inactive (proxy disabled)")
        return lines

    tracker = app.feedback_tracker
    if tracker is None:
        if surfacing_cfg.feedback_enabled:
            lines.append("  feedback tracking: enabled in config — runtime init failed")
        else:
            lines.append("  feedback tracking: disabled")
        return lines

    lines.append("  feedback tracking: enabled")
    try:
        db = tracker.bootstrap_status()
    except Exception as exc:
        # The reader reports path and SQLite failures itself; this keeps
        # anything else to one line of the report, as ``mms health`` does,
        # instead of failing the whole tool call (#1092).
        lines.append(f"  feedback tables: error — {exception_summary(exc)}")
        return lines
    lines.append(f"  feedback db: {db['path']}")
    if db.get("error"):
        lines.append(f"  feedback tables: error — {db['error']}")
    elif not db.get("exists"):
        lines.append("  feedback tables: missing (DB has not been created)")
    elif db.get("initialized"):
        lines.append("  feedback tables: ready")
    else:
        missing = ", ".join(str(t) for t in db.get("missing_tables", []))
        lines.append(
            f"  feedback tables: missing ({missing}) — surfacing has not initialized this DB"
        )
    return lines


# ---------------------------------------------------------------------------
# Tool: stm_memory_propose (opt-in, review-first)
# ---------------------------------------------------------------------------


def _escape_within(value: str, limit: int) -> str | None:
    """``value`` with lone surrogates escaped, or ``None`` if it exceeds ``limit``.

    Every client string reaching ``stm_memory_propose`` needs escaping before
    it is used at all: a lone surrogate is unencodable, and the digest's
    ``.encode()`` and the SDK's serialization of the outbound ``mem_do`` params
    both refuse one.

    The limit is authoritative on the ESCAPED form, which is the only
    denomination that holds on both routes. In daemon mode these same three
    limits are re-applied by ``daemon/server.py`` to what we actually send, and
    its rejection is an opaque ``status="invalid"`` that reaches the client as
    ``candidate_submit_failed``. Measuring the pre-escape form would accept
    here what the far side refuses, so a value near the limit would be
    delivered or not depending on the transport.

    Hence the two checks. The raw one is not a duplicate: escaping expands a
    code unit to six characters and so can only ever lengthen a string, which
    makes an already-oversized input refusable before the scan-and-expand runs
    rather than after allocating up to six times its size. It therefore refuses
    exactly what the second check would have, only sooner (#777).
    """
    if len(value) > limit:
        return None
    escaped = escape_lone_surrogates(value)
    return None if len(escaped) > limit else escaped


@_formation_tool
async def stm_memory_propose(
    content: str,
    source_ref: str = "",
    idempotency_key: str = "",
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Submit a pending memory candidate to a compatible memtomem core.

    This never writes durable memory. Review the returned candidate with the
    core's ``mm review`` or candidate-review MCP action; only core-side
    approval may promote it to long-term or Pinned Context.
    """

    def response(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False)

    app = _get_ctx(ctx)
    cfg = app.config.formation
    if not cfg.enabled:
        return response({"ok": False, "reason": "formation_disabled"})
    stripped = content.strip()
    if not stripped:
        return response({"ok": False, "reason": "content_empty"})
    body = _escape_within(stripped, cfg.max_content_chars)
    if body is None:
        return response(
            {
                "ok": False,
                "reason": "content_too_large",
                "max_content_chars": cfg.max_content_chars,
            }
        )
    ref = _escape_within(source_ref.strip(), 512)
    if ref is None:
        return response({"ok": False, "reason": "source_ref_too_large"})
    key = _escape_within(idempotency_key.strip(), 256)
    if key is None:
        return response({"ok": False, "reason": "idempotency_key_too_large"})
    key = key or hashlib.sha256(f"memtomem-stm\0{ref}\0{body}".encode()).hexdigest()
    if app.surfacing_engine is None:
        return response({"ok": False, "reason": "ltm_unavailable"})
    try:
        result = await app.surfacing_engine.propose_candidate(
            body,
            source="memtomem-stm",
            source_ref=ref,
            idempotency_key=key,
        )
    except Exception:
        logger.warning("Review-first candidate submission failed", exc_info=True)
        return response({"ok": False, "reason": "candidate_submit_failed"})
    if result is None:
        return response({"ok": False, "reason": "formation_unsupported"})
    allowed = {"candidate_id", "status", "created_at", "duplicate", "review_hint"}
    payload = {key: value for key, value in result.items() if key in allowed}
    payload.setdefault("ok", True)
    payload.setdefault("status", "pending")
    payload.setdefault("review_hint", "Run `mm review list` and approve or reject the candidate.")
    return response(payload)


# ---------------------------------------------------------------------------
# Tool: stm_surfacing_feedback
# ---------------------------------------------------------------------------


@mcp.tool()
async def stm_surfacing_feedback(
    surfacing_id: str,
    rating: str | None = None,
    memory_id: str | None = None,
    ratings: list[dict] | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Provide feedback on proactively surfaced memories.

    This helps improve future surfacing relevance via auto-tuning.

    Args:
        surfacing_id: The surfacing ID shown in the memory section.
        rating: One of 'helpful', 'partially_helpful', 'not_relevant',
            'already_known' (legacy single-rating path).
            ``partially_helpful`` is neutral — useful context but not
            directly used; it counts toward the auto-tune denominator
            but contributes to neither the raise nor the lower band.
        memory_id: Optional specific memory chunk ID for the legacy path.
        ratings: Batched per-memory ratings — a list of objects shaped
            ``{"memory_id": str, "rating": str}`` (additional keys are
            ignored). Mutually exclusive with the legacy ``rating`` /
            ``memory_id`` fields. The engine fan-outs internally to the
            same record / invalidation / boost routines as the
            single-call path; a ``helpful`` boost across multiple
            entries collapses to one ``increment_access`` call per
            surfacing event.
    """
    legacy_set = rating is not None or memory_id is not None
    batched_set = ratings is not None
    if legacy_set and batched_set:
        return (
            "Error: cannot mix legacy (`rating`/`memory_id`) and batched (`ratings`) "
            "feedback fields in one call — pick one shape."
        )
    if not legacy_set and not batched_set:
        return "Error: either `rating` or `ratings` is required."

    app = _get_ctx(ctx)
    with traced(
        "stm_surfacing_feedback",
        metadata={
            "surfacing_id": surfacing_id,
            "rating": rating,
            "memory_id": memory_id,
            "ratings_count": len(ratings) if ratings is not None else None,
        },
    ):
        # Route through SurfacingEngine to trigger access boost for helpful feedback
        if app.surfacing_engine is not None:
            if ratings is not None:
                return await app.surfacing_engine.handle_feedback_batch(surfacing_id, ratings)
            # Legacy single-memory path requires a rating — the param is
            # optional only to admit the batched ``ratings`` shape. Reject a
            # ``memory_id``-only call so ``None`` never reaches the callee's
            # ``rating: str`` (this also narrows ``rating`` for the type check).
            if rating is None:
                return "Error: `rating` is required for single-memory feedback."
            return await app.surfacing_engine.handle_feedback(surfacing_id, rating, memory_id)
        if app.feedback_tracker is None:
            return "Feedback tracking is not enabled."
        if ratings is not None:
            return await _record_batched_via_tracker(app.feedback_tracker, surfacing_id, ratings)
        if rating is None:
            return "Error: `rating` is required for single-memory feedback."
        # Off-loop like every other feedback-store write (#996): this DB is
        # shared with the proxy's own stores and other processes, so an insert
        # that has to wait one of them out must not stall the server. Shielded
        # and bounded for the same reasons the engine path is — a client that
        # hangs up must not drop a rating already on its way to the store.
        try:
            return await await_store_write(
                app.feedback_tracker.record_feedback, surfacing_id, rating, memory_id
            )
        except StoreWriteQueueFull:
            return FEEDBACK_STORE_UNAVAILABLE
        except asyncio.TimeoutError:
            return FEEDBACK_STORE_BUSY


async def _record_batched_via_tracker(
    tracker: Any,
    surfacing_id: str,
    ratings: list[dict],
) -> str:
    """Fallback fan-out when the engine is unavailable but the tracker is.

    Mirrors :meth:`SurfacingEngine.handle_feedback_batch` minus the cache
    invalidation and access-boost side effects (the engine owns those).
    Used by the proxy-disabled / engine-absent path so the batched MCP
    surface still records rows for operators running in tracker-only mode.
    """
    if not ratings:
        return "Error: `ratings` must contain at least one entry."

    # Two-pass to match SurfacingEngine.handle_feedback_batch fail-fast
    # semantics: parse + shape-validate every entry up-front so a bad
    # entry mid-batch does not leave earlier ``record_feedback`` rows
    # committed. The engine path does this via its own ``parsed`` list;
    # an earlier inline-validate-then-record loop here silently diverged
    # and let a malformed batch persist its prefix.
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
        parsed.append((mid, rat))

    try:
        results = await await_store_write(record_feedback_batch, tracker, surfacing_id, parsed)
    except StoreWriteQueueFull:
        return FEEDBACK_STORE_UNAVAILABLE
    except asyncio.TimeoutError:
        return FEEDBACK_STORE_BUSY
    recorded = 0
    errors: list[str] = []
    for i, (mid, rat) in enumerate(parsed):
        result = results[i]
        if isinstance(result, str) and result.startswith("Error"):
            errors.append(f"ratings[{i}]: {result}")
        else:
            recorded += 1
    summary = f"Feedback recorded: {recorded}/{len(parsed)} entries"
    if errors:
        summary += " — " + "; ".join(errors)
    return summary


# ---------------------------------------------------------------------------
# Tool: stm_surfacing_stats
# ---------------------------------------------------------------------------


@_obs_action
async def stm_surfacing_stats(
    tool: str | None = None,
    since: str | None = None,
    limit: int = 10,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Show proactive surfacing statistics and feedback ratings.

    Mirrors ``stm_compression_stats`` in spirit: aggregates
    ``surfacing_events`` and ``surfacing_feedback`` from
    ``~/.memtomem/stm_feedback.db`` so agents and operators can self-observe
    what STM surfaced and how it was rated without writing SQL.

    Args:
        tool:  Optional filter by upstream tool name.
        since: Optional ISO-8601 timestamp (e.g. ``2026-04-20T00:00:00``) —
               restricts to events whose ``created_at`` is >= this moment.
        limit: Tail size for the ``Recent`` section (default 10, 0 hides).
    """
    try:
        require_utf8_identifier(tool, "tool")
    except ValueError as exc:
        return f"Error: {exc}"

    app = _get_ctx(ctx)
    if app.feedback_tracker is None:
        return "Feedback tracking is not enabled."

    since_ts: float | None = None
    if since:
        try:
            since_ts = datetime.fromisoformat(since).timestamp()
        except ValueError:
            return f"Error: invalid 'since' timestamp: {since!r} (expected ISO-8601)"

    with traced(
        "stm_surfacing_stats",
        metadata={"tool": tool, "since": since, "limit": limit},
    ):
        # Off the event loop: the opportunity aggregate scans every retained
        # row (about 0.4 s per million, measured), and a proxy blocked here
        # stalls every other tool call. A plain thread, not the store-write
        # worker, so a slow read never queues ahead of a delivery's awaited
        # event write; the store's read connection has its own lock.
        stats = await asyncio.to_thread(
            app.feedback_tracker.get_stats, tool=tool, since=since_ts, limit=limit
        )

        # Taken once, up front: the verdict line at the top and the skip /
        # outcome / cache sections at the bottom must describe the same
        # counters. Two snapshot() calls could straddle a concurrent
        # surfacing and render a verdict the sections below contradict.
        obs_snapshot: dict | None = None
        if app.surfacing_engine is not None and app.surfacing_engine.observability is not None:
            candidate = app.surfacing_engine.observability.snapshot()
            if candidate["any_call"]:
                obs_snapshot = candidate

        lines = [
            "Surfacing Stats",
            "===============",
        ]

        # Top-line verdict (#363): the operator's first question is "is
        # surfacing healthy?", which was previously buried under 50+ lines of
        # raw counters. Suppressed with the rest of the in-memory sections when
        # surfacing has never been invoked, keeping the zero-traffic output
        # byte-for-byte.
        if obs_snapshot is not None:
            verdict = _surfacing_verdict_line(obs_snapshot, tool_filter=tool)
            if verdict is not None:
                lines.append(verdict)

        lines += [
            f"Events total:    {stats['events_total']}",
            f"Distinct tools:  {stats['distinct_tools']}",
            f"Total feedback:  {stats['total_feedback']}",
        ]

        # Holdout (trial opt-in): withheld events are left out of every count
        # above. ``holdout_unrecorded`` counts drawn calls whose event row is
        # known lost — this process only, a lower bound, and untimestamped,
        # so a ``since`` window or a ``tool`` filter leaves it out. Both zero
        # → no line, keeping the default output unchanged.
        withheld_total = int(stats.get("withheld_total") or 0)
        if withheld_total:
            lines.append(f"Withheld:        {withheld_total} (holdout, not counted above)")
        if obs_snapshot is not None and since_ts is None and tool is None:
            unrecorded = obs_snapshot.get("holdout_unrecorded") or {}
            if any(unrecorded.values()):
                lines.append(
                    "Holdout unrecorded (this process): "
                    + ", ".join(f"{arm} {unrecorded[arm]}" for arm in sorted(unrecorded))
                )

        # Opportunities: calls that entered surfacing, surfaced or not. The
        # stored count is durable (every process writing this DB); the
        # sampled-out count is this process's only, so it is labelled as such,
        # and carries no timestamps, so a ``since`` window leaves it out.
        # Both absent → no line, keeping the zero-traffic output unchanged.
        opportunities_total = int(stats.get("opportunities_total") or 0)
        sampled_out = 0
        if obs_snapshot is not None and since_ts is None:
            sampled_out = int(
                (obs_snapshot.get("opportunities_sampled_out") or {}).get(
                    tool if tool is not None else "__total__", 0
                )
            )
        if opportunities_total or sampled_out:
            line = f"Opportunities:   {opportunities_total} stored"
            if sampled_out:
                line += f" (+{sampled_out} sampled out, this process)"
            lines.append(line)
            decisions = stats.get("opportunity_decisions") or {}
            if decisions:
                ranked = sorted(decisions.items(), key=lambda kv: (-kv[1], kv[0]))
                lines.append("  by decision:   " + ", ".join(f"{k} {v}" for k, v in ranked))

        dr = stats["date_range"]
        if dr["first"] is not None and dr["last"] is not None:
            first_iso = datetime.fromtimestamp(dr["first"]).isoformat(timespec="seconds")
            last_iso = datetime.fromtimestamp(dr["last"]).isoformat(timespec="seconds")
            lines.append(f"Date range:      {first_iso} — {last_iso}")

        # #560 step 3: zero-variance tripwire. A flat score distribution
        # means the upstream score channel carries no ranking information
        # (e.g. the compact-format 2-decimal rounding artifact) — the
        # min_score filter degenerates to a step function and the
        # auto-tuner moves along a gradient that doesn't exist. Rendered
        # from the same filtered event set as the counts above, so a
        # ``tool=`` / ``since=`` window warns about exactly the rows it
        # shows. ``.get`` guards older/mocked stats dicts without the key.
        sd = stats.get("score_distribution") or {}
        if (
            sd.get("count", 0) >= _FLAT_SCORE_WARNING_MIN_SAMPLES
            and sd.get("min") is not None
            and sd["min"] == sd["max"]
        ):
            lines.append(
                f"\nWARNING: zero score variance — all {sd['count']} recorded "
                f"scores in this window equal {sd['min']:.4f}. The upstream "
                "relevance score carries no ranking information here, so "
                "min_score filtering and auto-tune have no signal to act on. "
                "Check the LTM search path / result_format (#560)."
            )

        # #1781: per-scale event counts for the same filtered window. "unknown"
        # buckets rows the core did not label (pre-#1781 cores, compose bundles,
        # legacy rows), so the counts sum to events_total. A mix of scales in
        # one window flags an LTM whose scale shifted mid-window — the exact
        # miscalibration the score_scale_mismatch diagnostic is about. ``.get``
        # guards older/mocked stats dicts without the key.
        ssd = stats.get("score_scale_distribution") or {}
        if ssd:
            rendered = ", ".join(f"{label} {count}" for label, count in sorted(ssd.items()))
            lines.append(f"Score scales:    {rendered}")

        # Min score block — show the default, whether auto-tune is on, and any
        # per-tool adjustments AutoTuner has made this process. Surfaced before
        # the per-tool breakdown so the reader can interpret the breakdown's
        # "feedback N (negative R%)" against the auto-tune readiness threshold.
        # When ``tool=`` is set we restrict the per-tool sublists to that tool
        # only — otherwise the lists would contradict the trailing
        # "(filtered by tool: ...)" marker by leaking unrelated thresholds.
        min_samples_required = 0
        adjusted_scores: dict[str, float] = {}
        overrides: dict[str, float] = {}
        auto_tune_active = False
        # Readiness must be computed against the same unfiltered sample set
        # AutoTuner sees — a ``since=`` window would otherwise under-report
        # eligibility for a tool with enough historical samples but only a
        # handful of recent events. Falls back to the row's filtered fb only
        # when the unfiltered counts aren't available (e.g. tracker missing).
        # ``readiness_total_fb`` mirrors the global pool AutoTuner consults
        # via the documented cold-start fallback: a tool with too few of
        # its own samples still becomes eligible once total feedback across
        # all tools reaches ``min_samples`` (feedback.py::maybe_adjust).
        readiness_counts: dict[str, int] = {}
        if app.feedback_tracker is not None:
            try:
                readiness_counts = app.feedback_tracker.store.get_per_tool_feedback_counts()
            except Exception:
                readiness_counts = {}
        readiness_total_fb = sum(readiness_counts.values())
        if app.surfacing_engine is not None:
            snap = app.surfacing_engine.get_min_score_snapshot()
            adjusted_scores = snap["adjusted"]
            overrides = snap.get("overrides", {})
            min_samples_required = snap["auto_tune_min_samples"]
            auto_tune_active = snap["auto_tune_enabled"]
            auto_state = "on" if auto_tune_active else "off"
            lines.append(
                f"\nMin score:       {snap['default']:.3f} "
                f"(auto-tune {auto_state}, min {min_samples_required} samples)"
            )
            scale_info = snap.get("score_scale") or {}
            last_reported = scale_info.get("last_reported")
            if last_reported:
                # Core's text is shown only as a label STM knows; the reranker
                # model ID has no known set, so only its presence (#1090).
                shown_scale = render_score_scale(last_reported)
                reranker_note = "; reranker reported" if scale_info.get("reranker") else ""
                gate_note = (
                    "; min_score filter suspended for unpinned tools"
                    if scale_info.get("filter_suspended")
                    else ""
                )
                lines.append(
                    f"Score scale:     {shown_scale} (core-reported{reranker_note}{gate_note})"
                )
            else:
                lines.append("Score scale:     unknown (core did not report one)")
            visible_adjusted = (
                {t: s for t, s in adjusted_scores.items() if t == tool}
                if tool is not None
                else adjusted_scores
            )
            visible_overrides = (
                {t: s for t, s in overrides.items() if t == tool} if tool is not None else overrides
            )
            if visible_adjusted:
                lines.append("  Per-tool adjustments:")
                for t, s in sorted(visible_adjusted.items()):
                    lines.append(f"    {t}: {s:.3f}")
            if visible_overrides:
                lines.append("  Per-tool pinned (bypass auto-tune):")
                for t, s in sorted(visible_overrides.items()):
                    lines.append(f"    {t}: {s:.3f}")

        if stats["per_tool_breakdown"]:
            lines.append("\nBy tool:")
            for row in stats["per_tool_breakdown"]:
                fb = row.get("feedback_count", 0)
                neg = row.get("negative_count", row.get("not_relevant_count", 0))
                # Readiness annotations only render when auto-tune is actually
                # active and the tool isn't pinned via context_tools.<tool>.min_score.
                # A pinned override bypasses the tuner entirely (engine.py:458-460),
                # so any "ready" / "need N more" label would imply the tuner could
                # change a threshold the operator has explicitly fixed.
                detail_parts = [
                    f"{row['events']} events",
                    f"avg {row['avg_memory_count']} memories",
                ]
                if fb > 0:
                    ratio_pct = round(neg / fb * 100, 1)
                    detail_parts.append(f"feedback {fb} (negative {ratio_pct}%)")
                else:
                    detail_parts.append("feedback 0")
                tool_name = row["tool"]
                if tool_name in overrides:
                    detail_parts.append(f"pinned {overrides[tool_name]:.3f}")
                elif auto_tune_active and min_samples_required > 0:
                    # Check ``adjusted_scores`` first: AutoTuner has a documented
                    # cold-start fallback (feedback.py::maybe_adjust) that tunes a
                    # tool from the global feedback pool even when the tool's own
                    # feedback count is below ``min_samples``. So an "auto-tuned"
                    # row can have fb < min_samples — gating on fb first would
                    # contradict both the per-tool adjustment block and the
                    # effective threshold the engine actually used.
                    if tool_name in adjusted_scores:
                        detail_parts.append("auto-tuned")
                    else:
                        # AutoTuner is eligible when either the tool's own
                        # feedback or the global pool has hit ``min_samples``
                        # (cold-start fallback). Reporting only the per-tool
                        # gate would label a tool "need N more" even when the
                        # very next surfacing would tune it from the global
                        # pool with a ratio past one of the tuner's gates
                        # (negative above 0.6, or helpful above 0.8).
                        # Falls back to the windowed fb when the store didn't
                        # supply a count for this tool (closed/missing).
                        eligible_fb = readiness_counts.get(tool_name, fb)
                        if (
                            eligible_fb >= min_samples_required
                            or readiness_total_fb >= min_samples_required
                        ):
                            detail_parts.append("auto-tune ready")
                        else:
                            # Both per-tool and global-pool gaps surface so
                            # operators don't read the binding figure as their
                            # own tool's shortfall (#361). The global gap is
                            # always ≤ the per-tool gap (eligible_fb is a
                            # subset of readiness_total_fb), so the global
                            # number is the one the tuner is actually waiting
                            # on; the per-tool number tells operators what
                            # their tool itself would need without the
                            # cold-start fallback. When a single tool owns
                            # all the feedback the two gaps coincide, so the
                            # legacy single-number label is preserved to
                            # avoid redundant text.
                            global_gap = min_samples_required - readiness_total_fb
                            per_tool_gap = min_samples_required - eligible_fb
                            if per_tool_gap > global_gap:
                                detail_parts.append(
                                    f"need {global_gap} more (global pool) "
                                    f"or {per_tool_gap} more for this tool"
                                )
                            else:
                                detail_parts.append(f"need {global_gap} more for auto-tune")
                lines.append(f"  {tool_name}: {', '.join(detail_parts)}")

        if stats["rating_distribution"]:
            lines.append("\nRating distribution:")
            for rating, count in sorted(stats["rating_distribution"].items()):
                lines.append(f"  {rating}: {count}")

        if stats["total_feedback"] > 0:
            helpful = stats["rating_distribution"].get("helpful", 0)
            pct = round(helpful / stats["total_feedback"] * 100, 1)
            lines.append(f"\nHelpfulness: {pct}%")

        if stats["recent"]:
            lines.append("\nRecent:")
            # #352 part 3: when ``persist_query_text=False`` was active for
            # any of the recent rows, ``query_preview`` carries an opaque
            # ``hmac-sha256:<16-hex>`` ID (``sha256:<16-hex>`` on a pre-#1381
            # row) instead of the raw query text.
            # Surface a one-line legend so operators reading the output
            # don't mistake the digest for a malformed query. Data-driven
            # so the legend also appears for rows persisted before the
            # operator flipped the flag back to ``True``. The match is
            # ``fullmatch`` against the exact digest shape — a raw query
            # that starts with the prefix (e.g. a user-typed checksum
            # search) would be 80-char-clipped by the store but still
            # carry the literal prefix; prefix-only matching here would
            # misfire the legend on that row.
            if any(
                isinstance(row.get("query_preview"), str)
                and _HASHED_QUERY_PREVIEW_RE.fullmatch(row["query_preview"])
                for row in stats["recent"]
            ):
                lines.append(
                    "  (queries shown as hmac-sha256:<digest> — or sha256:<digest> on "
                    "older rows — for rows written under persist_query_text=false; "
                    "#352 part 3)"
                )
            for row in stats["recent"]:
                ts_iso = datetime.fromtimestamp(row["ts"]).isoformat(timespec="seconds")
                n_mem = len(row["memory_ids"])
                lines.append(f"  [{ts_iso}] {row['tool']}: {row['query_preview']}")
                lines.append(f"    memories: {n_mem}")

        # Skip-reason / outcome / cache aggregates (in-memory, since process
        # start). Appended after the existing DB-backed stats so callers that
        # script against the legacy shape see a strict superset. Suppressed
        # entirely when surfacing has not been invoked, preserving the
        # zero-traffic output byte-for-byte.
        if obs_snapshot is not None:
            lines.extend(_format_observability_sections(obs_snapshot, tool_filter=tool))

        if tool:
            lines.append(f"\n(filtered by tool: {tool})")
        if since:
            lines.append(f"(since: {since})")

        return "\n".join(lines)


def _ordered_tool_keys(per_tool: dict) -> list[str]:
    """Pin ``__total__`` first regardless of ASCII order.

    ``sorted()`` would put ``__total__`` first only because ``_`` (0x5F)
    sorts before lowercase letters (0x61+). A PascalCase tool name would
    sort under ``A`` (0x41) and bury the aggregate row mid-list. Pinning
    the total explicitly removes the dependency on naming convention.
    """
    keys = sorted(t for t in per_tool if t != "__total__")
    if "__total__" in per_tool:
        keys.insert(0, "__total__")
    return keys


def _split_skip_reasons_by_category(
    skip_reasons: dict[str, dict[str, int]],
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """Partition per-tool skip-reason counts by healthy / fault category.

    Returns ``(healthy_view, fault_view)``. Tools with no reasons in a
    given category are omitted from that view so empty per-tool sublists
    don't render. Unclassified reasons are silently dropped on the
    assumption that ``test_skip_reason_categorization_is_exhaustive``
    catches missing classifications at CI time — a new ``SkipReason``
    enum value without a category would otherwise vanish from the
    rendered output instead of failing loudly. See observability.py
    for the categorization rationale (#362).
    """
    healthy_view: dict[str, dict[str, int]] = {}
    fault_view: dict[str, dict[str, int]] = {}
    for tool_name, reasons in skip_reasons.items():
        h = {r: c for r, c in reasons.items() if r in HEALTHY_SKIP_REASONS}
        f = {r: c for r, c in reasons.items() if r in FAULT_SKIP_REASONS}
        if h:
            healthy_view[tool_name] = h
        if f:
            fault_view[tool_name] = f
    return healthy_view, fault_view


def _surfacing_verdict_line(snapshot: dict, *, tool_filter: str | None) -> str | None:
    """Render the top-line health verdict for ``stm_surfacing_stats`` (#363).

    Summarizes the same in-memory counters as the Healthy/Fault skip sections
    below it, so the verdict is additive on top of the #362 partition rather
    than a replacement for it: the word answers "is surfacing healthy?" at a
    glance, the sections answer "why not?".

    Scope is one process since start — the counters are
    ``SurfacingObservability``'s, not the durable ``surfacing_faults`` table —
    so the label says so rather than implying a deployment-wide all-clear.
    ``mms stats`` renders the 7-UTC-day persisted fault view.

    The denominator counts only attempts that reached the LTM (see
    ``observability.py`` for the three category sets and why pre-LTM gate skips
    are excluded from both sides). Returns ``None`` when a ``tool=`` filter
    names a tool with no recorded counters — a verdict computed from an empty
    slice would render ``insufficient data`` for a tool the process has simply
    never surfaced for, which reads as a health signal rather than an absence.
    """
    key = tool_filter if tool_filter is not None else "__total__"
    skips: dict[str, int] = snapshot["skip_reasons"].get(key) or {}
    outcomes: dict[str, int] = snapshot["outcomes"].get(key) or {}
    if not skips and not outcomes:
        return None

    fault_counts: dict[str, int] = {
        name: count
        for name, count in list(skips.items()) + list(outcomes.items())
        if name in FAULT_SKIP_REASONS or name in FAULT_OUTCOMES
    }
    faults = sum(fault_counts.values())
    completed = sum(
        count
        for name, count in list(skips.items()) + list(outcomes.items())
        if name in COMPLETED_OUTCOMES or name in SEARCH_COMPLETED_SKIP_REASONS
    )
    attempts = faults + completed

    prefix = "Verdict (this process, since start):"
    if attempts < _VERDICT_MIN_ATTEMPTS:
        return (
            f"{prefix} insufficient data — {attempts} LTM attempts (need {_VERDICT_MIN_ATTEMPTS})"
        )

    ratio = faults / attempts
    if ratio >= _VERDICT_FAULTY_RATIO:
        word = "FAULTY"
    elif ratio >= _VERDICT_DEGRADED_RATIO:
        word = "DEGRADED"
    else:
        word = "HEALTHY"

    line = f"{prefix} {word} — {faults} of {attempts} LTM attempts faulted ({ratio * 100:.1f}%)"
    if fault_counts:
        # Same descending-count, name-tiebreak ordering the skip sections use,
        # so the named reason matches the first row an operator reads below.
        top_name, top_count = sorted(fault_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        line += f"; top fault: {top_name} {top_count}"
    return line


def _format_observability_sections(snapshot: dict, *, tool_filter: str | None) -> list[str]:
    """Render the skip-reason / outcome / cache sections for stm_surfacing_stats.

    Skip reasons are split into two subsections — healthy (gate / threshold
    / no-results) and fault (LTM / circuit) — so 1000 ``gate_cooldown`` and
    1000 ``ltm_unavailable`` don't render identically (#362). Returns a list
    of lines starting with a blank separator. When ``tool_filter`` is set,
    per-tool dicts are restricted to that tool plus the ``__total__``
    aggregate so the operator can compare a single tool's counters against
    the total without re-running the call.
    """
    skip_reasons: dict[str, dict[str, int]] = snapshot["skip_reasons"]
    outcomes: dict[str, dict[str, int]] = snapshot["outcomes"]
    cache: dict[str, int] = snapshot["cache"]

    if tool_filter is not None:
        skip_reasons = {
            t: r for t, r in skip_reasons.items() if t == tool_filter or t == "__total__"
        }
        outcomes = {t: o for t, o in outcomes.items() if t == tool_filter or t == "__total__"}

    lines: list[str] = []

    healthy_skips, fault_skips = _split_skip_reasons_by_category(skip_reasons)

    if healthy_skips:
        lines.append("\nHealthy skips — gate / threshold / no-results (since process start):")
        for tool_name in _ordered_tool_keys(healthy_skips):
            reasons = healthy_skips[tool_name]
            lines.append(f"  {tool_name}:")
            for reason, count in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0])):
                lines.append(f"    {reason}: {count}")

    if fault_skips:
        lines.append("\nFault skips — LTM / circuit (since process start):")
        for tool_name in _ordered_tool_keys(fault_skips):
            reasons = fault_skips[tool_name]
            lines.append(f"  {tool_name}:")
            for reason, count in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0])):
                lines.append(f"    {reason}: {count}")

    if outcomes:
        lines.append("\nOutcomes (since process start):")
        for tool_name in _ordered_tool_keys(outcomes):
            tool_outcomes = outcomes[tool_name]
            if not tool_outcomes:
                continue
            lines.append(f"  {tool_name}:")
            for outcome, count in sorted(tool_outcomes.items(), key=lambda kv: (-kv[1], kv[0])):
                lines.append(f"    {outcome}: {count}")

    hits = cache.get("hit", 0)
    misses = cache.get("miss", 0)
    total = hits + misses
    if total > 0:
        ratio = round(hits / total * 100, 1)
        lines.append(
            f"\nCache (since process start): hits {hits}, misses {misses}, hit ratio {ratio}%"
        )

    return lines


# ---------------------------------------------------------------------------
# Tool: stm_selection_stats
# ---------------------------------------------------------------------------


@_obs_action
async def stm_selection_stats(
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Show tool-selection telemetry recorded by the proxy (#467).

    Surfaces the selection/execution log the proxy writes when
    ``proxy.selection_telemetry.enabled`` is set — the substrate for
    offline replay/eval (#468). Two views:

    - **Live counters** — this process's write-path counters (events
      written / sampled out / redaction drops / write errors), reset at
      restart.
    - **Persisted aggregate** — read back off the active JSONL log: event
      counts, selections by ranker version (the #468 cohort split), by
      server and tool, execution ok/error + latency percentiles, and the
      reject-reason tally (#465 withholds and #908 declines).

    Takes no arguments. Rotated backups are noted but not parsed (the
    active log only).
    """
    app = _get_ctx(ctx)
    pm = app.proxy_manager
    if pm is None:
        return "Proxy is not enabled."
    sink = pm.selection_log
    if sink is None:
        return (
            "Selection telemetry is disabled "
            "(set proxy.selection_telemetry.enabled = true to record it)."
        )

    with traced("stm_selection_stats"):
        # Up to ~0.2 s at the 50 MB rotation cap, so it runs off the loop
        # (#1152). It reads only the file, never a shared store, so a worker
        # that outlives a cancelled call has nothing teardown can close
        # under it.
        agg = await asyncio.to_thread(_aggregate_selection_log_unrotated, sink.path)
        if agg is None:
            # The rotation lock was not taken (held by another reader, or not
            # creatable). Read on the loop, as before #1152: this process's
            # writer cannot rotate in the middle of that.
            agg = aggregate_selection_log(sink.path)
        live = sink.snapshot()
        # An empty disk log with no live activity is genuinely "no data".
        # But if events were written and then rotated/sampled away, the live
        # counters still explain where they went — render rather than hide.
        if (not agg["exists"] or agg["total_lines"] == 0) and not any(live.values()):
            return f"No selection telemetry recorded yet at {agg['path']}."
        lines = ["Selection Stats", "==============="]
        lines.extend(_format_selection_stats_sections(agg, live))
        return "\n".join(lines)


_SELECTION_STATS_LOCK_ATTEMPTS = 20


def _aggregate_selection_log_unrotated(path: Path) -> dict[str, Any] | None:
    """``aggregate_selection_log`` under the rotation lock, as other readers do.

    Off the loop, this process's own writer can now rotate mid-read. Holding
    the lock makes it defer instead: on Windows the open reader blocks the
    rename, and the append that triggered it would fail.

    Returns ``None`` whenever the lock is not held, so the caller reads on
    the loop instead: another reader held it for the whole retry budget, or
    it could not be set up. A setup error may be transient (``EMFILE``), so it
    is no evidence that the writer cannot rotate.

    A lock path that is not a regular file is the exception: the read stays
    off the loop without the lock (#1673). This process's writer refuses the
    same path and defers, so it cannot rotate mid-read; an older build
    sharing the log on Linux, where a FIFO lock still works, can, and the
    stats may then pair a stale backup count with a fresh active log. The
    on-loop fallback would not exclude that writer either.
    """
    try:
        guard = rotation_lock(path, attempts=_SELECTION_STATS_LOCK_ATTEMPTS)
        acquired = guard.__enter__()
    except NotARegularFileError:
        return aggregate_selection_log(path)
    except OSError:
        return None
    try:
        return aggregate_selection_log(path) if acquired else None
    finally:
        guard.__exit__(None, None, None)


def _append_top_section(lines: list[str], title: str, top: list[list[Any]], distinct: int) -> None:
    """Append a ``title`` section listing ``[key, count]`` rows, if any.

    Notes truncation as ``(top N of M)`` when the aggregate held more
    distinct keys than the rendered slice, so a capped list never reads as
    the full set.
    """
    if not top:
        return
    suffix = f" (top {len(top)} of {distinct})" if distinct > len(top) else ""
    lines.append(f"\n{title}{suffix}:")
    for key, count in top:
        lines.append(f"  {key}: {count}")


def _format_selection_stats_sections(agg: dict, live: dict[str, int]) -> list[str]:
    """Render the sections for ``stm_selection_stats``.

    Returns lines (no leading blank; caller appends to the header). ``agg``
    is an ``aggregate_selection_log`` result (persisted, off disk); ``live``
    is ``SelectionTelemetryLog.snapshot`` (this process only).
    """
    lines: list[str] = [f"\nLog: {agg['path']}"]
    if agg.get("rotated_backups_unknown"):
        # Not "0 backups": the directory could not be listed, so history may
        # exist that nothing below accounts for. Saying nothing here would read
        # as "this file is all there is".
        lines.append("  (rotated backups could not be counted — the log directory is unlistable)")
    elif agg["rotated_backups"]:
        lines.append(f"  ({agg['rotated_backups']} rotated backup(s) present — not included below)")

    lines.append("\nLive counters (this process):")
    for label in ("events_written", "events_sampled_out", "redaction_drops", "write_errors"):
        lines.append(f"  {label}: {live[label]}")

    ev = agg["events"]
    lines.append("\nEvents (persisted):")
    for label in ("selection", "execution", "feedback"):
        lines.append(f"  {label}: {ev[label]}")
    if agg["malformed"]:
        lines.append(f"  malformed (skipped): {agg['malformed']}")

    if agg["by_ranker_version"]:
        lines.append("\nSelections by ranker version:")
        for rv, count in agg["by_ranker_version"]:
            lines.append(f"  {rv}: {count}")

    _append_top_section(lines, "Selections by server", agg["by_server"], agg["by_server_distinct"])
    _append_top_section(
        lines, "Selections by tool", agg["by_selected_tool"], agg["by_selected_tool_distinct"]
    )

    if ev["execution"]:
        out = agg["outcomes"]
        lines.append("\nExecution outcomes:")
        lines.append(f"  ok: {out['ok']}")
        lines.append(f"  error: {out['error']}")
        lines.append(f"  error_rate: {out['error_rate']:.4f}")
        lat = agg["latency_ms"]
        if lat["count"]:
            lines.append(
                f"  latency_ms p50/p95/p99: {lat['p50']} / {lat['p95']} / {lat['p99']} "
                f"(n={lat['count']})"
            )
        cache = agg["cache"]
        if cache["hit"] or cache["miss"] or cache["unknown"]:
            unknown = f", unknown {cache['unknown']}" if cache["unknown"] else ""
            lines.append(
                f"  cache hit/miss: {cache['hit']} / {cache['miss']} "
                f"(hit_rate {cache['hit_rate']:.4f}{unknown})"
            )
    _append_top_section(
        lines, "Execution error types", agg["by_error_type"], agg["by_error_type_distinct"]
    )
    _append_top_section(
        lines,
        "Reject reasons (withheld from the advertisement)",
        agg["reject_reasons"],
        agg["reject_reasons_distinct"],
    )

    return lines


# ---------------------------------------------------------------------------
# Tool: stm_compression_feedback
# ---------------------------------------------------------------------------


@mcp.tool()
async def stm_compression_feedback(
    server: str,
    tool: str,
    missing: str,
    kind: str = "other",
    trace_id: str | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Report missing information from a compressed proxy response.

    Use this after a prior ``stm_proxy_*`` call returned a response whose
    compression stripped something you needed for downstream work. This
    is a *learning signal* — it does not repair the current turn. Reports
    accumulate for later inspection via
    ``stm_admin(action="compression_stats")`` and
    will feed future auto-tuning of compression strategies per tool.

    Args:
        server: Upstream server name (e.g. ``"docfix"``).
        tool:   Upstream tool name (e.g. ``"get_document"``), not the
                prefixed name the client lists. The pair must name a tool
                this proxy currently serves; other reports are refused.
        missing: Free-form description of what was missing
                 (e.g. ``"example code for Query.select"``).
        kind:   One of ``"truncated"``, ``"missing_example"``,
                ``"missing_metadata"``, ``"wrong_topic"``, ``"other"``.
        trace_id: Optional. If omitted, the server correlates to the most
                  recent matching ``(server, tool)`` call within the last
                  30 minutes; if no match, the report is stored with a
                  NULL ``trace_id``.
    """
    app = _get_ctx(ctx)
    if app.compression_feedback_tracker is None:
        return "Compression feedback tracking is not enabled."
    # The feedback DB is user-wide and its tool names are shown back by
    # ``stm_compression_stats``, so an arbitrary name would be text one session
    # hands to another (#1192). Only a tool this server registered is accepted,
    # and the refusal does not repeat what was sent. Empty values fall through
    # to ``record``'s own "required" error.
    if (
        server
        and tool
        and not any(
            info.server == server and info.original_name == tool
            for info in app.registered_proxy_tools.values()
        )
    ):
        return "Error: server and tool must name an upstream tool this proxy serves"
    return app.compression_feedback_tracker.record(
        server=server,
        tool=tool,
        missing=missing,
        kind=kind,
        trace_id=trace_id,
    )


# ---------------------------------------------------------------------------
# Tool: stm_compression_stats
# ---------------------------------------------------------------------------


@_obs_action
async def stm_compression_stats(
    tool: str | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Show compression feedback counts.

    Reports the total number of recorded ``stm_compression_feedback`` reports, the
    breakdown by ``kind``, and (when no tool filter is passed) the
    breakdown by tool.

    Args:
        tool: Optional filter by upstream tool name.
    """
    try:
        require_utf8_identifier(tool, "tool")
    except ValueError as exc:
        return f"Error: {exc}"

    app = _get_ctx(ctx)
    if app.compression_feedback_tracker is None:
        return "Compression feedback tracking is not enabled."

    stats = app.compression_feedback_tracker.get_stats(tool)

    lines = [
        "Compression Feedback Stats",
        "==========================",
        f"Total feedback: {stats['total_feedback']}",
    ]

    if stats["by_kind"]:
        lines.append("\nBy kind:")
        for kind_name, count in sorted(stats["by_kind"].items()):
            lines.append(f"  {kind_name}: {count}")

    if not tool and stats["by_tool"]:
        # Rows stored before #1192 hold whatever a client sent; a name outside
        # the MCP tool-name grammar is counted, not shown. The bucket label is
        # itself outside the grammar, so no real tool can share it.
        by_tool: dict[str, int] = {}
        for tool_name, count in stats["by_tool"].items():
            key = tool_name if is_conforming_tool_name(tool_name) else "(unrecognized)"
            by_tool[key] = by_tool.get(key, 0) + count
        lines.append("\nBy tool:")
        for tool_name, count in sorted(by_tool.items(), key=lambda kv: kv[1], reverse=True):
            lines.append(f"  {tool_name}: {count}")

    if tool:
        shown = tool if is_conforming_tool_name(tool) else "(unrecognized)"
        lines.append(f"\n(filtered by tool: {shown})")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool: stm_progressive_stats
# ---------------------------------------------------------------------------


@_obs_action
async def stm_progressive_stats(
    tool: str | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Show progressive-delivery read statistics.

    Reports per-response follow-up rate and coverage across all
    progressive-compressed calls. Each initial chunk and each
    follow-up ``stm_proxy_read_more`` appears as a row in
    ``progressive_reads``; aggregates here collapse to one entry
    per cache key so a response with five follow-ups is weighted
    the same as one with none.

    Also surfaces primary-store *degradation*: when the primary
    ``PROGRESSIVE`` store path fails, the proxy degrades to an
    uncached full-content passthrough (recorded in the metrics
    store as ``→passthrough_on_error``). That count is reported
    here — independently of the reads tracker — so a failing
    backing store does not go silent.

    Args:
        tool: Optional filter by upstream tool name.
    """
    try:
        require_utf8_identifier(tool, "tool")
    except ValueError as exc:
        return f"Error: {exc}"

    app = _get_ctx(ctx)

    # Primary-store degradation (a failed PROGRESSIVE store path degrading to
    # an uncached full-content passthrough) is recorded in the metrics store,
    # independently of the reads tracker. Compute it up front so the fault
    # stays visible even when reads tracking itself is disabled.
    degradation = ""
    metrics_store = app.tracker._metrics_store
    if metrics_store is not None:
        deg = metrics_store.get_progressive_degradations(tool=tool)
        if deg["total"] > 0:
            deg_lines = [
                f"\nPrimary-store degradation (last 24h): {deg['total']} passthrough-on-error"
            ]
            for entry in deg["by_server_tool"][:10]:
                deg_lines.append(f"  {entry['server']}/{entry['tool']}: {entry['count']}")
            degradation = "\n".join(deg_lines)

    if app.progressive_reads_tracker is None:
        if degradation:
            return (
                "Progressive Reads Stats\n=======================\n"
                "(reads tracking disabled)" + degradation
            )
        return "Progressive reads tracking is not enabled."

    stats = app.progressive_reads_tracker.get_stats(tool)

    lines = [
        "Progressive Reads Stats",
        "=======================",
        f"Total reads: {stats['total_reads']}",
        f"Recorded initial payload chars: {stats['initial_payload_chars']}",
        f"Recorded follow-up payload chars: {stats['follow_up_payload_chars']}",
        f"Unclassified legacy read events: {stats['unclassified_reads']}",
        "Read volumes exclude footers/surfacing and count repeated reads again.",
        "Telemetry is best-effort; absent events do not establish zero delivery.",
        f"Total responses: {stats['total_responses']}",
        f"Follow-up rate: {stats['follow_up_rate'] * 100:.1f}%",
        f"Avg chars served: {stats['avg_chars_served']:.0f}",
        f"Avg total chars: {stats['avg_total_chars']:.0f}",
        f"Avg coverage: {stats['avg_coverage'] * 100:.1f}%",
    ]

    if not tool and stats["by_tool"]:
        lines.append("\nBy tool:")
        for tool_name, per_tool in sorted(
            stats["by_tool"].items(), key=lambda kv: kv[1]["responses"], reverse=True
        ):
            lines.append(
                f"  {tool_name}: responses={per_tool['responses']}, "
                f"follow_up_rate={per_tool['follow_up_rate'] * 100:.1f}%"
            )

    if degradation:
        lines.append(degradation)

    if tool:
        lines.append(f"\n(filtered by tool: {tool})")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool: stm_tuning_recommendations
# ---------------------------------------------------------------------------


@_obs_action
async def stm_tuning_recommendations(
    since_hours: float = 24.0,
    tool: str | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """Show per-tool compression tuning recommendations.

    Analyses proxy metrics (and compression feedback when available) to
    suggest ``max_result_chars``, ``compression`` strategy, and
    ``retention_floor`` adjustments per tool.  Recommendations are
    read-only — apply them with ``mms tune --apply`` (or edit
    ``stm_proxy.json`` manually).

    Args:
        since_hours: Analysis window in hours (default 24). Must be greater
            than 0; "inf" analyses all retained rows.
        tool: Optional filter to show recommendations for a single tool.
    """
    from memtomem_stm.proxy.tuner import CompressionTuner, format_recommendations

    # Checked here, not as a ``Field`` bound: help prints the annotation as
    # written. ``not >`` also refuses nan.
    if not since_hours > 0:
        raise ToolError("since_hours must be a number of hours greater than 0.")

    app = _get_ctx(ctx)
    metrics_store = app.tracker._metrics_store
    if metrics_store is None:
        return "Metrics store is not enabled — no data to analyse."

    feedback_store = (
        app.compression_feedback_tracker.store if app.compression_feedback_tracker else None
    )

    tuner = CompressionTuner(
        metrics_store=metrics_store,
        feedback_store=feedback_store,
        config=app.proxy_manager._config,
    )
    since = since_hours * 3600.0
    profiles = tuner.get_profiles(since_seconds=since, tool_filter=tool)
    recs = tuner.analyze_profiles(profiles)
    return format_recommendations(recs, profiles, since_hours)


# ---------------------------------------------------------------------------
# Tool: stm_admin — dispatcher over the observability actions
# ---------------------------------------------------------------------------

_ADMIN_HELP_ACTION = "help"


def _admin_param_line(name: str, parameter: inspect.Parameter) -> str:
    """``name: type = default`` for one action parameter, as help renders it."""
    annotation = parameter.annotation
    type_text = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "")
    line = f"{name}: {type_text}" if type_text else name
    if parameter.default is not inspect.Parameter.empty:
        line += f" = {parameter.default!r}"
    return line


def _admin_help(only: str | None = None) -> str:
    """Catalog of actions, or one action's full documentation.

    Rendered from each function's signature and docstring rather than kept as a
    separate table, so adding an action or a parameter cannot leave help stale.
    The catalog shows only each summary line; ``only`` returns that action's
    whole docstring, which is where the argument semantics live (for example,
    which caches an unfiltered ``proxy_cache_clear`` flushes).
    """
    if only is not None and only not in _OBSERVABILITY_ACTIONS:
        raise ToolError(
            f"unknown action '{escape_lone_surrogates(only)}'. "
            f"Available: {', '.join(_OBSERVABILITY_ACTIONS)}."
        )

    def _params_line(fn: Callable[..., Awaitable[str]]) -> str | None:
        rendered = [
            _admin_param_line(p_name, p)
            for p_name, p in inspect.signature(fn).parameters.items()
            if p_name != "ctx"
        ]
        return f"params: {', '.join(rendered)}" if rendered else None

    if only is not None:
        fn = _OBSERVABILITY_ACTIONS[only].fn
        lines = [f"stm_admin action '{only}'"]
        params_line = _params_line(fn)
        lines.append(params_line or "params: (none)")
        lines.extend(["", inspect.getdoc(fn) or ""])
        return "\n".join(lines)

    lines = [
        "stm_admin actions (pass arguments as params={...}; "
        'params={"action": "<name>"} with action="help" shows one in full):'
    ]
    for name, entry in _OBSERVABILITY_ACTIONS.items():
        summary = (inspect.getdoc(entry.fn) or "").split("\n", 1)[0]
        lines.append(f"- {name}: {summary}")
        params_line = _params_line(entry.fn)
        if params_line:
            lines.append(f"    {params_line}")
    return "\n".join(lines)


async def stm_admin(
    action: str,
    params: dict[str, Any] | None = None,
    ctx: CtxType = None,  # type: ignore[assignment]
) -> str:
    """STM observability and admin actions behind one tool.

    Actions: proxy_stats, proxy_health, proxy_cache_clear, surfacing_stats,
    selection_stats, compression_stats, progressive_stats,
    tuning_recommendations. action="help" lists each action's parameters.
    CLI equivalents: mms stats, mms health, mms tune.

    Args:
        action: Action name, or "help".
        params: Arguments for the action as an object, e.g. {"tool": "mem_search"}.
    """
    # Every refusal raises ``ToolError``: the SDK turns it into a result with
    # ``isError`` set, as it did when it rejected an argument to one of the eight
    # individual tools. A returned string would read as a successful call.
    #
    # The envelope is checked once, before help or dispatch branch, so every
    # action — help included — gets the same refusals. Over MCP the SDK has
    # already enforced these types; a direct Python caller has not.
    if not isinstance(action, str):
        raise ToolError("action must be a string.")
    # The SDK's validate_arguments copies its input, so None must become {}
    # here or the commonest call — an action with no arguments — would raise.
    arguments = {} if params is None else params
    if not isinstance(arguments, dict):
        raise ToolError(f"params for action '{escape_lone_surrogates(action)}' must be an object.")

    if action == _ADMIN_HELP_ACTION:
        unknown_help = [key for key in arguments if key != "action"]
        if unknown_help:
            shown = escape_lone_surrogates(str(unknown_help[0]))
            raise ToolError(f"unknown parameter '{shown}' for action 'help'; accepted: action.")
        only = arguments.get("action")
        if only is not None and not isinstance(only, str):
            raise ToolError("invalid parameter for action 'help' — action (string_type).")
        return _admin_help(only)

    entry = _OBSERVABILITY_ACTIONS.get(action)
    if entry is None:
        raise ToolError(
            f"unknown action '{escape_lone_surrogates(action)}'. "
            f"Available: {', '.join(_OBSERVABILITY_ACTIONS)}, {_ADMIN_HELP_ACTION}."
        )

    # Stricter than the SDK, which silently drops keys its model does not know:
    # a misspelled filter would otherwise run the unfiltered action, and for
    # proxy_cache_clear that means clearing every cache. ``ctx`` is injected, not
    # accepted, so it is rejected here too rather than colliding at call time.
    accepted = list(entry.meta.arg_model.model_fields)
    unknown = [key for key in arguments if key not in accepted]
    if unknown:
        shown = escape_lone_surrogates(str(unknown[0]))
        raise ToolError(
            f"unknown parameter '{shown}' for action '{action}'; "
            f"accepted: {', '.join(accepted) or '(none)'}."
        )

    try:
        validated = entry.meta.validate_arguments(arguments)
    except ValidationError as exc:
        # loc + type only: str(exc) embeds input_value=, the rejected value itself.
        # ``from None`` keeps that text out of the chained traceback as well.
        raise ToolError(
            f"invalid parameter for action '{action}' — {validation_error_summary(exc)}."
        ) from None
    return await entry.fn(**validated, ctx=ctx)


def _forbid_unknown_admin_arguments(server: MCPServer) -> bool:
    """Make the registered ``stm_admin`` refuse top-level keys it does not declare.

    The SDK's argument model ignores unknown keys, and it validates before the
    function runs, so ``stm_admin`` never sees them. A misspelled envelope —
    ``param`` for ``params`` — would otherwise arrive as ``params=None`` and run
    the action unfiltered, which for ``proxy_cache_clear`` clears every cache.
    Swapping in a subclass with ``extra="forbid"`` turns that into a validation
    error the SDK reports with ``isError`` set, and the advertised schema is
    rebuilt from it so it says ``additionalProperties: false`` too.

    Reaches the registered tool through the same private ``_tool_manager`` the
    reorder helper uses. Returns whether it worked; if the SDK moved it, unknown
    top-level keys are dropped as the SDK drops them for every other tool, and a
    warning says so.
    """
    try:
        tool = server._tool_manager._tools["stm_admin"]
        base = tool.fn_metadata.arg_model
        strict = cast(
            "type[ArgModelBase]",
            type(
                base.__name__,
                (base,),
                {"model_config": ConfigDict(**{**base.model_config, "extra": "forbid"})},
            ),
        )
        tool.fn_metadata.arg_model = strict
        tool.parameters = strict.model_json_schema(by_alias=True)
    except (AttributeError, KeyError, TypeError):
        logger.warning(
            "Cannot make stm_admin refuse unknown top-level arguments — MCPServer "
            "internal API changed. A misspelled key (e.g. 'param') is ignored rather "
            "than refused."
        )
        return False
    return True


if _should_advertise_obs_tools():
    mcp.tool()(stm_admin)
    _forbid_unknown_admin_arguments(mcp)


def _keep_text_literal(server: MCPServer) -> bool:
    """Give STM's own registered tools the ``str | None`` rule of the actions.

    Swaps the metadata of each utility tool that has such a parameter; see
    ``_LiteralTextMetadata``. Proxied tools are not STM's to interpret and are
    left alone. Runs at import, so a refused swap must not raise: that tool
    keeps the installed SDK's parsing, a warning names it, and the rest are
    still swapped. Returns whether every swap worked.
    """
    try:
        tools = server._tool_manager._tools
    except AttributeError:
        logger.warning(
            "Cannot keep text arguments literal — MCPServer internal API changed. "
            "STM's own tools parse them as the installed MCP SDK does."
        )
        return False
    complete = True
    for name in _STM_UTILITY_TOOL_NAMES:
        try:
            tool = tools.get(name)
            if tool is None:
                continue
            literal = _literal_text(tool.fn_metadata)
            if literal is not tool.fn_metadata:
                tool.fn_metadata = literal
        except (AttributeError, TypeError, ValueError):
            complete = False
            logger.warning(
                "Cannot keep text arguments of %s literal — MCPServer internal API "
                "changed. It parses them as the installed MCP SDK does.",
                name,
            )
    return complete


_keep_text_literal(mcp)


_ALWAYS_LOAD_META_KEY = "anthropic/alwaysLoad"
"""Per-tool ``_meta`` key Claude Code reads to load a tool's schema upfront."""


def _set_feedback_tool_loading(server: MCPServer, enabled: bool) -> bool:
    """Publish, or withdraw, the always-load hint on ``stm_surfacing_feedback``.

    Sets the registered entry's ``meta`` in place, so the tool object, its
    schemas and the registry order are untouched; any other ``meta`` key is
    kept. Called on every start, so a later start in the same process with
    the setting off removes the key again. Applied by ``main()`` only: an
    embedder that runs ``mcp`` directly skips it and keeps whatever state the
    registry already has.

    Reaches the tool through the same private ``_tool_manager`` as
    ``_forbid_unknown_admin_arguments``. Returns whether it worked; if the SDK
    moved it, the hint is not published and, when it was asked for, a warning
    says so.
    """
    try:
        tool = server._tool_manager._tools["stm_surfacing_feedback"]
        meta = {k: v for k, v in (tool.meta or {}).items() if k != _ALWAYS_LOAD_META_KEY}
        if enabled:
            meta[_ALWAYS_LOAD_META_KEY] = True
        tool.meta = meta or None
    except (AttributeError, KeyError):
        if enabled:
            logger.warning(
                "Cannot publish %s on stm_surfacing_feedback — MCPServer internal API "
                "changed. The tool stays deferred where the client defers tools.",
                _ALWAYS_LOAD_META_KEY,
            )
        return False
    return True


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _run_stdio() -> None:
    """Serve stdio on a loop that reports failures without their text.

    What ``mcp.run()`` does for stdio — ``anyio.run(mcp.run_stdio_async)`` —
    with the loop built by :func:`new_redacting_loop`, so everything this
    process runs, teardown leftovers and runner shutdown included, reaches the
    loop's exception handler in redacted form (#1663).
    """
    anyio.run(
        mcp.run_stdio_async,
        backend="asyncio",
        backend_options={"loop_factory": new_redacting_loop},
    )


def main() -> None:
    """Run the STM MCP server."""
    # Also reached without the CLI group (direct callers), and it starts the
    # LTM server and upstreams by bare name in the client's project directory.
    from memtomem_stm.utils.exec_env import harden_exec_search

    harden_exec_search()
    flags = _server_flags()
    with nullcontext() if flags is None else hook_flags_scope(flags):
        _serve(flags)


def _server_flags() -> dict[str, str] | None:
    """The registration's runtime policy from ``SERVER_FLAGS_CHANNEL_ENV``
    (#1544), or ``None`` when the variable is unset (a registration written
    before it, or a server started by hand). Applied as a settings layer,
    as the hook applies its flags, so neither a ``null`` parent block nor a
    case variant of the field in the block's JSON outranks the policy. The
    variable stays in the environment, so an embedding caller's next start
    reads it again. A daemon this server spawns is not handed it
    (``daemon.spawn`` drops it and passes the flags its own way), and the SDK
    starts upstream servers with an allowlist environment; other programs it
    runs (``pgrep``, ``git``) inherit it like the flat variables, and nothing
    there reads it.

    A value the registration did not write ends the start with exit 1 and a
    line naming the variable, never its value: building without it would
    fall back to the flat variables, which the forms above outrank."""
    raw = os.environ.get(SERVER_FLAGS_CHANNEL_ENV)
    if raw is None:
        return None
    try:
        return decode_server_flags_channel(raw)
    except HookFlagsChannelError as exc:
        configure_stderr_logging(level=logging.WARNING, force=True)
        logger.error("%s", exc)
        raise SystemExit(1) from None


def _serve(flags: Mapping[str, str] | None) -> None:
    # STMConfig folds MEMTOMEM_STM_LOG_LEVEL and MEMTOMEM_STM_LOG_FILE into
    # one env surface (#612). A bad env value used to fall back to WARNING
    # silently here while the lifespan's own STMConfig() raised the same
    # ValidationError moments later WITHOUT any logging configured — failing
    # here, after a plain stderr basicConfig, is the readable version.
    try:
        startup_config = STMConfig()
    except Exception as exc:
        # ``force``: constructing ``MCPServer`` at import already installed the
        # SDK's Rich handler on the root logger, so a plain ``basicConfig`` here
        # was a no-op and this line rendered through Rich — with the failing
        # location raw. The server owns this process's logging (the success
        # path replaces the root handlers the same way a few lines down), so
        # take it over here too (#1173).
        configure_stderr_logging(level=logging.WARNING, force=True)
        # The traceback renders the failing LOCATION; the hint renders the
        # variable name the operator has to edit, which for a missing field is
        # never the location itself (#835). The location can quote the
        # operator's variable name too, which the handler's formatter escapes
        # (#1173).
        logger.exception(
            "Invalid MEMTOMEM_STM_* environment configuration%s",
            # Variable names can carry a newline or a bidi control (#1166).
            _disp(
                env_var_hint_for_validation_error(exc)
                if flags is None
                else server_flags_hint(exc, flags)
            ),
        )
        # Exit 1 as before, but not by re-raising: the interpreter would print
        # the same traceback a second time, outside the escaping formatter
        # (#1173). The cause stays attached for an embedding caller.
        raise SystemExit(1) from exc
    configure_server_logging(startup_config)
    _set_feedback_tool_loading(mcp, startup_config.always_load_feedback_tool)
    # Exception barrier (#209): without this, an unhandled exception from
    # ``_run_stdio()`` (e.g. a background task crashing the event loop) ends the
    # process with only stderr output — operators get no ERROR-level log, and
    # clients see stdio EOF without any signal about WHY STM died. Re-raise
    # after logging so the process still terminates; we only add observability.
    try:
        _run_stdio()
        if shutdown_was_signalled():
            # Reached only when the lifespan never got to its own exit — a
            # signal before startup finished, say. The unwind can also come
            # back as a clean return rather than an exception, so this cannot
            # hang off the exception alone.
            logger.info("STM MCP server shut down on a signal")
            exit_after_signal_shutdown()
    except BaseException as e:
        # ``BaseException``, not ``Exception``: a shutdown signal unwinds the
        # SDK's task group by cancelling it, ``CancelledError`` is a
        # ``BaseException``, and so anyio's strict task groups deliver that
        # unwind as a ``BaseExceptionGroup`` — which no ``Exception`` arm ever
        # sees. Missing it meant the shutdown path was skipped and the process
        # exited on a traceback instead (#906).
        if was_signal_shutdown(e):
            # The "failure" here is the shutdown working. It is
            # indistinguishable in shape from a crash, hence the flag rather
            # than the exception type. Does not return.
            logger.info("STM MCP server shut down on a signal")
            exit_after_signal_shutdown()
        # The bare RuntimeError occurs when the cancel-scope error escapes
        # outside any task group; the ExceptionGroup shape is what anyio's
        # strict task groups actually deliver on stdio EOF (#410 follow-up).
        if is_clean_cancel_scope_shutdown(e):
            logger.debug(
                "STM MCP server ignored a known AnyIO cancel-scope cleanup condition: %s", e
            )
            return
        # Anything that is not an ``Exception`` — an interrupt, a SystemExit —
        # is the process being asked to stop, and propagates as it always has,
        # unlogged.
        if isinstance(e, Exception):
            logger.exception("STM MCP server terminated with an unhandled exception")
        raise


if __name__ == "__main__":
    main()

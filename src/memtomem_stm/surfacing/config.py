"""Surfacing configuration models."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from memtomem_stm.proxy.config import MODEL_CONTEXT_WINDOWS


def holdout_startup_warnings(
    config: SurfacingConfig, *, proxy_path: bool, has_tracker: bool
) -> list[str]:
    """Warnings a long-lived engine logs once at startup about ``holdout_rate``.

    The config validator clamps silently (it runs on every construction,
    including in the per-call hook process), so the clamp is reported here.
    The proxy path never draws; an engine without a feedback tracker has no
    event row to record a draw on, so it never draws either.
    """
    warnings: list[str] = []
    requested = config.holdout_rate_requested
    if requested is not None:
        warnings.append(
            f"surfacing.holdout_rate={requested} is outside [0, 0.5]; "
            f"clamped to {config.holdout_rate}"
        )
    if config.holdout_rate > 0:
        if proxy_path:
            warnings.append(
                "surfacing.holdout_rate is set, but the proxy path never draws; "
                "only the hook daemon withholds injections"
            )
        elif not has_tracker:
            warnings.append(
                "surfacing.holdout_rate is set, but this engine has no feedback tracker "
                "to record the draw on; holdout is off"
            )
    return warnings


class ToolSurfacingConfig(BaseModel):
    """Per-tool override for surfacing behavior."""

    enabled: bool = True
    query_template: str = ""
    namespace: str | None = None
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    """Per-tool override. Takes precedence over the auto-tuner when set,
    even if ``auto_tune_enabled=True``."""
    max_results: int | None = Field(default=None, gt=0)


class SurfacingConfig(BaseModel):
    """Proactive memory surfacing configuration.

    LTM access is always remote-only via the MCP protocol. The surfacing
    engine spawns (or connects to) a memtomem MCP server using the
    ltm_mcp_command / ltm_mcp_args settings below.
    """

    enabled: bool = True
    use_daemon: bool = False
    """When true, standalone ``mms`` keeps its local surfacing engine but
    delegates LTM RPCs to the shared local daemon. Missing daemons are
    lock-guardedly auto-spawned and the current call fails open; this mode
    never falls back to a private LTM child. Env:
    ``MEMTOMEM_STM_SURFACING__USE_DAEMON``."""
    warmup_enabled: bool = True
    """Kick a background LTM warm-up right after server/daemon startup (#664).
    The warm-up runs in a host-owned task so it never blocks the proxy's own
    MCP initialize handshake (#338). Best-effort and single-shot: on failure
    the lazy start on first use remains the retry path. Disable via
    ``MEMTOMEM_STM_SURFACING__WARMUP_ENABLED=false`` when eagerly spawning an
    LTM child per proxy process is undesirable (e.g. many short-lived
    proxies)."""
    feedback_db_path: Path = Path("~/.memtomem/stm_feedback.db")
    """Path to the SQLite store for surfacing events, feedback, and
    ``seen_memories`` cross-session dedup. Configurable so tests and
    notebooks can isolate state into a tempdir via
    ``MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH``."""
    ltm_mcp_transport: Literal["stdio", "sse", "streamable_http"] = "stdio"
    """Transport used to connect to the LTM MCP server."""
    ltm_mcp_command: str = "memtomem-server"
    ltm_mcp_args: list[str] = []
    ltm_mcp_url: str = ""
    """Network endpoint for ``sse`` / ``streamable_http`` LTM transports."""
    ltm_mcp_headers: dict[str, str] | None = None
    """Optional static headers for network LTM transports."""
    min_score: float = Field(default=0.017, ge=0.0, le=1.0)
    """Global result-score floor, applied unless a per-tool pin or the scale
    gate overrides it (see ``scale_gated_min_score``).

    On the RRF scale an absolute floor is a *rank-agreement* dial, because a
    fused score is ``sum(w / (k + rank))`` over the contributing legs — the
    core adds the weighted terms without normalizing, so the weights scale
    the result directly. Under the core's baseline fusion — two unmodified
    lists of at most ``C`` candidates each at unit weight,
    ``rrf_weights=[1.0, 1.0]``, ``k=60``, ``C=50`` — the only scale-intrinsic
    boundary is "the memory placed in **both** legs": a single-leg hit tops
    out at ``1/(k+1) = 0.0164`` and the worst two-leg hit still scores
    ``2/(k+C) = 0.0182``. The default sits inside ``(0.01639, 0.01818]``, so
    a result that both retrievers found survives no matter how deep either
    ranked it, and a result only one retriever found does not.

    This is a *default preference for agreement under the baseline*, not a
    universal RRF invariant. A different ``rrf_k``, ``rrf_weights`` other
    than ``[1.0, 1.0]`` (``[0.5, 0.5]`` is equally weighted too and halves
    every score, putting the two-leg maximum at ``1/61``), different
    candidate limits, a rescue leg, or the core's time-decay / access-boost
    stages all move the boundary while keeping the ``rrf`` label — pin
    ``context_tools.<tool>.min_score`` when running off the baseline. Two
    healthy retrievers can also return disjoint candidates, so a below-floor
    ceiling is not by itself proof that a leg is broken.

    The agreement reading needs the four-decimal scores ``structured``
    carries. Under the ``compact`` fallback (see ``result_format``) the core
    renders scores to two decimals, so a single-leg ``0.0164`` arrives as
    ``0.02`` and passes this floor; no threshold can separate values that
    rounding has merged.

    The previous default (``0.03``, #329) came from a sweep over a synthetic
    distribution containing scores above the baseline RRF maximum (seeds up
    to ``0.065``, against a maximum of ``0.0328``), so it was never an RRF
    calibration. On the baseline it demanded
    ``1/(60+r1) + 1/(60+r2) >= 0.03``, i.e. agreement *and* a shallow rank in
    at least one leg (#875)."""
    max_results: int = Field(default=3, gt=0)
    min_query_tokens: int = Field(default=3, gt=0)
    cooldown_seconds: float = Field(default=5.0, ge=0.0)
    """Skip a query near-identical to one surfaced within this window. ``inf``
    is valid (#1602): no age limit, bounded by the last 50 recorded
    surfacings instead (see docs/surfacing.md)."""
    timeout_seconds: float = Field(default=3.0, gt=0.0, allow_inf_nan=False)
    """Budget for one LTM round trip. Must be finite, as
    ``hook.daemon_timeout_seconds`` is (#1522): ``+inf`` is not "no
    deadline". On the shared-daemon route, the LTM operations that use this
    full budget turn it into a request deadline the daemon wire cannot carry,
    so the daemon client sends nothing; a hook command drops it when reading
    its flags. A long wait is asked for with a large finite value."""
    # #348: default flipped from ``"prepend"`` to ``"append"`` so the
    # progressive-delivery path actually surfaces memories. ``"prepend"``
    # would shift character offsets and break the
    # ``PROGRESSIVE_FOOTER_TOKEN`` concat invariant ``stm_proxy_read_more``
    # depends on, so the progressive path short-circuits in that mode
    # (see ``ProxyManager._apply_surfacing_on_progressive``). ``"prepend"``
    # remains valid for non-progressive responses where the agent should
    # see memories first.
    injection_mode: Literal["prepend", "append", "section"] = "append"
    section_header: str = "## Relevant Memories"
    block_style: Literal["full", "compact"] = "full"
    """How much the injected block carries besides the memory previews.

    ``full`` (default) renders, when a rating handle is advertised, the
    rating options and a per-memory rating example under the
    ``_surfacing_id`` line; the memory id on each retrieved bullet whose id
    can be shown; and a namespace badge on every bullet outside
    ``default_namespace``.

    ``compact`` keeps the header, the untrusted-data line, the
    ``_surfacing_id`` line, the relevance bucket and the previews, and changes
    four things. The rating lines become one copyable
    ``stm_surfacing_feedback`` call. Bullets carry no memory id, so a block
    with a rating handle can be rated as a whole and shows no id to rate one
    memory with. A retrieved bullet's namespace
    badge is left off when the call's repository scope searched that
    namespace (``project_scope_from_cwd``). Any other badge that ``full``
    would show is kept and written ``[ns:<namespace>]``, so that it cannot be
    read as a relevance bucket; a call without a repository scope keeps them
    all. A retrieved memory that opens with a closed YAML frontmatter block is
    previewed from its ``description:`` line, if it has one, and then its
    body (``skip_leading_frontmatter`` in ``mcp_client.py``; not under
    ``result_format="compact"``). Pinned Context bullets render as in ``full``.

    Under a tight ``max_injection_chars`` the shorter bullets can keep a
    memory that ``full`` would have dropped, so the two styles can deliver
    different memories for the same results.
    Env: ``MEMTOMEM_STM_SURFACING__BLOCK_STYLE``."""
    default_namespace: str | None = None
    exclude_namespaces: list[str] = Field(default_factory=lambda: ["claude-plans", "codex"])
    """fnmatch patterns over a retrieved result's namespace; matching results
    are never injected. Applied to every surfacing call (hook or proxied,
    project-scoped or not) before the score filter. Pinned Context is exempt:
    it is operator-owned, not a retrieval hit.

    The defaults name the two families measured as noise in automatic
    surfacing: ``claude-plans`` holds ephemeral plans from earlier sessions,
    ``codex`` holds another host's index and rollout files. Set ``[]`` to
    inject them again."""
    project_scope_from_cwd: bool = True
    """When a native-tool hook call carries ``cwd`` and no namespace is pinned
    (``default_namespace`` or ``context_tools.<tool>.namespace``), search only
    the current repository's namespaces: ``claude:<slug>`` for each of its git
    worktrees, ``shared:<repo>``, and ``default``. Any other namespace is not
    searched for that call.

    Only applied when Claude Code has a project directory for the repository
    (``<config dir>/projects/<slug>``); otherwise the call keeps today's
    unscoped search, so an unidentified project widens rather than narrows
    retrieval. A session started in a subdirectory of a repository resolves to
    the repository root. Proxied MCP calls carry no ``cwd`` and are unaffected."""
    exclude_tools: list[str] = []
    write_tool_patterns: list[str] = [
        "*write*",
        "*create*",
        "*delete*",
        "*push*",
        "*send*",
        "*remove*",
    ]
    context_tools: dict[str, ToolSurfacingConfig] = {}
    feedback_enabled: bool = True
    feedback_demotion_enabled: bool = True
    """When enabled, memories with repeated negative feedback are locally
    filtered from future STM surfacing results. This is an STM-side shadow
    demotion; the LTM rank itself is not mutated."""
    feedback_demotion_negative_threshold: int = Field(default=3, gt=0)
    """Distinct negative surfacing events required before a memory is locally
    demoted. Negative feedback is ``not_relevant`` or ``already_known``."""
    max_surfacings_per_minute: int = Field(default=15, gt=0)
    cache_ttl_seconds: float = Field(default=60.0, ge=0.0)
    """Result-cache TTL; ``0`` disables the cache. ``inf`` is valid (#1602): no
    time-based expiry, bounded by the cache's FIFO capacity instead (see
    docs/surfacing.md)."""
    circuit_max_failures: int = Field(default=3, ge=0)
    circuit_reset_seconds: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    """Seconds an open breaker waits before letting a probe through. Must be
    finite (#1602): ``inf`` kept a tripped breaker from ever probing again on
    its own."""
    auto_tune_enabled: bool = True
    auto_tune_min_samples: int = Field(default=20, gt=0)
    auto_tune_score_increment: float = Field(default=0.002, gt=0.0)
    auto_tune_score_ceiling: float = Field(default=0.05, gt=0.0, le=1.0)
    """Upper bound auto-tuning may raise a tool's min_score to. Left at its
    default it widens to ``max(0.05, min_score)`` so a stricter min_score
    never breaks construction; set it explicitly to cap below the default.
    ``0.05`` sits above the RRF reference score ``2/61``, so at run time the
    tuner also caps at each batch's attainable reference (``AutoTuner.effective_ceiling``,
    #1062)."""
    auto_tune_score_floor: float = Field(default=0.005, ge=0.0, le=1.0)
    """Lower bound auto-tuning may lower a tool's min_score to. Left at its
    default it widens to ``min(0.005, min_score)``."""
    min_response_chars: int = Field(default=5000, ge=0)
    include_session_context: bool = True
    fire_webhook: bool = True
    max_injection_chars: int = Field(default=3000, gt=0)
    context_window_size: int = Field(default=0, ge=0)
    """0=disabled; >0 expands ±N adjacent chunks."""
    result_content_max_chars: int = Field(default=500, gt=0)
    """Max chars retained per LTM result by the parser. Trims long content
    before it reaches the formatter."""
    preview_max_chars: int = Field(default=300, gt=0)
    """Max chars rendered per result preview in the injected memory block."""
    dedup_ttl_seconds: float = Field(default=604800.0, ge=0.0)
    """7 days default; 0 disables cross-session dedup. ``inf`` is valid
    (#1602): no age cutoff — with a feedback tracker, the engine seeds every
    retained ``seen_memories`` row and its sweep deletes none by age (see
    docs/surfacing.md)."""
    query_retention_days: int = Field(default=30, ge=0)
    """#352 part 2 — days to keep the raw extracted query string in
    ``surfacing_events.query`` before the opportunistic cleanup nulls it.
    ``0`` disables retention-driven null-out (the column keeps whatever
    ``record_surfacing`` wrote, indefinitely). The event row itself is
    never deleted by this knob — only the ``query`` column is cleared,
    so aggregate counts in ``stm_surfacing_stats`` are unaffected. Part 3
    of #352 (``persist_query_text=False`` opt-in hashing) is the
    write-side counterpart to this read-side retention sweep."""
    stats_retention_days: int = Field(default=90, ge=0)
    """#584 — days to keep ``surfacing_events`` (and their
    ``surfacing_feedback``) rows before the opportunistic cleanup DELETES
    them. Unlike ``query_retention_days`` (which only nulls the query
    column, keeping the row for aggregates), this bounds the table so
    ``FeedbackStore.get_stats`` cannot full-scan an ever-growing table on
    the event loop. ``0`` disables deletion (rows kept indefinitely — the
    pre-#584 behavior). Aggregates older than the window are rarely
    actionable for tuning; the default 90 days sits well past the 30-day
    query-text retention."""
    persist_query_text: bool = True
    """#352 part 3 — when ``True`` (default, backward-compatible),
    ``FeedbackStore`` stores the verbatim extracted query in
    ``surfacing_events.query``. When ``False``, the engine substitutes
    ``"hmac-sha256:"`` + 16 hex of an HMAC keyed by the feedback DB's
    ``stm_meta`` key (#1381) before handing the value to the store, so the
    persisted column never contains user-derived text.
    The hashed value still survives ``stm_surfacing_stats`` rendering
    (``query_preview`` returns it verbatim) and the server formatter
    emits a one-line legend explaining the substitution. Part 2's
    ``query_retention_days`` is the read-side counterpart that ages
    out raw text on a TTL for operators who keep the default and want
    bounded retention rather than full opt-out."""
    opportunities_enabled: bool = True
    """Write one ``surfacing_opportunities`` row per call that entered
    surfacing (past the ``enabled`` check), labelled with how it ended —
    surfaced, skipped and why, errored, cancelled. Rows carry counts about
    the arguments, never their keys or values. Only engines that own a
    feedback tracker write them (the daemon, and the proxy with
    ``feedback_enabled``); the cold in-process hook writes none. Each row is
    a fire-and-forget write that no response waits on."""
    opportunities_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    """Share of opportunity rows kept. ``1.0`` keeps every row, ``0.0``
    none; rows the rate drops are counted in ``stm_surfacing_stats`` but not
    stored. Caps the write load on a busy multi-agent host."""
    holdout_rate: float = Field(default=0.0, allow_inf_nan=False)
    """Share of eligible hook-path injections withheld at random, for
    measuring whether surfacing changes what the agent does next. ``0.0``
    (default) never draws. Values outside ``[0, 0.5]`` are clamped, not
    rejected; the daemon and the proxy log the clamp once at startup. A
    draw happens only on the Claude Code hook path, for a call carrying
    both a ``tool_use_id`` and a ``session_id``, on an engine with a
    feedback tracker, when at least one delivered memory is eligible. The
    proxy path never draws. A withheld call returns the tool response
    unchanged, and its event row records ``arm = 'withheld'``; every
    other write is the same as for a shown call."""
    _holdout_rate_requested: float | None = PrivateAttr(default=None)
    consumer_model: str = ""
    result_format: Literal["compact", "structured"] = "structured"
    """Parser format for mem_search output. ``structured`` (default)
    selects the machine-parseable JSON format (``{"results": [...]}``)
    with automatic version negotiation — the client silently downgrades
    to ``compact`` when the core doesn't advertise ``structured`` in
    ``capabilities.search_formats`` (older cores). ``compact`` is the
    legacy core text format (``[rank] score | source``).

    Score fidelity (#560): the compact format renders scores rounded to
    two decimals, and baseline RRF fusion scores live in ``(0, ~0.033]`` —
    so under ``compact`` the whole surviving distribution collapses onto
    the two representable values ``0.02`` and ``0.03``. That degenerate
    distribution blinds ``min_score`` and the auto-tuner, which need the
    four decimals ``structured`` carries (the core rounds there too, but
    four places keep the baseline single-leg/two-leg values apart at this
    default), and is why ``structured`` is the default. It also erases the single-leg/two-leg
    distinction the default ``min_score`` is drawn on (#875): ``1/61``
    renders as ``0.02`` and passes a ``0.017`` floor. Only pin ``compact``
    for cores that predate the structured format.

    Per-memory feedback fidelity (EN-2/3): under ``block_style="full"`` the
    formatter renders the ``chunk.id`` of each retrieved memory whose id can
    be shown, so the agent can rate memories individually via
    ``stm_surfacing_feedback(ratings=[{"memory_id": ..., "rating": ...}])``.
    The compact format carries no chunk id, so a result parsed from it keeps
    the surrogate every result starts with (``stm:compact:v2:`` followed by
    a digest of the memory's namespace, source and content, see
    ``RemoteSearchResult`` in ``mcp_client.py``) rather than the real LTM
    chunk id, with two consequences: a ``helpful`` boost cannot reach the
    underlying chunk (``increment_access`` no-ops), and two memories whose
    namespace, source and content are all the same share one id. STM-side
    cache invalidation (``not_relevant`` / ``already_known``) still works
    because it keys on the same surrogate within the process. A
    ``structured`` result carries the core's ``chunk_id`` when the core
    sends one, so per-memory boost / dedup stay reliable."""
    rerank: bool | None = False
    """Per-call rerank decision forwarded to the core's ``mem_search`` /
    ``context_compose`` (core #1766). ``False`` (default) asks the core to
    skip its cross-encoder rerank stage for surfacing retrievals; ``True``
    forces the server-configured rerank; ``None`` omits the parameter so
    the server's own config decides.

    Surfacing is latency-bounded by design — the rerank stage is ~99% of
    retrieval latency on a rerank-enabled core (compose p50 4,247ms vs
    42ms bypassed) and blows the daemon/engine budget on every call, while
    survival past the then-default ``min_score`` of 0.03 was measured
    identical with rerank on or off (#727; the 0.017 default of #875
    postdates that measurement and was not re-measured against it).
    Under that measurement bypassing traded ranking precision within the
    result set, not result existence. Note the bypassed scores come back
    on the RRF scale (baseline ``(0, ~0.033]``), the scale ``min_score``
    and the auto-tuner operate on.

    Old-core safety: the parameter is only ever sent when the connected
    core advertises ``rerank`` in its ``mem_search`` tool schema
    (negotiated once per session, like ``result_format``); on older cores
    the key is silently withheld, so ``False``/``True`` degrade to today's
    behavior instead of tripping the server's argument validation. Env:
    ``MEMTOMEM_STM_SURFACING__RERANK`` (``true`` / ``false`` / ``none``)."""
    scale_gated_min_score: bool = True
    """Suspend the RRF-scale score filter when the core names a
    foreign scale. ``min_score`` and the auto-tuner are drawn on RRF
    fusion scores (baseline ``(0, ~0.033]``); when a batch's core-reported
    ``score_scale`` (#1781) is a known non-RRF label (``bm25`` / ``dense``
    / ``none`` / ``rerank`` — e.g. raw cross-encoder logits spanning
    negative values), no fixed constant is meaningful, so the
    global/auto-tuned floor is not applied to that batch (results still
    bounded by ``max_results``) and auto-tune pauses — ``maybe_adjust``
    skips the batch and rating ratios only count feedback earned on
    rrf/unstamped surfacings.

    A per-tool ``context_tools.<tool>.min_score`` pin always applies —
    explicit operator intent wins over the gate. Both the structured
    ``mem_search`` path and a compose schema-4 core (#1796) report the scale,
    so the gate covers both. Batches with no reported scale (``compact``
    format, pre-#1781 cores, compose on a pre-#1796 core) or an unrecognized
    label keep today's unconditional filtering. Set ``False`` to restore
    unconditional filtering on every scale. Env:
    ``MEMTOMEM_STM_SURFACING__SCALE_GATED_MIN_SCORE``."""

    @field_validator("rerank", mode="before")
    @classmethod
    def _rerank_env_none(cls, value: object) -> object:
        """Make the tri-state reachable from env vars: pydantic-settings
        delivers nested values as strings, and ``bool | None`` has no
        string spelling for ``None`` without this mapping."""
        if isinstance(value, str) and value.strip().lower() in ("", "none", "null"):
            return None
        return value

    @model_validator(mode="after")
    def _clamp_holdout_rate(self) -> SurfacingConfig:
        """Clamp ``holdout_rate`` into ``[0, 0.5]`` without raising or logging.

        This runs on every construction, and the hook process builds the
        config more than once per call with no logging configured, so a
        warning here would reach the host on each call. The requested value
        is kept for the daemon and the proxy to report once at startup. A
        re-validation sees the clamped value and must not erase the record.
        """
        clamped = min(max(self.holdout_rate, 0.0), 0.5)
        if clamped != self.holdout_rate:
            if self._holdout_rate_requested is None:
                self._holdout_rate_requested = self.holdout_rate
            self.holdout_rate = clamped
        return self

    @property
    def holdout_rate_requested(self) -> float | None:
        """The out-of-range ``holdout_rate`` that was clamped, else ``None``."""
        return self._holdout_rate_requested

    @model_validator(mode="after")
    def _validate_auto_tune_bounds(self) -> SurfacingConfig:
        """Keep floor <= min_score <= ceiling and the increment no larger
        than the band it moves within.

        The default ceiling/floor (0.05 / 0.005) bracket the default
        min_score. When an operator raises or lowers min_score
        without touching the bounds, the unset bound widens to include it so
        a previously-valid config never fails. Explicitly setting a bound on
        the wrong side of min_score is a real misconfiguration and is
        rejected.

        The increment guard rejects only a step bigger than the whole
        [floor, ceiling] band — such a step would jump from one clamp to the
        other in a single adjustment. Sub-band increments (the 0.002 default
        crosses the band in ~22 steps) are accepted as-is; calibrating the
        step further is a wait-for-signal concern, not a constructor
        constraint.
        """
        if self.ltm_mcp_transport != "stdio" and not self.ltm_mcp_url:
            raise ValueError(
                f"ltm_mcp_url is required when ltm_mcp_transport is {self.ltm_mcp_transport!r}"
            )

        set_fields = self.model_fields_set
        if "auto_tune_score_ceiling" not in set_fields:
            self.auto_tune_score_ceiling = max(self.auto_tune_score_ceiling, self.min_score)
        if "auto_tune_score_floor" not in set_fields:
            self.auto_tune_score_floor = min(self.auto_tune_score_floor, self.min_score)

        if not (self.auto_tune_score_floor <= self.min_score <= self.auto_tune_score_ceiling):
            raise ValueError(
                "auto-tune bounds must satisfy floor <= min_score <= ceiling; got "
                f"floor={self.auto_tune_score_floor}, min_score={self.min_score}, "
                f"ceiling={self.auto_tune_score_ceiling}"
            )
        band = self.auto_tune_score_ceiling - self.auto_tune_score_floor
        if band > 0 and self.auto_tune_score_increment > band:
            raise ValueError(
                f"auto_tune_score_increment={self.auto_tune_score_increment} exceeds the "
                f"auto-tune band [{self.auto_tune_score_floor}, "
                f"{self.auto_tune_score_ceiling}] (width {band}); a single step would "
                "jump the entire range. Reduce the increment or widen the band."
            )
        return self

    def _context_tokens(self) -> int | None:
        if not self.consumer_model:
            return None
        for prefix, tokens in MODEL_CONTEXT_WINDOWS.items():
            if self.consumer_model.startswith(prefix):
                return tokens
        return None

    def effective_max_injection_chars(self) -> int:
        """Clamp ``max_injection_chars`` for small-context consumer models.

        The configured value is a hard ceiling — model awareness only ever
        shrinks it (#676). SLM (≤32K tokens): capped at 1500 chars so the
        injection stays a small fraction of the window. Anything larger, or
        an unknown/unset model: the configured value as-is.

        There is deliberately no >200K growth tier: the pre-#676 ``max()``
        silently exceeded an explicitly configured budget, and its interim
        hard-capped form made budgets non-monotonic (a >200K model got LESS
        than a 200K one whenever the configured value sat above the tier cap).
        """
        ctx = self._context_tokens()
        if ctx is not None and ctx <= 32000:
            return min(self.max_injection_chars, 1500)
        return self.max_injection_chars

    def effective_max_results(self) -> int:
        """Clamp ``max_results`` for small-context consumer models.

        Same contract as ``effective_max_injection_chars``: the configured
        value is a hard ceiling. SLM (≤32K tokens): capped at 2 results;
        anything larger, or an unknown/unset model: the configured value.
        """
        ctx = self._context_tokens()
        if ctx is not None and ctx <= 32000:
            return min(self.max_results, 2)
        return self.max_results

"""STM (Short-Term Memory) root configuration."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from memtomem_stm.cli.host_runtime import HOOK_FLAG_NAMES, active_hook_flags, hook_flags_scope
from memtomem_stm.proxy.config import (
    _PROXY_ENV_BARE,
    ProxyConfig,
    UpstreamServerCompletionSource,
    drop_empty_env_config_path,
    guard_env_decode_depth,
)
from memtomem_stm.surfacing.config import SurfacingConfig


class LangfuseConfig(BaseModel):
    """Langfuse tracing configuration."""

    enabled: bool = False
    public_key: str = ""
    secret_key: str = ""
    host: str = ""
    sampling_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    """Fraction of proxy calls to trace (0.0–1.0).  Default 1.0 = all."""

    @model_validator(mode="after")
    def _require_keys_when_enabled(self) -> "LangfuseConfig":
        if self.enabled and not (self.public_key and self.secret_key):
            raise ValueError(
                "LangfuseConfig.enabled=true requires both public_key and secret_key "
                "to be set (non-empty)."
            )
        return self

    @model_validator(mode="after")
    def _require_langfuse_package_when_enabled(self) -> "LangfuseConfig":
        if self.enabled:
            from importlib.util import find_spec

            if find_spec("langfuse") is None:
                raise ValueError(
                    "LangfuseConfig.enabled=true but the 'langfuse' package is not "
                    "installed. Install the langfuse extra "
                    "(e.g. `uv tool install --reinstall 'memtomem-stm[langfuse]'` "
                    "or `pip install 'memtomem-stm[langfuse]'`)."
                )
        return self


class OtlpExportConfig(BaseModel):
    """Outbound OTLP span export (#789 stage 2, ADR 0001 gate ``otlp-telemetry-export``).

    Named for the standard, not for any one consumer: STM exports OTLP spans
    and any OTLP receiver can consume them (tracegraph is the motivating one).
    Startup-only, like :class:`LangfuseConfig` — the exporter owns a
    background worker and a shutdown flush, so it is not part of the proxy's
    hot-reload domain. Env keys are ``MEMTOMEM_STM_OTLP__<field>``.

    Invalid *configuration* fails startup; every *runtime* export failure
    degrades open (dropped and counted, never raised) — a telemetry consumer
    is not a dependency of the calls it accounts for. The exported attribute
    vocabulary is body-free by construction; see ``docs/otlp-export.md``.
    """

    model_config = ConfigDict(
        # A ValidationError renders `input_value`, and server.py logs config
        # validation exceptions — `headers` can carry an authorization token.
        hide_input_in_errors=True,
        # pydantic's `gt=0` admits `+inf` (#722): a non-finite timeout would
        # be legal here and then hang a shutdown deadline.
        allow_inf_nan=False,
    )

    enabled: bool = False
    """Opt-in (default ``False``). Read once at startup, not hot-reloaded."""
    endpoint: str = ""
    """OTLP/HTTP traces endpoint, e.g. ``http://localhost:4318`` (a bare base
    URL gets ``/v1/traces`` appended) or ``http://collector/custom/path``
    (used verbatim). Required when ``enabled``; validated structurally so a
    malformed URL fails startup instead of becoming a permanent export
    error."""
    headers: dict[str, str] = Field(default_factory=dict)
    """Extra OTLP/HTTP headers, e.g. an authorization token. Values are never
    logged and never exported as span attributes."""
    timeout_seconds: float = Field(default=10.0, gt=0.0)
    """Per-export HTTP timeout."""
    sampling_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    """Head sampling ratio, ``ParentBased(TraceIdRatioBased)``. ``0.0`` is
    legal and means "sample nothing" — use ``enabled=false`` to also skip
    building the exporter."""
    max_queue_size: int = Field(default=2048, gt=0)
    """Batch processor queue depth. Spans beyond it are dropped by the SDK."""
    max_export_batch_size: int = Field(default=512, gt=0)
    """Spans per export request. Must not exceed ``max_queue_size``."""
    schedule_delay_ms: int = Field(default=5000, gt=0)
    """Batch processor flush interval."""
    flush_timeout_seconds: float = Field(default=5.0, gt=0.0)
    """Wall-clock ceiling for the whole shutdown sequence (drain of open
    spans + final flush). Exceeding it abandons the remaining spans by
    design; see ``shutdown_otlp``."""

    @model_validator(mode="after")
    def _require_endpoint_when_enabled(self) -> "OtlpExportConfig":
        if self.enabled and not self.endpoint:
            raise ValueError(
                "OtlpExportConfig.enabled=true requires endpoint to be set "
                "(e.g. http://localhost:4318)."
            )
        return self

    @model_validator(mode="after")
    def _validate_endpoint_shape(self) -> "OtlpExportConfig":
        if self.endpoint:
            normalize_otlp_endpoint(self.endpoint)
        return self

    @model_validator(mode="after")
    def _reject_standard_header_env(self) -> "OtlpExportConfig":
        """Own the header channel outright when export is enabled.

        The exporter resolves headers as ``headers or parse_env_headers(...)``,
        so an empty STM mapping hands the channel to
        ``OTEL_EXPORTER_OTLP_HEADERS`` / ``..._TRACES_HEADERS`` — bypassing
        :meth:`_validate_header_syntax`, and letting the SDK's parser log a
        malformed value verbatim while it constructs the exporter. Since that
        value is the one carrying the credential, STM refuses the variables
        rather than validating around them.

        This is the one place STM narrows the "standard OTel env fills what
        config does not" contract; TLS material, compression and the rest are
        untouched.
        """
        if not self.enabled:
            return self
        import os

        for name in ("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_HEADERS"):
            if os.environ.get(name):
                raise ValueError(
                    f"{name} is set, but STM owns the OTLP header channel when "
                    "otlp.enabled=true — the SDK would consume it without the "
                    "syntax check that keeps a malformed credential out of the "
                    "logs. Move it to MEMTOMEM_STM_OTLP__HEADERS and unset "
                    f"{name} (value withheld)."
                )
        return self

    @model_validator(mode="after")
    def _validate_header_syntax(self) -> "OtlpExportConfig":
        """Reject headers the HTTP layer would refuse — before it sees them.

        An `authorization` value carrying a newline passes every other check
        here, and is then rejected deep in the export path by a layer that
        quotes the offending value into an ERROR log. A credential logged in
        full is exactly what the rest of this block exists to prevent, so the
        syntax check happens at startup, where the failure can be reported
        without echoing anything.
        """
        for name, value in self.headers.items():
            if not name or not _HEADER_NAME_RE.fullmatch(name):
                raise ValueError(
                    "OtlpExportConfig.headers contains an invalid header name "
                    "(RFC 7230 token characters only; name and value withheld)."
                )
            if not _HEADER_VALUE_RE.fullmatch(value):
                # The name is withheld too: a credential is itself a valid
                # RFC 7230 token, so `headers={"<token>": "\n"}` would print
                # the secret while reporting that its value is malformed.
                raise ValueError(
                    "OtlpExportConfig.headers contains an invalid value — no "
                    "control characters, and no leading or trailing whitespace "
                    "(name and value withheld)."
                )
        return self

    @model_validator(mode="after")
    def _batch_fits_queue(self) -> "OtlpExportConfig":
        if self.max_export_batch_size > self.max_queue_size:
            raise ValueError(
                "OtlpExportConfig.max_export_batch_size "
                f"({self.max_export_batch_size}) must not exceed max_queue_size "
                f"({self.max_queue_size})."
            )
        return self

    @model_validator(mode="after")
    def _require_otlp_packages_when_enabled(self) -> "OtlpExportConfig":
        if self.enabled:
            from importlib.util import find_spec

            # find_spec raises ModuleNotFoundError when a *parent* package is
            # absent — which is the ordinary "extra not installed" case, so
            # treating it as anything but "missing" would replace this
            # actionable error with a traceback.
            def _absent(name: str) -> bool:
                try:
                    return find_spec(name) is None
                except (ModuleNotFoundError, ImportError, ValueError):
                    return True

            # ``requests`` is probed because ``observability/otlp.py`` imports
            # it to build the export session; it is not an OpenTelemetry module.
            missing = [
                name
                for name in (
                    "opentelemetry.sdk",
                    "opentelemetry.exporter.otlp.proto.http",
                    "requests",
                )
                if _absent(name)
            ]
            if missing:
                raise ValueError(
                    "OtlpExportConfig.enabled=true but required OTLP modules could not "
                    f"be found (missing: {', '.join(missing)}). Install the otlp "
                    "extra (e.g. `uv tool install --reinstall 'memtomem-stm[otlp]'` "
                    "or `pip install 'memtomem-stm[otlp]'`)."
                )
        return self


# A header name must be an RFC 7230 token. For values STM is deliberately
# *stricter* than the HTTP stack: visible ASCII plus space and horizontal tab,
# no leading or trailing whitespace. RFC 7230 also permits obs-text
# (\x80-\xff) and the requests stack accepts it, but a Latin-1 header value has
# no use here and narrowing the grammar keeps this check easy to reason about.
# What matters is the exclusion of CR and LF — the case that would otherwise
# reach a logger.
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_HEADER_VALUE_RE = re.compile(r"[\x21-\x7e]([\x20\x09\x21-\x7e]*[\x21-\x7e])?|")


def normalize_otlp_endpoint(endpoint: str) -> str:
    """Validate an OTLP/HTTP endpoint and return the traces URL to POST to.

    OpenTelemetry appends ``/v1/traces`` to ``OTEL_EXPORTER_OTLP_ENDPOINT``
    but uses ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` — and an endpoint passed
    to the exporter constructor — verbatim. STM takes a base URL *or* a full
    signal URL, so it applies that suffix itself: a path of ``""`` or ``/``
    becomes ``/v1/traces``, any other path is kept as given.

    Raises ``ValueError`` (surfacing as a startup config error) rather than
    letting a malformed URL become a permanent runtime export failure. The
    messages never echo the endpoint: a rejected URL is exactly the one most
    likely to carry the credential or token that got it rejected, and these
    errors are logged.
    """
    from urllib.parse import urlsplit, urlunsplit

    # Nothing derived from the endpoint is interpolated into any message
    # below — not the scheme, not the port, not a parser exception. urlsplit
    # embeds the netloc in its own errors (invalid IPv6, NFKC normalization),
    # and the port parser quotes the offending text, so both are caught and
    # re-raised generically rather than allowed to surface.
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        raise ValueError("OTLP endpoint is not a parseable URL (value withheld).") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("OTLP endpoint must use http or https (value withheld).")
    # ``is not None``, not truthiness: ``http://@host`` parses to an *empty*
    # username, which is still userinfo syntax and still not a valid endpoint.
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "OTLP endpoint must not embed credentials — put them in "
            "otlp.headers instead (value withheld)."
        )
    if parts.query or parts.fragment:
        raise ValueError("OTLP endpoint must not carry a query or fragment (value withheld).")
    # ``.port`` only validates when read; an out-of-range or non-numeric port
    # otherwise sails through to become a permanent connection failure.
    try:
        parts.port
    except ValueError:
        raise ValueError(
            "OTLP endpoint has an invalid port — must be an integer in 0-65535 (value withheld)."
        ) from None
    try:
        host = parts.hostname
    except ValueError:
        raise ValueError("OTLP endpoint has an invalid host (value withheld).") from None
    if not host:
        raise ValueError("OTLP endpoint must include a host (value withheld).")
    if any(char.isspace() for char in host):
        raise ValueError("OTLP endpoint host must not contain whitespace (value withheld).")
    path = parts.path if parts.path not in ("", "/") else "/v1/traces"
    # The transport logs its request line — `POST <path> HTTP/1.1` — at DEBUG
    # on every *successful* export, so a credential in the path is written out
    # in full by a logger STM does not own. Screening that logger would mean
    # mutating urllib3 process-wide for every library sharing it; refusing the
    # endpoint is the boundary STM actually controls. Credentials belong in
    # otlp.headers, which is validated and never logged.
    from urllib.parse import unquote

    from memtomem_stm.proxy.privacy import contains_sensitive_content

    # urllib3's successful-request DEBUG record renders `scheme://host:port
    # "METHOD path HTTP/1.1"`, so the host is as loggable as the path.
    for candidate in (path, unquote(path), parts.netloc, unquote(parts.netloc)):
        if contains_sensitive_content(candidate):
            raise ValueError(
                "OTLP endpoint looks like it carries a credential in its host "
                "or path — the HTTP transport logs both, so put it in "
                "otlp.headers instead (value withheld)."
            )
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class FormationConfig(BaseModel):
    """Review-first candidate submission to a capable memtomem core."""

    enabled: bool = False
    max_content_chars: int = Field(default=2000, ge=1, le=2000)


class HookCompressionConfig(BaseModel):
    """``mms hook`` built-in tool *output compression* settings (P1a — Bash).

    A gate **independent of surfacing**: compressing a built-in tool's output
    (via the PostToolUse ``updatedToolOutput`` field) replaces what the model
    reads, whereas surfacing only *appends* ``additionalContext``. Env keys are
    ``MEMTOMEM_STM_HOOK__COMPRESSION__<field>``.

    Scope is **Bash only** for now — compressing ``Read`` would break a later
    ``Edit`` whose ``old_string`` must match the file verbatim. The allowlist is
    intentionally hardcoded (not a Pydantic list field): pydantic-settings parses
    complex env values as JSON, so a comma-separated ``…__TOOLS=Bash,Grep`` would
    raise rather than split. The compression strategy is likewise fixed to
    ``TruncateCompressor`` (self-contained, no chunk-store callback)."""

    enabled: bool = False
    """Opt-in (default ``False``), mirroring ``proxy.enabled``. Because
    compression *replaces* model-visible output it ships dormant; enable with
    ``MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=1`` after the empirical hook test
    confirms the host honors ``updatedToolOutput`` for Bash. Takes effect only
    for a hook registered with an explicit ``--host claude``."""
    max_chars: int = Field(default=16000, gt=0)
    """Target character budget for the replacement ``stdout`` channel, and the
    threshold below which output is left untouched (only stdout longer than this
    is compressed). The sentinel prefix is reserved out of this budget; the
    compressor's own truncation suffix may still add a small, bounded overage, so
    treat it as a target rather than a hard ceiling. Matches the proxy's
    ``default_max_result_chars`` default."""
    min_retention: float = Field(default=0.65, ge=0.0, le=1.0)
    """Minimum fraction of the original stdout that a lossy native replacement
    may retain. Native PostToolUse hooks have no lossless continuation channel,
    so a result below this floor is passed through unchanged. Env:
    ``MEMTOMEM_STM_HOOK__COMPRESSION__MIN_RETENTION``."""


class HookConfig(BaseModel):
    """Built-in tool hook (``mms hook``) settings — Stage 2 daemon integration.

    Env keys are ``MEMTOMEM_STM_HOOK__<field>`` (note the double underscore for
    nesting). The pre-existing ``MEMTOMEM_STM_HOOK_SURFACE_TOOLS`` (single
    underscore) is a separate direct-read knob in ``cli/hook_cmd.py`` and is
    unaffected by this model."""

    use_daemon: bool = True
    """When ``True`` (the default), ``mms hook`` routes surfacing through the
    local daemon (warm LTM connection) instead of spawning a cold LTM subprocess
    per call. The daemon is auto-spawned on first use (see ``auto_spawn``), so no
    manual ``mms daemon start`` is needed. Set it false (e.g.
    ``MEMTOMEM_STM_HOOK__USE_DAEMON=0``) to opt out to the legacy cold
    in-process path. A hook command's ``--use-daemon``/``--no-daemon`` overrides this
    setting for that command; ``mms hook install`` writes one by default (not
    with ``--inherit-runtime-env``), and a command with neither follows this
    setting."""
    daemon_timeout_seconds: float = Field(default=2.5, gt=0.0, allow_inf_nan=False)
    """Per-request wall-clock budget for the hook→daemon round trip, and the
    effective ceiling on the LTM attempt inside it. Small and independent of the
    cold-path ``_hook_budget_seconds()`` backstop. Must be finite: this budget
    becomes the client deadline (``now + budget``), and ``+inf`` is not a big
    budget but a deadline the daemon can never enforce — it rejects one as
    unusable (#722), which would silently disable surfacing.

    The daemon reserves a response margin out of this deadline and hands the
    rest to the surfacing engine as its absolute deadline (queue/lock wait
    and the engine's own pre-work debit it before the LTM attempt starts), so
    a value **below** ``surfacing.timeout_seconds`` silently shortens every LTM
    attempt rather than letting it run its configured course. That is the
    intended precedence — the host is waiting on this hook — but it means
    ``surfacing.timeout_seconds`` is only reachable when this budget exceeds it
    plus overhead. If searches abort here, the fix is a faster LTM (or a
    deliberately larger budget, paid in host latency), not a larger
    ``timeout_seconds``: use ``mms doctor`` telemetry and the ``error_timeout``
    fault counters rather than assuming a warm search is sub-second."""
    fallback: Literal["skip", "cold"] = "skip"
    """What ``mms hook`` does when the daemon is unreachable. ``skip`` (default)
    degrades to ``{}`` immediately — the daemon exists precisely to avoid the
    ~6s cold start, so the default never pays it. ``cold`` falls back to the
    in-process surfacing path (still bounded by ``_hook_budget_seconds()``),
    preserving pre-daemon behavior for callers who prefer it."""
    auto_spawn: bool = True
    """When ``True`` (and ``use_daemon``), ``mms hook`` fire-and-forget spawns
    the daemon if none is running, so the *next* call is warm — no manual
    ``mms daemon start`` needed. Lock-guarded against duplicate warm daemons.
    Disable with ``MEMTOMEM_STM_HOOK__AUTO_SPAWN=0``. Client-only knob (like
    ``use_daemon``/``fallback``) — excluded from the daemon config fingerprint,
    so a daemon started with it off still matches an auto-spawning hook."""
    record_feedback_events: bool = False
    """Passed to the daemon's ``SurfacingEngine``. Gates the feedback loop,
    not event persistence: default ``False`` emits no ``stm_surfacing_feedback``
    rating prompt (the pure-hook path has no in-band channel for the model to
    return a rating) and skips the durable-demotion read; the daemon also
    forces auto-tune off in this mode. Surfacing telemetry is recorded either
    way whenever the dedup tracker exists: ``surfacing_events`` rows with
    ``server='builtin'`` and an ``hmac-sha256:`` digest query (the daemon forces
    ``persist_query_text=False``, so raw query text — e.g. a ``Bash`` command
    carrying secrets — never persists), so ``stm_surfacing_stats`` /
    ``mms stats`` / ``mms doctor`` reflect hook-path activity. See
    ``SurfacingEngine(record_feedback_events=...)``."""
    compression: HookCompressionConfig = Field(default_factory=HookCompressionConfig)
    """Built-in tool *output compression* (P1a — Bash). Independent of surfacing:
    see :class:`HookCompressionConfig`. Env: ``MEMTOMEM_STM_HOOK__COMPRESSION__*``."""
    metrics_enabled: bool = True
    """Record one per-call row (sizes + timings only, never tool input) with
    ``source='hook'`` for every native built-in tool call the hook sees. Default
    ``True`` makes otherwise-invisible native-tool spend measurable
    (`mms stats --source hook`). Deliberately independent of
    ``proxy.metrics.enabled`` so a hook-only deployment (proxy disabled) still
    gets metrics. The hook writes into the file named by
    ``proxy.metrics.db_path``, and when one of its writes triggers a trim, that
    trim applies ``proxy.metrics.max_history`` to the ``hook`` source, both as
    the hook's own environment-only settings resolve them (default
    ``~/.memtomem/proxy_metrics.db`` and 10000), not the proxy JSON's values; it
    shares metrics with the server when both open the same database file. Opt
    out with ``MEMTOMEM_STM_HOOK__METRICS_ENABLED=0``."""


def _is_loopback_host(host: str) -> bool:
    """True if ``host`` is a loopback bind target.

    Accepts the literal hostname ``localhost`` plus any loopback IP — the whole
    ``127.0.0.0/8`` range and IPv6 ``::1`` (incl. expanded / IPv4-mapped forms)
    — via :mod:`ipaddress`. Everything else (``0.0.0.0``, ``""`` which binds all
    interfaces, arbitrary hostnames) is non-loopback. Keyed on the address, not
    a fixed string allowlist, so legitimate loopback forms aren't false-rejected.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class DaemonConfig(BaseModel):
    """Local surfacing daemon (``mms daemon``) settings — Stage 2.

    Env keys are ``MEMTOMEM_STM_DAEMON__<field>``."""

    host: str = "127.0.0.1"
    """Loopback bind address. The daemon is local-only and authenticated by a
    per-start random token, not by network ACLs — never bind a non-loopback
    address. A non-loopback ``host`` (including ``0.0.0.0`` and ``""``, which
    bind every interface) is rejected unless ``allow_non_loopback`` is set."""
    allow_non_loopback: bool = False
    """Escape hatch for a deliberate non-loopback bind. Off by default so a
    stray ``MEMTOMEM_STM_DAEMON__HOST=0.0.0.0`` fails fast at config load
    instead of silently exposing the token-guarded daemon on a network
    interface. Set ``MEMTOMEM_STM_DAEMON__ALLOW_NON_LOOPBACK=true`` to override."""
    idle_timeout_seconds: float = Field(default=900.0, ge=0.0)
    """Shut the daemon (and its warm LTM child) down after this many seconds
    with no requests, so an abandoned coding session doesn't leak a
    multi-GB process forever. ``0`` disables idle shutdown (pin the process)."""
    max_pending_requests: int = Field(default=32, ge=1, le=1024)
    """Maximum number of hook or standalone surfacing requests admitted
    concurrently. Requests beyond this bound fail open immediately instead of
    building an unbounded queue behind the daemon's LTM session."""
    max_concurrent_ltm_ops: int = Field(default=4, ge=1, le=16)
    """How many admitted requests may hold the LTM session at once (#874).

    Admitted requests beyond this wait, and their client deadline keeps
    running while they do — which is the whole cost being bounded here. The
    daemon used to run exactly one at a time, so a burst charged each request
    the queue wait ahead of it: with a 2.5s client deadline, the fifth arrival
    behind four ~0.5s searches reached the engine with too little left, booked
    a timeout, and a few of those opened the circuit breaker for every tool.

    Set to ``1`` to restore that serialized daemon. That is the only value
    that restores it: measured against a stand-in core that serves searches
    serially, ``2`` degrades exactly like ``4`` -- the queue moves into the
    child and the tail overruns anyway, except that an overrun there is worse
    than a wait, because the RPC is cancelled mid-flight and the LTM's time is
    spent on an answer nobody reads. So this is a choice between ``1`` and a
    value the LTM can actually serve in parallel, not a dial to tune down.

    The default assumes a core that serves searches concurrently; it is not a
    measurement of any particular one. ``memtomem`` awaits its searches and
    offloads heavy SQLite work to threads, but parts of its query path are
    narrower than this bound — its ONNX embedder advertises
    ``preferred_concurrency = 1`` and runs a single-worker executor — so the
    end-to-end capacity is a property of the deployment, not of the async
    signature. Tune from ``queue.in_flight`` against ``queue.concurrency`` and
    the surface latency percentiles in ``mms daemon status``, not from this
    number.

    Values above ``max_pending_requests`` are equivalent to admission --
    nothing ever queues.

    Overlap only helps a burst of *distinct* queries. Identical concurrent
    ones still serialize on the engine's per-key stampede lock, which is what
    keeps them from running the same search several times over."""

    @model_validator(mode="after")
    def _reject_non_loopback_host(self) -> "DaemonConfig":
        if not self.allow_non_loopback and not _is_loopback_host(self.host):
            raise ValueError(
                f"DaemonConfig.host={self.host!r} is not a loopback address. The "
                "surfacing daemon is local-only and authenticated by a per-start "
                "token, not network ACLs, so a non-loopback bind exposes it on "
                "that interface. Set MEMTOMEM_STM_DAEMON__ALLOW_NON_LOOPBACK=true "
                "to override intentionally."
            )
        return self


class STMConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEMTOMEM_STM_",
        env_nested_delimiter="__",
        # A child model's `hide_input_in_errors` does not govern an error
        # raised on the *parent* field, so a whole block that fails to coerce
        # renders here verbatim — including `otlp.headers` and
        # `langfuse.secret_key`. These errors are logged (server.py) and
        # surfaced to MCP clients, so the setting belongs at the root.
        hide_input_in_errors=True,
    )

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "WARNING"
    log_file: Path | None = None
    """Opt-in rotating file log (#612), e.g. ``~/.memtomem/stm.log`` — set via
    ``MEMTOMEM_STM_LOG_FILE``. For an MCP-launched stdio server, stderr is
    captured (or dropped) by the client, so this is the diagnosable trail.
    Written in addition to stderr via a size-rotating handler (2 MiB × 3
    backups), file ``0o600`` / parent ``0o700`` per the data-at-rest
    convention. ``None`` (default) keeps stderr-only logging. Stored raw;
    ``expanduser()`` happens at the use site (like ``data_dir``)."""
    log_dependencies: bool = False
    """Let records below WARNING from loggers outside ``memtomem_stm`` — the
    MCP SDK, ``httpx``/``httpx2``, ``httpcore``, ``urllib3`` and the rest —
    through to the server's and the daemon's log handlers (#1086). Off by
    default because those lines carry text no STM call site rendered: upstream
    URLs with their query strings, the MCP session id, response headers and
    reason phrases, exception text, and whole MCP messages in both directions
    (tool arguments and results). Set via ``MEMTOMEM_STM_LOG_DEPENDENCIES``;
    read at startup, so a running daemon keeps the value it started with."""
    log_exception_text: bool = False
    """Render logged tracebacks with their exception messages, as the stdlib
    does, in the server's and the daemon's logs (#1086). Off by default: STM
    logs the frames and each exception's class and code, and withholds the
    text, because an upstream, the LTM server or an LLM provider writes it and
    can quote a URL query, a tool argument or part of a header back in it.
    The default also hides local detail — an ``OSError``'s path, a
    ``KeyError``'s key, notes, a ``SyntaxError``'s source text. Set via
    ``MEMTOMEM_STM_LOG_EXCEPTION_TEXT``; read at startup."""
    teardown_watchdog_seconds: float = Field(default=60.0, ge=0.0, allow_inf_nan=False)
    """Ceiling on shutdown before the process exits the hard way (#906), set via
    ``MEMTOMEM_STM_TEARDOWN_WATCHDOG_SECONDS``; ``0`` disables the backstop.

    Bounding the individual teardown steps is not the same as guaranteeing an
    exit: cancelling a wait does not stop the work, and a ``stop()`` that
    swallows cancellation outlives the wait itself. So this is the guarantee,
    armed only for the window between teardown starting and finishing.

    It ends the whole process. Set it to ``0`` when this server is embedded in
    a process it does not own, where that is not yours to do.

    The default clears the worst legitimate shutdown with room to spare: the
    proxy/engine/warm-up ceilings total 20s, the LTM adapter's own bounded join
    adds up to 7s (5s, then 2s after it cancels its owner) and the OTLP flush
    another 5s (its own default), so 32s is reachable
    by a slow-but-healthy teardown and is not a safe backstop. ``+inf`` is
    rejected rather than admitted as "never": it is not a bound, and it would
    silently turn the guarantee off."""
    parent_liveness_poll_seconds: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    """Interval for the parent-liveness backstop (#914), set via
    ``MEMTOMEM_STM_PARENT_LIVENESS_POLL_SECONDS``; ``0`` (the default) turns it
    off. POSIX-only. 30 is a sensible value where it is wanted.

    Every other shutdown path acts on an event — stdin EOF, a signal, a
    deadline. This one infers that the client is gone from being reparented,
    because a client that exits having leaked the stdin pipe's write end into a
    surviving descendant produces no event at all (#906 branch (b)).

    Off by default because the inference can be wrong and being wrong is
    expensive: a launcher that ``exec``-replaces itself keeps its pid and is
    safe, but a short-lived wrapper shell that spawns this server and exits
    reparents it while the real client is alive, and shutting down there costs a
    working session — worse than the leak it prevents. Prefer ``exec`` in the
    launcher over lowering this. The detached daemon runs its own lifespan and
    is unaffected either way."""
    parent_liveness_grace_seconds: float = Field(default=900.0, ge=0.0, allow_inf_nan=False)
    """How long the connection must have been silent before the parent-liveness
    backstop acts on a reparent, via
    ``MEMTOMEM_STM_PARENT_LIVENESS_GRACE_SECONDS``; ``0`` acts on the reparent
    alone. Ignored unless ``parent_liveness_poll_seconds`` is positive.

    This is what separates a leaked descriptor from a live client behind a
    wrapper launcher — the pipe cannot, since in both cases somebody still holds
    the write end. A live client keeps speaking MCP; a descendant that merely
    inherited a descriptor never does. A request in flight vetoes on its own,
    so a call longer than this window does not read as silence. The cost of the
    delay is nothing here: the failure being prevented is measured in days.

    It is also the only thing holding a server that was *born* reparented — one
    whose launcher backgrounded it and exited before it could look. There the
    baseline is already the reaper, so the change comparison can never fire and
    this window is the whole decision. A client that is quiet for all of it,
    including one that is itself PID 1, is shut down."""
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    surfacing: SurfacingConfig = Field(default_factory=SurfacingConfig)
    formation: FormationConfig = Field(default_factory=FormationConfig)
    langfuse: LangfuseConfig = Field(default_factory=LangfuseConfig)
    otlp: OtlpExportConfig = Field(default_factory=OtlpExportConfig)
    hook: HookConfig = Field(default_factory=HookConfig)
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)
    data_dir: Path = Path("~/.memtomem")

    advertise_observability_tools: bool = False
    """Whether the ``stm_admin`` MCP tool is advertised. It dispatches STM's
    eight observability/admin actions (``proxy_stats``, ``proxy_health``,
    ``proxy_cache_clear``, ``surfacing_stats``, ``selection_stats``,
    ``compression_stats``, ``progressive_stats``, ``tuning_recommendations``)
    behind one schema, so an eager-loading client (e.g. OpenAI Codex CLI) that
    turns it on pays for one tool, not eight. When ``False`` it is not
    registered. Set ``MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true`` to
    advertise it. Claude Code defers tool schemas via its own mechanism, so
    the flag costs nothing there either way. Read via env var
    ``MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS`` at server import time."""

    always_load_feedback_tool: bool = False
    """Whether ``stm_surfacing_feedback`` is advertised with
    ``_meta: {"anthropic/alwaysLoad": true}`` — a per-tool hint that Claude
    Code documents as loading that tool's schema upfront instead of deferring
    it behind tool search. The opt-in adds it to no other tool (proxied
    upstream tools keep the ``_meta`` their servers send). Whether other hosts read
    the key is not known, and the client's own deferral settings decide.
    Set ``MEMTOMEM_STM_ALWAYS_LOAD_FEEDBACK_TOOL=true`` in the STM server's
    environment; it is read once when ``server.main()`` starts, so a change
    needs a restart. Cost: in the owner's #1033 pilot the initial request's
    input total, cached input and host overhead included, was 657 tokens
    higher in every pair — that pilot's number, not a schema size."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Add the upstream-server completion source at the LOWEST precedence.

        A per-field override of a file-declared upstream server used to fail
        validation here, because the env fragment carries one field and no
        ``prefix`` (#835). The completion source hands the file's entry for
        those server names to the merge, below the environment, so env fields
        still win — see ``UpstreamServerCompletionSource`` for its scope.

        The hook's runtime flags (``host_runtime.hook_flags_scope``) are laid
        over the environment source's data here (:class:`_HookFlagsOverEnv`),
        so they outrank every form the environment can give the same field
        (#1537). The completion source still reads the environment source
        itself: the flags never touch ``proxy``.

        A value nested deeper than ``MAX_ENV_JSON_DEPTH``, or too deep for the
        JSON decoder, raises ``SettingsError`` from the environment and dotenv
        sources, not ``RecursionError``
        (``guard_env_decode_depth``, #1590), so every
        caller that handles a malformed value handles it too.
        """
        # The dotenv source is one too (``_env_file=`` reads the same values).
        for source in (env_settings, dotenv_settings):
            if isinstance(source, EnvSettingsSource):
                guard_env_decode_depth(source)
        # Wrapped once, so the build and the completion source read the same
        # environment: an empty ``config_path`` is unset in both (#1624).
        env_settings = _EmptyEnvConfigPathAsUnset(settings_cls, env_settings)
        flags = active_hook_flags()
        env_source = _HookFlagsOverEnv(settings_cls, env_settings, flags) if flags else env_settings
        return (
            init_settings,
            env_source,
            dotenv_settings,
            file_secret_settings,
            UpstreamServerCompletionSource(settings_cls, init_settings, env_settings),
        )

    def model_post_init(self, __context: object) -> None:
        # Propagate consumer_model from proxy to surfacing for model-aware defaults
        if self.proxy.consumer_model and not self.surfacing.consumer_model:
            self.surfacing.consumer_model = self.proxy.consumer_model


def stm_config_for_cli(config_path: str | Path | None = None) -> STMConfig:
    """``STMConfig`` built against the config file a CLI command resolved.

    A command's ``--config <path>`` lives in Click and never reaches a bare
    ``STMConfig()``, which resolves the file from
    ``MEMTOMEM_STM_PROXY__CONFIG_PATH`` or the field default — so the two can
    disagree about which file is in play (#839, visible since the completion
    source made construction file-dependent). ``None`` keeps the bare
    construction, where the env var governs. Who passes a path differs by
    caller class: diagnostic commands (doctor/health/stats) pass it only when
    Click reports a non-default source for ``--config`` — typed on the command
    line, or mapped via ``default_map`` (``_explicit_config_path``) — while
    registration (``_registration_command``) passes its path unconditionally,
    default included — that path is serialized into the managed entry's
    environment, so the policy must resolve against the same file. For a
    passed path the precedence is: that path > env ``CONFIG_PATH`` > field
    default.

    The path is injected as a **plain init dict**, which pydantic-settings
    deep-merges over the env fragment — env-provided ``proxy`` fields survive
    while ``config_path`` wins per-key, and the completion source reads init
    before env. A ``ProxyConfig`` instance would replace the field wholesale
    and silence the env, so never "tidy" this into one. The string stays raw
    (no ``expanduser``/``resolve``): the field is stored raw by convention and
    every consumer expands at the use site, matching how the env value
    arrives.
    """
    if config_path is None:
        return STMConfig()
    # The dict (not ProxyConfig) is load-bearing — see the docstring.
    return STMConfig(proxy={"config_path": str(config_path)})  # type: ignore[arg-type]


def log_stm_config_failure(
    exc: Exception, *, logger: logging.Logger, context: str, exc_info: bool = True
) -> None:
    """One consistent line for a failing bare ``STMConfig()`` construction (#847).

    Several CLI/daemon sites construct ``STMConfig()`` to read only the
    ``surfacing``/``hook`` subtree, but a validation failure anywhere (a broken
    ``MEMTOMEM_STM_PROXY__*`` override, say) fails the whole construction —
    and until this line existed, the hook degraded and the daemon died with no
    attributable trace. Names the implicated ``MEMTOMEM_STM_*`` var(s) via
    :func:`~memtomem_stm.proxy.config.env_var_hint_for_validation_error` —
    names only, never values (the attached traceback is covered by the root
    ``hide_input_in_errors``).

    Logging only: each caller keeps its own failure path (re-raise into an
    outer barrier, degrade to pass-through, exit non-zero). This line is for a
    failure nothing recovered from; one that :func:`load_env_stm_config`
    recovered from is reported by :func:`log_proxy_env_ignored` instead.

    ``exc_info=False`` is for sites that re-raise into a barrier which logs
    the traceback itself (the hook's pass-through guard): the hint line and
    the traceback then appear exactly once each instead of the traceback
    twice per tool call (#847 review round 1). When attaching, pass *exc*
    itself rather than ``True``: ``True`` captures whatever exception is
    ambient at call time — ``None`` outside an ``except`` block — not the
    one this line is reporting.

    Under the hook's runtime flags the hint names a flag the way its command
    sets it (:func:`hook_flags_hint`).
    """
    from memtomem_stm.utils.display import _disp

    logger.warning(
        "invalid MEMTOMEM_STM_* configuration while %s%s",
        context,
        # The names are the operator's own variables, and one can carry a
        # newline or a bidi control that would forge or reorder the line (#1166).
        _disp(hook_flags_hint(exc, active_hook_flags())),
        exc_info=exc if exc_info else None,
    )


_PROXY_ENV_NAME = "memtomem_stm_proxy"
"""The ``proxy`` field's variable under ``STMConfig``'s prefix, lower-cased the
way pydantic-settings stores names when ``case_sensitive`` is off."""


def _is_proxy_env_name(name: str) -> bool:
    lowered = name.lower()
    return lowered == _PROXY_ENV_NAME or lowered.startswith(_PROXY_ENV_NAME + "__")


class _ProxyEnvIgnoredSTMConfig(STMConfig):
    """``STMConfig`` built as if no ``MEMTOMEM_STM_PROXY*`` variable were set.

    Only :func:`load_env_stm_config` builds it. The filter applies to the env
    source's own snapshot, and ``UpstreamServerCompletionSource`` reads the env
    through that same source, so it has nothing to complete and reads no file.
    """

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Any other source type is left alone: the rebuild then sees the same
        # proxy variables, fails the same way, and the original error is raised.
        if isinstance(env_settings, EnvSettingsSource):
            env_settings.env_vars = {
                name: value
                for name, value in env_settings.env_vars.items()
                if not _is_proxy_env_name(name)
            }
        return super().settings_customise_sources(
            settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
        )


@dataclass(frozen=True)
class EnvSTMConfigLoad:
    """A bare env ``STMConfig`` and, when it is degraded, the error behind it.

    ``proxy_error`` set means every ``MEMTOMEM_STM_PROXY*`` variable was
    ignored: ``config.proxy`` is at its defaults, valid proxy variables
    included, and so is anything derived from it (``model_post_init``'s
    ``consumer_model`` hand-off to ``surfacing``).
    """

    config: STMConfig
    proxy_error: ValidationError | SettingsError | None = None


HOOK_FLAG_ENV_NAMES = HOOK_FLAG_NAMES
"""The variables ``mms hook`` names from its command's flags
(``host_runtime.runtime_env_overrides``), spelled as it spells them: the only
names a :func:`load_env_stm_config` ``env_overlay`` carries (a
``host_runtime.hook_flags_scope`` may also carry the MCP server's,
``host_runtime.RUNTIME_FLAG_NAMES``). Doctor's hook route reads them only
through that build; the route itself follows the command's daemon flag
directly when it has one, as the hook does (#1501)."""


def _flag_path(name: str) -> tuple[str, str]:
    """``MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS`` → ``("surfacing", "timeout_seconds")``."""
    block, _, field = name[len("MEMTOMEM_STM_") :].lower().partition("__")
    return block, field


class _EmptyEnvConfigPathAsUnset(PydanticBaseSettingsSource):
    """The environment source's data with an empty ``proxy.config_path`` dropped (#1624).

    Settings coerced ``MEMTOMEM_STM_PROXY__CONFIG_PATH=`` to ``Path(".")``, the
    working directory, while the CLI resolved the same environment to the
    default file. Dropping the value here makes the build fall back to the
    field default, as if the variable were unset — the rule
    :func:`~memtomem_stm.proxy.config.drop_empty_env_config_path` states, which
    the overlay applies too. Only the process environment is wrapped: no
    shipped entry point builds ``STMConfig`` with ``_env_file=``, so the dotenv
    source is left as it is.
    """

    def __init__(
        self, settings_cls: type[BaseSettings], env_settings: PydanticBaseSettingsSource
    ) -> None:
        super().__init__(settings_cls)
        self._env_settings = env_settings

    def _set_current_state(self, state: dict[str, Any]) -> None:
        super()._set_current_state(state)
        self._env_settings._set_current_state(state)

    def _set_settings_sources_data(self, states: dict[str, dict[str, Any]]) -> None:
        super()._set_settings_sources_data(states)
        self._env_settings._set_settings_sources_data(states)

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        data = self._env_settings()
        proxy = data.get("proxy")
        if not isinstance(proxy, dict):
            return data
        cleaned = drop_empty_env_config_path(proxy)
        if cleaned is proxy:
            return data
        if not cleaned and not self._other_proxy_vars():
            # The empty path was all the environment said about ``proxy``: no
            # block at all, as with the variable unset (``model_fields_set``).
            return {key: value for key, value in data.items() if key != "proxy"}
        # Something else stated the block — a bare ``MEMTOMEM_STM_PROXY``
        # payload, ``{}`` included, or another field — so it stays stated.
        return {**data, "proxy": cleaned}

    def _other_proxy_vars(self) -> bool:
        """Whether a variable other than a ``CONFIG_PATH`` spelling addresses ``proxy``.

        Read from the wrapped source's own variables, which settings has already
        lower-cased, so every spelling it honors is seen. A source that does not
        expose them answers ``True``: keeping a stated block is the safe side.
        """
        env_vars = getattr(self._env_settings, "env_vars", None)
        if not isinstance(env_vars, Mapping):
            return True
        block = _PROXY_ENV_BARE.lower()
        path_var = f"{block}__config_path"
        return any(
            isinstance(name, str)
            and name != path_var
            and (name == block or name.startswith(f"{block}__"))
            for name in env_vars
        )


class _HookFlagsOverEnv(PydanticBaseSettingsSource):
    """The environment source's data with the hook's flags laid over it (#1537).

    The environment source has already folded names and decoded each block's
    JSON when this runs, so a flag replaces the field however the environment
    spelled it: a later flat spelling, a case variant of the field in the
    block's JSON, or a ``null`` block (which the source drops, flat children
    included) all lose to it. A ``null`` stays a ``null`` for every other child:
    only the flag's own field is added. A block that decoded to something other
    than an object (``[]``, a string) is left as it is, so its error stands.
    Values stay strings, as a flat variable's would.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        env_settings: PydanticBaseSettingsSource,
        flags: Mapping[str, str],
    ) -> None:
        super().__init__(settings_cls)
        self._env_settings = env_settings
        self._flags = dict(flags)

    def _set_current_state(self, state: dict[str, Any]) -> None:
        super()._set_current_state(state)
        self._env_settings._set_current_state(state)

    def _set_settings_sources_data(self, states: dict[str, dict[str, Any]]) -> None:
        super()._set_settings_sources_data(states)
        self._env_settings._set_settings_sources_data(states)

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        data = dict(self._env_settings())
        for name, value in self._flags.items():
            block, field = _flag_path(name)
            current = data.get(block)
            if current is None:
                data[block] = {field: value}
            elif isinstance(current, dict):
                data[block] = {**current, field: value}
        return data


def hook_flag_environ(environ: Mapping[str, str], flags: Mapping[str, str]) -> dict[str, str]:
    """*environ* as a build under *flags* reads it for naming variables: each
    flag named as the command spells it, its other spellings left out because
    the flag outranks them."""
    folded = {name.lower() for name in flags}
    return {
        **{name: value for name, value in environ.items() if name.lower() not in folded},
        **flags,
    }


def hook_flags_hint(
    exc: Exception, flags: Mapping[str, str], environ: Mapping[str, str] | None = None
) -> str:
    """:func:`~memtomem_stm.proxy.config.env_var_hint_for_validation_error` for a
    build under the hook's *flags*, names only.

    Each error is attributed on its own. One at a flag's own field names that
    flag alone: the flag supplied the rejected value, and a ``null`` or JSON
    parent block that supplied nothing there is not named. Any other error is
    attributed to the environment as the build read it
    (:func:`hook_flag_environ`), so a model-level error under a flag's block
    names the flag as the command spells it, not a spelling it outranked."""
    return _implicated_hint(_flag_names_implicated(exc, flags, environ))


def server_flags_hint(
    exc: Exception, flags: Mapping[str, str], environ: Mapping[str, str] | None = None
) -> str:
    """:func:`hook_flags_hint` for the MCP server's build under the flags of
    ``host_runtime.SERVER_FLAGS_CHANNEL_ENV`` (#1544): a flag is named as the
    channel's key (``MEMTOMEM_STM_SERVER_FLAGS[<name>]``), because the flat
    variable of that name is outranked and editing it changes nothing. Every
    other variable is named as :func:`hook_flags_hint` names it."""
    from memtomem_stm.cli.host_runtime import SERVER_FLAGS_CHANNEL_ENV

    named = _flag_names_implicated(exc, flags, environ)
    return _implicated_hint(
        {f"{SERVER_FLAGS_CHANNEL_ENV}[{name}]" if name in flags else name for name in named}
    )


def _flag_names_implicated(
    exc: Exception, flags: Mapping[str, str], environ: Mapping[str, str] | None
) -> set[str]:
    from memtomem_stm.proxy.config import implicated_env_vars

    env = os.environ if environ is None else environ
    paths = {_flag_path(name): name for name in flags}
    named: set[str] = set()
    if isinstance(exc, ValidationError):
        for err in exc.errors():
            loc = tuple(str(part) for part in err.get("loc", ()))
            if len(loc) == 2 and (loc[0], loc[1]) in paths:
                named.add(paths[(loc[0], loc[1])])
    named |= implicated_env_vars(exc, hook_flag_environ(env, flags), skip_locs=frozenset(paths))
    return named


def _implicated_hint(named: set[str]) -> str:
    if not named:
        return ""
    return " (env var(s) implicated: " + ", ".join(sorted(named)) + ")"


def load_env_stm_config(env_overlay: Mapping[str, str] | None = None) -> EnvSTMConfigLoad:
    """Bare ``STMConfig()`` for the readers that never touch ``proxy`` (#847).

    The hook and the daemon read ``surfacing``, ``hook`` and ``daemon``. A
    broken ``MEMTOMEM_STM_PROXY*`` variable used to fail their whole
    construction: the hook passed every tool output through and the daemon
    would not start. When the bare construction fails, this builds once more
    with every proxy variable removed. If that succeeds, the failure belonged
    to ``proxy`` alone and the degraded config is returned with the original
    error. If it fails too, the original error is raised, without the
    retry's attached. An environment with no proxy variable is not retried:
    there is nothing to remove, so a retry could only succeed because the
    environment changed in between.

    Only ``ValidationError`` and ``SettingsError`` are retried; anything else
    propagates as it is. Commands that serialize or serve the proxy subtree
    (registration, the MCP server) keep the strict construction.

    ``env_overlay`` builds with those flags applied as the hook applies its
    command's (``host_runtime.hook_flags_scope``), without touching the
    environment: ``mms doctor`` builds the hook's config this way (#1494).
    ``{}`` builds with no flags, also inside an enclosing scope; ``None``
    keeps whatever scope is active, which is how the hook's own builds get
    theirs. It accepts only :data:`HOOK_FLAG_ENV_NAMES`, and raises
    ``ValueError`` for any other name.
    """
    unknown = sorted(set(env_overlay or ()) - HOOK_FLAG_ENV_NAMES)
    if unknown:
        raise ValueError(f"env_overlay accepts only the hook's flag variables, not {unknown}")
    scope = nullcontext() if env_overlay is None else hook_flags_scope(env_overlay)
    with scope:
        try:
            return EnvSTMConfigLoad(STMConfig())
        except (ValidationError, SettingsError) as exc:
            if not any(_is_proxy_env_name(name) for name in os.environ):
                raise
            try:
                config = _ProxyEnvIgnoredSTMConfig()
            except (ValidationError, SettingsError):
                raise exc from None
            return EnvSTMConfigLoad(config, exc)


def log_proxy_env_ignored(
    exc: Exception, *, logger: logging.Logger, context: str, exc_info: bool = False
) -> None:
    """The line for a load :func:`load_env_stm_config` recovered from.

    Names the implicated variable(s) the way :func:`log_stm_config_failure`
    does, names only. No traceback by default: nothing failed, and the hook
    would otherwise print one per tool call.
    """
    from memtomem_stm.utils.display import _disp

    logger.warning(
        "invalid MEMTOMEM_STM_PROXY* configuration ignored while %s; proxy settings at defaults%s",
        context,
        _disp(hook_flags_hint(exc, active_hook_flags())),
        exc_info=exc if exc_info else None,
    )

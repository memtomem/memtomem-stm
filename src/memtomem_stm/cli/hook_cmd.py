"""``mms hook`` — bridge a host's built-in tool calls into STM's surfacing.

Claude Code (and compatible hosts) invoke a ``PostToolUse`` hook as a plain
command: the hook payload arrives as JSON on **stdin** and the hook replies
with JSON on **stdout**. This subcommand reads that payload, runs STM's
proactive memory surfacing over the built-in tool's output, and — when
relevant LTM memories are found — returns them through ``additionalContext``
so the host appends them next to the tool result the model reads.

Two stages, two hook fields. *Surfacing* appends ``additionalContext`` (the
side-effect-free play). *Compression* (P1a) *replaces* a built-in tool's output
via ``updatedToolOutput`` and is **Bash-only and opt-in**
(``MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=1``) and runs only when the hook is
registered with an explicit ``--host claude`` (an ``auto`` registration cannot tell
Claude from Codex, so it never replaces output; on a call compression would
have attempted it reports the refusal through ``systemMessage`` instead, #1437):
for the built-in Bash tool the
value must be a structured object mirroring the tool result, so we clone the
original ``tool_response`` and shrink only its ``stdout`` channel (preserving
``stderr`` / exit / ``interrupted`` / ``isImage`` verbatim). Compression stays
Bash-only because replacing ``Read`` would break a later ``Edit`` whose
``old_string`` must match the file verbatim. The two halves merge into one
``hookSpecificOutput`` (:func:`_orchestrate` / :func:`_build_hook_output`).

Tool scope: we only surface for **read-like** built-in tools, gated on STM's
host-agnostic *canonical* tool name (:data:`_DEFAULT_SURFACE_TOOLS` — ``read /
grep / glob / shell``, overridable via ``MEMTOMEM_STM_HOOK_SURFACE_TOOLS``).
Each host adapter maps its native names (Claude ``Read``/``Bash``) to the
canonical vocabulary, so this one allowlist works across hosts. It is enforced
here rather than relying on the host's hook ``matcher`` (a too-broad matcher
would otherwise feed Write/Edit through) — surfacing on a write is semantically
wrong, and a write's inputs (file contents, ``old_string``/``new_string``)
should never become a search query. To keep extracted queries (which for
``Bash`` may include secret-bearing commands) off disk, this MVP path runs
**without** the feedback store, so no query text is persisted; the feedback
loop, cross-session dedup, and a privacy gate for ingestion arrive with the
daemon stage (P2/Stage D).

Hard rule — a hook must never disrupt the host. This command **always exits
0** and, on any malformed input, timeout, or internal error, emits an empty
object ``{}`` so the original tool result passes through untouched. Disabled
surfacing only drops ``additionalContext``; the compression stage, and its
refusal notice, still run. The one addition is a ``systemMessage`` reporting a compression
refusal found before a failure that the per-call barrier catches, a timeout
included (#1437); the tool result still passes through. A ``BaseException``
that reaches the outermost barrier still emits ``{}``.

Register by hand in Claude Code ``settings.json``::

    {"hooks": {"PostToolUse": [
      {"matcher": "Read|Grep|Glob|Bash",
       "hooks": [{"type": "command", "command": "mms hook --host claude"}]}]}}

``mms hook install --host claude --apply`` writes the registration for you
(without ``--apply`` it previews it): the same block under the
``memtomem-stm`` name, with its runtime flags. Install manages only the block
it writes, so one registered by hand, like the example above, stays in place
beside it.

Performance — daemon by default: surfacing routes through the local daemon
(``HookConfig.use_daemon`` defaults ``True``), a warm LTM connection that turns
each call into a sub-second round trip. The daemon is auto-spawned on first use
(``auto_spawn``), so the first call typically returns ``{}`` while it warms up
and later calls hit the warm process. The legacy in-process path spawns a fresh
LTM MCP child per call, whose cold start (embedding + reranker model load)
measured ~6s here — exceeding the default ``surfacing.timeout_seconds`` of 3.0,
so it usually times out to ``{}``. Opt out with ``--no-daemon`` on the hook
command. A command with neither ``--use-daemon`` nor ``--no-daemon`` follows
``hook.use_daemon`` in any form the settings read
(``MEMTOMEM_STM_HOOK__USE_DAEMON=0``,
``MEMTOMEM_STM_HOOK='{"use_daemon": false}'``); a command with either flag
ignores it. A first ``mms hook install`` writes one of the two flags from
``hook.use_daemon`` in its own environment (``--use-daemon`` by default); a
reinstall keeps the flag the existing command has, so an installed hook
changes mode through ``mms hook install --daemon``/``--no-daemon``, through
``--inherit-runtime-env`` (no flag written, the settings decide), or by
editing the flag. When the daemon is unreachable the hook
degrades per ``HookConfig.fallback`` — ``skip`` (default) returns ``{}``,
``cold`` runs the in-process path. To exercise the cold path directly, run
the hook with ``--no-daemon`` (or with no daemon flag and ``hook.use_daemon``
set false, e.g. ``MEMTOMEM_STM_HOOK__USE_DAEMON=0``), raise
``MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS`` (e.g. 8) and lower
``MEMTOMEM_STM_SURFACING__MIN_RESPONSE_CHARS``, accepting the per-call latency.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import sys
from contextlib import contextmanager, suppress
from dataclasses import replace
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator, TextIO

import click

from memtomem_stm.cli._display import _disp
from memtomem_stm.cli._text_stdout import install_text_stdout
from memtomem_stm.cli.hook_adapter import (
    CANONICAL_TOOLS,
    READLIKE_SURFACE_TOOLS,
    canonicalize_tool_token,
    detect_host,
    get_adapter,
    known_hosts,
)
from memtomem_stm.cli.host_runtime import (
    HostRuntimePolicy,
    UnwritableDeadlineError,
    _parse_bool,
    format_seconds,
    hook_command_words,
    hook_flags_scope,
    resolve_host_runtime_policy,
    runtime_env_overrides,
    writable_seconds,
)
from memtomem_stm.utils.loop_exceptions import new_redacting_loop

if TYPE_CHECKING:
    from pathlib import Path

    from memtomem_stm.cli.hook_adapter import CanonicalHookCall, HostHookAdapter
    from memtomem_stm.cli.host_runtime import OwnedHookCommand
    from memtomem_stm.config import EnvSTMConfigLoad, HookCompressionConfig, STMConfig
    from memtomem_stm.surfacing.config import SurfacingConfig

logger = logging.getLogger(__name__)

# Delimiters emitted by ``SurfacingFormatter`` around the injected block. We
# slice this back out so ``additionalContext`` carries only the memories, not
# a duplicate of the tool output the engine was handed as ``response_text``.
_SURFACED_OPEN = "<surfaced-memories>"
_SURFACED_CLOSE = "</surfaced-memories>"

# Read-like built-in tools we surface against, named in STM's canonical
# vocabulary (``HostHookAdapter.native_tool_map``), so one allowlist covers
# every host: Claude ``Read`` and a future host's ``ReadFile`` both canonicalize
# to ``read``. ``web_fetch`` / ``write`` / ``edit`` are deliberately excluded —
# surfacing on a write is semantically wrong and a write's inputs must never
# become a search query (see module docstring). Defined in ``hook_adapter`` (beside
# the canonical vocabulary) so ``hook_hosts``'s per-host install matcher and this
# allowlist share one source — see :data:`READLIKE_SURFACE_TOOLS`.
_DEFAULT_SURFACE_TOOLS = READLIKE_SURFACE_TOOLS

# Unique marker prepended to compressed ``stdout`` so a re-fired hook recognizes
# its own output and no-ops (idempotency). Detected as a *prefix* only (see
# :func:`_already_compressed`) — never via ``TruncateCompressor``'s generic
# markers (``(truncated`` / ``(original:`` / ``… omitted``), and never by a bare
# substring match: self-referential output (``git log`` / ``grep`` / ``cat`` over
# STM's own source, history, or docs that mention this sentinel) would otherwise
# falsely suppress compression of the whole result.
_COMPRESS_SENTINEL = "⟦stm-compressed⟧"

# Hard cap on the ``tool_response_text`` forwarded to surfacing, independent of
# the compression budget. Keeps a multi-MB built-in *result* from overflowing the
# daemon's ``MAX_MESSAGE_BYTES`` (4 MiB) wire frame even when compression is
# disabled or no-ops. Comfortably below 4 MiB after JSON escaping; surfacing only
# needs enough text to clear its ``min_response_chars`` gate (the query comes from
# ``tool_input``), so capping costs nothing for relevance.
#
# Scope: this caps the *response* channel only — the read-like default allowlist
# (read/grep/glob/shell) has a tiny ``tool_input`` (a path/pattern/command), so
# the frame stays bounded. If an operator adds ``write``/``edit`` to
# ``MEMTOMEM_STM_HOOK_SURFACE_TOOLS``, a multi-MB ``tool_input`` (file contents /
# ``new_string``) is sent uncapped and may exceed the frame — that degrades
# safely (the daemon's ``readline`` ``limit`` drops the oversized frame, the hook
# gets ``None`` and returns ``{}``, tool output passes through), it does not
# disrupt the host.
_SAFE_DAEMON_BUDGET = 256 * 1024

# Connect + busy timeout for the best-effort native-tool metrics write. The hook
# runs synchronously inside the host's PostToolUse, so a locked shared
# ``proxy_metrics.db`` (e.g. the live ``mms`` server writing) must fast-fail and
# degrade to "no row" rather than stall the tool call up to the store's shared
# 3000 ms busy timeout. Generous vs. a sub-ms WAL write, tiny vs. host latency.
_METRICS_BUSY_TIMEOUT_MS = 250

_UNSAFE_SURFACE_TOOLS = frozenset({"write", "edit"})


def _surface_tools() -> frozenset[str]:
    """Allowlist of *canonical* tool names to surface for, overridable via env.

    ``MEMTOMEM_STM_HOOK_SURFACE_TOOLS`` is a comma-separated list. Tokens are
    resolved through :func:`~memtomem_stm.cli.hook_adapter.canonicalize_tool_token`,
    which accepts a canonical name (``read,grep,glob,shell,web_fetch,write,edit``)
    or — for back-compat with the pre-canonical spelling — a host's native name
    (Claude ``Read`` / ``Bash`` → ``read`` / ``shell``). An unrecognized token is
    logged and dropped rather than silently producing an allowlist that matches
    nothing. Unset / all-blank falls back to :data:`_DEFAULT_SURFACE_TOOLS`; an
    explicit list whose every token is unrecognized resolves to an empty
    allowlist (honors the operator's restriction — we warned), never the default.
    """
    raw = os.environ.get("MEMTOMEM_STM_HOOK_SURFACE_TOOLS")
    if not raw:
        return _DEFAULT_SURFACE_TOOLS
    tools: set[str] = set()
    saw_token = False
    for token in (t.strip() for t in raw.split(",")):
        if not token:
            continue
        saw_token = True
        canonical = canonicalize_tool_token(token)
        if canonical is None:
            logger.warning(
                "MEMTOMEM_STM_HOOK_SURFACE_TOOLS: ignoring unrecognized tool %r "
                "(use canonical names: %s)",
                token,
                ", ".join(sorted(CANONICAL_TOOLS)),
            )
            continue
        if canonical in _UNSAFE_SURFACE_TOOLS:
            logger.warning(
                "MEMTOMEM_STM_HOOK_SURFACE_TOOLS: refusing mutating tool %r; "
                "write/edit inputs are never valid surfacing queries",
                token,
            )
            continue
        tools.add(canonical)
    if tools:
        return frozenset(tools)
    # All-blank env is unset-equivalent → default. A non-blank list that resolved
    # to nothing was an explicit (if mistaken) restriction → empty allowlist.
    return frozenset() if saw_token else _DEFAULT_SURFACE_TOOLS


def _hook_budget_seconds(surfacing_timeout_seconds: float) -> float:
    """Outer backstop for the hook's whole surfacing call.

    ``SurfacingEngine`` bounds its own LTM search via
    ``surfacing.timeout_seconds``; this guards the call around that window too
    (e.g. tearing down a wedged LTM subprocess), so the eight seconds above
    that timeout also cover whatever the call spends before and after the
    search. Sized to sit above the timeout so raising it to beat LTM cold start
    isn't silently clipped.

    Pass the built config's value, which is positive and finite. The
    variable's text can differ from what the build reads, so it is not read
    here (#1573).

    The result is when cancellation is requested, not a ceiling on the process:
    cleanup the cancelled call runs, and a worker thread it started, can
    outlast it.
    """
    return max(surfacing_timeout_seconds + 8.0, 12.0)


def _tool_response_to_text(tool_response: Any) -> str:
    """Best-effort flatten of a built-in tool's output to a single string.

    The surfaced *query* is derived from ``tool_input`` (the file path /
    pattern / command), so this text matters mainly for surfacing's size gate
    (``min_response_chars``). Shapes differ per tool and per host version, so
    stay permissive: strings pass through; dicts surrender common text-ish
    fields (``stdout``/``stderr``/``content``/``text``/``output``/``result``)
    or fall back to a JSON dump; lists join their flattened parts.
    """
    if tool_response is None:
        return ""
    if isinstance(tool_response, str):
        return tool_response
    if isinstance(tool_response, list):
        return "\n".join(_tool_response_to_text(part) for part in tool_response)
    if isinstance(tool_response, dict):
        parts = [
            value
            for key in ("stdout", "stderr", "content", "text", "output", "result")
            if isinstance(value := tool_response.get(key), str) and value
        ]
        if parts:
            return "\n".join(parts)
        try:
            return json.dumps(tool_response, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(tool_response)
    return str(tool_response)


def _bash_stdout(tool_response: Any) -> tuple[str, dict[str, Any]] | None:
    """Extract the compressible ``stdout`` channel of a Bash tool result.

    Returns ``(stdout_text, original_dict)`` only when ``tool_response`` is a
    dict carrying a string ``stdout`` — so the caller can clone the dict and
    replace just that field, preserving ``stderr`` / exit / ``interrupted`` /
    ``isImage`` verbatim. ``None`` for any other shape.

    We deliberately do **not** handle a plain-string ``tool_response``: for the
    built-in Bash tool ``updatedToolOutput`` must be a structured object
    mirroring the tool result, so a bare string would be ignored by the host
    (silently leaving the original output visible). An unknown shape is left
    untouched rather than replaced with something the host rejects. Unlike
    :func:`_tool_response_to_text` this never folds ``stderr`` into the
    compressible channel — replacement must not lose or merge the error stream.
    """
    if isinstance(tool_response, dict):
        stdout = tool_response.get("stdout")
        if isinstance(stdout, str):
            return stdout, tool_response
    return None


def _already_compressed(text: str) -> bool:
    """Whether ``text`` is *our own* prior compression output (idempotency).

    The sentinel is always written as a prefix (``prefix + compressed`` in
    :func:`maybe_compress_builtin`), so the check is anchored to the start of the
    text. A bare ``in`` substring match false-positives on any tool output that
    merely *mentions* the sentinel — e.g. ``git log`` / ``grep`` / ``cat`` over
    STM's own source, history, or docs — silently skipping compression of the
    whole result.
    """
    return text.startswith(_COMPRESS_SENTINEL)


@dataclass(frozen=True, slots=True)
class BuiltinCompressionOutcome:
    status: str
    replacement: dict[str, Any] | None = None
    original_chars: int = 0
    compressed_chars: int = 0


@dataclass(frozen=True, slots=True)
class _CompressionCandidate:
    """A shell result that passed every gate :func:`compress_builtin` checks
    before it runs the compressor: what remains is the compressor itself and
    the ``min_retention`` guard on its result."""

    stdout: str
    original: dict[str, Any]


_COMPRESS_PREFIX = f"{_COMPRESS_SENTINEL}\n"


def _compression_candidate(
    call: "CanonicalHookCall", cfg: "HookCompressionConfig"
) -> BuiltinCompressionOutcome | _CompressionCandidate:
    """The gates of :func:`compress_builtin` that need no compressor run.

    Returns the early outcome when a gate stops the call, otherwise the
    candidate. Cost is bounded by the size checks — it never scans ``stdout``
    beyond the sentinel prefix — so the refused-replacement path in
    :func:`_orchestrate` can ask "would compression have been attempted?"
    without paying for an attempt. Unguarded itself: both callers
    (:func:`compress_builtin`, :func:`_would_attempt_compression`) catch.
    """
    if not cfg.enabled:
        return BuiltinCompressionOutcome("disabled")
    if call.event_type != "PostToolUse":
        return BuiltinCompressionOutcome("ineligible_event")
    if call.canonical_tool != "shell":
        return BuiltinCompressionOutcome("ineligible_tool")
    extracted = _bash_stdout(call.tool_response)
    if extracted is None:
        return BuiltinCompressionOutcome("unsupported_shape")
    stdout, original = extracted
    explicit_error = original.get("isError") is True or original.get("is_error") is True
    interrupted = original.get("interrupted") is True
    image = original.get("isImage") is True or original.get("is_image") is True
    exit_code = original.get("exitCode", original.get("exit_code"))
    nonzero_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
    if explicit_error or interrupted or image or nonzero_exit:
        return BuiltinCompressionOutcome("unsafe_result", original_chars=len(stdout))
    if len(stdout) <= cfg.max_chars or _already_compressed(stdout):
        status = "already_compressed" if _already_compressed(stdout) else "below_threshold"
        return BuiltinCompressionOutcome(status, original_chars=len(stdout))
    persisted_path = original.get("persistedOutputPath")
    if isinstance(persisted_path, str) and persisted_path:
        # Claude Code saved the full output to a file, and the model gets its
        # preview and that path whatever the hook returns. A replacement would
        # only change the preview's text and record a saving that never happened.
        return BuiltinCompressionOutcome("host_persisted", original_chars=len(stdout))
    if cfg.max_chars <= len(_COMPRESS_PREFIX):
        # A budget that cannot even hold the sentinel cannot produce a
        # meaningful replacement — prepending anyway would EXPAND the
        # configured cap many-fold (max_chars=1 → ~18 chars of sentinel).
        # Leave the output unchanged instead.
        return BuiltinCompressionOutcome("budget_too_small", original_chars=len(stdout))
    return _CompressionCandidate(stdout, original)


def compress_builtin(
    call: "CanonicalHookCall", cfg: "HookCompressionConfig"
) -> BuiltinCompressionOutcome:
    """Compress a shell tool's ``stdout`` for the PostToolUse ``updatedToolOutput``.

    Returns the value to place in ``updatedToolOutput`` — a dict mirroring the
    original shell ``tool_response`` with only ``stdout`` shrunk (every other
    field preserved verbatim) — or ``None`` to leave the tool output untouched.
    Only structured shell results are handled (see :func:`_bash_stdout`).
    **Never raises.**

    Gate (:func:`_compression_candidate`): ``cfg.enabled`` + PostToolUse +
    ``canonical_tool == "shell"`` + a safe result + ``stdout`` longer than
    ``cfg.max_chars`` + not already compressed + not saved to a file by the
    host + a budget that holds the sentinel. The strategy is fixed to
    :class:`TruncateCompressor` (self-contained — no chunk-store callback,
    unlike SELECTIVE/HYBRID/PROGRESSIVE, whose retrieval tools live in the
    separate ``mms`` server process). ``cfg.max_chars`` budgets the *whole*
    replacement stdout: the sentinel prefix is reserved out of the compressor's
    budget so the result stays at/near the configured size. The caller gates
    this on the adapter's ``can_replace_output`` (compression ports only to
    Claude), so this is reached only for a host that honors ``updatedToolOutput``.
    """
    try:
        candidate = _compression_candidate(call, cfg)
        if isinstance(candidate, BuiltinCompressionOutcome):
            return candidate
        stdout, original = candidate.stdout, candidate.original

        # Lazy import: keep ``mms hook --help`` and the no-op path off the
        # compression module's import cost.
        from memtomem_stm.proxy.compression import TruncateCompressor

        # Reserve the sentinel prefix out of the budget so sentinel + body stays
        # at/near ``max_chars`` (TruncateCompressor's own suffix may still add a
        # small, bounded overage — the budget is a target, not a hard cap).
        body_budget = cfg.max_chars - len(_COMPRESS_PREFIX)
        compressed = TruncateCompressor().compress(stdout, max_chars=body_budget)
        replacement_text = _COMPRESS_PREFIX + compressed
        if len(stdout) and len(replacement_text) / len(stdout) < cfg.min_retention:
            return BuiltinCompressionOutcome(
                "retention_guard",
                original_chars=len(stdout),
                compressed_chars=len(replacement_text),
            )
        clone = dict(original)
        clone["stdout"] = replacement_text
        return BuiltinCompressionOutcome(
            "compressed",
            replacement=clone,
            original_chars=len(stdout),
            compressed_chars=len(replacement_text),
        )
    except Exception:
        logger.debug(
            "builtin output compression failed — leaving tool output unchanged", exc_info=True
        )
        return BuiltinCompressionOutcome("error")


# Shown to the user (``systemMessage``) and logged to stderr when replacement
# is refused for a call compression would have attempted (#1437). Conditional
# on Claude Code because ``auto`` resolves an ambiguous Codex payload (no
# ``turn_id``) to the Claude adapter too, and for Codex the fix is
# ``--host codex``, not ``--host claude``.
# The fix it names is the edit itself, not ``mms hook install``: install
# rewrites only the user settings file, and drops inline ``env`` compression
# settings when it does.
HOST_NOT_EXPLICIT_NOTICE = (
    "memtomem-stm: Bash output compression is enabled, but this hook was not "
    "registered with --host claude, so compression was not attempted and the "
    "output was passed through. If this is Claude Code, add --host claude to "
    "the hook command where it is registered."
)


def _would_attempt_compression(call: "CanonicalHookCall", cfg: "HookCompressionConfig") -> bool:
    """Whether :func:`compress_builtin` would have run its compressor on
    ``call``, for a registration that did not authorize replacement
    (``--host`` other than ``claude``). **Never raises.**

    Runs only the cheap gates: the compressor and the retention guard are
    skipped, which is why the notice says the attempt was not made rather
    than that output would have shrunk.
    """
    try:
        return isinstance(_compression_candidate(call, cfg), _CompressionCandidate)
    except Exception:
        logger.debug("compression gate failed on the refused path", exc_info=True)
        return False


def maybe_compress_builtin(
    call: "CanonicalHookCall", cfg: "HookCompressionConfig"
) -> dict[str, Any] | None:
    """Backward-compatible replacement-only wrapper for direct callers."""
    return compress_builtin(call, cfg).replacement


def _bounded_call(call: "CanonicalHookCall") -> "CanonicalHookCall":
    """Return ``call`` with ``tool_response_text`` capped to :data:`_SAFE_DAEMON_BUDGET`.

    Independent of compression: a multi-MB built-in result must never overflow
    the daemon's 4 MiB wire frame, even when compression is disabled or no-ops.
    Pass-through (same object) when the text is already small, so the common case
    is untouched. The cap keeps the head of the flattened text, which is all
    surfacing needs to clear its size gate. Applied before both the daemon round
    trip and the cold in-process path so the two see the same bounded text.
    """
    text = call.tool_response_text
    if len(text) <= _SAFE_DAEMON_BUDGET:
        return call
    return replace(call, tool_response_text=text[:_SAFE_DAEMON_BUDGET])


def _extract_surfaced_block(original: str, injected: str, injection_mode: str) -> str | None:
    """Return just the ``<surfaced-memories>…</surfaced-memories>`` block.

    ``SurfacingEngine.surface`` returns ``response_text`` with the block
    prepended or appended (or returns it unchanged when nothing surfaced).
    ``injection_mode`` tells us which side the formatter added, so we recover
    the exact delta; we then sanity-check the tag delimiters and fall back to a
    direct tag scan if the slice looks wrong (defensive against formatter
    changes). Returns ``None`` when nothing was surfaced.
    """
    if injected == original or len(injected) <= len(original):
        return None
    if injection_mode == "prepend":
        block = injected[: len(injected) - len(original)]
    else:  # "append" / "section"
        block = injected[len(original) :]
    block = block.strip()
    if block.startswith(_SURFACED_OPEN) and block.endswith(_SURFACED_CLOSE):
        return block
    start = injected.find(_SURFACED_OPEN)
    end = injected.rfind(_SURFACED_CLOSE)
    if start == -1 or end == -1:
        return None
    return injected[start : end + len(_SURFACED_CLOSE)]


async def run_surfacing_hook(
    call: "CanonicalHookCall",
    *,
    engine: Any | None = None,
    deadline_monotonic: float | None = None,
    surfacing_config: "SurfacingConfig | None" = None,
) -> dict[str, Any]:
    """Core hook logic. Returns the hook-output dict (``{}`` means no-op).

    Consumes a normalized :class:`CanonicalHookCall` (host-agnostic): the
    allowlist gates on ``canonical_tool`` while the surfacing engine receives the
    host-native ``tool_name`` for query extraction. **Never raises an ordinary
    failure** — disabled surfacing, LTM error/timeout, an internal bug all
    degrade to ``{}`` so any caller (the CLI, the daemon) can emit it and let
    the tool output pass through. Cooperative cancellation still propagates:
    :class:`asyncio.CancelledError` is not an ``Exception``, and the
    canceller's scope needs it to resolve itself. A surfacing *timeout* never
    arrives that way — the engine reaches its own abort first and returns the
    tool output unmodified (#720) — so cancelling this call is a decision by
    the caller, not a failure to report. ``engine`` is a test seam: when
    provided it is used as-is (caller owns its lifecycle); when
    ``None``, an engine + LTM adapter are built from :class:`STMConfig` and
    torn down before returning.

    ``deadline_monotonic`` — an absolute ``time.monotonic()`` point — bounds
    this call's LTM attempt for a caller that is itself deadline-bounded (the
    daemon). ``None`` (the cold in-process path, which owns its whole process)
    keeps the configured ``surfacing.timeout_seconds``.

    ``surfacing_config`` is the caller's already-loaded config for the cold
    path. :func:`_run_hook` passes it so one tool call loads the environment
    once; under a degraded load a second load would report it a second time.
    ``None`` loads it here.
    """
    try:
        return await _run_surfacing_hook_inner(
            call,
            engine=engine,
            deadline_monotonic=deadline_monotonic,
            surfacing_config=surfacing_config,
        )
    except Exception:
        logger.warning("hook surfacing failed — passing tool output through", exc_info=True)
        return {}


async def _run_surfacing_hook_inner(
    call: "CanonicalHookCall",
    *,
    engine: Any | None,
    deadline_monotonic: float | None = None,
    surfacing_config: "SurfacingConfig | None" = None,
) -> dict[str, Any]:
    if call.event_type != "PostToolUse":
        return {}
    if call.canonical_tool not in _surface_tools():
        return {}
    tool_name = call.tool_name
    tool_input = call.tool_input
    response_text = call.tool_response_text

    if engine is not None:
        injected = await engine.surface(
            "builtin",
            tool_name,
            tool_input,
            response_text,
            deadline_monotonic=deadline_monotonic,
            session_id=call.session_id,
            cwd=call.cwd,
            tool_use_id=call.tool_use_id,
            agent_id=call.agent_id,
            host=call.host_tag,
        )
        return _build_output(response_text, injected, engine.injection_mode)

    # Lazy imports: keep ``mms hook --help`` and unrelated CLI paths off the
    # surfacing/MCP import cost.
    from memtomem_stm.surfacing.engine import SurfacingEngine
    from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
    from memtomem_stm.surfacing.observability import SurfacingObservability

    surfacing_cfg = (
        surfacing_config
        if surfacing_config is not None
        else _load_hook_config("running the surfacing hook").config.surfacing
    )
    if not surfacing_cfg.enabled:
        return {}

    # No FeedbackTracker on this path: it would persist extracted query text
    # (potentially secret-bearing Bash commands) to disk and contend on the
    # server's SQLite store. The feedback loop + dedup return with the daemon
    # stage (and an explicit privacy gate). ``feedback_tracker=None`` also means
    # the injected block carries no ``surfacing_id`` / rating prompt.
    adapter = McpClientSearchAdapter(surfacing_cfg)
    built = SurfacingEngine(
        surfacing_cfg,
        mcp_adapter=adapter,
        feedback_tracker=None,
        observability=SurfacingObservability(),
    )
    try:
        injected = await built.surface(
            "builtin",
            tool_name,
            tool_input,
            response_text,
            deadline_monotonic=deadline_monotonic,
            session_id=call.session_id,
            cwd=call.cwd,
            tool_use_id=call.tool_use_id,
            agent_id=call.agent_id,
            host=call.host_tag,
        )
    finally:
        await _quiet_async(built.stop(), "surfacing engine stop")
        await _quiet_async(adapter.stop(), "LTM adapter stop")

    return _build_output(response_text, injected, surfacing_cfg.injection_mode)


def _build_output(response_text: str, injected: str, injection_mode: str) -> dict[str, Any]:
    block = _extract_surfaced_block(response_text, injected, injection_mode)
    if not block:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": block,
        }
    }


def _extract_surfaced_context(surf_out: dict[str, Any]) -> str | None:
    """Pull the surfaced ``additionalContext`` string out of a surfacing
    hook-output dict (as produced by :func:`_build_output`), or ``None`` when
    surfacing produced nothing."""
    hso = surf_out.get("hookSpecificOutput")
    if isinstance(hso, dict):
        ctx = hso.get("additionalContext")
        if isinstance(ctx, str) and ctx:
            return ctx
    return None


def _build_hook_output(
    updated_tool_output: Any | None, additional_context: str | None
) -> dict[str, Any]:
    """Merge optional compression + surfacing results into a single PostToolUse
    ``hookSpecificOutput`` so neither stage overwrites the other. Returns ``{}``
    when both are absent (the tool output passes through untouched)."""
    inner: dict[str, Any] = {"hookEventName": "PostToolUse"}
    if updated_tool_output is not None:
        inner["updatedToolOutput"] = updated_tool_output
    if additional_context:
        inner["additionalContext"] = additional_context
    if len(inner) == 1:  # only hookEventName — nothing to say
        return {}
    return {"hookSpecificOutput": inner}


async def _quiet_async(coro: Any, what: str) -> None:
    """Await a cleanup coroutine, swallowing (and debug-logging) any error."""
    try:
        await coro
    except Exception:
        logger.debug("%s failed", what, exc_info=True)


def _read_payload(stream: TextIO) -> dict[str, Any] | None:
    """Read and JSON-parse the hook payload from ``stream``; ``None`` if absent,
    not UTF-8, or malformed (caller treats that as a clean no-op).

    The payload is JSON, whose interchange encoding is UTF-8, so the bytes under
    a text stream are decoded as UTF-8 (a leading BOM tolerated), not in the
    stream's configured encoding, which need not be UTF-8 (#1444).

    Reading ``.buffer`` bypasses anything the text layer has already buffered,
    so ``stream`` must not have been read from: true for the one caller, which
    passes a fresh ``sys.stdin``. A stream without ``.buffer`` is read as text.
    """
    try:
        buffer = getattr(stream, "buffer", None)
        raw = buffer.read().decode("utf-8-sig") if buffer is not None else stream.read()
    except Exception:
        return None
    if not raw or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # deep nesting exhausts the decoder's stack
        return None
    return data if isinstance(data, dict) else None


def _hook_eligible(call: "CanonicalHookCall") -> bool:
    """Cheap pre-gate mirroring the head of :func:`_run_surfacing_hook_inner` —
    a PostToolUse call for a surface-allowlisted (canonical) tool. ``_run_hook``
    uses it to reject ineligible calls (non-PostToolUse, or a missing/
    non-allowlisted tool) before routing to — or auto-spawning — the daemon, so
    an off-target hook call never warms a pointless daemon. The inner re-checks,
    so this is an optimization, never the authority."""
    return call.event_type == "PostToolUse" and call.canonical_tool in _surface_tools()


async def _run_hook(
    call: "CanonicalHookCall",
    *,
    config: "STMConfig | None" = None,
    use_daemon: bool | None = None,
) -> dict[str, Any]:
    """Resolve the *surfacing* hook output, preferring the warm daemon when enabled.

    Takes the normalized :class:`CanonicalHookCall` and ships its host-agnostic
    wire form to the daemon (so the daemon needs no host knowledge). The text is
    capped once via :func:`_bounded_call` so both the daemon round trip and the
    cold path see the same bounded ``tool_response_text`` (and the wire frame
    stays under the daemon's 4 MiB cap).

    Degradation ladder: daemon disabled → cold in-process path. Daemon
    enabled → one bounded round trip; on unavailable/stale/slow we
    (optionally) fire-and-forget spawn the daemon so the *next* call is warm,
    then for *this* call either
    return ``{}`` (default ``fallback=skip`` — the daemon exists precisely to
    avoid the ~6s cold start) or take the cold path (``fallback=cold``). A call
    from :func:`_orchestrate` runs inside the backstop it arms
    (:func:`_hook_budget_seconds`); a direct caller has none.
    ``config`` is reused from :func:`_orchestrate` when given, on both routes,
    so one tool call loads the environment once; ``None`` loads it before
    either route, and a settings error that load does not recover from
    raises from here (the caller's barrier owns it).

    The route is ``hook.use_daemon`` as the settings read it, in any form they
    accept (#1495), unless *use_daemon* carries the hook command's explicit
    ``--use-daemon``/``--no-daemon``, which decides here directly. The flag
    also reaches the settings, laid over everything the environment gives
    ``hook.use_daemon`` (``host_runtime.hook_flags_scope``, #1537), so the two
    agree whenever the build succeeds; reading it here keeps the route the
    command's even for a caller that passes a config built without the flag.
    """
    if not _hook_eligible(call):
        return {}
    bounded = _bounded_call(call)
    if config is None:
        config = _load_hook_config("routing the hook").config
    if use_daemon if use_daemon is not None else config.hook.use_daemon:
        from memtomem_stm.daemon import client

        # Reject ineligible calls (surfacing globally off, non-PostToolUse, or
        # a non-allowlisted tool) before routing to / spawning the daemon — an
        # off-target hook call must not warm a pointless daemon. The cold path
        # (run_surfacing_hook) re-checks, so this gate is an optimization.
        if not config.surfacing.enabled or not _hook_eligible(bounded):
            return {}
        try:
            out = await client.surface(config, bounded, timeout=config.hook.daemon_timeout_seconds)
        except Exception:
            logger.debug("daemon surface request failed", exc_info=True)
            out = None
        if out is not None:
            return out
        # Daemon unreachable. Request a lock-guarded spawn so the NEXT call is
        # warm (this call still degrades below). request_spawn is a quick flock
        # probe + detached Popen that returns right after fork — the daemon
        # itself comes up detached — and never raises into the hot path. The
        # probe and fork/exec are blocking syscalls (flock; close_fds scan), so
        # they run in a worker thread, awaited only for that brief offloaded
        # call, keeping the event loop free while the backstop clock runs.
        if config.hook.auto_spawn:
            try:
                from memtomem_stm.daemon.spawn import request_spawn

                await asyncio.to_thread(request_spawn, config)
            except Exception:
                logger.debug("daemon auto-spawn failed", exc_info=True)
        if config.hook.fallback != "cold":
            return {}
        # fallback=cold → fall through to the in-process surfacing path.
    return await run_surfacing_hook(bounded, surfacing_config=config.surfacing)


def _load_hook_config(context: str) -> "EnvSTMConfigLoad":
    """The hook's env config, tolerating a proxy-only break (#847).

    The hook never reads ``proxy`` except for the metrics row, which
    :func:`_record_hook_metrics` skips on a degraded load. A recovered load
    logs one names-only line; any other failure logs the hint and re-raises
    into the caller's pass-through barrier, which owns the traceback.
    """
    from memtomem_stm.config import (
        load_env_stm_config,
        log_proxy_env_ignored,
        log_stm_config_failure,
    )

    try:
        load = load_env_stm_config()
    except Exception as exc:
        log_stm_config_failure(exc, logger=logger, context=context, exc_info=False)
        raise
    if load.proxy_error is not None:
        log_proxy_env_ignored(
            load.proxy_error,
            logger=logger,
            context=f"{context} (hook metrics are not recorded)",
        )
    return load


def _record_hook_metrics(
    call: "CanonicalHookCall",
    updated: dict[str, Any] | None,
    additional_context: str | None,
    config: "STMConfig",
    host_tag: str,
    status: str,
    *,
    proxy_ignored: bool = False,
) -> None:
    """Record one native built-in tool call into ``proxy_metrics.db`` (``source='hook'``).

    Makes native-tool spend — which never reaches the MCP proxy — visible next
    to proxied calls. Reads the normalized :class:`CanonicalHookCall` (``tool_name``
    + the once-flattened ``tool_response_text``), so the raw payload is parsed
    exactly once. Persists **sizes only** (original / compressed / surfaced chars
    + the tool name, under a ``server`` that names the host — see
    :func:`~memtomem_stm.proxy.metrics.hook_server_label`) and the compression
    stage's ``status`` (one of
    :data:`~memtomem_stm.proxy.metrics.HOOK_COMPRESSION_STATUSES`): never ``tool_input``
    and never the output text, mirroring
    the hook's no-query-text privacy posture (a ``Bash`` command may carry
    secrets). Gated on ``config.hook.metrics_enabled`` (independent of
    ``proxy.metrics.enabled`` so a hook-only deployment still measures), using
    ``proxy.metrics.db_path`` / ``max_history`` from the hook's environment-only
    config, not from the proxy JSON or a running server. A short-lived store is
    opened per call — the hook is a one-shot subprocess, so there is no
    long-lived tracker to write through. **Never raises**: any failure degrades
    to no row, so metrics can't disrupt the host.

    ``proxy_ignored`` (a degraded load, see
    :func:`~memtomem_stm.config.load_env_stm_config`) skips the row: the DB path
    and retention are proxy fields, so their defaults may name a different DB
    from the one the operator configured.
    """
    try:
        if not config.hook.metrics_enabled or proxy_ignored:
            return
        tool_name = call.tool_name
        if not tool_name:
            return
        original_chars = len(call.tool_response_text)
        if original_chars == 0:
            return  # nothing observed (empty / malformed result) — skip
        compressed_chars = (
            len(_tool_response_to_text(updated)) if updated is not None else original_chars
        )
        surfaced_chars = len(additional_context) if additional_context else 0

        # Lazy import: keep ``mms hook --help`` and the metrics-disabled path off
        # the metrics / sqlite import cost.
        from memtomem_stm.proxy.metrics import CallMetrics, hook_server_label
        from memtomem_stm.proxy.metrics_store import MetricsStore

        # reconcile_on_init=False: this config is the env-only STMConfig, not
        # the proxy JSON — its (possibly default) max_history is authoritative
        # only for the hook's own rows, so startup must not apply it to other
        # sources' retention (the server and ``mms tune`` reconcile those).
        store = MetricsStore(
            config.proxy.metrics.db_path.expanduser(),
            max_history=config.proxy.metrics.max_history,
            busy_timeout_ms=_METRICS_BUSY_TIMEOUT_MS,
            reconcile_on_init=False,
        )
        store.initialize()
        try:
            store.record(
                CallMetrics(
                    server=hook_server_label(host_tag),
                    tool=tool_name,
                    original_chars=original_chars,
                    compressed_chars=compressed_chars,
                    surfaced_chars=surfaced_chars,
                    compression_strategy="truncate" if updated is not None else None,
                    source="hook",
                    hook_compression_status=status,
                    surfacing_added_chars=surfaced_chars,
                )
            )
        finally:
            store.close()
    except Exception:
        logger.debug("hook metrics recording failed — no row written", exc_info=True)


async def _orchestrate(
    payload: dict[str, Any],
    adapter: "HostHookAdapter",
    *,
    allow_output_replacement: bool | None = None,
    notices: list[str] | None = None,
    use_daemon: bool | None = None,
) -> dict[str, Any]:
    """Resolve the full hook output: in-process Bash *compression* merged with
    LTM *surfacing*, as one host-shaped output.

    The host-shaped edges go through the caller-supplied :class:`HostHookAdapter`
    (resolved in :func:`hook_command`; Claude is the only one reachable today):
    :meth:`parse` normalizes the payload into a :class:`CanonicalHookCall` and
    :meth:`render` builds the host output. The normalized ``call`` drives the
    whole pipeline — the compression gate, the surfacing core, and metrics all
    consume it, so the raw payload is parsed exactly once. *Compression* is gated
    on the adapter's ``can_replace_output`` capability — only hosts that honor
    output replacement (Claude today; see B0) run it; for others it is skipped and
    only the surfacing half renders. It is otherwise an opt-in, shell-only
    ``updatedToolOutput`` stage that clones the response — it never alters what
    surfacing (or the daemon) receives, and it still runs when surfacing is
    disabled or shell is not in the *surface* allowlist.

    The two stages are independent. Surfacing receives the same ``call``;
    ``_run_hook`` caps its ``tool_response_text`` via :func:`_bounded_call`
    (:data:`_SAFE_DAEMON_BUDGET`) so the daemon wire frame stays bounded whether
    or not compression ran. Surfacing is wrapped so an exception degrades to "no
    memories" while still returning the compression half
    (``maybe_compress_builtin`` is itself non-raising). Surfacing, the only
    awaited stage, also runs under a backstop sized from the built config
    (:func:`_hook_budget_seconds`), whose clock starts after the config load and
    compression. Unlike an exception, its expiry is not absorbed:
    ``TimeoutError`` leaves this function, so the compression half is dropped and
    :func:`_record_hook_metrics` is not reached. When surfacing completes, that
    non-raising recorder (``source='hook'``) is called whether or not either
    stage produced output, and skips the row by its own rules.

    The daemon receives the *canonical* call over the wire (``_run_hook`` →
    ``client.surface`` → ``CanonicalHookCall.to_wire``), so it needs no host
    knowledge; compression still runs here in the hook process (it needs the
    original ``tool_response`` object, which is not transmitted).

    *use_daemon* is the hook command's explicit daemon flag (``None`` when the
    command has none), handed to :func:`_run_hook` to decide the route.
    """
    call = adapter.parse(payload)
    if call is None:  # unusable payload → pass the tool output through untouched
        return {}
    # An unrecovered failure raises before the compression/surfacing split, so
    # it kills both halves; the pass-through barrier owns its traceback.
    load = _load_hook_config("orchestrating the hook")
    config = load.config
    # Each refusal gets its own status, so ``mms stats`` can tell them apart.
    # ``disabled`` comes first: a hook that never enabled compression must not
    # read as one that is missing ``--host claude``. ``allow_output_replacement``
    # is tri-state — ``None`` (direct callers) defers to the adapter.
    notice = False
    if not config.hook.compression.enabled:
        compression = BuiltinCompressionOutcome("disabled")
    elif not adapter.can_replace_output:
        compression = BuiltinCompressionOutcome("unsupported_host")
    elif allow_output_replacement is False:
        compression = BuiltinCompressionOutcome("replacement_not_requested")
        # The status above covers every call of such a registration; the
        # notice only the ones compression would have attempted (#1437).
        # Reported before surfacing starts: if surfacing then runs past the
        # outer hook deadline, the caller still has the notice to emit
        # (``notices``), and stderr already carries it.
        notice = _would_attempt_compression(call, config.hook.compression)
        if notice:
            logger.warning("%s", HOST_NOT_EXPLICIT_NOTICE)
            if notices is not None:
                notices.append(HOST_NOT_EXPLICIT_NOTICE)
    else:
        compression = compress_builtin(call, config.hook.compression)
    logger.debug(
        "native compression status=%s original_chars=%d compressed_chars=%d",
        compression.status,
        compression.original_chars,
        compression.compressed_chars,
    )
    updated = compression.replacement
    surf_out: dict[str, Any] = {}
    if adapter.can_inject_context:
        # Outside the ``try``: an expired backstop must reach the caller.
        async with asyncio.timeout(_hook_budget_seconds(config.surfacing.timeout_seconds)):
            try:
                surf_out = await _run_hook(call, config=config, use_daemon=use_daemon)
            except Exception:
                logger.debug("surfacing failed — keeping the compression half", exc_info=True)
    additional_context = _extract_surfaced_context(surf_out)
    _record_hook_metrics(
        call,
        updated,
        additional_context,
        config,
        adapter.host_tag,
        compression.status,
        proxy_ignored=load.proxy_error is not None,
    )
    rendered = adapter.render(updated_tool_output=updated, additional_context=additional_context)
    if notice:
        # ``systemMessage`` is a top-level field of the JSON output that both
        # Claude Code and Codex document as a warning shown to the user.
        # Reachable only through a replacement-capable adapter, which is a
        # JSON host.
        rendered = {**rendered, "systemMessage": HOST_NOT_EXPLICIT_NOTICE}
    return rendered


def _resolve_host_tag(host: str, payload: dict[str, Any] | None) -> str:
    """Resolve the runtime ``--host`` value to a concrete host tag — *fail-open*.

    ``auto`` (the default) infers the host from the payload shape via
    :func:`~memtomem_stm.cli.hook_adapter.detect_host`; a known host tag is
    authoritative. An **unknown** value never errors: the runtime bridge is fired
    *non-interactively by the host*, every supported host treats a non-zero hook
    exit as a block/deny/correction (see the module docstring's "Hard rule"), so a
    typo'd or stale ``--host`` must fall open rather than surface as a usage error
    to a person who isn't there. We log a warning and fall back to
    :func:`detect_host` (which itself defaults to Claude), so the worst case is the
    same safe pass-through any unusable payload already yields. This is the runtime
    counterpart of ``install`` / ``uninstall``'s ``click.Choice``, where an exit-2
    usage error on a typo *is* correct — those run at an operator's terminal (#526,
    reversing #524's deliberate runtime exit-2 contract)."""
    host = host.strip()
    if host == "auto":
        return detect_host(payload)
    if host in known_hosts():
        return host
    logger.warning(
        "mms hook: unrecognized --host %r — falling back to auto-detect "
        "(fail-open; known hosts: %s)",
        host,
        ", ".join(known_hosts()),
    )
    return detect_host(payload)


@contextmanager
def _runtime_registration_env(overrides: dict[str, str]) -> Iterator[None]:
    """Apply the command's runtime flags to every settings build of this call.

    *overrides* is what :func:`runtime_env_overrides` returned; ``{}`` (a
    command without flags) builds with none. The flags are a settings layer
    over the environment (``host_runtime.hook_flags_scope``), not variables
    set in it, so no spelling of a variable, no case variant of the field in
    the block's JSON and no ``null`` block outranks them (#1503, #1537), and
    the environment is left as it is. A daemon this call spawns receives them
    from ``daemon.spawn`` in its own environment. Nothing here imports the
    settings: the hook enters this before it has read its payload.
    """
    with hook_flags_scope(overrides):
        yield


class _HookGroup(click.Group):
    def get_help(self, ctx: click.Context) -> str:
        # ``--help`` prints this before the callback runs.
        install_text_stdout()
        return super().get_help(ctx)


@click.group(name="hook", cls=_HookGroup, invoke_without_command=True)
@click.option(
    "--host",
    "host",
    default="auto",
    show_default=True,
    # Optional value (is_flag=False + flag_value): a bare ``--host`` with the value
    # omitted resolves to ``auto`` (→ detect_host) instead of Click's
    # "requires an argument" exit 2. Together with the plain-string type (no
    # click.Choice), this closes *every* ``--host`` argv shape — missing value AND
    # unrecognized value — into the fail-open body rather than a non-zero parse
    # exit, honoring the runtime bridge's always-exit-0 contract for any
    # hand-edited registration (#526). install/uninstall keep the strict
    # click.Choice (operator commands; an exit-2 usage error on a typo is correct).
    is_flag=False,
    flag_value="auto",
    help=(
        "Host whose PostToolUse payload/output shape to use. 'auto' infers it from "
        "the payload shape (falls back to Claude). A non-empty Codex turn_id is "
        "recognized; an otherwise Claude/Codex-ambiguous payload falls back to "
        "Claude, so installed Codex hooks still pass --host codex explicitly. A "
        "plain string with an optional value: an unrecognized value is "
        "NOT a usage error here, and a bare --host (no value) resolves to 'auto' — "
        "the host fires this non-interactively and treats a non-zero exit as a "
        "block, so a bad/missing value logs a warning and falls back to auto-detect "
        "rather than exiting 2. (install/uninstall keep the strict click.Choice.)"
    ),
)
@click.option(
    "--use-daemon",
    "runtime_use_daemon",
    flag_value="true",
    default=None,
    help="Use the shared warm daemon (serialized by `mms hook install`).",
)
@click.option(
    "--no-daemon",
    "runtime_use_daemon",
    flag_value="false",
    help="Run without the shared daemon.",
)
@click.option(
    "--surfacing-timeout-seconds",
    default=None,
    metavar="SECONDS",
    help="Managed LTM search deadline. Invalid hand-edited values fail open.",
)
@click.option(
    "--daemon-timeout-seconds",
    default=None,
    metavar="SECONDS",
    help="Managed hook-to-daemon deadline. Kept above the surfacing deadline.",
)
@click.option(
    "--persist-query-text",
    "runtime_persist_query_text",
    flag_value="true",
    default=None,
    help="Allow surfacing query text persistence.",
)
@click.option(
    "--no-persist-query-text",
    "runtime_persist_query_text",
    flag_value="false",
    help="Hash surfacing query text before persistence.",
)
@click.pass_context
def hook_command(
    ctx: click.Context,
    host: str,
    runtime_use_daemon: str | None,
    surfacing_timeout_seconds: str | None,
    daemon_timeout_seconds: str | None,
    runtime_persist_query_text: str | None,
) -> None:
    """Bridge a host's built-in tool calls into STM (PostToolUse hook).

    Bare ``mms hook`` (no subcommand) is the *runtime* bridge: it reads the hook
    JSON payload on stdin and prints a hook response that may carry
    ``updatedToolOutput`` (compressed Bash output — opt-in via
    ``MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=1``, and only with an explicit
    ``--host claude``) and/or ``additionalContext``
    (relevant LTM memories, for read-like tools). Surfacing runs in the warm
    ``mms daemon`` by default (no per-call cold start), auto-spawned on first
    use; pass ``--no-daemon`` for the legacy cold in-process path. A command
    with neither daemon flag follows the ``hook.use_daemon`` setting instead
    (set false, e.g. ``MEMTOMEM_STM_HOOK__USE_DAEMON=0``). Always exits 0; on any
    problem the tool output passes through unchanged
    (prints ``{}``, or only a ``systemMessage`` when compression was refused for
    the call before a timeout or other caught failure, #1437).

    ``--host`` selects the adapter, which owns both the output *shape*
    (``render``) and its *stdout serialization* (``serialize`` — JSON for
    Claude/Codex/Cursor, raw stdout for Kimi). It defaults to ``auto``, which
    infers the host from the payload shape (``detect_host``), falling back to
    Claude — backward-compatible with the original ``mms hook`` Claude
    registration. An explicit ``--host`` is authoritative; per-host registration
    writes it so raw-stdout (Kimi) and Codex routing are unambiguous (``auto``
    recognizes a non-empty Codex ``turn_id`` but otherwise cannot tell Codex from
    Claude, nor identify Kimi from a malformed payload). An
    *unrecognized* ``--host`` is not a usage error on this path — a host fires it
    non-interactively and reads a non-zero exit as a block — so it warns and falls
    back to auto-detect (:func:`_resolve_host_tag`, #526); only ``install`` /
    ``uninstall`` reject a bad ``--host`` (operator commands, run at a terminal).

    The ``install`` / ``uninstall`` subcommands are the *registration UX*: they
    write (or remove) STM's PostToolUse hook block in a host's own config file
    (``mms hook install --host <name>``), so the host actually fires this hook.
    """
    # A subcommand (install/uninstall) was invoked — don't run the runtime bridge
    # (and never read stdin). The bare ``mms hook`` invocation, where
    # ``invoked_subcommand`` is None, falls through to the payload path below.
    # The subcommands print text reports; the bridge keeps its stdout as it is,
    # because its fallback for an unencodable reply depends on the error (#757).
    if ctx.invoked_subcommand is not None:
        install_text_stdout()
        return
    # Top-level always-exit-0 barrier (#865). The inner ``except Exception``
    # around ``asyncio.run`` stays for finer-grained degradation, but several
    # per-invocation steps run outside it — flag validation, payload read, host
    # resolution, ``adapter.serialize``, the stdout write — and the inner guard
    # also misses ``SystemExit``/other ``BaseException`` escaping
    # ``_orchestrate``. Any of those previously exited non-zero, which every
    # host reads as a hook failure on the hottest code path (#862). ``adapter``
    # and ``wrote`` track how far we got, so the fallback can (a) serialize the
    # pass-through ``{}`` per the resolved host's channel shape (Kimi's raw
    # stdout must stay truly empty) and (b) never append to a partially written
    # stdout.
    adapter: HostHookAdapter | None = None
    payload: dict[str, Any] | None = None
    wrote = False
    try:
        # The hook used to log through the stdlib's last-resort handler (bare
        # message, WARNING and up, the current stderr). This keeps that contract
        # and adds the formatter that escapes an attached traceback: the
        # pass-through barriers below log one, and a ``ValidationError``
        # location quotes the operator's variable name (#1173). No-op when an
        # embedding process already configured logging.
        from memtomem_stm.logging_setup import configure_hook_logging

        configure_hook_logging()
        overrides = runtime_env_overrides(
            use_daemon=runtime_use_daemon,
            surfacing_timeout_seconds=surfacing_timeout_seconds,
            daemon_timeout_seconds=daemon_timeout_seconds,
            persist_query_text=runtime_persist_query_text,
        )
        with _runtime_registration_env(overrides):
            payload = _read_payload(sys.stdin)
            host_tag = _resolve_host_tag(host, payload)
            adapter = get_adapter(host_tag)
            output: dict[str, Any] = {}
            notices: list[str] = []
            if payload is not None:
                try:
                    output = asyncio.run(
                        _orchestrate(
                            payload,
                            adapter,
                            # Automatic/ambiguous routing must never enable the
                            # sole destructive capability (native output replace).
                            allow_output_replacement=host_authorizes_replacement(host),
                            notices=notices,
                            use_daemon=_parse_bool(runtime_use_daemon),
                        ),
                        loop_factory=new_redacting_loop,
                    )
                except Exception:
                    logger.warning(
                        "hook processing failed — passing tool output through", exc_info=True
                    )
                    # A refusal found before the failure (typically a surfacing
                    # timeout) is still reported; nothing else of the partial
                    # run is kept.
                    output = render_notices(adapter, notices)
            serialized = adapter.serialize(output)
        # ``serialize`` returns "" only when nothing is emitted (Kimi's raw-stdout
        # channel with nothing surfaced). An unconditional ``click.echo`` would
        # still append a newline, making stdout "\n" — non-empty, which Kimi
        # injects into the model context — so the "empty stdout" pass-through
        # contract requires suppressing the newline on an empty payload. JSON
        # hosts always serialize to a non-empty string ("{}" or more), so they
        # keep their trailing newline.
        wrote = True
        try:
            click.echo(serialized, nl=bool(serialized))
        except UnicodeEncodeError:
            # Last resort for the always-exit-0 contract (#757). The JSON hosts'
            # payload is ASCII (``serialize`` escapes every non-ASCII code unit,
            # #1444), so it encodes on any ASCII-compatible stdout. A raw-stdout
            # adapter such as Kimi's writes surfaced text, not a JSON document,
            # so nothing escapes an unencodable character there. Degrade to
            # "nothing surfaced" rather than let the final write become a hook
            # failure the host reads as a broken tool call.
            logger.warning("hook output was not encodable — passing tool output through")
    except BaseException:  # noqa: BLE001 — the contract IS "swallow everything"
        # Recovery must not itself break the contract: every step below —
        # logging included — is guarded with ``BaseException`` so a fallback
        # ``serialize``/``echo`` raising e.g. ``SystemExit`` (or a broken
        # logging handler) cannot become the process exit code either.
        with suppress(BaseException):
            logger.warning(
                "hook bridge failed outside inner barriers — passing tool output through",
                exc_info=True,
            )
        if not wrote:
            # Best-effort pass-through in the host's channel shape:
            # ``serialize({})`` is "{}" for the JSON hosts and "" for Kimi. A
            # failure *before* adapter resolution re-resolves the host the way
            # the primary path does — a known ``--host`` value wins, otherwise
            # payload-shape detection (``None``/undetected maps to Claude) —
            # so Kimi's raw-stdout channel stays truly empty even then; if the
            # adapter's ``serialize`` is the very thing that failed, degrade
            # to empty stdout — safe for every host on exit 0. Never emit
            # after a (possibly partial) write already went out.
            try:
                fb_adapter = adapter
                if fb_adapter is None:
                    tag = host.strip()
                    fb_adapter = get_adapter(tag if tag in known_hosts() else detect_host(payload))
                fallback = fb_adapter.serialize({})
                click.echo(fallback, nl=bool(fallback))
            except BaseException:  # noqa: BLE001
                with suppress(BaseException):
                    logger.warning("hook fallback emit failed — emitting nothing")


def host_authorizes_replacement(host: str) -> bool:
    """Whether a runtime ``--host`` value lets ``mms hook`` replace tool output.

    Only an explicit ``claude`` does: ``auto`` and an unrecognized value both
    resolve by payload shape, which cannot tell Codex from Claude (#1437)."""
    return host.strip() == "claude"


def render_notices(adapter: "HostHookAdapter", notices: list[str]) -> dict[str, Any]:
    """The pass-through output, plus ``systemMessage`` when a notice was
    raised and the host's channel is JSON (Kimi's raw stdout has no field
    for it, and cannot raise one: it cannot replace output)."""
    if not notices or not adapter.can_replace_output:
        return {}
    return {"systemMessage": notices[0]}


def _hook_install_command_argv(
    host: str,
    *,
    policy: HostRuntimePolicy | None = None,
    launcher: tuple[str, list[str]] | None = None,
) -> list[str]:
    """The argv a host should fire on PostToolUse: ``<entrypoint> hook --host <host>``.

    The launcher is the user-scope hook launcher (``_detect_install_type``,
    or ``launcher`` when the caller already resolved it): a source checkout or
    a project that depends on memtomem-stm registers ``uv run --directory
    <root> memtomem-stm hook --host <host>`` and a global install the bare
    ``memtomem-stm hook --host <host>`` console script; ``mms hook install``
    reports the dependent-project case from the same lookup (#1379).
    ``--host`` is always
    written explicitly so raw-stdout (Kimi) and Codex routing are unambiguous (a
    bare ``mms hook`` would auto-detect, which cannot tell Codex from Claude)."""
    if launcher is None:
        # Lazy import: ``cli.proxy`` resolves this module lazily to register
        # the group (#862), so importing it here (only on the install path)
        # avoids a cycle and keeps it off the latency-sensitive bare-hook path.
        from memtomem_stm.cli.proxy import _detect_install_type

        launcher = _detect_install_type()
    server_cmd, server_args = launcher
    # One definition of the written words, shared with the reader that decides
    # which existing handlers are install's own (``owned_hook_command``).
    return hook_command_words(
        [server_cmd, *server_args], host, policy.hook_args() if policy is not None else ()
    )


def _emit_unmanaged(
    change: Any, locations: tuple[str, ...], *, written: bool, preview: bool = False
) -> None:
    """Name the handlers that look like STM's hook but that this command leaves
    alone (#1453), by location only: their text can hold secret values.

    ``written`` says whether ``locations`` index the file just written or the
    current one; a preview names the current file, since that is the one the
    operator can open now. For an install the line says the handlers stay
    beside STM's hook, not that they run: whether one runs depends on its
    matcher, its event and the host's own approval, none of which is read."""
    if not locations:
        return
    from memtomem_stm.cli.proxy import _warn

    one = len(locations) == 1
    managed_by = "install" if change.action == "install" else "uninstall"
    if one:
        subject = f"1 other handler looks like memtomem-stm's hook but is not one {managed_by}"
        stays = "it will stay" if preview else "it stays"
        them = "it"
    else:
        subject = (
            f"{len(locations)} other handlers look like memtomem-stm's hook but are not "
            f"ones {managed_by}"
        )
        stays = "they will stay" if preview else "they stay"
        them = "them"
    where = "in the written file" if written else "in the current file"
    if change.action == "install":
        stays += " beside memtomem-stm's hook"
    click.echo(
        f"  {_warn('!')} {subject} manages, so {stays} in the config ({where}: "
        f"{_disp(', '.join(locations))}). Check {them} by hand, and edit or remove any "
        "that should not run."
    )


def _emit_hook_change(
    change: Any,
    *,
    apply_: bool,
    backup: Any,
    apply_hint: str | None = None,
    project_binding: Path | None = None,
) -> None:
    """Render a planned (or applied) install/uninstall to the terminal.

    Pure output: the caller has already applied the change when ``apply_`` and
    passes the resulting ``backup`` path (or ``None``). Dry-run (the default)
    shows what *would* happen and how to apply it. ``project_binding`` is the
    project an install's launcher is tied to (``_hook_project_binding``); it is
    reported for every install outcome, an unchanged one included (#1379)."""
    from memtomem_stm.cli.proxy import _hdr, _ok, _warn

    # `change.path`, the backup beside it and `project_binding` are filesystem
    # paths; a directory name can hold anything the filesystem allows. `label`,
    # `action`, `host_tag` and `notes` are literals this package writes
    # itself and stay raw. Escape the value, never the styled line (#760).
    click.echo(f"{_hdr(change.label + ' hook')} — {_disp(str(change.path))}")
    unmanaged = change.unmanaged

    def _echo_binding() -> None:
        if project_binding is None or change.action != "install":
            return
        # A dry run that would change the config describes the hook it would
        # write; until --apply the installed one may still use another launcher.
        runs = "would run" if change.changed and not apply_ else "runs"
        click.echo(
            f"  {_warn('•')} This user-scope hook {runs} STM through `uv run --directory` "
            f"in {_disp(str(project_binding))}, for every project. For the bare "
            "`memtomem-stm` launcher (e.g. after `uv tool install memtomem-stm`), "
            "re-run this command from a directory where the nearest pyproject.toml "
            "within four parents neither names nor depends on memtomem-stm."
        )

    if not change.changed:
        not_installed = (
            "not installed (no memtomem-stm hook that uninstall manages)."
            if unmanaged
            else "not installed (no memtomem-stm hook found)."
        )
        no_change = {
            "already": "already installed (no change).",
            "not_installed": not_installed,
            "absent": "config not found (nothing to remove).",
        }.get(change.status, "no change.")
        click.echo(f"  {_ok(no_change) if change.status == 'already' else no_change}")
        _emit_unmanaged(change, unmanaged, written=False)
        _echo_binding()
        return

    if change.action == "install":
        if apply_:
            if backup is not None:
                click.echo(f"  {_ok('Backed up')} {_disp(str(backup))}")
            click.echo(f"  {_ok('Installed')} memtomem-stm's PostToolUse hook.")
        else:
            # Before the block: applying leaves these handlers registered next
            # to the one shown, which is the first thing to know about it.
            _emit_unmanaged(change, unmanaged, written=False, preview=True)
            verb = "create the config and add" if change.status == "create" else "add"
            click.echo(f"  Would {verb} memtomem-stm's PostToolUse hook:")
            click.echo("")
            # The block embeds the source-checkout command, so a path with a
            # terminal-hostile character reaches all four previews. Split
            # BEFORE escaping: ``_disp`` escapes the newline itself, so
            # escaping the whole block first collapses a 15-line Claude
            # preview into one line of ``\u000A``.
            #
            # Split on ``"\n"`` rather than ``splitlines()``: the latter also
            # breaks on CR, VT, FF and U+2028/9, which would consume a hostile
            # character as a line break instead of escaping it — silently
            # inventing preview lines. Only the structural newline this block
            # is assembled with should split it.
            #
            # Escaped at the render and never on ``rendered_block`` itself,
            # since the written form is ``new_text`` (#780).
            for raw_line in change.rendered_block.split("\n"):
                line = _disp(raw_line)
                # Indent non-blank lines only — TOML array-of-tables separators are
                # blank, and prefixing them would emit trailing-whitespace lines.
                click.echo(f"    {line}" if line else "")
            click.echo("")
    else:  # uninstall, changed: status "remove" or "prune"
        if change.status == "prune":
            # Only emptied containers go; nothing the host runs is removed.
            what = "empty hook entries only (no memtomem-stm hook that uninstall manages)."
        elif unmanaged:
            # With a look-alike left behind, "the hook" alone would read as
            # every STM hook in the file.
            what = "the memtomem-stm hook install manages."
        else:
            what = "memtomem-stm's PostToolUse hook."
        if apply_:
            if backup is not None:
                click.echo(f"  {_ok('Backed up')} {_disp(str(backup))}")
            click.echo(f"  {_ok('Removed')} {what}")
        else:
            click.echo(f"  Would remove {what}")

    if apply_:
        _emit_unmanaged(change, change.unmanaged_after, written=True)
    elif change.action != "install":
        _emit_unmanaged(change, unmanaged, written=False, preview=True)

    if not apply_ and change.fmt == "toml":
        click.echo(
            f"  {_warn('Note:')} applying rewrites {_disp(change.path.name)} — TOML "
            "comments/formatting are not preserved (a non-clobbering .bak backup "
            "is kept)."
        )

    for note in change.notes:
        click.echo(f"  {_warn('•')} {note}")
    _echo_binding()

    if not apply_:
        click.echo("")
        click.echo(
            f"  To apply: "
            f"{_hdr(apply_hint or f'mms hook {change.action} --host {change.host_tag} --apply')}"
        )


def _writable_surfacing_timeout(
    ctx: click.Context, param: click.Parameter, value: float | None
) -> float | None:
    """Refuse a ``--surfacing-timeout`` the hook command cannot carry: the
    hook drops a deadline that does not read back as a positive finite number
    (``inf``, ``nan``, or one ``format_seconds`` rounds to infinity), so the
    pinned value would not be the one in effect."""
    if value is not None and not writable_seconds(value):
        raise click.BadParameter(
            "must be a positive finite number that stays finite in the hook command",
            ctx=ctx,
            param=param,
        )
    return value


def _unwritable_deadline_message(field: str) -> str:
    """The refusal for a resolved deadline the hook command cannot carry.
    Names the setting and its variable, never the value."""
    variable = "MEMTOMEM_STM_" + field.upper().replace(".", "__")
    # ``--inherit-runtime-env`` cannot be combined with the runtime options,
    # so it is offered in their place.
    way_out = (
        "pass --surfacing-timeout SECONDS"
        if field == "surfacing.timeout_seconds"
        else f"set {variable} to a smaller value"
    )
    return (
        f"the configured {field} ({variable}) cannot be written into the hook command "
        "as a positive finite number, and the hook would ignore the value written there; "
        f"to go on, {way_out}, or pass --inherit-runtime-env in place of "
        "--surfacing-timeout, --daemon and --no-daemon"
    )


@hook_command.command(name="install")
@click.option(
    "--host",
    "host",
    required=True,
    type=click.Choice(known_hosts()),
    help="Host whose hook config to register STM's PostToolUse hook in.",
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    help="Write the change (default: dry-run preview). Backs up any prior file "
    "to <path>.bak (.bak.1, … if one already exists).",
)
@click.option(
    "--surfacing-timeout",
    type=click.FloatRange(min=0.0, min_open=True),
    default=None,
    metavar="SECONDS",
    callback=_writable_surfacing_timeout,
    help="Pin the LTM search deadline in the installed hook command. A positive, "
    "finite number that stays finite when written there.",
)
@click.option(
    "--daemon",
    "daemon_mode",
    flag_value=True,
    default=None,
    help="Install an explicit shared-daemon route.",
)
@click.option(
    "--no-daemon",
    "daemon_mode",
    flag_value=False,
    help="Install an explicit cold/in-process route instead of the shared daemon.",
)
@click.option(
    "--inherit-runtime-env",
    is_flag=True,
    help="Do not serialize daemon, timeout, or query-persistence settings.",
)
def hook_install_command(
    host: str,
    apply_: bool,
    surfacing_timeout: float | None,
    daemon_mode: bool | None,
    inherit_runtime_env: bool,
) -> None:
    """Register STM's PostToolUse hook in a host's config (idempotent).

    Read-modify-writes the host's hook-config file (``~/.claude/settings.json``,
    ``~/.cursor/hooks.json``, ``$KIMI_CODE_HOME/config.toml`` or
    ``~/.kimi-code/config.toml``, or ``~/.codex/config.toml``)
    so the host fires ``memtomem-stm hook --host <name>`` (behind
    ``uv run --directory <dir>`` in a project that uses STM) after each
    built-in tool call.
    Re-running updates the handler install wrote in place rather than
    duplicating it. Only a handler in the form install writes is install's
    own; one that only looks like STM's hook is left alone and named by
    location, above the block a preview shows.
    Default is a dry-run preview; ``--apply`` writes (backing up any prior file)
    under the hook-host write lock, with plan and apply in one locked span so
    concurrent mms runs cannot interleave (the host app's own concurrent writes
    are caught by ``apply_change``'s staleness guard instead)."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    from memtomem_stm.proxy.config import env_var_hint_for_validation_error

    # Lazy import: the lock machinery pulls in ``mms.state`` (pydantic), and
    # this module is imported on the per-tool-call hook hot path.
    from memtomem_stm.cli import hook_hosts
    from memtomem_stm.cli._write_lock import hook_hosts_write_lock
    from memtomem_stm.cli.proxy import _binding_for, _launcher_for, _stm_project

    if inherit_runtime_env and (surfacing_timeout is not None or daemon_mode is not None):
        raise click.UsageError(
            "--inherit-runtime-env cannot be combined with --surfacing-timeout, "
            "--daemon, or --no-daemon"
        )
    with hook_hosts_write_lock(enabled=apply_):
        # One lookup feeds both the written command and its binding
        # notice, so the two cannot disagree (#1379).
        project = _stm_project()

        # The settings the command takes from the first owned handler: each
        # one no option sets, none under --inherit-runtime-env. The plan
        # refuses to fold owned handlers that differ in one of them (#1470).
        carried: frozenset[str] = frozenset()
        if not inherit_runtime_env:
            carried = frozenset({"daemon_timeout_seconds", "persist_query_text"})
            if daemon_mode is None:
                carried |= {"use_daemon"}
            if surfacing_timeout is None:
                carried |= {"surfacing_timeout_seconds"}

        def build_command(owned: tuple[OwnedHookCommand, ...]) -> str:
            # ``owned`` are install's handlers in the one read of the config
            # that the merge also works on. The first one's settings carry
            # over, as the first one is the handler the merge refreshes; the
            # plan has already refused handlers that differ in ``carried``.
            policy = None
            if not inherit_runtime_env:
                policy = resolve_host_runtime_policy(
                    existing=owned[0].settings if owned else None,
                    use_daemon=daemon_mode,
                    surfacing_timeout_seconds=surfacing_timeout,
                )
            return shlex.join(
                _hook_install_command_argv(host, policy=policy, launcher=_launcher_for(project))
            )

        try:
            project_binding = _binding_for(project)
            change = hook_hosts.plan_install(host, build_command, carried=carried)
            backup = hook_hosts.apply_change(change) if apply_ else None
        except hook_hosts.HookInstallError as exc:
            # One choke point for every ``HookInstallError`` raise: the
            # messages interpolate a config path and a parser's own text, and
            # this is where they become terminal output (#780).
            raise click.ClickException(_disp(str(exc))) from exc
        except UnwritableDeadlineError as exc:
            # Raised by ``hook_args`` inside ``build_command``, before
            # ``apply_change``: the host config is unchanged and no backup is
            # made (an ``--apply`` may still have created the lock file).
            raise click.ClickException(_unwritable_deadline_message(exc.field)) from exc
        except (ValidationError, SettingsError) as exc:
            # A broken MEMTOMEM_STM_* env fails the policy's STMConfig
            # construction (#847): a ValidationError for a wrong value, a
            # SettingsError when settings cannot even decode one (malformed
            # JSON payload). Same non-zero exit, but a message naming the
            # problem instead of a raw traceback. The hint renders "" for a
            # SettingsError, so fall back to its own message — it names the
            # failing field ("error parsing value for field ...") and, by
            # settings' contract, carries no configured value.
            detail = _disp(env_var_hint_for_validation_error(exc)) or f": {_disp(str(exc))}"
            raise click.ClickException(
                "invalid MEMTOMEM_STM_* configuration prevented resolving the "
                "hook runtime policy" + detail
            ) from exc
        hint = ["mms", "hook", "install", "--host", host]
        if surfacing_timeout is not None:
            hint.extend(["--surfacing-timeout", format_seconds(surfacing_timeout)])
        if daemon_mode is True:
            hint.append("--daemon")
        elif daemon_mode is False:
            hint.append("--no-daemon")
        if inherit_runtime_env:
            hint.append("--inherit-runtime-env")
        hint.append("--apply")
        _emit_hook_change(
            change,
            apply_=apply_,
            backup=backup,
            apply_hint=shlex.join(hint),
            project_binding=project_binding,
        )


@hook_command.command(name="uninstall")
@click.option(
    "--host",
    "host",
    required=True,
    type=click.Choice(known_hosts()),
    help="Host whose hook config to remove STM's PostToolUse hook from.",
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    help="Write the change (default: dry-run preview). Backs up any prior file "
    "to <path>.bak (.bak.1, … if one already exists).",
)
def hook_uninstall_command(host: str, apply_: bool) -> None:
    """Remove STM's PostToolUse hook from a host's config (symmetric to install).

    Removes the handlers in the form ``install`` writes, leaving other hooks
    untouched; one that only looks like STM's hook is named by location. A
    no-op when the config is absent or holds no such handler, except that
    empty hook containers (an empty matcher
    group, event list or ``hooks`` section) are still pruned, and reported as
    such. Default is a dry-run preview; ``--apply`` writes
    (backing up the prior file) under the same locked plan+apply span as
    ``install``."""
    # Lazy import: see hook_install_command.
    from memtomem_stm.cli import hook_hosts
    from memtomem_stm.cli._write_lock import hook_hosts_write_lock

    with hook_hosts_write_lock(enabled=apply_):
        try:
            change = hook_hosts.plan_uninstall(host)
            backup = hook_hosts.apply_change(change) if apply_ else None
        except hook_hosts.HookInstallError as exc:
            # One choke point for every ``HookInstallError`` raise: the
            # messages interpolate a config path and a parser's own text, and
            # this is where they become terminal output (#780).
            raise click.ClickException(_disp(str(exc))) from exc
        _emit_hook_change(change, apply_=apply_, backup=backup)

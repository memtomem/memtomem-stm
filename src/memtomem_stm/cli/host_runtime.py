"""Managed runtime policy serialized into MCP and native-hook registrations.

Host applications do not consistently inherit the shell environment in which
``mms register`` / ``mms hook install`` ran.  Keep the small set of settings
that define the shared-daemon contract in the registration itself so an MCP
server and a native hook discover the same warm daemon generation.

The words of the hook command ``mms hook install`` writes are defined here
too (:func:`hook_command_words`), next to the reader that decides whether an
existing command has that form (:func:`owned_hook_command`).

This module is intentionally internal to the CLI.  It does not add another
public configuration model: the existing ``STMConfig`` fields and environment
variables remain the source of truth at runtime.
"""

from __future__ import annotations

import decimal
import json
import math
import re
import shlex
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_DAEMON_GRACE_SECONDS = 1.0

_USE_DAEMON_ENV = "MEMTOMEM_STM_HOOK__USE_DAEMON"
_SURFACING_USE_DAEMON_ENV = "MEMTOMEM_STM_SURFACING__USE_DAEMON"
_SURFACING_TIMEOUT_ENV = "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS"
_DAEMON_TIMEOUT_ENV = "MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS"
_PERSIST_QUERY_TEXT_ENV = "MEMTOMEM_STM_SURFACING__PERSIST_QUERY_TEXT"

_TRUE = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALSE = frozenset({"0", "false", "f", "no", "n", "off"})

HOOK_ENTRY_POINT = "memtomem-stm"
"""The entry-point name ``mms hook install`` writes, bare or after ``uv run``."""

_UV_LAUNCHER_HEAD = ("uv", "run", "--directory")
_DAEMON_FLAGS = {True: "--use-daemon", False: "--no-daemon"}
_PERSIST_FLAGS = {True: "--persist-query-text", False: "--no-persist-query-text"}


def hook_launcher(directory: str | None = None) -> list[str]:
    """The launcher words of an installed hook command: the bare console
    script, or ``uv run --directory <directory>`` in front of it."""
    if directory is None:
        return [HOOK_ENTRY_POINT]
    return [*_UV_LAUNCHER_HEAD, directory, HOOK_ENTRY_POINT]


def hook_command_words(
    launcher: Sequence[str], host: str, policy_words: Sequence[str]
) -> list[str]:
    """The words of an installed hook command. ``mms hook install`` joins them
    with ``shlex.join``, and :func:`owned_hook_command` reads a command back
    through this same function, so the two cannot drift apart."""
    return [*launcher, "hook", "--host", host, *policy_words]


def _policy_words(daemon_flag: str, surfacing: str, daemon: str, persist_flag: str) -> list[str]:
    """The runtime-setting words of an installed hook command, in the order
    every release since 0.1.40 has written them. A new written form is added
    beside this one, never by editing it: commands written by older releases
    must stay recognizable."""
    return [
        daemon_flag,
        "--surfacing-timeout-seconds",
        surfacing,
        "--daemon-timeout-seconds",
        daemon,
        persist_flag,
    ]


_SHELL_SPACE = frozenset(" \t\r\n")
_SHELL_PUNCTUATION = "|&;<>"
_PLAIN_RUN = re.compile(r"[^ \t\r\n|&;<>'\"\\]+")
_PUNCTUATION_RUN = re.compile(r"[|&;<>]+")
_DOUBLE_QUOTED_RUN = re.compile(r'[^"\\]+')


def _lenient_shell_tokens(command: str) -> list[str]:
    """The words ``shlex.shlex(command, posix=True, punctuation_chars="|&;<>")``
    reads with ``whitespace_split`` on and no comment characters; on a parse
    error (an unbalanced quote, a trailing ``\\``), the words read before it,
    an empty word, then the ``str.split()`` words of the whole line, so
    neither reading is lost. An approximation of the shell, used only to
    decide whether a handler that ``mms hook install`` does not own still
    looks like STM's hook, never to act on it or read settings from it.

    Read here in time linear in the line's length: ``shlex`` builds each word
    one character at a time by concatenation, which is quadratic in a word's
    length (#1498). The reading is ``shlex``'s:

    * a word ends at a space, tab, CR or LF, or where a run of ``|&;<>``
      starts, and such a run is a word of its own;
    * ``'…'`` is literal, and ``"…"`` is literal except that ``\\`` before
      ``"`` or ``\\`` stands for that character (before any other, both are
      kept);
    * outside quotes, ``\\`` stands for the character after it;
    * a quote pair makes a word even when it is empty (``''``).
    """
    words: list[str] = []
    end = len(command)
    i = 0
    while True:
        while i < end and command[i] in _SHELL_SPACE:
            i += 1
        if i == end:
            return words
        punctuation = _PUNCTUATION_RUN.match(command, i)
        if punctuation is not None:
            words.append(punctuation.group())
            i = punctuation.end()
            continue
        parts: list[str] = []
        while i < end:
            char = command[i]
            if char in _SHELL_SPACE or char in _SHELL_PUNCTUATION:
                break
            if char == "'":
                close = command.find("'", i + 1)
                if close < 0:
                    return _unparsed(words, command)
                parts.append(command[i + 1 : close])
                i = close + 1
            elif char == '"':
                i += 1
                while True:
                    run = _DOUBLE_QUOTED_RUN.match(command, i)
                    if run is not None:
                        parts.append(run.group())
                        i = run.end()
                    if i == end:
                        return _unparsed(words, command)
                    if command[i] == '"':
                        i += 1
                        break
                    # A ``\`` inside double quotes.
                    if i + 1 == end:
                        return _unparsed(words, command)
                    escaped = command[i + 1]
                    parts.append(escaped if escaped in '"\\' else "\\" + escaped)
                    i += 2
            elif char == "\\":
                if i + 1 == end:
                    return _unparsed(words, command)
                parts.append(command[i + 1])
                i += 2
            else:
                plain = _PLAIN_RUN.match(command, i)
                assert plain is not None  # ``char`` is none of the above
                parts.append(plain.group())
                i = plain.end()
        words.append("".join(parts))


def _unparsed(words: list[str], command: str) -> list[str]:
    # The empty word keeps a pair from forming across the two readings: it
    # is neither an executable name nor ``hook``.
    return [*words, "", *command.split()]


HOOK_FLAG_NAMES = frozenset(
    {_USE_DAEMON_ENV, _SURFACING_TIMEOUT_ENV, _DAEMON_TIMEOUT_ENV, _PERSIST_QUERY_TEXT_ENV}
)
"""The variables :func:`runtime_env_overrides` names, spelled as it spells them."""

MCP_FLAG_NAMES = frozenset(
    {_SURFACING_USE_DAEMON_ENV, _SURFACING_TIMEOUT_ENV, _PERSIST_QUERY_TEXT_ENV}
)
"""The variables :meth:`HostRuntimePolicy.mcp_env` names, spelled as it spells
them: the keys of :data:`SERVER_FLAGS_CHANNEL_ENV`."""

RUNTIME_FLAG_NAMES = HOOK_FLAG_NAMES | MCP_FLAG_NAMES
"""Every variable a :func:`hook_flags_scope` carries: the hook's flags, or the
MCP server's registration policy (#1544)."""

HOOK_FLAGS_CHANNEL_ENV = "MEMTOMEM_STM_HOOK_FLAGS"
"""How a detached daemon receives the flags of the process that spawned it.

``daemon.spawn`` writes it into the child's environment only, and only
``mms daemon run --detached`` reads it: no settings build reads it, so an
inherited copy changes nothing anywhere else. It is not a settings field (it
has no ``__``), like ``MEMTOMEM_STM_HOOK_SURFACE_TOOLS``. Its keys are
:data:`RUNTIME_FLAG_NAMES`: a daemon the MCP server spawns is handed the
server's flags the same way."""

SERVER_FLAGS_CHANNEL_ENV = "MEMTOMEM_STM_SERVER_FLAGS"
"""How the MCP server receives its registration's runtime policy (#1544).

:meth:`HostRuntimePolicy.mcp_env` writes it beside the flat variables, with
the same values, and only ``server.main`` reads it: it applies the policy
through :func:`hook_flags_scope`, so neither a ``null`` parent block nor a
case variant of the field in the block's JSON outranks it. Not a settings
field (no ``__``). ``daemon.spawn`` leaves it out of a daemon's environment,
and the SDK starts upstream servers with an allowlist environment."""

_HOOK_FLAGS: ContextVar[Mapping[str, str] | None] = ContextVar("_HOOK_FLAGS", default=None)


@contextmanager
def hook_flags_scope(flags: Mapping[str, str]) -> Iterator[None]:
    """Apply *flags* to every ``STMConfig`` built in this context (#1537).

    *flags* maps :data:`HOOK_FLAG_NAMES` to the strings
    :func:`runtime_env_overrides` returns, or :data:`MCP_FLAG_NAMES` to the
    strings :meth:`HostRuntimePolicy.mcp_env` writes (the MCP server,
    #1544); ``{}`` means no flags, also over an
    enclosing scope. ``STMConfig`` lays them over what the environment source
    read, so no spelling of a variable, no case variant of the field in the
    block's JSON and no ``null`` block outranks them. A context variable, not
    the environment: a build in another context (a thread started without a
    copy of this one) does not see it, and calls that overlap in one process
    do not change each other's builds. The scope resets on every exit.

    Here, not in ``config``, because the hook enters it before it reads its
    payload, and a call that never builds its settings must not import them.
    """
    token = _HOOK_FLAGS.set(dict(flags))
    try:
        yield
    finally:
        _HOOK_FLAGS.reset(token)


def active_hook_flags() -> dict[str, str]:
    """The flags of the innermost :func:`hook_flags_scope`, or ``{}``."""
    return dict(_HOOK_FLAGS.get() or {})


def encode_hook_flags_channel(flags: Mapping[str, str]) -> str:
    """A flags channel's value for *flags*: :data:`HOOK_FLAGS_CHANNEL_ENV`'s
    and :data:`SERVER_FLAGS_CHANNEL_ENV`'s."""
    return json.dumps(dict(flags), sort_keys=True)


class HookFlagsChannelError(ValueError):
    """A flags channel (:data:`HOOK_FLAGS_CHANNEL_ENV`,
    :data:`SERVER_FLAGS_CHANNEL_ENV`) is not what its writer writes. The
    message names the variable, never its value."""


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``json.loads``'s ``object_pairs_hook`` that refuses a repeated member,
    which would otherwise let the later one win."""
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("repeated member")
    return members


def _decode_flags_channel(
    raw: str, *, variable: str, names: frozenset[str], exact: bool
) -> dict[str, str]:
    try:
        flags = json.loads(raw, object_pairs_hook=_unique_members)
    except (ValueError, RecursionError):  # deep nesting exhausts the decoder's stack
        flags = None
    if (
        not isinstance(flags, dict)
        or not (set(flags) == names if exact else set(flags) <= names)
        or not all(isinstance(value, str) for value in flags.values())
    ):
        what = "exactly the MCP registration's" if exact else "the runtime"
        raise HookFlagsChannelError(f"{variable} is not a JSON object of {what} flag variables")
    return flags


def decode_hook_flags_channel(raw: str) -> dict[str, str]:
    """Read :data:`HOOK_FLAGS_CHANNEL_ENV` back: a JSON object whose keys are
    some of :data:`RUNTIME_FLAG_NAMES`, each once, and whose values are
    strings, or :class:`HookFlagsChannelError`."""
    return _decode_flags_channel(
        raw, variable=HOOK_FLAGS_CHANNEL_ENV, names=RUNTIME_FLAG_NAMES, exact=False
    )


def decode_server_flags_channel(raw: str) -> dict[str, str]:
    """Read :data:`SERVER_FLAGS_CHANNEL_ENV` back: a JSON object whose keys are
    exactly :data:`MCP_FLAG_NAMES`, each once, and whose values are strings,
    or :class:`HookFlagsChannelError`. Exactly, because a key left out would
    leave its field to the environment — for ``persist_query_text``, the raw
    query text the registration asked to hash."""
    return _decode_flags_channel(
        raw, variable=SERVER_FLAGS_CHANNEL_ENV, names=MCP_FLAG_NAMES, exact=True
    )


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def _parse_positive_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    return value


def format_seconds(value: float) -> str:
    """Stable, compact rendering for argv/environment serialization."""
    return format(value, ".15g")


_WORD_DIGITS = decimal.Context(prec=15)
"""The precision :func:`format_seconds` writes, for stepping a word up."""


def _daemon_word(surfacing_word: str, surfacing: float, daemon: float) -> str:
    """The daemon deadline word to write beside ``surfacing_word``: *daemon*,
    raised to keep the hook round-trip outside the daemon's LTM deadline.

    The hook timeout covers connect, request framing, the daemon-side LTM
    search, and the reply, so it needs a margin above the LTM search deadline
    instead of expiring first and turning a valid late result into an
    apparent daemon failure. The only place that margin is applied: install
    (:meth:`HostRuntimePolicy.hook_args`) and the hook
    (:func:`runtime_env_overrides`) both call this, so they write one word.

    The grace applies to the words the build reads, not to the values before
    spelling: each word rounds on its own, so ``surfacing + 1`` spelled can
    read back below the spelled surfacing deadline plus one, or equal to it
    (#1594). With ``s`` and ``d`` the words read back as floats, the word
    keeps ``d >= s + 1.0`` in float arithmetic and ``d > s`` (``s + 1.0`` can
    equal ``s`` from ``2**53``), stepping up one 15-digit unit at a time when
    the nearest spelling misses.

    It never steps a word that reads as finite to one that reads as infinity,
    which the build rejects: above the largest word that reads as finite,
    ``1.79769313486231e+308``, there is none, so that surfacing word keeps an
    equal daemon word. A surfacing word that reads as infinity (the build
    rejects it), or a first word that already does, is returned as before."""
    spelled = float(surfacing_word)
    if not math.isfinite(spelled):
        return format_seconds(max(daemon, surfacing + _DAEMON_GRACE_SECONDS))
    floor = spelled + _DAEMON_GRACE_SECONDS
    word = format_seconds(max(daemon, floor))
    while math.isfinite(float(word)) and not (float(word) >= floor and float(word) > spelled):
        step = format_seconds(float(_WORD_DIGITS.next_plus(decimal.Decimal(word))))
        if not math.isfinite(float(step)):
            break
        word = step
    return word


def writable_seconds(value: float) -> bool:
    """Whether ``value``, written by :func:`format_seconds`, reads back as a
    deadline the hook keeps: a positive finite number. ``inf``, ``nan`` and
    ``1.7976931348623157e308`` (written ``1.79769313486232e+308``, which reads
    back as infinity) do not. Defined by the hook's own reader, so the writer
    cannot accept what the reader drops."""
    return _parse_positive_float(format_seconds(value)) is not None


class UnwritableDeadlineError(ValueError):
    """A resolved deadline :func:`writable_seconds` refuses: the hook would
    ignore it in the command."""

    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field
        """The ``STMConfig`` field the deadline is resolved from, dotted."""


@dataclass(frozen=True)
class PartialHostRuntimePolicy:
    """Settings recovered from an existing managed registration."""

    use_daemon: bool | None = None
    surfacing_timeout_seconds: float | None = None
    daemon_timeout_seconds: float | None = None
    persist_query_text: bool | None = None


@dataclass(frozen=True)
class HostRuntimePolicy:
    """Concrete policy written into a host registration."""

    use_daemon: bool
    surfacing_timeout_seconds: float
    daemon_timeout_seconds: float
    persist_query_text: bool = False

    def mcp_env(self) -> dict[str, str]:
        """Environment values managed for a newly-created MCP registration.

        The policy twice: as flat variables, which an older release run from
        the same registration still reads, and in
        :data:`SERVER_FLAGS_CHANNEL_ENV`, which the server applies over a
        ``null`` parent block and a case variant of the field in its JSON
        (#1544). The channel wins, so a flat variable edited alone changes
        nothing."""
        surfacing = self.surfacing_timeout_seconds
        flat = {
            _SURFACING_USE_DAEMON_ENV: "true" if self.use_daemon else "false",
            # ``format_seconds`` rounds the largest doubles to a spelling that
            # reads back as infinity, which STMConfig refuses (#1522). The
            # server reads this with STMConfig, not the hook's reader, so keep
            # such a value finite with its shortest exact spelling.
            _SURFACING_TIMEOUT_ENV: (
                format_seconds(surfacing) if writable_seconds(surfacing) else repr(surfacing)
            ),
            _PERSIST_QUERY_TEXT_ENV: "true" if self.persist_query_text else "false",
        }
        return {**flat, SERVER_FLAGS_CHANNEL_ENV: encode_hook_flags_channel(flat)}

    def hook_args(self) -> list[str]:
        """Cross-platform flags managed in a native hook command.

        Raises :class:`UnwritableDeadlineError` for a deadline the hook would
        drop. The surfacing deadline is checked first: a writable one keeps
        ``surfacing + 1`` writable, so a daemon deadline that fails comes from
        the daemon setting itself.

        The daemon word is the one the hook builds from these words
        (:func:`_daemon_word`), so reading the command back changes nothing."""
        if not writable_seconds(self.surfacing_timeout_seconds):
            raise UnwritableDeadlineError("surfacing.timeout_seconds")
        surfacing_word = format_seconds(self.surfacing_timeout_seconds)
        daemon_word = _daemon_word(
            surfacing_word, self.surfacing_timeout_seconds, self.daemon_timeout_seconds
        )
        if _parse_positive_float(daemon_word) is None:
            raise UnwritableDeadlineError("hook.daemon_timeout_seconds")
        return _policy_words(
            _DAEMON_FLAGS[self.use_daemon],
            surfacing_word,
            daemon_word,
            _PERSIST_FLAGS[self.persist_query_text],
        )


@dataclass(frozen=True)
class OwnedHookCommand:
    """A hook command in the form ``mms hook install`` writes."""

    launcher: tuple[str, ...]
    """:func:`hook_launcher`'s words for the command."""
    settings: PartialHostRuntimePolicy
    """The command's flags parsed into a policy, which install carries over on
    refresh; every field ``None`` for a command without them. Not the hook's
    input: a deadline the hook keeps but its build rejects (one
    ``format_seconds`` writes as ``1.79769313486232e+308``) is dropped here.
    The hook's input from the flags is :meth:`env_overrides`."""
    policy_words: tuple[str, ...] = ()
    """The command's six setting words as written, or none."""

    def env_overrides(self) -> dict[str, str]:
        """The flags ``mms hook`` applies from the command
        (:func:`hook_flags_scope`), before its build validates them."""
        return _hook_overlay(self.policy_words)


# What ``format_seconds`` can write for a deadline, read as text: digits, an
# optional fraction and an optional exponent, or ``inf`` / ``nan``. Text and
# not a parsed number, because releases wrote ``inf``, ``nan`` and
# ``1.79769313486232e+308`` (which ``float`` reads as infinity) when given
# such a deadline, so the slot cannot require a finite value. ``9.0`` passes
# where the writer prints ``9``; ``9e`` and ``1..2`` are not numbers at all.
_NUMBER = r"(?:[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?|inf|nan)"
_POLICY_TAIL = re.compile(
    " "
    + " ".join(
        _policy_words(
            "(" + "|".join(_DAEMON_FLAGS.values()) + ")",
            f"({_NUMBER})",
            f"({_NUMBER})",
            "(" + "|".join(_PERSIST_FLAGS.values()) + ")",
        )
    )
)
# ``/…``, ``C:\…`` or ``C:/…``, ``\\server\…``. The writer takes the directory
# from ``Path.cwd()``, and a relative word can mean something else to a host
# shell: ``shlex.join`` leaves ``@project`` bare, which PowerShell splats.
_ABSOLUTE_DIRECTORY = re.compile(r"/|[A-Za-z]:[\\/]|\\\\")


def owned_hook_command(command: str, host: str) -> OwnedHookCommand | None:
    """``command`` read as a hook command ``mms hook install --host <host>``
    writes, or ``None`` when it does not have that form.

    The form is :func:`hook_command_words` joined by ``shlex.join``: a
    :func:`hook_launcher`, ``hook --host <host>``, then either nothing or the
    six setting words. The directory of a ``uv run`` launcher is any absolute
    path and each deadline is a number as ``format_seconds`` spells one, or
    ``inf`` / ``nan``; everything else is
    fixed, down to the spacing and the quoting ``shlex.join`` chooses.

    The last step decides: the command must equal the join of the words read
    from it. The steps before only propose those words, so a mistake in them
    can refuse a command but cannot accept one the writer's join would not
    produce. Nothing here models a shell, and the cost is linear in the
    command's length (no ``shlex.split``)."""
    marker = " " + " ".join(hook_command_words((), host, ()))
    at = command.rfind(marker)
    if at < 0:
        return None
    head, tail = command[:at], command[at + len(marker) :]
    policy_words: list[str] = []
    if tail:
        match = _POLICY_TAIL.fullmatch(tail)
        if match is None:
            return None
        policy_words = _policy_words(*match.groups())
    if head == HOOK_ENTRY_POINT:
        launcher = hook_launcher()
    else:
        before, after = " ".join(_UV_LAUNCHER_HEAD) + " ", " " + HOOK_ENTRY_POINT
        if not (head.startswith(before) and head.endswith(after)):
            return None
        directory = _unquoted(head[len(before) : len(head) - len(after)])
        if "\x00" in directory or not _ABSOLUTE_DIRECTORY.match(directory):
            return None
        launcher = hook_launcher(directory)
    if shlex.join(hook_command_words(launcher, host, policy_words)) != command:
        return None
    return OwnedHookCommand(tuple(launcher), _hook_settings(policy_words), tuple(policy_words))


def _unquoted(word: str) -> str:
    """The string ``shlex.quote`` wrote ``word`` for, when it is one of the
    two shapes ``shlex.quote`` writes; any other text comes back unchanged
    and fails the comparison in :func:`owned_hook_command`."""
    if len(word) >= 2 and word[0] == word[-1] == "'":
        return word[1:-1].replace("'\"'\"'", "'")
    return word


def _hook_overlay(policy_words: Sequence[str]) -> dict[str, str]:
    """The variables ``mms hook`` sets when given ``policy_words``: the strings
    its Click options hand :func:`runtime_env_overrides` (each daemon and
    persist flag's ``flag_value``, the deadline words as written)."""
    if not policy_words:
        return {}
    daemon_flag, _, surfacing, _, daemon, persist_flag = policy_words
    return runtime_env_overrides(
        use_daemon="true" if daemon_flag == _DAEMON_FLAGS[True] else "false",
        surfacing_timeout_seconds=surfacing,
        daemon_timeout_seconds=daemon,
        persist_query_text="true" if persist_flag == _PERSIST_FLAGS[True] else "false",
    )


def _hook_settings(policy_words: Sequence[str]) -> PartialHostRuntimePolicy:
    """``policy_words`` parsed into a policy.

    Read from :func:`_hook_overlay`, so a deadline that is not a positive
    finite number is dropped and, beside a usable surfacing deadline, the
    daemon deadline follows :func:`_daemon_word`'s grace rule and its finite
    fallback, as at run time. A value that the overlay
    writes but that does not read back as finite is dropped too."""
    overlay = _hook_overlay(policy_words)
    return PartialHostRuntimePolicy(
        use_daemon=_parse_bool(overlay.get(_USE_DAEMON_ENV)),
        surfacing_timeout_seconds=_parse_positive_float(overlay.get(_SURFACING_TIMEOUT_ENV)),
        daemon_timeout_seconds=_parse_positive_float(overlay.get(_DAEMON_TIMEOUT_ENV)),
        persist_query_text=_parse_bool(overlay.get(_PERSIST_QUERY_TEXT_ENV)),
    )


def resolve_host_runtime_policy(
    *,
    existing: PartialHostRuntimePolicy | None = None,
    use_daemon: bool | None = None,
    surfacing_timeout_seconds: float | None = None,
    config_path: str | Path | None = None,
) -> HostRuntimePolicy:
    """Resolve CLI overrides > existing registration > effective config.

    *existing* is the settings of the hook command being replaced
    (:attr:`OwnedHookCommand.settings`), ``None`` for a fresh registration.
    Query text remains non-persistent for a fresh managed registration.  An
    existing registration that explicitly opted in is retained on refresh;
    ``--inherit-runtime-env`` is the escape hatch for removing all serialized
    management from a hook command.

    *config_path* is the config file the caller is registering or diagnosing
    (#839): ``init``/``register`` serialize that exact path into the managed
    entry's environment, so the policy must resolve against it too — a bare
    construction reads the default/env path, which can name a different file.
    """
    from memtomem_stm.config import stm_config_for_cli

    # No log line here (#847 review round 1): the command that invoked the
    # resolution owns the failure's output — ``mms hook install`` renders a
    # ClickException with the env-var hint, and a resolver-side
    # ``exc_info`` log printed the raw traceback right before it.
    config = stm_config_for_cli(config_path)
    if existing is None:
        existing = PartialHostRuntimePolicy()
    policy = HostRuntimePolicy(
        use_daemon=(
            use_daemon
            if use_daemon is not None
            else existing.use_daemon
            if existing.use_daemon is not None
            else config.hook.use_daemon
        ),
        surfacing_timeout_seconds=(
            surfacing_timeout_seconds
            if surfacing_timeout_seconds is not None
            else existing.surfacing_timeout_seconds
            if existing.surfacing_timeout_seconds is not None
            else config.surfacing.timeout_seconds
        ),
        daemon_timeout_seconds=(
            existing.daemon_timeout_seconds
            if existing.daemon_timeout_seconds is not None
            else config.hook.daemon_timeout_seconds
        ),
        persist_query_text=(
            existing.persist_query_text if existing.persist_query_text is not None else False
        ),
    )
    # Not raised above the surfacing deadline here: :meth:`hook_args` raises
    # the word it writes from the spelled surfacing word, as the hook does.
    return policy


def runtime_env_overrides(
    *,
    use_daemon: str | None,
    surfacing_timeout_seconds: str | None,
    daemon_timeout_seconds: str | None,
    persist_query_text: str | None,
) -> dict[str, str]:
    """Validate runtime flag strings and return the env overlay to apply.

    Values deliberately arrive as strings so a hand-edited invalid number does
    not let Click exit 2 in a non-interactive host hook.  Invalid values are
    omitted and the ambient/default configuration wins.  When both deadlines
    are usable, the hook deadline is normalized above the surfacing deadline.
    """
    overrides: dict[str, str] = {}
    parsed_use_daemon = _parse_bool(use_daemon)
    if parsed_use_daemon is not None:
        overrides[_USE_DAEMON_ENV] = "true" if parsed_use_daemon else "false"

    surfacing = _parse_positive_float(surfacing_timeout_seconds)
    daemon = _parse_positive_float(daemon_timeout_seconds)
    if surfacing is not None:
        surfacing_word = format_seconds(surfacing)
        overrides[_SURFACING_TIMEOUT_ENV] = surfacing_word
        overrides[_DAEMON_TIMEOUT_ENV] = _daemon_word(surfacing_word, surfacing, daemon or 0.0)
    elif daemon is not None:
        overrides[_DAEMON_TIMEOUT_ENV] = format_seconds(daemon)

    parsed_persist = _parse_bool(persist_query_text)
    if parsed_persist is not None:
        overrides[_PERSIST_QUERY_TEXT_ENV] = "true" if parsed_persist else "false"
    return overrides


__all__ = [
    "HOOK_ENTRY_POINT",
    "HOOK_FLAGS_CHANNEL_ENV",
    "HOOK_FLAG_NAMES",
    "MCP_FLAG_NAMES",
    "RUNTIME_FLAG_NAMES",
    "SERVER_FLAGS_CHANNEL_ENV",
    "HookFlagsChannelError",
    "HostRuntimePolicy",
    "OwnedHookCommand",
    "PartialHostRuntimePolicy",
    "UnwritableDeadlineError",
    "active_hook_flags",
    "decode_hook_flags_channel",
    "decode_server_flags_channel",
    "encode_hook_flags_channel",
    "format_seconds",
    "hook_flags_scope",
    "hook_command_words",
    "hook_launcher",
    "owned_hook_command",
    "resolve_host_runtime_policy",
    "runtime_env_overrides",
    "writable_seconds",
]

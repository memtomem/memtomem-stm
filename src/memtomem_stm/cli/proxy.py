"""CLI commands for managing the memtomem-stm proxy gateway."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib
import io
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from collections.abc import Callable, Iterator, Mapping
from contextlib import AsyncExitStack, contextmanager, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Context, Decimal
from pathlib import Path
from functools import wraps
from typing import IO, TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, TextIO, TypeGuard, cast
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

import click
from click.core import ParameterSource

if TYPE_CHECKING:
    import httpx

    from memtomem_stm.config import EnvSTMConfigLoad
    from memtomem_stm.proxy.config import ProxyConfig
    from memtomem_stm.proxy.tuner import TuningRecommendation

from memtomem_stm.cli._defaults import (
    _CONFIG_PATH_ENV,
    DEFAULT_PROXY_CONFIG,
    DEMO_CLIENT_PROMPT,
    DEMO_TOOL_OVERRIDES,
    resolve_cli_config_path,
)

# Re-exported deliberately: ``_disp`` and ``_disp_escapes`` were defined here
# until #760 moved them to a leaf every CLI module can import. Importing them
# under their own names keeps this module's ~100 call sites, ``_shell_join``,
# and every existing ``from memtomem_stm.cli.proxy import _disp`` working
# unchanged — which is what makes that move a pure refactor.
from memtomem_stm.cli._display import _disp, _disp_escapes
from memtomem_stm.cli._text_stdout import (
    for_stderr,
    for_stdout,
    install_text_stdout,
    note_command,
)
from memtomem_stm.utils.json_out import dumps as _json_dumps
from memtomem_stm.utils.json_out import dumps_for_stdout as _stdout_json
from memtomem_stm.utils.json_out import first_nonfinite_path
from memtomem_stm.utils.json_out import has_lone_surrogate, unencodable_field
from memtomem_stm.cli._write_lock import (
    CONFIG_ENV_REJECTED,
    ConfigPathRefused,
    ConfigNumberUnwritable,
    ConfigWriteError,
    rejected_env_write_error,
    with_config_write_lock,
)
from memtomem_stm.cli.host_runtime import (
    format_seconds,
    hook_launcher,
    resolve_host_runtime_policy,
)
from memtomem_stm.mms.claude_config import (
    CLAUDE_CONFIG_UNKNOWN_REASONS,
    ClaudeConfigUnknown,
    claude_config_candidates,
    claude_global_config,
    claude_project_key,
    read_claude_global_config,
)
from memtomem_stm.mms.import_hosts import (
    _DANGEROUS_ENV_KEYS,
    _PYTHON_COMMAND_RE,
    _STM_COMMAND_NAMES,
    _STM_MODULES,
    _desktop_config_path,
    _is_self_reference,
    _mcp_servers,
    _read_json_or_gap,
    _read_json_safely,
    _table_or_gap,
    project_local_gate_message,
    starts_own_program,
)
from memtomem_stm.mms.secrets import REDACTED_DISPLAY
from memtomem_stm.proxy import prefixes, tool_name_budget
from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult
from memtomem_stm.utils.fileio import (
    atomic_write_text,
    read_regular_text,
    unreachable_parent_step,
)
from memtomem_stm.utils.json_equal import json_equal
from memtomem_stm.utils.redact import (
    diagnostic_url as _diagnostic_url,
    exception_summary,
    root_cause_exc as _root_cause_exc,
    sanitize_secrets,
)


def utc_now_iso() -> str:
    """UTC now formatted per RFC §5 (seconds precision, trailing ``Z``)."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# Backward-compatible private alias for this module's decorators. The
# canonical value lives in ``cli._defaults`` so sibling command modules do
# not need to import this large, mutually dependent module.
_DEFAULT_CONFIG = DEFAULT_PROXY_CONFIG
logger = logging.getLogger(__name__)

# `_DANGEROUS_ENV_KEYS`, `_BLOCKED_IMPORT_NAMES`, `_desktop_config_path`,
# `_read_json_safely`, `_is_self_reference` — re-imported from
# `mms.import_hosts` (single definition, shared with `mms import`).


# Style policy — color and bold carry *different* signals so visual weight
# stays meaningful.
#
# * red + bold → abort-worthy errors (``Error:``)
# * red       → bad-state keywords that shade a line but shouldn't shout
#   (e.g. ``DISCONNECTED`` in ``mms health``)
# * yellow    → non-abort warnings (``Warning:``, retry hints)
# * green     → successful-action verbs/labels (``Added``, ``Saved to:``)
# * bold      → section / table headers (no color)
#
# Click already strips ANSI when the output stream isn't a TTY (pipes, CI,
# ``CliRunner``), but Click 8.3 does *not* honor ``NO_COLOR`` on real TTYs.
# We enforce it here so the behavior matches https://no-color.org — presence
# of the var (even empty) disables color per the spec.
def _color_on() -> bool:
    return "NO_COLOR" not in os.environ


def _err(s: str) -> str:
    return click.style(s, fg="red", bold=True) if _color_on() else s


def _warn(s: str) -> str:
    return click.style(s, fg="yellow") if _color_on() else s


def _ok(s: str) -> str:
    return click.style(s, fg="green") if _color_on() else s


def _bad(s: str) -> str:
    return click.style(s, fg="red") if _color_on() else s


def _hdr(s: str) -> str:
    return click.style(s, bold=True) if _color_on() else s


def _split_args(args_str: str) -> list[str]:
    """Tokenize a stdio-server ``--args`` / prompt-args string.

    POSIX: plain ``shlex.split``. Windows: same POSIX-style quoting, but with
    backslash-escape disabled so ``D:\\a\\repo\\tests\\_x.py`` round-trips —
    default ``shlex.split`` would chew ``\\a``, ``\\t``, ``\\_`` as escapes
    and emit ``D:arepotests_x.py``, which would later be passed to the child
    interpreter as a (mangled, relative) path. Raises ``ValueError`` on
    unclosed quotes, matching ``shlex.split``'s contract.

    Trade-off: with ``escape=""`` an embedded quote-escape (``\\"`` inside a
    double-quoted token) is no longer recognized on Windows. Acceptable
    because Windows-native ``cmd.exe`` quoting uses ``^`` rather than ``\\``,
    and backslash-as-path-separator is the dominant case in this surface.
    """
    if sys.platform == "win32":
        lex = shlex.shlex(args_str, posix=True)
        lex.whitespace_split = True
        lex.commenters = ""
        lex.escape = ""
        return list(lex)
    return shlex.split(args_str)


# cmd.exe metacharacters that a double-quoted span renders literal. ``%`` is
# included not to stop ``%VAR%`` expansion (quoting can't — it runs first) but
# because a quoted span keeps any metacharacter *introduced by the expanded
# value* (e.g. a var whose value contains ``&``) from splitting the command.
# ``!`` is excluded: it is inert unless the user opted into ``cmd /v:on``, and
# there ``!VAR!`` expands even inside double quotes, so quoting cannot help it.
# See ``_cmd_quote``'s docstring for the residuals.
_CMD_NEEDS_QUOTE = set(' \t"&|<>^()%')


def _cmd_quote(token: str) -> str:
    """Quote one token for paste at an interactive ``cmd.exe`` prompt / ``cmd /c``.

    ``subprocess.list2cmdline`` implements MS C-runtime *argv* quoting only —
    it wraps tokens containing whitespace/quotes/empty but leaves cmd.exe
    *shell* metacharacters (``& | < > ^ ( )``) unprotected in tokens without
    whitespace, so ``C:\\a&b\\cfg.json`` pasted into cmd.exe splits the command
    at ``&`` (#749). This wraps any token carrying a metacharacter in double
    quotes — inside a quoted span cmd treats those chars as literal — while
    keeping metachar-free tokens (incl. plain backslash paths) untouched so the
    hint templates' ``<name>`` metavars stay readable.

    Embedded ``"`` is escaped as ``""`` rather than ``list2cmdline``'s ``\\"``:
    cmd ignores the backslash, so ``\\"`` toggles cmd's quote state and exposes
    the following metacharacters; ``""`` keeps quote parity while the modern
    ucrt argv parser reads the pair as one literal quote. Backslash runs are
    doubled before an emitted quote per the MS argv rules.

    A token containing ``%`` is quoted too: quoting cannot stop a *defined*
    ``%VAR%`` from expanding (that runs before quote processing), but it keeps
    metacharacters in the *expanded value* from splitting the command — an
    unquoted ``%VAR%`` whose value is ``a&whoami`` would otherwise run
    ``whoami`` as a second command.

    Residual limitations (batch-file paste is out of scope): a *defined*
    ``%VAR%`` still expands (only its value's metacharacters are neutralized),
    and ``!VAR!`` expands under ``cmd /v:on`` delayed expansion even inside
    double quotes — that one is not defeatable by quoting.
    """
    if token and not (set(token) & _CMD_NEEDS_QUOTE):
        return token
    out = ['"']
    backslashes = 0
    for ch in token:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            out.append("\\" * (backslashes * 2))
            backslashes = 0
            out.append('""')
        else:
            out.append("\\" * backslashes)
            backslashes = 0
            out.append(ch)
    out.append("\\" * (backslashes * 2))
    out.append('"')
    return "".join(out)


# Two overlapping reasons a value cannot be rendered into a paste hint, both
# resolved by refusing the whole command rather than quoting or escaping it.
#
# CR/LF/NUL break the *paste*, and the failure mode differs by shell — which is
# why this is a different class from the ``_cmd_quote`` metacharacters (#749):
#   - Windows cmd.exe / the interactive console consume a pasted newline as
#     Enter *even inside an open quoted span*, submitting the truncated prefix
#     as its own command — quoting genuinely cannot defeat this (#751).
#   - POSIX shells DO contain a newline inside ``shlex``'s single quotes (the
#     paste is a valid multi-line command, not an early submit), but that
#     shatters the one-line ``next:``/``run:`` rendering; NUL is unrepresentable
#     everywhere.
# Rejecting uniformly (rather than only on win32) keeps the guard testable on
# both CI legs. A JSON config (plain ``json.loads``, no character validation on
# server names/``command``/env values) can carry any of these into a token.
# No longer tested directly — the wider display class below subsumes it — but
# kept because it records *which* characters would still have to be refused if
# the display reason ever went away, and a test pins the subset relation so it
# cannot drift into decoration.
_HINT_UNSAFE_CHARS = frozenset("\r\n\x00")

# The second reason is display, and it covers a strictly wider set: a rendered
# command is terminal output before it is anything else, so an ESC, a C1 byte,
# a line separator or a BiDi override in a token repaints or reorders the very
# line the user is being asked to read — the #754 hazard, arriving by the other
# half of the same hint. Prose escapes those in place; a command cannot, since
# an escaped token would paste as a *different* server name, so the whole
# command is refused instead. ``_disp_escapes`` is the single definition of the
# class, and it subsumes ``_HINT_UNSAFE_CHARS`` (CR/LF/NUL are all C0); the two
# are kept separate because they justify the refusal for different reasons and
# only the paste-execution one is platform-specific.

# Non-executable fallback (never embeds the raw value). Pasted, the ``#`` line
# is inert on every target shell but by two routes: bash/fish/POSIX sh treat
# ``#`` as a comment; interactive zsh (``interactive_comments`` off by default)
# and cmd.exe instead look ``#`` up as a command, which *normally* fails —
# ``command not found``/unknown command — and short-circuits any ``&&`` tail.
# Residual (documented, not fixed): ``#`` can still resolve via a shell
# alias/function/command hash, or a planted ``#.{cmd,bat,exe}`` on PATH/cwd —
# the same residual the pre-existing ``# Edit ...`` / ``# Remove ...`` fallback
# hints already carry, and below #751's own low severity (the user pastes their
# own hint). No single prefix is a comment on both shell families.
#
# At the few call sites that embed the result as a *fragment* (``--config
# {join}``; ``cd X && {join}``) the tainted value is still fully suppressed — the
# injected newline-tail never survives — but the surrounding app-owned prefix
# (an errored ``--config``, a benign ``cd``) remains. That prefix is never
# attacker-controlled, so no injected command runs (see the composition test).
#
# The wording covers both reasons and is deliberately broader than #751's
# original ``line-break or NUL``, since the same diagnostic now stands in for an
# ESC-, separator- or BiDi-bearing token too (#754). It avoids naming a Unicode
# category: the class spans several (Cc, Cs, Zl, Zp, Cf), so ``control
# characters`` would be false for the separators and the lone surrogates.
_HINT_UNRENDERABLE = (
    "# copy/paste hint unavailable: a value contains characters that cannot be displayed safely"
)


def _shell_join(args: list[str]) -> str:
    """Render a copy/paste command for the current native shell family.

    The win32 leg is cmd.exe-metacharacter-safe (via ``_cmd_quote``), not just
    argv-safe; the POSIX leg (``shlex.join``) already quotes metacharacters.

    An argv carrying a character :func:`_disp_escapes` rejects renders as the
    non-executable ``_HINT_UNRENDERABLE`` diagnostic on *both* legs, for either
    of two reasons. CR/LF/NUL break the paste itself (#751): on Windows a
    pasted newline submits the truncated prefix even inside quotes, on POSIX
    ``shlex`` would contain it but only as a multi-line paste that breaks the
    one-line hint, and NUL is unrepresentable everywhere. Every other member of
    the set — ESC and the rest, whatever :func:`_disp_escapes` currently
    defines — breaks the *display* of the line the user is asked to read
    (#754); quoting preserves such a character faithfully, which is exactly the
    problem. See ``_HINT_UNSAFE_CHARS`` for the per-shell paste rationale and
    :func:`_disp` for why prose escapes where this refuses.

    A character that only the output's encoding lacks is not refused here: the
    result can go to stdout, to stderr or into a ``--json`` document. The command
    is noted instead, and :func:`for_stdout` or :func:`for_stderr` replaces it
    where it is printed (#1901, #1915). A lone token is not noted. It is an
    argument for a caller to build with, and on Windows it can be a bare path
    that prose also holds.
    """
    if any(any(_disp_escapes(ch) for ch in token) for token in args):
        return _HINT_UNRENDERABLE
    if sys.platform == "win32":
        command = " ".join(_cmd_quote(a) for a in args)
    else:
        command = shlex.join(args)
    if len(args) > 1:
        note_command(command, _HINT_UNRENDERABLE)
    return command


_SETUP_RESOLVED_CLIENT: ContextVar[str | None] = ContextVar("setup_resolved_client", default=None)

# Whether the current setup command runs in ``--json`` mode. The
# ``_setup_json_result`` decorator pops ``as_json`` before calling the command
# body, so the body reads this instead of a parameter. JSON mode must never
# block on stdin: with stdout redirected into the capture buffer a prompt is
# invisible and hangs the caller (or dies as a bare "Aborted!" on EOF).
_SETUP_JSON_MODE: ContextVar[bool] = ContextVar("setup_json_mode", default=False)

# Plugin MCP servers ``init`` found bypassing STM (#1108), as the JSON keys
# ``_plugin_bypass_json`` builds. Under ``--json`` they travel in the result
# document instead of as text: the decorator captures stderr too and replays
# it only on success, so a report printed inside ``init`` would vanish on a
# prompt EOF or a failed write. ``None`` means init never asked (``--demo``,
# ``--resume``, or a failure before discovery) and renders both keys as
# ``null``: ``[]`` would claim none exist.
_SETUP_PLUGIN_BYPASS: ContextVar[dict[str, Any] | None] = ContextVar(
    "setup_plugin_bypass", default=None
)
_SETUP_CODEX_EXTRAS: ContextVar[list[str] | None] = ContextVar("setup_codex_extras", default=None)
# The summary of a config path the setup command could not examine (#1654), set by
# ``_examine_cli_config`` before it exits. The ``--json`` wrapper names the
# failure from this, not from a second look at the path, which may answer
# differently by then.
_SETUP_CONFIG_UNREADABLE: ContextVar[str | None] = ContextVar(
    "setup_config_unreadable", default=None
)
# What failed upstreams wrote to stderr while a ``--json`` setup command probed
# them. The decorator prints it itself, because its replay of the captured
# stderr is for successful runs only. ``None`` outside such a command.
_SETUP_PROBE_STDERR: ContextVar[list[str] | None] = ContextVar("setup_probe_stderr", default=None)


def _setup_json_result(action: str):  # noqa: ANN201
    """Capture a setup command and emit one secret-safe JSON result document."""

    def decorate(fn):  # noqa: ANN001, ANN202
        @wraps(fn)
        def wrapped(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            as_json = bool(kwargs.pop("as_json", False))
            _SETUP_JSON_MODE.set(as_json)
            _SETUP_PROBE_STDERR.set(None)
            if not as_json:
                return fn(*args, **kwargs)

            _SETUP_RESOLVED_CLIENT.set(None)
            _SETUP_PLUGIN_BYPASS.set(None)
            _SETUP_CODEX_EXTRAS.set(None)
            _SETUP_CONFIG_UNREADABLE.set(None)
            probe_stderr: list[str] = []
            _SETUP_PROBE_STDERR.set(probe_stderr)
            out = io.StringIO()
            err = io.StringIO()
            exit_code = 0
            # A failed config write keeps init's own result schema but names
            # its code and path like every other mutator's envelope (#1176);
            # this wrapper sits inside ``with_config_write_lock``, so it sees
            # the exception first.
            write_failure: ConfigWriteError | None = None
            # The redirect swaps the process-wide ``sys.stdout``/``sys.stderr``.
            # Two ``--json`` setup commands running at the same time in one
            # process can restore each other's sink, and even one capture takes
            # in what other threads write to the process streams meanwhile. The
            # CLI runs one setup command per process; overlapping in-process
            # calls are not supported (#1511).
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    fn(*args, **kwargs)
                except SystemExit as exc:
                    exit_code = int(exc.code) if isinstance(exc.code, int) else 1
                except click.exceptions.Abort:
                    # EOF at an interactive prompt. Without this the Abort
                    # escapes to Click's top level, which prints a bare
                    # "Aborted!" and exits 1 with NO JSON document — exactly
                    # the output mode automation parses.
                    exit_code = 1
                    click.echo(
                        "stdin ended before an interactive prompt was answered; "
                        "pipe answers or pre-answer with flags "
                        "(--demo/--client/--no-validate)",
                        err=True,
                    )
                except click.ClickException as exc:
                    exit_code = exc.exit_code
                    if isinstance(exc, ConfigWriteError):
                        write_failure = exc
                    click.echo(exc.format_message(), err=True)

            _SETUP_PROBE_STDERR.set(None)
            for line in probe_stderr:
                click.echo(line, err=True)

            # Post-failure inspection must not fail itself: ``resolve()`` reads
            # the cwd and ``exists()`` raises on a directory without traversal
            # permission, both plausible right after a write that failed for
            # the same reason (#1176); ``expanduser()`` raises for an unknown
            # ``~user`` (#1654). This reading fills in the document's path and
            # server names, and the config's secrets used to sanitize captured
            # output below; it never decides the error code.
            config_path, present, _ = _cli_config_reading(
                Path(resolve_cli_config_path(kwargs.get("config_path")).path)
            )
            config_unreadable = _SETUP_CONFIG_UNREADABLE.get()
            server_names: list[str] = []
            config_data: dict[str, Any] | None = None
            if present:
                try:
                    # Not a plain read: a FIFO put at the path after the
                    # command looked would block the document (#1733).
                    data = json.loads(read_regular_text(config_path))
                    if isinstance(data, dict):
                        config_data = data
                    servers = data.get("upstream_servers", {}) if isinstance(data, dict) else {}
                    if isinstance(servers, dict):
                        server_names = sorted(str(name) for name in servers)
                except (OSError, ValueError, RecursionError):
                    # Best-effort detail for the failure document; the
                    # command's own load already reported why (``_load``).
                    pass
            payload = {
                "action": action,
                "ok": exit_code == 0,
                "config_path": str(config_path),
                "servers": server_names,
                "client": _SETUP_RESOLVED_CLIENT.get()
                or kwargs.get("client_mode")
                or kwargs.get("mcp_mode"),
            }
            if action == "init":
                payload.update(
                    _SETUP_PLUGIN_BYPASS.get()
                    or {"plugin_bypass": None, "plugin_bypass_disables_unread": None}
                )
                payload["codex_extra_servers"] = _SETUP_CODEX_EXTRAS.get()
            if write_failure is not None:
                payload["error"] = write_failure.code
                payload["message"] = write_failure.raw_message
                payload["path"] = str(write_failure.path)
                # The capture above swallowed the terminal line; every other
                # mutator prints one, so init does too.
                click.echo(f"Error: {write_failure.message}", err=True)
            elif exit_code and config_unreadable is not None:
                payload["error"] = "config_unreadable"
                payload["message"] = config_unreadable
            elif exit_code:
                payload["error"] = "setup_failed"
                lines = [line.strip() for line in err.getvalue().splitlines() if line.strip()]
                message = lines[-1] if lines else "setup command failed"
                if config_data is not None:
                    message = sanitize_secrets(message, _all_config_secret_values(config_data))
                payload["message"] = message[:1000]
            elif captured_err := err.getvalue():
                # A *successful* run used to drop its diagnostics entirely —
                # only the failure branch read the capture, and then only its
                # last line. That is how discovery's "skipping <name>" advisory
                # went missing under ``--json`` (#758), on exactly the output
                # mode automation reads. Replay it on the real stderr,
                # sanitized like ``message`` since the capture holds whatever
                # the command wrote; stdout stays one pure JSON document.
                if config_data is not None:
                    captured_err = sanitize_secrets(
                        captured_err, _all_config_secret_values(config_data)
                    )
                # Sanitized first: replacing a command could cut into a value
                # that the sanitizer would have matched.
                click.echo(for_stderr(captured_err), err=True, nl=False)
            click.echo(_stdout_json(payload, indent=2))
            if exit_code:
                raise SystemExit(exit_code)

        return wrapped

    return decorate


def _new_config_cache_block() -> dict[str, Any]:
    """Cache block written into every NEW config file (init/add/import).

    New configs opt into the "strict" annotation policy — cache only tools
    that explicitly declare ``readOnlyHint=True`` — while the schema default
    stays "conservative" so existing key-less files keep their behavior
    (they get a migration advisory at load time instead). A fresh dict per
    call: ``add`` mutates ``_load``'s returned dict before saving, so a
    shared module-level constant could alias across loads.
    """
    return {"tool_annotation_policy": "strict"}


def _config_file_failure(
    resolved: Path, exc: Exception, *, json_action: str | None = None, unreadable: bool = False
) -> NoReturn:
    """Exit on a config file the CLI cannot read, decode or parse.

    The same rendering as every other config-load reader (#1095): an OS or
    decode error's text carries the path or the bytes, and a JSON error's
    ``msg`` can quote the offending character. ``mms config validate`` shows
    the full detail.

    With ``json_action`` (the caller runs in ``--json`` mode) the exit goes
    through ``_json_fail`` so stdout still carries the one failure document:
    ``config_unreadable`` when the file cannot be read, ``config_invalid``
    when it cannot be decoded or parsed (#1099).

    ``unreadable`` marks a path the OS could not examine (#1654): the error is
    then a read failure whatever its type, as the shared loader reports it.
    """
    from memtomem_stm.proxy.config import config_load_error_summary

    unreadable = unreadable or isinstance(exc, OSError)
    verb = "read" if unreadable else "parse"
    message = f"Failed to {verb} {resolved}: {config_load_error_summary(exc)}"
    click.echo(
        f"{_err('Error:')} Failed to {verb} {_disp(str(resolved))}: "
        f"{config_load_error_summary(exc)}",
        err=True,
    )
    validate = _shell_join(["mms", "config", "validate", "--config", str(resolved)])
    click.echo(for_stderr(f"  Run `{validate}` for details."), err=True)
    if json_action is not None:
        code = "config_unreadable" if unreadable else "config_invalid"
        _json_fail(json_action, code, message, path=str(resolved))
    raise SystemExit(1) from exc


def _config_shape_failure(resolved: Path, message: str, *, json_action: str | None) -> NoReturn:
    """Exit on a config file that parses but has the wrong top-level shape."""
    click.echo(f"{_err('Error:')} {message}", err=True)
    if json_action is not None:
        _json_fail(json_action, "config_invalid", message.rstrip("."), path=str(resolved))
    raise SystemExit(1)


def _read_config_text(resolved: Path, *, json_action: str | None = None) -> str:
    """The config file's text, or a clean exit when it cannot be read or decoded.

    A FIFO, device or directory is refused as unreadable rather than opened
    (#1753): a FIFO with no writer would block the command forever.
    """
    try:
        return read_regular_text(resolved)
    except (OSError, ValueError) as exc:
        _config_file_failure(resolved, exc, json_action=json_action)


def _cli_config_reading(path: Path) -> tuple[Path, bool, Exception | None]:
    """``(resolved, present, error)`` for a config *path* a command reads or writes.

    Never raises. The OS is asked about the spelling as written first, the
    reading the server and ``mms config validate`` share (#1638), so a path it
    cannot examine is an ``error`` here too, never "not found" or a traceback
    (#1654). So is a spelling the OS reads as absent because of a ``..`` it
    cannot step through (``nope/../proxy.json`` with ``nope`` missing, or a
    dangling symlink whose target has one): ``resolve()`` would drop that
    ``..`` and pick a file the server never reads through this spelling, and
    a command would write there (#1719). For any other path ``resolved`` and
    ``present`` are what the commands have always used
    (``expanduser().resolve()`` and ``exists()``). A failure of either is an
    ``error`` as well: the writer resolves the same spelling again, so a
    command cannot go on without it. On an ``error``, ``resolved`` is only a
    spelling to name in messages.
    """
    from memtomem_stm.proxy.config import _examine_config_spelling

    expanded, shown, present, error = _examine_config_spelling(path)
    if error is None and not present:
        error = unreachable_parent_step(expanded)
    if error is not None:
        return shown, False, error
    try:
        resolved = expanded.resolve()
        return resolved, resolved.exists(), None
    except (OSError, RuntimeError, ValueError) as exc:
        return shown, False, exc


def _examine_cli_config(path: Path, *, json_action: str | None = None) -> tuple[Path, bool]:
    """``(resolved, present)`` as :func:`_cli_config_reading` gives them, or a clean exit.

    A path the OS cannot examine, or the CLI cannot resolve, exits through
    ``_config_file_failure`` as a read failure: ``config_unreadable`` in
    ``--json`` mode (#1654).
    """
    resolved, present, error = _cli_config_reading(path)
    if error is not None:
        from memtomem_stm.proxy.config import config_load_error_summary

        _SETUP_CONFIG_UNREADABLE.set(
            f"Failed to read {resolved}: {config_load_error_summary(error)}"
        )
        _config_file_failure(resolved, error, json_action=json_action, unreadable=True)
    return resolved, present


def _load(config_path: Path, *, json_action: str | None = None) -> dict[str, Any]:
    """The config file as a dict, or a clean exit when it is unusable.

    ``json_action`` names the caller's ``--json`` action; pass it whenever the
    command runs in ``--json`` mode so a broken file still yields the failure
    document on stdout (#1099).
    """
    resolved, present = _examine_cli_config(config_path, json_action=json_action)
    if not present:
        return {"enabled": True, "cache": _new_config_cache_block(), "upstream_servers": {}}
    text = _read_config_text(resolved, json_action=json_action)
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        _config_file_failure(resolved, exc, json_action=json_action)
    # Structural guard: the rest of the CLI assumes top-level dict with a dict
    # `upstream_servers`. Without this, a valid-but-wrong-shape JSON (e.g. a
    # list or a string, or `upstream_servers: "oops"` / `null`) crashes
    # downstream with an AttributeError traceback instead of a clean
    # user-facing error.
    if not isinstance(data, dict):
        _config_shape_failure(
            resolved,
            f"{resolved} top-level must be a JSON object, got {type(data).__name__}.",
            json_action=json_action,
        )
    servers = data.get("upstream_servers")
    if "upstream_servers" in data and not isinstance(servers, dict):
        _config_shape_failure(
            resolved,
            f"{resolved} 'upstream_servers' must be an object, got {type(servers).__name__}.",
            json_action=json_action,
        )
    return data


def _schema_validation_error(data: dict[str, Any]) -> str | None:
    """First schema-validation error for a config file *as written*, or ``None``.

    ``_load`` only guards JSON syntax and coarse shape; valid-JSON-but-
    invalid-schema is exactly the case a running server silently degrades to
    env/defaults on (#611). Only callers that inspect or mutate the file
    itself use this; runtime diagnostics go through ``_runtime_proxy_read``,
    which matches startup and keeps input values out of its errors.
    """
    from pydantic import ValidationError

    from memtomem_stm.proxy.config import ProxyConfig

    try:
        ProxyConfig.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first["loc"])
        return f"{loc}: {first['msg']}" if loc else first["msg"]
    return None


def _schema_validation_summary(data: dict[str, Any]) -> str | None:
    """``_schema_validation_error``'s failure as a location-and-type summary.

    For a ``--json`` document: the ``msg`` the detailed form quotes can embed
    the rejected value (the duplicate-prefix check names the prefix), and
    stdout is what scripts and CI logs keep (#1051).
    """
    from pydantic import ValidationError

    from memtomem_stm.proxy.config import ProxyConfig, validation_error_summary

    try:
        ProxyConfig.model_validate(data)
    except ValidationError as exc:
        return validation_error_summary(exc)
    return None


@dataclass(frozen=True)
class _RuntimeProxyRead:
    config: ProxyConfig | None
    error: str | None
    env_server_names: frozenset[str]
    startup_error: bool = False
    file_fallback: bool = False
    completed_file_server_names: frozenset[str] = frozenset()
    error_kind: Literal["unreadable", "invalid"] | None = None
    # The overlay fragment this read loaded with, so a caller naming what the
    # environment set reads the same overlay the config came from. Kept out of
    # the repr: a fragment can carry a credential.
    env_fragment: dict[str, Any] = dataclass_field(default_factory=dict, repr=False)


def _runtime_proxy_read(
    path: Path, config_path: str, file_servers: dict[str, Any] | None = None
) -> _RuntimeProxyRead:
    """Read a proxy as startup does, without accepting a lossy env fragment."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    from memtomem_stm.config import stm_config_for_cli
    from memtomem_stm.proxy.config import (
        ProxyConfig,
        _completed_entry_validates,
        _rejected_env_error,
        collect_proxy_env_overrides,
        env_error_is_too_deep,
        env_var_hint_for_validation_error,
        validation_error_summary,
    )

    overlay = collect_proxy_env_overrides()
    env_servers = overlay.fragment.get("upstream_servers", {})
    env_names = frozenset(env_servers) if isinstance(env_servers, dict) else frozenset()
    try:
        settings = stm_config_for_cli(_explicit_config_path(config_path))
    except ValidationError as exc:
        return _RuntimeProxyRead(
            None,
            f"{exc.error_count()} validation error(s): "
            + validation_error_summary(exc)
            + env_var_hint_for_validation_error(exc),
            env_names,
            True,
        )
    except SettingsError as exc:
        # SettingsError can carry the raw value in its exception chain. Name
        # candidate variables from the whole STM environment, since the
        # failing field may be outside proxy. Never render the exception.
        names = {name for name in os.environ if name.lower().startswith("memtomem_stm_")}
        problem = "invalid MEMTOMEM_STM_* settings"
        if env_error_is_too_deep(exc):
            # The error's own cause decides the wording (#1590). The candidates
            # stay the whole list: the decoder's limit is stack depth, so a
            # variable probed alone can pass where the full build failed.
            problem = "a MEMTOMEM_STM_* value is nested too deeply to parse"
        suffix = " (check one of: " + ", ".join(sorted(names)) + ")" if names else ""
        return _RuntimeProxyRead(None, problem + suffix, env_names, True)

    rejected_env_error = _rejected_env_error(overlay)
    if rejected_env_error is not None:
        # An explicit --config init value can mask a rejected bare proxy env
        # block during settings construction, but bare server startup fails.
        return _RuntimeProxyRead(None, rejected_env_error, env_names, True)

    loaded = ProxyConfig.load_from_file_with_status(
        path, env_overrides=overlay, missing_ok=False, log_warnings=False, log_errors=False
    )
    if loaded.config is None:
        # Startup keeps the settings-built proxy after a file error or a
        # missing-file race. Only file entries emitted by the settings
        # completion source can contribute to this fallback view.
        completed: set[str] = set()
        if isinstance(env_servers, dict):
            for name, env_entry in env_servers.items():
                file_entry = (file_servers or {}).get(name)
                if (
                    isinstance(name, str)
                    and isinstance(file_entry, dict)
                    and isinstance(env_entry, dict)
                    and _completed_entry_validates(file_entry, env_entry)
                ):
                    completed.add(name)
        return _RuntimeProxyRead(
            settings.proxy,
            loaded.error,
            env_names,
            file_fallback=True,
            completed_file_server_names=frozenset(completed),
            error_kind=loaded.error_kind,
            env_fragment=overlay.fragment,
        )
    return _RuntimeProxyRead(loaded.config, None, env_names, env_fragment=overlay.fragment)


_CONFIG_INVALID_WARNING = (
    "config file present but fails validation — a running server falls back to env/defaults"
)
_STARTUP_INVALID_WARNING = "runtime configuration invalid — the server cannot start"


def _runtime_config_warning(runtime: _RuntimeProxyRead) -> str:
    """Human guidance for a runtime diagnostic that omits configured values."""
    if runtime.startup_error:
        return _STARTUP_INVALID_WARNING
    return _CONFIG_INVALID_WARNING + "; run `mms config validate` for details"


def _list_display_url(value: Any) -> str:
    """Show an upstream URL without credentials or query/fragment values."""
    if not isinstance(value, str):
        return "(invalid URL)"
    try:
        parts = urlsplit(value)
    except ValueError:
        return "(invalid URL)"
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment=""))


def _transport_field_error(transport: str, command: str, url: str) -> str | None:
    """Missing required connection field for *transport*, or ``None``.

    Single source of truth for which field each transport needs — shared by
    ``add`` (VAL-3/VAL-4, rendered with a ``--`` option flavor) and ``mms
    doctor`` (raw config dicts), so the two can't drift.
    """
    if transport == "stdio" and not command:
        return "command is required for stdio transport"
    if transport != "stdio" and not url:
        return f"url is required for {transport} transport"
    return None


def _explicit_config_path(config_path: str) -> str | None:
    """The command's ``--config`` value, or ``None`` when it is Click's default.

    STMConfig-backed checks honor the flag only when Click reports a
    non-default source for it — typed on the command line, or mapped via
    ``default_map`` (#839); otherwise ``MEMTOMEM_STM_PROXY__CONFIG_PATH``
    keeps governing the bare construction. Since #848 callers pass the
    ``resolve_cli_config_path``-resolved value (an untyped flag resolves to
    the env path before this gate), so returning ``None`` here hands the SAME
    file to the bare construction — the gate now only preserves
    ``stm_config_for_cli(None)``'s env-parse semantics, not which file wins.
    Outside a Click context (a helper called directly in tests), the caller's
    value is trusted as explicit.
    """
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return config_path
    src = ctx.get_parameter_source("config_path")
    return None if src is ParameterSource.DEFAULT else config_path


def _logging_destination_status(config_path: str | None = None) -> dict[str, Any]:
    """Active log destination for ``mms health`` (#612) — the point of the
    opt-in file log is diagnosability, so health says where to look.
    ValidationError- and SettingsError-guarded: a bad ``MEMTOMEM_STM_*`` env
    value must not break a diagnostics command."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    from memtomem_stm.config import stm_config_for_cli
    from memtomem_stm.logging_setup import describe_log_destination

    try:
        return describe_log_destination(stm_config_for_cli(config_path))
    except ValidationError as exc:
        return {"error": f"invalid MEMTOMEM_STM_* environment ({exc.error_count()} error(s))"}
    except SettingsError:
        # The exception chain can carry the raw env value; never render it.
        return {"error": "invalid MEMTOMEM_STM_* environment"}


def _format_logging_destination(status: dict[str, Any]) -> str:
    """One ``Logging:`` line — always printed, so users learn the file-log
    option exists even while running stderr-only. When a configured log file
    isn't writable, name stderr as the real destination (the server degrades
    to it) instead of pointing at a file that receives nothing."""
    if "error" in status:
        return f"{_warn('Logging:')} {status['error']}"
    if status["log_file"]:
        if status.get("writable"):
            return (
                f"Logging: stderr + file {status['log_file']} "
                f"(level {status['log_level']}, rotating)"
            )
        return (
            f"{_warn('Logging:')} stderr only — configured log file {status['log_file']} "
            "is not writable; the server falls back to stderr"
        )
    return "Logging: stderr only (set MEMTOMEM_STM_LOG_FILE for a persistent log)"


def _shown_config_path(config_path: Path) -> Path:
    """The path a config write error names: resolved, or as given when it cannot be."""
    try:
        return config_path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return config_path


def _config_text(config_path: Path, data: dict[str, Any], *, shown: Path | None = None) -> str:
    """The text :func:`_save` writes for ``data``, or the error it would refuse with.

    A command with an effect before its save (a probe, a host write, a backup
    file) asks this first, so that a config STM cannot write back stops it
    before that effect (#1887).
    """
    shown = _shown_config_path(config_path) if shown is None else shown
    try:
        return _json_dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except RecursionError as exc:
        # A hand-edited config can hold a value the decoder parsed but the
        # encoder cannot re-emit at this stack depth; nothing was written yet
        # (#1280).
        raise ConfigWriteError("serialize", shown, exc) from exc
    except ValueError as exc:
        reason = _unwritable_number(data) or _UNWRITABLE_NUMBER
        raise ConfigNumberUnwritable(shown, reason) from exc


def _save(config_path: Path, data: dict[str, Any]) -> None:
    """Write the proxy config atomically.

    Delegates to :func:`atomic_write_text` so the temp + ``os.replace``
    pattern stays in one place (see PR #115 for the original failure
    mode: a running proxy's mtime-based hot-reload would otherwise read
    a half-written JSON file in the gap between truncate and write).
    ``mode=0o600`` keeps the rendered file out of a permissive listing
    even if the parent directory is shared.
    """
    # The path the error names is fixed BEFORE the write: ``resolve()`` of a
    # relative path reads the cwd, and an error handler must not repeat a
    # filesystem call that can fail the same way (a cwd deleted mid-command
    # would turn the clean error back into a traceback).
    shown = _shown_config_path(config_path)
    _refuse_claude_config_path(config_path, shown=shown)
    payload = _config_text(config_path, data, shown=shown)
    try:
        atomic_write_text(config_path, payload, mode=0o600, durable=True)
    except OSError as exc:
        # A read-only directory, a full disk, a vanished parent: the helper
        # leaves the target untouched, and ``with_config_write_lock`` on every
        # mutator renders this instead of a traceback (#1176).
        raise ConfigWriteError("write", shown, exc) from exc


# ── MCP client registration helpers ─────────────────────────────────────
#
# Mirror of the parent ``mm init`` pattern (see
# ``memtomem/packages/memtomem/src/memtomem/cli/init_cmd.py``
# lines 55–90, 526–534, 964–1001, 1051–1066). Kept at module top level so
# tests can ``monkeypatch.setattr`` individual helpers — particularly
# ``_run_claude_mcp``, which is the sole shell-out seam.
#
# Cross-repo note: the parent is the LTM server, STM is the proxy that
# chains upstream servers. Both register *themselves* (a single MCP
# server entry) with the downstream client — STM does **not** re-expose
# its configured upstreams to Claude Code; only the STM proxy itself is
# visible.


def _run_claude_mcp(
    cmd: list[str], timeout: int = 5, cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Invoke the ``claude`` CLI — isolated so tests replace a single seam.

    ``cwd`` exists for ``claude mcp add-json -s local`` (eject, #475 PR3):
    the local scope resolves its ``~/.claude.json`` ``projects.<path>`` slot
    from the process cwd, so the restore must run from the recorded origin
    path or it lands in the wrong project.
    """
    return _run_cli_tree(cmd, timeout=timeout, cwd=cwd, stdin=None)


def _run_codex_mcp(
    cmd: list[str], timeout: int = 5, *, cwd: str | None = None, stdin: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Invoke the official ``codex mcp`` CLI with Windows-safe decoding."""
    return _run_cli_tree(cmd, timeout=timeout, cwd=cwd, stdin=stdin)


def _run_cli_tree(
    cmd: list[str], *, timeout: float, cwd: str | None, stdin: int | None
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for a host CLI, except that a timeout kills its process group.

    The ``claude`` launcher Volta installs is not the process doing the work, so
    ``subprocess.run`` killing only its direct child on timeout left the worker
    running with PPID 1, still blocked on whatever stopped it (#1704). On POSIX,
    with ``SIGCHLD`` at its default disposition, the child here leads its own
    session and a timeout kills that whole group. Being out of the terminal's
    foreground group also means Ctrl-C reaches only us; the ``KeyboardInterrupt``
    takes the same path, and kills the group unless ``communicate()`` already
    reaped the leader during its grace wait. Everywhere else this is plain
    ``subprocess.run``, which kills the direct child only.
    """
    # ``encoding="utf-8"`` is explicit so non-ASCII bytes from the child don't
    # hit the platform default codec (cp1252/cp949 on Windows). See #302 P0.
    if sys.platform == "win32" or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        # Windows has no ``killpg``; descendant cleanup there is not done. The
        # group kill trusts an unset ``returncode`` to mean the leader is unreaped,
        # so its pid — the group id — cannot have been recycled. That holds only if
        # nobody but this ``Popen`` reaps children: an ignored ``SIGCHLD`` makes the
        # kernel reap, and a handler (Python's or one installed from C, which reads
        # as ``None``) may ``waitpid`` behind our back. Keep the plain call then.
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=cwd,
            stdin=stdin,
        )
    proc = subprocess.Popen(
        cmd,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        # Only while the leader is unreaped: its pid, which ``start_new_session``
        # made the group id, cannot have been recycled yet. ``communicate()`` may
        # already have reaped it during its KeyboardInterrupt grace wait, and then
        # the number may name someone else's group, so nothing is signalled.
        try:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    proc.kill()
            # ``wait``, not ``communicate``: a descendant that left the group could
            # still hold a pipe open. This is what ``subprocess.run`` does on POSIX.
            proc.wait()
        finally:
            # Also when the cleanup itself is interrupted (a second Ctrl-C during
            # ``wait``): a traceback kept alive must not keep the pipes open.
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


# PEP 508 dependency specifier: the distribution name is the leading identifier
# before any extras (`[...]`), version spec (`==`, `>=`, ...), marker (`;`), or
# whitespace. Pinning the match to the start anchors the regex so `my-memtomem-stm`
# or `memtomem-stm-extension` can't hide a match inside the name.
_PEP508_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _dep_name(spec: str) -> str | None:
    """Extract the package name from a PEP 508 dependency spec, or None.

    ``"memtomem-stm>=0.1"`` → ``"memtomem-stm"``
    ``"memtomem-stm[extra]==1.0"`` → ``"memtomem-stm"``
    ``"memtomem-stm-extension"`` → ``"memtomem-stm-extension"`` (different pkg)
    """
    if not isinstance(spec, str):
        return None
    match = _PEP508_NAME_RE.match(spec.strip())
    return match.group(1) if match else None


def _load_pyproject(pyp: Path) -> dict[str, Any] | None:
    """``pyp`` parsed, or ``None`` when it cannot be read or parsed."""
    try:
        return tomllib.loads(pyp.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _project_table_references_stm(data: dict[str, Any]) -> bool:
    """True if parsed pyproject ``data`` is STM's own (``[project].name``), or
    lists memtomem-stm as a dependency or optional dependency. ``tomllib``
    parsing means comments, descriptions and adjacent-name packages
    (``memtomem-stm-extension``) can't false-positive."""
    project = data.get("project")
    if not isinstance(project, dict):
        return False
    if project.get("name") == "memtomem-stm":
        return True
    dep_lists: list[list[Any]] = []
    deps = project.get("dependencies")
    if isinstance(deps, list):
        dep_lists.append(deps)
    optional = project.get("optional-dependencies")
    if isinstance(optional, dict):
        dep_lists.extend(v for v in optional.values() if isinstance(v, list))
    for dep_list in dep_lists:
        for spec in dep_list:
            if _dep_name(spec) == "memtomem-stm":
                return True
    return False


class _StmProject(NamedTuple):
    """The project a user-scope hook launcher binds to.

    ``source_checkout`` is True when the directory is shaped like STM's own
    source checkout: ``[project].name = "memtomem-stm"`` and the package at
    ``src/memtomem_stm/__init__.py`` (the name alone could be any project's).
    Both fields come from one read of the same ``pyproject.toml``, so the
    written command and the binding notice cannot describe different
    versions of the file (#1379)."""

    root: Path
    source_checkout: bool


def _stm_project() -> _StmProject | None:
    """The nearest ``pyproject.toml`` (cwd and up to four parents) that
    references STM, read once; ``None`` when the nearest one does not (the
    walk stops at the first ``pyproject.toml``, so an unrelated project
    nested inside an STM checkout yields ``None``) or there is none."""
    check = Path.cwd()
    for _ in range(5):
        pyp = check / "pyproject.toml"
        if pyp.exists():
            data = _load_pyproject(pyp)
            if data is None or not _project_table_references_stm(data):
                return None
            return _StmProject(check, _is_stm_source_checkout(check, data))
        check = check.parent
    return None


def _is_stm_source_checkout(root: Path, data: dict[str, Any]) -> bool:
    """Whether ``root`` (whose parsed pyproject is ``data``) is shaped like
    STM's own source checkout. An unreadable package marker counts as not
    confirmed, so install goes on and reports the binding: ``Path.is_file``
    raises ``PermissionError`` before Python 3.14 for an unreadable ``src/``."""
    project = data.get("project")
    if not isinstance(project, dict) or project.get("name") != "memtomem-stm":
        return False
    try:
        return (root / "src" / "memtomem_stm" / "__init__.py").is_file()
    except OSError:
        return False


def _detect_install_type() -> tuple[str, list[str]]:
    """Return ``(cmd, args)``, the launcher ``mms hook install`` writes into a
    host's **user-scope** hook (its only caller: MCP registration uses
    ``sys.executable -P -m memtomem_stm``, :func:`_registration_command`).

    Branches, decided by the nearest ``pyproject.toml`` in the cwd or one of
    its four parents (:func:`_stm_project`):

    * It declares ``[project].name = "memtomem-stm"`` (STM's own checkout, or
      any project with that name) or lists ``memtomem-stm`` in
      ``[project].dependencies`` / ``[project].optional-dependencies`` →
      ``uv run --directory <its directory> memtomem-stm``. Unless the
      directory is shaped like STM's source checkout, the hook is then bound
      to that project's environment for every project, which
      :func:`_hook_project_binding` names so install can say so (#1379).
    * Otherwise (global install via ``uv tool install`` / ``pipx``, or no
      such pyproject) → bare ``memtomem-stm`` console script.

    Both branches name the ``memtomem-stm`` entry point, the spelling the
    hook-registration readers recognize after ``uv run --directory``.

    PEP 735 ``dependency-groups`` and tool-specific dev-dep tables (``[tool.uv
    .dev-dependencies]``, ``[tool.poetry.group.*.dependencies]``) are
    intentionally **not** matched — a dev-only dep usually means the user
    wants `uv run --group <name>` which the written command can't pick.
    Bare ``memtomem-stm`` is the safer default; users can override manually.
    """
    return _launcher_for(_stm_project())


def _launcher_for(project: _StmProject | None) -> tuple[str, list[str]]:
    """The launcher for a :func:`_stm_project` result. Split out so ``mms hook
    install`` derives the written command and its binding notice from one
    lookup."""
    # The words come from ``host_runtime.hook_launcher``, which the reader
    # of installed hook commands (``owned_hook_command``) shares.
    words = hook_launcher(str(project.root) if project is not None else None)
    return (words[0], words[1:])


def _hook_project_binding() -> Path | None:
    """The project a user-scope hook launcher from :func:`_detect_install_type`
    is tied to, or ``None`` when it is not tied to one.

    ``None`` for the bare console script and for STM's own source checkout
    (the developer binding, intended). A dependent project's directory
    otherwise: every hook call, in every project, would run from that
    project's environment, which install reports instead of changing (#1379).
    The written command is left alone because the install shell's PATH is not
    the host app's, so switching to a bare command could break a working hook.
    """
    return _binding_for(_stm_project())


def _binding_for(project: _StmProject | None) -> Path | None:
    """:func:`_hook_project_binding` for an already looked-up project."""
    if project is None or project.source_checkout:
        return None
    return project.root


def _registration_command(config_path: Path) -> tuple[str, list[str], dict[str, str]]:
    """Stable cross-platform command and environment for new registrations."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    # Keep a virtualenv's python symlink intact. ``Path.resolve()`` follows it
    # to the base interpreter, which can no longer import the installed STM.
    command = os.path.abspath(sys.executable)
    env = {"MEMTOMEM_STM_PROXY__CONFIG_PATH": str(config_path.expanduser().resolve())}
    # A newly managed MCP host uses the shared warm daemon.  Serialize the
    # deadline and privacy policy as well: GUI-launched clients often do not
    # inherit the shell environment in which `mms register` ran.  The policy
    # resolves against the same file the env line above names (#839) —
    # unconditionally, default path included, because that path is what the
    # registration being written will read.
    try:
        policy = resolve_host_runtime_policy(use_daemon=True, config_path=config_path)
    except (ValidationError, SettingsError) as exc:
        # A broken MEMTOMEM_STM_* env fails the policy's STMConfig
        # construction (#847 review round 2). ClickException keeps both
        # contracts: text mode prints one clean line, and the ``--json``
        # wrapper renders its error document instead of losing the run to a
        # raw traceback.
        from memtomem_stm.proxy.config import env_var_hint_for_validation_error

        detail = _disp(env_var_hint_for_validation_error(exc)) or f": {_disp(str(exc))}"
        raise click.ClickException(
            "invalid MEMTOMEM_STM_* configuration prevented resolving the "
            "registration's runtime policy" + detail
        ) from exc
    env.update(policy.mcp_env())
    from memtomem_stm.utils.exec_env import safe_module_argv

    # Hosts start the server in the user's project; ``-P`` keeps that directory
    # off its import path.
    return command, safe_module_argv("memtomem_stm", python=command)[1:], env


def _check_registration_policy_before_write(
    config_path: Path, upstream_servers: dict[str, Any]
) -> None:
    """Fail before ``init`` writes *config_path* if the registration's runtime
    policy cannot be resolved.

    Every registration branch resolves that policy first
    (:func:`_registration_command`), and a broken ``MEMTOMEM_STM_*`` value
    failed it after the config was saved, leaving setup half done (#1604).
    Failures later in registration (a client write, a shell-out) are not
    checked here.

    The resolution reads the config file for an env-overridden server, and
    the file does not exist yet, so the check resolves against the draft
    *upstream_servers* instead (``draft_upstream_servers``). The state comes
    first in the message because ``--json`` keeps only its first 1000
    characters.
    """
    from memtomem_stm.proxy.config import draft_upstream_servers

    try:
        with draft_upstream_servers(config_path, upstream_servers):
            _registration_command(config_path)
    except click.ClickException as exc:
        raise click.ClickException(
            "the proxy config was not saved; correct the variable and rerun the same "
            f"command — {exc.message}"
        ) from exc


# The shorter name `mms add` and docs/cli.md suggest registering STM under.
# Registration commands still write "memtomem-stm"; they and doctor look for both.
_REGISTRATION_ALIAS = "mms"

# What the registration step returns, in place of a kept entry's name, when the
# user chose to register nothing (#1885).
_REGISTRATION_SKIPPED = "skip"

# How long a registration command waits for one ``mcp get``. ``claude mcp get``
# starts a registered server before it answers, and that server is this gateway
# connecting to its upstreams: 5.15 s was measured with five of them.
_REGISTRATION_LOOKUP_TIMEOUT = 15


def _host_knows_server(
    run: Callable[..., subprocess.CompletedProcess[str]], argv: list[str], timeout: int
) -> bool | None:
    """Whether a host CLI's ``mcp get`` knows a server name; ``None`` if it gave no answer.

    Doctor's lookup; :func:`_registered_name` is the one registration commands
    use. It keeps "no answer" apart from "not
    registered": a lookup that timed out or could not be run says nothing
    about the registration, and ``claude mcp get`` starts a registered server
    before it answers, so a slow start is one way to time out.
    """
    try:
        return run(argv, timeout=timeout).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return None


def _register_command_hint(
    client: str | None, config_path: Path, *, replacing: bool = False
) -> str:
    """``mms register`` for this config, quoted for a sentence.

    Without a *client* it is the command that asks for one.
    """
    argv = ["mms", "register", *(["--client", client] if client is not None else [])]
    if replacing:
        argv.append("--replace-registration")
    command = _shell_join([*argv, "--config", str(config_path)])
    if command == _HINT_UNRENDERABLE:
        return f"`{_shell_join(argv)}` with the same --config"
    return f"`{command}`"


def _registered_name(
    host: Literal["claude", "codex"],
    *,
    config_path: Path,
    replacing: bool,
    before_lookup: Callable[[], None] | None = None,
) -> str | None:
    """The name STM is registered under with *host*, or ``None`` if under neither.

    Asks for ``memtomem-stm``, then for the alias. An alias hit is a name
    match, not proof of what the entry launches. A missing host CLI is
    ``None``: the ``mcp add`` that follows reports it. Any other lookup without
    an answer raises, because adding on no answer is how a registered but slow
    gateway got a second entry (#1861). Both CLIs exit 0 for a name they know
    and 1 for one they do not; another status, a signal included, is no answer.

    ``before_lookup`` runs ahead of each lookup and may refuse by raising.
    """
    run = _run_claude_mcp if host == "claude" else _run_codex_mcp
    for name in ("memtomem-stm", _REGISTRATION_ALIAS):
        argv = [host, "mcp", "get", name]
        if before_lookup is not None:
            before_lookup()
        try:
            status = run(argv, timeout=_REGISTRATION_LOOKUP_TIMEOUT).returncode
        except FileNotFoundError:
            return None
        except subprocess.TimeoutExpired:
            what = f"gave no answer within {_REGISTRATION_LOOKUP_TIMEOUT}s"
        except OSError as exc:
            what = f"could not be run ({type(exc).__name__})"
        else:
            if status == 0:
                return name
            if status == 1:
                continue
            what = f"ended with status {status}"
        again = _register_command_hint(host, config_path)
        remedy = f"if it finds no server, run {again}"
        if replacing:
            # No removal by hand: beside another server's alias entry, the
            # run after it would keep that one and register nothing.
            remedy += "; if it finds one, run the replacement again"
        raise click.ClickException(
            for_stderr(
                f"could not tell whether STM is already registered: `{' '.join(argv)}` {what}, "
                f"so no registration was added. Run it by hand; {remedy}"
            )
        )
    return None


def _keep_alias_registration(
    where: str, *, client: str, remove: str, config_path: Path, replacing: bool
) -> None:
    """Report an entry named after the alias, which stands in for a registration.

    Never replaced: the name does not show that the entry is STM's, and adding
    ``memtomem-stm`` beside it would start a second gateway.
    """
    if replacing:
        again = _register_command_hint(client, config_path)
        raise click.ClickException(
            for_stderr(
                f"{where} has a server named '{_REGISTRATION_ALIAS}', which "
                "a replacement does not touch, so it was left as it is and 'memtomem-stm' was "
                f"not added there. If it is STM, {remove} and run {again}"
            )
        )
    # ``--json`` drops stdout and replays stderr; without the notice its
    # ``ok`` would hide that a server of that name stood in the way.
    err = _SETUP_JSON_MODE.get()
    again = _register_command_hint("skip", config_path)
    click.echo(
        f"  {_ok('Kept existing registration')}: {where} already has a server named "
        f"'{_REGISTRATION_ALIAS}', so 'memtomem-stm' was not added there.",
        err=err,
    )
    click.echo(
        f"    If that server is not STM, {for_stderr(again) if err else for_stdout(again)} prints "
        "the manual steps.",
        err=err,
    )


def _register_with_claude_code(
    server_cmd: str,
    server_args: list[str],
    *,
    env: dict[str, str] | None = None,
    name: str = "memtomem-stm",
) -> tuple[bool, str]:
    """Run ``claude mcp add``; return ``(success, failure_reason)``.

    ``failure_reason`` is ``"not_installed"``, ``"failed"`` when the CLI ended
    with an error status, or else what cut it short, worded to follow
    "`claude mcp add`". The entry may exist then, because the CLI writes it
    well before it exits, so the caller must not add a second one (#1864).
    """
    cmd = ["claude", "mcp", "add", name, "-s", "user"]
    for key, value in (env or {}).items():
        cmd.extend(["-e", f"{key}={value}"])
    cmd.extend(["--", server_cmd, *server_args])
    try:
        result = _run_claude_mcp(cmd)
    except FileNotFoundError:
        return (False, "not_installed")
    except subprocess.TimeoutExpired:
        return (False, "timed out")
    except OSError as exc:
        return (False, f"gave no result ({type(exc).__name__})")
    if result.returncode == 0:
        return (True, "")
    if result.returncode < 0:
        return (False, f"was killed (status {result.returncode})")
    return (False, "failed")


def _remove_from_claude_code(name: str = "memtomem-stm") -> bool:
    """Run ``claude mcp remove`` for user scope; whether the CLI reported success.

    ``False`` is not proof that the entry is still there: a killed process may
    have deleted it. Nor is it rare: ``claude mcp get`` finds a name in any
    scope, and this fails for one registered in another (#1864).
    """
    try:
        return _run_claude_mcp(["claude", "mcp", "remove", name, "-s", "user"]).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _register_with_codex(
    server_cmd: str,
    server_args: list[str],
    *,
    env: dict[str, str] | None = None,
    name: str = "memtomem-stm",
) -> tuple[bool, str]:
    cmd = ["codex", "mcp", "add", name]
    for key, value in (env or {}).items():
        cmd.extend(["--env", f"{key}={value}"])
    cmd.extend(["--", server_cmd, *server_args])
    try:
        result = _run_codex_mcp(cmd)
    except FileNotFoundError:
        return False, "codex CLI not found"
    except subprocess.TimeoutExpired:
        return False, "codex mcp add timed out"
    except OSError as exc:
        return False, f"could not run codex: {exc}"
    if result.returncode == 0:
        return True, ""
    return False, (result.stderr or result.stdout or "codex mcp add failed").strip()


def _remove_from_codex(name: str = "memtomem-stm") -> bool:
    try:
        return _run_codex_mcp(["codex", "mcp", "remove", name]).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


# Fields ``codex mcp get --json`` reports that ``codex mcp add`` has no flag
# for, mapped to the user-facing name we print when refusing to replace. A
# registration carrying any of these cannot be rebuilt from the captured
# snapshot, so replacing it is a one-way destruction (verified against
# ``codex mcp add --help`` / ``codex mcp get --json``, codex-cli 0.144.3).
# ``add`` covers only: stdio ``-- command args`` + ``--env KEY=VALUE``, or
# ``--url`` + ``--bearer-token-env-var``.
_CODEX_UNREPRODUCIBLE_TOP: dict[str, str] = {
    "enabled_tools": "enabled_tools",
    "disabled_tools": "disabled_tools",
    "startup_timeout_sec": "startup_timeout_sec",
    "tool_timeout_sec": "tool_timeout_sec",
}
_CODEX_UNREPRODUCIBLE_TRANSPORT: dict[str, str] = {
    "cwd": "transport.cwd",
    "env_vars": "transport.env_vars",
}
# Every key of the 0.144.3 schema we have actually reasoned about. A field
# outside these sets is one a NEWER codex added: we cannot know whether it
# carries restorable state, and ignoring it is exactly the lossy-restore
# failure this preflight exists to prevent. So an unrecognised field blocks the
# replacement REGARDLESS of its value — an explicitly empty value need not mean
# the same thing as an omitted one (``[]`` = "deny everything" vs. absent =
# "inherit the default" is an ordinary way for a config schema to grow), and the
# rebuilt command omits the key either way. The cost is that a codex release
# adding any field aborts ``--replace-registration`` until this allowlist is
# updated; that abort is loud, leaves the registration untouched, and tells the
# user how to proceed — which is the trade this whole preflight exists to make.
# ``auth_status`` is reported by ``codex mcp list --json`` but not ``get``; it is
# derived state, not configuration.
_CODEX_KNOWN_TOP = frozenset(
    {
        "name",
        "enabled",
        "disabled_reason",
        "transport",
        "auth_status",
        *_CODEX_UNREPRODUCIBLE_TOP,
    }
)
_CODEX_KNOWN_STDIO_TRANSPORT = frozenset({"type", "command", "args", "env", "env_vars", "cwd"})


@dataclass(frozen=True)
class _CodexRestorePlan:
    """How (or whether) a captured Codex registration can be rebuilt.

    ``command`` is ``None`` when the snapshot carries settings ``codex mcp
    add`` cannot express — ``blockers`` then names those fields. The command
    embeds ``--env KEY=VALUE`` pairs, so it is **never** echoed or logged:
    only :attr:`blockers` (field names, no values) is user-facing.
    """

    command: list[str] | None
    blockers: tuple[str, ...]


def _capture_codex_registration(name: str = "memtomem-stm") -> dict[str, Any] | None:
    """Return the parsed ``codex mcp get --json`` snapshot, or None.

    None means the snapshot is unusable for rollback — the CLI is missing,
    errored, timed out, or emitted something other than a JSON object. It
    deliberately does **not** distinguish "not registered", because every
    such case has the same consequence for the caller: there is nothing it
    can promise to restore.
    """
    try:
        result = _run_codex_mcp(["codex", "mcp", "get", name, "--json"])
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _unknown_fields(obj: dict[str, Any], known: frozenset[str], prefix: str) -> list[str]:
    """Name every key of *obj* we have not reasoned about.

    A key outside the allowlist may be configuration a newer codex persists, and
    the rebuilt ``codex mcp add`` would drop it. The value cannot settle that —
    an explicitly empty one may still differ from an omitted one — so every
    unknown key blocks, whatever it holds.
    """
    return [f"{prefix}{key} (unrecognised)" for key in obj if key not in known]


def _codex_restore_plan(payload: dict[str, Any], name: str = "memtomem-stm") -> _CodexRestorePlan:
    """Plan an exact ``codex mcp add`` rebuild of a captured registration.

    Conservative by construction: anything not positively recognised as
    reproducible becomes a blocker. A lossy "restore" would silently hand the
    user back a *different* registration than the one we removed, which is
    worse than refusing to touch it.
    """
    blockers: list[str] = []
    for key, label in _CODEX_UNREPRODUCIBLE_TOP.items():
        if payload.get(key) not in (None, [], {}):
            blockers.append(label)
    blockers.extend(_unknown_fields(payload, _CODEX_KNOWN_TOP, ""))
    # ``add`` always writes an enabled entry; a disabled one cannot come back.
    if payload.get("enabled") is not True:
        blockers.append("enabled=false")

    transport = payload.get("transport")
    if not isinstance(transport, dict):
        blockers.append("transport")
        return _CodexRestorePlan(None, tuple(sorted(set(blockers))))
    for key, label in _CODEX_UNREPRODUCIBLE_TRANSPORT.items():
        if transport.get(key) not in (None, [], {}):
            blockers.append(label)

    command: list[str] | None = None
    kind = transport.get("type")
    if kind == "stdio":
        blockers.extend(_unknown_fields(transport, _CODEX_KNOWN_STDIO_TRANSPORT, "transport."))
        cmd = transport.get("command")
        # Default ONLY a literal null. `or []` would swallow a wrong-typed
        # falsey value (``"args": 0``) into a valid-looking empty list and
        # restore a registration that never existed.
        args = [] if transport.get("args") is None else transport.get("args")
        env = {} if transport.get("env") is None else transport.get("env")
        if not isinstance(cmd, str) or not cmd:
            blockers.append("transport.command")
        elif not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            blockers.append("transport.args")
        elif not isinstance(env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in env.items()
        ):
            blockers.append("transport.env")
        else:
            command = ["codex", "mcp", "add", name]
            for key, value in env.items():
                command.extend(["--env", f"{key}={value}"])
            command.extend(["--", cmd, *args])
    elif kind == "streamable_http":
        # `codex mcp add` accepts --oauth-client-id / --oauth-resource and
        # persists them to config.toml, but `codex mcp get --json` reports
        # NEITHER (verified on codex-cli 0.144.3: the fields land under
        # `[mcp_servers.<n>.oauth]` yet the JSON transport carries only url /
        # bearer_token_env_var / http_headers / env_http_headers). So the
        # snapshot cannot tell an OAuth registration from a plain one, and a
        # "successful" restore would silently drop the OAuth config. Absence
        # of evidence is not evidence of absence — refuse the whole transport
        # rather than replace what we cannot prove we can rebuild.
        blockers.append("transport.type='streamable_http' (OAuth state is not readable)")
    else:
        blockers.append(f"transport.type={kind!r}")

    if blockers:
        return _CodexRestorePlan(None, tuple(sorted(set(blockers))))
    return _CodexRestorePlan(command, ())


def _restore_codex_registration(plan: _CodexRestorePlan) -> bool:
    """Best-effort rollback of a removed registration; True when restored."""
    if plan.command is None:
        return False
    try:
        return _run_codex_mcp(plan.command).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


_PRE_SAFE_PATH_REGISTRATION_ARGS = ["-m", "memtomem_stm"]


def _pre_safe_path_registration_refresh(mcp_path: Path) -> str | None:
    """The refresh command for a kept ``.mcp.json`` entry that predates ``-P``.

    Registrations are kept unless ``--replace-registration`` is passed, so one
    written before STM launched itself with ``-P`` still starts the server with
    the project directory first on its import path, and nothing the server does
    after starting can undo that. Returns ``None`` for the current
    shape, for an entry someone edited into another shape, and for a file that
    cannot be read or is not a regular file: this is a hint, and the caller
    already reported the keep.

    The refresh writes the config path resolved where it runs, so the entry's
    own ``MEMTOMEM_STM_PROXY__CONFIG_PATH`` is carried into the command.
    """
    try:
        data = json.loads(read_regular_text(mcp_path))
    except (OSError, ValueError, RecursionError):
        return None
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get("memtomem-stm") if isinstance(servers, dict) else None
    if not isinstance(entry, dict) or entry.get("args") != _PRE_SAFE_PATH_REGISTRATION_ARGS:
        return None
    refresh = ["mms", "register", "--client", "json", "--replace-registration"]
    env = entry.get("env")
    config = env.get("MEMTOMEM_STM_PROXY__CONFIG_PATH") if isinstance(env, dict) else None
    if isinstance(config, str) and config:
        refresh += ["--config", config]
    return _shell_join(refresh)


def _echo_kept_registration(mcp_path: Path) -> None:
    click.echo(f"  {_ok('Kept existing registration')} (use --replace-registration to refresh)")
    refresh = _pre_safe_path_registration_refresh(mcp_path)
    if refresh is not None:
        click.echo(
            f"  {_warn('Security:')} this entry starts memtomem-stm with the project "
            "directory on Python's import path. Refresh it:"
        )
        click.echo(f"    {for_stdout(_disp(refresh))}")


def _stat_unless_absent(path: Path) -> os.stat_result | None:
    """``os.stat`` of ``path``; ``None`` only when the path does not exist.

    Unlike ``Path.exists`` (which answers ``False`` for every ``OSError``),
    a permission error or a symlink loop propagates, so the caller can tell
    "absent" from "could not look".
    """
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _proxy_config_alias(dest: Path, proxy_config: Path) -> tuple[str, str | None]:
    """Whether a host-config destination is the proxy config (#1636).

    Returns ``("yes", None)``, ``("no", None)`` or ``("unknown", <exception
    type name>)``. Both paths are resolved as :func:`atomic_write_text`
    resolves its target (``expanduser().resolve()``), so a symlink, a
    symlinked parent, a dangling symlink or a ``~`` reaches the same file
    here as in the writer. Then, with every probe classified as present,
    absent or failed:

    * resolved paths equal as strings → yes (``Path`` equality is
      case-insensitive on Windows and would equate distinct files);
    * both files present → yes exactly when they are the same file
      (``samestat``; a hard link counts, conservatively);
    * exactly one present → no: a case variant of an existing file would
      have stat-ed as that file on a case-insensitive filesystem;
    * both absent → they can only become one entry under names equal up to
      case in the same directory; names that differ → no, else compare the
      parent directories: both present → ``samestat``, exactly one present
      → no, neither present → unknown;
    * any probe that fails for a reason other than absence (a permission
      error, a symlink loop, an unexpandable ``~user``, a NUL byte) → unknown.
    """
    try:
        target = dest.expanduser().resolve()
        config = proxy_config.expanduser().resolve()
        if str(target) == str(config):
            return ("yes", None)
        target_st = _stat_unless_absent(target)
        config_st = _stat_unless_absent(config)
        if target_st is not None and config_st is not None:
            return ("yes" if os.path.samestat(target_st, config_st) else "no", None)
        if target_st is not None or config_st is not None:
            # One name resolves to a file and the other to nothing, so they
            # are different entries: on a case-insensitive filesystem a case
            # variant of an existing file would have stat-ed as that file.
            return ("no", None)
        # Neither exists yet: only names equal up to case in one directory
        # can become one entry.
        if target.name.casefold() != config.name.casefold():
            return ("no", None)
        target_parent = _stat_unless_absent(target.parent)
        config_parent = _stat_unless_absent(config.parent)
        if target_parent is not None and config_parent is not None:
            return ("yes" if os.path.samestat(target_parent, config_parent) else "no", None)
        if target_parent is not None or config_parent is not None:
            # An existing directory and an absent one are not one directory.
            return ("no", None)
        return ("unknown", "both parent directories are absent")
    except (OSError, RuntimeError, ValueError) as exc:
        # RuntimeError: a symlink loop before Python 3.13.
        return ("unknown", type(exc).__name__)


def _proxy_config_alias_error(dest: Path, proxy_config: Path) -> str | None:
    """The refusal for a host-config write into the proxy config, or ``None``.

    Fails closed: an ``unknown`` answer from :func:`_proxy_config_alias` is a
    refusal too. The text is raw (it also lands in ``--json`` output);
    terminal callers apply ``_disp``.
    """
    verdict, reason = _proxy_config_alias(dest, proxy_config)
    if verdict == "no":
        return None
    if verdict == "unknown":
        return (
            f"cannot tell whether the host config {dest} is the proxy config "
            f"{proxy_config} ({reason}); refusing to modify it, nothing was written"
        )
    return (
        f"the host config {dest} is the proxy config {proxy_config}; "
        "refusing to modify it, nothing was written"
    )


def _proxy_config_alias_hint(host_config: Path, proxy_config: Path, retry: str) -> str | None:
    """Manual step for a row refused by :func:`_proxy_config_alias_error`.

    ``None`` when the row was not refused for that reason, so the caller
    prints its usual hint. A confirmed alias and an undecidable one are
    worded apart: only the first is stated as fact.
    """
    verdict, _ = _proxy_config_alias(host_config, proxy_config)
    if verdict == "no":
        return None
    if verdict == "yes":
        head = f"# {_disp(str(host_config))} is the proxy config {_disp(str(proxy_config))}"
    else:
        head = (
            f"# STM cannot tell whether {_disp(str(host_config))} is the proxy config "
            f"{_disp(str(proxy_config))}; check that the path can be read"
        )
    return f"{head}: {retry}"


def _proven_proxy_config_alias(dest: Path, proxy_config: Path) -> bool:
    """Whether ``dest`` is the proxy config by facts that hold before either exists.

    The two paths resolve to one string, or both exist and are one file. The
    rest of :func:`_proxy_config_alias` reasons about files that do not exist
    yet: an absent case variant is one file on a case-insensitive filesystem
    and two on a case-sensitive one, and two absent parents are told apart
    only once a save has made one of them. Asked before the proxy config is
    saved, where a guess would refuse a setup the post-save check allows; a
    probe that fails is not proof, and the post-save check decides it.
    """
    try:
        target = dest.expanduser().resolve()
        config = proxy_config.expanduser().resolve()
        if str(target) == str(config):
            return True
        target_st = _stat_unless_absent(target)
        config_st = _stat_unless_absent(config)
    except (OSError, RuntimeError, ValueError):
        return False
    return (
        target_st is not None and config_st is not None and os.path.samestat(target_st, config_st)
    )


def _resolve_client_mode(client_mode: str | None) -> str | None:
    """``--client auto`` → the client registration uses; other values unchanged."""
    if client_mode != "auto":
        return client_mode
    if shutil.which("codex"):
        return "codex"
    if shutil.which("claude"):
        return "claude"
    return "json"


def _cwd_mcp_json() -> Path | None:
    """``./.mcp.json`` as an absolute path, or ``None`` when the cwd cannot be read."""
    try:
        return Path.cwd() / ".mcp.json"
    except OSError:
        return None


_CWD_UNREADABLE = (
    "STM cannot read the current directory, so it cannot tell whether its .mcp.json is "
    "the proxy config; refusing to modify it, nothing was written"
)


def _refuse_claude_config_path(config_path: Path, *, shown: Path | None = None) -> None:
    """Refuse a proxy-config write to a file Claude Code reads its config from (#1716).

    Each candidate :func:`claude_config_candidates` names is compared with
    :func:`_proxy_config_alias`, the rule the host-write refusals use (#1636),
    so a symlink, a dangling symlink, a hard link or an absent file reaches
    the same answer here as in ``atomic_write_text``. It fails closed as
    those refusals do: an undecidable comparison refuses too. Raised before
    anything is written; ``shown`` is the path the message names.

    A proxy-config path that cannot itself be resolved fails here, as a write
    failure naming that path: ``atomic_write_text`` would resolve it the same
    way and fail, and stopping now keeps a validation probe from running
    first, where "cannot tell" would blame a Claude Code file.
    """
    try:
        config_path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigWriteError("resolve", config_path, exc) from exc
    for candidate in claude_config_candidates():
        verdict, reason = _proxy_config_alias(candidate, config_path)
        if verdict == "no":
            continue
        if verdict == "yes":
            why = f"it is {candidate}, a file Claude Code reads its config from"
        else:
            why = (
                f"STM cannot tell whether it is {candidate}, a file Claude Code reads its "
                f"config from ({reason})"
            )
        raise ConfigPathRefused(shown if shown is not None else config_path, why)


def _registration_alias_error(
    mode: str | None, config_path: Path, *, before_save: bool = False
) -> str | None:
    """Why registering with ``mode`` would write the proxy config, or ``None`` (#1648).

    ``json`` writes ``./.mcp.json``; ``claude`` runs ``claude mcp add -s
    user``, which writes Claude Code's global config. When STM cannot name
    that file it cannot rule the proxy config out, and refuses, as prune and
    eject do (#1271). ``before_save`` (fresh ``init``) refuses an alias only
    when :func:`_proven_proxy_config_alias` shows it; the post-save check
    decides the rest.
    """
    dest: Path
    if mode == "json":
        mcp_json = _cwd_mcp_json()
        if mcp_json is None:
            # The write would fail on the same lookup; refused here, before
            # the save, as a result rather than a traceback.
            return _CWD_UNREADABLE
        dest = mcp_json
    elif mode == "claude":
        resolved = claude_global_config()
        if isinstance(resolved, ClaudeConfigUnknown):
            return (
                "STM cannot tell which file Claude Code reads its config from ("
                f"{CLAUDE_CONFIG_UNKNOWN_REASONS[resolved.reason]}), so it cannot rule out "
                f"that the Claude Code registration would write the proxy config {config_path}; "
                "nothing was written. Register with --client json, or add memtomem-stm to "
                "Claude Code by hand once you have confirmed which file it uses"
            )
        dest = resolved
    else:
        return None
    if before_save and not _proven_proxy_config_alias(dest, config_path):
        return None
    return _proxy_config_alias_error(dest, config_path)


def _proven_mcp_json_alias(config_path: Path) -> Path | None:
    """``./.mcp.json`` when it is proven to be the proxy config, else ``None`` (#1714).

    Proof is :func:`_proven_proxy_config_alias`, so a working directory that
    cannot be read proves nothing; the check the registration makes when it
    writes still applies. Claude Code's config is not asked about: when it is
    the proxy config, ``_save`` refuses whatever client is chosen (#1716).
    """
    mcp_json = _cwd_mcp_json()
    if mcp_json is None or not _proven_proxy_config_alias(mcp_json, config_path):
        return None
    return mcp_json


def _refuse_registration(message: str) -> NoReturn:
    """One ``Error:`` line, the last on stderr (the ``--json`` setup message), exit 1."""
    click.echo(f"{_err('Error:')} {_disp(message)}.", err=True)
    raise SystemExit(1)


class _McpJsonRefusal(Exception):
    """``.mcp.json`` cannot take the memtomem-stm entry.

    ``cause`` is one line for a caller's own sentence. ``lines`` is what the
    direct writer prints: the ``Error:`` line, then any remedy.
    """

    def __init__(self, cause: str, *lines: str) -> None:
        super().__init__(cause)
        self.cause = cause
        self.lines = lines


_MCP_JSON_ABORTED = "    Registration aborted; the file was not modified."

# ``json.loads`` reads ``1e400`` as ``inf`` and accepts the literals ``NaN`` and
# ``Infinity``; ``json.dumps`` would write each of them back as a literal that is
# not JSON, which a strict parser refuses for the whole file (#1876). The
# writers of a client's JSON config and of the proxy config (#1887) serialize
# with ``allow_nan=False`` and refuse with this wording. The value is not shown.
_UNWRITABLE_NUMBER = (
    "a number STM cannot write as JSON (one beyond the range of a float, or a NaN or "
    "Infinity literal)"
)


def _unwritable_number(value: object, *within: str) -> str | None:
    """``_UNWRITABLE_NUMBER`` and its field in ``value``, or ``None`` without one (#1887).

    ``within`` names where ``value`` itself sits. Nothing below ``env``,
    ``headers`` or ``args`` is named, since a malformed one can hold a secret in
    a key. The text is raw; the caller escapes it for the terminal.
    """
    found = first_nonfinite_path(value)
    if found is None:
        return None
    parts = (*within, *found)
    for i, part in enumerate(parts):
        if part in ("env", "headers", "args"):
            parts = parts[: i + 1]
            break
    field = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in parts).removeprefix(".")
    return f"{_UNWRITABLE_NUMBER} at {field} (value withheld)"


# What a server entry says only about reaching a remote server. STM's entry is a
# stdio one, so a replacement drops these; a ``type`` other than ``"stdio"`` too.
_REMOTE_ENTRY_FIELDS = ("url", "headers", "headersHelper", "oauth")


def _plan_mcp_json_for_stm(
    mcp_path: Path,
    server_cmd: str,
    server_args: list[str],
    env: dict[str, str] | None,
    *,
    proxy_config: Path,
    replace_existing: bool,
    beside_alias: bool,
) -> tuple[Literal["written", "kept", "alias"], str]:
    """What :func:`_write_mcp_json_for_stm` would do, and the text it would write.

    Writes nothing, so a replacement can ask before it removes anything
    (#1864). The text is empty unless the outcome is ``"written"``. Raises
    :class:`_McpJsonRefusal` when the entry cannot be merged into the file.
    """
    shown = _disp(str(mcp_path))
    alias = _proxy_config_alias_error(mcp_path, proxy_config)
    if alias is not None:
        # One line, and the last on stderr: the ``--json`` setup wrapper
        # reports the last stderr line as its ``message``.
        raise _McpJsonRefusal(_disp(alias), f"{_disp(alias)}.")
    existing: dict[str, Any]
    if mcp_path.exists():
        try:
            raw = read_regular_text(mcp_path)
        except UnicodeDecodeError as exc:
            # Not an OSError — the read raises it from the decode step.
            raise _McpJsonRefusal(
                f"{shown} is not valid UTF-8",
                f"{mcp_path} is not valid UTF-8: {exc}",
                _MCP_JSON_ABORTED,
            ) from exc
        except OSError as exc:
            raise _McpJsonRefusal(
                f"{shown} could not be read ({type(exc).__name__})",
                f"Could not read {mcp_path}: {exc}",
                _MCP_JSON_ABORTED,
            ) from exc
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            where = f"{exc.msg} (line {exc.lineno}, column {exc.colno})"
            check = f"python3 -m json.tool {shlex.quote(str(mcp_path))}"
            note_command(check, _HINT_UNRENDERABLE)
            raise _McpJsonRefusal(
                f"{shown} is not valid JSON: {where}",
                f"Failed to parse {mcp_path}: {where}.",
                f"{_MCP_JSON_ABORTED} Fix the JSON ({check}) or rename the "
                "file aside (e.g. .mcp.json.bak) and re-run.",
            ) from exc
        except (ValueError, RecursionError) as exc:
            # Neither is a JSONDecodeError: an integer literal past the digit
            # limit, or nesting past the recursion limit (#1179). No position
            # to report, and the conversion's text is not quoted.
            raise _McpJsonRefusal(
                f"{shown} could not be parsed ({type(exc).__name__})",
                f"Failed to parse {shown}: {type(exc).__name__}.",
                _MCP_JSON_ABORTED,
            ) from exc
        if not isinstance(loaded, dict):
            what = f"top-level must be a JSON object, got {type(loaded).__name__}"
            raise _McpJsonRefusal(
                f"{shown} {what}",
                f"{mcp_path} {what}. Registration aborted; the file was not modified.",
            )
        existing = loaded
    else:
        # A link the OS cannot follow looks absent too, and the write refuses
        # it. Said here, a replacement hears of it before the remove.
        step = unreachable_parent_step(mcp_path)
        if step is not None:
            what = f"is a link that cannot be followed ({type(step).__name__})"
            # One line: ``--json`` keeps the last one only.
            raise _McpJsonRefusal(
                f"{shown} {what}",
                f"{shown} {what}. Registration aborted; the file was not modified.",
            )
        existing = {}
    servers = existing.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        what = f"'mcpServers' must be an object, got {type(servers).__name__}"
        raise _McpJsonRefusal(
            f"{shown} {what}",
            f"{mcp_path} {what}. Registration aborted; the file was not modified.",
        )
    current_entry = servers.get("memtomem-stm")
    if current_entry is not None and not isinstance(current_entry, dict):
        what = f"'memtomem-stm' entry must be an object, got {type(current_entry).__name__}"
        raise _McpJsonRefusal(
            f"{shown} {what}",
            f"{mcp_path} {what}. Registration aborted; the file was not modified.",
            "    Remove the 'memtomem-stm' entry manually, then re-run registration.",
        )
    if current_entry is not None and not replace_existing:
        # Existing host registrations are keep-by-default.  Managed daemon /
        # timeout values are applied only to a new entry or an explicit
        # `--replace-registration` refresh.
        return "kept", ""
    alias_only = current_entry is None and isinstance(servers.get(_REGISTRATION_ALIAS), dict)
    if alias_only and not beside_alias:
        return "alias", ""

    # On explicit refresh, retain fields STM does not own and merge environment
    # values key-by-key.  This preserves host-specific metadata and operator
    # variables while updating only the command/args and managed STM keys.
    # What says how to reach another server is not retained: beside STM's
    # command, a ``type`` and ``url`` still name that server (#1883).
    entry: dict[str, Any] = dict(current_entry or {})
    # ``env`` is carried only from an entry that started a process. One that did
    # not configured nothing with it, and keeping it would hand it to STM.
    # Claude Code 2.1.354 also skips an entry whose ``type`` is null.
    started_a_process = (
        entry.get("type", "stdio") == "stdio" and _plugin_server_transport(entry) == "stdio"
    )
    if not started_a_process:
        entry.pop("env", None)
    for field in _REMOTE_ENTRY_FIELDS:
        entry.pop(field, None)
    if entry.get("type") != "stdio":
        entry.pop("type", None)
    entry["command"] = server_cmd
    if server_args:
        entry["args"] = server_args
    else:
        entry.pop("args", None)
    if env:
        current_env = entry.get("env")
        if current_env is not None and not isinstance(current_env, dict):
            what = f"'memtomem-stm.env' must be an object, got {type(current_env).__name__}"
            raise _McpJsonRefusal(
                f"{shown} {what}",
                f"{mcp_path} {what}. Registration aborted; the file was not modified.",
            )
        entry["env"] = {**(current_env or {}), **env}
    servers["memtomem-stm"] = entry
    try:
        return "written", json.dumps(existing, indent=2, allow_nan=False) + "\n"
    except ValueError as exc:
        # One line: ``--json`` keeps the last one only.
        what = f"holds {_UNWRITABLE_NUMBER}"
        raise _McpJsonRefusal(
            f"{shown} {what}",
            f"{shown} {what}. Registration aborted; the file was not modified.",
        ) from exc
    except RecursionError as exc:
        # The decoder above survived this file's nesting; the encoder runs at
        # a deeper stack and may not (#1280). Same outcome as a parse failure.
        what = "nested too deeply to serialize (RecursionError)"
        raise _McpJsonRefusal(
            f"{shown} is {what}",
            f"Failed to rewrite {shown}: {what}.",
            _MCP_JSON_ABORTED,
        ) from exc


def _store_mcp_json(mcp_path: Path, serialized: str) -> None:
    """Replace ``.mcp.json`` atomically, keeping an existing file's mode."""
    # Atomic like every sibling config writer (_save, _desktop_json_remove_entry):
    # Claude Code re-reads .mcp.json at project load, and a crash/disk-full
    # mid-write must leave the prior contents, not truncated JSON. Unlike
    # those secret-bearing configs, .mcp.json is a shared project file: keep
    # an existing file's mode, default new ones to 0o644 — without an
    # explicit mode the helper's mkstemp temp (0600) survives the rename and
    # silently makes the file unreadable to group/other.
    try:
        file_mode = mcp_path.stat().st_mode & 0o777
    except OSError:
        file_mode = 0o644
    atomic_write_text(mcp_path, serialized, mode=file_mode, durable=True)


def _write_mcp_json_for_stm(
    target_dir: Path,
    server_cmd: str,
    server_args: list[str],
    env: dict[str, str] | None = None,
    *,
    proxy_config: Path,
    replace_existing: bool = False,
    beside_alias: bool = False,
) -> tuple[Path, Literal["written", "kept", "alias"]]:
    """Write or merge ``<target_dir>/.mcp.json`` with the memtomem-stm entry.

    ``"kept"`` leaves an existing entry; ``"alias"`` leaves the file because it
    has no such entry but one named after the alias (#1861). *beside_alias*
    writes the entry next to that one instead.

    Aborts (``SystemExit(1)``, same convention as ``_load``) when an existing
    file cannot be read or parsed as a JSON object: merging is impossible, and
    the previous behavior — falling back to ``{}`` — silently discarded every
    registration already in the file. On abort the file is left untouched.
    """
    mcp_path = target_dir / ".mcp.json"
    try:
        outcome, serialized = _plan_mcp_json_for_stm(
            mcp_path,
            server_cmd,
            server_args,
            env,
            proxy_config=proxy_config,
            replace_existing=replace_existing,
            beside_alias=beside_alias,
        )
    except _McpJsonRefusal as exc:
        first, *rest = exc.lines
        click.echo(f"{_err('Error:')} {first}", err=True)
        for line in rest:
            click.echo(for_stderr(line), err=True)
        raise SystemExit(1) from exc
    if outcome == "written":
        _store_mcp_json(mcp_path, serialized)
    return mcp_path, outcome


def _claude_desktop_config_hint() -> str:
    """Return the display path for Claude Desktop's config on the current OS.

    Claude Desktop is the only target in the paste-hint block whose config
    path is platform-specific — Cursor / Windsurf / Gemini all use the same
    dot-directory under ``$HOME`` across OSes.
    """
    if sys.platform == "darwin":
        return "~/Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform == "win32":
        return r"%APPDATA%\Claude\claude_desktop_config.json"
    # Linux and other POSIX: XDG default.
    return "~/.config/Claude/claude_desktop_config.json"


def _emit_mcp_paste_hints() -> None:
    """Per-editor paste targets for the generated ``.mcp.json``."""
    click.echo("    Cursor          → paste into ~/.cursor/mcp.json")
    click.echo("    Windsurf        → paste into ~/.codeium/windsurf/mcp_config.json")
    click.echo(f"    Claude Desktop  → paste into {_claude_desktop_config_hint()}")
    click.echo("    Gemini CLI      → paste into ~/.gemini/settings.json")
    click.echo("  (Claude Code picks up ./.mcp.json in this project automatically.)")


def _emit_skip_hints(config_path: Path = _DEFAULT_CONFIG) -> None:
    """Manual-registration cheat sheet shown on option 3 (skip)."""
    server_cmd, server_args, server_env = _registration_command(config_path)
    click.echo(f"{_ok('Next:')} connect your MCP client to memtomem-stm.")
    click.echo("")
    click.echo(f"  {_hdr('Claude Code (CLI):')}")
    claude_cmd = ["claude", "mcp", "add", "memtomem-stm", "-s", "user"]
    for key, value in server_env.items():
        claude_cmd.extend(["-e", f"{key}={value}"])
    claude_cmd.extend(["--", server_cmd, *server_args])
    click.echo(f"    {for_stdout(_shell_join(claude_cmd))}")
    click.echo("")
    click.echo(f"  {_hdr('Codex (CLI):')}")
    codex_cmd = ["codex", "mcp", "add", "memtomem-stm"]
    for key, value in server_env.items():
        codex_cmd.extend(["--env", f"{key}={value}"])
    codex_cmd.extend(["--", server_cmd, *server_args])
    click.echo(f"    {for_stdout(_shell_join(codex_cmd))}")
    click.echo("")
    click.echo(f"  {_hdr('Claude Desktop / JSON MCP config:')}")
    # Every value goes through ``json.dumps``, which supplies its own
    # quotes — hand-writing them around ``server_cmd`` emitted a document
    # the user could not paste back whenever the interpreter path held a
    # ``"`` or a ``\`` (a Windows path always does). ``ensure_ascii`` stays
    # at its default here, unlike the ``--json`` legs: it escapes the
    # control characters and BiDi overrides ``_disp`` guards elsewhere, so
    # this snippet needs no separate display pass (#755).
    json_args = f', "args": {json.dumps(server_args)}' if server_args else ""
    json_env = f', "env": {json.dumps(server_env)}'
    click.echo(
        f'    {{ "mcpServers": {{ "memtomem-stm": {{ "command": {json.dumps(server_cmd)}'
        f"{json_args}{json_env} }} }} }}"
    )
    click.echo("")
    # With the config: a bare ``mms register`` can pick another one, and the
    # originals of this one could then be pruned with nothing serving them.
    again = _register_command_hint(None, config_path)
    click.echo(f"  Or run {_hdr(for_stdout(again))} later to re-run this wizard.")


def _prompt_mcp_choice() -> int:
    """Interactive 3-way prompt. Returns 1, 2, or 3."""
    click.echo(_hdr("Register memtomem-stm with an MCP client?"))
    click.echo("  [1] Add to Claude Code (run `claude mcp add` automatically)")
    click.echo("  [2] Generate .mcp.json in current directory")
    click.echo("      (for Cursor / Windsurf / Claude Desktop / Gemini)")
    click.echo("  [3] Skip — I'll configure it manually")
    return click.prompt("  Select", type=click.IntRange(1, 3), default=1, show_default=True)


_MCP_MODE_TO_CHOICE = {"claude": 1, "json": 2, "skip": 3}


def _register_in_mcp_json(
    config_path: Path,
    server_cmd: str,
    server_args: list[str],
    server_env: dict[str, str],
    *,
    replacing: bool,
) -> str | None:
    """Register in the current directory's ``.mcp.json`` and print the paste hints.

    Returns the name of the entry that was kept instead, if one was.
    """
    mcp_path, outcome = _write_mcp_json_for_stm(
        Path.cwd(),
        server_cmd,
        server_args,
        server_env,
        proxy_config=config_path,
        replace_existing=replacing,
    )
    return _report_mcp_json_outcome(mcp_path, outcome, config_path=config_path, replacing=replacing)


def _report_mcp_json_outcome(
    mcp_path: Path,
    outcome: Literal["written", "kept", "alias"],
    *,
    config_path: Path,
    replacing: bool,
) -> str | None:
    """Print what became of ``.mcp.json``; the name of the entry that was kept, if any."""
    if outcome == "alias":
        _keep_alias_registration(
            ".mcp.json",
            client="json",
            remove="remove that entry from the file",
            config_path=config_path,
            replacing=replacing,
        )
        return _REGISTRATION_ALIAS
    if outcome == "written":
        click.echo(f"  {_ok('Wrote')} {mcp_path}")
    else:
        _echo_kept_registration(mcp_path)
    _emit_mcp_paste_hints()
    return "memtomem-stm" if outcome == "kept" else None


def _fall_back_to_mcp_json(
    reason: str,
    config_path: Path,
    server_cmd: str,
    server_args: list[str],
    server_env: dict[str, str],
    *,
    replacing: bool,
    removed: bool,
) -> str | None:
    """Register in ``.mcp.json`` after ``claude mcp add`` failed for *reason*.

    *removed* says the Claude Code registration was removed first. The entry
    is then written even beside an alias one, and every outcome says that the
    old registration is gone (#1864). Returns as :func:`_register_in_mcp_json`.
    """
    failure: str | None = None
    try:
        mcp_path = Path.cwd() / ".mcp.json"
        outcome, serialized = _plan_mcp_json_for_stm(
            mcp_path,
            server_cmd,
            server_args,
            server_env,
            proxy_config=config_path,
            replace_existing=replacing,
            beside_alias=removed,
        )
        if outcome == "written":
            _store_mcp_json(mcp_path, serialized)
    except _McpJsonRefusal as exc:
        failure = exc.cause
    except (OSError, RuntimeError) as exc:
        # A cwd that is gone, a symlink loop, a failed write. Type only: the
        # OS message quotes the path.
        failure = f"the fallback .mcp.json could not be written ({type(exc).__name__})"
    if failure is not None:
        gone = ", the previous Claude Code registration was already removed" if removed else ""
        raise click.ClickException(
            for_stderr(
                f"{reason}{gone}, and this run registered STM nowhere: {failure}. Once that is "
                f"fixed, run {_register_command_hint('claude', config_path)}"
            )
        )
    kept = _report_mcp_json_outcome(mcp_path, outcome, config_path=config_path, replacing=replacing)
    if removed:
        now = (
            "the 'memtomem-stm' entry this project's .mcp.json already had was kept as it is "
            "and was not checked"
            if outcome == "kept"
            else "'memtomem-stm' was written to this project's .mcp.json instead"
        )
        click.echo(
            f"{_warn('Note:')} the previous user-scope Claude Code registration was removed; "
            f"{now}.",
            err=_SETUP_JSON_MODE.get(),
        )
    return kept


def _run_mcp_integration(
    preselected: int | None = None,
    *,
    client_mode: str | None = None,
    config_path: Path = _DEFAULT_CONFIG,
    replace_registration: bool = False,
    answered_choice: int | None = None,
) -> str | None:
    """Run the 3-way MCP registration flow.

    Returns ``None`` only when this run registered STM. Otherwise it returns
    :data:`_REGISTRATION_SKIPPED`, or the name of the entry that was kept in
    place of a registration: ``memtomem-stm``, or the alias (#1861). That is a
    name match, so a caller must not go on as if STM were known to be
    registered.

    Called by both ``mms init`` (after config save) and ``mms register``
    (post-init re-entry path).

    ``preselected`` bypasses the interactive 3-way prompt when set (1, 2,
    or 3) — this is how ``--mcp`` / scripted callers skip stdin. When
    ``preselected`` is 1 and a duplicate is detected, we default to
    ``keep`` (non-destructive) rather than prompting, so CI / scripted
    callers don't hit ``click.Abort`` on EOF.

    ``answered_choice`` is the user's answer to that prompt when ``init``
    already asked it (#1714): the prompt is not shown again, and the run
    stays interactive, Keep/Replace prompt included.
    """
    if preselected is None and client_mode is None and _SETUP_JSON_MODE.get():
        # JSON setup output captures stdout, making the interactive choice
        # invisible. With no explicit client, choose the non-destructive
        # fallback and leave manual registration hints available for later.
        preselected = 3

    client_mode = _resolve_client_mode(client_mode)
    if client_mode == "skip":
        _SETUP_RESOLVED_CLIENT.set("skip")
        _emit_skip_hints(config_path)
        return _REGISTRATION_SKIPPED

    server_cmd, server_args, server_env = _registration_command(config_path)
    if client_mode == "codex":
        _SETUP_RESOLVED_CLIENT.set("codex")
        restore: _CodexRestorePlan | None = None
        registered = _registered_name(
            "codex", config_path=config_path, replacing=replace_registration
        )
        if registered == _REGISTRATION_ALIAS:
            _keep_alias_registration(
                "Codex",
                client="codex",
                remove=f"remove it with `codex mcp remove {_REGISTRATION_ALIAS}`",
                config_path=config_path,
                replacing=replace_registration,
            )
            return _REGISTRATION_ALIAS
        if registered is not None:
            if not replace_registration:
                click.echo(f"  {_ok('Kept existing Codex registration.')}")
                return registered
            # Replacing is remove-then-add, and ``add`` can fail. Capture a
            # rollback FIRST and refuse to remove anything we could not put
            # back exactly — a failed add would otherwise leave the user with
            # no registration at all.
            snapshot = _capture_codex_registration()
            if snapshot is None:
                raise click.ClickException(
                    "could not read the existing Codex registration, so it cannot be "
                    "restored if the replacement fails; the previous registration was "
                    "left unchanged. Remove it with `codex mcp remove memtomem-stm` "
                    "and re-run to replace it anyway"
                )
            restore = _codex_restore_plan(snapshot)
            if restore.command is None:
                raise click.ClickException(
                    "the existing Codex registration uses settings `codex mcp add` "
                    f"cannot reproduce ({', '.join(restore.blockers)}), so it cannot be "
                    "restored if the replacement fails; the previous registration was "
                    "left unchanged. Remove it with `codex mcp remove memtomem-stm` "
                    "and re-run to replace it anyway"
                )
            # The replacement owns STM's managed keys, not unrelated operator
            # variables.  `_codex_restore_plan` has already proved this is a
            # stdio snapshot with a string-to-string env mapping, so merge it
            # before remove/add and let the managed values win on collisions.
            transport = snapshot.get("transport")
            raw_previous_env = transport.get("env") if isinstance(transport, dict) else None
            previous_env = raw_previous_env if isinstance(raw_previous_env, dict) else {}
            server_env = {**previous_env, **server_env}
            if not _remove_from_codex():
                raise click.ClickException(
                    "could not remove the existing Codex registration; "
                    "the previous registration was left unchanged"
                )
        success, reason = _register_with_codex(server_cmd, server_args, env=server_env)
        if success:
            click.echo(f"  {_ok('Registered with Codex.')}")
        else:
            # Unlike Claude Code, Codex has no local-file registration fallback.
            message = reason or "codex mcp add failed"
            if restore is not None:
                if _restore_codex_registration(restore):
                    message += "; restored the previous Codex registration"
                else:
                    # The captured command carries --env values, so it is never
                    # printed — the user re-runs `mms register` instead.
                    message += (
                        "; the previous Codex registration was removed and could not "
                        "be restored — re-run `mms register --client codex` once the "
                        "failure above is resolved"
                    )
            raise click.ClickException(message)
        return None

    if client_mode == "json":
        _SETUP_RESOLVED_CLIENT.set("json")
        return _register_in_mcp_json(
            config_path, server_cmd, server_args, server_env, replacing=replace_registration
        )

    if client_mode == "claude":
        preselected = 1

    interactive = preselected is None and client_mode is None
    if preselected is not None:
        choice = preselected
    elif answered_choice is not None:
        choice = answered_choice
    else:
        choice = _prompt_mcp_choice()
    click.echo("")

    if choice == 3:
        _SETUP_RESOLVED_CLIENT.set("skip")
        _emit_skip_hints(config_path)
        return _REGISTRATION_SKIPPED

    if choice == 1:
        _SETUP_RESOLVED_CLIENT.set("claude")
        removed = False

        # Before any `claude` subprocess, each `get` included (#1648): the CLI
        # writes Claude Code's global config, and no fallback either.
        def refuse_if_claude_config_is_the_proxy_config() -> None:
            message = _registration_alias_error("claude", config_path)
            if message is not None:
                _refuse_registration(message)

        registered = _registered_name(
            "claude",
            config_path=config_path,
            replacing=replace_registration,
            before_lookup=refuse_if_claude_config_is_the_proxy_config,
        )
        if registered == _REGISTRATION_ALIAS:
            _keep_alias_registration(
                "Claude Code",
                client="claude",
                remove=f"remove it with `claude mcp remove {_REGISTRATION_ALIAS}`",
                config_path=config_path,
                replacing=replace_registration,
            )
            return _REGISTRATION_ALIAS
        if registered is not None:
            click.echo(f"{_warn('Note:')} memtomem-stm is already registered with Claude Code.")
            if replace_registration:
                action = 2
            elif interactive:
                click.echo("    [1] Keep existing (recommended)")
                click.echo("    [2] Replace (remove + re-add)")
                action = click.prompt(
                    "  Select", type=click.IntRange(1, 2), default=1, show_default=True
                )
            else:
                # Non-interactive: always keep. Replacing requires an
                # explicit `claude mcp remove memtomem-stm` first.
                action = 1
            if action == 1:
                click.echo(f"  {_ok('Kept existing registration.')}")
                return registered
            # The remove runs first, and a failed add falls back to
            # ./.mcp.json below. If that fallback is the proxy config it is
            # refused, after the old registration is already gone (#1648).
            fallback_alias = _registration_alias_error("json", config_path)
            if fallback_alias is not None:
                _refuse_registration(
                    f"{fallback_alias} — it is where a failed replacement falls back to, so "
                    "the existing Claude Code registration was not removed"
                )
            # The same question for a file that cannot take the entry, asked
            # with the arguments the fallback would use (#1864).
            try:
                _plan_mcp_json_for_stm(
                    Path.cwd() / ".mcp.json",
                    server_cmd,
                    server_args,
                    server_env,
                    proxy_config=config_path,
                    replace_existing=replace_registration,
                    beside_alias=True,
                )
            except (_McpJsonRefusal, OSError, RuntimeError) as exc:
                cause = exc.cause if isinstance(exc, _McpJsonRefusal) else type(exc).__name__
                raise click.ClickException(
                    "the existing Claude Code registration was not removed, because .mcp.json, "
                    f"where a failed replacement falls back to, cannot be used: {cause}"
                ) from exc
            # Asked again: Claude Code's config can have changed while
            # `claude mcp get` ran or the Keep/Replace prompt was open.
            alias = _registration_alias_error("claude", config_path)
            if alias is not None:
                _refuse_registration(alias)
            removed = _remove_from_claude_code()
            if not removed:
                # Adding now could leave two (#1864). No removal by hand is
                # advised: beside another server's alias entry, the run after
                # it would keep that one and register nothing.
                raise click.ClickException(
                    for_stderr(
                        "`claude mcp remove` did not report success, so the previous Claude Code "
                        "registration may still be there, and nothing was added. "
                        "`claude mcp get memtomem-stm` shows whether it is and in which scope; "
                        "a replacement changes user scope only. If it is in user scope, or gone, "
                        f"run {_register_command_hint('claude', config_path, replacing=True)}"
                    )
                )

        # Before the add as well: a first registration's `get`, or a
        # replacement's remove, ran since the last check.
        alias = _registration_alias_error("claude", config_path)
        if alias is not None:
            if removed:
                alias += (
                    " — the previous Claude Code registration was already removed; register "
                    "again once Claude Code's config is not the proxy config"
                )
            _refuse_registration(alias)
        success, reason = _register_with_claude_code(server_cmd, server_args, env=server_env)
        if success:
            click.echo(f"  {_ok('Registered with Claude Code (user scope).')}")
            return None

        if reason not in ("not_installed", "failed"):
            gone = "the previous registration was removed, and " if removed else ""
            raise click.ClickException(
                for_stderr(
                    f"`claude mcp add` {reason}: {gone}it is not known whether the new one was "
                    "added, so .mcp.json was not written either. Run `claude mcp get "
                    "memtomem-stm` by hand; if it finds no server, run "
                    f"{_register_command_hint('claude', config_path)}"
                )
            )
        reason_msg = (
            "claude CLI not found" if reason == "not_installed" else "claude mcp add failed"
        )
        click.echo(f"  {_warn(reason_msg)} — falling back to .mcp.json.")
        _SETUP_RESOLVED_CLIENT.set("json")
        return _fall_back_to_mcp_json(
            reason_msg,
            config_path,
            server_cmd,
            server_args,
            server_env,
            replacing=replace_registration,
            removed=removed,
        )

    _SETUP_RESOLVED_CLIENT.set("json")
    return _register_in_mcp_json(
        config_path,
        server_cmd,
        server_args,
        server_env,
        replacing=replace_registration,
    )


CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


def _stdin_is_tty() -> bool:
    """Indirection so tests can monkeypatch this seam.

    Same pattern as ``_should_use_tui`` (CHANGELOG #143) — Click's CliRunner
    replaces ``sys.stdin`` with a StringIO whose ``isatty()`` is False, so
    monkeypatching the function attribute directly doesn't reach the module's
    bound reference.
    """
    return bool(sys.stdin.isatty())


# Nested command families live in sibling modules and are imported on demand:
# when their subcommand dispatches, or when a registry-wide path (root help,
# matching shell completion, unknown-command suggestions) enumerates them —
# never merely by importing this module. The hook hot path (`mms hook`, run by
# a host on every built-in tool call) pays this module's import cost each
# invocation, and the eager sibling imports used to dominate it — most of all
# ``selection_cmd``, whose ``proxy.manager`` dependency pulls in the whole MCP
# SDK (~230 ms of the ~340 ms total). Value = ``(module, attribute)``.
_LAZY_SUBCOMMANDS: dict[str, tuple[str, str]] = {
    "try": ("memtomem_stm.cli.try_cmd", "try_command"),
    # `mms project ...` — RFC §7.1, kept out of this file for the W1 surface.
    "project": ("memtomem_stm.cli.mms_project", "project_group"),
    # `mms import ...` — RFC §7.2.
    "import": ("memtomem_stm.cli.mms_import", "import_command"),
    # `mms host ...` — RFC §7.3.
    "host": ("memtomem_stm.cli.mms_host", "host_group"),
    # `mms hook` — bridge a host's built-in tool calls (Claude Code
    # PostToolUse) into STM surfacing.
    "hook": ("memtomem_stm.cli.hook_cmd", "hook_command"),
    # `mms daemon ...` — manage the local surfacing daemon (Stage 2 warm LTM
    # connection for `mms hook`).
    "daemon": ("memtomem_stm.cli.daemon_cmd", "daemon_group"),
    # `mms config ...` — strict config-file linting (#611).
    "config": ("memtomem_stm.cli.config_cmd", "config_group"),
    # `mms selection replay` — offline selection-log validation + labelled
    # relevance/safety evaluation (#468), deliberately CLI-only (no MCP
    # file-read surface).
    "selection": ("memtomem_stm.cli.selection_cmd", "selection_group"),
}


class _LazyGroup(click.Group):
    """Click group that resolves ``_LAZY_SUBCOMMANDS`` on first access.

    ``--help`` and shell completion go through ``list_commands``/
    ``get_command``, so lazy entries render and dispatch like eagerly
    registered ones. Error suggestions do NOT — see ``resolve_command``.
    """

    def main(self, *args: Any, **kwargs: Any) -> Any:
        # First, before Click does anything: shell completion runs ``bash`` by
        # name before any callback, and every subcommand may start another
        # program by bare name while the cwd is the user's project.
        from memtomem_stm.utils.exec_env import harden_exec_search

        harden_exec_search()
        return super().main(*args, **kwargs)

    def get_help(self, ctx: click.Context) -> str:
        # ``--help`` prints this before the group's callback runs.
        install_text_stdout()
        return super().get_help(ctx)

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(set(super().list_commands(ctx)) | set(_LAZY_SUBCOMMANDS))

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        cmd = super().get_command(ctx, cmd_name)
        if cmd is not None:
            return cmd
        spec = _LAZY_SUBCOMMANDS.get(cmd_name)
        if spec is None:
            return None
        module_name, attr = spec
        loaded = getattr(importlib.import_module(module_name), attr)
        if not isinstance(loaded, click.Command):  # pragma: no cover - registry defect
            raise TypeError(f"lazy subcommand {cmd_name!r} resolved to {type(loaded).__name__}")
        # Cache so repeated lookups within one invocation (dispatch, help
        # rendering, completion) import at most once.
        self.add_command(loaded)
        return loaded

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        # Click builds its "Did you mean ...?" suggestions from
        # ``self.commands`` (click 8.4 ``NoSuchCommand(possibilities=...)``),
        # not from ``list_commands`` — so a failing lookup must materialize
        # every lazy entry or the suggestions silently lose the seven lazy
        # families. Try-then-retry keeps the happy path a single base-Click
        # pass (one lookup, one ``token_normalize_func`` application, no
        # materialization for a valid lazy invocation like the hook hot
        # path), and Click's resilient-parsing mode returns instead of
        # raising, so THIS path never hydrates the registry for completion
        # probes. (Completion enumerates via ``list_commands``/``get_command``
        # and imports the families whose names match the incomplete prefix —
        # all of them only for an empty prefix, like ``--help``; none of that
        # is a hot path.)
        # Import cost on the retry is irrelevant: the invocation is already
        # failing.
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            missing = [name for name in _LAZY_SUBCOMMANDS if name not in self.commands]
            if not missing:
                raise
            for name in missing:
                self.get_command(ctx, name)
            return super().resolve_command(ctx, args)


@click.group(cls=_LazyGroup, context_settings=CONTEXT_SETTINGS, invoke_without_command=True)
@click.version_option(
    package_name="memtomem-stm",
    prog_name="memtomem-stm",
    message="%(prog)s %(version)s",
)
@click.pass_context
def cli(ctx: click.Context) -> None:
    """memtomem-stm proxy gateway management.

    Output is colorized when writing to a terminal. Set NO_COLOR=1 to disable.

    Bare invocation (no subcommand) dispatches based on stdin: a TTY shows
    this help text, while a piped stdin (the MCP-client stdio case) boots
    the proxy as an MCP server. This lets any of the three entry points
    (``memtomem-stm``, ``memtomem-stm-proxy``, ``mms``) be registered as
    the MCP server command interchangeably (#260).
    """
    if ctx.invoked_subcommand is not None:
        # ``mms hook`` decides for itself: a host reads what it writes.
        if ctx.invoked_subcommand != "hook":
            install_text_stdout()
        return
    if _stdin_is_tty():
        click.echo(ctx.get_help())
        ctx.exit(0)
    # Non-TTY stdin → MCP client invocation. Lazy import keeps ``mms list`` /
    # ``mms add`` etc. from paying the server module's startup cost.
    from memtomem_stm.server import main as server_main

    server_main()


# ``version`` subcommand predates the ``--version`` flag (CHANGELOG #152) and
# is kept for backwards compatibility. Both paths must produce the exact same
# line so scripts that grep the version string don't care which entry point
# they use.
@cli.command()
def version() -> None:
    """Show the installed memtomem-stm version."""
    from importlib.metadata import version as pkg_version

    click.echo(f"memtomem-stm {pkg_version('memtomem-stm')}")


def _gateway_fail(
    action: str,
    code: str,
    message: str,
    *,
    as_json: bool,
    cause: BaseException | None = None,
    **fields: Any,
) -> NoReturn:
    """Exit a ``gateway`` command on an operational failure.

    Without ``--json`` this is Click's ``Error: <message>`` exit. With it,
    stderr gets the same line and stdout the one failure document, so a
    script parsing ``mms gateway status --json`` / ``explain --json`` gets a
    document on every operational failure, not only on an unreadable config
    file (#1138). ``message`` is raw: the terminal line is display-escaped
    here, the document carries it as is.
    """
    if as_json:
        click.echo(f"{_err('Error:')} {_disp(message)}", err=True)
        _json_fail(action, code, message, **fields)
    raise click.ClickException(_disp(message)) from cause


@click.group(name="gateway")
def gateway_group() -> None:
    """Inspect and configure Toolgraph-backed gateway policy."""


def _gateway_env_fields(fragment: dict[str, Any]) -> list[str]:
    """The gateway fields the ``MEMTOMEM_STM_PROXY*`` environment set, sorted.

    Read from the overlay fragment the config was loaded with: settings' own
    resolution of the environment, so these are field names, never variable
    names reconstructed from them (#843). Only declared fields count — a key
    the model ignores set nothing — and a mapping-valued field is named, not
    its keys.
    """
    from memtomem_stm.proxy.config import ExposureConfig, ToolgraphConfig

    fields = ["enabled"] if "enabled" in fragment else []
    for section, model in (("exposure", ExposureConfig), ("toolgraph", ToolgraphConfig)):
        values = fragment.get(section)
        if isinstance(values, dict):
            fields.extend(f"{section}.{key}" for key in values if key in model.model_fields)
    return sorted(fields)


def _gateway_runtime_config(
    path: Path, config_path: str, *, action: str, as_json: bool
) -> tuple[ProxyConfig, list[str]]:
    """The proxy config the server would start with, and the gateway fields env set.

    The file's read and shape guards run first, so an unreadable or unparsable
    file keeps its failure document. The config itself is read the way startup
    reads it (``_runtime_proxy_read``): settings over the whole environment,
    then the file with the proxy overlay on top (#1583). A read the server
    could not start from, or one where it would fall back to env/defaults
    because the file or the merge fails, is a failure here, not a description.
    """
    data = _load(path, json_action=action if as_json else None)
    servers = data.get("upstream_servers")
    resolved = str(path.expanduser().resolve())
    try:
        runtime = _runtime_proxy_read(
            path, config_path, servers if isinstance(servers, dict) else None
        )
    except RecursionError as exc:
        # A value too deep to accept is a SettingsError by now (#1590). This
        # catches any other recursion in the runtime read: an explicit
        # --config must not turn it into an empty --json stdout.
        _gateway_fail(
            action,
            "config_invalid",
            f"{_STARTUP_INVALID_WARNING}: a MEMTOMEM_STM_* value is nested too deeply to parse",
            as_json=as_json,
            cause=exc,
            path=resolved,
        )
    except OSError as exc:
        # The file became unreachable after ``_load`` read it: the shared
        # loader probes it outside its own error handler. Named by type only,
        # like every other config-read failure here.
        _gateway_fail(
            action,
            "config_unreadable",
            f"config could not be read ({type(exc).__name__})",
            as_json=as_json,
            cause=exc,
            path=resolved,
        )
    if runtime.startup_error or runtime.config is None:
        _gateway_fail(
            action,
            "config_invalid",
            f"{_STARTUP_INVALID_WARNING}: {runtime.error}",
            as_json=as_json,
            path=resolved,
        )
    if runtime.error is not None:
        if runtime.error_kind == "unreadable":
            code, message = "config_unreadable", f"config could not be read ({runtime.error})"
        else:
            code, message = "config_invalid", f"invalid proxy config: {runtime.error}"
        _gateway_fail(action, code, message, as_json=as_json, path=resolved)
    return runtime.config, _gateway_env_fields(runtime.env_fragment)


class _GatewayBundlePath(NamedTuple):
    shown: str
    """The path to display: expanded when expansion worked, else as configured."""
    path: Path | None
    """The expanded path to load, or ``None`` when ``error`` says why not."""
    error: str | None
    st: os.stat_result | None = None
    """What ``stat()`` returned, when it ran and succeeded."""


def _gateway_expand_bundle_path(raw: Path) -> _GatewayBundlePath:
    """Expand the bundle path for display, without a ``stat()`` of it.

    The ``expanduser()`` half of ``_gateway_bundle_path``'s barrier: an unknown
    ``~user`` raises ``RuntimeError``, which is named by type only. Expansion
    may consult the account database, but never the bundle path itself, so a
    display-only caller holding the config write lock does not wait on an
    unresponsive mount there (#1607).
    """
    try:
        expanded = raw.expanduser()
    except Exception as exc:
        error = f"cannot resolve policy bundle path {raw}: {type(exc).__name__}"
        return _GatewayBundlePath(str(raw), None, error)
    return _GatewayBundlePath(str(expanded), expanded, None)


def _gateway_bundle_path(
    raw: Path, expanded: _GatewayBundlePath | None = None
) -> _GatewayBundlePath:
    """Resolve the bundle path inside the runtime's own reject barrier.

    ``ProxyManager._refresh_toolgraph_bundle`` runs ``expanduser()`` and
    ``stat()`` under one ``except Exception`` and rejects the bundle on any
    failure, because their failures are not all ``OSError`` (an unknown
    ``~user`` raises ``RuntimeError``, a NUL ``ValueError``). The same barrier
    here, so these commands reject what startup rejects. A ``stat()``
    ``OSError`` keeps the bundle loader's wording, so a missing bundle reads
    as it always has; anything else is named by type only. *expanded* is a
    ``_gateway_expand_bundle_path(raw)`` result the caller also displays, so
    the path probed and the path shown come from one ``~user`` lookup.
    """
    if expanded is None:
        expanded = _gateway_expand_bundle_path(raw)
    if expanded.path is None:
        return expanded
    try:
        result = expanded.path.stat()
    except Exception as exc:
        if isinstance(exc, OSError):
            error = f"cannot read policy bundle {expanded.path}: {exc}"
        else:
            error = f"cannot resolve policy bundle path {raw}: {type(exc).__name__}"
        return _GatewayBundlePath(expanded.shown, None, error)
    return _GatewayBundlePath(expanded.shown, expanded.path, None, result)


def _provenance_checked() -> bool:
    """Whether this platform runs the bundle provenance advisory at all.

    ``bundle_provenance_warnings`` returns ``[]`` on Windows without looking,
    so its answer there cannot tell "not checked" from "checked, nothing
    found"; this is the CLI's way to say which one it is.
    """
    return sys.platform != "win32"


_PROVENANCE_LABEL = "provenance (this path, now):"


def _gateway_provenance_line(findings: list[str] | None) -> str:
    """One line for ``gateway status``; never claims the bundle is safe (#707)."""
    if findings is None:
        return f"{_PROVENANCE_LABEL} not checked on Windows"
    if not findings:
        return (
            f"{_PROVENANCE_LABEL} no advisory findings "
            "(POSIX owner and mode bits only; ACLs not checked)"
        )
    shown = "; ".join(_disp(finding) for finding in findings)
    return f"{_PROVENANCE_LABEL} {len(findings)} advisory finding(s): {shown}"


@gateway_group.command(name="status")
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def gateway_status(config_path: str | None, *, as_json: bool = False) -> None:
    """Show the server's policy source; check the bundle when Toolgraph uses one.

    The bundle is checked only when ``toolgraph.enabled`` is true and
    ``toolgraph.source`` is ``bundle``.

    The config is read the way the server starts: ``MEMTOMEM_STM_*`` values in
    this command's environment apply over the file, and the output names the
    gateway fields they set.

    When the bundle path names a regular file, the ``provenance`` line reports
    signs that another user could substitute it, as this command sees the path
    now; some are conservative. A finding changes neither ``valid`` nor whether
    the server adopts the bundle. The check reads POSIX owner and mode bits; on
    Windows the line says it was not checked. It is a separate look at the
    path, not at the bytes behind the digest, and a running server may have
    adopted a different file.
    """
    config_path = resolve_cli_config_path(config_path).path
    from memtomem_stm.proxy.toolgraph_bundle import (
        PolicyBundleError,
        bundle_provenance_warnings,
        load_policy_bundle,
    )

    path = Path(config_path)
    config, env_fields = _gateway_runtime_config(
        path, config_path, action="gateway-status", as_json=as_json
    )
    tg = config.toolgraph
    result: dict[str, Any] = {
        "enabled": tg.enabled,
        "source": tg.source,
        "agent": tg.agent_id,
        "profile": config.exposure.profile.value,
        "proxy_enabled": config.enabled,
        "env_overrides": env_fields,
    }
    if tg.enabled and tg.source == "bundle":
        bundle = _gateway_bundle_path(tg.bundle_path)
        result["bundle_path"] = bundle.shown
        if tg.query_profile != config.exposure.profile.value:
            result.update(
                {
                    "valid": False,
                    "error": "toolgraph.query_profile must match exposure.profile in bundle mode",
                }
            )
        elif bundle.path is None:
            result.update({"valid": False, "error": bundle.error})
        else:
            try:
                snapshot = load_policy_bundle(
                    bundle.path,
                    expected_agent=tg.agent_id,
                    expected_profile=config.exposure.profile.value,
                )
            except PolicyBundleError as exc:
                result.update({"valid": False, "error": str(exc)})
            else:
                decisions = list(snapshot.decisions.values())
                result.update(
                    {
                        "valid": True,
                        "bundle_digest": snapshot.bundle_digest,
                        "graph_instance_id": snapshot.instance_id,
                        "graph_generation": snapshot.generation,
                        "eligible": sum(d.decision == "eligible" for d in decisions),
                        "rejected": sum(d.decision == "rejected" for d in decisions),
                    }
                )
        # Advisory, and independent of ``valid``: a bundle that fails to load
        # can still sit where others could replace it. Only a regular file is
        # inspected — a directory or FIFO at the path is not a bundle the
        # loader would adopt, so its modes describe nothing in force.
        if bundle.path is not None and bundle.st is not None and stat.S_ISREG(bundle.st.st_mode):
            result["provenance_warnings"] = (
                bundle_provenance_warnings(bundle.path) if _provenance_checked() else None
            )
    if as_json:
        click.echo(_stdout_json(result, sort_keys=True))
        return
    proxy_note = "" if config.enabled else "; proxy disabled"
    click.echo(
        f"Gateway policy: {'enabled' if tg.enabled else 'disabled'} "
        f"({_disp(tg.source)}){proxy_note}"
    )
    click.echo(f"  agent/profile: {_disp(tg.agent_id)} / {config.exposure.profile.value}")
    if env_fields:
        click.echo(f"  environment overrides: {', '.join(env_fields)}")
    if tg.source == "bundle" and tg.enabled:
        click.echo(f"  bundle: {_disp(str(result['bundle_path']))}")
        if result.get("valid"):
            # With the proxy off, startup never loads the bundle: it is only
            # checked here, not in force.
            label = "active" if config.enabled else "validated"
            click.echo(
                f"  {label}: graph generation {result['graph_generation']}, "
                f"{result['eligible']} eligible / {result['rejected']} rejected"
            )
            click.echo(f"  digest: {_disp(str(result['bundle_digest']))}")
        else:
            # The loader's message quotes the bundle file it just rejected.
            click.echo(f"  {_bad('INVALID')}: {_disp(str(result.get('error') or ''))}")
        if "provenance_warnings" in result:
            click.echo(f"  {_gateway_provenance_line(result['provenance_warnings'])}")


@gateway_group.command(name="explain")
@click.argument("tool_key")
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def gateway_explain(tool_key: str, config_path: str | None, *, as_json: bool = False) -> None:
    """Explain one qualified ``server::tool`` decision from the bundle.

    The config is read the way the server starts, as ``gateway status`` reads
    it. The decision is the bundle's; the output says when a switch keeps the
    server from applying it.
    """
    config_path = resolve_cli_config_path(config_path).path
    from memtomem_stm.proxy.toolgraph_bundle import PolicyBundleError, load_policy_bundle

    path = Path(config_path)
    config, env_fields = _gateway_runtime_config(
        path, config_path, action="gateway-explain", as_json=as_json
    )
    # Each failure keeps its own code: the first two are config problems a
    # script fixes with `mms gateway mode`, the third is the bundle file itself.
    if config.toolgraph.source != "bundle":
        _gateway_fail(
            "gateway-explain",
            "source_not_bundle",
            "toolgraph.source must be 'bundle' for gateway explain",
            as_json=as_json,
        )
    if config.toolgraph.query_profile != config.exposure.profile.value:
        _gateway_fail(
            "gateway-explain",
            "profile_mismatch",
            "toolgraph.query_profile must match exposure.profile in bundle mode",
            as_json=as_json,
        )
    bundle = _gateway_bundle_path(config.toolgraph.bundle_path)
    if bundle.path is None:
        _gateway_fail(
            "gateway-explain",
            "bundle_unreadable",
            str(bundle.error),
            as_json=as_json,
            bundle_path=bundle.shown,
        )
    try:
        snapshot = load_policy_bundle(
            bundle.path,
            expected_agent=config.toolgraph.agent_id,
            expected_profile=config.exposure.profile.value,
        )
    except PolicyBundleError as exc:
        # The loader folds a read failure into its own error type, with the
        # OSError chained; keep the unreadable / invalid split the config
        # readers use.
        code = "bundle_unreadable" if isinstance(exc.__cause__, OSError) else "bundle_invalid"
        _gateway_fail(
            "gateway-explain",
            code,
            str(exc),
            as_json=as_json,
            cause=exc,
            bundle_path=bundle.shown,
        )
    decision = snapshot.decisions.get(tool_key)
    if decision is None:
        # "the bundle", not "the active bundle": with a switch off, startup
        # never loads it.
        _gateway_fail(
            "gateway-explain",
            "unknown_tool",
            f"{tool_key!r} is not in the bundle; strict mode treats it as unmapped",
            as_json=as_json,
            tool_key=tool_key,
        )
    result = {
        "tool_key": tool_key,
        "decision": decision.decision,
        "reason": decision.reason,
        "risk_score": decision.risk_score,
        "tool_contract_digest": decision.contract_digest,
        "bundle_digest": snapshot.bundle_digest,
        "graph_generation": snapshot.generation,
        "profile": config.exposure.profile.value,
        "proxy_enabled": config.enabled,
        "toolgraph_enabled": config.toolgraph.enabled,
        "env_overrides": env_fields,
    }
    if as_json:
        click.echo(_stdout_json(result, sort_keys=True))
    else:
        click.echo(f"{_disp(tool_key)}: {_disp(decision.decision)}")
        if decision.reason:
            click.echo(f"  reason: {_disp(decision.reason)}")
        risk_score = decision.risk_score if decision.risk_score is not None else "n/a"
        click.echo(f"  risk score: {risk_score}")
        click.echo(f"  graph generation: {snapshot.generation}")
        switches = (("enabled", config.enabled), ("toolgraph.enabled", config.toolgraph.enabled))
        off = [name for name, on in switches if not on]
        if off:
            verb = "is" if len(off) == 1 else "are"
            click.echo(f"  not applied: {' and '.join(off)} {verb} false")
        if env_fields:
            click.echo(f"  environment overrides: {', '.join(env_fields)}")


_GATEWAY_MODE_FIELDS = frozenset(
    {
        "exposure.profile",
        "toolgraph.bundle_path",
        "toolgraph.enabled",
        "toolgraph.query_profile",
        "toolgraph.source",
    }
)
"""The fields ``gateway mode --apply`` writes, as ``_gateway_env_fields`` names them."""

_GATEWAY_PREVIEW_FIELDS = _GATEWAY_MODE_FIELDS | {"toolgraph.agent_id"}
"""The fields the ``gateway mode`` preview shows or ``--apply`` writes.

The preview prints ``agent`` from the file, which ``--apply`` leaves alone, and
omits ``toolgraph.query_profile``, which ``--apply`` writes.
"""


def _gateway_written_config(
    path: Path, config_path: str
) -> tuple[ProxyConfig | None, list[str], str | None]:
    """The config a server would start with after ``gateway mode`` wrote *path*.

    Returns the config, the written fields the environment sets, and ``None``;
    or no config and why it could not be read. Never fails the command: the
    write has already landed, so anything raised here is reported, by type
    only, instead of ending an applied change in a traceback or exit 1.
    """
    try:
        runtime = _runtime_proxy_read(path, config_path)
    except Exception as exc:
        return None, [], type(exc).__name__
    if runtime.startup_error:
        return None, [], f"{_STARTUP_INVALID_WARNING}: {runtime.error}"
    if runtime.file_fallback or runtime.config is None:
        # A fallback config is env/defaults, not what was just written. Its
        # ``error`` is ``None`` when the file vanished before the reread.
        if runtime.error is None:
            return None, [], "the config file was not found on reread"
        if runtime.error_kind == "unreadable":
            return None, [], f"config could not be read ({runtime.error})"
        return None, [], f"invalid proxy config: {runtime.error}"
    fields = _gateway_env_fields(runtime.env_fragment)
    return runtime.config, [name for name in fields if name in _GATEWAY_MODE_FIELDS], None


class _GatewayModeCheck(NamedTuple):
    warnings: list[str]
    """What a server on the config would do with the bundle, one sentence each."""
    directory: bool
    """The strict check found a directory at the bundle path."""
    expanded: _GatewayBundlePath | None = None
    """The expansion the strict check probed, for display; ``None`` otherwise."""


_GATEWAY_DISABLED = " (once the proxy is enabled; `enabled` is false now)"


def _gateway_mode_check(config: ProxyConfig) -> _GatewayModeCheck:
    """What a server on *config* would do with its policy bundle.

    Under ``strict`` it refuses to start without a file at the bundle path or
    with mismatched profiles. Under ``review`` / ``explore`` a profile mismatch
    makes the runtime reject the bundle (#1613); that case needs no ``stat()``,
    since the file cannot change the outcome. The bundle check is for a file
    at the path, not for a valid bundle; ``gateway status`` validates it.
    """
    from memtomem_stm.proxy.config import ExposureProfile

    toolgraph = config.toolgraph
    if not toolgraph.enabled or toolgraph.source != "bundle":
        return _GatewayModeCheck([], False)
    # Startup alone reads the top-level switch (``server.py``); a running
    # proxy's live reload does not, so the qualifier belongs to startup only.
    disabled = "" if config.enabled else _GATEWAY_DISABLED
    mismatch = toolgraph.query_profile != config.exposure.profile.value
    if config.exposure.profile is not ExposureProfile.STRICT:
        if not mismatch:
            return _GatewayModeCheck([], False)
        return _GatewayModeCheck(
            [
                "toolgraph.query_profile does not match exposure.profile, so the policy "
                "bundle is not adopted: a server starting with this config and "
                f"environment{disabled} runs without a Toolgraph bundle policy, and a "
                "running one that reloads into the same mismatch keeps its previous "
                "bundle snapshot only if it has one."
            ],
            False,
        )
    reasons = []
    expanded = _gateway_expand_bundle_path(toolgraph.bundle_path)
    bundle = _gateway_bundle_path(toolgraph.bundle_path, expanded)
    # Classified from the one guarded ``stat()``. "usable", not "no file": the
    # path may name a file this process cannot reach.
    directory = bundle.st is not None and stat.S_ISDIR(bundle.st.st_mode)
    if directory:
        reasons.append(
            f"{_disp(bundle.shown)} is a directory; toolgraph.bundle_path must name a "
            "policy bundle file"
        )
    elif bundle.st is None or not stat.S_ISREG(bundle.st.st_mode):
        reasons.append(f"no usable policy bundle file at {_disp(bundle.shown)}")
    if mismatch:
        reasons.append("toolgraph.query_profile does not match exposure.profile")
    return _GatewayModeCheck(
        [
            f"{reason}; strict mode will refuse to start with this config and "
            f"environment{disabled}."
            for reason in reasons
        ],
        directory,
        expanded,
    )


@gateway_group.command(name="mode")
@click.argument("profile", type=click.Choice(["strict", "review", "explore"]))
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--bundle", "bundle_path", type=click.Path(path_type=Path), default=None)
@click.option("--apply", "do_apply", is_flag=True, help="Write the configuration.")
@click.option("--dry-run", is_flag=True, help="Explicitly preview without writing.")
@with_config_write_lock(skip=lambda kwargs: not kwargs.get("do_apply"))
def gateway_mode(
    profile: str,
    config_path: str | None,
    bundle_path: Path | None,
    do_apply: bool,
    dry_run: bool,
) -> None:
    """Preview or apply the bundle enforcement profile.

    The default is a safe preview. Use ``--apply`` to enable the bundle source
    and atomically align both Toolgraph query and STM exposure profiles. After
    the write, the config is read the way the server starts, with this
    command's ``MEMTOMEM_STM_*`` values, and the output says when they override
    what was written. The preview names the fields it shows or ``--apply``
    would write that those values set.
    """
    overlay = None
    if not do_apply:
        from memtomem_stm.proxy.config import collect_proxy_env_overrides

        # The preview names overridden fields from the environment alone, so
        # it never reads the config back: it holds no write lock, and the file
        # may change or not exist yet. One collection serves the path too, so a
        # rejected payload is warned about once.
        overlay = collect_proxy_env_overrides()
    config_path = resolve_cli_config_path(config_path, overlay=overlay).path
    if do_apply and dry_run:
        raise click.UsageError("--apply and --dry-run are mutually exclusive")
    path = Path(config_path)
    data = _load(path)
    toolgraph = data.get("toolgraph") or {}
    target_bundle = bundle_path or Path(
        toolgraph.get("bundle_path", "~/.memtomem/toolgraph/policy-bundle.json")
    )
    preview = {
        "enabled": True,
        "source": "bundle",
        "profile": profile,
        "agent": toolgraph.get("agent_id", "stm-proxy"),
        "bundle_path": str(target_bundle),
    }
    if overlay is not None:
        click.echo(_stdout_json(preview, indent=2))
        click.echo("Preview only. Re-run with --apply to write the config.")
        overridden = [
            name
            for name in _gateway_env_fields(overlay.fragment)
            if name in _GATEWAY_PREVIEW_FIELDS
        ]
        if overridden:
            click.echo(
                f"{_warn('Warning:')} the environment sets {', '.join(overridden)}, which "
                "this command shows or writes; the environment takes precedence over the "
                "config file for them, and this preview does not validate the result. Run "
                "`mms gateway status` with the same --config to inspect the current "
                "configuration.",
                err=True,
            )
        return
    exposure = data.setdefault("exposure", {})
    writable_toolgraph = data.setdefault("toolgraph", {})
    exposure["profile"] = profile
    writable_toolgraph.update(
        {
            "enabled": True,
            "source": "bundle",
            "bundle_path": str(target_bundle),
            "query_profile": profile,
        }
    )
    _save(path, data)
    config, overridden, unchecked = _gateway_written_config(path, config_path)
    # Post-write prose again: ``--bundle`` is argv, so on POSIX it can carry a
    # surrogateescaped byte, and the config write above has already landed.
    # The written path is named as the publish target only when the server is
    # known to take every written field from the file, so the strict check
    # looks at this same path. Display adds no ``stat()`` (#1607); the strict
    # check's own probe runs before ``Applied`` only when its result decides
    # the publish target, so an override still prints first.
    check: _GatewayModeCheck | None = None
    publish = ""
    unexpandable = None
    if config is not None and unchecked is None and not overridden:
        check = _gateway_mode_check(config)
        # No override, so a strict check probed this same written path: show
        # its expansion rather than looking ``~user`` up a second time.
        target = check.expanded or _gateway_expand_bundle_path(target_bundle)
        if target.path is None:
            # Under strict the refusal already names the path.
            if check.expanded is None:
                unexpandable = target.error
        elif not check.directory:
            publish = f"; publish a matching bundle to {_disp(target.shown)}"
    click.echo(f"{_ok('Applied')} gateway mode {profile!r}{publish}.")
    if config is None:
        click.echo(
            f"{_warn('Warning:')} could not check what the server would start with "
            f"({_disp(str(unchecked))}); environment overrides and the policy bundle "
            "were not checked.",
            err=True,
        )
        return
    if overridden:
        click.echo(
            f"{_warn('Warning:')} the environment sets {', '.join(overridden)}, which "
            "this command wrote; the server uses the environment values, not the "
            "file's. Run `mms gateway status` with the same --config to see the result.",
            err=True,
        )
    if unexpandable is not None:
        click.echo(
            f"{_warn('Warning:')} {_disp(unexpandable)}; no publish target is named.",
            err=True,
        )
    if check is None:
        check = _gateway_mode_check(config)
    for warning in check.warnings:
        click.echo(f"{_warn('Warning:')} {warning}", err=True)


cli.add_command(gateway_group)


def _mask_mapping_values(mapping: dict[str, Any]) -> dict[str, Any]:
    """Mask every value in an ``env`` / ``headers`` mapping (keys preserved).

    Machine-readable ``--json`` output is routinely piped to scripts, CI logs,
    issue comments, and agent transcripts, so it must not carry secret-bearing
    ``env`` / ``headers`` values verbatim. We redact *all* values rather than
    only classifier-flagged ones: a key/value classifier misses ``Cookie``-style
    headers and short or punctuated secrets, and machine output has no reliable
    way to tell a secret value from a benign one. Keys stay visible so scripts
    can still see *which* variables / headers a server defines.
    """
    return {key: REDACTED_DISPLAY for key in mapping}


def _redacted_servers_json(servers: dict[str, Any]) -> dict[str, Any]:
    """Server map for ``--json`` output, scrubbed of secret-bearing values.

    Two passes:

    * ``origin.original`` — the verbatim host entry an import captured — is
      dropped (#475). The summary keys (``source`` kinds, ``pruned`` flags,
      ``imported_at``) stay, plus ``has_original`` so scripts can tell a
      redacted block from one that never captured an original.
    * An entry's own active ``env`` and ``headers`` values are masked, since
      they reach ``--json`` verbatim and are routinely piped to logs. Keys are
      kept; only values become ``<REDACTED>``. Use the human-readable output
      (which never prints ``env`` / ``headers``) or read the on-disk config
      directly when a value is genuinely needed.

    Redaction is output-only: this returns shallow copies and never mutates the
    loaded config.
    """
    redacted: dict[str, Any] = {}
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            redacted[name] = cfg
            continue
        entry = dict(cfg)
        if isinstance(entry.get("origin"), dict):
            origin = dict(entry["origin"])
            origin["has_original"] = isinstance(origin.pop("original", None), dict)
            entry["origin"] = origin
        for field in ("env", "headers"):
            value = entry.get(field)
            if isinstance(value, dict):
                entry[field] = _mask_mapping_values(value)
            elif value is not None:
                # ``--json`` reads the raw config, not a validated
                # ``UpstreamServerConfig``, so a hand-edited / corrupted entry
                # can carry a non-dict ``env`` / ``headers`` (e.g. the string
                # ``"TOKEN=abc"``). Anything present-but-not-None here is still
                # potentially secret-bearing — never emit it verbatim.
                entry[field] = REDACTED_DISPLAY
        redacted[name] = entry
    return redacted


def _echo_json(payload: dict[str, Any]) -> None:
    """Emit the single JSON document of a mutating command's ``--json`` run.

    In ``--json`` mode stdout carries exactly one JSON object — human
    diagnostics stay on stderr — so ``mms <cmd> --json | jq`` parses on
    success and failure alike. Same formatting as the read-only commands.
    """
    click.echo(_stdout_json(payload, indent=2))


def _json_fail(
    action: str, code: str, message: str, *, exit_code: int = 1, **fields: Any
) -> NoReturn:
    """Failure envelope for a mutating command's ``--json`` mode.

    Callers print their human stderr line first (wording shared with the
    non-JSON path), then delegate the stdout document + exit here. ``code``
    is the stable snake_case identifier scripts branch on; ``message`` is
    the human sentence. Exit 1 = operational failure; exit 2 = consent
    missing (`host sync --json` precedent — a formatting flag must not
    authorize a destructive write, so ``--json`` without ``--yes`` refuses
    rather than prompts).
    """
    _echo_json({"action": action, "ok": False, "error": code, "message": message, **fields})
    sys.exit(exit_code)


def _json_requires_yes(action: str) -> NoReturn:
    """Refuse a prompting action in ``--json`` mode without ``--yes`` (exit 2)."""
    click.echo(
        f"{_err('Error:')} --json runs non-interactively; pass --yes to confirm.",
        err=True,
    )
    _json_fail(
        action,
        "confirmation_required",
        "--json runs non-interactively; pass --yes to confirm",
        exit_code=2,
    )


def _origin_fully_pruned(origin: Any) -> bool:
    """True when provenance records *every* host source as pruned (#475 PR4).

    The primary ``origin.source`` plus all recorded ``duplicates`` — the
    condition under which the entry exists only behind STM, so removing it
    from STM would leave the server registered nowhere. One predicate
    shared by the ``mms list`` pruned marker and the ``mms remove`` eject
    hint: the two surfaces must not contradict each other on what "pruned"
    means (a primary-only check would star an entry that an un-pruned
    duplicate still registers). Advisory by construction — flags are as
    recorded at prune time; ``mms eject``'s live no-clobber check stays the
    authoritative guard.

    Strict types, not truthiness: the block is pydantic-built by our own
    writers, so anything else is a hand-edited or corrupt config — e.g.
    ``"pruned": "false"`` (truthy string) or a non-list ``duplicates`` —
    and a claim this drives ("registered nowhere") must not rest on it.
    Malformed provenance answers False (codex R2).
    """
    if not isinstance(origin, dict):
        return False
    source = origin.get("source")
    if not isinstance(source, dict) or source.get("pruned") is not True:
        return False
    # Not ``or []``: that read ``0``, ``false``, ``""``, ``{}`` and ``null`` as
    # an empty list, and the claim then rested on them.
    duplicates = origin.get("duplicates", [])
    if not isinstance(duplicates, list):
        return False
    return all(isinstance(d, dict) and d.get("pruned") is True for d in duplicates)


def _origin_cell(cfg: Any) -> str:
    """ORIGIN table cell for one ``mms list`` row (#475 PR4).

    ``-`` for entries without provenance (manual ``mms add``, pre-#475
    imports); otherwise the recorded ``origin.source.kind`` — the
    machine-readable identifier, not the human label, so the cell stays
    within one column and matches what ``--json`` exposes. A trailing ``*``
    marks an entry whose every recorded host source was pruned (the entry
    now exists only behind STM — see :func:`_origin_fully_pruned`); the
    legend under the table points at ``mms eject``. Unknown kinds print as
    recorded — the cell is a display of stored provenance, not a
    validation of it.

    A block that is *present* but unreadable prints ``invalid`` rather than
    sharing ``-`` with an entry that has none. The identity guard treats those
    two states differently — one keeps the wildcard, the other is refused by
    prune and declines an import — so a table rendering them identically would
    hide the only visible cause of that behavior (#955 review 5).
    """
    if not isinstance(cfg, dict) or "origin" not in cfg or cfg["origin"] is None:
        return "-"
    origin = cfg["origin"]
    source = origin.get("source") if isinstance(origin, dict) else None
    if not isinstance(source, dict) or not isinstance(source.get("kind"), str):
        return "invalid"
    return source["kind"] + ("*" if _origin_fully_pruned(origin) else "")


# `mms tune` analyses this many hours unless --since-hours says otherwise. The
# readiness hints in `mms status` and `mms doctor` count the retained MCP calls
# the tuner can use, whatever their age, so they name this window: a tool can
# be ready there and have nothing to analyse here.
_TUNE_DEFAULT_SINCE_HOURS = 24.0


def _tune_window_clause() -> str:
    """What the readiness hints say about the window ``mms tune`` reads by default."""
    return f"`mms tune` previews the last {_TUNE_DEFAULT_SINCE_HOURS:g}h (a larger --since-hours widens it)"


def _tune_config(runtime: _RuntimeProxyRead) -> ProxyConfig | None:
    """The config the readiness hint may count from, or ``None``.

    It is the load ``mms tune`` makes of the file with the environment
    applied. ``runtime.config`` under an error or a file fallback is what a
    server would run with, not that load: ``mms tune`` refuses such a file.
    ``None`` is wider than that refusal in one case: ``runtime`` has no
    config either when a ``MEMTOMEM_STM_*`` setting outside the proxy block
    keeps the server from starting, and ``mms tune`` does not read those.
    """
    if runtime.file_fallback or runtime.error is not None:
        return None
    return runtime.config


def _tuning_readiness(runtime: _RuntimeProxyRead) -> dict[str, Any]:
    """Read-only signal that enough per-tool samples exist for ``mms tune``.

    This intentionally does not run the tuner or migrate/open SQLite
    read-write: ``status`` and default ``doctor`` are inspection commands.
    ``mms tune`` remains the authoritative recommendation preview and apply
    surface once a tool reaches the tuner's five-call sample floor.

    The database is the one the config names once the environment is applied,
    which is the one ``mms tune`` reads. The file as written can name another
    (#1863). Nothing is counted when ``runtime`` has no such config: the file
    fails that load, or the environment is one the server does not start
    under. ``mms tune`` refuses the first, and a rejected proxy block.
    """
    from memtomem_stm.proxy.metrics_store import read_compression_summary
    from memtomem_stm.proxy.tuner import MIN_CALLS

    config = _tune_config(runtime)
    if config is None:
        return {
            "available": False,
            "ready": False,
            "sample_threshold": MIN_CALLS,
            "tools": [],
        }
    summary = read_compression_summary(config.metrics.db_path, source="mcp")
    rows = summary.get("by_tool")
    safe_rows = rows if isinstance(rows, list) else []
    # ``tuner_calls``, not ``calls``: rows the tuner's profiles drop (annotated
    # bypass responses, #1122) must not make a tool look ready.
    tools = [
        {"server": row["server"], "tool": row["tool"], "calls": row["tuner_calls"]}
        for row in safe_rows
        if isinstance(row, dict)
        and isinstance(row.get("server"), str)
        and isinstance(row.get("tool"), str)
        and isinstance(row.get("tuner_calls"), int)
        and row["tuner_calls"] >= MIN_CALLS
    ]
    return {
        "available": bool(summary.get("available")),
        "ready": bool(tools),
        "sample_threshold": MIN_CALLS,
        "tools": tools,
    }


@cli.command()
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def status(config_path: str | None, *, as_json: bool = False) -> None:
    """Show proxy gateway config summary (path, enabled flag, server count)."""
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    resolved, present = _examine_cli_config(path, json_action="status" if as_json else None)

    if not present:
        if as_json:
            click.echo(json.dumps({"error": "config_not_found", "path": str(resolved)}))
        else:
            click.echo(f"Config not found: {resolved}")
            click.echo("Run `mms add` to create a configuration.")
        return

    data = _load(path, json_action="status" if as_json else None)
    runtime = _runtime_proxy_read(path, config_path)
    enabled = runtime.config.enabled if runtime.config is not None else data.get("enabled", False)
    servers: dict[str, Any] = data.get("upstream_servers", {})
    config_error = runtime.error
    effective_count = len(runtime.config.upstream_servers) if runtime.config is not None else None
    tuning = _tuning_readiness(runtime)
    # Same predicate as the `mms list` pruned marker (via _origin_cell), so
    # this count and list's `*` rows can never disagree on what "pruned" means.
    pruned_count = sum(
        1
        for cfg in servers.values()
        if isinstance(cfg, dict) and _origin_fully_pruned(cfg.get("origin"))
    )

    if as_json:
        # The full (redacted) `servers` map stays in --json even though the
        # human output below no longer prints per-server rows (#614) —
        # scripts consume this shape (see the redaction tests / #476), and
        # dropping it would break them for zero information gain. The two
        # count keys are additive so callers can match the human summary
        # without re-deriving the pruned predicate.
        click.echo(
            _stdout_json(
                {
                    "config_path": str(resolved),
                    "enabled": enabled,
                    "config_valid": config_error is None,
                    "config_error": config_error,
                    "server_count": len(servers),
                    "effective_server_count": effective_count,
                    "pruned_count": pruned_count,
                    "tuning": tuning,
                    "servers": _redacted_servers_json(servers),
                },
                indent=2,
            )
        )
        return

    # Human output is a config summary — per-server detail lives in
    # `mms list` (#614: the two commands used to print near-identical
    # output; status now answers "is the proxy set up and pointed at the
    # right config", list answers "what servers are behind it").
    if config_error:
        warning = _runtime_config_warning(runtime)
        click.echo(f"{_warn('Warning:')} {warning}: {_disp(config_error)}")
    click.echo(f"Config : {resolved}")
    file_note = " (file value; runtime unavailable)" if runtime.config is None else ""
    fallback_note = " (env/default fallback)" if runtime.file_fallback else ""
    enabled_label = ("yes" if enabled else "no") if isinstance(enabled, bool) else "invalid"
    click.echo(f"Enabled: {enabled_label}{file_note}{fallback_note}")
    pruned_suffix = f" ({pruned_count} host-pruned)" if pruned_count else ""
    if runtime.file_fallback:
        click.echo(f"Servers: {effective_count} env/default fallback ({len(servers)} file)")
    elif effective_count is not None and effective_count != len(servers):
        click.echo(f"Servers: {effective_count} effective ({len(servers)} file){pruned_suffix}")
    else:
        click.echo(f"Servers: {len(servers)}{pruned_suffix}{file_note}")
    if tuning["ready"]:
        click.echo(
            f"Tuning : {len(tuning['tools'])} tool(s) have "
            f"{tuning['sample_threshold']}+ retained samples; {_tune_window_clause()}"
        )
    click.echo("")
    display_count = effective_count if effective_count is not None else len(servers)
    if runtime.file_fallback and config_error:
        click.echo("Run `mms config validate` to fix the proxy file.")
    elif runtime.startup_error:
        # The warning above already names what is invalid. Neither adding an
        # upstream nor probing the listed ones helps while startup fails, and
        # `mms config validate` lints the file only (no env overlay).
        click.echo("Fix the runtime configuration named in the warning above first.")
    elif display_count:
        click.echo("Run `mms list` for per-server detail; `mms health` to probe connectivity.")
    else:
        click.echo("Run `mms add` (or `mms init`) to register an upstream.")


@cli.command(name="list")
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def list_servers(config_path: str | None, *, as_json: bool = False) -> None:
    """List configured upstream servers."""
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    resolved, present = _examine_cli_config(path, json_action="list" if as_json else None)

    # Missing-config handling matches ``status`` so a user troubleshooting
    # "why isn't my server listed?" can tell whether they're pointed at the
    # wrong path vs. a real-but-empty config (#221).
    if not present:
        if as_json:
            click.echo(json.dumps({"error": "config_not_found", "path": str(resolved)}))
        else:
            click.echo(f"Config not found: {resolved}")
            click.echo("Run `mms add` (or `mms init`) to create a configuration.")
        return

    data = _load(path, json_action="list" if as_json else None)
    servers: dict[str, Any] = data.get("upstream_servers", {})
    from memtomem_stm.proxy.config import (
        compression_source,
        effective_delivery_format,
        effective_compression_pair,
    )

    runtime = _runtime_proxy_read(path, config_path, servers)
    config_error = runtime.error
    compression_info: dict[str, Any] = {}
    effective_servers: dict[str, Any] = {}
    server_sources: dict[str, str] = {}
    display_servers = servers
    if runtime.config is not None:
        typed_config = runtime.config
        # The table never shows ``origin.original``, and it is free-form: any
        # depth validates, while the JSON-mode dump has a fixed depth limit and
        # raised on a deep one (#1621).
        display_servers = {
            name: server.model_dump(
                mode="json", exclude_none=True, exclude={"origin": {"original"}}
            )
            for name, server in typed_config.upstream_servers.items()
        }
        for name, server in typed_config.upstream_servers.items():
            file_entry = servers.get(name)
            file_contributed = isinstance(file_entry, dict) and (
                not runtime.file_fallback or name in runtime.completed_file_server_names
            )
            if file_contributed:
                server_sources[name] = "file+env" if name in runtime.env_server_names else "file"
            else:
                server_sources[name] = "env"
            effective_servers[name] = {
                "prefix": server.prefix,
                "transport": server.transport.value,
                "surfacing_enabled": server.surfacing_enabled,
                "delivery_format": effective_delivery_format(server, None, typed_config),
                "tool_delivery_overrides": {
                    tool: effective_delivery_format(server, override, typed_config)
                    for tool, override in server.tool_overrides.items()
                },
            }
            strategy, _ = effective_compression_pair(server, None, typed_config)
            compression_info[name] = {
                "strategy": strategy.value,
                "source": compression_source(server),
                "tool_overrides": {
                    tool: effective_compression_pair(server, override, typed_config)[0].value
                    for tool, override in server.tool_overrides.items()
                    if override.compression is not None
                },
            }

    if as_json:
        click.echo(
            _stdout_json(
                {
                    "config_path": str(resolved),
                    "config_valid": config_error is None,
                    "config_error": config_error,
                    "servers": _redacted_servers_json(servers),
                    "effective_servers": effective_servers,
                    "server_sources": server_sources,
                    "effective_compression": compression_info,
                },
                indent=2,
            )
        )
        return

    if config_error:
        warning = _runtime_config_warning(runtime)
        click.echo(f"{_warn('Warning:')} {warning}: {_disp(config_error)}")
    if not display_servers:
        if runtime.file_fallback and config_error and servers:
            click.echo(
                f"No upstream servers effective ({len(servers)} in the file; "
                "the file fails validation)."
            )
        else:
            click.echo("No upstream servers configured.")
            if config_error is None:
                click.echo("Run `mms add` (or `mms init`) to register an upstream.")
        return

    # ``streamable_http`` is 15 chars — wider than the prior ``<12``
    # transport column, so rows for HTTP servers used to push the
    # COMPRESSION and COMMAND/URL columns out of alignment with the
    # header. ``<16`` fits every Choice value the ``--transport`` flag
    # accepts (``stdio`` / ``sse`` / ``streamable_http``) with at least
    # one space of padding. ORIGIN ``<16`` likewise fits the widest
    # source kind plus the pruned marker (``claude-desktop*``, 15).
    # SURFACING ``<10`` fits its 9-char header; the per-server surfacing
    # toggle's visible home is this table (#614 — `mms status` no longer
    # prints per-server rows). ``max_result_chars`` deliberately has no
    # column: the effective value is per-tool once `mms tune --apply`
    # writes ``tool_overrides``, so a per-server number would mislead —
    # read it via ``--json`` or the config file.
    header = (
        f"{'NAME':<20} {'PREFIX':<10} {'TRANSPORT':<16} {'COMPRESSION':<12} "
        f"{'SURFACING':<10} {'ORIGIN':<16} {'SOURCE':<10} COMMAND / URL"
    )
    click.echo(_hdr(header))
    click.echo("-" * len(header))
    any_pruned = False
    for name, cfg in display_servers.items():
        transport = cfg.get("transport", "stdio")
        prefix = cfg.get("prefix", "")
        compression = compression_info.get(name, {}).get("strategy", "unknown")
        surfacing = "on" if cfg.get("surfacing_enabled", True) else "off"
        # Keep provenance strict for file entries: model parsing coerces a
        # hand-edited "pruned": "true" to bool, but status/remove inspect the
        # raw flag and must agree on whether the host original was pruned.
        origin_cfg = cfg if server_sources.get(name) == "env" else servers.get(name, cfg)
        origin_cell = _origin_cell(origin_cfg)
        any_pruned = any_pruned or origin_cell.endswith("*")
        if transport == "stdio":
            cmd = cfg.get("command", "")
            args = cfg.get("args", [])
            args_str = (
                "[args hidden]"
                if server_sources.get(name) in ("env", "file+env") and args
                else " ".join(args)
            )
            detail = f"{cmd} {args_str}".strip()
        else:
            detail = _list_display_url(cfg.get("url", ""))
        # Escaped per cell, inside the pad: a CR in any of them would
        # otherwise redraw this row over the previous one and take the
        # whole table's alignment with it (#755). ``surfacing`` is computed
        # here, so only the config-derived cells need it.
        click.echo(
            f"{_disp(name):<20} {_disp(prefix):<10} {_disp(transport):<16} "
            f"{_disp(compression):<12} {surfacing:<10} {_disp(origin_cell):<16} "
            f"{_disp(server_sources.get(name, 'file')):<10} {_disp(detail)}"
        )
    click.echo(f"\n{len(display_servers)} server(s) configured.")
    click.echo("COMPRESSION shows the resolved server default; tool overrides may differ.")
    for name, info in compression_info.items():
        for tool, strategy in info["tool_overrides"].items():
            # JSON-quoted so a "/" inside either name cannot make two pairs render
            # identically ("a/b"/"c" vs "a"/"b/c"). The surrogate-safe writer
            # escapes lone surrogates; _disp covers what JSON leaves literal
            # (bidi controls).
            server_q = _disp(_json_dumps(name, ensure_ascii=False))
            tool_q = _disp(_json_dumps(tool, ensure_ascii=False))
            click.echo(f"  {server_q}/{tool_q}: {_disp(strategy)} (tool override)")
    if any_pruned:
        click.echo("* host original pruned — `mms eject NAME` restores it (see `mms eject -h`).")


def _utc_text(epoch: float, fmt: str) -> str:
    """Format a stored epoch, which SQLite may date outside Python's range.

    ``date()`` accepts year 0, which ``datetime`` refuses, and a platform may
    refuse negative epochs; the raw value is printed instead of crashing a
    read-only report.
    """
    try:
        return datetime.fromtimestamp(epoch, tz=UTC).strftime(fmt)
    except (ValueError, OverflowError, OSError):
        return f"epoch {epoch!r}"


def _all_time_coverage_lines(rollup: dict[str, Any]) -> list[str]:
    """Coverage lines for a :func:`read_compression_all_time` ``rollup`` dict."""
    lines: list[str] = []
    earliest = rollup.get("earliest_created_at")
    if earliest is not None:
        since = _utc_text(float(earliest), "%Y-%m-%d")
        lines.append(
            f"  Window: all time — retained rows plus the daily rollup, since {since} UTC."
        )
    else:
        lines.append("  Window: all time — retained rows plus the daily rollup.")
    incomplete = rollup.get("incomplete_before")
    if incomplete is not None:
        lost = rollup.get("lost_before_install")
        when = _utc_text(float(incomplete), "%Y-%m-%d %H:%M")
        if isinstance(lost, int):
            lines.append(
                f"  Incomplete before {when} UTC: {lost:,} rows (database-wide) were trimmed\n"
                "    before the rollup was installed, so rows created before then may be missing."
            )
        else:
            # No count recorded: the rollup was rebuilt after damage, or its
            # markers re-created on a running rollup. Loss is possible, not
            # established, so don't assert it — and the boundary may be the
            # rebuild, not the installation.
            lines.append(
                f"  Possibly incomplete before {when} UTC: an unknown number of rows trimmed\n"
                "    before then may be missing, and any missing row could belong to any tool\n"
                "    or source, including those shown."
            )
    undated = rollup.get("unknown_date_calls") or 0
    if undated:
        lines.append(
            f"  {undated} counted rows had no convertible timestamp; their dates are unknown."
        )
    return lines


def _hook_by_host(hook_summary: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Per-host totals of a ``source='hook'`` compression summary.

    A host that cannot replace tool output only ever adds to the denominator of
    the hook ratio, so the hosts are reported apart. Grouped from ``by_tool``
    by the host tag in each row's ``server``; rows written before the host was
    recorded form one entry whose ``host`` is ``None``. ``can_replace_output``
    is what the adapter in THIS version can do, not what happened when the row
    was written, and is ``None`` for an unrecorded or unknown host. ``None``
    when there is no hook summary to split.
    """
    if not hook_summary or not hook_summary.get("available"):
        return None
    from memtomem_stm.cli.hook_adapter import host_can_replace_output
    from memtomem_stm.proxy.metrics import hook_host_of

    totals: dict[str | None, dict[str, int]] = {}
    for row in hook_summary.get("by_tool") or []:
        entry = totals.setdefault(
            hook_host_of(str(row["server"])),
            {"calls": 0, "original_chars": 0, "compressed_chars": 0},
        )
        for key in entry:
            entry[key] += row[key]
    hosts: list[dict[str, Any]] = []
    # Recorded hosts by volume, the unrecorded remainder last.
    for host, entry in sorted(
        totals.items(), key=lambda item: (item[0] is None, -item[1]["original_chars"])
    ):
        orig, comp = entry["original_chars"], entry["compressed_chars"]
        hosts.append(
            {
                "host": host,
                **entry,
                "saved_ratio": round(1.0 - comp / orig, 4) if orig > 0 else 0.0,
                "can_replace_output": host_can_replace_output(host) if host else None,
            }
        )
    return hosts


def _hook_status(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ``hook_status`` JSON value: hook rows by host, then status.

    ``value`` is a summary's ``hook_status`` (``None`` when it was not read or
    could not be): ``{"scope", "rows"}`` from ``_read_hook_status``. Hosts are
    grouped with :func:`hook_host_of`, as in :func:`_hook_by_host`; ``host``
    and ``status`` are ``None`` where the row recorded none. ``scope`` is
    ``all_time`` once the status rollup counts the trimmed rows too; each
    host's ``status_not_kept_calls`` then counts its trimmed calls whose
    status was not kept and ``status_not_kept_chars`` their original chars,
    and both are ``None`` under ``retained``.
    """
    if value is None:
        return None
    from memtomem_stm.proxy.metrics import hook_host_of

    all_time = value["scope"] == "all_time"
    grouped: dict[str | None, dict[str | None, dict[str, int]]] = {}
    not_kept: dict[str | None, dict[str, int]] = {}
    for row in value["rows"]:
        host = hook_host_of(str(row["server"]))
        statuses = grouped.setdefault(host, {})
        lost = not_kept.setdefault(host, {"calls": 0, "original_chars": 0})
        entry = (
            lost
            if row["not_kept"]
            else statuses.setdefault(row["status"], {"calls": 0, "original_chars": 0})
        )
        entry["calls"] += row["calls"]
        entry["original_chars"] += row["original_chars"]
    by_host = []
    # Recorded hosts by calls, ties by name; the unrecorded remainder last.
    for host, statuses in sorted(
        grouped.items(),
        key=lambda item: (
            item[0] is None,
            -(sum(e["calls"] for e in item[1].values()) + not_kept[item[0]]["calls"]),
            item[0] or "",
        ),
    ):
        ordered = sorted(
            statuses.items(), key=lambda item: (item[0] is None, -item[1]["calls"], item[0] or "")
        )
        by_host.append(
            {
                "host": host,
                "statuses": [{"status": name, **entry} for name, entry in ordered],
                "status_not_kept_calls": not_kept[host]["calls"] if all_time else None,
                "status_not_kept_chars": not_kept[host]["original_chars"] if all_time else None,
            }
        )
    return {"scope": value["scope"], "by_host": by_host}


def _hook_status_line(
    hook_status: dict[str, Any] | None, host: str | None, indent: str, all_time: bool
) -> list[str]:
    """``status:`` counts for one host's rows, each with the original chars of
    the calls it counts, or nothing to add.

    Nothing to add: no status was read, the host has no rows in scope, or the
    host itself was not recorded and neither was any status nor a trimmed
    call without one — those rows predate both and the line would only repeat
    ``(host not recorded)``. A known host whose rows all predate the status
    still gets ``not recorded N``, which is the answer for it. Status names
    come from :data:`HOOK_COMPRESSION_STATUSES` or are ``other`` (the reader
    folds anything else), so they print as they are. Counts are in descending
    order with ``not recorded`` last, then ``status not kept`` (trimmed calls
    whose status was not kept). Under ``--all-time`` a DB without the status
    rollup counts the retained rows only, and the line says so.
    """
    if not hook_status:
        return []
    for entry in hook_status["by_host"]:
        if entry["host"] == host:
            statuses = entry["statuses"]
            not_kept = entry["status_not_kept_calls"] or 0
            not_kept_chars = entry["status_not_kept_chars"] or 0
            break
    else:
        return []
    if host is None and not not_kept and all(item["status"] is None for item in statuses):
        return []
    parts = [
        f"{item['status'] or 'not recorded'} {item['calls']:,} ({item['original_chars']:,} chars)"
        for item in statuses
    ]
    if not_kept:
        parts.append(f"status not kept {not_kept:,} ({not_kept_chars:,} chars)")
    if not parts:
        return []
    scope = "  (retained rows)" if all_time and hook_status["scope"] == "retained" else ""
    return [f"{indent}status: {', '.join(parts)}{scope}"]


def _mcp_strategies(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ``mcp_strategies`` JSON value: MCP rows by tool, then strategy.

    ``value`` is a summary's ``mcp_strategies`` (``None`` when it was not read
    or could not be), from ``_read_mcp_strategies``. Tools are ordered by calls;
    within one, the recorded strategies by calls, then the calls that recorded
    none, then the errors.
    """
    if value is None:
        return None
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in value["rows"]:
        entry = {key: row[key] for key in ("strategy", "is_error", "calls")}
        grouped.setdefault((row["server"], row["tool"]), []).append(entry)
    by_tool: list[dict[str, Any]] = [
        {
            "server": server,
            "tool": tool,
            "strategies": sorted(
                entries,
                key=lambda e: (
                    e["is_error"],
                    e["strategy"] is None,
                    -e["calls"],
                    e["strategy"] or "",
                ),
            ),
        }
        for (server, tool), entries in sorted(
            grouped.items(),
            key=lambda item: (-sum(e["calls"] for e in item[1]), str(item[0])),
        )
    ]
    return {"scope": value["scope"], "by_tool": by_tool}


def _strategy_line(strategies: list[dict[str, Any]], all_time: bool) -> str:
    """``strategy:`` counts printed under one MCP row of the per-tool table.

    The arrow of a recorded label (``none→metadata_bypass``) prints as ``->``:
    a redirected stdout can use a code page without it.
    """
    parts = []
    for entry in strategies:
        if entry["is_error"]:
            name = "error"
        elif entry["strategy"] is None:
            name = "not recorded"
        else:
            name = _disp(entry["strategy"].replace("→", "->"))
        parts.append(f"{name} {entry['calls']:,}")
    return f"      strategy: {', '.join(parts)}{'  (retained rows)' if all_time else ''}"


def _hook_host_lines(
    hosts: list[dict[str, Any]] | None,
    indent: str,
    hook_status: dict[str, Any] | None = None,
    all_time: bool = False,
    lone_status: dict[str, Any] | None = None,
) -> list[str]:
    """One line per host, or none when a split would add nothing.

    Nothing to split: a single host that can replace output (its ratio is the
    hook ratio already) or only rows with no recorded host. Each host that can
    replace output also gets its ``status:`` line (under the hook line itself
    when the host lines are left out — then from ``lone_status`` when given,
    the read behind the line it hangs under); for a host that cannot, the
    "measured only" note already says why nothing was compressed.
    """
    if not hosts:
        return []
    if len(hosts) == 1 and hosts[0]["can_replace_output"] is not False:
        lone = lone_status if lone_status is not None else hook_status
        return _hook_status_line(lone, hosts[0]["host"], indent, all_time)
    lines = []
    for entry in hosts:
        name = _disp(entry["host"]) if entry["host"] else "(host not recorded)"
        head = f"{indent}{name:<6} calls: {entry['calls']}  chars: {entry['original_chars']:,}"
        if entry["can_replace_output"] is False:
            lines.append(f"{head}  (measured only: host cannot replace output)")
        else:
            saved = f"saved {float(entry['saved_ratio']) * 100:.1f}%"
            lines.append(f"{head} -> {entry['compressed_chars']:,}  ({saved})")
            lines.extend(_hook_status_line(hook_status, entry["host"], indent + "  ", all_time))
    return lines


def _context_query_line(summary: dict[str, Any], indent: str) -> str | None:
    """How many of *summary*'s MCP responses carried ``_context_query``.

    The counts were read in the statement that read *summary*'s totals, so the
    caller passes the summary whose line this one hangs under. ``None`` when
    the summary has no such figure or observed no call.
    """
    counts = summary.get("context_query")
    if not isinstance(counts, dict):
        return None
    observed = counts.get("observed") or 0
    agent = counts.get("agent") or 0
    if not observed:
        return None
    return (
        f"{indent}Context query supplied on {agent} of {observed} observed live MCP "
        f"responses ({agent / observed * 100:.1f}%)"
    )


def _surfacing_counts(value: Any, unit: str) -> tuple[int, int, int, int] | None:
    """``(recorded, unrecorded, adding, added chars)`` of a surfacing-size object.

    ``unit`` is the plural its keys count in (``calls`` or ``hits``). ``None``
    when it was not read (an all-time rollup that does not add up, a file without
    the columns) or describes nothing.
    """
    if not isinstance(value, dict):
        return None
    recorded = int(value.get(f"recorded_{unit}") or 0)
    unrecorded = int(value.get(f"unrecorded_{unit}") or 0)
    if recorded + unrecorded == 0:
        return None
    adding = int(value.get(f"adding_{unit}") or 0)
    return recorded, unrecorded, adding, int(value.get("added_chars") or 0)


def _surfacing_added_line(
    value: Any,
    indent: str,
    noun: str,
    *,
    unit: str = "calls",
    note: str = "",
    all_time: bool = False,
) -> str | None:
    """What surfacing added on the calls (or cache hits) *value* describes.

    *value* was read in the transaction of the summary it belongs to, so the
    caller passes the one whose line this hangs under. ``noun`` is the singular
    of what is counted. The net is printed only for a value that carries one.
    Under ``all_time`` an unrecorded call may have recorded a value that was
    trimmed before the rollup kept it, so the line does not say it recorded none.
    """
    counts = _surfacing_counts(value, unit)
    if counts is None:
        return None
    recorded, unrecorded, adding, added = counts
    missing = f"{unrecorded:,} {noun if unrecorded == 1 else noun + 's'}"
    if recorded == 0:
        reason = "no usable value for" if all_time else "not recorded on"
        return f"{indent}surfacing added: {reason} {missing}"
    line = (
        f"{indent}surfacing added {added:,} chars on {adding:,} of {recorded:,} recorded "
        f"{noun if recorded == 1 else noun + 's'}{note}"
    )
    if "net_saved_chars" in value:
        net = int(value["net_saved_chars"] or 0)
        outcome = f"net {net:,} saved" if net >= 0 else f"net {-net:,} added"
        line += f"; {outcome} on {'that call' if recorded == 1 else 'those calls'}"
    if unrecorded:
        line += (
            f" (no usable value for {missing})" if all_time else f" ({missing} did not record it)"
        )
    return line


def _surfacing_not_kept_line(value: Any, indent: str) -> str | None:
    """The successful MCP calls trimmed before what surfacing added to them was kept.

    Apart from the lines above it: which of them were text and which structured
    is not known.
    """
    calls = int(value.get("not_kept_calls") or 0) if isinstance(value, dict) else 0
    if not calls:
        return None
    noun = "MCP call" if calls == 1 else "MCP calls"
    return f"{indent}surfacing added: not kept for {calls:,} earlier {noun} (text or structured)"


def _render_compression_block(
    summary: dict[str, Any],
    by_source: dict[str, dict[str, Any]] | None = None,
    max_history: int | None = None,
    hook_by_host: list[dict[str, Any]] | None = None,
    hook_status: dict[str, Any] | None = None,
    total_hook_status: dict[str, Any] | None = None,
    mcp_strategies: dict[str, Any] | None = None,
) -> None:
    """``hook_status`` is read with the hook summary, ``total_hook_status`` and
    ``mcp_strategies`` with ``summary``: a line printed under a figure has to
    come from that figure's snapshot, or a write between the reads shows more
    statuses than calls."""
    raw_rollup = summary.get("rollup")
    rollup: dict[str, Any] | None = raw_rollup if isinstance(raw_rollup, dict) else None
    click.echo(_hdr("Proxy / Compression" if rollup is None else "Proxy / Compression (all time)"))
    click.echo("=" * 30)
    if rollup is not None and summary.get("error"):
        click.echo(f"  {_warn('unreadable')}: {_disp(str(summary['error']))}")
        return
    if rollup is not None and not rollup.get("installed"):
        click.echo(
            "  All-time totals unavailable: this metrics DB has no complete daily rollup.\n"
            "    A DB without one gets it the next time this STM version opens it (the\n"
            "    MCP server, `mms tune` or `mms hook`); rows trimmed before then are not\n"
            "    recoverable. A damaged one is rebuilt, with its loss recorded as unknown,\n"
            "    once the schema stamp is cleared:\n"
            "    DELETE FROM metrics_meta WHERE key = 'schema_fingerprint'\n"
            "    Without --all-time this command reports the retained rows."
        )
        return
    if not summary.get("available") or not summary.get("total_calls"):
        click.echo("  No proxy metrics recorded yet.")
        if rollup is not None and summary.get("available"):
            # The loss is file-wide: an empty selection can still be missing rows.
            for line in _all_time_coverage_lines(rollup):
                click.echo(line)
        return
    if summary.get("schema_outdated"):
        click.echo(f"  {_warn('schema outdated')} — error counts unavailable (pre-migration DB).")
    orig = summary["total_original_chars"]
    comp = summary["total_compressed_chars"]
    ratio = float(summary["saved_ratio"]) * 100
    structured = summary.get("structured_delivery", {})
    if structured.get("calls"):
        click.echo(
            f"  Structured delivery: {structured['calls']} calls; "
            f"{structured['serialized_base_chars']} serialized base chars; "
            f"{structured['wire_bytes']} measured MCP bytes (separate accounting)"
        )
        if structured_line := _surfacing_added_line(
            (summary.get("mcp_surfacing") or {}).get("structured"),
            "    ",
            "structured call",
            note=" (before JSON escaping)",
            all_time=rollup is not None,
        ):
            click.echo(structured_line)
    click.echo(f"  calls: {summary['total_calls']}  (errors: {summary['error_count']})")
    click.echo(f"  chars: {orig:,} -> {comp:,}  (saved {summary['saved_chars']:,}, {ratio:.1f}%)")
    # A blended ratio is dominated by whichever source records the most text,
    # so with more than one source present each gets its own line (the hook
    # records native tool output, compressed only when hook compression runs).
    present = {src: s for src, s in (by_source or {}).items() if s.get("total_calls")}
    if len(present) > 1:
        for src, s in present.items():
            src_orig = int(s["total_original_chars"])
            # Structured deliveries are sized separately (line above), so a
            # source with no text chars has no ratio rather than a 0% one.
            saved = f"saved {float(s['saved_ratio']) * 100:.1f}%" if src_orig else "no text ratio"
            line = (
                f"    {src:<5} calls: {s['total_calls']}  chars: {src_orig:,} -> "
                f"{int(s['total_compressed_chars']):,}  ({saved})"
            )
            src_structured = int((s.get("structured_delivery") or {}).get("calls") or 0)
            if src_structured:
                line += f"  [{src_structured} structured, separate accounting]"
            click.echo(line)
            if src == "hook":
                for host_line in _hook_host_lines(
                    hook_by_host, "      ", hook_status, rollup is not None
                ):
                    click.echo(host_line)
                if surfacing_line := _surfacing_added_line(
                    s.get("hook_surfacing"), "      ", "hook call", all_time=rollup is not None
                ):
                    click.echo(surfacing_line)
            else:
                if query_line := _context_query_line(s, "      "):
                    click.echo(query_line)
                if surfacing_line := _surfacing_added_line(
                    s.get("mcp_surfacing"), "      ", "MCP call", all_time=rollup is not None
                ):
                    click.echo(surfacing_line)
                if not_kept_line := _surfacing_not_kept_line(s.get("mcp_surfacing"), "      "):
                    click.echo(not_kept_line)
    else:
        # No per-source lines (``--source hook``, or the hook is the only
        # source with rows), so the hosts hang off the total.
        for host_line in _hook_host_lines(
            hook_by_host, "    ", hook_status, rollup is not None, lone_status=total_hook_status
        ):
            click.echo(host_line)
        if query_line := _context_query_line(summary, "    "):
            click.echo(query_line)
        for key, noun in (("hook_surfacing", "hook call"), ("mcp_surfacing", "MCP call")):
            if surfacing_line := _surfacing_added_line(
                summary.get(key), "    ", noun, all_time=rollup is not None
            ):
                click.echo(surfacing_line)
        if not_kept_line := _surfacing_not_kept_line(summary.get("mcp_surfacing"), "    "):
            click.echo(not_kept_line)
    click.echo("  MCP rows measure initial text before surfacing; follow-up reads are excluded.")
    if rollup is not None:
        for line in _all_time_coverage_lines(rollup):
            click.echo(line)
    elif max_history is not None:
        click.echo(
            "  Window: retained rows only. This config resolves proxy.metrics.max_history to\n"
            f"    {max_history:,}; rows are trimmed at the cap of the process doing the trimming,"
            " which\n"
            "    can differ from it. `mms hook` uses the value from its environment (default\n"
            "    10,000), not the proxy JSON's."
        )
    unknown = summary.get("unclassified_mcp_calls", 0)
    if unknown:
        click.echo(
            f"  Warning: {unknown} MCP rows have unclassified/legacy accounting; "
            "saved ratios may mix incompatible progressive measurements."
        )
    by_tool = summary.get("by_tool") or []
    if by_tool:
        click.echo("")
        header = (
            f"  {'SERVER':<14} {'TOOL':<28} {'CALLS':>6} {'ORIG':>10} {'COMP':>10} {'SAVED%':>7}"
        )
        click.echo(_hdr(header))
        strategies = {
            (entry["server"], entry["tool"]): entry["strategies"]
            for entry in (mcp_strategies or {}).get("by_tool", [])
        }
        none_shown = False
        for row in by_tool:
            saved_pct = float(row["saved_ratio"]) * 100
            # Truncate first, then escape: the slice keeps its existing
            # meaning (28 characters of the recorded name) and an escaped
            # cell overflows like an over-long one, rather than being cut
            # mid-escape into an ambiguous ``\u00`` (#755). 14 for the server
            # so the longest hook label (``builtin:claude``) shows whole.
            click.echo(
                f"  {_disp(str(row['server'])[:14]):<14} {_disp(str(row['tool'])[:28]):<28} "
                f"{row['calls']:>6} {row['original_chars']:>10,} "
                f"{row['compressed_chars']:>10,} {saved_pct:>6.1f}%"
            )
            # Judged as printed: cleaning alone can take a character off each
            # call, and a row that reads 0.0% needs its reason all the same.
            recorded = strategies.get((row["server"], row["tool"]))
            if recorded and float(f"{saved_pct:.1f}") <= 0:
                click.echo(_strategy_line(recorded, all_time=rollup is not None))
                none_shown = none_shown or any(e["strategy"] == "none" for e in recorded)
        if none_shown:
            click.echo(
                "  strategy `none`: compression was skipped, because the tool is set to none, the\n"
                "    response was within its token budget, or auto chose none. The label does not\n"
                "    say which."
            )


def _render_cache_block(summary: dict[str, Any], *, collecting: bool) -> None:
    """Response-cache counts from :func:`read_cache_summary` (#1329)."""
    click.echo(_hdr("Proxy / Cache"))
    click.echo("=" * 30)
    if summary.get("error"):
        click.echo(f"  {_warn('unreadable')}: {_disp(str(summary['error']))}")
        return
    if not collecting:
        click.echo(
            "  Not collecting (proxy.enabled, proxy.cache.enabled or proxy.metrics.enabled "
            "is false)."
        )
    if not summary.get("available"):
        click.echo("  No cache lookups recorded yet.")
        return
    hits, misses = int(summary.get("hits") or 0), int(summary.get("misses") or 0)
    unstorable = int(summary.get("unstorable") or 0)
    if hits or misses or unstorable:
        click.echo(f"  lookups: {hits:,} hits, {misses:,} misses ({unstorable:,} unstorable)")
        rate = summary.get("storable_hit_rate")
        if rate is not None:
            click.echo(f"  hit rate: {float(rate) * 100:.1f}% of storable lookups")
        else:
            click.echo("  hit rate: n/a (no storable lookups)")
        click.echo(f"  served from cache: {int(summary.get('hit_chars') or 0):,} chars")
        if surfacing_line := _surfacing_added_line(
            summary.get("surfacing"), "    ", "hit", unit="hits"
        ):
            click.echo(surfacing_line)
    else:
        click.echo("  No cache lookups recorded yet.")
    since = "an unknown start"
    installed_at = summary.get("installed_at")
    if installed_at is not None:
        try:
            since = datetime.fromtimestamp(float(installed_at), tz=UTC).strftime("%Y-%m-%d UTC")
        except (OverflowError, OSError, ValueError):
            pass
    click.echo(
        f"  Coverage: since {since}, from STM processes that persist cache counts;\n"
        "    each tries to write them with its next metrics row, every 30 s while some\n"
        "    are waiting, and at MCP server stop."
    )


def _progressive_coverage_lines(rollup: dict[str, Any]) -> list[str]:
    """Coverage lines for the ``rollup`` of an all-time progressive summary.

    Not :func:`_all_time_coverage_lines`: the units differ (reads purged, not
    rows trimmed). Both boundaries are when the history became complete, which
    after a repair of a damaged rollup is later than the installation.
    """
    earliest = rollup.get("earliest_created_at")
    if earliest is not None:
        since = _utc_text(float(earliest), "%Y-%m-%d")
        lines = [f"  Window: all time — retained rows plus the rollup, since {since} UTC."]
    else:
        lines = ["  Window: all time — retained rows plus the rollup."]
    incomplete = rollup.get("incomplete_before")
    if incomplete is not None:
        when = _utc_text(float(incomplete), "%Y-%m-%d %H:%M")
        lost = rollup.get("lost_before_install")
        if isinstance(lost, int):
            lines.append(
                f"  Incomplete before {when} UTC: {lost:,} reads were purged before the\n"
                "    rollup was installed, so reads recorded before then may be missing."
            )
        else:
            lines.append(
                f"  Possibly incomplete before {when} UTC: an unknown number of reads\n"
                "    recorded before then may be missing."
            )
    return lines


def _render_progressive_block(
    summary: dict[str, Any], *, collecting: bool, retention_days: int
) -> None:
    """Progressive-delivery volume from :func:`read_progressive_summary`."""
    raw_rollup = summary.get("rollup")
    rollup: dict[str, Any] | None = raw_rollup if isinstance(raw_rollup, dict) else None
    click.echo(
        _hdr("Progressive delivery" if rollup is None else "Progressive delivery (all time)")
    )
    click.echo("=" * 30)
    if summary.get("error"):
        click.echo(f"  {_warn('unreadable')}: {_disp(str(summary['error']))}")
        return
    if not collecting:
        click.echo("  Collection disabled (proxy.progressive_reads.enabled = false).")
    if rollup is not None and not rollup.get("installed"):
        click.echo(
            "  All-time totals unavailable: this feedback DB has no usable progressive rollup\n"
            "    (none yet, or part of it is missing or damaged). It is installed or repaired\n"
            "    the next time the MCP server of this STM version starts with progressive-read\n"
            "    collection enabled; reads purged without a working rollup are not\n"
            "    recoverable. Without --all-time this command reports the retained rows."
        )
        return
    if not summary.get("available") or not summary.get("total_responses"):
        click.echo("  No progressive responses recorded yet.")
        if rollup is not None and summary.get("available"):
            for line in _progressive_coverage_lines(rollup):
                click.echo(line)
        return
    produced = int(summary["produced_chars"])
    delivered = int(summary["delivered_chars"])
    pct = float(summary["delivered_ratio"]) * 100
    click.echo(
        f"  responses: {summary['total_responses']}  "
        f"(with follow-up reads: {summary['follow_up_responses']}; "
        f"reads recorded: {summary['total_reads']})"
    )
    click.echo(f"  chars: {produced:,} produced -> {delivered:,} delivered ({pct:.1f}%)")
    click.echo(
        "  Delivered counts every recorded read, so rereads count again.\n"
        "  It measures payload sent to the agent, not tokens."
    )
    if summary.get("unclassified_reads"):
        click.echo(
            f"  {summary['unclassified_reads']} reads predate initial/follow-up "
            "classification; they are included in both totals."
        )
    oldest = summary.get("oldest_at")
    if rollup is not None:
        for line in _progressive_coverage_lines(rollup):
            click.echo(line)
    elif oldest is not None:
        since = datetime.fromtimestamp(float(oldest), tz=UTC).strftime("%Y-%m-%d")
        window = (
            f"rows older than {retention_days} days are purged when the server\n"
            "    starts with collection enabled (proxy.progressive_reads.retention_days)"
            if retention_days > 0
            else "no age purge\n    (proxy.progressive_reads.retention_days = 0)"
        )
        click.echo(f"  Window: since {since} UTC; {window}.")


def _opportunity_lines(summary: dict[str, Any]) -> list[str]:
    """``opportunities`` lines for a :func:`read_surfacing_summary` dict.

    Calls that entered surfacing, surfaced or not, by how they ended. Empty
    when the DB has no opportunity log or no rows in it.
    """
    total = summary.get("opportunities_total") or 0
    if not total:
        return []
    decisions = summary.get("opportunity_decisions") or {}
    ranked = sorted(decisions.items(), key=lambda kv: (-kv[1], kv[0]))
    return [
        f"  opportunities: {total}",
        "    by decision: " + ", ".join(f"{k} {v}" for k, v in ranked),
    ]


def _surfacing_coverage_lines(rollup: dict[str, Any]) -> list[str]:
    """Coverage lines for the ``rollup`` of an all-time surfacing summary (#1650).

    The loss is never a count here: surfacing ids are not AUTOINCREMENT, so it
    is either known to be zero or unknown. The boundary is when the history
    became complete — the installation, or a later repair of a damaged rollup.
    """
    earliest = rollup.get("earliest_created_at")
    if earliest is not None:
        since = _utc_text(float(earliest), "%Y-%m-%d")
        lines = [
            "  Window: all time — retained rows plus the rollup; "
            f"earliest surfaced event {since} UTC."
        ]
    else:
        lines = ["  Window: all time — retained rows plus the rollup."]
    incomplete = rollup.get("incomplete_before")
    if incomplete is not None:
        when = _utc_text(float(incomplete), "%Y-%m-%d %H:%M")
        lines.append(
            f"  Possibly incomplete before {when} UTC: an unknown number of surfacing\n"
            "    rows recorded before then may be missing."
        )
    return lines


def _render_surfacing_block(summary: dict[str, Any]) -> None:
    raw_rollup = summary.get("rollup")
    rollup: dict[str, Any] | None = raw_rollup if isinstance(raw_rollup, dict) else None
    click.echo(_hdr("Surfacing" if rollup is None else "Surfacing (all time)"))
    click.echo("=" * 30)
    if not summary.get("available"):
        click.echo("  No surfacing events recorded yet.")
        return
    if rollup is not None and not rollup.get("installed"):
        click.echo(
            "  All-time totals unavailable: this feedback DB has no usable surfacing rollup\n"
            "    (none yet, or part of it is missing or damaged). It is installed or repaired\n"
            "    the next time the MCP server or daemon of this STM version opens it to persist\n"
            "    surfacing data; rows purged without a working rollup are not recoverable.\n"
            "    Without --all-time this command reports the retained rows."
        )
    else:
        click.echo(
            f"  surfaced events: {summary['events_total']}  "
            f"(distinct tools: {summary['distinct_tools']})"
        )
        withheld = summary.get("withheld_total") or 0
        if withheld:
            click.echo(f"  withheld (holdout): {withheld}  (not counted as surfaced)")
        for line in _opportunity_lines(summary):
            click.echo(line)
        click.echo(f"  feedback ratings: {summary['total_feedback']}")
        for rating, count in sorted((summary.get("rating_distribution") or {}).items()):
            click.echo(f"    {rating:<20} {count}")
        if rollup is not None:
            for line in _surfacing_coverage_lines(rollup):
                click.echo(line)
    faults = summary.get("faults") or {}
    if faults:
        window_days = summary.get("faults_window_days")
        click.echo(f"  pipeline faults (last {window_days} UTC days):")
        for kind, count in sorted(faults.items()):
            click.echo(f"    {kind:<20} {count}")
        last_at = summary.get("faults_last_at")
        if isinstance(last_at, (int, float)):
            last_str = datetime.fromtimestamp(last_at).strftime("%Y-%m-%d %H:%M")
            click.echo(f"    last fault: {last_str}")
        # Warn only while an episode is still open: a kind whose newest fault
        # predates its newest recovery describes breakage a later surfacing
        # already disproved (#869). A DB written before the recovery column
        # existed cannot tell them apart, so it keeps today's unconditional
        # warning rather than silently claiming everything recovered.
        active_faults = summary.get("active_faults") or {}
        if active_faults or not summary.get("faults_recovery_supported", True):
            click.echo(
                "  "
                + _warn(
                    "surfacing has been skipping on degraded-LTM faults — "
                    "see stm-daemon.log / server stderr; timeouts usually mean the "
                    "LTM answers slower than surfacing.timeout_seconds"
                )
            )
        else:
            click.echo(
                "    all listed fault episodes recovered — surfacing has since "
                "completed a successful LTM round trip"
            )
    diagnostics = summary.get("diagnostics") or {}
    if diagnostics:
        window_days = summary.get("diagnostics_window_days")
        click.echo(f"  score-scale diagnostics (last {window_days} UTC days):")
        for kind, count in sorted(diagnostics.items()):
            click.echo(f"    {kind:<28} {count}")
        last_at = summary.get("diagnostics_last_at")
        if isinstance(last_at, (int, float)):
            last_str = datetime.fromtimestamp(last_at).strftime("%Y-%m-%d %H:%M")
            click.echo(f"    last diagnostic: {last_str}")
        click.echo(
            "  "
            + _warn(
                "LTM candidates repeatedly stayed below active min_score — "
                "the LTM may be single-leg/BM25-only, the legs may be "
                "returning disjoint candidates, or min_score may be "
                "intentionally high; check embedding extras and LTM logs. "
                "STM did not lower the threshold"
            )
        )


@cli.command()
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--tool", "tool_filter", default=None, help="Filter to one upstream tool name.")
@click.option(
    "--source",
    "source_filter",
    type=click.Choice(["mcp", "hook"]),
    default=None,
    help="Filter compression rows by provenance: 'mcp' (proxied upstream tools) "
    "or 'hook' (native built-in tools recorded by 'mms hook'). 'hook' also omits the "
    "cache block, since only proxied tools are cached.",
)
@click.option(
    "--all-time",
    "all_time",
    is_flag=True,
    help="Report compression over all rows ever recorded since the daily rollup was "
    "installed (retained rows plus rolled-up trimmed rows), instead of retained rows only. "
    "The hook status counts include trimmed rows only while the status rollup's triggers "
    "are this version's, its table has the columns the read uses, and its counts match the "
    "daily rollup for every day, server and tool; otherwise they cover retained rows only. "
    "Progressive delivery and surfacing likewise count "
    "purged rows since their rollups were installed; surfacing faults keep their 7-day window. "
    "The lines on what surfacing added to hook calls and to MCP calls count trimmed rows while "
    "the rollup of each agrees with the daily one, and are left out otherwise.",
)
@click.option(
    "--week", is_flag=True, help="Summarize recorded tool use over seven UTC dates including today."
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def stats(
    config_path: str | None,
    *,
    tool_filter: str | None = None,
    source_filter: str | None = None,
    all_time: bool = False,
    week: bool = False,
    as_json: bool = False,
) -> None:
    """Show proxy compression and surfacing stats from the persistent stores.

    Reads ``proxy_metrics.db`` and ``stm_feedback.db`` read-only (it never
    creates or migrates them) and reports totals over the rows still retained
    (trimmed per source at the ``proxy.metrics.max_history`` of the process that
    trims, ``retention_days`` for progressive reads and surfacing), not all-time
    totals. ``--all-time`` switches
    the compression section to the never-pruned daily rollup plus retained rows
    (#1316), and the progressive section to its per-response rollup plus retained
    rows (#1328), and the surfacing counts to theirs (#1650). The cache block
    reads ``proxy_cache_daily``, which is never pruned and covers everything
    written since it was created (#1329). The live MCP server keeps additional
    in-memory counters that a separate CLI process cannot see, so the numbers
    here reflect only what has been written to disk. An explicit
    ``--config`` also steers the STMConfig-backed feedback-DB location (#839).
    """
    from memtomem_stm.config import STMConfig, load_env_stm_config, stm_config_for_cli
    from memtomem_stm.proxy.config import (
        ProxyConfig,
        _rejected_env_error,
        collect_proxy_env_overrides,
    )
    from memtomem_stm.proxy.metrics_store import (
        read_cache_summary,
        read_compression_all_time,
        read_compression_summary,
    )
    from memtomem_stm.proxy.progressive_reads_store import read_progressive_summary
    from memtomem_stm.surfacing.feedback_store import read_surfacing_summary

    # Refuse before the stores are touched or anything is printed. The summary
    # readers treat an unencodable filter as "matched nothing but the DB is
    # fine", which reads as a real all-time zero here rather than as a rejected
    # input; the human form then crashed encoding the filter echo below, so the
    # two output modes disagreed about the same argv. ``--source`` needs no such
    # guard: it is a ``click.Choice``. ``!r`` renders the code unit as ASCII
    # ``\udcff`` — echoing it raw is the crash this is refusing (mirrors the
    # ``add`` name guard). Reachable from plain argv: on POSIX a byte that is
    # not valid UTF-8 decodes with ``surrogateescape``.
    if tool_filter is not None and has_lone_surrogate(tool_filter):
        raise click.UsageError(f"--tool {tool_filter!r} is not valid UTF-8.")

    if week and all_time:
        raise click.UsageError("Choose either --week or --all-time.")

    # One collection for the path and the load: each one logs its own warning
    # for a rejected bare block, which is this command's diagnostic for it.
    overlay = collect_proxy_env_overrides()
    config_path = resolve_cli_config_path(config_path, overlay=overlay).path
    path = Path(config_path)
    resolved, present, reading_error = _cli_config_reading(path)

    # Resolve config + DB paths exactly as the server does (server.app_lifespan):
    # JSON file loaded unconditionally with env vars deep-merged on top, so a
    # file-level ``metrics.db_path`` points ``mms stats`` at the same
    # ``proxy_metrics.db`` the server writes to even when the proxy is enabled
    # via ``MEMTOMEM_STM_PROXY__ENABLED``. (The server used to skip the file
    # in env-enabled mode and this command mirrored the bypass; both honor the
    # file now.) ``STMConfig`` still supplies the surfacing feedback path,
    # built against an explicit ``--config`` so its completion source reads
    # the same file as the load below (#839).
    try:
        stm_config: STMConfig | None = stm_config_for_cli(_explicit_config_path(config_path))
    except Exception:
        stm_config = None

    loaded = ProxyConfig.load_from_file(path, env_overrides=overlay, missing_ok=False)
    if _rejected_env_error(overlay) is not None:
        # The server refuses to start under this environment, whatever the
        # file holds, so no file state describes it (#1596). The numbers below
        # still come from the stores the branches below would pick.
        config_status = "env_rejected"
        if loaded is not None:
            proxy_cfg = loaded
        else:
            proxy_cfg = stm_config.proxy if stm_config is not None else ProxyConfig()
    elif loaded is not None:
        # The loader can read a file whose spelling the CLI could not resolve
        # (``resolve()`` failing after ``stat()`` succeeded); every other
        # command stops on that path (#1654), so it is not ``ok`` here either.
        # The loaded config still locates the DBs, as the server would.
        config_status = "ok" if reading_error is None else "invalid"
        proxy_cfg = loaded
    elif not present and reading_error is None:
        # Missing file: mirror the server, which keeps STMConfig()'s
        # pydantic-settings parse — it handles JSON-encoded complex env
        # values (e.g. UPSTREAM_SERVERS) that the raw-string overlay can't.
        # (``missing_ok=False`` already folded "missing" into ``None``;
        # ``present`` here only picks the status label and fallback source.)
        config_status = "missing"
        proxy_cfg = stm_config.proxy if stm_config is not None else ProxyConfig()
    else:
        # Parse/validation error: the server then keeps the config pydantic-
        # settings built from the environment (server.app_lifespan's no-swap
        # branch), so locate the DBs from that same config — a defaults-only
        # fallback would read a different DB whenever an env var moves one.
        # A path the OS cannot examine lands here too (#1654), as a file that
        # exists but cannot be read always has: the server keeps that config.
        config_status = "invalid"
        proxy_cfg = stm_config.proxy if stm_config is not None else ProxyConfig()

    if week:
        from memtomem_stm.cli.weekly_stats import show_week

        show_week(proxy_cfg, tool_filter, source_filter, config_status, as_json)
        return

    # The feedback path comes from the environment alone (the file only
    # completes upstream servers), so a build that failed on the proxy
    # variables — a rejected bare block among them — still has a surfacing
    # subtree to read: rebuild it without them rather than count the default
    # database (#1637). ``stm_config`` stays ``None``, so the proxy fallbacks
    # above keep their defaults; ``--week`` returned before this point.
    if stm_config is not None:
        feedback_path = stm_config.surfacing.feedback_db_path
    else:
        try:
            feedback_path = load_env_stm_config().config.surfacing.feedback_db_path
        except Exception:
            feedback_path = Path("~/.memtomem/stm_feedback.db")

    read_compression = read_compression_all_time if all_time else read_compression_summary
    compression = read_compression(
        proxy_cfg.metrics.db_path,
        tool=tool_filter,
        source=source_filter,
        # Also unfiltered: a lone host's status line hangs under this total,
        # so it has to come from the same snapshot.
        with_hook_status=source_filter in (None, "hook"),
        # From this read alone: the per-tool table is printed from it.
        with_mcp_strategies=True,
    )
    # ``--source`` scopes the compression rows only; unset, report each source
    # beside the aggregate so one high-volume source cannot hide another's ratio.
    compression_by_source = (
        {
            src: read_compression(
                proxy_cfg.metrics.db_path,
                tool=tool_filter,
                source=src,
                with_hook_status=src == "hook",
            )
            for src in ("mcp", "hook")
        }
        if source_filter is None
        else None
    )
    # The hook summary to split by host: its own line when every source is
    # reported, the whole block under ``--source hook``, nothing under ``mcp``.
    # The status groups were read in the same snapshot as that summary; they
    # leave it here so ``--json`` reports them once, under ``hook_status``.
    hook_summary = (
        compression_by_source["hook"]
        if compression_by_source is not None
        else compression
        if source_filter == "hook"
        else None
    )
    hook_by_host = _hook_by_host(hook_summary)
    status_rows: Any = hook_summary.pop("hook_status", None) if hook_summary else None
    hook_status = _hook_status(status_rows)
    total_rows: Any = compression.pop("hook_status", None)
    strategy_rows: Any = compression.pop("mcp_strategies", None)
    mcp_strategies = _mcp_strategies(strategy_rows)
    total_hook_status = hook_status if compression is hook_summary else _hook_status(total_rows)
    # Only proxied tools are cached, so ``--source hook`` has no cache block.
    cache = (
        read_cache_summary(proxy_cfg.metrics.db_path, tool=tool_filter)
        if source_filter != "hook"
        else None
    )
    progressive = read_progressive_summary(
        proxy_cfg.progressive_reads.db_path, tool=tool_filter, all_time=all_time
    )
    surfacing = read_surfacing_summary(feedback_path, tool=tool_filter, all_time=all_time)

    # These numbers come only from the on-disk stores; the live MCP server
    # keeps additional in-memory-only counters (latency, reconnects, cache counts
    # not yet written, …) that a separate CLI process cannot see. Name the
    # source and point at the live tool so a user comparing the two doesn't
    # read the gap as a bug. Wording is generic (not the default filenames)
    # because metrics.db_path and surfacing.feedback_db_path are both
    # configurable.
    data_source = (
        "on-disk stores only (metrics DB + surfacing-feedback DB; each proxy tries to "
        "write its pending cache counts with its next metrics write, every 30 s, and "
        "during an orderly MCP server stop); "
        "live in-memory counters via the stm_admin MCP tool (action proxy_stats)"
    )

    if as_json:
        payload = {
            "config_path": str(resolved),
            "config_status": config_status,
            "enabled": proxy_cfg.enabled,
            "servers": len(proxy_cfg.upstream_servers),
            "tool_filter": tool_filter,
            "source_filter": source_filter,
            "data_source": data_source,
            "compression_scope": "all_time" if all_time else "retained",
            "compression": compression,
            "compression_by_source": compression_by_source,
            "hook_by_host": hook_by_host,
            "hook_status": hook_status,
            "mcp_strategies": mcp_strategies,
            "cache": cache,
            "progressive_scope": progressive["scope"],
            "progressive": progressive,
            "surfacing_scope": surfacing["scope"],
            "surfacing": surfacing,
        }
        # A recorded label holds an arrow (``none→metadata_bypass``). It is
        # written as its JSON escape on a UTF-8 stdout too, where the rest of
        # the document stays readable; on any other stdout the whole document
        # is ASCII already and this changes nothing. The arrow can only sit
        # inside a string: everything ``dumps`` adds is ASCII.
        text = _stdout_json(payload, indent=2)
        click.echo(text.replace("→", "\\u2192"))
        return

    click.echo(f"Config : {resolved} ({config_status})")
    click.echo(f"Enabled: {'yes' if proxy_cfg.enabled else 'no'}")
    click.echo(f"Servers: {len(proxy_cfg.upstream_servers)}")
    if tool_filter:
        click.echo(f"Filter : tool={tool_filter}")
    if source_filter:
        click.echo(f"Source : {source_filter}")
    click.echo(f"Data   : {data_source}")
    click.echo("")
    _render_compression_block(
        compression,
        compression_by_source,
        max_history=proxy_cfg.metrics.max_history,
        hook_by_host=hook_by_host,
        hook_status=hook_status,
        total_hook_status=total_hook_status,
        mcp_strategies=mcp_strategies,
    )
    if cache is not None:
        click.echo("")
        _render_cache_block(
            cache,
            collecting=proxy_cfg.enabled and proxy_cfg.cache.enabled and proxy_cfg.metrics.enabled,
        )
    click.echo("")
    _render_progressive_block(
        progressive,
        collecting=proxy_cfg.progressive_reads.enabled,
        retention_days=proxy_cfg.progressive_reads.retention_days,
    )
    click.echo("")
    _render_surfacing_block(surfacing)


ADD_EPILOG = """Examples:

Writes the proxy config: --config, else the environment (such as
MEMTOMEM_STM_PROXY__CONFIG_PATH), else ~/.memtomem/stm_proxy.json.
mms import --apply writes ~/.mms/registry.toml instead.

\b
  mms add fetch --command uvx --args mcp-server-fetch --prefix fetch
  mms add time --command uvx --args mcp-server-time --prefix time --validate
  mms add api --transport streamable_http --url https://host/mcp --prefix api
  mms add --import
  mms add --import --all --json
  mms list
"""


@cli.command(epilog=ADD_EPILOG)
@click.argument("name", required=False)
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--command", "command", default="", help="Executable command (stdio).")
@click.option("--args", "args_str", default="", help="Space-separated arguments.")
@click.option(
    "--prefix",
    default="",
    help="Tool namespace (e.g. 'fs' -> tools appear as fs__read_file). "
    "Required unless --from-clients is used.",
)
@click.option(
    "--transport",
    type=click.Choice(["stdio", "sse", "streamable_http"]),
    default="stdio",
    show_default=True,
    help="stdio for local processes, sse/streamable_http for remote.",
)
@click.option("--url", default="", help="Endpoint URL (SSE / HTTP).")
@click.option("--env", "env_pairs", multiple=True, metavar="KEY=VALUE")
@click.option(
    "--header",
    "header_pairs",
    multiple=True,
    metavar="KEY=VALUE",
    help="HTTP header for sse/streamable_http transports (repeatable). "
    "Values are stored in plaintext in the config file (0600 perms).",
)
@click.option(
    "--compression",
    type=click.Choice(["auto", "none", "truncate", "selective", "hybrid"]),
    default="auto",
    show_default=True,
    help="'auto' picks strategy per response by content type.",
)
@click.option(
    "--max-chars",
    "max_result_chars",
    type=click.IntRange(min=1),
    default=None,
    help="Per-server character budget. Omitted by default so the server inherits "
    "the model-aware global budget (default_max_result_chars); pass a value to pin one.",
)
@click.option(
    "--validate",
    is_flag=True,
    default=False,
    help="Probe the server (MCP initialize + list-tools) before saving; abort on failure.",
)
@click.option(
    "--save-unverified",
    is_flag=True,
    help="With --from-clients --validate, save the entire import even if one or more "
    "connection probes fail. Without this acknowledgement, validation is all-or-nothing.",
)
@click.option(
    "--timeout",
    "validate_timeout",
    type=click.IntRange(min=1),
    default=10,
    show_default=True,
    help="Connection timeout (seconds) when --validate is set.",
)
@click.option(
    "--from-clients",
    "--import",
    "from_clients",
    is_flag=True,
    default=False,
    help="Import additional servers interactively from existing MCP clients "
    "(Claude Desktop / Code, Cursor, project .mcp.json / .cursor/mcp.json). "
    "Reuses init's discovery + TUI flow. Skips candidates already registered "
    "in this config. "
    "Incompatible with NAME / --prefix / --command / --args / --url / --env "
    "/ --header / --transport / --compression / --max-chars.",
)
@click.option(
    "--all",
    "select_all",
    is_flag=True,
    default=False,
    help="With --from-clients/--import: import every newly discovered server "
    "without prompting, assigning each a suggested prefix. Non-interactive "
    "even on a TTY. Mutually exclusive with --select.",
)
@click.option(
    "--select",
    "select_names",
    multiple=True,
    metavar="NAME[,NAME...]",
    help="With --from-clients/--import: import only the named discovered "
    "servers, without prompting. Repeatable and comma-separated. A name no "
    "client advertises is an error; one already registered here is skipped.",
)
@click.option(
    "--prune",
    "prune",
    is_flag=True,
    default=False,
    help="After a successful --from-clients/--import, remove the direct "
    "registrations from each source MCP client mms can write, so tools are "
    "only reachable via STM. A Cursor registration is reported with the "
    "manual edit instead. Default: interactive prompt on TTY, skip on "
    "non-TTY. Only valid with --from-clients/--import.",
)
@click.option(
    "--allow-project-configs",
    is_flag=True,
    help="Acknowledge importing MCP entries from a project-local .mcp.json or .cursor/mcp.json.",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
@with_config_write_lock(json_envelope=True)
def add(
    name: str | None,
    config_path: str | None,
    command: str,
    args_str: str,
    prefix: str,
    transport: str,
    url: str,
    env_pairs: tuple[str, ...],
    header_pairs: tuple[str, ...],
    compression: str,
    max_result_chars: int | None,
    validate: bool,
    save_unverified: bool,
    validate_timeout: int,
    from_clients: bool,
    select_all: bool,
    select_names: tuple[str, ...],
    prune: bool,
    allow_project_configs: bool,
    as_json: bool = False,
) -> None:
    """Add an upstream MCP server to the proxy configuration."""
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)

    # ``--select a,b --select c`` and ``--select a --select b`` are the same
    # request: flatten both spellings into one ordered tuple.
    selected = tuple(n.strip() for value in select_names for n in value.split(",") if n.strip())
    if select_all and selected:
        raise click.UsageError("--all cannot be combined with --select.")
    if (select_all or selected) and not from_clients:
        raise click.UsageError("--all / --select require --from-clients/--import.")
    if save_unverified and not from_clients:
        raise click.UsageError("--save-unverified requires --from-clients/--import.")
    if save_unverified and not validate:
        raise click.UsageError("--save-unverified requires --validate.")

    if from_clients:
        noninteractive = select_all or bool(selected)
        if as_json and not noninteractive:
            # Without a selection flag the import path is an interactive TUI
            # flow, and a formatting flag must not turn prompts into
            # guesses — there is no document to serialize until the caller
            # says *what* to import.
            raise click.UsageError(
                "--json is not supported with --from-clients/--import without a "
                "non-interactive selection; pass --all or --select NAME[,NAME...]."
            )
        # Guard against mixing interactive-import with single-server manual
        # flags — silently ignoring them would be surprising. `--validate` /
        # `--timeout` / `--config` are shared with both paths and don't
        # conflict.
        # The import reads none of these, so the question is whether the input
        # was passed, not what value it holds: `--prefix ""` and
        # `--compression auto` next to `--import` are as unread as `--prefix fs`
        # and `--compression truncate`.
        # Click records a source only for a parsed command line: under
        # `ctx.invoke(add, ...)` there is none, and all ten count as passed.
        ctx = click.get_current_context()
        conflicts = [
            label
            for param, label in (
                ("name", "NAME"),
                ("prefix", "--prefix"),
                ("command", "--command"),
                ("args_str", "--args"),
                ("url", "--url"),
                ("env_pairs", "--env"),
                ("header_pairs", "--header"),
                ("transport", "--transport"),
                ("compression", "--compression"),
                ("max_result_chars", "--max-chars"),
            )
            if ctx.get_parameter_source(param) is not ParameterSource.DEFAULT
        ]
        if conflicts:
            raise click.UsageError(
                f"--from-clients cannot be combined with: {', '.join(conflicts)}."
            )
        _add_from_clients(
            path,
            validate=validate,
            validate_timeout=validate_timeout,
            prune=prune,
            select_all=select_all,
            select_names=selected,
            allow_project_configs=allow_project_configs,
            save_unverified=save_unverified,
            as_json=as_json,
        )
        return

    if allow_project_configs:
        raise click.UsageError("--allow-project-configs requires --from-clients/--import.")

    if prune:
        # --prune only has semantics when we know which servers were just
        # imported from which sources. The manual path has neither, so the
        # flag would be a silent no-op — surface the mistake instead.
        raise click.UsageError("--prune requires --from-clients/--import.")

    # Manual single-server path — NAME and --prefix were previously click-
    # required. Relaxed to optional above so --from-clients can omit them;
    # re-enforce here so the manual path still has the same contract.
    if not name:
        raise click.UsageError("Missing argument 'NAME' (or pass --from-clients).")
    if not prefix:
        raise click.UsageError("Missing option '--prefix' (or pass --from-clients).")
    if has_lone_surrogate(name):
        # Reachable without a hand-edited config: on POSIX an argument holding
        # a byte that is not valid UTF-8 is decoded with ``surrogateescape``.
        # Writing it is safe now (#757) but the entry would be unusable — see
        # ``has_lone_surrogate`` — so refuse rather than persist a name that
        # only fails later, at the first proxied call.
        # ``!r`` renders the offending code unit as ASCII ``\udcff``; echoing
        # the name raw is the very crash this command is refusing to set up.
        click.echo(f"{_err('Error:')} server name {name!r} is not valid UTF-8.", err=True)
        if as_json:
            _json_fail("add", "invalid_name", f"server name {name!r} is not valid UTF-8", name=name)
        sys.exit(1)

    data = _load(path, json_action="add" if as_json else None)
    servers: dict[str, Any] = data.setdefault("upstream_servers", {})

    if name in servers:
        click.echo(
            f"{_err('Error:')} server '{_disp(name)}' already exists. Use `remove` first.",
            err=True,
        )
        if as_json:
            _json_fail("add", "already_exists", f"server '{name}' already exists", name=name)
        sys.exit(1)

    # VAL-1: prefix format validation
    format_error = prefixes.prefix_format_error(prefix)
    if format_error:
        click.echo(f"{_err('Error:')} {format_error}", err=True)
        if as_json:
            _json_fail("add", "invalid_prefix", f"invalid prefix '{prefix}'", name=name)
        sys.exit(1)

    # VAL-1b: prefix length vs the 64-char MCP tool name limit (#261). We
    # don't have the upstream tool inventory at ``add`` time, so this is a
    # sanity check on the prefix alone. The boot-time check in
    # ``ProxyManager._connect_server`` does per-tool enforcement once
    # ``tools/list`` is available.
    hard_limit = tool_name_budget.prefix_hard_limit()
    warn_at = tool_name_budget.prefix_warn_threshold()
    assumed_server = tool_name_budget.client_server_name()
    if len(prefix) > hard_limit:
        click.echo(
            f"{_err('Error:')} prefix '{prefix}' is {len(prefix)} chars; the "
            f"max for client server name '{assumed_server}' is {hard_limit}. "
            f"Even a 1-char upstream tool name would overflow the "
            f"{tool_name_budget.TOOL_NAME_LIMIT}-char MCP limit.",
            err=True,
        )
        click.echo(
            "  Fix one of:\n"
            "    • Use a shorter --prefix.\n"
            "    • Register STM as 'mms' in your MCP client config (saves "
            "9 chars), and export MMS_CLIENT_SERVER_NAME=mms so this check\n"
            "      loosens to match.",
            err=True,
        )
        if as_json:
            _json_fail(
                "add",
                "prefix_too_long",
                f"prefix '{prefix}' is {len(prefix)} chars; max is {hard_limit}",
                name=name,
            )
        sys.exit(1)
    # Non-abort warnings print to stderr in both modes AND land in the
    # --json ``warnings`` array — one message string so wording can't fork.
    warnings_json: list[str] = []
    if len(prefix) > warn_at:
        max_tool = tool_name_budget.TOOL_NAME_LIMIT - tool_name_budget.overhead() - len(prefix)
        warn_msg = (
            f"prefix '{prefix}' ({len(prefix)} chars) "
            f"leaves only {max_tool} chars for upstream tool names — longer "
            f"ones will be silently dropped by clients. Consider a shorter "
            f"--prefix, or register STM as 'mms' in your client config. "
            f"Proceeding."
        )
        click.echo(f"{_warn('Warning:')} {warn_msg}", err=True)
        warnings_json.append(warn_msg)

    # VAL-2: duplicate prefix — hard reject. The runtime pydantic validator
    # (``ProxyConfig._check_unique_upstream_prefixes``) refuses to load a
    # config with a shared prefix, so saving one here would strand the user
    # with a server that silently fails to start. Same shared detection as
    # the runtime (``proxy/prefixes.py``) so the two can't diverge.
    collisions = prefixes.prefix_collisions(
        {
            **{s: str(c.get("prefix", "")) for s, c in servers.items()},
            name: prefix,
        }
    )
    if collisions:
        click.echo(
            f"{_err('Error:')} {_disp(prefixes.format_collision_error(collisions))}. "
            "The proxy refuses to load configs with duplicate prefixes — "
            "pick a different --prefix.",
            err=True,
        )
        if as_json:
            _json_fail(
                "add",
                "duplicate_prefix",
                prefixes.format_collision_error(collisions),
                name=name,
            )
        sys.exit(1)

    # VAL-3/VAL-4: per-transport required field (shared with `mms doctor`);
    # the `--` prefix turns the config-flavored message into the option name.
    field_error = _transport_field_error(transport, command, url)
    if field_error:
        click.echo(f"{_err('Error:')} --{field_error}.", err=True)
        if as_json:
            code = "stdio_requires_command" if transport == "stdio" else "url_required"
            _json_fail("add", code, f"--{field_error}", name=name)
        sys.exit(1)

    # VAL-5: --header only applies to HTTP transports; a header on a stdio
    # entry would be silently ignored by the runtime.
    if transport == "stdio" and header_pairs:
        click.echo(
            f"{_err('Error:')} --header requires an HTTP transport (sse/streamable_http).",
            err=True,
        )
        if as_json:
            _json_fail(
                "add",
                "header_requires_http",
                "--header requires an HTTP transport (sse/streamable_http)",
                name=name,
            )
        sys.exit(1)

    entry: dict[str, Any] = {
        "prefix": prefix,
        "transport": transport,
        "compression": compression,
    }
    # Written only when --max-chars was actually passed: the field's presence is
    # what ``effective_max_result_chars`` reads to tell a stated budget from an
    # omitted one, so emitting the option's default would pin every generated
    # server at that literal instead of letting it inherit the model-aware
    # global (#1040).
    if max_result_chars is not None:
        entry["max_result_chars"] = max_result_chars
    if transport == "stdio":
        entry["command"] = command
        if args_str:
            try:
                entry["args"] = _split_args(args_str)
            except ValueError as exc:
                click.echo(f"{_err('Error:')} malformed --args: {exc}", err=True)
                if as_json:
                    _json_fail("add", "malformed_args", f"malformed --args: {exc}", name=name)
                sys.exit(1)
    else:
        entry["url"] = url

    if env_pairs:
        env_dict: dict[str, str] = {}
        for idx, pair in enumerate(env_pairs, start=1):
            # Never echo the raw argument in these diagnostics: a malformed
            # --env is likely a stray credential (`--env =tok`, or a bare
            # token missing KEY=), and both stderr and the --json error
            # payload are routinely piped to CI logs and transcripts. The
            # dangerous-key diagnostic below still names the KEY — keys are
            # not secret-bearing.
            if "=" not in pair:
                msg = (
                    f"--env #{idx} must be KEY=VALUE "
                    "(raw argument withheld: env values may be secrets)"
                )
                click.echo(f"{_err('Error:')} {msg}", err=True)
                if as_json:
                    _json_fail("add", "invalid_env", msg, name=name)
                sys.exit(1)
            k, v = pair.split("=", 1)
            if not k:
                msg = (
                    f"--env #{idx} key must be non-empty "
                    "(raw argument withheld: env values may be secrets)"
                )
                click.echo(f"{_err('Error:')} {msg}", err=True)
                if as_json:
                    _json_fail("add", "invalid_env", msg, name=name)
                sys.exit(1)
            if k.upper() in _DANGEROUS_ENV_KEYS:
                click.echo(
                    f"{_err('Error:')} --env key '{k}' is blocked for security reasons "
                    "(could enable code injection in spawned processes).",
                    err=True,
                )
                if as_json:
                    _json_fail(
                        "add",
                        "invalid_env",
                        f"--env key '{k}' is blocked for security reasons",
                        name=name,
                    )
                sys.exit(1)
            env_dict[k] = v
        entry["env"] = env_dict

    if header_pairs:
        headers_dict: dict[str, str] = {}
        for idx, pair in enumerate(header_pairs, start=1):
            # Unlike the --env diagnostics above, these NEVER echo the raw
            # argument: a malformed --header is likely a stray credential
            # (e.g. `--header =Bearer_tok`), and both stderr and the --json
            # error payload are routinely piped to CI logs and transcripts.
            if "=" not in pair:
                msg = (
                    f"--header #{idx} must be KEY=VALUE "
                    "(raw argument withheld: header values may be secrets)"
                )
                click.echo(f"{_err('Error:')} {msg}", err=True)
                if as_json:
                    _json_fail("add", "invalid_header", msg, name=name)
                sys.exit(1)
            k, v = pair.split("=", 1)
            if not k:
                msg = (
                    f"--header #{idx} key must be non-empty "
                    "(raw argument withheld: header values may be secrets)"
                )
                click.echo(f"{_err('Error:')} {msg}", err=True)
                if as_json:
                    _json_fail("add", "invalid_header", msg, name=name)
                sys.exit(1)
            # Deliberately NO _DANGEROUS_ENV_KEYS check here: that list guards
            # env injection into spawned processes; headers are sent over HTTP
            # and never touch a subprocess environment. A header literally
            # named "PATH" is legal.
            headers_dict[k] = v
        entry["headers"] = headers_dict

    # The name gate above is not enough: a `command` gets spawned, a `url`
    # dialled, `env` values handed to a child process, and each of those
    # encodes. Before #757 the write itself refused such an entry, so making
    # `_save` succeed is what let one reach disk — an entry that saves but
    # can never run. Gate the assembled entry at the one point that writes
    # it. The diagnostic names the field and never its value: env and header
    # values are routinely secrets and this text reaches CI logs.
    bad_field = unencodable_field(entry)
    if bad_field is not None:
        msg = f"{bad_field} is not valid UTF-8 (value withheld)"
        click.echo(f"{_err('Error:')} {msg}", err=True)
        if as_json:
            _json_fail("add", "invalid_entry", msg, name=name)
        sys.exit(1)

    # Before the probe, which can start the server: `_save` would refuse
    # this path, or a config it cannot serialize, only after it ran (#1716, #1887).
    _refuse_claude_config_path(path)
    servers[name] = entry
    _config_text(path, data)
    tools_reachable: int | None = None
    if validate:
        if not as_json:
            click.echo(f"Validating '{_disp(name)}' (timeout={validate_timeout}s)...")
        probe = asyncio.run(_probe_servers({name: entry}, validate_timeout))[name]
        if not probe.connected:
            msg = f"validation failed — {probe.error} (stage reached: {probe.stage.display()})"
            # ``msg`` is also the ``--json`` error text below, which a
            # consumer parses rather than displays — escape the printed
            # copy only (#755).
            click.echo(f"{_err('Error:')} {_disp(msg)}", err=True)
            if as_json:
                _json_fail("add", "validation_failed", msg, name=name)
            sys.exit(1)
        tools_reachable = probe.tools
        if not as_json:
            click.echo(
                f"{_ok('Validated:')} {probe.tools} tool(s) reachable{probe.nonconforming_note}."
            )

    _save(path, data)
    if as_json:
        _echo_json(
            {
                "action": "add",
                "ok": True,
                "config_path": str(path.expanduser().resolve()),
                "name": name,
                "prefix": prefix,
                # Redacted like `status`/`list` --json: env/header values are
                # secret-bearing and --json output is routinely piped to logs.
                "server": _redacted_servers_json({name: entry})[name],
                "validated": validate,
                "tools_reachable": tools_reachable,
                "warnings": warnings_json,
            }
        )
        return
    click.echo(f"{_ok('Added')} server '{_disp(name)}' (prefix={prefix})")


# ── init command ────────────────────────────────────────────────────────


def _prompt_prefix(default: str | None = None, taken: set[str] | None = None) -> str:
    """Prompt for a prefix until it passes the same rules as ``add --prefix``.

    ``taken`` holds prefixes already claimed (existing config entries plus
    earlier picks in the same run) — a colliding value re-prompts, because
    the runtime refuses to load configs with duplicate prefixes and the
    suggestion default alone can't stop a user-typed collision.
    """
    while True:
        value = click.prompt(
            "Tool prefix (letters/digits/underscores, e.g. 'fs')",
            type=str,
            default=default,
            show_default=default is not None,
        )
        if prefixes.prefix_format_error(value):
            click.echo(
                f"  {_warn('Invalid:')} must start with a letter, contain only letters/digits/"
                "underscores, and not contain '__'. Try again."
            )
            continue
        if taken and value in taken:
            click.echo(
                f"  {_warn('Invalid:')} prefix '{value}' is already used by another "
                "server. Pick a unique prefix."
            )
            continue
        return value


# ── discovery of already-registered MCP servers ─────────────────────────
#
# Reading external-client configs is best-effort: files may not exist, may be
# malformed, or may have shapes that don't translate (e.g. wrapper types we
# don't support). Discovery never raises — missing/bad sources just yield
# zero candidates and fall back to the manual prompt flow.


def _has_unreadable_type(raw: dict[str, Any]) -> bool:
    """Whether a host entry's ``type`` is truthy but not a string.

    Such an entry names no transport this module can read. A falsy ``type``
    (``0``, ``false``, ``[]``) is not one: it has always read as absent.
    """
    raw_type = raw.get("type")
    return bool(raw_type) and not isinstance(raw_type, str)


def _normalize_client_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Map a client-config MCP entry to an STM upstream-server entry.

    Returns ``None`` if the entry's shape isn't one we can import. STM-shape
    requires a concrete transport and either ``command`` (stdio) or ``url``
    (sse/streamable_http); ``prefix`` is intentionally left out so the caller
    can prompt for it.
    """
    # Client configs use `type: "http"|"sse"` (Claude Code) or omit it
    # entirely (stdio). Desktop config is stdio-only in practice. A truthy
    # ``type`` that is not a string is unimportable: it used to raise out of
    # the whole discovery scan (#1267). A falsy one (``0``, ``false``, ``[]``)
    # still reads as absent, as it always has — eject's drift check normalizes
    # ``origin.original`` saved from such an import, and ``None`` there would
    # drop the warning that STM-side edits are about to be lost.
    if _has_unreadable_type(raw):
        return None
    type_hint = (raw.get("type") or "").lower()
    command = raw.get("command")
    url = raw.get("url")

    if type_hint == "sse" and isinstance(url, str) and url:
        transport = "sse"
    elif type_hint in ("http", "streamable_http") and isinstance(url, str) and url:
        transport = "streamable_http"
    elif isinstance(command, str) and command:
        transport = "stdio"
    elif isinstance(url, str) and url:
        # url but no type → best guess; Claude Code sometimes omits `type`.
        transport = "streamable_http"
    else:
        return None

    # No ``max_result_chars``: an imported server states no budget of its own,
    # so it inherits the model-aware global (#1040).
    entry: dict[str, Any] = {
        "transport": transport,
        "compression": "auto",
    }
    if transport == "stdio":
        entry["command"] = command
        args = raw.get("args")
        if isinstance(args, list) and all(isinstance(a, str) for a in args):
            entry["args"] = list(args)
        env = raw.get("env")
        if isinstance(env, dict):
            safe_env = {
                str(k): str(v)
                for k, v in env.items()
                if isinstance(k, str) and k.upper() not in _DANGEROUS_ENV_KEYS
            }
            if safe_env:
                entry["env"] = safe_env
    else:
        entry["url"] = url
        headers = raw.get("headers")
        if isinstance(headers, dict):
            # Unlike env, no dangerous-key filter: headers go on HTTP
            # requests, not into a spawned process's environment.
            safe_headers = {str(k): str(v) for k, v in headers.items() if isinstance(k, str)}
            if safe_headers:
                entry["headers"] = safe_headers
    return entry


# One definition of the source-client locations the import flow can read,
# keeping three consumers in lockstep (#475): the discovery labels below,
# the removal hint (`_source_removal_hint`), and the prune writer
# (`_prune_from_source`). ``kind`` is the machine-readable identifier
# persisted in ``origin.source.kind`` (see ``UpstreamOrigin`` in
# ``proxy/config.py``); ``claude_scope`` is the ``claude mcp remove -s``
# scope for shell-out sources, ``None`` marking the sources handled by direct
# JSON edit or not written at all. ``managed`` says which of those two: an
# unmanaged source is discovered and reported but never written, so the
# removal hint, the prune writer and eject must refuse it rather than fall
# through to the one direct-edit writer that exists (Claude Desktop's), which
# would delete from the wrong file (#955). Labels are shared with
# ``mms/import_hosts.py``'s scanners — the two discovery paths name the same
# file the same way or the gate message describes neither.
@dataclass(frozen=True)
class _SourceSpec:
    label: str
    kind: str
    claude_scope: str | None
    is_repo_local: bool = False
    managed: bool = True
    is_checkout_scoped: bool = False


# ``is_repo_local`` and ``is_checkout_scoped`` look alike and are not the same
# question, so they are separate flags (#955 review 2). ``is_repo_local`` is a
# TRUST gate: "the checkout supplied this file, so adopting a command out of it
# needs --allow-project-configs". ``is_checkout_scoped`` is an IDENTITY fact:
# "the client launches this server from the checkout the config belongs to".
# ``claude-project`` splits them — its entries live in ``~/.claude.json``, which
# the checkout cannot write (not repo-local), yet they run in the project the
# slot is keyed by (checkout-scoped). Reading the trust gate as the identity
# fact left that source out of every checkout comparison while the docs said it
# was in.
_SOURCE_SPECS: tuple[_SourceSpec, ...] = (
    _SourceSpec(
        ".mcp.json (project)", "mcp-json", "project", is_repo_local=True, is_checkout_scoped=True
    ),
    _SourceSpec("Claude Code (user)", "claude-user", "user"),
    _SourceSpec("Claude Code (project)", "claude-project", "local", is_checkout_scoped=True),
    _SourceSpec("Claude Desktop", "claude-desktop", None),
    # Appended last so the labels above keep winning the first-wins dedupe
    # they have always won.
    _SourceSpec("Cursor (user)", "cursor-user", None, managed=False),
    _SourceSpec(
        "Cursor (project)",
        "cursor-project",
        None,
        is_repo_local=True,
        managed=False,
        is_checkout_scoped=True,
    ),
)
# Where an unmanaged source lives, for the removal hint. App-owned strings, so
# they need no display escaping; the project entry is relative on purpose —
# the hint is for the checkout the operator is standing in.
_UNMANAGED_SOURCE_FILES: dict[str, str] = {
    "cursor-user": "~/.cursor/mcp.json",
    "cursor-project": ".cursor/mcp.json in this checkout",
}
_SOURCE_BY_LABEL: dict[str, _SourceSpec] = {spec.label: spec for spec in _SOURCE_SPECS}
# The sources Claude Code keeps in its global config file, which
# ``claude_global_config`` locates the way Claude Code does (#1271).
_CLAUDE_GLOBAL_CONFIG_KINDS = frozenset({"claude-user", "claude-project"})


def _claude_config_gap_note(cwd: Path) -> str | None:
    """What discovery skipped in Claude Code's config for ``cwd``, and why (#1271).

    The whole file when STM cannot place or read it; the project entry alone
    when the file has projects but STM cannot tell which one Claude Code uses
    for ``cwd``. ``None`` when nothing was skipped — including a readable file
    with no projects, where no entry could hold a server whatever the key.
    """
    claude_read = read_claude_global_config()
    if claude_read.unread is not None:
        reason = CLAUDE_CONFIG_UNKNOWN_REASONS[claude_read.unread]
        return f"Claude Code user and project servers were not read: {reason}."
    projects = claude_read.data.get("projects") if claude_read.data else None
    if isinstance(projects, dict) and projects and claude_project_key(cwd) is None:
        return f"Claude Code project servers were not read: {_DISABLES_UNREAD_CAVEAT['no_key']}."
    return None


def _echo_claude_config_gap(cwd: Path, *, err: bool) -> None:
    """Say what discovery skipped in Claude Code's config, if anything."""
    note = _claude_config_gap_note(cwd)
    if note is not None:
        click.echo(f"{_warn('Note:')} {note}", err=err)


def _prune_targets(
    candidates: list[_DiscoveredCandidate],
    *,
    proxy_config: Path,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """Split ``(name, source)`` prune targets into writable and manual-only.

    One iteration feeds the human preview, confirm prompt, JSON plan, and
    standalone writer allowlist. Unmanaged sources such as Cursor stay visible
    to the operator but are never executed or counted as failures. Deduped on
    ``(name, source)`` because a candidate can name the same source twice.

    A managed row whose writer would edit the proxy config, or for which STM
    cannot tell, is manual too (#1715): the writer would refuse it, so a plan
    listing it would promise a removal that cannot happen. Such a row carries
    the step for it under ``"hint"``, taken from the same probe that held it,
    and is also returned in the third list (``aliased``). A managed row
    ``_prune_refusal`` refuses (Claude Code's config cannot be named) carries
    its step the same way, and is not in ``aliased``. Readers print that
    text rather than asking the filesystem again, so a host config retargeted
    after planning cannot turn it into "remove ``<name>``" for whatever entry
    the new file holds. ``writable`` rows stay ``{name, source}``.
    """
    writable: list[dict[str, str]] = []
    manual: list[dict[str, str]] = []
    aliased: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cand in candidates:
        for registration in cand.registrations:
            key = (cand.name, registration.source)
            if key in seen:
                continue
            seen.add(key)
            row = {"name": cand.name, "source": registration.source}
            if _prune_refusal(registration.spec, cand.name) is not None:
                if registration.spec.managed:
                    # Refused because Claude Code's config could not be named.
                    # The step is worded from that answer now: rendered later,
                    # a resolver that names the file again would print a
                    # `claude mcp remove` command for it. Not in ``aliased``:
                    # ``_prune_refusal`` did not pass this row.
                    row = {**row, "hint": _claude_config_unknown_hint(cand.name)}
                manual.append(row)
                continue
            hint = _prune_alias_hint(registration.spec, cand.name, proxy_config)
            if hint is None:
                writable.append(row)
            else:
                held = {**row, "hint": hint}
                manual.append(held)
                aliased.append(held)
    return writable, manual, aliased


def _conflict_rows(candidates: list[_DiscoveredCandidate]) -> list[dict[str, str]]:
    """``(name, source)`` rows for same-name entries that are another server.

    The counterpart to :func:`_prune_targets` for the third state discovery
    records (#981): a source claiming a name whose identity does not match the
    winner is neither a target nor a manual row — this run will not touch it,
    and there is no edit to recommend either, since the entry is not this
    server's registration at all.

    Deduped on ``(name, source)`` like the prune targets, and deliberately
    carrying nothing but those two fields: the rows go into ``--json``
    payloads, and a conflict's ``entry`` is another client's config.
    """
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cand in candidates:
        for conflict in cand.conflicts:
            key = (cand.name, conflict.source)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"name": cand.name, "source": conflict.source})
    return rows


_SOURCE_BY_KIND: dict[str, _SourceSpec] = {spec.kind: spec for spec in _SOURCE_SPECS}


# What a source record says about the checkout its servers run in. Three
# answers, not two: a checkout-less source states "anywhere", which
# :func:`_same_server` reads as a match, while a record that *should* name a
# checkout and cannot is not the same claim and must not be spent as one
# (#955 review 3).
_CHECKOUT_NONE = "none"
_CHECKOUT_UNKNOWN = "unknown"

# Where each checkout-scoped kind's recorded path sits relative to its
# checkout, and the anchor that proves the path is the one it claims to be.
# ``origin.source`` is user-editable and ``OriginSource.kind`` is deliberately
# an open string (``proxy/config.py``) so a config written by a newer CLI still
# validates — an anchor that does not match is a record this build cannot read,
# not a checkout.
_CHECKOUT_ANCHORS: dict[str, tuple[int, tuple[str, ...]]] = {
    "claude-project": (0, ()),
    "mcp-json": (1, (".mcp.json",)),
    "cursor-project": (2, ("mcp.json", ".cursor")),
}


def _checkout_of_source(source_ref: dict[str, Any] | None) -> tuple[str, str | None]:
    """What a ``{kind, path}`` source record says about its checkout.

    Returns ``(_CHECKOUT_NONE, None)`` for a source that runs wherever the
    client starts, ``(_CHECKOUT_UNKNOWN, None)`` for a record this build cannot
    resolve — an unrecognized kind, or a checkout-scoped one whose path is
    missing, relative, or not anchored where that kind anchors it — and
    ``(kind, checkout)`` otherwise. Each checkout-scoped kind anchors its path
    differently (``claude-project`` records the project directory itself,
    ``mcp-json`` the ``.mcp.json`` file, ``cursor-project`` the
    ``.cursor/mcp.json`` file), so the offset lives here once rather than at
    each comparison.
    """
    if not isinstance(source_ref, dict):
        return (_CHECKOUT_UNKNOWN, None)
    kind = str(source_ref.get("kind", ""))
    spec = _SOURCE_BY_KIND.get(kind)
    if spec is None:
        return (_CHECKOUT_UNKNOWN, None)
    if not spec.is_checkout_scoped:
        return (_CHECKOUT_NONE, None)
    path = source_ref.get("path")
    if not isinstance(path, str) or not path:
        return (_CHECKOUT_UNKNOWN, None)
    anchored = Path(path)
    if not anchored.is_absolute():
        # A relative anchor cannot name a checkout without a base this
        # function does not have, and resolving it against the process cwd
        # would invent one.
        return (_CHECKOUT_UNKNOWN, None)
    depth, expected = _CHECKOUT_ANCHORS[spec.kind]
    parts = anchored.parts[-len(expected) :] if expected else ()
    if tuple(reversed(parts)) != expected:
        return (_CHECKOUT_UNKNOWN, None)
    for _ in range(depth):
        anchored = anchored.parent
    return (kind, str(anchored))


def _candidate_identity_entry(cand: _DiscoveredCandidate, cwd: Path) -> dict[str, Any]:
    """The candidate's entry as identity should read it, cwd included.

    A host config has no ``cwd`` field, but a *checkout-scoped* source states
    one anyway: ``.mcp.json``, a Claude Code project slot and
    ``.cursor/mcp.json`` are all read out of the checkout the client launches
    them from. Leaving that implicit made a stdio ``cwd`` on the STM side match
    any same-command host row, so running ``mms prune`` from a second checkout
    could remove that checkout's unrelated entry (#955 review 2).

    A checkout-less source — a Claude Code user scope, Claude Desktop,
    ``~/.cursor/mcp.json`` — implies nothing, and its absent ``cwd`` stays the
    "unknown" that :func:`_same_server` treats as a match. That asymmetry is
    the point: those servers really do run from wherever the client starts.

    Never mutates the candidate. An explicit ``cwd`` always wins — the value
    materialized on a Cursor-project entry at discovery time already sits in
    ``entry``, so it is not recomputed here. ``cwd`` is the fallback anchor
    for a checkout-scoped source whose ``source_ref`` this build cannot
    resolve (a relative recorded path, or a kind it does not know): discovery
    only ever reads the checkout-scoped configs of the directory it was
    handed, so that directory is the anchor — unlike the registered side,
    where nothing stands in for an origin that cannot be read.
    """
    entry = cand.entry
    if entry.get("cwd") is not None or cand.transport != "stdio":
        return entry
    _kind, checkout = _checkout_of_source(cand.source_ref)
    if checkout is not None:
        return {**entry, "cwd": checkout}
    if not cand.spec.is_checkout_scoped:
        return entry
    return {**entry, "cwd": str(cwd.resolve())}


@dataclass(frozen=True)
class _DiscoveredSource:
    """One host config's server table, with everything the scan needs of it.

    ``src_path`` is *provenance* — recorded on the candidate's ``source_ref``
    and therefore only set for the kinds whose origin names a path — while
    ``path``/``slot`` are the *physical* location the table was read from,
    which every source has. The two are not interchangeable: two labels can
    share a location (running from ``$HOME`` makes ``~/.cursor/mcp.json`` both
    the Cursor user and the Cursor project source) and two locations can share
    a file (Claude Code's user scope and its per-project slot both live in
    ``~/.claude.json``), so a message that should be said once per entry keys
    on :attr:`locator` and not on the label (#984 codex R3/R4).
    """

    spec: _SourceSpec
    src_path: str | None
    path: str
    slot: tuple[str, ...]
    servers: dict[str, Any]

    @property
    def locator(self) -> tuple[str, ...]:
        """Where this table physically is: canonical file, then JSON slot.

        A tuple rather than a joined string — a path may contain any
        separator character one would pick, ``#`` included.
        """
        return (self.path, *self.slot)


@dataclass(frozen=True)
class _ConflictRecord:
    """A source claiming a discovered name for a **different** server (#981).

    Label, structured source and where the entry is stored, by construction;
    nothing of the entry itself. A conflict is never imported, backed up,
    pruned or ejected, so there is nothing to restore from — and the entry
    belongs to a server the operator is not acting on, whose command line,
    ``env`` and ``headers`` can carry their credentials. The house rule for
    those is eject's: name the field, never echo the value (#981 codex R1).
    Typing that as the absence of a ``raw`` field is what keeps the next
    reporting helper from reaching for one.
    """

    source: str
    source_ref: dict[str, Any]
    # ``_DiscoveredSource.locator`` of the table the entry was read from, so a
    # registration read from the same place can be told from another entry
    # (#1922). Empty when the record was not built by the scan.
    locator: tuple[str, ...] = ()


@dataclass(frozen=True)
class _DiscoveredCandidate:
    """One importable server found in a host config, with the scan's answers.

    Every fact a consumer needs about the host entry is established once, by
    the scan, and carried here — rather than each reader re-deriving it from
    ``raw`` plus a transport. Three consecutive defects came out of that
    re-derivation, each introduced by the fix for the previous one, and the
    last of them deleted host entries on the one path that matches by bare
    name (#984 codex R2/R3/R4). The required fields are the point: a candidate
    with no ``raw``, or an ``entry`` that cannot name its transport, is not a
    shape a reader has to have an opinion about.

    ``entry`` is an already-normalized STM upstream-server entry (sans
    prefix); ``raw`` is the **verbatim** host entry, because normalization is
    lossy and the original is what ``mms eject`` restores (#475).
    ``identity_unreadable`` names the connection blocks this entry states that
    identity cannot read — see :meth:`from_scan`. ``source_ref`` is the
    structured ``{kind, path?}`` record persisted as ``origin.source``; it
    stays a plain dict because that is the shape written to the config and
    compared against origin rows read back from it.

    ``duplicates`` holds the same server registered in later sources, each a
    record of its own, so provenance and the prune backup log can address
    every source; ``conflicts`` holds the same *name* naming another server.
    Both are tuples so a candidate cannot be edited after the scan decided —
    accumulation during the scan goes through :func:`dataclasses.replace`.

    Not hashable: ``eq`` is synthesized over fields that include dicts, so
    ``hash()`` raises. Nothing keys a set or dict on a candidate (the scan
    keys on the name), and equality is worth more here than hashing.
    """

    name: str
    spec: _SourceSpec
    entry: dict[str, Any]
    raw: dict[str, Any]
    identity_unreadable: tuple[str, ...]
    source_ref: dict[str, Any]
    duplicates: tuple[_DiscoveredCandidate, ...] = ()
    conflicts: tuple[_ConflictRecord, ...] = ()
    # Where the entry is stored: ``_DiscoveredSource.locator``. Two sources can
    # read one stored entry (#1922). Empty when not built by the scan.
    locator: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.raw, dict):
            raise ValueError(f"candidate {self.name!r}: raw must be the verbatim host entry")
        transport = self.entry.get("transport") if isinstance(self.entry, dict) else None
        if not isinstance(transport, str) or not transport:
            # Which connection block identity reads follows the transport, so
            # a candidate that cannot state one leaves every reader to pick a
            # default — and the reader that picked stdio read an HTTP entry's
            # broken ``headers`` as inert (#984 codex R3). Refused here
            # instead. ``""`` is refused with the absent case rather than
            # widened: an empty string names no transport either.
            #
            # An unrecognized *non-empty* string is a different answer and is
            # deliberately NOT refused — :func:`_identity_fields` widens
            # ``"bogus"`` to both blocks, which is the fail-closed reading
            # this record must not pre-empt, and a second transport table
            # beside :func:`_normalize_client_entry`'s is the drift it exists
            # to end. The empty-string branch of that widening stays live for
            # the registered operand, which reads a transport straight out of
            # a hand-editable ``stm_proxy.json``.
            raise ValueError(f"candidate {self.name!r}: entry must name a transport")

    @property
    def source(self) -> str:
        """Human label of the host config this candidate was read from."""
        return self.spec.label

    @property
    def is_repo_local(self) -> bool:
        """Whether the file came from the current checkout (the trust gate)."""
        return self.spec.is_repo_local

    @property
    def transport(self) -> str:
        """The normalized entry's transport. Always a non-empty string."""
        return str(self.entry["transport"])

    @property
    def duplicate_in(self) -> tuple[str, ...]:
        """Labels of the later sources registering this same server, in order."""
        return tuple(dup.source for dup in self.duplicates)

    @property
    def registrations(self) -> tuple[_DiscoveredCandidate, ...]:
        """Every source registering this server: the winner, then duplicates.

        The exact sequence the prune loop has always acted on (pinned by
        ``test_duplicate_in_sources_all_pruned``). Each element carries its
        own spec, ``source_ref`` and ``raw``, so the backup writer and the
        provenance matcher read one record rather than three parallel lists.
        """
        return (self, *self.duplicates)

    @classmethod
    def from_scan(
        cls,
        name: str,
        spec: _SourceSpec,
        *,
        raw: dict[str, Any],
        entry: dict[str, Any],
        source_ref: dict[str, Any],
        locator: tuple[str, ...] = (),
    ) -> _DiscoveredCandidate:
        """Build a candidate from one scanned host entry, deriving identity.

        The single place ``identity_unreadable`` is computed. It has to be
        asked of ``raw``, not of the normalized ``entry``:
        :func:`_normalize_client_entry` takes ``env`` / ``headers`` only when
        they are already mappings, so by the time identity sees a candidate a
        broken block is gone and the entry reads as one holding no env at all.
        Against an STM upstream that holds none either, identity then says
        "same server" and ``mms prune`` deletes the host entry — the erasure
        making the deletion look justified (#984).

        The transport comes from the normalized ``entry`` rather than from
        ``raw``: a host config states its transport as a ``type`` hint the
        normalizer resolves, and which of the two fields identity reads
        follows that resolution.

        ``raw`` is deep-copied here, so a scan can hand in the object it read
        out of the host file. Direct construction does not copy.
        """
        return cls(
            name=name,
            spec=spec,
            entry=entry,
            raw=copy.deepcopy(raw),
            identity_unreadable=_unreadable_identity_fields(raw, transport=entry["transport"]),
            source_ref=source_ref,
            locator=locator,
        )


def _canonical_path(path: Path) -> str:
    """Best-effort physical identity of a file, for comparing two locations.

    ``resolve()`` follows symlinks, so two client paths aliased to one config
    compare equal; it can still raise on an unreadable parent, and a location
    that cannot be canonicalized falls back to the path as given rather than
    dropping the source.
    """
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _identity_fields(transport: str | None) -> tuple[str, ...]:
    """Which connection blocks identity reads for this transport.

    ``env`` for stdio, ``headers`` for the HTTP transports — the split
    :func:`_server_signature` already makes. The other field is inert: a stdio
    ``headers`` and an HTTP ``env`` are carried by no signature and separate no
    pair of servers.

    A transport this build does not recognize — absent, empty, or a string
    naming none of the three — resolves to **both**, because which field is
    inert is exactly what is then unknown. Reading an unrecognized string as
    "not stdio, therefore HTTP" is how ``{"transport": "bogus"}`` came to have
    its ``env`` ignored while ``{"transport": ""}`` had its ``headers``
    ignored, on the one path whose caller deletes on a bare name match
    (codex R4).
    """
    if transport == "stdio":
        return ("env",)
    if transport in ("sse", "streamable_http"):
        return ("headers",)
    return ("env", "headers")


def _unreadable_identity_fields(
    cfg: dict[str, Any], *, transport: str | None = None
) -> tuple[str, ...]:
    """The blocks this entry states that identity cannot read, in order.

    Present, but not a mapping. ``transport`` is passed by callers holding a
    normalized entry; without it the config's own record is read, and either
    way an unrecognized one widens the question to both fields.
    """
    resolved = transport if transport is not None else cfg.get("transport", "stdio")
    return tuple(
        key
        for key in _identity_fields(resolved if isinstance(resolved, str) else None)
        if cfg.get(key) is not None and not isinstance(cfg.get(key), dict)
    )


def _identity_fields_unreadable(cfg: dict[str, Any], *, transport: str | None = None) -> bool:
    """Whether this entry's own connection block cannot be read.

    Present, but not a mapping. Split out from :func:`_stm_identity_entry`
    because the two reasons that function returns ``None`` are not
    interchangeable for every caller: an unreadable ``origin`` leaves the
    *checkout* unknown while ``env`` still separates servers, whereas an
    unreadable ``env`` leaves that field itself unknown. The import side
    tells them apart — see ``unresolved_signatures`` in
    :func:`_add_from_clients`. Shares its rule with the host side, where
    :meth:`_DiscoveredCandidate.from_scan` records the answer once, so one
    rule decides the shape on both operands (#984).

    Only the field this transport reads is asked. Refusing on the other one
    made the gate contradict the comparator it defends: ``_same_server``
    answers ``True`` for a stdio pair differing only in a stray ``headers``
    block, so an entry carrying one was declared incomparable while identity
    called it the same server — a prune that declines and an import that
    refuses, on a difference nothing else in the CLI reads (codex R2).
    ``transport`` is passed by callers holding a normalized entry; the
    registered side reads the field the config itself records.
    """
    return bool(_unreadable_identity_fields(cfg, transport=transport))


def _stm_identity_entry(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """The registered upstream as identity should read it, cwd included.

    Mirror of :func:`_candidate_identity_entry` for the other operand, and
    needed for the same rule to hold: inferring the checkout on the discovered
    side alone still left an entry imported from repo A's ``.mcp.json`` — which
    records its origin but persists no ``cwd`` — matching a same-name row found
    in repo B (#955 review 2).

    An explicit ``cwd`` wins; otherwise ``origin.source`` supplies it. Returns
    ``None`` when the origin claims a checkout this build cannot resolve — an
    unrecognized kind, or a checkout-scoped one with a missing, relative or
    wrongly anchored path. ``origin.source`` is user-editable and its ``kind``
    is an open string by design, so those records exist; reading one as "runs
    anywhere" would spend a broken claim as a wildcard and let a prune in
    another checkout delete that checkout's row (#955 review 3). Callers fail
    closed on ``None``: the destructive side skips the entry, the dedup side
    declines to call it a duplicate.

    An entry with NO origin block — the key absent, or ``null`` — is a
    different case: a manual ``mms add`` or an import predating provenance
    capture makes no claim at all, so it keeps the documented wildcard. A
    block that is *present* but malformed does make a claim, just an
    unreadable one, and is refused like any other (#955 review 4). These
    configs are read by the CLI without pydantic validation, so a block that
    the server would reject still reaches this comparison.

    Only stdio identity has a checkout at all; an HTTP entry is its URL,
    wherever it was registered from, so it never goes down that path and a
    broken origin cannot make it incomparable. The connection block this
    transport reads can, on either transport: ``env`` and ``headers`` joined
    identity in #983, and a block that is present but not a mapping is a
    claim this build cannot read, refused for the same reason a broken
    ``origin`` is. The block the transport does not read is inert here as it
    is in the signature — see :func:`_identity_fields_unreadable`.
    """
    if not isinstance(cfg, dict):
        return cfg
    if _identity_fields_unreadable(cfg):
        return None
    if cfg.get("cwd") is not None:
        return cfg
    if cfg.get("transport", "stdio") != "stdio":
        return cfg
    if "origin" not in cfg or cfg["origin"] is None:
        return cfg
    origin = cfg["origin"]
    if not isinstance(origin, dict) or not isinstance(origin.get("source"), dict):
        return None
    kind, checkout = _checkout_of_source(origin["source"])
    if kind == _CHECKOUT_UNKNOWN:
        return None
    if checkout is None:
        return cfg
    return {**cfg, "cwd": checkout}


_EJECT_TARGETS_HELP = "claude-user | claude-project[:PATH] | mcp-json[:PATH] | claude-desktop"


def _discovered_sources(cwd: Path) -> list[_DiscoveredSource]:
    """The server table of each known MCP-client config, in discovery order.

    Prints nothing. A config that is missing or cannot be read has
    no table here; the two are not told apart.
    """
    sources: list[_DiscoveredSource] = []

    # 1. Project-scope ``.mcp.json`` in cwd (Claude Code project config).
    mcp_json_path = cwd / ".mcp.json"
    proj = _read_json_safely(mcp_json_path)
    if proj and isinstance(proj.get("mcpServers"), dict):
        sources.append(
            _DiscoveredSource(
                spec=_SOURCE_BY_LABEL[".mcp.json (project)"],
                src_path=str(mcp_json_path.resolve()),
                path=_canonical_path(mcp_json_path),
                slot=("mcpServers",),
                servers=proj["mcpServers"],
            )
        )

    # 2. Claude Code's global config (``~/.claude.json`` unless relocated):
    #    user scope, plus the ``projects`` slot Claude Code uses for cwd. A
    #    file STM cannot place is skipped, never guessed (#1271); callers say
    #    so through ``_echo_claude_config_gap``.
    claude_read = read_claude_global_config()
    cc = claude_read.data
    claude_json = claude_read.path
    if cc and claude_json is not None:
        if isinstance(cc.get("mcpServers"), dict):
            sources.append(
                _DiscoveredSource(
                    spec=_SOURCE_BY_LABEL["Claude Code (user)"],
                    src_path=None,
                    path=_canonical_path(claude_json),
                    slot=("mcpServers",),
                    servers=cc["mcpServers"],
                )
            )
        projects = cc.get("projects")
        # The slot is the key Claude Code uses for cwd — the repository root
        # from a subdirectory — while ``src_path`` stays cwd itself: Claude
        # Code launches a local-scope server from the session's start
        # directory, so that is the checkout identity reads, and ``claude mcp
        # remove -s local`` run from it picks this same slot (#1271).
        key = claude_project_key(cwd)
        if key is not None and isinstance(projects, dict):
            proj_entry = projects.get(key)
            if isinstance(proj_entry, dict) and isinstance(proj_entry.get("mcpServers"), dict):
                sources.append(
                    _DiscoveredSource(
                        spec=_SOURCE_BY_LABEL["Claude Code (project)"],
                        src_path=str(cwd.resolve()),
                        path=_canonical_path(claude_json),
                        slot=("projects", key, "mcpServers"),
                        servers=proj_entry["mcpServers"],
                    )
                )

    # 3. Claude Desktop (platform-specific path from `_desktop_config_path`;
    #    absent file → skipped).
    desktop_path = _desktop_config_path()
    desktop = _read_json_safely(desktop_path)
    if desktop and isinstance(desktop.get("mcpServers"), dict):
        sources.append(
            _DiscoveredSource(
                spec=_SOURCE_BY_LABEL["Claude Desktop"],
                src_path=None,
                path=_canonical_path(desktop_path),
                slot=("mcpServers",),
                servers=desktop["mcpServers"],
            )
        )

    # 4-5. Cursor, user then project. Same files and labels as
    # ``import_hosts.scan_cursor``: the gate message this command prints names
    # ``.cursor/mcp.json``, which was true of ``mms import`` and not of this
    # path (#955). Discovery only — see ``managed`` on the specs above.
    for label, path in (
        ("Cursor (user)", Path("~/.cursor/mcp.json").expanduser()),
        ("Cursor (project)", cwd / ".cursor" / "mcp.json"),
    ):
        cursor = _read_json_safely(path)
        if not cursor:
            continue
        servers = _mcp_servers(cursor)
        if servers:
            spec = _SOURCE_BY_LABEL[label]
            sources.append(
                _DiscoveredSource(
                    spec=spec,
                    src_path=str(path.resolve()) if spec.is_checkout_scoped else None,
                    path=_canonical_path(path),
                    # ``_mcp_servers`` reads exactly ``mcpServers``, so every
                    # source's leaf slot is that key — naming it anything else
                    # here would split two aliases of one table.
                    slot=("mcpServers",),
                    servers=servers,
                )
            )
    return sources


def _discover_candidates(cwd: Path) -> list[_DiscoveredCandidate]:
    """Scan known MCP-client configs and return importable candidates.

    Each is a :class:`_DiscoveredCandidate`, which is where the shape of one
    scanned host entry is documented. The first source to claim a name wins.

    A later source claiming the same name is one of two things, and the name
    alone does not say which (#981). A same-name entry whose identity matches
    the winner is the same server registered twice, and joins the winner's
    ``duplicates`` as a record of its own so provenance and the prune backup
    log can address every source. A same-name entry that is a **different**
    server joins ``conflicts`` instead. No prune execution, backup or
    provenance consumer reads that list. The reporting helpers do, and
    :func:`_find_dual_registered` reads where each conflict is stored, to
    leave out a registration stored in the same place (#1922). So the entry
    is named to the operator and otherwise left alone.
    """
    sources = _discovered_sources(cwd)
    seen: dict[str, _DiscoveredCandidate] = {}
    warned_unreadable: set[tuple[tuple[str, ...], str, str]] = set()
    for source in sources:
        spec, src_path, servers = source.spec, source.src_path, source.servers
        if not isinstance(servers, dict):
            continue
        for name, raw in servers.items():
            if not isinstance(name, str) or not isinstance(raw, dict):
                continue
            if has_lone_surrogate(name):
                # Skip rather than abort the scan: one unusable name in a host
                # config must not block importing the servers beside it.
                # `"\udcff"` is a legal JSON escape, so a host file can carry
                # one (#757). Say so, though — dropping in silence would leave
                # "No MCP servers found" as the only clue when it is the sole
                # entry. ``!r`` renders the code unit as ASCII; echoing the name
                # raw is the crash being avoided.
                click.echo(
                    f"{_warn('Note:')} skipping {name!r} from {spec.label} — "
                    "the name is not valid UTF-8.",
                    err=True,
                )
                continue
            if _has_unreadable_type(raw):
                # Unimportable (#1267), but say so: a silent skip would make
                # ``--select`` report that no client advertises the name.
                click.echo(
                    f"{_warn('Note:')} skipping {name!r} from {spec.label} — "
                    "its 'type' is not a string.",
                    err=True,
                )
                continue
            entry = _normalize_client_entry(raw)
            if entry is None or _is_self_reference(entry):
                continue
            # What that rule does not know: STM run by an interpreter under
            # another file name (#1895), and an ``.exe`` launcher of STM or
            # LTM (#1914).
            if _holds_stm(entry) or starts_own_program(
                entry.get("command", ""), entry.get("args", [])
            ):
                continue
            if spec.kind == "cursor-project" and entry.get("transport") == "stdio":
                # Cursor launches project-scoped stdio servers from the
                # checkout that owns ``.cursor/mcp.json``. Once imported, STM
                # is registered globally and may start from any directory, so
                # preserve that implicit execution context explicitly. Use
                # setdefault so a future normalizer that retains an explicit
                # client-provided cwd will keep the more specific value.
                entry.setdefault("cwd", str(cwd.resolve()))
            bad_field = unencodable_field(entry)
            if bad_field is not None:
                # Same reasoning as the name above, for the fields that get
                # spawned or dialled rather than keyed on. Named, never
                # echoed: a host entry's env values are its secrets.
                click.echo(
                    f"{_warn('Note:')} skipping {name!r} from {spec.label} — "
                    f"{bad_field} is not valid UTF-8 (value withheld).",
                    err=True,
                )
                continue
            source_ref: dict[str, Any] = {"kind": spec.kind}
            if src_path is not None:
                source_ref["path"] = src_path
            # The record derives which blocks identity cannot read, once, and
            # every reader below consumes that answer — including this note.
            # Each reader that re-derived it from ``raw`` plus a transport had
            # its own chance to derive it differently, which is how the scoped
            # gate came to read an unknown transport as HTTP (#984 codex R4).
            try:
                candidate = _DiscoveredCandidate.from_scan(
                    name,
                    spec,
                    raw=raw,
                    entry=entry,
                    source_ref=source_ref,
                    locator=source.locator,
                )
            except RecursionError:
                # The verbatim copy of ``raw`` recursed past the interpreter's
                # limit: the reader parsed the file, but this entry holds a
                # value nested deeper than the copy survives at this stack
                # depth (#1280). Skipped like the encoding cases above, so the
                # rest of the file is still offered, and a skipped entry is
                # never pruned.
                click.echo(
                    f"{_warn('Note:')} skipping {name!r} from {spec.label} — "
                    "it holds a value nested too deeply to copy (value withheld).",
                    err=True,
                )
                continue
            if candidate.identity_unreadable:
                # Nothing else says so. The normalizer takes ``env`` /
                # ``headers`` only when they are already mappings, and drops
                # the rest without a word, so an operator whose hand-edited
                # config carries ``"env": ["DB=prod"]`` would otherwise learn
                # it from the refusals below rather than from the config.
                # Named, never echoed — an env block is where a host entry
                # keeps its secrets (#984).
                #
                # Keyed on where the entry physically lives, not on the label
                # and not on its content: running from ``$HOME`` makes
                # ``~/.cursor/mcp.json`` both the user and the project Cursor
                # source, so one entry is scanned twice and was warned twice.
                # Keying on the content instead merged two clients that
                # genuinely hold identical broken entries into one note, which
                # is the same silence this note exists to break (codex R3).
                bad = ", ".join(candidate.identity_unreadable)
                warn_key = (source.locator, name, bad)
                if warn_key not in warned_unreadable:
                    warned_unreadable.add(warn_key)
                    click.echo(
                        f"{_warn('Note:')} '{_disp(name)}' in {spec.label} — its {bad} "
                        "block is not a mapping (value withheld), so STM cannot tell which "
                        "server it names and this entry is neither imported nor pruned. "
                        "Fix that block in the client config to import it.",
                        err=True,
                    )
            if name in seen:
                # A shared name is not a shared server. Every prune surface
                # acts on ``[source, *duplicate_in]``, so recording this on the
                # name alone deleted an unrelated entry that happened to share
                # one — the exact clobber ``_find_dual_registered`` refuses on
                # the primary source, arriving through the back door (#981).
                # The loser is compared through the same identity pair the
                # prune side uses, so a Cursor-project entry's explicit cwd
                # (set above) and a ``.mcp.json`` entry's implied one are the
                # same claim about the same checkout.
                if seen[name].identity_unreadable or candidate.identity_unreadable:
                    # One of the two states an ``env`` / ``headers`` block
                    # this build cannot read. Their normalized entries can
                    # still compare equal — the broken block is erased before
                    # identity sees it — and folding them together would put
                    # the other file on the prune list of an entry whose
                    # identity was never established (#984).
                    same = None
                else:
                    same = _same_server(
                        _candidate_identity_entry(seen[name], cwd),
                        _candidate_identity_entry(candidate, cwd),
                    )
                # ``is True``, not ``is not False``: a discovered entry always
                # has a signature (``_normalize_client_entry`` requires a
                # command or a url), so ``None`` from :func:`_same_server` is
                # unreachable here — but the gate above reaches it deliberately,
                # and an entry this build cannot compare must never be the one
                # it deletes.
                if same is True:
                    seen[name] = replace(seen[name], duplicates=(*seen[name].duplicates, candidate))
                else:
                    # Label, structured source and locator only. A conflict is never
                    # backed up, pruned or ejected, so there is nothing to
                    # restore from — and this entry belongs to a server the
                    # operator is not acting on, whose command line and env can
                    # carry their credentials. The house rule for those is
                    # eject's: name the field, never echo the value (codex R1).
                    seen[name] = replace(
                        seen[name],
                        conflicts=(
                            *seen[name].conflicts,
                            _ConflictRecord(spec.label, source_ref, source.locator),
                        ),
                    )
                continue
            seen[name] = candidate
    return list(seen.values())


@dataclass(frozen=True)
class _PluginBypass:
    """One MCP server a Claude Code plugin registers, which STM does not proxy (#1108).

    Report-only: no field of the server entry is kept, because none is printed.
    A rebuilt command line would carry whatever the plugin put in ``args``,
    ``url`` or ``env`` (tokens included) and still not round-trip through
    ``mms add``, so the report names the server and the operator registers it.
    """

    plugin_id: str
    server: str
    transport: str
    scope: str
    # Why STM did not read ``/mcp`` disables for the directory these rows were
    # listed for, or None when it did (#1289): a key into
    # ``_DISABLES_UNREAD_CAVEAT``. Not part of the row's identity or its JSON.
    disables_unread: str | None = dataclass_field(default=None, compare=False)

    @property
    def runtime_name(self) -> str:
        """The name Claude Code shows in ``/mcp``: ``plugin:<plugin>:<server>``."""
        return f"plugin:{self.plugin_id.split('@', 1)[0]}:{self.server}"

    def as_json(self) -> dict[str, str]:
        return {
            "plugin_id": self.plugin_id,
            "server": self.server,
            "runtime_name": self.runtime_name,
            "transport": self.transport,
            "scope": self.scope,
        }


_PLUGIN_SCOPES = frozenset({"user", "project", "local"})


def _plain_identifier(value: object) -> TypeGuard[str]:
    """A non-empty str that renders as itself: no lone surrogate, nothing ``_disp`` escapes."""
    return (
        isinstance(value, str)
        and bool(value)
        and not has_lone_surrogate(value)
        and not any(_disp_escapes(ch) for ch in value)
    )


def _plugin_server_transport(raw: dict[str, Any]) -> str | None:
    """Transport of a plugin server entry, reading only ``type`` / ``command`` / ``url``.

    The ``.mcp.json`` writer asks it too, whether an entry it replaces was stdio.
    """
    type_hint = raw.get("type")
    if type_hint is not None and not isinstance(type_hint, str):
        return None
    url = raw.get("url")
    if type_hint == "http" and isinstance(url, str) and url:
        return "streamable_http"
    if type_hint == "sse" and isinstance(url, str) and url:
        return "sse"
    command = raw.get("command")
    if type_hint in (None, "stdio") and isinstance(command, str) and command:
        return "stdio"
    return None


# What ``_echo_plugin_bypass`` adds when ``/mcp`` disables were not read
# (#1289): the header, then the reason, which ``doctor`` also appends to its
# WARN detail. docs/cli.md quotes the header.
_DISABLES_UNREAD_HEADER = "Servers you disabled in `/mcp` may still be listed"
_DISABLES_UNREAD_CAVEAT = {
    "no_key": (
        "STM cannot tell which project entry Claude Code uses here "
        "(e.g. a linked worktree, a submodule or a symlinked `.git`)"
    ),
    "no_config": "STM cannot tell which file Claude Code reads its config from",
}


def _claude_disabled_mcp_servers(cwd: Path) -> tuple[frozenset[str], str | None]:
    """Names disabled for ``cwd`` in ``/mcp``, from Claude Code's global config (#1268).

    ``/mcp`` records a disabled plugin server under
    ``projects[<key>].disabledMcpServers`` as the name it shows,
    ``plugin:<plugin>:<server>``, while ``claude plugin list --json`` keeps
    listing it unchanged (measured), so this file is the only place to learn it.
    Names are matched exactly: how ``/mcp`` spells unusual plugin names was not
    measured, and a name that does not match is still reported.

    The key is the one Claude Code uses for ``cwd``
    (:func:`~memtomem_stm.mms.claude_config.claude_project_key`): the
    repository root. An entry under any other key is not one Claude Code reads
    for ``cwd``, so it hides nothing.

    Returns the names and, when STM did not consult ``/mcp`` state for
    ``cwd`` at all, why (a key into ``_DISABLES_UNREAD_CAVEAT``) so the caller
    can say so next to the report (#1289): ``"no_key"`` when there is no key
    (a linked worktree, a submodule, a symlinked ``.git``, or a ``cwd`` that
    cannot be resolved), ``"no_config"`` when STM cannot tell which file
    Claude Code reads its config from
    (:func:`~memtomem_stm.mms.claude_config.claude_global_config`, #1271).
    Either way no names are returned. When the file is consulted, anything
    unreadable in it yields no names and no reason, so it never hides a server.
    """
    claude_read = read_claude_global_config()
    if claude_read.unread is not None and claude_read.unread != "unreadable":
        return frozenset(), "no_config"
    key = claude_project_key(cwd)
    if key is None:
        return frozenset(), "no_key"
    cc = claude_read.data
    projects = cc.get("projects") if cc else None
    entry = projects.get(key) if isinstance(projects, dict) else None
    disabled = entry.get("disabledMcpServers") if isinstance(entry, dict) else None
    if not isinstance(disabled, list):
        return frozenset(), None
    return frozenset(name for name in disabled if isinstance(name, str)), None


_GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


def _claude_project_root(path: Path) -> Path | None:
    """The repository root a plugin install is tied to, or None when unsure (#1270).

    Read from the filesystem only, so nothing in the directory runs: the
    nearest of ``path`` and its ancestors holding a ``.git`` directory, or
    ``path`` itself when none holds a ``.git`` at all. A ``.git`` that is a
    file (a linked worktree, a submodule, a separate git dir) or a symlink
    points at a repository stored elsewhere, which only git could name, so it
    yields None rather than a guess, as do a missing directory, a probe error,
    a git location set in the environment and Windows, where ``projectPath``
    spelling was not measured.
    """
    if sys.platform == "win32" or any(name in os.environ for name in _GIT_LOCATION_ENV):
        return None
    # ``lstat`` rather than ``Path.is_dir()`` and friends: those read an
    # unreadable marker as absent on Python 3.14, which would pass the
    # directory off as non-git and let its record be dropped.
    try:
        resolved = path.resolve()
        if not stat.S_ISDIR(resolved.stat().st_mode):
            return None
        for candidate in (resolved, *resolved.parents):
            try:
                mode = (candidate / ".git").lstat().st_mode
            except FileNotFoundError:
                continue
            return candidate if stat.S_ISDIR(mode) else None
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved


def _same_or_inside(path: Path, base: Path) -> bool:
    """Whether ``path`` is ``base`` or below it, by file identity; True when unsure.

    Identity rather than spelling, so a case-insensitive volume reached under
    another case still matches.
    """
    try:
        target = base.stat()
        return any(os.path.samestat(p.stat(), target) for p in (path, *path.parents))
    except (OSError, ValueError):
        return True


def _plugin_record_runs_here(record: dict[str, Any], root: Path | None) -> bool:
    """Whether Claude Code may run a record's servers in the project at ``root`` (#1270).

    ``enabled`` comes from the settings resolved for the cwd, but Claude Code
    also needs a ``local`` or ``project`` install belonging to the same
    repository (measured, Claude Code 2.1.314): a clone whose settings enable a
    project-scope plugin, or ``claude plugin enable --scope local`` without an
    install, lists the plugin as enabled with its servers and runs none. An
    install made from a subdirectory or a linked worktree records that path as
    ``projectPath`` and still runs in the whole repository.

    So a record is dropped only when the root of its ``projectPath`` is known
    and is neither the same as, inside, nor around ``root``. Anything unsure
    keeps it: a report may name a server that is not running, never hide one
    that is.
    """
    if root is None or record.get("scope") not in ("local", "project"):
        return True
    project_path = record.get("projectPath")
    if not isinstance(project_path, str) or not project_path:
        return True
    installed = Path(project_path)
    if not installed.is_absolute():
        return True
    installed_root = _claude_project_root(installed)
    if installed_root is None:
        return True
    return _same_or_inside(installed_root, root) or _same_or_inside(root, installed_root)


def _plugin_bypass_servers(cwd: Path) -> list[_PluginBypass]:
    """MCP servers that enabled Claude Code plugins register for ``cwd`` (#1108).

    Asks ``claude plugin list --json`` from ``cwd``: whether a plugin is
    enabled there comes from the settings Claude Code resolves for that
    directory. An enabled record whose install belongs to another repository
    is dropped (:func:`_plugin_record_runs_here`), and so is a server disabled
    for ``cwd`` in ``/mcp`` (:func:`_claude_disabled_mcp_servers`). When those
    disables were not read, every row records why in ``disables_unread``.

    Fails open: no ``claude`` on PATH, a failed or timed-out call, or output
    that is not a JSON list yields no rows, and malformed records or servers
    are skipped one by one, so the commands that report this keep working.
    """
    from memtomem_stm.cli.host_bypass import host_probes_disabled

    if host_probes_disabled() or shutil.which("claude") is None:
        return []
    try:
        result = _run_claude_mcp(["claude", "plugin", "list", "--json"], cwd=str(cwd.resolve()))
    except (subprocess.TimeoutExpired, OSError) as exc:
        click.echo(
            f"{_warn('Note:')} could not list Claude Code plugins ({type(exc).__name__}); "
            "plugin MCP servers are not reported.",
            err=True,
        )
        return []
    if result.returncode != 0:
        click.echo(
            f"{_warn('Note:')} `claude plugin list --json` exited {result.returncode}; "
            "plugin MCP servers are not reported.",
            err=True,
        )
        return []
    try:
        records = json.loads(result.stdout)
    except (ValueError, RecursionError):
        records = None
    if not isinstance(records, list):
        click.echo(
            f"{_warn('Note:')} `claude plugin list --json` did not return a JSON list; "
            "plugin MCP servers are not reported.",
            err=True,
        )
        return []

    disabled, unread = _claude_disabled_mcp_servers(cwd)
    root = _claude_project_root(cwd)
    rows: dict[tuple[str, str], _PluginBypass] = {}
    for record in records:
        if not isinstance(record, dict) or record.get("enabled") is not True:
            continue
        if not _plugin_record_runs_here(record, root):
            continue
        plugin_id = record.get("id")
        servers = record.get("mcpServers")
        if not _plain_identifier(plugin_id) or not isinstance(servers, dict):
            continue
        scope = record.get("scope")
        scope_label = scope if isinstance(scope, str) and scope in _PLUGIN_SCOPES else "unknown"
        for server, raw in servers.items():
            if not _plain_identifier(server) or not isinstance(raw, dict):
                continue
            transport = _plugin_server_transport(raw)
            if transport is None:
                continue
            command = raw.get("command")
            args = raw.get("args")
            if transport == "stdio" and _is_self_reference(
                {
                    "command": command,
                    "args": [a for a in args if isinstance(a, str)]
                    if isinstance(args, list)
                    else [],
                }
            ):
                continue
            # A plugin installed at two scopes can appear twice; one row per server.
            rows.setdefault(
                (plugin_id, server),
                _PluginBypass(plugin_id, server, transport, scope_label, unread),
            )
    return sorted(
        (row for row in rows.values() if row.runtime_name not in disabled),
        key=lambda row: row.runtime_name,
    )


def _disables_unread_reason(rows: list[_PluginBypass]) -> str | None:
    """Why ``/mcp`` disables were not read for ``rows`` (a ``_DISABLES_UNREAD_CAVEAT`` key).

    None when no row records a reason, which includes no rows at all and disable
    data that was consulted but could not be read: no caveat, not a check passed.
    """
    return next((row.disables_unread for row in rows if row.disables_unread), None)


def _disables_unread_caveat(rows: list[_PluginBypass]) -> str | None:
    """The caveat text for :func:`_disables_unread_reason`, or None without one."""
    reason = _disables_unread_reason(rows)
    return None if reason is None else _DISABLES_UNREAD_CAVEAT[reason]


def _plugin_bypass_json(rows: list[_PluginBypass]) -> dict[str, Any]:
    """The ``plugin_bypass`` keys of a JSON document, built together (#1294).

    The reason sits beside the array rather than on each row: it belongs to the
    directory probed, and the row shape is documented with five keys.
    """
    return {
        "plugin_bypass": [row.as_json() for row in rows],
        "plugin_bypass_disables_unread": _disables_unread_reason(rows),
    }


def _echo_plugin_bypass(rows: list[_PluginBypass], *, err: bool) -> None:
    """Tell the operator which plugin MCP servers bypass STM, and how to route one through it."""
    if not rows:
        return
    click.echo(
        f"{_warn('Note:')} {len(rows)} MCP server(s) registered by Claude Code plugins "
        "bypass STM (not imported; Claude Code still runs them directly):",
        err=err,
    )
    for row in rows:
        click.echo(f"  {_disp(row.runtime_name)} ({row.transport}, {row.scope})", err=err)
    caveat = _disables_unread_caveat(rows)
    if caveat is not None:
        click.echo(f"  {_DISABLES_UNREAD_HEADER}:", err=err)
        for line in textwrap.wrap(f"{caveat}.", width=96):
            click.echo(f"  {line}", err=err)
    click.echo(
        "  To route one through STM, register it with `mms add ... --validate` "
        "(see docs/cli.md), then disable the plugin's copy in `/mcp`",
        err=err,
    )
    for plugin_id in dict.fromkeys(row.plugin_id for row in rows):
        command = _shell_join(["claude", "plugin", "disable", plugin_id])
        click.echo(
            f"  or turn the plugin off: {for_stderr(command) if err else for_stdout(command)}",
            err=err,
        )


class _OriginUnrecordable(Exception):
    """A candidate's verbatim host entry cannot be kept as ``origin.original``.

    Raised before any write; each import command turns it into its own abort.
    ``code`` is the ``--json`` error. The message is raw: the terminal line
    display-escapes it, the document does not.
    """

    code: str

    def __init__(self, cand: _DiscoveredCandidate, problem: str) -> None:
        self.name = cand.name
        self.source = cand.source
        super().__init__(f"'{cand.name}' in {cand.source} holds {problem}; nothing was written")


class _OriginNumberUnwritable(_OriginUnrecordable):
    """The entry holds a number JSON has no form for, which the dump turns into ``null`` (#1887)."""

    code = "origin_number_unwritable"


class _OriginTooDeep(_OriginUnrecordable):
    """A candidate's verbatim host entry cannot be serialized as ``origin.original``.

    pydantic-core's serializer refuses nesting past a fixed depth (254 levels
    under pydantic-core 2.50, on every interpreter) with a plain
    ``ValueError``, well before the interpreter's own recursion limit, so an
    entry discovery could copy can still fail here (#1280).
    """

    code = "origin_too_deep"

    def __init__(self, cand: _DiscoveredCandidate) -> None:
        super().__init__(
            cand, "a value nested too deeply to record as origin.original (value withheld)"
        )


def _build_origin(cand: _DiscoveredCandidate, imported_at: str) -> dict[str, Any]:
    """Build the per-entry ``origin`` provenance block for an import (#475).

    Construction goes through the ``UpstreamOrigin`` pydantic model so the
    shape the CLI writes cannot drift from the schema the server documents
    (``proxy/config.py``). ``pruned`` / ``pruned_at`` stay at their defaults
    here; the prune writers update them per source (PR2 of #475).

    Raises :class:`_OriginNumberUnwritable` when the entry holds a number the
    config could not keep. Only this entry is asked: a duplicate in another
    client is not recorded here, and its prune refuses for itself.

    Raises :class:`_OriginTooDeep` when the dump fails on nesting depth. Only
    the dump is covered: a ``ValidationError`` from construction is a
    ``ValueError`` too, and is not a depth failure.
    """
    # Deferred import: ``proxy.config`` materializes the full pydantic model
    # tree, which only the two import commands need — keep it off the CLI's
    # cold-start path.
    from memtomem_stm.proxy.config import OriginSource, UpstreamOrigin

    number = _unwritable_number(cand.raw)
    if number is not None:
        raise _OriginNumberUnwritable(cand, number)
    origin = UpstreamOrigin(
        source=OriginSource(**cand.source_ref),
        duplicates=[OriginSource(**dup.source_ref) for dup in cand.duplicates],
        imported_at=imported_at,
        original=cand.raw,
    )
    try:
        return origin.model_dump(mode="json", exclude_none=True)
    except (ValueError, RecursionError) as exc:
        raise _OriginTooDeep(cand) from exc


def _format_candidate_detail(entry: dict[str, Any]) -> str:
    """One-line ``[transport] command/url`` cell for a discovered candidate.

    Display-escaped as a whole (#755): every caller prints the result into
    a terminal — a preview list, a picker title, a prune row — and none
    puts it in a ``--json`` payload or styles it, so there is no escape
    sequence of ours inside the string to protect. The values are another
    client's config, not STM's, so they never passed ``add``'s validation.
    """
    transport = entry.get("transport", "stdio")
    if transport == "stdio":
        parts = [entry.get("command", "")]
        parts.extend(entry.get("args", []))
        return _disp(f"[stdio] {' '.join(p for p in parts if p).strip()}")
    return _disp(f"[{transport}] {entry.get('url', '')}")


def _overlap_hint(cand: _DiscoveredCandidate) -> str:
    """The trailing ``(also in: …)`` / ``(a different server in: …)`` note.

    One definition for both import previews, which is also the reason the
    conflict half exists: a source that registers a *different* server under
    this name used to be listed as "also in", telling the operator the
    opposite of the truth about their own configs (#981). Returns ``""`` when
    the candidate has neither, so the call sites stay one f-string.
    """
    parts: list[str] = []
    dup = cand.duplicate_in
    if dup:
        parts.append(f"also in: {', '.join(dup)}")
    conflicts = [c.source for c in cand.conflicts]
    if conflicts:
        parts.append(f"a different server in: {', '.join(conflicts)}")
    if not parts:
        return ""
    return f"  ({'; '.join(parts)})"


def _prune_alias_hint(spec: _SourceSpec, name: str, proxy_config: Path) -> str | None:
    """The manual step for a managed row whose writer would edit the proxy config.

    ``None`` when the file that ``spec``'s writer edits is known to be
    another file than the proxy config. When that file is the proxy config
    (#1636, #1648), "edit that file by hand" or ``claude mcp remove`` is the
    write the prune refusal exists to prevent. A file STM cannot name is
    never ``None`` either: the writer would refuse it as well. The alias is
    asked from the same inputs as the refusal, never read back out of an
    error text.
    """
    # Resolved once: a second lookup could fail where the first succeeded and
    # skip the alias check below (#1717).
    host_config = _prune_host_config(spec)
    if host_config is None:
        if spec.kind == "mcp-json":
            # The cwd cannot be read; `claude mcp remove -s project` run from
            # another directory edits another project.
            return (
                "# STM cannot read the current directory: remove "
                f"'{_disp(name)}' from that project's .mcp.json by hand."
            )
        # Claude Code's config became unknown after ``_prune_refusal`` asked.
        # Worded from this answer, not by asking the resolver again: a third
        # lookup that succeeds would store a `claude mcp remove` command for
        # a file this probe could not name.
        return _claude_config_unknown_hint(name)
    return _proxy_config_alias_hint(
        host_config, proxy_config, "give the two separate files, then prune."
    )


def _source_removal_hint_for(name: str, source: str, proxy_config: Path) -> str:
    """:func:`_source_removal_hint`, unless the source file is the proxy config.

    Used wherever a removal hint is printed for a prunable source and no
    planning-time step is at hand — a failed prune row, or the import-only
    "still registered" note for a row the split found writable. See
    :func:`_prune_alias_hint`.
    """
    spec = _SOURCE_BY_LABEL.get(source)
    if spec is not None and spec.managed:
        hint = _prune_alias_hint(spec, name, proxy_config)
        if hint is not None:
            return hint
    return _source_removal_hint(name, source)


def _manual_row_hint(row: dict[str, str]) -> str:
    """The step printed for a manual prune row.

    A row :func:`_prune_targets` held because its writer would edit the proxy
    config carries its own step; any other manual row has no writer, and its
    step is :func:`_source_removal_hint`.
    """
    held = row.get("hint")
    return held if held is not None else _source_removal_hint(row["name"], row["source"])


def _claude_config_unknown_hint(name: str) -> str:
    """The manual step for a Claude Code row when STM cannot name Claude Code's config."""
    return (
        "# STM cannot tell which file Claude Code reads its config from: "
        f"remove '{_disp(name)}' from the active one by hand."
    )


def _source_removal_hint(name: str, source: str) -> str:
    """One informational shell-line telling the user how to remove a server
    from the client that originated it.

    STM never edits source client configs itself — the hint is copy-paste
    only. Scope-label mapping comes from ``_SOURCE_SPECS`` and matches the
    ``claude mcp remove -s`` flag: ``Claude Code (project)`` is the
    per-project entry in Claude Code's global config, which the Claude Code
    CLI calls ``local``.

    The two ``#`` branches are prose, not commands, so ``_shell_join`` never
    sees them — their config-derived values are display-escaped by ``_disp``
    instead (#754). ``_desktop_config_path()`` is platform state, not config,
    and stays as-is.
    """
    spec = _SOURCE_BY_LABEL.get(source)
    if spec is None:
        # Both values are untrusted here: reaching this branch means ``source``
        # was not one of the known labels either.
        return f"# Remove '{_disp(name)}' from {_disp(source)}."
    if spec.kind in _CLAUDE_GLOBAL_CONFIG_KINDS and isinstance(
        claude_global_config(), ClaudeConfigUnknown
    ):
        # `claude mcp remove` would act on a file STM cannot name (#1271).
        return _claude_config_unknown_hint(name)
    if spec.claude_scope is not None:
        return _shell_join(["claude", "mcp", "remove", name, "-s", spec.claude_scope])
    if not spec.managed:
        # The Desktop hint below names one fixed path. An unmanaged source has
        # its own file, so falling through would point the operator at a file
        # the entry is not in (#955). Name the file, not just the client: this
        # hint is the whole remediation for a source nothing here writes.
        where = _UNMANAGED_SOURCE_FILES.get(spec.kind, f"the {spec.label} config")
        return f"# Edit {where} and remove '{_disp(name)}' under mcpServers."
    return f"# Edit {_desktop_config_path()} and remove '{_disp(name)}' under mcpServers."


def _print_manual_prune_rows(manual: list[dict[str, str]]) -> None:
    """Print the manual-only prune rows plus the edit each one needs.

    Shared by the standalone ``prune`` preview and the import-time prune
    report so a row nothing writes reads the same on both surfaces (#955
    review). No-op on an empty list.

    A row that carries its own step is named with its server and source
    (#1715): the step for a proxy-config alias names the two files, not the
    entry, so two held rows would otherwise print as one repeated line.
    """
    if not manual:
        return
    click.echo("")
    # A held row's file may be the proxy config, which STM does write.
    click.echo("  (manual) — mms leaves these registrations in place; the step for each:")
    for row in manual:
        hint = _manual_row_hint(row)
        if "hint" in row:
            hint = f"# '{_disp(row['name'])}' ({row['source']}): {hint.removeprefix('# ')}"
        click.echo(f"    {hint}")


def _print_conflict_rows(candidates: list[_DiscoveredCandidate]) -> None:
    """Name the same-name entries this run treats as a different server.

    Without this the operator sees nothing at all for a conflict: it is
    absent from the plan, from the manual rows and from the removal hints, and
    the only visible difference from a clean single registration would be a
    prune that quietly does less than the dual-path warning implied (#981).

    Names the server and the source that holds the other one, and stops there.
    The detail line every other row carries is deliberately absent: this is
    the one row describing a server the operator did not ask to act on, and a
    host command line carries `--api-key=` arguments and URL userinfo. Eject
    sets the house rule for exactly this — it names the secret-classified
    keys it would put on argv and never their values (codex R1).
    """
    rows: list[str] = []
    seen: set[tuple[str, str]] = set()
    for cand in candidates:
        for conflict in cand.conflicts:
            key = (cand.name, conflict.source)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                f"another '{_disp(cand.name)}' in {conflict.source} is a different "
                "server — mms will not touch it"
            )
    if not rows:
        return
    click.echo("")
    for row in rows:
        click.echo(f"{_warn('Note:')} {row}")


def _print_source_removal_hints(
    imported_candidates: list[_DiscoveredCandidate],
    *,
    config_path: Path,
    manual: list[dict[str, str]],
) -> None:
    """Print the post-import dual-registration warning, deduped across sources.

    A single server can be discovered in more than one client (e.g. Claude
    Code and Claude Desktop both list ``playwright``), so each candidate's
    primary ``source`` plus any ``duplicate_in`` entries all get a line.

    ``manual`` is the split :func:`_prune_targets` made for these candidates:
    a row it held because its file is the proxy config prints the step it
    carries, from the same probe that held it (#1715).
    """
    if not imported_candidates:
        return
    held = {(row["name"], row["source"]): row["hint"] for row in manual if "hint" in row}
    lines: list[str] = []
    seen: set[str] = set()
    for cand in imported_candidates:
        for registration in cand.registrations:
            line = held.get((cand.name, registration.source))
            if line is None:
                line = _source_removal_hint_for(cand.name, registration.source, config_path)
            if line in seen:
                continue
            seen.add(line)
            lines.append(line)
    if not lines:
        return
    click.echo("")
    click.echo(
        f"{_warn('Note:')} the server(s) above are still registered in their source MCP client(s)."
    )
    click.echo("      Until removed there, tools are advertised on two paths (direct + via STM)")
    click.echo("      and direct calls bypass STM's compression, caching, and LTM surfacing.")
    click.echo("      To route through STM only, remove the direct registrations:")
    for line in lines:
        click.echo(f"        {for_stdout(line)}")


# ── Source-client prune (#226) ─────────────────────────────────────────────
#
# Deliberate, opt-in exception to the otherwise read-only source-client
# contract (see ``_discover_candidates`` docstring and PR #203 for the hint-
# only predecessor). Writer surface is kept tight: a ``claude mcp remove``
# shell-out for Claude Code / ``.mcp.json`` scopes, and an atomic JSON
# rewrite for Claude Desktop. Any failure is non-fatal — the import stays
# put and the user is shown the manual-command fallback.


def _claude_mcp_remove(name: str, scope: str, cwd: str | None = None) -> tuple[bool, str | None]:
    """Shell out to ``claude mcp remove <name> -s <scope>``.

    Returns ``(ok, error_message_or_None)``. Treats any non-zero exit or
    subprocess error as a non-fatal failure so the caller can surface the
    manual command instead of aborting the import.

    ``cwd`` matters for ``-s local``: the claude CLI picks the
    ``~/.claude.json`` project slot from the process cwd, so a remove run
    from the wrong directory deletes a same-named entry from the wrong
    project (or nothing). Prune leaves it unset because its discovery
    matched the current cwd by construction; eject passes the recorded
    origin path (#475 PR3).
    """
    try:
        result = _run_claude_mcp(["claude", "mcp", "remove", name, "-s", scope], timeout=5, cwd=cwd)
    except FileNotFoundError:
        return (False, "`claude` CLI not on PATH")
    except subprocess.TimeoutExpired:
        return (False, "`claude mcp remove` timed out")
    except OSError as exc:
        return (False, f"OS error invoking `claude`: {exc}")
    if result.returncode != 0:
        msg = (result.stderr or result.stdout or "").strip()
        return (False, msg or f"`claude mcp remove` exited {result.returncode}")
    return (True, None)


def _desktop_json_remove_entry(name: str, expected: Any) -> tuple[bool, str | None]:
    """Delete ``mcpServers[name]`` from Claude Desktop's config, atomic write.

    Returns ``(ok, error_message_or_None)``. The atomic write uses
    :func:`atomic_write_text` for the same reason :func:`_save` does — a
    running Claude Desktop instance may re-read the file mid-rewrite, and
    ``os.replace`` is the only way to keep the update coherent.

    ``expected`` is the entry the caller read at discovery and backed up. The
    file is read again here, and an entry that is no longer that one is left in
    place: deleting it removed a server whose backup row held another (#1900).
    An edit between this read and the replace is not seen.
    """
    path = _desktop_config_path()
    try:
        # Not a plain read: a FIFO swapped in after planning would block it (#1722).
        raw = read_regular_text(path)
    except FileNotFoundError:
        return (False, f"{path} not found")
    except UnicodeDecodeError as exc:
        # The exception's own text quotes the offending byte; give the offset only.
        return (False, f"{path} is not valid UTF-8 (byte offset {exc.start})")
    except OSError as exc:
        return (False, f"read error: {exc}")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        return (False, f"parse error: {exc}")
    except RecursionError:
        return (False, f"{path} is nested too deeply to parse")
    if not isinstance(data, dict):
        return (False, f"{path} top-level is not an object")
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        return (False, f"'{name}' not registered in {path}")
    try:
        unchanged = json_equal(servers[name], expected)
    except RecursionError:
        return (
            False,
            f"'{name}' in {path} is nested too deeply to compare, so it was left in place; "
            "keep a copy of it if you remove it by hand",
        )
    if not unchanged:
        # The report prints the manual removal step under this message, and
        # that step deletes the entry as it is now, which no row holds.
        return (
            False,
            f"'{name}' in {path} changed after STM read it, so it was left in place; "
            "the backup holds the entry as first read, so keep a copy of this one "
            "if you remove it by hand",
        )
    del servers[name]
    # Serialized before the write, as the restore writer does: the depth the
    # encoder survives differs by interpreter (#1279), and a failure here must
    # leave the host file as it was.
    try:
        serialized = _json_dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except RecursionError:
        return (False, f"{path} is nested too deeply to rewrite")
    except ValueError:
        return (False, f"{path} holds {_UNWRITABLE_NUMBER}, so it was not rewritten")
    # Keep the host's own mode, as the restore counterpart
    # (``_json_config_set_entry``) does; removing an entry is not a reason
    # to change who can read the file.
    mode: int | None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = None
    try:
        atomic_write_text(path, serialized, mode=mode, durable=True)
    except OSError as exc:
        return (False, f"write error: {exc}")
    return (True, None)


def _unmanaged_prune_refusal(spec: _SourceSpec, name: str) -> str:
    """The one wording for "this source has no writer".

    Both readers of the ``managed`` rule render it — the writer's own guard
    and the caller that never reaches the writer — so the operator sees the
    same sentence whichever path refused (#955 review).
    """
    return f"{spec.label} entries are not pruned by mms — remove '{name}' by hand"


def _prune_refusal(spec: _SourceSpec, name: str) -> str | None:
    """Why ``spec`` is not pruned automatically, or ``None`` when it is.

    The one rule every prune reader asks — the plan split, the backstop and
    the writer — so a row is never planned by one and refused by another.
    A source without a writer is refused (#955). A Claude Code global-config
    row is not: discovery read the file and slot Claude Code uses, and
    ``claude mcp remove`` inherits the same environment, so it removes the
    entry discovery matched and backed up (#1287, #1271). The environment is
    fixed for this process, so the resolver's answer can change only by
    becoming unknown (a legacy ``.config.json`` appearing); this rule is asked
    again by the backstop before the backup append and by the writer before
    the shell-out, so such a row is refused. It does not pin the file itself:
    an edit or replacement of the config while prune runs is not detected,
    as it was not before (#1301).
    """
    if not spec.managed:
        return _unmanaged_prune_refusal(spec, name)
    if spec.kind in _CLAUDE_GLOBAL_CONFIG_KINDS and isinstance(
        claude_global_config(), ClaudeConfigUnknown
    ):
        return (
            "STM cannot tell which file Claude Code reads its config from — "
            f"remove '{name}' by hand"
        )
    return None


def _prune_host_config(spec: _SourceSpec) -> Path | None:
    """The file the prune writer for ``spec`` edits, or ``None`` if STM cannot name it.

    ``claude mcp remove`` edits Claude Code's global config for the ``user``
    and ``local`` scopes, and the ``.mcp.json`` in its working directory for
    ``project``; prune runs it in this process's cwd, where discovery read
    that file. Claude Desktop's config is the one STM edits itself.
    """
    if spec.kind in _CLAUDE_GLOBAL_CONFIG_KINDS:
        resolved = claude_global_config()
        return None if isinstance(resolved, ClaudeConfigUnknown) else resolved
    if spec.kind == "claude-desktop":
        return _desktop_config_path()
    if spec.kind == "mcp-json":
        return _cwd_mcp_json()
    return None


def _prune_alias_error(spec: _SourceSpec, name: str, proxy_config: Path) -> str | None:
    """The refusal for a prune whose writer would edit the proxy config (#1636, #1648)."""
    host_config = _prune_host_config(spec)
    if host_config is None:
        # Fails closed like ``_proxy_config_alias_error``: an unknown Claude
        # Code config is refused earlier by ``_prune_refusal``, so this is a
        # cwd that cannot be read.
        return f"STM cannot tell which file the prune would edit — remove '{name}' by hand"
    return _proxy_config_alias_error(host_config, proxy_config)


def _prune_from_source(name: str, source: str, expected: Any) -> tuple[bool, str | None]:
    """Dispatch the prune action per source label used by ``_discover_candidates``.

    ``expected`` is the entry that was backed up. The Claude Desktop writer
    compares it with the one it is about to delete; ``claude mcp remove`` takes
    a name only, so the Claude Code scopes cannot (#1301).

    Scope-label mapping comes from the same ``_SOURCE_SPECS`` table as
    :func:`_source_removal_hint` — the remediation hint and the prune writer
    cannot disagree on which ``claude mcp remove -s <scope>`` flag maps to
    which label. Unknown sources are refused rather than guessed.
    """
    spec = _SOURCE_BY_LABEL.get(source)
    if spec is None:
        return (False, f"unknown source label: {source}")
    refusal = _prune_refusal(spec, name)
    if refusal is not None:
        # Refused, not guessed: neither the shell-out below nor the one
        # direct-edit writer (Claude Desktop's) targets this source's file, so
        # dispatching would delete the entry from a file the operator never
        # named. A prune failure is non-fatal and prints the manual edit from
        # `_source_removal_hint`, so the entry stays where it is and the
        # operator is told where that is (#955).
        #
        # Ordered ahead of ``claude_scope`` so this guard and its caller's copy
        # (``_prune_imported_candidates``) agree on precedence: a future
        # unmanaged spec that also carries a scope must not shell out here
        # while the caller reports it as untouched (#955 review).
        return (False, refusal)
    if spec.claude_scope is not None:
        return _claude_mcp_remove(name, spec.claude_scope)
    return _desktop_json_remove_entry(name, expected)


_PRUNED_BACKUP_SCHEMA_VERSION = 1


def _pruned_backup_path() -> Path:
    """Append-only backup log of pruned host originals (#475 PR2).

    Deliberately a fixed user-wide path rather than ``--config``-relative:
    the log records host-side deletions, which exist independently of
    whichever proxy config drove them. Resolved at call time so
    monkeypatched ``HOME`` works in tests (mirrors ``state.mms_home``).
    """
    return Path.home() / ".memtomem" / "pruned_upstreams.json"


def _append_pruned_backup(
    name: str, source_ref: dict[str, Any], original: dict[str, Any], pruned_at: str
) -> tuple[bool, str | None]:
    """Append one verbatim host entry to the prune backup log.

    Runs BEFORE the host delete (backup-before-delete): a crash between the
    two leaves a stale row — harmless, the log is advisory — while the
    reverse order would destroy the only verbatim copy of an entry that has
    no ``origin`` block (pre-#475 imports, manual adds). Returns
    ``(ok, error_message_or_None)``; on failure the caller must SKIP the
    delete for the same reason.

    A corrupt or wrong-shape existing log refuses the append rather than
    clobbering it — the log is a last-resort recovery source, so destroying
    prior rows to record a new one would invert its purpose. A log that is not
    a regular file is refused too: a plain read of a FIFO waits for a writer
    (#1728). Rows are never deduped or rewritten: it is a chronological event
    record.
    """
    path = _pruned_backup_path()
    data: dict[str, Any] = {"schema_version": _PRUNED_BACKUP_SCHEMA_VERSION, "entries": []}
    if path.exists():
        try:
            loaded = json.loads(read_regular_text(path))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return (False, f"backup log {path} is unreadable ({exc}) — move it aside and retry")
        except RecursionError:
            return (
                False,
                f"backup log {path} is nested too deeply to parse — move it aside and retry",
            )
        if not isinstance(loaded, dict) or not isinstance(loaded.get("entries"), list):
            return (
                False,
                f"backup log {path} has an unexpected shape — move it aside and retry",
            )
        data = loaded
    data["entries"].append(
        {
            "name": name,
            "source": source_ref,
            "original": original,
            "pruned_at": pruned_at,
        }
    )
    # Serialized before the write: every append re-encodes the whole log, and
    # a row ``mms prune`` recorded from a deep host entry can push the encoder
    # past the recursion limit at this stack depth. The log stays as it was
    # and the caller skips the host delete (#1280).
    try:
        serialized = _json_dumps(data, indent=2, ensure_ascii=False) + "\n"
    except RecursionError:
        return (False, f"backup log {path} cannot be rewritten: nested too deeply to serialize")
    # 0600 like ``stm_proxy.json`` (``_save``): ``original`` carries verbatim
    # host env/headers, secrets included.
    try:
        atomic_write_text(path, serialized, mode=0o600, durable=True)
    except OSError as exc:
        return (False, f"backup log write failed: {exc}")
    return (True, None)


def _prune_imported_candidates(
    imported_candidates: list[_DiscoveredCandidate],
    *,
    pruned_at: str,
    proxy_config: Path,
    allowed_sources: set[tuple[str, str]] | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    """Prune each imported candidate from every source that registered it.

    A single candidate can show up in multiple sources (primary ``source``
    plus ``duplicate_in``) — every source with a writer is pruned so the
    dual-path collapses; a source without one is refused here and reported
    with the manual edit instead (#955), before any backup row is written for
    it. Per pruned source, the verbatim host entry is appended to the backup
    log *before* the delete runs (see :func:`_append_pruned_backup` for the
    ordering rationale); an append failure fails that source's prune
    outright and the delete is skipped.

    ``allowed_sources`` narrows execution to a caller-computed plan. Omitting
    it means "every writable source of these candidates" — the same
    :func:`_prune_targets` split the standalone command passes in, so the two
    prune surfaces classify a row identically instead of one calling it manual
    and the other a failure (#955 review). That split holds a row whose file
    is the proxy config (#1715); the checks below still refuse a file that
    became the proxy config after planning.

    Returns ``(pruned, failed)`` where ``pruned`` is ``[(name, source), ...]``
    and ``failed`` is ``[(name, source, error), ...]``.
    """
    if allowed_sources is None:
        writable, _manual, _aliased = _prune_targets(imported_candidates, proxy_config=proxy_config)
        allowed_sources = {(row["name"], row["source"]) for row in writable}
    pruned: list[tuple[str, str]] = []
    failed: list[tuple[str, str, str]] = []
    for cand in imported_candidates:
        for registration in cand.registrations:
            src = registration.source
            if (cand.name, src) not in allowed_sources:
                continue
            refusal = _prune_refusal(registration.spec, cand.name)
            if refusal is not None:
                # Backstop for a caller that put a refused row (unmanaged, or
                # a Claude Code global-config row under CLAUDE_CONFIG_DIR) in
                # its own allowlist. Refuses BEFORE the backup append (#955): the log
                # is append-only and its newest row for a name is what the
                # eject retry hint reads, so a row written for a prune that
                # then refuses would shadow an older real backup and point the
                # operator at a `--to` target eject does not accept. The
                # message is rendered here rather than fetched from the writer
                # — calling a writer for its error string is how the two
                # copies of the rule drift apart.
                failed.append((cand.name, src, refusal))
                continue
            # Every writer edits a host config: Claude Desktop's directly, the
            # others through `claude mcp remove`. One that is the proxy config
            # is refused before the backup append, for the reason above
            # (#1636, #1648).
            alias = _prune_alias_error(registration.spec, cand.name, proxy_config)
            if alias is not None:
                failed.append((cand.name, src, alias))
                continue
            # Refused here and not by the append: its other caller backs up an
            # entry that is already gone, where an inexact row beats none.
            number = _unwritable_number(registration.raw)
            if number is not None:
                failed.append(
                    (
                        cand.name,
                        src,
                        f"the entry holds {number}, so STM cannot back it up exactly and left "
                        "it in place; keep a copy of it if you remove it by hand",
                    )
                )
                continue
            ok, err = _append_pruned_backup(
                cand.name, registration.source_ref, registration.raw, pruned_at
            )
            if not ok:
                failed.append((cand.name, src, err or "backup log append failed"))
                continue
            # Asked again right before the writer: the host config can have
            # been retargeted at the proxy config while the backup was
            # written. The row just appended then stays, as one a crash here
            # would leave (#1648).
            alias = _prune_alias_error(registration.spec, cand.name, proxy_config)
            if alias is not None:
                failed.append((cand.name, src, alias))
                continue
            ok, err = _prune_from_source(cand.name, src, registration.raw)
            if ok:
                pruned.append((cand.name, src))
            else:
                failed.append((cand.name, src, err or "unknown error"))
    return pruned, failed


def _same_source_slot(row: dict[str, Any], ref: dict[str, Any] | None) -> bool:
    """Whether provenance ``row`` names the host entry ``ref`` addresses."""
    if ref is None or row.get("kind") != ref.get("kind"):
        return False
    row_path, ref_path = row.get("path"), ref.get("path")
    if row_path == ref_path:
        return True
    if ref.get("kind") != "claude-project":
        return False
    if not isinstance(row_path, str) or not isinstance(ref_path, str):
        return False
    if not (Path(row_path).is_absolute() and Path(ref_path).is_absolute()):
        return False
    row_key = claude_project_key(Path(row_path))
    return row_key is not None and row_key == claude_project_key(Path(ref_path))


def _origin_duplicate_rows(origin: dict[str, Any]) -> list[Any]:
    """``origin.duplicates`` as a list; a value that is not a list holds no rows.

    The block is written by STM as a list, so anything else is a hand edit.
    ``prune`` and ``eject`` iterate it, and a non-zero number or ``true`` there
    ended both in a ``TypeError`` (#1898); ``0`` and ``false`` fell through
    ``or []``. ``_origin_fully_pruned`` reads the field itself: it answers a
    claim, and a value that is not a list makes that claim False.
    """
    duplicates = origin.get("duplicates")
    return duplicates if isinstance(duplicates, list) else []


def _unmarked_origin_rows(
    servers: dict[str, Any],
    candidates: list[_DiscoveredCandidate],
    pruned: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """The per-source ``origin`` rows of ``pruned`` that are not marked pruned yet.

    Matches each pruned ``(name, source-label)`` against the entry's
    ``origin.source`` / ``origin.duplicates`` rows by structured
    ``(kind, path)`` — not by label, which is a human string the origin
    block deliberately doesn't store. Prune permits partial failure across
    sources, so only rows whose writer succeeded flip; a failed duplicate
    keeps ``pruned: false`` and stays visible to ``mms eject`` (PR3).

    A ``claude-project`` row records the directory the server runs in, and
    several directories share one ``projects`` slot (a repository and its
    subdirectories). The prune removed the entry from that slot, so a row
    recorded from any directory of it is matched by the slot key (#1271).
    """
    refs: dict[tuple[str, str], dict[str, Any]] = {}
    for cand in candidates:
        for registration in cand.registrations:
            refs[(cand.name, registration.source)] = registration.source_ref
    rows: list[dict[str, Any]] = []
    for name, label in pruned:
        ref = refs.get((name, label))
        if ref is None:
            continue
        entry = servers.get(name)
        origin = entry.get("origin") if isinstance(entry, dict) else None
        if not isinstance(origin, dict):
            continue
        for row in (origin.get("source"), *_origin_duplicate_rows(origin)):
            if not isinstance(row, dict):
                continue
            if not _same_source_slot(row, ref):
                continue
            if not row.get("pruned"):
                rows.append(row)
    return rows


def _mark_pruned_sources(
    servers: dict[str, Any],
    candidates: list[_DiscoveredCandidate],
    pruned: list[tuple[str, str]],
    pruned_at: str,
) -> bool:
    """Flip per-source ``origin`` ``pruned``/``pruned_at`` for successful prunes.

    Returns ``True`` when anything changed so the caller knows to save.
    """
    rows = _unmarked_origin_rows(servers, candidates, pruned)
    for row in rows:
        row["pruned"] = True
        row["pruned_at"] = pruned_at
    return bool(rows)


def _confirm_prune_prompt(
    imported_candidates: list[_DiscoveredCandidate],
    writable: list[dict[str, str]],
    manual: list[dict[str, str]],
) -> bool:
    """Post-import prompt offering to prune direct registrations. Default No.

    Only called on TTY (callers gate via :func:`_should_use_tui`). Lists the
    exact (name, source) pairs so the user can see what would be written
    before consenting — the prompt is the point where the read-only invariant
    relaxes and visibility matters. ``writable`` and ``manual`` are the
    caller's split, the one whose writable rows become the writer allowlist:
    a second split here would probe the filesystem again and could list
    another set than the one consented to (#1715).
    """
    click.echo("")
    click.echo("The server(s) above are still registered directly in their source MCP client(s).")
    click.echo("Removing the direct registrations routes the tools through STM only")
    click.echo(
        "(adds compression / caching / LTM surfacing; avoids duplicate tool advertisements)."
    )
    click.echo("Affected entries:")
    for row in writable:
        click.echo(f"    {_disp(row['name'])} — {row['source']}")
    for row in manual:
        # Consent is for what will happen. These are listed because they are
        # still dual-registered, marked because this prompt cannot change
        # that (#955).
        click.echo(f"    {_disp(row['name'])} — {row['source']}  (manual, not removed)")
    for row in _conflict_rows(imported_candidates):
        # Listed for the opposite reason: that source's entry is a different
        # server, so consenting here must not read as consenting to it (#981).
        click.echo(f"    {_disp(row['name'])} — {row['source']}  (different server, not removed)")
    return click.confirm("Remove from source(s)?", default=False)


def _handle_source_prune(
    imported_candidates: list[_DiscoveredCandidate],
    *,
    prune: bool,
    config_path: Path,
    data: dict[str, Any],
    interactive: bool = True,
    quiet: bool = False,
    recheck: Callable[[], bool] | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]], list[dict[str, str]]]:
    """Post-import prune + reporting. Returns ``(pruned, failed, manual)``.

    Three paths based on the caller's ``prune`` flag and the TTY gate:

    * ``prune=True`` → prune unconditionally.
    * ``prune=False`` + TTY + at least one writable source → interactive
      prompt, default No.
    * ``prune=False`` + non-TTY, or nothing writable → skip prune entirely,
      fall through to the #203 hint-only warning.

    "Nothing writable" is its own skip because consent is for an action:
    answering yes to a prompt whose whole plan is unmanaged would suppress
    the hint block and leave the run printing only what it could not do
    (#955 review). Manual-only rows are reported either way — through the
    hints on the skip path, through :func:`_print_manual_prune_rows` after
    a real prune — and are never attempted or counted as failures.

    ``interactive=False`` (``add --from-clients --all/--select``, #817)
    suppresses the prompt even on a TTY, so a scripted import never blocks:
    there, ``--prune`` is the only way to consent. ``quiet`` is the
    ``--json`` mode — it drops the stdout hint block and success report,
    which the returned pairs carry into the payload instead; stderr failure
    diagnostics still print.

    Partial failures (e.g. one source prunes, another fails) surface a
    per-entry warning plus the manual-command fallback for the failed rows
    only, so the user always has a path forward even if the writer is
    degraded.

    ``recheck`` is asked after a yes at the prompt. When it answers no,
    nothing is pruned, and it has told the user why.

    ``config_path`` / ``data`` are the already-saved import — callers MUST
    have saved the origin-bearing entries before invoking this
    (save-import-first, #475): ① import saved with ``pruned: false`` →
    ② backup append + host delete per source → ③ the per-source ``pruned``
    metadata save below. Any crash point leaves the entry restorable; even
    a failed ③ only loses the metadata flip, never the origin or backup.
    """
    if not imported_candidates:
        return [], [], []

    writable, manual, _aliased = _prune_targets(imported_candidates, proxy_config=config_path)

    if not writable:
        should_prune = False
    elif prune:
        should_prune = True
    elif interactive and _should_use_tui():
        should_prune = _confirm_prune_prompt(imported_candidates, writable, manual)
        # What allowed the prune can have changed while the prompt was open.
        if should_prune and recheck is not None and not recheck():
            return [], [], manual
    else:
        should_prune = False

    if not should_prune:
        if not quiet:
            _print_source_removal_hints(imported_candidates, config_path=config_path, manual=manual)
            _print_conflict_rows(imported_candidates)
        return [], [], manual

    pruned_at = utc_now_iso()
    pruned, failed = _prune_imported_candidates(
        imported_candidates,
        pruned_at=pruned_at,
        proxy_config=config_path,
        allowed_sources={(row["name"], row["source"]) for row in writable},
    )
    servers = data.get("upstream_servers")
    if isinstance(servers, dict) and _mark_pruned_sources(
        servers, imported_candidates, pruned, pruned_at
    ):
        _save(config_path, data)
    _report_prune_results(pruned, failed, config_path=config_path, quiet_success=quiet)
    if not quiet:
        _print_manual_prune_rows(manual)
        _print_conflict_rows(imported_candidates)
    return pruned, failed, manual


def _holds_stm(raw: object) -> bool:
    """Whether a host entry's command line is one that starts STM's server (#1895).

    Not :func:`_is_self_reference`: that one keeps entries out of an import, so
    it also matches LTM and a name among another command's arguments. Here a
    wrong yes removes the originals with STM registered nowhere, so the whole
    line must be one STM is known to be started with. Whether it can run is not
    checked.
    """
    # Claude Code starts no process for an entry whose ``type`` is null.
    if not isinstance(raw, dict) or raw.get("type", "stdio") != "stdio":
        return False
    entry = _normalize_client_entry(raw)
    if entry is None or "command" not in entry:
        return False
    command, args = entry["command"], entry.get("args", [])
    # Not ``Path(command).name``, which reads ``mms/`` as ``mms``.
    name = os.path.basename(command).lower()
    if not args:  # a console script serves when it is given no subcommand
        return name.removesuffix(".exe") in _STM_COMMAND_NAMES
    # A registration writes this process's interpreter, whatever its file name.
    if _PYTHON_COMMAND_RE.fullmatch(name) or command == os.path.abspath(sys.executable):
        # No other option: some make Python exit before it runs the module.
        module_args = args[1:] if args[0] == "-P" else args
        return len(module_args) == 2 and module_args[0] == "-m" and module_args[1] in _STM_MODULES
    # What ``register`` wrote in a project before 0.1.40. uv stops when the
    # directory is empty, or starts with ``-`` and so reads as an option.
    return (
        len(args) == 4
        and args[2][:1] not in ("", "-")
        and [command, *args] == hook_launcher(args[2])
    )


# The variable that carries the whole ``proxy`` block as one JSON payload.
_PROXY_ENV_BLOCK = _CONFIG_PATH_ENV.partition("__")[0]


class _KeptEntry(NamedTuple):
    """A ``memtomem-stm`` entry that a registration kept.

    ``raw`` is ``None`` when the entry, or the scope it would be in, could not
    be read. ``replace_with`` is the ``--client`` whose ``--replace-registration``
    rewrites this entry, if one does: with Claude Code it changes user scope
    only. ``other_project`` marks an entry of a project that may not be the one
    Claude Code uses here.
    """

    where: str
    raw: object
    replace_with: str | None
    other_project: bool = False


def _kept_entries(cwd: Path) -> list[_KeptEntry]:
    """The entries the registration step may have matched by name.

    ``claude mcp get`` answers for any scope, so that is every scope that holds
    the name, and every scope that is there but could not be read: it may hold
    another server (#1905). Empty when Claude Code's config cannot be read.

    When STM cannot tell which project entry Claude Code uses for *cwd*, any
    project may be the one. Those entries can fail the check but not pass it
    alone, so they are left out when no other scope holds the name.
    """
    name = "memtomem-stm"
    client = _SETUP_RESOLVED_CLIENT.get()
    if client == "codex":
        snapshot = _capture_codex_registration() or {}
        transport = snapshot.get("transport")
        args = transport.get("args") if isinstance(transport, dict) else None
        if not (
            isinstance(transport, dict)
            and transport.get("type") == "stdio"
            and isinstance(transport.get("command"), str)
            and transport["command"]
            and isinstance(args, list)
            and all(isinstance(arg, str) for arg in args)
        ):
            return [_KeptEntry("Codex", None, None)]
        replaceable = _codex_restore_plan(snapshot).command is not None
        return [_KeptEntry("Codex", transport, "codex" if replaceable else None)]
    # Each file is read once: a second read could differ from the first (#1896).
    # Strictly: a client uses no entry of a file it refuses (#1909).
    config: dict[str, Any] = {}
    if client == "claude":
        claude_read = read_claude_global_config(strict=True)
        if claude_read.unread is not None:
            return []
        config = claude_read.data or {}
    doc, unread = _read_json_or_gap(cwd / ".mcp.json", strict=True)
    table, malformed = _table_or_gap(doc or {}, "mcpServers")
    # (where, its servers or ``None`` when unread, ``replace_with``)
    scopes: list[tuple[str, dict[str, Any] | None, str | None]] = [
        (".mcp.json (project)", None if unread or malformed else table, "json")
    ]
    other_projects: list[tuple[str, dict[str, Any] | None]] = []
    if client == "claude":
        table, malformed = _table_or_gap(config, "mcpServers")
        scopes.append(("Claude Code (user)", None if malformed else table, "claude"))
        projects, malformed = _table_or_gap(config, "projects")
        key = claude_project_key(cwd)
        # "Claude Code (project)", the discovery label, reads as .mcp.json.
        if malformed:
            scopes.append(("Claude Code (local scope)", None, None))
        elif key is not None:
            scopes.append(("Claude Code (local scope)", _project_servers(projects, key), None))
        else:
            other_projects = [
                (f"Claude Code (local scope of {path})", _project_servers(projects, path))
                for path in projects
            ]
    entries = [
        _KeptEntry(where, None if servers is None else servers[name], replace_with)
        for where, servers, replace_with in scopes
        if servers is None or name in servers
    ]
    if any(servers is not None and name in servers for _, servers, _ in scopes):
        entries += [
            _KeptEntry(where, None if servers is None else servers[name], None, True)
            for where, servers in other_projects
            if servers is None or name in servers
        ]
    return entries


def _project_servers(projects: dict[str, Any], key: str) -> dict[str, Any] | None:
    """The local-scope servers of ``projects[key]``; ``None`` when they are malformed."""
    slot, bad_slot = _table_or_gap(projects, key)
    servers, bad_servers = _table_or_gap(slot, "mcpServers")
    return None if bad_slot or bad_servers else servers


def _kept_entry_is_stm(entries: list[_KeptEntry]) -> bool:
    """Whether the ``memtomem-stm`` entry a registration kept is STM (#1877).

    The registration step matched it by name only, so every entry must hold
    STM, and finding none is a no. Codex is not an import source, so its entry
    is taken at its name.
    """
    if _SETUP_RESOLVED_CLIENT.get() == "codex":
        return True
    return bool(entries) and all(_holds_stm(entry.raw) for entry in entries)


# Every variable ``expanduser`` reads, on POSIX or Windows.
_HOME_ENV_NAMES = frozenset({"HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME"})


def _fold_env_name(text: str) -> str:
    """*text* as settings compares it: Windows upper-cases names first (``ı`` to ``I``)."""
    return text.upper().lower()


def _competing_config_path_names(env: Mapping[str, str]) -> list[str]:
    """The names in *env*, other than the canonical one, that can set the config path.

    Settings folds case and also reads the whole block from one variable.
    """
    folded = {_CONFIG_PATH_ENV.lower(), _PROXY_ENV_BLOCK.lower()}
    return [name for name in env if name != _CONFIG_PATH_ENV and _fold_env_name(name) in folded]


def _entry_env(raw: object) -> dict[str, str] | None:
    """A host entry's ``env``, empty when it has none; ``None`` when it is unusable."""
    env = raw.get("env") if isinstance(raw, dict) else ()
    if env is None:
        return {}
    if not isinstance(env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in env.items()
    ):
        return None
    return env


def _entry_args_usable(raw: object) -> bool:
    """Whether a host entry's ``args`` are absent or strings that do not name the config path.

    A wrapper can set the variable itself: ``env MEMTOMEM_STM_PROXY__…=… mms``.
    """
    args = raw.get("args") if isinstance(raw, dict) else None
    if args is None:
        return True
    return isinstance(args, list) and all(
        isinstance(arg, str) and _PROXY_ENV_BLOCK.lower() not in _fold_env_name(arg) for arg in args
    )


def _reads_proxy_config(raw: object, config_path: Path, *, ambient: bool = True) -> bool:
    """Whether a host entry is shown to start STM on *config_path*, an existing file (#1886).

    Accepts the shapes STM registers and refuses what it would have to resolve
    as settings does. An entry that names no config reads what its client
    passes on, else the default file. The client's environment is not known, so
    the default file and this process's variable must both be *config_path*.
    ``ambient=False`` leaves out the competing names of this process.
    """
    env = _entry_env(raw)
    if env is None or not isinstance(raw, dict):
        return False
    if _competing_config_path_names(env):
        return False
    if ambient and _competing_config_path_names(os.environ):
        return False
    if not _entry_args_usable(raw):
        return False
    stated = env.get(_CONFIG_PATH_ENV)
    default = str(_DEFAULT_CONFIG)
    paths = [stated] if stated else [default, os.environ.get(_CONFIG_PATH_ENV) or default]
    # As ``Path`` spells them: it turns ``./~/name`` into ``~/name``.
    if any(str(Path(path)).startswith("~") for path in paths) and any(
        name.upper() in _HOME_ENV_NAMES for name in env
    ):
        return False
    try:
        expanded = [Path(path).expanduser() for path in paths]
        # ``samefile`` opens the path as the server will; ``resolve()`` would
        # accept ``missing/../name``, which the server cannot open.
        return all(path.is_absolute() and os.path.samefile(path, config_path) for path in expanded)
    except (OSError, RuntimeError, ValueError):
        return False


# Discovery has said that project servers were not read; this check looked at them.
_EVERY_PROJECT_CHECKED = "STM cannot tell which project entry Claude Code uses here, so this check looked at every project"


def _echo_kept_with_other_config(unproven: list[_KeptEntry], config_path: Path) -> None:
    """Say why nothing was pruned beside these kept entries, and how to go on (#1886)."""
    click.echo(
        f"{_warn('Note:')} the imported servers' original client entries were left in place, "
        "because the kept 'memtomem-stm' registration is not known to read "
        f"{_disp(str(config_path))}, where they were imported:",
        err=True,
    )
    ambient = _competing_config_path_names(os.environ)
    if ambient:
        click.echo(
            f"  This environment sets {_disp(', '.join(ambient))}, which can change the config "
            "of a client started from it: unset it there first.",
            err=True,
        )
    for entry in unproven:
        if _reads_proxy_config(entry.raw, config_path, ambient=False):
            continue  # only this environment stands in the way
        if entry.raw is None:
            click.echo(
                f"  {entry.where}: the registration could not be read, or is not a stdio one with "
                "a command and a list of arguments. Look at it with `codex mcp get memtomem-stm`, "
                f"and have it start STM with {_CONFIG_PATH_ENV} set to that path",
                err=True,
            )
            continue
        edit = f"set {_CONFIG_PATH_ENV} in its env to that path, and remove any other setting of it"
        env = _entry_env(entry.raw)
        if env is None:
            edit = f"make its env a map of strings to strings, and {edit}"
        if not _entry_args_usable(entry.raw):
            edit += f"; make its args a list of strings that does not name {_PROXY_ENV_BLOCK}"
        # Only Claude Code's replacement starts from an empty env; the others
        # keep what is there, or refuse an env they cannot read.
        repaired = entry.replace_with == "claude" or (
            env is not None and not _competing_config_path_names(env)
        )
        if entry.replace_with is not None and repaired:
            command = _register_command_hint(entry.replace_with, config_path, replacing=True)
            edit = f"run {command}, or {edit}"
        if entry.other_project:
            edit = (
                f"{_EVERY_PROJECT_CHECKED}. This one may be right for its own checkout. "
                f"Only if it is used here, {edit}"
            )
        click.echo(for_stderr(f"  {_disp(entry.where)}: {edit}"), err=True)
    look = _shell_join(["mms", "prune", "--all", "--config", str(config_path), "--dry-run"])
    click.echo(for_stderr(f"  Then see what can be removed with: {look}"), err=True)


def _may_prune_beside_kept(kept: str | None, cwd: Path, config_path: Path) -> bool:
    """Whether the registration ``init`` kept, if any, allows a prune; says why when not.

    Reads the entries when called, so that it can be asked again after a prompt.
    """
    if kept is None:
        return True
    entries = _kept_entries(cwd) if kept == "memtomem-stm" else []
    kept_alias = kept == _REGISTRATION_ALIAS
    if kept_alias or not _kept_entry_is_stm(entries):
        reason = f"the server named '{kept}' may not be STM"
        failed = [entry for entry in entries if not _holds_stm(entry.raw)]
        unread = [_disp(e.where) for e in failed if e.raw is None and not e.other_project]
        if unread:
            reason += f" (what is under that name could not be read in {', '.join(unread)})"
        _echo_originals_left(reason, config_path, look_first=not kept_alias)
        others = [
            _disp(entry.where) + (" (could not be read)" if entry.raw is None else "")
            for entry in failed
            if entry.other_project
        ]
        if others:
            click.echo(
                f"  {_EVERY_PROJECT_CHECKED}. Not recognized as STM, and only a problem if used "
                f"here: {', '.join(others)}",
                err=True,
            )
        return False
    unproven = [entry for entry in entries if not _reads_proxy_config(entry.raw, config_path)]
    if unproven:
        _echo_kept_with_other_config(unproven, config_path)
        return False
    return True


def _leave_out_own_registration(
    imported_candidates: list[_DiscoveredCandidate],
    cwd: Path,
    *,
    config_path: Path,
    data: dict[str, Any],
) -> list[_DiscoveredCandidate]:
    """The candidates without the slots STM's registration has taken (#1877).

    They were discovered before the registration, and an imported server named
    ``memtomem-stm`` can have been replaced by STM's own entry since. Its slots
    are read again, and only those that still hold the original stay, so that
    the prune and its hints never name STM's entry. Reading the files covers
    two paths to one file, which a record of what was replaced would not.

    An original that is gone from its slot is backed up and marked pruned here,
    as the prune would have done. If the backup fails it is not marked.
    """
    name = "memtomem-stm"
    if not any(cand.name == name for cand in imported_candidates):
        return imported_candidates
    now = {source.spec.label: source.servers for source in _discovered_sources(cwd)}
    remaining: list[_DiscoveredCandidate] = []
    replaced: list[tuple[str, str]] = []
    pruned_at = utc_now_iso()
    for cand in imported_candidates:
        if cand.name != name:
            remaining.append(cand)
            continue
        originals = []
        for reg in cand.registrations:
            held = now.get(reg.source, {}).get(name)
            if held == reg.raw and not _holds_stm(held):
                originals.append(reg)
        if originals:
            conflicts = tuple(
                c for c in cand.conflicts if not _holds_stm(now.get(c.source, {}).get(name))
            )
            remaining.append(
                replace(originals[0], duplicates=tuple(originals[1:]), conflicts=conflicts)
            )
        for reg in cand.registrations:
            # Taken by STM, or gone: a failed add that fell back to .mcp.json
            # leaves the slot it removed empty. A table that is missing or
            # could not be read says neither.
            table = now.get(reg.source)
            if table is None or (name in table and not _holds_stm(table[name])):
                continue
            ok, err = _append_pruned_backup(name, reg.source_ref, reg.raw, pruned_at)
            if ok:
                replaced.append((name, reg.source))
            else:
                click.echo(
                    f"{_warn('Warning:')} the original '{name}' entry is no longer in {reg.source} "
                    f"and could not be backed up: {_disp(err or '')}",
                    err=True,
                )
    if _mark_pruned_sources(data["upstream_servers"], imported_candidates, replaced, pruned_at):
        _save(config_path, data)
    return remaining


def _report_prune_results(
    pruned: list[tuple[str, str]],
    failed: list[tuple[str, str, str]],
    *,
    config_path: Path,
    quiet_success: bool = False,
) -> bool:
    """Print the prune outcome — shared by ``_handle_source_prune`` and the
    ``prune`` command so the operator-facing wording cannot drift between
    them. Returns ``True`` when any removal failed (the command path exits
    non-zero on that). ``quiet_success`` (the ``--json`` path) skips the
    stdout success block — the JSON payload carries it — while the stderr
    failure diagnostics still print."""
    if pruned and not quiet_success:
        click.echo("")
        click.echo(f"{_ok('Removed from source client(s):')}")
        for name, src in pruned:
            click.echo(f"  {_disp(name)} — {src}")

    if failed:
        # Visual separator: stdout in human mode, but it must not precede
        # the JSON document in --json mode — stdout carries exactly one
        # JSON object there (json.loads tolerates leading whitespace, so a
        # naive parse test would not catch this).
        click.echo("", err=quiet_success)
        click.echo(
            f"{_warn('Warning:')} could not remove {len(failed)} direct registration(s):",
            err=True,
        )
        for name, src, err in failed:
            # ``err`` is whatever the host client's CLI wrote to stderr —
            # arbitrary text from a subprocess, not a value from our config.
            click.echo(f"  {_disp(name)} ({src}): {_disp(err)}", err=True)
        click.echo("", err=True)
        click.echo("To remove them manually:", err=True)
        for name, src, _ in failed:
            step = _source_removal_hint_for(name, src, config_path)
            click.echo(f"  {for_stderr(step)}", err=True)
    return bool(failed)


def _one_stored_table(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Whether two ``_DiscoveredSource.locator`` values name one stored table.

    One table is the same JSON slot of the same file. The files are compared
    as :func:`_proxy_config_alias` compares two paths and not as strings: on a
    case-insensitive filesystem, a link to a case variant of a path resolves
    to another string for the same file. So a hard link counts as one file,
    and so does an answer of ``unknown``: on a yes the caller leaves the
    entry alone, and on a no it can remove it.
    """
    if not first or not second or first[1:] != second[1:]:
        return False
    if first == second:
        return True
    return _proxy_config_alias(Path(first[0]), Path(second[0]))[0] != "no"


def _find_dual_registered(
    stm_upstreams: dict[str, dict[str, Any]], cwd: Path
) -> list[_DiscoveredCandidate]:
    """Return source-client candidates whose name **and identity** match an STM upstream.

    Name alone isn't enough: a user can register an unrelated server under
    the same name in a source client (a different command, URL, args,
    ``env`` or ``headers``) and would reasonably expect ``mms prune`` not to
    touch it. Mirrors the dedup
    logic :func:`_add_from_clients` uses in the other direction (name +
    :func:`_same_server` match), so the two sides of the import↔prune
    round-trip agree on what "the same server" means.

    Both operands can also state an identity this build cannot read — a
    checkout-scoped ``origin`` it cannot resolve on the registered side, an
    ``env`` / ``headers`` block that is not a mapping on either — and both
    fail closed here, because this is the destructive direction (#984).

    An entry with no extractable signature (missing command / URL) is a
    degraded match: we still include it on a name hit rather than silently
    dropping it, since refusing to prune would surprise users who onboarded
    via ``init`` and never edited the entry.

    Each duplicate discovery recorded is compared with the upstream as well. A
    first registration that states no checkout matches any, so it can hold a
    duplicate of this checkout while the upstream runs in another; that one is
    returned as a conflict (#1918). The returned shape matches
    :func:`_discover_candidates` so callers can pass the result directly to
    :func:`_prune_imported_candidates` / the ``_handle_source_prune`` machinery.
    """
    all_candidates = _discover_candidates(cwd)
    dual: list[_DiscoveredCandidate] = []
    for cand in all_candidates:
        name = cand.name
        if name not in stm_upstreams:
            continue
        # Both sides have a signature and they differ → intentionally distinct
        # servers sharing a name. Skip rather than prune the unrelated entry.
        stm_identity = _stm_identity_entry(stm_upstreams[name])
        if stm_identity is None:
            # The entry claims a checkout nothing here can resolve. Refuse
            # rather than fall back to the name, which is the whole reason
            # this function compares identities at all.
            continue
        if cand.identity_unreadable:
            # Mirror of the refusal above on the host operand: the entry
            # states an ``env`` / ``headers`` block normalization erased, so
            # the candidate identity compared here is not the host entry's.
            # Deleting on that comparison destroys the only copy of the value
            # the block held (#984).
            continue
        if _same_server(stm_identity, _candidate_identity_entry(cand, cwd)) is False:
            continue
        # Discovery compared the duplicates with ``cand``, not with the upstream.
        others = [
            dup
            for dup in cand.duplicates
            if _same_server(stm_identity, _candidate_identity_entry(dup, cwd)) is False
        ]
        if others:
            cand = replace(
                cand,
                duplicates=tuple(dup for dup in cand.duplicates if dup not in others),
                conflicts=(
                    *cand.conflicts,
                    *(_ConflictRecord(dup.source, dup.source_ref, dup.locator) for dup in others),
                ),
            )
        # One stored entry can be read through two sources: a config that is a
        # link to another, or ``~/.cursor/mcp.json`` from ``$HOME``. Read
        # through one it can match the upstream, and through the other be a
        # different server. It is then left alone, like any entry that is a
        # different server: the registration is dropped. While another
        # registration of the name is left, the conflict row is the one thing
        # said about the entry; with none left the name is skipped, and no
        # row is printed for it (#1922).
        held = [conflict.locator for conflict in cand.conflicts if conflict.locator]
        if held:
            kept = [
                reg
                for reg in cand.registrations
                if not any(_one_stored_table(reg.locator, locator) for locator in held)
            ]
            if not kept:
                continue
            cand = replace(kept[0], duplicates=tuple(kept[1:]), conflicts=cand.conflicts)
        dual.append(cand)
    return dual


def _suggest_prefix(name: str, taken: set[str]) -> str:
    """Derive a default prefix from a server name.

    Always satisfies :func:`prefixes.prefix_format_error` — the
    non-interactive import path (``add --from-clients --all/--select``)
    saves the suggestion with no operator to re-prompt, so an invalid one
    would strand the user with a config the runtime refuses to load.
    Underscore runs collapse with ``_{2,}`` rather than a single
    ``replace("__", "_")`` pass, which leaves ``__`` behind on odd-length
    runs (``a___b`` → ``a__b``). Avoids clashing with prefixes already
    chosen in the current run.
    """
    base = re.sub(r"[^a-zA-Z0-9_]", "_", name).strip("_") or "srv"
    if not base[0].isalpha():
        base = "s_" + base
    base = re.sub(r"_{2,}", "_", base)
    candidate = base
    n = 2
    while candidate in taken:
        candidate = f"{base}{n}"
        n += 1
    return candidate


def _auto_prefix(name: str, taken: set[str], warnings: list[str]) -> str:
    """Prefix for the non-interactive import path — no prompt, no re-prompt.

    The interactive flow leans on :func:`_prompt_prefix`'s loop to catch a
    suggestion that is too long for the ``<client>__<prefix>__<tool>`` tool
    name budget (#261); with nobody at the keyboard the same rule has to
    hold up front, so an over-budget suggestion is truncated rather than
    saved or refused. Truncation happens on the *base*, before the
    collision suffix is re-applied, so the shortened value stays unique.

    How much room that suffix needs is not known before a base is chosen: it
    widens with the number of servers already truncated onto the same base, so
    the fixed two-character reservation held only to ``base99`` and let the
    hundredth collision overflow (#825). The reservation stays — it is what
    every sub-100 case resolves on, and widening it by default would spend
    tool-name budget nothing asks for — but it now gives up one further
    character at a time for as long as the suffixed value overflows. Stepping
    by one never skips a base length that would have fit.

    One case has no answer to give: when ``prefix_hard_limit()`` is itself
    near zero — reachable only by pointing ``MMS_CLIENT_SERVER_NAME`` at an
    absurdly long client-side name — a single collision suffix cannot fit
    under it. The loop stops at a one-character base and returns a value the
    warning below reports as over-budget, which is the same thing the fixed
    reservation did there.
    """
    hard_limit = tool_name_budget.prefix_hard_limit()
    prefix = _suggest_prefix(name, taken)
    if len(prefix) > hard_limit:
        full = _suggest_prefix(name, set())
        room = max(hard_limit - 2, 1)
        while True:
            base = full[:room].rstrip("_") or "srv"
            prefix = _suggest_prefix(base, taken)
            if len(prefix) <= hard_limit or room <= 1:
                break
            room -= 1
    warn_at = tool_name_budget.prefix_warn_threshold()
    if len(prefix) > warn_at:
        max_tool = tool_name_budget.TOOL_NAME_LIMIT - tool_name_budget.overhead() - len(prefix)
        warn_msg = (
            f"prefix '{prefix}' ({len(prefix)} chars) leaves only {max_tool} chars for "
            "upstream tool names — longer ones will be silently dropped by clients. "
            "Re-register the server with a shorter --prefix, or register STM as 'mms' "
            "in your client config. Proceeding."
        )
        click.echo(f"{_warn('Warning:')} {warn_msg}", err=True)
        warnings.append(warn_msg)
    return prefix


def _parse_selection(raw: str, count: int) -> list[int] | None:
    """Parse ``"1,3,5"`` / ``"all"`` / ``""`` / ``"none"`` into 0-based indices.

    Returns ``None`` on parse error so the caller can reprompt. Empty input
    and ``"none"`` yield ``[]`` (explicit skip). Used as the non-TTY fallback
    for :func:`_pick_imports`; interactive TTY sessions use the checkbox UI.
    """
    text = raw.strip().lower()
    if text in ("", "none", "skip", "n"):
        return []
    if text in ("all", "a", "*"):
        return list(range(count))
    picks: list[int] = []
    for tok in text.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if not tok.isdigit():
            return None
        idx = int(tok) - 1
        if idx < 0 or idx >= count:
            return None
        if idx not in picks:
            picks.append(idx)
    return picks


def _should_use_tui() -> bool:
    """Gate for the interactive checkbox UI.

    Disabled when:
    * stdin isn't a TTY (CliRunner tests, shell pipes, CI) — there's no way
      to read arrow-key escape sequences, so fall back to comma-number input.
    * ``MMS_NO_TUI`` is set — explicit opt-out for users who pipe answers
      from scripts or hit terminal-compatibility issues.
    """
    if os.environ.get("MMS_NO_TUI"):
        return False
    return bool(sys.stdin.isatty())


# Sentinel values returned by the questionary.select loop in addition to
# integer indices. Distinct from any valid index so a dict-based toggle set
# can't collide.
_TUI_CONFIRM = "__confirm__"
_TUI_CANCEL = "__cancel__"


def _tui_style() -> Any:
    """High-contrast style for the import-selector prompt.

    questionary's built-in palette is conservative and can read as
    near-default in themed terminals (Ghostty, iTerm2 with custom color
    schemes, etc.), making the active-row "bar" indistinct. Using
    ``ansi*`` color names keeps us in the user's own terminal palette —
    so bright cyan actually IS that terminal's bright cyan, whatever the
    theme has redefined it to be.

    Deliberately *does not* style ``class:selected``. questionary's
    ``select()`` applies that class to the choice matching ``default=``
    (used here to preserve cursor position across re-renders), so
    colouring it ends up looking like a persistent highlight on the
    last-toggled row — the exact bug reported. Check-state is already
    conveyed by the ``[v]``/``[ ]`` marker in the title; we don't need
    a second visual channel for it.
    """
    from questionary import Style

    return Style(
        [
            ("qmark", "fg:ansibrightblue bold"),
            ("question", "bold"),
            ("pointer", "fg:ansibrightcyan bold"),
            ("highlighted", "fg:ansibrightcyan bold"),
            ("separator", "fg:ansibrightblack"),
            ("instruction", "fg:ansibrightblack"),
            ("answer", "fg:ansigreen bold"),
        ]
    )


def _pick_imports_tui(candidates: list[_DiscoveredCandidate]) -> list[int]:
    """Enter-to-toggle select loop with explicit Confirm / Cancel.

    Chose this over ``questionary.checkbox`` after user feedback:
    checkbox's space-to-toggle + enter-to-confirm is technically standard
    but non-obvious on first exposure (and the default ``●``/``○`` glyphs
    are visually ambiguous). The select-loop instead matches the mental
    model "press enter on what I want, scroll down to Confirm when done,"
    with explicit ``[v]``/``[ ]`` markers in the choice titles.

    Returns sorted 0-based indices. ``[]`` on Cancel or empty Confirm —
    the caller treats either as "user declined to import anything,
    abort the wizard without saving."
    """
    import questionary

    picks: set[int] = set()
    cursor: object = 0

    while True:
        choices: list[Any] = []
        for i, c in enumerate(candidates):
            marker = "[v]" if i in picks else "[ ]"
            title = (
                f"{marker}  {_disp(c.name):<18}  "
                f"{_format_candidate_detail(c.entry)}  — from {c.source}"
            )
            choices.append(questionary.Choice(title=title, value=i))
        choices.append(questionary.Separator())
        choices.append(
            questionary.Choice(
                title=f"Confirm — import {len(picks)} server(s)",
                value=_TUI_CONFIRM,
            )
        )
        choices.append(questionary.Choice(title="Cancel", value=_TUI_CANCEL))

        # questionary's stubs declare ``default: str | Choice | dict | None``
        # but the runtime matches on equality against Choice.value, so our
        # int-or-sentinel cursor works fine. Ignore the type mismatch rather
        # than muddy the cursor's declared type to suit the stub.
        #
        # ``use_jk_keys`` + ``use_emacs_keys`` are enabled as backup bindings
        # in case arrow-key events don't reach the TUI (Ghostty keybindings,
        # tmux prefix collisions, etc.) — j/k and Ctrl-N/Ctrl-P are the
        # conventional fallbacks and cost nothing to leave on.
        result = questionary.select(
            "Select servers to import (↑↓ or j/k to move, Enter toggles, scroll to Confirm):",
            choices=choices,
            default=cursor,  # type: ignore[arg-type]
            style=_tui_style(),
            use_arrow_keys=True,
            use_jk_keys=True,
            use_emacs_keys=True,
        ).ask()

        if result is None or result == _TUI_CANCEL:
            return []
        if result == _TUI_CONFIRM:
            return sorted(picks)
        # Integer index → toggle and keep the cursor in place so the next
        # render starts on the row the user just acted on (no disorienting
        # jump to the top).
        cursor = result
        if result in picks:
            picks.remove(result)
        else:
            picks.add(result)


def _pick_imports(candidates: list[_DiscoveredCandidate]) -> list[int]:
    """Prompt the user to choose which discovered candidates to import.

    TTY → :func:`_pick_imports_tui` (enter-to-toggle loop). Non-TTY → the
    comma-number prompt below, with reprompt on parse error so a
    fat-finger entry doesn't silently abort the wizard.
    """
    if _should_use_tui():
        return _pick_imports_tui(candidates)

    while True:
        raw = click.prompt(
            "Select servers to import (e.g. '1,3', 'all', or empty to skip)",
            type=str,
            default="",
            show_default=False,
        )
        picks = _parse_selection(raw, len(candidates))
        if picks is not None:
            return picks
        click.echo(
            f"  {_warn('Invalid:')} use comma-separated numbers 1..{len(candidates)}, "
            "'all', or leave blank."
        )


_Signature = tuple[str, str, tuple[str, ...], tuple[tuple[str, str], ...]]
"""``(transport, command|url, args, env|headers)`` — see :func:`_server_signature`."""


def _identity_env(value: Any) -> tuple[tuple[str, str], ...]:
    """A stdio entry's ``env`` as identity compares it: normalized, sorted.

    Mirrors :func:`_normalize_client_entry` so an imported entry stays
    identical to the host row it came from: keys in ``_DANGEROUS_ENV_KEYS``
    are dropped (import never carries them, so comparing them would make
    every imported entry a stranger to its own source), non-``str`` keys are
    ignored and values are ``str``-coerced (a host JSON ``8080`` and a config
    ``"8080"`` are one setting). Absent, ``None``, empty and *non-dict* all
    normalize to ``()``; a non-dict is refused one layer up, on the entry, by
    :func:`_stm_identity_entry` — this function stays lenient because its
    remaining reader is the ``unresolved_signatures`` list, where the empty
    tuple is the conservative answer.

    The dangerous-key filter is a deliberate hole: two host rows differing
    only in, say, ``LD_PRELOAD`` compare equal here. Neither value would
    survive an import, the verbatim entry is still kept in ``origin.original``
    and the prune backup log, and ``mms eject`` deep-equals the raw entry
    before releasing an STM registration.

    Env keys are case-sensitive (POSIX); only the dangerous-key test folds
    case, as the normalizer's does.
    """
    if not isinstance(value, dict):
        return ()
    return tuple(
        sorted(
            (str(k), str(v))
            for k, v in value.items()
            if isinstance(k, str) and k.upper() not in _DANGEROUS_ENV_KEYS
        )
    )


def _identity_headers(value: Any) -> tuple[tuple[str, str], ...]:
    """An HTTP entry's ``headers`` as identity compares them.

    Like :func:`_identity_env` minus the dangerous-key filter, which the
    header path deliberately does not have (a header named ``PATH`` is legal
    — see ``mms add --header``). Header *names* are case-insensitive
    (RFC 9110), so they fold to lower case; values are compared exactly.
    """
    if not isinstance(value, dict):
        return ()
    pairs = ((str(k).lower(), str(v)) for k, v in value.items() if isinstance(k, str))
    return tuple(sorted(pairs))


def _server_signature(cfg: dict[str, Any]) -> _Signature | None:
    """Best-effort content signature for dedup between discovered + registered.

    Same ``(transport, command, args, env)`` or ``(transport, url, (),
    headers)`` → assume the user already imported this server under a
    different name. Returns ``None`` when the entry is missing the
    identifying field (caller falls back to name-based match only).

    ``env`` / ``headers`` are part of it: the same command line against a
    different database, tenant or token is a different server, and treating
    two such registrations as one made ``mms prune`` delete a host entry
    holding configuration nothing else held (#983). They are compared in the
    normalized form :func:`_identity_env` / :func:`_identity_headers`
    produce, and only ever compared — no caller renders a signature.

    Fixed arity so the tuple has one concrete type and no slot is ambiguous;
    an HTTP entry carries an empty ``args`` slot.

    A stdio ``cwd`` is deliberately NOT part of the tuple: compare entries
    with :func:`_same_server`, which folds cwd in only when both sides record
    one. Putting it here would make the tuple unequal whenever one side has a
    cwd and the other cannot — see that function for why that is every host
    row.
    """
    transport = cfg.get("transport", "stdio")
    if transport == "stdio":
        cmd = cfg.get("command", "") or ""
        if not cmd:
            return None
        args = cfg.get("args") or []
        if not isinstance(args, list):
            args = []
        return ("stdio", cmd, tuple(str(a) for a in args), _identity_env(cfg.get("env")))
    url = cfg.get("url", "") or ""
    if not url:
        return None
    return (transport, url, (), _identity_headers(cfg.get("headers")))


def _same_server(a: dict[str, Any], b: dict[str, Any]) -> bool | None:
    """Whether two upstream-shaped entries name the same server.

    ``None`` when either side has no :func:`_server_signature` (the caller
    decides what a name-only hit means); otherwise signature equality —
    which covers ``env`` / ``headers`` (#983) — plus, for stdio, ``cwd``
    equality **only when both sides declare one**.

    ``cwd`` sits outside the signature and ``env`` / ``headers`` sit inside
    it for the same reason: a host row *cannot express* a cwd, so requiring
    one on both sides compares a field only one operand can fill, while both
    operands do state env and headers and "absent equals empty" is a
    well-defined answer for them.

    The asymmetry is the point. ``_normalize_client_entry`` never emits a
    ``cwd``, so a host row and any candidate built from one carry none; a
    cwd exists only on the STM side (hand-edited ``stm_proxy.json``, or the
    checkout ``_discover_candidates`` materializes for a Cursor-project
    import) and on that same Cursor-project candidate. Requiring it on both
    sides made every cwd-bearing STM entry a stranger to its own host row:
    ``mms prune foo`` reported it "not dual-registered" and
    ``add --from-clients`` stopped skipping it (#955 review). Two recorded
    cwds that differ are still two servers — identical relative commands in
    different checkouts, the case cwd was added to identity for.
    """
    sig_a = _server_signature(a)
    sig_b = _server_signature(b)
    if sig_a is None or sig_b is None:
        return None
    if sig_a != sig_b:
        return False
    if sig_a[0] != "stdio":
        return True
    cwd_a = a.get("cwd")
    cwd_b = b.get("cwd")
    if cwd_a is None or cwd_b is None:
        return True
    return str(cwd_a) == str(cwd_b)


def _add_from_clients(
    config_path: Path,
    *,
    validate: bool,
    validate_timeout: int,
    prune: bool = False,
    select_all: bool = False,
    select_names: tuple[str, ...] = (),
    allow_project_configs: bool = False,
    save_unverified: bool = False,
    as_json: bool = False,
) -> None:
    """Bulk-import path for ``mms add --from-clients``.

    Reuses init's discovery + selection + prefix-prompt helpers. Difference
    from init: merges into an existing config (rather than creating one) and
    filters out candidates that match servers already registered, so the
    selection only shows *new* options.

    ``select_all`` / ``select_names`` (#817) replace both prompts with a
    scripted contract: the selection comes from the flag, each prefix from
    :func:`_auto_prefix`. That mode never prompts — not for the selection,
    not for a prefix, not for the post-import prune — even on a TTY, because
    a caller who named the servers on the command line has nobody waiting to
    answer. ``as_json`` then serializes the outcome; there every human line
    goes to stderr so stdout carries exactly one document.
    """
    noninteractive = select_all or bool(select_names)
    resolved, _ = _examine_cli_config(config_path, json_action="add" if as_json else None)

    def info(message: str = "") -> None:
        """Human-facing line: stdout normally, stderr under ``--json``."""
        click.echo(message, err=as_json)

    def emit(
        imported_rows: list[dict[str, Any]],
        skipped: list[dict[str, str]],
        warnings: list[str],
        prune_result: dict[str, Any] | None = None,
    ) -> None:
        if not as_json:
            return
        _echo_json(
            {
                "action": "add",
                "ok": True,
                "mode": "from_clients",
                "config_path": str(resolved),
                "imported": imported_rows,
                "skipped": skipped,
                "validated": validate,
                "warnings": warnings,
                "prune": prune_result,
                **_plugin_bypass_json(plugin_bypass),
                "codex_extra_servers": codex_extras,
            }
        )

    data = _load(config_path, json_action="add" if as_json else None)
    servers: dict[str, Any] = data.setdefault("upstream_servers", {})
    skipped: list[dict[str, str]] = []
    warnings_json: list[str] = []

    discovery_cwd = Path.cwd()
    all_candidates = _discover_candidates(discovery_cwd)
    _echo_claude_config_gap(discovery_cwd, err=as_json)
    plugin_bypass = _plugin_bypass_servers(discovery_cwd)
    _echo_plugin_bypass(plugin_bypass, err=as_json)
    from memtomem_stm.cli.host_bypass import codex_extra_servers, echo_codex_extras

    codex_extras = codex_extra_servers(discovery_cwd, known=())
    echo_codex_extras(codex_extras, err=as_json)

    if select_names:
        # Resolve the requested names against *everything* discovered, not
        # just the importable remainder: a name no client advertises is a
        # typo, and a typo must not half-succeed by importing the names that
        # did resolve. Checked before any write.
        discovered = {cand.name for cand in all_candidates}
        unknown = [n for n in dict.fromkeys(select_names) if n not in discovered]
        if unknown:
            available = sorted(discovered)
            msg = (
                f"--select named server(s) not found to import: {', '.join(unknown)}. "
                f"Discovered: {', '.join(available) if available else '(none)'}"
            )
            click.echo(f"{_err('Error:')} {_disp(msg)}", err=True)
            click.echo("  An entry for STM or its LTM server is left out of the scan.", err=True)
            plugin_servers = {row.server for row in plugin_bypass}
            for name in unknown:
                if name in plugin_servers:
                    click.echo(
                        f"  {_disp(name)} is registered by a Claude Code plugin, "
                        "which STM does not import; see the note above.",
                        err=True,
                    )
                if name in (codex_extras or []):
                    click.echo(
                        f"  {_disp(name)} is registered in Codex but absent from this command's "
                        "config-file scan, which STM does not import; see the note above.",
                        err=True,
                    )
            if as_json:
                _json_fail(
                    "add",
                    "unknown_server",
                    msg,
                    unknown=unknown,
                    available=available,
                    **_plugin_bypass_json(plugin_bypass),
                    codex_extra_servers=codex_extras,
                )
            sys.exit(1)
        requested = set(select_names)
        all_candidates = [cand for cand in all_candidates if cand.name in requested]

    if not all_candidates:
        # Plugin servers were just reported above; "none found" alone would
        # contradict that note, so name what was searched as importable.
        found = "No importable MCP servers" if plugin_bypass or codex_extras else "No MCP servers"
        info(f"{found} found in Claude Desktop / Code / Cursor / .mcp.json.")
        info(
            "For a Codex-only stdio definition, preview it with `mms import --from codex`, "
            "then select it with `mms project enable` and preview `mms project route`."
        )
        info("Use `mms add <NAME> --prefix ... --command ...` to register one manually.")
        emit([], skipped, warnings_json)
        return

    existing_names = set(servers.keys())
    # Compared pairwise through ``_same_server`` rather than against a set of
    # signatures: identity folds in a stdio ``cwd`` when both sides record
    # one, which a shared key cannot express (#955 review).
    #
    # An entry whose origin claims a checkout nothing here can resolve — or
    # whose ``env`` / ``headers`` block is present but unreadable — is held
    # apart rather than dropped. Dropping it was fail-OPEN for this direction:
    # a genuine alias of that same server would import again, and two upstream
    # entries pointing at one server means the proxy starts or dials it twice
    # and advertises its tools twice (#955 review 4). It cannot be treated as a
    # match either — which checkout it belongs to is exactly what is unknown —
    # so a candidate sharing its base signature is declined with a reason the
    # operator can act on, instead of being silently duplicated or silently
    # skipped. The comparison against those entries drops the env/headers
    # slot the rest of identity gained in #983 only when that slot is what
    # cannot be read; an entry whose origin alone is broken still compares
    # on it.
    existing_identities: list[dict[str, Any]] = []
    unresolved_signatures: list[_Signature] = []
    unresolved_base_signatures: list[tuple[str, str, tuple[str, ...]]] = []
    for cfg in servers.values():
        if not isinstance(cfg, dict):
            continue
        identity = _stm_identity_entry(cfg)
        if identity is not None:
            existing_identities.append(identity)
        elif (sig := _server_signature(cfg)) is not None:
            # Which part of the entry is unreadable decides how much of the
            # signature can still speak. An unreadable ``origin`` leaves only
            # the checkout unknown, so ``env`` / ``headers`` still separate
            # servers and the full tuple applies. An unreadable ``env`` or
            # ``headers`` block leaves that slot itself unknown, so the
            # comparison drops to the base signature — keeping the slot there
            # would let a candidate that merely states an env the broken
            # entry cannot state slip past as "not the same", the fail-open
            # this list exists to close (#955 review 4, #983).
            if _identity_fields_unreadable(cfg):
                unresolved_base_signatures.append(sig[:3])
            else:
                unresolved_signatures.append(sig)

    new_candidates: list[_DiscoveredCandidate] = []
    for cand in all_candidates:
        cand_name = cand.name
        entry = cand.entry
        if cand_name in existing_names:
            click.echo(
                f"  {_warn('Skipping:')} '{_disp(cand_name)}' — already registered.",
                err=True,
            )
            skipped.append({"name": cand_name, "reason": "already_registered"})
            continue
        if cand.identity_unreadable:
            # The host operand's mirror of ``ambiguous_identity`` below. The
            # normalizer erased the block, so importing would adopt a server
            # stripped of settings its host entry states, and calling it a
            # duplicate of a no-env upstream would claim an identity nothing
            # established. Decline with the fix to make (#984).
            click.echo(
                f"  {_warn('Skipping:')} '{_disp(cand_name)}' — its host entry has an "
                "`env` or `headers` block that is not a mapping, so STM cannot tell "
                "which server it names. Fix that block in the client config, or add "
                "this one with `mms add`.",
                err=True,
            )
            skipped.append({"name": cand_name, "reason": "ambiguous_identity"})
            continue
        identity = _candidate_identity_entry(cand, discovery_cwd)
        if any(_same_server(identity, cfg) for cfg in existing_identities):
            click.echo(
                f"  {_warn('Skipping:')} '{_disp(cand_name)}' — matches an existing server "
                "by command/url and env/headers.",
                err=True,
            )
            skipped.append({"name": cand_name, "reason": "duplicate_signature"})
            continue
        cand_sig = _server_signature(identity)
        if cand_sig is not None and (
            cand_sig in unresolved_signatures or cand_sig[:3] in unresolved_base_signatures
        ):
            click.echo(
                f"  {_warn('Skipping:')} '{_disp(cand_name)}' — an existing server runs the "
                "same command but records an origin, `env` or `headers` block this build "
                "cannot read, so STM cannot tell whether it is the same server. Fix that "
                "entry in the config, or add this one with `mms add`.",
                err=True,
            )
            skipped.append({"name": cand_name, "reason": "ambiguous_identity"})
            continue
        new_candidates.append(cand)

    if not new_candidates:
        # Nothing left to offer. Not an error: re-running the same scripted
        # import has to stay idempotent. ``already_registered`` and
        # ``duplicate_signature`` both mean the server IS registered here —
        # under this name or another — so the original wording holds. Only
        # ``ambiguous_identity`` makes it false: those servers were declined,
        # not adopted, and claiming otherwise contradicts the remediation
        # printed a line earlier (#955 review 5).
        if any(row["reason"] == "ambiguous_identity" for row in skipped):
            info("No discovered servers were imported — see the notes above.")
        else:
            info("All discovered servers are already registered.")
        emit([], skipped, warnings_json)
        return

    if noninteractive:
        picks = list(range(len(new_candidates)))
    else:
        click.echo(_hdr(f"Found {len(new_candidates)} new MCP server(s) to import:"))
        for i, cand in enumerate(new_candidates, 1):
            click.echo(
                f"  {i:>2}. {_disp(cand.name):<18} {_format_candidate_detail(cand.entry)}"
                f"    — from {cand.source}{_overlap_hint(cand)}"
            )
        click.echo("")
        picks = _pick_imports(new_candidates)

        if not picks:
            click.echo("")
            click.echo(f"{_ok('No servers selected.')} Config unchanged.")
            return

    selected_candidates = [new_candidates[i] for i in picks]
    repo_local = [cand for cand in selected_candidates if cand.is_repo_local]
    if repo_local and not allow_project_configs:
        names = [cand.name for cand in repo_local]
        msg = project_local_gate_message([_disp(name) for name in names])
        click.echo(f"{_err('Error:')} {msg}", err=True)
        if as_json:
            _json_fail(
                "add",
                "project_config_ack_required",
                msg,
                exit_code=2,
                names=names,
            )
        raise SystemExit(2)

    # Seed the "taken prefixes" set with what's already in the config so
    # suggestions don't collide with prior registrations.
    used_prefixes: set[str] = {p for srv_cfg in servers.values() if (p := srv_cfg.get("prefix"))}
    imported: dict[str, dict[str, Any]] = {}
    imported_rows: list[dict[str, Any]] = []
    imported_at = utc_now_iso()
    info("")
    for idx in picks:
        cand = new_candidates[idx]
        if noninteractive:
            prefix = _auto_prefix(cand.name, used_prefixes, warnings_json)
        else:
            # Escape the value, never the styled result: ``_hdr`` wraps this
            # line in a bold SGR span whose own escapes must stay real (#755).
            click.echo(_hdr(f"Configuring '{_disp(cand.name)}'"))
            suggested = _suggest_prefix(cand.name, used_prefixes)
            prefix = _prompt_prefix(default=suggested, taken=used_prefixes)
        used_prefixes.add(prefix)
        try:
            origin = _build_origin(cand, imported_at)
        except _OriginUnrecordable as exc:
            # Abort rather than skip: the operator picked this server, and
            # ``--prune`` acts on the imported set, so a quiet partial import
            # would prune the rest and report success (#1280).
            click.echo(f"{_err('Error:')} {_disp(str(exc))}.", err=True)
            if as_json:
                _json_fail("add", exc.code, str(exc), names=[cand.name])
            raise SystemExit(1) from exc
        entry = {"prefix": prefix, **cand.entry, "origin": origin}
        imported[cand.name] = entry
        imported_rows.append(
            {"name": cand.name, "prefix": prefix, "source": cand.source, "server": None}
        )

    if len(imported) == 1 and not noninteractive:
        name, entry = next(iter(imported.items()))
        info(
            f"Preview: add {_disp(name)} as {_disp(entry['prefix'])}__… in {_disp(str(resolved))}."
        )
        if _stdin_is_tty() and not click.confirm("Save this upstream to STM?", default=True):
            info("Import cancelled.")
            return

    # Before the probe, which can start the servers: `_save` would refuse
    # this path, or a config it cannot serialize, only after it ran (#1716, #1887).
    _refuse_claude_config_path(resolved)
    servers.update(imported)
    _config_text(config_path, data)
    if validate:
        info("")
        info(f"Validating {len(imported)} server(s) (timeout={validate_timeout}s)...")
        probes = asyncio.run(_probe_servers(imported, validate_timeout))
        rows_by_name = {row["name"]: row for row in imported_rows}
        failed_probes: list[tuple[str, StagedProbeResult]] = []
        for n, probe in probes.items():
            rows_by_name[n]["reachable"] = probe.connected
            rows_by_name[n]["tools_reachable"] = probe.tools if probe.connected else None
            if probe.connected:
                info(
                    f"  {_ok('Reachable:')} {_disp(n)} — {probe.tools} tool(s)"
                    f"{probe.nonconforming_note}."
                )
            else:
                failed_probes.append((n, probe))
                # One message string for both surfaces so the stderr wording
                # and the --json ``warnings`` entry cannot fork.
                warn_msg = f"{n} — probe failed: {probe.error or ''}"
                warnings_json.append(warn_msg)
                click.echo(f"  {_warn('Warning:')} {_disp(warn_msg)}", err=True)
        if failed_probes and not save_unverified:
            names = [name for name, _probe in failed_probes]
            msg = f"validation failed for {len(names)} server(s); no imported servers were saved"
            click.echo(f"{_err('Error:')} {_disp(msg)}.", err=True)
            click.echo(
                "  Fix connectivity and retry, or explicitly pass --save-unverified.",
                err=True,
            )
            if as_json:
                _json_fail(
                    "add",
                    "validation_failed",
                    msg,
                    mode="from_clients",
                    names=names,
                    failures=[
                        {
                            "name": name,
                            "error": probe.error or "",
                            "stage": probe.stage.value,
                        }
                        for name, probe in failed_probes
                    ],
                )
            raise SystemExit(1)
        if failed_probes:
            click.echo(
                "  Saving all selected servers because --save-unverified was acknowledged. "
                "Run `mms health` later to retry.",
                err=True,
            )

    _save(config_path, data)

    # Redacted like the manual `add --json` path: env/header values are
    # secret-bearing and --json output is routinely piped to logs.
    redacted = _redacted_servers_json(imported)
    for row in imported_rows:
        row["server"] = redacted[row["name"]]

    info("")
    info(f"{_ok('Added')} {len(imported)} server(s) to {resolved}:")
    for n, e in imported.items():
        info(f"  {_disp(n):<20} prefix={_disp(e['prefix'])}  {_format_candidate_detail(e)}")

    # Source clients still hold the direct registrations. Without a prune,
    # tools surface on two paths (client → upstream and client → STM →
    # upstream) and the direct path bypasses compression, caching, and LTM
    # surfacing. ``_handle_source_prune`` picks between the --prune flag,
    # the interactive prompt (TTY), and the hint-only fallback (non-TTY /
    # non-interactive selection / user declined).
    pruned, failed, manual = _handle_source_prune(
        selected_candidates,
        prune=prune,
        config_path=config_path,
        data=data,
        interactive=not noninteractive,
        quiet=as_json,
    )
    if len(imported) == 1 and not as_json:
        name, entry = next(iter(imported.items()))
        config_args = ["--config", str(resolved)]
        info("Register with the client you use, then restart that client:")
        for client in ("claude", "codex"):
            info(
                for_stdout(
                    "  " + _shell_join(["mms", "register", "--client", client, *config_args])
                )
            )
        info(
            f"Ask the client: Use a read-only {_disp(entry['prefix'])}__ tool through STM "
            "for one lookup. Ask me for any required input, then report the tool name and one fact."
        )
        info("Verify that the MCP call count for " + _disp(name) + " increases:")
        info(
            for_stdout(
                "  " + _shell_join(["mms", "stats", "--week", "--source", "mcp", *config_args])
            )
        )
        if pruned:
            info(
                "Preview restoring the pruned registration: "
                + for_stdout(_shell_join(["mms", "eject", "--dry-run", *config_args, "--", name]))
            )
            info(
                "Undo after checking the preview: "
                + for_stdout(_shell_join(["mms", "eject", *config_args, "--", name]))
            )
        else:
            info(
                for_stdout(
                    "Undo this import: " + _shell_join(["mms", "remove", *config_args, "--", name])
                )
            )
    emit(
        imported_rows,
        skipped,
        warnings_json,
        {
            "pruned": [{"name": n, "source": src} for n, src in pruned],
            "failed": [{"name": n, "source": src, "error": err} for n, src, err in failed],
            # Same row shape as `prune --json`'s `manual`: a source with no
            # writer is a reported outcome, not a failed attempt, and a script
            # branching on `failed` must not see it there (#955 review).
            "manual": [{**row, "hint": _manual_row_hint(row)} for row in manual],
            # A source holding a different server under the same name is
            # neither attempted nor recommended for a hand-edit (#981).
            "conflicts": _conflict_rows(selected_candidates),
        }
        if prune
        else None,
    )


# Token-aware budget presets keyed by primary content language. KO is the
# only language with empirical calibration shipped here (PR #274's 13-pair
# EN/KO doc corpus measured against ``cl100k_base``); EN is intentionally
# empty so the resulting config matches the existing code defaults exactly
# without per-key noise. ZH/JA placeholders are deliberately omitted until
# an analogous measurement lands — guessing by typology would defeat the
# point of the empirical-calibration framing in PR #274.
_LANG_PRESET_KO = "Korean (chars_per_token=1.85, max_result_tokens=2000 per server)"
_LANG_PRESET_EN = "English (no language-specific tuning — code defaults)"
_LANG_PRESETS: dict[str, dict[str, Any]] = {
    "en": {},
    "ko": {
        "chars_per_token": 1.85,
        "default_max_result_chars": 8500,
        "_per_server": {
            "max_result_tokens": 2000,
            "chars_per_token": 1.85,
        },
    },
}


def _prompt_language() -> str:
    """Single-choice language preset prompt with TUI / click fallback.

    Returns ``"en"`` on non-TTY (CliRunner tests, pipes, CI) — the
    scriptable path is ``--lang``, not stdin emulation. TTY with TUI
    available → questionary select. TTY with ``MMS_NO_TUI=1`` (or
    questionary import failure) → ``click.prompt`` with a Choice.
    """
    if not sys.stdin.isatty():
        return "en"

    if _should_use_tui():
        try:
            import questionary

            choice = questionary.select(
                "Primary content language for token-aware budgets:",
                choices=[
                    questionary.Choice(title=_LANG_PRESET_EN, value="en"),
                    questionary.Choice(title=_LANG_PRESET_KO, value="ko"),
                ],
                default="en",
                style=_tui_style(),
                use_arrow_keys=True,
                use_jk_keys=True,
                use_emacs_keys=True,
            ).ask()
            return choice if choice in _LANG_PRESETS else "en"
        except Exception:
            # Fall through to click prompt if questionary blows up
            # (terminal incompatibility, etc.). Same defensive pattern as
            # ``_pick_imports`` already uses.
            pass

    return click.prompt(
        "Primary content language",
        type=click.Choice(list(_LANG_PRESETS)),
        default="en",
        show_default=True,
    )


def _confirm_validation() -> bool:
    """Confirm validation, taking the default only on piped stdin EOF.

    Click deliberately converts both ``EOFError`` and ``KeyboardInterrupt``
    into ``click.Abort``, so catching that exception cannot tell a closed pipe
    from Ctrl-C. Read non-TTY stdin directly to preserve interrupts while
    retaining the confirm's default-yes behavior at EOF.
    """
    if sys.stdin.isatty():
        return click.confirm("Validate connection(s) now?", default=True)

    while True:
        click.echo("Validate connection(s) now? [Y/n]: ", nl=False)
        answer = sys.stdin.readline()
        click.echo("")
        if answer == "":
            click.echo("No answer on stdin — validating by default (--no-validate to skip).")
            return True

        value = answer.strip().lower()
        if value in ("", "y", "yes"):
            return True
        if value in ("n", "no"):
            return False
        click.echo("Error: invalid input")


def _init_resumes_named_config(kwargs: dict[str, Any]) -> bool:
    """``init --resume`` on an existing ``--config`` file only registers clients.

    It never writes ``stm_proxy.json``, and its file is the one the operator
    typed, so the write guard for a rejected ``MEMTOMEM_STM_PROXY`` block does
    not stop it (#1596); registration runs its own environment checks. Without
    ``--config``, or with a file still to be created, init is refused.
    """
    config_path = kwargs.get("config_path")
    if not kwargs.get("resume") or config_path is None:
        return False
    # The reading init applies before its own presence check. A path it cannot
    # use (an unknown ``~user``, a ``..`` the OS cannot step through) is not a
    # file to resume, so the guard decides (#1719).
    _, present, error = _cli_config_reading(Path(config_path))
    return error is None and present


@cli.command()
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option(
    "--no-validate",
    is_flag=True,
    default=False,
    help="Skip the connectivity probe entirely (default: prompt, probe on yes).",
)
@click.option(
    "--mcp",
    "mcp_mode",
    type=click.Choice(["claude", "json", "skip"]),
    default=None,
    help=(
        "Legacy alias for --client, kept for older scripts: "
        "'claude' = `claude mcp add`, 'json' = write .mcp.json, 'skip' = "
        "no registration. Omit both flags for the interactive prompt."
    ),
)
@click.option(
    "--client",
    "client_mode",
    type=click.Choice(["auto", "claude", "codex", "json", "skip"]),
    default=None,
    help="Register with a detected client, Claude Code, Codex, JSON config, or skip.",
)
@click.option(
    "--resume",
    is_flag=True,
    help="Continue registration when the proxy config already exists.",
)
@click.option(
    "--demo",
    is_flag=True,
    help="Configure the bundled deterministic read-only demo server.",
)
@click.option(
    "--freshness",
    type=click.Choice(["live", "balanced", "reuse"]),
    default="balanced",
    show_default=True,
    help="Response-cache freshness preset.",
)
@click.option(
    "--allow-project-configs",
    is_flag=True,
    help="Acknowledge discovery of project-local MCP configurations.",
)
@click.option(
    "--replace-registration",
    is_flag=True,
    help="Replace an existing selected-client registration.",
)
@click.option(
    "--save-unverified",
    is_flag=True,
    help="Save even if an optional connection probe fails (current compatibility behavior).",
)
@click.option("--json", "as_json", is_flag=True, help="Output one JSON result document.")
@click.option(
    "--prune-originals",
    "prune_originals",
    is_flag=True,
    default=False,
    help=(
        "After a successful import + registration, remove the direct "
        "registrations from the source MCP clients mms can write, so tools "
        "route through STM only; a Cursor registration is reported with the "
        "manual edit instead. TTY callers get a single y/N prompt (default "
        "No); non-TTY scripted callers must pass the flag explicitly. When "
        "registration is skipped, nothing is removed and this prompt is not shown."
    ),
)
@click.option(
    "--lang",
    type=click.Choice(list(_LANG_PRESETS)),
    default=None,
    help=(
        "Primary content language preset for token-aware budgets. "
        "'en' (default) writes no language-specific fields. 'ko' sets "
        "chars_per_token=1.85 and default_max_result_chars=8500, and "
        "adds max_result_tokens=2000 + chars_per_token=1.85 to each "
        "imported server. Omit for the interactive prompt; defaults to "
        "'en' on non-TTY callers."
    ),
)
@with_config_write_lock(json_envelope=True, keeps_proxy_config=_init_resumes_named_config)
@_setup_json_result("init")
def init(
    config_path: str | None,
    no_validate: bool,
    mcp_mode: str | None,
    client_mode: str | None,
    resume: bool,
    demo: bool,
    freshness: str,
    allow_project_configs: bool,
    replace_registration: bool,
    save_unverified: bool,
    prune_originals: bool,
    lang: str | None,
) -> None:
    """Guided first-time setup for memtomem-stm.

    Looks for servers in existing MCP client configs first and imports the ones
    you pick, which can be several; project-local entries are offered only with
    ``--allow-project-configs``. Picking none exits without writing a config. If
    none are eligible, prompts for one upstream server manually. ``--demo`` skips
    discovery and configures the bundled read-only demo server. Without
    ``--resume``, aborts when the config already exists; ``--resume`` preserves
    that config and continues client registration. Use ``mms add`` to append
    more servers.
    """
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    resolved, present = _examine_cli_config(path)

    if client_mode is not None and mcp_mode is not None:
        raise click.UsageError("use either --client or the legacy --mcp flag, not both")
    selected_client = client_mode or mcp_mode

    # ``--json`` still allows stdin-scripted prompts (#758 pins the discovery
    # selection flow), but prompts with a safe default must not read stdin:
    # with stdout captured the prompt text is invisible, so an unanswered
    # confirm hangs the caller. See the validate confirm and language preset
    # below, plus the decorator's ``click.Abort`` envelope for EOF.
    json_mode = _SETUP_JSON_MODE.get()

    if present:
        if resume:
            click.echo(f"{_ok('Resuming setup with:')} {resolved}")
            _run_mcp_integration(
                client_mode=selected_client,
                config_path=resolved,
                replace_registration=replace_registration,
            )
            doctor_command = _shell_join(["mms", "doctor", "--config", str(resolved)])
            click.echo(f"Next: {for_stdout(doctor_command)}")
            return
        click.echo(f"{_err('Error:')} config already exists at {resolved}.", err=True)
        click.echo("  Use `mms add` to register another server.", err=True)
        click.echo(
            "  Use `mms add --import` to bulk-import more from MCP clients.",
            err=True,
        )
        click.echo("  Use `mms list` to see what's already configured.", err=True)
        sys.exit(1)

    # ``auto`` is resolved once, here, and that answer is both what the
    # pre-save check below asks about and what registers (#1648).
    client_mode = _resolve_client_mode(client_mode)
    if client_mode is not None:
        _SETUP_RESOLVED_CLIENT.set(client_mode)

    click.echo(_hdr("Guided setup for memtomem-stm"))
    click.echo("=" * 30)
    click.echo(f"Config will be written to: {resolved}")
    click.echo("")

    candidates = [] if demo else _discover_candidates(Path.cwd())
    if not demo:
        plugin_bypass = _plugin_bypass_servers(Path.cwd())
        _SETUP_PLUGIN_BYPASS.set(_plugin_bypass_json(plugin_bypass))
        # Unlike the plugin rows, this has no JSON field: under --json it is
        # the only record that discovery skipped Claude Code's config.
        _echo_claude_config_gap(Path.cwd(), err=json_mode)
        if not json_mode:
            _echo_plugin_bypass(plugin_bypass, err=False)
        from memtomem_stm.cli.host_bypass import codex_extra_servers, echo_codex_extras

        codex_extras = codex_extra_servers(Path.cwd(), known=())
        _SETUP_CODEX_EXTRAS.set(codex_extras)
        if not json_mode:
            echo_codex_extras(codex_extras, err=False)
    if not allow_project_configs:
        # Keyed on the source's own marker, not on one label: the marker is
        # what says "this file came from the checkout", and a second repo-local
        # source would otherwise walk straight past a label comparison (#955).
        candidates = [cand for cand in candidates if not cand.is_repo_local]
    # Same refusal ``mms add --from-clients`` makes, applied at the other
    # entry point so the class has one answer: normalization erased the
    # entry's ``env`` / ``headers`` block, so importing adopts a server
    # stripped of settings its host entry states — and this flow offers to
    # delete that host entry afterwards, which would leave the block only in
    # the backup log. Discovery already named the entry and the field (#984).
    candidates = [cand for cand in candidates if not cand.identity_unreadable]
    imported: dict[str, dict[str, Any]] = {}
    # Parallel list of the source-client candidate dicts for entries we
    # actually import. Needed so the end-of-flow prune step can address the
    # exact ``(name, source, duplicate_in)`` triples via ``_handle_source_prune``
    # — and to leave the ``conflicts`` sources out of them (#981).
    imported_candidates: list[_DiscoveredCandidate] = []

    if demo:
        from memtomem_stm.utils.exec_env import safe_module_argv

        imported["demo"] = {
            "prefix": "demo",
            "transport": "stdio",
            "command": os.path.abspath(sys.executable),
            # Started by the proxy in the user's project, like the server itself.
            "args": safe_module_argv("memtomem_stm.demo_server")[1:],
            "compression": "auto",
            # The settings ``mms try`` reads the bundled thread under, so the
            # client sees the read the trial showed. A copy, so that nothing
            # editing this draft reaches the constant the trial reads.
            "tool_overrides": copy.deepcopy(DEMO_TOOL_OVERRIDES),
            "cache": True,
        }
        click.echo(f"{_ok('Using bundled read-only demo server.')} No network access required.")
    elif candidates:
        click.echo(_hdr(f"Found {len(candidates)} MCP server(s) in existing client configs:"))
        # TUI renders its own list; this preview exists so the overlap notes
        # ("also in: X", "a different server in: Y") stay visible — those
        # don't fit inside a questionary Choice title and otherwise would be
        # invisible.
        for i, cand in enumerate(candidates, 1):
            click.echo(
                f"  {i:>2}. {_disp(cand.name):<18} {_format_candidate_detail(cand.entry)}"
                f"    — from {cand.source}{_overlap_hint(cand)}"
            )
        click.echo("")
        picks = _pick_imports(candidates)

        # Empty selection when candidates exist = intentional "not this
        # time" (cancel, or Confirm with nothing toggled). We don't
        # silently drop into the manual-name prompt, which was confusing
        # when users just wanted to re-think: nothing is saved, the user
        # can rerun ``mms init`` fresh or use ``mms add`` explicitly.
        if not picks:
            click.echo("")
            click.echo(
                f"{_ok('No servers selected.')} Config not written — "
                "rerun `mms init` to re-select, or use `mms add` to configure one by name."
            )
            return

        click.echo("")
        used_prefixes: set[str] = set()
        imported_at = utc_now_iso()
        for idx in picks:
            cand = candidates[idx]
            # Escape the value, never the styled result: ``_hdr`` wraps this
            # line in a bold SGR span whose own escapes must stay real (#755).
            click.echo(_hdr(f"Configuring '{_disp(cand.name)}'"))
            suggested = _suggest_prefix(cand.name, used_prefixes)
            prefix = _prompt_prefix(default=suggested, taken=used_prefixes)
            used_prefixes.add(prefix)
            try:
                origin = _build_origin(cand, imported_at)
            except _OriginUnrecordable as exc:
                # Nothing is saved until every pick is configured, so this
                # leaves no config behind; ``_setup_json_result`` turns the
                # exit into init's own failure document (#1280).
                click.echo(f"{_err('Error:')} {_disp(str(exc))}.", err=True)
                raise SystemExit(1) from exc
            imported[cand.name] = {"prefix": prefix, **cand.entry, "origin": origin}
            imported_candidates.append(cand)
    else:
        # Zero discovered candidates → true first-time user without any
        # existing MCP-client config. Full manual prompt flow.
        name = click.prompt("Server name (e.g. 'filesystem', 'github')", type=str).strip()
        if not name:
            click.echo(f"{_err('Error:')} server name must be non-empty.", err=True)
            sys.exit(1)
        if has_lone_surrogate(name):
            click.echo(f"{_err('Error:')} server name {name!r} is not valid UTF-8.", err=True)
            sys.exit(1)

        prefix = _prompt_prefix()

        transport = click.prompt(
            "Transport",
            type=click.Choice(["stdio", "sse", "streamable_http"]),
            default="stdio",
            show_default=True,
        )

        entry: dict[str, Any] = {
            "prefix": prefix,
            "transport": transport,
            "compression": "auto",
        }

        if transport == "stdio":
            command = click.prompt("Command (e.g. 'npx', 'uvx')", type=str).strip()
            if not command:
                click.echo(
                    f"{_err('Error:')} command must be non-empty for stdio transport.",
                    err=True,
                )
                sys.exit(1)
            entry["command"] = command

            args_str = click.prompt(
                "Arguments (space-separated, leave empty for none)",
                type=str,
                default="",
                show_default=False,
            )
            if args_str.strip():
                try:
                    entry["args"] = _split_args(args_str)
                except ValueError as exc:
                    click.echo(f"{_err('Error:')} malformed arguments: {exc}", err=True)
                    sys.exit(1)
        else:
            url = click.prompt(f"URL for {transport}", type=str).strip()
            if not url:
                click.echo(
                    f"{_err('Error:')} URL must be non-empty for {transport} transport.",
                    err=True,
                )
                sys.exit(1)
            entry["url"] = url

        # Third create path, same gate as `add` and the discovery scan: the
        # name check above does not cover the command or URL typed after it,
        # and this entry goes straight into the config that gets written.
        bad_field = unencodable_field(entry)
        if bad_field is not None:
            click.echo(
                f"{_err('Error:')} {bad_field} is not valid UTF-8 (value withheld).", err=True
            )
            sys.exit(1)

        imported[name] = entry

    # Resolve the language preset before validate so the prompt sequence
    # stays predictable for scripted callers ("which prompt fires next?").
    # Non-TTY callers without ``--lang`` get "en" silently — see
    # ``_prompt_language``.
    selected_lang = lang if lang is not None else ("en" if json_mode else _prompt_language())
    preset = _LANG_PRESETS[selected_lang]
    proxy_fields = {k: v for k, v in preset.items() if not k.startswith("_")}
    per_server_fields = preset.get("_per_server", {})
    if per_server_fields:
        for entry in imported.values():
            for key, value in per_server_fields.items():
                # ``setdefault`` preserves any operator-explicit value the
                # import flow already produced (an upstream MCP config could
                # in principle carry these keys). No generated entry states a
                # server-level ``max_result_chars`` any more (#1040), so the
                # preset's per-server token budget is the only server budget
                # in the saved entry — and it would outrank a char one anyway
                # via ``ProxyManager._resolve_tool_config`` precedence
                # (PR #274). The demo entry's tool override does state one, for
                # the bundled thread alone, and a per-tool char budget holds
                # against this token budget (``effective_max_result_chars``).
                entry.setdefault(key, value)

    # Before validation too: its failure lines say the config is being saved.
    _check_registration_policy_before_write(resolved, imported)
    # Before the registration check below and the probe, which can start the
    # servers; the more specific refusal when both apply (#1716).
    _refuse_claude_config_path(resolved)
    # A registration the flags already fix is refused before the save, so a
    # plain rerun is not met by "config already exists" (#1648). After the
    # selection, which may still end the run with nothing saved. With no flag
    # the client is asked after the save — and may be "skip" — unless
    # ./.mcp.json is proven to be the proxy config (below, #1714).
    alias = _registration_alias_error(client_mode or mcp_mode, resolved, before_save=True)
    if alias is not None:
        _refuse_registration(alias)
    do_validate = not no_validate and (json_mode or _confirm_validation())
    probes: dict[str, StagedProbeResult] = {}
    if do_validate:
        probe_map = {n: e for n, e in imported.items()}
        click.echo(f"Validating {len(probe_map)} server(s) (timeout=10s)...")
        probes = asyncio.run(_probe_servers(probe_map, 10))
    # Read after the probe, which can change the file. Asked after the
    # validate confirm, so scripted answers keep their order (#758); under
    # --json an unanswered client is "skip", which writes no host file.
    ask_first = (
        selected_client is None and not json_mode and _proven_mcp_json_alias(resolved) is not None
    )
    # Held back while the client is still to be asked: a refusal saves nothing.
    saving_anyway: list[str] = []
    for n, probe in probes.items():
        if probe.connected:
            click.echo(
                f"  {_ok('Reachable:')} {_disp(n)} — {probe.tools} tool(s)"
                f"{probe.nonconforming_note}."
            )
        else:
            click.echo(
                f"  {_warn('Warning:')} {_disp(n)} — probe failed: {_disp(probe.error or '')}",
                err=True,
            )
            suffix = " (--save-unverified acknowledged)" if save_unverified else ""
            line = f"  Saving config anyway{suffix}. Run `mms health` later to retry."
            if ask_first:
                saving_anyway.append(line)
            else:
                click.echo(line, err=True)

    early_choice: int | None = None
    if ask_first:
        early_choice = _prompt_mcp_choice()
        # Asked again: the file can have changed while the prompt was open.
        dest = _proven_mcp_json_alias(resolved) if early_choice == 2 else None
        if dest is not None:
            message = _proxy_config_alias_error(dest, resolved)
            if message is not None:
                _refuse_registration(message)

    cache_block = _new_config_cache_block()
    if freshness != "balanced":
        cache_block["default_ttl_seconds"] = {"live": 0, "reuse": 86400}[freshness]

    data: dict[str, Any] = {
        "enabled": True,
        "cache": cache_block,
        **proxy_fields,
        "upstream_servers": imported,
    }
    # Nothing prints, prompts or probes between this check and the save
    # (#1733); the save and the prune below write the target it verified.
    _recheck_fresh_init_target(path, resolved)
    _save(resolved, data)
    # Printed only once the save went ahead (#1714).
    for line in saving_anyway:
        click.echo(line, err=True)

    click.echo("")
    click.echo(f"{_ok('Saved to:')} {resolved}")
    click.echo("")
    click.echo(_hdr("Configured upstream servers:"))
    for n, e in imported.items():
        click.echo(f"  {_disp(n):<20} prefix={_disp(e['prefix'])}  {_format_candidate_detail(e)}")

    # Non-default ``--config`` paths: surface the flag in the management
    # hints so ``mms list`` / ``mms health`` don't silently read the empty
    # default config and confuse the user (reported after first dogfooding
    # with a throwaway ``/tmp/*.json`` test path).
    try:
        is_default = resolved == _DEFAULT_CONFIG.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        # The default path can be unresolvable (a looping ``~/.memtomem``)
        # while ``--config`` names a file elsewhere (#1654): not the default.
        is_default = False
    if not is_default:
        click.echo("")
        click.echo(f"  {_hdr('Manage this config:')}")
        for subcommand in (["list"], ["health"], ["add", "--import"]):
            line = _shell_join(["mms", *subcommand, "--config", str(resolved)])
            click.echo(f"    {for_stdout(line)}")
        click.echo(
            "    New client registrations carry this config path via "
            "MEMTOMEM_STM_PROXY__CONFIG_PATH."
        )

    click.echo("")
    not_registered = _run_mcp_integration(
        _MCP_MODE_TO_CHOICE.get(mcp_mode) if mcp_mode else None,
        client_mode=client_mode,
        config_path=resolved,
        replace_registration=replace_registration,
        answered_choice=early_choice,
    )
    if demo:
        # A condition, not a report: a registration that was kept can name
        # another config, and ``skip`` registers nothing.
        click.echo("")
        click.echo(
            "Once your client runs memtomem-stm with this config and has been restarted, ask it:"
        )
        click.echo(f"  {DEMO_CLIENT_PROMPT}")

    # Post-registration prune of source-client originals, opt-in only.
    # * ``--prune-originals`` → unconditional prune (scripted path).
    # * TTY + no flag → single y/N confirm, default No.
    # * non-TTY + no flag → skip; fall through to the #203 hint-only warning.
    # Matches ``mms add --import --prune`` semantics via ``_handle_source_prune``.
    # * registration was skipped → nothing is pruned or asked: this run gave no
    #   client a way to reach the servers through STM (#1885).
    # * a server named ``mms`` was kept, or one named ``memtomem-stm`` that is
    #   not STM → nothing is pruned: STM may not be registered, and the kept
    #   entry can be one of the imported originals itself (#1861, #1877).
    # * the kept STM is not shown to read this config → nothing is pruned: no
    #   client would reach the imported servers (#1886).
    if not imported_candidates:
        return
    if not_registered == _REGISTRATION_SKIPPED:
        # Before the replaced originals are looked for: a skip replaced none.
        _echo_originals_left("this run did not register STM", resolved, look_first=True)
        return
    cwd = Path.cwd()
    # Before the kept check: a replacement can remove one original and then
    # fall back to a ``.mcp.json`` that keeps another.
    imported_candidates = _leave_out_own_registration(
        imported_candidates, cwd, config_path=resolved, data=data
    )
    if not imported_candidates:
        return  # the only original was replaced: none is left to prune or to report

    def may_prune() -> bool:
        return _may_prune_beside_kept(not_registered, cwd, resolved)

    if not may_prune():
        return
    _handle_source_prune(
        imported_candidates,
        prune=prune_originals,
        config_path=resolved,
        data=data,
        recheck=may_prune,
    )


def _echo_originals_left(reason: str, config_path: Path, *, look_first: bool) -> None:
    """Say that ``init`` pruned nothing, and the command for once STM is registered.

    *look_first* gives its ``--dry-run``: an STM started through a wrapper that
    discovery does not recognize can be on that list itself.
    """
    prune_all = ["mms", "prune", "--all", "--config", str(config_path)]
    if look_first:
        then = f"see what can be removed with: {_shell_join([*prune_all, '--dry-run'])}"
    else:
        then = f"remove them with: {_shell_join(prune_all)}"
    click.echo(
        f"{_warn('Note:')} the imported servers' original client entries were left in "
        f"place, because {reason}. Once STM is registered, {for_stderr(then)}",
        err=True,
    )


def _recheck_fresh_init_target(path: Path, resolved: Path) -> None:
    """Refuse a fresh ``init`` save whose ``--config`` changed while init ran (#1733).

    ``init`` examines ``path`` once, at the start, and then waits on the user
    and on upstreams. Right before the save it looks again: when the spelling
    now resolves elsewhere (a retargeted symlink, including one that differs
    only in letter case) or a file is there, nothing is saved or registered.
    The resolved spellings are compared as strings, as
    ``_proven_proxy_config_alias`` does: ``Path`` equality folds case on
    Windows, where a directory can be case-sensitive.

    This narrows the window, it does not close it: a file can still appear
    between this check and the ``os.replace`` inside ``atomic_write_text``.
    """
    now, present = _examine_cli_config(path)
    if str(now) != str(resolved):
        _refuse_registration(
            f"the proxy config was not saved: the config path {path} resolved to "
            f"{resolved} when init started and resolves to {now} now; check the path, "
            "then run the same init command again"
        )
    if present:
        _refuse_registration(
            f"the proxy config was not saved: a file appeared at {resolved} while init "
            "was running and was left as it is; check what is there before running "
            "the same init command again"
        )


@cli.command()
@click.option(
    "--config",
    "config_path",
    default=None,
    show_default=str(_DEFAULT_CONFIG),
    help="Path to the proxy config (must already exist — run `mms init` first).",
)
@click.option(
    "--mcp",
    "mcp_mode",
    type=click.Choice(["claude", "json", "skip"]),
    default=None,
    help=(
        "Legacy alias for --client, kept for older scripts: "
        "'claude' = `claude mcp add`, 'json' = write .mcp.json, 'skip' = "
        "print manual hints. Omit both flags for the interactive prompt."
    ),
)
@click.option(
    "--client",
    "client_mode",
    type=click.Choice(["auto", "claude", "codex", "json", "skip"]),
    default=None,
    help="Register with a detected client, Claude Code, Codex, JSON config, or skip.",
)
@click.option(
    "--replace-registration",
    is_flag=True,
    help="Replace an existing selected-client registration.",
)
@click.option("--json", "as_json", is_flag=True, help="Output one JSON result document.")
@_setup_json_result("register")
def register(
    config_path: str | None,
    mcp_mode: str | None,
    client_mode: str | None,
    replace_registration: bool,
) -> None:
    """Register memtomem-stm with an MCP client.

    Post-init re-entry path for the 3-way registration flow from ``mms init``:

    \b
    * Add to Claude Code (shell out to ``claude mcp add``)
    * Generate ``.mcp.json`` in the current directory
    * Skip and print manual instructions

    Requires that ``mms init`` has been run so ``~/.memtomem/stm_proxy.json``
    (or the ``--config`` path) exists. Safe to re-run; pre-checks the selected
    client's existing registration and defaults to 'keep' when already
    registered. A server named ``mms`` counts as one and is never replaced.
    ``--client`` selects the downstream client; ``--mcp`` is the older flag, kept
    for older scripts.
    """
    config_path = resolve_cli_config_path(config_path).path
    resolved, present = _examine_cli_config(Path(config_path))
    if client_mode is not None and mcp_mode is not None:
        raise click.UsageError("use either --client or the legacy --mcp flag, not both")
    if not present:
        click.echo(
            f"{_err('Error:')} config not found at {resolved}.",
            err=True,
        )
        click.echo("  Run `mms init` first.", err=True)
        sys.exit(1)
    _run_mcp_integration(
        _MCP_MODE_TO_CHOICE.get(mcp_mode) if mcp_mode else None,
        client_mode=client_mode,
        config_path=resolved,
        replace_registration=replace_registration,
    )


def _remove_eject_hint(name: str, entry: Any, resolved: Path) -> str | None:
    """Eject hint printed before removing an imported entry (#475 PR4).

    Fires only when the recorded provenance says removal would leave the
    server registered **nowhere** — :func:`_origin_fully_pruned`, the same
    predicate behind the ``mms list`` pruned marker. Entries without an
    ``origin`` block (manual ``mms add``, pre-#475 imports) and entries
    some host still registers get no hint — removing those just stops
    proxying.

    The rendered ``mms eject`` command names the *active* ``--config``
    (``resolved``, the config being removed from) so pasting it doesn't
    silently target the default ``~/.memtomem/stm_proxy.json`` (#746), and
    guards ``name`` with a ``--`` end-of-options terminator so a
    leading-dash server name pastes as a positional rather than an option.

    Advisory only: the flags are as recorded at prune time (a manually
    re-added host entry isn't detected), and ``mms eject``'s live
    no-clobber check stays the authoritative guard. The removal itself is
    never blocked — the hint precedes the confirm prompt so a TTY user can
    still abort.

    The two halves of the hint act on one character class — the one
    ``_disp_escapes`` defines — but differently: ``_shell_join`` refuses the
    whole runnable ``mms eject`` command (#751/#752, widened by #754), while
    the surrounding prose keeps rendering with its config-derived values
    escaped in place by ``_disp``.
    """
    if not isinstance(entry, dict):
        return None
    origin = entry.get("origin")
    if not _origin_fully_pruned(origin):
        return None
    if not isinstance(origin, dict):  # unreachable — narrows for mypy
        return None
    source = origin.get("source")
    if not isinstance(source, dict):  # unreachable — narrows for mypy
        return None
    kind = source.get("kind")
    spec = _SOURCE_BY_KIND.get(kind) if isinstance(kind, str) else None
    # ``label`` is tainted too when the kind is unrecognized: it then falls
    # through to the recorded string verbatim, the same display-what-was-stored
    # policy ``_origin_cell`` documents. ``_disp`` is identity on the app-owned
    # labels, so it can wrap both branches unconditionally.
    label = spec.label if spec else (kind if isinstance(kind, str) else "its host client")
    return (
        f"{_warn('Note:')} '{_disp(name)}' was imported from {_disp(label)} and the host original "
        "was pruned —\n"
        "  removing it from STM leaves it registered nowhere.\n"
        "  To restore it to the host instead, run: "
        f"{_shell_join(['mms', 'eject', '--config', str(resolved), '--', name])}"
    )


@cli.command()
@click.argument("name")
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation.")
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON for scripting (requires --yes).",
)
@with_config_write_lock(json_envelope=True)
def remove(name: str, config_path: str | None, yes: bool, as_json: bool = False) -> None:
    """Remove an upstream MCP server from the proxy configuration."""
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    # Missing-config guard matching prune/register: _load returns the default
    # empty config for a missing file, which would misreport a wrong --config
    # path as "server not found" instead of "config not found".
    resolved, present = _examine_cli_config(path, json_action="remove" if as_json else None)
    if not present:
        click.echo(f"{_err('Error:')} config not found at {resolved}.", err=True)
        click.echo("  Run `mms init` first.", err=True)
        if as_json:
            _json_fail(
                "remove",
                "config_not_found",
                f"config not found at {resolved}",
                path=str(resolved),
            )
        sys.exit(1)
    data = _load(path, json_action="remove" if as_json else None)
    servers: dict[str, Any] = data.get("upstream_servers", {})

    if name not in servers:
        # Terminal echo only: the JSON leg's values stay raw — ``json.dumps``
        # escapes control characters itself, and the ``name`` field is
        # machine-readable, not display (#754).
        click.echo(f"{_err('Error:')} server '{_disp(name)}' not found.", err=True)
        if as_json:
            _json_fail("remove", "server_not_found", f"server '{name}' not found", name=name)
        sys.exit(1)

    warnings: list[str] = []
    hint = _remove_eject_hint(name, servers[name], resolved)
    if hint:
        if as_json:
            # Same wording as the terminal hint; unstyle so the payload never
            # carries ANSI codes (click only strips them on echo, not dumps).
            warnings.append(click.unstyle(hint))
        else:
            click.echo(for_stdout(hint))

    if not yes:
        if as_json:
            _json_requires_yes("remove")
        # A CR here would overwrite the rendered ``[y/N]`` the user is answering.
        click.confirm(f"Remove server '{_disp(name)}'?", abort=True)

    del servers[name]
    _save(path, data)
    if as_json:
        _echo_json(
            {
                "action": "remove",
                "ok": True,
                "config_path": str(resolved),
                "name": name,
                "removed": True,
                "warnings": warnings,
            }
        )
        return
    click.echo(f"{_ok('Removed')} server '{_disp(name)}'.")


@cli.command()
@click.argument("name")
@click.argument("state", type=click.Choice(["on", "off"]), required=False)
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@with_config_write_lock(skip=lambda kwargs: kwargs.get("state") is None)
def surfacing(name: str, state: str | None, config_path: str | None) -> None:
    """Toggle proactive memory surfacing for an upstream server.

    \b
    mms surfacing <server>          # show current state
    mms surfacing <server> off      # disable surfacing for this upstream
    mms surfacing <server> on       # re-enable

    Writes ``surfacing_enabled`` into the upstream's entry in the proxy config
    (``stm_proxy.json``); a running proxy hot-reloads it without a restart, and
    `mms list` shows the effective state (SURFACING column). Because the flag
    lives in the shared
    config file rather than per-client env, every MCP client that proxies
    through this `mms` sees the same scope.

    For tool-grained or cross-server glob scope instead, set
    ``MEMTOMEM_STM_SURFACING__EXCLUDE_TOOLS`` (matches ``server__tool``).
    """
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    data = _load(path)
    servers: dict[str, Any] = data.get("upstream_servers", {})

    if name not in servers:
        click.echo(f"{_err('Error:')} server '{_disp(name)}' not found.", err=True)
        sys.exit(1)

    current = bool(servers[name].get("surfacing_enabled", True))
    if state is None:
        click.echo(f"surfacing for '{_disp(name)}': {'on' if current else 'off'}")
        return

    desired = state == "on"
    servers[name]["surfacing_enabled"] = desired
    _save(path, data)
    # After the write, so an unrenderable name must not raise here — that is
    # the mutate-then-crash shape #757 is about, and making `_save` succeed on
    # such a config is what newly exposed it (#758).
    click.echo(f"{_ok('Surfacing ' + state)} for '{_disp(name)}'.")


# ── tune command (#615) ────────────────────────────────────────────────
#
# CLI front-end for the CompressionTuner analysis behind the
# `stm_tuning_recommendations` MCP tool. The MCP tool renders a report that
# ends with "apply manually to stm_proxy.json"; this command closes that
# loop: preview the per-tool overrides the tuner suggests, then `--apply`
# writes the accepted ones under the config write lock, after a timestamped
# backup — a running proxy hot-reloads the file, so a bad apply is live
# immediately and one-command restore matters.


@dataclass(frozen=True)
class _TuneChange:
    """One ``(server, tool, field)`` override the tuner recommends writing."""

    server: str
    tool: str
    field: str  # "max_result_chars" | "compression" | "retention_floor"
    current: str | None  # effective current value, for display
    recommended: str  # recommended value, for display
    value: int | str | float  # typed value written into the config
    reason: str
    confidence: str


def _tune_typed_value(field: str, recommended: str) -> int | str | float:
    """Convert a ``TuningAction.recommended`` display string to the config type.

    The tuner emits strings uniformly (its output was designed for a rendered
    report); ``ToolOverrideConfig`` wants ``int`` for ``max_result_chars`` and
    ``float`` for ``retention_floor``. Raises ``ValueError`` on a
    non-numeric string so the caller can skip the action instead of writing
    a value the server would reject.
    """
    if field == "max_result_chars":
        return int(recommended)
    if field == "retention_floor":
        return float(recommended)
    return recommended


def _merge_tune_changes(
    recs: list[TuningRecommendation], raw_servers: dict[str, Any]
) -> tuple[list[_TuneChange], list[str]]:
    """Collapse duplicate ``(server, tool, field)`` actions into one change each.

    A single recommendation can carry colliding actions (see
    ``CompressionTuner._analyze_profile``): the strategy-pin heuristic and the
    feedback heuristic both emit ``compression``; a budget heuristic and the
    feedback heuristic both emit ``max_result_chars``. Policy per field:

    * ``compression`` — last-wins. The feedback-driven action is appended
      after the latency pin, and an explicit agent-reported deficiency should
      beat an optimization.
    * ``max_result_chars`` — numeric max. "Budget too small" signals (the
      violation and feedback heuristics) combine as max. The budget-savings
      reduction is not emitted beside dominant missing-example feedback, so a
      reduction never collides with a feedback raise.
    * ``retention_floor`` — defensive last-wins (no current heuristic emits it).

    Recommendations for servers absent from the raw config file are split off
    as human-readable skip warnings: the metrics DB can carry rows for an
    env-only or since-renamed upstream that has no dict entry to write into.
    The same guard covers a raw entry that isn't writable — a non-dict server
    value, a non-dict ``tool_overrides``, or a non-dict per-tool override —
    because the *typed* validation the command runs sees the env-overlaid
    composite, and an env override for ``upstream_servers`` can mask a
    malformed file entry that ``_apply_tune_changes`` would then crash on.
    """
    merged: dict[tuple[str, str, str], _TuneChange] = {}
    merge_counts: dict[tuple[str, str, str], int] = {}
    skipped: list[str] = []
    skipped_servers: set[str] = set()

    for rec in recs:
        entry = raw_servers.get(rec.server)
        if not isinstance(entry, dict) or not isinstance(entry.get("tool_overrides", {}), dict):
            if rec.server not in skipped_servers:
                skipped_servers.add(rec.server)
                if entry is None:
                    detail = "is not in the config file (env-defined or renamed upstream)"
                else:
                    detail = "has a malformed entry in the config file"
                skipped.append(
                    f"{rec.server}/{rec.tool}: server '{rec.server}' {detail} — nothing to write"
                )
            continue
        existing_override = entry.get("tool_overrides", {}).get(rec.tool)
        if existing_override is not None and not isinstance(existing_override, dict):
            skipped.append(
                f"{rec.server}/{rec.tool}: existing tool_overrides entry is malformed "
                "in the config file — nothing to write"
            )
            continue
        for action in rec.actions:
            try:
                value = _tune_typed_value(action.field, action.recommended)
            except ValueError:
                skipped.append(
                    f"{rec.server}/{rec.tool}: unusable {action.field} recommendation "
                    f"{action.recommended!r} — skipped"
                )
                continue
            key = (rec.server, rec.tool, action.field)
            prior = merged.get(key)
            if prior is not None:
                merge_counts[key] += 1
                if (
                    action.field == "max_result_chars"
                    and isinstance(value, int)
                    and isinstance(prior.value, int)
                    and value <= prior.value
                ):
                    continue
            else:
                merge_counts[key] = 1
            merged[key] = _TuneChange(
                server=rec.server,
                tool=rec.tool,
                field=action.field,
                # An action may carry ``current=None`` (no resolved budget);
                # keep the first action's resolved current so the diff still
                # shows what the override replaces.
                current=action.current if prior is None else (prior.current or action.current),
                recommended=action.recommended,
                value=value,
                reason=action.reason,
                confidence=rec.confidence,
            )

    changes: list[_TuneChange] = []
    for key, change in merged.items():
        if merge_counts[key] > 1:
            reason = f"{change.reason} (merged {merge_counts[key]} recommendations)"
            change = _TuneChange(
                server=change.server,
                tool=change.tool,
                field=change.field,
                current=change.current,
                recommended=change.recommended,
                value=change.value,
                reason=reason,
                confidence=change.confidence,
            )
        changes.append(change)
    return changes, skipped


def _tune_groups(
    changes: list[_TuneChange],
) -> list[tuple[tuple[str, str], list[_TuneChange]]]:
    """Group changes per ``(server, tool)`` — the selection granularity."""
    groups: dict[tuple[str, str], list[_TuneChange]] = {}
    for change in changes:
        groups.setdefault((change.server, change.tool), []).append(change)
    return list(groups.items())


def _pick_tune_tui(
    groups: list[tuple[tuple[str, str], list[_TuneChange]]],
) -> list[int] | None:
    """Enter-to-toggle select loop over per-tool recommendations.

    Same interaction model as :func:`_pick_imports_tui` (chosen over
    ``questionary.checkbox`` — see that docstring), but starts with **all**
    rows selected: the expected flow is "apply what the tuner found, minus
    exceptions". Returns sorted indices into ``groups``; ``None`` on Cancel
    (distinct from an empty Confirm, though callers treat both as abort).
    """
    import questionary

    picks: set[int] = set(range(len(groups)))
    cursor: object = 0

    while True:
        choices: list[Any] = []
        for i, ((server, tool), items) in enumerate(groups):
            marker = "[v]" if i in picks else "[ ]"
            fields = ", ".join(f"{c.field} -> {c.recommended}" for c in items)
            choices.append(
                questionary.Choice(
                    title=f"{marker}  {_disp(server)}/{_disp(tool)}  {_disp(fields)}", value=i
                )
            )
        choices.append(questionary.Separator())
        choices.append(
            questionary.Choice(
                title=f"Confirm — apply to {len(picks)} tool(s)",
                value=_TUI_CONFIRM,
            )
        )
        choices.append(questionary.Choice(title="Cancel", value=_TUI_CANCEL))

        result = questionary.select(
            "Select tools to tune (↑↓ or j/k to move, Enter toggles, scroll to Confirm):",
            choices=choices,
            default=cursor,  # type: ignore[arg-type]
            style=_tui_style(),
            use_arrow_keys=True,
            use_jk_keys=True,
            use_emacs_keys=True,
        ).ask()

        if result is None or result == _TUI_CANCEL:
            return None
        if result == _TUI_CONFIRM:
            return sorted(picks)
        cursor = result
        if result in picks:
            picks.remove(result)
        else:
            picks.add(result)


def _pick_tune_changes(changes: list[_TuneChange]) -> list[_TuneChange] | None:
    """Interactive per-tool selection. ``None`` means the user cancelled.

    TUI when available; otherwise (``MMS_NO_TUI``, or questionary failing on
    an incompatible terminal — same recovery as the init-wizard prompts) a
    sequential ``click.confirm`` per tool, default yes. Callers guarantee a
    TTY — the non-TTY case errors out before selection.
    """
    groups = _tune_groups(changes)
    if _should_use_tui():
        try:
            picks = _pick_tune_tui(groups)
        except Exception:
            pass  # degrade to plain confirms below
        else:
            if picks is None:
                return None
            return [c for i in picks for c in groups[i][1]]

    selected: list[_TuneChange] = []
    for (server, tool), items in groups:
        fields = ", ".join(c.field for c in items)
        # The prompt the user answers to authorize a config write: a CR in
        # the recorded tool name would overwrite the rendered ``[Y/n]``.
        if click.confirm(
            f"Apply to {_disp(server)}/{_disp(tool)} ({_disp(fields)})?", default=True
        ):
            selected.extend(items)
    return selected


def _render_tune_preview(
    changes: list[_TuneChange],
    skipped: list[str],
    *,
    since_hours: float,
    apply_hint: bool,
) -> None:
    groups = _tune_groups(changes)
    window = f"last {since_hours:g}h" if math.isfinite(since_hours) else "all retained rows"
    click.echo(_hdr(f"Tuning recommendations ({window}): {len(groups)} tool(s)"))
    for (server, tool), items in groups:
        click.echo(f"  {_disp(server)}/{_disp(tool)}  [{items[0].confidence} confidence]")
        for change in items:
            current = change.current if change.current is not None else "(default)"
            click.echo(f"    {_disp(change.field)}: {current} -> {change.recommended}")
            click.echo(f"        {_disp(change.reason)}")
    for entry in skipped:
        click.echo(f"  {_warn('Skipped:')} {_disp(entry)}")
    if apply_hint:
        click.echo("")
        click.echo(
            f"{len(changes)} change(s) across {len(groups)} tool(s). "
            "Run with --apply to write them."
        )


def _positive_window(ctx: click.Context, param: click.Parameter, value: float) -> float:
    """Refuse a window that is no elapsed time.

    Not ``click.FloatRange``: ``nan`` passes its bounds check. ``inf`` is kept,
    as every retained row.
    """
    if not value > 0:
        raise click.BadParameter(f"{value:g} is not a number of hours greater than 0.")
    return value


def _tune_config_not_found(resolved: Path, *, as_json: bool) -> NoReturn:
    """``tune``'s missing-config exit; the ``--json`` shape matches ``remove``'s."""
    click.echo(f"{_err('Error:')} config not found at {_disp(str(resolved))}.", err=True)
    click.echo("  Run `mms init` first.", err=True)
    if as_json:
        _json_fail(
            "tune", "config_not_found", f"config not found at {resolved}", path=str(resolved)
        )
    sys.exit(1)


def _tune_json_payload(
    changes: list[_TuneChange],
    skipped: list[str],
    *,
    resolved: Path,
    since_hours: float,
    tool_filter: str | None,
) -> dict[str, Any]:
    return {
        "config_path": str(resolved),
        # JSON has no infinity; null says the window has no lower bound.
        "since_hours": since_hours if math.isfinite(since_hours) else None,
        "tool_filter": tool_filter,
        "changes": [
            {
                "server": c.server,
                "tool": c.tool,
                "field": c.field,
                "current": c.current,
                "recommended": c.recommended,
                "reason": c.reason,
                "confidence": c.confidence,
            }
            for c in changes
        ],
        "skipped": skipped,
    }


def _backup_config_snapshot(resolved: Path, original_text: str) -> Path:
    """Snapshot the pre-apply config to a timestamped, non-clobbering slot.

    ``stm_proxy.json.bak-20260704T101530Z`` (``.1``, ``.2``, … on same-second
    collision), each slot claimed with ``O_CREAT | O_EXCL`` like
    ``hook_hosts._write_backup`` so two concurrent applies can't share one.
    Mode 0o600 — the config can carry upstream env secrets, same rationale
    as ``_save``. Restore is a plain ``cp`` back over the config; a running
    proxy hot-reloads it.
    """
    # No backup slot beside a file the write would refuse (#1716).
    _refuse_claude_config_path(resolved)
    stamp = utc_now_iso().replace("-", "").replace(":", "")
    base = resolved.parent / f"{resolved.name}.bak-{stamp}"
    i = 0
    while True:
        candidate = base if i == 0 else base.with_name(f"{base.name}.{i}")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            i += 1
            continue
        except OSError as exc:
            # The backup runs before the config write, so a slot that cannot
            # be created (read-only directory) aborts the apply with the
            # config untouched; rendered by ``with_config_write_lock`` (#1176).
            raise ConfigWriteError("create a backup of", resolved, exc) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(original_text)
            # O_EXCL honors umask, so the mode above may be narrowed; force it.
            try:
                candidate.chmod(0o600)
            except OSError:
                pass
        except OSError as exc:
            _discard_backup_slot(candidate)
            raise ConfigWriteError("create a backup of", resolved, exc) from exc
        except Exception:
            _discard_backup_slot(candidate)
            raise
        return candidate


def _discard_backup_slot(candidate: Path) -> None:
    """Remove a half-written backup slot; best effort, so the failure that
    brought us here is the one reported (the directory can have become
    unwritable between the ``O_EXCL`` create and this unlink)."""
    try:
        candidate.unlink(missing_ok=True)
    except OSError:
        pass


def _apply_tune_changes(data: dict[str, Any], selected: list[_TuneChange]) -> None:
    """Write selected overrides into the raw config dict (unknown keys untouched)."""
    servers = data.setdefault("upstream_servers", {})
    for change in selected:
        overrides = servers[change.server].setdefault("tool_overrides", {})
        overrides.setdefault(change.tool, {})[change.field] = change.value


@cli.command()
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    help="Write the accepted overrides into the config (default: preview only).",
)
@click.option(
    "--yes",
    "-y",
    "assume_yes",
    is_flag=True,
    help="Apply all recommendations without prompting (scripts / CI / non-TTY).",
)
@click.option(
    "--since-hours",
    "since_hours",
    type=float,
    default=_TUNE_DEFAULT_SINCE_HOURS,
    show_default=True,
    callback=_positive_window,
    help="Analysis window over the metrics/feedback stores: greater than 0, "
    "or inf for all retained rows.",
)
@click.option("--tool", "tool_filter", default=None, help="Filter to one upstream tool name.")
@click.option("--json", "as_json", is_flag=True, help="Preview as JSON for scripting.")
@with_config_write_lock(skip=lambda kwargs: not kwargs.get("do_apply"))
def tune(
    config_path: str | None,
    do_apply: bool,
    assume_yes: bool,
    since_hours: float,
    tool_filter: str | None,
    as_json: bool = False,
) -> None:
    """Preview and apply per-tool compression tuning recommendations.

    \b
    mms tune                 # preview what --apply would write
    mms tune --apply         # pick recommendations, write tool_overrides
    mms tune --apply --yes   # apply all, no prompts

    Runs the same analysis as the ``stm_admin`` MCP tool's
    ``tuning_recommendations`` action against the on-disk metrics/feedback
    stores (no running server needed)
    and shows the per-tool ``tool_overrides`` diff it suggests. ``--apply``
    writes the accepted overrides under the config write lock, after
    snapshotting the config to a timestamped ``.bak-<UTC>`` file next to it;
    restore is ``cp <backup> <config>``. A running proxy hot-reloads the
    result without a restart.

    Unlike ``mms stats`` (pure read-only summaries), this opens the stores
    read-write to run their idempotent schema migrations, the metrics
    store's per-source retention reconciliation and the feedback store's
    ``retention_days`` purge — the same steps the server performs at startup
    — but only when the DB files already exist; a preview never creates
    anything.
    """
    from memtomem_stm.proxy.compression_feedback_store import CompressionFeedbackStore
    from memtomem_stm.proxy.config import ProxyConfig, collect_proxy_env_overrides
    from memtomem_stm.proxy.metrics_store import MetricsStore
    from memtomem_stm.proxy.tuner import CompressionTuner

    overlay = collect_proxy_env_overrides()
    config_path = resolve_cli_config_path(config_path, overlay=overlay).path

    if as_json and do_apply:
        raise click.UsageError("--json is a preview format; it cannot be combined with --apply.")

    # The preview opens the metrics and feedback stores, and opening one
    # reconciles its retention. Under a rejected bare block those are stores
    # the operator did not choose, so the preview is refused too — before the
    # file checks, like the write guard every `--apply` already passes (#1596).
    env_rejected = rejected_env_write_error(overlay)
    if env_rejected is not None:
        click.echo(f"{_err('Error:')} {_disp(env_rejected)}.", err=True)
        if as_json:
            _json_fail("tune", CONFIG_ENV_REJECTED, env_rejected)
        sys.exit(1)

    path = Path(config_path)
    resolved, present = _examine_cli_config(path, json_action="tune" if as_json else None)
    if not present:
        _tune_config_not_found(resolved, as_json=as_json)

    # Both reads are guarded: a bare `read_text` ended in a traceback on an
    # unreadable or undecodable file (#1095).
    original_text = _read_config_text(resolved, json_action="tune" if as_json else None)
    data = _load(resolved, json_action="tune" if as_json else None)

    # Typed load with the env overlay: the tuner resolves *effective* current
    # values (and the DB paths) the way the server does. A file that fails the
    # typed load is one a running server silently ignores (#611) — refuse to
    # write overrides into it. The status form keeps the failure category:
    # a file that vanished since the check above, one that could not be
    # re-read, and one that fails validation each get their own code in
    # ``--json`` mode (#1138).
    loaded = ProxyConfig.load_from_file_with_status(path, env_overrides=overlay, missing_ok=False)
    if loaded.config is None:
        if loaded.error is None:
            _tune_config_not_found(resolved, as_json=as_json)
        fix_it = "run `mms config validate` and fix it before tuning"
        if loaded.error_kind == "unreadable":
            code = "config_unreadable"
            human = message = f"config could not be read ({loaded.error})"
        else:
            # The terminal line stays the sentence it always was; the document
            # adds the loader's location-and-type summary for scripts.
            code = "config_invalid"
            human = f"config fails validation — {fix_it}"
            message = f"config fails validation ({loaded.error}) — {fix_it}"
        click.echo(f"{_err('Error:')} {_disp(human)}.", err=True)
        if as_json:
            _json_fail("tune", code, message, path=str(resolved))
        sys.exit(1)
    typed_cfg = loaded.config

    # Reaching here means the env-overlaid composite validated; the file AS
    # WRITTEN can still be invalid (an env var can replace a malformed
    # subtree). --apply edits the FILE, and its post-mutation validation
    # covers the whole raw dict — so a masked pre-existing defect would
    # abort the apply after all the analysis/selection work, or strand
    # healthy sibling changes behind it. Refuse (or warn, for a preview)
    # up front instead, pointing at the fix-it workflow.
    raw_error = _schema_validation_error(data)
    if raw_error is not None:
        if do_apply:
            click.echo(
                f"{_err('Error:')} the config file as written fails validation "
                f"({_disp(raw_error)}) — fix it (see `mms config validate`) before applying "
                "tuning overrides.",
                err=True,
            )
            sys.exit(1)
        click.echo(
            f"{_warn('Warning:')} the config file as written fails validation "
            f"({_disp(raw_error)}) — --apply will refuse until it is fixed "
            "(see `mms config validate`).",
            err=True,
        )

    metrics_path = typed_cfg.metrics.db_path.expanduser()
    if not metrics_path.exists():
        note = f"No proxy metrics recorded yet at {metrics_path} — nothing to tune."
        if as_json:
            # Not a failure, but stdout must still carry exactly one JSON
            # document: the empty preview, with the note on stderr (#1138).
            click.echo(_disp(note), err=True)
            payload = _tune_json_payload(
                [], [], resolved=resolved, since_hours=since_hours, tool_filter=tool_filter
            )
            click.echo(_stdout_json(payload, indent=2))
            return
        click.echo(note)
        return
    feedback_path = typed_cfg.compression_feedback.db_path.expanduser()

    # The configured cap must ride along: initialize() reconciles every
    # source's retention, so the constructor default would silently apply a
    # 10k cap regardless of what metrics.max_history says.
    metrics_store = MetricsStore(metrics_path, max_history=typed_cfg.metrics.max_history)
    # The configured retention must ride along for the same reason as
    # ``max_history`` above: ``initialize`` is where each store enforces it,
    # and this command deliberately runs the server's startup steps against
    # existing DB files (see the docstring). Passing 0 would make the feedback
    # store the one place that silently keeps rows the config asked to drop
    # (#876).
    feedback_store = (
        CompressionFeedbackStore(
            feedback_path,
            retention_days=typed_cfg.compression_feedback.retention_days,
        )
        if feedback_path.exists()
        else None
    )
    # ``step`` / ``store_paths`` track which store(s) the failing call was
    # touching, so the error names the file at fault for an ``initialize``
    # failure and both candidates for an ``analyze`` failure: a DB file SQLite
    # cannot open or read (not a database, truncated) raises
    # ``sqlite3.DatabaseError`` out of the store, which used to escape as a
    # traceback (#1176). The message carries the path(s) and the exception
    # type only -- the driver's text is not quoted (#1166).
    step, store_paths = "open the metrics store", [metrics_path]
    try:
        metrics_store.initialize()
        if feedback_store is not None:
            step, store_paths = "open the feedback store", [feedback_path]
            feedback_store.initialize()
            step, store_paths = "analyze the stores", [metrics_path, feedback_path]
        else:
            step, store_paths = "analyze the metrics store", [metrics_path]
        tuner = CompressionTuner(metrics_store, feedback_store, config=typed_cfg)
        recs = tuner.analyze(since_seconds=since_hours * 3600.0, tool_filter=tool_filter)
    except sqlite3.DatabaseError as exc:
        kind = type(exc).__name__
        # Escape each path, not the assembled line (``utils/display``): the
        # document keeps the raw values.
        shown = ", ".join(_disp(str(p)) for p in store_paths)
        click.echo(f"{_err('Error:')} cannot {step} ({shown}): {kind}", err=True)
        if as_json:
            raw = ", ".join(str(p) for p in store_paths)
            _json_fail(
                "tune",
                "store_invalid",
                f"cannot {step} ({raw}): {kind}",
                path=str(resolved),
                stores=[str(p) for p in store_paths],
            )
        sys.exit(1)
    finally:
        metrics_store.close()
        if feedback_store is not None:
            feedback_store.close()

    raw_servers: dict[str, Any] = data.get("upstream_servers", {})
    changes, skipped = _merge_tune_changes(recs, raw_servers)

    if as_json:
        payload = _tune_json_payload(
            changes, skipped, resolved=resolved, since_hours=since_hours, tool_filter=tool_filter
        )
        click.echo(_stdout_json(payload, indent=2))
        return

    if not changes:
        for entry in skipped:
            click.echo(f"{_warn('Skipped:')} {_disp(entry)}")
        # Say what was looked at: the readiness hints count retained calls of
        # any age, so "nothing" here can mean "nothing in this window". Not after
        # a skipped recommendation, which a wider window does not fix, and not
        # for an unbounded window, which cannot be widened.
        if not skipped and math.isfinite(since_hours):
            click.echo(
                f"Analysed the last {since_hours:g}h; a larger --since-hours widens the window."
            )
        click.echo("No recommendations.")
        return

    _render_tune_preview(changes, skipped, since_hours=since_hours, apply_hint=not do_apply)
    if not do_apply:
        return

    if assume_yes:
        selected: list[_TuneChange] | None = list(changes)
    elif _stdin_is_tty():
        click.echo("")
        selected = _pick_tune_changes(changes)
    else:
        click.echo(
            f"{_err('Error:')} no TTY; pass --yes to apply all "
            "(or run without --apply to preview).",
            err=True,
        )
        sys.exit(1)

    if not selected:
        click.echo("Aborted. No changes made.")
        return

    _apply_tune_changes(data, selected)
    config_error = _schema_validation_error(data)
    if config_error:
        click.echo(
            f"{_err('Error:')} applying would produce an invalid config "
            f"({_disp(config_error)}); nothing written.",
            err=True,
        )
        sys.exit(1)

    _config_text(resolved, data)  # before the backup, which a refused save would leave behind
    backup = _backup_config_snapshot(resolved, original_text)
    click.echo(f"Backup: {backup}")
    _save(resolved, data)
    tool_count = len({(c.server, c.tool) for c in selected})
    click.echo(f"{_ok('Applied')} {len(selected)} override(s) to {tool_count} tool(s).")
    click.echo(
        "  A running proxy hot-reloads the config; restore with: "
        f"{for_stdout(_shell_join(['cp', '--', str(backup), str(resolved)]))}"
    )


# ── prune command ──────────────────────────────────────────────────────
#
# Post-hoc version of the prune step that ``mms add --import --prune`` does
# inline. Needed because ``mms init`` intentionally leaves source-client
# registrations untouched (bootstrap-only invariant + read-only discovery
# contract — see PR #200 and #203), which means anyone who onboarded via
# ``mms init`` ends up with dual-registered servers and no in-tree way to
# collapse the dual path without manually running ``claude mcp remove`` per
# entry. ``mms prune`` is the explicit opt-in command that closes that gap.


PRUNE_EPILOG = """Examples:

Removes the direct registration from the client config; the upstream
stays in STM's config. Preview with --dry-run first.

\b
  mms prune --all --dry-run
  mms prune --all --dry-run --json
  mms prune filesystem
  mms prune --all --yes
"""


@cli.command(epilog=PRUNE_EPILOG)
@click.argument("names", nargs=-1)
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option(
    "--all",
    "all_servers",
    is_flag=True,
    help="Select every dual-registered upstream; sources mms cannot write are "
    "reported, not pruned. Required when no NAMES given.",
)
@click.option(
    "--yes",
    "-y",
    "assume_yes",
    is_flag=True,
    help="Skip the confirm prompt (scripts / CI / non-TTY callers).",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="Print what would be pruned; no writes.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON for scripting (requires --yes, or --dry-run).",
)
@with_config_write_lock(skip=lambda kwargs: bool(kwargs.get("dry_run")), json_envelope=True)
def prune(
    names: tuple[str, ...],
    config_path: str | None,
    all_servers: bool,
    assume_yes: bool,
    dry_run: bool,
    as_json: bool = False,
) -> None:
    """Remove direct registrations for STM upstreams that are dual-registered.

    Finds every STM upstream that's still directly registered in a source
    MCP client (``~/.claude.json``, project ``.mcp.json``, Claude Desktop)
    and removes the direct registration so tool calls route through STM —
    picking up compression, caching, and LTM surfacing, and collapsing the
    duplicate tool advertisement. The upstream stays in STM's config; prune
    may only update its recorded origin.

    Cursor registrations are found but never removed: nothing here writes a
    Cursor config, so each one is reported separately as a manual-only row and
    excluded from the execution plan (#955). A Cursor entry that is a different
    server under the name of one found to match gets no manual row; it is
    reported as a conflict.
    """
    config_path = resolve_cli_config_path(config_path).path
    if names and all_servers:
        raise click.UsageError("--all cannot be combined with explicit NAMES.")
    if not names and not all_servers:
        raise click.UsageError(
            "Pass upstream NAMES or --all. Use `mms list` to see what's configured."
        )

    path = Path(config_path)
    resolved, present = _examine_cli_config(path, json_action="prune" if as_json else None)
    if not present:
        click.echo(f"{_err('Error:')} config not found at {resolved}.", err=True)
        click.echo("  Run `mms init` first.", err=True)
        if as_json:
            _json_fail(
                "prune",
                "config_not_found",
                f"config not found at {resolved}",
                path=str(resolved),
            )
        sys.exit(1)

    def _prune_json_payload(
        planned: list[dict[str, str]],
        pruned: list[tuple[str, str]],
        failed: list[tuple[str, str, str]],
        manual: list[dict[str, str]] | None = None,
        conflicts: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        # All keys always present (locked shape — `host sync --json` doctrine)
        # so scripts can branch without existence checks.
        return {
            "action": "prune",
            "ok": not failed,
            "dry_run": dry_run,
            "config_path": str(resolved),
            "planned": planned,
            # Rows this command will not attempt: their source has no writer,
            # or its writer would edit the proxy config (#1715), so listing
            # them under `planned` would promise an action the writer refuses
            # (#955). Each carries the step to take.
            "manual": [{**row, "hint": _manual_row_hint(row)} for row in manual or []],
            # Sources holding a different server under the same name (#981).
            # Neither planned nor manual: there is no edit to recommend,
            # because that entry is not this server's registration.
            "conflicts": conflicts or [],
            "pruned": [{"name": n, "source": s} for n, s in pruned],
            "failed": [
                {
                    "name": n,
                    "source": s,
                    "error": e,
                    "hint": _source_removal_hint_for(n, s, resolved),
                }
                for n, s, e in failed
            ],
            # Plugin servers STM never imported, so prune has nothing to
            # remove for them; reported so "nothing to prune" is not read as
            # "everything routes through STM" (#1108).
            **_plugin_bypass_json(plugin_bypass),
            "codex_extra_servers": codex_extras,
        }

    data = _load(resolved, json_action="prune" if as_json else None)
    _echo_claude_config_gap(Path.cwd(), err=as_json)
    plugin_bypass = _plugin_bypass_servers(Path.cwd())
    _echo_plugin_bypass(plugin_bypass, err=as_json)
    from memtomem_stm.cli.host_bypass import codex_extra_servers, echo_codex_extras

    codex_extras = codex_extra_servers(Path.cwd(), known=())
    echo_codex_extras(codex_extras, err=as_json)
    upstreams: dict[str, dict[str, Any]] = data.get("upstream_servers", {})
    if not upstreams:
        if as_json:
            _echo_json(_prune_json_payload([], [], []))
            return
        click.echo("No upstream servers configured.")
        return

    dual = _find_dual_registered(upstreams, Path.cwd())

    if names:
        # ``not dual-registered`` subsumes three distinct states the user
        # doesn't need to disambiguate up front: name absent from STM config,
        # name present in STM but not in any source client, or name in both
        # but with a divergent identity (``_find_dual_registered`` skipped it
        # precisely because the source-client entry looks like a different
        # server). The error surfaces all three branches in one message.
        dual_names = {c.name for c in dual}
        missing = set(names) - dual_names
        if missing:
            click.echo(
                f"{_err('Error:')} not dual-registered: {', '.join(sorted(missing))}.",
                err=True,
            )
            click.echo(
                "  These names are either not STM upstreams, not in any source "
                "client, registered there as a different server (transport, "
                "command, arguments, URL, `env`, `headers` or checkout), "
                "registered with a part of that which cannot be read, or an "
                "entry for STM or its LTM server, which is not pruned.",
                err=True,
            )
            if as_json:
                _json_fail(
                    "prune",
                    "not_dual_registered",
                    f"not dual-registered: {', '.join(sorted(missing))}",
                    names=sorted(missing),
                    **_plugin_bypass_json(plugin_bypass),
                    codex_extra_servers=codex_extras,
                )
            sys.exit(1)
        requested = set(names)
        dual = [c for c in dual if c.name in requested]

    if not dual:
        if as_json:
            _echo_json(_prune_json_payload([], [], []))
            return
        click.echo("No dual-registered upstreams found.")
        return

    # Preview iteration and execution use the same writable target set, so a
    # user cannot approve fewer entries than get written. Manual-only rows
    # remain visible but sit outside the plan and writer allowlist.
    if not as_json:
        click.echo(_hdr(f"Dual-registered upstream(s): {len(dual)}"))
    # Width over the *displayed* names, not the stored ones: an escaped
    # name is longer than its raw form, so measuring the raw one would
    # leave the detail column ragged for exactly the rows the escaping is
    # for (#755). ``planned`` keeps the stored name — it is the ``--json``
    # plan, and its consumer matches it against the config.
    disp_names = {c.name: _disp(c.name) for c in dual}
    name_width = max((len(n) for n in disp_names.values()), default=0)
    details = {c.name: _format_candidate_detail(c.entry) for c in dual}
    planned, manual, aliased = _prune_targets(dual, proxy_config=resolved)
    if not as_json:
        for row in planned:
            click.echo(
                f"  {disp_names[row['name']]:<{name_width}}  "
                f"{details[row['name']]}  — {row['source']}"
            )
        for row in manual:
            # Named apart from the plan, not inside it: this run will not touch
            # these, and the removal hint is the whole remediation (#955).
            click.echo(
                f"  {disp_names[row['name']]:<{name_width}}  "
                f"{details[row['name']]}  — {row['source']}  (manual)"
            )
        _print_manual_prune_rows(manual)
        _print_conflict_rows(dual)

    if dry_run:
        if as_json:
            _echo_json(_prune_json_payload(planned, [], [], manual, _conflict_rows(dual)))
            return
        click.echo("")
        click.echo(f"{_ok('Dry run:')} no writes performed.")
        return

    if planned or aliased:
        # The host removals and the backup-log append come before the save
        # that would refuse this path (#1716). ``aliased`` keeps the rows the
        # split held for the proxy config in that set: together the two are
        # the rows ``_prune_refusal`` passed, which ``planned`` alone was
        # before #1715, so a proxy config that is Claude Code's own config is
        # still refused as a whole rather than reported as nothing to do.
        _refuse_claude_config_path(resolved)

    if not planned and not as_json:
        # Nothing here is this run's to write, so there is no consent to ask
        # for: a prompt (or a "pass --yes" exit without a TTY) would gate an
        # action the run cannot take, which the import path already skips
        # (#955). ``--json`` keeps its own contract.
        click.echo("")
        click.echo(
            f"{_ok('Nothing to remove automatically:')} follow the step for each (manual) "
            "row above. No changes made."
        )
        return

    if assume_yes:
        proceed = True
    elif as_json:
        # Never prompt in --json mode, even on a TTY — a formatting flag
        # must not authorize destructive writes (host sync precedent).
        _json_requires_yes("prune")
    elif _should_use_tui():
        click.echo("")
        proceed = click.confirm("Remove from source(s)?", default=False)
    else:
        click.echo(
            f"{_err('Error:')} no TTY; pass --yes to confirm (or --dry-run to preview).",
            err=True,
        )
        sys.exit(1)

    if not proceed:
        click.echo("Aborted. No changes made.")
        return

    pruned_at = utc_now_iso()
    allowed_sources = {(row["name"], row["source"]) for row in planned}
    # The rows this run can mark pruned; one the prune will refuse is not among
    # them. The save that marks them comes after the host removals (#1887).
    markable = [
        (cand.name, reg.source)
        for cand in dual
        for reg in cand.registrations
        if (cand.name, reg.source) in allowed_sources and _unwritable_number(reg.raw) is None
    ]
    if _unmarked_origin_rows(upstreams, dual, markable):
        _config_text(resolved, data)
    if allowed_sources:
        pruned, failed = _prune_imported_candidates(
            dual,
            pruned_at=pruned_at,
            proxy_config=resolved,
            allowed_sources=allowed_sources,
        )
    else:
        pruned, failed = [], []
    # Same step-③ metadata save as the inline import path: flip the matching
    # per-source ``origin`` rows for entries that have one. The save only
    # happens when a row actually flipped — entries without origin leave the
    # config untouched (the backup rows above are their only record).
    if _mark_pruned_sources(upstreams, dual, pruned, pruned_at):
        _save(resolved, data)
    # In --json mode the stdout success block is replaced by the payload;
    # the stderr failure diagnostics keep printing (stdout stays pure JSON).
    had_failures = _report_prune_results(
        pruned, failed, config_path=resolved, quiet_success=as_json
    )
    if as_json:
        _echo_json(_prune_json_payload(planned, pruned, failed, manual, _conflict_rows(dual)))
    if had_failures:
        sys.exit(1)


# ── eject command (#475 PR3) ───────────────────────────────────────────────
#
# Reverse of the import(+prune) forward path: write the entry back to its
# host config (``origin.original`` verbatim when captured), then remove it
# from STM. "Its host config" means the recorded origin when that origin is
# one this file writes; an unmanaged origin (``cursor-*``, #955) restores to
# an explicit ``--to`` target instead. Order invariant: host write FIRST, STM removal SECOND — every
# failure mode degrades to dual registration (visible, recoverable), never
# to a server registered nowhere. Like prune, this is an explicit opt-in
# writer; discovery itself stays read-only (#202/#226 lineage).


def _denormalize_client_entry(entry: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Reconstruct a host-config entry from an STM upstream entry.

    Degraded inverse of :func:`_normalize_client_entry` for entries without
    an ``origin.original`` (manual ``mms add``, pre-#475 imports). Forward
    normalization is lossy — ``_DANGEROUS_ENV_KEYS`` are filtered, and
    imports made before HTTP ``headers`` were captured carry none — so the
    reconstruction cannot recover those; the returned warnings name what may
    be missing. STM-only
    fields (prefix, compression, budgets, ...) are dropped by construction:
    the host entry is built from the transport-identifying fields alone.
    """
    transport = entry.get("transport", "stdio")
    warnings: list[str] = []
    if transport == "stdio":
        payload: dict[str, Any] = {"type": "stdio", "command": entry.get("command", "")}
        args = entry.get("args")
        if isinstance(args, list) and args:
            payload["args"] = [str(a) for a in args]
        env = entry.get("env")
        if isinstance(env, dict) and env:
            payload["env"] = {str(k): str(v) for k, v in env.items()}
        warnings.append("env keys filtered at import time (LD_PRELOAD etc.) are not recoverable")
    else:
        # STM calls streamable HTTP ``streamable_http``; host configs and the
        # claude CLI call it ``http`` (``_normalize_client_entry`` accepts both).
        payload = {
            "type": "sse" if transport == "sse" else "http",
            "url": entry.get("url", ""),
        }
        headers = entry.get("headers")
        if isinstance(headers, dict) and headers:
            payload["headers"] = {str(k): str(v) for k, v in headers.items()}
        else:
            warnings.append(
                "no HTTP headers recorded on this entry — imports made before "
                "headers were captured restore with none"
            )
    return payload, warnings


def _parse_eject_to(value: str) -> tuple[_SourceSpec, str | None]:
    """Parse ``--to kind[:PATH]`` into a source spec + resolved path.

    User-supplied paths are resolved here (relative paths, ``~``) — unlike
    ``origin.source.path``, which is used exactly as recorded because the
    claude CLI keyed it (already realpath'd; re-deriving could relocate the
    restore). Raises :class:`click.UsageError` on an unknown kind, a path on
    a kind that doesn't take one, or a path that cannot be resolved.
    """
    kind, _, path_part = value.partition(":")
    spec = _SOURCE_BY_KIND.get(kind)
    if spec is not None and not spec.managed:
        # Discovered but never written (#955): eject restores an entry to its
        # host config, and there is no writer for this one.
        spec = None
    if spec is None:
        kinds = " | ".join(s.kind for s in _SOURCE_SPECS if s.managed)
        raise click.UsageError(f"--to must be one of: {kinds} (got {value!r})")
    try:
        if kind == "claude-project":
            return spec, str(Path(path_part or ".").expanduser().resolve())
        if kind == "mcp-json":
            return spec, str(Path(path_part or ".mcp.json").expanduser().resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        # RuntimeError: an unknown ``~user``, or a symlink loop before Python
        # 3.13. The type only — the exception's text repeats the path (#1648).
        raise click.UsageError(
            f"--to {kind}: cannot resolve the path ({type(exc).__name__})"
        ) from exc
    if path_part:
        raise click.UsageError(f"--to {kind} does not take a :PATH suffix")
    return spec, None


class _HostConfigReadError(ValueError):
    """The eject pre-check cannot establish that a target is safe to write."""


def _read_eject_host_json(path: Path, *, strict: bool) -> dict[str, Any] | None:
    if not strict:
        return _read_json_safely(path)
    try:
        # A FIFO here would block the read until a writer appears (#1703).
        raw = read_regular_text(path)
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise _HostConfigReadError(
            f"{path} is not valid UTF-8 (byte offset {exc.start}); fix it before ejecting"
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise _HostConfigReadError(
            f"cannot read target config {path} ({type(exc).__name__}); fix it before ejecting"
        ) from exc
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _HostConfigReadError(
            f"cannot parse target config {path} ({type(exc).__name__}); fix it before ejecting"
        ) from exc
    if not isinstance(data, dict):
        raise _HostConfigReadError(f"target config {path} is not an object; fix it before ejecting")
    return data


def _eject_host_config_path(kind: str, path: str | None) -> Path | None:
    if kind == "mcp-json":
        return Path(path) if path else None
    if kind == "claude-desktop":
        return _desktop_config_path()
    if kind in _CLAUDE_GLOBAL_CONFIG_KINDS:
        resolved = claude_global_config()
        return None if isinstance(resolved, ClaudeConfigUnknown) else resolved
    return None


def _read_host_servers(
    kind: str, path: str | None, *, strict: bool = False
) -> dict[str, Any] | None:
    """Read-only ``mcpServers`` map for one host target; ``None`` when absent.

    Same backing files as :func:`_discover_candidates`. Eject's no-clobber
    pre-check (strict: unreadable is an error) and post-write verify both read
    the host config directly rather than parsing ``claude mcp get`` output — the latter has no
    machine-readable contract, and a parse drift could false-pass the
    verify or leak secret values through diagnostics.

    A Claude Code target is read from the file and ``projects`` slot Claude
    Code uses (#1271): the slot is derived from the recorded project directory,
    which is also the cwd ``claude mcp add -s local`` runs in, so the write and
    this read meet in one slot. When STM cannot tell either, strict refuses
    before anything is removed or added.
    """
    if kind in _CLAUDE_GLOBAL_CONFIG_KINDS:
        resolved = claude_global_config()
        if isinstance(resolved, ClaudeConfigUnknown):
            if strict:
                raise _HostConfigReadError(
                    "STM cannot tell which file Claude Code reads its config from ("
                    f"{CLAUDE_CONFIG_UNKNOWN_REASONS[resolved.reason]}); "
                    "restore the registration manually in the active Claude configuration"
                )
            return None
    slot_key = claude_project_key(Path(path)) if kind == "claude-project" and path else None
    if kind == "claude-project" and slot_key is None:
        if strict:
            raise _HostConfigReadError(
                f"STM cannot tell which project entry Claude Code uses for {path} "
                "(e.g. a linked worktree, a submodule or a symlinked .git); "
                "restore the registration manually"
            )
        return None
    config_path = _eject_host_config_path(kind, path)
    if config_path is None:
        return None
    data = _read_eject_host_json(config_path, strict=strict)
    if kind == "claude-project":
        cc = data
        projects = cc.get("projects") if cc else None
        if strict and cc is not None and "projects" in cc and not isinstance(projects, dict):
            raise _HostConfigReadError(
                f"target config {config_path}: projects is not an object; fix it before ejecting"
            )
        candidate = projects.get(slot_key) if isinstance(projects, dict) else None
        if (
            strict
            and isinstance(projects, dict)
            and slot_key in projects
            and not isinstance(candidate, dict)
        ):
            raise _HostConfigReadError(
                f"target config {config_path}: project {slot_key} is not an object; "
                "fix it before ejecting"
            )
        data = candidate if isinstance(candidate, dict) else None
    if not isinstance(data, dict):
        return None
    servers = data.get("mcpServers")
    if strict and "mcpServers" in data and not isinstance(servers, dict):
        raise _HostConfigReadError(
            f"target config {config_path}: mcpServers is not an object; fix it before ejecting"
        )
    return servers if isinstance(servers, dict) else None


def _host_existing_entry(
    kind: str, path: str | None, name: str, *, strict: bool = False
) -> dict[str, Any] | None:
    servers = _read_host_servers(kind, path, strict=strict)
    entry = servers.get(name) if servers else None
    if strict and servers is not None and name in servers and not isinstance(entry, dict):
        raise _HostConfigReadError(
            f"target config {_eject_host_config_path(kind, path)}: server entry is not an object; "
            "fix it before ejecting"
        )
    return entry if isinstance(entry, dict) else None


def _payload_secret_keys(payload: dict[str, Any]) -> list[str]:
    """``env`` / ``headers`` keys whose values classify as secrets.

    Reuses the ``mms import`` classifier so the two flows agree on what
    counts as a credential. Decides whether the ``claude mcp add-json``
    shell-out would put a secret on argv (visible in the process list) —
    the §7 gate that ``--yes`` must never bypass.
    """
    from memtomem_stm.mms.secrets import classify_env

    found: list[str] = []
    for section in ("env", "headers"):
        block = payload.get(section)
        if not isinstance(block, dict):
            continue
        text = {str(k): str(v) for k, v in block.items()}
        for key, cls in classify_env(text).items():
            if cls.is_secret:
                found.append(f"{section}.{key}")
    return found


def _dict_diff_paths(
    expected: dict[str, Any], actual: dict[str, Any], prefix: str = ""
) -> list[str]:
    """Dotted paths where ``actual`` deviates from ``expected`` (post-write verify).

    Values compare as JSON (:func:`json_equal`): ``1`` and ``True`` differ,
    ``1`` and ``1.0`` do not (#1796).
    """
    paths: list[str] = []
    for key in expected.keys() | actual.keys():
        dotted = f"{prefix}{key}"
        if key not in actual:
            paths.append(f"{dotted} (dropped)")
        elif key not in expected:
            paths.append(f"{dotted} (added)")
        elif isinstance(expected[key], dict) and isinstance(actual[key], dict):
            paths.extend(_dict_diff_paths(expected[key], actual[key], prefix=f"{dotted}."))
        elif not json_equal(expected[key], actual[key]):
            paths.append(f"{dotted} (changed)")
    return sorted(paths)


def _json_config_set_entry(
    path: Path, name: str, entry: dict[str, Any], *, default_mode: int
) -> tuple[bool, str | None]:
    """Set ``mcpServers[name]`` in a plain JSON host config, atomic write.

    Restore counterpart of :func:`_desktop_json_remove_entry`; also the
    ``.mcp.json`` writer (direct edit by design — argv non-exposure plus
    writing exactly the recorded path, where ``claude mcp add-json -s
    project`` would resolve by cwd). A corrupt existing file refuses the
    write rather than clobbering — restoring one entry must not destroy a
    config the user can still fix by hand. An existing file keeps its mode
    (a restore shouldn't change permissions); ``default_mode`` only applies
    to newly created files.
    """
    existing: dict[str, Any] = {}
    raw: str | None
    try:
        # Not a plain read: a FIFO swapped in after planning would block it (#1722).
        raw = read_regular_text(path)
    except FileNotFoundError:
        raw = None
    except UnicodeDecodeError as exc:
        # The exception's own text quotes the offending byte; give the offset only.
        return (
            False,
            f"{path} is not valid UTF-8 (byte offset {exc.start}) — fix or move it aside and retry",
        )
    except OSError as exc:
        return (False, f"read error: {exc}")
    if raw is not None:
        try:
            loaded = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            return (False, f"parse error: {exc} — fix or move {path} aside and retry")
        if not isinstance(loaded, dict):
            return (False, f"{path} top-level is not an object")
        existing = loaded
        try:
            default_mode = path.stat().st_mode & 0o777
        except OSError:
            pass
    servers = existing.get("mcpServers")
    if "mcpServers" in existing and not isinstance(servers, dict):
        return (False, f"{path} mcpServers is not an object — fix it before ejecting")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers
    servers[name] = entry
    try:
        serialized = _json_dumps(existing, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except RecursionError:
        return (False, f"{path} is nested too deeply to rewrite — fix or move it aside and retry")
    except ValueError:
        # The number can be in the file or in the entry being restored.
        return (False, f"{path} would hold {_UNWRITABLE_NUMBER}; nothing was written")
    try:
        atomic_write_text(
            path,
            serialized,
            mode=default_mode,
            durable=True,
        )
    except OSError as exc:
        return (False, f"write error: {exc}")
    return (True, None)


def _claude_mcp_add_json(
    name: str, payload: dict[str, Any], scope: str, cwd: str | None = None
) -> tuple[bool, str | None]:
    """Shell out to ``claude mcp add-json <name> '<json>' -s <scope>``.

    Returns ``(ok, error_message_or_None)`` — non-fatal failure contract
    matching :func:`_claude_mcp_remove`, so eject leaves the STM entry put
    and prints the manual command instead of aborting the run. ``cwd`` is
    set for the ``local`` scope only (see :func:`_run_claude_mcp`).
    """
    cmd = ["claude", "mcp", "add-json", name, json.dumps(payload, ensure_ascii=False)]
    cmd += ["-s", scope]
    try:
        result = _run_claude_mcp(cmd, cwd=cwd)
    except FileNotFoundError:
        return (False, "`claude` CLI not on PATH")
    except subprocess.TimeoutExpired:
        return (False, "`claude mcp add-json` timed out")
    except OSError as exc:
        return (False, f"OS error invoking `claude`: {exc}")
    if result.returncode != 0:
        msg = (result.stderr or result.stdout or "").strip()
        return (False, msg or f"`claude mcp add-json` exited {result.returncode}")
    return (True, None)


def _eject_failure_hint(
    name: str, kind: str, path: str | None, payload: dict[str, Any], proxy_config: Path
) -> str:
    """Manual step for a failed eject row.

    A row refused because its host config is the proxy config (#1636) gets
    no paste-into-this-file instruction — following it would make the write
    the refusal prevented. The alias is asked again from the same inputs as
    the refusal, not read back out of the error text.
    """
    host_configs = _eject_alias_paths(kind, path)
    if host_configs is None:
        return (
            f"# STM cannot read the current directory, so it cannot tell whether "
            f"{_disp(str(path))} is the proxy config {_disp(str(proxy_config))}: "
            f"{_eject_alias_retry(_disp(name))}."
        )
    for host_config in host_configs:
        hint = _proxy_config_alias_hint(
            host_config, proxy_config, _eject_alias_retry(_disp(name)) + "."
        )
        if hint is not None:
            return hint
    return _eject_manual_hint(name, kind, path, payload)


def _eject_alias_retry(name: str) -> str:
    """The manual step for an eject target that is (or may be) the proxy config.

    ``--to`` does not override a usable recorded origin, so it is offered only
    for an entry without one. ``name`` arrives escaped for the terminal, or
    raw for a plan error (escaped when it is printed).
    """
    return (
        "point the restore at the host's own config — correct the entry's "
        "recorded origin, or pass --to when it has none — or give the two separate "
        f"files ('{name}' remains in STM)"
    )


def _eject_alias_paths(kind: str, path: str | None) -> list[Path] | None:
    """Every spelling of an eject target that must not be the proxy config.

    The writer expands ``~`` (:func:`atomic_write_text`), while the verify
    opens the recorded path as written, relative to the cwd
    (:func:`_read_host_servers`). A recorded ``~/x`` is therefore checked both
    ways: if either reaches the proxy config, the write or the verify would
    land there. ``None`` when a relative target cannot be joined to the cwd
    because the cwd cannot be read: the target is then undecidable.
    """
    host_config = _eject_host_config_path(kind, path)
    if host_config is None:
        return []
    paths = [host_config]
    if not host_config.is_absolute():
        # ``cwd / "~/x"`` no longer starts with ``~``, so it is not expanded.
        try:
            paths.append(Path.cwd() / host_config)
        except OSError:
            return None
    return paths


def _eject_alias_error(kind: str, path: str | None, proxy_config: Path) -> str | None:
    """The alias refusal for an eject target, checking each of its spellings."""
    host_configs = _eject_alias_paths(kind, path)
    if host_configs is None:
        # Refused as undecidable, per entry, rather than ending the run with
        # the lookup's exception (#1648).
        return (
            f"cannot tell whether the host config {path} is the proxy config "
            f"{proxy_config} (the current directory cannot be read); refusing to modify "
            "it, nothing was written"
        )
    for host_config in host_configs:
        error = _proxy_config_alias_error(host_config, proxy_config)
        if error is not None:
            return error
    return None


def _eject_manual_hint(name: str, kind: str, path: str | None, payload: dict[str, Any]) -> str:
    """Copy-paste restore fallback when a host writer fails or is declined.

    Prints the full restore JSON (secrets included) — terminal output for
    the operator's own paste-back, per the RFC fallback UX; this is not the
    argv-exposure surface the secret gate covers.

    The ``# Edit`` branch is prose rather than a command, so ``_shell_join``
    never guards it; its config-derived interpolations are display-escaped by
    ``_disp`` instead (#754). The name is rendered by ``json.dumps`` — quotes
    included — rather than wrapped in literal quotes, so a name containing
    ``"`` or ``\\`` produces a fragment that still parses back to that exact
    key. Both used to break it, but a backslash broke it two different ways
    depending on what followed: an undefined JSON escape (``\\s``) made the
    fragment invalid, while a defined one (``\\b``) parsed silently into a
    *different* key.
    """
    try:
        payload_json = json.dumps(payload, ensure_ascii=False)
        payload_ascii = json.dumps(payload)
    except RecursionError:
        # Rendered on failure rows too, including ones that failed for another
        # reason, so it must not raise (#1282). The value stays where it is.
        return (
            f"# the restore payload for {_disp(name)} is nested too deeply to print; the "
            f"entry is still in the STM config under upstream_servers.{_disp(name)}"
        )
    if kind == "claude-user":
        return _shell_join(["claude", "mcp", "add-json", name, payload_json, "-s", "user"])
    if kind == "claude-project":
        # `&&` is a shell chain operator valid in both cmd.exe and POSIX sh, so it
        # stays a literal between two independently-joined commands — never an argv token.
        chain = (
            f"{_shell_join(['cd', path or '.'])} && "
            f"{_shell_join(['claude', 'mcp', 'add-json', name, payload_json, '-s', 'local'])}"
        )
        note_command(chain, _HINT_UNRENDERABLE)  # as one, not half of it
        return chain
    spec = _SOURCE_BY_KIND.get(kind)
    if spec is not None and not spec.managed:
        # Same wrong-file class as the writer backstop (#955): the branch below
        # names Claude Desktop's config for every kind it does not recognize,
        # and an unmanaged source is not in that file.
        #
        # Unreachable through an ``_EjectPlan`` today — both call sites pass
        # ``plan.kind``, and ``_resolve_eject_plan`` takes that from a managed
        # origin or from ``_parse_eject_to``, which refuses unmanaged kinds. It
        # stays as the third reader of the ``managed`` rule, kept in lockstep
        # with the writer and the prune refusal, and is pinned by direct unit
        # calls rather than by a command-level test (#955 review).
        # Same fragment as every other kind: this helper's contract is a
        # copy-pasteable restore, and an unmanaged source is the one case
        # where hand-editing is the ONLY route — dropping the payload here
        # would leave the operator to reconstruct it from the config.
        where = (
            path
            if kind == "cursor-project" and path
            else _UNMANAGED_SOURCE_FILES.get(kind, f"the {spec.label} config")
        )
        return (
            f"# Edit {_disp(str(where))} and add under mcpServers: "
            f"{_server_json_fragment(name, payload_json, payload_ascii)}"
        )
    target = path if kind == "mcp-json" else str(_desktop_config_path())
    return (
        f"# Edit {_disp(str(target))} and add under mcpServers: "
        f"{_server_json_fragment(name, payload_json, payload_ascii)}"
    )


def _server_json_fragment(name: str, payload_json: str, payload_ascii: str) -> str:
    """``"name": {payload}`` to paste under ``mcpServers``.

    Both JSON halves need ``_disp`` on top of ``json.dumps``:
    ``ensure_ascii=False`` escapes only what JSON requires — the C0 subset — so
    every other member of ``_disp_escapes``'s set survives raw inside string
    values. Applying ``_disp`` after encoding is safe and order-dependent —
    ``\\uXXXX`` is itself a JSON string escape and ``_disp`` never touches
    backslashes, so ``json.dumps``'s own escapes pass through unchanged and the
    fragment still parses back to the identical name and payload.

    An encoding that lacks a character gets the all-ASCII spelling of the same
    value: stderr's own escapes, ``\\xe9`` and ``\\U0001f600``, are not JSON (#1915).
    """

    fragment = f"{_disp(json.dumps(name, ensure_ascii=False))}: {_disp(payload_json)}"
    note_command(fragment, f"{_disp(json.dumps(name))}: {_disp(payload_ascii)}")
    return fragment


@dataclass
class _EjectPlan:
    """Resolved restore action for one entry (or the reason it can't run)."""

    name: str
    kind: str = ""
    path: str | None = None
    payload: dict[str, Any] | None = None
    verbatim: bool = False
    skip_write: bool = False
    overwrite: bool = False
    needs_secret_confirm: bool = False
    warnings: list[str] | None = None
    pruned_duplicates: list[str] | None = None
    error: str | None = None
    # The pasteable option inside ``error``, which the text report must not escape.
    retry_option: str | None = None


def _latest_backup_row(name: str) -> dict[str, Any] | None:
    """Most recent prune-backup row for ``name``, or None.

    Suggestion source only (RFC §4.2): eject never auto-adopts a backup row
    — it may be stale relative to what the host had last — so the caller
    prints it and asks the user to re-run with ``--to`` after checking.
    """
    path = _pruned_backup_path()
    data = _read_json_safely(path)
    entries = data.get("entries") if data else None
    if not isinstance(entries, list):
        return None
    for row in reversed(entries):
        if isinstance(row, dict) and row.get("name") == name:
            return row
    return None


def _resolve_eject_plan(
    name: str,
    entry: Any,
    to_spec: tuple[_SourceSpec, str | None] | None,
    *,
    proxy_config: Path,
    force: bool,
    allow_argv_secrets: bool,
    interactive: bool = True,
) -> _EjectPlan:
    """Decide target, payload, and guards for one entry — no writes.

    Implements RFC #475 §4.3 steps 1–3 plus the secret gate's non-TTY
    branch. TTY secret confirmation is deferred to execution time so the
    prompt sits next to the write it authorizes. ``interactive=False``
    (the ``--json`` path, which never prompts) forces the secret gate down
    the non-TTY branch even on a real TTY, so the entry fails with the
    same wording in both modes.
    """
    if not isinstance(entry, dict):
        return _EjectPlan(name=name, error="entry is not an object — fix the config by hand")
    if _is_self_reference(entry):
        return _EjectPlan(name=name, error="refusing to eject STM's own registration")

    origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else None
    source = origin.get("source") if origin and isinstance(origin.get("source"), dict) else None
    warnings: list[str] = []

    # Step 1 — target: origin.source wins; --to is the escape hatch for
    # origin-less entries or a vanished origin path.
    kind = path = None
    no_origin = "no usable origin recorded"
    # Not looked up unless it is text: a list or an object there is unhashable.
    source_kind = source.get("kind") if source else None
    origin_spec = _SOURCE_BY_KIND.get(source_kind) if isinstance(source_kind, str) else None
    if source and origin_spec is not None and origin_spec.managed:
        kind = source["kind"]
        path = source.get("path") if isinstance(source.get("path"), str) else None
    elif origin_spec is not None:
        # Recorded, but nothing can write it back (#955). Falls through to the
        # `--to` escape hatch rather than claiming the origin is unusable for
        # the usual reason (a vanished path).
        no_origin = f"{origin_spec.label} entries cannot be ejected — mms never writes that config"
    if kind == "claude-project" and (path is None or not Path(path).is_dir()):
        no_origin = f"origin project directory no longer exists: {path}"
        kind = path = None
    if kind == "mcp-json" and (path is None or not Path(path).parent.is_dir()):
        no_origin = f"origin .mcp.json directory no longer exists: {path}"
        kind = path = None
    if kind is None:
        if to_spec is None:
            row = _latest_backup_row(name)
            if row is not None:
                src = row.get("source") or {}
                recorded_kind = src.get("kind", "?") if isinstance(src, dict) else "?"
                # The set test and the lookup below hash it.
                hint = recorded_kind if isinstance(recorded_kind, str) else "?"
                recorded_path = src.get("path") if isinstance(src, dict) else None
                retry_option: str | None = None
                if (
                    hint in {"claude-project", "mcp-json"}
                    and isinstance(recorded_path, str)
                    and recorded_path
                ):
                    target_value = f"{hint}:{recorded_path}"
                    # Render a copy-paste-safe shell argument. This is POSIX/
                    # PowerShell-oriented quoting, not cmd.exe syntax.
                    retry_option = f"--to {shlex.quote(target_value)}"
                    note_command(retry_option, _HINT_UNRENDERABLE)
                    retry_target = f"`{retry_option}`"
                elif (spec := _SOURCE_BY_KIND.get(hint)) is not None and spec.managed:
                    retry_target = f"`--to {hint}`"
                else:
                    retry_target = f"`--to TARGET` ({_EJECT_TARGETS_HELP})"
                return _EjectPlan(
                    name=name,
                    error=(
                        f"{no_origin} — the prune backup log has a row "
                        f"for '{name}' (kind={hint}, pruned_at={row.get('pruned_at')}); "
                        f"verify it is current, then re-run with {retry_target}"
                    ),
                    retry_option=retry_option,
                )
            return _EjectPlan(
                name=name,
                error=(
                    f"{no_origin}; STM cannot infer the original host — re-run with "
                    f"`--to TARGET` where TARGET is one of: {_EJECT_TARGETS_HELP}. "
                    "This STM entry was not changed"
                ),
            )
        spec, to_path = to_spec
        kind, path = spec.kind, to_path
        if kind == "claude-project" and (path is None or not Path(path).is_dir()):
            return _EjectPlan(name=name, error=f"--to project directory does not exist: {path}")

    # A target that is the proxy config is refused here, before step 3 reads
    # it: the no-clobber check and the secret gate would otherwise answer with
    # guidance about that file ("pass --force", "fix it", "--allow-argv-
    # secrets"), and a refused plan is never offered for consent (#1648).
    alias = _eject_alias_error(kind, path, proxy_config)
    if alias is not None:
        return _EjectPlan(name=name, error=f"{alias}; {_eject_alias_retry(name)}")

    # Step 2 — payload: verbatim original first; reconstructed otherwise.
    original = origin.get("original") if origin else None
    if isinstance(original, dict) and _has_unreadable_type(original):
        # STM's discovery never captures one (#1267). Refuse before anything
        # is written or removed, ``--force`` included: unnormalized, the
        # original gets no drift check, and restoring it would trade the STM
        # registration for a host entry that discovery itself skips.
        return _EjectPlan(
            name=name,
            error=(
                "origin.original has a 'type' that is not a string — "
                "fix origin.original.type in the proxy config by hand"
            ),
        )
    if isinstance(original, dict):
        payload: dict[str, Any] = copy.deepcopy(original)
        verbatim = True
        number = _unwritable_number(original, "origin", "original")
        normalized = _normalize_client_entry(original)
        if normalized is not None:
            if (
                source
                and source.get("kind") == "cursor-project"
                and normalized.get("transport") == "stdio"
                and isinstance(source.get("path"), str)
            ):
                # Cursor's project config omits cwd because the client
                # supplies the checkout implicitly. Discovery materializes
                # that context on the STM entry, while ``origin.original``
                # intentionally stays verbatim. Reconstruct the same value
                # from the recorded ``<checkout>/.cursor/mcp.json`` path so
                # an unchanged import does not look edited. Deriving rather
                # than copying ``entry["cwd"]`` keeps a real STM-side cwd
                # change visible to the drift guard.
                normalized["cwd"] = str(Path(source["path"]).parent.parent)
            if _same_server(entry, normalized) is False:
                warnings.append(
                    "STM entry was modified after import — restoring the original "
                    "host entry as imported (STM-side changes are not carried over)"
                )
    else:
        payload, loss = _denormalize_client_entry(entry)
        verbatim = False
        if "command" in payload and not isinstance(payload["command"], str):
            # Asked of the payload STM builds, not of the entry: a remote
            # entry's reconstruction has no ``command``, and a captured
            # original is restored as it was captured. Such a value used to
            # reach the host (``null``) or end in a traceback (#1899).
            return _EjectPlan(
                name=name,
                error="'command' is not a string — fix it in the proxy config by hand",
            )
        # Asked of the entry's own fields: the payload holds them as text, and
        # its ``type`` is read from ``transport``.
        used = ("transport", *(key for key in payload if key != "type"))
        number = _unwritable_number({key: entry.get(key) for key in used})
        warnings.append("no verbatim original captured — restoring a reconstructed entry")
        warnings.extend(loss)
    if number is not None:
        # The host would get another value, or a literal that is not JSON (#1887).
        return _EjectPlan(
            name=name,
            error=f"the entry holds {number} — fix it in the proxy config by hand",
        )

    # Step 3 — no-clobber guard against the live host config.
    skip_write = overwrite = False
    try:
        existing = _host_existing_entry(kind, path, name, strict=True)
    except _HostConfigReadError as exc:
        return _EjectPlan(name=name, error=str(exc))
    if existing is not None and _has_unreadable_type(existing):
        # Refused like the original above, ``--force`` included (#1267): an
        # overwrite is verified by re-reading the entry, and a leftover
        # unreadable ``type`` there would pass as schema loss.
        return _EjectPlan(
            name=name,
            error=(
                f"the target's '{name}' has a 'type' that is not a string — "
                "fix that host entry by hand"
            ),
        )
    if existing is not None:
        existing_norm = _normalize_client_entry(existing)
        payload_norm = _normalize_client_entry(payload)
        # Same comparator as every other identity check here (#955 review).
        # Both operands are normalized host entries, so neither carries a
        # ``cwd`` and this reduces to signature equality — routing through it
        # is about having one reader of the rule, not about cwd.
        match = (
            _same_server(existing_norm, payload_norm)
            if existing_norm is not None and payload_norm is not None
            else None
        )
        if match is not None:
            if match:
                skip_write = True
            elif force:
                overwrite = True
            else:
                return _EjectPlan(
                    name=name,
                    error=(
                        f"a different '{name}' already exists in the target "
                        "(command/url, args or env/headers mismatch) — pass --force "
                        "to overwrite it"
                    ),
                )
        # A missing signature on either side is NEVER an idempotent match:
        # full structural equality is the only skip condition (#475 R1 M1).
        elif json_equal(existing, payload):
            skip_write = True
        elif force:
            overwrite = True
        else:
            return _EjectPlan(
                name=name,
                error=(
                    f"the target already has '{name}' and its identity can't be "
                    "compared (no command/url signature) — pass --force to overwrite"
                ),
            )

    # Secret gate (§7) — shell-out scopes only, and only when a write will
    # actually run. --yes never bypasses this; --allow-argv-secrets is the
    # single override for both TTY and non-TTY.
    needs_secret_confirm = False
    spec = _SOURCE_BY_KIND[kind]
    shell_out = spec.kind in ("claude-user", "claude-project")
    if shell_out and not skip_write and not allow_argv_secrets:
        secret_keys = _payload_secret_keys(payload)
        if secret_keys:
            if not interactive or not _should_use_tui():
                return _EjectPlan(
                    name=name,
                    error=(
                        f"payload carries secret-classified values ({', '.join(secret_keys)}) "
                        "that `claude mcp add-json` would expose on argv — pass "
                        "--allow-argv-secrets to proceed (--yes does not cover this)"
                    ),
                )
            needs_secret_confirm = True
            warnings.append(
                f"secret-classified values on argv if confirmed: {', '.join(secret_keys)}"
            )

    pruned_dups: list[str] = []
    for dup in _origin_duplicate_rows(origin) if origin else []:
        if isinstance(dup, dict) and dup.get("pruned"):
            dup_kind = dup.get("kind")
            label_spec = _SOURCE_BY_KIND.get(dup_kind) if isinstance(dup_kind, str) else None
            pruned_dups.append(label_spec.label if label_spec else str(dup_kind))

    # Every writer and the manual hint encode the payload, so prove it encodes
    # before anything runs, ``--dry-run`` included. Discarded; a
    # ``RecursionError`` here becomes the caller's plan error (#1282).
    json.dumps(payload, ensure_ascii=False)

    return _EjectPlan(
        name=name,
        kind=kind,
        path=path,
        payload=payload,
        verbatim=verbatim,
        skip_write=skip_write,
        overwrite=overwrite,
        needs_secret_confirm=needs_secret_confirm,
        warnings=warnings,
        pruned_duplicates=pruned_dups,
    )


def _argv_spawn_error(name: str, payload: dict[str, Any]) -> str | None:
    """Why the ``claude mcp add-json`` argv cannot be built and spawned, or None.

    ``subprocess`` encodes arguments to UTF-8 and raises ``UnicodeEncodeError``
    on a lone surrogate — a raise the callers' ``FileNotFoundError`` /
    ``OSError`` handlers do not cover. Asking before a destructive step turns
    that into the ordinary non-fatal failure those callers already report.
    A payload nested past the encoder's recursion limit is the same kind of
    answer (#1282): it runs at the depth ``_claude_mcp_add_json``'s own encode
    will, so a pass here leaves no window after the ``--force`` pre-remove.
    """
    try:
        name.encode("utf-8")
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return "server name or payload is not valid UTF-8"
    except RecursionError:
        return "payload is nested too deeply to pass to `claude mcp add-json`"
    return None


def _eject_host_write(plan: _EjectPlan) -> tuple[bool, str | None]:
    """Dispatch the host write for one resolved plan (RFC §4.1 writer table)."""
    assert plan.payload is not None
    spec = _SOURCE_BY_KIND[plan.kind]
    if not spec.managed:
        # Plan resolution already refuses these, so this is the backstop rather
        # than the gate — but the final branch below writes Claude Desktop's
        # config for every kind it does not recognize, which is exactly the
        # wrong-file write #955 exists to prevent. A second reader of a rule
        # goes wrong one copy at a time, so both copies say it.
        return (False, f"{spec.label} entries cannot be ejected — mms never writes that config")
    if plan.kind in ("claude-user", "claude-project"):
        scope = spec.claude_scope or "user"
        cwd = plan.path if plan.kind == "claude-project" else None
        # Both paths below spawn `claude mcp …` with the name and payload as
        # arguments, which `subprocess` encodes to UTF-8 — a raise neither
        # `_claude_mcp_add_json` nor `_claude_mcp_remove` catches, since both
        # guard `FileNotFoundError`/`OSError` (#757). Check once, before
        # either: on the `--force` path the pre-remove is destructive and
        # would otherwise leave the host with neither the old registration
        # nor the new one, and on the plain path an uncaught traceback
        # replaces the "cannot eject" diagnostic this function exists to
        # return.
        spawn_error = _argv_spawn_error(plan.name, plan.payload)
        if spawn_error is not None:
            return (False, spawn_error)
        # The pre-check read the file Claude Code used then. The resolver's
        # answer can only become unknown in this process (a legacy
        # `.config.json` appearing; the environment is fixed), and then
        # neither verb would act on the file the pre-check read, so it is
        # asked again before each one (#1271). This narrows the window, it
        # does not close it: the file can still be edited or replaced while
        # a `claude` subprocess runs, which no check here can see (#1301).
        if _claude_config_unknown_now():
            return (False, _EJECT_CONFIG_UNKNOWN + "; nothing was changed at the host")
        if plan.overwrite:
            # `claude mcp add-json` has no overwrite flag (same probe lineage
            # as `claude mcp add`, cli/proxy.py:274) — remove-then-add. The
            # pre-remove needs the same cwd as the add: `-s local` resolves
            # its project slot from the process cwd on both verbs.
            ok, err = _claude_mcp_remove(plan.name, scope, cwd=cwd)
            if not ok:
                return (False, f"--force pre-remove failed: {err}")
            if _claude_config_unknown_now():
                return (
                    False,
                    _EJECT_CONFIG_UNKNOWN + f"; the --force pre-remove already removed "
                    f"'{plan.name}' from the host and it was not added back",
                )
        return _claude_mcp_add_json(plan.name, plan.payload, scope, cwd=cwd)
    # ``plan.path`` is always set for mcp-json by plan resolution (the
    # preflight rejected pathless targets); mypy can't see that invariant.
    target = Path(plan.path or "") if plan.kind == "mcp-json" else _desktop_config_path()
    # .mcp.json is a shared project file (0644 precedent in
    # _write_mcp_json_for_stm); the Desktop config carries secrets (0600).
    default_mode = 0o644 if plan.kind == "mcp-json" else 0o600
    return _json_config_set_entry(target, plan.name, plan.payload, default_mode=default_mode)


_EJECT_CONFIG_UNKNOWN = "STM can no longer tell which file Claude Code reads its config from"


def _claude_config_unknown_now() -> bool:
    return isinstance(claude_global_config(), ClaudeConfigUnknown)


def _eject_verify(plan: _EjectPlan) -> list[str]:
    """Pre-removal verify: re-read the host config, deep-compare to the payload.

    Returns the list of deviating paths (empty = verbatim restore). Runs
    after a write — the claude CLI re-serializes through its own schema and
    silently drops unknown fields (probed on 2.1.173), so a clean
    `add-json` exit does not prove the verbatim-restore contract held —
    AND on the skipped-write path, where the no-clobber identity match
    normalizes (dangerous env keys dropped, header names folded) and
    ignores host-only fields. Only a host entry deep-equal to
    the payload, compared as JSON values, may release the STM entry.

    Two outcomes are not mismatches and raise :class:`_HostConfigReadError`
    instead, because ``--accept-schema-loss`` accepts a mismatch: a host file
    that cannot be read or decoded (the read is strict), and an entry that is
    not there at all. Accepting either removed the STM entry with no host
    copy behind it (#1282).
    """
    assert plan.payload is not None
    actual = _host_existing_entry(plan.kind, plan.path, plan.name, strict=True)
    if actual is None:
        raise _HostConfigReadError(
            f"'{plan.name}' is not at the expected host location after the restore"
        )
    return _dict_diff_paths(plan.payload, actual)


@cli.command()
@click.argument("names", nargs=-1, required=True)
@click.option("--config", "config_path", default=None, show_default=str(_DEFAULT_CONFIG))
@click.option(
    "--to",
    "to_target",
    default=None,
    metavar="TARGET",
    help=(
        "Restore target for entries without a usable, writable origin "
        f"(including cursor-*): {_EJECT_TARGETS_HELP}. Entries with a writable recorded "
        "origin ignore this."
    ),
)
@click.option(
    "--keep",
    is_flag=True,
    help="Restore to the host but keep the STM entry (dual registration).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite a same-name host entry whose identity differs.",
)
@click.option(
    "--allow-argv-secrets",
    "allow_argv_secrets",
    is_flag=True,
    help=(
        "Permit `claude mcp add-json` shell-outs whose payload carries "
        "secret-classified values (argv is visible in the process list). "
        "The only override for the secret gate — --yes does not bypass it."
    ),
)
@click.option(
    "--accept-schema-loss",
    "accept_schema_loss",
    is_flag=True,
    help=(
        "Proceed with STM removal even when the restored host entry does not "
        "structurally match the original (the claude CLI strips fields it "
        "does not know). Default is to keep the STM entry and fail."
    ),
)
@click.option("--dry-run", "dry_run", is_flag=True, help="Print the plan; no writes.")
@click.option(
    "--yes",
    "-y",
    "assume_yes",
    is_flag=True,
    help="Skip the confirm prompt (scripts / CI / non-TTY callers).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON for scripting (requires --yes, or --dry-run).",
)
@with_config_write_lock(
    skip=lambda kwargs: bool(kwargs.get("dry_run")),
    json_envelope=True,
    keeps_proxy_config=lambda kwargs: (
        bool(kwargs.get("keep")) and kwargs.get("config_path") is not None
    ),
)
def eject(
    names: tuple[str, ...],
    config_path: str | None,
    to_target: str | None,
    keep: bool,
    force: bool,
    allow_argv_secrets: bool,
    accept_schema_loss: bool,
    dry_run: bool,
    assume_yes: bool,
    as_json: bool = False,
) -> None:
    """Restore imported upstream(s) to their host MCP client, then remove from STM.

    Reverse of ``mms add --import --prune``: writes the verbatim host entry
    captured at import time (``origin.original``) back to where it came
    from — or to a ``--to`` target, for an entry whose recorded origin is one
    nothing here writes — verifies the restore against the host config, and
    only then removes the STM entry. Any failure leaves the server registered in at
    least one place — worst case is dual registration, never disappearance.
    """
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    resolved, present = _examine_cli_config(path, json_action="eject" if as_json else None)
    if not present:
        click.echo(f"{_err('Error:')} config not found at {resolved}.", err=True)
        click.echo("  Run `mms init` first.", err=True)
        if as_json:
            _json_fail(
                "eject",
                "config_not_found",
                f"config not found at {resolved}",
                path=str(resolved),
            )
        sys.exit(1)

    data = _load(resolved, json_action="eject" if as_json else None)
    servers: dict[str, Any] = data.get("upstream_servers", {})
    missing = [n for n in names if n not in servers]
    if missing:
        click.echo(f"{_err('Error:')} not configured: {', '.join(missing)}.", err=True)
        if as_json:
            _json_fail(
                "eject",
                "not_configured",
                f"not configured: {', '.join(missing)}",
                names=missing,
            )
        sys.exit(1)

    to_spec = None
    if to_target is not None:
        # ``is not None``: an empty ``--to`` is a usage error, not an omission.
        try:
            to_spec = _parse_eject_to(to_target)
        except click.UsageError as exc:
            if not as_json:
                raise
            click.echo(f"{_err('Error:')} {_disp(exc.message)}", err=True)
            _json_fail("eject", "invalid_target", exc.message, exit_code=exc.exit_code)
    plans: list[_EjectPlan] = []
    for n in names:
        try:
            plan = _resolve_eject_plan(
                n,
                servers[n],
                to_spec,
                force=force,
                allow_argv_secrets=allow_argv_secrets,
                # --json never prompts; route the secret gate to its non-TTY
                # branch so the entry fails with the same wording either way.
                interactive=not as_json,
                proxy_config=resolved,
            )
        except RecursionError:
            # One catch for every walk resolution makes over the entry and
            # the live host config — the copy, normalization, identity, the
            # secret classifier and the trial encode — rather than a guard per
            # site (#1282). Nothing is written during resolution.
            plan = _EjectPlan(
                name=n,
                error=(
                    "the entry or its target configuration is nested too deeply to "
                    "prepare a restore (value withheld). This STM entry was not changed"
                ),
            )
        plans.append(plan)

    def _eject_json_payload(
        restored_names: list[str],
        failed_rows: list[tuple[_EjectPlan, str]],
    ) -> dict[str, Any]:
        # All keys always present (locked shape). ``plan`` mirrors the human
        # plan display; ``_EjectPlan.payload`` is never serialized — it is
        # the verbatim host entry and may carry secrets. ``failed[].hint``
        # embeds the payload the same way the stderr hint already does.
        return {
            "action": "eject",
            "ok": not failed_rows and not errors,
            "dry_run": dry_run,
            "keep": keep,
            "config_path": str(resolved),
            "plan": [
                {
                    "name": p.name,
                    "target": None if p.error else {"kind": p.kind, "path": p.path},
                    "write": None
                    if p.error
                    else (
                        "skip_write"
                        if p.skip_write
                        else ("overwrite" if p.overwrite else "restore")
                    ),
                    "verbatim": p.verbatim,
                    "warnings": list(p.warnings or []),
                    "pruned_duplicates": list(p.pruned_duplicates or []),
                    "error": p.error,
                }
                for p in plans
            ],
            "restored": restored_names,
            "removed_from_stm": [] if keep else restored_names,
            "failed": [
                {
                    "name": p.name,
                    "error": err,
                    "hint": _eject_failure_hint(p.name, p.kind, p.path, p.payload, resolved)
                    if p.payload is not None
                    else None,
                }
                for p, err in failed_rows
            ],
        }

    # Plan display — every entry, actionable or not, before any consent.
    # Suppressed in --json mode: the payload's ``plan`` rows carry it.
    if not as_json:
        click.echo(_hdr(f"Eject plan ({len(plans)} entr{'y' if len(plans) == 1 else 'ies'}):"))
        for plan in plans:
            if plan.error:
                # Escaped here rather than where the message is built: every
                # branch that sets ``error`` folds in a config value — a
                # name, an origin path, a ``kind`` and ``pruned_at`` read
                # back from the prune backup log (#755). The retry option is
                # refused instead, as ``_shell_join`` does: escaped, it is
                # another path.
                error = plan.error
                option = plan.retry_option
                if option is not None and any(_disp_escapes(ch) for ch in option):
                    error = error.replace(option, _HINT_UNRENDERABLE)
                click.echo(
                    f"  {_disp(plan.name)}: {_bad('cannot eject')} — {for_stdout(_disp(error))}"
                )
                continue
            spec = _SOURCE_BY_KIND[plan.kind]
            where = f"{spec.label}" + (f" [{_disp(plan.path)}]" if plan.path else "")
            action = (
                "already present — skip write"
                if plan.skip_write
                else ("overwrite" if plan.overwrite else "restore")
            )
            body = "verbatim original" if plan.verbatim else "reconstructed entry"
            click.echo(f"  {_disp(plan.name)}: {action} → {where}  ({body})")
            for w in plan.warnings or []:
                click.echo(f"    {_warn('warning:')} {_disp(w)}")
            if plan.pruned_duplicates:
                # Source labels are constants, except that a row recorded
                # under an unrecognized kind falls back to printing that
                # kind — a config value — verbatim.
                click.echo(
                    f"    {_warn('note:')} also pruned from "
                    f"{_disp(', '.join(plan.pruned_duplicates))} — "
                    "not restored here; originals remain in "
                    f"{_pruned_backup_path()} (restore manually if needed)"
                )

    errors = [p for p in plans if p.error]
    actionable = [p for p in plans if not p.error]

    if dry_run:
        if as_json:
            _echo_json(_eject_json_payload([], []))
            if errors:
                sys.exit(1)
            return
        click.echo("")
        click.echo(f"{_ok('Dry run:')} no writes performed.")
        if errors:
            sys.exit(1)
        return

    if not actionable:
        if as_json:
            _echo_json(_eject_json_payload([], []))
        sys.exit(1)

    if not keep:
        # The host writes come before the save that would refuse this path
        # (#1716). `--keep` writes no proxy config.
        _refuse_claude_config_path(resolved)

    if assume_yes:
        proceed = True
    elif as_json:
        # Never prompt in --json mode, even on a TTY — a formatting flag
        # must not authorize destructive writes (host sync precedent).
        _json_requires_yes("eject")
    elif _should_use_tui():
        click.echo("")
        verb = (
            "Restore to host(s) and keep in STM?"
            if keep
            else "Restore to host(s) and remove from STM?"
        )
        proceed = click.confirm(verb, default=False)
    else:
        click.echo(
            f"{_err('Error:')} no TTY; pass --yes to confirm (or --dry-run to preview).",
            err=True,
        )
        sys.exit(1)
    if not proceed:
        click.echo("Aborted. No changes made.")
        return

    if not keep:
        # The save comes after the host writes (#1887). A single entry is
        # either out of the text by then or nothing is saved; in a batch, one
        # whose restore fails stays in it.
        gone = {actionable[0].name} if len(actionable) == 1 else set()
        rest = {name: entry for name, entry in servers.items() if name not in gone}
        _config_text(resolved, {**data, "upstream_servers": rest})

    restored: list[_EjectPlan] = []
    failed: list[tuple[_EjectPlan, str]] = []
    config_changed = False
    for plan in actionable:
        assert plan.payload is not None
        try:
            # Planning refused a target that was the proxy config then; this
            # catches one that became it since (#1648). Before the skip-write
            # branch as well as the write (#1636): a
            # matching entry already in the proxy config would otherwise skip
            # the write, verify against that same file, and drop the upstream.
            # The file checked is the one the verify reads, for every kind —
            # Claude Code's global config included, whose write goes through
            # `claude mcp add-json`. Also before the secret prompt: a row that
            # is refused anyway must not ask for argv-exposure consent.
            alias = _eject_alias_error(plan.kind, plan.path, resolved)
            if alias is not None:
                failed.append((plan, alias + " — the STM entry is kept"))
                continue

            if plan.needs_secret_confirm:
                ok = click.confirm(
                    f"  '{_disp(plan.name)}': pass the secret value(s) above on `claude` argv "
                    "(visible in the process list while it runs)?",
                    default=False,
                )
                if not ok:
                    failed.append((plan, "secret gate declined"))
                    continue

            wrote = False
            if not plan.skip_write:
                ok, err = _eject_host_write(plan)
                if not ok:
                    failed.append((plan, err or "host write failed"))
                    continue
                wrote = True

            # Verify on BOTH paths — written and skipped. A same-identity host
            # entry is not necessarily structurally equal to the original:
            # identity normalizes (dangerous env keys dropped, header names
            # folded) and ignores host-only fields, so removing the STM entry on
            # identity alone could destroy the only complete copy.
            # The invariant: STM removal requires a host entry deep-equal to the
            # payload, or the operator's explicit --accept-schema-loss.
            try:
                mismatches = _eject_verify(plan)
            except _HostConfigReadError as exc:
                # Unverifiable is not a schema difference: keep the STM entry
                # even under --accept-schema-loss (#1282).
                failed.append(
                    (plan, f"cannot verify the host entry: {exc} — the STM entry is kept")
                )
                continue
            if mismatches:
                detail = ", ".join(mismatches)
                state = "restored host entry" if wrote else "existing host entry"
                if not accept_schema_loss:
                    failed.append(
                        (
                            plan,
                            f"{state} does not match the captured original "
                            f"({detail}) — the STM entry is kept (dual registration); "
                            "re-run with --accept-schema-loss to remove from STM anyway",
                        )
                    )
                    continue
                click.echo(
                    f"  {_warn('Warning:')} '{_disp(plan.name)}' {state} deviates from the "
                    f"original (schema loss accepted): {_disp(detail)}",
                    err=True,
                )
        except RecursionError:
            # Resolution already encoded this payload once, so reaching here
            # takes a deeper stack in a writer or the verify. The STM entry is
            # kept: its removal below needs a completed verify (#1282).
            failed.append(
                (
                    plan,
                    "the entry or its target configuration is nested too deeply to "
                    "restore — the STM entry is kept",
                )
            )
            continue

        if not keep:
            del servers[plan.name]
            config_changed = True
        restored.append(plan)

    if config_changed:
        _save(resolved, data)

    if restored and not as_json:
        click.echo("")
        if keep:
            click.echo(f"{_ok('Restored to host (kept in STM):')}")
        else:
            click.echo(f"{_ok('Restored to host and removed from STM:')}")
        for plan in restored:
            spec = _SOURCE_BY_KIND[plan.kind]
            click.echo(f"  {_disp(plan.name)} — {spec.label}")
        if keep:
            click.echo(
                f"{_warn('Note:')} entries are now dual-registered (direct + via STM). "
                "Run `mms prune NAME` to collapse back to STM-only routing."
            )

    if failed:
        if not as_json:
            click.echo("")
        click.echo(f"{_warn('Warning:')} could not eject {len(failed)} entr(ies):", err=True)
        for plan, err in failed:
            # Distinct from the ``plan.error`` line above: these come from
            # the host write — the claude CLI's stderr, or an OS error
            # naming the target file.
            click.echo(f"  {_disp(plan.name)}: {_disp(err)}", err=True)
        click.echo("", err=True)
        click.echo("Restore manually (entry remains in STM):", err=True)
        click.echo(
            "  (a failing `claude mcp add-json` may also mean the installed claude "
            "CLI predates json/http support — probed working on 2.1.173)",
            err=True,
        )
        for plan, _err_msg in failed:
            if plan.payload is not None:
                step = _eject_failure_hint(plan.name, plan.kind, plan.path, plan.payload, resolved)
                click.echo(f"  {for_stderr(step)}", err=True)

    if config_changed and not servers:
        # In --json mode the note goes to stderr so stdout stays pure JSON.
        click.echo("", err=as_json)
        click.echo(
            f"{_warn('Note:')} no upstream servers remain. To also remove STM's own "
            "client registration, run: claude mcp remove memtomem-stm",
            err=as_json,
        )

    if as_json:
        _echo_json(_eject_json_payload([p.name for p in restored], failed))

    if failed or errors:
        sys.exit(1)


# ── health command ──────────────────────────────────────────────────────


def _raw_description_override(entry: Any) -> str | None:
    """Read ``description_override`` out of an unvalidated tool-override entry.

    The probe runs against the raw config dict, which may not satisfy the
    schema, so anything but a string is read as no override at all.
    """
    if not isinstance(entry, dict):
        return None
    value = entry.get("description_override")
    return value if isinstance(value, str) else None


_PROBE_STDERR_LINES = 20
_PROBE_STDERR_LINE_CHARS = 500
_PROBE_STDERR_MAX_BYTES = 1 << 20


def _probe_stderr_tail(errlog: IO[bytes], cfg: dict[str, Any]) -> tuple[str, ...]:
    """The last lines of *errlog*, scrubbed like a probe error.

    Unlike that error this is the upstream's own text, so only the values STM
    configured for it can be recognized, and only where it repeats them whole.
    The text is scrubbed before anything is cut from it: part of a secret would
    not be recognized.
    """
    errlog.seek(0)
    data = errlog.read(_PROBE_STDERR_MAX_BYTES + 1)
    if len(data) > _PROBE_STDERR_MAX_BYTES:
        return (f"(more than {_PROBE_STDERR_MAX_BYTES} bytes on stderr; not shown)",)
    text = _sanitize_probe_error(data.decode("utf-8", "replace"), cfg)
    lines = [line.strip()[:_PROBE_STDERR_LINE_CHARS] for line in text.splitlines() if line.strip()]
    return tuple(lines[-_PROBE_STDERR_LINES:])


async def _probe_one(cfg: dict[str, Any], timeout: float) -> StagedProbeResult:
    """:func:`_probe_upstream` with a stdio upstream's stderr kept off the terminal.

    A server's banner would otherwise land in the middle of the caller's
    report. A failed probe returns the end of it, which often names the cause.
    """
    if str(cfg.get("transport", "stdio")) != "stdio":
        return await _probe_upstream(cfg, timeout, None)
    with tempfile.TemporaryFile() as errlog:
        result = await _probe_upstream(cfg, timeout, errlog)
        if result.connected:
            return result
        return replace(result, stderr_tail=_probe_stderr_tail(errlog, cfg))


async def _probe_upstream(
    cfg: dict[str, Any], timeout: float, errlog: IO[bytes] | None
) -> StagedProbeResult:
    """Probe a single upstream server: connect, initialize, list tools.

    *timeout* is an **end-to-end** budget shared across transport connect +
    ``initialize()`` + ``list_tools()`` — each phase gets ``deadline - now``
    so a stall in any phase can't push the probe past the
    ``mms health --timeout`` / ``mms add --validate --timeout`` ceiling.
    Mirrors ``_probe_ltm_mcp_server``'s deadline pattern; previously only
    ``initialize()`` was bounded, so a network upstream hanging on TCP
    connect (or any upstream stalling on ``tools/list``) blocked the probe
    indefinitely and the timeout classification never fired.

    Returns a ``StagedProbeResult`` instead of raising: the exception has
    already unwound the stage ladder by the time a caller could catch it,
    so classifying here is the only way to preserve *which* phase failed.
    Failure causes are sanitized against the server's configured
    ``env``/``headers`` values (and URL credentials) before being stored —
    ``health``/``doctor`` render ``error`` verbatim.
    """
    import httpx2
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from memtomem_stm.utils.mcp_transport import streamable_http_transport
    from memtomem_stm.utils.tool_listing import list_all_tools

    deadline = asyncio.get_running_loop().time() + timeout

    def remaining() -> float:
        # The operation-phase ``wait_for`` calls treat <=0 as "fire
        # immediately"; clamp to a tiny positive so we always raise
        # ``TimeoutError`` rather than returning a bogus result on an
        # exhausted budget.
        return max(1e-3, deadline - asyncio.get_running_loop().time())

    from memtomem_stm.proxy.tool_metadata import advertised_source_text, distill_schema

    transport = str(cfg.get("transport", "stdio"))
    stage = ProbeStage.CONFIGURED
    tools = 0
    nonconforming_tools = 0
    overflowing: tuple[str, ...] = ()
    description_chars: tuple[tuple[str, int], ...] = ()
    schema_description_tools: tuple[str, ...] = ()
    try:
        if transport == "stdio":
            ctx = stdio_client(
                StdioServerParameters(
                    command=cfg.get("command", ""),
                    args=cfg.get("args", []),
                    env=cfg.get("env"),
                    cwd=cfg.get("cwd"),
                ),
                # Only its descriptor is used (see ``_ltm_mcp_status``).
                errlog=cast(TextIO, errlog),
            )
        elif transport == "sse":
            sdk_timeout = remaining()
            ctx = sse_client(
                cfg.get("url", ""),
                headers=cfg.get("headers"),
                timeout=sdk_timeout,
                sse_read_timeout=sdk_timeout,
            )
        else:
            sdk_timeout = remaining()
            # ``Timeout(sdk_timeout)`` sets connect/write/pool, and the
            # explicit ``read=`` keeps the probe's single deadline on every
            # leg — the 1.x call passed ``timeout`` and ``sse_read_timeout``
            # the same way.
            ctx = streamable_http_transport(
                cfg.get("url", ""),
                headers=cfg.get("headers"),
                timeout=httpx2.Timeout(sdk_timeout, read=sdk_timeout),
            )

        async with AsyncExitStack() as stack:
            # ``wait_for(context.__aenter__())`` runs the enter in a child task
            # on Python 3.12, then this task exits it — invalid for AnyIO's
            # task-affine cancel scopes. ``timeout_at`` keeps both lifecycle
            # operations in this probe task while preserving the deadline.
            async with asyncio.timeout_at(deadline):
                streams = await stack.enter_async_context(ctx)
            stage = ProbeStage.TRANSPORT_CONNECTED
            async with ClientSession(streams[0], streams[1]) as session:
                await asyncio.wait_for(session.initialize(), timeout=remaining())
                stage = ProbeStage.MCP_INITIALIZED
                listing = await asyncio.wait_for(
                    list_all_tools(
                        session, server=_disp(str(cfg.get("prefix", ""))), deadline=deadline
                    ),
                    timeout=remaining(),
                )
                prefix = cfg.get("prefix", "")
                # The proxy's ingest rule (#1090): a tool named outside the MCP
                # grammar is counted and dropped before any per-tool field
                # below can carry its name into a report.
                listed, nonconforming_tools = tool_name_budget.conforming_tools(listing.tools)
                tools = len(listed)
                overflowing = tuple(
                    t.name for t in listed if tool_name_budget.overflows(prefix, t.name)
                )
                # Same shape as the name-overflow line above: an advertisement
                # rule applied here, where the text exists, so nothing
                # downstream has to mirror it (#1015). The config is the raw
                # per-server dict and may be schema-invalid, so an override is
                # read only when it is actually a string.
                raw_overrides = cfg.get("tool_overrides")
                overrides = raw_overrides if isinstance(raw_overrides, dict) else {}
                description_chars = tuple(
                    (
                        t.name,
                        len(
                            advertised_source_text(
                                getattr(t, "description", None),
                                _raw_description_override(overrides.get(t.name)),
                                f"{prefix}__{t.name}",
                            )
                        ),
                    )
                    for t in listed
                )
                schema_description_tools = tuple(
                    t.name
                    for t in listed
                    if distill_schema(getattr(t, "input_schema", None) or {}, True)
                    != (getattr(t, "input_schema", None) or {})
                )
                # Only now is discovery genuinely complete. Setting the stage
                # after processing the result (not right after list_tools)
                # keeps a malformed-result failure classified as an
                # MCP_INITIALIZED failure instead of being swallowed by the
                # post-discovery teardown-noise path below.
                stage = ProbeStage.TOOLS_DISCOVERED
    except Exception as exc:
        # A failure raised *after* discovery completed is teardown noise —
        # anyio transports commonly re-raise a background-task error from the
        # context ``__aexit__``. The probe already got the tool list, so it
        # succeeded; reporting DISCONNECTED "failed after tools discovered"
        # would be wrong. Return the success result and drop the cleanup
        # error (it's not actionable for a connectivity probe).
        if stage is ProbeStage.TOOLS_DISCOVERED:
            return StagedProbeResult(
                stage=stage,
                transport=transport,
                tools=tools,
                nonconforming_tools=nonconforming_tools,
                overflowing=overflowing,
                description_chars=description_chars,
                schema_description_tools=schema_description_tools,
            )
        # ``asyncio.wait_for`` raises ``TimeoutError`` directly, but anyio's
        # TaskGroup (wrapped by the SDK transports) re-raises failures as
        # ``ExceptionGroup`` leaves — dispatch on the root cause so
        # ``--timeout N`` always renders as ``timeout (Ns)`` rather than a
        # wrapper type name.
        root = _root_cause_exc(exc)
        if isinstance(root, TimeoutError):
            error = f"timeout ({timeout}s)"
        else:
            error = _sanitize_probe_error(_probe_failure_message(root, stage), cfg)
        return StagedProbeResult(stage=stage, transport=transport, error=error)
    return StagedProbeResult(
        stage=stage,
        transport=transport,
        tools=tools,
        nonconforming_tools=nonconforming_tools,
        overflowing=overflowing,
        description_chars=description_chars,
        schema_description_tools=schema_description_tools,
    )


def _hidden_ltm_args(args: list[str]) -> list[str]:
    """The LTM ``args`` as ``health``/``doctor`` report them: one mask each.

    Launch arguments routinely carry tokens (``--api-key …``), and these
    reports are pasted into issues and CI logs. The list keeps its length so
    scripts can still tell whether args are configured (#1077).
    """
    return [REDACTED_DISPLAY] * len(args)


def _ltm_command_display(command: str, args: list[str]) -> str:
    """The LTM launch command for display, with its arguments hidden."""
    return f"{command} [args hidden]" if args else command


def _text_parts_from_tool_result(result: Any) -> list[str]:
    return [
        str(getattr(content, "text", "") or "")
        for content in getattr(result, "content", [])
        if getattr(content, "type", None) == "text"
    ]


# The versions Core reports: its distribution version from package metadata. A
# supported subset of PEP 440 (no epoch, at most four release components) that
# covers every memtomem release; a ``+local`` label is matched but not kept,
# since it is free text (a VCS hash, or anything a build chose) (#1082).
_CORE_VERSION_RE = re.compile(
    r"([0-9]{1,4}(?:\.[0-9]{1,4}){0,3}(?:(?:a|b|rc)[0-9]{1,4})?(?:\.post[0-9]{1,4})?"
    r"(?:\.dev[0-9]{1,6})?)"
    r"(?:\+[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)?"
)


def _core_version(value: Any) -> str | None:
    """The public part of a version Core reported, or ``None`` when *value* is
    not one: the report shows a version number, never a string Core chose."""
    if not isinstance(value, str):
        return None
    match = _CORE_VERSION_RE.fullmatch(value)
    return match.group(1) if match else None


def _ltm_metadata_from_tool_result(result: Any) -> dict[str, Any]:
    from memtomem_stm.surfacing.rrf_profile import is_schema_one

    text_parts = _text_parts_from_tool_result(result)
    if not text_parts:
        return {"version": None, "runtime_profile": None}
    try:
        data = json.loads(text_parts[0])
    except json.JSONDecodeError:
        return {"version": None, "runtime_profile": None}
    if not isinstance(data, dict):
        return {"version": None, "runtime_profile": None}
    profile = data.get("runtime_profile")
    if not is_schema_one(profile):
        profile = None
    caps = data.get("capabilities")
    formats = caps.get("search_formats") if isinstance(caps, dict) else None
    return {
        "version": _core_version(data.get("version")),
        # Raw: the diagnostics judge it as sent. ``_surfacing_bootstrap_status``
        # replaces it with its projection before anything is rendered.
        "runtime_profile": profile,
        "effective_result_format": (
            "structured" if isinstance(formats, list) and "structured" in formats else "compact"
        ),
    }


async def _probe_ltm_mcp_server(
    transport: str,
    command: str,
    args: list[str],
    url: str,
    headers: dict[str, str] | None,
    timeout: float,
    errlog: TextIO,
) -> dict[str, Any]:
    """Probe the configured LTM MCP server without starting the proxy.

    *timeout* is an **end-to-end** budget shared across initialize +
    list_tools + the optional ``mem_do(action="version")`` probe — each
    ``wait_for`` gets ``deadline - now`` so a stall in any phase can't push
    the probe past the ``mms health --timeout`` ceiling. If the budget is
    already exhausted when the version probe would run, it's skipped (the
    version string is best-effort UX, not a correctness signal).

    Verifies that ``mem_search`` (the only tool the surfacing adapter strictly
    requires — see ``surfacing/mcp_client.py:423``) is advertised by the
    server before declaring ``connected``. A process that handshakes as MCP
    but doesn't expose ``mem_search`` would later silently fail every
    surfacing call; flagging it here is the diagnostic operators want from
    ``mms health``. The ``mem_do(action="version")`` probe stays best-effort
    and only runs when ``mem_do`` is advertised — older servers that don't
    recognize ``action=version`` should not poison the result.

    Child stderr is routed to *errlog* so server banner / log lines don't
    bleed into the ``mms health`` text/JSON output (caller passes an
    fd-backed sink — ``stdio_client`` forwards this to
    ``create_subprocess_exec(stderr=...)``, which requires ``fileno``).
    """
    import httpx2
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from memtomem_stm.utils.mcp_transport import streamable_http_transport
    from memtomem_stm.utils.tool_listing import list_all_tools

    deadline = asyncio.get_running_loop().time() + timeout

    def remaining() -> float:
        # ``asyncio.wait_for`` treats <=0 as "fire immediately"; clamp to a
        # tiny positive so we always raise ``TimeoutError`` rather than
        # returning a bogus result on a zero-budget call.
        return max(1e-3, deadline - asyncio.get_running_loop().time())

    sdk_timeout = remaining()
    if transport == "sse":
        ctx = sse_client(
            url,
            headers=headers,
            timeout=sdk_timeout,
            sse_read_timeout=sdk_timeout,
        )
    elif transport == "streamable_http":
        # Same mapping as ``_probe_one``: one probe deadline on every leg.
        ctx = streamable_http_transport(
            url,
            headers=headers,
            timeout=httpx2.Timeout(sdk_timeout, read=sdk_timeout),
        )
    else:
        params = StdioServerParameters(command=command, args=args)
        ctx = stdio_client(params, errlog=errlog)

    async with AsyncExitStack() as stack:
        # Keep transport enter/exit in this task.  On Python 3.12,
        # ``wait_for(context.__aenter__())`` would enter in a child task and
        # make this stack's later exit violate AnyIO cancel-scope affinity.
        async with asyncio.timeout_at(deadline):
            streams = await stack.enter_async_context(ctx)
        async with ClientSession(streams[0], streams[1]) as session:
            await asyncio.wait_for(session.initialize(), timeout=remaining())
            ltm_listing = await asyncio.wait_for(
                list_all_tools(session, server="LTM", deadline=deadline), timeout=remaining()
            )
            tool_names = {t.name for t in ltm_listing.tools}
            if "mem_search" not in tool_names and not ltm_listing.complete:
                return {
                    "connected": False,
                    "version": None,
                    "error": (
                        "server initialized but its tool listing could not be read to "
                        "the end, and 'mem_search' was not in the part that was read"
                    ),
                }
            if "mem_search" not in tool_names:
                return {
                    "connected": False,
                    "version": None,
                    "error": (
                        "server initialized but does not expose 'mem_search' "
                        "(surfacing adapter calls this tool — config likely "
                        "points at a non-memtomem MCP server)"
                    ),
                }
            version: str | None = None
            runtime_profile: dict[str, Any] | None = None
            effective_result_format: str | None = None
            # ``mem_search`` connectivity is already proven — don't burn what
            # remains of the budget on the optional version probe if it'd
            # push us past the deadline. The threshold is small enough to
            # let a typical sub-second ``mem_do`` round-trip through but
            # large enough to avoid spawning a ``wait_for`` we know will
            # immediately raise.
            budget_left = deadline - asyncio.get_running_loop().time()
            if "mem_do" in tool_names and budget_left > 0.05:
                try:
                    result = await asyncio.wait_for(
                        session.call_tool("mem_do", {"action": "version"}),
                        timeout=remaining(),
                    )
                    metadata = _ltm_metadata_from_tool_result(result)
                    version = metadata["version"]
                    runtime_profile = metadata["runtime_profile"]
                    effective_result_format = metadata.get("effective_result_format")
                except Exception:
                    logger.debug(
                        "LTM mem_do(version) probe failed or timed out within "
                        "the shared budget; treating as unsupported.",
                        exc_info=True,
                    )
            return {
                "connected": True,
                "version": version,
                "runtime_profile": runtime_profile,
                "effective_result_format": effective_result_format,
                "error": None,
            }


def _missing_ltm_command(surfacing: Any) -> str | None:
    """``<command> not on PATH`` when the stdio LTM command cannot be found here.

    ``None`` when it can, when none is configured, and on a network transport.
    A running daemon may have been started with another PATH, so callers use
    this to explain an LTM that is not answering, never to overrule one that is.
    """
    command = str(getattr(surfacing, "ltm_mcp_command", "") or "")
    transport = str(getattr(surfacing, "ltm_mcp_transport", "stdio") or "stdio")
    if transport != "stdio" or not command or shutil.which(command) is not None:
        return None
    return f"{command} not on PATH"


def _ltm_mcp_status(surfacing: Any, timeout: float) -> dict[str, Any]:
    """Probe the configured LTM MCP server for ``mms health``.

    *timeout* is the per-server bound from ``mms health --timeout``; the LTM
    probe must honor it so a stalled LTM command can't push the health
    diagnostic past the user-requested ceiling. ``surfacing.timeout_seconds``
    (the runtime-call timeout) is not used here — it's a different SLA.
    """
    transport = str(getattr(surfacing, "ltm_mcp_transport", "stdio") or "stdio")
    command = str(getattr(surfacing, "ltm_mcp_command", "") or "")
    args = [str(arg) for arg in (getattr(surfacing, "ltm_mcp_args", []) or [])]
    url = str(getattr(surfacing, "ltm_mcp_url", "") or "")
    headers = getattr(surfacing, "ltm_mcp_headers", None)
    if not isinstance(headers, dict):
        headers = None
    # ``status`` is the operator-facing payload (text lines AND ``--json``
    # dump), so the URL fields are userinfo-redacted and the args are hidden;
    # only the local ``url`` and ``args`` stay raw for the probe below.
    display = (
        _ltm_command_display(command, args)
        if transport == "stdio" and command
        else _diagnostic_url(url) or "(empty url)"
    )
    status: dict[str, Any] = {
        "route": "direct",
        "transport": transport,
        "command": command,
        "args": _hidden_ltm_args(args),
        "url": _diagnostic_url(url),
        "display": display,
        "connected": None,
        "version": None,
        "runtime_profile": None,
        "error": None,
    }

    if not getattr(surfacing, "enabled", False):
        status["skipped"] = "surfacing_disabled"
        return status
    if transport != "stdio" and not url:
        status["connected"] = False
        status["error"] = "ltm_mcp_url is required for network LTM transport"
        return status
    if transport == "stdio" and not command:
        status["connected"] = False
        status["error"] = "ltm_mcp_command is empty"
        return status
    missing = _missing_ltm_command(surfacing)
    if missing is not None:
        status["connected"] = False
        status["error"] = missing
        return status

    probe_timeout = max(0.1, float(timeout))
    try:
        # ``stdio_client`` forwards *errlog* directly to
        # ``asyncio.create_subprocess_exec(stderr=...)``, which requires a real
        # file descriptor — ``io.StringIO`` lacks ``fileno`` and would crash
        # here. ``os.devnull`` gives us a fd-backed sink so server banners
        # and MCP-SDK stderr can't bleed into ``mms health`` output.
        with open(os.devnull, "w") as errnull, _silenced_mcp_sdk_logs():
            probe = asyncio.run(
                _probe_ltm_mcp_server(
                    transport,
                    command,
                    args,
                    url,
                    headers,
                    probe_timeout,
                    errnull,
                )
            )
    except Exception as exc:
        # ``asyncio.wait_for`` inside the probe raises ``TimeoutError``, but
        # anyio's ``TaskGroup`` (wrapped by ``stdio_client``) re-raises it
        # as an ``ExceptionGroup`` leaf — a bare ``except TimeoutError``
        # would miss the wrapped case. Walk to the root cause and dispatch
        # on the leaf type instead so ``--timeout N`` always renders as
        # ``timeout (Ns)`` rather than a ``TimeoutError`` type name.
        root = _root_cause_exc(exc)
        status["connected"] = False
        if isinstance(root, TimeoutError):
            status["error"] = f"{display}: timeout ({probe_timeout:g}s)"
        else:
            # Same scrub as an upstream probe error: a reply that fails
            # validation is rendered with keys the LTM server wrote, and the
            # launch args are hidden everywhere else in the status.
            message = _sanitize_probe_error(
                _probe_failure_message(root, None),
                {"url": url, "headers": headers, "args": args},
            )
            status["error"] = f"{display}: {message}"
    else:
        status.update(probe)
    return status


_LTM_MEASURE_SAMPLES = 5
_LTM_MEASURE_MAX_TIMEOUT_SECONDS = 30.0


async def _measure_warm_daemon_ltm(
    config: Any, *, initial_state: str, timeout: float
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run an explicitly requested, content-discarding warm-LTM measurement.

    A cold daemon gets one uncounted priming search.  Five unique synthetic
    searches then exercise the real daemon admission + LTM path.  The server
    owns the numeric rolling telemetry; this helper returns only run counters
    and a refreshed ping snapshot.  It never starts a missing daemon and never
    writes configuration or LTM content.
    """
    from memtomem_stm.daemon import client as daemon_client
    from memtomem_stm.daemon.protocol import OP_LTM_SEARCH

    surfacing = config.surfacing
    sample_timeout = min(
        _LTM_MEASURE_MAX_TIMEOUT_SECONDS,
        max(10.0, float(timeout), 2.0 * float(surfacing.timeout_seconds)),
    )
    payload_base: dict[str, Any] = {
        "top_k": int(surfacing.max_results),
        "namespace": surfacing.default_namespace,
        "context_window": int(surfacing.context_window_size),
    }

    async def one(label: str) -> tuple[str, dict[str, Any] | None]:
        payload = dict(payload_base)
        # Unique, synthetic text avoids a result-cache hit without exposing any
        # operator data.  Search is read-only and returned content is discarded.
        payload["query"] = f"memtomem stm latency probe {label} {asyncio.get_running_loop().time()}"
        return await daemon_client.ltm_request(
            config, OP_LTM_SEARCH, payload, timeout=sample_timeout
        )

    primed = initial_state != "warm"
    if primed:
        await one("prime")

    completed = 0
    timed_out = 0
    errors = 0
    attempted = 0
    for index in range(_LTM_MEASURE_SAMPLES):
        attempted += 1
        state, response = await one(f"sample-{index}")
        if state == "ok" and isinstance(response, dict):
            if response.get("status") == "expired":
                timed_out += 1
            elif response.get("ok") is True and response.get("outcome") in (
                "ok",
                "empty_results",
            ):
                completed += 1
            else:
                errors += 1
        elif state == "unavailable":
            timed_out += 1
        else:
            errors += 1
        if timed_out >= 2:
            break

    refreshed = await daemon_client.ping(config, timeout=max(2.0, min(sample_timeout, 5.0)))
    return (
        {
            "requested_samples": _LTM_MEASURE_SAMPLES,
            "attempted_samples": attempted,
            "completed_samples": completed,
            "timeout_samples": timed_out,
            "error_samples": errors,
            "primed": primed,
            "sample_timeout_seconds": sample_timeout,
        },
        refreshed,
    )


_KNOWN_LTM_STATES = frozenset({"warm", "warming", "down", "cold"})


def _known_ltm_state(value: object) -> str:
    """The daemon's reported LTM state, or ``unknown`` outside the known set.

    The value is printed in the report and its error text, so only the states
    the daemon defines pass through (#1079).
    """
    return value if isinstance(value, str) and value in _KNOWN_LTM_STATES else "unknown"


# Fixed text, not the exception's message: that one quotes ``data_dir`` and
# the OS error, which stay out of this report (#1079). ``mms daemon status`` is
# where the key file is named. On POSIX the command may carry the operator's
# own ``--config`` path (#1504).
def _discovery_key_error(*, hook_command: bool = False, config_file: Path | None = None) -> str:
    run = _run_daemon_command("status", hook_command=hook_command, config_file=config_file)
    return (
        "the daemon discovery key (stm-discovery.key under data_dir) cannot be used "
        f"(LocalKeyError); {run}"
    )


_HOOK_COMMAND_OPTION = "--hook-command claude"
# Windows advice names the variable, never the path (#1504).
_WIN_SET_CONFIG_PATH = f"set {_CONFIG_PATH_ENV} to the file given to --config"


def _daemon_command(sub: str, *, hook_command: bool, config_file: Path | None = None) -> str:
    """``mms daemon <sub>``, naming the build of the daemon doctor looked under.

    *hook_command* is set when doctor built the hook's configuration from the
    one STM hook command it read (route the hook's, view ``found``): that
    option builds as the command does (#1515), and the bare command, from the
    shell's environment alone, can address another daemon.

    *config_file* is set on the standalone route when ``--config`` was given
    (#1504): ``mms daemon`` has no such option, so the file goes in the
    variable it builds from. Windows gets prose without the path: cmd.exe and
    PowerShell share neither a one-line assignment nor quoting rules, and the
    operator has just typed it. The two are never both set.

    On POSIX the file goes through ``env`` under every spelling of the variable
    doctor's environment holds (#1566): settings folds case, and which of two
    case-equivalent names wins follows the shell's environment order, so each
    one gets the file. ``env`` rather than a shell assignment, which a readonly
    variable defeats while still running the command. A path that cannot be
    displayed safely is withheld; the line then says what to run in words.
    """
    command = f"mms daemon {sub}"
    if hook_command:
        return f"{command} {_HOOK_COMMAND_OPTION}"
    if config_file is None:
        return command
    if sys.platform == "win32":
        return f"{_WIN_SET_CONFIG_PATH}, then run {command}"
    names = _config_path_spellings()
    value = _shell_join([str(config_file)])
    if value == _HINT_UNRENDERABLE:
        return f"# {_config_path_by_hand(names, command)}"
    command = "env " + " ".join(f"{name}={value}" for name in names) + f" {command}"
    note_command(command, _HINT_UNRENDERABLE)
    return command


def _config_path_spellings(environ: Mapping[str, str] | None = None) -> list[str]:
    """Every name settings reads as ``MEMTOMEM_STM_PROXY__CONFIG_PATH``, canonical last.

    Settings matches environment names by ``str.lower()``. A name that folds onto
    this ASCII one is itself ASCII letters and ``_``, so it is safe to display;
    ``isascii`` keeps that true whatever the folding table does.
    """
    env = os.environ if environ is None else environ
    folded = _CONFIG_PATH_ENV.lower()
    shadows = sorted(
        name
        for name in env
        if name != _CONFIG_PATH_ENV and name.isascii() and name.lower() == folded
    )
    return [*shadows, _CONFIG_PATH_ENV]


def _config_path_by_hand(names: list[str], command: str) -> str:
    """What to run when the ``--config`` path cannot be shown (#1566).

    Words only — no backtick, ``<``, parenthesis or other shell syntax: with
    ``INTERACTIVE_COMMENTS`` off (zsh's interactive default) a pasted ``#`` line
    is parsed as a command, and a placeholder such as ``<file>`` truncates files.
    """
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return f"run {command} with env, setting {listed} to the file given to --config"


def _run_daemon_command(sub: str, *, hook_command: bool, config_file: Path | None = None) -> str:
    """:func:`_daemon_command` inside a sentence: ``run `…```.

    The Windows variable stays outside the backticks, and the line for a path
    that cannot be shown loses the leading ``#`` that marks it as prose on its own.
    """
    command = _daemon_command(sub, hook_command=hook_command, config_file=config_file)
    if config_file is not None:
        if sys.platform == "win32":
            return f"{_WIN_SET_CONFIG_PATH}, then run `mms daemon {sub}`"
        if command.startswith("# "):
            return command.removeprefix("# ")
    return f"run `{command}`"


def _measure_rerun(config_file: Path) -> str:
    """Ask for a second measurement instead of naming a daemon command (#1504).

    With no daemon route yet, doctor offers two settings that lead to different
    daemons; the rerun's own rows name the command for the one chosen.
    """
    same_config = "then rerun mms doctor --measure-ltm with the same --config"
    if sys.platform == "win32":
        return same_config
    command = _shell_join(["mms", "doctor", "--measure-ltm", "--config", str(config_file)])
    return same_config if command == _HINT_UNRENDERABLE else f"then rerun `{command}`"


def _route_choice_tail(config_file: Path | None) -> str:
    """How advice offering both daemon routes ends (#1504, #1565).

    No single ``mms daemon start`` starts both alternatives' daemons (the
    hook's carries ``--hook-command claude`` when doctor reads one, #1515), so
    the advice asks for a rerun, whose rows name the command for the route the
    operator chose — and anything a removed ``null`` block brought back.
    """
    if config_file is None:
        return "then rerun `mms doctor --measure-ltm`"
    return _measure_rerun(config_file)


def _joined(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _use_daemon_advice(block: str, environ: Mapping[str, str] | None = None) -> str:
    """Advice naming every variable in doctor's environment that sets
    ``<block>.use_daemon``, and a ``null`` block that hides them (#1565).

    Which spelling wins depends on environment order and on the payload's
    shape (a payload naming the key twice outranks a flat variable), so the
    advice does not pick one: with all of them true and nothing hiding them,
    the field is true. The block's spellings are read together through the
    settings source, the way it reads them. Names only, never values or
    payload keys. A payload is named for its key only when it is the
    spelling settings keeps; a ``null`` that settings keeps names every
    spelling for removal, since another would take over.
    """
    from pydantic_settings import SettingsError

    from memtomem_stm.proxy.config import env_settings_data

    env = os.environ if environ is None else environ
    bare = f"memtomem_stm_{block}"
    flats = [name for name in env if name.lower() == f"{bare}__use_daemon"]
    bares = [name for name in env if name.lower() == bare]
    hidden = sets = False
    if bares:
        try:
            data: dict[str, Any] | None = env_settings_data({name: env[name] for name in bares})
        except (SettingsError, ValueError):
            # Undecodable: that configuration does not build, so doctor's
            # route rows report it, not this advice.
            data = None
        if data is not None:
            hidden = block not in data
            value = data.get(block)
            sets = isinstance(value, dict) and "use_daemon" in value
    targets = flats or [f"{bare.upper()}__USE_DAEMON"]
    if sets:
        # Settings keeps the last spelling's value, and matches the payload's
        # keys case-insensitively (a later ``USE_DAEMON`` outranks
        # ``use_daemon``).
        targets = [*targets, f"every spelling of the use_daemon key in {bares[-1]}"]
    advice = f"set {block}.use_daemon to true in {_joined(targets)}"
    if hidden:
        # With several spellings only the kept value is known to be null.
        why = (
            f"its null hides every {bare.upper()}__* variable; removing it applies them"
            if len(bares) == 1
            else f"together they resolve to null, which hides every {bare.upper()}__* "
            "variable; removing them all applies those variables"
        )
        advice = f"remove {_joined(bares)} from the environment ({why}), then {advice}"
    return advice


def _names_hook_command(surfacing_status: Mapping[str, Any]) -> bool:
    """Whether doctor's daemon advice should carry ``--hook-command claude``.

    Read from the ``hook_view`` summary the bootstrap records before its probe,
    so every row agrees with the probe's own error text; the advice inputs are
    best-effort and may be missing when the probe ran.
    """
    view = surfacing_status.get("hook_view")
    return (
        isinstance(view, dict) and view.get("state") == "found" and view.get("hook_route") is True
    )


_DISCOVERY_KEY_ERROR = _discovery_key_error()

# How doctor's ``ltm server`` WARN ends. The first is for every cause but one;
# the second for a daemon route whose daemon did not answer this probe.
_LTM_FEATURES_DISABLED = (
    "only LTM-dependent features (memory surfacing) are disabled; the proxy core is unaffected"
)
_LTM_DAEMON_NOT_REACHED = (
    "doctor reached no daemon for the settings it resolved during this probe, which alone does "
    "not show that memory surfacing is off: by default a hook asks for a daemon to be started "
    "when it finds none, and a hook or client started with other MEMTOMEM_STM_* settings may "
    "use a different daemon, which the next-step command can show when it shares this data "
    "directory; the proxy core is unaffected"
)


def _ltm_daemon_status(
    config: Any,
    timeout: float,
    *,
    measure_ltm: bool = False,
    hook_command: bool = False,
    config_file: Path | None = None,
) -> dict[str, Any]:
    """Shared-daemon readiness and telemetry; active only with ``measure_ltm``.

    An unusable discovery key reads as an unreachable daemon with its own
    error text, wherever in the probe or the measurement it surfaces, and
    ``discovery_key_unusable`` set: doctor's ``ltm measurement`` row keys on
    that field, not the text, so it does not advise ``mms daemon start``,
    which exits on the same key. The texts that name a daemon command name it as
    :func:`_daemon_command` does.
    """
    from memtomem_stm.utils.local_key import LocalKeyError

    try:
        return _ltm_daemon_probe(
            config,
            timeout,
            measure_ltm=measure_ltm,
            hook_command=hook_command,
            config_file=config_file,
        )
    except LocalKeyError:
        status = _ltm_daemon_status_base(config)
        status["error"] = _discovery_key_error(hook_command=hook_command, config_file=config_file)
        status["discovery_key_unusable"] = True
        return status


def _ltm_daemon_status_base(config: Any) -> dict[str, Any]:
    surfacing = config.surfacing
    return {
        "route": "daemon",
        "transport": surfacing.ltm_mcp_transport,
        "command": surfacing.ltm_mcp_command,
        "args": _hidden_ltm_args(surfacing.ltm_mcp_args),
        "url": _diagnostic_url(surfacing.ltm_mcp_url),
        "display": "mms daemon",
        "connected": False,
        "version": None,
        "runtime_profile": None,
        "error": None,
        "daemon_reachable": False,
        "discovery_key_unusable": False,
        "ltm_command_missing": False,
        "ltm_state": None,
        "latency": None,
        "measurement": None,
    }


def _ltm_daemon_probe(
    config: Any,
    timeout: float,
    *,
    measure_ltm: bool,
    hook_command: bool = False,
    config_file: Path | None = None,
) -> dict[str, Any]:
    from memtomem_stm.daemon import client as daemon_client

    surfacing = config.surfacing
    status = _ltm_daemon_status_base(config)
    if not surfacing.enabled:
        status["skipped"] = "surfacing_disabled"
        return status
    hs = asyncio.run(daemon_client.ping(config, timeout=max(0.1, float(timeout))))
    # Without the command a daemon started from here gets no LTM, and
    # `mms daemon status` would only say "stopped", so name that cause instead.
    # A running daemon may have another PATH, so there it is only a hint.
    missing = _missing_ltm_command(surfacing)
    if hs is None:
        if missing is not None:
            status["error"] = f"{missing}; shared daemon is not reachable"
            status["ltm_command_missing"] = True
            return status
        run = _run_daemon_command("status", hook_command=hook_command, config_file=config_file)
        status["error"] = f"shared daemon is not reachable; {run}"
        return status
    # A missing field keeps the old "cold" default; a present value outside
    # the known set is "unknown", whatever it is.
    state = _known_ltm_state(hs["ltm"]) if "ltm" in hs else "cold"
    if isinstance(hs.get("latency"), dict):
        status["latency"] = hs["latency"]
    core = hs.get("core")
    if isinstance(core, dict):
        from memtomem_stm.surfacing.rrf_profile import is_schema_one

        result_format = core.get("effective_result_format")
        status["effective_result_format"] = (
            result_format if result_format in ("structured", "compact") else None
        )
        profile = core.get("runtime_profile")
        if is_schema_one(profile):
            # Raw, projected before rendering (see the direct route).
            status["runtime_profile"] = profile
    if measure_ltm:
        measurement, refreshed = asyncio.run(
            _measure_warm_daemon_ltm(config, initial_state=state, timeout=timeout)
        )
        status["measurement"] = measurement
        if isinstance(refreshed, dict):
            if "ltm" in refreshed:
                # Present but invalid is "unknown", not the earlier state: an
                # empty value must not keep an initial "warm" connected.
                state = _known_ltm_state(refreshed["ltm"])
            if isinstance(refreshed.get("latency"), dict):
                status["latency"] = refreshed["latency"]
    status["daemon_reachable"] = True
    status["ltm_state"] = state
    if state == "warm":
        status["connected"] = True
    else:
        status["error"] = f"shared daemon is reachable but LTM is {state}"
        if state == "cold" and missing is not None:
            status["error"] += f" ({missing} here)"
    return status


def _ltm_status(
    config: Any,
    timeout: float,
    *,
    measure_ltm: bool = False,
    hook_route: bool = False,
    hook_command: bool = False,
    config_file: Path | None = None,
) -> dict[str, Any]:
    # Standalone proxy surfacing and native hooks have independent routing
    # knobs. *hook_route* is the caller's decision that the row describes the
    # hook's daemon (see ``_surfacing_bootstrap_status``), and *config* is then
    # the hook's own build; otherwise this is the standalone route.
    # *hook_command*: that build came from one STM hook command
    # (:func:`_daemon_command`). *config_file*: the explicit ``--config`` of
    # the standalone build.
    if hook_route or config.surfacing.use_daemon:
        return _ltm_daemon_status(
            config,
            timeout,
            measure_ltm=measure_ltm,
            hook_command=hook_route and hook_command,
            config_file=None if hook_route else config_file,
        )
    return _ltm_mcp_status(config.surfacing, timeout)


def _root_cause_message(exc: BaseException) -> str:
    cur = _root_cause_exc(exc)
    return str(cur) or type(cur).__name__


def _probe_failure_message(root: BaseException, stage: ProbeStage | None) -> str:
    """Render a probe failure's root cause for ``health``/``doctor``.

    Never the exception's message: servers and SDKs quote the request URL
    (query included), an argument, or part of a header back in it, in forms no
    value list can anticipate (#1079). What is left is the type name, the
    status code of an HTTP error, a reserved JSON-RPC error code
    (``MCPError -32602 (Invalid params)``, #1082), and — for a pydantic
    ``ValidationError`` — locations and error types. Before the transport connects that error is the
    SDK rejecting the raw server entry (a non-string ``args`` item, say);
    after, the server's reply failed validation (#1077). *stage* is ``None``
    for probes without stages (the LTM server, Ollama endpoints).
    """
    from pydantic import ValidationError

    if isinstance(root, ValidationError):
        from memtomem_stm.proxy.config import validation_error_summary

        subject = "server entry" if stage is ProbeStage.CONFIGURED else "server response"
        return f"invalid {subject}: {validation_error_summary(root)}"
    return exception_summary(root)


# Values shorter than this are not treated as redactable secrets: a 1-3 char
# token like "k", "1", or "on" occurs incidentally all over ordinary
# diagnostic text, so redacting it globally corrupts the message far more than
# it protects — and a secret that short isn't meaningfully protectable anyway.
_MIN_REDACTABLE_SECRET_LEN = 4


def _probe_secret_values(cfg: dict[str, Any]) -> list[str]:
    """Secret-bearing values from a raw server config dict.

    Everything ``sanitize_secrets`` must scrub out of a probe failure
    message: all ``env`` values (stdio child environment), all ``headers``
    values (HTTP auth), and the URL's userinfo, query and fragment.
    SDK/validation exceptions interpolate these verbatim (a 401 body can echo
    the Authorization header back), and the mapping redactors only cover
    structured output.

    Trivially short values are dropped (see ``_MIN_REDACTABLE_SECRET_LEN``)
    so redaction replaces less of the ordinary text. A short URL userinfo is
    kept with its ``@``, which makes an accidental match less likely. A URL that
    ``diagnostic_url`` does not show, or whose userinfo is not written as it
    was parsed, is also kept whole.
    """
    values: list[str] = []
    url_values: list[str] = []
    for key in ("env", "headers"):
        mapping = cfg.get(key)
        if isinstance(mapping, dict):
            values.extend(str(v) for v in mapping.values())
    url = cfg.get("url", "")
    if isinstance(url, str) and url:
        try:
            split = urlsplit(url)
        except ValueError:
            split = urlsplit("")
        userinfo = split.netloc.rpartition("@")[0]
        # ``urlsplit`` drops tabs and newlines, so an echo of the URL may not
        # contain the userinfo as it was read.
        as_written = url.partition("//")[2].startswith(f"{userinfo}@")
        if _diagnostic_url(url) == "<unparseable url>" or (userinfo and not as_written):
            url_values.append(url)
        if 0 < len(userinfo) < _MIN_REDACTABLE_SECRET_LEN:
            url_values.append(f"{userinfo}@")
        if userinfo:
            # Add the combined ``user:pass`` plus the individual username and
            # password (and their percent-decoded forms): an exception may
            # report only one component, or a form the SDK URL-decoded, so
            # the combined string alone wouldn't match.
            for part in (userinfo, *userinfo.split(":", 1)):
                if part:
                    values.append(part)
                    decoded = unquote(part)
                    if decoded != part:
                        values.append(decoded)
        # Tokens are passed in the query and fragment too: each as a whole, each
        # parameter (which may be a bare token ending in ``=``), and each
        # parameter's value, raw and decoded. Both components are taken as
        # written and as parsed, for the same reason as above.
        before_fragment, _, fragment = url.partition("#")
        query = before_fragment.partition("?")[2]
        for component in {query, fragment, split.query, split.fragment}:
            values.append(component)
            for param in component.split("&"):
                for raw in (param, param.partition("=")[2]):
                    values.extend((raw, unquote(raw), unquote_plus(raw)))
    return [*url_values, *(v for v in values if len(v) >= _MIN_REDACTABLE_SECRET_LEN)]


def _sanitize_probe_error(text: str, cfg: dict[str, Any]) -> str:
    """Scrub *cfg*'s secret values out of a ``_probe_failure_message`` result.

    That message is fixed vocabulary except for a validation location's keys:
    config key names on an ``invalid server entry`` line, and keys the upstream
    wrote on an ``invalid server response`` line (#1085). An upstream holds the
    URL and token it was sent, so it can echo one as a key.

    The values of ``_probe_secret_values`` and the string ``args`` of at least
    ``_MIN_REDACTABLE_SECRET_LEN`` characters are replaced in one
    ``sanitize_secrets`` call. Rewriting some of them in an earlier step would
    hide an overlap with the rest.
    """
    # Launch args carry tokens too (``--api-key …``) and health/doctor never
    # show them, so an exception echoing one is scrubbed as well (#1077).
    # Probe-only: ``_all_config_secret_values`` leaves args out.
    raw_args = cfg.get("args")
    args = [
        arg
        for arg in (raw_args if isinstance(raw_args, list) else [])
        if isinstance(arg, str) and len(arg) >= _MIN_REDACTABLE_SECRET_LEN
    ]
    return sanitize_secrets(text, [*_probe_secret_values(cfg), *args])


def _all_config_secret_values(data: dict[str, Any]) -> list[str]:
    """The ``_probe_secret_values`` of all configured upstream servers.

    Used to scrub free-form diagnostics that aren't bound to one server —
    a pydantic schema-validation error can embed the rejected ``input_value``
    (or a validator message quoting it), so a malformed ``headers``/``env``
    value could otherwise reach a setup command's ``--json`` output.
    """
    servers = data.get("upstream_servers", {})
    if not isinstance(servers, dict):
        return []
    values: list[str] = []
    for cfg in servers.values():
        if isinstance(cfg, dict):
            values.extend(_probe_secret_values(cfg))
    return values


@dataclass(frozen=True)
class _HookCommandView:
    """What doctor read of the STM hook command in Claude Code's user settings (#1494).

    ``state`` is ``found`` (exactly one handler ``mms hook install`` owns, and
    nothing else that may run the hook), ``none``, ``several``, ``unreadable``
    (a handler install does not own that may still run the hook, so what it
    would build is unknown), ``windows`` (shell form there may run under Git
    Bash or PowerShell, which this reader does not model; the ``hook
    registration`` row does not read it either) or ``settings_error``.
    ``locations`` name the handlers (``hooks.PostToolUse[i].hooks[j]``), never
    their command text, which can hold credentials. ``env`` and ``use_daemon``
    are only set for ``found``: the flags the hook applies from that command
    (``host_runtime.hook_flags_scope``), and its ``--use-daemon``/``--no-daemon`` (``None`` for
    neither), which the hook routes on directly (#1501).
    """

    state: Literal["found", "none", "several", "unreadable", "windows", "settings_error"]
    path: Path | None = None
    locations: tuple[str, ...] = ()
    env: dict[str, str] = dataclass_field(default_factory=dict)
    use_daemon: bool | None = None
    settings_error: str | None = None

    @property
    def gate_from_command(self) -> bool:
        """Whether the found command carries a daemon flag, which decides the route."""
        return self.use_daemon is not None


def _hook_command_view() -> _HookCommandView:
    """Read the STM hook command doctor's hook view should be built with.

    Reads the file ``mms hook install --host claude`` writes, as the ``hook
    registration`` row does. A handler is recognized when install owns it
    (``hook_hosts.owned_handler``: install's own words, ``"type": "command"``,
    no ``args``) and it has no ``shell`` other than Bash. The flags the hook
    applies are then known exactly, computed from the flag words as the hook
    computes them. Any other ``command`` handler that may
    run STM's hook (install's look-alike test, ``unmanaged_stm_like``) makes
    the view ``unreadable``: it runs too, and what it would build is unknown.
    A handler ``mms hook`` would not run as the bridge (``--help``, a
    subcommand), and one that is not a ``command`` handler, run nothing and
    are ignored.
    """
    from memtomem_stm.cli import hook_hosts
    from memtomem_stm.cli.hook_registration import (
        inspect_hook_registration,
        is_candidate,
        running_on_windows,
    )

    try:
        path, handlers = hook_hosts.claude_post_tool_handlers()
    except Exception as exc:
        detail, _action = _hook_settings_read_failure(exc)
        return _HookCommandView("settings_error", settings_error=detail)
    windows = running_on_windows()

    def cannot_run_the_bridge(handler: dict[str, Any]) -> bool:
        # The ``hook registration`` row's reader, which also reads exec form:
        # ``{"command": "mms", "args": ["hook", "--help"]}`` only prints help.
        registration = inspect_hook_registration(handler, windows=windows)
        return registration.not_checked is None and not registration.runs_bridge

    recognized: list[tuple[str, dict[str, str], bool | None]] = []
    unreadable: list[str] = []
    for location, handler in handlers or []:
        if not isinstance(handler, dict) or handler.get("type") != "command":
            continue
        command = handler.get("command")
        if not isinstance(command, str):
            continue
        owned = hook_hosts.owned_handler("claude", handler)
        if owned is not None and handler.get("shell", "bash") == "bash":
            # The overlay of the command's own words, as the hook computes it
            # (#1508): rebuilt from the parsed settings, a deadline the hook's
            # build rejects is dropped and a rounded one moves.
            recognized.append((location, owned.env_overrides(), owned.settings.use_daemon))
        elif owned is not None or is_candidate(handler) or hook_hosts._words_name_the_hook(command):
            if not cannot_run_the_bridge(handler):
                unreadable.append(location)
    every = tuple(loc for loc, _env, _flag in recognized) + tuple(unreadable)
    if every and windows:
        return _HookCommandView("windows", path, every)
    if unreadable:
        return _HookCommandView("unreadable", path, tuple(unreadable))
    if len(recognized) > 1:
        return _HookCommandView("several", path, every)
    if recognized:
        location, env, use_daemon = recognized[0]
        return _HookCommandView("found", path, (location,), env, use_daemon)
    return _HookCommandView("none", path)


def _hook_view_summary(view: _HookCommandView, *, hook_route: bool) -> dict[str, Any]:
    """The JSON form of what doctor read: locations and the path, no values."""
    return {
        "state": view.state,
        "path": None if view.path is None else str(view.path),
        "locations": list(view.locations),
        "hook_route": hook_route,
        "gate_from_command": view.gate_from_command,
        "settings_error": view.settings_error,
    }


_SURFACING_TIMEOUT_ENV = "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS"
_HOOK_DAEMON_TIMEOUT_ENV = "MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS"

# The key under which ``_surfacing_bootstrap_status`` hands doctor its advice
# inputs. Doctor pops it before anything renders the result, so it never
# reaches ``doctor --json``; ``mms health`` never sets it.
_HOOK_ADVICE_KEY = "_hook_advice"
# The explicit ``--config`` of doctor's standalone build, for its daemon advice
# (#1504). Popped before anything renders the status.
_STANDALONE_CONFIG_KEY = "_standalone_config"
# Likewise for the hook view and the build of the hook's configuration doctor
# routed with, which the ``env_overrides`` row reports (#1506).
_HOOK_BUILD_KEY = "_hook_build"


@dataclass(frozen=True)
class _HookBuild:
    """The hook view doctor read, and its build of the hook's configuration.

    ``outcome`` is the ``EnvSTMConfigLoad`` of ``load_env_stm_config(view.env)``
    or the exception it raised; ``None`` when no build was made from this view
    yet. Never rendered: the ``env_overrides`` row names the handler's location
    and the variables an error implicates, never the command or its values.
    """

    view: _HookCommandView
    outcome: EnvSTMConfigLoad | Exception | None = None


@dataclass(frozen=True)
class _HookAdvice:
    """What doctor's advice needs to know about a ``found`` hook command (#1505).

    Never rendered as a whole: the advice names ``location`` and flag names,
    never the command's values.

    ``hook_route`` is doctor's route decision. ``built`` is whether doctor's
    build of the hook's configuration succeeded. ``use_daemon`` is the
    command's ``--use-daemon``/``--no-daemon`` (``None`` for neither).
    ``command_deadlines``: the deadline variables whose value in doctor's
    build of the hook's configuration is the command's, so editing the flag
    changes it and exporting that variable in doctor's shell does not.

    The ``mms daemon start`` / ``status`` / ``restart`` advice for the hook's
    daemon does not read these: it carries ``--hook-command claude`` from the
    ``hook_view`` summary (:func:`_names_hook_command`, #1515), which is
    recorded before the probe while these inputs are best-effort.
    """

    location: str
    hook_route: bool
    built: bool
    use_daemon: bool | None
    command_deadlines: frozenset[str]


def _hook_advice(view: _HookCommandView, built: Any, *, hook_route: bool) -> _HookAdvice | None:
    """Doctor's advice inputs for a ``found`` view, else ``None``."""
    if view.state != "found":
        return None
    deadlines: set[str] = set()
    if built is not None and hook_route:
        for name in (_SURFACING_TIMEOUT_ENV, _HOOK_DAEMON_TIMEOUT_ENV):
            # The command's flags are laid over everything the environment
            # gives the field (#1537), so in a build that succeeded, a deadline
            # the command sets is the one in effect.
            if name in view.env:
                deadlines.add(name)
    return _HookAdvice(
        location=view.locations[0],
        hook_route=hook_route,
        built=built is not None,
        use_daemon=view.use_daemon,
        command_deadlines=frozenset(deadlines),
    )


def _exact_seconds(value: float) -> str:
    """``value`` as ``:g`` prints it when that reads back as ``value``, else
    its exact ``repr``: ``:g`` keeps 6 significant digits, which can print a
    deadline as one below or above another it is compared with (#1577)."""
    short = f"{value:g}"
    return short if float(short) == value else repr(value)


def _flag_seconds(value: float) -> str | None:
    """A deadline flag word that the hook keeps at ``value`` or above, or
    ``None`` when there is none.

    The hook re-spells a deadline flag with :func:`format_seconds` (15
    significant digits) before its build reads it, and refresh writes it back
    the same way, so only a word in those digits survives both. The nearest
    one is used unless it reads back below ``value``, which brings the warning
    back once applied (#1577); then the next one up. Near the largest double
    both can read back as infinity, which the build refuses."""
    nearest = format_seconds(value)
    if _keeps(nearest, value):
        return nearest
    # A context of its own: the caller's could trap or round differently.
    up = Context(prec=15, rounding=ROUND_CEILING).plus(Decimal.from_float(value))
    word = format_seconds(float(up))
    return word if _keeps(word, value) else None


def _keeps(word: str, value: float) -> bool:
    """Whether the hook, reading *word* and spelling it back, keeps ``value`` or more."""
    kept = float(word)
    return math.isfinite(kept) and kept >= value and format_seconds(kept) == word


def _hook_deadline_advice(advice: Any, name: str, flag: str, seconds: float) -> str | None:
    """Edit-the-handler advice when the command's *flag* sets the deadline in effect."""
    if not (isinstance(advice, _HookAdvice) and advice.hook_route):
        return None
    if name not in advice.command_deadlines:
        return None
    word = _flag_seconds(seconds)
    if word is None:
        return (
            f"lower surfacing.timeout_seconds, then run doctor again for a {flag} value: "
            f"{flag} in the STM hook command at {advice.location} (Claude Code user "
            f"settings) cannot carry {_exact_seconds(seconds)}s, and its timeout options "
            f"override an exported {name}"
        )
    return (
        f"set {flag} to {word} in the STM hook command at {advice.location} "
        f"(Claude Code user settings); its timeout options override an exported {name}"
    )


def _hook_view_note(summary: Any, ltm: Any) -> str | None:
    """The ``ltm server`` row's account of the route it took and what it chose it from (#1494).

    Only what doctor did: the route, whether a probe ran, and the inputs of
    its build of the hook's configuration. Not why the hook behaves as it
    does: doctor builds from its own environment, not the host's, so what the
    registered hook builds is not known here. The ``env_overrides`` row
    reports whether that build and doctor's environment-only build succeed,
    naming the variables when the error identifies them (#1506).
    """
    if not isinstance(summary, dict):
        return None
    # Raw, like every other ``check()`` detail: the terminal renderer escapes it,
    # and ``--json`` consumers decode the value themselves (#755).
    path = str(summary.get("path"))
    locations = ", ".join(str(loc) for loc in summary.get("locations") or [])
    state = summary.get("state")
    if summary.get("hook_route"):
        route = "the hook's daemon"
    elif not isinstance(ltm, dict):
        # A build that failed before the standalone route could be told apart.
        route = "the standalone route"
    elif ltm.get("route") == "daemon":
        route = "the standalone daemon route"
    else:
        route = "the direct LTM route"
    if isinstance(ltm, dict) and ltm.get("skipped") == "surfacing_disabled":
        route = f"{route} (not probed: surfacing is disabled)"
    if state == "found":
        inputs = (
            f"doctor's environment with the options of the STM hook command at {locations} "
            f"in {path}"
        )
    elif state == "several":
        inputs = (
            f"doctor's environment only: {len(summary['locations'])} STM hook commands "
            f"({locations}) in {path}"
        )
    elif state == "unreadable":
        inputs = (
            "doctor's environment only: a command that may run STM's hook could not be read "
            f"({locations}) in {path}"
        )
    elif state == "windows":
        inputs = (
            f"doctor's environment only: hook commands are not read on Windows ({locations}) "
            f"in {path}"
        )
    elif state == "settings_error":
        inputs = f"doctor's environment only: {summary.get('settings_error')}"
    else:
        inputs = f"doctor's environment only: no STM hook command recognized in {path}"
    return f"route: {route}, chosen from {inputs} (Claude Code user settings only)"


_ENV_FIX_NAMED = "unset or fix the MEMTOMEM_STM_* variable(s) named above"
_ENV_FIX_IN_BARE_CLAUSE = (
    "unset or fix the MEMTOMEM_STM_* variable(s) named for doctor's environment alone"
)
_ENV_FIX_UNDECODABLE = "check the MEMTOMEM_STM_* variables for a value settings cannot decode"
_ENV_FIX_PROXY_UNDECODABLE = (
    "check MEMTOMEM_STM_PROXY and its MEMTOMEM_STM_PROXY__* overrides "
    "for a value settings cannot decode"
)


def _env_overrides_found_row(
    view: _HookCommandView,
    hook_outcome: EnvSTMConfigLoad | Exception,
    bare_outcome: EnvSTMConfigLoad | Exception,
    *,
    hook_daemon: bool = False,
) -> tuple[str, str, str | None]:
    """The ``env_overrides`` row when doctor read one STM hook command (#1506).

    Two builds, each reported in its own clause with its own consequence and
    the variables its own error implicates: ``load_env_stm_config(view.env)``,
    the command's options over doctor's environment, as the hook builds; and
    doctor's environment alone, as ``mms daemon start`` from it builds. Each
    outcome is an ``EnvSTMConfigLoad`` or the exception the build raised.

    The next action does not attribute a failure to a variable or to the
    command: the hints name every variable under the failing field, a valid
    one included, and an undecodable payload hides any later error. It says
    which clause to act on and, for the hook's build, to rerun doctor. Names
    the handler by location and path, never its command text or values.

    *hook_daemon*: doctor took the hook's daemon route for this command
    (:func:`_names_hook_command`). When only the bare build fails, its
    clause then says it describes plain ``mms daemon start``, and the next
    action also names ``mms daemon start --hook-command claude``, which builds
    as the hook's command does (#1524). Whether that start would succeed is
    not judged here: the ``ltm server`` row reports what its probe found (an
    unusable discovery key, surfacing off).
    """
    from memtomem_stm.config import hook_flags_hint
    from memtomem_stm.proxy.config import env_var_hint_for_validation_error

    def classify(outcome: EnvSTMConfigLoad | Exception) -> tuple[str, Exception | None]:
        if isinstance(outcome, Exception):
            return "fail", outcome
        if outcome.proxy_error is not None:
            return "proxy", outcome.proxy_error
        return "ok", None

    hook_kind, hook_exc = classify(hook_outcome)
    bare_kind, bare_exc = classify(bare_outcome)
    # Each build's hint reads the environment that build read, each flag the
    # command sets named as it sets it (#1503, #1537).
    hook_hint = "" if hook_exc is None else hook_flags_hint(hook_exc, view.env)
    bare_hint = "" if bare_exc is None else env_var_hint_for_validation_error(bare_exc)
    hook_says = {
        "ok": "STMConfig() constructs",
        "fail": "STMConfig() fails — a hook run with doctor's environment and these options "
        "passes surfacing/compression through (logged per call that reaches its configuration)",
        "proxy": "MEMTOMEM_STM_PROXY* is invalid — a hook run with doctor's environment and "
        "these options ignores it and runs with proxy settings at defaults; hook metrics are "
        "not recorded",
    }
    bare_says = {
        "ok": "STMConfig() constructs",
        # ``plain`` only beside a hook build that constructs: that is the case
        # where the hook's daemon builds and plain start does not.
        "fail": "STMConfig() fails — "
        f"{'plain ' if hook_daemon and hook_kind == 'ok' else ''}mms daemon start "
        "from it exits 1",
        "proxy": "MEMTOMEM_STM_PROXY* is invalid — mms daemon start from it ignores it and "
        "runs with proxy settings at defaults",
    }
    location = view.locations[0]
    detail = (
        f"with the options of the STM hook command at {location} in {view.path} "
        f"(Claude Code user settings): {hook_says[hook_kind]}{hook_hint}; "
        f"doctor's environment alone: {bare_says[bare_kind]}{bare_hint}"
    )
    actions: list[str] = []
    if bare_kind != "ok":
        if bare_hint:
            actions.append(_ENV_FIX_IN_BARE_CLAUSE)
        else:
            actions.append(
                _ENV_FIX_PROXY_UNDECODABLE if bare_kind == "proxy" else _ENV_FIX_UNDECODABLE
            )
        # Only a bare build that fails outright: an invalid proxy variable
        # reaches the hook's build too, so it never leaves that one ``ok``.
        if bare_kind == "fail" and hook_kind == "ok" and hook_daemon:
            actions.append(
                "or start the hook's daemon as its command builds it: "
                f"{_daemon_command('start', hook_command=True)}"
            )
    if hook_kind != "ok":
        actions.append(
            f"fix the options of the STM hook command at {location} (Claude Code user "
            "settings) or the variables its build reads, then rerun mms doctor"
        )
    status = "PASS" if hook_kind == bare_kind == "ok" else "WARN"
    return status, detail, "; ".join(actions) if actions else None


def _surfacing_bootstrap_status(
    timeout: float,
    *,
    measure_ltm: bool = False,
    prefer_hook_daemon: bool = False,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Return surfacing bootstrap readiness without starting the proxy.

    *timeout* is the ``mms health --timeout`` value, forwarded into the LTM
    probe so the documented per-server bound covers it too.

    The route is chosen first, then the configuration to look its daemon up
    with, because a daemon is found by the fingerprint of the build that
    started it (#1485):

    - *prefer_hook_daemon* (doctor) and the hook's daemon setting on: the
      section describes the hook. The hook builds with
      ``load_env_stm_config``: environment only, never doctor's ``--config``,
      and tolerant of a proxy-only break. It routes on that build's
      ``hook.use_daemon`` (#1495), unless its command carries
      ``--use-daemon``/``--no-daemon``, which then decides (#1501; doctor
      reads it from the command, below). A daemon it
      spawns reloads the same way, so that build is the daemon's identity.
      Doctor's proxy checks still report a broken proxy variable.
    - When that build fails to decode or validate a setting
      (``ValidationError``/``SettingsError``), the hook passes every call
      through and its route is moot: the section is built in the command's
      own view below, so the error reported is that view's. Any other
      exception reaches the handler at the end as it is.
    - Otherwise (health, or the hook off): the standalone route, in the
      command's own view: built from *config_path*, the command's explicit
      ``--config``, so the ``STMConfig`` here reads the same file as the
      command's own proxy checks (#839). That view gives a registered
      server's fingerprint when the server's own build also succeeds and its
      environment matches this one in the fingerprinted settings; doctor
      cannot see the server's environment. A standalone server snapshots its
      daemon identity before it applies the file's proxy settings; the file
      reaches that build only through upstream completion, which decides
      whether the build succeeds, not what it fingerprints.

    Doctor also reads the STM hook command in Claude Code's user settings
    (:func:`_hook_command_view`, #1494). When it finds exactly one that
    ``mms hook install`` owns, and nothing else that may run the hook, the
    hook's build applies that command's flags over doctor's environment, as
    the hook applies them (a settings layer over every form the environment
    gives the same field, #1537), and the command's daemon flag decides the
    route directly, as in the hook: ``--no-daemon`` sends doctor to the
    standalone route, and the fingerprint takes the query-text persistence
    and surfacing deadline that build resolves. The flags are scoped to that
    build, never set in ``os.environ``: the probe and the standalone build
    read the environment as it is. Otherwise the hook view is built
    from doctor's environment alone. The result's ``hook_view`` says which.
    """
    hook_view: dict[str, Any] | None = None
    hook_advice: _HookAdvice | None = None
    hook_build: _HookBuild | None = None
    standalone_config: Path | None = None
    try:
        from pydantic import ValidationError
        from pydantic_settings import SettingsError

        from memtomem_stm.cli.rrf_diagnostics import rrf_boundary_doctor_checks
        from memtomem_stm.config import STMConfig, load_env_stm_config, stm_config_for_cli
        from memtomem_stm.surfacing.feedback_store import (
            inspect_feedback_db,
            read_surfacing_summary,
        )
        from memtomem_stm.surfacing.rrf_profile import project_runtime_profile

        ltm_status: dict[str, Any] | None = None
        if prefer_hook_daemon:
            view = _hook_command_view()
            hook_view = _hook_view_summary(view, hook_route=False)
            try:
                hook_load = load_env_stm_config(view.env)
            except (ValidationError, SettingsError) as exc:
                hook_build = _HookBuild(view, exc)
                built: STMConfig | None = None
            except Exception as exc:
                # The section reports it as its error; the ``env_overrides``
                # row still reports this view's build, not a second one.
                hook_build = _HookBuild(view, exc)
                raise
            else:
                hook_build = _HookBuild(view, hook_load)
                built = hook_load.config
            # As the hook routes (#1501): its command's daemon flag decides
            # directly, else the build's ``hook.use_daemon``. A build that fails
            # passes every call through, so its route is moot.
            if built is not None and (
                view.use_daemon if view.use_daemon is not None else built.hook.use_daemon
            ):
                hook_view["hook_route"] = True
                config = built
                # Before the probe, as on the standalone route: a feedback DB
                # path that cannot be inspected ends the section unprobed.
                db_status = inspect_feedback_db(config.surfacing.feedback_db_path)
                # The probe reads the flags' variables only through *config*;
                # the fingerprint's direct read of the environment is
                # ``MEMTOMEM_STM_HOOK_SURFACE_TOOLS``, which no flag sets.
                ltm_status = _ltm_status(
                    config,
                    timeout,
                    measure_ltm=measure_ltm,
                    hook_route=True,
                    hook_command=_names_hook_command({"hook_view": hook_view}),
                )
            try:
                hook_advice = _hook_advice(view, built, hook_route=bool(hook_view["hook_route"]))
            except Exception as exc:
                # Advice only: a failure here must not turn a probe that
                # already ran into the section's error. The type alone: a
                # message or traceback can quote configured values (#1075).
                logger.debug("hook command advice inputs unavailable (%s)", type(exc).__name__)
        if ltm_status is None:
            config = stm_config_for_cli(config_path)
            if config_path is not None:
                standalone_config = Path(config_path).expanduser().resolve()
            db_status = inspect_feedback_db(config.surfacing.feedback_db_path)
            ltm_status = _ltm_status(
                config,
                timeout,
                measure_ltm=measure_ltm,
                hook_route=False,
                config_file=standalone_config,
            )
        surfacing = config.surfacing
        # Judge Core's profile as it was sent, then render only its projection
        # (#1082): the checks below read the raw snapshot, so a value the
        # projection cannot represent never changes a verdict.
        profile = ltm_status.get("runtime_profile")
        connected = bool(ltm_status.get("connected"))
        profile_checks = _runtime_profile_doctor_checks(profile) if connected else []
        rrf_checks = (
            rrf_boundary_doctor_checks(
                profile, surfacing, effective_format=ltm_status.get("effective_result_format")
            )
            if connected
            else []
        )
        ltm_status["runtime_profile"] = project_runtime_profile(profile)
        fields = ("id", "label", "status", "detail", "next_action")
        status: dict[str, Any] = {
            "enabled": surfacing.enabled,
            "feedback_enabled": surfacing.feedback_enabled,
            "feedback_db": db_status,
            "feedback_summary": read_surfacing_summary(surfacing.feedback_db_path),
            "ltm_server": ltm_status,
            "runtime_profile_checks": [
                dict(zip(fields, row, strict=True)) for row in profile_checks
            ],
            "rrf_boundary_checks": [dict(zip(fields, row, strict=True)) for row in rrf_checks],
            "timeouts": {
                "surfacing_seconds": float(surfacing.timeout_seconds),
                "hook_daemon_seconds": float(config.hook.daemon_timeout_seconds),
            },
        }
    except Exception as exc:
        error = _surfacing_bootstrap_error(exc)
        # The rendered error only: a traceback repeats the exception's message,
        # which can carry configured values (#1075) or anything the failing
        # code quoted (#1079).
        logger.debug("Surfacing bootstrap status inspection failed: %s", _disp(error))
        status = {
            "enabled": None,
            "feedback_enabled": None,
            "feedback_db": None,
            "ltm_server": None,
            "error": error,
        }
    if hook_view is not None:
        status["hook_view"] = hook_view
    if hook_advice is not None:
        status[_HOOK_ADVICE_KEY] = hook_advice
    if hook_build is not None:
        status[_HOOK_BUILD_KEY] = hook_build
    if prefer_hook_daemon and standalone_config is not None:
        status[_STANDALONE_CONFIG_KEY] = standalone_config
    return status


def _surfacing_bootstrap_error(exc: Exception) -> str:
    """Render a bootstrap failure without the config values it may quote.

    Settings construction errors reach health and doctor output; like
    ``_runtime_proxy_read`` they name locations, error types and variables
    only, since pydantic messages can carry the rejected input (#1075).
    """
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    from memtomem_stm.proxy.config import (
        env_var_hint_for_validation_error,
        validation_error_summary,
    )

    if isinstance(exc, ValidationError):
        return (
            f"invalid configuration: {exc.error_count()} validation error(s): "
            + validation_error_summary(exc)
            + env_var_hint_for_validation_error(exc)
        )
    if isinstance(exc, SettingsError):
        return "invalid MEMTOMEM_STM_* settings"
    # Not the message: it can quote anything the failing code touched (#1079).
    return type(exc).__name__


def _format_surfacing_bootstrap(status: dict[str, Any]) -> list[str]:
    lines = [_hdr("Surfacing Bootstrap"), "=" * 30]
    if status.get("error"):
        lines.append(f"  {_bad('ERROR')} — {_disp(str(status['error']))}")
        return lines

    lines.append(f"  config: {'enabled' if status['enabled'] else 'disabled'}")
    lines.append(f"  feedback tracking: {'enabled' if status['feedback_enabled'] else 'disabled'}")

    db = status.get("feedback_db")
    if not isinstance(db, dict):
        lines.append("  feedback db: unavailable")
        return lines

    lines.append(f"  feedback db: {db['path']}")
    if db.get("error"):
        lines.append(f"  feedback tables: {_bad('error')} — {db['error']}")
    elif not db.get("exists"):
        lines.append("  feedback tables: missing (DB has not been created)")
    elif db.get("initialized"):
        lines.append(f"  feedback tables: {_ok('ready')}")
    else:
        missing = ", ".join(str(t) for t in db.get("missing_tables", []))
        lines.append(
            f"  feedback tables: {_warn('missing')} ({missing}) — "
            "surfacing has not initialized this DB"
        )
    ltm_server = status.get("ltm_server")
    if isinstance(ltm_server, dict):
        if ltm_server.get("skipped") == "surfacing_disabled":
            lines.append("  ltm server: skipped (surfacing disabled)")
        elif ltm_server.get("connected"):
            detail = str(ltm_server.get("display") or ltm_server.get("command") or "")
            if ltm_server.get("version"):
                detail = f"{detail}, version {ltm_server['version']}"
            lines.append(f"  ltm server: {_ok('connectable')} ({detail})")
        else:
            err = ltm_server.get("error") or "unknown error"
            label = "NOT READY" if ltm_server.get("daemon_reachable") else "UNREACHABLE"
            lines.append(f"  ltm server: {_bad(label)} — {for_stdout(_disp(str(err)))}")
    return lines


@contextmanager
def _silenced_mcp_sdk_logs() -> Iterator[None]:
    """Temporarily raise the MCP SDK loggers above ``ERROR`` so probe-time
    failures (which we already capture + report per-server) don't dump
    multi-line ``logger.exception`` tracebacks to stderr — those corrupt
    ``--json`` output for callers piping into ``jq`` / similar.
    """
    sdk_logger = logging.getLogger("mcp")
    prior = sdk_logger.level
    sdk_logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        sdk_logger.setLevel(prior)


@dataclass(frozen=True)
class _EffectiveUpstreams:
    """The upstream map ``doctor`` and ``health`` check, and how it was chosen."""

    servers: dict[str, dict[str, Any]]
    # The env-overlaid document and its typed model, when they validated.
    data: dict[str, Any]
    config: ProxyConfig | None
    # Set when the env-overlaid snapshot of ``file_data`` fails validation.
    snapshot_error: str | None = None


def _effective_upstreams(
    file_data: dict[str, Any], runtime: _RuntimeProxyRead
) -> _EffectiveUpstreams:
    """Pick the upstreams the server-shaped diagnostics read (#831).

    ``MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__*`` can add or override upstreams,
    so the map is ``file_data`` overlaid with the proxy env fragment. The
    overlay is re-validated here because ``file_data`` was read before
    ``runtime`` was: a file edited in between can pass the runtime read and
    fail as this snapshot, and the snapshot is what gets checked. When the
    runtime read reports an error, or the snapshot fails, there is no effective
    snapshot to trust and the raw file map is used.
    """
    effective_data: dict[str, Any] = {}
    effective_config: ProxyConfig | None = None
    snapshot_error: str | None = None
    if runtime.error is None:
        from pydantic import ValidationError

        from memtomem_stm.proxy.config import (
            ProxyConfig,
            _deep_merge,
            collect_proxy_env_overrides,
            validation_error_summary,
        )

        # One merged dict for the model and for callers' predicates: they must
        # judge the same document, or a check could report a value the model
        # never saw.
        merged = _deep_merge(file_data, collect_proxy_env_overrides().fragment)
        try:
            effective_config = ProxyConfig.model_validate(merged)
        except ValidationError as exc:
            snapshot_error = (
                f"{exc.error_count()} validation error(s): {validation_error_summary(exc)}"
            )
        else:
            effective_data = merged
    raw: Any = (
        effective_data.get("upstream_servers", {})
        if effective_config is not None
        else file_data.get("upstream_servers", {})
    )
    servers = (
        {name: cfg for name, cfg in raw.items() if isinstance(cfg, dict)}
        if isinstance(raw, dict)
        else {}
    )
    return _EffectiveUpstreams(servers, effective_data, effective_config, snapshot_error)


async def _probe_servers(servers: dict[str, Any], timeout: float) -> dict[str, StagedProbeResult]:
    """Probe all servers in parallel, returning per-server staged results."""

    async def _safe_probe(name: str, cfg: dict[str, Any]) -> tuple[str, StagedProbeResult]:
        try:
            result = await _probe_one(cfg, timeout)
        except Exception as exc:
            # ``_probe_one`` classifies its own failures; this is a
            # last-resort guard so one server's unexpected bug can't kill
            # the whole ``gather``.
            result = StagedProbeResult(
                stage=ProbeStage.CONFIGURED,
                transport=str(cfg.get("transport", "stdio")),
                error=_sanitize_probe_error(
                    _probe_failure_message(_root_cause_exc(exc), ProbeStage.CONFIGURED), cfg
                ),
            )
        return name, result

    with _silenced_mcp_sdk_logs():
        tasks = [_safe_probe(n, c) for n, c in servers.items()]
        pairs = await asyncio.gather(*tasks)
    held = _SETUP_PROBE_STDERR.get()
    for name, result in pairs:
        for line in result.stderr_tail:
            shown = f"[{_disp(name)}] {_disp(line)}"
            if held is None:
                click.echo(shown, err=True)
            else:
                held.append(shown)
    return dict(pairs)


@cli.command()
@click.option(
    "--config",
    "config_path",
    default=None,
    show_default=str(_DEFAULT_CONFIG),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON for scripting.",
)
@click.option(
    "--timeout",
    default=10,
    show_default=True,
    type=click.IntRange(min=1),
    help="Per-server connection timeout in seconds.",
)
@click.option(
    "--names",
    "show_names",
    is_flag=True,
    help=(
        "Also report any upstream tool whose composed proxied name "
        "(`mcp__<server>__<prefix>__<tool>`) would exceed the 64-char MCP "
        "limit. Useful when one tool from an upstream silently went missing "
        "after registration (#261)."
    ),
)
def health(
    config_path: str | None,
    *,
    as_json: bool = False,
    timeout: int = 10,
    show_names: bool = False,
) -> None:
    """Check upstream server connectivity.

    An explicit ``--config`` also steers the STMConfig-backed sections
    (surfacing bootstrap, logging destination), not just the proxy file (#839).
    """
    config_path = resolve_cli_config_path(config_path).path
    path = Path(config_path)
    resolved, present = _examine_cli_config(path, json_action="health" if as_json else None)

    # Missing-config handling matches ``status`` / ``list`` so a user
    # troubleshooting connectivity can tell wrong-path from empty-config
    # without re-running ``status`` (#221, extended to ``health``).
    if not present:
        if as_json:
            click.echo(json.dumps({"error": "config_not_found", "path": str(resolved)}))
        else:
            click.echo(f"Config not found: {resolved}")
            click.echo("Run `mms add` (or `mms init`) to create a configuration.")
        return

    from memtomem_stm.server import _hidden_obs_tools_hint

    data = _load(path, json_action="health" if as_json else None)
    explicit_config = _explicit_config_path(config_path)
    surfacing_status = _surfacing_bootstrap_status(float(timeout), config_path=explicit_config)
    # Same startup-aware read as ``status`` / ``list``: a rejected whole
    # proxy env block counts as invalid, and the error names locations and
    # error types only, never input values.
    runtime = _runtime_proxy_read(path, config_path)
    effective = _effective_upstreams(data, runtime)
    # A snapshot that fails after a valid runtime read means the file changed
    # between the two reads; report it as the invalid file it now is.
    config_error = runtime.error or effective.snapshot_error
    servers = effective.servers
    logging_status = _logging_destination_status(explicit_config)
    obs_tools_hint = _hidden_obs_tools_hint()

    # JSON output format matches ``status --json`` / ``list --json`` (indent=2,
    # readable on a UTF-8 stdout) so scripts piping the three commands through
    # the same formatter don't hit one compact-one-line outlier.
    if not servers:
        if as_json:
            click.echo(
                _stdout_json(
                    {
                        "servers": {},
                        "config_valid": config_error is None,
                        "config_error": config_error,
                        "surfacing": surfacing_status,
                        "logging": logging_status,
                        "obs_tools_hidden": obs_tools_hint is not None,
                        "obs_tools_hint": obs_tools_hint,
                    },
                    indent=2,
                )
            )
        else:
            if config_error:
                warning = _runtime_config_warning(runtime)
                click.echo(f"{_warn('Warning:')} {warning}: {_disp(config_error)}")
            click.echo("No upstream servers configured.")
            click.echo("")
            for line in _format_surfacing_bootstrap(surfacing_status):
                click.echo(line)
            click.echo(_format_logging_destination(logging_status))
            if obs_tools_hint:
                click.echo(obs_tools_hint)
        return

    results = asyncio.run(_probe_servers(servers, timeout))

    if as_json:
        click.echo(
            _stdout_json(
                {
                    # Legacy probe keys plus additive ``stage`` /
                    # ``failed_stage`` / ``transport`` — scripts written
                    # against the pre-staged shape keep working.
                    "servers": {n: r.as_dict() for n, r in results.items()},
                    "config_valid": config_error is None,
                    "config_error": config_error,
                    "surfacing": surfacing_status,
                    "logging": logging_status,
                    "obs_tools_hidden": obs_tools_hint is not None,
                    "obs_tools_hint": obs_tools_hint,
                },
                indent=2,
            )
        )
        return

    if config_error:
        warning = _runtime_config_warning(runtime)
        click.echo(f"{_warn('Warning:')} {warning}: {_disp(config_error)}")
    click.echo(_hdr("Upstream Server Health"))
    click.echo("=" * 30)
    for name, info in results.items():
        if info.connected:
            click.echo(
                f"  {_disp(name)}: {_ok('connected')} ({info.tools} tools{info.nonconforming_note})"
            )
            if show_names:
                if info.overflowing:
                    click.echo(
                        f"    {_warn('overflow:')} {len(info.overflowing)} tool(s) "
                        f"would exceed the {tool_name_budget.TOOL_NAME_LIMIT}-char "
                        f"client limit and will be silently dropped:"
                    )
                    for t_name in info.overflowing:
                        # Advertised by the upstream over ``tools/list``, so
                        # unlike the config-derived names elsewhere in this
                        # block nobody on this machine ever typed or reviewed
                        # them (#755).
                        click.echo(f"      - {_disp(t_name)}")
                else:
                    click.echo("    all tool names fit")
        else:
            click.echo(
                f"  {_disp(name)}: {_bad('DISCONNECTED')} — {_disp(info.error or '')} "
                f"(last successful stage: {info.stage.display()})"
            )
    click.echo("")
    for line in _format_surfacing_bootstrap(surfacing_status):
        click.echo(line)
    click.echo(_format_logging_destination(logging_status))
    if obs_tools_hint:
        click.echo(obs_tools_hint)


# ── doctor command ──────────────────────────────────────────────────────


_DOCTOR_STYLES = {"PASS": _ok, "WARN": _warn, "FAIL": _bad}

_DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
# Real /api/tags payloads are a few KB; the cap only guards doctor's memory
# against a hostile or misconfigured endpoint streaming an unbounded body.
_OLLAMA_INVENTORY_MAX_BYTES = 5 * 1024 * 1024
_OLLAMA_SETUP_DOC = (
    "https://github.com/memtomem/memtomem-stm/blob/main/docs/compression.md#local-ollama-setup"
)


@dataclass(frozen=True)
class _OllamaEndpoint:
    """One parse of a configured base URL, shared by identity/hints/validity.

    Independently parsed views of the same endpoint kept disagreeing across
    review rounds (the identity hashed credentials the display redacted; the
    hint recommended ``ollama serve`` for URLs the client rejects). Every
    URL-derived doctor behavior except the probe itself — which must use the
    raw value exactly as the runtime clients do — derives from this single
    parse so the views cannot drift apart.
    """

    raw: str
    stripped: str
    hostname: str | None
    valid: bool
    # Userinfo *presence* is not secret-derived: the redacted display form
    # ("***@host") already reveals it. It decides whether the check ID needs
    # a discriminating suffix from the endpoint's FIRST publication, so the
    # ID cannot flip when a credential-only twin later appears or disappears.
    has_userinfo: bool
    # Userinfo, a query or fragment, or an authority the parser may have split
    # wrongly (#1079): any part a credential can hide in. Like userinfo
    # presence, it is visible without the secret and decides the suffix.
    has_credential_part: bool
    # Whether plain `ollama serve` / `ollama pull` would act on THIS endpoint:
    # the CLI targets http://127.0.0.1:11434 by default, so any other scheme,
    # host, port, path, or a credentialed URL must not get those commands —
    # they would start or modify the default instance while doctor keeps
    # probing a different address.
    default_local: bool

    @classmethod
    def parse(cls, base_url: str) -> "_OllamaEndpoint":
        try:
            parts = urlsplit(base_url)
            hostname = parts.hostname
        except ValueError:
            parts, hostname = None, None
        has_userinfo = True
        if _diagnostic_url(base_url) == "<unparseable url>":
            # The parser may have put credentials in the authority (a '?'/'#'
            # inside the userinfo, an encoded '@'): hash nothing of it.
            stripped = "<unparseable url>"
        elif parts is not None and parts.netloc:
            stripped = urlunsplit(
                parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment="")
            )
            has_userinfo = "@" in parts.netloc
        elif parts is not None and "@" not in base_url:
            stripped = base_url.split("#", 1)[0].split("?", 1)[0]
            has_userinfo = False
        else:
            # No parseable authority: a scheme-less or single-slash form
            # parses its credentials into scheme/path, so an '@'-bearing value
            # we cannot decompose maps to a fixed sentinel instead — mirroring
            # redact_url_userinfo's wholesale fallback. It may hide
            # credentials, so it keeps has_userinfo.
            stripped = "<unparseable url>"
        port_ok = True
        if parts is not None:
            try:
                parts.port
            except ValueError:
                port_ok = False
        valid = bool(
            parts is not None
            and parts.scheme.lower() in {"http", "https"}
            and hostname
            and port_ok
            # urlsplit erases an EMPTY '?' / '#' delimiter, but the probe (and
            # the runtime clients) append /api/... to the raw value, where the
            # delimiter turns the path into a query/fragment — such an
            # endpoint can never be reached as configured, so no runnable
            # command can repair it.
            and "?" not in base_url
            and "#" not in base_url
        )
        default_local = bool(
            valid
            and parts is not None
            and parts.scheme.lower() == "http"
            and hostname in {"localhost", "127.0.0.1", "::1"}
            and parts.port == 11434
            and not has_userinfo
            and parts.path in ("", "/")
            and not parts.query
            and not parts.fragment
        )
        return cls(
            raw=base_url,
            stripped=stripped,
            hostname=hostname,
            valid=valid,
            has_userinfo=has_userinfo,
            has_credential_part=(
                has_userinfo
                or stripped == "<unparseable url>"
                or "?" in base_url
                or "#" in base_url
            ),
            default_local=default_local,
        )

    @property
    def loopback(self) -> bool:
        return (self.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class _OllamaDependency:
    """One unique Ollama inventory endpoint needed by active proxy features."""

    base_url: str
    model_usages: tuple[tuple[str, tuple[str, ...]], ...]

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(model for model, _ in self.model_usages)

    @property
    def usages(self) -> tuple[str, ...]:
        merged: set[str] = set()
        for _, usages in self.model_usages:
            merged.update(usages)
        return tuple(sorted(merged))


@dataclass(frozen=True)
class _OllamaProbeResult:
    dependency: _OllamaDependency
    available_models: frozenset[str] = frozenset()
    error: str | None = None


def _effective_ollama_base_url(base_url: str | None, default: str) -> str:
    """Mirror the runtime clients: fall back only where they do, then rstrip.

    The LLM compressor substitutes the Ollama default for a falsy ``base_url``;
    the embedding scorer uses the configured value verbatim (its omitted-field
    default lives in the config validator, which never rewrites ``""``). Doctor
    must not normalize further — an empty or whitespace-bearing URL has to
    probe exactly as brokenly as it runs, or doctor passes a config the
    runtime silently degrades on.
    """
    return (base_url or default).rstrip("/")


def _collect_ollama_dependencies(config: Any) -> tuple[list[_OllamaDependency], list[str]]:
    """Collect active Ollama models using the manager's compression precedence.

    Attached but dormant LLM blocks and ``auto`` compression are intentionally
    ignored. Extraction is also omitted: the bundled ``mms`` server has no
    index engine, so that stage cannot call its configured provider.
    """
    from memtomem_stm.proxy.config import (
        CompressionStrategy,
        LLMProvider,
        effective_compression_pair,
    )

    if not config.enabled or not config.upstream_servers:
        return [], []

    groups: dict[str, dict[str, set[str]]] = {}
    missing_llm_sites: set[str] = set()

    def add(endpoint: str, model: str, usage: str) -> None:
        groups.setdefault(endpoint, {}).setdefault(model, set()).add(usage)

    scorer = config.relevance_scorer
    if scorer.scorer == "embedding" and scorer.embedding_provider == "ollama":
        add(
            _effective_ollama_base_url(scorer.embedding_base_url, default=""),
            scorer.embedding_model,
            "embedding scorer",
        )

    def collect_llm_site(strategy: Any, llm: Any, usage: str) -> None:
        if strategy != CompressionStrategy.LLM_SUMMARY:
            return
        if llm is None:
            missing_llm_sites.add(usage)
        elif llm.provider == LLMProvider.OLLAMA:
            add(
                _effective_ollama_base_url(llm.base_url, default=_DEFAULT_OLLAMA_BASE_URL),
                llm.model,
                usage,
            )

    for server_name, server in config.upstream_servers.items():
        server_strategy, _ = effective_compression_pair(server, None, config)
        server_usage = f"server {server_name!r}"
        collect_llm_site(server_strategy, server.llm, server_usage)

        for tool_name, override in server.tool_overrides.items():
            # A tool override unrelated to compression/LLM inherits the
            # already-collected server dependency and needs no duplicate site.
            if override.compression is None and override.llm is None:
                continue
            tool_strategy, _ = effective_compression_pair(server, override, config)
            tool_llm = override.llm or server.llm
            collect_llm_site(
                tool_strategy,
                tool_llm,
                f"server {server_name!r} tool {tool_name!r}",
            )

    dependencies = [
        _OllamaDependency(
            base_url=base_url,
            model_usages=tuple(
                (model, tuple(sorted(usages))) for model, usages in sorted(group.items())
            ),
        )
        for base_url, group in sorted(groups.items())
    ]
    return dependencies, sorted(missing_llm_sites)


def _ollama_model_key(model: str) -> str:
    """Canonicalize Ollama's implicit ``:latest`` tag for inventory matching.

    The configured name is otherwise compared verbatim — the runtime sends it
    as written, so doctor must not repair (e.g. whitespace-strip) a name the
    server would reject.
    """
    tail = model.rsplit("/", 1)[-1]
    return model if ":" in tail else f"{model}:latest"


async def _probe_ollama_dependencies(
    dependencies: list[_OllamaDependency], timeout: int
) -> list[_OllamaProbeResult]:
    """Read each unique Ollama model inventory once, concurrently."""
    # HTTP clients import at call time in this module (see the httpx2 sites);
    # the CLI's own load path must not require one.
    import httpx

    def failure(dependency: _OllamaDependency, exc: Exception) -> _OllamaProbeResult:
        # By type, never the message: httpx errors embed the normalized request
        # URL, userinfo and query included (#1079).
        return _OllamaProbeResult(
            dependency, error=_probe_failure_message(_root_cause_exc(exc), None)
        )

    async def probe(client: httpx.AsyncClient, dependency: _OllamaDependency) -> _OllamaProbeResult:
        inventory_url = f"{dependency.base_url}/api/tags"
        try:
            # httpx timeouts are per phase (connect/read/...); this outer
            # deadline is the whole-request bound ``--timeout`` promises, so a
            # trickling inventory body cannot stall doctor past it. Streaming
            # with a byte cap keeps a fast oversized body from exhausting
            # memory before JSON validation would reject it.
            async with asyncio.timeout(timeout):
                # Identity encoding + raw-byte accounting: aiter_bytes()
                # transparently DECOMPRESSES, so a compression bomb would
                # materialize its decoded size before any cap applied to the
                # decoded chunks could reject it. Counting wire bytes bounds
                # memory; a server that compresses anyway just fails JSON
                # parsing below.
                async with client.stream(
                    "GET", inventory_url, headers={"Accept-Encoding": "identity"}
                ) as response:
                    if not 200 <= response.status_code < 300:
                        return _OllamaProbeResult(dependency, error=f"HTTP {response.status_code}")
                    body = bytearray()
                    async for chunk in response.aiter_raw():
                        body += chunk
                        if len(body) > _OLLAMA_INVENTORY_MAX_BYTES:
                            return _OllamaProbeResult(
                                dependency,
                                error="inventory response exceeds "
                                f"{_OLLAMA_INVENTORY_MAX_BYTES} bytes",
                            )
        except Exception as exc:  # external endpoint boundary; doctor must render, not crash
            return failure(dependency, exc)

        try:
            payload = json.loads(bytes(body))
        except ValueError:
            return _OllamaProbeResult(dependency, error="returned invalid JSON")
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return _OllamaProbeResult(dependency, error="returned invalid model inventory")

        available: set[str] = set()
        for entry in models:
            if not isinstance(entry, dict):
                return _OllamaProbeResult(dependency, error="returned invalid model inventory")
            name = entry.get("name") or entry.get("model")
            if not isinstance(name, str):
                return _OllamaProbeResult(dependency, error="returned invalid model inventory")
            available.add(_ollama_model_key(name))
        return _OllamaProbeResult(dependency, frozenset(available))

    try:
        async with httpx.AsyncClient(timeout=float(timeout), follow_redirects=False) as client:
            return list(await asyncio.gather(*(probe(client, dep) for dep in dependencies)))
    except Exception as exc:
        # Client construction/teardown can raise before any probe runs (e.g.
        # an invalid SSL_CERT_FILE); render it as endpoint FAILs, not a crash.
        return [failure(dependency, exc) for dependency in dependencies]


def _ollama_check_id(base_url: str) -> str:
    """Stable endpoint check ID derived from the credential-STRIPPED URL.

    Hashing the raw URL would publish a truncated digest of the credentials
    in ``--json`` — enough for an offline password-guessing verifier once the
    host is known. Two endpoints differing only by userinfo therefore share
    an ID; the caller appends a use-site digest to disambiguate.
    """
    stripped = _OllamaEndpoint.parse(base_url).stripped
    digest = hashlib.sha256(stripped.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    return f"ollama_endpoint:{digest}"


def _ollama_next_action(base_url: str, missing_models: list[str]) -> str:
    endpoint = _OllamaEndpoint.parse(base_url)
    if not endpoint.valid:
        # An empty/relative/hostless/badly-ported URL never reaches a server;
        # "ollama serve" or "ollama pull" cannot fix it.
        return f"set a valid base_url for this endpoint; see {_OLLAMA_SETUP_DOC}"
    # Prose branches, not commands, so config-derived values must be
    # display-escaped here (the render loop deliberately prints next_action
    # raw — every other one is a literal template or goes through
    # _shell_join, which refuses hostile characters).
    target = f" serves model(s) {_disp(', '.join(missing_models))}" if missing_models else ""
    if not endpoint.loopback:
        return f"verify the remote Ollama host{target}; see {_OLLAMA_SETUP_DOC}"
    if not endpoint.default_local:
        # Plain `ollama serve` / `ollama pull` target the CLI default
        # (http://127.0.0.1:11434), not this endpoint.
        display = _disp(_diagnostic_url(endpoint.raw))
        return f"verify the local Ollama at {display}{target}; see {_OLLAMA_SETUP_DOC}"
    return (
        _shell_join(["ollama", "pull", missing_models[0]])
        if missing_models
        else _shell_join(["ollama", "serve"])
    )


def _known_retrieval_mode(value: Any) -> str:
    from memtomem_stm.surfacing.rrf_profile import RETRIEVAL_MODES

    return value if isinstance(value, str) and value in RETRIEVAL_MODES else "unrecognized"


def _runtime_profile_doctor_checks(profile: Any) -> list[tuple[str, str, str, str, str | None]]:
    """Translate the additive core runtime profile into stable doctor checks."""
    if not isinstance(profile, dict):
        return [
            (
                "ltm_runtime_profile",
                "ltm runtime profile",
                "WARN",
                "connected core does not expose runtime_profile schema 1",
                "upgrade memtomem core, then restart the LTM/daemon",
            )
        ]
    if profile.get("config_state") != "ok":
        return [
            (
                "ltm_runtime_profile",
                "ltm runtime profile",
                "FAIL",
                "core could not read its effective configuration",
                "run `mm status` in the LTM environment and repair its config",
            )
        ]

    checks: list[tuple[str, str, str, str, str | None]] = []
    dependencies = profile.get("dependencies")
    dependencies = dependencies if isinstance(dependencies, dict) else {}
    fastembed = dependencies.get("fastembed")
    kiwi = dependencies.get("kiwipiepy")
    missing = profile.get("missing_extras")
    missing = missing if isinstance(missing, list) else []
    if "onnx" in missing or (
        isinstance(fastembed, dict)
        and fastembed.get("required_for")
        and not fastembed.get("available")
    ):
        checks.append(
            (
                "ltm_dependencies",
                "ltm dependencies",
                "FAIL",
                "fastembed is required by the active embedding/rerank config but is not installed",
                "install `memtomem[onnx]` in the LTM server environment and restart it",
            )
        )
    elif "korean" in missing or (
        isinstance(kiwi, dict) and kiwi.get("required_for") and not kiwi.get("available")
    ):
        checks.append(
            (
                "ltm_dependencies",
                "ltm dependencies",
                "WARN",
                "kiwipiepy tokenizer is configured but its extra is not installed",
                "install `memtomem[korean]` in the LTM server environment",
            )
        )
    else:
        checks.append(
            ("ltm_dependencies", "ltm dependencies", "PASS", "required extras available", None)
        )

    search = profile.get("search")
    configured_mode = search.get("configured_mode") if isinstance(search, dict) else None
    effective_mode = (
        search.get("effective_mode", configured_mode) if isinstance(search, dict) else None
    )
    if effective_mode == "disabled":
        checks.append(
            (
                "ltm_retrieval_mode",
                "ltm retrieval mode",
                "FAIL",
                "effective retrieval mode is disabled",
                "enable a working dense embedding provider, then re-index vectors",
            )
        )
    elif effective_mode == "bm25_only" and configured_mode != "bm25_only":
        checks.append(
            (
                "ltm_retrieval_mode",
                "ltm retrieval mode",
                "FAIL",
                # The mode Core named only when it is one it can name: the
                # profile is judged raw, so the value itself is untrusted (#1082).
                f"configured mode {_known_retrieval_mode(configured_mode)} degraded to "
                "effective mode bm25_only",
                "restore the configured dense embedding provider, then re-index vectors",
            )
        )
    elif effective_mode == "bm25_only":
        checks.append(
            (
                "ltm_retrieval_mode",
                "ltm retrieval mode",
                "WARN",
                "intentional BM25-only configuration; semantic surfacing is unavailable",
                "enable a dense embedding provider and re-index vectors for semantic retrieval",
            )
        )
    # A tuple, not a set: the raw profile is judged, and an unhashable mode
    # (a JSON list) must fall through to "not recognized", not raise.
    elif effective_mode in ("hybrid", "dense_only"):
        checks.append(
            ("ltm_retrieval_mode", "ltm retrieval mode", "PASS", str(effective_mode), None)
        )
    else:
        checks.append(
            (
                "ltm_retrieval_mode",
                "ltm retrieval mode",
                "WARN",
                "runtime profile did not report a recognized retrieval mode",
                None,
            )
        )
    return checks


# What the row can miss, stated at the end of each detail that reports on
# commands (the settings-read failure has none to report). Recognition is a
# search of the command text (``hook_registration.is_candidate``), and what it
# misses cannot be listed from that text, so the limit is said instead (#1457).
_HOOK_REGISTRATION_SCOPE = (
    "STM hooks are recognized from the command text by a heuristic, so one behind a wrapper "
    "script or spelled with shell syntax can be missed; project, local and managed Claude "
    "Code settings are not read"
)


def _doctor_hook_registration_check(check: Callable[..., None]) -> None:
    """``hook_registration``: Claude Code hook commands that keep hook
    compression from replacing output (#1437, #1443).

    ``mms hook`` replaces Bash output only when its ``--host`` is ``claude``.
    This reads the PostToolUse handlers in the file ``mms hook install --host
    claude`` writes and reports, by location, the STM hook commands that lack
    it, that do not run the hook, or that it cannot read safely
    (:mod:`memtomem_stm.cli.hook_registration`). Command text is never shown:
    inline assignments can carry credentials.

    Not gated on compression being enabled: the hook process's environment
    cannot be established from here, and ``--host claude`` is the right
    registration for Claude Code either way. WARN only, like the other hook
    checks; no row when the file holds no command recognized as STM's hook.

    A PASS covers the recognized commands only. Recognition is a heuristic, and
    a hook it does not find (a wrapper script, some shell spellings) is not counted,
    so a detail that reports on commands ends with that limit (#1457).
    """
    from memtomem_stm.cli import hook_hosts
    from memtomem_stm.cli.hook_cmd import host_authorizes_replacement
    from memtomem_stm.cli.hook_registration import (
        NOT_PLAIN,
        WINDOWS_SHELL,
        inspect_hook_registration,
        is_candidate,
        running_on_windows,
    )

    label = "hook registration"
    try:
        path, handlers = hook_hosts.claude_post_tool_handlers()
    except Exception as exc:
        detail, action = _hook_settings_read_failure(exc)
        check(
            "hook_registration",
            label,
            "WARN",
            f"{detail}; STM hook registrations were not checked",
            action,
        )
        return
    if not handlers:
        return
    windows = running_on_windows()
    readings = [
        (location, inspect_hook_registration(handler, windows=windows))
        for location, handler in handlers
        if is_candidate(handler)
    ]
    if not readings:
        return
    checked = [(loc, r) for loc, r in readings if not r.not_checked]
    stopped = [loc for loc, r in checked if not r.runs_bridge]
    lacking = [
        loc for loc, r in checked if r.host is not None and not host_authorizes_replacement(r.host)
    ]
    lacking_set = set(lacking)
    passing = [loc for loc, r in checked if r.runs_bridge and loc not in lacking_set]
    shell_syntax = [loc for loc, r in readings if r.not_checked == NOT_PLAIN]
    # Shell form on Windows is never read, so even install's own output lands
    # here. It still WARNs, because nothing was verified, but with advice that
    # fits: rewriting it as plain words would not make it checkable.
    windows_shell = [loc for loc, r in readings if r.not_checked == WINDOWS_SHELL]
    other = [
        f"{loc} ({r.not_checked})"
        for loc, r in readings
        if r.not_checked and r.not_checked not in (NOT_PLAIN, WINDOWS_SHELL)
    ]
    where = f"in {path}; {_HOOK_REGISTRATION_SCOPE}"
    if not (stopped or lacking or shell_syntax or windows_shell or other):
        check(
            "hook_registration",
            label,
            "PASS",
            f"STM hook commands: {len(passing)} recognized, all passing --host claude to "
            f"mms hook — {where}",
        )
        return
    problems = []
    steps = []
    if stopped:
        problems.append(
            f"{len(stopped)} not running the hook (--help, a usage error or a subcommand): "
            + ", ".join(stopped)
        )
        steps.append("fix the arguments of the commands that do not run the hook")
    if lacking:
        problems.append(
            f"{len(lacking)} without --host claude, so hook compression, if enabled, "
            "never replaces their output: " + ", ".join(lacking)
        )
        steps.append(
            "add --host claude where Claude Code routing is intended (or make the last "
            "--host claude), before any standalone --, keeping each command's other settings"
        )
    if shell_syntax:
        problems.append(
            f"{len(shell_syntax)} not checked because of shell syntax (quotes, $, ~, # or "
            "operators): " + ", ".join(shell_syntax)
        )
        steps.append(
            "check the commands with shell syntax by hand, or spell them as plain words "
            "where that keeps their behavior (e.g. an absolute path instead of $HOME or ~)"
        )
    if windows_shell:
        problems.append(
            f"{len(windows_shell)} in shell form, which is not checked on Windows (Claude "
            "Code may run it under Git Bash or PowerShell): " + ", ".join(windows_shell)
        )
        steps.append(
            "check by hand that each Windows shell-form command runs mms hook with --host claude"
        )
    if other:
        problems.append(
            f"{len(other)} not checked (an unknown launcher or an unsupported handler "
            "field): " + ", ".join(other)
        )
        steps.append("check the other not-checked commands by hand")
    check(
        "hook_registration",
        label,
        "WARN",
        f"STM hook commands: {'; '.join(problems)} — {where}",
        "; then ".join(steps),
    )


def _hook_settings_read_failure(exc: Exception) -> tuple[str, str]:
    """``(detail, next action)`` for a Claude Code settings file doctor could not
    read. Messages are never shown: they can quote the path's directory."""
    from memtomem_stm.cli import hook_hosts

    if isinstance(exc, hook_hosts.HookConfigLocationUnknown):
        return (
            "CLAUDE_CONFIG_DIR does not name a usable directory",
            "set CLAUDE_CONFIG_DIR to an absolute directory, or unset it",
        )
    if isinstance(exc, hook_hosts.HookConfigNotRegularFile):
        return (
            "the Claude Code user settings path is not a regular file",
            "replace it with the settings JSON file, then rerun mms doctor",
        )
    if isinstance(exc, hook_hosts.HookConfigNotAnObject):
        return (
            "the Claude Code user settings are valid JSON but not an object",
            "make the settings file's top level a JSON object, then rerun mms doctor",
        )
    kind = type(exc.__cause__ or exc).__name__
    return (
        f"the Claude Code user settings could not be read ({kind})",
        "make the Claude Code settings file readable and valid JSON, then rerun mms doctor",
    )


def _without_hook_flags(fn: Callable[..., None]) -> Callable[..., None]:
    """Run *fn* with no hook runtime flags in effect (#1537).

    Doctor's builds of its own environment must not pick up the flags of a
    hook call it runs inside (an embedder); its build of the hook's
    configuration applies the command's flags itself. The caller's scope is
    back in effect when *fn* returns."""
    from memtomem_stm.cli.host_runtime import hook_flags_scope

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        with hook_flags_scope({}):
            return fn(*args, **kwargs)

    return wrapper


@cli.command()
@click.option(
    "--config",
    "config_path",
    default=None,
    show_default=str(_DEFAULT_CONFIG),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON for scripting.",
)
@click.option(
    "--timeout",
    default=10,
    show_default=True,
    type=click.IntRange(min=1),
    help="Per-connection probe timeout in seconds.",
)
@click.option(
    "--measure-ltm",
    is_flag=True,
    help=(
        "Actively run five synthetic searches against an existing shared daemon "
        "to refresh warm-LTM latency advice. Never starts a missing daemon."
    ),
)
@_without_hook_flags
def doctor(
    config_path: str | None,
    *,
    as_json: bool = False,
    timeout: int = 10,
    measure_ltm: bool = False,
) -> None:
    """Diagnose the proxy setup end-to-end (passive unless measuring LTM).

    Runs the existing status/health/config checks as one PASS/WARN/FAIL
    report with a next action per failing check: a command to copy and run,
    or an edit to make by hand. Exit code is 1
    when any check FAILs; WARN-only runs exit 0 — `mms doctor` passing is
    the quickstart success gate, so it must be scriptable. `health` stays
    the always-exit-0 inspection command; strict config linting stays in
    `mms config validate`. The default never modifies state or runs a search.
    ``--measure-ltm`` explicitly authorizes read-only synthetic searches against
    an already running daemon; it still never edits configuration or LTM data.
    An explicit ``--config`` also steers the STMConfig-backed checks (LTM /
    surfacing), not just the proxy-file checks (#839), unless doctor's build
    of the hook's configuration selects the hook's daemon: those checks then
    use that build, made from doctor's environment (not the host's), which
    ``--config`` does not reach (#1485), with the options of the STM hook
    command in Claude Code's user settings applied when they hold exactly one
    that ``mms hook install`` owns, no other handler that may run the hook,
    and doctor is not on Windows (#1494).
    """
    resolved_cfg = resolve_cli_config_path(config_path)
    config_path = resolved_cfg.path
    path = Path(config_path)
    resolved, present, reading_error = _cli_config_reading(path)
    # Only the path token needs shell-safe rendering; the surrounding hints are
    # templates with literal ``<name>``/``<prefix>`` metavariables that must not
    # be quoted, so quote just the path (platform-aware) rather than the whole
    # command. ``_shell_join`` on a one-item list yields the correctly-quoted
    # token for the native shell (cmd.exe vs POSIX).
    cfg_arg = f"--config {_shell_join([str(resolved)])}"
    # Not without the option: the rest of the template would then run as it is,
    # on the default config.
    note_command(cfg_arg, f"--config {_HINT_UNRENDERABLE}")

    checks: list[dict[str, Any]] = []

    def check(
        check_id: str, label: str, status: str, detail: str, next_action: str | None = None
    ) -> None:
        checks.append(
            {
                "id": check_id,
                "label": label,
                "status": status,
                "detail": detail,
                "next_action": next_action,
            }
        )

    servers_payload: dict[str, Any] | None = None
    surfacing_status: dict[str, Any] | None = None
    hook_build: _HookBuild | None = None

    # 1. config file exists — every later check reads it, so FAIL
    # short-circuits the report instead of cascading noise. The detail names
    # which source picked the file (#848): with no flag typed the env var
    # governs, so a transcript must say what was actually checked. A
    # ``default_map``-mapped value reports "--config" — Click counts it as an
    # explicit parameter source, and so does ``_explicit_config_path``.
    # The env label renders the canonical spelling even when a
    # case-equivalent variable or the bare MEMTOMEM_STM_PROXY payload named
    # the file — the resolver honors every spelling settings does.
    source_label = {
        "flag": "from --config",
        "env": f"from {_CONFIG_PATH_ENV}",
        "default": "default",
    }[resolved_cfg.source]
    if reading_error is not None:
        # The CLI's check of the path failed (#1654): the OS could not examine
        # it, as the server reads it unreadable (#1638), or it could not be
        # resolved after it was examined.
        from memtomem_stm.proxy.config import config_load_error_summary

        check(
            "config_file",
            "config file",
            "FAIL",
            f"cannot be examined: {resolved} ({source_label}): "
            f"{config_load_error_summary(reading_error)}",
            f"mms config validate {cfg_arg}",
        )
    elif not present:
        check(
            "config_file",
            "config file",
            "FAIL",
            f"not found: {resolved} ({source_label})",
            "mms init",
        )
    else:
        check("config_file", "config file", "PASS", f"{resolved} ({source_label})")

        # 2. JSON validity — mirrors `mms config validate`'s parse guard
        # (NOT `_load`, which SystemExits with its own styled message).
        data: dict[str, Any] | None = None
        try:
            loaded = json.loads(read_regular_text(resolved))
            if isinstance(loaded, dict):
                data = loaded
                check("config_json", "config JSON", "PASS", "parses as an object")
            else:
                check(
                    "config_json",
                    "config JSON",
                    "FAIL",
                    f"root must be a JSON object, got {type(loaded).__name__}",
                    f"mms config validate {cfg_arg}",
                )
        # Rendered from known values (#1089): a JSON error's ``msg`` can quote
        # the offending character, and an OS or decode error's text carries
        # the path or the bytes. `config validate` shows the full detail.
        except json.JSONDecodeError as exc:
            check(
                "config_json",
                "config JSON",
                "FAIL",
                f"invalid JSON at line {exc.lineno} column {exc.colno}",
                f"mms config validate {cfg_arg}",
            )
        except UnicodeDecodeError:
            check(
                "config_json",
                "config JSON",
                "FAIL",
                "not valid UTF-8",
                f"mms config validate {cfg_arg}",
            )
        except RecursionError:
            # Not a ValueError, so it escaped as a traceback (#1139).
            check(
                "config_json",
                "config JSON",
                "FAIL",
                "invalid JSON: nested too deeply to parse (RecursionError)",
                f"mms config validate {cfg_arg}",
            )
        except ValueError:
            # After ``JSONDecodeError`` / ``UnicodeDecodeError`` (both
            # ValueErrors): the plain one ``json.loads`` raises for an integer
            # literal past ``sys.get_int_max_str_digits()`` (#1179).
            check(
                "config_json",
                "config JSON",
                "FAIL",
                "invalid JSON: a value could not be parsed (ValueError)",
                f"mms config validate {cfg_arg}",
            )
        except OSError as exc:
            check(
                "config_json",
                "config JSON",
                "FAIL",
                f"cannot read file: {exception_summary(exc)}",
                f"mms config validate {cfg_arg}",
            )

        if data is not None:
            from memtomem_stm.cli.host_bypass import codex_extra_servers, codex_registration_detail

            codex_extras = codex_extra_servers(Path.cwd(), known=())
            if codex_extras:
                check(
                    "codex_extra_servers",
                    "Codex MCP servers",
                    "WARN",
                    codex_registration_detail(codex_extras),
                    "inspect in Codex; register with `mms add ... --validate` if needed, "
                    "then disable the direct copy in its host",
                )
            # Advisory only: these remain direct host registrations (#1269).
            # The shared probe prints a stderr note on failure. An empty result
            # is not evidence of complete coverage, so do not emit a PASS row.
            plugin_bypass = _plugin_bypass_servers(Path.cwd())
            if plugin_bypass:
                caveat = _disables_unread_caveat(plugin_bypass)
                check(
                    "plugin_bypass",
                    "plugin MCP servers",
                    "WARN",
                    f"{len(plugin_bypass)} Claude Code plugin MCP server(s) bypass STM: "
                    + ", ".join(row.runtime_name for row in plugin_bypass)
                    + ("" if caveat is None else f"; `/mcp` disables not read: {caveat}"),
                    "register with `mms add ... --validate`, then disable the plugin's "
                    "copy in `/mcp`; see docs/cli.md#claude-code-plugin-servers",
                )

            # 3. schema validation — the same startup-aware read `status`,
            # `list` and `health` warn through, so a rejected whole proxy env
            # block FAILs here too. Its error names locations and error types
            # only, never input values. Here it FAILs (the server falls back
            # to env/defaults or cannot start) but does NOT short-circuit: the
            # transport/prefix/probe checks operate on the raw dicts and stay
            # meaningful.
            runtime = _runtime_proxy_read(path, config_path)
            # Every server-shaped check below reads the EFFECTIVE map, not the
            # file's: MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__* can add or
            # override upstreams, and those are the ones the server would
            # serve — reporting "no upstream servers configured" over an
            # env-supplied one is the same doctor-disagrees-with-runtime defect
            # as #831 itself. `health` picks its probe set the same way.
            effective = _effective_upstreams(data, runtime)
            effective_config = effective.config
            effective_data = effective.data
            servers = effective.servers
            if runtime.error:
                # A startup-rejected environment leaves the file itself
                # valid, so `config validate` would pass; point at the
                # variables instead.
                schema_next = (
                    "unset or fix the MEMTOMEM_STM_* variable(s) named above"
                    if runtime.startup_error
                    else f"mms config validate {cfg_arg}"
                )
                check(
                    "config_schema",
                    "config schema",
                    "FAIL",
                    f"{_runtime_config_warning(runtime)}: {runtime.error}",
                    schema_next,
                )
            elif effective.snapshot_error:
                # `data` was read before the runtime read, so a file edited in
                # between can validate there and fail here. Judge the snapshot
                # the later checks actually use.
                check(
                    "config_schema",
                    "config schema",
                    "FAIL",
                    f"{_CONFIG_INVALID_WARNING}: {effective.snapshot_error}",
                    f"mms config validate {cfg_arg}",
                )
            else:
                check("config_schema", "config schema", "PASS", "valid")

            # 4. proxy enabled — upstream tools are only registered inside the
            # `config.proxy.enabled` gate, so a disabled proxy probes green per
            # server while advertising none of them to clients (#831). Shared
            # inert-state predicate with `mms config validate` and the runtime
            # load advisory, evaluated against the env-overlaid document —
            # a reconstruction of what the server resolves, including the
            # JSON-decoding pydantic-settings applies to complex fields (#834).
            if effective_config is not None:
                from memtomem_stm.proxy.config import _upstream_inert_state

                inert = _upstream_inert_state(effective_data, enabled=effective_config.enabled)
                # `resolved` is argv-derived: a path carrying CR/LF would forge
                # an extra `next:` line, which is why `next_action` may only be
                # a literal or a `_shell_join` render (see the render comment).
                # An unsafe path takes the whole hint with it — leaving the
                # prose around the diagnostic would hand the user a line that
                # still starts with a runnable word (`set ...`). Both hints are
                # edit-this-file instructions, not commands, so they lead with
                # `#`: a pasted `next:` line must never *do* anything.
                path_hint = _shell_join([str(resolved)])
                unrenderable = path_hint == _HINT_UNRENDERABLE
                if inert is None and servers:
                    check(
                        "proxy_enabled",
                        "proxy enabled",
                        "PASS",
                        # Only the gate is proven here — whether a given server
                        # then yields tools is what `upstream: <name>` reports.
                        "enabled — the proxy advertises its upstream servers' tools",
                    )
                elif inert == "default":
                    check(
                        "proxy_enabled",
                        "proxy enabled",
                        "FAIL",
                        f'proxy disabled — "enabled" is unset (defaults to false); '
                        f"{len(servers)} configured upstream server(s) will NOT be "
                        "advertised to MCP clients",
                        _HINT_UNRENDERABLE
                        if unrenderable
                        else f'# add "enabled": true to {path_hint}  '
                        '(or "enabled": false to pin control-only mode)',
                    )
                elif inert == "explicit":
                    check(
                        "proxy_enabled",
                        "proxy enabled",
                        "WARN",
                        f"proxy explicitly disabled — {len(servers)} configured upstream "
                        "server(s) are not advertised (control-only mode)",
                        _HINT_UNRENDERABLE
                        if unrenderable
                        else f'# set "enabled": true in {path_hint}  '
                        "(if upstream tools should be served)",
                    )

            if servers:
                # 5. per-transport required fields — shared with `add`
                # VAL-3/VAL-4 via `_transport_field_error`.
                transport_problems = [
                    f"{n}: {terr}"
                    for n, cfg in servers.items()
                    if (
                        terr := _transport_field_error(
                            str(cfg.get("transport", "stdio") or "stdio"),
                            str(cfg.get("command", "") or ""),
                            str(cfg.get("url", "") or ""),
                        )
                    )
                ]
                if transport_problems:
                    check(
                        "server_transports",
                        "server transports",
                        "FAIL",
                        "; ".join(transport_problems),
                        f"mms remove <name> {cfg_arg}  "
                        "# then re-add with --command (stdio) or --url (sse/http)",
                    )
                else:
                    check(
                        "server_transports",
                        "server transports",
                        "PASS",
                        f"{len(servers)} server(s) have their required connection fields",
                    )

                # 6. prefixes — same shared validators the runtime load path
                # uses (`proxy/prefixes.py`), so doctor can't disagree with
                # what the server would refuse.
                prefix_map = {n: str(cfg.get("prefix", "") or "") for n, cfg in servers.items()}
                prefix_problems = []
                empty = prefixes.empty_prefix_keys(prefix_map)
                if empty:
                    prefix_problems.append(f"empty prefix: {', '.join(empty)}")
                collisions = prefixes.prefix_collisions(prefix_map)
                if collisions:
                    prefix_problems.append(prefixes.format_collision_error(collisions))
                if prefix_problems:
                    check(
                        "prefixes",
                        "prefixes",
                        "FAIL",
                        "; ".join(prefix_problems),
                        f"mms remove <name> {cfg_arg}  # then re-add with a unique --prefix",
                    )
                else:
                    check("prefixes", "prefixes", "PASS", "unique and non-empty")

                # 7. staged probe per server — the shared StagedProbeResult
                # `health` renders; doctor adds the per-stage next action.
                results = asyncio.run(_probe_servers(servers, timeout))
                servers_payload = {n: r.as_dict() for n, r in results.items()}
                for n, r in results.items():
                    if r.connected and r.nonconforming_tools:
                        # Reachable, but the proxy refuses some of what it lists
                        # (#1090); a WARN is where an operator looks for why a
                        # tool is missing. Count only — the names are the
                        # untrusted text the refusal keeps out of reports.
                        check(
                            f"upstream:{n}",
                            f"upstream: {n}",
                            "WARN",
                            f"{r.tools} tool(s){r.nonconforming_note}",
                            "ask the upstream's maintainer to rename those tools; "
                            "STM does not proxy them",
                        )
                        continue
                    if r.connected:
                        check(f"upstream:{n}", f"upstream: {n}", "PASS", f"{r.tools} tool(s)")
                        continue
                    detail = f"failed after '{r.stage.display()}' — {r.error}"
                    timed_out = (r.error or "").startswith("timeout")
                    if (
                        r.transport == "stdio"
                        and r.stage is ProbeStage.CONFIGURED
                        and not timed_out
                    ):
                        # Transport-neutral stage names; the child-process
                        # detail is stdio-only rendering, not a stage.
                        detail += " (stdio child process did not start)"
                        command = str(servers[n].get("command", ""))
                        next_cmd = (
                            _shell_join(["where.exe", command])
                            if os.name == "nt"
                            else _shell_join(["command", "-v", command])
                        )
                    elif timed_out:
                        next_cmd = f"mms health --timeout {max(30, timeout)} {cfg_arg}"
                    else:
                        next_cmd = f"mms health {cfg_arg}"
                    check(f"upstream:{n}", f"upstream: {n}", "FAIL", detail, next_cmd)

                # 7b. What the configured description cap does to those tools.
                # Advisory only: a cap that truncates is a choice, but a cap
                # that truncates unknowingly — or that a raised global does not
                # widen, because the two compose as min(server, global) — is
                # the silent failure (#1015). Guarded on the effective config
                # for the same reason ``path_hint`` is defined under it.
                if effective_config is not None:
                    from memtomem_stm.cli.description_diagnostics import (
                        description_budget_doctor_checks,
                    )

                    for desc_check in description_budget_doctor_checks(
                        effective_config, results, path_hint=path_hint
                    ):
                        check_id, label, status, detail, action = desc_check
                        check(
                            check_id,
                            label,
                            status,
                            detail,
                            _HINT_UNRENDERABLE if action and unrenderable else action,
                        )
            else:
                check(
                    "upstreams",
                    "upstreams",
                    "WARN",
                    "no upstream servers configured",
                    f"mms add <name> --prefix <prefix> --command <command> {cfg_arg}",
                )

            # Active model endpoints. This remains passive: Ollama's model
            # inventory is a read-only GET, and doctor never runs inference or
            # pulls a missing model. Only a schema-valid effective config can
            # launch these probes.
            if effective_config is not None:
                ollama_dependencies, missing_llm_sites = _collect_ollama_dependencies(
                    effective_config
                )
                if missing_llm_sites:
                    check(
                        "llm_compression_config",
                        "LLM compression",
                        "FAIL",
                        "llm_summary has no effective llm block at: "
                        + ", ".join(missing_llm_sites),
                        f"add an llm block; see {_OLLAMA_SETUP_DOC}",
                    )

                if ollama_dependencies:
                    ollama_probes = asyncio.run(
                        _probe_ollama_dependencies(ollama_dependencies, timeout)
                    )
                    # Render in credential-independent order (the collection
                    # order sorts by the raw, credential-bearing URL).
                    ollama_probes.sort(
                        key=lambda p: (
                            _ollama_check_id(p.dependency.base_url),
                            p.dependency.usages,
                        )
                    )
                    uncredentialed_id_counts: dict[str, int] = {}
                    for ollama_probe in ollama_probes:
                        endpoint = _OllamaEndpoint.parse(ollama_probe.dependency.base_url)
                        if not endpoint.has_credential_part:
                            base_id = _ollama_check_id(ollama_probe.dependency.base_url)
                            uncredentialed_id_counts[base_id] = (
                                uncredentialed_id_counts.get(base_id, 0) + 1
                            )
                    for probe in ollama_probes:
                        dependency = probe.dependency
                        display_url = _diagnostic_url(dependency.base_url)
                        usages = ", ".join(dependency.usages)
                        check_id = _ollama_check_id(dependency.base_url)
                        # A credentialed endpoint carries its use-site suffix
                        # from FIRST publication (userinfo presence, not a
                        # later collision, triggers it) so a twin appearing or
                        # disappearing never flips an existing ID — including
                        # an UNCREDENTIALED sibling's bare base ID, which is
                        # already distinct from every suffixed credentialed ID
                        # and so only needs a suffix when multiple
                        # uncredentialed identities themselves collide (a
                        # URL-normalization edge). The digest is full-length:
                        # a use site names exactly one endpoint, so full
                        # sha256 makes the suffix unique — 8-hex prefixes
                        # provably collide (e.g. the sites "server '39153'" /
                        # "server '74347'").
                        if (
                            _OllamaEndpoint.parse(dependency.base_url).has_credential_part
                            or uncredentialed_id_counts.get(check_id, 0) > 1
                        ):
                            site_digest = hashlib.sha256(
                                "|".join(dependency.usages).encode("utf-8", errors="surrogatepass")
                            ).hexdigest()
                            check_id = f"{check_id}-{site_digest}"
                        if probe.error:
                            check(
                                check_id,
                                "Ollama endpoint",
                                "FAIL",
                                f"{display_url}/api/tags: {probe.error}; used by {usages}; "
                                f"see {_OLLAMA_SETUP_DOC}",
                                _ollama_next_action(dependency.base_url, []),
                            )
                            continue

                        missing = [
                            (model, model_usages)
                            for model, model_usages in dependency.model_usages
                            if _ollama_model_key(model) not in probe.available_models
                        ]
                        if missing:
                            described = ", ".join(
                                f"{model} (used by {', '.join(model_usages)})"
                                for model, model_usages in missing
                            )
                            check(
                                check_id,
                                "Ollama endpoint",
                                "FAIL",
                                f"{display_url}: missing model(s): {described}; "
                                f"see {_OLLAMA_SETUP_DOC}",
                                _ollama_next_action(
                                    dependency.base_url, [model for model, _ in missing]
                                ),
                            )
                        else:
                            check(
                                check_id,
                                "Ollama endpoint",
                                "PASS",
                                f"{display_url}: required model(s) available: "
                                + ", ".join(dependency.models),
                            )

            # Downstream host registration: config + healthy upstreams are
            # insufficient if no MCP client launches this gateway.
            #
            # A host is asked for the canonical name first and, when nothing
            # answers to it anywhere, for the alias that `mms add` and
            # docs/cli.md suggest for shorter composed tool names: advising
            # `mms register` to someone registered that way would add a second
            # entry. An alias hit is a name match, not proof of what the entry
            # launches, and the detail says so.
            #
            # `claude mcp get` starts a registered server before it answers,
            # and that server is this gateway connecting to the upstreams
            # probed above — so each lookup gets the same per-connection
            # timeout. One that still gives no answer (timed out, or could not
            # be run) leaves the registration undetermined, and the row says
            # that instead of advising `mms register`.
            lookup_timeout = max(5, int(timeout))
            host_clis = [
                (label, cli, run)
                for label, cli, run in (
                    ("Codex", "codex", _run_codex_mcp),
                    ("Claude Code", "claude", _run_claude_mcp),
                )
                if shutil.which(cli)
            ]
            registered_with: list[str] = []
            unanswered: list[str] = []
            silent_hosts: set[str] = set()

            def _ask_hosts(name: str, note: str) -> None:
                for label, cli, run in host_clis:
                    if label in silent_hosts:
                        continue
                    argv = [cli, "mcp", "get", name]
                    known = _host_knows_server(run, argv, lookup_timeout)
                    if known:
                        registered_with.append(label + note)
                    elif known is None:
                        # Not asked again: the next name would wait as long.
                        silent_hosts.add(label)
                        unanswered.append(" ".join(argv))

            project_mcp = _read_json_safely(Path.cwd() / ".mcp.json") or {}
            project_servers = project_mcp.get("mcpServers") or {}
            if not isinstance(project_servers, dict):
                project_servers = {}
            _ask_hosts("memtomem-stm", "")
            # A key with no entry behind it is not a registration, under
            # either name.
            if isinstance(project_servers.get("memtomem-stm"), dict):
                registered_with.append("project .mcp.json")
            if not registered_with:
                alias_note = f" (a server named '{_REGISTRATION_ALIAS}')"
                _ask_hosts(_REGISTRATION_ALIAS, alias_note)
                if isinstance(project_servers.get(_REGISTRATION_ALIAS), dict):
                    registered_with.append("project .mcp.json" + alias_note)
            if registered_with:
                check(
                    "host_registration",
                    "host registration",
                    "PASS",
                    ", ".join(registered_with),
                )
            elif unanswered:
                check(
                    "host_registration",
                    "host registration",
                    "WARN",
                    "could not be determined: no answer from "
                    + ", ".join(f"`{command}`" for command in unanswered)
                    + f" (it timed out after {lookup_timeout}s or could not be run)"
                    + (
                        "; `claude mcp get` starts a registered server before it answers, "
                        "so a slow start can run out the wait"
                        if any(command.startswith("claude ") for command in unanswered)
                        else ""
                    ),
                    unanswered[0],
                )
            else:
                check(
                    "host_registration",
                    "host registration",
                    "WARN",
                    "not detected in Codex, Claude Code, or .mcp.json under the name "
                    f"'memtomem-stm' or '{_REGISTRATION_ALIAS}'",
                    f"mms register --client auto {cfg_arg}",
                )

            # 8. cache policy — same condition + shared predicate as
            # `mms config validate` and the runtime load advisory (#658).
            from memtomem_stm.proxy.config import _has_annotation_policy

            cache = data.get("cache")
            cache_enabled = cache.get("enabled", True) if isinstance(cache, dict) else True
            if not cache_enabled:
                check("cache_policy", "cache policy", "PASS", "cache disabled")
            elif _has_annotation_policy(data):
                policy = cache["tool_annotation_policy"] if isinstance(cache, dict) else None
                check("cache_policy", "cache policy", "PASS", f"tool_annotation_policy={policy}")
            else:
                check(
                    "cache_policy",
                    "cache policy",
                    "WARN",
                    "cache.tool_annotation_policy not set — using the 'conservative' "
                    "default (unclassified tools are cached); new configs are created "
                    "with 'strict'",
                    'add "cache": {"tool_annotation_policy": "strict"} to '
                    f'{resolved}  # or "conservative" to pin current behavior',
                )

            # 9. Tuning readiness — read-only.  This is a discoverability
            # hint, not an automatic config mutation; the existing
            # preview/apply boundary remains authoritative in ``mms tune``.
            tuning = _tuning_readiness(runtime)
            ready_tools = tuning["tools"]
            if _tune_config(runtime) is None:
                # Not "no metrics recorded", and not "no database": nothing
                # was read, and ``mms tune`` may still have one to read. The
                # config schema check above carries the failure and its next
                # step.
                check(
                    "tuning",
                    "compression tuning",
                    "PASS",
                    "not checked: the runtime configuration is unavailable",
                )
            elif tuning["ready"]:
                check(
                    "tuning",
                    "compression tuning",
                    "PASS",
                    f"{len(ready_tools)} tool(s) have at least "
                    f"{tuning['sample_threshold']} retained samples; {_tune_window_clause()}",
                    f"mms tune {cfg_arg}",
                )
            elif tuning["available"]:
                check(
                    "tuning",
                    "compression tuning",
                    "PASS",
                    f"collecting per-tool samples (need {tuning['sample_threshold']})",
                )
            else:
                check(
                    "tuning",
                    "compression tuning",
                    "PASS",
                    "no proxy metrics recorded yet",
                )

            # 10. LTM server — never FAIL: LTM is optional, and an unreachable
            # or unconfigured LTM only disables surfacing, not the proxy
            # core. A FAIL here would break the exit-code gate on every
            # fresh install without a memtomem server.
            surfacing_status = _surfacing_bootstrap_status(
                float(timeout),
                measure_ltm=measure_ltm,
                prefer_hook_daemon=True,
                config_path=_explicit_config_path(config_path),
            )
            # Before anything renders the status: never part of ``--json``.
            hook_advice = surfacing_status.pop(_HOOK_ADVICE_KEY, None)
            hook_build = surfacing_status.pop(_HOOK_BUILD_KEY, None)
            standalone_config = surfacing_status.pop(_STANDALONE_CONFIG_KEY, None)
            hook_command = _names_hook_command(surfacing_status)
            ltm = surfacing_status.get("ltm_server")
            view_note = _hook_view_note(surfacing_status.get("hook_view"), ltm)
            view_suffix = f"; {view_note}" if view_note else ""
            if isinstance(ltm, dict) and ltm.get("connected"):
                detail = str(ltm.get("display") or ltm.get("command") or "")
                if ltm.get("version"):
                    detail = f"{detail}, version {ltm['version']}"
                check("ltm", "ltm server", "PASS", f"connectable ({detail}){view_suffix}")
                for runtime_check in surfacing_status.get("runtime_profile_checks", []):
                    check(
                        runtime_check["id"],
                        runtime_check["label"],
                        runtime_check["status"],
                        runtime_check["detail"],
                        runtime_check["next_action"],
                    )

                for rrf_check in surfacing_status.get("rrf_boundary_checks", []):
                    check(
                        rrf_check["id"],
                        rrf_check["label"],
                        rrf_check["status"],
                        rrf_check["detail"],
                        rrf_check["next_action"],
                    )

                feedback_summary = surfacing_status.get("feedback_summary")
                if isinstance(feedback_summary, dict):
                    active = feedback_summary.get("active_diagnostics")
                    supported = feedback_summary.get("diagnostics_recovery_supported", True)
                    if isinstance(active, dict) and active.get("score_scale_mismatch"):
                        check(
                            "ltm_score_scale",
                            "ltm score scale",
                            "FAIL",
                            "core reports a non-RRF score scale while min_score assumes RRF "
                            "(unrecovered score_scale_mismatch episode in the last 7 UTC days)",
                            "set surfacing.scale_gated_min_score=true (default) to suspend the "
                            "RRF-scale filter on core-named non-RRF scales, or adjust/"
                            "remove the context_tools.<tool>.min_score pin keeping it active; "
                            "if the scale is 'rerank', also check surfacing.rerank (default "
                            "false returns RRF scores)",
                        )
                    elif isinstance(active, dict) and active.get("score_ceiling_below_min"):
                        check(
                            "ltm_score_scale",
                            "ltm score scale",
                            "FAIL",
                            "unrecovered score_ceiling_below_min episode in the last 7 UTC days",
                            "possible causes: one retrieval leg not contributing (check "
                            "the dense embedding extras), the legs returning disjoint "
                            "candidates, Core's post-fusion score modifiers or non-baseline "
                            "fusion settings, or min_score pinned above the scale; then run "
                            "a successful warm search",
                        )
                    elif not supported:
                        check(
                            "ltm_score_scale",
                            "ltm score scale",
                            "WARN",
                            "feedback DB predates recovery tracking; daemon initialization will migrate it",
                        )
                    else:
                        check(
                            "ltm_score_scale",
                            "ltm score scale",
                            "PASS",
                            "no active mismatch episode",
                        )
            else:
                if isinstance(ltm, dict) and ltm.get("skipped") == "surfacing_disabled":
                    cause = "surfacing disabled"
                elif isinstance(ltm, dict) and ltm.get("error"):
                    cause = str(ltm["error"])
                else:
                    cause = str(surfacing_status.get("error") or "status unavailable")
                if isinstance(ltm, dict) and ltm.get("ltm_command_missing"):
                    ltm_advice = "correct MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND"
                    if ltm.get("command") == "memtomem-server":
                        ltm_advice = (
                            "install memtomem (`uv tool install memtomem`), or name another "
                            "LTM server in MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND"
                        )
                    ltm_advice += "; see docs/surfacing.md"
                elif isinstance(ltm, dict) and ltm.get("route") == "daemon":
                    ltm_advice = _daemon_command(
                        "status", hook_command=hook_command, config_file=standalone_config
                    )
                else:
                    ltm_advice = (
                        "export MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND=<memtomem-server>"
                        "  # see docs/surfacing.md"
                    )
                # One failed ping of the daemon for the settings doctor
                # resolved is not "surfacing is off": a hook asks for a daemon
                # when it finds none unless ``hook.auto_spawn`` is off, and a
                # hook or client started with other ``MEMTOMEM_STM_*`` settings
                # may have a different fingerprint and so a daemon of its own
                # (not every setting is part of the fingerprint). Every
                # other cause here — surfacing disabled, no LTM command, an
                # unusable key, a daemon that answers without a warm LTM, the
                # direct route — keeps the plain statement.
                daemon_not_reached = (
                    isinstance(ltm, dict)
                    and ltm.get("route") == "daemon"
                    and ltm.get("daemon_reachable") is False
                    and ltm.get("skipped") != "surfacing_disabled"
                    and not ltm.get("ltm_command_missing")
                    and not ltm.get("discovery_key_unusable")
                )
                consequence = (
                    _LTM_DAEMON_NOT_REACHED if daemon_not_reached else _LTM_FEATURES_DISABLED
                )
                check(
                    "ltm",
                    "ltm server",
                    "WARN",
                    f"{cause} — {consequence}{view_suffix}",
                    ltm_advice,
                )

            # 10b. Opportunity log and holdout counts — informational, always
            # PASS, and only once there is something to count, so a fresh
            # install's report is unchanged. Read-only like the rest.
            summary = surfacing_status.get("feedback_summary")
            if isinstance(summary, dict):
                opportunities = int(summary.get("opportunities_total") or 0)
                withheld = int(summary.get("withheld_total") or 0)
                if opportunities or withheld:
                    check(
                        "surfacing_opportunities",
                        "surfacing opportunities",
                        "PASS",
                        f"{opportunities} opportunities logged, "
                        f"{summary.get('events_total') or 0} surfaced, "
                        f"{withheld} withheld (holdout)",
                    )

            # 11. Warm-daemon timeout advice.  Ping telemetry is passive; the
            # optional measurement above is the only path that executes a
            # synthetic search.  These are WARN-only operational checks: an
            # undersized budget degrades surfacing but never breaks proxying.
            if measure_ltm and not isinstance(ltm, dict):
                # The bootstrap raised (while loading the configuration or
                # later, even after measuring); the ``ltm`` row above already
                # renders its sanitized error, and no result survives.
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm result unavailable: the surfacing status could not be "
                    "read (see the ltm server row)",
                    "see the ltm server row",
                )
            elif (
                measure_ltm and isinstance(ltm, dict) and ltm.get("skipped") == "surfacing_disabled"
            ):
                # Either route: the probe never pinged, so whether a daemon runs
                # is unknown.
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm did not run: surfacing is disabled",
                    "enable surfacing (surfacing.enabled, default true), then rerun",
                )
            elif (
                measure_ltm
                and isinstance(ltm, dict)
                and ltm.get("route") != "daemon"
                and isinstance(hook_advice, _HookAdvice)
                and hook_advice.built
                and hook_advice.use_daemon is False
            ):
                # The command's ``--no-daemon`` decided the hook's route (#1501),
                # so no form of ``hook.use_daemon`` turns it back on (#1505).
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm needs a daemon route and a running daemon: the STM hook "
                    f"command at {hook_advice.location} sets --no-daemon, which decides "
                    "the hook's route, and surfacing.use_daemon is off",
                    "replace --no-daemon with --use-daemon in the STM hook command at "
                    f"{hook_advice.location} (Claude Code user settings), or "
                    f"{_use_daemon_advice('surfacing')}; {_route_choice_tail(standalone_config)}",
                )
            elif (
                measure_ltm
                and isinstance(ltm, dict)
                and ltm.get("route") != "daemon"
                and isinstance(hook_advice, _HookAdvice)
                and not hook_advice.built
            ):
                # The hook passes every call through while its build fails, so
                # no ``hook.use_daemon`` gives it a route (#1565).
                hook_fix = (
                    f"fix the STM hook command at {hook_advice.location}, whose configuration "
                    "does not build (see the env_overrides row)"
                )
                if hook_advice.use_daemon is False:
                    # Fixed, the build would still route on the flag.
                    hook_fix += ", and replace its --no-daemon with --use-daemon"
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm needs a daemon route and a running daemon: doctor's build of "
                    f"the STM hook command at {hook_advice.location} fails (see the "
                    "env_overrides row), and surfacing.use_daemon is off",
                    f"{hook_fix}, or {_use_daemon_advice('surfacing')}; "
                    + _route_choice_tail(standalone_config),
                )
            elif measure_ltm and isinstance(ltm, dict) and ltm.get("route") != "daemon":
                # The daemon route is the hook's when its ``hook.use_daemon``
                # is on (#1485, #1495), else the standalone
                # ``surfacing.use_daemon`` one.
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm needs a daemon route (the hook's, with hook.use_daemon "
                    "true, the default, or surfacing.use_daemon=true) and a running daemon",
                    f"{_use_daemon_advice('hook')} or {_use_daemon_advice('surfacing')}; "
                    + _route_choice_tail(standalone_config),
                )
            elif (
                measure_ltm and isinstance(ltm, dict) and ltm.get("discovery_key_unusable") is True
            ):
                # Not "did not run": the key can fail at the refresh ping
                # after every sample completed, and that result is discarded.
                # ``mms daemon start`` exits on the same key (#1519).
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm result unavailable: the daemon discovery key cannot be "
                    "used (see the ltm server row)",
                    _daemon_command(
                        "status", hook_command=hook_command, config_file=standalone_config
                    ),
                )
            elif measure_ltm and isinstance(ltm, dict) and ltm.get("daemon_reachable") is False:
                check(
                    "ltm_measurement",
                    "ltm measurement",
                    "WARN",
                    "--measure-ltm requires a running daemon for the probed configuration",
                    _daemon_command(
                        "start", hook_command=hook_command, config_file=standalone_config
                    ),
                )
            elif isinstance(ltm, dict) and ltm.get("route") == "daemon":
                measurement = ltm.get("measurement")
                if isinstance(measurement, dict):
                    completed = int(measurement.get("completed_samples", 0) or 0)
                    attempted = int(measurement.get("attempted_samples", 0) or 0)
                    measurement_status = "PASS" if completed else "WARN"
                    check(
                        "ltm_measurement",
                        "ltm measurement",
                        measurement_status,
                        f"{completed}/{attempted} warm sample(s) completed",
                        None if completed else "mms doctor --measure-ltm --timeout 30",
                    )

                latency = ltm.get("latency")
                timeout_cfg = surfacing_status.get("timeouts")
                if isinstance(latency, dict) and isinstance(timeout_cfg, dict):
                    surface_summary = latency.get("surface")
                    retrieval_summary = latency.get("retrieval")

                    def recommendation(summary: Any) -> dict[str, Any] | None:
                        if not isinstance(summary, dict):
                            return None
                        value = summary.get("recommendation")
                        return value if isinstance(value, dict) else None

                    def _predates_outcome_counters(summary: Any) -> bool:
                        """Is this snapshot from a daemon built before #994?

                        ``pre_rpc_faults`` is the key that change added, so its
                        absence dates the running daemon rather than describing
                        it. That matters twice over: the counter cannot be read
                        as zero (absent means unmeasured, not none), and such a
                        daemon files a failed round trip as a *successful*
                        duration, so its ``samples`` and the recommendation
                        derived from them are polluted by exactly what #994
                        removed. Neither can be repaired from this side -- the
                        daemon has to be restarted onto the new build.
                        """
                        return not (isinstance(summary, dict) and "pre_rpc_faults" in summary)

                    def _failure_breakdown(summary: Any) -> dict[str, int]:
                        """Per-counter observations that were not a completed warm search.

                        Tolerant of a payload from an older daemon that carries
                        only some of these keys. ``cold_samples`` is excluded:
                        a cold start is the LTM not being warm yet, which is
                        what "collecting telemetry" already describes.
                        """
                        counts = {
                            key: 0 for key in ("timeout_samples", "error_samples", "pre_rpc_faults")
                        }
                        if isinstance(summary, dict):
                            for key in counts:
                                value = summary.get(key)
                                if isinstance(value, int) and not isinstance(value, bool):
                                    counts[key] = max(0, value)
                        return counts

                    surface_rec = recommendation(surface_summary)
                    retrieval_rec = recommendation(retrieval_summary)
                    # Hook traffic populates ``surface``; explicit low-level
                    # measurement populates ``retrieval``. Prefer the former
                    # when ready, otherwise use the fresh retrieval estimate.
                    chosen_rec = (
                        surface_rec
                        if isinstance(surface_rec, dict)
                        and isinstance(surface_rec.get("seconds"), (int, float))
                        else retrieval_rec
                    )
                    surfacing_current = float(timeout_cfg.get("surfacing_seconds", 0.0))
                    recommended = (
                        float(chosen_rec["seconds"])
                        if isinstance(chosen_rec, dict)
                        and isinstance(chosen_rec.get("seconds"), (int, float))
                        else None
                    )
                    recommendation_status = (
                        str(chosen_rec.get("status", "unknown"))
                        if isinstance(chosen_rec, dict)
                        else "unknown"
                    )
                    if isinstance(chosen_rec, dict) and chosen_rec.get("status") == "too_slow":
                        check(
                            "surfacing_timeout",
                            "surfacing timeout",
                            "WARN",
                            "warm LTM requires more than the 30s operational ceiling; "
                            "fix LTM performance before increasing timeout",
                            "mms doctor --measure-ltm --timeout 30",
                        )
                    elif recommended is None:
                        samples = max(
                            int((surface_summary or {}).get("samples", 0) or 0)
                            if isinstance(surface_summary, dict)
                            else 0,
                            int((retrieval_summary or {}).get("samples", 0) or 0)
                            if isinstance(retrieval_summary, dict)
                            else 0,
                        )
                        check(
                            "surfacing_timeout",
                            "surfacing timeout",
                            "PASS",
                            f"collecting telemetry ({samples}/5 successful warm samples)",
                            "mms doctor --measure-ltm" if samples < 5 else None,
                        )
                    elif surfacing_current < recommended:
                        check(
                            "surfacing_timeout",
                            "surfacing timeout",
                            "WARN",
                            f"configured {surfacing_current:g}s; warm-daemon telemetry "
                            f"recommends {recommended:g}s ({recommendation_status})",
                            _hook_deadline_advice(
                                hook_advice,
                                _SURFACING_TIMEOUT_ENV,
                                "--surfacing-timeout-seconds",
                                recommended,
                            )
                            or f"export MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS={recommended:g}",
                        )
                    else:
                        check(
                            "surfacing_timeout",
                            "surfacing timeout",
                            "PASS",
                            f"configured {surfacing_current:g}s >= observed recommendation "
                            f"{recommended:g}s",
                        )

                    # Its own check, not a branch of the timeout verdict above.
                    # Nesting it there tied "is the dependency healthy" to "is
                    # there enough data to size a timeout", and the two are
                    # independent: a daemon with one old success and a thousand
                    # later failures has a recommendation, or is "collecting",
                    # and either way the timeout check has nothing to say about
                    # the failures.
                    #
                    # Scoped to ``surface`` alone -- the daemon's own hook
                    # traffic. The ``retrieval`` series is raw search/compose
                    # ops plus the synthetic searches ``--measure-ltm`` issues,
                    # so folding it in here would let a measurement run report
                    # on surfacing that never happened, and would send a
                    # retrieval-only failure to ``mms daemon status``, which
                    # renders only the surface series and could not explain it.
                    # ``ltm_measurement`` above is where measurement reports.
                    #
                    # Counts, not a ratio. The failure counters are cumulative
                    # since start, but ``samples`` is the length of a 256-wide
                    # duration window -- putting them over one denominator
                    # reads as a rate and is simply wrong once a daemon has
                    # served more than a window's worth ("1 of 257" after ten
                    # thousand successes and one failure).
                    breakdown = _failure_breakdown(surface_summary)
                    failures = sum(breakdown.values())
                    if _predates_outcome_counters(surface_summary):
                        # Neither verdict below can be honest about this
                        # snapshot: the failure counters are partly absent, and
                        # the successes it does report include the failed round
                        # trips #994 stopped counting as successes.
                        check(
                            "surfacing_outcomes",
                            "surfacing outcomes",
                            "WARN",
                            "the running daemon predates the surfacing outcome counters; "
                            "its failures are unreported and its timeout recommendation is "
                            "derived from durations that include failed searches",
                            _daemon_command(
                                "restart", hook_command=hook_command, config_file=standalone_config
                            ),
                        )
                    elif failures:
                        # Neutral about the cause on purpose: this population
                        # mixes a dependency that erred or timed out with a
                        # request the daemon shed before touching the LTM at
                        # all (queue pressure, or a client deadline too short
                        # to start a search under). The breakdown is what makes
                        # it actionable without asserting which one it was.
                        check(
                            "surfacing_outcomes",
                            "surfacing outcomes",
                            "WARN",
                            f"{failures} surfacing request(s) since start did not complete a "
                            f"warm LTM search ({breakdown['timeout_samples']} timed out, "
                            f"{breakdown['error_samples']} faulted after issuing one, "
                            f"{breakdown['pre_rpc_faults']} never issued one)",
                            _daemon_command(
                                "status", hook_command=hook_command, config_file=standalone_config
                            ),
                        )
                    elif isinstance(surface_summary, dict) and surface_summary.get("samples"):
                        # No count on this side: ``samples`` is windowed, so
                        # naming it here would invite the same false arithmetic
                        # the WARN branch avoids.
                        check(
                            "surfacing_outcomes",
                            "surfacing outcomes",
                            "PASS",
                            "no failed surfacing requests since start",
                        )

                    from memtomem_stm.daemon.latency import hook_timeout_recommendation

                    effective_surfacing = max(surfacing_current, recommended or 0.0)
                    hook_recommended = hook_timeout_recommendation(
                        surfacing_timeout_seconds=effective_surfacing,
                        surface_summary=(
                            surface_summary if isinstance(surface_summary, dict) else None
                        ),
                    )
                    hook_current = float(timeout_cfg.get("hook_daemon_seconds", 0.0))
                    if hook_current < hook_recommended:
                        check(
                            "hook_daemon_timeout",
                            "hook daemon timeout",
                            "WARN",
                            f"configured {_exact_seconds(hook_current)}s; outer hook deadline "
                            "truncates the inner surfacing budget "
                            f"(need >= {_exact_seconds(hook_recommended)}s)",
                            _hook_deadline_advice(
                                hook_advice,
                                _HOOK_DAEMON_TIMEOUT_ENV,
                                "--daemon-timeout-seconds",
                                hook_recommended,
                            )
                            or "export MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS="
                            f"{_exact_seconds(hook_recommended)}",
                        )
                    else:
                        check(
                            "hook_daemon_timeout",
                            "hook daemon timeout",
                            "PASS",
                            f"configured {_exact_seconds(hook_current)}s >= required "
                            f"{_exact_seconds(hook_recommended)}s",
                        )

    # Last check: bare env construction — what `mms hook` and the daemon see.
    # Those paths have no --config flag, so this deliberately ignores the
    # flag. A proxy-only break leaves them running with proxy defaults; any
    # other break degrades hook surfacing/compression to pass-through and
    # stops the daemon from starting (#847). WARN, never FAIL: the
    # flag-driven checks above may be fully healthy, and doctor's exit code
    # must not flip for a degradation the proxy itself does not share. Runs
    # outside the config_file short-circuit — it does not read the file.
    #
    # When doctor read exactly one STM hook command (the ``found`` view the
    # ``ltm`` row routed with), the hook builds with that command's options
    # over its environment, not the bare environment: the row then reports
    # that build and the bare one separately (#1506). It reuses the view and
    # the build the surfacing section made, so both rows describe one build;
    # only when that section did not reach it does the row read the view.
    from memtomem_stm.config import load_env_stm_config
    from memtomem_stm.proxy.config import env_var_hint_for_validation_error

    env_view: _HookCommandView | None = None
    hook_outcome: EnvSTMConfigLoad | Exception | None = None
    if hook_build is not None:
        env_view, hook_outcome = hook_build.view, hook_build.outcome
    else:
        try:
            env_view = _hook_command_view()
        except Exception as exc:
            # The type alone: a message can quote the settings (#1075).
            logger.debug("hook command view unavailable (%s)", type(exc).__name__)
    found_view = env_view if env_view is not None and env_view.state == "found" else None
    found_outcome: EnvSTMConfigLoad | Exception | None = None
    if found_view is not None:
        found_outcome = hook_outcome
        if found_outcome is None:
            try:
                found_outcome = load_env_stm_config(found_view.env)
            except Exception as exc:
                found_outcome = exc

    bare_outcome: EnvSTMConfigLoad | Exception
    try:
        bare_outcome = load_env_stm_config()
    except Exception as exc:
        bare_outcome = exc
    if found_view is not None and found_outcome is not None:
        # The route the surfacing section decided, as the other rows read it;
        # ``None`` when that section did not run (a missing config file).
        decided = surfacing_status if hook_build is not None else None
        check(
            "env_overrides",
            "env overrides",
            *_env_overrides_found_row(
                found_view,
                found_outcome,
                bare_outcome,
                hook_daemon=decided is not None and _names_hook_command(decided),
            ),
        )
    elif isinstance(bare_outcome, Exception):
        hint = env_var_hint_for_validation_error(bare_outcome)
        check(
            "env_overrides",
            "env overrides",
            "WARN",
            "bare STMConfig() fails — hook surfacing/compression degrade "
            "to pass-through (logged per call) and the daemon cannot start" + hint,
            # A SettingsError (an undecodable payload) has no hint by design.
            _ENV_FIX_NAMED if hint else _ENV_FIX_UNDECODABLE,
        )
    elif bare_outcome.proxy_error is not None:
        hint = env_var_hint_for_validation_error(bare_outcome.proxy_error)
        check(
            "env_overrides",
            "env overrides",
            "WARN",
            "MEMTOMEM_STM_PROXY* is invalid — mms hook and the daemon ignore it "
            "and run with proxy settings at defaults; hook metrics are not "
            "recorded" + hint,
            _ENV_FIX_NAMED if hint else _ENV_FIX_PROXY_UNDECODABLE,
        )
    else:
        check(
            "env_overrides",
            "env overrides",
            "PASS",
            "bare STMConfig() constructs — hook/daemon env path healthy",
        )

    _doctor_hook_registration_check(check)

    counts = {status: sum(1 for c in checks if c["status"] == status) for status in _DOCTOR_STYLES}
    overall = "fail" if counts["FAIL"] else ("warn" if counts["WARN"] else "pass")

    if as_json:
        payload: dict[str, Any] = {
            "config_path": str(resolved),
            "status": overall,
            "checks": checks,
        }
        if servers_payload is not None:
            payload["servers"] = servers_payload
        if surfacing_status is not None:
            payload["surfacing"] = surfacing_status
        click.echo(_stdout_json(payload, indent=2))
    else:
        # `resolved` is argv-derived like every other rendered value here: an
        # unescaped CR/LF in the path would forge a line of its own above the
        # report (#754/#755 escape prose everywhere else for this reason).
        click.echo(_hdr(f"Doctor: {_disp(str(resolved))}"))
        click.echo("=" * 30)
        for c in checks:
            styled = _DOCTOR_STYLES[c["status"]](c["status"])
            # Escape at render, not in ``check()``: the same dicts are the
            # ``--json`` payload above, where a consumer decodes the value
            # rather than reading it off a terminal (#755). ``next_action``
            # is exempt — every one is a literal template or goes through
            # ``_shell_join``, which refuses these characters outright.
            click.echo(f"  {styled}  {_disp(c['label']):<18} {for_stdout(_disp(c['detail']))}")
            if c["next_action"]:
                click.echo(f"        next: {for_stdout(c['next_action'])}")
        click.echo(f"Summary: {counts['FAIL']} FAIL, {counts['WARN']} WARN, {counts['PASS']} PASS")

    if counts["FAIL"]:
        sys.exit(1)


# The nested command families (`project`, `import`, `host`, `hook`, `daemon`,
# `config`, `selection`) are NOT registered here — they resolve lazily through
# ``_LAZY_SUBCOMMANDS`` / ``_LazyGroup`` above, so importing this module stays
# light and each family is imported only when its own subcommand (or a
# registry-wide path like help or unknown-command suggestions) needs it.

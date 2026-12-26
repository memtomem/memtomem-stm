"""Which config file and project entry Claude Code uses (#1271).

Two coordinates, both measured on Claude Code 2.1.316 and kept apart from the
directory a server runs in (Claude Code spawns a local-scope server in the
session's start directory, whatever slot it came from).

**The config file** (:func:`claude_global_config`). Claude Code reads
``$CLAUDE_CONFIG_DIR/.claude.json`` when that variable is nonempty and
``~/.claude.json`` otherwise, unless a legacy ``.config.json`` in its config
home takes over, and a custom OAuth URL renames the file. STM answers only the
cases it reproduces exactly and calls the rest unknown, so a caller never reads
one file while ``claude mcp`` writes another.

**The project key** (:func:`claude_project_key`). Claude Code keeps
per-project state, ``/mcp`` disables and local-scope servers among it, under
``projects[<key>]``. The key is not the directory a session starts in. Measured
on Claude Code 2.1.316 (macOS), and matching the code in that executable:

* the nearest of the directory and its ancestors holding a ``.git`` directory
  is the repository, and its root is the key, so a session started in
  ``<repo>/src`` uses ``projects["<repo>"]``;
* outside any repository the directory itself is the key, not a parent;
* the key is NFC-normalized, so a directory stored in NFD is filed under NFC;
* on Windows the separators are ``/`` (from the executable, not measured).

A ``.git`` that is a file (a linked worktree, a submodule) or a symlink gives
no key. Claude Code follows a worktree's metadata to the main checkout, but
only after path checks STM does not reproduce, and a key that names the main
checkout where Claude Code fell back to the worktree would apply that
checkout's disables to the wrong session.

Only the filesystem is read: git never runs, since a repository's own git
config can run code.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memtomem_stm.utils.fileio import read_regular_text


def claude_project_key(cwd: Path) -> str | None:
    """The ``projects`` key Claude Code uses for a session started in ``cwd``.

    ``None`` when STM cannot tell which entry Claude Code picks: ``cwd``
    cannot be resolved, or the nearest ``.git`` is a file or a symlink. A
    caller that would hide something based on the entry must treat ``None``
    as "no entry".
    """
    try:
        start = cwd.resolve()
        for candidate in (start, *start.parents):
            try:
                mode = (candidate / ".git").lstat().st_mode
            except OSError:
                # Claude Code reads any failure here as "no marker" and keeps walking.
                continue
            if stat.S_ISDIR(mode):
                key = str(candidate)
                break
            if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                return None
        else:
            key = str(start)
    except (OSError, RuntimeError, ValueError):
        return None
    key = unicodedata.normalize("NFC", key)
    if sys.platform == "win32":
        key = key.replace("\\", "/")
    return key


@dataclass(frozen=True)
class ClaudeConfigUnknown:
    """STM cannot tell which file Claude Code reads its config from.

    ``reason`` is a stable code; :data:`CLAUDE_CONFIG_UNKNOWN_REASONS` words it.
    """

    reason: str


CLAUDE_CONFIG_UNKNOWN_REASONS: dict[str, str] = {
    "custom_oauth": "CLAUDE_CODE_CUSTOM_OAUTH_URL is set, which renames Claude Code's config file",
    "config_dir": "CLAUDE_CONFIG_DIR is empty, relative, or contains '.' or '..'",
    "home": "the home directory is unset, relative, or contains '.' or '..'",
    "legacy_config": "a legacy .config.json in Claude Code's config directory may be in use",
    "unreadable": "Claude Code's config file could not be read as a JSON object",
}

_SEPARATORS = re.compile(r"[\\/]" if sys.platform == "win32" else "/")

_MAIN_NAME = ".claude.json"
_CUSTOM_OAUTH_NAME = ".claude-custom-oauth.json"
_LEGACY_NAME = ".config.json"


def _joinable_dir(value: str | None) -> bool:
    """Whether ``value`` joins to the same file in Node and in Python.

    Node's ``path.join`` collapses ``.`` and ``..`` lexically, while macOS and
    Linux resolve a ``..`` that Python leaves in place physically, through any
    symlink before it, so the two can name different files (Windows collapses
    it lexically as Node does; refusing it there too costs nothing). A relative value
    is resolved against Claude Code's own working directory, which STM does
    not know — and so, on Windows, is one rooted on the current drive
    (``\\cfg``) or relative to a drive's cwd (``C:cfg``): ``Path.is_absolute``
    requires a drive and a root there, where Python 3.12's ``os.path.isabs``
    accepts ``\\cfg``.
    """
    if not value or not Path(value).is_absolute():
        return False
    return not any(part in (".", "..") for part in _SEPARATORS.split(value))


def _home_dir() -> str | None:
    home = os.environ.get("USERPROFILE" if sys.platform == "win32" else "HOME")
    return home if _joinable_dir(home) else None


def claude_global_config() -> Path | ClaudeConfigUnknown:
    """The file Claude Code reads its global config from, or why STM cannot tell.

    Claude Code 2.1.316 picks it this way (from the executable, then measured
    with each case below in a scratch home)::

        home   = CLAUDE_CONFIG_DIR ?? join(homedir(), ".claude")   # NFC
        main   = join(CLAUDE_CONFIG_DIR || homedir(), ".claude" + suffix + ".json")
        legacy = join(home, ".config.json")
        legacy if it is a file and (nonempty, or writable and main is absent) else main

    ``suffix`` is ``"-custom-oauth"`` when ``CLAUDE_CODE_CUSTOM_OAUTH_URL`` is
    set. Only the plain case is answered: a custom OAuth URL, an empty or
    relative ``CLAUDE_CONFIG_DIR`` (empty makes Claude Code probe
    ``./.config.json`` in its working directory, which STM does not know), a
    ``.`` or ``..`` component,
    or a legacy entry of any kind — even an empty file, which is skipped only
    when ``main`` exists — gives :class:`ClaudeConfigUnknown`. So does a legacy
    probe that fails for any reason but absence: Claude Code would then read
    ``main``, but STM cannot show the legacy file is not the one in use.

    Not a trust boundary: the file is the user's own global config wherever
    ``CLAUDE_CONFIG_DIR`` points, since only the user's environment sets it.
    """
    if os.environ.get("CLAUDE_CODE_CUSTOM_OAUTH_URL"):
        return ClaudeConfigUnknown("custom_oauth")
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir is not None and not _joinable_dir(config_dir):
        return ClaudeConfigUnknown("config_dir")
    home = _home_dir()
    if config_dir is None and home is None:
        return ClaudeConfigUnknown("home")
    config_home = config_dir if config_dir is not None else os.path.join(str(home), ".claude")
    legacy = Path(unicodedata.normalize("NFC", config_home)) / _LEGACY_NAME
    try:
        legacy.lstat()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError):
        return ClaudeConfigUnknown("legacy_config")
    else:
        return ClaudeConfigUnknown("legacy_config")
    return Path(config_dir or str(home)) / _MAIN_NAME


def claude_config_candidates() -> tuple[Path, ...]:
    """Every file Claude Code may read its global config from, as far as STM can name it (#1716).

    The rule :func:`claude_global_config` documents, without choosing between
    the names: the main file under both names (plain and custom-OAuth, since
    the environment ``mms`` runs under need not be Claude Code's) in
    ``CLAUDE_CONFIG_DIR || homedir``, and the legacy ``.config.json`` in
    ``NFC(CLAUDE_CONFIG_DIR ?? homedir/.claude)``. A directory is used only
    when :func:`_joinable_dir` accepts it, as there: a relative value, or one
    with a ``.`` or ``..`` component, names a file STM cannot place, and an
    empty ``CLAUDE_CONFIG_DIR`` puts the legacy file in Claude Code's own
    working directory. Such files are left out, not guessed at.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    home = _home_dir()
    candidates: list[Path] = []
    main_dir = config_dir if config_dir else home
    if main_dir is not None and _joinable_dir(main_dir):
        candidates += [Path(main_dir) / _MAIN_NAME, Path(main_dir) / _CUSTOM_OAUTH_NAME]
    if config_dir is None:
        if home is not None:
            legacy_home = os.path.join(home, ".claude")
            candidates.append(Path(unicodedata.normalize("NFC", legacy_home)) / _LEGACY_NAME)
    elif _joinable_dir(config_dir):
        candidates.append(Path(unicodedata.normalize("NFC", config_dir)) / _LEGACY_NAME)
    return tuple(candidates)


@dataclass(frozen=True)
class ClaudeConfigRead:
    """One read of Claude Code's global config.

    ``unread`` is set (a key of :data:`CLAUDE_CONFIG_UNKNOWN_REASONS`) when the
    file was not inspected: STM cannot tell which file is in use, or the file
    exists and is not a readable JSON object. A missing file is inspected and
    empty — ``data`` and ``unread`` both ``None`` — so a caller that treats
    "not found" as "gone" may do so only when ``unread`` is ``None``.
    """

    path: Path | None
    data: dict[str, Any] | None
    unread: str | None


def refuse_json_constant(name: str) -> object:
    """A ``parse_constant`` for ``json.loads`` that refuses ``NaN`` and ``Infinity``.

    Python accepts them, but they are not JSON: Claude Code 2.1.354 finds no
    server in a ``.mcp.json`` that holds one (#1909). ``1e400`` is JSON and does
    not come here.
    """
    raise ValueError(f"not a JSON value: {name}")


def read_claude_global_config(*, strict: bool = False) -> ClaudeConfigRead:
    """Resolve Claude Code's global config with :func:`claude_global_config` and read it.

    Anything but a regular file there (a FIFO would block a plain read, #1698)
    is ``"unreadable"``. With *strict*, so is a file that holds a constant
    :func:`refuse_json_constant` refuses.
    """
    resolved = claude_global_config()
    if isinstance(resolved, ClaudeConfigUnknown):
        return ClaudeConfigRead(None, None, resolved.reason)
    try:
        raw = read_regular_text(resolved)
    except FileNotFoundError:
        return ClaudeConfigRead(resolved, None, None)
    except (OSError, ValueError):
        return ClaudeConfigRead(resolved, None, "unreadable")
    try:
        data = json.loads(raw, parse_constant=refuse_json_constant if strict else None)
    except (ValueError, RecursionError):
        return ClaudeConfigRead(resolved, None, "unreadable")
    if not isinstance(data, dict):
        return ClaudeConfigRead(resolved, None, "unreadable")
    return ClaudeConfigRead(resolved, data, None)

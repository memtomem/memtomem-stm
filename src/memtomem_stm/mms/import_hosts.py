"""Host config scanners for ``mms import`` (RFC §7.2).

Reads MCP definitions out of four host config formats and produces
:class:`ImportCandidate` entries shaped for the new mms registry
(``~/.mms/registry.toml`` per RFC §5.3).

Hosts:

* ``claude-code`` — ``~/.claude.json`` (user + per-project under
  ``.projects.<cwd>.mcpServers``) + ``<cwd>/.mcp.json``
* ``cursor`` — ``~/.cursor/mcp.json`` + ``<cwd>/.cursor/mcp.json``
* ``codex`` — ``$CODEX_HOME/config.toml`` plus trusted project config
* ``claude-desktop`` — native macOS, Windows, or Linux config path

Missing files are treated as "no candidates" (silent). A source that exists
but cannot be read is reported as a gap (:data:`SOURCE_GAP_REASONS`), so that
its entries are not read as removed at the host.

This module also owns the small set of *shape-agnostic* helpers that
were previously private to ``cli/proxy.py``:
``_read_json_safely`` / ``_desktop_config_path`` /
``_BLOCKED_IMPORT_NAMES`` / ``_is_self_reference`` /
``_DANGEROUS_ENV_KEYS``. ``cli/proxy.py``'s ``mms add --from-clients``
flow re-imports them from here so there is one definition per primitive.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from memtomem_stm.mms.claude_config import (
    CLAUDE_CONFIG_UNKNOWN_REASONS,
    claude_project_key,
    read_claude_global_config,
    refuse_json_constant,
)
from memtomem_stm.mms.host_homes import (
    HOST_HOME_UNKNOWN_REASONS,
    HostHomeUnknown,
    host_home_override,
)
from memtomem_stm.mms.secrets import Classification, classify_env
from memtomem_stm.utils.fileio import open_regular_file, read_regular_text
from memtomem_stm.utils.json_out import unencodable_field

if TYPE_CHECKING:
    from memtomem_stm.mms.state import RegistryServer

# ---------------------------------------------------------------------------
# Shape-agnostic primitives (re-exported for cli/proxy.py)
# ---------------------------------------------------------------------------

# Environment variable names that could enable code injection via subprocess.
# Filtered out of every imported entry — never persisted to registry.toml or
# stm_proxy.json regardless of which host they came from.
_DANGEROUS_ENV_KEYS: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
    }
)

# What starts STM: its console scripts, and the modules a Python can run as it.
_STM_COMMAND_NAMES: frozenset[str] = frozenset({"mms", "memtomem-stm", "memtomem-stm-proxy"})
_STM_MODULES: frozenset[str] = frozenset(
    {"memtomem_stm", "memtomem_stm.__main__", "memtomem_stm.server"}
)

# Names that should never appear as STM upstream servers or mms-managed MCPs:
# importing STM itself would proxy STM through STM (recursive), and the LTM
# companion is reached via a separate mechanism (CLAUDE.md "pipeline" rules).
_BLOCKED_IMPORT_NAMES: frozenset[str] = _STM_COMMAND_NAMES | {"memtomem", "memtomem-server"}

# The same two programs started as ``<python> -m <module>`` — the form STM
# writes for its own registrations and LTM's ``mm init`` writes for LTM. Only
# modules that start those servers: ``memtomem_stm.demo_server`` is a bundled
# upstream STM itself registers, so a whole-package match would hide it.
_BLOCKED_IMPORT_MODULES: frozenset[str] = _STM_MODULES | {
    "memtomem.server",
    "memtomem.server.__main__",
}


# ``python``, ``python3``, ``python3.12``, ``pythonw``, each with ``.exe``.
_PYTHON_COMMAND_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?w?(?:\.exe)?")

# CPython's short options that take a value, attached (``-Xdev``) or as the
# next argument (``-X dev``); the others are single-letter flags that can be
# grouped (``-Pm``). Its only long option with a value is below.
_PYTHON_VALUE_OPTIONS = frozenset("cmWX")
_PYTHON_LONG_VALUE_OPTIONS = frozenset({"--check-hash-based-pycs"})


def _python_module_target(args: list[Any]) -> str | None:
    """The module a Python command line runs with ``-m``, read as CPython does.

    Options end at the first argument that is not one, so a script's own
    ``-m`` (``server.py -m x``) is not the interpreter's; ``-c`` ends them too.
    Returns ``None`` when no module is selected or an argument is not a string.
    """
    i = 0
    while i < len(args):
        tok = args[i]
        if not isinstance(tok, str) or not tok.startswith("-") or tok in ("-", "--"):
            return None
        if tok.startswith("--"):
            i += 2 if tok in _PYTHON_LONG_VALUE_OPTIONS else 1
            continue
        for j in range(1, len(tok)):
            opt = tok[j]
            if opt not in _PYTHON_VALUE_OPTIONS:
                continue
            if j + 1 < len(tok):
                value: Any = tok[j + 1 :]
                i += 1
            else:
                value = args[i + 1] if i + 1 < len(args) else None
                i += 2
            if opt == "m":
                return value if isinstance(value, str) else None
            if opt == "c":
                return None
            break
        else:
            i += 1
    return None


def _desktop_config_path() -> Path:
    """Claude Desktop config path for the current platform."""
    if sys.platform == "darwin":
        return Path("~/Library/Application Support/Claude/claude_desktop_config.json").expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "Claude" / "claude_desktop_config.json"
    return Path("~/.config/Claude/claude_desktop_config.json").expanduser()


# A path one of these is raised for has no file at it. The Cursor, Codex and
# Claude Desktop scanners also read a path under a regular file as absent.
_ABSENT = (FileNotFoundError,)
_ABSENT_OR_UNDER_A_FILE = (FileNotFoundError, NotADirectoryError)


def _read_json_or_gap(
    path: Path, absent: tuple[type[OSError], ...] = _ABSENT, *, strict: bool = False
) -> tuple[dict[str, Any] | None, bool]:
    """``(data, unread)``: a missing file is ``(None, False)``, inspected and empty.

    Anything else that yields no object — an I/O or decode error, invalid
    JSON, a non-object top level — is ``(None, True)``: not inspected. With
    *strict*, so is a constant that :func:`refuse_json_constant` refuses.
    """
    try:
        # A non-regular file (a FIFO would block the open, #1349) is an
        # ``OSError`` here, so it is reported, not read as absent.
        raw = read_regular_text(path)
    except absent:
        return None, False
    except (OSError, ValueError):
        return None, True
    try:
        data = json.loads(raw, parse_constant=refuse_json_constant if strict else None)
    except (ValueError, RecursionError):
        return None, True
    return (data, False) if isinstance(data, dict) else (None, True)


def _read_json_safely(path: Path) -> dict[str, Any] | None:
    """Read JSON, return None on any I/O or parse error (best-effort discovery)."""
    return _read_json_or_gap(path)[0]


def _read_toml_or_gap(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """:func:`_read_json_or_gap` for a Codex config.

    Bytes, not text: universal newlines would turn a bare CR, which TOML
    rejects, into a newline, and a config Codex refuses could then parse and
    vouch for a project.
    """
    try:
        with open_regular_file(path) as f:
            return tomllib.load(f), False
    except _ABSENT_OR_UNDER_A_FILE:
        return None, False
    except (OSError, ValueError, RecursionError):
        # ``ValueError`` covers ``TOMLDecodeError`` and ``UnicodeDecodeError``
        # (subclasses) and the plain one ``int()`` raises past its digit limit;
        # ``tomllib`` recurses per nesting level (#1285).
        return None, True


def _is_self_reference(entry: dict[str, Any]) -> bool:
    """Skip entries that would make STM proxy itself or double-register LTM.

    Examines both the command basename and every argv token (exact
    match, not substring) because wrappers like ``uvx --from memtomem
    memtomem-server`` carry the blocked name only in ``args``. A Python
    interpreter command names a module instead of a program, so the module
    its ``-m`` selects is checked against ``_BLOCKED_IMPORT_MODULES``. That
    covers what STM and LTM register; a wrapper that starts Python itself
    (``uv run python -m …``) is not read.
    """
    # A command that is not text names no program. ``or ""`` read the falsy
    # ones that way already; a number or a list raised on ``.lower()`` (#1899).
    command = entry.get("command")
    cmd = command.lower() if isinstance(command, str) else ""
    if cmd and Path(cmd).name in _BLOCKED_IMPORT_NAMES:
        return True
    args = entry.get("args") or []
    if isinstance(args, list):
        for tok in args:
            if isinstance(tok, str) and tok.lower() in _BLOCKED_IMPORT_NAMES:
                return True
        if cmd and _PYTHON_COMMAND_RE.fullmatch(Path(cmd).name):
            module = _python_module_target(args)
            if module is not None and module.lower() in _BLOCKED_IMPORT_MODULES:
                return True
    return False


# ---------------------------------------------------------------------------
# Registry-shape import candidate
# ---------------------------------------------------------------------------


# RFC §5.3 prefix shape: starts with letter, then [a-zA-Z0-9_]*.
# Mirrors proxy/prefixes.py's PREFIX_RE; a copy, not an import, so a change
# there must be made here too.
_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")


@dataclass(frozen=True)
class ImportCandidate:
    """One MCP definition discovered in a host config.

    ``server`` is the registry-shape persistence object (will be
    written to ``registry.toml`` under ``[servers.<name>]``).
    ``env_classification`` is the per-key secret classification used by
    ``--plan`` to decide which env values to redact in output.
    ``source_label`` is what ``mms import --plan`` prints next to the
    name — e.g. ``"Claude Code (user)"``.

    ``is_repo_local`` marks candidates that came from a config file *under
    the current working directory* (``<cwd>/.mcp.json`` or
    ``<cwd>/.cursor/mcp.json``) — files an untrusted repository checkout can
    contain. It gates registration in ``mms import``/``mms host sync``
    (``--allow-project-configs``). It is keyed on the source *file location*,
    not the ``source_label``: ``"Claude Code (project)"`` candidates live in
    the user's home ``~/.claude.json`` (``.projects.<cwd>``) and are NOT
    repo-local.
    """

    name: str
    server: RegistryServer
    env_classification: dict[str, Classification]
    source_label: str
    is_repo_local: bool = False


# ---------------------------------------------------------------------------
# Per-host scanners
# ---------------------------------------------------------------------------


HostId = str
"""Canonical host identifier — one of: claude-code, cursor, codex, claude-desktop."""

ALL_HOSTS: tuple[HostId, ...] = ("claude-code", "cursor", "codex", "claude-desktop")


def _derive_prefix(name: str) -> str:
    """Default prefix for an imported MCP name.

    RFC §5.3 examples use a hand-picked short prefix (``filesystem`` →
    ``fs``). We can't read the user's mind, so we derive a deterministic
    default by lowercasing and replacing hyphens with underscores. The
    user can edit ``registry.toml`` post-import if they want a shorter
    one.
    """
    candidate = name.lower().replace("-", "_")
    if _PREFIX_RE.fullmatch(candidate):
        return candidate
    # Strip leading non-letters then re-check; if still bad, fall back to "mcp".
    stripped = re.sub(r"^[^a-zA-Z]+", "", candidate)
    if stripped and _PREFIX_RE.fullmatch(stripped):
        return stripped
    return "mcp"


def _to_registry_server(name: str, raw: dict[str, Any]) -> RegistryServer | None:
    """Map a host-config entry to a ``RegistryServer``.

    W1 only supports stdio entries (``command`` + optional ``args`` /
    ``env``); SSE/HTTP transports are skipped here — they live in the
    STM proxy config (``stm_proxy.json``) not the mms registry, since
    they have no per-project enable/disable use case yet (RFC §5.3
    schema mentions only stdio fields).

    Returns ``None`` for entries we can't import cleanly (no command,
    self-references, etc.).
    """
    command = raw.get("command")
    if not isinstance(command, str) or not command:
        return None
    if _is_self_reference(raw):
        return None

    args_raw = raw.get("args") or []
    args: list[str] = (
        [a for a in args_raw if isinstance(a, str)] if isinstance(args_raw, list) else []
    )

    env_raw = raw.get("env") or {}
    env: dict[str, str] = {}
    if isinstance(env_raw, dict):
        for k, v in env_raw.items():
            if not isinstance(k, str) or k.upper() in _DANGEROUS_ENV_KEYS:
                continue
            env[k] = str(v)

    from memtomem_stm.mms.state import RegistryServer

    return RegistryServer(command=command, args=args, env=env, prefix=_derive_prefix(name))


def _wrap(
    name: str, raw: dict[str, Any], source_label: str, *, is_repo_local: bool = False
) -> ImportCandidate | None:
    server = _to_registry_server(name, raw)
    if server is None:
        return None
    classification = classify_env(server.env)
    return ImportCandidate(
        name=name,
        server=server,
        env_classification=classification,
        source_label=source_label,
        is_repo_local=is_repo_local,
    )


def project_local_gate_message(names: list[str]) -> str:
    """Abort message when project-local candidates are registered without
    acknowledgement. Shared by ``mms import`` and ``mms host sync`` so both
    gates speak with one voice."""
    joined = ", ".join(sorted(names))
    n = len(names)
    plural = "y" if n == 1 else "ies"
    return (
        f"Refusing to register {n} MCP entr{plural} from project-local config "
        f"under the current directory: {joined}. These come from files a "
        "repository checkout can contain (.mcp.json / .cursor/mcp.json) and could "
        "register an untrusted command that later runs with your privileges. Pass "
        "--allow-project-configs to acknowledge and proceed."
    )


def _mcp_servers(config: dict[str, Any]) -> dict[str, Any]:
    """Return ``config["mcpServers"]`` if it is a dict, else ``{}``.

    A structurally-valid JSON whose ``mcpServers`` is a list/str/number is
    truthy, so an ``or {}`` guard would pass it straight to ``.items()`` and
    crash the scan with an AttributeError. A wrong-typed value yields no
    candidates; a caller that must tell it from an empty one uses
    :func:`_table_or_gap`.
    """
    servers = config.get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _table_or_gap(config: dict[str, Any], key: str) -> tuple[dict[str, Any], bool]:
    """``(table, unread)`` for ``config[key]``; a missing key is an empty table.

    A value of any other type, ``null`` included, is ``({}, True)``: what it
    was meant to hold is unknown, so it is not read as holding nothing.
    """
    value = config.get(key, {})
    return (value, False) if isinstance(value, dict) else ({}, True)


# Why a source was not inspected, keyed by the code a scanner records in its
# ``gaps`` sink (#1271). A source in ``gaps`` was skipped, not found empty, so
# nothing may read its missing entries as removed at the host.
SOURCE_GAP_REASONS: dict[str, str] = {
    **CLAUDE_CONFIG_UNKNOWN_REASONS,
    # A scanner also records these two for one source whose server section has
    # the wrong type (#1698); the whole-file wording stays in
    # CLAUDE_CONFIG_UNKNOWN_REASONS for the callers that only see a failed read.
    "unreadable": (
        "Claude Code's config file could not be read as a JSON object, "
        "or its MCP server section for this source is not one"
    ),
    "codex_home": HOST_HOME_UNKNOWN_REASONS["codex_home"],
    "no_key": (
        "STM cannot tell which project entry Claude Code uses here "
        "(e.g. a linked worktree, a submodule or a symlinked .git)"
    ),
    "mcp_json_unreadable": (
        ".mcp.json in this directory could not be read as a JSON object, "
        "or its mcpServers is not one"
    ),
    "host_config_unreadable": (
        "a config file that decides its entries, or a section of one, could not be read"
    ),
}


def scan_claude_code(cwd: Path, gaps: dict[str, str] | None = None) -> list[ImportCandidate]:
    """Scan Claude Code's global config (user + project slot) plus ``<cwd>/.mcp.json``.

    The global config is the file Claude Code reads and the project slot the
    key it uses for ``cwd`` (#1271). A source that cannot be inspected — the
    file cannot be placed or read, the slot cannot be named, ``.mcp.json``
    exists but is unreadable, or the source's ``mcpServers`` (for the project
    source also ``projects`` or its slot) is present and not an object — is
    recorded in ``gaps`` as
    ``{source_label: reason}`` (a key of :data:`SOURCE_GAP_REASONS`).
    """
    candidates: list[ImportCandidate] = []
    sink: dict[str, str] = gaps if gaps is not None else {}

    claude_read = read_claude_global_config()
    user_config = claude_read.data
    if claude_read.unread is not None:
        sink["Claude Code (user)"] = claude_read.unread
        sink["Claude Code (project)"] = claude_read.unread
    # A section of the wrong type (``null`` included) makes its source a gap,
    # not an empty one: sync would otherwise remove every entry baselined from
    # it (#1698).
    if user_config:
        user_servers, bad_user = _table_or_gap(user_config, "mcpServers")
        if bad_user:
            sink["Claude Code (user)"] = "unreadable"
        candidates.extend(_wrap_all(user_servers, "Claude Code (user)"))

        # Per-project entries live under .projects.<key>.mcpServers, the key
        # being the repository root from a subdirectory.
        key = claude_project_key(cwd)
        if key is None:
            sink["Claude Code (project)"] = "no_key"
        else:
            projects, bad_projects = _table_or_gap(user_config, "projects")
            slot, bad_slot = _table_or_gap(projects, key)
            project_servers, bad_servers = _table_or_gap(slot, "mcpServers")
            if bad_projects or bad_slot or bad_servers:
                sink["Claude Code (project)"] = "unreadable"
            candidates.extend(_wrap_all(project_servers, "Claude Code (project)"))

    project_mcp, mcp_unread = _read_json_or_gap(cwd / ".mcp.json")
    mcp_servers, bad_mcp_servers = _table_or_gap(project_mcp or {}, "mcpServers")
    if mcp_unread or bad_mcp_servers:
        sink[".mcp.json (project)"] = "mcp_json_unreadable"
    candidates.extend(_wrap_all(mcp_servers, ".mcp.json (project)", is_repo_local=True))

    return candidates


def _wrap_all(
    servers: dict[str, Any], label: str, *, is_repo_local: bool = False
) -> list[ImportCandidate]:
    """The candidates of one readable server table; a non-object entry is skipped."""
    out: list[ImportCandidate] = []
    for name, raw in servers.items():
        if not isinstance(raw, dict):
            continue
        cand = _wrap(name, raw, label, is_repo_local=is_repo_local)
        if cand:
            out.append(cand)
    return out


def _scan_json_file(
    path: Path, label: str, gaps: dict[str, str] | None, *, is_repo_local: bool = False
) -> list[ImportCandidate]:
    """Candidates of one Cursor-shaped JSON config, or a gap for ``label`` (#1680)."""
    config, unread = _read_json_or_gap(path, _ABSENT_OR_UNDER_A_FILE)
    servers, bad_table = _table_or_gap(config or {}, "mcpServers")
    if unread or bad_table:
        if gaps is not None:
            gaps[label] = "host_config_unreadable"
        return []
    return _wrap_all(servers, label, is_repo_local=is_repo_local)


def scan_cursor(cwd: Path, gaps: dict[str, str] | None = None) -> list[ImportCandidate]:
    """Scan ``~/.cursor/mcp.json`` (user) and ``<cwd>/.cursor/mcp.json`` (project).

    Each file that exists but cannot be read is recorded in ``gaps``.
    """
    user = Path("~/.cursor/mcp.json").expanduser()
    project = cwd / ".cursor" / "mcp.json"
    return [
        *_scan_json_file(user, "Cursor (user)", gaps),
        *_scan_json_file(project, "Cursor (project)", gaps, is_repo_local=True),
    ]


_CODEX_USER_LABEL = "Codex CLI"
_CODEX_PROJECT_LABEL = "Codex CLI (project)"


def _codex_project_trusted(config: dict[str, Any], cwd: Path) -> bool | None:
    """Whether a Codex user config trusts ``cwd``; ``None`` when that is malformed.

    ``False`` for a missing entry or level and for ``"untrusted"``. ``None`` for
    any other level, or an entry or ``projects`` that is not a table; Codex
    0.172.0 fails to load the ones tried (an unknown string, a list, an integer).
    """
    projects, bad_projects = _table_or_gap(config, "projects")
    project, bad_project = _table_or_gap(projects, str(cwd.resolve()))
    level = project.get("trust_level", "untrusted")
    if bad_projects or bad_project or level not in ("trusted", "untrusted"):
        return None
    return level == "trusted"


def _codex_config_sources(
    cwd: Path, gaps: dict[str, str] | None = None
) -> list[tuple[dict[str, Any], str, bool]]:
    """Share the file scan's layers and trust boundary with advisory reports.

    Returns each readable layer's ``mcp_servers`` table. The project layer is
    admitted by a trust entry in the user layer, so when STM cannot tell where
    ``CODEX_HOME`` points, or cannot read the user config's servers or its
    trust entry for ``cwd`` (#1680), neither layer is read and both labels go
    in ``gaps``: no entry imported from either is read as removed at the host.
    An unreadable project config is a gap for its own label only.
    """
    sink: dict[str, str] = gaps if gaps is not None else {}
    codex_home = host_home_override("codex")
    if codex_home is None:
        codex_home = Path("~/.codex").expanduser()
    elif isinstance(codex_home, HostHomeUnknown):
        sink[_CODEX_USER_LABEL] = codex_home.code
        sink[_CODEX_PROJECT_LABEL] = codex_home.code
        return []
    config, unread = _read_toml_or_gap(codex_home / "config.toml")
    servers, bad_servers = _table_or_gap(config or {}, "mcp_servers")
    trusted = _codex_project_trusted(config or {}, cwd)
    if unread or bad_servers or trusted is None:
        sink[_CODEX_USER_LABEL] = "host_config_unreadable"
        sink[_CODEX_PROJECT_LABEL] = "host_config_unreadable"
        return []
    sources = [(servers, _CODEX_USER_LABEL, False)]
    if trusted:
        project, unread = _read_toml_or_gap(cwd / ".codex" / "config.toml")
        servers, bad_servers = _table_or_gap(project or {}, "mcp_servers")
        if unread or bad_servers:
            sink[_CODEX_PROJECT_LABEL] = "host_config_unreadable"
        else:
            sources.append((servers, _CODEX_PROJECT_LABEL, True))
    return sources


def codex_declared_names(cwd: Path) -> set[str]:
    """Names declared in scanned files, including entries STM cannot import."""
    names: set[str] = set()
    for servers, _, _ in _codex_config_sources(cwd):
        names.update(servers)
    return names


def scan_codex(cwd: Path, gaps: dict[str, str] | None = None) -> list[ImportCandidate]:
    """Scan CODEX_HOME and the current project's config when it is trusted.

    A layer that could not be read, and both layers when ``CODEX_HOME``
    cannot be placed, are recorded in ``gaps`` (see
    :func:`_codex_config_sources`). A project layer that is not trusted is
    not read and is not a gap.
    """
    out: list[ImportCandidate] = []
    for servers, label, repo_local in _codex_config_sources(cwd, gaps):
        for name, raw in servers.items():
            if not isinstance(raw, dict):
                continue
            cand = _wrap(name, raw, label, is_repo_local=repo_local)
            if cand:
                out.append(cand)
    return out


def scan_claude_desktop(cwd: Path, gaps: dict[str, str] | None = None) -> list[ImportCandidate]:
    """Scan Claude Desktop's platform-native config path.

    A file that exists but cannot be read is recorded in ``gaps``.
    """
    return _scan_json_file(_desktop_config_path(), "Claude Desktop", gaps)


class _HostScanner(Protocol):
    def __call__(self, cwd: Path, gaps: dict[str, str] | None = None) -> list[ImportCandidate]: ...


_HOST_SCANNERS: dict[HostId, _HostScanner] = {
    "claude-code": scan_claude_code,
    "cursor": scan_cursor,
    "codex": scan_codex,
    "claude-desktop": scan_claude_desktop,
}


def partition_encodable(
    candidates: list[ImportCandidate],
) -> tuple[list[ImportCandidate], list[tuple[ImportCandidate, str]]]:
    """Split candidates into storable ones and (candidate, offending field).

    Gates exactly what gets stored and hashed: the name (a registry key, a
    proxy cache-key component) and the three fields ``drift.canonical_form``
    puts into the digest. ``unencodable_field`` returns a *path* such as
    ``env['TOK']`` and never the value (#758).
    """
    ok: list[ImportCandidate] = []
    refused: list[tuple[ImportCandidate, str]] = []
    for cand in candidates:
        bad = unencodable_field(
            {
                "name": cand.name,
                "command": cand.server.command,
                "args": list(cand.server.args or []),
                "env": dict(cand.server.env or {}),
            }
        )
        if bad is None:
            ok.append(cand)
        else:
            refused.append((cand, bad))
    return ok, refused


def refusal_note(cand: ImportCandidate, bad_field: str) -> str:
    """The stderr line for a candidate :func:`partition_encodable` refused.

    Names the field, never the value: env values are routinely secrets. ``!r``
    escapes a surrogate or control character in the name; ``source_label`` is
    a host-spec literal this package writes.
    """
    return (
        f"Note: skipping {cand.name!r} from {cand.source_label} — "
        f"{bad_field} is not valid UTF-8 (value withheld)."
    )


def starts_own_program(command: str, args: Sequence[str]) -> bool:
    """Whether a host entry names STM or LTM, with or without ``.exe``.

    :func:`_is_self_reference` reads ``mms`` and not ``mms.exe``. It decides
    what the scan finds, and without a scanned definition ``mms host sync`` can
    read an entry imported before as removed at its host and delete it. So the
    scan keeps these, and the commands that add new entries ask here (#1908).
    ``init``, ``add --import`` and ``prune`` have a discovery of their own, which
    asks here too (#1914).
    """
    names = [Path(command).name, *args]
    return any(name.lower().removesuffix(".exe") in _BLOCKED_IMPORT_NAMES for name in names)


def discover(host: HostId | str, cwd: Path) -> list[ImportCandidate]:
    """Discover candidates from one host (or all when host == ``"all"``).

    ``"all"`` iterates every scanner in ``ALL_HOSTS`` order and
    concatenates results — same name appearing in two hosts produces
    two candidates; ``mms import`` applies first-import-wins reconciliation.
    """
    if host == "all":
        out: list[ImportCandidate] = []
        for h in ALL_HOSTS:
            out.extend(_HOST_SCANNERS[h](cwd))
        return out
    scanner = _HOST_SCANNERS.get(host)
    if scanner is None:
        raise ValueError(f"Unknown host '{host}'. Valid: {', '.join(ALL_HOSTS)}, all")
    return scanner(cwd)


def discover_with_gaps(
    host: HostId | str, cwd: Path
) -> tuple[list[ImportCandidate], dict[str, str]]:
    """:func:`discover`, plus ``{source_label: reason}`` for sources not inspected.

    Every scanner reports a config that exists but cannot be read (#1271,
    #1680), and a source STM cannot place. An entry of the wrong type inside a
    readable server table is skipped, not a gap.
    """
    hosts = list(ALL_HOSTS) if host == "all" else [host]
    gaps: dict[str, str] = {}
    out: list[ImportCandidate] = []
    for h in hosts:
        scanner = _HOST_SCANNERS.get(h)
        if scanner is None:
            raise ValueError(f"Unknown host '{host}'. Valid: {', '.join(ALL_HOSTS)}, all")
        out.extend(scanner(cwd, gaps))
    return out, gaps

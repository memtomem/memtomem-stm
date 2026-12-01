"""Pydantic models + atomic TOML I/O for the mms config files.

Three RFC §5.3 files plus one W2 sidecar form mms's persistent state:

* ``~/.mms/registry.toml`` — global MCP definition catalog (secrets in env)
* ``~/.mms/projects.toml`` — auto-managed projects index
* ``<project>/.mms/project.toml`` — per-project enabled MCP names
* ``~/.mms/import_state.toml`` — W2 drift-detection sidecar; per-server
  ``drift_hash`` (foundation in PR1, populated by ``mms import`` in PR2).

The first three share ``SCHEMA_VERSION``; the sidecar carries its own
``IMPORT_STATE_SCHEMA_VERSION`` so a future drift-hash algorithm bump
doesn't invalidate registries (and vice versa). Loading a file whose
recorded version differs from the matching constant raises
:class:`SchemaVersionMismatch` (W1/W2 have no migration logic — RFC
§16's ``mms upgrade-config`` is a separate code path).

Path resolution goes through :func:`mms_home` etc. so tests can
``monkeypatch.setenv("HOME", tmp_path)`` and have everything land in a
sandbox.
"""

from __future__ import annotations

import stat
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from memtomem_stm.proxy.config import validation_error_summary
from memtomem_stm.utils.fileio import atomic_write_text
from memtomem_stm.utils.locking import open_lock_fd, release_lock, try_lock

SCHEMA_VERSION = 1
"""Version constant for the three RFC §5.3 files (registry / projects index /
per-project config). Bump in lockstep when any of those shapes change.

The W2 sidecar has its own :data:`IMPORT_STATE_SCHEMA_VERSION` so a drift-hash
algorithm change can roll forward without forcing a registry migration."""

IMPORT_STATE_SCHEMA_VERSION = 2
"""Version constant for ``~/.mms/import_state.toml`` only. Bump when the
sidecar shape (entry fields, hash format) changes — does **not** force a
registry version bump. Every save writes this version."""

_IMPORT_STATE_READABLE_VERSIONS = (1,)
"""Older sidecar versions the loader still accepts. Version 1 has no
``drift_key_id`` and only unkeyed ``sha256:`` hashes; its rows stay comparable
(:mod:`memtomem_stm.mms.drift`), so an upgrade must not reject the file."""

# Mode bits — registry holds secrets, projects index holds paths only,
# per-project file is committed and intentionally world-readable.
# Import-state sidecar reveals per-server source attribution + timestamps;
# treat as private even though the hash itself is opaque.
_REGISTRY_MODE = 0o600
_PROJECTS_INDEX_MODE = 0o600
_PROJECT_FILE_MODE: int | None = None  # respect user umask
_IMPORT_STATE_MODE = 0o600


# ---------------------------------------------------------------------------
# Path helpers — resolved at call time so monkeypatched HOME works in tests.
# ---------------------------------------------------------------------------


def mms_home() -> Path:
    """Global mms state directory (``~/.mms``)."""
    return Path.home() / ".mms"


def registry_path() -> Path:
    return mms_home() / "registry.toml"


def projects_index_path() -> Path:
    return mms_home() / "projects.toml"


def import_state_path() -> Path:
    """Drift-detection sidecar (W2). One file per host machine."""
    return mms_home() / "import_state.toml"


def write_lock_path() -> Path:
    """Advisory cross-process write lock for registry + sidecar mutations."""
    return mms_home() / ".lock"


PROJECT_MARKER_RELPATH = Path(".mms") / "project.toml"
"""Per-project marker relative path. Detection walks parents looking for this."""


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class MmsConfigError(Exception):
    """Base for mms config load/save errors."""


class SchemaVersionMismatch(MmsConfigError):
    """Persisted ``schema_version`` differs from what this mms supports.

    Each loader carries its own ``expected`` constant (registry/projects
    /project share :data:`SCHEMA_VERSION`; the sidecar uses
    :data:`IMPORT_STATE_SCHEMA_VERSION`) so the error message names the
    *right* number — a sidecar bump doesn't print "registry expects X".

    Higher versions need ``mms upgrade-config`` (planned for W2+); lower
    versions are not yet possible (no W0).
    """

    def __init__(self, path: Path, found: int, expected: int) -> None:
        super().__init__(
            f"{path}: schema_version={found}, this mms supports {expected}. "
            "Run `mms upgrade-config` (planned for W2+) to migrate, or downgrade mms."
        )
        self.path = path
        self.found = found
        self.expected = expected


class CorruptedConfig(MmsConfigError):
    """TOML parse failure or pydantic validation failure on load."""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason


_REGISTRY_LOCK_HOLDER_HINT = (
    "another `~/.mms` state-mutating command (`mms host sync --apply`, "
    "`mms import --apply`, or a `mms project` mutator: "
    "`init`/`enable`/`disable`/`list --prune`) appears to be running "
    "(possibly waiting at its confirmation prompt)"
)
"""Default :class:`WriteLockTimeout` attribution — names every command that
holds the default ``~/.mms/.lock``: the registry/sidecar mutators
(``mms host sync --apply``, ``mms import --apply``) and the ``mms project``
mutators (``init``/``enable``/``disable`` and ``list --prune``), which share
the same lock (#582). Locks over other domains (the proxy-config lock, #475
PR2) pass their own hint so the operator is pointed at the right family of
commands."""


class WriteLockTimeout(MmsConfigError):
    """Another process held the mms write lock past the acquisition timeout."""

    def __init__(
        self, path: Path, timeout: float, holder_hint: str = _REGISTRY_LOCK_HOLDER_HINT
    ) -> None:
        super().__init__(
            f"timed out after {timeout:.0f}s waiting for the mms write lock ({path}) — "
            f"{holder_hint}. Retry after it "
            "finishes; the lock releases automatically when that process exits."
        )
        self.path = path
        self.timeout = timeout


class StateWriteFailed(MmsConfigError):
    """The atomic write of a ``~/.mms`` state file raised an ``OSError`` (#1181).

    Raised by the ``save_*`` helpers below so ``surface_mms_state_errors``,
    already on every ``mms project`` / ``mms host`` / ``mms import`` command,
    renders it instead of a traceback. "Not replaced by this write" is a
    property of ``atomic_write_text``: it renames a finished sibling temp file
    last, and nothing after the rename raises, so an ``OSError`` out of it
    means the target is as it was. A command that writes two files reports the
    one that already landed through ``already_written``. Type only: the OS
    message quotes the path again (#1166 precedent).
    """

    def __init__(self, path: Path, kind: str, *, already_written: tuple[Path, ...] = ()) -> None:
        message = f"cannot write {path} ({kind}); the file was not replaced by this write"
        if already_written:
            message += "; already written: " + ", ".join(str(p) for p in already_written)
        super().__init__(message)
        self.path = path
        self.kind = kind
        self.already_written = already_written

    def after(self, *written: Path) -> StateWriteFailed:
        """The same failure, reported by a caller that wrote ``written`` first."""
        return StateWriteFailed(
            self.path, self.kind, already_written=(*self.already_written, *written)
        )


class WriteLockUnavailable(MmsConfigError):
    """The write lock file could not be created or opened (#1176).

    An ``OSError`` from the lock's own setup -- its directory cannot be
    created, the path is a directory, the directory is read-only -- not from
    anything the locked command did. Type only: the OS message would quote
    the path twice and, for some errors, the bytes it choked on.
    """

    def __init__(self, path: Path, exc: OSError) -> None:
        super().__init__(f"cannot open the write lock {path} ({type(exc).__name__})")
        self.path = path


# ---------------------------------------------------------------------------
# Cross-process write lock
# ---------------------------------------------------------------------------

WRITE_LOCK_TIMEOUT_SECONDS = 10.0
"""Default :func:`write_lock` acquisition timeout. Module-level so tests (and
desperate operators via monkeypatching) can shrink it without threading a
parameter through the CLI."""

_WRITE_LOCK_POLL_SECONDS = 0.05


@contextmanager
def write_lock(
    *,
    enabled: bool = True,
    timeout: float | None = None,
    lock_path: Path | None = None,
    holder_hint: str | None = None,
) -> Iterator[None]:
    """Hold the cross-process mms write lock for a load→mutate→save span.

    ``mms host sync --apply`` and ``mms import --apply`` both read the
    registry + sidecar, decide, and write both files back. The individual
    writes are atomic (:func:`memtomem_stm.utils.fileio.atomic_write_text`),
    but the read-modify-write spans are not: two concurrent ``--apply`` runs
    interleave and the loser's load goes stale — its save silently drops the
    winner's mutation. The lock serializes the whole span, *including* the
    TTY confirmation prompt (releasing around the prompt would re-open the
    stale-load window the lock exists to close).

    The OS advisory lock auto-releases when the holding process exits,
    so a crashed holder cannot wedge later runs — no stale-lock cleanup
    exists or is needed. Acquisition polls non-blocking so a held lock turns
    into :class:`WriteLockTimeout` after ``timeout`` seconds (default
    :data:`WRITE_LOCK_TIMEOUT_SECONDS`) instead of hanging the CLI behind an
    unattended prompt.

    No-ops when ``enabled`` is False (``--plan`` runs read but never write).
    POSIX uses ``flock`` and Windows uses ``msvcrt.locking``.

    ``lock_path`` / ``holder_hint`` generalize the mechanism beyond the
    ``~/.mms`` registry domain (#475 PR2): the proxy-config CLI serializes
    its ``stm_proxy.json`` + prune-backup-log mutators under a separate
    ``~/.memtomem`` lock file with its own timeout attribution. Defaults
    keep the original registry/sidecar behavior.
    """
    if not enabled:
        yield
        return
    wait = WRITE_LOCK_TIMEOUT_SECONDS if timeout is None else timeout
    if lock_path is None:
        lock_path = write_lock_path()
    # Only the lock's own setup is folded: an OSError raised by the body
    # below belongs to the command and keeps propagating (#1176).
    try:
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = open_lock_fd(lock_path)
    except OSError as exc:
        raise WriteLockUnavailable(lock_path, exc) from exc
    try:
        deadline = time.monotonic() + wait
        while True:
            if try_lock(fd):
                break
            if time.monotonic() >= deadline:
                if holder_hint is None:
                    raise WriteLockTimeout(lock_path, wait) from None
                raise WriteLockTimeout(lock_path, wait, holder_hint) from None
            time.sleep(_WRITE_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            release_lock(fd)
            fd = -1
    finally:
        if fd >= 0:
            release_lock(fd)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class RegistryServer(BaseModel):
    """A single MCP server definition stored in ``registry.toml``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    prefix: str


class RegistryConfig(BaseModel):
    """Top-level model for ``~/.mms/registry.toml``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: int = SCHEMA_VERSION
    servers: dict[str, RegistryServer] = Field(default_factory=dict)


class ProjectIndexEntry(BaseModel):
    """One row in ``projects.toml`` — auto-managed, do not hand-edit."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str
    path: str
    last_seen: str  # ISO 8601 UTC, e.g. "2026-05-01T13:24:03Z"


class ProjectsIndex(BaseModel):
    """Top-level model for ``~/.mms/projects.toml``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: int = SCHEMA_VERSION
    projects: list[ProjectIndexEntry] = Field(default_factory=list)


class ProjectMeta(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    name: str


class ProjectMcp(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    enabled: list[str] = Field(default_factory=list)


class ProjectConfig(BaseModel):
    """Top-level model for ``<project>/.mms/project.toml``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: int = SCHEMA_VERSION
    project: ProjectMeta
    mcp: ProjectMcp = Field(default_factory=ProjectMcp)


class ImportStateEntry(BaseModel):
    """Drift-detection baseline for one imported MCP server.

    Populated by ``mms import --apply`` (PR2): when an entry is written to
    ``registry.toml``, the corresponding sidecar row records the
    :func:`memtomem_stm.mms.drift.compute_drift_hash` value, the import
    timestamp, and the human-readable host-source label that was shown in
    the ``--plan`` output. PR3 reads this row to classify the next scan's
    candidate as idempotent / drift / removed.

    The ``drift_hash`` regex is locked to the two formats
    :mod:`memtomem_stm.mms.drift` knows — the keyed ``hmac-sha256:`` of hash
    version 2 and the unkeyed ``sha256:`` of version 1 — so a typo or
    hand-edit that breaks the format surfaces as ``CorruptedConfig`` on load
    instead of a confusing comparison failure later. ``drift_key_id`` names
    the key a version 2 row was stamped under.

    The three fields must agree. An unkeyed ``sha256:`` hash is version 1
    only: under any other version it would be a value this mms cannot re-key
    and must not print, kept in the sidecar by every later write. Version 2
    needs its key id. A row of a later version is otherwise loaded as written,
    since a newer mms may have its own rule for it.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    drift_hash: str = Field(pattern=r"^(sha256|hmac-sha256):[0-9a-f]{16}$")
    drift_hash_version: int = Field(ge=1)
    drift_key_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    last_imported: str  # ISO 8601 UTC, same shape as ProjectIndexEntry.last_seen
    source_label: str  # e.g. "Claude Code (user)", "Codex CLI"

    @model_validator(mode="after")
    def _known_versions_agree(self) -> ImportStateEntry:
        # Literals rather than the constants in ``mms.drift``, which imports
        # this module; a test holds the two in step.
        keyed = self.drift_hash.startswith("hmac-sha256:")
        if self.drift_hash_version == 1 and (keyed or self.drift_key_id is not None):
            raise ValueError("a version 1 drift hash is `sha256:` with no drift_key_id")
        if self.drift_hash_version != 1 and not keyed:
            raise ValueError("only a version 1 drift hash is an unkeyed `sha256:`")
        if self.drift_hash_version == 2 and self.drift_key_id is None:
            raise ValueError("a version 2 drift hash has a drift_key_id")
        return self


class ImportState(BaseModel):
    """Top-level model for ``~/.mms/import_state.toml`` (W2 sidecar)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    schema_version: int = IMPORT_STATE_SCHEMA_VERSION
    entries: dict[str, ImportStateEntry] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Load helpers
# ---------------------------------------------------------------------------


def _load_toml_dict(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise CorruptedConfig(path, f"TOML parse error: {e}") from e
    except RecursionError as e:
        # Not a TOMLDecodeError: the parser recurses per nesting level, so a
        # file nested past the interpreter's limit escaped as a traceback
        # (#1176; the proxy config readers closed the same gap in #1139).
        raise CorruptedConfig(path, "TOML nested too deeply to parse (RecursionError)") from e
    except UnicodeDecodeError as e:
        # The exception's own text quotes the offending byte; give the offset only.
        raise CorruptedConfig(path, f"not valid UTF-8 (byte offset {e.start})") from e
    except ValueError as e:
        # Ordered after the two ValueError subclasses above. The remaining
        # parse failure: an integer literal past ``sys.get_int_max_str_digits()``
        # surfaces as the plain ``ValueError`` of its conversion (#1176). Type
        # only -- the conversion's text is not quoted.
        raise CorruptedConfig(path, f"TOML value could not be parsed ({type(e).__name__})") from e
    except OSError as e:
        raise CorruptedConfig(path, f"cannot read ({type(e).__name__})") from e


def is_regular_file(path: Path) -> bool:
    """Whether ``path`` is a regular file; only a missing path counts as absent.

    A missing path or a non-directory parent is absence, as with
    ``Path.is_file``. Any other inspection failure (an unreadable parent
    directory) is a ``CorruptedConfig``: ``Path.is_file`` lets it escape as a
    ``PermissionError`` on 3.12/3.13 and reports the file as missing on 3.14.
    """
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise CorruptedConfig(path, f"cannot inspect ({type(exc).__name__})") from exc
    return stat.S_ISREG(mode)


def _present(path: Path) -> bool:
    """Whether a state file whose absence means "empty" is there to read.

    False only when it is missing (a non-directory parent counts as missing,
    as in :func:`is_regular_file`). A directory, FIFO or other non-regular
    file is a ``CorruptedConfig`` (#1349): read as absent, it was an empty
    state that the next save would try to write over. One ``stat`` decides,
    so a change between two inspections cannot mix their answers.
    """
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise CorruptedConfig(path, f"cannot inspect ({type(exc).__name__})") from exc
    if not stat.S_ISREG(mode):
        raise CorruptedConfig(path, "expected a regular file; repair this path")
    return True


def _check_schema_version(
    path: Path, raw: dict, expected: int, *, readable: tuple[int, ...] = ()
) -> None:
    """Reject a file whose version is neither ``expected`` nor in ``readable``."""
    found = raw.get("schema_version")
    if found is None:
        raise CorruptedConfig(path, "missing top-level `schema_version`")
    if not isinstance(found, int):
        raise CorruptedConfig(path, f"`schema_version` must be int, got {type(found).__name__}")
    if found != expected and found not in readable:
        try:
            str(found)
        except ValueError:
            # tomllib accepted the literal (a hex / octal / binary literal has
            # no digit limit) but rendering it in decimal is past
            # ``sys.get_int_max_str_digits()``, so the mismatch message itself
            # would raise. No such value is a schema version (#1176).
            raise CorruptedConfig(path, "`schema_version` is too large to be a version") from None
        raise SchemaVersionMismatch(path, found, expected)


def load_registry(path: Path | None = None) -> RegistryConfig:
    """Load ``registry.toml``. Returns empty config if file is missing."""
    p = path or registry_path()
    if not _present(p):
        return RegistryConfig()
    raw = _load_toml_dict(p)
    _check_schema_version(p, raw, SCHEMA_VERSION)
    try:
        return RegistryConfig.model_validate(raw)
    except ValidationError as e:
        raise CorruptedConfig(p, f"schema validation: {validation_error_summary(e)}") from e


def load_projects_index(path: Path | None = None) -> ProjectsIndex:
    """Load ``projects.toml``; only a missing file means an empty index.

    Reject non-regular paths before callers can write a project marker.
    Use stat explicitly so inspection errors cannot be mistaken for absence.
    """
    p = path or projects_index_path()
    try:
        mode = p.stat().st_mode
    except FileNotFoundError:
        return ProjectsIndex()
    except OSError as exc:
        raise CorruptedConfig(p, f"cannot inspect ({type(exc).__name__})") from exc
    if not stat.S_ISREG(mode):
        raise CorruptedConfig(p, "expected a regular file for projects index; repair this path")
    raw = _load_toml_dict(p)
    _check_schema_version(p, raw, SCHEMA_VERSION)
    try:
        return ProjectsIndex.model_validate(raw)
    except ValidationError as e:
        raise CorruptedConfig(p, f"schema validation: {validation_error_summary(e)}") from e


def load_project_config(path: Path) -> ProjectConfig:
    """Load a per-project ``project.toml``. Raises if file is missing."""
    if not is_regular_file(path):
        raise CorruptedConfig(path, "file not found")
    raw = _load_toml_dict(path)
    _check_schema_version(path, raw, SCHEMA_VERSION)
    try:
        return ProjectConfig.model_validate(raw)
    except ValidationError as e:
        raise CorruptedConfig(path, f"schema validation: {validation_error_summary(e)}") from e


def load_import_state(path: Path | None = None) -> ImportState:
    """Load the import-state sidecar. Returns empty state if file is missing.

    Uses :data:`IMPORT_STATE_SCHEMA_VERSION` — independent of registry's
    :data:`SCHEMA_VERSION` so a drift-hash algorithm bump doesn't invalidate
    registries written under the same mms version. A version 1 sidecar is
    read too; the returned ``schema_version`` is the file's, and
    :func:`save_import_state` writes the current one whatever it is given.

    Sidecar absence is the normal "no baseline yet" case (e.g. brand-new
    install, or pre-W2 user upgrading) — same idiom as :func:`load_registry`.
    """
    p = path or import_state_path()
    if not _present(p):
        return ImportState()
    raw = _load_toml_dict(p)
    _check_schema_version(
        p, raw, IMPORT_STATE_SCHEMA_VERSION, readable=_IMPORT_STATE_READABLE_VERSIONS
    )
    try:
        return ImportState.model_validate(raw)
    except ValidationError as e:
        raise CorruptedConfig(p, f"schema validation: {validation_error_summary(e)}") from e


# ---------------------------------------------------------------------------
# Save helpers
# ---------------------------------------------------------------------------


def _write_state(path: Path, text: str, *, mode: int | None) -> None:
    """``atomic_write_text`` for a state file, its ``OSError`` as a state error."""
    try:
        atomic_write_text(path, text, mode=mode, durable=True)
    except OSError as exc:
        raise StateWriteFailed(path, type(exc).__name__) from exc


def save_registry(config: RegistryConfig, path: Path | None = None) -> None:
    """Atomically write ``registry.toml`` with mode 0o600 (contains secrets)."""
    p = path or registry_path()
    _write_state(p, tomli_w.dumps(config.model_dump()), mode=_REGISTRY_MODE)


def serialize_projects_index(index: ProjectsIndex) -> str:
    """Serialize and validate UTF-8 without writing, for multi-file preflight."""
    text = tomli_w.dumps(index.model_dump())
    text.encode("utf-8")
    return text


def save_projects_index(index: ProjectsIndex, path: Path | None = None) -> None:
    """Atomically write ``projects.toml`` with mode 0o600 (paths are private)."""
    p = path or projects_index_path()
    _write_state(p, serialize_projects_index(index), mode=_PROJECTS_INDEX_MODE)


def save_project_config(config: ProjectConfig, path: Path) -> None:
    """Atomically write a per-project ``project.toml`` (committed file, default mode)."""
    _write_state(path, tomli_w.dumps(config.model_dump()), mode=_PROJECT_FILE_MODE)


def save_import_state(state: ImportState, path: Path | None = None) -> None:
    """Atomically write ``import_state.toml`` with mode 0o600.

    Always at :data:`IMPORT_STATE_SCHEMA_VERSION`, also for a state loaded from
    an older file. ``None`` fields are left out: TOML has no null.
    """
    p = path or import_state_path()
    current = state.model_copy(update={"schema_version": IMPORT_STATE_SCHEMA_VERSION})
    _write_state(p, tomli_w.dumps(current.model_dump(exclude_none=True)), mode=_IMPORT_STATE_MODE)


# ---------------------------------------------------------------------------
# Index mutation helpers (used by `mms project init` to auto-add)
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    """ISO 8601 UTC string with seconds precision and trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_project_in_index(
    index: ProjectsIndex, *, name: str, path: str, now: str | None = None
) -> ProjectsIndex:
    """Return a new index with the (name, path) row upserted.

    Match key is ``path`` (canonical), not name — same path with a renamed
    project is the same entry. ``last_seen`` is refreshed on every upsert.
    """
    ts = now or utc_now_iso()
    new_entry = ProjectIndexEntry(name=name, path=path, last_seen=ts)
    others = [p for p in index.projects if p.path != path]
    return ProjectsIndex(
        schema_version=index.schema_version,
        projects=[*others, new_entry],
    )

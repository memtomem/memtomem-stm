"""Tests for ``mms.state`` — pydantic models + atomic TOML round-trip."""

from __future__ import annotations

import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest

from memtomem_stm.mms import state
from memtomem_stm.mms.drift import canonical_form, compute_drift_hash
from helpers import bounded_outcome, set_home


@pytest.fixture
def sandbox_home(tmp_path, monkeypatch):
    """Repoint ``~/.mms`` at a sandbox dir; yield it."""
    set_home(monkeypatch, tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def test_mms_home_resolves_under_home(sandbox_home):
    assert state.mms_home() == sandbox_home / ".mms"
    assert state.registry_path() == sandbox_home / ".mms" / "registry.toml"
    assert state.projects_index_path() == sandbox_home / ".mms" / "projects.toml"
    assert state.import_state_path() == sandbox_home / ".mms" / "import_state.toml"


def test_project_marker_relpath_is_dot_mms_project_toml():
    assert state.PROJECT_MARKER_RELPATH == Path(".mms") / "project.toml"


# ---------------------------------------------------------------------------
# Registry round-trip
# ---------------------------------------------------------------------------


def test_load_registry_returns_empty_when_missing(sandbox_home):
    cfg = state.load_registry()
    assert cfg.servers == {}
    assert cfg.schema_version == state.SCHEMA_VERSION


def test_registry_round_trip(sandbox_home):
    cfg = state.RegistryConfig(
        servers={
            "filesystem": state.RegistryServer(
                command="npx",
                args=["-y", "@modelcontextprotocol/server-filesystem", "/home/user"],
                prefix="fs",
            ),
            "github": state.RegistryServer(
                command="npx",
                args=["-y", "@mcp/github"],
                env={"GITHUB_TOKEN": "ghp_secret"},
                prefix="gh",
            ),
        }
    )
    state.save_registry(cfg)
    loaded = state.load_registry()
    assert loaded == cfg


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="NTFS doesn't expose POSIX mode bits; ACL is the right primitive",
)
def test_save_registry_uses_0o600(sandbox_home):
    cfg = state.RegistryConfig(servers={"foo": state.RegistryServer(command="echo", prefix="f")})
    state.save_registry(cfg)
    mode = stat.S_IMODE(state.registry_path().stat().st_mode)
    assert mode == 0o600


# ---------------------------------------------------------------------------
# Projects index round-trip + upsert
# ---------------------------------------------------------------------------


def test_load_projects_index_returns_empty_when_missing(sandbox_home):
    idx = state.load_projects_index()
    assert idx.projects == []


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_projects_index_rejects_non_regular_path(tmp_path, kind):
    path = tmp_path / "projects.toml"
    if kind == "directory":
        path.mkdir()
    else:
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO creation requires POSIX")
        os.mkfifo(path)
    with pytest.raises(state.CorruptedConfig, match="regular file") as error:
        state.load_projects_index(path)
    assert error.value.path == path


@pytest.mark.parametrize("target_kind", ["file", "directory", "missing"])
def test_projects_index_symlink_follows_target(tmp_path, target_kind):
    target = tmp_path / "target"
    if target_kind == "file":
        state.save_projects_index(state.ProjectsIndex(), target)
    elif target_kind == "directory":
        target.mkdir()
    link = tmp_path / "projects.toml"
    try:
        link.symlink_to(target, target_is_directory=target_kind == "directory")
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks unavailable")
    if target_kind == "directory":
        with pytest.raises(state.CorruptedConfig, match="regular file"):
            state.load_projects_index(link)
    else:
        assert state.load_projects_index(link) == state.ProjectsIndex()


_STATE_FILES = pytest.mark.parametrize(
    ("loader", "save", "empty", "sample"),
    [
        (
            state.load_registry,
            state.save_registry,
            state.RegistryConfig(),
            state.RegistryConfig(servers={"fs": state.RegistryServer(command="npx", prefix="fs")}),
        ),
        (
            state.load_import_state,
            state.save_import_state,
            state.ImportState(),
            state.ImportState(
                entries={
                    "fs": state.ImportStateEntry(
                        drift_hash="sha256:40c96f4ab4762ceb",
                        drift_hash_version=1,
                        last_imported="2026-05-01T13:24:03Z",
                        source_label="Claude Code (user)",
                    )
                }
            ),
        ),
    ],
    ids=["load_registry", "load_import_state"],
)

# A loader that opened a FIFO would block forever, so that case runs in a child.
_LOAD_A_FIFO = """
import os, sys
from pathlib import Path
from memtomem_stm.mms import state
path = Path(sys.argv[1])
os.mkfifo(path)
try:
    getattr(state, sys.argv[2])(path)
except state.CorruptedConfig as exc:
    print(exc.reason)
"""


@_STATE_FILES
def test_a_directory_state_file_is_corruption_not_absence(tmp_path, loader, save, empty, sample):
    """Only a missing file is an empty state (#1349): a directory there is
    reported, the way ``load_projects_index`` already reports it."""
    path = tmp_path / "state.toml"
    path.mkdir()
    with pytest.raises(state.CorruptedConfig, match="regular file") as error:
        loader(path)
    assert error.value.path == path


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
@pytest.mark.parametrize("loader", ["load_registry", "load_import_state"])
def test_a_fifo_state_file_is_corruption_not_absence(tmp_path, loader):
    outcome = bounded_outcome(_LOAD_A_FIFO, str(tmp_path / "state.toml"), loader)
    assert outcome == "expected a regular file; repair this path"


@_STATE_FILES
@pytest.mark.parametrize("target_kind", ["file", "directory", "missing"])
def test_a_state_file_symlink_follows_its_target(
    tmp_path, loader, save, empty, sample, target_kind
):
    target = tmp_path / "target"
    if target_kind == "file":
        save(sample, target)
    elif target_kind == "directory":
        target.mkdir()
    link = tmp_path / "state.toml"
    try:
        link.symlink_to(target, target_is_directory=target_kind == "directory")
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks unavailable")
    if target_kind == "directory":
        with pytest.raises(state.CorruptedConfig, match="regular file"):
            loader(link)
    elif target_kind == "file":
        assert loader(link) == sample
    else:
        assert loader(link) == empty


@pytest.mark.parametrize("operation", ["stat", "open"])
@pytest.mark.parametrize("error_type", [PermissionError, NotADirectoryError, OSError])
def test_projects_index_io_errors_are_safe_config_errors(
    tmp_path, monkeypatch, operation, error_type
):
    path = tmp_path / "projects.toml"
    state.save_projects_index(state.ProjectsIndex(), path)
    original = getattr(Path, operation)

    def fail_index(self, *args, **kwargs):
        if self == path:
            raise error_type("private-error-detail\x1b[31m")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, operation, fail_index)
    with pytest.raises(state.CorruptedConfig) as error:
        state.load_projects_index(path)
    assert error.value.path == path
    assert error_type.__name__ in str(error.value)
    assert "private-error-detail" not in str(error.value)
    assert "\x1b" not in str(error.value)


def test_projects_index_round_trip(sandbox_home):
    idx = state.ProjectsIndex(
        projects=[
            state.ProjectIndexEntry(
                name="proj-a", path="/tmp/proj-a", last_seen="2026-05-01T13:24:03Z"
            ),
            state.ProjectIndexEntry(
                name="proj-b", path="/tmp/proj-b", last_seen="2026-04-29T09:11:00Z"
            ),
        ]
    )
    state.save_projects_index(idx)
    loaded = state.load_projects_index()
    assert loaded == idx


def test_upsert_project_replaces_by_path(sandbox_home):
    idx = state.ProjectsIndex(
        projects=[
            state.ProjectIndexEntry(
                name="old-name", path="/tmp/proj", last_seen="2026-01-01T00:00:00Z"
            ),
        ]
    )
    new_idx = state.upsert_project_in_index(
        idx, name="new-name", path="/tmp/proj", now="2026-05-01T13:24:03Z"
    )
    assert len(new_idx.projects) == 1
    assert new_idx.projects[0].name == "new-name"
    assert new_idx.projects[0].last_seen == "2026-05-01T13:24:03Z"


def test_upsert_project_appends_new_path(sandbox_home):
    idx = state.ProjectsIndex(
        projects=[
            state.ProjectIndexEntry(
                name="proj-a", path="/tmp/proj-a", last_seen="2026-01-01T00:00:00Z"
            ),
        ]
    )
    new_idx = state.upsert_project_in_index(
        idx, name="proj-b", path="/tmp/proj-b", now="2026-05-01T13:24:03Z"
    )
    assert len(new_idx.projects) == 2
    assert {p.name for p in new_idx.projects} == {"proj-a", "proj-b"}


def test_utc_now_iso_format(sandbox_home):
    s = state.utc_now_iso()
    # 2026-05-01T13:24:03Z
    assert len(s) == 20
    assert s.endswith("Z")
    assert s[10] == "T"


# ---------------------------------------------------------------------------
# Import-state sidecar (W2 drift-detection foundation)
# ---------------------------------------------------------------------------


def test_save_import_state_creates_directory_on_fresh_home(sandbox_home):
    """``save_import_state`` must create ``~/.mms`` itself when no prior
    ``save_registry`` has run. Pinned as the *first* test in this section
    so a directory-creation regression localizes immediately rather than
    cascading through every later sidecar test (one-glance diagnosis vs
    bisect)."""
    assert not state.mms_home().exists()  # precondition
    s = state.ImportState(
        entries={
            "x": state.ImportStateEntry(
                drift_hash="sha256:0123456789abcdef",
                drift_hash_version=1,
                last_imported="2026-05-01T13:24:03Z",
                source_label="test",
            )
        }
    )
    state.save_import_state(s)
    assert state.import_state_path().exists()
    assert state.load_import_state() == s


def test_load_import_state_returns_empty_when_missing(sandbox_home):
    s = state.load_import_state()
    assert s.entries == {}
    assert s.schema_version == state.IMPORT_STATE_SCHEMA_VERSION


def test_import_state_round_trip(sandbox_home):
    s = state.ImportState(
        entries={
            "filesystem": state.ImportStateEntry(
                drift_hash="sha256:40c96f4ab4762ceb",
                drift_hash_version=1,
                last_imported="2026-05-01T13:24:03Z",
                source_label="Claude Code (user)",
            ),
            "github": state.ImportStateEntry(
                drift_hash="sha256:1234567890abcdef",
                drift_hash_version=1,
                last_imported="2026-05-01T13:24:03Z",
                source_label="Codex CLI",
            ),
        }
    )
    state.save_import_state(s)
    loaded = state.load_import_state()
    assert loaded == s


@pytest.mark.parametrize(
    "server",
    [
        state.RegistryServer(command="echo", prefix="x"),
        state.RegistryServer(command="npx", args=["-y", "@mcp/fs"], prefix="fs"),
        state.RegistryServer(command="npx", env={"TOKEN": "x"}, prefix="t"),
        state.RegistryServer(command="npx", args=["a"], env={"A": "1", "B": "2"}, prefix="ax"),
        state.RegistryServer(command="echo", env={"MSG": "héllo 🌍"}, prefix="u"),
        state.RegistryServer(command="echo", args=[], env={}, prefix="e"),
    ],
    ids=["bare", "args", "env", "args+env", "unicode-env", "empty-explicit"],
)
def test_save_load_preserves_drift_hash(sandbox_home, server: state.RegistryServer):
    """Round-trip pin: ``save_registry`` → ``load_registry`` must preserve
    server identity along three independent axes — pydantic equality,
    canonical bytes, and the derived drift hash. This test was punted from
    PR1 review and lands as PR2's first commit *unconditional* (per the
    22h-late-regression policy); it must be green against current main
    *before* any wire-in, so the wire-in commit can only stay green by
    keeping the contract intact.

    The three oracles are deliberately on different layers — pydantic ``==``
    today implies the other two, but a future ``model_validator`` (e.g.
    one that strips trailing whitespace from ``command``) could break the
    implication. Only a separate ``canonical_form`` oracle catches that.
    The hash is derived from canonical_form, so if its truncation width
    or algorithm ever swaps, the canonical_form oracle still pins what
    we actually care about (byte-stable canonical bytes across save/load).
    """
    cfg = state.RegistryConfig(servers={"x": server})
    state.save_registry(cfg)
    loaded = state.load_registry()

    assert loaded.servers["x"] == server
    assert canonical_form(loaded.servers["x"]) == canonical_form(server)
    key = bytes(range(32))
    assert compute_drift_hash(loaded.servers["x"], key) == compute_drift_hash(server, key)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="NTFS doesn't expose POSIX mode bits; ACL is the right primitive",
)
def test_save_import_state_uses_0o600(sandbox_home):
    s = state.ImportState(
        entries={
            "x": state.ImportStateEntry(
                drift_hash="sha256:0123456789abcdef",
                drift_hash_version=1,
                last_imported="2026-05-01T13:24:03Z",
                source_label="Cursor (user)",
            )
        }
    )
    state.save_import_state(s)
    mode = stat.S_IMODE(state.import_state_path().stat().st_mode)
    assert mode == 0o600


def test_import_state_schema_version_mismatch(tmp_path):
    target = tmp_path / "import_state.toml"
    target.write_text("schema_version = 3\n[entries]\n", encoding="utf-8")
    with pytest.raises(state.SchemaVersionMismatch) as exc_info:
        state.load_import_state(target)
    assert exc_info.value.found == 3
    assert exc_info.value.path == target
    # Error message names the *sidecar* expected version, not the registry's
    # — proves the SchemaVersionMismatch.expected plumbing reaches the user.
    assert exc_info.value.expected == state.IMPORT_STATE_SCHEMA_VERSION
    assert f"this mms supports {state.IMPORT_STATE_SCHEMA_VERSION}" in str(exc_info.value)


def test_sidecar_version_decoupled_from_registry(tmp_path, monkeypatch):
    """Bumping ``SCHEMA_VERSION`` (registry/projects/project) must NOT
    invalidate sidecars written under ``IMPORT_STATE_SCHEMA_VERSION = 1``.
    Guards the docstring claim that the two version axes are independent.
    """
    # Simulate a future mms where registry shape evolved to v2 but the
    # sidecar shape stayed at v1.
    monkeypatch.setattr(state, "SCHEMA_VERSION", 2)
    target = tmp_path / "import_state.toml"
    target.write_text(
        "schema_version = 1\n[entries.foo]\n"
        'drift_hash = "sha256:0123456789abcdef"\n'
        "drift_hash_version = 1\n"
        'last_imported = "2026-05-01T13:24:03Z"\n'
        'source_label = "test"\n',
        encoding="utf-8",
    )
    loaded = state.load_import_state(target)
    assert "foo" in loaded.entries
    assert loaded.schema_version == 1


def test_sidecar_rejects_when_only_sidecar_version_bumps(tmp_path, monkeypatch):
    """Symmetric to the previous: bumping only the sidecar version must
    flip sidecar load to mismatch *without* affecting the registry path.
    """
    monkeypatch.setattr(state, "IMPORT_STATE_SCHEMA_VERSION", 3)
    # A sidecar of a version the new code does not read (expects v3, also
    # reads v1) → mismatch
    target = tmp_path / "import_state.toml"
    target.write_text("schema_version = 2\n[entries]\n", encoding="utf-8")
    with pytest.raises(state.SchemaVersionMismatch) as exc_info:
        state.load_import_state(target)
    assert exc_info.value.expected == 3

    # Registry under same monkeypatched env is unaffected — uses SCHEMA_VERSION (still 1)
    reg_path = tmp_path / "registry.toml"
    reg_path.write_text("schema_version = 1\n[servers]\n", encoding="utf-8")
    assert state.load_registry(reg_path).servers == {}


def test_registry_validation_error_does_not_echo_values(tmp_path):
    """A mistyped ``env`` value is a token more often than not; the CLI
    surfaces ``CorruptedConfig`` text as a clean error, so it must carry the
    failing location and error type, never the value pydantic would quote as
    ``input_value=``."""
    secret = "sk-live-registry-canary"
    reg_path = tmp_path / "registry.toml"
    reg_path.write_text(
        "schema_version = 1\n[servers.gh]\n"
        'command = "gh-mcp"\nprefix = "gh"\n'
        f'env = {{ GITHUB_TOKEN = ["{secret}"] }}\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig) as exc_info:
        state.load_registry(reg_path)
    assert secret not in str(exc_info.value)
    assert exc_info.value.reason == "schema validation: servers.gh.env.GITHUB_TOKEN (string_type)"


def test_import_state_extra_field_rejected(tmp_path):
    """Sidecar shape is locked by ``extra="forbid"`` — an unknown column on
    an entry must be a CorruptedConfig, not a silent accept."""
    target = tmp_path / "import_state.toml"
    target.write_text(
        "schema_version = 1\n[entries.foo]\n"
        'drift_hash = "sha256:0000000000000000"\n'
        "drift_hash_version = 1\n"
        'last_imported = "2026-05-01T13:24:03Z"\n'
        'source_label = "test"\n'
        'unknown = "boom"\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig):
        state.load_import_state(target)


@pytest.mark.parametrize(
    "bad_hash",
    [
        "garbage",  # no prefix, no hex
        "sha256:GHIJ567890ABCDEF",  # non-hex chars
        "sha256:abc123",  # too short
        "sha256:0123456789abcdef0",  # too long
        "md5:0123456789abcdef",  # wrong algorithm prefix
        "0123456789abcdef",  # missing prefix
    ],
)
def test_import_state_rejects_malformed_drift_hash(tmp_path, bad_hash: str):
    """Pydantic ``Field(pattern=...)`` rejects sidecars with hashes that
    don't match the format ``compute_drift_hash`` produces. Catches PR2
    typos / hand-edits at load time instead of at comparison time."""
    target = tmp_path / "import_state.toml"
    target.write_text(
        f"schema_version = 1\n[entries.foo]\n"
        f'drift_hash = "{bad_hash}"\n'
        "drift_hash_version = 1\n"
        'last_imported = "2026-05-01T13:24:03Z"\n'
        'source_label = "test"\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig):
        state.load_import_state(target)


@pytest.mark.parametrize("bad_version", [0, -1])
def test_import_state_rejects_non_positive_drift_hash_version(tmp_path, bad_version: int):
    """``Field(ge=1)`` excludes 0 / negative — our ``HASH_VERSION`` starts
    at 1 and only grows."""
    target = tmp_path / "import_state.toml"
    target.write_text(
        f"schema_version = 1\n[entries.foo]\n"
        'drift_hash = "sha256:0123456789abcdef"\n'
        f"drift_hash_version = {bad_version}\n"
        'last_imported = "2026-05-01T13:24:03Z"\n'
        'source_label = "test"\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig):
        state.load_import_state(target)


def test_import_state_on_disk_shape(sandbox_home):
    s = state.ImportState(
        entries={
            "filesystem": state.ImportStateEntry(
                drift_hash="sha256:40c96f4ab4762ceb",
                drift_hash_version=1,
                last_imported="2026-05-01T13:24:03Z",
                source_label="Claude Code (user)",
            )
        }
    )
    state.save_import_state(s)
    raw = tomllib.loads(state.import_state_path().read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert raw["entries"]["filesystem"]["drift_hash"] == "sha256:40c96f4ab4762ceb"
    assert raw["entries"]["filesystem"]["drift_hash_version"] == 1
    assert raw["entries"]["filesystem"]["source_label"] == "Claude Code (user)"
    # A version 1 row has no key id, and TOML has no null to write one as.
    assert "drift_key_id" not in raw["entries"]["filesystem"]


_V1_SIDECAR = (
    "schema_version = 1\n[entries.foo]\n"
    'drift_hash = "sha256:0123456789abcdef"\n'
    "drift_hash_version = 1\n"
    'last_imported = "2026-05-01T13:24:03Z"\n'
    'source_label = "test"\n'
)


def test_a_version_1_sidecar_loads_and_is_saved_as_the_current_version(tmp_path):
    """The file an earlier release wrote must keep loading: rejecting it would
    cost every entry its baseline on upgrade. The next save moves it forward,
    so an older mms then refuses the file by version instead of misreading it.
    """
    target = tmp_path / "import_state.toml"
    target.write_text(_V1_SIDECAR, encoding="utf-8")

    loaded = state.load_import_state(target)
    assert loaded.schema_version == 1
    assert loaded.entries["foo"].drift_hash == "sha256:0123456789abcdef"
    assert loaded.entries["foo"].drift_key_id is None

    state.save_import_state(loaded, target)
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    assert raw["schema_version"] == state.IMPORT_STATE_SCHEMA_VERSION == 2
    assert state.load_import_state(target).entries == loaded.entries


def test_a_keyed_row_round_trips_with_its_key_id(sandbox_home):
    s = state.ImportState(
        entries={
            "x": state.ImportStateEntry(
                drift_hash="hmac-sha256:0123456789abcdef",
                drift_hash_version=2,
                drift_key_id="fedcba9876543210",
                last_imported="2026-11-14T00:00:00Z",
                source_label="Cursor (user)",
            )
        }
    )
    state.save_import_state(s)
    raw = tomllib.loads(state.import_state_path().read_text(encoding="utf-8"))
    assert raw["entries"]["x"]["drift_key_id"] == "fedcba9876543210"
    assert state.load_import_state() == s


@pytest.mark.parametrize(
    ("version", "drift_hash", "key_id"),
    [
        (1, "hmac-sha256:0123456789abcdef", None),
        (1, "sha256:0123456789abcdef", "fedcba9876543210"),
        (2, "sha256:0123456789abcdef", "fedcba9876543210"),
        (2, "hmac-sha256:0123456789abcdef", None),
        (2, "sha256:0123456789abcdef", None),
        (3, "sha256:0123456789abcdef", None),
        (3, "sha256:0123456789abcdef", "fedcba9876543210"),
    ],
    ids=[
        "v1-keyed-hash",
        "v1-with-key-id",
        "v2-unkeyed-hash",
        "v2-no-key-id",
        "v2-as-v1",
        "v3-unkeyed-hash",
        "v3-unkeyed-hash-with-key-id",
    ],
)
def test_import_state_rejects_a_row_whose_fields_disagree(
    tmp_path, version: int, drift_hash: str, key_id: str | None
):
    """Each known hash version has one shape, and an unkeyed ``sha256:`` hash
    is version 1 only. Under any other version it would be a value this mms
    can neither re-key nor print, and every later write would keep it in the
    sidecar."""
    target = tmp_path / "import_state.toml"
    lines = [
        "schema_version = 2",
        "[entries.foo]",
        f'drift_hash = "{drift_hash}"',
        f"drift_hash_version = {version}",
        'last_imported = "2026-05-01T13:24:03Z"',
        'source_label = "test"',
    ]
    if key_id is not None:
        lines.append(f'drift_key_id = "{key_id}"')
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(state.CorruptedConfig) as exc_info:
        state.load_import_state(target)
    # Location and error type only: no stored value is quoted.
    assert "0123456789abcdef" not in str(exc_info.value)
    assert "fedcba9876543210" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("drift_hash", "key_id"),
    [
        ("hmac-sha256:0123456789abcdef", None),
        ("hmac-sha256:0123456789abcdef", "fedcba9876543210"),
    ],
)
def test_import_state_loads_a_keyed_row_of_an_unknown_hash_version(tmp_path, drift_hash, key_id):
    """A newer mms may have its own rule for its rows; this one only has to
    load them (and report ``no_baseline``), not reject the whole sidecar."""
    target = tmp_path / "import_state.toml"
    lines = [
        "schema_version = 2",
        "[entries.foo]",
        f'drift_hash = "{drift_hash}"',
        "drift_hash_version = 3",
        'last_imported = "2026-05-01T13:24:03Z"',
        'source_label = "test"',
    ]
    if key_id is not None:
        lines.append(f'drift_key_id = "{key_id}"')
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert state.load_import_state(target).entries["foo"].drift_hash_version == 3


@pytest.mark.parametrize("bad_key_id", ["", "abc", "FEDCBA9876543210", "g" * 16, "0" * 17])
def test_import_state_rejects_malformed_drift_key_id(tmp_path, bad_key_id: str):
    target = tmp_path / "import_state.toml"
    target.write_text(
        "schema_version = 2\n[entries.foo]\n"
        'drift_hash = "hmac-sha256:0123456789abcdef"\n'
        "drift_hash_version = 2\n"
        f'drift_key_id = "{bad_key_id}"\n'
        'last_imported = "2026-05-01T13:24:03Z"\n'
        'source_label = "test"\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig):
        state.load_import_state(target)


# ---------------------------------------------------------------------------
# ProjectConfig round-trip
# ---------------------------------------------------------------------------


def test_project_config_round_trip(tmp_path):
    target = tmp_path / ".mms" / "project.toml"
    cfg = state.ProjectConfig(
        project=state.ProjectMeta(name="memtomem-stm"),
        mcp=state.ProjectMcp(enabled=["filesystem", "github"]),
    )
    state.save_project_config(cfg, target)
    loaded = state.load_project_config(target)
    assert loaded == cfg


def test_project_config_load_missing_raises(tmp_path):
    target = tmp_path / "nope.toml"
    with pytest.raises(state.CorruptedConfig) as exc_info:
        state.load_project_config(target)
    assert "file not found" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Schema version + corruption errors
# ---------------------------------------------------------------------------


def test_schema_version_mismatch_distinct_from_corruption(tmp_path):
    target = tmp_path / "project.toml"
    target.write_text(
        'schema_version = 2\n[project]\nname = "x"\n[mcp]\nenabled = []\n', encoding="utf-8"
    )
    with pytest.raises(state.SchemaVersionMismatch) as exc_info:
        state.load_project_config(target)
    assert exc_info.value.found == 2
    assert exc_info.value.path == target
    # And: message points at upgrade-config (W2+)
    assert "upgrade-config" in str(exc_info.value)


def test_missing_schema_version_is_corruption(tmp_path):
    target = tmp_path / "project.toml"
    target.write_text('[project]\nname = "x"\n[mcp]\nenabled = []\n', encoding="utf-8")
    with pytest.raises(state.CorruptedConfig) as exc_info:
        state.load_project_config(target)
    assert "schema_version" in exc_info.value.reason
    # And: not a SchemaVersionMismatch — a different code path
    assert not isinstance(exc_info.value, state.SchemaVersionMismatch)


def test_toml_parse_error_is_corruption(tmp_path):
    target = tmp_path / "project.toml"
    target.write_text("this is = not [valid toml\n", encoding="utf-8")
    with pytest.raises(state.CorruptedConfig) as exc_info:
        state.load_project_config(target)
    assert "TOML parse error" in exc_info.value.reason


# A valid prefix with a canary and a multibyte character, then a byte UTF-8
# rejects. Two prefix lengths, so a fixed offset in the message cannot pass.
_NON_UTF8_PREFIXES = [
    "schema_version = 1\n# sk-live-utf8-canary \uac00\n".encode(),
    "# sk-live-utf8-canary\n".encode(),
]


@pytest.mark.parametrize("prefix", _NON_UTF8_PREFIXES, ids=["multibyte", "short"])
@pytest.mark.parametrize(
    "loader",
    [
        state.load_registry,
        state.load_projects_index,
        state.load_project_config,
        state.load_import_state,
    ],
    ids=lambda f: f.__name__,
)
def test_non_utf8_file_is_corruption_without_its_bytes(tmp_path, loader, prefix):
    target = tmp_path / "state.toml"
    target.write_bytes(prefix + b"\xff\xfe")
    with pytest.raises(state.CorruptedConfig) as exc_info:
        loader(target)
    assert exc_info.value.path == target
    assert exc_info.value.reason == f"not valid UTF-8 (byte offset {len(prefix)})"
    assert "canary" not in str(exc_info.value)


_ALL_LOADERS = [
    state.load_registry,
    state.load_projects_index,
    state.load_project_config,
    state.load_import_state,
]


def _fail_for(monkeypatch, method: str, target: Path) -> None:
    """Make ``Path.<method>`` raise ``PermissionError`` for ``target`` only.

    ``chmod`` cannot produce this on Windows or as root, so it is injected.
    """
    real = getattr(Path, method)

    def fake(self, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, fake)


@pytest.mark.parametrize("loader", _ALL_LOADERS, ids=lambda f: f.__name__)
def test_unreadable_file_is_corruption(tmp_path, monkeypatch, loader):
    target = tmp_path / "state.toml"
    target.write_text("schema_version = 1\n", encoding="utf-8")
    _fail_for(monkeypatch, "open", target)
    with pytest.raises(state.CorruptedConfig) as exc_info:
        loader(target)
    assert exc_info.value.path == target
    assert exc_info.value.reason == "cannot read (PermissionError)"


@pytest.mark.parametrize("loader", _ALL_LOADERS, ids=lambda f: f.__name__)
def test_uninspectable_file_is_corruption_not_absence(tmp_path, monkeypatch, loader):
    # An unreadable parent directory fails ``stat``; that is not "missing".
    target = tmp_path / "state.toml"
    target.write_text("schema_version = 1\n", encoding="utf-8")
    _fail_for(monkeypatch, "stat", target)
    with pytest.raises(state.CorruptedConfig) as exc_info:
        loader(target)
    assert exc_info.value.path == target
    assert exc_info.value.reason == "cannot inspect (PermissionError)"


@pytest.mark.parametrize(
    ("loader", "empty"),
    [(state.load_registry, state.RegistryConfig()), (state.load_import_state, state.ImportState())],
    ids=["load_registry", "load_import_state"],
)
def test_missing_file_under_a_non_directory_is_still_absence(tmp_path, loader, empty):
    parent = tmp_path / "not-a-dir"
    parent.write_text("", encoding="utf-8")
    assert loader(parent / "state.toml") == empty
    assert loader(tmp_path / "absent.toml") == empty


def test_extra_field_rejected(tmp_path):
    target = tmp_path / "project.toml"
    target.write_text(
        'schema_version = 1\n[project]\nname = "x"\nextra_unknown = "boom"\n[mcp]\nenabled = []\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig):
        state.load_project_config(target)


def test_schema_version_wrong_type(tmp_path):
    target = tmp_path / "project.toml"
    target.write_text(
        'schema_version = "1"\n[project]\nname = "x"\n[mcp]\nenabled = []\n',
        encoding="utf-8",
    )
    with pytest.raises(state.CorruptedConfig) as exc_info:
        state.load_project_config(target)
    assert "must be int" in exc_info.value.reason


# ---------------------------------------------------------------------------
# TOML on-disk shape sanity (matches RFC §5.3 examples)
# ---------------------------------------------------------------------------


def test_registry_on_disk_shape_matches_rfc(sandbox_home):
    cfg = state.RegistryConfig(
        servers={
            "filesystem": state.RegistryServer(command="npx", args=["-y", "@mcp/fs"], prefix="fs")
        }
    )
    state.save_registry(cfg)
    raw = tomllib.loads(state.registry_path().read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert raw["servers"]["filesystem"]["command"] == "npx"
    assert raw["servers"]["filesystem"]["prefix"] == "fs"


def test_projects_index_on_disk_shape_matches_rfc(sandbox_home):
    idx = state.ProjectsIndex(
        projects=[
            state.ProjectIndexEntry(name="x", path="/tmp/x", last_seen="2026-05-01T13:24:03Z")
        ]
    )
    state.save_projects_index(idx)
    raw = tomllib.loads(state.projects_index_path().read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    # RFC §5.3 uses [[projects]] array-of-tables
    assert isinstance(raw["projects"], list)
    assert raw["projects"][0]["name"] == "x"


def test_project_config_on_disk_shape_matches_rfc(tmp_path):
    target = tmp_path / "project.toml"
    cfg = state.ProjectConfig(
        project=state.ProjectMeta(name="proj"),
        mcp=state.ProjectMcp(enabled=["a", "b"]),
    )
    state.save_project_config(cfg, target)
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert raw["project"]["name"] == "proj"
    assert raw["mcp"]["enabled"] == ["a", "b"]

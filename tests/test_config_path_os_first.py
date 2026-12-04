"""A config path the OS cannot open loads as ``unreadable``; it never raises (#1638).

``ProxyConfig.load_from_file_with_status`` asks the OS about the path as
written before anything normalizes it. ``resolve()`` is display only: a
lexical ``..`` must never swap the configured file for a readable sibling,
and a resolution failure (a symlink loop raises ``RuntimeError`` on 3.12) must
not escape the loader. ``ProxyConfigLoader`` follows the same rule so that
the server's hot-reload path cannot crash where the one-shot load did not.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import set_home

from memtomem_stm.proxy.config import (
    ProxyConfig,
    ProxyConfigLoader,
    collect_proxy_env_overrides,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink/permission layouts")

_VALID = {"enabled": True, "max_description_chars": 1234}


def _write(path: Path, data: dict | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_VALID if data is None else data))
    return path


def _refuse_stat(monkeypatch: pytest.MonkeyPatch, target: Path, exc: BaseException) -> None:
    """Make ``os.stat`` of *target* (any spelling of it) raise *exc*."""
    spellings = {os.fspath(target), os.fspath(target.resolve())}
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if os.fspath(path) in spellings:
            raise exc
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)


_UNREADABLE = [
    pytest.param(PermissionError(errno.EACCES, "Permission denied"), id="eacces"),
    pytest.param(OSError(errno.ELOOP, "Too many levels of symbolic links"), id="eloop"),
    pytest.param(ValueError("embedded null byte"), id="nul"),
]


# ---------------------------------------------------------------------------
# Regression: failures examining the path become ``unreadable``
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_ok", [True, False])
@pytest.mark.parametrize("exc", _UNREADABLE)
def test_a_path_the_os_refuses_to_examine_is_unreadable(
    tmp_path, monkeypatch, caplog, exc, missing_ok
):
    path = _write(tmp_path / "proxy.json")
    _refuse_stat(monkeypatch, path, exc)

    with caplog.at_level(logging.WARNING):
        result = ProxyConfig.load_from_file_with_status(path, missing_ok=missing_ok)

    assert result.config is None
    assert (result.error, result.error_kind) == (type(exc).__name__, "unreadable")
    failures = [r for r in caplog.records if "Failed to parse proxy config" in r.getMessage()]
    assert len(failures) == 1


@pytest.mark.parametrize("missing_ok", [True, False])
@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(RuntimeError("Could not determine home directory."), id="no-home"),
        pytest.param(ValueError("embedded null byte"), id="nul-in-user"),
    ],
)
def test_a_path_whose_home_cannot_be_expanded_is_unreadable(tmp_path, monkeypatch, exc, missing_ok):
    def refuse(self):
        raise exc

    monkeypatch.setattr(Path, "expanduser", refuse)

    result = ProxyConfig.load_from_file_with_status(
        Path("~/.memtomem/stm_proxy.json"), missing_ok=missing_ok
    )

    assert result.config is None
    assert (result.error, result.error_kind) == (type(exc).__name__, "unreadable")


def _unexpandable_beside_a_literal_directory(tmp_path, monkeypatch) -> Path:
    """``~nosuchuser-1638/c.json``, with a valid file at that literal path under the cwd."""
    user = "nosuchuser-1638"
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / f"~{user}" / "c.json")
    return Path(f"~{user}/c.json")


def test_an_unexpandable_path_never_reads_a_literal_directory(tmp_path, monkeypatch, caplog):
    """Expansion failing is forced, so this holds on every platform: Windows'
    ``expanduser`` never raises for an unknown ``~user``."""
    spelled = _unexpandable_beside_a_literal_directory(tmp_path, monkeypatch)

    def refuse(self):
        raise RuntimeError("Can't determine home directory")

    monkeypatch.setattr(Path, "expanduser", refuse)

    with caplog.at_level(logging.WARNING):
        result = ProxyConfig.load_from_file_with_status(spelled, missing_ok=False)

    assert (result.config, result.error, result.error_kind) == (None, "RuntimeError", "unreadable")
    # Named as configured, not invented under the working directory.
    (warning,) = [r.getMessage() for r in caplog.records]
    assert f"config {spelled}:" in warning

    loader = ProxyConfigLoader(spelled)
    assert loader.get().max_description_chars != _VALID["max_description_chars"]


@posix_only
def test_an_unknown_user_is_unreadable_and_never_reads_a_literal_directory(tmp_path, monkeypatch):
    # A real ``~user`` that does not exist: POSIX expanduser raises RuntimeError.
    spelled = _unexpandable_beside_a_literal_directory(tmp_path, monkeypatch)

    result = ProxyConfig.load_from_file_with_status(spelled, missing_ok=False)

    assert (result.config, result.error_kind) == (None, "unreadable")

    loader = ProxyConfigLoader(spelled)
    assert loader.get().max_description_chars != _VALID["max_description_chars"]


@posix_only
def test_a_nul_in_the_user_component_is_unreadable(tmp_path):
    result = ProxyConfig.load_from_file_with_status(Path("~a\0b/c.json"), missing_ok=False)

    assert (result.config, result.error_kind) == (None, "unreadable")
    ProxyConfigLoader(Path("~a\0b/c.json")).get()  # constructs and answers; no raise


# ---------------------------------------------------------------------------
# Regression: real layouts, and no lexical swap to a sibling file
# ---------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("missing_ok", [True, False])
def test_a_self_looped_memtomem_dir_is_unreadable(tmp_path, monkeypatch, missing_ok):
    monkeypatch.setenv("HOME", str(tmp_path))
    os.symlink(tmp_path / ".memtomem", tmp_path / ".memtomem")

    result = ProxyConfig.load_from_file_with_status(
        Path("~/.memtomem/stm_proxy.json"), missing_ok=missing_ok
    )

    # os.stat runs before anything resolves, so a loop is ELOOP on every version.
    assert (result.config, result.error, result.error_kind) == (None, "OSError", "unreadable")


@posix_only
@pytest.mark.parametrize(
    ("spelling", "kind"),
    [
        pytest.param("loop/../proxy.json", "unreadable", id="loop"),
        pytest.param("plainfile/../proxy.json", None, id="file-ancestor"),
        pytest.param("nope/../proxy.json", None, id="missing-ancestor"),
    ],
)
def test_dot_dot_never_swaps_in_a_readable_sibling(tmp_path, caplog, spelling, kind):
    _write(tmp_path / "proxy.json")
    (tmp_path / "plainfile").write_text("x")
    os.symlink(tmp_path / "loop", tmp_path / "loop")

    with caplog.at_level(logging.DEBUG, logger="memtomem_stm.proxy.config"):
        result = ProxyConfig.load_from_file_with_status(tmp_path / spelling, missing_ok=False)

    # The sibling must not be loaded: open() of the configured spelling fails.
    assert result.config is None
    assert result.error_kind == kind
    # Nor named: the warning (unreadable) or the debug line (missing) about
    # this path shows the spelling, not the sibling.
    assert caplog.records
    for record in caplog.records:
        assert str(tmp_path / spelling) in record.getMessage()

    loader = ProxyConfigLoader(tmp_path / spelling)
    assert loader.get().max_description_chars != _VALID["max_description_chars"]


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_a_file_under_an_unsearchable_directory_is_unreadable(tmp_path):
    locked = tmp_path / "locked"
    path = _write(locked / "proxy.json")
    locked.chmod(0)
    try:
        result = ProxyConfig.load_from_file_with_status(path, missing_ok=False)
        loader = ProxyConfigLoader(path)
        loader.get()
    finally:
        locked.chmod(0o700)

    assert (result.config, result.error, result.error_kind) == (
        None,
        "PermissionError",
        "unreadable",
    )


@posix_only
def test_a_nul_in_the_bare_env_config_path_is_unreadable(monkeypatch, tmp_path, caplog):
    from memtomem_stm.config import STMConfig

    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEMTOMEM_STM_PROXY", json.dumps({"config_path": "/tmp/a\u0000b.json"}))
    config = STMConfig()
    assert "\0" in str(config.proxy.config_path)

    with caplog.at_level(logging.WARNING):
        result = ProxyConfig.load_from_file_with_status(config.proxy.config_path, missing_ok=False)

    assert (result.config, result.error, result.error_kind) == (None, "ValueError", "unreadable")
    # The warning names the path escaped: the NUL never reaches the log as itself.
    (warning,) = [r.getMessage() for r in caplog.records]
    assert "/tmp/a\\u0000b.json" in warning
    assert "\0" not in warning


# ---------------------------------------------------------------------------
# ProxyConfigLoader
# ---------------------------------------------------------------------------


@posix_only
def test_loader_constructs_on_a_looped_path(tmp_path):
    os.symlink(tmp_path / "loop", tmp_path / "loop")

    loader = ProxyConfigLoader(tmp_path / "loop" / "proxy.json")

    assert isinstance(loader.get(), ProxyConfig)


def test_loader_constructs_with_a_relative_path_under_a_deleted_cwd(tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    if sys.platform == "win32":
        pytest.skip("Windows cannot remove the current directory")
    gone.rmdir()

    loader = ProxyConfigLoader(Path("proxy.json"))

    assert isinstance(loader.get(), ProxyConfig)


def test_unseeded_loader_keeps_env_overrides_when_stat_fails(tmp_path, monkeypatch):
    """Only ``get()``'s own mtime stat fails, once, so the load behind it still
    reaches and reads the (invalid) file: unchanged code then fell back to bare
    defaults and dropped the env override."""
    path = tmp_path / "proxy.json"
    path.write_text("{ not json")
    overrides = collect_proxy_env_overrides({"MEMTOMEM_STM_PROXY__MAX_DESCRIPTION_CHARS": "777"})
    loader = ProxyConfigLoader(path, env_overrides=overrides)

    real_stat = Path.stat
    failures = {"left": 1}

    def failing_once(self, *args, **kwargs):
        if self == loader._path and failures["left"]:
            failures["left"] -= 1
            raise OSError(errno.EIO, "I/O error")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_once)
    assert loader.get().max_description_chars == 777
    assert failures["left"] == 0
    assert loader.current is None

    _write(path)  # repaired: "enabled": true comes from the file, the env still wins
    repaired = loader.get()
    assert (repaired.enabled, repaired.max_description_chars) == (True, 777)
    assert loader.current is repaired


def test_seeded_loader_keeps_its_snapshot_through_a_path_error(tmp_path, monkeypatch):
    """A ``ValueError`` from the path (an embedded NUL raises one) used to escape
    ``seed()`` and ``get()``, which caught only ``OSError``."""
    path = _write(tmp_path / "proxy.json")
    loader = ProxyConfigLoader(path)
    real_stat = Path.stat
    broken = {"on": True}

    def stat(self, *args, **kwargs):
        if self == loader._path and broken["on"]:
            raise ValueError("embedded null byte")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    seeded = ProxyConfig(max_description_chars=999)
    loader.seed(seeded)
    assert loader.get() is seeded
    assert loader.current is seeded

    broken["on"] = False
    _write(path, {"enabled": True, "max_description_chars": 4321})
    assert loader.get().max_description_chars == 4321


@posix_only
def test_loader_follows_a_retargeted_symlink(tmp_path):
    """The loader holds the configured spelling, not a target resolved at
    construction: unchanged code resolved ``link`` to ``a`` up front and never
    saw the files under ``b`` or ``c``."""
    real_a, real_b, real_c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    for d in (real_a, real_b, real_c):
        d.mkdir()
    link = tmp_path / "link"
    os.symlink(real_a, link)
    loader = ProxyConfigLoader(link / "proxy.json")

    link.unlink()
    os.symlink(real_b, link)
    _write(real_b / "proxy.json", {"enabled": True, "max_description_chars": 2222})
    assert loader.get().max_description_chars == 2222

    _write(real_c / "proxy.json", {"enabled": True, "max_description_chars": 3333})
    link.unlink()
    os.symlink(real_c, link)
    assert loader.get().max_description_chars == 3333


@posix_only
def test_loader_reloads_a_retarget_to_a_file_with_the_same_mtime(tmp_path):
    """A change is the mtime or the file's identity moving: two targets that
    share an mtime are still two files."""
    real_a, real_b = tmp_path / "a", tmp_path / "b"
    first = _write(real_a / "proxy.json", {"enabled": True, "max_description_chars": 1111})
    second = _write(real_b / "proxy.json", {"enabled": True, "max_description_chars": 2222})
    stamp = first.stat().st_mtime
    os.utime(second, (stamp, stamp))
    link = tmp_path / "link"
    os.symlink(real_a, link)
    loader = ProxyConfigLoader(link / "proxy.json")
    assert loader.get().max_description_chars == 1111

    link.unlink()
    os.symlink(real_b, link)

    assert loader.get().max_description_chars == 2222


_needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


def _bounded(call):
    """Run *call* in a daemon thread; a call that blocks fails instead of hanging."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(call())
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert outcome, "the call blocked"
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


@_needs_fifo
def test_a_fifo_config_is_unreadable_instead_of_blocking(tmp_path):
    fifo = tmp_path / "proxy.json"
    os.mkfifo(fifo)

    result = _bounded(lambda: ProxyConfig.load_from_file_with_status(fifo, missing_ok=False))

    assert (result.config, result.error, result.error_kind) == (None, "OSError", "unreadable")


@_needs_fifo
def test_loader_keeps_its_config_when_the_link_is_retargeted_at_a_fifo(tmp_path):
    """Following a retargeted symlink must not let a FIFO block the server: the
    read is refused and the last good config stays in service."""
    real, pipes = tmp_path / "real", tmp_path / "pipes"
    _write(real / "proxy.json", {"enabled": True, "max_description_chars": 1111})
    pipes.mkdir()
    os.mkfifo(pipes / "proxy.json")
    link = tmp_path / "link"
    os.symlink(real, link)
    loader = ProxyConfigLoader(link / "proxy.json")
    first = loader.get()
    assert first.max_description_chars == 1111

    link.unlink()
    os.symlink(pipes, link)

    assert _bounded(loader.get) is first
    assert loader.current is first


def test_seeded_loader_recovers_once_the_home_directory_expands(tmp_path, monkeypatch):
    """A path whose ``~`` cannot be expanded at construction is retried on every
    ``get()``; unchanged code raised from the constructor."""
    home = tmp_path / "home"
    set_home(monkeypatch, home)
    real_expanduser = Path.expanduser
    broken = {"on": True}

    def expanduser(self):
        if broken["on"]:
            raise RuntimeError("Could not determine home directory.")
        return real_expanduser(self)

    monkeypatch.setattr(Path, "expanduser", expanduser)
    loader = ProxyConfigLoader(Path("~/.memtomem/stm_proxy.json"))
    seeded = ProxyConfig(max_description_chars=999)
    loader.seed(seeded)
    assert loader.get() is seeded

    broken["on"] = False
    _write(home / ".memtomem" / "stm_proxy.json")
    assert loader.get().max_description_chars == _VALID["max_description_chars"]


# ---------------------------------------------------------------------------
# Compatibility controls: must pass on both the old and the new code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_ok", [True, False])
@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(FileNotFoundError(errno.ENOENT, "No such file"), id="enoent"),
        pytest.param(NotADirectoryError(errno.ENOTDIR, "Not a directory"), id="enotdir"),
    ],
)
def test_control_missing_stays_missing(tmp_path, monkeypatch, exc, missing_ok):
    path = _write(tmp_path / "proxy.json")
    _refuse_stat(monkeypatch, path, exc)

    result = ProxyConfig.load_from_file_with_status(path, missing_ok=missing_ok)

    assert (result.error, result.error_kind) == (None, None)
    assert (result.config is None) is (not missing_ok)


def _windows_invalid_name() -> OSError:
    # What Windows raises for a name no file may have (ERROR_INVALID_NAME): a
    # plain OSError, EINVAL, with ``winerror`` 123. Built by hand so the case
    # runs on every platform.
    exc = OSError(errno.EINVAL, "The filename, directory name, or volume label syntax is incorrect")
    setattr(exc, "winerror", 123)
    return exc


@pytest.mark.parametrize("missing_ok", [True, False])
def test_a_name_windows_cannot_hold_is_missing_not_unreadable(tmp_path, monkeypatch, missing_ok):
    """A control character makes the name invalid on Windows; no such file can
    exist, so it reads as missing, as ``exists()`` reported it before #1638."""
    path = _write(tmp_path / "proxy.json")
    _refuse_stat(monkeypatch, path, _windows_invalid_name())

    result = ProxyConfig.load_from_file_with_status(path, missing_ok=missing_ok)

    assert (result.error, result.error_kind) == (None, None)
    assert (result.config is None) is (not missing_ok)


@posix_only
def test_control_dangling_symlink_is_missing(tmp_path):
    os.symlink(tmp_path / "nowhere.json", tmp_path / "proxy.json")

    result = ProxyConfig.load_from_file_with_status(tmp_path / "proxy.json", missing_ok=False)

    assert (result.config, result.error, result.error_kind) == (None, None, None)


@posix_only
def test_control_file_through_a_symlinked_dir_loads_and_logs_the_target(tmp_path, caplog):
    real = tmp_path / "real"
    _write(real / "proxy.json", {"enabled": True, "max_description_chars": 1234, "typo": 1})
    os.symlink(real, tmp_path / "link")

    with caplog.at_level(logging.WARNING):
        result = ProxyConfig.load_from_file_with_status(tmp_path / "link" / "proxy.json")

    assert result.config is not None
    assert result.config.max_description_chars == 1234
    unknown = [r.getMessage() for r in caplog.records if "unknown key" in r.getMessage()]
    assert unknown and str((real / "proxy.json").resolve()) in unknown[0]


# ---------------------------------------------------------------------------
# Server startup with an explicit looped CONFIG_PATH
# ---------------------------------------------------------------------------


@posix_only
async def test_lifespan_starts_and_reports_a_looped_config_path(tmp_path, monkeypatch):
    from memtomem_stm import server

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(tmp_path / "data"))
    os.symlink(tmp_path / "loop", tmp_path / "loop")
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "loop" / "proxy.json"))
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")

    # A fresh server: the lifespan reorders the tools of the one it is given.
    fresh = server.MCPServer("stm-1638-test", lifespan=server.app_lifespan)
    async with server.app_lifespan(fresh) as app:
        assert app.proxy_manager is not None
        health = await server.stm_proxy_health(
            ctx=SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))
        )

    assert app.proxy_config_error == "OSError"
    assert health.splitlines()[0] == (
        "WARNING: proxy config file could not be loaded at startup, "
        f"and no valid file has been loaded since: {app.proxy_config_error}"
    )


# ``_unreachable_parent_step``: the CLI's check for a spelling the OS reads as
# absent because of a ``..`` it cannot step through (#1719). Each case is the OS's
# own answer for that ``..``; ``resolve()`` would name the sibling instead.


def _parent_step(path: Path) -> OSError | None:
    from memtomem_stm.proxy.config import _unreachable_parent_step

    return _unreachable_parent_step(path)


def test_parent_step_through_a_missing_dir(tmp_path):
    error = _parent_step(tmp_path / "missing" / ".." / "new.json")
    nested = _parent_step(tmp_path / "missing" / "sub" / ".." / "new.json")
    if sys.platform == "win32":
        # Win32 normalizes ``..`` lexically before the filesystem sees it, the
        # way ``resolve()`` reads it, so ``missing\new.json`` is what init
        # creates and what the server then reads through this spelling.
        assert (error, nested) == (None, None)
    else:
        assert isinstance(error, FileNotFoundError)
        assert isinstance(nested, FileNotFoundError)


@posix_only
def test_parent_step_through_a_file(tmp_path):
    (tmp_path / "f").write_text("file")
    assert isinstance(_parent_step(tmp_path / "f" / ".." / "x.json"), NotADirectoryError)


@posix_only
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root traverses 000")
def test_parent_step_through_an_untraversable_dir(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert os.stat(locked)  # the dir itself is visible; stepping through it is not
        assert isinstance(_parent_step(locked / ".." / "x.json"), PermissionError)
    finally:
        locked.chmod(0o700)


@posix_only
def test_parent_step_inside_a_dangling_link_target(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "link").symlink_to(Path("nope") / ".." / "x.json")
    assert isinstance(_parent_step(tmp_path / "link"), FileNotFoundError)
    assert isinstance(_parent_step(tmp_path / "sub" / ".." / "link"), FileNotFoundError)


@posix_only
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root traverses 000")
def test_parent_step_inside_a_link_target_through_an_untraversable_dir(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    (tmp_path / "vialocked").symlink_to(Path("locked") / ".." / "x.json")
    locked.chmod(0)
    try:
        assert isinstance(_parent_step(tmp_path / "vialocked"), PermissionError)
    finally:
        locked.chmod(0o700)


@posix_only
def test_parent_step_through_a_link_chain_past_the_os_limit(tmp_path):
    # 50 links to an existing dir: past the OS's own limit (32 on macOS, 40 on
    # Linux), so stepping through ``chain/..`` is ELOOP, while ``resolve()``
    # follows every link and names the sibling.
    (tmp_path / "sub").mkdir()
    previous = tmp_path / "sub"
    for n in range(50):
        link = tmp_path / f"l{n}"
        link.symlink_to(previous.name)
        previous = link
    with pytest.raises(OSError) as info:
        os.stat(previous / "..")
    assert info.value.errno == errno.ELOOP  # the premise, as this OS reports it
    error = _parent_step(previous / ".." / "x.json")
    assert error is not None and error.errno == errno.ELOOP


# Controls: every ``..`` the OS can step through is not reported.


def test_parent_step_control_reachable_paths(tmp_path):
    (tmp_path / "sub").mkdir()
    assert _parent_step(tmp_path / "sub" / ".." / "absent.json") is None
    assert _parent_step(tmp_path / "a" / "b" / "absent.json") is None  # created by mkdir


@posix_only
def test_parent_step_control_links(tmp_path):
    (tmp_path / "sub" / "inner").mkdir(parents=True)
    (tmp_path / "dangling").symlink_to(Path("newdir") / "x.json")
    (tmp_path / "dl").symlink_to(Path("sub") / "inner")
    assert _parent_step(tmp_path / "dangling") is None
    # ``..`` after a symlinked dir is its physical parent, which the OS reaches.
    assert _parent_step(tmp_path / "dl" / ".." / "new.json") is None

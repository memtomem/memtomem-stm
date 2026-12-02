"""The startup load and ``seed()`` are two reads of one file (#1652).

``app_lifespan`` loads the proxy config file, sets up stores, tracing and
telemetry, and only then builds ``ProxyManager``, whose ``ProxyConfigLoader``
is seeded with the config from the first read. ``seed()`` used to record the
file's change-detection state as it was *when it ran*, so a change that landed
in between was recorded as already loaded and ``get()`` kept serving the old
config until the file changed again.

The server now stamps the file before and after the load and seeds with that
stamp (``ConfigFileStamp``): the state *before* the load, or "not loaded" when
the file moved during it. A load that read the file also reports the state of
the descriptor it read (#1692), and a descriptor that disagrees with the path
stamps seeds "not loaded" too: a file switched in for the read and switched back
before the second stamp leaves both path stamps equal.

The lifespan tests drive the real ``app_lifespan`` and change the file at
three points: before the load reads it, right after it has read, and after
the load returned but before ``seed()`` (``init_otlp`` is the last call that
runs between them).
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import set_home

from memtomem_stm import server
from memtomem_stm.proxy.config import ConfigFileStamp, ProxyConfig, ProxyConfigLoader

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink layouts")

# Whole seconds, far apart: no case depends on timer granularity.
_T1 = 1_700_000_000
_T2 = 1_700_000_100

_STARTUP = 1111
_CHANGED = 2222


def _put(path: Path, chars: int | None, *, mtime: int, raw: str | None = None) -> Path:
    """Write *path* in place with ``max_description_chars`` *chars* (or *raw*)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps({"max_description_chars": chars}))
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The path the server is told to load, with every outbound feature off."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "stm_proxy.json"
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
    # Env wins over the file. A disabled proxy never reaches ``start()``: no
    # upstream connection, no empty-upstreams fallback re-load, and the first
    # ``get()`` is the one these tests make themselves.
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "false")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")
    return path


@contextlib.asynccontextmanager
async def _lifespan(
    monkeypatch: pytest.MonkeyPatch,
    *,
    before_read: Callable[[], None] | None = None,
    after_read: Callable[[], None] | None = None,
    before_seed: Callable[[], None] | None = None,
) -> AsyncIterator[tuple[server.STMContext, list[int]]]:
    """Run the real lifespan; yield its context and the count of file loads.

    The count is ``ProxyConfig.load_from_file_with_status`` — what the startup
    load calls, and what ``load_from_file`` (a hot reload) delegates to.
    """
    real_apply = server._apply_proxy_file_config

    def apply(config, overrides):  # type: ignore[no-untyped-def]
        if before_read is not None:
            before_read()
        result = real_apply(config, overrides)
        if after_read is not None:
            after_read()
        return result

    monkeypatch.setattr(server, "_apply_proxy_file_config", apply)

    import memtomem_stm.observability.otlp as otlp

    real_init_otlp = otlp.init_otlp

    def init_otlp(*args, **kwargs):  # type: ignore[no-untyped-def]
        if before_seed is not None:
            before_seed()
        return real_init_otlp(*args, **kwargs)

    monkeypatch.setattr(otlp, "init_otlp", init_otlp)

    loads = [0]
    real_load = ProxyConfig.load_from_file_with_status

    def counting_load(*args, **kwargs):  # type: ignore[no-untyped-def]
        loads[0] += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(ProxyConfig, "load_from_file_with_status", staticmethod(counting_load))

    # A fresh server: the lifespan reorders the tools of the one it is given.
    fresh = server.MCPServer("stm-1652-test", lifespan=server.app_lifespan)
    async with server.app_lifespan(fresh) as app:
        assert app.config.langfuse.enabled is False
        assert app.config.otlp.enabled is False
        yield app, loads


def _window(where: str, change: Callable[[], None]) -> dict[str, Callable[[], None]]:
    """*change* run in the window named *where*, as keyword arguments of ``_lifespan``."""
    return {where: change}


_AFTER_THE_READ = ["after_read", "before_seed"]


@pytest.mark.parametrize("where", _AFTER_THE_READ)
async def test_an_edit_after_the_load_is_picked_up(config_file, monkeypatch, where):
    _put(config_file, _STARTUP, mtime=_T1)

    def edit() -> None:
        _put(config_file, _CHANGED, mtime=_T2)

    async with _lifespan(monkeypatch, **_window(where, edit)) as (app, _):
        assert app.proxy_manager._config.max_description_chars == _CHANGED


@pytest.mark.parametrize("where", _AFTER_THE_READ)
async def test_a_file_that_appears_after_the_load_is_picked_up(config_file, monkeypatch, where):
    assert not config_file.exists()

    def create() -> None:
        _put(config_file, _CHANGED, mtime=_T2)

    async with _lifespan(monkeypatch, **_window(where, create)) as (app, _):
        assert app.proxy_manager._config.max_description_chars == _CHANGED


@pytest.mark.parametrize("where", _AFTER_THE_READ)
async def test_a_rewrite_of_an_invalid_file_after_the_load_is_picked_up(
    config_file, monkeypatch, where
):
    _put(config_file, None, mtime=_T1, raw="{ not json")

    def repair() -> None:
        _put(config_file, _CHANGED, mtime=_T2)

    async with _lifespan(monkeypatch, **_window(where, repair)) as (app, _):
        assert app.proxy_manager._config.max_description_chars == _CHANGED


@posix_only
@pytest.mark.parametrize("where", _AFTER_THE_READ)
async def test_a_symlink_retargeted_after_the_load_is_picked_up(
    config_file, tmp_path, monkeypatch, where
):
    first = _put(tmp_path / "first.json", _STARTUP, mtime=_T1)
    second = _put(tmp_path / "second.json", _CHANGED, mtime=_T1)
    # The retarget is visible only through the file's identity.
    assert first.stat().st_mtime == second.stat().st_mtime
    config_file.symlink_to(first)

    def retarget() -> None:
        config_file.unlink()
        config_file.symlink_to(second)

    async with _lifespan(monkeypatch, **_window(where, retarget)) as (app, _):
        assert app.proxy_manager._config.max_description_chars == _CHANGED


async def test_a_change_during_the_load_that_is_undone_afterwards_is_not_missed(
    config_file, monkeypatch
):
    """The file reads as B while it is loaded and is A again by ``seed()``.

    Its state then matches the one taken before the load, next to B's config.
    The stamp taken after the load (still B) tells the two apart, as does the
    read's descriptor.
    """
    _put(config_file, _STARTUP, mtime=_T1)

    def change() -> None:
        _put(config_file, _CHANGED, mtime=_T2)

    def undo() -> None:
        _put(config_file, _STARTUP, mtime=_T1)

    async with _lifespan(monkeypatch, before_read=change, before_seed=undo) as (app, _):
        # The load did read the changed file: both hooks ran around it.
        assert app.config.proxy.max_description_chars == _CHANGED
        assert app.proxy_manager._config.max_description_chars == _STARTUP


async def test_control_an_unchanged_file_is_loaded_once_and_not_reloaded(config_file, monkeypatch):
    _put(config_file, _STARTUP, mtime=_T1)

    async with _lifespan(monkeypatch) as (app, loads):
        assert loads == [1]
        assert app.proxy_manager._config is app.config.proxy
        assert app.config.proxy.max_description_chars == _STARTUP
        assert loads == [1]


async def test_control_a_file_that_stays_missing_is_not_reloaded_into_existence(
    config_file, monkeypatch
):
    assert not config_file.exists()

    async with _lifespan(monkeypatch) as (app, loads):
        assert app.proxy_manager._config is app.config.proxy
        assert loads == [1]


# ---------------------------------------------------------------------------
# The loader on its own
# ---------------------------------------------------------------------------


def _loaded(path: Path, chars: int) -> ProxyConfig:
    """A config as a startup load of *path* would have produced it."""
    config = ProxyConfig(max_description_chars=chars)
    config.config_path = path
    return config


def test_bracket_of_equal_stamps_is_the_stamp(tmp_path):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    stamp = ProxyConfigLoader.stamp(path)

    assert stamp.state is not None
    assert ConfigFileStamp.bracket(stamp, ProxyConfigLoader.stamp(path)) is stamp


def test_bracket_of_unequal_stamps_is_not_loaded(tmp_path):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    before = ProxyConfigLoader.stamp(path)
    _put(path, _CHANGED, mtime=_T2)

    bracketed = ConfigFileStamp.bracket(before, ProxyConfigLoader.stamp(path))

    assert bracketed == ConfigFileStamp(before.path, None)


def test_stamp_of_a_missing_file_has_a_path_and_no_state(tmp_path):
    stamp = ProxyConfigLoader.stamp(tmp_path / "absent.json")

    assert stamp.path == tmp_path / "absent.json"
    assert stamp.state is None


def test_stamp_takes_the_state_get_would(tmp_path):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    loader = ProxyConfigLoader(path)

    assert ProxyConfigLoader.stamp(path).state == loader._file_state()


def test_seed_with_a_stamp_records_the_stamped_state_not_the_current_one(tmp_path):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    stamp = ProxyConfigLoader.stamp(path)
    _put(path, _CHANGED, mtime=_T2)
    loader = ProxyConfigLoader(path)
    seeded = _loaded(path, _STARTUP)

    loader.seed(seeded, stamp=stamp)

    assert loader.current is seeded
    assert loader.get().max_description_chars == _CHANGED


def test_seed_with_a_stamp_of_an_unchanged_file_keeps_the_seeded_object(tmp_path):
    path = _put(tmp_path / "p.json", _CHANGED, mtime=_T1)
    stamp = ProxyConfigLoader.stamp(path)
    loader = ProxyConfigLoader(path)
    seeded = _loaded(path, _STARTUP)

    loader.seed(seeded, stamp=stamp)

    assert loader.get() is seeded


def test_seed_without_a_stamp_is_what_it_was(tmp_path):
    path = _put(tmp_path / "p.json", _CHANGED, mtime=_T1)
    loader = ProxyConfigLoader(path)
    seeded = _loaded(path, _STARTUP)

    loader.seed(seeded)

    assert loader.get() is seeded


def test_a_stamp_under_another_path_is_ignored(tmp_path):
    watched = _put(tmp_path / "watched.json", _CHANGED, mtime=_T1)
    other = _put(tmp_path / "other.json", _STARTUP, mtime=_T2)
    loader = ProxyConfigLoader(watched)
    seeded = _loaded(watched, _STARTUP)

    loader.seed(seeded, stamp=ProxyConfigLoader.stamp(other))

    # Seeded as today: the watched file's own state, so no reload.
    assert loader.get() is seeded


def test_a_stamp_whose_path_could_not_be_expanded_seeds_not_loaded(tmp_path):
    path = _put(tmp_path / "p.json", _CHANGED, mtime=_T1)
    loader = ProxyConfigLoader(path)
    seeded = _loaded(path, _STARTUP)

    # The load could not expand the path, so it read nothing; the path expands
    # by the time the manager is built.
    loader.seed(seeded, stamp=ConfigFileStamp(None, None))

    assert loader.get().max_description_chars == _CHANGED


def test_a_file_removed_after_the_stamp_keeps_the_seeded_config_until_it_is_back(tmp_path):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    stamp = ProxyConfigLoader.stamp(path)
    loader = ProxyConfigLoader(path)
    seeded = _loaded(path, _STARTUP)
    path.unlink()
    loader.seed(seeded, stamp=stamp)

    assert loader.get() is seeded

    _put(path, _CHANGED, mtime=_T2)

    assert loader.get().max_description_chars == _CHANGED


def test_a_file_broken_after_the_stamp_keeps_the_seeded_config_and_picks_up_the_repair(tmp_path):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    stamp = ProxyConfigLoader.stamp(path)
    loader = ProxyConfigLoader(path)
    seeded = _loaded(path, _STARTUP)
    # Broken between the stamp and the seed: a seed that stat()ed the file now
    # would record the broken file's state as loaded.
    _put(path, None, mtime=_T2, raw="{ not json")
    loader.seed(seeded, stamp=stamp)

    assert loader.get() is seeded

    # Repaired in place under the mtime the broken file had: only a seed that
    # kept the stamped state, and a failed load that left it alone, see it.
    _put(path, _CHANGED, mtime=_T2)

    assert loader.get().max_description_chars == _CHANGED


# ---------------------------------------------------------------------------
# A file switched during the read and switched back (#1692)
# ---------------------------------------------------------------------------
#
# Every path stat around such a load describes the file the path names again by
# then, next to content read from the other one. The descriptor the read used
# is the one observation that saw the other file.

_T3 = 1_700_000_200
_T4 = 1_700_000_300
_T5 = 1_700_000_400
_OTHER = 3333


def _hook_the_loader_read(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    on_open: Callable[[], None] | None = None,
    before_read: Callable[[], None] | None = None,
    after_read: Callable[[], None] | None = None,
) -> None:
    """Run hooks inside the first read of *path* through ``open_regular_file``.

    *on_open* runs once the descriptor is open and before the reader sees the
    handle; *before_read* / *after_read* run around the handle's ``read()``. Only
    the first open of *path* is hooked.
    """
    import memtomem_stm.utils.fileio as fileio

    real_open = fileio.open_regular_file
    hooked = [False]

    class _Handle:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def fileno(self) -> int:
            return int(self._inner.fileno())

        def read(self, *args: Any) -> bytes:
            if before_read is not None:
                before_read()
            data = bytes(self._inner.read(*args))
            if after_read is not None:
                after_read()
            return data

    @contextlib.contextmanager
    def opening(target: Path) -> Iterator[Any]:
        if hooked[0] or Path(target) != path:
            with real_open(target) as handle:
                yield handle
            return
        hooked[0] = True
        with real_open(target) as handle:
            if on_open is not None:
                on_open()
            yield _Handle(handle)

    monkeypatch.setattr(fileio, "open_regular_file", opening)


def _switch_around_the_next_load(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    switch: Callable[[], None],
    restore: Callable[[], None],
) -> None:
    """*switch* before the next load of *path* and *restore* right after it returns."""
    real_load = ProxyConfig.load_from_file_with_status
    hooked = [False]

    def load(*args, **kwargs):  # type: ignore[no-untyped-def]
        if hooked[0] or Path(args[0]) != path:
            return real_load(*args, **kwargs)
        hooked[0] = True
        switch()
        try:
            return real_load(*args, **kwargs)
        finally:
            restore()

    monkeypatch.setattr(ProxyConfig, "load_from_file_with_status", staticmethod(load))


def _count_loads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    loads = [0]
    real_load = ProxyConfig.load_from_file_with_status

    def counting_load(*args, **kwargs):  # type: ignore[no-untyped-def]
        loads[0] += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(ProxyConfig, "load_from_file_with_status", staticmethod(counting_load))
    return loads


async def test_startup_an_edit_read_and_undone_before_the_stamp_after_is_not_kept(
    config_file, monkeypatch
):
    _put(config_file, _STARTUP, mtime=_T1)

    def change() -> None:
        _put(config_file, _CHANGED, mtime=_T2)

    def undo() -> None:
        _put(config_file, _STARTUP, mtime=_T1)

    async with _lifespan(monkeypatch, before_read=change, after_read=undo) as (app, _):
        # The load did read the change; both path stamps saw the original.
        assert app.config.proxy.max_description_chars == _CHANGED
        assert app.proxy_manager._config.max_description_chars == _STARTUP


@posix_only
async def test_startup_a_symlink_switched_for_the_read_and_back_is_not_kept(
    config_file, tmp_path, monkeypatch
):
    """The issue's measurement: same mtime, so only the identity differs."""
    first = _put(tmp_path / "first.json", _STARTUP, mtime=_T1)
    second = _put(tmp_path / "second.json", _CHANGED, mtime=_T1)
    config_file.symlink_to(first)

    def retarget(target: Path) -> Callable[[], None]:
        def run() -> None:
            config_file.unlink()
            config_file.symlink_to(target)

        return run

    async with _lifespan(monkeypatch, before_read=retarget(second), after_read=retarget(first)) as (
        app,
        _,
    ):
        assert app.config.proxy.max_description_chars == _CHANGED
        assert app.proxy_manager._config.max_description_chars == _STARTUP


@posix_only
async def test_startup_an_edit_of_the_switched_in_file_undone_after_the_read_is_not_kept(
    config_file, tmp_path, monkeypatch
):
    """Switched to B, B edited to C under the open descriptor, B restored.

    The descriptor's state is B's as it was before the edit, so recording it
    would pair C with a state the path shows again afterwards. The path stamps
    (A before, B after) already disagree; the descriptor must not overrule them.
    """
    first = _put(tmp_path / "first.json", _STARTUP, mtime=_T1)
    second = _put(tmp_path / "second.json", _OTHER, mtime=_T4)
    config_file.symlink_to(first)

    def switch() -> None:
        config_file.unlink()
        config_file.symlink_to(second)

    _hook_the_loader_read(
        monkeypatch,
        config_file,
        before_read=lambda: _put(second, _CHANGED, mtime=_T5),
        after_read=lambda: _put(second, _OTHER, mtime=_T4),
    )
    async with _lifespan(monkeypatch, before_read=switch) as (app, _):
        assert app.config.proxy.max_description_chars == _CHANGED
        assert app.proxy_manager._config.max_description_chars == _OTHER


def _loader_that_will_reload(path: Path) -> ProxyConfigLoader:
    """A loader that has loaded *path* once, and whose next ``get()`` reloads it."""
    loader = ProxyConfigLoader(path)
    assert loader.get().max_description_chars == _STARTUP
    os.utime(path, (_T3, _T3))
    return loader


def test_hot_reload_an_edit_read_and_undone_after_the_load_is_not_kept(tmp_path, monkeypatch):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    loader = _loader_that_will_reload(path)
    _switch_around_the_next_load(
        monkeypatch,
        path,
        switch=lambda: _put(path, _CHANGED, mtime=_T2),
        restore=lambda: _put(path, _STARTUP, mtime=_T3),
    )

    assert loader.get().max_description_chars == _CHANGED
    assert loader.get().max_description_chars == _STARTUP


@posix_only
def test_hot_reload_a_symlink_switched_for_the_read_and_back_is_not_kept(tmp_path, monkeypatch):
    first = _put(tmp_path / "first.json", _STARTUP, mtime=_T1)
    second = _put(tmp_path / "second.json", _CHANGED, mtime=_T3)
    path = tmp_path / "stm_proxy.json"
    path.symlink_to(first)
    loader = _loader_that_will_reload(path)
    # Only the identity tells the two apart now.
    assert first.stat().st_mtime == second.stat().st_mtime

    def retarget(target: Path) -> Callable[[], None]:
        def run() -> None:
            path.unlink()
            path.symlink_to(target)

        return run

    _switch_around_the_next_load(
        monkeypatch, path, switch=retarget(second), restore=retarget(first)
    )

    assert loader.get().max_description_chars == _CHANGED
    assert loader.get().max_description_chars == _STARTUP


@posix_only
def test_hot_reload_an_edit_of_the_switched_in_file_undone_after_the_read_is_not_kept(
    tmp_path, monkeypatch
):
    """Switched to B, B edited to C under the open descriptor, B restored."""
    first = _put(tmp_path / "first.json", _STARTUP, mtime=_T1)
    second = _put(tmp_path / "second.json", _OTHER, mtime=_T4)
    path = tmp_path / "stm_proxy.json"
    path.symlink_to(first)
    loader = _loader_that_will_reload(path)

    def switch() -> None:
        path.unlink()
        path.symlink_to(second)

    _hook_the_loader_read(
        monkeypatch,
        path,
        before_read=lambda: _put(second, _CHANGED, mtime=_T5),
        after_read=lambda: _put(second, _OTHER, mtime=_T4),
    )
    _switch_around_the_next_load(monkeypatch, path, switch=switch, restore=lambda: None)

    assert loader.get().max_description_chars == _CHANGED
    assert loader.get().max_description_chars == _OTHER


def test_hot_reload_a_write_right_after_the_read_is_picked_up(tmp_path, monkeypatch):
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    loader = _loader_that_will_reload(path)
    _hook_the_loader_read(monkeypatch, path, after_read=lambda: _put(path, _CHANGED, mtime=_T4))

    assert loader.get().max_description_chars == _STARTUP
    assert loader.get().max_description_chars == _CHANGED


def test_control_a_reloaded_unchanged_file_is_not_loaded_again(tmp_path, monkeypatch):
    """Runs on every platform: a path stat and the read descriptor's stat of
    one file must agree, or every ``get()`` would load the file again."""
    path = _put(tmp_path / "p.json", _STARTUP, mtime=_T1)
    loader = _loader_that_will_reload(path)
    loads = _count_loads(monkeypatch)

    reloaded = loader.get()
    assert loads == [1]
    assert loader.get() is reloaded
    assert loads == [1]

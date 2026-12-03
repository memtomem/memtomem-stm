"""``stm_proxy_health`` qualifies the startup config load error once a file loads (#1691).

The lifespan pins the startup load error on ``STMContext.proxy_config_error``
for the life of the process. Once the hot-reload loader adopts a valid file,
the health line must stop saying nothing has loaded — while still saying the
startup load failed, because settings read only at startup keep the values
they were built with.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

from memtomem_stm.config import STMConfig
from memtomem_stm.proxy.config import ProxyConfig, ProxyConfigLoader, UpstreamServerConfig
from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.server import STMContext, stm_proxy_health

_BROKEN = "{ not json"


def _not_adopted(error: str) -> str:
    return (
        "WARNING: proxy config file could not be loaded at startup, "
        f"and no valid file has been loaded since: {error}"
    )


def _adopted(error: str) -> str:
    return (
        "WARNING: proxy config file could not be loaded at startup; "
        "a valid file has been loaded since, but settings read only at startup "
        f"keep their startup values: {error}"
    )


def _replace(path: Path, data: dict) -> None:
    """Swap *path* for a new file: a new inode, so mtime granularity cannot hide it."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _broken_manager(tmp_path: Path) -> tuple[ProxyManager, Path]:
    """A manager seeded the way the lifespan seeds it after a failed startup load."""
    path = tmp_path / "proxy.json"
    path.write_text(_BROKEN)
    pm = ProxyManager(ProxyConfig(config_path=path, upstream_servers={}), TokenTracker())
    return pm, path


def _ctx(pm: ProxyManager, error: str) -> SimpleNamespace:
    app = STMContext(
        config=STMConfig(),
        proxy_manager=pm,
        tracker=pm.tracker,
        surfacing_engine=None,
        feedback_tracker=None,
        compression_feedback_tracker=None,
        progressive_reads_tracker=None,
        proxy_config_error=error,
    )
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))


def _connect(pm: ProxyManager) -> None:
    from unittest.mock import AsyncMock, MagicMock

    pm._connections["srv"] = UpstreamConnection(
        name="srv",
        config=UpstreamServerConfig(prefix="test"),
        session=AsyncMock(),
        tools=[MagicMock()],
    )


# ---------------------------------------------------------------------------
# The lifespan, end to end (the issue's reproduction)
# ---------------------------------------------------------------------------


async def test_lifespan_health_after_the_file_is_repaired(tmp_path, monkeypatch):
    from memtomem_stm import server

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "proxy.json"
    path.write_text(_BROKEN)
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")

    fresh = server.MCPServer("stm-1691-test", lifespan=server.app_lifespan)
    async with server.app_lifespan(fresh) as app:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))
        before = await server.stm_proxy_health(ctx=ctx)
        _replace(path, {"max_description_chars": 2222})
        # The loader read every proxied call makes adopts the repaired file.
        live = app.proxy_manager._config.max_description_chars
        after = await server.stm_proxy_health(ctx=ctx)

    error = app.proxy_config_error
    assert error is not None
    assert before.splitlines()[0] == _not_adopted(error)
    assert live == 2222
    assert after.splitlines()[0] == _adopted(error)


# ---------------------------------------------------------------------------
# ProxyConfigLoader.loaded_since_seed
# ---------------------------------------------------------------------------


def test_loader_flag_tracks_file_adoption_since_seed(tmp_path):
    path = tmp_path / "proxy.json"
    path.write_text(_BROKEN)
    loader = ProxyConfigLoader(path)
    seeded = ProxyConfig(config_path=path)
    loader.seed(seeded)
    assert loader.loaded_since_seed is False

    # A changed but still broken file is tried and not adopted.
    path.write_text(_BROKEN)
    os.utime(path, (1, 1))
    assert loader.get() is seeded
    assert loader.loaded_since_seed is False

    _replace(path, {"max_description_chars": 2222})
    assert loader.get().max_description_chars == 2222
    assert loader.loaded_since_seed is True

    # A later broken file keeps the adopted config, and the flag with it.
    path.write_text(_BROKEN)
    os.utime(path, (2, 2))
    assert loader.get().max_description_chars == 2222
    assert loader.loaded_since_seed is True

    loader.seed(seeded)
    assert loader.loaded_since_seed is False


# ---------------------------------------------------------------------------
# stm_proxy_health
# ---------------------------------------------------------------------------


async def test_health_not_adopted_in_both_branches(tmp_path):
    pm, _ = _broken_manager(tmp_path)
    empty = await stm_proxy_health(ctx=_ctx(pm, "JSONDecodeError"))
    assert empty.splitlines()[0] == _not_adopted("JSONDecodeError")
    assert "No upstream servers configured" in empty

    _connect(pm)
    populated = await stm_proxy_health(ctx=_ctx(pm, "JSONDecodeError"))
    assert populated.splitlines()[0] == _not_adopted("JSONDecodeError")
    assert "srv: connected" in populated


async def test_health_adopted_in_both_branches(tmp_path):
    pm, path = _broken_manager(tmp_path)
    _replace(path, {"max_description_chars": 2222})
    assert pm._config.max_description_chars == 2222

    empty = await stm_proxy_health(ctx=_ctx(pm, "JSONDecodeError"))
    assert empty.splitlines()[0] == _adopted("JSONDecodeError")

    _connect(pm)
    populated = await stm_proxy_health(ctx=_ctx(pm, "JSONDecodeError"))
    assert populated.splitlines()[0] == _adopted("JSONDecodeError")


async def test_health_reads_the_flag_after_the_populated_branch_reads_config(tmp_path, monkeypatch):
    """``get_toolgraph_status()`` reads the live config, so it can adopt a repair
    inside the health call; the line must describe the state after that read."""
    pm, path = _broken_manager(tmp_path)
    _connect(pm)
    real = pm.get_toolgraph_status

    def repair_then_status():
        _replace(path, {"max_description_chars": 2222})
        return real()

    monkeypatch.setattr(pm, "get_toolgraph_status", repair_then_status)
    result = await stm_proxy_health(ctx=_ctx(pm, "JSONDecodeError"))
    assert result.splitlines()[0] == _adopted("JSONDecodeError")


async def test_health_empty_branch_reads_no_config(tmp_path, monkeypatch):
    pm, path = _broken_manager(tmp_path)
    calls = []
    real_get = pm._config_loader.get

    def counting_get():
        calls.append(1)
        return real_get()

    monkeypatch.setattr(pm._config_loader, "get", counting_get)
    _replace(path, {"max_description_chars": 2222})
    result = await stm_proxy_health(ctx=_ctx(pm, "JSONDecodeError"))
    assert calls == []
    assert result.splitlines()[0] == _not_adopted("JSONDecodeError")

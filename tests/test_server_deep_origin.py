"""The server's daemon-config copy with a deeply nested ``origin.original`` (#1621).

``UpstreamOrigin.original`` is the verbatim host entry an import captured. It is
free-form (``dict[str, Any]``), so validation accepts any depth, and an entry
that comes from the environment (``…__ORIGIN__ORIGINAL__a__a…``) or a file one
the environment completes can be thousands of levels deep. ``app_lifespan``
copies the config for daemon discovery before the proxy file is loaded, and
that copy used to be ``model_copy(deep=True)``: ``copy.deepcopy`` recursed into
``original`` and raised ``RecursionError``, so the server did not start.

The copy now leaves ``proxy`` shared: the daemon never reads it, and the file
load replaces ``config.proxy`` rather than changing it in place.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from helpers import set_home

from memtomem_stm import server
from memtomem_stm.config import STMConfig
from memtomem_stm.daemon.discovery import config_fingerprint
from memtomem_stm.proxy.config import (
    OriginSource,
    ProxyConfig,
    UpstreamOrigin,
    UpstreamServerConfig,
)

# Past the depth where ``copy.deepcopy`` runs out of stack on Python 3.12-3.14
# (measured: 600 already raises), and far from any limit of the settings parse,
# which built 20,000 levels.
_DEPTH = 1_500

_SERVER_ENV = "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__SV__"


def _deep_mapping(depth: int) -> dict[str, Any]:
    """``{"a": {"a": … {}}}`` *depth* levels deep, built without recursion."""
    root: dict[str, Any] = {}
    node = root
    for _ in range(depth):
        child: dict[str, Any] = {}
        node["a"] = child
        node = child
    return root


def _depth_of(mapping: dict[str, Any]) -> int:
    """How many ``"a"`` keys lead down from *mapping*, counted without recursion."""
    depth = 0
    node: Any = mapping
    while isinstance(node, dict) and "a" in node:
        node = node["a"]
        depth += 1
    return depth


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A sandboxed home and data dir; no config file at the path the server reads."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "stm_proxy.json"))
    return tmp_path


async def test_lifespan_starts_with_a_deep_original_from_the_environment(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every outbound feature off: a disabled proxy never connects the upstream.
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "false")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")
    monkeypatch.setenv(_SERVER_ENV + "PREFIX", "sv")
    monkeypatch.setenv(_SERVER_ENV + "COMMAND", "echo")
    monkeypatch.setenv(_SERVER_ENV + "ORIGIN__SOURCE__KIND", "mcp-json")
    monkeypatch.setenv(_SERVER_ENV + "ORIGIN__ORIGINAL" + "__a" * _DEPTH, "1")

    fresh = server.MCPServer("stm-1621-test", lifespan=server.app_lifespan)
    async with server.app_lifespan(fresh) as app:
        origin = app.config.proxy.upstream_servers["sv"].origin
        assert origin is not None and origin.original is not None
        # One ``"a"`` key per segment; the last one holds the value.
        assert _depth_of(origin.original) == _DEPTH


def test_daemon_copy_shares_proxy_and_isolates_what_the_daemon_reads(home: Path) -> None:
    upstream = UpstreamServerConfig(
        prefix="sv",
        command="echo",
        origin=UpstreamOrigin(source=OriginSource(kind="mcp-json"), original=_deep_mapping(_DEPTH)),
    )
    config = STMConfig(proxy=ProxyConfig(upstream_servers={"sv": upstream}))

    copy = server._daemon_basis_config(config)

    assert copy.proxy is config.proxy
    for section in ("surfacing", "hook", "daemon"):
        assert getattr(copy, section) is not getattr(config, section), section
    assert copy.model_fields_set == config.model_fields_set

    digest = config_fingerprint(copy, create_key=True)
    assert digest is not None
    assert digest == config_fingerprint(config, create_key=True)

    # What the file load does to the live config after the copy was taken.
    before = copy.surfacing.consumer_model
    config.surfacing.consumer_model = "a-consumer-model-set-after-the-copy"

    assert copy.surfacing.consumer_model == before
    assert config_fingerprint(copy, create_key=True) == digest
    assert config_fingerprint(config, create_key=True) != digest

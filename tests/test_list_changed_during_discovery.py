"""A ``tools/list_changed`` sent while its connection is being set up (#1869)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import types

from memtomem_stm.proxy.config import ProxyConfig, UpstreamServerConfig
from memtomem_stm.proxy.manager import ProxyManager, _UpstreamConnectionOwner
from memtomem_stm.proxy.metrics import TokenTracker

# The first process to list tools replies with a snapshot it has already
# announced as out of date, if *argv[1]* names this start. Each start is counted
# in *argv[2]*, so a reconnect is told apart from the first connection.
_SERVER = """
import pathlib, sys
import anyio
from mcp import types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

counter = pathlib.Path(sys.argv[2])
start = len(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text("x" * start)
stale = str(start) == sys.argv[1]
lists = 0

async def on_list(ctx, params):
    global lists
    lists += 1
    names = ["a"] if stale and lists == 1 else ["a", "b"]
    if stale and lists == 1:
        await ctx.session.send_tool_list_changed()
        await anyio.sleep(0.2)
    return types.ListToolsResult(
        tools=[types.Tool(name=n, input_schema={"type": "object"}) for n in names]
    )

async def main():
    server = Server("race", on_list_tools=on_list)
    options = server.create_initialization_options(NotificationOptions(tools_changed=True))
    async with stdio_server() as (r, w):
        await server.run(r, w, options)

anyio.run(main)
"""


def _manager(tmp_path: Path, stale_start: int) -> ProxyManager:
    script = tmp_path / "race_server.py"
    script.write_text(_SERVER, encoding="utf-8")
    cfg = UpstreamServerConfig(
        prefix="up",
        command=sys.executable,
        args=[str(script), str(stale_start), str(tmp_path / "starts")],
    )
    return ProxyManager(
        ProxyConfig(
            enabled=True, config_path=tmp_path / "stm_proxy.json", upstream_servers={"up": cfg}
        ),
        TokenTracker(),
    )


def _names(manager: ProxyManager) -> list[str]:
    return [t.name for t in manager._connections["up"].tools]


async def _settled(manager: ProxyManager) -> None:
    async with asyncio.timeout(20):
        while manager._tools_refresh_tasks:
            await asyncio.wait(list(manager._tools_refresh_tasks.values()))


async def test_first_connection_lists_again(tmp_path):
    manager = _manager(tmp_path, stale_start=1)
    await manager.start()
    try:
        await _settled(manager)
        assert _names(manager) == ["a", "b"]
    finally:
        await manager.stop()


async def test_reconnect_lists_again_on_the_new_session(tmp_path):
    manager = _manager(tmp_path, stale_start=2)
    await manager.start()
    try:
        conn = manager._connections["up"]
        assert _names(manager) == ["a", "b"]
        await manager._reconnect_server("up", conn.config)
        assert conn.reconnect_generation == 1
        await _settled(manager)
        assert _names(manager) == ["a", "b"]
    finally:
        await manager.stop()


async def test_quiet_connection_is_not_listed_twice(tmp_path, monkeypatch):
    manager = _manager(tmp_path, stale_start=0)
    refreshed: list[str] = []

    async def spy(name: str) -> None:
        refreshed.append(name)

    monkeypatch.setattr(manager, "_refresh_server_tools", spy)
    await manager.start()
    try:
        await _settled(manager)
        assert _names(manager) == ["a", "b"]
        assert refreshed == []
    finally:
        await manager.stop()


@pytest.mark.parametrize("notified", [True, False])
async def test_failed_refresh_runs_again_only_if_notified_since(tmp_path, monkeypatch, notified):
    """A reconnect can mark the server while a refresh is failing on the session
    it replaces; that refresh ending must not take the mark with it."""
    manager = _manager(tmp_path, stale_start=0)
    calls: list[Any] = []

    async def fails_once(name: str) -> None:
        calls.append(name)
        if len(calls) == 1:
            if notified:
                manager._schedule_tools_refresh(name)
            raise ConnectionError("old session closed")

    monkeypatch.setattr(manager, "_refresh_server_tools", fails_once)
    manager._schedule_tools_refresh("up")
    async with asyncio.timeout(20):
        while manager._tools_refresh_tasks:
            await asyncio.sleep(0)
    assert len(calls) == (2 if notified else 1)
    assert "up" not in manager._tools_refresh_running


async def test_upstream_that_always_notifies_and_fails_is_tried_twice(tmp_path, monkeypatch):
    manager = _manager(tmp_path, stale_start=0)
    calls = 0

    async def notifies_and_fails(name: str) -> None:
        nonlocal calls
        calls += 1
        assert calls <= 2, "the retry is not bounded"
        manager._schedule_tools_refresh(name)
        raise ConnectionError("down")

    monkeypatch.setattr(manager, "_refresh_server_tools", notifies_and_fails)
    manager._schedule_tools_refresh("up")
    async with asyncio.timeout(20):
        while manager._tools_refresh_tasks:
            await asyncio.sleep(0)
    assert calls == 2


async def test_notification_waits_for_publication(tmp_path, monkeypatch):
    manager = _manager(tmp_path, stale_start=0)
    scheduled: list[str] = []
    monkeypatch.setattr(manager, "_schedule_tools_refresh", scheduled.append)
    owner = _UpstreamConnectionOwner(
        ready=asyncio.get_running_loop().create_future(), close_requested=asyncio.Event()
    )
    handler = manager._make_message_handler("up", owner)

    await handler(types.ToolListChangedNotification())
    assert scheduled == []
    manager._mark_published("up", owner)
    assert scheduled == ["up"]
    await handler(types.ToolListChangedNotification())
    assert scheduled == ["up", "up"]

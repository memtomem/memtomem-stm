"""``tools/list`` is read to its last page at every call site (#1834)."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

from memtomem_stm.cli.proxy import _probe_ltm_mcp_server, _probe_upstream
from memtomem_stm.proxy.config import ProxyConfig, UpstreamServerConfig
from memtomem_stm.proxy.manager import ProxyManager
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.surfacing.config import SurfacingConfig
from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
from memtomem_stm.utils import tool_listing
from memtomem_stm.utils.tool_listing import list_all_tools

# Three pages; ``mem_search`` is on the last one. Calling
# ``first`` adds a fourth page.
_SERVER = """
import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

PAGES = [["first"], ["second"], ["mem_search"]]

async def on_list(ctx, params):
    at = int(params.cursor) if params and params.cursor else 0
    return types.ListToolsResult(
        tools=[
            types.Tool(name=n, input_schema={"type": "object", "properties": {"rerank": {}}})
            for n in PAGES[at]
        ],
        next_cursor=str(at + 1) if at + 1 < len(PAGES) else None,
    )

async def on_call(ctx, params):
    if params.name == "first":
        PAGES.append(["grown"])
    return types.CallToolResult(content=[types.TextContent(type="text", text="called " + params.name)])

async def main():
    server = Server("paged", on_list_tools=on_list, on_call_tool=on_call)
    async with stdio_server() as (r, w):
        await server.run(r, w, server.create_initialization_options())

anyio.run(main)
"""


@pytest.fixture
def paged_server(tmp_path: Path) -> list[str]:
    script = tmp_path / "paged_server.py"
    script.write_text(_SERVER, encoding="utf-8")
    return [str(script)]


class _Session:
    """Answers each cursor from *pages*; an exception value is raised."""

    def __init__(self, pages: dict[str | None, Any]) -> None:
        self.pages = pages
        self.asked: list[str | None] = []

    async def list_tools(self, *, params: Any = None) -> Any:
        cursor = params.cursor if params else None
        self.asked.append(cursor)
        page = self.pages[cursor]
        if isinstance(page, BaseException):
            raise page
        names, following = page
        return SimpleNamespace(
            tools=[SimpleNamespace(name=n) for n in names], next_cursor=following
        )


async def _names(session: Any) -> list[str]:
    return [t.name for t in (await list_all_tools(session, server="up")).tools]


async def test_reads_every_page_in_order_without_a_warning(caplog):
    session = _Session({None: (["a"], "1"), "1": ([], "2"), "2": (["b", "c"], None)})
    assert await _names(session) == ["a", "b", "c"]
    assert session.asked == [None, "1", "2"]
    assert not caplog.records


@pytest.mark.parametrize("end", [None, ""])
async def test_single_page_sends_one_request_without_params(end):
    class NoParams:
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name="a")], next_cursor=end)

    assert await _names(NoParams()) == ["a"]


async def test_server_that_ignores_the_cursor_keeps_its_tools_once(caplog):
    session = _Session(
        {None: (["a", "b"], "SECRET-CURSOR"), "SECRET-CURSOR": (["a", "b"], "SECRET-CURSOR")}
    )
    assert await _names(session) == ["a", "b"]
    assert session.asked == [None, "SECRET-CURSOR"]
    assert "repeated a cursor" in caplog.text
    assert "SECRET-CURSOR" not in caplog.text


async def test_error_on_a_later_page_keeps_the_earlier_ones(caplog):
    session = _Session({None: (["a"], "1"), "1": MCPError(-32602, "SECRET-TEXT")})
    assert await _names(session) == ["a"]
    assert "page 2 failed (MCPError)" in caplog.text
    assert "SECRET-TEXT" not in caplog.text


async def test_malformed_later_page_keeps_the_earlier_ones(caplog):
    with pytest.raises(ValidationError) as caught:
        types.ListToolsResult.model_validate({"tools": "SECRET-TEXT"})
    session = _Session({None: (["a"], "1"), "1": caught.value})
    assert await _names(session) == ["a"]
    assert "page 2 failed (ValidationError)" in caplog.text
    assert "SECRET-TEXT" not in caplog.text


async def test_connection_closed_on_a_later_page_propagates():
    closed = MCPError(types.CONNECTION_CLOSED, "Connection closed")
    with pytest.raises(MCPError):
        await _names(_Session({None: (["a"], "1"), "1": closed}))


async def test_conflicting_definitions_across_pages_are_both_kept():
    clean = types.Tool(name="a", input_schema={"type": "object"})
    other = types.Tool(name="a", description="differs", input_schema={"type": "object"})

    class Conflicts:
        async def list_tools(self, *, params=None):
            if params is None:
                return types.ListToolsResult(tools=[clean], next_cursor="1")
            return types.ListToolsResult(tools=[clean.model_copy(), other])

    listing = await list_all_tools(Conflicts(), server="up")
    # The replayed copy goes; the conflict stays for the duplicate_name verdict.
    assert listing.tools == [clean, other]


async def test_later_pages_stop_inside_the_callers_deadline():
    deadline = asyncio.get_running_loop().time() + 1.0
    async with asyncio.timeout_at(deadline):
        listing = await list_all_tools(Stalls({None: (["a"], "1")}), server="up", deadline=deadline)
    assert ([t.name for t in listing.tools], listing.complete) == (["a"], False)


async def test_error_on_the_first_page_propagates():
    with pytest.raises(MCPError):
        await _names(_Session({None: MCPError(-32603, "no")}))


async def test_transport_error_on_a_later_page_propagates():
    with pytest.raises(ConnectionError):
        await _names(_Session({None: (["a"], "1"), "1": ConnectionError()}))


async def test_endless_listing_stops_at_the_cap(monkeypatch, caplog):
    monkeypatch.setattr(tool_listing, "MAX_TOOL_PAGES", 3)

    class Endless:
        asked = 0

        async def list_tools(self, *, params=None):
            self.asked += 1
            assert self.asked <= 3, "read past the cap"
            return SimpleNamespace(
                tools=[SimpleNamespace(name=f"t{self.asked}")], next_cursor=str(self.asked)
            )

    session = Endless()
    assert await _names(session) == ["t1", "t2", "t3"]
    assert session.asked == 3
    assert "did not end within 3 pages" in caplog.text


class Stalls(_Session):
    async def list_tools(self, *, params=None):
        if params:
            await asyncio.Event().wait()
        return await super().list_tools()


async def test_stalled_later_page_keeps_the_earlier_ones(monkeypatch, caplog):
    monkeypatch.setattr(tool_listing, "LATER_PAGES_SECONDS", 0.05)
    async with asyncio.timeout(10):
        assert await _names(Stalls({None: (["a"], "1")})) == ["a"]
    assert "took over 0.05 s" in caplog.text


async def test_callers_deadline_covers_later_pages():
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await _names(Stalls({None: (["a"], "1")}))


async def test_manager_discovers_calls_and_refreshes_later_pages(
    paged_server, tmp_path, monkeypatch
):
    cfg = UpstreamServerConfig(prefix="up", command=sys.executable, args=paged_server)
    manager = ProxyManager(
        ProxyConfig(
            enabled=True, config_path=tmp_path / "stm_proxy.json", upstream_servers={"up": cfg}
        ),
        TokenTracker(),
    )
    await manager.start()
    try:
        assert [t.name for t in manager._connections["up"].tools] == [
            "first",
            "second",
            "mem_search",
        ]
        assert "up__second" in [t.prefixed_name for t in manager.get_proxy_tools()]
        assert await manager.call_tool("up", "second", {}) == "called second"
        await manager.call_tool("up", "first", {})
        await manager._refresh_server_tools("up")
        assert [t.name for t in manager._connections["up"].tools][-1] == "grown"

        # A refresh that stops early removes nothing; a complete one does.
        conn = manager._connections["up"]
        full, names = conn.session.list_tools, [t.name for t in conn.tools]

        async def fails_after_first(*, params=None):
            if params:
                raise MCPError(-32603, "busy")
            return await full()

        monkeypatch.setattr(conn.session, "list_tools", fails_after_first)
        await manager._refresh_server_tools("up")
        assert sorted(t.name for t in conn.tools) == sorted(names)

        async def one_page(*, params=None):
            page = await full()
            page.next_cursor = None
            return page

        monkeypatch.setattr(conn.session, "list_tools", one_page)
        await manager._refresh_server_tools("up")
        assert [t.name for t in conn.tools] == ["first"]
    finally:
        await manager.stop()


async def test_probes_read_later_pages(paged_server):
    with open(os.devnull, "w") as errlog:
        upstream = await _probe_upstream(
            {"prefix": "up", "command": sys.executable, "args": paged_server}, 30.0, errlog
        )
        ltm = await _probe_ltm_mcp_server(
            "stdio", sys.executable, paged_server, "", None, 30.0, errlog
        )
    assert (upstream.error, upstream.tools) == (None, 3)
    assert ltm["connected"] is True


async def test_rerank_probe_reads_later_pages():
    tool = SimpleNamespace(name="mem_search", input_schema={"properties": {"rerank": {}}})

    class Paged:
        async def list_tools(self, *, params=None):
            if params is None:
                return SimpleNamespace(tools=[SimpleNamespace(name="other")], next_cursor="1")
            return SimpleNamespace(tools=[tool], next_cursor=None)

    adapter = McpClientSearchAdapter(SurfacingConfig(rerank=False))
    await adapter._probe_rerank_support(Paged())
    assert adapter._rerank_param_supported is True


async def test_ltm_probe_does_not_blame_the_config_for_an_unfinished_listing(
    paged_server, monkeypatch
):
    monkeypatch.setattr(tool_listing, "MAX_TOOL_PAGES", 2)
    with open(os.devnull, "w") as errlog:
        ltm = await _probe_ltm_mcp_server(
            "stdio", sys.executable, paged_server, "", None, 30.0, errlog
        )
    assert ltm["connected"] is False
    assert "could not be read to the end" in ltm["error"]

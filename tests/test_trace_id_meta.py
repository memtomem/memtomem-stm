"""STM's trace id travels in the request ``_meta``, never in a tool's arguments (#1813).

An upstream that validates arguments strictly (FastMCP 2.x does, by default)
rejects any key its ``inputSchema`` does not declare, so a ``_trace_id``
argument made every call to such an upstream fail. The wire tests here use the
real ``ClientSession`` against a hand-written upstream that behaves that way and
records what each ``tools/call`` carried.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCResponse

from memtomem_stm.proxy.config import CompressionStrategy, ProxyConfig, UpstreamServerConfig
from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.surfacing.config import SurfacingConfig
from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter
from memtomem_stm.utils.trace_meta import TRACE_META_KEY


def _strict_tools(declared: set[str]) -> dict[str, Any]:
    """The upstream's ``tools/list``: exactly the arguments it accepts."""
    return {
        "tools": [
            {
                "name": "echo",
                "inputSchema": {
                    "type": "object",
                    "properties": {name: {"type": "string"} for name in sorted(declared)},
                    "additionalProperties": False,
                },
            }
        ]
    }


@asynccontextmanager
async def _strict_upstream(
    declared: set[str],
) -> AsyncIterator[tuple[ClientSession, list[dict[str, Any]]]]:
    """A real ``ClientSession`` wired to an upstream that refuses undeclared arguments.

    Yields the session and the list of ``tools/call`` params the upstream saw.
    """
    calls: list[dict[str, Any]] = []
    c2s_send, c2s_recv = anyio.create_memory_object_stream[SessionMessage](16)
    s2c_send, s2c_recv = anyio.create_memory_object_stream[SessionMessage](16)

    async def upstream() -> None:
        async for msg in c2s_recv:
            method = getattr(msg.message, "method", None)
            if method == "initialize":
                result: dict[str, Any] = {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "strict", "version": "0"},
                }
            elif method == "tools/list":
                result = _strict_tools(declared)
            elif method == "tools/call":
                params = dict(getattr(msg.message, "params", None) or {})
                calls.append(params)
                arguments = params.get("arguments") or {}
                unexpected = sorted(set(arguments) - declared)
                if unexpected:
                    result = {
                        "content": [
                            {"type": "text", "text": f"Unexpected keyword argument {unexpected}"}
                        ],
                        "isError": True,
                    }
                else:
                    result = {"content": [{"type": "text", "text": str(arguments.get("text"))}]}
            else:
                continue
            response = JSONRPCResponse(jsonrpc="2.0", id=msg.message.id, result=result)
            await s2c_send.send(SessionMessage(response))

    async with anyio.create_task_group() as tg:
        tg.start_soon(upstream)
        async with ClientSession(s2c_recv, c2s_send) as session:
            await session.initialize()
            with anyio.fail_after(10):
                yield session, calls
        tg.cancel_scope.cancel()


def _make_manager(tmp_path: Path, session: Any) -> ProxyManager:
    server_cfg = UpstreamServerConfig(
        prefix="ec",
        compression=CompressionStrategy.NONE,
        max_result_chars=50000,
        max_retries=0,
        reconnect_delay_seconds=0.0,
        max_reconnect_delay_seconds=0.0,
    )
    proxy_cfg = ProxyConfig(
        config_path=tmp_path / "proxy.json",
        upstream_servers={"srv": server_cfg},
    )
    store = MetricsStore(tmp_path / "metrics.db")
    store.initialize()
    mgr = ProxyManager(proxy_cfg, TokenTracker(metrics_store=store))
    mgr._connections["srv"] = UpstreamConnection(
        name="srv",
        config=server_cfg,
        session=session,
        tools=[SimpleNamespace(name="echo", annotations=None)],
    )
    return mgr


class TestProxyWire:
    async def test_strict_upstream_accepts_the_call(self, tmp_path: Path) -> None:
        async with _strict_upstream({"text"}) as (session, calls):
            mgr = _make_manager(tmp_path, session)
            result = await mgr.call_tool("srv", "echo", {"text": "hi"}, trace_id="abbf990c00744391")

        assert len(calls) == 1
        assert calls[0]["arguments"] == {"text": "hi"}
        # Spelled out, not read from the constant: the key is a wire contract
        # upstreams read, and changing it must fail here.
        assert calls[0]["_meta"]["com.memtomem/trace_id"] == "abbf990c00744391"
        assert "hi" in str(result)
        assert "Unexpected keyword argument" not in str(result)

    async def test_generated_trace_id_is_sent_in_meta(self, tmp_path: Path) -> None:
        async with _strict_upstream({"text"}) as (session, calls):
            mgr = _make_manager(tmp_path, session)
            await mgr.call_tool("srv", "echo", {"text": "hi"})

        assert calls[0]["arguments"] == {"text": "hi"}
        sent = calls[0]["_meta"][TRACE_META_KEY]
        assert isinstance(sent, str) and len(sent) == 16

    async def test_client_trace_argument_and_context_query(self, tmp_path: Path) -> None:
        """A client's own ``_trace_id`` argument is forwarded as sent; STM's id goes
        in ``_meta`` and to the internal consumers; ``_context_query`` stays local."""
        async with _strict_upstream({"text", "_trace_id"}) as (session, calls):
            mgr = _make_manager(tmp_path, session)
            surf_spy = AsyncMock(wraps=mgr._apply_surfacing)
            mgr._apply_surfacing = surf_spy  # type: ignore[method-assign]
            await mgr.call_tool(
                "srv",
                "echo",
                {"text": "hi", "_trace_id": "client-own", "_context_query": "why"},
                trace_id="stm0000000000001",
            )

        assert calls[0]["arguments"] == {"text": "hi", "_trace_id": "client-own"}
        assert calls[0]["_meta"][TRACE_META_KEY] == "stm0000000000001"
        # The internal stage-4 consumers keep STM's id in their argument dict.
        assert surf_spy.await_args is not None
        assert surf_spy.await_args.args[2]["_trace_id"] == "stm0000000000001"


class TestLtmWire:
    """The surfacing LTM client sends its trace id the same way, on every path."""

    @staticmethod
    def _adapter(session: Any) -> McpClientSearchAdapter:
        adapter = McpClientSearchAdapter(SurfacingConfig())
        adapter._session = session
        return adapter

    @staticmethod
    def _session(text: str = "") -> AsyncMock:
        session = AsyncMock()
        session.call_tool.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)], is_error=False
        )
        return session

    @staticmethod
    def _assert_traced(call: Any, trace_id: str) -> None:
        assert "_trace_id" not in call.args[1]
        assert call.kwargs["meta"] == {TRACE_META_KEY: trace_id}

    async def test_search(self) -> None:
        session = self._session("No results")
        await self._adapter(session).search("q", trace_id="t-search")
        self._assert_traced(session.call_tool.await_args, "t-search")

    async def test_mem_do(self) -> None:
        session = self._session()
        await self._adapter(session)._call_mem_do("version", {}, trace_id="t-do")
        self._assert_traced(session.call_tool.await_args, "t-do")

    async def test_increment_access(self) -> None:
        session = self._session()
        await self._adapter(session).increment_access(["c1"], trace_id="t-inc")
        assert session.call_tool.await_count == 1
        self._assert_traced(session.call_tool.await_args, "t-inc")

    async def test_scratch_list(self) -> None:
        session = self._session()
        await self._adapter(session).scratch_list(trace_id="t-scratch")
        self._assert_traced(session.call_tool.await_args, "t-scratch")

    async def test_untraced_call_keeps_the_two_argument_shape(self) -> None:
        session = self._session("No results")
        await self._adapter(session).search("q")
        call = session.call_tool.await_args
        assert len(call.args) == 2
        assert "_trace_id" not in call.args[1]
        assert call.kwargs == {}

    async def test_traced_increment_access_is_not_replayed_after_a_transport_error(
        self,
    ) -> None:
        first = AsyncMock()
        first.call_tool.side_effect = OSError("transport died")
        second = self._session()
        adapter = self._adapter(first)

        async def reconnect(_generation: int) -> None:
            adapter._session = second

        adapter._shared_reconnect = reconnect  # type: ignore[method-assign]
        await adapter.increment_access(["c1"], trace_id="t-inc")

        assert first.call_tool.await_count == 1
        self._assert_traced(first.call_tool.await_args, "t-inc")
        assert second.call_tool.await_count == 0

    @pytest.mark.parametrize("path", ["search", "mem_do", "scratch_list"])
    async def test_retry_after_reconnect_keeps_meta(self, path: str) -> None:
        # Each send is snapshotted when it happens: the mocks would otherwise
        # record the caller's dict by reference, and a later mutation would show
        # in both records.
        sent: list[tuple[dict[str, Any], dict[str, Any]]] = []

        async def fail(_tool: str, args: dict[str, Any], **kwargs: Any) -> Any:
            sent.append((dict(args), dict(kwargs)))
            raise OSError("transport died")

        async def answer(_tool: str, args: dict[str, Any], **kwargs: Any) -> Any:
            sent.append((dict(args), dict(kwargs)))
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="No results")], is_error=False
            )

        first = AsyncMock()
        first.call_tool.side_effect = fail
        second = AsyncMock()
        second.call_tool.side_effect = answer
        adapter = self._adapter(first)

        async def reconnect(_generation: int) -> None:
            adapter._session = second

        adapter._shared_reconnect = reconnect  # type: ignore[method-assign]
        if path == "search":
            await adapter.search("q", trace_id="t-retry")
        elif path == "mem_do":
            await adapter._call_mem_do("version", {}, trace_id="t-retry")
        else:
            await adapter.scratch_list(trace_id="t-retry")

        assert first.call_tool.await_count == second.call_tool.await_count == 1
        assert len(sent) == 2
        for args, kwargs in sent:
            assert "_trace_id" not in args
            assert kwargs == {"meta": {TRACE_META_KEY: "t-retry"}}

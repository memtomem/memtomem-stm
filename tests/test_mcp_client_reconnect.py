"""Unit tests for `McpClientSearchAdapter` reconnect and version-negotiation paths.

Complements the coarse integration tests in `test_stm_remaining.py` and the
happy-path/obvious-failure coverage in `test_core_format_contract.py`. The
goal here is to lock in the **less obvious** behaviors that would silently
degrade surfacing quality or leave the client in an inconsistent state
(issue #74):

- Reconnect that succeeds on retry must return actual results, not `[]`.
- Reconnect that itself fails must not leak the original transport error.
- Version negotiation must downgrade (not crash) when the response is
  malformed JSON, missing the capabilities key, or reports an unknown
  format name.
- The downgraded parser must actually parse the compact format downstream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from memtomem_stm.surfacing.config import SurfacingConfig
from memtomem_stm.daemon.discovery import is_pid_alive
from memtomem_stm.utils import child_reaper
from memtomem_stm.surfacing.mcp_client import (
    CompactResultParser,
    LtmTransportError,
    McpClientSearchAdapter,
    StructuredResultParser,
)


_FAKE_LTM_SERVER = Path(__file__).parent / "_fake_memtomem_server.py"


def _text_content(text: str):
    c = MagicMock()
    c.type = "text"
    c.text = text
    return c


def _result_with_text(text: str):
    r = MagicMock()
    r.content = [_text_content(text)]
    return r


# ── LTM transport selection (#297) ───────────────────────────────────────


class TestLtmTransportSelection:
    def test_stdio_transport_uses_command_and_args(self, monkeypatch):
        from memtomem_stm.surfacing import mcp_client as mod

        captured = {}
        sentinel = object()

        def fake_stdio_client(params):
            captured["command"] = params.command
            captured["args"] = params.args
            return sentinel

        monkeypatch.setattr(mod, "stdio_client", fake_stdio_client)

        adapter = McpClientSearchAdapter(
            SurfacingConfig(ltm_mcp_command="memtomem-dev", ltm_mcp_args=["--debug"])
        )

        assert adapter._open_transport() is sentinel
        assert captured == {"command": "memtomem-dev", "args": ["--debug"]}

    def test_sse_transport_uses_url_and_headers(self, monkeypatch):
        from memtomem_stm.surfacing import mcp_client as mod

        captured = {}
        sentinel = object()

        def fake_sse_client(url, *, headers=None):
            captured["url"] = url
            captured["headers"] = headers
            return sentinel

        monkeypatch.setattr(mod, "sse_client", fake_sse_client)

        adapter = McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport="sse",
                ltm_mcp_url="https://ltm.example/sse",
                ltm_mcp_headers={"Authorization": "Bearer token"},
            )
        )

        assert adapter._open_transport() is sentinel
        assert captured == {
            "url": "https://ltm.example/sse",
            "headers": {"Authorization": "Bearer token"},
        }

    def test_streamable_http_transport_uses_url_and_headers(self, monkeypatch):
        from memtomem_stm.surfacing import mcp_client as mod

        captured = {}
        sentinel = object()

        def fake_streamable_http_transport(url, *, headers=None, timeout=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["timeout"] = timeout
            return sentinel

        monkeypatch.setattr(mod, "streamable_http_transport", fake_streamable_http_transport)

        adapter = McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport="streamable_http",
                ltm_mcp_url="https://ltm.example/mcp",
                ltm_mcp_headers={"X-Project": "stm"},
            )
        )

        assert adapter._open_transport() is sentinel
        assert captured == {
            "url": "https://ltm.example/mcp",
            "headers": {"X-Project": "stm"},
            # No timeout override here, same as before the mcp 2.0 port: the
            # SDK's own client defaults apply.
            "timeout": None,
        }


# ── Reconnect retry paths ────────────────────────────────────────────────


class TestTargetDisplayRedaction:
    """_target_display feeds INFO logs in start()/_reconnect() — URL userinfo
    (basic-auth credentials in front of a network LTM, #398) must not leak."""

    def test_url_userinfo_is_redacted(self):
        adapter = McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport="sse",
                ltm_mcp_url="https://alice:s3cret@ltm.example/sse",
            )
        )
        display = adapter._target_display()
        assert "s3cret" not in display
        assert "alice" not in display
        assert display == "https://***@ltm.example/sse"

    def test_url_without_userinfo_unchanged(self):
        adapter = McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport="streamable_http",
                ltm_mcp_url="https://ltm.example/mcp",
            )
        )
        assert adapter._target_display() == "https://ltm.example/mcp"

    def test_stdio_returns_command(self):
        adapter = McpClientSearchAdapter(SurfacingConfig(ltm_mcp_command="memtomem-dev"))
        assert adapter._target_display() == "memtomem-dev"

    def test_transport_still_receives_raw_url(self, monkeypatch):
        # Redaction is display-only — the connection must use the verbatim
        # configured URL, credentials included.
        from memtomem_stm.surfacing import mcp_client as mod

        captured = {}
        monkeypatch.setattr(
            mod,
            "sse_client",
            lambda url, *, headers=None: captured.update(url=url) or object(),
        )
        adapter = McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport="sse",
                ltm_mcp_url="https://alice:s3cret@ltm.example/sse",
            )
        )
        adapter._open_transport()
        assert captured["url"] == "https://alice:s3cret@ltm.example/sse"

    def test_unparseable_url_not_echoed(self):
        from memtomem_stm.utils.redact import redact_url_userinfo

        # Malformed IPv6 brackets make urlsplit raise ValueError; the raw
        # string could still embed credentials, so it is replaced wholesale.
        assert redact_url_userinfo("https://user:pw@[::1/mcp") == "<unparseable url>"

    def test_schemeless_credential_value_not_echoed(self):
        from memtomem_stm.utils.redact import redact_url_userinfo

        # urlsplit parses a scheme-less value as a bare path (empty netloc,
        # no exception) — it must still not be echoed verbatim.
        assert redact_url_userinfo("alice:s3cret@ltm.example/sse") == "<unparseable url>"

    def test_exception_text_scrubs_userinfo_variants(self):
        from memtomem_stm.utils.redact import redact_exception_text

        url = "https://alice:s3cret@ltm.example/sse"
        text = (
            f"Client error '401 Unauthorized' for url '{url}'; "
            "retried 'https://alice:s3cret@ltm.example/other'"
        )
        out = redact_exception_text(text, url)
        assert "s3cret" not in out
        assert out.count("***@ltm.example") == 2  # exact URL and derived variant

    async def test_start_failure_log_scrubs_url_credentials(self, caplog):
        # httpx exceptions embed the full request URL; the lazy-start failure
        # WARNING must scrub it rather than logging the exception raw.
        adapter = McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport="sse",
                ltm_mcp_url="https://alice:s3cret@ltm.example/sse",
            )
        )

        async def _boom():
            raise RuntimeError(
                "Server error '502 Bad Gateway' for url 'https://alice:s3cret@ltm.example/sse'"
            )

        adapter.start = _boom  # type: ignore[method-assign]
        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
            ok = await adapter._heal_if_needed()
        assert ok is False
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "surfacing disabled" in joined
        assert "s3cret" not in joined
        # The exception renders as its type; the URL does not appear (#1082).
        assert "ltm.example" not in joined
        assert "surfacing disabled: RuntimeError" in joined


class TestReconnectRetrySuccess:
    """A transient transport failure followed by a successful reconnect must
    deliver the retry's actual results to the caller, not silently drop them."""

    @pytest.mark.asyncio
    async def test_transient_failure_then_retry_returns_results(self):
        # The session is injected directly (no start() → no format
        # negotiation), so pin the legacy compact format to match the
        # compact fixture text below. Same pattern in the other
        # injected-session tests in this module that parse results.
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

        compact_output = "[1] 0.95 | [default] src/app.py\nThe retry worked.\n"
        good_result = _result_with_text(compact_output)

        mock_session = AsyncMock()
        # First call raises a transport error; second call (post-reconnect) succeeds.
        mock_session.call_tool = AsyncMock(side_effect=[ConnectionError("transient"), good_result])
        adapter._session = mock_session

        # _reconnect is mocked so we don't actually restart anything — but
        # we verify it was called exactly once, and crucially that
        # `adapter._session` is unchanged afterwards so the second call_tool
        # hits the same mock.
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("anything")

        adapter._reconnect.assert_awaited_once()
        assert mock_session.call_tool.await_count == 2
        assert len(results) == 1
        assert "retry worked" in results[0].chunk.content.lower()
        assert results[0].score == 0.95
        assert hints == []
        assert outcome == "ok"


class TestReconnectRetryFailure:
    """If `_reconnect` itself raises, `search()` swallows it and returns
    an empty list — the adapter must never propagate the original transport
    error up into SurfacingEngine."""

    @pytest.mark.asyncio
    async def test_reconnect_raises_search_returns_empty(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=OSError("broken pipe"))
        adapter._session = mock_session

        adapter._reconnect = AsyncMock(side_effect=ConnectionError("reconnect failed"))  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        assert results == []
        assert hints == []
        assert outcome == "transport_error"
        adapter._reconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reconnect_succeeds_but_retry_call_also_fails(self):
        """Reconnect works but the retry's call_tool still fails — we must
        still return [] instead of raising into the caller."""
        adapter = McpClientSearchAdapter(SurfacingConfig())

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(
            side_effect=[ConnectionError("first"), RuntimeError("second")]
        )
        adapter._session = mock_session
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        assert results == []
        assert hints == []
        assert outcome == "transport_error"
        assert mock_session.call_tool.await_count == 2


class TestNonTransportErrorsDoNotReconnect:
    """Errors outside `_TRANSPORT_ERRORS` must NOT trigger a reconnect —
    reconnecting on an application-level error would mask real bugs and
    amplify tail latency for nothing."""

    @pytest.mark.asyncio
    async def test_generic_exception_returns_empty_without_reconnect(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=ValueError("bad args"))
        adapter._session = mock_session
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        assert results == []
        assert hints == []
        assert outcome == "call_error"
        adapter._reconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_timeout_error_is_transport_and_triggers_reconnect(self):
        """`asyncio.TimeoutError` is in `_TRANSPORT_ERRORS` — double-check
        the tuple membership by behavior, so reordering the tuple in future
        doesn't silently change reconnect semantics."""
        adapter = McpClientSearchAdapter(SurfacingConfig())

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=asyncio.TimeoutError())
        adapter._session = mock_session
        adapter._reconnect = AsyncMock(side_effect=ConnectionError("fail"))  # type: ignore[method-assign]

        await adapter.search("q")

        adapter._reconnect.assert_awaited_once()


# ── Network transports (#398): httpx errors are transport errors ─────────


class TestNetworkTransportErrorsReconnect:
    """The sse / streamable_http clients raise httpx errors whose MRO has no
    OSError ancestor. They must be classified as transport errors (reconnect +
    retry, outcome ``transport_error``) — pre-fix they fell into the generic
    handler (outcome ``call_error``), the adapter never healed, and surfacing
    stayed dead over the network path after the first blip."""

    @staticmethod
    def _network_adapter(transport: str = "sse") -> McpClientSearchAdapter:
        # result_format pinned to match the compact fixture text (injected
        # session, no negotiation).
        return McpClientSearchAdapter(
            SurfacingConfig(
                ltm_mcp_transport=transport,
                ltm_mcp_url="http://127.0.0.1:9/mcp",
                result_format="compact",
            )
        )

    @pytest.mark.parametrize("transport", ["sse", "streamable_http"])
    @pytest.mark.parametrize(
        "exc_type",
        [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError],
        ids=["ConnectError", "ReadTimeout", "RemoteProtocolError"],
    )
    @pytest.mark.asyncio
    async def test_httpx_error_triggers_reconnect_and_retry(self, exc_type, transport):
        adapter = self._network_adapter(transport)

        good_result = _result_with_text("[1] 0.95 | [default] src/app.py\nRecovered fine.\n")
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=[exc_type("network blip"), good_result])
        adapter._session = mock_session
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        adapter._reconnect.assert_awaited_once()
        assert mock_session.call_tool.await_count == 2
        assert outcome == "ok"
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_httpx_error_with_failed_reconnect_is_transport_error(self):
        """Outcome must be ``transport_error`` (reconnect path), not
        ``call_error`` (generic handler — the pre-fix misclassification)."""
        adapter = self._network_adapter("streamable_http")

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=httpx.ConnectError("refused"))
        adapter._session = mock_session
        adapter._reconnect = AsyncMock(  # type: ignore[method-assign]
            side_effect=httpx.ConnectError("still refused")
        )

        results, hints, outcome = await adapter.search("q")

        assert results == []
        assert hints == []
        assert outcome == "transport_error"
        adapter._reconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_httpx_status_error_does_not_reconnect(self):
        """An HTTP status error means the server answered — application-level,
        not a transport failure; reconnecting would mask real errors."""
        adapter = self._network_adapter()

        request = httpx.Request("POST", "http://127.0.0.1:9/mcp")
        response = httpx.Response(500, request=request)
        exc = httpx.HTTPStatusError("server error", request=request, response=response)
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=exc)
        adapter._session = mock_session
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        assert results == []
        assert outcome == "call_error"
        adapter._reconnect.assert_not_awaited()


# ── Version negotiation fallback paths ───────────────────────────────────


class TestNegotiationMalformedResponse:
    """`_negotiate_format` must downgrade (not crash) when the response is
    broken. Downgrade is also logged, but the important contract is that
    surfacing never ends up holding a `StructuredResultParser` pointed at
    a server that can't emit structured output — that would produce zero
    results for every query."""

    @pytest.mark.asyncio
    async def test_downgrades_on_malformed_json(self):
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=_result_with_text("not-json{{"))
        adapter._session = mock_session

        await adapter._negotiate_format()

        assert isinstance(adapter._parser, CompactResultParser)

    @pytest.mark.asyncio
    async def test_downgrades_on_missing_capabilities_key(self):
        """Older core versions may return only `{"version": "..."}` with no
        capabilities — we must treat that as 'structured not supported'
        rather than assuming it."""
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(
            return_value=_result_with_text(json.dumps({"version": "0.1.0"}))
        )
        adapter._session = mock_session

        await adapter._negotiate_format()

        assert isinstance(adapter._parser, CompactResultParser)

    @pytest.mark.asyncio
    async def test_downgrades_on_unknown_format_name(self):
        """Server returns a capability list that doesn't include `structured`
        — downgrade to compact so the remainder of the session still works."""
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(
            return_value=_result_with_text(
                json.dumps({"capabilities": {"search_formats": ["experimental-v2"]}})
            )
        )
        adapter._session = mock_session

        await adapter._negotiate_format()

        assert isinstance(adapter._parser, CompactResultParser)

    @pytest.mark.asyncio
    async def test_downgrades_on_empty_text_parts(self):
        """Server returns a successful tool call but with no text content.
        Current behavior: skip the 'supports structured' early return and
        fall through to the downgrade path."""
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        mock_session = AsyncMock()
        empty_result = MagicMock()
        empty_result.content = []
        mock_session.call_tool = AsyncMock(return_value=empty_result)
        adapter._session = mock_session

        await adapter._negotiate_format()

        assert isinstance(adapter._parser, CompactResultParser)


class TestNegotiationDowngradeAffectsParsing:
    """After downgrade, subsequent parser calls must actually return compact
    results — proves the downgrade is wired through end-to-end and not just
    a cosmetic instance swap."""

    @pytest.mark.asyncio
    async def test_post_downgrade_parser_parses_compact_output(self):
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        # Pre-condition: starts as structured.
        assert isinstance(adapter._parser, StructuredResultParser)

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=_result_with_text("garbage"))
        adapter._session = mock_session

        await adapter._negotiate_format()

        # Post: downgraded, and the downgraded parser handles compact text.
        compact = "[1] 0.42 | [default] a/b.md\nHello from compact.\n"
        results, hints = adapter._parser.parse(compact)
        assert len(results) == 1
        assert hints == []
        assert results[0].score == 0.42
        assert "Hello from compact" in results[0].chunk.content


# ── Spec-noncompliant ``result.content=None`` from upstream ──────────────


class TestNoneContentDefense:
    """PR #114 fixed ``result.content=None`` in ``proxy/manager.py``; the
    surfacing client kept the same unguarded iteration in ``search`` and
    ``scratch_list`` and would crash with ``TypeError`` instead of returning
    an empty result. Both paths must degrade silently — surfacing is always
    allowed to skip on missing data."""

    @pytest.mark.asyncio
    async def test_search_returns_empty_when_content_is_none(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())
        bad = MagicMock()
        bad.content = None
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=bad)
        adapter._session = mock_session

        results, hints, outcome = await adapter.search("anything")
        assert results == []
        assert hints == []
        # ``result.content is None`` is treated as a missing-text response,
        # not a transport error — outcome is ``empty_content`` (#295).
        assert outcome == "empty_content"

    @pytest.mark.asyncio
    async def test_scratch_list_returns_empty_when_content_is_none(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())
        bad = MagicMock()
        bad.content = None
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=bad)
        adapter._session = mock_session

        entries = await adapter.scratch_list()
        assert entries == []


# ── start() cleanup on failure ───────────────────────────────────────────


class TestStartCleansUpOnFailure:
    """If `start()` fails after entering the transport+session contexts (e.g.
    `session.initialize()` raises against an unreachable server), the
    AsyncExitStack must be aclosed so the spawned subprocess and stdio streams
    aren't leaked across reconnect retries — otherwise repeated transient
    failures pile up file descriptors and zombie processes.
    """

    @pytest.mark.asyncio
    async def test_initialize_failure_unwinds_stack_and_clears_state(self, monkeypatch):
        from memtomem_stm.surfacing import mcp_client as mod

        transport_exited = asyncio.Event()
        session_exited = asyncio.Event()

        class FakeTransport:
            async def __aenter__(self):
                return (MagicMock(), MagicMock())

            async def __aexit__(self, *args):
                transport_exited.set()
                return None

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                session_exited.set()
                return None

            async def initialize(self):
                raise ConnectionError("simulated init failure")

        monkeypatch.setattr(mod, "stdio_client", lambda _params: FakeTransport())
        monkeypatch.setattr(mod, "ClientSession", FakeSession)

        adapter = McpClientSearchAdapter(SurfacingConfig())

        with pytest.raises(ConnectionError, match="simulated init failure"):
            await adapter.start()

        assert transport_exited.is_set(), "transport context must be aclosed on init failure"
        assert session_exited.is_set(), "session context must be aclosed on init failure"
        assert adapter._stack is None
        assert adapter._session is None

        # start() now marshals to the adapter's owner task (#663) — join it
        # so no pending task leaks into event-loop teardown.
        await adapter.stop()


# ── c.text=None tolerance (PR #114 parity) ──────────────────────────────


class TestTextNoneTolerance:
    """MCP spec requires TextContent.text to be str, but a spec-noncompliant
    server may return None. manager.py:1042 guards with ``c.text or ""``;
    the surfacing adapter must do the same."""

    @pytest.mark.asyncio
    async def test_search_tolerates_none_text(self):
        # result_format pinned to match the compact fixture text (injected
        # session, no negotiation).
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        mock_session = AsyncMock()

        none_content = MagicMock()
        none_content.type = "text"
        none_content.text = None

        good_content = _text_content("[1] 0.90 | [default] note.md\nreal content")

        result_obj = MagicMock()
        result_obj.content = [none_content, good_content]
        mock_session.call_tool = AsyncMock(return_value=result_obj)
        adapter._session = mock_session

        results, _, outcome = await adapter.search("test query")
        assert len(results) == 1
        assert "real content" in results[0].chunk.content
        assert outcome == "ok"

    @pytest.mark.asyncio
    async def test_search_all_none_text_returns_empty(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())
        mock_session = AsyncMock()

        none_content = MagicMock()
        none_content.type = "text"
        none_content.text = None

        result_obj = MagicMock()
        result_obj.content = [none_content]
        mock_session.call_tool = AsyncMock(return_value=result_obj)
        adapter._session = mock_session

        results, _, outcome = await adapter.search("test query")
        assert results == []
        # No model-visible text is distinct from a malformed JSON envelope.
        assert outcome == "empty_content"


# ── Outer wait_for cancellation (#290) ──────────────────────────────────


class TestOuterCancellationLazyReconnect:
    """``SurfacingEngine`` wraps adapter calls in its own timeout. When that
    fires, the inner ``call_tool`` is cancelled mid-RPC.

    The session is **not** left in a half-read state by that, and this used to
    assume otherwise (#290). Under the ``mcp>=2.0`` floor the dispatcher owns
    request-id correlation: a caller cancellation sends the peer a courtesy
    ``cancelled`` notification and pops only that request's waiter, so a late
    reply is dropped rather than mistaken for another request's. Retiring the
    session over it closes the transport out from under every sibling RPC —
    harmless while the daemon ran one call at a time, a way to fail unrelated
    requests once it does not (#874).

    ``_TRANSPORT_ERRORS`` must still NOT catch ``CancelledError`` (cooperative
    cancellation must propagate), and a session that really is broken still
    heals lazily — on a transport *error*, which every RPC call site marks."""

    @pytest.mark.asyncio
    async def test_mid_rpc_cancellation_keeps_the_session(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())

        async def hang(*_args, **_kwargs):
            # Never returns on its own — the outer timeout must cancel us.
            await asyncio.sleep(10)

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=hang)
        adapter._session = mock_session
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q"), timeout=0.05)

        # The caller changed its mind; the transport did not fail. Retiring the
        # session here is what closed it under concurrent siblings (#874).
        assert adapter._needs_reconnect is False
        assert adapter._session is mock_session
        adapter._reconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_next_call_lazy_reconnects_after_cancellation(self):
        # result_format pinned to match the compact fixture text (injected
        # session, no negotiation).
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        adapter._needs_reconnect = True  # simulate prior cancellation

        compact_output = "[1] 0.90 | [default] note.md\nhealed result\n"
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=_result_with_text(compact_output))
        adapter._session = mock_session
        adapter._reconnect = AsyncMock()  # type: ignore[method-assign]

        results, _, outcome = await adapter.search("q")

        adapter._reconnect.assert_awaited_once()
        assert adapter._needs_reconnect is False
        assert len(results) == 1
        assert "healed result" in results[0].chunk.content
        assert outcome == "ok"

    @pytest.mark.asyncio
    async def test_failed_lazy_reconnect_returns_empty_and_keeps_flag(self):
        """If the heal itself fails, the call returns empty (matching the
        ``_session is None`` path) and the flag stays so a future call can
        try again — the adapter must not get stuck pretending it's healthy."""
        adapter = McpClientSearchAdapter(SurfacingConfig())
        adapter._needs_reconnect = True

        mock_session = AsyncMock()
        adapter._session = mock_session
        adapter._reconnect = AsyncMock(side_effect=ConnectionError("still down"))  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        assert results == []
        assert hints == []
        # Failed lazy heal leaves the adapter in the same surface state as
        # ``_session is None`` — both report ``no_session`` so the engine
        # records ``ltm_unavailable`` instead of a no-results bucket (#295).
        assert outcome == "no_session"
        # Flag preserved so a later call retries the heal rather than
        # silently accepting the broken state.
        assert adapter._needs_reconnect is True
        # call_tool was never reached because heal failed.
        mock_session.call_tool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_increment_access_cancellation_keeps_the_session(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())

        async def hang(*_args, **_kwargs):
            await asyncio.sleep(10)

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=hang)
        adapter._session = mock_session

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                adapter.increment_access(["chunk-1"]),
                timeout=0.05,
            )

        assert adapter._needs_reconnect is False
        assert adapter._session is mock_session

    @pytest.mark.asyncio
    async def test_increment_access_transport_failure_is_not_replayed(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=ConnectionError("reset after dispatch"))
        adapter._session = mock_session
        adapter._shared_reconnect = AsyncMock()  # type: ignore[method-assign]

        await adapter.increment_access(["chunk-1"])

        mock_session.call_tool.assert_awaited_once()
        adapter._shared_reconnect.assert_awaited_once_with(adapter._generation)

    @pytest.mark.asyncio
    async def test_scratch_list_cancellation_keeps_the_session(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())

        async def hang(*_args, **_kwargs):
            await asyncio.sleep(10)

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(side_effect=hang)
        adapter._session = mock_session

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.scratch_list(), timeout=0.05)

        assert adapter._needs_reconnect is False
        assert adapter._session is mock_session

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda a: a.search("q"), id="search"),
            pytest.param(lambda a: a.increment_access(["chunk-1"]), id="increment_access"),
            pytest.param(lambda a: a.scratch_list(), id="scratch_list"),
            pytest.param(lambda a: a.context_compose("q"), id="context_compose"),
            pytest.param(
                lambda a: a.candidate_propose(
                    "body", source="src", source_ref="ref", idempotency_key="key"
                ),
                id="candidate_propose",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_no_entry_point_retires_the_session_on_cancellation(self, call):
        """Every RPC entry point, not just the one the bug was found in.

        The rule "a cancelled RPC retires the session" was written separately
        at each entry point, so removing it from some of them left the old
        behavior reachable through the others (#874). Parametrized so a copy
        reintroduced anywhere fails here.
        """
        adapter = McpClientSearchAdapter(SurfacingConfig())
        adapter._capabilities = replace(
            adapter._capabilities, context_compose_schema=4, candidate_propose_schema=1
        )

        async def hang(*_args, **_kwargs):
            await asyncio.sleep(10)

        session = AsyncMock()
        session.call_tool = AsyncMock(side_effect=hang)
        adapter._session = session

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(call(adapter), timeout=0.05)

        assert adapter._needs_reconnect is False
        assert adapter._dirty_generation is None
        assert adapter._session is session

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda a: a.search("q"), id="search"),
            pytest.param(lambda a: a.context_compose("q"), id="context_compose"),
            pytest.param(
                lambda a: a.candidate_propose(
                    "body", source="src", source_ref="ref", idempotency_key="key"
                ),
                id="candidate_propose",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_post_reconnect_retry_also_keeps_the_session(self, call):
        """The retry path is a second place the rule was written.

        A cancellation there is reached only after a transport error has
        already forced a reconnect, so a test whose session merely hangs never
        gets to it — the first version of the test above passed with the rule
        still in place here.
        """
        adapter = McpClientSearchAdapter(SurfacingConfig())
        adapter._capabilities = replace(
            adapter._capabilities, context_compose_schema=4, candidate_propose_schema=1
        )
        adapter._generation = 1

        broken = AsyncMock()
        broken.call_tool = AsyncMock(side_effect=ConnectionError("first attempt failed"))
        adapter._session = broken

        async def hang(*_args, **_kwargs):
            await asyncio.sleep(10)

        retry_session = AsyncMock()
        retry_session.call_tool = AsyncMock(side_effect=hang)

        async def replace_generation(expected_generation=None):
            adapter._session = retry_session
            adapter._generation = 2

        adapter._reconnect = replace_generation  # type: ignore[method-assign]

        with pytest.raises((asyncio.TimeoutError, LtmTransportError)):
            await asyncio.wait_for(call(adapter), timeout=0.05)

        # The transport error retired generation 1; the cancellation of the
        # retry must not retire generation 2 as well.
        assert adapter._session is retry_session
        assert adapter._generation == 2
        assert adapter._dirty_generation is None
        assert adapter._needs_reconnect is False

    @pytest.mark.asyncio
    async def test_a_cancelled_call_does_not_close_a_sibling_rpc(self):
        """The reason the rule changed, stated as a test.

        Two calls share one session. Cancelling the first used to retire the
        generation, so the next arrival reconnected — closing the transport
        while the second call was still awaiting a reply on it, which surfaced
        to an unrelated request as "Connection closed".
        """
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        sibling_started = asyncio.Event()
        sibling_may_finish = asyncio.Event()
        closed = False

        async def call(*_args, **kwargs):
            if kwargs.get("arguments", {}).get("query") == "victim":
                await asyncio.sleep(10)
            sibling_started.set()
            await sibling_may_finish.wait()
            if closed:
                raise ConnectionError("Connection closed")
            return _result_with_text(_COMPACT_HIT)

        session = AsyncMock()
        session.call_tool = AsyncMock(side_effect=call)
        adapter._session = session

        async def close_the_session(expected_generation=None):
            nonlocal closed
            closed = True

        adapter._reconnect = close_the_session  # type: ignore[method-assign]

        sibling = asyncio.create_task(adapter.search("sibling"))
        victim = asyncio.create_task(adapter.search("victim"))
        await asyncio.wait_for(sibling_started.wait(), timeout=1.0)
        victim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await victim

        # A newcomer must not find a session to retire.
        assert adapter._needs_reconnect is False
        sibling_may_finish.set()
        results, _, outcome = await asyncio.wait_for(sibling, timeout=1.0)
        assert outcome == "ok"
        assert results


class TestDeadPeerHealing:
    """A peer that goes away must be noticed, over a real stdio child.

    The SDK reports it as ``MCPError(CONNECTION_CLOSED)``, which inherits from
    ``Exception`` rather than ``OSError`` — so the adapter's transport
    classification did not recognize it and every call site fell through to its
    generic handler, returning ``call_error`` without marking the session for
    reconnect. The adapter stayed attached to the closed session for the life
    of the process: a daemon whose LTM child died served ``call_error`` until
    it was restarted.

    Deliberately end-to-end. A mocked session cannot produce this — the bug was
    exactly that the real exception type was not the assumed one.
    """

    # Opts out of the suite-wide child-probe stub: this test spawns its own
    # LTM child and is responsible for it (see conftest `_no_real_child_sweep`).
    @pytest.mark.real_child_sweep
    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
    @pytest.mark.asyncio
    async def test_adapter_heals_after_the_ltm_child_dies(self):
        config = SurfacingConfig(
            enabled=True,
            ltm_mcp_command=sys.executable,
            ltm_mcp_args=[str(_FAKE_LTM_SERVER)],
            timeout_seconds=30.0,
        )
        adapter = McpClientSearchAdapter(config)
        before = child_reaper.direct_child_pids()
        try:
            assert (await adapter.search("warm up query"))[2] == "ok"
            children = child_reaper.direct_child_pids() - before
            assert children, "the warm-up did not spawn an LTM child"
            generation = adapter._generation

            for pid in children:
                os.kill(pid, signal.SIGKILL)
            deadline = asyncio.get_running_loop().time() + 5.0
            while any(is_pid_alive(pid) for pid in children):
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("the LTM child did not die")
                await asyncio.sleep(0.05)

            # The call that meets the dead peer heals rather than reporting a
            # bare error and leaving the session in place.
            _, _, outcome = await adapter.search("query after the child died")
            assert outcome == "ok"
            assert adapter._generation > generation

            # And the next one reuses the replacement rather than reconnecting
            # again — one death, one reconnect.
            healed_generation = adapter._generation
            _, _, outcome = await adapter.search("another query afterwards")
            assert outcome == "ok"
            assert adapter._generation == healed_generation
        finally:
            await adapter.stop()


# ── Lazy start paths ─────────────────────────────────────────────────────


class TestLazyStart:
    """Adapter.start() is deferred from ``app_lifespan`` to the first RPC.

    The host's proxy startup used to hang on ``mcp_adapter.start()`` waiting
    for the LTM subprocess's MCP handshake, which exceeded codex's 60s
    startup_timeout and caused codex to respawn the proxy — creating two
    parallel LTM children. The fix moves start() into ``_heal_if_needed``
    so the proxy's own initialize() returns immediately. These tests pin
    the new contract: lazy bootstrap, sticky failure, lock-serialized
    concurrent first-callers.
    """

    @pytest.mark.asyncio
    async def test_first_search_triggers_start_and_returns_results(self):
        """No prior ``start()`` — search() must bootstrap the session itself
        and deliver real results, not the silent ``no_session`` of the old
        eager-start contract."""
        # result_format pinned to match the compact fixture text (start()
        # is mocked, so no negotiation runs).
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

        compact_output = "[1] 0.9 | [default] src/a.py\nfrom lazy start.\n"
        good_result = _result_with_text(compact_output)
        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=good_result)

        async def fake_start():
            adapter._session = mock_session

        adapter.start = AsyncMock(side_effect=fake_start)  # type: ignore[method-assign]

        results, hints, outcome = await adapter.search("q")

        adapter.start.assert_awaited_once()
        assert outcome == "ok"
        assert len(results) == 1
        assert "lazy start" in results[0].chunk.content.lower()
        assert adapter._start_attempted is True

    @pytest.mark.asyncio
    async def test_failed_start_is_sticky_within_lifecycle(self):
        """A start() that raises must flip ``_start_attempted`` and stop
        retrying. Otherwise every surfacing cycle would respawn the LTM
        subprocess — the exact thundering-herd the lifespan-shot avoided."""
        adapter = McpClientSearchAdapter(SurfacingConfig())
        adapter.start = AsyncMock(  # type: ignore[method-assign]
            side_effect=ConnectionError("LTM unreachable"),
        )

        first = await adapter.search("q1")
        second = await adapter.search("q2")

        assert first == ([], [], "no_session")
        assert second == ([], [], "no_session")
        # Only the first call attempted start; the second short-circuits
        # on the sticky flag instead of spawning a fresh LTM subprocess.
        adapter.start.assert_awaited_once()
        assert adapter._start_attempted is True
        assert adapter._session is None

    @pytest.mark.asyncio
    async def test_concurrent_first_callers_serialize_start(self):
        """Surfacing fires from multiple coroutines per request. Without the
        lock, two coroutines hitting ``_session is None`` simultaneously
        would each spawn a separate LTM subprocess — the same dual-process
        regression we just fixed at the lifespan level."""
        adapter = McpClientSearchAdapter(SurfacingConfig())

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=_result_with_text(""))

        start_call_count = 0

        async def fake_start():
            nonlocal start_call_count
            start_call_count += 1
            # Yield once so a concurrent caller has a real chance to race
            # the assignment — without the lock this is where the bug would
            # show up as start_call_count == 2.
            await asyncio.sleep(0)
            adapter._session = mock_session

        adapter.start = AsyncMock(side_effect=fake_start)  # type: ignore[method-assign]

        results = await asyncio.gather(
            adapter.search("q1"),
            adapter.search("q2"),
            adapter.search("q3"),
        )

        assert start_call_count == 1
        adapter.start.assert_awaited_once()
        # All three callers see the same healthy session.
        for r in results:
            assert r[2] in {"ok", "empty_content", "empty_results"}

    @pytest.mark.asyncio
    async def test_cancelled_start_resets_flag_and_propagates(self):
        """If ``start()`` is cancelled mid-init (outer wait_for timeout),
        the sticky flag must reset so a later cycle can retry — otherwise
        a single timeout permanently disables surfacing in exactly the
        slow-startup environments lazy-start was meant to help.
        Cancellation must propagate (cooperative cancellation, #290)."""
        adapter = McpClientSearchAdapter(SurfacingConfig())

        async def slow_start():
            # Simulate a long-running LTM handshake that an outer
            # wait_for will cancel before it completes.
            await asyncio.sleep(10)

        adapter.start = AsyncMock(side_effect=slow_start)  # type: ignore[method-assign]

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q"), timeout=0.05)

        # Flag reset → next caller can retry.
        assert adapter._start_attempted is False
        # No session ever materialized.
        assert adapter._session is None

    @pytest.mark.asyncio
    async def test_cancelled_start_allows_retry_on_next_call(self):
        """End-to-end: cancellation on attempt 1 must not block attempt 2.
        Pairs with the unit test above — proves the reset actually
        un-sticks the path rather than just clearing a flag in isolation."""
        adapter = McpClientSearchAdapter(SurfacingConfig())

        mock_session = AsyncMock()
        mock_session.call_tool = AsyncMock(return_value=_result_with_text(""))

        attempt = 0

        async def start_impl():
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                # First attempt: hang until outer wait_for cancels us.
                await asyncio.sleep(10)
            # Second attempt: succeed instantly.
            adapter._session = mock_session

        adapter.start = AsyncMock(side_effect=start_impl)  # type: ignore[method-assign]

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q1"), timeout=0.05)

        # Second call must reach start() again (not short-circuit on the
        # sticky flag) and succeed.
        results, _, outcome = await adapter.search("q2")
        assert attempt == 2
        assert outcome in {"ok", "empty_content", "empty_results"}
        assert adapter._session is mock_session


# ── Owner-task lifecycle (#663) ──────────────────────────────────────────


_COMPACT_HIT = "[1] 0.90 | [default] note.md\nowner task test content"


class _TrackingTransport:
    """Fake stdio transport recording which task enters/exits its context.

    Each instance gets a monotonic ``id`` so a test can assert *which*
    transport was exited — an abandoned (never-aclosed) stack leaves its
    id out of ``record["exited_ids"]`` entirely.
    """

    def __init__(self, record: dict, gate: asyncio.Event | None = None):
        self._record = record
        self._gate = gate
        self._id = record["next_id"] = record.get("next_id", 0) + 1

    async def __aenter__(self):
        self._record["enter_task"] = asyncio.current_task()
        self._record["enters"] = self._record.get("enters", 0) + 1
        self._record["last_entered_id"] = self._id
        if self._gate is not None:
            await self._gate.wait()
        return (MagicMock(), MagicMock())

    async def __aexit__(self, *args):
        # Optional stalled-rollback hook: block the aclose until released, to
        # exercise stop()'s bounded join racing a caller-cancel rollback.
        exit_gate = self._record.get("exit_gate")
        if exit_gate is not None:
            entered = self._record.get("exit_entered")
            if entered is not None:
                entered.set()
            await exit_gate.wait()
        self._record["exit_task"] = asyncio.current_task()
        self._record.setdefault("exited_ids", []).append(self._id)
        return None


class _OkSession:
    """Fake ClientSession serving a canned compact mem_search hit.

    ``initialize`` optionally blocks on ``record["init_gate"]`` so a test can
    park the start op *after* the transport context is registered on the exit
    stack, and raises once when ``record["init_raise_once"]`` is set — so a
    test can fail exactly one (possibly abandoned, #664) start attempt.
    ``call_tool`` counts invocations in ``record["call_tool_count"]`` so a
    test can assert no RPC ever reached a half-initialized session.
    """

    def __init__(self, record: dict):
        self._record = record

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def initialize(self):
        gate = self._record.get("init_gate")
        if gate is not None:
            await gate.wait()
        if self._record.pop("init_raise_once", False):
            raise RuntimeError(self._record.get("init_raise_text", "initialize failed once"))

    async def call_tool(self, _name, _args):
        self._record["call_tool_count"] = self._record.get("call_tool_count", 0) + 1
        return _result_with_text(_COMPACT_HIT)


class TestGenerationAwareReconnect:
    def _adapter(self, monkeypatch, record: dict):
        from memtomem_stm.surfacing import mcp_client as mod

        monkeypatch.setattr(mod, "stdio_client", lambda _params: _TrackingTransport(record))
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: _OkSession(record))
        return McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

    @pytest.mark.asyncio
    async def test_concurrent_transport_failures_share_one_generation_reconnect(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await adapter.start()
        assert adapter._generation == 1
        old_session = adapter._session
        assert old_session is not None

        both_started = asyncio.Event()
        release_failures = asyncio.Event()
        old_calls = 0

        async def fail_old_session(*_args, **_kwargs):
            nonlocal old_calls
            old_calls += 1
            if old_calls == 2:
                both_started.set()
            await release_failures.wait()
            raise ConnectionError("shared generation failed")

        old_session.call_tool = AsyncMock(side_effect=fail_old_session)  # type: ignore[method-assign]

        reconnect_started = asyncio.Event()
        release_reconnect = asyncio.Event()
        reconnect_generations: list[int | None] = []
        real_reconnect = adapter._reconnect

        async def gated_reconnect(expected_generation=None):
            reconnect_generations.append(expected_generation)
            reconnect_started.set()
            await release_reconnect.wait()
            await real_reconnect(expected_generation)

        adapter._reconnect = gated_reconnect  # type: ignore[method-assign]

        first = asyncio.create_task(adapter.search("first"))
        second = asyncio.create_task(adapter.search("second"))
        await asyncio.wait_for(both_started.wait(), timeout=1.0)
        release_failures.set()
        await asyncio.wait_for(reconnect_started.wait(), timeout=1.0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert reconnect_generations == [1]

        release_reconnect.set()
        outcomes = await asyncio.wait_for(asyncio.gather(first, second), timeout=1.0)

        assert [outcome for _, _, outcome in outcomes] == ["ok", "ok"]
        assert adapter._generation == 2
        assert record["enters"] == 2
        assert old_calls == 2
        # Two successful search retries plus one additive runtime-profile
        # negotiation for each connection generation.
        assert record["call_tool_count"] == 4
        assert record["exited_ids"] == [1]

        await adapter.stop()
        assert record["exited_ids"] == [1, 2]

    @pytest.mark.asyncio
    async def test_cancelled_waiter_does_not_cancel_shared_reconnect(self):
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        adapter._session = AsyncMock()
        adapter._generation = 1
        adapter._dirty_generation = 1
        adapter._needs_reconnect = True

        reconnect_started = asyncio.Event()
        release_reconnect = asyncio.Event()
        reconnect_generations: list[int | None] = []
        fresh_session = AsyncMock()

        async def gated_reconnect(expected_generation=None):
            reconnect_generations.append(expected_generation)
            reconnect_started.set()
            await release_reconnect.wait()
            adapter._session = fresh_session
            adapter._generation = 2

        adapter._reconnect = gated_reconnect  # type: ignore[method-assign]

        cancelled_waiter = asyncio.create_task(adapter._shared_reconnect(1))
        surviving_waiter = asyncio.create_task(adapter._shared_reconnect(1))
        await asyncio.wait_for(reconnect_started.wait(), timeout=1.0)
        await asyncio.sleep(0)

        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter

        flight = adapter._reconnect_flights[1]
        assert not flight.done()
        assert not flight.cancelled()

        release_reconnect.set()
        await asyncio.wait_for(surviving_waiter, timeout=1.0)
        await asyncio.sleep(0)

        assert reconnect_generations == [1]
        assert adapter._session is fresh_session
        assert adapter._generation == 2
        assert adapter._dirty_generation is None
        assert adapter._needs_reconnect is False
        assert adapter._reconnect_flights == {}

    @pytest.mark.asyncio
    async def test_post_reconnect_retry_cancellation_keeps_the_new_generation(self):
        # A transport error retires generation 1 and the retry runs on the
        # fresh generation 2. Cancelling *that* retry is still just a caller
        # changing its mind, so generation 2 stays published and clean and the
        # next call reuses it rather than reconnecting again (#874).
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))
        old_session = AsyncMock()
        old_session.call_tool = AsyncMock(side_effect=ConnectionError("old session failed"))
        adapter._session = old_session
        adapter._generation = 1

        retry_started = asyncio.Event()
        first_retry = True

        async def hang_then_answer(*_args, **_kwargs):
            nonlocal first_retry
            if first_retry:
                first_retry = False
                retry_started.set()
                await asyncio.Event().wait()
            return _result_with_text(_COMPACT_HIT)

        retry_session = AsyncMock()
        retry_session.call_tool = AsyncMock(side_effect=hang_then_answer)
        reconnect_generations: list[int | None] = []

        async def replace_generation(expected_generation=None):
            reconnect_generations.append(expected_generation)
            if expected_generation == 1:
                adapter._session = retry_session
                adapter._generation = 2
            else:  # pragma: no cover - the point of the test is that this never runs
                raise AssertionError(f"unexpected reconnect for generation: {expected_generation}")

        adapter._reconnect = replace_generation  # type: ignore[method-assign]

        search = asyncio.create_task(adapter.search("q"))
        await asyncio.wait_for(retry_started.wait(), timeout=1.0)
        search.cancel()
        with pytest.raises(asyncio.CancelledError):
            await search

        assert adapter._session is retry_session
        assert adapter._generation == 2
        assert adapter._dirty_generation is None
        assert adapter._needs_reconnect is False

        results, _, outcome = await asyncio.wait_for(adapter.search("retry"), timeout=1.0)

        assert outcome == "ok"
        assert len(results) == 1
        # Still on generation 2: only the transport error caused a reconnect.
        assert adapter._session is retry_session
        assert adapter._generation == 2
        assert reconnect_generations == [1]

    @pytest.mark.asyncio
    async def test_completed_reconnect_flights_are_evicted(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())
        fail_generation_two = True

        async def reconnect(expected_generation=None):
            nonlocal fail_generation_two
            if expected_generation == 2 and fail_generation_two:
                fail_generation_two = False
                raise ConnectionError("retryable reconnect failure")
            adapter._session = AsyncMock()
            adapter._generation = int(expected_generation) + 1

        adapter._reconnect = reconnect  # type: ignore[method-assign]

        for generation in (1, 2):
            adapter._dirty_generation = generation
            adapter._needs_reconnect = True
            if generation == 2:
                with pytest.raises(ConnectionError):
                    await adapter._shared_reconnect(generation)
            else:
                await adapter._shared_reconnect(generation)
            await asyncio.sleep(0)
            assert adapter._reconnect_flights == {}

        await adapter._shared_reconnect(2)
        await asyncio.sleep(0)
        assert adapter._generation == 3
        assert adapter._reconnect_flights == {}

    @pytest.mark.asyncio
    async def test_stop_drains_inflight_reconnect_flight(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await adapter.start()
        assert adapter._session is not None
        adapter._mark_dirty(adapter._session, adapter._generation)

        record["init_gate"] = asyncio.Event()
        search = asyncio.create_task(adapter.search("q"))
        for _ in range(100):
            if adapter.warming:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("reconnect never entered its start phase")

        adapter._STOP_TIMEOUT_SECONDS = 0.05  # type: ignore[misc]
        await asyncio.wait_for(adapter.stop(), timeout=1.0)
        results, hints, outcome = await asyncio.wait_for(search, timeout=1.0)

        assert (results, hints, outcome) == ([], [], "no_session")
        assert adapter._owner_task is not None and adapter._owner_task.done()
        assert adapter._requests.empty()
        assert adapter._reconnect_flights == {}
        assert sorted(record["exited_ids"]) == [1, 2]


class TestOwnerTaskLifecycle:
    """#663: lifecycle ops must enter AND exit the transport/session contexts
    in one dedicated owner task. Under lazy start the first RPC arrives in a
    short-lived request-handler task; entering anyio cancel scopes there
    corrupted that task's scope stack on exit (killing the STM server right
    after the first successful surfacing) and made ``stop()`` from the
    lifespan task raise the cross-task cancel-scope RuntimeError."""

    def _adapter(self, monkeypatch, record: dict, gate: asyncio.Event | None = None):
        from memtomem_stm.surfacing import mcp_client as mod

        monkeypatch.setattr(mod, "stdio_client", lambda _params: _TrackingTransport(record, gate))
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: _OkSession(record))
        # result_format pinned to compact so no version negotiation runs.
        return McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

    @pytest.mark.asyncio
    async def test_contexts_enter_and_exit_in_owner_task(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)

        async def caller():
            _, _, outcome = await adapter.search("q")
            assert outcome == "ok"
            return asyncio.current_task()

        caller_task = asyncio.create_task(caller())
        await caller_task
        assert record["enter_task"] is not caller_task, (
            "contexts must not be entered in the request task"
        )

        # Stop from yet another task: exit must still happen in the task
        # that entered (the owner), and nothing may raise.
        await asyncio.create_task(adapter.stop())
        assert record["exit_task"] is record["enter_task"]

    @pytest.mark.asyncio
    async def test_lazy_start_survives_request_task_exit(self, monkeypatch):
        """The #663 shape: the request task that triggered the lazy start
        exits, a later request from a different task still works, and a
        final stop from the main task is clean."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)

        await asyncio.create_task(adapter.search("first"))  # task exits after this
        results, _, outcome = await asyncio.create_task(adapter.search("second"))
        assert outcome == "ok"
        assert len(results) == 1
        assert record["enters"] == 1  # one session, reused across tasks

        await adapter.stop()
        assert adapter._session is None
        assert adapter._owner_task is not None and adapter._owner_task.done()

    @pytest.mark.asyncio
    async def test_stop_before_start_and_double_stop_and_rpc_after_stop(self):
        adapter = McpClientSearchAdapter(SurfacingConfig())

        await adapter.stop()  # stop before any start: no-op, no owner spawned
        assert adapter._owner_task is None
        await adapter.stop()  # idempotent

        # RPC after stop must degrade fast, not hang or spawn anything.
        results, hints, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert (results, hints, outcome) == ([], [], "no_session")
        assert adapter._owner_task is None

    @pytest.mark.asyncio
    async def test_caller_cancelled_mid_start_abandons_op_and_warms(self, monkeypatch):
        """Outer wait_for cancels the caller while the start op is in flight
        in the owner: the op is ABANDONED — it keeps running in the owner
        task and publishes the session when done — instead of being rolled
        back (#664).

        Regression for the never-warms loop: the surfacing timeout (3s) is
        below the LTM cold start (~9s ONNX model load), so rolling the start
        back on every caller timeout meant every cycle re-paid the full cold
        start and the LTM never reached a warm state. The start is parked at
        ``initialize`` — after the transport is registered on the exit stack
        — the caller times out, and the SAME start attempt must finish: the
        next call meets the warm session with no second transport enter.
        """
        record: dict = {}
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate  # park the start at initialize()
        adapter = self._adapter(monkeypatch, record)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q"), timeout=0.05)

        first_id = record["last_entered_id"]
        # The sticky flag resets so a retry stays possible, but the in-flight
        # start is NOT rolled back: its transport stays entered, the owner
        # stays alive serving it.
        assert adapter._start_attempted is False
        assert adapter._session is None
        owner = adapter._owner_task
        assert owner is not None and not owner.done(), "op cancel must not kill the owner"
        await asyncio.sleep(0.02)  # give a broken (rollback) path time to land
        assert first_id not in record.get("exited_ids", []), (
            "timed-out start must be abandoned to finish warming, not rolled back"
        )

        # Let the abandoned start finish: it publishes the session.
        init_gate.set()
        for _ in range(100):
            if adapter._session is not None:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("abandoned start never completed and published the session")

        # The next call meets the warm session — same transport, no respawn.
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"
        assert record["enters"] == 1, "the abandoned start must warm the ONE child"

        await adapter.stop()
        # The single transport ever entered is exited by stop — nothing leaked.
        assert record["exited_ids"] == [first_id]

    @pytest.mark.asyncio
    async def test_no_rpc_reaches_half_initialized_session(self, monkeypatch):
        """While an abandoned start is still parked inside ``initialize()``,
        the session must not be visible: ``_session`` publishes only after
        the full handshake (#664), so a second caller during the warm-up
        window degrades on its own timeout instead of issuing ``call_tool``
        against a session that never completed ``initialize``."""
        record: dict = {}
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate
        adapter = self._adapter(monkeypatch, record)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q1"), timeout=0.05)

        # Abandoned start is mid-initialize: not published, no RPC possible.
        assert adapter._session is None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q2"), timeout=0.05)
        assert adapter._session is None
        assert record.get("call_tool_count", 0) == 0, (
            "no call_tool may reach a session that has not finished initialize()"
        )

        init_gate.set()
        for _ in range(100):
            if adapter._session is not None:
                break
            await asyncio.sleep(0)
        _, _, outcome = await asyncio.wait_for(adapter.search("q3"), timeout=1.0)
        assert outcome == "ok"
        assert record["enters"] == 1  # q2's queued start op was skipped, not run

        await adapter.stop()

    @pytest.mark.asyncio
    async def test_session_publishes_only_after_negotiation(self, monkeypatch):
        """The publication contract covers format negotiation too: with
        ``result_format="structured"``, ``_do_start`` issues the version
        ``call_tool`` before publishing — while that call is parked,
        ``_session`` stays ``None`` and a concurrent search cannot issue
        ``mem_search`` (#664 review follow-up)."""
        from memtomem_stm.surfacing import mcp_client as mod

        record: dict = {}
        neg_gate = asyncio.Event()

        class _GatedNegotiationSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def initialize(self):
                return None

            async def call_tool(self, name, args):
                record.setdefault("call_tools", []).append((name, args))
                if args == {"action": "version"}:
                    record["version_started"] = True
                    await neg_gate.wait()
                    return _result_with_text(
                        json.dumps({"capabilities": {"search_formats": ["structured"]}})
                    )
                return _result_with_text(json.dumps({"results": [], "hints": []}))

        monkeypatch.setattr(mod, "stdio_client", lambda _params: _TrackingTransport(record))
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: _GatedNegotiationSession())
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))

        start_task = asyncio.create_task(adapter.start())
        for _ in range(100):
            if record.get("version_started"):
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("version negotiation call never started")

        # initialize() succeeded but negotiation is in flight: not published.
        assert adapter._session is None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q"), timeout=0.05)
        assert adapter._session is None
        assert all(args == {"action": "version"} for _, args in record["call_tools"]), (
            "no mem_search may be issued before negotiation completes"
        )

        neg_gate.set()
        await asyncio.wait_for(start_task, timeout=1.0)
        assert adapter._session is not None
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_second_start_op_noops_after_abandoned_start_succeeds(self, monkeypatch):
        """The double-start race (#664): caller 1 times out (start abandoned,
        sticky flag reset), caller 2 re-arms the flag and queues a SECOND
        start op behind the abandoned one. Once the abandoned op publishes
        the session, the second op must no-op on ``_do_start``'s session
        guard — running it would overwrite ``_stack`` and leak the live
        transport/child."""
        record: dict = {}
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate
        adapter = self._adapter(monkeypatch, record)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q"), timeout=0.05)

        # Caller 2 without a timeout: its start op queues behind the
        # abandoned in-flight one and waits for the owner to serve it.
        second_start = asyncio.create_task(adapter.start())
        await asyncio.sleep(0.01)

        init_gate.set()
        await asyncio.wait_for(second_start, timeout=1.0)
        assert adapter._session is not None
        assert record["enters"] == 1, "second start op must no-op, not respawn"

        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"

        await adapter.stop()
        assert record["exited_ids"] == [record["last_entered_id"]]

    @pytest.mark.asyncio
    async def test_abandoned_start_failure_allows_genuine_retry(self, monkeypatch):
        """If the ABANDONED start ultimately fails, nothing was published, so
        the next call's start op is a genuine retry (the session guard does
        not fire) — failure of an abandoned attempt must not wedge surfacing
        off (#664)."""
        record: dict = {}
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate
        record["init_raise_once"] = True  # first attempt fails after the gate
        adapter = self._adapter(monkeypatch, record)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.search("q"), timeout=0.05)

        first_id = record["last_entered_id"]
        init_gate.set()
        # The abandoned attempt fails and rolls back its own transport.
        for _ in range(100):
            if first_id in record.get("exited_ids", []):
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("failed abandoned start never rolled back its transport")
        assert adapter._session is None

        # Next call retries for real (flag was reset by the caller cancel).
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"
        assert record["enters"] == 2

        await adapter.stop()
        assert sorted(record["exited_ids"]) == [1, 2]

    @pytest.mark.asyncio
    async def test_abandoned_start_failure_reaches_the_loop_handler_redacted(
        self, monkeypatch, caplog, capsys
    ):
        """The routine #1663 path: a surfacing timeout cancels the caller of an
        in-flight start, then the start fails. ``_submit`` retrieves the failure,
        but Python 3.14's ``shield`` still hands it to the loop's exception
        handler; the redacting handler must report it without its text."""
        from memtomem_stm.utils.loop_exceptions import redacting_exception_handler

        canary = "CANARY-start-token=s3cr3t"
        caplog.set_level(logging.DEBUG)
        loop = asyncio.get_running_loop()
        calls: list[dict] = []

        def handler(loop_: asyncio.AbstractEventLoop, context: dict) -> None:
            calls.append(context)
            redacting_exception_handler(loop_, context)

        saved = loop.get_exception_handler()
        loop.set_exception_handler(handler)
        try:
            record: dict = {"init_raise_once": True, "init_raise_text": canary}
            init_gate = asyncio.Event()
            record["init_gate"] = init_gate
            adapter = self._adapter(monkeypatch, record)

            caller = asyncio.create_task(adapter.search("q"))
            # Cancel only once the owner is inside the op, so the in-flight
            # (abandoned) branch runs rather than the queued-skip one.
            for _ in range(200):
                if "last_entered_id" in record:
                    break
                await asyncio.sleep(0)
            else:
                pytest.fail("owner never entered the start op")
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller

            first_id = record["last_entered_id"]
            init_gate.set()
            for _ in range(200):
                if first_id in record.get("exited_ids", []):
                    break
                await asyncio.sleep(0)
            else:
                pytest.fail("failed abandoned start never rolled back its transport")
            for _ in range(5):
                await asyncio.sleep(0)
            await adapter.stop()
        finally:
            loop.set_exception_handler(saved)

        if sys.version_info >= (3, 14):
            # The injected failure did reach the handler, through shield's report.
            shielded = [
                c for c in calls if str(c.get("message", "")).endswith("in shielded future")
            ]
            assert [str(c.get("exception")) for c in shielded] == [canary]
            assert "exception in shielded future: RuntimeError" in [
                r.getMessage()
                for r in caplog.records
                if r.name == "memtomem_stm.utils.loop_exceptions"
            ]
        texts = [
            r.getMessage() + (logging.Formatter().formatException(r.exc_info) if r.exc_info else "")
            for r in caplog.records
        ]
        assert not any(canary in t for t in texts)
        assert canary not in capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_cancelled_mid_reconnect_clears_flag_owner_side(self, monkeypatch):
        """A caller cancelled mid-reconnect abandons the op; when the owner
        finishes it, the owner clears ``_needs_reconnect`` itself — otherwise
        the next call would run a redundant close+start cycle against the
        fresh session the abandoned reconnect just built (#664)."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await adapter.start()
        assert record["enters"] == 1

        adapter._needs_reconnect = True
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate  # park the reconnect's start half

        caller = asyncio.create_task(adapter.search("q"))
        await asyncio.sleep(0.01)  # heal path entered _reconnect, parked
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        init_gate.set()
        for _ in range(100):
            if not adapter._needs_reconnect:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("abandoned reconnect never cleared _needs_reconnect")
        assert adapter._session is not None

        record["init_gate"] = None
        _, _, outcome = await asyncio.wait_for(adapter.search("q2"), timeout=1.0)
        assert outcome == "ok"
        assert record["enters"] == 2, "next RPC must not reconnect again"

        await adapter.stop()
        assert sorted(record["exited_ids"]) == [1, 2]

    @pytest.mark.asyncio
    async def test_caller_cancelled_while_queued_op_is_skipped(self, monkeypatch):
        record: dict = {}
        gate = asyncio.Event()
        adapter = self._adapter(monkeypatch, record, gate)

        t1 = asyncio.create_task(adapter.start())
        await asyncio.sleep(0.01)  # owner picked up op1, blocked on the gate
        t2 = asyncio.create_task(adapter.start())
        await asyncio.sleep(0.01)  # op2 queued behind op1
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2

        gate.set()
        await t1  # op1 unaffected by op2's abandonment
        assert adapter._session is not None
        assert record["enters"] == 1, "abandoned queued op must not run"
        owner = adapter._owner_task
        assert owner is not None and not owner.done()
        await adapter.stop()

    @staticmethod
    async def _lazy_started_owner(adapter) -> asyncio.Task[None]:
        """Warm the adapter through a lazy RPC, so ``_start_attempted`` is set
        the way production leaves it, and return the live owner task."""
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"
        assert adapter._start_attempted is True
        owner = adapter._owner_task
        assert owner is not None and not owner.done()
        return owner

    @pytest.mark.asyncio
    async def test_owner_cancelled_between_ops_closes_contexts_in_task(self, monkeypatch, caplog):
        """An owner cancelled from outside while idle — what a signalled
        shutdown does to every task (#1571) — exits the contexts it entered,
        in its own task, instead of leaving them for ``stop()`` to abandon."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        entered_id = record["last_entered_id"]

        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert record.get("exited_ids") == [entered_id]
        assert record["exit_task"] is owner
        assert adapter._stack is None and adapter._session is None

        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
            await asyncio.wait_for(adapter.stop(), timeout=1.0)
        assert not [r for r in caplog.records if "abandoning" in r.getMessage()]

    @pytest.mark.asyncio
    async def test_in_task_close_runs_past_a_counted_cancellation(self, monkeypatch):
        """anyio (since 4.16) re-raises a native cancellation still counted on
        the task from the first cancel scope a close exits (#1568). The close
        the owner runs after its own cancellation must not be cut short by
        that one: this fake exit raises exactly when the count is non-zero."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        original_aexit = _TrackingTransport.__aexit__

        async def anyio_like_aexit(self, *args):
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            return await original_aexit(self, *args)

        # Before the start: the exit stack binds ``__aexit__`` at enter time.
        monkeypatch.setattr(_TrackingTransport, "__aexit__", anyio_like_aexit)
        owner = await self._lazy_started_owner(adapter)
        entered_id = record["last_entered_id"]
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert record.get("exited_ids") == [entered_id]

    @pytest.mark.asyncio
    async def test_a_cancelled_start_rollback_is_not_reported_as_an_in_task_close(
        self, monkeypatch, caplog
    ):
        """A cancel mid-start rolls the start back. When that rollback is itself
        cut short by the counted cancellation (anyio 4.16), the start must still
        drop its stack, or the owner's cancellation path takes the emptied
        stack and logs a close that did not run to its end."""
        record: dict = {"init_gate": asyncio.Event()}  # never set: start parks
        adapter = self._adapter(monkeypatch, record)
        original_aexit = _TrackingTransport.__aexit__

        async def anyio_like_aexit(self, *args):
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            return await original_aexit(self, *args)

        monkeypatch.setattr(_TrackingTransport, "__aexit__", anyio_like_aexit)
        starter = asyncio.create_task(adapter.start())
        for _ in range(50):
            if record.get("enters"):
                break
            await asyncio.sleep(0)
        owner = adapter._owner_task
        assert owner is not None and record.get("enters") == 1

        with caplog.at_level("INFO", logger="memtomem_stm.surfacing.mcp_client"):
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=1.0)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(starter, timeout=1.0)
        assert adapter._stack is None
        assert not [r for r in caplog.records if "in-task" in r.getMessage()]
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_owner_crash_recovers_without_hanging(self, monkeypatch):
        """An owner lost to an outside cancellation closes its own contexts
        (#1571), and the next RPC brings surfacing back on a fresh owner and
        transport without anyone calling ``_reconnect()``.

        The closed session must not leave the adapter stuck: the lazy start
        already ran once, so without being re-armed every later call would
        return ``no_session`` for the adapter's lifetime.
        """
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        stale_id = record["last_entered_id"]
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert stale_id in record.get("exited_ids", [])
        assert record["exit_task"] is owner, "closed in the task that entered it"

        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"
        assert adapter._owner_task is not owner
        assert record["last_entered_id"] != stale_id, "recovery must enter a fresh transport"

        await adapter.stop()
        assert sorted(record["exited_ids"]) == [stale_id, record["last_entered_id"]]

    @pytest.mark.asyncio
    async def test_stop_during_in_task_close_returns_normally(self, monkeypatch):
        """``stop()`` arriving while a cancelled owner is still closing joins
        that close. The owner was cancelled from outside, so it would end
        cancelled, and ``stop()``'s join must not hand that ``CancelledError``
        to its own caller — teardown guards catch only ``Exception``."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        record["exit_gate"] = gate = asyncio.Event()
        record["exit_entered"] = entered = asyncio.Event()

        owner.cancel()
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        stopper = asyncio.create_task(adapter.stop())
        await asyncio.sleep(0.01)
        assert not stopper.done()
        gate.set()

        await asyncio.wait_for(stopper, timeout=1.0)  # raises if stop() leaked the cancel
        assert owner.done()
        assert record["exited_ids"] == [record["last_entered_id"]]

    @pytest.mark.asyncio
    async def test_cancelling_stop_during_the_in_task_close_is_not_lost(self, monkeypatch):
        """A caller of ``stop()`` cancelled while it joins a closing owner must
        see its cancellation. ``wait_for`` hands it to the owner, which returns
        normally once ``_stopped`` is set — so without a check at the join the
        cancellation would be swallowed and ``stop()`` would report success."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        record["exit_gate"] = asyncio.Event()  # held: the close does not finish
        record["exit_entered"] = entered = asyncio.Event()

        owner.cancel()
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        stopper = asyncio.create_task(adapter.stop())
        await asyncio.sleep(0.01)
        assert not stopper.done()
        stopper.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopper, timeout=1.0)
        assert owner.done()
        assert adapter._stack is None and adapter._session is None

    @pytest.mark.asyncio
    async def test_compose_reconnect_during_the_close_is_a_transport_failure(self, monkeypatch):
        """A ``mem_do`` RPC that fails just as the owner starts closing reaches
        the reconnect while the owner is retiring. That refusal is a closed
        connection, so the caller's transport-error handling sees it as one."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        session = adapter._session
        assert session is not None
        record["exit_gate"] = gate = asyncio.Event()
        record["exit_entered"] = entered = asyncio.Event()

        async def fail_as_owner_retires(_name, _args):
            # No await after the cancel: the caller marks this generation dirty
            # while the session is still published, and the owner starts
            # retiring before the reconnect flight reaches ``_submit``.
            owner.cancel()
            raise OSError("pipe closed")

        session.call_tool = fail_as_owner_retires  # type: ignore[method-assign]
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(adapter._call_mem_do("version", {}), timeout=1.0)
        assert entered.is_set(), "the owner was closing when the reconnect ran"
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_rpc_during_in_task_close_degrades_then_recovers(self, monkeypatch):
        """While the cancelled owner is still closing, a caller gets a prompt
        ``no_session`` and spends nothing; once the owner is gone, the next
        call recovers on a fresh owner."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        stale_id = record["last_entered_id"]
        record["exit_gate"] = gate = asyncio.Event()
        record["exit_entered"] = entered = asyncio.Event()

        owner.cancel()
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "no_session"
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(adapter.start(), timeout=1.0)

        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        record["exit_gate"] = None
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"
        assert record["last_entered_id"] != stale_id
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_rpc_during_close_of_a_warmed_up_session_spends_no_lazy_start(
        self, monkeypatch, caplog
    ):
        """A session warmed by ``warm_up()`` leaves the lazy start unspent. A
        caller arriving while the cancelled owner closes it must not spend it
        on that owner — that start would be refused and logged as surfacing
        disabled, though nothing failed but timing."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await asyncio.wait_for(adapter.warm_up(), timeout=1.0)
        assert adapter._start_attempted is False
        owner = adapter._owner_task
        assert owner is not None
        record["exit_gate"] = gate = asyncio.Event()
        record["exit_entered"] = entered = asyncio.Event()

        owner.cancel()
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
            _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "no_session"
        assert adapter._start_attempted is False
        assert not [r for r in caplog.records if "surfacing disabled" in r.getMessage()]

        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        record["exit_gate"] = None
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "ok"
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_a_cancel_arriving_with_the_first_still_cuts_the_close_short(self, monkeypatch):
        """Two ``cancel()`` calls before the idle owner resumes deliver one
        ``CancelledError`` counted twice. The close clears only the one it is
        handling; the other is a second cancellation and must still interrupt,
        or a deadline cancel from ``stop()`` would be lost. The fake exit raises
        while any cancellation is counted, the way anyio 4.16 does."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        original_aexit = _TrackingTransport.__aexit__

        async def anyio_like_aexit(self, *args):
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            return await original_aexit(self, *args)

        monkeypatch.setattr(_TrackingTransport, "__aexit__", anyio_like_aexit)
        owner = await self._lazy_started_owner(adapter)
        owner.cancel()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, timeout=1.0)
        assert record.get("exited_ids") is None, "the second cancel must cut the close short"
        assert adapter._stack is None and adapter._session is None
        await asyncio.wait_for(adapter.stop(), timeout=1.0)

    @pytest.mark.asyncio
    async def test_a_lazy_caller_waiting_on_the_lock_spends_nothing_on_a_retiring_owner(
        self, monkeypatch, caplog
    ):
        """A caller already waiting for ``_start_lock`` when the owner began
        retiring gets ``no_session`` and leaves the lazy start unspent."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        async with adapter._start_lock:
            waiter = asyncio.create_task(adapter.search("q"))
            await asyncio.sleep(0.01)  # past the top-of-heal check, parked on the lock
            assert not waiter.done()
            adapter._owner_retiring = True  # what a cancelled owner sets first
        with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
            _, _, outcome = await asyncio.wait_for(waiter, timeout=1.0)
        assert outcome == "no_session"
        assert adapter._start_attempted is False
        assert not [r for r in caplog.records if "surfacing disabled" in r.getMessage()]
        adapter._owner_retiring = False
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_second_cancel_during_in_task_close_still_ends_the_owner(self, monkeypatch):
        """A second cancellation cuts the in-task close short: the owner still
        ends, keeps no stack, and fails what was queued instead of leaving a
        caller waiting."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        owner = await self._lazy_started_owner(adapter)
        record["exit_gate"] = asyncio.Event()  # never set
        record["exit_entered"] = entered = asyncio.Event()

        owner.cancel()
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        # Queued behind the close: put directly, since ``_submit`` refuses
        # new work while the owner is closing.
        from memtomem_stm.surfacing.mcp_client import _OwnerRequest

        queued = _OwnerRequest("start", asyncio.get_running_loop().create_future())
        adapter._requests.put_nowait(queued)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, timeout=1.0)

        assert adapter._stack is None and adapter._session is None
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(queued.fut, timeout=1.0)
        await asyncio.wait_for(adapter.stop(), timeout=1.0)

    @pytest.mark.asyncio
    async def test_rpc_overlapping_the_in_task_close_fails_as_a_closed_connection(
        self, monkeypatch
    ):
        """An RPC already on the session when a cancelled owner unpublishes it
        gets a transport error. ``_mark_dirty`` ignores the unpublished session,
        so the reconnect returns with nothing published; the retry must fail
        as a closed connection, not trip the live-session assert."""
        from memtomem_stm.surfacing.mcp_client import _LtmConnectionClosed

        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await self._lazy_started_owner(adapter)
        session = adapter._session
        assert session is not None

        async def fail_after_unpublish(_name, _args):
            adapter._session = None  # what the retiring owner does first
            raise OSError("pipe closed")

        session.call_tool = fail_after_unpublish  # type: ignore[method-assign]
        with pytest.raises(_LtmConnectionClosed):
            await asyncio.wait_for(adapter._call_mem_do("version", {}), timeout=1.0)
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_session_unpublished_before_the_lazy_caller_resumes(self, monkeypatch):
        """The owner can publish a session, resolve the lazy start, and be
        cancelled (unpublishing it) before the waiting caller runs again. The
        caller must see ``no_session``, not trip the live-session assert."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        original_do_start = adapter._do_start

        async def start_then_lose_owner() -> None:
            await original_do_start()
            task = asyncio.current_task()
            assert task is not None
            task.get_loop().call_soon(task.cancel)

        adapter._do_start = start_then_lose_owner  # type: ignore[method-assign]
        _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
        assert outcome == "no_session"
        owner = adapter._owner_task
        assert owner is not None
        for _ in range(50):
            if owner.done():
                break
            await asyncio.sleep(0)
        assert owner.done()
        await adapter.stop()

    @pytest.mark.asyncio
    async def test_stop_unblocks_stuck_start_caller(self, monkeypatch):
        """stop() against an owner stuck mid-start must cancel the op
        in-task, resolve the stuck caller (→ no_session), and return in
        bounded time."""
        record: dict = {}
        gate = asyncio.Event()  # never set — start blocks forever
        adapter = self._adapter(monkeypatch, record, gate)
        adapter._STOP_TIMEOUT_SECONDS = 0.2  # type: ignore[misc]

        t1 = asyncio.create_task(adapter.search("q"))
        await asyncio.sleep(0.05)  # owner blocked inside the transport enter

        await asyncio.wait_for(adapter.stop(), timeout=2.0)

        results, hints, outcome = await asyncio.wait_for(t1, timeout=1.0)
        assert (results, hints, outcome) == ([], [], "no_session")
        assert adapter._owner_task is not None and adapter._owner_task.done()

    @pytest.mark.asyncio
    async def test_shutdown_cancel_exits_owner(self, monkeypatch):
        """Shutdown precedence (#663 round-3): when ``stop()`` has set
        ``_stopped`` and its bounded join cancels the owner, the owner must
        exit — not treat the cancellation as recoverable and resume serving
        (which, because ``stop()``'s ``wait_for(owner)`` waits for the task
        to finish, would defeat the bounded join). Cancels the owner while it
        is between ops; with the fix the owner exits, without it the owner
        uncancels and loops back to ``queue.get()``, never finishing.
        """
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await adapter.start()
        owner = adapter._owner_task
        assert owner is not None and not owner.done()

        # The race window: stop() has begun, its bounded join cancels the owner.
        adapter._stopped = True
        owner.cancel()

        # Give the owner a few turns to process the cancellation.
        for _ in range(50):
            if owner.done():
                break
            await asyncio.sleep(0)
        assert owner.done(), "owner must exit on a shutdown cancel, not resume serving"

        # A subsequent stop() is a clean no-op (owner already gone).
        await asyncio.wait_for(adapter.stop(), timeout=1.0)
        assert adapter._stack is None and adapter._session is None


# ── stop() bounds its join with a cancelled owner (#1612) ────────────────


def _install_stubborn_exit(
    monkeypatch, record: dict, release: asyncio.Event, *, raise_after: BaseException | None = None
) -> None:
    """Make every ``_TrackingTransport`` exit stay pending until ``release``,
    swallowing each cancellation that reaches it (counted in
    ``record["exit_cancels"]``): an anyio exit that keeps joining its children
    after a cancel. Install before the transport is entered — the exit stack
    binds ``__aexit__`` at enter time."""
    original_aexit = _TrackingTransport.__aexit__

    async def stubborn_aexit(self, *args):
        entered = record.get("exit_entered")
        if entered is not None:
            entered.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                record["exit_cancels"] = record.get("exit_cancels", 0) + 1
        if raise_after is not None:
            raise raise_after
        return await original_aexit(self, *args)

    monkeypatch.setattr(_TrackingTransport, "__aexit__", stubborn_aexit)


class TestBoundedStopJoin:
    """``stop()`` returns within ``_STOP_TIMEOUT_SECONDS`` plus
    ``_STOP_CANCEL_GRACE_SECONDS`` even when the owner it cancelled keeps
    unwinding, so the teardown and the leaked-child sweep after it are not
    held until the watchdog fires (#1612).

    Each test releases the stuck exit from a timer set well past the bound,
    so on code whose join waits for the owner ``stop()`` returns late — the
    elapsed-time assertion fails — instead of hanging the suite.
    """

    TIMEOUT = 0.1
    GRACE = 0.3
    MARGIN = 0.3
    RELEASE_AFTER = 2.0

    @property
    def bound(self) -> float:
        return self.TIMEOUT + self.GRACE + self.MARGIN

    def _adapter(self, monkeypatch, record: dict, gate: asyncio.Event | None = None):
        from memtomem_stm.surfacing import mcp_client as mod

        monkeypatch.setattr(mod, "stdio_client", lambda _params: _TrackingTransport(record, gate))
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: _OkSession(record))
        monkeypatch.setattr(McpClientSearchAdapter, "_STOP_TIMEOUT_SECONDS", self.TIMEOUT)
        # raising=False: absent on the code before #1612, whose run must fail
        # on the assertions rather than here.
        monkeypatch.setattr(
            McpClientSearchAdapter, "_STOP_CANCEL_GRACE_SECONDS", self.GRACE, raising=False
        )
        return McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

    def _release_later(self, release: asyncio.Event) -> asyncio.TimerHandle:
        return asyncio.get_running_loop().call_later(self.RELEASE_AFTER, release.set)

    @staticmethod
    async def _timed(coro) -> float:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.wait_for(coro, timeout=10.0)
        return loop.time() - t0

    @staticmethod
    async def _start_parked(adapter, record: dict) -> asyncio.Task[None]:
        """A start whose transport is entered and whose ``initialize`` parks
        on ``record["init_gate"]``; returns the waiting ``start()`` caller."""
        starter = asyncio.create_task(adapter.start())
        for _ in range(100):
            if record.get("enters"):
                break
            await asyncio.sleep(0)
        assert record.get("enters") == 1
        await asyncio.sleep(0.01)  # past the enter, parked in initialize
        return starter

    @staticmethod
    def _spy_queue(adapter) -> list:
        queued: list = []
        put = adapter._requests.put_nowait

        def spy(req):
            queued.append(req)
            put(req)

        adapter._requests.put_nowait = spy  # type: ignore[method-assign]
        return queued

    @staticmethod
    async def _finish(
        owner: asyncio.Task[None] | None, release: asyncio.Event, *callers: asyncio.Task
    ) -> None:
        """Cleanup: release the exit, end the owner, and collect each caller's
        outcome — a ``start()`` caller fails once the owner stops, and a task
        whose exception is never retrieved warns in a later test."""
        release.set()
        if owner is not None and not owner.done():
            owner.cancel()
            await asyncio.wait({owner}, timeout=2.0)
        stranded: set[asyncio.Task] = set()
        if callers:
            _, stranded = await asyncio.wait(callers, timeout=2.0)
            for caller in stranded:
                caller.cancel()
            if stranded:
                await asyncio.wait(stranded, timeout=2.0)
        for caller in callers:
            if caller.done() and not caller.cancelled():
                caller.exception()
        assert not stranded, f"callers left waiting: {sorted(t.get_name() for t in stranded)}"

    @pytest.mark.asyncio
    async def test_stop_is_bounded_while_the_in_task_close_keeps_unwinding(
        self, monkeypatch, caplog
    ):
        """The #1610 path: a signalled shutdown cancels the idle owner, whose
        in-task close then stays pending past ``stop()``'s own cancellation
        (the owner's second). ``stop()`` returns within the bound and leaves the
        close to the owner; once the exit finishes, the owner ends in its own
        task and nothing is reported unretrieved."""
        import gc

        record: dict = {"exit_entered": asyncio.Event()}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        owner = await TestOwnerTaskLifecycle._lazy_started_owner(adapter)
        entered_id = record["last_entered_id"]
        loop = asyncio.get_running_loop()
        unhandled: list[dict] = []
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        timer = self._release_later(release)
        try:
            owner.cancel()
            await asyncio.wait_for(record["exit_entered"].wait(), timeout=1.0)
            with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
                elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"
            assert not owner.done(), "the owner is still unwinding when stop() returns"
            assert record.get("exit_cancels") == 1, "stop() cancelled the owner once"
            assert any("still unwinding" in r.getMessage() for r in caplog.records)

            release.set()
            await asyncio.wait_for(owner, timeout=1.0)
            assert record["exited_ids"] == [entered_id]
            assert record["exit_task"] is owner, "the exit ran in the owner task"
            gc.collect()
            await asyncio.sleep(0)
            assert not unhandled, unhandled
        finally:
            timer.cancel()
            loop.set_exception_handler(previous_handler)
            await self._finish(owner, release)

    @pytest.mark.asyncio
    async def test_stop_is_bounded_while_a_start_rollback_keeps_unwinding(self, monkeypatch):
        """The in-op path: ``stop()``'s cancel lands in a parked start, whose
        rollback exit then stays pending. ``stop()`` returns within the bound;
        the parked ``start()`` caller is answered once the rollback ends."""
        record: dict = {"init_gate": asyncio.Event()}  # never set: start parks
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        starter = await self._start_parked(adapter, record)
        owner = adapter._owner_task
        timer = self._release_later(release)
        try:
            elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"
            assert owner is not None and not owner.done()

            release.set()
            with pytest.raises(RuntimeError, match="owner task stopped"):
                await asyncio.wait_for(starter, timeout=1.0)
            await asyncio.wait_for(owner, timeout=1.0)
            assert record["exited_ids"] == [1]
            assert adapter._stack is None and adapter._session is None
        finally:
            timer.cancel()
            await self._finish(owner, release, starter)

    @pytest.mark.asyncio
    async def test_stop_leaves_the_stack_and_the_close_to_a_live_owner(self, monkeypatch):
        """While the owner is alive, ``stop()`` must not drop ``_stack`` (the
        owner closes by it) nor cancel the queued close (the owner skips a
        cancelled request). Checked on the rollback path, where the stack is
        still published when ``stop()`` gives up."""
        record: dict = {"init_gate": asyncio.Event()}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        starter = await self._start_parked(adapter, record)
        owner = adapter._owner_task
        stack = adapter._stack
        assert stack is not None
        queued = self._spy_queue(adapter)
        timer = self._release_later(release)
        try:
            elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"
            [close] = [req for req in queued if req.op == "close"]
            assert adapter._stack is stack
            assert not close.fut.done(), "the queued close is the owner's to resolve"

            release.set()
            assert owner is not None
            await asyncio.wait_for(owner, timeout=1.0)
            assert adapter._stack is None
            assert close.fut.done()
            with pytest.raises(RuntimeError, match="owner task stopped"):
                await asyncio.wait_for(starter, timeout=1.0)
        finally:
            timer.cancel()
            await self._finish(owner, release, starter)

    @pytest.mark.asyncio
    async def test_a_flight_queued_behind_the_stuck_op_does_not_hold_stop(self, monkeypatch):
        """A reconnect flight whose request waits behind the stuck op cannot
        finish before the owner drains; ``stop()`` must not wait for it. The
        search on that flight is answered once the owner is done."""
        record: dict = {"init_gate": asyncio.Event()}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        starter = await self._start_parked(adapter, record)
        owner = adapter._owner_task
        queued = self._spy_queue(adapter)
        adapter._dirty_generation = adapter._generation
        search = asyncio.create_task(adapter.search("q"))
        for _ in range(100):
            if any(req.op == "reconnect" for req in queued):
                break
            await asyncio.sleep(0)
        assert [req.op for req in queued] == ["reconnect"]
        timer = self._release_later(release)
        try:
            elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"
            assert not search.done()

            release.set()
            _, _, outcome = await asyncio.wait_for(search, timeout=1.0)
            assert outcome == "no_session"
            assert adapter._reconnect_flights == {}
            with pytest.raises(RuntimeError, match="owner task stopped"):
                await asyncio.wait_for(starter, timeout=1.0)
        finally:
            timer.cancel()
            await self._finish(owner, release, starter, search)

    @pytest.mark.asyncio
    async def test_a_flight_that_outlives_the_owner_does_not_hold_stop(self, monkeypatch):
        """An owner that finishes inside the grace, with a flight that does not
        depend on it still pending: ``stop()`` still returns within the bound."""
        record: dict = {"init_gate": asyncio.Event(), "exit_entered": asyncio.Event()}
        release = asyncio.Event()
        flight_release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        starter = await self._start_parked(adapter, record)
        owner = adapter._owner_task
        flight = asyncio.create_task(flight_release.wait())
        adapter._reconnect_flights[99] = flight  # type: ignore[assignment]

        async def release_once_cancelled() -> None:
            # ``stop()``'s cancel sent the owner into its rollback exit: let
            # it finish early in the grace rather than racing the grace timer.
            await record["exit_entered"].wait()
            release.set()

        releaser = asyncio.create_task(release_once_cancelled())
        timer = asyncio.get_running_loop().call_later(self.RELEASE_AFTER, flight_release.set)
        try:
            elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"
            assert owner is not None and owner.done()
            assert not flight.done()
        finally:
            timer.cancel()
            flight_release.set()
            await flight
            await self._finish(owner, release, starter, releaser)

    @pytest.mark.asyncio
    async def test_a_cancelled_stop_raises_and_still_cancels_the_owner(self, monkeypatch):
        """A caller of ``stop()`` cancelled while it waits: ``stop()`` still
        cancels the owner (so it unwinds in-task), raises the caller's
        cancellation within the grace, and the search on a flight gets its own
        outcome rather than a cancellation nobody sent it."""
        record: dict = {"init_gate": asyncio.Event(), "exit_entered": asyncio.Event()}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        starter = await self._start_parked(adapter, record)
        owner = adapter._owner_task
        adapter._dirty_generation = adapter._generation
        search = asyncio.create_task(adapter.search("q"))
        await asyncio.sleep(0.01)
        timer = self._release_later(release)
        loop = asyncio.get_running_loop()
        try:
            stopper = asyncio.create_task(adapter.stop())
            await asyncio.sleep(self.TIMEOUT / 2)
            t0 = loop.time()
            stopper.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(stopper, timeout=5.0)
            elapsed = loop.time() - t0
            assert elapsed < self.GRACE + self.MARGIN, f"stop() took {elapsed:.2f}s"
            assert record["exit_entered"].is_set(), "the owner was cancelled into its rollback"

            release.set()
            _, _, outcome = await asyncio.wait_for(search, timeout=1.0)
            assert outcome == "no_session"
            with pytest.raises(RuntimeError, match="owner task stopped"):
                await asyncio.wait_for(starter, timeout=1.0)
        finally:
            timer.cancel()
            await self._finish(owner, release, starter, search)

    @pytest.mark.asyncio
    async def test_a_second_cancel_ends_the_grace_wait_at_once(self, monkeypatch):
        record: dict = {"init_gate": asyncio.Event(), "exit_entered": asyncio.Event()}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        monkeypatch.setattr(
            McpClientSearchAdapter, "_STOP_CANCEL_GRACE_SECONDS", 1.5, raising=False
        )
        _install_stubborn_exit(monkeypatch, record, release)
        starter = await self._start_parked(adapter, record)
        owner = adapter._owner_task
        timer = self._release_later(release)
        loop = asyncio.get_running_loop()
        try:
            stopper = asyncio.create_task(adapter.stop())
            await asyncio.sleep(self.TIMEOUT / 2)
            stopper.cancel()
            await asyncio.wait_for(record["exit_entered"].wait(), timeout=1.0)
            t0 = loop.time()
            stopper.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(stopper, timeout=5.0)
            elapsed = loop.time() - t0
            assert elapsed < self.MARGIN, f"stop() took {elapsed:.2f}s after the second cancel"
        finally:
            timer.cancel()
            await self._finish(owner, release, starter)

    @pytest.mark.asyncio
    async def test_a_reconnect_whose_close_outlives_stop_starts_no_transport(self, monkeypatch):
        """A reconnect's close absorbs ``stop()``'s cancel and returns only
        after ``stop()`` did. The owner must not go on into the start: a child
        spawned then would postdate the sweep's snapshot."""
        record: dict = {"exit_entered": asyncio.Event()}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        owner = await TestOwnerTaskLifecycle._lazy_started_owner(adapter)
        session = adapter._session
        assert session is not None
        adapter._mark_dirty(session, adapter._generation)
        search = asyncio.create_task(adapter.search("q"))
        await asyncio.wait_for(record["exit_entered"].wait(), timeout=1.0)
        timer = self._release_later(release)
        try:
            elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"

            release.set()
            _, _, outcome = await asyncio.wait_for(search, timeout=1.0)
            assert outcome == "no_session"
            await asyncio.wait_for(owner, timeout=1.0)
            assert record["enters"] == 1, "no transport entered after stop() began"
        finally:
            timer.cancel()
            await self._finish(owner, release, search)

    @pytest.mark.asyncio
    async def test_a_start_completing_after_stop_began_rolls_back_unpublished(self, monkeypatch):
        record: dict = {"init_gate": asyncio.Event()}
        adapter = self._adapter(monkeypatch, record)
        starter = await self._start_parked(adapter, record)
        stopper = asyncio.create_task(adapter.stop())
        await asyncio.sleep(0)
        record["init_gate"].set()  # the start finishes inside stop()'s timeout
        await asyncio.wait_for(stopper, timeout=self.bound)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(starter, timeout=1.0)
        assert adapter._generation == 0, "the session was never published"
        assert record["exited_ids"] == [1]
        assert record["exit_task"] is adapter._owner_task

    @pytest.mark.asyncio
    async def test_no_search_reaches_a_session_whose_close_is_pending(self, monkeypatch):
        """From the moment ``stop()`` begins, a fresh search gets
        ``no_session`` without an RPC, also once ``stop()`` has returned while
        the owner's close is still pending."""
        record: dict = {}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release)
        owner = await TestOwnerTaskLifecycle._lazy_started_owner(adapter)
        calls = record["call_tool_count"]
        timer = self._release_later(release)
        try:
            stopper = asyncio.create_task(adapter.stop())
            await asyncio.sleep(0.01)  # the close is in the stubborn exit
            assert not stopper.done()
            assert adapter.capabilities_ready is False
            _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
            assert outcome == "no_session"

            await asyncio.wait_for(stopper, timeout=self.bound)
            _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=1.0)
            assert outcome == "no_session"
            assert record["call_tool_count"] == calls
        finally:
            timer.cancel()
            await self._finish(owner, release)

    @pytest.mark.asyncio
    async def test_a_reconnect_waiter_gets_no_session_published_after_stop(self, monkeypatch):
        """A search already waiting on a reconnect when ``stop()`` begins: the
        reconnect's start must not publish, so the waiter makes no RPC."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        searches: list[str] = []
        ok_call_tool = _OkSession.call_tool

        async def counting_call_tool(self, name, args):
            # By name: the reconnect's start negotiates over its new session
            # before it reaches the publish check, and that is not a search.
            if name == "mem_search":
                searches.append(name)
            return await ok_call_tool(self, name, args)

        monkeypatch.setattr(_OkSession, "call_tool", counting_call_tool)
        await TestOwnerTaskLifecycle._lazy_started_owner(adapter)
        session = adapter._session
        assert session is not None
        assert searches == ["mem_search"]
        record["init_gate"] = gate = asyncio.Event()
        adapter._mark_dirty(session, adapter._generation)
        search = asyncio.create_task(adapter.search("q"))
        for _ in range(100):
            if record["enters"] == 2:
                break
            await asyncio.sleep(0)
        assert record["enters"] == 2
        stopper = asyncio.create_task(adapter.stop())
        await asyncio.sleep(0)
        gate.set()
        _, _, outcome = await asyncio.wait_for(search, timeout=1.0)
        await asyncio.wait_for(stopper, timeout=self.bound)
        assert outcome == "no_session"
        assert searches == ["mem_search"], "no search reached the reconnect's session"

    @pytest.mark.asyncio
    async def test_a_fresh_caller_after_stop_does_not_wait_on_the_start_lock(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await adapter.stop()
        async with adapter._start_lock:  # held, as by a start stuck behind the owner
            _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=0.5)
        assert outcome == "no_session"

    @pytest.mark.asyncio
    async def test_a_close_that_fails_after_stop_returned_still_ends_the_owner(self, monkeypatch):
        """The queued close is terminal: an exit that absorbs ``stop()``'s
        cancel and later raises must still end the owner, which would
        otherwise wait on an empty queue for good."""
        record: dict = {}
        release = asyncio.Event()
        adapter = self._adapter(monkeypatch, record)
        _install_stubborn_exit(monkeypatch, record, release, raise_after=RuntimeError("late"))
        owner = await TestOwnerTaskLifecycle._lazy_started_owner(adapter)
        timer = self._release_later(release)
        try:
            elapsed = await self._timed(adapter.stop())
            assert elapsed < self.bound, f"stop() took {elapsed:.2f}s"

            release.set()
            await asyncio.wait({owner}, timeout=1.0)
            assert owner.done(), "the owner must end after its close, failed or not"
        finally:
            timer.cancel()
            await self._finish(owner, release)


# ── Transport task group cancels the owner (#1136) ───────────────────────


@pytest.fixture
def resetting_ltm_url():
    """A streamable HTTP URL whose server accepts each connection and closes it.

    The SDK's request fails inside the transport's task group, which cancels
    the adapter's owner task; the failure itself surfaces only from the
    rollback (#1132). The listener stays bound for the whole test, so no other
    process can take the port.
    """
    import socket
    import threading

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.1)
    done = threading.Event()

    def serve() -> None:
        while not done.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    finally:
        done.set()
        thread.join(timeout=5)
        listener.close()


def _assert_transport_failure(exc: BaseException) -> None:
    from memtomem_stm.utils.redact import root_cause_exc

    root = root_cause_exc(exc)
    assert not isinstance(root, RuntimeError), f"generic owner error reached the caller: {exc!r}"
    assert isinstance(root, McpClientSearchAdapter._TRANSPORT_ERRORS), repr(exc)


class TestTransportCancelledStart:
    """Over streamable HTTP a failed start cancels the owner task. The caller
    must get the transport failure, not ``owner task stopped`` (#1136)."""

    @staticmethod
    def _adapter(url: str) -> McpClientSearchAdapter:
        return McpClientSearchAdapter(
            SurfacingConfig(ltm_mcp_transport="streamable_http", ltm_mcp_url=url)
        )

    async def test_start_raises_the_transport_failure(self, resetting_ltm_url):
        adapter = self._adapter(resetting_ltm_url)
        try:
            with pytest.raises(Exception) as excinfo:
                await adapter.start()
            _assert_transport_failure(excinfo.value)
            current = asyncio.current_task()
            assert current is not None and current.cancelling() == 0
        finally:
            await adapter.stop()

    async def test_reconnect_raises_the_transport_failure(self, resetting_ltm_url):
        from contextlib import AsyncExitStack

        adapter = self._adapter(resetting_ltm_url)
        # A published generation: ``_do_close`` clears the session only when
        # a stack exists, so the reconnect reaches ``_do_start``.
        adapter._session = MagicMock()
        adapter._stack = AsyncExitStack()
        adapter._generation = 1
        try:
            with pytest.raises(Exception) as excinfo:
                await adapter._reconnect(1)
            _assert_transport_failure(excinfo.value)
        finally:
            await adapter.stop()

    async def test_logs_name_the_transport_failure(self, resetting_ltm_url, caplog):
        adapter = self._adapter(resetting_ltm_url)
        try:
            with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
                await adapter.warm_up()
                assert await adapter._heal_if_needed() is False
        finally:
            await adapter.stop()
        messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        disabled = [m for m in messages if "surfacing disabled" in m]
        assert len(disabled) == 1
        assert not disabled[0].endswith(": RuntimeError"), disabled[0]
        recreated = [m for m in messages if "exited unexpectedly" in m]
        assert len(recreated) == 1
        assert "after a failed start (" in recreated[0]
        assert "(RuntimeError)" not in recreated[0]

    async def test_recovered_failure_does_not_label_a_later_exit(self, resetting_ltm_url, caplog):
        adapter = self._adapter(resetting_ltm_url)
        try:
            with pytest.raises(Exception):
                await adapter.start()

            with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
                owner = adapter._ensure_owner()
                assert not owner.done()
            [first] = [r.getMessage() for r in caplog.records]
            assert "after a failed start (" in first
            caplog.clear()

            # An unrelated outside cancellation of the idle replacement.
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            with caplog.at_level("WARNING", logger="memtomem_stm.surfacing.mcp_client"):
                adapter._ensure_owner()
            [second] = [r.getMessage() for r in caplog.records]
            assert second == "LTM adapter owner task exited unexpectedly — recreating"
        finally:
            await adapter.stop()

    async def test_stop_mid_start_keeps_reporting_the_stop(self, monkeypatch):
        from memtomem_stm.surfacing import mcp_client as mod

        entered = asyncio.Event()

        class FailingTeardown:
            async def __aenter__(self):
                return (MagicMock(), MagicMock())

            async def __aexit__(self, *_exc_info):
                raise RuntimeError("teardown failed")

        class ParkedSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc_info):
                return None

            async def initialize(self):
                entered.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(mod, "stdio_client", lambda _params: FailingTeardown())
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: ParkedSession())
        monkeypatch.setattr(McpClientSearchAdapter, "_STOP_TIMEOUT_SECONDS", 0.1)
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

        start = asyncio.create_task(adapter.start())
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.wait_for(adapter.stop(), timeout=5)

        # ``stop()`` cancelled the owner; its teardown failure is not the
        # start's failure, so the caller still hears that the owner stopped.
        with pytest.raises(RuntimeError, match="owner task stopped"):
            await asyncio.wait_for(start, timeout=5)
        assert adapter._cancelled_start_failure is None


# ── Background warm-up (#664 PR 2) ───────────────────────────────────────


class TestWarmUp:
    """``warm_up()`` pre-warms the LTM child from a host-owned background
    task, pre-paying the ~9s cold start so a surfacing call that arrives
    after it completes meets a warm session (#664). It is best-effort:
    failures are swallowed and never arm the lazy-start sticky flag, so
    ``_heal_if_needed`` keeps its one lazy retry on first real use.
    """

    def _adapter(self, monkeypatch, record: dict, gate: asyncio.Event | None = None):
        from memtomem_stm.surfacing import mcp_client as mod

        monkeypatch.setattr(mod, "stdio_client", lambda _params: _TrackingTransport(record, gate))
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: _OkSession(record))
        return McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

    @pytest.mark.asyncio
    async def test_warm_up_publishes_session_and_first_search_reuses_it(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)

        await adapter.warm_up()
        assert adapter._session is not None
        assert adapter._start_attempted is False, "warm_up must not arm the lazy-start gate"

        _, _, outcome = await adapter.search("q")
        assert outcome == "ok"
        assert record["enters"] == 1, "first search must reuse the warmed child"

        await adapter.stop()

    @pytest.mark.asyncio
    async def test_warm_up_failure_swallowed_and_lazy_retry_intact(self, monkeypatch):
        record: dict = {"init_raise_once": True}
        adapter = self._adapter(monkeypatch, record)

        await adapter.warm_up()  # must not raise
        assert adapter._session is None
        assert adapter._start_attempted is False, (
            "a failed warm-up must leave the lazy retry available"
        )

        # First real call performs the one lazy retry and succeeds.
        _, _, outcome = await adapter.search("q")
        assert outcome == "ok"
        assert record["enters"] == 2, "lazy retry must spawn a fresh transport"

        await adapter.stop()

    @pytest.mark.asyncio
    async def test_warming_property_during_inflight_start(self, monkeypatch):
        record: dict = {}
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate
        adapter = self._adapter(monkeypatch, record)
        assert adapter.warming is False, "fresh adapter is not warming"

        task = asyncio.create_task(adapter.warm_up())
        for _ in range(100):
            if adapter.warming:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("warming never became True while start was in flight")
        assert adapter._session is None

        init_gate.set()
        await asyncio.wait_for(task, timeout=1.0)
        assert adapter._session is not None
        assert adapter.warming is False, "published session ends the warming window"

        await adapter.stop()
        assert adapter.warming is False

    @pytest.mark.asyncio
    async def test_warm_up_cancel_abandons_inflight_start(self, monkeypatch):
        """Cancelling the host's warm-up task (shutdown, or just teardown
        racing a slow start) abandons the in-flight op per #664: the start
        finishes in the owner task and still publishes the session."""
        record: dict = {}
        init_gate = asyncio.Event()
        record["init_gate"] = init_gate
        adapter = self._adapter(monkeypatch, record)

        task = asyncio.create_task(adapter.warm_up())
        for _ in range(100):
            if adapter.warming:
                break
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        first_id = record["last_entered_id"]
        owner = adapter._owner_task
        assert owner is not None and not owner.done(), "cancel must not kill the owner"
        await asyncio.sleep(0.02)
        assert first_id not in record.get("exited_ids", []), (
            "cancelled warm-up must abandon the start, not roll it back"
        )

        init_gate.set()
        for _ in range(100):
            if adapter._session is not None:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("abandoned warm-up start never published the session")

        await adapter.stop()
        assert record["exited_ids"] == [first_id]


class TestCoreSurrogateScrub:
    """Core's replies reach us two ways, and only one is closed by escaping the
    text we receive (#761).

    A surrogate on the *wire* is decoded into ``TextContent.text`` by the SDK
    before we see it. But Core also returns JSON *inside* that text — the
    candidate object, the version block, the search results — and parsing that
    nested document decodes a ``\\ud800`` escape into a fresh code unit after
    any escaping we did on the text. So both the read and the parse are covered.
    """

    def test_result_text_escapes_a_wire_surrogate(self):
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

        result = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="a\ud800b")],
        )
        text = McpClientSearchAdapter._result_text(result)

        assert text == "a\\ud800b"
        text.encode("utf-8")  # the encode every consumer downstream performs

    def test_result_text_leaves_clean_content_identical(self):
        from memtomem_stm.surfacing.mcp_client import McpClientSearchAdapter

        result = SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text="서버 🚀"),
                SimpleNamespace(type="text", text="second"),
            ],
        )
        assert McpClientSearchAdapter._result_text(result) == "서버 🚀\nsecond"

    def test_nested_core_json_does_not_re_create_the_surrogate(self):
        """The half escaping the text cannot reach: the six ASCII characters
        ``\\ud800`` sit in Core's *nested* document as a legal JSON escape, so
        they survive any text-level escaping untouched and then decode."""
        from memtomem_stm.surfacing.mcp_client import _core_json_loads

        payload = _core_json_loads('{"review_hint": "run \\ud800 now"}')

        assert payload == {"review_hint": "run \\ud800 now"}
        json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def test_nested_core_json_is_unchanged_when_clean(self):
        from memtomem_stm.surfacing.mcp_client import _core_json_loads

        assert _core_json_loads('{"a": [1, "서버"], "b": null}') == {"a": [1, "서버"], "b": None}

    def test_malformed_nested_json_still_raises_for_its_caller(self):
        """Every call site distinguishes a decode error from an empty result,
        so the scrub must not swallow or re-type the exception."""
        from memtomem_stm.surfacing.mcp_client import _core_json_loads

        with pytest.raises(json.JSONDecodeError):
            _core_json_loads("not json")


# ── RRF bucket ceiling stamp (#1034) ─────────────────────────────────────


def _fusion_profile(*, rrf_k: int = 60, weights: tuple[float, float] = (1.0, 1.0)) -> dict:
    return {
        "schema_version": 1,
        "config_state": "ok",
        "search": {
            "rrf_k": rrf_k,
            "rrf_weights": list(weights),
            "bm25_candidates": 50,
            "dense_candidates": 50,
            "enable_bm25": True,
            "enable_dense": True,
            "effective_mode": "hybrid",
        },
    }


def _structured_reply(scale: str) -> MagicMock:
    return _result_with_text(
        json.dumps(
            {
                "score_scale": scale,
                "results": [
                    {"rank": 1, "score": 0.03, "source": "a.md", "chunk_id": "c1", "content": "a"},
                    {"rank": 2, "score": 0.02, "source": "b.md", "chunk_id": "c2", "content": "b"},
                ],
            }
        )
    )


class TestRrfCeilingStamp:
    """The adapter stamps each ``rrf`` result with ``sum(w)/(k+1)`` from the
    profile of the session that served the request, pinned at issue time like
    the parser (#874), so a reconnect mid-flight cannot re-label a reply."""

    @staticmethod
    def _adapter(profile: dict | None, call_tool) -> McpClientSearchAdapter:
        adapter = McpClientSearchAdapter(SurfacingConfig(result_format="structured"))
        adapter._parser = StructuredResultParser()
        adapter._runtime_profile = profile
        session = AsyncMock()
        session.call_tool = call_tool
        adapter._session = session
        return adapter

    @pytest.mark.asyncio
    async def test_rrf_results_carry_the_profile_ceiling(self):
        adapter = self._adapter(
            _fusion_profile(weights=(0.5, 0.5)), AsyncMock(return_value=_structured_reply("rrf"))
        )
        results, _, outcome = await adapter.search("q")
        assert outcome == "ok"
        assert [r.score_ceiling for r in results] == [pytest.approx(1 / 61)] * 2

    @pytest.mark.asyncio
    async def test_non_rrf_results_carry_no_ceiling(self):
        adapter = self._adapter(
            _fusion_profile(), AsyncMock(return_value=_structured_reply("bm25"))
        )
        results, _, _ = await adapter.search("q")
        assert [r.score_ceiling for r in results] == [None, None]

    @pytest.mark.asyncio
    async def test_invalid_profile_stamps_the_default(self):
        adapter = self._adapter(
            _fusion_profile(weights=(1.0, 0.0)), AsyncMock(return_value=_structured_reply("rrf"))
        )
        results, _, _ = await adapter.search("q")
        assert results[0].score_ceiling == pytest.approx(2 / 61)

    @pytest.mark.asyncio
    async def test_profile_swapped_mid_rpc_keeps_the_issuing_ceiling(self):
        adapter: McpClientSearchAdapter

        async def reply(*_args, **_kwargs):
            # A reconnect renegotiating against a different Core while this
            # request is in flight rewrites the profile before the reply lands.
            adapter._runtime_profile = _fusion_profile(rrf_k=10)
            return _structured_reply("rrf")

        adapter = self._adapter(_fusion_profile(), AsyncMock(side_effect=reply))
        results, _, _ = await adapter.search("q")
        assert results[0].score_ceiling == pytest.approx(2 / 61)

    @pytest.mark.asyncio
    async def test_retry_on_a_new_session_stamps_that_sessions_ceiling(self):
        adapter = self._adapter(
            _fusion_profile(),
            AsyncMock(side_effect=[ConnectionError("transient"), _structured_reply("rrf")]),
        )

        async def reconnect(*_args, **_kwargs):
            adapter._runtime_profile = _fusion_profile(rrf_k=10)

        adapter._reconnect = AsyncMock(side_effect=reconnect)  # type: ignore[method-assign]
        results, _, outcome = await adapter.search("q")
        adapter._reconnect.assert_awaited_once()
        assert outcome == "ok"
        assert results[0].score_ceiling == pytest.approx(2 / 11)

    @staticmethod
    def _compose_adapter(call_tool) -> McpClientSearchAdapter:
        from memtomem_stm.surfacing.mcp_client import LtmCapabilities

        adapter = TestRrfCeilingStamp._adapter(_fusion_profile(), call_tool)
        adapter._capabilities = LtmCapabilities(context_compose_schema=4)
        return adapter

    _COMPOSE_PAYLOAD = {
        "pinned": [{"content": "pinned block", "block_id": "pin-1"}],
        "retrieved": [{"id": "hit", "content": "matched", "source": "a.md", "score": 0.03}],
        "score_scale": "rrf",
    }

    @pytest.mark.asyncio
    async def test_compose_profile_swapped_mid_rpc_keeps_the_issuing_ceiling(self):
        adapter: McpClientSearchAdapter

        async def reply(*_args, **_kwargs):
            adapter._runtime_profile = _fusion_profile(rrf_k=10)
            return _result_with_text(json.dumps(self._COMPOSE_PAYLOAD))

        adapter = self._compose_adapter(AsyncMock(side_effect=reply))
        bundle = await adapter.context_compose("q")
        assert bundle is not None
        assert bundle.score_ceiling == pytest.approx(2 / 61)
        assert bundle.retrieved[0].score_ceiling == pytest.approx(2 / 61)

    @pytest.mark.asyncio
    async def test_compose_stamps_retrieved_and_envelope_from_the_serving_session(self):
        # Through the real ``_call_mem_do``: the first send fails, the reconnect
        # lands on a Core fusing at k=10, and the retry's reply must carry that
        # session's ceiling, not the first one's.
        adapter = self._compose_adapter(
            AsyncMock(
                side_effect=[
                    ConnectionError("transient"),
                    _result_with_text(json.dumps(self._COMPOSE_PAYLOAD)),
                ]
            )
        )

        async def reconnect(*_args, **_kwargs):
            adapter._runtime_profile = _fusion_profile(rrf_k=10)

        adapter._reconnect = AsyncMock(side_effect=reconnect)  # type: ignore[method-assign]
        bundle = await adapter.context_compose("q")
        adapter._reconnect.assert_awaited_once()
        assert bundle is not None
        assert bundle.score_ceiling == pytest.approx(2 / 11)
        assert bundle.retrieved[0].score_ceiling == pytest.approx(2 / 11)
        assert bundle.pinned[0].score_ceiling is None


class TestOwnerCancelledBeforeFirstStep:
    """#1720: an owner cancelled before its first step never runs its
    ``finally``, so its drain never runs. A request queued for it must still be
    failed — with or without a later ``stop()`` or submit — and a replacement
    owner must not inherit it."""

    _STOPPED = r"^LTM adapter owner task stopped$"

    def _adapter(self, monkeypatch, record: dict) -> McpClientSearchAdapter:
        from memtomem_stm.surfacing import mcp_client as mod

        monkeypatch.setattr(mod, "stdio_client", lambda _params: _TrackingTransport(record))
        monkeypatch.setattr(mod, "ClientSession", lambda *_a, **_k: _OkSession(record))
        return McpClientSearchAdapter(SurfacingConfig(result_format="compact"))

    @staticmethod
    def _cancel_owner_on_first_enqueue(adapter: McpClientSearchAdapter) -> list:
        """Cancel the owner right after the first request is queued for it.

        ``_submit`` creates the owner and queues in one synchronous step, so the
        owner has not run yet: the cancel lands before its first step."""
        queued: list = []
        put = adapter._requests.put_nowait

        def spy(req):
            queued.append(req)
            put(req)
            if len(queued) == 1:
                owner = adapter._owner_task
                assert owner is not None and not owner.done()
                owner.cancel()

        adapter._requests.put_nowait = spy  # type: ignore[method-assign]
        return queued

    @staticmethod
    async def _collect(*tasks: asyncio.Task) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)
        for task in tasks:
            if task.done() and not task.cancelled():
                task.exception()

    async def _stranded_start(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        queued = self._cancel_owner_on_first_enqueue(adapter)
        caller = asyncio.create_task(adapter.start())
        await asyncio.sleep(0)  # caller runs: owner created, start queued, owner cancelled
        owner = adapter._owner_task
        assert owner is not None
        assert [req.op for req in queued] == ["start"]
        return adapter, record, queued, owner, caller

    @pytest.mark.asyncio
    async def test_the_waiting_caller_fails_after_stop(self, monkeypatch):
        adapter, record, _, owner, caller = await self._stranded_start(monkeypatch)
        try:
            await asyncio.wait({owner}, timeout=1.0)
            assert owner.cancelled()
            await asyncio.wait_for(adapter.stop(), timeout=5.0)
            with pytest.raises(RuntimeError, match=self._STOPPED):
                await asyncio.wait_for(caller, timeout=1.0)
            assert adapter._requests.empty()
            assert "enters" not in record, "the stranded start never ran"
        finally:
            await self._collect(caller)

    @pytest.mark.asyncio
    async def test_the_waiting_caller_fails_without_stop_or_another_submit(self, monkeypatch):
        """Only the owner's done callback can resolve this one."""
        adapter, record, _, owner, caller = await self._stranded_start(monkeypatch)
        try:
            with pytest.raises(RuntimeError, match=self._STOPPED):
                await asyncio.wait_for(caller, timeout=1.0)
            assert owner.cancelled()
            assert adapter._requests.empty()
            assert "enters" not in record
        finally:
            await self._collect(caller)
            await adapter.stop()

    @pytest.mark.asyncio
    async def test_stop_before_the_cancelled_owner_finishes(self, monkeypatch):
        """``stop()`` finds the cancelled owner not yet finished and queues its
        close behind the stranded start: both settle and the queue empties."""
        adapter, record, queued, owner, caller = await self._stranded_start(monkeypatch)
        try:
            assert not owner.done(), "the cancel has not been delivered yet"
            await asyncio.wait_for(adapter.stop(), timeout=5.0)
            assert owner.cancelled()
            assert [req.op for req in queued] == ["start", "close"]
            assert all(req.fut.done() for req in queued)
            with pytest.raises(RuntimeError, match=self._STOPPED):
                await asyncio.wait_for(caller, timeout=1.0)
            assert adapter._requests.empty()
            assert "enters" not in record
        finally:
            await self._collect(caller)

    @pytest.mark.asyncio
    async def test_a_replacement_owner_does_not_inherit_the_stranded_request(self, monkeypatch):
        """A submit that replaces the dead owner before its done callback has
        run: the old request fails, and only the new one is served."""
        adapter, record, queued, owner, caller = await self._stranded_start(monkeypatch)
        try:
            await asyncio.sleep(0)  # the owner's cancelled step; its callback is now scheduled
            [stranded] = queued
            assert owner.done(), "the cancelled owner has finished"
            assert not stranded.fut.done(), "its done callback has not run yet"

            async with asyncio.timeout(2.0):
                await adapter._submit("start")  # inline: replaces the owner first
            assert adapter._owner_task is not owner
            assert [req.op for req in queued] == ["start", "start"]
            assert record.get("enters") == 1, "only the new start ran"
            with pytest.raises(RuntimeError, match=self._STOPPED):
                await asyncio.wait_for(caller, timeout=1.0)
        finally:
            await self._collect(caller)
            await adapter.stop()

    @pytest.mark.asyncio
    async def test_a_search_on_a_stranded_reconnect_flight_degrades_after_stop(self, monkeypatch):
        """``stop()`` runs while the dead owner's reconnect request is still
        pending; the search on that flight is answered within the bound."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        queued = self._cancel_owner_on_first_enqueue(adapter)
        adapter._dirty_generation = adapter._generation
        search = asyncio.create_task(adapter.search("q"))
        flights: list[asyncio.Task] = []
        try:
            for _ in range(100):
                if queued:
                    break
                await asyncio.sleep(0)
            [stranded] = queued
            assert stranded.op == "reconnect"
            flights = list(adapter._reconnect_flights.values())
            owner = adapter._owner_task
            assert owner is not None
            await asyncio.sleep(0)  # the owner's cancelled step; its callback is now scheduled
            assert owner.done() and not stranded.fut.done()
            await asyncio.wait_for(adapter.stop(), timeout=5.0)
            _, _, outcome = await asyncio.wait_for(search, timeout=2.0)
            assert outcome == "no_session"
            assert "enters" not in record
        finally:
            await self._collect(search, *flights)
            await adapter.stop()

    @pytest.mark.asyncio
    async def test_an_unserved_lazy_start_is_not_spent(self, monkeypatch):
        """The first search's lazy start is failed unserved; the next search
        still gets a start of its own and connects."""
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        queued = self._cancel_owner_on_first_enqueue(adapter)
        try:
            _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=2.0)
            assert outcome == "no_session"
            assert [req.op for req in queued] == ["start"]
            assert "enters" not in record

            _, _, outcome = await asyncio.wait_for(adapter.search("q"), timeout=2.0)
            assert outcome == "ok"
            assert record.get("enters") == 1
        finally:
            await adapter.stop()

    @pytest.mark.asyncio
    async def test_control_a_served_close_leaves_nothing_queued(self, monkeypatch):
        record: dict = {}
        adapter = self._adapter(monkeypatch, record)
        await asyncio.wait_for(adapter.start(), timeout=2.0)
        owner = adapter._owner_task
        assert owner is not None
        await asyncio.wait_for(adapter.stop(), timeout=5.0)
        assert owner.done() and not owner.cancelled()
        assert adapter._requests.empty()
        assert record["exited_ids"] == [1]

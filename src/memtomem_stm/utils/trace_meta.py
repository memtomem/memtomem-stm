"""Where STM's trace id travels on an outgoing ``tools/call``.

The id goes in the request's ``_meta``, the protocol's place for out-of-band
data, under a key in STM's own reverse-DNS prefix. It never goes in the tool's
arguments: those are the tool's input, and an upstream that validates them
strictly (FastMCP 2.x, by default) rejects any key its ``inputSchema`` does not
declare — which made every call to such an upstream fail (#1813).

The id is STM's application correlation id, not a W3C trace context, so it is
not sent as ``traceparent``.
"""

from __future__ import annotations

from typing import cast

from mcp.types import RequestParamsMeta

TRACE_META_KEY = "com.memtomem/trace_id"


def trace_request_meta(trace_id: str | None) -> RequestParamsMeta | None:
    """The ``_meta`` to send with a call carrying ``trace_id``, or ``None``."""
    if trace_id is None:
        return None
    # ``RequestParamsMeta`` declares only ``progress_token``; ``_meta`` is open to
    # any validly prefixed key.
    return cast(RequestParamsMeta, {TRACE_META_KEY: trace_id})

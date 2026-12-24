"""Read every page of an upstream's ``tools/list``."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, NamedTuple

from mcp import types as mcp_types
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

logger = logging.getLogger(__name__)

# Bounds on what follows the first page. Without them a server that never ends
# its listing, or stalls inside it, would hold a connect until its deadline fails
# it, and a refresh, which has no deadline, forever.
MAX_TOOL_PAGES = 100
LATER_PAGES_SECONDS = 10.0


class ToolListing(NamedTuple):
    tools: list[Any]
    #: False when the read stopped early, so a tool that is absent from
    #: ``tools`` may still exist upstream.
    complete: bool


async def list_all_tools(
    session: Any, *, server: str, deadline: float | None = None
) -> ToolListing:
    """Read every ``tools/list`` page, in listing order.

    Only the first page is required. A later page that is answered with an error
    or does not parse, a cursor the server already gave, and the two bounds above
    each end the read with the tools gathered so far and one warning: such a
    server has a usable first page, and failing here would take all of it
    offline. ``CONNECTION_CLOSED`` (also when the server sends that code itself),
    other transport errors and a cancellation still propagate.

    *deadline* is the caller's own, in event-loop time. Later pages get at most
    half of what is left of it, so that it does not expire while they are read.

    A later tool equal to one already listed is a replayed page and is dropped.
    One that differs under the same name is kept: the eligibility filter
    withholds an ambiguous name, and can only do so if it sees both.
    The warning carries no server-supplied text. *server* is the caller's label.
    """
    result = await session.list_tools()
    tools = list(result.tools)
    by_name: dict[Any, list[Any]] = {}
    for tool in tools:
        by_name.setdefault(getattr(tool, "name", None), []).append(tool)
    seen: set[str] = set()
    pages = 1
    reason = ""
    seconds = LATER_PAGES_SECONDS
    if deadline is not None:
        seconds = min(seconds, max(0.0, deadline - asyncio.get_running_loop().time()) / 2)
    try:
        async with asyncio.timeout(seconds) as budget:
            while True:
                cursor = getattr(result, "next_cursor", None)
                # Read an empty cursor as the end: sent back, it would ask such a
                # server for its first page again.
                if not isinstance(cursor, str) or not cursor:
                    return ToolListing(tools, True)
                if cursor in seen:
                    reason = "the server repeated a cursor"
                    break
                if pages >= MAX_TOOL_PAGES:
                    reason = f"the listing did not end within {MAX_TOOL_PAGES} pages"
                    break
                seen.add(cursor)
                result = await session.list_tools(
                    params=mcp_types.PaginatedRequestParams(cursor=cursor)
                )
                pages += 1
                for tool in result.tools:
                    same_name = by_name.setdefault(getattr(tool, "name", None), [])
                    if tool not in same_name:
                        same_name.append(tool)
                        tools.append(tool)
    except TimeoutError:
        if not budget.expired():
            raise
        reason = f"the pages after the first took over {seconds:.3g} s"
    except (MCPError, ValidationError) as exc:
        # The SDK reports a closed connection as an ``MCPError`` too.
        if isinstance(exc, MCPError) and exc.code == mcp_types.CONNECTION_CLOSED:
            raise
        reason = f"page {pages + 1} failed ({type(exc).__name__})"
    logger.warning(
        "Tool listing of '%s' is incomplete: %s; using the %d tool(s) read so far",
        server,
        reason,
        len(tools),
    )
    return ToolListing(tools, False)

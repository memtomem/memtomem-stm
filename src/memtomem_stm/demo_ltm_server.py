"""Bundled stand-in for an LTM server, for the ``mms try`` memory demo only.

It answers ``mem_search`` with one fixed memory whatever the query, so it
shows where STM puts a memory, not how one is found. A real setup points
surfacing at a memtomem server.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("memtomem-stm-demo-ltm")

DEMO_MEMORY = (
    "Earlier decision: cache TTLs above one hour served stale issue data in the "
    "March incident, so one hour is the ceiling."
)


@mcp.tool(structured_output=False)
def mem_search(query: str, top_k: int | None = None) -> str:
    """Return the bundled example memory in the core's compact search format."""
    return f"Found 1 results:\n\n[1] 0.03 | demo/cache-rollout.md > Memory\n{DEMO_MEMORY}\n"


if __name__ == "__main__":
    mcp.run(transport="stdio")

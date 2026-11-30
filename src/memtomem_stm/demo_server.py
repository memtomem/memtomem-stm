"""Bundled deterministic read-only MCP server for the first-success demo."""

from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

mcp = MCPServer("memtomem-stm-demo")


@mcp.tool(
    annotations=ToolAnnotations(
        title="Demo project search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def demo_search(topic: str = "windows") -> str:
    """Return a deterministic sample result without network or file access."""
    rows = {
        "windows": "Windows 11: use PowerShell and an absolute Python registration.",
        "cache": "Balanced freshness reuses verified read-only results for one hour.",
        "privacy": "Mutating or unverified tools are excluded from the strict cache.",
    }
    key = topic.strip().lower()
    return rows.get(key, f"Demo result for '{topic}': the STM gateway call succeeded.")


ISSUE_DECISION = "Ship the SQLite cache with a one-hour TTL."
ISSUE_REASON = "The replay returned identical results on all 120 read-only requests."


@mcp.tool(structured_output=False, annotations=ToolAnnotations(read_only_hint=True))
def demo_issue_thread() -> str:
    """Read the bundled issue thread on cache rollout."""
    comments = {}
    for phase in ("Triage", "Reproduction", "Design", "Review", "Rollout"):
        comments[phase] = "\n".join(
            f"{phase} update {index}: the team compared cold and warm reads, "
            "recorded upstream calls, and attached the trace to the issue."
            for index in range(1, 17)
        )
    comments["Final decision"] = (
        "The maintainer reviewed the latency measurements, replay logs, and freshness "
        "requirements from the earlier discussion before recording the outcome below.\n"
        f"{ISSUE_DECISION} {ISSUE_REASON}"
    )
    return json.dumps(comments, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")

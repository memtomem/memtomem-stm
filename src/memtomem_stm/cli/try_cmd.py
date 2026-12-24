"""Run a reproducible, local comparison using three real MCP sessions.

One reads the bundled issue thread directly, one reads it through STM with
surfacing off, and one reads it through STM with surfacing on against a
bundled stand-in for the LTM server.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp import ClientSession

import click

from memtomem_stm.cli._defaults import DEMO_QUESTION, DEMO_TOOL_OVERRIDES


@asynccontextmanager
async def _session(
    module: str, directory: Path, env: dict[str, str]
) -> AsyncIterator[ClientSession]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from memtomem_stm.utils.exec_env import safe_module_argv

    command, *args = safe_module_argv(module)
    params = StdioServerParameters(command=command, args=args, cwd=directory, env=env)
    with open(os.devnull, "w") as errlog:
        async with stdio_client(params, errlog=errlog) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                yield client


async def _compare(directory: Path) -> tuple[int, int, list[str], int]:
    from mcp.types import TextContent

    from memtomem_stm.demo_server import ISSUE_DECISION, ISSUE_REASON
    from memtomem_stm.utils.exec_env import safe_module_argv

    async def read(client: ClientSession, name: str, args: dict) -> str:
        result = await client.call_tool(name, args)
        if (
            result.is_error
            or len(result.content) != 1
            or not isinstance(result.content[0], TextContent)
        ):
            raise ValueError(f"{name} did not return the expected text response")
        return result.content[0].text

    demo = "memtomem_stm.demo_server"
    command, *args = safe_module_argv(demo)
    config = directory / "stm_proxy.json"
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {
                    "issue": {
                        "command": command,
                        "args": args,
                        "prefix": "issue",
                        "compression": "auto",
                        "tool_overrides": DEMO_TOOL_OVERRIDES,
                        "cache": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    # stdio_client inherits only the SDK's system allowlist. Keep child state
    # (including SQLite and the local key) under the temporary user profile.
    env = {
        "HOME": str(directory),
        "USERPROFILE": str(directory),
        "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(config),
        "MEMTOMEM_STM_SURFACING__ENABLED": "false",
    }
    async with _session(demo, directory, env) as client:
        original = await read(client, "demo_issue_thread", {})
    async with _session("memtomem_stm", directory, env) as client:
        first = await read(client, "issue__demo_issue_thread", {})
        pages = [first]
        evidence = [ISSUE_DECISION, ISSUE_REASON]
        if not all(sentence in first for sentence in evidence):
            toc = json.loads(first)
            sections = [
                entry["key"] for entry in toc["entries"] if entry["key"] == "Final decision"
            ]
            if not sections:
                raise ValueError("the response did not expose the final decision section")
            pages.append(
                await read(
                    client,
                    "stm_proxy_select_chunks",
                    {"key": toc["selection_key"], "sections": sections},
                )
            )
        if not all(
            sentence in original and any(sentence in page for page in pages)
            for sentence in evidence
        ):
            raise ValueError("the retrieved text did not contain the decision and its evidence")
    return len(original), sum(map(len, pages)), evidence, len(pages) - 1


_SURFACED_OPEN = "<surfaced-memories>"
_SURFACED_CLOSE = "</surfaced-memories>"
# The surfacing window of the memory session: one LTM operation, including
# whatever is left of the stand-in's start (STM begins that at its own
# startup). The three sessions share the command's 30 seconds.
_MEMORY_TIMEOUT_SECONDS = 10.0


def _demo_ltm_argv() -> list[str]:
    from memtomem_stm.utils.exec_env import safe_module_argv

    return safe_module_argv("memtomem_stm.demo_ltm_server")


def _block_holds(text: str, memory: str) -> bool:
    """Whether ``memory`` is inside the block the last opening tag of ``text``
    starts, and that block is closed."""
    start = text.rfind(_SURFACED_OPEN)
    if start == -1:
        return False
    end = text.find(_SURFACED_CLOSE, start)
    return end != -1 and memory in text[start:end]


def _carries(result: Any, memory: str) -> bool:
    """Whether a tool result is a success with ``memory`` in a surfaced block."""
    from mcp.types import TextContent

    return not result.is_error and any(
        isinstance(block, TextContent) and _block_holds(block.text, memory)
        for block in result.content
    )


def _memory_env(directory: Path) -> dict[str, str]:
    """Environment of the memory session.

    The surfacing settings belong to this session alone. They fix the window,
    the query-token floor (the tool takes no arguments, so its query is the
    three words of its name) and the response-size floor at the values the
    demo needs, and skip the working-memory lookup the stand-in does not
    serve. Every other surfacing setting is the default.
    """
    command, *args = _demo_ltm_argv()
    return {
        "HOME": str(directory),
        "USERPROFILE": str(directory),
        "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(directory / "stm_proxy.json"),
        "MEMTOMEM_STM_SURFACING__ENABLED": "true",
        "MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND": command,
        "MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS": json.dumps(args),
        "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS": str(_MEMORY_TIMEOUT_SECONDS),
        "MEMTOMEM_STM_SURFACING__INCLUDE_SESSION_CONTEXT": "false",
        "MEMTOMEM_STM_SURFACING__MIN_QUERY_TOKENS": "3",
        "MEMTOMEM_STM_SURFACING__MIN_RESPONSE_CHARS": "5000",
    }


async def _memory(directory: Path) -> str:
    """Read the issue through STM with surfacing on; return the memory it added.

    Uses the proxy config :func:`_compare` wrote.
    """
    from memtomem_stm.demo_ltm_server import DEMO_MEMORY

    async with _session("memtomem_stm", directory, _memory_env(directory)) as client:
        result = await client.call_tool("issue__demo_issue_thread", {})
    if not _carries(result, DEMO_MEMORY):
        raise ValueError("the response did not carry the bundled example memory")
    return DEMO_MEMORY


@click.command("try")
def try_command() -> None:
    """Compare original and compressed responses on a local issue thread, then show an added memory."""

    async def run(directory: Path) -> tuple[int, int, list[str], int, str]:
        async with asyncio.timeout(30):
            return (*await _compare(directory), await _memory(directory))

    try:
        with tempfile.TemporaryDirectory(prefix="mms-try-") as tmp:
            original, delivered, evidence, followups, memory = asyncio.run(run(Path(tmp)))
    except Exception as exc:
        from memtomem_stm.utils.redact import exception_summary

        raise click.ClickException(f"Local comparison failed ({exception_summary(exc)}).") from exc
    from memtomem_stm.proxy.config import ProxyConfig, UpstreamServerConfig

    trial = DEMO_TOOL_OVERRIDES["demo_issue_thread"]
    default_strategy = UpstreamServerConfig.model_fields["compression"].default.value
    default_budget = ProxyConfig.model_fields["default_max_result_chars"].default
    click.echo(DEMO_QUESTION)
    click.echo(
        f"Trial settings: {trial['compression']} compression with a configured budget of "
        f"{trial['max_result_chars']:,} characters"
    )
    click.echo(f"Direct MCP: {original:,} text characters")
    click.echo(f"STM: {delivered:,} text characters including follow-up responses")
    click.echo(f"Follow-up calls: {followups}")
    click.echo(" ".join(evidence))
    click.echo("In a separate run, STM added this bundled example memory to the issue response:")
    click.echo(memory)
    click.echo("New setup? See this in your client: mms init --demo --client auto")
    click.echo("Try your own MCP: mms add --import")
    click.echo(
        f"Defaults for a server you add: {default_strategy} compression with a configured "
        f"budget of {default_budget:,} characters, unless your config sets another."
    )

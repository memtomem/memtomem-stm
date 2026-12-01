"""Run a reproducible, local comparison using two real MCP sessions."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcp import ClientSession

import click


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
                        "compression": "selective",
                        "max_result_chars": 2000,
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


@click.command("try")
def try_command() -> None:
    """Compare original and compressed responses on a local issue thread."""

    async def run(directory: Path) -> tuple[int, int, list[str], int]:
        async with asyncio.timeout(30):
            return await _compare(directory)

    try:
        with tempfile.TemporaryDirectory(prefix="mms-try-") as tmp:
            original, delivered, evidence, followups = asyncio.run(run(Path(tmp)))
    except Exception as exc:
        from memtomem_stm.utils.redact import exception_summary

        raise click.ClickException(f"Local comparison failed ({exception_summary(exc)}).") from exc
    click.echo("What was the final decision, and what evidence supported it?")
    click.echo(f"Direct MCP: {original:,} text characters")
    click.echo(f"STM: {delivered:,} text characters including follow-up responses")
    click.echo(f"Follow-up calls: {followups}")
    click.echo(" ".join(evidence))
    click.echo("Try your own MCP: mms add --import")

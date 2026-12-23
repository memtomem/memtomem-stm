"""An LTM stand-in for the ``mms try`` tests: it can start late and return nothing.

Run as a script by the STM under test. It listens on a loopback port for as
long as it lives, so a test can tell on any platform whether the process is
still there, and appends to ``--log``: ``port=<port>`` when it starts,
``ready`` when its delay is over, ``mem_search`` each time the tool is called.
The port is logged before the MCP SDK is imported, so that a process ended
early has still left its mark.
"""

from __future__ import annotations

import argparse
import socket
import threading
import time

parser = argparse.ArgumentParser()
parser.add_argument("--log", required=True)
parser.add_argument("--delay", type=float, default=0.0)
parser.add_argument("--empty", action="store_true")
options = parser.parse_args()


def _note(line: str) -> None:
    with open(options.log, "a", encoding="utf-8") as log:
        log.write(line + "\n")


alive = socket.socket()
alive.bind(("127.0.0.1", 0))
alive.listen()


def _drain() -> None:
    while True:
        alive.accept()[0].close()


threading.Thread(target=_drain, daemon=True).start()
_note(f"port={alive.getsockname()[1]}")

from mcp.server.mcpserver import MCPServer  # noqa: E402

from memtomem_stm.demo_ltm_server import DEMO_MEMORY  # noqa: E402

mcp = MCPServer("try-ltm-fixture")


@mcp.tool(structured_output=False)
def mem_search(query: str, top_k: int | None = None) -> str:
    _note("mem_search")
    if options.empty:
        return "No results found."
    return f"Found 1 results:\n\n[1] 0.03 | demo/cache-rollout.md > Memory\n{DEMO_MEMORY}\n"


if __name__ == "__main__":
    time.sleep(options.delay)
    _note("ready")
    mcp.run(transport="stdio")

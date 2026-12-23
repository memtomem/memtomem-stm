"""What an upstream writes to stderr while ``health``/``doctor`` probe it."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memtomem_stm.cli import proxy as proxy_mod

SECRET = "tok-9f3b7a"

WORKING = """
import sys
from mcp.server.mcpserver import MCPServer
sys.stderr.write("BANNER server ready\\n"); sys.stderr.flush()
server = MCPServer("demo")
@server.tool()
def ping() -> str:
    return "pong"
server.run()
"""

FAILING = """
import os, sys
for i in range(30):
    sys.stderr.write(f"line {i}\\n")
sys.stderr.write("bad token " + os.environ["API_TOKEN"] + "\\n")
sys.stderr.write("\\x1b[31mnpm error 404\\x1b[0m\\n")
sys.exit(3)
"""


def _run(tmp_path: Path, script: str, *argv: str) -> tuple[str, str]:
    """Run the CLI as its own process: the SDK binds the stderr it hands a child
    when it is imported, so an in-process run would not show what a user sees."""
    server = tmp_path / "server.py"
    server.write_text(script, encoding="utf-8")
    config = tmp_path / "stm_proxy.json"
    config.write_text(
        json.dumps(
            {
                "upstream_servers": {
                    "up": {
                        "prefix": "up",
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": [str(server)],
                        "env": {"API_TOKEN": SECRET},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "MEMTOMEM_STM_SURFACING__ENABLED": "false",
        "MEMTOMEM_STM_DATA_DIR": str(tmp_path / "data"),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "MMS_NO_HOST_PROBE": "1",  # doctor would run an installed claude and codex
    }
    done = subprocess.run(
        [sys.executable, "-P", "-m", "memtomem_stm", *argv]
        + ["--config", str(config), "--timeout", "30"],
        capture_output=True,
        encoding="utf-8",
        env=env,
        cwd=tmp_path,
        timeout=120,
    )
    return done.stdout, done.stderr


@pytest.mark.parametrize("command", ["health", "doctor"])
def test_a_working_upstream_adds_nothing_to_the_report(tmp_path, command):
    out, err = _run(tmp_path, WORKING, command)

    assert "1 tool" in out  # positive control: the server was started and answered
    assert "BANNER" not in out + err


@pytest.mark.parametrize("extra", [[], ["--json"]], ids=["text", "json"])
def test_a_failed_upstream_shows_the_end_of_its_stderr(tmp_path, extra):
    out, err = _run(tmp_path, FAILING, "health", *extra)

    lines = [line for line in err.splitlines() if line.startswith("[up] ")]
    assert len(lines) == 20
    assert lines[0] == "[up] line 12"
    assert "npm error 404" in lines[-1]
    assert "\x1b" not in err
    assert SECRET not in out + err
    assert lines[-2].startswith("[up] bad token ")
    assert "[up]" not in out
    if extra:
        assert json.loads(out)["servers"]["up"]["connected"] is False


def _tail(data: bytes, **env: str) -> tuple[str, ...]:
    return proxy_mod._probe_stderr_tail(io.BytesIO(data), {"env": env})


def test_the_tail_is_cut_only_after_it_is_scrubbed():
    lines, width = proxy_mod._PROBE_STDERR_LINES, proxy_mod._PROBE_STDERR_LINE_CHARS
    key = "BEGIN KEY\nprivate-half"
    # The cut to the last lines falls inside the two-line secret.
    text = f"{key}\n" + "after\n" * (lines - 1)
    assert not any("private-half" in line for line in _tail(text.encode(), KEY=key))
    assert any("private-half" in line for line in _tail(text.encode()))  # positive control

    # So does the cut to the line width.
    long = "x" * (width - 6) + "tok-9f3b7a"
    assert "tok-" not in _tail(long.encode(), T="tok-9f3b7a")[0]
    assert len(_tail(b"y" * (width + 9))[0]) == width


def test_blank_and_oversized_stderr():
    limit = proxy_mod._PROBE_STDERR_MAX_BYTES

    assert _tail(b"") == _tail(b"\n" * 99) == ()
    assert _tail(b"\n" * (limit - 5) + b"last\n") == ("last",)
    assert _tail(b"x" * (limit + 1)) == (f"(more than {limit} bytes on stderr; not shown)",)


@pytest.mark.parametrize("code", [0, 1], ids=["success", "failure"])
def test_a_json_setup_command_prints_the_tail_once_either_way(monkeypatch, tmp_path, capsys, code):
    async def failed(cfg, timeout):
        return proxy_mod.StagedProbeResult(
            stage=proxy_mod.ProbeStage.CONFIGURED, error="gone", stderr_tail=("npm error 404",)
        )

    monkeypatch.setattr(proxy_mod, "_probe_one", failed)

    @proxy_mod._setup_json_result("init")
    def setup(config_path: str) -> None:
        proxy_mod.asyncio.run(proxy_mod._probe_servers({"up": {}}, 1))
        if code:
            sys.exit(code)

    try:
        setup(config_path=str(tmp_path / "stm_proxy.json"), as_json=True)
    except SystemExit as exc:
        assert exc.code == code

    out, err = capsys.readouterr()
    assert json.loads(out)["ok"] is (code == 0)
    assert err.count("[up] npm error 404") == 1

    # Nothing is held back for the next command in the same process.
    proxy_mod.asyncio.run(proxy_mod._probe_servers({"up": {}}, 1))
    assert capsys.readouterr().err == "[up] npm error 404\n"

"""First-run contracts across the real MCP transport and the user-facing CLI."""

import json
import re
import socket
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from helpers import set_home
from memtomem_stm.cli.proxy import cli
from memtomem_stm.cli import try_cmd
from memtomem_stm.cli.try_cmd import _block_holds, _carries, _compare, _session
from memtomem_stm.demo_ltm_server import DEMO_MEMORY
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.proxy.progressive_reads_store import ProgressiveReadsStore

ROOT = Path(__file__).resolve().parents[2]


def test_try_matches_readme_and_isolates_user_state(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    config = tmp_path / "live.json"
    config.write_text("leave this alone", encoding="utf-8")
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(config))
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "false")
    result = CliRunner().invoke(cli, ["try"])
    assert result.exit_code == 0, result.output
    excerpt = (
        (ROOT / "README.md").read_text(encoding="utf-8").split("## Try a long MCP response")[1]
    )
    sample = excerpt.split("```text\n", 1)[1].split("\n```", 1)[0]
    assert sample in result.output
    assert config.read_text(encoding="utf-8") == "leave this alone"
    assert list(tmp_path.iterdir()) == [config]


_FIXTURE = Path(__file__).with_name("_try_ltm_fixture.py")
_BLOCK = (
    f"<surfaced-memories>\n## Relevant Memories\n- **demo.md**: {DEMO_MEMORY}\n</surfaced-memories>"
)


def _listening(port: int) -> bool:
    """False only on a refused connection; any other outcome is not evidence
    that the process is gone. The timeout is long because Windows retries a
    refused loopback connect for about two seconds before reporting it."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    except ConnectionRefusedError:
        return False
    except OSError:
        return True
    return True


def _try_with_ltm(tmp_path, monkeypatch, *fixture_args: str):
    """Run ``mms try`` with the LTM stand-in replaced by the test fixture.

    Returns the result and the fixture's log, once every fixture process the
    run started has gone (within twenty seconds): each one listens on a port for as long as it lives.
    """
    home, log = tmp_path / "home", tmp_path / "ltm.log"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "false")
    monkeypatch.setattr(
        try_cmd,
        "_demo_ltm_argv",
        lambda: [sys.executable, "-P", str(_FIXTURE), "--log", str(log), *fixture_args],
    )
    result = CliRunner().invoke(cli, ["try"])
    lines = log.read_text(encoding="utf-8").splitlines()
    ports = [int(line.removeprefix("port=")) for line in lines if line.startswith("port=")]
    assert ports  # the fixture did start, so there is a process to account for
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and any(_listening(port) for port in ports):
        time.sleep(0.1)
    assert not any(_listening(port) for port in ports)
    assert list(home.iterdir()) == []
    return result, log.read_text(encoding="utf-8").splitlines()


# Written out with their numbers. The command builds both lines from the shared
# trial settings and the config models' defaults, so a change to either one has
# to be made here as well.
_SETTINGS_LINE = (
    "Trial settings: selective compression with a configured budget of 2,000 characters"
)
_DEFAULTS_LINE = (
    "Defaults for a server you add: auto compression with a configured budget of "
    "16,000 characters, unless your config sets another."
)


def test_try_prints_its_settings_the_memory_and_the_defaults(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli, ["try"])

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[:2] == [
        "What was the final decision, and what evidence supported it?",
        _SETTINGS_LINE,
    ]
    assert lines[-4:] == [
        "In a separate run, STM added this bundled example memory to the issue response:",
        DEMO_MEMORY,
        "Try your own MCP: mms add --import",
        _DEFAULTS_LINE,
    ]


def test_try_fails_when_the_ltm_returns_nothing(tmp_path, monkeypatch):
    """No memory is a failed demo, not a shorter one."""
    result, ltm = _try_with_ltm(tmp_path, monkeypatch, "--empty")

    assert "mem_search" in ltm  # the empty answer was asked for and given
    assert result.exit_code != 0
    assert result.stdout == ""
    assert "Local comparison failed (ValueError)" in result.stderr


def test_try_waits_for_an_ltm_that_starts_late(tmp_path, monkeypatch):
    result, ltm = _try_with_ltm(tmp_path, monkeypatch, "--delay", "1.5")

    assert result.exit_code == 0, result.output
    assert "mem_search" in ltm
    assert DEMO_MEMORY in result.stdout


def test_try_fails_when_the_ltm_outlasts_its_window(tmp_path, monkeypatch):
    """The fixture sleeps for a minute, so it can be gone inside the helper's
    twenty seconds only if the run ended it, and ``ready`` is never written. The
    failure is the missing memory (``ValueError``), which only the session's
    own window produces; the command's 30 seconds would end it as a
    ``TimeoutError``."""
    monkeypatch.setattr(try_cmd, "_MEMORY_TIMEOUT_SECONDS", 0.5)
    result, ltm = _try_with_ltm(tmp_path, monkeypatch, "--delay", "60")

    assert "ready" not in ltm and "mem_search" not in ltm
    assert result.exit_code != 0
    assert result.stdout == ""
    assert "Local comparison failed (ValueError)" in result.stderr


def test_the_memory_session_gets_its_own_surfacing_settings(tmp_path, monkeypatch):
    env = try_cmd._memory_env(tmp_path)

    assert env["MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS"] == "10.0"
    monkeypatch.setattr(try_cmd, "_MEMORY_TIMEOUT_SECONDS", 0.5)
    assert try_cmd._memory_env(tmp_path)["MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS"] == "0.5"
    assert env["MEMTOMEM_STM_SURFACING__INCLUDE_SESSION_CONTEXT"] == "false"
    assert env["MEMTOMEM_STM_SURFACING__MIN_QUERY_TOKENS"] == "3"
    assert env["MEMTOMEM_STM_SURFACING__MIN_RESPONSE_CHARS"] == "5000"
    assert json.loads(env["MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS"])[-1] == (
        "memtomem_stm.demo_ltm_server"
    )
    assert env["HOME"] == env["USERPROFILE"] == str(tmp_path)


async def test_the_direct_response_carries_no_memory(tmp_path):
    """The memory is STM's addition: the upstream's own text has neither the
    sentence nor a surfaced block."""
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    async with _session("memtomem_stm.demo_server", tmp_path, env) as client:
        reply = await client.call_tool("demo_issue_thread", {})

    text = reply.content[0].text
    assert DEMO_MEMORY not in text and "<surfaced-memories>" not in text
    assert not _carries(reply, DEMO_MEMORY)


@pytest.mark.parametrize(
    ("text", "held"),
    [
        (f"toc\n\n{_BLOCK}", True),
        (f"{DEMO_MEMORY}\n\n{_BLOCK.replace(DEMO_MEMORY, 'another memory')}", False),
        (f"toc\n\n{_BLOCK.removesuffix('</surfaced-memories>')}", False),
        (f"toc {DEMO_MEMORY}", False),
        (f"{_BLOCK}\n\n<surfaced-memories>\n- **x.md**: cut off", False),
        (
            f"{_BLOCK}\n\n<surfaced-memories>\n- **x.md**: another memory\n</surfaced-memories>",
            False,
        ),
    ],
    ids=[
        "in the block",
        "outside the block",
        "block not closed",
        "no block",
        "complete block, then an unclosed one",
        "in an earlier block",
    ],
)
def test_the_memory_counts_only_inside_the_last_opened_block_when_closed(text, held):
    assert _block_holds(text, DEMO_MEMORY) is held


def test_an_error_result_does_not_count_even_with_the_block():
    from mcp.types import CallToolResult, TextContent

    content = [TextContent(type="text", text=f"toc\n\n{_BLOCK}")]

    assert _carries(CallToolResult(content=content, is_error=False), DEMO_MEMORY) is True
    assert _carries(CallToolResult(content=content, is_error=True), DEMO_MEMORY) is False


async def test_documented_search_and_selective_followup_on_wire(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    original, delivered, evidence, calls = await _compare(tmp_path)
    assert (original, delivered, calls) == (10036, 1494, 1) and len(evidence) == 2
    cfg = tmp_path / "stm_proxy.json"
    options = json.loads(cfg.read_text(encoding="utf-8"))
    issue = options["upstream_servers"]["issue"]
    assert issue["tool_overrides"] == {
        "demo_issue_thread": {"compression": "selective", "max_result_chars": 2000}
    }
    assert issue["compression"] == "auto" and "max_result_chars" not in issue
    options["upstream_servers"] = {
        "demo": {**options["upstream_servers"]["issue"], "prefix": "demo"}
    }
    cfg.write_text(json.dumps(options), encoding="utf-8")
    example = (ROOT / "docs/getting-started.md").read_text(encoding="utf-8")
    name, args = re.search(r"`(demo__demo_search)\((\{[^}]+\})\)\x60", example).groups()
    async with _session(
        "memtomem_stm",
        tmp_path,
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(cfg),
            "MEMTOMEM_STM_SURFACING__ENABLED": "false",
        },
    ) as client:
        reply = await client.call_tool(name, json.loads(args))
        assert not reply.is_error
        assert "one hour" in reply.content[0].text

    res = CliRunner().invoke(cli, ["stats", "--week", "--json", "--config", str(cfg)])
    assert res.exit_code == 0, res.output
    tools = {r["tool"]: r for r in json.loads(res.output)["mcp"]}
    assert tools["demo_issue_thread"]["select_chunks"] == 1
    assert tools["demo_search"]["observed_calls"] == 1


async def test_the_comparison_runs_under_the_shared_trial_settings(tmp_path, monkeypatch):
    """The settings line prints the shared settings, so the comparison has to
    run under them: with compression switched off there, STM returns the whole
    thread and there is nothing left to follow up on."""
    set_home(monkeypatch, tmp_path)
    shared = {"demo_issue_thread": {"compression": "none", "max_result_chars": 1234}}
    monkeypatch.setattr(try_cmd, "DEMO_TOOL_OVERRIDES", shared)

    original, delivered, _, followups = await _compare(tmp_path)

    assert (delivered, followups) == (original, 0)
    written = json.loads((tmp_path / "stm_proxy.json").read_text(encoding="utf-8"))
    assert written["upstream_servers"]["issue"]["tool_overrides"] == shared


def _added_by_hand(tmp_path: Path) -> tuple[Path, str]:
    from memtomem_stm.utils.exec_env import safe_module_argv

    command, *args = safe_module_argv("memtomem_stm.demo_server")
    cfg = tmp_path / "added.json"
    result = CliRunner().invoke(
        cli,
        ["add", "threads", "--command", command, f"--args={' '.join(args)}"]
        + ["--prefix", "threads", "--config", str(cfg)],
    )
    assert result.exit_code == 0, result.output
    return cfg, "threads"


def _imported(tmp_path: Path) -> tuple[Path, str]:
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers":{"notes":{"command":"my-docs"}}}', encoding="utf-8"
    )
    cfg = tmp_path / "imported.json"
    result = CliRunner().invoke(
        cli,
        ["add", "--import", "--select", "notes", "--allow-project-configs"]
        + ["--config", str(cfg)],
    )
    assert result.exit_code == 0, result.output
    return cfg, "notes"


@pytest.mark.parametrize("write", [_added_by_hand, _imported], ids=["add", "add-import"])
def test_a_server_you_add_resolves_to_the_defaults_try_names(tmp_path, monkeypatch, write):
    """Characterizes what the two writers already save, which the last line of
    ``mms try`` states: auto compression and a 16,000-character budget."""
    from memtomem_stm.proxy.config import (
        CompressionStrategy,
        ProxyConfig,
        effective_compression_pair,
        effective_max_result_chars,
    )

    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")

    cfg, name = write(tmp_path)

    loaded = ProxyConfig.load_from_file(cfg)
    assert loaded is not None
    server = loaded.upstream_servers[name]
    assert effective_compression_pair(server, None, loaded)[0] is CompressionStrategy.AUTO
    assert effective_max_result_chars(server, None, loaded) == (16000, None)


async def test_the_bundled_thread_is_not_compressed_under_those_defaults(tmp_path, monkeypatch):
    """The sentence the README and the getting-started guide carry about the
    defaults is there and true: with memory surfacing off, so that nothing is
    added either, a server added with ``mms add`` returns the bundled thread as
    the upstream sent it."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    cfg, _ = _added_by_hand(tmp_path)
    env = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(cfg),
        "MEMTOMEM_STM_SURFACING__ENABLED": "false",
    }

    async with _session("memtomem_stm.demo_server", tmp_path, env) as client:
        direct = (await client.call_tool("demo_issue_thread", {})).content[0].text
    async with _session("memtomem_stm", tmp_path, env) as client:
        proxied = await client.call_tool("threads__demo_issue_thread", {})

    assert not proxied.is_error and len(proxied.content) == 1
    assert proxied.content[0].text == direct
    for relative in ("README.md", "docs/getting-started.md"):
        flat = " ".join((ROOT / relative).read_text(encoding="utf-8").split())
        assert "under those defaults STM does not compress it" in flat, relative


def test_import_preview_then_verify_and_undo(tmp_path, monkeypatch):
    from memtomem_stm.cli import proxy

    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    monkeypatch.setattr(proxy, "_stdin_is_tty", lambda: True)
    direct = tmp_path / ".mcp.json"
    contents = '{"mcpServers":{"notes":{"command":"my-docs"}}}'
    direct.write_text(contents, encoding="utf-8")
    cfg = tmp_path / "trial.json"
    args = ["add", "--import", "--allow-project-configs", "--config", str(cfg)]
    runner = CliRunner()
    cancelled = runner.invoke(cli, args, input="1\nnotes\nn\n")
    assert cancelled.exit_code == 0, cancelled.output
    assert "Preview: add notes" in cancelled.output and not cfg.exists()
    saved = runner.invoke(cli, args, input="1\nnotes\ny\n")
    assert saved.exit_code == 0, saved.output
    for hint in (
        "mms register --client claude",
        "mms register --client codex",
        "read-only notes__",
        "mms stats --week --source mcp",
        "mms remove",
    ):
        assert hint in saved.output
    assert "notes" in json.loads(cfg.read_text(encoding="utf-8"))["upstream_servers"]
    undone = runner.invoke(cli, ["remove", "--config", str(cfg), "--yes", "--", "notes"])
    assert undone.exit_code == 0, undone.output
    assert json.loads(cfg.read_text(encoding="utf-8"))["upstream_servers"] == {}
    assert direct.read_text(encoding="utf-8") == contents


def test_week_bounds_sources_and_old_data(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    folder = tmp_path / ".memtomem"
    folder.mkdir()
    metrics = MetricsStore(folder / "proxy_metrics.db")
    metrics.initialize()
    today = datetime.now(UTC).date()
    early = today - timedelta(days=7)
    try:
        for server, name, source in (
            ("srv", "read", "mcp"),
            ("other", "read", "mcp"),
            ("builtin:codex", "read", "hook"),
            ("old", "read", "mcp"),
        ):
            metrics.record(
                CallMetrics(
                    server=server,
                    tool=name,
                    source=source,
                    original_chars=300,
                    compressed_chars=100,
                    compression_accounting="initial_response_v1",
                )
            )
        metrics.record_cache_counts(
            {
                (today.isoformat(), "srv", "read"): [3, 300, 0, 0, 0, 0, 0],
                (early.isoformat(), "srv", "read"): [9, 900, 0, 0, 0, 0, 0],
            }
        )
    finally:
        metrics.close()
    with sqlite3.connect(folder / "proxy_metrics.db") as db:
        db.execute("UPDATE proxy_metrics SET created_at=0 WHERE server='old'")
        db.execute("UPDATE proxy_metrics SET compression_accounting=NULL WHERE server='other'")
        # Simulate the retention trigger rolling up an in-window row.
        db.execute("DELETE FROM proxy_metrics WHERE server IN ('srv', 'builtin:codex', 'old')")
    reads = ProgressiveReadsStore(folder / "stm_feedback.db", retention_days=90)
    reads.initialize()
    try:
        reads.record("key", None, "srv", "read", 0, 100, 100, 300, is_initial=True)
        reads.record("key", None, "srv", "read", 100, 100, 200, 300, is_initial=False)
        reads.record_selection("srv", "read")
    finally:
        reads.close()
    runner = CliRunner()
    res = runner.invoke(cli, ["stats", "--week", "--tool", "read", "--json"])
    assert res.exit_code == 0, res.output
    report = json.loads(res.output)
    assert report["mcp"] == [
        {
            "server": "srv",
            "tool": "read",
            "observed_calls": 4,
            "initial_text_chars_saved": 200,
            "cache_hits": 3,
            "read_more": 1,
            "select_chunks": 1,
        },
        {
            "server": "other",
            "tool": "read",
            "observed_calls": 1,
            "initial_text_chars_saved": None,
            "cache_hits": 0,
            "read_more": 0,
            "select_chunks": 0,
        },
    ]
    assert report["hook"] == [{"server": "builtin:codex", "tool": "read", "observations": 1}]
    hook_only = runner.invoke(cli, ["stats", "--week", "--source", "hook", "--json"])
    assert json.loads(hook_only.output)["mcp"] == []
    assert runner.invoke(cli, ["stats", "--week", "--all-time"]).exit_code == 2


def test_empty_week_is_actionable_and_read_only(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    res = CliRunner().invoke(cli, ["stats", "--week"])
    assert res.exit_code == 0 and "read-only tool through STM" in res.output
    assert not list(tmp_path.iterdir())

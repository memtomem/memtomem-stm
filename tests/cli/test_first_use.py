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
    assert lines[:2] == ["What was the final decision?", _SETTINGS_LINE]
    assert lines[-5:] == [
        "In a separate run, STM added this bundled example memory to the issue response:",
        DEMO_MEMORY,
        "New setup? See this in your client: mms init --demo --client auto",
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


# The request the guides give a client after ``mms init --demo``, written out.
# The command builds the English one from the question ``mms try`` prints.
_PROMPTS = {
    "en": "Use the demo__demo_issue_thread tool: what was the final decision?",
    "ko": "memtomem-stm의 demo__demo_issue_thread MCP 도구로 이슈 스레드를 읽고, 최종 결정을 알려줘.",
}
_INIT_HINT = [
    "Once your client runs memtomem-stm with this config and has been restarted, ask it:",
    f"  {_PROMPTS['en']}",
]
_THREAD_OVERRIDE = {"demo_issue_thread": {"compression": "selective", "max_result_chars": 2000}}


def _init_demo(directory: Path, *options: str) -> tuple[Path, str]:
    """Run the real ``mms init --demo``; return the config it wrote and its output."""
    cfg = directory / "stm.json"
    result = CliRunner().invoke(cli, ["init", "--demo", *options, "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    return cfg, result.output


def _unvalidated(lang: str) -> list[str]:
    return ["--client", "skip", "--no-validate", "--lang", lang]


def _stm_env(home: Path, cfg: Path) -> dict[str, str]:
    """What ``_compare()`` gives its sessions. Surfacing is on by default, and
    a reachable LTM would append a memory block to the first response."""
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(cfg),
        "MEMTOMEM_STM_SURFACING__ENABLED": "false",
    }


async def _text(client, name: str, args: dict) -> str:
    reply = await client.call_tool(name, args)
    assert not reply.is_error and len(reply.content) == 1, reply
    return reply.content[0].text


def _weekly(cfg: Path) -> dict[str, dict]:
    res = CliRunner().invoke(cli, ["stats", "--week", "--json", "--config", str(cfg)])
    assert res.exit_code == 0, res.output
    return {row["tool"]: row for row in json.loads(res.output)["mcp"]}


def test_the_client_request_is_the_question_try_prints():
    from memtomem_stm.cli._defaults import DEMO_CLIENT_PROMPT, DEMO_QUESTION

    assert DEMO_QUESTION == "What was the final decision?"
    assert DEMO_CLIENT_PROMPT == _PROMPTS["en"]


@pytest.mark.parametrize("lang", ["en", "ko"])
async def test_init_demo_reads_the_thread_in_two_steps(tmp_path, monkeypatch, lang):
    """The tool the guide's request names, called through the config the real
    ``mms init --demo`` wrote: a table of contents, then the one section."""
    from memtomem_stm.demo_server import ISSUE_DECISION, ISSUE_REASON

    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg, _ = _init_demo(tmp_path, *_unvalidated(lang))
    env = _stm_env(tmp_path, cfg)
    tool = re.search(r"demo__\w+", _PROMPTS[lang]).group()

    async with _session("memtomem_stm.demo_server", tmp_path, env) as client:
        direct = await _text(client, "demo_issue_thread", {})
    async with _session("memtomem_stm", tmp_path, env) as client:
        first = await _text(client, tool, {})
        assert ISSUE_DECISION not in first and ISSUE_REASON not in first
        toc = json.loads(first)
        assert "Final decision" in [entry["key"] for entry in toc["entries"]]
        picked = await _text(
            client,
            "stm_proxy_select_chunks",
            {"key": toc["selection_key"], "sections": ["Final decision"]},
        )

    for sentence in (ISSUE_DECISION, ISSUE_REASON):
        assert sentence in direct and sentence in picked
    assert len(first) + len(picked) < len(direct)


@pytest.mark.parametrize("lang", ["en", "ko"])
def test_init_demo_puts_the_trial_settings_on_the_thread_tool_alone(tmp_path, monkeypatch, lang):
    """The settings are a tool override, so the server entry keeps ``auto`` and
    the budget its language preset gives it, and ``demo_search`` resolves to
    those. Stated at server level they would merge with the Korean preset's
    token budget instead of holding 2,000 characters."""
    from memtomem_stm.cli import proxy
    from memtomem_stm.cli._defaults import DEMO_TOOL_OVERRIDES
    from memtomem_stm.proxy.config import (
        CompressionStrategy,
        ProxyConfig,
        effective_compression_pair,
        effective_max_result_chars,
    )

    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    drafts: list[dict] = []
    save = proxy._save

    def recording_save(path, data):
        drafts.append(data)
        save(path, data)

    monkeypatch.setattr(proxy, "_save", recording_save)

    cfg, _ = _init_demo(tmp_path, *_unvalidated(lang))

    # The draft init saved holds its own copy, not the constant ``mms try`` shares.
    (draft,) = drafts
    drafted = draft["upstream_servers"]["demo"]["tool_overrides"]
    assert drafted is not DEMO_TOOL_OVERRIDES
    assert drafted["demo_issue_thread"] is not DEMO_TOOL_OVERRIDES["demo_issue_thread"]

    saved = json.loads(cfg.read_text(encoding="utf-8"))["upstream_servers"]["demo"]
    assert saved["tool_overrides"] == _THREAD_OVERRIDE == DEMO_TOOL_OVERRIDES
    assert saved["compression"] == "auto" and "max_result_chars" not in saved
    assert saved.get("max_result_tokens") == {"en": None, "ko": 2000}[lang]

    loaded = ProxyConfig.load_from_file(cfg)
    assert loaded is not None
    server = loaded.upstream_servers["demo"]
    thread = server.tool_overrides["demo_issue_thread"]
    assert effective_compression_pair(server, thread, loaded)[0] is CompressionStrategy.SELECTIVE
    assert effective_max_result_chars(server, thread, loaded) == (2000, None)
    assert list(server.tool_overrides) == ["demo_issue_thread"]
    assert effective_compression_pair(server, None, loaded)[0] is CompressionStrategy.AUTO
    server_budget = {"en": (16000, None), "ko": (3700, 2000)}[lang]
    assert effective_max_result_chars(server, None, loaded) == server_budget


def _guide_line(relative: str, pattern: str) -> str:
    (line,) = re.findall(pattern, (ROOT / relative).read_text(encoding="utf-8"))
    return line


async def test_the_guides_stats_line_is_what_one_read_records(tmp_path, monkeypatch):
    """The guides' order on an unused profile: the search, the thread, one
    follow-up. What the first response left out is what the week reports as
    saved, and the guides' example line is the line the command prints."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg, _ = _init_demo(tmp_path, *_unvalidated("en"))
    env = _stm_env(tmp_path, cfg)

    async with _session("memtomem_stm.demo_server", tmp_path, env) as client:
        direct = await _text(client, "demo_issue_thread", {})
    async with _session("memtomem_stm", tmp_path, env) as client:
        await _text(client, "demo__demo_search", {"topic": "cache"})
        first = await _text(client, "demo__demo_issue_thread", {})
        key = json.loads(first)["selection_key"]
        await _text(client, "stm_proxy_select_chunks", {"key": key, "sections": ["Final decision"]})

    thread = _weekly(cfg)["demo_issue_thread"]
    assert thread["initial_text_chars_saved"] == len(direct) - len(first)
    assert (thread["observed_calls"], thread["select_chunks"]) == (1, 1)

    shown = CliRunner().invoke(cli, ["stats", "--week", "--source", "mcp", "--config", str(cfg)])
    assert shown.exit_code == 0, shown.output
    printed = [line.strip() for line in shown.output.splitlines()]
    for relative in ("docs/getting-started.md", "docs/guides/vibe-coding-getting-started-ko.md"):
        example = _guide_line(relative, r"(?m)^(demo / demo_issue_thread: .+)$")
        assert example in printed, relative


async def test_each_read_gets_its_own_key_and_the_thread_is_not_cached(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg, _ = _init_demo(tmp_path, *_unvalidated("en"))
    env = _stm_env(tmp_path, cfg)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["upstream_servers"]["demo"]["cache"] is True

    async with _session("memtomem_stm", tmp_path, env) as client:
        keys = [
            json.loads(await _text(client, "demo__demo_issue_thread", {}))["selection_key"]
            for _ in range(2)
        ]
        for _ in range(2):
            await _text(client, "demo__demo_search", {"topic": "cache"})
    assert keys[0] != keys[1]

    # A key lives in the process that issued it, so after a restart the
    # section comes from a table of contents read again.
    async with _session("memtomem_stm", tmp_path, env) as client:
        again = json.loads(await _text(client, "demo__demo_issue_thread", {}))["selection_key"]
        picked = await _text(
            client, "stm_proxy_select_chunks", {"key": again, "sections": ["Final decision"]}
        )
    assert again not in keys and "one-hour TTL" in picked

    # The search is the positive control: its second call is a cache hit, so a
    # zero for the thread is a measured zero.
    week = _weekly(cfg)
    assert week["demo_search"]["cache_hits"] == 1
    assert week["demo_issue_thread"]["cache_hits"] == 0
    assert week["demo_issue_thread"]["observed_calls"] == 3


def _kept_registration(directory: Path) -> list[str]:
    (directory / ".mcp.json").write_text(
        '{"mcpServers":{"memtomem-stm":{"command":"mms","args":[]}}}', encoding="utf-8"
    )
    return ["--client", "json"]


@pytest.mark.parametrize(
    ("client", "mark"),
    [
        (lambda _: ["--client", "skip"], "Next: connect your MCP client"),
        (lambda _: ["--client", "json"], "Wrote "),
        (_kept_registration, "Kept existing registration"),
    ],
    ids=["skip", "json-written", "json-kept"],
)
def test_init_demo_ends_with_the_request_to_give_the_client(tmp_path, monkeypatch, client, mark):
    """The sentence states a condition, so it holds on each way out of the
    registration step, a kept registration that may name another config
    included."""
    set_home(monkeypatch, tmp_path)
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    _, output = _init_demo(tmp_path, *client(cwd), "--no-validate", "--lang", "en")

    assert mark in output
    assert output.splitlines()[-2:] == _INIT_HINT


def test_the_request_is_for_the_demo_and_for_people(tmp_path, monkeypatch):
    from memtomem_stm.cli import proxy

    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    # A typed setup starts with discovery, and on Windows that reads Claude
    # Desktop's config under APPDATA, which a home directory does not move.
    monkeypatch.setattr(proxy, "_discover_candidates", lambda _cwd: [])
    runner = CliRunner()

    typed = runner.invoke(
        cli,
        ["init", *_unvalidated("en"), "--config", str(tmp_path / "typed.json")],
        input="notes\nnotes\nstdio\nmy-docs\n\n",
    )
    assert typed.exit_code == 0, typed.output
    assert "Saved to:" in typed.output
    assert _INIT_HINT[0] not in typed.output and _PROMPTS["en"] not in typed.output

    document = runner.invoke(
        cli, ["init", "--demo", *_unvalidated("en"), "--json"] + ["--config", str(tmp_path / "j")]
    )
    assert document.exit_code == 0, document.output
    assert json.loads(document.stdout)["servers"] == ["demo"]
    assert _INIT_HINT[0] not in document.output and _PROMPTS["en"] not in document.output


def test_a_validated_init_demo_reaches_the_server_and_saves_the_override(tmp_path, monkeypatch):
    """The other tests skip the probe. Here the entry goes through it with the
    override in place; init saves and exits 0 on a failed probe too, so the
    line that reports the tools is what shows it connected."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)

    cfg, output = _init_demo(tmp_path, "--client", "skip", "--lang", "en")

    assert "Reachable: demo — 2 tool(s)" in output
    saved = json.loads(cfg.read_text(encoding="utf-8"))["upstream_servers"]["demo"]
    assert saved["tool_overrides"] == _THREAD_OVERRIDE


def test_the_guide_names_the_line_mms_list_prints_for_the_override(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg, _ = _init_demo(tmp_path, *_unvalidated("ko"))

    listed = CliRunner().invoke(cli, ["list", "--config", str(cfg)])

    assert listed.exit_code == 0, listed.output
    named = _guide_line("docs/getting-started.md", r'`("demo"/"demo_issue_thread": [^`]+)`')
    assert named in [line.strip() for line in listed.output.splitlines()]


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

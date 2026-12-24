"""``mms doctor``'s ``host_registration`` row.

The row asks each installed host CLI for the name ``memtomem-stm`` and, when
nothing answers to that name anywhere, for ``mms`` — the shorter name
``mms add`` and docs/cli.md suggest registering under. A lookup that runs out
its wait is reported as unanswered: ``claude mcp get`` starts a registered
server before it answers, so a timeout is not a missing registration.

Every case sets the host CLIs on PATH, their replies and the project
``.mcp.json`` itself; a developer machine's real ``codex`` and ``claude`` are
never run.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli
from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult

_ALIAS_NOTE = " (a server named 'mms')"
_NOT_DETECTED = (
    "not detected in Codex, Claude Code, or .mcp.json under the name 'memtomem-stm' or 'mms'"
)
_TIMEOUT = "timeout"
_SLOW_START = (
    "; `claude mcp get` starts a registered server before it answers, so a slow start can "
    "run out the wait"
)

# The suite stubs these lookups everywhere else (tests/conftest.py).
pytestmark = pytest.mark.real_host_lookup


def _undetermined(*commands: str, seconds: int = 10) -> str:
    listed = ", ".join(f"`{command}`" for command in commands)
    return (
        f"could not be determined: no answer from {listed} "
        f"(it timed out after {seconds}s or could not be run)"
    )


class _Hosts:
    """Scripted ``codex`` / ``claude`` CLIs: which are installed, and what each says per name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **replies: dict[str, Any]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, str, int]] = []
        real_which = shutil.which

        def which(name: str, *args: Any, **kwargs: Any) -> str | None:
            if name in ("codex", "claude"):
                return f"/fake/{name}" if name in replies else None
            return real_which(name, *args, **kwargs)

        monkeypatch.setattr(proxy_mod.shutil, "which", which)
        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", self._run)
        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", self._run)

    def _run(
        self, argv: list[str], timeout: int = 5, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        cli_name, name = argv[0], argv[-1]
        assert argv[1:3] == ["mcp", "get"], argv
        self.calls.append((cli_name, name, timeout))
        reply = self.replies[cli_name].get(name, False)
        if reply == _TIMEOUT:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0 if reply else 1, "", "")

    def asked(self) -> list[tuple[str, str]]:
        return [(cli_name, name) for cli_name, name, _ in self.calls]


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A healthy proxy config, a stubbed upstream probe and an empty project directory."""
    path = tmp_path / "stm_proxy.json"
    path.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {
                    "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                },
                "cache": {"tool_annotation_policy": "strict"},
            }
        ),
        encoding="utf-8",
    )

    async def fake_probe_servers(servers: Any, timeout: Any) -> dict[str, StagedProbeResult]:
        return {n: StagedProbeResult(stage=ProbeStage.TOOLS_DISCOVERED, tools=2) for n in servers}

    monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", "__missing_ltm__")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return path


def _row(config: Path, *extra: str) -> dict[str, Any]:
    result = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(config), *extra])
    payload = json.loads(result.output)
    rows = [c for c in payload["checks"] if c["id"] == "host_registration"]
    assert len(rows) == 1, result.output
    return rows[0]


def _write_mcp_json(servers: Any) -> None:
    Path(".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def test_canonical_name_passes_as_before_and_the_alias_is_never_asked(config, monkeypatch):
    hosts = _Hosts(monkeypatch, codex={"memtomem-stm": True}, claude={"memtomem-stm": True})
    row = _row(config)
    assert (row["status"], row["detail"]) == ("PASS", "Codex, Claude Code")
    assert hosts.asked() == [("codex", "memtomem-stm"), ("claude", "memtomem-stm")]


def test_alias_on_one_host_passes_as_a_name_match_for_that_host_only(config, monkeypatch):
    hosts = _Hosts(monkeypatch, codex={}, claude={"mms": True})
    row = _row(config)
    assert (row["status"], row["detail"]) == ("PASS", "Claude Code" + _ALIAS_NOTE)
    assert row["next_action"] is None
    assert hosts.asked() == [
        ("codex", "memtomem-stm"),
        ("claude", "memtomem-stm"),
        ("codex", "mms"),
        ("claude", "mms"),
    ]


def test_alias_on_both_hosts(config, monkeypatch):
    _Hosts(monkeypatch, codex={"mms": True}, claude={"mms": True})
    row = _row(config)
    assert row["detail"] == f"Codex{_ALIAS_NOTE}, Claude Code{_ALIAS_NOTE}"


def test_canonical_on_one_host_ends_the_search(config, monkeypatch):
    """The row asks whether any client launches the gateway, so one canonical hit answers it."""
    hosts = _Hosts(monkeypatch, codex={"memtomem-stm": True}, claude={"mms": True})
    row = _row(config)
    assert (row["status"], row["detail"]) == ("PASS", "Codex")
    assert ("claude", "mms") not in hosts.asked()


def test_nothing_answers_warns_and_names_both_names(config, monkeypatch):
    hosts = _Hosts(monkeypatch, codex={}, claude={})
    row = _row(config)
    assert (row["status"], row["detail"]) == ("WARN", _NOT_DETECTED)
    assert row["next_action"].startswith("mms register --client auto ")
    assert len(hosts.calls) == 4


def test_no_host_cli_installed_warns_without_a_lookup(config, monkeypatch):
    hosts = _Hosts(monkeypatch)
    row = _row(config)
    assert (row["status"], row["detail"]) == ("WARN", _NOT_DETECTED)
    assert hosts.calls == []


@pytest.mark.parametrize(
    ("servers", "status", "detail"),
    [
        ({"memtomem-stm": {"command": "memtomem-stm"}}, "PASS", "project .mcp.json"),
        ({"mms": {"command": "mms"}}, "PASS", "project .mcp.json" + _ALIAS_NOTE),
        # A key with no entry behind it is not a registration, under either name.
        ({"mms": None}, "WARN", _NOT_DETECTED),
        ({"memtomem-stm": None}, "WARN", _NOT_DETECTED),
        # ...and does not stop the search for one that has.
        (
            {"memtomem-stm": None, "mms": {"command": "mms"}},
            "PASS",
            "project .mcp.json" + _ALIAS_NOTE,
        ),
        ({"other": {"command": "x"}}, "WARN", _NOT_DETECTED),
        # Not a server table at all.
        (["mms"], "WARN", _NOT_DETECTED),
    ],
)
def test_project_mcp_json(config, monkeypatch, servers, status, detail):
    _Hosts(monkeypatch)
    _write_mcp_json(servers)
    row = _row(config)
    assert (row["status"], row["detail"]) == (status, detail)


def test_a_claude_lookup_that_times_out_leaves_the_registration_undetermined(config, monkeypatch):
    """A registered STM that starts slowly must not be sent to ``mms register``."""
    hosts = _Hosts(monkeypatch, codex={}, claude={"mms": _TIMEOUT})
    row = _row(config)
    assert row["status"] == "WARN"
    assert row["detail"] == _undetermined("claude mcp get mms") + _SLOW_START
    assert row["next_action"] == "claude mcp get mms"
    assert hosts.asked()[-1] == ("claude", "mms")


def test_a_codex_lookup_that_times_out_says_nothing_about_claude(config, monkeypatch):
    """The slow-start reason is Claude Code's; a Codex timeout does not borrow it."""
    hosts = _Hosts(monkeypatch, codex={"memtomem-stm": _TIMEOUT}, claude={})
    row = _row(config)
    assert row["status"] == "WARN"
    assert row["detail"] == _undetermined("codex mcp get memtomem-stm")
    assert row["next_action"] == "codex mcp get memtomem-stm"
    # A host that gave no answer is not asked the next name.
    assert hosts.asked() == [
        ("codex", "memtomem-stm"),
        ("claude", "memtomem-stm"),
        ("claude", "mms"),
    ]


def test_both_hosts_unanswered_are_both_named(config, monkeypatch):
    _Hosts(monkeypatch, codex={"memtomem-stm": _TIMEOUT}, claude={"memtomem-stm": _TIMEOUT})
    row = _row(config)
    assert row["detail"] == (
        _undetermined("codex mcp get memtomem-stm", "claude mcp get memtomem-stm") + _SLOW_START
    )
    assert row["next_action"] == "codex mcp get memtomem-stm"


def test_a_found_registration_outranks_an_unanswered_lookup(config, monkeypatch):
    _Hosts(monkeypatch, codex={"memtomem-stm": _TIMEOUT}, claude={"mms": True})
    row = _row(config)
    assert (row["status"], row["detail"]) == ("PASS", "Claude Code" + _ALIAS_NOTE)


@pytest.mark.parametrize(
    ("flag", "expected"), [((), 10), (("--timeout", "30"), 30), (("--timeout", "2"), 5)]
)
def test_lookups_wait_as_long_as_the_upstream_probe_but_at_least_5s(
    config, monkeypatch, flag, expected
):
    hosts = _Hosts(monkeypatch, codex={}, claude={})
    _row(config, *flag)
    assert {timeout for _, _, timeout in hosts.calls} == {expected}


def test_a_host_cli_that_cannot_be_run_leaves_the_registration_undetermined(config, monkeypatch):
    """A lookup that never ran is no evidence, so it must not lead to ``mms register``."""
    hosts = _Hosts(monkeypatch, codex={}, claude={})

    def broken(argv: list[str], timeout: int = 5, **_kwargs: Any) -> Any:
        hosts.calls.append((argv[0], argv[-1], timeout))
        raise PermissionError(argv[0])

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", broken)
    row = _row(config)
    assert ("claude", "memtomem-stm") in hosts.asked()
    assert ("claude", "mms") not in hosts.asked()
    assert row["status"] == "WARN"
    assert row["detail"] == _undetermined("claude mcp get memtomem-stm") + _SLOW_START
    assert row["next_action"] == "claude mcp get memtomem-stm"


def test_the_suite_default_stubs_the_lookup(request):
    """Control for the marker: without it the lookups are stubbed out."""
    assert request.node.get_closest_marker("real_host_lookup") is not None
    assert proxy_mod._host_knows_server.__name__ == "_host_knows_server"


def test_text_output_shows_the_alias_note(config, monkeypatch):
    _Hosts(monkeypatch, codex={"mms": True})
    result = CliRunner().invoke(cli, ["doctor", "--config", str(config)])
    line = next(ln for ln in result.output.splitlines() if "host registration" in ln)
    assert line.split("host registration", 1)[1].strip() == "Codex" + _ALIAS_NOTE

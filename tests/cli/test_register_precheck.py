"""What ``mms register`` / ``mms init`` do when STM may already be registered (#1861).

STM can be registered under ``mms``, the shorter name ``mms add`` and
docs/cli.md suggest, and ``claude mcp get`` starts a registered server before
it answers. Neither may end in a second entry beside the first.

Both host CLIs are scripted; none of a developer's own is run.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli

HOSTS = pytest.mark.parametrize(
    ("client", "label"), [("claude", "Claude Code"), ("codex", "Codex")]
)


class _Host:
    """One host CLI: ``registered`` answers ``get``; ``failing`` is a name's error or status."""

    def __init__(self) -> None:
        self.registered: set[str] = set()
        self.failing: dict[str, Exception | int] = {}
        self.add_rc = 0
        self.remove_rc = 0
        self.calls: list[list[str]] = []
        self.timeouts: list[int] = []

    def __call__(
        self, argv: list[str], timeout: int = 5, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        verb, name = argv[2], argv[3]
        rc = {"add": self.add_rc, "remove": self.remove_rc}.get(verb, 0)
        if verb == "get":
            self.timeouts.append(timeout)
            failure = self.failing.get(name)
            if isinstance(failure, Exception):
                raise failure
            rc = failure if failure is not None else 0 if name in self.registered else 1
        return subprocess.CompletedProcess(argv, rc, "", "")

    def did(self) -> list[tuple[str, str]]:
        return [(argv[2], argv[3]) for argv in self.calls]


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    fake = _Host()
    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake)
    monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake)
    return fake


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "stm_proxy.json"
    path.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return path


def _register(config: Path, client: str, *extra: str) -> Result:
    return CliRunner().invoke(
        cli, ["register", "--client", client, "--config", str(config), *extra]
    )


@HOSTS
def test_neither_name_registered_adds_the_canonical_one(config, host, client, label):
    """Control: the second lookup does not get in the way of a first registration."""
    result = _register(config, client)
    assert result.exit_code == 0, result.output
    assert f"Registered with {label}" in result.output
    assert host.did() == [("get", "memtomem-stm"), ("get", "mms"), ("add", "memtomem-stm")]


@HOSTS
def test_an_alias_registration_is_kept_and_nothing_is_added(config, host, client, label):
    host.registered = {"mms"}
    result = _register(config, client)
    assert result.exit_code == 0, result.output
    assert host.did() == [("get", "memtomem-stm"), ("get", "mms")]
    assert (
        f"Kept existing registration: {label} already has a server named 'mms', so "
        "'memtomem-stm' was not added there."
    ) in result.output
    # A name match can be someone else's server, so there is a way past it.
    skip = proxy_mod._shell_join(["mms", "register", "--client", "skip", "--config", str(config)])
    assert f"If that server is not STM, `{skip}` prints the manual steps." in result.output
    assert not Path(".mcp.json").exists()


@HOSTS
def test_a_canonical_registration_is_kept_without_asking_for_the_alias(config, host, client, label):
    host.registered = {"memtomem-stm", "mms"}
    result = _register(config, client)
    assert result.exit_code == 0, result.output
    assert "Kept existing" in result.output
    assert host.did() == [("get", "memtomem-stm")]


@HOSTS
def test_replace_does_not_touch_an_alias_registration(config, host, client, label):
    host.registered = {"mms"}
    result = _register(config, client, "--replace-registration")
    assert result.exit_code == 1, result.output
    assert host.did() == [("get", "memtomem-stm"), ("get", "mms")]
    assert "it was left as it is and 'memtomem-stm' was not added" in result.output
    again = proxy_mod._shell_join(["mms", "register", "--client", client, "--config", str(config)])
    assert f"remove it with `{client} mcp remove mms` and run `{again}`" in result.output


@HOSTS
@pytest.mark.parametrize("name", ["memtomem-stm", "mms"])
@pytest.mark.parametrize(
    ("error", "what"),
    [
        (subprocess.TimeoutExpired("x", 15), "gave no answer within 15s"),
        (PermissionError("x"), "could not be run (PermissionError)"),
        (-9, "ended with status -9"),
        (2, "ended with status 2"),
    ],
    ids=["timeout", "not-runnable", "killed", "usage-error"],
)
def test_a_lookup_without_an_answer_adds_nothing(config, host, client, label, name, error, what):
    """No answer is not "not registered", and there is no ``.mcp.json`` fallback either."""
    host.failing = {name: error}
    result = _register(config, client)
    assert result.exit_code == 1, result.output
    assert not [verb for verb, _ in host.did() if verb != "get"]
    assert host.did()[-1] == ("get", name)
    assert f"`{client} mcp get {name}` {what}, so no registration was added" in result.output
    again = proxy_mod._shell_join(["mms", "register", "--client", client, "--config", str(config)])
    assert f"if it finds no server, run `{again}`" in result.output
    assert "mcp remove" not in result.output
    assert not Path(".mcp.json").exists()


@pytest.mark.parametrize("name", ["memtomem-stm", "mms"])
def test_a_replacement_without_an_answer_does_not_advise_a_removal(config, host, name):
    """Removing a working entry by hand, beside an unrelated ``mms``, would leave no STM."""
    host.failing = {name: subprocess.TimeoutExpired("x", 15)}
    result = _register(config, "claude", "--replace-registration")
    assert result.exit_code == 1, result.output
    assert host.did()[-1] == ("get", name)
    assert "if it finds one, run the replacement again" in result.output
    assert "mcp remove" not in result.output


def test_no_answer_is_the_message_of_the_json_document(config, host):
    host.failing = {"memtomem-stm": subprocess.TimeoutExpired("x", 15)}
    result = _register(config, "claude", "--json")
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "could not tell whether STM is already registered" in payload["message"]


@HOSTS
def test_json_mode_reports_a_kept_alias_on_stderr(config, host, client, label):
    """The document says ``ok``; what stood in the way must not vanish with stdout."""
    host.registered = {"mms"}
    result = _register(config, client, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ok"] is True
    assert f"{label} already has a server named 'mms'" in result.stderr


@HOSTS
def test_lookups_outwait_a_gateway_that_starts_slowly(config, host, client, label):
    """5.15 s was measured for ``claude mcp get`` with five upstreams; the old wait was 5."""
    _register(config, client)
    assert host.timeouts == [15, 15]


def test_a_missing_claude_cli_still_falls_back_to_mcp_json(config, monkeypatch):
    def missing(argv: list[str], timeout: int = 5, **_kwargs: Any) -> Any:
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", missing)
    result = _register(config, "claude")
    assert result.exit_code == 0, result.output
    assert "claude CLI not found" in result.output
    assert "memtomem-stm" in json.loads(Path(".mcp.json").read_text())["mcpServers"]


# ---------------------------------------------------------------- .mcp.json


def _mcp_json(servers: dict[str, Any]) -> str:
    text = json.dumps({"mcpServers": servers})
    Path(".mcp.json").write_text(text, encoding="utf-8")
    return text


# A null canonical entry is no registration, so it does not hide the alias one.
ALIAS_ONLY = pytest.mark.parametrize(
    "servers",
    [{"mms": {"command": "mms"}}, {"memtomem-stm": None, "mms": {"command": "mms"}}],
    ids=["alias", "null-canonical"],
)


@ALIAS_ONLY
def test_an_alias_entry_in_mcp_json_is_kept(config, host, servers):
    before = _mcp_json(servers)
    result = _register(config, "json")
    assert result.exit_code == 0, result.output
    assert ".mcp.json already has a server named 'mms'" in result.output
    assert Path(".mcp.json").read_text(encoding="utf-8") == before


@ALIAS_ONLY
def test_replace_does_not_touch_an_alias_entry_in_mcp_json(config, host, servers):
    before = _mcp_json(servers)
    result = _register(config, "json", "--replace-registration")
    assert result.exit_code == 1, result.output
    assert "remove that entry from the file" in result.output
    assert Path(".mcp.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("flags", [[], ["--replace-registration"]], ids=["plain", "replace"])
def test_a_failed_first_add_does_not_fall_back_beside_an_alias_entry(config, host, flags):
    """Nothing was registered with Claude Code, so the flag had nothing to replace there."""
    before = _mcp_json({"mms": {"command": "mms"}})
    host.add_rc = 1
    result = _register(config, "claude", *flags)
    assert result.exit_code == (1 if flags else 0), result.output
    assert host.did() == [("get", "memtomem-stm"), ("get", "mms"), ("add", "memtomem-stm")]
    assert "falling back to .mcp.json" in result.output
    assert "'memtomem-stm' was not added there" in result.output
    assert Path(".mcp.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("remove_rc", [0, 1], ids=["removed", "remove-failed"])
@pytest.mark.parametrize("chosen", ["flag", "prompt"])
def test_a_failed_replacement_falls_back_beside_an_alias_entry(config, host, chosen, remove_rc):
    """The old registration may be gone, so keeping only ``mms`` could leave no STM at all."""
    _mcp_json({"mms": {"command": "mms"}})
    host.registered = {"memtomem-stm"}
    host.add_rc = 1
    host.remove_rc = remove_rc
    if chosen == "flag":
        result = _register(config, "claude", "--replace-registration")
    else:  # 1 = Claude Code, then 2 = Replace
        result = CliRunner().invoke(cli, ["register", "--config", str(config)], input="1\n2\n")
    assert result.exit_code == 0, result.output
    assert [verb for verb, _ in host.did()] == ["get", "remove", "add"]
    servers = json.loads(Path(".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers["mms"] == {"command": "mms"}
    assert "memtomem-stm" in servers


@pytest.mark.parametrize("chosen", ["flag", "prompt"])
def test_only_the_flag_replaces_a_project_entry_after_a_failed_add(config, host, chosen):
    """Replace at the prompt is about Claude Code's entry, not the one in the project file."""
    before = _mcp_json({"memtomem-stm": {"command": "legacy"}})
    host.registered = {"memtomem-stm"}
    host.add_rc = 1
    if chosen == "flag":
        result = _register(config, "claude", "--replace-registration")
    else:
        result = CliRunner().invoke(cli, ["register", "--config", str(config)], input="1\n2\n")
    assert result.exit_code == 0, result.output
    assert [verb for verb, _ in host.did()] == ["get", "remove", "add"]
    after = Path(".mcp.json").read_text(encoding="utf-8")
    if chosen == "flag":
        assert json.loads(after)["mcpServers"]["memtomem-stm"]["command"] != "legacy"
    else:
        assert after == before


@pytest.mark.parametrize("servers", [{"mms": None}, {"other": {"command": "x"}}])
def test_mcp_json_without_an_alias_entry_is_written(config, host, servers):
    _mcp_json(servers)
    result = _register(config, "json")
    assert result.exit_code == 0, result.output
    assert "memtomem-stm" in json.loads(Path(".mcp.json").read_text())["mcpServers"]


def test_replace_refreshes_the_canonical_entry_beside_an_alias_one(config, host):
    _mcp_json({"mms": {"command": "mms"}, "memtomem-stm": {"command": "legacy"}})
    result = _register(config, "json", "--replace-registration")
    assert result.exit_code == 0, result.output
    servers = json.loads(Path(".mcp.json").read_text())["mcpServers"]
    assert servers["memtomem-stm"]["command"] != "legacy"
    assert servers["mms"] == {"command": "mms"}

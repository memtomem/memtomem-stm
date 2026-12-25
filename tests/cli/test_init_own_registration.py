"""What ``mms init`` leaves in the clients after its registration step.

It must not remove, or advise removing, the registration it made or kept
(#1877), and when registration is skipped it removes nothing (#1885).

An imported server can itself be named ``memtomem-stm``. The scripted ``claude``
edits real files in a sandbox home and answers as 2.1.354 was measured to, so
these tests assert which entries exist at the end, not which calls were made.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli
from memtomem_stm.mms.claude_config import claude_project_key

from helpers import set_home

NAME = "memtomem-stm"
FOREIGN: dict[str, Any] = {"type": "stdio", "command": "foreign-server", "args": ["serve"]}
OTHER: dict[str, Any] = {"type": "stdio", "command": "other-server", "args": []}
STM: dict[str, Any] = {"type": "stdio", "command": "memtomem-stm", "args": []}


class _Hosts:
    """The client configs of one sandbox, and a ``claude mcp`` that edits them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.claude_json = root / "home" / ".claude.json"
        self.mcp_json = root / "project" / ".mcp.json"
        self.desktop = root / "desktop.json"
        self.config = root / "stm_proxy.json"
        self.fails: dict[str, Exception | int] = {}
        self.added: list[list[str]] = []

    def _doc(self, scope: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        path = {"project": self.mcp_json, "desktop": self.desktop}.get(scope, self.claude_json)
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        table = doc
        if scope == "local":
            key = claude_project_key(self.root / "project")
            assert key is not None
            table = doc.setdefault("projects", {}).setdefault(key, {})
        return path, doc, table.setdefault("mcpServers", {})

    def put(self, scope: str, name: str, entry: dict[str, Any]) -> None:
        path, doc, servers = self._doc(scope)
        servers[name] = entry
        path.write_text(json.dumps(doc), encoding="utf-8")

    def drop(self, scope: str, name: str) -> bool:
        path, doc, servers = self._doc(scope)
        found = servers.pop(name, None) is not None
        path.write_text(json.dumps(doc), encoding="utf-8")
        return found

    @staticmethod
    def _starts_stm(entry: dict[str, Any]) -> bool:
        """Spelled out, so that the code's own idea of STM is not the judge."""
        return entry == STM or (
            entry["command"] == os.path.abspath(sys.executable)
            and entry["args"][-2:] == ["-m", "memtomem_stm"]
        )

    def names(self, scope: str) -> dict[str, str]:
        """Each server in *scope*: ``"stm"``, or the command it still starts."""
        return {
            name: "stm" if self._starts_stm(entry) else entry["command"]
            for name, entry in self._doc(scope)[2].items()
        }

    def __call__(
        self, argv: list[str], timeout: int = 5, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        verb, name = argv[2], argv[3]
        failure = self.fails.get(verb)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return subprocess.CompletedProcess(argv, failure, "", "")
        if verb == "get":
            ok = any(name in self._doc(scope)[2] for scope in ("user", "local", "project"))
        else:
            assert argv[4] == "-s", argv
            scope = argv[5]
            if verb == "remove":
                ok = self.drop(scope, name)
            else:
                ok = name not in self._doc(scope)[2]
                self.added.append(argv)
                command, *args = argv[argv.index("--") + 1 :]
                if ok:
                    self.put(scope, name, {"type": "stdio", "command": command, "args": args})
        return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")

    def origin(self) -> dict[str, Any]:
        servers = json.loads(self.config.read_text(encoding="utf-8"))["upstream_servers"]
        return servers[NAME]["origin"]

    def backups(self) -> list[tuple[str, str, dict[str, Any]]]:
        path = self.root / "home" / ".memtomem" / "pruned_upstreams.json"
        if not path.exists():
            return []
        rows = json.loads(path.read_text(encoding="utf-8"))["entries"]
        return [(row["name"], row["source"]["kind"], row["original"]) for row in rows]


@pytest.fixture
def hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Hosts:
    for name in ("home", "project"):
        (tmp_path / name).mkdir()
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.chdir(tmp_path / "project")
    sandbox = _Hosts(tmp_path)
    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", sandbox)
    monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: sandbox.desktop)
    return sandbox


def _init(hosts: _Hosts, *flags: str, pick: str = "all", prune: bool = True) -> Result:
    args = ["init", "--no-validate", "--config", str(hosts.config), *flags]
    if prune:
        args.append("--prune-originals")
    return CliRunner().invoke(cli, args, input=f"{pick}\n\n\n\n")


# ------------------------------------------------- STM replaced the original


def test_a_replaced_user_entry_is_not_pruned(hosts):
    hosts.put("user", NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude", "--replace-registration")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}
    assert f"{NAME} — Claude Code (user)" not in result.output
    # The record the prune used to leave: the original is gone from the client.
    assert (NAME, "claude-user", FOREIGN) in hosts.backups()
    assert hosts.origin()["source"]["pruned"] is True


def test_a_replaced_project_entry_is_not_pruned(hosts):
    hosts.put("project", NAME, FOREIGN)
    result = _init(hosts, "--client", "json", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "stm"}
    assert hosts.backups() == [(NAME, "mcp-json", FOREIGN)]


@pytest.mark.parametrize("prune", [True, False], ids=["prune", "no-prune"])
def test_a_replaced_remote_project_entry_leaves_only_stm(hosts, prune):
    """The entry kept ``type`` and ``url``, so it still read as the original (#1883)."""
    old = {"type": "http", "url": "https://example.invalid/mcp", "headers": {"X-Key": "old"}}
    hosts.put("project", NAME, old)
    flags = ("--client", "json", "--replace-registration", "--allow-project-configs")
    result = _init(hosts, *flags, prune=prune)
    assert result.exit_code == 0, result.output
    # The raw entry: ``_starts_stm`` reads only the command and the arguments.
    entry = json.loads(hosts.mcp_json.read_text(encoding="utf-8"))["mcpServers"][NAME]
    assert set(entry) == {"command", "args", "env"}
    assert entry["command"] == os.path.abspath(sys.executable)
    assert hosts.backups() == [(NAME, "mcp-json", old)]
    origin = hosts.origin()
    assert origin["original"] == old
    assert origin["source"]["pruned"] is True
    preview = CliRunner().invoke(
        cli, ["prune", "--all", "--dry-run", "--json", "--config", str(hosts.config)]
    )
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.stdout)["planned"] == []


def test_the_same_original_in_another_client_is_still_pruned(hosts):
    hosts.put("user", NAME, FOREIGN)
    hosts.put("desktop", NAME, FOREIGN)
    result = _init(hosts, "--client", "claude", "--replace-registration")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}
    assert hosts.names("desktop") == {}
    origin = hosts.origin()
    assert [row["pruned"] for row in (origin["source"], *origin["duplicates"])] == [True, True]


def test_a_second_path_to_the_replaced_file_is_not_pruned(hosts):
    """Claude Desktop's config is a link to ``.mcp.json``: one entry, two sources."""
    hosts.put("project", NAME, FOREIGN)
    try:
        hosts.desktop.symlink_to(hosts.mcp_json)
    except OSError:
        pytest.skip("symlinks are not available")
    result = _init(hosts, "--client", "json", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "stm"}
    assert "could not remove" not in result.output


def test_a_conflicting_entry_that_was_replaced_is_not_reported(hosts):
    """The import came from ``.mcp.json``; user scope held a different server."""
    hosts.put("project", NAME, FOREIGN)
    hosts.put("user", NAME, OTHER)
    result = _init(hosts, "--client", "claude", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}
    assert hosts.names("project") == {}
    after = result.output.split("Registered with Claude Code", 1)[1]
    assert "Claude Code (user)" not in after.split("\n", 1)[1]


def test_without_the_flag_no_hint_names_the_new_registration(hosts):
    hosts.put("user", NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude", "--replace-registration", prune=False)
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm", "other": "other-server"}
    assert "claude mcp remove other -s user" in result.output
    assert f"claude mcp remove {NAME}" not in result.output
    # ``mms remove`` warns about the only copy when the origin says so.
    assert hosts.origin()["source"]["pruned"] is True


def test_replace_at_the_prompt_leaves_the_new_registration_out(hosts, monkeypatch):
    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_mcp_choice", lambda: 1)
    monkeypatch.setattr(proxy_mod, "_prompt_language", lambda: "en")
    monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
    monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", lambda *_a: pytest.fail("asked"))
    hosts.put("user", NAME, FOREIGN)
    args = ["init", "--no-validate", "--config", str(hosts.config)]
    result = CliRunner().invoke(cli, args, input="\n2\n")  # the prefix, then Replace
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}


@pytest.mark.parametrize("in_project", [False, True], ids=["user-only", "both"])
def test_a_fallback_after_the_remove_keeps_the_record(hosts, in_project):
    """The slot the remove emptied holds no entry at all, STM's included."""
    hosts.put("user", NAME, FOREIGN)
    if in_project:
        hosts.put("project", NAME, FOREIGN)
    hosts.fails["add"] = 1
    result = _init(hosts, "--client", "claude", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {}
    assert hosts.names("project") == {NAME: "stm"}
    kinds = [kind for _name, kind, _original in hosts.backups()]
    assert kinds == (["mcp-json", "claude-user"] if in_project else ["claude-user"])
    gone = CliRunner().invoke(cli, ["remove", NAME, "-y", "--config", str(hosts.config)])
    assert "leaves it registered nowhere" in gone.output


def test_a_fallback_that_keeps_another_original_records_the_removed_one(hosts, monkeypatch):
    """Replace at the prompt does not cover an entry ``.mcp.json`` already has."""
    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_mcp_choice", lambda: 1)
    hosts.put("user", NAME, FOREIGN)
    hosts.put("project", NAME, FOREIGN)
    hosts.fails["add"] = 1
    args = ["init", "--no-validate", "--allow-project-configs", "--prune-originals"]
    result = CliRunner().invoke(cli, [*args, "--config", str(hosts.config)], input="\n2\n")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {}
    assert hosts.names("project") == {NAME: "foreign-server"}
    assert hosts.backups() == [(NAME, "claude-user", FOREIGN)]
    origin = hosts.origin()
    assert [row["pruned"] for row in (origin["source"], *origin["duplicates"])] == [False, True]


def test_an_interpreter_with_another_name_is_still_recognized(hosts, monkeypatch):
    """Discovery offers this entry for import: it knows ``python*`` names only."""
    monkeypatch.setattr(sys, "executable", str(hosts.root / "stm-interpreter"))
    command, args, env = proxy_mod._registration_command(hosts.config)
    hosts.put("project", NAME, {"command": command, "args": args, "env": env})
    result = _init(hosts, "--client", "json", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "stm"}


def test_a_failed_backup_is_reported_and_not_recorded_as_pruned(hosts):
    hosts.put("user", NAME, FOREIGN)
    log = hosts.root / "home" / ".memtomem" / "pruned_upstreams.json"
    log.parent.mkdir(exist_ok=True)
    log.write_text("{broken", encoding="utf-8")
    result = _init(hosts, "--client", "claude", "--replace-registration")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}
    assert "could not be backed up" in result.output
    assert hosts.origin()["source"]["pruned"] is False
    assert log.read_text(encoding="utf-8") == "{broken"


# --------------------------------------------- an entry with STM's name was kept


@pytest.mark.parametrize(
    ("scope", "client", "pick"),
    [
        ("user", "claude", "all"),
        ("local", "claude", "all"),
        ("project", "claude", "all"),
        ("project", "json", "all"),
        ("user", "claude", "other"),
    ],
)
def test_a_kept_entry_that_is_not_stm_prunes_nothing(hosts, scope, client, pick):
    hosts.put(scope, NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    if pick == "other":  # the kept entry was offered and not picked
        found = [cand.name for cand in proxy_mod._discover_candidates(Path.cwd())]
        pick = str(found.index("other") + 1)
    before = {s: hosts.names(s) for s in ("user", "local", "project")}
    result = _init(hosts, "--client", client, "--allow-project-configs", pick=pick)
    assert result.exit_code == 0, result.output
    assert "Kept existing registration" in result.output
    assert {s: hosts.names(s) for s in before} == before
    assert hosts.backups() == []
    assert f"the server named '{NAME}' may not be STM" in result.output
    look = ["mms", "prune", "--all", "--config", str(hosts.config.resolve()), "--dry-run"]
    assert proxy_mod._shell_join(look) in result.output


def test_a_kept_project_entry_that_was_not_offered_prunes_nothing(hosts):
    """Without ``--allow-project-configs`` the entry is not even a candidate."""
    hosts.put("project", NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "json")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {"other": "other-server"}


def test_stm_in_one_scope_and_another_server_in_a_nearer_one_prunes_nothing(hosts):
    hosts.put("user", NAME, STM)
    hosts.put("local", NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm", "other": "other-server"}
    assert hosts.names("local") == {NAME: "foreign-server"}


def test_an_unreadable_claude_config_does_not_vouch_for_a_kept_entry(hosts, monkeypatch):
    hosts.put("project", NAME, STM)
    hosts.put("desktop", "other", OTHER)
    hosts.claude_json.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(
        proxy_mod, "_run_claude_mcp", lambda argv, **_k: subprocess.CompletedProcess(argv, 0)
    )
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}


# --------------------------------------------------- registration was skipped


SKIPPED = "because this run did not register STM"


def _look(config: Path) -> str:
    argv = ["mms", "prune", "--all", "--config", str(config.resolve()), "--dry-run"]
    return proxy_mod._shell_join(argv)


def _origin_rows(config: Path, name: str) -> list[dict[str, Any]]:
    origin = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"][name]["origin"]
    return [origin["source"], *origin.get("duplicates", [])]


@pytest.mark.parametrize("prune", [True, False], ids=["prune-originals", "no-flag"])
@pytest.mark.parametrize(
    "flags",
    [("--client", "skip"), ("--mcp", "skip"), ("--json",)],
    ids=["client-skip", "mcp-skip", "json-without-a-client"],
)
def test_a_skipped_registration_removes_nothing(hosts, flags, prune):
    hosts.put("user", NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    hosts.put("desktop", "other", OTHER)
    scopes = ("user", "desktop")
    before = {scope: hosts.names(scope) for scope in scopes}
    result = _init(hosts, *flags, prune=prune)
    assert result.exit_code == 0, result.output
    assert {scope: hosts.names(scope) for scope in scopes} == before
    assert hosts.backups() == []
    rows = [*_origin_rows(hosts.config, NAME), *_origin_rows(hosts.config, "other")]
    assert [(row["pruned"], row.get("pruned_at")) for row in rows] == [(False, None)] * 3
    assert SKIPPED in result.stderr
    assert _look(hosts.config) in result.stderr
    assert "claude mcp remove" not in result.output
    if "--json" in flags:
        assert json.loads(result.stdout)["client"] == "skip"


def test_a_skip_beside_an_stm_that_is_registered_removes_nothing(hosts):
    """That STM was not looked at: it can serve another config."""
    hosts.put("project", NAME, STM)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "skip")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {"other": "other-server"}
    assert SKIPPED in result.stderr


def test_a_skip_records_nothing_for_an_imported_stm(hosts, monkeypatch):
    """Discovery offers this entry, but it is STM's own: nothing replaced it."""
    monkeypatch.setattr(sys, "executable", str(hosts.root / "stm-interpreter"))
    command, args, env = proxy_mod._registration_command(hosts.config)
    hosts.put("user", NAME, {"command": command, "args": args, "env": env})
    result = _init(hosts, "--client", "skip")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}
    assert hosts.backups() == []
    assert [row["pruned"] for row in _origin_rows(hosts.config, NAME)] == [False]


@pytest.mark.parametrize("early", [False, True], ids=["after-the-save", "before-the-save"])
def test_skip_at_the_prompt_does_not_ask_about_the_originals(hosts, monkeypatch, early):
    """The prompt comes before the save when ``.mcp.json`` is the proxy config."""
    config = hosts.mcp_json if early else hosts.config
    asked: list[bool] = []

    def answer_skip() -> int:
        asked.append(config.exists())
        return 3

    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_mcp_choice", answer_skip)
    monkeypatch.setattr(proxy_mod, "_prompt_language", lambda: "en")
    monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
    monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", lambda *_a: pytest.fail("asked"))
    hosts.put("user", "other", OTHER)
    args = ["init", "--no-validate", "--config", str(config)]
    result = CliRunner().invoke(cli, args, input="\n")  # the prefix
    assert result.exit_code == 0, result.output
    assert asked == [not early]
    assert hosts.names("user") == {"other": "other-server"}
    assert SKIPPED in result.stderr
    assert _look(config) in result.stderr


def test_the_steps_a_skip_prints_end_with_stm_only(hosts):
    """Another config at the default path must not be the one that gets registered."""
    default = hosts.root / "home" / ".memtomem" / "stm_proxy.json"
    default.parent.mkdir()
    default.write_text('{"enabled": true, "upstream_servers": {}}', encoding="utf-8")
    hosts.put("user", "other", OTHER)
    skipped = _init(hosts, "--client", "skip")
    assert skipped.exit_code == 0, skipped.output
    assert hosts.names("user") == {"other": "other-server"}

    [step] = [line for line in skipped.stdout.splitlines() if "re-run this wizard" in line]
    register = proxy_mod._split_args(step.split("`")[1])[1:]
    registered = CliRunner().invoke(cli, [*register, "--client", "claude"])
    assert registered.exit_code == 0, registered.output
    [added] = hosts.added
    assert f"MEMTOMEM_STM_PROXY__CONFIG_PATH={hosts.config.resolve()}" in added

    look = proxy_mod._split_args(skipped.stderr.strip().split("removed with: ")[1])[1:]
    assert look[-1] == "--dry-run"
    preview = CliRunner().invoke(cli, look)
    assert preview.exit_code == 0, preview.output
    assert "other-server" in preview.output
    assert hosts.names("user") == {NAME: "stm", "other": "other-server"}
    pruned = CliRunner().invoke(cli, [*look[:-1], "--yes"])
    assert pruned.exit_code == 0, pruned.output
    assert hosts.names("user") == {NAME: "stm"}
    assert [row["pruned"] for row in _origin_rows(hosts.config, "other")] == [True]


# ------------------------------------------------------------------- controls


def test_a_registration_under_json_still_prunes(hosts):
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude", "--json")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm"}
    assert [row["pruned"] for row in _origin_rows(hosts.config, "other")] == [True]


@pytest.mark.parametrize("scope", ["user", "local", "project"])
def test_a_kept_stm_still_prunes(hosts, scope):
    hosts.put(scope, NAME, STM)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert "Kept existing registration" in result.output
    assert hosts.names(scope) == {NAME: "stm"}
    assert "other" not in hosts.names("user")


def test_an_original_in_a_slot_stm_did_not_take_is_still_pruned(hosts):
    hosts.put("user", NAME, FOREIGN)
    result = _init(hosts, "--client", "json")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "stm"}
    assert hosts.names("user") == {}
    assert hosts.backups() == [(NAME, "claude-user", FOREIGN)]
    assert hosts.origin()["source"]["pruned"] is True

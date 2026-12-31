"""What ``mms init`` leaves in the clients after its registration step.

It must not remove, or advise removing, the registration it made or kept
(#1877), and when registration is skipped it removes nothing (#1885).

Nor may it remove the originals when the kept registration reads another proxy
config, where nothing would serve them (#1886).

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
from memtomem_stm.mms import import_hosts
from memtomem_stm.mms.claude_config import claude_project_key

from helpers import DECODER_EXHAUSTED_MARKER, exhaust_decoder_on, set_home

NAME = "memtomem-stm"
FOREIGN: dict[str, Any] = {"type": "stdio", "command": "foreign-server", "args": ["serve"]}
OTHER: dict[str, Any] = {"type": "stdio", "command": "other-server", "args": []}
STM: dict[str, Any] = {"type": "stdio", "command": "memtomem-stm", "args": []}
PATH_VAR = "MEMTOMEM_STM_PROXY__CONFIG_PATH"


def _stm(path: Path | str) -> dict[str, Any]:
    return {**STM, "env": {PATH_VAR: str(path)}}


class _Hosts:
    """The client configs of one sandbox, and a ``claude mcp`` that edits them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.claude_json = root / "home" / ".claude.json"
        self.mcp_json = root / "project" / ".mcp.json"
        self.desktop = root / "desktop.json"
        self.config = root / "stm_proxy.json"
        self.old = root / "old.json"
        self.old.write_text('{"upstream_servers": {}}', encoding="utf-8")
        self.fails: dict[str, Exception | int] = {}
        self.codex_snapshot: Any = None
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
        return (entry["command"], entry["args"]) == (STM["command"], STM["args"]) or (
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
                if ok:
                    self.put(scope, name, self._added(argv, "-e"))
        return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")

    @staticmethod
    def _added(argv: list[str], env_flag: str) -> dict[str, Any]:
        """The entry an ``mcp add`` with these arguments writes."""
        split = argv.index("--")
        command, *args = argv[split + 1 :]
        pairs = [argv[i + 1] for i in range(split) if argv[i] == env_flag]
        env = dict(pair.split("=", 1) for pair in pairs)
        return {"type": "stdio", "command": command, "args": args, "env": env}

    def codex(
        self, argv: list[str], timeout: int = 5, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        """``codex mcp`` over one snapshot; a ``str`` snapshot is printed as it is."""
        verb, name = argv[2], argv[3]
        ok = name == NAME and self.codex_snapshot is not None
        out = ""
        if verb == "get":
            shot = self.codex_snapshot
            out = shot if isinstance(shot, str) else json.dumps(shot)
        elif verb == "remove":
            self.codex_snapshot = None
        else:
            ok, self.codex_snapshot = (
                True,
                {"enabled": True, "transport": self._added(argv, "--env")},
            )
        return subprocess.CompletedProcess(argv, 0 if ok else 1, out, "")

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
    for name in [name for name in os.environ if name.upper().startswith("MEMTOMEM_STM_PROXY")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", sandbox)
    monkeypatch.setattr(proxy_mod, "_run_codex_mcp", sandbox.codex)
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
    """The new entry must not be taken for the original, and pruned."""
    monkeypatch.setattr(sys, "executable", str(hosts.root / "stm-interpreter"))
    hosts.put("project", NAME, FOREIGN)
    result = _init(hosts, "--client", "json", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "stm"}
    assert hosts.backups() == [(NAME, "mcp-json", FOREIGN)]
    assert hosts.origin()["source"]["pruned"] is True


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
    hosts.put("user", NAME, _stm(hosts.config))
    hosts.put("local", NAME, FOREIGN)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm", "other": "other-server"}
    assert hosts.names("local") == {NAME: "foreign-server"}
    assert "may not be STM" in result.output


def test_an_unreadable_claude_config_does_not_vouch_for_a_kept_entry(hosts, monkeypatch):
    hosts.put("project", NAME, _stm(hosts.config))
    hosts.put("desktop", "other", OTHER)
    hosts.claude_json.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(
        proxy_mod, "_run_claude_mcp", lambda argv, **_k: subprocess.CompletedProcess(argv, 0)
    )
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}
    assert "may not be STM" in result.output


@pytest.mark.parametrize(
    ("scope", "stm", "pruned"),
    [("user", False, False), ("local", False, False), ("user", True, True)],
    ids=["foreign-user", "foreign-local", "stm-user"],
)
def test_a_kept_entry_is_checked_in_one_read_of_the_claude_config(
    hosts, monkeypatch, scope, stm, pruned
):
    """The file can become unreadable right after it was judged readable (#1896)."""
    hosts.put("project", NAME, _stm(hosts.config))
    hosts.put(scope, NAME, _stm(hosts.config) if stm else FOREIGN)
    hosts.put("desktop", "other", OTHER)
    # Only "other": importing the foreign entry too would parse the broken file.
    found = [cand.name for cand in proxy_mod._discover_candidates(Path.cwd())]
    kept_entries = proxy_mod._kept_entries
    read_config = proxy_mod.read_claude_global_config
    reads: list[Any] = []

    def read_then_break(**kwargs: Any) -> Any:
        reads.append(read_config(**kwargs))
        hosts.claude_json.write_text("{broken", encoding="utf-8")
        return reads[-1]

    def check(cwd: Path) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(proxy_mod, "read_claude_global_config", read_then_break)
            return kept_entries(cwd)

    monkeypatch.setattr(proxy_mod, "_kept_entries", check)
    result = _init(hosts, "--client", "claude", pick=str(found.index("other") + 1))
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == ({} if pruned else {"other": "other-server"})
    assert ("may not be STM" in result.output) is not pruned
    assert [read.unread for read in reads] == [None]


# ------------------------------------------- a scope that was not read (#1905)


def _found_by_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    """``claude mcp get`` finds the name; the fake cannot walk these configs."""

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[2] == "get", argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", run)


def _set_claude(hosts: _Hosts, **sections: Any) -> None:
    doc = json.loads(hosts.claude_json.read_text(encoding="utf-8"))
    hosts.claude_json.write_text(json.dumps({**doc, **sections}), encoding="utf-8")


def _project(entry: dict[str, Any]) -> dict[str, Any]:
    return {"mcpServers": {NAME: entry}}


def _kept_in_user_scope(hosts: _Hosts) -> None:
    hosts.put("user", NAME, _stm(hosts.config))
    hosts.put("desktop", "other", OTHER)


def _linked_worktree(hosts: _Hosts) -> None:
    (hosts.root / "project" / ".git").write_text("gitdir: /repo/.git/worktrees/x", encoding="utf-8")


@pytest.mark.parametrize(
    ("projects", "pruned"),
    [
        ({}, True),
        ({"/repo": {}, "/b": {"mcpServers": {"x": FOREIGN}}}, True),
        ({"/repo": "stm"}, True),
        ({"/repo": "foreign"}, False),
        ({"/repo": "stm", "/b": "foreign"}, False),
        ({"/b": "foreign", "/repo": "stm"}, False),
        ({"/repo": None}, False),
        ({"/repo": {"mcpServers": []}}, False),
        (None, False),
    ],
    ids=[
        "no-projects",
        "name-in-no-project",
        "stm",
        "foreign",
        "stm-then-foreign",
        "foreign-then-stm",
        "malformed-slot",
        "malformed-servers",
        "malformed-projects",
    ],
)
def test_without_a_project_key_every_project_must_pass(hosts, monkeypatch, projects, pruned):
    _kept_in_user_scope(hosts)
    _linked_worktree(hosts)
    _found_by_claude(monkeypatch)
    entries = {"stm": _project(_stm(hosts.config)), "foreign": _project(FOREIGN)}
    if projects is not None:
        projects = {
            path: entries[slot] if isinstance(slot, str) else slot
            for path, slot in projects.items()
        }
    _set_claude(hosts, projects=projects)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == ({} if pruned else {"other": "other-server"})
    assert ("may not be STM" in result.stderr) is not pruned
    # The note names the projects that failed, and only those.
    failed = [
        path
        for path, slot in (projects or {}).items()
        if slot is None or slot == entries["foreign"]
    ] + (["/repo"] if projects == {"/repo": {"mcpServers": []}} else [])
    notes = [line for line in result.stderr.splitlines() if "only a problem if used here" in line]
    assert len(notes) == bool(failed)
    for path in projects or {}:
        assert (f"(local scope of {path})" in result.stderr) is (path in failed)


def test_another_project_with_another_config_is_not_to_be_edited_blindly(hosts, monkeypatch):
    """That registration can be right for its own checkout."""
    _kept_in_user_scope(hosts)
    _linked_worktree(hosts)
    _found_by_claude(monkeypatch)
    _set_claude(hosts, projects={"/re\n\x1bpo": _project(_stm(hosts.old))})
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}
    assert UNPROVEN in result.stderr
    line = next(line for line in result.stderr.splitlines() if "local scope of" in line)
    assert "\x1b" not in result.stderr
    assert "/re" in line and "po)" in line
    assert "looked at every project" in line
    assert "Only if it is used here, set " in line
    assert "--replace-registration" not in line


def test_the_note_tells_an_unreadable_project_from_another_server(hosts, monkeypatch):
    _kept_in_user_scope(hosts)
    _linked_worktree(hosts)
    _found_by_claude(monkeypatch)
    _set_claude(hosts, projects={"/bad": None, "/repo": _project(FOREIGN)})
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert "(local scope of /bad) (could not be read)" in result.stderr
    assert "(local scope of /repo)" in result.stderr
    assert "(local scope of /repo) (could not be read)" not in result.stderr


def test_an_entry_moved_to_mcp_json_during_the_check_is_seen(hosts, monkeypatch):
    """Claude Code's config is read first, so a move out of it is seen twice, not missed."""
    _kept_in_user_scope(hosts)
    hosts.put("local", NAME, FOREIGN)
    kept_entries = proxy_mod._kept_entries
    read_text = import_hosts.read_regular_text
    read_config = proxy_mod.read_claude_global_config
    moved: list[bool] = []

    def move_after(read: Any) -> Any:
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                return read(*args, **kwargs)
            finally:  # also when the file is not there yet
                if not moved:
                    moved.append(hosts.drop("local", NAME))
                    hosts.put("project", NAME, FOREIGN)

        return run

    def check(cwd: Path) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(import_hosts, "read_regular_text", move_after(read_text))
            patch.setattr(proxy_mod, "read_claude_global_config", move_after(read_config))
            return kept_entries(cwd)

    monkeypatch.setattr(proxy_mod, "_kept_entries", check)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert moved == [True]
    assert hosts.names("desktop") == {"other": "other-server"}


def test_a_project_that_may_not_be_used_here_does_not_vouch(hosts, monkeypatch):
    hosts.put("desktop", "other", OTHER)
    _linked_worktree(hosts)
    _found_by_claude(monkeypatch)
    hosts.claude_json.write_text(
        json.dumps({"projects": {"/repo": _project(_stm(hosts.config))}}), encoding="utf-8"
    )
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}
    assert "may not be STM" in result.stderr


def test_another_project_does_not_matter_when_the_key_is_known(hosts):
    _kept_in_user_scope(hosts)
    (hosts.root / "project" / ".git").mkdir()
    _set_claude(hosts, projects={"/repo": _project(FOREIGN), "/b": None})
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {}


@pytest.mark.parametrize(
    ("text", "pruned"),
    [
        (None, True),
        ("{}", True),
        ('{"mcpServers": {}}', True),
        ("{broken", False),
        ("[]", False),
        ('{"mcpServers": null}', False),
    ],
)
def test_an_unread_mcp_json_prunes_nothing(hosts, monkeypatch, text, pruned):
    _kept_in_user_scope(hosts)
    _found_by_claude(monkeypatch)
    if text is not None:
        hosts.mcp_json.write_text(text, encoding="utf-8")
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == ({} if pruned else {"other": "other-server"})
    assert ("could not be read in .mcp.json (project))" in result.stderr) is not pruned


@pytest.mark.parametrize("section", ["user", "projects", "slot", "servers"])
def test_a_malformed_section_of_the_claude_config_prunes_nothing(hosts, monkeypatch, section):
    hosts.put("project", NAME, _stm(hosts.config))
    hosts.put("desktop", "other", OTHER)
    _found_by_claude(monkeypatch)
    key = claude_project_key(hosts.root / "project")
    doc: dict[str, Any] = {
        "user": {"mcpServers": None},
        "projects": {"projects": []},
        "slot": {"projects": {key: None}},
        "servers": {"projects": {key: {"mcpServers": []}}},
    }[section]
    hosts.claude_json.write_text(json.dumps(doc), encoding="utf-8")
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}
    where = "Claude Code (user)" if section == "user" else "Claude Code (local scope)"
    assert f"could not be read in {where})" in result.stderr


@pytest.mark.parametrize("client", ["claude", "json"])
def test_an_mcp_json_that_breaks_after_the_registration_is_named(hosts, monkeypatch, client):
    hosts.put("user" if client == "claude" else "project", NAME, _stm(hosts.config))
    hosts.put("desktop", "other", OTHER)
    kept_entries = proxy_mod._kept_entries

    def check(cwd: Path) -> Any:
        hosts.mcp_json.write_text("{broken", encoding="utf-8")
        return kept_entries(cwd)

    monkeypatch.setattr(proxy_mod, "_kept_entries", check)
    result = _init(hosts, "--client", client)
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}
    assert "could not be read in .mcp.json (project))" in result.stderr


@pytest.mark.parametrize("stm", [False, True], ids=["foreign", "stm"])
def test_a_kept_entry_is_checked_in_one_read_of_mcp_json(hosts, monkeypatch, stm):
    hosts.put("user", NAME, _stm(hosts.config))
    hosts.put("project", NAME, _stm(hosts.config) if stm else FOREIGN)
    hosts.put("desktop", "other", OTHER)
    kept_entries = proxy_mod._kept_entries
    read_text = import_hosts.read_regular_text
    reads: list[Path] = []

    def read_then_break(path: Path) -> Any:
        got = read_text(path)
        if path == hosts.mcp_json:
            reads.append(path)
            path.write_text("{broken", encoding="utf-8")
        return got

    def check(cwd: Path) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(import_hosts, "read_regular_text", read_then_break)
            entries = kept_entries(cwd)
        hosts.mcp_json.write_text("{}", encoding="utf-8")
        return entries

    monkeypatch.setattr(proxy_mod, "_kept_entries", check)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == ({} if stm else {"other": "other-server"})
    assert reads == [hosts.mcp_json]


def test_a_claude_config_that_cannot_be_placed_does_not_vouch(hosts, monkeypatch):
    """STM in ``.mcp.json`` alone says nothing about the scopes in that file."""
    hosts.put("project", NAME, _stm(hosts.config))
    hosts.put("desktop", "other", OTHER)
    kept_entries = proxy_mod._kept_entries

    def check(cwd: Path) -> Any:
        monkeypatch.setenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", "https://example.test")
        return kept_entries(cwd)

    monkeypatch.setattr(proxy_mod, "_kept_entries", check)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == {"other": "other-server"}
    assert "may not be STM" in result.stderr


@pytest.mark.parametrize("text", [None, "{broken", '{"x": NaN}'])
def test_an_mcp_json_that_breaks_at_the_prune_prompt_removes_nothing(hosts, monkeypatch, text):
    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_language", lambda: "en")
    monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

    def answer_yes(*_args: Any) -> bool:
        if text is not None:
            hosts.mcp_json.write_text(text, encoding="utf-8")
        return True

    monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", answer_yes)
    _kept_in_user_scope(hosts)
    args = ["init", "--no-validate", "--client", "claude", "--config", str(hosts.config)]
    result = CliRunner().invoke(cli, args, input="\n\n\n")
    assert result.exit_code == 0, result.output
    assert ("other" in hosts.names("desktop")) is (text is not None)
    assert bool(hosts.backups()) is (text is None)


# ------------------------------------- a constant that is not JSON (#1909)


def _add_member(path: Path, value: str) -> None:
    """Add ``"x": value`` to the object in *path*, as text: ``value`` need not be JSON."""
    text = path.read_text(encoding="utf-8")
    path.write_text(f'{text[:-1]}, "x": {value}}}', encoding="utf-8")


@pytest.mark.parametrize(
    ("value", "pruned"),
    [
        ("NaN", False),
        ("Infinity", False),
        ("-Infinity", False),
        ('{"env": {"A": [NaN]}}', False),
        ("1e400", True),
        ('"NaN"', True),
    ],
)
@pytest.mark.parametrize("client", ["claude", "json"])
def test_an_mcp_json_with_a_constant_is_unread(hosts, client, value, pruned):
    """With ``json`` the file holds the only registration; with ``claude`` user scope does too."""
    if client == "claude":
        hosts.put("user", NAME, _stm(hosts.config))
    hosts.put("project", NAME, _stm(hosts.config))
    hosts.put("desktop", "other", OTHER)
    _add_member(hosts.mcp_json, value)
    result = _init(hosts, "--client", client)
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == ({} if pruned else {"other": "other-server"})
    assert bool(hosts.backups()) is pruned
    assert ("could not be read in .mcp.json (project))" in result.stderr) is not pruned


@pytest.mark.parametrize(("value", "pruned"), [("NaN", False), ("1", True)])
def test_a_constant_in_the_env_of_another_server_counts(hosts, value, pruned):
    """That server is not imported, so the import's own refusal is not what is seen."""
    _kept_in_user_scope(hosts)
    hosts.mcp_json.write_text(
        '{"mcpServers": {"x": {"command": "x", "env": {"A": %s}}}}' % value, encoding="utf-8"
    )
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert list(json.loads(hosts.config.read_text(encoding="utf-8"))["upstream_servers"]) == [
        "other"
    ]
    assert hosts.names("desktop") == ({} if pruned else {"other": "other-server"})
    assert bool(hosts.backups()) is pruned
    assert ("could not be read in .mcp.json (project))" in result.stderr) is not pruned


@pytest.mark.parametrize(("value", "pruned"), [("NaN", False), ("1e400", True)])
def test_a_claude_config_with_a_constant_does_not_vouch(hosts, monkeypatch, value, pruned):
    _kept_in_user_scope(hosts)
    hosts.put("project", NAME, _stm(hosts.config))
    _found_by_claude(monkeypatch)
    _add_member(hosts.claude_json, value)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert hosts.names("desktop") == ({} if pruned else {"other": "other-server"})
    assert ("may not be STM" in result.stderr) is not pruned


def test_discovery_still_reads_a_file_with_a_constant(hosts):
    """Only the kept check is strict: a ``.mcp.json`` would vanish here with nothing said."""
    hosts.put("project", "a", OTHER)
    hosts.put("user", "b", OTHER)
    _add_member(hosts.mcp_json, "NaN")
    _add_member(hosts.claude_json, "NaN")
    assert {cand.name for cand in proxy_mod._discover_candidates(Path.cwd())} == {"a", "b"}


# ------------------------------------------------- which entries start STM (#1895)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("mms", True),
        ("memtomem-stm", True),
        ("memtomem-stm-proxy", True),
        ("/opt/bin/mms", True),
        ("mms.exe", True),
        ("MMS.EXE", True),
        ("memtomem-stm.exe", True),
        ("memtomem-stm-proxy.exe", True),
        ("python3 -m memtomem_stm", True),
        ("python.exe -P -m memtomem_stm", True),
        ("python3 -m memtomem_stm.server", True),
        ("python3 -m memtomem_stm.__main__", True),
        ("uv run --directory /x memtomem-stm", True),
        # LTM
        ("memtomem", False),
        ("memtomem-server", False),
        ("python3 -m memtomem", False),
        ("python3 -m memtomem.server", False),
        # a name among another command's arguments
        ("other-server mms", False),
        ("uvx memtomem-stm", False),
        ("uv run python -m memtomem_stm", False),
        # Older releases wrote this one, and their ``mms`` did not serve (#225).
        ("uv run --directory /x mms", False),
        # STM's program doing something else
        ("mms list", False),
        ("mms.exe daemon run", False),
        ("python3 -m memtomem_stm daemon run", False),
        ("python3 -m memtomem_stm.demo_server", False),
        ("uv run --directory /x memtomem-stm list", False),
        # uv stops: ``--help`` is no value for ``--directory``.
        ("uv run --directory --help memtomem-stm", False),
        # Python prints and exits
        ("python3 -V -m memtomem_stm", False),
        ("python3 --help -m memtomem_stm", False),
        ("python3", False),
        # a directory's path, not a program's
        ("/opt/bin/mms/", False),
        ("/opt/bin/mms.exe/", False),
        ("/opt/bin/mms.exe/.", False),
        ("/opt/bin/python3/ -m memtomem_stm", False),
    ],
)
def test_which_command_lines_start_stm(line, expected):
    command, *args = line.split()
    assert proxy_mod._holds_stm({"command": command, "args": args}) is expected


def test_uv_without_a_directory_does_not_start_stm():
    entry = {"command": "uv", "args": ["run", "--directory", "", "memtomem-stm"]}
    assert not proxy_mod._holds_stm(entry)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, True),
        ({"type": "stdio"}, True),
        ({"args": None}, True),
        # Claude Code starts no process for these.
        ({"type": None}, False),
        ({"type": "http"}, False),
        ({"type": "http", "url": "https://example.invalid/mcp"}, False),
    ],
)
def test_which_entry_shapes_start_stm(change, expected):
    assert proxy_mod._holds_stm({"command": "mms", **change}) is expected


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "memtomem-server", "args": []},
        {"command": "python3", "args": ["-V", "-m", "memtomem_stm"]},
        {"type": None, "command": "mms", "args": []},
        {"type": None, "command": "mms.exe", "args": []},
    ],
    ids=["ltm", "python-exits", "null-type", "null-type-exe"],
)
def test_a_kept_entry_that_does_not_start_stm_prunes_nothing(hosts, entry):
    """Each would pass the config check that follows."""
    hosts.put("project", NAME, {**entry, "env": {PATH_VAR: str(hosts.config)}})
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "json")
    assert result.exit_code == 0, result.output
    assert "Kept existing registration" in result.output
    assert hosts.names("user") == {"other": "other-server"}
    assert hosts.backups() == []
    assert "may not be STM" in result.stderr


def test_a_kept_windows_launcher_still_prunes(hosts):
    hosts.put("project", NAME, {**_stm(hosts.config), "command": "mms.exe"})
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "json")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "mms.exe"}
    assert hosts.names("user") == {}


@pytest.mark.parametrize("flags", [["-P"], []], ids=["safe-path", "before-safe-path"])
def test_a_kept_interpreter_with_another_name_still_prunes(hosts, monkeypatch, flags):
    monkeypatch.setattr(sys, "executable", str(hosts.root / "stm-interpreter"))
    command = os.path.abspath(sys.executable)
    entry = {**_stm(hosts.config), "command": command, "args": [*flags, "-m", "memtomem_stm"]}
    hosts.put("project", NAME, entry)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "json")
    assert result.exit_code == 0, result.output
    assert "Kept existing registration" in result.output
    assert hosts.names("user") == {}


@pytest.mark.parametrize("scope", ["user", "project"])
@pytest.mark.parametrize("launcher", ["windows", "interpreter", "null-type"])
def test_a_kept_stm_is_not_imported(hosts, monkeypatch, scope, launcher):
    """STM would start itself as its own upstream."""
    entry = {**_stm(hosts.config), "command": "mms.exe"}
    if launcher == "interpreter":
        monkeypatch.setattr(sys, "executable", str(hosts.root / "stm-interpreter"))
        command = os.path.abspath(sys.executable)
        entry |= {"command": command, "args": ["-m", "memtomem_stm"]}
    hosts.put(scope, NAME, entry)
    if launcher == "null-type":  # an import would drop the type
        hosts.put("user", "gateway", {**entry, "type": None})
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    saved = json.loads(hosts.config.read_text(encoding="utf-8"))["upstream_servers"]
    assert set(saved) == {"other"}
    assert hosts.names(scope)[NAME] in ("mms.exe", "stm") and "other" not in hosts.names("user")
    assert [name for name, _, _ in hosts.backups()] == ["other"]


# ------------------------------------- the kept STM reads another proxy config

UNPROVEN = "is not known to read"


def _init_beside_other(hosts: _Hosts, *flags: str) -> Result:
    hosts.put("user", "other", OTHER)
    result = _init(hosts, *flags)
    assert result.exit_code == 0, result.output
    return result


def _replace_hint(hosts: _Hosts, client: str) -> str:
    argv = ["mms", "register", "--client", client, "--replace-registration"]
    return proxy_mod._shell_join([*argv, "--config", str(hosts.config.resolve())])


@pytest.mark.parametrize(
    ("scope", "client", "where", "replace_with"),
    [
        ("user", "claude", "Claude Code (user)", "claude"),
        ("local", "claude", "Claude Code (local scope)", None),
        ("project", "claude", ".mcp.json (project)", "json"),
        ("project", "json", ".mcp.json (project)", "json"),
    ],
)
def test_a_kept_stm_with_another_config_prunes_nothing(hosts, scope, client, where, replace_with):
    hosts.put(scope, NAME, _stm(hosts.old))
    result = _init_beside_other(hosts, "--client", client)
    assert "Kept existing registration" in result.output
    assert hosts.names("user")["other"] == "other-server"
    assert hosts.backups() == []
    note = result.stderr.split(UNPROVEN, 1)[1]
    assert where in note
    assert PATH_VAR in note
    if replace_with is None:
        assert "--replace-registration" not in note
    else:
        assert _replace_hint(hosts, replace_with) in note
    look = ["mms", "prune", "--all", "--config", str(hosts.config.resolve()), "--dry-run"]
    assert proxy_mod._shell_join(look) in note


def test_one_scope_with_another_config_is_enough_to_prune_nothing(hosts):
    hosts.put("user", NAME, _stm(hosts.config))
    hosts.put("project", NAME, _stm(hosts.old))
    result = _init_beside_other(hosts, "--client", "claude")
    assert "other" in hosts.names("user")
    note = result.output.split(UNPROVEN, 1)[1]
    assert ".mcp.json (project)" in note
    assert "Claude Code (user)" not in note


@pytest.mark.parametrize("client", ["claude", "json", "codex"])
def test_the_offered_replacement_reads_the_new_config(hosts, client):
    if client == "codex":
        hosts.codex_snapshot = {"enabled": True, "transport": _stm(hosts.old)}
    else:
        hosts.put("user" if client == "claude" else "project", NAME, _stm(hosts.old))
    result = _init_beside_other(hosts, "--client", client)
    assert _replace_hint(hosts, client) in result.output
    argv = ["register", "--client", client, "--replace-registration", "--config", str(hosts.config)]
    assert CliRunner().invoke(cli, argv).exit_code == 0
    if client == "codex":
        entry = hosts.codex_snapshot["transport"]
    else:
        entry = hosts._doc("user" if client == "claude" else "project")[2][NAME]
    assert entry["env"][PATH_VAR] == str(hosts.config.resolve())
    assert proxy_mod._reads_proxy_config(entry, hosts.config)


@pytest.mark.parametrize("client", ["json", "codex"])
def test_a_replacement_that_would_keep_a_competing_name_is_not_offered(hosts, client):
    entry = {**STM, "env": {PATH_VAR.lower(): str(hosts.old)}}
    if client == "codex":
        hosts.codex_snapshot = {"enabled": True, "transport": entry}
    else:
        hosts.put("project", NAME, entry)
    result = _init_beside_other(hosts, "--client", client)
    assert "other" in hosts.names("user")
    assert "--replace-registration" not in result.output.split(UNPROVEN, 1)[1]


def test_malformed_arguments_are_not_rendered(hosts):
    """Rendering arguments the decoder nested deeply enough raises ``RecursionError``."""

    class Deep(list[Any]):
        def __repr__(self) -> str:
            raise RecursionError

    hosts.config.write_text("{}", encoding="utf-8")
    entry = {**_stm(hosts.config), "args": [Deep()]}
    assert not proxy_mod._reads_proxy_config(entry, hosts.config)


@pytest.mark.parametrize(
    "change",
    [
        {"args": [1]},
        {
            "command": "uv",
            "args": ["run", "--directory", "/memtomem_stm_proxy", "memtomem-stm"],
        },
    ],
    ids=["number", "names-it"],
)
def test_the_note_says_to_correct_the_arguments(hosts, change):
    """The env is right, and a replacement does not change local scope."""
    hosts.put("local", NAME, {**_stm(hosts.config), **change})
    result = _init_beside_other(hosts, "--client", "claude")
    assert "other" in hosts.names("user")
    assert "make its args a list of strings" in result.stderr


@pytest.mark.parametrize("env", [[], {"OTHER": 1}], ids=["list", "number"])
def test_a_malformed_env_is_not_an_absent_one(hosts, env):
    """Beside the default config, where an entry without ``env`` passes."""
    hosts.config = hosts.root / "home" / ".memtomem" / "stm_proxy.json"
    hosts.put("project", NAME, {**STM, "env": env})
    result = _init_beside_other(hosts, "--client", "json")
    assert "other" in hosts.names("user")
    note = result.stderr.split(UNPROVEN, 1)[1]
    assert "make its env a map of strings" in note
    assert "--replace-registration" not in note


def test_no_prompt_when_the_kept_stm_reads_another_config(hosts, monkeypatch):
    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_language", lambda: "en")
    monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
    asked: list[object] = []
    monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", lambda *a: bool(asked.append(a)))
    hosts.put("project", NAME, _stm(hosts.old))
    hosts.put("user", "other", OTHER)
    args = ["init", "--no-validate", "--client", "json", "--config", str(hosts.config)]
    result = CliRunner().invoke(cli, args, input="\n\n\n")
    assert result.exit_code == 0, result.output
    assert asked == []
    assert UNPROVEN in result.output


@pytest.mark.parametrize("change", [None, "old", "foreign"])
def test_the_kept_entry_is_read_again_after_the_prune_prompt(hosts, monkeypatch, change):
    """It can be edited while the prompt is open; unchanged, a yes still prunes."""
    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_language", lambda: "en")
    monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

    def answer_yes(*_args: Any) -> bool:
        if change is not None:
            hosts.put("project", NAME, _stm(hosts.old) if change == "old" else FOREIGN)
        return True

    monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", answer_yes)
    hosts.put("project", NAME, _stm(hosts.config))
    hosts.put("user", "other", OTHER)
    args = ["init", "--no-validate", "--client", "json", "--config", str(hosts.config)]
    result = CliRunner().invoke(cli, args, input="\n\n\n")
    assert result.exit_code == 0, result.output
    assert ("other" in hosts.names("user")) is (change is not None)
    assert bool(hosts.backups()) is (change is None)
    assert (UNPROVEN in result.stderr) is (change == "old")
    assert ("may not be STM" in result.stderr) is (change == "foreign")


@pytest.mark.parametrize(
    ("written", "inherited", "pruned"),
    [
        ("default", None, True),
        ("default", "", True),
        ("default", "default", True),
        ("default", "old", False),
        ("other", None, False),
        ("other", "other", False),
    ],
)
def test_a_kept_stm_that_names_no_config(hosts, monkeypatch, written, inherited, pruned):
    """It reads what the client passes on, else the default file."""
    paths = {"default": hosts.root / "home" / ".memtomem" / "stm_proxy.json"}
    paths |= {"other": hosts.config, "old": hosts.old}
    hosts.config = paths[written]
    if inherited is not None:
        monkeypatch.setenv(PATH_VAR, str(paths.get(inherited, "")))
    hosts.put("project", NAME, STM)
    result = _init_beside_other(hosts, "--client", "json")
    assert ("other" not in hosts.names("user")) is pruned
    assert (UNPROVEN in result.output) is not pruned


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, True),
        ({"env": None}, False),
        ({"env": []}, False),
        ({"env": {PATH_VAR: 1}}, False),
        ({"env": {PATH_VAR: "<config>", "OTHER": 1}}, False),
        ({"env": {PATH_VAR: ""}}, False),
        ({"env": {PATH_VAR: "stm_proxy.json"}}, False),
        # Windows drops the ``missing/..`` before it opens the path.
        ({"env": {PATH_VAR: "<root>/missing/../stm_proxy.json"}}, sys.platform == "win32"),
        ({"env": {PATH_VAR: "<root>/gone.json"}}, False),
        ({"env": {PATH_VAR: "<config>\0"}}, False),
        ({"env": {PATH_VAR: "<config>", PATH_VAR.lower(): "<root>/old.json"}}, False),
        ({"env": {PATH_VAR: "<config>", "memtomem_stm_proxy": "null"}}, False),
        # Names that Windows upper-cases into the ones settings reads.
        ({"env": {PATH_VAR: "<config>", PATH_VAR.replace("I", "\u0131"): "x"}}, False),
        ({"env": {PATH_VAR: "<config>", "MEMTOMEM_\u017fTM_PROXY": "{}"}}, False),
        ({"args": ["memtomem_\u017ftm_proxy={}", "mms"]}, False),
        ({"env": {PATH_VAR: "~/link.json"}}, True),
        ({"env": {PATH_VAR: "~/link.json", "HOME": "/elsewhere"}}, False),
        ({"env": {PATH_VAR: "./~/link.json", "HOME": "/elsewhere"}}, False),
        ({"env": {PATH_VAR: "~/link.json", "USERNAME": "bob"}}, False),
        ({"env": {PATH_VAR: "~/link.json", "HomePath": "/elsewhere"}}, False),
        ({"env": {PATH_VAR: "<config>", "HOME": "/elsewhere"}}, True),
        ({"args": [f"{PATH_VAR}=/old.json", "mms"]}, False),
        ({"args": None}, True),
        ({"args": "serve"}, False),
        ({"args": [1]}, False),
    ],
)
def test_which_entries_are_shown_to_read_the_config(hosts, monkeypatch, change, expected):
    monkeypatch.chdir(hosts.root)  # where the relative path would name the file
    hosts.config.write_text("{}", encoding="utf-8")
    link = hosts.root / "home" / "link.json"
    os.link(hosts.config, link)

    def fill(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        return value.replace("<config>", str(hosts.config)).replace("<root>", str(hosts.root))

    entry = {**_stm(hosts.config), **change}
    if isinstance(entry["env"], dict):
        entry["env"] = {name: fill(value) for name, value in entry["env"].items()}
    assert proxy_mod._reads_proxy_config(entry, hosts.config) is expected


@pytest.mark.parametrize("name", [PATH_VAR.lower(), "MEMTOMEM_STM_PROXY"])
def test_a_competing_name_in_this_environment_is_not_proof(hosts, monkeypatch, name):
    if sys.platform == "win32" and name != name.upper():
        pytest.skip("the environment folds names on Windows")
    hosts.config.write_text("{}", encoding="utf-8")
    assert proxy_mod._reads_proxy_config(_stm(hosts.config), hosts.config)
    monkeypatch.setenv(name, "null")
    assert not proxy_mod._reads_proxy_config(_stm(hosts.config), hosts.config)


def test_the_note_names_a_competing_variable_of_this_environment(hosts, monkeypatch):
    """No edit of the entry helps while the client inherits it."""
    monkeypatch.setenv("MEMTOMEM_STM_PROXY", "{}")
    hosts.put("project", NAME, _stm(hosts.config))
    result = _init_beside_other(hosts, "--client", "json")
    assert "other" in hosts.names("user")
    assert "This environment sets MEMTOMEM_STM_PROXY," in result.stderr
    # The entry itself is right, so no step names it.
    assert ".mcp.json (project):" not in result.stderr


def test_an_entry_that_is_wrong_too_is_named_beside_the_environment(hosts, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_PROXY", "{}")
    hosts.put("project", NAME, _stm(hosts.old))
    result = _init_beside_other(hosts, "--client", "json")
    assert "This environment sets MEMTOMEM_STM_PROXY," in result.stderr
    assert ".mcp.json (project):" in result.stderr


def test_nothing_is_said_to_be_left_when_the_only_original_was_replaced(hosts, monkeypatch):
    """Replace removed it, the add failed, and ``.mcp.json`` kept another entry."""
    monkeypatch.setattr(proxy_mod, "_pick_imports", lambda candidates: [0])
    monkeypatch.setattr(proxy_mod, "_prompt_mcp_choice", lambda: 1)
    hosts.put("user", NAME, FOREIGN)
    hosts.put("project", NAME, _stm(hosts.old))
    hosts.fails["add"] = 1
    args = ["init", "--no-validate", "--prune-originals", "--config", str(hosts.config)]
    result = CliRunner().invoke(cli, args, input="\n2\n")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {}
    assert hosts.backups() == [(NAME, "claude-user", FOREIGN)]
    assert "were left in place" not in result.output


@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "null-env",
        "old",
        "old-not-restorable",
        "junk",
        "deep",
        "huge-number",
        "empty",
        "http",
        "http-with-command",
        "no-command",
        "empty-command",
        "no-args",
        "null-args",
        "bad-args",
    ],
)
def test_a_kept_codex_entry(hosts, monkeypatch, case):
    exhaust_decoder_on(monkeypatch, DECODER_EXHAUSTED_MARKER)
    hosts.config = hosts.root / "home" / ".memtomem" / "stm_proxy.json"
    transports: dict[str, Any] = {
        "matching": _stm(hosts.config),
        "null-env": {**STM, "env": None, "env_vars": [], "cwd": None},
        "old": _stm(hosts.old),
        "empty": {},
        "old-not-restorable": {**_stm(hosts.old), "cwd": "/somewhere"},
        "http": {"type": "streamable_http", "url": "https://example.invalid/mcp"},
        "http-with-command": {**STM, "type": "streamable_http"},
        "no-command": {"type": "stdio", "args": []},
        "empty-command": {**STM, "command": ""},
        "no-args": {"type": "stdio", "command": "mms"},
        "null-args": {**STM, "args": None},
        "bad-args": {**STM, "args": [1]},
    }
    hosts.codex_snapshot = {
        "junk": "not json",
        "deep": DECODER_EXHAUSTED_MARKER,
        "huge-number": '{"transport": ' + "1" * 5000 + "}",
    }.get(case) or {"enabled": True, "transport": transports[case]}
    digits = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)  # the environment can raise it
    try:
        result = _init_beside_other(hosts, "--client", "codex")
    finally:
        sys.set_int_max_str_digits(digits)
    pruned = case in ("matching", "null-env")
    assert ("other" not in hosts.names("user")) is pruned
    assert (UNPROVEN in result.output) is not pruned
    assert (_replace_hint(hosts, "codex") in result.stderr) is (case == "old")
    by_hand = "codex mcp get memtomem-stm" in result.stderr
    assert by_hand is (not pruned and not case.startswith("old"))


def test_a_kept_codex_entry_that_names_the_config(hosts):
    """``matching`` above is the default file; this one is read from the entry."""
    hosts.codex_snapshot = {"enabled": True, "transport": _stm(hosts.config)}
    result = _init_beside_other(hosts, "--client", "codex")
    assert "other" not in hosts.names("user")
    assert UNPROVEN not in result.output


def test_an_empty_variable_reads_the_default_file(hosts):
    hosts.config = hosts.root / "home" / ".memtomem" / "stm_proxy.json"
    hosts.put("project", NAME, _stm(""))
    result = _init_beside_other(hosts, "--client", "json")
    assert "other" not in hosts.names("user")
    assert UNPROVEN not in result.output


def test_a_link_to_the_same_config_still_prunes(hosts):
    link = hosts.root / "link.json"
    try:
        link.symlink_to(hosts.config)
    except OSError:
        pytest.skip("symlinks are not available")
    hosts.put("project", NAME, _stm(link))
    result = _init_beside_other(hosts, "--client", "json")
    assert "other" not in hosts.names("user")
    assert UNPROVEN not in result.output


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


def test_a_skip_neither_imports_nor_removes_stm(hosts, monkeypatch):
    """The entry is STM's own, whatever the interpreter's file name."""
    monkeypatch.setattr(sys, "executable", str(hosts.root / "stm-interpreter"))
    command, args, env = proxy_mod._registration_command(hosts.config)
    hosts.put("user", NAME, {"command": command, "args": args, "env": env})
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "skip")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {NAME: "stm", "other": "other-server"}
    assert hosts.backups() == []
    saved = json.loads(hosts.config.read_text(encoding="utf-8"))["upstream_servers"]
    assert set(saved) == {"other"}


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
    hosts.put(scope, NAME, _stm(hosts.config))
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


# ------------------------------------- entries that name an ``.exe`` launcher

LTM_EXE: dict[str, Any] = {"type": "stdio", "command": "memtomem-server.exe", "args": []}


def _run(hosts: _Hosts, *args: str) -> Result:
    return CliRunner().invoke(cli, [*args, "--config", str(hosts.config)])


def _save_upstreams(hosts: _Hosts, **entries: dict[str, Any]) -> None:
    servers = {
        name: {"prefix": name, "transport": "stdio", "command": e["command"], "args": e["args"]}
        for name, e in entries.items()
    }
    hosts.config.write_text(json.dumps({"upstream_servers": servers}), encoding="utf-8")


def _upstreams(hosts: _Hosts) -> dict[str, str]:
    servers = json.loads(hosts.config.read_text(encoding="utf-8"))["upstream_servers"]
    return {name: entry["command"] for name, entry in servers.items()}


@pytest.mark.parametrize(
    ("entry", "offered"),
    [
        ({"command": "memtomem-server.exe"}, False),
        ({"command": "C:/Tools/MEMTOMEM-SERVER.EXE"}, False),
        ({"command": "memtomem.exe", "args": ["serve"]}, False),
        ({"command": "mms.exe", "args": ["daemon", "run"]}, False),
        ({"command": "uvx", "args": ["memtomem-server.exe"]}, False),
        ({"command": "memtomem-server.exe.bak"}, True),
        ({"command": "npx", "args": ["--x=memtomem-server.exe"]}, True),
        ({"type": "http", "url": "https://example.invalid/memtomem-server.exe"}, True),
    ],
)
def test_discovery_leaves_out_exe_launchers(hosts, entry, offered):
    """STM reaches LTM on its own, and would run behind itself (#1914)."""
    hosts.put("user", "entry", entry)
    hosts.put("user", "other", OTHER)
    found = [cand.name for cand in proxy_mod._discover_candidates(hosts.root / "project")]
    assert found == (["entry", "other"] if offered else ["other"])


def test_init_does_not_import_ltm_by_its_exe_launcher(hosts):
    hosts.put("user", "ltm", LTM_EXE)
    hosts.put("user", "other", OTHER)
    result = _init(hosts, "--client", "claude")
    assert result.exit_code == 0, result.output
    assert _upstreams(hosts) == {"other": "other-server"}
    assert hosts.names("user") == {"ltm": "memtomem-server.exe", NAME: "stm"}


def test_init_with_only_an_exe_launcher_asks_for_a_server(hosts):
    hosts.put("user", "ltm", LTM_EXE)
    result = CliRunner().invoke(
        cli,
        ["init", "--no-validate", "--client", "skip", "--config", str(hosts.config)],
        input="typed\ntyped\n\ntyped-server\n\n\n\n",
    )
    assert result.exit_code == 0, result.output
    assert _upstreams(hosts) == {"typed": "typed-server"}


def test_add_import_leaves_out_ltm_by_its_exe_launcher(hosts):
    hosts.put("user", "ltm", LTM_EXE)
    hosts.put("user", "other", OTHER)
    _save_upstreams(hosts)
    named = _run(hosts, "add", "--import", "--select", "ltm,other", "--json")
    assert named.exit_code == 1
    assert json.loads(named.stdout)["error"] == "unknown_server"
    assert "STM or its LTM server is left out" in named.stderr
    assert _upstreams(hosts) == {}
    result = _run(hosts, "add", "--import", "--all")
    assert result.exit_code == 0, result.output
    assert _upstreams(hosts) == {"other": "other-server"}
    # Imported before, and selected again by the same script.
    _save_upstreams(hosts, ltm=LTM_EXE, other=OTHER)
    assert _run(hosts, "add", "--import", "--select", "other").exit_code == 0
    assert _run(hosts, "add", "--import", "--select", "ltm").exit_code == 1


def test_prune_leaves_an_imported_ltm_original(hosts):
    hosts.put("user", "ltm", LTM_EXE)
    hosts.put("user", "other", OTHER)
    _save_upstreams(hosts, ltm=LTM_EXE, other=OTHER)
    named = _run(hosts, "prune", "ltm", "other", "--yes")
    assert named.exit_code == 1
    assert "STM or its LTM server, which is not pruned" in named.stderr
    assert set(hosts.names("user")) == {"ltm", "other"}
    result = _run(hosts, "prune", "--all", "--yes")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {"ltm": "memtomem-server.exe"}
    assert _upstreams(hosts) == {"ltm": "memtomem-server.exe", "other": "other-server"}


def test_a_later_server_takes_the_name_of_an_exe_launcher(hosts):
    """The same as after a plain ``memtomem-server``. The project entry asked
    for ``--allow-project-configs`` while it held the name."""
    hosts.put("project", "x", LTM_EXE)
    hosts.put("desktop", "x", OTHER)
    _save_upstreams(hosts)
    result = _run(hosts, "add", "--import", "--select", "x", "--prune")
    assert result.exit_code == 0, result.output
    assert _upstreams(hosts) == {"x": "other-server"}
    assert hosts.names("desktop") == {}
    assert hosts.names("project") == {"x": "memtomem-server.exe"}


def test_a_later_exe_launcher_is_not_reported_as_a_conflict(hosts):
    hosts.put("user", "x", OTHER)
    hosts.put("desktop", "x", LTM_EXE)
    _save_upstreams(hosts, x=OTHER)
    result = _run(hosts, "prune", "--all", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [row["source"] for row in payload["planned"]] == ["Claude Code (user)"]
    assert payload["conflicts"] == []


@pytest.mark.parametrize("command", ["memtomem-server", "memtomem-server.exe"])
def test_a_replaced_ltm_entry_is_not_backed_up(hosts, command):
    """Only an imported original is, and LTM is not imported."""
    hosts.put("project", NAME, {**LTM_EXE, "command": command, "args": ["--custom"]})
    hosts.put("project", "other", OTHER)
    result = _init(hosts, "--client", "json", "--replace-registration", "--allow-project-configs")
    assert result.exit_code == 0, result.output
    assert hosts.names("project") == {NAME: "stm"}
    assert [name for name, _, _ in hosts.backups()] == ["other"]


# ------------------------------------- prune beside another checkout's upstream

RUN: dict[str, Any] = {"type": "stdio", "command": "./run.sh", "args": []}
USER_ROW = {"name": "x", "source": "Claude Code (user)"}
LOCAL_ROW = {"name": "x", "source": "Claude Code (project)"}


def _save_x(hosts: _Hosts, checkout: str | None, stated_by: str = "cwd") -> None:
    """An upstream ``x`` that runs ``./run.sh`` in *checkout*, a directory here."""
    entry: dict[str, Any] = {"prefix": "x", "transport": "stdio", "command": "./run.sh"}
    if checkout is not None:
        path = str((hosts.root / checkout).resolve())
        if stated_by == "cwd":
            entry["cwd"] = path
        else:
            entry["origin"] = {"source": {"kind": "claude-project", "path": path}}
    hosts.config.write_text(json.dumps({"upstream_servers": {"x": entry}}), encoding="utf-8")


def _prune_plan(hosts: _Hosts) -> dict[str, Any]:
    result = _run(hosts, "prune", "--all", "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


@pytest.mark.parametrize("stated_by", ["cwd", "origin"])
def test_prune_leaves_this_checkouts_entry_out_of_another_checkouts_plan(hosts, stated_by):
    """The user entry matches any checkout, and must not vouch for the local one (#1918)."""
    hosts.put("user", "x", RUN)
    hosts.put("local", "x", RUN)
    _save_x(hosts, "elsewhere", stated_by)
    plan = _prune_plan(hosts)
    assert plan["planned"] == [USER_ROW]
    assert plan["conflicts"] == [LOCAL_ROW]


def test_prune_gives_no_manual_step_for_this_checkouts_cursor_entry(hosts):
    hosts.put("user", "x", RUN)
    cursor = hosts.root / "project" / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"x": RUN}}), encoding="utf-8")
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert plan["planned"] == [USER_ROW]
    assert plan["manual"] == []
    assert plan["conflicts"] == [{"name": "x", "source": "Cursor (project)"}]


DESKTOP_ROW = {"name": "x", "source": "Claude Desktop"}
CURSOR_ROW = {"name": "x", "source": "Cursor (project)"}


def _link_cursor_project_to_desktop(hosts: _Hosts) -> None:
    """This checkout's Cursor config is a link to Claude Desktop's, which holds ``x``."""
    hosts.put("desktop", "x", RUN)
    cursor = hosts.root / "project" / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    try:
        cursor.symlink_to(hosts.desktop)
    except OSError:
        pytest.skip("cannot create a symlink here")


def test_prune_leaves_an_entry_alone_that_this_checkout_reads_as_another_server(hosts):
    """One stored entry, read through two sources. Through Claude Desktop it
    matched the upstream and was removed, while the note said the Cursor one
    would not be touched (#1922)."""
    _link_cursor_project_to_desktop(hosts)
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert (plan["planned"], plan["manual"], plan["conflicts"]) == ([], [], [])
    result = _run(hosts, "prune", "--all", "--yes")
    assert result.exit_code == 0, result.output
    assert "No dual-registered upstreams found." in result.output
    assert hosts.names("desktop") == {"x": "./run.sh"}
    assert hosts.backups() == []
    named = _run(hosts, "prune", "x", "--yes")
    assert named.exit_code == 1
    assert "not dual-registered: x" in named.output


def test_prune_still_takes_another_registration_of_the_shared_entrys_name(hosts):
    """Only the registration stored where the conflict is stored is dropped."""
    hosts.put("user", "x", RUN)
    _link_cursor_project_to_desktop(hosts)
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert plan["planned"] == [USER_ROW]
    assert plan["conflicts"] == [CURSOR_ROW]
    result = _run(hosts, "prune", "--all", "--yes")
    assert result.exit_code == 0, result.output
    assert hosts.names("user") == {}
    assert hosts.names("desktop") == {"x": "./run.sh"}
    assert [(name, kind) for name, kind, _ in hosts.backups()] == [("x", "claude-user")]


def test_prune_leaves_alone_an_entry_linked_under_another_case(hosts):
    """Where names fold case, a link to ``DESKTOP.JSON`` reads ``desktop.json``
    and resolves to another string, so the two paths are compared as files."""
    hosts.put("desktop", "x", RUN)
    variant = hosts.desktop.with_name(hosts.desktop.name.upper())
    if not variant.exists():
        pytest.skip("file names do not fold case here")
    cursor = hosts.root / "project" / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    try:
        cursor.symlink_to(variant)
    except OSError:
        pytest.skip("cannot create a symlink here")
    if str(cursor.resolve()) == str(hosts.desktop.resolve()):
        pytest.skip("resolving a path restores its stored case here")
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert (plan["planned"], plan["manual"], plan["conflicts"]) == ([], [], [])
    assert _run(hosts, "prune", "--all", "--yes").exit_code == 0
    assert hosts.names("desktop") == {"x": "./run.sh"}
    assert hosts.backups() == []


def test_prune_leaves_alone_an_entry_read_through_a_hard_link(hosts):
    """Two names of one file resolve to two strings on every platform. A hard
    link is read as one stored entry, which declines a removal."""
    hosts.put("desktop", "x", RUN)
    cursor = hosts.root / "project" / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    try:
        os.link(hosts.desktop, cursor)
    except OSError:
        pytest.skip("cannot create a hard link here")
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert (plan["planned"], plan["manual"], plan["conflicts"]) == ([], [], [])
    assert _run(hosts, "prune", "--all", "--yes").exit_code == 0
    assert hosts.names("desktop") == {"x": "./run.sh"}
    assert hosts.backups() == []


@pytest.mark.parametrize(
    ("verdict", "one_table"),
    [(("yes", None), True), (("unknown", "PermissionError"), True), (("no", None), False)],
)
def test_two_locators_are_one_table_unless_the_files_are_known_to_differ(
    monkeypatch, verdict, one_table
):
    """A file that cannot be compared is not removed from on a guess."""
    asked: list[tuple[Path, Path]] = []

    def alias(first: Path, second: Path) -> tuple[str, str | None]:
        asked.append((first, second))
        return verdict

    monkeypatch.setattr(proxy_mod, "_proxy_config_alias", alias)
    a, b = os.path.abspath("a.json"), os.path.abspath("b.json")
    assert proxy_mod._one_stored_table((a, "mcpServers"), (b, "mcpServers")) is one_table
    assert asked == [(Path(a), Path(b))]
    # Another slot of the same file is another table, and no file is compared.
    assert not proxy_mod._one_stored_table((a, "mcpServers"), (a, "projects", "p", "mcpServers"))
    assert not proxy_mod._one_stored_table((a, "mcpServers"), ())
    assert proxy_mod._one_stored_table((a, "mcpServers"), (a, "mcpServers"))
    assert len(asked) == 1


def test_prune_goes_on_with_a_later_registration_when_the_first_is_left_alone(hosts):
    """The Claude Desktop entry is the first registration and is left alone.
    The entry in ``~/.cursor/mcp.json`` is stored elsewhere and keeps its step."""
    _link_cursor_project_to_desktop(hosts)
    user_cursor = hosts.root / "home" / ".cursor" / "mcp.json"
    user_cursor.parent.mkdir()
    user_cursor.write_text(json.dumps({"mcpServers": {"x": RUN}}), encoding="utf-8")
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert plan["planned"] == []
    assert [(row["name"], row["source"]) for row in plan["manual"]] == [("x", "Cursor (user)")]
    assert plan["conflicts"] == [CURSOR_ROW]
    result = _run(hosts, "prune", "--all", "--yes")
    assert result.exit_code == 0, result.output
    assert "x  [stdio] ./run.sh  — Cursor (user)  (manual)" in result.output
    assert hosts.names("desktop") == {"x": "./run.sh"}
    assert hosts.backups() == []
    assert "Claude Desktop" not in result.output


def test_prune_still_takes_the_desktop_entry_beside_a_separate_cursor_file(hosts):
    """Positive control: two stored entries are two entries, as before."""
    hosts.put("desktop", "x", RUN)
    cursor = hosts.root / "project" / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"x": RUN}}), encoding="utf-8")
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert plan["planned"] == [DESKTOP_ROW]
    assert plan["conflicts"] == [CURSOR_ROW]


def test_prune_gives_no_manual_step_for_a_cursor_entry_read_twice_from_home(hosts, monkeypatch):
    """From ``$HOME``, ``~/.cursor/mcp.json`` is the Cursor user source and
    the Cursor project source. The output gave the step to remove ``x`` from
    it and also said that ``x`` there is a different server (#1922)."""
    home = hosts.root / "home"
    cursor = home / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"x": RUN}}), encoding="utf-8")
    monkeypatch.chdir(home)
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert (plan["planned"], plan["manual"], plan["conflicts"]) == ([], [], [])


def test_prune_keeps_this_checkouts_entry(hosts):
    hosts.put("user", "x", RUN)
    hosts.put("local", "x", RUN)
    _save_x(hosts, "elsewhere")
    doc = json.loads(hosts.config.read_text(encoding="utf-8"))
    local = {"kind": "claude-project", "path": str((hosts.root / "project").resolve())}
    doc["upstream_servers"]["x"]["origin"] = {
        "source": {"kind": "claude-user"},
        "duplicates": [local],
    }
    hosts.config.write_text(json.dumps(doc), encoding="utf-8")
    result = _run(hosts, "prune", "x", "--yes")
    assert result.exit_code == 0, result.output
    assert "another 'x' in Claude Code (project) is a different server" in result.output
    assert hosts.names("user") == {}
    assert hosts.names("local") == {"x": "./run.sh"}
    assert hosts.backups() == [("x", "claude-user", RUN)]
    origin = json.loads(hosts.config.read_text(encoding="utf-8"))["upstream_servers"]["x"]["origin"]
    assert origin["source"]["pruned"] is True
    assert not origin["duplicates"][0].get("pruned")


@pytest.mark.parametrize("checkout", ["project", None])
def test_prune_still_takes_every_entry_that_matches_the_upstream(hosts, checkout):
    """The upstream is of this checkout, or states none and so matches any."""
    hosts.put("user", "x", RUN)
    hosts.put("local", "x", RUN)
    _save_x(hosts, checkout)
    plan = _prune_plan(hosts)
    assert plan["planned"] == [USER_ROW, LOCAL_ROW]
    assert plan["conflicts"] == []


def test_prune_still_takes_a_later_entry_that_states_no_checkout(hosts):
    hosts.put("user", "x", RUN)
    hosts.put("desktop", "x", RUN)
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert plan["planned"] == [USER_ROW, {"name": "x", "source": "Claude Desktop"}]
    assert plan["conflicts"] == []


def test_prune_leaves_out_only_the_entry_that_differs(hosts):
    for scope in ("user", "local", "desktop"):
        hosts.put(scope, "x", RUN)
    _save_x(hosts, "elsewhere")
    result = _run(hosts, "prune", "--all", "--yes", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["pruned"] == [USER_ROW, {"name": "x", "source": "Claude Desktop"}]
    assert payload["conflicts"] == [LOCAL_ROW]
    assert hosts.names("user") == hosts.names("desktop") == {}
    assert hosts.names("local") == {"x": "./run.sh"}


def test_prune_skips_the_name_when_the_first_entry_is_of_this_checkout(hosts):
    """``.mcp.json`` is read before user scope."""
    hosts.put("project", "x", RUN)
    hosts.put("user", "x", RUN)
    _save_x(hosts, "elsewhere")
    plan = _prune_plan(hosts)
    assert plan["planned"] == plan["conflicts"] == []

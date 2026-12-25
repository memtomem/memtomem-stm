"""``mms register --client claude`` when a remove, an add or the fallback fails (#1864).

None of these may end in two registrations, or in none without saying so. The
scripted ``claude`` keeps an entry per scope and answers as 2.1.354 was measured
to: ``get`` finds a name in any scope, ``remove -s user`` and ``add -s user``
touch user scope only, and ``add`` writes its entry well before it exits.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli

NAME = "memtomem-stm"


class _Claude:
    """``claude mcp``: ``fails`` maps a verb to a status or an exception.

    Project scope is the current directory's ``.mcp.json``, which only ``get`` reads.
    """

    def __init__(self) -> None:
        self.scopes: dict[str, set[str]] = {"user": set(), "local": set()}
        self.fails: dict[str, int | Exception] = {}
        self.acts_before_failing = False
        self.after: dict[str, Any] = {}
        self.verbs: list[str] = []

    def __call__(
        self, argv: list[str], timeout: int = 5, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        verb, name = argv[2], argv[3]
        self.verbs.append(verb)
        if verb != "get":  # user scope is the only one STM may change
            assert argv[4:6] == ["-s", "user"], argv
        failure = self.fails.get(verb)
        user = self.scopes["user"]
        rc = 0
        if verb == "get":
            known = [*self.scopes.values(), self._project_scope()]
            rc = 0 if any(name in scope for scope in known) else 1
        elif failure is None or self.acts_before_failing:
            rc = int((name in user) == (verb == "add"))
            (user.add if verb == "add" else user.discard)(name)
        if verb in self.after:
            self.after[verb]()
        if isinstance(failure, Exception):
            raise failure
        return subprocess.CompletedProcess(argv, rc if failure is None else failure, "", "")

    @staticmethod
    def _project_scope() -> set[str]:
        try:
            servers = json.loads(Path(".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
        except (OSError, ValueError, KeyError, TypeError):
            return set()
        return set(servers) if isinstance(servers, dict) else set()


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> _Claude:
    fake = _Claude()
    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake)
    return fake


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "stm_proxy.json"
    path.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return path


def _run(config: Path, how: str = "flag") -> tuple[Result, str]:
    """Run a registration; the text a user is told, wherever it was printed."""
    args = ["register", "--config", str(config)]
    if how == "prompt":  # 1 = Claude Code, then 2 = Replace
        result = CliRunner().invoke(cli, args, input="1\n2\n")
        return result, result.output
    args += ["--client", "claude"]
    if how != "plain":
        args.append("--replace-registration")
    if how != "json":
        result = CliRunner().invoke(cli, args)
        return result, result.output
    result = CliRunner().invoke(cli, [*args, "--json"])
    document = json.loads(result.stdout)
    assert document["ok"] is (result.exit_code == 0)
    return result, result.stderr if result.exit_code == 0 else document["message"]


REPLACING = pytest.mark.parametrize("how", ["flag", "json", "prompt"])
NO_SUCCESS = pytest.mark.parametrize(
    "failure",
    [1, subprocess.TimeoutExpired("claude", 5), PermissionError("x")],
    ids=["status", "timeout", "not-runnable"],
)


# ------------------------------------------------------------ the remove fails


@REPLACING
@NO_SUCCESS
def test_a_remove_without_success_adds_nothing(config, claude, how, failure):
    claude.scopes["user"] = {NAME}
    claude.fails["remove"] = failure
    result, told = _run(config, how)
    assert result.exit_code == 1, result.output
    assert claude.verbs == ["get", "remove"]
    assert not Path(".mcp.json").exists()
    assert "`claude mcp remove` did not report success" in told
    assert "may still be there, and nothing was added" in told
    assert "`claude mcp get memtomem-stm`" in told
    # Not a removal by hand: beside another server's ``mms`` it could end in no STM.
    assert "remove it" not in told
    again = ["mms", "register", "--client", "claude", "--replace-registration"]
    assert proxy_mod._shell_join([*again, "--config", str(config)]) in told


@REPLACING
@pytest.mark.parametrize("name", [NAME, "mms"])
def test_a_remove_without_success_leaves_the_project_file(config, claude, how, name):
    before = json.dumps({"mcpServers": {name: {"command": "legacy"}}}).encode()
    Path(".mcp.json").write_bytes(before)
    claude.scopes["user"] = {NAME}
    claude.fails["remove"] = 1
    result, _ = _run(config, how)
    assert result.exit_code == 1, result.output
    assert claude.verbs == ["get", "remove"]
    assert Path(".mcp.json").read_bytes() == before


@REPLACING
def test_a_registration_in_another_scope_is_not_joined_by_a_second(config, claude, how):
    """No fallback is needed for this one: the add itself would have succeeded."""
    claude.scopes["local"] = {NAME}
    result, told = _run(config, how)
    assert result.exit_code == 1, result.output
    assert claude.scopes == {"user": set(), "local": {NAME}}
    assert not Path(".mcp.json").exists()
    assert "a replacement changes user scope only" in told


# ------------------------------------------------------------ the add is cut short


@pytest.mark.parametrize(
    ("failure", "what"),
    [
        (subprocess.TimeoutExpired("claude", 5), "timed out"),
        (-9, "was killed (status -9)"),
        (PermissionError("x"), "gave no result (PermissionError)"),
    ],
    ids=["timeout", "killed", "os-error"],
)
@pytest.mark.parametrize("written", [True, False], ids=["written", "not-written"])
@pytest.mark.parametrize("how", ["plain", "flag", "json", "prompt"])
def test_an_add_cut_short_does_not_fall_back(config, claude, how, written, failure, what):
    replacing = how != "plain"
    if replacing:
        claude.scopes["user"] = {NAME}
    claude.fails["add"] = failure
    claude.acts_before_failing = written
    result, told = _run(config, how)
    assert result.exit_code == 1, result.output
    assert claude.verbs[-1] == "add"
    assert claude.scopes["user"] == ({NAME} if written else set())
    assert not Path(".mcp.json").exists()
    assert f"`claude mcp add` {what}: " in told
    assert "it is not known whether the new one was added" in told
    assert ("the previous registration was removed" in told) is replacing
    assert "`claude mcp get memtomem-stm`" in told


# ------------------------------------------------- the fallback cannot be used

BROKEN = {
    "json": (b"{broken", "is not valid JSON"),
    "utf8": (b"\xff\xfe{", "is not valid UTF-8"),
    "top-level": (b"[]", "top-level must be a JSON object, got list"),
    "servers": (b'{"mcpServers": []}', "'mcpServers' must be an object, got list"),
    "entry": (b'{"mcpServers": {"memtomem-stm": 1}}', "entry must be an object, got int"),
    "digits": (b'{"n": ' + b"9" * 5000 + b"}", "could not be parsed (ValueError)"),
}


@pytest.fixture
def default_digit_limit():
    """The ``digits`` text is sized against the default; the environment can raise it."""
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(previous)


BAD_ENV = b'{"mcpServers": {"memtomem-stm": {"command": "x", "env": 1}}}'


@REPLACING
@pytest.mark.parametrize("kind", BROKEN)
def test_an_unusable_fallback_refuses_before_the_remove(
    config, claude, how, kind, default_digit_limit
):
    text, cause = BROKEN[kind]
    Path(".mcp.json").write_bytes(text)
    claude.scopes["user"] = {NAME}
    result, told = _run(config, how)
    assert result.exit_code == 1, result.output
    assert claude.verbs == ["get"]
    assert "the existing Claude Code registration was not removed" in told
    assert cause in told
    assert Path(".mcp.json").read_bytes() == text


def test_an_unreadable_fallback_refuses_before_the_remove(config, claude):
    Path(".mcp.json").mkdir()  # not a regular file, on every platform
    claude.scopes["user"] = {NAME}
    result, told = _run(config, "json")
    assert result.exit_code == 1, result.output
    assert claude.verbs == ["get"]
    assert "the existing Claude Code registration was not removed" in told
    assert "could not be read (" in told


@pytest.mark.parametrize("how", ["flag", "prompt"])
def test_only_a_refresh_minds_the_env_of_the_project_entry(config, claude, how):
    """Replace at the prompt keeps that entry, so its ``env`` is never merged."""
    Path(".mcp.json").write_bytes(BAD_ENV)
    claude.scopes["user"] = {NAME}
    result, told = _run(config, how)
    if how == "flag":
        assert result.exit_code == 1, result.output
        assert claude.verbs == ["get"]
        assert "'memtomem-stm.env' must be an object" in told
    else:
        assert result.exit_code == 0, result.output
        assert claude.verbs == ["get", "remove", "add"]
    assert Path(".mcp.json").read_bytes() == BAD_ENV


def test_a_remote_project_entry_does_not_mind_its_env(config, claude):
    """That ``env`` is not merged, so it cannot block the fallback (#1883)."""
    entry = {"type": "http", "url": "https://example.invalid/mcp", "env": 1}
    Path(".mcp.json").write_text(json.dumps({"mcpServers": {NAME: entry}}), encoding="utf-8")
    claude.scopes["user"] = {NAME}
    claude.fails["add"] = 1
    result, _ = _run(config, "flag")
    assert result.exit_code == 0, result.output
    assert claude.verbs == ["get", "remove", "add"]
    after = json.loads(Path(".mcp.json").read_text(encoding="utf-8"))["mcpServers"][NAME]
    assert set(after) == {"command", "args", "env"}
    assert after["env"] == proxy_mod._registration_command(config)[2]


def test_a_first_registration_does_not_mind_an_unusable_fallback(config, claude):
    """Control: it removes nothing, and an add that succeeds never needs the file."""
    Path(".mcp.json").write_bytes(b"{broken")
    result, _ = _run(config, "flag")
    assert result.exit_code == 0, result.output
    assert claude.scopes["user"] == {NAME}


# ----------------------------------------------- the fallback fails afterwards


@pytest.mark.parametrize("how", ["plain", "flag", "json", "prompt"])
@pytest.mark.parametrize("breaks", ["parse", "write", "cwd"])
def test_a_failed_fallback_says_what_is_left(config, claude, monkeypatch, how, breaks):
    replacing = how != "plain"
    if replacing:
        claude.scopes["user"] = {NAME}
    claude.fails["add"] = 1

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("secret-path")

    def break_it() -> None:
        if breaks == "parse":
            Path(".mcp.json").write_bytes(b"{broken")
        elif breaks == "write":
            monkeypatch.setattr(proxy_mod, "atomic_write_text", fail)
        else:
            monkeypatch.setattr(proxy_mod.Path, "cwd", staticmethod(fail))

    claude.after["add"] = break_it
    result, told = _run(config, how)
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1, result.output
    assert claude.scopes["user"] == set()
    assert "this run registered STM nowhere" in told
    assert ("the previous Claude Code registration was already removed" in told) is replacing
    cause = "is not valid JSON" if breaks == "parse" else "could not be written (PermissionError)"
    assert cause in told
    assert "secret-path" not in told


# ------------------------------------------------------- the fallback succeeds


@REPLACING
def test_a_fallback_after_a_remove_says_the_old_registration_is_gone(config, claude, how):
    claude.scopes["user"] = {NAME}
    claude.fails["add"] = 1
    result, told = _run(config, how)
    assert result.exit_code == 0, result.output
    assert NAME in json.loads(Path(".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "the previous user-scope Claude Code registration was removed" in told
    assert "'memtomem-stm' was written to this project's .mcp.json instead" in told


def test_a_fallback_does_not_claim_to_be_the_only_registration(config, claude):
    """An entry that sat in local scope beside the user one is still there."""
    claude.scopes = {"user": {NAME}, "local": {NAME}}
    claude.fails["add"] = 1
    result, told = _run(config, "flag")
    assert result.exit_code == 0, result.output
    assert claude.scopes == {"user": set(), "local": {NAME}}
    assert "previous user-scope Claude Code registration was removed" in told
    assert "only" not in told.split("Note: the previous")[1].splitlines()[0]


def test_a_kept_project_entry_is_not_called_a_registration_of_stm(config, claude):
    Path(".mcp.json").write_text(json.dumps({"mcpServers": {NAME: {"command": "legacy"}}}))
    claude.scopes["user"] = {NAME}
    claude.fails["add"] = 1
    result, told = _run(config, "prompt")
    assert result.exit_code == 0, result.output
    assert "was kept as it is and was not checked" in told
    assert "was written to" not in told


def test_a_first_fallback_does_not_mention_a_removal(config, claude):
    claude.fails["add"] = 1
    result, told = _run(config, "plain")
    assert result.exit_code == 0, result.output
    assert "removed" not in told


@pytest.mark.parametrize("how", ["flag", "json"])
def test_an_alias_entry_keeps_its_own_remedy(config, claude, how):
    """Nothing was removed, so the failed add leaves ``mms`` in the file alone.

    It appears while the add runs: the lookup would have found it before that.
    """
    text = json.dumps({"mcpServers": {"mms": {"command": "mms"}}})
    claude.after["add"] = lambda: Path(".mcp.json").write_text(text, encoding="utf-8")
    claude.fails["add"] = 1
    result, told = _run(config, how)
    assert result.exit_code == 1, result.output
    assert "remove that entry from the file" in told
    assert "registered STM nowhere" not in told

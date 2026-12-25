"""A client's JSON config is not rewritten with ``Infinity`` or ``NaN`` in it (#1876).

``json.loads`` reads ``1e400`` as ``inf`` and accepts the literals ``NaN`` and
``Infinity``; ``json.dumps`` writes all of them back as literals that are not
JSON, and a strict parser then refuses the whole file. Each command that loads
such a file and would write it back leaves it byte for byte as it was, and
reports that as it reports a file it cannot rewrite. A run that changes nothing
in the file keeps its result.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from helpers import set_home
from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli

REASON = "a number STM cannot write as JSON"
UNWRITABLE = pytest.mark.parametrize("number", ["1e400", "-1e400", "NaN", "Infinity"])
WRITABLE = pytest.mark.parametrize("number", ["1e308", "123456789012345678901234567890"])
HOOK_FILES = {"claude": ".claude/settings.json", "cursor": ".cursor/hooks.json"}
JSON_HOSTS = pytest.mark.parametrize("host", sorted(HOOK_FILES))
SERVER = {"command": "some-server", "args": ["serve"]}


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("home", "project"):
        (tmp_path / name).mkdir()
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.chdir(tmp_path / "project")
    monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: tmp_path / "desktop.json")
    return tmp_path


def _mms(*args: str, stdin: str | None = None) -> Result:
    return CliRunner().invoke(cli, list(args), input=stdin)


def _with_number(path: Path, number: str, rest: dict[str, Any] | None = None) -> bytes:
    """Write ``{"n": <number>, ...rest}`` and return the bytes written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tail = json.dumps(rest or {})[1:]
    text = f'{{"n": {number}{", " if rest else ""}{tail}'
    path.write_text(text, encoding="utf-8")
    return path.read_bytes()


def _refused(result: Result, path: Path, before: bytes, *, exit_code: int = 1) -> None:
    assert result.exit_code == exit_code, result.output
    assert path.read_bytes() == before
    assert REASON in result.output
    assert path.name in result.output


# ------------------------------------------------------------- hook settings


@JSON_HOSTS
@UNWRITABLE
@pytest.mark.parametrize("apply", [True, False], ids=["apply", "preview"])
def test_hook_install_does_not_rewrite_the_file(sandbox, host, number, apply):
    path = sandbox / "home" / HOOK_FILES[host]
    before = _with_number(path, number)
    args = ["hook", "install", "--host", host, *(["--apply"] if apply else [])]
    _refused(_mms(*args), path, before)


@JSON_HOSTS
@WRITABLE
def test_hook_install_still_writes_a_number_json_can_carry(sandbox, host, number):
    path = sandbox / "home" / HOOK_FILES[host]
    _with_number(path, number)
    result = _mms("hook", "install", "--host", host, "--apply")
    assert result.exit_code == 0, result.output
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["n"] == json.loads(number)
    assert "hooks" in written


@JSON_HOSTS
@UNWRITABLE
@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_a_hook_command_that_changes_nothing_is_not_refused(sandbox, host, number, command):
    path = sandbox / "home" / HOOK_FILES[host]
    if command == "install":  # already installed, with the number beside the hook
        assert _mms("hook", "install", "--host", host, "--apply").exit_code == 0
        installed = json.loads(path.read_text(encoding="utf-8"))
        before = _with_number(path, number, installed)
    else:  # nothing of STM's to remove
        before = _with_number(path, number)
    for flags in ([], ["--apply"]):
        result = _mms("hook", command, "--host", host, *flags)
        assert result.exit_code == 0, result.output
        assert path.read_bytes() == before


@JSON_HOSTS
@UNWRITABLE
def test_an_unchanged_plan_carries_the_text_it_read(sandbox, host, number):
    """The commands do not read ``new_text`` then; the plan must still be whole."""
    from memtomem_stm.cli.hook_hosts import plan_install, plan_uninstall

    path = sandbox / "home" / HOOK_FILES[host]
    command = f"memtomem-stm hook --host {host}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    installed = plan_install(host, command).new_text
    text = installed.replace("{", '{  "n": ' + number + ",", 1)  # not as STM formats it
    path.write_text(text, encoding="utf-8")
    again = plan_install(host, command)
    assert (again.changed, again.new_text) == (False, text)
    bare = '{  "n": ' + number + "}"
    path.write_text(bare, encoding="utf-8")
    nothing = plan_uninstall(host)
    assert (nothing.changed, nothing.new_text) == (False, bare)


@JSON_HOSTS
@pytest.mark.parametrize("apply", [True, False], ids=["apply", "preview"])
def test_an_uninstall_that_only_drops_an_empty_list_is_refused(sandbox, host, apply):
    """No hook of STM's is found, but the file would still be rewritten."""
    path = sandbox / "home" / HOOK_FILES[host]
    event = "PostToolUse" if host == "claude" else "postToolUse"
    before = _with_number(path, "1e400", {"hooks": {event: []}})
    args = ["hook", "uninstall", "--host", host, *(["--apply"] if apply else [])]
    _refused(_mms(*args), path, before)


# ------------------------------------------------------------------ .mcp.json


@pytest.fixture
def config(sandbox: Path) -> Path:
    path = sandbox / "stm_proxy.json"
    path.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
    return path


@UNWRITABLE
def test_register_does_not_rewrite_mcp_json(config, number):
    before = _with_number(Path(".mcp.json"), number)
    _refused(
        _mms("register", "--client", "json", "--config", str(config)), Path(".mcp.json"), before
    )


def test_register_json_reports_the_reason(config):
    before = _with_number(Path(".mcp.json"), "1e400")
    result = _mms("register", "--client", "json", "--config", str(config), "--json")
    assert result.exit_code == 1, result.output
    assert Path(".mcp.json").read_bytes() == before
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert REASON in document["message"] and ".mcp.json" in document["message"]


@WRITABLE
def test_register_still_writes_a_number_json_can_carry(config, number):
    _with_number(Path(".mcp.json"), number)
    result = _mms("register", "--client", "json", "--config", str(config))
    assert result.exit_code == 0, result.output
    written = json.loads(Path(".mcp.json").read_text(encoding="utf-8"))
    assert written["n"] == json.loads(number)
    assert "memtomem-stm" in written["mcpServers"]


@UNWRITABLE
def test_a_kept_entry_is_not_refused(config, number):
    kept = {"mcpServers": {"memtomem-stm": {"command": "memtomem-stm"}}}
    before = _with_number(Path(".mcp.json"), number, kept)
    result = _mms("register", "--client", "json", "--config", str(config))
    assert result.exit_code == 0, result.output
    assert Path(".mcp.json").read_bytes() == before


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_init_stops_at_the_registration_with_the_config_saved(sandbox, resume, as_json):
    path = sandbox / "stm_proxy.json"
    args = ["init", "--client", "json", "--config", str(path)]
    if resume:
        saved = {"enabled": True, "upstream_servers": {}}
        path.write_text(json.dumps(saved), encoding="utf-8")
        args.append("--resume")
    else:
        args += ["--demo", "--no-validate"]
    before = _with_number(Path(".mcp.json"), "1e400")
    result = _mms(*args, *(["--json"] if as_json else []))
    assert result.exit_code == 1, result.output
    assert Path(".mcp.json").read_bytes() == before
    told = json.loads(result.stdout)["message"] if as_json else result.output
    assert REASON in told
    assert "upstream_servers" in json.loads(path.read_text(encoding="utf-8"))


class _Claude:
    """``claude mcp`` with one user-scope registration; ``add`` fails."""

    def __init__(self) -> None:
        self.verbs: list[str] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.verbs.append(argv[2])
        return subprocess.CompletedProcess(argv, 1 if argv[2] == "add" else 0, "", "")


def test_a_replacement_removes_nothing_when_the_fallback_cannot_be_written(config, monkeypatch):
    claude = _Claude()
    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", claude)
    before = _with_number(Path(".mcp.json"), "1e400")
    args = ["register", "--client", "claude", "--replace-registration", "--config", str(config)]
    result = _mms(*args)
    assert result.exit_code == 1, result.output
    assert "remove" not in claude.verbs
    assert Path(".mcp.json").read_bytes() == before
    assert REASON in result.output


def test_replace_at_the_prompt_beside_a_kept_entry_goes_on_as_before(config, monkeypatch):
    """The fallback would keep that entry and write nothing, so nothing refuses."""
    claude = _Claude()
    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", claude)
    kept = {"mcpServers": {"memtomem-stm": {"command": "memtomem-stm"}}}
    before = _with_number(Path(".mcp.json"), "1e400", kept)
    result = _mms("register", "--config", str(config), stdin="1\n2\n")
    assert result.exit_code == 0, result.output
    assert claude.verbs[-2:] == ["remove", "add"]
    assert Path(".mcp.json").read_bytes() == before


# ------------------------------------------------- Claude Desktop: prune, eject


def _import_from_desktop(sandbox: Path, number: str | None, *flags: str) -> tuple[Result, bytes]:
    """``mms init`` importing ``srv`` from a Desktop config that may hold *number*."""
    desktop = sandbox / "desktop.json"
    servers = {"mcpServers": {"srv": SERVER}}
    if number is None:
        desktop.write_text(json.dumps(servers), encoding="utf-8")
    else:
        _with_number(desktop, number, servers)
    before = desktop.read_bytes()
    args = ["init", "--no-validate", "--client", "json", "--config", str(sandbox / "stm.json")]
    return _mms(*args, *flags, stdin="all\n\n"), before


@UNWRITABLE
def test_init_prune_warns_and_leaves_the_desktop_config(sandbox, number):
    result, before = _import_from_desktop(sandbox, number, "--prune-originals")
    _refused(result, sandbox / "desktop.json", before, exit_code=0)
    assert "could not remove 1 direct registration(s)" in result.output
    saved = json.loads((sandbox / "stm.json").read_text(encoding="utf-8"))
    assert saved["upstream_servers"]["srv"]["origin"]["source"]["pruned"] is False


def test_add_import_prune_warns_and_leaves_the_desktop_config(sandbox, config):
    desktop = sandbox / "desktop.json"
    before = _with_number(desktop, "1e400", {"mcpServers": {"srv": SERVER}})
    result = _mms("add", "--import", "--all", "--prune", "--config", str(config))
    _refused(result, desktop, before, exit_code=0)
    assert "srv" in json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]


@UNWRITABLE
def test_prune_does_not_rewrite_the_desktop_config(sandbox, number):
    result, before = _import_from_desktop(sandbox, number)
    assert result.exit_code == 0, result.output
    pruned = _mms("prune", "--all", "--yes", "--config", str(sandbox / "stm.json"))
    _refused(pruned, sandbox / "desktop.json", before)


@WRITABLE
def test_prune_still_rewrites_a_number_json_can_carry(sandbox, number):
    result, _before = _import_from_desktop(sandbox, number, "--prune-originals")
    assert result.exit_code == 0, result.output
    written = json.loads((sandbox / "desktop.json").read_text(encoding="utf-8"))
    assert written == {"n": json.loads(number), "mcpServers": {}}


@UNWRITABLE
def test_eject_does_not_rewrite_mcp_json(sandbox, number):
    project = Path(".mcp.json")
    project.write_text(json.dumps({"mcpServers": {"srv": SERVER}}), encoding="utf-8")
    args = ["init", "--no-validate", "--client", "skip", "--allow-project-configs"]
    result = _mms(*args, "--config", str(sandbox / "stm.json"), stdin="all\n\n")
    assert result.exit_code == 0, result.output
    before = _with_number(project, number, {"mcpServers": {}})  # the original is gone
    ejected = _mms("eject", "srv", "--yes", "--config", str(sandbox / "stm.json"))
    _refused(ejected, project, before)
    saved = json.loads((sandbox / "stm.json").read_text(encoding="utf-8"))
    assert "srv" in saved["upstream_servers"]


def test_an_entry_that_holds_the_only_such_number_is_still_pruned(sandbox):
    """The rule is about the text to write, and that text no longer has the number.

    What becomes of the number in STM's own records is #1887.
    """
    desktop = sandbox / "desktop.json"
    text = '{"mcpServers": {"srv": {"command": "some-server", "timeout": 1e400}}}'
    desktop.write_text(text, encoding="utf-8")
    args = ["init", "--no-validate", "--client", "json", "--prune-originals"]
    result = _mms(*args, "--config", str(sandbox / "stm.json"), stdin="all\n\n")
    assert result.exit_code == 0, result.output
    assert json.loads(desktop.read_text(encoding="utf-8")) == {"mcpServers": {}}


@UNWRITABLE
def test_eject_does_not_rewrite_the_desktop_config(sandbox, number):
    result, _before = _import_from_desktop(sandbox, None, "--prune-originals")
    assert result.exit_code == 0, result.output
    desktop = sandbox / "desktop.json"
    assert json.loads(desktop.read_text(encoding="utf-8")) == {"mcpServers": {}}
    before = _with_number(desktop, number, {"mcpServers": {}})
    ejected = _mms("eject", "srv", "--yes", "--config", str(sandbox / "stm.json"))
    _refused(ejected, desktop, before)
    saved = json.loads((sandbox / "stm.json").read_text(encoding="utf-8"))
    assert "srv" in saved["upstream_servers"]  # still registered behind STM

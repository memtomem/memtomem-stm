"""A host write whose destination is the proxy config itself is refused (#1636).

``eject`` restores, ``init``/``register`` JSON registrations and the Claude
Desktop prune each write a host config file STM picks. When that file is the
proxy config — named directly, through a symlink, or by a case variant — the
write used to merge an ``mcpServers`` block into ``stm_proxy.json`` and exit 0.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import memtomem_stm.cli.proxy as proxy_module
from memtomem_stm.cli.proxy import cli
from helpers import set_home

ALIAS = "is the proxy config"

needs_symlink = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symlink needs a privilege on Windows"
)


def _proxy_config_alias_error(dest: Path, proxy_config: Path) -> str | None:
    # Imported per call so the CLI tests below still collect (and fail) on a
    # tree without the helper.
    from memtomem_stm.cli.proxy import _proxy_config_alias_error as helper

    return helper(dest, proxy_config)


def _config_doc() -> dict:
    return {
        "enabled": True,
        "upstream_servers": {"sv": {"prefix": "sv", "command": "echo", "args": []}},
    }


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    set_home(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY", raising=False)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    return tmp_path


@pytest.fixture
def config(home) -> Path:
    path = home / "stm_proxy.json"
    path.write_text(json.dumps(_config_doc(), indent=2), encoding="utf-8")
    return path


def _upstreams(path: Path) -> dict:
    return json.loads(path.read_text())["upstream_servers"]


# ------------------------------------------------------------------ the helper


def test_helper_same_path(config):
    message = _proxy_config_alias_error(config, config)
    assert message is not None and str(config) in message


@needs_symlink
def test_helper_symlink_and_symlinked_parent(config, home):
    link = home / "link.json"
    link.symlink_to(config)
    assert _proxy_config_alias_error(link, config) is not None
    linked_dir = home / "linked_dir"
    linked_dir.symlink_to(home, target_is_directory=True)
    assert _proxy_config_alias_error(linked_dir / config.name, config) is not None


@needs_symlink
def test_helper_dangling_symlink_to_an_absent_config(home):
    absent = home / "not-yet.json"
    link = home / "link.json"
    link.symlink_to(absent)
    assert _proxy_config_alias_error(link, absent) is not None


def test_helper_expands_tilde_like_the_writer(config):
    # ``atomic_write_text`` expands ``~``; the check must see the same file.
    assert _proxy_config_alias_error(Path("~") / config.name, config) is not None


def test_helper_refuses_a_hard_link(config, home):
    hard = home / "hard.json"
    os.link(config, hard)
    assert _proxy_config_alias_error(hard, config) is not None


def test_helper_refuses_a_case_variant_even_when_absent(home):
    # Refused on every filesystem: on a case-insensitive one the two names are
    # one entry, and the check cannot stat an entry that does not exist yet.
    assert _proxy_config_alias_error(home / ".MCP.JSON", home / ".mcp.json") is not None


def test_helper_passes_existing_case_variants_that_are_distinct_files(home):
    # Both exist and are different files (case-sensitive filesystem): the
    # name fallback is only for when identity cannot be compared.
    lower = home / ".mcp.json"
    lower.write_text("{}")
    upper = home / ".MCP.JSON"
    if upper.exists():
        pytest.skip("case-insensitive filesystem: the two names are one file")
    upper.write_text("{}")
    assert _proxy_config_alias_error(upper, lower) is None


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that apply to the running user",
)
def test_helper_refuses_when_the_destination_cannot_be_stat_ed(config, home):
    # A real stat-level failure: ``Path.exists`` would answer False here and
    # the old check let the write through.
    locked = home / "locked"
    locked.mkdir()
    (locked / ".mcp.json").write_text("{}")
    locked.chmod(0)
    try:
        message = _proxy_config_alias_error(locked / ".mcp.json", config)
    finally:
        locked.chmod(0o700)
    assert message is not None and "cannot tell whether" in message
    assert "PermissionError" in message


@needs_symlink
def test_helper_refuses_a_symlink_loop(config, home):
    # Python 3.13+ ``resolve`` no longer raises on a loop; the stat does.
    loop = home / "proj" / ".mcp.json"
    loop.symlink_to(loop)
    message = _proxy_config_alias_error(loop, config)
    assert message is not None and "cannot tell whether" in message


def test_helper_passes_a_same_named_file_under_a_directory_not_yet_made(home):
    # An existing directory and an absent one are not one directory, so a
    # destination under a new directory is not the proxy config.
    config = home / "a" / ".mcp.json"
    config.parent.mkdir()
    config.write_text("{}")
    assert _proxy_config_alias_error(home / "newdir" / ".MCP.JSON", config) is None


def test_helper_passes_distinct_files(config, home):
    other = home / "proj" / ".mcp.json"
    assert _proxy_config_alias_error(other, config) is None
    other.write_text("{}")
    assert _proxy_config_alias_error(other, config) is None


# ----------------------------------------------------------------------- eject


def _eject(target: str, config: Path, *extra: str):
    args = ["eject", "sv", "--yes", "--json", "--config", str(config), "--to", target, *extra]
    return CliRunner().invoke(cli, args)


def _assert_eject_refused(result, config: Path, before: bytes) -> None:
    assert result.exit_code != 0, result.output
    document = json.loads(result.stdout)
    # Refused when the plan is made (#1648), so reported as every plan-time
    # refusal is: a plan error, never offered for consent or written.
    [row] = document["plan"]
    assert ALIAS in row["error"], result.output
    assert row["target"] is None and row["write"] is None
    assert document["failed"] == []
    # The manual step must not be "paste it into that same file" (#1636).
    assert "correct the entry's recorded origin, or pass --to when it has none" in row["error"]
    assert "mcpServers" not in row["error"], row["error"]
    assert config.read_bytes() == before


def test_eject_keep_into_the_config_itself_is_refused(config):
    # The issue's measured form.
    before = config.read_bytes()
    result = _eject(f"mcp-json:{config}", config, "--keep")
    _assert_eject_refused(result, config, before)


@needs_symlink
def test_eject_through_a_symlink_is_refused(config, home):
    link = home / "proj" / ".mcp.json"
    link.symlink_to(config)
    before = config.read_bytes()
    result = _eject(f"mcp-json:{link}", config)
    _assert_eject_refused(result, config, before)
    assert "sv" in _upstreams(config)


def test_eject_without_keep_keeps_the_upstream_when_the_entry_is_already_there(config):
    # A matching ``mcpServers`` entry already in the proxy config (e.g. left by
    # an aliased restore before #1636) takes eject's skip-write path, which
    # verifies against that same file. It must not remove the upstream.
    # The entry is the exact restore payload, so verification would pass.
    doc = json.loads(config.read_text())
    doc["mcpServers"] = {"sv": {"type": "stdio", "command": "echo"}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    before = config.read_bytes()
    result = _eject(f"mcp-json:{config}", config)
    _assert_eject_refused(result, config, before)
    assert "sv" in _upstreams(config)


def test_eject_to_claude_user_when_claude_config_is_the_proxy_config(config, monkeypatch):
    # Claude Code's global config is the proxy config and already holds the
    # restore payload: the skip-write path would verify against the proxy
    # config itself and drop the upstream.
    doc = json.loads(config.read_text())
    doc["mcpServers"] = {"sv": {"type": "stdio", "command": "echo"}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    monkeypatch.setattr(proxy_module, "claude_global_config", lambda: config)
    before = config.read_bytes()
    result = _eject("claude-user", config)
    _assert_eject_refused(result, config, before)
    assert "sv" in _upstreams(config)


def test_eject_text_mode_does_not_tell_the_user_to_paste_into_the_proxy_config(config):
    args = ["eject", "sv", "--yes", "--keep", "--config", str(config), "--to", f"mcp-json:{config}"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0, result.output
    assert "is the proxy config" in result.output
    # ``--to`` is offered only with the recorded-origin caveat: it does not
    # override a usable origin.
    assert "correct the entry's recorded origin, or pass --to when it has none" in result.output
    assert "add under mcpServers" not in result.output


def test_helper_passes_an_absent_case_variant_of_an_existing_config(home):
    # Case-sensitive filesystem only: there, ``.mcp.json`` is absent while
    # ``.MCP.JSON`` exists, so they are different entries.
    config = home / ".MCP.JSON"
    config.write_text("{}")
    if (home / ".mcp.json").exists():
        pytest.skip("case-insensitive filesystem: the two names are one file")
    assert _proxy_config_alias_error(home / ".mcp.json", config) is None


def test_eject_checks_the_literal_recorded_origin_path_too(home, monkeypatch):
    # The recorded origin is ``~/host.json``. The writer would expand it to
    # $HOME/host.json (absent, distinct), but the verify opens it as written,
    # relative to the cwd — ``proj/~/host.json``, which is the proxy config
    # and already holds the restore payload. Skip-write + verify would then
    # drop the upstream.
    literal_dir = home / "proj" / "~"
    literal_dir.mkdir()
    config = literal_dir / "host.json"
    doc = _config_doc()
    doc["upstream_servers"]["sv"]["origin"] = {
        "source": {"kind": "mcp-json", "path": "~/host.json"}
    }
    doc["mcpServers"] = {"sv": {"type": "stdio", "command": "echo"}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["eject", "sv", "--yes", "--json", "--config", str(config)])
    assert result.exit_code != 0, result.output
    [row] = json.loads(result.stdout)["plan"]
    assert ALIAS in row["error"], result.output
    assert "sv" in _upstreams(config)
    assert config.read_bytes() == before


def test_eject_to_a_distinct_file_still_restores(config, home):
    # Positive control: the guard does not touch a real host file.
    target = home / "proj" / ".mcp.json"
    result = _eject(f"mcp-json:{target}", config, "--keep")
    assert result.exit_code == 0, result.output
    assert "sv" in json.loads(target.read_text())["mcpServers"]


# ---------------------------------------------------------- init / register json


@needs_symlink
def test_init_resume_json_through_a_symlinked_mcp_json_is_refused(config, home):
    (home / "proj" / ".mcp.json").symlink_to(config)
    before = config.read_bytes()
    args = ["init", "--resume", "--client", "json", "--config", str(config)]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert config.read_bytes() == before


@needs_symlink
def test_init_resume_json_reports_the_alias_as_the_json_message(config, home):
    (home / "proj" / ".mcp.json").symlink_to(config)
    before = config.read_bytes()
    args = ["init", "--resume", "--client", "json", "--config", str(config), "--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    assert ALIAS in json.loads(result.stdout)["message"]
    assert config.read_bytes() == before


def test_register_json_into_a_distinct_mcp_json_still_writes(config, home):
    # Positive control for the writer guard.
    result = CliRunner().invoke(cli, ["register", "--client", "json", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "memtomem-stm" in json.loads((home / "proj" / ".mcp.json").read_text())["mcpServers"]


def test_init_resume_json_with_the_config_as_the_mcp_json_is_refused(home):
    # No symlink: the proxy config is ``./.mcp.json`` itself (runs on Windows too).
    config = home / "proj" / ".mcp.json"
    config.write_text(json.dumps(_config_doc(), indent=2), encoding="utf-8")
    before = config.read_bytes()
    args = ["init", "--resume", "--client", "json", "--config", str(config), "--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    assert ALIAS in json.loads(result.stdout)["message"]
    assert config.read_bytes() == before


def test_an_unresolvable_destination_is_refused_not_a_traceback(config, monkeypatch):
    # A symlink loop raises RuntimeError from ``resolve`` before Python 3.13;
    # forced here so the outcome does not depend on the interpreter.
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self.name == ".mcp.json":
            raise RuntimeError("Symlink loop")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    args = ["init", "--resume", "--client", "json", "--config", str(config), "--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    message = json.loads(result.stdout)["message"]
    assert "cannot tell whether" in message and "RuntimeError" in message
    assert result.exception is None or isinstance(result.exception, SystemExit)


# ------------------------------------------------------------- desktop prune


def _seed_desktop_row(config: Path) -> None:
    # The Desktop config is the proxy config, which also lists ``sv`` under
    # ``mcpServers`` — so discovery finds a Desktop row to prune.
    doc = json.loads(config.read_text())
    doc["mcpServers"] = {"sv": {"command": "echo", "args": []}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _prune_json(config: Path, *flags: str):
    return CliRunner().invoke(cli, ["prune", "--all", *flags, "--json", "--config", str(config)])


def _assert_prune_held(config: Path, home: Path, before: bytes, source: str) -> None:
    """The aliased row is a manual row with the alias step, in the plan and the run (#1715).

    Not "edit the Desktop config": that file is the proxy config (#1636). And
    not planned: the real run would refuse it, so the preview must not list it.
    """
    preview = _prune_json(config, "--dry-run")
    assert preview.exit_code == 0, preview.output
    plan = json.loads(preview.stdout)
    assert plan["planned"] == [], plan
    [held] = plan["manual"]
    assert (held["name"], held["source"]) == ("sv", source), held
    assert "give the two separate files" in held["hint"], held
    result = _prune_json(config, "--yes")
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is True, document
    assert document["pruned"] == [] and document["failed"] == [], document
    assert document["manual"] == [held], document
    assert config.read_bytes() == before
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_import_without_prune_does_not_tell_the_user_to_edit_the_proxy_config(
    config, home, monkeypatch
):
    # Import only (no --prune, no TTY): the "still registered" note must not
    # send the user to edit the Desktop config when it is the proxy config.
    doc = json.loads(config.read_text())
    doc["mcpServers"] = {"dv": {"command": "echo", "args": ["dv"]}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    result = CliRunner().invoke(cli, ["add", "--from-clients", "--all", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "dv" in _upstreams(config)  # the import itself ran
    assert "give the two separate files" in result.output
    assert "remove 'dv' under mcpServers" not in result.output


def test_prune_text_mode_does_not_tell_the_user_to_edit_the_proxy_config(config, home, monkeypatch):
    _seed_desktop_row(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "(manual)" in result.output
    assert "give the two separate files" in result.output
    assert "remove 'sv' under mcpServers" not in result.output
    assert "remove the (manual) rows by hand" not in result.output


def test_prune_from_a_desktop_config_that_is_the_proxy_config_is_refused(config, home, monkeypatch):
    _seed_desktop_row(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    _assert_prune_held(config, home, config.read_bytes(), "Claude Desktop")


@needs_symlink
def test_prune_from_a_desktop_config_symlinked_to_the_proxy_config_is_refused(
    config, home, monkeypatch
):
    _seed_desktop_row(config)
    desktop = home / "desktop" / "claude_desktop_config.json"
    desktop.parent.mkdir()
    desktop.symlink_to(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: desktop)
    _assert_prune_held(config, home, config.read_bytes(), "Claude Desktop")


# --------------------------------------------- routes the earlier tests missed


def test_eject_into_a_directory_not_yet_made_still_restores(home):
    # Regression guard: a same-named destination under a new directory is not
    # the proxy config, and the writer creates the directory.
    config = home / "a" / ".mcp.json"
    config.parent.mkdir()
    config.write_text(json.dumps(_config_doc(), indent=2), encoding="utf-8")
    target = home / "newdir" / ".mcp.json"
    result = _eject(f"mcp-json:{target}", config, "--keep")
    assert result.exit_code == 0, result.output
    assert "sv" in json.loads(target.read_text())["mcpServers"]


def test_register_claude_fallback_to_the_config_as_mcp_json_is_refused(home, monkeypatch):
    # The second `_write_mcp_json_for_stm` call site: Claude registration
    # fails and falls back to ./.mcp.json, which is the proxy config.
    config = home / "proj" / ".mcp.json"
    config.write_text(json.dumps(_config_doc(), indent=2), encoding="utf-8")
    monkeypatch.setattr(proxy_module, "_registered_name", lambda *a, **k: None)
    monkeypatch.setattr(
        proxy_module, "_register_with_claude_code", lambda *a, **k: (False, "not_installed")
    )
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["register", "--client", "claude", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert "falling back to .mcp.json" in result.output  # the fallback was reached
    assert ALIAS in result.output
    assert config.read_bytes() == before


def test_add_from_clients_with_prune_refuses_the_aliased_desktop_row(config, home, monkeypatch):
    doc = json.loads(config.read_text())
    doc["mcpServers"] = {"dv": {"command": "echo", "args": ["dv"]}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    result = CliRunner().invoke(
        cli, ["add", "--from-clients", "--all", "--prune", "--config", str(config)]
    )
    assert "dv" in _upstreams(config)  # the import itself ran
    assert "dv" in json.loads(config.read_text())["mcpServers"]  # nothing pruned
    assert ALIAS in result.output
    assert "give the two separate files" in result.output
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_eject_to_claude_desktop_write_branch_is_refused(config, monkeypatch):
    # No entry yet in the aliased Desktop config: the write branch, not skip-write.
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    before = config.read_bytes()
    result = _eject("claude-desktop", config, "--keep")
    _assert_eject_refused(result, config, before)


@pytest.mark.parametrize("kind", ["claude-user", "claude-project"])
def test_eject_to_claude_code_write_branch_never_runs_the_claude_cli(config, monkeypatch, kind):
    calls: list[list[str]] = []
    monkeypatch.setattr(proxy_module, "claude_global_config", lambda: config)
    monkeypatch.setattr(
        proxy_module, "_run_claude_mcp", lambda cmd, *a, **k: calls.append(list(cmd))
    )
    before = config.read_bytes()
    result = _eject(kind, config, "--keep")
    _assert_eject_refused(result, config, before)
    assert calls == []


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that apply to the running user",
)
def test_eject_hint_for_an_undecidable_target_does_not_claim_an_alias(config, home):
    # Through the CLI, eject's own pre-check already stops on an unreadable
    # target before any write, so the hint wording is pinned at unit level.
    locked = home / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        hint = proxy_module._eject_failure_hint(
            "sv", "mcp-json", str(locked / ".mcp.json"), {"command": "echo"}, config
        )
    finally:
        locked.chmod(0o700)
    assert "STM cannot tell whether" in hint
    assert "mcpServers" not in hint


# ------------------------------------------- writes the claude CLI makes (#1648)


class _FakeClaude:
    """Stands in for ``_run_claude_mcp``: records argv, answers by verb."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.rc = {"get": 1, "add": 0, "remove": 0}

    def __call__(self, cmd, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN204
        import subprocess

        self.calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, self.rc.get(cmd[2], 0), "", "")

    def verbs(self) -> list[str]:
        return [cmd[2] for cmd in self.calls]


@pytest.fixture
def fake_claude(monkeypatch) -> _FakeClaude:
    fake = _FakeClaude()
    monkeypatch.setattr(proxy_module, "_run_claude_mcp", fake)
    return fake


def _write_doc(path: Path, **extra) -> Path:
    doc = _config_doc()
    doc.update(extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


_SV = {"sv": {"command": "echo", "args": []}}


def _prune_config(home: Path, scope: str) -> Path:
    """A proxy config that is also the file the prune writer for ``scope`` edits.

    Discovery reads it for real (no seam patched), so the row exists the way
    it does for an operator.
    """
    if scope == "user":
        return _write_doc(home / ".claude.json", mcpServers=_SV)
    if scope == "local":
        # The key discovery derives (forward slashes on Windows too).
        key = proxy_module.claude_project_key(home / "proj")
        assert key is not None
        return _write_doc(home / ".claude.json", projects={key: {"mcpServers": _SV}})
    return _write_doc(home / "proj" / ".mcp.json", mcpServers=_SV)


CLAUDE_CONFIG_PATH = "a file Claude Code reads its config from"


def test_prune_from_a_project_mcp_json_that_is_the_proxy_config_is_refused(home, fake_claude):
    config = _prune_config(home, "project")
    before = config.read_bytes()
    _assert_prune_held(config, home, before, ".mcp.json (project)")
    assert "remove" not in fake_claude.verbs(), fake_claude.calls


@pytest.mark.parametrize(
    ("scope", "source"), [("user", "Claude Code (user)"), ("local", "Claude Code (project)")]
)
def test_prune_with_claude_codes_config_as_the_proxy_config_is_refused_before_any_write(
    home, fake_claude, scope, source
):
    # The proxy config is Claude Code's own config, which STM refuses to
    # write at all (#1716): refused before the host removal, not per row.
    config = _prune_config(home, scope)
    before = config.read_bytes()
    # The preview classifies the row: without this, the refusal below passes
    # whether or not these scopes are held as manual (#1715).
    preview = _prune_json(config, "--dry-run")
    assert preview.exit_code == 0, preview.output
    plan = json.loads(preview.stdout)
    assert plan["planned"] == [], plan
    [held] = plan["manual"]
    assert held["source"] == source, held
    assert "give the two separate files" in held["hint"], held
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json", "--config", str(config)])
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["error"] == "config_path_is_claude_config", document
    assert CLAUDE_CONFIG_PATH in document["message"]
    assert fake_claude.calls == []
    assert config.read_bytes() == before
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_add_from_clients_with_prune_refuses_the_aliased_claude_code_row(home, fake_claude):
    # A server STM does not have yet, so the import runs and then the prune.
    config = _write_doc(
        home / ".claude.json", mcpServers={"dv": {"command": "echo", "args": ["dv"]}}
    )
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli, ["add", "--from-clients", "--all", "--prune", "--config", str(config)]
    )
    # Claude Code's config is never written as the proxy config (#1716), so
    # the import is refused before it saves and the prune never starts.
    assert result.exit_code == 1, result.output
    assert CLAUDE_CONFIG_PATH in result.output
    assert fake_claude.calls == []
    assert config.read_bytes() == before
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_prune_from_a_distinct_claude_code_config_still_runs(home, fake_claude):
    # Regression control: the Claude Code config is not the proxy config.
    (home / ".claude.json").write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    config = _write_doc(home / "stm_proxy.json")
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert ["claude", "mcp", "remove", "sv", "-s", "user"] in fake_claude.calls


@pytest.mark.parametrize("command", [["register"], ["init", "--resume"]])
def test_claude_registration_into_the_proxy_config_is_refused(home, fake_claude, command):
    config = _write_doc(home / ".claude.json")
    before = config.read_bytes()
    result = CliRunner().invoke(cli, [*command, "--client", "claude", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert fake_claude.calls == []
    assert config.read_bytes() == before
    assert not (home / "proj" / ".mcp.json").exists()  # no fallback either


def _legacy_claude_config(home: Path) -> Path:
    # A nonempty legacy file makes the resolver answer "unknown".
    legacy = home / ".claude" / ".config.json"
    legacy.parent.mkdir()
    legacy.write_text("{}", encoding="utf-8")
    return legacy


def test_claude_registration_when_claude_config_is_unknown_is_refused(home, fake_claude):
    # The proxy config is the legacy file Claude Code may be using; STM cannot
    # name the file `claude mcp add` writes, so it does not run it.
    config = _write_doc(home / ".claude" / ".config.json")
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["register", "--client", "claude", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert fake_claude.calls == []
    assert config.read_bytes() == before
    assert "--client json" in result.output
    assert "claude mcp add" not in result.output


def test_claude_registration_with_a_distinct_claude_config_still_registers(
    config, home, fake_claude
):
    # Regression control.
    result = CliRunner().invoke(cli, ["register", "--client", "claude", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "add" in fake_claude.verbs()


def test_claude_replacement_whose_fallback_is_the_proxy_config_removes_nothing(home, fake_claude):
    config = _write_doc(home / "proj" / ".mcp.json")
    fake_claude.rc["get"] = 0  # already registered
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli,
        ["register", "--client", "claude", "--replace-registration", "--config", str(config)],
    )
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert "it is where a failed replacement falls back to" in result.output
    assert "the existing Claude Code registration was not removed" in result.output
    # Refused once `get` showed a registration to replace, and only then.
    assert fake_claude.verbs() == ["get"], fake_claude.calls
    assert config.read_bytes() == before


def test_claude_first_registration_with_the_config_as_mcp_json_still_registers(home, fake_claude):
    # Control for the replacement refusal: nothing is registered yet, so
    # nothing is removed, and an add that succeeds never reaches the fallback.
    config = _write_doc(home / "proj" / ".mcp.json")
    result = CliRunner().invoke(
        cli,
        ["register", "--client", "claude", "--replace-registration", "--config", str(config)],
    )
    assert result.exit_code == 0, result.output
    assert fake_claude.verbs() == ["get", "get", "add"], fake_claude.calls


def _cwd_unreadable(monkeypatch) -> None:
    def cwd_gone() -> Path:
        raise FileNotFoundError("cwd removed")

    monkeypatch.setattr(proxy_module.Path, "cwd", staticmethod(cwd_gone))


def test_claude_replacement_with_an_unreadable_cwd_is_a_json_refusal(
    config, fake_claude, monkeypatch
):
    fake_claude.rc["get"] = 0  # already registered
    _cwd_unreadable(monkeypatch)
    result = CliRunner().invoke(
        cli,
        [
            "register",
            "--client",
            "claude",
            "--replace-registration",
            "--json",
            "--config",
            str(config),
        ],
    )
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert "cannot read the current directory" in document["message"]
    assert "it is where a failed replacement falls back to" in document["message"]
    assert "the existing Claude Code registration was not removed" in document["message"]
    assert fake_claude.verbs() == ["get"], fake_claude.calls


def test_fresh_init_json_with_an_unreadable_cwd_is_a_json_refusal(home, monkeypatch):
    config = home / "stm_proxy.json"
    _cwd_unreadable(monkeypatch)
    result = CliRunner().invoke(
        cli, [*_FRESH_INIT, "--client", "json", "--json", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert "cannot read the current directory" in document["message"]
    assert not config.exists()


_FRESH_INIT = ["init", "--demo", "--no-validate", "--lang", "en"]


@pytest.mark.parametrize("flags", [["--client", "json"], ["--mcp", "json"]])
def test_fresh_init_refuses_an_aliased_json_registration_before_saving(home, flags):
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, *flags, "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert not config.exists()


def test_fresh_init_refuses_an_aliased_claude_registration_before_saving(home, fake_claude):
    # The config path is Claude Code's config itself: the more specific
    # refusal (#1716) comes before the registration alias check (#1648).
    config = home / ".claude.json"
    result = CliRunner().invoke(
        cli, [*_FRESH_INIT, "--client", "claude", "--json", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["error"] == "config_path_is_claude_config", document
    assert CLAUDE_CONFIG_PATH in document["message"]
    assert not config.exists()
    assert fake_claude.calls == []


def test_fresh_init_auto_reports_the_client_it_resolved_and_refused(home, monkeypatch):
    monkeypatch.setattr(proxy_module.shutil, "which", lambda _name: None)  # auto -> json
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(
        cli, [*_FRESH_INIT, "--client", "auto", "--json", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert document["client"] == "json"
    assert ALIAS in document["message"]
    assert not config.exists()


def test_fresh_init_with_claude_config_unknown_is_refused_before_saving(home, fake_claude):
    _legacy_claude_config(home)
    config = home / "stm_proxy.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--client", "claude", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert not config.exists()
    assert fake_claude.calls == []


_CLIENT_PROMPT = "Register memtomem-stm with an MCP client?"
_SAVED = "Saved to:"


def _asked_before_saving(output: str) -> bool:
    assert _CLIENT_PROMPT in output, output
    return _SAVED not in output or output.index(_CLIENT_PROMPT) < output.index(_SAVED)


def test_fresh_interactive_init_answering_skip_still_saves(home):
    # ./.mcp.json is the proxy config, so the client is asked before the
    # save (#1714); "skip" writes no host config and the save goes ahead.
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="3\n")
    assert result.exit_code == 0, result.output
    assert "connect your MCP client to memtomem-stm" in result.output  # the skip branch
    assert config.exists()
    assert _asked_before_saving(result.output), result.output


def test_fresh_interactive_init_choosing_json_into_the_config_saves_nothing(home):
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="2\n")
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert _SAVED not in result.output
    assert not config.exists()


_VALIDATING_INIT = ["init", "--demo", "--lang", "en"]


@pytest.mark.parametrize(("answer", "saved"), [("3", True), ("2", False)])
def test_fresh_interactive_init_reads_the_validate_answer_first(home, answer, saved):
    # The answers come in the order they always did, validate confirm first
    # (#758): "n" declines the probe, the next line picks the client.
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(
        cli, [*_VALIDATING_INIT, "--config", str(config)], input=f"n\n{answer}\n"
    )
    assert result.exit_code == (0 if saved else 1), result.output
    assert "Validating" not in result.output
    assert config.exists() is saved


def _failing_probes(monkeypatch, effect=None) -> None:
    from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult

    async def probe(servers, _timeout):  # noqa: ANN001, ANN202
        if effect is not None:
            effect()
        return {n: StagedProbeResult(stage=ProbeStage.CONFIGURED, error="boom") for n in servers}

    monkeypatch.setattr(proxy_module, "_probe_servers", probe)


@pytest.mark.parametrize(("answer", "saved"), [("3", True), ("2", False)])
def test_a_failed_probe_says_saving_anyway_only_when_it_saves(home, monkeypatch, answer, saved):
    _failing_probes(monkeypatch)
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(
        cli, [*_VALIDATING_INIT, "--config", str(config)], input=f"y\n{answer}\n"
    )
    assert result.exit_code == (0 if saved else 1), result.output
    output = result.output
    assert "probe failed" in output
    assert ("Saving config anyway" in output) is saved
    assert config.exists() is saved
    if saved:
        marks = ["probe failed", _CLIENT_PROMPT, "Saving config anyway", _SAVED]
        positions = [output.index(mark) for mark in marks]
        assert positions == sorted(positions), output


@needs_symlink
def test_an_alias_a_probe_makes_is_asked_before_saving(home, monkeypatch):
    # The gate is read after the probe, which runs servers in the cwd.
    config = home / "stm_proxy.json"
    link = home / "proj" / ".mcp.json"
    _failing_probes(monkeypatch, lambda: link.symlink_to(config))
    result = CliRunner().invoke(cli, [*_VALIDATING_INIT, "--config", str(config)], input="y\n2\n")
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert not config.exists()


@needs_symlink
def test_a_claude_config_alias_a_probe_makes_asks_nothing_more(home, monkeypatch):
    # Claude Code's config as the proxy config is refused by the save whatever
    # the client, so it does not open the client prompt early.
    config = home / "stm_proxy.json"
    _failing_probes(monkeypatch, lambda: (home / ".claude.json").symlink_to(config))
    result = CliRunner().invoke(cli, [*_VALIDATING_INIT, "--config", str(config)], input="y\n")
    assert result.exit_code == 1, result.output
    assert _CLIENT_PROMPT not in result.output
    assert CLAUDE_CONFIG_PATH in result.output
    assert not config.exists()


@needs_symlink
def test_an_alias_a_probe_removes_keeps_todays_order(home, monkeypatch):
    config = home / "stm_proxy.json"
    link = home / "proj" / ".mcp.json"
    link.symlink_to(config)
    _failing_probes(monkeypatch, link.unlink)
    result = CliRunner().invoke(cli, [*_VALIDATING_INIT, "--config", str(config)], input="y\n3\n")
    assert result.exit_code == 0, result.output
    assert not _asked_before_saving(result.output), result.output


def test_fresh_interactive_init_keeps_the_keep_or_replace_prompt(home, fake_claude):
    fake_claude.rc["get"] = 0  # already registered
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="1\n1\n")
    assert result.exit_code == 0, result.output
    assert "[2] Replace (remove + re-add)" in result.output
    assert "Kept existing registration." in result.output
    assert fake_claude.verbs() == ["get"], fake_claude.calls
    assert config.exists()


def test_fresh_interactive_init_registers_claude_when_its_config_is_distinct(home, fake_claude):
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="1\n")
    assert result.exit_code == 0, result.output
    assert fake_claude.verbs() == ["get", "get", "add"], fake_claude.calls
    assert config.exists()


def test_fresh_interactive_init_claude_with_its_config_unknown_still_saves(home, fake_claude):
    # Only the chosen destination's proven alias refuses before the save; an
    # unknown Claude Code config is refused after it, as before (#1714).
    _legacy_claude_config(home)
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="1\n")
    assert result.exit_code == 1, result.output
    assert "STM cannot tell which file Claude Code reads its config from" in result.output
    assert config.exists()
    assert fake_claude.calls == []


@needs_symlink
def test_an_alias_gone_while_the_client_prompt_is_open_is_not_refused(home, monkeypatch):
    config = home / "stm_proxy.json"
    link = home / "proj" / ".mcp.json"
    link.symlink_to(config)  # dangling: the config does not exist yet

    def answer_json() -> int:
        assert not config.exists()  # asked before the save
        link.unlink()
        return 2

    monkeypatch.setattr(proxy_module, "_prompt_mcp_choice", answer_json)
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert config.exists()
    assert not link.is_symlink()
    assert "memtomem-stm" in json.loads(link.read_text())["mcpServers"]


@pytest.mark.parametrize(("name", "saved"), [(".mcp.json", False), ("stm_proxy.json", True)])
def test_eof_at_the_client_prompt(home, name, saved):
    # Aliased: the prompt comes before the save, so EOF there saves nothing.
    config = home / "proj" / name if name == ".mcp.json" else home / name
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="")
    assert result.exit_code == 1, result.output
    assert _CLIENT_PROMPT in result.output
    assert "Aborted!" in result.output
    assert config.exists() is saved


def test_fresh_init_json_mode_on_an_aliased_path_skips_and_saves(home):
    config = home / "proj" / ".mcp.json"
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--json", "--config", str(config)], input="")
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["client"] == "skip", document
    assert config.exists()


@pytest.mark.parametrize("config_name", ["stm_proxy.json", "proj/.MCP.JSON"])
def test_fresh_interactive_init_saves_first_when_no_destination_is_proven(home, config_name):
    # Control (#758): no proven alias, today's order — save, then ask. An
    # absent case variant is one file only on some filesystems, so it is not
    # proof before the save.
    config = home / config_name
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--config", str(config)], input="3\n")
    assert result.exit_code == 0, result.output
    assert not _asked_before_saving(result.output), result.output


def test_fresh_init_selecting_no_server_is_not_refused(home, monkeypatch):
    # Choosing nothing ends init with nothing saved and nothing registered,
    # so an aliased registration it never reaches is not a reason to fail.
    proj_mcp = home / "proj" / ".mcp.json"
    monkeypatch.setattr(proxy_module, "_pick_imports", lambda _candidates: [])
    (home / ".claude.json").write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    result = CliRunner().invoke(
        cli,
        ["init", "--no-validate", "--lang", "en", "--client", "json", "--config", str(proj_mcp)],
    )
    assert result.exit_code == 0, result.output
    assert "No servers selected." in result.output
    assert not proj_mcp.exists()


def test_fresh_init_auto_reports_the_resolved_client_on_a_later_failure(home, monkeypatch):
    # Not an alias: the run fails later (stdin ends at the server-name
    # prompt), and the document still names the client `auto` resolved to.
    monkeypatch.setattr(proxy_module.shutil, "which", lambda _name: None)  # auto -> json
    config = home / "stm_proxy.json"
    result = CliRunner().invoke(
        cli,
        [
            "init",
            "--no-validate",
            "--lang",
            "en",
            "--client",
            "auto",
            "--json",
            "--config",
            str(config),
        ],
        input="",
    )
    document = json.loads(result.stdout)
    assert document["ok"] is False, document
    assert document["client"] == "json"
    assert not config.exists()


def test_fresh_init_does_not_refuse_an_unproven_case_variant_before_saving(home):
    # Regression control: before the save, `.MCP.JSON` and `.mcp.json` are
    # one file only on a case-insensitive filesystem. The post-save check
    # decides, as before; the pre-save one must not refuse on a guess.
    config = home / "proj" / ".MCP.JSON"
    CliRunner().invoke(cli, [*_FRESH_INIT, "--client", "json", "--config", str(config)])
    assert config.exists()


def _eject_doc(config: Path, **extra) -> Path:
    doc = _config_doc()
    doc["upstream_servers"]["sv"]["transport"] = "stdio"
    doc.update(extra)
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return config


@pytest.mark.parametrize(
    ("servers", "misleading"),
    [
        ({"sv": {"command": "other"}}, "--force"),
        ([], "fix it before ejecting"),
    ],
)
def test_eject_planning_names_the_alias_not_the_target_contents(home, servers, misleading):
    config = _eject_doc(home / "proj" / ".mcp.json", mcpServers=servers)
    before = config.read_bytes()
    result = _eject(f"mcp-json:{config}", config)
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    [row] = document["plan"]
    assert ALIAS in row["error"], row
    assert misleading not in row["error"], row
    assert row["target"] is None and row["write"] is None
    assert document["failed"] == []
    assert config.read_bytes() == before


def test_eject_dry_run_reports_the_aliased_target_as_a_failed_plan(config):
    result = CliRunner().invoke(
        cli,
        [
            "eject",
            "sv",
            "--dry-run",
            "--json",
            "--config",
            str(config),
            "--to",
            f"mcp-json:{config}",
        ],
    )
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    [row] = document["plan"]
    assert row["write"] is None
    assert ALIAS in row["error"]


def test_eject_planning_skips_the_secret_gate_for_an_aliased_target(config, monkeypatch):
    doc = json.loads(config.read_text())
    doc["upstream_servers"]["sv"]["env"] = {"GITHUB_TOKEN": "ghp_" + "a" * 36}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    monkeypatch.setattr(proxy_module, "claude_global_config", lambda: config)
    result = _eject("claude-user", config)
    [row] = json.loads(result.stdout)["plan"]
    assert ALIAS in row["error"], row
    assert "argv" not in row["error"], row


@needs_symlink
def test_eject_target_aliased_at_planning_is_not_written_after_a_retarget(
    config, home, monkeypatch
):
    # The recorded origin is used as written (unlike `--to`, which is resolved
    # when parsed), so a link there can move between the plan and the write.
    # It is the proxy config when the plan is made and a distinct file after:
    # the plan already refused the row, so nothing is written anywhere.
    link = home / "link.json"
    link.symlink_to(config)
    distinct = home / "distinct.json"
    doc = json.loads(config.read_text())
    doc["upstream_servers"]["sv"]["origin"] = {"source": {"kind": "mcp-json", "path": str(link)}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    real_resolve = proxy_module._resolve_eject_plan

    def resolve_then_retarget(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        plan = real_resolve(*args, **kwargs)
        link.unlink()
        link.symlink_to(distinct)
        return plan

    monkeypatch.setattr(proxy_module, "_resolve_eject_plan", resolve_then_retarget)
    result = CliRunner().invoke(
        cli, ["eject", "sv", "--yes", "--json", "--keep", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    assert not distinct.exists()


@needs_symlink
def test_eject_target_that_becomes_the_proxy_config_after_planning_is_refused(
    config, home, monkeypatch
):
    # The other direction: a distinct file when the plan is made, the proxy
    # config by the time of the write. The execution-time check refuses it,
    # into `failed[]` with the manual step that does not paste into it.
    distinct = home / "distinct.json"
    distinct.write_text("{}", encoding="utf-8")
    link = home / "link.json"
    link.symlink_to(distinct)
    doc = json.loads(config.read_text())
    doc["upstream_servers"]["sv"]["origin"] = {"source": {"kind": "mcp-json", "path": str(link)}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    before = config.read_bytes()
    real_resolve = proxy_module._resolve_eject_plan

    def resolve_then_retarget(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        plan = real_resolve(*args, **kwargs)
        link.unlink()
        link.symlink_to(config)
        return plan

    monkeypatch.setattr(proxy_module, "_resolve_eject_plan", resolve_then_retarget)
    result = CliRunner().invoke(
        cli, ["eject", "sv", "--yes", "--json", "--keep", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    [row] = json.loads(result.stdout)["failed"]
    assert ALIAS in row["error"]
    assert "is the proxy config" in row["hint"] and "mcpServers" not in row["hint"]
    assert config.read_bytes() == before


def _assert_invalid_target(result) -> None:
    assert result.exit_code == 2, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert document["error"] == "invalid_target"


def test_eject_to_an_unresolvable_path_is_a_json_refusal(config, monkeypatch):
    import pathlib

    real_resolve = pathlib.Path.resolve

    def resolve(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if "loop-marker" in str(self):
            raise RuntimeError("Symlink loop")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "resolve", resolve)
    before = config.read_bytes()
    _assert_invalid_target(_eject("mcp-json:loop-marker/.mcp.json", config))
    assert config.read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows expands ~user without a lookup")
def test_eject_to_an_unknown_users_home_is_a_json_refusal(config):
    _assert_invalid_target(_eject("mcp-json:~nosuchuser1648/x.json", config))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows expands ~user without a lookup")
def test_eject_to_an_unknown_users_home_is_a_usage_error_in_text_mode(config):
    result = CliRunner().invoke(
        cli, ["eject", "sv", "--yes", "--config", str(config), "--to", "mcp-json:~nosuchuser1648/x"]
    )
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception


def test_eject_to_an_empty_target_is_refused_not_ignored(home):
    # A usable recorded origin would otherwise win and the run would restore
    # and remove the upstream as if `--to` had not been given.
    host = home / "host.json"
    host.write_text("{}", encoding="utf-8")
    config = home / "stm_proxy.json"
    doc = _config_doc()
    doc["upstream_servers"]["sv"]["origin"] = {"source": {"kind": "mcp-json", "path": str(host)}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    config_before, host_before = config.read_bytes(), host.read_bytes()
    _assert_invalid_target(_eject("", config))
    assert config.read_bytes() == config_before
    assert host.read_bytes() == host_before


def test_project_prune_hint_without_a_readable_cwd_is_not_the_claude_command(config, monkeypatch):
    # Positive control first: with a readable cwd the hint is the command.
    label = ".mcp.json (project)"
    assert "claude mcp remove" in proxy_module._source_removal_hint_for("sv", label, config)

    def cwd_gone() -> Path:
        raise FileNotFoundError("cwd removed")

    monkeypatch.setattr(proxy_module.Path, "cwd", staticmethod(cwd_gone))
    hint = proxy_module._source_removal_hint_for("sv", label, config)
    assert "claude mcp remove" not in hint
    assert "by hand" in hint


def test_project_prune_hint_rests_on_one_cwd_lookup(home, monkeypatch):
    # The proxy config is the project's .mcp.json. The cwd answers the first
    # lookup only: a second lookup would fail, skip the alias check and print
    # the `claude mcp remove` command the prune refusal exists to prevent.
    config = _write_doc(home / "proj" / ".mcp.json")
    cwd = home / "proj"
    answers = iter([cwd])

    def cwd_once() -> Path:
        answer = next(answers, None)
        if answer is None:
            raise FileNotFoundError("cwd removed")
        return answer

    monkeypatch.setattr(proxy_module.Path, "cwd", staticmethod(cwd_once))
    hint = proxy_module._source_removal_hint_for("sv", ".mcp.json (project)", config)
    assert "is the proxy config" in hint
    assert "give the two separate files, then prune." in hint
    assert "STM cannot tell" not in hint
    assert "claude mcp remove" not in hint


def _claude_config_turns_into(
    monkeypatch, distinct: Path, config: Path, *, after_checks: int = 1
) -> None:
    # Claude Code's config is a distinct file for the first ``after_checks``
    # checks, and the proxy config from then on: it was retargeted while
    # `claude mcp get`, the Keep/Replace prompt or the remove ran.
    answers = iter([distinct] * after_checks)
    monkeypatch.setattr(proxy_module, "claude_global_config", lambda: next(answers, config))


def test_claude_replacement_rechecks_the_claude_config_before_removing(
    config, home, fake_claude, monkeypatch
):
    fake_claude.rc["get"] = 0  # already registered
    _claude_config_turns_into(monkeypatch, home / ".claude.json", config)
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli,
        ["register", "--client", "claude", "--replace-registration", "--config", str(config)],
    )
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert fake_claude.verbs() == ["get"], fake_claude.calls
    assert config.read_bytes() == before


@pytest.mark.parametrize("lookups", [1, 2], ids=["before-second-get", "before-add"])
def test_claude_registration_rechecks_the_claude_config_before_every_call(
    config, home, fake_claude, monkeypatch, lookups
):
    _claude_config_turns_into(monkeypatch, home / ".claude.json", config, after_checks=lookups)
    result = CliRunner().invoke(cli, ["register", "--client", "claude", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert ALIAS in result.output
    assert fake_claude.verbs() == ["get"] * lookups, fake_claude.calls


def test_claude_replacement_says_when_the_old_registration_is_already_gone(
    config, home, fake_claude, monkeypatch
):
    # Retargeted while the remove ran: the add is refused, and the message
    # says the previous registration was removed rather than leaving it implied.
    fake_claude.rc["get"] = 0
    _claude_config_turns_into(monkeypatch, home / ".claude.json", config, after_checks=2)
    result = CliRunner().invoke(
        cli,
        ["register", "--client", "claude", "--replace-registration", "--config", str(config)],
    )
    assert result.exit_code == 1, result.output
    assert fake_claude.verbs() == ["get", "remove"], fake_claude.calls
    assert "already removed" in result.output


def test_claude_replacement_does_not_claim_a_failed_remove_removed_anything(
    config, home, fake_claude, monkeypatch
):
    fake_claude.rc["get"] = 0
    fake_claude.rc["remove"] = 1  # the CLI reports failure
    _claude_config_turns_into(monkeypatch, home / ".claude.json", config, after_checks=2)
    result = CliRunner().invoke(
        cli,
        ["register", "--client", "claude", "--replace-registration", "--config", str(config)],
    )
    assert result.exit_code == 1, result.output
    assert fake_claude.verbs() == ["get", "remove"], fake_claude.calls
    assert "already removed" not in result.output
    assert "did not report success" in result.output


def test_prune_rechecks_the_host_config_after_the_backup_append(home, fake_claude, monkeypatch):
    # Claude Code's config is a distinct file when the row is checked, and
    # the proxy config once the backup row is written: the writer must ask
    # again rather than run `claude mcp remove` on it.
    (home / ".claude.json").write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    config = _write_doc(home / "stm_proxy.json")
    real_append = proxy_module._append_pruned_backup

    def append_then_retarget(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        result = real_append(*args, **kwargs)
        monkeypatch.setattr(proxy_module, "claude_global_config", lambda: config)
        return result

    monkeypatch.setattr(proxy_module, "_append_pruned_backup", append_then_retarget)
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json", "--config", str(config)])
    document = json.loads(result.stdout)
    assert document["pruned"] == [], result.output
    [row] = document["failed"]
    assert ALIAS in row["error"], row
    assert "remove" not in fake_claude.verbs(), fake_claude.calls
    assert config.read_bytes() == before


def test_eject_planning_with_an_unreadable_cwd_refuses_the_entry_not_the_run(home, monkeypatch):
    # A relative recorded `.mcp.json` origin is checked as written and joined
    # to the cwd. With the cwd gone the join cannot be made: the entry is
    # refused as undecidable, and `--json` still prints its document.
    config = home / "stm_proxy.json"
    doc = _config_doc()
    doc["upstream_servers"]["sv"]["origin"] = {"source": {"kind": "mcp-json", "path": "host.json"}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    before = config.read_bytes()
    _cwd_unreadable(monkeypatch)
    result = CliRunner().invoke(cli, ["eject", "sv", "--yes", "--json", "--config", str(config)])
    assert result.exit_code == 1, result.output
    [row] = json.loads(result.stdout)["plan"]
    assert "cannot tell whether" in row["error"], row
    assert config.read_bytes() == before
    assert not (home / "proj" / "host.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot remove the cwd")
def test_eject_planning_in_a_deleted_cwd_refuses_the_entry_not_the_run(home, monkeypatch):
    # The same with a cwd that is really gone, where `os.getcwd()` fails too.
    config = home / "stm_proxy.json"
    doc = _config_doc()
    doc["upstream_servers"]["sv"]["origin"] = {"source": {"kind": "mcp-json", "path": "host.json"}}
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    before = config.read_bytes()
    gone = home / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    result = CliRunner().invoke(cli, ["eject", "sv", "--yes", "--json", "--config", str(config)])
    assert result.exit_code == 1, result.output
    [row] = json.loads(result.stdout)["plan"]
    assert "cannot tell whether" in row["error"], row
    assert config.read_bytes() == before


# ------------------------------- prune plans a held row as manual (#1715)

_HOST_ONLY = {"command": "echo", "args": ["hv"]}


def _seed_desktop_servers(config: Path, **servers: dict) -> None:
    doc = json.loads(config.read_text())
    doc["mcpServers"] = servers
    config.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _retarget_desktop_after_the_split(monkeypatch, to: Path) -> None:
    # The Desktop config names another file once the plan split has returned:
    # it was retargeted between planning and the rendering or the writer.
    real = proxy_module._prune_targets

    def split_then_retarget(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        result = real(*args, **kwargs)
        monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: to)
        return result

    monkeypatch.setattr(proxy_module, "_prune_targets", split_then_retarget)


def _still_registered_block(output: str) -> str:
    marker = "remove the direct registrations:"
    assert marker in output, output
    return output.split(marker, 1)[1]


def _manual_block(output: str) -> str:
    marker = "(manual) — mms leaves these registrations in place; the step for each:"
    assert marker in output, output
    return output.split(marker, 1)[1]


def _manual_lines(output: str) -> list[str]:
    lines = []
    for line in _manual_block(output).splitlines()[1:]:
        if not line.startswith("    "):
            break
        lines.append(line.strip())
    return lines


@pytest.mark.parametrize("as_json", [False, True])
def test_a_held_rows_step_does_not_follow_a_retargeted_desktop_config(
    config, home, monkeypatch, as_json
):
    _seed_desktop_row(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    other = home / "other_desktop.json"
    other.write_text(json.dumps({"mcpServers": {"sv": {"command": "other"}}}), encoding="utf-8")
    _retarget_desktop_after_the_split(monkeypatch, other)
    flags = ["--json"] if as_json else []
    result = CliRunner().invoke(
        cli, ["prune", "--all", "--dry-run", *flags, "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    if as_json:
        [held] = json.loads(result.stdout)["manual"]
        hint = held["hint"]
    else:
        [hint] = _manual_lines(result.output)
    assert "give the two separate files" in hint, hint
    assert "remove 'sv' under mcpServers" not in result.output


def test_an_import_held_rows_step_does_not_follow_a_retargeted_desktop_config(
    config, home, monkeypatch
):
    # A name only the host has, so `add` imports it and reaches the split.
    _seed_desktop_servers(config, hv=_HOST_ONLY)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    other = home / "other_desktop.json"
    other.write_text(json.dumps({"mcpServers": {"hv": {"command": "other"}}}), encoding="utf-8")
    other_before = other.read_bytes()
    _retarget_desktop_after_the_split(monkeypatch, other)
    result = CliRunner().invoke(
        cli, ["add", "--from-clients", "--all", "--prune", "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    assert "hv" in _upstreams(config)  # the import itself ran
    block = _still_registered_block(result.output)
    assert "give the two separate files" in block, block
    assert "remove 'hv' under mcpServers" not in block, block
    assert other.read_bytes() == other_before
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_prune_imported_candidates_without_an_allowlist_holds_the_aliased_row(
    config, home, monkeypatch
):
    # Both production callers pass the allowlist; the default path classifies
    # through the same split.
    _seed_desktop_row(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    dual = proxy_module._find_dual_registered(_upstreams(config), Path.cwd())
    assert [c.name for c in dual] == ["sv"]
    outcome = proxy_module._prune_imported_candidates(
        dual, pruned_at="2026-12-04T00:00:00Z", proxy_config=config
    )
    assert outcome == ([], [])
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_prune_mixed_plan_removes_the_writable_row_and_holds_the_aliased_one(
    config, home, monkeypatch, fake_claude
):
    _seed_desktop_row(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    (home / ".claude.json").write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert ["claude", "mcp", "remove", "sv", "-s", "user"] in fake_claude.calls
    [line] = _manual_lines(result.output)
    assert line.startswith("# 'sv' (Claude Desktop): "), line
    assert "give the two separate files" in line, line
    assert "sv" in json.loads(config.read_text())["mcpServers"]


def test_import_prune_reports_each_held_row_by_name_and_source(
    config, home, monkeypatch, fake_claude
):
    # Two held Desktop rows beside a writable Claude Code row: after the real
    # prune, each held row is named, not printed as two identical alias lines.
    hw = {"command": "echo", "args": ["hw"]}
    _seed_desktop_servers(config, hv=_HOST_ONLY, hw=hw)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"hv": _HOST_ONLY}}), encoding="utf-8"
    )
    result = CliRunner().invoke(
        cli, ["add", "--from-clients", "--all", "--prune", "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    assert ["claude", "mcp", "remove", "hv", "-s", "user"] in fake_claude.calls
    lines = _manual_lines(result.output)
    assert [line.split(":", 1)[0] for line in lines] == [
        "# 'hv' (Claude Desktop)",
        "# 'hw' (Claude Desktop)",
    ], lines
    assert all("give the two separate files" in line for line in lines), lines
    origin = _upstreams(config)["hv"]["origin"]
    rows = [origin["source"], *(origin.get("duplicates") or [])]
    assert {row["kind"]: bool(row.get("pruned")) for row in rows} == {
        "claude-user": True,
        "claude-desktop": False,
    }, rows


def test_add_from_clients_prune_json_lists_the_aliased_row_as_manual(config, home, monkeypatch):
    _seed_desktop_servers(config, hv=_HOST_ONLY)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    # Retargeted once the split has returned: a serializer that worked the
    # hint out again would name the other file's entry.
    other = home / "other_desktop.json"
    other.write_text(json.dumps({"mcpServers": {"hv": {"command": "other"}}}), encoding="utf-8")
    _retarget_desktop_after_the_split(monkeypatch, other)
    result = CliRunner().invoke(
        cli, ["add", "--from-clients", "--all", "--prune", "--json", "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    prune = json.loads(result.stdout)["prune"]
    assert prune["pruned"] == [] and prune["failed"] == [], prune
    [held] = prune["manual"]
    assert (held["name"], held["source"]) == ("hv", "Claude Desktop"), held
    assert ALIAS in held["hint"] and "give the two separate files" in held["hint"], held
    assert "hv" in json.loads(config.read_text())["mcpServers"]
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_the_confirm_prompt_marks_the_aliased_row_manual(config, home, monkeypatch, fake_claude):
    _seed_desktop_servers(config, hv=_HOST_ONLY)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"hv": _HOST_ONLY}}), encoding="utf-8"
    )
    # Retargeted at a distinct file once the split has returned: a prompt that
    # split again would list the Desktop row as a removal.
    other = home / "other_desktop.json"
    other.write_text(json.dumps({"mcpServers": {"hv": _HOST_ONLY}}), encoding="utf-8")
    _retarget_desktop_after_the_split(monkeypatch, other)
    monkeypatch.setattr(proxy_module, "_should_use_tui", lambda: True)
    monkeypatch.setattr(proxy_module, "_pick_imports", lambda cands: list(range(len(cands))))
    result = CliRunner().invoke(
        cli,
        ["add", "--from-clients", "--config", str(config)],
        input="\nn\n",  # accept the default prefix, then decline the prune
    )
    assert result.exit_code == 0, result.output
    assert "Remove from source(s)?" in result.output  # the real prompt ran
    assert "hv — Claude Desktop  (manual, not removed)" in result.output
    assert "hv — Claude Code (user)\n" in result.output
    assert "remove" not in fake_claude.verbs(), fake_claude.calls


def test_a_desktop_config_that_becomes_the_proxy_config_after_planning_is_refused(
    config, home, monkeypatch
):
    # Distinct at planning, the proxy config by the time the writer runs: the
    # pre-backup check, not the split, refuses it.
    desktop = home / "desktop.json"
    desktop.write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    desktop_before = desktop.read_bytes()
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: desktop)
    _seed_desktop_row(config)
    _retarget_desktop_after_the_split(monkeypatch, config)
    before = config.read_bytes()
    result = _prune_json(config, "--yes")
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["pruned"] == [], document
    [row] = document["failed"]
    assert ALIAS in row["error"], row
    assert config.read_bytes() == before
    assert desktop.read_bytes() == desktop_before
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that apply to the running user",
)
def test_an_undecidable_desktop_comparison_holds_the_row_as_manual(config, home, monkeypatch):
    locked = home / "locked"
    locked.mkdir()
    desktop = locked / "claude_desktop_config.json"
    desktop.write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: desktop)
    dual = proxy_module._find_dual_registered(_upstreams(config), Path.cwd())
    assert [(c.name, [r.source for r in c.registrations]) for c in dual] == [
        ("sv", ["Claude Desktop"])
    ]
    locked.chmod(0)
    try:
        writable, manual, aliased = proxy_module._prune_targets(dual, proxy_config=config)
    finally:
        locked.chmod(0o700)
    assert writable == []
    [row] = manual
    assert aliased == [row]
    assert "STM cannot tell whether" in row["hint"], row
    assert "give the two separate files" in row["hint"], row


def test_a_claude_config_that_turns_unknown_during_the_split_stores_no_remove_command(
    home, monkeypatch
):
    # Known when ``_prune_refusal`` asks, unknown when the alias probe asks,
    # known again for any later lookup: the held step comes from the second
    # answer, not from a third lookup that would yield `claude mcp remove`.
    from memtomem_stm.mms.claude_config import ClaudeConfigUnknown

    known = home / ".claude.json"
    known.write_text(json.dumps({"mcpServers": _SV}), encoding="utf-8")
    config = _write_doc(home / "stm_proxy.json")
    dual = proxy_module._find_dual_registered(_upstreams(config), Path.cwd())
    assert [(c.name, [r.source for r in c.registrations]) for c in dual] == [
        ("sv", ["Claude Code (user)"])
    ]
    answers = iter([known, ClaudeConfigUnknown("config_dir")])
    monkeypatch.setattr(proxy_module, "claude_global_config", lambda: next(answers, known))
    writable, manual, aliased = proxy_module._prune_targets(dual, proxy_config=config)
    assert writable == []
    [row] = manual
    assert aliased == [row]
    assert "STM cannot tell which file Claude Code reads its config from" in row["hint"], row
    assert "claude mcp remove" not in row["hint"], row


def test_a_claude_config_unknown_at_planning_keeps_its_step_when_named_again(home, monkeypatch):
    # Unknown when ``_prune_refusal`` asks, then known — and the proxy config
    # — for every later lookup: the manual row's step must not become the
    # `claude mcp remove` command a later lookup would produce.
    from memtomem_stm.mms.claude_config import ClaudeConfigUnknown

    config = _write_doc(home / ".claude.json", mcpServers=_SV)
    dual = proxy_module._find_dual_registered(_upstreams(config), Path.cwd())
    assert [(c.name, [r.source for r in c.registrations]) for c in dual] == [
        ("sv", ["Claude Code (user)"])
    ]
    answers = iter([ClaudeConfigUnknown("config_dir")])
    monkeypatch.setattr(proxy_module, "claude_global_config", lambda: next(answers, config))
    writable, manual, aliased = proxy_module._prune_targets(dual, proxy_config=config)
    assert writable == [] and aliased == []
    [row] = manual
    hint = proxy_module._manual_row_hint(row)
    assert "STM cannot tell which file Claude Code reads its config from" in hint, hint
    assert "claude mcp remove" not in hint, hint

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
    [row] = document["failed"]
    assert ALIAS in row["error"], result.output
    # The manual step must not be "paste it into that same file" (#1636).
    assert "is the proxy config" in row["hint"], row["hint"]
    assert "mcpServers" not in row["hint"], row["hint"]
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
    [row] = json.loads(result.stdout)["failed"]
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


def _assert_prune_refused(config: Path, home: Path, before: bytes) -> None:
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json", "--config", str(config)])
    document = json.loads(result.stdout)
    assert document["pruned"] == [], result.output
    [row] = document["failed"]
    assert ALIAS in row["error"], result.output
    # Not "edit the Desktop config": that file is the proxy config (#1636).
    assert "give the two separate files" in row["hint"], row["hint"]
    assert result.exit_code == 1, result.output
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
    assert result.exit_code == 1, result.output
    assert "give the two separate files" in result.output
    assert "remove 'sv' under mcpServers" not in result.output


def test_prune_from_a_desktop_config_that_is_the_proxy_config_is_refused(config, home, monkeypatch):
    _seed_desktop_row(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: config)
    _assert_prune_refused(config, home, config.read_bytes())


@needs_symlink
def test_prune_from_a_desktop_config_symlinked_to_the_proxy_config_is_refused(
    config, home, monkeypatch
):
    _seed_desktop_row(config)
    desktop = home / "desktop" / "claude_desktop_config.json"
    desktop.parent.mkdir()
    desktop.symlink_to(config)
    monkeypatch.setattr(proxy_module, "_desktop_config_path", lambda: desktop)
    _assert_prune_refused(config, home, config.read_bytes())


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
    monkeypatch.setattr(proxy_module, "_check_already_registered", lambda *a, **k: False)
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

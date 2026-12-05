"""A FIFO at a host config does not block the commands that only discover it (#1680),
and one at the prune backup log does not block the append (#1728).

Each case runs in a child with a timeout, so a regression fails instead of
hanging the suite.
"""

import json
import os

import pytest
from click.testing import CliRunner

from helpers import bounded_outcome, set_home
from memtomem_stm.cli.mms_import import import_command
from memtomem_stm.mms import import_hosts, state

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


@pytest.mark.parametrize("prune", [False, True], ids=["no-flag", "prune-originals"])
def test_init_skips_a_cursor_fifo_and_prunes_only_what_it_imported(tmp_path, monkeypatch, prune):
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MMS_NO_TUI", "1")
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    cwd = tmp_path / "repo"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    fifo = tmp_path / ".cursor" / "mcp.json"
    fifo.parent.mkdir()
    os.mkfifo(fifo)
    desktop = import_hosts._desktop_config_path()
    desktop.parent.mkdir(parents=True)
    desktop.write_text(
        json.dumps({"mcpServers": {"desk": {"command": "npx"}}, "other": 1}), encoding="utf-8"
    )
    config = tmp_path / "stm_proxy.json"

    outcome = bounded_outcome(
        "import sys\n"
        "from click.testing import CliRunner\n"
        "from memtomem_stm.cli.proxy import cli\n"
        "r = CliRunner().invoke(cli, sys.argv[1:], input='all\\n\\n')\n"
        "print(r.output)\n"
        "print('exit', r.exit_code)",
        "init",
        "--no-validate",
        "--client",
        "skip",
        "--lang",
        "en",
        "--config",
        str(config),
        *(["--prune-originals"] if prune else []),
    )

    assert outcome.endswith("exit 0"), outcome
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert list(saved["upstream_servers"]) == ["desk"]
    host = json.loads(desktop.read_text(encoding="utf-8"))
    assert host["other"] == 1
    assert list(host["mcpServers"]) == ([] if prune else ["desk"])
    backup = tmp_path / ".memtomem" / "pruned_upstreams.json"
    if prune:
        [row] = json.loads(backup.read_text(encoding="utf-8"))["entries"]
        assert row["name"] == "desk"
    else:
        assert not backup.exists()
    assert fifo.is_fifo()


def test_mcp_json_writer_refuses_a_fifo(tmp_path):
    path = tmp_path / ".mcp.json"
    os.mkfifo(path)

    outcome = bounded_outcome(
        "import sys; from pathlib import Path\n"
        "from memtomem_stm.cli.proxy import _write_mcp_json_for_stm\n"
        "sys.stderr = sys.stdout\n"
        "d = Path(sys.argv[1])\n"
        "try:\n"
        "    _write_mcp_json_for_stm(d, 'memtomem-stm', [], proxy_config=d / 'stm.json')\n"
        "except SystemExit as exc:\n"
        "    print('exit', exc.code)",
        str(tmp_path),
    )

    assert "Could not read" in outcome and "not a regular file" in outcome
    assert "Registration aborted; the file was not modified." in outcome
    assert outcome.endswith("exit 1")
    assert path.is_fifo()


def _claude_json_fifo(home):
    path = home / ".claude.json"
    os.mkfifo(path)
    return path


def test_claude_global_config_reader_returns_on_a_fifo(tmp_path, monkeypatch):
    """A FIFO at ``~/.claude.json`` is a file STM cannot read, not one to wait on (#1698)."""
    set_home(monkeypatch, tmp_path)
    fifo = _claude_json_fifo(tmp_path)

    outcome = bounded_outcome(
        "from memtomem_stm.mms.claude_config import read_claude_global_config\n"
        "r = read_claude_global_config()\n"
        "print(r.path, r.data, r.unread)"
    )

    assert outcome == f"{fifo} None unreadable"
    assert fifo.is_fifo()


@pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
def test_host_sync_keeps_an_entry_whose_claude_config_became_a_fifo(tmp_path, monkeypatch, force):
    set_home(monkeypatch, tmp_path)
    # Keep the real ``claude`` CLI out: it reads the same FIFO.
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    cwd = tmp_path / "proj"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    claude_json = tmp_path / ".claude.json"
    claude_json.write_text(json.dumps({"mcpServers": {"kept": {"command": "npx"}}}))
    res = CliRunner().invoke(import_command, ["--from", "claude-code", "--apply"])
    assert res.exit_code == 0, res.output
    claude_json.unlink()
    _claude_json_fifo(tmp_path)

    outcome = bounded_outcome(
        "import sys\n"
        "from click.testing import CliRunner\n"
        "from memtomem_stm.cli.mms_host import host_group\n"
        "r = CliRunner().invoke(host_group, sys.argv[1:])\n"
        "print(r.output if r.exit_code == 0 else (r.exit_code, r.output, r.exception))",
        "sync",
        "--apply",
        "--yes",
        "--json",
        *(["--force"] if force else []),
    )

    assert outcome.startswith("{"), outcome
    payload = json.loads(outcome)
    assert payload["plan"]["remove"] == []
    [row] = payload["plan"]["not_inspected"]
    assert (row["name"], row["reason"]) == ("kept", "unreadable")
    assert "kept" in state.load_registry().servers


def test_init_notes_a_fifo_claude_config_and_goes_on(tmp_path, monkeypatch):
    """``mms init`` treats a FIFO like any other unreadable global config: it
    says the Claude Code servers were not read and finishes setup (#1698)."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MMS_NO_TUI", "1")
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    cwd = tmp_path / "repo"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    _claude_json_fifo(tmp_path)
    desktop = import_hosts._desktop_config_path()
    desktop.parent.mkdir(parents=True)
    desktop.write_text(json.dumps({"mcpServers": {"desk": {"command": "npx"}}}), encoding="utf-8")
    config = tmp_path / "stm_proxy.json"

    outcome = bounded_outcome(
        "import sys\n"
        "from click.testing import CliRunner\n"
        "from memtomem_stm.cli.proxy import cli\n"
        "r = CliRunner().invoke(cli, sys.argv[1:], input='all\\n\\n')\n"
        "print(r.output)\n"
        "print('exit', r.exit_code)",
        "init",
        "--no-validate",
        "--client",
        "skip",
        "--lang",
        "en",
        "--config",
        str(config),
    )

    assert outcome.endswith("exit 0"), outcome
    assert "Claude Code user and project servers were not read" in outcome
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert list(saved["upstream_servers"]) == ["desk"]


def test_prune_backup_append_refuses_a_fifo_log(tmp_path, monkeypatch):
    """The append returns its failure tuple instead of waiting for a writer (#1728)."""
    set_home(monkeypatch, tmp_path)
    log = tmp_path / ".memtomem" / "pruned_upstreams.json"
    log.parent.mkdir()
    os.mkfifo(log)

    outcome = bounded_outcome(
        "from memtomem_stm.cli.proxy import _append_pruned_backup\n"
        "print(_append_pruned_backup('probe', {'kind': 'claude-desktop'}, {}, 't'))"
    )

    reason = "[Errno 22] not a regular file"
    assert outcome == repr(
        (False, f"backup log {log} is unreadable ({reason}) — move it aside and retry")
    )
    assert log.is_fifo()


def test_prune_keeps_the_host_entry_when_the_backup_log_is_a_fifo(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("MMS_NO_TUI", "1")
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    monkeypatch.chdir(tmp_path)
    desktop = import_hosts._desktop_config_path()
    desktop.parent.mkdir(parents=True)
    desktop.write_text(json.dumps({"mcpServers": {"desk": {"command": "npx"}}}), encoding="utf-8")
    before = desktop.read_bytes()
    config = tmp_path / "stm_proxy.json"
    upstream = {"prefix": "desk", "transport": "stdio", "command": "npx"}
    config.write_text(json.dumps({"upstream_servers": {"desk": upstream}}), encoding="utf-8")
    log = tmp_path / ".memtomem" / "pruned_upstreams.json"
    log.parent.mkdir(exist_ok=True)
    os.mkfifo(log)

    outcome = bounded_outcome(
        "import sys\n"
        "from click.testing import CliRunner\n"
        "from memtomem_stm.cli.proxy import cli\n"
        "r = CliRunner().invoke(cli, sys.argv[1:])\n"
        "print(r.output)\n"
        "print('exit', r.exit_code)",
        "prune",
        "desk",
        "--yes",
        "--config",
        str(config),
    )

    assert f"backup log {log} is unreadable ([Errno 22] not a regular file)" in outcome, outcome
    assert outcome.endswith("exit 1"), outcome
    assert desktop.read_bytes() == before
    assert log.is_fifo()

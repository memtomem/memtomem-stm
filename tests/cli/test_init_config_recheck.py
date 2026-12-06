"""A fresh ``mms init`` looks at ``--config`` again right before it saves (#1733).

``init`` examines the config path once, at the start, then waits on prompts
and on the validation probe. A ``--config`` symlink retargeted in that window,
or a file created at the path, used to be followed or replaced by the save
with exit 0.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path, PureWindowsPath

import pytest
from click.testing import CliRunner

import memtomem_stm.cli.proxy as proxy_module
from memtomem_stm.cli.proxy import cli
from helpers import bounded_outcome, set_home

NOT_SAVED = "the proxy config was not saved"
RETARGETED = "when init started and resolves to"
APPEARED = "a file appeared at"

FRESH_INIT = ["init", "--demo", "--no-validate", "--lang", "en", "--client", "skip"]

needs_symlink = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symlink needs a privilege on Windows"
)
needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no os.mkfifo")

OTHER_DOC = {"enabled": True, "upstream_servers": {"theirs": {"prefix": "t", "command": "x"}}}


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    set_home(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY", raising=False)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    return tmp_path


def _other_file(path: Path) -> bytes:
    path.write_text(json.dumps(OTHER_DOC), encoding="utf-8")
    return path.read_bytes()


def _retarget(link: Path, target: Path) -> None:
    link.unlink()
    link.symlink_to(target)


def _failing_probes(monkeypatch, effect) -> None:
    from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult

    async def probe(servers, _timeout):  # noqa: ANN001, ANN202
        effect()
        return {n: StagedProbeResult(stage=ProbeStage.CONFIGURED, error="boom") for n in servers}

    monkeypatch.setattr(proxy_module, "_probe_servers", probe)


def _last_error_line(output: str) -> str:
    return [line for line in output.splitlines() if line.startswith("Error:")][-1]


@needs_symlink
def test_mcp_json_retargeted_at_a_file_while_the_client_prompt_is_open(home, monkeypatch):
    # The case the #1732 review reproduced: ./.mcp.json is the proxy config,
    # so the client is asked before the save.
    original = home / "stm_proxy.json"
    other = home / "other.json"
    before = _other_file(other)
    link = home / "proj" / ".mcp.json"
    link.symlink_to(original)

    def answer_json() -> int:
        _retarget(link, other)
        return 2

    monkeypatch.setattr(proxy_module, "_prompt_mcp_choice", answer_json)
    result = CliRunner().invoke(
        cli, ["init", "--demo", "--no-validate", "--lang", "en", "--config", str(link)]
    )
    assert result.exit_code == 1, result.output
    assert NOT_SAVED in result.output and RETARGETED in result.output
    assert other.read_bytes() == before
    assert not original.exists()


@needs_symlink
@pytest.mark.parametrize("new_target", ["existing", "missing", "removed"])
def test_config_symlink_changed_during_an_earlier_prompt(home, monkeypatch, new_target):
    original = home / "a.json"
    link = home / "link.json"
    link.symlink_to(original)
    other = home / "b.json"
    before = _other_file(other) if new_target == "existing" else None

    def pick_language() -> str:
        if new_target == "removed":
            link.unlink()
        else:
            _retarget(link, other)
        return "en"

    monkeypatch.setattr(proxy_module, "_prompt_language", pick_language)
    result = CliRunner().invoke(
        cli, ["init", "--demo", "--no-validate", "--client", "skip", "--config", str(link)]
    )
    assert result.exit_code == 1, result.output
    assert RETARGETED in _last_error_line(result.output)
    assert not original.exists()
    if before is not None:
        assert other.read_bytes() == before
    else:
        assert not other.exists()
    if new_target == "removed":
        assert not link.exists() and not link.is_symlink()


@pytest.mark.parametrize("resume", [False, True])
def test_a_file_created_during_the_validate_confirm_is_not_replaced(home, monkeypatch, resume):
    # ``--resume`` on an absent config takes the fresh path too.
    config = home / "stm_proxy.json"
    written: list[bytes] = []

    def confirm() -> bool:
        written.append(_other_file(config))
        return False

    monkeypatch.setattr(proxy_module, "_confirm_validation", confirm)
    args = ["init", "--demo", "--lang", "en", "--client", "skip", "--config", str(config)]
    result = CliRunner().invoke(cli, [*args, *(["--resume"] if resume else [])])
    assert result.exit_code == 1, result.output
    assert APPEARED in _last_error_line(result.output)
    assert config.read_bytes() == written[0]


def test_json_mode_reports_the_refusal_when_a_probe_creates_the_file(home, monkeypatch):
    config = home / "stm_proxy.json"
    written: list[bytes] = []
    _failing_probes(monkeypatch, lambda: written.append(_other_file(config)))
    result = CliRunner().invoke(
        cli, ["init", "--demo", "--lang", "en", "--json", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert document["error"] == "setup_failed"
    assert NOT_SAVED in document["message"] and APPEARED in document["message"]
    assert config.read_bytes() == written[0]


def test_held_saving_anyway_line_is_not_printed_when_the_recheck_refuses(home, monkeypatch):
    # ./.mcp.json is the proxy config, so the failed probe's "Saving config
    # anyway" waits for the client answer (#1714) — and now for the save.
    config = home / "proj" / ".mcp.json"
    written: list[bytes] = []
    _failing_probes(monkeypatch, lambda: None)

    def answer_skip() -> int:
        written.append(_other_file(config))
        return 3

    monkeypatch.setattr(proxy_module, "_prompt_mcp_choice", answer_skip)
    result = CliRunner().invoke(
        cli, ["init", "--demo", "--lang", "en", "--config", str(config)], input="y\n"
    )
    assert result.exit_code == 1, result.output
    assert "probe failed" in result.output
    assert APPEARED in _last_error_line(result.output)
    assert "Saving config anyway" not in result.output
    assert config.read_bytes() == written[0]


def test_held_saving_anyway_line_is_not_printed_when_the_save_fails(home, monkeypatch):
    # The held line follows the save itself, not only the re-check.
    from memtomem_stm.cli.proxy import ConfigWriteError

    config = home / "proj" / ".mcp.json"
    _failing_probes(monkeypatch, lambda: None)
    monkeypatch.setattr(proxy_module, "_prompt_mcp_choice", lambda: 3)

    calls: list[Path] = []

    def failing_save(path, _data):  # noqa: ANN001, ANN202
        calls.append(path)
        raise ConfigWriteError("write", path, OSError(28, "No space left on device"))

    monkeypatch.setattr(proxy_module, "_save", failing_save)
    result = CliRunner().invoke(
        cli, ["init", "--demo", "--lang", "en", "--config", str(config)], input="y\n"
    )
    assert result.exit_code != 0, result.output
    assert len(calls) == 1
    assert "the file was not replaced by this write" in result.output
    assert "probe failed" in result.output
    assert "Saving config anyway" not in result.output
    assert not config.exists()


@needs_symlink
def test_a_symlink_retargeted_through_an_unreachable_dotdot_is_unreadable(home, monkeypatch):
    # ``missing/../a.json`` resolves to the same string, but the OS cannot
    # step through it; the re-check applies the shared examination (#1719).
    original = home / "a.json"
    link = home / "link.json"
    link.symlink_to(original)

    _failing_probes(monkeypatch, lambda: _retarget(link, home / "missing" / ".." / "a.json"))
    result = CliRunner().invoke(
        cli, ["init", "--demo", "--lang", "en", "--json", "--config", str(link)]
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "config_unreadable"
    assert not original.exists()


def test_a_resolved_path_that_differs_only_in_case_is_refused(monkeypatch):
    # Windows ``Path`` equality folds case; a case-sensitive directory makes
    # the two spellings two files, so the strings are compared.
    started = PureWindowsPath("C:/d/a.json")
    now = PureWindowsPath("C:/d/A.json")
    assert now == started and str(now) != str(started)
    monkeypatch.setattr(proxy_module, "_examine_cli_config", lambda _path: (now, False))
    with pytest.raises(SystemExit) as excinfo:
        proxy_module._recheck_fresh_init_target(Path("cfg.json"), started)  # type: ignore[arg-type]
    assert excinfo.value.code == 1


_FIFO_RUN = """
import json, os, sys
from pathlib import Path
from click.testing import CliRunner
import memtomem_stm.cli.proxy as proxy
from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult

config = Path(sys.argv[1])

async def probe(servers, _timeout):
    os.mkfifo(config)
    return {n: StagedProbeResult(stage=ProbeStage.CONFIGURED, error="boom") for n in servers}

proxy._probe_servers = probe
result = CliRunner().invoke(
    proxy.cli, ["init", "--demo", "--lang", "en", "--json", "--config", str(config)]
)
document = json.loads(result.stdout)
print(json.dumps({
    "exit": result.exit_code,
    "ok": document["ok"],
    "message": document.get("message", ""),
    "fifo": config.is_fifo(),
}))
"""


@needs_fifo
def test_json_mode_does_not_block_on_a_fifo_a_probe_creates(home):
    # The refusal leaves the FIFO; the --json document then inspects the
    # path, which must not open it for a plain read.
    config = home / "stm_proxy.json"
    outcome = json.loads(bounded_outcome(_FIFO_RUN, str(config)))
    assert outcome["exit"] == 1, outcome
    assert outcome["ok"] is False
    assert APPEARED in outcome["message"]
    assert outcome["fifo"] is True


@needs_symlink
def test_an_unchanged_symlink_to_a_missing_target_still_saves_through_it(home, monkeypatch):
    # Control: the re-check passes when nothing changed, and the save is
    # handed the target it verified, not the spelling again.
    target = home / "a.json"
    link = home / "link.json"
    link.symlink_to(target)
    real_save = proxy_module._save
    saved_to: list[Path] = []

    def recording_save(path: Path, data: dict) -> None:
        saved_to.append(path)
        real_save(path, data)

    monkeypatch.setattr(proxy_module, "_save", recording_save)
    result = CliRunner().invoke(cli, [*FRESH_INIT, "--config", str(link)])
    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert "demo" in json.loads(target.read_text())["upstream_servers"]
    assert saved_to == [target.resolve()]

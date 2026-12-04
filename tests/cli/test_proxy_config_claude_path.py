"""A proxy-config write to a file Claude Code reads its config from is refused (#1716).

``--config`` can name Claude Code's main config, its custom-OAuth name or the
legacy ``.config.json``. Writing the proxy config there either rewrites
Claude Code's own config or creates a file Claude Code then takes as its
legacy config. Every write is refused before anything is written, and before
a validation probe, a host write or a backup that would come first.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import memtomem_stm.cli.proxy as proxy_module
from memtomem_stm.cli.mms_project import project_group
from memtomem_stm.cli.proxy import cli
from memtomem_stm.mms import state
from helpers import set_home

CODE = "config_path_is_claude_config"
REFUSED = "a file Claude Code reads its config from"
_FRESH_INIT = ["init", "--demo", "--no-validate", "--lang", "en"]
_SV = {"sv": {"prefix": "sv", "command": "echo", "args": []}}

needs_symlink = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symlink needs a privilege on Windows"
)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    set_home(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY", raising=False)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".git").mkdir()
    monkeypatch.chdir(proj)
    return tmp_path


@pytest.fixture
def claude_calls(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _Done:
        returncode = 1
        stdout = ""
        stderr = ""

    def fake(cmd, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        calls.append(list(cmd))
        return _Done()

    monkeypatch.setattr(proxy_module, "_run_claude_mcp", fake)
    return calls


@pytest.fixture
def probes(monkeypatch) -> list[dict]:
    seen: list[dict] = []

    async def spy(servers, timeout):  # noqa: ANN001, ANN202
        seen.append(dict(servers))
        raise AssertionError("a refused destination must not be probed")

    monkeypatch.setattr(proxy_module, "_probe_servers", spy)
    return seen


def _legacy(home: Path) -> Path:
    (home / ".claude").mkdir(exist_ok=True)
    return home / ".claude" / ".config.json"


def _claude_config_with_upstream(home: Path, **extra) -> Path:
    """Claude Code's own config, holding Claude content and an STM upstream."""
    path = home / ".claude.json"
    doc = {"numStartups": 3, "projects": {}, "upstream_servers": dict(_SV), **extra}
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def _assert_refused_json(result, path: Path | None = None) -> dict:
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["error"] == CODE, document
    assert REFUSED in document["message"]
    assert "nothing was written" in document["message"]
    if path is not None:
        assert document["path"] == str(path)
    return document


# --------------------------------------------------------------- init / add


@pytest.mark.parametrize("client", ["claude", "json", "skip"])
def test_fresh_init_at_the_legacy_path_creates_nothing(home, claude_calls, client):
    config = _legacy(home)
    result = CliRunner().invoke(cli, [*_FRESH_INIT, "--client", client, "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert not config.exists()
    assert claude_calls == []


def test_fresh_init_json_names_the_code_path_and_message(home, claude_calls):
    config = _legacy(home)
    result = CliRunner().invoke(
        cli, [*_FRESH_INIT, "--client", "skip", "--json", "--config", str(config)]
    )
    document = _assert_refused_json(result, config.resolve())
    assert document["message"] == (
        f"refusing to write the proxy config {config.resolve()}: it is {config}, "
        f"{REFUSED}; nothing was written. Use another --config path (if this file "
        "holds an STM proxy config, move it first)"
    )
    assert not config.exists()


def test_fresh_init_with_validation_probes_nothing(home, claude_calls, probes):
    config = _legacy(home)
    result = CliRunner().invoke(
        cli,
        ["init", "--demo", "--lang", "en", "--client", "skip", "--json", "--config", str(config)],
    )
    _assert_refused_json(result)
    assert probes == []
    assert not config.exists()


def test_manual_add_with_validation_probes_nothing(home, probes):
    config = _legacy(home)
    result = CliRunner().invoke(
        cli,
        ["add", "sv", "--prefix", "sv", "--command", "echo", "--validate", "--json"]
        + ["--config", str(config)],
    )
    _assert_refused_json(result)
    assert probes == []
    assert not config.exists()


def test_add_from_clients_with_validation_probes_nothing(home, probes):
    (home / "proj" / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"dv": {"command": "echo", "args": ["dv"]}}}), encoding="utf-8"
    )
    config = _legacy(home)
    result = CliRunner().invoke(
        cli,
        ["add", "--from-clients", "--all", "--allow-project-configs", "--validate", "--json"]
        + ["--config", str(config)],
    )
    _assert_refused_json(result)
    assert probes == []
    assert not config.exists()


def test_an_unresolvable_config_path_fails_before_the_probe(home, probes, monkeypatch):
    # The cwd goes away after `add` loaded a relative --config: the write would
    # fail on the same resolve, so it fails before the probe can start the
    # server (#1716).
    (home / "proj" / "rel.json").write_text(json.dumps({"upstream_servers": {}}))
    real_load = proxy_module._load
    real_resolve = Path.resolve

    def resolve_without_a_cwd(self, strict=False):  # noqa: ANN001, ANN202
        if not self.is_absolute():
            raise FileNotFoundError(2, "No such file or directory")
        return real_resolve(self, strict=strict)

    def load_then_lose_the_cwd(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        data = real_load(*args, **kwargs)
        monkeypatch.setattr(Path, "resolve", resolve_without_a_cwd)
        return data

    monkeypatch.setattr(proxy_module, "_load", load_then_lose_the_cwd)
    result = CliRunner().invoke(
        cli,
        ["add", "sv", "--prefix", "sv", "--command", "echo", "--validate", "--json"]
        + ["--config", "rel.json"],
    )
    monkeypatch.setattr(Path, "resolve", real_resolve)
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["error"] == "config_write_failed", document
    assert "cannot resolve rel.json (FileNotFoundError)" in document["message"]
    assert probes == []


@pytest.mark.parametrize("name", [".claude.json", ".config.json", ".claude-custom-oauth.json"])
def test_claude_config_dir_names_are_refused(home, monkeypatch, name):
    config_dir = home / "cfg"
    config_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    config = config_dir / name
    result = CliRunner().invoke(
        cli, ["add", "sv", "--prefix", "sv", "--command", "echo", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert not config.exists()


# -------------------------------------------- an existing Claude Code config


@pytest.mark.parametrize(
    "args",
    [
        ["add", "nv", "--prefix", "nv", "--command", "echo"],
        ["remove", "sv", "--yes"],
        ["surfacing", "sv", "off"],
    ],
    ids=["add", "remove", "surfacing"],
)
def test_an_existing_claude_code_config_is_left_byte_identical(home, claude_calls, args):
    config = _claude_config_with_upstream(home)
    before = config.read_bytes()
    result = CliRunner().invoke(cli, [*args, "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert config.read_bytes() == before
    assert claude_calls == []


def _seed_tunable_at(config: Path) -> Path:
    from memtomem_stm.proxy.metrics import CallMetrics
    from memtomem_stm.proxy.metrics_store import MetricsStore

    metrics_db = config.parent / "tune_metrics.db"
    doc = json.loads(config.read_text(encoding="utf-8"))
    doc["upstream_servers"] = {"srv": {"prefix": "s", "command": "npx"}}
    doc["metrics"] = {"db_path": str(metrics_db)}
    config.write_text(json.dumps(doc), encoding="utf-8")
    store = MetricsStore(metrics_db)
    store.initialize()
    try:
        for i in range(6):
            store.record(
                CallMetrics(
                    server="srv",
                    tool="big_tool",
                    original_chars=30000,
                    compressed_chars=8000,
                    cleaned_chars=30000,
                    compression_strategy="truncate",
                    ratio_violation=i < 4,
                )
            )
    finally:
        store.close()
    return metrics_db


def test_tune_apply_leaves_no_backup_and_no_write(home):
    config = _claude_config_with_upstream(home)
    _seed_tunable_at(config)
    before = config.read_bytes()
    # Positive control for the seed: the preview recommends an override.
    preview = CliRunner().invoke(cli, ["tune", "--config", str(config)])
    assert "big_tool" in preview.output, preview.output

    result = CliRunner().invoke(cli, ["tune", "--apply", "--yes", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert config.read_bytes() == before
    assert not list(home.glob(".claude.json.bak-*"))


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_prune_refuses_before_any_host_removal(home, claude_calls, as_json):
    config = _claude_config_with_upstream(home)
    host = home / "proj" / ".mcp.json"
    host.write_text(json.dumps({"mcpServers": {"sv": {"command": "echo", "args": []}}}))
    paths = (config, host)
    before = [p.read_bytes() for p in paths]
    # Positive control for the seed: the row is planned.
    preview = CliRunner().invoke(
        cli, ["prune", "--all", "--dry-run", "--json", "--config", str(config)]
    )
    assert preview.exit_code == 0, preview.output
    assert [row["name"] for row in json.loads(preview.stdout)["planned"]] == ["sv"]

    args = ["prune", "--all", "--yes", "--config", str(config)]
    result = CliRunner().invoke(cli, [*args, "--json"] if as_json else args)
    if as_json:
        _assert_refused_json(result)
    else:
        assert result.exit_code == 1, result.output
        assert REFUSED in result.output
    assert [p.read_bytes() for p in paths] == before
    assert claude_calls == []
    assert not (home / ".memtomem" / "pruned_upstreams.json").exists()


def test_prune_with_only_manual_rows_is_not_refused(home):
    config = _claude_config_with_upstream(home)
    cursor = home / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"sv": {"command": "echo", "args": []}}}))
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json", "--config", str(config)])
    document = json.loads(result.stdout)
    assert document.get("error") != CODE, document
    assert [row["name"] for row in document["manual"]] == ["sv"]
    assert config.read_bytes() == before


def test_prune_json_with_only_manual_rows_keeps_its_consent_error(home):
    config = _claude_config_with_upstream(home)
    cursor = home / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"sv": {"command": "echo", "args": []}}}))
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["prune", "--all", "--json", "--config", str(config)])
    assert result.exit_code != 0, result.output
    assert CODE not in result.output
    assert "--yes" in result.output
    assert config.read_bytes() == before


def test_prune_dry_run_is_not_refused(home):
    config = _claude_config_with_upstream(home)
    result = CliRunner().invoke(cli, ["prune", "--all", "--dry-run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert REFUSED not in result.output


def test_eject_refuses_before_the_host_write(home, claude_calls):
    config = _claude_config_with_upstream(home)
    target = home / "proj" / ".mcp.json"
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli,
        ["eject", "sv", "--to", f"mcp-json:{target}", "--yes", "--json"]
        + ["--config", str(config)],
    )
    _assert_refused_json(result)
    assert not target.exists()
    assert config.read_bytes() == before
    assert claude_calls == []


def test_eject_keep_writes_no_proxy_config_and_is_not_refused(home, claude_calls):
    config = _claude_config_with_upstream(home)
    target = home / "proj" / ".mcp.json"
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli,
        ["eject", "sv", "--to", f"mcp-json:{target}", "--keep", "--yes", "--json"]
        + ["--config", str(config)],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(target.read_text())["mcpServers"]["sv"]["command"] == "echo"
    assert config.read_bytes() == before


def test_project_route_apply_leaves_no_backup(home):
    state.save_registry(
        state.RegistryConfig(
            servers={"github": state.RegistryServer(command="github-mcp", prefix="gh")}
        )
    )
    runner = CliRunner()
    runner.invoke(project_group, ["init"])
    assert runner.invoke(project_group, ["enable", "github"]).exit_code == 0
    config = _claude_config_with_upstream(home)
    before = config.read_bytes()
    result = runner.invoke(project_group, ["route", "--config", str(config), "--apply", "--json"])
    _assert_refused_json(result)
    assert config.read_bytes() == before
    assert not list(home.glob(".claude.json.bak-*"))


def test_project_route_apply_at_an_absent_legacy_path_creates_nothing(home):
    state.save_registry(
        state.RegistryConfig(
            servers={"github": state.RegistryServer(command="github-mcp", prefix="gh")}
        )
    )
    runner = CliRunner()
    runner.invoke(project_group, ["init"])
    assert runner.invoke(project_group, ["enable", "github"]).exit_code == 0
    config = _legacy(home)
    result = runner.invoke(project_group, ["route", "--config", str(config), "--apply", "--json"])
    _assert_refused_json(result)
    assert not config.exists()


def test_gateway_mode_apply_on_the_legacy_file_leaves_it_byte_identical(home):
    # `gateway mode` needs an existing config; one at the legacy path is the
    # file Claude Code would take as its config.
    config = _legacy(home)
    config.write_text(json.dumps({"upstream_servers": dict(_SV)}, indent=2), encoding="utf-8")
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli, ["gateway", "mode", "strict", "--apply", "--config", str(config)]
    )
    assert result.exit_code != 0, result.output
    assert REFUSED in result.output
    assert config.read_bytes() == before


# ------------------------------------------------------- paths and controls


@needs_symlink
def test_a_config_symlink_to_an_absent_candidate_is_refused(home):
    legacy = _legacy(home)
    link = home / "link.json"
    link.symlink_to(legacy)
    result = CliRunner().invoke(
        cli, ["add", "sv", "--prefix", "sv", "--command", "echo", "--config", str(link)]
    )
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert not legacy.exists()


@needs_symlink
def test_a_candidate_that_links_to_the_config_is_refused(home):
    config = home / "proxy.json"
    config.write_text(json.dumps({"upstream_servers": dict(_SV)}), encoding="utf-8")
    (home / ".claude.json").symlink_to(config)
    before = config.read_bytes()
    result = CliRunner().invoke(
        cli, ["add", "nv", "--prefix", "nv", "--command", "echo", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert config.read_bytes() == before


def _case_sensitive(directory: Path) -> bool:
    probe = directory / "case-probe"
    probe.write_text("")
    try:
        return not (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def test_an_absent_case_variant_is_refused_conservatively(home):
    # Documented limit: on a case-sensitive filesystem `.CLAUDE.JSON` and an
    # absent `.claude.json` would be two files, but the shared rule (#1636)
    # cannot tell an absent case variant apart and refuses.
    if not _case_sensitive(home):
        pytest.skip("case-insensitive filesystem: the two names are one file")
    config = home / ".CLAUDE.JSON"
    result = CliRunner().invoke(
        cli, ["add", "sv", "--prefix", "sv", "--command", "echo", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    assert REFUSED in result.output
    assert not config.exists()


def test_an_undecidable_absent_path_is_refused_and_another_name_saves(home):
    # `~/.claude` is absent, and so is `absent/`: a `.config.json` there
    # cannot be told apart from the legacy file until one directory exists.
    assert not (home / ".claude").exists()
    config = home / "absent" / ".config.json"
    result = CliRunner().invoke(
        cli, ["add", "sv", "--prefix", "sv", "--command", "echo", "--config", str(config)]
    )
    assert result.exit_code == 1, result.output
    assert "cannot tell whether it is" in result.output
    assert not config.exists()

    other = home / "absent" / "proxy.json"
    saved = CliRunner().invoke(
        cli, ["add", "sv", "--prefix", "sv", "--command", "echo", "--config", str(other)]
    )
    assert saved.exit_code == 0, saved.output
    assert "sv" in json.loads(other.read_text())["upstream_servers"]


@pytest.mark.parametrize(
    "relative", ["stm_proxy.json", "other/.config.json"], ids=["distinct", "unrelated-legacy-name"]
)
def test_unrelated_paths_still_save(home, relative):
    _legacy(home)  # ~/.claude exists, so nothing is undecidable
    config = home / relative
    config.parent.mkdir(parents=True, exist_ok=True)
    result = CliRunner().invoke(
        cli, ["add", "sv", "--prefix", "sv", "--command", "echo", "--config", str(config)]
    )
    assert result.exit_code == 0, result.output
    assert "sv" in json.loads(config.read_text())["upstream_servers"]
    assert os.path.exists(config)

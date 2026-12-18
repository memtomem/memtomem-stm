"""A rejected bare ``MEMTOMEM_STM_PROXY`` block stops every config write (#1596).

``collect_proxy_env_overrides`` drops a bare block that is not JSON, not an
object, or nested too deeply, and with it any ``config_path`` it named, so the
CLI's path resolution falls back to the default file. A writer that went ahead
wrote a file the operator did not choose and exited 0. Every carrier of
``with_config_write_lock`` now refuses such an invocation once the lock is held,
``tune`` refuses before it opens a store, and ``stats`` reports the state.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem_stm.cli.mms_project import project_group
from memtomem_stm.cli.proxy import cli
from memtomem_stm.mms import state
from helpers import set_home

BARE = "MEMTOMEM_STM_PROXY"
CODE = "config_env_rejected"
SECRET = "sk-rejected-block-payload"


def _deep_block(alt: Path) -> str:
    # 101 levels with the outer object: accepted before #1598, refused whole since.
    return json.dumps({"config_path": str(alt), "ignored": SECRET}).replace(
        '"' + SECRET + '"', "[" * 100 + '"' + SECRET + '"' + "]" * 100
    )


def _blocks(alt: Path) -> dict[str, str]:
    return {
        "not-json": "{bad " + SECRET,
        "not-object": json.dumps([SECRET]),
        # Encoded first, so a Windows path's backslashes are escaped and the
        # only defect is the missing close.
        "truncated": json.dumps({"config_path": str(alt), "ignored": SECRET})[:-1] + ", ",
        "too-deep": _deep_block(alt),
    }


BLOCK_IDS = ["not-json", "not-object", "truncated", "too-deep"]


def _config_doc() -> dict:
    return {
        "enabled": True,
        "upstream_servers": {"sv": {"prefix": "sv", "command": "echo", "args": []}},
    }


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    set_home(monkeypatch, tmp_path)
    monkeypatch.delenv(BARE, raising=False)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    return tmp_path


@pytest.fixture
def files(home) -> dict[str, Path]:
    default = home / ".memtomem" / "stm_proxy.json"
    default.parent.mkdir(parents=True, exist_ok=True)
    alt = home / "alt.json"
    for path in (default, alt):
        path.write_text(json.dumps(_config_doc(), indent=2), encoding="utf-8")
    return {"default": default, "alt": alt}


def _snapshot(*paths: Path) -> dict[Path, bytes | None]:
    return {p: (p.read_bytes() if p.exists() else None) for p in paths}


def _assert_refused_json(result, action: str) -> dict:
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    assert document["action"] == action
    assert document["error"] == CODE
    assert BARE in document["message"]
    assert "nothing was written" in document["message"]
    assert SECRET not in result.output
    return document


def _assert_refused_text(result) -> None:
    assert result.exit_code == 1, result.output
    assert "the proxy block was rejected and nothing was written" in result.output
    assert BARE in result.output
    assert SECRET not in result.output


# ---------------------------------------------------------------- remove / add


@pytest.mark.parametrize("block_id", BLOCK_IDS)
def test_remove_refuses_and_leaves_both_files(files, monkeypatch, block_id):
    before = _snapshot(files["default"], files["alt"])
    monkeypatch.setenv(BARE, _blocks(files["alt"])[block_id])

    result = CliRunner().invoke(cli, ["remove", "sv", "--yes", "--json"])

    _assert_refused_json(result, "remove")
    assert _snapshot(files["default"], files["alt"]) == before


@pytest.mark.parametrize("block_id", BLOCK_IDS)
def test_add_refuses_and_leaves_both_files(files, monkeypatch, block_id):
    before = _snapshot(files["default"], files["alt"])
    monkeypatch.setenv(BARE, _blocks(files["alt"])[block_id])

    result = CliRunner().invoke(cli, ["add", "nw", "--prefix", "nw", "--command", "echo", "--json"])

    _assert_refused_json(result, "add")
    assert _snapshot(files["default"], files["alt"]) == before


def test_remove_and_add_write_when_the_variable_is_unset(files):
    # Positive control for the two tests above: the same invocations write.
    removed = CliRunner().invoke(cli, ["remove", "sv", "--yes", "--json"])
    assert removed.exit_code == 0, removed.output
    added = CliRunner().invoke(cli, ["add", "nw", "--prefix", "nw", "--command", "echo", "--json"])
    assert added.exit_code == 0, added.output
    servers = json.loads(files["default"].read_text())["upstream_servers"]
    assert set(servers) == {"nw"}


def test_a_valid_block_still_steers_the_write(files, monkeypatch):
    monkeypatch.setenv(BARE, json.dumps({"config_path": str(files["alt"])}))

    result = CliRunner().invoke(cli, ["remove", "sv", "--yes", "--json"])

    assert result.exit_code == 0, result.output
    assert "sv" not in json.loads(files["alt"].read_text())["upstream_servers"]
    assert "sv" in json.loads(files["default"].read_text())["upstream_servers"]


def test_an_explicit_config_does_not_lift_the_refusal(files, monkeypatch):
    before = _snapshot(files["default"], files["alt"])
    monkeypatch.setenv(BARE, "{bad")

    result = CliRunner().invoke(
        cli, ["remove", "sv", "--yes", "--json", "--config", str(files["alt"])]
    )

    _assert_refused_json(result, "remove")
    assert _snapshot(files["default"], files["alt"]) == before


def test_the_refusal_comes_before_callback_level_usage_checks(files, monkeypatch):
    # ``add --json --from-clients`` without ``--all``/``--select`` is a usage
    # error raised in the callback; the guard runs before it, as the lock does.
    monkeypatch.setenv(BARE, "{bad")

    result = CliRunner().invoke(cli, ["add", "--from-clients", "--json"])

    _assert_refused_json(result, "add")


# ------------------------------------------------------------- other writers


def test_surfacing_toggle_refuses_and_the_read_still_runs(files, monkeypatch):
    before = _snapshot(files["default"])
    monkeypatch.setenv(BARE, "{bad")

    toggled = CliRunner().invoke(cli, ["surfacing", "sv", "off"])
    _assert_refused_text(toggled)
    assert _snapshot(files["default"]) == before

    shown = CliRunner().invoke(cli, ["surfacing", "sv"])
    assert shown.exit_code == 0, shown.output
    assert "surfacing for 'sv': on" in shown.output


def test_surfacing_toggle_writes_when_the_variable_is_unset(files):
    result = CliRunner().invoke(cli, ["surfacing", "sv", "off"])
    assert result.exit_code == 0, result.output
    entry = json.loads(files["default"].read_text())["upstream_servers"]["sv"]
    assert entry["surfacing_enabled"] is False


def _seed_host_entry(home: Path) -> Path:
    """A project ``.mcp.json`` holding the same ``sv`` STM proxies: prunable."""
    (home / "proj" / ".git").mkdir(exist_ok=True)
    host = home / "proj" / ".mcp.json"
    host.write_text(json.dumps({"mcpServers": {"sv": {"command": "echo", "args": []}}}))
    return host


class _FakeClaude:
    returncode = 0
    stdout = ""
    stderr = ""


def test_prune_refuses_a_prune_that_would_write(files, home, monkeypatch):
    import memtomem_stm.cli.proxy as proxy_module

    # A project-scope source is removed through `claude mcp remove`; record the
    # call instead of running the real CLI.
    removals: list[list[str]] = []

    def fake_run(cmd, timeout=5, cwd=None):
        removals.append(list(cmd))
        return _FakeClaude()

    monkeypatch.setattr(proxy_module, "_run_claude_mcp", fake_run)
    host = _seed_host_entry(home)
    backup_log = files["default"].parent / "pruned_upstreams.json"
    paths = (files["default"], host, backup_log)
    before = _snapshot(*paths)
    monkeypatch.setenv(BARE, "{bad")

    refused = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json"])

    _assert_refused_json(refused, "prune")
    assert _snapshot(*paths) == before
    assert removals == []

    # Positive control: the same invocation prunes once the variable is unset.
    monkeypatch.delenv(BARE)
    pruned = CliRunner().invoke(cli, ["prune", "--all", "--yes", "--json"])
    assert pruned.exit_code == 0, pruned.output
    assert [row["name"] for row in json.loads(pruned.stdout)["pruned"]] == ["sv"]
    assert [cmd[:4] for cmd in removals] == [["claude", "mcp", "remove", "sv"]]
    assert backup_log.exists()


def _eject_args(target: Path, *extra: str) -> list[str]:
    return ["eject", "sv", "--yes", "--json", "--to", f"mcp-json:{target}", *extra]


def test_eject_refuses_a_restore(files, home, monkeypatch):
    target = home / "proj" / ".mcp.json"
    before = _snapshot(files["default"], target)
    monkeypatch.setenv(BARE, "{bad")

    refused = CliRunner().invoke(cli, _eject_args(target))
    _assert_refused_json(refused, "eject")
    # Without --config, --keep reads the wrong file too, so it is refused.
    kept = CliRunner().invoke(cli, _eject_args(target, "--keep"))
    _assert_refused_json(kept, "eject")
    assert _snapshot(files["default"], target) == before

    monkeypatch.delenv(BARE)
    ejected = CliRunner().invoke(cli, _eject_args(target))
    assert ejected.exit_code == 0, ejected.output
    assert "sv" in json.loads(target.read_text())["mcpServers"]
    assert "sv" not in json.loads(files["default"].read_text())["upstream_servers"]


def test_eject_keep_with_an_explicit_config_still_restores(files, home, monkeypatch):
    # --keep never writes stm_proxy.json and --config names its source, so the
    # direct-host restore stays available while the variable is broken.
    # The alternate file's ``sv`` differs from the default's, so the restored
    # entry shows which file eject read.
    target = home / "proj" / ".mcp.json"
    alt_doc = _config_doc()
    alt_doc["upstream_servers"]["sv"]["args"] = ["from-alt"]
    files["alt"].write_text(json.dumps(alt_doc, indent=2), encoding="utf-8")
    before = _snapshot(files["default"], files["alt"])
    monkeypatch.setenv(BARE, "{bad")

    result = CliRunner().invoke(cli, _eject_args(target, "--keep", "--config", str(files["alt"])))

    assert result.exit_code == 0, result.output
    assert json.loads(target.read_text())["mcpServers"]["sv"]["args"] == ["from-alt"]
    assert _snapshot(files["default"], files["alt"]) == before


def test_prune_dry_run_still_runs(files, monkeypatch):
    monkeypatch.setenv(BARE, "{bad")

    dry = CliRunner().invoke(cli, ["prune", "--all", "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.stdout).get("error") != CODE


def test_init_refuses_before_creating_the_file(home, monkeypatch):
    target = home / ".memtomem" / "stm_proxy.json"
    monkeypatch.setenv(BARE, "{bad")
    args = ["init", "--demo", "--client", "skip", "--no-validate", "--lang", "en"]

    result = CliRunner().invoke(cli, args)

    _assert_refused_text(result)
    assert not target.exists()

    monkeypatch.delenv(BARE)
    created = CliRunner().invoke(cli, args)
    assert created.exit_code == 0, created.output
    assert target.exists()


def test_init_json_refuses_with_the_shared_envelope(home, monkeypatch):
    target = home / ".memtomem" / "stm_proxy.json"
    monkeypatch.setenv(BARE, "{bad")
    args = ["init", "--demo", "--client", "skip", "--no-validate", "--lang", "en", "--json"]

    result = CliRunner().invoke(cli, args)

    document = _assert_refused_json(result, "init")
    # The decorator refuses before init's own setup document is built.
    assert "plugin_bypass" not in document
    assert "servers" not in document
    assert not target.exists()


@pytest.mark.parametrize("block", ["[]", "{bad"], ids=["not-object", "not-json"])
def test_init_resume_on_a_named_existing_file_keeps_its_old_outcome(files, monkeypatch, block):
    # Resuming only registers clients; with --config naming an existing file
    # the guard stands aside and registration answers as it did before #1596.
    before = files["default"].read_bytes()
    args = ["init", "--resume", "--client", "skip", "--config", str(files["default"]), "--json"]
    monkeypatch.setenv(BARE, block)

    result = CliRunner().invoke(cli, args)

    document = json.loads(result.stdout)
    assert "plugin_bypass" in document  # init's own setup document
    if block == "[]":
        assert (result.exit_code, document["ok"]) == (0, True), result.output
    else:
        # Registration's own check refuses this one, as it did before #1596.
        assert (result.exit_code, document["error"]) == (1, "setup_failed"), result.output
    assert files["default"].read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="Win32 steps through missing\\.. lexically")
def test_init_resume_exemption_reads_the_path_like_init(files, home, monkeypatch):
    # ``missing/..`` names no file the OS can reach, so init cannot resume it
    # (#1719); the exemption reads it the same way and leaves the guard to refuse.
    spelled = home / "missing" / ".." / ".memtomem" / "stm_proxy.json"
    before = files["default"].read_bytes()
    monkeypatch.setenv(BARE, "[]")

    result = CliRunner().invoke(
        cli, ["init", "--resume", "--client", "skip", "--config", str(spelled), "--json"]
    )

    _assert_refused_json(result, "init")
    assert files["default"].read_bytes() == before


def test_init_resume_on_an_absent_named_file_is_refused(home, monkeypatch):
    # With no file to resume, init would create it: that write is refused.
    target = home / "absent" / "stm_proxy.json"
    args = ["init", "--resume", "--demo", "--client", "skip", "--no-validate", "--lang", "en"]
    args += ["--config", str(target), "--json"]
    monkeypatch.setenv(BARE, "[]")

    result = CliRunner().invoke(cli, args)

    _assert_refused_json(result, "init")
    assert not target.exists()

    monkeypatch.delenv(BARE)
    created = CliRunner().invoke(cli, args)
    assert created.exit_code == 0, created.output
    assert target.exists()


def test_init_resume_on_an_unexpandable_path_reaches_the_guard(home, monkeypatch):
    # ``expanduser`` raises for an unknown user; the exemption must not turn
    # that into a traceback ahead of the refusal.
    monkeypatch.setenv(BARE, "[]")
    args = ["init", "--resume", "--client", "skip", "--json"]

    result = CliRunner().invoke(cli, [*args, "--config", "~no_such_user_1596/stm_proxy.json"])

    _assert_refused_json(result, "init")


def test_init_resume_without_config_is_refused(files, monkeypatch):
    monkeypatch.setenv(BARE, "[]")

    result = CliRunner().invoke(cli, ["init", "--resume", "--client", "skip", "--json"])

    _assert_refused_json(result, "init")


def test_gateway_mode_apply_refuses_and_the_preview_still_runs(files, monkeypatch):
    before = _snapshot(files["default"])
    monkeypatch.setenv(BARE, "{bad")

    applied = CliRunner().invoke(cli, ["gateway", "mode", "review", "--apply"])
    _assert_refused_text(applied)
    assert _snapshot(files["default"]) == before

    preview = CliRunner().invoke(cli, ["gateway", "mode", "review"])
    assert "Preview only" in preview.output, preview.output


def test_gateway_mode_apply_writes_when_the_variable_is_unset(files):
    result = CliRunner().invoke(cli, ["gateway", "mode", "review", "--apply"])
    assert result.exit_code == 0, result.output
    assert json.loads(files["default"].read_text())["exposure"]["profile"] == "review"


def _seed_routable_project(runner: CliRunner) -> None:
    state.save_registry(
        state.RegistryConfig(
            servers={"github": state.RegistryServer(command="github-mcp", prefix="gh")}
        )
    )
    runner.invoke(project_group, ["init"])
    enabled = runner.invoke(project_group, ["enable", "github"])
    assert enabled.exit_code == 0, enabled.output


def test_project_route_apply_refuses(files, monkeypatch):
    runner = CliRunner()
    _seed_routable_project(runner)
    before = _snapshot(files["default"])
    monkeypatch.setenv(BARE, "{bad")

    result = runner.invoke(project_group, ["route", "--apply", "--json"])

    _assert_refused_json(result, "route")
    assert _snapshot(files["default"]) == before


def test_project_route_apply_writes_when_the_variable_is_unset(files):
    runner = CliRunner()
    _seed_routable_project(runner)

    result = runner.invoke(project_group, ["route", "--apply", "--json"])

    assert result.exit_code == 0, result.output
    assert "github" in json.loads(files["default"].read_text())["upstream_servers"]


# ---------------------------------------------------------------------- tune


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_tune_preview_refuses_before_opening_a_store(files, monkeypatch, as_json):
    from memtomem_stm.proxy.metrics_store import MetricsStore

    seeded = MetricsStore(files["default"].parent / "proxy_metrics.db")
    seeded.initialize()
    seeded.close()
    opened: list[object] = []
    real_initialize = MetricsStore.initialize

    def recording(self):
        opened.append(self)
        return real_initialize(self)

    monkeypatch.setattr(MetricsStore, "initialize", recording)
    argv = ["tune", *(["--json"] if as_json else [])]
    CliRunner().invoke(cli, argv)
    assert opened, "positive control: the preview opens the metrics store when unset"

    opened.clear()
    monkeypatch.setenv(BARE, "{bad")
    result = CliRunner().invoke(cli, argv)

    if as_json:
        _assert_refused_json(result, "tune")
    else:
        _assert_refused_text(result)
    assert opened == []


def test_tune_json_apply_is_refused_by_the_write_guard(files, monkeypatch):
    # The callback answers this combination with a usage error (exit 2); exit 1
    # with the refusal shows the decorator's guard ran first. tune's decorator
    # has no JSON envelope, so the refusal is Click's plain error.
    monkeypatch.setenv(BARE, "{bad")

    result = CliRunner().invoke(cli, ["tune", "--json", "--apply"])

    _assert_refused_text(result)
    assert result.stdout == ""


def _seed_tunable(config: Path) -> Path:
    """Config + metrics that make ``tune`` recommend one override (TestTune's)."""
    from memtomem_stm.proxy.metrics import CallMetrics
    from memtomem_stm.proxy.metrics_store import MetricsStore

    metrics_db = config.parent / "tune_metrics.db"
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {"srv": {"prefix": "s", "command": "npx"}},
                "metrics": {"db_path": str(metrics_db)},
            }
        )
    )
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


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit-config"])
def test_tune_apply_refuses_a_real_recommendation(files, monkeypatch, explicit):
    metrics_db = _seed_tunable(files["default"])
    config_dir = files["default"].parent
    args = ["tune", "--apply", "--yes"]
    if explicit:
        args += ["--config", str(files["default"])]
    before = _snapshot(files["default"], metrics_db)
    monkeypatch.setenv(BARE, "{bad")

    refused = CliRunner().invoke(cli, args)

    _assert_refused_text(refused)
    assert _snapshot(files["default"], metrics_db) == before
    assert not list(config_dir.glob("stm_proxy.json.bak-*"))

    monkeypatch.delenv(BARE)
    applied = CliRunner().invoke(cli, args)
    assert "Applied 1 override(s) to 1 tool(s)." in applied.output, applied.output


# --------------------------------------------------------------------- stats


@pytest.mark.parametrize("file_state", ["present", "missing", "invalid"])
def test_stats_reports_the_rejected_environment(files, monkeypatch, caplog, file_state):
    if file_state == "missing":
        files["default"].unlink()
    elif file_state == "invalid":
        files["default"].write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(BARE, "{bad")

    with caplog.at_level("WARNING"):
        result = CliRunner().invoke(cli, ["stats", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["config_status"] == "env_rejected"
    # One overlay collection, so the collector's warning is logged once.
    assert [r.getMessage() for r in caplog.records].count(
        "Ignoring malformed MEMTOMEM_STM_PROXY payload (not valid JSON) — the server "
        "itself rejects this environment at startup"
    ) == 1, caplog.text


def test_stats_still_counts_the_stores_under_a_rejected_environment(files, monkeypatch):
    from memtomem_stm.proxy.metrics import CallMetrics
    from memtomem_stm.proxy.metrics_store import MetricsStore

    store = MetricsStore(files["default"].parent / "proxy_metrics.db")
    store.initialize()
    try:
        store.record(CallMetrics(server="sv", tool="t", original_chars=100, compressed_chars=40))
    finally:
        store.close()
    monkeypatch.setenv(BARE, "{bad")

    result = CliRunner().invoke(cli, ["stats", "--json"])

    document = json.loads(result.stdout)
    assert document["config_status"] == "env_rejected"
    assert document["compression"]["total_calls"] == 1


def test_stats_human_line_names_the_state(files, monkeypatch):
    monkeypatch.setenv(BARE, "{bad")

    result = CliRunner().invoke(cli, ["stats"])

    assert result.exit_code == 0, result.output
    assert f"Config : {files['default'].resolve()} (env_rejected)" in result.output


def test_stats_reports_ok_when_the_variable_is_unset(files):
    result = CliRunner().invoke(cli, ["stats", "--json"])

    assert json.loads(result.stdout)["config_status"] == "ok"


FEEDBACK_ENV = "MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH"


def _seed_surfacing_event(db: Path) -> None:
    import sqlite3

    from memtomem_stm.surfacing.feedback_store import FeedbackStore

    db.parent.mkdir(parents=True, exist_ok=True)
    store = FeedbackStore(db)
    store.initialize()
    store.close()
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO surfacing_events (id, server, tool, memory_ids, scores, created_at) "
            "VALUES ('e1', 'srv', 'search', '[]', '[]', strftime('%s','now'))"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("with_config", [False, True], ids=["no-flag", "config-flag"])
@pytest.mark.parametrize("block", BLOCK_IDS)
def test_stats_reads_the_env_feedback_db_under_a_rejected_block(
    files, home, monkeypatch, caplog, block, with_config
):
    # #1637: the surfacing settings have nothing to do with the rejected proxy
    # block, so the database the environment names is the one counted.
    custom = home / "custom_feedback.db"
    _seed_surfacing_event(custom)
    monkeypatch.setenv(FEEDBACK_ENV, str(custom))
    monkeypatch.setenv(BARE, _blocks(files["alt"])[block])
    args = ["stats", "--json"] + (["--config", str(files["alt"])] if with_config else [])

    with caplog.at_level("WARNING"):
        result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["config_status"] == "env_rejected"
    assert document["surfacing"]["path"] == str(custom.resolve())
    # The default database holds nothing, so this count is the custom one's.
    assert document["surfacing"]["events_total"] == 1
    assert SECRET not in result.output
    assert SECRET not in caplog.text


def test_stats_falls_back_to_the_default_feedback_db_when_the_env_cannot_build(
    files, home, monkeypatch
):
    custom = home / "custom_feedback.db"
    monkeypatch.setenv(FEEDBACK_ENV, str(custom))
    monkeypatch.setenv(BARE, "{bad")

    # Positive control: the same environment without the invalid surfacing
    # value reads the custom database, so the default below is an outcome.
    recovered = json.loads(CliRunner().invoke(cli, ["stats", "--json"]).stdout)
    assert recovered["surfacing"]["path"] == str(custom.resolve())

    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS", "0")
    result = CliRunner().invoke(cli, ["stats", "--json"])

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["config_status"] == "env_rejected"
    default = home / ".memtomem" / "stm_feedback.db"
    assert document["surfacing"]["path"] == str(default.resolve())

"""First-run contracts across the real MCP transport and the user-facing CLI."""

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from click.testing import CliRunner

from helpers import set_home
from memtomem_stm.cli.proxy import cli
from memtomem_stm.cli.try_cmd import _compare, _session
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.proxy.progressive_reads_store import ProgressiveReadsStore

ROOT = Path(__file__).resolve().parents[2]


def test_try_matches_readme_and_isolates_user_state(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    config = tmp_path / "live.json"
    config.write_text("leave this alone", encoding="utf-8")
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(config))
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "false")
    result = CliRunner().invoke(cli, ["try"])
    assert result.exit_code == 0, result.output
    excerpt = (
        (ROOT / "README.md").read_text(encoding="utf-8").split("## Try a long MCP response")[1]
    )
    sample = excerpt.split("```text\n", 1)[1].split("\n```", 1)[0]
    assert sample in result.output
    assert config.read_text(encoding="utf-8") == "leave this alone"
    assert list(tmp_path.iterdir()) == [config]


async def test_documented_search_and_selective_followup_on_wire(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    original, delivered, evidence, calls = await _compare(tmp_path)
    assert original > delivered and calls == 1 and len(evidence) == 2
    cfg = tmp_path / "stm_proxy.json"
    options = json.loads(cfg.read_text(encoding="utf-8"))
    options["upstream_servers"] = {
        "demo": {**options["upstream_servers"]["issue"], "prefix": "demo"}
    }
    cfg.write_text(json.dumps(options), encoding="utf-8")
    example = (ROOT / "docs/getting-started.md").read_text(encoding="utf-8")
    name, args = re.search(r"`(demo__demo_search)\((\{[^}]+\})\)\x60", example).groups()
    async with _session(
        "memtomem_stm",
        tmp_path,
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(cfg),
            "MEMTOMEM_STM_SURFACING__ENABLED": "false",
        },
    ) as client:
        reply = await client.call_tool(name, json.loads(args))
        assert not reply.is_error
        assert "one hour" in reply.content[0].text

    res = CliRunner().invoke(cli, ["stats", "--week", "--json", "--config", str(cfg)])
    assert res.exit_code == 0, res.output
    tools = {r["tool"]: r for r in json.loads(res.output)["mcp"]}
    assert tools["demo_issue_thread"]["select_chunks"] == 1
    assert tools["demo_search"]["observed_calls"] == 1


def test_import_preview_then_verify_and_undo(tmp_path, monkeypatch):
    from memtomem_stm.cli import proxy

    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    monkeypatch.setattr(proxy, "_stdin_is_tty", lambda: True)
    direct = tmp_path / ".mcp.json"
    contents = '{"mcpServers":{"notes":{"command":"my-docs"}}}'
    direct.write_text(contents, encoding="utf-8")
    cfg = tmp_path / "trial.json"
    args = ["add", "--import", "--allow-project-configs", "--config", str(cfg)]
    runner = CliRunner()
    cancelled = runner.invoke(cli, args, input="1\nnotes\nn\n")
    assert cancelled.exit_code == 0, cancelled.output
    assert "Preview: add notes" in cancelled.output and not cfg.exists()
    saved = runner.invoke(cli, args, input="1\nnotes\ny\n")
    assert saved.exit_code == 0, saved.output
    for hint in (
        "mms register --client claude",
        "mms register --client codex",
        "read-only notes__",
        "mms stats --week --source mcp",
        "mms remove",
    ):
        assert hint in saved.output
    assert "notes" in json.loads(cfg.read_text(encoding="utf-8"))["upstream_servers"]
    undone = runner.invoke(cli, ["remove", "--config", str(cfg), "--yes", "--", "notes"])
    assert undone.exit_code == 0, undone.output
    assert json.loads(cfg.read_text(encoding="utf-8"))["upstream_servers"] == {}
    assert direct.read_text(encoding="utf-8") == contents


def test_week_bounds_sources_and_old_data(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    folder = tmp_path / ".memtomem"
    folder.mkdir()
    metrics = MetricsStore(folder / "proxy_metrics.db")
    metrics.initialize()
    today = datetime.now(UTC).date()
    early = today - timedelta(days=7)
    try:
        for server, name, source in (
            ("srv", "read", "mcp"),
            ("other", "read", "mcp"),
            ("builtin:codex", "read", "hook"),
            ("old", "read", "mcp"),
        ):
            metrics.record(
                CallMetrics(
                    server=server,
                    tool=name,
                    source=source,
                    original_chars=300,
                    compressed_chars=100,
                    compression_accounting="initial_response_v1",
                )
            )
        metrics.record_cache_counts(
            {
                (today.isoformat(), "srv", "read"): [3, 300, 0, 0, 0, 0, 0],
                (early.isoformat(), "srv", "read"): [9, 900, 0, 0, 0, 0, 0],
            }
        )
    finally:
        metrics.close()
    with sqlite3.connect(folder / "proxy_metrics.db") as db:
        db.execute("UPDATE proxy_metrics SET created_at=0 WHERE server='old'")
        db.execute("UPDATE proxy_metrics SET compression_accounting=NULL WHERE server='other'")
        # Simulate the retention trigger rolling up an in-window row.
        db.execute("DELETE FROM proxy_metrics WHERE server IN ('srv', 'builtin:codex', 'old')")
    reads = ProgressiveReadsStore(folder / "stm_feedback.db", retention_days=90)
    reads.initialize()
    try:
        reads.record("key", None, "srv", "read", 0, 100, 100, 300, is_initial=True)
        reads.record("key", None, "srv", "read", 100, 100, 200, 300, is_initial=False)
        reads.record_selection("srv", "read")
    finally:
        reads.close()
    runner = CliRunner()
    res = runner.invoke(cli, ["stats", "--week", "--tool", "read", "--json"])
    assert res.exit_code == 0, res.output
    report = json.loads(res.output)
    assert report["mcp"] == [
        {
            "server": "srv",
            "tool": "read",
            "observed_calls": 4,
            "initial_text_chars_saved": 200,
            "cache_hits": 3,
            "read_more": 1,
            "select_chunks": 1,
        },
        {
            "server": "other",
            "tool": "read",
            "observed_calls": 1,
            "initial_text_chars_saved": None,
            "cache_hits": 0,
            "read_more": 0,
            "select_chunks": 0,
        },
    ]
    assert report["hook"] == [{"server": "builtin:codex", "tool": "read", "observations": 1}]
    hook_only = runner.invoke(cli, ["stats", "--week", "--source", "hook", "--json"])
    assert json.loads(hook_only.output)["mcp"] == []
    assert runner.invoke(cli, ["stats", "--week", "--all-time"]).exit_code == 2


def test_empty_week_is_actionable_and_read_only(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    res = CliRunner().invoke(cli, ["stats", "--week"])
    assert res.exit_code == 0 and "read-only tool through STM" in res.output
    assert not list(tmp_path.iterdir())

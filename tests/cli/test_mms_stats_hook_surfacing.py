"""``mms stats``: the line on what surfacing added to hook calls.

The line hangs under the hook figure it describes and reads that figure's own
summary, so it never mixes two reads.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem_stm.cli.proxy import cli
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import MetricsStore

from helpers import set_home


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _db(home: Path) -> Path:
    return home / ".memtomem" / "proxy_metrics.db"


def _hook(original: int, compressed: int, added: int | None, host: str = "claude"):
    return CallMetrics(
        server=f"builtin:{host}",
        tool="Bash",
        original_chars=original,
        compressed_chars=compressed,
        source="hook",
        hook_compression_status="compressed" if compressed < original else "below_threshold",
        surfacing_added_chars=added,
    )


def _mcp(original: int, compressed: int) -> CallMetrics:
    return CallMetrics(
        server="docs",
        tool="search",
        original_chars=original,
        compressed_chars=compressed,
        compression_accounting="initial_response_v1",
    )


def _seed(home: Path, rows: list[CallMetrics]) -> Path:
    path = _db(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    store = MetricsStore(path)
    store.initialize()
    try:
        for row in rows:
            store.record(row)
    finally:
        store.close()
    return path


def _lines(runner: CliRunner, *args: str) -> list[str]:
    result = runner.invoke(cli, ["stats", *args])
    assert result.exit_code == 0, result.output
    return result.output.splitlines()


def _surfacing_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if "surfacing added" in line]


class TestText:
    def test_under_the_hook_source_line_after_its_hosts(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(
            tmp_path,
            [
                _mcp(10_000, 2_000),
                _hook(20_000, 10_000, 1_200),
                _hook(30_000, 30_000, 0, host="codex"),
            ],
        )

        lines = _lines(runner)

        hook = next(i for i, line in enumerate(lines) if line.startswith("    hook  calls: 2"))
        expected = (
            "      surfacing added 1,200 chars on 1 of 2 recorded hook calls; "
            "net 8,800 saved on those calls"
        )
        # Every host line, and the status line under it, comes first.
        assert lines[hook + 1 : hook + 5] == [
            "      codex  calls: 1  chars: 30,000  (measured only: host cannot replace output)",
            "      claude calls: 1  chars: 20,000 -> 10,000  (saved 50.0%)",
            "        status: compressed 1",
            expected,
        ]

    def test_under_the_totals_when_the_hook_is_the_only_source(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(20_000, 10_000, 1_200), _hook(5_000, 5_000, 300)])

        lines = _lines(runner)

        totals = lines.index("  calls: 2  (errors: 0)")
        assert lines[totals + 2 : totals + 4] == [
            "    status: below_threshold 1, compressed 1",
            "    surfacing added 1,500 chars on 2 of 2 recorded hook calls; "
            "net 8,500 saved on those calls",
        ]

    def test_a_negative_net_says_added(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(6_000, 6_000, 1_500)])

        assert _surfacing_lines(_lines(runner)) == [
            "    surfacing added 1,500 chars on 1 of 1 recorded hook call; "
            "net 1,500 added on that call"
        ]

    def test_nothing_added_and_nothing_saved(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(6_000, 6_000, 0), _hook(7_000, 7_000, 0)])

        assert _surfacing_lines(_lines(runner)) == [
            "    surfacing added 0 chars on 0 of 2 recorded hook calls; net 0 saved on those calls"
        ]

    def test_calls_that_did_not_record_it_are_counted_apart(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(9_000, 1_000, None), _hook(2_000, 1_000, 400)])

        assert _surfacing_lines(_lines(runner)) == [
            "    surfacing added 400 chars on 1 of 1 recorded hook call; "
            "net 600 saved on that call (1 hook call did not record it)"
        ]

    def test_counts_above_one_take_the_plural(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(
            tmp_path,
            [_hook(9_000, 1_000, None), _hook(9_000, 1_000, None)]
            + [_hook(2_000, 1_000, 400), _hook(2_000, 1_000, 0)],
        )

        assert _surfacing_lines(_lines(runner)) == [
            "    surfacing added 400 chars on 1 of 2 recorded hook calls; "
            "net 1,600 saved on those calls (2 hook calls did not record it)"
        ]

    def test_no_recorded_call(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(9_000, 1_000, None), _hook(2_000, 1_000, None)])

        assert _surfacing_lines(_lines(runner)) == [
            "    surfacing added: not recorded on 2 hook calls"
        ]

    @pytest.mark.parametrize("args", [("--all-time",), ("--source", "mcp")])
    def test_left_out(self, runner, tmp_path, monkeypatch, args):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000), _hook(20_000, 10_000, 1_200)])

        assert _surfacing_lines(_lines(runner, *args)) == []

    def test_no_hook_rows(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000)])

        assert _surfacing_lines(_lines(runner)) == []

    def test_a_row_written_after_the_totals_were_read_is_not_in_the_line_under_them(
        self, runner, tmp_path, monkeypatch
    ):
        """Hook-only file, one host: the line hangs under the aggregate, so it
        must come from the aggregate's read, not from the later hook read."""
        from memtomem_stm.proxy import metrics_store

        set_home(monkeypatch, tmp_path)
        db = _seed(tmp_path, [_hook(20_000, 10_000, 1_000)])
        real = metrics_store.read_compression_summary
        reads: list[object] = []

        def _write_after_first_read(*args, **kwargs):
            result = real(*args, **kwargs)
            if not reads:
                _seed(tmp_path, [_hook(50_000, 10_000, 7_000)])
            reads.append(kwargs.get("source"))
            return result

        monkeypatch.setattr(metrics_store, "read_compression_summary", _write_after_first_read)

        lines = _lines(runner)

        assert reads[0] is None  # the aggregate was read first, then the row landed
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone() == (2,)
        finally:
            conn.close()
        assert "  calls: 1  (errors: 0)" in lines
        assert _surfacing_lines(lines) == [
            "    surfacing added 1,000 chars on 1 of 1 recorded hook call; "
            "net 9,000 saved on that call"
        ]

    def test_under_the_hook_source_line_it_reads_the_hook_summary(
        self, runner, tmp_path, monkeypatch
    ):
        """Both sources present: the hook line comes from the later hook read,
        so the surfacing line under it must too — not from the aggregate read
        before it, nor from any read after it."""
        from memtomem_stm.proxy import metrics_store

        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000), _hook(20_000, 10_000, 1_000)])
        real = metrics_store.read_compression_summary
        reads: list[object] = []

        def _write_after_first_read(*args, **kwargs):
            result = real(*args, **kwargs)
            if not reads:
                _seed(tmp_path, [_hook(50_000, 10_000, 7_000)])
            elif kwargs.get("source") == "hook":
                _seed(tmp_path, [_hook(90_000, 10_000, 30_000)])  # after the hook read
            reads.append(kwargs.get("source"))
            return result

        monkeypatch.setattr(metrics_store, "read_compression_summary", _write_after_first_read)

        lines = _lines(runner)

        assert reads[0] is None
        assert "hook" in reads[1:]
        assert any(line.startswith("    hook  calls: 2") for line in lines)
        assert _surfacing_lines(lines) == [
            "      surfacing added 8,000 chars on 2 of 2 recorded hook calls; "
            "net 42,000 saved on those calls"
        ]


class TestJson:
    def test_the_object_rides_with_each_summary(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000), _hook(20_000, 10_000, 1_200)])

        data = json.loads(runner.invoke(cli, ["stats", "--json"]).output)

        expected = {
            "recorded_calls": 1,
            "unrecorded_calls": 0,
            "adding_calls": 1,
            "added_chars": 1_200,
            "saved_chars": 10_000,
            "net_saved_chars": 8_800,
        }
        assert data["compression"]["hook_surfacing"] == expected
        assert data["compression_by_source"]["hook"]["hook_surfacing"] == expected
        assert data["compression_by_source"]["mcp"]["hook_surfacing"] == dict.fromkeys(expected, 0)

    def test_null_under_all_time(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(20_000, 10_000, 1_200)])

        data = json.loads(runner.invoke(cli, ["stats", "--json", "--all-time"]).output)

        assert data["compression"]["available"] is True
        assert data["compression"]["hook_surfacing"] is None

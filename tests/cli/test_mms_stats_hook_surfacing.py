"""``mms stats``: the lines on what surfacing added to hook calls, MCP calls
and cache hits.

Each line hangs under the figure it describes and reads that figure's own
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


def _mcp(
    original: int,
    compressed: int,
    added: int | None = None,
    accounting: str = "initial_response_v1",
) -> CallMetrics:
    return CallMetrics(
        server="docs",
        tool="search",
        original_chars=original,
        compressed_chars=compressed,
        compression_accounting=accounting,
        surfacing_added_chars=added,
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


def _execute(db: Path, statement: str) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _lines(runner: CliRunner, *args: str) -> list[str]:
    result = runner.invoke(cli, ["stats", *args])
    assert result.exit_code == 0, result.output
    return result.output.splitlines()


def _surfacing_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if "surfacing added" in line]


_BOTH_READERS = pytest.mark.parametrize(
    ("reader", "flags"),
    [("read_compression_summary", []), ("read_compression_all_time", ["--all-time"])],
    ids=["retained", "all-time"],
)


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
            "        status: compressed 1 (20,000 chars)",
            expected,
        ]

    def test_under_the_totals_when_the_hook_is_the_only_source(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_hook(20_000, 10_000, 1_200), _hook(5_000, 5_000, 300)])

        lines = _lines(runner)

        totals = lines.index("  calls: 2  (errors: 0)")
        assert lines[totals + 2 : totals + 4] == [
            "    status: below_threshold 1 (5,000 chars), compressed 1 (20,000 chars)",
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

    @pytest.mark.parametrize("source", [[], ["--source", "hook"], ["--source", "mcp"]])
    def test_all_time_counts_trimmed_calls_of_both_sources(
        self, runner, tmp_path, monkeypatch, source
    ):
        set_home(monkeypatch, tmp_path)
        db = _seed(tmp_path, [_mcp(10_000, 2_000, 50), _hook(20_000, 10_000, 1_200)])
        _execute(db, "DELETE FROM proxy_metrics")
        _seed(tmp_path, [_hook(5_000, 5_000, 300)])

        indent = "    " if source else "      "
        hook = (
            f"{indent}surfacing added 1,500 chars on 2 of 2 recorded hook calls; "
            "net 8,500 saved on those calls"
        )
        mcp = (
            f"{indent}surfacing added 50 chars on 1 of 1 recorded MCP call; "
            "net 7,950 saved on that call"
        )
        lines = _surfacing_lines(_lines(runner, "--all-time", *source))
        if source:
            assert lines == [hook if source[1] == "hook" else mcp]
        else:
            assert sorted(lines) == sorted([hook, mcp])

    @pytest.mark.parametrize("with_hook", [False, True])
    @pytest.mark.parametrize(
        ("added", "expected"),
        [
            (
                [100, None],
                "surfacing added 100 chars on 1 of 1 recorded MCP call; net 900 saved on that "
                "call (no usable value for 1 MCP call)",
            ),
            ([None, None], "surfacing added: no usable value for 2 MCP calls"),
        ],
    )
    def test_all_time_words_an_unrecorded_mcp_call_as_the_hook_line_does(
        self, runner, tmp_path, monkeypatch, added, expected, with_hook
    ):
        set_home(monkeypatch, tmp_path)
        rows = [_mcp(2_000, 1_000, value) for value in added]
        db = _seed(tmp_path, [*rows, *([_hook(10, 10, 0)] if with_hook else [])])
        _execute(db, "DELETE FROM proxy_metrics")

        lines = _surfacing_lines(_lines(runner, "--all-time"))

        assert [line.strip() for line in lines if "MCP call" in line] == [expected]

    @pytest.mark.parametrize("with_hook", [False, True])
    @pytest.mark.parametrize(
        ("trimmed_before", "later", "expected"),
        [
            (1, [], ["surfacing added: not kept for 1 earlier MCP call (text or structured)"]),
            (
                2,
                [300],
                [
                    "surfacing added 300 chars on 1 of 1 recorded MCP call; net 700 saved on that "
                    "call",
                    "surfacing added: not kept for 2 earlier MCP calls (text or structured)",
                ],
            ),
        ],
    )
    def test_calls_trimmed_before_the_table_existed_get_a_line_of_their_own(
        self, runner, tmp_path, monkeypatch, trimmed_before, later, expected, with_hook
    ):
        set_home(monkeypatch, tmp_path)
        table = "proxy_metrics_mcp_surfacing"
        db = _seed(tmp_path, [_mcp(2_000, 1_000, 5)] * trimmed_before)
        for statement in (
            f"DROP TRIGGER {table}_rollup_on_delete_v1",
            f"DROP TRIGGER {table}_follow_daily_delete_v1",
            f"DROP TABLE {table}_daily",
            "DELETE FROM proxy_metrics",
            "DELETE FROM metrics_meta WHERE key = 'schema_fingerprint'",
        ):
            _execute(db, statement)
        hook = [_hook(10, 10, 0)] if with_hook else []
        _seed(tmp_path, [*(_mcp(2_000, 1_000, value) for value in later), *hook])

        lines = _lines(runner, "--all-time")

        indent = "      " if with_hook else "    "
        assert [line for line in _surfacing_lines(lines) if "MCP call" in line] == [
            indent + line for line in expected
        ]
        assert not any("not kept" in line for line in _surfacing_lines(_lines(runner)))

    def test_all_time_counts_trimmed_structured_deliveries(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        structured = "initial_structured_v1"
        db = _seed(
            tmp_path,
            [_mcp(10_000, 2_000, 300, structured), _mcp(10_000, 2_000, None, structured)],
        )
        _execute(db, "DELETE FROM proxy_metrics")

        assert _surfacing_lines(_lines(runner, "--all-time")) == [
            "    surfacing added 300 chars on 1 of 1 recorded structured call "
            "(before JSON escaping) (no usable value for 1 structured call)"
        ]

    def test_the_mcp_lines_are_left_out_when_their_rollup_does_not_add_up(
        self, runner, tmp_path, monkeypatch
    ):
        set_home(monkeypatch, tmp_path)
        db = _seed(tmp_path, [_mcp(10, 5, 1), _mcp(10, 5, 1, "initial_structured_v1")])
        assert len(_surfacing_lines(_lines(runner, "--all-time"))) == 2
        _execute(db, "DROP TRIGGER proxy_metrics_mcp_surfacing_rollup_on_delete_v1")

        lines = _lines(runner, "--all-time")

        assert _surfacing_lines(lines) == []
        assert "  calls: 2  (errors: 0)" in lines

    @pytest.mark.parametrize("with_mcp", [False, True])
    @pytest.mark.parametrize(
        ("added", "expected"),
        [
            (
                [100, None],
                "surfacing added 100 chars on 1 of 1 recorded hook call; net 900 saved on that "
                "call (no usable value for 1 hook call)",
            ),
            (
                [100, 0, None, None],
                "surfacing added 100 chars on 1 of 2 recorded hook calls; net 1,900 saved on "
                "those calls (no usable value for 2 hook calls)",
            ),
            ([None], "surfacing added: no usable value for 1 hook call"),
            ([None, None], "surfacing added: no usable value for 2 hook calls"),
        ],
    )
    def test_all_time_does_not_say_a_trimmed_call_recorded_nothing(
        self, runner, tmp_path, monkeypatch, added, expected, with_mcp
    ):
        set_home(monkeypatch, tmp_path)
        rows = [_hook(2_000, 1_000, value) for value in added]
        db = _seed(tmp_path, [*rows, *([_mcp(10, 10)] if with_mcp else [])])
        _execute(db, "DELETE FROM proxy_metrics")

        lines = _lines(runner, "--all-time")

        hook_lines = [line for line in _surfacing_lines(lines) if "hook call" in line]
        assert [line.strip() for line in hook_lines] == [expected]

    def test_left_out_under_all_time_when_its_rollup_does_not_add_up(
        self, runner, tmp_path, monkeypatch
    ):
        set_home(monkeypatch, tmp_path)
        db = _seed(tmp_path, [_hook(20_000, 10_000, 1_200)])
        assert len(_surfacing_lines(_lines(runner, "--all-time"))) == 1
        _execute(db, "DROP TRIGGER proxy_metrics_hook_surfacing_rollup_on_delete_v1")

        lines = _lines(runner, "--all-time")

        assert _surfacing_lines(lines) == []
        assert "  calls: 1  (errors: 0)" in lines

    def test_a_source_filter_leaves_the_other_sources_line_out(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000, 50), _hook(20_000, 10_000, 1_200)])

        assert _surfacing_lines(_lines(runner, "--source", "mcp")) == [
            "    surfacing added 50 chars on 1 of 1 recorded MCP call; net 7,950 saved on that call"
        ]
        assert _surfacing_lines(_lines(runner, "--source", "hook")) == [
            "    surfacing added 1,200 chars on 1 of 1 recorded hook call; "
            "net 8,800 saved on that call"
        ]

    def test_error_rows_alone_print_no_line(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        error = CallMetrics(
            server="docs", tool="search", original_chars=0, compressed_chars=0, is_error=True
        )
        _seed(tmp_path, [error])

        assert _surfacing_lines(_lines(runner)) == []

    def test_the_mcp_line_follows_the_mcp_source_line(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        _seed(
            tmp_path,
            [
                _mcp(10_000, 2_000, 1_500),
                _mcp(1_000, 1_000, 0),
                _mcp(500, 100),
                _hook(20_000, 10_000, 1_200),
            ],
        )

        lines = _lines(runner)

        mcp = next(i for i, line in enumerate(lines) if line.startswith("    mcp   calls: 3"))
        assert lines[mcp + 1] == (
            "      surfacing added 1,500 chars on 1 of 2 recorded MCP calls; "
            "net 6,500 saved on those calls (1 MCP call did not record it)"
        )

    def test_structured_deliveries_have_their_own_line_without_a_net(
        self, runner, tmp_path, monkeypatch
    ):
        set_home(monkeypatch, tmp_path)
        structured = "initial_structured_v1"
        _seed(
            tmp_path,
            [
                _mcp(10_000, 2_000, 300, structured),
                _mcp(10_000, 2_000, 0, structured),
                _mcp(10_000, 2_000, None, structured),
            ],
        )

        lines = _lines(runner)

        at = next(i for i, line in enumerate(lines) if line.startswith("  Structured delivery: 3"))
        assert lines[at + 1] == (
            "    surfacing added 300 chars on 1 of 2 recorded structured calls "
            "(before JSON escaping) (1 structured call did not record it)"
        )
        assert _surfacing_lines(lines) == [lines[at + 1]]

    @pytest.mark.parametrize(
        ("counts", "expected"),
        [
            (
                [3, 900, 0, 0, 2, 1, 400],
                "    surfacing added 400 chars on 1 of 2 recorded hits (1 hit did not record it)",
            ),
            ([1, 900, 0, 0, 1, 1, 400], "    surfacing added 400 chars on 1 of 1 recorded hit"),
            ([2, 900, 0, 0, 0, 0, 0], "    surfacing added: not recorded on 2 hits"),
            ([0, 0, 4, 0, 0, 0, 0], None),
        ],
    )
    @pytest.mark.parametrize("args", [(), ("--all-time",)])
    def test_cache_hits(self, runner, tmp_path, monkeypatch, counts, expected, args):
        set_home(monkeypatch, tmp_path)
        store = MetricsStore(_seed(tmp_path, []))
        store.initialize()
        store.record_cache_counts({("2026-12-01", "docs", "search"): counts})
        store.close()

        lines = _lines(runner, *args)

        at = next(i for i, line in enumerate(lines) if line.startswith("  served from cache:"))
        assert _surfacing_lines(lines) == ([expected] if expected else [])
        if expected:
            assert lines[at + 1] == expected

    @_BOTH_READERS
    def test_a_row_written_after_the_totals_were_read_is_not_in_the_line_under_them(
        self, runner, tmp_path, monkeypatch, reader, flags
    ):
        """Hook-only file, one host: the line hangs under the aggregate, so it
        must come from the aggregate's read, not from the later hook read."""
        from memtomem_stm.proxy import metrics_store

        set_home(monkeypatch, tmp_path)
        db = _seed(tmp_path, [_hook(20_000, 10_000, 1_000)])
        real = getattr(metrics_store, reader)
        reads: list[object] = []

        def _write_after_first_read(*args, **kwargs):
            result = real(*args, **kwargs)
            if not reads:
                _seed(tmp_path, [_hook(50_000, 10_000, 7_000)])
            reads.append(kwargs.get("source"))
            return result

        monkeypatch.setattr(metrics_store, reader, _write_after_first_read)

        lines = _lines(runner, *flags)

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

    @_BOTH_READERS
    def test_under_the_hook_source_line_it_reads_the_hook_summary(
        self, runner, tmp_path, monkeypatch, reader, flags
    ):
        """Both sources present: the hook line comes from the later hook read,
        so the surfacing line under it must too — not from the aggregate read
        before it, nor from any read after it."""
        from memtomem_stm.proxy import metrics_store

        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000, 0), _hook(20_000, 10_000, 1_000)])
        real = getattr(metrics_store, reader)
        reads: list[object] = []

        def _write_after_first_read(*args, **kwargs):
            result = real(*args, **kwargs)
            if not reads:
                _seed(tmp_path, [_hook(50_000, 10_000, 7_000)])
            elif kwargs.get("source") == "hook":
                _seed(tmp_path, [_hook(90_000, 10_000, 30_000)])  # after the hook read
            reads.append(kwargs.get("source"))
            return result

        monkeypatch.setattr(metrics_store, reader, _write_after_first_read)

        lines = _lines(runner, *flags)

        assert reads[0] is None
        assert "hook" in reads[1:]
        assert any(line.startswith("    hook  calls: 2") for line in lines)
        mcp = "surfacing added 0 chars on 0 of 1 recorded MCP call; net 8,000 saved on that call"
        assert _surfacing_lines(lines) == [
            f"      {mcp}",
            "      surfacing added 8,000 chars on 2 of 2 recorded hook calls; "
            "net 42,000 saved on those calls",
        ]

    @_BOTH_READERS
    def test_under_the_mcp_source_line_it_reads_the_mcp_summary(
        self, runner, tmp_path, monkeypatch, reader, flags
    ):
        """An MCP row lands between the aggregate read and the MCP one: the
        line under the MCP figure counts it, as that figure does."""
        from memtomem_stm.proxy import metrics_store

        set_home(monkeypatch, tmp_path)
        _seed(tmp_path, [_mcp(10_000, 2_000, 100), _hook(20_000, 10_000, 1_000)])
        real = getattr(metrics_store, reader)
        reads: list[object] = []

        def _write_after_first_read(*args, **kwargs):
            result = real(*args, **kwargs)
            if not reads:
                _seed(tmp_path, [_mcp(5_000, 1_000, 700)])
            reads.append(kwargs.get("source"))
            return result

        monkeypatch.setattr(metrics_store, reader, _write_after_first_read)

        lines = _lines(runner, *flags)

        assert reads[0] is None
        mcp = next(i for i, line in enumerate(lines) if line.startswith("    mcp   calls: 2"))
        assert lines[mcp + 1] == (
            "      surfacing added 800 chars on 2 of 2 recorded MCP calls; "
            "net 11,200 saved on those calls"
        )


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
        mcp = data["compression_by_source"]["mcp"]["mcp_surfacing"]
        assert data["compression"]["mcp_surfacing"] == mcp
        assert (mcp["recorded_calls"], mcp["unrecorded_calls"]) == (0, 1)
        assert mcp["structured"]["unrecorded_calls"] == 0
        assert data["cache"]["surfacing"] == {
            "recorded_hits": 0,
            "unrecorded_hits": 0,
            "adding_hits": 0,
            "added_chars": 0,
        }

    def test_all_time(self, runner, tmp_path, monkeypatch):
        set_home(monkeypatch, tmp_path)
        db = _seed(tmp_path, [_mcp(10_000, 2_000, 50), _hook(20_000, 10_000, 1_200)])
        _execute(db, "DELETE FROM proxy_metrics")

        data = json.loads(runner.invoke(cli, ["stats", "--json", "--all-time"]).output)

        expected = {
            "recorded_calls": 1,
            "unrecorded_calls": 0,
            "adding_calls": 1,
            "added_chars": 1_200,
            "saved_chars": 10_000,
            "net_saved_chars": 8_800,
        }
        by_source = data["compression_by_source"]
        assert data["compression"]["hook_surfacing"] == expected
        assert by_source["hook"]["hook_surfacing"] == expected
        assert by_source["mcp"]["hook_surfacing"] == dict.fromkeys(expected, 0)
        structured = {
            "recorded_calls": 0,
            "unrecorded_calls": 0,
            "adding_calls": 0,
            "added_chars": 0,
        }
        mcp = {
            "recorded_calls": 1,
            "unrecorded_calls": 0,
            "adding_calls": 1,
            "added_chars": 50,
            "saved_chars": 8_000,
            "net_saved_chars": 7_950,
            "not_kept_calls": 0,
            "structured": structured,
        }
        assert data["compression"]["mcp_surfacing"] == mcp
        assert by_source["mcp"]["mcp_surfacing"] == mcp
        assert by_source["hook"]["mcp_surfacing"] == {
            **dict.fromkeys(mcp, 0),
            "structured": structured,
        }

        _execute(db, "DROP TRIGGER proxy_metrics_hook_surfacing_rollup_on_delete_v1")
        data = json.loads(runner.invoke(cli, ["stats", "--json", "--all-time"]).output)
        assert data["compression"]["available"] is True
        assert data["compression"]["hook_surfacing"] is None

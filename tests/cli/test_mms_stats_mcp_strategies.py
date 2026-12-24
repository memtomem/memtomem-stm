"""``mms stats`` names the recorded strategy under a 0.0% MCP row (#1849).

The counts cover every text-accounted MCP call of the tool, not only the calls
that saved nothing: cleaning alone can take a character off each call, which
leaves a row that prints 0.0% without one no-save call.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from memtomem_stm.cli.proxy import cli
from memtomem_stm.proxy import metrics_store
from memtomem_stm.proxy.metrics import (
    METADATA_BYPASS_STRATEGY,
    STRUCTURED_BYPASS_STRATEGY,
    CallMetrics,
)
from memtomem_stm.proxy.metrics_store import (
    MetricsStore,
    read_compression_all_time,
    read_compression_summary,
)
from helpers import set_home

_NOTE = "strategy `none`: compression was skipped"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_home(monkeypatch, tmp_path)
    path = tmp_path / ".memtomem" / "proxy_metrics.db"
    path.parent.mkdir(parents=True)
    return path


def _call(
    tool: str = "read",
    strategy: str | None = "none",
    *,
    server: str = "up",
    orig: int = 100,
    comp: int | None = None,
    **kwargs: Any,
) -> CallMetrics:
    return CallMetrics(
        server=server,
        tool=tool,
        original_chars=orig,
        compressed_chars=orig if comp is None else comp,
        compression_strategy=strategy,
        **kwargs,
    )


def _seed(db: Path, *calls: CallMetrics) -> None:
    store = MetricsStore(db)
    store.initialize()
    try:
        for call in calls:
            assert store.record(call)
    finally:
        store.close()


def _execute(db: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    raw = sqlite3.connect(str(db))
    try:
        raw.execute(sql, params)
        raw.commit()
    finally:
        raw.close()


def _stats(*args: str) -> str:
    result = CliRunner().invoke(cli, ["stats", *args])
    assert result.exit_code == 0, result.output
    return result.output


def _json(*args: str) -> dict[str, Any]:
    return json.loads(_stats("--json", *args))


def _after_row(output: str, tool: str) -> str:
    """The line printed right after *tool*'s table row."""
    lines = output.splitlines()
    (row,) = [i for i, line in enumerate(lines) if line.split()[1:2] == [tool]]
    return lines[row + 1] if row + 1 < len(lines) else ""


def _counts(db: Path, **filters: Any) -> dict[tuple[str, str], dict[tuple[str | None, bool], int]]:
    value: Any = read_compression_summary(db, with_mcp_strategies=True, **filters)["mcp_strategies"]
    assert value["scope"] == "retained"
    out: dict[tuple[str, str], dict[tuple[str | None, bool], int]] = {}
    for row in value["rows"]:
        group = out.setdefault((row["server"], row["tool"]), {})
        key = (row["strategy"], row["is_error"])
        assert key not in group
        group[key] = row["calls"]
    return out


_MIXED = [
    *[_call() for _ in range(4)],
    *[_call(strategy="truncate", comp=40) for _ in range(3)],
    _call(strategy=None, orig=0),
    _call(strategy=None, is_error=True, comp=0),
    _call(strategy="truncate", is_error=True, comp=0),
]


class TestReader:
    def test_counts_each_label_and_folds_errors_into_one_group(self, db: Path) -> None:
        _seed(db, *_MIXED, _call("other_tool", "hybrid"))

        assert _counts(db) == {
            ("up", "read"): {
                ("none", False): 4,
                ("truncate", False): 3,
                (None, False): 1,
                (None, True): 2,
            },
            ("up", "other_tool"): {("hybrid", False): 1},
        }

    def test_groups_sum_to_the_calls_of_the_table_row(self, db: Path) -> None:
        structured = _call(strategy="selective", compression_accounting="initial_structured_v1")
        _seed(db, *_MIXED, structured, _call("other_tool"))

        summary: Any = read_compression_summary(db, source="mcp")
        table = {(r["server"], r["tool"]): r["calls"] for r in summary["by_tool"]}

        assert table == {("up", "read"): 10, ("up", "other_tool"): 1}
        assert {k: sum(v.values()) for k, v in _counts(db, source="mcp").items()} == table

    def test_a_hook_row_with_the_same_server_and_tool_is_not_counted(self, db: Path) -> None:
        _seed(
            db,
            _call("Bash", server="builtin:claude"),
            _call("Bash", "truncate", server="builtin:claude", source="hook"),
        )

        assert _counts(db) == {("builtin:claude", "Bash"): {("none", False): 1}}

    def test_tool_filter(self, db: Path) -> None:
        _seed(db, _call(), _call("other_tool"))

        assert _counts(db, tool="read") == {("up", "read"): {("none", False): 1}}
        assert _counts(db, tool="\ud800") == {}

    def test_not_read_unless_asked_for_or_under_hook(self, db: Path) -> None:
        _seed(db, _call())

        assert "mcp_strategies" not in read_compression_summary(db)
        hook = read_compression_summary(db, source="hook", with_mcp_strategies=True)
        assert hook["mcp_strategies"] is None

    def test_a_db_without_the_later_columns_reports_unrecorded_calls(self, db: Path) -> None:
        _execute(
            db,
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY, server TEXT, tool TEXT, "
            "original_chars INTEGER, compressed_chars INTEGER, created_at REAL)",
        )
        _execute(db, "INSERT INTO proxy_metrics VALUES (1, 'up', 'read', 5, 5, 1.0)")

        assert _counts(db) == {("up", "read"): {(None, False): 1}}

    def test_a_blob_label_reads_as_other(self, db: Path) -> None:
        _seed(db, _call())
        _execute(db, "UPDATE proxy_metrics SET compression_strategy = ?", (b"none",))

        assert _counts(db) == {("up", "read"): {("other", False): 1}}
        (tool,) = _json()["mcp_strategies"]["by_tool"]
        assert tool["strategies"] == [{"strategy": "other", "is_error": False, "calls": 1}]

    def test_an_undecodable_label_costs_the_breakdown_only(self, db: Path) -> None:
        _seed(db, _call())
        _execute(db, "UPDATE proxy_metrics SET compression_strategy = CAST(x'ff' AS TEXT)")

        summary = read_compression_summary(db, with_mcp_strategies=True)

        assert summary["mcp_strategies"] is None
        assert (summary["error"], summary["total_calls"]) == (None, 1)
        assert _json()["mcp_strategies"] is None
        assert "strategy:" not in _stats()

    def test_a_row_committed_between_the_two_queries_is_in_neither(
        self, db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed(db, _call())
        real = metrics_store._read_mcp_strategies
        seen: list[int] = []

        def _commit_then_read(conn: sqlite3.Connection, *args: Any, **kwargs: Any) -> Any:
            _seed(db, _call(strategy="truncate"))
            fresh = sqlite3.connect(str(db))
            seen.append(fresh.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()[0])
            fresh.close()
            return real(conn, *args, **kwargs)

        monkeypatch.setattr(metrics_store, "_read_mcp_strategies", _commit_then_read)

        summary: Any = read_compression_summary(db, with_mcp_strategies=True)

        assert seen == [2]  # the second row was committed before the strategy query
        assert summary["total_calls"] == 1
        assert [(r["strategy"], r["calls"]) for r in summary["mcp_strategies"]["rows"]] == [
            ("none", 1)
        ]


class TestText:
    def test_line_under_a_row_that_saved_nothing(self, db: Path) -> None:
        _seed(
            db,
            *[_call() for _ in range(2)],
            *[_call(strategy="truncate") for _ in range(3)],
            *[_call(strategy=None, orig=0) for _ in range(4)],
            *[_call(strategy=None, is_error=True, orig=0) for _ in range(5)],
            _call("other_tool"),
        )

        output = _stats()

        # Recorded labels by count, then the calls that name none, whatever their count.
        assert _after_row(output, "read") == (
            "      strategy: truncate 3, none 2, not recorded 4, error 5"
        )
        # One note for the table, after every row that shows the label.
        assert _after_row(output, "other_tool") == "      strategy: none 1"
        assert output.count(_NOTE) == 1
        assert output.index(_NOTE) > output.rindex("strategy: ")

    def test_a_row_rounded_to_zero_gets_the_line_and_a_saving_row_does_not(self, db: Path) -> None:
        _seed(
            db,
            _call("rounded", orig=10_000, comp=9_999),
            _call("saving", orig=10_000, comp=9_990),
            _call("grew", "truncate", orig=100, comp=150),
        )

        output = _stats()

        assert _after_row(output, "rounded") == "      strategy: none 1"
        assert _after_row(output, "grew") == "      strategy: truncate 1"
        assert output.count("strategy:") == 2
        assert " 0.1%" in output

    def test_a_label_is_escaped(self, db: Path) -> None:
        _seed(db, _call(strategy="none\rread"))

        output = _stats()

        assert "\r" not in output
        assert "strategy: none\\u000Dread 1" in output

    @pytest.mark.parametrize("label", [METADATA_BYPASS_STRATEGY, STRUCTURED_BYPASS_STRATEGY])
    def test_bypass_labels_are_counted_without_the_none_note(self, db: Path, label: str) -> None:
        _seed(db, _call(strategy=label, compression_accounting="initial_response_v1"))

        output = _stats()

        assert _after_row(output, "read") == f"      strategy: {label.replace('→', '->')} 1"
        assert _NOTE not in output
        (tool,) = _json()["mcp_strategies"]["by_tool"]
        assert tool["strategies"] == [{"strategy": label, "is_error": False, "calls": 1}]

    def test_the_line_shares_the_snapshot_of_the_table(
        self, db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed(db, _call())
        real = metrics_store.read_compression_summary
        reads: list[Any] = []

        def _write_after_first_read(*args: Any, **kwargs: Any) -> Any:
            result = real(*args, **kwargs)
            if not reads:
                _seed(db, _call())
            reads.append(kwargs.get("source"))
            return result

        monkeypatch.setattr(metrics_store, "read_compression_summary", _write_after_first_read)

        output = _stats()

        assert reads[0] is None
        assert "  calls: 1  (errors: 0)" in output.splitlines()
        (row,) = [line.split() for line in output.splitlines() if line.split()[1:2] == ["read"]]
        assert row == ["up", "read", "1", "100", "100", "0.0%"]
        assert _after_row(output, "read") == "      strategy: none 1"


class TestAllTime:
    def test_retained_calls_only_under_the_all_time_ratio(self, db: Path) -> None:
        _seed(
            db,
            # Trimmed calls saved, the retained one did not: 45.0% all time.
            _call("saved_then_not", "truncate", orig=1000, comp=100),
            _call("saved_then_not", orig=1000),
            # Trimmed calls grew by what the retained one saved: 0.0% all time.
            _call("grew_then_saved", "truncate", orig=1000, comp=1500),
            _call("grew_then_saved", "hybrid", orig=1000, comp=500),
            _call("all_trimmed", "schema_pruning"),
        )
        _execute(
            db,
            "DELETE FROM proxy_metrics WHERE compression_strategy IN ('truncate', 'schema_pruning')",
        )

        output = _stats("--all-time")

        assert _after_row(output, "grew_then_saved") == (
            "      strategy: hybrid 1  (retained rows)"
        )
        assert output.count("strategy:") == 1
        assert "all_trimmed" in output
        # The retained window alone decides the other way round.
        assert _after_row(_stats(), "saved_then_not") == "      strategy: none 1"

        value: Any = read_compression_all_time(db, with_mcp_strategies=True)["mcp_strategies"]
        assert value["scope"] == "retained"
        assert {(r["tool"], r["strategy"], r["calls"]) for r in value["rows"]} == {
            ("saved_then_not", "none", 1),
            ("grew_then_saved", "hybrid", 1),
        }
        assert _json("--all-time")["mcp_strategies"]["scope"] == "retained"


class TestJson:
    def test_shape(self, db: Path) -> None:
        _seed(db, *_MIXED, _call("saving", "truncate", comp=10))

        data = _json()

        assert data["mcp_strategies"] == {
            "scope": "retained",
            "by_tool": [
                {
                    "server": "up",
                    "tool": "read",
                    "strategies": [
                        {"strategy": "none", "is_error": False, "calls": 4},
                        {"strategy": "truncate", "is_error": False, "calls": 3},
                        {"strategy": None, "is_error": False, "calls": 1},
                        {"strategy": None, "is_error": True, "calls": 2},
                    ],
                },
                {
                    "server": "up",
                    "tool": "saving",
                    "strategies": [{"strategy": "truncate", "is_error": False, "calls": 1}],
                },
            ],
        }
        # Reported once, not repeated inside the summaries it was read with.
        assert "mcp_strategies" not in data["compression"]
        assert "mcp_strategies" not in data["compression_by_source"]["mcp"]

    def test_empty_is_not_unavailable(self, db: Path) -> None:
        assert _json()["mcp_strategies"] is None
        _seed(db, _call("Bash", server="builtin:claude", source="hook"))

        assert _json()["mcp_strategies"] == {"scope": "retained", "by_tool": []}
        assert _json("--source", "hook")["mcp_strategies"] is None

    def test_a_label_reaches_a_cp1252_stdout(self, db: Path) -> None:
        _seed(db, _call(strategy=METADATA_BYPASS_STRATEGY), _call("back\\→slash"))

        result = CliRunner(charset="cp1252").invoke(cli, ["stats", "--json"])

        assert result.exit_code == 0, result.exception
        by_tool = json.loads(result.stdout_bytes)["mcp_strategies"]["by_tool"]
        assert {t["tool"]: t["strategies"][0]["strategy"] for t in by_tool} == {
            "read": METADATA_BYPASS_STRATEGY,
            "back\\→slash": "none",
        }

    def test_names_stay_readable(self, db: Path) -> None:
        _seed(db, _call("읽기", METADATA_BYPASS_STRATEGY))

        output = _stats("--json")

        assert '"tool": "읽기"' in output
        assert '"strategy": "none\\u2192metadata_bypass"' in output

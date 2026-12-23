"""``surfacing_added_chars`` on hook rows: the column, and the retained read.
Trimmed rows: ``test_hook_surfacing_rollup.py``.

The hook records, on its own ``proxy_metrics`` row, how many characters of
surfaced context it had for the call. ``read_compression_summary`` reports
them as ``hook_surfacing`` beside the compression totals, from the same read
transaction.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import memtomem_stm.proxy.metrics_store as metrics_store_module
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import (
    MetricsStore,
    read_compression_all_time,
    read_compression_summary,
)

_COL = "surfacing_added_chars"


def _hook(
    original: int,
    compressed: int,
    added: int | None,
    *,
    tool: str = "Bash",
    server: str = "builtin:claude",
    accounting: str | None = None,
) -> CallMetrics:
    return CallMetrics(
        server=server,
        tool=tool,
        original_chars=original,
        compressed_chars=compressed,
        source="hook",
        hook_compression_status="compressed" if compressed < original else "below_threshold",
        compression_accounting=accounting,
        surfacing_added_chars=added,
    )


def _record(path: Path, rows: list[CallMetrics], **kwargs) -> None:
    store = MetricsStore(path, **kwargs)
    store.initialize()
    try:
        for row in rows:
            store.record(row)
    finally:
        store.close()


def _set_added(path: Path, rowid: int, value: object) -> None:
    """Store a value no writer produces, the way an outside edit would."""
    db = sqlite3.connect(path)
    try:
        db.execute(f"UPDATE proxy_metrics SET {_COL} = ? WHERE id = ?", (value, rowid))
        db.commit()
    finally:
        db.close()


def _columns(path: Path) -> set[str]:
    db = sqlite3.connect(path)
    try:
        return {row[1] for row in db.execute("PRAGMA table_info(proxy_metrics)")}
    finally:
        db.close()


def _values(path: Path) -> list[tuple[str, object]]:
    db = sqlite3.connect(path)
    try:
        return db.execute(f"SELECT source, {_COL} FROM proxy_metrics ORDER BY id").fetchall()
    finally:
        db.close()


def _without_this_column(monkeypatch) -> str:
    """Make this process the release before the column; returns its stamp.

    Only this migration and the rollups built on the column are removed,
    so everything older stays as it is.
    """
    monkeypatch.delitem(metrics_store_module._MIGRATIONS, _COL)
    monkeypatch.setattr(
        metrics_store_module,
        "_ROLLUP_OBJECT_NAMES",
        tuple(n for n in metrics_store_module._ROLLUP_OBJECT_NAMES if "_surfacing_" not in n),
    )
    for installer in ("_install_surfacing_rollup", "_install_mcp_surfacing_rollup"):
        monkeypatch.setattr(MetricsStore, installer, staticmethod(lambda db: None))
    old = metrics_store_module._schema_fingerprint()
    monkeypatch.setattr(metrics_store_module, "_SCHEMA_FINGERPRINT", old)
    return old


def _old_release_insert(path: Path) -> None:
    """The previous release's INSERT, which names no ``surfacing_added_chars``."""
    db = sqlite3.connect(path)
    try:
        db.execute(
            "INSERT INTO proxy_metrics (server, tool, original_chars, compressed_chars, "
            "cleaned_chars, source, hook_compression_status, created_at) "
            "VALUES ('builtin:claude', 'Bash', 900, 300, 0, 'hook', 'compressed', "
            "strftime('%s','now'))"
        )
        db.commit()
    finally:
        db.close()


def _stamp(path: Path) -> str:
    db = sqlite3.connect(path)
    try:
        (value,) = db.execute(
            "SELECT value FROM metrics_meta WHERE key = 'schema_fingerprint'"
        ).fetchone()
        return str(value)
    finally:
        db.close()


class TestColumn:
    def test_the_store_round_trips_none_zero_and_a_size(self, tmp_path):
        path = tmp_path / "m.db"
        _record(path, [_hook(10, 10, None), _hook(10, 10, 0), _hook(10, 10, 1234)])
        assert _values(path) == [("hook", None), ("hook", 0), ("hook", 1234)]

    def test_an_mcp_row_stores_null(self, tmp_path):
        path = tmp_path / "m.db"
        _record(path, [CallMetrics(server="s", tool="t", original_chars=5, compressed_chars=5)])
        assert _values(path) == [("mcp", None)]

    def test_a_file_from_before_the_column_migrates_with_null_history(self, tmp_path, monkeypatch):
        path = tmp_path / "m.db"
        with monkeypatch.context() as patch:
            old = _without_this_column(patch)
            _record(path, [])
        _old_release_insert(path)
        assert _COL not in _columns(path)
        assert _stamp(path) == old

        _record(path, [_hook(10, 4, 7)])

        assert _COL in _columns(path)
        assert _stamp(path) == metrics_store_module._SCHEMA_FINGERPRINT
        assert _values(path) == [("hook", None), ("hook", 7)]

    def test_old_and_new_releases_take_turns_on_one_file(self, tmp_path, monkeypatch):
        """new → old → new: the old release restamps the file and writes rows
        without the value; the new one migrates nothing away and keeps both."""
        path = tmp_path / "m.db"
        _record(path, [_hook(1000, 400, 50)])
        with monkeypatch.context() as patch:
            old = _without_this_column(patch)
            _record(path, [])  # the old release opens the file and restamps it
            assert _stamp(path) == old
        _old_release_insert(path)
        _record(path, [_hook(800, 800, 0)])

        assert _stamp(path) == metrics_store_module._SCHEMA_FINGERPRINT
        assert _values(path) == [("hook", 50), ("hook", None), ("hook", 0)]
        retained = read_compression_summary(path)
        assert retained["total_calls"] == 3
        assert retained["saved_chars"] == 600 + 600
        assert retained["hook_surfacing"]["recorded_calls"] == 2
        assert retained["hook_surfacing"]["unrecorded_calls"] == 1

        # Trimming the oldest rows still rolls every one of them up.
        _record(path, [_hook(100, 40, 5), _hook(100, 40, 5)], max_history=2)
        retained = read_compression_summary(path)
        all_time = read_compression_all_time(path)
        assert retained["total_calls"] == 2, "positive control: the cap really trimmed"
        assert all_time["available"] is True
        assert all_time["total_calls"] == 5
        assert all_time["saved_chars"] == 600 + 600 + 60 + 60
        assert retained["hook_surfacing"]["recorded_calls"] == 2


class TestRetainedRead:
    def test_recorded_and_unrecorded_rows_are_told_apart(self, tmp_path):
        path = tmp_path / "m.db"
        _record(
            path,
            [
                _hook(1000, 400, 100),  # 1: recorded, adds
                _hook(500, 500, 0),  # 2: recorded, adds nothing
                _hook(2000, 100, None),  # 3: an older writer
                _hook(300, 300, 1),  # 4: text below
                _hook(300, 300, 1),  # 5: negative below
                _hook(300, 300, 1),  # 6: fractional below
                _hook(300, 300, 1),  # 7: inf below
                CallMetrics(server="s", tool="t", original_chars=50, compressed_chars=10),
                _hook(700, 100, 30, accounting="initial_structured_v1"),  # 9: not text
            ],
        )
        _set_added(path, 4, "lots")  # text: unrecorded
        _set_added(path, 5, -5)
        _set_added(path, 6, 2.5)
        _set_added(path, 7, float("inf"))
        _set_added(path, 8, 50)  # an MCP row carrying a value is still not a hook row

        summary = read_compression_summary(path)

        assert summary["hook_surfacing"] == {
            "recorded_calls": 2,
            "unrecorded_calls": 5,
            "adding_calls": 1,
            "added_chars": 100,
            "saved_chars": 600,
            "net_saved_chars": 500,
        }

    def test_a_size_that_is_not_an_integer_leaves_the_row_unrecorded(self, tmp_path):
        path = tmp_path / "m.db"
        _record(path, [_hook(1000, 400, 10), _hook(1000, 400, 10), _hook(1000, 400, 10)])
        db = sqlite3.connect(path)
        try:
            db.execute("UPDATE proxy_metrics SET original_chars = 1000.5 WHERE id = 1")
            db.execute("UPDATE proxy_metrics SET compressed_chars = 400.5 WHERE id = 2")
            db.commit()
        finally:
            db.close()

        value = read_compression_summary(path)["hook_surfacing"]

        assert (value["recorded_calls"], value["unrecorded_calls"]) == (1, 2)
        assert (value["added_chars"], value["saved_chars"]) == (10, 600)

    def test_bytes_that_are_not_utf8_count_as_unrecorded_not_as_a_failed_read(self, tmp_path):
        """Text the reader could not decode must not take the totals with it."""
        path = tmp_path / "m.db"
        _record(path, [_hook(100, 50, 5), _hook(100, 50, 5), _hook(100, 50, 5)])
        db = sqlite3.connect(path)
        try:
            db.execute(f"UPDATE proxy_metrics SET {_COL} = CAST(X'FF' AS TEXT) WHERE id = 1")
            db.execute("UPDATE proxy_metrics SET original_chars = CAST(X'FE' AS TEXT) WHERE id = 2")
            db.commit()
        finally:
            db.close()

        summary = read_compression_summary(path)

        assert summary["available"] is True
        assert summary["error"] is None
        assert summary["total_calls"] == 3
        value = summary["hook_surfacing"]
        assert (value["recorded_calls"], value["unrecorded_calls"]) == (1, 2)

    def test_a_size_outside_the_totals_range_counts_as_they_count_it(self, tmp_path):
        """The totals count a size past +-9.2e18 as 0; so does this."""
        path = tmp_path / "m.db"
        _record(path, [_hook(2**63 - 1, 1, 0)])

        summary = read_compression_summary(path, source="hook")

        assert summary["saved_chars"] == -1
        assert summary["hook_surfacing"]["recorded_calls"] == 1
        assert summary["hook_surfacing"]["saved_chars"] == -1

    def test_with_every_hook_row_recorded_the_saving_is_the_blocks(self, tmp_path):
        path = tmp_path / "m.db"
        _record(path, [_hook(1000, 400, 100), _hook(2000, 500, 0), _hook(30, 30, 9)])

        summary = read_compression_summary(path, source="hook")

        assert summary["hook_surfacing"]["saved_chars"] == summary["saved_chars"] == 2100
        assert summary["hook_surfacing"]["net_saved_chars"] == 2100 - 109

    def test_sizes_near_int64_keep_their_last_unit(self, tmp_path):
        path = tmp_path / "m.db"
        _record(
            path,
            [_hook(2**62, 2**62, 0, tool="a"), _hook(2**62 + 1, 2**62, 0, tool="b")],
        )

        summary = read_compression_summary(path)

        assert summary["saved_chars"] == 1
        assert summary["hook_surfacing"]["saved_chars"] == 1
        assert summary["hook_surfacing"]["net_saved_chars"] == 1

    def test_added_values_past_int64_are_exact_and_leave_the_totals_alone(self, tmp_path):
        path = tmp_path / "m.db"
        rows = [_hook(2**53, 2**53, 2**62), _hook(1, 0, 2**62 + 1)]
        _record(path, rows)

        summary = read_compression_summary(path)

        assert summary["hook_surfacing"]["added_chars"] == 2**63 + 1
        assert summary["hook_surfacing"]["saved_chars"] == 1
        assert summary["hook_surfacing"]["net_saved_chars"] == -(2**63)
        # The totals keep the exact ``SUM`` they have without the column.
        assert summary["total_original_chars"] == 2**53 + 1
        assert summary["total_compressed_chars"] == 2**53
        assert summary["saved_chars"] == 1

    def test_filters_apply(self, tmp_path):
        path = tmp_path / "m.db"
        _record(path, [_hook(100, 50, 10, tool="Bash"), _hook(100, 100, 20, tool="Read")])

        by_tool = read_compression_summary(path, tool="Read")["hook_surfacing"]
        both = read_compression_summary(path, tool="Bash", source="hook")["hook_surfacing"]

        assert (by_tool["recorded_calls"], by_tool["added_chars"]) == (1, 20)
        assert (both["recorded_calls"], both["added_chars"], both["saved_chars"]) == (1, 10, 50)

    def test_under_mcp_the_rows_are_not_read(self, tmp_path, monkeypatch):
        path = tmp_path / "m.db"
        _record(path, [_hook(100, 50, 10)])
        real = sqlite3.connect
        statements: list[str] = []

        def _traced(*args, **kwargs):
            db = real(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        monkeypatch.setattr(sqlite3, "connect", _traced)
        mcp = read_compression_summary(path, source="mcp")["hook_surfacing"]
        hook = read_compression_summary(path, source="hook")["hook_surfacing"]
        monkeypatch.undo()

        assert mcp == {
            "recorded_calls": 0,
            "unrecorded_calls": 0,
            "adding_calls": 0,
            "added_chars": 0,
            "saved_chars": 0,
            "net_saved_chars": 0,
        }
        assert hook["recorded_calls"] == 1
        row_reads = [sql for sql in statements if "surfacing_added_chars" in sql]
        assert ["source = 'hook'" in sql for sql in row_reads] == [False, True], (
            "each filter reads its own source's rows and no other's"
        )

    def test_a_row_committed_between_the_two_statements_is_in_neither(self, tmp_path, monkeypatch):
        """Status not requested, WAL file: the totals and the hook-surfacing
        rows still come from one snapshot, so a row that lands after the
        totals were read is in neither."""
        path = tmp_path / "m.db"
        writer = MetricsStore(path)
        writer.initialize()
        try:
            writer.record(_hook(1000, 400, 100))
            real = sqlite3.connect

            def _write_before_the_row_read(sql: str) -> None:
                if "typeof(original_chars)" in sql:  # the hook-surfacing row read
                    writer.record(_hook(5000, 100, 1))

            def _traced(*args, **kwargs):
                db = real(*args, **kwargs)
                db.set_trace_callback(_write_before_the_row_read)
                return db

            monkeypatch.setattr(sqlite3, "connect", _traced)
            summary = read_compression_summary(path, source="hook")
            monkeypatch.undo()
            (written,) = writer._db.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()
        finally:
            writer.close()

        assert written == 2, "positive control: the row did land mid-read"
        assert summary["total_calls"] == 1
        assert summary["hook_surfacing"]["recorded_calls"] == 1
        assert summary["hook_surfacing"]["added_chars"] == 100


class TestNotRead:
    def test_a_missing_file(self, tmp_path):
        assert read_compression_summary(tmp_path / "absent.db")["hook_surfacing"] is None

    def test_a_file_without_the_column(self, tmp_path, monkeypatch):
        path = tmp_path / "m.db"
        with monkeypatch.context() as patch:
            _without_this_column(patch)
            _record(path, [])
        _old_release_insert(path)

        summary = read_compression_summary(path)

        assert summary["available"] is True
        assert summary["total_calls"] == 1
        assert summary["hook_surfacing"] is None

    def test_a_file_without_the_source_column(self, tmp_path):
        path = tmp_path / "m.db"
        db = sqlite3.connect(path)
        db.execute(
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY, server TEXT, tool TEXT, "
            "original_chars INTEGER, compressed_chars INTEGER, created_at REAL, "
            f"{_COL} INTEGER)"
        )
        db.execute(
            "INSERT INTO proxy_metrics (server, tool, original_chars, compressed_chars, "
            f"created_at, {_COL}) VALUES ('s', 't', 10, 5, 1.0, 3)"
        )
        db.commit()
        db.close()

        summary = read_compression_summary(path)

        assert summary["available"] is True
        assert summary["hook_surfacing"] is None

    def test_an_unencodable_tool_filter(self, tmp_path):
        path = tmp_path / "m.db"
        _record(path, [_hook(100, 50, 10)])

        summary = read_compression_summary(path, tool="bad\udcff")

        assert summary["available"] is True
        assert summary["hook_surfacing"] is None

    def test_a_failed_status_read_drops_it_with_the_totals(self, tmp_path, monkeypatch):
        path = tmp_path / "m.db"
        _record(path, [_hook(100, 50, 10)])

        def _boom(*args, **kwargs):
            raise sqlite3.OperationalError("status read failed")

        monkeypatch.setattr(metrics_store_module, "_read_hook_status", _boom)
        summary = read_compression_summary(path, with_hook_status=True)

        assert summary["error"]
        assert summary["total_calls"] == 0
        assert summary["hook_surfacing"] is None


@pytest.mark.parametrize("added", [0, 1])
def test_every_summary_carries_the_key(tmp_path, added):
    path = tmp_path / "m.db"
    _record(path, [_hook(10, 10, added)])
    for summary in (
        read_compression_summary(path),
        read_compression_summary(path, source="hook"),
        read_compression_summary(path, source="mcp"),
        read_compression_all_time(path),
        read_compression_summary(tmp_path / "absent.db"),
    ):
        assert "hook_surfacing" in summary

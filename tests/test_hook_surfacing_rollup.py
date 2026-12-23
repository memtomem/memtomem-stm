"""The hook surfacing rollup (#1812): what surfacing added on trimmed hook rows.

A delete trigger keeps the rows that recorded it per UTC day, server and tool,
and ``read_compression_all_time`` adds them to the retained ones as
``hook_surfacing``. Calls without a usable value are the daily hook calls the
rollup does not count.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

import memtomem_stm.proxy.metrics_store as metrics_store_module
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import (
    MetricsStore,
    read_compression_all_time,
    read_compression_summary,
)

_DAILY = "proxy_metrics_daily"
_DAILY_TRIGGER = "proxy_metrics_rollup_on_delete_v1"
_TABLE = "proxy_metrics_hook_surfacing_daily"
_TRIGGER = "proxy_metrics_hook_surfacing_rollup_on_delete_v1"
_RESET = "proxy_metrics_hook_surfacing_follow_daily_delete_v1"
_CLEAR_STAMP = "DELETE FROM metrics_meta WHERE key = 'schema_fingerprint'"
_TRIM = "DELETE FROM proxy_metrics"
DAY = 86400.0


def _open(path: Path, **kwargs: Any) -> None:
    store = MetricsStore(path, **{"max_history": 1_000_000, **kwargs})
    store.initialize()
    store.close()


def _sql(path: Path, *statements: str) -> None:
    db = sqlite3.connect(path)
    try:
        for statement in statements:
            db.execute(statement)
        db.commit()
    finally:
        db.close()


def _query(path: Path, statement: str) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(path)
    try:
        return db.execute(statement).fetchall()
    finally:
        db.close()


def _add(path: Path, added: object, **cols: object) -> None:
    """Insert one row, a recorded 1000 -> 400 hook call unless told otherwise."""
    values: dict[str, object] = {
        "server": "builtin:claude",
        "tool": "Bash",
        "original_chars": 1000,
        "compressed_chars": 400,
        "source": "hook",
        "created_at": 0.0,
        "surfacing_added_chars": added,
        **cols,
    }
    db = sqlite3.connect(path)
    try:
        db.execute(
            f"INSERT INTO proxy_metrics ({', '.join(values)}) "
            f"VALUES ({', '.join('?' for _ in values)})",
            list(values.values()),
        )
        db.commit()
    finally:
        db.close()


def _value(recorded: int, unrecorded: int, adding: int, added: int, saved: int) -> dict[str, int]:
    return {
        "recorded_calls": recorded,
        "unrecorded_calls": unrecorded,
        "adding_calls": adding,
        "added_chars": added,
        "saved_chars": saved,
        "net_saved_chars": saved - added,
    }


def _all_time(path: Path, **filters: Any) -> Any:
    summary = read_compression_all_time(path, **filters)
    assert summary["available"] is True, summary["error"]
    return summary["hook_surfacing"]


def _table(path: Path) -> list[tuple[Any, ...]]:
    return _query(
        path,
        "SELECT day, server, tool, recorded_calls, adding_calls, added_chars, saved_chars "
        f"FROM {_TABLE} ORDER BY day, server, tool",
    )


@pytest.fixture
def path(tmp_path: Path) -> Path:
    path = tmp_path / "m.db"
    _open(path)
    return path


@pytest.fixture
def trimmed(path: Path) -> Path:
    """Two recorded calls (4 characters each) and one unrecorded, all trimmed."""
    for added in (4, 4, None):
        _add(path, added)
    _sql(path, _TRIM)
    assert _all_time(path) == _value(2, 1, 2, 8, 1200), "positive control: the healthy figure"
    return path


def _add_mixed(path: Path) -> None:
    _add(path, 100)
    _add(path, 0)
    _add(path, None)
    _add(path, 7, original_chars=10, compressed_chars=30, tool="Read")
    _add(path, 50, compression_accounting="initial_structured_v1")
    _add(path, 60, source="mcp")


_MIXED = _value(3, 1, 2, 107, 1180)


class TestConservation:
    @pytest.mark.parametrize("deleted", ["1 = 1", "id % 2 = 0", "id <= 3", "1 = 0"])
    def test_a_trim_does_not_change_the_figure(self, path, deleted):
        """All, some and none of the rows trimmed, by a bare DELETE as an older
        binary issues it: structured and MCP rows stay out on both halves."""
        _add_mixed(path)
        assert read_compression_summary(path)["hook_surfacing"] == _MIXED

        _sql(path, f"{_TRIM} WHERE {deleted}")

        assert _all_time(path) == _MIXED

    def test_the_stores_own_trim_and_reconcile(self, path):
        _add_mixed(path)
        _open(path, max_history=1)
        assert _query(path, "SELECT COUNT(*) FROM proxy_metrics") == [(2,)], "one per source"
        assert _all_time(path) == _MIXED

        store = MetricsStore(path, max_history=1)
        store.initialize()
        try:
            for _ in range(3):
                store.record(
                    CallMetrics(
                        server="builtin:claude",
                        tool="Bash",
                        original_chars=10,
                        compressed_chars=10,
                        source="hook",
                        surfacing_added_chars=1,
                    )
                )
        finally:
            store.close()
        assert _all_time(path) == _value(6, 1, 5, 110, 1180)

    def test_filters(self, path):
        _add_mixed(path)
        _sql(path, f"{_TRIM} WHERE id IN (1, 4)")
        _add(path, 5, tool="Read")
        assert _all_time(path, tool="Bash") == _value(2, 1, 1, 100, 1200)
        assert _all_time(path, tool="Read") == _value(2, 0, 2, 12, 580)
        assert _all_time(path, source="hook") == _all_time(path)
        assert _all_time(path, source="mcp") == _value(0, 0, 0, 0, 0)

    def test_the_mcp_filter_reads_zeros_beside_a_damaged_rollup(self, trimmed):
        _sql(trimmed, f"DROP TRIGGER {_TRIGGER}")
        assert _all_time(trimmed) is None
        assert _all_time(trimmed, source="mcp") == _value(0, 0, 0, 0, 0)

    @pytest.mark.parametrize(
        ("when", "before"),
        [
            ("row", "typeof(original_chars)"),  # after the totals, before the retained rows
            ("row", f"JOIN {_TABLE}"),  # after the retained rows, before the rollup
            ("trim", f"JOIN {_TABLE}"),
        ],
        ids=["row-before-retained", "row-before-rollup", "trim-before-rollup"],
    )
    def test_one_snapshot(self, path, monkeypatch, when, before):
        """A write committed between two of the reads: a new recorded call is
        in neither half, a trim neither drops nor doubles a call."""
        _add(path, 100)
        _add(path, 10)
        writer = sqlite3.connect(path)
        landed: list[str] = []
        real = sqlite3.connect

        def _write_between_the_reads(sql: str) -> None:
            if before in sql and not landed:
                landed.append(when)
                if when == "row":
                    writer.execute(
                        "INSERT INTO proxy_metrics (server, tool, original_chars, "
                        "compressed_chars, source, created_at, surfacing_added_chars) "
                        "VALUES ('builtin:claude', 'Bash', 9, 9, 'hook', 0.0, 9)"
                    )
                writer.execute(_TRIM)
                writer.commit()

        def _traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = real(*args, **kwargs)
            db.set_trace_callback(_write_between_the_reads)
            return db

        monkeypatch.setattr(sqlite3, "connect", _traced)
        summary = read_compression_all_time(path)
        monkeypatch.undo()
        writer.close()

        assert landed == [when]
        assert _query(path, "SELECT COUNT(*) FROM proxy_metrics") == [(0,)], "the write committed"
        assert summary["total_calls"] == 2
        assert summary["hook_surfacing"] == _value(2, 0, 2, 110, 1200)


class TestTrigger:
    @pytest.mark.parametrize(
        "cols",
        [
            {"added": "x"},
            {"added": b"\xff"},
            {"added": -1},
            {"added": 2.5},
            {"added": float("inf")},
            {"added": None},
            {"added": 5, "original_chars": 10.5},
            {"added": 5, "compressed_chars": "x"},
        ],
        ids=["text", "blob", "negative", "fraction", "inf", "null", "original", "compressed"],
    )
    def test_an_unusable_value_is_trimmed_and_counts_as_unrecorded(self, path, cols):
        _add(path, 5)
        _add(path, **cols)
        expected = _value(1, 1, 1, 5, 600)
        assert _all_time(path) == expected, "the retained half"
        _sql(path, _TRIM)
        assert _all_time(path) == expected, "the trimmed half"

    def test_an_undatable_call_stays_recorded(self, path):
        _add(path, 9, created_at=1e300)
        _sql(path, _TRIM)
        assert _table(path) == [("unknown", "builtin:claude", "Bash", 1, 1, 9, 600)]
        assert _all_time(path) == _value(1, 0, 1, 9, 600)

    def test_a_null_key_falls_back(self, tmp_path):
        """Only an outside schema allows one; the stock table rejects it."""
        path = tmp_path / "outside.db"
        _sql(
            path,
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT, "
            "tool TEXT, original_chars INTEGER, compressed_chars INTEGER, "
            "cleaned_chars INTEGER DEFAULT 0, created_at REAL)",
        )
        _open(path)
        _add(path, 9, server=None, tool=None)
        _sql(path, _TRIM)
        assert _table(path) == [("1970-01-01", "", "", 1, 1, 9, 600)]
        assert _all_time(path) == _value(1, 0, 1, 9, 600)

    def test_the_source_match_is_binary_like_the_daily_rollup(self, tmp_path):
        """On an outside NOCASE ``source`` the daily rollup files ``'HOOK'``
        apart, so a row here would have no hook bucket and hide the figure."""
        path = tmp_path / "outside.db"
        _sql(
            path,
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "server TEXT NOT NULL, tool TEXT NOT NULL, original_chars INTEGER NOT NULL, "
            "compressed_chars INTEGER NOT NULL, cleaned_chars INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, source TEXT COLLATE NOCASE NOT NULL DEFAULT 'mcp')",
        )
        _open(path)
        _add(path, 9, source="HOOK")
        assert _all_time(path)["recorded_calls"] == 1, "while retained it is counted"
        _sql(path, _TRIM)
        assert _table(path) == []
        assert _all_time(path) == _value(0, 0, 0, 0, 0)

    def test_no_trigger_without_the_column(self, tmp_path, monkeypatch):
        """A trigger reading a missing ``OLD`` column fails every delete."""
        path = tmp_path / "m.db"
        monkeypatch.delitem(metrics_store_module._MIGRATIONS, "surfacing_added_chars")
        _open(path)
        _sql(
            path,
            "INSERT INTO proxy_metrics (server, tool, original_chars, compressed_chars, source, "
            "created_at) VALUES ('s', 't', 10, 5, 'hook', 0.0)",
            _TRIM,
        )
        names = {name for (name,) in _query(path, "SELECT name FROM sqlite_master")}
        assert not names & {_TABLE, _TRIGGER, _RESET}
        assert _DAILY_TRIGGER in names, "positive control: the rest was installed"
        assert _all_time(path) is None


class TestInt64:
    def test_two_buckets_past_int64_add_up_exactly(self, path):
        _add(path, 2**62)
        _add(path, 2**62 + 1, tool="Read")
        _sql(path, _TRIM)
        assert _all_time(path)["added_chars"] == 2**63 + 1

    def test_one_bucket_past_int64_hides_the_figure_and_keeps_the_totals(self, path):
        _add(path, 2**62)
        _add(path, 2**62 + 1)
        _sql(path, _TRIM)
        summary = read_compression_all_time(path)
        assert summary["hook_surfacing"] is None
        assert (summary["total_calls"], summary["saved_chars"]) == (2, 1200)

    def test_accepted_an_overflow_that_cancels_out_is_rounded(self, path):
        for original in (2**62, 2**62 + 1, -(2**62)):
            _add(path, 1, original_chars=original, compressed_chars=0)
        _sql(path, _TRIM)
        assert _all_time(path)["saved_chars"] == 2**62  # exact: one more


class TestIntegrity:
    @pytest.mark.parametrize(
        "statements",
        [
            [f"DROP TRIGGER {_TRIGGER}"],
            [f"DROP TRIGGER {_RESET}"],
            [
                f"DROP TRIGGER {_TRIGGER}",
                f"CREATE TRIGGER {_TRIGGER} AFTER DELETE ON proxy_metrics BEGIN SELECT 1; END",
            ],
            [
                f"DROP TRIGGER {_RESET}",
                f"CREATE TRIGGER {_RESET} AFTER DELETE ON {_DAILY} BEGIN SELECT 1; END",
            ],
            [f"DROP TABLE {_TABLE}"],
            [f"ALTER TABLE {_TABLE} RENAME TO kept", f"CREATE VIEW {_TABLE} AS SELECT * FROM kept"],
            [f"INSERT INTO {_TABLE} VALUES ('1970-01-02', 'builtin:claude', 'Bash', 1, 1, 4, 600)"],
        ],
        ids=[
            "no-rollup-trigger",
            "no-reset-trigger",
            "other-rollup-trigger",
            "other-reset-trigger",
            "no-table",
            "renamed-table",
            "row-without-bucket",
        ],
    )
    def test_a_changed_object_hides_the_figure_and_keeps_the_totals(self, trimmed, statements):
        before = read_compression_all_time(trimmed)
        _sql(trimmed, *statements)
        after = read_compression_all_time(trimmed)
        assert after["hook_surfacing"] is None
        assert {**after, "hook_surfacing": before["hook_surfacing"]} == before

    def _replace_table(self, path: Path, create: str) -> None:
        """Swap the table under this version's exact triggers."""
        triggers = _query(
            path, f"SELECT sql FROM sqlite_master WHERE name IN ('{_TRIGGER}', '{_RESET}')"
        )
        _sql(
            path,
            f"DROP TRIGGER {_TRIGGER}",
            f"DROP TRIGGER {_RESET}",
            f"CREATE TABLE copied AS SELECT * FROM {_TABLE}",
            f"DROP TABLE {_TABLE}",
            create,
            *(sql for (sql,) in triggers),
        )

    def test_a_view_under_the_tables_name_is_not_the_table(self, trimmed):
        """It has every column and valid rows, so only its type tells."""
        self._replace_table(trimmed, f"CREATE VIEW {_TABLE} AS SELECT * FROM copied")
        assert _table(trimmed), "positive control: it reads like the table"
        assert _all_time(trimmed) is None

    def test_a_table_without_a_column_hides_the_figure_and_keeps_the_totals(self, trimmed):
        self._replace_table(
            trimmed,
            f"CREATE TABLE {_TABLE} AS SELECT day, server, tool, recorded_calls, adding_calls, "
            "added_chars FROM copied",
        )
        summary = read_compression_all_time(trimmed)
        assert summary["hook_surfacing"] is None
        assert (summary["error"], summary["total_calls"]) == (None, 3)

    def test_a_table_holding_a_bucket_twice_hides_the_figure(self, trimmed):
        """Without the key each copy fits the bucket alone; joined, they would
        count its calls twice."""
        self._replace_table(
            trimmed,
            f"CREATE TABLE {_TABLE} AS SELECT * FROM copied UNION ALL SELECT * FROM copied",
        )
        assert len(_table(trimmed)) == 2, "positive control: two copies of one bucket"
        assert _all_time(trimmed) is None

    def test_a_failed_schema_lookup_hides_only_the_figure(self, trimmed, monkeypatch):
        real = sqlite3.connect

        class _FailsOnLookup:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn

            def execute(self, sql: str, *args: Any) -> Any:
                if "sqlite_master" in sql and _TABLE in str(args) and _DAILY not in args[0]:
                    raise sqlite3.OperationalError("injected")
                return self._conn.execute(sql, *args)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._conn, name)

        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: _FailsOnLookup(real(*a, **k)))
        summary = read_compression_all_time(trimmed)
        assert summary["hook_surfacing"] is None
        assert (summary["error"], summary["total_calls"]) == (None, 3)

    @pytest.mark.parametrize(
        "assignment",
        [
            "recorded_calls = 4",
            "recorded_calls = 0, adding_calls = 0, added_chars = 0",
            "recorded_calls = -1",
            "recorded_calls = 'x'",
            "recorded_calls = NULL",
            "recorded_calls = 2.5",
            "adding_calls = 3",
            "adding_calls = -1",
            "adding_calls = 0.5",
            "adding_calls = 0",
            "added_chars = 0",
            "added_chars = 1",
            "added_chars = -5",
            "added_chars = 9e999",
            "saved_chars = 9e999",
            "saved_chars = 0.5",
            "saved_chars = x'ff'",
        ],
    )
    def test_a_count_its_trigger_could_not_leave_hides_the_figure(self, trimmed, assignment):
        _sql(trimmed, f"UPDATE {_TABLE} SET {assignment}")
        assert _all_time(trimmed) is None
        assert _all_time(trimmed, tool="Read") is None, "the check is file-wide"

    @pytest.mark.parametrize("calls", ["-1", "1.5", "NULL"])
    @pytest.mark.parametrize("with_row", [True, False])
    def test_an_impossible_daily_count_hides_the_figure(self, trimmed, calls, with_row):
        """Also for a bucket with no surfacing row: it is what is subtracted from."""
        if not with_row:
            _sql(trimmed, f"DELETE FROM {_TABLE}")
            assert _all_time(trimmed) == _value(0, 3, 0, 0, 0)
        _sql(trimmed, f"UPDATE {_DAILY} SET legacy_calls = {calls}")
        assert _all_time(trimmed) is None

    def test_a_negative_saving_is_a_valid_count(self, path):
        _add(path, 7, original_chars=10, compressed_chars=30)
        _sql(path, _TRIM)
        assert _all_time(path) == _value(1, 0, 1, 7, -20)


class TestInstallation:
    @staticmethod
    def _previous_release(monkeypatch: pytest.MonkeyPatch) -> None:
        """The release with the column but not the rollup."""
        monkeypatch.setattr(
            metrics_store_module,
            "_ROLLUP_OBJECT_NAMES",
            tuple(
                name
                for name in metrics_store_module._ROLLUP_OBJECT_NAMES
                if "_surfacing_" not in name
            ),
        )
        for installer in ("_install_surfacing_rollup", "_install_mcp_surfacing_rollup"):
            monkeypatch.setattr(MetricsStore, installer, staticmethod(lambda db: None))
        monkeypatch.setattr(
            metrics_store_module,
            "_SCHEMA_FINGERPRINT",
            metrics_store_module._schema_fingerprint(),
        )

    def test_an_upgrade_counts_what_was_trimmed_before_it_as_unrecorded(
        self, tmp_path, monkeypatch
    ):
        path = tmp_path / "m.db"
        with monkeypatch.context() as patch:
            self._previous_release(patch)
            _open(path)
            _add(path, 50)
            _sql(path, _TRIM)
            _add(path, 3)
        assert _query(path, f"SELECT name FROM sqlite_master WHERE name = '{_TABLE}'") == []
        assert _all_time(path) is None, "not until a writing open installs it"

        _open(path)
        assert _all_time(path) == _value(1, 1, 1, 3, 600)
        _sql(path, _TRIM)
        assert _all_time(path) == _value(1, 1, 1, 3, 600)

        for _ in range(2):  # the two releases take turns; the old one trims too
            with monkeypatch.context() as patch:
                self._previous_release(patch)
                _add(path, 2)
                _open(path, max_history=0)
            _open(path)
        assert _query(path, "SELECT COUNT(*) FROM proxy_metrics") == [(0,)]
        assert _all_time(path) == _value(3, 1, 3, 7, 1800)

    @pytest.mark.parametrize("name", [_TRIGGER, _RESET])
    @pytest.mark.parametrize("rewritten", [True, False])
    def test_a_rebuild_restores_a_trigger_and_keeps_the_rows(self, trimmed, name, rewritten):
        original = _query(trimmed, f"SELECT sql FROM sqlite_master WHERE name = '{name}'")
        rows = _table(trimmed)
        _sql(trimmed, f"DROP TRIGGER {name}")
        if rewritten:
            on = "proxy_metrics" if name == _TRIGGER else _DAILY
            _sql(trimmed, f"CREATE TRIGGER {name} AFTER DELETE ON {on} BEGIN SELECT 1; END")
        assert _all_time(trimmed) is None

        _sql(trimmed, _CLEAR_STAMP)
        _open(trimmed)

        assert _query(trimmed, f"SELECT sql FROM sqlite_master WHERE name = '{name}'") == original
        assert _table(trimmed) == rows
        assert _all_time(trimmed) == _value(2, 1, 2, 8, 1200)

    def test_a_foreign_table_of_the_name_keeps_its_rows_on_open(self, trimmed):
        _sql(
            trimmed,
            f"DROP TRIGGER {_TRIGGER}",
            f"DROP TRIGGER {_RESET}",
            f"DROP TABLE {_TABLE}",
            f"CREATE TABLE {_TABLE} (note TEXT)",
            f"INSERT INTO {_TABLE} VALUES ('mine')",
            _CLEAR_STAMP,
        )
        _open(trimmed)
        assert _query(trimmed, f"SELECT * FROM {_TABLE}") == [("mine",)]
        summary = read_compression_all_time(trimmed)
        assert (summary["hook_surfacing"], summary["total_calls"]) == (None, 3)


class TestReset:
    def test_the_documented_reset_empties_it(self, trimmed):
        _sql(trimmed, _TRIM, f"DELETE FROM {_DAILY}")
        assert _table(trimmed) == []
        assert _all_time(trimmed) == _value(0, 0, 0, 0, 0)

    @pytest.mark.parametrize(
        "survivor",
        [{"tool": "Read"}, {"created_at": DAY}, {"server": "builtin:codex"}],
        ids=["tool", "day", "server"],
    )
    def test_deleting_one_daily_bucket_clears_only_its_row(self, path, survivor):
        _add(path, 100)
        _add(path, 7, **survivor)
        _sql(
            path,
            _TRIM,
            f"DELETE FROM {_DAILY} WHERE source = 'hook' AND day = '1970-01-01' "
            "AND server = 'builtin:claude' AND tool = 'Bash'",
        )
        assert [row[5] for row in _table(path)] == [7]
        assert _all_time(path) == _value(1, 0, 1, 7, 600)

    def test_deleting_an_mcp_bucket_of_the_same_key_clears_nothing(self, path):
        _add(path, 100)
        _add(path, 9, source="mcp")
        _sql(path, _TRIM, f"DELETE FROM {_DAILY} WHERE source = 'mcp'")
        assert _all_time(path) == _value(1, 0, 1, 100, 600)


class TestAcceptedAfterOutsideDamage:
    """What the check cannot see, pinned as docs/cli.md describes it."""

    @pytest.mark.parametrize("how", ["reset-missed", "daily-missed"])
    def test_a_row_left_without_its_bucket_is_credited_to_a_later_call(self, path, how):
        if how == "reset-missed":
            _add(path, 100)
            _sql(path, _TRIM, f"DROP TRIGGER {_RESET}", f"DELETE FROM {_DAILY}")
        else:
            _sql(path, f"DROP TRIGGER {_DAILY_TRIGGER}")
            _add(path, 100)
            _sql(path, _TRIM)
        _sql(path, _CLEAR_STAMP)
        _open(path)
        assert _all_time(path) is None

        _add(path, None)
        _sql(path, _TRIM)
        assert _all_time(path) == _value(1, 0, 1, 100, 600)

    def test_a_call_trimmed_without_the_trigger_counts_as_unrecorded(self, path):
        _add(path, 4)
        _sql(path, _TRIM, f"DROP TRIGGER {_TRIGGER}")
        _add(path, 6)
        _sql(path, _TRIM, _CLEAR_STAMP)
        _open(path)
        assert _all_time(path) == _value(1, 1, 1, 4, 600)

    def test_a_copy_of_the_trigger_doubles_a_call_beside_an_unrecorded_one(self, path):
        ((sql,),) = _query(path, f"SELECT sql FROM sqlite_master WHERE name = '{_TRIGGER}'")
        _sql(path, sql.replace(_TRIGGER, "a_copy", 1))
        _add(path, 100)
        _sql(path, _TRIM)
        assert _all_time(path) is None, "alone, it exceeds the bucket's calls"
        _add(path, None)
        _sql(path, _TRIM)
        assert _all_time(path) == _value(2, 0, 2, 200, 1200)

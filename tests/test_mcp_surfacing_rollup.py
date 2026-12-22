"""The MCP surfacing rollup (#1821): what surfacing added on trimmed MCP rows.

A delete trigger files every trimmed MCP row under a kind, per UTC day, server
and tool, and ``read_compression_all_time`` adds them to the retained ones as
``mcp_surfacing``. The calls of a bucket must equal the daily rollup's, or the
figure is hidden.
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
_TABLE = "proxy_metrics_mcp_surfacing_daily"
_TRIGGER = "proxy_metrics_mcp_surfacing_rollup_on_delete_v1"
_RESET = "proxy_metrics_mcp_surfacing_follow_daily_delete_v1"
_OBJECTS = (_TABLE, _TRIGGER, _RESET)
_CLEAR_STAMP = "DELETE FROM metrics_meta WHERE key = 'schema_fingerprint'"
_TRIM = "DELETE FROM proxy_metrics"
_STRUCTURED = "initial_structured_v1"
TEXT, STRUCTURED, EXCLUDED, NOT_KEPT = range(4)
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
    """Insert one row, a successful 1000 -> 400 MCP text call unless told otherwise."""
    values: dict[str, object] = {
        "server": "docs",
        "tool": "search",
        "original_chars": 1000,
        "compressed_chars": 400,
        "source": "mcp",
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


def _value(
    recorded: int = 0,
    unrecorded: int = 0,
    adding: int = 0,
    added: int = 0,
    saved: int = 0,
    *,
    structured: tuple[int, int, int, int] = (0, 0, 0, 0),
    not_kept: int = 0,
) -> dict[str, Any]:
    return {
        "recorded_calls": recorded,
        "unrecorded_calls": unrecorded,
        "adding_calls": adding,
        "added_chars": added,
        "saved_chars": saved,
        "net_saved_chars": saved - added,
        "not_kept_calls": not_kept,
        "structured": dict(
            zip(("recorded_calls", "unrecorded_calls", "adding_calls", "added_chars"), structured)
        ),
    }


def _all_time(path: Path, **filters: Any) -> Any:
    summary = read_compression_all_time(path, **filters)
    assert summary["available"] is True, summary["error"]
    return summary["mcp_surfacing"]


def _table(path: Path) -> list[tuple[Any, ...]]:
    return _query(
        path,
        "SELECT day, server, tool, kind, calls, recorded_calls, adding_calls, added_chars, "
        f"saved_chars FROM {_TABLE} ORDER BY day, server, tool, kind",
    )


@pytest.fixture
def path(tmp_path: Path) -> Path:
    path = tmp_path / "m.db"
    _open(path)
    return path


_TRIMMED = _value(2, 1, 2, 8, 1200, structured=(1, 0, 1, 5))


@pytest.fixture
def trimmed(path: Path) -> Path:
    """Two recorded text calls (4 characters each), one unrecorded, one
    structured delivery and one error, all trimmed from one bucket."""
    for added in (4, 4, None):
        _add(path, added)
    _add(path, 5, compression_accounting=_STRUCTURED)
    _add(path, None, is_error=1)
    _sql(path, _TRIM)
    assert _all_time(path) == _TRIMMED, "positive control: the healthy figure"
    return path


def _add_mixed(path: Path) -> None:
    _add(path, 100)
    _add(path, 0)
    _add(path, None)
    _add(path, 7, original_chars=10, compressed_chars=30, tool="fetch")
    _add(path, 50, compression_accounting=_STRUCTURED)
    _add(path, 0, compression_accounting=_STRUCTURED)
    _add(path, None, compression_accounting=_STRUCTURED, tool="fetch")
    _add(path, 9, is_error=1)
    _add(path, 9, is_error=1, compression_accounting=_STRUCTURED)
    _add(path, 60, source="hook")


_MIXED = _value(3, 1, 2, 107, 1180, structured=(2, 1, 1, 50))


class TestConservation:
    @pytest.mark.parametrize("deleted", ["1 = 1", "id % 2 = 0", "id <= 5", "1 = 0"])
    def test_a_trim_does_not_change_the_figure(self, path, deleted):
        """All, some and none of the rows trimmed, by a bare DELETE as an older
        binary issues it."""
        _add_mixed(path)
        assert read_compression_summary(path)["mcp_surfacing"] == _MIXED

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
                        server="docs",
                        tool="search",
                        original_chars=10,
                        compressed_chars=10,
                        surfacing_added_chars=1,
                    )
                )
        finally:
            store.close()
        _open(path, max_history=1)
        assert _query(path, "SELECT COUNT(*) FROM proxy_metrics") == [(2,)], "they were trimmed"
        assert _query(
            path, f"SELECT SUM(calls) FROM {_TABLE} WHERE kind = {TEXT} AND tool = 'search'"
        ) == [(5,)]
        assert _all_time(path) == _value(6, 1, 5, 110, 1180, structured=(2, 1, 1, 50))

    def test_filters(self, path):
        _add_mixed(path)
        _sql(path, f"{_TRIM} WHERE id IN (1, 4, 7)")
        _add(path, 5, tool="fetch")
        assert _all_time(path, tool="search") == _value(
            2, 1, 1, 100, 1200, structured=(2, 0, 1, 50)
        )
        assert _all_time(path, tool="fetch") == _value(2, 0, 2, 12, 580, structured=(0, 1, 0, 0))
        assert _all_time(path, source="mcp") == _all_time(path)
        assert _all_time(path, source="hook") == _value()

    def test_the_hook_filter_reads_zeros_beside_a_damaged_rollup(self, trimmed):
        _sql(trimmed, f"DROP TRIGGER {_TRIGGER}")
        assert _all_time(trimmed) is None
        assert _all_time(trimmed, source="mcp") is None
        assert _all_time(trimmed, source="hook") == _value()

    @pytest.mark.parametrize(
        ("when", "before"),
        [
            ("row", "typeof(original_chars)"),  # after the totals, before the retained rows
            ("row", f"FROM {_TABLE}"),  # after the retained rows, before the rollup
            ("trim", f"FROM {_TABLE}"),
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
                        "VALUES ('docs', 'search', 9, 9, 'mcp', 0.0, 9)"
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
        assert summary["mcp_surfacing"] == _value(2, 0, 2, 110, 1200)


class TestTrigger:
    @pytest.mark.parametrize("value", ["x", b"\xff", -1, 2.5, float("inf"), None])
    @pytest.mark.parametrize("accounting", [None, _STRUCTURED])
    def test_an_unusable_value_is_trimmed_and_counts_as_unrecorded(self, path, value, accounting):
        _add(path, 5)
        _add(path, value, compression_accounting=accounting)
        expected = (
            _value(1, 0, 1, 5, 600, structured=(0, 1, 0, 0))
            if accounting
            else _value(1, 1, 1, 5, 600)
        )
        assert _all_time(path) == expected, "the retained half"
        _sql(path, _TRIM)
        assert _all_time(path) == expected, "the trimmed half"

    @pytest.mark.parametrize("cols", [{"original_chars": 10.5}, {"compressed_chars": "x"}])
    @pytest.mark.parametrize("accounting", [None, _STRUCTURED])
    def test_an_unusable_size_matters_to_a_text_call_only(self, path, cols, accounting):
        _add(path, 5, compression_accounting=accounting, **cols)
        expected = _value(structured=(1, 0, 1, 5)) if accounting else _value(0, 1)
        assert _all_time(path) == expected, "the retained half"
        _sql(path, _TRIM)
        assert _all_time(path) == expected, "the trimmed half"

    def test_an_undatable_call_stays_recorded(self, path):
        _add(path, 9, created_at=1e300)
        _sql(path, _TRIM)
        assert _table(path) == [("unknown", "docs", "search", TEXT, 1, 1, 1, 9, 600)]
        assert _all_time(path) == _value(1, 0, 1, 9, 600)

    @pytest.mark.parametrize("is_error", [None, 2, "x"])
    @pytest.mark.parametrize("accounting", [None, _STRUCTURED])
    def test_a_null_key_falls_back_and_an_odd_error_flag_is_excluded(
        self, tmp_path, is_error, accounting
    ):
        """Only an outside schema allows the NULLs; the stock table rejects them."""
        path = tmp_path / "outside.db"
        _sql(
            path,
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, server TEXT, "
            "tool TEXT, original_chars INTEGER, compressed_chars INTEGER, "
            "cleaned_chars INTEGER DEFAULT 0, created_at REAL, is_error INTEGER)",
        )
        _open(path)
        _add(path, 9, server=None, tool=None, is_error=0)
        _add(path, 9, server=None, tool=None, is_error=is_error, compression_accounting=accounting)
        assert _all_time(path) == _value(1, 0, 1, 9, 600), "the retained half"
        _sql(path, _TRIM)
        assert _table(path) == [
            ("1970-01-01", "", "", TEXT, 1, 1, 1, 9, 600),
            ("1970-01-01", "", "", EXCLUDED, 1, 0, 0, 0, 0),
        ]
        assert _all_time(path) == _value(1, 0, 1, 9, 600)

    def test_the_source_match_is_binary_like_the_daily_rollup(self, tmp_path):
        """On an outside NOCASE ``source`` the daily rollup files ``'MCP'``
        apart, so a row here would have no mcp bucket and hide the figure."""
        path = tmp_path / "outside.db"
        _sql(
            path,
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "server TEXT NOT NULL, tool TEXT NOT NULL, original_chars INTEGER NOT NULL, "
            "compressed_chars INTEGER NOT NULL, cleaned_chars INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, source TEXT COLLATE NOCASE NOT NULL DEFAULT 'mcp')",
        )
        _open(path)
        _add(path, 9, source="MCP")
        assert _all_time(path)["recorded_calls"] == 1, "while retained it is counted"
        _sql(path, _TRIM)
        assert _table(path) == []
        assert _all_time(path) == _value()

    def test_no_trigger_without_the_column(self, tmp_path, monkeypatch):
        """A trigger reading a missing ``OLD`` column fails every delete."""
        path = tmp_path / "m.db"
        monkeypatch.delitem(metrics_store_module._MIGRATIONS, "surfacing_added_chars")
        _open(path)
        _sql(
            path,
            "INSERT INTO proxy_metrics (server, tool, original_chars, compressed_chars, source, "
            "created_at) VALUES ('s', 't', 10, 5, 'mcp', 0.0)",
            _TRIM,
        )
        names = {name for (name,) in _query(path, "SELECT name FROM sqlite_master")}
        assert not names & set(_OBJECTS)
        assert _DAILY_TRIGGER in names, "positive control: the rest was installed"
        assert _all_time(path) is None
        assert _all_time(path, source="hook") is None


class TestInt64:
    def test_two_buckets_past_int64_add_up_exactly(self, path):
        _add(path, 2**62)
        _add(path, 2**62 + 1, tool="fetch")
        _sql(path, _TRIM)
        assert _all_time(path)["added_chars"] == 2**63 + 1

    def test_one_bucket_past_int64_hides_the_figure_and_keeps_the_totals(self, path):
        _add(path, 2**62)
        _add(path, 2**62 + 1)
        _sql(path, _TRIM)
        summary = read_compression_all_time(path)
        assert summary["mcp_surfacing"] is None
        assert (summary["total_calls"], summary["saved_chars"]) == (2, 1200)


def _row_sql(kind: int, calls: int, *, day: str = "1970-01-01", rest: str = "0, 0, 0, 0") -> str:
    return f"INSERT INTO {_TABLE} VALUES ('{day}', 'docs', 'search', {kind}, {calls}, {rest})"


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
            [_row_sql(TEXT, 1, day="1970-01-02")],
            [_row_sql(NOT_KEPT, 1)],
            [f"DELETE FROM {_TABLE} WHERE kind = {EXCLUDED}"],
            [f"DELETE FROM {_TABLE}"],
            [
                f"UPDATE {_TABLE} SET calls = calls + 1 WHERE kind = {EXCLUDED}",
                f"INSERT INTO {_DAILY} (day, source, server, tool, legacy_calls) "
                "VALUES ('1970-01-02', 'mcp', 'docs', 'search', 1)",
            ],
        ],
        ids=[
            "no-rollup-trigger",
            "no-reset-trigger",
            "other-rollup-trigger",
            "other-reset-trigger",
            "no-table",
            "row-without-bucket",
            "a-call-too-many",
            "a-call-too-few",
            "no-rows",
            "surplus-and-deficit-in-two-buckets",
        ],
    )
    def test_a_disagreement_hides_the_figure_and_keeps_the_totals(self, trimmed, statements):
        _add(trimmed, 7, tool="fetch")
        _sql(trimmed, _TRIM)
        assert _all_time(trimmed, tool="fetch") == _value(1, 0, 1, 7, 600), "positive control"
        before = read_compression_all_time(trimmed)
        _sql(trimmed, *statements)
        after = read_compression_all_time(trimmed)
        assert after["mcp_surfacing"] is None
        assert after["error"] is None
        assert after["saved_chars"] == before["saved_chars"]
        assert after["hook_surfacing"] == before["hook_surfacing"]
        assert _all_time(trimmed, tool="fetch") is None, "the check is file-wide"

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

    def test_the_tool_filter_is_binary_like_the_daily_table(self, trimmed):
        """A table of outside making may compare its keys without case."""
        ((create,),) = _query(trimmed, f"SELECT sql FROM sqlite_master WHERE name = '{_TABLE}'")
        nocase = create.replace("tool TEXT", "tool TEXT COLLATE NOCASE", 1)
        assert nocase != create
        self._replace_table(trimmed, nocase)
        _sql(
            trimmed,
            f"DROP TRIGGER {_TRIGGER}",
            f"INSERT INTO {_TABLE} SELECT * FROM copied",
            metrics_store_module._MCP_SURFACING_ROLLUP_TRIGGER_DDL,
        )
        assert _all_time(trimmed, tool="search") == _TRIMMED, "positive control"
        assert read_compression_all_time(trimmed, tool="SEARCH")["total_calls"] == 0
        assert _all_time(trimmed, tool="SEARCH") == _value()

    @pytest.mark.parametrize("name", [_TRIGGER, _RESET])
    def test_an_undecodable_trigger_hides_only_the_figure(self, trimmed, name):
        """Its SQL is not valid UTF-8, so fetching it raises."""
        _sql(
            trimmed,
            "PRAGMA writable_schema = ON",
            "UPDATE sqlite_master SET sql = CAST(CAST(sql AS BLOB) || X'202F2AFF2A2F' AS TEXT) "
            f"WHERE name = '{name}'",
        )
        summary = read_compression_all_time(trimmed)
        assert (summary["available"], summary["error"]) == (True, None)
        assert (summary["total_calls"], summary["mcp_surfacing"]) == (5, None)
        assert _all_time(trimmed, source="hook") == _value()

    def test_a_view_under_the_tables_name_is_not_the_table(self, trimmed):
        self._replace_table(trimmed, f"CREATE VIEW {_TABLE} AS SELECT * FROM copied")
        assert _table(trimmed), "positive control: it reads like the table"
        assert _all_time(trimmed) is None

    def test_a_table_without_a_column_hides_the_figure_and_keeps_the_totals(self, trimmed):
        self._replace_table(
            trimmed,
            f"CREATE TABLE {_TABLE} AS SELECT day, server, tool, kind, calls, recorded_calls, "
            "adding_calls, added_chars FROM copied",
        )
        summary = read_compression_all_time(trimmed)
        assert summary["mcp_surfacing"] is None
        assert (summary["error"], summary["total_calls"]) == (None, 5)

    @pytest.mark.parametrize(
        ("kind", "assignment"),
        [
            (TEXT, "kind = 7"),
            (TEXT, "kind = 'x'"),
            (TEXT, "recorded_calls = 4"),
            (TEXT, "recorded_calls = -1, adding_calls = -1"),
            (TEXT, "adding_calls = 3"),
            (TEXT, "adding_calls = -1"),
            (TEXT, "added_chars = 1"),
            (TEXT, "added_chars = 0"),
            (TEXT, "adding_calls = 0"),
            (TEXT, "added_chars = 8.5"),
            (TEXT, "added_chars = 'x'"),
            (TEXT, "saved_chars = NULL"),
            (TEXT, "saved_chars = 9e999"),
            (STRUCTURED, "saved_chars = 1"),
            (STRUCTURED, "recorded_calls = 0, adding_calls = 0, added_chars = 0, saved_chars = 1"),
            (EXCLUDED, "kind = 7"),
            (EXCLUDED, "recorded_calls = 1"),
            (EXCLUDED, "saved_chars = 1"),
            (EXCLUDED, "kind = 3, recorded_calls = 1"),
        ],
    )
    def test_counts_its_trigger_could_not_leave_hide_the_figure(self, trimmed, kind, assignment):
        """The calls still add up, so only the check on the row itself tells."""
        _sql(trimmed, f"UPDATE {_TABLE} SET {assignment} WHERE kind = {kind}")
        assert _all_time(trimmed) is None

    def test_a_saving_without_a_recorded_call_hides_the_figure(self, trimmed):
        """Beside a healthy bucket, whose recorded calls would be credited with it."""
        _add(trimmed, None, tool="fetch")
        _sql(trimmed, _TRIM)
        assert _all_time(trimmed)["unrecorded_calls"] == 2, "positive control"
        _sql(trimmed, f"UPDATE {_TABLE} SET saved_chars = 500 WHERE tool = 'fetch'")
        assert _all_time(trimmed) is None

    @pytest.mark.parametrize("gone", [_TRIGGER, _DAILY_TRIGGER])
    def test_a_trim_one_trigger_missed_stays_visible_after_a_rebuild(self, trimmed, gone):
        """``CREATE TRIGGER`` with the stored SQL, as an older version's rebuild
        restores the daily one before this version sees the gap."""
        ((sql,),) = _query(trimmed, f"SELECT sql FROM sqlite_master WHERE name = '{gone}'")
        _sql(trimmed, f"DROP TRIGGER {gone}")
        _add(trimmed, 6)
        _sql(trimmed, _TRIM, sql, _CLEAR_STAMP)
        _open(trimmed)
        assert _all_time(trimmed) is None

        _sql(trimmed, _TRIM, f"DELETE FROM {_DAILY}")
        assert _all_time(trimmed) == _value(), "the documented reset clears it"

    def test_a_row_a_reset_left_behind_keeps_the_figure_hidden(self, trimmed):
        ((sql,),) = _query(trimmed, f"SELECT sql FROM sqlite_master WHERE name = '{_RESET}'")
        _sql(trimmed, f"DROP TRIGGER {_RESET}", f"DELETE FROM {_DAILY}", sql)
        assert _all_time(trimmed) is None
        for _ in range(3):
            _add(trimmed, 1)
        _sql(trimmed, _TRIM)
        assert _all_time(trimmed) is None, "later calls of the bucket do not hide it"


class TestInstallation:
    @staticmethod
    def _previous_release(monkeypatch: pytest.MonkeyPatch) -> None:
        """The release with the hook rollup but not this one."""
        monkeypatch.setattr(
            metrics_store_module,
            "_ROLLUP_OBJECT_NAMES",
            tuple(n for n in metrics_store_module._ROLLUP_OBJECT_NAMES if n not in _OBJECTS),
        )
        monkeypatch.setattr(
            MetricsStore, "_install_mcp_surfacing_rollup", staticmethod(lambda db: None)
        )
        monkeypatch.setattr(
            metrics_store_module,
            "_SCHEMA_FINGERPRINT",
            metrics_store_module._schema_fingerprint(),
        )

    def test_an_upgrade_counts_what_was_trimmed_before_it_as_not_kept(self, tmp_path, monkeypatch):
        path = tmp_path / "m.db"
        with monkeypatch.context() as patch:
            self._previous_release(patch)
            _open(path)
            _add(path, 50)
            _add(path, 50, compression_accounting=_STRUCTURED)
            _add(path, None, is_error=1)
            _add(path, None, is_error=1, tool="only-errors")
            _add(path, 50, source="hook")
            _sql(path, _TRIM)
            _add(path, 3)
        assert _query(path, f"SELECT name FROM sqlite_master WHERE name = '{_TABLE}'") == []
        assert _all_time(path) is None, "not until a writing open installs it"

        _open(path)
        assert [row[2:5] for row in _table(path)] == [
            ("only-errors", EXCLUDED, 1),
            ("search", EXCLUDED, 1),
            ("search", NOT_KEPT, 2),
        ]
        assert _all_time(path) == _value(1, 0, 1, 3, 600, not_kept=2)
        assert _all_time(path, tool="only-errors") == _value()
        _sql(path, _TRIM)
        assert _all_time(path) == _value(1, 0, 1, 3, 600, not_kept=2)

        for _ in range(2):  # the two releases take turns; the old one trims too
            with monkeypatch.context() as patch:
                self._previous_release(patch)
                _add(path, 2, tool="new")  # a bucket the seed never saw
                _open(path, max_history=0)
            _open(path)
        assert _query(path, "SELECT COUNT(*) FROM proxy_metrics") == [(0,)]
        assert _all_time(path) == _value(3, 0, 3, 7, 1800, not_kept=2)

    @pytest.mark.parametrize(
        ("errors", "excluded"),
        [("NULL", 0), ("'x'", 0), ("1.5", 1), ("-3", 0), ("9", 3), ("9e999", 0)],
    )
    def test_the_seed_survives_a_damaged_error_count(self, tmp_path, monkeypatch, errors, excluded):
        path = tmp_path / "m.db"
        with monkeypatch.context() as patch:
            self._previous_release(patch)
            _open(path)
            for _ in range(3):
                _add(path, 1)
            _sql(path, _TRIM, f"UPDATE {_DAILY} SET errors = {errors}")
        _open(path)
        assert _all_time(path) == _value(not_kept=3 - excluded)

    def test_a_table_recreated_after_a_drop_is_seeded_as_not_kept(self, trimmed):
        _sql(
            trimmed,
            f"DROP TRIGGER {_TRIGGER}",
            f"DROP TRIGGER {_RESET}",
            f"DROP TABLE {_TABLE}",
            _CLEAR_STAMP,
        )
        _open(trimmed)
        assert _all_time(trimmed) == _value(not_kept=4)

    def test_a_table_under_another_spelling_is_not_seeded_again(self, trimmed):
        _sql(
            trimmed,
            f"DROP TRIGGER {_TRIGGER}",
            f"DROP TRIGGER {_RESET}",
            f"ALTER TABLE {_TABLE} RENAME TO moved",
            f"ALTER TABLE moved RENAME TO {_TABLE.upper()}",
            _CLEAR_STAMP,
        )
        _open(trimmed)
        assert _query(trimmed, f"SELECT 1 FROM sqlite_master WHERE name = '{_TABLE.upper()}'")
        assert _all_time(trimmed) == _TRIMMED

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
        assert _all_time(trimmed) == _TRIMMED


class TestReset:
    def test_the_documented_reset_empties_it(self, trimmed):
        _sql(trimmed, _TRIM, f"DELETE FROM {_DAILY}")
        assert _table(trimmed) == []
        assert _all_time(trimmed) == _value()

    @pytest.mark.parametrize(
        "survivor", [{"tool": "fetch"}, {"server": "api"}, {"created_at": DAY}]
    )
    def test_deleting_one_daily_bucket_clears_only_its_rows(self, path, survivor):
        _add(path, 100)
        _add(path, None, is_error=1)
        _add(path, 7, **survivor)
        _sql(
            path,
            _TRIM,
            f"DELETE FROM {_DAILY} "
            "WHERE day = '1970-01-01' AND server = 'docs' AND tool = 'search'",
        )
        assert _all_time(path) == _value(1, 0, 1, 7, 600)

    def test_deleting_a_hook_bucket_of_the_same_key_clears_nothing(self, path):
        _add(path, 100)
        _add(path, 9, source="hook")
        _sql(path, _TRIM, f"DELETE FROM {_DAILY} WHERE source = 'hook'")
        assert _all_time(path) == _value(1, 0, 1, 100, 600)

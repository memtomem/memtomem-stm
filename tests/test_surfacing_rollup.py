"""Never-pruned rollup of the surfacing tables (#1650, after #1316).

The core property: purging rows never changes what ``read_surfacing_summary``
reports with ``all_time=True``. The rest is about installation, the markers,
repair, and the states in which the all-time counts report themselves
unavailable.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from memtomem_stm.surfacing import feedback_store as fs
from memtomem_stm.surfacing.feedback_store import FeedbackStore, read_surfacing_summary

DAY = 86400.0
OLD = time.time() - 200 * DAY
NEW = time.time() - DAY
COUNTS = (
    "events_total",
    "withheld_total",
    "distinct_tools",
    "opportunities_total",
    "opportunity_decisions",
    "total_feedback",
    "rating_distribution",
)


def _open(db: Path) -> None:
    store = FeedbackStore(db)
    store.initialize()
    store.close()


def _purge(db: Path, days: int = 90) -> int:
    """STM's own purge: feedback and memory paths first, then events."""
    store = FeedbackStore(db)
    store.initialize()
    try:
        return store.delete_events_older_than(days * DAY)
    finally:
        store.close()


def _sql(db: Path, *statements: str, params: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(db)
    try:
        for statement in statements:
            conn.execute(statement, params) if params else conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _event(conn: sqlite3.Connection, eid: str, tool: str, created: object, arm: object) -> None:
    conn.execute(
        "INSERT INTO surfacing_events (id, server, tool, memory_ids, scores, created_at, arm) "
        "VALUES (?, 'srv', ?, '[]', '[]', ?, ?)",
        (eid, tool, created, arm),
    )


def _rating(conn: sqlite3.Connection, event_id: str, rating: object, created: object) -> None:
    conn.execute(
        "INSERT INTO surfacing_feedback (surfacing_id, memory_id, rating, created_at) "
        "VALUES (?, 'm', ?, ?)",
        (event_id, rating, created),
    )


def _opportunity(
    conn: sqlite3.Connection, oid: str, tool: str, decision: object, created: object
) -> None:
    conn.execute(
        "INSERT INTO surfacing_opportunities (id, server, tool, arg_shape_json, response_len, "
        "gate_decision, created_at) VALUES (?, 'srv', ?, '{}', 1, ?, ?)",
        (oid, tool, decision, created),
    )


def _seed(db: Path) -> None:
    """Old and new rows of every kind the summary counts, across two tools."""
    conn = sqlite3.connect(db)
    try:
        _event(conn, "e1", "search", OLD, None)
        _event(conn, "e2", "search", OLD, "withheld")
        _event(conn, "e3", "grep", OLD, "shown")
        _event(conn, "e4", "grep", NEW, None)
        _event(conn, "e5", "find", OLD, "unexpected-arm")
        _rating(conn, "e1", "helpful", OLD)
        _rating(conn, "e3", "not_relevant", OLD)
        _rating(conn, "e4", "helpful", OLD)
        _rating(conn, "e2", "invented", OLD)
        _opportunity(conn, "o1", "search", "surfaced", OLD)
        _opportunity(conn, "o2", "grep", "error:TimeoutError", OLD)
        _opportunity(conn, "o3", "grep", "invented-decision", OLD)
        _opportunity(conn, "o4", "grep", "surfaced", NEW)
        conn.commit()
    finally:
        conn.close()


def _counts(db: Path, tool: str | None = None, *, all_time: bool = True) -> dict[str, object]:
    summary = read_surfacing_summary(db, tool, all_time=all_time)
    assert summary["error"] is None, summary["error"]
    return {key: summary[key] for key in COUNTS}


def _rollup(db: Path, tool: str | None = None) -> dict[str, object]:
    rollup = read_surfacing_summary(db, tool, all_time=True)["rollup"]
    assert isinstance(rollup, dict)
    return rollup


def _meta(db: Path) -> dict[str, str]:
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute("SELECT key, value FROM surfacing_rollup_meta").fetchall())
    finally:
        conn.close()


def _names(db: Path) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "stm_feedback.db"
    _open(path)
    _seed(path)
    return path


class TestExactness:
    @pytest.mark.parametrize("tool", [None, "search", "grep", "find", ""])
    def test_purge_does_not_change_the_all_time_figures(self, db: Path, tool: str | None):
        # Before any purge the rollup is empty, so all-time must equal the
        # retained reader's own filtered answer — the anchor for both halves.
        expected = _counts(db, tool, all_time=False)
        assert _counts(db, tool) == expected

        assert _purge(db) == 4

        assert _counts(db, tool) == expected
        # The purge did remove rows from the retained view, so the equality
        # above is the rollup's doing.
        if tool in (None, "search", "grep"):
            assert _counts(db, tool, all_time=False) != expected

    def test_the_seeded_figures(self, db: Path):
        _purge(db)

        assert _counts(db) == {
            "events_total": 3,
            "withheld_total": 1,
            "distinct_tools": 2,
            "opportunities_total": 4,
            "opportunity_decisions": {"surfaced": 2, "error:TimeoutError": 1, "other": 1},
            "total_feedback": 4,
            "rating_distribution": {"helpful": 2, "not_relevant": 1, "other": 1},
        }

    def test_without_the_triggers_the_purge_changes_the_figures(self, db: Path):
        """Negative control: the exactness test depends on the triggers."""
        before = _counts(db)
        _sql(db, *(f"DROP TRIGGER {name}" for name in fs._ROLLUP_TRIGGERS))
        cutoff = time.time() - 90 * DAY
        # The purge itself, as an older binary runs it: no reopen in between.
        _sql(
            db,
            "DELETE FROM surfacing_feedback WHERE surfacing_id IN "
            "(SELECT id FROM surfacing_events WHERE created_at < ?)",
            "DELETE FROM surfacing_opportunities WHERE created_at < ?",
            "DELETE FROM surfacing_events WHERE created_at < ?",
            params=(cutoff,),
        )
        assert _rollup(db)["installed"] is False

        _open(db)  # the repair re-creates the triggers, not the lost rows

        assert _rollup(db)["installed"] is True
        assert _counts(db) != before

    @pytest.mark.parametrize("tool", [None, "search", "grep", ""])
    def test_a_purge_by_an_older_binary_is_rolled_up(self, db: Path, tool: str | None):
        """The triggers live in the file: plain DELETEs in the released order count."""
        before = _counts(db, tool, all_time=False)
        cutoff = time.time() - 90 * DAY
        _sql(
            db,
            "DELETE FROM surfacing_feedback WHERE surfacing_id IN "
            "(SELECT id FROM surfacing_events WHERE created_at < ?)",
            "DELETE FROM surfacing_opportunities WHERE created_at < ?",
            "DELETE FROM surfacing_events WHERE created_at < ?",
            params=(cutoff,),
        )

        assert _counts(db, tool) == before

    def test_an_event_with_an_unexpected_arm_leaves_no_bucket(self, db: Path):
        _purge(db)
        conn = sqlite3.connect(db)
        try:
            values = {
                row[0]
                for row in conn.execute("SELECT value FROM surfacing_rollup WHERE kind = 'event'")
            }
        finally:
            conn.close()
        assert values == {"shown", "withheld"}

    def test_a_rating_whose_event_went_first_is_unattributed(self, db: Path):
        """An outside event-first delete: the retained join already loses the tool."""
        _sql(db, "DELETE FROM surfacing_events WHERE id = 'e1'")
        after_event = (_counts(db), _counts(db, "search"))
        _sql(db, "DELETE FROM surfacing_feedback WHERE surfacing_id = 'e1'")

        assert (_counts(db), _counts(db, "search")) == after_event
        assert _counts(db)["rating_distribution"] == {
            "helpful": 2,
            "not_relevant": 1,
            "other": 1,
        }
        assert _counts(db, "search")["total_feedback"] == 1  # e2's, still retained
        # No filter reaches an unattributed bucket, the empty tool name included.
        assert _counts(db, "")["total_feedback"] == 0

    def test_the_first_purge_after_an_upgrade_is_rolled_up(self, tmp_path: Path):
        path = tmp_path / "stm_feedback.db"
        _open(path)
        _seed(path)
        retained = _counts(path, all_time=False)
        # The file as an older binary leaves it: no rollup at all.
        _sql(
            path,
            *(f"DROP TRIGGER {name}" for name in fs._ROLLUP_TRIGGERS),
            "DROP TABLE surfacing_rollup",
            "DROP TABLE surfacing_rollup_meta",
        )

        _purge(path)

        assert _counts(path) == retained


class TestMalformedValues:
    def test_text_that_is_not_utf8_counts_as_other_before_and_after_a_purge(self, db: Path):
        conn = sqlite3.connect(db)
        try:
            # Stored as TEXT, as a foreign writer could.
            conn.execute(
                "INSERT INTO surfacing_feedback (surfacing_id, memory_id, rating, created_at) "
                "VALUES ('e1', 'm', CAST(X'FF6869' AS TEXT), ?)",
                (OLD,),
            )
            conn.execute(
                "INSERT INTO surfacing_opportunities (id, server, tool, arg_shape_json, "
                "response_len, gate_decision, created_at) "
                "VALUES ('o9', 'srv', 'grep', '{}', 1, CAST(X'FE' AS TEXT), ?)",
                (OLD,),
            )
            conn.commit()
        finally:
            conn.close()
        before = _counts(db)
        assert before["rating_distribution"] == {"helpful": 2, "not_relevant": 1, "other": 2}

        _purge(db)

        assert _counts(db) == before

    @pytest.mark.parametrize("all_time", [False, True])
    def test_a_blob_spelling_a_known_value_still_counts_as_other(self, db: Path, all_time: bool):
        """Only TEXT is decoded: a BLOB is not STM's value, whatever its bytes say."""
        conn = sqlite3.connect(db)
        try:
            _rating(conn, "e4", b"helpful", NEW)
            _opportunity(conn, "o9", "grep", b"surfaced", NEW)
            conn.commit()
        finally:
            conn.close()
        before = _counts(db, all_time=all_time)
        assert before["rating_distribution"] == {"helpful": 2, "not_relevant": 1, "other": 2}
        assert before["opportunity_decisions"] == {
            "surfaced": 2,
            "error:TimeoutError": 1,
            "other": 2,
        }
        if all_time:
            _sql(db, "DELETE FROM surfacing_feedback", "DELETE FROM surfacing_opportunities")
            assert _counts(db) == before

    def test_a_timestamp_that_is_not_a_number_counts_but_dates_nothing(self, db: Path):
        conn = sqlite3.connect(db)
        try:
            _event(conn, "e6", "grep", "junk", None)
            _rating(conn, "e1", "helpful", "junk")
            conn.commit()
        finally:
            conn.close()
        before = _counts(db)

        _sql(db, "DELETE FROM surfacing_feedback", "DELETE FROM surfacing_events")

        assert _counts(db) == before
        earliest = _rollup(db)["earliest_created_at"]
        assert isinstance(earliest, float)
        assert earliest == pytest.approx(OLD)


class TestInstallation:
    def test_a_fresh_file_is_complete_from_the_start(self, db: Path):
        rollup = _rollup(db)

        assert rollup["installed"] is True
        assert rollup["lost_before_install"] == 0
        assert rollup["incomplete_before"] is None
        assert rollup["complete_from"] == rollup["installed_at"]

    def test_a_file_shared_only_with_compression_feedback_counts_as_fresh(self, tmp_path: Path):
        path = tmp_path / "stm_feedback.db"
        _sql(path, "CREATE TABLE compression_feedback (id INTEGER PRIMARY KEY)")
        _open(path)

        assert _rollup(path)["lost_before_install"] == 0

    @pytest.mark.parametrize("table", fs._REQUIRED_TABLES)
    def test_any_earlier_surfacing_table_makes_the_loss_unknown(self, tmp_path: Path, table):
        """A partial reset can keep only some tables; any one of them is evidence."""
        path = tmp_path / "stm_feedback.db"
        conn = sqlite3.connect(path)
        try:
            conn.executescript(fs._SCHEMA)
            for other in fs._REQUIRED_TABLES:
                if other != table:
                    conn.execute(f"DROP TABLE {other}")
            conn.commit()
        finally:
            conn.close()
        _open(path)

        rollup = _rollup(path)
        assert rollup["installed"] is True
        assert rollup["lost_before_install"] is None
        assert rollup["incomplete_before"] == rollup["complete_from"]

    def test_reopening_an_intact_rollup_changes_nothing(self, db: Path):
        before = _meta(db)
        _open(db)
        assert _meta(db) == before

    def test_the_installation_rolls_back_with_the_migration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Installed inside _migrate's transaction: a later failure undoes it too."""
        path = tmp_path / "stm_feedback.db"
        seen_in_transaction: list[set[str]] = []
        real_install = fs._install_surfacing_rollup

        def install(db: sqlite3.Connection, *, fresh_file: bool) -> None:
            real_install(db, fresh_file=fresh_file)
            seen_in_transaction.append(
                {str(row[0]) for row in db.execute("SELECT name FROM sqlite_master")}
            )

        def fail(_n: int) -> bytes:
            raise RuntimeError("after the installation")

        monkeypatch.setattr(fs, "_install_surfacing_rollup", install)
        # The HMAC key is minted after the rollup, in the same transaction.
        monkeypatch.setattr(fs.secrets, "token_bytes", fail)
        with pytest.raises(RuntimeError, match="after the installation"):
            _open(path)

        # The installer ran and its objects existed inside the transaction...
        assert len(seen_in_transaction) == 1
        assert {"surfacing_rollup", *fs._ROLLUP_TRIGGERS} <= seen_in_transaction[0]
        # ...and the failure after it took them away with everything else.
        names = _names(path)
        assert not names & {*fs._ROLLUP_TRIGGERS, "surfacing_rollup", "surfacing_rollup_meta"}
        assert "surfacing_events" not in names

    def test_a_pre_352_event_table_beside_surviving_triggers_still_migrates(self, db: Path):
        """The feedback trigger names surfacing_events; the #352 swap must not trip on it."""
        _sql(
            db,
            f"DROP TRIGGER {fs._ROLLUP_EVENTS_TRIGGER}",
            "DROP TABLE surfacing_events",
            "CREATE TABLE surfacing_events (id TEXT PRIMARY KEY, server TEXT NOT NULL, "
            "tool TEXT NOT NULL, query TEXT NOT NULL, memory_ids TEXT NOT NULL, "
            "scores TEXT NOT NULL, created_at REAL NOT NULL)",
        )

        _open(db)

        rollup = _rollup(db)
        assert rollup["installed"] is True
        assert rollup["lost_before_install"] is None


class TestRepair:
    @pytest.mark.parametrize("trigger", fs._ROLLUP_TRIGGERS)
    def test_a_dropped_trigger_is_recreated_with_the_loss_unknown(self, db: Path, trigger: str):
        installed = _meta(db)["rollup_installed_at"]
        _sql(db, f"DROP TRIGGER {trigger}")
        assert _rollup(db)["installed"] is False
        # Not ``> installed``: a coarse clock can stamp both in the same tick.
        before_repair = time.time()

        _open(db)

        meta = _meta(db)
        assert meta["rollup_installed_at"] == installed
        assert meta["rollup_rows_lost_before_install"] == "unknown"
        assert float(meta["rollup_complete_from"]) >= before_repair
        assert _rollup(db)["installed"] is True

    @pytest.mark.parametrize("table", ["surfacing_rollup", "surfacing_rollup_meta"])
    def test_a_foreign_table_is_set_aside_and_rebuilt(self, db: Path, table: str):
        # Same name, different SQL: the installer does not read or write into it.
        _sql(
            db,
            *(f"DROP TRIGGER IF EXISTS {name}" for name in fs._ROLLUP_TRIGGERS),
            f"ALTER TABLE {table} RENAME TO moved",
            f"CREATE TABLE {table} (unrelated TEXT)",
        )

        _open(db)

        assert any(name.startswith(f"{table}_replaced_") for name in _names(db))
        assert _rollup(db)["installed"] is True
        assert _meta(db)["rollup_rows_lost_before_install"] == "unknown"
        _purge(db)
        assert _counts(db)["events_total"] == 3

    @pytest.mark.parametrize(
        "alteration",
        [
            # SQLite resolves names without regard to case: both still occupy
            # the rollup's names, and renaming rewrites the triggers' SQL.
            (
                "ALTER TABLE surfacing_rollup RENAME TO moving",
                "ALTER TABLE moving RENAME TO SURFACING_ROLLUP",
            ),
            (
                "ALTER TABLE surfacing_rollup_meta RENAME TO moving",
                "ALTER TABLE moving RENAME TO Surfacing_Rollup_Meta",
            ),
            ("ALTER TABLE surfacing_rollup ADD COLUMN extra TEXT",),
        ],
        ids=["case-variant rollup", "case-variant meta", "altered rollup"],
    )
    def test_a_table_changed_under_live_triggers_is_repaired(
        self, db: Path, alteration: tuple[str, ...]
    ):
        """The triggers are left in place: the repair must drop them before the rename."""
        _sql(db, *alteration)
        assert _rollup(db)["installed"] is False

        _open(db)

        assert _rollup(db)["installed"] is True
        assert any("_replaced_" in name for name in _names(db))
        before = _counts(db)
        _purge(db)
        assert _counts(db) == before

    def test_a_case_variant_table_before_installation_does_not_break_the_purge(
        self, tmp_path: Path
    ):
        path = tmp_path / "stm_feedback.db"
        _sql(path, "CREATE TABLE SURFACING_ROLLUP (unrelated TEXT)")
        _open(path)
        _seed(path)
        before = _counts(path)

        assert _purge(path) == 4

        assert _counts(path) == before

    def test_a_case_variant_surfacing_table_is_not_a_fresh_file(self, tmp_path: Path):
        path = tmp_path / "stm_feedback.db"
        _sql(
            path,
            "CREATE TABLE SEEN_MEMORIES (memory_id TEXT PRIMARY KEY, first_seen_at REAL NOT "
            "NULL, last_seen_at REAL NOT NULL, seen_count INTEGER NOT NULL DEFAULT 1)",
        )
        _open(path)

        assert _rollup(path)["lost_before_install"] is None

    def test_a_marker_that_is_not_utf8_is_damage_not_a_crash(self, db: Path):
        _sql(
            db,
            "UPDATE surfacing_rollup_meta SET value = CAST(X'FF' AS TEXT) "
            "WHERE key = 'rollup_complete_from'",
        )
        assert _rollup(db)["installed"] is False

        _open(db)

        assert _rollup(db)["installed"] is True

    @pytest.mark.parametrize("value", ["1", "42", "-1"])
    def test_a_loss_count_the_installer_never_writes_is_damage(self, db: Path, value: str):
        _sql(
            db,
            "UPDATE surfacing_rollup_meta SET value = ? "
            "WHERE key = 'rollup_rows_lost_before_install'",
            params=(value,),
        )
        assert _rollup(db)["installed"] is False

        _open(db)

        assert _meta(db)["rollup_rows_lost_before_install"] == "unknown"

    def test_a_moved_boundary_beside_a_known_loss_is_damage(self, db: Path):
        _sql(
            db,
            "UPDATE surfacing_rollup_meta SET value = '1' WHERE key = 'rollup_complete_from'",
        )
        assert _rollup(db)["installed"] is False


class TestUnavailable:
    def test_no_counts_without_a_whole_rollup_but_the_recent_faults_stay(self, db: Path):
        today = time.strftime("%Y-%m-%d", time.gmtime())
        _sql(
            db,
            f"DROP TRIGGER {fs._ROLLUP_FEEDBACK_TRIGGER}",
            "INSERT INTO surfacing_faults (day, server, tool, kind, count, last_at) "
            f"VALUES ('{today}', 'srv', 'grep', 'error_timeout', 3, {time.time()})",
        )

        summary = read_surfacing_summary(db, all_time=True)

        assert summary["rollup"]["installed"] is False  # type: ignore[index]
        assert summary["events_total"] == 0
        assert summary["faults"] == {"error_timeout": 3}
        assert summary["active_faults"] == {"error_timeout": 3}

    def test_the_retained_summary_carries_no_rollup(self, db: Path):
        summary = read_surfacing_summary(db)
        assert summary["scope"] == "retained"
        assert "rollup" not in summary

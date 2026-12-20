"""``scripts/stm_trial.py --preflight / --analyze / --replay``.

The preflight must decide every refusal before an arm or an outcome is read,
and the analysis may read them only after it passes. The analysis is one
document on stdout; replay must reproduce the report's derived block, every
number its export determines. The report's other sections are checked against
that block here, as properties of the generator, not by replay.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from memtomem_stm.surfacing.trial import Assignment, MemoryRow, Outcome
from memtomem_stm.surfacing.grams import _PLATFORM_CASEFOLD
from memtomem_stm.surfacing.trial_analysis import (
    StreamCounts,
    derived,
    export_document,
)
from stm_trial_fixtures import DAY, _extract, _record_event, make_env, st

START = 2_000_000.0
FROZEN = START + 8 * DAY
T = 600


def _freeze(env: dict[str, Path], target: int) -> None:
    # collection hashes paths with the platform's casefold; extraction must match
    _extract(env, now=lambda: START, casefold=_PLATFORM_CASEFOLD)
    st.freeze(
        env["trial"],
        env["feedback"],
        holdout_rate=0.2,
        target=target,
        min_events=0,
        now=lambda: FROZEN,
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    env = make_env(tmp_path, monkeypatch)
    _freeze(env, target=2)
    return env


def _sql(env: dict[str, Path], sql: str, rows: list[tuple[Any, ...]] | None = None) -> None:
    with closing(sqlite3.connect(env["trial"])) as db, db:
        if rows is None:
            db.execute(sql)
        else:
            db.executemany(sql, rows)


def _assign(
    env: dict[str, Path],
    event: str,
    created_at: float,
    rate: float | None = 0.2,
    eligible: tuple[int, ...] = (1,),
    arm: str = "shown",
) -> None:
    _sql(
        env,
        "INSERT INTO assignments (event_key, created_at, arm, holdout_rate, memory_keys)"
        " VALUES (?, ?, ?, ?, '[]')",
        [(event, created_at, arm, rate)],
    )
    _sql(
        env,
        "INSERT INTO assignment_memories (event_key, memory_key, eligible, snippet_grams)"
        " VALUES (?, ?, ?, '[]')",
        [(event, f"{event}-m{i}", flag) for i, flag in enumerate(eligible)],
    )


def _run(env: dict[str, Path], started: float, ended: float | None, retention: int = 90) -> None:
    _sql(
        env,
        "INSERT INTO coverage (started_at, ended_at, cleanup_period_days, stats_retention_days,"
        " key_fingerprint) VALUES (?, ?, 30, ?, 'x')",
        [(started, ended, retention)],
    )


def _ready(env: dict[str, Path]) -> None:
    """Two analysable rows, and a completed run long enough after them."""
    _assign(env, "e1", FROZEN + 10)
    _assign(env, "e2", FROZEN + 20, arm="withheld")
    _run(env, FROZEN + DAY, FROZEN + DAY + 60)


def _pre(env: dict[str, Path]) -> dict[str, Any]:
    return st.preflight(env["trial"], env["feedback"])


def _failed(result: dict[str, Any]) -> set[str]:
    return {name for name, c in result["checks"].items() if c["ok"] is not True}


# -- preflight ----------------------------------------------------------------------------


def test_preflight_passes_when_everything_holds(env: dict[str, Path]) -> None:
    _ready(env)
    out = _pre(env)
    assert out["ok"] is True, out
    assert out["checks"]["target"]["analysable_rows"] == 2
    assert out["checks"]["retention_gap"]["excluded_intervals"] == 0


def test_without_a_trial_record_the_rest_is_unevaluable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(tmp_path, monkeypatch)
    _extract(env, now=lambda: START)
    out = _pre(env)
    assert out["ok"] is False
    assert out["checks"]["trial_record"]["ok"] is False
    assert all(c["ok"] is None for n, c in out["checks"].items() if n != "trial_record")


@pytest.mark.parametrize(
    ("damage", "failed"),
    [
        ("UPDATE meta SET value = 'deadbeefdeadbeef' WHERE name = 'key_fingerprint'", "key"),
        ("DELETE FROM meta WHERE name = 'key_fingerprint'", "key"),
        ("UPDATE trial_record SET stoplist_sha256 = 'x'", "stoplist"),
        ("UPDATE trial_record SET stoplist_size = stoplist_size + 1", "stoplist"),
    ],
)
def test_key_and_stoplist_must_match_the_record(
    env: dict[str, Path], damage: str, failed: str
) -> None:
    _ready(env)
    _sql(env, damage)
    assert _failed(_pre(env)) == {failed}


def test_a_partial_trailing_digest_is_rejected(env: dict[str, Path]) -> None:
    _ready(env)
    with closing(sqlite3.connect(env["trial"])) as db, db:
        blob = db.execute("SELECT stoplist FROM trial_record").fetchone()[0] + b"\x01"
        db.execute(
            "UPDATE trial_record SET stoplist = ?, stoplist_sha256 = ?",
            (blob, hashlib.sha256(blob).hexdigest()),
        )
    assert _failed(_pre(env)) == {"stoplist"}


def test_latest_unfinished_run_fails_an_older_one_is_only_counted(env: dict[str, Path]) -> None:
    _ready(env)
    _run(env, FROZEN + 2, None)  # an old crash, later runs completed
    out = _pre(env)
    assert out["ok"] is True and out["checks"]["writer"]["older_unfinished_runs"] == 1
    _run(env, FROZEN + 2 * DAY, None)
    assert _failed(_pre(env)) == {"writer"}


def test_any_pre_freeze_assignment_refuses_even_without_eligible_memory(
    env: dict[str, Path],
) -> None:
    _ready(env)
    _assign(env, "early", FROZEN - 1, eligible=(0,))
    assert _failed(_pre(env)) == {"pre_freeze"}


def test_retention_gap_threshold_is_exact(env: dict[str, Path]) -> None:
    _ready(env)
    with closing(sqlite3.connect(env["trial"])) as db:
        reach = max(
            r[0] for r in db.execute("SELECT ended_at FROM coverage WHERE ended_at IS NOT NULL")
        )
    _run(env, reach + 90 * DAY, reach + 90 * DAY + 1)
    assert _pre(env)["ok"] is True  # exactly the retention: no breach
    _run(env, reach + 90 * DAY + 1 + 90 * DAY + 0.5, reach + 181 * DAY)
    out = _pre(env)
    assert _failed(out) == {"retention_gap"}
    assert out["checks"]["retention_gap"]["excluded_intervals"] is None


def test_target_counts_only_post_freeze_rows_at_the_frozen_rate(env: dict[str, Path]) -> None:
    _assign(env, "a", FROZEN + 10)
    _assign(env, "b", FROZEN + 11, rate=None)
    _assign(env, "c", FROZEN + 12, rate=0.5)
    _assign(env, "d", FROZEN + 13, eligible=(0,))
    _run(env, FROZEN + DAY, FROZEN + DAY + 1)
    out = _pre(env)
    assert out["checks"]["target"]["analysable_rows"] == 1
    assert _failed(out) == {"target"}


def test_rows_with_missing_outcomes_still_count_toward_the_target(env: dict[str, Path]) -> None:
    _assign(env, "a", FROZEN + 10, eligible=(1, 1))  # no stream: both outcomes will be missing
    _run(env, FROZEN + DAY, FROZEN + DAY + 1)
    assert _pre(env)["ok"] is True


def test_follow_up_needs_a_run_started_t_after_the_last_assignment(env: dict[str, Path]) -> None:
    _ready(env)
    _assign(env, "late", FROZEN + DAY + 59 - T, rate=0.5)  # any assignment counts, even excluded
    assert _failed(_pre(env)) == {"follow_up"}
    _run(env, FROZEN + DAY + 59, FROZEN + DAY + 70)
    assert _pre(env)["ok"] is True


# -- read isolation -----------------------------------------------------------------------

PREFLIGHT_READABLE = (
    {("meta", "name"), ("meta", "value")}
    | {
        ("trial_record", c)
        for c in (
            "stoplist",
            "stoplist_sha256",
            "stoplist_size",
            "burnin_start",
            "n",
            "t",
            "holdout_rate",
            "target_count",
            "key_fingerprint",
            "frozen_at",
        )
    }
    | {
        ("coverage", c)
        for c in ("run_id", "started_at", "ended_at", "stats_retention_days", "cleanup_period_days")
    }
    | {("assignments", c) for c in ("event_key", "created_at", "holdout_rate")}
    | {("assignment_memories", c) for c in ("event_key", "eligible")}
)


def _watch(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, log: list[Any]
) -> set[tuple[str, str]]:
    key_reads: set[tuple[str, str]] = set()
    real = sqlite3.connect

    def trial(action: int, a: str | None, b: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_READ:
            log.append((a or "", b or ""))
        return sqlite3.SQLITE_OK

    def key(action: int, a: str | None, b: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_READ:
            key_reads.add((a or "", b or ""))
        return sqlite3.SQLITE_OK

    class Watched:
        """Observe every read while still applying whatever authorizer the code installs."""

        def __init__(self, conn: sqlite3.Connection, observe: Any) -> None:
            self._conn, self._observe = conn, observe
            self.set_authorizer(None)

        def set_authorizer(self, fn: Any) -> None:
            def both(*args: Any) -> int:
                self._observe(*args)
                return sqlite3.SQLITE_OK if fn is None else fn(*args)

            self._conn.set_authorizer(both)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

    def connect(target: Any, *args: Any, **kwargs: Any) -> Any:
        conn = real(target, *args, **kwargs)
        return Watched(conn, trial if env["trial"].name in str(target) else key)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return key_reads


def _populate_forbidden(env: dict[str, Path]) -> None:
    _sql(
        env,
        "INSERT INTO assignment_opportunities (opportunity_key, event_key, arm, holdout_rate,"
        " gate_decision, created_at) VALUES ('o1', NULL, 'withheld', 0.2, 'pass', ?)",
        [(FROZEN + 5,)],
    )
    _sql(env, "INSERT INTO meta (name, value) VALUES ('sentinel', 'x')")


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE meta SET value = 'deadbeefdeadbeef' WHERE name = 'key_fingerprint'",
        "DELETE FROM meta WHERE name = 'key_fingerprint'",
        "UPDATE trial_record SET stoplist_sha256 = 'x'",
        "INSERT INTO coverage (started_at, ended_at, cleanup_period_days, stats_retention_days,"
        " key_fingerprint) VALUES (9e12, NULL, 30, 90, 'x')",
        "UPDATE assignments SET created_at = 1 WHERE event_key = 'e1'",
        "INSERT INTO coverage (started_at, ended_at, cleanup_period_days, stats_retention_days,"
        " key_fingerprint) VALUES (9e12, 9e12, 30, 90, 'x')",
        "DELETE FROM assignment_memories",
        "UPDATE assignments SET created_at = 9e12 WHERE event_key = 'e1'",
        "DELETE FROM trial_record",
        "UPDATE coverage SET ended_at = 9e12 WHERE ended_at < 2691200",
        "UPDATE coverage SET stats_retention_days = 1",
        "UPDATE trial_record SET target_count = 0",
        "UPDATE trial_record SET t = 0.5",
        "INSERT INTO coverage (started_at, ended_at, cleanup_period_days, stats_retention_days,"
        " key_fingerprint) VALUES (9e12, 0, 30, 90, 'x')",
    ],
)
def test_a_refusal_reads_no_arm_and_no_outcome(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: str
) -> None:
    _ready(env)
    _populate_forbidden(env)
    _sql(env, damage)

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("an outcome input was loaded")

    monkeypatch.setattr(st, "load_resolve_inputs", boom)
    monkeypatch.setattr(st, "resolve", boom)
    log: list[Any] = []
    key_reads = _watch(env, monkeypatch, log)
    with pytest.raises(st.TrialError, match="preflight failed"):
        st.analyze(env["trial"], env["feedback"])
    assert set(log) <= PREFLIGHT_READABLE, sorted(set(log) - PREFLIGHT_READABLE)
    assert key_reads <= {("stm_meta", "name"), ("stm_meta", "value")}


def test_outcome_reads_happen_only_after_the_preflight_passes(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(env)
    _populate_forbidden(env)
    log: list[Any] = []
    _watch(env, monkeypatch, log)
    real = st._preflight

    def marked(*args: Any) -> Any:
        out = real(*args)
        log.append("preflight-done")
        return out

    monkeypatch.setattr(st, "_preflight", marked)
    st.analyze(env["trial"], env["feedback"])
    done = log.index("preflight-done")
    before = {x for x in log[:done] if isinstance(x, tuple)}
    after = {x for x in log[done:] if isinstance(x, tuple)}
    assert before <= PREFLIGHT_READABLE, sorted(before - PREFLIGHT_READABLE)
    assert ("assignments", "arm") in after and ("assignment_opportunities", "arm") in after


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_errors_carry_no_path_or_fingerprint(
    env: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "SENTINEL-feedback-dir" / "fb.db"
    rc = st.main(["--analyze", "--trial-db", str(env["trial"]), "--feedback-db", str(missing)])
    err = capsys.readouterr().err
    assert rc == 1 and "SENTINEL" not in err
    _ready(env)
    _sql(env, "UPDATE meta SET value = 'feedfacefeedface' WHERE name = 'key_fingerprint'")
    rc = st.main(
        ["--analyze", "--trial-db", str(env["trial"]), "--feedback-db", str(env["feedback"])]
    )
    err = capsys.readouterr().err
    assert rc == 1 and "feedface" not in err and str(env["trial"]) not in err


# -- end to end and replay ----------------------------------------------------------------


@pytest.fixture
def analysed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Real events copied by the extractor, one per arm, then analysed."""
    env = make_env(tmp_path, monkeypatch)
    _freeze(env, target=2)
    _record_event(env, "1111111111111111", arm="shown", created_at=FROZEN + 10)
    _record_event(
        env,
        "2222222222222222",
        arm="withheld",
        created_at=FROZEN + 20,
        tool_use_id="toolu_B",
        memory_id="9f1c1b1e-0000-4000-8000-000000000002",
    )
    _extract(env, now=lambda: FROZEN + DAY, casefold=_PLATFORM_CASEFOLD)
    env["analysis"] = tmp_path / "analysis.json"
    env["analysis"].write_text(json.dumps(st.analyze(env["trial"], env["feedback"])))
    return env


def _assert_report_consistent(report: dict[str, Any]) -> None:
    """Every report count the export also fixes agrees with the ``derived`` block.

    Replay checks only that block; this is what keeps the rest of the report
    from contradicting it.
    """
    block = report["derived"]
    for metric in ("y1", "y2"):
        totals = block["estimates"][metric]["totals"]
        for arm in ("shown", "withheld"):
            for field in ("n", "success", "missing"):
                strata = sum(
                    report["strata"][k][metric]["totals"][arm][field] for k in report["strata"]
                )
                assert strata == totals[arm][field], (metric, arm, field)
    memory = report["integrity"]["memory_rows"]
    for arm in ("shown", "withheld"):
        y1, y2 = block["estimates"]["y1"]["totals"][arm], block["estimates"]["y2"]["totals"][arm]
        assert y1["missing"] == y2["missing"] == sum(m[arm] for m in memory["missing"].values())
        assert memory["reexposed"]["true"][arm] + memory["reexposed"]["false"][arm] == (
            y1["n"] - y1["missing"]
        )
        assert block["rows"][arm] == y1["n"]
    assert memory["crossover_withheld"] == memory["reexposed"]["true"]["withheld"]
    assert report["preflight"]["target"]["analysable_rows"] == sum(block["rows"].values())


def test_analyze_reports_rows_in_a_halted_stream_and_filters_none(
    analysed: dict[str, Path],
) -> None:
    before = json.loads(analysed["analysis"].read_text())["report"]
    assert before["integrity"]["halted_streams"] == {
        "streams": 0,
        "rows": {"shown": 0, "withheld": 0},
        "observed_rows": {"shown": 0, "withheld": 0},
    }
    _sql(analysed, "UPDATE streams SET halted = 1")
    with closing(sqlite3.connect(analysed["trial"])) as db:
        (streams,) = db.execute("SELECT COUNT(*) FROM streams").fetchone()
    assert streams >= 1
    after = st.analyze(analysed["trial"], analysed["feedback"])["report"]
    assert after["integrity"]["halted_streams"] == {
        "streams": streams,
        "rows": {"shown": 1, "withheld": 1},
        "observed_rows": {"shown": 1, "withheld": 1},
    }
    assert after["derived"] == before["derived"]


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE output_grams SET grams = 'bad'",  # AttributeError while decoding
        None,  # OSError from a timestamp conversion the platform refuses
    ],
)
def test_any_failure_past_the_preflight_refuses_with_the_class_alone(
    analysed: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sql: str | None,
) -> None:
    if sql is None:

        def refuse(_: Any) -> Any:
            raise OSError(22, "Invalid argument")

        monkeypatch.setattr(st, "_iso", refuse)
        expected = "OSError"
    else:
        _sql(analysed, sql)
        expected = "AttributeError"
    rc = st.main(
        [
            "--analyze",
            "--trial-db",
            str(analysed["trial"]),
            "--feedback-db",
            str(analysed["feedback"]),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1 and captured.out == ""
    assert expected in captured.err and "Traceback" not in captured.err


def test_preflight_refuses_any_failure_with_the_class_alone(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(env)

    def broken(*_: Any) -> Any:
        raise AttributeError("feedfacecafe0123")

    monkeypatch.setattr(st, "_preflight", broken)
    rc = st.main(
        ["--preflight", "--trial-db", str(env["trial"]), "--feedback-db", str(env["feedback"])]
    )
    captured = capsys.readouterr()
    assert rc == 1 and captured.out == ""
    assert "AttributeError" in captured.err and "feedface" not in captured.err


def test_replay_names_no_key_it_does_not_know(analysed: dict[str, Path]) -> None:
    doc = json.loads(analysed["analysis"].read_text())
    doc["report"]["derived"]["x\n\x1b[2Jforged"] = 1
    analysed["analysis"].write_text(json.dumps(doc))
    with pytest.raises(st.TrialError, match="1 unexpected field") as raised:
        st.replay(analysed["analysis"])
    assert "forged" not in str(raised.value) and "\x1b" not in str(raised.value)


def test_analyze_returns_a_report_and_an_aggregate_only_export(analysed: dict[str, Path]) -> None:
    doc = json.loads(analysed["analysis"].read_text())
    assert set(doc) == {"report", "export"}
    block = doc["report"]["derived"]
    _assert_report_consistent(doc["report"])
    with closing(sqlite3.connect(analysed["trial"])) as db:
        digest = db.execute("SELECT stoplist_sha256 FROM trial_record").fetchone()[0]
    assert doc["report"]["seed"] == int(digest[:16], 16)
    assert block["rows"] == {"shown": 1, "withheld": 1}
    # shown at toolu_A: the next call reads the note (Y1) and the later text reuses it (Y2);
    # withheld at toolu_B: nothing after it opens the note, the same later text reuses it
    y1, y2 = block["estimates"]["y1"]["totals"], block["estimates"]["y2"]["totals"]
    assert y1 == {
        "shown": {"n": 1, "success": 1, "missing": 0},
        "withheld": {"n": 1, "success": 0, "missing": 0},
    }
    assert y2 == {
        "shown": {"n": 1, "success": 1, "missing": 0},
        "withheld": {"n": 1, "success": 1, "missing": 0},
    }
    assert block["estimates"]["y1"]["delta"] == 1.0 and block["estimates"]["y2"]["delta"] == 0.0
    assert [(r["arm"], r["y1_success"], r["y2_success"]) for r in doc["export"]["rows"]] == [
        ("shown", 1, 1),
        ("withheld", 0, 1),
    ]
    assert set(doc["export"]) == {"schema", "rows"}
    text = json.dumps(doc["export"])
    assert "stream:" not in text and "event:" not in text and "20" + "26" not in text


def test_replay_reproduces_the_report_without_either_database(
    analysed: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_database(*_: object, **__: object) -> None:
        raise AssertionError("replay opened a database")

    monkeypatch.setattr(sqlite3, "connect", no_database)
    out = st.replay(analysed["analysis"])
    assert out["ok"] is True and out["streams"] >= 1


def test_cli_preflight_exit_codes(env: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--preflight", "--trial-db", str(env["trial"]), "--feedback-db", str(env["feedback"])]
    assert st.main(args) == st.PREFLIGHT_FAILED_EXIT
    assert json.loads(capsys.readouterr().out)["ok"] is False
    _ready(env)
    assert st.main(args) == 0


# -- the integrity report, from controlled outcomes ---------------------------------------


def _a(
    key: str, arm: str, stream: str | None, call: str | None, rate: float | None = 0.2
) -> Assignment:
    return Assignment(key, FROZEN + 1, stream, call, True, None, arm, rate)  # type: ignore[arg-type]


def _o(event: str, mem: str, arm: str, status: str = "ok", **kw: Any) -> Outcome:
    base: dict[str, Any] = dict(
        y1=False,
        y2=False,
        reexposed=False,
        delivery="undelivered",
        delivery_basis="header",
        window_len=12,
        arm_violation=False,
        duplicate_run=False,
        stream_mismatch=False,
        stale_entry=False,
        clock_anomaly=False,
        null_ts=False,
        shared_ordinal=False,
    )
    if status != "ok":
        base.update(y1=None, y2=None, reexposed=None, window_len=0)
    base.update(kw)
    return Outcome(event_key=event, memory_key=mem, arm=arm, status=status, **base)  # type: ignore[arg-type]


def test_integrity_counts_events_once_and_groups_before_the_mask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignments = [
        _a("e1", "shown", "s1", "c1"),
        _a("e2", "withheld", "s1", "c1"),  # same call as e1: a mixed-arm duplicate group
        _a("e3", "withheld", "s2", "c2"),
        _a("e4", "shown", "s2", "c2", rate=0.5),  # duplicate with a rate-excluded member
        _a("e5", "shown", "s3", "c3"),
        _a("e6", "withheld", "s3", "c3"),  # duplicate whose member has no eligible memory
        _a("e7", "shown", None, None),
        _a("e8", "shown", None, None, rate=None),  # NULL rate: excluded
        _a("e9", "withheld", None, None),  # a second NULL-stream event: its own cluster
    ]
    memories = [
        MemoryRow(e, f"{e}-m{i}", True, None, frozenset(), None, frozenset())
        for e, k in (
            ("e1", 2),
            ("e2", 1),
            ("e3", 1),
            ("e4", 1),
            ("e5", 1),
            ("e7", 1),
            ("e8", 1),
            ("e9", 1),
        )
        for i in range(k)
    ]
    outcomes = (
        _o("e1", "e1-m0", "shown", stale_entry=True, window_len=3, reexposed=True),
        _o("e1", "e1-m1", "shown", stale_entry=True, window_len=3),
        _o("e2", "e2-m0", "withheld", reexposed=True),
        _o("e3", "e3-m0", "withheld", y1=True),
        _o("e4", "e4-m0", "shown"),
        _o("e5", "e5-m0", "shown", reexposed=None, y1=None, y2=None, status="no_ledger"),
        _o("e7", "e7-m0", "shown", status="not_extracted"),
        _o("e8", "e8-m0", "shown", y1=True),
        _o("e9", "e9-m0", "withheld", status="not_extracted"),
    )
    monkeypatch.setattr(st, "resolve", lambda *a, **k: outcomes)
    record = st._Record(b"", "ab" * 32, 0, START, 12, T, 0.2, 1, "fp", FROZEN)
    from memtomem_stm.surfacing.trial import InjectionRecord, LedgerEntry

    ledger = st.Ledger(
        frozenset({"s1", "s2", "s3", "elsewhere"}),
        # e5/e6's call sits in another stream: a stream mismatch for both
        entries=(LedgerEntry("elsewhere", 1, "c3", None, True, True, 1.0),),
        # an STM block on c1: e2 (withheld) is an arm violation; e1 stays undelivered
        injections=(InjectionRecord("s1", 2, "c1", 1.0, None, "h", True, frozenset()),),
    )
    opportunities = [(None, "withheld"), ("e4", "shown"), ("gone", "shown"), ("e1", "shown")]
    report, counts = st._report(
        record,
        {"retention_gap": {"ok": True}, "target": {"analysable_rows": 7}},
        assignments,
        memories,
        ledger,
        frozenset(),
        {"s1": False, "s2": True},
        frozenset({"s1", "s3", "nowhere"}),  # "nowhere" holds no assignment
        opportunities,
        [(1, START, START + 1, 90, 30), (2, START + 40 * DAY, START + 40 * DAY + 1, 90, 30)],
    )
    integ = report["integrity"]
    _assert_report_consistent(report)
    assert report["seed"] == int("ab" * 8, 16)
    everyone, analysed = integ["all_assigned_events"], integ["population_events"]
    assert everyone["arm_violation"] == {"shown": 0, "withheld": 1}  # e2
    assert analysed["arm_violation"] == {"shown": 0, "withheld": 1}
    assert everyone["stream_mismatch"] == {"shown": 1, "withheld": 1}  # e5, e6
    assert analysed["stream_mismatch"] == {"shown": 1, "withheld": 0}  # e6 has no row
    # e1, e4, e5, e7, e8 are shown and undelivered by header; e4 and e8 are excluded
    assert everyone["shown_undelivered"] == {"id": 0, "header": 5}
    assert analysed["shown_undelivered"] == {"id": 0, "header": 3}
    assert integ["windows"]["stale_entry"] == {"shown": 1, "withheld": 0}  # e1 once, not per memory
    assert integ["windows"]["short"] == {"shown": 1, "withheld": 0}
    assert integ["windows"]["observed"] == {"shown": 1, "withheld": 2}
    dup = integ["duplicate_runs"]
    assert dup["groups"] == 3 and dup["mixed_arm_groups"] == 3
    assert dup["groups_with_excluded_member"] == 1
    assert dup["groups_with_member_without_eligible_memory"] == 1
    assert integ["memory_rows"]["crossover_withheld"] == 1
    assert integ["memory_rows"]["missing"]["no_ledger"] == {"shown": 1, "withheld": 0}
    assert integ["memory_rows"]["missing"]["not_extracted"] == {"shown": 1, "withheld": 1}
    assert integ["unrecorded_draws_lower_bound"] == {"shown": 1, "withheld": 1}  # e4 is known
    assert report["population"]["rate_excluded_events"] == {"shown": 2, "withheld": 0}
    assert report["population"]["events_without_eligible_memory"] == {"shown": 0, "withheld": 1}
    assert integ["all_assigned_events"]["events"] == {"shown": 5, "withheld": 4}
    # analysed events are those with an analysable row: e6 (no eligible memory) is not one
    assert integ["population_events"]["events"] == {"shown": 3, "withheld": 3}
    assert report["population"]["events"] == integ["population_events"]["events"]
    strata = report["strata"]
    assert strata["main"]["y1"]["totals"]["shown"]["n"] == 2  # s1
    assert strata["subagent"]["y1"]["totals"]["withheld"]["n"] == 1  # s2 (e4 excluded)
    assert strata["unknown"]["y1"]["totals"]["shown"]["n"] == 2  # s3 and the NULL stream
    assert strata["unknown"]["events"] == {"shown": 2, "withheld": 1}
    assert sum(c.n for c in counts) == 7
    assert len({c.stream_index for c in counts}) == 5  # s1, s2, s3 and one per NULL-stream event
    # a gap longer than the transcript clock is reported and changes no population
    assert integ["coverage"]["transcript_gap"]["breaches"] == 1
    assert report["population"]["retention_gap_excluded_rows"] == 0
    # halted streams are counted, not filtered: s1 holds e1 (2 rows) and e2, s3 holds
    # e5, whose row is missing (no_ledger), so it is a row but not an observed one
    assert integ["halted_streams"] == {
        "streams": 3,
        "rows": {"shown": 3, "withheld": 1},
        "observed_rows": {"shown": 2, "withheld": 1},
    }
    conc = report["derived"]["concentration"]["shown"]
    assert conc["streams_with_rows"] == 3 and conc["max_share_rows"] == pytest.approx(2 / 4)


# -- review round 1: enforcement, aliases, cleanup, replay strictness ---------------------


def test_the_preflight_connection_denies_an_arm_read_directly_or_through_a_view(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(env)
    _sql(env, "CREATE VIEW innocent AS SELECT event_key, arm AS created_at FROM assignments")
    real = st._preflight
    for sql in ("SELECT arm FROM assignments", "SELECT created_at FROM innocent"):

        def sneaky(db: sqlite3.Connection, key: bytes, sql: str = sql) -> Any:
            db.execute(sql).fetchall()
            return real(db, key)

        monkeypatch.setattr(st, "_preflight", sneaky)
        with pytest.raises(st.TrialError, match="cannot read the trial database"):
            st.preflight(env["trial"], env["feedback"])
        with pytest.raises(st.TrialError, match="cannot read the trial database"):
            st.analyze(env["trial"], env["feedback"])


def test_frozen_n_and_t_reach_the_resolver(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(env)
    _sql(env, "UPDATE trial_record SET n = 5, t = 300")
    seen: list[tuple[int, float]] = []
    real = st.resolve

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append((kwargs["n"], kwargs["t"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(st, "resolve", spy)
    report = st.analyze(env["trial"], env["feedback"])["report"]
    assert seen == [(5, 300)]
    assert report["trial"]["n"] == 5 and report["trial"]["t"] == 300


def _derived(d: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = d["report"]["derived"]
    return out


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d.update(extra=1), "exactly 'report' and 'export'"),
        (lambda d: d.update(report=[]), "not an analysis report"),
        (lambda d: d["report"].update(schema=2), "not an analysis report"),
        (lambda d: d["report"].update(schema=True), "not an analysis report"),
        (lambda d: d["report"].update(schema=1.0), "not an analysis report"),
        (lambda d: d["report"].pop("derived"), "not an analysis report"),
        (lambda d: d["report"].update(bootstrap_reps=0), "replicate count"),
        (lambda d: d["report"].update(seed=True), "seed"),
        (lambda d: d["report"].update(seed=-1), "seed"),
        (lambda d: _derived(d)["estimates"]["y1"].pop("ci"), "estimates"),
        (lambda d: _derived(d)["estimates"]["y1"].update(extra=None), "estimates"),
        (lambda d: None, None),
        (lambda d: _derived(d)["rows"].update(shown=99), "rows"),
        (
            lambda d: _derived(d)["concentration"]["shown"].update(streams_with_rows=9),
            "concentration",
        ),
        (
            lambda d: _derived(d)["estimates"]["y1"]["totals"]["shown"].update(
                success=bool(_derived(d)["estimates"]["y1"]["totals"]["shown"]["success"])
            ),
            "estimates",
        ),
        (lambda d: d["export"]["rows"][0].update(n=d["export"]["rows"][0]["n"] + 1), "reproduce"),
        (lambda d: d["export"].update(schema=True), "schema"),
        (lambda d: d["export"].update(schema=1.0), "schema"),
        (
            lambda d: [r.update(stream_index=r["stream_index"] + 1) for r in d["export"]["rows"]],
            "0..k-1",
        ),
    ],
)
def test_replay_is_strict(analysed: dict[str, Path], change: Any, message: str | None) -> None:
    doc = json.loads(analysed["analysis"].read_text())
    change(doc)
    analysed["analysis"].write_text(json.dumps(doc))
    if message is None:  # a no-op edit: the control that replay passes an untouched document
        assert st.replay(analysed["analysis"])["ok"] is True
        return
    with pytest.raises(st.TrialError, match=message):
        st.replay(analysed["analysis"])


def test_event_facts_cover_an_event_with_no_eligible_memory() -> None:
    from memtomem_stm.surfacing.trial import InjectionRecord, Ledger, LedgerEntry, event_facts

    withheld = _a("w", "withheld", "s", "c")
    elsewhere = _a("x", "shown", "s", "gone")
    ledger = Ledger(
        frozenset({"s", "other"}),
        entries=(LedgerEntry("other", 1, "gone", None, True, True, 1.0),),
        injections=(InjectionRecord("s", 2, "c", 1.0, None, "h", True, frozenset()),),
    )
    facts = {f.event_key: f for f in event_facts([withheld, elsewhere], ledger)}
    assert facts["w"].arm_violation is True and facts["w"].status == "no_ledger"
    assert facts["x"].stream_mismatch is True
    assert st.resolve([withheld, elsewhere], [], ledger, ()) == ()  # resolve skips both


def test_the_writer_check_orders_tied_starts_by_run_id(env: dict[str, Path]) -> None:
    _ready(env)
    _sql(
        env,
        "INSERT INTO coverage (run_id, started_at, ended_at, cleanup_period_days,"
        " stats_retention_days, key_fingerprint) VALUES (?, ?, ?, 30, 90, 'x')",
        [(900, FROZEN + 2 * DAY, None), (901, FROZEN + 2 * DAY, FROZEN + 2 * DAY + 5)],
    )
    assert _pre(env)["checks"]["writer"]["ok"] is True  # run 901 is the latest and finished
    _sql(env, "UPDATE coverage SET ended_at = NULL WHERE run_id = 901")
    _sql(env, "UPDATE coverage SET ended_at = ? WHERE run_id = 900", [(FROZEN + 2 * DAY + 5,)])
    assert _pre(env)["checks"]["writer"]["ok"] is False


def test_cli_analyze_prints_one_document_and_nothing_on_refusal(
    env: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--analyze", "--trial-db", str(env["trial"]), "--feedback-db", str(env["feedback"])]
    assert st.main(args) == 1
    out = capsys.readouterr()
    assert out.out == "" and "preflight failed" in out.err
    _ready(env)
    assert st.main(args) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"report", "export"}


def test_replay_rejects_duplicate_keys(analysed: dict[str, Path]) -> None:
    text = analysed["analysis"].read_text()
    assert text.count('"rows": {"shown": 1') == 1
    analysed["analysis"].write_text(
        text.replace('"rows": {"shown": 1', '"rows": {"shown": 999, "shown": 1', 1)
    )
    with pytest.raises(st.TrialError, match="cannot read the analysis"):
        st.replay(analysed["analysis"])


def test_replay_uses_the_report_seed(tmp_path: Path) -> None:
    def row(i: int, arm: str) -> StreamCounts:
        n, missing = 3 + (i * 5 + len(arm)) % 7, i % 2
        success = (i * 7 + len(arm)) % (n - missing + 1)
        # an outcome is missing for Y1 and Y2 together (``resolve`` sets both or neither)
        return StreamCounts(i, arm, n, success, missing, 0, missing)  # type: ignore[arg-type]

    rows = tuple(row(i, arm) for i in range(12) for arm in ("shown", "withheld"))
    seed = 11
    report = {"schema": 1, "seed": seed, "bootstrap_reps": 10_000, "derived": derived(rows, seed)}
    assert (
        derived(rows, seed + 1)["estimates"]["y1"]["ci"]
        != report["derived"]["estimates"]["y1"]["ci"]
    )
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"report": report, "export": export_document(rows)}))
    assert st.replay(path)["ok"] is True
    report["seed"] = seed + 1
    path.write_text(json.dumps({"report": report, "export": export_document(rows)}))
    with pytest.raises(st.TrialError, match="estimates"):
        st.replay(path)


def test_non_binary_eligibility_refuses_before_any_outcome_read(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(env)
    _assign(env, "odd", FROZEN + 30, eligible=(2,))
    out = _pre(env)
    assert _failed(out) == {"eligibility"} and out["checks"]["eligibility"]["non_binary_rows"] == 1
    log: list[Any] = []
    _watch(env, monkeypatch, log)
    with pytest.raises(st.TrialError, match="eligibility"):
        st.analyze(env["trial"], env["feedback"])
    assert set(log) <= PREFLIGHT_READABLE


def test_a_memory_row_without_its_assignment_refuses_before_any_outcome_read(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(env)
    _sql(
        env,
        "INSERT INTO assignment_memories (event_key, memory_key, eligible, snippet_grams)"
        " VALUES ('orphan-feedface', 'orphan-m0', 1, '[]')",
    )
    out = _pre(env)
    assert _failed(out) == {"eligibility"}
    assert out["checks"]["eligibility"]["rows_without_assignment"] == 1
    log: list[Any] = []
    _watch(env, monkeypatch, log)
    with pytest.raises(st.TrialError, match="eligibility"):
        st.analyze(env["trial"], env["feedback"])
    assert set(log) <= PREFLIGHT_READABLE


def test_a_value_of_the_wrong_type_refuses_without_a_traceback(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(env)
    _sql(env, "UPDATE assignments SET created_at = 'soon' WHERE event_key = 'e1'")
    log: list[Any] = []
    _watch(env, monkeypatch, log)
    for mode in ("--preflight", "--analyze"):
        rc = st.main([mode, "--trial-db", str(env["trial"]), "--feedback-db", str(env["feedback"])])
        err = capsys.readouterr().err
        assert rc == 1 and "TypeError" in err and "Traceback" not in err, mode
    assert set(log) <= PREFLIGHT_READABLE


def test_damage_past_the_preflight_refuses_with_the_class_alone(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(env)
    # a reported timestamp no calendar holds passes the preflight's range checks
    _sql(env, "UPDATE trial_record SET burnin_start = 9e12")
    assert _pre(env)["ok"] is True
    with pytest.raises(st.TrialError, match="inconsistent"):
        st.analyze(env["trial"], env["feedback"])

    def lookup(*_: Any, **__: Any) -> Any:
        raise KeyError("feedfacecafe0123")

    monkeypatch.setattr(st, "_report", lookup)
    rc = st.main(
        ["--analyze", "--trial-db", str(env["trial"]), "--feedback-db", str(env["feedback"])]
    )
    err = capsys.readouterr().err
    assert rc == 1 and "KeyError" in err and "feedface" not in err and "Traceback" not in err


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE trial_record SET target_count = 0",
        "UPDATE trial_record SET n = 0",
        "UPDATE trial_record SET t = 0",
        "UPDATE trial_record SET holdout_rate = 0.9",
        "UPDATE trial_record SET holdout_rate = 0",
        "UPDATE trial_record SET t = 0.5",
        "UPDATE trial_record SET target_count = 1.5",
        "UPDATE trial_record SET n = 'twelve'",
        "UPDATE trial_record SET holdout_rate = 'x'",
    ],
)
def test_a_record_outside_the_frozen_ranges_fails(env: dict[str, Path], damage: str) -> None:
    _ready(env)
    _sql(env, damage)
    assert "trial_record" in _failed(_pre(env))


def test_the_analysis_reads_one_snapshot(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(env["trial"])) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    _ready(env)
    real = st._preflight
    landed: list[bool] = []

    def then_write(*args: Any) -> Any:
        out = real(*args)
        # a writer commits between the preflight and the outcome reads
        _assign(env, "late", FROZEN + 30, arm="withheld")
        landed.append(True)
        return out

    monkeypatch.setattr(st, "_preflight", then_write)
    doc = st.analyze(env["trial"], env["feedback"])
    assert landed
    assert doc["report"]["derived"]["rows"] == {"shown": 1, "withheld": 1}  # "late" is not in it


def test_a_moved_burn_in_start_cannot_hide_a_retention_gap(env: dict[str, Path]) -> None:
    _ready(env)
    _sql(env, "UPDATE coverage SET stats_retention_days = 1")
    assert "retention_gap" in _failed(_pre(env))
    _sql(env, "UPDATE trial_record SET burnin_start = burnin_start + 1")
    assert "retention_gap" in _failed(_pre(env))


@pytest.mark.parametrize(
    "damage",
    [
        "INSERT INTO coverage (started_at, ended_at, cleanup_period_days, stats_retention_days,"
        " key_fingerprint) VALUES (9e12, 0, 30, 90, 'x')",
        "INSERT INTO coverage (started_at, ended_at, cleanup_period_days, stats_retention_days,"
        " key_fingerprint) VALUES ('soon', NULL, 30, 90, 'x')",
        "UPDATE coverage SET stats_retention_days = 90.5",
    ],
)
def test_a_malformed_coverage_row_fails_before_it_can_authorise(
    env: dict[str, Path], damage: str
) -> None:
    _ready(env)
    _sql(env, damage)
    out = _pre(env)
    assert "coverage" in _failed(out) and out["checks"]["follow_up"]["ok"] is None


def test_the_frozen_stoplist_reaches_the_resolver(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(env)
    grams = [hashlib.sha256(str(i).encode()).hexdigest()[:32] for i in range(3)]
    blob = b"".join(bytes.fromhex(g) for g in grams)
    _sql(
        env,
        "UPDATE trial_record SET stoplist = ?, stoplist_sha256 = ?, stoplist_size = ?",
        [(blob, hashlib.sha256(blob).hexdigest(), 3)],
    )
    seen: list[frozenset[str]] = []
    real = st.resolve

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(frozenset(args[3]))
        return real(*args, **kwargs)

    monkeypatch.setattr(st, "resolve", spy)
    report = st.analyze(env["trial"], env["feedback"])["report"]
    assert seen == [frozenset(grams)]
    assert report["seed"] == int(hashlib.sha256(blob).hexdigest()[:16], 16)

"""Estimates for the holdout trial (``surfacing/trial_analysis.py``), checked against
hand-computed values and an independent row-level bootstrap."""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics

import pytest

from memtomem_stm.surfacing.trial_analysis import (
    StreamCounts,
    aggregate,
    bootstrap,
    coverage_gaps,
    decide,
    estimates,
    export_document,
    missing_bounds,
    parse_export,
    point,
    stream_indices,
    totals,
)


def sc(
    i: int, arm: str, n: int, s1: int = 0, m1: int = 0, s2: int = 0, m2: int = 0
) -> StreamCounts:
    return StreamCounts(i, arm, n, s1, m1, s2, m2)  # type: ignore[arg-type]


# -- point estimate and bounds, by hand ---------------------------------------------------

ROWS = (
    sc(0, "shown", 4, s1=2, m1=1),  # observed 3, 2 successes
    sc(0, "withheld", 2, s1=0, m1=0),
    sc(1, "shown", 3, s1=0, m1=0),
    sc(1, "withheld", 3, s1=1, m1=1),  # observed 2, 1 success
    sc(2, "withheld", 1, s1=0, m1=1),  # missing only
)


def test_point_is_pooled_complete_case_and_signed_shown_minus_withheld() -> None:
    arms = totals(ROWS, "y1")
    assert (arms["shown"].n, arms["shown"].success, arms["shown"].missing) == (7, 2, 1)
    assert (arms["withheld"].n, arms["withheld"].success, arms["withheld"].missing) == (6, 1, 2)
    shown, withheld, delta = point(arms)
    assert shown == pytest.approx(2 / 6)
    assert withheld == pytest.approx(1 / 4)
    assert delta == pytest.approx(2 / 6 - 1 / 4)


def test_negative_contrast_keeps_its_sign() -> None:
    rows = (sc(0, "shown", 10, s1=1), sc(0, "withheld", 10, s1=5))
    assert point(totals(rows, "y1"))[2] == pytest.approx(0.1 - 0.5)


def test_bounds_fill_missing_against_and_for_the_contrast() -> None:
    lo, hi = missing_bounds(totals(ROWS, "y1"))  # type: ignore[misc]
    assert lo == pytest.approx(2 / 7 - (1 + 2) / 6)
    assert hi == pytest.approx((2 + 1) / 7 - 1 / 6)


def test_an_arm_with_rows_but_nothing_observed_has_bounds_and_no_rate() -> None:
    rows = (sc(0, "shown", 3, s1=1), sc(0, "withheld", 2, m1=2))
    arms = totals(rows, "y1")
    assert point(arms) == (pytest.approx(1 / 3), None, None)
    assert missing_bounds(arms) == (pytest.approx(1 / 3 - 1.0), pytest.approx(1 / 3 - 0.0))


def test_an_empty_arm_has_no_bounds() -> None:
    assert missing_bounds(totals((sc(0, "shown", 3, s1=1),), "y1")) is None


# -- bootstrap, against an independent row-level implementation ---------------------------


def _type7(values: list[float], p: float) -> float:
    x = sorted(values)
    h = (len(x) - 1) * p
    lo = math.floor(h)
    hi = min(lo + 1, len(x) - 1)
    return x[lo] + (h - lo) * (x[hi] - x[lo])


def _reference(rows: tuple[StreamCounts, ...], seed: int, reps: int, metric: str) -> tuple:
    """Expand to one record per outcome, resample whole streams, recompute from records."""
    streams: dict[int, list[tuple[str, bool | None]]] = {}
    for r in rows:
        succ = r.y1_success if metric == "y1" else r.y2_success
        miss = r.y1_missing if metric == "y1" else r.y2_missing
        recs = [True] * succ + [None] * miss + [False] * (r.n - succ - miss)
        streams.setdefault(r.stream_index, []).extend((r.arm, v) for v in recs)
    order = [streams[i] for i in sorted(streams)]
    rng = random.Random(seed)
    values: list[float] = []
    invalid = 0
    for _ in range(reps):
        picked = [order[rng.randrange(len(order))] for _ in range(len(order))]
        obs = {"shown": [0, 0], "withheld": [0, 0]}
        for stream in picked:
            for arm, v in stream:
                if v is not None:
                    obs[arm][0] += 1
                    obs[arm][1] += int(v)
        if obs["shown"][0] == 0 or obs["withheld"][0] == 0:
            invalid += 1
            continue
        values.append(obs["shown"][1] / obs["shown"][0] - obs["withheld"][1] / obs["withheld"][0])
    ci = None if len(values) < 2 else (_type7(values, 0.025), _type7(values, 0.975))
    return len(values), invalid, ci


BOOT_ROWS = (
    sc(0, "shown", 5, s1=2, m1=1, s2=1),
    sc(0, "withheld", 2, s1=1, s2=0, m2=1),
    sc(1, "shown", 1, s1=0),
    sc(2, "withheld", 6, s1=1, m1=2, s2=3),
    sc(3, "shown", 9, s1=4, m1=0, s2=2, m2=4),
    sc(3, "withheld", 3, s1=0, m1=3),
    sc(4, "withheld", 1, m1=1, m2=1),
)


@pytest.mark.parametrize("metric", ["y1", "y2"])
def test_bootstrap_matches_the_row_level_reference(metric: str) -> None:
    got = bootstrap(BOOT_ROWS, seed=12345, reps=400)[metric]  # type: ignore[index]
    valid, invalid, ci = _reference(BOOT_ROWS, 12345, 400, metric)
    assert (got.valid, got.invalid) == (valid, invalid)
    assert got.valid + got.invalid == 400
    assert invalid > 0  # the fixture draws some streams with one arm unobserved
    assert got.ci is not None and ci is not None
    assert got.ci[0] == pytest.approx(ci[0], abs=1e-12)
    assert got.ci[1] == pytest.approx(ci[1], abs=1e-12)


def test_zero_successes_is_a_valid_replicate() -> None:
    rows = (sc(0, "shown", 4), sc(0, "withheld", 4), sc(1, "shown", 2), sc(1, "withheld", 2))
    out = bootstrap(rows, seed=1, reps=50)["y1"]
    assert (out.valid, out.invalid, out.ci) == (50, 0, (0.0, 0.0))


def test_an_unobserved_arm_makes_every_replicate_invalid() -> None:
    rows = (sc(0, "shown", 4, s1=1), sc(0, "withheld", 4, m1=4))
    out = bootstrap(rows, seed=1, reps=30)["y1"]
    assert (out.valid, out.invalid, out.ci) == (0, 30, None)


def test_no_streams_no_interval() -> None:
    out = bootstrap((), seed=1, reps=30)
    assert out["y1"].ci is None and out["y1"].valid == 0 and out["y1"].invalid == 0


def test_same_seed_same_interval_different_seed_differs() -> None:
    a = bootstrap(BOOT_ROWS, seed=7, reps=300)["y1"].ci
    assert a == bootstrap(BOOT_ROWS, seed=7, reps=300)["y1"].ci
    assert a != bootstrap(BOOT_ROWS, seed=8, reps=300)["y1"].ci


def _planted(shown_rate_pct: int, withheld_rate_pct: int, streams: int = 200) -> tuple:
    """Streams of 25 shown and 25 withheld rows, successes spread so the totals are exact."""
    rows = []
    shown_total = shown_rate_pct * streams * 25 // 100
    withheld_total = withheld_rate_pct * streams * 25 // 100
    for i in range(streams):
        s = shown_total // streams + (1 if i < shown_total % streams else 0)
        w = withheld_total // streams + (1 if i < withheld_total % streams else 0)
        rows += [sc(i, "shown", 25, s1=s), sc(i, "withheld", 25, s1=w)]
    return tuple(rows)


def test_a_planted_three_point_effect_lies_inside_the_interval() -> None:
    rows = _planted(4, 1)
    est = estimates(rows, seed=99, reps=2000)
    assert est["y1"]["delta"] == pytest.approx(0.03)
    lo, hi = est["y1"]["ci"]
    assert lo < 0.03 < hi
    assert est["decision"] == {"rule": "y1_ci_excludes_zero", "result": "effect", "sign": 1}


def test_no_effect_data_closes_the_path() -> None:
    rows = _planted(2, 2)
    est = estimates(rows, seed=99, reps=2000)
    lo, hi = est["y1"]["ci"]
    assert lo <= 0 <= hi
    assert est["decision"]["result"] == "path_closed"


def test_y1_alone_decides_even_when_y2_disagrees() -> None:
    rows = tuple(
        sc(i, arm, 25, s1=0, s2=(5 if arm == "shown" else 0))
        for i in range(50)
        for arm in ("shown", "withheld")
    )
    est = estimates(rows, seed=3, reps=500)
    assert est["y2"]["ci"][0] > 0
    assert est["decision"]["result"] == "path_closed"


# -- decision -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ci", "expected"),
    [
        ((0.001, 0.02), ("effect", 1)),
        ((-0.02, -1e-9), ("effect", -1)),
        ((0.0, 0.02), ("path_closed", None)),  # the bound is unrounded; exactly 0 is covered
        ((-0.01, 0.0), ("path_closed", None)),
        (None, ("undefined", None)),
    ],
)
def test_decision_on_the_unrounded_interval(ci: tuple | None, expected: tuple) -> None:
    assert decide(ci) == expected


# -- stream numbering, aggregation and the export -----------------------------------------


def test_stream_order_is_by_sha256_and_ignores_input_order() -> None:
    ids = [f"stream:{c}" for c in "abcdef"] + [f"event:{c}" for c in "uvwxyz"]
    expected = sorted(ids, key=lambda c: hashlib.sha256(c.encode()).hexdigest())
    numbered = stream_indices(ids)
    assert sorted(numbered, key=numbered.__getitem__) == expected
    assert sorted(numbered.values()) == list(range(len(ids)))
    assert stream_indices(reversed(ids)) == stream_indices(ids)
    positions = sorted(stream_indices(ids)[c] for c in ids if c.startswith("event:"))
    assert positions != list(range(positions[0], positions[0] + 6))  # not one contiguous block


def test_aggregate_counts_success_missing_and_failure() -> None:
    idx = {"stream:a": 0, "event:b": 1}
    out = aggregate(
        [
            ("stream:a", "shown", True, None),
            ("stream:a", "shown", False, True),
            ("stream:a", "shown", None, False),
            ("event:b", "withheld", True, True),
        ],
        idx,
    )
    assert out == (sc(0, "shown", 3, s1=1, m1=1, s2=1, m2=1), sc(1, "withheld", 1, s1=1, s2=1))


def test_export_round_trips_and_reproduces_the_estimates() -> None:
    doc = json.loads(json.dumps(export_document(BOOT_ROWS)))
    assert set(doc) == {"schema", "rows"}
    assert {k for row in doc["rows"] for k in row} == {
        "stream_index",
        "arm",
        "n",
        "y1_success",
        "y1_missing",
        "y2_success",
        "y2_missing",
    }
    rows = parse_export(doc)
    assert estimates(rows, seed=5, reps=300) == estimates(BOOT_ROWS, seed=5, reps=300)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(extra=1), "exactly"),
        (lambda d: d["rows"][0].update(date="2026-12-01"), "export fields"),
        (lambda d: d["rows"][0].update(n=True), "non-negative integers"),
        (lambda d: d["rows"][0].update(n=-1), "non-negative integers"),
        (lambda d: d["rows"][0].update(arm="control"), "unknown arm"),
        (lambda d: d["rows"].append(dict(d["rows"][0])), "duplicate"),
        (lambda d: d["rows"][0].update(y1_success=99), "inconsistent"),
        (
            lambda d: d["rows"][0].update(
                n=0, y1_success=0, y1_missing=0, y2_success=0, y2_missing=0
            ),
            "n 0",
        ),
        (lambda d: d.update(schema=2), "schema"),
    ],
)
def test_parse_export_rejects(mutate, message: str) -> None:  # type: ignore[no-untyped-def]
    doc = json.loads(json.dumps(export_document(BOOT_ROWS)))
    mutate(doc)
    with pytest.raises(ValueError, match=message):
        parse_export(doc)


# -- coverage gaps ------------------------------------------------------------------------

DAY = 86400.0


def test_gap_is_measured_from_the_latest_end_reached() -> None:
    runs = [
        (1, 0.0, 10 * DAY, 90),  # a long run covering the next two
        (2, 1 * DAY, 1 * DAY + 60, 90),
        (3, 2 * DAY, 2 * DAY + 60, 90),
        (4, 12 * DAY, 12 * DAY + 60, 90),
    ]
    g = coverage_gaps(runs, since=0.0)
    assert g.max_gap_seconds == pytest.approx(2 * DAY)
    assert (g.threshold_seconds, g.breaches) == (90 * DAY, 0)


def test_runs_before_since_and_unfinished_runs_are_not_counted() -> None:
    runs = [
        (1, -100 * DAY, -99 * DAY, 90),
        (2, 0.0, 1.0, 90),
        (3, 5.0, None, 90),
        (4, 10.0, 11.0, 90),
    ]
    g = coverage_gaps(runs, since=0.0)
    assert g.max_gap_seconds == pytest.approx(9.0)


def test_threshold_is_the_smallest_positive_retention_and_unrounded() -> None:
    runs = [
        (1, 0.0, 1.0, 0),
        (2, 1.0 + 7 * DAY, 2 + 7 * DAY, 7),
        (3, 3 + 14 * DAY, 4 + 14 * DAY, 90),
    ]
    g = coverage_gaps(runs, since=0.0)
    assert g.threshold_seconds == 7 * DAY
    assert g.breaches == 1  # 7 days + 1 s > 7 days; the first gap is exactly 7 days
    assert (
        coverage_gaps([(1, 0.0, 1.0, 0), (2, 1 + 100 * DAY, 2 + 100 * DAY, -1)], 0.0).breaches == 0
    )


def test_ties_on_start_are_ordered_by_run_id() -> None:
    runs = [(2, 0.0, 5.0, 90), (1, 0.0, 1.0, 90), (3, 8.0, 9.0, 90)]
    assert coverage_gaps(runs, since=0.0).max_gap_seconds == pytest.approx(3.0)


def _fine(i: int, arm: str, n: int) -> StreamCounts:
    missing = i % 3 if n > 3 else 0
    return sc(i, arm, n, s1=(i * 7 + len(arm)) % (n - missing + 1), m1=missing)


FINE_ROWS = tuple(
    _fine(i, arm, n)
    for i in range(30)
    for arm, n in (("shown", 5 + i % 7), ("withheld", 3 + (i * 5) % 11))
)


def test_bootstrap_quantiles_are_type_7_on_a_fine_grained_sample() -> None:
    valid, invalid, ci = _reference(FINE_ROWS, 2024, 400, "y1")
    got = bootstrap(FINE_ROWS, seed=2024, reps=400)["y1"]
    assert (got.valid, got.invalid) == (valid, invalid)
    assert got.ci == pytest.approx(ci, abs=1e-12)
    # the sample separates the definitions, so a different quantile method would fail
    values = sorted(set(_values(FINE_ROWS, 2024, 400)))
    assert len(values) > 300
    exclusive = statistics.quantiles(_values(FINE_ROWS, 2024, 400), n=40, method="exclusive")
    assert exclusive[0] != pytest.approx(ci[0], abs=1e-12)


def _values(rows: tuple[StreamCounts, ...], seed: int, reps: int) -> list[float]:
    order: dict[int, list[StreamCounts]] = {}
    for r in rows:
        order.setdefault(r.stream_index, []).append(r)
    streams = [order[i] for i in sorted(order)]
    rng = random.Random(seed)
    out = []
    for _ in range(reps):
        picked = [streams[rng.randrange(len(streams))] for _ in range(len(streams))]
        acc = {"shown": [0, 0], "withheld": [0, 0]}
        for stream in picked:
            for r in stream:
                acc[r.arm][0] += r.n - r.y1_missing
                acc[r.arm][1] += r.y1_success
        if acc["shown"][0] and acc["withheld"][0]:
            out.append(acc["shown"][1] / acc["shown"][0] - acc["withheld"][1] / acc["withheld"][0])
    return out


def test_a_nonzero_contrast_whose_interval_straddles_zero_closes_the_path() -> None:
    # shown 5 % and withheld 3 % over few, uneven streams: the point estimate is
    # positive but resampling streams moves it across zero
    rows = (
        sc(0, "shown", 40, s1=4),
        sc(0, "withheld", 10, s1=0),
        sc(1, "shown", 20, s1=0),
        sc(1, "withheld", 30, s1=2),
        sc(2, "shown", 40, s1=1),
        sc(2, "withheld", 60, s1=1),
    )
    est = estimates(rows, seed=4, reps=2000)
    assert est["y1"]["delta"] > 0
    lo, hi = est["y1"]["ci"]
    assert lo < 0 < hi
    assert est["decision"] == {"rule": "y1_ci_excludes_zero", "result": "path_closed", "sign": None}

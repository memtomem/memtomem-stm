"""Estimates for the surfacing holdout trial, from per-stream counts.

:func:`memtomem_stm.surfacing.trial.resolve` gives one outcome row per eligible
surfaced memory. The analysis groups those rows by the transcript (*stream*)
their event names, because rows from one session are not independent, and
reduces each stream to counts per arm. Everything here works from those counts
alone — the point estimates, the worst/best-case bounds for missing outcomes,
and the stream bootstrap — so the export, which is exactly those counts, plus
the report's seed reproduces every overall number after the trial database is
deleted.

Pure functions, no I/O. The rules, fixed before any outcome was read:

- **Estimate**: per arm, successes over rows with an observed outcome; the
  contrast is ``p_shown - p_withheld``. An arm with no observed row has no rate,
  and the contrast is undefined.
- **Bounds**: fill missing outcomes with 0 or 1 in the direction that lowers or
  raises the contrast; undefined when an arm has no row at all.
- **Bootstrap**: each replicate draws as many streams as there are, with
  replacement, both arms of a stream together, from ``random.Random(seed)``. A
  replicate whose contrast is undefined is counted, not redrawn; zero successes
  is a valid replicate. The interval is the 2.5 % and 97.5 % type-7 quantiles
  of the valid replicates.
"""

from __future__ import annotations

import hashlib
import random
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from memtomem_stm.surfacing.trial import Arm

Metric = Literal["y1", "y2"]
METRICS: tuple[Metric, ...] = ("y1", "y2")
ARMS: tuple[Arm, ...] = ("shown", "withheld")
BOOTSTRAP_REPS = 10_000
EXPORT_SCHEMA = 1
_EXPORT_FIELDS = frozenset(
    {"stream_index", "arm", "n", "y1_success", "y1_missing", "y2_success", "y2_missing"}
)

Decision = Literal["effect", "path_closed", "undefined"]


@dataclass(frozen=True)
class StreamCounts:
    """One stream's outcome counts in one arm: an export row."""

    stream_index: int
    arm: Arm
    n: int
    y1_success: int
    y1_missing: int
    y2_success: int
    y2_missing: int

    def success(self, metric: Metric) -> int:
        return self.y1_success if metric == "y1" else self.y2_success

    def missing(self, metric: Metric) -> int:
        return self.y1_missing if metric == "y1" else self.y2_missing


@dataclass(frozen=True)
class ArmTotal:
    n: int
    success: int
    missing: int

    @property
    def observed(self) -> int:
        return self.n - self.missing


def stream_indices(cluster_ids: Iterable[str]) -> dict[str, int]:
    """Number clusters 0.. by the SHA-256 of their identifier (ties by the identifier).

    Deterministic, so a rerun numbers the same streams the same way, and
    independent of arm and outcome; stream and per-event identifiers interleave
    rather than forming separate ranges.
    """
    ids = sorted(set(cluster_ids), key=lambda c: (hashlib.sha256(c.encode()).hexdigest(), c))
    return {cluster: i for i, cluster in enumerate(ids)}


def aggregate(
    rows: Iterable[tuple[str, Arm, bool | None, bool | None]],
    indices: Mapping[str, int],
) -> tuple[StreamCounts, ...]:
    """Reduce ``(cluster id, arm, y1, y2)`` rows to counts per (stream index, arm).

    ``None`` is a missing outcome. Sorted by (stream index, arm); no row has n 0.
    """
    acc: dict[tuple[int, Arm], list[int]] = {}
    for cluster, arm, y1, y2 in rows:
        c = acc.setdefault((indices[cluster], arm), [0, 0, 0, 0, 0])
        c[0] += 1
        if y1 is None:
            c[2] += 1
        elif y1:
            c[1] += 1
        if y2 is None:
            c[4] += 1
        elif y2:
            c[3] += 1
    return tuple(
        StreamCounts(index, arm, *acc[(index, arm)])
        for index, arm in sorted(acc, key=lambda k: (k[0], ARMS.index(k[1])))
    )


def totals(rows: Iterable[StreamCounts], metric: Metric) -> dict[Arm, ArmTotal]:
    out = {arm: [0, 0, 0] for arm in ARMS}
    for row in rows:
        t = out[row.arm]
        t[0] += row.n
        t[1] += row.success(metric)
        t[2] += row.missing(metric)
    return {arm: ArmTotal(*out[arm]) for arm in ARMS}


def _rate(total: ArmTotal) -> float | None:
    return None if total.observed == 0 else total.success / total.observed


def point(arms: Mapping[Arm, ArmTotal]) -> tuple[float | None, float | None, float | None]:
    """``(p_shown, p_withheld, p_shown - p_withheld)``; None where undefined."""
    shown, withheld = _rate(arms["shown"]), _rate(arms["withheld"])
    delta = None if shown is None or withheld is None else shown - withheld
    return shown, withheld, delta


def missing_bounds(arms: Mapping[Arm, ArmTotal]) -> tuple[float, float] | None:
    """Worst- and best-case contrast with every missing outcome filled.

    Lower: missing shown rows fail, missing withheld rows succeed; upper: the
    reverse. Both use every row as the denominator, so they exist whenever
    each arm has a row, even one with no observed outcome.
    """
    s, w = arms["shown"], arms["withheld"]
    if s.n == 0 or w.n == 0:
        return None
    lower = s.success / s.n - (w.success + w.missing) / w.n
    upper = (s.success + s.missing) / s.n - w.success / w.n
    return lower, upper


@dataclass(frozen=True)
class BootstrapResult:
    valid: int
    invalid: int
    ci: tuple[float, float] | None


_COLUMNS = 10  # per arm: n, y1 success, y1 missing, y2 success, y2 missing


def _vectors(rows: Sequence[StreamCounts]) -> list[list[int]]:
    by_stream: dict[int, list[int]] = {}
    for row in rows:
        v = by_stream.setdefault(row.stream_index, [0] * _COLUMNS)
        base = 0 if row.arm == "shown" else 5
        for j, value in enumerate(
            (row.n, row.y1_success, row.y1_missing, row.y2_success, row.y2_missing)
        ):
            v[base + j] += value
    return [by_stream[i] for i in sorted(by_stream)]


def _delta(acc: Sequence[int], metric: Metric) -> float | None:
    off = 1 if metric == "y1" else 3
    shown_obs = acc[0] - acc[off + 1]
    withheld_obs = acc[5] - acc[5 + off + 1]
    if shown_obs == 0 or withheld_obs == 0:
        return None
    return acc[off] / shown_obs - acc[5 + off] / withheld_obs


def _interval(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 2:
        return None
    cuts = statistics.quantiles(values, n=40, method="inclusive")
    return cuts[0], cuts[-1]


def bootstrap(
    rows: Sequence[StreamCounts], seed: int, reps: int = BOOTSTRAP_REPS
) -> dict[Metric, BootstrapResult]:
    """Stream bootstrap of the contrast for both metrics, from one draw sequence.

    Replicate b draws ``k`` streams with ``rng.randrange(k)``, ``k`` the number
    of streams, and adds their counts with multiplicity; Y1 and Y2 use the same
    draw. ``reps`` counts attempted replicates.
    """
    vectors = _vectors(rows)
    k = len(vectors)
    values: dict[Metric, list[float]] = {m: [] for m in METRICS}
    invalid: dict[Metric, int] = {m: 0 for m in METRICS}
    if k:
        rng = random.Random(seed)
        columns = [[v[j] for v in vectors] for j in range(_COLUMNS)]
        for _ in range(reps):
            draw = [rng.randrange(k) for _ in range(k)]
            acc = [sum(col[i] for i in draw) for col in columns]
            for metric in METRICS:
                delta = _delta(acc, metric)
                if delta is None:
                    invalid[metric] += 1
                else:
                    values[metric].append(delta)
    return {m: BootstrapResult(len(values[m]), invalid[m], _interval(values[m])) for m in METRICS}


def _as_list(pair: tuple[float, float] | None) -> list[float] | None:
    return None if pair is None else [pair[0], pair[1]]


def decide(ci: tuple[float, float] | None) -> tuple[Decision, int | None]:
    """The pre-registered rule on the unrounded Y1 interval: excludes 0, or not."""
    if ci is None:
        return "undefined", None
    lo, hi = ci
    if lo > 0:
        return "effect", 1
    if hi < 0:
        return "effect", -1
    return "path_closed", None


def estimates(rows: Sequence[StreamCounts], seed: int, reps: int = BOOTSTRAP_REPS) -> dict:
    """Everything the export reproduces: totals, rates, contrast, bounds, interval, decision."""
    boot = bootstrap(rows, seed, reps)
    out: dict = {}
    for metric in METRICS:
        arms = totals(rows, metric)
        shown, withheld, delta = point(arms)
        bounds = missing_bounds(arms)
        out[metric] = {
            "totals": {
                arm: {"n": t.n, "success": t.success, "missing": t.missing}
                for arm, t in arms.items()
            },
            "p_shown": shown,
            "p_withheld": withheld,
            "delta": delta,
            "bounds": _as_list(bounds),
            "valid_reps": boot[metric].valid,
            "invalid_reps": boot[metric].invalid,
            "ci": _as_list(boot[metric].ci),
        }
    decision, sign = decide(boot["y1"].ci)
    out["decision"] = {"rule": "y1_ci_excludes_zero", "result": decision, "sign": sign}
    return out


def concentration(rows: Sequence[StreamCounts]) -> dict:
    """Per arm: how many streams carry rows and observed Y1, and the largest stream's share."""

    def share(values: list[int]) -> float | None:
        total = sum(values)
        return None if total == 0 else max(values) / total

    out: dict = {}
    for arm in ARMS:
        arm_rows = [r for r in rows if r.arm == arm]
        observed = [r.n - r.y1_missing for r in arm_rows]
        out[arm] = {
            "streams_with_rows": sum(1 for r in arm_rows if r.n > 0),
            "streams_with_observed_y1": sum(1 for v in observed if v > 0),
            "max_share_rows": share([r.n for r in arm_rows]),
            "max_share_observed_y1": share(observed),
        }
    return out


def derived(rows: Sequence[StreamCounts], seed: int, reps: int = BOOTSTRAP_REPS) -> dict:
    """Every number the export determines, as one block a replay must reproduce exactly."""
    return {
        "streams": len({r.stream_index for r in rows}),
        "rows": {arm: sum(r.n for r in rows if r.arm == arm) for arm in ARMS},
        "estimates": estimates(rows, seed, reps),
        "concentration": concentration(rows),
    }


def descriptive(rows: Sequence[StreamCounts]) -> dict:
    """Rates, contrast and bounds without an interval (strata)."""
    out: dict = {}
    for metric in METRICS:
        arms = totals(rows, metric)
        shown, withheld, delta = point(arms)
        bounds = missing_bounds(arms)
        out[metric] = {
            "totals": {
                arm: {"n": t.n, "success": t.success, "missing": t.missing}
                for arm, t in arms.items()
            },
            "p_shown": shown,
            "p_withheld": withheld,
            "delta": delta,
            "bounds": _as_list(bounds),
        }
    return out


def export_document(rows: Sequence[StreamCounts]) -> dict:
    return {
        "schema": EXPORT_SCHEMA,
        "rows": [
            {
                "stream_index": r.stream_index,
                "arm": r.arm,
                "n": r.n,
                "y1_success": r.y1_success,
                "y1_missing": r.y1_missing,
                "y2_success": r.y2_success,
                "y2_missing": r.y2_missing,
            }
            for r in rows
        ],
    }


def parse_export(doc: object) -> tuple[StreamCounts, ...]:
    """Validate an export document and return its rows; ``ValueError`` names the rule broken."""
    if not isinstance(doc, dict) or set(doc) != {"schema", "rows"}:
        raise ValueError("export must be an object with exactly 'schema' and 'rows'")
    if type(doc["schema"]) is not int or doc["schema"] != EXPORT_SCHEMA:
        raise ValueError("unknown export schema")
    if not isinstance(doc["rows"], list):
        raise ValueError("'rows' must be a list")
    seen: set[tuple[int, str]] = set()
    out: list[StreamCounts] = []
    for item in doc["rows"]:
        if not isinstance(item, dict) or set(item) != _EXPORT_FIELDS:
            raise ValueError("every row must have exactly the export fields")
        if item["arm"] not in ARMS:
            raise ValueError("unknown arm")
        ints = [item[f] for f in sorted(_EXPORT_FIELDS - {"arm"})]
        if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in ints):
            raise ValueError("counts and indices must be non-negative integers")
        key = (item["stream_index"], item["arm"])
        if key in seen:
            raise ValueError("duplicate (stream_index, arm)")
        seen.add(key)
        row = StreamCounts(
            item["stream_index"],
            item["arm"],
            item["n"],
            item["y1_success"],
            item["y1_missing"],
            item["y2_success"],
            item["y2_missing"],
        )
        for metric in METRICS:
            if row.missing(metric) > row.n or row.success(metric) > row.n - row.missing(metric):
                raise ValueError("a row's counts are inconsistent")
        if row.n == 0:
            raise ValueError("a row has n 0")
        out.append(row)
    indices = {r.stream_index for r in out}
    if indices != set(range(len(indices))):
        raise ValueError("stream indices must run 0..k-1 without gaps")
    return tuple(sorted(out, key=lambda r: (r.stream_index, ARMS.index(r.arm))))


@dataclass(frozen=True)
class GapCheck:
    max_gap_seconds: float | None
    threshold_seconds: float | None
    breaches: int


def coverage_gaps(runs: Iterable[tuple[int, float, float | None, int]], since: float) -> GapCheck:
    """Gaps between completed extractor runs that started at or after ``since``.

    ``runs`` are ``(run_id, started_at, ended_at, retention_days)``. Runs are
    ordered by ``(started_at, run_id)``; a gap is a run's start minus the latest
    end any earlier run reached, so a run that an overlapping one still covers
    is no gap. The threshold is the smallest positive retention those runs
    recorded, in seconds (0 or less disables pruning, so it sets no limit);
    unrounded throughout.
    """
    done = sorted(
        (r for r in runs if r[2] is not None and r[1] >= since), key=lambda r: (r[1], r[0])
    )
    gaps: list[float] = []
    reach: float | None = None
    for prev, nxt in zip(done, done[1:]):
        assert prev[2] is not None
        reach = prev[2] if reach is None else max(reach, prev[2])
        gaps.append(max(0.0, nxt[1] - reach))
    positive = [r[3] for r in done if r[3] > 0]
    threshold = min(positive) * 86400.0 if positive else None
    breaches = 0 if threshold is None else sum(1 for g in gaps if g > threshold)
    return GapCheck(max(gaps, default=None), threshold, breaches)

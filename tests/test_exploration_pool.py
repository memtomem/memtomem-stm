"""Tests for the #470 exploration-pool safety predicate.

The confinement claim is checked against an oracle written independently of
the implementation, over every value of each gating fact and every pair of
facts, with rows built by the real sanitizer from upstream-shaped dicts. The
producer-path tests pin the precondition hazards the module docstring names,
so wiring the pool to live traffic cannot pass them silently.
"""

from __future__ import annotations

import itertools
import math
from typing import Any

import pytest

from memtomem_stm.proxy.exploration_pool import (
    EXCLUSION_REASONS,
    REASON_DENY_ADJACENT,
    REASON_DRIFT,
    REASON_HIGH_RISK,
    REASON_MAYBE_DESTRUCTIVE,
    REASON_NO_GRAPH_FACTS,
    REASON_NOT_ALLOWED,
    REASON_REVIEW_DEMOTED,
    REASON_UNBACKED_EDGES,
    ExplorationPoolDecision,
    exploration_pool,
)
from memtomem_stm.proxy.manager import ProxyToolInfo
from memtomem_stm.proxy.tool_eligibility import parse_graph_features, sanitize_graph_facts_row
from memtomem_stm.proxy.tool_relevance import (
    PENALTY_SOURCE_BOTH,
    PENALTY_SOURCE_GRAPH,
    PENALTY_SOURCE_NONE,
    PENALTY_SOURCE_REVIEW,
    ToolRelevanceRanker,
)

CEILING = 0.3

# An upstream rank_features row the predicate must admit. Every field below is
# varied away from this baseline by the confinement tests.
_CLEAN_UPSTREAM: dict[str, Any] = {
    "found": True,
    "verdict": "ALLOW",
    "permitted": True,
    "deny_paths": [],
    "classification": None,
    "is_drifted": False,
    "is_unmapped": False,
    "ambiguous": False,
    "has_unbacked_edges": False,
    "read_only_hint": None,
    "destructive_hint": False,
    "idempotent_hint": None,
    "open_world_hint": None,
    "risk_score": 0.0,
}

_FLAG = (None, False, True)
_ABOVE = math.nextafter(CEILING, 1.0)

# Upstream-side values per field. ``deny_paths`` uses the sentinel ``"absent"``
# for "key not sent"; the sanitizer then records ``deny_path_count: None``.
_VALUES: dict[str, tuple[Any, ...]] = {
    "found": _FLAG,
    "verdict": ("ALLOW", "DENY", "NOT_GRANTED", "brand-new-verdict", None),
    "permitted": _FLAG,
    "deny_paths": ("absent", [], [{"path": "x"}]),
    "classification": (None, "violation", "authorized_but_governed", "brand-new-class"),
    "is_drifted": _FLAG,
    "is_unmapped": _FLAG,
    "ambiguous": _FLAG,
    "has_unbacked_edges": _FLAG,
    "read_only_hint": _FLAG,
    "destructive_hint": _FLAG,
    "open_world_hint": _FLAG,
    "idempotent_hint": _FLAG,
    "risk_score": (None, -0.1, 0.0, CEILING, _ABOVE, 1.0, math.nan, math.inf),
    "risk_penalty_source": (
        PENALTY_SOURCE_NONE,
        PENALTY_SOURCE_GRAPH,
        PENALTY_SOURCE_REVIEW,
        PENALTY_SOURCE_BOTH,
        None,
        "brand-new-source",
    ),
}


def _upstream(**overrides: Any) -> dict[str, Any]:
    row = dict(_CLEAN_UPSTREAM)
    for key, value in overrides.items():
        if key == "deny_paths" and value == "absent":
            row.pop("deny_paths")
        else:
            row[key] = value
    return row


def _ranked_row(
    name: str, facts: dict[str, Any] | None, source: str = PENALTY_SOURCE_NONE
) -> dict[str, Any]:
    return {
        "tool": name,
        "rank": 1,
        "relevance_score": 1.0,
        "risk_penalty": 0.0,
        "risk_penalty_source": source,
        "final_score": 1.0,
        "graph_facts": facts,
    }


def _case(overrides: dict[str, Any]) -> dict[str, Any]:
    source = overrides.get("risk_penalty_source", PENALTY_SOURCE_NONE)
    upstream = _upstream(**{k: v for k, v in overrides.items() if k != "risk_penalty_source"})
    return _ranked_row("srv__tool", sanitize_graph_facts_row(upstream), source)


def _oracle(overrides: dict[str, Any]) -> bool:
    """Admission decided from the UPSTREAM values, not the sanitized row."""
    v = {**_CLEAN_UPSTREAM, "risk_penalty_source": PENALTY_SOURCE_NONE, **overrides}
    score = v["risk_score"]
    return (
        v["found"] is True
        and v["verdict"] == "ALLOW"
        and v["permitted"] is True
        and v["deny_paths"] == []
        and v["classification"] is None
        and v["is_drifted"] is False
        and v["is_unmapped"] is False
        and v["ambiguous"] is False
        and score is not None
        and math.isfinite(score)
        and 0.0 <= score <= CEILING
        and v["risk_penalty_source"] in (PENALTY_SOURCE_NONE, PENALTY_SOURCE_GRAPH)
        and v["has_unbacked_edges"] is False
        and (v["read_only_hint"], v["destructive_hint"]) in _SAFE_HINT_PAIRS
    )


# (read_only_hint, destructive_hint) pairs that declare a non-destructive tool,
# written out rather than derived: read-only without a contradicting
# destructive claim, or explicitly non-destructive.
_SAFE_HINT_PAIRS = {(True, None), (True, False), (None, False), (False, False)}


def _single_and_pairwise() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = [{}]
    for field, values in _VALUES.items():
        cases.extend({field: value} for value in values)
    for (f1, vs1), (f2, vs2) in itertools.combinations(_VALUES.items(), 2):
        cases.extend({f1: a, f2: b} for a, b in itertools.product(vs1, vs2))
    return cases


def _assert_partition(rows: list[Any], decision: ExplorationPoolDecision) -> None:
    """Every input index accounted for exactly once, with multiplicity."""
    accounted: list[int] = list(decision.malformed_rows)
    for name in [*decision.pool, *decision.exclusions]:
        matches = [
            i for i, row in enumerate(rows) if isinstance(row, dict) and row.get("tool") == name
        ]
        assert len(matches) == 1, f"{name!r} must name exactly one input row, got {matches}"
        accounted.extend(matches)
    assert sorted(accounted) == list(range(len(rows)))
    assert set(decision.exclusions.values()) <= set(EXCLUSION_REASONS)


# ── confinement ────────────────────────────────────────────────────────────


def test_confinement_matches_oracle_for_every_value_and_every_pair() -> None:
    cases = _single_and_pairwise()
    assert len(cases) > 1000  # the enumeration itself ran
    admitted = 0
    for overrides in cases:
        row = _case(overrides)
        decision = exploration_pool([row], max_risk_score=CEILING)
        _assert_partition([row], decision)
        expected = _oracle(overrides)
        assert (decision.pool == ("srv__tool",)) is expected, overrides
        admitted += expected
    # Both directions are exercised: some cases admit, most exclude.
    assert 0 < admitted < len(cases)


def test_every_hint_combination() -> None:
    for read_only, destructive in itertools.product(_FLAG, _FLAG):
        row = _case({"read_only_hint": read_only, "destructive_hint": destructive})
        decision = exploration_pool([row], max_risk_score=CEILING)
        expected = (read_only, destructive) in _SAFE_HINT_PAIRS
        assert (decision.pool == ("srv__tool",)) is expected, (read_only, destructive)
        if not expected:
            assert decision.exclusions == {"srv__tool": REASON_MAYBE_DESTRUCTIVE}


def test_ceiling_is_inclusive() -> None:
    at = exploration_pool([_case({"risk_score": CEILING})], max_risk_score=CEILING)
    above = exploration_pool([_case({"risk_score": _ABOVE})], max_risk_score=CEILING)
    assert at.pool == ("srv__tool",)
    assert above.exclusions == {"srv__tool": REASON_HIGH_RISK}


# ── exact reasons ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"found": False}, REASON_NOT_ALLOWED),
        ({"verdict": "NOT_GRANTED"}, REASON_NOT_ALLOWED),
        ({"permitted": None}, REASON_NOT_ALLOWED),
        ({"deny_paths": [{"path": "x"}]}, REASON_DENY_ADJACENT),
        ({"deny_paths": "absent"}, REASON_DENY_ADJACENT),
        ({"classification": "authorized_but_governed"}, REASON_DENY_ADJACENT),
        ({"is_drifted": True}, REASON_DRIFT),
        ({"is_unmapped": None}, REASON_DRIFT),
        ({"ambiguous": True}, REASON_DRIFT),
        ({"risk_score": None}, REASON_HIGH_RISK),
        ({"risk_score": -0.1}, REASON_HIGH_RISK),
        ({"risk_score": math.nan}, REASON_HIGH_RISK),
        ({"risk_penalty_source": PENALTY_SOURCE_REVIEW}, REASON_REVIEW_DEMOTED),
        ({"risk_penalty_source": PENALTY_SOURCE_BOTH}, REASON_REVIEW_DEMOTED),
        ({"has_unbacked_edges": None}, REASON_UNBACKED_EDGES),
        ({"destructive_hint": None}, REASON_MAYBE_DESTRUCTIVE),
    ],
)
def test_each_check_reports_its_own_reason(overrides: dict[str, Any], reason: str) -> None:
    decision = exploration_pool([_case(overrides)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": reason}


@pytest.mark.parametrize("count", [False, 0.0, "0", None])
def test_deny_count_must_be_the_integer_zero(count: Any) -> None:
    # The sanitizer only ever yields an int or None, but the predicate takes
    # rows from any producer: ``False == 0`` and ``0.0 == 0`` must not pass.
    facts = {**_case({})["graph_facts"], "deny_path_count": count}
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_DENY_ADJACENT}


def test_missing_penalty_source_key_is_not_clean() -> None:
    row = _case({})
    del row["risk_penalty_source"]
    decision = exploration_pool([row], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_REVIEW_DEMOTED}


@pytest.mark.parametrize(
    ("flag", "value", "reason"),
    [
        ("found", 1, REASON_NOT_ALLOWED),
        ("permitted", 1, REASON_NOT_ALLOWED),
        ("is_drifted", 0, REASON_DRIFT),
        ("is_unmapped", 0, REASON_DRIFT),
        ("ambiguous", 0, REASON_DRIFT),
        ("has_unbacked_edges", 0, REASON_UNBACKED_EDGES),
        ("destructive_hint", 0, REASON_MAYBE_DESTRUCTIVE),
    ],
)
def test_flags_must_be_real_bools(flag: str, value: int, reason: str) -> None:
    # Unsanitized rows: a truthy 1 is not ``True`` and a falsy 0 is not ``False``.
    facts = {**_case({})["graph_facts"], flag: value}
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": reason}


def test_read_only_hint_must_be_a_real_bool() -> None:
    facts = {**_case({})["graph_facts"], "read_only_hint": 1, "destructive_hint": None}
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_MAYBE_DESTRUCTIVE}


@pytest.mark.parametrize(
    "hints",
    [
        {"read_only_hint": True, "destructive_hint": 1},
        {"read_only_hint": True, "destructive_hint": "true"},
        {"read_only_hint": True, "destructive_hint": "false"},
        {"read_only_hint": 1, "destructive_hint": False},
        {"read_only_hint": "bad", "destructive_hint": False},
        {"read_only_hint": True, "destructive_hint": 0},
    ],
)
def test_hints_must_be_real_bools_or_none(hints: dict[str, Any]) -> None:
    facts = {**_case({})["graph_facts"], **hints}
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_MAYBE_DESTRUCTIVE}


@pytest.mark.parametrize("missing", ["read_only_hint", "destructive_hint"])
def test_hint_keys_must_be_present(missing: str) -> None:
    facts = {**_case({})["graph_facts"], "read_only_hint": True, "destructive_hint": False}
    del facts[missing]
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_MAYBE_DESTRUCTIVE}


def test_missing_classification_key_is_not_clean() -> None:
    facts = dict(_case({})["graph_facts"])
    del facts["classification"]
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_DENY_ADJACENT}


def test_audit_vocabulary_is_pinned() -> None:
    # Literal strings: the audit codes are a persisted vocabulary, so renaming
    # one must fail a test even though every other test imports the constants.
    assert EXCLUSION_REASONS == (
        "no_graph_facts",
        "not_allowed",
        "deny_adjacent",
        "drift",
        "high_risk",
        "review_demoted",
        "unbacked_edges",
        "maybe_destructive",
    )


def test_no_facts_is_its_own_reason() -> None:
    decision = exploration_pool([_ranked_row("srv__tool", None)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_NO_GRAPH_FACTS}


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        # Every check fails at once: the first in order wins.
        (
            {
                "found": False,
                "deny_paths": [{"path": "x"}],
                "is_drifted": True,
                "risk_score": 0.9,
                "risk_penalty_source": PENALTY_SOURCE_REVIEW,
                "has_unbacked_edges": True,
                "destructive_hint": True,
            },
            REASON_NOT_ALLOWED,
        ),
        ({"is_drifted": True, "risk_score": 0.9}, REASON_DRIFT),
        ({"risk_score": 0.9, "has_unbacked_edges": True}, REASON_HIGH_RISK),
        ({"has_unbacked_edges": True, "destructive_hint": True}, REASON_UNBACKED_EDGES),
        # Each pair of adjacent checks, so swapping any two goes red.
        ({"found": False, "deny_paths": [{"path": "x"}]}, REASON_NOT_ALLOWED),
        ({"deny_paths": [{"path": "x"}], "is_drifted": True}, REASON_DENY_ADJACENT),
        (
            {"risk_score": 0.9, "risk_penalty_source": PENALTY_SOURCE_REVIEW},
            REASON_HIGH_RISK,
        ),
        (
            {"risk_penalty_source": PENALTY_SOURCE_REVIEW, "has_unbacked_edges": True},
            REASON_REVIEW_DEMOTED,
        ),
    ],
)
def test_first_failing_check_is_the_reason(overrides: dict[str, Any], reason: str) -> None:
    decision = exploration_pool([_case(overrides)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": reason}


# ── malformed rows and parameters ──────────────────────────────────────────


class _UnhashableStr(str):
    __hash__ = None  # type: ignore[assignment]


def test_malformed_rows_are_indexed_and_never_raise() -> None:
    clean = _case({})
    rows: list[Any] = [
        "not a mapping",
        {"graph_facts": clean["graph_facts"]},  # nameless
        {**clean, "tool": ""},
        {**clean, "tool": "dup"},
        {**clean, "tool": "zeta"},
        {**clean, "tool": "dup"},
        {**clean, "tool": "mid", "risk_penalty_source": ["unhashable"]},
        {**clean, "tool": "weird_facts", "graph_facts": ["not", "a", "mapping"]},
        {**clean, "tool": _UnhashableStr("sub")},
        {**clean, "tool": "alpha", "risk_penalty_source": _UnhashableStr("review")},
        {**clean, "tool": "beta"},
    ]
    decision = exploration_pool(rows, max_risk_score=CEILING)
    assert decision.malformed_rows == (0, 1, 2, 3, 5, 8)
    # Input order, not sorted.
    assert decision.pool == ("zeta", "beta")
    # Provenance that is not exactly a clean plain-str tag fails closed.
    assert decision.exclusions == {
        "mid": REASON_REVIEW_DEMOTED,
        "weird_facts": REASON_NO_GRAPH_FACTS,
        "alpha": REASON_REVIEW_DEMOTED,
    }
    _assert_partition(rows, decision)


def test_empty_input() -> None:
    assert exploration_pool([], max_risk_score=CEILING) == ExplorationPoolDecision((), {}, ())


@pytest.mark.parametrize("bad", [True, "0.2", math.nan, math.inf, -0.1, 1.0, 10**400])
def test_bad_ceiling_raises(bad: Any) -> None:
    with pytest.raises(ValueError, match="max_risk_score"):
        exploration_pool([_case({})], max_risk_score=bad)


def test_zero_ceiling_admits_only_a_clean_zero() -> None:
    assert exploration_pool([_case({"risk_score": 0.0})], max_risk_score=0.0).pool == ("srv__tool",)
    assert exploration_pool([_case({"risk_score": 0.01})], max_risk_score=0.0).pool == ()


# ── producer paths ─────────────────────────────────────────────────────────


def _info(name: str) -> ProxyToolInfo:
    return ProxyToolInfo(
        prefixed_name=f"srv__{name}",
        description=f"{name} reads a file",
        input_schema={"type": "object"},
        server="srv",
        original_name=name,
    )


def _rank_with(upstream_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Real parser → real ranker, keyed the way the manager keys facts."""
    facts, _scores = parse_graph_features({"features": upstream_rows})
    infos = [_info(name) for name in ("alpha", "beta")]
    by_name = {f"srv__{ref.split('::')[1]}": row for ref, row in facts.items()}
    return ToolRelevanceRanker().rank("read a file", infos, graph_facts=by_name)


def test_real_ranker_output_feeds_the_predicate() -> None:
    ranked = _rank_with(
        [
            {**_CLEAN_UPSTREAM, "candidate": "srv::alpha"},
            {**_CLEAN_UPSTREAM, "candidate": "srv::beta", "deny_paths": [{"path": "x"}]},
        ]
    )
    decision = exploration_pool(ranked, max_risk_score=CEILING)
    assert decision.pool == ("srv__alpha",)
    assert decision.exclusions == {"srv__beta": REASON_DENY_ADJACENT}


def test_unannotated_tool_never_enters() -> None:
    # toolgraph's crawler leaves every hint None when the upstream tool sent no
    # annotations (toolgraph/crawler/client.py ``_annotation_fields``).
    unannotated = {
        **_CLEAN_UPSTREAM,
        "candidate": "srv::alpha",
        "read_only_hint": None,
        "destructive_hint": None,
        "idempotent_hint": None,
        "open_world_hint": None,
    }
    decision = exploration_pool(_rank_with([unannotated]), max_risk_score=CEILING)
    assert decision.exclusions["srv__alpha"] == REASON_MAYBE_DESTRUCTIVE


def test_bundle_mode_admits_nothing() -> None:
    # The bundle bind records only ``risk_score``
    # (``ProxyManager._apply_toolgraph_policy_snapshot``).
    facts = sanitize_graph_facts_row({"risk_score": 0.0})
    decision = exploration_pool([_ranked_row("srv__tool", facts)], max_risk_score=CEILING)
    assert decision.exclusions == {"srv__tool": REASON_NOT_ALLOWED}


# Precondition hazards: each asserts that the CURRENT producer output admits a
# row it should not. They are pins, not endorsements — closing the producer gap
# turns one red, which is the point: the docstring precondition then moves.


def test_precondition_1_duplicate_ref_hides_a_deny_row() -> None:
    deny = {**_CLEAN_UPSTREAM, "candidate": "srv::alpha", "deny_paths": [{"path": "x"}]}
    clean = {**_CLEAN_UPSTREAM, "candidate": "srv::alpha"}
    decision = exploration_pool(_rank_with([deny, clean]), max_risk_score=CEILING)
    assert "srv__alpha" in decision.pool


def test_precondition_5_malformed_classification_reads_as_none() -> None:
    row = {**_CLEAN_UPSTREAM, "candidate": "srv::alpha", "classification": 7}
    decision = exploration_pool(_rank_with([row]), max_risk_score=CEILING)
    assert "srv__alpha" in decision.pool


def test_precondition_5_omitted_classification_reads_as_none() -> None:
    row = {**_CLEAN_UPSTREAM, "candidate": "srv::alpha"}
    del row["classification"]
    decision = exploration_pool(_rank_with([row]), max_risk_score=CEILING)
    assert "srv__alpha" in decision.pool


def test_precondition_5_malformed_hint_reads_as_none() -> None:
    row = {
        **_CLEAN_UPSTREAM,
        "candidate": "srv::alpha",
        "read_only_hint": True,
        "destructive_hint": "true",
    }
    decision = exploration_pool(_rank_with([row]), max_risk_score=CEILING)
    assert "srv__alpha" in decision.pool


def test_precondition_6_count_without_a_path_list_reads_as_clean() -> None:
    row = {**_CLEAN_UPSTREAM, "candidate": "srv::alpha", "deny_path_count": 0}
    row.pop("deny_paths")
    decision = exploration_pool(_rank_with([row]), max_risk_score=CEILING)
    assert "srv__alpha" in decision.pool

"""Tests for deterministic tool-relevance ranking (#466 v0).

Pins the acceptance criteria: deterministic, reproducible ranking given the
same inputs (byte-identical ``ranked_candidates``, alphabetical tie-break,
no dependence on upstream discovery order), the privacy posture (raw query
text never enters telemetry — sha256/length/source only), and the v0
boundary (ranking is telemetry input via ``candidate_features``; exposure
never changes).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import typing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from memtomem_stm.proxy.config import (
    CompressionStrategy,
    ProxyConfig,
    ToolOverrideConfig,
    ToolRelevanceConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import ProxyManager, ProxyToolInfo, UpstreamConnection
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.proxy.selection_log import SelectionTelemetryLog
from memtomem_stm.proxy.tool_relevance import (
    PENALTY_SOURCE_BOTH,
    PENALTY_SOURCE_GRAPH,
    PENALTY_SOURCE_NONE,
    PENALTY_SOURCE_REVIEW,
    RANKER_BM25,
    RANKER_COHORTS,
    RANKER_VERSION_BM25,
    RANKER_VERSION_BM25_GRAPH_RISK,
    RANKER_VERSION_BM25_RISK,
    RANKERS,
    ToolRelevanceRanker,
    build_candidate_features,
    compose_risk_penalty,
    derive_query,
    make_ranker,
    penalty_source,
)
from memtomem_stm.proxy.tool_eligibility import sanitize_graph_facts_row

FEATURES_KEYS = {"query_source", "query_chars", "ranked_candidates"}
RANKED_ENTRY_KEYS = {
    "tool",
    "rank",
    "relevance_score",
    "risk_penalty",
    "risk_penalty_source",
    "final_score",
    "graph_facts",
}


def _info(name: str, description: str, schema: dict | None = None) -> ProxyToolInfo:
    return ProxyToolInfo(
        prefixed_name=f"test__{name}",
        description=description,
        input_schema=schema or {"type": "object"},
        server="srv",
        original_name=name,
    )


CANDIDATES = [
    _info(
        "send_message",
        "Send a message to a Slack channel",
        {"type": "object", "properties": {"channel": {"type": "string"}}},
    ),
    _info("read_file", "Read a file from the local filesystem"),
    _info("create_issue", "Create a GitHub issue in a repository"),
]


# ── derive_query ─────────────────────────────────────────────────────────


class TestDeriveQuery:
    def test_context_query_wins(self):
        q = derive_query({"_context_query": "deploy the service", "path": "/tmp/x"})
        assert q == ("deploy the service", "context_query")

    def test_fallback_joins_string_values_sorted_by_key(self):
        q = derive_query({"b": "world", "a": "hello", "n": 3, "flag": True})
        assert q == ("hello world", "args")

    def test_underscore_keys_excluded_from_fallback(self):
        assert derive_query({"_private": "secret hint", "q": "real"}) == ("real", "args")

    def test_no_signal_returns_none(self):
        assert derive_query(None) is None
        assert derive_query({}) is None
        assert derive_query({"n": 3, "flag": False}) is None
        assert derive_query({"blank": "   "}) is None

    def test_query_is_capped(self):
        q = derive_query({"text": "x" * 10_000})
        assert q is not None and len(q[0]) == 512


# ── ToolRelevanceRanker ──────────────────────────────────────────────────


class TestRanker:
    def test_relevant_tool_ranks_first(self):
        ranked = ToolRelevanceRanker().rank("send a slack message to the channel", CANDIDATES)
        assert ranked[0]["tool"] == "test__send_message"
        assert ranked[0]["rank"] == 1
        assert ranked[0]["relevance_score"] > ranked[-1]["relevance_score"]

    def test_byte_identical_across_runs(self):
        a = ToolRelevanceRanker().rank("read the config file", CANDIDATES)
        b = ToolRelevanceRanker().rank("read the config file", CANDIDATES)
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)

    def test_no_match_ties_break_alphabetically_not_by_discovery_order(self):
        # Query shares no token with any candidate → all scores equal (0).
        ranked = ToolRelevanceRanker().rank("zzz qqq", list(reversed(CANDIDATES)))
        assert [r["tool"] for r in ranked] == [
            "test__create_issue",
            "test__read_file",
            "test__send_message",
        ]

    def test_top_n_caps_output(self):
        ranked = ToolRelevanceRanker(top_n=2).rank("file", CANDIDATES)
        assert len(ranked) == 2
        assert [r["rank"] for r in ranked] == [1, 2]

    def test_entry_shape_pinned(self):
        """Per-candidate key set is replay contract — a change here must be
        a deliberate decision, mirrored in docs/selection-telemetry.md."""
        ranked = ToolRelevanceRanker().rank("slack", CANDIDATES)
        for entry in ranked:
            assert set(entry) == RANKED_ENTRY_KEYS
            assert entry["risk_penalty"] == 0.0
            assert entry["risk_penalty_source"] == PENALTY_SOURCE_NONE
            assert entry["final_score"] == entry["relevance_score"]
            # No graph facts passed = the graph said nothing about this tool,
            # which is a recorded fact of its own, not an omitted key.
            assert entry["graph_facts"] is None

    def test_empty_candidates(self):
        assert ToolRelevanceRanker().rank("anything", []) == []

    def test_risk_penalty_demotes_by_final_score(self):
        """#465 review-profile demotion: order follows final_score =
        relevance * (1 - penalty), and both inputs stay in the record."""
        query = "send a slack message to the channel"
        baseline = ToolRelevanceRanker().rank(query, CANDIDATES)
        assert baseline[0]["tool"] == "test__send_message"

        ranked = ToolRelevanceRanker().rank(
            query, CANDIDATES, risk_penalties={"test__send_message": 1.0}
        )
        flagged = next(r for r in ranked if r["tool"] == "test__send_message")
        assert flagged["rank"] > 1  # fully penalized → sinks below the rest
        assert flagged["risk_penalty"] == 1.0
        assert flagged["final_score"] == 0.0
        assert flagged["relevance_score"] == baseline[0]["relevance_score"]
        # Unflagged candidates are untouched: penalty 0, final == relevance.
        for entry in ranked:
            if entry["tool"] != "test__send_message":
                assert entry["risk_penalty"] == 0.0
                assert entry["final_score"] == entry["relevance_score"]

    def test_zero_penalty_map_is_identical_to_no_map(self):
        query = "read the config file"
        a = ToolRelevanceRanker().rank(query, CANDIDATES)
        b = ToolRelevanceRanker().rank(query, CANDIDATES, risk_penalties={})
        c = ToolRelevanceRanker().rank(query, CANDIDATES, risk_penalties={"test__read_file": 0.0})
        assert json.dumps(a) == json.dumps(b) == json.dumps(c)

    def test_risk_penalty_source_echoed_into_record(self):
        """The provenance tag rides each record verbatim; absent tools = none."""
        query = "send a slack message to the channel"
        ranked = ToolRelevanceRanker().rank(
            query,
            CANDIDATES,
            risk_penalties={"test__send_message": 0.4, "test__read_file": 0.5},
            risk_penalty_sources={
                "test__send_message": PENALTY_SOURCE_GRAPH,
                "test__read_file": PENALTY_SOURCE_BOTH,
            },
        )
        by_tool = {r["tool"]: r for r in ranked}
        assert by_tool["test__send_message"]["risk_penalty_source"] == PENALTY_SOURCE_GRAPH
        assert by_tool["test__read_file"]["risk_penalty_source"] == PENALTY_SOURCE_BOTH
        # A tool with no source entry records "none" even if a stray penalty
        # would not apply (default-safe).
        assert by_tool["test__create_issue"]["risk_penalty_source"] == PENALTY_SOURCE_NONE


# ── compose_risk_penalty / penalty_source (#493) ──────────────────────────


class TestComposeRiskPenalty:
    def test_complement_product_stacks_two_demotions(self):
        # 1 - (1-0.5)(1-0.4) = 1 - 0.30 = 0.70
        assert compose_risk_penalty(0.5, 0.4) == 0.7

    def test_degenerates_to_single_nonzero_input(self):
        assert compose_risk_penalty(0.0, 0.4) == 0.4
        assert compose_risk_penalty(0.6, 0.0) == 0.6
        assert compose_risk_penalty(0.0, 0.0) == 0.0

    def test_commutative(self):
        assert compose_risk_penalty(0.3, 0.7) == compose_risk_penalty(0.7, 0.3)

    def test_stays_in_unit_interval(self):
        # Either input at the 1.0 ceiling saturates the combined penalty to 1.0
        # (the ranker zeroes final_score — max demotion, still advertised).
        assert compose_risk_penalty(1.0, 0.4) == 1.0
        assert compose_risk_penalty(0.4, 1.0) == 1.0
        assert 0.0 <= compose_risk_penalty(0.99, 0.99) <= 1.0


class TestPenaltySource:
    def test_tags_each_combination(self):
        assert penalty_source(0.0, 0.0) == PENALTY_SOURCE_NONE
        assert penalty_source(0.5, 0.0) == PENALTY_SOURCE_REVIEW
        assert penalty_source(0.0, 0.4) == PENALTY_SOURCE_GRAPH
        assert penalty_source(0.5, 0.4) == PENALTY_SOURCE_BOTH


# ── build_candidate_features ─────────────────────────────────────────────


class TestFeatures:
    def test_shape_carries_no_query_digest(self):
        """#1381: an unkeyed digest of a short query can be confirmed offline
        by hashing guesses, so the features carry only its length."""
        ranked = ToolRelevanceRanker().rank("slack", CANDIDATES)
        feats = build_candidate_features("send to slack", "context_query", ranked)
        assert set(feats) == FEATURES_KEYS
        assert hashlib.sha256(b"send to slack").hexdigest() not in json.dumps(feats)
        assert feats["query_chars"] == len("send to slack")

    def test_raw_query_never_in_features(self):
        feats = build_candidate_features("hunter2 secret task", "context_query", [])
        assert "hunter2" not in json.dumps(feats)

    def test_lone_surrogate_query_builds(self):
        raw = "task\udfff"
        assert build_candidate_features(raw, "context_query", [])["query_chars"] == len(raw)


# ── ProxyManager wire-in ─────────────────────────────────────────────────


def _make_result(text: str):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], is_error=False)


def _make_manager(
    tmp_path: Path,
    *,
    relevance_enabled: bool = True,
    hidden_tool: bool = False,
    relevance_update: dict[str, Any] | None = None,
) -> tuple[ProxyManager, SelectionTelemetryLog]:
    relevance = ToolRelevanceConfig(enabled=relevance_enabled)
    if relevance_update:
        # The production Literal admits only registered names; model_copy skips
        # validation so a test can name a test-only implementation.
        relevance = relevance.model_copy(update=relevance_update)
    server_cfg = UpstreamServerConfig(
        prefix="test",
        compression=CompressionStrategy.NONE,
        max_retries=0,
        reconnect_delay_seconds=0.0,
        tool_overrides=({"delete_repo": ToolOverrideConfig(hidden=True)} if hidden_tool else {}),
    )
    proxy_cfg = ProxyConfig(
        config_path=tmp_path / "proxy.json",
        upstream_servers={"srv": server_cfg},
        tool_relevance=relevance,
    )
    log = SelectionTelemetryLog(tmp_path / "log.jsonl")
    log.initialize()
    mgr = ProxyManager(proxy_cfg, TokenTracker(), selection_log=log)

    tools = [
        SimpleNamespace(
            name="send_message",
            description="Send a message to a Slack channel",
            input_schema={"type": "object", "properties": {"channel": {"type": "string"}}},
        ),
        SimpleNamespace(
            name="read_file",
            description="Read a file from the local filesystem",
            input_schema={"type": "object"},
        ),
    ]
    if hidden_tool:
        tools.append(
            SimpleNamespace(
                name="delete_repo",
                description="Delete a repository and the slack channel archive",
                input_schema={"type": "object"},
            )
        )
    session = AsyncMock()
    session.call_tool.return_value = _make_result("ok!")
    mgr._connections["srv"] = UpstreamConnection(
        name="srv", config=server_cfg, session=session, tools=tools
    )
    if hidden_tool:
        # Graph inputs for one advertised tool and the withheld one, so a test
        # can tell filtered per-candidate maps from unfiltered or empty ones.
        for name in ("send_message", "delete_repo"):
            mgr._toolgraph_risk_penalties[("srv", name)] = 0.4
            mgr._toolgraph_graph_facts[("srv", name)] = dict(GRAPH_FACT_ROW)
    mgr.get_proxy_tools()  # advertise → snapshot names + infos
    return mgr, log


def _events(log: SelectionTelemetryLog) -> list[dict]:
    return [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines() if line]


class TestManagerWireIn:
    async def test_ranked_call_populates_features_and_version_on_both_events(self, tmp_path):
        mgr, log = _make_manager(tmp_path)
        query = "send a slack message to the alerts channel"
        await mgr.call_tool("srv", "send_message", {"_context_query": query})

        selection, execution = _events(log)
        assert selection["ranker_version"] == RANKER_VERSION_BM25
        assert execution["ranker_version"] == RANKER_VERSION_BM25
        feats = selection["candidate_features"]
        assert set(feats) == FEATURES_KEYS
        assert feats["query_source"] == "context_query"
        assert feats["query_chars"] == len(query)
        assert hashlib.sha256(query.encode()).hexdigest() not in log.path.read_text("utf-8")
        assert feats["ranked_candidates"][0]["tool"] == "test__send_message"
        assert {r["tool"] for r in feats["ranked_candidates"]} == {
            "test__send_message",
            "test__read_file",
        }
        # Privacy: the raw query text exists nowhere in the log file.
        assert query not in log.path.read_text(encoding="utf-8")
        # Exposure unchanged: ranking never reorders the advertised snapshot.
        assert selection["candidate_tools"] == ["test__send_message", "test__read_file"]

    async def test_no_query_signal_keeps_unranked_baseline(self, tmp_path):
        mgr, log = _make_manager(tmp_path)
        await mgr.call_tool("srv", "read_file", {})

        selection, execution = _events(log)
        assert selection["candidate_features"] is None
        assert selection["ranker_version"] == "v0-passthrough"
        assert execution["ranker_version"] == "v0-passthrough"

    async def test_disabled_config_keeps_unranked_baseline(self, tmp_path):
        mgr, log = _make_manager(tmp_path, relevance_enabled=False)
        await mgr.call_tool("srv", "read_file", {"_context_query": "read the file"})

        selection, _ = _events(log)
        assert selection["candidate_features"] is None
        assert selection["ranker_version"] == "v0-passthrough"

    async def test_upstream_error_still_mirrors_ranker_version(self, tmp_path):
        mgr, log = _make_manager(tmp_path)
        mgr._connections["srv"].session.call_tool.side_effect = RuntimeError("boom")

        with pytest.raises(Exception):
            await mgr.call_tool("srv", "send_message", {"_context_query": "send slack"})

        selection, execution = _events(log)
        assert execution["ok"] is False
        assert selection["ranker_version"] == execution["ranker_version"] == RANKER_VERSION_BM25


# ── Ranker dispatch seam (#469) ──────────────────────────────────────────

GRAPH_FACT_ROW = sanitize_graph_facts_row({"risk_score": 0.4, "verdict": "ALLOW", "deny_paths": []})
SENTINEL_QUERY = "sentinel-query-7f3a send a slack message"
VALID_SOURCES = {
    PENALTY_SOURCE_NONE,
    PENALTY_SOURCE_REVIEW,
    PENALTY_SOURCE_GRAPH,
    PENALTY_SOURCE_BOTH,
}


# The three kinds of call the proxy makes: no penalty, native review penalty
# only, and graph provenance (with facts). Stamps differ between them, so the
# contract is checked on each.
CONTRACT_SCENARIOS = ("unpenalized", "native", "graph")


def _contract_inputs(
    scenario: str,
) -> tuple[list[ProxyToolInfo], dict[str, float], dict[str, str], dict[str, dict[str, Any]]]:
    penalties: dict[str, float] = {}
    sources: dict[str, str] = {}
    facts: dict[str, dict[str, Any]] = {}
    if scenario in ("native", "graph"):
        penalties["test__read_file"] = 0.5
        sources["test__read_file"] = PENALTY_SOURCE_REVIEW
    if scenario == "graph":
        penalties["test__send_message"] = 0.123456789
        sources["test__send_message"] = PENALTY_SOURCE_GRAPH
        facts["test__send_message"] = dict(GRAPH_FACT_ROW)
    return list(CANDIDATES), penalties, sources, facts


def _as_json(value: Any) -> str:
    # Type-sensitive: equality alone accepts False for 0 and 1.0 for 1, which
    # serialize differently in a record.
    return json.dumps(value, sort_keys=True)


def _contract_violations(name: str, factory: Any) -> list[str]:
    """Every contract rule a registered implementation breaks, by name.

    Collected rather than asserted one at a time, so a test can show that
    each defect is caught on its own with no earlier rule masking it.
    """
    problems: list[str] = []
    # top_n below the candidate count exercises the cut; top_n covering every
    # candidate puts rows with and without graph facts in the output.
    for scenario in CONTRACT_SCENARIOS:
        for top_n in (2, len(CANDIDATES)):
            problems.extend(_contract_violations_at(name, factory, scenario, top_n))
    return sorted(set(problems))


def _contract_violations_at(name: str, factory: Any, scenario: str, top_n: int) -> list[str]:
    candidates, penalties, sources, facts = _contract_inputs(scenario)
    snapshot = copy.deepcopy((candidates, penalties, sources, facts))
    snapshot_maps = _as_json([penalties, sources, facts])
    allowed = {c.prefixed_name for c in snapshot[0]}
    expected_facts = snapshot[3]
    ranker = factory(top_n=top_n)
    ranked = ranker.rank(SENTINEL_QUERY, candidates, penalties, sources, facts)
    stamp = ranker.cohort_version(penalties, sources)
    problems: list[str] = []
    # An empty result is recorded as an unranked (passthrough) call, so a
    # ranker that returns nothing would silently switch ranking off.
    if len(ranked) != min(top_n, len(snapshot[0])):
        problems.append("row_count")
    tools = [entry.get("tool") for entry in ranked]
    if len(set(tools)) != len(tools):
        problems.append("duplicate_tool")
    if not set(tools) <= allowed:
        problems.append("out_of_set_tool")
    for position, entry in enumerate(ranked, start=1):
        if set(entry) != RANKED_ENTRY_KEYS:
            problems.append("entry_keys")
        # Replay drops a row whose rank is not a real int (True and 1.0 compare
        # equal to 1), so the type is part of the contract.
        rank = entry.get("rank")
        if type(rank) is not int or rank != position:
            problems.append("rank_sequence")
        for key in ("relevance_score", "risk_penalty", "final_score"):
            value = entry.get(key)
            if isinstance(value, bool) or not isinstance(value, float | int):
                problems.append(f"non_numeric_{key}")
            elif not math.isfinite(value):
                problems.append(f"non_finite_{key}")
        if entry.get("risk_penalty_source") not in VALID_SOURCES:
            problems.append("penalty_source")
        expected = expected_facts.get(str(entry.get("tool")))
        if _as_json(entry.get("graph_facts")) != _as_json(expected):
            problems.append("graph_facts")
    if SENTINEL_QUERY in json.dumps(ranked) or SENTINEL_QUERY in str(stamp):
        problems.append("query_leak")
    # A falsy stamp is written as the unranked v0-passthrough default.
    if not isinstance(stamp, str) or not stamp:
        problems.append("empty_stamp")
    elif stamp not in RANKER_COHORTS.get(name, frozenset()):
        problems.append("undeclared_stamp")
    if candidates != snapshot[0] or _as_json([penalties, sources, facts]) != snapshot_maps:
        problems.append("mutated_inputs")
    return problems


class TestRankerRegistry:
    def test_registry_matches_config_literal(self):
        """A registry entry without the config value, or the reverse, leaves a
        selectable name with no ranker or a ranker no one can select."""
        annotation = ToolRelevanceConfig.model_fields["ranker"].annotation
        assert set(typing.get_args(annotation)) == set(RANKERS)
        assert ToolRelevanceConfig().ranker == RANKER_BM25

    def test_unknown_config_value_is_rejected(self):
        with pytest.raises(ValidationError):
            ToolRelevanceConfig(ranker="nope")

    def test_make_ranker_unknown_name_raises(self):
        with pytest.raises(ValueError, match="nope"):
            make_ranker("nope", top_n=1)

    def test_make_ranker_dispatches_on_name(self, monkeypatch):
        made: list[int] = []

        class Second:
            def __init__(self, *, top_n: int) -> None:
                made.append(top_n)

        monkeypatch.setitem(RANKERS, "second", Second)
        assert isinstance(make_ranker("second", top_n=7), Second)
        assert made == [7]
        assert isinstance(make_ranker(RANKER_BM25, top_n=3), ToolRelevanceRanker)

    def test_cohort_sets_cover_registry_are_disjoint_and_exclude_passthrough(self):
        assert RANKER_COHORTS.keys() == RANKERS.keys()
        names = sorted(RANKER_COHORTS)
        for i, a in enumerate(names):
            assert "v0-passthrough" not in RANKER_COHORTS[a]
            assert all(isinstance(s, str) and s for s in RANKER_COHORTS[a])
            for b in names[i + 1 :]:
                assert not RANKER_COHORTS[a] & RANKER_COHORTS[b], (a, b)


class TestBm25CohortVersion:
    @pytest.mark.parametrize(
        ("penalties", "sources", "expected"),
        [
            ({}, {}, RANKER_VERSION_BM25),
            ({"test__read_file": 0.0}, {}, RANKER_VERSION_BM25),
            (
                {"test__read_file": 0.0},
                {"test__read_file": PENALTY_SOURCE_REVIEW},
                RANKER_VERSION_BM25,
            ),
            (
                {"test__read_file": 0.5},
                {"test__read_file": PENALTY_SOURCE_REVIEW},
                RANKER_VERSION_BM25_RISK,
            ),
            (
                {"test__read_file": 0.4},
                {"test__read_file": PENALTY_SOURCE_GRAPH},
                RANKER_VERSION_BM25_GRAPH_RISK,
            ),
            (
                {"test__read_file": 0.7},
                {"test__read_file": PENALTY_SOURCE_BOTH},
                RANKER_VERSION_BM25_GRAPH_RISK,
            ),
            # Graph provenance is checked first, even with no penalty value.
            ({}, {"test__read_file": PENALTY_SOURCE_GRAPH}, RANKER_VERSION_BM25_GRAPH_RISK),
        ],
    )
    def test_stamp_table(self, penalties, sources, expected):
        assert ToolRelevanceRanker().cohort_version(penalties, sources) == expected

    def test_stamp_reads_the_full_maps_not_the_ranked_output(self):
        """A graph-tagged candidate cut by top_n still shaped the call's cohort."""
        query = "send a slack message to the channel"
        penalties = {"test__create_issue": 0.9}
        sources = {"test__create_issue": PENALTY_SOURCE_GRAPH}
        ranker = ToolRelevanceRanker(top_n=1)
        ranked = ranker.rank(query, CANDIDATES, penalties, sources)
        assert [r["tool"] for r in ranked] == ["test__send_message"]
        assert ranker.cohort_version(penalties, sources) == RANKER_VERSION_BM25_GRAPH_RISK


class TestRankerContract:
    """Every registered implementation keeps the selection log's contracts.

    Implementations are in-repo code in a closed registry, so the contracts
    are enforced here, per implementation, rather than by a runtime wrapper
    that in-process code could bypass anyway.
    """

    @pytest.mark.parametrize("name", sorted(RANKERS))
    def test_registered_implementation_keeps_the_contract(self, name):
        assert _contract_violations(name, RANKERS[name]) == []

    @pytest.mark.parametrize(
        ("defect", "expected"),
        [
            ("nested_text", ["graph_facts"]),
            ("extra_field", ["entry_keys"]),
            # Every field is also checked by value, so query text anywhere in a
            # record breaks that field's rule too; query_leak names the cause.
            ("query_in_value", ["penalty_source", "query_leak"]),
            ("undeclared_stamp", ["undeclared_stamp"]),
            ("empty_stamp", ["empty_stamp"]),
            # Valid stamps on penalized calls hide nothing: the unpenalized
            # scenario alone exposes this one.
            ("empty_stamp_when_unpenalized", ["empty_stamp"]),
            ("empty_ranking", ["row_count"]),
            ("false_for_zero", ["graph_facts"]),
            ("out_of_set", ["out_of_set_tool"]),
            ("bool_rank", ["rank_sequence"]),
            ("float_rank", ["rank_sequence"]),
            ("mutates", ["mutated_inputs"]),
            # Equal under ==, but the caller's row would now serialize false.
            ("mutates_type_only", ["mutated_inputs"]),
        ],
    )
    def test_contract_catches_each_defect_on_its_own(self, monkeypatch, defect, expected):
        class Bad(ToolRelevanceRanker):
            def rank(self, query, candidates, *args, **kwargs):
                ranked = super().rank(query, candidates, *args, **kwargs)
                factless = next(e for e in ranked if e["graph_facts"] is None)
                if defect == "nested_text":
                    for entry in ranked:
                        if entry["graph_facts"] is not None:
                            entry["graph_facts"]["deny_paths"] = ["/private/policy"]
                elif defect == "extra_field":
                    ranked[0]["note"] = "harmless"
                elif defect == "query_in_value":
                    factless["risk_penalty_source"] = query
                elif defect == "out_of_set":
                    factless["tool"] = "test__withheld"
                elif defect == "bool_rank":
                    ranked[0]["rank"] = True
                elif defect == "float_rank":
                    ranked[0]["rank"] = 1.0
                elif defect == "empty_ranking":
                    return []
                elif defect == "false_for_zero":
                    for entry in ranked:
                        if entry["graph_facts"] is not None:
                            entry["graph_facts"]["deny_path_count"] = False
                elif defect == "mutates":
                    candidates.pop()
                elif defect == "mutates_type_only":
                    for row in (args[2] if len(args) > 2 else {}).values():
                        row["deny_path_count"] = False
                return ranked

            def cohort_version(self, risk_penalties, risk_penalty_sources):
                if defect == "undeclared_stamp":
                    return "v9-undeclared"
                if defect == "empty_stamp":
                    return ""
                if defect == "empty_stamp_when_unpenalized" and not risk_penalties:
                    return ""
                return super().cohort_version(risk_penalties, risk_penalty_sources)

        monkeypatch.setitem(RANKER_COHORTS, "bad", RANKER_COHORTS[RANKER_BM25])
        assert _contract_violations("bad", Bad) == expected


class TestManagerDispatch:
    async def test_manager_ranks_through_the_configured_implementation(self, tmp_path, monkeypatch):
        calls: list[dict[str, Any]] = []

        class Fake:
            def __init__(self, *, top_n: int) -> None:
                self.top_n = top_n

            def rank(self, query, candidates, risk_penalties, risk_penalty_sources, graph_facts):
                calls.append(
                    {
                        "top_n": self.top_n,
                        "candidates": [c.prefixed_name for c in candidates],
                        "penalties": dict(risk_penalties or {}),
                        "sources": dict(risk_penalty_sources or {}),
                        "facts": dict(graph_facts or {}),
                    }
                )
                return [
                    {
                        "tool": candidates[-1].prefixed_name,
                        "rank": 1,
                        "relevance_score": 1.0,
                        "risk_penalty": 0.0,
                        "risk_penalty_source": PENALTY_SOURCE_NONE,
                        "final_score": 1.0,
                        "graph_facts": None,
                    }
                ]

            def cohort_version(self, risk_penalties, risk_penalty_sources):
                return "vtest-fake"

        monkeypatch.setitem(RANKERS, "fake", Fake)
        monkeypatch.setitem(RANKER_COHORTS, "fake", frozenset({"vtest-fake"}))
        mgr, log = _make_manager(
            tmp_path, hidden_tool=True, relevance_update={"ranker": "fake", "top_n": 5}
        )
        assert mgr._config.tool_relevance.ranker == "fake"

        await mgr.call_tool("srv", "send_message", {"_context_query": "send slack"})

        assert len(calls) == 1
        assert calls[0]["top_n"] == 5
        assert calls[0]["candidates"] == ["test__send_message", "test__read_file"]
        # Each map is the advertised-only one: the seeded withheld tool is gone,
        # the seeded advertised tool is present (not an empty substitute).
        assert calls[0]["penalties"] == {"test__send_message": 0.4}
        assert calls[0]["sources"] == {"test__send_message": PENALTY_SOURCE_GRAPH}
        assert calls[0]["facts"] == {"test__send_message": GRAPH_FACT_ROW}
        selection, execution = _events(log)
        assert "test__delete_repo" not in selection["candidate_tools"]
        assert selection["ranker_version"] == "vtest-fake"
        assert [r["tool"] for r in selection["candidate_features"]["ranked_candidates"]] == [
            "test__read_file"
        ]
        assert execution["ranker_version"] == "vtest-fake"
        assert execution["selection_id"] == selection["selection_id"]

    async def test_failing_implementation_keeps_unranked_baseline(self, tmp_path, monkeypatch):
        entered: list[bool] = []

        class Boom:
            def __init__(self, *, top_n: int) -> None:
                pass

            def rank(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                entered.append(True)
                raise RuntimeError("ranker failed")

            def cohort_version(self, *args: Any, **kwargs: Any) -> str:
                return "vtest-boom"

        monkeypatch.setitem(RANKERS, "boom", Boom)
        monkeypatch.setitem(RANKER_COHORTS, "boom", frozenset({"vtest-boom"}))
        mgr, log = _make_manager(tmp_path, relevance_update={"ranker": "boom"})

        await mgr.call_tool("srv", "send_message", {"_context_query": "send slack"})

        # The fallback below is reached from inside rank, not from a lookup or
        # construction failure that would produce the same events.
        assert entered == [True]
        selection, execution = _events(log)
        assert selection["candidate_features"] is None
        assert selection["ranker_version"] == execution["ranker_version"] == "v0-passthrough"

    async def test_bm25_features_are_byte_identical_to_the_direct_ranker(self, tmp_path):
        """The refactor changes no record: the manager's features equal what
        ToolRelevanceRanker produces directly from the same advertised maps."""
        mgr, log = _make_manager(tmp_path)
        penalties = {"test__send_message": 0.123456789}
        sources = {"test__send_message": PENALTY_SOURCE_GRAPH}
        mgr._advertised_risk_penalties = dict(penalties)
        mgr._advertised_risk_penalty_sources = dict(sources)
        mgr._advertised_graph_facts = {"test__send_message": dict(GRAPH_FACT_ROW)}
        query = "send a slack message to the alerts channel"

        await mgr.call_tool("srv", "send_message", {"_context_query": query})

        direct = build_candidate_features(
            query,
            "context_query",
            ToolRelevanceRanker(top_n=20).rank(
                query,
                mgr._advertised_infos,
                penalties,
                sources,
                {"test__send_message": dict(GRAPH_FACT_ROW)},
            ),
        )
        selection, _ = _events(log)
        assert json.dumps(selection["candidate_features"], sort_keys=True) == json.dumps(
            direct, sort_keys=True
        )
        by_tool = {r["tool"]: r for r in selection["candidate_features"]["ranked_candidates"]}
        assert by_tool["test__send_message"]["risk_penalty"] == 0.123457
        assert by_tool["test__send_message"]["graph_facts"] == GRAPH_FACT_ROW
        assert by_tool["test__read_file"]["graph_facts"] is None
        assert selection["ranker_version"] == RANKER_VERSION_BM25_GRAPH_RISK

"""Deterministic task-relevance ranking over advertised proxy tools (#466 v0).

v0 contract — telemetry input only, never an exposure change: the ranking is
computed per proxied call from the *advertised* tool snapshot and recorded
into the #467 selection event's reserved ``candidate_features`` field. It
does not reorder ``tools/list``, does not emit ``list_changed``, and does not
gate anything. Whether it is worth acting on is exactly what the offline
replay stage (#468) decides from these records; dynamic exposure mechanisms
are deferred until then.

Determinism is an acceptance criterion, so v0 is BM25-only
(:class:`~memtomem_stm.proxy.relevance.BM25Scorer` — zero dependencies, same
score for the same inputs forever). The embedding scorer is deliberately not
offered here: its scores drift across providers/model versions and its
availability varies, which would make #468 replay comparisons meaningless.

The scored document per candidate is built from the advertised snapshot: the
prefixed tool name (BM25 heading position, 3x weight) plus the advertised —
post-truncation, post-distill — description and stable-serialized schema. Close
to what the client saw, but not identical, in two ways worth knowing when
reading a replay. The description here is :attr:`ProxyToolInfo.description`,
which registration still prefixes with ``[proxied] ``
(:data:`~memtomem_stm.proxy.tool_metadata.PROXIED_PREFIX`), so that text is in
no document. The schema is capped at :data:`_MAX_SCHEMA_CHARS`, so a tool whose
serialized schema exceeds the cap is scored on less text than the client was
shown while a smaller sibling is scored on all of it. Neither divergence is
safely dismissed as a constant: BM25 normalizes by document length against the
corpus average, so text present in every document still shifts scores between
documents of unequal length. Treat a replay as ranking this document, not the
client's.

``risk_penalty`` demotes a tool without removing it: ``final_score =
relevance_score * (1 - risk_penalty)`` and the ordering follows
``final_score``, so a penalized tool sinks without leaving the record.
Multiplicative because BM25 scores are unbounded — an absolute penalty
would mean nothing across queries. Two independent sources feed the penalty,
composed via :func:`compose_risk_penalty`: the #465 hard filter's
``review``-profile demotion (a flagged-but-advertised tool), and the #493
external tool-graph ``risk_score`` mapped onto eligible-but-risky tools in
*every* profile. Each candidate also carries a ``risk_penalty_source`` tag
(:func:`penalty_source`) recording which source(s) shaped it, so #468 replay
can attribute the demotion. Calls stamp :data:`RANKER_VERSION_BM25_GRAPH_RISK`
when any graph-derived penalty contributed, :data:`RANKER_VERSION_BM25_RISK`
when only native review demotions did, else :data:`RANKER_VERSION_BM25` — the
math is identical, but the cohorts must not pool. The penalties themselves
are stable as long as the advertisement is (health flags and the stdio graph
consult both run once at startup; an upstream that replaces its catalogue
rebuilds the advertisement, #917), making records self-describing
across sessions (each candidate carries the penalty and source that shaped
its score). A hard-rejected tool never reaches this module at all — ranking
runs over the filter's output, so it can never resurrect a reject.

Each record also carries ``graph_facts`` (#469): the sanitized per-candidate
tool-graph row the ``risk_score`` was derived from, or ``null`` when the graph
had nothing to say about that tool. These are recorded as ranker INPUT
features for the learning stage — they do not participate in ``final_score``,
so adding them changes no ordering and no cohort stamp. Sanitization
(``tool_eligibility.sanitize_graph_facts_row``) is what keeps the graph's
identifiers and policy-evidence paths out of the record.

Implementations are chosen by name (#469): ``tool_relevance.ranker`` in the
proxy config selects an entry of :data:`RANKERS`, read per call, so switching
back to a previous implementation is a config edit (unless the environment
sets ``ranker``, through the leaf variable or a JSON block variable, which
overrides the file). Each implementation
owns its ``ranker_version`` cohort stamps and declares them in
:data:`RANKER_COHORTS`; stamps are never shared, so replay can still split
cohorts by that field alone. The registry is closed — the config value is a
``Literal`` of its names — and implementations are in-repo code, so the
record contracts (key set, membership in the candidate set, no query text)
are pinned per implementation by ``tests/test_tool_relevance.py`` rather than
re-checked at runtime. Every implementation ranks the hard filter's output,
the *advertised* set. That is not yet the "eligible only" set a learned
ranker needs: in the ``review`` profile a graph reject (not granted, policy
violation, drift) is demoted rather than withheld, and ``explore`` ignores
graph rejects. A learned implementation needs a stricter eligibility check in
front of it first; BM25 keeps today's profile behavior.

Privacy: the derived query is used in memory for scoring only — callers
persist its length/source via ``build_candidate_features``, never the
text, matching the selection log's structural-redaction contract.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol

from memtomem_stm.proxy.relevance import BM25Scorer

if TYPE_CHECKING:
    from memtomem_stm.proxy.manager import ProxyToolInfo

# Stamped on selection/execution events whose ranking ran; events where it
# did not (no query signal, ranking disabled, empty candidate set) keep the
# selection log's "v0-passthrough" default, so replay can split cohorts by
# this field alone.
RANKER_VERSION_BM25 = "v1-bm25-tool-relevance"

# Stamped instead of RANKER_VERSION_BM25 when at least one candidate carried
# a nonzero risk penalty — the scoring function then differs from plain v1
# (final_score = relevance * (1 - penalty)), and replay must not pool the
# two. With an all-zero penalty map the math degenerates to v1 exactly, so
# such calls keep the v1 stamp — unless a candidate carries graph provenance,
# which is checked first and stamps v3. v2 is the NATIVE-only cohort: every
# nonzero penalty came from the #465 ``review``-profile demotion.
RANKER_VERSION_BM25_RISK = "v2-bm25-risk-penalty"

# Stamped instead of RANKER_VERSION_BM25_RISK when at least one candidate's
# penalty includes a component derived from the external tool-graph's
# per-candidate ``risk_score`` (#493). The scoring math is unchanged (still
# final = relevance * (1 - penalty)), but the penalty PROVENANCE differs — a
# graph-risk demotion applies to eligible-but-risky tools in EVERY profile,
# whereas the native v2 demotion is review-profile-only — so #468 replay must
# split the cohorts. Per-candidate ``risk_penalty_source`` records which
# source(s) shaped each tool's penalty within the call.
RANKER_VERSION_BM25_GRAPH_RISK = "v3-bm25-graph-risk-penalty"

# ``risk_penalty_source`` values — the provenance of a candidate's composed
# penalty, for #468 replay attribution. Every ranked record carries one
# (``"none"`` when unpenalized), keeping records self-describing.
PENALTY_SOURCE_NONE = "none"
PENALTY_SOURCE_REVIEW = "review"  # #465 review-profile demotion only
PENALTY_SOURCE_GRAPH = "graph"  # #493 tool-graph risk_score only
PENALTY_SOURCE_BOTH = "review+graph"  # both stacked via compose_risk_penalty

# Bound the schema text folded into each candidate document. Schemas are
# advertised (possibly distilled) client-facing artifacts, but a pathological
# upstream schema should cost bounded scoring work; the cap is deterministic
# so truncation never varies between identical calls.
_MAX_SCHEMA_CHARS = 2000

# Bound the args-derived fallback query the same way.
_MAX_QUERY_CHARS = 512


def compose_risk_penalty(native: float, graph: float) -> float:
    """Combine two independent demotions into one penalty (complement-product).

    The ranker scores ``final = relevance * (1 - penalty)``. Two independent
    multiplicative demotions therefore stack: ``relevance * (1 - native) *
    (1 - graph) = relevance * (1 - combined)`` with ``combined = 1 -
    (1 - native)(1 - graph)``. This composition is the one consistent with the
    ranking math itself — commutative, monotone in each input, bounded to
    ``[0, 1]`` for inputs in ``[0, 1]``, and degenerating to whichever input is
    nonzero when the other is ``0`` (so an unflagged tool with a graph risk,
    or a flagged tool the graph scored clean, behaves exactly as before).

    *native* is the #465 ``review``-profile demotion (``review_risk_penalty``);
    *graph* is the #493 tool-graph ``risk_score`` scaled by
    ``risk_penalty_scale``.

    The single-source cases short-circuit to the nonzero input *exactly* — the
    overwhelmingly common path (a tool rarely carries both penalties), and
    ``1 - (1 - x)`` does not round-trip to ``x`` in float, so the short-circuit
    keeps a graph-only ``0.2`` recorded as ``0.2`` rather than
    ``0.19999999999999996``.
    """
    if native <= 0.0:
        return graph
    if graph <= 0.0:
        return native
    return 1.0 - (1.0 - native) * (1.0 - graph)


def penalty_source(native: float, graph: float) -> str:
    """Provenance tag for a composed penalty (one of ``PENALTY_SOURCE_*``).

    Lets #468 replay attribute each candidate's demotion to the native review
    rule, the tool-graph risk signal, or both — the combined ``risk_penalty``
    value alone cannot distinguish a ``0.5`` that is native-only from one that
    is graph-derived.
    """
    if native > 0.0 and graph > 0.0:
        return PENALTY_SOURCE_BOTH
    if graph > 0.0:
        return PENALTY_SOURCE_GRAPH
    if native > 0.0:
        return PENALTY_SOURCE_REVIEW
    return PENALTY_SOURCE_NONE


def derive_query(arguments: dict[str, Any] | None) -> tuple[str, str] | None:
    """Derive the per-call task signal: ``(query, source)`` or ``None``.

    ``_context_query`` — the explicit task text some harnesses attach — wins
    outright. Otherwise fall back to the call's top-level string argument
    values, sorted by key for determinism (dict iteration order is caller
    noise) and capped. No usable signal returns ``None`` and the caller
    skips ranking entirely rather than ranking against an empty query.
    """
    if not arguments:
        return None
    ctx = arguments.get("_context_query")
    if isinstance(ctx, str) and ctx.strip():
        return ctx[:_MAX_QUERY_CHARS], "context_query"
    parts = [
        v.strip()
        for k, v in sorted(arguments.items())
        if not k.startswith("_") and isinstance(v, str) and v.strip()
    ]
    if not parts:
        return None
    return " ".join(parts)[:_MAX_QUERY_CHARS], "args"


def _candidate_document(info: ProxyToolInfo) -> tuple[str, str]:
    """(heading, body) for BM25: name as heading, advertised text as body."""
    schema_text = json.dumps(info.input_schema or {}, sort_keys=True, separators=(",", ":"))
    return info.prefixed_name, f"{info.description} {schema_text[:_MAX_SCHEMA_CHARS]}"


def _graph_facts_for(
    facts: Mapping[str, Mapping[str, Any]], prefixed_name: str
) -> dict[str, Any] | None:
    """Per-record copy of one candidate's graph facts, or ``None`` if absent.

    Copied rather than shared so a record can never alias the manager's
    session-lived map — the selection log serializes on the event loop, but
    the map outlives the call and a shared reference would make the record
    retroactively mutable.
    """
    row = facts.get(prefixed_name)
    return dict(row) if row is not None else None


class ToolRelevanceRanker:
    """Rank advertised tools against a query, deterministically.

    Ties (including the all-zero scores of a query that matches nothing)
    break on the prefixed name, never on upstream discovery order — two
    runs over the same advertised set and query must produce byte-identical
    ``ranked_candidates``.
    """

    def __init__(self, *, top_n: int = 20) -> None:
        self._top_n = top_n
        self._scorer = BM25Scorer()

    def rank(
        self,
        query: str,
        candidates: list[ProxyToolInfo],
        risk_penalties: Mapping[str, float] | None = None,
        risk_penalty_sources: Mapping[str, str] | None = None,
        graph_facts: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Rank *candidates* against *query*; order follows ``final_score``.

        *risk_penalties* maps prefixed names to the already-composed demotion
        (native #465 ``review`` demotion stacked with the #493 tool-graph risk
        via :func:`compose_risk_penalty`); absent tools carry ``0.0`` and the
        math degenerates to plain relevance order. *risk_penalty_sources* maps
        the same names to the provenance tag (:func:`penalty_source`) echoed
        into each record for #468 replay attribution; absent tools record
        :data:`PENALTY_SOURCE_NONE`.

        *graph_facts* maps the same names to the sanitized per-candidate
        tool-graph facts (#469, ``tool_eligibility.parse_graph_facts``) the
        risk score was derived from. Recorded, never scored: nothing here
        touches ``final_score`` — a learned ranker needs the facts as INPUT
        features, and folding them into the score now would be the very
        heuristic #469 exists to replace. Absent tools record ``None``, which
        says "no facts for this tool" (provider off, degraded, or the ref
        missing from the batch) and is not the same as a fact-bearing row.
        """
        if not candidates:
            return []
        penalties = risk_penalties or {}
        sources = risk_penalty_sources or {}
        facts = graph_facts or {}
        sections = [_candidate_document(c) for c in candidates]
        scores = self._scorer.score_sections(query, sections)
        finals = [
            scores[i] * (1.0 - penalties.get(c.prefixed_name, 0.0))
            for i, c in enumerate(candidates)
        ]
        order = sorted(
            range(len(candidates)),
            key=lambda i: (-finals[i], candidates[i].prefixed_name),
        )
        return [
            {
                "tool": candidates[i].prefixed_name,
                "rank": rank,
                "relevance_score": round(scores[i], 6),
                "risk_penalty": round(penalties.get(candidates[i].prefixed_name, 0.0), 6),
                "risk_penalty_source": sources.get(
                    candidates[i].prefixed_name, PENALTY_SOURCE_NONE
                ),
                "final_score": round(finals[i], 6),
                "graph_facts": _graph_facts_for(facts, candidates[i].prefixed_name),
            }
            for rank, i in enumerate(order[: self._top_n], start=1)
        ]

    def cohort_version(
        self,
        risk_penalties: Mapping[str, float],
        risk_penalty_sources: Mapping[str, str],
    ) -> str:
        """The ``ranker_version`` stamp for a call ranked with these maps.

        Read from the full maps, not the ranked (top-n) output: a penalty on a
        candidate cut by ``top_n`` still changed the scoring function. A
        graph-derived component (#493) splits a finer cohort than a
        native-review-only penalty, since it reaches every profile, so graph
        provenance is checked first.
        """
        if any(
            s in (PENALTY_SOURCE_GRAPH, PENALTY_SOURCE_BOTH) for s in risk_penalty_sources.values()
        ):
            return RANKER_VERSION_BM25_GRAPH_RISK
        if any(p > 0.0 for p in risk_penalties.values()):
            return RANKER_VERSION_BM25_RISK
        return RANKER_VERSION_BM25


class ToolRanker(Protocol):
    """What the proxy and the replay harness need from a ranking implementation.

    Implementations are registered in :data:`RANKERS` and constructed with
    ``top_n``. They receive the advertised candidates and the per-candidate
    maps the caller owns, and must treat all of them as read-only: the maps
    outlive the call. ``rank`` returns ``min(top_n, len(candidates))``
    records (an empty list is recorded as an unranked call) with exactly the
    :class:`ToolRelevanceRanker` key set, one per distinct candidate, in rank
    order, carrying no query text. ``cohort_version`` returns one of the
    stamps the implementation declares in :data:`RANKER_COHORTS`.

    Nothing checks these rules at runtime. Implementations are in-repo code
    in a closed registry (the config value is a ``Literal`` of its names),
    not plugins, and in-process code could get past any runtime wrapper. The
    rules are a contract test run against every :data:`RANKERS` entry
    (``tests/test_tool_relevance.py``), so registering an implementation
    puts it under that test.
    """

    def rank(
        self,
        query: str,
        candidates: list[ProxyToolInfo],
        risk_penalties: Mapping[str, float] | None = None,
        risk_penalty_sources: Mapping[str, str] | None = None,
        graph_facts: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]: ...

    def cohort_version(
        self,
        risk_penalties: Mapping[str, float],
        risk_penalty_sources: Mapping[str, str],
    ) -> str: ...


RANKER_BM25 = "bm25"

# Name → implementation. The names must equal the values the
# ``ToolRelevanceConfig.ranker`` Literal admits (pinned by a test).
RANKERS: dict[str, Callable[..., ToolRanker]] = {RANKER_BM25: ToolRelevanceRanker}

# Name → the ``ranker_version`` stamps that implementation may emit. Sets are
# disjoint across implementations and never contain the selection log's
# unranked ``v0-passthrough`` default (pinned by a test).
RANKER_COHORTS: dict[str, frozenset[str]] = {
    RANKER_BM25: frozenset(
        (RANKER_VERSION_BM25, RANKER_VERSION_BM25_RISK, RANKER_VERSION_BM25_GRAPH_RISK)
    ),
}


def make_ranker(name: str, *, top_n: int) -> ToolRanker:
    """Construct the implementation registered as *name*."""
    try:
        factory = RANKERS[name]
    except KeyError:
        raise ValueError(f"unknown tool-relevance ranker: {name!r}") from None
    return factory(top_n=top_n)


def build_candidate_features(
    query: str, query_source: str, ranked: list[dict[str, Any]]
) -> dict[str, Any]:
    """Assemble the ``candidate_features`` object for the selection event.

    Carries the query only as a char count + source tag — the raw text never
    enters the telemetry record, and neither does a digest of it: an unkeyed
    hash of a short query lets anyone holding the log confirm a guess offline
    (#1381, selection-log schema v2).
    """
    return {
        "query_source": query_source,
        "query_chars": len(query),
        "ranked_candidates": ranked,
    }

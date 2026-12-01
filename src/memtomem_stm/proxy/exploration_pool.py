"""Which ranked candidates an exploration policy may ever try (#470 safety slice).

#470 plans a contextual bandit over the eligible tool set whose exploration is
confined to low-risk candidates: "no candidate with DENY-adjacent paths, drift,
or high ``risk_score`` ever enters the exploration pool". This module is that
confinement and nothing else — a pure predicate over the rows
:meth:`~memtomem_stm.proxy.tool_relevance.ToolRelevanceRanker.rank` emits. It
chooses nothing, has no exploration rate, reads no config and is not called
from the proxy yet; the bandit, its reward and its off-policy evaluation stay
in #470, gated on the learned ranker (#469). Which candidates count as
*near-equal* is deliberately not decided here either: that window belongs on
the score the bandit will rank by, which does not exist yet.

**Fail closed.** A candidate is admitted only when every check below passes on
its sanitized ``graph_facts`` row (``tool_eligibility.sanitize_graph_facts_row``).
Each check names the exact value that passes, so ``None`` — the sanitizer's
"unknown" — fails wherever a value is required. Two checks are the
exceptions: ``classification`` must be present and ``None`` (that *is* the
clean value), and one annotation hint may be ``None`` when the other qualifies
(check 8). The first failing check, in this order, is the candidate's exclusion
reason:

1. ``no_graph_facts`` — no facts row: risk unknown is not risk low.
2. ``not_allowed`` — ``found``/``permitted`` not ``True``, or ``verdict`` not
   ``"ALLOW"``.
3. ``deny_adjacent`` — ``deny_path_count`` not exactly ``0``, or any
   ``classification``.
4. ``drift`` — ``is_drifted``, ``is_unmapped`` or ``ambiguous`` not exactly
   ``False``.
5. ``high_risk`` — ``risk_score`` missing, non-finite, negative, or above the
   caller's ceiling.
6. ``review_demoted`` — ``risk_penalty_source`` is not exactly ``"none"`` or
   ``"graph"``: the ranker recorded a native review demotion (``review`` or
   ``review+graph``), or the provenance is missing or a value this version does
   not know, which cannot be told apart from one.
7. ``unbacked_edges`` — ``has_unbacked_edges`` not exactly ``False``.
8. ``maybe_destructive`` — the pair (``read_only_hint``, ``destructive_hint``)
   is not one of four exact pairs: ``(True, None)``, ``(True, False)``,
   ``(None, False)``, ``(False, False)``. Both keys must be present and each
   value a real ``bool`` or ``None``; anything else — ``1``, ``"true"``, a
   missing key — is excluded rather than read for truthiness.
   This follows MCP annotation semantics: an absent ``destructiveHint`` means
   the tool *may* be destructive, and toolgraph leaves every hint ``None`` for a
   tool that sent no annotations — so an unannotated tool never enters the pool.
   A contradictory ``read_only_hint: true`` with ``destructive_hint: true`` is
   excluded, the same reading as the proxy's timeout-retry gate
   (``ProxyManager._tool_idempotent_for_retry``). ``open_world_hint`` and
   ``idempotent_hint`` do not gate.

The verdict is over the rows supplied, as supplied: tools the ranker cut at
``top_n`` are never seen and so never admitted. Bundle mode admits nothing, by
design: a bundle bind records a risk-only row for a bound tool, which fails
check 2, and no row at all for an unmapped or drifted one, which fails check 1.

**Preconditions for a live caller.** The predicate trusts the facts it is
handed; these producer gaps are not visible from a row and must be closed
before anything acts on the pool:

1. *Unique graph refs.* ``parse_graph_features`` keeps the last row of a
   repeated ref, so a DENY row followed by a clean one reaches here clean; the
   consult cache stores that collapsed map, so entries written before a fix
   must be invalidated too.
2. *Facts bound to the current contract.* Stdio facts are keyed by
   ``(server, original_name)`` from the startup consult; a same-name schema
   change after a refresh keeps the old ``is_drifted: false``.
3. *Review demotion only as recorded.* Check 6 sees penalty provenance, not the
   eligibility flags: with ``review_risk_penalty: 0`` or the ``explore`` profile
   a flagged tool is tagged ``none``/``graph``.
4. *A current eligibility verdict.* ``eligible_tools`` and ``rank_features`` are
   separate calls; a tool the graph rejected can still be advertised under
   ``explore`` with a clean-looking rank row.
5. *Malformed or missing values read as unknown.* The sanitizer maps a
   non-string ``classification``, or an omitted one, to ``None`` — the clean
   value for check 3 — and maps a non-bool annotation hint (``"true"``, ``1``)
   to ``None``, which check 8 accepts beside a qualifying companion hint. The
   presence and type tests here only catch rows that bypassed the sanitizer.
6. *An actual DENY-path list.* The sanitizer falls back to a supplied
   ``deny_path_count`` when ``deny_paths`` is not a list, so an upstream row
   carrying only ``deny_path_count: 0`` reads as "no DENY paths".
7. *One contract per candidate.* The stdio bind fans one graph ref out to every
   local ``(server, name)`` sharing it, so two servers with the same tool name
   and different contracts inherit one row.
8. *Annotation claims are the server's own.* Toolgraph copies the hints from
   the crawl, so check 8 passes on an upstream server's word that its tool is
   read-only or non-destructive. Acting on the pool needs those claims to come
   from a trusted source or to be verified independently.

**The audit payload.** :class:`ExplorationPoolDecision` accounts for every input
row exactly once — admitted, excluded with one reason, or malformed by index —
and carries only each row's ``tool`` value, input indexes and the codes above.
Fed from the ranker, ``tool`` is STM's own prefixed name, so the payload holds no
query text and no graph-authored strings; a caller that supplies other rows has
their ``tool`` strings copied verbatim.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from memtomem_stm.proxy.tool_eligibility import finite_risk_score
from memtomem_stm.proxy.tool_relevance import PENALTY_SOURCE_GRAPH, PENALTY_SOURCE_NONE
from memtomem_stm.utils.numeric import finite_number

REASON_NO_GRAPH_FACTS = "no_graph_facts"
REASON_NOT_ALLOWED = "not_allowed"
REASON_DENY_ADJACENT = "deny_adjacent"
REASON_DRIFT = "drift"
REASON_HIGH_RISK = "high_risk"
REASON_REVIEW_DEMOTED = "review_demoted"
REASON_UNBACKED_EDGES = "unbacked_edges"
REASON_MAYBE_DESTRUCTIVE = "maybe_destructive"

# Check order: a candidate's reason is the first entry that excludes it.
EXCLUSION_REASONS: tuple[str, ...] = (
    REASON_NO_GRAPH_FACTS,
    REASON_NOT_ALLOWED,
    REASON_DENY_ADJACENT,
    REASON_DRIFT,
    REASON_HIGH_RISK,
    REASON_REVIEW_DEMOTED,
    REASON_UNBACKED_EDGES,
    REASON_MAYBE_DESTRUCTIVE,
)

# Allowlist, not denylist: provenance that is missing or new to this version
# may hide a review demotion, so only the two tags without one pass.
_CLEAN_SOURCES = frozenset({PENALTY_SOURCE_NONE, PENALTY_SOURCE_GRAPH})

# (read_only_hint, destructive_hint) pairs that declare a non-destructive tool:
# read-only without a contradicting destructive claim, or explicitly
# non-destructive. Matched only after both values are checked to be a real
# bool or None, since ``(1, None) in`` this set is true by equality.
_SAFE_HINT_PAIRS = frozenset({(True, None), (True, False), (None, False), (False, False)})


@dataclass(frozen=True)
class ExplorationPoolDecision:
    """Every input row accounted for once.

    ``pool`` holds admitted names in input order; ``exclusions`` maps each other
    well-formed name to its reason; ``malformed_rows`` holds the input indexes
    of rows that are not a mapping, have no non-empty string ``tool``, or share
    their ``tool`` with another row — every occurrence, so a duplicated name is
    never both admitted and excluded. Names are unique across ``pool`` and
    ``exclusions``, and together with ``malformed_rows`` they cover each input
    index exactly once.
    """

    pool: tuple[str, ...]
    exclusions: dict[str, str]
    malformed_rows: tuple[int, ...]


def exploration_pool(ranked: Sequence[object], *, max_risk_score: float) -> ExplorationPoolDecision:
    """Split ranked rows into the exploration pool and its audited exclusions.

    *max_risk_score* is the inclusive ceiling on the graph ``risk_score``, a
    real number in ``[0, 1)``; anything else is a caller bug and raises
    ``ValueError``. Malformed rows of plain data — what the ranker or a JSON
    decoder produces — never raise: they are upstream data, not caller bugs.
    """
    ceiling = finite_number(max_risk_score)
    if ceiling is None or not 0.0 <= ceiling < 1.0:
        raise ValueError(f"max_risk_score must be a real number in [0, 1), got {max_risk_score!r}")

    names: list[str | None] = [_row_name(row) for row in ranked]
    counts: dict[str, int] = {}
    for name in names:
        if name is not None:
            counts[name] = counts.get(name, 0) + 1

    pool: list[str] = []
    exclusions: dict[str, str] = {}
    malformed: list[int] = []
    for index, (row, name) in enumerate(zip(ranked, names, strict=True)):
        if name is None or counts[name] > 1:
            malformed.append(index)
            continue
        assert isinstance(row, Mapping)
        reason = _exclusion_reason(row, ceiling)
        if reason is None:
            pool.append(name)
        else:
            exclusions[name] = reason
    return ExplorationPoolDecision(
        pool=tuple(pool), exclusions=exclusions, malformed_rows=tuple(malformed)
    )


def _row_name(row: object) -> str | None:
    if not isinstance(row, Mapping):
        return None
    name = row.get("tool")
    # ``type() is str``, not ``isinstance``: a ``str`` subclass can make itself
    # unhashable, and the name is used as a dict key.
    return name if type(name) is str and name else None


def _exclusion_reason(row: Mapping[str, Any], ceiling: float) -> str | None:
    facts = row.get("graph_facts")
    if not isinstance(facts, Mapping):
        return REASON_NO_GRAPH_FACTS
    if (
        facts.get("found") is not True
        or facts.get("verdict") != "ALLOW"
        or facts.get("permitted") is not True
    ):
        return REASON_NOT_ALLOWED
    deny_count = facts.get("deny_path_count")
    if (
        isinstance(deny_count, bool)
        or not isinstance(deny_count, int)
        or deny_count != 0
        # A missing key is not the explicit ``None`` the sanitizer always writes.
        or "classification" not in facts
        or facts["classification"] is not None
    ):
        return REASON_DENY_ADJACENT
    if (
        facts.get("is_drifted") is not False
        or facts.get("is_unmapped") is not False
        or facts.get("ambiguous") is not False
    ):
        return REASON_DRIFT
    score = finite_risk_score(facts.get("risk_score"))
    if score is None or score < 0.0 or score > ceiling:
        return REASON_HIGH_RISK
    source = row.get("risk_penalty_source")
    # Exactly ``str`` first: an unhashable value — a ``str`` subclass included —
    # would make the set lookup raise.
    if type(source) is not str or source not in _CLEAN_SOURCES:
        return REASON_REVIEW_DEMOTED
    if facts.get("has_unbacked_edges") is not False:
        return REASON_UNBACKED_EDGES
    if "read_only_hint" not in facts or "destructive_hint" not in facts:
        return REASON_MAYBE_DESTRUCTIVE
    hints = (facts["read_only_hint"], facts["destructive_hint"])
    if any(h is not None and type(h) is not bool for h in hints):
        return REASON_MAYBE_DESTRUCTIVE
    if hints not in _SAFE_HINT_PAIRS:
        return REASON_MAYBE_DESTRUCTIVE
    return None

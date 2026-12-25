"""Compression auto-tuner: analyse proxy metrics and produce per-tool
tuning recommendations.

Read-only analysis — does not modify config or data stores.  Agents
(or operators) inspect recommendations via ``stm_tuning_recommendations``
and apply them with ``mms tune --apply`` (or edit ``stm_proxy.json``
manually).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from memtomem_stm.proxy.compression_feedback_store import CompressionFeedbackStore
from memtomem_stm.proxy.config import (
    CompressionStrategy,
    ProxyConfig,
    TokenEstimationMode,
    effective_compression_pair,
    effective_delivery_format,
    effective_max_result_chars,
    effective_token_estimation_mode,
)
from memtomem_stm.proxy.metrics_store import MetricsStore

# ── Thresholds ──────────────────────────────────────────────────────────

MIN_CALLS = 5
"""Minimum calls before producing any recommendation for a tool."""

HIGH_CONFIDENCE_CALLS = 20
MEDIUM_CONFIDENCE_CALLS = 10

VIOLATION_RATE_THRESHOLD = 0.15
"""Recommend budget increase when violation_rate exceeds this."""

OVER_GENEROUS_RATIO = 0.95
"""Recommend budget decrease when avg_ratio stays above this."""

STRATEGY_PIN_THRESHOLD = 0.80
"""Recommend pinning strategy when one dominates above this fraction."""

MIN_FEEDBACK_REPORTS = 3
"""Feedback reports needed before their dominant kind informs a recommendation."""

FEEDBACK_EXAMPLE_BUDGET = 16000
"""Smallest budget the missing-example heuristic recommends."""

SETTABLE_STRATEGIES = frozenset(s.value for s in CompressionStrategy)
"""Labels a ``compression`` key accepts.

The metrics column records the strategy a call *ran under*, which is not
always one of these: a degraded call records the path it took
(``hybrid→progressive_fallback``). Recommending one of those would be advice
no config can accept. ``get_tool_profiles`` now folds a degradation label back
onto the strategy AUTO selected (#937), so this guard no longer carries that
exclusion on its own. It stays the last word: the store records whatever string
a writer hands it, so a base the fold did not anticipate reaches here as a
recommendation candidate and must not become one.
"""


# ── Data types ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ToolProfile:
    server: str
    tool: str
    call_count: int
    violation_count: int
    violation_rate: float
    avg_ratio: float | None
    p95_original_chars: int
    auto_dominant_strategy: str | None
    error_count: int
    auto_dominant_strategy_count: int = 0
    auto_strategy_count: int = 0
    ratio_count: int = 0
    """Calls ``avg_ratio`` is averaged over — non-error, non-empty-cleaned, and
    recorded on the ``initial_response_v1`` accounting basis (#1039)."""
    feedback_count: int = 0
    feedback_dominant_kind: str | None = None

    @property
    def auto_dominant_strategy_share(self) -> float:
        """Fraction of AUTO's own resolutions that chose ``auto_dominant_strategy``.

        Numerator and denominator both count calls the AUTO selector decided,
        so this measures how consistently those calls land on one strategy —
        the only thing a pin can be judged against. Calls that ran under a
        pin, and calls whose provenance was never recorded, are in neither
        (#933). It measures selection, not outcome: a call that degraded still
        counts for the strategy AUTO chose, because the store groups by the
        label's pre-arrow base (#937). Reading the post-degradation label
        instead split one strategy across its fallback labels and scored a
        perfectly consistent tool by its degradation rate.
        """
        if self.auto_strategy_count <= 0:
            return 0.0
        return self.auto_dominant_strategy_count / self.auto_strategy_count


@dataclass(frozen=True, slots=True)
class TuningAction:
    field: str  # "max_result_chars" | "compression" | "retention_floor"
    current: str | None
    recommended: str
    reason: str


@dataclass(frozen=True, slots=True)
class TuningRecommendation:
    server: str
    tool: str
    confidence: str  # "high" | "medium" | "low"
    actions: list[TuningAction] = field(default_factory=list)


# ── Tuner ───────────────────────────────────────────────────────────────


class CompressionTuner:
    """Analyse accumulated metrics and produce per-tool tuning recommendations.

    Instantiate on-demand (lightweight); call :meth:`analyze` or
    :meth:`get_profiles` as needed.  Thread-safe as long as the
    underlying stores are (they use internal locks).
    """

    def __init__(
        self,
        metrics_store: MetricsStore,
        feedback_store: CompressionFeedbackStore | None = None,
        config: ProxyConfig | None = None,
    ) -> None:
        self._metrics = metrics_store
        self._feedback = feedback_store
        self._config = config

    # -- public API -------------------------------------------------------

    def get_profiles(
        self, since_seconds: float = 86400.0, tool_filter: str | None = None
    ) -> list[ToolProfile]:
        raw = self._metrics.get_tool_profiles(since_seconds=since_seconds)
        feedback = (
            self._feedback.get_tool_feedback_summary(since_seconds=since_seconds)
            if self._feedback
            else {}
        )

        profiles: list[ToolProfile] = []
        for r in raw:
            fb = feedback.get((r["server"], r["tool"]), {})
            fb_total = fb.get("total", 0)
            fb_kinds = fb.get("by_kind", {})
            fb_dominant = max(fb_kinds, key=fb_kinds.get) if fb_kinds else None
            call_count = r["call_count"]
            violation_count = r["violation_count"]
            profiles.append(
                ToolProfile(
                    server=r["server"],
                    tool=r["tool"],
                    call_count=call_count,
                    violation_count=violation_count,
                    violation_rate=(violation_count / call_count if call_count > 0 else 0.0),
                    avg_ratio=r["avg_ratio"],
                    p95_original_chars=r["p95_original_chars"],
                    auto_dominant_strategy=r["auto_dominant_strategy"],
                    error_count=r["error_count"],
                    auto_dominant_strategy_count=r["auto_dominant_strategy_count"],
                    auto_strategy_count=r["auto_strategy_count"],
                    ratio_count=r["ratio_count"],
                    feedback_count=fb_total,
                    feedback_dominant_kind=fb_dominant,
                )
            )
        if tool_filter is not None:
            profiles = [profile for profile in profiles if profile.tool == tool_filter]
        return profiles

    def analyze(
        self,
        since_seconds: float = 86400.0,
        tool_filter: str | None = None,
    ) -> list[TuningRecommendation]:
        profiles = self.get_profiles(since_seconds=since_seconds, tool_filter=tool_filter)
        return self.analyze_profiles(profiles)

    def analyze_profiles(self, profiles: list[ToolProfile]) -> list[TuningRecommendation]:
        recommendations: list[TuningRecommendation] = []
        for p in profiles:
            if p.call_count < MIN_CALLS:
                continue

            actions, evidence = self._analyze_profile(p)
            if not actions:
                continue

            confidence = _confidence(evidence)
            recommendations.append(
                TuningRecommendation(
                    server=p.server,
                    tool=p.tool,
                    confidence=confidence,
                    actions=actions,
                )
            )
        return recommendations

    # -- heuristics -------------------------------------------------------

    def _analyze_profile(self, p: ToolProfile) -> tuple[list[TuningAction], int]:
        """Actions for this tool, and the observation count to label them with.

        The confidence label covers the whole recommendation, so it is the
        smallest population any emitted action rests on — the weakest link,
        since one label speaks for every action under it. H1 reads all calls;
        H2 the rows ``avg_ratio`` is averaged over, H3 the calls AUTO resolved,
        H4 the feedback reports, each of which can be far fewer than
        ``call_count``. A heuristic that narrows the label also
        states its population in its reason, so the report says what the
        number is over rather than leaving the label to carry it alone.
        """
        actions: list[TuningAction] = []
        evidence = p.call_count
        current_max, token_governed = self._current_budget(p.server, p.tool)
        current_strategy = self._current_strategy(p.server, p.tool)
        # These recommendations write a per-tool character budget. Neither
        # passthrough nor explicit progressive delivery consumes it (#1042).
        # Consult current configuration: the samples may predate a strategy edit.
        budget_applies = not token_governed and current_strategy not in ("none", "progressive")
        # Structured progressive delivery does read it: the budget caps the
        # serialized frames, the first one before optional supplements (#1239).
        # Only H4 may advise on that cap. H1 rests on violations, which an
        # explicitly progressive call never records, so it would fire only on
        # rows from an earlier strategy. H2's ratio leaves out every call that
        # produced a frame, so its "responses fit" is measured on the calls the
        # budget did not shape, and its reduction would shrink frames it never
        # saw. H4 rests on agent reports, and its raise takes effect wherever
        # the cap binds, as it can on heavily JSON-escaped text. Whether the cap
        # or ``progressive.chunk_size`` binds depends on the payload, so a raise
        # can leave the first frame unchanged; tune cannot tell from a profile.
        feedback_budget_applies = budget_applies or (
            not token_governed
            and current_strategy == "progressive"
            and self._current_delivery_format(p.server, p.tool) == "structured"
        )

        # H1: High violation rate → increase budget
        if p.violation_rate > VIOLATION_RATE_THRESHOLD and budget_applies:
            recommended = max(
                int(p.p95_original_chars * 0.8),
                (current_max or 8000) + 2000,
            )
            if current_max is None or recommended > current_max:
                actions.append(
                    TuningAction(
                        field="max_result_chars",
                        current=str(current_max) if current_max else None,
                        recommended=str(recommended),
                        reason=(
                            f"violation rate {p.violation_rate:.0%} "
                            f"(p95 response {p.p95_original_chars} chars)"
                        ),
                    )
                )

        # Reports that examples are missing contradict "responses nearly
        # always fit", whether or not H4 below still has a raise to offer: a
        # budget that already covers p95 leaves H4 silent, and the reduction
        # would then be the only budget advice left.
        missing_example_reported = (
            p.feedback_count >= MIN_FEEDBACK_REPORTS
            and p.feedback_dominant_kind == "missing_example"
        )

        # H2: Over-generous budget → reduce budget
        if (
            p.avg_ratio is not None
            and p.avg_ratio > OVER_GENEROUS_RATIO
            and p.violation_count == 0
            and budget_applies
            and not missing_example_reported
        ):
            recommended = max(
                int(p.p95_original_chars * 1.1),
                1000,
            )
            if current_max and recommended < current_max:
                actions.append(
                    TuningAction(
                        field="max_result_chars",
                        current=str(current_max),
                        recommended=str(recommended),
                        reason=(
                            f"avg ratio {p.avg_ratio:.2f} over {p.ratio_count} "
                            f"classified of {p.call_count} calls — responses nearly "
                            "always fit, budget can be reduced to save context"
                        ),
                    )
                )
                # The average is over the non-error calls that recorded a
                # cleaned length on the classified accounting basis; the rest
                # contributed nothing to the number this advice rests on
                # (#934, #1039).
                evidence = min(evidence, p.ratio_count)

        # H3: Strategy pinning — one settable strategy runs on > 80% of the
        # calls AUTO resolved. Every count here is over that population:
        # the advice is "AUTO keeps reaching the same answer, so state it and
        # skip the detection", which a call that ran under a pin is no evidence
        # for (#933) — it never ran detection, and its label attests the pin.
        # The volume gate counts that same population, as the share does: one
        # AUTO call among nine pinned ones otherwise reports a 100% share.
        # A call that degraded counts for the strategy AUTO chose, not the
        # path it ended on (#937): the pin skips the detection step, not the
        # ladder, so the ratio guard still runs and still degrades under it and
        # the pinned tool's compression outcome is what it is today. (It is not
        # invisible: the pin changes the compression cache fingerprint and the
        # provenance a row records.)
        if (
            p.auto_dominant_strategy
            and p.auto_dominant_strategy != "none"
            and p.auto_dominant_strategy in SETTABLE_STRATEGIES
            and p.auto_strategy_count >= MEDIUM_CONFIDENCE_CALLS
            and p.auto_dominant_strategy_share > STRATEGY_PIN_THRESHOLD
        ):
            current_strat = self._current_strategy(p.server, p.tool)
            # The rows say AUTO ran; the config says whether it still does. A
            # tool pinned since those calls were made needs no pin, and the
            # window can outlive the change either way (#933).
            if current_strat in ("auto", None) and p.auto_dominant_strategy != "auto":
                actions.append(
                    TuningAction(
                        field="compression",
                        current=current_strat,
                        recommended=p.auto_dominant_strategy,
                        reason=(
                            f"AUTO chose {p.auto_dominant_strategy} on "
                            f"{p.auto_dominant_strategy_count} of "
                            f"{p.auto_strategy_count} calls it resolved "
                            f"({p.auto_dominant_strategy_share:.1%}) — "
                            "pin to skip detection overhead"
                        ),
                    )
                )
                evidence = min(evidence, p.auto_strategy_count)

        # H4: Feedback-driven — dominant kind informs strategy
        if p.feedback_count >= MIN_FEEDBACK_REPORTS and p.feedback_dominant_kind:
            fb_action = _feedback_recommendation(p, current_max)
            # Its "missing_example" branch recommends a budget, so it is subject
            # to the same token rule as H1/H2 (``_current_budget``: a token
            # budget the per-tool ``max_result_chars`` that ``--apply`` writes
            # cannot be judged against), and to their strategy rule except for
            # structured progressive (above). Its ``compression``
            # recommendation is unaffected.
            if fb_action and (fb_action.field != "max_result_chars" or feedback_budget_applies):
                actions.append(fb_action)
                # Its reason reports the feedback count, and that is what it
                # rests on: three reports against twenty-five calls are three
                # observations, not twenty-five (#934).
                evidence = min(evidence, p.feedback_count)

        return actions, evidence

    # -- config lookups ---------------------------------------------------

    def _current_budget(self, server: str, tool: str) -> tuple[int | None, bool]:
        """The char budget this tool's calls run under, and whether tokens rule.

        Must match what the proxy resolves (#926). Reading the nominal
        ``max_result_chars`` saw a server's own default where calls ran under
        the model-aware global, so H1 could "increase" a budget to less than it
        already was, and H2 "reduce" it to more.

        The flag is true when tokens rule in a way a per-tool
        ``max_result_chars`` cannot be judged against, and every budget
        heuristic skips then:

        - A PER-TOOL token budget outranks the field being written, so the
          advice would be an edit with no effect.
        - An inherited server token budget under ``unicode`` estimation derives
          each response's char budget from that response, so the returned
          number is not the budget calls ran under. The write clears the token
          budget, and a "raise" from the nominal value can cut the budget a
          long response actually had.

        An inherited server token budget under ``static`` estimation does not
        count: it converts to this fixed char budget, and the per-tool write
        supersedes it.
        """
        if not self._config:
            return None, False
        srv = self._config.upstream_servers.get(server)
        if not srv:
            return None, False
        override = srv.tool_overrides.get(tool)
        max_chars, token_budget = effective_max_result_chars(srv, override, self._config)
        if token_budget is None:
            return max_chars, False
        if override is not None and override.max_result_tokens is not None:
            return max_chars, True
        mode = effective_token_estimation_mode(srv, override, self._config)
        return max_chars, mode == TokenEstimationMode.UNICODE

    def _current_delivery_format(self, server: str, tool: str) -> str | None:
        """The delivery format this tool's calls run under, tool → server → global."""
        if not self._config:
            return None
        srv = self._config.upstream_servers.get(server)
        if not srv:
            return None
        return effective_delivery_format(srv, srv.tool_overrides.get(tool), self._config)

    def _current_strategy(self, server: str, tool: str) -> str | None:
        """The strategy this tool's calls actually run under.

        Must match what the proxy resolves, global default included (#926).
        Stopping at the per-server field read a server that omits
        ``compression`` as ``auto``, so H3 below would tell an operator who
        pinned a strategy globally to pin the one they already had — with a
        reason claiming AUTO was resolving at runtime, which it was not.
        """
        if not self._config:
            return None
        srv = self._config.upstream_servers.get(server)
        if not srv:
            return None
        override = srv.tool_overrides.get(tool)
        compression, _ = effective_compression_pair(srv, override, self._config)
        return compression.value


# ── helpers ─────────────────────────────────────────────────────────────


def _confidence(observations: int) -> str:
    """Label a recommendation by how many observations it rests on.

    Not always calls: an H4 recommendation rests on feedback reports, and an
    H2 one on the calls that contributed to ``avg_ratio``. The thresholds are
    shared because the label answers the same question in each case — how much
    the number stated in the reason carries.
    """
    if observations >= HIGH_CONFIDENCE_CALLS:
        return "high"
    if observations >= MEDIUM_CONFIDENCE_CALLS:
        return "medium"
    return "low"


def _feedback_recommendation(p: ToolProfile, current_max: int | None) -> TuningAction | None:
    kind = p.feedback_dominant_kind
    if kind == "truncated":
        return TuningAction(
            field="compression",
            current=None,
            recommended="hybrid",
            reason=(
                f"{p.feedback_count} feedback reports, dominant kind "
                f'"{kind}" — switch to hybrid to preserve structure'
            ),
        )
    if kind == "missing_metadata":
        return TuningAction(
            field="compression",
            current=None,
            recommended="extract_fields",
            reason=(
                f"{p.feedback_count} feedback reports, dominant kind "
                f'"{kind}" — switch to extract_fields for metadata preservation'
            ),
        )
    if kind == "missing_example":
        recommended = max(p.p95_original_chars, FEEDBACK_EXAMPLE_BUDGET)
        # The advice is a raise. Against a budget already at or above it, the
        # per-tool write would cut the budget the reports say is too small.
        if current_max is not None and recommended <= current_max:
            return None
        return TuningAction(
            field="max_result_chars",
            current=str(current_max) if current_max else None,
            recommended=str(recommended),
            reason=(
                f"{p.feedback_count} feedback reports, dominant kind "
                f'"{kind}" — increase budget to preserve examples'
            ),
        )
    return None


# ── formatting ──────────────────────────────────────────────────────────


def format_recommendations(
    recs: list[TuningRecommendation],
    profiles: list[ToolProfile],
    since_hours: float,
) -> str:
    """Format recommendations as a human-readable text report."""
    total_calls = sum(p.call_count for p in profiles)
    window = f"{since_hours:.0f}h window" if math.isfinite(since_hours) else "all retained rows"
    lines = [
        f"Tuning Recommendations ({window}, {total_calls} calls, {len(profiles)} tools analyzed)",
        "=" * 60,
    ]

    if not recs:
        lines.append("\nNo recommendations.")
        return "\n".join(lines)

    for rec in recs:
        profile = next(
            (p for p in profiles if p.server == rec.server and p.tool == rec.tool),
            None,
        )
        lines.append(
            f"\n{rec.server}/{rec.tool}  "
            f"[{rec.confidence.upper()} confidence"
            f"{f', {profile.call_count} calls' if profile else ''}]"
        )
        if profile:
            lines.append(
                f"  Violation rate: {profile.violation_rate:.1%} "
                f"({profile.violation_count}/{profile.call_count})"
            )
            if profile.avg_ratio is not None:
                lines.append(
                    f"  Avg compression ratio: {profile.avg_ratio:.2f} "
                    f"({profile.ratio_count} classified calls)"
                )
        for a in rec.actions:
            current = a.current or "default"
            lines.append(f"  -> {a.field}: {current} -> {a.recommended}")
            lines.append(f"     {a.reason}")

    return "\n".join(lines)

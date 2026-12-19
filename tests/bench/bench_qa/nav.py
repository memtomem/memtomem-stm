"""Navigation bench for structured delivery.

Question: on a lookup-style markdown document that is far over the response
budget, does a reader reach a given evidence span within a fixed call and
character budget more often by reading the progressive chunks in order (arm
``P``) or by choosing sections from a TOC (``S`` = selective, ``H`` = hybrid
with a TOC tail)? The verdict counts reach inside the budget only; how much
sooner or later an arm got there when both reached is reported beside it
(``shared_hits``) and does not enter the verdict.

Everything here works on the structured delivery wire shape, because its
envelopes carry source offsets: reach is decided by whether the union of the
source ranges a reader has been shown covers the span, never by searching the
delivered text for it. Every range is checked against the cleaned source
before it is trusted (:func:`validate`), so an offset that points somewhere
else fails the run instead of scoring it.

Rules that decide the result are fixed here, before any measurement:

* every call goes through the production renderers (``to_call_tool_result``
  for the proxied call, ``_continuation_result`` and ``error_result`` for
  continuations), and cost is the rendered text characters of those results;
* a reader's action sequence depends only on the question and what it has
  been shown — it never stops because the answer appeared. Reach is scored
  afterwards on the earliest prefix of the sequence that covers the span;
* reach counts only inside ``CALL_CAP`` calls and ``COST_CAP`` cumulative
  rendered characters (reach without the cost cap is reported beside it);
* :func:`arm_verdict` and :func:`overall_verdict` are the whole decision.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from memtomem_stm.proxy._fastmcp_compat import to_call_tool_result
from memtomem_stm.proxy.compression import SelectiveCompressor
from memtomem_stm.proxy.config import (
    CompressionStrategy,
    ProgressiveConfig,
    ProxyConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.delivery import DeliveryError, error_result, wire_json
from memtomem_stm.proxy.manager import ProxyManager, UpstreamConnection
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.server import _continuation_result

from .runner import latest_metrics_row, make_tool_result

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "nav"

# The three observed documentation upstreams and the server default all use 8000.
MAX_RESULT_CHARS = 8000
MIN_RETENTION = 0.65
CALL_CAP = 3
COST_CAP = 12_000

ARMS: dict[str, CompressionStrategy] = {
    "P": CompressionStrategy.PROGRESSIVE,
    "S": CompressionStrategy.SELECTIVE,
    "H": CompressionStrategy.HYBRID,
}
TOC_KINDS = frozenset({"selective", "hybrid"})

_SERVER = "fake"
_TOOL = "doc"


class NavMismatch(AssertionError):
    """A delivered range does not point at the text the bench scores against."""


class NotProgressive(NavMismatch):
    """The first response was not progressive, so there is no read-through.

    A document whose cleaned text fits the budget comes back whole; callers
    that only need to skip short documents catch this one case.
    """


# ---------------------------------------------------------------------------
# Manager and calls
# ---------------------------------------------------------------------------


def make_nav_manager(
    tmp_path: Path,
    strategy: CompressionStrategy,
    *,
    delivery_format: str = "structured",
) -> tuple[ProxyManager, AsyncMock, MetricsStore]:
    """A fresh manager, store and fake upstream for one reader's sequence."""
    store = MetricsStore(tmp_path / "proxy_metrics.db")
    store.initialize()
    server_cfg = UpstreamServerConfig(
        prefix=_SERVER,
        compression=strategy,
        max_result_chars=MAX_RESULT_CHARS,
        max_retries=0,
        reconnect_delay_seconds=0.0,
        delivery_format=delivery_format,  # type: ignore[arg-type]
    )
    proxy_cfg = ProxyConfig(
        config_path=tmp_path / "proxy.json",
        upstream_servers={_SERVER: server_cfg},
        min_result_retention=MIN_RETENTION,
    )
    mgr = ProxyManager(proxy_cfg, TokenTracker(metrics_store=store))
    session = AsyncMock()
    mgr._connections[_SERVER] = UpstreamConnection(
        name=_SERVER, config=server_cfg, session=session, tools=[]
    )
    return mgr, session, store


@dataclass(frozen=True)
class Response:
    """One rendered MCP result, decoded from ``json.loads(text)["stm"]``."""

    kind: str  # progressive | selective | hybrid | selection | error | plain
    payload: dict[str, Any]
    text_chars: int
    serialized_chars: int

    @property
    def error_code(self) -> str | None:
        return self.payload.get("code") if self.kind == "error" else None


def decode(result: Any) -> Response:
    texts = [b.text for b in result.content if getattr(b, "type", None) == "text"]
    text_chars = sum(len(t) for t in texts)
    serialized = len(wire_json(result))
    stm: Any = None
    if len(texts) == 1:
        try:
            doc = json.loads(texts[0])
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            stm = doc.get("stm")
    if not isinstance(stm, dict) or not isinstance(stm.get("payload"), dict):
        return Response("plain", {}, text_chars, serialized)
    return Response(str(stm.get("kind")), stm["payload"], text_chars, serialized)


async def first_call(mgr: ProxyManager, session: AsyncMock, raw: str) -> Response:
    session.call_tool.return_value = make_tool_result(raw)
    return decode(to_call_tool_result(await mgr.call_tool(_SERVER, _TOOL, {})))


def continuation(call: Callable[[], str]) -> Response:
    """Run a continuation the way the ``stm_proxy_*`` tools do, structured format."""
    try:
        return decode(_continuation_result(call(), "structured"))
    except DeliveryError as exc:
        return decode(error_result(exc.code, str(exc)))


# ---------------------------------------------------------------------------
# Delivered source ranges and their validation
# ---------------------------------------------------------------------------

Range = tuple[int, int]
SCORED_KINDS = frozenset({"progressive", "selective", "hybrid", "selection", "error"})


def _bounded(start: Any, end: Any, source_len: int) -> bool:
    return (
        isinstance(start, int)
        and isinstance(end, int)
        and not isinstance(start, bool)
        and not isinstance(end, bool)
        and 0 <= start < end <= source_len
    )


def toc_scorable(resp: Response, source_len: int) -> bool:
    """Whether every TOC entry carries source bounds the bench can trust."""
    p = resp.payload
    if p.get("source_format") != "markdown" or p.get("metadata_complete") is not True:
        return False
    return all(
        _bounded(entry.get("start"), entry.get("end"), source_len) for entry in p.get("entries", [])
    )


@functools.lru_cache(maxsize=64)
def expected_sections(source: str, origin: int) -> dict[str, Range]:
    """Section bounds the production markdown parser gives ``source[origin:]``.

    This is the same parse the selective compressor runs before it publishes a
    TOC (``origin`` is the hybrid head's length, 0 for selective), so the bench
    checks a TOC against the product's own idea of the sections instead of
    inferring them. Empty for text the parser does not read as markdown.
    """
    compressor = SelectiveCompressor()
    fmt, chunks = compressor._detect_and_parse(
        source[origin:],
        document=source if origin else None,
        source_offset=origin,
    )
    if fmt != "markdown":
        return {}
    records = getattr(chunks, "records", {})
    return {
        key: (record["start"] + origin, record["end"] + origin)
        for key, record in records.items()
        if "start" in record and "end" in record
    }


def delivered_ranges(resp: Response, source_len: int) -> list[Range]:
    """Source ranges a validated response delivered (see :func:`validate`).

    An unscorable TOC contributes only a hybrid head; its entry offsets are
    not trusted.
    """
    p = resp.payload
    if resp.kind == "progressive":
        return [(p["offset"], p["offset"] + len(p["content"]))]
    if resp.kind in TOC_KINDS:
        ranges: list[Range] = []
        if resp.kind == "hybrid":
            ranges.append((0, len(p["head"])))
        if not toc_scorable(resp, source_len):
            return ranges
        for entry in p.get("entries", []):
            if entry.get("inline"):
                ranges.append((entry["start"], entry["end"]))
            else:
                ranges.append((entry["start"], entry["start"] + len(entry["preview"])))
        return ranges
    if resp.kind == "selection":
        return [(c["start"], c["end"]) for c in p.get("chunks", [])]
    return []


def validate(resp: Response, source: str) -> None:
    """Raise :class:`NavMismatch` unless the response is one the bench can score
    and every range it carries is in bounds and points at ``source``.

    An unscorable TOC is accepted (it stays in the denominator), but only its
    hybrid head is checked and used.
    """
    p = resp.payload
    n = len(source)

    def same(label: str, got: Any, start: int, end: int, *, newlines: bool = False) -> None:
        want = source[start:end]
        if newlines:
            want = want.replace("\n", " ")
        if not isinstance(got, str) or got != want:
            raise NavMismatch(f"{resp.kind} {label}: delivered text is not the source slice")

    if resp.kind not in SCORED_KINDS:
        raise NavMismatch(f"response kind {resp.kind!r} cannot be scored")
    if resp.kind == "progressive":
        o, content = p.get("offset"), p.get("content")
        if not isinstance(content, str) or isinstance(o, bool) or not isinstance(o, int):
            raise NavMismatch("progressive offset or content missing")
        if content == "" and o == n and not p.get("has_more"):
            return  # a terminal read at the end of the source delivers nothing
        if not _bounded(o, o + len(content), n):
            raise NavMismatch("progressive offset out of bounds")
        same("content", content, o, o + len(content))
    elif resp.kind in TOC_KINDS:
        if resp.kind == "hybrid":
            head = p.get("head")
            if not isinstance(head, str) or len(head) > n:
                raise NavMismatch("hybrid head missing or too long")
            same("head", head, 0, len(head))
            if p.get("source_offset") != len(head):
                raise NavMismatch("hybrid source_offset is not the head length")
        if not toc_scorable(resp, n):
            return
        origin = len(p["head"]) if resp.kind == "hybrid" else 0
        expected = expected_sections(source, origin)
        offered = {entry.get("key"): (entry["start"], entry["end"]) for entry in p["entries"]}
        if len(offered) != len(p["entries"]) or offered != expected:
            raise NavMismatch("TOC entries are not the sections the product parser finds")
        for entry in p["entries"]:
            s, e = entry["start"], entry["end"]
            preview = entry.get("preview")
            if entry.get("inline"):
                same(f"inline {entry['key']!r}", preview, s, e)
            else:
                # A preview may be empty when the TOC had to shrink to fit.
                if not isinstance(preview, str) or s + len(preview) > e:
                    raise NavMismatch(f"preview {entry['key']!r} runs past its section")
                same(f"preview {entry['key']!r}", preview, s, s + len(preview), newlines=True)
    elif resp.kind == "selection":
        for chunk in p.get("chunks", []):
            if not _bounded(chunk.get("start"), chunk.get("end"), n):
                raise NavMismatch(f"selection chunk {chunk.get('key')!r} has no valid bounds")
            same(f"chunk {chunk['key']!r}", chunk.get("content"), chunk["start"], chunk["end"])


def covers(ranges: Sequence[Range], span: Range) -> bool:
    """Whether the union of ``ranges`` contains ``span`` as one stretch."""
    start, end = span
    reach = start
    for a, b in sorted(ranges):
        if a > reach:
            if a >= end:
                break
            continue
        reach = max(reach, b)
        if reach >= end:
            return True
    return reach >= end


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    kind: str
    text_chars: int
    serialized_chars: int
    ranges: tuple[Range, ...]
    error_code: str | None = None
    # TOC responses only: whether the bench could use its ranges, and the
    # candidate (non-inline) entries it offered.
    scorable: bool | None = None
    toc_candidates: tuple[dict[str, Any], ...] | None = field(default=None, compare=False)


def _step(resp: Response, source: str) -> Step:
    validate(resp, source)
    scorable: bool | None = None
    offered: tuple[dict[str, Any], ...] | None = None
    if resp.kind in TOC_KINDS:
        scorable = toc_scorable(resp, len(source))
        offered = tuple(candidates(resp))
    ranges = delivered_ranges(resp, len(source))
    return Step(
        kind=resp.kind,
        text_chars=resp.text_chars,
        serialized_chars=resp.serialized_chars,
        ranges=tuple(ranges),
        error_code=resp.error_code,
        scorable=scorable,
        toc_candidates=offered,
    )


# A chooser gets the first TOC response's candidate entries (non-inline, in
# rendered order) plus the ranges the first response delivered, and returns
# entry keys to request in order.
Chooser = Callable[[list[dict[str, Any]], list[Range]], list[str]]


def candidates(resp: Response) -> list[dict[str, Any]]:
    return [e for e in resp.payload.get("entries", []) if not e.get("inline")]


def candidate_text(entry: dict[str, Any]) -> str:
    heading = entry.get("heading")
    title = heading.get("title", "") if isinstance(heading, dict) else ""
    return f"{title} {entry.get('preview', '')}".strip()


async def run_reader(
    tmp_path: Path, strategy: CompressionStrategy, raw: str, source: str, chooser: Chooser
) -> list[Step]:
    """The whole action sequence of one reader, at most ``CALL_CAP`` calls."""
    mgr, session, store = make_nav_manager(tmp_path, strategy)
    try:
        first = await first_call(mgr, session, raw)
        steps = [_step(first, source)]
        if first.kind == "progressive":
            p = first.payload
            while len(steps) < CALL_CAP and p.get("has_more"):
                key, offset = p["key"], p["next_offset"]
                resp = continuation(
                    lambda: mgr.read_more(key, offset, response_format="structured")
                )
                steps.append(_step(resp, source))
                if resp.kind != "progressive":
                    break
                p = resp.payload
        elif first.kind in TOC_KINDS and steps[0].scorable:
            sel_key = first.payload["key"]
            picks = chooser(candidates(first), list(steps[0].ranges))
            for entry_key in picks[: CALL_CAP - 1]:
                resp = continuation(
                    lambda: mgr.select_chunks(sel_key, [entry_key], response_format="structured")
                )
                steps.append(_step(resp, source))
        return steps
    finally:
        store.close()


def doc_order_chooser(entries: list[dict[str, Any]], _initial: list[Range]) -> list[str]:
    return [e["key"] for e in entries]


def bm25_chooser(question: str) -> Chooser:
    def choose(entries: list[dict[str, Any]], _initial: list[Range]) -> list[str]:
        order = bm25_rank(question, [candidate_text(e) for e in entries])
        return [entries[i]["key"] for i in order]

    return choose


def oracle_chooser(span: Range) -> Chooser:
    """Privileged choice under the same keys, calls and caps as the reader.

    Nothing more is requested when the first response already covers ``span``;
    otherwise the first entry (in rendered order) that completes it together
    with what the first response showed, and nothing when no single entry does.
    """

    def choose(entries: list[dict[str, Any]], initial: list[Range]) -> list[str]:
        if covers(initial, span):
            return []
        for e in entries:
            if covers([*initial, (e["start"], e["end"])], span):
                return [e["key"]]
        return []

    return choose


# ---------------------------------------------------------------------------
# BM25 — fixed here, independent of the product scorer
# ---------------------------------------------------------------------------

K1 = 1.2
B = 0.75
_TOKEN = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    """
    a about above after again against all am an and any are as at be because been before being
    below between both but by can could did do does doing down during each few for from further
    had has have having he her here hers herself him himself his how i if in into is it its itself
    just me more most my myself no nor not now of off on once only or other our ours ourselves out
    over own same she should so some such than that the their theirs them themselves then there
    these they this those through to too under until up very was we were what when where which
    while who whom why will with would you your yours yourself yourselves
    """.split()
)


def tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS]


def bm25_scores(query: str, docs: Sequence[str]) -> list[float]:
    terms = sorted(set(tokens(query)))
    toks = [tokens(d) for d in docs]
    n = len(docs)
    if n == 0:
        return []
    total = sum(len(t) for t in toks)
    if not terms or total == 0:
        return [0.0] * n
    avgdl = total / n
    sets = [set(t) for t in toks]
    df = {t: sum(1 for s in sets if t in s) for t in terms}
    scores: list[float] = []
    for doc_toks in toks:
        counts = Counter(doc_toks)
        norm = K1 * (1 - B + B * len(doc_toks) / avgdl)
        score = 0.0
        for t in terms:
            f = counts.get(t, 0)
            if f:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * f * (K1 + 1) / (f + norm)
        scores.append(score)
    return scores


def bm25_rank(query: str, docs: Sequence[str]) -> list[int]:
    scores = bm25_scores(query, docs)
    return sorted(range(len(scores)), key=lambda i: (-scores[i], i))


# ---------------------------------------------------------------------------
# Scoring and decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    reached: bool  # inside CALL_CAP calls and COST_CAP rendered characters
    reached_uncapped: bool
    calls_to_reach: int | None
    cost_to_reach: int | None
    calls_made: int
    total_cost: int
    kinds: tuple[str, ...]
    errors: tuple[str, ...]


def score(steps: Sequence[Step], span: Range, cost_cap: int = COST_CAP) -> Outcome:
    if len(steps) > CALL_CAP:
        raise ValueError(f"{len(steps)} steps exceed the {CALL_CAP}-call cap")
    shown: list[Range] = []
    cost = 0
    hit_at: int | None = None
    hit_cost: int | None = None
    for i, step in enumerate(steps, 1):
        cost += step.text_chars
        shown.extend(step.ranges)
        if hit_at is None and covers(shown, span):
            hit_at, hit_cost = i, cost
    reached = hit_at is not None and hit_cost is not None and hit_cost <= cost_cap
    return Outcome(
        reached=reached,
        reached_uncapped=hit_at is not None,
        calls_to_reach=hit_at if reached else None,
        cost_to_reach=hit_cost if reached else None,
        calls_made=len(steps),
        total_cost=cost,
        kinds=tuple(s.kind for s in steps),
        errors=tuple(s.error_code for s in steps if s.error_code),
    )


MIN_DOCS = 5
MIN_PROBES = 15


def arm_verdict(
    x_hits: Sequence[bool],
    p_hits: Sequence[bool],
    oracle_hits: Sequence[bool],
    docs: Sequence[str],
) -> str:
    """CANDIDATE, NOT or HOLD for one TOC arm against ``P``; first matching row wins."""
    n = len(x_hits)
    if not (len(p_hits) == len(oracle_hits) == len(docs) == n):
        raise ValueError("probe vectors differ in length")
    if sum(oracle_hits) * 2 < n:
        return "HOLD"
    only_x = [i for i in range(n) if x_hits[i] and not p_hits[i]]
    a = len(only_x)
    b = sum(1 for i in range(n) if p_hits[i] and not x_hits[i])
    per_doc = Counter(docs[i] for i in only_x)
    if a - b >= 4 and b <= 1 and len(per_doc) >= 3 and max(per_doc.values()) * 2 <= a:
        return "CANDIDATE"
    if a <= b:
        return "NOT"
    return "HOLD"


def overall_verdict(
    n_docs: int, n_probes: int, verdicts: dict[str, str], margins: dict[str, int]
) -> tuple[str, str | None]:
    """WIN (with its candidate), NO-WIN or HOLD; first matching row wins."""
    if n_docs < MIN_DOCS or n_probes < MIN_PROBES:
        return "HOLD", None
    candidates_ = [arm for arm, v in verdicts.items() if v == "CANDIDATE"]
    if candidates_:
        best = max(candidates_, key=lambda arm: (margins[arm], arm == "H"))
        return "WIN", best
    if any(v == "HOLD" for v in verdicts.values()):
        return "HOLD", None
    return "NO-WIN", None


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    id: str
    start: int
    end: int
    span_sha256: str
    question: str


@dataclass(frozen=True)
class NavDoc:
    name: str
    raw: str
    meta: dict[str, Any]
    probes: tuple[Probe, ...] = field(default=())


SPANS_PER_DOC = 3
SPAN_MIN, SPAN_MAX = 80, 400
CLEANED_MIN, CLEANED_MAX = 18_000, 70_000


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_corpus(fixture_dir: Path = FIXTURE_DIR) -> list[NavDoc]:
    meta = json.loads((fixture_dir / "meta.json").read_text(encoding="utf-8"))
    docs = []
    for entry in meta["documents"]:
        # Bytes, not read_text(): newline translation would hide a CRLF checkout.
        raw = (fixture_dir / entry["file"]).read_bytes().decode("utf-8")
        probes = tuple(Probe(**p) for p in entry["probes"])
        docs.append(NavDoc(entry["name"], raw, entry, probes))
    return docs


def corpus_problems(doc: NavDoc, source: str) -> list[str]:
    """Everything wrong with one committed document and its probes (empty = valid).

    Shared by the default-suite fixture test and the sweep's preflight, so the
    sweep never measures a corpus the fast test would reject.
    """
    problems = []
    if sha256(doc.raw) != doc.meta["raw_sha256"]:
        problems.append("raw snapshot differs from raw_sha256")
    if sha256(source) != doc.meta["cleaned_sha256"]:
        problems.append("cleaned text differs from cleaned_sha256")
    if not CLEANED_MIN <= len(source) <= CLEANED_MAX:
        problems.append(f"cleaned length {len(source)} outside the corpus range")
    if len(doc.probes) != SPANS_PER_DOC:
        problems.append(f"{len(doc.probes)} probes, expected {SPANS_PER_DOC}")
    for probe in doc.probes:
        if not _bounded(probe.start, probe.end, len(source)):
            problems.append(f"{probe.id}: span out of bounds")
            continue
        text = source[probe.start : probe.end]
        if sha256(text) != probe.span_sha256:
            problems.append(f"{probe.id}: span text differs from span_sha256")
        if not SPAN_MIN <= len(text) <= SPAN_MAX:
            problems.append(f"{probe.id}: span length {len(text)}")
        if any(line.lstrip().startswith("#") for line in text.splitlines()):
            problems.append(f"{probe.id}: span contains a heading line")
        if not probe.question.strip():
            problems.append(f"{probe.id}: no question")
        shared = set(tokens(probe.question)) & set(tokens(text))
        if shared:
            problems.append(f"{probe.id}: question shares {sorted(shared)}")
    return problems


def served_whole(resp: Response, row: dict[str, Any]) -> bool:
    """Whether a non-progressive first response is the whole cleaned text because
    it fits one progressive chunk — and not a degraded passthrough or truncation
    after a store or delivery failure, which must stay a measurement failure."""
    chunk = ProgressiveConfig().chunk_size
    cleaned = row.get("cleaned_chars")
    return (
        resp.kind == "plain"
        and isinstance(cleaned, int)
        and row.get("compressed_chars") == cleaned
        and resp.text_chars == cleaned
        and cleaned <= chunk
    )


async def read_cleaned(tmp_path: Path, raw: str) -> str:
    """The cleaned text the manager serves, read through structured progressive."""
    mgr, session, store = make_nav_manager(tmp_path, CompressionStrategy.PROGRESSIVE)
    try:
        resp = await first_call(mgr, session, raw)
        if resp.kind != "progressive":
            if served_whole(resp, latest_metrics_row(store)):
                raise NotProgressive("the cleaned text fits one response and came back whole")
            raise NavMismatch(f"expected progressive, got {resp.kind}")
        if resp.payload.get("offset") != 0:
            raise NavMismatch("progressive read-through did not start at offset 0")
        parts = [resp.payload["content"]]
        read = len(parts[0])
        p = resp.payload
        while p.get("has_more"):
            key, offset = p["key"], p["next_offset"]
            if offset != read or not parts[-1]:
                raise NavMismatch("progressive read-through stopped advancing")
            resp = continuation(lambda: mgr.read_more(key, offset, response_format="structured"))
            if resp.kind != "progressive" or resp.payload["offset"] != offset:
                raise NavMismatch("progressive read-through broke its sequence")
            parts.append(resp.payload["content"])
            read += len(parts[-1])
            p = resp.payload
        return "".join(parts)
    finally:
        store.close()


async def legacy_auto_context(tmp_path: Path, raw: str) -> dict[str, Any]:
    """First-response size under the observed setting (AUTO, legacy). No reach."""
    mgr, session, store = make_nav_manager(
        tmp_path, CompressionStrategy.AUTO, delivery_format="legacy"
    )
    try:
        session.call_tool.return_value = make_tool_result(raw)
        await mgr.call_tool(_SERVER, _TOOL, {})
        row = latest_metrics_row(store)
        return {
            "compressed_chars": row["compressed_chars"],
            "strategy": row["compression_strategy"],
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

EXPECTED_FIRST_KIND = {"P": "progressive", "S": "selective", "H": "hybrid"}


def _steps_record(steps: Sequence[Step]) -> list[dict[str, Any]]:
    return [
        {
            "kind": s.kind,
            "text_chars": s.text_chars,
            "serialized_chars": s.serialized_chars,
            "error": s.error_code,
            "scorable": s.scorable,
        }
        for s in steps
    ]


def oracle_failure(steps: Sequence[Step], outcome: Outcome) -> str | None:
    """Why the oracle did not reach a span, from what actually happened (None = reached).

    A route mismatch is reported separately per document, not as a cause here.
    """
    if outcome.reached:
        return None
    if outcome.reached_uncapped:
        return "cost_cap"
    if steps[0].kind == "progressive":
        # Progressive reads request no section, so a budget error here is an
        # interruption like any other, not an oversized section.
        if any(s.error_code for s in steps) or len(steps) < CALL_CAP:
            return "interrupted"
        return "call_cap"
    if any(s.error_code == "budget_exceeded" for s in steps[1:]):
        return "oversized_section"
    if steps[0].scorable is False:
        return "unscorable_toc"
    return "not_selectable"


def bm25_diagnostics(question: str, first: Step) -> dict[str, Any] | None:
    if not first.toc_candidates:
        return None
    entries = list(first.toc_candidates)
    scores = bm25_scores(question, [candidate_text(e) for e in entries])
    ranked = sorted(scores, reverse=True)
    titles = set()
    for e in entries:
        heading = e.get("heading")
        if isinstance(heading, dict):
            titles.update(tokens(str(heading.get("title", ""))))
    return {
        "zero_score": ranked[0] == 0.0,
        "top_tie": len(ranked) > 1 and ranked[0] == ranked[1],
        "question_heading_overlap": len(set(tokens(question)) & titles),
    }


def duplicate_problems(docs: Sequence[NavDoc]) -> list[str]:
    """Repeated documents or probes would inflate the sample the gates count."""
    problems = []
    for label, values in (
        ("document name", [d.name for d in docs]),
        ("raw snapshot", [d.meta["raw_sha256"] for d in docs]),
        ("cleaned source", [d.meta["cleaned_sha256"] for d in docs]),
        ("probe id", [p.id for d in docs for p in d.probes]),
        (
            "evidence span",
            [f"{d.meta['cleaned_sha256']}:{p.start}:{p.end}" for d in docs for p in d.probes],
        ),
    ):
        repeated = sorted(v for v, n in Counter(values).items() if n > 1)
        if repeated:
            problems.append(f"repeated {label}: {', '.join(repeated)}")
    return problems


async def run_sweep(tmp_root: Path, docs: Sequence[NavDoc]) -> dict[str, Any]:
    """Measure every probe under every arm and reader; return the sidecar report."""
    counter = iter(range(1_000_000))

    def fresh() -> Path:
        path = tmp_root / f"r{next(counter)}"
        path.mkdir(parents=True)
        return path

    duplicates = duplicate_problems(docs)
    if duplicates:
        raise NavMismatch("; ".join(duplicates))
    rows: list[dict[str, Any]] = []
    doc_rows: list[dict[str, Any]] = []
    for doc in docs:
        source = await read_cleaned(fresh(), doc.raw)
        problems = corpus_problems(doc, source)
        if problems:
            raise NavMismatch(f"{doc.name}: " + "; ".join(problems))
        p_steps = await run_reader(fresh(), ARMS["P"], doc.raw, source, doc_order_chooser)
        order_steps = {
            arm: await run_reader(fresh(), ARMS[arm], doc.raw, source, doc_order_chooser)
            for arm in ("S", "H")
        }
        firsts = {"P": p_steps[0], **{arm: order_steps[arm][0] for arm in ("S", "H")}}
        doc_rows.append(
            {
                "name": doc.name,
                "cleaned_chars": len(source),
                "first_kind": {arm: s.kind for arm, s in firsts.items()},
                "first_text_chars": {arm: s.text_chars for arm, s in firsts.items()},
                "toc_candidates": {
                    arm: len(firsts[arm].toc_candidates or ()) for arm in ("S", "H")
                },
                "toc_scorable": {arm: firsts[arm].scorable for arm in ("S", "H")},
                "legacy_auto": await legacy_auto_context(fresh(), doc.raw),
            }
        )
        for probe in doc.probes:
            span = (probe.start, probe.end)
            p_out = score(p_steps, span)
            row: dict[str, Any] = {
                "doc": doc.name,
                "probe": probe.id,
                "P": {**asdict(p_out), "steps": _steps_record(p_steps)},
            }
            for arm in ("S", "H"):
                bm25 = await run_reader(
                    fresh(), ARMS[arm], doc.raw, source, bm25_chooser(probe.question)
                )
                oracle = await run_reader(fresh(), ARMS[arm], doc.raw, source, oracle_chooser(span))
                o_out = score(oracle, span)
                row[arm] = {**asdict(score(bm25, span)), "steps": _steps_record(bm25)}
                row[f"{arm}_doc_order"] = asdict(score(order_steps[arm], span))
                row[f"{arm}_oracle"] = {
                    **asdict(o_out),
                    "steps": _steps_record(oracle),
                    "failure": oracle_failure(oracle, o_out),
                }
                row[f"{arm}_bm25"] = bm25_diagnostics(probe.question, bm25[0])
            rows.append(row)
    return build_report(doc_rows, rows)


def _compare_pairs(pairs: Sequence[tuple[int, int]]) -> dict[str, int]:
    """How many arm values were lower (earlier/cheaper), equal or higher than P's."""
    return {
        "earlier": sum(1 for x, p in pairs if x < p),
        "equal": sum(1 for x, p in pairs if x == p),
        "later": sum(1 for x, p in pairs if x > p),
    }


def build_report(doc_rows: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    docs = [r["doc"] for r in rows]
    p_hits = [r["P"]["reached"] for r in rows]
    verdicts: dict[str, str] = {}
    margins: dict[str, int] = {}
    arms: dict[str, Any] = {}
    for arm in ("S", "H"):
        x_hits = [r[arm]["reached"] for r in rows]
        o_hits = [r[f"{arm}_oracle"]["reached"] for r in rows]
        pairs = list(zip(x_hits, p_hits, strict=True))
        a = sum(1 for x, p in pairs if x and not p)
        b = sum(1 for x, p in pairs if p and not x)
        both = sum(1 for x, p in pairs if x and p)
        verdicts[arm] = arm_verdict(x_hits, p_hits, o_hits, docs)
        margins[arm] = a - b
        diags = [r[f"{arm}_bm25"] for r in rows if r[f"{arm}_bm25"] is not None]
        shared = [(r[arm], r["P"]) for r in rows if r[arm]["reached"] and r["P"]["reached"]]
        arms[arm] = {
            "verdict": verdicts[arm],
            "paired": {"x_only": a, "p_only": b, "both": both, "neither": len(rows) - a - b - both},
            "reached": sum(x_hits),
            "reached_uncapped": sum(r[arm]["reached_uncapped"] for r in rows),
            "first_response_reached": sum(r[arm]["calls_to_reach"] == 1 for r in rows),
            # Probes both this arm and P reached: was this arm earlier, equal or
            # later than P, in calls and in rendered characters? Reported only.
            "shared_hits": {
                "probes": len(shared),
                "calls": _compare_pairs(
                    [(x["calls_to_reach"], p["calls_to_reach"]) for x, p in shared]
                ),
                "chars": _compare_pairs(
                    [(x["cost_to_reach"], p["cost_to_reach"]) for x, p in shared]
                ),
            },
            "doc_order_reached": sum(r[f"{arm}_doc_order"]["reached"] for r in rows),
            "oracle_reached": sum(o_hits),
            "oracle_only_vs_p": sum(1 for o, p in zip(o_hits, p_hits, strict=True) if o and not p),
            "oracle_failures": dict(
                sorted(
                    Counter(
                        r[f"{arm}_oracle"]["failure"] for r in rows if r[f"{arm}_oracle"]["failure"]
                    ).items()
                )
            ),
            "route_mismatch_documents": sum(
                1 for d in doc_rows if d["first_kind"][arm] != EXPECTED_FIRST_KIND[arm]
            ),
            "unscorable_toc_documents": sum(1 for d in doc_rows if d["toc_scorable"][arm] is False),
            "route_mismatch_probes": sum(
                1 for r in rows if r[arm]["steps"][0]["kind"] != EXPECTED_FIRST_KIND[arm]
            ),
            "unscorable_toc_probes": sum(
                1 for r in rows if r[arm]["steps"][0]["scorable"] is False
            ),
            "first_response_errors": sum(1 for r in rows if r[arm]["steps"][0]["kind"] == "error"),
            "budget_exceeded_errors": sum(
                1 for r in rows for s in r[arm]["steps"] if s["error"] == "budget_exceeded"
            ),
            "bm25": {
                "probes": len(diags),
                "zero_score": sum(d["zero_score"] for d in diags),
                "top_tie": sum(d["top_tie"] for d in diags),
            },
        }
    result, candidate = overall_verdict(len(doc_rows), len(rows), verdicts, margins)
    return {
        "schema_version": 1,
        "limits": {
            "max_result_chars": MAX_RESULT_CHARS,
            "min_retention": MIN_RETENTION,
            "call_cap": CALL_CAP,
            "cost_cap": COST_CAP,
        },
        "result": result,
        "candidate": candidate,
        "P": {
            "reached": sum(p_hits),
            "reached_uncapped": sum(r["P"]["reached_uncapped"] for r in rows),
            "route_mismatch_documents": sum(
                1 for d in doc_rows if d["first_kind"]["P"] != EXPECTED_FIRST_KIND["P"]
            ),
        },
        "arms": arms,
        "documents": doc_rows,
        "probes": rows,
    }


def dump_report(report: dict[str, Any]) -> bytes:
    return (json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

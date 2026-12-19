"""Navigation bench (structured delivery): harness checks and the manual sweep.

The unmarked tests run in the default suite and check the harness itself —
the committed corpus, a synthetic control document whose expected routes are
known, the coverage scorer, the BM25 reader and the decision rules. The
``bench_qa_sweep`` test measures the committed corpus and writes
``sweep_nav.json``; it is manual::

    BENCH_QA_REPORT_DIR=<dir> uv run pytest -m bench_qa_sweep tests/bench/test_bench_nav.py

Without ``BENCH_QA_REPORT_DIR`` the sidecar goes to the test's ``tmp_path``
(its path is printed; run with ``-s`` to see it).
"""

from __future__ import annotations

import hashlib
import json
import os
import random
from pathlib import Path

import pytest

from bench.bench_qa import nav
from bench.bench_qa.nav import (
    ARMS,
    COST_CAP,
    Step,
    arm_verdict,
    bm25_rank,
    bm25_scores,
    covers,
    overall_verdict,
    score,
)

EXPECTED = nav.EXPECTED_FIRST_KIND

# ---------------------------------------------------------------------------
# Committed corpus
# ---------------------------------------------------------------------------


def test_corpus_snapshot_is_the_one_the_probes_were_drawn_on():
    docs = nav.load_corpus()
    assert len(docs) >= nav.MIN_DOCS
    for doc in docs:
        assert nav.sha256(doc.raw) == doc.meta["raw_sha256"], doc.name


async def test_corpus_passes_the_sweep_preflight(tmp_path):
    for i, doc in enumerate(nav.load_corpus()):
        source = await nav.read_cleaned(_dir(tmp_path, str(i)), doc.raw)
        assert nav.corpus_problems(doc, source) == [], doc.name


async def test_preflight_rejects_a_tampered_corpus(tmp_path):
    doc = nav.load_corpus()[0]
    source = await nav.read_cleaned(_dir(tmp_path, "c"), doc.raw)
    probe = doc.probes[0]
    bad_probe = nav.Probe(probe.id, probe.start + 1, probe.end, probe.span_sha256, "")
    second = doc.probes[1]
    leaky = nav.Probe(
        second.id, second.start, second.end, second.span_sha256, source[second.start : second.end]
    )
    tampered = nav.NavDoc(doc.name, doc.raw + "x", doc.meta, (bad_probe, leaky, *doc.probes[2:]))
    problems = nav.corpus_problems(tampered, source)
    assert any("raw snapshot" in p for p in problems)
    assert any(p.startswith(f"{probe.id}: span text differs") for p in problems)
    assert any(p.startswith(f"{probe.id}: no question") for p in problems)
    assert any(p.startswith(f"{second.id}: question shares") for p in problems)


def test_nav_fixtures_are_pinned_to_lf():
    attrs = (Path(__file__).resolve().parents[2] / ".gitattributes").read_text(encoding="utf-8")
    assert "tests/bench/fixtures/nav/** text eol=lf" in attrs


# ---------------------------------------------------------------------------
# Synthetic control document
# ---------------------------------------------------------------------------

_WORDS = (
    "amber basalt cobalt dune ember fjord garnet harbor indigo jasper kelp lagoon "
    "meadow nectar onyx pebble quartz reef saffron tundra umber valley willow "
    "xenon yarrow zephyr acorn birch cedar delta"
).split()


def _body(rng: random.Random, target: int) -> str:
    """Distinct prose paragraphs, so cleaner deduplication cannot fold them."""
    paras: list[str] = []
    size = 0
    n = 0
    while size < target:
        n += 1
        words = [rng.choice(_WORDS) for _ in range(40)]
        para = f"Paragraph {n} " + " ".join(words) + "."
        paras.append(para)
        size += len(para) + 2
    return "\n\n".join(paras)


def _section(title: str, body: str) -> str:
    return f"## {title}\n\n{body}\n\n"


def _evidence(section_no: int) -> str:
    return (
        f"Evidence for section {section_no}: the gauge reads {section_no * 7} units "
        "when the valve is half open and the pump has warmed for a minute."
    )


def control_doc(*, oversized: bool = False) -> tuple[str, dict[str, tuple[int, int]]]:
    """Twelve 2–3K sections (evidence mid-section in 3, 7, 11), a tiny inline
    section, a section of exactly the inline threshold and, optionally, one
    section larger than the structured selection budget."""
    rng = random.Random("e3-nav-control")
    parts = ["# Control\n\n"]
    for i in range(1, 13):
        target = 2000 + (i * 83) % 500
        if i in (3, 7, 11):
            half = (target - 400) // 2
            body = f"{_body(rng, half)}\n\n{_evidence(i)}\n\n{_body(rng, half)}"
        else:
            body = _body(rng, target)
        parts.append(_section(f"Topic {i}", body))
    # Edge is followed by another section, so its size is exactly 50 with the
    # blank line; the cleaner strips the document's trailing newline.
    parts.append("## Edge\n\n" + "e" * (50 - len("## Edge\n\n") - 2) + "\n\n")
    parts.append("## Tiny\n\nshort fact.\n\n")
    if oversized:
        half = 6000
        body = f"{_body(rng, half)}\n\n{_evidence(99)}\n\n{_body(rng, half)}"
        parts.append(_section("Huge", body))
    text = "".join(parts).rstrip("\n")
    spans = {}
    for i in (3, 7, 11) + ((99,) if oversized else ()):
        ev = _evidence(i)
        start = text.index(ev)
        spans[f"s{i}"] = (start, start + len(ev))
    tiny = "short fact."
    start = text.index(tiny)
    spans["tiny"] = (start, start + len(tiny))
    return text, spans


async def _source(tmp_path: Path, raw: str) -> str:
    work = tmp_path / "clean"
    work.mkdir(exist_ok=True)
    return await nav.read_cleaned(work, raw)


def _dir(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


async def test_control_document_has_the_specified_shape(tmp_path):
    raw, spans = control_doc()
    source = await _source(tmp_path, raw)
    # Offsets are only meaningful if cleaning left the document alone.
    assert source == raw
    starts = [source.index(f"## Topic {i}\n") for i in range(1, 13)]
    ends = [*starts[1:], source.index("## Edge\n")]
    for start, end in zip(starts, ends, strict=True):
        assert 2000 <= end - start <= 3000, end - start
    for i in (3, 7, 11):
        s, e = spans[f"s{i}"]
        assert source[s:e] == _evidence(i)
        section_start, section_end = starts[i - 1], ends[i - 1]
        assert section_start < s and e < section_end
        # Mid-section: neither near the heading nor the end.
        assert s - section_start > 500 and section_end - e > 500
    s, e = spans["tiny"]
    assert source[s:e] == "short fact."


async def test_each_arm_takes_its_route_on_the_control(tmp_path):
    raw, _ = control_doc()
    source = await _source(tmp_path, raw)
    kinds = {}
    for arm, strategy in ARMS.items():
        steps = await nav.run_reader(
            _dir(tmp_path, arm), strategy, raw, source, nav.doc_order_chooser
        )
        kinds[arm] = steps[0].kind
    assert kinds == {"P": "progressive", "S": "selective", "H": "hybrid"}


async def test_oracle_reaches_every_control_span_and_p_cannot_reach_section_11(tmp_path):
    raw, spans = control_doc()
    source = await _source(tmp_path, raw)
    p_steps = await nav.run_reader(
        _dir(tmp_path, "p"), ARMS["P"], raw, source, nav.doc_order_chooser
    )
    assert [s.kind for s in p_steps] == ["progressive"] * 3
    assert p_steps[0].ranges[0][0] == 0
    for prev, nxt in zip(p_steps, p_steps[1:]):
        assert prev.ranges[0][1] == nxt.ranges[0][0]  # contiguous slices
    p11 = score(p_steps, spans["s11"])
    assert not p11.reached and not p11.reached_uncapped
    for arm in ("S", "H"):
        for key in ("s3", "s7", "s11"):
            steps = await nav.run_reader(
                _dir(tmp_path, f"{arm}{key}"),
                ARMS[arm],
                raw,
                source,
                nav.oracle_chooser(spans[key]),
            )
            outcome = score(steps, spans[key])
            assert outcome.reached, (arm, key, outcome)
            assert outcome.cost_to_reach is not None and outcome.cost_to_reach <= COST_CAP
            # The oracle asks for nothing beyond what completes the span.
            assert outcome.calls_made == outcome.calls_to_reach


@pytest.mark.parametrize(
    ("kinds", "errors", "expected"),
    [
        (["progressive"] * 3, [None, None, None], "call_cap"),
        (
            ["progressive", "progressive", "error"],
            [None, None, "missing_or_expired"],
            "interrupted",
        ),
        (["progressive", "progressive"], [None, None], "interrupted"),
        (["progressive", "progressive", "error"], [None, None, "budget_exceeded"], "interrupted"),
    ],
)
def test_oracle_failure_on_a_progressive_sequence(kinds, errors, expected):
    steps = [
        Step(kind=k, text_chars=10, serialized_chars=10, ranges=(), error_code=e)
        for k, e in zip(kinds, errors, strict=True)
    ]
    assert nav.oracle_failure(steps, score(steps, (0, 1))) == expected


def test_oracle_requests_nothing_when_the_first_response_covers_the_span():
    entries = [{"key": "A", "start": 0, "end": 100}, {"key": "B", "start": 100, "end": 200}]
    assert nav.oracle_chooser((10, 20))(entries, [(0, 50)]) == []
    assert nav.oracle_chooser((120, 150))(entries, [(0, 50)]) == ["B"]
    # Completed by the head plus one entry: only that entry.
    assert nav.oracle_chooser((40, 150))(entries, [(0, 100)]) == ["B"]
    # No single entry completes it: the oracle asks for nothing.
    assert nav.oracle_chooser((90, 110))(entries, []) == []


async def test_inline_entry_is_whole_and_not_a_candidate(tmp_path):
    raw, spans = control_doc()
    source = await _source(tmp_path, raw)
    mgr, session, store = nav.make_nav_manager(_dir(tmp_path, "s"), ARMS["S"])
    try:
        first = await nav.first_call(mgr, session, raw)
    finally:
        store.close()
    entries = {e["key"]: e for e in first.payload["entries"]}
    tiny, edge = entries["Tiny"], entries["Edge"]
    assert tiny["inline"] is True
    assert tiny["preview"] == source[tiny["start"] : tiny["end"]]
    assert "\n" in tiny["preview"]
    assert edge["end"] - edge["start"] == 50
    assert edge["inline"] is False
    assert "Tiny" not in [e["key"] for e in nav.candidates(first)]
    assert covers(nav.delivered_ranges(first, len(source)), spans["tiny"])


@pytest.mark.parametrize("arm", ["S", "H"])
async def test_oversized_choice_errors_costs_and_the_next_choice_still_runs(tmp_path, arm):
    raw, spans = control_doc(oversized=True)
    source = await _source(tmp_path, raw)
    huge_span, s11 = spans["s99"], spans["s11"]

    def chooser(entries, _initial):
        keys = [e["key"] for e in entries]
        assert "Huge" in keys and "Topic 11" in keys
        return ["Huge", "Topic 11"]

    steps = await nav.run_reader(_dir(tmp_path, arm), ARMS[arm], raw, source, chooser)
    assert [s.kind for s in steps] == [EXPECTED[arm], "error", "selection"]
    # The evidence lies outside everything the first response showed (preview, head).
    assert not covers(steps[0].ranges, huge_span)
    assert steps[1].error_code == "budget_exceeded"
    assert steps[1].ranges == () and steps[1].text_chars > 0
    out = score(steps, s11)
    assert out.calls_to_reach == 3
    assert out.cost_to_reach == sum(s.text_chars for s in steps)
    assert not score(steps, huge_span).reached_uncapped


async def test_a_missing_section_is_an_error_with_a_cost(tmp_path):
    raw, _ = control_doc()
    source = await _source(tmp_path, raw)
    steps = await nav.run_reader(
        _dir(tmp_path, "s"), ARMS["S"], raw, source, lambda _e, _i: ["No such section"]
    )
    assert steps[1].kind == "error" and steps[1].error_code
    assert steps[1].ranges == () and steps[1].text_chars > 0


async def test_first_response_and_continuation_wire_shapes(tmp_path):
    raw, _ = control_doc()
    mgr, session, store = nav.make_nav_manager(_dir(tmp_path, "p"), ARMS["P"])
    try:
        session.call_tool.return_value = nav.make_tool_result(raw)
        first = nav.to_call_tool_result(await mgr.call_tool("fake", "doc", {}))
        decoded = nav.decode(first)
        follow = nav._continuation_result(
            mgr.read_more(
                decoded.payload["key"],
                decoded.payload["next_offset"],
                response_format="structured",
            ),
            "structured",
        )
    finally:
        store.close()
    assert first.structured_content is None
    assert follow.structured_content is not None
    assert nav.decode(follow).kind == "progressive"


def _text_len(result) -> int:
    return sum(len(b.text) for b in result.content if b.type == "text")


async def test_cost_is_rendered_text_not_the_section_or_the_serialized_result(tmp_path):
    raw, _ = control_doc()
    mgr, session, store = nav.make_nav_manager(_dir(tmp_path, "s"), ARMS["S"])
    try:
        session.call_tool.return_value = nav.make_tool_result(raw)
        first_result = nav.to_call_tool_result(await mgr.call_tool("fake", "doc", {}))
        first = nav.decode(first_result)
        bare = mgr.select_chunks(first.payload["key"], ["Topic 3"], response_format="structured")
        sel_result = nav._continuation_result(bare, "structured")
        err_result = nav.error_result("no_matching_sections", "nope")
    finally:
        store.close()
    for result in (first_result, sel_result, err_result):
        decoded = nav.decode(result)
        assert decoded.text_chars == _text_len(result)
        assert decoded.serialized_chars != decoded.text_chars
    # The manager's own value is the bare section, shorter than the rendered result.
    assert nav.decode(sel_result).text_chars > len(str(bare))


def test_a_plain_or_unknown_response_is_a_measurement_failure():
    for kind in ("plain", "mystery"):
        with pytest.raises(nav.NavMismatch):
            nav.validate(nav.Response(kind, {}, 10, 20), "source text")


def test_out_of_range_offsets_are_rejected():
    source = "abcdef"
    negative = nav.Response(
        "selection", {"chunks": [{"key": "k", "start": -2, "end": 6, "content": "ef"}]}, 1, 1
    )
    missing = nav.Response("selection", {"chunks": [{"key": "k", "content": "ab"}]}, 1, 1)
    past_end = nav.Response("progressive", {"offset": 4, "content": "efgh"}, 1, 1)
    for resp in (negative, missing, past_end):
        with pytest.raises(nav.NavMismatch):
            nav.validate(resp, source)


def test_an_unscorable_toc_keeps_only_the_hybrid_head():
    source = "x" * 50 + "rest of the document"
    payload = {
        "key": "k",
        "head": "x" * 50,
        "source_offset": 50,
        "source_format": "text",
        "metadata_complete": False,
        "entries": [
            {"key": "a", "preview": "rest", "inline": False, "start": None},
            {"key": "b", "preview": "of", "inline": True},
        ],
    }
    step = nav._step(nav.Response("hybrid", payload, 10, 20), source)
    assert step.scorable is False
    assert step.ranges == ((0, 50),)
    selective = nav._step(nav.Response("selective", {**payload, "head": None}, 10, 20), source)
    assert selective.scorable is False and selective.ranges == ()


async def test_a_toc_that_cannot_fit_falls_back_and_reads_like_p(tmp_path):
    # Hundreds of headings: the structured TOC exceeds the result budget.
    raw = "\n\n".join(
        f"## Heading number {i}\n\n"
        + f"Body {i} "
        + " ".join(_WORDS[(i + j) % 30] for j in range(12))
        for i in range(400)
    )
    source = await _source(tmp_path, raw)
    p_steps = await nav.run_reader(
        _dir(tmp_path, "p"), ARMS["P"], raw, source, nav.doc_order_chooser
    )
    # Evidence only the second continuation delivers.
    second = p_steps[2].ranges[0]
    span = (second[0] + 10, second[0] + 40)
    assert not covers([*p_steps[0].ranges, *p_steps[1].ranges], span)
    p_out = score(p_steps, span)
    for arm in ("S", "H"):
        steps = await nav.run_reader(
            _dir(tmp_path, arm), ARMS[arm], raw, source, nav.oracle_chooser(span)
        )
        assert [s.kind for s in steps] == ["progressive"] * 3, arm
        assert [s.ranges for s in steps] == [s.ranges for s in p_steps], arm
        assert score(steps, span) == p_out
        # Three ~4K progressive results pass the cost cap on the call that reaches.
        assert p_out.reached_uncapped and not p_out.reached
        assert nav.oracle_failure(steps, p_out) == "cost_cap"


async def test_bm25_reader_requests_the_two_top_ranked_sections(tmp_path):
    raw, spans = control_doc()
    source = await _source(tmp_path, raw)
    # Only the "Topic 5" and "Topic 9" candidates carry these tokens: an equal
    # tie, so rendered order decides — and neither is first in document order.
    question = "topic 9 or topic 5"
    steps = await nav.run_reader(
        _dir(tmp_path, "s"), ARMS["S"], raw, source, nav.bm25_chooser(question)
    )
    entries = {e["key"]: e for e in steps[0].toc_candidates}
    assert [s.kind for s in steps] == ["selective", "selection", "selection"]
    assert steps[1].ranges == ((entries["Topic 5"]["start"], entries["Topic 5"]["end"]),)
    assert steps[2].ranges == ((entries["Topic 9"]["start"], entries["Topic 9"]["end"]),)
    again = await nav.run_reader(
        _dir(tmp_path, "s2"), ARMS["S"], raw, source, nav.bm25_chooser(question)
    )
    assert again == steps
    # One fixed sequence, scored against spans it does and does not reach.
    s5 = entries["Topic 5"]["start"] + 300
    assert score(steps, (s5, s5 + 50)).calls_to_reach == 2
    assert not score(steps, spans["s3"]).reached


_TOC_SOURCE = (
    "# Alpha\n\nAlpha body text that is long enough to be a real section here.\n\n# Beta\n\nshort."
)


def _entry(key: str, inline: bool, origin: int = 0) -> dict:
    s, e = nav.expected_sections(_TOC_SOURCE, origin)[key]
    text = _TOC_SOURCE[s:e]
    preview = text if inline else text[:20].replace("\n", " ")
    return {"key": key, "inline": inline, "start": s, "end": e, "preview": preview}


_VALID_TOC = {
    "key": "k",
    "source_format": "markdown",
    "metadata_complete": True,
    "entries": [_entry("Alpha", False), _entry("Beta", True)],
}
_ALPHA_END = _VALID_TOC["entries"][0]["end"]


def test_the_synthetic_toc_is_what_the_product_parser_finds():
    assert {e["key"]: (e["start"], e["end"]) for e in _VALID_TOC["entries"]} == (
        nav.expected_sections(_TOC_SOURCE, 0)
    )
    nav.validate(nav.Response("selective", _VALID_TOC, 1, 1), _TOC_SOURCE)


@pytest.mark.parametrize(
    "change",
    [
        {"source_format": "text"},
        {"metadata_complete": False},
        {"entries": [{**_VALID_TOC["entries"][0], "start": None}, _VALID_TOC["entries"][1]]},
        {"entries": [{**_VALID_TOC["entries"][0], "end": 999}, _VALID_TOC["entries"][1]]},
    ],
)
async def test_each_unscorable_condition_stops_the_reader(tmp_path, monkeypatch, change):
    assert nav.toc_scorable(nav.Response("selective", _VALID_TOC, 1, 1), len(_TOC_SOURCE))
    bad = nav.Response("selective", {**_VALID_TOC, **change}, 1, 1)
    assert not nav.toc_scorable(bad, len(_TOC_SOURCE))

    async def fake_first(_mgr, _session, _raw):
        return bad

    continued = []
    monkeypatch.setattr(nav, "first_call", fake_first)
    monkeypatch.setattr(nav, "continuation", lambda call: continued.append(call))
    for i, chooser in enumerate((nav.doc_order_chooser, nav.oracle_chooser((80, 85)))):
        steps = await nav.run_reader(
            _dir(tmp_path, f"r{i}"), ARMS["S"], "raw", _TOC_SOURCE, chooser
        )
        assert len(steps) == 1 and steps[0].scorable is False and steps[0].ranges == ()
    assert continued == []


def _hybrid(head_len: int, entries: list) -> dict:
    return {
        **_VALID_TOC,
        "head": _TOC_SOURCE[:head_len],
        "source_offset": head_len,
        "entries": entries,
    }


@pytest.mark.parametrize(
    "resp",
    [
        nav.Response(
            "selection",
            {"chunks": [{"key": "a", "start": 0, "end": 4, "content": "# AX"}]},
            1,
            1,
        ),
        nav.Response(
            "hybrid",
            {**_hybrid(_ALPHA_END, [_entry("Beta", True, _ALPHA_END)]), "head": "#" * _ALPHA_END},
            1,
            1,
        ),
        nav.Response(
            "selective",
            {
                **_VALID_TOC,
                "entries": [
                    _VALID_TOC["entries"][0],
                    {
                        **_VALID_TOC["entries"][1],
                        "preview": "X" + _VALID_TOC["entries"][1]["preview"][1:],
                    },
                ],
            },
            1,
            1,
        ),
    ],
    ids=["selection", "hybrid-head", "inline-preview"],
)
def test_corrupted_in_bounds_text_is_rejected(resp):
    nav.validate(nav.Response(resp.kind, _fixed(resp.payload), 1, 1), _TOC_SOURCE)
    with pytest.raises(nav.NavMismatch):
        nav.validate(resp, _TOC_SOURCE)


def _fixed(payload):
    """The same payload with its corrupted text restored, as a positive control."""
    payload = json.loads(json.dumps(payload))
    for chunk in payload.get("chunks", []):
        chunk["content"] = _TOC_SOURCE[chunk["start"] : chunk["end"]]
    if "head" in payload:
        payload["head"] = _TOC_SOURCE[: len(payload["head"])]
    for entry in payload.get("entries", []):
        if entry.get("inline"):
            entry["preview"] = _TOC_SOURCE[entry["start"] : entry["end"]]
    return payload


@pytest.mark.parametrize(
    "entries",
    [
        # Alpha's end shortened: still in bounds, its preview still matches.
        [{**_VALID_TOC["entries"][0], "end": 40}, _VALID_TOC["entries"][1]],
        # Alpha shifted one character, with a preview that matches there.
        [
            {
                **_VALID_TOC["entries"][0],
                "start": 1,
                "preview": _TOC_SOURCE[1:21].replace("\n", " "),
            },
            _VALID_TOC["entries"][1],
        ],
        # A key the parser does not produce.
        [_VALID_TOC["entries"][0], {**_VALID_TOC["entries"][1], "key": "Gamma"}],
        # A section missing from the TOC.
        [_VALID_TOC["entries"][0]],
        # A repeated entry: as a mapping it equals the parser's sections.
        [_VALID_TOC["entries"][0], *_VALID_TOC["entries"]],
    ],
    ids=["short-end", "shifted-start", "foreign-key", "missing-section", "repeated-entry"],
)
def test_toc_entries_must_be_the_parsers_sections(entries):
    with pytest.raises(nav.NavMismatch):
        nav.validate(
            nav.Response("selective", {**_VALID_TOC, "entries": entries}, 1, 1), _TOC_SOURCE
        )


def test_an_empty_preview_is_accepted_when_the_section_is_right():
    entries = [{**_VALID_TOC["entries"][0], "preview": ""}, _VALID_TOC["entries"][1]]
    resp = nav.Response("selective", {**_VALID_TOC, "entries": entries}, 1, 1)
    nav.validate(resp, _TOC_SOURCE)
    assert (0, 0) in [(s, e) for s, e in nav.delivered_ranges(resp, len(_TOC_SOURCE))]


def test_a_whitespace_gap_after_the_hybrid_head_is_accepted():
    # The parser drops a whitespace-only preamble, so the first tail section
    # starts after the head ends.
    source = _TOC_SOURCE.replace("\n\n# Beta", "\n\n\n# Beta")
    head_len = source.index("\n\n\n") + 1
    ((key, (s, e)),) = nav.expected_sections(source, head_len).items()
    assert s > head_len
    payload = {
        **_VALID_TOC,
        "head": source[:head_len],
        "source_offset": head_len,
        "entries": [{"key": key, "inline": True, "start": s, "end": e, "preview": source[s:e]}],
    }
    nav.validate(nav.Response("hybrid", payload, 1, 1), source)


async def test_production_fit_toc_can_empty_previews_and_validation_accepts_it(tmp_path):
    from memtomem_stm.proxy.delivery import delivery_size, fit_toc

    raw, _ = control_doc()
    source = await _source(tmp_path, raw)
    mgr, session, store = nav.make_nav_manager(_dir(tmp_path, "s"), ARMS["S"])
    try:
        session.call_tool.return_value = nav.make_tool_result(raw)
        result = nav.to_call_tool_result(await mgr.call_tool("fake", "doc", {}))
    finally:
        store.close()
    value = json.loads(result.content[0].text)
    value = {"stm": value["stm"]} if "result" not in value else value
    envelope = value["stm"]
    emptied = {
        **envelope,
        "payload": {
            **envelope["payload"],
            "entries": [
                e if e.get("inline") else {**e, "preview": ""}
                for e in envelope["payload"]["entries"]
            ],
        },
    }
    shrunk = fit_toc(envelope, delivery_size(emptied, owned=False), owned=False)
    previews = [e["preview"] for e in shrunk["payload"]["entries"] if not e.get("inline")]
    assert previews and all(p == "" for p in previews)
    nav.validate(nav.Response("selective", shrunk["payload"], 1, 1), source)


async def test_a_corrupted_end_on_a_real_toc_stops_the_run(tmp_path):
    doc = nav.load_corpus()[0]
    source = await nav.read_cleaned(_dir(tmp_path, "c"), doc.raw)
    mgr, session, store = nav.make_nav_manager(_dir(tmp_path, "s"), ARMS["S"])
    try:
        first = await nav.first_call(mgr, session, doc.raw)
    finally:
        store.close()
    nav.validate(first, source)
    entries = [dict(e) for e in first.payload["entries"]]
    entries[0]["end"] = entries[0]["start"] + 80
    with pytest.raises(nav.NavMismatch):
        nav.validate(nav.Response(first.kind, {**first.payload, "entries": entries}, 1, 1), source)


def test_duplicate_documents_and_probes_are_rejected():
    doc = nav.load_corpus()[0]
    assert nav.duplicate_problems([doc]) == []
    problems = nav.duplicate_problems([doc] * 5)
    for label in ("document name", "raw snapshot", "cleaned source", "probe id", "evidence span"):
        assert any(p.startswith(f"repeated {label}") for p in problems), label
    renamed = nav.NavDoc("other", doc.raw, doc.meta, ())
    assert nav.duplicate_problems([doc, renamed]) == [
        f"repeated raw snapshot: {doc.meta['raw_sha256']}",
        f"repeated cleaned source: {doc.meta['cleaned_sha256']}",
    ]
    # The same evidence under new probe ids is still the same observation.
    first = doc.probes[0]
    relabelled = tuple(
        nav.Probe(f"{first.id}-copy{i}", first.start, first.end, first.span_sha256, first.question)
        for i in range(2)
    )
    copied = nav.NavDoc(doc.name, doc.raw, doc.meta, doc.probes + relabelled)
    assert nav.duplicate_problems([copied]) == [
        f"repeated evidence span: {doc.meta['cleaned_sha256']}:{first.start}:{first.end}"
    ]


async def test_the_sweep_refuses_a_duplicated_corpus(tmp_path):
    doc = nav.load_corpus()[0]
    with pytest.raises(nav.NavMismatch, match="repeated"):
        await nav.run_sweep(tmp_path, [doc] * 5)


def test_terminal_empty_read_at_the_end_is_accepted():
    nav.validate(nav.Response("progressive", {"offset": 6, "content": ""}, 1, 1), "abcdef")
    with pytest.raises(nav.NavMismatch):
        nav.validate(
            nav.Response("progressive", {"offset": 6, "content": "", "has_more": True}, 1, 1),
            "abcdef",
        )


async def test_sweep_primary_actions_ignore_the_span_and_the_oracle_does_not(tmp_path):
    raw, spans = control_doc()
    source = await _source(tmp_path, raw)
    question = "topic 9 or topic 5"
    probes = tuple(
        nav.Probe(f"c-{k}", s, e, nav.sha256(source[s:e]), question)
        for k, (s, e) in ((k, spans[k]) for k in ("s3", "s7", "s11"))
    )
    meta = {
        "raw_sha256": nav.sha256(raw),
        "cleaned_sha256": nav.sha256(source),
        "file": "control.md",
    }
    doc = nav.NavDoc("control", raw, meta, probes)
    report = await nav.run_sweep(tmp_path / "sweep", [doc])
    rows = report["probes"]
    for arm in ("S", "H"):
        primary = [r[arm]["steps"] for r in rows]
        assert primary[0] == primary[1] == primary[2], arm
        oracle = [json.dumps(r[f"{arm}_oracle"]["steps"]) for r in rows]
        assert len(set(oracle)) > 1, arm


async def test_an_unknown_selection_key_is_missing_or_expired(tmp_path):
    raw, _ = control_doc()
    mgr, session, store = nav.make_nav_manager(_dir(tmp_path, "s"), ARMS["S"])
    try:
        await nav.first_call(mgr, session, raw)
        resp = nav.continuation(
            lambda: mgr.select_chunks("0" * 16, ["Topic 3"], response_format="structured")
        )
    finally:
        store.close()
    assert resp.kind == "error" and resp.error_code == "missing_or_expired"
    assert resp.text_chars > 0 and nav.delivered_ranges(resp, 1) == []


def test_delivered_ranges_never_trusts_an_unscorable_toc():
    source = "x" * 50 + "rest of the document"
    payload = {
        "key": "k",
        "head": "x" * 50,
        "source_offset": 50,
        "source_format": "text",
        "metadata_complete": False,
        "entries": [{"key": "a", "preview": "rest", "inline": False}],
    }
    resp = nav.Response("hybrid", payload, 10, 20)
    nav.validate(resp, source)
    assert nav.delivered_ranges(resp, len(source)) == [(0, 50)]


def test_raw_snapshots_are_lf_bytes():
    for doc in nav.load_corpus():
        data = (nav.FIXTURE_DIR / doc.meta["file"]).read_bytes()
        assert b"\r\n" not in data, doc.name
        assert hashlib.sha256(data).hexdigest() == doc.meta["raw_sha256"], doc.name


def _row(doc, p, s, h, s_oracle=True, h_oracle=True, s_calls=1):
    def out(hit, calls=1):
        return {
            "reached": hit,
            "reached_uncapped": hit,
            "calls_to_reach": calls if hit else None,
            "cost_to_reach": calls * 1000 if hit else None,
        }

    def arm(hit, first_kind):
        return {**out(hit), "steps": [{"error": None, "kind": first_kind, "scorable": True}]}

    return {
        "doc": doc,
        "P": out(p),
        "S": {**arm(s, "selective"), **out(s, s_calls)},
        "H": arm(h, "progressive" if doc == "e" else "hybrid"),
        "S_oracle": {**out(s_oracle), "failure": None if s_oracle else "not_selectable"},
        "H_oracle": {**out(h_oracle), "failure": None if h_oracle else "oversized_section"},
        "S_doc_order": out(False),
        "H_doc_order": out(False),
        "S_bm25": {"zero_score": True, "top_tie": False},
        "H_bm25": None,
    }


def test_build_report_golden():
    docs = [
        {
            "name": d,
            "first_kind": {"P": "progressive", "S": "selective", "H": "hybrid"},
            "toc_scorable": {"S": True, "H": True},
        }
        for d in "abcde"
    ]
    docs[4]["first_kind"]["H"] = "progressive"  # one H route mismatch
    rows = (
        # S gains in four documents, loses none: CANDIDATE.
        [_row(d, p=False, s=True, h=False) for d in "abcd"]
        # H gains once, loses twice: NOT (and its oracle misses twice).
        + [_row("a", p=True, s=True, h=False, h_oracle=False)]
        + [_row("b", p=True, s=True, h=False, h_oracle=False)]
        + [_row("e", p=False, s=False, h=True)]
        + [_row("e", p=True, s=True, h=True, s_calls=c) for c in (1, 1, 1, 2, 2, 2, 2, 2)]
    )
    report = nav.build_report(docs, rows)
    s, h = report["arms"]["S"], report["arms"]["H"]
    assert s["paired"] == {"x_only": 4, "p_only": 0, "both": 10, "neither": 1}
    assert h["paired"] == {"x_only": 1, "p_only": 2, "both": 8, "neither": 4}
    assert (s["verdict"], h["verdict"]) == ("CANDIDATE", "NOT")
    assert (s["oracle_reached"], h["oracle_reached"]) == (15, 13)
    assert h["oracle_failures"] == {"oversized_section": 2}
    assert (s["route_mismatch_documents"], h["route_mismatch_documents"]) == (0, 1)
    assert (s["route_mismatch_probes"], h["route_mismatch_probes"]) == (0, 9)
    assert (s["first_response_errors"], h["first_response_errors"]) == (0, 0)
    assert s["bm25"] == {"probes": 15, "zero_score": 15, "top_tie": 0}
    assert h["bm25"]["probes"] == 0
    assert report["P"]["reached"] == 10
    # Shared hits: S equal to P on 5 (two rows above plus three calls=1 here), later on 5.
    assert s["shared_hits"] == {
        "probes": 10,
        "calls": {"earlier": 0, "equal": 5, "later": 5},
        "chars": {"earlier": 0, "equal": 5, "later": 5},
    }
    assert h["shared_hits"]["probes"] == 8
    assert (report["result"], report["candidate"]) == ("WIN", "S")


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------


def _step(ranges, chars=100, kind="progressive"):
    return Step(kind=kind, text_chars=chars, serialized_chars=chars, ranges=tuple(ranges))


def test_covers_needs_one_unbroken_stretch():
    assert covers([(0, 10), (10, 20)], (5, 15))
    assert covers([(10, 20), (0, 12)], (5, 15))
    assert not covers([(0, 10), (11, 20)], (5, 15))
    assert not covers([], (0, 1))
    assert covers([(0, 5), (3, 9), (20, 30)], (1, 9))


def test_score_counts_the_first_covering_prefix():
    steps = [_step([(0, 10)]), _step([(10, 20)]), _step([(20, 30)])]
    out = score(steps, (22, 28))
    assert (out.reached, out.calls_to_reach, out.cost_to_reach) == (True, 3, 300)
    assert out.calls_made == 3 and out.total_cost == 300


def test_score_an_early_hit_keeps_its_prefix_cost():
    steps = [_step([(0, 10)]), _step([(10, 20)]), _step([(20, 30)])]
    out = score(steps, (2, 8))
    assert (out.calls_to_reach, out.cost_to_reach, out.calls_made, out.total_cost) == (
        1,
        100,
        3,
        300,
    )


def test_score_refuses_more_than_the_call_cap():
    with pytest.raises(ValueError):
        score([_step([(0, 1)])] * 4, (0, 1))


def test_score_spans_split_across_responses_are_reached():
    out = score([_step([(0, 10)]), _step([(10, 20)])], (8, 12))
    assert out.reached and out.calls_to_reach == 2


def test_score_cost_cap_is_inclusive():
    steps = [_step([(0, 1)], chars=COST_CAP - 1), _step([(1, 5)], chars=1)]
    assert score(steps, (2, 4)).reached
    steps = [_step([(0, 1)], chars=COST_CAP), _step([(1, 5)], chars=1)]
    out = score(steps, (2, 4))
    assert not out.reached and out.reached_uncapped
    assert out.calls_to_reach is None and out.calls_made == 2


# ---------------------------------------------------------------------------
# BM25
# ---------------------------------------------------------------------------


def test_bm25_counts_a_repeated_query_term_once():
    docs = ["cache key", "cache cache cache", "unrelated text"]
    assert bm25_scores("cache cache cache key", docs) == bm25_scores("cache key", docs)


def test_bm25_common_term_still_ranks_by_frequency():
    scores = bm25_scores("valve", ["valve one", "valve valve two", "valve three"])
    assert all(s > 0 for s in scores)
    assert bm25_rank("valve", ["valve one", "valve valve two", "valve three"])[0] == 1


def test_bm25_empty_inputs_and_ties():
    assert bm25_rank("anything", []) == []
    assert bm25_rank("the of and", ["x", "y"]) == [0, 1]  # stopwords only → zero, render order
    tie = ["pump valve", "pump gauge"]
    scores = bm25_scores("pump", tie)
    assert scores[0] == scores[1] > 0
    assert bm25_rank("pump", tie) == [0, 1]
    assert bm25_rank("pump", tie[::-1]) == [0, 1]
    assert bm25_scores("pump", ["", ""]) == [0.0, 0.0]


# ---------------------------------------------------------------------------
# Decision rules
# ---------------------------------------------------------------------------


def _vectors(x_only_docs, p_only_docs=(), both=0, neither=0, oracle_misses=0):
    """Build hit vectors: one probe per listed doc for x-only / p-only."""
    x, p, docs = [], [], []
    for d in x_only_docs:
        x.append(True), p.append(False), docs.append(d)
    for d in p_only_docs:
        x.append(False), p.append(True), docs.append(d)
    for i in range(both):
        x.append(True), p.append(True), docs.append(f"b{i}")
    for i in range(neither):
        x.append(False), p.append(False), docs.append(f"n{i}")
    oracle = [True] * len(x)
    for i in range(oracle_misses):
        oracle[-1 - i] = False
    return x, p, oracle, docs


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"x_only_docs": "abcd", "neither": 10}, "CANDIDATE"),
        ({"x_only_docs": "abc", "neither": 10}, "HOLD"),  # a - b = 3
        ({"x_only_docs": "abcde", "p_only_docs": "f", "neither": 10}, "CANDIDATE"),
        ({"x_only_docs": "abcdef", "p_only_docs": "gh", "neither": 10}, "HOLD"),  # b = 2
        ({"x_only_docs": "aabb", "neither": 10}, "HOLD"),  # only two documents
        ({"x_only_docs": "aaabc", "neither": 10}, "HOLD"),  # one document has > half
        ({"x_only_docs": "aabbc", "neither": 10}, "CANDIDATE"),  # 2 of 5 is not > half
        ({"x_only_docs": "aabc", "neither": 10}, "CANDIDATE"),  # exactly half is allowed
        ({"x_only_docs": "", "both": 9, "neither": 6}, "NOT"),
        ({"x_only_docs": "a", "p_only_docs": "b", "neither": 13}, "NOT"),
        ({"x_only_docs": "abcd", "neither": 10, "oracle_misses": 8}, "HOLD"),  # 6/14 < 50%
        ({"x_only_docs": "abcd", "neither": 10, "oracle_misses": 7}, "CANDIDATE"),  # 7/14
        ({"x_only_docs": "abcd", "neither": 11, "oracle_misses": 8}, "HOLD"),  # 7/15 < 50%
    ],
)
def test_arm_verdict_table(kwargs, expected):
    assert arm_verdict(*_vectors(**kwargs)) == expected


@pytest.mark.parametrize(
    ("n_docs", "n_probes", "verdicts", "margins", "expected"),
    [
        (6, 18, {"S": "CANDIDATE", "H": "HOLD"}, {"S": 4, "H": 1}, ("WIN", "S")),
        (6, 18, {"S": "CANDIDATE", "H": "CANDIDATE"}, {"S": 5, "H": 4}, ("WIN", "S")),
        (6, 18, {"S": "CANDIDATE", "H": "CANDIDATE"}, {"S": 4, "H": 4}, ("WIN", "H")),
        (6, 18, {"S": "NOT", "H": "HOLD"}, {"S": 0, "H": 2}, ("HOLD", None)),
        (6, 18, {"S": "NOT", "H": "NOT"}, {"S": 0, "H": -1}, ("NO-WIN", None)),
        (4, 18, {"S": "CANDIDATE", "H": "NOT"}, {"S": 6, "H": 0}, ("HOLD", None)),
        (5, 14, {"S": "CANDIDATE", "H": "NOT"}, {"S": 6, "H": 0}, ("HOLD", None)),
        (5, 15, {"S": "CANDIDATE", "H": "NOT"}, {"S": 6, "H": 0}, ("WIN", "S")),
    ],
)
def test_overall_verdict_table(n_docs, n_probes, verdicts, margins, expected):
    assert overall_verdict(n_docs, n_probes, verdicts, margins) == expected


# ---------------------------------------------------------------------------
# The sweep (manual)
# ---------------------------------------------------------------------------


@pytest.mark.bench_qa_sweep
async def test_nav_sweep(tmp_path):
    docs = nav.load_corpus()
    first = nav.dump_report(await nav.run_sweep(tmp_path / "run1", docs))
    second = nav.dump_report(await nav.run_sweep(tmp_path / "run2", docs))
    assert first == second, "sweep is not deterministic across fresh managers"
    out_dir = Path(os.environ.get("BENCH_QA_REPORT_DIR") or tmp_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "sweep_nav.json"
    out.write_bytes(first)
    print(f"sweep_nav.json: {out}")


async def test_validate_rejects_a_range_that_points_elsewhere(tmp_path):
    raw, _ = control_doc()
    source = await _source(tmp_path, raw)
    for arm in ("P", "S"):
        mgr, session, store = nav.make_nav_manager(_dir(tmp_path, arm), ARMS[arm])
        try:
            first = await nav.first_call(mgr, session, raw)
        finally:
            store.close()
        nav.validate(first, source)
        payload = dict(first.payload)
        if arm == "P":
            payload["offset"] = payload["offset"] + 1
        else:
            payload["entries"] = [dict(e) for e in payload["entries"]]
            target = next(e for e in payload["entries"] if not e["inline"])
            target["start"] += 1
        shifted = nav.Response(first.kind, payload, first.text_chars, first.serialized_chars)
        with pytest.raises(nav.NavMismatch):
            nav.validate(shifted, source)


# ---------------------------------------------------------------------------
# Generator span eligibility
# ---------------------------------------------------------------------------

_PROSE = "This sentence is ordinary prose that is long enough to be eligible as a span. " * 2


def _eligible(text: str) -> list[str]:
    from bench.fixtures._generators.nav import eligible_paragraphs

    return [text[s:e] for s, e in eligible_paragraphs(text)]


def test_eligibility_skips_code_tables_and_keeps_the_last_paragraph():
    prose = _PROSE.strip()
    text = "\n\n".join(
        [
            "# Title",
            prose,
            "~~~\n" + prose + "\n~~~",
            "````\n```\n" + prose + "\n```\n````",
            "    " + prose,
            "a | b\n--- | ---\n" + prose,
            "<div>\n" + prose,
            prose.replace("ordinary", "final"),
        ]
    )
    got = _eligible(text)
    assert got == [prose, prose.replace("ordinary", "final")]


def test_eligibility_markdown_edge_cases():
    prose = _PROSE.strip()
    text = "\n\n".join(
        [
            "``` inline `code` span is not a fence ```",
            prose,
            prose + "\n=====",
            "> ```\n> " + prose + "\n> ```",
            "a | b\n- | -\n" + prose,
            "> # Quoted heading\n> " + prose,
            prose.replace("ordinary", "closing"),
        ]
    )
    got = _eligible(text)
    assert got == [prose, prose.replace("ordinary", "closing")]


@pytest.mark.parametrize(
    ("kind", "text_chars", "row", "expected"),
    [
        ("plain", 52, {"cleaned_chars": 52, "compressed_chars": 52}, True),
        # A store failure on a long document passes the whole text through.
        ("plain", 20_000, {"cleaned_chars": 20_000, "compressed_chars": 20_000}, False),
        # A degraded, fitted truncation.
        ("plain", 3_000, {"cleaned_chars": 20_000, "compressed_chars": 3_000}, False),
        # Recorded as compressed, even though the text length matches.
        ("plain", 52, {"cleaned_chars": 52, "compressed_chars": 40}, False),
        # A delivery error envelope.
        ("error", 80, {"cleaned_chars": 52, "compressed_chars": 52}, False),
        # No metrics row.
        ("plain", 52, {}, False),
    ],
    ids=[
        "short",
        "store-failure-passthrough",
        "fitted-truncation",
        "compressed-row",
        "error-envelope",
        "no-row",
    ],
)
def test_only_a_short_whole_response_counts_as_served_whole(kind, text_chars, row, expected):
    assert nav.served_whole(nav.Response(kind, {}, text_chars, text_chars), row) is expected


async def test_a_document_served_whole_is_skipped_not_an_error():
    from bench.fixtures._generators.nav import clip

    raw = "# Short\n\nA document small enough to be served whole."
    assert await clip(raw) == (raw, None)


def test_h2_inside_a_fence_is_not_a_clip_point():
    from bench.fixtures._generators.nav import h2_offsets

    text = "## Real\n\nbody\n\n```\n## Not a heading\n```\n\n## Also real\n"
    assert [text[o : o + 7] for o in h2_offsets(text)] == ["## Real", "## Also"]

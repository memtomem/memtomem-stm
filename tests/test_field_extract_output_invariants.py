"""Output-contract invariants for FieldExtractCompressor's final tier.

FieldExtract's contract is "JSON: preserve key structure + truncate values;
Text: head + tail lines." Its pre-fix overflow handling was
``result[:max_chars] + "\\n... (truncated)"`` at three sites
(``_compress_json`` for dict + scalar, ``_compress_text`` for short and
many-line text). That BOTH overshot the budget by the 16-char suffix AND, on the
JSON path, cut the JSON mid-token -> INVALID JSON. Separately, a top-level array
appended an ``"\\n... (N items total ...)"`` text marker *after* ``json.dumps``,
so any array of >5 items was unparseable JSON even before any budget pressure.

This file is the regression net. Contract now:

* JSON input (dict / list / scalar root) -> output is ALWAYS valid JSON.
* every path -> ``len(output) <= max(2, max_chars)`` (the ``{}`` / ``[]`` / ``""``
  floor is the one edge where validity wins over a sub-token cap).
* dict: keep as many top-level keys as fit, dropping trailing ones into a valid
  collision-safe ``_truncated`` marker;
* list: preview head items + an in-array marker that counts against the ORIGINAL
  length;
* text: within budget, suffix room reserved.
"""

from __future__ import annotations

import json

import pytest

from memtomem_stm.proxy.compression import (
    CompressionStrategy,
    FieldExtractCompressor,
    auto_select_strategy,
)


# ── Fixtures: each routes through a distinct _compress_json / _compress_text path


def _wide_config_dict(services: int = 40) -> str:
    """Many top-level keys, each a nested dict (nested >= 3 -> EXTRACT_FIELDS via
    auto_select). Even with values truncated, the keys overflow a tight budget,
    so trailing keys must be dropped into a valid marker."""
    return json.dumps(
        {
            f"service_{i}": {
                "host": f"10.0.{i}.{i}",
                "port": 8000 + i,
                "description": "A microservice that handles " + ("x" * 200),
                "tags": [f"tag{j}" for j in range(4)],
            }
            for i in range(services)
        }
    )


def _big_list_of_dicts(rows: int = 30, fields: int = 12) -> str:
    """Top-level array of wide dicts. Pre-fix the trailing text marker made this
    invalid JSON for any rows > 5; under budget pressure items are dropped."""
    return json.dumps([{f"f{j}": f"value_{i}_{j}" * 3 for j in range(fields)} for i in range(rows)])


def _long_scalar_string() -> str:
    """A top-level JSON string scalar far larger than any final-tier budget."""
    return json.dumps("a very long scalar value " * 200)


_JSON_FIXTURES = {
    "wide_config_dict": _wide_config_dict(),
    "big_list_of_dicts": _big_list_of_dicts(),
    "long_scalar_string": _long_scalar_string(),
}

_TEXT_FIXTURES = {
    # <= 10 lines but each line huge -> the short-text branch.
    "few_long_lines": "\n".join("x" * 4000 for _ in range(5)),
    # > 10 lines -> the head/tail summary branch.
    "many_lines": "\n".join(f"log line {i}: " + "y" * 120 for i in range(200)),
}


# ── A. Universal JSON invariants: valid JSON, within budget ───────────────────


@pytest.mark.parametrize("name", sorted(_JSON_FIXTURES))
@pytest.mark.parametrize("budget", [2000, 800, 500, 200, 80, 30, 10, 5, 2])
def test_json_final_tier_is_valid_json(name: str, budget: int) -> None:
    """The core regression: every overflowing JSON payload parses as JSON.
    Pre-fix the mid-token slice (dict/scalar) and the trailing text marker
    (list) both produced ``JSONDecodeError``."""
    out = FieldExtractCompressor().compress(_JSON_FIXTURES[name], max_chars=budget)
    json.loads(out)  # raises if invalid — the bug that shipped


@pytest.mark.parametrize("name", sorted(_JSON_FIXTURES))
@pytest.mark.parametrize("budget", [2000, 800, 500, 200, 80, 30, 10])
def test_json_never_exceeds_budget(name: str, budget: int) -> None:
    """len(output) <= max(2, budget). The pre-fix slice appended a 16-char
    suffix after a budget-filling slice, overshooting every time."""
    out = FieldExtractCompressor().compress(_JSON_FIXTURES[name], max_chars=budget)
    assert len(out) <= max(2, budget), (
        f"{name}@{budget}: produced {len(out)} chars (+{len(out) - budget})"
    )


# ── B. Text path stays within budget ─────────────────────────────────────────


@pytest.mark.parametrize("name", sorted(_TEXT_FIXTURES))
@pytest.mark.parametrize("budget", [3000, 1000, 300, 100, 20, 10])
def test_text_never_exceeds_budget(name: str, budget: int) -> None:
    """Both text branches reserved no room for their ``\\n... (truncated)``
    suffix and overshot by 16 chars. Text has no JSON contract, but the budget
    must hold."""
    out = FieldExtractCompressor().compress(_TEXT_FIXTURES[name], max_chars=budget)
    assert len(out) <= budget, f"{name}@{budget}: +{len(out) - budget}"


# ── C. Dict: drop whole trailing keys into a valid collision-safe marker ──────


def test_wide_dict_keeps_prefix_and_records_omissions() -> None:
    """When the keys overflow, a valid ``_truncated`` member reports an
    internally-consistent omitted count and the kept keys survive intact."""
    out = FieldExtractCompressor().compress(_wide_config_dict(40), max_chars=500)
    parsed = json.loads(out)
    assert "service_0" in parsed
    marker = parsed.get("_truncated", "")
    assert "keys omitted" in marker
    omitted = int(marker.split(" of ")[0])
    # kept real keys + the marker key; omitted counts the rest of the 40.
    kept_real = [k for k in parsed if k != "_truncated"]
    assert omitted + len(kept_real) == 40


def test_marker_key_is_collision_safe() -> None:
    """A real top-level ``_truncated`` key must not be clobbered or repurposed
    as the omitted-count marker."""
    data = {"_truncated": "REAL VALUE THAT MUST SURVIVE OR BE COUNTED"}
    data.update({f"k{i}": "v" * 100 for i in range(60)})
    out = FieldExtractCompressor().compress(json.dumps(data), max_chars=300)
    parsed = json.loads(out)
    json.loads(out)  # valid
    # The synthetic marker key is distinct from the real one.
    synth = [k for k in parsed if k.startswith("_truncated") and k != "_truncated"]
    if "_truncated" in parsed and synth:
        assert "keys omitted" in parsed[synth[0]]


# ── D. List: valid JSON, in-array marker, counts original length ──────────────


def test_list_output_is_valid_json_with_marker() -> None:
    """When a >5-item array is compressed, the head preview + omitted marker is
    valid JSON. Pre-fix the trailing ``"\\n... (N items total ...)"`` text marker
    was appended after ``json.dumps``, so the output was unparseable JSON for any
    array over the 5-item preview."""
    payload = _big_list_of_dicts(30)
    budget = 3000  # < len(payload) so compression runs; > preview so items are kept
    assert len(payload) > budget
    out = FieldExtractCompressor().compress(payload, max_chars=budget)
    parsed = json.loads(out)
    assert isinstance(parsed, list)
    assert any(isinstance(e, str) and "items omitted" in e for e in parsed)


def test_list_marker_counts_original_length() -> None:
    """The omitted count is against the ORIGINAL length, never the sampled
    preview — the bug class #395's review caught on SchemaPruning. Uses small
    items at a budget that fits several head items plus the marker."""
    payload = json.dumps([{"id": i} for i in range(30)])
    out = FieldExtractCompressor().compress(payload, max_chars=200)
    parsed = json.loads(out)
    marker = next(e for e in parsed if isinstance(e, str) and "items omitted" in e)
    # "... (N of 30 items omitted)" — total is the real length.
    assert "of 30 items omitted" in marker


# ── E. Scalar root ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("budget", [200, 50, 10, 5, 2])
def test_scalar_string_is_valid_and_within_budget(budget: int) -> None:
    out = FieldExtractCompressor().compress(_long_scalar_string(), max_chars=budget)
    json.loads(out)
    assert len(out) <= max(2, budget)


@pytest.mark.parametrize("literal", ["true", "false", "null", "12345", "-98765", "3.14159"])
def test_non_string_scalar_root_verbatim_when_it_fits(literal: str) -> None:
    """A bare scalar root that fits the budget is emitted VERBATIM, never
    rewritten to a different value. (The first cut floored every overflowing
    scalar to "null", turning ``true``/``42`` into ``null`` — value corruption.)"""
    out = FieldExtractCompressor().compress(literal, max_chars=len(literal))
    assert json.loads(out) == json.loads(literal), f"{literal} -> {out!r} (corrupted)"


def test_huge_scalar_root_stays_within_budget() -> None:
    """A scalar literal longer than the budget (e.g. a 1000-digit number) is
    bounded — max_chars is a hard token budget — by degrading to a truncated
    string, never emitted verbatim over budget."""
    out = FieldExtractCompressor().compress("1" * 1000, max_chars=100)
    json.loads(out)
    assert len(out) <= 100


# ── G. Adversarial-review regressions ─────────────────────────────────────────


def test_list_root_does_not_collapse_to_empty() -> None:
    """A list of small objects must keep leading items, not floor to '[]'. (A
    fixed-size marker once inflated a small truncation above the untruncated
    size, breaking the search's monotonicity so it stranded on '[]' though a
    head-bearing array fit the budget.)"""
    payload = json.dumps([{"a": 1, "b": 2} for _ in range(10)])
    out = FieldExtractCompressor().compress(payload, max_chars=60)
    parsed = json.loads(out)
    assert len(out) <= 60
    assert isinstance(parsed, list) and len(parsed) >= 2
    assert parsed[0] == {"a": 1, "b": 2}  # leading item kept in full, not stubbed


def test_marker_does_not_clobber_real_truncated_key_in_dropped_tail() -> None:
    """A real top-level '_truncated' key sitting in the DROPPED tail must not be
    impersonated by the omitted-count marker (the collision guard must consider
    every original key, not just the kept prefix)."""
    data = {"a": "", "b": ""}
    data.update({f"pad{i}": "" for i in range(20)})
    data["_truncated"] = "REAL VALUE"
    out = FieldExtractCompressor().compress(json.dumps(data), max_chars=60)
    parsed = json.loads(out)
    # The synthetic marker is disambiguated (e.g. '_truncated_'); if the literal
    # '_truncated' key is present it still carries the REAL value, never a count.
    if "_truncated" in parsed:
        assert "keys omitted" not in str(parsed["_truncated"])


def test_list_fit_reserves_space_for_omission_marker() -> None:
    """A tight list budget must prefer fewer leading items plus an omitted-count
    marker over silently returning a longer prefix with no marker."""
    payload = json.dumps([{"a": 1} for _ in range(1000)])
    out = FieldExtractCompressor().compress(payload, max_chars=50)
    parsed = json.loads(out)
    marker = next(e for e in parsed if isinstance(e, str) and "items omitted" in e)
    assert len(out) <= 50
    assert parsed[0] == {"a": 1}
    assert "999 of 1000 items omitted" in marker


def test_list_fit_allows_exact_marker_fit() -> None:
    """The marker budget check must use exact JSON length: marker-only output
    can fit exactly when item-plus-marker cannot."""
    payload = json.dumps([{"a": 1} for _ in range(1000)])
    out = FieldExtractCompressor().compress(payload, max_chars=36)
    parsed = json.loads(out)
    assert len(out) == 36
    assert parsed == ["... (1000 of 1000 items omitted)"]


def test_list_fit_preserves_truncated_item_before_marker() -> None:
    """If a smaller first item plus marker fits, keep that leading content
    instead of dropping straight to marker-only output."""
    payload = json.dumps(["x" * 1000 for _ in range(100)])
    out = FieldExtractCompressor().compress(payload, max_chars=100)
    parsed = json.loads(out)
    assert len(out) <= 100
    assert len(parsed) == 2
    assert parsed[0].startswith("x")
    assert parsed[0].endswith("...")
    assert parsed[1] == "... (99 of 100 items omitted)"


def test_take_keeps_full_container_when_it_fits() -> None:
    """A fitting container is returned whole — ``_take``'s reduced leaf
    contract keeps the fits-whole guarantee (including an exact fit)."""
    comp = FieldExtractCompressor()
    cases = [
        ([1, 2], 6),  # exact fit
        ([1, 2], 30),
        ({"a": 1, "b": 2}, 40),
        ([[1, 2]], 32),
        ({"x": {"a": 1, "b": 2}}, 44),
    ]
    for value, budget in cases:
        assert len(json.dumps(value, ensure_ascii=False)) <= budget
        assert comp._take(value, budget) == value


def test_dict_fit_reserves_space_for_omission_marker() -> None:
    """A partially-shown nested dict keeps retained keys + an omitted-count marker
    (never a silent prefix). The budget must leave room to retain >= 1 key: when
    NONE fit, the monotone fill instead collapses the whole nested dict to the
    compact ``{N keys}`` stub (a smaller, still-explicit omission indicator that —
    unlike a marker-only dict — never regresses against the stub as the budget
    grows; see test_dict_fully_omitted_nested_collapses_to_stub)."""
    payload = json.dumps({"outer": {f"k{i}": {"a": 1} for i in range(1000)}, "id": "abc"})
    out = FieldExtractCompressor().compress(payload, max_chars=120)
    parsed = json.loads(out)
    outer = parsed["outer"]
    marker = outer.get("_truncated", "")
    retained = len([k for k in outer if k != "_truncated"])
    omitted = int(marker.split(" of ")[0])
    assert len(out) <= 120
    assert parsed["id"] == "abc"
    assert retained >= 1  # at this budget at least the leading key survives
    assert omitted + retained == 1000


def test_dict_fully_omitted_nested_collapses_to_stub() -> None:
    """When a nested dict is too big to retain even ONE key, it collapses to the
    compact ``{N keys}`` stub rather than a marker-only ``{"_truncated": ...}``
    dict. The stub is smaller AND carries a content leaf, so the fill never
    regresses from the stub to a larger-but-emptier marker as the budget grows
    (the monotonicity contract). The sibling ``id`` still survives."""
    payload = json.dumps({"outer": {f"k{i}": {"a": 1} for i in range(1000)}, "id": "abc"})
    out = FieldExtractCompressor().compress(payload, max_chars=80)
    parsed = json.loads(out)
    assert len(out) <= 80
    assert parsed["id"] == "abc"
    assert parsed["outer"] == "{1000 keys}"  # compact omission indicator, not a marker dict


def test_later_short_scalars_survive_after_long_scalar() -> None:
    """Long early scalar values must not consume the whole enrichment budget
    before later short identifiers get restored from their stubs."""
    payload = json.dumps({"description": "x" * 10_000, "id": "abc", "name": "Alice"})
    out = FieldExtractCompressor().compress(payload, max_chars=100)
    parsed = json.loads(out)
    assert len(out) <= 100
    assert parsed["id"] == "abc"
    assert parsed["name"] == "Alice"
    assert parsed["description"]


def test_later_short_scalars_survive_after_medium_scalar() -> None:
    """Even when an early scalar fits whole by itself, shorter later scalars get
    first claim and the early value is trimmed if necessary."""
    payload = json.dumps({"description": "x" * 55, "id": "abc", "name": "Alice"})
    out = FieldExtractCompressor().compress(payload, max_chars=100)
    parsed = json.loads(out)
    assert len(out) <= 100
    assert parsed["id"] == "abc"
    assert parsed["name"] == "Alice"
    assert parsed["description"].endswith("...")


def test_oversized_non_string_scalar_stub_does_not_hide_later_keys() -> None:
    """Huge numeric literals are bounded at the skeleton layer so other keys
    can survive instead of collapsing the whole dict to a marker."""
    payload = '{"huge": ' + ("1" * 1000) + ', "id": "abc"}'
    out = FieldExtractCompressor().compress(payload, max_chars=80)
    parsed = json.loads(out)
    assert len(out) <= 80
    assert "huge" in parsed
    assert parsed["id"] == "abc"


def test_nested_oversized_non_string_scalar_stub_preserves_later_keys() -> None:
    """The same scalar bound applies inside recursive fill paths, not just
    top-level skeletons."""
    payload = '{"outer": {"huge": ' + ("1" * 1000) + ', "id": "abc"}, "name": "foo"}'
    out = FieldExtractCompressor().compress(payload, max_chars=80)
    parsed = json.loads(out)
    assert len(out) <= 80
    assert parsed["outer"]["huge"] == ""
    assert parsed["outer"]["id"] == "abc"
    assert parsed["name"] == "foo"


def test_nested_array_oversized_non_string_scalar_stub_preserves_later_keys() -> None:
    """Objects inside arrays also keep short fields when a huge scalar is
    bounded to a stub."""
    payload = '{"items": [{"huge": ' + ("1" * 1000) + ', "id": "abc"}], "name": "foo"}'
    out = FieldExtractCompressor().compress(payload, max_chars=80)
    parsed = json.loads(out)
    assert len(out) <= 80
    assert parsed["items"][0]["huge"] == ""
    assert parsed["items"][0]["id"] == "abc"
    assert parsed["name"] == "foo"


# ── E2. Budget-fill: no collapse cliff, keep leading full-length values ───────


@pytest.mark.parametrize("name", sorted(_JSON_FIXTURES))
@pytest.mark.parametrize("budget", [2000, 1200, 800])
def test_final_tier_fills_the_budget(name: str, budget: int) -> None:
    """The final tier fills the budget rather than collapsing far under it: more
    than half the budget is always used (a naive depth-collapse left 15-50% —
    the cliff documented for the SchemaPruning final tier). Lists fill at item
    granularity (coarser than dicts), hence the > 50% — not > 90% — bar here."""
    payload = _JSON_FIXTURES[name]
    out = FieldExtractCompressor().compress(payload, max_chars=budget)
    assert len(out) <= budget
    assert len(out) > 0.5 * budget, f"{name}@{budget}: only {len(out) / budget:.0%} of budget used"


def test_dict_final_tier_fills_budget_tightly() -> None:
    """A dict's skeleton+enrich fills the budget tightly (the per-key greedy has
    fine granularity), unlike the coarse list-item case."""
    cfg = _wide_config_dict(40)
    for budget in (800, 1200, 2000):
        out = FieldExtractCompressor().compress(cfg, max_chars=budget)
        assert len(out) <= budget
        assert len(out) >= 0.9 * budget, f"@{budget}: only {len(out) / budget:.0%} used"


def test_skeleton_keeps_all_top_level_keys_when_it_fits() -> None:
    """When the all-stub skeleton fits the budget, EVERY top-level key survives
    (FieldExtract's 'preserve key structure' contract); only when the stubs
    themselves overflow are trailing keys dropped."""
    cfg = _wide_config_dict(40)
    out = FieldExtractCompressor().compress(cfg, max_chars=1500)
    parsed = json.loads(out)
    assert "_truncated" not in parsed
    for i in range(40):
        assert f"service_{i}" in parsed, f"top-level key service_{i} dropped at a fitting budget"


def test_leading_short_values_survive_under_pressure() -> None:
    """Short scalar values in the leading content stay full-length under budget
    pressure (uniform string-capping would shred them; the greedy fill keeps
    leading values whole). Mirrors the bench s02 QA contract."""
    payload = json.dumps(
        {
            "page": {"next": "?page=2"},
            "users": [
                {"name": "Alice Park", "role": "admin", "dept": "Engineering"},
                {"name": "Bob Chen", "role": "developer", "dept": "Platform"},
                {"name": "Carla Ruiz", "role": "designer", "dept": "Product"},
            ]
            + [{"name": f"Filler {i}", "role": "viewer", "dept": "x" * 120} for i in range(20)],
        }
    )
    out = FieldExtractCompressor().compress(payload, max_chars=600)
    assert len(out) <= 600
    json.loads(out)
    # The leading user's full name + role survive intact (not truncated to a stub).
    assert "Alice Park" in out
    assert "admin" in out


# ── F. Passthrough / reachability ────────────────────────────────────────────


def test_short_input_passthrough() -> None:
    assert FieldExtractCompressor().compress("short", max_chars=100) == "short"


def test_fits_budget_passthrough_is_unchanged() -> None:
    """When the extracted form already fits, output equals the plain dump (no
    final-tier reshaping)."""
    text = json.dumps({"a": {"b": 1}, "c": {"d": 2}, "e": {"f": 3}})
    out = FieldExtractCompressor().compress(text, max_chars=10_000)
    assert json.loads(out) == json.loads(text)


def test_wide_config_dict_routes_to_extract_fields() -> None:
    """Confirms the fixture is genuinely reachable via auto_select (nested >= 3,
    no array >= 20) — the final tier is not dead code."""
    assert (
        auto_select_strategy(_wide_config_dict(40), max_chars=500)
        == CompressionStrategy.EXTRACT_FIELDS
    )


# ── E3. Monotonicity: a larger budget never shows less content (the 4B fix) ───


def _preserved_leaves(obj: object, original: object) -> int:
    """Count preserved ORIGINAL scalar leaves — the monotonicity metric.

    An output scalar counts 1 iff the source holds a scalar AT THE SAME PLACE and
    the output is that value, or (for a string) a ``"…"``-truncated non-empty
    prefix of it. Place is the same key in a dict and the same index in a list:
    the fill keeps leading list items in order and never moves a value to another
    key. Everything generated therefore scores 0 without being recognised by its
    text: a key the source lacks (``_truncated``), a shape stub standing where
    the source has a container, the left-out marker ``"..."``, an empty container.
    No key or value is skipped by name or pattern, so a real ``_truncated_x`` key
    or a real value containing ``omitted`` is scored like any other.

    One collision is left, and cannot be settled from the output alone: a
    generated string that EQUALS the source string at the same place — the list
    marker ``"... (1 of 2 items omitted)"`` landing on an omitted item that is
    literally that text, or the left-out marker on a value that is literally
    ``"..."``. Those score 1. No fixture here holds such a value except the test
    that pins the literal ``"..."`` case."""
    _absent = object()

    def count(o: object, src: object) -> int:
        if src is _absent:
            return 0  # nothing in the source stands at this place
        if isinstance(o, dict):
            if not isinstance(src, dict):
                return 0
            return sum(count(v, src.get(k, _absent)) for k, v in o.items())
        if isinstance(o, list):
            if not isinstance(src, list):
                return 0
            return sum(count(e, src[i] if i < len(src) else _absent) for i, e in enumerate(o))
        if isinstance(src, (dict, list)):
            return 0  # a scalar standing where the source has a container is a stub
        if isinstance(o, str):
            if not isinstance(src, str):
                return 0  # a string standing for a non-string scalar is generated
            if o == src:
                return 1
            prefix = o[:-3] if o.endswith("...") else ""
            return 1 if prefix and src.startswith(prefix) else 0
        return 1 if o == src and type(o) is type(src) else 0

    return count(obj, original)


def test_bare_ellipsis_does_not_count_as_preserved_content() -> None:
    """A content-free ``"..."`` boundary fill preserves ZERO original characters, so
    neither the provenance metric nor the runtime guard may treat it as preserved.

    Regression for the empty-prefix bug: ``"..."[:-3] == ""`` and every string
    ``.startswith("")``, so a bare ``"..."`` was falsely read as a truncated prefix of
    any source string. An ORIGINAL value that is literally ``"..."`` is still matched
    by equality and scores 1.
    """
    # Metric: a generated bare "..." against a real source scalar -> 0.
    assert _preserved_leaves({"payload": "..."}, {"payload": "secret"}) == 0
    # Metric: a genuine "..."-truncated prefix of the source -> 1.
    assert _preserved_leaves({"payload": "sec..."}, {"payload": "secret"}) == 1
    # Metric: an original value that is literally "..." -> matched by equality -> 1.
    assert _preserved_leaves({"payload": "..."}, {"payload": "..."}) == 1

    comp = FieldExtractCompressor()
    # Runtime guard mirrors the metric on the same cases.
    assert comp._fill_preserves_source({"payload": "..."}, {"payload": "secret"}) is False
    assert comp._fill_preserves_source({"payload": "sec..."}, {"payload": "secret"}) is True
    assert comp._fill_preserves_source({"payload": "..."}, {"payload": "..."}) is True

    # End-to-end (codex's repro): at a tight budget the bulky payload has room for no
    # character of its own, so the surviving "id" is the ONLY preserved leaf. The
    # payload reads "...": it used to read "", chosen then as the cheaper of two
    # content-free forms, but "" is also what an empty source value looks like, so
    # the left-out stub is now the marker (3 characters; this output is exactly 31).
    source = {"id": "abc", "payload": "x" * 100}
    raw = comp._fit_extracted(source, 31)
    assert len(raw) == 31
    out = json.loads(raw)
    assert out["id"] == "abc"
    assert out["payload"] == "..."  # left out, and says so
    assert _preserved_leaves(out, source) == 1  # only "id":"abc", NOT the "..."


# ── A top-level value left out of an object says so ──────────────────────────
#
# Each test says which kind it is: BEHAVIOR (it fails against the alternative its
# docstring names — the old ``""`` stub unless it says otherwise) or
# COMPATIBILITY (it holds either way and guards the change's edges).


def _bundled_thread() -> tuple[str, dict[str, str]]:
    from memtomem_stm.demo_server import demo_issue_thread

    fn = getattr(demo_issue_thread, "fn", demo_issue_thread)
    text = fn()
    return text, json.loads(text)


def test_left_out_string_is_marked_not_emptied() -> None:
    """BEHAVIOR. The bundled issue thread at the budget the proxy hands over under
    the Korean preset (65% of 10,036): the one section with no room reads
    ``"..."``, and no section reads ``""``."""
    text, source = _bundled_thread()
    out = json.loads(FieldExtractCompressor().compress(text, max_chars=6524))
    assert list(out) == list(source)
    assert out["Reproduction"] == "..."
    assert "" not in out.values()
    assert out["Final decision"] == source["Final decision"]


def test_empty_source_string_stays_distinguishable_from_a_left_out_one() -> None:
    """BEHAVIOR. An empty source value stays ``""`` and a left-out one reads
    ``"..."``, so the two can be told apart."""
    source = {"note": "", "body": "x" * 100, "id": 7}
    raw = FieldExtractCompressor()._fit_extracted(source, 36)
    assert raw == '{"note": "", "body": "...", "id": 7}'
    assert len(raw) == 36  # no room for a character of ``body``


def test_oversized_scalar_left_out_is_marked() -> None:
    """BEHAVIOR. A non-string scalar too long to keep as its own stub is marked
    the same way."""
    source = {"n": 10**90, "body": "x" * 100, "id": 7}
    out = json.loads(FieldExtractCompressor()._fit_extracted(source, 40))
    assert out == {"n": "...", "body": "...", "id": 7}


def test_string_no_longer_than_the_marker_is_its_own_stub() -> None:
    """BEHAVIOR (against a stub that marks every non-empty string). Showing a
    string whose JSON form fits in the marker's costs nothing more than marking
    it, so it is kept; otherwise the all-marker skeleton (24 characters here)
    would not fit this budget and the whole object would floor to ``{}``."""
    out = FieldExtractCompressor()._fit_extracted({"a": "x", "b": "y" * 100}, 22)
    assert out == '{"a": "x", "b": "..."}'
    assert len(out) == 22


def test_own_stub_rule_counts_serialized_length() -> None:
    """BEHAVIOR (against ``len(value) <= 3``). The rule compares JSON forms, which
    is what the budget counts: two newlines serialize to six characters and are
    marked, two Hangul characters serialize to four and are kept."""
    c = FieldExtractCompressor()
    assert c._fit_extracted({"a": "\n\n", "b": "y" * 100}, 24) == '{"a": "...", "b": "..."}'
    assert c._fit_extracted({"a": "한글", "b": "y" * 100}, 23) == '{"a": "한글", "b": "..."}'


def test_literal_ellipsis_beside_a_left_out_value_scores_one_leaf() -> None:
    """BEHAVIOR for the metric: a source value that is literally ``"..."`` beside a
    left-out one gives two ``"..."`` values, of which one is the source's. Scoring
    against the whole source pool counted both.

    COMPATIBILITY for the compressor: the literal value survives as itself."""
    source = {"a": "...", "b": "x" * 100}
    out = json.loads(FieldExtractCompressor()._fit_extracted(source, 24))
    assert out == {"a": "...", "b": "..."}
    assert _preserved_leaves(out, source) == 1


def test_left_out_marker_moves_the_skeleton_threshold() -> None:
    """BEHAVIOR. The marker makes the all-stub skeleton 3 characters longer per
    marked value, so the budget at which every key is kept moves up by that much.
    Here it was 48 and is 51; from 48 to 50 the object now drops to the
    keys-omitted marker, where it used to show ``a`` and ``b`` in full."""
    c = FieldExtractCompressor()
    data = {"a": [0, 1, 2, 3], "b": [0], "blob": "x" * 100}
    for budget in (48, 49, 50):
        assert c._fit_extracted(data, budget) == '{"_truncated": "3 of 3 keys omitted"}'
    assert json.loads(c._fit_extracted(data, 51))["blob"] == "xxxxxxx..."


def test_marker_can_cost_a_sibling_more_than_its_own_length() -> None:
    """BEHAVIOR. The content given up for a marker is not bounded by its 3
    characters: at a budget where a sibling fit exactly, that sibling becomes the
    shortened value. With the ``""`` stub this budget kept the whole array."""
    out = FieldExtractCompressor()._fit_extracted({"a": ["z" * 60, 1], "b": "x" * 100}, 83)
    assert json.loads(out) == {
        "a": ["z" * 27 + "...", "... (1 of 2 items omitted)"],
        "b": "...",
    }
    assert len(out) <= 83


def test_losses_the_marker_does_not_cover() -> None:
    """BEHAVIOR (both outputs differ from the ``""`` stub's). The marker is for a
    top-level value kept as its stub. Two paths stay unmarked and are reached at
    these budgets only because the skeleton grew:

    * a nested object pushed onto the shortened path can lose a trailing key with
      no ``_truncated`` marker when that marker does not fit (``y`` here; with the
      ``""`` stub both nested strings fit);
    * when not even the keys-omitted marker fits, the object floors to ``{}``
      (it was ``{"a": ""}``)."""
    c = FieldExtractCompressor()
    nested = c._fit_extracted({"a": {"x": "abc", "y": "def"}, "b": "z" * 100}, 41)
    assert json.loads(nested) == {"a": {"x": "abc"}, "b": "..."}
    assert c._fit_extracted({"a": "x" * 100}, 11) == "{}"


def test_object_that_fits_whole_is_returned_whole() -> None:
    """BEHAVIOR (against the marker without the whole-object check; with the old
    ``""`` stub these budgets returned the object too). A shape stub can be longer
    than its container — ``"[1 items]"`` for ``[0]`` — and the two markers add 6
    more, so the all-stub skeleton (42 characters here, 36 with ``""`` stubs)
    overflows budgets the compact object (36) fits. The object is returned, not
    the keys-omitted marker. ``compress`` is given the indented form so the router's own
    whole-value check (on that form, 52 characters) does not answer first."""
    data = {"a": [0], "b": "xxxx", "c": "xxxx"}
    compact = json.dumps(data)
    assert len(compact) == 36
    c = FieldExtractCompressor()
    for budget in range(36, 52):
        assert c.compress(json.dumps(data, indent=2), max_chars=budget) == compact, budget
    assert c._fit_extracted(data, 35) == "{}"


def test_metric_scores_by_place_not_by_text() -> None:
    """BEHAVIOR for the metric. A generated placeholder whose text equals a real
    value elsewhere in the source must not score.

    * The keys-omitted marker ``"4 of 4 keys omitted"`` under the generated
      ``_truncated`` key, in a source whose key ``d`` holds that very text.
    * The left-out first item of a list whose second item is literally
      ``"..."``.
    * A shape stub whose text equals a string inside the container it replaced."""
    source = {"a": "x" * 100, "b": "y" * 100, "c": "z" * 100, "d": "4 of 4 keys omitted"}
    assert _preserved_leaves({"_truncated": "4 of 4 keys omitted"}, source) == 0
    assert _preserved_leaves({"d": "4 of 4 keys omitted"}, source) == 1

    listed = ["x" * 100, "..."]
    assert _preserved_leaves(["...", "... (1 of 2 items omitted)"], listed) == 0
    assert _preserved_leaves(["xx...", "..."], listed) == 2

    # A shape stub standing where the source has a container, when that container
    # holds a string with the stub's text.
    assert _preserved_leaves({"a": "[2 items]"}, {"a": ["[2 items]", "x" * 100]}) == 0


def test_bundled_thread_fill_is_monotone_and_within_budget() -> None:
    """COMPATIBILITY. Over the bundled thread, output never exceeds the budget
    and the source characters it preserves never decrease as the budget grows."""
    text, source = _bundled_thread()
    c = FieldExtractCompressor()

    def preserved_chars(out: dict[str, str]) -> int:
        total = 0
        for key, value in out.items():
            if key not in source:
                continue  # the keys-omitted marker of the smallest budgets
            src = source[key]
            if value == src:
                total += len(src)
            elif value != "..." and value.endswith("...") and src.startswith(value[:-3]):
                total += len(value) - 3
        return total

    prev = -1
    for budget in range(40, len(text) + 60, 3):
        raw = c.compress(text, max_chars=budget)
        assert len(raw) <= budget, budget
        chars = preserved_chars(json.loads(raw))
        assert chars >= prev, budget
        prev = chars
    assert prev == sum(len(v) for v in source.values())


_LIST_MONO_FIXTURES: dict[str, object] = {
    # The canonical regression: a bulky nested field on the FIRST element. The
    # old `_take`-based enrichment flipped element 0 into a longer-but-emptier
    # marker as the budget grew (content 4 @ 62 -> 2 @ 63).
    "bulky_first": [{"a": 1, "b": {"c": "deep", "d": [10, 20]}}, {"a": 2}, {"a": 3}],
    "wide_records": [{"id": i, "v": "x" * (i % 7)} for i in range(40)],
    "nested_lists": [[1, 2, 3], [4, 5], [6]],
    "strings": ["x" * 30, "y" * 20, "z" * 10, "short"],
    "mixed": [{"x": "hello world", "y": [1, 2, 3]}, {"x": "hi"}, {"z": 9}],
    "big_dicts": _big_list_of_dicts(8, 6),
}


@pytest.mark.parametrize("name", sorted(_LIST_MONO_FIXTURES))
def test_list_root_content_is_monotone_in_budget(name: str) -> None:
    """For a list root, a LARGER budget must never preserve FEWER original leaves
    in the final tier.

    ``_take``'s content is non-monotone in its budget (a larger child budget can
    flip a value into a longer-but-emptier ``_truncated`` marker), so any search
    that maximizes the per-child budget regresses. ``_fit_monotone`` keeps the
    prefix shape but makes every degree of freedom monotone. Budgets are swept
    CONTIGUOUSLY so a one-char cliff cannot hide between sampled points; output
    is asserted valid + within budget at every step too.

    Exercises ``_fit_extracted`` (the final tier the 4B fix rewrites) directly,
    the same surface the design probe swept. The ``_compress_json`` *router* in
    front of it had a SEPARATE non-monotonicity — it preferred a fixed 5-item
    ``indent=2`` head preview over the budget-filling compact final tier — now
    fixed and covered by the E4 router tests below.
    """
    fixture = _LIST_MONO_FIXTURES[name]
    data = json.loads(fixture) if isinstance(fixture, str) else fixture
    compressor = FieldExtractCompressor()
    prev: int | None = None
    for budget in range(2, len(json.dumps(data)) + 5):
        out = compressor._fit_extracted(data, budget)
        parsed = json.loads(out)  # always valid JSON
        assert len(out) <= max(2, budget), f"{name}@{budget}: {len(out)} over budget"
        leaves = _preserved_leaves(parsed, data)
        if prev is not None:
            assert leaves >= prev, f"{name}@{budget}: content regressed {prev} -> {leaves}"
        prev = leaves


def test_small_list_keeps_markerless_prefix_below_marker_width() -> None:
    """Below the omission-marker's width, a SMALL list keeps a markerless leading
    prefix instead of collapsing to ``[]``. The marker tier is unreachable for such
    a value (its full form is cheaper than the marker), so dropping the marker
    stays monotone. ``_fit_extracted([1, 2, 3], 8)`` regressed to ``[]`` mid-review.
    """
    c = FieldExtractCompressor()
    assert c._fit_extracted([1, 2, 3], 8) == "[1, 2]"
    assert c._fit_extracted([1, 2, 3], 5) == "[1]"
    assert json.loads(c._fit_extracted([1, 2, 3], 2)) == []  # the true floor


def test_huge_boundary_item_does_not_scan_quadratically() -> None:
    """A huge leading item under a tight budget must bound the boundary cap by the
    budget, not the item's full size — otherwise the scan is quadratic and hangs.
    The fixed path is sub-millisecond; the generous bound only catches a regression
    back to O(item_size**2)."""
    import time

    c = FieldExtractCompressor()
    start = time.perf_counter()
    out = c._fit_extracted(["x" * 100_000, "y"], 100)
    elapsed = time.perf_counter() - start
    assert len(out) <= 100
    json.loads(out)  # valid JSON
    assert elapsed < 1.0, f"boundary scan took {elapsed:.2f}s (quadratic regression?)"


def test_list_string_element_budgeted_by_serialized_length() -> None:
    """A list string element that needs JSON escaping must be budgeted by its
    SERIALIZED length, not raw char count. Otherwise _fit_monotone returns an
    over-budget candidate, the frame rejects it, and fitting content (a truncated
    string, then the cheap tail item) is wrongly dropped to a marker. (`['"'*20,
    'ok']` at max_chars=45 emitted only the omission marker mid-review.)"""
    c = FieldExtractCompressor()
    out45 = c._fit_extracted(['"' * 20, "ok"], 45)
    parsed45 = json.loads(out45)
    assert len(out45) <= 45
    # A truncated escaped-string element survives instead of marker-only output.
    assert isinstance(parsed45[0], str) and parsed45[0].startswith('"')
    out50 = c._fit_extracted(['"' * 20, "ok"], 50)
    assert len(out50) <= 50
    assert "ok" in json.loads(out50)  # the cheap tail survives once there is room


# ── E4. Router monotonicity: the _compress_json head-preview cliff is gone ─────
#
# These exercise ``_compress_json`` DIRECTLY (like E3 hits ``_fit_extracted``):
# the public ``compress`` short-circuits and returns the input verbatim once it
# fits the budget, which masks the router at the very budgets where the cliff
# lived. The router now emits the WHOLE value as ``indent=2`` pretty JSON when it
# fits (lossless, max content) and otherwise hands every overflow to the
# budget-filling final tier — instead of preferring a fixed 5-item pretty head
# preview that carried fewer leaves than the compact tier did at a smaller budget.


_ROUTER_LIST_FIXTURES: dict[str, object] = {
    # Each hit the old router cliff: at the budget where the fixed 5-item
    # ``indent=2`` head preview just fit, the router returned it (few leaves) even
    # though the compact final tier carried MORE leaves one char below.
    "ints_50": list(range(50)),  # leaves 9 @ 60 -> 5 @ 61 pre-fix
    "small_dicts_100": [{"id": i, "name": f"item{i}"} for i in range(100)],  # 15 @ 246 -> 10 @ 247
    "short_strings": [f"val-{i}" for i in range(40)],
    "nested_lists": [[i, i + 1, i + 2] for i in range(20)],
}


@pytest.mark.parametrize("name", sorted(_ROUTER_LIST_FIXTURES))
def test_list_root_monotone_through_router(name: str) -> None:
    """For a LIST root, a larger budget never preserves fewer leaves through the
    full router. Pre-fix the fixed ``indent=2`` head preview undercut the compact
    final tier; routing every overflow through ``_fit_extracted`` (itself monotone
    for lists, the 4B fix) removes the cliff. Budgets swept CONTIGUOUSLY."""
    data = _ROUTER_LIST_FIXTURES[name]
    c = FieldExtractCompressor()
    prev: int | None = None
    for budget in range(2, len(json.dumps(data, indent=2)) + 5):
        out = c._compress_json(data, budget)
        parsed = json.loads(out)  # always valid JSON
        assert len(out) <= max(2, budget), f"{name}@{budget}: {len(out)} over budget"
        leaves = _preserved_leaves(parsed, data)
        if prev is not None:
            assert leaves >= prev, f"{name}@{budget}: content regressed {prev} -> {leaves}"
        prev = leaves


_FLAT_DICT_FIXTURES: dict[str, object] = {
    # Scalar-only dicts: the dict final tier (skeleton + scalar enrich) is itself
    # monotone, so end-to-end monotonicity holds once the router preview cliff is
    # gone. Dicts with NESTED collections are covered by the E5 dict-final-tier
    # monotonicity tests below (``_enrich_dict_monotone`` closed the dict analog
    # of the list 4B fix).
    "string_values_30": {f"k{i}": f"value-{i}" for i in range(30)},
    "mixed_scalars": {f"f{i}": (i if i % 2 else f"s{i}") for i in range(25)},
}


@pytest.mark.parametrize("name", sorted(_FLAT_DICT_FIXTURES))
def test_flat_dict_monotone_through_router(name: str) -> None:
    """A scalar-only DICT root is monotone end-to-end once the router no longer
    prefers the lossy ``indent=2`` preview (its final tier carries no nested
    collection that ``_take`` could flip into an emptier marker)."""
    data = _FLAT_DICT_FIXTURES[name]
    c = FieldExtractCompressor()
    prev: int | None = None
    for budget in range(2, len(json.dumps(data, indent=2)) + 5):
        out = c._compress_json(data, budget)
        parsed = json.loads(out)
        assert len(out) <= max(2, budget), f"{name}@{budget}: {len(out)} over budget"
        leaves = _preserved_leaves(parsed, data)
        if prev is not None:
            assert leaves >= prev, f"{name}@{budget}: content regressed {prev} -> {leaves}"
        prev = leaves


@pytest.mark.parametrize(
    "data",
    [
        list(range(50)),
        [{"id": i, "name": f"item{i}"} for i in range(30)],
        {"a": 1, "b": 2, "items": [{"x": i, "y": f"v{i}"} for i in range(20)], "tail": "end"},
        {f"k{i}": "x" * 50 for i in range(10)},
    ],
)
def test_router_pretty_output_is_always_lossless(data: object) -> None:
    """The router emits ``indent=2`` pretty JSON ONLY for the WHOLE value (the
    lossless tier); every overflow is the compact final tier. So whenever the
    output is pretty (contains a newline) it must round-trip to the original data
    EXACTLY — never a lossy head preview. Holds for list AND dict roots,
    independent of the dict final tier's separate residual non-monotonicity."""
    c = FieldExtractCompressor()
    for budget in range(2, len(json.dumps(data, indent=2)) + 5):
        out = c._compress_json(data, budget)
        if "\n" in out:  # pretty (indent=2) => must be the full, lossless value
            assert json.loads(out) == data, f"@{budget}: pretty output is lossy"


def test_router_no_longer_prefers_lossy_preview() -> None:
    """Pin the canonical pre-fix regressions: a larger budget returned the bulky
    5-item ``indent=2`` preview (fewer leaves) than the compact tier carried one
    char below. After the fix the leaf count is non-decreasing across the
    boundary, for both a list-of-ints and a list-of-dicts root."""
    c = FieldExtractCompressor()
    ints: list[object] = list(range(50))
    assert _preserved_leaves(json.loads(c._compress_json(ints, 61)), ints) >= _preserved_leaves(
        json.loads(c._compress_json(ints, 60)), ints
    )
    dicts: list[object] = [{"id": i, "name": f"item{i}"} for i in range(100)]
    assert _preserved_leaves(json.loads(c._compress_json(dicts, 247)), dicts) >= _preserved_leaves(
        json.loads(c._compress_json(dicts, 246)), dicts
    )


def test_router_emits_whole_value_pretty_when_it_fits() -> None:
    """A value that fits in full is emitted losslessly as ``indent=2`` pretty JSON
    for containers — the readable tier the router still keeps."""
    c = FieldExtractCompressor()
    d = {"name": "svc", "port": 8080, "tags": ["a", "b"]}
    out = c._compress_json(d, 500)
    assert "\n" in out and json.loads(out) == d  # pretty + lossless
    lst = [1, 2, 3]
    out2 = c._compress_json(lst, 100)
    assert "\n" in out2 and json.loads(out2) == lst


# ── E5. Monotonicity: the DICT final tier (the dict analog of the 4B list fix) ─
#
# The old dict enrich filled the budget with a per-key greedy ``_take`` search.
# That was non-monotone two ways: (1) ``_take``'s own content flips to a
# longer-but-emptier marker as its budget grows (the 4B root cause), and (2) the
# per-key greedy let a growing budget hand an EARLIER key more budget, displacing
# a LATER key. ``_enrich_dict_monotone`` replaces it with ``_fit_monotone``'s
# discipline — a growing full-value prefix plus ONE partial boundary, every other
# key kept as its stub — so only one key is ever partial and a larger budget never
# shows fewer leaves on a dict root.


_DICT_MONO_FIXTURES: dict[str, object] = {
    # cfg (a nested dict) used to enrich to a marker-only form that displaced the
    # trailing ``tags`` content as the budget grew.
    "displacing_coll": {
        "name": "app",
        "cfg": {f"o{i}": i for i in range(15)},
        "tags": list(range(20)),
    },
    # An early bulky collection used to steal budget from a later collection.
    "early_big_late": {
        "A": [{"p": i, "q": f"v{i}"} for i in range(15)],
        "B": {"x": 1, "y": 2, "z": 3},
    },
    # A huge leading scalar must not crowd out short later identifiers.
    "oversized_first": {"blob": "x" * 300, "id": "abc", "name": "Alice", "cfg": {"a": 1, "b": 2}},
    # Wide config: every value a nested dict; fill must stay tight AND monotone.
    "wide_config": _wide_config_dict(20),
    "nested_lists": {
        "a": 1,
        "b": 2,
        "items": [{"x": i, "y": f"v{i}"} for i in range(20)],
        "tail": "end",
    },
    "flat_scalars": {f"k{i}": f"value-{i}" for i in range(25)},
    "deep": {"l1": {"l2": {"l3": {"l4": [1, 2, 3], "id": "x"}, "k": "v"}, "m": 5}, "n": 9},
    # Empty-nested values (0 original scalars): a full ``{"x": []}`` must not score
    # below its ``{1 keys}`` stub — the metric counts both as 0 preserved content.
    "empty_nested": {"a": {"x": []}, "b": "tail", "c": [[], {}], "d": 5},
}


@pytest.mark.parametrize("name", sorted(_DICT_MONO_FIXTURES))
def test_dict_root_content_is_monotone_in_budget(name: str) -> None:
    """For a dict root, a LARGER budget must never preserve FEWER original leaves
    in the final tier. Budgets are swept CONTIGUOUSLY so a one-char cliff cannot
    hide between sampled points; output is asserted valid + within budget too."""
    fixture = _DICT_MONO_FIXTURES[name]
    data = json.loads(fixture) if isinstance(fixture, str) else fixture
    c = FieldExtractCompressor()
    prev: int | None = None
    for budget in range(2, len(json.dumps(data)) + 5):
        out = c._fit_extracted(data, budget)
        parsed = json.loads(out)  # always valid JSON
        assert len(out) <= max(2, budget), f"{name}@{budget}: {len(out)} over budget"
        leaves = _preserved_leaves(parsed, data)
        if prev is not None:
            assert leaves >= prev, f"{name}@{budget}: content regressed {prev} -> {leaves}"
        prev = leaves


def test_dict_single_partial_boundary_no_cross_key_displacement() -> None:
    """The canonical pre-fix cross-key regression: as the budget grows one char,
    an early collection used to grab more budget and an emptier-marker form
    displaced a later key (content dropped). With a single partial boundary the
    leaf count is non-decreasing across that exact boundary."""
    c = FieldExtractCompressor()
    data = {
        "A": [{"p": i, "q": f"v{i}", "r": [i, i + 1]} for i in range(15)],
        "B": {"x": 1, "y": 2, "z": 3, "w": 4},
    }
    prev = -1
    for budget in range(2, 200):
        leaves = _preserved_leaves(json.loads(c._fit_extracted(data, budget)), data)
        assert leaves >= prev, f"@{budget}: regressed {prev} -> {leaves}"
        prev = leaves


def test_dict_oversized_scalar_ranked_last_preserves_short_siblings() -> None:
    """A huge scalar value is ranked LAST, so short, high-value siblings land in
    the full prefix instead of being crowded into the boundary/marker. Mirrors the
    contract behind test_later_short_scalars_* but through the new enrich path."""
    c = FieldExtractCompressor()
    data = {"blob": "x" * 500, "id": "abc", "name": "Alice", "flag": True}
    out = c._fit_extracted(data, 120)
    parsed = json.loads(out)
    assert len(out) <= 120
    assert parsed["id"] == "abc"
    assert parsed["name"] == "Alice"
    assert parsed["flag"] is True
    assert parsed["blob"] != "x" * 500  # the huge value is the one that degrades


def test_dict_small_container_full_fits_after_larger_prefix_overflows() -> None:
    """The full-prefix search must take the MAX fitting prefix, not stop at the
    first overflow: a small container's FULL form is SHORTER than its ``{N items}``
    stub, so a longer prefix can fit after a shorter one overflows. Here both ``a``
    and ``b`` fit fully at a budget where the (b-stub) prefix-of-1 overflows — the
    early-break search wrongly stubbed ``b``."""
    c = FieldExtractCompressor()
    data = {"a": [0, 1, 2, 3], "b": [0], "blob": "x" * 100}
    # 51 is the smallest budget the all-stub skeleton fits, now that ``blob``'s
    # stub is the 3-character marker (it was 48), and so the budget at which the
    # prefix-of-1 (``b`` still a stub) overflows while both full values fit. With
    # the old ``""`` stub that prefix cost 49 and fit at 51, so the early-break
    # scenario is exercised here only under the marker's cost. The shift itself
    # is pinned in ``test_left_out_marker_moves_the_skeleton_threshold``.
    out = c._fit_extracted(data, 51)
    parsed = json.loads(out)
    assert len(out) <= 51
    assert parsed["a"] == [0, 1, 2, 3]
    assert parsed["b"] == [0]  # the small container survives FULL, not "[1 items]"


def test_dict_empty_nested_value_is_monotone_against_its_stub() -> None:
    """A key whose whole value is empty-nested (``{"x": []}`` — zero original
    scalars) must not score below its ``{1 keys}`` stub as the budget grows. The
    stub preserves no original scalar (counts 0); so does the full empty-nested
    value, so promoting it to full is monotone. Pre-metric-fix this regressed from
    2 -> 1 'leaves' at the budget where the full value first fit, because the stub
    string was wrongly counted as a preserved leaf."""
    c = FieldExtractCompressor()
    data = {"a": {"x": []}, "b": "tail"}
    prev = -1
    for budget in range(2, len(json.dumps(data)) + 5):
        leaves = _preserved_leaves(json.loads(c._fit_extracted(data, budget)), data)
        assert leaves >= prev, f"@{budget}: regressed {prev} -> {leaves}"
        prev = leaves


@pytest.mark.parametrize(
    "data",
    [
        # A real list value containing the word "omitted" must not be mistaken for a
        # generated omitted-count marker by the boundary guard.
        {"a": ["a real omitted note", "tail"], "b": "x" * 40, "c": [1, 2, 3]},
        # A real string value that reads like the in-array marker.
        {"a": {"label": "... (2 of 2 items omitted)", "note": "hello"}, "b": "x" * 40},
        # A real key whose name starts with the collision-safe marker prefix.
        {"outer": {"_truncated_real": "keep me", "z": "tail"}, "id": "abc", "pad": "y" * 40},
        # A real top-level _truncated* key.
        {"_truncated_x": "keep", "data": [{"v": i} for i in range(15)], "id": "z"},
    ],
)
def test_dict_provenance_not_pattern_for_markers(data: object) -> None:
    """Marker/placeholder detection is by PROVENANCE, not string pattern: a real
    value containing ``omitted`` or a real ``_truncated*`` key is genuine content,
    so the boundary guard must not drop it and the budget must stay monotone."""
    c = FieldExtractCompressor()
    prev = -1
    for budget in range(2, len(json.dumps(data)) + 5):
        out = c._fit_extracted(data, budget)
        assert len(out) <= max(2, budget), f"@{budget}: over budget"
        leaves = _preserved_leaves(json.loads(out), data)
        assert leaves >= prev, f"@{budget}: regressed {prev} -> {leaves}"
        prev = leaves


# ── E4. Linear fitting (#1220): same bytes as the prefix-rebuild algorithm ────


def _ref_scalar_or_str_prefix(s: str, max_chars: int) -> str:
    """The downward scan ``_fit_extracted`` used for oversized string/scalar roots."""
    for k in range(len(s), -1, -1):
        cand = json.dumps(s[:k], ensure_ascii=False)
        if len(cand) <= max_chars:
            return cand
    return '""'


class _PrefixRebuildReference(FieldExtractCompressor):
    """``_fit_monotone`` as it was before #1220: every candidate frame is built and
    re-serialized whole. It is the byte-for-byte oracle for the incremental length
    accounting. The recursion goes through this override too, so nested boundary
    items are fitted by the reference all the way down."""

    def _fit_monotone(self, value: object, budget: int) -> object:
        def dump(obj: object) -> str:
            return json.dumps(obj, ensure_ascii=False)

        if isinstance(value, str):
            if len(dump(value)) <= budget:
                return value
            lo, hi, best = 0, len(value), ""
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = value[:mid] + "..."
                if len(dump(cand)) <= budget:
                    best, lo = cand, mid + 1
                else:
                    hi = mid - 1
            return best
        if not isinstance(value, (dict, list)):
            return value if len(dump(value)) <= budget else ""
        if len(dump(value)) <= budget:
            return value

        marker_key = "_truncated"
        if isinstance(value, dict):
            is_dict = True
            items: list = sorted(
                value.items(),
                key=lambda kv: not isinstance(kv[1], (dict, list)) and len(dump(kv[1])) > 80,
            )
            existing = set(value)
            while marker_key in existing:
                marker_key += "_"
        else:
            is_dict = False
            items = list(enumerate(value))
        n = len(items)
        _MISSING = object()

        def frame(full_count: int, boundary: object, omitted: int) -> object:
            if is_dict:
                out: dict = {items[i][0]: items[i][1] for i in range(full_count)}
                if boundary is not _MISSING:
                    out[items[full_count][0]] = boundary
                if omitted > 0:
                    out[marker_key] = f"{omitted} of {n} keys omitted"
                return out
            lst: list = [items[i][1] for i in range(full_count)]
            if boundary is not _MISSING:
                lst.append(boundary)
            if omitted > 0:
                lst.append(f"... ({omitted} of {n} items omitted)")
            return lst

        def starved(child: object, source: object) -> bool:
            if child == "" and not isinstance(source, (dict, list, str)):
                return False
            return child in ({}, [], "") and source not in (None, {}, [], "", 0, False)

        full_k = 0
        for k in range(1, n + 1):
            if len(dump(frame(k, _MISSING, n - k))) <= budget:
                full_k = k
            else:
                break
        if full_k >= n:
            return value

        boundary_item = items[full_k][1]
        omitted_after = n - full_k - 1
        base = frame(full_k, _MISSING, omitted_after)
        base_empty = full_k == 0 and omitted_after == 0
        if is_dict:
            framing = len(dump(items[full_k][0])) + (2 if base_empty else 4)
        else:
            framing = 0 if base_empty else 2
        room = budget - len(dump(base)) - framing
        boundary_cand = self._fit_monotone(boundary_item, room) if room >= 0 else _MISSING
        if (
            boundary_cand is not _MISSING
            and not starved(boundary_cand, boundary_item)
            and len(dump(frame(full_k, boundary_cand, omitted_after))) <= budget
        ):
            return frame(full_k, boundary_cand, omitted_after)

        if full_k > 0:
            return frame(full_k, _MISSING, n - full_k)
        marker_only = frame(0, _MISSING, n)
        if len(dump(marker_only)) <= budget:
            return marker_only
        if len(dump(value)) <= len(dump(marker_only)):
            markerless_k = 0
            for k in range(1, n + 1):
                if len(dump(frame(k, _MISSING, 0))) <= budget:
                    markerless_k = k
                else:
                    break
            if markerless_k > 0:
                return frame(markerless_k, _MISSING, 0)
        return {} if is_dict else []


def _fit_corpus() -> list[object]:
    """Hand-picked shapes plus a seeded random batch. The random values mix the
    categories the length arithmetic has to get right: escaped and non-ASCII text,
    oversized scalars (ranked last in dicts), a real ``_truncated`` key (marker
    collision), empty containers, and nesting deep enough to recurse on a boundary."""
    import random

    rng = random.Random(1220)
    texts = ["", "a", "한글", 'q"uote', "back\\slash", "\n\t", "_truncated", "🙂", "x" * 90]

    def gen(depth: int) -> object:
        roll = rng.random()
        if depth <= 0 or roll < 0.35:
            return rng.choice(
                [
                    None,
                    True,
                    rng.randint(-(10**6), 10**6),
                    rng.choice(texts),
                    int("9" * rng.randint(1, 90)),
                    rng.choice(texts) * rng.randint(1, 4),
                ]
            )
        if roll < 0.7:
            return [gen(depth - 1) for _ in range(rng.randrange(0, 8))]
        out: dict = {}
        for _ in range(rng.randrange(0, 7)):
            key = rng.choice(["k", "_truncated", "_truncated_", "한", 'q"', "id"])
            out[key + str(rng.randrange(20))] = gen(depth - 1)
        if rng.random() < 0.3:
            out["_truncated"] = gen(0)
        return out

    hand: list[object] = [
        [{"id": i, "msg": f'item-{i}-"quoted"-한글'} for i in range(18)],
        {
            "_truncated": "real-val",
            **{f"k_{i}": [i, i + 1, {"nested": "v" * (i * 5)}] for i in range(12)},
        },
        [1, 2, 3],
        {"a": 1, "b": 2},
    ]
    # Every budget is checked, so cap each value's size to keep the test fast.
    batch: list[object] = []
    while len(batch) < 40:
        value = gen(rng.randrange(1, 5))
        if len(json.dumps(value, ensure_ascii=False)) <= 600:
            batch.append(value)
    return hand + batch


def test_fit_monotone_matches_prefix_rebuild_reference() -> None:
    """The incremental frame-length accounting must reproduce the prefix-rebuild
    algorithm byte for byte at every budget — ``json.dumps`` is compared rather
    than the objects, because dict equality ignores key order."""
    c, ref = FieldExtractCompressor(), _PrefixRebuildReference()
    for data in _fit_corpus():
        full_len = len(json.dumps(data, ensure_ascii=False))
        for budget in range(0, full_len + 3):
            got = json.dumps(c._fit_monotone(data, budget), ensure_ascii=False)
            want = json.dumps(ref._fit_monotone(data, budget), ensure_ascii=False)
            assert got == want, f"{data!r} @{budget}"
            if isinstance(data, (dict, list)):
                assert c._fit_extracted(data, budget) == ref._fit_extracted(data, budget)


def test_string_and_scalar_roots_match_downward_scan_reference() -> None:
    """Binary search over the root prefix must return what the downward scan did."""
    c = FieldExtractCompressor()
    big_num_lit = json.dumps(int("9" * 60), ensure_ascii=False)
    for budget in range(0, len(big_num_lit) + 3):
        want = (
            big_num_lit
            if len(big_num_lit) <= budget
            else _ref_scalar_or_str_prefix(big_num_lit, budget)
        )
        assert c._fit_extracted(int("9" * 60), budget) == want

    for s in ['한글-"quote"-\\backslash-' * 3, "\n\t" * 20, "🙂" * 30]:
        for budget in range(0, len(json.dumps(s, ensure_ascii=False)) + 3):
            take = json.dumps(c._take(s, budget), ensure_ascii=False)
            want = take if len(take) <= budget else _ref_scalar_or_str_prefix(s, budget)
            assert c._fit_extracted(s, budget) == want, f"{s!r} @{budget}"


def test_fit_monotone_serializes_linearly_on_large_array(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fitting must not re-serialize the growing prefix ``0..k`` for every ``k``.
    Counted in serialized characters rather than wall time so the check is
    deterministic: on this input the prefix rebuild serializes ~480x the input,
    the incremental path under 3x."""
    import memtomem_stm.proxy.compression as compression

    items = [{"id": i, "name": f"record_{i}", "payload": "x" * 40} for i in range(1500)]
    full = json.dumps(items, ensure_ascii=False)
    budget = int(len(full) * 0.8)  # ~1,200 of the 1,500 items fit in full

    real_dumps = json.dumps
    serialized = 0

    def counting_dumps(*args, **kwargs) -> str:
        nonlocal serialized
        out = real_dumps(*args, **kwargs)
        serialized += len(out)
        return out

    monkeypatch.setattr(compression.json, "dumps", counting_dumps)
    out = FieldExtractCompressor()._fit_extracted(items, budget)
    monkeypatch.undo()

    assert len(out) <= budget
    parsed = json.loads(out)
    assert isinstance(parsed, list) and len(parsed) > 1000
    assert serialized <= 8 * len(full), f"serialized {serialized / len(full):.0f}x the input"

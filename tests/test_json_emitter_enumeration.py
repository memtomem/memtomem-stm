"""Enumerate every raw ``json.dumps(..., ensure_ascii=False)`` in ``src/``.

``ensure_ascii=False`` keeps CJK and emoji readable and is the right default
here, but it also leaves a lone surrogate raw in the returned ``str`` — the
``UnicodeEncodeError`` then lands at whatever encodes that string later
(#757). Which sites need the surrogate-safe writer is a judgement call about
what happens to the result, and the four review rounds on #758 kept finding
another one because "every JSON document the CLI emits" was asserted from
reading ``cli/`` alone. It could not have been verified that way: a ``--json``
leg can serialize in ``proxy/``, which is exactly how
``selection_eval.to_json`` was missed.

So enumerate mechanically instead of claiming. Each file below carries the
reason its sites do *not* go through ``utils.json_out``. A new site — or one
removed — fails this test, which forces the same judgement to be made and
recorded rather than assumed.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "memtomem_stm"

# path relative to src/memtomem_stm → (count, why it is not routed)
#
# Every entry below is now *audited* — #761 closed the last of the unaudited
# ones — so each reason names which of these it is, and a new site must do the
# same rather than inheriting a neighbour's:
#
# - "Hashed or measured": consumed in-process (length, digest, substring scan)
#   and never encoded to bytes by us, so a surrogate cannot surface.
# - "Safe by ingest": the strings reaching it were escaped where they entered
#   the process, so nothing unencodable can be in the tree by the time it is
#   dumped. Prefer this over routing when the dumped length is measured, or
#   when the same values also reach a non-dumps encoder.
# - "Unreachable by construction": every path that could put such a value here
#   refuses it first.
# - "Guarded at the call site": it can raise, and the caller handles that.
ALLOWLIST: dict[str, tuple[int, str]] = {
    "proxy/compression.py": (
        25,
        "Reshapes an upstream response for the model. Safe as of #761, but "
        "by INGEST rather than by routing: ``_sanitize_nonfinite`` (behind "
        "``_mm_json_loads``) escapes lone surrogates in every parsed string, "
        "and ``manager._scrub_result_surrogates`` covers the tiers that never "
        "parse. Routing these 25 individually would have been worse — the "
        "budget probes measure ``len`` of a re-dumped tree, so they would "
        "count a form six characters shorter per surrogate than the one "
        "delivered, and the non-JSON tiers reach ``TextContent`` unparsed. "
        "Not counted, because it writes through ``json.JSONEncoder``: "
        "``_shorten_long_strings`` parses with plain ``json.loads`` and hands "
        "back nothing that fails its own ``.encode()``.",
    ),
    "proxy/selection_eval.py": (
        2,
        "Both left are privacy scans over an in-memory string, searched and "
        "discarded: the generated report, and the decoded dataset in "
        "``_reject_sensitive_decoded`` (#1240), which may hold the lone "
        "surrogates ``json.loads`` accepts and is never encoded. "
        "``to_json`` (echoed by a --json leg) and "
        "the canonical hash input are both routed — the latter encodes on "
        "the very next expression, so 'it is only hashed' did not make it "
        "safe (#757 round 5).",
    ),
    "mms/drift.py": (
        1,
        "Canonical form of a registry server, hashed by its only caller with "
        "an explicit ``.encode('utf-8')``. Unreachable with an unencodable "
        "value as of #761: every path that puts an entry into the registry "
        "gates it first — ``mms add`` and the discovery scan since #758, "
        "``mms import`` since #761 — and TOML cannot represent one either, so "
        "a stored entry cannot carry what this would fail to hash.",
    ),
    "server.py": (
        1,
        "MCP tool response text, serializing values parsed out of Core's "
        "nested candidate JSON. Safe as of #761: those values are escaped "
        "where they enter, by ``mcp_client._result_text`` (a surrogate the "
        "SDK decoded off Core's wire) and ``_core_json_loads`` (one a legal "
        "``\\ud800`` escape in Core's NESTED document would re-create after "
        "the first escape). Both are needed; neither alone closes it. The "
        "OTHER ingest into this file is the client's own tool arguments, "
        "which #761 did not cover because they arrive by a different path "
        "than any it audited; ``stm_memory_propose`` escapes its three "
        "strings itself as of #777.",
    ),
    "proxy/cache.py": (
        2,
        "HASHED, and unlike ``selection_eval``'s round-5 case the encode is "
        "right here and cannot raise: both feed ``_make_key``'s digest, whose "
        "own ``.encode(errors='surrogatepass')`` is the only encoder either "
        "string ever reaches. ``ensure_ascii=False`` is load-bearing rather "
        "than cosmetic — the default escaping renders an astral scalar as the "
        "same text as two lone surrogate code units, which aliased their two "
        "cache keys onto one row (#784). The envelope written to SQLite in "
        "the same module is routed through ``utils.json_out``.",
    ),
    "cli/hook_cmd.py": (
        1,
        "Renders a tool response into hook text; the hook's own emit fails "
        "open on an unencodable reply (#758).",
    ),
    "cli/proxy.py": (
        6,
        "All six are the ``claude mcp`` surfaces rather than documents: the "
        "add-json argv and the three manual-hint renderings, plus the probe in "
        "``_argv_spawn_error`` itself and the discarded encode preflight in "
        "``_resolve_eject_plan`` (#1282). The argv is checked before either "
        "verb spawns and every hint branch goes through ``_shell_join`` or "
        "``_disp`` (#754/#756/#758). The third hint branch renders the same "
        "fragment for a source mms does not write, where hand-editing is the "
        "only restore route (#955).",
    ),
}


def _stdlib_dumps_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names in *tree* that resolve to the stdlib ``json`` module and to
    ``json.dumps`` directly.

    Both spellings are already in this repository — ``import json`` and
    ``import json as _json`` — so matching the literal ``json.dumps`` would
    let a site in through the alias that is right there in two modules.
    """
    modules = set()
    directs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "json":
                    modules.add(alias.asname or "json")
        elif isinstance(node, ast.ImportFrom) and node.module == "json":
            for alias in node.names:
                if alias.name == "dumps":
                    directs.add(alias.asname or "dumps")
    return modules, directs


def _dumps_lines_in(tree: ast.Module) -> list[int]:
    """Sorted line numbers of stdlib ``dumps`` calls passing
    ``ensure_ascii=False``, under any binding the module established."""
    modules, directs = _stdlib_dumps_names(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_stdlib = (
            isinstance(fn, ast.Attribute)
            and fn.attr == "dumps"
            and isinstance(fn.value, ast.Name)
            and fn.value.id in modules
        ) or (isinstance(fn, ast.Name) and fn.id in directs)
        if not is_stdlib:
            continue
        if any(
            kw.arg == "ensure_ascii"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is False
            for kw in node.keywords
        ):
            lines.append(node.lineno)
    return sorted(lines)


def _raw_dumps_sites() -> dict[str, list[int]]:
    """``{relative path: [line, ...]}`` for stdlib ``json.dumps`` calls that
    pass ``ensure_ascii=False``.

    Matches on the resolved call, not on text: a search for the keyword also
    hits every ``json_out.dumps(..., ensure_ascii=False)``, which is the
    routed form and precisely what this test must not count.
    """
    found: dict[str, list[int]] = {}
    for path in sorted(SRC.rglob("*.py")):
        lines = _dumps_lines_in(ast.parse(path.read_text(encoding="utf-8")))
        if lines:
            # ``as_posix``, not ``str``: on Windows the latter renders
            # ``proxy\cache.py`` and matches nothing in the allowlist, so
            # every site would read as unclassified there.
            found[path.relative_to(SRC).as_posix()] = lines
    return found


def test_the_matcher_resolves_aliases_and_ignores_the_routed_writer() -> None:
    """The guard is only as good as what it can see.

    Asserts the *detected lines*, not the import bindings: checking the
    bindings alone would still pass with the call-matching half deleted, and
    there is no production ``from json import dumps`` site to catch that.

    Pins the three spellings that matter — the alias this repository already
    uses, a direct ``from json import dumps``, and the routed
    ``json_out.dumps``, which must never be counted (miscounting it would
    make every routed site read as a violation).
    """
    src = (
        "import json as _json\n"  # 1
        "from json import dumps as _d\n"  # 2
        "from memtomem_stm.utils import json_out\n"  # 3
        "a = _json.dumps({}, ensure_ascii=False)\n"  # 4  <- counted
        "b = _d({}, ensure_ascii=False)\n"  # 5  <- counted
        "c = json_out.dumps({}, ensure_ascii=False)\n"  # 6  <- routed, ignored
        "d = _json.dumps({})\n"  # 7  <- default ensure_ascii, ignored
    )
    assert _dumps_lines_in(ast.parse(src)) == [4, 5]


def test_every_unrouted_emitter_is_accounted_for() -> None:
    """A new ``json.dumps(..., ensure_ascii=False)`` must be classified.

    Failing here is not "you did something wrong" — it is a prompt to decide
    what happens to that string. If anything encodes it to bytes (a file, a
    socket, a SQLite column, a subprocess argument), route it through
    ``utils.json_out``; if it is only measured, hashed, or handed to a
    library that owns the encoding, add it below with that reason.
    """
    found = _raw_dumps_sites()

    unexpected = sorted(set(found) - set(ALLOWLIST))
    named = ", ".join(f"{f}:{found[f]}" for f in unexpected)
    assert not unexpected, f"unclassified raw json.dumps(ensure_ascii=False) site(s): {named}"

    stale = sorted(set(ALLOWLIST) - set(found))
    assert not stale, f"allowlist names file(s) with no such site left: {stale}"

    drifted = {
        f: (len(found[f]), ALLOWLIST[f][0]) for f in found if len(found[f]) != ALLOWLIST[f][0]
    }
    assert not drifted, f"site count changed (actual, allowed): {drifted}"


@pytest.mark.parametrize("path", sorted(ALLOWLIST))
def test_every_allowlist_entry_states_a_reason(path: str) -> None:
    """The allowlist is the record, so an entry without a reason is worthless
    — it would let the next site in on the strength of a number alone."""
    _, reason = ALLOWLIST[path]
    assert len(reason) > 40, path


# path relative to src/memtomem_stm → (count, why it is not a stdout document)
ECHOED_IN_PLACE: dict[str, tuple[int, str]] = {
    "cli/proxy.py": (
        1,
        "``mms gateway mode`` prints a JSON preview of the fields ``--apply`` "
        "would write, followed by sentences. It has no ``--json``: the output "
        "is a text report, and those are not written in ASCII (#1872).",
    ),
}


def _readable_dumps_in_echo(tree: ast.Module) -> list[int]:
    """Lines of ``click.echo(...)`` calls holding a ``dumps`` call, stdlib or
    routed, that passes ``ensure_ascii=False``.

    A tripwire for one spelling, not an inventory. A document serialized in
    one statement and echoed in another is not seen, and neither is one
    serialized in another module: that is how ``mms selection replay --json``
    was missed, which echoed ``SelectionEvaluationReport.to_json()``.
    """
    lines: list[int] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "echo"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "click"
        ):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            name = sub.func.attr if isinstance(sub.func, ast.Attribute) else None
            if isinstance(sub.func, ast.Name):
                name = sub.func.id
            if name is None or "dumps" not in name:
                continue
            if any(
                kw.arg == "ensure_ascii"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is False
                for kw in sub.keywords
            ):
                lines.append(node.lineno)
    return sorted(lines)


def test_the_echo_tripwire_sees_the_spellings_in_use() -> None:
    src = (
        "import click, json\n"  # 1
        "from memtomem_stm.utils import json_out\n"  # 2
        "from memtomem_stm.utils.json_out import dumps as _json_dumps\n"  # 3
        "from memtomem_stm.utils.json_out import dumps_for_stdout as _stdout_json\n"  # 4
        "click.echo(_json_dumps({}, indent=2, ensure_ascii=False))\n"  # 5  <- seen
        "click.echo(json_out.dumps({}, ensure_ascii=False))\n"  # 6  <- seen
        "click.echo(json.dumps({}, ensure_ascii=False))\n"  # 7  <- seen
        "click.echo(_stdout_json({}, indent=2))\n"  # 8  <- the stdout serializer
        "click.echo(json.dumps({}))\n"  # 9  <- ASCII by default
        "text = _json_dumps({}, ensure_ascii=False)\n"  # 10 <- not in an echo
        "click.echo(text)\n"  # 11 <- not seen: this is the limit
    )
    assert _readable_dumps_in_echo(ast.parse(src)) == [5, 6, 7]


def test_no_echo_serializes_a_readable_document_in_place() -> None:
    """A ``--json`` document goes to a stdout that may not be UTF-8, where
    readable JSON raises ``UnicodeEncodeError`` or is rewritten by a lossy
    error handler (#1872). ``utils.json_out.dumps_for_stdout`` picks the form
    from stdout; a ``dumps(..., ensure_ascii=False)`` written straight into
    ``click.echo`` does not."""
    found = {
        path.relative_to(SRC).as_posix(): lines
        for path in sorted(SRC.rglob("*.py"))
        if (lines := _readable_dumps_in_echo(ast.parse(path.read_text(encoding="utf-8"))))
    }
    counts = {path: len(lines) for path, lines in found.items()}
    assert counts == {path: count for path, (count, _) in ECHOED_IN_PLACE.items()}, (
        f"readable JSON echoed in place, use dumps_for_stdout: {found}"
    )

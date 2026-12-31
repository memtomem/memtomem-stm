"""Cross-file invariants between docs and the source of truth.

Pins drift between ``CONTRIBUTING.md`` / ``docs/`` and the things they
quote (``.github/workflows/ci.yml``, ``src/memtomem_stm/cli/proxy.py``).
A contributor updating one side without the other is otherwise invisible
in local testing and only surfaces through user confusion.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import re
import tomllib
from enum import Enum
from pathlib import Path
from types import UnionType
from typing import Union, get_args, get_origin

import pytest
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _matrix_block(workflow: str) -> str:
    """The text of a workflow's ``include:`` block.

    Read inside the matrix block rather than over the whole file: row-shaped
    text is legal in a ``run: |`` script, so a file-wide search proves the
    shape exists somewhere, not that the workflow runs it. The block ends at
    the first *content* line indented no deeper than ``include:`` itself —
    pyyaml is not a test dependency, and this needs no parser.
    """
    # Horizontal spaces only, here and in the row scan: ``\s`` matches a
    # newline, so a blank line would be read as indentation and merge the
    # constructs on either side of it.
    include = re.search(r"^([ ]*)include:[ ]*$", workflow, re.MULTILINE)
    assert include is not None, "core-compat advisory lost its matrix include block"
    body: list[str] = []
    for line in workflow[include.end() :].splitlines():
        stripped = line.strip()
        # A comment ends nothing in YAML, at any column, so it must not end the
        # block here either: treating one as the boundary hides every row below
        # it, and a hidden row is a row no guard checks.
        if stripped and not stripped.startswith("#"):
            if len(line) - len(line.lstrip()) <= len(include.group(1)):
                break
        body.append(line)
    return "\n".join(body)


def _matrix_rows(matrix: str) -> list[str]:
    """Every row of an ``include:`` block, as text, in order."""
    # A sequence marker may be followed by its first key or stand alone with
    # the mapping indented beneath it; both are rows, and a row spelling this
    # misses is a row the guards never see.
    marks = list(re.finditer(r"^([ ]*)-(?:[ ]|$)", matrix, re.MULTILINE))
    assert marks, "core-compat matrix declares no rows"
    # Rows are the items at the shallowest bullet indentation; a deeper bullet
    # is a nested sequence belonging to the row above it.
    indent = min(len(mark.group(1)) for mark in marks)
    bounds = [mark.start() for mark in marks if len(mark.group(1)) == indent] + [len(matrix)]
    return [matrix[start:end] for start, end in zip(bounds[:-1], bounds[1:], strict=True)]


def _row_values(row: str, key: str) -> list[str]:
    """The values a matrix row declares for ``key`` at its own key column.

    A row is a mapping, so its keys can be written in any order — a pattern
    anchored on ``- core:`` cannot see a row that opens with ``expected:``, and
    a row invisible to a guard is a row the guard never checks. Depth still
    matters: a ``core`` nested under some other key is not ``matrix.core``, and
    reading it as one would let the workflow install an empty version while the
    guard reports a covered release. Any YAML scalar spelling is accepted —
    matching only ``key: "`` would let ``'0.3.14'`` or a bare value slip past.
    """
    bullet = re.match(r"([ ]*)-([ ]*)", row)
    assert bullet is not None, f"core-compat matrix row is not a bullet:\n{row}"
    if bullet.group(2):
        key_column = len(bullet.group(1)) + 1 + len(bullet.group(2))
    else:
        # A bare marker puts the mapping on the following lines; its keys sit
        # at the indentation of the first content line under the marker.
        following = [
            line
            for line in row.splitlines()[1:]
            if line.strip() and not line.strip().startswith("#")
        ]
        assert following, f"core-compat matrix row declares no keys:\n{row}"
        key_column = len(following[0]) - len(following[0].lstrip())
        assert key_column > len(bullet.group(1)), (
            f"core-compat matrix row's keys are not indented under it:\n{row}"
        )
    return re.findall(
        rf"^(?:[ ]|-){{{key_column}}}{re.escape(key)}:[ ]*[\"\']?([^\"\'\s]*)[\"\']?[ ]*$",
        row,
        re.MULTILINE,
    )


def _core_compat_rows() -> list[str]:
    """Every matrix row the core-compat advisory declares, in order."""
    return _matrix_rows(_matrix_block(_read(".github/workflows/core-compat-advisory.yml")))


def _core_compat_versions() -> list[str]:
    """Every ``core:`` version the advisory matrix declares, in matrix order."""
    versions: list[str] = []
    for row in _core_compat_rows():
        found = _row_values(row, "core")
        assert len(found) == 1, (
            f"core-compat matrix row declares {len(found)} `core:` keys, expected one:\n{row}"
        )
        # The docs guard orders rows numerically to find the newest; a
        # pre-release spelling would mis-order silently, so refuse it loudly.
        assert re.fullmatch(r"\d+(\.\d+)*", found[0]), (
            f"core-compat row {found[0]!r} is not a dotted release version"
        )
        versions.append(found[0])
    return versions


def _json_fences(relative: str) -> list[dict[str, object]]:
    """Parse every JSON fence in a public Markdown file."""
    blocks = re.findall(r"```json\n(.*?)\n```", _read(relative), re.DOTALL)
    return [json.loads(block) for block in blocks]


def _fwd_slash(obj: object) -> object:
    """Normalize backslashes to forward slashes in every string leaf.

    ``Model().model_dump(mode="json")`` serializes ``Path`` fields with the
    host separator, so a default like ``Path("~/.memtomem/...")`` dumps to
    ``~\\.memtomem\\...`` on Windows. Docs always use forward slashes; compare
    both sides through this normalizer so the config-example pins are
    cross-platform (CI runs the suite on Windows too). No legitimate config
    string value carries an intentional backslash, so this is loss-free.
    """
    if isinstance(obj, str):
        return obj.replace("\\", "/")
    if isinstance(obj, dict):
        return {k: _fwd_slash(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fwd_slash(v) for v in obj]
    return obj


def _load_core_compat_smoke() -> object:
    """Import the tracked advisory script by path (``scripts/`` is not a package)."""
    path = REPO_ROOT / "scripts" / "core_compat_smoke.py"
    spec = importlib.util.spec_from_file_location("core_compat_smoke", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stmconfig_environment_defaults(
    model: type[BaseModel], prefix: tuple[str, ...] = ()
) -> dict[str, object]:
    """Flatten nested models using STM's settings delimiter.

    ``SubModel | None`` is traversed exactly like a bare ``SubModel``, because
    pydantic-settings builds the optional block from its ``__``-suffixed
    variables too. Collapsing such a field into one leaf would let the
    completeness assertion below stay green with a whole block undocumented, so
    ``SubModel | None`` is the *only* union this walker accepts: any other arm
    alongside a model (a second model, or a scalar the walker would silently
    ignore) is a hard failure rather than a silent leaf.
    """
    result: dict[str, object] = {}
    for name, field in model.model_fields.items():
        path = (*prefix, name)
        annotation = field.annotation
        nested: type[BaseModel] | None = None
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            nested = annotation
        elif get_origin(annotation) in (Union, UnionType):
            args = get_args(annotation)
            models = [arg for arg in args if isinstance(arg, type) and issubclass(arg, BaseModel)]
            others = [arg for arg in args if arg not in models and arg is not type(None)]
            if models and (len(models) > 1 or others):
                raise AssertionError(
                    f"{'.'.join(path)} unions a nested model with {len(models) - 1} other "
                    f"model(s) and {len(others)} non-None arm(s); teach this walker which "
                    "shape pydantic-settings builds before the environment reference can "
                    "claim completeness"
                )
            nested = models[0] if models else None
        if nested is not None:
            result.update(_stmconfig_environment_defaults(nested, path))
            continue
        suffix = "__".join(part.upper() for part in path)
        result[f"MEMTOMEM_STM_{suffix}"] = field.get_default(call_default_factory=True)
    return result


def _documented_default(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        return value if value else "empty"
    if isinstance(value, (list, dict)):
        return json.dumps(value, separators=(",", ":"), default=str)
    return str(value)


def _canonical_ci_test_filter() -> str:
    """The single CI ``test``-job ``pytest -m`` filter (the one with ``not bench_qa_meta``).

    Shared source of truth for the CLAUDE.md + README + CONTRIBUTING pins
    below: all three quickstarts must quote this verbatim, or a contributor
    runs straight into the ``bench_qa_*`` jobs CI deliberately splits into
    separate workflows.
    """
    ci = _read(".github/workflows/ci.yml")
    # Double-quoted ``pytest -m "…"`` is what the workflow uses today. If the
    # form ever changes (single quotes, ``run: |`` block, matrix variable),
    # this regex falls through to zero matches and we want a loud failure
    # pointing operators back here rather than a cryptic IndexError.
    ci_filters = re.findall(r'pytest -m "([^"]+)"', ci)
    test_job_filters = [f for f in ci_filters if "not bench_qa_meta" in f]
    if not test_job_filters:
        pytest.fail(
            "Could not locate CI's pytest filter — expected a double-quoted "
            '`pytest -m "…not bench_qa_meta…"` in .github/workflows/ci.yml. '
            "The workflow was likely refactored; update this helper and the "
            "docs that quote it (CLAUDE.md, README.md, CONTRIBUTING.md) together."
        )
    if len(test_job_filters) > 1:
        pytest.fail(
            "Multiple CI jobs now use `not bench_qa_meta` — this helper picks "
            "the first match, which may not be the one the docs should mirror. "
            f"Filters found: {test_job_filters!r}. Parse by job name or pin "
            "the canonical one explicitly."
        )
    return test_job_filters[0]


def test_contributing_pytest_command_matches_ci() -> None:
    """CONTRIBUTING.md's ``pytest -m`` filter must match the one in CI.

    The CI ``test`` job filters out ``bench_qa_meta`` (intentional-failure
    self-tests — see ``pyproject.toml`` markers table) and
    ``bench_qa_llm_judge`` (requires ``OPENAI_API_KEY`` / ``ANTHROPIC_API_KEY``)
    among others. A shorter filter in CONTRIBUTING leads new contributors
    straight into those expected failures.
    """
    canonical = _canonical_ci_test_filter()
    contributing_filters = re.findall(r'pytest -m "([^"]+)"', _read("CONTRIBUTING.md"))
    assert canonical in contributing_filters, (
        f"CONTRIBUTING.md must quote the CI pytest filter verbatim.\n"
        f"  CI uses: {canonical!r}\n"
        f"  CONTRIBUTING has: {contributing_filters!r}"
    )


def test_experimental_python_lane_matches_support_contract() -> None:
    match = re.search(r"(?ms)^  test:\n.*?(?=^  \S|\Z)", _read(".github/workflows/ci.yml"))
    assert match is not None
    job = match.group()
    assert "    continue-on-error: ${{ matrix.experimental == true }}" in job.splitlines()
    rows = _matrix_rows(_matrix_block(job))
    experimental = [row for row in rows if _row_values(row, "experimental") == ["true"]]
    # Pin both advisory rows; Python 3.13 remains supported on other CI lanes.
    assert sorted(
        (_row_values(row, "os")[0], _row_values(row, "python")[0])
        for row in experimental
    ) == [("ubuntu-latest", "3.14"), ("windows-latest", "3.13")]
    supported = [row for row in rows if row not in experimental]
    assert sorted(_row_values(row, "python")[0] for row in supported) == ["3.12", "3.12", "3.13"]
    for doc in ("README.md", "CONTRIBUTING.md"):
        content = _read(doc)
        assert "3.14" in content and "experimental" in content
        assert "`continue-on-error`" in content
        assert re.search(r"Python 3\.13.{0,80}Windows", content, re.DOTALL), doc
        assert re.search(r"Windows.{0,100}advisory lane", content, re.DOTALL), doc
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    classifiers = project["classifiers"]
    for version in ("3.12", "3.13"):
        assert f"Programming Language :: Python :: {version}" in classifiers
    assert "Programming Language :: Python :: 3.14" not in classifiers


def test_readme_pytest_command_matches_ci() -> None:
    """README.md's Development ``pytest -m`` filter must match CI's verbatim.

    README's quickstart carries the same CI filter as CONTRIBUTING, but was
    previously unpinned — so it silently drifted to a shorter filter (missing
    ``not bench_qa_drift and not bench_qa_perf``) while CONTRIBUTING.md and
    ``ci.yml`` stayed in lockstep. Pin README to the same source of truth so a
    future CI-filter change can't leave the quickstart behind again.
    """
    canonical = _canonical_ci_test_filter()
    readme_filters = re.findall(r'pytest -m "([^"]+)"', _read("README.md"))
    assert canonical in readme_filters, (
        f"README.md must quote the CI pytest filter verbatim.\n"
        f"  CI uses: {canonical!r}\n"
        f"  README has: {readme_filters!r}"
    )


def test_claude_md_pytest_command_matches_ci() -> None:
    """CLAUDE.md's Commands ``pytest -m`` filter must match CI's verbatim.

    CLAUDE.md quoted the short ``-m "not ollama"`` form until #637 — a
    no-op filter (the marker had zero usages) that also under-filtered:
    it didn't exclude ``bench_qa_meta``, whose tests fail by design. Pin
    CLAUDE.md to the same source of truth as README/CONTRIBUTING so the
    command Claude Code runs from context is always the CI command.
    """
    canonical = _canonical_ci_test_filter()
    claude_md_filters = re.findall(r'pytest -m "([^"]+)"', _read("CLAUDE.md"))
    assert canonical in claude_md_filters, (
        f"CLAUDE.md must quote the CI pytest filter verbatim.\n"
        f"  CI uses: {canonical!r}\n"
        f"  CLAUDE.md has: {claude_md_filters!r}"
    )


def test_newest_deps_advisory_runs_the_ci_test_filter() -> None:
    """The advisory's pytest command carries the marker filter of CI's ``test`` job.

    newest-deps-advisory.yml holds its own copy of the filter, and nothing
    else makes that copy follow ci.yml. The three docs that quote the filter
    are pinned above; this pins the workflow. A marker the ``test`` job leaves
    out and the advisory kept (the wall-clock-bound ``bench_qa_perf``, say)
    could turn the advisory red with no dependency involved.

    The command is one line in the workflow, pipe into ``tee`` included, and
    is compared whole with comments dropped. So a commented-out command, an
    argument added to it and a second ``pytest -m`` line fail here too.

    Not checked, and left to review of the workflow itself: whether the step
    runs (a condition on it or its job, the ``uv lock --upgrade`` before it)
    and whether its failure shows (``continue-on-error``, the shell's
    ``pipefail``).
    """
    canonical = _canonical_ci_test_filter()
    workflow = _read(".github/workflows/newest-deps-advisory.yml")
    live = [line.strip() for line in workflow.splitlines() if not line.lstrip().startswith("#")]
    assert [line for line in live if "pytest -m" in line] == [
        f'uv run --frozen pytest -m "{canonical}" --tb=short -q 2>&1'
        ' | tee "$RUNNER_TEMP/newest-deps-report/pytest-output.txt"'
    ]


def test_cli_docs_track_platform_aware_desktop_discovery() -> None:
    """Claude Desktop discovery and CLI docs must cover all native platforms."""
    helper_src = _read("src/memtomem_stm/mms/import_hosts.py")

    func_match = re.search(
        r"def _desktop_config_path\b.*?(?=\ndef |\nclass |\Z)",
        helper_src,
        re.DOTALL,
    )
    assert func_match, "_desktop_config_path helper not found — update this test"
    desktop_func = func_match.group(0)
    assert "Library/Application Support/Claude" in desktop_func
    assert "APPDATA" in desktop_func
    assert ".config/Claude" in desktop_func

    cli_md = _read("docs/cli.md")
    for path in (
        "Library/Application Support/Claude",
        "%APPDATA%\\Claude",
        "~/.config/Claude",
    ):
        assert path in cli_md
    assert "macOS-only" not in cli_md


def test_configuration_full_example_documents_upstream_timeouts() -> None:
    """docs/configuration.md's full-example upstream block must list the
    three per-upstream timeout knobs on ``UpstreamServerConfig``.

    ``src/memtomem_stm/proxy/config.py`` exposes ``connect_timeout_seconds``
    (bounds ``session.initialize()``, #53), ``call_timeout_seconds`` (bounds
    each ``session.call_tool()`` attempt, #206), and
    ``overall_deadline_seconds`` (wall-clock budget across retries, #206).
    If the "Full example" block omits any of them, users who don't read
    CHANGELOG have no surface to discover these tuning knobs and a
    silently-hung upstream looks like a proxy bug rather than a tunable
    timeout. Scope the assertion to the ``## Config File`` section so
    moving the fields into release notes or env-var prose cannot satisfy
    the check.
    """
    config_md = _read("docs/configuration.md")
    section_match = re.search(
        r"##\s+Config File[^\n]*\n(.*?)(?=\n##\s|\Z)",
        config_md,
        re.DOTALL,
    )
    if not section_match:
        pytest.fail(
            "docs/configuration.md lost its `## Config File` H2 section — "
            "either restructure the test or restore the section heading."
        )
    section_body = section_match.group(1)
    block_match = re.search(r"```json\n(.*?)\n```", section_body, re.DOTALL)
    if not block_match:
        pytest.fail(
            "docs/configuration.md `## Config File` section lost its "
            "```json fenced example — either restructure the test or "
            "restore the full-example block."
        )
    example = block_match.group(1)

    required = (
        "connect_timeout_seconds",
        "call_timeout_seconds",
        "overall_deadline_seconds",
    )
    missing = [field for field in required if field not in example]
    if missing:
        pytest.fail(
            f"docs/configuration.md full-example is missing upstream "
            f"timeout field(s): {missing!r}. These exist on "
            "UpstreamServerConfig (src/memtomem_stm/proxy/config.py, "
            "defaults 30s / 90s / 180s) and bound silently-hung upstreams "
            "at the init, per-call, and overall-deadline layers. Keep "
            "them visible next to `max_retries` / `reconnect_delay_seconds` "
            "so operators discover them when scanning the example."
        )


_PROXY_MANAGER_EXPECTED_KWARGS = frozenset(
    {
        "surfacing_engine",
        "cache",
        "env_overrides",
        "progressive_reads_tracker",
        "selection_log",
        "config_file_stamp",
    }
)


def test_bundled_server_proxy_manager_omits_index_engine() -> None:
    """The bundled ``mms`` server's ``ProxyManager(...)`` construction in
    ``app_lifespan`` must not pass ``index_engine=``.

    This is the Option B contract (#616): ``auto_index`` and ``extraction``
    remain reserved schema fields for custom library callers, while the
    bundled server intentionally wires no index engine. The pin is grounded
    in ``src/memtomem_stm/server.py``'s single ``ProxyManager(...)`` call,
    which passes only ``config.proxy`` and ``tracker`` positionally plus a
    fixed set of unrelated kwargs. Wiring an ``index_engine=`` here reverses
    that contract and must be coordinated with the configuration docs and
    their paired contract test.

    Paired with
    ``test_configuration_md_reserves_unsupported_indexing_blocks``.
    """
    server_src = _read("src/memtomem_stm/server.py")
    tree = ast.parse(server_src)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "ProxyManager"
    ]
    if len(calls) != 1:
        pytest.fail(
            f"Could not locate a unique `ProxyManager(...)` construction in "
            f"src/memtomem_stm/server.py (found {len(calls)}). The wiring was "
            "refactored; update this test alongside the refactor before "
            "assuming bundled indexing support was added."
        )
    call = calls[0]

    kwarg_names = {kw.arg for kw in call.keywords if kw.arg is not None}
    if "index_engine" in kwarg_names:
        pytest.fail(
            "server.py wires `index_engine=` into ProxyManager, so the bundled "
            "`mms` server now provides indexing. Update the reserved/unsupported "
            "note in `docs/configuration.md` and the paired contract test."
        )
    if len(call.args) != 2:
        pytest.fail(
            f"`ProxyManager(...)` construction in server.py has "
            f"{len(call.args)} positional args (expected 2: `config.proxy`, "
            "`tracker`). A 3rd positional would smuggle `index_engine` past "
            "the keyword check — `ProxyManager.__init__`'s 3rd parameter is "
            "`index_engine`. Update this test and the reserved/unsupported "
            "note in `docs/configuration.md` alongside that change."
        )
    extras = kwarg_names - _PROXY_MANAGER_EXPECTED_KWARGS
    if extras:
        pytest.fail(
            f"`ProxyManager(...)` construction in server.py has unexpected "
            f"kwarg(s): {sorted(extras)!r}. If you added a new unrelated "
            "kwarg, append it to `_PROXY_MANAGER_EXPECTED_KWARGS` in this "
            "test. If you wired a renamed index engine, update the Option B "
            "configuration contract and docs at the same time."
        )


def test_configuration_md_reserves_unsupported_indexing_blocks() -> None:
    """The representative JSON must not advertise unsupported indexing.

    ``auto_index`` and ``extraction`` remain schema-compatible extension
    fields, but the bundled ``mms`` server has no ``index_engine``. Keep both
    blocks out of the representative config and retain one scoped paragraph
    that points custom ``ProxyManager`` callers at the extension path.
    """
    config_md = _read("docs/configuration.md")
    section_match = re.search(
        r"##\s+Config File[^\n]*\n(.*?)(?=\n##\s|\Z)",
        config_md,
        re.DOTALL,
    )
    if not section_match:
        pytest.fail(
            "docs/configuration.md lost its `## Config File` section; update "
            "this contract alongside any documentation restructure."
        )
    section_body = section_match.group(1)
    block_match = re.search(r"```json\n(.*?)\n```", section_body, re.DOTALL)
    if not block_match:
        pytest.fail(
            "docs/configuration.md's `## Config File` section must retain a "
            "representative JSON block."
        )
    example = block_match.group(1)
    advertised = [key for key in ("auto_index", "extraction") if f'"{key}"' in example]
    if advertised:
        pytest.fail(
            "docs/configuration.md's representative JSON advertises reserved, "
            f"unsupported bundled-server block(s): {advertised!r}."
        )

    required = (
        "reserved",
        "unsupported",
        "bundled mms",
        "proxymanager",
        "index_engine",
    )
    paragraphs = re.split(r"\n\s*\n", config_md)
    matching_notes = []
    for paragraph in paragraphs:
        normalized = paragraph.lower().replace("`", "")
        if all(keyword in normalized for keyword in required):
            matching_notes.append(paragraph)
    if not matching_notes:
        pytest.fail(
            "docs/configuration.md must retain one short note containing "
            "`reserved`, `unsupported`, `bundled mms`, `ProxyManager`, and "
            "`index_engine` so the custom extension path remains discoverable."
        )

    assert _read("docs/caching.md").splitlines()[0] == "# Response Caching"


def test_public_markdown_json_fences_are_valid() -> None:
    """Every public JSON fence must remain copy/paste parseable."""
    public_docs = [REPO_ROOT / "README.md", *(REPO_ROOT / "docs").rglob("*.md")]
    for path in public_docs:
        if "reports" in path.relative_to(REPO_ROOT).parts:
            continue
        body = path.read_text(encoding="utf-8")
        for number, block in enumerate(
            re.findall(r"```json\n(.*?)\n```", body, re.DOTALL), start=1
        ):
            try:
                json.loads(block)
            except json.JSONDecodeError as exc:
                pytest.fail(f"{path.relative_to(REPO_ROOT)} JSON fence {number}: {exc}")


def test_public_proxy_config_examples_match_runtime_schema() -> None:
    """Representative config examples use real nesting and known fields."""
    from memtomem_stm.proxy.config import ProxyConfig, find_unknown_keys
    from memtomem_stm.server import ContinuationOutput

    proxy_reference = _json_fences("docs/reference/proxy-config.md")[0]
    assert find_unknown_keys(ProxyConfig, proxy_reference) == []
    parsed = ProxyConfig.model_validate(proxy_reference)
    assert parsed.cache.tool_annotation_policy == "strict"
    assert parsed.upstream_servers["filesystem"].selective.max_pending == 100

    for relative in ("docs/configuration.md", "docs/compression.md"):
        examples = _json_fences(relative)
        response_payloads = [
            example
            for example in examples
            if (
                example.get("type") == "toc"
                and {"selection_key", "entries", "hint"} <= example.keys()
            )
            or {"result", "stm"} <= example.keys()
        ]
        expected_payloads = 2 if relative == "docs/compression.md" else 0
        assert len(response_payloads) == expected_payloads, relative

        for example in examples:
            if example in response_payloads:
                if "stm" in example:
                    response = ContinuationOutput.model_validate(example)
                    assert response.stm is not None
                    assert response.stm["schema_version"] == 1
                    assert response.stm["kind"] == "progressive"
                continue
            assert find_unknown_keys(ProxyConfig, example) == [], relative
            ProxyConfig.model_validate(example)


def test_surfacing_md_documents_phase_1_observability_sample() -> None:
    """docs/surfacing.md's ``surfacing_stats`` action example must include
    the Phase 1 ``Healthy skips`` / ``Fault skips`` / ``Outcomes`` /
    ``Cache`` sections.

    The header strings ship in ``server.py::_format_observability_sections``
    (v0.1.19 / PR #256; the skip-reason healthy/fault split is #362,
    v0.1.24). If a future operator regenerates the sample output and
    only captures the legacy event-counts block, readers of
    `docs/surfacing.md` lose the only operator-facing surface that
    explains *why* surfacing skipped, and the RFC's "no more
    DEBUG-log only skips" promise becomes invisible. Scope the
    assertion to the fenced code block immediately after the
    "Check effectiveness with `stm_admin(action="surfacing_stats")`" prose so a
    new section pasted into an unrelated part of the file cannot
    satisfy the check.
    """
    server_src = _read("src/memtomem_stm/server.py")
    # Pin the exact header literals server.py emits — if they ever
    # rename, the test fails loudly here rather than silently passing
    # against stale docs.
    required_headers = (
        "Verdict (this process, since start)",
        "Healthy skips",
        "Fault skips",
        "Outcomes",
        "Cache (since process start)",
    )
    missing_in_source = [h for h in required_headers if h not in server_src]
    if missing_in_source:
        pytest.fail(
            f"server.py no longer emits header(s) {missing_in_source!r} — "
            "_format_observability_sections was likely renamed or its "
            "literals changed. Update this test and docs/surfacing.md "
            "together."
        )

    surfacing_md = _read("docs/surfacing.md")
    # Locate the fenced sample block right after the "Check
    # effectiveness" sentence. Splitting on triple-backtick fences and
    # picking the one preceded by that phrase keeps the check tied to
    # the operator-facing example, not any other code block in the
    # file (e.g. a config snippet that happens to mention surfacing).
    anchor = 'Check effectiveness with `stm_admin(action="surfacing_stats")`:'
    if anchor not in surfacing_md:
        pytest.fail(
            f"docs/surfacing.md no longer contains the {anchor!r} "
            "anchor — the section was renamed or removed. Update this "
            "test alongside the docs restructure."
        )
    after_anchor = surfacing_md.split(anchor, 1)[1]
    block_match = re.search(r"```\n(.*?)\n```", after_anchor, re.DOTALL)
    if not block_match:
        pytest.fail(
            "docs/surfacing.md no longer has a fenced sample block "
            "after the 'Check effectiveness' anchor — restore the "
            "surfacing_stats example or update this test."
        )
    block = block_match.group(1)

    missing_in_docs = [h for h in required_headers if h not in block]
    if missing_in_docs:
        pytest.fail(
            f"docs/surfacing.md `surfacing_stats` sample block is "
            f"missing Phase 1 observability header(s): {missing_in_docs!r}. "
            "These ship in server.py's _format_observability_sections "
            "and are the operator-facing surface for skip reasons, "
            "outcomes, and cache hit ratio (v0.1.19, #256). Without "
            "them in the sample, readers cannot tell what the new "
            "sections look like or what counters to expect."
        )


def test_surfacing_md_ltm_connection_distinguishes_from_generic_upstream() -> None:
    """``docs/surfacing.md``'s ``## LTM Connection`` section must not claim
    that LTM responses flow through the proxy pipeline.

    LTM is reached via the dedicated ``McpClientSearchAdapter``
    (``src/memtomem_stm/surfacing/mcp_client.py``) wired into
    ``SurfacingEngine``, not via ``ProxyConfig.upstream_servers``. LTM
    responses feed *into* the surfacing engine to compose context for
    upstream calls; they do not get compressed, cached, or surfaced as
    if they were upstream tool output. The previous wording — "the same
    compression / cache / surfacing pipeline applies" — implied the
    opposite and misled operators tuning compression for LTM-shaped
    responses (#298).

    Pinning the prose against the ``McpClientSearchAdapter`` import in
    ``server.py`` keeps the docs claim anchored to source: if LTM ever
    migrates onto the generic upstream path, the import goes away and
    this test fails loudly so the docs can be revisited.
    """
    server_src = _read("src/memtomem_stm/server.py")
    # Anchor: server.py still imports the special-purpose LTM adapter.
    # If this disappears, LTM may now travel the generic-upstream path
    # and the docs claim that it doesn't would need re-evaluation.
    assert "McpClientSearchAdapter" in server_src, (
        "src/memtomem_stm/server.py no longer imports "
        "`McpClientSearchAdapter` — LTM may have moved onto the generic "
        "upstream proxy path. Update docs/surfacing.md's `## LTM "
        "Connection` section alongside the wiring change (#298)."
    )

    surfacing_md = _read("docs/surfacing.md")
    section_match = re.search(
        r"##\s+LTM Connection[^\n]*\n(.*?)(?=\n##\s|\Z)",
        surfacing_md,
        re.DOTALL,
    )
    if not section_match:
        pytest.fail(
            "docs/surfacing.md lost its `## LTM Connection` H2 section — "
            "either restructure the test or restore the section heading."
        )
    section_body = section_match.group(1)

    # The pre-#298 phrasing must not return: it claimed LTM responses
    # flow through compression / cache / surfacing as if LTM were a
    # generic upstream, which contradicts the McpClientSearchAdapter
    # wiring above.
    deprecated = "same compression / cache / surfacing pipeline applies"
    if deprecated in section_body:
        pytest.fail(
            f"docs/surfacing.md `## LTM Connection` reintroduced the "
            f"deprecated phrase {deprecated!r}. LTM responses bypass the "
            "proxy pipeline (they feed *into* surfacing, not through it). "
            "Restore the #298 wording or, if LTM is now a generic "
            "upstream, also drop the `McpClientSearchAdapter` import "
            "check in this test."
        )

    # The replacement wording must keep the operator-facing claims:
    # (a) LTM bypasses the compression/cache pipeline, (b) it feeds the
    # surfacing engine, (c) crash isolation still holds. Use a lowercased
    # scope so casing tweaks don't false-fail.
    lowered = section_body.lower()
    required = ("bypass", "surfacing engine", "crash")
    missing = [kw for kw in required if kw not in lowered]
    if missing:
        pytest.fail(
            f"docs/surfacing.md `## LTM Connection` is missing keyword(s) "
            f"that distinguish LTM from a generic proxied upstream: "
            f"{missing!r}. The section must explain (a) LTM bypasses the "
            "compression/cache pipeline, (b) responses feed the surfacing "
            "engine, (c) memtomem crash isolation. See #298 for the "
            "rationale and suggested wording."
        )


def test_cli_md_describes_surfacing_observability_columns() -> None:
    """docs/cli.md's ``surfacing_stats`` row in the ``stm_admin`` actions
    table must mention the Phase 1 axes (skip / outcome / cache)
    in addition to the legacy event/feedback summary.

    The MCP tool keeps its name and arguments shape across v0.1.18 →
    v0.1.19, so a quick scan of the table description is the only
    surface that tells an operator "this also reports skip reasons /
    outcomes / cache hit ratio now." A description frozen at the
    pre-#256 wording is silent drift — the tool is still listed, the
    arg is still ``tool?``, but the new axes are invisible to anyone
    not reading CHANGELOG. Scope the assertion to the row that names
    `surfacing_stats` to avoid false-passing on prose elsewhere
    in the file.
    """
    cli_md = _read("docs/cli.md")
    # Markdown table rows are single-line. Match the row that names
    # ``surfacing_stats`` in a backtick to avoid hitting prose
    # references that happen to mention the action.
    row_match = re.search(r"^\|\s*`surfacing_stats`\s*\|.*$", cli_md, re.MULTILINE)
    if not row_match:
        pytest.fail(
            "docs/cli.md no longer has a `surfacing_stats` row in "
            "the stm_admin actions table — the table was restructured "
            "or the tool was renamed. Update this test alongside the "
            "docs change."
        )
    row = row_match.group(0).lower()
    # All three axes must be reachable from this row. Match
    # case-insensitively and accept either singular or plural forms so
    # a prose tweak ("skip reason" vs "skip reasons") doesn't false-fail.
    required_axes = ("skip", "outcome", "cache")
    missing_axes = [a for a in required_axes if a not in row]
    if missing_axes:
        pytest.fail(
            f"docs/cli.md `surfacing_stats` row is missing Phase 1 "
            f"axis keyword(s): {missing_axes!r}. The row description "
            "must surface skip reasons / outcomes / cache hit ratio "
            "alongside the legacy event/feedback summary so operators "
            "scanning the table see all axes the tool reports "
            "(v0.1.19, #256)."
        )


def test_compression_md_llm_section_documents_timeout_fallback() -> None:
    """docs/compression.md's ``## LLM Compression`` section must surface
    ``llm_timeout_seconds`` in the config example or fallback prose.

    ``LLMCompressorConfig.llm_timeout_seconds``
    (``src/memtomem_stm/proxy/config.py``, default 60.0) bounds the LLM
    call; on timeout the compressor falls back to ``TruncateCompressor``
    and records ``llm_summary→timeout_fallback`` in ``proxy_metrics``
    (v0.1.12, #207/#210). Without this documented, users cannot tune the
    timeout, cannot interpret the fallback label in metrics, and assume
    "API failure (circuit breaker protection)" is the only fallback path.
    """
    comp_md = _read("docs/compression.md")
    section_match = re.search(
        r"##\s+LLM Compression[^\n]*\n(.*?)(?=\n##\s|\Z)",
        comp_md,
        re.DOTALL,
    )
    if not section_match:
        pytest.fail(
            "docs/compression.md lost its `## LLM Compression` H2 section — "
            "either restructure the test or restore the section heading."
        )
    section_body = section_match.group(1)
    if "llm_timeout_seconds" not in section_body:
        pytest.fail(
            "docs/compression.md `## LLM Compression` section must "
            "mention `llm_timeout_seconds` — either in the JSON example "
            "or the fallback prose. Without it, the timeout-bound LLM "
            "compression path introduced in v0.1.12 (#207/#210) is "
            "invisible to users reading the LLM section, and the "
            "`llm_summary→timeout_fallback` metric label has no "
            "documented origin."
        )


def test_tuner_docs_name_the_fields_it_recommends() -> None:
    """Three places said the tuner recommends ``retention_floor``; it never did.

    The fields are read from the ``TuningAction(field=...)`` calls, so a new
    one fails here until the tool help and ``docs/compression.md`` name it.
    """
    from memtomem_stm.server import stm_tuning_recommendations

    tree = ast.parse(_read("src/memtomem_stm/proxy/tuner.py"))
    fields: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "TuningAction":
            (field,) = [kw.value for kw in node.keywords if kw.arg == "field"]
            assert isinstance(field, ast.Constant), ast.dump(field)
            fields.add(field.value)

    assert fields == {"max_result_chars", "compression"}
    assert (
        "does not recommend `retention_floor`: each of its recommendations names "
        "`max_result_chars` or `compression`."
    ) in _read("docs/compression.md")
    doc = stm_tuning_recommendations.__doc__ or ""
    assert "``max_result_chars`` and ``compression``" in doc
    assert "retention_floor" not in doc


def test_cli_md_commands_index_matches_click_group() -> None:
    """The Commands index in docs/cli.md must match the ``mms`` click group:
    the exact command-name set (both directions) and, per command, a
    description that is a verbatim prefix of the command's actual short
    help (#475 PR4).

    A command added without a docs entry (or documented after removal) is
    invisible drift — the reference reads as complete, so nobody goes
    looking for what's missing — and a stale description misleads even
    when the name survives. Prefix comparison rather than byte equality
    because click's help wrapping (and the ``...`` truncation point)
    shifts with the rendering width, which is not deterministic across
    environments; the words themselves are.
    """
    import click

    from memtomem_stm.cli.proxy import cli as mms_cli

    cli_md = _read("docs/cli.md")
    blocks = re.findall(
        r"```\n(Usage: mms \[OPTIONS\] \[COMMAND\] \[ARGS\]\.\.\..*?)```",
        cli_md,
        re.DOTALL,
    )
    if len(blocks) != 1:
        pytest.fail(
            "Expected exactly one fenced `Usage: mms [OPTIONS] [COMMAND] [ARGS]...` block "
            f"in docs/cli.md (the top-level help), found {len(blocks)} — the "
            "reference was restructured; update this test alongside it."
        )
    commands_match = re.search(r"Commands:\n(.*)\Z", blocks[0], re.DOTALL)
    assert commands_match, "The top-level help block lost its `Commands:` listing"
    documented = dict(re.findall(r"^ {2}(\S+) +(.+?)\s*$", commands_match.group(1), re.MULTILINE))
    # Resolve through list_commands/get_command, not the raw ``commands``
    # mapping: the nested command families are lazy (#862) and absent from
    # the mapping until first access, which is exactly how `mms --help`
    # itself renders the index this block is checked against.
    ctx = click.Context(mms_cli)
    registered = {name: mms_cli.get_command(ctx, name) for name in mms_cli.list_commands(ctx)}
    assert set(documented) == set(registered), (
        "docs/cli.md Commands index is out of sync with the `mms` click "
        f"group.\n  missing from docs: {sorted(set(registered) - set(documented))}\n"
        f"  documented but not registered: {sorted(set(documented) - set(registered))}\n"
        "Regenerate the block from `mms --help`."
    )
    for name, desc in documented.items():
        prefix = desc[:-3].rstrip() if desc.endswith("...") else desc
        actual = registered[name].get_short_help_str(limit=500)
        assert actual.startswith(prefix), (
            f"docs/cli.md Commands index line for `{name}` no longer matches "
            f"its short help.\n  documented: {desc!r}\n  actual:     {actual!r}\n"
            "Regenerate the block from `mms --help`."
        )


def test_cli_md_eject_usage_block_flags_match_command() -> None:
    """docs/cli.md's ``### `eject` `` usage block must list exactly the
    options ``mms eject`` exposes — both directions — plus the prune
    backup log the section points at (#475 PR4).

    ``mms eject`` is the data-loss-sensitive end of the #475 round-trip:
    its guards (``--accept-schema-loss``, ``--allow-argv-secrets``,
    ``--force``) exist to make destructive variants explicit. A flag added
    to the command but absent from the docs leaves users discovering
    safety semantics from error messages; a documented flag the command
    dropped is worse — copy-pasted commands fail.
    """
    from memtomem_stm.cli.proxy import cli as mms_cli

    eject_cmd = mms_cli.commands.get("eject")
    assert eject_cmd is not None, "`mms eject` is gone — update docs/cli.md and this test"

    cli_md = _read("docs/cli.md")
    section_match = re.search(r"### `eject`\n(.*?)(?=\n### |\n## |\Z)", cli_md, re.DOTALL)
    assert section_match, "docs/cli.md must have a ### `eject` section"
    section = section_match.group(1)
    block_match = re.search(r"```\n(Usage: mms eject .*?)```", section, re.DOTALL)
    assert block_match, "the eject section lost its fenced usage block"

    # Option lines sit at exactly two spaces of indent (`  --to TARGET`,
    # `  -y, --yes`); wrapped continuation lines are indented deeper, so
    # flag mentions inside option help text don't count as documented.
    documented = set(re.findall(r"^ {2}(?:-\w, )?(--[\w-]+)", block_match.group(1), re.MULTILINE))
    registered = {
        opt
        for param in eject_cmd.params
        for opt in getattr(param, "opts", [])
        if opt.startswith("--")
    }
    assert registered, "eject lost all its options? update this test"
    assert documented == registered, (
        "docs/cli.md eject usage block is out of sync with `mms eject`.\n"
        f"  missing from docs: {sorted(registered - documented)}\n"
        f"  documented but not on the command: {sorted(documented - registered)}\n"
        "Regenerate the block from `mms eject --help` (drop the `-h, --help` "
        "line, matching the other sections)."
    )

    # The no-origin fallback story leans on the prune backup log; keep the
    # filename in the section so the suggestion in eject's error output has
    # a documented home. The literal is pinned against the source so a
    # rename fails here instead of silently splitting the two.
    backup_name = "pruned_upstreams.json"
    assert backup_name in _read("src/memtomem_stm/cli/proxy.py")
    assert backup_name in section, (
        "docs/cli.md eject section must mention the prune backup log "
        f"({backup_name}) — eject suggests it for entries without an origin."
    )


def test_cli_md_max_chars_help_matches_the_command() -> None:
    """docs/cli.md's ``--max-chars`` help must be the command's own (#1040).

    The option carries the one thing a reader cannot infer from the config
    schema: leaving it off is not the same as passing its former default.
    docs/cli.md pinned ``[default: 8000]`` for exactly as long as the command
    emitted that literal into every generated entry, and the two drifted apart
    silently the moment it stopped — a reader following the docs would have
    expected a budget the CLI no longer writes. Pin the rendered help so the
    next change to either side has to touch both.
    """
    from click.testing import CliRunner

    from memtomem_stm.cli.proxy import cli as mms_cli

    rendered = CliRunner().invoke(mms_cli, ["add", "--help"])
    assert rendered.exit_code == 0, rendered.output
    lines = rendered.output.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip().startswith("--max-chars"))
    # Continuation lines are indented past the flag column; the next option
    # starts back at two spaces.
    end = next(
        (i for i, line in enumerate(lines[start + 1 :], start + 1) if line.startswith("  -")),
        len(lines),
    )
    block = "\n".join(lines[start:end]).rstrip()
    assert "[default:" not in block, (
        "`--max-chars` advertises a default again. The field's absence is what "
        "makes a server inherit the global budget, so a click default would be "
        "written into every generated entry as a stated one (#1040)."
    )

    # Undo the wrapping, keep the words: click re-wraps the help to the width it
    # renders at, so a verbatim pin would fail on the line breaks rather than on
    # the wording — the thing this test is here to hold. Word boundaries have to
    # survive the normalization, or `default_max_result_chars` and
    # `default_ max_result_chars` compare equal and the pin stops naming the
    # setting it exists to name. A wrap taken at a hyphen inside a word
    # ("model-\naware") is rejoined first, since collapsing it would otherwise
    # leave a space that no rendering width produces.
    def _unwrap(text: str) -> str:
        return " ".join(re.sub(r"-\n\s+", "-", text).split())

    cli_md = _read("docs/cli.md")
    section_match = re.search(r"### `add`\n(.*?)(?=\n### |\n## |\Z)", cli_md, re.DOTALL)
    assert section_match, "docs/cli.md must have a ### `add` section"
    # Scoped to that section, not the whole document: `--max-chars` is also
    # mentioned in prose and examples elsewhere, and a match there would let the
    # usage block itself go stale.
    assert _unwrap(block) in _unwrap(section_match.group(1)), (
        "docs/cli.md's `### `add`` usage block no longer carries the command's "
        f"own `--max-chars` help. Expected (rewrapped):\n{block}"
    )


def test_user_facing_surfaces_carry_no_private_docs_paths() -> None:
    """README, CHANGELOG, docs/, and src/ must not reference the private
    docs repo by path.

    A path like ``memtomem-docs/<...>.md`` points readers at a file they
    cannot access (the repo is private) — docs/caching.md did exactly
    that for auto-index wiring instructions until 2026-06-11, and an RFC
    path sat in ``mms/__init__``'s module docstring. Bare repo-name
    mentions explicitly marked private (CONTRIBUTING, notebooks/README,
    CLAUDE.md) are deliberate and stay allowed — the pin matches the
    path form only (``memtomem-docs/``, with separator) and only on the
    user-facing surfaces.

    Scope = **git-tracked** files: that is exactly the published repo.
    Untracked local artifacts (the ``docs/reports/`` review-report
    convention) are excluded by construction rather than by a hardcoded
    subtree carve-out, while nested *committed* docs under any future
    ``docs/<subdir>/`` are covered — git pathspec ``*`` crosses ``/``.
    """
    import subprocess

    listed = subprocess.run(
        ["git", "ls-files", "--", "README.md", "CHANGELOG.md", "docs/*.md", "src/*.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert len(listed) > 10, f"git ls-files returned suspiciously few files: {listed!r}"
    offenders = []
    for relative in listed:
        path = REPO_ROOT / relative
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "memtomem-docs/" in line:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
    assert not offenders, (
        "Private docs-repo path reference(s) in user-facing files: "
        f"{offenders!r}. Replace with public guidance (code paths, "
        "protocol references, public docs links) — readers cannot open "
        "memtomem-docs files."
    )


def test_deprecation_policy_and_upgrade_notes_convention_exist() -> None:
    """The #614 compatibility contract spans three files that reference each
    other by heading: README's policy section (the anchor CHANGELOG and
    CONTRIBUTING link to), CONTRIBUTING's changelog-writing guidance, and
    the CHANGELOG header prose that tells readers where to look. Renaming
    or dropping any one of them silently orphans the other two."""
    readme = _read("README.md")
    contributing = _read("CONTRIBUTING.md")
    changelog = _read("CHANGELOG.md")
    # The convention prose lives ABOVE the first release heading; slicing
    # there means the assertions below cannot be satisfied by the Unreleased
    # block's own `### Upgrade notes` heading surviving a header deletion.
    changelog_header = changelog.split("## [Unreleased]", 1)[0]
    policy_anchor = "README.md#compatibility--deprecation-policy"

    assert "## Compatibility & deprecation policy" in readme, (
        "README lost the '## Compatibility & deprecation policy' section — "
        "CHANGELOG.md and CONTRIBUTING.md link to its anchor."
    )
    assert "## Changelog and upgrade notes" in contributing, (
        "CONTRIBUTING lost the '## Changelog and upgrade notes' section that "
        "defines when a release block needs an '### Upgrade notes' summary."
    )
    # Both referrers must carry the exact anchor of the README section —
    # renaming the heading changes the GitHub anchor and orphans these links.
    for name, text in (("CHANGELOG.md", changelog_header), ("CONTRIBUTING.md", contributing)):
        assert policy_anchor in text, (
            f"{name} no longer links to '{policy_anchor}' — the README policy "
            "heading and its referrers must move together."
        )
    # The inline marker string is the convention's join key: CONTRIBUTING
    # tells writers to use it and the README tells readers to look for it.
    for name, text in (
        ("README.md", readme),
        ("CONTRIBUTING.md", contributing),
        ("CHANGELOG.md header", changelog_header),
    ):
        assert "**Behavior change**:" in text, (
            f"{name} no longer names the '**Behavior change**:' marker the "
            "upgrade-notes convention aggregates."
        )
    assert "Upgrade notes" in changelog_header, (
        "CHANGELOG.md's header prose (before the first release heading) should "
        "tell readers releases with behavior changes open with an 'Upgrade "
        "notes' block."
    )


def test_compression_md_llm_section_documents_privacy_scan() -> None:
    """docs/compression.md's ``## LLM Compression`` section must surface
    ``privacy_scan_enabled``.

    ``LLMCompressorConfig.privacy_scan_enabled``
    (``src/memtomem_stm/proxy/config.py``, default ``True``) is the credential
    scan that keeps API keys / passwords / JWTs out of the outbound LLM call
    (#289); flipping it off sends raw upstream responses to the provider
    unscanned, and ``ProxyManager.start()`` logs a startup WARNING for that
    state on external destinations (#610). Undocumented, the knob and its
    warning are invisible to anyone not reading the source.
    """
    from memtomem_stm.proxy.config import LLMCompressorConfig

    assert "privacy_scan_enabled" in LLMCompressorConfig.model_fields, (
        "LLMCompressorConfig lost `privacy_scan_enabled` — the knob was "
        "renamed or removed; update docs/compression.md and this test together."
    )
    # The docstring/prose claim the scan is default-on; pin that against source
    # so a flipped default can't leave the docs silently wrong. Read the field
    # default directly — instantiating LLMCompressorConfig() validates api_key.
    assert LLMCompressorConfig.model_fields["privacy_scan_enabled"].default is True, (
        "LLMCompressorConfig.privacy_scan_enabled default is no longer True — "
        "docs/compression.md says the credential scan is default-on; update "
        "both together."
    )
    comp_md = _read("docs/compression.md")
    section_match = re.search(
        r"##\s+LLM Compression[^\n]*\n(.*?)(?=\n##\s|\Z)",
        comp_md,
        re.DOTALL,
    )
    if not section_match:
        pytest.fail(
            "docs/compression.md lost its `## LLM Compression` H2 section — "
            "either restructure the test or restore the section heading."
        )
    section_body = section_match.group(1)
    if "privacy_scan_enabled" not in section_body:
        pytest.fail(
            "docs/compression.md `## LLM Compression` section must mention "
            "`privacy_scan_enabled` — in the JSON example or the credential "
            "scan prose. Without it, the default-on scan (#289) and the "
            "scan-disabled startup warning (#610) are undiscoverable."
        )
    # The token appearing only in the JSON example would leave the #610
    # scan-disabled behavior undocumented; require the warning prose too so the
    # operator-facing consequence can't be silently dropped.
    lowered = section_body.lower()
    if "warning" not in lowered or "unscanned" not in lowered:
        pytest.fail(
            "docs/compression.md `## LLM Compression` section must describe the "
            "scan-disabled consequence — the startup WARNING and that raw "
            "responses go to the provider UNSCANNED (#610). Found the "
            "`privacy_scan_enabled` token but not the warning prose."
        )


def test_configuration_full_example_documents_supported_config_blocks() -> None:
    """docs/configuration.md's representative proxy example must carry the
    supported ``cache``, ``toolgraph``, ``compression_feedback`` and
    ``progressive_reads`` blocks, with keys and default values matching their
    models exactly, plus the high-risk top-level knobs
    ``default_compression`` / ``max_upstream_chars`` /
    ``max_upstream_bytes`` at their ProxyConfig defaults.

    Comparing each documented block to ``Model().model_dump(mode="json")``
    (rather than just a key-subset check) pins the example to the real defaults:
    a renamed key, a stray/typo'd key, or a drifted default all fail loudly.
    Scoped to the ``## Config File`` section so moving a block into prose cannot
    satisfy the check. Reserved ``auto_index`` / ``extraction`` blocks are
    intentionally covered by the separate unsupported-indexing contract.

    ``config_path`` is intentionally excluded: it is a runtime-populated field
    (the path the config was loaded from), not a user-authored config key.
    """
    import json

    from memtomem_stm.proxy.config import (
        CacheConfig,
        CompressionFeedbackConfig,
        ProgressiveReadsConfig,
        ProxyConfig,
        ToolgraphConfig,
    )

    config_md = _read("docs/configuration.md")
    section_match = re.search(
        r"##\s+Config File[^\n]*\n(.*?)(?=\n##\s|\Z)",
        config_md,
        re.DOTALL,
    )
    if not section_match:
        pytest.fail(
            "docs/configuration.md lost its `## Config File` H2 section — "
            "either restructure the test or restore the section heading."
        )
    block_match = re.search(r"```json\n(.*?)\n```", section_match.group(1), re.DOTALL)
    if not block_match:
        pytest.fail(
            "docs/configuration.md `## Config File` section lost its ```json "
            "fenced example — restore the full-example block or update the test."
        )
    example = json.loads(block_match.group(1))

    proxy_defaults = ProxyConfig().model_dump(mode="json")
    for top_level in ("default_compression", "max_upstream_chars", "max_upstream_bytes"):
        if top_level not in example:
            pytest.fail(
                f"docs/configuration.md full-example omits top-level "
                f"`{top_level}` — it exists on ProxyConfig "
                "(src/memtomem_stm/proxy/config.py). Keep it visible in the "
                "example so operators discover it without reading CHANGELOG."
            )
        if example[top_level] != proxy_defaults[top_level]:
            pytest.fail(
                f"docs/configuration.md full-example shows `{top_level}: "
                f"{example[top_level]!r}` but the ProxyConfig default is "
                f"{proxy_defaults[top_level]!r} — the 'all options' example "
                "should show real defaults."
            )

    expected_blocks = {
        # ``cache`` pins ``tool_annotation_policy`` into the example at its
        # SCHEMA default (conservative) — new configs are written with an
        # explicit "strict", but the full example documents what a key-less
        # file resolves to.
        "cache": CacheConfig().model_dump(mode="json"),
        "toolgraph": ToolgraphConfig().model_dump(mode="json"),
        # #876: the retention story lives entirely in these two models — the
        # stores have no constructor default to fall back on — so the
        # documented ``retention_days: 90`` must not drift from the model.
        "compression_feedback": CompressionFeedbackConfig().model_dump(mode="json"),
        "progressive_reads": ProgressiveReadsConfig().model_dump(mode="json"),
    }
    for name, defaults in expected_blocks.items():
        if name not in example:
            pytest.fail(
                f"docs/configuration.md full-example omits the `{name}` block — "
                f"add it mirroring the `{name}` model's defaults. The "
                "'all options' claim (and this test) require every ProxyConfig "
                "sub-block to appear."
            )
        if _fwd_slash(example[name]) != _fwd_slash(defaults):
            pytest.fail(
                f"docs/configuration.md `{name}` example does not match the "
                f"`{name}` model defaults.\n"
                f"  documented: {example[name]!r}\n"
                f"  defaults:   {defaults!r}\n"
                "Keep the example in sync with src/memtomem_stm/proxy/config.py."
            )


def test_cli_md_stats_documents_source_filter() -> None:
    """docs/cli.md's ``### `stats` `` section must document the ``--source``
    provenance filter.

    ``mms stats`` grew a ``--source [mcp|hook]`` option (#512) that filters
    compression rows by provenance — ``mcp`` (proxied upstream tools) vs
    ``hook`` (native built-in tools recorded by ``mms hook``). It shipped
    undocumented; without it, an operator comparing hook vs proxied compression
    has no surface telling them the split exists. Anchored to the live click
    option so a rename fails here, and scoped to the ``### `stats` `` section.
    """
    from memtomem_stm.cli.proxy import cli as mms_cli

    stats_cmd = mms_cli.commands.get("stats")
    assert stats_cmd is not None, "`mms stats` is gone — update docs/cli.md and this test"
    source_param = next(
        (p for p in stats_cmd.params if "--source" in getattr(p, "opts", [])),
        None,
    )
    if source_param is None:
        pytest.fail(
            "`mms stats` no longer exposes a `--source` option — it was "
            "renamed or removed; update docs/cli.md and this test together."
        )
    choices = set(getattr(source_param.type, "choices", ()))
    assert choices == {"mcp", "hook"}, (
        f"`mms stats --source` choices changed to {sorted(choices)!r} — "
        "update the docs and this test."
    )

    cli_md = _read("docs/cli.md")
    section_match = re.search(r"### `stats`\n(.*?)(?=\n### |\n## |\Z)", cli_md, re.DOTALL)
    if not section_match:
        pytest.fail("docs/cli.md must have a ### `stats` section")
    section = section_match.group(1)
    for token in ("--source", "mcp", "hook"):
        if token not in section:
            pytest.fail(
                f"docs/cli.md `stats` section must mention {token!r} — the "
                "`--source` provenance filter (mcp = proxied upstream, hook = "
                "native built-in tools recorded by `mms hook`) is otherwise "
                "undiscoverable (#512)."
            )
    # A bare token list could pass while mapping the two provenances backwards;
    # pin the semantics (mcp → proxied upstream, hook → native built-in) so the
    # prose can't invert without failing.
    lowered = section.lower()
    if "proxied" not in lowered or "native" not in lowered:
        pytest.fail(
            "docs/cli.md `stats` section must map the `--source` values: `mcp` "
            "to proxied upstream tools and `hook` to native built-in tools. "
            "Found the flag tokens but not the provenance mapping prose."
        )


def test_cli_md_stats_documents_the_mcp_strategies() -> None:
    """The ``strategy:`` line and its JSON key (#1849), with the two limits a
    reader cannot see in the output: what ``none`` covers, and that trimmed
    rows have no strategy."""
    cli_md = _read("docs/cli.md")
    section_match = re.search(r"### `stats`\n(.*?)(?=\n### |\n## |\Z)", cli_md, re.DOTALL)
    if not section_match:
        pytest.fail("docs/cli.md must have a ### `stats` section")
    section = section_match.group(1)
    assert "gets a `strategy:` line under it" in section
    assert "as `mcp_strategies`: `{" in section
    assert (
        '`{"scope": "retained", "by_tool": [{"server", "tool", '
        '"strategies": [{"strategy", "is_error", "calls"}]}]}`'
    ) in section
    assert (
        "a tool set to `none`, a response within its token budget and one for which "
        "`auto` chose `none`"
    ) in section
    assert "under `--all-time` the line counts the retained rows only" in section


def test_cli_md_stats_documents_the_hook_status_scope() -> None:
    """The hook status breakdown covers trimmed rows under ``--all-time`` once
    the status rollup exists (#1442), and retained rows otherwise. Pin the JSON
    keys, both scopes, every status name the hook can write, the status table
    and the reset that must clear it, so the prose cannot drift back to
    retained-only or omit the table a reset has to empty."""
    from memtomem_stm.proxy.metrics import HOOK_COMPRESSION_STATUSES

    cli_md = _read("docs/cli.md")
    section_match = re.search(r"### `stats`\n(.*?)(?=\n### |\n## |\Z)", cli_md, re.DOTALL)
    if not section_match:
        pytest.fail("docs/cli.md must have a ### `stats` section")
    section = section_match.group(1)
    assert "`hook_status`" in section
    assert '"scope": "retained"' in section
    assert "`scope` is `all_time` when the trimmed rows are counted too" in section
    assert '"status_not_kept_calls"' in section
    assert '"status_not_kept_chars"' in section
    assert "`status not kept N (M chars)`" in section
    assert (
        "BEGIN IMMEDIATE; DELETE FROM proxy_metrics; DELETE FROM proxy_metrics_daily; COMMIT;"
    ) in section
    # The two-statement reset is complete only because deleting daily rows
    # clears their status rows; the docs must say so, and the trigger must exist.
    from memtomem_stm.proxy import metrics_store

    assert f"reset `{metrics_store._STATUS_DAILY_TABLE}` too" in section
    assert f"DELETE FROM {metrics_store._STATUS_DAILY_TABLE}" in (
        metrics_store._STATUS_RESET_TRIGGER_DDL
    )
    assert f"and `{metrics_store._SURFACING_DAILY_TABLE}` too" in section
    assert f"DELETE FROM {metrics_store._SURFACING_DAILY_TABLE}" in (
        metrics_store._SURFACING_RESET_TRIGGER_DDL
    )
    assert "no usable value for N hook calls" in section
    assert f"the reset clears `{metrics_store._MCP_SURFACING_DAILY_TABLE}` as well" in section
    assert f"DELETE FROM {metrics_store._MCP_SURFACING_DAILY_TABLE}" in (
        metrics_store._MCP_SURFACING_RESET_TRIGGER_DDL
    )
    assert "`surfacing added: not kept for N earlier MCP calls (text or structured)`" in section
    missing = sorted(name for name in HOOK_COMPRESSION_STATUSES if f"`{name}`" not in section)
    assert not missing, f"docs/cli.md `stats` must name every hook status: {missing}"


def test_public_docs_pin_current_hook_paths_and_runtime_host_contract() -> None:
    """The hook guide, CLI reference, and live help must agree with host specs."""
    from click.testing import CliRunner

    from memtomem_stm.cli.hook_cmd import hook_command
    from memtomem_stm.cli.hook_hosts import HOOK_HOSTS

    expected = HOOK_HOSTS["kimi"].config_path.as_posix()
    assert expected == "~/.kimi-code/config.toml"
    for relative in (
        "docs/cli.md",
        "docs/guides/native-hooks.md",
        "docs/reference/cli-hooks.md",
    ):
        body = _read(relative)
        assert expected in body, f"{relative} lost the current Kimi config path"
        assert "~/.kimi/config.toml" not in body, f"{relative} restored the legacy Kimi path"
        assert "KIMI_CODE_HOME" in body, f"{relative} must document Kimi's home override"

    result = CliRunner().invoke(hook_command, ["install", "--help"], terminal_width=200)
    assert result.exit_code == 0
    assert expected in result.output
    assert "KIMI_CODE_HOME" in result.output
    assert "~/.kimi/config.toml" not in result.output

    guide = _read("docs/guides/vibe-coding-getting-started-ko.md")
    native_hooks = _read("docs/guides/native-hooks.md")
    cli = _read("docs/cli.md")
    cli_reference = _read("docs/reference/cli-hooks.md")
    for body in (guide, native_hooks, cli, cli_reference):
        assert "2.1.121" in body, "Claude output replacement lost its minimum version"
        assert "additionalContext" in body, "Codex model-visible hook context disappeared"
    for body in (guide, native_hooks, cli_reference):
        assert "--bare" in body
        assert "--safe-mode" in body
    assert "not explicitly guaranteed" not in native_hooks
    assert "명확히 보장되지" not in guide
    assert "updatedMCPToolOutput" in native_hooks


def test_hook_compression_docs_require_explicit_claude_host() -> None:
    """Enabling the env var alone does not compress: replacement needs a
    registration with ``--host claude`` (#1437). Every surface that tells an
    operator how to turn compression on must say so, and the one hand-written
    registration example must carry the flag."""
    from click.testing import CliRunner

    from memtomem_stm.cli import hook_cmd
    from memtomem_stm.cli.hook_cmd import hook_command

    import re

    def flat(relative: str) -> str:
        # Join wrapped lines (and `#`-comment continuations in shell blocks)
        # so a sentence is matched whole wherever the doc wraps it.
        lines = (re.sub(r"^\s*#\s?", "", line) for line in _read(relative).splitlines())
        return " ".join(" ".join(lines).split())

    # One sentence per surface, each new in #1437: a bare `--host claude`
    # substring would also match the install commands these docs already had.
    requirement = {
        "README.md": "guarded Bash compression, which needs the hook registered with "
        "`--host claude`",
        "docs/cli.md": "It runs only when the registration passes `--host claude`",
        "docs/configuration.md": "It also needs a registration that passes `--host claude`",
        "docs/guides/native-hooks.md": "Replacement also requires the hook command to pass "
        "`--host claude`",
        "docs/guides/vibe-coding-getting-started-ko.md": "hook 명령에 `--host claude`가 "
        "있어야 합니다",
        "docs/reference/cli-hooks.md": "It also requires a registration with `--host claude`",
    }
    for relative, sentence in requirement.items():
        assert sentence in flat(relative), f"{relative} lost the --host claude requirement"
    env_row = next(
        line
        for line in _read("docs/reference/environment-variables.md").splitlines()
        if line.startswith("| `MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED` |")
    )
    assert "--host claude" in env_row

    module_doc = hook_cmd.__doc__ or ""
    assert '"command": "mms hook --host claude"' in module_doc
    assert '"command": "mms hook"}' not in module_doc
    result = CliRunner().invoke(hook_command, ["--help"], terminal_width=200)
    assert result.exit_code == 0
    assert "--host claude" in result.output


def test_vibe_coding_guide_pins_client_registration_and_hook_boundaries() -> None:
    """Keep the Korean first-user journey aligned with live host contracts."""
    from click import Choice

    from memtomem_stm.cli.hook_adapter import CodexHookAdapter
    from memtomem_stm.cli.proxy import cli as proxy_cli

    guide = _read("docs/guides/vibe-coding-getting-started-ko.md")
    getting_started = _read("docs/getting-started.md")
    native_hooks = _read("docs/guides/native-hooks.md")

    registrations = ("mms register --client claude", "mms register --client codex")
    for body in (guide, getting_started):
        for command in registrations:
            assert command in body
        assert "mms import --from codex" in body
        assert "~/.mms/registry.toml" in body
        assert "~/.memtomem/stm_proxy.json" in body

    register = proxy_cli.commands["register"]
    mcp_mode = next(param for param in register.params if param.name == "mcp_mode")
    assert isinstance(mcp_mode.type, Choice)
    assert set(mcp_mode.type.choices) == {"claude", "json", "skip"}
    assert "mms register --mcp codex" not in guide

    assert CodexHookAdapter.native_tool_map == {"Bash": "shell", "apply_patch": "edit"}
    assert CodexHookAdapter.can_replace_output is False
    for body in (guide, native_hooks):
        assert "/hooks" in body
        assert "Bash" in body
        for host in ("claude", "codex"):
            preview = f"mms hook install --host {host}"
            assert f"\n{preview}\n" in body
            assert f"\n{preview} --apply\n" in body


def test_public_docs_pin_provider_memory_ownership_and_ingest_boundaries() -> None:
    """Provider-native memory must not be conflated with Core or STM state."""
    surfacing = _read("docs/surfacing.md")
    for token in (
        "~/.claude/projects/<project>/memory/",
        "autoMemoryDirectory",
        "[features] memories = true",
        "/memories",
        "$CODEX_HOME/memories/",
        "mm ingest claude-memory",
        "mm ingest codex-memory",
        "mms import --from codex",
        "AGENTS.md",
    ):
        assert token in surfacing, f"memory-layer guide lost {token!r}"

    readme = _read("README.md")
    getting_started = _read("docs/getting-started.md")
    guide = _read("docs/guides/vibe-coding-getting-started-ko.md")
    assert "docs/surfacing.md#which-memory-layer-does-what" in readme
    assert "surfacing.md#which-memory-layer-does-what" in getting_started
    assert "surfacing.md#which-memory-layer-does-what" in guide
    assert "~/.codex/memories/" in guide
    assert "does not automatically index or synchronize" in readme
    assert "자동 색인되지는 않으며" in guide

    operations = _read("docs/guides/operations.md")
    assert "client-managed memory" in operations


def test_new_reference_docs_pin_high_risk_public_fields() -> None:
    """Keep the settings omitted before the v0.1.36 full-doc audit visible."""
    env_ref = _read("docs/reference/environment-variables.md")
    for token in (
        "MEMTOMEM_STM_DATA_DIR",
        "MEMTOMEM_STM_PROXY__ENABLED",
        "MEMTOMEM_STM_PROXY__CONFIG_PATH",
        "MEMTOMEM_STM_HOOK__METRICS_ENABLED",
        "MEMTOMEM_STM_SURFACING__USE_DAEMON",
        "AUTO_TUNE_SCORE_FLOOR",
        "AUTO_TUNE_SCORE_CEILING",
        "CONTEXT_TOOLS",
    ):
        assert token in env_ref, f"environment reference lost {token}"
    assert "MEMTOMEM_STM_ENABLED" not in env_ref
    assert "MEMTOMEM_STM_CONFIG_PATH" not in env_ref
    assert "| `MEMTOMEM_STM_PROXY__ENABLED` | boolean | `false` |" in env_ref
    assert "daemon handshakes" in env_ref.lower()
    assert "default state paths" not in env_ref

    from memtomem_stm.proxy.config import ProxyConfig

    assert ProxyConfig().enabled is False

    proxy_ref = _read("docs/reference/proxy-config.md")
    for token in ("json_depth", "min_section_chars", "description_override"):
        assert token in proxy_ref, f"proxy reference lost {token}"

    config_hub = _read("docs/configuration.md")
    for phrase in ("ProxyConfig", "environment/default-only", "Representative configuration"):
        assert phrase in config_hub, f"configuration source boundary lost {phrase!r}"


def test_public_tool_counts_match_runtime_registration_sets() -> None:
    from memtomem_stm.server import _OBSERVABILITY_TOOL_NAMES

    operations = _read("docs/guides/operations.md")
    assert "eight observability and admin actions" in operations
    assert "nine operator tools" not in operations
    assert "ten operator tools" not in operations

    mcp_ref = _read("docs/reference/mcp-tools.md")
    for name in _OBSERVABILITY_TOOL_NAMES:
        assert f"`{name}`" in mcp_ref
    assert len(_OBSERVABILITY_TOOL_NAMES) == 8
    assert "five model-facing tools" in mcp_ref
    assert "`stm_memory_propose`" in mcp_ref


def test_mcp_tool_reference_matches_optional_argument_signatures() -> None:
    """Pin the optional arguments that were previously documented as required/missing."""
    import inspect

    from memtomem_stm.server import (
        stm_compression_feedback,
        stm_memory_propose,
        stm_proxy_read_more,
        stm_surfacing_feedback,
        stm_surfacing_stats,
    )

    read_more = inspect.signature(stm_proxy_read_more)
    assert read_more.parameters["offset"].default == 0
    surfacing = inspect.signature(stm_surfacing_stats)
    assert surfacing.parameters["since"].default is None
    assert surfacing.parameters["limit"].default == 10

    feedback = inspect.signature(stm_surfacing_feedback)
    assert feedback.parameters["rating"].default is None
    assert feedback.parameters["memory_id"].default is None
    assert feedback.parameters["ratings"].default is None

    compression = inspect.signature(stm_compression_feedback)
    assert compression.parameters["kind"].default == "other"
    assert compression.parameters["trace_id"].default is None

    formation = inspect.signature(stm_memory_propose)
    assert formation.parameters["source_ref"].default == ""
    assert formation.parameters["idempotency_key"].default == ""

    mcp_ref = _read("docs/reference/mcp-tools.md")
    for token in (
        "offset?=0",
        "since?",
        "limit=10",
        "rating?",
        "memory_id?",
        "ratings?",
        'kind="other"',
        "trace_id?",
        'source_ref=""',
        'idempotency_key=""',
    ):
        assert token in mcp_ref, f"MCP tool reference lost {token}"


def test_surfacing_docs_pin_current_core_and_library_boundaries() -> None:
    readme = _read("README.md")
    surfacing = _read("docs/surfacing.md")
    for phrase in (
        "context_compose schema 2+",
        "legacy `mem_search`",
        "dependency fault",
        "review-first proposals",
        "first release to carry schema 3",
        "ProxyManager(index_engine=...)",
    ):
        assert phrase in surfacing, f"surfacing guide lost {phrase!r}"
    # The smoke's coverage claim has to move with the matrix, or both docs keep
    # telling a reader the newest verified Core is an older one. Derive the
    # versions from the matrix instead of naming them: hard-coded literals stay
    # green when a row is added, which is the drift this guards against.
    versions = _core_compat_versions()
    newest = max(versions, key=lambda version: tuple(int(part) for part in version.split(".")))
    for name, body in (("README.md", readme), ("docs/surfacing.md", surfacing)):
        # Read the coverage claim itself, not the whole document: version
        # strings live all over both files (install pins, prose about older
        # cores), so a document-wide search would report a release as covered
        # on the strength of an unrelated example.
        claim = [
            paragraph
            for paragraph in re.split(r"\n\s*\n", body)
            if "tested legacy baseline" in paragraph
        ]
        assert len(claim) == 1, (
            f"{name} must state its released-Core coverage in exactly one "
            f"paragraph naming the tested legacy baseline; found {len(claim)}"
        )
        # Every row must be named there, and as a bare token: both docs spell
        # most rows without a "Core " prefix ("0.3.9 first advertises schema
        # 2", "covers Core 0.3.13, 0.3.14, 0.4.0"), so a "Core X" literal
        # would only ever cover the rows someone remembered to prefix. The
        # lookaround keeps 0.3.1 from matching inside 0.3.14.
        for version in versions:
            assert re.search(rf"(?<![\w.]){re.escape(version)}(?![\w.])", claim[0]), (
                f"{name} does not name Core {version}, which the core-compat "
                "matrix verifies; the docs' coverage claim is missing a release"
            )
        # ...and the newest row is the one the docs call current. Read every
        # "current Core X" claim rather than looking the newest one up: a
        # membership check passes on a doc that adds the new claim and leaves
        # the old one standing beside it, which still reads as a stale ceiling.
        claims = set(re.findall(r"current Core (\d+(?:\.\d+)*)", body))
        assert claims == {newest}, (
            f"{name} calls Core {sorted(claims) or 'nothing'} the current "
            f"release; the core-compat matrix's newest row is {newest}, and "
            "every claim in the document has to say so"
        )
        assert "schema 4" in body
        assert "planned first release" not in body
    assert "planned for Core 0.3.12" not in surfacing
    assert "Cores newer than v0.3.11" not in surfacing
    assert "expected to carry schema 3" not in surfacing
    assert '"surfacing": {' not in surfacing


def test_first_success_guides_use_real_separate_upstreams() -> None:
    """The copyable happy paths must not promise filesystem tools from demo."""
    for relative in (
        "README.md",
        "docs/getting-started.md",
        "docs/guides/vibe-coding-getting-started-ko.md",
    ):
        body = _read(relative)
        assert "demo__demo_search" in body
        assert "mms add filesystem" in body
        assert "fs__read_file" in body
        assert "mcp__memtomem-stm__" in body


def test_first_success_guides_give_one_thread_request_and_name_its_follow_up() -> None:
    """Each guide carries the request as one copyable block, word for word the
    one ``mms init --demo`` prints (the Korean guide its own sentence), and
    names the tool and the section of the follow-up."""
    from memtomem_stm.cli._defaults import DEMO_CLIENT_PROMPT

    korean = (
        "memtomem-stm의 demo__demo_issue_thread MCP 도구로 이슈 스레드를 읽고, 최종 결정을 알려줘."
    )
    for relative, prompt in (
        ("README.md", DEMO_CLIENT_PROMPT),
        ("docs/getting-started.md", DEMO_CLIENT_PROMPT),
        ("docs/guides/vibe-coding-getting-started-ko.md", korean),
    ):
        body = _read(relative)
        blocks = re.findall(r"```text\n([^`]*demo__demo_issue_thread[^`]*)\n```", body)
        assert blocks == [prompt], relative
        after = body.split(f"```text\n{prompt}\n```", 1)[1]
        follow_up = " ".join(after.split("```", 1)[0].split())
        assert "`stm_proxy_select_chunks`" in follow_up, relative
        assert "`Final decision`" in follow_up, relative


def test_try_guides_give_the_trial_and_an_added_server_their_own_settings() -> None:
    """In each guide's section on ``mms try``, the trial has the settings the
    command runs under and an added server has the config models' defaults."""
    from memtomem_stm.cli._defaults import DEMO_TOOL_OVERRIDES
    from memtomem_stm.proxy.config import ProxyConfig, UpstreamServerConfig

    trial = DEMO_TOOL_OVERRIDES["demo_issue_thread"]
    trial_pair = (trial["compression"], f"{trial['max_result_chars']:,}")
    default_strategy = UpstreamServerConfig.model_fields["compression"].default.value
    default_pair = (
        default_strategy,
        f"{ProxyConfig.model_fields['default_max_result_chars'].default:,}",
    )
    pair = r"`?(\w+)`? compression with a configured budget of ([\d,]+) characters"

    def section(relative: str, heading: str) -> str:
        after = _read(relative).split(f"\n{heading}\n", 1)[1]
        return " ".join(re.split(r"\n## ", after, maxsplit=1)[0].split())

    readme = section("README.md", "## Try a long MCP response")
    guide = section("docs/getting-started.md", "## Try compression before registering a client")
    assert re.findall(rf"Trial settings: {pair}", readme) == [trial_pair]
    assert re.findall(rf"The trial reads the thread under {pair}", guide) == [trial_pair]
    for text in (readme, guide):
        assert re.findall(rf"A server you add gets {pair}", text) == [default_pair]
        assert len(re.findall(pair, text)) == 2

    korean = " ".join(_read("docs/guides/vibe-coding-getting-started-ko.md").split())
    assert re.findall(r"`?(\w+)`? 압축과 ([\d,]+)자 설정 예산으로 읽은", korean) == [trial_pair]
    assert re.findall(r"직접 추가한 서버는 `(\w+)` 압축으로 시작", korean) == [default_strategy]


def test_cli_docs_track_live_init_doctor_and_auto_hook_contracts() -> None:
    """Pin safety-sensitive help behavior rather than a stale option snapshot."""
    from click.testing import CliRunner

    from memtomem_stm.cli.hook_cmd import hook_command
    from memtomem_stm.cli.proxy import cli as mms_cli

    init_help = CliRunner().invoke(mms_cli, ["init", "--help"], terminal_width=200)
    assert init_help.exit_code == 0
    assert "--resume" in init_help.output
    assert "aborts when the config already exists" in init_help.output

    doctor = mms_cli.commands["doctor"]
    live_doctor_options = {
        option
        for param in doctor.params
        for option in getattr(param, "opts", ())
        if option.startswith("--")
    }
    doctor_section = re.search(
        r"### `doctor`\n(.*?)(?=\n### |\n## |\Z)",
        _read("docs/cli.md"),
        re.DOTALL,
    )
    assert doctor_section is not None
    for option in live_doctor_options:
        assert option in doctor_section.group(1)
    assert "default doctor run is passive" in doctor_section.group(1)
    assert "Per-connection probe timeout" in doctor_section.group(1)
    assert "Ollama endpoint" in doctor_section.group(1)
    assert "/api/tags" in doctor_section.group(1)
    assert "compression.md#local-ollama-setup" in doctor_section.group(1)

    doctor_help = CliRunner().invoke(mms_cli, ["doctor", "--help"], terminal_width=200)
    assert doctor_help.exit_code == 0
    assert "Per-connection probe timeout" in doctor_help.output

    hook_help = CliRunner().invoke(hook_command, ["--help"], terminal_width=200)
    assert hook_help.exit_code == 0
    for body in (
        hook_help.output,
        _read("docs/cli.md"),
        _read("docs/guides/native-hooks.md"),
    ):
        assert "turn_id" in body
        assert "Claude" in body


def test_local_ollama_setup_documents_doctor_recovery_commands() -> None:
    """The doctor hints must point at a complete, copyable recovery journey."""
    compression = _read("docs/compression.md")
    section = re.search(
        r"### Local Ollama setup\n(.*?)(?=\n### |\n## |\Z)",
        compression,
        re.DOTALL,
    )
    assert section, "docs/compression.md lost the doctor Ollama target"
    body = section.group(1)
    for command in (
        "ollama serve",
        "ollama pull nomic-embed-text",
        "ollama pull qwen3:4b",
        "curl http://localhost:11434/api/tags",
        "mms doctor",
    ):
        assert command in body
    assert "never runs inference or pulls models" in body
    assert "remote Ollama server" in body


def test_model_aware_ceiling_docs_match_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem_stm.proxy.config import MODEL_CONTEXT_WINDOWS, ProxyConfig
    from memtomem_stm.surfacing.config import SurfacingConfig

    small_model = "docs-test-small-model"
    monkeypatch.setitem(MODEL_CONTEXT_WINDOWS, small_model, 32_000)
    surfacing = SurfacingConfig(
        consumer_model=small_model,
        max_injection_chars=4_000,
        max_results=5,
    )
    assert surfacing.effective_max_injection_chars() == 1_500
    assert surfacing.effective_max_results() == 2
    assert (
        SurfacingConfig(
            consumer_model="unknown-model",
            max_injection_chars=4_000,
            max_results=5,
        ).effective_max_injection_chars()
        == 4_000
    )

    proxy = ProxyConfig(
        consumer_model=small_model,
        default_max_result_chars=99_999,
    )
    calculated = int(
        MODEL_CONTEXT_WINDOWS[small_model] * proxy.context_budget_ratio * proxy.chars_per_token
    )
    assert proxy.effective_max_result_chars() == min(calculated, 99_999)

    compression = _read("docs/compression.md")
    for phrase in (
        "Model-Aware Ceilings",
        "min(configured value, 1500)",
        "min(configured value, 2)",
        "does not choose a strategy or context window",
    ):
        assert phrase in compression


def test_stmconfig_env_walker_refuses_a_shape_it_would_undercount() -> None:
    """The completeness walker must fail loudly, not silently lose a block."""

    class _Nested(BaseModel):
        alpha: int = 1
        beta: str = "b"

    class _Direct(BaseModel):
        nested: _Nested = _Nested()

    assert _stmconfig_environment_defaults(_Direct) == {
        "MEMTOMEM_STM_NESTED__ALPHA": 1,
        "MEMTOMEM_STM_NESTED__BETA": "b",
    }

    class _Optional(BaseModel):
        nested: _Nested | None = None

    # pydantic-settings builds an optional block from the same suffixed
    # variables, so the walker must not collapse it into one leaf.
    assert _stmconfig_environment_defaults(_Optional) == {
        "MEMTOMEM_STM_NESTED__ALPHA": 1,
        "MEMTOMEM_STM_NESTED__BETA": "b",
    }

    class _Other(BaseModel):
        gamma: int = 2

    class _Ambiguous(BaseModel):
        nested: _Nested | _Other = _Nested()

    with pytest.raises(AssertionError, match=r"1 other model\(s\) and 0 non-None"):
        _stmconfig_environment_defaults(_Ambiguous)

    # A scalar arm is just as ambiguous: traversing would silently drop it.
    class _ModelOrScalar(BaseModel):
        nested: _Nested | str = "s"

    with pytest.raises(AssertionError, match=r"0 other model\(s\) and 1 non-None"):
        _stmconfig_environment_defaults(_ModelOrScalar)

    # A union with no model at all stays an ordinary leaf.
    class _ScalarUnion(BaseModel):
        value: int | None = None

    assert _stmconfig_environment_defaults(_ScalarUnion) == {"MEMTOMEM_STM_VALUE": None}


def test_environment_reference_warns_that_extractor_llm_defaults_differ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tabulated field default is not the extractor's absent-block behavior.

    ``ExtractionConfig.llm`` defaults to ``None`` and ``effective_llm()`` then
    substitutes a different profile, so every ``EXTRACTION__LLM__*`` row in the
    table describes a config the extractor only uses once someone materializes
    the block. Drive that materialization through the *environment*, the way a
    reader of this table would, and take the prompt failure from the production
    call rather than restating its keyword here.
    """
    import pydantic

    from memtomem_stm.config import STMConfig
    from memtomem_stm.proxy.config import ExtractionConfig, LLMProvider
    from memtomem_stm.proxy.extraction import FactExtractor

    absent = ExtractionConfig()
    assert absent.llm is None
    effective = absent.effective_llm()
    assert effective.provider is LLMProvider.OLLAMA
    assert effective.model == "qwen3:4b"
    assert effective.max_tokens == 1000

    # One leaf, set the way the table invites, materializes the whole block:
    # provider defaults to openai and startup then demands a credential.
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__EXTRACTION__LLM__MODEL", "docs-test-model")
    with pytest.raises(pydantic.ValidationError, match="api_key is required"):
        STMConfig()

    monkeypatch.setenv("MEMTOMEM_STM_PROXY__EXTRACTION__LLM__API_KEY", "docs-test-key")
    materialized = STMConfig().proxy.extraction
    assert materialized.llm is not None
    assert materialized.effective_llm().provider is LLMProvider.OPENAI
    assert materialized.effective_llm().model == "docs-test-model"

    # The production formatting call is what raises; the absent-block profile
    # survives the very same call.
    with pytest.raises(KeyError, match="max_chars"):
        asyncio.run(FactExtractor(materialized)._call_api("payload"))
    absent_extractor = FactExtractor(absent)
    assert absent_extractor._llm_cfg.system_prompt.format(max_facts=absent.max_facts), (
        "the absent-block prompt must format on the same path"
    )

    body = _read("docs/reference/environment-variables.md")
    caveat = body.split("### Caveat: `EXTRACTION__LLM__*` defaults", 1)[1]
    for phrase in (
        "provider `ollama`",
        "`qwen3:4b`",
        "`max_tokens` 1000",
        # The rule is categorical: a sibling left unset takes its field default.
        # An "any single variable flips the provider" claim would be false for
        # `__PROVIDER=ollama`, so the doc must name the per-sibling outcomes.
        "every sibling you did not set then takes the",
        "| `__PROVIDER` | `openai` |",
        "| `__SYSTEM_PROMPT` |",
        "`{max_chars}`",
        "`{max_facts}`",
    ):
        assert phrase in caveat, f"extractor-LLM caveat lost {phrase!r}"
    assert "the provider flips to `openai`" not in caveat, (
        "the unconditional phrasing is false when __PROVIDER is the leaf that is set"
    )


def test_environment_reference_is_complete_and_default_accurate() -> None:
    """Every STMConfig leaf must appear once with its actual model default."""
    from memtomem_stm.config import STMConfig

    body = _read("docs/reference/environment-variables.md")
    table = body.split("<!-- stmconfig-env:start -->", 1)[1].split("<!-- stmconfig-env:end -->", 1)[
        0
    ]
    documented: dict[str, str] = {}
    duplicates: list[str] = []
    for line in table.splitlines():
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        if len(cells) != 5 or not cells[0].startswith("`MEMTOMEM_STM_"):
            continue
        name = cells[0].strip("`")
        if name in documented:
            duplicates.append(name)
        default = cells[2]
        documented[name] = default[1:-1] if default.startswith("`") else default

    expected = _stmconfig_environment_defaults(STMConfig)
    assert duplicates == []
    assert documented.keys() == expected.keys()
    assert documented == {name: _documented_default(default) for name, default in expected.items()}

    for direct_name in (
        "MEMTOMEM_STM_HOOK_SURFACE_TOOLS",
        "MMS_CLIENT_SERVER_NAME",
        "MMS_NO_TUI",
        "NO_COLOR",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "KIMI_CODE_HOME",
        "APPDATA",
        "OTEL_SERVICE_NAME",
        "OTEL_RESOURCE_ATTRIBUTES",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    ):
        assert f"`{direct_name}`" in body


def test_public_notebook_inventory_and_state_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lone public notebook must not reference archived numbered lessons."""
    public_notebooks = sorted((REPO_ROOT / "notebooks").glob("*.ipynb"))
    notebook_readme = _read("notebooks/README.md")
    assert public_notebooks
    for notebook in public_notebooks:
        assert notebook.name in notebook_readme

    checked = [
        *public_notebooks,
        REPO_ROOT / "notebooks/_helpers.py",
        REPO_ROOT / "notebooks/_fixtures/doc_mcp.py",
        REPO_ROOT / "notebooks/_fixtures/fake_ltm.py",
    ]
    for path in checked:
        body = path.read_text(encoding="utf-8").lower()
        assert "notebook 02" not in body
        assert "notebook 03" not in body

    helper_path = REPO_ROOT / "notebooks/_helpers.py"
    spec = importlib.util.spec_from_file_location("public_notebook_helpers", helper_path)
    assert spec is not None and spec.loader is not None
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)

    isolated_keys = (
        "MEMTOMEM_STM_PROXY__CONFIG_PATH",
        "MEMTOMEM_STM_PROXY__CACHE__DB_PATH",
        "MEMTOMEM_STM_PROXY__METRICS__DB_PATH",
        "MEMTOMEM_STM_PROXY__COMPRESSION_FEEDBACK__DB_PATH",
        "MEMTOMEM_STM_PROXY__PROGRESSIVE_READS__DB_PATH",
        "MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH",
    )
    for key in isolated_keys:
        monkeypatch.setenv(key, "pre-test")
    monkeypatch.setenv("MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS", "false")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "true")
    kernel_home = os.environ.get("HOME", "")

    config_path = helpers.isolate_stm_state(prefix="docs_sync_")
    root = config_path.parent
    assert all(Path(os.environ[key]).parent == root for key in isolated_keys)
    child_env = helpers.isolated_cli_env(config_path)
    assert child_env["HOME"] == str(root)
    assert os.environ.get("HOME", "") == kernel_home

    notebook = json.loads(public_notebooks[0].read_text(encoding="utf-8"))
    notebook_source = "".join(line for cell in notebook["cells"] for line in cell.get("source", []))
    assert notebook_source.count('"mms"') >= 2
    assert notebook_source.count('"add"') >= 2
    assert "env=isolated_cli_env(config_path)" in notebook_source
    for token in (
        '"--compression"',
        '"selective"',
        '"doc__get_document"',
        '"stm_proxy_select_chunks"',
        "parse_toc_response",
        'assert toc is not None, "Expected a selective-compression TOC"',
    ):
        assert token in notebook_source


def test_readme_and_compatibility_hubs_link_to_split_docs() -> None:
    """The journey/reference split remains discoverable from stable entrypoints."""
    readme = _read("README.md")
    assert "docs/README.md" in readme
    assert "docs/getting-started.md" in readme
    assert "docs/guides/operations.md" in readme
    assert "docs/guides/vibe-coding-getting-started-ko.md" in readme

    getting_started = _read("docs/getting-started.md")
    assert "guides/vibe-coding-getting-started-ko.md" in getting_started

    cli_hub = _read("docs/cli.md")
    for target in (
        "reference/cli-gateway.md",
        "reference/cli-hooks.md",
        "reference/cli-projects.md",
        "reference/mcp-tools.md",
    ):
        assert target in cli_hub

    config_hub = _read("docs/configuration.md")
    for target in (
        "reference/environment-variables.md",
        "reference/proxy-config.md",
    ):
        assert target in config_hub

    docs_hub = _read("docs/README.md")
    for target in (
        "getting-started.md",
        "guides/vibe-coding-getting-started-ko.md",
        "reference/environment-variables.md",
        "guides/operations.md",
        "compression.md",
        "surfacing.md",
        "adr/README.md",
    ):
        assert target in docs_hub


def test_toolgraph_gateway_guide_pins_observability_contract() -> None:
    """Keep gateway onboarding literals tied to their runtime sources."""
    guide = _read("docs/guides/toolgraph-policy-gateway.md")
    server = _read("src/memtomem_stm/server.py")
    manager = _read("src/memtomem_stm/proxy/manager.py")

    env_flag = "MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS"
    counter = "would_block_calls"
    assert env_flag in guide and env_flag in server
    assert counter in guide and counter in manager


def test_mcp_tools_reference_documents_the_feedback_always_load_hint() -> None:
    """The opt-in's variable and wire key, as the tools reference states them (#1033)."""
    reference = _read("docs/reference/mcp-tools.md")
    server = _read("src/memtomem_stm/server.py")

    assert "MEMTOMEM_STM_ALWAYS_LOAD_FEEDBACK_TOOL" in reference
    assert '"anthropic/alwaysLoad"' in server
    assert '"anthropic/alwaysLoad": true' in reference
    assert '"alwaysLoad": false' in reference


# (pin, Core's declared mcp requirement, redundant?) — the shapes the advisory
# will actually meet. The unsafe direction is a wrong "drop the pin", so every
# ambiguous shape must land on False.
_MCP_PIN_CASES: tuple[tuple[str, str, bool], ...] = (
    ("mcp<2", "mcp[cli]>=1.28.1", False),  # Core 0.3.8-0.3.13 today
    ("mcp<2", "mcp<3", False),  # a cap, but above ours
    ("mcp<2", "mcp!=2", False),  # rejects the boundary, admits 3.x
    ("mcp<2", "mcp!=2.*", False),
    ("mcp<2", "mcp<2.1,!=2.0.0", False),  # rejects samples, admits 2.0.1
    ("mcp<2", "mcp<3\nmcp!=2.*", False),  # jointly sufficient, singly not
    ("mcp<2", "mcp==1!0.*", False),  # epoch 1 sorts above every epoch 0
    ("mcp<2", "mcp~=1!0.5", False),
    ("mcp<2", "httpx>=1.0", False),  # no mcp requirement at all
    ("mcp<2", "mcp<2", True),
    ("mcp<2", "mcp~=1.28", True),  # >=1.28, ==1.*
    ("mcp<2", "mcp~=1.28.1", True),
    ("mcp<2", "mcp==1.*", True),
    ("mcp<2", "mcp<=1.99", True),
    ("mcp<2", "mcp>=1.28.1,<2", True),
)


@pytest.mark.parametrize(("pin", "requires", "redundant"), _MCP_PIN_CASES)
def test_mcp_pin_expiry_probe_only_certifies_a_proven_cap(
    pin: str, requires: str, redundant: bool
) -> None:
    """The advisory's pin probe, exercised as code rather than as a substring."""
    smoke = _load_core_compat_smoke()
    assert smoke.mcp_pin_is_redundant(pin, requires, "3.12.8")[0] is redundant


def test_mcp_pin_expiry_probe_evaluates_markers_against_core_python() -> None:
    """An inactive marker must not be judged, and packaging must not guess.

    packaging fills any environment key it is not given from the *running*
    interpreter, which is STM's, not the Core venv's — so a requirement gated
    on a python version Core does not have could otherwise certify a drop.
    """
    smoke = _load_core_compat_smoke()
    gated = 'mcp<2; python_full_version >= "3.12.6"'
    assert smoke.mcp_pin_is_redundant("mcp<2", gated, "3.12.8")[0] is True
    assert smoke.mcp_pin_is_redundant("mcp<2", gated, "3.12.4") == (False, [])
    # An extra-gated requirement is not active: the workflow installs no extras.
    assert smoke.mcp_pin_is_redundant("mcp<2", 'mcp<2; extra == "cli"', "3.12.8") == (False, [])


def test_mcp_pin_expiry_probe_refuses_a_pin_it_cannot_judge() -> None:
    """A pin with no upper bound has no boundary to prove anything against."""
    smoke = _load_core_compat_smoke()
    with pytest.raises(ValueError, match="declares no upper bound"):
        smoke.mcp_pin_is_redundant("mcp>=1", "mcp<2", "3.12.8")


def test_core_compat_matrix_parser_reads_every_valid_row_spelling() -> None:
    """A row the parser cannot see is a row every guard above silently skips.

    The guards that read the advisory matrix are only as strong as this scan:
    a version it misses is a version the docs never have to name, and a stale
    coverage claim then passes. YAML accepts more row spellings than the
    workflow happens to use today, so pin the ones a maintainer could write.
    """
    workflow = (
        "jobs:\n"
        "  smoke:\n"
        "    strategy:\n"
        "      matrix:\n"
        "        include:\n"
        '          - core: "0.3.8"\n'
        "            expected: legacy\n"
        "\n"
        "          # a comment between rows, and a blank line above it\n"
        "          - expected: schema4\n"
        "            core: '0.4.0'\n"
        "          - core: 0.5.0\n"
        "            expected: schema4\n"
        "            metadata:\n"
        "              core: 9.9.9\n"
        "          -\n"
        '            core: "0.6.0"\n'
        "            expected: schema4\n"
        "# a comment at column zero ends nothing in YAML\n"
        '          - core: "0.7.0"\n'
        "            expected: schema4\n"
        "    steps:\n"
        "      - run: |\n"
        "          echo '- core: \"9.9.9\"'\n"
    )
    matrix = _matrix_block(workflow)
    rows = _matrix_rows(matrix)
    versions = [_row_values(row, "core") for row in rows]
    assert versions == [["0.3.8"], ["0.4.0"], ["0.5.0"], ["0.6.0"], ["0.7.0"]], (
        "the matrix parser lost a row spelling: quoting, key order, a bare "
        "sequence marker, comments and blank lines are all legal YAML, and a "
        "row it cannot see is a release the docs guard never demands"
    )
    # ...and depth is not order: the nested ``core`` under ``metadata`` is not
    # ``matrix.core``, so it must not be read as one.
    assert _row_values(rows[2], "expected") == ["schema4"]
    # Row-shaped text inside a `run:` script is not a row: the block ends at
    # `steps:`, the first content line no deeper than `include:`.
    assert "echo" not in matrix


_STM_INSTALL_LINE = re.compile(r"uv tool install 'memtomem-stm>=0\.2,<0\.(\d+)'")


def _stm_install_ceiling_admits(guide: str, version: str) -> bool:
    """Whether ``version`` sits below the ceiling of the guide's STM install line.

    Only the upper bound is read: the ``>=0.2`` floor is part of the regex and
    of the whole-line pin, and a release this checkout builds is never below
    it. A missing line admits nothing, so deleting the command cannot pass as a
    ceiling that is high enough.
    """
    match = _STM_INSTALL_LINE.search(guide)
    if match is None:
        return False
    major, minor = (int(part) for part in version.split(".")[:2])
    return (major, minor) < (0, int(match.group(1)))


@pytest.mark.parametrize(
    ("ceiling", "version", "admitted"),
    (
        ("<0.8", "0.7.1", True),
        ("<0.8", "0.8.0", False),  # the next minor release must rerun the guide
        ("<0.7", "0.7.0", False),  # #1241: the ceiling 0.7.0 shipped under
        ("<0.8", "1.0.0", False),
    ),
)
def test_stm_install_ceiling_admits_compares_minor_against_the_ceiling(
    ceiling: str, version: str, admitted: bool
) -> None:
    guide = f"uv tool install 'memtomem-stm>=0.2,{ceiling}'\n"
    assert _stm_install_ceiling_admits(guide, version) is admitted
    assert _stm_install_ceiling_admits("no install line\n", version) is False


def test_reviewed_memory_resume_guide_admits_this_stm_release() -> None:
    """The guide's STM range must admit the release this checkout builds.

    Core's range is checked against the newest compat-matrix row; STM's had no
    such anchor, so it kept excluding 0.7.0 after that shipped (#1241). The
    version comes from ``pyproject.toml``, the source ``release_check`` ties
    the tag to. A minor-version bump turns this red on purpose: rerun the
    walkthrough on the new release, then raise the ceiling.
    """
    version = tomllib.loads(_read("pyproject.toml"))["project"]["version"]
    guide = _read("docs/guides/reviewed-memory-resume.md")
    assert _stm_install_ceiling_admits(guide, version), (
        f"reviewed-memory-resume guide's memtomem-stm range does not admit {version}; "
        "rerun the walkthrough on it and raise the ceiling"
    )


def test_reviewed_memory_resume_guide_matches_core_contract_smoke() -> None:
    """Keep the copy/paste core CLI flow tied to the released-core advisory."""
    guide = _read("docs/guides/reviewed-memory-resume.md")
    for snippet in (
        "mm mem init",
        "mm pinned set resume-contract",
        "--scope project_local",
        '--description "Reviewed project resume contract"',
        "--priority 10",
        "mm pinned list --json",
        'mm pinned compose "blue-green rollback checklist"',
        "mm index .memtomem/memories.local/resume-demo.md --namespace resume-demo --force",
        "mm review list",
        "mm review show CANDIDATE_ID",
        "mm review reject CANDIDATE_ID",
        "mm pinned delete resume-contract --scope project_local",
        "mm gc orphan-sources --apply",
        "mms remove resume_fs --yes",
    ):
        assert snippet in guide, f"reviewed-memory-resume guide lost {snippet!r}"

    # Pin the executable lines whole, not the version substrings inside them:
    # a version string survives in prose after the command that installs it
    # has been edited out from under it, so substrings alone would keep
    # passing over a recipe that no longer installs anything.
    for command in (
        "uv tool install 'memtomem[all]>=0.4,<0.7'",
        "uv tool install 'memtomem-stm>=0.2,<0.9'",
        "uv tool install --reinstall 'memtomem[all]>=0.4,<0.7'",
        "export MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS="
        '\'["--from","memtomem>=0.4,<0.7","memtomem-server"]\'',
        # The step-3 block promises adjacent snippets, which only render when
        # the preview cap leaves room after the matched chunk; every demo
        # section is longer than the default cap of 300.
        "export MEMTOMEM_STM_SURFACING__PREVIEW_MAX_CHARS=1200",
        "unset MEMTOMEM_STM_SURFACING__PREVIEW_MAX_CHARS",
    ):
        assert command in guide, f"reviewed-memory-resume guide lost {command!r}"

    # Core 0.4.0 and STM 0.2.0 declare mcp>=2 themselves, so the `mcp<2` this
    # recipe used to carry in three separate places now makes an environment
    # unresolvable rather than merely redundant. Guard the fenced commands
    # only — prose may legitimately describe the older stack — and strip
    # whitespace first so a spaced `mcp < 2` cannot walk past the check.
    fenced = "".join(re.findall(r"```.*?```", guide, re.DOTALL))
    assert "mcp<2" not in re.sub(r"\s+", "", fenced), (
        "reviewed-memory-resume guide reacquired an mcp<2 constraint in an "
        "executable block; with a 0.4/0.2 stack that environment cannot resolve"
    )
    assert "does not approve" in guide and "one implicitly." in guide
    # Raising the STM ceiling across 0.7.0 crosses a daemon-protocol change, so
    # the install step has to send an existing install through the runbook
    # that stops the old daemon first -- and before the command, since a reader
    # who meets it afterwards has already replaced the old build. Step 3 links
    # the same runbook, so presence alone would not notice this one going.
    upgrading = guide.find("[Upgrading](operations.md#upgrading)")
    assert 0 <= upgrading < guide.index("uv tool install 'memtomem-stm"), (
        "reviewed-memory-resume guide must point to the Upgrading runbook before "
        "its memtomem-stm install command"
    )
    assert "\nmms daemon stop --all\n" not in guide
    assert "schema 4" in guide

    workflow = _read(".github/workflows/core-compat-advisory.yml")
    for version in ('core: "0.3.12"', 'core: "0.3.13"'):
        assert version in workflow
    # The newest released Core must be a row, with the expectation and the
    # (empty) pin it was verified under. A membership check on the version
    # alone would pass on a commented-out row, and the well-formedness count
    # below passes whether or not this row exists at all — deleting it outright
    # is exactly the regression that check cannot see.
    #
    # Read the rows the matrix block declares rather than the whole file:
    # row-shaped text is legal in a `run: |` script, so a file-wide search
    # proves the shape exists somewhere, not that the workflow runs it. The
    # newest row is derived, not named, so adding a Core does not need a test
    # edit — and the guide's upper bound below is checked against it.
    newest_version = max(
        _core_compat_versions(), key=lambda version: tuple(int(p) for p in version.split("."))
    )
    newest_rows = [
        row for row in _core_compat_rows() if _row_values(row, "core") == [newest_version]
    ]
    assert len(newest_rows) == 1, (
        f"core-compat matrix declares Core {newest_version} in {len(newest_rows)} rows; "
        "the newest released Core must be exactly one row"
    )
    assert _row_values(newest_rows[0], "expected") == ["schema4"], (
        f"Core {newest_version} advertises context_compose schema 4"
    )
    assert _row_values(newest_rows[0], "mcp_pin") == [""], (
        f"Core {newest_version} declares mcp[cli]>=2.0.0,<3 itself; a pin it never "
        "asked for would hold it back"
    )
    # The guide's install ranges must admit the newest verified Core, or the
    # recipe installs an older one than the matrix proves works.
    newest_minor = tuple(int(p) for p in newest_version.split(".")[:2])
    bound = re.search(r"uv tool install 'memtomem\[all\]>=0\.4,<0\.(\d+)'", guide)
    assert bound is not None and (0, int(bound.group(1))) > newest_minor, (
        f"reviewed-memory-resume guide's Core range does not admit Core {newest_version}, "
        "the newest row of .github/workflows/core-compat-advisory.yml"
    )
    # The pin is per matrix row, so a newly added Core does not inherit it, and
    # it announces its own expiry rather than outliving the Core gap. Pin every
    # link of that wiring: declaring the field is worthless if the install step
    # stops consuming it or the probe stops being conditional on it.
    assert 'mcp_pin: "mcp<2"' in workflow
    for wiring in (
        '${MCP_PIN:+"$MCP_PIN"}',  # an empty pin adds no install argument
        "if: ${{ matrix.mcp_pin != '' }}",  # probe only runs for pinned rows
        # ...and the judgement runs the tracked, unit-tested helper rather than
        # inline YAML no test can reach.
        "scripts/core_compat_smoke.py",
        "--check-mcp-pin",
        "--core-requires",
    ):
        assert wiring in workflow, f"core-compat advisory lost mcp_pin wiring: {wiring}"
    # Both consumers need the field: the install step to apply the pin and the
    # probe step to judge it. A membership check would survive losing either.
    assert workflow.count("MCP_PIN: ${{ matrix.mcp_pin }}") == 2, (
        "the matrix pin must reach both the install step and the expiry probe"
    )
    # Every matrix row must declare both the Core it installs and the
    # capability it expects. Checked over the same row slices the docs guard
    # reads, so the two cannot disagree about what a row is: a pattern that
    # counted `- core:` lines would miss a row whose keys are ordered the other
    # way round, and pass it as well-formed while the smoke runs with an empty
    # `--expect`.
    rows = _core_compat_rows()
    assert len(rows) >= 5, "core-compat matrix lost rows"
    # Read the accepted expectations off the smoke itself rather than listing
    # them here, so a row cannot name one the smoke would reject and a new one
    # does not have to be added in two places. ``null``, a typo and a trailing
    # comment all land outside this set, which is the point: each of them
    # reaches the smoke as an ``--expect`` it refuses.
    choices = re.search(r'"--expect",\s*choices=\(([^)]*)\)', _read("scripts/core_compat_smoke.py"))
    assert choices is not None, "core-compat smoke lost its --expect choices"
    allowed = set(re.findall(r'"([^"]+)"', choices.group(1)))
    assert allowed, "core-compat smoke declares no --expect choices"
    for row in rows:
        expectations = _row_values(row, "expected")
        assert len(expectations) == 1, (
            f"core-compat matrix row declares {len(expectations)} `expected:` "
            f"keys, expected one:\n{row}"
        )
        assert expectations[0] in allowed, (
            f"core-compat row expects {expectations[0]!r}, which the smoke does "
            f"not accept (choices: {sorted(allowed)}):\n{row}"
        )

    smoke = re.sub(r"\s+", " ", _read("scripts/core_compat_smoke.py"))
    for token in (
        "_init_current_guide",
        '"resume-contract"',
        '"project_local"',
        '"resume-demo"',
        '"pinned", "list", "--json"',
        '"review", "list"',
        '"review", "show"',
        '"review", "approve"',
        '"compat-smoke"',
        # The guide's destructive cleanup commands must be *executed* by the
        # advisory, not merely pinned as guide substrings above.
        "_assert_guide_cleanup",
        '"review", "reject"',
        '"demo-operator"',
        '"pinned", "delete", "resume-contract", "--scope", "project_local"',
        '"gc", "orphan-sources"',
        '"gc", "orphan-sources", "--apply", "--yes"',
    ):
        assert token in smoke, f"released-core advisory lost guide contract token {token!r}"

    # ``--apply`` prompts; the guide has to say so, because the copyable form
    # omits ``--yes`` while any non-interactive caller needs it.
    assert "add `--yes` only in a" in guide

    # The guide's STM-side cleanup commands, checked against the live CLI.
    from click.testing import CliRunner

    from memtomem_stm.cli.proxy import cli as mms_cli

    remove_help = CliRunner().invoke(mms_cli, ["remove", "--help"], terminal_width=200)
    assert remove_help.exit_code == 0
    assert "--yes" in remove_help.output
    daemon_stop_help = CliRunner().invoke(mms_cli, ["daemon", "stop", "--help"], terminal_width=200)
    assert daemon_stop_help.exit_code == 0
    assert "--all" in daemon_stop_help.output


def test_otlp_export_doc_matches_the_shipped_span_vocabulary() -> None:
    """The published attribute table must be exactly what the code emits.

    This drifted once already: the guide promised ``stm.selection_id``,
    ``stm.cache_hit``, an argument digest and an OpenInference marker that no
    call site emitted. A privacy claim that overstates what is *withheld* is
    the benign direction; one that understates what is *sent* is not, so pin
    both directions.
    """
    from memtomem_stm.observability.otlp import _SPAN_ATTRIBUTES

    doc = (REPO_ROOT / "docs" / "otlp-export.md").read_text(encoding="utf-8")
    table = doc.split("### Attribute vocabulary", 1)[1].split("`error.type`", 1)[0]

    documented: dict[str, set[str]] = {}
    for line in table.splitlines():
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        if len(cells) != 2 or not cells[0].startswith("`"):
            continue
        documented[cells[0].strip("`")] = {
            token.strip().strip("`") for token in cells[1].split(",") if token.strip()
        }

    emitted = {
        span: {attribute for attribute, _type in mapping.values()}
        for span, mapping in _SPAN_ATTRIBUTES.items()
    }

    assert documented == emitted, (
        "docs/otlp-export.md's attribute table and _SPAN_ATTRIBUTES disagree.\n"
        f"documented-only: { {k: v - emitted.get(k, set()) for k, v in documented.items() if v - emitted.get(k, set())} }\n"
        f"emitted-only: { {k: v - documented.get(k, set()) for k, v in emitted.items() if v - documented.get(k, set())} }"
    )


def test_adr_0001_cited_paths_and_call_site_claim_hold() -> None:
    """ADR 0001's cited repo paths exist and its ``log_feedback`` claim is true.

    The ADR names concrete repo paths and states exactly which call sites emit
    the selection log's ``feedback`` event — since #469, the operator labelling
    command and nothing else. Both statements rot silently when code moves;
    pin them here so the ADR fails CI instead of aging in prose. The explicit
    expected set below makes a regex miss loud: coverage cannot silently shrink
    to an easier subset of citations.

    The emitter is pinned as an exact (file, enclosing function) pair, and the
    call count with it. The ADR claims *one* production call site in the
    operator labelling command: a file-only pin would pass while a second
    emitter sat in the same module, and a count-only pin would pass while the
    emitter moved onto the proxy's request path — which is the change that
    would turn the stream from operator judgement into a continuous signal, the
    thing an export must not misrepresent.
    """
    body = _read("docs/adr/0001-ecosystem-integration-contracts.md")

    cited = {
        token
        for token in re.findall(r"`([^`\n]+)`", body)
        if token == "CLAUDE.md" or token.startswith(("src/", "tests/", "docs/"))
    }
    expected = {
        "CLAUDE.md",
        "src/memtomem_stm/cli/selection_cmd.py",
        "src/memtomem_stm/data/policy-bundle.schema.json",
        "src/memtomem_stm/data/toolgraph-contract-v1/",
        "src/memtomem_stm/observability/otlp.py",
        "src/memtomem_stm/proxy/toolgraph_bundle.py",
        "src/memtomem_stm/proxy/toolgraph_cache.py",
        "src/memtomem_stm/proxy/toolgraph_provider.py",
        "src/memtomem_stm/surfacing/mcp_client.py",
        "src/memtomem_stm/utils/sqlite_private.py",
        "tests/test_docs_sync.py",
    }
    assert expected <= cited, f"ADR 0001 lost expected citations: {sorted(expected - cited)}"
    for relative in sorted(cited):
        target = REPO_ROOT / relative.rstrip("/")
        assert target.exists(), f"ADR 0001 cites missing path {relative}"
        if relative.endswith("/"):
            assert target.is_dir(), f"ADR 0001 cites {relative} as a directory"

    from memtomem_stm.proxy.selection_log import SelectionTelemetryLog

    assert callable(SelectionTelemetryLog.log_feedback)
    # ``_write_label`` is the labelling command's own append helper, split out
    # so a test can observe when the write runs. Pinning only the DIRECT
    # callers of ``log_feedback`` would therefore pin one name and leave the
    # loophole open: a request-path function calling ``_write_label`` emits
    # feedback while the direct-call list is unchanged. The claim the ADR makes
    # is about which code can cause a label to be written, so the pin is over
    # transitive reachability, not over one call edge.
    reaching = _functions_reaching(REPO_ROOT / "src", "log_feedback", base=REPO_ROOT)
    assert reaching == _EXPECTED_FEEDBACK_EMITTERS, (
        f"ADR 0001 states the operator labelling command is the only production code that "
        f"can emit a feedback record, but these functions reach log_feedback: {sorted(reaching)}. "
        "Update the ADR's matrix note alongside this pin, and if a new emitter is on the "
        "request path, say so explicitly, because that changes what the stream is."
    )


# The labelling command, its append helper, and nothing else. Written out
# rather than computed so the pin is a statement about the code, not a
# restatement of whatever the walk happens to return.
_EXPECTED_FEEDBACK_EMITTERS = {
    ("src/memtomem_stm/cli/selection_cmd.py", "_write_label"),
    ("src/memtomem_stm/cli/selection_cmd.py", "feedback_command"),
}


def _functions_reaching(
    root: Path, target: str, *, base: Path | None = None
) -> set[tuple[str, str]]:
    """Every scope under *root* that can reach *target*.

    Reported as ``(path relative to *base*, scope name)``, where a scope is a
    function or the module body itself (``"<module>"``); *base* defaults to
    *root* so a synthetic tree can be walked by the same code.

    Matched on any MENTION of the name — ``x.log_feedback(...)``,
    ``log_feedback(...)``, and the bare reference in ``emit = x.log_feedback``
    alike — rather than on call syntax. An ``import ... as`` alias is followed
    too: ``from selection_cmd import _write_label as emit`` makes every
    mention of ``emit`` in that file count as a mention of ``_write_label``,
    which is the one shape a name-only walk would otherwise let through
    silently. Calling through an alias is a real
    emitter that a callee-name walk reports as nothing at all, so the guard
    fails closed on the reference instead. That over-approximates (an unrelated
    same-named helper trips it), which is the safe direction: a tripped guard
    gets read, while a missed edge lets the ADR's claim age into being false.
    Module bodies are scopes of their own because code outside any function
    runs at import; lambdas and nested definitions are attributed to the scope
    that encloses them. Fixed point over the resulting graph, so a wrapper
    chain of any depth is still reported.
    """
    # ``as_posix``, not ``str``: these keys are what callers compare against
    # written-out path literals, and ``str`` spells them with backslashes on
    # Windows, where every such comparison would fail for the separator alone.
    trees: list[tuple[str, ast.Module]] = [
        (path.relative_to(base or root).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
        for path in sorted(root.rglob("*.py"))
    ]

    # ``from m import x as y`` / ``import m as y``: within the importing FILE, a
    # mention of the local name is a mention of the original. Per file, and
    # module-qualified: a table keyed by local spelling alone would make every
    # `run` in the tree resolve to whatever one unrelated module imported under
    # that name, and the guard would fail on code that has nothing to do with
    # the emitter. Kept as a SET per name and only ever added to, because
    # scoping WITHIN a file means modelling function, lambda, class,
    # comprehension and ``global`` boundaries, and every shape missed there
    # unreports a real emitter; a union can only add a false positive, which
    # gets read.
    modules = {relative[:-3].replace("/", "."): relative for relative, _ in trees}

    def module_file(name: str | None) -> str | None:
        if not name:
            return None
        for dotted, relative in modules.items():
            if dotted == name or dotted.endswith("." + name):
                return relative
        return None

    imports: list[tuple[str, str, str | None, str]] = []
    for relative, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.asname:
                        imports.append((relative, alias.asname, node.module, alias.name))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        imports.append((relative, alias.asname, None, alias.name.split(".")[-1]))

    aliases: dict[str, dict[str, set[str]]] = {relative: {} for relative, _ in trees}
    changed = True
    while changed:
        # To a fixed point, because aliases chain across modules: `x as emit`
        # here, `emit as callit` there. One hop would report the middle name
        # while the function that actually calls the emitter went missing.
        changed = False
        for relative, local, module, name in imports:
            origins = {name}
            source = module_file(module)
            if source is not None:
                origins |= aliases[source].get(name, set())
            current = aliases[relative].setdefault(local, set())
            if not origins <= current:
                current |= origins
                changed = True

    def resolve(found: set[str], table: dict[str, set[str]]) -> set[str]:
        resolved = set(found)
        frontier = set(found)
        while frontier:
            grown: set[str] = set()
            for name in frontier:
                grown |= table.get(name, set()) - resolved
            resolved |= grown
            frontier = grown
        return resolved

    mentions: dict[tuple[str, str], set[str]] = {}
    for relative, tree in trees:

        def names_in(node: ast.AST) -> set[str]:
            found: set[str] = set()
            for child in ast.walk(node):
                if isinstance(child, ast.Attribute):
                    found.add(child.attr)
                elif isinstance(child, ast.Name):
                    found.add(child.id)
            return found

        module_scope = mentions.setdefault((relative, "<module>"), set())
        for statement in tree.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # The decorators run at import even though the body does not.
                for decorator in statement.decorator_list:
                    module_scope |= resolve(names_in(decorator), aliases[relative])
            else:
                module_scope |= resolve(names_in(statement), aliases[relative])
        for scope in ast.walk(tree):
            if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            mentions.setdefault((relative, scope.name), set())
            mentions[(relative, scope.name)] |= resolve(names_in(scope), aliases[relative]) - {
                scope.name
            }
    reaching: set[tuple[str, str]] = set()
    frontier = {target}
    while frontier:
        found = {
            scope
            for scope, mentioned in mentions.items()
            if scope not in reaching and mentioned & frontier
        }
        if not found:
            break
        reaching |= found
        frontier = {name for _, name in found}
    return reaching


def test_cli_md_freshness_preset_table_matches_init_mapping() -> None:
    """docs/cli.md's --freshness table pins three numbers: the ``live`` and
    ``reuse`` TTLs written by ``mms init`` and the schema default that
    ``balanced`` leaves in place. All three live in code; a drift in either
    direction must fail here, not in a user's cache behavior."""
    from memtomem_stm.proxy.config import CacheConfig

    cli_md = (REPO_ROOT / "docs" / "cli.md").read_text(encoding="utf-8")
    table = re.search(r"`--freshness` picks.*?see \[caching\]\(caching\.md\)", cli_md, re.DOTALL)
    assert table, "docs/cli.md lost the --freshness preset table"
    text = table.group(0)

    source = (REPO_ROOT / "src" / "memtomem_stm" / "cli" / "proxy.py").read_text(encoding="utf-8")
    mapping = re.search(r'\{"live": (\d+), "reuse": (\d+)\}\[freshness\]', source)
    assert mapping, "init's freshness mapping literal moved; update this pin"
    live_ttl, reuse_ttl = mapping.group(1), mapping.group(2)

    # Bind each TTL to its own row. Searching the whole table for both values
    # would still pass with the two swapped — the readers most likely to be
    # hurt by that are the ones who came here to learn which is which.
    for preset, ttl in (("live", live_ttl), ("reuse", reuse_ttl)):
        row = re.search(rf"^\|\s*`{preset}`[^|]*\|([^|]*)\|", text, re.MULTILINE)
        assert row, f"docs/cli.md lost the `{preset}` row of the --freshness table"
        assert f"`{ttl}`" in row.group(1), (
            f"documented {preset} TTL != code ({ttl}); row says {row.group(1).strip()!r}"
        )
    schema_default = CacheConfig().default_ttl_seconds
    assert schema_default is not None
    # Compare against the table as written. An earlier form of this line
    # searched `text.replace("3600 s", f"{schema_default:g} s")`, which
    # rewrote a stale documented value into the live one and then found it —
    # so a changed schema default passed the guard it was meant to trip.
    assert f"{schema_default:g} s" in text, (
        f"documented balanced default != schema default ({schema_default})"
    )


def test_list_json_keys_are_documented(tmp_path: Path) -> None:
    """Every top-level key ``mms list --json`` emits must appear in the docs'
    ``### list`` section.

    Pinned against the live command rather than the prose alone: #811 added
    ``config_valid`` / ``config_error`` while ``docs/cli.md`` still described
    the output as ``{config_path, servers}``, and nothing failed. A key that
    scripts branch on is exactly what a reader looks up in the docs.
    """
    from click.testing import CliRunner

    from memtomem_stm.cli.proxy import cli as mms_cli

    config = tmp_path / "stm_proxy.json"
    # One server, so `effective_servers` has an entry whose keys can be checked:
    # 0.7.0 added `delivery_format` / `tool_delivery_overrides` there while the
    # top-level check passed.
    servers = {"demo": {"prefix": "demo", "command": "python"}}
    config.write_text(json.dumps({"enabled": True, "upstream_servers": servers}), encoding="utf-8")
    result = CliRunner().invoke(mms_cli, ["list", "--json", "--config", str(config)])
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    entry = document["effective_servers"]["demo"]
    assert entry, "fixture must produce an effective_servers entry"
    emitted = set(document) | set(entry)

    cli_md = _read("docs/cli.md")
    section_match = re.search(r"### `list`\n(.*?)(?=\n### |\n## |\Z)", cli_md, re.DOTALL)
    if not section_match:
        pytest.fail("docs/cli.md must have a ### `list` section")
    section = section_match.group(1)
    # Either spelling counts: the shape blob quotes keys (`"config_path": ...`)
    # while the surrounding prose backticks them.
    undocumented = sorted(
        key for key in emitted if f'"{key}"' not in section and f"`{key}`" not in section
    )
    assert not undocumented, (
        f"docs/cli.md `list` section does not mention {undocumented} — "
        "`mms list --json` emits them; document the key alongside the change."
    )


def test_cli_md_tool_table_matches_advertised_input_schemas() -> None:
    """Each default tool's Arguments cell in ``docs/cli.md`` names every property
    of the input schema the server advertises, marking optional ones with ``?``.

    Read from the advertised schema rather than ``inspect.signature`` so the
    injected ``ctx`` stays out. 0.7.0 added ``response_format`` to both
    continuation tools; ``reference/mcp-tools.md`` gained it and this table did
    not.
    """
    from memtomem_stm import server

    tools = asyncio.run(server.mcp.list_tools())
    cli_md = _read("docs/cli.md")
    for tool in tools:
        row = next(
            (line for line in cli_md.splitlines() if line.startswith(f"| `{tool.name}` |")),
            None,
        )
        assert row is not None, f"docs/cli.md MCP tools table has no row for {tool.name}"
        cell = row.split("|")[2]
        documented: dict[str, bool] = {}
        for token in re.findall(r"`([^`]+)`", cell):
            name = re.match(r"[A-Za-z_]+", token)
            assert name, f"docs/cli.md {tool.name}: unreadable argument {token!r}"
            documented[name.group(0)] = "?" in token
        required = set(tool.input_schema.get("required", []))
        expected = {prop: prop not in required for prop in tool.input_schema["properties"]}
        assert documented == expected, (
            f"docs/cli.md {tool.name} arguments {documented} != advertised {expected} "
            "(name → optional)"
        )


def test_uninstall_runbook_puts_hook_backups_where_the_writer_puts_them() -> None:
    """The uninstall runbook must not imply `rm -rf ~/.memtomem ~/.mms` clears
    the host-settings backups.

    ``_write_backup`` writes beside the *host's* config (``path.parent /
    (path.name + ".bak")``), so an ``--apply`` leaves e.g.
    ``~/.claude/settings.json.bak`` — outside both STM directories, and a
    verbatim copy of a config that can hold API keys. An earlier revision of
    this runbook told users those files were swept up with the data dirs.
    """
    source = _read("src/memtomem_stm/cli/hook_hosts.py")
    assert 'path.parent / (path.name + (".bak"' in source, (
        "hook backup naming moved; re-check what docs/guides/operations.md tells users to delete"
    )

    operations = _read("docs/guides/operations.md")
    section = re.search(r"## Uninstalling completely\n(.*?)(?=\n## |\Z)", operations, re.DOTALL)
    assert section, "operations.md lost the 'Uninstalling completely' runbook"
    body = section.group(1)
    assert "settings.json.bak" in body, (
        "the uninstall runbook must name the host-adjacent hook backup path"
    )
    assert not re.search(r"rm -rf[^\n]*\n[^\n]*hook[^\n]*\.bak", body), (
        "the runbook implies `rm -rf` removes hook backups; it does not"
    )


def test_adr_0001_call_site_pin_rejects_a_second_emitter(tmp_path) -> None:
    """The pin must fail on a second emitter — including one that never names
    ``log_feedback`` at all.

    Two shapes, because the guard has been wrong about each in turn: a
    file-level pin passed for a second emitter in the SAME file, and a
    direct-call pin passed for a request-path function that reaches the emitter
    through the approved ``_write_label`` wrapper. Both are run through the
    guard's own walk over a synthetic tree rather than trusting the shape of
    the assertion.
    """
    src = tmp_path / "src"
    src.mkdir()
    (src / "selection_cmd.py").write_text(
        "def _write_label(log):\n"
        "    return log.log_feedback(selection_id='a')\n"
        "\n"
        "def feedback_command(log):\n"
        "    return _write_label(log)\n",
        encoding="utf-8",
    )
    baseline = _functions_reaching(src, "log_feedback")
    assert baseline == {
        ("selection_cmd.py", "_write_label"),
        ("selection_cmd.py", "feedback_command"),
    }

    # (a) a second direct emitter in the same file.
    (src / "selection_cmd.py").write_text(
        (src / "selection_cmd.py").read_text(encoding="utf-8")
        + "\ndef sneaky_second_emitter(log):\n    return log.log_feedback(selection_id='b')\n",
        encoding="utf-8",
    )
    assert ("selection_cmd.py", "sneaky_second_emitter") in _functions_reaching(src, "log_feedback")

    # (b) a request-path emitter that only calls the approved wrapper — the
    # case a direct-call pin cannot see, since the ``log_feedback`` call sites
    # are still exactly the one.
    (src / "proxy_path.py").write_text(
        "from selection_cmd import _write_label\n"
        "\n"
        "async def call_tool(log):\n"
        "    return _write_label(log)\n",
        encoding="utf-8",
    )
    reaching = _functions_reaching(src, "log_feedback")
    assert ("proxy_path.py", "call_tool") in reaching, (
        "a wrapper-hop emitter must be reported; a direct-call pin misses it"
    )

    # (c) an emitter that never CALLS the name — it binds it and calls the
    # binding. A walk over callee names sees `emit(...)` and reports nothing.
    (src / "aliased.py").write_text(
        "def emit_by_alias(log):\n    emit = log.log_feedback\n    return emit(selection_id='c')\n",
        encoding="utf-8",
    )
    assert ("aliased.py", "emit_by_alias") in _functions_reaching(src, "log_feedback"), (
        "an aliased emitter must be reported; the guard fails closed on the reference"
    )

    # (c2) the same hop through an IMPORT alias, which is how a real
    # request-path module would reach the helper — and the shape a name-only
    # walk reports as nothing, since neither `log_feedback` nor `_write_label`
    # is ever spelled at the call.
    (src / "imported_alias.py").write_text(
        "from selection_cmd import _write_label as emit\n"
        "\n"
        "def request_path(log):\n"
        "    return emit(log)\n",
        encoding="utf-8",
    )
    assert ("imported_alias.py", "request_path") in _functions_reaching(src, "log_feedback"), (
        "an import-aliased emitter must be reported"
    )

    # (c3) other code in the same file binding that local name to something
    # else — a sibling function, a nested function, and a class body. Each is a
    # scope this walk does not model; a table that let any of them REPLACE the
    # emitter's alias would stop reporting (c2), which is the guard going quiet
    # because of code somewhere else in the file.
    (src / "imported_alias.py").write_text(
        (src / "imported_alias.py").read_text(encoding="utf-8") + "\ndef unrelated(log):\n"
        "    from json import dumps as emit\n"
        "    return emit(log)\n"
        "\ndef outer(log):\n"
        "    def inner():\n"
        "        from json import loads as emit\n"
        "        return emit('{}')\n"
        "    return inner()\n"
        "\nclass Holder:\n"
        "    from json import dump as emit\n",
        encoding="utf-8",
    )
    assert ("imported_alias.py", "request_path") in _functions_reaching(src, "log_feedback"), (
        "another binding of the same local name — sibling function, nested function, or "
        "class body — must not unreport the real emitter"
    )

    # (c4) a two-hop chain: one module aliases the helper, the next aliases
    # THAT alias. Neither `log_feedback` nor `_write_label` is spelled at the
    # call, and a single-hop resolution reports only the middle name.
    (src / "hop_one.py").write_text(
        "from selection_cmd import _write_label as emit\n", encoding="utf-8"
    )
    (src / "hop_two.py").write_text(
        "from hop_one import emit as callit\n\ndef chained(log):\n    return callit(log)\n",
        encoding="utf-8",
    )
    assert ("hop_two.py", "chained") in _functions_reaching(src, "log_feedback"), (
        "an alias of an alias must still be reported"
    )

    # (c5) the negative: another module binding an unrelated symbol to a name
    # this file also uses. A table keyed by local spelling alone would make
    # THIS `run` resolve to the approved command and report a function that
    # never touches it — a guard that fails CI on unrelated code stops being
    # read.
    (src / "elsewhere.py").write_text(
        "from third_party import feedback_command as run\n", encoding="utf-8"
    )
    (src / "unrelated.py").write_text("def helper(x):\n    return run(x)\n", encoding="utf-8")
    reaching_now = _functions_reaching(src, "log_feedback")
    assert ("unrelated.py", "helper") not in reaching_now, (
        "an alias bound in another module must not travel by spelling alone"
    )

    # (d) an emitter at module level, outside any function.
    (src / "at_import.py").write_text("log.log_feedback(selection_id='d')\n", encoding="utf-8")
    assert ("at_import.py", "<module>") in _functions_reaching(src, "log_feedback"), (
        "a module-level emitter runs at import and must be reported"
    )


def test_functions_reaching_reports_posix_separated_keys(tmp_path) -> None:
    """Keys are compared against written-out literals, so their separator is
    part of the contract.

    ``_EXPECTED_FEEDBACK_EMITTERS`` spells its paths with forward slashes; a
    key built by ``str(Path)`` spells them with backslashes on Windows, so the
    ADR pin would fail there for the separator alone — on every run, on a
    platform whose CI gates merge. Exercised through a NESTED file, because a
    top-level one has no separator to get wrong.
    """
    src = tmp_path / "src"
    (src / "cli").mkdir(parents=True)
    (src / "cli" / "selection_cmd.py").write_text(
        "def _write_label(log):\n    return log.log_feedback(selection_id='a')\n",
        encoding="utf-8",
    )
    reaching = _functions_reaching(src, "log_feedback")
    assert reaching == {("cli/selection_cmd.py", "_write_label")}


def test_release_publish_steps_scope_skip_existing_to_the_dry_run_lane() -> None:
    """Only the TestPyPI upload may skip files the index already has (#953).

    A dry run is expected to be attempted more than once for one version — a
    re-run after a lost response, a re-pushed ``test-v*`` tag — and TestPyPI
    already holds those filenames, so without the flag the job can never go
    green again. (It skips them; publishing a CHANGED build needs a new
    version, since ``release_check`` ties the tag to `pyproject.toml`.)
    Production must keep refusing them: there an existing file means the
    version was already published. The flag's spelling is part of the contract
    — the runner only WARNS on an input an action does not declare, so a typo
    would upload successfully and surface as a failure on someone's rerun
    months later, which is exactly the failure this pins.

    Assertions are on canonical block formatting: reformatting these steps
    means updating this test in the same change.
    """
    workflow = _read(".github/workflows/release.yml")

    def _active(block: str) -> list[str]:
        """The block's real YAML lines, indentation kept, comments dropped.

        Every assertion below runs against these. A commented-out line still
        contains its own text, so a substring check over the raw block would
        read ``# repository-url: …`` as the input being set — and that one
        edit sends the skipping upload to production. Keeping the indentation
        is what binds an input to its ``with:`` block rather than to any line
        that happens to spell it. A list, not a set: the count below is the
        whole point, and a second step spelling the flag identically is
        exactly the edit that must not collapse into one.
        """
        return [
            line.rstrip()
            for line in block.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    live = _active(workflow)
    # Two publisher invocations, no more: the pair below is the whole routing
    # contract, and a third — pinned, gated on the test- prefix, with no
    # ``repository-url`` — would upload a test tag straight to production
    # while every assertion about the named pair still held.
    assert len([line for line in live if "uses: pypa/gh-action-pypi-publish" in line]) == 2, (
        "release.yml must invoke the publisher exactly twice, once per lane"
    )
    # One step, anywhere in the file, may carry the flag. Locating it by step
    # NAME alone would miss it landing in an unnamed ``- uses:`` step or in a
    # second production upload added later.
    assert len([line for line in live if "skip-existing:" in line]) == 1, (
        "exactly one publish step may skip files the index already has"
    )
    # ``skip_existing`` is the action's deprecated alias: accepted today, but a
    # silent no-op the moment it is dropped.
    assert not [line for line in live if "skip_existing" in line], (
        "use the canonical skip-existing spelling"
    )

    steps = workflow.split("      - name: ")
    pypi = [s for s in steps if s.startswith("Publish to PyPI\n")]
    testpypi = [s for s in steps if s.startswith("Publish to TestPyPI\n")]
    assert len(pypi) == 1 and len(testpypi) == 1, "release.yml lost a named publish step"
    production, dry_run = _active(pypi[0]), _active(testpypi[0])

    # The names are labels; three other things decide where a tag's files
    # actually land, and each can be edited on its own — so pin all three.
    #
    # The ``if:`` routes the tag...
    assert "        if: ${{ startsWith(github.ref_name, 'test-') }}" in dry_run, (
        "the TestPyPI step must be the one gated ON the test- prefix"
    )
    assert "        if: ${{ !startsWith(github.ref_name, 'test-') }}" in production, (
        "the PyPI step must be the one gated on the ABSENCE of the test- prefix"
    )
    # ...``repository-url`` picks the index, and the action defaults to
    # PRODUCTION without it: dropping that one line silently turns the
    # skip-existing step into a production upload that accepts existing files.
    assert "          repository-url: https://test.pypi.org/legacy/" in dry_run, (
        "the skipping lane must name TestPyPI — the publisher defaults to PyPI"
    )
    assert not [line for line in production if "repository-url" in line], (
        "the production step must publish to the default index, not a redirect"
    )
    # ...and both must be the pinned publisher itself. Without this a refactor
    # to a composite or reusable action would carry the inputs somewhere this
    # test cannot see, and pass by looking unchanged.
    action = "        uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086"
    for step, label in ((production, "PyPI"), (dry_run, "TestPyPI")):
        assert any(line.startswith(action) for line in step), (
            f"the {label} step must call the pinned publisher action directly"
        )
    assert not [line for line in production if "skip-existing" in line], (
        "the production upload must fail on an already-published file, not skip it"
    )
    assert "          skip-existing: true" in dry_run, (
        "the TestPyPI dry-run lane must skip existing files so a test-v* tag can be re-pushed"
    )


def test_release_creates_the_github_release_in_a_least_privilege_job() -> None:
    """The Release job exists, is gated, and does not share the publisher's token.

    The Release object was forgotten three times (v0.1.3, v0.2.0, v0.4.0) while
    the tag and the PyPI upload went out fine, so ``gh release list`` kept
    showing an older release as Latest — for ten days after v0.2.0.
    ``release.yml`` now creates it, and these pin the parts whose loss is silent:

    * ``needs: publish`` — without it the Release is created even when the build,
      the audits or the upload failed, announcing a version that is not on PyPI.
    * the permission split — job-level ``permissions`` REPLACE the workflow-level
      block outright, so moving this work into ``publish`` (or copying
      ``id-token`` here) hands the OIDC-bearing job write access to the
      repository. Two jobs, one capability each, is the whole reason this is a
      job and not a step (#609).
    * ``--verify-tag`` — ``gh release create`` INVENTS a tag that does not exist,
      so dropping the flag turns a bad ref into a ghost tag instead of an error.
    * the existence check — a re-run must not overwrite notes a human enriched.

    Comments are dropped before every check: a commented-out ``id-token`` line
    still spells the string, and reading it as live would let the split this
    test exists to protect be dismantled while the test stayed green.
    """
    workflow = _read(".github/workflows/release.yml")

    def _active(block: str) -> str:
        return "\n".join(
            line.rstrip()
            for line in block.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )

    assert "\n  github_release:\n" in workflow, (
        "release.yml must carry the github_release job — the tag alone has "
        "shipped without a Release three times"
    )
    publish_job = _active(workflow.split("\n  publish:\n", 1)[1].split("\n  github_release:", 1)[0])
    release_job = _active(workflow.split("\n  github_release:\n", 1)[1])

    assert "\n    needs: publish" in "\n" + release_job, (
        "the Release must be created only after publish succeeds, or it "
        "announces a version that never reached PyPI"
    )
    assert "if: ${{ !startsWith(github.ref_name, 'test-') }}" in release_job, (
        "test-v* tags are TestPyPI dry runs and must not produce a Release"
    )

    # The split is the security property: each job carries exactly the one
    # capability it needs, and neither carries the other's.
    assert "contents: write" in release_job, (
        "the Release job needs contents: write to create the release"
    )
    assert "id-token" not in release_job, (
        "the Release job must not hold the OIDC token — that is why it is a "
        "separate job from publish"
    )
    assert "id-token: write" in publish_job, (
        "publish still needs the OIDC token for trusted publishing"
    )
    assert "contents: write" not in publish_job, (
        "publish must not gain repository write access; the Release job holds it"
    )

    assert "--verify-tag" in release_job, (
        "gh release create invents a missing tag without --verify-tag, turning "
        "a bad ref into a ghost tag"
    )
    assert "gh release view" in release_job, (
        "the job must skip an existing Release rather than overwrite notes a "
        "human enriched after the fact"
    )


# ---------------------------------------------------------------------------
# 0.6.1 docs refresh: statements the code now contradicted, and surfaces no
# document mentioned. Each check is scoped to the paragraph that makes the
# claim, so the same words elsewhere in the file cannot satisfy it.
# ---------------------------------------------------------------------------


def _paragraph(body: str, marker: str, source: str) -> str:
    """The one blank-line-separated block of ``body`` that contains ``marker``."""
    hits = [block for block in re.split(r"\n\s*\n", body) if marker in block]
    if len(hits) != 1:
        pytest.fail(
            f"{source}: expected exactly one paragraph containing {marker!r}, found {len(hits)}"
        )
    return hits[0]


def _code_span_tokens(text: str) -> set[str]:
    """Whitespace-separated tokens of every inline code span outside fenced blocks.

    Exact tokens, so a documented ``--persist-query-text-typo`` does not count as
    ``--persist-query-text``, and a spelled-out invocation such as
    ``--freeze --holdout-rate R --target N`` covers each of its options.
    """
    prose = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    return set(" ".join(re.findall(r"`([^`\n]+)`", prose)).split())


def _heading_section(body: str, heading: str, source: str) -> str:
    """The text under ``heading`` up to the next heading of the same or higher level."""
    match = re.search(rf"^(#+) {re.escape(heading)}\s*$", body, re.MULTILINE)
    if match is None:
        pytest.fail(f"{source}: heading {heading!r} is gone")
    level = len(match.group(1))
    rest = body[match.end() :]
    end = re.search(rf"^#{{1,{level}}} ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def test_operations_recovery_says_status_and_list_count_every_schema_error() -> None:
    """#1051/#1087: status/list render every error by location and type."""
    ops = _read("docs/guides/operations.md")
    step = _paragraph(ops, "1. `mms config validate`", "docs/guides/operations.md")
    if "just the first" in step:
        pytest.fail(
            "docs/guides/operations.md says status/list name only the first schema error; "
            "src/memtomem_stm/cli/proxy.py renders every error as `loc (type)`"
        )
    for needed in ("every schema error", "location and error type only", "validation error(s)"):
        if needed not in step:
            pytest.fail(f"docs/guides/operations.md recovery step 1 lost {needed!r}")


def test_upgrade_guidance_stops_the_old_daemon_before_the_upgrade() -> None:
    """The daemon fingerprint includes ``PROTOCOL_VERSION``, so once a release
    bumps it, the new build's ``mms daemon stop``/``restart`` cannot address the
    daemon the old build started. Every upgrade entry point therefore has to put
    the stop before the package upgrade; they used to say "upgrade, then restart".
    """
    ops = _heading_section(
        _read("docs/guides/operations.md"), "Upgrading", "docs/guides/operations.md"
    )
    steps = re.findall(r"^\d+\. (.*?)(?=^\d+\. |\n\n(?!   )|\Z)", ops, re.MULTILINE | re.DOTALL)
    quit_at = next((i for i, s in enumerate(steps) if s.startswith("Quit every MCP host")), None)
    stop_at = next(
        (i for i, s in enumerate(steps) if "old build" in s and "`mms daemon stop`" in s), None
    )
    upgrade_at = next((i for i, s in enumerate(steps) if s.startswith("Upgrade every")), None)
    assert None not in (quit_at, stop_at, upgrade_at), (
        f"docs/guides/operations.md Upgrading lost a step: quit={quit_at} "
        f"stop={stop_at} upgrade={upgrade_at}"
    )
    assert quit_at < stop_at < upgrade_at, (
        "docs/guides/operations.md Upgrading must quit hosts, then stop the daemon "
        "with the old build, then upgrade"
    )

    entries = {
        "README.md": ("## Upgrade\n", "\n## "),
        "docs/getting-started.md": ("For an existing installation", "\n## "),
        "docs/guides/vibe-coding-getting-started-ko.md": ("기존 설치를 업그레이드할 때는", "\n## "),
    }
    for path, (start, end) in entries.items():
        body = _read(path)
        begin = body.find(start)
        assert begin != -1, f"{path}: upgrade guidance starting {start!r} is gone"
        stop = body.find(end, begin + len(start))
        guidance = body[begin : stop if stop != -1 else None]
        assert "operations.md#upgrading" in guidance, f"{path}: link the Upgrading runbook"
        assert "mms daemon restart" not in guidance, (
            f"{path}: a post-upgrade `mms daemon restart` cannot reach the old daemon"
        )
        stop_at_text = guidance.find("`mms daemon stop`")
        upgrade_at_text = guidance.find("uv tool upgrade memtomem-stm")
        assert stop_at_text != -1, f"{path}: name `mms daemon stop` in the upgrade guidance"
        assert upgrade_at_text != -1, f"{path}: the upgrade command block is gone"
        assert stop_at_text < upgrade_at_text, (
            f"{path}: put the stop-first instruction above the upgrade command block"
        )


def test_unreadable_config_contracts_are_documented_per_command() -> None:
    """#1095: each command renders an unreadable or non-UTF-8 file its own way.

    ``config validate`` keeps the full local error text; ``doctor``, ``status``
    and ``list`` name only the exception type. One phrase check over the whole
    file could not tell those contracts apart.
    """
    cli = _read("docs/cli.md")
    doctor_row = next(
        (line for line in cli.splitlines() if line.startswith("| `config JSON` |")), ""
    )
    if "`not valid UTF-8`" not in doctor_row or "`cannot read file: <Type>`" not in doctor_row:
        pytest.fail("docs/cli.md doctor `config JSON` row must name both #1095 FAIL forms")
    if "cannot read file: [Errno" in doctor_row or "codec can't decode" in doctor_row:
        pytest.fail("docs/cli.md doctor row shows validator-style detail doctor never prints")
    validate = _paragraph(cli, "- JSON parse errors and non-object roots,", "docs/cli.md")
    for needed in ("`cannot read file: …`", "`not valid UTF-8: …`", "full error text"):
        if needed not in validate:
            pytest.fail(f"docs/cli.md `config validate` list lost {needed!r}")
    ops = _read("docs/guides/operations.md")
    bullet = _paragraph(ops, "**Unreadable or not UTF-8**", "docs/guides/operations.md")
    for needed in (
        "`Failed to read <path>: PermissionError`",
        "`Failed to parse <path>: UnicodeDecodeError`",
        "`cannot read file: PermissionError`",
        "`not valid UTF-8`",
    ):
        if needed not in bullet:
            pytest.fail(f"docs/guides/operations.md unreadable-config bullet lost {needed!r}")


def test_cli_docs_count_both_opt_in_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """``stm_memory_propose`` is the second independently gated opt-in tool."""
    from memtomem_stm import server

    # The documented variable is the gate: off when unset or false, on when true.
    monkeypatch.delenv("MEMTOMEM_STM_FORMATION__ENABLED", raising=False)
    assert not server._should_advertise_formation_tool()
    monkeypatch.setenv("MEMTOMEM_STM_FORMATION__ENABLED", "false")
    assert not server._should_advertise_formation_tool()
    monkeypatch.setenv("MEMTOMEM_STM_FORMATION__ENABLED", "true")
    assert server._should_advertise_formation_tool()
    cli = _read("docs/cli.md")
    section = _heading_section(cli, "MCP Tools (5 default + 2 opt-in + proxied)", "docs/cli.md")
    if (
        "`stm_memory_propose`" not in section
        or "MEMTOMEM_STM_FORMATION__ENABLED=true" not in section
    ):
        pytest.fail("docs/cli.md MCP Tools section must name stm_memory_propose and its gate")


def test_surfacing_names_the_admin_action_not_the_retired_tool() -> None:
    """``stm_surfacing_stats`` is an implementing function, not an MCP tool.

    Only the tuned-min-score paragraph is checked: the MCP tool reference and
    the OTLP span table name the function on purpose.
    """
    surfacing = _read("docs/surfacing.md")
    block = _paragraph(surfacing, "never rewritten to a cap", "docs/surfacing.md")
    if "stm_surfacing_stats" in block or 'stm_admin(action="surfacing_stats")' not in block:
        pytest.fail(
            'docs/surfacing.md must point readers at stm_admin(action="surfacing_stats"); '
            "server.py only registers stm_surfacing_stats behind the stm_admin dispatcher"
        )


def test_hook_reference_lists_every_runtime_flag() -> None:
    """Every spelling of the bare hook's runtime flags, read from Click."""
    import click

    from memtomem_stm.cli import hook_cmd

    spellings = {
        spelling
        for param in hook_cmd.hook_command.params
        if isinstance(param, click.Option) and param.name != "host"
        for spelling in (*param.opts, *param.secondary_opts)
        if spelling.startswith("--")
    }
    assert len(spellings) >= 6, spellings  # positive control: the options were found
    reference = _heading_section(_read("docs/reference/cli-hooks.md"), "`mms hook`", "cli-hooks.md")
    documented = _code_span_tokens(reference)
    missing = sorted(s for s in spellings if s not in documented)
    if missing:
        pytest.fail(f"docs/reference/cli-hooks.md `mms hook` omits runtime flags {missing}")


def test_gateway_reference_lists_every_selection_subcommand() -> None:
    import click

    from memtomem_stm.cli.proxy import cli as mms_cli

    ctx = click.Context(mms_cli)
    group = mms_cli.get_command(ctx, "selection")
    assert isinstance(group, click.Group)
    names = group.list_commands(click.Context(group))
    assert names, "positive control: the selection group has subcommands"
    table = _heading_section(
        _read("docs/reference/cli-gateway.md"), "Diagnostics and control", "cli-gateway.md"
    )
    missing = [name for name in names if f"| `mms selection {name}` |" not in table]
    if missing:
        pytest.fail(
            f"docs/reference/cli-gateway.md diagnostics table omits mms selection {missing}"
        )


def test_cli_docs_name_every_mms_state_file() -> None:
    from memtomem_stm.mms import state

    cli = _read("docs/cli.md")
    for path in (state.import_state_path(), state.write_lock_path()):
        row = f"| `~/.mms/{path.name}` |"
        if row not in cli:
            pytest.fail(
                f"docs/cli.md mms state table lacks {row}; see src/memtomem_stm/mms/state.py"
            )


def test_trial_docs_name_every_extractor_option_and_the_resolve_split() -> None:
    """Options come from the script's AST: ``--freeze`` sits on the line after its call."""
    tree = ast.parse(_read("scripts/stm_trial.py"))
    options = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and str(node.args[0].value).startswith("--")
    }
    assert "--freeze" in options and len(options) >= 10, options  # positive control
    surfacing = _read("docs/surfacing.md")
    extractor = _heading_section(surfacing, "Trial extractor", "docs/surfacing.md")
    spans = _code_span_tokens(extractor)
    missing = sorted(option for option in options if option not in spans)
    if missing:
        pytest.fail(
            f"docs/surfacing.md Trial extractor omits scripts/stm_trial.py options {missing}"
        )

    from memtomem_stm.surfacing import trial

    doc = trial.__doc__ or ""
    resolution = _heading_section(surfacing, "Outcome resolution", "docs/surfacing.md")
    for concept in ("Y1", "Y2", "re-exposure", "delivered"):
        assert concept in doc, f"surfacing/trial.py docstring no longer defines {concept}"
        if concept not in resolution:
            pytest.fail(f"docs/surfacing.md Outcome resolution lost {concept!r}")
    for needed in ("`load_resolve_inputs`", "`memtomem_stm.surfacing.trial.resolve`", "no I/O"):
        if needed not in resolution:
            pytest.fail(f"docs/surfacing.md Outcome resolution lost {needed!r}")


def test_readme_command_map_matches_the_click_group() -> None:
    import click

    from memtomem_stm.cli.proxy import cli as mms_cli

    ctx = click.Context(mms_cli)
    registered = set(mms_cli.list_commands(ctx))
    block = _paragraph(_read("README.md"), "**Command map.**", "README.md")
    documented = set(re.findall(r"`mms ([a-z-]+)`", block))
    if documented != registered:
        pytest.fail(
            "README.md command map is out of sync with the `mms` click group: "
            f"missing {sorted(registered - documented)}, stale {sorted(documented - registered)}"
        )


def test_daemon_docs_state_the_admission_and_pre_auth_budgets() -> None:
    """#1242: the fixed pre-auth connection budget and ``max_pending_requests``
    are documented with their current values and the counters that show them."""
    from memtomem_stm.config import DaemonConfig, STMConfig
    from memtomem_stm.daemon import server as daemon_server

    pre_auth = daemon_server._MAX_PRE_AUTH_CONNECTIONS
    pending = DaemonConfig().max_pending_requests
    counters = daemon_server.DaemonServer(STMConfig())._queue_snapshot()
    assert {"busy_rejections", "pre_auth_evictions"} <= set(counters)

    def flat(body: str) -> str:
        return " ".join(body.split())

    section = flat(
        _heading_section(
            _read("docs/configuration.md"), "Surfacing Daemon", "docs/configuration.md"
        )
    )
    for needed in (
        f"MEMTOMEM_STM_DAEMON__MAX_PENDING_REQUESTS={pending}",
        f"at most {pre_auth} connections",
        "`queue.busy_rejections`",
        "`queue.pre_auth_evictions`",
        "`mms daemon status` counts these as `queue.pre_auth_evictions` "
        "(`pre_auth_evictions=` on the text `queue:` line).",
    ):
        assert needed in section, f"docs/configuration.md Surfacing Daemon lost {needed!r}"

    ops = flat(
        _heading_section(
            _read("docs/guides/operations.md"), "A native hook is quiet", "operations.md"
        )
    )
    assert f"({pending} by default)" in ops
    assert f"more than {pre_auth} were waiting" in ops
    assert (
        "(the text `queue:` line shows both as `busy_rejections=` and `pre_auth_evictions=`)" in ops
    )
    hooks = flat(
        _heading_section(
            _read("docs/guides/native-hooks.md"), "Daemon and fallback", "native-hooks.md"
        )
    )
    assert f"more than {pre_auth} simultaneous connections" in hooks


def test_plugin_servers_section_says_when_mcp_disables_were_not_read() -> None:
    """#1289: the note says when ``/mcp`` disables were not read; docs quote it.

    The header is read from the code, so rewording either side fails here, and
    the JSON limits are pinned to the paragraph that makes the claim.
    """
    from memtomem_stm.cli import proxy

    section = _heading_section(_read("docs/cli.md"), "Claude Code plugin servers", "docs/cli.md")
    paragraph = _paragraph(section, "disabledMcpServers", "docs/cli.md")
    for needed in (
        f'"{proxy._DISABLES_UNREAD_HEADER}"',
        "`doctor` appends the reason to its warning",
        "`init --json` prints no note",
    ):
        if needed not in paragraph:
            pytest.fail(f"docs/cli.md plugin-servers paragraph lost {needed!r}")


def test_plugin_bypass_json_reason_key_is_documented() -> None:
    """#1294: the JSON key and every reason it can hold are named in docs/cli.md.

    The key and the reasons are read from the code, so a renamed key, a new
    reason or a reworded value fails here, in the plugin-servers paragraph and
    in both shape listings that name ``plugin_bypass``.
    """
    from memtomem_stm.cli import proxy

    keys = list(proxy._plugin_bypass_json([]))
    assert keys[0] == "plugin_bypass" and len(keys) == 2
    key = keys[1]
    reasons = list(proxy._DISABLES_UNREAD_CAVEAT)
    docs = _read("docs/cli.md")
    section = _heading_section(docs, "Claude Code plugin servers", "docs/cli.md")
    paragraph = " ".join(_paragraph(section, "disabledMcpServers", "docs/cli.md").split())
    for needed in (
        f"`{key}`",
        *(f'`"{reason}"`' for reason in reasons),
        "`null` means STM recorded no reason, not that the disables were checked",
        f"carry neither `plugin_bypass` nor `{key}`",
    ):
        if needed not in paragraph:
            pytest.fail(f"docs/cli.md plugin-servers paragraph lost {needed!r}")
    shape = f'"{key}": null | ' + " | ".join(f'"{reason}"' for reason in reasons)
    for heading in ("`add`", "`prune`"):
        listing = " ".join(_heading_section(docs, heading, "docs/cli.md").split())
        if shape not in listing:
            pytest.fail(f"docs/cli.md {heading} JSON shape lost {shape!r}")

# Contributing to memtomem-stm

Thank you for your interest in contributing to memtomem-stm!
Everyone taking part is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Your first contribution

1. Pick an issue labelled
   [`good first issue`](https://github.com/memtomem/memtomem-stm/labels/good%20first%20issue).
   Each one names the files to change, what to test, and the test file to run.
   These issues touch at most three files and change no public API.
2. Comment on the issue to claim it. You don't need to be assigned: the
   comment is the claim. If someone has already claimed it, pick another one.
3. Set up with [Development Setup](#development-setup). While you work,
   running only the focused test command the issue names is enough; before
   you open the pull request, run the checks in
   [Pull Request Guidelines](#pull-request-guidelines).
4. Open the pull request. On your first one the CLA bot asks you to sign,
   once per account (see
   [Contributor License Agreement](#contributor-license-agreement-cla)).
   Until you have had a commit or pull request merged into this repository,
   GitHub also holds each CI run on your pull requests until a maintainer
   approves it. That hold is GitHub's rule for first-time contributors, not
   a review verdict.
5. After your first pull request, issues labelled
   [`help wanted`](https://github.com/memtomem/memtomem-stm/labels/help%20wanted)
   are the next step: they are larger or need more context.

## Development Setup

Python 3.12 and 3.13 are supported runtimes. Python 3.14 is experimental;
its Ubuntu CI test lane is advisory, not a required branch-protection check.
It uses `continue-on-error` so its failure does not fail the workflow.
Keep that lane running to detect compatibility regressions. Python 3.13 also
runs on Windows as an advisory lane (`continue-on-error`, not a required check)
until it is promoted (#1338). The package classifiers
list the supported 3.12/3.13 runtimes; experimental 3.14 is intentionally omitted.

```bash
# Clone
git clone https://github.com/memtomem/memtomem-stm.git
cd memtomem-stm

# Install (requires Python 3.12+ and uv)
uv sync

# Run tests (same filter CI uses)
uv run pytest -m "not bench_qa_meta and not bench_qa_llm_judge and not bench_qa_sweep and not bench_qa_drift and not bench_qa_perf"

# Match the Ubuntu 3.12 branch-coverage gate (minimum 90%)
uv run pytest -m "not bench_qa_meta and not bench_qa_llm_judge and not bench_qa_sweep and not bench_qa_drift and not bench_qa_perf" --cov=memtomem_stm --cov-branch --cov-fail-under=90

# Lint and format
uv run ruff check src
uv run ruff format src

# Type check
uv run mypy src
```

The CI jobs that run tests install the committed `uv.lock`, so the required
checks test the locked versions. An install from PyPI resolves the
declared requirements and can get a newer release of a dependency. The
[Newest dependencies advisory](.github/workflows/newest-deps-advisory.yml)
workflow re-resolves the lock to the newest versions the requirements admit,
test tools included, and runs the test filter above on Ubuntu with Python
3.12, daily and on demand. It is not a required check and does not run on
pull requests.

A run's `newest-deps-report` artifact holds what the run produced: the
resolver's output, the upgraded `uv.lock` and the suite's output. That lock
installs releases nobody here has reviewed, and a job that ran them wrote the
artifact, so use it only in a disposable environment that holds no
credentials. There, at the run's commit, copy the lock over the checkout's,
then run `uv sync --frozen --python 3.12` and the first test command above
with `--frozen` after `uv run`; without `--frozen` uv may resolve again. Do
not commit that lock.

## Temporary process probes (macOS / Linux)

A detached process is still its launcher's child. Keep its process handle and
reap it when it exits; do not install a global SIGCHLD handler or reap another
library's children. A timeout that merely backgrounds a command is not cleanup.

For a PTY probe, save this as `pty_probe.py` and run `python3 pty_probe.py`
(or append the command and arguments to inspect). EOF is readable forever on
some systems: break on an empty read as well as PTY EIO, and bound the drain.

<!-- process-probe: pty -->
```python
import errno
import os
import pty
import select
import signal
import sys
import time

command = sys.argv[1:] or [sys.executable, "-c", "print('probe complete')"]
pid, fd = pty.fork()
if pid == 0:
    try:
        os.execvp(command[0], command)
    except OSError:
        os._exit(127)

reaped = False
try:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not select.select([fd], [], [], 0.05)[0]:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError as exc:
            if exc.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
finally:
    # This example supervises a single child; commands that launch descendants
    # need ownership and cleanup of their process group as well.
    os.close(fd)
    reaped = bool(os.waitpid(pid, os.WNOHANG)[0])
    if not reaped:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if os.waitpid(pid, os.WNOHANG)[0]:
                reaped = True
                break
            time.sleep(0.02)
        if not reaped:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
```

For a short CPU load probe, use Bash explicitly (`bash load_probe.sh`). These
workers stop themselves after two seconds even if the launcher is killed.
Record `$!` immediately; shell job numbers such as `%1` are not stable process
identities. Replace the foreground `sleep` with a bounded test command when
needed, and adjust the worker deadline deliberately — the cleanup trap is
installed before the first worker, so it has to survive an empty `pids`.

<!-- process-probe: load -->
```bash
#!/usr/bin/env bash
set -eu
pids=()
cleanup() {
  # ${pids[@]+...} because `set -u` + an empty array is an *error* in bash 3.2
  # (macOS /bin/bash): the EXIT trap would then abort before cleaning anything,
  # which is exactly the run where it is installed but no worker started yet.
  for pid in ${pids[@]+"${pids[@]}"}; do kill -TERM "$pid" 2>/dev/null || true; done
  for pid in ${pids[@]+"${pids[@]}"}; do wait "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for i in 1 2; do
  python3 -c 'import time; end=time.monotonic()+2
while time.monotonic()<end: pass' </dev/null >/dev/null 2>&1 &
  pids+=("$!")
done
printf 'workers: %s\n' "${pids[*]}"
sleep 1
```

After normal completion or interruption, check the recorded PIDs and their
parents with `ps`. Sleeping, parent PID 1, or high memory alone does not prove a
process is unnecessary. A zombie cannot be fixed by signalling its already
exited PID: its parent must reap it, or exit. These examples are preventive
patterns, not automatic cleanup for unrelated sessions.

## Project Structure

- `src/memtomem_stm/` — Core: MCP server, proxy pipeline, compression, surfacing, caching, observability
  - `proxy/` — bundled pipeline `CLEAN → COMPRESS → SURFACE`, privacy scanning, and an optional library-mode INDEX stage for custom embedders
  - `surfacing/` — Memory surfacing engine and relevance gating
  - `observability/` — Langfuse tracing and OTLP span export (proxy metrics live in `proxy/metrics.py`)
  - `cli/` — `mms` / `memtomem-stm-proxy` / `memtomem-stm` CLI (all three entry points resolve to the same Click group, see #260)
  - `daemon/` — Warm surfacing daemon (`mms daemon`): client, discovery, locking, protocol, spawn
  - `mms/` — `mms import` / `mms host` / `mms project` registry state (`~/.mms/`), drift detection, secret classification
  - `utils/` — Circuit breaker and shared helpers
- `tests/` — pytest suite
  - `tests/bench/` — `bench_qa` scenario harness (see "Adding a bench_qa scenario" below)
- `docs/` — User-facing guides, `guides/` task walkthroughs, `reference/` pages and `adr/` decision records; `docs/README.md` indexes them
  - `docs/README.md` — Canonical task-oriented documentation hub
  - `docs/reference/environment-variables.md` — Complete environment inventory; keep it synchronized with `STMConfig`

The LTM core lives in a separate repository: [memtomem/memtomem](https://github.com/memtomem/memtomem). Communication between STM and LTM happens entirely through the MCP protocol — there is no Python-level dependency.

## Pull Request Guidelines

1. Create a feature branch from `main`
2. Keep changes focused — one feature or fix per PR
3. Add tests for new functionality
4. Ensure `uv run ruff check src` and `uv run ruff format --check src` pass
5. Ensure `uv run pytest -m "not bench_qa_meta and not bench_qa_llm_judge and not bench_qa_sweep and not bench_qa_drift and not bench_qa_perf"` passes
6. Ensure `uv run mypy src` passes (required in CI on both Linux and Windows)
7. Write a clear commit message describing the "why"
8. Sign the CLA on your first pull request (see below)

For documentation changes, also run:

```bash
uv run pytest tests/test_docs_sync.py tests/test_docs_links.py
uv run pytest --nbmake notebooks/01_quickstart_proxy_setup.ipynb --nbmake-timeout=180
```

Compare CLI examples with live `mms <command> --help`, and update the released
Core compatibility smoke when a documented capability schema changes. The
root README is rendered on PyPI: keep its repository-document links canonical
and absolute, while pages under `docs/` should use relative links.

We do not accept third-party automated promotional or badge PRs (for example,
vendor security-scan badges); these will be closed.

## Advisory-fork pre-merge checklist

GitHub's temporary private security-advisory forks do not run this repository's
CI. Missing checks are not passing checks: the default test filter above also
excludes the drift and performance suites. Before merging an advisory-fork fix:

1. Check out the exact candidate commit in a private working copy. Keep the fix,
   reproducer and verification output in the private advisory until disclosure;
   do not open a public PR just to obtain CI.
2. Compare the commands below with [the current CI workflow](.github/workflows/ci.yml).
   Use its uv version (currently 0.12.5), run from the repository root, and start
   with `uv sync --frozen --python 3.12`. Run the checks below, then switch with
   `uv sync --frozen --python 3.13` and repeat the `test` row as CI does on Ubuntu.
   Then `uv sync --frozen --python 3.14` and repeat the `test` row for experimental
   compatibility coverage (advisory Ubuntu CI). `--frozen` keeps verification on
   the committed lockfile.

   | CI job | Local command(s) |
   | --- | --- |
   | `lint` | `uv run --frozen ruff check src` and `uv run --frozen ruff format --check src` |
   | `typecheck` | `uv run --frozen mypy src` |
   | `test` | `uv run --frozen pytest -m "not bench_qa_meta and not bench_qa_llm_judge and not bench_qa_sweep and not bench_qa_drift and not bench_qa_perf" --tb=short -q` |
   | `test` — Ubuntu, Python 3.12 coverage | Same test command with `--cov=memtomem_stm --cov-branch --cov-fail-under=90` |
   | `notebooks` | `uv run --frozen pytest --nbmake notebooks/01_quickstart_proxy_setup.ipynb --nbmake-timeout=180 --tb=short -q` |
   | `audit` | `scripts/audit-dependencies.sh runtime` |
   | `audit_extras` | `scripts/audit-dependencies.sh extras` |
   | `audit_dev` (advisory) | `scripts/audit-dependencies.sh dev` |
   | `bench_qa` | `BENCH_QA_REPORT_DIR=bench-qa-report uv run --frozen pytest -m "bench_qa and not bench_qa_sweep" --tb=short -q` |
   | `bench_qa_drift` (advisory) | `BENCH_QA_REPORT_DIR=bench-qa-drift-report uv run --frozen pytest -m bench_qa_drift --tb=short -q` |
   | `bench_qa_perf` (advisory) | `BENCH_QA_REPORT_DIR=bench-qa-perf-report uv run --frozen pytest -m bench_qa_perf --tb=short -q` |

   The report-directory assignments use POSIX shell syntax. In PowerShell, set
   `$env:BENCH_QA_REPORT_DIR` before the corresponding command. The
   `bench_qa_pr_comment` job only publishes the bench summary; it has no extra
   test command. Retain `summary.md` and the reports privately instead of
   posting that comment publicly.
3. Inspect any drift failure. For an intended output change, follow
   [the cross-version drift gate](#the-cross-version-drift-gate): regenerate the
   baseline, review every moved field and include the baseline with the fix.
   Re-run affected checks after any edit. The advisory status of `audit_dev`,
   `bench_qa_drift` and `bench_qa_perf` is unchanged; record and explain failures
   rather than treating them as passes.
4. Record the candidate SHA, OS, Python and uv versions, commands, exit codes,
   report locations, and any failures or `NOT RUN` checks in the private
   advisory. A macOS run does not verify Ubuntu or Windows. In particular,
   **Windows is unverified until the post-merge CI matrix runs**, unless that
   exact candidate was separately tested on Windows before merging. The Windows
   matrix covers `lint`, `typecheck` and `test` on Python 3.12; retain separate
   results for each platform and Python version.
5. After merging, inspect the main-branch CI run, including advisory jobs and
   the Windows matrix. Record its commit and results; resolve failures before
   cutting the release. A successful local run is pre-merge evidence, not a
   substitute for that post-merge verification.

## Changelog and upgrade notes

Every user-visible change gets a `CHANGELOG.md` bullet under `## [Unreleased]`,
citing the merged PR (`(#N)` — add it once the PR number exists) and, where
one drove the work, the issue. If the change alters observable behavior — a
default flip, an output-format change, new exit codes, a removed surface —
the bullet must carry an inline `**Behavior change**:` clause stating exactly
what a user sees differently (write `**Behavior change**: none external` when
a fix looks behavioral but isn't).

The release's `### Upgrade notes` block is the scannable aggregate of those
clauses: when cutting a release, any release block containing a real
`**Behavior change**:` clause opens with `### Upgrade notes` (first
subsection under the release heading) summarizing each one in 1–3 lines with
its PR reference and, where applicable, the escape hatch that restores the
old behavior. Releases without behavior changes omit the block. The detailed
bullets stay where they are — the block points, it doesn't replace.

The user-facing side of this contract (what compatibility a 0.x release
promises, how deprecations are staged) lives in the README's
[Compatibility & deprecation policy](README.md#compatibility--deprecation-policy).

## Changing what the response cache stores

The response-cache key covers the *settings* that shape a stored reply
(`compression_fingerprint` in `src/memtomem_stm/proxy/manager.py`), not what
the code does with them, and a cache hit is served before cleaning runs. So a
change that, with the settings unchanged, alters what a hit would return —
the stored text, its envelope (`structuredContent`, `_meta`, text-block
metadata, pre-compression size), or whether a reply may be stored at all —
must bump `_KEY_SCHEMA_VERSION` in `src/memtomem_stm/proxy/cache.py`.
Otherwise a row the previous release wrote can still be served for as long as
it stays in the cache, and a row with no TTL has no time-based expiry. The
bump empties the response cache once, on its first successful open after the
upgrade; add a `v<N>:` line saying why, update the tests that pin the version,
and say so in the CHANGELOG bullet's
`**Behavior change**:` clause. The full rule, including what needs no bump
(surfacing, continuation frames), is the comment above the constant.

## Adding a bench_qa scenario

`bench_qa` is an end-to-end pytest sub-suite that drives the proxy
pipeline through fixture scenarios and asserts compression +
answerability gates. The full harness reference lives in the private
`memtomem/memtomem-docs` repo (`memtomem-stm/testing/bench_qa.md`); the
short version follows. When adding a new scenario:

1. Create `tests/bench/fixtures/s{NN}.json` following
   `tests/bench/bench_qa/schema.py` (`FIXTURE_SCHEMA_VERSION = 1`).
   Required: `schema_version`, `scenario_id`, `payload`,
   `expected_compressor`.
2. Register the scenario:
   - Normal path → append to `NORMAL_PATH_SCENARIOS` in
     `tests/bench/test_bench_qa_scenarios.py`.
   - Fallback ladder (`force_tier` set) → add a test function in
     `tests/bench/test_bench_qa_fallback.py` mirroring the s01/s06/s08
     pattern (stub higher tiers to raise).
3. If the scenario is eligible for the advisory LLM judge, append its
   ID to `LLM_JUDGE_SCENARIOS` in
   `tests/bench/test_bench_qa_llm_judge.py`. `force_tier` scenarios
   are currently excluded — the judge was calibrated on happy paths.
4. Update `tests/bench/test_bench_qa_meta.py` so the harness self-test
   proves `bench_qa` actually catches the regression the new scenario
   is meant to guard against. A green scenario that does not fail on
   a seeded regression is a silent no-op.
5. Run both `uv run pytest -m bench_qa` and `-m bench_qa_meta`; they
   must stay green. If you changed anything the LLM judge touches,
   also run `OPENAI_API_KEY=… uv run pytest -m bench_qa_llm_judge`
   (or `ANTHROPIC_API_KEY=…` — either provider key enables the judge)
   and sanity-check the correlation log.
6. Add the scenario id to `SUITE_SCENARIOS` in
   `tests/bench/bench_qa/replay.py` (the shared roster behind both the
   determinism and drift gates), then regenerate the drift baseline (see
   below) — adding a scenario changes the merged `report.json`.

## The cross-version drift gate

`bench_qa_drift` (advisory) pins the whole canonical `report.json` to the
committed `tests/bench/fixtures/drift_baseline.json`. The per-PR `bench_qa`
gate only enforces *absolute* per-scenario floors; the drift gate catches a
metric sliding the wrong way across PRs while still above its floor, by
forcing every report change through a reviewed baseline diff.

When `uv run pytest -m bench_qa_drift` (or the advisory CI job) reds and the
change is **intended** — a compressor/surfacing change, a new scenario, a
re-baselined floor — regenerate and commit the baseline in the same PR:

```bash
uv run python tests/bench/bench_qa/regen_drift_baseline.py
```

The script prints a directional REGRESSION / IMPROVEMENT / NEUTRAL summary of
what moved; read it, confirm the direction is intended, then commit
`drift_baseline.json` with a `## Baseline change` callout in the PR body
explaining each moved field. Never hand-edit the baseline — byte-stability is
the gate's contract and the regen script is its only writer. When the baseline
moved because pipeline code changed, check
[Changing what the response cache stores](#changing-what-the-response-cache-stores)
for whether the change also needs a key-schema bump.

## The navigation sweep

`tests/bench/test_bench_nav.py` measures, under structured delivery, whether a
reader reaches an evidence span within a call and character budget more often
by reading progressive chunks in order or by picking sections from a selective
or hybrid TOC; when both reach it, which got there first is reported beside the
verdict. Its corpus is a
snapshot of this repository's own docs (`tests/bench/fixtures/nav/`, written
by `uv run python -m tests.bench.fixtures._generators.nav`). The harness tests
run in the default suite; the sweep itself is manual and writes
`sweep_nav.json`:

```bash
BENCH_QA_REPORT_DIR=bench-qa-report uv run pytest -m bench_qa_sweep tests/bench/test_bench_nav.py
```

## Contributor License Agreement (CLA)

Before we can merge your first pull request, you need to sign the
[Contributor License Agreement](CLA.md). The CLA Assistant bot will
automatically comment on your PR with instructions — you sign by replying
with:

> I have read the CLA Document and I hereby sign the CLA

You only need to sign once per GitHub account. Your signature is stored in
`signatures/v1/cla.json` in this repository.

The CLA is adapted from the Apache Software Foundation Individual
Contributor License Agreement with one additional section covering future
licensing rights. This preserves DAPADA Inc.'s ability to adopt different
license terms for the Work in the future (for example, a dual-licensing
arrangement) without needing to re-collect consent from every contributor.
The CLA does not change the current license of the Work, which remains
Apache License 2.0.

For questions about the CLA, contact contact@dapada.co.kr.

## Reporting Issues

Open an issue at https://github.com/memtomem/memtomem-stm/issues. The bug
report form asks for:
- Steps to reproduce
- Expected vs actual behavior
- Environment (OS, Python version, memtomem-stm version, upstream MCP server versions)
- Relevant config (`stm_proxy.json` or `mms list --json` output, with secrets redacted)

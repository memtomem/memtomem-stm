"""``mms host`` Click subgroup — W2 host-sync surfaces (RFC §7.3).

PR3 landed the read-only inspection command; PR4 promoted
``removed_at_host`` from a footer-only count into a main-table row:

* ``mms host status`` — classify every registry entry into one of four
  drift buckets relative to the W2 sidecar baseline, and surface the
  result either as a human table or ``--json``.

The bucket vocabulary is the contract that ``mms host scan``,
``mms host sync``, and ``mms host sync --force`` build on. PR3 froze the four
state names; PR4 changed *where* ``removed_at_host`` renders without
renaming anything. JSON shape and footer text are backwards-compat
anchors and stayed frozen across PR4.

The four buckets:

* ``unchanged`` — host scan finds the entry and its canonical hash
  matches the sidecar baseline.
* ``changed`` — host scan finds the entry but the canonical hash
  differs (host config was edited externally since last
  ``mms import --apply``).

  Both compare under the baseline's own hash version: an unkeyed version 1
  baseline is still compared, so upgrading does not turn every entry into
  ``no_baseline``. See :mod:`memtomem_stm.mms.drift`.
* ``removed_at_host`` — registry has the entry, sidecar has the
  baseline, but no host scanner finds it. PR3 surfaced this as a
  footer count + neutral note only; PR4 added a main-table row while
  keeping the footer count as a backwards-compat anchor for downstream
  tooling that grepped PR3's output.
* ``no_baseline`` — sidecar lacks a row for this entry, OR the row is one
  :func:`memtomem_stm.mms.drift.comparable` rejects. Either way the
  comparison can't be made and the user needs to re-stamp. This catches
  real paths that PR2's backfill alone doesn't cover:

  1. Manual sidecar edits (RFC §3 says the user can hand-edit any of
     these files; the sidecar isn't exempt).
  2. Pre-PR2 installs that upgrade to the wired mms but call
     ``mms host status`` before any ``mms import --apply``.
  3. A row of a hash version this mms does not know.
  4. A keyed row whose key file is gone or was replaced — comparing it
     under another key would always read as ``changed``, which is worse
     than asking for a re-stamp.

  A baseline whose source the scan skipped, or an entry bound to a host
  entry that cannot be hashed, is ``not_inspected`` instead, whatever its
  version.

A fifth state, ``not_inspected`` (#1271), covers every entry whose baseline
source is one the scan skipped — STM could not tell which host config or
project entry is in use, or the file was unreadable — so the scan says
nothing about the entry's own host. It is checked before every other state:
a baseline that cannot be compared, or a same-name entry at another host,
does not decide the row (#1403). It also covers an entry the scan binds to a
host entry holding a value that is not valid UTF-8, which cannot be hashed
(reason ``unencodable_entry``, #1349). Rows carry a ``reason``; sync never
removes, backfills or re-stamps them (a version 1 baseline is still re-keyed
from its stored digest).

When candidates with the same name appear in multiple host configs,
the comparison candidate is chosen by ``baseline.source_label`` match
first, falling back to first-seen across :data:`ALL_HOSTS`. This keeps
``unchanged``/``changed`` stable when the user later mirrors an entry
into a second host — the import-time host stays the comparison axis.
The fallback is never compared against a skipped baseline source; it only
supplies that row's ``current_hash``.

PR6 added ``mms host sync`` as the write-back counterpart to status's
read-only inspection. Sync's JSON shape (``mode``/``aborted``/``plan``
/``summary``) is its own contract independent of status's summary
shape (5 keys since ``not_inspected``) — bucket vocabulary is shared, but
the surface that emits it is not.
"""

from __future__ import annotations

import json as _json
import sys
from collections.abc import Collection
from pathlib import Path

import click

from memtomem_stm.utils.json_out import dumps_for_stdout as _stdout_json
from memtomem_stm.cli._display import _disp
from memtomem_stm.cli._mms_errors import surface_mms_state_errors
from memtomem_stm.cli._write_lock import with_write_lock
from memtomem_stm.cli.mms_import import _classify_against_registry, _format_env_summary
from memtomem_stm.mms import drift, state
from memtomem_stm.mms.import_hosts import (
    ALL_HOSTS,
    ImportCandidate,
    SOURCE_GAP_REASONS,
    discover_with_gaps,
    partition_encodable,
    project_local_gate_message,
    refusal_note,
)

# ---------------------------------------------------------------------------
# Pinned UX strings — kept as module constants so tests assert against the
# *symbol* and any rewording is a single-place edit. Mirrors the convention
# in ``mms_project.py`` (``_REGISTRY_EMPTY_MSG``).
# ---------------------------------------------------------------------------

_NO_REGISTRY_MSG = "No registered MCP entries. Run `mms import --apply` to import host configs.\n"

_FOOTER_REMOVED_AT_HOST_TEMPLATE = "{n} entr{ies_or_y} in registry not present in any host scan"

# Names ``mms host sync --apply``, not ``mms import --apply``: import stamps
# only an entry that has no sidecar row, so it leaves a row that exists but
# cannot be compared (unknown hash version, lost drift-hash key) as it is.
# Sync's BACKFILL stamps both, for any entry a host scan still finds.
_FOOTER_NO_BASELINE_TEMPLATE = (
    "{n} entr{ies_or_y} missing baseline hash — run `mms host sync --apply` to stamp"
)

# `mms host scan --from` choices. Derived from canonical ``ALL_HOSTS`` plus
# the "all" sentinel that ``import_hosts.discover()`` recognizes natively
# — when a 5th host is added to ``ALL_HOSTS``, scan picks it up automatically
# without a literal-list drift. ``case_sensitive=False`` matches ``mms
# import --from``'s contract so users get symmetric UX (``mms host scan
# --from CLAUDE-CODE`` works the same as ``mms import --from CLAUDE-CODE``).
_SCAN_HOST_CHOICES = click.Choice([*ALL_HOSTS, "all"], case_sensitive=False)

# ---------------------------------------------------------------------------
# sync UX strings — pinned templates so tests assert against the *symbol*.
# ---------------------------------------------------------------------------

_SYNC_NO_OP_MSG = "Already synchronized. No changes."

# ``{command}`` comes from ``_sync_apply_command(force=True, ...)``: ``--force``
# alone only previews, so the pointer must carry ``--apply`` too.
_SYNC_CHANGED_FOOTER_TEMPLATE = (
    "{n} entr{ies_or_y} differ in shape at host. Use `{command}` to adopt the host shape."
)

_SYNC_PLAN_CLOSING_TEMPLATE = "Run `{command}` to execute."

# The plan's closing line when that ``--apply`` run would write nothing (#1402).
# Not ``_SYNC_NO_OP_MSG``: with an in-place changed entry and no ``--force``,
# "Already synchronized" would contradict the "differ in shape at host" footer
# printed above it. It names the command so the claim is about that run only.
_SYNC_PLAN_NOTHING_TEMPLATE = "Nothing for `{command}` to do."

# Cross-host drift footer (Lock-down 6). Used in two contexts:
#   - Sub-line under ``_SYNC_CHANGED_FOOTER_TEMPLATE`` when ``--force``
#     is *not* set and some changed entries are cross-host (so users
#     know ``--force`` won't help these).
#   - Standalone footer when ``--force`` *is* set and only cross-host
#     entries remain in ``skipped_changed`` (the eligible subset got
#     re-stamped, so the original "use --force" footer would be wrong).
# ``--force`` deliberately skips cross-host entries because adopting a
# Pass-2 fallback candidate would silently relocate the entry's
# host-of-record — exactly the failure the W2 PR6 "no silent reshape"
# contract guards.
_SYNC_CROSS_HOST_FOOTER_TEMPLATE = (
    "{n} entr{ies_or_y} shape-relocated to a different host than baseline source — "
    "`--force` will not adopt these (manual review via `mms host status`)."
)

_SYNC_ORPHAN_NO_BASELINE_FOOTER_TEMPLATE = (
    "{n} entr{ies_or_y} in registry without baseline and not at any host scan."
)

_SYNC_REMOVE_PROMPT_HEADER_TEMPLATE = (
    "The following {n} entr{ies_or_y} will be removed from registry:"
)

_SYNC_RESTAMP_PROMPT_HEADER_TEMPLATE = (
    "The following {n} entr{ies_or_y} will be re-stamped (registry shape updated to current host):"
)

_SYNC_REMOVE_PROMPT_TAIL_TEMPLATE = (
    "Also: {added} added, {backfilled} backfilled, "
    "{cleanup} stale sidecar entr{cleanup_ies_or_y} cleaned."
)

_SYNC_NON_TTY_ABORT_TEMPLATE = (
    "Refusing to apply {n} registry mutation{s_suffix} non-interactively. Pass --yes to confirm."
)

_SYNC_DECLINE_MSG = "Aborted. No changes."

# Hint inserted under the ADD bucket (text mode) when any new candidate
# carries secret env. ``mms host sync`` deliberately does not offer
# ``--show-imported`` itself — escape hatch is ``mms import --plan
# --show-imported``. Surface it visibly so users don't grep the docs.
_SYNC_SHOW_IMPORTED_HINT = (
    "    (Use `mms import --plan --show-imported` to inspect ADD env values before --apply.)"
)


def _ies_or_y(n: int) -> str:
    return "y" if n == 1 else "ies"


def _s_suffix(n: int) -> str:
    """Plural helper for words like ``mutation`` (no -y/-ies vowel shift)."""
    return "" if n == 1 else "s"


def _is_interactive() -> bool:
    """TTY check for ``sync --apply`` confirmation gating.

    Wrapped as a module-level function so tests can flip the value
    cleanly via ``monkeypatch.setattr(mms_host, "_is_interactive",
    ...)``. ``CliRunner`` replaces ``sys.stdin`` with a non-TTY
    stream, so calling ``sys.stdin.isatty()`` directly inside tests
    would always read False — which would block the TTY-confirm test
    paths.
    """
    return sys.stdin.isatty()


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------


@click.group(name="host")
def host_group() -> None:
    """Host-config inspection and sync."""


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


# The reasons a ``not_inspected`` row can carry: a skipped source (shared with
# ``scan`` and ``mms import``), or an entry of a read source that could not be
# hashed (#1349), which only status and sync rows carry.
_NOT_INSPECTED_REASONS: dict[str, str] = {
    **SOURCE_GAP_REASONS,
    "unencodable_entry": "the host entry has a value that is not valid UTF-8 (value withheld)",
}


def _report_refused(candidates: list[ImportCandidate]) -> frozenset[int]:
    """Note each candidate that cannot be hashed on stderr; return their ``id()``.

    The candidates stay in the scan, so binding by name is unchanged: see
    ``refused`` in :func:`_classify`.
    """
    _clean, refused = partition_encodable(candidates)
    for cand, bad_field in refused:
        click.echo(refusal_note(cand, bad_field), err=True)
    return frozenset(id(cand) for cand, _field in refused)


def _without_refused(
    candidates: list[ImportCandidate],
    refused: Collection[int],
    new: list[ImportCandidate],
    conflicts: list[tuple[ImportCandidate, str]],
) -> tuple[list[ImportCandidate], list[tuple[ImportCandidate, str]]]:
    """``_classify_against_registry``'s buckets with refused candidates taken out.

    Classified on the whole scan, so first-import-wins still picks the winner
    of each name: a refused winner is skipped, and a later definition does not
    take its place. A refused candidate leaves every bucket, because a bucket
    is printed and its name or value could be in it; its stderr note is its
    report. A later definition whose winner was refused keeps its conflict,
    with a reason that says so instead of "already imported".
    """
    first: dict[str, ImportCandidate] = {}
    for cand in candidates:
        first.setdefault(cand.name, cand)
    kept_conflicts: list[tuple[ImportCandidate, str]] = []
    for cand, reason in conflicts:
        if id(cand) in refused:
            continue
        winner = first[cand.name]
        if winner is not cand and id(winner) in refused:
            reason = (
                f"an earlier definition from {winner.source_label} was refused (not valid UTF-8)"
            )
        kept_conflicts.append((cand, reason))
    return [cand for cand in new if id(cand) not in refused], kept_conflicts


def _select_candidate_by_name(
    candidates: list[ImportCandidate],
    import_state: state.ImportState,
) -> dict[str, ImportCandidate]:
    """Return a name → candidate map with source_label-preferred matching.

    Pass 1: for every sidecar entry, look for a candidate with the same
    name *and* matching ``source_label``. This is the import-time host;
    keeping it as the comparison axis avoids drift flicker when the
    same entry name later appears in a second host.

    Pass 2: any name not yet bound falls back to first-seen across
    :data:`ALL_HOSTS` (the discover() iteration order). This covers
    entries the user moved to a different host, plus entries whose
    sidecar has no row yet (those will land in ``no_baseline`` anyway,
    but the candidate is still useful for the JSON ``current_hash``).
    """
    by_name: dict[str, ImportCandidate] = {}
    for name, baseline in import_state.entries.items():
        for cand in candidates:
            if cand.name == name and cand.source_label == baseline.source_label:
                by_name[name] = cand
                break
    for cand in candidates:
        by_name.setdefault(cand.name, cand)
    return by_name


def _classify(
    registry: state.RegistryConfig,
    import_state: state.ImportState,
    candidates: list[ImportCandidate],
    gaps: dict[str, str] | None = None,
    *,
    key: bytes | None = None,
    refused: Collection[int] = (),
) -> list[dict]:
    """Bucket every registry entry into one of five states.

    Returns a list of dicts (one per registry entry) with keys
    ``name``, ``state``, ``source_label``, ``baseline_hash``,
    ``current_hash``, ``last_imported``. Order matches
    ``registry.servers`` insertion order (registry.toml file order).

    ``gaps`` maps source labels the scan could not inspect to a reason
    (:func:`~memtomem_stm.mms.import_hosts.discover_with_gaps`). A baselined
    entry whose baseline source is one of them is ``not_inspected`` — with a
    ``reason`` key — whatever else the scan found: not ``removed_at_host``,
    since its host config was skipped rather than read without it (#1271),
    and not ``no_baseline``, ``unchanged`` or ``changed`` on the strength of
    another hash version or of a same-name entry at another host (#1403).

    ``key`` is the drift-hash key, ``None`` when no key file exists. Both
    hash fields are keyed or ``None``: without a key ``current_hash`` is
    ``None`` on every row and so is the ``baseline_hash`` of a version 1
    row, while a keyed row still shows its stored hash
    (:func:`~memtomem_stm.mms.drift.reportable_baseline`). ``state`` does
    not depend on the key for a version 1 baseline.

    ``candidates`` is the whole scan, refused entries included, so the binding
    is the one the scan gives (#1403's source preference, then discovery
    order). ``refused`` holds the ``id()`` of each candidate
    :func:`~memtomem_stm.mms.import_hosts.partition_encodable` refused: one
    that cannot be hashed (#1349). A row bound to one is ``not_inspected``
    with reason ``unencodable_entry`` whatever its baseline: read without
    it, the entry would be removed at its host, or stamped from a host that
    did not win the scan.
    """
    gaps = gaps or {}
    cand_by_name = _select_candidate_by_name(candidates, import_state)
    rows: list[dict] = []
    for name in registry.servers:
        baseline = import_state.entries.get(name)
        cand = cand_by_name.get(name)
        # ``current_hash`` is uniformly the host's view: the canonical
        # hash of the matched candidate, or ``None`` if no host scanner
        # finds the entry. This keeps the field's meaning the same
        # across every bucket — downstream tooling that recomputes
        # against the host config gets the same value back regardless
        # of whether the row is unchanged / changed / removed / has no
        # baseline.
        unusable = cand is not None and id(cand) in refused
        current_hash = (
            drift.compute_drift_hash(cand.server, key)
            if cand is not None and not unusable and key is not None
            else None
        )
        baseline_hash = drift.reportable_baseline(baseline, key) if baseline else None

        # Checked first: while the baseline's own source is skipped, neither a
        # same-name entry at another host nor a baseline of another hash
        # version may decide the row — sync would re-stamp or compare it
        # against a host that is not its own (#1403).
        if baseline is not None and baseline.source_label in gaps:
            rows.append(
                {
                    "name": name,
                    "state": "not_inspected",
                    "source_label": baseline.source_label,
                    "baseline_hash": baseline_hash,
                    "current_hash": current_hash,
                    "last_imported": baseline.last_imported,
                    "reason": gaps[baseline.source_label],
                }
            )
            continue
        if unusable:
            assert cand is not None
            rows.append(
                {
                    "name": name,
                    "state": "not_inspected",
                    "source_label": baseline.source_label if baseline else cand.source_label,
                    "baseline_hash": baseline_hash,
                    "current_hash": None,
                    "last_imported": baseline.last_imported if baseline else None,
                    "reason": "unencodable_entry",
                }
            )
            continue
        if baseline is None or not drift.comparable(baseline, key):
            # ``no_baseline`` covers both the missing-row case and the
            # row-that-cannot-be-compared case (unknown hash version, or
            # a keyed row without its key) — they both mean "the
            # comparison can't be trusted; re-stamp". Surfacing them as one
            # bucket keeps the user-facing fix the same single command.
            rows.append(
                {
                    "name": name,
                    "state": "no_baseline",
                    "source_label": baseline.source_label if baseline else None,
                    "baseline_hash": baseline_hash,
                    "current_hash": current_hash,
                    "last_imported": baseline.last_imported if baseline else None,
                }
            )
            continue
        if cand is None:
            rows.append(
                {
                    "name": name,
                    "state": "removed_at_host",
                    "source_label": baseline.source_label,
                    "baseline_hash": baseline_hash,
                    "current_hash": None,
                    "last_imported": baseline.last_imported,
                }
            )
            continue
        rows.append(
            {
                "name": name,
                "state": "unchanged" if drift.matches(baseline, cand.server, key) else "changed",
                "source_label": baseline.source_label,
                "baseline_hash": baseline_hash,
                "current_hash": current_hash,
                "last_imported": baseline.last_imported,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------


def _render_text(rows: list[dict]) -> None:
    """Default human-readable renderer.

    Main table shows ``unchanged`` + ``changed`` + ``removed_at_host``
    rows — the three states that carry a baseline source attribution
    and benefit from name-level visibility. ``no_baseline`` stays
    footer-only: the only meaningful response is ``mms host sync --apply``
    to re-stamp, and the footer's hint conveys that more directly than
    a table row would. (The version-mismatch sub-case does carry a real
    ``source_label`` and ``baseline_hash``; the missing-sidecar
    sub-case doesn't — but the user-facing action is the same either
    way.)

    ``removed_at_host`` rows render with ``current_hash=None`` (no
    host candidate to canonicalize) but the table only shows NAME +
    STATE + SOURCE, all of which come from the preserved baseline. The
    footer count + neutral note still appear after the summary line as
    a backwards-compat anchor for downstream tooling that grepped
    PR3's output — duplication with the table row is intentional.

    Rows render in ``registry.servers`` insertion order (registry.toml
    file order). Stable order > clever sort; if a user reports they
    missed a single ``removed_at_host`` buried among many ``unchanged``
    rows, swap in a state-priority sort here.

    Column widths follow ``mms project list`` (mms_project.py:285):
    plain f-strings, no rich. Alignment is best-effort — names longer
    than the NAME column overflow rather than truncate. Not a contract;
    swap in textual/rich/whatever when MCP names regularly exceed 20
    chars in practice. STATE is widened to 16 chars so
    ``removed_at_host`` (15) fits with one char of padding past the
    longest state name.
    """
    main_rows = [
        r
        for r in rows
        if r["state"] in ("unchanged", "changed", "removed_at_host", "not_inspected")
    ]
    n_unchanged = sum(1 for r in main_rows if r["state"] == "unchanged")
    n_changed = sum(1 for r in main_rows if r["state"] == "changed")
    n_removed = sum(1 for r in rows if r["state"] == "removed_at_host")
    n_no_baseline = sum(1 for r in rows if r["state"] == "no_baseline")

    if main_rows:
        click.echo(f" {'NAME':<20} {'STATE':<16} SOURCE")
        for row in main_rows:
            source = row["source_label"] or ""
            # Pad the displayed form: escaping lengthens the value, so
            # measuring the stored one raggeds every column after it (#755).
            click.echo(f" {_disp(row['name']):<20} {row['state']:<16} {_disp(source)}")
        click.echo("")
    click.echo(f" {n_unchanged} unchanged, {n_changed} changed at host")
    if n_removed:
        click.echo(
            " "
            + _FOOTER_REMOVED_AT_HOST_TEMPLATE.format(n=n_removed, ies_or_y=_ies_or_y(n_removed))
        )
    if n_no_baseline:
        click.echo(
            " "
            + _FOOTER_NO_BASELINE_TEMPLATE.format(
                n=n_no_baseline, ies_or_y=_ies_or_y(n_no_baseline)
            )
        )
    _render_not_inspected_footer(rows)


def _render_not_inspected_footer(rows: list[dict], indent: str = " ") -> None:
    """One line per skip reason: those entries were kept, and why (#1271)."""
    by_reason: dict[str, int] = {}
    for row in rows:
        if row["state"] == "not_inspected":
            by_reason[row["reason"]] = by_reason.get(row["reason"], 0) + 1
    for reason, n in by_reason.items():
        click.echo(
            f"{indent}{n} entr{_ies_or_y(n)} not inspected (kept): {_NOT_INSPECTED_REASONS[reason]}"
        )


def _render_json(rows: list[dict]) -> None:
    """JSON renderer. Includes every state; summary always carries 5 keys."""
    summary = {
        "unchanged": sum(1 for r in rows if r["state"] == "unchanged"),
        "changed": sum(1 for r in rows if r["state"] == "changed"),
        "removed_at_host": sum(1 for r in rows if r["state"] == "removed_at_host"),
        "no_baseline": sum(1 for r in rows if r["state"] == "no_baseline"),
        "not_inspected": sum(1 for r in rows if r["state"] == "not_inspected"),
    }
    payload = {"entries": rows, "summary": summary}
    click.echo(_stdout_json(payload, indent=2))


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@host_group.command("status")
@click.option("--json", "json_output", is_flag=True, help="Machine-readable output.")
@surface_mms_state_errors
def status_cmd(json_output: bool) -> None:
    """Show drift state of every registry entry vs sidecar baseline.

    \b
    States (the first that applies wins):
      - ``not_inspected``: the host config the baseline came from could not
        be inspected, or the matching host entry's name, ``command``,
        ``args`` or ``env`` is not valid UTF-8 (``unencodable_entry``).
        The row carries a ``reason``.
      - ``no_baseline``: the sidecar has no row for the entry, or one that
        cannot be compared (unknown hash version, lost key).
      - ``removed_at_host``: a comparable baseline, but the scan found no
        matching host entry.
      - ``unchanged``: the host entry's hash matches the baseline.
      - ``changed``: the host entry's hash differs from the baseline.

    Does not write registry or sidecar state. Optional host CLI listings
    depend on cwd and may contact remote endpoints. Set MMS_NO_HOST_PROBE=1
    to skip those listings.
    Exit code is 0 — drift is a normal observation, not a CI failure
    signal — unless the ``~/.mms`` state files cannot be read (exit 1).
    """
    from memtomem_stm.cli.host_bypass import report_host_bypass

    registry = state.load_registry()
    import_state = state.load_import_state()
    report_host_bypass(Path.cwd().resolve())

    if not registry.servers:
        if json_output:
            click.echo(
                _json.dumps(
                    {
                        "entries": [],
                        "summary": {
                            "unchanged": 0,
                            "changed": 0,
                            "removed_at_host": 0,
                            "no_baseline": 0,
                            "not_inspected": 0,
                        },
                    },
                    indent=2,
                )
            )
            return
        click.echo(_NO_REGISTRY_MSG, nl=False)
        return

    candidates, gaps = discover_with_gaps("all", Path.cwd().resolve())
    refused = _report_refused(candidates)
    rows = _classify(
        registry, import_state, candidates, gaps, key=drift.load_drift_key(), refused=refused
    )
    if json_output:
        _render_json(rows)
    else:
        _render_text(rows)


# ---------------------------------------------------------------------------
# scan — host-side discovery surface (W2 PR5)
# ---------------------------------------------------------------------------


def _scan_rows(
    candidates: list[ImportCandidate],
    registry: state.RegistryConfig,
) -> list[dict]:
    """Project each ImportCandidate into a scan row.

    No deduplication: same name across hosts emits multiple rows — the
    full host-side inventory is the value scan provides. ``in_registry``
    is a name match only (``cand.name in registry.servers``); shape
    comparison is delegated to ``mms host status``.
    """
    return [
        {
            "name": c.name,
            "host": c.source_label,
            "in_registry": c.name in registry.servers,
        }
        for c in candidates
    ]


def _render_scan_text(rows: list[dict], from_host: str, gaps: dict[str, str]) -> None:
    """Default human-readable scan renderer.

    Empty case: a scoped header — ``across host configs`` when no
    filter is in play, ``in <host>`` when ``--from <host>`` filters to
    one scanner. With ``--from <host>``, a second line suggests
    rerunning without ``--from`` to check every host; it prints before
    any "not inspected" notes. Non-empty: 3-column table (NAME / HOST / IN_REGISTRY)
    followed by a summary line. ``Yes``/``No`` for the boolean column —
    universal terminal encoding (no ✓/✗ glyphs that break on Windows
    cmd or restrictive SSH clients).

    Same-name multi-host rows are emitted in full — intentional
    divergence from ``mms host status``'s first-match-wins (scan is
    *collection*, status is *comparison*; they answer different
    questions and shouldn't share dedup logic).

    Rows render in ``ALL_HOSTS`` × per-scanner-discovery order. When
    the same name lives in two hosts that aren't iterated back-to-back,
    its rows may not be visually adjacent. JSON consumers grouping by
    name should sort their own pass. Reopen trigger for an
    alphabetical or state-priority sort here = user reports buried
    duplicates.
    """
    if not rows:
        scope = "across host configs" if from_host == "all" else f"in {from_host}"
        click.echo(f"No MCP entries discovered {scope}.\n", nl=False)
        if from_host != "all":
            click.echo("  Run `mms host scan` without --from to check every host.")
        _render_scan_gaps(gaps)
        return
    click.echo(f" {'NAME':<20} {'HOST':<22} IN_REGISTRY")
    for row in rows:
        flag = "Yes" if row["in_registry"] else "No"
        click.echo(f" {_disp(row['name']):<20} {_disp(row['host']):<22} {flag}")
    click.echo("")
    n_total = len(rows)
    n_in_reg = sum(1 for r in rows if r["in_registry"])
    n_new = n_total - n_in_reg
    n_hosts = len({r["host"] for r in rows})
    entries_word = f"entr{_ies_or_y(n_total)}"
    hosts_word = "host" if n_hosts == 1 else "hosts"
    click.echo(
        f" {n_total} {entries_word} across {n_hosts} {hosts_word} "
        f"({n_in_reg} in registry, {n_new} new at host)"
    )
    _render_scan_gaps(gaps)


def _render_scan_gaps(gaps: dict[str, str]) -> None:
    for label, reason in gaps.items():
        click.echo(f" {_disp(label)} not inspected: {SOURCE_GAP_REASONS[reason]}")


def _gap_rows(gaps: dict[str, str]) -> list[dict[str, str]]:
    return [{"source": label, "reason": reason} for label, reason in gaps.items()]


def _render_scan_json(rows: list[dict], gaps: dict[str, str]) -> None:
    """JSON scan renderer. Always emits 3-key summary (zero counts explicit)."""
    n_total = len(rows)
    n_in_reg = sum(1 for r in rows if r["in_registry"])
    payload = {
        "entries": rows,
        "summary": {
            "total": n_total,
            "in_registry": n_in_reg,
            # ``new_at_host`` is the complementary symmetry to
            # ``mms host status``'s ``removed_at_host`` (in registry,
            # not at host vs at host, not in registry).
            "new_at_host": n_total - n_in_reg,
        },
        # Sources the scan skipped (#1271): their entries are unknown, not absent.
        "not_inspected": _gap_rows(gaps),
    }
    click.echo(_stdout_json(payload, indent=2))


@host_group.command("scan")
@click.option(
    "--from",
    "from_host",
    type=_SCAN_HOST_CHOICES,
    default="all",
    show_default=True,
    help="Limit scan to one host config.",
)
@click.option("--json", "json_output", is_flag=True, help="Machine-readable output.")
@surface_mms_state_errors
def scan_cmd(from_host: str, json_output: bool) -> None:
    """List MCP entries discovered across host configs.

    Read-only host-side inventory. Complements ``mms host status``:
    scan is host-anchored (collection — every host occurrence shown),
    status is registry-anchored (comparison — one row per registry
    entry against sidecar baseline). When the same name appears in
    multiple host configs, scan emits every occurrence; status's
    first-match-wins is an axis difference, not an inconsistency.

    The ``IN_REGISTRY`` column is a name match only
    (``cand.name in registry.servers``). A registered entry whose host
    shape differs still shows ``Yes`` here — shape comparison is
    delegated to ``mms host status`` (it surfaces shape mismatches as
    ``changed``).

    Optional host CLI listings depend on cwd and may contact remote endpoints;
    set MMS_NO_HOST_PROBE=1 to skip them. STM does not write registry state.
    Exit code is 0 (read-only inspection) unless ``registry.toml`` cannot
    be read (exit 1).
    """
    from memtomem_stm.cli.host_bypass import report_host_bypass

    registry = state.load_registry()
    report_host_bypass(Path.cwd().resolve(), from_host.lower())
    candidates, gaps = discover_with_gaps(from_host, Path.cwd().resolve())
    rows = _scan_rows(candidates, registry)
    if json_output:
        _render_scan_json(rows, gaps)
    else:
        _render_scan_text(rows, from_host, gaps)


# ---------------------------------------------------------------------------
# sync — write-back surface (W2 PR6)
# ---------------------------------------------------------------------------


def _empty_sync_payload() -> dict:
    """Plan payload skeleton with all keys present + arrays empty.

    Used when an ``--apply`` aborts (TTY decline or non-TTY no-`--yes`)
    so the JSON shape stays uniform — downstream consumers don't have
    to special-case missing keys on abort.
    """
    return {
        "add": [],
        "remove": [],
        "backfill": [],
        "cleanup": [],
        "skipped_changed": [],
        "orphan_no_baseline": [],
        "conflicts": [],
        "not_inspected": [],
    }


def _empty_sync_summary() -> dict:
    return {
        "added": 0,
        "removed": 0,
        "backfilled": 0,
        "cleanup": 0,
        "skipped_changed": 0,
        "orphan_no_baseline": 0,
        "restamped": 0,
        "rekeyed": 0,
        "unchanged": 0,
        "conflicts": 0,
        "not_inspected": 0,
    }


def _new_has_secret_env(new: list[ImportCandidate]) -> bool:
    """True when any ADD candidate has at least one secret-classified env key."""
    return any(cand.env_classification[k].is_secret for cand in new for k in cand.server.env)


def _format_env_keys_redacted(server: state.RegistryServer) -> str:
    """Render env as ``{key1, key2, ...}`` with keys sorted (diff-stable).

    Values redacted; ``mms host sync --force`` confirmation must show
    *what changed* without leaking secrets. Sorted ordering ensures
    two semantically-identical env dicts don't appear "different" just
    because their insertion order differs across host scanners.
    """
    if not server.env:
        return "{}"
    # Escaped here rather than at the call sites: this is the only renderer of
    # these keys, and they come verbatim from a host config. Redaction still
    # decides what is shown — escaping only decides how it renders (#780).
    return "{" + ", ".join(_disp(k) for k in sorted(server.env.keys())) + "}"


def _format_server_diff_lines(row: dict) -> list[str]:
    """Render Old/New shape for one re-stamp entry.

    Identical fields collapse to a single line so the prompt stays
    readable. Env values are redacted (key set only). ``command`` and the
    env keys are display-escaped; ``args`` is left to ``list.__repr__``,
    which already escapes the same class of character (#780). ``row`` carries the in-process keys
    ``_old_server`` and ``_new_server`` (excluded from the JSON
    payload — see ``sync_cmd``).
    """
    old: state.RegistryServer = row["_old_server"]
    new: state.RegistryServer = row["_new_server"]
    new_source = row["_new_source_label"]
    lines = [f"  - {_disp(row['name'])}"]
    same_command = old.command == new.command
    same_args = list(old.args or []) == list(new.args or [])
    same_env_keys = sorted(old.env.keys()) == sorted(new.env.keys())
    # Env values may differ even when keys match (e.g. token rotation).
    # Treat that as a *visible* drift signal even though the values
    # themselves stay redacted, so users see *why* re-stamp is firing.
    same_env_values = old.env == new.env
    if same_command and same_args and same_env_keys and same_env_values:
        # Edge case: hash differs but every observable surface matches.
        # Fall through to a single-line "unchanged surface" note —
        # users can still re-stamp (e.g. drift_hash_version bump).
        lines.append(
            f"    command={_disp(new.command)}  args={list(new.args or [])}  "
            f"env={_format_env_keys_redacted(new)}"
        )
    elif same_command and same_args and same_env_keys:
        # Surface looks identical but env values changed (redacted).
        # Without this branch the "Old:" / "New:" lines would render
        # twice with the same string — confusing — so collapse to one
        # line + an explicit "(env values redacted; values changed)"
        # note. User has informed consent that *something* changed,
        # without leaking secrets.
        lines.append(
            f"    command={_disp(new.command)}  args={list(new.args or [])}  "
            f"env={_format_env_keys_redacted(new)}"
        )
        lines.append("    (env values redacted; values changed)")
    else:
        lines.append(
            f"    Old: command={_disp(old.command)}  args={list(old.args or [])}  "
            f"env={_format_env_keys_redacted(old)}"
        )
        lines.append(
            f"    New: command={_disp(new.command)}  args={list(new.args or [])}  "
            f"env={_format_env_keys_redacted(new)}"
        )
    lines.append(f"    Source: {_disp(new_source)}")
    return lines


def _build_apply_prompt(
    removed_rows: list[dict],
    restamp_rows: list[dict],
    summary: dict,
) -> str:
    """Compose the inline confirmation message for ``--apply`` mutations.

    Lists every entry by name + ``source_label`` + ``last_imported``
    so the user gives informed consent without a separate ``--plan``
    invocation. Tail summarizes the other (non-destructive) buckets so
    decline cost is visible (``Also: A added, B backfilled, ...``).

    Section order is intentional: REMOVE first (most destructive — entry
    disappears from registry), RESTAMP second (entry shape changes but
    name persists), summary tail last (additive buckets). Destructive-
    first lets users review the most reversibility-critical changes
    before fatigue. PRs that want to reorder must justify against this.

    ``restamp_rows`` is empty when ``--force`` is absent; the RE-STAMP
    section is skipped entirely. The W3 ``--force`` apply path fills it
    after the Lock-down 6 cross-host partition drops shape-relocated
    entries (re-stamping a candidate from a non-baseline host would
    silently relocate the entry's host-of-record).
    """
    lines: list[str] = []
    if removed_rows:
        n = len(removed_rows)
        lines.append(_SYNC_REMOVE_PROMPT_HEADER_TEMPLATE.format(n=n, ies_or_y=_ies_or_y(n)))
        for row in removed_rows:
            lines.append(
                f"  - {_disp(row['name'])} (last seen: {_disp(row['source_label'])}, "
                f"{_disp(row['last_imported'])})"
            )
        lines.append("")
    if restamp_rows:
        n = len(restamp_rows)
        lines.append(_SYNC_RESTAMP_PROMPT_HEADER_TEMPLATE.format(n=n, ies_or_y=_ies_or_y(n)))
        for row in restamp_rows:
            lines.extend(_format_server_diff_lines(row))
        lines.append("")
    lines.append(
        _SYNC_REMOVE_PROMPT_TAIL_TEMPLATE.format(
            added=summary["added"],
            backfilled=summary["backfilled"],
            cleanup=summary["cleanup"],
            cleanup_ies_or_y=_ies_or_y(summary["cleanup"]),
        )
    )
    lines.append("")
    lines.append("Proceed?")
    return "\n".join(lines)


def _sync_apply_command(*, force: bool, yes: bool, allow_project_configs: bool) -> str:
    """The ``mms host sync --apply`` command a text hint tells the user to run.

    ``force`` is the caller's choice: the changed-entry footer always
    passes ``True``, the plan closing line passes the run's ``--force``.
    ``--yes`` / ``--allow-project-configs`` are echoed only when the user
    supplied them, so copying the hint never drops an acknowledgement the
    run already gave and never adds one it did not; the project-config
    gate and the non-TTY confirmation abort print their own hints.
    """
    parts = ["mms host sync --apply"]
    if force:
        parts.append("--force")
    if yes:
        parts.append("--yes")
    if allow_project_configs:
        parts.append("--allow-project-configs")
    return " ".join(parts)


def _render_sync_json(mode: str, plan_payload: dict, summary: dict, *, aborted: bool) -> None:
    """Emit the locked JSON shape — all keys always present.

    NOTE: ``summary.unchanged`` counts registry names (1 per registry
    name); ``summary.conflicts`` counts candidate occurrences (1 per
    candidate; multi-host name with shape divergence → multiple). The
    two report on different units; downstream tooling that sums them
    is buggy.
    """
    payload = {
        "mode": mode,
        "aborted": aborted,
        "plan": plan_payload,
        "summary": summary,
    }
    click.echo(_stdout_json(payload, indent=2))


def _render_sync_text(
    mode: str,
    plan_payload: dict,
    summary: dict,
    *,
    new: list[ImportCandidate],
    restamp_rows: list[dict] | None = None,
    cross_host_count: int = 0,
    force_active: bool = False,
    apply_outcome: str | None = None,
    yes: bool = False,
    allow_project_configs: bool = False,
    apply_writes: bool = True,
) -> None:
    """Default human-readable sync renderer.

    ``mode`` is "plan" or "apply"; ``apply_outcome`` is "no_op",
    "mutated", or None (None = plan mode). The same bucket sections
    render in every mode so users see consistent surface; only the
    final footer changes.

    ``restamp_rows`` (W3 ``--force``) renders as a RESTAMP section
    with an old/new diff per entry. Empty list (or default ``None``)
    skips the section. ``cross_host_count`` is the size of the
    Lock-down 6 cross-host partition; ``force_active`` flips the
    changed-bucket footer wording — without ``--force`` we point at
    ``--apply --force`` as the remedy, with ``--force`` we point at manual
    review (``--force`` deliberately doesn't help cross-host).

    ``yes`` / ``allow_project_configs`` are the flags the user supplied;
    both ``mms host sync --apply`` hints (changed-entry footer, plan
    closing line) carry them (see ``_sync_apply_command``).

    ``apply_writes`` (plan mode only) is whether the ``--apply`` run the
    closing line names would write anything; when it would not, the line
    says so instead of telling the user to run it (#1402).
    """
    add_rows = plan_payload["add"]
    remove_rows = plan_payload["remove"]
    backfill_rows = plan_payload["backfill"]
    cleanup_rows = plan_payload["cleanup"]
    conflict_rows = plan_payload["conflicts"]
    restamp_rows = restamp_rows or []

    def w(s: str) -> None:
        click.echo(s)

    w("Plan:" if mode == "plan" else "Apply:")
    if add_rows:
        n = len(add_rows)
        w(f"  ADD       {n} entr{_ies_or_y(n)} (new at host)")
        # Mirror import --plan's per-entry render shape, but always redact.
        cand_by_name = {c.name: c for c in new}
        for row in add_rows:
            cand = cand_by_name[row["name"]]
            env_summary = _format_env_summary(
                cand.server, cand.env_classification, show_imported=False
            )
            w(
                f"    - {_disp(cand.name)} [{_disp(cand.source_label)}]  "
                f"command={_disp(cand.server.command)}  {env_summary}"
            )
        if _new_has_secret_env(new):
            w(_SYNC_SHOW_IMPORTED_HINT)
    if remove_rows:
        n = len(remove_rows)
        w(f"  REMOVE    {n} entr{_ies_or_y(n)} (no longer at any host)")
        for row in remove_rows:
            w(
                f"    - {_disp(row['name'])} (last seen: {_disp(row['source_label'])}, "
                f"{_disp(row['last_imported'])})"
            )
    if backfill_rows:
        n = len(backfill_rows)
        w(f"  BACKFILL  {n} entr{_ies_or_y(n)} (re-stamp drift baseline)")
        for row in backfill_rows:
            w(f"    - {_disp(row['name'])} [{_disp(row['host'])}]")
    if cleanup_rows:
        n = len(cleanup_rows)
        w(f"  CLEANUP   {n} stale sidecar entr{_ies_or_y(n)} (no registry entry)")
        for row in cleanup_rows:
            w(
                f"    - {_disp(row['name'])} (last seen: {_disp(row['source_label'])}, "
                f"{_disp(row['last_imported'])})"
            )
    if restamp_rows:
        n = len(restamp_rows)
        w(f"  RESTAMP   {n} entr{_ies_or_y(n)} (registry shape updated to current host)")
        for row in restamp_rows:
            for line in _format_server_diff_lines(row):
                w(line)
    if summary["rekeyed"]:
        n = summary["rekeyed"]
        w(f"  REKEY     {n} sidecar baseline{_s_suffix(n)} (same baseline, keyed hash)")

    w("")
    w(f"  {summary['unchanged']} unchanged")

    if conflict_rows:
        w("")
        n = len(conflict_rows)
        w(f"  Conflicts: {n}  (skipped — first-import-wins)")
        for row in conflict_rows:
            w(f"    - {_disp(row['name'])} from {_disp(row['host'])}: {_disp(row['reason'])}")

    n_skipped = summary["skipped_changed"]
    if n_skipped:
        w("")
        # Cross-host primary footer fires when (a) ``--force`` was set
        # so eligible got re-stamped — the slice left is only cross-
        # host, OR (b) every changed row is cross-host so the standard
        # "use --force" pointer is wrong (--force won't help them
        # anyway). A user reading only the first line should walk away
        # with the right action — don't lead with "use --force" when
        # --force won't help.
        all_skipped_are_cross_host = n_skipped == cross_host_count
        if force_active or all_skipped_are_cross_host:
            w(
                "  "
                + _SYNC_CROSS_HOST_FOOTER_TEMPLATE.format(
                    n=n_skipped, ies_or_y=_ies_or_y(n_skipped)
                )
            )
        else:
            # Mixed (some in-place that --force could help). Standard
            # "use --apply --force" pointer + cross-host sub-line so users
            # know --force won't help that subset.
            w(
                "  "
                + _SYNC_CHANGED_FOOTER_TEMPLATE.format(
                    n=n_skipped,
                    ies_or_y=_ies_or_y(n_skipped),
                    command=_sync_apply_command(
                        force=True, yes=yes, allow_project_configs=allow_project_configs
                    ),
                )
            )
            if cross_host_count:
                w(
                    "  "
                    + _SYNC_CROSS_HOST_FOOTER_TEMPLATE.format(
                        n=cross_host_count, ies_or_y=_ies_or_y(cross_host_count)
                    )
                )

    if mode == "plan":
        w("")
        template = _SYNC_PLAN_CLOSING_TEMPLATE if apply_writes else _SYNC_PLAN_NOTHING_TEMPLATE
        w(
            template.format(
                command=_sync_apply_command(
                    force=force_active, yes=yes, allow_project_configs=allow_project_configs
                )
            )
        )
    elif apply_outcome == "no_op":
        w("")
        w(_SYNC_NO_OP_MSG)
    elif apply_outcome == "mutated":
        w("")
        if summary["added"]:
            w(
                f"Wrote {summary['added']} new entr{_ies_or_y(summary['added'])} "
                f"to {_disp(str(state.registry_path()))}"
            )
        if summary["removed"]:
            w(
                f"Removed {summary['removed']} entr{_ies_or_y(summary['removed'])} "
                f"from {_disp(str(state.registry_path()))}"
            )
        if summary["backfilled"]:
            w(
                f"Backfilled {summary['backfilled']} sidecar "
                f"row{'' if summary['backfilled'] == 1 else 's'} "
                f"in {_disp(str(state.import_state_path()))}"
            )
        if summary["cleanup"]:
            w(
                f"Removed {summary['cleanup']} stale sidecar "
                f"entr{_ies_or_y(summary['cleanup'])} "
                f"from {_disp(str(state.import_state_path()))}"
            )
        if summary["restamped"]:
            w(
                f"Re-stamped {summary['restamped']} entr{_ies_or_y(summary['restamped'])} "
                f"(registry + sidecar) — {_disp(str(state.registry_path()))}, "
                f"{_disp(str(state.import_state_path()))}"
            )
        if summary["rekeyed"]:
            w(
                f"Re-keyed {summary['rekeyed']} sidecar "
                f"baseline{_s_suffix(summary['rekeyed'])} "
                f"in {_disp(str(state.import_state_path()))}"
            )


def _render_orphan_no_baseline_footer(n: int) -> None:
    """Surface ``no_baseline`` rows that lack a matched candidate.

    These are non-mutating skips (registry entry exists but neither
    sidecar nor any host knows about it; sync can't safely act on
    them). Footer-only — they don't go in the plan payload arrays.
    """
    if n:
        click.echo(
            "  " + _SYNC_ORPHAN_NO_BASELINE_FOOTER_TEMPLATE.format(n=n, ies_or_y=_ies_or_y(n))
        )


@host_group.command("sync")
@click.option(
    "--plan/--apply",
    "is_plan",
    default=True,
    help="--plan (default) prints what would change; --apply writes registry + sidecar.",
)
@click.option("--json", "json_output", is_flag=True, help="Machine-readable output.")
@click.option(
    "--yes",
    is_flag=True,
    help="Bypass the confirmation prompt before applying mutations.",
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Adopt host shape for entries flagged 'changed' (registry + sidecar). "
        "Takes effect only with --apply; under the default --plan it previews "
        "the re-stamp. "
        "Skips entries that have shape-relocated to a different host than the "
        "baseline source. Orthogonal to --yes (which bypasses the confirmation "
        "prompt)."
    ),
)
@click.option(
    "--allow-project-configs",
    is_flag=True,
    help="Acknowledge and register ADD-bucket MCP entries discovered in "
    "project-local config files (.mcp.json / .cursor/mcp.json) under the "
    "current directory. Without this flag, --apply refuses to register them.",
)
@surface_mms_state_errors
@with_write_lock
def sync_cmd(
    is_plan: bool, json_output: bool, yes: bool, force: bool, allow_project_configs: bool
) -> None:
    """Reconcile registry + sidecar with the union of host scans.

    vs ``mms import``:
      ``mms import`` is the first-time entry point (host → empty/sparse
      registry; additive only). ``mms host sync`` is the ongoing-
      reconciliation entry point: it adds entries newly appearing at
      hosts, removes entries no longer at any host, and stamps
      baselines that PR2's import-time backfill couldn't cover. The
      two have overlapping mutations but distinct intents; collapsing
      them would mask the "first import" vs "drift reconciliation"
      decision boundary.

    \b
    Read-only buckets (see ``mms host status`` for definitions):
      - ``unchanged``: silent no-op (most common case).
      - ``changed``: non-mutating without ``--force``; user must
        acknowledge via ``--apply --force`` to adopt the host shape.
        Surfaces as footer note + ``summary.skipped_changed``.
      - ``not_inspected``: kept as it is; its baseline is re-keyed at most
        (a version 1 baseline, see REKEY below).

    \b
    Mutating buckets:
      - ``new`` (host candidate not in registry) → ADD.
        One recognized as STM or LTM is left out, as in ``mms import``.
      - ``removed_at_host`` (registry entry absent from every host
        scan) → REMOVE registry + sidecar entry.
      - ``no_baseline`` with matched host candidate → BACKFILL sidecar.
      - ``changed`` (with ``--force``) → RESTAMP registry + sidecar
        with current host shape. Lock-down 6: re-stamp candidate must
        come from the baseline source host. Cross-host (Pass-2)
        candidates are excluded — re-stamping from a non-baseline host
        would silently relocate the entry's host-of-record. Excluded
        entries surface in the extended CHANGED footer for manual
        review (``mms host status``).
      - a kept baseline with an unkeyed (version 1) hash → REKEY: the
        sidecar row gets the keyed hash of the same baseline, so its
        state does not change. Sidecar only; needs no confirmation.

    The drift-hash key (``~/.mms/import_state.toml.key``) is created by
    the first ``--apply`` that writes, after its gates have passed.
    ``--plan`` never creates it.

    ``--force`` and ``--yes`` are orthogonal:
      - ``--force`` activates the ``changed`` bucket as a mutator
        (without it, ``changed`` stays non-mutating).
      - ``--yes`` bypasses the interactive confirmation prompt.
      With ``--apply`` and a non-empty REMOVE or RESTAMP bucket:
      ``--force`` alone still prompts; ``--force --yes`` is the
      non-interactive combination. ``--force --json`` without ``--yes``
      aborts (exit 2, ``aborted: true``) — same gate REMOVE uses, since
      mixing prompt text with JSON corrupts parsing.
      Under the default ``--plan``, ``--force`` only previews the
      RESTAMP section: nothing is written, nothing prompts, and
      ``--plan --force --json`` exits 0.

    Atomicity: registry write first, sidecar write second. The
    sidecar keeps only entries that are still in the registry, so after
    a crash between writes the next ``--apply`` drops orphan baselines
    and BACKFILLs missing ones that have a matching host entry. An
    interrupted RESTAMP shows as ``changed`` and needs ``--apply --force``
    again.

    With ``--apply --json``, REMOVE and RESTAMP both require ``--yes`` —
    a TTY confirmation prompt cannot be answered programmatically by a
    JSON consumer, and mixing prompt text with JSON output corrupts
    machine parsing. When either bucket is non-empty and ``--yes`` is
    absent, ``--apply --json`` aborts (exit 2) with ``aborted: true`` in
    the payload. ``--plan --json`` never prompts and exits 0.

    See ``mms_import.py`` for the matching docstring at
    ``import_command``.
    """
    cwd = Path.cwd().resolve()
    from memtomem_stm.cli.host_bypass import report_host_bypass

    registry = state.load_registry()
    import_state = state.load_import_state()
    report_host_bypass(cwd)
    candidates, gaps = discover_with_gaps("all", cwd)
    refused = _report_refused(candidates)

    # Two orthogonal classifiers (see Action-bucket matrix in the plan).
    new, conflicts, _idempotent = _classify_against_registry(candidates, registry)
    new, conflicts = _without_refused(candidates, refused, new, conflicts)
    # Read without creating: ``--plan`` writes nothing, and ``--apply`` creates
    # the key only once its gates have passed.
    key = drift.load_drift_key()
    classified = _classify(registry, import_state, candidates, gaps, key=key, refused=refused)
    cand_by_name = _select_candidate_by_name(candidates, import_state)

    removed_at_host_rows = [r for r in classified if r["state"] == "removed_at_host"]
    changed_rows_classified = [r for r in classified if r["state"] == "changed"]
    no_baseline_rows = [r for r in classified if r["state"] == "no_baseline"]
    # Never removed, re-stamped or backfilled: either their host config was
    # skipped, so the scan says nothing about their host — neither a missing
    # candidate (#1271) nor a same-name one at another host (#1403) — or the
    # entry the scan bound them to could not be hashed (#1349). A version 1
    # baseline among them is still re-keyed from its stored digest (rekey below).
    not_inspected_rows = [r for r in classified if r["state"] == "not_inspected"]
    n_unchanged = sum(1 for r in classified if r["state"] == "unchanged")

    no_baseline_with_cand = [r for r in no_baseline_rows if cand_by_name.get(r["name"]) is not None]
    no_baseline_orphans = [r for r in no_baseline_rows if cand_by_name.get(r["name"]) is None]

    # Lock-down 6: partition ``changed`` by candidate host. Only entries
    # whose Pass-1 candidate matches the baseline source are valid
    # ``--force`` re-stamp targets; Pass-2 fallbacks to a different host
    # would silently relocate the entry's host-of-record (see
    # ``_select_candidate_by_name`` doc + W3 plan §Lock-down 6). The
    # cross-host slice surfaces as a sub-line in the CHANGED footer so
    # users can review via ``mms host status`` instead of having
    # ``--force`` adopt a non-baseline shape.
    restamp_eligible_rows = [
        r
        for r in changed_rows_classified
        if cand_by_name[r["name"]].source_label == r["source_label"]
    ]
    cross_host_changed_rows = [
        r
        for r in changed_rows_classified
        if cand_by_name[r["name"]].source_label != r["source_label"]
    ]

    # Pre-existing orphan sidecar entries: in sidecar but not in registry.
    # ``_classify`` is registry-anchored and never emits these — detect
    # separately.
    cleanup_names = sorted(set(import_state.entries.keys()) - set(registry.servers.keys()))

    plan_payload: dict = {
        "add": [{"name": c.name, "host": c.source_label} for c in new],
        "remove": [
            {
                "name": r["name"],
                "baseline_hash": r["baseline_hash"],
                "source_label": r["source_label"],
                "last_imported": r["last_imported"],
            }
            for r in removed_at_host_rows
        ],
        "backfill": [
            {"name": r["name"], "host": cand_by_name[r["name"]].source_label}
            for r in no_baseline_with_cand
        ],
        "cleanup": [
            {
                "name": name,
                "baseline_hash": drift.reportable_baseline(import_state.entries[name], key),
                "source_label": import_state.entries[name].source_label,
                "last_imported": import_state.entries[name].last_imported,
            }
            for name in cleanup_names
        ],
        # ``skipped_changed`` lists changed entries that this run does
        # *not* re-stamp. Without ``--force``, that's every changed
        # entry (the bucket stays non-mutating per W2 PR6). With
        # ``--force``, only the cross-host slice remains skipped — the
        # eligible subset moves to RESTAMP. Counting both would
        # double-report and make the "differ in shape at host" footer
        # fire even after we just re-stamped them.
        #
        # Gains 5 fields in W3 (was minimal ``{"name": ...}`` in PR6).
        # Existing downstream parsers reading ``[i]["name"]`` keep
        # working — additive change at the entry-field level, not a
        # new top-level key. ``host_relocation`` flags the Lock-down 6
        # cross-host partition.
        "skipped_changed": [
            {
                "name": r["name"],
                "source_label": r["source_label"],
                "baseline_hash": r["baseline_hash"],
                "current_hash": r["current_hash"],
                "last_imported": r["last_imported"],
                "host_relocation": (cand_by_name[r["name"]].source_label != r["source_label"]),
            }
            for r in (cross_host_changed_rows if force else changed_rows_classified)
        ],
        # ``orphan_no_baseline``: registry has the entry, sidecar has no
        # baseline (or version mismatch), and no host scan finds it.
        # Sync can't safely act — JSON parity with the text footer.
        "orphan_no_baseline": [{"name": r["name"]} for r in no_baseline_orphans],
        "conflicts": [
            {"name": cand.name, "host": cand.source_label, "reason": reason}
            for cand, reason in conflicts
        ],
        # Registry entries whose baseline source the scan could not inspect
        # (#1271), or whose bound host entry could not be hashed (#1349):
        # kept, never in ``remove``.
        "not_inspected": [
            {"name": r["name"], "source_label": r["source_label"], "reason": r["reason"]}
            for r in not_inspected_rows
        ],
    }
    # Version 1 baselines this run keeps: the sidecar write re-keys them (same
    # baseline, keyed digest; see ``drift.promote``). Rows it removes or
    # re-stamps are counted in their own bucket instead.
    rekey_skip = {r["name"] for r in removed_at_host_rows}
    if force:
        rekey_skip |= {r["name"] for r in restamp_eligible_rows}
    rekey_names = [
        name
        for name, entry in import_state.entries.items()
        if drift.is_legacy(entry) and name in registry.servers and name not in rekey_skip
    ]

    # ``restamped`` always present (default 0); incremented only on
    # ``--apply --force`` over baseline-source-matched entries.
    summary = {
        "added": len(plan_payload["add"]),
        "removed": len(plan_payload["remove"]),
        "backfilled": len(plan_payload["backfill"]),
        "cleanup": len(plan_payload["cleanup"]),
        "skipped_changed": len(plan_payload["skipped_changed"]),
        "orphan_no_baseline": len(plan_payload["orphan_no_baseline"]),
        "restamped": len(restamp_eligible_rows) if force else 0,
        "rekeyed": len(rekey_names),
        "unchanged": n_unchanged,
        "conflicts": len(plan_payload["conflicts"]),
        "not_inspected": len(plan_payload["not_inspected"]),
    }

    # In-process row enrichment for the diff renderer (Lock-down 2).
    # ``_old_server`` / ``_new_server`` / ``_new_source_label`` carry
    # the live ``RegistryServer`` references the prompt + plan-mode
    # RESTAMP section need — kept off the JSON payload (underscore-
    # prefixed keys are an in-process convention for "render-only").
    # Guarded by ``force`` so non-force runs don't quietly mutate
    # ``changed_rows_classified`` dicts that the renderer never reads.
    if force:
        for row in restamp_eligible_rows:
            cand = cand_by_name[row["name"]]
            row["_old_server"] = registry.servers[row["name"]]
            row["_new_server"] = cand.server
            row["_new_source_label"] = cand.source_label

    # ``--force`` activates the ``changed`` bucket as a mutator
    # (Lock-down 3). The cross-host slice (Lock-down 6) is excluded —
    # surfaced in the CHANGED footer for manual review only.
    restamp_rows = restamp_eligible_rows if force else []

    # Whether the ``--apply`` run with these flags writes anything, gates aside.
    # One expression for both modes: the plan's closing line says whether that
    # run has something to do (#1402), and the apply no-op gate below is the
    # same test, so the two cannot disagree. ``cleanup_names`` counts: orphan
    # sidecar entries are filtered on the next save, which is how
    # ``sidecar.keys() ⊆ registry.servers.keys()`` self-heals; so does
    # ``rekey_names``, a sidecar rewrite with nothing else pending.
    apply_writes = bool(
        new
        or removed_at_host_rows
        or no_baseline_with_cand
        or restamp_rows
        or cleanup_names
        or rekey_names
    )

    if is_plan:
        if json_output:
            _render_sync_json("plan", plan_payload, summary, aborted=False)
        else:
            _render_sync_text(
                "plan",
                plan_payload,
                summary,
                new=new,
                restamp_rows=restamp_rows,
                cross_host_count=len(cross_host_changed_rows),
                force_active=force,
                yes=yes,
                allow_project_configs=allow_project_configs,
                apply_writes=apply_writes,
            )
            _render_orphan_no_baseline_footer(len(no_baseline_orphans))
            _render_not_inspected_footer(not_inspected_rows, indent="  ")
        return

    # ----- --apply -----

    # Project-config gate. Both registry-writing buckets — ADD (``new``) and,
    # under --force, RESTAMP — can adopt candidates read from project-local
    # files under cwd (.mcp.json / .cursor/mcp.json) that an untrusted
    # repository checkout can contain. The REMOVE/RESTAMP confirmation below
    # does not distinguish provenance, so gate both trust-establishing writes
    # here: fail closed before any write unless --allow-project-configs is set.
    # (Sidecar BACKFILL is intentionally not gated — it records a drift hash,
    # not a registry command, and RESTAMP is itself gated regardless of how the
    # baseline was established.)
    repo_local_writes = [cand for cand in new if cand.is_repo_local]
    repo_local_writes += [
        cand_by_name[row["name"]] for row in restamp_rows if cand_by_name[row["name"]].is_repo_local
    ]
    if repo_local_writes and not allow_project_configs:
        click.echo(
            project_local_gate_message(
                [_disp(n) for n in sorted({c.name for c in repo_local_writes})]
            ),
            err=True,
        )
        if json_output:
            _render_sync_json("apply", _empty_sync_payload(), _empty_sync_summary(), aborted=True)
        sys.exit(2)

    # Confirmation gate (REMOVE or RESTAMP non-empty).
    # ``--json`` + any destructive bucket forces ``--yes``: a TTY prompt
    # cannot be answered by a JSON consumer, and mixing prompt text with
    # JSON output would corrupt machine parsing. So we fall through to
    # the non-TTY abort path whenever ``--json`` is set, regardless of
    # the actual TTY status.
    needs_confirmation = bool(removed_at_host_rows) or bool(restamp_rows)
    if needs_confirmation and not yes:
        if not _is_interactive() or json_output:
            n_total = len(removed_at_host_rows) + len(restamp_rows)
            click.echo(
                _SYNC_NON_TTY_ABORT_TEMPLATE.format(n=n_total, s_suffix=_s_suffix(n_total)),
                err=True,
            )
            if json_output:
                _render_sync_json(
                    "apply", _empty_sync_payload(), _empty_sync_summary(), aborted=True
                )
            sys.exit(2)
        if not click.confirm(
            _build_apply_prompt(removed_at_host_rows, restamp_rows, summary),
            default=False,
        ):
            click.echo(_SYNC_DECLINE_MSG, err=True)
            sys.exit(2)

    # No-op gate: the predicate the plan's closing line reads (see ``apply_writes``).
    if not apply_writes:
        if json_output:
            _render_sync_json("apply", plan_payload, summary, aborted=False)
        else:
            _render_sync_text(
                "apply",
                plan_payload,
                summary,
                new=new,
                restamp_rows=restamp_rows,
                cross_host_count=len(cross_host_changed_rows),
                force_active=force,
                yes=yes,
                allow_project_configs=allow_project_configs,
                apply_outcome="no_op",
            )
            _render_orphan_no_baseline_footer(len(no_baseline_orphans))
            _render_not_inspected_footer(not_inspected_rows, indent="  ")
        return

    # Every gate has passed and something will be written: from here the key
    # may be created. Before the registry write, so an unusable key file stops
    # the run with nothing changed.
    key = drift.load_or_create_drift_key()

    # Step 1: registry write (ADD inserts + REMOVE deletes + RESTAMP
    # replacements). Sequential passes, single ``save_registry`` —
    # cross-bucket name collision is impossible by construction (RESTAMP
    # rows require registry membership AND a host candidate; REMOVE
    # requires no candidate; ADD requires no registry membership).
    registry_changed = bool(new) or bool(removed_at_host_rows) or bool(restamp_rows)
    if registry_changed:
        new_servers = {**registry.servers}
        for cand in new:
            new_servers[cand.name] = cand.server
        for row in removed_at_host_rows:
            new_servers.pop(row["name"], None)
        # RESTAMP: replace the existing registry entry with the candidate's
        # server. Lock-down 1 (full reconciliation): registry shape adopts
        # the host's shape. Lock-down 6 has already filtered cross-host
        # candidates out of ``restamp_rows`` upstream.
        for row in restamp_rows:
            new_servers[row["name"]] = cand_by_name[row["name"]].server
        new_registry = state.RegistryConfig(
            schema_version=registry.schema_version, servers=new_servers
        )
        state.save_registry(new_registry)
    else:
        new_servers = dict(registry.servers)

    # Step 2: sidecar write. Filter to names surviving in new_servers
    # (orphan cleanup), then add ADD baselines + BACKFILL stamps + RESTAMP
    # refreshes. The filter enforces the post-condition atomically with
    # the rest of the write; PR2's "registry first, sidecar second"
    # extends here.
    now = state.utc_now_iso()
    new_state_entries: dict[str, state.ImportStateEntry] = {}
    for name, entry in import_state.entries.items():
        if name in new_servers:
            # Re-keys a version 1 row; leaves every other row as it is.
            new_state_entries[name] = drift.promote(entry, key)
    for cand in new:
        new_state_entries[cand.name] = drift.stamp(
            cand.server, key, last_imported=now, source_label=cand.source_label
        )
    for row in no_baseline_with_cand:
        cand_for_row = cand_by_name[row["name"]]
        new_state_entries[row["name"]] = drift.stamp(
            cand_for_row.server, key, last_imported=now, source_label=cand_for_row.source_label
        )
    for row in restamp_rows:
        cand_for_row = cand_by_name[row["name"]]
        new_state_entries[row["name"]] = drift.stamp(
            cand_for_row.server, key, last_imported=now, source_label=cand_for_row.source_label
        )
    new_import_state = state.ImportState(entries=new_state_entries)
    try:
        state.save_import_state(new_import_state)
    except state.StateWriteFailed as exc:
        # Step 1 may already have replaced the registry; name it (#1181).
        if registry_changed:
            raise exc.after(state.registry_path()) from exc
        raise

    if json_output:
        _render_sync_json("apply", plan_payload, summary, aborted=False)
    else:
        _render_sync_text(
            "apply",
            plan_payload,
            summary,
            new=new,
            restamp_rows=restamp_rows,
            cross_host_count=len(cross_host_changed_rows),
            force_active=force,
            yes=yes,
            allow_project_configs=allow_project_configs,
            apply_outcome="mutated",
        )
        _render_orphan_no_baseline_footer(len(no_baseline_orphans))
        _render_not_inspected_footer(not_inspected_rows, indent="  ")

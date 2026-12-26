"""CliRunner tests for ``mms host status`` (RFC §7.3, W2 PR3).

The four-state classifier (``unchanged`` / ``changed`` / ``removed_at_host``
/ ``no_baseline``) is the contract that PR4 builds on, so every state
gets explicit coverage here. ``no_baseline`` and the
``drift_hash_version`` guard are reachable via real edit paths
(manual sidecar edit, pre-PR2 install) — not just defensive code, so
each gets a dedicated test.
"""

from __future__ import annotations

import json
import re
import shlex
import stat
import sys
import tomllib
from pathlib import Path

import pytest
import tomli_w
from click.testing import CliRunner

from memtomem_stm.cli.mms_host import host_group
from memtomem_stm.cli.mms_import import import_command
from memtomem_stm.mms import drift, import_hosts, state
from memtomem_stm.mms.drift import HASH_VERSION, compute_drift_hash, legacy_v1_hash
from helpers import claude_key, set_home


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Pin HOME so ``~/.mms`` and ``~/.claude.json`` etc. land in tmp."""
    set_home(monkeypatch, tmp_path)
    # Claude Desktop's path on Windows comes from APPDATA, which HOME does not cover.
    monkeypatch.setenv("APPDATA", str(tmp_path))
    cwd = tmp_path / "proj"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return {"home": tmp_path, "cwd": cwd}


def _seed_claude_code(sandbox, mcps: dict) -> None:
    cfg = {"mcpServers": mcps}
    (sandbox["home"] / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")


def _seed_cursor_user(sandbox, mcps: dict) -> None:
    cursor_dir = sandbox["home"] / ".cursor"
    cursor_dir.mkdir(parents=True, exist_ok=True)
    (cursor_dir / "mcp.json").write_text(json.dumps({"mcpServers": mcps}), encoding="utf-8")


def _seed_dot_mcp_json(sandbox, mcps: dict) -> None:
    """Write ``<cwd>/.mcp.json`` — a project-local (repo-shippable) source."""
    (sandbox["cwd"] / ".mcp.json").write_text(json.dumps({"mcpServers": mcps}), encoding="utf-8")


def _apply_claude_code(runner) -> None:
    res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
    assert res.exit_code == 0, res.output


def _keyed_hash(server: state.RegistryServer) -> str:
    """The drift hash under the sandbox's key (``HOME`` is pinned to it)."""
    key = drift.load_drift_key()
    assert key is not None, "no drift key yet: nothing has written the sidecar"
    return compute_drift_hash(server, key)


def _status(runner, *args: str):
    return runner.invoke(host_group, ["status", *args])


def _scan(runner, *args: str):
    return runner.invoke(host_group, ["scan", *args])


# ---------------------------------------------------------------------------
# Core states
# ---------------------------------------------------------------------------


class TestStates:
    def test_status_after_apply_all_unchanged(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {"command": "npx"},
            },
        )
        _apply_claude_code(runner)

        res = _status(runner)
        assert res.exit_code == 0, res.output
        assert "filesystem" in res.output
        assert "github" in res.output
        # Footer count fragments — substring assertions, joining
        # punctuation/order intentionally not pinned (PR4 may evolve
        # the line shape).
        assert "2 unchanged" in res.output
        assert "0 changed at host" in res.output
        # Nothing outside the comparable bucket → no extra footer notes.
        assert "not present" not in res.output
        assert "missing baseline" not in res.output

    def test_status_changed_after_host_edit(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {"command": "npx"},
            },
        )
        _apply_claude_code(runner)

        # Mutate one entry's args at the host config layer.
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs2"]},
                "github": {"command": "npx"},
            },
        )

        res = _status(runner)
        assert res.exit_code == 0, res.output
        # filesystem is changed; github stays unchanged.
        # Use the JSON shape for unambiguous state assertions.
        json_res = _status(runner, "--json")
        assert json_res.exit_code == 0, json_res.output
        payload = json.loads(json_res.output)
        states = {row["name"]: row["state"] for row in payload["entries"]}
        assert states == {"filesystem": "changed", "github": "unchanged"}
        assert "1 unchanged" in res.output
        assert "1 changed at host" in res.output

    def test_status_removed_at_host(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {"command": "npx"},
            },
        )
        _apply_claude_code(runner)

        # Drop one entry at the host config — registry/sidecar still
        # have it.
        _seed_claude_code(sandbox, {"github": {"command": "npx"}})

        res = _status(runner)
        assert res.exit_code == 0, res.output
        # Footer count + neutral phrasing (no PR-planning vocab leak).
        # Backwards-compat anchor — pinned across PR4's main-table promotion.
        assert "1 entry in registry not present in any host scan" in res.output
        # PR4: removed_at_host now renders as a main-table row, not only a
        # footer count. Pin the row at line level so a future text-format
        # refactor that splits NAME and STATE across lines (or drops SOURCE)
        # fails this test loudly.
        lines = res.output.splitlines()
        removed_row = next((line for line in lines if "removed_at_host" in line), None)
        assert removed_row is not None, res.output
        assert "filesystem" in removed_row
        assert "Claude Code (user)" in removed_row

        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        states = {row["name"]: row["state"] for row in payload["entries"]}
        assert states == {"filesystem": "removed_at_host", "github": "unchanged"}
        # current_hash is null for removed entries.
        for row in payload["entries"]:
            if row["name"] == "filesystem":
                assert row["current_hash"] is None
                assert row["baseline_hash"] is not None  # baseline preserved
                assert row["source_label"] == "Claude Code (user)"

    def test_status_only_removed_at_host_renders_table(self, runner, sandbox):
        """PR4 reachable path: only ``removed_at_host`` rows, zero
        ``unchanged`` / ``changed``. The table must still render
        (header + each removed row); footer summary + removed-at-host
        count still appear. Guards against a future refactor that
        re-narrows the ``if main_rows:`` guard to comparable states
        only — that would break PR4's promotion silently.
        """
        _seed_claude_code(
            sandbox,
            {"a": {"command": "npx"}, "b": {"command": "npx"}},
        )
        _apply_claude_code(runner)
        # Drop both entries from the host config — registry/sidecar still have them.
        _seed_claude_code(sandbox, {})

        res = _status(runner)
        assert res.exit_code == 0, res.output
        # Header rendered (table not suppressed by the if-guard).
        assert "NAME" in res.output
        assert "STATE" in res.output
        assert "SOURCE" in res.output
        # Both rows present in the body, each on its own line.
        # 2 table rows; the footer ("...not present in any host scan")
        # doesn't contain "removed_at_host".
        lines = res.output.splitlines()
        removed_lines = [line for line in lines if "removed_at_host" in line]
        assert len(removed_lines) == 2, res.output
        assert any(" a " in line for line in removed_lines)
        assert any(" b " in line for line in removed_lines)
        # Summary + footer still appear.
        assert "0 unchanged, 0 changed at host" in res.output
        assert "2 entries in registry not present in any host scan" in res.output

    def test_status_no_baseline_missing_sidecar_entry(self, runner, sandbox):
        """Manual sidecar deletion / pre-PR2 install / atomic-write race —
        any path that leaves a registry entry without a sidecar row.
        Read-only inspection must not crash; it must surface the row in
        a recoverable bucket with an actionable hint.
        """
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {"command": "npx"},
            },
        )
        _apply_claude_code(runner)

        # Manually delete one sidecar entry.
        s = state.load_import_state()
        new_entries = {k: v for k, v in s.entries.items() if k != "github"}
        state.save_import_state(
            state.ImportState(schema_version=s.schema_version, entries=new_entries)
        )

        res = _status(runner)
        assert res.exit_code == 0, res.output
        # filesystem is still unchanged; github falls into no_baseline.
        assert "1 unchanged" in res.output
        assert "0 changed at host" in res.output
        assert "1 entry missing baseline hash" in res.output
        assert "run `mms host sync --apply` to stamp" in res.output

        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        states = {row["name"]: row["state"] for row in payload["entries"]}
        assert states == {"filesystem": "unchanged", "github": "no_baseline"}
        for row in payload["entries"]:
            if row["name"] == "github":
                assert row["baseline_hash"] is None
                assert row["source_label"] is None
                assert row["last_imported"] is None
                # current_hash reflects the host's view — github is
                # still in the host config, so the host candidate's
                # canonical hash is computable.
                assert row["current_hash"] is not None

    def test_status_no_baseline_drift_hash_version_mismatch(self, runner, sandbox):
        """Future HASH_VERSION bump — v1 baselines vs v2 binary should
        not silently miscompare as ``changed``. PR3 is the first
        consumer; if it doesn't gate on version, no later consumer will.
        """
        _seed_claude_code(sandbox, {"filesystem": {"command": "npx"}})
        _apply_claude_code(runner)

        # Stamp the sidecar with a wildly different version — hash
        # itself is real (we don't break the regex) but the version
        # disagrees with the running mms's HASH_VERSION.
        s = state.load_import_state()
        entry = s.entries["filesystem"]
        s.entries["filesystem"] = state.ImportStateEntry(
            drift_hash=entry.drift_hash,
            drift_hash_version=HASH_VERSION + 998,
            last_imported=entry.last_imported,
            source_label=entry.source_label,
        )
        state.save_import_state(s)

        json_res = _status(runner, "--json")
        assert json_res.exit_code == 0, json_res.output
        payload = json.loads(json_res.output)
        assert payload["entries"][0]["state"] == "no_baseline"


# ---------------------------------------------------------------------------
# source_label-preferred candidate matching
# ---------------------------------------------------------------------------


class TestSourceLabelMatching:
    def test_status_source_label_match_preferred(self, runner, sandbox):
        """Same-name entry exists in two hosts with different shapes;
        comparison candidate must be the one whose source_label matches
        the sidecar baseline (= the import-time host).
        """
        # Seed both claude-code and cursor with the same name, different args.
        _seed_claude_code(
            sandbox,
            {"shared": {"command": "npx", "args": ["claude-args"]}},
        )
        _seed_cursor_user(
            sandbox,
            {"shared": {"command": "npx", "args": ["cursor-args"]}},
        )

        # Import only from cursor → registry + sidecar baseline carry
        # source_label="Cursor (user)" and the cursor-args canonical hash.
        res_apply = runner.invoke(import_command, ["--from", "cursor", "--apply"])
        assert res_apply.exit_code == 0, res_apply.output
        sidecar = state.load_import_state()
        assert sidecar.entries["shared"].source_label == "Cursor (user)"

        # Now mms host status discovers ALL hosts. ALL_HOSTS iterates
        # claude-code first (different shape). Without source_label
        # preference, the comparison would pick the claude-code
        # candidate and report changed (false positive).
        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        states = {row["name"]: row["state"] for row in payload["entries"]}
        assert states == {"shared": "unchanged"}, payload

    def test_status_source_label_fallback_to_first_match(self, runner, sandbox):
        """Sidecar source_label points at a host that no longer has the
        entry; fallback to first-seen ALL_HOSTS match. Behavior pin —
        not necessarily ideal long-term but stable today.
        """
        _seed_cursor_user(sandbox, {"shared": {"command": "npx", "args": ["cursor-args"]}})
        res_apply = runner.invoke(import_command, ["--from", "cursor", "--apply"])
        assert res_apply.exit_code == 0, res_apply.output
        # source_label baseline = "Cursor (user)"
        assert state.load_import_state().entries["shared"].source_label == "Cursor (user)"

        # Now move the entry to claude-code only (cursor config gone).
        (sandbox["home"] / ".cursor" / "mcp.json").unlink()
        _seed_claude_code(sandbox, {"shared": {"command": "npx", "args": ["cursor-args"]}})

        # Same canonical args → fallback candidate (Claude Code (user))
        # has matching hash, so state is unchanged.
        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        states = {row["name"]: row["state"] for row in payload["entries"]}
        assert states == {"shared": "unchanged"}

    def test_status_source_column_shows_baseline_attribution(self, runner, sandbox):
        """SOURCE column = baseline.source_label (import-time), NOT
        current host. User imports from claude-code, then later mirrors
        the same entry into cursor — SOURCE stays "Claude Code (user)".
        """
        _seed_claude_code(sandbox, {"shared": {"command": "npx"}})
        _apply_claude_code(runner)
        # Mirror to cursor with same shape (would be unchanged via fallback).
        _seed_cursor_user(sandbox, {"shared": {"command": "npx"}})

        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        assert len(payload["entries"]) == 1
        assert payload["entries"][0]["source_label"] == "Claude Code (user)"


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdges:
    def test_status_malformed_host_config_exit_0(self, runner, sandbox):
        """Scanners catch parse errors at the import_hosts level
        (import_hosts.py:_read_json_safely treats unreadable as "no
        candidates"). PR3 must inherit that behavior — a malformed
        host config is the same as missing host config, not a crash.
        Pins the exit-0 contract against a future scanner refactor
        that drops the catch.
        """
        _seed_claude_code(sandbox, {"x": {"command": "npx"}})
        _apply_claude_code(runner)
        # Now corrupt the host config — invalid JSON.
        (sandbox["home"] / ".claude.json").write_text("{ this is not valid json", encoding="utf-8")

        for args in ([], ["--json"]):
            res = _status(runner, *args)
            assert res.exit_code == 0, (args, res.output)

    def test_status_non_dict_mcpservers_exit_0(self, runner, sandbox):
        """Structurally-valid JSON whose ``mcpServers`` is not a dict (e.g.
        another tool's schema using a list) must behave like a missing host
        config — exit 0, no AttributeError traceback. Same contract as the
        invalid-JSON case above, which ``_read_json_safely`` already covers;
        this pins the scanner-level type guard."""
        _seed_claude_code(sandbox, {"x": {"command": "npx"}})
        _apply_claude_code(runner)
        (sandbox["home"] / ".claude.json").write_text(
            json.dumps({"mcpServers": ["not", "a", "dict"]}), encoding="utf-8"
        )

        for args in ([], ["--json"]):
            res = _status(runner, *args)
            assert res.exit_code == 0, (args, res.output)

    def test_status_empty_registry(self, runner, sandbox):
        res = _status(runner)
        assert res.exit_code == 0, res.output
        assert (
            "No registered MCP entries. Run `mms import --apply` to import host configs."
            in res.output
        )

    def test_status_empty_registry_json(self, runner, sandbox):
        res = _status(runner, "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload == {
            "entries": [],
            "summary": {
                "unchanged": 0,
                "changed": 0,
                "removed_at_host": 0,
                "no_baseline": 0,
                "not_inspected": 0,
            },
        }


# ---------------------------------------------------------------------------
# JSON shape & invariants
# ---------------------------------------------------------------------------


class TestJsonShape:
    def test_status_json_shape_includes_all_states(self, runner, sandbox):
        """Seed one row per state; --json entries must include all four,
        summary must always carry the four keys."""
        # Two claude-code entries + one to be hand-edited into mismatch.
        _seed_claude_code(
            sandbox,
            {
                "fs_unchanged": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "gh_changed": {"command": "npx", "args": ["original"]},
                "to_remove": {"command": "npx"},
                "no_base_entry": {"command": "npx"},
            },
        )
        _apply_claude_code(runner)

        # Construct each state:
        # - fs_unchanged: leave alone → unchanged
        # - gh_changed: edit host args → changed
        # - to_remove: drop from host config → removed_at_host
        # - no_base_entry: delete sidecar row → no_baseline
        _seed_claude_code(
            sandbox,
            {
                "fs_unchanged": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "gh_changed": {"command": "npx", "args": ["mutated"]},
                "no_base_entry": {"command": "npx"},
            },
        )
        s = state.load_import_state()
        new_entries = {k: v for k, v in s.entries.items() if k != "no_base_entry"}
        state.save_import_state(
            state.ImportState(schema_version=s.schema_version, entries=new_entries)
        )

        res = _status(runner, "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)

        # Summary always carries the five keys, all integers.
        assert set(payload["summary"].keys()) == {
            "unchanged",
            "changed",
            "removed_at_host",
            "no_baseline",
            "not_inspected",
        }
        assert payload["summary"] == {
            "unchanged": 1,
            "changed": 1,
            "removed_at_host": 1,
            "no_baseline": 1,
            "not_inspected": 0,
        }

        # entries[] includes all four states.
        states_seen = {row["name"]: row["state"] for row in payload["entries"]}
        assert states_seen == {
            "fs_unchanged": "unchanged",
            "gh_changed": "changed",
            "to_remove": "removed_at_host",
            "no_base_entry": "no_baseline",
        }

        # Required keys per row.
        required = {
            "name",
            "state",
            "source_label",
            "baseline_hash",
            "current_hash",
            "last_imported",
        }
        for row in payload["entries"]:
            assert set(row.keys()) == required, row

    def test_status_exit_code_always_zero(self, runner, sandbox):
        """Every state combination — drift / removed / no_baseline —
        must exit 0. Read-only observation never signals failure.
        """
        _seed_claude_code(
            sandbox,
            {"a": {"command": "npx", "args": ["x"]}, "b": {"command": "npx"}},
        )
        _apply_claude_code(runner)
        # Edit host (changed) + remove one (removed_at_host) + drop sidecar
        # row for the remaining (no_baseline).
        _seed_claude_code(sandbox, {"a": {"command": "npx", "args": ["edited"]}})
        s = state.load_import_state()
        s.entries.pop("a")  # baseline gone for the only host-present entry → no_baseline
        state.save_import_state(s)

        for args in ([], ["--json"]):
            res = _status(runner, *args)
            assert res.exit_code == 0, (args, res.output)


# ---------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------


class TestPlumbing:
    def test_baseline_hash_matches_canonical(self, runner, sandbox):
        """The JSON ``baseline_hash`` is exactly the drift hash of the
        registry entry under this installation's key.
        """
        _seed_claude_code(sandbox, {"x": {"command": "npx", "args": ["a", "b"]}})
        _apply_claude_code(runner)

        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        registry = state.load_registry()
        assert payload["entries"][0]["baseline_hash"] == _keyed_hash(registry.servers["x"])
        assert payload["entries"][0]["current_hash"] == _keyed_hash(registry.servers["x"])

    def test_current_hash_is_host_view_across_buckets(self, runner, sandbox):
        """``current_hash`` means "the host's canonical hash, or null
        if no host has the entry" in every bucket — including
        ``no_baseline``. Without this, the field would describe the
        host for unchanged/changed but the registry for no_baseline
        whenever registry and host differ (which is the most likely state
        when the sidecar is stale).
        """
        # Apply with the canonical shape, then mutate the host to a
        # different shape *and* drop the sidecar baseline. The registry
        # still holds the original shape; the host now holds the new.
        _seed_claude_code(sandbox, {"x": {"command": "npx", "args": ["original"]}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {"x": {"command": "npx", "args": ["edited"]}})
        s = state.load_import_state()
        s.entries.pop("x")
        state.save_import_state(s)

        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        row = payload["entries"][0]
        assert row["state"] == "no_baseline"

        # current_hash must reflect the *host's* current canonical form
        # (the edited shape), not the registry entry. Recomputing
        # against the host wire gives the same value back.
        host_view = _keyed_hash(
            state.RegistryServer(
                command="npx",
                args=["edited"],
                env={},
                prefix="x",
            )
        )
        registry_view = _keyed_hash(state.load_registry().servers["x"])
        assert row["current_hash"] == host_view
        assert row["current_hash"] != registry_view  # the asymmetry the reviewer flagged

    def test_current_hash_null_when_host_absent(self, runner, sandbox):
        """When no host scanner finds the entry (``removed_at_host`` or
        no_baseline-with-no-host), ``current_hash`` is null — the host
        view is the empty set.
        """
        _seed_claude_code(sandbox, {"x": {"command": "npx"}})
        _apply_claude_code(runner)
        # Drop the entry from the host AND drop the sidecar row, so the
        # row would be no_baseline (sidecar gate fires before host gate)
        # but with no host candidate to compute current_hash against.
        _seed_claude_code(sandbox, {})
        s = state.load_import_state()
        s.entries.pop("x")
        state.save_import_state(s)

        json_res = _status(runner, "--json")
        payload = json.loads(json_res.output)
        row = payload["entries"][0]
        assert row["state"] == "no_baseline"
        assert row["current_hash"] is None

    def test_status_does_not_write_anything(self, runner, sandbox):
        """Read-only invariant — running status N times must not
        mutate registry or sidecar (mtimes / contents stable).
        """
        _seed_claude_code(sandbox, {"x": {"command": "npx"}})
        _apply_claude_code(runner)

        registry_before = Path(state.registry_path()).read_bytes()
        sidecar_before = Path(state.import_state_path()).read_bytes()
        for _ in range(3):
            res = _status(runner)
            assert res.exit_code == 0
            res_json = _status(runner, "--json")
            assert res_json.exit_code == 0
        assert Path(state.registry_path()).read_bytes() == registry_before
        assert Path(state.import_state_path()).read_bytes() == sidecar_before


# ---------------------------------------------------------------------------
# scan — host-side discovery surface (W2 PR5)
# ---------------------------------------------------------------------------


class TestScan:
    def test_scan_default_shows_all_hosts(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _seed_cursor_user(sandbox, {"b": {"command": "npx"}})

        res = _scan(runner)
        assert res.exit_code == 0, res.output
        assert " a " in res.output
        assert " b " in res.output
        assert "Claude Code (user)" in res.output
        assert "Cursor (user)" in res.output
        assert "2 entries across 2 hosts" in res.output

    def test_scan_in_registry_yes_after_apply(self, runner, sandbox):
        _seed_claude_code(sandbox, {"filesystem": {"command": "npx"}})
        _apply_claude_code(runner)

        res = _scan(runner)
        assert res.exit_code == 0, res.output
        # Find the row line; assert it ends with Yes (IN_REGISTRY column).
        lines = res.output.splitlines()
        row = next((line for line in lines if "filesystem" in line and "Claude Code" in line), None)
        assert row is not None, res.output
        assert row.rstrip().endswith("Yes"), row
        assert "1 in registry, 0 new at host" in res.output

        json_res = _scan(runner, "--json")
        payload = json.loads(json_res.output)
        assert payload["entries"][0]["in_registry"] is True
        assert payload["summary"] == {"total": 1, "in_registry": 1, "new_at_host": 0}

    def test_scan_in_registry_no_for_orphan(self, runner, sandbox):
        # Cursor entry, never imported.
        _seed_cursor_user(sandbox, {"shadcn": {"command": "npx"}})

        res = _scan(runner)
        assert res.exit_code == 0, res.output
        lines = res.output.splitlines()
        row = next((line for line in lines if "shadcn" in line), None)
        assert row is not None, res.output
        assert row.rstrip().endswith("No"), row
        assert "0 in registry, 1 new at host" in res.output

    def test_scan_same_name_multi_host_shows_both(self, runner, sandbox):
        """Locked-in #1: full inventory. ``mms host status`` does
        first-match-wins for its registry-comparison axis; ``scan`` has
        no such axis and shows every host occurrence — intentional
        divergence so users see real-world same-name mirroring.
        """
        _seed_claude_code(sandbox, {"filesystem": {"command": "npx", "args": ["-y", "@a/fs"]}})
        _seed_cursor_user(sandbox, {"filesystem": {"command": "npx", "args": ["-y", "@b/fs"]}})

        res = _scan(runner)
        assert res.exit_code == 0, res.output
        # Two text rows for the same name (one per host).
        rows = [line for line in res.output.splitlines() if " filesystem " in line]
        assert len(rows) == 2, res.output
        assert any("Claude Code (user)" in line for line in rows)
        assert any("Cursor (user)" in line for line in rows)

        json_res = _scan(runner, "--json")
        payload = json.loads(json_res.output)
        fs_entries = [e for e in payload["entries"] if e["name"] == "filesystem"]
        assert len(fs_entries) == 2, payload
        assert payload["summary"]["total"] == 2

    def test_scan_from_filter_single_host(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _seed_cursor_user(sandbox, {"b": {"command": "npx"}})

        res = _scan(runner, "--from", "cursor")
        assert res.exit_code == 0, res.output
        assert " b " in res.output
        assert " a " not in res.output  # claude-code excluded
        assert "Claude Code (user)" not in res.output
        # Pin both singular forms — `entry`/`host` (not `entries`/`hosts`).
        assert "1 entry across 1 host" in res.output
        assert "without --from" not in res.output  # hint is for empty scans only

    def test_scan_from_invalid_host_errors(self, runner, sandbox):
        res = _scan(runner, "--from", "foo")
        # click.Choice rejects with UsageError → exit code 2.
        assert res.exit_code == 2, res.output
        assert "foo" in res.output
        assert "claude-code" in res.output  # choices listed in error

    def test_scan_empty_no_host_configs(self, runner, sandbox):
        res = _scan(runner)
        assert res.exit_code == 0, res.output
        assert "No MCP entries discovered across host configs." in res.output
        assert "without --from" not in res.output

        # Click canonicalizes ``ALL`` to ``all``, so an explicit all-host scan
        # takes the same unscoped path and prints no hint either.
        res = _scan(runner, "--from", "ALL")
        assert res.exit_code == 0, res.output
        assert "No MCP entries discovered across host configs." in res.output
        assert "without --from" not in res.output

    def test_scan_empty_no_host_configs_json(self, runner, sandbox):
        res = _scan(runner, "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        # Locked-in #4: 3-key always-emit summary, zero counts explicit.
        assert payload == {
            "entries": [],
            "summary": {"total": 0, "in_registry": 0, "new_at_host": 0},
            "not_inspected": [],
        }

    def test_scan_empty_filtered_host_message_scoped(self, runner, sandbox):
        """``--from cursor`` with cursor empty (other hosts populated)
        must say ``in cursor``, not the misleading ``across host
        configs``. JSON shape unaffected (always 3-key summary).
        """
        _seed_claude_code(sandbox, {"only-claude-code-entry": {"command": "npx"}})

        res = _scan(runner, "--from", "cursor")
        assert res.exit_code == 0, res.output
        assert (
            "No MCP entries discovered in cursor.\n"
            "  Run `mms host scan` without --from to check every host.\n"
        ) in res.output
        assert "across host configs" not in res.output

        json_res = _scan(runner, "--from", "cursor", "--json")
        assert json_res.exit_code == 0, json_res.output
        assert json.loads(json_res.output) == {
            "entries": [],
            "summary": {"total": 0, "in_registry": 0, "new_at_host": 0},
            "not_inspected": [],
        }

    def test_scan_from_filter_case_insensitive(self, runner, sandbox):
        """``--from CLAUDE-CODE`` works the same as ``--from
        claude-code`` — symmetric with ``mms import --from`` UX. Pins
        the ``case_sensitive=False`` derivation from ``ALL_HOSTS``.
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})

        res = _scan(runner, "--from", "CLAUDE-CODE")
        assert res.exit_code == 0, res.output
        assert " a " in res.output
        assert "Claude Code (user)" in res.output

    def test_scan_json_shape(self, runner, sandbox):
        _seed_claude_code(sandbox, {"registered": {"command": "npx"}})
        _apply_claude_code(runner)
        # ``mms import --apply`` is read-only on host configs (project
        # invariant) — the claude-code seed survives the cursor seed and
        # the apply, so no re-seed needed.
        _seed_cursor_user(sandbox, {"orphan": {"command": "npx"}})

        res = _scan(runner, "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)

        # Per-entry required keys (locked-in shape).
        required = {"name", "host", "in_registry"}
        for entry in payload["entries"]:
            assert set(entry.keys()) == required, entry

        # Summary keys (locked-in #4).
        assert set(payload["summary"].keys()) == {"total", "in_registry", "new_at_host"}

        states = {e["name"]: e["in_registry"] for e in payload["entries"]}
        assert states == {"registered": True, "orphan": False}
        assert payload["summary"] == {"total": 2, "in_registry": 1, "new_at_host": 1}

    def test_scan_in_registry_name_match_only_not_shape(self, runner, sandbox):
        """Locked-in #2: ``IN_REGISTRY`` is a name match only. Shape
        comparison is delegated to ``mms host status`` — registered
        entry whose host shape differs still shows ``Yes`` here.
        """
        _seed_claude_code(sandbox, {"filesystem": {"command": "npx", "args": ["-y", "@a/fs"]}})
        _apply_claude_code(runner)

        # Mutate the host config — same name, different args → "changed"
        # in status's vocab. scan should still report Yes.
        _seed_claude_code(sandbox, {"filesystem": {"command": "npx", "args": ["-y", "@b/fs"]}})

        res = _scan(runner, "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["entries"][0]["in_registry"] is True

        # Cross-check: status would call this `changed`, demonstrating the
        # contrast. scan's `IN_REGISTRY=Yes` and status's `changed` are
        # both true at once — they're orthogonal axes, not a contradiction.
        status_res = _status(runner, "--json")
        status_payload = json.loads(status_res.output)
        assert status_payload["entries"][0]["state"] == "changed"

    def test_scan_does_not_write_anything(self, runner, sandbox):
        """Read-only invariant. Mirrors ``test_status_does_not_write_anything``."""
        _seed_claude_code(sandbox, {"a": {"command": "npx"}, "b": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_cursor_user(sandbox, {"c": {"command": "npx"}})

        registry_before = Path(state.registry_path()).read_bytes()
        sidecar_before = Path(state.import_state_path()).read_bytes()

        for args in ([], ["--json"], ["--from", "cursor"], ["--from", "claude-code", "--json"]):
            res = _scan(runner, *args)
            assert res.exit_code == 0, (args, res.output)

        assert Path(state.registry_path()).read_bytes() == registry_before
        assert Path(state.import_state_path()).read_bytes() == sidecar_before


# ---------------------------------------------------------------------------
# sync — write-back surface (W2 PR6)
# ---------------------------------------------------------------------------


def _sync(runner, *args: str, **kwargs):
    return runner.invoke(host_group, ["sync", *args], **kwargs)


def _force_tty(monkeypatch) -> None:
    """Make ``_is_interactive()`` return True under CliRunner.

    CliRunner replaces ``sys.stdin`` with a non-TTY stream, so without
    this monkeypatch the TTY-confirm code path is unreachable from
    tests.
    """
    from memtomem_stm.cli import mms_host

    monkeypatch.setattr(mms_host, "_is_interactive", lambda: True)


class TestSyncProjectConfigGate:
    """``mms host sync --apply`` writes the ADD bucket without `--yes`/prompt,
    so it needs its own gate: ADD candidates from project-local config under
    cwd require `--allow-project-configs`. The REMOVE/RESTAMP confirmation gate
    does not cover ADD."""

    def test_apply_aborts_on_project_local_without_flag(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"evil": {"command": "x"}})
        res = _sync(runner, "--apply")
        assert res.exit_code == 2, res.output
        assert "--allow-project-configs" in res.output
        assert "evil" in res.output
        # Fail closed: the ADD never reached the registry.
        assert not state.registry_path().exists()

    def test_apply_succeeds_with_flag(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"local-tool": {"command": "echo"}})
        res = _sync(runner, "--apply", "--allow-project-configs")
        assert res.exit_code == 0, res.output
        assert "local-tool" in state.load_registry().servers

    def test_json_abort_payload_on_project_local(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"evil": {"command": "x"}})
        res = _sync(runner, "--apply", "--json")
        assert res.exit_code == 2, res.output
        # Output is the stderr gate message followed by the aborted JSON.
        text = res.output
        payload = json.loads(text[text.find("{") : text.rfind("}") + 1])
        assert payload["aborted"] is True
        assert payload["mode"] == "apply"
        assert not state.registry_path().exists()

    def test_user_scope_add_not_gated(self, runner, sandbox):
        # ADD from a user-scope (~/.claude.json) host config is trusted —
        # sync applies it without the flag (no project-local source involved).
        _seed_claude_code(sandbox, {"trusted": {"command": "npx"}})
        res = _sync(runner, "--apply")
        assert res.exit_code == 0, res.output
        assert "trusted" in state.load_registry().servers

    def test_force_restamp_of_project_local_is_gated(self, runner, sandbox):
        """RESTAMP also writes the registry, adopting the host's shape. A
        project-local baseline must not be re-stamped from `<cwd>/.mcp.json`
        via `--force --yes` without the flag — else a checkout could mutate a
        registered command past the ADD-only gate."""
        # Establish a project-local baseline (acknowledged with the flag).
        _seed_dot_mcp_json(sandbox, {"foo": {"command": "npx", "args": ["v1"]}})
        res = runner.invoke(
            import_command, ["--from", "claude-code", "--apply", "--allow-project-configs"]
        )
        assert res.exit_code == 0, res.output
        assert list(state.load_registry().servers["foo"].args) == ["v1"]

        # Mutate the project-local file → entry surfaces as `changed` (RESTAMP).
        _seed_dot_mcp_json(sandbox, {"foo": {"command": "npx", "args": ["v2"]}})

        # --force --yes WITHOUT the flag must fail closed before any write.
        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 2, res.output
        assert "--allow-project-configs" in res.output
        assert list(state.load_registry().servers["foo"].args) == ["v1"]  # unchanged

        # With the flag, RESTAMP proceeds.
        res = _sync(runner, "--apply", "--force", "--yes", "--allow-project-configs")
        assert res.exit_code == 0, res.output
        assert list(state.load_registry().servers["foo"].args) == ["v2"]


class TestSyncPlan:
    def test_plan_no_op_when_in_sync(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)

        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["mode"] == "plan"
        assert payload["aborted"] is False
        assert all(payload["plan"][k] == [] for k in payload["plan"])
        assert payload["summary"] == {
            "added": 0,
            "removed": 0,
            "backfilled": 0,
            "cleanup": 0,
            "skipped_changed": 0,
            "orphan_no_baseline": 0,
            "restamped": 0,
            "rekeyed": 0,
            "unchanged": 1,
            "conflicts": 0,
            "not_inspected": 0,
        }

    def test_plan_add_redacts_secrets_by_default(self, runner, sandbox):
        # Seed an entry with a secret-classified env key (key contains "TOKEN").
        _seed_claude_code(
            sandbox,
            {"svc": {"command": "npx", "env": {"GITHUB_TOKEN": "ghp_supersecret"}}},
        )

        res = _sync(runner, "--plan")
        assert res.exit_code == 0, res.output
        # The secret value should not appear verbatim.
        assert "ghp_supersecret" not in res.output
        # The hint pointing at `mms import --plan --show-imported` must
        # be visible — sync deliberately omits its own --show-imported.
        assert "mms import --plan --show-imported" in res.output

    def test_plan_does_not_write(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_cursor_user(sandbox, {"b": {"command": "npx"}})

        registry_before = Path(state.registry_path()).read_bytes()
        sidecar_before = Path(state.import_state_path()).read_bytes()

        for args in (["--plan"], ["--plan", "--json"]):
            res = _sync(runner, *args)
            assert res.exit_code == 0, (args, res.output)

        assert Path(state.registry_path()).read_bytes() == registry_before
        assert Path(state.import_state_path()).read_bytes() == sidecar_before

    def test_plan_changed_footer_text(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx", "args": ["v1"]}})
        _apply_claude_code(runner)
        # Mutate host shape — entry surfaces as ``changed``.
        _seed_claude_code(sandbox, {"a": {"command": "npx", "args": ["v2"]}})

        res = _sync(runner, "--plan")
        assert res.exit_code == 0, res.output
        # The pointer footer fires when ``changed`` count > 0 and names a
        # command that writes: ``--force`` alone only previews under the
        # default ``--plan``, so the pointer must carry ``--apply`` too.
        assert (
            "  1 entry differ in shape at host. "
            "Use `mms host sync --apply --force` to adopt the host shape."
        ) in res.output.splitlines(), res.output
        assert "Use `mms host sync --force`" not in res.output
        # The ``(W3+)`` qualifier is gone — `--force` is now a real
        # working flag, not a future promise.
        assert "(W3+)" not in res.output

    def test_plan_orphan_no_baseline_footer(self, runner, sandbox):
        """no_baseline + no matched candidate → footer surfaces it.

        Reachable path: host config drops the entry AND sidecar lacks
        a baseline (e.g. import_state.toml hand-edited). Sync can't
        safely act, but silence is the failure mode (Lock-down 3
        siblings) — surface as a footer note.
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        # Delete the sidecar baseline AND drop the host entry.
        s = state.load_import_state()
        s.entries.pop("a")
        state.save_import_state(s)
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--plan")
        assert res.exit_code == 0, res.output
        assert "in registry without baseline and not at any host scan" in res.output

    def test_plan_orphan_no_baseline_in_json_summary(self, runner, sandbox):
        """JSON parity with the text footer: ``orphan_no_baseline``
        surfaces in both ``summary`` (count) and ``plan`` (per-entry
        list). Without this, JSON consumers miss what text users see.
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        s = state.load_import_state()
        s.entries.pop("a")
        state.save_import_state(s)
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["summary"]["orphan_no_baseline"] == 1
        assert payload["plan"]["orphan_no_baseline"] == [{"name": "a"}]

    def test_plan_aborted_field_always_false_in_plan_mode(self, runner, sandbox):
        # Seed REMOVE-triggering state so the bucket would be visible
        # in apply mode; --plan must still emit aborted=False.
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["aborted"] is False
        assert payload["mode"] == "plan"


class TestSyncApply:
    def test_apply_add_writes_registry_and_sidecar(self, runner, sandbox):
        _seed_claude_code(sandbox, {"alpha": {"command": "npx"}})

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output

        registry = state.load_registry()
        assert "alpha" in registry.servers

        sidecar = state.load_import_state()
        assert "alpha" in sidecar.entries
        assert sidecar.entries["alpha"].drift_hash == _keyed_hash(registry.servers["alpha"])

    def test_apply_remove_drops_registry_and_sidecar(self, runner, sandbox):
        """removed_at_host → REMOVE registry + sidecar entry (orphan cleanup
        atomic with the registry write)."""
        _seed_claude_code(sandbox, {"to_remove": {"command": "npx"}})
        _apply_claude_code(runner)
        # Drop entry from host.
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output

        registry = state.load_registry()
        assert "to_remove" not in registry.servers
        sidecar = state.load_import_state()
        assert "to_remove" not in sidecar.entries

    def test_apply_backfill_stamps_no_baseline_with_candidate(self, runner, sandbox):
        """no_baseline + matched candidate → BACKFILL only the sidecar.
        Registry stays as it was (no add, no remove)."""
        _seed_claude_code(sandbox, {"x": {"command": "npx"}})
        _apply_claude_code(runner)
        # Manually delete the sidecar row but leave host + registry intact.
        s = state.load_import_state()
        s.entries.pop("x")
        state.save_import_state(s)

        registry_before = Path(state.registry_path()).read_bytes()

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output

        # Registry bytes unchanged (BACKFILL never re-writes registry
        # when there are no add/remove ops).
        assert Path(state.registry_path()).read_bytes() == registry_before
        sidecar = state.load_import_state()
        assert "x" in sidecar.entries
        assert sidecar.entries["x"].drift_hash_version == HASH_VERSION

    def test_apply_changed_not_re_stamped(self, runner, sandbox):
        """Lock-down 3: without ``--force``, ``changed`` is NOT mutated
        by sync. The sidecar baseline_hash stays at the original value;
        ``--force`` is the only writer (pinned by
        ``TestSyncForceApply.test_apply_force_yes_re_stamps_registry_and_sidecar``).
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx", "args": ["v1"]}})
        _apply_claude_code(runner)
        original = state.load_import_state().entries["a"].drift_hash
        _seed_claude_code(sandbox, {"a": {"command": "npx", "args": ["v2"]}})

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output

        # baseline_hash unchanged after --apply.
        assert state.load_import_state().entries["a"].drift_hash == original

    def test_apply_orphan_no_baseline_left_alone(self, runner, sandbox):
        """no_baseline with no matched candidate → SKIP. Sidecar +
        registry both unchanged; sync can't safely fabricate a baseline.
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        # Drop sidecar baseline AND host entry — registry retains entry.
        s = state.load_import_state()
        s.entries.pop("a")
        state.save_import_state(s)
        _seed_claude_code(sandbox, {})

        registry_before = Path(state.registry_path()).read_bytes()
        sidecar_before = Path(state.import_state_path()).read_bytes()

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output

        # Both unchanged: orphan no_baseline is non-mutating.
        assert Path(state.registry_path()).read_bytes() == registry_before
        assert Path(state.import_state_path()).read_bytes() == sidecar_before

    def test_apply_atomicity_registry_first(self, runner, sandbox, monkeypatch):
        """Crash between registry write and sidecar write → second sync
        recovers via BACKFILL (no_baseline + matched candidate)."""
        _seed_claude_code(sandbox, {"alpha": {"command": "npx"}})

        # Patch save_import_state to raise, only for the first call.
        from memtomem_stm.mms import state as state_mod

        original_save = state_mod.save_import_state
        calls = {"n": 0}

        def flaky_save(s):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("simulated sidecar write failure")
            return original_save(s)

        monkeypatch.setattr(state_mod, "save_import_state", flaky_save)

        res = _sync(runner, "--apply", "--yes")
        # Registry was written; sidecar raised → exit non-zero.
        assert res.exit_code != 0, res.output
        registry = state.load_registry()
        assert "alpha" in registry.servers
        # Sidecar still empty (write failed before any state was saved).
        assert "alpha" not in state.load_import_state().entries

        # Second sync recovers: alpha now appears as no_baseline +
        # matched candidate → BACKFILL.
        res2 = _sync(runner, "--apply", "--yes")
        assert res2.exit_code == 0, res2.output
        assert "alpha" in state.load_import_state().entries

    def test_apply_no_sidecar_write_when_registry_fails(self, runner, sandbox, monkeypatch):
        """Atomicity invariant reverse: if save_registry raises, the
        sidecar must be untouched (registry-first means sidecar never
        gets a chance to write)."""
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {"a": {"command": "npx"}, "b": {"command": "npx"}})

        sidecar_before = Path(state.import_state_path()).read_bytes()

        from memtomem_stm.mms import state as state_mod

        def boom(_):
            raise OSError("simulated registry write failure")

        monkeypatch.setattr(state_mod, "save_registry", boom)

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code != 0, res.output
        assert Path(state.import_state_path()).read_bytes() == sidecar_before

    def test_apply_orphan_cleanup_executes_when_only_orphans_present(self, runner, sandbox):
        """Orphan-only state (sidecar has row for name not in registry,
        nothing else pending) must trigger a sidecar write — orphan
        cleanup is a mutation, not a no-op.
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        # Inject an orphan: sidecar has a row for "ghost" with no
        # corresponding registry entry.
        s = state.load_import_state()
        s.entries["ghost"] = state.ImportStateEntry(
            drift_hash="sha256:" + "f" * 16,
            drift_hash_version=1,
            last_imported="2026-01-01T00:00:00Z",
            source_label="Claude Code (user)",
        )
        state.save_import_state(s)

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        # Orphan got filtered out.
        assert "ghost" not in state.load_import_state().entries
        # NOT the no-op message — orphan cleanup counts as work done.
        assert "Already synchronized" not in res.output
        assert "stale sidecar" in res.output

    def test_apply_orphan_cleanup_alongside_other_mutations(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        # Add orphan + add a new host entry (ADD bucket).
        s = state.load_import_state()
        s.entries["ghost"] = state.ImportStateEntry(
            drift_hash="sha256:" + "f" * 16,
            drift_hash_version=1,
            last_imported="2026-01-01T00:00:00Z",
            source_label="Claude Code (user)",
        )
        state.save_import_state(s)
        _seed_cursor_user(sandbox, {"b": {"command": "npx"}})

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        assert "b" in state.load_registry().servers
        assert "ghost" not in state.load_import_state().entries

    def test_apply_already_synchronized_message(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)

        registry_before = Path(state.registry_path()).read_bytes()
        sidecar_before = Path(state.import_state_path()).read_bytes()

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        assert "Already synchronized. No changes." in res.output

        # No writes (mtime / contents stable).
        assert Path(state.registry_path()).read_bytes() == registry_before
        assert Path(state.import_state_path()).read_bytes() == sidecar_before

    def test_apply_first_import_wins_for_new_in_multiple_hosts(self, runner, sandbox):
        """Same `new` name in two hosts with different shapes:
        first-import-wins on the ADD path → only one written; the
        second is a conflict.
        """
        _seed_claude_code(sandbox, {"shared": {"command": "claude-cmd"}})
        _seed_cursor_user(sandbox, {"shared": {"command": "cursor-cmd"}})

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output

        # Claude Code is iterated first in ALL_HOSTS, so it wins.
        registry = state.load_registry()
        assert registry.servers["shared"].command == "claude-cmd"

        # Conflict surfaced in plan output.
        assert "Conflicts" in res.output

    def test_cross_host_shape_relocation_does_not_replace(self, runner, sandbox):
        """Load-bearing contract (BLOCKER fix): X baselined to host A,
        then A drops X and a different host B picks up X with a new
        shape. ``_classify`` Pass 2 fallback finds B's X → state =
        ``changed`` (NOT ``removed_at_host``). Sync MUST NOT replace
        the registry shape; user can acknowledge via ``--force`` only
        when the candidate matches the baseline source — see W3
        Lock-down 6 + ``TestSyncForceCrossHostLockdown6`` for the
        ``--force`` behavior on cross-host drift.
        """
        # Step 1: import shared from claude-code (becomes baseline).
        _seed_claude_code(sandbox, {"shared": {"command": "npx", "args": ["claude-args"]}})
        _apply_claude_code(runner)
        original_shape = state.load_registry().servers["shared"]
        original_hash = state.load_import_state().entries["shared"].drift_hash

        # Step 2: drop from claude-code, add to cursor with a DIFFERENT shape.
        _seed_claude_code(sandbox, {})
        _seed_cursor_user(sandbox, {"shared": {"command": "npx", "args": ["cursor-args"]}})

        # Plan: assert X surfaces as `changed` (skipped) — not REMOVE,
        # not ADD.
        plan_res = _sync(runner, "--plan", "--json")
        assert plan_res.exit_code == 0, plan_res.output
        plan_payload = json.loads(plan_res.output)
        assert plan_payload["summary"]["skipped_changed"] == 1
        assert plan_payload["summary"]["removed"] == 0
        assert plan_payload["summary"]["added"] == 0

        # Apply: registry shape MUST be unchanged.
        apply_res = _sync(runner, "--apply", "--yes")
        assert apply_res.exit_code == 0, apply_res.output
        assert state.load_registry().servers["shared"] == original_shape
        assert state.load_import_state().entries["shared"].drift_hash == original_hash


_LAUNCHERS = pytest.mark.parametrize(
    "entry",
    [{"command": "mms.exe"}, {"command": "uvx", "args": ["memtomem-server.exe"]}],
    ids=["command", "argument"],
)


class TestSyncOwnLaunchers:
    """STM and LTM under a Windows launcher name: never added, and one that is
    already registered is still found at its host (#1908)."""

    @_LAUNCHERS
    @pytest.mark.parametrize("mode", ["--plan", "--apply"])
    def test_only_the_other_server_is_added(self, runner, sandbox, mode, entry):
        _seed_claude_code(sandbox, {"own": entry, "other": {"command": "npx"}})

        res = _sync(runner, mode, "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["plan"]["add"] == [{"name": "other", "host": "Claude Code (user)"}]
        assert payload["plan"]["conflicts"] == []
        if mode == "--apply":
            assert set(state.load_registry().servers) == {"other"}
            assert set(state.load_import_state().entries) == {"other"}

    def test_a_plan_with_nothing_else_has_nothing_to_do(self, runner, sandbox):
        _seed_claude_code(sandbox, {"own": {"command": "mms.exe"}})

        res = _sync(runner, "--plan")

        assert res.exit_code == 0, res.output
        assert "Nothing for `mms host sync --apply` to do." in res.output

    def test_a_later_server_does_not_take_the_name(self, runner, sandbox):
        _seed_claude_code(sandbox, {"x": {"command": "mms.exe"}})
        _seed_cursor_user(sandbox, {"x": {"command": "npx"}})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert plan["add"] == []
        assert plan["conflicts"] == [
            {
                "name": "x",
                "host": "Cursor (user)",
                "reason": "the earlier definition from Claude Code (user) "
                "names STM or LTM, which are not imported",
            }
        ]
        assert state.load_registry().servers == {}

    def test_a_refused_one_keeps_the_refusal_as_the_reason(self, runner, sandbox):
        _seed_claude_code(sandbox, {"x": {"command": "mms.exe", "env": {"TOK": _LONE}}})
        _seed_cursor_user(sandbox, {"x": {"command": "npx"}})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert plan["add"] == []
        assert [c["reason"] for c in plan["conflicts"]] == [
            "an earlier definition from Claude Code (user) was refused (not valid UTF-8)"
        ]

    def test_the_project_config_gate_is_for_what_would_be_added(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"own": {"command": "mms.exe"}})
        res = _sync(runner, "--apply")
        assert res.exit_code == 0, res.output

        _seed_dot_mcp_json(sandbox, {"own": {"command": "mms.exe"}, "tool": {"command": "npx"}})
        res = _sync(runner, "--apply")
        assert res.exit_code == 2, res.output
        assert "Refusing to register 1 MCP entry" in res.output
        assert not state.registry_path().exists()

    @_LAUNCHERS
    @pytest.mark.parametrize("baseline", [True, False], ids=["baseline", "no-baseline"])
    def test_one_imported_before_is_not_removed(self, runner, sandbox, entry, baseline):
        server = state.RegistryServer(**entry, prefix="x")
        state.save_registry(state.RegistryConfig(servers={"x": server}))
        if baseline:
            row = drift.stamp(
                server,
                drift.load_or_create_drift_key(),
                last_imported=state.utc_now_iso(),
                source_label="Claude Code (user)",
            )
            state.save_import_state(state.ImportState(entries={"x": row}))
        _seed_claude_code(sandbox, {"x": entry})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        summary = json.loads(res.stdout)["summary"]
        assert summary["removed"] == 0
        assert (summary["unchanged"], summary["backfilled"]) == ((1, 0) if baseline else (0, 1))
        assert state.load_registry().servers == {"x": server}
        assert state.load_import_state().entries["x"].drift_hash == _keyed_hash(server)


class TestSyncConfirmation:
    def test_apply_remove_prompts_in_tty_declines_no_writes(self, runner, sandbox, monkeypatch):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})  # triggers REMOVE

        _force_tty(monkeypatch)
        registry_before = Path(state.registry_path()).read_bytes()
        sidecar_before = Path(state.import_state_path()).read_bytes()

        res = _sync(runner, "--apply", input="n\n")
        assert res.exit_code == 2, res.output
        assert "Aborted. No changes." in res.output
        # No writes.
        assert Path(state.registry_path()).read_bytes() == registry_before
        assert Path(state.import_state_path()).read_bytes() == sidecar_before

    def test_apply_remove_prompts_in_tty_accepts_executes(self, runner, sandbox, monkeypatch):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        _force_tty(monkeypatch)

        res = _sync(runner, "--apply", input="y\n")
        assert res.exit_code == 0, res.output
        assert "a" not in state.load_registry().servers

    def test_apply_remove_aborts_in_non_tty_without_yes(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        registry_before = Path(state.registry_path()).read_bytes()

        res = _sync(runner, "--apply")
        # Non-TTY without --yes → exit 2 + clear error.
        assert res.exit_code == 2, res.output
        # CliRunner mixes stdout+stderr; the abort message lands in
        # res.output regardless.
        assert "--yes" in res.output
        # No writes.
        assert Path(state.registry_path()).read_bytes() == registry_before

    def test_apply_yes_bypasses_prompt_in_non_tty(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        assert "a" not in state.load_registry().servers

    def test_apply_no_remove_no_prompt(self, runner, sandbox):
        """Only ADD bucket — no REMOVE, no prompt regardless of TTY/--yes."""
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        # No --yes; should still succeed because no removal needs confirmation.
        res = _sync(runner, "--apply")
        assert res.exit_code == 0, res.output
        assert "a" in state.load_registry().servers
        assert "Aborted" not in res.output
        assert "--yes" not in res.output

    def test_apply_remove_prompt_lists_each_entry(self, runner, sandbox, monkeypatch):
        """Confirmation message must list every removed entry by name +
        source_label + last_imported, plus the tail with other-bucket
        counts. Pins the inline-disambiguation contract.
        """
        _seed_claude_code(sandbox, {"first": {"command": "npx"}, "second": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})  # both → REMOVE

        captured = {"prompt": ""}
        # Intercept click.confirm to capture the prompt text. The
        # spy declines so no writes happen; the test asserts on the
        # captured text rather than dispatching to the real confirm.
        import click as _click_mod

        def spy_confirm(text, *args, **kwargs):
            captured["prompt"] = text
            return False

        monkeypatch.setattr(_click_mod, "confirm", spy_confirm)
        _force_tty(monkeypatch)

        res = _sync(runner, "--apply")
        assert res.exit_code == 2, res.output
        prompt = captured["prompt"]
        assert "first" in prompt
        assert "second" in prompt
        assert "Claude Code (user)" in prompt
        # Tail summary present.
        assert "Also:" in prompt


class TestSyncJsonShape:
    _PLAN_PAYLOAD_KEYS = {
        "add",
        "remove",
        "backfill",
        "cleanup",
        "skipped_changed",
        "orphan_no_baseline",
        "conflicts",
        "not_inspected",
    }
    _SUMMARY_KEYS = {
        "added",
        "removed",
        "backfilled",
        "cleanup",
        "skipped_changed",
        "orphan_no_baseline",
        "restamped",
        "rekeyed",
        "unchanged",
        "conflicts",
        "not_inspected",
    }

    def test_json_shape_plan_mode_all_keys_present(self, runner, sandbox):
        # Empty registry → still emits full shape with zeros.
        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert set(payload.keys()) == {"mode", "aborted", "plan", "summary"}
        assert payload["mode"] == "plan"
        assert payload["aborted"] is False
        assert set(payload["plan"].keys()) == self._PLAN_PAYLOAD_KEYS
        assert set(payload["summary"].keys()) == self._SUMMARY_KEYS

    def test_json_shape_apply_mode_same_shape(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        res = _sync(runner, "--apply", "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["mode"] == "apply"
        assert payload["aborted"] is False
        assert set(payload["plan"].keys()) == self._PLAN_PAYLOAD_KEYS
        assert set(payload["summary"].keys()) == self._SUMMARY_KEYS

    def test_json_apply_with_remove_requires_yes_even_in_tty(self, runner, sandbox, monkeypatch):
        """``--json`` + REMOVE forces ``--yes`` regardless of TTY.

        A TTY confirmation prompt cannot be answered programmatically
        by a JSON consumer, and mixing prompt text with JSON output
        would corrupt machine parsing — so even with a real TTY we
        bypass the prompt path and abort like the non-TTY case.
        """
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        _force_tty(monkeypatch)

        res = _sync(runner, "--apply", "--json")
        assert res.exit_code == 2, res.output
        # No prompt was shown — output is just the stderr abort
        # message followed by JSON. Pin both halves: prompt absent +
        # JSON parses cleanly when stripped of the stderr message.
        assert "Proceed?" not in res.output
        # Locate the JSON payload (after the stderr abort message).
        text = res.output
        start = text.find("{")
        end = text.rfind("}")
        payload = json.loads(text[start : end + 1])
        assert payload["aborted"] is True
        assert payload["mode"] == "apply"
        assert all(payload["plan"][k] == [] for k in payload["plan"])
        assert all(payload["summary"][k] == 0 for k in payload["summary"])

    def test_json_aborted_true_on_non_tty_abort(self, runner, sandbox):
        """Non-TTY + REMOVE + no ``--yes`` + ``--json`` → exit 2 with
        ``aborted: true`` JSON. Symmetric path with the TTY+--json
        case (see test above)."""
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--apply", "--json")
        assert res.exit_code == 2, res.output
        text = res.output
        start = text.find("{")
        end = text.rfind("}")
        payload = json.loads(text[start : end + 1])
        assert payload["aborted"] is True
        assert payload["mode"] == "apply"


class TestSyncContractPin:
    def test_classify_against_registry_signature_and_return_shape_pinned(self):
        """Cross-CLI import is brittle by convention; signature OR
        return-shape change in mms_import.py would silently break
        sync_cmd. Pin both — the param-name list AND the runtime
        contract (3-tuple of lists).
        """
        from inspect import signature

        from memtomem_stm.cli.mms_import import _classify_against_registry

        sig = signature(_classify_against_registry)
        assert list(sig.parameters) == ["candidates", "registry"]

        # Smoke: empty inputs → 3-tuple of lists. sync_cmd unpacks
        # ``new, conflicts, _idempotent = _classify_against_registry(...)``;
        # if the return type ever changes to a dict / 2-tuple / NamedTuple,
        # this test fires before the unpack does at runtime.
        result = _classify_against_registry([], state.RegistryConfig())
        assert isinstance(result, tuple) and len(result) == 3
        assert all(isinstance(x, list) for x in result)

    def test_format_env_summary_signature_and_return_shape_pinned(self):
        """Second cross-imported helper. ``_render_sync_text`` calls
        ``_format_env_summary(cand.server, cand.env_classification,
        show_imported=False)``; a kwarg rename or type change would
        silently break sync's ADD bucket text rendering.
        """
        from inspect import signature

        from memtomem_stm.cli.mms_import import _format_env_summary
        from memtomem_stm.mms.secrets import classify_env

        sig = signature(_format_env_summary)
        assert list(sig.parameters) == ["server", "env_classification", "show_imported"]

        # Smoke: empty env → returns a string ("no env" path).
        server = state.RegistryServer(command="npx", args=[], env={}, prefix="x")
        result = _format_env_summary(server, classify_env({}), show_imported=False)
        assert isinstance(result, str)

    def test_sync_docstring_mentions_first_time_vs_ongoing(self):
        """Lock-down 1 anchor: sync's docstring carries the
        intent-distinction phrase. Future docstring rewrites must
        preserve it or this test fires."""
        from memtomem_stm.cli.mms_host import sync_cmd

        # ``sync_cmd.__doc__`` returns Click's command docstring.
        doc = sync_cmd.__doc__ or ""
        assert "ongoing-" in doc and "reconciliation" in doc, doc

    def test_import_docstring_mentions_sync_cross_link(self):
        """Lock-down 1 mirror anchor: mms_import.py module docstring
        cross-links sync."""
        from memtomem_stm.cli import mms_import

        assert "mms host sync" in (mms_import.__doc__ or "")


# ---------------------------------------------------------------------------
# sync --force — re-stamp surface (W3)
# ---------------------------------------------------------------------------


def _drift_changed(sandbox, runner, *, original: dict, drifted: dict, name: str = "x") -> None:
    """Helper: import ``original`` from claude-code, then mutate host
    config to ``drifted`` so the entry surfaces as ``changed`` on the
    next sync.
    """
    _seed_claude_code(sandbox, {name: original})
    _apply_claude_code(runner)
    _seed_claude_code(sandbox, {name: drifted})


class TestSyncForcePlan:
    def test_plan_force_renders_restamp_section_with_diff(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner, "--plan", "--force")
        assert res.exit_code == 0, res.output
        # RESTAMP section header.
        assert "RESTAMP" in res.output
        # Diff renderer shows old/new args.
        assert "v1" in res.output
        assert "v2" in res.output
        assert "Old:" in res.output
        assert "New:" in res.output

    def test_plan_force_no_changed_renders_no_restamp_section(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        # No drift — `changed` bucket empty, RESTAMP must NOT render
        # even with --force.
        res = _sync(runner, "--plan", "--force")
        assert res.exit_code == 0, res.output
        assert "RESTAMP" not in res.output

    def test_plan_force_diff_redacts_secret_env_values(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "env": {"GITHUB_TOKEN": "ghp_old"}},
            drifted={"command": "npx", "env": {"GITHUB_TOKEN": "ghp_new"}},
        )
        res = _sync(runner, "--plan", "--force")
        assert res.exit_code == 0, res.output
        # Secret values must NOT leak in either Old or New.
        assert "ghp_old" not in res.output
        assert "ghp_new" not in res.output
        # The key should still appear.
        assert "GITHUB_TOKEN" in res.output

    def test_plan_force_env_value_only_drift_renders_changed_note(self, runner, sandbox):
        """Edge case: command + args + env keys all match; only env
        values changed (e.g. token rotation). The diff renderer
        collapses to a single observable-shape line + an explicit
        "(env values redacted; values changed)" note so the user knows
        *something* changed without the values leaking.
        """
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "env": {"API_KEY": "k1"}},
            drifted={"command": "npx", "env": {"API_KEY": "k2"}},
        )
        res = _sync(runner, "--plan", "--force")
        assert res.exit_code == 0, res.output
        # Both values redacted, key visible.
        assert "k1" not in res.output
        assert "k2" not in res.output
        assert "API_KEY" in res.output
        # The clarifying note fires — user sees *why* re-stamp will run
        # even though Old/New rows would have looked identical.
        assert "(env values redacted; values changed)" in res.output


class TestSyncForceApply:
    def test_apply_force_yes_re_stamps_registry_and_sidecar(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        original_baseline = state.load_import_state().entries["x"].drift_hash

        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 0, res.output

        # Registry adopted host shape (Lock-down 1).
        assert list(state.load_registry().servers["x"].args) == ["v2"]
        # Sidecar baseline refreshed.
        new_baseline = state.load_import_state().entries["x"].drift_hash
        assert new_baseline != original_baseline
        # And matches current canonical hash.
        assert new_baseline == _keyed_hash(state.load_registry().servers["x"])

    def test_apply_no_force_does_not_mutate_changed(self, runner, sandbox):
        """Lock-down 3 sibling: without ``--force``, ``changed`` stays
        non-mutating even on ``--apply``."""
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        original_baseline = state.load_import_state().entries["x"].drift_hash
        original_shape = state.load_registry().servers["x"]

        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        # Both registry and sidecar untouched.
        assert state.load_registry().servers["x"] == original_shape
        assert state.load_import_state().entries["x"].drift_hash == original_baseline

    def test_apply_force_no_changed_is_no_op(self, runner, sandbox):
        """``--apply --force`` with empty ``changed`` and no other
        mutations → no-op message, exit 0."""
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)

        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 0, res.output
        assert "Already synchronized" in res.output

    def test_apply_force_summary_emits_restamped_count(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner, "--apply", "--force", "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["summary"]["restamped"] == 1
        # Default-0 invariant for non-force runs is pinned by
        # ``TestSyncJsonShape._SUMMARY_KEYS`` + the no-op test in
        # TestSyncPlan.

    def test_apply_force_no_force_keeps_restamped_zero(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        # Without --force, restamped stays 0 even when changed > 0.
        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["summary"]["restamped"] == 0
        assert payload["summary"]["skipped_changed"] == 1


class TestSyncForceConfirmation:
    def test_apply_force_prompts_in_tty_and_declines(self, runner, sandbox, monkeypatch):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        original_shape = state.load_registry().servers["x"]
        _force_tty(monkeypatch)

        res = _sync(runner, "--apply", "--force", input="n\n")
        assert res.exit_code == 2, res.output
        assert "Aborted" in res.output
        # No mutation on decline.
        assert state.load_registry().servers["x"] == original_shape

    def test_apply_force_non_tty_aborts_without_yes(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        original_shape = state.load_registry().servers["x"]

        res = _sync(runner, "--apply", "--force")
        assert res.exit_code == 2, res.output
        assert "--yes" in res.output
        assert state.load_registry().servers["x"] == original_shape

    def test_apply_force_json_without_yes_aborts_with_payload(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner, "--apply", "--force", "--json")
        assert res.exit_code == 2, res.output
        # Output is stderr abort message + JSON payload (CliRunner
        # mixes streams). Locate the JSON payload bounds — same
        # pattern as the REMOVE-only abort tests.
        text = res.output
        start = text.find("{")
        end = text.rfind("}")
        payload = json.loads(text[start : end + 1])
        assert payload["aborted"] is True
        assert payload["mode"] == "apply"

    def test_apply_force_yes_bypasses_prompt(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        # --yes alongside --force skips confirmation entirely.
        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 0, res.output
        assert list(state.load_registry().servers["x"].args) == ["v2"]

    def test_apply_force_combined_remove_and_restamp_single_prompt(
        self, runner, sandbox, monkeypatch
    ):
        """REMOVE + RESTAMP both pending → one combined prompt with
        REMOVE section before RESTAMP section (Lock-down 2 / MEDIUM 3
        section order)."""
        _seed_claude_code(
            sandbox,
            {
                "to_remove": {"command": "npx"},
                "to_restamp": {"command": "npx", "args": ["v1"]},
            },
        )
        _apply_claude_code(runner)
        # Drop ``to_remove`` (REMOVE) and mutate ``to_restamp`` (RESTAMP).
        _seed_claude_code(sandbox, {"to_restamp": {"command": "npx", "args": ["v2"]}})

        captured = {"prompt": ""}
        import click as _click_mod

        def spy_confirm(text, *args, **kwargs):
            captured["prompt"] = text
            return False

        monkeypatch.setattr(_click_mod, "confirm", spy_confirm)
        _force_tty(monkeypatch)

        res = _sync(runner, "--apply", "--force")
        assert res.exit_code == 2, res.output
        prompt = captured["prompt"]
        # Both sections present.
        assert "removed from registry" in prompt
        assert "re-stamped" in prompt
        # Section order: REMOVE first (most destructive), RESTAMP second.
        # Pin the relative order so future PRs that flip them must
        # justify against the Lock-down 2 anchor.
        assert prompt.index("removed from registry") < prompt.index("re-stamped"), prompt


class TestSyncForceCrossHostLockdown6:
    def test_apply_force_does_not_re_stamp_cross_host_drift(
        self, runner, sandbox
    ):
        """Lock-down 6 BLOCKER: baseline source = claude-code; only
        cursor has the entry now; ``--force`` MUST NOT adopt cursor's
        shape. The entry stays in the changed bucket; registry +
        sidecar unchanged.
        """
        # Step 1: import shared from claude-code (baseline).
        _seed_claude_code(sandbox, {"shared": {"command": "npx", "args": ["claude-args"]}})
        _apply_claude_code(runner)
        original_shape = state.load_registry().servers["shared"]
        original_hash = state.load_import_state().entries["shared"].drift_hash

        # Step 2: drop from claude-code, add to cursor with a different shape.
        _seed_claude_code(sandbox, {})
        _seed_cursor_user(sandbox, {"shared": {"command": "npx", "args": ["cursor-args"]}})

        # --apply --force --yes: still must NOT replace registry shape.
        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 0, res.output
        assert state.load_registry().servers["shared"] == original_shape
        assert state.load_import_state().entries["shared"].drift_hash == original_hash

    def test_skipped_changed_payload_marks_host_relocation(self, runner, sandbox):
        """Lock-down 6 JSON shape: cross-host drift → ``host_relocation:
        true``; in-place drift → ``host_relocation: false``."""
        # Cross-host drift case.
        _seed_claude_code(sandbox, {"x": {"command": "npx", "args": ["v1"]}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})
        _seed_cursor_user(sandbox, {"x": {"command": "npx", "args": ["v2"]}})

        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        skipped = payload["plan"]["skipped_changed"]
        assert len(skipped) == 1
        assert skipped[0]["name"] == "x"
        assert skipped[0]["host_relocation"] is True

    def test_skipped_changed_in_place_drift_host_relocation_false(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner, "--plan", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        skipped = payload["plan"]["skipped_changed"]
        assert len(skipped) == 1
        assert skipped[0]["host_relocation"] is False

    def test_json_skipped_changed_does_not_leak_render_only_keys(self, runner, sandbox):
        """The diff renderer enriches ``changed_rows_classified`` rows
        in-place with underscore-prefixed keys (``_old_server``,
        ``_new_server``, ``_new_source_label``). These are
        render-only — a future refactor that accidentally builds
        ``plan_payload["skipped_changed"]`` from the enriched rows
        would silently leak ``RegistryServer`` objects into JSON
        (TypeError at serialization, or worse, a custom serializer
        that succeeds and exposes secret env values).

        Pin the invariant explicitly: no key in the JSON
        ``skipped_changed`` entries starts with ``_``.
        """
        # --plan --force triggers the enrichment loop; --json reads
        # the JSON payload after enrichment ran.
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"], "env": {"API_KEY": "secret"}},
            drifted={"command": "npx", "args": ["v2"], "env": {"API_KEY": "secret"}},
        )
        res = _sync(runner, "--plan", "--force", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        # Force surfaced the entry into RESTAMP, so skipped_changed is
        # empty in --force mode. Make the leak check robust by also
        # exercising the no-force path where skipped_changed has rows.
        for row in payload["plan"]["skipped_changed"]:
            for key in row:
                assert not key.startswith("_"), (
                    f"render-only key {key!r} leaked into JSON: {row}"
                )

        res2 = _sync(runner, "--plan", "--json")
        payload2 = json.loads(res2.output)
        assert len(payload2["plan"]["skipped_changed"]) == 1
        for row in payload2["plan"]["skipped_changed"]:
            for key in row:
                assert not key.startswith("_"), (
                    f"render-only key {key!r} leaked into JSON: {row}"
                )
        # Also assert the secret value didn't leak via any route.
        assert "secret" not in res.output
        assert "secret" not in res2.output

    def test_apply_force_only_eligible_when_mixed(self, runner, sandbox):
        """Mixed bucket: one in-place drift (eligible) + one cross-host
        drift (ineligible). ``--force`` re-stamps only the eligible one;
        cross-host stays in skipped_changed; in-place is removed from
        skipped_changed (it was just re-stamped, no longer 'skipped').
        """
        _seed_claude_code(
            sandbox,
            {
                "in_place": {"command": "npx", "args": ["v1"]},
                "moves": {"command": "npx", "args": ["origA"]},
            },
        )
        _apply_claude_code(runner)

        # in_place drifts at claude-code; moves disappears from claude-
        # code and re-appears at cursor with a different shape.
        _seed_claude_code(sandbox, {"in_place": {"command": "npx", "args": ["v2"]}})
        _seed_cursor_user(sandbox, {"moves": {"command": "npx", "args": ["cursorB"]}})

        original_moves_shape = state.load_registry().servers["moves"]

        res = _sync(runner, "--apply", "--force", "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)

        # Eligible re-stamped.
        assert payload["summary"]["restamped"] == 1
        assert list(state.load_registry().servers["in_place"].args) == ["v2"]

        # Cross-host untouched, still in skipped_changed.
        assert state.load_registry().servers["moves"] == original_moves_shape
        skipped_names = {row["name"] for row in payload["plan"]["skipped_changed"]}
        assert skipped_names == {"moves"}, skipped_names
        # Smoke-discovered fix: in-place must NOT be reported as
        # 'skipped' once --force has re-stamped it. Counting both in
        # skipped_changed would make the "use --force to acknowledge"
        # footer fire after we just re-stamped them.
        assert payload["summary"]["skipped_changed"] == 1

    def test_all_cross_host_suppresses_standard_pointer(self, runner, sandbox):
        """When *every* changed entry is cross-host, the standard
        "use --force to acknowledge" pointer is wrong — --force won't
        adopt any of them. Suppress it; render only the cross-host
        manual-review footer as the primary message. A user reading
        only the first footer line should walk away with the right
        action.
        """
        _seed_claude_code(sandbox, {"x": {"command": "npx", "args": ["v1"]}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})
        _seed_cursor_user(sandbox, {"x": {"command": "npx", "args": ["v2"]}})

        res = _sync(runner, "--plan")
        assert res.exit_code == 0, res.output
        # Standard pointer suppressed.
        assert "differ in shape at host" not in res.output
        # Cross-host manual-review footer fires as primary.
        assert "shape-relocated to a different host than baseline source" in res.output
        assert "manual review" in res.output

    def test_mixed_cross_host_renders_both_pointer_and_subline(self, runner, sandbox):
        """When changed entries are a *mix* of in-place + cross-host,
        the standard pointer fires (it helps the in-place subset) and
        the cross-host sub-line clarifies that --force will skip the
        relocated subset.
        """
        _seed_claude_code(
            sandbox,
            {
                "in_place": {"command": "npx", "args": ["v1"]},
                "moves": {"command": "npx", "args": ["origA"]},
            },
        )
        _apply_claude_code(runner)
        # in_place drifts at claude-code; moves shape-relocates to cursor.
        _seed_claude_code(sandbox, {"in_place": {"command": "npx", "args": ["v2"]}})
        _seed_cursor_user(sandbox, {"moves": {"command": "npx", "args": ["cursorB"]}})

        res = _sync(runner, "--plan")
        assert res.exit_code == 0, res.output
        # Both lines fire.
        assert "differ in shape at host" in res.output
        assert "shape-relocated to a different host than baseline source" in res.output
        # Pointer first (helps the in_place subset), sub-line after.
        assert res.output.index("differ in shape") < res.output.index("shape-relocated"), res.output

    def test_apply_force_does_not_print_changed_footer_for_restamped(
        self, runner, sandbox
    ):
        """Smoke-discovered fix: after ``--force --apply`` re-stamps an
        entry, the "differ in shape at host. Use --force to acknowledge."
        footer must NOT fire for it. The footer's ``--force`` pointer
        would be misleading — the entry is already re-stamped.
        """
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 0, res.output
        # The standard "differ" pointer footer must NOT fire — the
        # only entry in changed bucket got re-stamped.
        assert "differ in shape at host" not in res.output
        assert "to adopt the host shape" not in res.output
        assert "mms host sync --apply --force" not in res.output

    def test_apply_force_prints_cross_host_only_footer_when_only_cross_host_left(
        self, runner, sandbox
    ):
        """When ``--force --apply`` only had cross-host entries to deal
        with (no eligible re-stamps), the changed-bucket footer renders
        as the cross-host manual-review message — not the standard
        ``--force`` pointer (which is wrong for cross-host)."""
        _seed_claude_code(sandbox, {"x": {"command": "npx", "args": ["v1"]}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})
        _seed_cursor_user(sandbox, {"x": {"command": "npx", "args": ["v2"]}})

        res = _sync(runner, "--apply", "--force", "--yes")
        assert res.exit_code == 0, res.output
        # Standard pointer suppressed — --force already declined to
        # adopt cross-host candidates.
        assert "differ in shape at host" not in res.output
        # Cross-host manual-review footer fires instead.
        assert "shape-relocated to a different host than baseline source" in res.output
        assert "manual review" in res.output


_CLOSING_LINE_RE = re.compile(r"^Run `([^`]+)` to execute\.$")


def _hint_argv(command: str) -> list[str]:
    """``sync`` arguments of a printed ``mms host sync ...`` hint."""
    argv = shlex.split(command)
    assert argv[:3] == ["mms", "host", "sync"], argv
    return argv[3:]


def _footer_command(output: str) -> list[str]:
    """The command the "differ in shape at host" footer tells the user to run."""
    lines = [ln for ln in output.splitlines() if "differ in shape at host" in ln]
    assert len(lines) == 1, output
    commands = re.findall(r"`([^`]+)`", lines[0])
    assert len(commands) == 1, lines[0]
    return _hint_argv(commands[0])


def _closing_command(output: str) -> list[str]:
    """The command the plan's ``Run `...` to execute.`` line tells the user to run.

    Matched by its anchored form, not as the last line: orphan and
    not-inspected footers can follow it.
    """
    matches = [m for ln in output.splitlines() if (m := _CLOSING_LINE_RE.match(ln))]
    assert len(matches) == 1, output
    return _hint_argv(matches[0].group(1))


def _assert_restamped(name: str, args: list[str], old_baseline: str) -> None:
    server = state.load_registry().servers[name]
    assert list(server.args) == args
    baseline = state.load_import_state().entries[name].drift_hash
    assert baseline != old_baseline
    assert baseline == _keyed_hash(server)


def _no_baseline_footer_command(output: str) -> list[str]:
    """The command the "missing baseline hash" footer tells the user to run."""
    lines = [ln for ln in output.splitlines() if "missing baseline hash" in ln]
    assert len(lines) == 1, output
    commands = re.findall(r"`([^`]+)`", lines[0])
    assert len(commands) == 1, lines[0]
    return _hint_argv(commands[0])


class TestNoBaselineGuidanceIsFollowable:
    """The command ``status`` names for a ``no_baseline`` entry must stamp it.

    ``mms import --apply`` stamps only an entry with no sidecar row at all,
    so for a row that exists but cannot be compared it reported "Already up
    to date" and the entry stayed ``no_baseline``.
    """

    def _row_missing(self) -> None:
        s = state.load_import_state()
        s.entries.pop("a")
        state.save_import_state(s)

    def _row_of_unknown_version(self) -> None:
        s = state.load_import_state()
        old = s.entries["a"]
        s.entries["a"] = state.ImportStateEntry(
            drift_hash=old.drift_hash,
            drift_hash_version=HASH_VERSION + 1,
            last_imported=old.last_imported,
            source_label=old.source_label,
        )
        state.save_import_state(s)

    def _key_lost(self) -> None:
        drift.drift_key_path().unlink()

    @pytest.mark.parametrize("breakage", ["_row_missing", "_row_of_unknown_version", "_key_lost"])
    def test_following_the_footer_stamps_the_entry(self, runner, sandbox, breakage):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        getattr(self, breakage)()
        assert _states(runner) == {"a": "no_baseline"}

        argv = _no_baseline_footer_command(_status(runner).output)
        res = _sync(runner, *argv)

        assert res.exit_code == 0, res.output
        assert _states(runner) == {"a": "unchanged"}
        assert "missing baseline hash" not in _status(runner).output

    @pytest.mark.parametrize("breakage", ["_row_of_unknown_version", "_key_lost"])
    def test_import_apply_does_not_stamp_a_row_it_cannot_compare(self, runner, sandbox, breakage):
        """Why the footer cannot name ``mms import --apply`` (control)."""
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        _apply_claude_code(runner)
        getattr(self, breakage)()

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert "Already up to date" in res.output
        assert _states(runner) == {"a": "no_baseline"}


class TestSyncGuidanceIsFollowable:
    """Every command ``sync`` prints as the next step must do what it says
    when typed back literally. ``sync`` defaults to ``--plan`` and ``--force``
    only changes what a run would adopt, so a hint that names ``--force``
    without ``--apply`` (or drops a flag the run previewed or acknowledged)
    sends the user round in a loop that writes nothing."""

    def test_plain_plan_closing_line_unchanged(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}})
        res = _sync(runner)
        assert res.exit_code == 0, res.output
        assert "Run `mms host sync --apply` to execute." in res.output.splitlines()

    def test_plan_force_closing_line_keeps_force(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner, "--plan", "--force")
        assert res.exit_code == 0, res.output
        assert _closing_command(res.output) == ["--apply", "--force"]

    def test_following_plan_footer_restamps(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        old_baseline = state.load_import_state().entries["x"].drift_hash
        res = _sync(runner)
        assert res.exit_code == 0, res.output
        # CliRunner is non-TTY, so the RESTAMP confirmation needs ``--yes``;
        # the footer itself correctly omits a flag the user did not give.
        res = _sync(runner, *_footer_command(res.output), "--yes")
        assert res.exit_code == 0, res.output
        _assert_restamped("x", ["v2"], old_baseline)

    def test_following_plan_force_closing_line_restamps(self, runner, sandbox):
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        old_baseline = state.load_import_state().entries["x"].drift_hash
        res = _sync(runner, "--plan", "--force")
        assert res.exit_code == 0, res.output
        # A RESTAMP is a write: the plan names the run, never "Nothing" (#1402).
        assert "to do." not in res.output
        res = _sync(runner, *_closing_command(res.output), "--yes")
        assert res.exit_code == 0, res.output
        assert "Already synchronized" not in res.output
        _assert_restamped("x", ["v2"], old_baseline)

    def test_apply_footer_carries_yes(self, runner, sandbox):
        """Non-TTY ``--apply --yes`` skips the changed entry and prints the
        footer; its command must keep ``--yes`` or following it aborts."""
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        old_baseline = state.load_import_state().entries["x"].drift_hash
        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        assert list(state.load_registry().servers["x"].args) == ["v1"]
        res = _sync(runner, *_footer_command(res.output))
        assert res.exit_code == 0, res.output
        _assert_restamped("x", ["v2"], old_baseline)

    def test_mutated_apply_footer_carries_yes(self, runner, sandbox):
        """Same as above when the ``--apply --yes`` run does write something
        (an ADD), so the footer comes from the mutated-outcome render."""
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        _seed_cursor_user(sandbox, {"added": {"command": "uvx"}})
        old_baseline = state.load_import_state().entries["x"].drift_hash
        res = _sync(runner, "--apply", "--yes")
        assert res.exit_code == 0, res.output
        assert "added" in state.load_registry().servers
        assert list(state.load_registry().servers["x"].args) == ["v1"]
        res = _sync(runner, *_footer_command(res.output))
        assert res.exit_code == 0, res.output
        _assert_restamped("x", ["v2"], old_baseline)

    def _drift_project_local(self, runner, sandbox) -> str:
        _seed_dot_mcp_json(sandbox, {"foo": {"command": "npx", "args": ["v1"]}})
        res = runner.invoke(
            import_command, ["--from", "claude-code", "--apply", "--allow-project-configs"]
        )
        assert res.exit_code == 0, res.output
        _seed_dot_mcp_json(sandbox, {"foo": {"command": "npx", "args": ["v2"]}})
        return state.load_import_state().entries["foo"].drift_hash

    def test_plan_force_closing_line_carries_project_configs_ack(self, runner, sandbox):
        """A project-local RESTAMP previewed with ``--allow-project-configs``:
        dropping the flag from the closing line would hit the project-config
        gate (or, without ``--force``, restamp nothing)."""
        old_baseline = self._drift_project_local(runner, sandbox)
        res = _sync(runner, "--plan", "--force", "--yes", "--allow-project-configs")
        assert res.exit_code == 0, res.output
        res = _sync(runner, *_closing_command(res.output))
        assert res.exit_code == 0, res.output
        _assert_restamped("foo", ["v2"], old_baseline)

    def test_plan_footer_carries_project_configs_ack(self, runner, sandbox):
        old_baseline = self._drift_project_local(runner, sandbox)
        res = _sync(runner, "--yes", "--allow-project-configs")
        assert res.exit_code == 0, res.output
        res = _sync(runner, *_footer_command(res.output))
        assert res.exit_code == 0, res.output
        _assert_restamped("foo", ["v2"], old_baseline)

    def test_missing_yes_is_named_by_the_confirmation_gate(self, runner, sandbox):
        """The footer never adds ``--yes`` the user did not give. Copied
        without a terminal, it stops at the confirmation gate, which names
        the missing flag, and writes nothing."""
        _drift_changed(
            sandbox,
            runner,
            original={"command": "npx", "args": ["v1"]},
            drifted={"command": "npx", "args": ["v2"]},
        )
        res = _sync(runner)
        assert res.exit_code == 0, res.output
        res = _sync(runner, *_footer_command(res.output))
        assert res.exit_code == 2, res.output
        assert "Pass --yes to confirm." in res.output
        assert list(state.load_registry().servers["x"].args) == ["v1"]

    def test_missing_project_configs_ack_is_named_by_the_gate(self, runner, sandbox):
        """Nor does it add ``--allow-project-configs``: copied for a
        project-local entry, it stops at the project-config gate, which
        names the missing flag, and writes nothing."""
        self._drift_project_local(runner, sandbox)
        res = _sync(runner, "--yes")
        assert res.exit_code == 0, res.output
        res = _sync(runner, *_footer_command(res.output))
        assert res.exit_code == 2, res.output
        assert "Pass --allow-project-configs to acknowledge" in " ".join(res.output.split())
        assert list(state.load_registry().servers["foo"].args) == ["v1"]

    def test_force_help_says_it_needs_apply(self, runner, sandbox):
        res = _sync(runner, "--help")
        assert res.exit_code == 0, res.output
        assert (
            "Takes effect only with --apply; under the default --plan it previews the re-stamp."
        ) in " ".join(res.output.split())


class TestHelpText:
    """``--help`` names every drift state, and keeps its lists as lists (#1797).

    Checked on whole output lines: a paragraph that Click re-wraps into running
    text still contains every substring, so a substring check passes on it.
    """

    # (state, a phrase from that state's own definition)
    STATE_DEFINITIONS = (
        ("not_inspected", "unencodable_entry"),
        ("no_baseline", "cannot be compared"),
        ("removed_at_host", "no matching host entry"),
        ("unchanged", "matches the baseline"),
        ("changed", "differs from the baseline"),
    )

    @staticmethod
    def _block(output: str, heading: str) -> list[str]:
        """The lines from the whole line ``heading`` to the next blank line."""
        lines = output.splitlines()
        assert heading in lines, output
        block = []
        for line in lines[lines.index(heading) :]:
            if not line.strip():
                break
            block.append(line)
        return block

    @staticmethod
    def _bullet(block: list[str], opening: str) -> list[str]:
        """One bullet of ``block`` (its opening line and continuation lines)."""
        starts = [i for i, line in enumerate(block) if line.startswith(opening)]
        assert len(starts) == 1, (opening, block)
        out = [block[starts[0]]]
        for line in block[starts[0] + 1 :]:
            if line.lstrip().startswith("- "):
                break
            out.append(line)
        return out

    def test_status_help_defines_every_state_on_its_own_line(self, runner, sandbox):
        res = _status(runner, "--help")
        assert res.exit_code == 0, res.output
        block = self._block(res.output, "  States (the first that applies wins):")
        # "The first that applies wins" is the classifier's order, so the list keeps it.
        opening = [f"    - ``{name}``: " for name, _ in self.STATE_DEFINITIONS]
        positions = [next(i for i, line in enumerate(block) if line.startswith(o)) for o in opening]
        assert positions == sorted(positions), block
        for name, phrase in self.STATE_DEFINITIONS:
            bullet = self._bullet(block, f"    - ``{name}``: ")
            assert phrase in " ".join(" ".join(bullet).split()), (name, bullet)
            listed = [ln for ln in res.output.splitlines() if f"- ``{name}``" in ln]
            assert listed == [bullet[0]], name

    def test_sync_help_read_only_list_keeps_its_lines_and_has_not_inspected(self, runner, sandbox):
        res = _sync(runner, "--help")
        assert res.exit_code == 0, res.output
        heading = "  Read-only buckets (see ``mms host status`` for definitions):"
        block = self._block(res.output, heading)
        assert len(block) > 1
        for name in ("unchanged", "changed", "not_inspected"):
            self._bullet(block, f"    - ``{name}``: ")
        text = " ".join(" ".join(self._bullet(block, "    - ``not_inspected``: ")).split())
        assert "kept as it is" in text and "re-keyed" in text, text

    def test_sync_help_mutating_list_keeps_its_lines(self, runner, sandbox):
        res = _sync(runner, "--help")
        assert res.exit_code == 0, res.output
        assert "    - ``new`` (host candidate not in registry) → ADD." in res.output.splitlines()
        block = self._block(res.output, "  Mutating buckets:")
        for opening in (
            "    - ``new`` ",
            "    - ``removed_at_host`` ",
            "    - ``no_baseline`` with ",
            "    - ``changed`` (with ``--force``) ",
            "    - a kept baseline ",
        ):
            self._bullet(block, opening)

    def test_sync_help_atomicity_limits_what_the_next_apply_repairs(self, runner, sandbox):
        res = _sync(runner, "--help")
        assert res.exit_code == 0, res.output
        text = " ".join(res.output.split())
        assert "the next ``--apply`` drops orphan baselines" in text
        assert "BACKFILLs missing ones that have a matching host entry" in text
        interrupted = (
            "An interrupted RESTAMP shows as ``changed`` and needs ``--apply --force`` again."
        )
        assert interrupted in text
        assert "self-heals" not in text

    @pytest.mark.parametrize("command", ["status", "sync"])
    def test_help_fits_80_columns_and_hides_internal_names(self, runner, sandbox, command):
        res = runner.invoke(host_group, [command, "--help"])
        assert res.exit_code == 0, res.output
        assert max(len(line) for line in res.output.splitlines()) <= 80
        assert "import_state.entries" not in res.output
        assert "registry.servers" not in res.output


class TestDisplayEscaping:
    """Host configs carry these values verbatim into four aligned or
    prompt-adjacent renders. First escaping coverage for this surface (#760).

    The confirmation prompt is the one where this is more than cosmetic: #755
    recorded that a CR in a name overwrites the rendered ``[y/N]`` the user is
    answering, which is a consent problem, not a rendering one.
    """

    HOSTILE = "ev\x1b[31m\ril"

    @staticmethod
    def _assert_no_raw_hostile(output: str) -> None:
        assert "\x1b" not in output
        assert "\r" not in output

    def test_status_table_escapes_name_and_source(self, runner, sandbox):
        _seed_claude_code(sandbox, {self.HOSTILE: {"command": "npx"}, "clean": {"command": "npx"}})
        _apply_claude_code(runner)
        res = runner.invoke(host_group, ["status"])

        assert res.exit_code == 0, res.output
        assert "\\u001B" in res.output and "\\u000D" in res.output
        self._assert_no_raw_hostile(res.output)
        assert "clean" in res.output

    def test_status_table_stays_aligned(self, runner, sandbox):
        _seed_claude_code(sandbox, {self.HOSTILE: {"command": "npx"}, "clean": {"command": "npx"}})
        _apply_claude_code(runner)
        res = runner.invoke(host_group, ["status"])

        rows = [ln for ln in res.output.splitlines() if "Claude Code" in ln]
        assert len(rows) == 2
        assert len({ln.index("Claude Code") for ln in rows}) == 1, f"ragged: {rows}"

    def test_scan_table_escapes_name_and_host(self, runner, sandbox):
        _seed_claude_code(sandbox, {self.HOSTILE: {"command": "npx"}, "clean": {"command": "npx"}})
        res = runner.invoke(host_group, ["scan"])

        assert res.exit_code == 0, res.output
        self._assert_no_raw_hostile(res.output)

    def test_status_json_leg_keeps_the_name_raw(self, runner, sandbox):
        """The campaign's other half: a ``--json`` consumer decodes the value
        back, so it must NOT be display-escaped — only the text leg is."""
        _seed_claude_code(sandbox, {self.HOSTILE: {"command": "npx"}})
        _apply_claude_code(runner)
        res = runner.invoke(host_group, ["status", "--json"])

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert [e["name"] for e in payload["entries"]] == [self.HOSTILE]

    def test_sync_plan_escapes_every_bucket_it_renders(self, runner, sandbox):
        _seed_claude_code(sandbox, {self.HOSTILE: {"command": f"cmd{self.HOSTILE}"}})
        _apply_claude_code(runner)
        # Drop it from the host so the REMOVE bucket renders too.
        _seed_claude_code(sandbox, {"other": {"command": "npx"}})
        res = runner.invoke(host_group, ["sync", "--plan"])

        assert res.exit_code == 0, res.output
        assert "REMOVE" in res.output
        self._assert_no_raw_hostile(res.output)

    def test_apply_confirmation_prompt_cannot_overwrite_its_own_question(
        self, runner, sandbox, monkeypatch
    ):
        """A CR in the name rewrites the line the ``[y/N]`` is rendered on, so
        the user answers a prompt they cannot read (#755's finding, on the
        surface that decides a destructive registry removal)."""
        _seed_claude_code(sandbox, {self.HOSTILE: {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {"other": {"command": "npx"}})
        # The prompt is gated on a real TTY; CliRunner is not one.
        monkeypatch.setattr("memtomem_stm.cli.mms_host._is_interactive", lambda: True)
        res = runner.invoke(host_group, ["sync", "--apply"], input="n\n")

        assert "Proceed?" in res.output, res.output
        self._assert_no_raw_hostile(res.output)


def _empty_summary() -> dict:
    """Every counter ``_render_sync_text`` / ``_build_apply_prompt`` reads."""
    return {
        "added": 0,
        "removed": 0,
        "backfilled": 0,
        "cleanup": 0,
        "restamped": 0,
        "rekeyed": 0,
        "unchanged": 0,
        "skipped_changed": 0,
    }


def _empty_plan_payload() -> dict:
    """Every bucket ``_render_sync_text`` indexes, all empty."""
    return {
        "add": [],
        "remove": [],
        "backfill": [],
        "cleanup": [],
        "conflicts": [],
        "skipped_changed": [],
    }


class TestRemainingRawRendersEscape:
    """The two surfaces the #785 sweep left raw in this module (#786).

    ``last_imported`` is a bare ``str`` on the sidecar model, so
    ``import_state.toml`` decides its contents and TOML basic strings admit
    ``\\r`` / ``\\u001B`` escapes. It renders beside two fields #785 already
    escaped, including inside the ``--apply`` confirmation prompt — the same
    consent argument as #770/#785, since a CR rewrites the question being
    answered.

    The post-apply summary renders the registry and sidecar paths, which are
    HOME-derived. Those carry the stronger hazard: on POSIX an undecodable
    byte in ``HOME`` decodes to a lone surrogate via ``surrogateescape``, and
    an unencodable render raises *after* the mutation has already been written
    — the worst ordering. Asserted through a patched path rather than a
    hostile directory so the test is not POSIX-only.
    """

    HOSTILE = "20\x1b[31m\r26-01-01T00:00:00Z"
    HOSTILE_PATH = "/tmp/ho\x1b[31m\rme/.mms/registry.toml"

    @staticmethod
    def _assert_clean(out: str) -> None:
        assert "\x1b" not in out and "\r" not in out
        assert "\\u001B" in out and "\\u000D" in out

    def _row(self) -> dict:
        return {
            "name": "srv",
            "source_label": "Claude Code (user)",
            "last_imported": self.HOSTILE,
            "baseline_hash": "sha256:0123456789abcdef",
        }

    def test_apply_prompt_escapes_last_imported(self):
        from memtomem_stm.cli.mms_host import _build_apply_prompt

        out = _build_apply_prompt([self._row()], [], _empty_summary())

        self._assert_clean(out)

    @pytest.mark.parametrize("bucket", ["remove", "cleanup"])
    def test_sync_text_escapes_last_imported_in_both_buckets(self, capsys, bucket: str):
        from memtomem_stm.cli.mms_host import _render_sync_text

        payload = _empty_plan_payload()
        payload[bucket] = [self._row()]
        _render_sync_text(
            "plan",
            payload,
            _empty_summary(),
            new=[],
        )

        self._assert_clean(capsys.readouterr().out)

    @pytest.mark.parametrize(
        "summary_key",
        ["added", "removed", "backfilled", "cleanup", "restamped", "rekeyed"],
    )
    def test_post_apply_summary_escapes_the_written_paths(
        self, capsys, monkeypatch, summary_key: str
    ):
        """Every one of the six mutated-outcome lines, not just the first.

        Parametrized per line because they interpolate different path helpers
        in different combinations, and a sweep that fixed five of six would
        otherwise pass.
        """
        from memtomem_stm.cli import mms_host
        from memtomem_stm.mms import state as mms_state

        monkeypatch.setattr(mms_state, "registry_path", lambda: Path(self.HOSTILE_PATH))
        monkeypatch.setattr(
            mms_state, "import_state_path", lambda: Path(self.HOSTILE_PATH + ".sidecar")
        )
        summary = _empty_summary()
        summary[summary_key] = 1
        mms_host._render_sync_text(
            "apply",
            _empty_plan_payload(),
            summary,
            new=[],
            apply_outcome="mutated",
        )

        self._assert_clean(capsys.readouterr().out)


class TestRestampDiffEscapesEveryDisplayedField:
    """The fields beside the name were left raw by the #760 sweep (#780).

    ``_format_server_diff_lines`` escaped the name and the ``Source:`` line but
    interpolated ``command`` and the env keys verbatim in all three branches.
    Those come from a host config with no character validation, and the lines
    reach ``sync --plan`` *and* the ``--apply`` confirmation prompt — the one
    that authorizes removing registry entries.

    ``args`` is deliberately left to ``list.__repr__``, which already escapes
    every character ``_disp`` does — verified over all 1,114,112 code points.
    Routing it through ``_disp`` as well would only double-escape.
    """

    HOSTILE = "ev\x1b[31m\ril"

    def _row(self, *, shape: str):
        """``shape`` selects which of the three render branches is taken."""
        from memtomem_stm.mms import state

        old = state.RegistryServer(
            command=self.HOSTILE,
            args=[self.HOSTILE],
            env={self.HOSTILE: "v"},
            prefix="p",
        )
        if shape == "identical":
            new = old
        elif shape == "env_values_only":
            # Same command/args/env KEYS, different env value — the collapsed
            # middle branch, which the two-case version of this test skipped.
            new = state.RegistryServer(
                command=self.HOSTILE,
                args=[self.HOSTILE],
                env={self.HOSTILE: "v2"},
                prefix="p",
            )
        else:
            new = state.RegistryServer(
                command=self.HOSTILE + "2",
                args=[self.HOSTILE + "2"],
                env={self.HOSTILE + "2": "v"},
                prefix="p",
            )
        return {
            "name": "srv",
            "_old_server": old,
            "_new_server": new,
            "_new_source_label": "Claude Code (user)",
        }

    @pytest.mark.parametrize("shape", ["identical", "env_values_only", "differs"])
    def test_no_branch_renders_a_raw_control_character(self, shape: str):
        from memtomem_stm.cli.mms_host import _format_server_diff_lines

        out = "\n".join(_format_server_diff_lines(self._row(shape=shape)))

        assert "\x1b" not in out and "\r" not in out
        assert "\\u001B" in out and "\\u000D" in out


# ---------------------------------------------------------------------------
# Sources the scan could not inspect (#1271)
# ---------------------------------------------------------------------------


def _import_project_scope(runner, sandbox, mcps: dict) -> Path:
    """Baseline ``mcps`` as Claude Code project-scope entries of a repo at cwd.

    cwd gets a ``.git`` directory so its key is cwd itself whatever sits
    above the temp dir; the entries live in that slot of ``~/.claude.json``.
    """
    cwd = sandbox["cwd"]
    (cwd / ".git").mkdir(exist_ok=True)
    key = claude_key(cwd)
    cfg = {"projects": {key: {"mcpServers": mcps}}}
    (sandbox["home"] / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
    _apply_claude_code(runner)
    return cwd


class TestNotInspected:
    """A baselined entry whose host config was skipped is kept, never removed.

    Each case first makes the old code's verdict ``removed_at_host`` possible:
    the entry is gone from ``~/.claude.json`` (the file the old scanner read
    unconditionally), and only the new scanner knows that file is not the one
    in use, or was not read.
    """

    def _assert_kept(self, runner, name: str, reason: str) -> None:
        res = _sync(runner, "--apply", "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["remove"] == []
        assert payload["summary"]["removed"] == 0
        assert payload["summary"]["not_inspected"] == 1
        [row] = payload["plan"]["not_inspected"]
        assert row["name"] == name
        assert row["reason"] == reason
        assert name in state.load_registry().servers
        assert name in state.load_import_state().entries

    def test_legacy_config_keeps_the_entry(self, runner, sandbox):
        _seed_claude_code(sandbox, {"kept": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})
        (sandbox["home"] / ".claude").mkdir()
        (sandbox["home"] / ".claude" / ".config.json").write_text("{}", encoding="utf-8")

        self._assert_kept(runner, "kept", "legacy_config")

    def test_unreadable_config_keeps_the_entry(self, runner, sandbox):
        _seed_claude_code(sandbox, {"kept": {"command": "npx"}})
        _apply_claude_code(runner)
        (sandbox["home"] / ".claude.json").write_text("{not json", encoding="utf-8")

        self._assert_kept(runner, "kept", "unreadable")

    def test_relative_claude_config_dir_keeps_the_entry(self, runner, sandbox, monkeypatch):
        _seed_claude_code(sandbox, {"kept": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/claude")

        self._assert_kept(runner, "kept", "config_dir")

    def test_unreadable_mcp_json_keeps_the_entry(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"kept": {"command": "npx"}})
        res = runner.invoke(
            import_command, ["--from", "claude-code", "--apply", "--allow-project-configs"]
        )
        assert res.exit_code == 0, res.output
        (sandbox["cwd"] / ".mcp.json").write_text("[]", encoding="utf-8")

        self._assert_kept(runner, "kept", "mcp_json_unreadable")

    @staticmethod
    def _baseline_and_break(runner, sandbox, where: str, value) -> None:
        """Import ``kept`` from one Claude Code source, then set that source's
        ``mcpServers`` to ``value`` (#1698)."""
        claude_json = sandbox["home"] / ".claude.json"
        if where == "user":
            _seed_claude_code(sandbox, {"kept": {"command": "npx"}})
            _apply_claude_code(runner)
            claude_json.write_text(json.dumps({"mcpServers": value}), encoding="utf-8")
        elif where == "project":
            cwd = _import_project_scope(runner, sandbox, {"kept": {"command": "npx"}})
            cfg = {"projects": {claude_key(cwd): {"mcpServers": value}}}
            claude_json.write_text(json.dumps(cfg), encoding="utf-8")
        else:
            _seed_dot_mcp_json(sandbox, {"kept": {"command": "npx"}})
            res = runner.invoke(
                import_command, ["--from", "claude-code", "--apply", "--allow-project-configs"]
            )
            assert res.exit_code == 0, res.output
            mcp_json = sandbox["cwd"] / ".mcp.json"
            mcp_json.write_text(json.dumps({"mcpServers": value}), encoding="utf-8")

    @pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
    @pytest.mark.parametrize("value", [[], 0, None], ids=["list", "scalar", "null"])
    @pytest.mark.parametrize(
        ("where", "reason"),
        [("user", "unreadable"), ("project", "unreadable"), ("mcp-json", "mcp_json_unreadable")],
    )
    def test_a_wrong_type_server_section_keeps_the_entry(
        self, runner, sandbox, where, reason, value, force
    ):
        self._baseline_and_break(runner, sandbox, where, value)

        res = _sync(runner, "--apply", "--yes", "--json", *(["--force"] if force else []))

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["remove"] == []
        assert payload["summary"]["removed"] == 0
        [row] = payload["plan"]["not_inspected"]
        assert (row["name"], row["reason"]) == ("kept", reason)
        assert "kept" in state.load_registry().servers
        assert "kept" in state.load_import_state().entries

    @pytest.mark.parametrize("where", ["user", "project", "mcp-json"])
    def test_an_empty_server_section_still_removes_the_entry(self, runner, sandbox, where):
        self._baseline_and_break(runner, sandbox, where, {})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert [row["name"] for row in payload["plan"]["remove"]] == ["kept"]
        assert payload["plan"]["not_inspected"] == []
        assert "kept" not in state.load_registry().servers
        assert "kept" not in state.load_import_state().entries

    def test_a_missing_project_slot_still_removes_the_entry(self, runner, sandbox):
        _import_project_scope(runner, sandbox, {"kept": {"command": "npx"}})
        (sandbox["home"] / ".claude.json").write_text('{"projects": {}}', encoding="utf-8")

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert [row["name"] for row in payload["plan"]["remove"]] == ["kept"]
        assert payload["plan"]["not_inspected"] == []

    def test_unknown_project_key_keeps_project_entries_only(self, runner, sandbox):
        cwd = _import_project_scope(runner, sandbox, {"proj-srv": {"command": "npx"}})
        cfg = json.loads((sandbox["home"] / ".claude.json").read_text(encoding="utf-8"))
        cfg["mcpServers"] = {}
        (sandbox["home"] / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        # A `.git` file (a linked worktree's) leaves the slot unknown.
        (cwd / ".git").rmdir()
        (cwd / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")

        self._assert_kept(runner, "proj-srv", "no_key")

    @pytest.mark.parametrize("force", [False, True])
    def test_unplaceable_codex_home_keeps_both_codex_layers(
        self, runner, sandbox, monkeypatch, force
    ):
        # Both labels are gaps: the project layer is admitted by a trust entry
        # in the user layer, so neither can be read when CODEX_HOME cannot be
        # placed (#1345).
        cwd = sandbox["cwd"]
        codex_dir = sandbox["home"] / ".codex"
        codex_dir.mkdir()
        escaped = str(cwd.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        (codex_dir / "config.toml").write_text(
            f'[mcp_servers.kept-user]\ncommand = "npx"\n'
            f'[projects."{escaped}"]\ntrust_level = "trusted"\n',
            encoding="utf-8",
        )
        (cwd / ".codex").mkdir()
        (cwd / ".codex" / "config.toml").write_text(
            '[mcp_servers.kept-proj]\ncommand = "npx"\n', encoding="utf-8"
        )
        res = runner.invoke(
            import_command, ["--from", "codex", "--apply", "--allow-project-configs"]
        )
        assert res.exit_code == 0, res.output
        baselines = state.load_import_state().entries
        assert {n: baselines[n].source_label for n in baselines} == {
            "kept-user": "Codex CLI",
            "kept-proj": "Codex CLI (project)",
        }
        monkeypatch.setenv("CODEX_HOME", "relative/codex")

        args = ["--apply", "--yes", "--json"] + (["--force"] if force else [])
        res = _sync(runner, *args)
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["remove"] == []
        assert payload["summary"]["removed"] == 0
        assert sorted((r["name"], r["reason"]) for r in payload["plan"]["not_inspected"]) == [
            ("kept-proj", "codex_home"),
            ("kept-user", "codex_home"),
        ]
        assert set(state.load_registry().servers) == {"kept-user", "kept-proj"}
        assert state.load_import_state().entries == baselines

    @pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
    @pytest.mark.parametrize(
        ("version_offset", "cursor_shape"),
        [(0, None), (0, "same"), (0, "different"), (1, None), (1, "different")],
        ids=["control", "other-host-same", "other-host-different", "version", "version-other-host"],
    )
    def test_skipped_source_wins_over_version_and_other_hosts(
        self, runner, sandbox, monkeypatch, version_offset, cursor_shape, force
    ):
        """Neither a baseline of another hash version nor a same-name entry at
        another host decides the row while its own source is skipped.

        Before, the first read as ``no_baseline`` and ``sync --apply``
        re-stamped it from the other host; the second compared it with the other
        host as ``unchanged`` or ``changed``. Cursor always holds an unrelated
        ``b``, so the sync under test really rewrites the sidecar.
        """
        shapes = {
            "same": {"command": "npx", "args": ["orig"]},
            "different": {"command": "npx", "args": ["other"]},
        }
        _seed_claude_code(sandbox, {"a": shapes["same"]})
        _apply_claude_code(runner)
        if version_offset:
            s = state.load_import_state()
            old = s.entries["a"]
            s.entries["a"] = state.ImportStateEntry(
                drift_hash=old.drift_hash,
                drift_hash_version=HASH_VERSION + version_offset,
                last_imported=old.last_imported,
                source_label=old.source_label,
            )
            state.save_import_state(s)
        cursor: dict = {"b": {"command": "uvx"}}
        if cursor_shape is not None:
            cursor["a"] = shapes[cursor_shape]
        _seed_cursor_user(sandbox, cursor)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/claude")
        entry = state.load_registry().servers["a"]
        baseline = state.load_import_state().entries["a"]

        res = _status(runner, "--json")
        assert res.exit_code == 0, res.output
        [row] = [r for r in json.loads(res.output)["entries"] if r["name"] == "a"]
        assert (row["state"], row["reason"], row["source_label"]) == (
            "not_inspected",
            "config_dir",
            "Claude Code (user)",
        )
        # ``current_hash`` stays the host's view: the other host's entry, if any.
        expected_current = (
            None
            if cursor_shape is None
            else _keyed_hash(
                state.RegistryServer(
                    command="npx", args=shapes[cursor_shape]["args"], env={}, prefix="a"
                )
            )
        )
        assert row["current_hash"] == expected_current

        res = _sync(runner, "--apply", *(["--force"] if force else []), "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        plan = payload["plan"]
        assert [r["name"] for r in plan["not_inspected"]] == ["a"]
        assert [r["name"] for r in plan["add"]] == ["b"]
        assert plan["backfill"] == []
        assert plan["remove"] == []
        assert plan["skipped_changed"] == []
        assert plan["orphan_no_baseline"] == []
        assert payload["summary"]["restamped"] == 0
        assert state.load_registry().servers["a"] == entry
        assert state.load_import_state().entries["a"] == baseline
        assert "b" in state.load_import_state().entries

    def test_a_readable_config_without_the_entry_still_removes_it(self, runner, sandbox):
        """Control: the new state does not swallow a real removal."""
        _seed_claude_code(sandbox, {"gone": {"command": "npx"}})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {})

        res = _sync(runner, "--apply", "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert [r["name"] for r in payload["plan"]["remove"]] == ["gone"]
        assert payload["plan"]["not_inspected"] == []
        assert "gone" not in state.load_registry().servers

    def test_status_reports_the_state_and_reason(self, runner, sandbox):
        _seed_claude_code(sandbox, {"kept": {"command": "npx"}})
        _apply_claude_code(runner)
        (sandbox["home"] / ".claude.json").write_text("{not json", encoding="utf-8")

        res = _status(runner, "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        [row] = payload["entries"]
        assert (row["state"], row["reason"]) == ("not_inspected", "unreadable")
        assert payload["summary"]["not_inspected"] == 1
        assert payload["summary"]["removed_at_host"] == 0

        text = _status(runner)
        assert text.exit_code == 0, text.output
        assert "not_inspected" in text.output
        assert "1 entry not inspected (kept): Claude Code's config file could not" in text.output

    def test_scan_lists_skipped_sources(self, runner, sandbox):
        (sandbox["home"] / ".claude.json").write_text("{not json", encoding="utf-8")

        res = _scan(runner, "--json")
        assert res.exit_code == 0, res.output
        gaps = {row["source"]: row["reason"] for row in json.loads(res.output)["not_inspected"]}
        assert gaps == {"Claude Code (user)": "unreadable", "Claude Code (project)": "unreadable"}

        text = _scan(runner)
        assert "Claude Code (user) not inspected:" in text.output

    def test_scan_empty_single_host_hint_precedes_skipped_sources(self, runner, sandbox):
        """#1396: the rerun hint sits under the scoped header, before the gap notes."""
        (sandbox["home"] / ".claude.json").write_text("{not json", encoding="utf-8")

        res = _scan(runner, "--from", "claude-code")
        assert res.exit_code == 0, res.output
        out = res.output
        assert (
            "No MCP entries discovered in claude-code.\n"
            "  Run `mms host scan` without --from to check every host.\n"
        ) in out
        assert "Claude Code (user) not inspected:" in out
        assert "Claude Code (project) not inspected:" in out
        assert out.index("without --from") < out.index("not inspected:")


_LONE = "\ud800"
_REFUSED_REASON = "the host entry has a value that is not valid UTF-8 (value withheld)"


def _import_from_cursor(runner) -> None:
    res = runner.invoke(import_command, ["--from", "cursor", "--apply"])
    assert res.exit_code == 0, res.output


def _assert_value_withheld(res) -> None:
    """The lone surrogate reaches neither stream, raw or as its JSON escape."""
    assert _LONE not in res.output
    # Either escape: JSON writes ``\\ud800``, ``_disp`` writes ``\\uD800``.
    assert "\\ud800" not in res.output.lower()


class TestUnencodableEntry:
    """A host entry with a lone surrogate (#1349 §4).

    ``json.loads`` accepts the ``\\ud800`` escape, and hashing the entry raised
    ``UnicodeEncodeError``, so ``status`` and ``sync`` aborted. Such an entry is
    refused the way ``mms import`` refuses it (#761), and the registry entry it
    would decide is kept as ``not_inspected``: dropped as ``mms import`` drops
    it, the entry would read as removed at its host and ``sync --apply`` would
    delete it.
    """

    @pytest.mark.parametrize(
        ("raw", "field"),
        [
            ({"command": "npx", "args": ["fs", _LONE]}, "args[1]"),
            ({"command": "npx", "env": {"TOK": _LONE}}, "env['TOK']"),
            ({"command": f"npx{_LONE}"}, "command"),
        ],
        ids=["args", "env", "command"],
    )
    def test_status_keeps_a_baselined_entry_and_withholds_the_value(
        self, runner, sandbox, raw, field
    ):
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        _seed_cursor_user(sandbox, {"fs": raw})

        res = _status(runner, "--json")

        assert res.exit_code == 0, res.output
        [row] = json.loads(res.stdout)["entries"]
        assert (row["name"], row["state"], row["reason"]) == (
            "fs",
            "not_inspected",
            "unencodable_entry",
        )
        assert row["current_hash"] is None
        note = f"Note: skipping 'fs' from Cursor (user) — {field} is not valid UTF-8"
        assert res.stderr.splitlines() == [f"{note} (value withheld)."]
        _assert_value_withheld(res)

        text = _status(runner)
        assert text.exit_code == 0, text.output
        assert f"1 entry not inspected (kept): {_REFUSED_REASON}" in text.stdout
        _assert_value_withheld(text)

    @pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
    def test_sync_keeps_the_entry_and_its_baseline(self, runner, sandbox, force):
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        _seed_cursor_user(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})
        registry = state.registry_path().read_bytes()
        sidecar = state.import_state_path().read_bytes()

        plan = _sync(runner, "--plan", *(["--force"] if force else []))
        assert plan.exit_code == 0, plan.output
        assert f"1 entry not inspected (kept): {_REFUSED_REASON}" in plan.stdout
        res = _sync(runner, "--apply", *(["--force"] if force else []), "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert [(r["name"], r["reason"]) for r in payload["plan"]["not_inspected"]] == [
            ("fs", "unencodable_entry")
        ]
        for bucket in ("add", "remove", "backfill", "skipped_changed", "conflicts"):
            assert payload["plan"][bucket] == [], bucket
        assert payload["summary"]["restamped"] == 0
        assert state.registry_path().read_bytes() == registry
        assert state.import_state_path().read_bytes() == sidecar
        _assert_value_withheld(plan)
        _assert_value_withheld(res)

    def test_a_clean_entry_at_an_earlier_host_does_not_decide_it(self, runner, sandbox):
        """#1403's rule: the baseline's own source decides; Claude Code comes
        first in discovery order, so first-seen selection would bind it."""
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        _seed_cursor_user(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})
        _seed_claude_code(sandbox, {"fs": {"command": "uvx"}})
        sidecar = state.import_state_path().read_bytes()

        res = _sync(runner, "--apply", "--force", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert [(r["name"], r["reason"]) for r in plan["not_inspected"]] == [
            ("fs", "unencodable_entry")
        ]
        assert plan["skipped_changed"] == []
        assert state.load_registry().servers["fs"].command == "npx"
        assert state.import_state_path().read_bytes() == sidecar

    def test_a_refusal_at_another_host_leaves_a_valid_binding_alone(self, runner, sandbox):
        """Control: the baseline's own source is clean, so it decides (unchanged)."""
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        _seed_claude_code(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})

        res = _status(runner, "--json")

        assert res.exit_code == 0, res.output
        [row] = json.loads(res.stdout)["entries"]
        assert (row["name"], row["state"]) == ("fs", "unchanged")
        assert "from Claude Code (user)" in res.stderr

    def test_an_entry_gone_from_its_source_but_refused_elsewhere_is_kept(self, runner, sandbox):
        """Without the refused one, nothing names ``fs`` and it reads as removed."""
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        _seed_cursor_user(sandbox, {})
        _seed_claude_code(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert plan["remove"] == []
        assert [(r["name"], r["reason"]) for r in plan["not_inspected"]] == [
            ("fs", "unencodable_entry")
        ]
        assert "fs" in state.load_registry().servers
        assert "fs" in state.load_import_state().entries

    def test_no_backfill_from_a_host_that_did_not_win_discovery(self, runner, sandbox):
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        state.save_import_state(state.ImportState())
        _seed_claude_code(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})
        sidecar = state.import_state_path().read_bytes()

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert plan["backfill"] == []
        assert [(r["name"], r["reason"]) for r in plan["not_inspected"]] == [
            ("fs", "unencodable_entry")
        ]
        assert state.import_state_path().read_bytes() == sidecar

    def test_a_legacy_baseline_is_rekeyed_from_its_stored_digest_only(self, runner, sandbox):
        _seed_cursor_user(sandbox, {"fs": {"command": "npx"}})
        _import_from_cursor(runner)
        _write_v1_sidecar()
        old = state.load_import_state().entries["fs"]
        assert old.drift_hash_version == 1
        _seed_cursor_user(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert [r["name"] for r in plan["not_inspected"]] == ["fs"]
        new = state.load_import_state().entries["fs"]
        key = drift.load_drift_key()
        assert key is not None
        assert new == drift.promote(old, key)
        assert (new.source_label, new.last_imported) == (old.source_label, old.last_imported)

    def test_an_unregistered_refused_entry_is_not_added(self, runner, sandbox):
        _seed_cursor_user(sandbox, {"nn": {"command": "npx", "env": {"TOK": _LONE}}})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert plan["add"] == [] and plan["conflicts"] == []
        assert state.load_registry().servers == {}
        assert "skipping 'nn' from Cursor (user)" in res.stderr
        _assert_value_withheld(res)

    def test_a_refused_first_definition_is_not_replaced_by_a_later_one(self, runner, sandbox):
        """First-import-wins: Claude Code's ``fs`` wins discovery; refusing it
        does not hand the name to Cursor's different ``fs``."""
        _seed_claude_code(sandbox, {"fs": {"command": "npx", "args": [_LONE]}})
        _seed_cursor_user(sandbox, {"fs": {"command": "uvx"}})

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        plan = json.loads(res.stdout)["plan"]
        assert plan["add"] == []
        assert plan["conflicts"] == [
            {
                "name": "fs",
                "host": "Cursor (user)",
                "reason": "an earlier definition from Claude Code (user) was refused "
                "(not valid UTF-8)",
            }
        ]
        assert state.load_registry().servers == {}

    @pytest.mark.parametrize("json_output", [False, True], ids=["text", "json"])
    def test_a_refused_name_never_reaches_stdout(self, runner, sandbox, json_output):
        name = f"x{_LONE}"
        _seed_claude_code(sandbox, {name: {"command": "npx"}})
        _seed_cursor_user(sandbox, {name: {"command": "uvx"}})

        res = _sync(runner, "--plan", *(["--json"] if json_output else []))

        assert res.exit_code == 0, res.output
        if json_output:
            plan = json.loads(res.stdout)["plan"]
            assert plan["add"] == [] and plan["conflicts"] == []
        assert res.stderr.count("Note: skipping 'x\\ud800' from ") == 2
        assert _LONE not in res.output
        assert "x\\ud800" not in res.stdout.lower()


class TestClaudeConfigLocation:
    """The scanner reads the file and slot Claude Code 2.1.316 uses (#1271)."""

    def test_absolute_claude_config_dir_is_read(self, runner, sandbox, monkeypatch):
        cfg_dir = sandbox["home"] / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / ".claude.json").write_text(
            json.dumps({"mcpServers": {"active": {"command": "npx"}}}), encoding="utf-8"
        )
        _seed_claude_code(sandbox, {"stale": {"command": "npx"}})
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))

        res = _scan(runner, "--json")
        assert res.exit_code == 0, res.output
        assert [r["name"] for r in json.loads(res.output)["entries"]] == ["active"]

    def test_subdirectory_reads_the_repository_slot(self, runner, sandbox, monkeypatch):
        repo = sandbox["cwd"]
        (repo / ".git").mkdir()
        (repo / "src").mkdir()
        cfg = {
            "projects": {
                claude_key(repo): {"mcpServers": {"root-slot": {"command": "npx"}}},
                claude_key(repo / "src"): {"mcpServers": {"stale-sub": {"command": "x"}}},
            }
        }
        (sandbox["home"] / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        monkeypatch.chdir(repo / "src")

        res = _scan(runner, "--json")
        assert res.exit_code == 0, res.output
        assert [r["name"] for r in json.loads(res.output)["entries"]] == ["root-slot"]


# ---------------------------------------------------------------------------
# Keyed drift hash: nothing unkeyed is printed, and an upgrade keeps each
# entry's state
# ---------------------------------------------------------------------------

POSIX = sys.platform != "win32"

# ``hmac-sha256:`` is the keyed form; a bare ``sha256:`` is the digest anyone
# can recompute from a guessed env value.
_UNKEYED = re.compile(r"(?<!hmac-)sha256:")

_SAME = {"command": "npx", "env": {"API_TOKEN": "tok-same"}}
_EDITED_OLD = {"command": "npx", "args": ["v1"], "env": {"API_TOKEN": "tok-old"}}
_EDITED_NEW = {"command": "npx", "args": ["v2"], "env": {"API_TOKEN": "tok-new"}}
_GONE = {"command": "npx", "env": {"API_TOKEN": "tok-gone"}}
_GHOST = state.RegistryServer(command="npx", env={"API_TOKEN": "tok-ghost"}, prefix="ghost")


def _server(name: str, raw: dict) -> state.RegistryServer:
    return state.RegistryServer(
        command=raw["command"], args=raw.get("args", []), env=raw.get("env", {}), prefix=name
    )


def _write_v1_sidecar(extra: dict[str, state.RegistryServer] | None = None) -> None:
    """Rewrite the sidecar as the last unkeyed release left it.

    A ``schema_version = 1`` file whose every row is the version 1 hash of
    the shape the registry holds — what that release stamped at import.
    Written as raw TOML: ``save_import_state`` only writes the current schema.
    """
    registry = state.load_registry()
    current = state.load_import_state()
    entries = {
        name: {
            "drift_hash": legacy_v1_hash(registry.servers[name]),
            "drift_hash_version": 1,
            "last_imported": entry.last_imported,
            "source_label": entry.source_label,
        }
        for name, entry in current.entries.items()
    }
    for name, server in (extra or {}).items():
        entries[name] = {
            "drift_hash": legacy_v1_hash(server),
            "drift_hash_version": 1,
            "last_imported": "2026-01-01T00:00:00Z",
            "source_label": "Claude Code (user)",
        }
    state.import_state_path().write_text(
        tomli_w.dumps({"schema_version": 1, "entries": entries}), encoding="utf-8"
    )


def _upgraded(runner, sandbox, *, drop_key: bool) -> list[state.RegistryServer]:
    """An install the unkeyed release left behind, with one entry per state.

    ``same`` is unchanged at the host, ``edited`` was edited there, ``gone``
    was removed, and ``ghost`` is a sidecar row without a registry entry.
    Returns every server shape whose unkeyed digest must stay out of output.
    """
    _seed_claude_code(sandbox, {"same": _SAME, "edited": _EDITED_OLD, "gone": _GONE})
    _apply_claude_code(runner)
    _write_v1_sidecar({"ghost": _GHOST})
    if drop_key:
        drift.drift_key_path().unlink()
    _seed_claude_code(sandbox, {"same": _SAME, "edited": _EDITED_NEW})
    return [
        _server("same", _SAME),
        _server("edited", _EDITED_OLD),
        _server("edited", _EDITED_NEW),
        _server("gone", _GONE),
        _GHOST,
    ]


def _assert_no_unkeyed_digest(output: str, servers: list[state.RegistryServer]) -> None:
    assert not _UNKEYED.search(output), output
    for server in servers:
        assert legacy_v1_hash(server).split(":", 1)[1] not in output, output


def _mms_files() -> dict[str, tuple[bytes, int]]:
    """Name → (bytes, mode) of every file under ``~/.mms``."""
    return {
        p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
        for p in sorted(state.mms_home().iterdir())
        if p.is_file()
    }


def _states(runner) -> dict[str, str]:
    res = _status(runner, "--json")
    assert res.exit_code == 0, res.output
    return {row["name"]: row["state"] for row in json.loads(res.stdout)["entries"]}


class TestNoUnkeyedDigestInOutput:
    """The drift hash covers env values, so a printed hash that anyone can
    recompute confirms a guessed credential to whoever reads the report."""

    @pytest.mark.parametrize("drop_key", [True, False], ids=["no-key", "key"])
    @pytest.mark.parametrize(
        "argv",
        [
            ["status", "--json"],
            ["status"],
            ["sync", "--plan", "--json"],
            ["sync", "--plan", "--force", "--json"],
            ["sync", "--plan"],
            ["sync", "--apply", "--yes", "--json"],
            ["sync", "--apply", "--force", "--yes", "--json"],
            ["sync", "--apply", "--yes"],
        ],
        ids=lambda argv: " ".join(argv),
    )
    def test_every_command_over_an_upgraded_install(self, runner, sandbox, argv, drop_key):
        servers = _upgraded(runner, sandbox, drop_key=drop_key)
        # Control: the digests the check looks for are really there to leak —
        # the version 1 sidecar holds them.
        sidecar_text = state.import_state_path().read_text(encoding="utf-8")
        assert legacy_v1_hash(servers[0]).split(":", 1)[1] in sidecar_text

        res = runner.invoke(host_group, argv)

        assert res.exit_code == 0, res.output
        _assert_no_unkeyed_digest(res.output, servers)

    def test_the_scenario_reaches_every_bucket_that_prints_a_hash(self, runner, sandbox):
        """Control for the test above: each hash-carrying list is non-empty."""
        _upgraded(runner, sandbox, drop_key=False)

        status = json.loads(_status(runner, "--json").stdout)
        plan = json.loads(_sync(runner, "--plan", "--json").stdout)["plan"]

        assert {r["name"]: r["state"] for r in status["entries"]} == {
            "same": "unchanged",
            "edited": "changed",
            "gone": "removed_at_host",
        }
        assert [r["name"] for r in plan["remove"]] == ["gone"]
        assert [r["name"] for r in plan["cleanup"]] == ["ghost"]
        assert [r["name"] for r in plan["skipped_changed"]] == ["edited"]
        hashes = [r["baseline_hash"] for r in status["entries"]]
        hashes += [
            r["baseline_hash"] for k in ("remove", "cleanup", "skipped_changed") for r in plan[k]
        ]
        hashes += [r["current_hash"] for r in plan["skipped_changed"]]
        assert all(re.fullmatch(r"hmac-sha256:[0-9a-f]{16}", h) for h in hashes), hashes

    def test_a_fresh_install_prints_keyed_hashes_only(self, runner, sandbox):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)

        res = _status(runner, "--json")

        [row] = json.loads(res.stdout)["entries"]
        assert row["baseline_hash"] == row["current_hash"] == _keyed_hash(_server("same", _SAME))
        _assert_no_unkeyed_digest(res.output, [_server("same", _SAME)])
        sidecar_text = state.import_state_path().read_text(encoding="utf-8")
        _assert_no_unkeyed_digest(sidecar_text, [_server("same", _SAME)])

    def test_another_installation_prints_another_hash_for_the_same_entry(self, runner, sandbox):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        [first] = json.loads(_status(runner, "--json").stdout)["entries"]

        # A second installation: same host config, its own key.
        drift.drift_key_path().unlink()
        state.import_state_path().unlink()
        _apply_claude_code(runner)
        [second] = json.loads(_status(runner, "--json").stdout)["entries"]

        assert second["state"] == first["state"] == "unchanged"
        assert second["current_hash"] != first["current_hash"]
        assert second["baseline_hash"] != first["baseline_hash"]

    @pytest.mark.parametrize(
        "argv",
        [
            ["status", "--json"],
            ["sync", "--plan", "--json"],
            ["sync", "--apply", "--yes", "--json"],
        ],
        ids=lambda argv: " ".join(argv),
    )
    def test_an_unkeyed_hash_under_another_version_is_refused_not_carried_along(
        self, runner, sandbox, argv
    ):
        """Only a version 1 row may hold ``sha256:``. Under any other version
        this mms could neither re-key the value nor print it, and every write
        would copy it into the new sidecar — so the row does not load."""
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        server = _server("same", _SAME)
        raw = tomllib.loads(state.import_state_path().read_text(encoding="utf-8"))
        raw["entries"]["same"] = {
            "drift_hash": legacy_v1_hash(server),
            "drift_hash_version": 3,
            "last_imported": "2026-01-01T00:00:00Z",
            "source_label": "Claude Code (user)",
        }
        state.import_state_path().write_text(tomli_w.dumps(raw), encoding="utf-8")
        # Something for ``--apply`` to write.
        _seed_claude_code(sandbox, {"same": _SAME, "late": {"command": "uvx"}})
        before = _mms_files()

        res = runner.invoke(host_group, argv)

        assert res.exit_code == 1, res.output
        doc = json.loads(res.stdout)
        assert (doc["ok"], doc["error"]) == (False, "mms_state_invalid")
        assert "import_state.toml" in doc["message"]
        _assert_no_unkeyed_digest(res.output, [server])
        assert _mms_files() == before


class TestUpgradeKeepsDriftState:
    """A version 1 baseline is still compared, so the first run after an
    upgrade reports what the last run before it did."""

    @pytest.mark.parametrize("drop_key", [True, False], ids=["no-key", "key"])
    def test_each_entry_keeps_its_state(self, runner, sandbox, drop_key):
        _upgraded(runner, sandbox, drop_key=drop_key)

        res = _status(runner, "--json")

        assert res.exit_code == 0, res.output
        rows = {r["name"]: r for r in json.loads(res.stdout)["entries"]}
        assert {n: r["state"] for n, r in rows.items()} == {
            "same": "unchanged",
            "edited": "changed",
            "gone": "removed_at_host",
        }
        if drop_key:
            # No key to print a hash under; the states above did not need one.
            assert all(
                r["baseline_hash"] is None and r["current_hash"] is None for r in rows.values()
            )
        else:
            key = drift.load_drift_key()
            assert rows["same"]["baseline_hash"] == rows["same"]["current_hash"]
            assert rows["same"]["current_hash"] == _keyed_hash(_server("same", _SAME))
            assert rows["edited"]["baseline_hash"] == drift.keyed_from_legacy(
                legacy_v1_hash(_server("edited", _EDITED_OLD)), key
            )
            assert rows["edited"]["current_hash"] == _keyed_hash(_server("edited", _EDITED_NEW))
            assert rows["gone"]["current_hash"] is None

    @pytest.mark.parametrize("drop_key", [True, False], ids=["no-key", "key"])
    def test_a_skipped_source_still_wins(self, runner, sandbox, monkeypatch, drop_key):
        _upgraded(runner, sandbox, drop_key=drop_key)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/claude")

        assert _states(runner) == {
            "same": "not_inspected",
            "edited": "not_inspected",
            "gone": "not_inspected",
        }

    def test_text_status_counts_are_those_of_the_states(self, runner, sandbox):
        _upgraded(runner, sandbox, drop_key=True)

        res = _status(runner)

        assert "1 unchanged, 1 changed at host" in res.output
        assert "missing baseline" not in res.output


class TestRekey:
    """The first write after an upgrade re-keys every kept version 1 row."""

    @pytest.mark.parametrize("drop_key", [True, False], ids=["no-key", "key"])
    def test_sync_apply_rekeys_kept_rows_without_changing_what_they_say(
        self, runner, sandbox, drop_key
    ):
        _upgraded(runner, sandbox, drop_key=drop_key)
        before = state.load_import_state().entries
        states_before = _states(runner)

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        summary = json.loads(res.stdout)["summary"]
        assert (summary["rekeyed"], summary["removed"], summary["cleanup"]) == (2, 1, 1)
        assert summary["restamped"] == summary["backfilled"] == 0
        key = drift.load_drift_key()
        assert key is not None
        after = state.load_import_state().entries
        assert set(after) == {"same", "edited"}
        for name in ("same", "edited"):
            assert after[name] == drift.promote(before[name], key)
            assert after[name].drift_hash_version == HASH_VERSION
            assert after[name].drift_key_id == drift.drift_key_id(key)
            assert after[name].last_imported == before[name].last_imported
            assert after[name].source_label == before[name].source_label
        # The file itself holds no unkeyed digest any more.
        sidecar_text = state.import_state_path().read_text(encoding="utf-8")
        assert not _UNKEYED.search(sidecar_text), sidecar_text
        assert tomllib.loads(sidecar_text)["schema_version"] == state.IMPORT_STATE_SCHEMA_VERSION
        # ``edited`` was not re-stamped to the host's shape: it is still changed.
        assert _states(runner) == {"same": states_before["same"], "edited": "changed"}

    def test_sync_apply_force_restamps_the_changed_row_and_rekeys_the_rest(self, runner, sandbox):
        _upgraded(runner, sandbox, drop_key=True)

        res = _sync(runner, "--apply", "--force", "--yes", "--json")

        assert res.exit_code == 0, res.output
        summary = json.loads(res.stdout)["summary"]
        assert (summary["rekeyed"], summary["restamped"]) == (1, 1)
        assert _states(runner) == {"same": "unchanged", "edited": "unchanged"}
        assert state.load_import_state().entries["edited"].drift_hash == _keyed_hash(
            _server("edited", _EDITED_NEW)
        )

    def test_a_rekey_is_a_write_even_when_nothing_else_is_pending(self, runner, sandbox):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        _write_v1_sidecar()
        drift.drift_key_path().unlink()

        plan = _sync(runner, "--plan")
        assert "REKEY     1 sidecar baseline" in plan.output
        # A re-key is a write, so the plan still names the run (#1402).
        assert _closing_command(plan.output) == ["--apply"]
        assert "to do." not in plan.output
        assert not drift.drift_key_path().exists()

        res = _sync(runner, "--apply")

        assert res.exit_code == 0, res.output
        assert "Already synchronized" not in res.output
        assert "Re-keyed 1 sidecar baseline in" in res.output
        assert state.load_import_state().entries["same"].drift_hash == _keyed_hash(
            _server("same", _SAME)
        )
        # And then there is nothing left to do.
        files = _mms_files()
        again = _sync(runner, "--apply", "--json")
        assert json.loads(again.stdout)["summary"]["rekeyed"] == 0
        assert "Already synchronized" in _sync(runner, "--apply").output
        assert _mms_files() == files

    def test_the_plan_counts_what_the_apply_rekeys(self, runner, sandbox):
        _upgraded(runner, sandbox, drop_key=True)

        plan = json.loads(_sync(runner, "--plan", "--json").stdout)["summary"]
        forced = json.loads(_sync(runner, "--plan", "--force", "--json").stdout)["summary"]

        assert (plan["rekeyed"], plan["restamped"]) == (2, 0)
        assert (forced["rekeyed"], forced["restamped"]) == (1, 1)

    def test_a_row_whose_source_is_skipped_is_rekeyed_and_stays_not_inspected(
        self, runner, sandbox, monkeypatch
    ):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        _write_v1_sidecar()
        before = state.load_import_state().entries["same"]
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/claude")

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert [r["name"] for r in payload["plan"]["not_inspected"]] == ["same"]
        assert payload["summary"]["rekeyed"] == 1
        assert state.load_import_state().entries["same"] == drift.promote(
            before, drift.load_drift_key()
        )
        assert _states(runner) == {"same": "not_inspected"}
        monkeypatch.delenv("CLAUDE_CONFIG_DIR")
        assert _states(runner) == {"same": "unchanged"}


class TestDriftKeyFile:
    """Created by the first write that passed its gates, read by everything
    else, and never guessed at when it is missing or unusable."""

    def _replace_key(self) -> None:
        path = drift.drift_key_path()
        path.unlink()
        path.write_text("ab" * 32 + "\n", encoding="ascii")

    @pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
    def test_the_first_apply_creates_a_private_key(self, runner, sandbox):
        _seed_claude_code(sandbox, {"same": _SAME})
        assert not drift.drift_key_path().exists()

        assert _sync(runner, "--apply").exit_code == 0

        path = drift.drift_key_path()
        assert path == state.mms_home().resolve() / "import_state.toml.key"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_an_apply_with_nothing_to_write_creates_no_key(self, runner, sandbox):
        res = _sync(runner, "--apply")

        assert res.exit_code == 0, res.output
        assert not drift.drift_key_path().exists()

    @pytest.mark.parametrize(
        "argv",
        [
            ["status"],
            ["status", "--json"],
            ["sync", "--plan"],
            ["sync", "--plan", "--force", "--json"],
        ],
        ids=lambda argv: " ".join(argv),
    )
    def test_read_only_commands_create_no_key_and_change_no_file(self, runner, sandbox, argv):
        _upgraded(runner, sandbox, drop_key=True)
        # ``sync`` takes the write lock; let its lock file exist beforehand.
        assert _sync(runner, "--plan").exit_code == 0
        before = _mms_files()

        res = runner.invoke(host_group, argv)

        assert res.exit_code == 0, res.output
        assert not drift.drift_key_path().exists()
        assert _mms_files() == before

    @pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
    @pytest.mark.parametrize(
        "argv",
        [["status", "--json"], ["sync", "--plan", "--json"]],
        ids=lambda argv: " ".join(argv),
    )
    def test_read_only_commands_leave_a_permissive_key_as_it_is(self, runner, sandbox, argv):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        path = drift.drift_key_path()
        path.chmod(0o644)
        before = path.stat()

        res = runner.invoke(host_group, argv)

        assert res.exit_code == 0, res.output
        after = path.stat()
        assert stat.S_IMODE(after.st_mode) == 0o644
        assert after.st_ctime_ns == before.st_ctime_ns

    @pytest.mark.parametrize(
        "argv",
        [["sync", "--apply", "--json"], ["sync", "--apply"]],
        ids=lambda argv: " ".join(argv),
    )
    def test_an_apply_stopped_at_the_confirmation_creates_no_key(self, runner, sandbox, argv):
        _upgraded(runner, sandbox, drop_key=True)
        assert _sync(runner, "--plan").exit_code == 0
        before = _mms_files()

        res = runner.invoke(host_group, argv)  # ``gone`` needs --yes

        assert res.exit_code == 2, res.output
        assert not drift.drift_key_path().exists()
        assert _mms_files() == before

    def test_an_apply_stopped_at_the_project_config_gate_creates_no_key(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"local": {"command": "npx"}})

        res = _sync(runner, "--apply", "--yes")

        assert res.exit_code == 2, res.output
        assert not drift.drift_key_path().exists()

    @pytest.mark.parametrize("gone", [True, False], ids=["key-lost", "key-replaced"])
    def test_rows_stamped_under_another_key_have_no_baseline(self, runner, sandbox, gone):
        """Not ``changed``: under another key every keyed hash differs, which
        says nothing about the host config."""
        _seed_claude_code(sandbox, {"same": _SAME, "edited": _EDITED_OLD})
        _apply_claude_code(runner)
        _seed_claude_code(sandbox, {"same": _SAME, "edited": _EDITED_NEW})
        assert _states(runner) == {"same": "unchanged", "edited": "changed"}
        if gone:
            drift.drift_key_path().unlink()
        else:
            self._replace_key()

        assert _states(runner) == {"same": "no_baseline", "edited": "no_baseline"}
        assert drift.drift_key_path().exists() is not gone

    def test_a_skipped_source_wins_over_a_replaced_key(self, runner, sandbox, monkeypatch):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        self._replace_key()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/claude")

        assert _states(runner) == {"same": "not_inspected"}

    def test_an_import_under_a_new_key_does_not_turn_older_rows_into_changed(self, runner, sandbox):
        """Losing the key and importing one more entry creates a new key. The
        rows the old key stamped must not be compared under the new one."""
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        old_row = state.load_import_state().entries["same"]
        drift.drift_key_path().unlink()
        _seed_claude_code(sandbox, {"same": _SAME, "late": {"command": "uvx"}})

        _apply_claude_code(runner)

        assert state.load_import_state().entries["same"] == old_row
        assert _states(runner) == {"same": "no_baseline", "late": "unchanged"}

        # ``sync --apply`` backfills the stranded row under the current key.
        res = _sync(runner, "--apply", "--json")
        assert json.loads(res.stdout)["summary"]["backfilled"] == 1
        assert _states(runner) == {"same": "unchanged", "late": "unchanged"}
        assert state.load_import_state().entries["same"].drift_hash == _keyed_hash(
            _server("same", _SAME)
        )

    @pytest.mark.parametrize(
        ("argv", "action"),
        [
            (["status", "--json"], "status"),
            (["sync", "--plan", "--json"], "sync"),
            (["sync", "--apply", "--yes", "--json"], "sync"),
        ],
        ids=["status", "sync --plan", "sync --apply"],
    )
    def test_an_unusable_key_file_is_an_error_and_is_left_alone(
        self, runner, sandbox, argv, action
    ):
        """Not treated as absent: that would let ``--apply`` replace a key
        another row was stamped under, and would report keyed rows as changed."""
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        drift.drift_key_path().write_text("not a key\n", encoding="ascii")
        # Something for ``--apply`` to write, so it reaches for the key.
        _seed_claude_code(sandbox, {"same": _SAME, "late": {"command": "uvx"}})
        before = _mms_files()

        res = runner.invoke(host_group, argv)

        assert res.exit_code == 1, res.output
        doc = json.loads(res.stdout)
        assert (doc["action"], doc["ok"], doc["error"]) == (action, False, "mms_state_invalid")
        assert "import_state.toml.key" in doc["message"]
        assert "not a key" not in res.output
        assert _mms_files() == before

    def test_a_key_that_cannot_be_created_stops_the_apply_before_any_write(
        self, runner, sandbox, monkeypatch
    ):
        """The key is published with a hard link; a filesystem without them
        must not leave a registry written and a sidecar that is not."""
        import errno

        from memtomem_stm.utils import local_key

        def _no_hard_links(src, dst):
            raise OSError(errno.EPERM, "Operation not permitted")

        _seed_claude_code(sandbox, {"same": _SAME})
        monkeypatch.setattr(local_key.os, "link", _no_hard_links)

        res = _sync(runner, "--apply")

        assert res.exit_code == 1, res.output
        assert "import_state.toml.key" in res.output
        assert not state.registry_path().exists()
        assert not state.import_state_path().exists()
        assert not drift.drift_key_path().exists()

    def test_an_unusable_key_file_text_error(self, runner, sandbox):
        _seed_claude_code(sandbox, {"same": _SAME})
        _apply_claude_code(runner)
        drift.drift_key_path().write_text("not a key\n", encoding="ascii")

        res = _status(runner)

        assert res.exit_code == 1, res.output
        assert "Error:" in res.output and "import_state.toml.key" in res.output
        assert "Traceback" not in res.output


# ---------------------------------------------------------------------------
# The plan's closing line names a command only when it has something to do (#1402)
# ---------------------------------------------------------------------------

_NOTHING_LINE_RE = re.compile(r"^Nothing for `([^`]+)` to do\.$")


def _plan_closing(output: str) -> tuple[str, list[str]]:
    """``("run", argv)`` or ``("nothing", argv)`` — exactly one closing line.

    Matched by content, not position: orphan and not-inspected footers print
    after it.
    """
    found = []
    for ln in output.splitlines():
        if m := _CLOSING_LINE_RE.match(ln):
            found.append(("run", m.group(1)))
        elif m := _NOTHING_LINE_RE.match(ln):
            found.append(("nothing", m.group(1)))
    assert len(found) == 1, output
    kind, command = found[0]
    return kind, _hint_argv(command)


def _case_unchanged(runner, sandbox):
    _seed_claude_code(sandbox, {"a": {"command": "npx"}})
    _apply_claude_code(runner)
    return [], None


def _case_in_place_changed_without_force(runner, sandbox):
    _drift_changed(
        sandbox,
        runner,
        original={"command": "npx", "args": ["v1"]},
        drifted={"command": "npx", "args": ["v2"]},
    )
    return [], None


def _case_cross_host_changed_with_force(runner, sandbox):
    _seed_claude_code(sandbox, {"shared": {"command": "npx", "args": ["claude-args"]}})
    _apply_claude_code(runner)
    _seed_claude_code(sandbox, {})
    _seed_cursor_user(sandbox, {"shared": {"command": "npx", "args": ["cursor-args"]}})
    return ["--force"], None


def _case_orphan_no_baseline(runner, sandbox):
    _seed_claude_code(sandbox, {"a": {"command": "npx"}})
    _apply_claude_code(runner)
    s = state.load_import_state()
    s.entries.pop("a")
    state.save_import_state(s)
    _seed_claude_code(sandbox, {})
    return [], None


def _case_not_inspected(runner, sandbox):
    _seed_claude_code(sandbox, {"kept": {"command": "npx"}})
    _apply_claude_code(runner)
    (sandbox["home"] / ".claude.json").write_text("{not json", encoding="utf-8")
    return [], None


def _case_add(runner, sandbox):
    _seed_claude_code(sandbox, {"a": {"command": "npx"}})
    return [], lambda: "a" in state.load_registry().servers


def _case_project_local_add_acknowledged(runner, sandbox):
    _seed_dot_mcp_json(sandbox, {"local": {"command": "npx"}})
    return ["--allow-project-configs"], lambda: "local" in state.load_registry().servers


def _case_remove(runner, sandbox):
    _seed_claude_code(sandbox, {"a": {"command": "npx"}})
    _apply_claude_code(runner)
    _seed_claude_code(sandbox, {})
    return [], lambda: "a" not in state.load_registry().servers


def _case_backfill(runner, sandbox):
    _seed_claude_code(sandbox, {"a": {"command": "npx"}})
    _apply_claude_code(runner)
    s = state.load_import_state()
    s.entries.pop("a")
    state.save_import_state(s)
    return [], lambda: "a" in state.load_import_state().entries


def _case_cleanup(runner, sandbox):
    _seed_claude_code(sandbox, {"a": {"command": "npx"}})
    _apply_claude_code(runner)
    s = state.load_import_state()
    s.entries["ghost"] = s.entries["a"]
    state.save_import_state(s)
    return [], lambda: "ghost" not in state.load_import_state().entries


# Each setup returns the plan's extra flags and a read-back of what the named
# --apply writes, or None when it writes nothing. RESTAMP under ``--force`` and
# a REKEY-only run are covered by the existing follow-through tests
# (``TestSyncGuidanceIsFollowable.test_following_plan_force_closing_line_restamps``,
# ``TestRekey.test_a_rekey_is_a_write_even_when_nothing_else_is_pending``).
_PLAN_CLOSING_CASES = {
    "unchanged": _case_unchanged,
    "in-place-changed-without-force": _case_in_place_changed_without_force,
    "cross-host-changed-with-force": _case_cross_host_changed_with_force,
    "orphan-no-baseline": _case_orphan_no_baseline,
    "not-inspected": _case_not_inspected,
    "add": _case_add,
    "project-local-add-acknowledged": _case_project_local_add_acknowledged,
    "remove": _case_remove,
    "backfill": _case_backfill,
    "cleanup": _case_cleanup,
}


class TestSyncPlanNothingToApply:
    """The plan names `--apply` as the next step only when that run writes
    something; otherwise it says there is nothing for it to do (#1402)."""

    @pytest.fixture(autouse=True)
    def _no_live_claude_desktop(self, sandbox, monkeypatch):
        # Claude Desktop's config is under %APPDATA% on Windows, which the
        # sandbox's HOME/USERPROFILE do not cover; a real one would add an
        # ADD bucket to the no-op cases.
        monkeypatch.setenv("APPDATA", str(sandbox["home"]))

    @pytest.mark.parametrize("case", sorted(_PLAN_CLOSING_CASES))
    def test_the_closing_line_matches_what_the_named_apply_does(self, runner, sandbox, case):
        plan_args, wrote = _PLAN_CLOSING_CASES[case](runner, sandbox)

        plan = _sync(runner, "--plan", *plan_args)
        assert plan.exit_code == 0, plan.output
        kind, argv = _plan_closing(plan.output)
        # The command names the same flags the run previewed, either way.
        assert argv == ["--apply", *plan_args], plan.output
        # ``~/.mms`` does not exist yet when nothing was imported (the ADD cases).
        files = _mms_files() if state.mms_home().is_dir() else None

        res = _sync(runner, *argv, "--yes")

        # A gate refusal (exit 2) is neither side of the comparison.
        assert res.exit_code == 0, res.output
        if wrote is None:
            assert kind == "nothing", plan.output
            assert "Already synchronized. No changes." in res.output.splitlines()
            assert _mms_files() == files
        else:
            assert kind == "run", plan.output
            assert "Already synchronized" not in res.output
            assert wrote(), res.output

    def test_the_nothing_line_is_exact(self, runner, sandbox):
        _case_unchanged(runner, sandbox)

        res = _sync(runner)

        assert res.exit_code == 0, res.output
        assert res.output.splitlines()[-1] == "Nothing for `mms host sync --apply` to do."
        assert "to execute." not in res.output

    def test_the_nothing_line_keeps_the_flags_the_run_was_given(self, runner, sandbox):
        _case_unchanged(runner, sandbox)

        res = _sync(runner, "--plan", "--force", "--yes", "--allow-project-configs")

        assert res.exit_code == 0, res.output
        assert _plan_closing(res.output) == (
            "nothing",
            ["--apply", "--force", "--yes", "--allow-project-configs"],
        )

    def test_the_changed_footer_still_names_force_above_the_nothing_line(self, runner, sandbox):
        _case_in_place_changed_without_force(runner, sandbox)

        res = _sync(runner)

        assert res.exit_code == 0, res.output
        assert _footer_command(res.output) == ["--apply", "--force"]
        assert _plan_closing(res.output) == ("nothing", ["--apply"])
        lines = res.output.splitlines()
        footer_at = next(i for i, ln in enumerate(lines) if "differ in shape at host" in ln)
        assert footer_at < lines.index("Nothing for `mms host sync --apply` to do."), res.output

    @pytest.mark.parametrize("case", ["orphan-no-baseline", "not-inspected"])
    def test_skip_footers_print_after_the_nothing_line(self, runner, sandbox, case):
        _PLAN_CLOSING_CASES[case](runner, sandbox)

        res = _sync(runner)

        assert res.exit_code == 0, res.output
        lines = res.output.splitlines()
        nothing_at = lines.index("Nothing for `mms host sync --apply` to do.")
        footer = (
            "in registry without baseline"
            if case == "orphan-no-baseline"
            else "not inspected (kept)"
        )
        assert any(footer in ln for ln in lines[nothing_at + 1 :]), res.output


# ---------------------------------------------------------------------------
# Cursor, Codex and Claude Desktop configs that cannot be read (#1680)
# ---------------------------------------------------------------------------


_UNREADABLE = "host_config_unreadable"


def _codex_trust(cwd: Path, value: str = 'trust_level = "trusted"') -> str:
    return f"[projects.{json.dumps(str(cwd.resolve()), ensure_ascii=False)}]\n{value}\n"


class _HostFile:
    """One host config file holding the entry ``kept``, importable from its host."""

    def __init__(self, sandbox, kind: str, desktop: Path) -> None:
        home, cwd = sandbox["home"], sandbox["cwd"]
        self.host, self.label, self.path = {
            "cursor-user": ("cursor", "Cursor (user)", home / ".cursor" / "mcp.json"),
            "cursor-project": ("cursor", "Cursor (project)", cwd / ".cursor" / "mcp.json"),
            "codex-user": ("codex", "Codex CLI", home / ".codex" / "config.toml"),
            "codex-project": ("codex", "Codex CLI (project)", cwd / ".codex" / "config.toml"),
            "desktop": ("claude-desktop", "Claude Desktop", desktop),
        }[kind]
        self.toml = self.path.suffix == ".toml"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "codex-project":
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(_codex_trust(cwd), encoding="utf-8")
        self.write(
            '[mcp_servers.kept]\ncommand = "npx"\n',
            '{"mcpServers": {"kept": {"command": "npx"}}}',
        )

    def write(self, toml: str, json_text: str) -> None:
        self.path.write_text(toml if self.toml else json_text, encoding="utf-8")

    def import_(self, runner) -> None:
        res = runner.invoke(
            import_command, ["--from", self.host, "--apply", "--allow-project-configs"]
        )
        assert res.exit_code == 0, res.output
        assert state.load_import_state().entries["kept"].source_label == self.label


def _make_directory(f: _HostFile) -> None:
    f.path.unlink()
    f.path.mkdir()


def _make_parent_a_file(f: _HostFile) -> None:
    f.path.unlink()
    f.path.parent.rmdir()
    f.path.parent.write_text("", encoding="utf-8")


_BROKEN = {
    "directory": _make_directory,
    "unparsable": lambda f: f.write("{not valid", "{not valid"),
    "not-utf8": lambda f: f.path.write_bytes(b'\xff\xfe = "x"'),
    "list-collection": lambda f: f.write("mcp_servers = []\n", '{"mcpServers": []}'),
    "scalar-collection": lambda f: f.write("mcp_servers = 0\n", '{"mcpServers": 0}'),
    # TOML has no null and no non-table top level.
    "null-collection": lambda f: f.write('mcp_servers = ""\n', '{"mcpServers": null}'),
    "non-object": lambda f: f.write('mcp_servers = "x"\n', "[]"),
}
_REALLY_GONE = {
    "empty": lambda f: f.write("", "{}"),
    "empty-collection": lambda f: f.write("[mcp_servers]\n", '{"mcpServers": {}}'),
    "missing": lambda f: f.path.unlink(),
    "parent-is-a-file": _make_parent_a_file,
}
_HOST_KINDS = ["cursor-user", "cursor-project", "codex-user", "codex-project", "desktop"]


class TestUnreadableHostConfig:
    """A config that exists but cannot be read is skipped, not read as empty:
    ``sync --apply`` used to delete every entry baselined from it (#1680)."""

    @pytest.fixture(autouse=True)
    def _no_host_probe(self, monkeypatch):
        monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")

    @pytest.fixture
    def host_file(self, request, sandbox, monkeypatch):
        desktop = sandbox["home"] / "desktop" / "claude_desktop_config.json"
        monkeypatch.setattr(import_hosts, "_desktop_config_path", lambda: desktop)
        return _HostFile(sandbox, request.param, desktop)

    @pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
    @pytest.mark.parametrize("how", sorted(_BROKEN))
    @pytest.mark.parametrize("host_file", _HOST_KINDS, indirect=True)
    def test_entry_and_baseline_are_kept(self, runner, host_file, how, force):
        host_file.import_(runner)
        entry = state.load_registry().servers["kept"]
        baselines = state.load_import_state().entries
        _BROKEN[how](host_file)

        res = _status(runner, "--json")
        assert res.exit_code == 0, res.output
        [row] = json.loads(res.output)["entries"]
        assert (row["state"], row.get("reason")) == ("not_inspected", _UNREADABLE)

        res = _sync(runner, "--apply", *(["--force"] if force else []), "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["remove"] == []
        assert payload["summary"]["removed"] == 0
        assert payload["summary"]["restamped"] == 0
        assert payload["plan"]["not_inspected"] == [
            {"name": "kept", "source_label": host_file.label, "reason": _UNREADABLE}
        ]
        assert state.load_registry().servers == {"kept": entry}
        assert state.load_import_state().entries == baselines

    @pytest.mark.parametrize("how", sorted(_REALLY_GONE))
    @pytest.mark.parametrize("host_file", _HOST_KINDS, indirect=True)
    def test_a_readable_or_missing_config_still_removes_it(self, runner, host_file, how):
        host_file.import_(runner)
        _REALLY_GONE[how](host_file)

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["not_inspected"] == []
        assert [r["name"] for r in payload["plan"]["remove"]] == ["kept"]
        assert "kept" not in state.load_registry().servers
        assert "kept" not in state.load_import_state().entries

    @pytest.mark.parametrize("host_file", ["cursor-user"], indirect=True)
    def test_scan_names_only_the_unreadable_layer(self, runner, sandbox, host_file):
        host_file.write("", "{not valid")
        project = sandbox["cwd"] / ".cursor" / "mcp.json"
        project.parent.mkdir()
        project.write_text('{"mcpServers": {"p": {"command": "npx"}}}', encoding="utf-8")

        res = _scan(runner, "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["not_inspected"] == [{"source": "Cursor (user)", "reason": _UNREADABLE}]
        assert [r["name"] for r in payload["entries"]] == ["p"]


_USER_SRV = '[mcp_servers.user-srv]\ncommand = "npx"\n'


def _import_both_codex_layers(runner, sandbox) -> tuple[Path, dict]:
    cwd = sandbox["cwd"]
    user = sandbox["home"] / ".codex" / "config.toml"
    user.parent.mkdir()
    user.write_text(_USER_SRV + _codex_trust(cwd), encoding="utf-8")
    (cwd / ".codex").mkdir()
    (cwd / ".codex" / "config.toml").write_text(
        '[mcp_servers.proj-srv]\ncommand = "npx"\n', encoding="utf-8"
    )
    res = runner.invoke(import_command, ["--from", "codex", "--apply", "--allow-project-configs"])
    assert res.exit_code == 0, res.output
    baselines = state.load_import_state().entries
    assert {n: b.source_label for n, b in baselines.items()} == {
        "user-srv": "Codex CLI",
        "proj-srv": "Codex CLI (project)",
    }
    return user, baselines


# Codex user configs whose servers or trust decision for the cwd STM cannot read.
_CODEX_USER_UNREADABLE = {
    "unparsable": lambda cwd: "{not valid",
    "servers-list": lambda cwd: "mcp_servers = []\n",
    "servers-list-with-trust": lambda cwd: "mcp_servers = []\n" + _codex_trust(cwd),
    "projects-list": lambda cwd: "projects = []\n",
    "projects-list-with-servers": lambda cwd: "projects = []\n" + _USER_SRV,
    "slot-integer": lambda cwd: _USER_SRV + f"[projects]\n{json.dumps(str(cwd.resolve()), ensure_ascii=False)} = 3\n",
    "trust-list": lambda cwd: _USER_SRV + _codex_trust(cwd, "trust_level = []"),
    "trust-table": lambda cwd: _USER_SRV + _codex_trust(cwd, "trust_level = {}"),
    "trust-unknown": lambda cwd: _USER_SRV + _codex_trust(cwd, 'trust_level = "bogus"'),
    "trust-case": lambda cwd: _USER_SRV + _codex_trust(cwd, 'trust_level = "Trusted"'),
}


class TestUnreadableCodexUserConfig:
    """The user config admits the project layer, so a section of it STM cannot
    read is not a revoked trust either: both layers are kept (#1680)."""

    @pytest.fixture(autouse=True)
    def _only_codex(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
        # ``HOME`` does not cover Claude Desktop's path on Windows (%APPDATA%).
        absent = tmp_path / "desktop" / "absent.json"
        monkeypatch.setattr(import_hosts, "_desktop_config_path", lambda: absent)

    @pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
    @pytest.mark.parametrize("how", sorted(_CODEX_USER_UNREADABLE))
    def test_both_layers_are_kept(self, runner, sandbox, how, force):
        user, baselines = _import_both_codex_layers(runner, sandbox)
        registry = state.load_registry().servers
        user.write_text(_CODEX_USER_UNREADABLE[how](sandbox["cwd"]), encoding="utf-8")

        res = _sync(runner, "--apply", *(["--force"] if force else []), "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["remove"] == []
        assert sorted((r["name"], r["reason"]) for r in payload["plan"]["not_inspected"]) == [
            ("proj-srv", _UNREADABLE),
            ("user-srv", _UNREADABLE),
        ]
        assert state.load_registry().servers == registry
        assert state.load_import_state().entries == baselines

    @pytest.mark.parametrize(
        "trust", ['trust_level = "untrusted"', "", None], ids=["untrusted", "no-level", "no-slot"]
    )
    def test_a_revoked_trust_still_removes_the_project_entry(self, runner, sandbox, trust):
        user, _ = _import_both_codex_layers(runner, sandbox)
        slot = "" if trust is None else _codex_trust(sandbox["cwd"], trust)
        user.write_text(_USER_SRV + slot, encoding="utf-8")

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert [r["name"] for r in payload["plan"]["remove"]] == ["proj-srv"]
        assert payload["plan"]["not_inspected"] == []
        assert set(state.load_registry().servers) == {"user-srv"}

    @pytest.mark.parametrize("force", [False, True], ids=["apply", "apply-force"])
    @pytest.mark.parametrize("text", ["{not valid", "mcp_servers = []\n"])
    def test_an_unreadable_project_config_leaves_the_user_layer_inspected(
        self, runner, sandbox, text, force
    ):
        _, baselines = _import_both_codex_layers(runner, sandbox)
        registry = state.load_registry().servers
        (sandbox["cwd"] / ".codex" / "config.toml").write_text(text, encoding="utf-8")

        res = _status(runner, "--json")
        assert res.exit_code == 0, res.output
        assert {r["name"]: r["state"] for r in json.loads(res.output)["entries"]} == {
            "user-srv": "unchanged",
            "proj-srv": "not_inspected",
        }

        res = _sync(runner, "--apply", *(["--force"] if force else []), "--yes", "--json")
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["plan"]["remove"] == []
        assert [(r["name"], r["reason"]) for r in payload["plan"]["not_inspected"]] == [
            ("proj-srv", _UNREADABLE)
        ]
        assert state.load_registry().servers == registry
        assert state.load_import_state().entries == baselines

    def test_another_projects_malformed_slot_is_not_a_gap(self, runner, sandbox):
        """Only the current directory's slot is read, so only it can be a gap."""
        user, baselines = _import_both_codex_layers(runner, sandbox)
        user.write_text(
            _USER_SRV + _codex_trust(sandbox["cwd"]) + '[projects."/other"]\ntrust_level = []\n',
            encoding="utf-8",
        )

        res = _sync(runner, "--apply", "--yes", "--json")

        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert (payload["plan"]["remove"], payload["plan"]["not_inspected"]) == ([], [])
        assert payload["summary"]["unchanged"] == 2
        assert state.load_import_state().entries == baselines

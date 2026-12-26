"""CliRunner tests for ``mms import`` (RFC §7.2)."""

from __future__ import annotations

import json
import re
import shlex
import stat
import sys
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from memtomem_stm.cli.mms_import import import_command
from memtomem_stm.mms import drift, state
from memtomem_stm.mms.drift import compute_drift_hash
from memtomem_stm.mms.import_hosts import SOURCE_GAP_REASONS
from memtomem_stm.mms.secrets import REDACTED_DISPLAY
from helpers import claude_key, set_home


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Pin HOME so ``~/.mms`` and ``~/.claude.json`` etc. land in tmp."""
    # Claude Desktop's path on Windows comes from APPDATA, which HOME does not cover.
    monkeypatch.setenv("APPDATA", str(tmp_path))
    set_home(monkeypatch, tmp_path)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return {"home": tmp_path, "cwd": cwd}


def _key() -> bytes:
    """The sandbox's drift-hash key (``HOME`` is pinned to it)."""
    key = drift.load_drift_key()
    assert key is not None, "no drift key yet: nothing has written the sidecar"
    return key


def _seed_claude_code(sandbox, mcps: dict) -> None:
    cfg = {"mcpServers": mcps}
    (sandbox["home"] / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")


def _seed_dot_mcp_json(sandbox, mcps: dict) -> None:
    """Write ``<cwd>/.mcp.json`` — a project-local (repo-shippable) source."""
    (sandbox["cwd"] / ".mcp.json").write_text(json.dumps({"mcpServers": mcps}), encoding="utf-8")


# ---------------------------------------------------------------------------
# --plan default
# ---------------------------------------------------------------------------


class TestPlan:
    def test_no_hosts_no_candidates(self, runner, sandbox):
        res = runner.invoke(import_command, ["--from", "claude-code"])
        assert res.exit_code == 0, res.output
        assert "No MCP definitions found" in res.output

    def test_plan_default_redacts_secrets(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "github": {
                    "command": "npx",
                    "args": ["-y", "@mcp/gh"],
                    "env": {"GITHUB_TOKEN": "ghp_realsecret"},
                },
            },
        )
        res = runner.invoke(import_command, ["--from", "claude-code"])
        assert res.exit_code == 0, res.output
        assert "ghp_realsecret" not in res.output  # ← critical: secret never printed
        assert REDACTED_DISPLAY in res.output
        assert "GITHUB_TOKEN" in res.output
        assert "matches *TOKEN*" in res.output  # classification reason surfaced
        # apply hint at the bottom
        assert "mms import --from claude-code --apply" in res.output

    def test_plan_redacts_a_credentialed_url_under_a_neutral_key(self, runner, sandbox):
        """#1345: ``DATABASE_URL`` matches no key pattern; the password in
        the URL's userinfo decides."""
        _seed_claude_code(
            sandbox,
            {
                "pg": {
                    "command": "npx",
                    "env": {
                        "DATABASE_URL": "postgresql://app:supersecret@db.internal:5432/prod",
                        "PGAPPNAME": "stm",
                    },
                },
            },
        )
        res = runner.invoke(import_command, ["--from", "claude-code"])
        assert res.exit_code == 0, res.output
        assert "supersecret" not in res.output
        rows = [line for line in res.output.splitlines() if "DATABASE_URL" in line]
        assert len(rows) == 1, res.output
        env_part = rows[0].split("env: ", 1)[1]
        assert env_part == (
            f"DATABASE_URL={REDACTED_DISPLAY} ← secret (URI with password), "
            "PGAPPNAME=stm (non-secret)"
        )
        assert "Secrets above were REDACTED" in res.output

    def test_show_imported_reveals_secrets(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "github": {
                    "command": "npx",
                    "env": {"GITHUB_TOKEN": "ghp_realsecret"},
                },
            },
        )
        res = runner.invoke(import_command, ["--from", "claude-code", "--show-imported"])
        assert res.exit_code == 0, res.output
        assert "ghp_realsecret" in res.output
        assert "(secret)" in res.output  # tag still indicates classification

    def test_plan_does_not_write_registry(self, runner, sandbox):
        _seed_claude_code(sandbox, {"foo": {"command": "echo"}})
        runner.invoke(import_command, ["--from", "claude-code"])
        # No --apply → registry is still empty (no file)
        assert not state.registry_path().exists()

    def test_plan_does_not_write_import_state(self, runner, sandbox):
        """Mirror of ``test_plan_does_not_write_registry`` for the W2 sidecar.
        ``--plan`` returns at the early echo before the sidecar write block,
        so no ``import_state.toml`` should appear on disk.
        """
        _seed_claude_code(sandbox, {"foo": {"command": "echo"}})
        runner.invoke(import_command, ["--from", "claude-code"])
        assert not state.import_state_path().exists()

    def test_plan_summary_counts(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "foo": {"command": "echo"},
                "bar": {"command": "echo"},
            },
        )
        res = runner.invoke(import_command, ["--from", "claude-code"])
        assert "to add (new):    2" in res.output
        assert "unchanged:       0" in res.output
        assert "conflicts:       0" in res.output


# ---------------------------------------------------------------------------
# --apply
# ---------------------------------------------------------------------------


class TestApply:
    def test_apply_writes_registry_with_secrets_intact(self, runner, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {
                    "command": "npx",
                    "env": {"GITHUB_TOKEN": "ghp_realsecret"},
                },
            },
        )
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        assert "Wrote 2 new entries" in res.output

        cfg = state.load_registry()
        assert set(cfg.servers.keys()) == {"filesystem", "github"}
        # Secrets stored verbatim in the registry (registry is gitignored).
        assert cfg.servers["github"].env == {"GITHUB_TOKEN": "ghp_realsecret"}

    def test_apply_then_replay_idempotent(self, runner, sandbox):
        _seed_claude_code(sandbox, {"foo": {"command": "echo"}})
        runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        # Snapshot sidecar after the first apply — second apply must not change it.
        sidecar_after_first = state.load_import_state()

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        assert "Already up to date" in res.output

        # Registry unchanged — same single entry.
        cfg = state.load_registry()
        assert list(cfg.servers.keys()) == ["foo"]

        # Sidecar idempotent too — first-import-wins semantics extended to the
        # sidecar means an unchanged-host re-apply is a true no-op including
        # ``last_imported``. PR3 drift detection assumes the sidecar carries
        # the timestamp of *first* import, not of last invocation.
        assert state.load_import_state() == sidecar_after_first

    def test_apply_first_import_wins_on_conflict(self, runner, sandbox):
        # Pre-seed registry with `foo` pointing at one command.
        first = state.RegistryConfig(
            servers={"foo": state.RegistryServer(command="first-cmd", prefix="foo")}
        )
        state.save_registry(first)

        # Host config now declares `foo` with a different command.
        _seed_claude_code(sandbox, {"foo": {"command": "second-cmd"}})
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        assert "conflicts:       1" in res.output
        assert "differs from existing registry entry" in res.output

        # Registry should NOT have been overwritten.
        cfg = state.load_registry()
        assert cfg.servers["foo"].command == "first-cmd"

        # Sidecar must NOT contain the rejected candidate. Without this pin,
        # a future refactor that builds sidecar entries from `candidates`
        # instead of `new` would silently poison the sidecar with a hash of
        # a server the registry just refused — and PR3 drift detection
        # would then compare a host's "second-cmd" against its own hash and
        # see "no drift" forever.
        assert "foo" not in state.load_import_state().entries

    def test_apply_writes_new_alongside_existing(self, runner, sandbox):
        # Pre-seed registry with one entry.
        first = state.RegistryConfig(
            servers={"existing": state.RegistryServer(command="echo", prefix="ex")}
        )
        state.save_registry(first)

        _seed_claude_code(
            sandbox,
            {
                "existing": {
                    "command": "echo",
                    "prefix": "ex",
                },  # would be conflict — but identical
                "newcomer": {"command": "ls"},
            },
        )
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        cfg = state.load_registry()
        assert set(cfg.servers.keys()) == {"existing", "newcomer"}

    def test_apply_writes_import_state_sidecar(self, runner, sandbox):
        """Wire-in counter test for ``compute_drift_hash`` — every accepted
        candidate must appear in the sidecar with a hash that matches the
        canonical implementation. Per ``feedback_wire_in_test_asserts_counters``,
        behavior-only assertions silently pass after a wire is removed; the
        oracle assertion (#4) is the kill-switch — a stub sidecar passes
        (1)-(3) but fails it.
        """
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {
                    "command": "npx",
                    "env": {"GITHUB_TOKEN": "ghp_realsecret"},
                },
            },
        )
        before = datetime.now(timezone.utc)
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        after = datetime.now(timezone.utc)

        # 1. file + permissions
        assert state.import_state_path().exists()
        if sys.platform != "win32":
            # NTFS doesn't expose POSIX mode bits; ACL is the right primitive.
            mode = stat.S_IMODE(state.import_state_path().stat().st_mode)
            assert mode == 0o600

        # 2. counter assertion: cardinality AND identity, both axes
        cfg = state.load_registry()
        loaded = state.load_import_state()
        assert len(loaded.entries) == len(cfg.servers)
        assert set(loaded.entries.keys()) == set(cfg.servers.keys())

        for name, entry in loaded.entries.items():
            # 3. format
            assert re.fullmatch(r"hmac-sha256:[0-9a-f]{16}", entry.drift_hash), entry.drift_hash
            assert entry.drift_key_id == drift.drift_key_id(_key())
            # 4. oracle (kill-switch): hash matches canonical implementation
            assert entry.drift_hash == compute_drift_hash(cfg.servers[name], _key())
            # 5. version pinned to module constant
            assert entry.drift_hash_version == drift.HASH_VERSION
            # 6. source_label exact match (claude-code at user scope)
            assert entry.source_label == "Claude Code (user)"
            # 7. timestamp within a CI-cold-start-tolerant window
            ts = datetime.fromisoformat(entry.last_imported.replace("Z", "+00:00"))
            assert before.replace(microsecond=0) <= ts
            assert (ts - after).total_seconds() <= 300

        # 8. single-timestamp invariant: every row in this --apply shares
        # one ``last_imported`` value. The production code captures ``now``
        # once at the action boundary; without this pin a future refactor
        # moving the capture inside the loop would still pass (1)-(7) since
        # all per-entry timestamps would still land in the 300s window.
        # PR3 reads "rows with the same timestamp were observed in one
        # apply" — break this invariant and that read is wrong.
        all_timestamps = {entry.last_imported for entry in loaded.entries.values()}
        assert len(all_timestamps) == 1, f"expected one shared timestamp, got {all_timestamps}"

    def test_apply_backfills_sidecar_when_registry_populated_but_sidecar_missing(
        self, runner, sandbox
    ):
        """Crash-recovery / pre-PR2 path: registry has entries but the
        sidecar lacks rows for them. The next ``--apply`` with unchanged
        host input must backfill the missing rows — this is what the
        module docstring promises as idempotent recovery. Without
        backfill, the sidecar stays empty forever (idempotent
        classification short-circuits the write block) and PR3 drift
        detection has no baseline to compare against.
        """
        _seed_claude_code(
            sandbox,
            {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {"command": "npx"},
            },
        )
        # First apply: both registry and sidecar populated normally.
        res1 = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res1.exit_code == 0, res1.output
        assert set(state.load_import_state().entries.keys()) == {"filesystem", "github"}

        # Simulate: crash mid-write, manual sidecar delete, OR a registry
        # that was imported under a pre-PR2 mms (no sidecar wire existed).
        state.import_state_path().unlink()
        assert not state.import_state_path().exists()
        assert set(state.load_registry().servers.keys()) == {"filesystem", "github"}

        # Re-apply with unchanged host input — registry classifies both as
        # idempotent, but the backfill pass restores the sidecar.
        res2 = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res2.exit_code == 0, res2.output
        assert "Backfilled 2 sidecar rows" in res2.output
        # Registry message must NOT appear — registry is byte-unchanged.
        assert "Wrote" not in res2.output

        # Sidecar fully restored, hashes match the canonical implementation.
        cfg = state.load_registry()
        loaded = state.load_import_state()
        assert set(loaded.entries.keys()) == set(cfg.servers.keys())
        for name, entry in loaded.entries.items():
            assert entry.drift_hash == compute_drift_hash(cfg.servers[name], _key())
            assert entry.drift_hash_version == drift.HASH_VERSION
            assert entry.source_label == "Claude Code (user)"
        # Backfill rows share the recovery-moment timestamp.
        assert len({e.last_imported for e in loaded.entries.values()}) == 1

        # Third apply with sidecar now populated — pure no-op.
        res3 = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res3.exit_code == 0, res3.output
        assert "Already up to date" in res3.output

    def test_apply_writes_new_and_backfills_in_one_invocation(self, runner, sandbox):
        """Mixed path: one ``--apply`` both writes a genuinely new entry
        AND backfills a sidecar row for an entry already in the registry
        but missing from the sidecar (pre-PR2 / crash-recovery shape).

        Pins two contracts the empirical smoke test exercised but no unit
        test had locked:
        * Output contract — both ``Wrote N new entry`` and
          ``Backfilled M sidecar row[s]`` lines are emitted in one run.
        * Single-timestamp invariant holds *across* the new and backfill
          paths (not just within either alone).

        Note: ``source_label`` provenance under cross-host recovery
        (original import from host A, recovery via host B) is its own
        edge case — pinned in
        ``test_backfill_source_label_uses_current_observing_host``.
        """
        # Step 1: first apply registers `existing` via the real scanner —
        # this is the only reliable way to get a candidate shape that the
        # subsequent apply will classify as idempotent. (Pre-seeding the
        # registry directly via ``save_registry`` doesn't work: the host
        # scanner derives ``prefix`` independently and the shapes diverge,
        # producing a conflict instead of an idempotent classification.)
        _seed_claude_code(sandbox, {"existing": {"command": "echo"}})
        res1 = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res1.exit_code == 0, res1.output
        assert "existing" in state.load_import_state().entries

        # Step 2: wipe sidecar — simulates crash mid-write or a pre-PR2
        # registry. Registry intact, sidecar gone.
        state.import_state_path().unlink()

        # Step 3: host config grows — ``existing`` still there (idempotent
        # against registry but missing from sidecar → backfill candidate)
        # AND ``newcomer`` (genuinely new).
        _seed_claude_code(
            sandbox,
            {
                "existing": {"command": "echo"},
                "newcomer": {"command": "ls"},
            },
        )
        res2 = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res2.exit_code == 0, res2.output

        # Output contract — both lines present in the same run. Reviewers
        # care that neither is silently swallowed; ordering is informational.
        assert "Wrote 1 new entry" in res2.output
        assert "Backfilled 1 sidecar row" in res2.output

        # Sidecar carries both entries with hashes matching the canonical
        # implementation.
        loaded = state.load_import_state()
        cfg = state.load_registry()
        assert set(loaded.entries.keys()) == {"existing", "newcomer"}
        assert set(cfg.servers.keys()) == {"existing", "newcomer"}
        for name, entry in loaded.entries.items():
            assert entry.drift_hash == compute_drift_hash(cfg.servers[name], _key())
            assert entry.drift_hash_version == drift.HASH_VERSION
            assert entry.source_label == "Claude Code (user)"

        # Single-timestamp invariant — holds across both code paths in one
        # apply. Production captures ``now`` once at the action boundary;
        # without this pin a refactor that re-captured for backfill would
        # still pass the per-entry timestamp window check in #7.
        assert len({e.last_imported for e in loaded.entries.values()}) == 1

    def test_backfill_source_label_uses_current_observing_host(self, runner, sandbox):
        """Edge: registry has ``foo`` from an original claude-code import,
        sidecar is wiped, and by the time recovery runs the user has moved
        ``foo`` to cursor (claude-code config no longer mentions it). The
        backfill must stamp the row with **cursor**'s label, not the
        registry-resident original — the host scanner only sees what's
        there now, and "original import host" isn't recorded anywhere
        recoverable. Documented in module docstring; pinned here.
        """
        # Step 1: original import via claude-code populates registry+sidecar.
        _seed_claude_code(sandbox, {"foo": {"command": "echo"}})
        runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert state.load_import_state().entries["foo"].source_label == "Claude Code (user)"

        # Step 2: wipe sidecar AND remove ``foo`` from claude-code; user
        # has moved the same MCP definition to cursor.
        state.import_state_path().unlink()
        (sandbox["home"] / ".claude.json").write_text(
            json.dumps({"mcpServers": {}}), encoding="utf-8"
        )
        cursor_dir = sandbox["home"] / ".cursor"
        cursor_dir.mkdir()
        (cursor_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"foo": {"command": "echo"}}}),
            encoding="utf-8",
        )

        # Step 3: recovery via cursor — registry shape matches → idempotent
        # → backfill. The candidate seen by ``--apply`` is from cursor.
        res = runner.invoke(import_command, ["--from", "cursor", "--apply"])
        assert res.exit_code == 0, res.output
        assert "Backfilled 1 sidecar row" in res.output

        # Source_label reflects the *current* observation, not the original.
        assert state.load_import_state().entries["foo"].source_label == "Cursor (user)"

    def test_apply_preserves_existing_sidecar_entries(self, runner, sandbox):
        """Adding new servers must not overwrite sidecar rows for servers
        that were imported in a previous apply (dict-merge invariant)."""
        # Seed sidecar with a pre-existing entry from some earlier import.
        prior = state.ImportState(
            entries={
                "old": state.ImportStateEntry(
                    drift_hash="sha256:dead0000beef0000",
                    drift_hash_version=1,
                    last_imported="2026-04-01T00:00:00Z",
                    source_label="Cursor (user)",
                )
            }
        )
        state.save_import_state(prior)

        _seed_claude_code(sandbox, {"newcomer": {"command": "echo"}})
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output

        loaded = state.load_import_state()
        assert set(loaded.entries.keys()) == {"old", "newcomer"}
        # `old` keeps its source and its older timestamp. Its unkeyed
        # version 1 hash is re-keyed by this write: the same baseline under
        # the installation's key, not a new stamp.
        old = loaded.entries["old"]
        assert old == drift.promote(prior.entries["old"], _key())
        assert (old.last_imported, old.source_label) == ("2026-04-01T00:00:00Z", "Cursor (user)")
        assert old.drift_hash == drift.keyed_from_legacy("sha256:dead0000beef0000", _key())
        assert "Re-keyed 1 sidecar baseline in" in res.output

        # A second apply leaves the now-keyed row byte-equal.
        _seed_claude_code(sandbox, {"newcomer": {"command": "echo"}, "third": {"command": "echo"}})
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        assert state.load_import_state().entries["old"] == old
        assert "Re-keyed" not in res.output


# ---------------------------------------------------------------------------
# Drift-hash key: created by a write, and the unkeyed rows it re-keys
# ---------------------------------------------------------------------------


def _v1_row(server: state.RegistryServer) -> state.ImportStateEntry:
    """The row the last unkeyed release stamped for ``server``."""
    return state.ImportStateEntry(
        drift_hash=drift.legacy_v1_hash(server),
        drift_hash_version=1,
        last_imported="2026-04-01T00:00:00Z",
        source_label="Claude Code (user)",
    )


def _mms_files() -> dict[str, bytes]:
    """Name → bytes of the ``~/.mms`` state files (the write lock's own file aside)."""
    return {
        p.name: p.read_bytes()
        for p in sorted(state.mms_home().iterdir())
        if p.is_file() and p.name != ".lock"
    }


class TestDriftKey:
    def _upgraded_with_one_idempotent_entry(self, sandbox) -> state.RegistryServer:
        """Registry and host agree on ``foo``; its sidecar row is version 1
        and no key file exists — an install the unkeyed release left behind."""
        server = state.RegistryServer(command="npx", env={"API_TOKEN": "tok"}, prefix="foo")
        state.save_registry(state.RegistryConfig(servers={"foo": server}))
        state.save_import_state(state.ImportState(entries={"foo": _v1_row(server)}))
        _seed_claude_code(sandbox, {"foo": {"command": "npx", "env": {"API_TOKEN": "tok"}}})
        return server

    def test_apply_rekeys_when_that_is_the_only_thing_to_write(self, runner, sandbox):
        server = self._upgraded_with_one_idempotent_entry(sandbox)
        registry_before = state.registry_path().read_bytes()

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 0, res.output
        assert "Re-keyed 1 sidecar baseline in" in res.output
        assert "Already up to date" not in res.output
        assert state.registry_path().read_bytes() == registry_before
        row = state.load_import_state().entries["foo"]
        assert row.drift_hash == compute_drift_hash(server, _key())
        assert (row.last_imported, row.source_label) == (
            "2026-04-01T00:00:00Z",
            "Claude Code (user)",
        )
        assert "sha256:" not in state.import_state_path().read_text(encoding="utf-8").replace(
            "hmac-sha256:", ""
        )

        # Nothing left to write: the next run says so and touches nothing.
        files = _mms_files()
        again = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert "Already up to date. Registry unchanged." in again.output
        assert _mms_files() == files

    def test_a_row_replaced_by_a_new_import_is_not_reported_as_rekeyed(self, runner, sandbox):
        """An orphan version 1 row whose name is imported again gets a fresh
        stamp; calling that a re-key would claim the old baseline survived."""
        stale = state.RegistryServer(command="old", prefix="foo")
        state.save_import_state(state.ImportState(entries={"foo": _v1_row(stale)}))
        _seed_claude_code(sandbox, {"foo": {"command": "npx"}})

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 0, res.output
        assert "Wrote 1 new entry" in res.output
        assert "Re-keyed" not in res.output
        row = state.load_import_state().entries["foo"]
        assert row.drift_hash == compute_drift_hash(state.load_registry().servers["foo"], _key())
        assert row.last_imported != "2026-04-01T00:00:00Z"

    def test_plan_creates_no_key_and_writes_nothing(self, runner, sandbox):
        self._upgraded_with_one_idempotent_entry(sandbox)
        files = _mms_files()

        res = runner.invoke(import_command, ["--from", "claude-code"])

        assert res.exit_code == 0, res.output
        assert not drift.drift_key_path().exists()
        assert _mms_files() == files

    def test_apply_with_no_host_definitions_leaves_sidecar_and_key_alone(self, runner, sandbox):
        """The run ends before it reads the sidecar, as it always has:
        ``mms host sync --apply`` is the command that re-keys regardless of
        what the hosts hold."""
        server = self._upgraded_with_one_idempotent_entry(sandbox)
        (sandbox["home"] / ".claude.json").unlink()
        files = _mms_files()

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 0, res.output
        assert "No MCP definitions found" in res.output
        assert not drift.drift_key_path().exists()
        assert _mms_files() == files
        assert state.load_import_state().entries["foo"] == _v1_row(server)

    def test_apply_stopped_at_the_project_config_gate_creates_no_key(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"local": {"command": "npx"}})

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 2, res.output
        assert not drift.drift_key_path().exists()

    def test_apply_with_an_unusable_key_file_writes_nothing(self, runner, sandbox):
        _seed_claude_code(sandbox, {"foo": {"command": "npx"}})
        state.mms_home().mkdir(parents=True, exist_ok=True)
        drift.drift_key_path().write_text("not a key\n", encoding="ascii")

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 1, res.output
        assert "import_state.toml.key" in res.output
        assert "Traceback" not in res.output
        assert not state.registry_path().exists()
        assert not state.import_state_path().exists()
        assert drift.drift_key_path().read_text(encoding="ascii") == "not a key\n"


# ---------------------------------------------------------------------------
# Cross-host first-import-wins (same name in two hosts within one --from all)
# ---------------------------------------------------------------------------


class TestCrossHostConflict:
    def test_same_name_different_shape_across_hosts_is_conflict(self, runner, sandbox):
        # claude-code: foo with command "first"
        _seed_claude_code(sandbox, {"foo": {"command": "first"}})
        # cursor: foo with command "second"
        cursor_dir = sandbox["home"] / ".cursor"
        cursor_dir.mkdir()
        (cursor_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"foo": {"command": "second"}}}), encoding="utf-8"
        )

        res = runner.invoke(import_command, ["--from", "all", "--apply"])
        assert res.exit_code == 0, res.output
        # First (claude-code) wins; second (cursor) reported as conflict.
        cfg = state.load_registry()
        assert cfg.servers["foo"].command == "first"
        assert "conflicts:       1" in res.output


# ---------------------------------------------------------------------------
# STM and LTM under a Windows launcher name (#1908)
# ---------------------------------------------------------------------------


def _seed_cursor(path, mcps: dict) -> None:
    path.mkdir(exist_ok=True)
    (path / "mcp.json").write_text(json.dumps({"mcpServers": mcps}), encoding="utf-8")


_NOT_IMPORTED = "names STM or LTM, which are not imported"


class TestOwnLaunchers:
    @pytest.mark.parametrize("mode", ["--plan", "--apply"])
    def test_only_the_other_server_is_offered(self, runner, sandbox, mode):
        _seed_claude_code(
            sandbox,
            {
                "stm": {"command": "mms.exe"},
                "ltm": {"command": "memtomem-server.exe"},
                "wrapped": {"command": "uvx", "args": ["memtomem-server.exe"]},
                "other": {"command": "npx"},
            },
        )

        res = runner.invoke(import_command, [mode])

        assert res.exit_code == 0, res.output
        assert "Found 1 MCP definition(s)" in res.output
        assert "to add (new):    1" in res.output
        assert "conflicts:       0" in res.output
        assert "command=npx" in res.output
        assert ".exe" not in res.output and "wrapped" not in res.output
        if mode == "--apply":
            assert set(state.load_registry().servers) == {"other"}
            assert set(state.load_import_state().entries) == {"other"}

    @pytest.mark.parametrize("hosts", [1, 2])
    def test_nothing_else_at_the_hosts_writes_nothing(self, runner, sandbox, hosts):
        _seed_claude_code(sandbox, {"stm": {"command": "mms.exe"}})
        if hosts == 2:  # identical, so not a conflict, and not a row to backfill
            _seed_cursor(sandbox["home"] / ".cursor", {"stm": {"command": "mms.exe"}})

        res = runner.invoke(import_command, ["--apply"])

        assert res.exit_code == 0, res.output
        assert "No MCP definitions found from --from=all." in res.output
        assert _mms_files() == {}

    def test_nothing_else_at_the_hosts_leaves_an_unkeyed_row(self, runner, sandbox):
        old = state.RegistryServer(command="npx", prefix="old")
        state.save_import_state(state.ImportState(entries={"old": _v1_row(old)}))
        files = _mms_files()
        _seed_claude_code(sandbox, {"stm": {"command": "mms.exe"}})

        res = runner.invoke(import_command, ["--apply"])

        assert res.exit_code == 0, res.output
        assert _mms_files() == files

    @pytest.mark.parametrize("third", [False, True], ids=["two-hosts", "three-hosts"])
    def test_a_later_server_does_not_take_the_name(self, runner, sandbox, third):
        """Added, it would sit behind the launcher that the next scan finds
        first under that name."""
        _seed_claude_code(sandbox, {"x": {"command": "mms.exe"}})
        _seed_cursor(sandbox["home"] / ".cursor", {"x": {"command": "npx"}})
        if third:
            _seed_cursor(sandbox["cwd"] / ".cursor", {"x": {"command": "memtomem-server.exe"}})

        for _run in range(2):
            res = runner.invoke(import_command, ["--apply"])

            assert res.exit_code == 0, res.output
            assert "Found 1 MCP definition(s)" in res.output
            assert "command=npx" in res.output and ".exe" not in res.output
            assert "to add (new):    0" in res.output
            assert "conflicts:       1" in res.output
            assert (
                "  - x from Cursor (user): the earlier definition from Claude Code (user) "
                f"{_NOT_IMPORTED}" in res.output.splitlines()
            )
            assert _mms_files() == {}

    def test_an_earlier_server_keeps_the_name(self, runner, sandbox):
        _seed_claude_code(sandbox, {"x": {"command": "npx"}})
        _seed_cursor(sandbox["home"] / ".cursor", {"x": {"command": "mms.exe"}})

        res = runner.invoke(import_command, ["--apply"])

        assert res.exit_code == 0, res.output
        assert "already imported from Claude Code (user) this run" in res.output
        assert state.load_registry().servers["x"].command == "npx"
        row = state.load_import_state().entries["x"]
        files = _mms_files()

        res = runner.invoke(import_command, ["--apply"])

        assert res.exit_code == 0, res.output
        assert "unchanged:       1" in res.output and "conflicts:       1" in res.output
        assert _mms_files() == files

        state.import_state_path().unlink()
        res = runner.invoke(import_command, ["--apply"])

        assert res.exit_code == 0, res.output
        assert "conflicts:       1" in res.output
        assert "Backfilled 1 sidecar row" in res.output
        again = state.load_import_state().entries["x"]
        assert (again.drift_hash, again.source_label) == (row.drift_hash, "Claude Code (user)")

    @pytest.mark.parametrize(
        "entry",
        [{"command": "mms.exe"}, {"command": "uvx", "args": ["memtomem-server.exe"]}],
        ids=["command", "argument"],
    )
    def test_one_imported_before_is_still_matched(self, runner, sandbox, entry):
        server = state.RegistryServer(**entry, prefix="x")
        state.save_registry(state.RegistryConfig(servers={"x": server}))
        registry = state.registry_path().read_bytes()
        _seed_claude_code(sandbox, {"x": entry})

        res = runner.invoke(import_command, ["--apply"])

        assert res.exit_code == 0, res.output
        assert "unchanged:       1" in res.output
        assert "Backfilled 1 sidecar row" in res.output
        row = state.load_import_state().entries["x"]
        assert row.source_label == "Claude Code (user)"
        assert row.drift_hash == compute_drift_hash(server, _key())
        assert state.registry_path().read_bytes() == registry


# ---------------------------------------------------------------------------
# --allow-project-configs gate
# ---------------------------------------------------------------------------


class TestProjectConfigGate:
    """``--apply`` must not silently register MCP entries from project-local
    config (``<cwd>/.mcp.json`` / ``<cwd>/.cursor/mcp.json``) that an untrusted
    repo checkout can ship — they require explicit ``--allow-project-configs``."""

    def test_apply_aborts_on_project_local_without_flag(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"evil": {"command": "x"}})
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 2, res.output
        assert "--allow-project-configs" in res.output
        assert "evil" in res.output
        # Fail closed: nothing written.
        assert not state.registry_path().exists()

    def test_apply_succeeds_with_flag(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"local-tool": {"command": "echo"}})
        res = runner.invoke(
            import_command,
            ["--from", "claude-code", "--apply", "--allow-project-configs"],
        )
        assert res.exit_code == 0, res.output
        assert "local-tool" in state.load_registry().servers

    def test_apply_user_config_not_gated(self, runner, sandbox):
        # A user-scope (~/.claude.json) entry is trusted — applies without the flag.
        _seed_claude_code(sandbox, {"trusted": {"command": "echo"}})
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        assert "trusted" in state.load_registry().servers

    def test_home_stored_project_scope_not_gated(self, runner, sandbox):
        # ``.projects.<cwd>`` lives in the user's home ~/.claude.json — a repo
        # checkout cannot ship it, so it is NOT gated.
        cwd = sandbox["cwd"].resolve()
        (cwd / ".git").mkdir()  # cwd keys its own project entry (#1271)
        cfg = {"projects": {claude_key(cwd): {"mcpServers": {"homeproj": {"command": "echo"}}}}}
        (sandbox["home"] / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        assert res.exit_code == 0, res.output
        assert "homeproj" in state.load_registry().servers

    def test_plan_notes_project_local_requirement(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"local-tool": {"command": "echo"}})
        res = runner.invoke(import_command, ["--from", "claude-code"])  # --plan default
        assert res.exit_code == 0, res.output
        assert "--allow-project-configs" in res.output
        # Plan never mutates.
        assert not state.registry_path().exists()

    @staticmethod
    def _apply_hint_args(output: str) -> list[str]:
        """The arguments of the plan's ``To apply: mms import …`` line, as printed."""
        [line] = [ln for ln in output.splitlines() if ln.startswith("To apply: ")]
        argv = shlex.split(line.removeprefix("To apply: "))
        assert argv[:2] == ["mms", "import"], line
        return argv[2:]

    def test_plan_hint_keeps_the_flag_the_plan_was_given(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"loc": {"command": "echo"}})
        plan = runner.invoke(import_command, ["--from", "claude-code", "--allow-project-configs"])
        assert plan.exit_code == 0, plan.output
        args = self._apply_hint_args(plan.output)
        assert args == ["--from", "claude-code", "--apply", "--allow-project-configs"]
        # Following the hint literally registers the entry.
        res = runner.invoke(import_command, args)
        assert res.exit_code == 0, res.output
        assert "loc" in state.load_registry().servers

    def test_plan_hint_does_not_add_the_flag_the_plan_was_not_given(self, runner, sandbox):
        _seed_dot_mcp_json(sandbox, {"loc": {"command": "echo"}})
        plan = runner.invoke(import_command, ["--from", "claude-code"])
        assert plan.exit_code == 0, plan.output
        args = self._apply_hint_args(plan.output)
        assert args == ["--from", "claude-code", "--apply"]
        # The gate stops the copied hint and names the flag it needs.
        res = runner.invoke(import_command, args)
        assert res.exit_code == 2, res.output
        assert "--allow-project-configs" in res.output
        assert not state.registry_path().exists()

    def test_reveal_hint_keeps_the_flag_through_to_apply(self, runner, sandbox):
        # Redacted plan -> its reveal hint -> that run's apply hint -> apply: the
        # acknowledgement given to the first plan survives every printed step.
        _seed_dot_mcp_json(
            sandbox, {"loc": {"command": "echo", "env": {"GITHUB_TOKEN": "ghp_realsecret"}}}
        )
        plan = runner.invoke(import_command, ["--from", "claude-code", "--allow-project-configs"])
        assert plan.exit_code == 0, plan.output
        [reveal] = [shlex.split(ln) for ln in plan.output.splitlines() if "--show-imported" in ln]
        assert reveal == [
            "mms", "import", "--from", "claude-code", "--plan", "--show-imported",
            "--allow-project-configs",
        ]  # fmt: skip
        revealed = runner.invoke(import_command, reveal[2:])
        assert revealed.exit_code == 0, revealed.output
        assert "ghp_realsecret" in revealed.output
        res = runner.invoke(import_command, self._apply_hint_args(revealed.output))
        assert res.exit_code == 0, res.output
        assert "loc" in state.load_registry().servers


# ---------------------------------------------------------------------------
# Wire-in smoke
# ---------------------------------------------------------------------------


def test_import_wired_into_top_level_cli(runner):
    from memtomem_stm.cli.proxy import cli

    res = runner.invoke(cli, ["import", "--help"])
    assert res.exit_code == 0, res.output
    # Sanity: the help text mentions both modes
    assert "--plan" in res.output
    assert "--apply" in res.output
    assert "--show-imported" in res.output
    assert "--allow-project-configs" in res.output


def test_import_help_shows_registry_workflow_examples(runner):
    from memtomem_stm.cli.proxy import cli

    result = runner.invoke(cli, ["import", "--help"])
    assert result.exit_code == 0, result.output
    assert "Examples:" in result.output
    examples = [
        line.strip() for line in result.output.splitlines() if line.strip().startswith("mms ")
    ]
    assert examples == [
        "mms import",
        "mms import --from cursor",
        "mms import --apply",
        "mms import --apply --allow-project-configs",
        "mms host status",
    ]
    assert all(
        len(line) <= 80 for line in result.output.splitlines() if line.strip().startswith("mms ")
    )
    note = " ".join(result.output.split())
    assert "Writes ~/.mms/registry.toml, not the proxy config that mms add writes." in note
    assert (
        "--apply refuses new entries from project config files under the current directory "
        "(such as .mcp.json) unless --allow-project-configs is given."
    ) in note


def test_import_help_shows_from_default_once(runner):
    """The `--from` help states its default only through Click's own
    ``[default: all]`` suffix, not a second time in the text (#1746)."""
    from memtomem_stm.cli.proxy import cli

    result = runner.invoke(cli, ["import", "--help"])
    assert result.exit_code == 0, result.output
    normalized = " ".join(result.output.split())
    assert "Host config to scan. [default: all]" in normalized
    assert normalized.count("default: all") == 1


class TestDisplayEscaping:
    """Host configs are plain ``json.loads`` with no character validation, so an
    imported or hand-edited one can carry anything in ``_disp_escapes``'s set
    into this listing — which is column-aligned, so a CR takes the surrounding
    rows with it. First escaping coverage for this surface (#760).
    """

    # ESC (opens an ANSI sequence), CR (rewrites the rendered line) and a lone
    # surrogate (unencodable, so it raises rather than rendering) — one per
    # subclass of the set, rather than one representative that could pass by
    # accident.
    HOSTILE = "ev\x1b[31m\ril"

    def _seed_hostile(self, sandbox):
        _seed_claude_code(
            sandbox,
            {
                "clean": {"command": "npx", "args": ["-y", "@mcp/ok"]},
                self.HOSTILE: {
                    "command": f"cmd{self.HOSTILE}",
                    "args": [],
                    "env": {"PLAIN_VALUE": f"v{self.HOSTILE}"},
                },
            },
        )

    def test_plan_listing_escapes_name_command_and_env(self, runner, sandbox):
        self._seed_hostile(sandbox)
        res = runner.invoke(import_command, ["--from", "claude-code", "--show-imported"])

        assert res.exit_code == 0, res.output
        assert "\\u001B" in res.output and "\\u000D" in res.output
        # The point: no member of the set survives raw anywhere in the render.
        assert "\x1b" not in res.output
        assert "\r" not in res.output
        # The clean sibling is untouched — escaping must not be a blanket mangle.
        assert "clean" in res.output

    def test_plan_listing_pads_by_the_displayed_width(self, runner, sandbox):
        """The name column is a literal ``:<22``. Padding the *stored* name pads
        the escaped one too narrow and raggeds every following column, which is
        the defect #755 recorded for the other aligned table."""
        self._seed_hostile(sandbox)
        res = runner.invoke(import_command, ["--from", "claude-code"])

        rows = [ln for ln in res.output.splitlines() if "command=" in ln]
        assert len(rows) == 2
        starts = {ln.index("command=") for ln in rows}
        assert len(starts) == 1, f"columns ragged: {rows}"

    def test_conflict_line_escapes_name_label_and_reason(self, runner, sandbox):
        """``reason`` is registry-derived and rendered on the same line as the
        name; the issue's site list names the name and label but not it."""
        self._seed_hostile(sandbox)
        runner.invoke(import_command, ["--from", "claude-code", "--apply"])
        # Re-import the same names from a second host with different bodies so
        # they land in the conflict branch rather than the idempotent one.
        _seed_dot_mcp_json(
            sandbox,
            {
                self.HOSTILE: {"command": "different", "args": ["x"]},
                "clean": {"command": "different", "args": ["x"]},
            },
        )
        res = runner.invoke(import_command, ["--from", "all"])

        assert res.exit_code == 0, res.output
        assert "Conflicts:" in res.output
        assert "\x1b" not in res.output
        assert "\r" not in res.output


class TestUnencodableEntryGate:
    """A host config can hold a lone surrogate — it is plain ``json.loads`` with
    no character validation, and ``"\\ud800"`` is a legal JSON escape.

    Such an entry is unusable end to end: ``compute_drift_hash`` encodes its
    canonical form, TOML cannot represent the character at all, and the name is
    a cache-key component. Before the gate, one of them aborted the whole
    ``--apply`` with an uncaught ``UnicodeEncodeError`` and **nothing** was
    imported, so a clean sibling was lost to an unrelated entry's defect (#761).
    """

    @staticmethod
    def _seed(sandbox, *, where: str):
        bad = {"command": "npx", "args": [], "env": {}}
        if where == "env":
            bad["env"] = {"TOK": "a\ud800b"}
        elif where == "command":
            bad["command"] = "np\ud800x"
        elif where == "args":
            bad["args"] = ["--flag=\ud800"]
        entry = {"clean": {"command": "npx"}, "bad": bad}
        if where == "name":
            entry = {"clean": {"command": "npx"}, "b\ud800d": {"command": "npx"}}
        _seed_claude_code(sandbox, entry)

    @pytest.mark.parametrize("where", ["env", "command", "args", "name"])
    def test_apply_skips_the_entry_and_still_imports_its_sibling(self, runner, sandbox, where):
        self._seed(sandbox, where=where)
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 0, res.output
        assert res.exception is None
        registry = state.load_registry()
        assert "clean" in registry.servers
        assert len(registry.servers) == 1

    def test_the_skip_names_the_field_but_never_its_value(self, runner, sandbox):
        """Env values are routinely secrets, and this text reaches CI logs —
        the same rule ``mms add`` and the discovery scan follow."""
        self._seed(sandbox, where="env")
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert "TOK" in res.output
        assert "not valid UTF-8" in res.output
        assert "\ud800" not in res.output

    def test_plan_reports_the_skip_before_anything_is_written(self, runner, sandbox):
        self._seed(sandbox, where="env")
        res = runner.invoke(import_command, ["--from", "claude-code"])

        assert res.exit_code == 0, res.output
        assert "not valid UTF-8" in res.output

    def test_a_clean_import_is_completely_unaffected(self, runner, sandbox):
        _seed_claude_code(sandbox, {"a": {"command": "npx"}, "b": {"command": "uvx"}})
        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 0, res.output
        assert "not valid UTF-8" not in res.output
        assert set(state.load_registry().servers) == {"a", "b"}


# ---------------------------------------------------------------------------
# Sources the scan skipped (#1407)
# ---------------------------------------------------------------------------

_CC_USER = "Claude Code (user)"
_CC_PROJECT = "Claude Code (project)"
_MCP_JSON = ".mcp.json (project)"
_CODEX_USER = "Codex CLI"
_CODEX_PROJECT = "Codex CLI (project)"
_NOT_FOUND_HINT = "Is the host config in place?"
_OAUTH_SENTINEL = "https://oauth-sentinel-1407.invalid/authorize"


def _note(label: str, reason: str) -> str:
    return f"Note: {label} not inspected: {SOURCE_GAP_REASONS[reason]}."


def _gap_notes(text: str) -> list[str]:
    return [line for line in text.splitlines() if " not inspected: " in line]


def _empty_line(text: str) -> str:
    [line] = [line for line in text.splitlines() if line.startswith("No MCP definitions found")]
    return line


def _gap_custom_oauth(sandbox, monkeypatch):
    _seed_claude_code(sandbox, {"stale": {"command": "npx"}})
    monkeypatch.setenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", _OAUTH_SENTINEL)
    return [(_CC_USER, "custom_oauth"), (_CC_PROJECT, "custom_oauth")]


def _gap_home(sandbox, monkeypatch):
    monkeypatch.setenv("HOME", "rel")
    monkeypatch.setenv("USERPROFILE", "rel")
    return [(_CC_USER, "home"), (_CC_PROJECT, "home")]


def _gap_config_dir(sandbox, monkeypatch):
    _seed_claude_code(sandbox, {"stale": {"command": "npx"}})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative")
    return [(_CC_USER, "config_dir"), (_CC_PROJECT, "config_dir")]


def _gap_legacy_config(sandbox, monkeypatch):
    _seed_claude_code(sandbox, {"stale": {"command": "npx"}})
    (sandbox["home"] / ".claude").mkdir()
    (sandbox["home"] / ".claude" / ".config.json").write_text("{}", encoding="utf-8")
    return [(_CC_USER, "legacy_config"), (_CC_PROJECT, "legacy_config")]


def _gap_unreadable(sandbox, monkeypatch):
    (sandbox["home"] / ".claude.json").write_text("{not json", encoding="utf-8")
    return [(_CC_USER, "unreadable"), (_CC_PROJECT, "unreadable")]


def _gap_no_key(sandbox, monkeypatch):
    # A linked worktree's ``.git`` is a file. The config has no ``projects``
    # key at all: any non-empty config object is enough for the note.
    (sandbox["cwd"] / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    _seed_claude_code(sandbox, {})
    return [(_CC_PROJECT, "no_key")]


def _gap_mcp_json_unreadable(sandbox, monkeypatch):
    (sandbox["cwd"] / ".mcp.json").write_text("{not json", encoding="utf-8")
    return [(_MCP_JSON, "mcp_json_unreadable")]


def _gap_codex_home(sandbox, monkeypatch):
    (sandbox["home"] / ".codex").mkdir()
    (sandbox["home"] / ".codex" / "config.toml").write_text(
        '[mcp_servers.from_home]\ncommand = "npx"\n', encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", "rel")
    return [(_CODEX_USER, "codex_home"), (_CODEX_PROJECT, "codex_home")]


def _gap_host_config_unreadable(sandbox, monkeypatch):
    (sandbox["home"] / ".cursor").mkdir()
    (sandbox["home"] / ".cursor" / "mcp.json").write_text("{not json", encoding="utf-8")
    return [("Cursor (user)", "host_config_unreadable")]


_GAP_CASES = {
    "custom_oauth": ("claude-code", _gap_custom_oauth),
    "home": ("claude-code", _gap_home),
    "config_dir": ("claude-code", _gap_config_dir),
    "legacy_config": ("claude-code", _gap_legacy_config),
    "unreadable": ("claude-code", _gap_unreadable),
    "no_key": ("claude-code", _gap_no_key),
    "mcp_json_unreadable": ("claude-code", _gap_mcp_json_unreadable),
    "codex_home": ("codex", _gap_codex_home),
    "host_config_unreadable": ("cursor", _gap_host_config_unreadable),
}


class TestSkippedSources:
    """A source the scanner chose not to read is named, with the reason, instead
    of being reported as a missing host config (#1407)."""

    @pytest.fixture(autouse=True)
    def _no_host_probe(self, monkeypatch):
        # Skip ``report_host_bypass`` entirely, so stderr holds only this
        # command's own notes. The conftest stubs already keep the real
        # ``claude`` and ``codex`` probes from running.
        monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")

    def test_every_gap_reason_has_a_case(self):
        assert set(_GAP_CASES) == set(SOURCE_GAP_REASONS)

    @pytest.mark.parametrize("reason", sorted(_GAP_CASES))
    def test_each_skipped_source_is_named_on_stderr(self, runner, sandbox, monkeypatch, reason):
        from_host, setup = _GAP_CASES[reason]
        expected = [_note(label, code) for label, code in setup(sandbox, monkeypatch)]

        res = runner.invoke(import_command, ["--from", from_host, "--plan"])

        assert res.exit_code == 0, res.output
        assert _gap_notes(res.stderr) == expected
        assert _gap_notes(res.stdout) == []
        n = len(expected)
        noun = "source was" if n == 1 else "sources were"
        assert _empty_line(res.stdout) == (
            f"No MCP definitions found from --from={from_host}; {n} {noun} not inspected."
        )
        assert _NOT_FOUND_HINT not in res.output
        result_at = res.output.index("No MCP definitions found")
        assert all(res.output.index(note) < result_at for note in expected)
        assert _OAUTH_SENTINEL not in res.output

    @pytest.mark.parametrize("seed", ["empty_object", "missing"])
    def test_a_readable_or_missing_config_keeps_the_original_hint(self, runner, sandbox, seed):
        if seed == "empty_object":
            _seed_claude_code(sandbox, {})

        res = runner.invoke(import_command, ["--from", "claude-code"])

        assert res.exit_code == 0, res.output
        assert _gap_notes(res.output) == []
        assert _empty_line(res.stdout) == (
            f"No MCP definitions found from --from=claude-code. {_NOT_FOUND_HINT}"
        )

    def test_an_empty_config_object_gives_no_project_note(self, runner, sandbox):
        # Same linked-worktree cwd as the ``no_key`` case: with nothing in the
        # config there is no entry to miss, so the project source is not named.
        (sandbox["cwd"] / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        (sandbox["home"] / ".claude.json").write_text("{}", encoding="utf-8")

        res = runner.invoke(import_command, ["--from", "claude-code"])

        assert res.exit_code == 0, res.output
        assert _gap_notes(res.output) == []
        assert _empty_line(res.stdout) == (
            f"No MCP definitions found from --from=claude-code. {_NOT_FOUND_HINT}"
        )

    def test_default_from_all_lists_every_host_in_scan_order(self, runner, sandbox, monkeypatch):
        # Claude Desktop reads %APPDATA% on Windows, which HOME does not cover.
        monkeypatch.setenv("APPDATA", str(sandbox["home"]))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative")
        monkeypatch.setenv("CODEX_HOME", "rel")

        res = runner.invoke(import_command, [])

        assert res.exit_code == 0, res.output
        assert _gap_notes(res.stderr) == [
            _note(_CC_USER, "config_dir"),
            _note(_CC_PROJECT, "config_dir"),
            _note(_CODEX_USER, "codex_home"),
            _note(_CODEX_PROJECT, "codex_home"),
        ]
        assert _empty_line(res.stdout) == (
            "No MCP definitions found from --from=all; 4 sources were not inspected."
        )

    def test_apply_with_only_skipped_sources_names_them_and_writes_no_import_state(
        self, runner, sandbox, monkeypatch
    ):
        _gap_codex_home(sandbox, monkeypatch)

        res = runner.invoke(import_command, ["--from", "codex", "--apply"])

        assert res.exit_code == 0, res.output
        assert _gap_notes(res.stderr) == [
            _note(_CODEX_USER, "codex_home"),
            _note(_CODEX_PROJECT, "codex_home"),
        ]
        # ``--apply`` still takes the write lock; the registry and the sidecar
        # are what an import writes, and neither may appear.
        assert not state.registry_path().exists()
        assert not state.import_state_path().exists()

    def _seed_gap_beside_candidates(self, sandbox):
        (sandbox["cwd"] / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        _seed_claude_code(sandbox, {"user": {"command": "npx"}, "bad": {"command": "np\ud800x"}})

    def test_a_gap_beside_found_entries_comes_first_and_the_plan_still_renders(
        self, runner, sandbox
    ):
        self._seed_gap_beside_candidates(sandbox)

        res = runner.invoke(import_command, ["--from", "claude-code"])

        assert res.exit_code == 0, res.output
        note = _note(_CC_PROJECT, "no_key")
        refusal = "Note: skipping 'bad' from Claude Code (user)"
        found = "Found 1 MCP definition(s) from --from=claude-code:"
        assert _gap_notes(res.stderr) == [note]
        assert refusal in res.stderr
        assert found in res.stdout
        assert note not in res.stdout
        assert res.output.index(note) < res.output.index(refusal) < res.output.index(found)

    def test_a_gap_beside_found_entries_does_not_stop_apply(self, runner, sandbox):
        self._seed_gap_beside_candidates(sandbox)

        res = runner.invoke(import_command, ["--from", "claude-code", "--apply"])

        assert res.exit_code == 0, res.output
        assert _gap_notes(res.stderr) == [_note(_CC_PROJECT, "no_key")]
        assert set(state.load_registry().servers) == {"user"}

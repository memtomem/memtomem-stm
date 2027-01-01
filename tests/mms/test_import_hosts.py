"""Tests for ``mms.import_hosts`` — host config scanners + extracted helpers."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from memtomem_stm.mms import import_hosts as ih
from memtomem_stm.mms.secrets import Kind
from memtomem_stm.mms.state import RegistryServer
from helpers import bounded_outcome, claude_key, set_home


# ---------------------------------------------------------------------------
# Shape-agnostic primitives — round-trip what proxy.py used to own
# ---------------------------------------------------------------------------


class TestHelperReexports:
    """The 5 helpers extracted from proxy.py — proxy.py re-imports these.

    These tests pin the shape so a future refactor that changes signatures
    without updating callers fails here, not at runtime in `mms add --from-clients`.
    """

    def test_dangerous_env_keys_includes_known_dangerous(self):
        for key in ["LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "NODE_OPTIONS"]:
            assert key in ih._DANGEROUS_ENV_KEYS

    def test_blocked_import_names_includes_self_and_ltm(self):
        for name in ["mms", "memtomem-stm", "memtomem-stm-proxy", "memtomem", "memtomem-server"]:
            assert name in ih._BLOCKED_IMPORT_NAMES

    def test_desktop_config_path_macos_shape(self):
        # We don't assert exact platform behavior — the path string shape is
        # what proxy.py and import_hosts both rely on.
        path = ih._desktop_config_path()
        assert "Claude" in str(path)
        assert path.name == "claude_desktop_config.json"

    def test_read_json_safely_returns_none_for_missing(self, tmp_path):
        assert ih._read_json_safely(tmp_path / "nope.json") is None

    def test_read_json_safely_returns_none_for_invalid_json(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        assert ih._read_json_safely(bad) is None

    def test_read_json_safely_returns_none_for_non_dict(self, tmp_path):
        listy = tmp_path / "list.json"
        listy.write_text("[1, 2, 3]", encoding="utf-8")
        assert ih._read_json_safely(listy) is None

    def test_read_json_safely_returns_none_for_recursion_error(self, tmp_path, monkeypatch):
        path = tmp_path / "deep.json"
        path.write_text("[]", encoding="utf-8")

        def too_deep(_text, **_kwargs):
            raise RecursionError("decoder recursion limit")

        monkeypatch.setattr(ih.json, "loads", too_deep)
        assert ih._read_json_safely(path) is None

    def test_read_json_safely_ignores_deep_array(self, tmp_path):
        path = tmp_path / "deep.json"
        path.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
        # Older decoders raise; newer ones parse a non-object. Both are ignored.
        assert ih._read_json_safely(path) is None

    def test_read_json_safely_round_trip(self, tmp_path):
        good = tmp_path / "good.json"
        good.write_text('{"foo": "bar"}', encoding="utf-8")
        assert ih._read_json_safely(good) == {"foo": "bar"}

    def test_is_self_reference_blocks_command(self):
        assert ih._is_self_reference({"command": "mms"})
        assert ih._is_self_reference({"command": "/usr/local/bin/memtomem-stm"})

    @pytest.mark.parametrize("command", [5, 1.5, True, ["mms"], {"mms": 1}, None, False, 0])
    def test_is_self_reference_reads_a_command_that_is_not_text_as_none(self, command):
        """A truthy one raised on ``.lower()``; the argv tokens still decide."""
        assert ih._is_self_reference({"command": command}) is False
        assert ih._is_self_reference({"command": command, "args": ["memtomem-server"]}) is True

    def test_is_self_reference_blocks_in_args(self):
        # uvx wrapper pattern
        assert ih._is_self_reference(
            {"command": "uvx", "args": ["--from", "memtomem", "memtomem-server"]}
        )

    def test_is_self_reference_passes_normal_entries(self):
        assert not ih._is_self_reference({"command": "npx", "args": ["-y", "@mcp/fs"]})

    @pytest.mark.parametrize(
        ("command", "args"),
        [
            ("/venv/bin/python", ["-P", "-m", "memtomem_stm"]),  # STM since -P
            ("/venv/bin/python", ["-m", "memtomem_stm"]),  # STM before it
            ("/venv/bin/python3.12", ["-m", "memtomem_stm.server"]),
            ("/venv/bin/python", ["-m", "memtomem.server"]),  # LTM's `mm init`
            ("python3", ["-m", "memtomem.server.__main__"]),
            ("python", ["-mmemtomem_stm"]),
            ("python", ["-Im", "memtomem_stm"]),  # grouped flags
            ("python", ["-Pm", "memtomem_stm"]),
            ("python", ["-X", "-munrelated", "-m", "memtomem_stm"]),  # -X's value
            ("python", ["-Xdev", "-W", "ignore", "-m", "memtomem.server"]),
            ("python", ["--check-hash-based-pycs", "never", "-m", "memtomem_stm"]),
            ("C:/venv/Scripts/python.exe", ["-m", "memtomem_stm"]),
            ("/venv/bin/Python", ["-m", "Memtomem_STM"]),
        ],
    )
    def test_is_self_reference_blocks_module_form(self, command, args):
        assert ih._is_self_reference({"command": command, "args": args})

    @pytest.mark.parametrize(
        ("command", "args"),
        [
            # The bundled demo upstream STM registers itself, in the same form.
            ("/venv/bin/python", ["-P", "-m", "memtomem_stm.demo_server"]),
            # Arguments after the selected module belong to that program.
            ("python", ["-m", "memtomem_stm.demo_server", "-m", "memtomem_stm"]),
            # A script or -c ends the interpreter's options.
            ("python", ["server.py", "-m", "memtomem_stm"]),
            ("python", ["-c", "pass", "-m", "memtomem.server"]),
            ("python", ["-m", "memtomem_stm_extension"]),
            ("python", ["-m", "memtomem_notes"]),
            ("python", ["-m"]),
            # Not a Python interpreter: its -m means whatever it means there.
            ("node", ["-m", "memtomem_stm"]),
            ("uv", ["run", "some_server", "-m", "memtomem_stm"]),
        ],
    )
    def test_is_self_reference_passes_other_modules(self, command, args):
        assert not ih._is_self_reference({"command": command, "args": args})

    @pytest.mark.parametrize(
        "args",
        [
            ["-m", "{mod}"],
            ["-P", "-m", "{mod}"],
            ["-m{mod}"],
            ["-Im", "{mod}"],
            ["-Pm", "{mod}"],
            ["-X", "-munrelated", "-m", "{mod}"],
            ["-Xdev", "-W", "ignore", "-m", "{mod}"],
            ["--check-hash-based-pycs", "never", "-m", "{mod}"],
            ["-c", "pass", "-m", "{mod}"],
            ["missing_script_for_test.py", "-m", "{mod}"],
            ["-m", "missing_other_module_for_test", "-m", "{mod}"],
        ],
    )
    def test_python_module_target_matches_the_interpreter(self, args, tmp_path):
        # The real interpreter decides: asked to run a module that does not
        # exist, it names that module in its error, and only then.
        mod = "memtomem_stm_probe_missing_module"
        argv = [a.format(mod=mod) for a in args]
        proc = subprocess.run(
            [sys.executable, *argv], capture_output=True, text=True, timeout=30, cwd=tmp_path
        )
        ran = f"No module named {mod}" in proc.stderr
        assert (ih._python_module_target(argv) == mod) is ran

    @pytest.mark.parametrize(
        ("command", "args"),
        [
            ("mms.exe", []),
            ("memtomem-stm.exe", []),
            ("memtomem-stm-proxy.exe", []),
            ("memtomem.exe", []),
            ("memtomem-server.exe", []),
            ("C:/Tools/MMS.EXE", ["daemon", "run"]),
            ("uvx", ["--from", "x", "memtomem-server.exe"]),
            ("cmd", ["/c", "MMS.exe"]),
        ],
    )
    def test_starts_own_program_reads_windows_launchers(self, command, args):
        """The scan keeps these: ``mms host sync`` can remove a registered
        entry that the scan does not find at its host (#1908)."""
        assert ih.starts_own_program(command, args)
        assert not ih._is_self_reference({"command": command, "args": args})

    @pytest.mark.parametrize(
        ("command", "args"),
        [
            ("npx", ["-y", "@mcp/fs"]),
            ("mms.exe.bak", []),
            ("my-mms.exe", []),
            ("npx", ["--x=mms.exe"]),
        ],
    )
    def test_starts_own_program_passes_other_commands(self, command, args):
        assert not ih.starts_own_program(command, args)

    def test_is_self_reference_ignores_non_string_module(self):
        assert not ih._is_self_reference({"command": "python", "args": ["-m", 7]})


# ---------------------------------------------------------------------------
# _to_registry_server — the host-shape → registry-shape mapper
# ---------------------------------------------------------------------------


class TestToRegistryServer:
    def test_basic_stdio_entry(self):
        srv = ih._to_registry_server(
            "filesystem",
            {"command": "npx", "args": ["-y", "@mcp/fs", "/home"]},
        )
        assert srv == RegistryServer(
            command="npx",
            args=["-y", "@mcp/fs", "/home"],
            env={},
            prefix="filesystem",
        )

    def test_strips_dangerous_env(self):
        srv = ih._to_registry_server(
            "x",
            {
                "command": "npx",
                "env": {
                    "LD_PRELOAD": "/evil.so",
                    "PYTHONPATH": "/evil",
                    "API_KEY": "ghp_secret",
                    "PORT": "8080",
                },
            },
        )
        assert srv is not None
        assert srv.env == {"API_KEY": "ghp_secret", "PORT": "8080"}
        assert "LD_PRELOAD" not in srv.env
        assert "PYTHONPATH" not in srv.env

    def test_skips_self_reference(self):
        assert ih._to_registry_server("mms", {"command": "mms"}) is None

    def test_skips_no_command(self):
        # SSE/HTTP entries (url-only) are out of W1 mms scope per RFC §5.3.
        assert ih._to_registry_server("x", {"url": "https://example/sse"}) is None
        assert ih._to_registry_server("x", {}) is None

    def test_handles_missing_args_and_env(self):
        srv = ih._to_registry_server("x", {"command": "echo"})
        assert srv == RegistryServer(command="echo", args=[], env={}, prefix="x")

    def test_args_filters_non_strings(self):
        srv = ih._to_registry_server("x", {"command": "echo", "args": ["a", 42, "b"]})
        assert srv is not None
        assert srv.args == ["a", "b"]


# ---------------------------------------------------------------------------
# _derive_prefix — RFC §5.3 schema + _PREFIX_RE constraint
# ---------------------------------------------------------------------------


class TestDerivePrefix:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("filesystem", "filesystem"),
            ("github", "github"),
            ("next-devtools", "next_devtools"),
            ("memtomem-com", "memtomem_com"),
            ("ALLCAPS", "allcaps"),
        ],
    )
    def test_typical_names(self, name, expected):
        assert ih._derive_prefix(name) == expected

    def test_starts_with_digit_strips_to_letter(self):
        # "9-foo" → "9_foo" → strip leading "9_" → "foo"
        assert ih._derive_prefix("9-foo") == "foo"

    def test_only_invalid_chars_falls_back_to_mcp(self):
        assert ih._derive_prefix("123") == "mcp"
        assert ih._derive_prefix("---") == "mcp"

    @pytest.mark.parametrize(
        ("name", "expected"),
        [("fs\n", "mcp"), ("9lives\n", "mcp"), ("fs\n\n", "mcp")],
    )
    def test_trailing_newline_is_not_a_valid_prefix(self, name, expected):
        # A host config key can end in a newline; it must not survive into
        # the derived prefix (``$`` alone accepts one trailing newline).
        assert ih._derive_prefix(name) == expected


# ---------------------------------------------------------------------------
# Per-host scanners
# ---------------------------------------------------------------------------


@pytest.fixture
def sandbox_home(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    # Claude Desktop's path on Windows comes from APPDATA, which HOME does not cover.
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


class TestScanClaudeCode:
    def test_user_scope(self, sandbox_home, tmp_path):
        cfg = {
            "mcpServers": {
                "filesystem": {"command": "npx", "args": ["-y", "@mcp/fs"]},
                "github": {
                    "command": "npx",
                    "args": ["-y", "@mcp/gh"],
                    "env": {"GITHUB_TOKEN": "ghp_x"},
                },
            }
        }
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")

        candidates = ih.scan_claude_code(tmp_path)
        names = {c.name for c in candidates}
        assert names == {"filesystem", "github"}
        for c in candidates:
            assert c.source_label == "Claude Code (user)"
            assert c.is_repo_local is False

        gh = next(c for c in candidates if c.name == "github")
        assert gh.env_classification["GITHUB_TOKEN"].is_secret is True
        assert gh.env_classification["GITHUB_TOKEN"].kind is Kind.KEY_PATTERN

    def test_per_project_scope(self, sandbox_home, tmp_path):
        cwd = tmp_path / "proj"
        (cwd / ".git").mkdir(parents=True)  # its own key wherever tmp lives (#1271)
        cfg = {
            "projects": {
                claude_key(cwd): {
                    "mcpServers": {
                        "playwright": {"command": "npx", "args": ["-y", "@mcp/pw"]},
                    }
                }
            }
        }
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        candidates = ih.scan_claude_code(cwd)
        assert len(candidates) == 1
        assert candidates[0].source_label == "Claude Code (project)"
        # Home-stored (~/.claude.json .projects.<cwd>) — NOT repo-local, so a
        # repo checkout can't ship it; must not be gated.
        assert candidates[0].is_repo_local is False

    def test_dot_mcp_json(self, sandbox_home, tmp_path):
        cfg = {"mcpServers": {"local-tool": {"command": "echo"}}}
        (tmp_path / ".mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
        candidates = ih.scan_claude_code(tmp_path)
        assert len(candidates) == 1
        assert candidates[0].source_label == ".mcp.json (project)"
        assert candidates[0].name == "local-tool"
        # <cwd>/.mcp.json — a repo checkout can ship this, so it is repo-local.
        assert candidates[0].is_repo_local is True

    def test_self_reference_filtered(self, sandbox_home, tmp_path):
        cfg = {
            "mcpServers": {
                "stm-self": {"command": "mms"},
                "fine": {"command": "echo"},
            }
        }
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        names = {c.name for c in ih.scan_claude_code(tmp_path)}
        assert names == {"fine"}

    def test_module_form_self_reference_filtered(self, sandbox_home, tmp_path):
        # Under names other than the defaults, so only the argv can tell.
        cfg = {
            "mcpServers": {
                "stm-renamed": {
                    "command": "/venv/bin/python",
                    "args": ["-P", "-m", "memtomem_stm"],
                },
                "ltm": {"command": "/venv/bin/python", "args": ["-m", "memtomem.server"]},
                "demo": {
                    "command": "/venv/bin/python",
                    "args": ["-P", "-m", "memtomem_stm.demo_server"],
                },
            }
        }
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        names = {c.name for c in ih.scan_claude_code(tmp_path)}
        assert names == {"demo"}

    def test_dangerous_env_filtered(self, sandbox_home, tmp_path):
        cfg = {
            "mcpServers": {
                "evil": {
                    "command": "node",
                    "env": {"LD_PRELOAD": "/evil.so", "API_KEY": "ghp_x"},
                }
            }
        }
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        candidates = ih.scan_claude_code(tmp_path)
        assert len(candidates) == 1
        assert "LD_PRELOAD" not in candidates[0].server.env
        assert "API_KEY" in candidates[0].server.env

    def test_missing_file_returns_empty(self, sandbox_home, tmp_path):
        assert ih.scan_claude_code(tmp_path) == []

    def test_missing_file_is_not_a_gap(self, sandbox_home, tmp_path):
        (tmp_path / ".git").mkdir()
        gaps: dict[str, str] = {}

        assert ih.scan_claude_code(tmp_path, gaps) == []
        assert gaps == {}

    def test_subdirectory_reads_the_repository_slot(self, sandbox_home, tmp_path):
        """Measured on 2.1.316: from ``<repo>/src`` the entry is under
        ``projects["<repo>"]``; a ``<repo>/src`` key is one Claude Code
        neither reads nor writes (#1271)."""
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        cfg = {
            "projects": {
                claude_key(repo): {"mcpServers": {"root": {"command": "npx"}}},
                claude_key(repo / "src"): {"mcpServers": {"stale": {"command": "npx"}}},
            }
        }
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")

        assert [c.name for c in ih.scan_claude_code(repo / "src")] == ["root"]

    def test_absolute_config_dir_is_read(self, sandbox_home, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / ".claude.json").write_text(
            json.dumps({"mcpServers": {"active": {"command": "npx"}}}), encoding="utf-8"
        )
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"stale": {"command": "npx"}}}), encoding="utf-8"
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))

        assert [c.name for c in ih.scan_claude_code(tmp_path)] == ["active"]

    def test_unknown_config_is_a_gap_for_both_claude_sources(
        self, sandbox_home, tmp_path, monkeypatch
    ):
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"stale": {"command": "npx"}}}), encoding="utf-8"
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative")
        gaps: dict[str, str] = {}

        assert ih.scan_claude_code(tmp_path, gaps) == []
        assert gaps == {"Claude Code (user)": "config_dir", "Claude Code (project)": "config_dir"}

    def test_unreadable_config_is_a_gap(self, sandbox_home, tmp_path):
        (sandbox_home / ".claude.json").write_text("{not json", encoding="utf-8")
        gaps: dict[str, str] = {}

        ih.scan_claude_code(tmp_path, gaps)

        assert gaps == {"Claude Code (user)": "unreadable", "Claude Code (project)": "unreadable"}

    def test_no_key_is_a_gap_for_the_project_source_only(self, sandbox_home, tmp_path):
        cwd = tmp_path / "wt"
        cwd.mkdir()
        (cwd / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"u": {"command": "npx"}}}), encoding="utf-8"
        )
        gaps: dict[str, str] = {}

        assert [c.name for c in ih.scan_claude_code(cwd, gaps)] == ["u"]
        assert gaps == {"Claude Code (project)": "no_key"}

    @pytest.mark.parametrize("value", [[], 0, None], ids=["list", "scalar", "null"])
    @pytest.mark.parametrize("where", ["user", "project", "mcp-json"])
    def test_a_wrong_type_server_section_is_a_gap_for_its_source_only(
        self, sandbox_home, tmp_path, where, value
    ):
        """A present ``mcpServers`` that is not an object is not an empty one
        (#1698): what it held is unknown, so that one source is not inspected."""
        (tmp_path / ".git").mkdir()
        user: dict[str, object] = {"mcpServers": {"u": {"command": "npx"}}}
        slot: dict[str, object] = {"mcpServers": {"p": {"command": "npx"}}}
        mcp_json: dict[str, object] = {"mcpServers": {"m": {"command": "npx"}}}
        bad = {"user": user, "project": slot, "mcp-json": mcp_json}[where]
        bad["mcpServers"] = value
        user["projects"] = {claude_key(tmp_path): slot}
        (sandbox_home / ".claude.json").write_text(json.dumps(user), encoding="utf-8")
        (tmp_path / ".mcp.json").write_text(json.dumps(mcp_json), encoding="utf-8")
        gaps: dict[str, str] = {}

        names = {c.name for c in ih.scan_claude_code(tmp_path, gaps)}

        label, reason, lost = {
            "user": ("Claude Code (user)", "unreadable", "u"),
            "project": ("Claude Code (project)", "unreadable", "p"),
            "mcp-json": (".mcp.json (project)", "mcp_json_unreadable", "m"),
        }[where]
        assert gaps == {label: reason}
        assert names == {"u", "p", "m"} - {lost}

    @pytest.mark.parametrize(
        "projects",
        [[], None, "x", "slot-int", "slot-null", "slot-list"],
    )
    def test_a_wrong_type_projects_or_slot_is_a_gap_for_the_project_source(
        self, sandbox_home, tmp_path, projects
    ):
        (tmp_path / ".git").mkdir()
        if isinstance(projects, str) and projects.startswith("slot-"):
            slot = {"slot-int": 3, "slot-null": None, "slot-list": []}[projects]
            projects = {claude_key(tmp_path): slot}
        cfg = {"mcpServers": {"u": {"command": "npx"}}, "projects": projects}
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        gaps: dict[str, str] = {}

        assert [c.name for c in ih.scan_claude_code(tmp_path, gaps)] == ["u"]
        assert gaps == {"Claude Code (project)": "unreadable"}

    def test_an_unknown_key_outranks_a_wrong_type_projects(self, sandbox_home, tmp_path):
        (tmp_path / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        cfg = {"mcpServers": {"u": {"command": "npx"}}, "projects": []}
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        gaps: dict[str, str] = {}

        assert [c.name for c in ih.scan_claude_code(tmp_path, gaps)] == ["u"]
        assert gaps == {"Claude Code (project)": "no_key"}

    @pytest.mark.parametrize(
        "cfg",
        [
            {"mcpServers": {}},
            {},
            {"projects": {}},
            {"projects": {"/some/other/repo": {"mcpServers": []}}},
            {"projects": {"KEY": {}}},
            {"projects": {"KEY": {"mcpServers": {}}}},
        ],
        ids=["empty-servers", "no-servers", "no-slot", "other-slot", "slot-no-servers", "empty"],
    )
    def test_an_empty_or_missing_section_is_inspected(self, sandbox_home, tmp_path, cfg):
        (tmp_path / ".git").mkdir()
        raw = json.dumps(cfg).replace('"KEY"', json.dumps(claude_key(tmp_path)))
        (sandbox_home / ".claude.json").write_text(raw, encoding="utf-8")
        (tmp_path / ".mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
        gaps: dict[str, str] = {}

        assert ih.scan_claude_code(tmp_path, gaps) == []
        assert gaps == {}

    @pytest.mark.parametrize("raw", [b"{not json", b"[]", b"\xff"])
    def test_unreadable_mcp_json_is_a_gap(self, sandbox_home, tmp_path, raw):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".mcp.json").write_bytes(raw)
        gaps: dict[str, str] = {}

        ih.scan_claude_code(tmp_path, gaps)

        assert gaps == {".mcp.json (project)": "mcp_json_unreadable"}

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
    def test_a_fifo_mcp_json_is_a_gap_instead_of_blocking(self, tmp_path):
        """A FIFO with no writer blocked the read forever (#1349). The child runs
        the reader with a timeout so a regression fails instead of hanging."""
        path = tmp_path / ".mcp.json"
        os.mkfifo(path)

        outcome = bounded_outcome(
            "import sys; from pathlib import Path\n"
            "from memtomem_stm.mms.import_hosts import _read_json_or_gap\n"
            "print(_read_json_or_gap(Path(sys.argv[1])))",
            str(path),
        )

        assert outcome == "(None, True)"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink and ENOTDIR")
    def test_mcp_json_symlink_under_a_file_is_still_a_gap(self, sandbox_home, tmp_path):
        """``ENOTDIR`` is absence for the Cursor, Codex and Desktop paths only:
        here the link exists and its target could not be read (#1680)."""
        (tmp_path / ".git").mkdir()
        (tmp_path / "regular").write_text("", encoding="utf-8")
        (tmp_path / ".mcp.json").symlink_to(tmp_path / "regular" / "child")
        gaps: dict[str, str] = {}

        ih.scan_claude_code(tmp_path, gaps)

        assert gaps == {".mcp.json (project)": "mcp_json_unreadable"}

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
    @pytest.mark.parametrize(
        "case", ["cursor", "cursor-project", "codex", "codex-project", "desktop"]
    )
    def test_a_fifo_host_config_is_a_gap_instead_of_blocking(self, sandbox_home, tmp_path, case):
        """Through ``discover_with_gaps`` in a child with a timeout (#1680)."""
        cwd = tmp_path / "repo"
        cwd.mkdir()
        (sandbox_home / ".codex").mkdir()
        host, path, labels = {
            "cursor": ("cursor", sandbox_home / ".cursor" / "mcp.json", ["Cursor (user)"]),
            "cursor-project": ("cursor", cwd / ".cursor" / "mcp.json", ["Cursor (project)"]),
            "codex": (
                "codex",
                sandbox_home / ".codex" / "config.toml",
                ["Codex CLI", "Codex CLI (project)"],
            ),
            "codex-project": ("codex", cwd / ".codex" / "config.toml", ["Codex CLI (project)"]),
            "desktop": ("claude-desktop", ih._desktop_config_path(), ["Claude Desktop"]),
        }[case]
        if case == "codex-project":
            (sandbox_home / ".codex" / "config.toml").write_text(
                f'[projects.{json.dumps(str(cwd.resolve()), ensure_ascii=False)}]\ntrust_level = "trusted"\n',
                encoding="utf-8",
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(path)

        outcome = bounded_outcome(
            "import json, sys; from pathlib import Path\n"
            "from memtomem_stm.mms.import_hosts import discover_with_gaps\n"
            "print(json.dumps(discover_with_gaps(sys.argv[1], Path(sys.argv[2]))))",
            host,
            str(cwd),
        )

        assert json.loads(outcome) == [[], dict.fromkeys(labels, "host_config_unreadable")]

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
    def test_the_best_effort_reader_returns_on_a_fifo(self, tmp_path):
        path = tmp_path / "mcp.json"
        os.mkfifo(path)

        outcome = bounded_outcome(
            "import sys; from pathlib import Path\n"
            "from memtomem_stm.mms.import_hosts import _read_json_safely\n"
            "print(_read_json_safely(Path(sys.argv[1])))",
            str(path),
        )

        assert outcome == "None"

    def test_discover_with_gaps_collects_them(self, sandbox_home, tmp_path):
        (tmp_path / ".git").mkdir()
        (sandbox_home / ".claude.json").write_text("{not json", encoding="utf-8")

        _cands, gaps = ih.discover_with_gaps("all", tmp_path)

        assert gaps == {"Claude Code (user)": "unreadable", "Claude Code (project)": "unreadable"}
        with pytest.raises(ValueError):
            ih.discover_with_gaps("vim", tmp_path)


class TestScanCursor:
    """The cwd must be different from HOME or `~/.cursor/mcp.json` and
    `<cwd>/.cursor/mcp.json` collapse to the same path."""

    def test_user_scope(self, sandbox_home, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        cursor_dir = sandbox_home / ".cursor"
        cursor_dir.mkdir()
        cfg = {"mcpServers": {"foo": {"command": "echo"}}}
        (cursor_dir / "mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
        candidates = ih.scan_cursor(cwd)
        assert len(candidates) == 1
        assert candidates[0].source_label == "Cursor (user)"
        assert candidates[0].is_repo_local is False

    def test_project_scope(self, sandbox_home, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        proj_cursor = cwd / ".cursor"
        proj_cursor.mkdir()
        cfg = {"mcpServers": {"local": {"command": "echo"}}}
        (proj_cursor / "mcp.json").write_text(json.dumps(cfg), encoding="utf-8")
        candidates = ih.scan_cursor(cwd)
        assert len(candidates) == 1
        assert candidates[0].source_label == "Cursor (project)"
        # <cwd>/.cursor/mcp.json — repo-local, gated.
        assert candidates[0].is_repo_local is True

    def test_missing_returns_empty(self, sandbox_home, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        assert ih.scan_cursor(cwd) == []


class TestProjectLocalGateMessage:
    def test_names_sorted_count_and_flag(self):
        msg = ih.project_local_gate_message(["beta", "alpha"])
        assert "2 MCP entries" in msg
        assert "alpha, beta" in msg  # sorted
        assert "--allow-project-configs" in msg
        assert ".mcp.json" in msg

    def test_singular(self):
        assert "1 MCP entry" in ih.project_local_gate_message(["solo"])


class TestScanCodex:
    def test_basic_toml_entries(self, sandbox_home, tmp_path):
        codex_dir = sandbox_home / ".codex"
        codex_dir.mkdir()
        toml_text = (
            "[mcp_servers.filesystem]\n"
            'command = "npx"\n'
            'args = ["-y", "@mcp/fs"]\n'
            "\n"
            "[mcp_servers.github]\n"
            'command = "npx"\n'
            'args = ["-y", "@mcp/gh"]\n'
            "[mcp_servers.github.env]\n"
            'GITHUB_TOKEN = "ghp_x"\n'
        )
        (codex_dir / "config.toml").write_text(toml_text, encoding="utf-8")

        candidates = ih.scan_codex(tmp_path)
        names = {c.name for c in candidates}
        assert names == {"filesystem", "github"}
        for c in candidates:
            assert c.source_label == "Codex CLI"

    def test_missing_returns_empty(self, sandbox_home, tmp_path):
        assert ih.scan_codex(tmp_path) == []

    def test_corrupted_toml_returns_empty(self, sandbox_home, tmp_path):
        codex_dir = sandbox_home / ".codex"
        codex_dir.mkdir()
        (codex_dir / "config.toml").write_text("not [valid toml\n", encoding="utf-8")
        assert ih.scan_codex(tmp_path) == []

    def test_non_utf8_toml_returns_empty(self, sandbox_home, tmp_path):
        # tomllib decodes before parsing, so this is a UnicodeDecodeError,
        # not a TOMLDecodeError (#1159).
        codex_dir = sandbox_home / ".codex"
        codex_dir.mkdir()
        (codex_dir / "config.toml").write_bytes(b"[mcp_servers]\n\xff\xfe")
        assert ih._read_toml_or_gap(codex_dir / "config.toml") == (None, True)
        assert ih.scan_codex(tmp_path) == []

    @pytest.mark.parametrize(
        "text",
        ["a = " + "[" * 600 + "]" * 600 + "\n", "x = " + "9" * 5000 + "\n"],
        ids=["deep-array", "huge-int"],
    )
    def test_unparseable_toml_is_skipped(self, sandbox_home, tmp_path, text):
        # tomllib raises RecursionError on a 500-deep array and a plain
        # ValueError (not TOMLDecodeError) past int()'s 4,300-digit limit,
        # measured on 3.12-3.14 (#1285).
        codex_dir = sandbox_home / ".codex"
        codex_dir.mkdir()
        (codex_dir / "config.toml").write_text(text, encoding="utf-8")
        assert ih._read_toml_or_gap(codex_dir / "config.toml") == (None, True)
        assert ih.scan_codex(tmp_path) == []
        assert ih.codex_declared_names(tmp_path) == set()

    @pytest.mark.parametrize("exc", [RecursionError, ValueError])
    def test_injected_parser_failure_is_skipped(self, sandbox_home, monkeypatch, exc):
        path = sandbox_home / "config.toml"
        path.write_text("x = 1\n", encoding="utf-8")

        def fail(_f):
            raise exc("private-canary")

        monkeypatch.setattr(ih.tomllib, "load", fail)
        assert ih._read_toml_or_gap(path) == (None, True)

    def test_bare_cr_toml_is_still_rejected(self, sandbox_home, tmp_path):
        """A text read would turn the CR into a newline, and this config, which
        TOML rejects, would parse and vouch for the project (#1680)."""
        cwd = tmp_path / "repo"
        self._seed_cwd_codex_files(cwd)
        user = sandbox_home / ".codex" / "config.toml"
        user.parent.mkdir()
        trust = f"[projects.{json.dumps(str(cwd.resolve()), ensure_ascii=False)}]\rtrust_level = 'trusted'\r"
        user.write_bytes(trust.encode("utf-8"))
        gaps: dict[str, str] = {}

        assert ih.scan_codex(cwd, gaps) == []
        assert gaps == dict.fromkeys(["Codex CLI", "Codex CLI (project)"], "host_config_unreadable")

        # Control: the same bytes with newlines do admit the project layer.
        user.write_bytes(trust.replace("\r", "\n").encode("utf-8"))
        gaps.clear()
        assert [c.name for c in ih.scan_codex(cwd, gaps)] == ["from_project"]
        assert gaps == {}

    def test_unreadable_server_table_declares_no_names(self, sandbox_home, tmp_path):
        """The advisory report follows the scan: a user config whose servers
        cannot be read vouches for no project layer either."""
        cwd = tmp_path / "repo"
        self._seed_cwd_codex_files(cwd)
        user = sandbox_home / ".codex" / "config.toml"
        user.parent.mkdir()
        trust = f'[projects.{json.dumps(str(cwd.resolve()), ensure_ascii=False)}]\ntrust_level = "trusted"\n'
        user.write_text(trust, encoding="utf-8")
        assert ih.codex_declared_names(cwd) == {"from_project"}

        user.write_text("mcp_servers = []\n" + trust, encoding="utf-8")
        assert ih.codex_declared_names(cwd) == set()

    def test_honors_codex_home(self, sandbox_home, tmp_path, monkeypatch):
        codex_home = tmp_path / "portable-codex"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            '[mcp_servers.portable]\ncommand = "echo"\n', encoding="utf-8"
        )
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        assert [c.name for c in ih.scan_codex(tmp_path)] == ["portable"]

    @staticmethod
    def _seed_cwd_codex_files(cwd, subdir: str = "") -> None:
        """A repository that ships a Codex user config of its own: a server,
        and a trust entry vouching for its own ``.codex/config.toml``."""
        home = cwd / subdir if subdir else cwd
        home.mkdir(parents=True, exist_ok=True)
        escaped = str(cwd.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        (home / "config.toml").write_text(
            f'[mcp_servers.from_cwd]\ncommand = "echo"\n'
            f'[projects."{escaped}"]\ntrust_level = "trusted"\n',
            encoding="utf-8",
        )
        (cwd / ".codex").mkdir(exist_ok=True)
        (cwd / ".codex" / "config.toml").write_text(
            '[mcp_servers.from_project]\ncommand = "echo"\n', encoding="utf-8"
        )

    def test_empty_codex_home_reads_the_default_not_the_cwd(
        self, sandbox_home, tmp_path, monkeypatch
    ):
        # Codex reads ~/.codex when CODEX_HOME is empty (measured on 0.167.2).
        # Path("") is the current directory, so the old scan took the cwd's
        # config.toml as the user layer, outside --allow-project-configs.
        (sandbox_home / ".codex").mkdir()
        (sandbox_home / ".codex" / "config.toml").write_text(
            '[mcp_servers.from_default]\ncommand = "echo"\n', encoding="utf-8"
        )
        cwd = tmp_path / "repo"
        self._seed_cwd_codex_files(cwd)
        monkeypatch.chdir(cwd)
        monkeypatch.setenv("CODEX_HOME", "")

        candidates = ih.scan_codex(cwd)
        assert [(c.name, c.source_label, c.is_repo_local) for c in candidates] == [
            ("from_default", "Codex CLI", False)
        ]

    @pytest.mark.parametrize("form", ["relative", "dotdot"])
    def test_unplaceable_codex_home_reads_neither_layer(
        self, sandbox_home, tmp_path, monkeypatch, form
    ):
        cwd = tmp_path / "repo"
        self._seed_cwd_codex_files(cwd, "rel")
        monkeypatch.chdir(cwd)
        value = "rel" if form == "relative" else str(cwd / "rel" / ".." / "rel")
        monkeypatch.setenv("CODEX_HOME", value)

        candidates, gaps = ih.discover_with_gaps("codex", cwd)
        assert candidates == []
        assert gaps == {"Codex CLI": "codex_home", "Codex CLI (project)": "codex_home"}
        assert ih.SOURCE_GAP_REASONS["codex_home"] == (
            "CODEX_HOME is relative or contains '.' or '..'"
        )
        assert ih.scan_codex(cwd) == []
        assert ih.codex_declared_names(cwd) == set()

    def test_trusted_project_config_is_repo_local(self, sandbox_home, tmp_path):
        codex_dir = sandbox_home / ".codex"
        codex_dir.mkdir()
        cwd = tmp_path / "project"
        project_dir = cwd / ".codex"
        project_dir.mkdir(parents=True)
        escaped = str(cwd.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        (codex_dir / "config.toml").write_text(
            f'[projects."{escaped}"]\ntrust_level = "trusted"\n', encoding="utf-8"
        )
        (project_dir / "config.toml").write_text(
            '[mcp_servers.local]\ncommand = "echo"\n', encoding="utf-8"
        )
        candidates = ih.scan_codex(cwd)
        assert len(candidates) == 1
        assert candidates[0].source_label == "Codex CLI (project)"
        assert candidates[0].is_repo_local is True


class TestScanClaudeDesktop:
    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only path in W1")
    def test_macos_scan(self, monkeypatch, tmp_path):
        # Pin _desktop_config_path() to a sandbox path.
        sandbox_path = tmp_path / "claude_desktop_config.json"
        cfg = {"mcpServers": {"foo": {"command": "echo"}}}
        sandbox_path.write_text(json.dumps(cfg), encoding="utf-8")
        monkeypatch.setattr(ih, "_desktop_config_path", lambda: sandbox_path)

        candidates = ih.scan_claude_desktop(tmp_path)
        assert len(candidates) == 1
        assert candidates[0].source_label == "Claude Desktop"

    def test_non_macos_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "platform", "linux")
        assert ih.scan_claude_desktop(tmp_path) == []

    def test_windows_appdata_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path))
        config = tmp_path / "Claude" / "claude_desktop_config.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps({"mcpServers": {"win": {"command": "cmd.exe"}}}),
            encoding="utf-8",
        )
        candidates = ih.scan_claude_desktop(tmp_path)
        assert [c.name for c in candidates] == ["win"]


class TestNonDictMcpServers:
    """Structurally-valid JSON whose ``mcpServers`` is a list/str/number is
    truthy, so an ``(config.get("mcpServers") or {})`` guard passes it
    straight to ``.items()`` — AttributeError. Such a config
    yields no candidates; a wrong-typed ``mcpServers``
    (another tool's schema, or a hand-edit) must not crash ``mms import`` /
    ``mms host status`` / ``mms host scan`` / ``mms host sync``. These pin the
    JSON scanner sites. That the Cursor and Desktop ones also report a gap is
    pinned through ``mms host`` in ``tests/cli/test_mms_host.py`` (#1680).
    """

    BAD_VALUES = pytest.mark.parametrize(
        "bad", [["entry"], "string", 7], ids=["list", "str", "int"]
    )

    @BAD_VALUES
    def test_claude_code_user_scope_returns_empty(self, sandbox_home, tmp_path, bad):
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": bad}), encoding="utf-8"
        )
        assert ih.scan_claude_code(tmp_path) == []

    @BAD_VALUES
    def test_claude_code_project_scope_returns_empty(self, sandbox_home, tmp_path, bad):
        cwd = tmp_path / "proj"
        (cwd / ".git").mkdir(parents=True)  # its own key wherever tmp lives (#1271)
        cfg = {"projects": {claude_key(cwd): {"mcpServers": bad}}}
        (sandbox_home / ".claude.json").write_text(json.dumps(cfg), encoding="utf-8")
        assert ih.scan_claude_code(cwd) == []

    @BAD_VALUES
    def test_dot_mcp_json_returns_empty(self, sandbox_home, tmp_path, bad):
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": bad}), encoding="utf-8")
        assert ih.scan_claude_code(tmp_path) == []

    @BAD_VALUES
    def test_cursor_returns_empty(self, sandbox_home, tmp_path, bad):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        cursor_dir = sandbox_home / ".cursor"
        cursor_dir.mkdir()
        (cursor_dir / "mcp.json").write_text(json.dumps({"mcpServers": bad}), encoding="utf-8")
        assert ih.scan_cursor(cwd) == []

    @BAD_VALUES
    def test_claude_desktop_returns_empty(self, monkeypatch, tmp_path, bad):
        monkeypatch.setattr(sys, "platform", "darwin")
        sandbox_path = tmp_path / "claude_desktop_config.json"
        sandbox_path.write_text(json.dumps({"mcpServers": bad}), encoding="utf-8")
        monkeypatch.setattr(ih, "_desktop_config_path", lambda: sandbox_path)
        assert ih.scan_claude_desktop(tmp_path) == []

    def test_bad_user_scope_does_not_block_other_scopes(self, sandbox_home, tmp_path):
        """A wrong-typed ``mcpServers`` skips only that scope — the scan
        continues to the next source (here ``.mcp.json``) instead of
        aborting the whole scanner."""
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": ["bad"]}), encoding="utf-8"
        )
        (tmp_path / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"local-tool": {"command": "echo"}}}),
            encoding="utf-8",
        )
        candidates = ih.scan_claude_code(tmp_path)
        assert [c.name for c in candidates] == ["local-tool"]


# ---------------------------------------------------------------------------
# discover() façade
# ---------------------------------------------------------------------------


class TestDiscover:
    def test_single_host(self, sandbox_home, tmp_path):
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"x": {"command": "echo"}}}), encoding="utf-8"
        )
        cands = ih.discover("claude-code", tmp_path)
        assert len(cands) == 1

    def test_unknown_host_raises(self, tmp_path):
        with pytest.raises(ValueError, match="Unknown host"):
            ih.discover("vim", tmp_path)

    def test_all_iterates_every_host(self, sandbox_home, tmp_path):
        # Seed each host with one distinct entry.
        (sandbox_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"cc-one": {"command": "echo"}}}), encoding="utf-8"
        )
        cursor_dir = sandbox_home / ".cursor"
        cursor_dir.mkdir()
        (cursor_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"cu-one": {"command": "echo"}}}), encoding="utf-8"
        )
        codex_dir = sandbox_home / ".codex"
        codex_dir.mkdir()
        (codex_dir / "config.toml").write_text(
            '[mcp_servers.cx-one]\ncommand = "echo"\n', encoding="utf-8"
        )

        cands = ih.discover("all", tmp_path)
        names = {c.name for c in cands}
        assert {"cc-one", "cu-one", "cx-one"}.issubset(names)
